---
project: postgres
feature: tls-transport
page_type: feature
schema_version: 2
refs:
  - path: src/backend/libpq/be-secure-openssl.c
    symbols: [be_tls_init, be_tls_open_server, be_tls_read]
  - path: src/backend/libpq/be-secure.c
    symbols: [secure_open_server, secure_read]
---

# TLS 传输安全

<figure class="wiki-viz" data-viz="postgres-k08-tls-transport" data-kind="flow-chart" data-title="TLS 传输安全"></figure>

## 一句话职责


服务端在启动或配置重载时构建 TLS 上下文，并在每个连接上执行握手，为后续报文提供加密读写通道。

讲 PostgreSQL 的 TLS 传输层：SSLRequest 与握手、be_tls_init 的上下文构建与 SNI 主机配置、be_tls_open_server 的 SSL_accept 循环与证书信息提取、secure_read/be_tls_read 的读写与 OpenSSL 返回码映射。

## 先讲个场景

PostgreSQL 的连接在一开始是明文的。客户端如果希望加密，会在发送正式启动包之前先发一个 `SSLRequest` 报文（8 字节，代码 `80877103`）；服务端如果支持 SSL 就回复一个 `'S'`，然后双方立刻在这个 TCP 连接上开始 TLS 握手；不支持则回 `'N'`，客户端可以继续用明文（如果 HBA 允许）。握手成功后，客户端再发送启动包（用户名、数据库名、options 等），服务端随后做 HBA 匹配与认证 —— 此时连接已经加密，`check_hba` 的 SSL 状态条件才会生效（`hostssl` 匹配加密连接）。

所以 TLS 是**传输层的包装**而不是认证方法。它的工作是：在启动 `be_tls_init` 时把证书、私钥、CA、协议版本、密文套件、SNI 的主机配置等等都加载进 OpenSSL 的 `SSL_CTX`；在连接时用 `SSL_accept` 驱动握手（期间可能协商 ALPN、索取并校验客户端证书）；握手成功后把对端证书的主体（CN 与 DN）写回 `Port` 供认证阶段使用；之后所有读写都走 `be_tls_read`/`be_tls_write`。至于「证书主体能否作为某个数据库角色」则是认证层（`clientcert=verify-full` 或 `cert` 方法）的事，TLS 层只负责「证书链是否有效、主体是谁」。

## 数据结构长什么样


### `struct hosts` 与 `HostsLine`：一组主机配置

启用 SNI（`ssl_sni = on`）时，`be_tls_init` 读一个主机配置文件（由 `ssl_sni` 相关的 GUC 指定，也包含 `ssl_key`/`ssl_cert`/`ssl_ca` 等），把它解析成若干 `HostsLine`，每条记录一个主机名（`commonname`）、证书/私钥/CA 文件路径、passphrase 命令等。`load_hosts` 返回一个 `struct hosts` 列表（去重后的主机配置）。`init_host_context` 为每条配置建一个 `SSL_CTX`（用 `SSL_CTX_new(TLS_server_method())`），设置证书（`SSL_CTX_use_certificate_chain_file`）、私钥（`SSL_CTX_use_PrivateKey_file`，支持 passphrase 命令回调）、CA（`SSL_CTX_load_verify_locations` 或 `SSL_CTX_set_cert_store`）与验证模式。没有用 SNI 时，`be_tls_init` 用 GUC 中的值构造**一条** `HostsLine` 作为默认主机（名称为 `default`）。全局变量 `SSL_context`（无 SNI 或默认配置时的 `SSL_CTX *`）与 `SSL_hosts`（SNI 主机列表）在 `be_tls_init` 成功时才被替换。

### `Port` 上的 TLS 字段与 `ssl_loaded_verify_locations`

