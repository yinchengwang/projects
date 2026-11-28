---
project: sglang
feature: base-prefix-cache
title: 前缀缓存抽象与接口
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/mem_cache/base_prefix_cache.py
    symbols: [PrefixCacheTrait, MatchPrefixParams, InsertParams]
  - path: python/sglang/srt/mem_cache/base_prefix_cache.py
    symbols: [InsertResult, CacheRequestOutcome, CacheRequestHandle]
---

# 前缀缓存抽象与接口

## 一句话职责

定义「前缀缓存应该提供哪些能力」的契约——匹配、插入、释放、淘汰、锁定——让**不同形态的缓存实现**（基数树、分层缓存、统一缓存）能被上层调度器同样地调用。

## 机制是什么

sglang 的前缀缓存不是一种东西，而是**一族东西**：

- 纯 GPU 上的基数树（最简单）；
- GPU + CPU 分层（HiCache，冷数据卸到主机内存）；
- 统一缓存（把不同组件类型统一管理）；
- 面向 Mamba / SSM 这类**有状态**模型的不同变体。

**这些变体被上层调用的方式必须一致**，否则调度器就要写一堆 `if isinstance(cache, HiCache): ...`。所以需要一层抽象。

**但这里有个容易被低估的困难：不同变体的能力集是不一样的。**

一个纯 GPU 的基数树，插入就是插入，匹配就是匹配。**但带 CPU 分层的缓存，插入涉及「数据还在 GPU 上要先拷到主机」**；**有状态模型（Mamba）的缓存，插入还涉及「工作状态的复制（copy-on-write）」**。**如果接口只有一个 `insert()`，这些差异就必须塞进参数或者塞进返回值里。**

**第二个困难是「操作会失败，而且失败的方式不同」。** 插入可能因为「这个请求被中止了」而失败，匹配可能因为「缓存正在被重建」而暂时不可用。**这些不是异常**——异常会打断控制流，而缓存操作失败通常应该降级处理。

**第三个困难是「操作有生命周期」。** 一次插入不是一瞬间完成的：可能先「准备」（占好 GPU 槽位），再等一个异步拷贝，最后才「完成」。**这需要一个句柄来表示「这件事还在进行中」。**

## 怎么实现的

**`PrefixCacheTrait` 是一个 `Protocol` 而不是基类**：

```python
@runtime_checkable
class PrefixCacheTrait(Protocol):
    req_to_token_pool: ReqToTokenPool
    token_to_kv_pool_allocator: BaseTokenToKVPoolAllocator
    page_size: int
    logical_page_size: int
    disable: bool
```

**用 Protocol 意味着「结构化子类型」而不是「名义子类型」。** 任何类只要有这五个属性，就自动满足这个契约——**不需要继承、不需要注册**。**这是 Python 里最实用的多态手法之一**：它让「缓存实现」可以是完全无关的类，只要接口对得上。

**`@runtime_checkable` 让 `isinstance(cache, PrefixCacheTrait)` 可用**——但要注意，runtime_checkable 的 Protocol 只检查**属性存在**，不检查类型。**所以 isinstance 通过不代表 `page_size` 是 int。**

**注意 `page_size` 与 `logical_page_size` 是两个字段。** 一个是「物理页大小」（KV 在显存里怎么切），一个是「逻辑页大小」（对外暴露的粒度）。**两者不同时，说明物理布局与逻辑语义解耦**——比如硬件页是 16 token，但对外承诺 1 token 的复用粒度。

**`disable` 是契约的一部分，不是实现细节。** 这意味着**「关闭缓存」是所有实现都必须支持的状态**，上层不需要为「没开缓存」写分支。

**`MatchPrefixParams` 是「匹配」的参数包**：

```python
@dataclasses.dataclass
class MatchPrefixParams:
    key: RadixKey
    # Mamba specific
    cow_mamba: bool = False
    # With cow_mamba, take no working state slot: the copy is staged from
    # the matched state, and the slot is bound with the request's row.
    defer_cow_slot: bool = False
    req: Optional[Req] = None
```

