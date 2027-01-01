---
project: postgres
feature: client-auth-hba
page_type: feature
schema_version: 2
refs:
  - path: src/backend/libpq/hba.c
    symbols: [load_hba, hba_getauthmethod, check_hba, parse_hba_line]
---

# 客户端认证与 HBA

<figure class="wiki-viz" data-viz="postgres-k06-client-auth-hba" data-kind="flow-chart" data-title="客户端认证与 HBA"></figure>

## 一句话职责


HBA 子系统把连接类型、地址、库名与角色等规则编译成内存列表，并按首个匹配行决定该连接的认证方法与参数。

讲客户端认证的 HBA 层：pg_hba.conf 的规则结构（HbaLine）、load_hba 的整份替换与原子切换、parse_hba_line 的逐字段校验、check_hba 的顺序匹配与隐式拒绝，以及它只选方法不做认证的边界。

## 先讲个场景

每个客户端连接在进入会话之前，都要先回答两个问题：**「这个连接按配置应该用哪种认证方法」**，以及**「用它认证通过了吗」**。第一问由 `pg_hba.conf`（主配置目录里的 host-based authentication 文件）回答 —— 它是一份按顺序排列的规则清单，每条规则说明「来自哪里的、连哪个库、以哪个角色、用什么方式连」的连接应当使用什么认证方法。服务器启动时（以及 `SIGHUP` 重载时）用 `load_hba` 把整份文件解析成一组 `HbaLine`；每个连接进来后，`check_hba` 拿这个连接的信息逐行匹配，**第一个全部匹配的规则**决定它的认证方式。

这一层只管「选哪条规则、用哪种认证方法」。口令是不是对、证书链是否有效、SCRAM 的握手怎么走、TLS 会话怎么建 —— 都在具体的认证方法实现里（`auth.c`、`auth-scram.c` 等）。它也不理解角色权限，不执行任何 SQL 授权检查；角色名在这里只是用来和规则里的角色列表比对的一个名字（`get_role_oid` 查不到也不报错）。

有几个设计选择值得体会。**整份替换**：`load_hba` 在独立的内存上下文里解析完整份文件，全部成功才把旧规则列表换掉；任何整体性错误都保留旧配置。**首个匹配即返回**：规则顺序就是优先级，运维通过对齐行序来表达策略（例如把更具体的规则写在前面）。**没有匹配就隐式拒绝**：`port->hba` 会被设成一条 `uaImplicitReject` 的规则 —— 漏写配置的后果是连接被拒，而不是被放行。

## 数据结构长什么样


### `HbaLine`：一条规则的编译形式

`parse_hba_line` 的输出是一个 `HbaLine`。主要字段：`conntype`（`uaLocal`、`uaTCP`、`uaTCPSSL`、`uaTCPNoSSL`、`uaTCPGSS`、`uaTCPNoGSS` 等），`databases`（`List` of `HbaLine` 的库名项，每项是字符串，可能是 `all`、`sameuser`、`samerole`、`replication` 或一个正则的源串），`roles`（角色名列表或 `all`），`ip_cmp_method`（`ipCmpMask` 掩码比较、`ipCmpHostname` 主机名、`ipCmpSameHost`、`ipCmpSameNet`），`ipaddr`/`addr_mask`（掩码方式下的地址与掩码），`hostname`（主机名方式下的名字），`auth_method`（`uaTrust`、`uaReject`、`uaMD5`、`uaSCRAM`、`uaCert`、`uaPeer`、`uaIdent`、`uaLDAP`、`uaRADIUS`、`uaPAM`、`uaGSS`、`uaSSPI`、`uaBSD`、`uaOAuth` 等枚举），`auth_arg`（方法参数，如 `ldapurl`、`ldapprefix`、`ldapsuffix`、`ldapbasedn`、`ldapbinddn` 等，按方法用不同的字段或字符串），`server_name`（用于 SSL SNI/证书校验的名字），`error_msg`（这行不可用时的原因），`lineno`/`rule_file`（行号与文件名，用于报错与 `pg_hba_file_rules` 视图）。

