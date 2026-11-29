#!/usr/bin/env python3
"""Serve the built-in guidance stages as a selection v2 service for the benchmark (RM40, RM45).

This lets scripts/source_asset_benchmark.py run and compare the built-in stages exactly like any
third-party selector, on the same prompts through the same gateway path:

  python scripts/guidance_selector_server.py --port 8941 --name guidance_local \\
      --keywords local --local-url http://127.0.0.1:8033

External stages read RELAYMIND_EXTERNAL_BASE_URL, RELAYMIND_EXTERNAL_MODEL and
RELAYMIND_EXTERNAL_API_KEY. Development tooling: it is not part of a running gateway.

With one or more --sync-root DIR it is also a reference selector for guidance selector sync
(spec 0.72 section 7.7; RM47): it answers POST /sync, reads a skill file only when its real path is
under a root and its size and SHA-256 match, and answers not_ready to a select that offers a pair it
has not indexed. Its index is in memory and only records which pairs it has; it still ranks with
the descriptions of the select, so it shows the protocol, not a better ranking. With --partial it
ranks such a select anyway and labels the answer `:partial` (spec 0.75). It also answers POST
/feedback (spec 0.75; RM48) and keeps only which asset IDs each select's turn used, in memory.

With --sync-root it also serves POST /catalog, the select by catalog revision (spec 0.77; RM49):
/sync takes the pages of a revision and the records they name, and /catalog ranks over exactly the
records of a revision it holds whole, or answers not_ready. It keeps a few revisions and their
records in memory.

--keywords glossary --glossary FILE is a keyword stage with no model: a JSON object of phrases and
the English keywords each one stands for. It makes a deterministic selector double for tests and
benchmarks, and its picks say nothing about a model.
"""

import argparse
import asyncio
import hashlib
import json
import os
import stat
import sys
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from relaymind.canonical import canonical_json
from relaymind.guidance import GuidanceSettings, parse_guidance_request, run_guidance
from relaymind.guidance.models import external_client, local_keyword_client
from relaymind.guidance.pipeline import (
    MAX_DESCRIPTION_BYTES,
    MAX_NAME_BYTES,
    clip_bytes,
    clip_end,
)
from relaymind.recommendations.limits import MAX_TASK_BYTES
from relaymind.schema_util import StrictValidator, first_schema_error, load_packaged_schema
from relaymind.selection.asset_contract import parse_asset_request, parse_asset_result

MAX_BODY = 33 * 1024 * 1024
MAX_SKILL_FILE_BYTES = 1024 * 1024
# Catalog revisions kept, the least recently used dropped first, and the records kept for them,
# the oldest dropped first (spec 0.77). A revision whose record was dropped is not held any more.
MAX_REVISIONS = 8
MAX_RECORDS = 60_000
_SYNC_REQUEST = StrictValidator(
    load_packaged_schema("relaymind.guidance", "asset_sync_request.v1.json")
)
_CATALOG_SELECT = StrictValidator(
    load_packaged_schema("relaymind.guidance", "catalog_select_request.v1.json")
)


