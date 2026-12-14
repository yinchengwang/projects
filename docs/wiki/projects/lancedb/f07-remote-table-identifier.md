---
project: lancedb
feature: remote-table-identifier
title: 远端数据库句柄与标识拼接：命名空间路径加表名如何变成服务端 ID
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/db.rs
    symbols: [RemoteDatabase, build_compound_identifier, build_table_identifier, build_namespace_identifier, build_cache_key, namespace_identifier, create_table]
  - path: rust/lancedb/src/remote/catalog.rs
    symbols: [RemoteCatalog, ScopedHeaderProvider, database]
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [validate_table_name, validate_namespace, validate_database_name]
---

# 远端数据库句柄与标识拼接：命名空间路径加表名如何变成服务端 ID

## 先讲个场景

企业版里同一张表可以出现在不同命名空间下：`["team", "search"]` 路径下的 `events` 表，和 `["team", "recs"]` 路径下的同名 `events` 表是两张完全不同的表。调用方看到的 API 都是 `db.open_table("events", namespace_path=["team", "search"])`——路径和名字是两个独立参数。但服务端只认一个字符串标识，于是客户端必须把两段拼起来。拼接规则看起来简单：用 `$` 把路径各段和表名连成一串。可一旦表名本身含 `$`，或者命名空间路径深度变化，问题就来了：两个不同的逻辑表会不会拼出同一个标识？本地缓存键会不会串？切到另一条路径后，缓存里的旧版本会不会被误用？

这一页就讲这一层：`build_compound_identifier` / `build_table_identifier` 怎么拼服务端标识、`build_cache_key` 为什么不用拼接结果当键、catalog 根路径下的数据库名怎么 percent 编码，以及同一 `create_table` 调用在远端与本地两条路径上为什么行为不同。Lance 内核不在本仓，不在这里展开。

<figure class="wiki-viz" data-viz="lancedb-remote-identifier-struct" data-kind="struct-layout" data-title="复合标识的分段拼装与转义布局：namespace 各段用 $ 连接，表名单独校验，缓存键用长度前缀"></figure>

## 一句话职责

`RemoteDatabase` 把「命名空间路径 + 表名」拼成服务端标识：普通场景用 `build_table_identifier` 先校验名字再按 `$` 连接各段，catalog 根场景用 `namespace_identifier` 对可含斜杠的数据库名做 URL 编码；本地表缓存另用 `build_cache_key` 按「u32 长度 + 字节」生成无歧义的十六进制键，从而与分隔符选择无关。远端 `create_table` 拒绝本地写参数后走 HTTP 端点，本地实现则写目录。

## 机制是什么

### 拼接函数只有四个，但用途分两类

`build_compound_identifier(name, namespace)` 是最底层的拼接：`namespace.join("$")` 得到路径串，若路径非空再补一个 `$`，最后追加表名。`build_table_identifier` 在它前面加 `validate_table_name(name)`，得到用于 URL 的表标识；`build_property_graph_identifier` 换成 `validate_property_graph_name`，同一套拼接。`build_namespace_identifier` 只拼路径：空路径返回 `ID_DELIMITER`（一个 `$`）表示根命名空间，非空则 `namespace.join(ID_DELIMITER)`，前面先 `validate_namespace`。

这类标识的注释写得很明确：不需要 percent 编码，因为校验函数保证只含 URL 安全字符。换句话说，安全性来自入口校验，而不是拼接时的转义。这也解释了为什么表名里带 `$` 会出问题——`$` 本身是 URL 安全字符，能通过 `validate_table_name`，但它同时是分隔符，拼进标识后无法区分「路径段结束」与「名字里的字符」。

### 缓存键刻意不用拼接结果

`build_cache_key(name, namespace)` 完全独立：对每个命名空间段和表名，先写 `u32` 小端长度，再写原始字节，最后把整个字节序列转成十六进制字符串。注释说这个格式「完全无歧义，不受 delimiter 或内容影响」。这是针对分隔符碰撞的防御：`a$b` 表名在 `[]` 路径下与 `b` 表名在 `["a"]` 路径下会拼出同一个复合标识 `a$b`，但两者的长度前缀序列不同，缓存键不会撞。远端表缓存（`table_cache`）按这个键存版本，`drop_table` / `commit` 等操作用它失效缓存。

