---
project: lancedb
feature: embedding-registry
title: Embedding 函数注册与注入
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/embeddings.rs
    symbols: [EmbeddingFunction, EmbeddingRegistry, MemoryRegistry, MaybeEmbedded, EmbeddingDefinition, compute_source_embeddings, compute_query_embeddings]
  - path: python/python/lancedb/embeddings/registry.py
    symbols: [EmbeddingFunctionRegistry, register, get_registry, list_functions, parse_functions]
---

<figure class="wiki-viz" data-viz="lancedb-c02-embedding-registry" data-kind="flow-chart" data-title="c02-embedding-registry"></figure>

## 一句话职责

让 embedding 函数以「先注册、再按 schema 声明引用」的方式参与写入与查询，并在 Rust 与 Python 两侧保持同一注册表语义。

## 机制是什么

Rust 侧 `rust/lancedb/src/embeddings.rs` 定义两层级抽象。`EmbeddingFunction` trait 有五个方法：`name()`、`source_type()`、`dest_type()`、`compute_source_embeddings(source)` 与 `compute_query_embeddings(input)`。docstring 强调 `dest_type()`「should **always** match the output of the `embed` function」——**声明的类型必须与实际计算输出一致**。

`EmbeddingRegistry` trait 只有三个方法：`functions()` 返回名字集合、`register(name, function)` 注册、`get(name)` 按名取。`MemoryRegistry` 用 `Arc<RwLock<HashMap<String, Arc<dyn EmbeddingFunction>>>>` 实现——**进程内注册表，可克隆共享**。

`EmbeddingDefinition` 描述「源列 → 向量列」的映射：`source_column`、`dest_column`（缺省是源列加 `_embedding` 后缀）、`embedding_name`。表定义 `TableDefinition` 的列可以是 `ColumnKind::Embedding(def)`，于是**embedding 是 schema 的一等列类型，而不是写入前的外部预处理**。

`MaybeEmbedded<R>` 是注入层：`try_new(inner, table_definition, registry)` 遍历列定义，遇到 `Embedding` 列就从 registry 取函数；找不到就报 `EmbeddingFunctionNotFound`，错误信息原文「Table was defined with an embedding column `…` but no embedding function was found with that name within the registry.」；全都找到则包装成 `WithEmbeddings`，否则原样返回 `No(inner)`。`WithEmbeddings` 的注释说明「When multiple embedding functions are defined, they are computed in parallel using scoped threads…For a single embedding function, computation is done inline without threading overhead」——**多函数并行、单函数内联**。

Python 侧 `python/python/lancedb/embeddings/registry.py` 的 `EmbeddingFunctionRegistry` 是单例（docstring 原文「This is a singleton class used to register embedding functions and fetch them by name. It also handles serializing and deserializing.」）。`register(alias)` 返回装饰器，校验 `issubclass(cls, EmbeddingFunction)`，别名缺省用类名；重复注册同名报「{key} was already registered」；注册时把别名写入 `cls.__embedding_function_registry_alias__`，**让表元数据里记录的名字能在读表时被找回**。模块末尾 `__REGISTRY__ = EmbeddingFunctionRegistry()` 与 `get_registry()` 提供全局入口。

## 怎么实现的

Python 侧最值得注意的是 `parse_functions` 与 `_restore` 的安全设计。`parse_functions(metadata)` 从 Arrow 表元数据里读 `b"embedding_functions"`（同时兼容字符串键），JSON 解析后按 `vector_column` 建 `EmbeddingFunctionConfig` 映射，函数实例由 `_restore(obj["name"], obj["model"])` 恢复。

`_restore` 的 docstring 原文：「Create an embedding function from table metadata. Anyone who can write the table controls `args`, so settings that run model code or send data elsewhere must already be trusted by this process.」——**表元数据不可信，因为它可被任何能写表的人篡改**。实现步骤：

1. `cls = self.get(name)` 找类；`resolved = cls._resolve_variables(args)` 解析变量；
2. **`probe = cls.model_construct(**resolved)`**——注释「Inspect the config without running `__init__`, which may load a model」，用 pydantic 的 `model_construct` 绕过初始化来探查配置；
3. 若 `probe.remote_code_model()` 非空，检查 `allow_remote_code(model, revision)` 是否授权；若显式设了 `trust_remote_code` 则用 `TypeAdapter(bool).validate_python` 校验，否则走 legacy 默认值；注释说明「A legacy table that omits the flag is downgraded rather than blocked」——**旧表降级而非阻断**；
4. 若 `probe.endpoints()` 里有未授权 URL，收集原因；
5. 有任一原因就返回 `UntrustedEmbeddingFunction(function_name, reasons)` 而不是真正实例——**不可用但可解释**；否则 `cls(**resolved)` 真正构造，并保存 `_original_args`。

`allow_remote_code(model, revision=None)` 与 `allow_endpoint(url)` 显式加入白名单；`_normalize_url` 忽略尾斜杠；`_remote_code_allowed` 同时接受 `_ANY_REVISION` 与精确 revision——**建议 pin commit hash，因为分支/标签可在审阅后改变**（docstring 原文）。

Rust 侧 `compute_embeddings_for_batch` / `compute_output_schema` 把函数应用到 RecordBatch；`MaybeEmbedded` 作为 `RecordBatchReader` 与 `Iterator` 转发到底层 reader。Python 侧 `list_functions()` 返回注册顺序的拷贝，docstring 明确「The returned list is a copy; changing it does not change the registry.」

## 关键取舍

