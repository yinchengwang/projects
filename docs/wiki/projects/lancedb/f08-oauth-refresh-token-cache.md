---
project: lancedb
feature: oauth-refresh-token-cache
title: OAuth 流程与刷新令牌缓存：短生命周期进程如何静默续期
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/oauth.rs
    symbols: [OAuthConfig, OAuthFlow, AuthorizationCodeOptions, DeviceCodeOptions, OidcDiscovery, OAuthHeaderProvider, get_valid_token, build_token_source]
  - path: rust/lancedb/src/remote/token_cache.rs
    symbols: [TokenCache, TokenCacheOptions, CacheKey, CachedTokenRecord, OAuthSession, SessionStatus, refresh_or_acquire, read_record, write_record]
---

# OAuth 流程与刷新令牌缓存：短生命周期进程如何静默续期

## 先讲个场景

一个数据工程师写了个一次性脚本：连上企业版 LanceDB，跑一句查询就退出。第一次运行时脚本弹出浏览器，走完公司 SSO 的授权码流程，拿到了令牌，查询成功。第二天再跑，脚本又弹浏览器——因为上次拿到的令牌只存在那个已经退出的进程内存里，进程一结束就什么都没剩下。如果这是个每天跑几十次的定时任务，或者是一个生命周期只有几秒的 serverless 函数，每次都要人肉点一次授权按钮显然不可接受。这就是刷新令牌缓存要解决的问题：让第二个、第三个短生命周期进程能直接从磁盘上拿到一个可续期的刷新令牌，安静地换一个新访问令牌，全程不再打开浏览器。

但「把令牌写到磁盘」这件事本身就充满陷阱。访问令牌短命、刷新令牌长命，两者的过期判断依赖本地时钟——如果本机时钟漂移，缓存里的过期决定就可能出错。如果两个进程同时来续期，谁 rotated 了刷新令牌、谁拿到了旧的，很容易互相踩踏。如果配置文件被人改成了组可读，缓存文件会不会泄露凭据。LanceDB 在这一层的答案很克制：默认不落盘，显式开启后只落刷新令牌，用私有目录与原子写保护，用跨进程文件锁串行化续期，并且让交互式登录完全不占用那把锁。这一页就讲这套编排：从 OIDC 发现端点、PKCE 授权码、到令牌交换，再到刷新令牌的落盘与跨进程续期。Lance 内核是 git 依赖不在本仓，这里只到构建器与调用交接处，不碰底层检索实现。

<figure class="wiki-viz" data-viz="lancedb-oauth-flow-sequence" data-kind="sequence-diagram" data-title="发现端点、授权码与令牌交换的时序往返：先取发现文档，再走 PKCE 授权，最后换令牌"></figure>

## 一句话职责

`OAuthHeaderProvider` 编排企业版认证：先做 OIDC 发现拿到并校验端点，再按 `OAuthFlow` 走授权码、设备码、客户端凭证或 Azure 托管身份换令牌；默认令牌只在进程内存里，显式配置 `TokenCacheOptions` 后由 `TokenCache` 只把刷新令牌与元数据落进私有目录，让短生命周期进程跨进程静默续期而不重复交互登录。

## 机制是什么

协议细节不在本仓。源码文件头的注释写得很清楚：授权 URL 与 CSRF state、PKCE、令牌交换、刷新、设备授权与轮询、标准响应解析、令牌端点的客户端认证，全部交给 `oauth2` crate；LanceDB 自己负责的是编排层——OIDC 发现、端点校验、loopback 回调服务器、浏览器与终端交互、超时、令牌缓存，以及 Azure 托管身份的 IMDS 流程。这条分工边界是理解这一页的前提：我们讨论的是「什么时候调哪个协议动作、结果怎么存」，不是 PKCE 的密码学细节。

`OAuthFlow` 枚举了四种入口。`ClientCredentials` 是服务到服务的 M2M 流程，要求配置 `client_secret`；`AuthorizationCode` 是交互式浏览器流程，内置一个只接受 loopback 重定向的回调服务器，默认开启 S256 PKCE；`DeviceCode` 面向命令行与无头环境，把验证 URL 与用户码写到 stderr，PKCE 默认关闭，只有明确要求时才打开，而且没有「自动回退到不带 PKCE」这种取巧行为；`AzureManagedIdentity` 走 IMDS，因为端点在链路本地地址，请求绕过代理设置。四种流程共用一份 `OAuthConfig`：签发者 URL、客户端 ID、可选密钥、scopes、可选的 resource 与 audience（两者会原样转发到授权与令牌端点，包括刷新请求）、流程选择、客户端认证方式、主动刷新缓冲秒数，以及可选的 `token_cache`。

