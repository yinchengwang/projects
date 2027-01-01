---
project: postgres
feature: auth-methods
page_type: feature
schema_version: 2
refs:
  - path: src/backend/libpq/auth.c
    symbols: [ClientAuthentication, sendAuthRequest, CheckPasswordAuth]
  - path: src/backend/libpq/auth-scram.c
    symbols: [scram_exchange]
---

# 认证方法

<figure class="wiki-viz" data-viz="postgres-k07-auth-methods" data-kind="flow-chart" data-title="认证方法"></figure>

## 一句话职责


服务端按 pg_hba.conf 选定的方法向客户端发送认证请求，并用口令散列、SASL 交换或外部系统校验连接身份。

讲客户端认证方法的实现：ClientAuthentication 的分派与 clientcert 前置、sendAuthRequest 的报文出口、明文口令/MD5/SCRAM 的校验与防用户枚举、cert 与 clientcert 语义、peer/PAM/LDAP 等外部认证。

## 先讲个场景

HBA（见上一页）为这个连接选定了一种认证方法，比如 `scram-sha-256` 或 `cert`。现在 `ClientAuthentication` 要真的执行它：给客户端发认证请求（`AUTH_REQ_PASSWORD`、`AUTH_REQ_MD5`、`AUTH_REQ_SASL`……），读客户端回复，校验凭据，通过则发送 `AUTH_REQ_OK` 进入会话，失败则发 `ErrorResponse` 并终止这个后端进程。

PostgreSQL 支持一串方法，可以分成几类：**口令类**（明文 `password`、`md5` 挑战、基于 HMAC 的 `scram-sha-256`）、**证书类**（`cert`，客户端证书由 TLS 握手校验、这里做主体名匹配；以及 `clientcert` 选项 `verify-ca`/`verify-full`）、**系统用户类**（Unix socket 上的 `peer`、TCP 上查询对端 `ident` 服务的 `ident`）、**外部系统类**（`PAM`、`BSD auth`、`LDAP`、`RADIUS`、`gss`/`sspi`），以及不做校验的 `trust` 和直接拒绝的 `reject`。

这些方法的实现有几个共同的关注点。其一是「**不泄露角色是否存在**」：用户不存在或口令过期时，服务器仍然把认证流程完整跑一遍（SCRAM 用 `doomed` 标记、照样计算 proof），并且失败消息也不区分具体原因 —— 目的是不让攻击者通过行为或耗时差异枚举用户。其二是「**协议层的统一出口**」：所有方法都用 `sendAuthRequest` 发 `AuthenticationRequest` 消息，其中 `AUTH_REQ_OK` 和 `AUTH_REQ_SASL_FIN` 特意不立即 flush，留到服务端准备接受查询时一起发。其三是「**明文口令依赖传输层**」：`password` 方法就是把口令明文发过去，安全性只能靠 SSL/TLS。

## 数据结构长什么样



### `Port` 上的认证状态

认证相关的信息挂在 `Port`（每个连接的会话状态）上：`user_name`（用户声明的角色名）、`database_name`、`hba`（选中的 `HbaLine`，其中有 `auth_method` 与 `auth_arg`）、`ssl`（`SSL *`，用于判断是否加密）、`gss`、`raddr`/`laddr`、以及认证过程中产生的状态 —— `peer_cert_valid`（TLS 握手是否验证了客户端证书）、`peer_cert_subject`/`peer_cert_dn`（证书主体）、`has_scram_keys` 与 `scram_ClientKey`/`scram_ServerKey`（SCRAM 完成后供通道绑定用的密钥）、`authn_id`（认证身份，经 `set_authn_id` 设置）。`ClientAuthInProgress`（一个全局布尔）在认证期间为真：它影响 `elog` 是否把低于 `ERROR` 的消息发给客户端（见 j10）。

### `UserAuth` 枚举与 HBA 的记录

`UserAuth` 枚举（在 `hba.h`/`libpq-be.h` 相关头文件里）列出所有方法：`uaTrust`、`uaReject`、`uaImplicitReject`、`uaPassword`、`uaMD5`、`uaSCRAM`、`uaCert`、`uaIdent`、`uaPeer`、`uaPAM`、`uaBSD`、`uaLDAP`、`uaRADIUS`、`uaGSS`、`uaSSPI`、`uaOAuth` 等。HBA 匹配的结果就是一个 `HbaLine`（含 `auth_method` 与 `auth_arg`）。`ClientAuthentication` 通过 `switch (port->hba->auth_method)` 分派；有些方法（如 LDAP、PAM）需要 `auth_arg` 里的参数（URL、服务名等）。