### `port->hba` 与「选中的规则」

`Port` 结构是每个连接的会话状态（`pqcomm.c` 里分配）。`port->hba` 是一个 `HbaLine *`：认证阶段指向 `check_hba` 选中的那条规则（或隐式拒绝的静态规则）。`check_hba` 若匹配到，就把 `line` 赋给 `port->hba` 并返回；若全部不匹配，就使用一个静态的 `uaImplicitReject` 行（它的 `lineno = 0`、没有文件来源），`port->hba` 指向它。后续的 `ClientAuthentication` 读 `port->hba->auth_method` 决定走哪个分支；`auth_arg` 也会被认证方法使用（例如 LDAP 的 URL）。`port->hba` 的生命周期是这次连接：`load_hba` 在重载时替换全局规则列表，但已建立连接的 `port->hba` 指向的旧 `HbaLine` 若在被释放的旧上下文里就需要保留（实现上用引用计数或让旧上下文随连接存在，细节以源码为准）—— 所以「重载只影响新连接」的说法是指选择结果不变，已建立的连接不会重新匹配。

### 规则以 `List` 形式存放

`parsed_hba_lines` 是一个全局的 `List *`（`HbaLine *` 元素），`parsed_hba_context` 是它的内存上下文。两者在 `load_hba` 成功时被替换。`load_hba` 里的临时列表 `new_parsed_lines` 在成功后才成为正式列表；失败时 `MemoryContextDelete(hbacxt)` 连同其中的 `HbaLine` 一起丢弃。

### `tokenize_auth_file` 与 `parse_hba_line` 的输入

`pg_hba.conf` 先经 `tokenize_auth_file` 分词：它按空白切分，处理双引号（保留其中的空格）、`#` 注释、以及换行；输出是一个 `List` of `HbaToken`（每个 token 有字符串与长度），一行对应一个 token 列表。`parse_hba_line(tokens, line_num, ...)` 拿到一行的 token，按位置取字段：第 0 个是连接类型，后面依次是库名列表（可能跨多个 token 直到遇到下一页的字段）、角色名列表、地址或主机名，最后是认证方法名与它的参数（方法决定参数怎么解析：`parse_hba_auth` 把方法名映射到 `UserAuth` 枚举并校验参数个数与格式）。`samehost`/`samenet` 作为地址字段的特殊字面量，`ip_cmp_method` 分别设为 `ipCmpSameHost`/`ipCmpSameNet`。

### `Port` 里与认证相关的字段

`Port`（`src/include/libpq/libpq.h`）描述一个客户端连接：`raddr`（远端 `SockAddr`）、`laddr`（本地）、`remote_host`/`remote_port`（反向 DNS 得到的名字与端口）、`user_name`、`database_name`（来自启动包）、`proto`（协议版本）、`ssl`（`SSL *`，未加密为 NULL）、`gss`（GSS 上下文）、`canAcceptConnections`/`whereToSendOutput`、以及 `hba`（选中的 `HbaLine *`）。`check_hba` 用到的正是这些：`raddr`/`laddr` 判断地址与 `samehost`/`samenet`，`ssl != NULL` 判断是否加密，`user_name`/`database_name` 判断角色与库，`raddr->addr.ss_family == AF_UNIX` 判断是否 Unix socket。此外 `ClientAuthInProgress`（全局布尔）在认证期间为真 —— 它影响 `elog` 是否把低于 `ERROR` 的消息发给客户端（见 j10 的错误上报），避免在认证完成前把内部提示泄露给未认证的客户端。

## 机制是什么