`Port` 里有 `ssl`（`SSL *`，未加密时为 NULL）、`ssl_in_use`（是否正在用 SSL 读写）、`peer_cert_valid`（握手时证书链是否通过校验）、`peer_cert_subject`（证书主体的 CN）、`peer_cert_dn`（RFC2253 格式的 DN）。`ssl_loaded_verify_locations` 是一个全局标志：它说明「当前的 `SSL_CTX` 是否已经加载了 CA（能校验客户端证书）」—— `be_tls_init` 一开始清掉它，在构建上下文时按是否加载了 CA 再设置；`ClientAuthentication` 在 `clientcert` 要求校验时靠它判断「要求校验证书却没有根证书」并 `FATAL`。`SSL_CTX` 上还注册了一个 `info_cb`（`SSL_set_info_callback`）和一个 ALPN 选择回调（`SSL_CTX_set_alpn_select_cb` 之类）以及 `sni_clienthello_cb`（ClientHello 时按 SNI 主机名选 `SSL_CTX`）。

### 握手过程中的字节缓冲

`Port` 有一个 `raw_buf`（原始字节缓冲）。`secure_open_server` 在握手前把 `pq_buffer_remaining_data`（已经读进 `PqRecvBuffer` 但还没被消费的明文）搬进 `raw_buf`，这样握手后这些字节可以被重新交给 SSL 对象读取 —— 否则客户端如果在 `SSLRequest` 之后立即发送了数据，就会丢。握手结束后若 `raw_buf` 里还有未消费的字节，说明客户端在加密建立之前就发了加密数据，属于协议异常。

### `SSL_CTX` 的创建参数与校验模式

`init_host_context`（或在无 SNI 时的默认上下文构建）里做的事：`SSL_CTX_new(TLS_server_method())` 新建上下文；`SSL_CTX_set_min_proto_version` / `SSL_CTX_set_max_proto_version` 设协议区间（默认 `TLSv1.2` 到 `TLSv1.3`，由 `SSL_MIN_PROTOCOL_VERSION`/`SSL_MAX_PROTOCOL_VERSION` 与 `ssl_min_protocol_version`/`ssl_max_protocol_version` GUC 决定）；`SSL_CTX_set_options` 关闭不安全的东西（如 SSLv2/SSLv3 时代的选项）；`SSL_CTX_set_cipher_list`/`SSL_CTX_set_ciphersuites` 设密文套件（`ssl_ciphers` GUC）；`SSL_CTX_set_options(SSL_CTX_set_options | SSL_OP_CIPHER_SERVER_PREFERENCE)` 让服务端偏好顺序优先。加载证书：`SSL_CTX_use_certificate_chain_file(ssl_cert_file)`、`SSL_CTX_use_PrivateKey_file(ssl_key_file, SSL_FILETYPE_PEM)`（私钥有 passphrase 时用 `SSL_CTX_set_default_passwd_cb` 回调执行 `ssl_passphrase_command`）；加载 CA：`SSL_CTX_load_verify_locations(ssl_ca_file, NULL)` 或 `SSL_CTX_set_cert_store`（`ssl_ca_path`）；设置校验模式：`SSL_CTX_set_verify(ctx, ssl_verify_client, NULL)` 之类（`verify-ca`/`verify-full` 时要求客户端证书）。全部成功才把这批配置提交。

### `SSL` 与 `BIO`：每个连接的对象

每个加密连接有一个 `SSL *`（`SSL_new(SSL_context)`），它绑定一个 `BIO`（`SSL_set_fd` 或自定义的 `BIO_METHOD`）—— PostgreSQL 用 `BIO` 包装 socket，使 OpenSSL 的读写最终落到 `recv`/`send`（或它自己的等待机制）。`SSL` 上挂了 `info_cb`（`SSL_set_info_callback`，记录握手进度/告警）、证书校验结果（`SSL_get_verify_result`）、ALPN 结果（`SSL_get0_alpn_selected`）。`Port.ssl` 就指向它；`ssl_in_use` 表示「这个连接已进入加密读写阶段」。

### 状态标志：`ssl`、`ssl_sni`、`ssl_loaded_verify_locations`

GUC `ssl`（开/关）决定是否接受 `SSLRequest`、是否构建上下文；`ssl_sni`（开/关）决定 `be_tls_init` 是否读主机配置文件并建多个 `SSL_CTX`；`ssl_loaded_verify_locations` 是「当前上下文是否加载过 CA」的结果标志（由 `be_tls_init` 按配置设置），`ClientAuthentication` 用它判断 `clientcert` 要求校验时是不是根本没装根证书（此时直接 `FATAL`）。注意这些标志都与「进程」或「上下文」绑定，而不是与某条连接绑定；连接层的加密状态在 `Port` 里。