### `Password_encryption` 与 pg_authid 里的口令格式

角色口令存在 `pg_authid.rolpassword` 里，其格式由 `Password_encryption` GUC 决定：`scram-sha-256` 时形如 `SCRAM-SHA-256$<iterations>:<salt>$<StoredKey>:<ServerKey>`（Base64 编码的 salt 与密钥）；`md5` 时形如 `md5<32 位十六进制>`。认证侧用 `get_role_password` 读出 `rolpassword`，据其前缀/格式判断用户实际的口令类型 —— `CheckPWChallengeAuth` 正是在此基础上决定走 MD5 还是 SCRAM 挑战（HBA 允许 md5 且口令是 MD5 格式 → MD5，否则 SCRAM）。`scram_verify_plain_password`、`md5_crypt_verify` 之类函数做具体比对。

### `SCRAM_State`：SCRAM 的状态机数据

SCRAM 的服务器端状态是一个 `SCRAM_State`（在 `auth-scram.c` 中 `palloc`）：`state`（`SCRAM_AUTH_INIT`、`SCRAM_AUTH_SALT_SENT`、`SCRAM_AUTH_FINISHED` 三个枚举值之一）、`iterations`（迭代数，来自 `rolpassword`）、`salt` 与 `saltlen`、`client_nonce`/`server_nonce`（或拼接后的 `full_nonce`）、`ClientKey`/`StoredKey`/`ServerKey`（各 32 字节，来自 `rolpassword` 或认证过程中算出）、`client_first_message_bare`/`client_final_message_without_proof`（用于计算 `AuthMessage`）、`doomed`（注定失败标记）、`channel_binding` 相关状态（`cbind_flag`、`tls_server_end_point` 等）。这些状态在多个 `scram_exchange` 调用之间保留 —— 因为 SCRAM 是多轮交互，服务器必须记住上一轮发出去的 nonce 与 salt。

### `AUTH_REQ_*` 方法号与报文

`AuthenticationRequest` 消息（后端 → 前端）以一个 4 字节的方法号开头：`AUTH_REQ_OK`（0，通过）、`AUTH_REQ_PASSWORD`（3，要明文口令）、`AUTH_REQ_MD5`（5，要 MD5 响应，后跟 4 字节 salt）、`AUTH_REQ_SASL`（10，开始 SASL，后跟以 NUL 分隔的机制名列表）、`AUTH_REQ_SASL_CONT`（11，SASL 继续数据）、`AUTH_REQ_SASL_FIN`（12，SASL 结束数据）、`AUTH_REQ_GSS`（7）、`AUTH_REQ_GSS_CONT`（8）、`AUTH_REQ_SSPI`（9）。客户端回的密码类消息是 `PasswordMessage`（`'p'`），SASL 响应通过 `SASLInitialResponse`（含机制名与初始响应）和 `SASLResponse`（继续数据）消息。`sendAuthRequest` 的参数可以带一个 C 字符串或二进制数据（`areq` 的附加数据长度由方法决定：MD5 带 4 字节 salt，SASL 带机制名列表）。

### 口令散列在 `pg_authid` 里的表示

`pg_authid.rolpassword` 的格式：SCRAM 是 `SCRAM-SHA-256$<iterations>:<base64(salt)>$<base64(StoredKey)>:<base64(ServerKey)>`；旧格式是 `md5<32 hex>`；明文用户口令在目录里永远不存（`rolvaliduntil` 等字段另计）。`get_role_password` 返回 `rolpassword` 的字符串（拷贝到 `CurrentMemoryContext`）以及 `password` 是否过期；`isMD5` 判断格式，`scram_verify_plain_password` 校验明文，`scram_build_secret` 用于生成新散列（口令管理一侧）。认证侧只读取，不修改。

### `HbaLine.auth_arg` 与认证参数

