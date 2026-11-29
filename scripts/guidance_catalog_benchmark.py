#!/usr/bin/env python3
"""What reaches a selector from a long host catalog, and what it costs (RM16, RM49; section 7.7).

Above 1,000 host assets a select carries only the best 1,000 records by word match, filled up in
the order of the host's list. This harness replays the same English and Chinese requests over
catalogs of several sizes and orders, through the real guidance stages and a real loopback
selector, in two arms:

  offer     no `guidance.catalog_url`: every select carries records, at most 1,000
  revision  with `guidance.catalog_url`: above 1,000 assets the selector ranks over every record
            of the request by its catalog revision (spec 0.77)

  python scripts/guidance_catalog_benchmark.py --output-dir out/
  python scripts/guidance_catalog_benchmark.py --output-dir out/ --sizes 1000,2000 \\
      --orders needed_first,needed_last

For each size, arm and order it records how many needed skills and tools reach the selector,
macro precision and macro recall (every pick counts, and a request with no pick scores 0), latency,
bytes per request, memory, and the time until the selector can search a new catalog. Above 1,000
assets it also replays an asset removed from the list after the sync, and a selector that answers
from the revision it held before.

The selector is scripts/guidance_selector_server.py with `--keywords glossary`: a deterministic
double that reads a fixed word list for the Chinese requests. No model and no credential is used.
Development evidence of what reaches a selector, never of how well a model selects.
"""

import argparse
import asyncio
import importlib.util
import json
import math
import os
import platform
import random
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from relaymind.assets.catalog import MAX_OFFER_RECORDS  # noqa: E402
from relaymind.guidance import GuidanceSettings, parse_guidance_request, run_guidance  # noqa: E402
from relaymind.guidance import sync as guidance_sync  # noqa: E402
from relaymind.guidance.catalog import SelectorCatalog  # noqa: E402
from relaymind.guidance.pipeline import is_partial  # noqa: E402
from relaymind.guidance.sync import GuidanceSync  # noqa: E402
from relaymind.selection.asset_http import HttpAssetSelector  # noqa: E402

DATA = ROOT / "evaluation/assets/guidance-catalog/catalog.v1.json"
SIZES = (1000, 2000, 5000)
# A catalog order: where the needed assets stand, or the seed of a shuffle.
ORDERS = dict(needed_first=None, needed_last=None, shuffled_a=323, shuffled_b=2026)
ARMS = ("offer", "revision")
SELECTOR = dict(name="catalog_double", version="1")


