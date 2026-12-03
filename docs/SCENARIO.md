# 公共采购更正公告操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-notice-rules` | version |
| 2 | `activate-notice-rules` | activation |
| 3 | `ingest-amendment` | admitted |
| 4 | `ingest-amendment` | admitted |
| 5 | `authorize-publisher` | control_version |
| 6 | `authorize-publisher` | control_version |
| 7 | `find-amendments` | total, policy_version |
| 8 | `find-amendments` | HTTP 422 |
| 9 | `dispatch-amendment` | status, key |
| 10 | `ingest-amendment` | admitted |
| 11 | `get-amendment` | source |
| 12 | `stage-notice-rules` | version |
| 13 | `activate-notice-rules` | activation |
| 14 | `find-amendments` | total, policy_version |
| 15 | `authorize-publisher` | control_version |
| 16 | `find-amendments` | total |
| 17 | `activate-notice-rules` | activation, version |
| 18 | `find-amendments` | total, policy_version |
| 19 | `ingest-amendment` | admitted |
| 20 | `find-amendments` | total |
| 21 | `dispatch-history` | 动作执行成功 |
