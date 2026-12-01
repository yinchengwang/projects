---
project: anythingllm
feature: user-auth
title: 多用户与 API Key 鉴权
page_type: feature
schema_version: 1
refs:
  - path: server/models/user.js
    symbols: [User, validations, create, filterFields, checkPasswordComplexity, loggedChanges, usernameRegex, writable]
  - path: server/models/apiKeys.js
    symbols: [ApiKey, makeSecret, create, whereWithUser, uuidAPIKey]
---
## 一句话职责

在模型层把用户账号与 API Key 的校验、脱敏、审计和凭证生成做成集中纪律。

## 机制是什么

AnythingLLM 的单用户/多用户双模式在 `models/` 层落地。`User`（396 行）和 `ApiKey`（99 行）两个对象承担了身份面的核心规则：

- **用户写入白名单**：`User.writable` 列出可通过通用 update 修改的字段（username/password/pfpFilename/role/suspended/dailyMessageLimit/bio），`update()` 会删除不在白名单的键并强制类型转换；
- **校验集中化**：`User.validations` 为 username/role/dailyMessageLimit/bio 各定义一个校验函数，`usernameRegex = /^[a-z][a-z0-9._@-]*$/` 要求小写字母开头、2–64 字符；
- **敏感字段过滤**：`filterFields(user)` 解构去掉 `password` 与 `web_push_subscription_config`，所有对外读取路径（`get`/`where`/`create` 返回）都过这一层；
- **API Key 生成**：`ApiKey.makeSecret()` 用 `uuid-apikey` 的 `create().apiKey`，`create()` 存 `secret` 与 `createdBy`；`whereWithUser()` 把 createdBy 展开成 `{id, username, role}`。

这个设计的重点是**模型层成为唯一真相源**：上层端点不需要重复实现脱敏与校验。

## 怎么实现的

`create()` 先 `checkPasswordComplexity(password)`，用 `joi-password-complexity` 按环境变量配置 min/max/大小写/数字/符号要求（`requirementCount` 默认 0），失败就返回错误；通过后才用 `bcrypt.hashSync(password, 10)` 哈希并 `prisma.users.create`。注意公钥/私钥路径都走 `filterFields`，所以返回的 user 不含密码哈希。

`update()` 的处理顺序值得细看：先读 `currentUser`；若 `updates.username === currentUser.username` 就删除该键（注释「we dont want to break existing users by changing non-username fields」）；遍历 `updates`，只保留 `writable` 里的键，若有对应 `validations` 就先 `castColumnValue(key, value)` 再校验，否则只 cast；密码单独走复杂度检查 + bcrypt；最后 `prisma.users.update` 并 `EventLogs.logEvent('user_updated', { username, changes: loggedChanges(updates, currentUser) }, userId)`。`loggedChanges` 明确排除 `sensitiveFields = ['password']`。

`delete()` 用 `prisma.$transaction` 做两件事：把该用户的 `workspace_chats` 改成 `user_id: null, include: false`，再删用户。docstring 解释了原因：保留聊天但 `include: false` 让它们不混进 sessionless API / Telegram / memory extraction 的上下文——**删除用户不等于删除历史，但要让历史不可见**。

`canSendChat(user)` 实现每日消息限额：admin 或 `dailyMessageLimit === null` 直接放行；否则查 `WorkspaceChats.count({ user_id, createdAt: { gte: new Date(Date.now() - 24h) } })`，小于限额才允许。

`ApiKey.makeSecret` 是一行 `uuidAPIKey.create().apiKey`；`whereWithUser` 逐条把 `createdBy` 换成用户摘要，注释说明它先 `where()` 再查 User。

## 关键取舍

