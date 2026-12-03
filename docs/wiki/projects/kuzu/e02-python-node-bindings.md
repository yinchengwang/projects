---
project: kuzu
feature: python-node-bindings
title: Python 与 Node.js 原生绑定
page_type: feature
schema_version: 1
refs:
  - path: tools/python_api/src_cpp/kuzu_binding.cpp
    symbols: [PYBIND11_MODULE, PyDatabase, bind]
  - path: tools/nodejs_api/src_cpp/main.cpp
    symbols: [NODE_API_MODULE, InitAll, NodeConnection]
  - path: src/include/main/connection.h
    symbols: [Connection, query, setMaxNumThreadForExec]
---
## 一句话职责

把 C++ 的 Database/Connection/QueryResult 暴露给 Python 与 Node.js，并同时保留同步与异步两条调用路径。

## 机制是什么

Kùzu 的语言绑定不在 `src/` 里，而在 `tools/python_api` 与 `tools/nodejs_api`。Python 侧有 12 个纯 Python 文件（`src_py/`）加 42 个 C++ 文件（`src_cpp/`）；Node.js 侧有 8 个 JS 文件加 13 个 C++ 文件。两侧都直接包装 C++ 核心的 `main::Connection`、`main::Database`、`main::QueryResult`，不重实现查询引擎。

`src/include/main/connection.h` 的类注释写着「Connection is used to interact with a Database instance. Each Connection is thread-safe. Multiple connections can connect to the same Database instance in a multi-threaded environment」。公开 API 包括 `query`、`queryAsArrow`、`prepare`、`execute`、`setMaxNumThreadForExec`——**线程数上限是 connection 级而非 database 级**，这是绑定层必须保留的语义。

Python 入口 `kuzu_binding.cpp` 只有 18 行：`bind(m)` 依次调用 `PyDatabase::initialize`、`PyConnection::initialize`、`PyPreparedStatement::initialize`、`PyQueryResult::initialize`，再用 `py::capsule` 注册一个 `_clean_import_cache` 回调；`PYBIND11_MODULE(_kuzu, m)` 调 `bind(m)`。`PyConnection::initialize` 里 `def(py::init<PyDatabase*, uint64_t>(), py::arg("database"), py::arg("num_threads") = 0)` 把线程数默认值 0 暴露给 Python 用户；还有 `setQueryTimeout`、`interrupt`、`createScalarFunction` 等扩展方法。

Node.js 入口 `main.cpp` 用 `NODE_API_MODULE(addon, InitAll)`；`InitAll` 依次 `NodeConnection::Init`、`NodeDatabase::Init`、`NodePreparedStatement::Init`、`NodeQueryResult::Init`。`NodeDatabase` 构造函数读取 9 个配置参数（bufferPoolSize、enableCompression、readOnly、maxDBSize、autoCheckpoint、checkpointThreshold、throwOnWalReplayFailure、enableChecksums 等）——**比 Python 侧暴露了更多底层旋钮**。

## 怎么实现的

N-API 的 `NodeConnection::Init` 用 `DefineClass` 注册 `initAsync`/`initSync`、`executeAsync`/`executeSync`、`queryAsync`/`querySync`、`setMaxNumThreadForExec`、`setQueryTimeout`、`close`。异步路径靠 `Napi::AsyncWorker` 子类（`ConnectionInitAsyncWorker`、`ConnectionExecuteAsyncWorker`、`ConnectionQueryAsyncWorker`），在后台线程跑 C++ 调用，完成时经 `Callback().Call` 回到 JS；进度回调用 `Napi::ThreadSafeFunction::New` 转成线程安全函数。同步路径则直接调用 `connection->query(...)`，并把 `result->getErrorMessage()` 转成 `Napi::Error`。

`NodeDatabase::InitCppDatabase` 把 JS 传来的参数转成 `Database` 构造参数；`DatabaseInitAsyncWorker` 让开库也能异步。查询结果的转换在 `node_query_result.cpp`：`GetNextSync` 用 `Util::ConvertToNapiObject(*cppTuple->getValue(i), env)` 把 C++ `Value` 逐个转成 JS 对象；`GetQuerySummarySync` 导出 `compilingTime`、`executionTime` 等统计。

Python 侧 `py_database.cpp` 的 `PyDatabase::initialize` 注册 `Database` 类，含 `scan_node_table_as_int64/int32/int16/double/float/bool` 等模板特化方法——这是给数据科学工作流的直接表扫描通道，绕过了 Cypher。`py_query_result.cpp` 的 `getNextArrowChunk` 暴露 Arrow 零拷贝结果。

## 关键取舍

**源码事实：** `PYBIND11_MODULE(_kuzu, m)` 绑定的四个 initialize；`NodeDatabase` 构造读取 9 个参数；`Connection` 注释明确「Each Connection is thread-safe」；Python 侧提供 `scan_node_table_as_*` 模板方法。

**架构推论：** 两侧都选择「薄包装」而非重新实现，让语义与 C++ 核心一致；代价是绑定层必须紧跟 C++ API 变化。

**架构推论：** Node.js 暴露更多底层旋钮而 Python 侧重数据科学接口（Arrow、numpy、pandas、直接表扫描），说明绑定层按目标生态裁剪 API 面。

**架构推论：** 异步用 `Napi::AsyncWorker` + `ThreadSafeFunction`，把阻塞式查询移出 JS 主线程；进度回调让长时间图算法可观测。

**而有一处主核明显更强：`engine/db/` 的嵌入式 SDK（`engine/src/sdk/`）只依赖 SQLite，绑定层与内核分层清晰；Kùzu 的绑定直接依赖 C++ 内部头文件，任一内部签名变化都可能穿透到两种语言。** Kùzu 的增益是双生态覆盖与异步进度回调，主核的增益是绑定层与内核的解耦。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tools/python_api/src_cpp/kuzu_binding.cpp` | `PYBIND11_MODULE` | Python 模块入口 |
| `tools/nodejs_api/src_cpp/main.cpp` | `NODE_API_MODULE` | Node.js 插件入口 |
| `src/include/main/connection.h` | `Connection` | 线程安全查询入口 |
| `tools/nodejs_api/src_cpp/node_connection.cpp` | `NodeConnection` | 同步/异步双路径 |

## 参考

- [Kùzu Python API 文档](https://docs.kuzudb.com/client/python/)
- [Kùzu Node.js API 文档](https://docs.kuzudb.com/client/node/)
- [Node.js N-API 文档](https://nodejs.org/api/n-api.html)

## 与主核 / AI 的关系

对照 `engine/db/`：主核的嵌入式 SDK（`engine/src/sdk/`）与内核分层清晰，仅依赖 SQLite；Kùzu 的 Python/Node 绑定直接包装 C++ 内部类，保持语义一致但耦合更紧。主核有一处明显更强：**绑定层解耦**——内部签名变化不穿透到语言层；Kùzu 的两侧绑定都依赖内部头文件，维护成本更高。

对 agent 工程的启示有五条。其一，**绑定层要薄**：不在语言层重实现引擎语义。其二，**按生态裁剪 API**：Node.js 暴露底层旋钮，Python 侧重 Arrow/DataFrame。其三，**阻塞调用走异步 worker**：别占住 JS 主线程。其四，**进度要可回调**：长任务让调用方有感知。其五，**绑定与内核要解耦**：主核的 SDK 分层提醒我们，agent 的工具层不应直接依赖内核内部结构。