## 机制是什么


TLS 在此是传输层包装而非认证方法：连接最初以明文开始，客户端发送 SSLRequest 后，服务端用 `SSL_accept` 完成握手；握手期间可协商 ALPN 协议标识、索取并校验客户端证书，并把得到的对端证书主体信息写回 `Port`，供认证阶段消费。

本机制负责上下文构建、握手驱动、对端证书信息提取以及加密后的字节读写。它不负责决定“是否必须使用 TLS”——那是 `pg_hba.conf` 中 `hostssl`/`hostnossl` 与 `ssl` 相关配置的职责；也不负责根据证书主体做授权决策，`clientcert` 语义与 `CheckCertAuth` 属于认证路径。GSS 加密是并行的另一套实现，本文不覆盖。

TLS 在 PostgreSQL 里是「**明文连接中的一条可选通道**」：连接开始是明文，客户端可以发一个 `SSLRequest` 请求升级；服务端支持就用 `SSL_accept` 完成握手，之后这条连接上的所有字节都经 OpenSSL 加解密。服务端的 TLS 上下文在 `be_tls_init` 里构建：证书、私钥、CA、协议版本区间、密文套件，以及（若启用 SNI）按主机名分别配置的多个 `SSL_CTX` —— 握手时 `sni_clienthello_cb` 根据 ClientHello 里的 SNI 主机名选择对应的 `SSL_CTX`。握手成功后，`be_tls_open_server` 会核对 ALPN、提取对端证书的 CN/DN 写入 `Port`，并记录 `peer_cert_valid`。数据阶段的 `secure_read`/`secure_write` 按 `ssl_in_use` 分派到 `be_tls_read`/`be_tls_write`（或 GSS、或原始 socket）。TLS 不做授权决定，也不决定连接是否必须加密 —— 那是 HBA 的职责。

## 怎么实现的


