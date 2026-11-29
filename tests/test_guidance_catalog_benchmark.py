"""The catalog benchmark measures what it says (RM16, RM49, AC44; spec 0.77 section 7.7).

`scripts/guidance_catalog_benchmark.py` replays the same requests over catalogs of several sizes
and orders. These tests run it against the reference selector on loopback with a limit of 20
records in place of 1,000. No model runs.
"""

import asyncio
import threading
import unicodedata
from http.server import ThreadingHTTPServer

import pytest

from helpers import load_script_module
from relaymind.guidance import GuidanceSettings
from relaymind.guidance import pipeline as pipeline_module
from relaymind.guidance import sync as sync_module
from relaymind.selection.asset_lexical import tokenize

harness = load_script_module("guidance_catalog_benchmark")
DATA = harness.load_data()


def test_every_chinese_request_shares_no_word_with_any_description():
    """The fault of issue 323 needs a request that word match cannot place."""
    words = set()
    for asset in harness.needed_assets(DATA) + harness.background(DATA, 200):
        words |= tokenize(f"{asset['name']} {asset['description']}")
    texts = [a["zh"] for a in DATA["needed"]] + [w["zh"] for w in DATA["workflows"]]
    for text in texts:
        assert not any(unicodedata.name(c, "").startswith("LATIN") for c in text), text
        assert not tokenize(text) & words, text
        assert any(phrase in text for phrase in DATA["glossary"]), text


def test_the_data_needs_skills_and_tools_in_both_languages():
    kinds = [asset["kind"] for asset in DATA["needed"]]
    assert kinds.count("skill") >= 8 and kinds.count("mcp_tool") >= 8
    names = {asset["name"] for asset in DATA["needed"]}
    assert len(names) == len(DATA["needed"])
    assert all(set(w["needs"]) <= names and len(w["needs"]) > 1 for w in DATA["workflows"])
    cases = harness.load_cases(DATA)
    assert {c["language"] for c in cases} == {"en", "zh"}
    assert {c["kind"] for c in cases} == {"positive", "workflow"}
    assert len(cases) == 2 * (len(DATA["needed"]) + len(DATA["workflows"]))


def test_no_background_asset_shares_a_word_with_a_needed_one():
    """A background asset must never be a right answer by accident."""
    needed = set()
    for asset in harness.needed_assets(DATA):
        needed |= tokenize(asset["description"])
    vocabulary = tokenize(" ".join(DATA["background"]["verbs"] + DATA["background"]["nouns"]))
    assert not needed & vocabulary


@pytest.mark.parametrize("size", [16, 60, 1000])
def test_every_order_holds_the_same_assets_and_only_the_place_differs(size):
    lists = {order: harness.catalog(DATA, size, order) for order in harness.ORDERS}
    needed = [a["name"] for a in harness.needed_assets(DATA)]
    for listed in lists.values():
        assert len(listed) == size
        assert len({(a["kind"], a["name"]) for a in listed}) == size
        assert sorted(a["name"] for a in listed) == sorted(a["name"] for a in lists["needed_last"])
    assert [a["name"] for a in lists["needed_first"][: len(needed)]] == needed
    assert [a["name"] for a in lists["needed_last"][-len(needed) :]] == needed
    assert harness.catalog(DATA, size, "shuffled_a") == harness.catalog(DATA, size, "shuffled_a")
    if size > 16:
        assert lists["shuffled_a"] != lists["shuffled_b"] != lists["needed_first"]


def test_a_catalog_smaller_than_the_needed_assets_is_refused():
    with pytest.raises(ValueError):
        harness.catalog(DATA, 3, "needed_first")


def test_the_percentile_is_the_nearest_rank():
    assert harness.percentile([], 0.5) is None
    assert harness.percentile([5.0], 0.9) == 5.0
    values = [float(v) for v in range(1, 11)]
    assert harness.percentile(values, 0.5) == 5.0 and harness.percentile(values, 0.9) == 9.0


