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

| Assets | Arm | Time to searchable, ms | Sync exchanges | Sync request bytes | Gateway side peak RSS, MiB | Selector double peak RSS, MiB |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1000 | offer | nothing to sync | 0 | 0 | 79 | 71 |
| 1000 | revision | 4516 | 2 | 718547 | 82 | 71 |
| 2000 | offer | nothing to sync | 0 | 0 | 86 | 71 |
| 2000 | revision | 5791 | 4 | 1762260 | 100 | 72 |
| 5000 | offer | nothing to sync | 0 | 0 | 100 | 71 |
| 5000 | revision | 10631 | 10 | 4406852 | 140 | 88 |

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