def _compare():
    """scripts/guidance_compare.py, for the macro precision and recall of spec 0.74."""
    spec = importlib.util.spec_from_file_location(
        "guidance_compare", ROOT / "scripts/guidance_compare.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_data(path: Path = DATA) -> dict:
    return json.loads(Path(path).read_text("utf-8"))


def load_cases(data: dict) -> list[dict]:
    """One English and one Chinese request per needed asset and per workflow."""
    cases = []
    for asset in data["needed"]:
        for language in ("en", "zh"):
            cases.append(
                dict(
                    case=f"{language}:{asset['name']}",
                    language=language,
                    kind="positive",
                    text=asset[language],
                    expected=[asset["name"]],
                )
            )
    for number, workflow in enumerate(data["workflows"]):
        for language in ("en", "zh"):
            cases.append(
                dict(
                    case=f"complex_{language}:{number}",
                    language=language,
                    kind="workflow",
                    text=workflow[language],
                    expected=list(workflow["needs"]),
                )
            )
    return cases


def needed_assets(data: dict) -> list[dict]:
    return [
        dict(name=a["name"], kind=a["kind"], description=a["description"]) for a in data["needed"]
    ]


def background(data: dict, count: int) -> list[dict]:
    """Deterministic assets that no request needs, half skills and half tools."""
    rng = random.Random(49)
    verbs, nouns = data["background"]["verbs"], data["background"]["nouns"]
    assets = []
    for number in range(count):
        first, second, third = rng.sample(nouns, 3)
        kind = "skill" if number % 2 else "mcp_tool"
        name = f"bg-skill-{number:05d}" if kind == "skill" else f"bg_tool_{number:05d}"
        description = f"{rng.choice(verbs)} {first} and {second} near the {third}, unit {number}."
        assets.append(dict(name=name, kind=kind, description=description))
    return assets


def catalog(data: dict, size: int, order: str) -> list[dict]:
    """`size` assets in one order: the same set for every order of one size."""
    needed = needed_assets(data)
    if size < len(needed):
        raise ValueError(f"a catalog needs at least {len(needed)} assets")
    rest = background(data, size - len(needed))
    if order == "needed_first":
        return [*needed, *rest]
    if order == "needed_last":
        return [*rest, *needed]
    assets = [*needed, *rest]
    random.Random(ORDERS[order]).shuffle(assets)
    return assets


def asset_id(asset: dict) -> str:
    return f"host:{asset['kind']}:{asset['name']}"


def percentile(values: list[float], share: float) -> float | None:
    """The nearest-rank percentile, or None for no value."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def memory_kib(pid: int | None = None) -> dict | None:
    """Resident memory now and at its peak from /proc, or None where there is no /proc."""
    try:
        text = Path(f"/proc/{pid or 'self'}/status").read_text("utf-8")
    except OSError:
        return None
    found = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key in ("VmRSS", "VmHWM"):
            found[key] = int(value.split()[0])
    if set(found) != {"VmRSS", "VmHWM"}:
        return None
    return dict(rss_kib=found["VmRSS"], peak_rss_kib=found["VmHWM"])


class Traffic:
    """Every body the gateway sent to the selector and got back, by path, in order."""

    def __init__(self):
        self.log: list[tuple[str, int, int]] = []
        # Per path, a function from the request JSON to (the JSON to send, a function that
        # changes the answer JSON): how a replayed case scripts a selector that answers wrongly.
        self.rewrite: dict = {}

    def transport(self) -> httpx.AsyncBaseTransport:
        return _Counting(self)

    def since(self, mark: int, *paths: str) -> list[tuple[str, int, int]]:
        return [entry for entry in self.log[mark:] if not paths or entry[0] in paths]


class _Counting(httpx.AsyncBaseTransport):
    def __init__(self, traffic: Traffic):
        self._traffic = traffic
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = request.content
        fix = None
        rewrite = self._traffic.rewrite.get(path)
        if rewrite is not None:
            changed, fix = rewrite(json.loads(body))
            sent = json.dumps(changed).encode("utf-8")
            request = httpx.Request(
                "POST", request.url, content=sent, headers={"Content-Type": "application/json"}
            )
        response = await self._inner.handle_async_request(request)
        data = b"".join([chunk async for chunk in response.stream])
        await response.aclose()
        if fix is not None and response.status_code == 200:
            data = json.dumps(fix(json.loads(data))).encode("utf-8")
        # What the gateway itself built is counted, not a rewritten copy.
        self._traffic.log.append((path, len(body), len(data)))
        headers = {"Content-Type": response.headers.get("content-type", "application/json")}
        return httpx.Response(response.status_code, headers=headers, stream=httpx.ByteStream(data))

    async def aclose(self) -> None:
        await self._inner.aclose()


class Gateway:
    """The gateway's side of one cell: the stages, the selector, the sync and what was sent."""

    def __init__(self, base: str, arm: str, total_ms: int):
        self.traffic = Traffic()
        settings = GuidanceSettings(
            enabled=True, primary="http", url=f"{base}/select", total_ms=total_ms, **SELECTOR
        )
        self.selector = HttpAssetSelector(
            url=f"{base}/select", transport_factory=self.traffic.transport, **SELECTOR
        )
        self.sync = self.catalog = None
        if arm == "revision":
            settings = replace(settings, sync_url=f"{base}/sync", catalog_url=f"{base}/catalog")
            self.sync = GuidanceSync(settings, transport_factory=self.traffic.transport)
            self.catalog = SelectorCatalog(
                settings, self.sync, transport_factory=self.traffic.transport
            )
        self.settings = settings

    async def ask(self, assets: list[dict], text: str) -> dict:
        """One guidance request, from its decoded body to its answer, and what it sent.

        The sync an answer asks for runs after it, as the route does, and is not in `ms`."""
        offered: list[set] = []
        wanted: list = []
        mark = len(self.traffic.log)
        started = time.perf_counter()
        request = parse_guidance_request(dict(schema_version=1, task_text=text, assets=assets))
        parsed = time.perf_counter()
        answer = await run_guidance(
            request,
            self.settings,
            selector=self.selector,
            catalog=self.catalog,
            on_selected=lambda _id, _revision, records: offered.append(
                {record["asset_id"] for record in records}
            ),
            on_sync=(lambda *found: wanted.append(("offer", found))) if self.sync else None,
            on_catalog=(lambda offer: wanted.append(("catalog", offer))) if self.sync else None,
        )
        ended = time.perf_counter()
        selects = self.traffic.since(mark, "/select", "/catalog")
        row = dict(
            picks=[pick["name"] for pick in answer["picks"]],
            mechanism=answer["mechanism"],
            chosen_by=answer["chosen_by"],
            degraded=answer["degraded"],
            stages={stage["stage"]: stage["outcome"] for stage in answer["stages"]},
            ms=round((ended - started) * 1000, 3),
            parse_ms=round((parsed - started) * 1000, 3),
            select_paths=[path for path, _, _ in selects],
            request_bytes=sum(sent for _, sent, _ in selects),
            response_bytes=sum(got for _, _, got in selects),
            # The assets of the select that gave the answer, or nothing when none answered.
            reached=offered[-1] if offered else set(),
        )
        return dict(row=row, wanted=wanted)

    async def run_sync(self, wanted: list) -> None:
        for kind, found in wanted:
            if kind == "catalog":
                await self.sync.run_catalog(found)
            else:
                await self.sync.run(*found)


def by_revision(row: dict) -> bool:
    """The answer came from a select by catalog revision that the gateway admitted."""
    return (
        row["select_paths"] == ["/catalog"]
        and row["chosen_by"] in ("third_party", "none")
        and (row["stages"].get("third_party") == "ok")
    )


def full_answer(row: dict) -> bool:
    """The selector's own full ranking: not a fallback, and not an early or partial answer."""
    answered = row["stages"].get("third_party") == "ok"
    return answered and not row["mechanism"].endswith(":early") and not is_partial(row["mechanism"])


async def warm_up(gateway: Gateway, assets: list[dict], text: str, wait_s: float) -> dict:
    """Ask until the selector answers with its full ranking, syncing after each answer.

    The time from the first request with a catalog the selector has not seen to the first answer
    it gives over that catalog: by revision above the offer limit, by a select at or below it."""
    above = len(assets) > MAX_OFFER_RECORDS
    mark = len(gateway.traffic.log)
    started = time.perf_counter()
    selects = 0
    first_ms = None
    while True:
        asked = await gateway.ask(assets, text)
        row = asked["row"]
        selects += 1
        first_ms = row["ms"] if first_ms is None else first_ms
        ready = full_answer(row) and (by_revision(row) or not above)
        if ready or time.perf_counter() - started >= wait_s:
            break
        await gateway.run_sync(asked["wanted"])
        if not asked["wanted"]:  # Nothing to sync yet, as while a failed sync waits.
            await asyncio.sleep(0.25)
    sync = gateway.traffic.since(mark, "/sync")
    return dict(
        searchable=ready,
        ms=round((time.perf_counter() - started) * 1000),
        first_answer_ms=first_ms,
        requests=selects,
        sync_exchanges=len(sync),
        sync_request_bytes=sum(sent for _, sent, _ in sync),
        # Counts only, as GET /relay/v1/guidance/sync shows them: no asset name or text.
        status=gateway.sync.status(),
    )


def grade(cases: list[dict], rows: list[dict], kinds: dict[str, str]) -> dict:
    """The metrics of one arm, size and order. `kinds` gives each needed asset's kind by name."""
    compare = _compare()
    graded = [
        dict(picks=row["picks"], acceptable=case["expected"], kind=case["kind"])
        | dict(language=case["language"])
        for case, row in zip(cases, rows, strict=True)
    ]
    reach = {kind: [0, 0] for kind in ("skill", "mcp_tool")}
    by_language = {language: [0, 0] for language in ("en", "zh")}
    for case, row in zip(cases, rows, strict=True):
        for name in case["expected"]:
            got = f"host:{kinds[name]}:{name}" in row["reached"]
            for count in (reach[kinds[name]], by_language[case["language"]]):
                count[0] += got
                count[1] += 1
    times = [row["ms"] for row in rows]
    sent = [row["request_bytes"] for row in rows]
    return dict(
        requests=len(rows),
        needed_reached=dict(
            skills=reach["skill"],
            tools=reach["mcp_tool"],
            en=by_language["en"],
            zh=by_language["zh"],
            share=sum(r[0] for r in reach.values()) / sum(r[1] for r in reach.values()),
        ),
        **compare.set_metrics(graded),
        by_language=compare.by_language(graded),
        latency_ms=dict(p50=percentile(times, 0.5), p90=percentile(times, 0.9)),
        parse_ms_p50=percentile([row["parse_ms"] for row in rows], 0.5),
        request_bytes=dict(p50=percentile(sent, 0.5), max=max(sent)),
        response_bytes_p50=percentile([row["response_bytes"] for row in rows], 0.5),
        answered_by_revision=sum(by_revision(row) for row in rows),
        fell_back=sum(row["stages"].get("third_party") != "ok" for row in rows),
        degraded=sum(row["degraded"] for row in rows),
    )


def _public(row: dict) -> dict:
    """A row as it is written: the reached set as a count, not thousands of asset IDs."""
    return {**row, "reached": len(row["reached"])}


async def replay_changes(gateway: Gateway, data: dict, assets: list[dict]) -> list[dict]:
    """A catalog that changed after the sync, and a selector that still answers from before.

    `assets` is a catalog the selector holds. One needed asset is then removed from the list, as
    after an uninstall or a change of what the host makes eligible."""
    gone = data["needed"][0]
    request = gone["zh"]
    before = SelectorCatalog(gateway.settings, None).offer(assets, lambda text: text)
    without = [asset for asset in assets if asset["name"] != gone["name"]]
    outcomes = []

    def record(case: str, asked: dict) -> None:
        row = asked["row"]
        outcomes.append(
            dict(
                case=case,
                removed_asset_picked=gone["name"] in row["picks"],
                removed_asset_reached_selector=asset_id(gone) in row["reached"],
                answered_by_revision=by_revision(row),
                degraded=row["degraded"],
                stages=row["stages"],
                mechanism=row["mechanism"],
                picks=row["picks"],
                ms=row["ms"],
                request_bytes=row["request_bytes"],
            )
        )

    def old_revision(value: dict):
        """Ask the selector for the revision it held before, and pass its answer on as it is."""
        ref = dict(revision=before.revision, records=len(before.entries))
        return dict(value, catalog_ref=ref, catalog_revision=before.number), lambda answer: answer

    def old_ranking_new_name(value: dict):
        """The same, with the answer renamed to the revision the gateway asked for."""
        changed, _ = old_revision(value)
        return changed, lambda answer: dict(answer, catalog_revision=value["catalog_revision"])

    # A selector that still answers from the revision it synced before the asset was removed.
    for case, rewrite in (
        ("stale_revision", old_revision),
        ("removed_asset_ranked_under_the_new_revision", old_ranking_new_name),
    ):
        gateway.traffic.rewrite["/catalog"] = rewrite
        try:
            record(case, await gateway.ask(without, request))
        finally:
            gateway.traffic.rewrite.clear()
    # An honest selector: it does not hold the new revision, so the usual select answers, and
    # after the sync of the new revision it answers by revision without the removed asset.
    asked = await gateway.ask(without, request)
    record("removed_asset_before_the_new_sync", asked)
    mark = len(gateway.traffic.log)
    started = time.perf_counter()
    await gateway.run_sync(asked["wanted"])
    sync = gateway.traffic.since(mark, "/sync")
    record("removed_asset_after_the_new_sync", await gateway.ask(without, request))
    pages = math.ceil(len(without) / guidance_sync.CATALOG_PAGE_RECORDS)
    outcomes[-1]["sync_of_the_new_revision"] = dict(
        ms=round((time.perf_counter() - started) * 1000),
        exchanges=len(sync),
        # Every exchange that is not a page is an upload.
        upload_exchanges=len(sync) - pages,
        request_bytes=sum(sent for _, sent, _ in sync),
    )
    return outcomes


async def run_cell(
    data: dict,
    size: int,
    arm: str,
    orders: list[str],
    base: str,
    *,
    total_ms: int = 60000,
    wait_s: float = 600.0,
    limit: int | None = None,
) -> dict:
    """One size and arm against a selector already serving at `base`."""
    cases = load_cases(data)[:limit] if limit else load_cases(data)
    kinds = {asset["name"]: asset["kind"] for asset in data["needed"]}
    gateway = Gateway(base, arm, total_ms)
    lists = {order: catalog(data, size, order) for order in orders}
    searchable = None
    if arm == "revision":
        searchable = await warm_up(gateway, lists[orders[0]], cases[0]["text"], wait_s)
        if not searchable["searchable"]:
            # Measuring now would report word match under the selector's name.
            raise SystemExit(f"the selector is not searchable: {json.dumps(searchable)}")
    measured = {}
    rows_out = []
    for order in orders:
        rows = []
        for case in cases:
            asked = await gateway.ask(lists[order], case["text"])
            rows.append(asked["row"])
            # A sync wanted during the measured requests still runs after its answer.
            if asked["wanted"]:
                await gateway.run_sync(asked["wanted"])
            rows_out.append(dict(order=order, case=case["case"], **_public(asked["row"])))
        measured[order] = grade(cases, rows, kinds)
    changes = None
    if arm == "revision" and size > MAX_OFFER_RECORDS:
        changes = await replay_changes(gateway, data, lists[orders[0]])
    counts = None
    if gateway.catalog is not None:
        counts = dict(gateway.catalog.status(), **gateway.sync.status())
    return dict(
        size=size,
        arm=arm,
        orders=measured,
        time_to_searchable=searchable,
        changes=changes,
        gateway_counts=counts,
        gateway_memory=memory_kib(),
        rows=rows_out,
    )


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def start_double(arm: str, data_path: Path, folder: Path) -> tuple[subprocess.Popen, str]:
    """The selector double as its own process, so its memory is measured apart."""
    glossary = folder / "glossary.json"
    glossary.write_text(json.dumps(load_data(data_path)["glossary"], ensure_ascii=False), "utf-8")
    port = free_port()
    command = [
        sys.executable,
        str(ROOT / "scripts/guidance_selector_server.py"),
        *("--port", str(port), "--name", SELECTOR["name"], "--version", SELECTOR["version"]),
        *("--keywords", "glossary", "--glossary", str(glossary)),
    ]
    if arm == "revision":
        # An index fed by sync. The offer arm's double keeps nothing: it ranks what a select holds.
        roots = folder / "roots"
        roots.mkdir()
        command += ["--sync-root", str(roots)]
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    process = subprocess.Popen(command, env=env, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return process, f"http://127.0.0.1:{port}"
        except OSError:
            if process.poll() is not None:
                break
            time.sleep(0.1)
    process.kill()
    raise SystemExit("the selector double did not start")


def run_cell_process(args) -> dict:
    """One cell with its own selector double, in this process."""
    with tempfile.TemporaryDirectory() as folder:
        process, base = start_double(args.arm, Path(args.data), Path(folder))
        try:
            cell = asyncio.run(
                run_cell(
                    load_data(Path(args.data)),
                    args.size,
                    args.arm,
                    args.orders.split(","),
                    base,
                    total_ms=args.total_ms,
                    wait_s=args.wait_s,
                    limit=args.limit,
                )
            )
            cell["selector_memory"] = memory_kib(process.pid)
        finally:
            process.kill()
            process.wait()
    return cell


def _mib(memory: dict | None) -> str:
    return "not measured" if memory is None else f"{memory['peak_rss_kib'] / 1024:.0f}"


def _share(pair: list[int]) -> str:
    return f"{pair[0]}/{pair[1]}"


def _number(value: float | None, digits: int = 3) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def table(cells: list[dict]) -> str:
    """The main table: one line per size, arm and order."""
    lines = [
        "| Assets | Arm | Order | Needed skills reached | Needed tools reached | Macro P | Macro R "
        "| Macro R, zh | p50 ms | p90 ms | Request bytes p50 | By revision |",
        "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for cell in cells:
        for order, found in cell["orders"].items():
            reach = found["needed_reached"]
            zh = found["by_language"].get("zh", {}).get("macro_recall")
            lines.append(
                f"| {cell['size']} | {cell['arm']} | {order} | {_share(reach['skills'])} "
                f"| {_share(reach['tools'])} | {_number(found['macro_precision'])} "
                f"| {_number(found['macro_recall'])} | {_number(zh)} "
                f"| {_number(found['latency_ms']['p50'], 0)} "
                f"| {_number(found['latency_ms']['p90'], 0)} "
                f"| {found['request_bytes']['p50']} "
                f"| {found['answered_by_revision']}/{found['requests']} |"
            )
    return "\n".join(lines)


def cost_table(cells: list[dict]) -> str:
    """Memory and the time until a new catalog can be searched: one line per size and arm."""
    lines = [
        "| Assets | Arm | Time to searchable, ms | Sync exchanges | Sync request bytes "
        "| Gateway side peak RSS, MiB | Selector double peak RSS, MiB |",
        "| ---: | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for cell in cells:
        found = cell["time_to_searchable"]
        timing = (
            "nothing to sync | 0 | 0"
            if found is None
            else f"{found['ms']} | {found['sync_exchanges']} | {found['sync_request_bytes']}"
        )
        lines.append(
            f"| {cell['size']} | {cell['arm']} | {timing} | {_mib(cell['gateway_memory'])} "
            f"| {_mib(cell.get('selector_memory'))} |"
        )
    return "\n".join(lines)


def changes_table(cells: list[dict]) -> str:
    lines = [
        "| Assets | Case | Removed asset reached the selector | Removed asset picked "
        "| Answered by revision | Degraded | third_party stage |",
        "| ---: | --- | --- | --- | --- | --- | --- |",
    ]
    for cell in cells:
        for found in cell["changes"] or []:
            lines.append(
                f"| {cell['size']} | {found['case']} "
                f"| {'yes' if found['removed_asset_reached_selector'] else 'no'} "
                f"| {'yes' if found['removed_asset_picked'] else 'no'} "
                f"| {'yes' if found['answered_by_revision'] else 'no'} "
                f"| {'yes' if found['degraded'] else 'no'} "
                f"| {found['stages'].get('third_party')} |"
            )
    return "\n".join(lines)


def environment() -> dict:
    """Where it ran, with no user name, host name or path."""
    return dict(
        system=platform.system(),
        machine=platform.machine(),
        python=platform.python_version(),
        cpus=os.cpu_count(),
        load_average=[round(v, 2) for v in os.getloadavg()] if hasattr(os, "getloadavg") else None,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output-dir", help="Where results.json and summary.md are written.")
    parser.add_argument("--data", default=str(DATA))
    parser.add_argument("--sizes", default=",".join(map(str, SIZES)))
    parser.add_argument("--orders", default=",".join(ORDERS))
    parser.add_argument("--arms", default=",".join(ARMS))
    parser.add_argument("--total-ms", type=int, default=60000)
    parser.add_argument(
        "--wait-s",
        type=float,
        default=600.0,
        help="How long a new catalog may take to become searchable before the run stops.",
    )
    parser.add_argument("--limit", type=int, help="Only the first requests, for a quick run.")
    # One cell in this process, printed as JSON: how the main run isolates memory per cell.
    parser.add_argument("--cell", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--size", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--arm", choices=ARMS, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    unknown = [order for order in args.orders.split(",") if order not in ORDERS]
    if unknown:
        parser.error(f"unknown order: {', '.join(unknown)}")
    if args.cell:
        print(json.dumps(run_cell_process(args), ensure_ascii=False))
        return
    if not args.output_dir:
        parser.error("--output-dir is required")
    cells = []
    for size in map(int, args.sizes.split(",")):
        for arm in args.arms.split(","):
            # A fresh process for each cell, so its peak memory is its own.
            command = [sys.executable, str(Path(__file__).resolve()), "--cell"]
            command += ["--size", str(size), "--arm", arm, "--orders", args.orders]
            command += ["--data", args.data, "--total-ms", str(args.total_ms)]
            command += ["--wait-s", str(args.wait_s)]
            command += ["--limit", str(args.limit)] if args.limit else []
            done = subprocess.run(command, capture_output=True, text=True)
            if done.returncode != 0:
                raise SystemExit(f"cell {size} {arm} failed: {done.stderr.strip()[-2000:]}")
            cells.append(json.loads(done.stdout))
            print(f"done: {size} assets, {arm}", file=sys.stderr)
    report = dict(
        kind="guidance_catalog",
        selector="scripts/guidance_selector_server.py --keywords glossary (a deterministic double)",
        environment=environment(),
        sizes=[int(size) for size in args.sizes.split(",")],
        orders=args.orders.split(","),
        cells=cells,
    )
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), "utf-8")
    summary = "\n\n".join([table(cells), cost_table(cells), changes_table(cells)]) + "\n"
    (out / "summary.md").write_text(summary, "utf-8")
    print(summary)


if __name__ == "__main__":
    main()
