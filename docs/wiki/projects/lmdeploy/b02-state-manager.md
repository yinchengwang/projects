---
project: lmdeploy
feature: state-manager
title: 状态分配
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/paging/state_manager.py
    symbols: [StateManager, StateAllocator, build_state_manager]
---

# 状态分配

## 一句话职责

管理 Mamba / SSM 这类有状态模型的「状态槽位」：谁占着、谁被预留、谁能被驱逐、什么时候真正释放。

## 机制是什么

**Mamba 这类模型的状态与 KV cache 完全不同。**

**KV cache 的量与 token 数成正比**——token 越多，KV 越多，所以 KV 需要「分页」来管理变长的占用。**而 Mamba 的状态是固定大小的**——不管序列多长，状态就那么大。

**但固定大小不等于简单。** 因为在同一个引擎里，**有三种状态共存**：

- **运行时状态（runtime state）**：正在生成的序列的状态——**每个活跃序列一份**；
- **检查点状态（checkpoint state）**：为了前缀复用而冻结下来的历史状态——**可以有很多份**；
- **存储快照（store snapshot）**：已经写到外部存储的状态——**「已经存好了」的副本**。

**这三者的生命周期完全不同，但它们要抢同一个池子。**

**核心矛盾是：「前缀检查点」与「活跃请求」争资源。** 一个请求刚进来要一个状态槽位，**但池子可能被几百个前缀检查点占满了**——**而那些检查点对应的会话可能早就结束了**。

**更麻烦的是「派发出去的检查点副本可能比源序列活得更久」**。**这是一个异步系统的典型现象**：源序列结束了，但它派生的检查点副本还在写盘或还在被别的请求引用。

**所以需要一个「引用计数 + 预留 + 上限」的三重机制**。

## 怎么实现的

**`StateAllocator` 是一个极简的空闲槽位分配器**：

```python
class StateAllocator:
    def __init__(self, num_states: int, offset: int = 0):
        self.num_states = num_states
        self._free_states = np.arange(offset, offset + num_states, dtype=np.int64)
        self._free_count = num_states

    def allocate(self):
        if self.get_num_free() == 0:
            raise RuntimeError('No free states.')
        alloc_id = self._free_states[-self._free_count]
        self._free_count -= 1
        return alloc_id

    def free(self, state_id: int):
        if self._free_count >= self.num_states:
            raise RuntimeError('All states are free.')
        self._free_count += 1
        self._free_states[-self._free_count] = state_id
```

**用 numpy 数组当栈**（`_free_states[-self._free_count]` 是栈顶），**分配 O(1)、释放 O(1)**。**「空闲表用数组 + 索引当栈」是固定大小池的标准实现**——比链表快、且天然连续。

**`offset` 参数让分配器可以从非零处开始**——**这是「预留区」的实现**：**前 `offset` 个 ID 不进空闲表，永远不会被分配出去**。

**两个错误检查很有意思**：

```python
if self.get_num_free() == 0:
    raise RuntimeError('No free states.')
...
if self._free_count >= self.num_states:
    raise RuntimeError('All states are free.')
```

**「释放一个已空闲的槽位」会报错**——**这防止了重复释放导致的计数错乱**。**「重复释放」是资源管理里最常见的 bug**，**用异常把它变成显式失败，比让它静默破坏计数好得多**。

**`StateManager` 的 docstring 点出了全部矛盾**：

> Manage runtime and checkpoint ownership over one elastic state pool.
>
> Runtime sequence states have a configurable capacity cap so a large prefix checkpoint budget cannot starve active requests. Checkpoint states borrow from the same allocator and are evicted by ``BlockTrie`` when runtime slots need to be recovered.

**三个要点**：

- **「运行时状态有可配置的上限，这样大的前缀检查点预算不会饿死活跃请求」**——**这是核心保护**；
- **「检查点状态借用同一个分配器」**——**它们不是分开的池子**；
- **「运行时槽位需要回收时，检查点状态由 `BlockTrie` 驱逐」**——**驱逐者是缓存树，不是状态管理器**。

**「检查点与运行时共用一个池子 + 运行时有一个独立上限」是这套设计的关键**。**共用池子意味着总容量高效利用；运行时上限意味着「即使检查点占了很多，运行时仍能拿到足够的槽位」**。**两者的组合解决了「前缀缓存饿死活跃请求」这个真实问题**。

