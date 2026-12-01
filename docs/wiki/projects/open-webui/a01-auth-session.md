---
project: open-webui
feature: auth-session
title: JWT 会话与撤销
page_type: feature
schema_version: 1
refs:
  - path: backend/open_webui/utils/auth.py
    symbols: [get_current_user, create_token, is_valid_token, get_current_user_by_api_key, revoke_user_tokens, create_session_response]
---
## 一句话职责

签发带服务端快照的 JWT，并在每个请求上把令牌与数据库里的会话状态对比，让密码修改、MFA 重置能立刻作废旧令牌，而不必等到 `exp` 到期。

## 机制是什么

**open-webui 的会话机制解决的是一个 JWT 天生的问题：令牌一旦签出，在过期前服务端就「管不着」了。** 但它又想保留 JWT 无状态的可伸缩性——所以走了一条中间路线：**令牌自包含，但每次都查一次服务端快照**。

核心设计有三层：

- **`create_token(data, expires_delta)`**：在标准 JWT 载荷之上塞进 `jti`（uuid4）与 `iat`（签发时间），算法固定 `HS256`，密钥来自 `WEBUI_SECRET_KEY`。**`jti` 是后面做「按令牌撤销」的锚点**。
- **`is_valid_token(decoded, redis)`**：每个请求都要过的一道闸。它先验持久状态：把载荷里的 `session_stamp` 和数据库 `Auths` 里的 `session_stamp` 对比，**不等就直接判假**；再验 `typ` 只能取 `session` / `automation` / `subagent`；若有 `sid` 还要查 `AuthSessions` 表是否仍有效且未过期；若是 `session` 类型还要看 MFA 是否已验证。最后才轮到可选的 Redis 撤销检查。
- **`revoke_user_tokens`**：用户级撤销——直接把数据库里的 `session_stamp` 换掉，并断开该用户所有 WebSocket 会话。**因为 `is_valid_token` 每次都比对这个字段，改一次就全局生效**。

**这就是「服务端失效快照」的精髓：撤销不靠维护一个黑名单，而靠改变一个令牌里已经写下的值。** 令牌里带着 `session_stamp`，服务端手里握着同一个值；一旦服务端改了值，所有旧令牌自动失效，连 Redis 都不需要。

## 怎么实现的

**`get_current_user` 是整个认证链的汇聚点**，它是一个 FastAPI 依赖，按顺序做三件事。

第一，**取令牌**。先看 `Authorization` 头里的 `HTTPBearer` 凭证，其次看 `token` cookie，最后看 `request.state.token`（由中间件为 `x-api-key` 设置）。三处都没有就抛 401。

第二，**分流**。以 `sk-` 开头的是 API Key，交给 `get_current_user_by_api_key`：它查用户、检查 `auth.enable_api_keys` 配置、检查用户权限、并且用 `request.scope['path']`（原始 ASGI 路径，**注释明确写着 "not spoofable via Host header (CVE-2026-48710)"**）做端点白名单校验。其余走 JWT：`decode_token` 解出载荷，`is_valid_token` 做上面那套校验，再 `Users.get_user_by_id` 取用户，还可选校验可信邮箱头 `WEBUI_AUTH_TRUSTED_EMAIL_HEADER` 是否与用户邮箱一致。

第三，**回填请求状态**。解析出的用户写到 `request.state.user`，`auth_type` 记为 `jwt` 或 `api_key`，JWT 分支还把 claims 写到 `request.state.claims`。**这段注释点明了意图："Scope-backed, so outer middleware (audit) can reuse the resolved user"**——让审计中间件复用已解析的用户，避免重复跑一遍 JWT 解码、Redis 撤销检查、数据库查询与 last-active 写入。

**签发侧 `create_session_response` 也有防并发的快照检查**：它拿调用方传进来的 `auth` 快照，和当前数据库里的 `auth` 再比一次 `session_stamp`，不一致就抛 409 "Authentication changed. Please sign in again."。**这是乐观并发控制**：登录过程中若管理员改了 MFA，签发会被拒绝，而不是签出一个基于陈旧状态的令牌。令牌载荷里明确写了 `typ='session'`、`auth_method`、`auth_time`、`session_stamp`、`mfa_verified`。

**撤销侧 `invalidate_token` 用 Redis 存 `jti` 黑名单，TTL 设为令牌剩余寿命**；但它先调 `is_valid_token` 确认令牌本身还有效，注释写着 "Revoked tokens must not be able to disconnect newer sessions"——**防止一个已经失效的旧令牌反过来把用户的新会话踢下线**。Redis 故障时策略是「失败即接受」：`revocation_log` 带一个每分钟一条的 `RateLimitFilter`，记录警告后仍返回 True，优先保可用性；而数据库失败则是「失败即关闭」——两种故障的取舍故意不同。

## 关键取舍

**源码事实：** `backend/open_webui/utils/auth.py`（774 行）中，`create_token`（第 225 行）在注释里写道 "Let this token open only the doors it should, and have the good manners to expire before overstaying its welcome."，注入 `jti` 与 `iat`；`is_valid_token`（第 269 行）docstring 写明 "Check persistent account revocation, then optional Redis per-token revocation. Database failures fail closed. Redis failures retain the existing availability policy."，其中 `if decoded.get('session_stamp') != auth.session_stamp: return False` 是撤销的核心；`revoke_user_tokens`（第 368 行）调用 `Auths.revoke_sessions_by_user_id` 后 `await disconnect_user_sessions(user_id)`；`get_current_user_by_api_key`（第 512 行）用 `request.scope['path']` 并注明 "(CVE-2026-48710)"；`create_session_response` 的 `current.session_stamp != auth.session_stamp` 抛 409。

