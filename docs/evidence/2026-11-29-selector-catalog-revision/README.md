# Selector catalog revision over 1,000, 2,000 and 5,000 assets (2026-11-29)

Spec 0.77, section 7.7 (RM49; AC44; issue 323). A development measurement with a deterministic selector double. It
shows what reaches a selector from a long host catalog and what a request costs. It does not show how well any
model selects, and it is not an acceptance result.

## What ran

- Linux x86-64, 8 CPUs, Python 3.14.4, one run a cell, on a machine that also did other work (load average 1.2 to
  1.4 when the runs ended). No external model, no local model and no credential.
- `python scripts/guidance_catalog_benchmark.py --output-dir <folder>` with its defaults, on the code of this
  change. [`results.json`](results.json) is its output with every request row, and [`summary.md`](summary.md) its
  tables. The files hold no user name, host name or folder.
- The gateway side is the real guidance code: `parse_guidance_request` and `run_guidance`, the real HTTP transport
  to loopback, `GuidanceSync` and `SelectorCatalog`. The harness calls them as the route does and runs each sync
  after its answer.
- The selector is `scripts/guidance_selector_server.py --keywords glossary`, in its own process. It ranks by word
  match over descriptions. For a Chinese request it first reads a fixed word list
  (`evaluation/assets/guidance-catalog/catalog.v1.json`, `glossary`) that gives English keywords for Chinese
  phrases. It is a double, not a model: with those keywords it finds every needed asset that it is given, so any
  loss in the tables is an asset that did not reach it.
- Data: 16 needed assets, 8 skills and 8 tools, each with an English description, one English and one Chinese
  request; 4 workflows that need 2 or 3 of them, in both languages. That is 40 requests, 20 in each language, which
  need 50 assets in all (24 skills and 26 tools). No Chinese request shares a word with any description. The rest
  of each catalog is generated assets that no request needs, with English descriptions, half skills and half tools.
- Sizes 1,000, 2,000 and 5,000 assets. Four orders of the same assets: the needed assets first, the needed assets
  last, and two fixed shuffles. The same 40 requests in every cell.
- Two arms. **offer**: no `guidance.catalog_url`, as before this change; the double keeps nothing and ranks the
  records each select carries. **revision**: with `guidance.catalog_url`; the double keeps an index fed by sync and
  serves `/catalog`.
- Each size and arm ran in a new process with a new selector process, so its memory is its own.
- `tests/test_guidance_catalog_benchmark.py` checks this record on every test run: the tables below and the two
  summary files are what the script renders from the two result files, precision, recall and the latency
  percentiles follow from their request rows, and the short table in `docs/EVIDENCE.md` holds the same numbers.

## Results

"Reached" counts, over the 40 requests, the needed assets that were in the select the selector answered. Macro
precision and macro recall are those of spec 0.74: every pick counts, and a request with no pick scores 0. Latency
is one guidance request from its decoded body to its answer, with the check of the host's list (about 90 ms at
1,000 assets, 175 to 195 ms at 2,000 and 460 to 530 ms at 5,000, in both arms) and without any sync. Request bytes are the
bodies the gateway sent to `/select` and `/catalog` for one request.

| Assets | Arm | Order | Needed skills reached | Needed tools reached | Macro P | Macro R | Macro R, zh | p50 ms | p90 ms | Request bytes p50 | By revision |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1000 | offer | needed_first | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 1981 | 2137 | 568940 | 0/40 |
| 1000 | offer | needed_last | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 2102 | 2327 | 568942 | 0/40 |
| 1000 | offer | shuffled_a | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 2002 | 2157 | 568942 | 0/40 |
| 1000 | offer | shuffled_b | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 1956 | 2077 | 568942 | 0/40 |
| 1000 | revision | needed_first | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 2060 | 2217 | 568942 | 0/40 |
| 1000 | revision | needed_last | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 2054 | 2255 | 568941 | 0/40 |
| 1000 | revision | shuffled_a | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 2009 | 2165 | 568942 | 0/40 |
| 1000 | revision | shuffled_b | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 1997 | 2123 | 568943 | 0/40 |
| 2000 | offer | needed_first | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 2144 | 2368 | 568933 | 0/40 |
| 2000 | offer | needed_last | 12/24 | 13/26 | 0.500 | 0.500 | 0.000 | 2159 | 2328 | 568705 | 0/40 |
| 2000 | offer | shuffled_a | 18/24 | 21/26 | 0.825 | 0.783 | 0.567 | 2093 | 2252 | 570279 | 0/40 |
| 2000 | offer | shuffled_b | 19/24 | 22/26 | 0.875 | 0.833 | 0.667 | 2178 | 2427 | 569977 | 0/40 |
| 2000 | revision | needed_first | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 256 | 336 | 652 | 40/40 |
| 2000 | revision | needed_last | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 259 | 312 | 652 | 40/40 |
| 2000 | revision | shuffled_a | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 253 | 290 | 652 | 40/40 |
| 2000 | revision | shuffled_b | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 266 | 348 | 653 | 40/40 |
| 5000 | offer | needed_first | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 2407 | 2624 | 568934 | 0/40 |
| 5000 | offer | needed_last | 12/24 | 13/26 | 0.500 | 0.500 | 0.000 | 2513 | 2786 | 568705 | 0/40 |
| 5000 | offer | shuffled_a | 13/24 | 13/26 | 0.525 | 0.525 | 0.050 | 2513 | 2697 | 568197 | 0/40 |
| 5000 | offer | shuffled_b | 17/24 | 17/26 | 0.700 | 0.675 | 0.350 | 2568 | 2695 | 574851 | 0/40 |
| 5000 | revision | needed_first | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 613 | 697 | 652 | 40/40 |
| 5000 | revision | needed_last | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 635 | 702 | 651 | 40/40 |
| 5000 | revision | shuffled_a | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 652 | 720 | 652 | 40/40 |
| 5000 | revision | shuffled_b | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 653 | 760 | 650 | 40/40 |

