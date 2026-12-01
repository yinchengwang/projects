---
project: open-webui
feature: mfa
title: MFA 挑战链
page_type: feature
schema_version: 1
refs:
  - path: backend/open_webui/utils/mfa.py
    symbols: [is_mfa_required, matching_step, verify_mfa_challenge, start_mfa_login, cipher, recovery_codes]
---
## 一句话职责

在签发 JWT 之前插入一道 MFA 关卡：用一次性挑战令牌串起「登录 → 验证 TOTP/恢复码 → 签发会话」，并把每一次安全事件写进审计日志。

## 机制是什么

**MFA 模块的核心难题是：第二步请求到来时，怎么知道它属于哪个登录尝试？** open-webui 的答案是「挑战令牌 + 服务端挑战快照」——**令牌只携带用户 ID 与随机串，真正的状态存在数据库的 `Auth.mfa` 字段里**。

`start_mfa_login(auth, auth_method, ...)` 决定走哪条路：`mfa.reset_required` 为真就走 `recover`，已有 `secret` 就走 `verify`，否则走 `enroll`。然后 `new_challenge` 生成形如 `{user_id}.{token_urlsafe(32)}` 的令牌，**服务端只存令牌的 SHA-256 摘要（`token_hash`），不存明文**；挑战快照里写着 `type`、`expires_at`、`auth_method`、`auth_time`、`session_stamp`，以及 OAuth 会话上下文。

**关键设计点：挑战里也带 `session_stamp`。** `load_challenge` 校验时要求 `challenge.session_stamp == auth.session_stamp`——这意味着**密码修改或管理员撤销会话会同时让未完成的 MFA 挑战失效**，和 JWT 撤销共用同一个快照机制。

`is_mfa_required(auth_method, config)` 是关卡开关：ENABLE_MFA 关闭时一律跳过；`oauth` 登录可被 `MFA_ALLOW_OAUTH_BYPASS` 豁免；`trusted_header` 可被 `MFA_ALLOW_TRUSTED_HEADER_BYPASS` 豁免。**这是「按认证来源分级豁免」的显式策略**，而不是隐式行为。

## 怎么实现的

**TOTP 校验 `matching_step` 有一个防重放细节**：它把当前时间片 `current = int(time.time()) // 30` 的前后各一个窗口（`current-1`、`current`、`current+1`）都试一遍，用 `hmac.compare_digest` 做常数时间比较；**但要求 `step > last_step`**——`mfa.last_step` 记录上次成功的时间片，所以**同一个 30 秒窗口内的验证码只能用一次**，即使仍在容许的时间偏移窗口内也不能重放。`consume_factor` 成功后把 `last_step` 写回数据库。

**恢复码走完全不同的路径**：`recovery_codes()` 生成 10 个 `secrets.token_hex(16)`，只存哈希列表 `mfa.recovery_hashes`；使用时 `consume_factor` 从列表里 `remove(digest)`，**一次性消费、不可复用**。

**密钥加密 `cipher()` 用 HKDF 从 `WEBUI_SECRET_KEY` 派生 32 字节 Fernet 密钥**，info 固定为 `b'open-webui/mfa-encryption/v1'`；允许用 `MFA_ENCRYPTION_KEY` 环境变量覆盖，但没有 `WEBUI_SECRET_KEY` 时直接拒绝启动 MFA（`raise ValueError('A persistent WEBUI_SECRET_KEY is required for MFA.')`）。**密钥派生带版本标签，便于将来换算法而不混淆旧数据**。

**`load_challenge` 是一个带重试的乐观并发读**：最多 5 次循环，每次重读 `auth`，校验挑战类型、过期时间、`session_stamp` 与令牌哈希，再校验用户角色。当 `attempt=True`（要消耗一次尝试）时，它先检查 `challenge.attempts >= 5` 抛 429，再查 `mfa.limits['factor']` 的 10 次限流，然后深拷贝 `mfa`、递增 `attempts` 并 `save_mfa`；若保存撞上 409（并发修改），重读 auth 再试。**这是「计数器不能丢」的强要求：验证码尝试次数必须持久化，否则攻击者可以靠并发绕过限流**。

**`verify_mfa_challenge` 成功后清空 `login_challenge`、保存状态、写审计事件**；`confirm_mfa_enrollment` 在登记成功后调用 `save_mfa(auth, mfa, revoke=True)`——**登记/重置会撤销所有旧会话**，因为 MFA 状态变化必须让已有会话重新验证。`record_mfa_event` 把每个事件写三条：结构化日志、`AuditLogEntry`（固定 `audit_level=METADATA`、`verb='MFA'`、URI `/api/v1/auths/mfa`）、可选的应用事件发布。

## 关键取舍

**源码事实：** `backend/open_webui/utils/mfa.py`（454 行）中，`matching_step`（第 83 行）注释与代码显示 `for step in (current, current - 1, current + 1): if step > last_step and hmac.compare_digest(...)`；`cipher`（第 60 行）用 `HKDF(... info=b'open-webui/mfa-encryption/v1')` 派生 Fernet 密钥，无 `WEBUI_SECRET_KEY` 时 `raise ValueError`；`new_challenge`（第 170 行）把 `session_stamp` 写进 `MfaChallenge`；`load_challenge`（第 202 行）的 `for _ in range(5)` 循环在 409 时重读 auth；`verify_mfa_challenge`（第 314 行）与 `confirm_mfa_enrollment`（第 297 行）分别处理验证与登记；`recovery_codes`（第 94 行）生成 10 个哈希。

