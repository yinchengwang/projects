---
project: llama.cpp
feature: sampler
title: 采样器链
page_type: feature
schema_version: 1
refs:
  - path: src/llama-sampler.cpp
    symbols: [llama_sampler_chain_init, llama_sampler_sample, llama_sampler_accept, llama_sampler_apply]
---

# 采样器链

## 一句话职责

把 logits 变成 token：把温度、惩罚、top-k、top-p、min-p、语法约束等一串操作组织成可组合的链，并支持把整条链融进计算图。

## 机制是什么

**采样不是「从分布里抽一个」这么简单——它是一串操作的组合。**

**典型的采样链是**：

```
logits → 惩罚（重复惩罚、频率惩罚、存在惩罚）
       → 温度缩放
       → top-k / top-p / min-p / typical 截断
       → 语法约束（JSON / 正则）
       → 实际抽样
```

**顺序有讲究**：**先惩罚再截断**（被截断的 token 拿不到惩罚后的分数就白惩罚了）、**先缩放再截断**（top-p 是概率域的概念）。

**llama.cpp 的做法是「每一类操作是一个采样器，串成一条链」**。**20 多个采样器**（从上面的函数清单能看到）：

`greedy` / `temp` / `temp_ext` / `top_k` / `top_p` / `min_p` / `typical` / `top_n_sigma` / `xtc` / `mirostat` / `mirostat_v2` / `penalties` / `logit_bias` / `grammar` / `infill` / `dist` / `dry` / `adaptive_p` / `empty`。

**为什么做成链而不是一个大函数？**

1. **可组合**：**用户要什么就串什么**（要确定性就只串 `greedy`）；
2. **可测试**：**每个采样器可以单独测**；
3. **可复用**：**`common/sampling.cpp` 的 `common_sampler` 就是把一组默认采样器串起来**。

**但链式结构带来一个性能问题**：**每个采样器都要遍历一遍候选 token**（词表 15 万到 25 万），**串 5 个就是 5 遍**。

**llama.cpp 的解法是「backend 路径」——把整条链融合成一个计算图**。

## 怎么实现的

**采样器的核心是「接口 + 上下文」的经典 C 模式**：

```c
struct llama_sampler * llama_sampler_init(
        struct llama_sampler_i * iface,
        llama_sampler_context_t ctx) {
    return new llama_sampler {
        /* .iface = */ iface,
        /* .ctx   = */ ctx,
    };
}
```

**「接口指针 + 上下文指针」是 C 里的多态**——**没有虚函数表，用函数指针代替**。**`llama_sampler_i` 里的每个成员都是函数指针**（`name` / `apply` / `accept` / `clone` / `reset` / `free`）。

**`llama_sampler_apply` 的实现揭示了接口的形状**：

```c
void llama_sampler_apply(struct llama_sampler * smpl, struct llama_token_data_array * cur_p) {
    if (!smpl) {
        return;
    }
    GGML_ASSERT(smpl->iface->apply);
    smpl->iface->apply(smpl, cur_p);
}
```

**注意三个细节**：

- **「空指针检查」在前**——**「传 NULL 是合法的，意思是『什么都不做』」**；
- **`GGML_ASSERT(smpl->iface->apply)`**——**`apply` 是必需的**（不像 `accept` 那样可以为空）；
- **参数是 `llama_token_data_array *`（指针）**——**因为采样器要修改候选数组**。

**`llama_sampler_accept` 的实现更讲究**：

```c
void llama_sampler_accept(struct llama_sampler * smpl, llama_token token) {
    if (!smpl) {
        return;
    }
    if (smpl->iface->accept) {
        smpl->iface->accept(smpl, token);
    }
}
```

**「`accept` 可以为空」**——**因为只有「需要知道自己被选了什么」的采样器才需要它**（重复惩罚、n-gram 抑制）。**「可选能力用空函数指针表达」是 C 里的标准做法**。

**`accept` 的存在是投机解码的基础**：**draft 模型生成一个 token，所有采样器都要「记下这个 token 被选中了」**（这样下一轮的重复惩罚才能生效）。

**`llama_sampler_chain_init` 是「建一条链」**——**链本身也是一个采样器**（实现同一个接口）。**「链是采样器」这一递归结构是组合模式（Composite）**。