def test_a_request_with_no_pick_scores_zero_in_macro_precision_and_recall():
    """Spec 0.74: every pick counts, and a request with no pick scores 0."""
    cases = harness.load_cases(DATA)[:2]
    kinds = {asset["name"]: asset["kind"] for asset in DATA["needed"]}
    row = dict(
        mechanism="m",
        chosen_by="third_party",
        degraded=False,
        stages={"third_party": "ok"},
        ms=1.0,
        parse_ms=0.5,
        select_paths=["/select"],
        request_bytes=10,
        response_bytes=5,
    )
    right = dict(row, picks=cases[0]["expected"], reached={"host:skill:invoice-reconcile"})
    empty = dict(row, picks=[], reached=set())
    found = harness.grade(cases, [right, empty], kinds)
    assert found["macro_precision"] == found["macro_recall"] == 0.5
    assert found["needed_reached"]["skills"] == [1, 2] and found["needed_reached"]["share"] == 0.5
    assert found["needed_reached"]["en"] == [1, 1] and found["needed_reached"]["zh"] == [0, 1]


@pytest.fixture
def small(monkeypatch):
    """A limit of 20 records in place of 1,000, in the gateway and in the harness."""
    monkeypatch.setattr(pipeline_module, "MAX_OFFER_RECORDS", 20)
    monkeypatch.setattr(sync_module, "CATALOG_PAGE_RECORDS", 20)
    monkeypatch.setattr(harness, "MAX_OFFER_RECORDS", 20)


@pytest.fixture
def double(tmp_path):
    """The reference selector on loopback, as the harness starts it for each arm."""
    server = load_script_module("guidance_selector_server")
    settings = GuidanceSettings(enabled=True, keywords="local")
    stages = dict(keywords=server.glossary_keywords(DATA["glossary"]), **harness.SELECTOR)
    started = []

    def start(arm: str) -> str:
        index = server.SyncIndex([tmp_path]) if arm == "revision" else None

        def answer(value):
            return asyncio.run(server.select(value, settings, index=index, **stages))

        def by_revision(value):
            return asyncio.run(server.select_by_revision(value, settings, index=index, **stages))

        handle = index.handle if index is not None else None
        handler = server.make_handler(answer, handle, None, by_revision if index else None)
        http_server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=http_server.serve_forever, daemon=True).start()
        started.append(http_server)
        return f"http://127.0.0.1:{http_server.server_port}"

    yield start
    for http_server in started:
        http_server.shutdown()


ORDERS = ["needed_first", "needed_last"]


def test_the_offer_arm_shows_that_the_order_decides_what_a_chinese_request_reaches(small, double):
    """AC44: without the capability, the same assets in another order reach the selector or not."""
    cell = asyncio.run(harness.run_cell(DATA, 60, "offer", ORDERS, double("offer")))
    first, last = (cell["orders"][order] for order in ORDERS)
    assert first["needed_reached"]["zh"] == [25, 25] and last["needed_reached"]["zh"] == [0, 25]
    assert first["needed_reached"]["en"] == last["needed_reached"]["en"] == [25, 25]
    assert last["by_language"]["zh"]["macro_recall"] == 0.0
    assert first["by_language"]["zh"]["macro_recall"] > 0.9
    assert first["answered_by_revision"] == last["answered_by_revision"] == 0
    assert cell["time_to_searchable"] is None and cell["changes"] is None
    assert cell["gateway_counts"] is None
    # No asset ID or text of a row leaves with the reached set: only its size.
    assert all(type(row["reached"]) is int for row in cell["rows"])