**构造函数里的容量计算很讲究**：

```python
num_available = max(0, num_states - num_reserved)
if num_runtime_states is None:
    num_runtime_states = num_available
num_runtime_states = max(0, min(num_runtime_states, num_available))
self.num_runtime_states = num_runtime_states
self.allocator = StateAllocator(num_available, offset=num_reserved)
```

**「运行时上限被夹在 0 与可用数之间」**——**用户配的再离谱也不能超过实际可用量**。**这是「配置值要跟物理约束取交集」的典型**。

**「`offset=num_reserved` 让分配器跳过预留区」**——**预留的槽位不进空闲表**。

**两个集合区分两种状态的所有权**：

```python
self._runtime_state_refs: dict[int, int] = {}
self._checkpoint_states: set[int] = set()
```

**运行时状态用「字典存引用计数」，检查点状态用「集合」**——**因为运行时状态可能被多方引用（`retain_state`），而检查点状态不需要**。

**「引用计数」的必要性在注释里说得很清楚**：

```python
# A dispatched checkpoint copy can outlive its source sequence.
self._runtime_state_refs: dict[int, int] = {}
```

**「派发出去的检查点副本可能比源序列活得更久」**——**所以源序列结束时不能直接释放槽位，要等副本也结束**。

**`retain_state` 与 `free_state` 是配对的**：

```python
def retain_state(self, state_id: int):
    """Keep a runtime source allocated until its checkpoint copy finishes."""
    self._runtime_state_refs[int(state_id)] += 1

def free_state(self, state_id: int):
    state_id = int(state_id)
    if state_id not in self._runtime_state_refs:
        raise RuntimeError(f'State {state_id} is not a runtime state.')
    self._runtime_state_refs[state_id] -= 1
    if self._runtime_state_refs[state_id] == 0:
        del self._runtime_state_refs[state_id]
        self.allocator.free(state_id)
```

**「引用归零才真正归还槽位」**——**这是引用计数的标准语义**。

**「不是运行时状态就报错」**——**防止把检查点状态误当运行时状态释放**。**两类状态的所有权是分开的，混用会双重释放**。

**「运行时可用数」的计算要同时受两个约束**：

```python
def get_num_free_runtime(self):
    """Get slots still available under the runtime-state cap."""
    free_runtime_capacity = self.num_runtime_states - len(self._runtime_state_refs)
    return max(0, min(free_runtime_capacity, self.allocator.get_num_free())))
```

**「取两者的较小值」**——**既要没超过运行时上限，也要池子里真有空闲**。**「两个约束取交集」是容量计算的标准做法**。

**`build_state_manager` 是「选一个状态管理者」**：

```python
def build_state_manager(cache_config: CacheConfig) -> StateManager | SSMStateManager:
    """Select one state owner before allocation; never instantiate both pools."""
    if cache_config.compact_state_capacity is not None:
        return SSMStateManager(cache_config.compact_state_capacity)
```

**docstring 写「never instantiate both pools」**——**只造一个**。**「紧凑状态」用另一套 `SSMStateManager`**。

**注释解释了「预留一行给系统用」与「存储快照单独分配」**：

```python
# state is different from block, we always reserve one state for system use
num_reserved = 1
num_state_caches = cache_config.num_state_caches
if num_state_caches is None:
    num_state_caches = num_reserved
else:
    # Store snapshots have a separate allocator over the tail of the same
    # registered pool. Neither runtime nor trie checkpoints may reuse them.
    num_state_caches -= cache_config.num_store_state_caches
```

**「状态与块不同，我们总是为系统用途预留一个状态」**——**「总是预留一个」是防御性设计**：**给系统级操作（心跳、健康检查、内部任务）留一个不会被别人占走的槽位**。

**「存储快照有独立的分配器，占用同一个已注册池的尾部；运行时与 trie 检查点都不得复用它们」**——**三类状态在同一个池子里有明确的分区**。

**最后一段注释解释了 `num_runtime_states` 的最终算法**：

> Rows left after reserved rows and explicit checkpoint budget are runtime rows. With ExecutorBase's default sizing this gives max_batches plus one spare runtime row.

**「剩下的行是运行时行；在默认配置下等于 max_batches 加一行余量」**。**「多留一行余量」是防止边界情况耗尽**。

## 关键取舍

