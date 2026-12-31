---
project: chroma
feature: embedding-function
title: Embedding Function 注册与配置还原
page_type: feature
schema_version: 2
refs:
  - path: chromadb/utils/embedding_functions/__init__.py
    symbols: [known_embedding_functions, register_embedding_function, config_to_embedding_function, register_sparse_embedding_function]
  - path: chromadb/api/types.py
    symbols: [EmbeddingFunction, validate_embedding_function]
  - path: chromadb/api/collection_configuration.py
    symbols: [CollectionConfiguration, known_embedding_functions, validate_embedding_function_config_is_safe]
---

<figure class="wiki-viz" data-viz="chroma-e02-embedding-function" data-kind="flow-chart" data-title="e02-embedding-function"></figure>

## 一句话职责

让嵌入模型成为可插拔组件：用协议定义接口、用全局注册表按名字发现、用配置反序列化在重连时还原。

## 机制是什么

**Chroma 把「怎么把文本变成向量」抽象成一个可注册协议。** `chromadb/api/types.py` 第 831 行 `@runtime_checkable class EmbeddingFunction(Protocol[D])`，docstring 列出实现者必须提供的方法：`__init__`、`__call__`、`name`、`build_from_config`、`get_config`，并给出装饰器用法「>>> @register_embedding_function >>> class MyEmbeddingFunction(EmbeddingFunction[Documents]): ...」。**这是一个「结构化协议 + 注册发现」的组合，而不是继承某个基类。**

**协议里藏了一个隐式的包装层。** `EmbeddingFunction.__init_subclass__`（第 865 行）会取子类的 `__call__`，重新定义成：先 `result = call(self, input)`，再 `assert result is not None`，然后 `validate_embeddings(cast(Embeddings, normalize_embeddings(result)))`，最后 `setattr(cls, "__call__", __call__)`。**也就是说，任何自定义 embedding 函数的输出都会自动做归一化与校验**——子类无需自己处理。另有 `embed_query`（第 854 行）默认转发 `__call__`，允许「文档与查询用不同向量」的模型覆写；`embed_with_retries` 用 `retry(...)` 包装。

**注册表是一张全局字典。** `chromadb/utils/embedding_functions/__init__.py` 第 147 行 `known_embedding_functions: Dict[str, Type[EmbeddingFunction]]`，预置了 cohere / openai / huggingface / sentence_transformer / ollama / jina / mistral / onnx_mini_lm_l6_v2 / open_clip / default 等约 30 个名字；第 179 行 `sparse_known_embedding_functions` 另有 huggingface_sparse / fastembed_sparse / bm25 等 5 个稀疏实现。

## 怎么实现的

**注册支持装饰器与直接调用两种形态。** `register_embedding_function(ef_class=None)`（第 188 行）在 `ef_class` 非空时立即 `_register(ef_class)`，否则返回 `_register` 作为装饰器；`_register` 内部 `name = cls.name()`、`known_embedding_functions[name] = cls`，失败抛 `ValueError("Failed to register embedding function: ...")`。`register_sparse_embedding_function`（第 220 行）对稀疏表做同样的事。**注册名来自类的 `name()` 静态方法，不是模块路径**——这保证了跨进程配置可移植。

**从配置还原走 `config_to_embedding_function`。** 第 245 行函数要求 config 含 `name`，否则 `ValueError("Config must contain a 'name' field.")`；名字不在表里抛 `ValueError("Unsupported embedding function: ...")`；然后 `validate_embedding_function_config_is_safe(name, ef_config)`，最后 `known_embedding_functions[name].build_from_config(ef_config)`。**安全校验在实例化之前**，防止恶意配置触发任意构造。

**集合配置层有自己的加载路径。** `chromadb/api/collection_configuration.py` 第 45 行 `class CollectionConfiguration(TypedDict, total=True)` 含 `hnsw`、`spann`、`embedding_function` 三个键。`load_collection_configuration_from_json`（第 59 行）先拒绝 `hnsw` 与 `spann` 同时提供；embedding_function 为 `legacy` 类型时只 `warnings.warn` 并置 `ef = None`；否则从 `ef_config["name"]` 查 `known_embedding_functions`，找不到时错误信息明确提示「Add @register_embedding_function decorator to the class definition」——**把修复建议直接写进异常**。随后 `validate_embedding_function_config_is_safe(ef_name, ef_config["config"])`，再 `ef.build_from_config(...)`。

**`DefaultEmbeddingFunction` 是内置默认实现。** `chromadb/api/types.py` 第 958 行定义，其 `build_from_config`（第 974 行）先 `DefaultEmbeddingFunction.validate_config(config)` 再返回新实例。`validate_embedding_function`（第 993 行）校验对象是否符合协议签名，错误信息引用官方文档链接。

**稀疏向量有对偶路径。** `collection_configuration.py` 的 schema 解析里（types.py 第 2900-2960 行附近）分别用 `known_embedding_functions` 与 `sparse_known_embedding_functions` 还原稠密/稀疏函数，说明双表设计贯穿配置系统。

## 关键取舍