**三个字段里两个是「Mamba specific」，一个字段是通用的。** 注释解释了 `cow_mamba` 与 `defer_cow_slot` 的配合：copy-on-write 时**不立即占用工作状态槽位**，因为拷贝是从「匹配到的状态」暂存的，槽位随后才与请求的行绑定。

**这暴露了抽象的一个真实代价：接口里会出现「某个实现专用的字段」。** `cow_mamba` 对纯 KV 缓存毫无意义、对 Mamba 缓存却是必需的。**通用接口 + 专用字段的组合，是「接口不完全通用」的折中**——比拆成两个完全不同的接口更实用，但**接口的语义变得依赖实现**。

**`InsertParams` 里的字段更能说明问题**：

```python
@dataclasses.dataclass
class InsertParams:
    key: Optional[RadixKey] = None
    value: Optional[torch.Tensor] = None
    # Mamba specific
    mamba_value: Optional[torch.Tensor] = None
    # Host-only checkpoint: hicache host-pool index. The radix node keeps this
    # and no GPU slot. Mutually exclusive with mamba_value.
    mamba_host_value: Optional[torch.Tensor] = None
    # GPU slot to copy into the host pool. Set by prepare; the copy itself
    # waits until the insert key is known, so a leaf that already has mamba
    # never pays the D2H.
    mamba_host_src: Optional[torch.Tensor] = None
```

**四个可选值字段，语义互斥。** 注释明确写了 `mamba_host_value` 与 `mamba_value` **mutually exclusive**。**「用可选字段表达互斥的多种模式」是这套接口的通病**——它把「模式选择」变成了「字段组合的合法性检查」，而这个检查得由每个实现自己记得做。

**`mamba_host_src` 的注释揭示了一个漂亮的性能细节**：

> Set by prepare; the copy itself waits until the insert key is known, so a leaf that already has mamba never pays the D2H.

**「拷贝等插入 key 确定后才发生」**——因为只有 key 确定了才知道这个节点是不是已经有 Mamba 状态了。**如果已有，就白拷一次。所以把拷贝推迟到 key 已知，能省掉整条 D2H 传输**（D2H 是主机与设备间的数据搬运，很贵）。**这是一个「因为信息晚到，所以动作晚做」的正确设计。**

**`CacheRequestHandle` 与 `CacheRequestOutcome` 处理「操作的生命周期与失败」**：

```python
@dataclasses.dataclass(frozen=True)
class CacheRequestHandle:
    rid: str
    attempt_id: int


class CacheRequestOutcome(Enum):
    SUCCESS = auto()
    ABORT = auto()
```

**句柄里有一个 `attempt_id`——这是「重试计数」而不是「请求 ID」。** 说明**同一个请求 id 可能有多次尝试**（比如第一次匹配失败后重试），所以需要一个区分「第几次尝试」的字段。**用 `(rid, attempt_id)` 而不是只用一个字符串，是为了让「句柄」能唯一标识一次具体尝试**。

**`outcome` 只有 SUCCESS 与 ABORT 两种**——**注意没有「失败」**。这说明**缓存操作不「失败」，只「完成」或「被中止」**。**这是一条重要的设计信号**：缓存是加速器，不是正确性依赖。**任何缓存操作的失败都不该让请求失败**（除非是显式的 abort）。**把「中止」与「失败」区分开，是因为「中止」是调用方的意图，而「失败」往往只是没命中。**

**`InsertResult` 里带着 `get_evicted_seqlen` / `set_evicted_seqlen` 这类「被驱逐序列长度」的方法**——**插入的副作用不只是「加了个节点」，还可能「挤掉了别人」**。调用方需要知道「有多少 token 被驱逐了」，才能更新自己的统计。**这是「操作结果要携带副作用信息」的典型例子**。

**接口里还有一批 `*_lock_ref` 相关的类型**：`IncLockRefResult` / `DecLockRefParams` / `DecLockRefResult` / `TreeLock` / `set_lock_uuid` / `get_lock_uuid`。**「加锁」与「减锁」是独立操作，有独立的结果类型**——因为**「锁定」是在告诉缓存「这部分别淘汰」**，它是缓存生命周期管理的一部分，而不是实现细节。

## 关键取舍

