"""Guidance selector sync (spec 0.72 section 7.7; RM47, AC42).

After an answer whose third-party selector said `not_ready`, the gateway tells the selector which
records the host offered and uploads only the ones it is missing. A skill body reaches the
selector only as the plugin's file path, which the selector reads itself. The gateway never reads,
hashes or logs a body, and a sync changes no answer: any failure ends it quietly.

A catalog sync (spec 0.77; RM49, AC44) sends the entries of one catalog revision in pages and
uploads the records the selector is missing, in the same one slot and under the same wait.
"""

import asyncio
import hashlib
import math
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence

import httpx

from relaymind.assets.catalog import validate_asset_record
from relaymind.canonical import canonical_json
from relaymind.schema_util import StrictValidator, first_schema_error, load_packaged_schema
from relaymind.selection.asset_contract import SelectorContext
from relaymind.selection.asset_http import post_json
from relaymind.selection.http import validate_url

FEEDER_ID = "guidance"
# Encoding up to 1,000 records takes a while; above this many, other requests keep the loop.
_THREAD_ABOVE = 200
# Pairs a selector rejected without a file; the oldest is dropped first (spec 0.72).
MAX_REJECTED = 10_000
# Asset IDs whose current target is remembered: the selector keeps one version of each asset, so
# only the last accepted record of an ID tells a stuck upload from a switch (spec 0.72).
MAX_TARGETS = 10_000
# After a failed sync none starts for this long, doubled for each failure in a row, up to the cap.
FIRST_WAIT_S = 30.0
MAX_WAIT_S = 600.0
# Entries in one page of a catalog sync, the most one sync exchange may carry (spec 0.77). A
# request holds at most 20,000 assets, so a catalog sync is at most 20 pages and 60 exchanges.
CATALOG_PAGE_RECORDS = 1000
# Catalog revisions whose sync completed; the oldest is dropped first (spec 0.77).
MAX_DONE_REVISIONS = 64
_RESPONSE = StrictValidator(
    load_packaged_schema("relaymind.guidance", "asset_sync_response.v1.json")
)


def _key(record: Mapping) -> tuple[str, str]:
    return record["asset_id"], record["content_hash"]


def _target(record: Mapping) -> str:
    """The version a record makes current: the SHA-256 of the exact record, its hash included."""
    return hashlib.sha256(canonical_json(record).encode()).hexdigest()


async def exchange(
    url: str,
    document: Mapping,
    *,
    seconds: float,
    clock: Callable[[], float],
    transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
) -> dict:
    """One selector exchange: a valid AssetSyncResponseV1 of the same operation, or an error."""
    if len(document.get("assets", ())) > _THREAD_ABOVE:
        payload = (await asyncio.to_thread(canonical_json, document)).encode()
    else:
        payload = canonical_json(document).encode()
    # wait_for bounds the whole exchange; the transport needs no clock of its own.
    answer = await asyncio.wait_for(
        post_json(
            url, payload, SelectorContext(clock, lambda: None), transport_factory=transport_factory
        ),
        seconds,
    )
    if (
        first_schema_error(_RESPONSE, answer) is not None
        or answer["operation"] != document["operation"]
    ):
        raise ValueError("invalid_sync_response")
    return answer


def _catalog_uploads(offer, pairs: list, hashes: Mapping, send_files: bool) -> list[dict]:
    """The upload items of the missing pairs of one page, each checked before it is sent.

    A record is built again from the host's entry, so it must still be a valid AssetRecordV1 and
    still be the record its entry names; else the sync fails and nothing wrong is uploaded."""
    uploads = []
    for pair in pairs:
        record = offer.record(pair[0])
        validate_asset_record(record)
        if _target(record) != hashes[pair]:
            raise ValueError("record_changed")
        file = offer.file(pair[0]) if send_files else None
        uploads.append(
            dict(
                record=record,
                content=None if file is None else dict(kind="file", **file),
                record_hash=hashes[pair],
            )
        )
    return uploads