def test_the_revision_arm_reaches_every_needed_asset_in_any_order(small, double):
    """AC44: with the capability the selector ranks over every record, wherever it stands."""
    cell = asyncio.run(harness.run_cell(DATA, 60, "revision", ORDERS, double("revision")))
    for order in ORDERS:
        found = cell["orders"][order]
        assert found["needed_reached"]["share"] == 1.0
        assert found["answered_by_revision"] == found["requests"] == 40
        assert found["fell_back"] == found["degraded"] == 0
        assert found["macro_recall"] > 0.9 and found["by_language"]["zh"]["macro_recall"] > 0.9
        # A select by revision holds no record.
        assert found["request_bytes"]["max"] < 4096
    searchable = cell["time_to_searchable"]
    assert searchable["searchable"] is True and searchable["sync_exchanges"] == 6
    # One revision for both orders: the catalog was synced once before the measured requests.
    assert cell["gateway_counts"]["catalog_synced"] == 2  # And once more for the removed asset.
    changes = {found["case"]: found for found in cell["changes"]}
    assert set(changes) == {
        "stale_revision",
        "removed_asset_ranked_under_the_new_revision",
        "removed_asset_before_the_new_sync",
        "removed_asset_after_the_new_sync",
    }
    assert not any(found["removed_asset_picked"] for found in changes.values())
    for case in ("stale_revision", "removed_asset_ranked_under_the_new_revision"):
        assert changes[case]["degraded"] is True
        assert changes[case]["stages"]["third_party"] == "failed"
        assert changes[case]["answered_by_revision"] is False
    assert changes["removed_asset_before_the_new_sync"]["answered_by_revision"] is False
    after = changes["removed_asset_after_the_new_sync"]
    assert after["answered_by_revision"] is True and after["degraded"] is False
    assert after["removed_asset_reached_selector"] is False
    # Only pages: every record of the new revision was held already.
    assert after["sync_of_the_new_revision"]["upload_exchanges"] == 0


def test_at_the_limit_both_arms_send_the_usual_select(small, double):
    """AC44: at or below the offer limit the capability changes nothing, and the harness says so."""
    cell = asyncio.run(harness.run_cell(DATA, 20, "revision", ORDERS[:1], double("revision")))
    found = cell["orders"]["needed_first"]
    assert found["answered_by_revision"] == 0 and found["needed_reached"]["share"] == 1.0
    assert cell["changes"] is None and cell["time_to_searchable"]["searchable"] is True


def test_the_tables_name_every_measured_column(small, double):
    cell = asyncio.run(harness.run_cell(DATA, 60, "revision", ORDERS[:1], double("revision")))
    cell["selector_memory"] = None
    main = harness.table([cell])
    for column in ("Needed skills reached", "Needed tools reached", "Macro P", "Macro R", "p90 ms"):
        assert column in main
    assert "| 60 | revision | needed_first | 24/24 | 26/26 |" in main
    cost = harness.cost_table([cell])
    assert "Time to searchable" in cost and "not measured" in cost
    assert "stale_revision" in harness.changes_table([cell])


def test_where_it_ran_holds_no_name_or_path():
    """RM16: a recorded file must not hold a user name, a host name or a folder."""
    assert set(harness.environment()) == {"system", "machine", "python", "cpus", "load_average"}


def test_an_unknown_order_is_refused():
    with pytest.raises(SystemExit):
        harness.main(["--output-dir", "unused", "--orders", "sideways"])


# --- the recorded run (docs/evidence/2026-11-29-selector-catalog-revision) ----------------------

RECORD = harness.ROOT / "docs/evidence/2026-11-29-selector-catalog-revision"
ORDER_NAMES = dict(
    needed_first="needed first",
    needed_last="needed last",
    shuffled_a="shuffle a",
    shuffled_b="shuffle b",
)


# The main run, and the second run at the largest list one request may hold.
RUNS = [("results.json", "summary.md", 24), ("results-20000.json", "summary-20000.md", 4)]


def recorded_cells(results: str = "results.json") -> list[dict]:
    import json

    return json.loads((RECORD / results).read_text("utf-8"))["cells"]