**源码事实：** `PrefixCacheTrait` 是 `@runtime_checkable` 的 `Protocol`（结构化子类型），声明 `req_to_token_pool` / `token_to_kv_pool_allocator` / `page_size` / `logical_page_size` / `disable` 五个属性。

**源码事实：** `page_size`（物理页）与 `logical_page_size`（逻辑页）是两个独立字段。

**源码事实：** `MatchPrefixParams` 含 `key`、`cow_mamba`、`defer_cow_slot`、`req`；`cow_mamba` 与 `defer_cow_slot` 注释标为「Mamba specific」。

**源码事实：** `InsertParams` 含 `key` / `value` / `mamba_value` / `mamba_host_value` / `mamba_host_src`；注释写 `mamba_host_value` 与 `mamba_value` **mutually exclusive**。

**源码事实：** `mamba_host_src` 的注释写「the copy itself waits until the insert key is known, so a leaf that already has mamba never pays the D2H」。

**源码事实：** `CacheRequestHandle` 是 frozen dataclass，字段 `rid` + `attempt_id`；`CacheRequestOutcome` 枚举只有 `SUCCESS` 与 `ABORT` 两种。

**源码事实：** `InsertResult` 侧有 `get_evicted_seqlen` / `set_evicted_seqlen` / `record_adopted_range` 等方法，插入结果携带被驱逐量等副作用信息。

**源码事实：** 另有 `IncLockRefResult` / `DecLockRefParams` / `DecLockRefResult` / `TreeLock` / `set_lock_uuid` / `get_lock_uuid` 等独立的加解锁类型与结果。

**架构推论：** 用 `Protocol` 而不是抽象基类，是「**不强制继承**」的选择。**缓存实现可以是完全无关的类**（甚至来自第三方包），只要属性对得上。**代价是「接口意图」没有地方可写**——Protocol 只能声明属性，不能提供默认实现，也不能在文档之外强制「这个属性该是什么语义」。

**架构推论：** `SUCCESS` / `ABORT` 两值枚举（而不是 SUCCESS / FAILED / NOT_FOUND）是**「缓存不是正确性依赖」这条原则的编码**。缓存没命中不是失败，只是没命中；操作没能完成也不是失败，可以降级。**唯一需要区分的「非成功」是「调用方明确不要了」**——那是意图，不是意外。

**架构推论：** 「用可选字段表达互斥模式」是接口演化的必然产物。**每加一种缓存形态，就多一组专用字段**。**替代方案是拆成多个接口（`KVCache` / `StateCache` / `HostCache`）或用 visitor**，但那会让调用方写类型分支。**这里选了「一个宽接口 + 约定互斥」**，代价是**互斥性靠注释与实现自觉维持，没有编译器保证**。

**架构推论：** 「拷贝等 key 确定后才做」是**延迟动作**的典型例子。它的收益（省一次 D2H）是局部的，但代价是**插入流程被拉长成一个多阶段状态机**（prepare → 等 key → 拷贝 → 完成）。**这类「为了省一次昂贵搬运而引入状态机」的交换，在存储系统里反复出现**。

**架构推论：** 句柄带 `attempt_id` 说明**「同一个逻辑请求可能有多次缓存尝试」**是常态。这与「缓存操作可能失败、失败后重试」是同一件事的两面。**用复合标识而非单标识，是把「重试语义」提升到类型层**。