class GuidanceSync:
    """At most one sync at a time; a sync wanted while one runs is skipped."""

    def __init__(
        self,
        settings,
        *,
        transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.url = validate_url(settings.sync_url)
        self.allow_remote = settings.sync_allow_remote
        self.exchange_s = settings.sync_ms / 1000
        self._transport_factory = transport_factory
        self._clock = clock
        self._running = False
        self._failures = 0
        self._not_before = 0.0
        self._rejected: OrderedDict[tuple[str, str], None] = OrderedDict()
        # Per asset ID, the target the selector last accepted; the least recently updated is first.
        self._targets: OrderedDict[str, str] = OrderedDict()
        # The last sync whose find_missing was answered: counts only, never an asset (RM16, RM47).
        # A running sync fills `_current`; the status shows it only once that sync ends.
        self._current: dict | None = None
        self._last = self._nothing()
        # The last inference a selector exchange reported, or None before any, and when it was
        # reported (spec 0.75; RM48).
        self.inference: str | None = None
        self.inference_at = 0.0
        # Catalog revisions whose sync completed, and how many such syncs since start (RM49).
        self._done: OrderedDict[str, None] = OrderedDict()
        self.catalog_synced = 0

    def status(self) -> dict:
        """GuidanceSyncStatusV1 for `GET /relay/v1/guidance/sync`."""
        wait_ms = math.ceil(max(0.0, self._not_before - self._clock()) * 1000)
        return dict(
            schema_version=1,
            enabled=True,
            running=self._running,
            **self._last,
            consecutive_failures=self._failures,
            retry_after_ms=wait_ms,
        )

    async def run(self, catalog: Sequence[Mapping], files: Mapping[str, Mapping]) -> None:
        """Sync the offered records; `files` holds each skill file's path and size by asset ID.

        Never raises (a cancellation goes through)."""
        if self._running or self._clock() < self._not_before:
            return
        self._running, self._current = True, None
        try:
            progress = await self._sync(catalog, files)
        except Exception:  # The answer is already sent; a failed sync changes nothing.
            # Without an answered find_missing this sync counted nothing (spec 0.72).
            self._last = dict(self._current or self._nothing(), last_outcome="failed")
            self._wait()
        else:
            self._last = self._current
            if progress:
                self._failures, self._not_before = 0, 0.0
            else:  # Asking on every not_ready would get the same answer again.
                self._wait()
        finally:
            self._running, self._current = False, None

    async def run_catalog(self, offer) -> None:
        """Sync one catalog revision, a `CatalogOffer`, in pages (spec 0.77; RM49).

        It takes the one sync slot and keeps the wait, like `run`. Never raises (a cancellation
        goes through)."""
        if self._running or self._clock() < self._not_before:
            return
        self._running, self._current = True, None
        try:
            complete = await self._sync_catalog(offer)
        except Exception:  # The answer is already sent; a failed sync changes nothing.
            self._last = dict(self._current or self._nothing(), last_outcome="failed")
            self._wait()
        else:
            self._last = self._current
            # A revision synced before and asked for again was not kept by the selector.
            again = offer.revision in self._done
            if complete:
                self.catalog_synced += 1
                self._done[offer.revision] = None
                self._done.move_to_end(offer.revision)
                while len(self._done) > MAX_DONE_REVISIONS:
                    self._done.popitem(last=False)
            if complete and not again:
                self._failures, self._not_before = 0, 0.0
            else:  # A rejected record, or a revision the selector lost: not on every turn.
                self._wait()
        finally:
            self._running, self._current = False, None

    async def _sync_catalog(self, offer) -> bool:
        """Every page of the revision, and after each the records the selector is missing.

        True when every page was answered and no record is left rejected: only then can the
        selector hold the revision."""
        entries = offer.entries
        pages = [
            entries[start : start + CATALOG_PAGE_RECORDS]
            for start in range(0, len(entries), CATALOG_PAGE_RECORDS)
        ]
        current = None
        complete = True
        for number, page in enumerate(pages, start=1):
            found = await self._exchange(
                "catalog_page",
                [dict(asset_id=a, content_hash=c, record_hash=r) for a, c, r in page],
                catalog=dict(
                    revision=offer.revision, records=len(entries), page=number, pages=len(pages)
                ),
            )
            hashes = {(asset_id, content_hash): hashed for asset_id, content_hash, hashed in page}
            missing = [_key(pair) for pair in found["missing"]]
            chosen = set(missing)
            if len(chosen) != len(missing) or not chosen <= hashes.keys():
                raise ValueError("invalid_sync_response")
            inference = found["inference"]
            self.learn_inference(inference)
            if current is None:
                self._current = current = dict(self._nothing(), last_outcome="nothing_missing")
            current["last_inference"] = inference
            current["missing"] += len(chosen)
            if not chosen:
                continue
            current["last_outcome"] = "synced"
            # A pair rejected without a file would be rejected again; a new hash is a new pair.
            known = chosen & self._rejected.keys()
            current["rejected"] += len(known)
            complete = complete and not known
            chosen -= known
            if not chosen:
                continue
            # A selector that sends text to remote inference gets no file unless allowed.
            send_files = inference == "local" or self.allow_remote
            # Building and checking up to 1,000 records takes a while.
            uploads = await asyncio.to_thread(
                _catalog_uploads, offer, sorted(chosen), hashes, send_files
            )
            complete = not await self._send(current, uploads) and complete
        return complete

    async def ask_inference(self, pairs: list[dict]) -> str | None:
        """Learn the selector's inference with a find_missing of these pairs, uploading nothing.

        Feedback needs it before it sends anything (spec 0.75; RM48). The question takes the one
        sync slot and keeps the wait after a failure, so it is None while a sync runs or that wait
        lasts; a failed question starts the wait like a failed sync, and raises."""
        if self._running or self._clock() < self._not_before:
            return None
        self._running = True
        try:
            _, inference = await self._find_missing(pairs)
        except Exception:
            self._wait()
            raise
        finally:
            self._running = False
        return inference

    async def _find_missing(self, pairs: list[dict]) -> tuple[set[tuple[str, str]], str]:
        """The missing pairs and the inference of a valid find_missing answer, else an error.

        Only a valid answer, whose missing pairs were offered and do not repeat, teaches the
        inference (spec 0.75)."""
        found = await self._exchange("find_missing", pairs)
        missing = [_key(pair) for pair in found["missing"]]
        chosen = set(missing)
        if len(chosen) != len(missing) or not chosen <= {_key(pair) for pair in pairs}:
            raise ValueError("invalid_sync_response")
        self.learn_inference(found["inference"])
        return chosen, found["inference"]

    def learn_inference(self, inference: str) -> None:
        """Remember what a valid selector exchange reported, and when (spec 0.75; RM48)."""
        self.inference, self.inference_at = inference, self._clock()

    @staticmethod
    def _nothing() -> dict:
        return dict(
            last_outcome="none",
            last_inference=None,
            missing=0,
            accepted=0,
            rejected=0,
            files_sent=0,
        )

    def _wait(self) -> None:
        self._failures += 1
        wait = min(MAX_WAIT_S, FIRST_WAIT_S * 2 ** min(self._failures - 1, 10))
        self._not_before = self._clock() + wait

    async def _sync(self, catalog: Sequence[Mapping], files: Mapping[str, Mapping]) -> bool:
        """One sync; False when it made no progress (spec 0.72): every record it uploaded is the
        current target of its asset ID, or every missing pair was rejected before."""
        chosen, inference = await self._find_missing(
            [dict(asset_id=r["asset_id"], content_hash=r["content_hash"]) for r in catalog]
        )
        known = chosen & self._rejected.keys()
        self._current = current = dict(
            last_outcome="nothing_missing" if not chosen else "synced",
            last_inference=inference,
            missing=len(chosen),
            accepted=0,
            rejected=len(known),
            files_sent=0,
        )
        # A pair rejected without a file would be rejected again; a new hash is a new pair.
        chosen -= known
        if not chosen:
            return not known
        records = [record for record in catalog if _key(record) in chosen]
        # A selector reports a pair whose indexing failed as missing again (spec 0.72): sending its
        # current target again is no progress. Any other record switches the asset's version, a
        # return to an earlier one included (hashes A, B, A), and that is progress.
        progress = any(self._targets.get(r["asset_id"]) != _target(r) for r in records)
        # A selector that sends text to remote inference gets no file unless the operator allows it.
        send_files = inference == "local" or self.allow_remote
        uploads = [
            dict(
                record=record,
                content=dict(kind="file", **files[record["asset_id"]])
                if send_files and record["asset_id"] in files
                else None,
            )
            for record in records
        ]
        await self._send(current, uploads)
        return progress

    async def _send(self, current: dict, uploads: list[dict]) -> set[tuple[str, str]]:
        """Upload, and once more without content what was rejected with a file.

        The pairs left rejected. An item of a catalog sync names its record by `record_hash`,
        which is the record's target."""
        current["files_sent"] += sum(1 for item in uploads if item["content"])
        chosen = {_key(item["record"]) for item in uploads}
        rejected = await self._upload(uploads)
        # A pair the selector could not take with its file may still be indexed from its record.
        again = [
            dict(item, content=None)
            for item in uploads
            if item["content"] and _key(item["record"]) in rejected
        ]
        retrying = {_key(item["record"]) for item in again}
        sent = {_key(item["record"]): item for item in uploads}
        left = rejected - retrying
        self._remember(current, sent, chosen - rejected, left)
        if again:
            rejected = await self._upload(again)
            self._remember(current, sent, retrying - rejected, rejected)
            left |= rejected
        return left

    def _remember(self, current: dict, sent: Mapping, accepted: set, rejected: set) -> None:
        """Keep confirmed results even if a later upload in the same sync fails.

        `sent` maps each uploaded pair to its upload item: an accepted record becomes the target
        of its asset ID, and a rejection leaves that ID with no known target."""
        current["accepted"] += len(accepted)
        current["rejected"] += len(rejected)
        for pair in rejected:
            self._rejected[pair] = None
            self._targets.pop(pair[0], None)
        for pair in accepted:
            item = sent[pair]
            self._targets[pair[0]] = item.get("record_hash") or _target(item["record"])
            self._targets.move_to_end(pair[0])
        while len(self._rejected) > MAX_REJECTED:
            self._rejected.popitem(last=False)
        while len(self._targets) > MAX_TARGETS:
            self._targets.popitem(last=False)

    async def _upload(self, uploads: list[dict]) -> set[tuple[str, str]]:
        """Upload, and return the pairs the selector rejected. One result for each pair sent."""
        answer = await self._exchange("upload", uploads)
        results = [_key(result) for result in answer["results"]]
        if len(set(results)) != len(results) or set(results) != {
            _key(i["record"]) for i in uploads
        }:
            raise ValueError("invalid_sync_response")
        return {_key(r) for r in answer["results"] if r["status"] == "rejected"}

    async def _exchange(self, operation: str, assets: list, **more) -> dict:
        document = dict(
            schema_version=1, operation=operation, feeder_id=FEEDER_ID, assets=assets, **more
        )
        return await exchange(
            self.url,
            document,
            seconds=self.exchange_s,
            clock=self._clock,
            transport_factory=self._transport_factory,
        )