1. `be_tls_init` 从零构建上下文：先清掉 `ssl_loaded_verify_locations`，因为服务端在收到 ClientHello 之前并不知道会用到哪个主机配置。随后在独立的内存上下文里分配候选 `struct hosts`，并注册 `MemoryContextCallback`（回调 `host_context_cleanup_cb`），使旧配置被删除时能一并释放 OpenSSL 管理的对象。
2. 若启用 `ssl_sni`，`be_tls_init` 通过 `load_hosts` 读取主机配置文件；加载失败即按启动期/重载期分别以 FATAL 或 LOG 报错，而不是静默回落到 `postgresql.conf`。解析出的条目按主机名去重，并区分 default 主机、`/no_sni/` 主机与具名主机；随后逐条 `init_host_context` 建立各自的 `SSL_CTX`。若没有任何可用配置则整体报错。
3. 未启用 SNI、或主机配置文件缺失/为空时，`be_tls_init` 把 GUC 中的证书、私钥、CA 与 passphrase 命令复制成一条 `HostsLine`，把它作为 default 主机配置。这种复制是刻意的：重载失败时 GUC 值可能已不完整，副本保证已有配置仍可用。
4. 上下文主体（协议版本上下界、密文套件、是否由服务端偏好顺序等）在这里统一设置。成功时才替换全局 `SSL_context` 与 `SSL_hosts`，并删除旧的主机内存上下文；失败路径释放新建的 `SSL_CTX`、删除临时上下文，并在 `ssl_sni` 的取值与已装载配置不一致时发一条 WARNING，说明“旧配置与旧 SNI 状态继续生效”。
5. `secure_open_server` 是通用入口：它先把尚未加密的缓冲数据（`pq_buffer_remaining_data`）搬进 `port->raw_buf`，避免客户端在握手请求之后紧接着发送的字节丢失；调用 `be_tls_open_server` 握手；若握手结束后仍残留未消费的原始字节，说明客户端在建链前就发了加密数据，记为异常并返回错误。
6. `be_tls_open_server` 先确认 `SSL_context` 存在，再注册 info 回调、ALPN 选择回调，用 `SSL_new` 建连接对象并绑定 socket BIO，置 `ssl_in_use`。支持 client hello 回调的构建里注册 `sni_clienthello_cb`；不支持的构建（如 LibreSSL）则在有 CA 时直接 `SSL_set_verify` 并置 `ssl_loaded_verify_locations`。
7. 握手循环里每次调用前清空 OpenSSL 错误队列（`ERR_clear_error`）再 `SSL_accept`，因为 `SSL_get_error` 依赖每线程错误队列为空。`WANT_READ`/`WANT_WRITE` 用 `WaitLatchOrSocket` 等待可读/可写后重试；`SYSCALL`、`SSL`、`ZERO_RETURN` 分别转成带原因的 COMMERROR 并返回失败，其中协议版本类错误会追加一条提示客户端可能不支持当前协议区间的 hint。
8. 握手成功后读取 ALPN 选择结果：只有与 `PG_ALPN_PROTOCOL` 完全一致才置 `alpn_used`，否则报“unexpected ALPN protocol”。随后取对端证书，提取 Common Name 与 RFC2253 格式的 DN，并拒绝含内嵌 NUL 的值，最后置 `peer_cert_valid`。
9. 数据阶段 `secure_read` 按可用通道分派：`ssl_in_use` 走 `be_tls_read`，GSS 加密走 `be_gssapi_read`，否则走 `secure_raw_read`；非阻塞读返回 `EWOULDBLOCK`/`EAGAIN` 且处于阻塞模式时，它会按通道给出的 `waitfor` 修改 `FeBeWaitSet` 并等待，同时处理 postmaster 死亡与 latch 中断，然后重试。
10. `be_tls_read` 把 OpenSSL 返回码映射成 POSIX 风格结果：`WANT_READ`/`WANT_WRITE` 通过 `*waitfor` 回传期望方向并置 `EWOULDBLOCK`，`SYSCALL` 在没有 errno 时归一成 `ECONNRESET`，`SSL_ERROR_SSL` 记错误后同样归一，`ZERO_RETURN` 视为对端正常关闭并返回 0。

实现要点：**上下文构建的原子性**。`be_tls_init` 在独立的内存上下文里建候选 `hosts` 列表与各自的 `SSL_CTX`，成功后才替换全局 `SSL_context`/`SSL_hosts` 并删除旧上下文；失败则释放新建对象、删临时上下文、保留旧配置。旧上下文通过 `MemoryContextCallback`（`host_context_cleanup_cb`）在删除时释放 `SSL_CTX` 等 OpenSSL 对象。**GUC 值到默认主机配置的复制**：不使用 SNI 时，把 `ssl_cert_file`/`ssl_key_file`/`ssl_ca_file`/`ssl_passphrase_command` 等 GUC 的值复制成一条 `HostsLine` —— 因为重载失败时 GUC 可能已被部分更新，副本让已生效的配置仍可用。**握手循环**：每次 `SSL_accept` 前 `ERR_clear_error()`（`SSL_get_error` 依赖线程错误队列为空）；`WANT_READ`/`WANT_WRITE` 用 `WaitLatchOrSocket` 等待（同时能响应 latch 与 postmaster 死亡）；`SSL_ERROR_SYSCALL`/`SSL_ERROR_SSL`/`ZERO_RETURN` 转成 `COMMERROR` 并返回失败；协议版本错误附带提示客户端升级的 hint。**ALPN**：只接受与 `PG_ALPN_PROTOCOL`（`"postgresql"`）完全一致的协商结果，否则报错。**证书提取**：`X509_NAME_get_text_by_NID(NID_commonName)` 得 CN，`X509_NAME_print_ex` 得 RFC2253 DN；若值里含内嵌 NUL 则拒绝（防截断）。**读写的返回码映射**（`be_tls_read`/`be_tls_write`）：`WANT_READ`/`WANT_WRITE` 通过 `*waitfor` 告诉调用者方向并置 `EWOULDBLOCK`；`SYSCALL` 在无 errno 时归一为 `ECONNRESET`；`ZERO_RETURN` 视为正常关闭返回 0。**`secure_open_server` 的缓冲搬运**：把 `PqRecvBuffer` 里剩余的明文搬到 `raw_buf`，握手后若还有残留则判异常。

