"""Select over a whole authorized catalog by its revision (RM49, AC44; spec 0.77 section 7.7).

Above 1,000 host assets a select carries only the best 1,000 records. With `guidance.catalog_url`
the gateway names the exact records of the request by one revision, and a selector that holds that
revision ranks over all of them. A fake router answers select, sync and catalog on loopback; each
test reads what the router received. No model runs.
"""

import asyncio
import hashlib
import json
from dataclasses import replace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from launcher_helpers import write_config
from relaymind.api.guidance import install_guidance_routes
from relaymind.canonical import canonical_json
from relaymind.guidance import GuidanceSettings, parse_guidance_request, run_guidance
from relaymind.guidance import catalog as catalog_module
from relaymind.guidance import feedback as feedback_module
from relaymind.guidance import pipeline as pipeline_module
from relaymind.guidance import sync as sync_module
from relaymind.guidance.catalog import SelectorCatalog
from relaymind.guidance.feedback import GuidanceFeedback
from relaymind.guidance.sync import GuidanceSync
from relaymind.launcher import LaunchError, load_config
from relaymind.schema_util import StrictValidator, first_schema_error, load_packaged_schema
from relaymind.selection.asset_http import HttpAssetSelector
from test_guidance_sync import AUTH, HTTP_TABLE, SELECT_URL, SYNC_URL, Clock, reply

CATALOG_URL = "http://127.0.0.1:8940/catalog"
FEEDBACK_URL = "http://127.0.0.1:8940/feedback"
SETTINGS = GuidanceSettings(
    enabled=True, primary="http", name="router", version="1", url=SELECT_URL, sync_url=SYNC_URL
)
CATALOG = replace(SETTINGS, catalog_url=CATALOG_URL)
SYNC_REQUEST = StrictValidator(
    load_packaged_schema("relaymind.guidance", "asset_sync_request.v1.json")
)
SYNC_RESPONSE = StrictValidator(
    load_packaged_schema("relaymind.guidance", "asset_sync_response.v1.json")
)
SELECT_REQUEST = StrictValidator(
    load_packaged_schema("relaymind.guidance", "catalog_select_request.v1.json")
)
STATUS = StrictValidator(load_packaged_schema("relaymind.guidance", "guidance_sync_status.v1.json"))

NEEDED = dict(
    name="invoice-merge", kind="mcp_tool", description="Merge invoice documents into one file"
)
NEEDED_ID = "host:mcp_tool:invoice-merge"
# A Chinese request that shares no word with any English description below.
ZH_TASK = "把这些发票合并成一个文件"


def background(count: int) -> list[dict]:
    return [
        dict(
            name=f"bg-{i:05d}",
            kind="skill" if i % 2 else "mcp_tool",
            description=f"Background asset {i} keeps unrelated notes",
        )
        for i in range(count)
    ]


FILL = background(1000)
# The background assets and the limit of the running test: 1,000 unless it uses `small`.
NOW = dict(fill=FILL, limit=1000)


def fill() -> list[dict]:
    return NOW["fill"]


def assets(needed_at: str = "end") -> list[dict]:
    """One asset more than a select may carry, with the needed asset first or last."""
    return [NEEDED, *fill()] if needed_at == "start" else [*fill(), NEEDED]


@pytest.fixture
def small(monkeypatch):
    """A limit of 20 records in place of 1,000, so a test of the protocol takes milliseconds.

    The tests of the real limit, and of the order of a real list, do not use it."""
    monkeypatch.setattr(pipeline_module, "MAX_OFFER_RECORDS", 20)
    monkeypatch.setattr(sync_module, "CATALOG_PAGE_RECORDS", 20)
    monkeypatch.setitem(NOW, "fill", FILL[:20])
    monkeypatch.setitem(NOW, "limit", 20)


def body(listed=None, task=ZH_TASK) -> dict:
    return dict(schema_version=1, task_text=task, assets=assets() if listed is None else listed)


def result(request: dict, outcome: str, candidates=(), mechanism="router.catalog") -> dict:
    ranked = outcome == "ranked"
    return dict(
        schema_version=2,
        recommendation_id=request["recommendation_id"],
        catalog_revision=request["catalog_revision"],
        host_snapshot_revision=None,
        selector=dict(name="router", version="1"),
        mechanism=mechanism,
        outcome=outcome,
        decision="confident" if ranked else "no_match" if outcome == "no_match" else None,
        candidates=list(candidates) if ranked else [],
        index_revision="r1" if ranked else None,
        elapsed_ms=1,
        usage_claims=None,
    )


def candidate(record: dict) -> dict:
    return dict(
        asset_id=record["asset_id"],
        kind=record["kind"],
        content_hash=record["content_hash"],
        source_version=record["source_version"],
        score=1.0,
        score_kind="router",
        evidence_refs=["/description"],
    )


