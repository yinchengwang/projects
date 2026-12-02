---
project: usearch
feature: cpp-sdk
title: C++ SDK 的接收器与竞技场
page_type: feature
schema_version: 1
refs:
  - path: cpp/usearch/dense_index.hpp
    symbols: [dense_index, dense_index_t, deferrable, on, deferred, value_lookup_t]
  - path: cpp/usearch/types.hpp
    symbols: [executor_t, arena_t, answered_, owner, plan]
---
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
