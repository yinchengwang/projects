---
project: arangodb
feature: graph-queues
title: 图遍历队列族与权重堆
page_type: feature
schema_version: 1
refs:
  - path: arangod/Graph/Queues/WeightedQueue.h
    symbols: [WeightedQueue, RequiresWeight]
  - path: arangod/Graph/Queues/FifoQueue.h
    symbols: [FifoQueue]
  - path: arangod/Graph/Queues/LifoQueue.h
    symbols: [LifoQueue]
---
## 一句话职责

为图遍历提供 FIFO、LIFO、加权堆及其游标变体，统一管理待扩展步骤的取出顺序与内存占用记账。

## 机制是什么

**队列不是简单的 `std::queue`，而是遍历策略的物理实现。** `arangod/Graph/Queues/` 下有六个模板类：`FifoQueue`、`LifoQueue`、`WeightedQueue` 以及对应的 `CursorFifoQueue`、`CursorLifoQueue`、`CursorWeightedQueue`。前者直接持有 `Step` 对象，后者通过 `NeighbourCursor<Step>` 概念从外部游标批量拉取。`WeightedQueue` 里 `static constexpr bool RequiresWeight = true`，另两个队列为 false。**「队列类型 = 遍历顺序策略」让 BFS/DFS/加权最短路在编译期选择不同数据结构**。

**所有队列都接入 `ResourceMonitor`。** `WeightedQueue` 构造函数只接一个 `arangodb::ResourceMonitor&`；`append(Step step)` 里先构造 `ResourceUsageScope guard(_resourceMonitor, sizeof(Step))`，`emplace_back` 成功后再 `guard.steal()`，把记账责任转移到队列；`pop()` 成功后 `_resourceMonitor.decreaseMemoryUsage(sizeof(Step))`，`clear()` 按 `_queue.size() * sizeof(Step)` 减回。**「入队预记账、出队归还、异常自动回滚」是资源安全的关键模式**——`ResourceUsageScope` 的 RAII 保证 emplace 抛异常时不留下虚增的用量。

**加权队列用反转比较的二叉堆。** `WeightedQueue::append` 调 `std::push_heap(_queue.begin(), _queue.end(), _cmpHeap)`，`pop()` 调 `std::pop_heap` 再取 `back()`。源码注释明确：堆结构保证首元素是「最大」的，但因为比较器被反转，实际取到的是权重最小者。`hasProcessableElement()` 看 `front().isProcessable()`，`getLooseEnds()` 收集所有不可处理步供 Provider 预取，`peek()` 返回最小权重步。**「所有权重的排序责任在 Step 的 `<` 与反转比较器」让队列本身保持通用**。

**FIFO/LIFO 是向量 + 索引的轻量实现。** `FifoQueue` 的 `pop()` 从头部取，`LifoQueue` 从尾部取；两者同样有 `clear()`/`append()`/`hasProcessableElement()`/`getLooseEnds()`/`peek()` 接口。注释里写着 `Currently only implemented and used in WeightedQueue`，指 `getLooseEnds` 之类的辅助方法在加权场景才用到。**「接口统一、实现可简可繁」让枚举器能用同一套模板代码操作不同队列**。

**游标变体把批量拉取做成队列内部行为。** `CursorFifoQueue`（`arangod/Graph/Queues/CursorFifoQueue.h`）的 `pop()` 在首元素取完后从游标读下一批，`CursorWeightedQueue` 同理。注释里提到 `<WeightedQueue> Pop: next batch` 之类的日志。**「队列自己知道何时该向数据源要下一批」让遍历器不必写两层循环**。

## 怎么实现的

**`ResourceUsageScope` 的两阶段所有权。** `append` 里 guard 一构造就增加监控计数；`emplace_back` 可能抛（分配失败），此时 guard 析构会回滚；成功后 `guard.steal()` 取消析构时的回滚，内存责任正式归队列。这是 C++ RAII 在资源记账上的典型用法。**「异常安全」在这里不是口号，而是靠 guard 的析构路径实现**。

**`WeightedQueue::clear()` 的长尾处理。** `getLooseEnds()` 在 `!hasProcessableElement()` 时返回所有 `isProcessable()==false` 的步指针——这些是还没取回顶点文档的「悬空端」，Provider 会 `fetch` 它们。加权注释说明堆顶虽然「最大」，但由于比较器反转，实际是最小权重。**「不可处理端」与「可处理端」的区分让网络预取只在必要时发生**。