@pytest.mark.parametrize(("results", "summary", "_"), RUNS)
def test_the_recorded_tables_are_rendered_from_the_recorded_output(results, summary, _):
    """RM16: no number in a table of the record is typed by hand. Each table is what the script
    renders from its result file, in the summary file and in the README."""
    cells = recorded_cells(results)
    tables = [harness.table(cells), harness.cost_table(cells), harness.changes_table(cells)]
    assert (RECORD / summary).read_text("utf-8") == "\n\n".join(tables) + "\n"
    readme = (RECORD / "README.md").read_text("utf-8")
    for rendered in tables:
        assert rendered in readme
    # A changed number in the output is a changed table.
    cells[0]["orders"]["needed_first"]["macro_recall"] = 0.123
    assert harness.table(cells) not in readme


@pytest.mark.parametrize(("results", "_", "measured"), RUNS)
def test_the_recorded_precision_and_recall_follow_from_the_recorded_rows(results, _, measured):
    """RM16, spec 0.74: macro precision and recall are computed again from each request's picks."""
    compare = harness._compare()
    cases = {case["case"]: case for case in harness.load_cases(DATA)}
    checked = 0
    for cell in recorded_cells(results):
        for order, found in cell["orders"].items():
            rows = [row for row in cell["rows"] if row["order"] == order]
            assert len(rows) == found["requests"] == len(cases)
            graded = [
                dict(
                    picks=row["picks"],
                    acceptable=cases[row["case"]]["expected"],
                    kind=cases[row["case"]]["kind"],
                    language=cases[row["case"]]["language"],
                )
                for row in rows
            ]
            again = compare.set_metrics(graded)
            for name in ("macro_precision", "macro_recall", "micro_precision", "micro_recall"):
                assert again[name] == pytest.approx(found[name]), (cell["size"], order, name)
            assert compare.by_language(graded)["zh"]["macro_recall"] == pytest.approx(
                found["by_language"]["zh"]["macro_recall"]
            )
            times = [row["ms"] for row in rows]
            assert found["latency_ms"] == dict(
                p50=harness.percentile(times, 0.5), p90=harness.percentile(times, 0.9)
            )
            assert found["answered_by_revision"] == sum(harness.by_revision(row) for row in rows)
            checked += 1
    assert checked == measured  # Every size, arm and order of the run.


def test_the_evidence_index_holds_the_recorded_numbers():
    """RM16: the short table in docs/EVIDENCE.md is the recorded output, order by order where the
    orders differ and as a range where they do not."""
    text = (harness.ROOT / "docs/EVIDENCE.md").read_text("utf-8")
    section = text[text.index("## 2026-11-29 — Selector catalog revision") :]

    def span(values: list[int], thousands: bool = True) -> str:
        form = "{:,}" if thousands else "{}"
        low, high = form.format(min(values)), form.format(max(values))
        return low if low == high else f"{low} to {high}"

    for cell in recorded_cells():
        orders = cell["orders"]
        split = cell["arm"] == "offer" and cell["size"] > 1000
        for group in [[order] for order in orders] if split else [list(orders)]:
            found = [orders[order] for order in group]
            reached = {
                f["needed_reached"]["skills"][0] + f["needed_reached"]["tools"][0] for f in found
            }
            assert len(reached) == 1
            first = found[0]
            row = (
                f"| {cell['size']:,} | {cell['arm']} "
                f"| {ORDER_NAMES[group[0]] if split else 'all four'} | {reached.pop()}/50 "
                f"| {first['macro_precision']:.3f} | {first['macro_recall']:.3f} "
                f"| {first['by_language']['zh']['macro_recall']:.3f} "
                f"| {span([round(f['latency_ms']['p50']) for f in found], False)} "
                f"| {span([round(f['latency_ms']['p90']) for f in found], False)} "
                f"| {span([f['request_bytes']['p50'] for f in found])} |"
            )
            assert row in section, row