缓存是「显式选择加入」的。`OAuthConfig::token_cache` 默认不设置，此时所有令牌都在进程内存里，磁盘上什么都不写。只有设置了 `TokenCacheOptions`，才会启用那套经过加固的持久化缓存。这份克制带来一个直接后果：把缓存打开是调用方的主动决定，而不是默认行为——这与 OAuth 凭据的敏感性相匹配。模块文档列出的安全属性包括：只落刷新令牌、访问令牌永不落盘、不存客户端密钥、私有目录与逐记录权限校验、文件名是规范化身份的 SHA-256 因而不会泄露密钥，以及跨进程的刷新令牌轮换由每键顾问锁串行化，进程崩溃时操作系统自动释放锁。

令牌最终是以 `authorization: Bearer <token>` 加上 `x-lancedb-credential-type: oidc` 两个头注入到每次请求的。也就是说，缓存和刷新都发生在「拿请求头」这一步之前，对上层查询代码透明。

<figure class="wiki-viz" data-viz="lancedb-oauth-token-cache-hierarchy" data-kind="cache-hierarchy" data-title="刷新令牌从内存到私有目录缓存的层级搬运：只有刷新令牌落盘，访问令牌始终在内存"></figure>

## 数据结构长什么样

这一层的数据可以分成三组：描述「怎么认证」的配置、描述「缓存什么」的记录、描述「缓存是谁的」的身份键。三组各自独立，理解了它们的字段分工，就能解释为什么时钟漂移不会污染缓存、为什么不同 scope 的会话不会串味。

### 配置：OAuthConfig 与四种流程选项

| 字段 | 类型 | 作用 |
|---|---|---|
| `issuer_url` | `String` | OIDC 签发者或 OAuth 授权机构 URL |
| `client_id` | `String` | 应用客户端 ID |
| `client_secret` | `Option<String>` | 客户端凭证流程必填，其余可选 |
| `scopes` | `Vec<String>` | 请求的权限范围 |
| `resource` / `audience` | `Option<String>` | 转发到授权与令牌端点的目标指示 |
| `flow` | `OAuthFlow` | 四种认证流程之一 |
| `client_auth_method` | `Option<ClientAuthMethod>` | 令牌端点的客户端认证方式 |
| `refresh_buffer_secs` | `Option<u64>` | 到期前多久主动刷新，默认 300 秒 |
| `token_cache` | `Option<TokenCacheOptions>` | 是否启用持久化缓存 |

`AuthorizationCodeOptions` 带 `redirect_uri`、`callback_port`（默认 8400）与 `use_pkce`（默认 true）；`DeviceCodeOptions` 只有 `use_pkce`（默认 false）。`OAuthConfig` 的 `Debug` 实现刻意把 `client_secret` 显示为 `<redacted>`，这是防止凭据进日志的第一道闸门。

### 记录：CachedTokenRecord 只装刷新令牌

缓存记录是一个可序列化结构，字段包括 `version`、`issuer_url`、`client_id`、`scopes`、`resource`、`audience`、`flow`、`client_auth`、`refresh_token` 和 `obtained_at`。前八个字段与缓存身份键一一对应，纯粹是为了让 `status` 能报出「这条记录属于谁」而不需要暴露任何秘密。真正敏感的只有 `refresh_token` 一个字段；记录里根本没有 `access_token` 这个位置——不是选择不填，而是结构上无处可填。它的 `Debug` 实现把 `refresh_token` 显示为 `<redacted>`，与配置层的密钥脱敏一致。

### 身份键：CacheKey 的规范化与哈希

`CacheKey` 保存规范化后的签发者（去掉尾部斜杠）、排序去重后的 scopes、客户端 ID、flow 字符串、客户端认证模式，以及一个 `file_stem`。当没有指定 resource 与 audience 时，身份用换行分隔的 `v1` 格式拼接；一旦指定了其中之一，就改用结构化的 JSON 元组（`v2`）编码，避免参数内容之间发生碰撞。`file_stem` 是这段身份的 SHA-256 十六进制串，缓存文件名就是 `{file_stem}.token.json` 与 `{file_stem}.lock`。任何秘密都不会出现在文件名里。