`pg_hba.conf` 的每一行是一条规则：连接类型（local/host/hostssl/hostnossl/hostgssenc/hostnogssenc）、库名列表、角色列表、地址或主机名，以及认证方法与其参数。`parse_hba_line` 把 token 化的一行编译成 `HbaLine`（记录 `conntype`、`databases`、`roles`、`ip_cmp_method`、地址/掩码或主机名、`auth_method` 等）；`load_hba` 在独立内存上下文中把整份文件解析成规则列表并原子替换旧列表；`check_hba` 按顺序逐行匹配，第一个匹配行写入 `port->hba`。

本机制只做"选哪条规则、用哪种认证方法"，不执行口令校验、不校验证书链、不建 TLS 会话——这些在认证方法实现中完成。它也不解析角色权限或执行 SQL 授权检查；`get_role_oid` 只用于按名称匹配角色规则，角色不存在不会在此报错。

HBA（host-based authentication）是连接认证的「路由表」：`pg_hba.conf` 里每行一条规则，描述**谁**（来自哪、用什么连接方式、连哪个库、以哪个角色）可以**用哪种方法**认证。`load_hba` 把整份文件解析成 `HbaLine` 列表（原子替换旧列表）；每个连接在认证前调 `check_hba` 按顺序遍历规则，第一个全部匹配的行被记到 `port->hba`，它的 `auth_method` 决定之后走哪个认证流程。没有匹配时使用 `uaImplicitReject` 的规则 —— 默认拒绝。整个机制只涉及配置的解析与匹配：它不校验口令、不验证证书、不建 TLS 会话、也不做 SQL 层的权限检查。认证方法的具体实现是另一组文件（`auth.c`、`auth-scram.c`、`be-secure-openssl.c` 等）。

HBA 的语义有几条明确的规则：**连接类型**决定哪些连接会匹配这一行 —— `local` 只匹配 Unix socket，`host` 匹配 TCP（SSL 或非 SSL、GSS 或非 GSS 不限），`hostssl` 只匹配已加密（SSL）的 TCP，`hostnossl` 只匹配非 SSL 的 TCP，`hostgssenc` 只匹配 GSS 加密的 TCP，`hostnogssenc` 只匹配非 GSS 加密的 TCP。**库名与角色名**支持 `all`、逗号分隔的多个名字、`sameuser`（库名等于用户名）、`samerole`（用户属于该角色/组）、`replication`（复制连接的特殊库名）以及以 `@` 开头表示的正则文件引用或以正则形式写出的模式（`regcomp_auth_token`）。**地址**支持 IPv4/IPv6 的地址+掩码（CIDR 长度或显式掩码）、主机名、`samehost`（与服务器同一地址）与 `samenet`（服务器所在网络）。**顺序**：从上到下，第一个所有字段都匹配的行胜出；没有匹配则隐式拒绝。这些语义共同构成「规则顺序即策略」的模型 —— 要放行「内网 10/8 用 scram、其它用拒绝」就写前面一行 `host all all 10.0.0.0/8 scram-sha-256` 和最后的 `host all all 0.0.0.0/0 reject`（或依赖隐式拒绝）。

## 怎么实现的