**源码事实：** `server/models/user.js` 定义 `User` 对象；`usernameRegex = /^[a-z][a-z0-9._@-]*$/`；`writable` 数组；`filterFields` 解构去掉 `password` 与 `web_push_subscription_config`；`create` 用 `bcrypt.hashSync(password, 10)`；`update` 注释「If they are not explictly changing the username, do not attempt to validate it」；`loggedChanges` 的 `sensitiveFields = ['password']`；`delete` docstring「Kept chats are excluded from history so they never mix into the context of sessionless API, Telegram or memory extraction」；`checkPasswordComplexity` 用 `joi-password-complexity` 与 `process.env.PASSWORDMINCHAR` 等；`canSendChat` 的 `dailyMessageLimit` 与 24 小时窗口。`server/models/apiKeys.js` 的 `ApiKey.makeSecret()` 用 `uuidAPIKey.create().apiKey`，`whereWithUser` 展开 createdBy。

**架构推论：** 「模型层脱敏」比在每个端点记得脱敏可靠，但 `_get`/`_where` 这类内部方法故意不脱敏，误用会泄露密码哈希。

**架构推论：** 「白名单 + cast」防批量赋值漏洞，代价是新字段必须手动加进 writable。

**架构推论：** 「删用户保留聊天但 include=false」平衡数据保留与上下文隔离，是软删除的一种变体。

**架构推论：** 「API Key 只存 secret 与 createdBy」没有细粒度 scope/过期时间——权限模型较粗。

**而有一处主核明显更强：「权限要有细粒度授权与审计」。** PG 的 `GRANT`/`REVOKE`、`ROLERECORD`、`pg_authid` 与行级安全（RLS）能精确到表/列/行；这里 user 只有三个 role、API Key 没有 scope——**agent 系统的身份粒度显著低于数据库**。

对 agent 工程最直接的价值有五条。其一，**「脱敏集中在模型层」**：agent 的用户数据出口统一过滤。其二，**「白名单写入」**：agent 的工具参数要防批量赋值。其三，**「审计排除敏感字段」**：agent 的日志不能记密码。其四，**「删除用户保留历史但隔离」**：agent 的用户数据要软删除。其五，**「权限细粒度」**：agent 的 API Key 要有 scope。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/models/user.js` | `User` | 用户模型对象（396 行） |
| `server/models/user.js` | `filterFields` / `writable` | 脱敏与写入白名单 |
| `server/models/user.js` | `checkPasswordComplexity` / `create` | 密码校验与 bcrypt 哈希 |
| `server/models/user.js` | `loggedChanges` / `delete` / `canSendChat` | 审计、软删除、消息限额 |
| `server/models/apiKeys.js` | `ApiKey` / `makeSecret` / `whereWithUser` | API Key 生成与展开 |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [用户模型源码](https://github.com/Mintplex-Labs/anything-llm/blob/master/server/models/user.js)
- [PostgreSQL 行级安全文档](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)
- [OWASP 密码存储备忘单](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)

## 与主核 / AI 的关系

`User` / `ApiKey` 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**身份、脱敏与授权如何集中管理**」这个问题上同构，但粒度差距明显。

**「模型层脱敏」对应 PG 的视图与列权限。** `filterFields` 去掉 password 等字段，与 PG 用视图隐藏敏感列、用 `GRANT SELECT (col)` 控制列可见性同构——**「出口统一过滤」**。

**「写入白名单」对应 PG 的 `BEFORE UPDATE` 触发器与列级权限。** writable 数组拒绝非白名单字段，与 PG 拒绝无权限列更新同构。

**「审计排除敏感字段」对应 `pg_audit` / `log_statement`。** `loggedChanges` 排除 password，与审计日志记录语句但不记密码同构。

**「删用户保留聊天 include=false」对应 MVCC 与软删除。** 行还在但对新快照不可见，与 PG 删除后旧事务仍能看到、新事务看不到的可见性规则同构。

**「API Key 无 scope」是差距。** PG 的 `GRANT`/`REVOKE`、RLS 策略、`pg_authid` 能精确到对象与行；这里只有三档 role 和整权 API Key。

对 agent 工程的价值：其一，**「脱敏集中」**：出口统一过滤。其二，**「白名单写入」**：防批量赋值。其三，**「审计去敏」**：日志不记凭证。其四，**「软删除隔离」**：用户历史保留但不可见。其五，**「细粒度授权」**：API Key 要有 scope。
