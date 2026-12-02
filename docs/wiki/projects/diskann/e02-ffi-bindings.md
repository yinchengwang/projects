---
project: diskann
feature: ffi-bindings
title: Garnet FFI 与 Python/C 绑定边界
page_type: feature
schema_version: 1
refs:
  - path: diskann-garnet/src/lib.rs
    symbols: [create_index, search_vector, insert, drop_index, IndexState, ADAPTIVE_L_SAMPLES]
  - path: diskann-garnet/src/garnet.rs
    symbols: [ReadCallback, WriteCallback, DeleteCallback, FilterCallback]
  - path: diskann-garnet/docs/ffi-design.rs
    symbols: [create_index, search_vector, import_term]
---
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
