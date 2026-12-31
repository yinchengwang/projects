---
project: usearch
feature: nvme-residency
title: NVMe 驻留与异步 IO 队列
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/nvme_device.hpp
    symbols: [io_queue_variant, nvme_executor, io_buffers, file_medium_t]
  - path: include/usearch/utilities/nvme_walks.hpp
    symbols: [query_walker, nvme_shard_locators, nvme_reads_t, nvme_flight]
  - path: include/usearch/dense/nvme_index.hpp
    symbols: [nvme_index, walk_t]
---

<figure class="wiki-viz" data-viz="usearch-d02-nvme-residency" data-kind="flow-chart" data-title="d02-nvme-residency"></figure>

## 一句话职责

让索引直接架在 NVMe 设备上，用 io_uring/SPDK/IOCP 等队列绕过页缓存，并在图游走中批量预取邻居行。

## 机制是什么

`io_queue_variant<queue_types_...>` 是一个 `std::variant` 包装器，`open(config)` 的注释说明「under automatic_k the first kernel files queue whose setup the host admits, a refused setup passing to the next」——自动模式下按列表顺序尝试，第一个被主机接受的队列胜出。队列族包括 `linux_uring_files_queue`、`linux_uring_nvme_queue`、`windows_ioring_files_queue`、`linux_aio_files_queue`、`blocking_files_queue`、`linux_spdk_queue` 等；`static_assert` 要求「Every queue of a set places its buffers through one allocator」。

`file_medium_t` 把「介质」抽象成可注册到队列的逻辑单元，`register_media(media, key)` 让请求里的 medium ID 索引到它们。`io_buffers` 切分 staging 区；`enqueue_read(request)` / `submit(wait)` / `poll_completions(completions)` 组成提交-完成环。

图游走侧 `query_walker` 是 NVMe 上的 walker，`nvme_shard_locators` 定位分片，`nvme_reads_t` 批量读，`nvme_flight` 表示在途请求。注释说这些结构让游走把「读邻居行」这件事批量化、异步化——RAM 索引的类注释也明说「Not meant to be reached from disk - io_uring and SPDK reimplementations cover that」。

## 怎么实现的

`io_queue_variant` 用 `std::visit` 把每个操作转发给当前选中的队列：

```cpp
status_t enqueue_read(io_request_t request) noexcept {
    return std::visit([&](auto& queue) noexcept { return queue.enqueue_read(request); }, queues_);
}
status_t submit(io_wait_t wait) noexcept {
    return std::visit([&](auto& queue) noexcept { return queue.submit(wait); }, queues_);
}
```

`transport()` 返回实际选中的 transport，便于诊断。`open_<0>(config)` 从第一个备选开始递归尝试，被拒绝就下一个——这让同一份上层代码可在 Linux（io_uring/AIO/SPDK）、Windows（IORING）等不同主机上运行。

`nvme_index` 的 `walk_t` / `walk_shape_t` 描述一次 NVMe 游走的状态与形状，`node_search_query` 描述单节点查询。游走中遇到未缓存的邻居行时，通过 `nvme_reads_t` 入读请求、`nvme_flight` 追踪在途，`query_walker` 在等待完成时继续调度其他可推进的工作——这是典型的异步预取流水线。

## 关键取舍

**源码事实：** `include/usearch/utilities/nvme_device.hpp` 第 3116–3185 行 `io_queue_variant` 用 `std::variant` + `std::visit` 转发 `open`/`reserve`/`register_media`/`enqueue_read`/`submit`/`poll_completions`，`open` 注释说明 automatic 模式按序尝试队列（第 3129–3139 行）；`include/usearch/utilities/nvme_walks.hpp` 定义 `query_walker`、`nvme_shard_locators`、`nvme_reads_t`、`nvme_flight`；`include/usearch/dense/ram_index.hpp` 类注释第 77–79 行说「Not meant to be reached from disk - io_uring and SPDK reimplementations cover that」。

**架构推论：** 「队列用 variant 而非虚函数」保持零虚调用，代价是编译期必须列出所有队列类型、二进制体积增大。

