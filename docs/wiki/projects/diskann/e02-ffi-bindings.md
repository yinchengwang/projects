---
project: diskann
feature: ffi-bindings
title: Garnet FFI 与 Python/C 绑定边界
page_type: feature
schema_version: 2
refs:
  - path: diskann-garnet/src/lib.rs
    symbols: [create_index, search_vector, insert, drop_index, IndexState, ADAPTIVE_L_SAMPLES]
  - path: diskann-garnet/src/garnet.rs
    symbols: [ReadCallback, WriteCallback, DeleteCallback, FilterCallback]
  - path: diskann-garnet/docs/ffi-design.rs
    symbols: [create_index, search_vector, import_term]
---

<figure class="wiki-viz" data-viz="diskann-e02-ffi-bindings" data-kind="flow-chart" data-title="e02-ffi-bindings"></figure>

## 一句话职责

把 DiskANN 索引以 `#[unsafe(no_mangle)] extern "C"` 符号导出给 Garnet（Redis 协议向量集合），并明确 Python 绑定边界不在本仓库的生产代码里。

## 机制是什么

`diskann-garnet/src/lib.rs` 的模块文档一句话定位：「DiskANN integration and FFI bindings for Garnet vector sets」。真正的 C# 侧契约在 `docs/ffi-design.rs`：文件头声明「This file is not compiled. It mirrors the `#[unsafe(no_mangle)] extern "C"` symbols in `src/lib.rs` and the callback types in `src/garnet.rs`, and must be updated alongside them」——**这是「手写 FFI 契约文档 + 编译期声明」双轨**，任何一侧改动都要同步另一侧。

导出符号包括 `create_index` / `drop_index` / `insert` / `build_quant_table` / `backfill_quant_vectors` / `set_attribute` / `search_vector` / `search_element` / `overflow_results` / `remove` / `card` / `check_internal_id_valid` / `check_external_id_valid` / `random_members` / `search_neighbors` / `set_quant_state` / `can_import` / `import_term` / `verify_import` / `finish_import`。**这是完整的「索引生命周期 + 查询 + 导入导出 + 属性过滤」表面**，不是简单包装一两个 search 函数。

`#[repr(C)]` 枚举定义跨语言 ABI：`VectorValueType`（`Invalid` / `FP32` / `XB8`）、`VectorQuantType`（Redis 原生的 `NoQuant` / `Bin` / `Q8`，加上 DiskANN 扩展 `XNoQuantU8` / `XNoQuantI8` / `XBinI8` / `XBinU8` / `XSpherical2` 系列）。`InsertResult` 用 u8 编码 `Fail` / `Success` / `SuccessStartTraining`（插入跨过量化器可训练阈值，Garnet 应调用 `build_quant_table`）/ `SuccessUpdate`。**量化训练由 C# 侧根据返回码触发，是跨语言的显式状态机**。

## 怎么实现的

回调类型定义在 `garnet.rs`：`ReadCallback` / `WriteCallback` / `DeleteCallback` / `ReadModifyWriteCallback` / `RmwDataCallback` / `FilterCallback` / `LogCallback`。`docs/ffi-design.rs` 的注释详述 `ReadCallback`：keys 含 `key_count` 个 4 字节长度前缀的 key，`value_length_hint` 是单值预期字节数（可能高估）；存在的 key 触发 `read_data(key 索引, opaque state, value bytes)`，缺失 key 被跳过——「a key's existence is determined by whether `read_data` fires for it」。值必须至少 8 字节对齐（对应 `alloc::AlignToEight`）。**批量回调 + 事件式返回避免为每个 key 做一次 FFI 往返**。

`src/lib.rs` 用 `IndexState` 枚举管理就绪状态：`NoStartPoints` → `SettingStartPoints` → `Ready`，从 usize 转换时 `assert!(value < 3)`。注释写「No starting points are present in the graph」/「Some thread is currently in the process of setting start points」——**起点设置是一次性的并发状态机**，避免多线程同时初始化。`ADAPTIVE_L_SAMPLES = 1000` 与 `search::AdaptiveL` 配合，让 Garnet 侧查询能按样本自适应调整 L。

`vectorset/`（工作区 `exclude` 的独立 crate）是 Rust 写的 Garnet/Redis 压测客户端，用 `redis` crate 的 `Pipeline` 与 `MultiplexedConnection`，README 明确「Garnet speaks Redis's RESP protocol」。`README.md` 的 Python 提及只出现在 legacy C++ 的 PyPI 徽章 `diskannpy`（cpp_main 分支，不维护）——**本 Rust 仓没有 pyo3/#[pymodule] 生产绑定，只有 C ABI 与 RESP 客户端**。

## 关键取舍

