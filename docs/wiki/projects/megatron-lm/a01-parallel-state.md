---
project: megatron-lm
feature: parallel-state
title: 并行拓扑
page_type: feature
schema_version: 1
refs:
  - path: megatron/core/parallel_state.py
    symbols: [RankGenerator, initialize_model_parallel, get_tensor_model_parallel_group, get_pipeline_model_parallel_group, get_context_parallel_group]
---
## 一句话职责

把一串连续的全局 rank 编号，映射成「张量并行第几、流水第几、数据第几、上下文第几」的四维坐标，并按维度建出通信组。

## 机制是什么

**这是整个 Megatron 的地基**——**所有并行机制都要先问一句「我在这个维度上是第几号」**。

**问题的本质是**：**`torch.distributed` 只给你一个全局 rank（0..N-1）**，**但 4D 并行需要的是四元组 `(tp_rank, pp_rank, dp_rank, cp_rank)`**。

**所以需要一张「编码/解码」表**。

**Megatron 的做法是把世界拆成两个正交的东西**：

1. **维度的大小**（`tp` / `pp` / `dp` / `cp` / `ep`）；
2. **维度的顺序**（`order`，一个像 `"tp-cp-ep-dp-pp"` 的字符串）。

**「大小」和「顺序」两样东西就完全确定了 rank 的排布**——**`world_size = tp × dp × pp × cp × ep`**。

**第二个要点是「用一个 mask 表达『我要哪几个维度的组』」**——**这是本组最优雅的一个设计**。

**比如要「同一 TP 组」**：**mask 是 `[False, False, ..., False]` 在 tp 位置上为 `True`**——**「tp 坐标可以变，其他坐标都固定」的那些 rank 就是一组**。

**要「TP×DP 联合组」**，**token 就写 `"tp-dp"`**——**两个位置都置 `True`**。

**这样一份 `get_ranks(token)` 就覆盖了所有维度组合**——**不需要为每种组合写一个函数**。

**第三个要点是「专家并行与上下文并行互斥」**——**构造函数的断言写得很明确**：

```python
assert ep == 1 or cp == 1, "Both EP and CP > 1 are not allowed in one rank generator. \
    CP is only included in default RankGenerator, and EP only in expert RankGenerator."
```

**「一个 rank generator 里不允许 EP 与 CP 同时大于 1」**——**因为它们是两个独立的 generator**（**一个管默认参数，一个管专家参数**）。

## 怎么实现的

**`RankGenerator` 的构造**：

```python
class RankGenerator(object):
    """A class for generating rank groups for different modes of parallelism."""

    def __init__(self, tp: int, ep: int, dp: int, pp: int, cp: int,
                 order: str, rank_offset: int = 0, gtp_remat: int = 1) -> None:
        assert ep == 1 or cp == 1, "Both EP and CP > 1 are not allowed in one rank generator. ..."

        self.tp = tp
        self.ep = ep
        self.dp = dp
        self.pp = pp
        self.cp = cp
        self.gtp_remat = gtp_remat
        self.rank_offset = rank_offset
        self.world_size = tp * dp * pp * cp * ep * gtp_remat

        self.name_to_size = {
            "tp": self.tp, "pp": self.pp, "dp": self.dp,
            "ep": self.ep, "cp": self.cp, "gtp_remat": self.gtp_remat,
        }
        self.order = order
        order = order.lower()
```

**七个字段**：**五个并行维度 + `gtp_remat`（重计算维度）+ `rank_offset`（rank 偏移）**。

**`gtp_remat` 是一个不太常见的维度**——**「GTP 重计算」的副本数**。**它让「同一份权重在多个 rank 上做重计算」成为可能**（**用通信换显存**）。

**`rank_offset` 的存在说明「一个进程里可以有多个 rank generator」**——**比如「默认参数」与「专家参数」各用一个 generator，**后者带偏移**。

**接着是「order 补全」的逻辑**：

```python
        for name in self.name_to_size.keys():
            if name not in order and self.name_to_size[name] != 1:
                raise RuntimeError(
                    f"The size of ({name}) is ({self.name_to_size[name]}), but you haven't"
                    f"specified the order ({self.order}).")
            elif name not in order:
                order = order + "-" + name

        self.order = order
        self.ordered_size = []
        for token in order.split("-"):
            self.ordered_size.append(self.name_to_size[token])
```

**这段逻辑的语义非常精确**：

- **「某个维度 > 1 但 order 里没写」→ 直接报错**（**用户漏了，不能猜**）；
- **「某个维度 == 1 且 order 里没写」→ 自动补到末尾**（**大小为 1 的维度放哪都无所谓**）。

**「大小为 1 的维度可以随便放」是一个正确的数学观察**——**它让用户可以只写「真正在用的维度」**。

**`get_mask` 把 token 字符串变成布尔数组**：

```python
    def get_mask(self, order: str, token: str):
        ordered_token = order.split("-")
        token_list = token.split("-")
        mask = [False] * len(ordered_token)
        for t in token_list:
            mask[ordered_token.index(t)] = True
        return mask
```