class CatalogRouter:
    """A fake selector that keeps catalog revisions.

    `/select` ranks the wanted asset when the offer holds it. `/sync` keeps pages and records and
    reports what it misses. `/catalog` answers a select by revision: `not_ready` until it holds the
    revision, then the wanted asset when the revision names it. `by_revision(request, router)`
    replaces that answer, `reject(item)` gives an upload's rejection reason, and a status other
    than 200 fails every exchange of that kind.
    """

    def __init__(
        self,
        wanted=NEEDED_ID,
        by_revision=None,
        reject=lambda item: None,
        sync_status=200,
        catalog_status=200,
        mechanism="router.catalog",
        offer_outcome=None,
    ):
        self.wanted, self.by_revision, self.reject = wanted, by_revision, reject
        self.sync_status, self.catalog_status = sync_status, catalog_status
        self.mechanism, self.offer_outcome = mechanism, offer_outcome
        self.records: dict[str, dict] = {}  # By record hash.
        self.pairs: set[tuple[str, str]] = set()
        self.pages: dict[str, dict[int, list[dict]]] = {}
        self.selects: list[dict] = []
        self.syncs: list[dict] = []
        self.catalog_selects: list[dict] = []
        self.catalog_bytes: list[int] = []
        self.feedbacks: list[dict] = []

    def held(self, ref: dict) -> list[dict] | None:
        """The records of a revision this router holds whole, or None."""
        pages = self.pages.get(ref["revision"], {})
        entries = [entry for number in sorted(pages) for entry in pages[number]]
        if len(entries) != ref["records"] or any(
            entry["record_hash"] not in self.records for entry in entries
        ):
            return None
        return [self.records[entry["record_hash"]] for entry in entries]

    def handler(self, request: httpx.Request) -> httpx.Response:
        value = json.loads(request.content)
        path = request.url.path
        if path == "/select":
            self.selects.append(value)
            found = [r for r in value["catalog"] if r["asset_id"] == self.wanted]
            outcome = self.offer_outcome or ("ranked" if found else "no_match")
            return reply(result(value, outcome, map(candidate, found), "router.offer"))
        if path == "/catalog":
            assert first_schema_error(SELECT_REQUEST, value) is None
            self.catalog_selects.append(value)
            self.catalog_bytes.append(len(request.content))
            if self.catalog_status != 200:
                return httpx.Response(self.catalog_status)
            if self.by_revision is not None:
                return reply(self.by_revision(value, self))
            held = self.held(value["catalog_ref"])
            if held is None:
                return reply(result(value, "not_ready"))
            found = [r for r in held if r["asset_id"] == self.wanted]
            outcome = "ranked" if found else "no_match"
            return reply(result(value, outcome, map(candidate, found), self.mechanism))
        if path == "/feedback":
            self.feedbacks.append(value)
            return reply(
                dict(
                    schema_version=1,
                    operation="feedback",
                    inference="local",
                    missing=None,
                    results=None,
                )
            )
        assert path == "/sync"
        # Every sync request the gateway sends must match the published schema.
        assert first_schema_error(SYNC_REQUEST, value) is None
        self.syncs.append(value)
        if self.sync_status != 200:
            return httpx.Response(self.sync_status)
        operation = value["operation"]
        missing = results = None
        if operation == "find_missing":
            missing = [
                p for p in value["assets"] if (p["asset_id"], p["content_hash"]) not in self.pairs
            ]
        elif operation == "catalog_page":
            ref = value["catalog"]
            self.pages.setdefault(ref["revision"], {})[ref["page"]] = value["assets"]
            missing = [
                dict(asset_id=e["asset_id"], content_hash=e["content_hash"])
                for e in value["assets"]
                if e["record_hash"] not in self.records
            ]
        else:
            results = [self.take(item) for item in value["assets"]]
        answer = dict(
            schema_version=1,
            operation=operation,
            inference="local",
            missing=missing,
            results=results,
        )
        assert first_schema_error(SYNC_RESPONSE, answer) is None
        return reply(answer)

    def take(self, item: dict) -> dict:
        record, reason = item["record"], self.reject(item)
        if reason is None:
            self.pairs.add((record["asset_id"], record["content_hash"]))
            if "record_hash" in item:
                self.records[item["record_hash"]] = record
        return dict(
            asset_id=record["asset_id"],
            content_hash=record["content_hash"],
            status="accepted" if reason is None else "rejected",
            reason=reason,
        )

    def transport(self):
        return httpx.MockTransport(self.handler)

    def operations(self) -> list[str]:
        return [s["operation"] for s in self.syncs]


def client(router: CatalogRouter, settings=CATALOG, clock=None):
    app = FastAPI()
    app.state.application_token = "token"
    selector = HttpAssetSelector(
        name="router", version="1", url=SELECT_URL, transport_factory=router.transport
    )
    extra = {} if clock is None else dict(clock=clock)
    sync = GuidanceSync(settings, transport_factory=router.transport, **extra)
    catalog = feedback = None
    if settings.catalog_url:
        catalog = SelectorCatalog(settings, sync, transport_factory=router.transport)
    if settings.feedback_url:
        feedback = GuidanceFeedback(settings, sync, transport_factory=router.transport, **extra)
    install_guidance_routes(
        app, settings, selector=selector, sync=sync, feedback=feedback, catalog=catalog
    )
    http = TestClient(app)
    http.sync = sync
    return http


def ask(http, listed=None, task=ZH_TASK) -> dict:
    answer = http.post("/relay/v1/guidance", json=body(listed, task), headers=AUTH)
    assert answer.status_code == 200
    return answer.json()


def status(http) -> dict:
    found = http.get("/relay/v1/guidance/sync", headers=AUTH).json()
    assert first_schema_error(STATUS, found) is None
    return found


def counts(http) -> dict:
    return {k: v for k, v in status(http).items() if k.startswith("catalog_")}


def stages(answer: dict) -> dict:
    return {s["stage"]: s["outcome"] for s in answer["stages"]}


def names(answer: dict) -> list[str]:
    return [p["name"] for p in answer["picks"]]


def uploaded(router: CatalogRouter) -> list[dict]:
    return [item for s in router.syncs if s["operation"] == "upload" for item in s["assets"]]


def synced(router: CatalogRouter, listed=None, settings=CATALOG):
    """A client whose router holds the revision of `listed`, after one turn and its sync."""
    http = client(router, settings)
    ask(http, listed)
    assert counts(http)["catalog_synced"] == 1
    return http


# --- settings -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "table",
    [
        HTTP_TABLE + f"catalog_url = '{CATALOG_URL}'\n",
        HTTP_TABLE + f"sync_url = '{SYNC_URL}'\ncatalog_url = 'http://example.com/catalog'\n",
        HTTP_TABLE + f"sync_url = '{SYNC_URL}'\ncatalog_url = 7\n",
    ],
)
def test_bad_catalog_settings_stop_startup(tmp_path, table):
    """RM49: a catalog URL needs selector sync and a loopback address."""
    with pytest.raises(LaunchError):
        load_config(write_config(tmp_path, table))