**架构推论：** 「令牌带快照、每次比对」把 JWT 从纯无状态变成「廉价有状态」——**换来的是即时撤销能力**，代价是每次请求一次数据库读（作者已用 `get_auth` 集中并尽量复用）。

**架构推论：** 「数据库失败关闭、Redis 失败接受」是**按数据可信度分级**的故障策略：持久状态是撤销的最终真相，不能冒险；Redis 只是加速层，故障时可降级。

**架构推论：** 「API Key 端点校验放在依赖里而非中间件」——注释明确说这样"applies regardless of how the API key was transported"，**把安全规则放在唯一收口点**，避免多种传输路径绕过。

**架构推论：** 「乐观并发的 409 检查」把登录过程当成一次事务：**签发前重读快照**，避免陈旧状态签出幽灵会话。

**而有一处主核明显更强：「撤销的可观测性」。** 主核的 `pg_stat_activity` 能列出每个后端的状态与 `wait_event_type`，`pg_locks` 能看到当前锁，`VACUUM FULL` 的行为有明确的生命周期；而 open-webui 的令牌撤销是一次 `session_stamp` 赋值，**「谁在什么时候撤销了哪些会话、为什么」只能通过零散的日志推断，没有一个像 `pg_stat_activity` 那样的系统视图能直接查询**。

对 agent 工程最直接的价值有五条。其一，**「令牌要带服务端快照」**：agent 的长期凭证要能即时撤销。其二，**「撤销靠改快照而非维护黑名单」**：一次状态变更全局生效。其三，**「故障策略按数据分级」**：持久存储失败关闭、缓存失败降级。其四，**「安全规则放唯一收口点」**：避免多入口绕过。其五，**「撤销要可观测」**：agent 的凭证生命周期要能查询。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/open_webui/utils/auth.py` | `create_token` | 注入 `jti`/`iat` 的 JWT 签发 |
| `backend/open_webui/utils/auth.py` | `is_valid_token` | 会话快照 + MFA + Redis 撤销校验 |
| `backend/open_webui/utils/auth.py` | `get_current_user` | 认证依赖收口点（JWT / API Key 分流） |
| `backend/open_webui/utils/auth.py` | `get_current_user_by_api_key` | API Key 权限与端点白名单校验 |
| `backend/open_webui/utils/auth.py` | `revoke_user_tokens` | 用户级会话撤销（改数据库快照） |
| `backend/open_webui/utils/auth.py` | `invalidate_token` | 按 `jti` 写 Redis 黑名单（带 TTL） |
| `backend/open_webui/utils/auth.py` | `create_session_response` | 登录签发 + 乐观并发 409 检查 |

## 参考

- [open-webui 源码仓库](https://github.com/open-webui/open-webui)
- [open-webui 认证源码：backend/open_webui/utils/auth.py](https://github.com/open-webui/open-webui/blob/main/backend/open_webui/utils/auth.py)
- [RFC 7519 JSON Web Token](https://datatracker.ietf.org/doc/html/rfc7519)
- [OWASP JWT 安全备忘单](https://cheatsheetseries.owasp.org/cheatsheets/JSON_Web_Token_for_Java_Cheat_Sheet.html)

## 与主核 / AI 的关系

open-webui 的会话撤销与多模态数据库内核在「**如何在一个长生命周期的凭证上表达「已失效」**」这个问题上同构——而 PG 有 `pg_stat_activity` 与 MVCC 快照两套现成答案。

**「JWT 带 session_stamp、每次比对」在主核里有精确对应：MVCC 的快照可见性。** PG 每个事务拿一个 snapshot，`xmin`/`xmax` 决定一行对当前事务是否可见；open-webui 的令牌带 `session_stamp`，服务端的当前值决定这个令牌是否可见——**「凭证携带快照标识，服务端用当前状态裁决」是同一套思路**。但 PG 的快照是事务级的、有完整可见性规则，open-webui 只有一个字段的相等比较。

**「按 jti 的 Redis 黑名单」在主核里对应 `pg_locks` 的锁表。** 两者都是「当前活跃对象的临时登记表」，都带生命周期（TTL / 事务结束）。**「临时失效状态要有自动回收」是共同纪律**。

**「API Key 端点白名单用 request.scope['path']」在主核里对应 `pg_settings.source` 的严谨性。** PG 会明确记录每个配置的来源（配置文件、ALTER SYSTEM、命令行），open-webui 明确选原始 ASGI 路径而非可被 Host 头伪造的值——**「安全判断要基于不可伪造的来源」**。

**「数据库失败关闭、Redis 失败接受」在主核里对应 `synchronous_commit` 的取舍。** PG 允许在持久性与吞吐之间 explicit 取舍，open-webui 按数据角色分别选了不同策略。

**「撤销的可观测性」在主核里有教科书级对应：`pg_stat_activity` / `pg_locks` / `EXPLAIN ANALYZE`。** 主核能回答「现在有哪些会话、在等什么、执行到哪一步」，open-webui 的令牌撤销没有等价视图——**这是 agent 工程要补的一课**。

对 agent 工程最直接的价值有五条。其一，**「令牌带服务端快照」**：agent 的长期凭证要能即时撤销。其二，**「撤销靠改快照而非维护黑名单」**：一次状态变更全局生效。其三，**「故障策略按数据分级」**：持久存储失败关闭、缓存失败降级。其四，**「安全规则放唯一收口点」**：避免多入口绕过。其五，**「撤销要可观测」**：agent 的凭证生命周期要能查询。
