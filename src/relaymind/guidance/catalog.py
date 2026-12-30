"""Select over a whole authorized catalog by its revision (spec 0.77 section 7.7; RM49, AC44).

Above the offer limit a select carries only the best 1,000 records. Here the gateway names the
exact records of one request by one revision and sends that name in place of the records, to a
selector that synced those records before. The selector still only proposes (RM28): the gateway
admits a candidate only against this request's own records, whatever the selector holds.
"""

import hashlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field

import httpx

from relaymind.canonical import canonical_json
from relaymind.schema_util import (
    StrictValidator,
    first_schema_error,
    freeze_json,
    load_packaged_schema,
)
from relaymind.selection.asset_contract import AssetSelectionRequest, SelectorContext
from relaymind.selection.asset_http import post_json
from relaymind.selection.http import validate_url

from .pipeline import GuidanceSettings, _record

# A select by revision holds no record, so it stays small. A larger body is not sent.
MAX_CATALOG_SELECT_BYTES = 128 * 1024
# Assets whose content hash and record hash are remembered, so an unchanged asset is projected
# once: three times the most assets one request may hold. No asset text is kept.
HASH_CACHE_LIMIT = 60_000
_REQUEST = StrictValidator(
    load_packaged_schema("relaymind.guidance", "catalog_select_request.v1.json")
)
_NO_COUNTS = dict(catalog_selects=0, catalog_not_ready=0, catalog_failed=0)


def record_hash(record: Mapping) -> str:
    """The SHA-256 of the canonical JSON of the exact record: what a revision names."""
    return hashlib.sha256(canonical_json(record).encode("utf-8")).hexdigest()


def _item_key(item: Mapping) -> bytes:
    """A digest of everything a record is projected from. The name and schema carry their
    lengths and the hash is 64 digits or nothing, so two different entries never give one text."""
    name = item["name"]
    schema = canonical_json(item["input_schema"]) if "input_schema" in item else ""
    text = (
        f"{item['kind']}\0{len(name)}\0{name}{item.get('content_hash') or ''}\0"
        f"{len(schema)}\0{schema}\0"
    )
    return hashlib.blake2b(
        (text + item["description"]).encode("utf-8", "surrogatepass"), digest_size=16
    ).digest()


@dataclass(frozen=True)
class CatalogOffer:
    """The exact records of one request under one name.

    `entries` holds `(asset_id, content_hash, record_hash)` sorted by asset ID, and `items` the
    host's own entries by asset ID. A record is built again only when it is needed: to check a
    candidate, or to upload a record the selector is missing.
    """

    revision: str
    entries: tuple[tuple[str, str, str], ...]
    items: Mapping[str, Mapping] = field(repr=False)
    redact: Callable[[str], str] = field(repr=False)

    @property
    def number(self) -> int:
        """The revision as SelectionResultV2 names a catalog: its first 12 digits."""
        return int(self.revision[:12], 16)

    def record(self, asset_id: str) -> dict:
        return _record(self.items[asset_id], self.redact)

    def file(self, asset_id: str) -> dict | None:
        """The skill file the plugin named for this asset, as a sync upload sends it."""
        item = self.items[asset_id]
        return dict(path=item["path"], size_bytes=item["size_bytes"]) if "path" in item else None

    def pairs(self) -> list[dict]:
        """Every offered pair, as selector feedback remembers an offer (RM48)."""
        return [dict(asset_id=a, content_hash=c) for a, c, _ in self.entries]


class _Records(Mapping):
    """This request's records by asset ID, each built when a candidate names it."""

    def __init__(self, offer: CatalogOffer):
        self._offer = offer
        self._built: dict[str, dict] = {}

    def __getitem__(self, asset_id: str) -> dict:
        found = self._built.get(asset_id)
        if found is None:
            if asset_id not in self._offer.items:
                raise KeyError(asset_id)
            found = self._built[asset_id] = self._offer.record(asset_id)
        return found

    def __iter__(self) -> Iterator[str]:
        return iter(self._offer.items)

    def __len__(self) -> int:
        return len(self._offer.items)


class SelectorCatalog:
    """The gateway's side of a select by revision: the remembered hashes, the request and its
    counts. `sync` is the GuidanceSync that sends the catalog pages, or None in a harness."""

    def __init__(
        self,
        settings: GuidanceSettings,
        sync: object | None,
        *,
        transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
    ):
        self.url = validate_url(settings.catalog_url)
        self._sync = sync
        self._transport_factory = transport_factory
        # Per host entry, its content hash and record hash. The hashes hold for one redaction
        # only, so another redactor starts the table again.
        self._hashes: dict[bytes, tuple[str, str]] = {}
        self._redact: Callable[[str], str] | None = None
        self._counts = dict(_NO_COUNTS)

    def status(self) -> dict:
        """The catalog fields of GuidanceSyncStatusV1: counts since start, no asset or text."""
        done = 0 if self._sync is None else self._sync.catalog_synced
        return dict(catalog_enabled=True, **self._counts, catalog_synced=done)

    def count(self, outcome: str) -> None:
        self._counts[f"catalog_{outcome}"] += 1

    def offer(self, assets: Sequence[Mapping], redact: Callable[[str], str]) -> CatalogOffer:
        """Name the exact records of this list. Takes a while for a list it has not seen: run it
        off the event loop. The same assets in any order give the same revision."""
        if redact is not self._redact:
            self._hashes, self._redact = {}, redact
        hashes = self._hashes
        entries, items = [], {}
        for item in assets:
            key = _item_key(item)
            found = hashes.get(key)
            if found is None:
                record = _record(item, redact)
                found = (record["content_hash"], record_hash(record))
                if len(hashes) >= HASH_CACHE_LIMIT:
                    hashes.clear()
                hashes[key] = found
            asset_id = f"host:{item['kind']}:{item['name']}"
            items[asset_id] = item
            entries.append((asset_id, *found))
        entries.sort()
        revision = hashlib.sha256(
            canonical_json([[asset_id, hashed] for asset_id, _, hashed in entries]).encode("utf-8")
        ).hexdigest()
        return CatalogOffer(revision, tuple(entries), items, redact)

    def request(self, offer: CatalogOffer, fields: Mapping) -> tuple[bytes, AssetSelectionRequest]:
        """The CatalogSelectRequestV1 bytes to send, and what an answer is admitted against.

        ValueError when the document is not valid or is above its size limit."""
        document = dict(
            fields,
            schema_version=1,
            catalog_revision=offer.number,
            catalog_ref=dict(revision=offer.revision, records=len(offer.entries)),
        )
        if first_schema_error(_REQUEST, document) is not None:
            raise ValueError("invalid_request")
        payload = canonical_json(document).encode("utf-8")
        if len(payload) > MAX_CATALOG_SELECT_BYTES:
            raise ValueError("select_too_large")
        # Admission reads the answer's IDs and the offered records, and nothing else of a select.
        checked = {
            key: document[key]
            for key in (
                "recommendation_id",
                "catalog_revision",
                "host_snapshot_revision",
                "requested_kinds",
            )
        }
        return payload, AssetSelectionRequest(freeze_json(checked), offered_by_id=_Records(offer))

    async def post(self, payload: bytes, context: SelectorContext) -> object:
        """One strict bounded exchange with the selector, as for a select."""
        return await post_json(
            self.url, payload, context, transport_factory=self._transport_factory
        )