### 状态视图：SessionStatus 与 SessionLogout

`SessionStatus` 是对外暴露的安全视图：`refreshable`（是否有一条缓存的刷新令牌，其为真恰好等价于「有刷新令牌被缓存」，因为访问令牌从不落盘）、`issuer_url`、`client_id`、`scopes`、`resource`、`audience`、`flow` 和 `obtained_at`。`SessionLogout` 只有一个 `removed` 字段，用来表示这次登出是否真的移除了记录——没有匹配会话时返回 false，登出是幂等的。这两个类型都没有任何可以装令牌值的字段，调用方拿到的只是元数据与一个布尔判断，不可能从状态 API 里顺走凭据。

三组数据结构之间的关系可以用一句话概括：配置决定 `CacheKey`，`CacheKey` 决定文件名，文件名指向的记录只装刷新令牌，而 `SessionStatus` 只从记录里挑出非秘密字段对外报。这条链上每一环都刻意收窄了可见范围：配置里虽然有 `client_secret`，但它不进缓存身份的哈希原文（只以 confidential/public 的分类参与）；记录里虽然装着刷新令牌，但它不进 `Debug` 输出也不进 `SessionStatus`。正是这种逐层收窄，让「短生命周期进程静默续期」与「凭据不泄露」可以并存。

<figure class="wiki-viz" data-viz="lancedb-oauth-cache-branches" data-kind="flow-chart" data-title="缓存命中、过期与损坏三条分叉的处理：命中续期、过期重授权、损坏按缺失处理绝不阻塞登录"></figure>

## 怎么实现的

### 第一步：发现端点先取，且全量校验

`get_discovery` 先读进程内的 `RwLock` 缓存，命中就直接返回；未命中时加写锁、双重检查，然后请求 `{issuer_url}/.well-known/openid-configuration`。响应必须是成功状态，否则报「OIDC discovery failed with status」；解析出的 `OidcDiscovery` 只有三个字段：`token_endpoint`（必填）、`authorization_endpoint` 与 `device_authorization_endpoint`（可选）。关键在于接下来对每个端点都调用 `validate_oauth_url`：只有 https，或者 http 但主机是 localhost、IPv4/IPv6 回环地址，才允许通过。非安全传输的端点直接报 `InvalidInput`。`token_client()` 依赖 `get_token_endpoint()`，所以发现阶段失败会连带授权码、刷新、客户端凭证全部失败——这就是时序图里「第一步失败后面全废」的原因：所有流程的令牌客户端都建立在发现结果之上。

### 第二步：四种流程由 build_token_source 分派

`build_token_source` 根据 `OAuthConfig.flow` 构造对应的 `TokenSource`：`AuthorizationCode` 走 `AuthorizationCodeSource`，`DeviceCode` 走 `DeviceCodeSource`，`ClientCredentials` 走 `ClientCredentialsSource`，`AzureManagedIdentity` 走 IMDS 源。`TokenSource`  trait 只要求 `fetch_token` 与 `refresh_token` 两个动作。缓存选项的合法性也在这里被提前检查：`token_cache_for_config` 明确拒绝为客户端凭证流程启用缓存，因为这种流程根本没有可存的刷新令牌；Azure 托管身份属于机器身份，不该进用户令牌缓存，也会被显式拒绝。换句话说，「哪些流程能持久化」是流程类型本身的属性，不是调用方可以强行打开的开关。

### 第三步：授权码流程的 loopback 回调与 PKCE

`AuthorizationCodeOptions` 默认 `use_pkce = true`。构造授权请求时，`PkceCodeChallenge::new_random_sha256()` 生成一对 challenge/verifier，challenge 通过 `set_pkce_challenge` 放入授权请求，verifier 留到令牌交换时用 `set_pkce_verifier` 送出。内置的回调服务器只接受 loopback HTTP 重定向 URI，`resolve_redirect` 负责把 `redirect_uri` 与 `callback_port` 对齐：如果 `redirect_uri` 里带了显式端口，`callback_port` 要么省略、要么必须匹配，否则配置不合法。授权请求里还会带上 `authorization_prompt` 生成的提示文字，写到 stderr——这样即使浏览器打不开，授权 URL 也仍然可用。授权码流程默认 PKCE、device 流程默认不 PKCE，这个不对称是刻意的：PKCE 对 device grant 是提供方扩展，只有对方明确要求时才打开。`test_authorization_request_uses_pkce_by_default` 与 `test_device_code_options_default_and_pkce` 两个测试把这个默认值钉死。