**「backend 路径」是本组最有意思的机制**。**函数名里带 `_backend_` 的那一大堆**——`llama_sampler_chain_backend_init` / `llama_sampler_chain_backend_apply` / `llama_sampler_temp_backend_init` / `llama_sampler_top_k_backend_apply` / `llama_sampler_logit_bias_backend_apply` / `llama_sampler_penalties_backend_apply` / `llama_sampler_min_p_backend_apply` / `llama_sampler_greedy_backend_apply` / `llama_sampler_empty_backend_init` / `llama_sampler_dist_backend_apply`……

**这意味着「几乎每个采样器都有两套实现」**：

- **「普通路径」**：在 CPU 上遍历候选数组，直接改分数；
- **「backend 路径」**：把这一串操作构造成一个 ggml 计算图，**在 GPU 上一次性执行**。

**而 `llama_sampler_backend_probe_graph` / `llama_sampler_backend_n_nodes` / `llama_sampler_backend_support` / `llama_sampler_backend_temp_sampling` 这些函数是用来「探测」的**——**「这个 backend 路径支持哪些采样器组合」「会生成多大的图」「支不支持温度采样」**。

**这解决了性能问题的本质**：「链式遍历 5 遍词表」变成「一个 GPU kernel 干完」**——**GPU 的并行度让「一次处理 25 万个候选」变得很便宜**。

**「`llama_sampler_chain_backend_set_input`」**——**「设置输入」**——**把 logits 接到计算图上**。

**「`llama_sampler_chain_backend_reset`」**——**「重置 backend 状态」**——**有些采样器（`mirostat`）有跨步的状态**。

**几个特殊采样器值得单独提**：

- **`llama_sampler_init_grammar` / `llama_sampler_grammar_apply`**：**语法约束**——**用 GBNF 语法限制输出**。**它需要一个「状态机」，每步根据已生成的 token 推进，并算出「哪些 token 合法」**。**这是 llama.cpp 独有的能力**——**vllm 与 lmdeploy 也有（structured output），但 llama.cpp 是最早把语法直接嵌进采样器的**；
- **`llama_sampler_init_grammar_lazy_patterns`**：**「惰性模式」**——**语法规则很多时只编译用到的**；
- **`llama_sampler_init_dry`**：**DRY（Don't Repeat Yourself）采样器**——**用于「禁止重复 n-gram」**（大模型复读问题的解法）；
- **`llama_sampler_init_xtc`**：**XTC（eXclude Top Choices）**——**排除 top-k 个最可能的 token，强制模型探索别的**——**这是「提高创造性的采样」技巧**；
- **`llama_sampler_init_infill`**：**填充（infill）采样器**——**用于「填空」场景**（要生成中间内容而非继续）；
- **`llama_sampler_init_top_n_sigma`**：**「按标准差倍数截断」**——**排除掉统计上「不可能」的 token**；
- **`llama_sampler_init_adaptive_p`**：**「自适应 p」**——**根据历史调整 top-p**（类似 lmdeploy 里的 `min_top_p` 概念）。

**「`llama_sampler_copy_state` / `llama_sampler_chain_copy_state` / `llama_sampler_backend_copy_state`」是「复制采样器状态」**——**用于「保存当前采样状态以便稍后恢复」**。**这与 sglang 的 `SamplingInputsDelta` 是同一类需求**。

**「`llama_sampler_clone`」是「克隆采样器」**——**复制一份独立的状态**。

## 关键取舍

**源码事实：** `llama_sampler_init(iface, ctx)` 返回 `{iface, ctx}` 两字段结构；`llama_sampler_apply` 断言 `iface->apply` 存在并传 `llama_token_data_array *`；`llama_sampler_accept` 在 `iface->accept` 存在时才调用。

**源码事实：** 采样器家族含 `greedy` / `temp` / `temp_ext` / `top_k` / `top_p` / `min_p` / `typical` / `top_n_sigma` / `xtc` / `mirostat` / `mirostat_v2` / `penalties` / `logit_bias` / `grammar` / `infill` / `dist` / `dry` / `adaptive_p` / `empty`。

**源码事实：** 每个采样器都有 `_backend_` 变体（`llama_sampler_chain_backend_init` / `_apply` / `_reset` / `_set_input`、`llama_sampler_temp_backend_apply`、`llama_sampler_top_k_backend_apply`、`llama_sampler_logit_bias_backend_apply`、`llama_sampler_penalties_backend_apply`、`llama_sampler_min_p_backend_apply`、`llama_sampler_greedy_backend_apply` 等），并有 `llama_sampler_backend_probe_graph` / `llama_sampler_backend_n_nodes` / `llama_sampler_backend_support` / `llama_sampler_backend_temp_sampling` 四个探测函数。