### catalog 根路径要特殊处理数据库名

`namespace_identifier` 处理的是另一类场景：catalog 根下的第一层 namespace 其实是数据库名，可以含字面斜杠，因此不能用普通 `validate_namespace`。它在 `is_catalog_root` 为真时，第一段走 `validate_database_name`，其余走 `validate_namespace`，然后对每个组件做 `urlencoding::encode` 再按 `$` 连接。这样数据库名里的 `/` 被编码进 URL，不会把路径结构搞乱。`RemoteCatalog` 的 `create_database` / `drop_database` / `connect_database` 都通过 root 调用这些命名空间 API，所以数据库名的编码规则直接影响多库管理能否正确定位到库。

### 远端 create_table 走 HTTP，本地走目录写入

`RemoteDatabase::create_table` 的前半段是一串拒绝检查：若带 `initial_bases` 或 `allow_external_blob_outside_bases` 报 `NotSupported`（提示企业版不支持），若带 `write_options`（含 `storage_options`）、`location`、`namespace_client` 也逐一拒绝。注释写明原因：远端 create 端点不传输 Lance 写参数，静默改用服务端格式会丢掉调用方意图，尤其 overwrite。通过后把数据 `scan_as_stream()` 序列化成 Arrow stream body，POST 到 `/v1/table/{identifier}/create/`，`mode` 作为 query 参数，content-type 用 `ARROW_STREAM_CONTENT_TYPE`。响应 400 且正文含 `already exists` 时，按 mode 分：`Create` 报 `TableAlreadyExists`，`ExistOk` 则转去打开已有表。

本地 `ListingDatabase::create_table` 不经过这套 HTTP 路径：它把表当对象存储目录下的 `*.lance` 条目，写参数是 `lance::dataset::WriteParams`，存储选项经 `prepare_write_params` 继承。同一行 `create_table` 调用，远端要先把本地专有参数清空才能发出，本地则直接用这些参数。

<figure class="wiki-viz" data-viz="lancedb-remote-identifier-flow" data-kind="flow-chart" data-title="建表请求在远端与本地两条处理路径的分叉：远端走 HTTP 端点，本地走目录写入"></figure>

## 数据结构长什么样

远端句柄这一层的数据结构有个共同特点：给服务端看的标识和给客户端自己用的键各成一套。理解了这一点，就能解释为什么表名相同、路径不同的两张表不会在缓存里串味，也不会在 URL 里搞混。本节先把三种标识形态并列，再列出建表请求在远端被拒绝的参数清单——后者体现了「只写到调用交接处」的边界：我们只能确认客户端在发请求前做了什么，服务端如何处理不在本仓内。

### 标识、缓存键与作用域的三种形态

| 形态 | 生成函数 | 输入 | 用途 | 是否受分隔符影响 |
|---|---|---|---|---|
| 表标识 | `build_table_identifier` | 表名 + namespace 路径 | URL 路径中的 `/v1/table/{id}/...` | 是（用 `$` 连接） |
| 命名空间标识 | `build_namespace_identifier` | namespace 路径 | `/v1/namespace/{id}/table/list` | 是（空路径返回 `$`） |
| catalog 根标识 | `namespace_identifier` | 组件数组，首段是数据库名 | 根命名空间 API，含 URL 编码 | 是，但每段先编码 |
| 缓存键 | `build_cache_key` | 表名 + namespace 路径 | `table_cache` 的键 | 否（长度前缀） |

三种形态里，只有表标识会直接出现在 HTTP 路径中，因此它的校验最严格。命名空间标识多了一个「空路径表示根」的特殊规则，这与命名空间规范一致。catalog 根标识之所以需要单独处理，是因为数据库名允许包含斜杠，普通 namespace 校验不接受这种字符。缓存键则完全独立于前三者——它不参与任何对外请求，只服务于客户端本地的版本缓存。

### 分隔符与编码常量

