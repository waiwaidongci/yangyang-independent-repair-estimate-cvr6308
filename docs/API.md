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

## 交账动作

| 动作 | 用途 |
| --- | --- |
| `plan-intake-settlement` | 只读试算：给出每柜最低/最高收件只数及两端整份分账、全批成数范围，并按重盖柜数逐档给出最小最大改动与可兑现分账。条对不上时返回 `status:"rejected"` 与不可约的冲突条号。 |
| `sign-intake-settlement` | 按 `limits` 落款，写入范围、分账与实际重盖柜数；`batch`/`previous` 沿用原批的已盖章只数。 |
| `stamp-intake-settlement` | 凭单号给一柜盖章；同一柜重试同数不重复入账，换数报 409。 |
| `read-intake-settlement` | 回读落款时的范围、分账、各柜上下限与实际盖章的柜；`live` 给出含新条新章后的当前结论。 |

入参：`counters[{key,quotes,signed}]`、`notes[{id,counters,received}]`、
`limits{max_restamps,max_change}`。每批至多八柜、每柜一至十张报价、至多十二张条。