对 agent 工程最直接的价值有五条。其一，**「缓存是加速器不是正确性依赖」**这条原则应当写进 agent 的记忆系统设计——**记忆写不进去不能让 agent 挂掉**。其二，**「结构化子类型」**：agent 的记忆后端可以有多种（内存 / 文件 / 向量库 / 远程），只要接口对得上就能替换。其三，**「互斥模式用可选字段表达」是接口演化的教训**：agent 的工具参数模型会不断增加变体，**最好一开始就用显式的判别联合，而不是可选字段堆叠**。其四，**「延迟昂贵动作直到信息齐备」**：agent 往远程记忆库写数据，也应该等「最终写什么」确定后再写。其五，**「操作要携带副作用信息」**：agent 的记忆写入要知道「挤掉了什么」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `PrefixCacheTrait` | 前缀缓存能力契约（Protocol） |
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `MatchPrefixParams` | 匹配参数包 |
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `InsertParams` | 插入参数包（多模式互斥） |
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `InsertResult` | 插入结果（携带被驱逐量） |
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `CacheRequestHandle` | 一次缓存尝试的句柄（rid + attempt_id） |
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `CacheRequestOutcome` | 结果枚举（SUCCESS / ABORT） |
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `BasePrefixCache` | 前缀缓存基类 |
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `TreeLock` | 树级锁定 |
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `IncLockRefResult` | 加锁结果 |
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `DecLockRefParams` | 解锁参数 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/mem_cache/base_prefix_cache.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/mem_cache/base_prefix_cache.py)
- [Python typing.Protocol 文档](https://docs.python.org/3/library/typing.html#typing.Protocol)
- [sglang 文档：RadixAttention 与前缀缓存](https://docs.sglang.ai/advanced_features/radix_attention.html)

## 与主核 / AI 的关系

sglang 的前缀缓存抽象与主核（多模态数据库内核）的缓存接口设计在动机上相通——**都要让多种缓存形态共存**——但主核的处境简单得多，因为它只有一种缓存（buffer pool）。**所以这一层抽象在 sglang 承担的责任，比主核对应的东西重得多。**

**「一族实现」是 sglang 独有的难题。** 主核的 buffer pool 没有变体，所以它的接口不需要区分「纯 GPU」与「GPU+CPU 分层」，也不需要为 Mamba 这类有状态模型预留字段。**sglang 需要，因为它的缓存要在「纯显存 / 显存+主机 / 显存+主机+远端」之间搬运数据，还要同时服务 KV 模型与 SSM 模型**。**接口的复杂度直接来自实现的多样性**。

**「缓存是加速器不是正确性依赖」这条原则，主核其实也是这么设计的**——buffer pool 未命中就去读磁盘，不会「失败」。**但 sglang 把它编码进了类型**（`CacheRequestOutcome` 只有 SUCCESS 与 ABORT，没有 FAILED），**主核没有类型层面的表达**。**类型化的收益是：调用方不会因为「缓存返回了失败」而写错误处理分支**——因为编译器告诉他不会发生。

**「互斥模式用可选字段表达」在主核里没有对应物，但主核的查询层有类似问题**：多模态查询要同时带「关系型条件」与「向量条件」，两者语义上互斥或组合，但主核用 pydantic 模型把它们表达成了**可选字段**（value_type 之类的判别字段）。**这与 sglang 的 `InsertParams` 是同一个模式**——**用可选字段 + 约定来表达模式，比用判别联合更省事，但丢了编译期检查**。

**「延迟昂贵动作直到信息齐备」在数据库里也有对应**：写 WAL 时要等事务的所有修改都确定（两阶段提交的第二阶段就是「等所有参与者都准备好再提交」）。**「等 key 确定才做 D2H」与「等所有参与者 prepare 完才 commit」是同一个模式**——**把不可逆的昂贵动作推迟到最后一个不确定因素消除之后**。

**「操作携带副作用信息」两边都需要，但形式不同。** 主核的 `INSERT` 会返回「插了几行」；sglang 的 `InsertResult` 返回「驱逐了多少 token」。**后者的特殊性在于「插入会挤掉别人」——这是缓存特有的**，数据库的插入不会挤掉已有数据。

对 agent 工程最直接的价值有五条。其一，**「缓存是加速器不是正确性依赖」应当写进 agent 的记忆系统设计**——记忆写失败不能让 agent 挂掉。其二，**「用 Protocol 而非基类」**：agent 的记忆后端可以有多种（内存 / 文件 / 向量库 / 远程），只要接口对得上就能替换。其三，**「互斥模式别用可选字段堆叠」是接口演化的教训**——agent 的工具参数模型会不断增加变体，**最好一开始就用显式判别联合**。其四，**「延迟昂贵动作直到信息齐备」**：agent 往远程记忆库写数据，应等「最终写什么」确定后再写。其五，**「操作要携带副作用信息」**：agent 的记忆写入要知道「挤掉了什么」。