HBA 行在认证方法名之后还可以带参数（`pg_hba.conf` 里方法名后面的字段）。它们在 `HbaLine` 里由 `auth_arg` 保存：对 `ldap` 是 `ldapurl`/`ldapprefix`/`ldapsuffix`/`ldapbasedn`/`ldapbinddn`/`ldapbindpasswd`/`ldapsearchattribute`/`ldaptls` 等一组字符串；对 `pam` 是 `pamservice`；对 `cert` 是 `clientcert` 选项（`verify-ca`/`verify-full`）与 `map`（`pg_ident.conf` 里的映射名）。这些参数被 `ClientAuthentication` 或具体方法读取（如 `CheckLDAPAuth` 用 `port->hba->ldapurl`），所以认证方法的配置也全部来自 HBA 记录，而不是额外的文件。

## 机制是什么


认证发生在连接建立、数据库与用户已知之后：`ClientAuthentication` 从 `Port` 取已匹配的 HBA 记录，按其中的 `auth_method` 分派到具体校验例程。方法覆盖口令类（明文口令、MD5 挑战、SCRAM-SHA-256）、外部系统类（PAM、BSD auth、LDAP）、基于传输层的证书校验，以及 trust/reject 这类不做凭据校验的条目。

本机制只负责“这个连接声明的用户是否通过身份校验”，不负责 HBA 规则的解析与匹配顺序（那是 `hba.c` 的职责）、不负责角色权限与 ACL 判定、也不负责会话建立后的对象访问控制。证书链本身的校验发生在 TLS 握手阶段；本机制只消费其结论并把 HBA 的 `clientcert` 选项语义落实为通过或致命错误。

另一条边界是“凭据存储”：用户口令散列的生成与 `pg_authid` 中的格式由口令管理路径维护，认证侧只做读取与比对。也正因如此，认证失败的具体原因不会原样回传给客户端，源码把这一约束贯穿到各方法内部以避免泄露角色是否存在。

认证方法这一层的输入是「已匹配的 HBA 记录 + 连接上已知的用户名」：`ClientAuthentication` 按 `port->hba->auth_method` 分派，先处理 `clientcert` 的前置条件（要求校验证书但没加载根证书、或握手未验证通过 → `FATAL`），再进入具体方法。方法之间共享一个报文出口 `sendAuthRequest`（发 `AuthenticationRequest` 并 flush，例外是 `AUTH_REQ_OK` 与 `AUTH_REQ_SASL_FIN`）；共享一个收尾：成功后（若 `clientcert == clientCertFull` 或方法为 `uaCert`）调 `CheckCertAuth` 做主体名匹配，按 `log_connections` 记日志，最后发 `AUTH_REQ_OK`。失败走 `auth_failed`（发 `ErrorResponse`、`FATAL` 结束本后端）。两条贯穿各方法的安全原则：**失败原因不外泄**（用户不存在也完整执行、不提示具体原因）、**明文口令仅依赖传输层加密**。

## 怎么实现的