**「用字符串 split + index 来找位置」**——**简单但足够**。

**`get_ranks` 是核心**：

```python
    def get_ranks(self, token):
        mask = self.get_mask(self.order, token)
        ranks = generate_masked_orthogonal_rank_groups(self.world_size, self.ordered_size, mask)
        if self.rank_offset > 0:
            for rank_group in ranks:
                for i in range(len(rank_group)):
                    rank_group[i] += self.rank_offset
        return ranks
```

**三步**：

1. **token → mask**；
2. **`generate_masked_orthogonal_rank_groups(world_size, ordered_size, mask)` 生成所有组**；
3. **加 `rank_offset`**。

**「正交」这个词是关键**——**各个维度相互独立，**所以「固定除 mask 位置外的所有坐标」得到的组是**正交划分**（**每个 rank 恰好属于一个「同一 TP 组」**）。

**`initialize_model_parallel` 是「建立所有组」的总入口**，**`get_tensor_model_parallel_group` / `get_pipeline_model_parallel_group` / `get_context_parallel_group` 是「取某个维度的组」的访问器**。

**「访问器模式」而不是「把组存在调用方」**——**说明这些组是全局单例**，**进程启动时建立一次，之后到处取**。

## 关键取舍

**源码事实：** `megatron/core/parallel_state.py`（3271 行）定义 `class RankGenerator`（docstring「A class for generating rank groups for different modes of parallelism.」），构造参数 `tp` / `ep` / `dp` / `pp` / `cp` / `order` / `rank_offset=0` / `gtp_remat=1`，断言 `assert ep == 1 or cp == 1`（消息「Both EP and CP > 1 are not allowed in one rank generator. CP is only included in default RankGenerator, and EP only in expert RankGenerator.」），`self.world_size = tp * dp * pp * cp * ep * gtp_remat`，`name_to_size` 含六个维度的映射；order 补全时「维度 > 1 却未在 order 中出现」抛 `RuntimeError`，「维度 == 1 且未出现」则自动追加到末尾；`get_mask(order, token)` 用 `ordered_token.index(t)` 置位；`get_ranks(token)` 调 `generate_masked_orthogonal_rank_groups(self.world_size, self.ordered_size, mask)` 后按 `rank_offset` 平移；模块另含 `initialize_model_parallel` / `get_tensor_model_parallel_group` / `get_pipeline_model_parallel_group` / `get_context_parallel_group`。

**架构推论：** 「维度大小 + 维度顺序 = 完整排布」是**「用两个正交参数表达一个复杂映射」**的典范。**它避免了「为每种并行组合写一个特例」**。

**架构推论：** 「mask 表达维度子集」把「取哪几个维度的组」从「N 个函数」压缩成「一个函数 + 一个参数」。**这与主核的「位掩码表达选项组合」是同一手法**。

**架构推论：** 「大小为 1 的维度可自动补位」是**「对数学事实的利用」**——**大小为 1 的维度不改变排布，所以它的位置无关**。**这类「利用退化情形简化接口」的做法值得学**。

**架构推论：** 「维度 > 1 却漏写 order 就报错」是**「不能猜用户意图」**。**猜错的后果是「训练跑了但结果是错的」，比报错糟糕得多**。

**架构推论：** 「访问器取全局单例组」是**「拓扑信息是进程级不变量」**。**这与 PG 的「共享内存段在 postmaster 启动时建立，所有 backend 只读」是同一形态**。

**而有一处主核明显更强：「拓扑要能被可视化与自检」。** **Megatron 的 `RankGenerator` 能算组，**但没有「把整个 4D 拓扑打成一张表供人检查」的内建能力**；**PG 有 `pg_stat_activity` 与 `pg_locks` 能把进程关系摊开**。

对 agent 工程最直接的价值有五条。其一，**「用两个正交参数表达复杂映射」**：agent 的并发拓扑用「维度大小 + 维度顺序」表达。其二，**「mask 表达维度子集」**：agent 的「取哪几个维度」用位掩码而非多个函数。其三，**「退化情形可自动补位」**：agent 的参数补全要利用「大小为 1 无影响」这类事实。其四，**「不能猜用户意图」**：agent 的配置漏项要报错而非静默补默认。其五，**「拓扑是进程级不变量」**：agent 的协作拓扑要在启动时定死。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `megatron/core/parallel_state.py` | `RankGenerator` | rank → 四维坐标的编码器 |
| `megatron/core/parallel_state.py` | `RankGenerator.__init__` | 维度大小 + 顺序 = 完整排布 |
| `megatron/core/parallel_state.py` | `RankGenerator.get_mask` | token 字符串 → 布尔掩码 |
| `megatron/core/parallel_state.py` | `RankGenerator.get_ranks` | 按掩码生成正交 rank 组 |
| `megatron/core/parallel_state.py` | `initialize_model_parallel` | 建立全部通信组 |
| `megatron/core/parallel_state.py` | `get_tensor_model_parallel_group` | 取 TP 组 |
| `megatron/core/parallel_state.py` | `get_pipeline_model_parallel_group` | 取 PP 组 |
| `megatron/core/parallel_state.py` | `get_context_parallel_group` | 取 CP 组 |

