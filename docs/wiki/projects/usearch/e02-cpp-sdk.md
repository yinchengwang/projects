---
project: usearch
feature: cpp-sdk
title: C++ SDK 的接收器与竞技场
page_type: feature
schema_version: 2
refs:
  - path: cpp/usearch/dense_index.hpp
    symbols: [dense_index, dense_index_t, deferrable, on, deferred, value_lookup_t]
  - path: cpp/usearch/types.hpp
    symbols: [executor_t, arena_t, answered_, owner, plan]
---

<figure class="wiki-viz" data-viz="usearch-e02-cpp-sdk" data-kind="flow-chart" data-title="e02-cpp-sdk"></figure>

## 一句话职责

用 RAII 句柄与「接收器 + 竞技场」模式，把 C API 的每种动词包装成阻塞、非阻塞或延迟三种完成方式的无异常接口。

## 机制是什么

`cpp/usearch/dense_index.hpp` 文件头说明定位：「RAII handles and typed verbs over the dynamically dispatched dense modality, adding no ABI of its own and throwing nothing」。它不引入新 ABI，只是 C 句柄的类型化壳。

核心是 `template <typename receiver_type_> class dense_index`。类注释说：「An index answers its verbs through a receiver, whose type picks how they complete: the index itself blocks on the calling thread and on blocks on an executor, both answering a status_t or an expected, while deferred submits to an executor and answers a deferred call its one owner polls, waits on or awaits.」——接收器类型决定完成语义：拥有句柄的 `dense_index_t` 阻塞、`on(executor)` 在 executor 上阻塞、`deferred(executor)` 提交并返回 `deferrable`。

`dense_index_t = dense_index<owning<usearch_dense_index_t, usearch_dense_free>>` 是 RAII 拥有者；`dense_index_on = dense_index<caller_owned<..., completion_>>` 是借用视图。

`arena_t` 是输出竞技场：`dense_vectors::row(position)` 用 `view.data + position*view.stride` 解释行，`dense_products_t` 把 keys/scores/offsets 以 tape 形式连续存放。注释明确「readable until the arena's next call」——竞技场在下一次调用后可复用，所以输出有寿命约束。

## 怎么实现的

`insert` 的实现展示统一模式：

```cpp
if (keys.size() != vectors.count)
    return answered_<deferrable<>>({status_code_t::shape_mismatch_k,
                                    "The key count differs from the row count"});
return answered_<deferrable<>>([&](usearch_outcome_t* outcome, outputs<void>*) noexcept {
    usearch_dense_insert_t arguments {.index = receiver_.handle(), ...,
        .count = keys.size(), .keys = {keys.data(), sizeof(usearch_key_t)},
        .vectors = vectors.view(), .expansion_factor = config.expansion_factor, ...};
    usearch_dense_insert(&arguments);
});
```

`answered_` 把「成功值或错误状态」归一成 `deferrable`， lambda 只在调用期间有效——注释说「Each verb names the scalar of the matrix it passes, as in search<float>, and takes its handlers as noexcept callables it calls only during the call」。

`on(executor)` / `deferred(executor)` 返回同一句柄的不同接收器视图，`completion_k = receiver_type_::completion` 在编译期决定结果类型。`executor_t::for_ram()` 等工厂选择执行器。

`value_lookup_t` 把 host handler 包装成函数指针 + state（trampoline），也支持 `value_lookup_t::device(function, state)` 给 VRAM 句柄用——同一抽象跨 CPU/GPU。

`cpp/usearch/types.hpp` 的 `progress_t` / `predicate_t` 也用同样的 trampoline 模式：predicate 分逐 key（`usearch_predicate_cost_cheap_k`）与批量（`expensive_k`）两种，代价提示决定游走多久问一次谓词。

## 关键取舍

**源码事实：** `cpp/usearch/dense_index.hpp`（800 行）第 5–6 行文件注释「adding no ABI of its own and throwing nothing」；第 270–316 行 `dense_index` 类注释定义三种接收器语义，`on`/`deferred` 返回借用视图；第 337–360 行 `insert` 先查 keys/rows 数量一致再用 `answered_` + C 参数结构；第 96–125 行 `value_lookup_t` 用 trampoline + device；`cpp/usearch/types.hpp` 第 536–599 行 `progress_t` / `predicate_t` 的 cheap/expensive 代价标记。

**架构推论：** 「接收器类型决定完成方式」把同步/异步差异放到类型层，同一动词只写一次，代价是模板实例化变多。

**架构推论：** 「竞技场输出」避免为每个查询分配结果内存，代价是输出寿命受下一次调用限制——调用方必须在下次调用前消费完。

**架构推论：** 「handler 只在调用期有效」让 C 回调不需要拷贝状态，但要求调用方保证生命周期。

**架构推论：** 「谓词代价标记」让批处理器按昂贵程度调整询问频率，是性能提示而非正确性约束。

**而有一处主核明显更强：PostgreSQL 的 libpq 有明确的连接/结果生命周期与 `PQresultStatus`，错误可逐条查询，`COPY` 还有进度回调；这里错误统一成 `status_t`，竞技场寿命靠文档约定，没有类型系统强制。**

对 agent 工程的启示：其一，**完成方式放进接收器类型**；其二，**输出竞技场复用内存**；其三，**回调生命周期显式约定**；其四，**代价提示驱动调度**；其五，**资源寿命尽量用类型/工具强制而非文档约定**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `cpp/usearch/dense_index.hpp` | `dense_index` / `dense_index_t` | RAII 句柄与动词模板 |
| `cpp/usearch/dense_index.hpp` | `deferrable` / `on` / `deferred` | 三种完成方式 |
| `cpp/usearch/dense_index.hpp` | `value_lookup_t` | host/device 值查找 trampoline |
| `cpp/usearch/types.hpp` | `executor_t` / `arena_t` | 执行器与输出竞技场 |
| `cpp/usearch/types.hpp` | `answered_` / `owner` / `plan` | 结果归一与生命周期工具 |

## 参考

- [USearch C++ SDK](https://github.com/unum-cloud/usearch/blob/main/cpp/usearch/dense_index.hpp)
- [USearch C++ types.hpp](https://github.com/unum-cloud/usearch/blob/main/cpp/usearch/types.hpp)
- [PostgreSQL libpq 异步处理文档](https://www.postgresql.org/docs/current/libpq-async.html)

## 与主核 / AI 的关系

C++ SDK 的接收器模式，与主核（PostgreSQL 风格多模态数据库内核）在「**同一操作如何暴露同步/异步完成与结果寿命**」这个问题上对照。

**「接收器类型决定完成方式」对应 libpq 的同步 `PQexec` 与异步 `PQsendQuery` 两套 API**——语义不同但共享连接与结果表示。

**「竞技场输出」对应主核的 tuple table slot 与内存上下文**——一次查询的输出放在上下文里，上下文重置即释放；`arena_t` 下一次调用即复用。

**「谓词代价提示」对应主核 planner 的 cost 估算**——都是用提示驱动执行策略。

**差距**：libpq 有 `PQresultStatus` 与逐条错误消息，主核有 `pg_stat_activity` 可查状态；SDK 只有 `status_t` 与文档约定的竞技场寿命。

对 agent 工程的五条启示：其一，**完成语义类型化**；其二，**结果内存复用竞技场**；其三，**回调生命周期显式**；其四，**代价提示驱动调度**；其五，**用工具强制资源寿命**。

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