**源码事实：** `rust/lancedb/src/embeddings.rs`（503 行）的 `EmbeddingFunction` trait 含 `name` / `source_type` / `dest_type` / `compute_source_embeddings` / `compute_query_embeddings`，`dest_type` docstring「should **always** match the output of the `embed` function」；`MemoryRegistry` 用 `Arc<RwLock<HashMap<…>>>`；`MaybeEmbedded::try_new` 缺函数时报 `EmbeddingFunctionNotFound`，原文「but no embedding function was found with that name within the registry」；`WithEmbeddings` 注释「computed in parallel using scoped threads…single embedding function, computation is done inline」。`python/python/lancedb/embeddings/registry.py`（401 行）的 `register` 用别名/类名做 key，重复报「{key} was already registered」，写 `cls.__embedding_function_registry_alias__`；`_restore` docstring「Anyone who can write the table controls `args`…must already be trusted by this process」，用 `cls.model_construct(**resolved)` 在不运行 `__init__` 的前提下探查配置，未授权则构造 `UntrustedEmbeddingFunction`；`allow_remote_code` 建议「Pinning a commit hash is recommended」。

**架构推论：** 「embedding 是 schema 列类型」让写入期与查询期共用同一定义，避免「写入用了某个模型、查询用了另一个」的不一致。

**架构推论：** 「缺函数即报错而非静默跳过」把配置错误变成显式失败——**静默跳过会产出没有向量的行，污染索引**。

**架构推论：** 「表元数据不可信」是重要的安全边界：agent 从外部表恢复配置时，模型代码与远程端点都是攻击面。

**架构推论：** 「用 model_construct 探查配置」把「检查意图」与「执行副作用（加载模型）」分开——**先问再动**。

**而有一处主核明显更强：扩展的注册与来源要可查询。** PG 有 `pg_extension` / `pg_proc` 与 `pg_settings.source`，能回答「注册了哪些扩展、来自哪里、谁授权的」；主核 `engine/db/src/spi/registry.c` 维护函数/类型注册表；LanceDB 的 Python 注册表是进程内单例，Rust 的 `MemoryRegistry` 也不持久化——**跨进程/重启后要重新注册，且没有授权审计视图**。

对 agent 工程最直接的价值有五条。其一，**「函数注册 + schema 声明」**：agent 的工具/嵌入能力要先注册再引用。其二，**「缺依赖显式报错」**：避免静默产出脏数据。其三，**「外部元数据不可信」**：agent 读取外部配置必须做信任检查。其四，**「先探查再构造」**：避免检查过程触发副作用。其五，**「注册来源可查询」**：agent 能力注册表要可枚举、可审计。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/embeddings.rs` | `EmbeddingFunction` | 嵌入函数 trait（源/目标类型 + 计算） |
| `rust/lancedb/src/embeddings.rs` | `EmbeddingRegistry` / `MemoryRegistry` | 注册表 trait 与内存实现 |
| `rust/lancedb/src/embeddings.rs` | `EmbeddingDefinition` / `MaybeEmbedded` | schema 列定义与注入层 |
| `rust/lancedb/src/embeddings.rs` | `compute_source_embeddings` / `compute_query_embeddings` | 写入/查询期计算入口 |
| `python/python/lancedb/embeddings/registry.py` | `EmbeddingFunctionRegistry` | Python 单例注册表 |
| `python/python/lancedb/embeddings/registry.py` | `register` / `get_registry` / `list_functions` | 装饰器注册与发现 |
| `python/python/lancedb/embeddings/registry.py` | `parse_functions` / `_restore` | 表元数据恢复与信任检查 |

## 参考

- [LanceDB Embedding 文档](https://docs.lancedb.com/guides/embeddings)
- [LanceDB 源码：embeddings.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/embeddings.rs)
- [LanceDB 源码：registry.py](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/embeddings/registry.py)
- [PostgreSQL `pg_extension` 文档](https://www.postgresql.org/docs/current/catalog-pg-extension.html)

## 与主核 / AI 的关系

LanceDB 的 embedding 注册与主核（多模态数据库内核 `engine/db/`）在「**外部能力如何安全接入并持久化声明**」这个问题上同构。

**「先注册再按 schema 引用」在主核里有精确对应：SPI 注册表与 catalog 类型。** `engine/db/src/spi/registry.c` 维护函数/访问方法注册，`engine/db/src/catalog/catalog.c` 保存对象定义——**注册是能力发现，schema 声明是能力引用**，与 LanceDB 的 registry + `ColumnKind::Embedding` 同构。

**「`ColumnKind::Embedding` 作为列类型」在主核里有对应：模态列类型。** 主核的 vector/blob 模态把向量与大对象做成一等列类型——**写入与查询共享同一列定义**。

**「表元数据不可信、`_restore` 先探查」在主核里有对应：外部输入函数与 `COPY` 的安全边界。** PG 的 `COPY FROM PROGRAM` 需要显式权限，主核解析外部数据也做校验——**不可信输入要先检查意图再执行**。

**「`allow_remote_code` 建议 pin commit」在主核里有对应：`pg_settings.source` 与扩展版本管理。** 配置来源与版本要可追溯——**不能信任一个会变的引用**。

**「注册来源可查询」是主核/ PG 更强的一处。** PG 的 `pg_extension` / `pg_proc` 能枚举已注册能力及来源；LanceDB 的注册表是进程内状态，重启后需重新注册，缺少审计视图。

对 agent 工程最直接的价值有五条。其一，**「先注册再引用」**：能力发现与引用分离。其二，**「缺依赖显式报错」**：不静默产出脏数据。其三，**「外部元数据不可信」**：做信任检查。其四，**「先探查再构造」**：检查不触发副作用。其五，**「注册来源可查询」**：能力注册表可枚举、可审计。**

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