What the table says:

- **1,000 assets.** Both arms send the same select with every record, so nothing differs: a list this long fits one
  select, and `guidance.catalog_url` changes nothing there (0 of 40 answers by revision).
- **Above 1,000 assets without the setting**, every English request still reaches its assets, because word match
  ranks them into the 1,000. A Chinese request shares no word with them, so the select is filled in list order:
  all 25 needed assets of the Chinese requests reach the selector when they stand first, none when they stand last,
  and 14 and 16 of 25 (2,000 assets) or 1 and 9 of 25 (5,000 assets) in the two shuffles. Macro recall on the
  Chinese requests follows: 1.000, 0.000, and 0.567 and 0.667, or 0.050 and 0.350.
- **Above 1,000 assets with the setting**, all 50 needed assets reach the selector in every order, all 160 requests
  of a cell are answered by revision, and macro precision and recall are 1.000 for this double.
- **Bytes.** A select with records is about 569 kB for these short descriptions. A select by revision is about
  650 bytes, 793 bytes at most.
- **Latency.** With records, p50 is 2.0 to 2.6 s here; most of it is building, checking and encoding 1,000 records
  on the gateway side and reading them in the double. By revision, p50 is 0.25 to 0.27 s at 2,000 assets and 0.61 to
  0.65 s at 5,000, of which 0.18 s and about 0.5 s are the check of the host's list, which both arms pay.

### Memory and the time until a new catalog can be searched

"Time to searchable" starts at the first request with a catalog that the gateway and the selector have never seen
and ends at the first answer the selector gives over that catalog: by revision above 1,000 assets, by a select at
1,000. It holds two requests and the sync between them. Peak RSS is the high-water mark of each process; the
gateway side is the harness process, which also holds the four catalogs and all rows.

| Assets | Arm | Time to searchable, ms | Sync exchanges | Sync request bytes | Gateway side peak RSS, MiB | Selector double peak RSS, MiB |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1000 | offer | nothing to sync | 0 | 0 | 79 | 71 |
| 1000 | revision | 4516 | 2 | 718547 | 82 | 71 |
| 2000 | offer | nothing to sync | 0 | 0 | 86 | 71 |
| 2000 | revision | 5791 | 4 | 1762260 | 100 | 72 |
| 5000 | offer | nothing to sync | 0 | 0 | 100 | 71 |
| 5000 | revision | 10631 | 10 | 4406852 | 140 | 88 |

- The offer arm's double keeps no index, so it has nothing to sync. A selector that indexes what it is offered
  cannot be made ready this way above 1,000 assets, because each request's select carries its own 1,000 records.
- At 1,000 assets the revision arm's time is the selector sync of spec 0.72 (`find_missing`, `upload`), not a
  catalog sync.
- At 2,000 and 5,000 assets the first request took 2.3 s and 2.7 s: the select by revision answered `not_ready`,
  and the usual select answered the turn. The catalog sync then sent 2 and 5 pages and uploaded 2,000 and 5,000
  records in 2 and 5 uploads. All four orders are one revision, so this ran once for a size.
- The gateway side used 14 MiB more at 2,000 assets and 40 MiB more at 5,000 than the offer arm, at the peak, which
  is during the sync. The double, which keeps every record of its revisions in memory, used 1 and 17 MiB more.

### A catalog that changed after the sync

After the measured requests, one needed skill was removed from the list, and its Chinese request was asked again.
In the first two cases the harness rewrites the exchange on the way to the selector, so that the selector answers
from the revision it held before the removal: once as it is, which names the old revision, and once renamed to the
revision the gateway asked for, which names the removed skill as a candidate. "Reached the selector" is about the
select that answered the turn.