**源码事实：** `StateAllocator` 用 numpy 数组 `_free_states` + `_free_count` 实现栈式分配；`allocate()` 在无空闲时抛 `RuntimeError('No free states.')`；`free()` 在全部空闲时抛 `RuntimeError('All states are free.')`；`offset` 让分配器跳过预留区。

**源码事实：** `StateManager` 的 docstring 写「Runtime sequence states have a configurable capacity cap so a large prefix checkpoint budget cannot starve active requests. Checkpoint states borrow from the same allocator and are evicted by BlockTrie when runtime slots need to be recovered.」

**源码事实：** `_runtime_state_refs: dict[int, int]`（引用计数）与 `_checkpoint_states: set[int]` 两套所有权；注释写「A dispatched checkpoint copy can outlive its source sequence.」

**源码事实：** `retain_state` 引用加一；`free_state` 引用减一，归零时 `del` 并 `allocator.free`；状态不在 `_runtime_state_refs` 中则抛 `RuntimeError(f'State {state_id} is not a runtime state.')`。

**源码事实：** `get_num_free_runtime()` 取 `min(num_runtime_states - len(_runtime_state_refs), allocator.get_num_free())`；构造函数里 `num_runtime_states = max(0, min(num_runtime_states, num_available))`。

**源码事实：** `build_state_manager` 的 docstring 写「Select one state owner before allocation; never instantiate both pools」；`compact_state_capacity` 非空时返回 `SSMStateManager`；否则 `num_reserved = 1`（注释「we always reserve one state for system use」），`num_state_caches -= cache_config.num_store_state_caches`（注释「Store snapshots have a separate allocator over the tail of the same registered pool」），最终 `num_runtime_states = num_state_caches - num_reserved - cache_config.prefix_cache_state_budget`。

**架构推论：** 「共用池子 + 运行时上限」是**「效率与保障」的经典折中**。**分成两个池子最简单，但总容量利用率低（一个池子满另一个还有空）**；**完全共用则会出现「前缀检查点占满 → 新请求进不来」**。**共用 + 上限是唯一既能高效又能保证活跃请求的组合**。

**架构推论：** 「引用计数解决『派发副本活得比源更久』」是**「异步系统中资源所有权的基本问题」**。**在同步系统里，源用完就可以释放；在异步系统里，必须等到所有派生引用都结束**。**这个模式在文件句柄、锁、事务连接上完全一样**。

**架构推论：** 「两类状态所有权分离 + 交叉释放报错」是**「把不变量编码进错误处理」**。**双重释放会导致槽位被分给两个持有者**——**这是最难查的一类 bug**。**用异常把它变成显式失败，是把「静默损坏」换成「快速失败」**。

**架构推论：** 「总是预留一个状态给系统用」体现**「核心路径之外要有兜底资源」**的运维思维。**系统级操作（健康检查、内部任务）如果与用户请求抢资源，可能一个都跑不了**。