1. `ClientAuthentication` 先调 `hba_getauthmethod(port)` 取得本连接匹配的 HBA 记录（文件已在别处解析过），随后处理 `clientcert` 前置条件：若要求校验客户端证书但未加载根证书库，直接 `FATAL`；若已加载但 `peer_cert_valid` 为假，也 `FATAL`，因为握手阶段本该已中止该连接。
2. 按 `auth_method` 分派。`uaReject` 与 `uaImplicitReject` 直接以 FATAL 报错，并带上加密状态描述（GSS 加密、SSL 加密或无加密）；`uaTrust` 与 `uaCert` 走 `STATUS_OK`；`uaPeer`/`uaIdent`/`uaPAM`/`uaBSD`/`uaLDAP` 各有独立实现；`uaMD5` 与 `uaSCRAM` 共用 `CheckPWChallengeAuth` 按用户实际口令类型再分流；`uaPassword` 走 `CheckPasswordAuth`。
3. `sendAuthRequest` 是所有方法的报文出口：组装 `PqMsg_AuthenticationRequest`、写入 4 字节方法号与可选附加数据，然后 `pq_flush`。例外是 `AUTH_REQ_OK` 与 `AUTH_REQ_SASL_FIN`——这两个不立即 flush，源码注释说明它们要等到服务端准备接受查询时才一起发出。
4. 明文口令路径 `CheckPasswordAuth` 先发 `AUTH_REQ_PASSWORD`，用 `recv_password_packet` 读应答。该函数校验报文类型为 `PqMsg_PasswordMessage`、检查包长度与字符串长度一致、拒绝空口令，并且不对口令做任何字符集转换，也不把口令写入日志。
5. `CheckPasswordAuth` 用 `get_role_password` 取散列，交给 `plain_crypt_verify` 比对；若散列是 MD5 格式则额外排一条弃用告警，成功后调用 `set_authn_id` 记录认证身份。注意这个方法本身接受明文传输，安全性取决于传输层是否加密。
6. MD5/SCRAM 路径由 `CheckPWChallengeAuth` 统一入口：先取散列并据其类型（或用户不存在时退化为 `Password_encryption` 配置）决定实际执行哪种挑战。只有在 HBA 允许 md5 且用户确实持有 MD5 散列时才用 `CheckMD5Auth`（随机 4 字节 salt 随请求下发），其余一律走 SCRAM。用户不存在或口令过期时仍完整走一遍流程，只为不让客户端区分“用户不存在”和“口令错误”。
7. SCRAM 的交互核心是 `scram_exchange`，由 SASL 机制框架按消息驱动：客户端未在 `SASLInitialResponse` 里附带初始响应时，服务端先回一个空挑战；随后 `SCRAM_AUTH_INIT` 解析 client-first 并构造 server-first（含 salt、迭代数与 nonce），状态推进到 `SCRAM_AUTH_SALT_SENT`；下一轮解析 client-final、校验 nonce 与 client proof，成功则构造 server-final 并置 `SCRAM_AUTH_FINISHED`。
8. 空消息、长度与串长不一致、nonce 不匹配都按协议违规抛错。源码注释强调 client proof 的计算即使在“注定失败”的 mock 认证中也要照做，用于削弱通过耗时判断角色是否存在的时序攻击。成功时把 `ClientKey`/`ServerKey` 抄入 `MyProcPort` 并置 `has_scram_keys`，供后续通道绑定使用。
9. 分派结束后还有两处统一收尾：若状态成功且 HBA 要求 `clientcert=verify-full`（或方法本身是 cert），再调 `CheckCertAuth` 做主体名匹配；随后按 `log_connections` 记录认证方法与 HBA 来源行，最后成功发 `AUTH_REQ_OK`，失败走 `auth_failed`。SASL 的 abandoned 状态用 `FATAL_CLIENT_ONLY`，以便不产生服务端日志。

要点补充：**`recv_password_packet`** 读客户端的 `PasswordMessage`，检查类型与包长度、拒绝空口令、不做字符集转换、不写日志，把口令放进一个 `palloc` 的字符串。**`plain_crypt_verify`**：从 `pg_authid` 读出 `rolpassword`，若它是 MD5 格式则算 `md5(password + username)` 的十六进制与存储值比较（同时发弃用告警）；若是 SCRAM 格式则用 `scram_verify_plain_password`（PBKDF2 从明文推出 StoredKey 比对）；否则报错。**`CheckMD5Auth`**：发 `AUTH_REQ_MD5` 加 4 字节随机 salt，读客户端响应，用存储的 MD5 散列再次哈希并常数时间比较；成功后 `set_authn_id`。**SCRAM 的状态与函数**：`scram_init` 建状态（`SCRAM_State`，`state` 字段是 `SCRAM_AUTH_INIT`/`SALT_SENT`/`FINISHED`）、`read_client_first_message`、`build_server_first_message`、`read_client_final_message`、`verify_client_proof`、`build_server_final_message`；`scram_exchange` 负责按当前状态驱动。**防枚举**：`CheckPWChallengeAuth` 在 `get_role_password` 为空时按 `Password_encryption` 造一个假口令（`doomed = true`），照常执行完整交互（SCRAM 侧仍做 proof 计算）。**`CheckCertAuth`**：取客户端证书的主体 CN（`port->peer_cert_subject` 之类），与数据库角色名比较（按 `pg_ident.conf` 映射规则或直接匹配）；不匹配则 `FATAL`。**外部认证**：`CheckPAMAuth`（PAM 会话与对话）、`CheckLDAPAuth`（构造 LDAP bind 请求）、`CheckRADIUSAuth`、`CheckGSSAuth`/`CheckSSPIAuth`、`CheckPeerAuth`（取 `SO_PEERCRED` 的 uid，反查用户名）、`CheckIdentAuth`（TCP 929 端口 ident 服务）。**`auth_failed`**：发错误消息（不区分原因）并 `ereport(FATAL)`。