| Assets | Case | Removed asset reached the selector | Removed asset picked | Answered by revision | Degraded | third_party stage |
| ---: | --- | --- | --- | --- | --- | --- |
| 2000 | stale_revision | no | no | no | yes | failed |
| 2000 | removed_asset_ranked_under_the_new_revision | no | no | no | yes | failed |
| 2000 | removed_asset_before_the_new_sync | no | no | no | no | ok |
| 2000 | removed_asset_after_the_new_sync | no | no | yes | no | ok |
| 5000 | stale_revision | no | no | no | yes | failed |
| 5000 | removed_asset_ranked_under_the_new_revision | no | no | no | yes | failed |
| 5000 | removed_asset_before_the_new_sync | no | no | no | no | ok |
| 5000 | removed_asset_after_the_new_sync | no | no | yes | no | ok |

- The gateway refused both wrong answers, marked the turn degraded, and the usual select of the current list
  answered. The removed skill was never picked.
- An honest selector did not hold the new revision and said `not_ready`; the usual select answered without the
  removed skill. The sync of the new revision then sent only pages, 2 exchanges and 410 kB at 2,000 assets and 5
  exchanges and 1.0 MB at 5,000, with no upload, in 0.7 s and 1.9 s, and the next answer was by revision.

## At the request limit: 20,000 assets

A second run of the same script, `--sizes 20000 --orders needed_first,needed_last`, on the same machine and code:
the largest list one guidance request may hold, in two orders. Its output is
[`results-20000.json`](results-20000.json) and [`summary-20000.md`](summary-20000.md).

| Assets | Arm | Order | Needed skills reached | Needed tools reached | Macro P | Macro R | Macro R, zh | p50 ms | p90 ms | Request bytes p50 | By revision |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 20000 | offer | needed_first | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 4013 | 4214 | 568934 | 0/40 |
| 20000 | offer | needed_last | 12/24 | 13/26 | 0.500 | 0.500 | 0.000 | 4070 | 4345 | 568705 | 0/40 |
| 20000 | revision | needed_first | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 2447 | 2610 | 654 | 40/40 |
| 20000 | revision | needed_last | 24/24 | 26/26 | 1.000 | 1.000 | 1.000 | 2449 | 2660 | 653 | 40/40 |

| Assets | Arm | Time to searchable, ms | Sync exchanges | Sync request bytes | Gateway side peak RSS, MiB | Selector double peak RSS, MiB |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 20000 | offer | nothing to sync | 0 | 0 | 170 | 70 |
| 20000 | revision | 36505 | 40 | 17640435 | 306 | 243 |

| Assets | Case | Removed asset reached the selector | Removed asset picked | Answered by revision | Degraded | third_party stage |
| ---: | --- | --- | --- | --- | --- | --- |
| 20000 | stale_revision | no | no | no | yes | failed |
| 20000 | removed_asset_ranked_under_the_new_revision | no | no | no | yes | failed |
| 20000 | removed_asset_before_the_new_sync | no | no | no | no | ok |
| 20000 | removed_asset_after_the_new_sync | no | no | yes | no | ok |

- The fault and the change are the same as at 5,000 assets: without the setting the Chinese requests reach their
  assets when these stand first and not when they stand last, and with it every needed asset reaches the selector.
- A select by revision is still about 650 bytes. The request takes 2.4 s here, of which about 2.0 s is the check of
  the 20,000 entries of the host's list, which both arms pay.
- The catalog sync is at its limits: 20 pages and 20 uploads, 40 of at most 60 exchanges, 17.6 MB in all. The
  catalog was searchable 36.5 s after the first request, which was answered in 5.7 s through the usual select.
- Memory at the peak: 306 MiB on the gateway side against 170 MiB without the setting, and 243 MiB for the double
  against 70 MiB. The peak is during the sync, which builds, checks and encodes every record once.
- After one needed skill was removed, the sync of the new revision was 20 pages and no upload, 4.1 MB in 6.5 s.

## What this does not show

- **Model quality.** The double ranks by word match with a fixed word list. Its precision and recall of 1.000 say
  that every needed asset it was given was found, on data written so that this holds. They say nothing about a real
  selector or a real model.
- **A real selector's costs.** A selector that embeds each record takes longer to become searchable and uses more
  memory than this double. Its sync time is not measured here.
- **Skill files.** The assets have no `SKILL.md`, so every upload was the record alone, and no file was read.
- **The plugin and a real host.** No OpenClaw turn ran. The host's JSON was not decoded: the latency starts at the
  decoded body.
- **Other platforms.** Linux only. RSS is read from `/proc`, so the script reports "not measured" elsewhere.
- **Long descriptions** and **catalogs with Chinese descriptions**. Neither ran. The 20,000-asset run has two
  orders, not four.
- **Several lists at once.** One list a cell: no two agents with different lists, and no selector that drops a
  revision.
- **Repeats and variance.** One run a cell, on a shared machine. The latencies are single measurements, and the
  two arms did not run at the same time.
- **Concurrency.** One request at a time.