## 一次操作里数据怎么变


把「一次加密连接」的每一步落到具体的状态上。

客户端连上后发 `SSLRequest`。`BackendInitialize` 的 `ProcessStartupPacket` 读到报文长度的第一个字节，然后读入整个包；它以包首 4 字节为代码，识别到 `NEGOTIATE_SSL_CODE`（80877103）。它检查 `ssl` GUC 与构建是否支持 SSL：支持则向客户端发送一字节 `'S'`，然后调 `secure_open_server()`；不支持则发 `'N'`，回到读启动包的循环。

`secure_open_server()` 先把 `PqRecvBuffer` 里可能剩下的明文字节（客户端可能已抢先发送）搬到 `port->raw_buf`（记录长度），再调 `be_tls_open_server(port)`。后者确认 `SSL_context` 非空，注册 `info_cb`、ALPN 选择回调与 `sni_clienthello_cb`，`SSL_new` 生成一个新 `SSL` 对象并设为 server 模式；把它与 socket 绑定（`SSL_set_fd` 或自定义 BIO），然后进入握手循环：每次先 `ERR_clear_error()`，调 `SSL_accept()`；返回值为 1 则成功，否则 `SSL_get_error()` 得 `SSL_ERROR_WANT_READ` 或 `SSL_ERROR_WANT_WRITE` → 用 `WaitLatchOrSocket(wait_event, WL_LATCH_SET | WL_SOCKET_READABLE/WRITABLE | WL_EXIT_ON_PM_DEATH, sock, 0, ...)` 等待后重试；其它错误则记日志（COMMERROR）并把错误返回给 `ProcessStartupPacket`，连接终止。

握手成功：`SSL_get0_alpn_selected` 取 ALPN 结果，若客户端协商了且不是 `PG_ALPN_PROTOCOL` 就报错；`SSL_get_peer_certificate` 取对端证书（可能没有），若有则用 `X509_NAME_get_text_by_NID` 取 CN、用 `X509_NAME_print_ex` 取 RFC2253 的 DN（并检查值里无内嵌 NUL），把 `peer_cert_valid` 设为「握手时是否验证通过」（由 `SSL_get_verify_result` 等决定）。这些写进 `Port`。`ssl_in_use` 置为真。

`ProcessStartupPacket` 随后回到循环读启动包（现在是 TLS 通道，`secure_read` → `be_tls_read`）。启动包解析完成后，`BackendInitialize` 调 `hba_getauthmethod`（此时 `port->ssl != NULL`，`hostssl` 行可以匹配），再进 `ClientAuthentication`。若 HBA 要求 `clientcert=verify-full`，它在收尾调 `CheckCertAuth`：取 `port->peer_cert_subject` 与数据库角色名比较（必要时按 `pg_ident.conf` 映射）。之后的会话中，每条前端消息都经 `secure_read` 读出，每个后端回复都经 `secure_write` 写出。

### 握手失败时的数据变化

若握手失败（例如客户端发送了不符合 TLS 的字节，或协议版本超出区间）：`SSL_accept` 返回 ≤0，`SSL_get_error` 给出 `SSL_ERROR_SYSCALL`/`SSL_ERROR_SSL` 等，`be_tls_open_server` 通过 `ereport(COMMERROR, ...)` 记录一条带原因的日志（协议错误还加 hint），然后返回错误给 `ProcessStartupPacket`，后者关闭连接（`proc_exit` 或结束该后端进程）。`Port` 里的 `ssl` 指向的对象在 `be_tls_close` 里 `SSL_free` 并被释放；`ssl_in_use` 保持为假。

### 重载配置时的数据变化