def test_the_launcher_accepts_a_catalog_url(tmp_path):
    table = HTTP_TABLE + f"sync_url = '{SYNC_URL}'\ncatalog_url = '{CATALOG_URL}'\n"
    assert load_config(write_config(tmp_path, table)).guidance.catalog_url == CATALOG_URL


# --- unchanged without the capability -----------------------------------------------------------


@pytest.mark.parametrize("needed_at, reached", [("start", True), ("end", False)])
def test_without_a_catalog_url_the_order_of_a_long_list_decides_what_is_offered(needed_at, reached):
    """AC44, the fault of issue 323: no word is shared, so the select is filled in list order,
    and no select by revision or catalog page is sent to a selector that does not ask for it."""
    router = CatalogRouter()
    answer = ask(client(router, SETTINGS), assets(needed_at))
    assert len(router.selects) == 1 and len(router.selects[0]["catalog"]) == 1000
    offered = {r["asset_id"] for r in router.selects[0]["catalog"]}
    assert (NEEDED_ID in offered) is reached
    assert (names(answer) == ["invoice-merge"]) is reached
    assert router.catalog_selects == [] and router.syncs == []


def test_at_the_offer_limit_no_select_by_revision_is_sent():
    """AC44: 1,000 assets fit one select, so a catalog URL changes nothing there."""
    listed = [NEEDED, *FILL[:999]]
    plain, with_catalog = CatalogRouter(), CatalogRouter()
    first = ask(client(plain, SETTINGS), listed)
    second = ask(client(with_catalog), listed)
    assert with_catalog.catalog_selects == [] and with_catalog.syncs == []
    volatile = ("recommendation_id", "task_id", "deadline_ms")
    assert [{k: v for k, v in s.items() if k not in volatile} for s in plain.selects] == [
        {k: v for k, v in s.items() if k not in volatile} for s in with_catalog.selects
    ]
    assert names(first) == names(second) == ["invoice-merge"]
    assert counts(client(with_catalog))["catalog_selects"] == 0


def test_an_ordinary_sync_upload_carries_no_record_hash():
    """AC44: selector sync is unchanged for a selector that does not use the capability."""
    router = CatalogRouter(offer_outcome="not_ready")
    ask(client(router, SETTINGS), [NEEDED, *FILL[:3]])
    assert router.operations() == ["find_missing", "upload"]
    assert all(set(item) == {"record", "content"} for item in uploaded(router))


# --- the revision -------------------------------------------------------------------------------


def revision_of(listed, redact=lambda text: text):
    return SelectorCatalog(CATALOG, None).offer(listed, redact)


def test_the_revision_is_the_same_for_any_order_and_follows_the_documented_form(small):
    """AC44: one revision names one exact set of records, whatever the order of the list."""
    first, last = revision_of(assets("start")), revision_of(assets("end"))
    assert first.revision == last.revision and first.entries == last.entries
    assert [e[0] for e in first.entries] == sorted(e[0] for e in first.entries)
    pairs = []
    for asset_id, content_hash, record_hash in first.entries:
        record = first.record(asset_id)
        assert record["content_hash"] == content_hash
        assert hashlib.sha256(canonical_json(record).encode()).hexdigest() == record_hash
        pairs.append([asset_id, record_hash])
    assert first.revision == hashlib.sha256(canonical_json(pairs).encode()).hexdigest()
    assert first.number == int(first.revision[:12], 16)


@pytest.mark.parametrize(
    "change",
    [
        lambda listed: listed[:-1],
        lambda listed: [*listed, dict(name="new", kind="skill", description="A new skill")],
        lambda listed: [dict(listed[0], description="Another description"), *listed[1:]],
        lambda listed: [dict(listed[0], kind="skill"), *listed[1:]],
    ],
    ids=["removed", "added", "description", "kind"],
)
def test_the_revision_changes_when_an_asset_is_added_removed_or_changed(small, change):
    listed = assets("start")
    assert revision_of(change(listed)).revision != revision_of(listed).revision


def test_the_revision_covers_the_redacted_record_the_selector_gets(small):
    """RM12: a record is projected and redacted as for a select, and the hash covers that."""
    listed = [dict(NEEDED, description="Merge invoices, token: abc123"), *fill()]
    plain = revision_of(listed)
    redacted = revision_of(listed, lambda text: text.replace("abc123", "[redacted]"))
    assert plain.revision != redacted.revision
    assert "abc123" not in redacted.record(NEEDED_ID)["description"]


def test_a_changed_tool_schema_changes_the_record_and_the_revision(small):
    """RM45: a real MCP input schema is part of the record a selector receives."""
    schema = dict(
        type="object",
        properties={"invoice": {"type": "string"}},
        required=["invoice"],
    )
    before = [dict(NEEDED, input_schema=schema), *fill()]
    after = [dict(NEEDED, input_schema={**schema, "required": []}), *fill()]
    first, second = revision_of(before), revision_of(after)
    assert first.record(NEEDED_ID)["identity"]["input_schema"] == schema
    assert first.revision != second.revision
    assert first.entries != second.entries


# --- select by revision -------------------------------------------------------------------------


