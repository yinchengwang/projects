---
project: usearch
feature: python-binding
title: Python 绑定与异步执行器
page_type: feature
schema_version: 1
refs:
  - path: python/usearch/lib.pyi
    symbols: [DenseIndex, DenseBatch, DenseCursor, DenseSearchStream, Deferred, On]
  - path: python/usearch/__init__.py
    symbols: [_settled, Status, DEFERRED]
---
## 一句话职责

用类型桩描述完整的 Python API 面，并用 `_settled` 把 C++ 的 DEFERRED 调用包装成不阻塞事件循环的 asyncio 协程。

## 机制是什么

`python/usearch/lib.pyi` 有 4231 行，是一份完整的类型契约（文件头说「Stub files are never executed, so PEP 695 type statements and PEP 688's Buffer are read by any checker regardless of the interpreter running the tests. The package floor is 3.12.」）。`__all__` 列出 90+ 个公开名，覆盖 `DenseIndex` / `SequenceIndex` / `ShapesIndex` / `GeospatialIndex` 四类索引、Executor/Arena/Deferred/On 等执行设施，以及 `Batch`、`Cursor`、`SearchStream` 等消费端。

`DenseIndex` 同时提供三种接收器：默认「verbs run on the calling thread」，`on(executor)` 返回「verbs block on executor」的 `On[DenseIndex]`，`deferred(executor)` 返回「verbs submit to executor, each answering a Deferred」的 `DeferredOn[DenseIndex]`。这是 C++ `dense_index::on` / `::deferred` 在 Python 侧的镜像。

`_settled(call)` 是 Python 层独有的糖（25 行的 `__init__.py` 唯一实质代码）：它「Answers what call.wait() answers, without parking a thread on the call」，通过轮询 `call.status`，在 `DEFERRED` 时用 `loop.call_soon(turn.set_result, None)` 让出事件循环一拍再查，最后 `wait()` 不再阻塞。

## 怎么实现的

```python
async def _settled(call):
    import asyncio
    loop = asyncio.get_running_loop()
    while call.status == Status.DEFERRED:
        turn = loop.create_future()
        loop.call_soon(turn.set_result, None)
        await turn
    return call.wait()
```

三步：读 `call.status`；若仍 `DEFERRED`，创建一个 future 并 `loop.call_soon` 在下一轮 resolve，`await` 它；状态不再是 DEFERRED 时调 `call.wait()`——此时 `wait()` 承诺不阻塞。

批量消费端也是显式的：`DenseCursor.next(wanted, arena=None, links=False)` 返回「at most wanted entries」的 `DenseBatch`，`links=True` 时会返回 `(offsets, keys)` 的邻接元组；`DenseSearchStream.next(wanted, arena=None)` 返回一个 query 的 `Matches`，两者都支持 `with` 上下文管理并需 `close()`。

`DenseMetric` 枚举把五种度量写死：`INNER=1`（unnormalized）、`ANGULAR=2`（[0,2]，忽略量级）、`EUCLIDEAN=3`、`HAMMING=4`、`JACCARD=5`（忽略双零）。`capabilities_compiled()` / `capabilities_available()` / `dense_dtypes_compiled()` 提供运行时能力探测——后者返回位掩码，第 n 位对应 `Scalar(n)`。

## 关键取舍

**源码事实：** `python/usearch/lib.pyi`（4231 行）第 2840–2986 行 `DenseIndex` 提供 `init_ram` / `init_vram` / `load_ram` / `view_nvme` 等工厂与 `on` / `deferred` 双接收器；第 2782–2837 行 `DenseBatch` / `DenseCursor` / `DenseSearchStream` 带 `next` / `close` / 上下文管理；`python/usearch/__init__.py`（25 行）第 12–25 行 `_settled` 用 `Status.DEFERRED` 轮询 + `loop.call_soon` 让出事件循环。

**架构推论：** 「完整类型桩 + 薄运行时」把契约检查放在类型检查器，运行时只留 `_settled` 这类必要糖，代价是桩文件巨大且要与 C 扩展手工同步。

**架构推论：** 「轮询让出事件循环」避免为每次 defer 创建线程，代价是忙轮询直到完成；适合短延迟的本地执行器。

**架构推论：** 「Cursor/Stream 显式 close」把资源生命周期交给调用方，配合上下文管理降低泄漏概率。

**架构推论：** 「能力探测函数」让 Python 侧能按机器裁剪队形，但返回位掩码需要调用方自己解码。

**而有一处主核明显更强：PostgreSQL 的 `pg_settings` / `pg_stat_activity` 把配置与运行状态做成可查询关系，`status` 字段可直接过滤；这里 `Deferred.status` 是对象属性，无法用 SQL 或统一查询接口聚合监控。**

对 agent 工程的启示：其一，**类型契约与运行时分离**；其二，**异步等待让出事件循环而非占线程**；其三，**流式消费显式生命周期**；其四，**暴露能力探测**；其五，**运行状态做成可查询面**（对应 `pg_stat_activity`）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/usearch/lib.pyi` | `DenseIndex` | 密集索引的完整类型契约 |
| `python/usearch/lib.pyi` | `DenseBatch` / `DenseCursor` / `DenseSearchStream` | 批量与流式消费端 |
| `python/usearch/lib.pyi` | `Deferred` / `On` | 延迟与阻塞接收器 |
| `python/usearch/__init__.py` | `_settled` / `Status.DEFERRED` | asyncio 友好轮询 |

## 参考

- [USearch Python 绑定](https://github.com/unum-cloud/usearch/tree/main/python/usearch)
- [Python PEP 688（Buffer 协议类型）](https://peps.python.org/pep-0688/)
- [PostgreSQL pg_stat_activity 文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

Python 绑定，与主核（PostgreSQL 风格多模态数据库内核）在「**用户如何观察和控制长操作的执行状态**」这个问题上对照。

**「Deferred 状态轮询」对应主核 `pg_stat_activity.state` 与 `wait_event_type`**——都能看到操作在跑/等待，但 PG 用可查询关系暴露，这里是对象属性。

**「on/deferred 双接收器」对应主核的同步/异步执行接口（如 libpq 的同步与 async API）**——同一操作两种完成方式。

**「Cursor/Stream 显式 close」对应主核的游标生命周期与 `pg_locks` 持有锁**——未关闭会占资源。

**「能力探测函数」对应主核 `pg_settings` 的运行时配置查询**——让调用方按能力调整。

对 agent 工程的五条启示：其一，**类型契约与运行时实现分离**；其二，**异步等待让出线程**；其三，**流式资源显式关闭**；其四，**能力可探测**；其五，**状态可查询可聚合**。