收到 `SIGHUP` 且 `ssl` 相关配置变了，postmaster 会重新 `be_tls_init`（在 `ProcessConfigFile` 之后调相应的 `secure_initialize` 或 `be_tls_init`）。它先清 `ssl_loaded_verify_locations`，在独立上下文 `SSL_hosts` 候选里重建；若成功：删除旧主机内存上下文（其 `MemoryContextCallback` 释放旧 `SSL_CTX`），把全局 `SSL_context`/`SSL_hosts` 指向新的，并把 `ssl_loaded_verify_locations` 设为新值。若失败：释放新对象、删临时上下文，全局指针保持指向旧配置（旧连接不受影响，新连接也用旧配置）——若 `ssl_sni` 的取值与旧状态不一致再 `WARNING`。已建立的 `SSL *` 对象各自引用了当时的 `SSL_CTX`（OpenSSL 内部有引用计数），所以删除旧的 `SSL_CTX` 不会让正在进行的连接崩溃（`SSL_CTX_free` 在最后一个 `SSL` 释放它时才真正销毁）。

## 边界与常见误解

- **误解：TLS 也是一种认证方法。** 不是，它是传输层包装。客户端证书认证是 `cert` 方法 —— 由认证层消费 TLS 握手得到的证书信息（`peer_cert_valid`、`peer_cert_subject`）。
- **误解：`ssl = on` 就强制所有连接加密。** 不。是否加密取决于客户端是否发 `SSLRequest`；要强制就在 `pg_hba.conf` 里只用 `hostssl` 行（不写 `host` 行）。
- **误解：重载 TLS 配置失败会清空现有配置。** 不。`be_tls_init` 失败时保留旧的 `SSL_context`/`SSL_hosts`（只在 `ssl_sni` 与旧状态不一致时打一条 `WARNING`），已有与后续连接继续用旧配置。
- **误解：SNI 配置有问题会回退到 `postgresql.conf` 的 Tls 配置。** 不。启用 `ssl_sni` 时加载失败直接报错（启动期 `FATAL`、重载期 `LOG`），注释明确说「避免静默回落到非期望的配置」。
- **误解：证书链校验在认证阶段。** 在 TLS 握手阶段；认证阶段只做主体名匹配。
- **误解：握手时已经做了 HBA 匹配。** 没有。`SSLRequest` 与握手在启动包解析阶段发生（`ProcessStartupPacket`），HBA 匹配在启动包读完之后（`check_hba`）才做 —— 那时 `ssl` 状态才被用上。
- **边界**：本页讲 TLS 传输层（上下文构建、SNI、握手、证书信息、加密读写）。GSS 加密是并行的一套实现、不在此页；证书链校验的 OpenSSL 配置细节与认证层的 `clientcert` 语义也在别页。

## 关键取舍