**架构推论：** 「挑战只存哈希」让数据库泄露不直接等同于可伪造挑战；**代价是明文令牌必须在响应里返回一次且不可恢复**。

**架构推论：** 「挑战带 session_stamp」把 MFA 与 JWT 撤销统一到同一个失效源——**一处变更、两类凭证同时失效**，这是很干净的设计。

**架构推论：** 「`last_step` 防重放」说明作者理解 TOTP 的容许窗口会被滥用——**时间窗口是容错，不是授权重复**。

**架构推论：** 「尝试次数持久化 + 409 重试」把限流计数器当作强一致数据，而不是进程内变量——**支持多副本部署**。

**而有一处主核明显更强：「安全事件的集中查询」。** 主核的审计可从 `pg_stat_activity` 与系统日志关联出「谁、何时、从哪个 IP、执行了什么」；open-webui 的 `record_mfa_event` 写的是 loguru 结构化日志与事件总线，**没有一张像 PG 系统视图那样能直接 SQL 查询的安全事件表**，跨副本关联分析要靠外部日志系统。

对 agent 工程最直接的价值有五条。其一，**「挑战令牌只存哈希」**：agent 的一次性凭证不可落明文。其二，**「挑战绑定会话快照」**：多处凭证共用同一个失效源。其三，**「时间窗口 + last_step 防重放」**：agent 的时效凭证要防重放。其四，**「限流计数器持久化」**：agent 的尝试次数要跨副本一致。其五，**「安全事件要能集中查询」**：agent 的审计不能只靠日志。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/open_webui/utils/mfa.py` | `is_mfa_required` | 按认证来源判定是否需要 MFA |
| `backend/open_webui/utils/mfa.py` | `start_mfa_login` | 登录分岔（verify/recover/enroll） |
| `backend/open_webui/utils/mfa.py` | `matching_step` | TOTP 三窗口校验 + `last_step` 防重放 |
| `backend/open_webui/utils/mfa.py` | `cipher` / `decrypt_secret` | HKDF 派生 Fernet 密钥 |
| `backend/open_webui/utils/mfa.py` | `verify_mfa_challenge` | 验证成功并清空挑战 |
| `backend/open_webui/utils/mfa.py` | `load_challenge` | 挑战快照校验 + 并发重试 |
| `backend/open_webui/utils/mfa.py` | `recovery_codes` | 10 个一次性恢复码哈希 |

## 参考

- [open-webui 源码仓库](https://github.com/open-webui/open-webui)
- [open-webui MFA 源码：backend/open_webui/utils/mfa.py](https://github.com/open-webui/open-webui/blob/main/backend/open_webui/utils/mfa.py)
- [RFC 6238 TOTP](https://datatracker.ietf.org/doc/html/rfc6238)
- [NIST SP 800-63B 认证指南](https://pages.nist.gov/800-63-3/sp800-63b.html)

## 与主核 / AI 的关系

open-webui 的 MFA 挑战链与多模态数据库内核在「**如何在一个多步交互里维持不可伪造、不可重放的状态**」这个问题上同构——而 PG 的事务快照与锁机制是经典答案。

**「挑战令牌只存哈希」在主核里对应 `pg_authid` 的密码存储。** PG 从不保存明文口令，只保存加盐哈希；open-webui 的挑战令牌与恢复码都只存 SHA-256 摘要——**「凭证丢失不等于身份丢失」是共同纪律**。

**「挑战带 session_stamp」在主核里对应 MVCC 快照。** 事务开始时确定的 snapshot 决定它能看到哪些行；MFA 挑战开始时记下的 `session_stamp` 决定它在会话变更后是否仍有效——**「多步流程要绑定开始时的状态版本」**。

**「last_step 防重放」在主核里对应序列（sequence）的单调性。** PG 的 `nextval` 不会回退，open-webui 的 `last_step` 只允许向前推进——**「时间窗口内的重复必须被拒绝」**。

**「限流计数持久化 + 409 重试」在主核里对应行锁与 `SELECT FOR UPDATE`。** 两者都是「并发更新同一个计数器要串行化」——**「限流是共享状态，不能放在进程内存里」**。

**「安全事件集中查询」在主核里有教科书级对应：`pg_stat_activity` / 系统目录。** 主核能把会话、锁、等待事件关联查询，open-webui 的 MFA 事件只在日志与事件总线里——**「安全事件要能像系统表一样被查询」是 agent 工程要补的一课**。

对 agent 工程最直接的价值有五条。其一，**「挑战令牌只存哈希」**：agent 的一次性凭证不可落明文。其二，**「挑战绑定会话快照」**：多处凭证共用同一个失效源。其三，**「时间窗口 + last_step 防重放」**：agent 的时效凭证要防重放。其四，**「限流计数器持久化」**：agent 的尝试次数要跨副本一致。其五，**「安全事件要能集中查询」**：agent 的审计不能只靠日志。