**源码事实：** `diskann-garnet/docs/ffi-design.rs`（468 行）声明自身「not compiled」，但必须随 `src/lib.rs` 的 `#[unsafe(no_mangle)] extern "C"` 符号同步；`VectorQuantType` 含 Redis 原生 `NoQuant`/`Bin`/`Q8` 与 `XSpherical*` 扩展，`InsertResult::SuccessStartTraining = 2` 指示 C# 调用 `build_quant_table`。`src/lib.rs`（2117 行）的 `IndexState` 三态 `NoStartPoints` / `SettingStartPoints` / `Ready`，`ADAPTIVE_L_SAMPLES = 1000`。`README.md` 的 `diskannpy` 徽章标注 legacy C++ 代码在 cpp_main 分支且「not actively developed or maintained」。

**架构推论：** 「显式 ABI 契约文档」比自动生成更可控，但靠人工同步——这是 Rust↔C# 跨语言项目的典型债务点。

**架构推论：** 「批量回调 + 事件式返回」把 N 次跨语言调用压成 1 次，是 KV-store 集成的性能前提。

**架构推论：** 「InsertResult 状态机」把量化训练时机从库内部决策变成调用方协作——好处是 C# 侧可控制训练暂停点。

**架构推论：** 「起点三态」用极小状态机防并发重复初始化，比加锁持有整个初始化过程更轻。

**而有一处主核明显更强：** PG 有 `pg_extension` / `pg_proc` 可查询已安装的扩展与函数签名，`information_schema` 暴露接口目录；DiskANN 的 FFI 表面靠一份不编译的 `.rs` 文档维护，既无运行时自描述，也无法自动校验 C# 与 Rust 两侧枚举是否一致。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann-garnet/src/lib.rs` | `create_index` | 详见正文分析 |
| `diskann-garnet/src/lib.rs` | `search_vector` | 详见正文分析 |
| `diskann-garnet/src/lib.rs` | `insert` | 详见正文分析 |
| `diskann-garnet/src/lib.rs` | `drop_index` | 详见正文分析 |
| `diskann-garnet/src/lib.rs` | `IndexState` | 详见正文分析 |
| `diskann-garnet/src/lib.rs` | `ADAPTIVE_L_SAMPLES` | 详见正文分析 |
| `diskann-garnet/src/garnet.rs` | `ReadCallback` | 详见正文分析 |
| `diskann-garnet/src/garnet.rs` | `WriteCallback` | 详见正文分析 |
| `diskann-garnet/src/garnet.rs` | `DeleteCallback` | 详见正文分析 |
| `diskann-garnet/src/garnet.rs` | `FilterCallback` | 详见正文分析 |
| `diskann-garnet/docs/ffi-design.rs` | `create_index` | 详见正文分析 |
| `diskann-garnet/docs/ffi-design.rs` | `search_vector` | 详见正文分析 |
| `diskann-garnet/docs/ffi-design.rs` | `import_term` | 详见正文分析 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)

## 与主核 / AI 的关系

Garnet FFI 与主核（多模态数据库内核 `engine/db/`）的扩展接口在「外部系统如何调用数据库能力」上同构，差距在接口目录与契约自动校验。

**其一，FFT 导出表 vs pg_extension。** `create_index` / `search_vector` 等 `extern "C"` 符号对应 PG 的扩展函数（`CREATE EXTENSION` 后在 `pg_proc` 注册）——**「核心能力通过稳定 ABI 暴露」**。PG 的 `pg_extension` / `pg_proc` 可查询已安装接口，DiskANN 靠一份不编译的 `.rs` 文档维护契约。

**其二，回调契约 vs SPI。** `ReadCallback` / `WriteCallback` / `FilterCallback` 让 Garnet 把 KV 操作回调进 Rust，对应 PG 的 SPI（存储过程调用 SQL）——**「宿主把能力以回调形式注入扩展」**。

**其三，InsertResult 状态机 vs 命令标签。** `SuccessStartTraining = 2` 指示 C# 调用 `build_quant_table`，对应 PG 命令返回 `INSERT 0 1` / `CREATE INDEX` 标签——**「返回值驱动调用方的下一步」**。

**其四，IndexState vs pg_index 状态。** `NoStartPoints` → `SettingStartPoints` → `Ready` 对应 PG 的 `pg_index.indisready` / `indisvalid`——**「索引就绪状态是显式状态机」**。但 PG 可查，DiskANN 只在进程内。

**其五，resp 客户端 vs psql。** `vectorset/` 用 Redis RESP 协议压测，对应 PG 的 `psql` / libpq 客户端——**「协议兼容带来生态复用」**。

**而有一处主核明显更强：**「接口有系统目录自描述」。PG 的 `pg_extension`、`pg_proc`、`information_schema` 让客户端能查询有哪些函数、签名是什么、来自哪个扩展；DiskANN 的 FFI 表面靠手写文档同步，C# 与 Rust 两侧枚举是否一致无法自动验证——这是跨语言项目的长期债务。

对 agent 的启示有五条。其一，**「稳定 ABI 暴露核心能力」**：agent 工具接口要版本化。其二，**「回调注入宿主能力」**：扩展不自己持有资源。其三，**「返回码驱动状态机」**：显式告诉调用方下一步。其四，**「就绪状态显式化」**：agent 的索引/工具要有状态机。其五，**「接口要有自描述目录」**：不能靠手写文档同步——这是主核值得坚持的方向。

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

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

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