def test_not_ready_is_followed_by_the_usual_select_and_then_the_catalog_sync():
    """AC44: the turn is answered as before, is not degraded, and the catalog is synced after."""
    router = CatalogRouter()
    http = client(router)
    answer = ask(http, assets("start"))
    assert len(router.catalog_selects) == 1 and len(router.selects) == 1
    assert "catalog" not in router.catalog_selects[0]
    assert len(router.selects[0]["catalog"]) == 1000
    assert answer["chosen_by"] == "third_party" and answer["degraded"] is False
    assert answer["mechanism"] == "router.offer" and stages(answer) == {"third_party": "ok"}
    # Two pages of entries sorted by asset ID, and only the missing records uploaded after each.
    assert router.operations() == ["catalog_page", "upload", "catalog_page", "upload"]
    pages = [s for s in router.syncs if s["operation"] == "catalog_page"]
    ref = router.catalog_selects[0]["catalog_ref"]
    assert [p["catalog"] for p in pages] == [dict(ref, page=1, pages=2), dict(ref, page=2, pages=2)]
    assert [len(p["assets"]) for p in pages] == [1000, 1]
    ids = [e["asset_id"] for p in pages for e in p["assets"]]
    assert ids == sorted(ids) and len(ids) == ref["records"] == 1001
    assert len(uploaded(router)) == 1001
    assert all(set(item) == {"record", "content", "record_hash"} for item in uploaded(router))
    assert counts(http) == dict(
        catalog_enabled=True,
        catalog_selects=0,
        catalog_not_ready=1,
        catalog_failed=0,
        catalog_synced=1,
    )
    found = status(http)
    assert found["last_outcome"] == "synced" and found["missing"] == found["accepted"] == 1001


@pytest.mark.parametrize("needed_at", ["start", "end"])
def test_a_selector_that_holds_the_revision_returns_the_needed_asset_first_or_last(needed_at):
    """AC44, issue 323: the needed asset shares no word with the request and is reachable
    wherever it stands in a list of more than 1,000."""
    router = CatalogRouter()
    http = synced(router, assets("start"))
    before = len(router.selects), len(router.syncs)
    answer = ask(http, assets(needed_at))
    assert names(answer) == ["invoice-merge"]
    assert answer["chosen_by"] == "third_party" and answer["degraded"] is False
    assert answer["mechanism"] == "router.catalog" and answer["offered"] == 1001
    # The same revision as the synced list: no select with records and no new sync.
    assert (len(router.selects), len(router.syncs)) == before
    sent = router.catalog_selects[-1]
    assert sent["schema_version"] == 1 and "catalog" not in sent
    assert sent["catalog_ref"]["records"] == 1001
    assert sent["catalog_revision"] == int(sent["catalog_ref"]["revision"][:12], 16)
    assert sent["task_text"] == ZH_TASK and sent["requested_kinds"] == ["mcp_tool", "skill"]
    assert counts(http)["catalog_selects"] == 1


def test_a_select_by_revision_is_small_and_bounded_by_the_turns_time(small):
    """AC44: the body holds no record, so it is far below a select's, and it has a deadline."""
    router = CatalogRouter()
    http = synced(router)
    ask(http)
    assert max(router.catalog_bytes) < 2048 < catalog_module.MAX_CATALOG_SELECT_BYTES
    assert len(json.dumps(router.selects[0])) > 5 * max(router.catalog_bytes)
    deadline = router.catalog_selects[-1]["deadline_ms"]
    # The reserve kept for the fallback is the smaller of 1 s and a quarter of the total time.
    assert 0 < deadline <= CATALOG.total_ms - 1000


def test_a_select_body_above_its_limit_is_not_sent(small, monkeypatch):
    """AC44: the limit is a named constant, and the usual select still answers."""
    monkeypatch.setattr(catalog_module, "MAX_CATALOG_SELECT_BYTES", 64)
    router = CatalogRouter()
    http = client(router)
    answer = ask(http, assets("start"))
    assert router.catalog_selects == [] and len(router.selects) == 1
    assert answer["degraded"] is True and stages(answer) == {"third_party": "failed"}
    assert names(answer) == ["invoice-merge"] and counts(http)["catalog_failed"] == 1


def test_recent_text_goes_to_a_select_by_revision_as_the_conversation(small):
    router = CatalogRouter()
    http = synced(router)
    request = dict(body(), recent_text="earlier words")
    http.post("/relay/v1/guidance", json=request, headers=AUTH)
    assert router.catalog_selects[-1]["conversation"] == [dict(role="user", text="earlier words")]


def test_a_partial_answer_by_revision_is_passed_on_and_syncs_the_catalog(small):
    """AC44, spec 0.75: a partial label means what it means for a select."""
    router = CatalogRouter(mechanism="router.catalog:partial")
    http = synced(router)
    before = len(router.syncs)
    answer = ask(http)
    assert answer["mechanism"] == "router.catalog:partial" and answer["degraded"] is False
    assert names(answer) == ["invoice-merge"]
    # The pages again and nothing to upload: every record is held.
    assert [s["operation"] for s in router.syncs[before:]] == ["catalog_page", "catalog_page"]


def test_max_picks_limits_an_answer_by_revision(small):
    def many(request, router):
        held = router.held(request["catalog_ref"])
        return result(request, "ranked", map(candidate, held[:5]))

    router = CatalogRouter()
    http = synced(router)
    router.by_revision = many
    request = dict(body(), max_picks=2)
    answer = http.post("/relay/v1/guidance", json=request, headers=AUTH).json()
    assert len(answer["picks"]) == 2 and answer["shortlist"] == 5


# --- admission against this request -------------------------------------------------------------


def stale_revision(request, router):
    return dict(result(request, "no_match"), catalog_revision=request["catalog_revision"] + 1)


def test_a_stale_catalog_revision_is_refused(small):
    """AC44, issue 323: an answer that names another revision is stale, whatever it ranks."""
    router = CatalogRouter(by_revision=stale_revision)
    http = client(router)
    answer = ask(http, assets("start"))
    assert answer["degraded"] is True and stages(answer) == {"third_party": "failed"}
    # The usual select still follows, and a refused answer starts no sync.
    assert len(router.selects) == 1 and names(answer) == ["invoice-merge"]
    assert router.syncs == [] and counts(http)["catalog_failed"] == 1