`ID_DELIMITER` 是 `$`，既是默认命名空间分隔符，也是根命名空间的表示。`build_compound_identifier` 用字面 `'$'` 拼路径与表名；`build_namespace_identifier` 用 `ID_DELIMITER`。catalog 根路径下，数据库名里的斜杠由 `urlencoding::encode` 编码，避免与 URL 路径分隔符混淆；普通表标识则依赖 `validate_table_name` / `validate_namespace` 保证 URL 安全。

### 远端 create_table 拒绝的参数清单

| 参数 | 拒绝原因 | 触发位置 |
|---|---|---|
| `initial_bases` 非空 | 携带 blob 数据放置与 URI 解析语义，服务端无法满足 | `lance_write_params` 检查 |
| `allow_external_blob_outside_bases` | 同上 | 同上 |
| `write_options`（含 `storage_options`） | 远端 create 端点不传输 Lance 写参数 | 逐项检查 |
| `location` | 远端表位置由服务端决定 | 逐项检查 |
| `namespace_client` | 远端连接已自带命名空间客户端 | 逐项检查 |

这些检查都发生在消费数据或发请求之前，所以错误是「调用方参数不被接受」，而不是「服务端返回模糊错误」。这也是 brief 里强调的「只写到构建器/调用交接处」——我们没有服务端实现源码，能确认的只是客户端在发请求前做了什么。值得注意的是检查顺序：`initial_bases` 与 `allow_external_blob_outside_bases` 先被点名，注释解释说它们携带数据放置与 URI 解析语义，服务端无法满足；然后才是 `write_options`、`location`、`namespace_client` 这三项通用参数。这种顺序安排让错误信息更具体——调用方一眼能看出是哪个 blob 相关选项不能用，而不是收到一条笼统的「write_options 不支持」。

<figure class="wiki-viz" data-viz="lancedb-remote-identifier-state" data-kind="state-diff" data-title="同一张表换命名空间路径后标识与缓存键的差异：路径深度改变标识，缓存键随之更换"></figure>

## 怎么实现的

### 第一步：校验在前，拼接在后

`build_table_identifier` 先 `validate_table_name(name)`，成功才调 `build_compound_identifier`。`build_namespace_identifier` 先 `validate_namespace(namespace)`。`utils/mod.rs` 里的校验函数保证名字只含 URL 安全字符——这是拼接结果能直接放进 URL 路径的前提。校验失败时错误从构建函数返回，不会发出请求。

### 第二步：按 `$` 连接各段

`build_compound_identifier` 的逻辑是：`namespace.join("$")`，若 namespace 非空则再追加一个 `$`，最后 `push_str(name)`。所以 `["team","search"]` + `events` 得到 `team$search$events`，空路径 + `events` 得到 `events`。`build_namespace_identifier` 对空路径返回 `$`，对 `["team","search"]` 返回 `team$search`。

### 第三步：缓存键走独立路径

`build_cache_key` 对每个组件写 `u32` 小端长度加原始字节，最后整段转十六进制。这条路径不调用任何拼接函数，也不看 `ID_DELIMITER`。这样即便两个逻辑表拼出的标识相同，缓存键也不同。源码测试明确覆盖了「表名含 delimiter 不应造成缓存碰撞」这一情形。

### 第四步：catalog 根下对数据库名编码

`namespace_identifier` 在 `is_catalog_root` 为真时区别对待第一段：它可能是含斜杠的数据库名，走 `validate_database_name`，其余段走 `validate_namespace`，然后每段 `urlencoding::encode` 再 join。非根场景直接交给 `build_namespace_identifier`。这让「命名空间路径」与「数据库名」在同一套根 API 上共存。

### 第五步：建表请求的两条分叉

远端 `create_table` 先做完拒绝检查，再把数据序列化成 Arrow stream，拼出 `identifier`，POST `/v1/table/{identifier}/create/?mode=...`。本地 `ListingDatabase` 则把建表翻译成对象存储目录操作，写参数直接传给底层。两条路的交接点就在 `Database` trait 的 `create_table` 方法：上层调用相同，实现分叉。