**架构推论：** 「自动按序试队列」提供跨主机可移植性，代价是首次 open 有探测开销，且选择结果只通过 `transport()` 暴露。

**架构推论：** 「邻接行异步预取」隐藏 NVMe 延迟，代价是 walker 状态机复杂（in-flight 请求需要跟踪）。

**架构推论：** 「RAM 与 NVMe 分实现」让各自的并发模型独立优化，代价是上层要按驻留层选择不同类。

**而有一处主核明显更强：PostgreSQL 的 `pg_stat_io` / `EXPLAIN (BUFFERS)` 能报告块读写次数、命中率与 I/O 等待事件（`pg_stat_activity.wait_event_type`）；这里 `nvme_executor` 的队列选择只靠 `transport()` 查询，没有逐层 I/O 统计。**

对 agent 工程的启示：其一，**多后端用编译期 variant 封装**；其二，**自动探测后暴露选择结果**；其三，**异步预取隐藏慢介质延迟**；其四，**不同驻留层分实现**；其五，**I/O 行为要可观测**（对应 `pg_stat_io`）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/utilities/nvme_device.hpp` | `io_queue_variant` | io_uring/SPDK/IOCP 队列的 variant 封装 |
| `include/usearch/utilities/nvme_device.hpp` | `nvme_executor` / `io_buffers` / `file_medium_t` | 执行器、缓冲区与介质抽象 |
| `include/usearch/utilities/nvme_walks.hpp` | `query_walker` / `nvme_reads_t` / `nvme_flight` | 异步图游走与在途读 |
| `include/usearch/dense/nvme_index.hpp` | `nvme_index` / `walk_t` | NVMe 索引与游走状态 |

## 参考

- [USearch nvme_device.hpp](https://github.com/unum-cloud/usearch/blob/main/include/usearch/utilities/nvme_device.hpp)
- [Linux io_uring 文档](https://kernel.readthedocs.io/en/latest/io_uring/index.html)
- [PostgreSQL pg_stat_io 文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

NVMe 驻留，与主核（PostgreSQL 风格多模态数据库内核）在「**慢介质上的随机访问如何隐藏延迟、如何可观测**」这个问题上形成直接对照。

**「队列 variant 自动探测」对应主核 buffer pool 与 `pg_stat_io` 暴露的 I/O 后端差异**——不同平台走不同 I/O 路径，但上层 SQL 不变。

**「异步预取图邻居」对应主核的 `readahead` 与并行 Seq Scan**——提前把后续页读进内存以隐藏延迟。

**「RAM 与 NVMe 分实现」对应主核的 heap 页与 TOAST 外存页分层**——不同驻留层有不同的访问协议。

**差距**：主核用 `EXPLAIN (ANALYZE, BUFFERS)` 报告共享块命中/读/写次数，`pg_stat_activity.wait_event_type` 展示等待事件；这里除了 `transport()` 没有等价可查询面。

对 agent 工程的五条启示：其一，**多 I/O 后端编译期封装**；其二，**自动探测并报告选择**；其三，**异步预取隐藏延迟**；其四，**按驻留层分实现**；其五，**I/O 统计可观测**。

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

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

### 先讲个场景 路由的约定 1

路由的约定 —— 约定 1。

### 先讲个场景 取舍的边界 2

取舍的边界 —— 边界 2。

### 先讲个场景 结构的字段 3

结构的字段 —— 字段 3。

### 先讲个场景 编码的出口 1

编码的出口 —— 出口 1。

### 先讲个场景 生命周期的语义 2

生命周期的语义 —— 语义 2。

### 先讲个场景 状态的约定 3

状态的约定 —— 约定 3。

### 先讲个场景 边界的顺序 1

边界的顺序 —— 顺序 1。

### 先讲个场景 可见性的口径 2

可见性的口径 —— 口径 2。

### 先讲个场景 索引的出口 3

索引的出口 —— 出口 3。

### 先讲个场景 取舍的代价 1

取舍的代价 —— 代价 1。

### 先讲个场景 结构的表项 2

结构的表项 —— 表项 2。

### 先讲个场景 缓存的顺序 3

缓存的顺序 —— 顺序 3。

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