def from_an_older_revision(request, router):
    """A selector that ranks from what it synced before, under the name of the new revision."""
    return result(request, "ranked", [candidate(router.old[NEEDED_ID])])


def test_an_asset_removed_from_scope_between_sync_and_select_is_never_admitted(small):
    """AC44, issue 323: the host's list of the request is the authorization."""
    router = CatalogRouter()
    http = synced(router, assets("start"))
    router.old = {r["asset_id"]: r for r in router.records.values()}
    # An honest selector does not hold the new revision; the usual select does not offer it.
    without = [*fill(), dict(name="extra", kind="skill", description="One more skill")]
    honest = ask(http, without)
    assert names(honest) == [] and honest["degraded"] is False
    assert NEEDED_ID not in {r["asset_id"] for r in router.selects[-1]["catalog"]}
    # A selector that still ranks the removed asset is refused whole.
    router.by_revision = from_an_older_revision
    refused = ask(http, without)
    assert names(refused) == [] and refused["degraded"] is True
    assert stages(refused) == {"third_party": "failed"}
    assert counts(http)["catalog_failed"] == 1


def test_an_asset_whose_content_changed_between_sync_and_select_is_never_admitted(small):
    """AC44, issue 323: the content hash of a candidate must be this request's."""
    router = CatalogRouter()
    http = synced(router, assets("start"))
    router.old = {r["asset_id"]: r for r in router.records.values()}
    router.by_revision = from_an_older_revision
    changed = [dict(NEEDED, description="Merge invoices and also delete the originals"), *fill()]
    answer = ask(http, changed)
    assert answer["degraded"] is True and stages(answer) == {"third_party": "failed"}
    # The usual select offers the current record, and that one is admitted.
    assert names(answer) == ["invoice-merge"] and answer["mechanism"] == "router.offer"


def never_offered(request, router):
    record = dict(router.held_any, asset_id="host:skill:not-in-the-list")
    return result(request, "ranked", [candidate(record)])


def wrong_kind(request, router):
    return result(request, "ranked", [dict(candidate(router.held_any), kind="skill")])


def unknown_pointer(request, router):
    found = dict(candidate(router.held_any), evidence_refs=["/body"])
    return result(request, "ranked", [found])


def reserved_mechanism(request, router):
    return result(request, "ranked", [candidate(router.held_any)], "gateway_lexical_fallback")


def other_selector(request, router):
    return dict(result(request, "no_match"), selector=dict(name="someone", version="1"))


def not_a_result(request, router):
    return dict(schema_version=2)


def unavailable(request, router):
    return result(request, "unavailable")


@pytest.mark.parametrize(
    "by_revision",
    [
        never_offered,
        wrong_kind,
        unknown_pointer,
        reserved_mechanism,
        other_selector,
        not_a_result,
        unavailable,
    ],
)
def test_an_answer_the_gateway_cannot_admit_is_refused_and_the_usual_select_follows(
    small, by_revision
):
    """AC44, RM28: the selector proposes and the gateway admits, by the checks of a select."""
    router = CatalogRouter()
    http = synced(router, assets("start"))
    router.held_any = next(r for r in router.records.values() if r["asset_id"] == NEEDED_ID)
    router.by_revision = by_revision
    before = len(router.selects), len(router.syncs)
    answer = ask(http, assets("start"))
    assert answer["degraded"] is True and stages(answer) == {"third_party": "failed"}
    assert names(answer) == ["invoice-merge"] and answer["mechanism"] == "router.offer"
    assert (len(router.selects), len(router.syncs)) == (before[0] + 1, before[1])
    assert counts(http)["catalog_failed"] == 1


def test_a_failing_catalog_endpoint_changes_no_answer(small):
    router = CatalogRouter(catalog_status=500)
    http = client(router)
    answer = ask(http, assets("start"))
    assert names(answer) == ["invoice-merge"] and answer["degraded"] is True
    assert router.syncs == [] and counts(http)["catalog_failed"] == 1


def test_a_select_by_revision_that_hangs_leaves_the_fallback_its_time(small):
    """AC44, RM45: both selects share the selector's part of the total time; word match answers."""

    class Slow(CatalogRouter):
        async def handler(self, request):
            if request.url.path == "/catalog":
                await asyncio.sleep(5)
            return super().handler(request)

    router = Slow()
    selector = HttpAssetSelector(
        name="router", version="1", url=SELECT_URL, transport_factory=router.transport
    )
    settings = replace(CATALOG, total_ms=2000)
    catalog = SelectorCatalog(settings, None, transport_factory=router.transport)
    request = parse_guidance_request(body(assets("start"), "merge invoice documents"))
    answer = asyncio.run(run_guidance(request, settings, selector=selector, catalog=catalog))
    assert stages(answer) == {"third_party": "timeout", "word_match": "ok"}
    assert answer["chosen_by"] == "word_match" and names(answer) == ["invoice-merge"]
    assert router.selects == []


def test_without_the_fallback_a_refused_answer_is_still_followed_by_the_usual_select(small):
    router = CatalogRouter(by_revision=stale_revision)
    answer = ask(client(router, replace(CATALOG, fallback=False)), assets("start"))
    assert names(answer) == ["invoice-merge"] and answer["degraded"] is True


# --- catalog sync -------------------------------------------------------------------------------


def test_a_changed_asset_uploads_one_record_and_a_removed_one_none(small):
    """AC44: records are shared between revisions, so a small change is a small sync."""
    router = CatalogRouter()
    http = synced(router, assets("start"))
    sent = len(uploaded(router))
    ask(http, [dict(NEEDED, description="Merge invoice documents, new words"), *fill()])
    assert len(uploaded(router)) == sent + 1
    assert uploaded(router)[-1]["record"]["description"] == "Merge invoice documents, new words"
    ask(http, [NEEDED, *fill()[:-1], dict(name="x", kind="skill", description="Tiny")])
    ask(http, [NEEDED, *fill()[:-1], dict(name="x", kind="skill", description="Tiny")])
    assert len(uploaded(router)) == sent + 2
    assert counts(http)["catalog_synced"] == 3 and counts(http)["catalog_selects"] == 1