1. `load_hba` 用 `open_auth_file` 打开配置，`tokenize_auth_file` 完成逐行分词；随后在 `PostmasterContext` 下新建 `hba parser context` 子上下文，逐行调用 `parse_hba_line`，把成功解析的行追加到临时列表 `new_parsed_lines`。
2. 任一行分词或解析失败都只把整体 `ok` 置为 false 并继续解析其余行，以便一次报告更多错误；分词阶段已带 `err_msg` 的行直接跳过。整份文件解析成功但零条规则时也判为失败，因为那会导致任何连接都无法匹配。
3. 失败路径 `MemoryContextDelete(hbacxt)` 丢弃整份临时结果并返回 false，旧列表继续生效；成功路径先删除旧的 `parsed_hba_context`，再让 `parsed_hba_context` 指向新上下文并把 `parsed_hba_lines` 换成新列表。这是整份替换而非增量合并。
4. `parse_hba_line` 逐字段校验：连接类型必须是已知字面量且只能有一个值；未启用 SSL 或构建不支持 GSS 时，`hostssl`/`hostgssenc` 行会记录错误信息使其在匹配期不可用；随后解析库名（必要时 `regcomp_auth_token` 编译正则）、角色名、地址或主机名，以及认证方法与其参数字段。
5. `hba_getauthmethod(port)` 只调用 `check_hba(port)`；后者先用 `get_role_oid(..., true)` 取目标角色 OID（允许无效），然后按规则顺序遍历 `parsed_hba_lines`。
6. 每行依次比较连接类型（`local` 只匹配 `AF_UNIX`，网络类型跳过 Unix socket）、SSL 与 GSS 状态（`host` 同时匹配有无加密的连接，`hostssl`/`hostnossl`/`hostgssenc`/`hostnogssenc` 只匹配对应状态）、地址（掩码比较、主机名、`samehost`/`samenet`）、库名与角色。首个全部通过的规则写入 `port->hba` 后立即返回。
7. 全部不匹配时分配一个 `uaImplicitReject` 的 `HbaLine` 赋给 `port->hba`，即隐式拒绝；因此"没有任何规则匹配"与"显式 reject 规则"在认证阶段表现为同一类结果，但诊断来源不同。

要点与细节：**行级错误 vs 文件级失败**。`parse_hba_line` 对每一行独立判断：连接类型、地址格式、方法名不合法 → 该行带 `error_msg` 并继续解析别的行（`load_hba` 记住 `ok`、继续，以收集尽可能多的错误）；而「整份文件读不了」「零条规则」这类整体问题才让 `load_hba` 返回 false。**「不可用」的行**：写 `hostssl` 但没有 SSL 支持、写 `hostgssenc` 但没有 GSS 支持时，这行不会让文件失败，而是带 `error_msg`，匹配时直接跳过（因为连接类型不可能满足）。**地址匹配**：`ip_cmp_method` 决定是「掩码比较」（把地址与掩码按位与后比较，IPv4/IPv6 都要处理）、「主机名」（做反向 DNS 与名前向解析比对，可能较慢）、`samehost`（对端与服务器是同一主机）还是 `samenet`（在同一子网）；主机名匹配需要把地址解析成名字（`pg_getnameinfo_all`），并有超时与缓存考虑。**库名与角色名**：支持 `all`、`sameuser`（库名与用户名相同）、`samerole`（在同一个角色/组里）、逗号分隔列表、以及正则（`regcomp_auth_token` 编译成 `regex_t`，匹配时 `regexec`）。**整份替换**：`load_hba` 在 `PostmasterContext` 里的一个子上下文解析，成功后 `MemoryContextDelete` 旧上下文并换指针；失败则 `MemoryContextDelete` 新上下文、返回 false，由调用者决定（启动期 FATAL、重载期保持旧配置）。**规则视图**：`pg_hba_file_rules` 这类系统视图把解析结果（含 `error` 字段）暴露出来，方便在不重载的情况下检查配置。**匹配顺序**：`check_hba` 从 `parsed_hba_lines` 头部开始逐个比较，第一个全过的就返回；`port->hba` 之后被认证方法使用。

补充两处实现：**`check_hba` 的比较顺序** 是按「便宜且区分力强」排列的 —— 先比连接类型（`uaLocal` 与地址族），再比 SSL/GSS 状态，再比地址（掩码按位与比较，或主机名匹配），再比数据库名与角色名；有任何一项不匹配就跳到下一行。角色名匹配时用 `get_role_oid(port->user_name, true)` 得到的角色 OID 去和 `roles` 列表里的名字比较（名字先 `get_role_oid(name, true)` 转成 OID，`all` 则直接通过）；若请求的角色在目录里不存在，`get_role_oid` 返回 `InvalidOid` 且不报错（后续认证过程会以「角色不存在」报错）。**主机名匹配**：把 `port->raddr` 用 `pg_getnameinfo_all` 反解成名字并与规则里的 `hostname` 比较（不区分大小写），必要时还会再正向解析一次确认（防止 DNS 伪造），失败则视为不匹配。**`load_hba` 的原子替换**：在 `PostmasterContext` 下 `AllocSetContextCreate` 一个子上下文，解析完所有行后若 `ok` 且列表非空，先 `MemoryContextDelete(parsed_hba_context)`（释放旧规则）再把 `parsed_hba_context` 和 `parsed_hba_lines` 指向新的；这样「旧规则的所有 `HbaLine` 都在旧上下文里，删除后就没有引用」——因此必须在切换前确认没有连接仍引用旧规则（实现上以「HBA 只在重载时整体重建，而已建立连接早已完成 HBA 选择」为前提）。

