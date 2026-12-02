---
project: usearch
feature: multi-vector-batch
title: 多向量批算子与聚类式折叠
page_type: feature
schema_version: 1
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [multiply, attend, indexer_heads]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [maxsim]
  - path: include/usearch/dense/vram_index.hpp
    symbols: [vram_attend_t, vram_maxsim_t]
---
## 一句话职责

让同一条图游走不仅返回最近邻，还能输出「稀疏乘积」「注意力加权求和」与「多 token MaxSim」等张量级算子。

## 机制是什么

`a_fold` 概念把游走抽象成「每读到一个 scored quad 就调用一次 `absorb`，返回 walk_demand_t 决定是否继续」。三种算子只是三种 fold：

- `multiply(left, node_ids, products, config, context)` 用 `multiply_fold<node_id_t, dot_result_t>` 收集「每个被打分节点的 ID 与原始 dot」，返回「The pairs scored in count」——一次近似稀疏矩阵乘积；
- `attend(queries, head_count, value_lookup, score_scale, outputs, carry, config, context)` 用 `attention_rescoring` 按 head 分组游走，把每个 head 的 softmax 状态累积到 `carry`，因此可以跨 shard 合并；
- `maxsim` 在 `ram_indexes` 多分片层，把「一个查询的多 token 行」按 `query_offsets` 切开，每行游走后取最大相似度求和。

`attend` 的约束很严：索引必须 `kernel_ == nk_kernel_dot_k`，`head_count` 必须整除 queries 行数，`outputs` 必须连续，否则分别返回 `config_mismatch_k` / `shape_mismatch_k` / `unsupported_layout_k`。

## 怎么实现的

`attend` 的循环（第 4351–4369 行）：

```cpp
for (std::size_t first = 0; first != rows_count; first += head_count) {
    attention_rescoring<quads_kit_t, elementwise_kit_t, value_lookup_type_> const rescoring {
        queries[nk::range(first, first + head_count), nk::slice],
        value_lookup, score_scale,
        outputs[nk::range(first, first + head_count), nk::slice],
        carry.subspan(first, head_count), status};
    rescoring.clear();
    auto const [walked, walked_status] = walk_(rescoring.queries.row(0).as_vector(),
                                               dummy_fold_t{}, rescoring, context, config, size());
    rescoring.finish();
    attended.visited_members += walked.visited_members;
    ...
}
```

注意它用 `queries.row(0)` 作为游走起点——一个 head 的多行共享同一游走，dot 打分时由 `attention_rescoring` 按 head 处理；`value_lookup` 把命中的 key 解析成 value 行。

`maxsim` 在 `ram_indexes.hpp` 的 docstring 说「queries: The token rows of every query, laid end to end」，输出 `products_tape<key_t, score_type_>` 与每 query 的 scored 数。过滤版 `maxsim_if` 的谓词「rejects is never nominated, so it adds to no score」。VRAM 里有对应的 `vram_attend_t`（含 `softmax_state_t* states`、`logit_scale`、`heads_count`）和 `vram_maxsim_t`（含 nominee/tape/totals 等阶段缓冲），说明这些算子在 GPU 上是分阶段 kernel 流水线。

`indexer_heads<scalar_t>` 是另一条路径：用「lightning indexer」的 head 分数作为游走打分（`search(vector, heads, ...)` 要求 dot kernel，距离 = 1 − indexer score）。

## 关键取舍

**源码事实：** `include/usearch/dense/ram_index.hpp` 第 4300–4308 行 `multiply` 用 `multiply_fold` 收集 dot 对并返回「pairs scored in count」；第 4338–4372 行 `attend` 按 `head_count` 分组、要求 dot kernel/连续输出、`softmax_state_t` carry 可跨 shard 合并；`include/usearch/dense/ram_indexes.hpp` 第 1329–1336 行 `maxsim` 接受 token 行 + query_offsets 输出 tape；`include/usearch/dense/vram_index.hpp` 的 `vram_attend_t`/`vram_maxsim_t` 保留分阶段缓冲。

**架构推论：** 「游走即算子骨架」用一套图导航服务多种下游任务，避免为 multiply/attend/maxsim 各写遍历。

**架构推论：** 「softmax carry 可合并」让多头注意力跨分片并行时无需重算，代价是输出布局必须连续。

**架构推论：** 「要求 dot kernel」因为这些算子的语义建立在原始点积上，angular/euclidean 换算后再做 softmax 会失真。

**架构推论：** 「MaxSim 放在多 shard 层」因为 token 行需要跨 shard 汇总最大值，单 shard 层拿不到全局。

**而有一处主核明显更强：PostgreSQL 的并行 Hash Join 有 `EXPLAIN ANALYZE` 的 worker 级行数/溢写统计与 `pg_stat_activity` 观察；这里的 multiply/attend/maxsim 只返回 `visited_members`、`computed_distances` 等粗粒度计数，没有逐 head/逐 shard 的执行明细。**

对 agent 工程的启示：其一，**把遍历抽象成可插拔 fold**；其二，**让中间状态可合并以支撑并行**；其三，**算子语义决定必须的度量类型**；其四，**跨分片聚合放在正确的层**；其五，**并行算子要可观测**（对应 `EXPLAIN ANALYZE` 的 worker 统计）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/ram_index.hpp` | `multiply` | 图游走产出稀疏乘积对 |
| `include/usearch/dense/ram_index.hpp` | `attend` | 多头注意力加权折叠 |
| `include/usearch/dense/ram_index.hpp` | `indexer_heads` | lightning indexer 打分入口 |
| `include/usearch/dense/ram_indexes.hpp` | `maxsim` | 多 token MaxSim 批算子 |
| `include/usearch/dense/vram_index.hpp` | `vram_attend_t` / `vram_maxsim_t` | GPU 分阶段算子缓冲 |

## 参考

- [USearch dense ram_index.hpp](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/ram_index.hpp)
- [USearch dense ram_indexes.hpp](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/ram_indexes.hpp)
- [Self-Attention 原始论文（Attention Is All You Need）](https://arxiv.org/abs/1706.03762)

## 与主核 / AI 的关系

多向量批算子，与主核（PostgreSQL 风格多模态数据库内核）在「**一条遍历骨架如何承载多种聚合语义**」这个问题上对照鲜明。

**「游走即 fold 骨架」对应主核的 MPI/并行 Hash Join：同一套执行器框架通过不同节点类型（Hash Join / Agg / Sort）产出不同结果**；这里同一个 `walk_` 通过 fold 切换 multiply/attend/maxsim。

**「softmax carry 跨 shard 合并」对应主核的并行聚合的部分结果合并（Partial Aggregate → Finalize Aggregate）**——各 worker 先算局部状态，再合并。

**「要求 dot kernel」对应主核对算子输入类型的严格契约**（例如窗口函数要求 ORDER BY），语义约束前置。

**「MaxSim 在多 shard 层」对应主核的 Gather/Finalize 节点**——全局聚合必须在汇聚节点做。

对 agent 工程的五条启示：其一，**把遍历抽成 fold/visitor 接口**；其二，**设计可合并的中间状态**；其三，**把算子前提写成硬约束**；其四，**全局聚合放在汇聚层**；其五，**算子执行要可观测**。
