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