### 第四步：设备码流程的轮询

`DeviceCodeSource` 请求设备授权端点，拿到验证 URL 与用户码，由 `device_prompt` 写到 stderr；随后 `poll_for_token` 按提供方约定的间隔轮询令牌端点，直到授权成功、用户拒绝或超时。设备流程的 PKCE 由 `with_pkce(options.use_pkce)` 控制，只有为真时才在设备请求上设置 challenge。源码中有一条明确注释说明「没有自动回退到不带 PKCE 的设备请求」——避免在一个需要 PKCE 的提供方上因为静默降级而卡住。

### 第五步：令牌响应的宽容解析

`TokenResponse` 实现 `oauth2::TokenResponse`，但保留 LanceDB 自己的宽容字段处理：`expires_in` 可以是整数、整数值的浮点数或数字字符串（用 `deserialize_optional_u64_or_string` 兼容 Azure IMDS 返回字符串的情况），`token_type` 可以缺省，缺省时按 `BasicTokenType::Bearer` 处理。`Debug` 输出里访问令牌被脱敏。这些宽容度是必要的，因为企业 SSO 提供方的实现参差不齐，严格的解析会在真实部署里频繁失败。

### 第六步：内存里的 TokenState 快路径

`OAuthHeaderProvider` 持有一个 `Arc<RwLock<TokenState>>`。`get_valid_token` 先读锁，如果当前令牌按 `refresh_buffer` 判断还没过期就直接返回；否则加写锁、双重检查后再决定刷新。注意这里的过期判断是「本地时间 + 缓冲」的启发式，不是去问提供方——这正是缓存文件里不存访问令牌的原因：访问令牌的过期决定完全留在内存里，时钟漂移不会影响磁盘上的任何东西。刷新结果通过 `state.update` 写回内存状态，包括可能轮换后的刷新令牌。而无缓存路径下，刷新失败分三类：`Refreshed` 直接用新响应；`Unsupported` 退回 `fetch_token` 重新走交互流程；`Reauthenticate`（提供方返回 `invalid_grant` 或 `invalid_token`）则先清空内存里的刷新令牌，再重新认证。

### 第七步：缓存身份的规范化

一旦启用了缓存，`CacheKey::new` 会先按流程类型检查可持久性，然后规范化身份：签发者去掉尾部斜杠、scopes 排序去重、客户端认证模式按「有没有密钥」归为 confidential 或 public。无 target 时沿用老的 `v1` 换行格式，保证既有会话仍可达；一旦有 resource 或 audience，就切到结构化的 `v2` JSON 元组，让参数内容不会碰撞。最后 `hex_sha256` 算出文件名。这套设计把「同一份配置跨进程找到同一条缓存」与「不同配置互不串味」同时满足：配置相同则身份串相同、哈希相同；scopes 顺序不同则规范化后相同；resource 不同则编码进身份、落到不同文件。

### 第八步：私有目录与逐记录权限校验

`prepare_cache_dir` 在目录不存在时以 `0700` 递归创建；如果目录已存在但组或其他用户有权限（mode 与 `0o077` 相交非零），直接报错并提示 `chmod 700`。默认目录在 Unix 上是 `$XDG_CACHE_HOME/lancedb/oauth` 或 `$HOME/.cache/lancedb/oauth`，Windows 上是 `%LOCALAPPDATA%\lancedb\oauth`。读取记录时 `read_record` 用 `symlink_metadata` 拒绝符号链接与非普通文件，检查权限位、检查属主是否与目录一致（Unix），再解析 JSON 并校验版本号。任何一步失败都返回带文件名与恢复方式的可操作错误（「remove the file or call logout」），而不是静默忽略。

### 第九步：只落刷新令牌，原子写