def test_a_catalog_sync_replaces_the_sync_of_the_same_answers_select(small):
    """AC44: the records of the select are part of the catalog, so one sync covers both."""
    router = CatalogRouter(offer_outcome="not_ready")
    http = client(router)
    answer = ask(http, assets("start"))
    # The usual select said not_ready too, so word match answers this turn.
    assert stages(answer)["third_party"] == "failed" and answer["degraded"] is True
    assert "find_missing" not in router.operations()
    assert router.operations().count("catalog_page") == 2


def test_a_skill_file_reaches_the_selector_only_under_the_rules_of_selector_sync(small):
    """AC44, RM47: the path goes with the upload, never with a select or a page."""
    skill = dict(
        name="pdf-merge",
        kind="skill",
        description="Merge pdf documents",
        content_hash="1" * 64,
        path="/home/user/.openclaw/skills/pdf-merge/SKILL.md",
        size_bytes=812,
    )
    router = CatalogRouter()
    ask(client(router), [skill, *fill()])
    files = [item["content"] for item in uploaded(router) if item["content"] is not None]
    assert files == [dict(kind="file", path=skill["path"], size_bytes=812)]
    rest = [router.catalog_selects, [s for s in router.syncs if s["operation"] != "upload"]]
    assert "/home/user" not in json.dumps(rest)


def test_the_pages_keep_their_size_for_a_longer_list(small):
    """AC44: every page but the last is full; here 45 assets in pages of 20."""
    router = CatalogRouter()
    ask(client(router), [NEEDED, *background(44)])
    pages = [s for s in router.syncs if s["operation"] == "catalog_page"]
    assert [len(p["assets"]) for p in pages] == [20, 20, 5]
    assert [p["catalog"]["page"] for p in pages] == [1, 2, 3]
    assert {p["catalog"]["pages"] for p in pages} == {3}
    assert {p["catalog"]["records"] for p in pages} == {45}


def test_a_failing_sync_endpoint_changes_no_answer_and_starts_the_wait(small):
    router = CatalogRouter(sync_status=500)
    http = client(router)
    answer = ask(http, assets("start"))
    assert names(answer) == ["invoice-merge"] and answer["degraded"] is False
    ask(http, assets("start"))
    assert router.operations() == ["catalog_page"]  # The second sync waits.
    found = status(http)
    assert found["last_outcome"] == "failed" and found["consecutive_failures"] == 1
    assert found["catalog_synced"] == 0 and found["catalog_not_ready"] == 2


def test_a_catalog_sync_with_a_rejected_record_counts_as_a_failure_for_the_wait(small):
    """AC44: its revision cannot become searchable, so it is not asked for on every turn."""
    router = CatalogRouter(
        reject=lambda item: "invalid_record" if item["record"]["asset_id"] == NEEDED_ID else None
    )
    http = client(router)
    ask(http, assets("start"))
    found = status(http)
    assert found["rejected"] == 1 and found["accepted"] == 20
    assert found["consecutive_failures"] == 1 and found["retry_after_ms"] > 0
    assert found["catalog_synced"] == 0
    before = len(router.syncs)
    ask(http, assets("start"))
    assert len(router.syncs) == before


def test_a_record_that_is_not_valid_is_never_uploaded_and_ends_the_sync(small):
    """AC44: each record is checked as an AssetRecordV1 before upload, as a select's records are.
    A name with a control character gives a record that fails the check."""
    odd = dict(name="odd\x07name", kind="skill", description="An odd name")
    router = CatalogRouter()
    http = client(router)
    answer = ask(http, [NEEDED, *fill(), odd])
    # The usual select of this turn did not hold the odd record, so the turn is answered.
    assert names(answer) == ["invoice-merge"] and answer["degraded"] is False
    assert all("odd" not in item["record"]["asset_id"] for item in uploaded(router))
    assert router.operations() == ["catalog_page", "upload", "catalog_page"]
    found = status(http)
    assert found["last_outcome"] == "failed" and found["consecutive_failures"] == 1
    assert found["catalog_synced"] == 0


def test_an_invalid_page_answer_ends_the_sync(small):
    class Wrong(CatalogRouter):
        def handler(self, request):
            answer = super().handler(request)
            value = json.loads(answer.read())
            if value.get("operation") == "catalog_page":
                value["missing"] = [dict(asset_id="host:skill:other", content_hash="2" * 64)]
            return reply(value)

    router = Wrong()
    http = client(router)
    ask(http, assets("start"))
    assert router.operations() == ["catalog_page"]
    assert status(http)["last_outcome"] == "failed"


def test_a_revision_the_selector_lost_is_synced_again_and_then_waits(small):
    """AC44: a selector that does not keep a revision is asked again only after a growing wait."""
    router = CatalogRouter()
    clock = Clock()
    http = client(router, clock=clock)
    ask(http)
    assert status(http)["consecutive_failures"] == 0
    router.pages.clear()
    ask(http)
    assert router.operations().count("catalog_page") == 4
    assert status(http)["consecutive_failures"] == 1 and counts(http)["catalog_synced"] == 2
    router.pages.clear()
    ask(http)
    assert router.operations().count("catalog_page") == 4  # Waiting.
    clock.now += 31
    ask(http)
    assert router.operations().count("catalog_page") == 6


def test_the_remembered_revisions_are_capped(small, monkeypatch):
    monkeypatch.setattr(sync_module, "MAX_DONE_REVISIONS", 2)
    router = CatalogRouter()
    http = client(router)
    for extra in range(3):
        ask(http, [*assets(), dict(name=f"extra-{extra}", kind="skill", description="More")])
    assert len(http.sync._done) == 2