## 参考

- [Megatron-LM 源码仓库](https://github.com/NVIDIA/Megatron-LM)
- [Megatron-LM 源码：megatron/core/parallel_state.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/parallel_state.py)
- [Megatron-LM 论文（arXiv:1909.08053）](https://arxiv.org/abs/1909.08053)
- [Megatron 并行配置文档](https://docs.nvidia.com/megatron-core/developer-guide/latest/api-guide/parallelism.html)

## 与主核 / AI 的关系

Megatron 的并行拓扑层与主核（多模态数据库内核）的**分片元数据**在「**怎么用最少的参数表达一个高维的分布式排布**」这个问题上同构——**而两者在这个问题上的解法惊人地一致**。

**「维度大小 + 维度顺序 = 完整排布」在主核里有极其精确的对应：PostgreSQL 的分区表定义。**

**PG 的分区可以按 `RANGE` / `LIST` / `HASH` 分区**，**每个分区对应一个「键值区间」**。**而「分区策略 + 分区数量」两样东西就完全确定了「一行数据落在哪个分区」**——**与「维度大小 + 维度顺序」确定 rank 坐标是同一结构**。

**更贴近的对照是 PG 的「多维分区」**：**PG 11 起支持「按多个列分区」，**分区键是一个元组**。**「第一维按时间、第二维按区域」就是 `order` 的具体化**。

**「mask 表达维度子集」在主核里有极其精确的对应：PostgreSQL 的 `hash_partbound` 与位掩码式的选项。** **更直接的对照是 PG 的 GUC 标志位**（**`postgresql.conf` 里像 `log_statement` 这种枚举，内部用位掩码表示组合**）。

**但 PG 在多维响应上不如 Megatron**——**PG 没有「给我『同一时间分区、所有区域』的那些分区」的表达式**。**Megatron 的 `get_ranks("tp-dp")` 是一句代码**。

**这个差距对 agent 的启示是具体的**：**agent 的「找出满足某几个维度条件的节点集合」应该有统一的表达式，而不是为每种组合写一个函数**。

**「大小为 1 的维度可自动补位」在主核里有非常有意思的对照：PostgreSQL 的「单列表上的 `ORDER BY` 多余项」。** **PG 的优化器会忽略「对结果无影响的排序项」**——**「无影响的项可以随便放」是同一类「利用退化情形」**。

**「维度漏写就报错」在主核里有教科书级对应：PostgreSQL 的 `shared_preload_libraries` 与 `pg_hba.conf`。** **PG 遇到 `pg_hba.conf` 里引用了不存在的认证方法会拒绝启动**——**「不能猜用户意图」是数据库启动检查的核心**。

**而有一处主核明显更强：「拓扑要能被可视化与自检」。** **PG 有 `pg_stat_activity` 能看到每个 backend 的连接来源、当前状态、等待事件**；**PG 还有 `pg_locks` 能看到锁的持有与等待关系**。**这些都是「把分布式拓扑摊开给人看」的能力**。

**Megatron 的 `RankGenerator` 能算出所有组，**但**没有一个内建的方法「打印完整拓扑表」**——**用户只能通过看日志或写脚本反推**。

**这个对照对 agent 系统极其重要**：**agent 的多进程/多工具编排也需要「拓扑视图」**——**「哪个 worker 在处理哪个任务」这件事必须能被查询**，**而不是只能靠日志猜**。

**「拓扑是进程级不变量」在主核里也有精确对应：PG 的 `max_connections` 决定的后端槽位表。** **PG 在启动时就分配好共享内存里的后端槽位**，**之后所有 backend 按槽位号索引自己**——**「槽位是启动时定死的」**。

**Megatron 的通信组同理**——**进程启动时用 `initialize_model_parallel` 建立一次，**之后只有 `get_*` 访问器**。

**但主核还有一处明显更强：「槽位可以被复用与回收」。** **PG 的 backend 退出后槽位可被新连接复用**；**Megatron 的组是静态的**（**训练期间不重组**）。**这在线性训练的语境下是合理的**，**但对「弹性训练」就是限制**。

对 agent 工程最直接的价值有五条。其一，**「用两个正交参数表达复杂映射」**：agent 的并发拓扑用「维度大小 + 维度顺序」表达。其二，**「mask 表达维度子集」**：agent 的「找出满足某几个维度条件的节点集合」要有统一表达式而非多个函数。其三，**「退化情形可自动补位」**：agent 的参数补全要利用退化事实。其四，**「不能猜用户意图」**：agent 的配置漏项要报错而非静默补默认。其五，**「拓扑要有可查询的视图」**：agent 的协作拓扑要能被摊开检查。