## 一次操作里数据怎么变


看一次 SIGHUP 触发的重载，以及一次随之而来的新连接。

postmaster 收到 `SIGHUP` 后，在 `ServerLoop` 里处理配置重载，其中一项是 `load_hba()`。它 `open_auth_file` 打开 `pg_hba.conf`（可能还包含 `include` 的文件），`tokenize_auth_file` 逐行分词；然后在 `PostmasterContext` 下 `AllocSetContextCreate` 一个 `hba parser context`（`hbacxt`）。它遍历每一行：空行与注释行被跳过，其余行交给 `parse_hba_line`。假设第 7 行把连接类型写成了 `hostssl` 但这台服务器没有编译 SSL —— 这一行会得到一个 `error_msg`（而不是让整个加载失败），仍然被放进 `new_parsed_lines`（匹配时会被它的 `error_msg` 跳过）。假设第 12 行的地址写成了非法字符串 —— `parse_hba_line` 报错，`load_hba` 把 `ok` 置为 false 后继续解析剩余行，以便把多个错误一次性报告出来。

如果 `ok` 为真且列表非空：先删除旧的 `parsed_hba_context`，然后 `parsed_hba_context = hbacxt`，`parsed_hba_lines = new_parsed_lines` —— 一次指针交换完成切换。如果 `ok` 为 false（或零条规则）：`MemoryContextDelete(hbacxt)`，返回 false；`parsed_hba_lines` 还是旧的那份，于是当前配置继续生效（重载失败时），只有启动期的失败才会让 postmaster `FATAL` 退出。

随后一个新连接到来：`BackendInitialize` 收完启动包后进入 `ClientAuthentication`，调 `hba_getauthmethod(port)` → `check_hba(port)`。它先用 `get_role_oid(port->user_name, true)` 尝试取角色 OID（可能无效，不报错），然后按 `parsed_hba_lines` 的顺序逐行检查：连接是不是 Unix socket（`uaLocal` 只匹配 Unix socket）；SSL/GSS 状态（`host` 匹配任意，`hostssl` 要求已加密）；远程地址是否在该行的地址/掩码内（或主机名匹配 / `samehost` / `samenet`）；数据库名是否在 `databases` 里（`all` 或相同名字或 `sameuser` 等）；角色名是否在 `roles` 里。假设第一行完全匹配，`port->hba` 被设为指向它，函数返回。`ClientAuthentication` 读到 `port->hba->auth_method`（比如 `uaSCRAM`），进入 SCRAM 的认证流程。若没有任何行匹配，`port->hba` 被设为静态的隐式拒绝行，认证阶段直接拒绝连接。

### 一条被「不可用」标记的规则

假设配置文件里写了 `hostssl all all 10.0.0.0/8 scram-sha-256`，但服务器启动时没有配置 SSL（`ssl = off` 或编译未启用）。`parse_hba_line` 会把这一行的 `conntype` 设为 `uaTCPSSL`，同时因为 `ssl` 未启用而设置 `error_msg`（类似「hostssl is not supported」）；它仍然进入 `parsed_hba_lines`（否则 `pg_hba_file_rules` 就看不到它）。之后 `check_hba` 遍历到这一行时，若连接是 TCP 加密连接（理论上不会有，因为没启用 SSL），会继续比对；而有 `error_msg` 的行会被直接跳过（`if (line->error_msg) continue;`）。这就实现了「行级不可用只影响这一行，不影响整份文件」的行为。