`record_from_response` 只从响应里取 `refresh_token`；如果响应没有刷新令牌，返回 `None`，`store_if_refreshable` 就什么都不写。写入走 `write_record`：生成随机临时文件名，`create_new` 打开，Unix 上设 `0600`，写完后 `sync_all` 再 `rename` 到正式路径。原子 rename 保证崩溃时不会留下半截记录；失败时清理临时文件。首次登录的 `store_login_response` 还多做一步：如果提供方不再发刷新令牌（例如没申请 `offline_access`），它会删除旧记录而不是留着——这样登录绝不会悄悄保留上一个账号的凭据。

### 第十步：跨进程锁串行化续期，交互流程不持锁

`refresh_or_acquire` 是核心临界区。它先拿每键文件锁 `acquire_lock`（用 `fs4` 的 `try_lock_exclusive`，按 100 毫秒轮询直到超时），持锁期间重新读一次记录（因为别的进程可能已经轮换过刷新令牌），再用记录里的刷新令牌调 `source.refresh_token`。成功就存储轮换后的记录并返回；如果刷新被拒（`Reauthenticate`），删除记录后再走交互流程；`Unsupported` 则什么都不做。关键设计在临界区之外：交互式 `fetch_token` 在锁外执行——源码注释明确说「慢的人类参与流程永不阻塞其他进程的刷新」。并发的多次登录是独立会话，最后一次写入生效（多会话规则）。

### 第十一步：显式生命周期 API

`OAuthSession` 提供 `login`、`status`、`logout` 三个动作，让调用方在不发数据库请求的前提下管理会话。`login` 总是跑一遍配置的交互流程并替换缓存会话；`status` 只读本地记录、不联系提供方、不暴露令牌值；`logout` 只删除本地凭据，既不向提供方撤销令牌，也不终止浏览器 SSO 会话。这三个动作让 CLI 可以给出 `lancedb login`、`lancedb status`、`lancedb logout` 这样的命令，把认证状态变成可运维的对象。

### 第十二步：为什么时钟漂移不会污染缓存

把上面的设计合起来看，时钟漂移问题被结构性化解了：访问令牌从不落盘，它的过期判断只在内存里用 `refresh_buffer` 做；磁盘上唯一的秘密是刷新令牌，而刷新令牌没有本地过期时间字段——它是否有效由提供方在刷新请求时判定，返回 `invalid_grant` 就删记录重来。缓存记录里的 `obtained_at` 只是给人看的元数据（`status` 报出来），不参与任何有效性决策。因此本地时钟快了慢了，影响的只是「多刷新几次或少刷新几次」，不会让一条本该失效的缓存被误用，也不会让一条有效缓存被误删。

以上十二条串起来，就是「短生命周期进程静默续期」的完整链路：发现端点建立信任基础，流程分派确定交互方式，令牌响应被宽容解析，内存快路径避免多余刷新，缓存身份保证跨进程可达且互不串味，私有目录与原子写保护磁盘上的唯一秘密，跨进程锁让轮换不踩踏，交互流程不持锁让人类等待不拖累机器。

## 一次操作里数据怎么变

下表把「首次登录」与「第二个进程静默续期」拆开，重点看每一步里磁盘、内存与提供方各自发生了什么。这样能分清哪些变化只是本地状态，哪些真正打到了身份提供方。

| 步 | 动作 | 磁盘缓存 | 进程内存 | 身份提供方 |
|---|---|---|---|---|
| 0 | `OAuthHeaderProvider::new` | 未触碰 | `TokenState` 为空 | 未联系 |
| 1 | `get_valid_token` 首次调用 | 未触碰 | 令牌为空，走慢路径 | 未联系 |
| 2 | `refresh_or_acquire` 取锁读记录 | 无记录，读为 None | 未变 | 未联系 |
| 3 | 锁外 `fetch_token` 走授权码/设备码 | 未变 | 未变 | 交换授权码，发访问+刷新令牌 |
| 4 | `store_if_refreshable` | 原子写 `{hash}.token.json` | `state.update` 装访问令牌 | 未变 |
| 5 | 第二个进程启动，`get_valid_token` | 读记录，权限/属主/版本校验 | 令牌为空 | 未联系 |
| 6 | 持锁 `refresh_token` | 未变 | 未变 | 验证刷新令牌，轮换并发新令牌 |
| 7 | 存轮换后的记录 | 原子替换为新刷新令牌 | `state.update` 装新访问令牌 | 记录了旧令牌作废 |
| 8 | 返回请求头 | 未变 | 注入 `Bearer` 头 | 未变 |
| 9 | 若刷新令牌被拒 | 删除记录 | 清空内存刷新令牌 | 返回 `invalid_grant` |
| 10 | 退回交互登录 | 写入新会话或删除旧会话 | 装新令牌 | 重新走授权 |