**源码事实：** `llama_sampler_init_grammar` / `llama_sampler_init_grammar_lazy_patterns` / `llama_sampler_grammar_apply` / `llama_sampler_grammar_accept_impl`；`llama_sampler_copy_state` / `llama_sampler_clone` / `llama_sampler_reset`。

**架构推论：** 「每个采样器两套实现（CPU 遍历 + GPU 计算图）」是**「同一语义、两种执行形态」**的经典权衡。**CPU 路径通用、易调试、可组合任意复杂的链**；**GPU 路径快，但只支持能表达成张量运算的那些采样器**。**「探测函数」负责回答「这个组合能不能走 GPU 路径」**。

**架构推论：** 「链是采样器」的递归结构是**「组合模式」**。**它让「把一组采样器打包」与「用一个采样器」在类型上无差别**——**所以「默认采样器组」就是一个预置的链**。**这与 vllm 的 `Sampler` 继承体系是两种表达同一组合的方式**。

**架构推论：** 「`accept` 可选」是**「能力用空指针表达」**。**只有需要知道「被选了什么」的采样器才实现它**——**重复惩罚需要、top-k 不需要**。**这比「所有采样器都要实现一个空 accept」更干净**。

**架构推论：** 「语法约束嵌在采样链里」是**「约束与采样统一」的思路**。**语法约束本质上也是「修改候选分数」**——**把非法 token 置为负无穷**。**所以它能作为链上的一环，而不是另起一套流程**。**这与 lmdeploy 的 `GuidedDecodingManager` 是同一思路**。

**架构推论：** 「`copy_state` / `clone`」说明**「采样器是有状态的」**。**mirostat、DRY、重复惩罚都要记住历史**——**而「保存与恢复状态」是投机解码（多分支）与「回溯重采样」的基础**。**这与 sglang 的 `SamplingInputsDelta` 对应**。

**架构推论：** 「`top_n_sigma` 与 `xtc` 这类『反直觉』采样器的存在」说明**「采样的目标是多样而非总是选最可能」**。**当应用需要创意（文案、起名）时，「排除最可能的几个」比「调高温度」更可控**。**「采样参数不只是温度与 top-p，而是一整个工具箱」**。