## 一次操作里数据怎么变

从定位表到建表，标识在客户端与服务端之间各有一份用途：客户端用缓存键做本地去重，服务端用标识定位资源。下表把一次完整操作拆开，重点看每一步里「客户端算出什么」与「服务端看到什么」。这样能分清哪些变化只是本地字符串计算，哪些会真正进入 HTTP 请求。

| 步 | 动作 | 客户端 | 服务端 | 备注 |
|---|---|---|---|---|
| 0 | `open_table("events", ["team","search"])` | 计算 `team$search$events` 与长度前缀缓存键 | 尚未参与 | 名字先校验 |
| 1 | 请求 `/v1/table/team$search$events/describe/` | 暴露标识 | 按标识定位表 | 标识含 `$` 分隔符 |
| 2 | 缓存写入 | `table_cache.insert(cache_key, version)` | 无 | 键与标识不同形态 |
| 3 | 换路径 `["team","recs"]` | 新标识 `team$recs$events`，新缓存键 | 定位到另一张表 | 旧缓存不会命中 |
| 4 | `create_table(..., write_options=Some(...))` | 远端路径直接报 `NotSupported` | 未收到请求 | 拒绝在发请求前 |
| 5 | `create_table` 合法参数 | 序列化 Arrow stream，POST create 端点 | 服务端建表 | mode 走 query 参数 |
| 6 | 响应 400 含 `already exists` | `Create` 报 `TableAlreadyExists`；`ExistOk` 转 open | 表已存在 | 按 mode 分叉 |

第 0 步到第 2 步是标识与缓存键的分工：标识给服务端定位表，缓存键给客户端本地去重。第 3 步说明为什么不能用标识当缓存键——路径一变标识就变，而缓存键也必须变，否则会拿旧版本。注意这里的「缓存失效」不是主动清理，而是键不同自然查不到。

第 4 步与第 5 步说明远端建表的拒绝发生在请求发出前：调用方传了本地写参数，客户端直接报 `NotSupported`，服务端根本不知道这次调用。这与「服务端返回错误」是两种不同的失败位置，排障时要分清。

再看标识与缓存键的分工，能得出一个实用的判断规则：凡是出现在 URL 路径里的字符串，都追求「服务端能按约定解析」，因此用 `$` 连接并依赖校验保证安全；凡是只在客户端内部做去重的键，都追求「绝无碰撞」，因此用长度前缀。两套规则服务于不同目标，强行合并成一套会同时牺牲可读性与正确性。源码测试覆盖「表名含 delimiter 不应造成缓存碰撞」，正说明这个分工是经过验证的设计，而不是偶然的实现差异。

## 关键取舍

### 取舍一：用 `$` 拼接，把安全性交给校验

好处是标识短、可读、与命名空间规范一致（根命名空间也用 `$` 表示）；代价是名字里的 `$` 会与分隔符冲突，只能靠 `validate_table_name` 禁止。这是「校验保证 URL 安全」与「分隔符选择」之间的耦合。

### 取舍二：缓存键独立设计，不复用标识

`build_cache_key` 用长度前缀换来与分隔符无关的无歧义性。代价是两套编码规则要同步维护；好处是即便将来换分隔符，缓存键也不受影响，且表名含 `$` 不会造成碰撞。

### 取舍三：catalog 根对第一层组件单独编码

数据库名可含斜杠，普通 namespace 校验不允许。把第一段单独走 `validate_database_name` 并 URL 编码，让多库管理与普通命名空间共用同一套根 API，代价是 `namespace_identifier` 比 `build_namespace_identifier` 多一条分支。

### 取舍四：远端建表显式拒绝本地写参数

好处是意图不会被静默改写，尤其 overwrite 场景不会「服务端用了自己的格式却以为按调用方要求写了」；代价是同一 `create_table` API 在远端与本地的可用参数集不同，调用方要按后端区分。

## 边界与常见误解

**误解一：以为标识和缓存键是同一个字符串。** 标识按 `$` 拼接给服务端用，缓存键按长度前缀生成给本地缓存用；两者形态与用途都不同。