**`setStartContent(std::vector<Step> startSteps)`** 先把起始步逐个 `append` 进堆，注释坦承「This is not optimal… proven to be correct, but may not be the fastest possible way」，因为可以假设 startSteps 已排序却没利用。**「正确性优先、性能待优化」的注释在源码里诚实保留**。

**比较器的可注入性。** `WeightedQueue` 成员 `_cmpHeap` 由模板或构造注入，不同 Step 类型（单机/集群、带权/不带权）提供自己的比较逻辑。集群场景下 `ClusterProviderStep` 可能带 shard 信息，比较逻辑要对跨 shard 的步有确定性。**「确定性顺序」是分布式遍历可重现的前提**。

**销毁路径。** 三个队列的析构都调 `clear()`；`clear()` 对非空队列按 `size * sizeof(Step)` 减记账后 `clear()` 向量。异常路径下 `ResourceUsageScope` 回滚。**「构造即分配、析构即归还」让队列的内存账始终平衡**。

## 关键取舍

**源码事实：** `WeightedQueue.h` 中 `RequiresWeight = true`、`append()` 用 `ResourceUsageScope guard` + `guard.steal()`、`pop()` 用 `std::pop_heap` + `decreaseMemoryUsage(sizeof(Step))`、`getLooseEnds()` 收集不可处理步；`FifoQueue.h` 与 `LifoQueue.h` 提供同构接口；游标变体在 `CursorFifoQueue.h`/`CursorWeightedQueue.h` 中批量拉取。

**架构推论：** 「队列即策略」让遍历顺序成为模板参数，避免运行期虚调用。

**架构推论：** 「RAII 资源记账」把内存上限变成可观测、异常安全的约束。

**架构推论：** 「游标变体把批量拉取内聚」减少遍历器的状态机复杂度。

**架构推论：** 「反转比较器」让同一份堆代码既能表达最大堆 API 又能取最小权重。

**而有一处主核明显更强：「统一 buffer pool 的可审计页钉住」。** 主核 `engine/db/` 的 `storage/pager_frame.c` / `storage/page.c` 用统一的 buffer pool 管理所有页的 pin/unpin，`common/latch.c` 强制 latch 成对，`common/lockstat.c` 记录等待统计。ArangoDB 的图队列用 `ResourceMonitor` 记账内存字节，粒度是 `sizeof(Step)`；主核的 pin/unpin 粒度是页且有锁等待可观测。**「字节记账」适合内存受控的 agent 队列，但「谁持有什么、等了多久」的可查询性才是 agent 调试的刚需**。

对 agent 工程的直接价值有五条：**其一，「队列类型即策略」**——agent 的待办队列应把 FIFO/LIFO/优先级做成可替换组件；**其二，「RAII 资源记账」**——任务入队即计量内存，异常自动回滚；**其三，「可处理/悬空端分离」**——把需要远程取数的任务与可立即执行的任务分开；**其四，「批量拉取内聚」**——队列自己管理补给，调用方只管 pop；**其五，「确定性顺序」**——分布式任务调度必须有可重现的排序规则。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/Graph/Queues/WeightedQueue.h` | `WeightedQueue / RequiresWeight` | 加权最小堆策略 |
| `arangod/Graph/Queues/FifoQueue.h` | `FifoQueue` | 先进先出队列 |
| `arangod/Graph/Queues/LifoQueue.h` | `LifoQueue` | 后进先出队列 |
| `arangod/Graph/Queues/CursorWeightedQueue.h` | `CursorWeightedQueue` | 游标批量加权队列 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [ArangoDB 图遍历源码](https://github.com/arangodb/arangodb/tree/devel/arangod/Graph/Queues)
- [图遍历最短路径文档](https://docs.arangodb.com/stable/aql/graphs/shortest-path/)

## 与主核 / AI 的关系

图队列的资源记账与主核 `engine/db/` 的 buffer pool 对照。

**其一，内存粒度。** `ResourceMonitor` 按 `sizeof(Step)` 记账，主核 `storage/pager_frame.c` 按页 pin/unpin。

**其二，异常安全。** `ResourceUsageScope` 的 RAII 对应主核 latch_lock/latch_unlock 强制成对。

**其三，顺序策略。** 队列类型即策略对应主核 `index/btree.c` 中搜索/插入/删除拆分。

**其四，可观测性。** 主核 `common/lockstat.c` 记录等待统计，图队列只有内存用量。

**其五，确定性。** 比较器决定集群遍历可重现性，对应主核 btree 比较逻辑。

**对 agent 的启示：** 待办队列应把调度策略做成可替换组件，任务入队即计量内存，并把远程取数任务与可执行任务分开。