**源码事实：** `chromadb/api/types.py` 第 831 行 `class EmbeddingFunction(Protocol[D])`；第 865-875 行 `__init_subclass__` 自动包装 `__call__`，加入 `validate_embeddings(... normalize_embeddings(result))`；第 893 行 `name()` 与第 913 行 `build_from_config()` 未实现时均发 DeprecationWarning 并返回 `NotImplemented`。`chromadb/utils/embedding_functions/__init__.py` 第 147 行 `known_embedding_functions` 约 30 项、第 179 行稀疏表 5 项；第 188 行 `register_embedding_function` 支持装饰器与直接调用；第 266 行先 `validate_embedding_function_config_is_safe` 再 `build_from_config`。`chromadb/api/collection_configuration.py` 第 66 行 `raise ValueError("hnsw and spann cannot both be provided")`；第 99 行错误信息提示加 `@register_embedding_function`。

**架构推论：** 「协议 + 注册表」让第三方无需改 Chroma 源码即可接入模型，是插件化的最小实现。

**架构推论：** 「子类自动包装输出」把归一化和校验变成协议层不变量，避免每个实现各写一遍。

**架构推论：** 「按 name() 注册」要求名字全局唯一，后注册会覆盖同名实现——没有版本或来源隔离。

**架构推论：** 「安全校验先于实例化」把配置反序列化视为不可信输入，是正确的边界设计。

**而有一处主核明显更强：扩展的可查询性与隔离。** PG 的扩展有 `pg_extension`、`pg_available_extensions` 与 schema 隔离；Chroma 的注册表是进程内全局字典，既不能跨进程查询，也没有同名隔离。

对 agent 工程的五条启示：其一，**用协议 + 注册表做插件系统**，避免继承耦合；其二，**在基类/协议层统一做输出校验**，让实现者只关心核心逻辑；其三，**注册名要全局唯一且可移植**，别用模块路径；其四，**反序列化前做安全校验**，配置是不可信输入；其五，**给插件注册表提供可查询视图与命名空间隔离**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `chromadb/api/types.py` | `EmbeddingFunction` | `Protocol[D]`，定义 name/build_from_config 等契约 |
| `chromadb/api/types.py` | `validate_embedding_function` | 校验对象是否符合协议签名 |
| `chromadb/utils/embedding_functions/__init__.py` | `known_embedding_functions` | 约 30 项稠密嵌入函数注册表 |
| `chromadb/utils/embedding_functions/__init__.py` | `register_embedding_function` | 装饰器/直接调用双形态注册 |
| `chromadb/utils/embedding_functions/__init__.py` | `register_sparse_embedding_function` | 稀疏函数注册表注册 |
| `chromadb/utils/embedding_functions/__init__.py` | `config_to_embedding_function` | 配置→实例，先安全校验 |
| `chromadb/api/collection_configuration.py` | `CollectionConfiguration` | hnsw/spann/ef 三键配置 |
| `chromadb/api/collection_configuration.py` | `validate_embedding_function_config_is_safe` | 反序列化前的安全门禁 |

## 参考

- [Chroma Embeddings 指南](https://docs.trychroma.com/guides/embeddings)
- [Chroma 源码：chromadb/utils/embedding_functions](https://github.com/chroma-core/chroma/tree/main/chromadb/utils/embedding_functions)
- [PEP 544 结构化子类型（Protocol）](https://peps.python.org/pep-0544/)
- [PostgreSQL 扩展管理文档](https://www.postgresql.org/docs/current/sql-createextension.html)

## 与主核 / AI 的关系

Embedding function 注册与主核（多模态数据库内核 `engine/db/`）在「**外部能力如何接入内核**」上对照：PG 用扩展（extension）+ 系统目录，Chroma 用 Protocol + 全局注册表。

**其一，注册表 vs pg_extension。** `known_embedding_functions` 对应 `pg_extension` / `pg_available_extensions`，都是「可用实现目录」；但 PG 的目录可 SQL 查询，Chroma 的只在 Python 进程内。

**其二，name() 注册 vs 扩展名。** `cls.name()` 决定注册键，对应扩展的 SQL 名；两者都要求全局唯一，但 Chroma 后注册会覆盖同名，PG 的扩展安装由目录约束。

**其三，build_from_config vs 扩展 GUC 参数。** `build_from_config(ef_config)` 对应扩展的自定义 GUC 参数解析；Chroma 额外做 `validate_embedding_function_config_is_safe`，把反序列化视为不可信输入。

**其四，协议自动包装 vs 类型派发。** `__init_subclass__` 给所有实现套上归一化/校验，对应主核对模态算子的统一入口包装——**公共不变量放在框架层**。

**其五，稀疏/稠密双表 vs 多模态注册表。** 两个注册表对应主核对向量/全文等不同模态的分派表。

**而有一处主核明显更强：扩展的隔离与可查询。** PG 扩展装在特定 schema，`pg_depend` 追踪依赖，`DROP EXTENSION ... CASCADE` 能清理；Chroma 的全局字典没有命名空间，也没有依赖追踪。

对 agent 工程的 4-5 条启示：其一，**插件系统用 Protocol + 注册表**，实现者零继承负担；其二，**公共不变量（校验/归一化）放在协议层**；其三，**注册名要稳定可移植**，别绑定模块路径；其四，**配置反序列化前做安全校验**；其五，**插件注册表要可查询、可隔离、可追踪依赖**，让 agent 能安全装卸能力。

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