**误解二：以为表名里的 `$` 会被自动转义。** `$` 是 URL 安全字符，能通过 `validate_table_name`，但它也是分隔符——冲突靠校验规避，而不是转义。

**误解三：以为空 namespace 路径拼出空标识。** `build_namespace_identifier` 对空路径返回 `$`（根命名空间），`build_table_identifier` 对空路径则直接返回表名。

**误解四：以为 catalog 根下的数据库名按普通 namespace 校验。** 它可含斜杠，走 `validate_database_name` 并在每段做 `urlencoding::encode`，与普通 namespace 不同。

**误解五：以为远端 create_table 会接受本地 write_options。** 它显式拒绝 `write_options`（含 `storage_options`）、`location`、`namespace_client`、`initial_bases`、`allow_external_blob_outside_bases`，报 `NotSupported`，且拒绝发生在发请求前。

**误解六：以为 400 `already exists` 一律报错。** `Create` 模式报 `TableAlreadyExists`，`ExistOk` 模式转去 `open_table`。

**误解七：以为命名空间变更会主动清空缓存。** 它只是换了标识与缓存键，旧键自然查不到；不是一次显式的缓存失效操作。

**误解八：以为远端 create_table 的拒绝会打到服务端。** 检查全部在客户端本地完成，服务端不会收到带非法参数的请求；这与服务端校验失败是两种位置。

**误解九：以为空路径的表名会被加上 `$` 前缀。** `build_compound_identifier` 只有在 namespace 非空时才追加 `$`，空路径直接返回表名；只有 `build_namespace_identifier` 对空路径才返回根标记 `$`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/remote/db.rs` | `RemoteDatabase` | 远端数据库句柄，持有 HTTP 客户端与表缓存 |
| `rust/lancedb/src/remote/db.rs` | `build_compound_identifier` | 按 `$` 连接 namespace 各段与名字 |
| `rust/lancedb/src/remote/db.rs` | `build_table_identifier` | 校验表名后生成 URL 表标识 |
| `rust/lancedb/src/remote/db.rs` | `build_namespace_identifier` | 校验 namespace 后生成标识，空路径返回 `$` |
| `rust/lancedb/src/remote/db.rs` | `build_cache_key` | 长度前缀 + 字节生成无歧义缓存键 |
| `rust/lancedb/src/remote/db.rs` | `namespace_identifier` | catalog 根下对数据库名编码 |
| `rust/lancedb/src/remote/db.rs` | `create_table` | 拒绝本地写参数后走 HTTP create 端点 |
| `rust/lancedb/src/remote/catalog.rs` | `ScopedHeaderProvider` | 为派生库连接注入数据库作用域头 |
| `rust/lancedb/src/utils/mod.rs` | `validate_table_name` | 表标识拼接前的 URL 安全校验 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/remote/db.rs`、`remote/catalog.rs`、`utils/mod.rs`，本页所有符号的出处。
- [LanceDB 企业版连接文档](https://docs.lancedb.com/)：命名空间路径、表名与企业版建表限制的用户侧说明。
- [URL 编码规范（RFC 3986）](https://www.rfc-editor.org/rfc/rfc3986)：`urlencoding::encode` 对数据库名中斜杠的编码依据。

## 与主核 / AI 的关系

主核里「复合标识」往往直接用在缓存键上，这里把两者分开的做法给 agent 系统设计三条启示：

1. **展示给外部的名字与内部缓存键要分开生成。** 标识追求可读与协议兼容，缓存键追求无歧义；让 agent 用同一个字符串既做 API 参数又做去重键，容易在含分隔符的名字上出错。
2. **转义不能靠「看起来安全」。** `$` 是 URL 安全字符却是这里的分隔符，靠校验规避冲突；生成路由或工具参数时，要明确列出保留字符，而不是依赖通用 URI 校验。
3. **远端与本地的可用参数集不同要在调用前拒绝。** lancedb 在发 HTTP 请求前就拒绝本地写参数，让错误停在客户端；给 agent 设计多后端工具时，应把「后端不支持的参数」在工具层拒绝，而不是让服务端返回模糊错误。