def _hash(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class SyncIndex:
    """An in-memory index of {asset_id, content_hash} pairs, fed by guidance selector sync."""

    def __init__(self, roots, inference="local"):
        # Roots are compared as real paths, so a link inside a root cannot lead out of it.
        self.roots = [Path(root).resolve(strict=True) for root in roots]
        self.inference = inference
        # Selector feedback (spec 0.75): each select's ID and the asset IDs its turn used.
        self.feedbacks: list[tuple[str, list[str]]] = []
        self._pairs = set()
        # Select by catalog revision (spec 0.77): the records by record hash, and per revision
        # its size, its pages of entries and, once ranked, its assets.
        self._records: OrderedDict[str, dict] = OrderedDict()
        self._revisions: OrderedDict[str, dict] = OrderedDict()
        self._lock = threading.Lock()

    def ready(self, catalog) -> bool:
        with self._lock:
            return all((r["asset_id"], r["content_hash"]) in self._pairs for r in catalog)

    def handle(self, value):
        """One AssetSyncRequestV1 to one AssetSyncResponseV1; raises on an invalid request."""
        if first_schema_error(_SYNC_REQUEST, value) is not None:
            raise ValueError("invalid sync request")
        operation = value["operation"]
        missing = results = None
        if operation == "feedback":
            with self._lock:
                used = [item["asset_id"] for item in value["used"]]
                self.feedbacks.append((value["recommendation_id"], used))
        elif operation == "find_missing":
            with self._lock:
                missing = [
                    pair
                    for pair in value["assets"]
                    if (pair["asset_id"], pair["content_hash"]) not in self._pairs
                ]
        elif operation == "catalog_page":
            missing = self._page(value["catalog"], value["assets"])
        elif operation == "upload":
            results = [self._take(item) for item in value["assets"]]
        return dict(
            schema_version=1,
            operation=operation,
            inference=self.inference,
            missing=missing,
            results=results,
        )

    def _page(self, ref, entries):
        """Keep one page of a revision's entries; the pairs whose exact record is not held."""
        with self._lock:
            held = self._revisions.get(ref["revision"])
            if held is None or (held["records"], held["pages"]) != (ref["records"], ref["pages"]):
                held = dict(records=ref["records"], pages=ref["pages"], got={}, assets=None)
                self._revisions[ref["revision"]] = held
            held["got"][ref["page"]], held["assets"] = entries, None
            self._revisions.move_to_end(ref["revision"])
            while len(self._revisions) > MAX_REVISIONS:
                self._revisions.popitem(last=False)
            return [
                dict(asset_id=entry["asset_id"], content_hash=entry["content_hash"])
                for entry in entries
                if entry["record_hash"] not in self._records
            ]

    def catalog(self, ref):
        """The assets of a revision held whole, as `_guidance_assets` gives them, else None.

        Held whole: every page, entries that give the revision its name, and every record."""
        with self._lock:
            held = self._revisions.get(ref["revision"])
            if held is None or held["records"] != ref["records"]:
                return None
            self._revisions.move_to_end(ref["revision"])
            if held["assets"] is not None:
                return held["assets"]
            if set(held["got"]) != set(range(1, held["pages"] + 1)):
                return None
            entries = [entry for page in sorted(held["got"]) for entry in held["got"][page]]
            named = sorted([entry["asset_id"], entry["record_hash"]] for entry in entries)
            if len(entries) != held["records"] or _hash(named) != ref["revision"]:
                return None
            try:
                records = [self._records[entry["record_hash"]] for entry in entries]
            except KeyError:
                return None
        by_key, assets = _guidance_assets(records)
        # Checked once here, so a select by revision does not check every asset again.
        parse_guidance_request(dict(schema_version=1, task_text="check", assets=assets))
        held["assets"] = by_key, assets
        return held["assets"]

    def _take(self, item):
        record, content = item["record"], item["content"]
        pair = (record["asset_id"], record["content_hash"])
        named = item.get("record_hash")
        if named is not None and _hash(record) != named:
            reason = "invalid_record"  # Not the record its catalog entry names.
        else:
            # Without a file the record alone is indexed, as the protocol allows.
            reason = None if content is None else self._check(content, record["content_hash"])
        if reason is None:
            with self._lock:
                self._pairs.add(pair)
                if named is not None:
                    self._records[named] = record
                    while len(self._records) > MAX_RECORDS:
                        self._records.popitem(last=False)
        return dict(
            asset_id=pair[0],
            content_hash=pair[1],
            status="accepted" if reason is None else "rejected",
            reason=reason,
        )

    def _real(self, path):
        """The real path of `path` when it lies under a root; None when it does not."""
        real = Path(path).resolve(strict=True)
        return real if any(real.is_relative_to(root) for root in self.roots) else None

    def _check(self, content, content_hash):
        try:
            real = self._real(content["path"])
        # A NUL in the path is a ValueError; it is still one rejected pair, not a failed upload.
        except (OSError, RuntimeError, ValueError):
            return "unreadable"
        if real is None:
            return "outside_roots"
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(real, flags)
        except OSError:
            return "unreadable"
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                return "unreadable"
            # Some filesystems do not report a file ID. It cannot establish identity.
            if opened.st_ino == 0:
                return "unreadable"
            # A folder on the path may have become a link since the roots were checked: the path
            # must still lead, under a root, to the very file that is open.
            try:
                again = self._real(content["path"])
                now = again and again.stat()
            except (OSError, RuntimeError, ValueError):
                return "unreadable"
            if not now or (now.st_dev, now.st_ino) != (opened.st_dev, opened.st_ino):
                return "outside_roots"
            with os.fdopen(fd, "rb", closefd=False) as file:
                data = file.read(MAX_SKILL_FILE_BYTES + 1)
        except OSError:
            return "unreadable"
        finally:
            os.close(fd)
        if len(data) > MAX_SKILL_FILE_BYTES:
            return "too_large"
        if len(data) != content["size_bytes"]:
            return "size_mismatch"
        if hashlib.sha256(data).hexdigest() != content_hash:
            return "hash_mismatch"
        return None


def _label(record):
    identity = record["identity"]
    return identity.get("exposed_name") or identity.get("package_id") or record["asset_id"]


def glossary_keywords(glossary):
    """A keyword stage with no model: the English keywords of each phrase a prompt holds."""

    async def chat(messages, max_tokens):
        text = messages[-1]["content"]
        return " ".join(words for phrase, words in glossary.items() if phrase in text), None

    return chat


def _not_ready(data, name, version):
    return parse_asset_result(
        dict(
            schema_version=2,
            recommendation_id=data["recommendation_id"],
            catalog_revision=data["catalog_revision"],
            host_snapshot_revision=data["host_snapshot_revision"],
            selector=dict(name=name, version=version),
            mechanism="guidance_sync_index",
            outcome="not_ready",
            decision=None,
            candidates=[],
            index_revision=None,
            elapsed_ms=0,
            usage_claims=None,
        )
    ).to_json_object()


async def select(
    value, settings, *, name, version, keywords=None, picker=None, index=None, partial=False
):
    """One SelectionRequestV2 through run_guidance to one SelectionResultV2.

    With a SyncIndex, a select that offers a pair it has not indexed is `not_ready`, or with
    `partial` a ranking of the whole offer labeled `:partial` (spec 0.75): this selector ranks by
    the select's descriptions, so it can rank a pair it has not indexed."""
    data = parse_asset_request(value).data
    unindexed = index is not None and not index.ready(data["catalog"])
    if unindexed and not partial:
        return _not_ready(data, name, version)
    by_key, assets = _guidance_assets(data["catalog"])
    request = parse_guidance_request(_guidance_request(data, assets))
    label = ":partial" if unindexed else ""
    return await _ranked(data, by_key, request, settings, name, version, keywords, picker, label)


async def select_by_revision(value, settings, *, name, version, index, keywords=None, picker=None):
    """One CatalogSelectRequestV1 to one SelectionResultV2 (spec 0.77; RM49).

    It ranks over exactly the records of the revision, as the sync uploaded them, and answers
    `not_ready` for a revision the index does not hold whole."""
    if first_schema_error(_CATALOG_SELECT, value) is not None:
        raise ValueError("invalid select by revision")
    held = index.catalog(value["catalog_ref"])
    if held is None:
        return _not_ready(value, name, version)
    by_key, assets = held
    request = _guidance_request(value, assets)
    return await _ranked(value, by_key, request, settings, name, version, keywords, picker)


def _guidance_assets(records):
    """The records as guidance assets, and each record by its guidance kind and name."""
    by_key = {}
    assets = []
    for record in records:
        key = (record["kind"], clip_bytes(_label(record), MAX_NAME_BYTES))
        if key in by_key:
            # Two records with one name, as two versions of a skill: each stays a choice.
            # A short digest keeps the name inside the limit, however long the asset ID is.
            digest = hashlib.sha256(record["asset_id"].encode("utf-8")).hexdigest()[:12]
            suffix = f" ({digest})"
            key = (key[0], clip_bytes(key[1], MAX_NAME_BYTES - len(suffix.encode())) + suffix)
            if key in by_key:
                continue
        by_key[key] = record
        description = clip_bytes(record["description"], MAX_DESCRIPTION_BYTES)
        assets.append(dict(name=key[1], kind=key[0], description=description))
    return by_key, assets


def _guidance_request(data, assets):
    request = dict(schema_version=1, task_text=data["task_text"], assets=assets)
    # The gateway sends what the user said before as the conversation. A follow-up needs it.
    said = [turn["text"] for turn in data.get("conversation") or [] if turn.get("role") == "user"]
    if said:  # The latest words matter most, so a long text keeps its end.
        request["recent_text"] = clip_end("\n".join(said), MAX_TASK_BYTES)
    return request


async def _ranked(data, by_key, request, settings, name, version, keywords, picker, label=""):
    """The guidance stages over the request's assets, as one SelectionResultV2."""
    outcome = await run_guidance(request, settings, keywords=keywords, picker=picker)
    candidates = []
    for rank, pick in enumerate(outcome["picks"][: data["candidate_limit"]]):
        record = by_key[(pick["kind"], pick["name"])]
        candidates.append(
            dict(
                asset_id=record["asset_id"],
                kind=record["kind"],
                content_hash=record["content_hash"],
                source_version=record["source_version"],
                score=float(len(outcome["picks"]) - rank),
                score_kind="guidance_rank",
                evidence_refs=["/description"],
            )
        )
    elapsed = sum(stage["ms"] for stage in outcome["stages"])
    result = dict(
        schema_version=2,
        recommendation_id=data["recommendation_id"],
        catalog_revision=data["catalog_revision"],
        host_snapshot_revision=data["host_snapshot_revision"],
        selector=dict(name=name, version=version),
        # A failed stage must show in the benchmark evidence, not read as the configured arm.
        mechanism="guidance_"
        + outcome["mechanism"].replace("+", "_")
        + ("_degraded" if outcome["degraded"] else "")
        + label,
        outcome="ranked" if candidates else "no_match",
        decision="choice_required" if candidates else "no_match",
        candidates=candidates,
        index_revision=None,
        elapsed_ms=elapsed,
        usage_claims=None,
    )
    return parse_asset_result(result).to_json_object()


def make_handler(answer, sync=None, feedback=None, catalog=None):
    """A request handler for POST /select, and POST /sync, /feedback and /catalog when given.

    answer(request) gives the select result, sync(request) the sync answer, feedback(request)
    the feedback answer and catalog(request) the answer of a select by catalog revision."""
    routes = {"/select": answer}
    routes |= {"/sync": sync} if sync is not None else {}
    routes |= {"/feedback": feedback} if feedback is not None else {}
    routes |= {"/catalog": catalog} if catalog is not None else {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # Never log a prompt.
            pass

        def do_POST(self):
            size = int(self.headers.get("content-length", 0))
            route = routes.get(self.path)
            if route is None or size > MAX_BODY:
                self.send_error(404 if route is None else 413)
                return
            try:
                body, status = json.dumps(route(json.loads(self.rfile.read(size)))).encode(), 200
            except Exception:
                body, status = b"{}", 500
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--version", default="1")
    parser.add_argument(
        "--keywords", choices=("none", "local", "external", "glossary"), default="none"
    )
    parser.add_argument(
        "--glossary",
        help="with --keywords glossary: a JSON object of phrases and their English keywords",
    )
    parser.add_argument("--picker", choices=("none", "external"), default="none")
    parser.add_argument("--local-url", default="http://127.0.0.1:8033")
    parser.add_argument("--total-ms", type=int, default=60000)
    parser.add_argument("--unpicked-limit", type=int, default=8)
    parser.add_argument(
        "--sync-root",
        action="append",
        default=[],
        help="serve guidance selector sync and read skill files only under this directory",
    )
    parser.add_argument("--inference", choices=("local", "remote"), default="local")
    parser.add_argument(
        "--partial",
        action="store_true",
        help="with --sync-root, rank an offer it has not fully indexed and label it :partial",
    )
    args = parser.parse_args()
    if (args.keywords == "glossary") != bool(args.glossary):
        parser.error("--keywords glossary and --glossary FILE go together")
    settings = GuidanceSettings(
        enabled=True,
        # The glossary takes the place of the local keyword model.
        keywords="local" if args.keywords == "glossary" else args.keywords,
        picker=args.picker,
        total_ms=args.total_ms,
        unpicked_limit=args.unpicked_limit,
    )
    external = None
    if "external" in (args.keywords, args.picker):
        needed = (
            "RELAYMIND_EXTERNAL_BASE_URL",
            "RELAYMIND_EXTERNAL_MODEL",
            # Without the key every model call fails and each case falls back to word match.
            "RELAYMIND_EXTERNAL_API_KEY",
        )
        if missing := [name for name in needed if not os.environ.get(name)]:
            parser.error(f"an external stage needs {', '.join(missing)} in the environment")
        external = external_client(
            SimpleNamespace(
                base_url=os.environ["RELAYMIND_EXTERNAL_BASE_URL"],
                model=os.environ["RELAYMIND_EXTERNAL_MODEL"],
                api_key_env="RELAYMIND_EXTERNAL_API_KEY",
                request_options={"reasoning_effort": "low"},
            )
        )
    local = local_keyword_client(args.local_url) if args.keywords == "local" else None
    keywords = {"local": local, "external": external, "none": None}
    if args.glossary:
        keywords["glossary"] = glossary_keywords(json.loads(Path(args.glossary).read_text("utf-8")))
    picker = external if args.picker == "external" else None

    index = SyncIndex(args.sync_root, args.inference) if args.sync_root else None

    def answer(value):
        return asyncio.run(
            select(
                value,
                settings,
                name=args.name,
                version=args.version,
                keywords=keywords[args.keywords],
                picker=picker,
                index=index,
                partial=args.partial,
            )
        )

    def answer_by_revision(value):
        return asyncio.run(
            select_by_revision(
                value,
                settings,
                name=args.name,
                version=args.version,
                index=index,
                keywords=keywords[args.keywords],
                picker=picker,
            )
        )

    print(f"Serving on http://127.0.0.1:{args.port}/select", file=sys.stderr)
    if index is not None:
        print(f"Serving sync on http://127.0.0.1:{args.port}/sync", file=sys.stderr)
        print(f"Serving feedback on http://127.0.0.1:{args.port}/feedback", file=sys.stderr)
        print(f"Serving catalog on http://127.0.0.1:{args.port}/catalog", file=sys.stderr)
    handle = index.handle if index is not None else None
    handler = make_handler(answer, handle, handle, answer_by_revision if index else None)
    ThreadingHTTPServer(("127.0.0.1", args.port), handler).serve_forever()


if __name__ == "__main__":
    main()