## 一次操作里数据怎么变


走一遍 SCRAM 认证的完整交互（这是最常用的密码认证方式）。

`ClientAuthentication` 取到 `port->hba->auth_method == uaSCRAM`，调 `CheckPWChallengeAuth`。它先 `get_role_password(port->user_name, ...)` 取 `rolpassword`。假设用户存在且口令是 `SCRAM-SHA-256$4096:...`，于是走 SCRAM：`CheckSCRAMAuth` 先通过 `sendAuthRequest(port, AUTH_REQ_SASL, "SCRAM-SHA-256 SCRAM-SHA-256-PLUS ", ...)` 告诉客户端可用的 SASL 机制，然后进入消息循环，每条消息交给 `scram_exchange`。

客户端发来 `SASLInitialResponse`（机制名 + client-first 消息：`n,,n=alice,r=<clientnonce>`）。`scram_exchange` 处于 `SCRAM_AUTH_INIT`：它解析 client-first，取出用户名（应为 alice）、客户端 nonce；从 `rolpassword` 中解析出 salt 与迭代数；生成自己的 server nonce；构造 server-first：`r=<clientnonce><servernonce>,s=<base64 salt>,i=<iterations>`；状态推进到 `SCRAM_AUTH_SALT_SENT`，把它作为 `AuthenticationSASLContinue` 发回客户端。

客户端算出口令的 `SaltedPassword = PBKDF2(HMAC-SHA-256, password, salt, iterations)`，进而算出 `ClientKey = HMAC(SaltedPassword, "Client Key")`、`StoredKey = SHA256(ClientKey)`、`AuthMessage = client-first + "," + server-first + "," + client-final-without-proof`、`ClientSignature = HMAC(StoredKey, AuthMessage)`、`ClientProof = ClientKey XOR ClientSignature`，发来 `SASLResponse` 里的 client-final（含 `c=biws`（通道绑定信息）、`r=<nonce>`、`p=<base64 ClientProof>`）。`scram_exchange` 处于 `SCRAM_AUTH_SALT_SENT`：校验 nonce 与之前的一致、校验 `c=` 的 GS2 header 与机制匹配；用服务器存的 `StoredKey` 重算 `ClientSignature` 与 `ClientKey`（`ClientKey = ClientProof XOR ClientSignature`），再检查 `SHA256(ClientKey) == StoredKey` —— 不等则失败。相等则算出 `ServerSignature = HMAC(ServerKey, AuthMessage)`，构造 server-final（`v=<base64 ServerSignature>`），状态置 `SCRAM_AUTH_FINISHED`，把 ClientKey/ServerKey 存入 `MyProcPort`（`has_scram_keys = true`），发 `AuthenticationSASLFinal`（`AUTH_REQ_SASL_FIN`）。

客户端验证 server signature（证明服务器确实知道密码）。然后 `ClientAuthentication` 收尾：`sendAuthRequest(port, AUTH_REQ_OK, ...)`（不立即 flush），按 `log_connections` 写日志，返回。若用户不存在，`CheckPWChallengeAuth` 仍用 `Password_encryption` 造一个假的 `rolpassword`（含一个随机 salt 与固定迭代数），完整跑一遍并最终失败 —— 客户端看到的时序/交互与「口令错误」相同。

### 两种失败路径的数据变化

**口令错误**：`scram_exchange` 在 `SCRAM_AUTH_SALT_SENT` 阶段算出 `ClientKey` 后比较 `SHA256(ClientKey)` 与存储的 `StoredKey`，不等 → 仍构造一个随机的 `ServerSignature` 发回（让客户端看到的响应与成功时同样像「服务器在验证」，但不成功）→ 抛出 `FATAL` 并走 `auth_failed`。`auth_failed` 发的 `ErrorResponse` 只写「password authentication failed for user "..."」这类文字，不区分「用户不存在」与「口令错误」。该消息用 `FATAL` 级别（进程退出），在 `ClientAuthInProgress` 为真时会发给客户端（`ERROR` 及以上在认证期间才允许发给客户端，见 j10）。