对 agent 工程最直接的价值有五条。其一，**「每种约束一个可组合单元」**：agent 的采样控制应该拆成独立可插拔的单元。其二，**「同一语义两种执行形态」**：agent 若要 GPU 加速，必须为每种约束提供 GPU 路径。其三，**「能力探测函数」**：agent 要能回答「这组参数组合能不能走快路径」。其四，**「采样器有状态，要能保存与恢复」**：agent 的多分支与回溯重采样需要这个。其五，**「语法约束就是改分数」**：agent 的结构化输出应该作为采样链的一环，而不是另起流程。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llama-sampler.cpp` | `llama_sampler_init` | 采样器构造（接口指针 + 上下文） |
| `src/llama-sampler.cpp` | `llama_sampler_apply` | 对候选数组施加采样约束 |
| `src/llama-sampler.cpp` | `llama_sampler_accept` | 告知采样器被选中的 token |
| `src/llama-sampler.cpp` | `llama_sampler_chain_init` | 建立采样器链 |
| `src/llama-sampler.cpp` | `llama_sampler_chain_add` / `chain_remove` | 链的增删 |
| `src/llama-sampler.cpp` | `llama_sampler_chain_backend_init` / `_apply` | 采样链的 GPU 计算图路径 |
| `src/llama-sampler.cpp` | `llama_sampler_backend_probe_graph` | 探测 backend 路径的可用性 |
| `src/llama-sampler.cpp` | `llama_sampler_chain_copy_state` | 复制采样器状态 |
| `src/llama-sampler.cpp` | `llama_sampler_init_grammar` | 语法约束采样器 |
| `src/llama-sampler.cpp` | `llama_sampler_init_dry` | 禁止重复 n-gram 的采样器 |
| `src/llama-sampler.cpp` | `llama_sampler_init_xtc` | 排除 top-k 强制探索 |
| `src/llama-sampler.cpp` | `llama_sampler_init_mirostat` | mirostat 采样器 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：src/llama-sampler.cpp](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-sampler.cpp)
- [llama.cpp 文档：采样器](https://github.com/ggml-org/llama.cpp/tree/master/examples/sampling)
- [llama.cpp 的 GBNF 语法](https://github.com/ggml-org/llama.cpp/tree/master/grammars)

## 与主核 / AI 的关系

llama.cpp 的采样器链与主核（多模态数据库内核）在「**把一串修饰操作组合起来作用于数据**」这个问题上同构，而两边最有趣的相似处是**「查询改写器链」与「采样器链」的结构完全同构**。

**「一串可组合的修饰器」在数据库里是「重写规则链」。** **PostgreSQL 的 `pg_stat_statements` 有 `jumble` 链；更贴近的例子是 `tsquery` 的规范化、以及 `row_security` 的多层检查**。**更精确的对照是「计划改写」**——**PostgreSQL 的 `query_tree_mutator` 提供了一组「变换器」（`qual_pushdown` / `subquery_pushdown` / `pullup_subqueries` / `grouping_set` 等），**每个变换器接收一棵树、返回一棵新树，**planner 依次调用它们**。

**这与 llama.cpp 的采样器链是同一个结构**：

- **每个变换器只做一件事**；
- **每个变换器都可以独立测试**；
- **组合顺序有讲究**（谓词下推要在子查询上提之前）；
- **「链」本身也是一个变换器**（可以嵌套）。

**「语法约束就是改分数」在数据库里对应「CHECK 约束与索引过滤」。** **PostgreSQL 的 `CHECK` 约束在插入时检查、索引的部分谓词在扫描时过滤**——**两者都是「把不满足条件的候选排除掉」**。**llama.cpp 的语法采样器是把「不满足语法的 token」的分数置为负无穷**——**同一件事，不同的表达**。

**「backend 路径把整条链融进计算图」在主核里对应「把查询改写与执行都编译成一种形式」。** **PostgreSQL 的 `jit` 会在执行前把表达式编译成机器码；**主核的向量化执行会把算子编译成向量指令**。**「把一串操作编译成一个整体执行单元」是两边共同的优化思路**——**收益是消除中间物化，代价是灵活性下降**。

**「采样器有状态，要能保存与恢复」在主核里对应「快照与可重复读」。** **PostgreSQL 的 `REPEATABLE READ` 靠保存旧版本实现；**「保存当前采样状态以便稍后恢复」是同一类机制**。**这在 agent 场景尤其重要**——**「重新采样而不重跑模型」是 agent 的重要能力**。

**「采样器链 vs 继承体系」是两种表达组合的方式。** **vllm 用 `Sampler` 的类继承（`TopKSampler` / `TopPSampler` / `PenaltiesSampler` …），llama.cpp 用组合**。**组合的好处是「用户可以自由组合任意顺序」，继承的好处是「每个采样器可以覆写共享逻辑」**。**llama.cpp 选组合，是因为「顺序可配置」比「共享逻辑」更重要**。

**而有一处 llama.cpp 领先于数据库：「采样的目标本身可以配置」。** **数据库的查询优化目标是「快」或「少 IO」，目标集合是封闭的；**llama.cpp 的采样器集合里包含了 `xtc`（强制探索）、`dry`（禁止复读）、`top_n_sigma`（排除统计不可能项）**——**这些是「让输出更不一样」的目标**。**「优化目标不只有『更快』」这一点，是 agent 场景比数据库更需要的东西**。

**「语法约束作为链上的一环」这个选择，在 agent 场景里价值极高。** **agent 的结构化输出（工具调用参数必须是合法 JSON）**——**在采样链里实现，意味着「约束在生成时就生效」，而不是「生成后再校验再重试」**。**「生成时约束」比「生成后校验」既省算力又更可靠**。

对 agent 工程最直接的价值有五条。其一，**「每种约束一个可组合单元」**：agent 的采样控制应该拆成独立可插拔的单元。其二，**「同一语义两种执行形态」**：agent 若要 GPU 加速，必须为每种约束提供 GPU 路径。其三，**「能力探测函数」**：agent 要能回答「这组参数组合能不能走快路径」。其四，**「采样器有状态，要能保存与恢复」**：agent 的多分支与回溯重采样需要这个。其五，**「语法约束就是改分数」**：agent 的结构化输出应该作为采样链的一环，而不是另起流程。