### 一条命中的规则如何一路传下去

假设选中的是 `host all all 192.168.1.0/24 scram-sha-256`：`check_hba` 把 `port->hba = line` 并返回。`ClientAuthentication` 随后 `switch (port->hba->auth_method)`：`uaSCRAM` → 调 `CheckSCRAMAuth(port, ...)`，它读 `port->hba` 里的 `auth_arg`（如 scram 的迭代次数等，如果有）并开始发送 `AuthenticationSASL` 消息。若选中的是 `uaTrust`，`ClientAuthentication` 直接返回成功，随后进入 `InitPostgres`；若 `uaReject` 则发 `ErrorResponse`（「pg_hba.conf rejects connection for host ...」）并退出；隐式拒绝时同样发拒绝消息，只是消息里不含规则文件/行号。认证成功后，`port->hba` 仍留在 `Port` 上，可以被后续的 `pg_stat_activity` 之类或日志记录查询（例如 `log_connections` 输出里包含规则来源）。

## 边界与常见误解


- **误解：HBA 做认证。** 它只选规则与认证方法；口令校验、证书链、SCRAM 握手在 `auth.c` 等文件里实现。
- **误解：一行写错整个文件就失效。** 行级的解析错误（如缺字段、非法值）只让那一行带 `error_msg`、匹配时被跳过；只有整体性失败（读文件失败、零条规则）才会保留旧配置。
- **误解：没有规则匹配会报「配置错误」。** 会隐式拒绝（`uaImplicitReject`），表现为连接被拒，而不是提示「配置文件有问题」。
- **误解：`host` 行只匹配非 SSL 连接。** `host` 同时匹配 SSL 与非 SSL；只匹配加密连接要用 `hostssl`，只匹配明文用 `hostnossl`。
- **误解：重载 `pg_hba.conf` 会断开已有连接。** 不会。已建立的连接早已选定 `port->hba`，重载只影响之后的新连接；它们也不会重新匹配。
- **误解：HBA 里能写 SQL 授权规则。** 不能。它不理解角色权限，也不做任何 SQL 授权检查；角色名只用于规则匹配。
- **误解：规则会挑「最优的一条」。** 不会，就是按顺序首个匹配 —— 顺序即优先级（例如把更具体的规则写在前面）。
- **边界**：本页只讲规则的解析、加载与匹配。认证方法的实现、证书链校验、TLS 会话、SCRAM 的密码学细节都在别的页面。

- **误解：一行写错会导致整份 `pg_hba.conf` 被忽略。** 不是：行级错误（缺字段、非法值、`hostssl` 但没开 SSL）只让该行带 `error_msg` 并在匹配时被跳过；只有整体性失败（打不开文件、零条规则）才让 `load_hba` 返回 false、保留旧配置。
- **误解：规则可以写「优先级」或权重。** 没有；就是按文件顺序取第一个匹配。
- **边界**：`pg_hba.conf` 之外还有 `pg_ident.conf`（ident/peer 认证时的系统用户名到数据库角色名的映射）等认证配置文件，属于认证方法一侧，不在本页展开。

## 关键取舍


- **源码事实：**`load_hba` 采用临时上下文构建、成功后整份替换，失败则保留旧列表并返回 false，由调用者决定是启动 FATAL 还是保持当前配置。**架构推论：**以失败时不生效为代价保证规则集始终是某个完整文件的一致快照；若逐行增量更新，半个文件的错误配置可能已经部分接管匹配顺序。
- **源码事实：**`check_hba` 按首个匹配行即返回，`host` 规则同时匹配 SSL 与非 SSL 连接，`hostssl` / `hostnossl` 各自只匹配对应状态。**架构推论：**这使路由决策由规则顺序完全决定，运维可通过行序表达优先级；若对所有匹配行做加权或最优选择，配置语义将不再可预测。
- **源码事实：**无匹配时使用 `uaImplicitReject` 而非报错缺少规则。**架构推论：**默认拒绝避免"漏写规则即放行"的安全风险，代价是配置错误表现为连接被拒而非明显配置错误；若默认放行，任何规则漏配都会成为认证绕过。