- 源码事实：`be_tls_init` 在失败分支保留旧的 `SSL_context`/`SSL_hosts`，仅在 `ssl_sni` 设置与旧状态不一致时警告。放弃“重新加载失败就清空 TLS 配置”换取已有连接与后续连接继续可用，代价是运维看到的配置可能与文件内容不一致，只能靠这条 WARNING 察觉。
- 源码事实：SNI 配置存在但解析失败时直接报错而不回落 `postgresql.conf`，注释明确写“避免静默回落到非期望的配置”。放弃“总能启动”的容错换取配置意图不被悄悄改变，代价是配置文件里的一个错误会在启动或重载期直接阻断 TLS 初始化。
- 源码事实：`secure_open_server` 在握手前把明文缓冲搬进 `raw_buf`，握手后又检查是否仍有残留。放弃“握手后直接丢弃旧缓冲”换来不丢失请求切换前已到达的字节；代价是多一条“残留即异常”的判定路径，需要区分合法缓冲与建链前越界发送。
- 源码事实：`sni_clienthello_cb` 在未启用 SNI 时仍被安装，只是固定装载默认配置。源码注释说明这是为了在不同构建下保持 OpenSSL 上下文的处理一致；代价是关闭 SNI 时仍走一次回调，而不是在 `be_tls_open_server` 里直接分支。
- 源码事实：`be_tls_open_server` 在握手等待阶段依赖 `StartupPacketTimeoutHandler` 直接退出进程，注释说明此处无需自行处理超时与中断。放弃在握手内部再实现一套超时逻辑换取实现简单，代价是握手期的超时行为与其它阶段不一致，只能由外层启动包超时兜底。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/libpq/be-secure-openssl.c` | `be_tls_init` | 解析 SNI 或 GUC 主机配置、逐条建立上下文并原子替换全局 TLS 状态 |
| `src/backend/libpq/be-secure-openssl.c` | `be_tls_open_server` | 建立连接对象、驱动握手、协商 ALPN 并提取对端证书主体信息 |
| `src/backend/libpq/be-secure-openssl.c` | `be_tls_read` | 把 OpenSSL 读结果翻译为可等待的 POSIX 返回值与等待方向 |
| `src/backend/libpq/be-secure.c` | `secure_open_server` | 保留未加密的残余字节并调用 TLS 握手，检查握手后是否仍有残留 |
| `src/backend/libpq/be-secure.c` | `secure_read` | 在 TLS、GSS 与明文三种通道间分派读写并在阻塞模式下等待事件 |

- `src/backend/libpq/be-secure-openssl.c`：`be_tls_init`、`be_tls_open_server`、`be_tls_read`、`be_tls_write`、`be_tls_close`、`be_tls_destroy`、`load_hosts`、`init_host_context`、`sni_clienthello_cb`、`alpn_cb`、`ssl_loaded_verify_locations`。
- `src/backend/libpq/be-secure.c`：`secure_open_server`、`secure_read`、`secure_write`、`secure_close`（按通道分派）。
- `src/backend/libpq/pqcomm.c` 与 `backend_startup.c`：`ProcessStartupPacket` 对 `SSLRequest` 的识别与 `'S'`/`'N'` 应答。
- `src/include/libpq/libpq-be.h`：`Port` 的 `ssl`/`peer_cert_valid`/`peer_cert_subject`/`peer_cert_dn` 字段；`src/include/libpq/be-secure.h`：TLS 接口。

## 参考

- [PostgreSQL 文档：SSL/TLS 配置](https://www.postgresql.org/docs/current/ssl-tcp.html) —— 支撑证书、私钥、CA 与 ssl_sni 等配置项语义。
- [PostgreSQL 文档：pg_hba.conf 中的 hostssl](https://www.postgresql.org/docs/current/auth-pg-hba-conf.html) —— 支撑“是否要求 TLS”由 HBA 而非传输层决定的边界。
- [RFC 7301：TLS ALPN](https://datatracker.ietf.org/doc/html/rfc7301) —— 支撑 ALPN 协商失败时以 no_application_protocol 告警拒绝连接。
- [PostgreSQL 官方源码：OpenSSL 后端实现](https://github.com/postgres/postgres/blob/master/src/backend/libpq/be-secure-openssl.c) —— 支撑上下文构建、握手循环与证书提取细节。
- [PostgreSQL 官方源码：传输层包装](https://github.com/postgres/postgres/blob/master/src/backend/libpq/be-secure.c) —— 支撑通道分派与阻塞等待逻辑。

## 与主核 / AI 的关系


暂无直接对应。主核若引入 TLS，可借鉴“配置原子替换失败即回退旧状态”“握手前保留已到字节”“把库返回码归一成可等待结果”三点；但 SNI 多主机配置与证书主体到授权的映射需按主核自身连接模型定义。

PostgreSQL 把 TLS 做成了一个可替换的「安全传输层」：`be-secure.c` 是统一入口（按通道分派），`be-secure-openssl.c` 是 OpenSSL 实现（GSS 另有实现）。值得借鉴的点：其一，上下文构建采用「先在临时上下文里全建好、成功才替换」的原子更新，失败保留旧配置；其二，SNI 把「一组主机配置」放进一个全局管理，握手时按 ClientHello 选择；其三，握手循环把 OpenSSL 的 `WANT_READ`/`WANT_WRITE` 映射回 PostgreSQL 自己的 `WaitLatchOrSocket` 等待，能同时响应 latch 与 postmaster 死亡；其四，把「加密状态」与「证书主体」写进 `Port`，让上层（认证）消费，而不让 TLS 层做授权判断。