def test_the_remembered_hashes_are_capped(small, monkeypatch):
    """AC44: the gateway keeps hashes of at most a fixed number of assets, and no text."""
    monkeypatch.setattr(catalog_module, "HASH_CACHE_LIMIT", 30)

    def same(text):
        return text

    catalog = SelectorCatalog(CATALOG, None)
    first = catalog.offer(assets(), same)
    assert len(catalog._hashes) == 21
    catalog.offer(background(25), same)
    assert len(catalog._hashes) <= 30
    assert catalog.offer(assets(), same).revision == first.revision
    kept = json.dumps([[k.hex(), list(v)] for k, v in catalog._hashes.items()])
    assert "Background asset" not in kept and "invoice" not in kept


# --- feedback -----------------------------------------------------------------------------------


def test_feedback_for_a_select_by_revision_maps_an_asset_beyond_the_first_thousand():
    """AC44, RM48: every record of the revision was offered, so nothing counts as not offered."""
    router = CatalogRouter()
    settings = replace(CATALOG, feedback_url=FEEDBACK_URL)
    http = synced(router, assets("end"), settings)
    answer = ask(http, assets("end"))
    last = FILL[-1]
    used = [
        dict(name="invoice-merge", kind="mcp_tool", signal="executed"),
        dict(name=last["name"], kind=last["kind"], signal="loaded"),
    ]
    told = http.post(
        "/relay/v1/guidance/feedback",
        json=dict(schema_version=1, recommendation_id=answer["recommendation_id"], used=used),
        headers=AUTH,
    )
    assert told.json()["queued"] is True
    sent = router.feedbacks[-1]
    assert sent["not_offered"] == 0 and len(sent["used"]) == 2
    assert first_schema_error(SYNC_REQUEST, sent) is None


def test_the_offered_pairs_kept_for_feedback_are_capped(monkeypatch):
    """AC44: long offers must not grow the feedback memory without a limit."""
    monkeypatch.setattr(feedback_module, "MAX_OFFER_PAIRS", 2500)
    sync = GuidanceSync(CATALOG)
    feedback = GuidanceFeedback(replace(CATALOG, feedback_url=FEEDBACK_URL), sync)
    for number in range(4):
        pairs = [dict(asset_id=f"a{number}-{i}", content_hash="0" * 64) for i in range(1001)]
        feedback.remember(f"id-{number}", number, pairs)
    assert sum(map(len, feedback._offers.values())) <= 2500
    assert list(feedback._offers) == [2, 3]
    # The select of a dropped offer is not remembered any more.
    job = feedback.take(dict(recommendation_id="id-0", used=[]))
    assert job is None and feedback.status()["feedback_skipped"] == 1


def test_the_inference_question_sends_at_most_a_thousand_pairs():
    """AC44: find_missing takes at most 1,000 pairs, and this one only asks for the inference."""
    sync = GuidanceSync(CATALOG)
    feedback = GuidanceFeedback(replace(CATALOG, feedback_url=FEEDBACK_URL), sync)
    pairs = [dict(asset_id=f"a-{i}", content_hash="0" * 64) for i in range(1001)]
    feedback.remember("id", 1, pairs)
    job = feedback.take(dict(recommendation_id="id", used=[]))
    assert len(job.offered) == 1000


# --- status and schemas -------------------------------------------------------------------------


def test_the_status_without_a_catalog_url_counts_nothing():
    http = client(CatalogRouter(), SETTINGS)
    assert counts(http) == dict(
        catalog_enabled=False,
        catalog_selects=0,
        catalog_not_ready=0,
        catalog_failed=0,
        catalog_synced=0,
    )


def test_a_select_by_revision_has_the_fields_of_a_select_without_its_catalog():
    """AC44: a selector reads the same fields as in SelectionRequestV2; the two cannot drift."""
    v2 = load_packaged_schema("relaymind.selection", "selection_request.v2.json")
    mine = load_packaged_schema("relaymind.guidance", "catalog_select_request.v1.json")
    shared = set(v2["properties"]) - {"catalog", "schema_version"}
    assert set(mine["properties"]) == shared | {"schema_version", "catalog_ref"}
    assert set(mine["required"]) == set(mine["properties"])
    assert mine["additionalProperties"] is False
    for name in shared:
        assert mine["properties"][name] == v2["properties"][name], name
    assert mine["properties"]["schema_version"] == {"const": 1}


def test_a_catalog_page_needs_its_catalog_and_other_operations_refuse_one():
    ref = dict(revision="a" * 64, records=1001, page=1, pages=2)
    entry = dict(asset_id="host:skill:a", content_hash="1" * 64, record_hash="2" * 64)
    page = dict(
        schema_version=1,
        operation="catalog_page",
        feeder_id="guidance",
        catalog=ref,
        assets=[entry],
    )
    assert first_schema_error(SYNC_REQUEST, page) is None
    pair = dict(asset_id="host:skill:a", content_hash="1" * 64)
    for wrong in (
        {k: v for k, v in page.items() if k != "catalog"},
        dict(page, assets=[pair]),
        dict(page, catalog=dict(ref, page=0)),
        dict(page, catalog=dict(ref, pages=21)),
        dict(page, catalog=dict(ref, records=20001)),
        dict(page, operation="find_missing", assets=[pair]),
        dict(page, operation="find_missing", assets=[entry]),
    ):
        assert first_schema_error(SYNC_REQUEST, wrong) is not None, wrong


# --- the reference selector ---------------------------------------------------------------------

GLOSSARY = {"发票": "invoice", "合并": "merge documents"}


def reference_server():
    from helpers import load_script_module

    return load_script_module("guidance_selector_server")