**用户不存在**：`get_role_password` 返回 NULL，`CheckPWChallengeAuth` 用 `Password_encryption` 的当前值造一个假散列（`doomed = true`，SCRAM 的 salt 随机、迭代数为默认值），然后照常 `CheckSCRAMAuth` 完整交互：服务器发 `AUTH_REQ_SASL`、处理 client-first、发 server-first（带随机 salt 与迭代数）……所以从客户端的视角，「不存在的用户」与「存在但口令错误的用户」的交互完全一样；最终都失败。

**连接后记录的认证身份**：认证成功后 `set_authn_id` 把 `port->user_name`（以及认证方法）记入 `Port` 的 `authn_id`（用于审计日志与 `pg_stat_activity.backend_xid` 之外的字段，视版本而定）；SCRAM 还把 `ClientKey`/`ServerKey` 抄进 `MyProcPort` 并置 `has_scram_keys`，供后续的通道绑定（例如 `scram-sha-256-plus` 的 `tls-server-end-point`）。随后 `ClientAuthentication` 返回，`BackendInitialize` → `InitPostgres` 继续建立数据库连接。

## 边界与常见误解

- **误解：认证失败的消息会告诉客户端具体原因。** 不会。源码刻意避免泄露「角色是否存在」等信息（用户不存在也完整走流程、失败消息统一）。
- **误解：SCRAM 在网络上传输口令或口令散列。** 不。它传 nonce 与 proof（基于 HMAC 的挑战响应），服务器也以 `ServerSignature` 证明自己知道口令。
- **误解：`cert` 认证一定检查证书主体名。** 不一定。主体名匹配取决于 `clientcert` 选项（`verify-full`）或方法本身是 `uaCert`；`verify-ca` 只要求证书链有效。
- **误解：`password` 方法加密传输口令。** 不。它明文传口令，必须靠 TLS 保护（`recv_password_packet` 不做字符集转换、不记录口令）。
- **误解：口令散列在认证时生成。** 不。散列的生成与 `pg_authid` 里的格式由口令管理路径（`CREATE ROLE ... PASSWORD`、`ALTER ROLE` 等）维护；认证侧只读取与比对。
- **误解：MD5 认证与 SCRAM 由 HBA 行直接决定。** HBA 只决定「允许哪一类」；`CheckPWChallengeAuth` 还会看用户口令在目录里的实际格式（若用户是 MD5 散列且 HBA 允许 md5，则做 MD5 挑战；否则走 SCRAM）。
- **边界**：本页只讲「身份校验」的方法实现。HBA 规则的解析与匹配（k06）、角色权限与 ACL 判定、会话建立后的访问控制都在别的页面。

## 关键取舍