第 2 步到第 4 步说明首次登录为什么必须交互：磁盘上没有可续期的记录，只能走一遍完整流程。第 5 步到第 8 步是静默续期的核心：第二个进程靠同一份配置算出同一个 `CacheKey`，读到记录后在锁内续期，全程没有浏览器。第 9 步与第 10 步说明「缓存永远不会阻塞登录」：即使是损坏或被拒的记录，处理方式是删除后重新交互，而不是卡死在错误上。注意损坏记录的处理有两条路径——JSON 损坏或版本不支持会报带恢复提示的错误（不静默吞掉），而刷新令牌被提供方拒绝则会删除记录并重来。两者都保证用户最终还有交互登录这条退路。

## 关键取舍

### 取舍一：默认不落盘，显式开启

好处是凭据不会在调用方不知情的情况下出现在磁盘上，符合最小暴露原则；代价是短生命周期进程默认每次都要交互，必须主动配置 `TokenCacheOptions` 才能拿到静默续期。这个取舍把安全默认值交给了最保守的一侧。

### 取舍二：只落刷新令牌，访问令牌永不落盘

好处是本地时钟漂移不会污染任何过期决定，磁盘上也没有短期凭据可偷；代价是每次进程启动都要拿刷新令牌去换一次访问令牌，多一次到提供方的往返。用一次网络换一来一劳永逸的时钟安全，这笔账是划算的。

### 取舍三：跨进程续期持锁，交互登录不持锁

好处是刷新令牌轮换被严格串行化，两个进程不会拿同一个旧令牌去刷新；代价是 `refresh_or_acquire` 里临界区代码更复杂，要「重新读一次记录」来对抗别的进程刚轮换过的情况。把慢的人类交互放到锁外，则避免了一个人迟迟不点授权把其他进程的刷新全堵住。

### 取舍四：缓存身份用哈希文件名

好处是文件名不泄露任何秘密，且配置不同自然落到不同文件；代价是运维不能直接从文件名看出这是谁的会话，只能靠 `status` 报出的元数据。这是把「可发现性」让位给「不泄密」。

### 取舍五：客户端凭证与 Azure 托管身份不入缓存

好处是避免把没有刷新令牌的流程或机器身份塞进用户令牌缓存造成混淆；代价是这两类流程每次都要重新拿令牌——但它们本来就是无状态的服务身份，重新拿令牌成本很低。

## 边界与常见误解

**误解一：以为打开缓存后访问令牌也会落盘。** 恰恰相反，`CachedTokenRecord` 里根本没有访问令牌字段，磁盘上唯一的秘密是刷新令牌；访问令牌始终只活在进程内存的 `TokenState` 里。

**误解二：以为本地时钟会决定缓存里的令牌是否过期。** 缓存记录里的 `obtained_at` 只是给人看的元数据，不参与有效性判定；刷新令牌是否有效由提供方在刷新时判定，过期判断只在内存里用 `refresh_buffer` 做。

**误解三：以为默认就启用磁盘缓存。** 默认 `token_cache` 为 `None`，令牌只在内存；落盘是调用方设置 `TokenCacheOptions` 后的显式选择。

**误解四：以为所有 OAuth 流程都能持久化。** 客户端凭证流程没有刷新令牌、Azure 托管身份是机器身份，两者都被 `token_cache_for_config` 显式拒绝启用缓存，只有授权码与设备码流程支持。

**误解五：以为授权码流程和设备码流程的 PKCE 默认值一样。** 授权码默认 `use_pkce = true`，设备码默认 false 且没有自动回退；只有提供方明确要求时才给设备流程打开 PKCE。

**误解六：以为不可用端点会被容忍。** `validate_oauth_url` 要求 https 或回环 http，发现文档里的三个端点全部逐一校验；非安全端点直接报 `InvalidInput`，且发现失败会连带后面所有令牌流程失败。

**误解七：以为损坏的缓存会被静默忽略或删除。** JSON 损坏、版本不支持、权限非法、非普通文件都会返回带文件名与恢复提示的错误，而不是静默处理；只有「刷新令牌被提供方拒绝」这条路径才会主动删除记录。