- **源码事实：`load_hba` 采用临时上下文构建、成功后整份替换，失败则保留旧列表并返回 false，由调用者决定是启动 FATAL 还是保持当前配置。** 架构推论：以失败时不生效为代价保证规则集始终是某个完整文件的一致快照；若逐行增量更新，半个文件的错误配置可能已经部分接管匹配顺序。
- **源码事实：`check_hba` 按首个匹配行即返回，`host` 规则同时匹配 SSL 与非 SSL 连接，`hostssl`/`hostnossl` 各自只匹配对应状态。** 架构推论：这使路由决策由规则顺序完全决定，运维可通过行序表达优先级；若对所有匹配行做加权或最优选择，配置语义将不再可预测。
- **源码事实：无匹配时使用 `uaImplicitReject` 而非报错缺少规则。** 架构推论：默认拒绝避免「漏写规则即放行」的安全风险，代价是配置错误表现为连接被拒而非明显配置错误；若默认放行，任何规则漏配都会成为认证绕过。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/libpq/hba.c` | `load_hba` | 分词并逐行解析整份文件，成功时原子替换规则列表。 |
| `src/backend/libpq/hba.c` | `parse_hba_line` | 校验连接类型并编译库名/角色/地址与认证方法字段为 HbaLine。 |
| `src/backend/libpq/hba.c` | `check_hba` | 按顺序逐行匹配连接属性，首个匹配行写入 `port->hba`。 |
| `src/backend/libpq/hba.c` | `hba_getauthmethod` | 连接入口，转调 `check_hba` 以确定认证方法。 |

- `src/backend/libpq/hba.c`：`load_hba`、`parse_hba_line`、`tokenize_auth_file`、`check_hba`、`hba_getauthmethod`、`parse_hba_auth`、`regcomp_auth_token`、`pg_hba_file_rules` 视图的实现。
- `src/backend/libpq/auth.c`：`ClientAuthentication`（按 `port->hba->auth_method` 分派到各认证方法）、`CheckRADIUSAuth`、`CheckLDAPAuth` 等。
- `src/backend/libpq/auth-scram.c`：SCRAM 认证流程；`src/backend/libpq/be-secure-openssl.c`：TLS 会话与证书。
- `src/include/libpq/hba.h`：`HbaLine`、`UserAuth` 等定义；`src/include/libpq/libpq.h`：`Port`（含 `hba` 字段）。

## 参考

- [PostgreSQL 文档：pg_hba.conf 文件](https://www.postgresql.org/docs/current/auth-pg-hba-conf.html) —— 说明规则字段、连接类型与匹配顺序。
- [PostgreSQL 官方源码：HBA 解析与匹配](https://github.com/postgres/postgres/blob/master/src/backend/libpq/hba.c) —— 对照行解析、整份替换与逐行匹配实现。

## 与主核 / AI 的关系


暂无直接对应。主核若需要连接级准入控制，可借鉴"整份配置原子替换 + 首匹配即决定 + 无匹配即拒绝"三条原则；具体认证方法与会话建立不在该层。

HBA 是「把安全策略数据化、把匹配算法固定、把具体认证插件化」的典型：规则文件是可读的文本、顺序即优先级、默认拒绝；而认证方法（口令、证书、外部系统）由各自的实现处理，HBA 只做路由。对自研内核的启发：其一，规则匹配要明确「首个匹配即返回」并且默认拒绝（fail-closed）；其二，配置加载采用「整份解析 + 原子替换」，避免半份配置生效；其三，行级错误与文件级错误分开报告，便于运维定位。注意 `host` 与 `hostssl` 的语义差别（是否要求加密）也是很多部署问题的来源。

