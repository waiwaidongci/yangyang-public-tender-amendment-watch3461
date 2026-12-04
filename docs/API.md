# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 分批派送

`plan-dispatch-batch`、`dispatch-batch` 与 `dispatch-batch-status` 面向同一渠道内
同一订阅受众的号码额派送。`criteria` 使用 `topics`（1–50 个订阅主题）、`sector`
与 `audience`；`quota` 为 1–200 的名额总数，包含已发公告占用的名额。

- `plan-dispatch-batch` 只读：返回 `held`（既有公告及仍有效的原命中主题）、
  `selected`（当前入选及各自 `coverage`/`score_sum`/`token`）与 `selection` 摘要。
- `dispatch-batch` 在单个写事务内重算当前入选并签发；`selection` 与计划不一致时
  返回 409 `candidate_stale`。`keys`/`tokens` 只作为偏好，始终只发当前入选。
  同一 `(channel, client, client_ref)` 重试返回原回执，输入不同则 409
  `reference_conflict`。
- `dispatch-batch-status` 按 `batch`、`receipt` 或 `client`+`client_ref` 回读：
  `receipts` 为原回执，`current` 为当天仍有效的覆盖与重排结果。既有
  `dispatch-status` 与 `revoke-dispatch` 同样接受分批回执。