**误解八：以为登出会撤销提供方会话。** `logout` 只删本地记录，不向提供方撤销令牌，也不终止浏览器 SSO 会话；返回 `removed` 表示这次是否真删掉了东西。

**误解九：以为并发登录会互相阻塞。** 交互式 `fetch_token` 在跨进程锁之外执行，并发登录是独立会话、最后一次写入生效；只有刷新续期才被那把锁串行化。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/remote/oauth.rs` | `OAuthConfig` | 认证配置：流程、端点、缓冲、缓存选项 |
| `rust/lancedb/src/remote/oauth.rs` | `OAuthFlow` | 四种认证流程入口 |
| `rust/lancedb/src/remote/oauth.rs` | `AuthorizationCodeOptions` | 循环回调端口与 PKCE 开关 |
| `rust/lancedb/src/remote/oauth.rs` | `DeviceCodeOptions` | 设备码流程的 PKCE 开关 |
| `rust/lancedb/src/remote/oauth.rs` | `OidcDiscovery` | 发现文档的三个端点字段 |
| `rust/lancedb/src/remote/oauth.rs` | `OAuthHeaderProvider` | 编排令牌获取与请求头注入 |
| `rust/lancedb/src/remote/oauth.rs` | `get_valid_token` | 内存快路径与刷新分派 |
| `rust/lancedb/src/remote/oauth.rs` | `build_token_source` | 按流程构造 TokenSource 并检查缓存合法性 |
| `rust/lancedb/src/remote/token_cache.rs` | `TokenCache` | 持久化缓存引擎与跨进程临界区 |
| `rust/lancedb/src/remote/token_cache.rs` | `TokenCacheOptions` | 缓存目录与锁超时选项 |
| `rust/lancedb/src/remote/token_cache.rs` | `CacheKey` | 规范化身份与哈希文件名 |
| `rust/lancedb/src/remote/token_cache.rs` | `CachedTokenRecord` | 只含刷新令牌的缓存记录 |
| `rust/lancedb/src/remote/token_cache.rs` | `OAuthSession` | login/status/logout 生命周期 |
| `rust/lancedb/src/remote/token_cache.rs` | `SessionStatus` | 不含令牌值的状态视图 |
| `rust/lancedb/src/remote/token_cache.rs` | `refresh_or_acquire` | 持锁续期与锁外交互 |
| `rust/lancedb/src/remote/token_cache.rs` | `read_record` | 权限/属主/版本校验读取 |
| `rust/lancedb/src/remote/token_cache.rs` | `write_record` | 0600 原子写与 rename |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/remote/oauth.rs` 与 `remote/token_cache.rs`，本页所有符号的出处。
- [OAuth 2.0 授权框架（RFC 6749）](https://datatracker.ietf.org/doc/html/rfc6749)：客户端认证方式与令牌交换的协议依据。
- [PKCE 扩展（RFC 7636）](https://datatracker.ietf.org/doc/html/rfc7636)：授权码流程 S256 challenge 的规范来源。
- [OIDC 发现规范](https://openid.net/specs/openid-connect-discovery-1_0.html)：`/.well-known/openid-configuration` 文档的字段定义。

## 与主核 / AI 的关系

主核里「凭据不进公开数据结构」「跨进程写要串行化」「外部状态不可信」三条纪律，在这一页都能找到对应物，给 agent 系统设计三条启示。

1. **短期凭据只留内存，长期凭据才落盘。** agent 的工具调用令牌应当像访问令牌一样短命且只在内存里，磁盘上只存可撤销的刷新凭据；本地时钟永远不参与有效性判定，把判定权交给签发方。
2. **多进程共享状态要靠锁与原子写，而不是约定。** `refresh_or_acquire` 的「持锁重读 + 原子替换」是并发更新的标准范式；把慢的人类交互放到锁外则提醒我们：不要让需要人参与的步骤占住共享资源。
3. **敏感值的类型层面防御优于策略层面约定。** `CachedTokenRecord` 没有访问令牌字段、`SecretInfo` 没有值字段，这种「结构上无处可填」比「约定不要填」更可靠；给 agent 设计状态对象时，应让秘密从类型上就无法被序列化进持久化结构。