- 源码事实：`sendAuthRequest` 对 `AUTH_REQ_OK` 与 `AUTH_REQ_SASL_FIN` 不 `pq_flush`，其它方法号立即 flush。放弃“一律立即 flush”换取把认证成功消息与后续就绪消息合并，减少一次网络往返；代价是这两个方法号的消息可能延迟到服务端准备就绪时才可见。
- 源码事实：`CheckPWChallengeAuth` 在 `get_role_password` 返回空时仍按 `Password_encryption` 虚构一种口令类型并完整执行认证流程，SCRAM 侧则通过 `doomed` 标记与照常计算 proof 来收尾。放弃“用户不存在就立刻失败”换取客户端无法从行为差异推断角色存在性，代价是这类连接会多消耗一次完整的散列与交换开销。
- 源码事实：`ClientAuthentication` 把 `uaCert` 与 `uaTrust` 归到同一个成功分支，再在收尾处按 `clientcert == clientCertFull` 或 `auth_method == uaCert` 触发 `CheckCertAuth`。放弃在分派处直接返回证书校验结果，换取“证书校验只在需要时发生”的集中判断；代价是证书方法的语义分散在两处，阅读时必须看完整函数才知全貌。
- 源码事实：`recv_password_packet` 拒绝空口令（`buf.len == 1`）并在包长与串长不一致时报协议违规。源码注释说明 MD5/SCRAM 本来也依赖建角色时禁止空口令，但仍保留此处检查，是为了覆盖 PAM、LDAP 这类把口令交给外部系统的方法；放弃“只信任存储侧约束”换取外部认证方法也有一致的最低门槛。
- 架构推论：认证方法的分派集中在一个 switch 上，使新增方法必须同时处理“报文如何发、凭据如何收、失败如何记”三件事。若改为每个方法独立注册表，仍需保证 abandoned/EOF 这类跨方法状态不被漏处理，因此当前形态更利于统一收尾；这一点在源码中没有显式论证。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/libpq/auth.c` | `ClientAuthentication` | 取 HBA 方法、前置校验客户端证书、按方法分派并统一收尾认证结果 |
| `src/backend/libpq/auth.c` | `sendAuthRequest` | 构造并发送认证请求报文，按方法号决定是否立即 flush |
| `src/backend/libpq/auth.c` | `CheckPasswordAuth` | 明文口令方法的请求、接收、散列比对与成功后记录认证身份 |
| `src/backend/libpq/auth-scram.c` | `scram_exchange` | 按状态推进 SCRAM 的 client-first/client-final 交换并校验 proof |

- `src/backend/libpq/auth.c`：`ClientAuthentication`、`sendAuthRequest`、`recv_password_packet`、`CheckPasswordAuth`、`CheckPWChallengeAuth`、`CheckMD5Auth`、`CheckSCRAMAuth`、`CheckCertAuth`、`CheckPeerAuth`、`CheckPAMAuth`、`CheckLDAPAuth`、`auth_failed`。
- `src/backend/libpq/auth-scram.c`：`scram_init`、`scram_exchange`、`read_client_first_message`、`build_server_first_message`、`verify_client_proof`、`build_server_final_message`、`scram_verify_plain_password`。
- `src/backend/libpq/crypt.c`：`plain_crypt_verify`、`get_role_password`（或 `src/backend/commands/user.c`）、`md5_crypt_verify`。
- `src/backend/libpq/be-secure-openssl.c`：TLS 握手、证书链校验、`peer_cert_valid`。
- `src/include/libpq/libpq-be.h`：`Port` 的认证相关字段；`src/include/libpq/hba.h`：`UserAuth`。

## 参考

- [PostgreSQL 文档：pg_hba.conf 与认证方法](https://www.postgresql.org/docs/current/auth-pg-hba-conf.html) —— 支撑 HBA 方法分派与 clientcert 选项语义。
- [PostgreSQL 文档：口令认证与 SCRAM](https://www.postgresql.org/docs/current/auth-password.html) —— 支撑 MD5/SCRAM 口令类型与挑战流程背景。
- [RFC 5802：SCRAM-SHA-256](https://datatracker.ietf.org/doc/html/rfc5802) —— 支撑 nonce、salt、迭代数与 client proof 的协议含义。
- [PostgreSQL 官方源码：服务端认证](https://github.com/postgres/postgres/blob/master/src/backend/libpq/auth.c) —— 支撑方法分派、报文发送与口令校验细节。
- [PostgreSQL 官方源码：SCRAM 实现](https://github.com/postgres/postgres/blob/master/src/backend/libpq/auth-scram.c) —— 支撑交换状态机与 proof 校验顺序。

## 与主核 / AI 的关系


暂无直接对应。主核若要接入认证，可借鉴“传输层结论与凭据校验分离”“失败原因统一收敛”“不因用户不存在而改变行为”的原则；但具体 HBA 匹配、SASL 机制接口与 key 存储位置需按主核的连接建立流程自行设计。

认证方法这一层最值得学的是它对「安全」的处理：失败原因不泄露（防用户枚举）、用户不存在也跑完整流程（防时序攻击）、挑战响应的证明计算即使在注定失败时也照做、明文口令只能依赖传输层加密（并在文档与告警里明确），以及 SCRAM 的 proof/server-signature 双向验证。对自研内核的启发：认证不是一个「比字符串」的函数，而是协议（多轮消息）、密码学（加盐/迭代/HMAC）与副作用（日志、角色是否存在）交织的过程；设计时要把「认证方法」插件化（HBA 只做路由），并在实现的每个出口上统一「失败不泄露」的约束。