对 agent 工程最直接的价值有五条。其一，**「共享池 + 专属上限」**：agent 的记忆缓存与活跃会话共享存储，但活跃会话要有专属配额。其二，**「引用计数处理派发副本」**：agent 的子 Agent 继承父上下文后，父会话结束了但子还在跑，**资源不能提前释放**。其三，**「交叉释放要报错」**：agent 的记忆槽位被两条路径释放时必须发现。其四，**「预留系统级资源」**：agent 的健康检查不该与用户会话抢资源。其五，**「容量计算取两个约束的交集」**：agent 的上下文并发上限与总存储上限要同时生效。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/paging/state_manager.py` | `StateManager` | 状态所有权管理器 |
| `lmdeploy/pytorch/paging/state_manager.py` | `StateAllocator` | 空闲槽位分配器（数组当栈） |
| `lmdeploy/pytorch/paging/state_manager.py` | `StateManager.retain_state` | 增加运行时状态引用计数 |
| `lmdeploy/pytorch/paging/state_manager.py` | `StateManager.free_state` | 引用归零才真正归还槽位 |
| `lmdeploy/pytorch/paging/state_manager.py` | `StateManager.allocate_checkpoint_state` | 分配冻结的前缀缓存检查点状态 |
| `lmdeploy/pytorch/paging/state_manager.py` | `StateManager.get_num_free_runtime` | 运行时可用数（两约束取交集） |
| `lmdeploy/pytorch/paging/state_manager.py` | `StateManager.get_num_free_checkpoint` | 检查点可用的原始空闲数 |
| `lmdeploy/pytorch/paging/state_manager.py` | `build_state_manager` | 选一个状态管理者并推导容量 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/paging/state_manager.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/paging/state_manager.py)
- [lmdeploy 文档：状态缓存配置](https://lmdeploy.readthedocs.io/en/latest/index.html)
- [Mamba 论文（arXiv:2312.00752）](https://arxiv.org/abs/2312.00752)

## 与主核 / AI 的关系

lmdeploy 的状态分配与主核（多模态数据库内核）在「**固定大小的槽位如何被多类持有者安全共享**」这个问题上有精确对应，而这恰恰是主核的 buffer pool 一直在处理的问题。

**「运行时状态 vs 检查点状态共用一个池子」对应主核的「脏页 vs 干净页共用 buffer pool」。** PostgreSQL 的 shared buffers 里，**干净页（已刷盘、可随时驱逐）与脏页（还没写盘、不能驱逐）住在同一个池子里**；lmdeploy 的运行时状态（活跃序列）与检查点状态（冻结的前缀）也是同一个池子。**两边的管理难点也一样：某一类可能把池子占满，让另一类进不来**。

**PostgreSQL 的解法是「记账」——`dirty` 计数与 `full_page_writes` 相关；更直接的对应是「检查点时把脏页刷盘」的驱逐压力传递。** **lmdeploy 的解法是「运行时上限」——`num_runtime_states` 是一道硬闸门**。**两种解法的共同点是「不能靠优先级，得靠配额」**。

**「引用计数处理派发副本活得比源更久」在数据库里对应「事务的 xid 引用计数」。** PostgreSQL 的 `xid`（事务 ID）有一个 `xmax` 与引用计数：**当一个后端的事务引用着某个 xid 时，那个 xid 不能被重用**。**这与「源序列结束但派生的检查点副本还在」是同一类问题：资源的生命周期由引用它的最长寿的那个决定**。**主核的 `xid` 注释里明确写着「xid 必须显式传参，不得藏进共享对象」——那正是为了让这类引用关系可追踪**。

**「交叉释放报错」在数据库里对应「xid 的非法重用检测」。** PostgreSQL 里 `TransactionIdSet` 与 `xid` 的分配会检测「这个 xid 是否还在被引用」，**重用活跃 xid 是绝对禁止的**。lmdeploy 的「不是运行时状态就报错」是同一类保护。**「把资源误释放给两个持有者」在数据库里会导致数据损坏，在推理里会导致状态串号——两者都是最严重的一类 bug**。

**「总是预留一个状态给系统用」对应 PostgreSQL 的「保留一些共享内存给超级用户与紧急操作」。** PostgreSQL 有 `superuser_reserved_connections`——**超管连接可以突破普通用户的连接上限**，正是为了「系统出问题时还能连进来救」。lmdeploy 的 `num_reserved = 1` 是同一种思路。**「给兜底路径留资源」是运维系统的共同纪律**。

**「两个约束取交集」对应 PostgreSQL 的「连接数上限受 max_connections 与 superuser_reserved_connections 双重约束」。** **「实际可用 = min(配置上限, 物理上限)」是容量计算的标准形态**。

**但有一处根本不同需要点明：数据库的槽位是「页」，推理的状态槽位是「有状态模型的隐状态」。** **PostgreSQL 的页内容是自描述的（页里有元数据，读出来就知道是什么）；Mamba 的状态槽位是纯粹的张量，必须由引擎自己维护其语义。** **这意味着推理引擎的「槽位管理」要多承担一层「语义正确性」的责任，而数据库可以把语义校验交给页头**。

对 agent 工程最直接的价值有五条。其一，**「共享池 + 专属上限」**：agent 的记忆缓存与活跃会话共享存储，但活跃会话要有专属配额。其二，**「引用计数处理派发副本」**：agent 的子 Agent 继承父上下文后，父会话结束了但子还在跑，资源不能提前释放。其三，**「交叉释放要报错」**：agent 的记忆槽位被两条路径释放时必须发现。其四，**「预留系统级资源」**：agent 的健康检查不该与用户会话抢资源。其五，**「容量计算取两个约束的交集」**：agent 的上下文并发上限与总存储上限要同时生效。