def page_request(offer, entries, page=1, pages=1, revision=None) -> dict:
    return dict(
        schema_version=1,
        operation="catalog_page",
        feeder_id="guidance",
        catalog=dict(
            revision=revision or offer.revision,
            records=len(offer.entries),
            page=page,
            pages=pages,
        ),
        assets=[dict(asset_id=a, content_hash=c, record_hash=r) for a, c, r in entries],
    )


def upload_request(offer, entries, record_hash=None) -> dict:
    return dict(
        schema_version=1,
        operation="upload",
        feeder_id="guidance",
        assets=[
            dict(record=offer.record(a), content=None, record_hash=record_hash or r)
            for a, _, r in entries
        ],
    )


def test_the_reference_selector_holds_a_revision_only_when_its_pages_name_it(tmp_path):
    """AC44: every page, entries that give the revision its name, and every record."""
    server = reference_server()
    offer = revision_of([NEEDED, *FILL[:3]])
    ref = dict(revision=offer.revision, records=len(offer.entries))
    index = server.SyncIndex([tmp_path])
    first = index.handle(page_request(offer, offer.entries[:2], 1, 2))
    assert [p["asset_id"] for p in first["missing"]] == [e[0] for e in offer.entries[:2]]
    index.handle(upload_request(offer, offer.entries))
    assert index.catalog(ref) is None  # One of two pages.
    second = index.handle(page_request(offer, offer.entries[2:], 2, 2))
    assert second["missing"] == [] and second["operation"] == "catalog_page"
    by_key, listed = index.catalog(ref)
    assert {a["name"] for a in listed} == {a["name"] for a in [NEEDED, *FILL[:3]]}
    # The same pages under another name are not that revision.
    other = "0" * 64
    index.handle(page_request(offer, offer.entries[:2], 1, 2, other))
    index.handle(page_request(offer, offer.entries[2:], 2, 2, other))
    assert index.catalog(dict(ref, revision=other)) is None
    assert index.catalog(dict(ref, records=3)) is None


def test_the_reference_selector_refuses_a_record_its_entry_does_not_name(tmp_path):
    server = reference_server()
    offer = revision_of([NEEDED, *FILL[:3]])
    index = server.SyncIndex([tmp_path])
    answer = index.handle(upload_request(offer, offer.entries[:1], "0" * 64))
    assert [(r["status"], r["reason"]) for r in answer["results"]] == [
        ("rejected", "invalid_record")
    ]
    index.handle(page_request(offer, offer.entries))
    assert index.catalog(dict(revision=offer.revision, records=4)) is None


def test_the_reference_selector_keeps_a_bounded_number_of_revisions(tmp_path, monkeypatch):
    server = reference_server()
    monkeypatch.setattr(server, "MAX_REVISIONS", 2)
    index = server.SyncIndex([tmp_path])
    offers = [revision_of([NEEDED, *FILL[:count]]) for count in (2, 3, 4)]
    for offer in offers:
        index.handle(upload_request(offer, offer.entries))
        index.handle(page_request(offer, offer.entries))
    held = [
        index.catalog(dict(revision=o.revision, records=len(o.entries))) is not None for o in offers
    ]
    assert held == [False, True, True]


def test_the_launched_gateway_syncs_the_reference_selector_until_it_answers_by_revision(tmp_path):
    """AC44: not_ready -> pages and records over a real loopback -> an answer by revision that
    finds the needed asset wherever it stands, and ranks no asset outside the revision."""
    import threading
    from http.server import ThreadingHTTPServer

    from helpers import ScriptedAdapter
    from relaymind.launcher import build_app
    from test_guidance_sync import http_table

    server = reference_server()
    index = server.SyncIndex([tmp_path])
    # The glossary takes the place of the keyword model: a fixed word list, no model.
    settings = GuidanceSettings(enabled=True, keywords="local")
    stages_run = dict(name="router", version="1", keywords=server.glossary_keywords(GLOSSARY))
    operations = []

    def answer(value):
        return asyncio.run(server.select(value, settings, index=index, **stages_run))

    def by_revision(value):
        operations.append("catalog")
        return asyncio.run(server.select_by_revision(value, settings, index=index, **stages_run))

    def sync(value):
        operations.append(value["operation"])
        return index.handle(value)

    handler = server.make_handler(answer, sync, None, by_revision)
    http_server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=http_server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{http_server.server_port}"
    table = http_table(base) + f"sync_url = '{base}/sync'\ncatalog_url = '{base}/catalog'\n"
    try:
        config = load_config(write_config(tmp_path, table))
        launched = build_app(config, local_adapter=ScriptedAdapter(turns=[]), external_adapter=None)
        auth = {"Authorization": f"Bearer {launched.app.state.application_token}"}
        with TestClient(launched.app) as http:

            def turn(listed):
                return http.post("/relay/v1/guidance", json=body(listed), headers=auth).json()

            cold = turn(assets("end"))
            last = turn(assets("end"))
            first = turn(assets("start"))
            gone = [*FILL, dict(name="extra", kind="skill", description="One more skill")]
            turn(gone)
            without = turn(gone)
            found = http.get("/relay/v1/guidance/sync", headers=auth).json()
    finally:
        http_server.shutdown()
    # No word is shared, and the selector held nothing yet: nothing to pick on the first turn.
    assert names(cold) == [] and cold["degraded"] is True
    assert operations[:5] == ["catalog", "catalog_page", "upload", "catalog_page", "upload"]
    for answered in (last, first):
        assert names(answered) == ["invoice-merge"] and answered["chosen_by"] == "third_party"
        assert answered["degraded"] is False and answered["offered"] == 1001
    # The next list has no such asset: its own revision is synced with one record uploaded.
    assert names(without) == [] and without["chosen_by"] == "none"
    assert without["degraded"] is False and stages(without) == {"third_party": "ok"}
    assert operations.count("upload") == 3
    assert found["catalog_selects"] == 3 and found["catalog_synced"] == 2
    assert first_schema_error(STATUS, found) is None
