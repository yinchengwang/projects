---
project: sglang
feature: schedule-policy
title: 调度策略
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/managers/schedule_policy.py
    symbols: [SchedulePolicy, CacheAwarePolicy, CacheAgnosticPolicy]
  - path: python/sglang/srt/managers/schedule_policy.py
    symbols: [PrefillAdder, AddReqResult]
---

# 调度策略

## 一句话职责

`SchedulePolicy` 决定**等待队列按什么顺序被取**（九种策略，分「懂前缀缓存」与「不懂」两类，队列太长时自动降级成 FCFS）；`PrefillAdder` 决定**这一轮到底收哪些请求、每个请求 prefill 多长、要不要切成 chunk**（在 KV 预算与请求状态槽位之间做逐请求的收支）。

## 机制是什么

这两半是「排序」与「装填」，而它们的困境方向相反：

**排序的困境是「做一个好决策太贵」**。最长前缀匹配（LPM）要为队列里每个请求查一次 radix 树，队列一千个请求就是一千次匹配；而这只是「排序」——真正装填时还要再检查一次预算。于是有一个阈值：

```python
if (
    self.policy
    in (
        CacheAwarePolicy.LPM,
        CacheAwarePolicy.HRRN,
    )
    and len(waiting_queue) > WAITING_QUEUE_PREFIX_MATCH_MAX
):
    # Turn off the expensive prefix matching and sorting when the #queue is large.
    return CacheAgnosticPolicy.FCFS
return self.policy
```

**`WAITING_QUEUE_PREFIX_MATCH_MAX = 128`，超过就退化成 FCFS** ——这是一个「负载越高、策略越简单」的**反直觉但正确**的取舍：高负载时前缀匹配的收益被排队延迟淹没，而它的 CPU 开销正好在最不该花的时候花。

**装填的困境是「预算是一个会边装边变的量」**。每个请求要占三类资源：KV token 槽位、请求状态槽位（mamba/hybrid 模型）、host 缓存换入的带宽。而装一个请求会改变剩下多少：

```python
def rem_total_tokens(self):
    return self.memory_budget.remaining_total

@property
def cur_rem_tokens(self):
    return self.memory_budget.remaining_current
```

**于是「能不能装」不是一个谓词，而是一个需要按顺序试的过程**——试到某个请求装不下为止，而「装不下」有三种不同后果（见 `AddReqResult`）。

## 怎么实现的

**九种策略分成两个 `Enum`，而分开的原因写在 docstring 里。**

```python
class CacheAwarePolicy(Enum):
    """Scheduling policies that are aware of the tree cache."""

    LPM = "lpm"  # longest prefix match
    DFS_WEIGHT = "dfs-weight"  # depth-first search weighting
    HRRN = "hrrn"  # highest response ratio next, token-based aging
    SHORTEST_PREFILL_FIRST = "shortest-prefill-first"
    UNIBOOST = "uniboost"  # tail-aware admission boosting (UniBoost)


class CacheAgnosticPolicy(Enum):
    """Scheduling policies that are not aware of the tree cache."""

    FCFS = "fcfs"  # first come first serve
    LOF = "lof"  # longest output first
    RANDOM = "random"
    ROUTING_KEY = "routing-key"  # prioritize by routing key frequency in running batch
```

**四处：**

1. **两个 `Enum` 而不是一个加一个布尔字段** ——于是 `isinstance(policy, CacheAwarePolicy)` 就是「要不要做前缀匹配」的判据。**类型即行为，不需要额外的标志位。**
2. **`SchedulePolicy.Policy = Union[CacheAwarePolicy, CacheAgnosticPolicy]`** ——一个类属性承载联合类型。**注意它是**类型别名**而不是运行时的基类**，所以两个 Enum 之间没有继承关系。
3. **五个懂缓存 + 四个不懂** ——不懂的四类里 `ROUTING_KEY` 是唯一**要看运行批**的（注释「prioritize by routing key frequency in running batch」），于是它是唯一需要 `running_batch` 参数的。
4. **字符串值都是 kebab-case**（`dfs-weight` / `shortest-prefill-first` / `routing-key`），与命令行参数同形。**于是「配置值」与「枚举值」是同一个字符串**，不需要映射表。

**策略的合法性校验不是「查表」，而是「尝试构造再回退」。**

```python
def _validate_and_adjust_policy(self, policy: str, tree_cache: BasePrefixCache) -> Policy:
    """
    Validates the policy and adjusts it if necessary based on tree cache settings.
    """
    try:
        policy_enum = CacheAwarePolicy(policy)
        if tree_cache.disable:
            if policy_enum == CacheAwarePolicy.UNIBOOST:
                # UniBoost still works without a prefix cache: every
                # prompt token counts as uncached work.
                return policy_enum
            if policy_enum == CacheAwarePolicy.SHORTEST_PREFILL_FIRST:
                raise ValueError(
                    "Experimental shortest-prefill-first requires prefix caching"
                )
            # If tree_cache is disabled, using CacheAgnosticPolicy policy
            return CacheAgnosticPolicy.FCFS
        return policy_enum
    except ValueError:
        try:
            return CacheAgnosticPolicy(policy)
        except ValueError:
            raise ValueError(f"Unknown schedule_policy: {policy=}")
```

**五处：**

1. **「先按缓存相关解析，失败再按缓存无关解析」** ——因为两个 Enum 的取值不重叠，所以这个顺序是安全的。**但它依赖「两个 Enum 没有相同的字符串值」这条隐含约束，代码没有断言。**
2. **`tree_cache.disable` 时的三种处理** ——`UNIBOOST` 放行（注释解释了原因）、`SHORTEST_PREFILL_FIRST` 抛错（「requires prefix caching」）、其余静默降级成 `FCFS`。
3. **「静默降级成 FCFS」是一个有争议的选择** ——用户显式配了 `lpm`，但因为缓存关了就被换成 `fcfs`，**只有注释，没有日志**。**这是一个可观测性缺口**：跑起来像是 LPM 生效了，其实是 FCFS。
4. **`SHORTEST_PREFILL_FIRST` 抛错而其它降级** ——**因为它的语义完全依赖缓存命中量**（见 `_shortest_prefill_work`），降级会让它变成「最短 prompt 优先」这个完全不同的东西。
5. **最外层 `except ValueError` 把两个 Enum 的解析失败合成一条错误消息** ——于是「拼错策略名」得到一个清晰的 `Unknown schedule_policy`，而不是 Python 的枚举错误。

**构造期还有三条「参数之间的一致性」校验，它们都 `raise`。**

```python
if not math.isfinite(shortest_prefill_aging_factor) or (shortest_prefill_aging_factor < 0):
    raise ValueError(f"shortest_prefill_aging_factor must be finite and >= 0, got {shortest_prefill_aging_factor}")
if (shortest_prefill_aging_factor and self.policy != CacheAwarePolicy.SHORTEST_PREFILL_FIRST):
    raise ValueError("shortest_prefill_aging_factor requires schedule_policy=shortest-prefill-first")
...
if self.policy == CacheAwarePolicy.UNIBOOST:
    self._init_uniboost(enable_uniboost_gamma_ada, uniboost_step_clock)
elif enable_uniboost_gamma_ada:
    raise ValueError("enable_uniboost_gamma_ada requires schedule_policy=uniboost")
```

**三处：**

1. **`math.isfinite` + 上界判断一起做** ——`NaN` 与 `inf` 都能通过 `< 0` 的比较（`nan < 0` 为假），所以必须单独查 `isfinite`。**这是一个容易漏的检查**，而它在这里做了。
2. **「策略相关的参数配给了别的策略」直接报错** ——`shortest_prefill_aging_factor` 只对 `shortest-prefill-first` 有意义、`enable_uniboost_gamma_ada` 只对 `uniboost` 有意义。**这是「配置项之间的耦合在启动期暴露」的标准做法**（对比 i02 里另一个项目的 `NEW_USER_DEFAULT_MODEL_LIST` 把校验放在 `@property` 里）。
3. **顺序是「先校验通用参数，再做策略专属初始化」** ——于是 `_init_uniboost` 里的二次校验（gamma/alpha 必须 finite 且 > 0）只会在策略真是 uniboost 时跑。

**`calc_priority` 是排序的唯一入口，而它的返回类型是「排好序的列表」而不是原地排序。**

```python
def calc_priority(self, waiting, running_batch=None, processed_tokens=0,
                  bootstrap_queue=(), chunked_req=None) -> List[Req]:
    """The waiting requests in the order the policy admits them."""
    waiting_queue = list(waiting)
```

**三处：**

1. **`waiting_queue = list(waiting)` 先物化** ——于是入参可以是任何 `Iterable`，而内部可以随便排序。**这也意味着每次调用都分配一个新列表**（队列上千时是真实开销）。
2. **`bootstrap_queue` 默认空元组** ——它是 disaggregation prefill 的「引导队列」，只在那个模式下非空。
3. **`chunked_req` 只被 `shortest-prefill-first` 用** ——因为那条路径要考虑「正在进行的 chunk」对工作量的影响。

**「有界 LPM」是这一页最复杂的机制，它的动机是「大队列下的 LPM 太贵」。**

```python
if self._bounded_active or (
    len(waiting_queue) > WAITING_QUEUE_PREFIX_MATCH_MAX
    and self._bounded_lpm_enabled
    and self.policy == CacheAwarePolicy.LPM
):
    ...
    if not self._bounded_members:
        self._bounded_members = self._bounded_next_members
        self._bounded_next_members = []
        self._bounded_next_selected = False
        if not self._bounded_members:
            self._bounded_members = (
                waiting_queue[:BOUNDED_LPM_WINDOW_SIZE]
                if len(waiting_queue) > WAITING_QUEUE_PREFIX_MATCH_MAX
                and self._should_start_bounded_batch(waiting_queue)
                else []
            )
    # Finish committed batches even after the queue drops below 128.
    self._bounded_active = bool(self._bounded_members)
```

**五处：**

1. **两个条件用 `or` 连起来**：要么已经在有界模式（`_bounded_active`），要么「队列超阈值 + 开关打开 + 策略是 LPM」。**第二个条件里三个都必须成立，于是「已经在跑的有界批」不会因为队列缩短而中断**（注释：Finish committed batches even after the queue drops below 128）。
2. **`BOUNDED_LPM_WINDOW_SIZE = 64`** ——有界批只从队头取 64 个。**于是 LPM 的匹配范围从「整个队列」缩到「64 个」。**
3. **`_bounded_next_members` 是「下一批的预选」** ——`_bounded_members` 空了就把预选的顶上来。**这是一个两代轮换的结构**：当前批与下一批。
4. **`_should_start_bounded_batch` 是一个「竞争机会」判定**，而它自己有一段注释解释了为什么要按调用次数而不是时钟：

```python
# Ranks sharing a queue execute the same eligible scheduling passes.
# Wall-clock deadlines can disagree across TP ranks and split admission.
self._lpm_gate_calls += 1
if (self._lpm_gate_calls - 1) % RECHECK_PASSES:
    return False
```

**「TP 各 rank 共享一个队列，必须做同样的判定」** ——而 `time.monotonic()` 在不同 rank 上会有微小差异，足以让一个 rank 决定启用、另一个不启用，于是**各 rank 排出不同的批 → 集合通信挂死**。**用「第几次调用」做闸门是分布式确定性的经典手法。**

5. **`_should_start_bounded_batch` 还有一串「fail closed」的条件** ——

```python
# Fail closed for cache modes not represented in the observation study.
if type(cache) not in (RadixCache, UnifiedRadixCache):
    return False
if (cache.disable or self.enable_hierarchical_cache
        or cache.cache_controller is not None
        or getattr(cache, "is_swa_enabled", False)
        or getattr(cache, "is_mamba_enabled", False)
        or getattr(cache, "enable_session_radix_cache", False)):
    return False
```

**「not represented in the observation study」** ——即「这个优化只在被测量过的缓存形态下启用」。**`type(cache) not in (...)` 是精确类型比较而不是 `isinstance`**，于是任何子类都被排除。**这是一个「只在已知安全的情形下开启优化」的正确姿态**，而它把「不确定性」变成了「不用」。

**`_compute_prefix_matches` 同时做三件事：算命中、找「同前缀组」、把重复的降优先级。**

```python
def _compute_prefix_matches(self, waiting_queue: List[Req], policy: CacheAwarePolicy) -> Set[int]:
    temporary_deprioritized: Set[int] = set()
    self.waiting_queue_radix_tree.reset()

    # In-batch prefix caching: of the requests with almost nothing cached that
    # share a prefix, only one runs, so the shared prefix is computed once.
    candidates = []
    for r in waiting_queue:
        prefix_ids = r.origin_input_ids + r.output_ids
        match_kv_cache(r, self.tree_cache, prefix_ids)
        if r.prefix_len <= IN_BATCH_PREFIX_CACHING_CHECK_THRESHOLD:
            # Only the first DEPRIORITIZE_THRESHOLD tokens can decide a match.
            key_ids = prefix_ids[:IN_BATCH_PREFIX_CACHING_DEPRIORITIZE_THRESHOLD]
            candidates.append((r, key_ids))
```

**五处：**

1. **`match_kv_cache` 对每个请求更新 `r.prefix_len`** ——于是这一步**有副作用**：排序本身会改变每个请求的缓存命中信息。**这是「排序依赖匹配结果」的必然代价。**
2. **`waiting_queue_radix_tree` 是一个**模拟的 radix 树**（`RadixCache.create_simulated()`）** ——**它不占 KV，只用来在等待队列内部找「谁和谁共享前缀」。**
3. **`IN_BATCH_PREFIX_CACHING_CHECK_THRESHOLD`** ——只有「几乎没命中缓存」的请求才参与这个判定（`r.prefix_len <= threshold`）。**因为已经有大量命中的请求本来就会先跑，不需要再降优先级。**
4. **只看前 `DEPRIORITIZE_THRESHOLD` 个 token 决定是否同组** ——注释「Only the first DEPRIORITIZE_THRESHOLD tokens can decide a match」。**限定前缀长度让「同组」的判定廉价。**
5. **组内谁先跑，由策略决定** ——

```python
if policy == CacheAwarePolicy.SHORTEST_PREFILL_FIRST:
    # The first of a shared-prefix group runs: make it the shortest, or a
    # short request waits behind a long one that SPF defers.
    candidates.sort(key=lambda c: self._shortest_prefill_work(c[0]))
elif policy == CacheAwarePolicy.UNIBOOST:
    # Likewise, the group's leader is its highest-priority member.
    candidates.sort(key=lambda c: self._uniboost_phi(c[0], self._shortest_prefill_work(c[0])))
```

**「组的首领由策略选」** ——`shortest-prefill-first` 选最短的（否则短请求会排在一个被推迟的长请求后面）、`uniboost` 选 phi 最高的。**这是一处策略与机制的耦合点：降优先级必须与排序顺序一致，否则会把「本该先跑的那个」降掉。**

**而「降优先级」的机制是「返回一个集合」，真正的降级发生在各个排序函数里。**

```python
@staticmethod
def _sort_by_longest_prefix(waiting_queue: List[Req], temporary_deprioritized: Set[int]) -> None:
    """Sorts the waiting queue based on the longest prefix match."""
    waiting_queue.sort(
        key=lambda r: (
            -r.num_matched_prefix_tokens
            if r.rid not in temporary_deprioritized
            else float("inf")
        )
    )
```

**三处：**

1. **`float("inf")` 把降级的请求推到队尾** ——用「无穷大的键」而不是「先分成两个列表再拼」。**代码简洁，但代价是 `inf` 与 `-x` 之间要小心符号方向。**
2. **`-r.num_matched_prefix_tokens`（命中越多越靠前）** ——降级项用正的 `inf`。**两者在同一个 key 里比较，符号一致（都是「越小越先」）。**
3. **排序后 `temporary_deprioritized` 被丢弃** ——它是「本轮有效」的临时集合。**注意 `waiting_queue_radix_tree` 每轮 `reset()`，所以降级不会跨轮累积。**

**`HRRN` 的 docstring 是这一页最完整的「算法 + 契约」说明。**

```python
"""Highest Response Ratio Next, with token-based aging.

Equivalence with classic HRRN when throughput is constant:
    ratio = 1 + wait_sec / est_prefill_time
          = 1 + (processed_tokens - arrival_processed_tokens) / uncached

Caller (Scheduler) contract:
  - Maintain a monotonically increasing counter of prefill tokens processed so far
    (accumulate batch.extend_num_tokens per forward). Pass it in as `processed_tokens`.
  - Snapshot `req.arrival_processed_tokens = counter` when the req enters waiting_queue
    (move_bootstrapped for disagg prefill, _add_request_to_queue for unified).

Call sites that omit `processed_tokens` (dllm, disagg decode)
degrade to rid-lexicographic order; those queues carry no prefill work.
"""
```

**四处：**

1. **把「墙钟时间」换成「已处理 token 数」** ——因为 token 数在分布式里是确定的，而时间不是（与有界 LPM 闸门同一个动机）。
2. **契约写明了调用方必须维护两件事**（单调计数器 + 到达时的快照）。**这是一份真正的接口文档：它说了「我依赖你做什么」。**
3. **「调用方省略 `processed_tokens` 时退化成 rid 字典序」** ——**这是一个静默的行为降级**，而 docstring 用「those queues carry no prefill work」解释了它无关紧要。
4. **`ratio = 1 + waited/uncached`** ——于是「等得久」与「活少」都会提高优先级，**这正是 HRRN 的语义：它老化，所以不会饿死长请求。**

**而 `_key` 的实现把「三种情形」编成三种键值。**

```python
def _key(r: Req):
    rid = r.rid
    if rid in temporary_deprioritized:
        return (float("inf"), rid)
    uncached = SchedulePolicy._uncached_len(r)
    if uncached <= 0:
        # No prefill work; drain immediately.
        return (-float("inf"), rid)
    waited_tokens = max(0, processed_tokens - r.arrival_processed_tokens)
    ratio_delta = waited_tokens / uncached
    return (-ratio_delta, rid)
```

**四处：**

1. **三种键值：降级 → `+inf`、无活 → `-inf`、有活 → `-ratio_delta`** ——**用 `±inf` 表示两个极端，而不是靠额外的排序层次。**
2. **「无活」优先于一切** ——注释「No prefill work; drain immediately」。**这是正确的：一个已经命中全部缓存的请求应当立刻放行，它不消耗 prefill 预算。**
3. **`rid` 作为第二键** ——于是同等优先级时按 `rid` 字典序，**保证确定性**（同样是为了多 rank 一致）。
4. **`max(0, ...)` 防止负数** ——若 `arrival_processed_tokens` 比当前计数器还大（理论上不该发生），`waited_tokens` 会是负的，比值也就没有意义。

**`_uncached_len` 的口径是「所有缓存层都算命中」。**

```python
@staticmethod
def _uncached_len(r: Req) -> int:
    """Number of tokens that must actually be prefilled for this req
    (all cache levels — device + host via hicache — counted as cached)."""
    return max(0, len(r.origin_input_ids) - r.num_matched_prefix_tokens)
```

**三处：**

1. **只算 `origin_input_ids`，不含 `output_ids`** ——因为这是「prefill 工作量」，输出 token 不需要 prefill。**注意 `_compute_prefix_matches` 里用的是 `origin_input_ids + output_ids`（那是为了找前缀共享，口径不同）。**
2. **`max(0, ...)`** ——因为 `num_matched_prefix_tokens` 理论上不会超，但防御性兜底。
3. **「device + host 都算命中」** ——于是 hicache 的命中也被当作「不用重算」，**但 host 命中仍然要 H2D 传输**（见 `PrefillAdder` 里的 load-back 预算）。**排序阶段与装填阶段对「命中」的定义不一致，这是有意为之。**

**`_sort_by_dfs_weight` 只有三行，但它委托给缓存做拓扑序。**

```python
@staticmethod
def _sort_by_dfs_weight(waiting_queue: List[Req], tree_cache: BasePrefixCache) -> None:
    """Sorts the waiting queue based on a depth-first search weighting."""
    order = tree_cache.dfs_weight_order([req.last_node for req in waiting_queue])
    waiting_queue[:] = [waiting_queue[index] for index in order]
```

**三处：**

1. **`waiting_queue[:] = [...]` 原地替换** ——因为函数签名要求原地排序（其它排序函数都是 `sort`），而这里是「按外部给的顺序重排」。**`[:]=` 保持列表对象身份不变**（其它持有该列表引用的地方仍能看到新顺序）。
2. **把「策略」交给缓存实现** ——`dfs_weight_order` 是缓存的方法。**这是「策略与数据结构耦合最深」的一种策略**：它需要整棵树的信息。
3. **`last_node` 是请求在 radix 树里的位置** ——于是「DFS 序」意味着「尽量把同一分支上的请求排在一起」，**从而复用父节点的 KV。**

**`_sort_by_priority_and_fcfs` 与 `_sort_by_longest_output` 都用 `priority_sign` 处理「低值优先 / 高值优先」。**

```python
@staticmethod
def _sort_by_priority_and_fcfs(waiting_queue: List[Req], priority_sign: int) -> None:
    """Sorts the waiting queue based on the request priority then received titmestamp."""
    waiting_queue.sort(
        key=lambda x: (
            x.priority * priority_sign,
            x.time_stats.wait_queue_entry_time,
        )
    )
```

```python
self.priority_sign = 1 if schedule_low_priority_values_first else -1
```

**四处：**

1. **`priority_sign` 只在构造时算一次** ——`1` 表示「小值优先」，`-1` 表示「大值优先」。**用乘法翻转方向而不是写两个分支。**
2. **第二键是「入队时刻」** ——于是同优先级的请求 FCFS。**这是「优先级 + 公平」的组合：优先级不饿死，同级不插队。**
3. **docstring 里 `titmestamp` 是拼错的**（应为 timestamp）。**一个无害但会误导的拼写错误。**
4. **这条策略需要「用户显式传了 priority」才有意义** ——所以在 `calc_priority` 里它被 `if self.enable_priority_scheduling` 保护，否则走「纯 FCFS」（`pass` 分支）。**注意那个分支是 `pass`，因为 `waiting_queue` 的顺序已经是入队序。**

**`_sort_by_longest_output` 在开优先级调度时也要先按优先级。

```python
if enable_priority_scheduling:
    waiting_queue.sort(
        key=lambda x: (
            x.priority * priority_sign,
            -x.sampling_params.max_new_tokens,
        )
    )
else:
    waiting_queue.sort(key=lambda x: -x.sampling_params.max_new_tokens)
```

**三处：**

1. **优先级永远排在第一键** ——于是「优先级」在所有策略里都是最高的排序维度（除了那几种完全不看优先级的）。
2. **`-max_new_tokens` 实现「最长输出优先」** ——因为 `sort` 是升序。
3. **两个分支重复了「-max_new_tokens」** ——**若加第三键就要改两处**，这是一个小重复。

**`AddReqResult` 的四值里，最后一个是「不可调度」——它与「没 token 了」是两回事。**

```python
class AddReqResult(Enum):
    CONTINUE = auto()  # Continue to add requests
    NO_TOKEN = auto()  # No token left
    OTHER = auto()  # Other reasons to stop adding requests
    # No memory comes back for a request no chunk of which fits now
    # (`PrefillBudget.unschedulable`): it is aborted, not queued.
    UNSCHEDULABLE = auto()
```

**四处：**

1. **`NO_TOKEN` 表示「等内存会好转」** ——于是请求留在队列里等下一轮。
2. **`UNSCHEDULABLE` 表示「再等也不会好转」** ——注释：`PrefillBudget.unschedulable` 时**请求被 abort 而不是排队**。**这是本页最重要的语义区分：等待 vs 放弃。**
3. **`OTHER` 是「其它原因停下」** ——比如到达 `max_prefill_bs` 或 `prefill_max_requests`。**它是一个兜底值，代价是「具体原因不可区分」。**
4. **`CONTINUE` 是唯一「可以继续装」的值** ——注意它其实不会被 `add_one_req` 返回（成功时装填继续，由调用方决定）。**这个值更多是给别的调用路径用的。**

**`_refused` 把「预算拒绝」翻译成这两种结果之一。**

```python
def _refused(self) -> AddReqResult:
    """A request the memory budget refused: it waits for memory, or is
    unschedulable when nothing will give memory back."""
    if self.memory_budget.unschedulable:
        return AddReqResult.UNSCHEDULABLE
    return AddReqResult.NO_TOKEN
```

**`unschedulable` 的判据由 `memory_budget` 给出** ——即「即使所有可驱逐的 KV 都还回来，这个请求也装不下」。**这个判断必须由预算模块做，因为它知道总容量与当前占用。**

**`_PrefillAdmission` 是「选形」的结果，而它是 `frozen` 的。**

```python
@dataclass(frozen=True, slots=True)
class _PrefillAdmission:
    prefix_len: int
    extend_len: int
    max_new_tokens: int
    is_chunked: bool
    replay_len: int
    # The chunk limit the memory budget priced the request at: its shape
    # check, load-back and commitment price the same chunk.
    chunk_limit: Optional[int] = None
```

**四处：**

1. **「选形」与「提交」被拆成两个方法**（`_select_prefill_admission` / `_commit_prefill_admission`），中间夹着 load-back 与 tile 预算检查。**于是「选中」不等于「生效」。**
2. **`chunk_limit` 的注释说明了为什么它要被带出来** ——「its shape check, load-back and commitment price the same chunk」。**三次定价必须用同一个 limit，否则会出现「检查时说装得下、提交时说装不下」。**
3. **`replay_len`** ——重放长度（speculative decoding 或 chunked 续跑时要重算的行）。
4. **`frozen` + `slots`** ——不可变值对象，且省内存。**它是短生命周期的返回值，用 dataclass 而不是元组是为了可读。**

**`_select_prefill_admission` 的顺序里有一处「用原始长度而不是页对齐长度」的判断。**

```python
prefix_len = req.prefix_len + host_hit_length
extend_len = len(req.full_untruncated_fill_ids) - prefix_len
input_tokens = self.ceil_paged_tokens(extend_len)
# Whether the request fits whole. Against the raw length under
# exact-chunk-fill, so a request whose ceiled length would spill is
# not needlessly split into a second chunk.
chunk_fit_tokens = extend_len if self.exact_chunk_fill else input_tokens
replay_len = self._replay_len(req, prefix_len)
chunk_limit = self.rem_chunk_tokens
if chunk_limit is not None and replay_len:
    # The replay rows share the chunk with the extend.
    chunk_limit -= replay_len
    if chunk_limit <= 0:
        return AddReqResult.OTHER
```

**五处：**

1. **`full_untruncated_fill_ids`** ——用**未被截断**的填充序列算长度。**因为「截断」是本函数要决定的事，不能用结果去算输入。**
2. **`exact_chunk_fill` 下用原始长度判断「是否装得下」** ——注释解释了原因：用页对齐后的长度会让「刚好装满但向上取整就溢出」的请求被不必要地切成两块。**这是一个「用什么口径判断装得下」的细节，而它直接影响是否产生 chunk。**
3. **`replay_len` 先扣 chunk 预算** ——注释「The replay rows share the chunk with the extend」。**于是「重放」与「新算」抢同一个 chunk 预算。**
4. **`chunk_limit <= 0` 时 `OTHER`** ——扣完不够就放弃这个请求（而不是切一个空 chunk）。
5. **`chunk_align=truncation_align_size` 的注释点出了不变量**：「The cut below lands on this alignment: no admitted limit is below it, so a request is never cut to an empty chunk.」**即「预算模块只会返回 ≥ 对齐粒度的 limit」，于是下面的裁剪不会裁成 0。**

**而切 chunk 的两条路径确实不同（`exact_chunk_fill` 与否）。**

```python
if self.exact_chunk_fill:
    # Take the remainder verbatim so the batch hits exactly
    # chunked_prefill_size. `chunk_fit_tokens > chunk_tokens_limit`
    # here, so this never runs past the end of the prompt. Uses the
    # limit rather than rem_chunk_tokens so an SWA-capped chunk stays capped.
    extend_len = chunk_tokens_limit
    if truncation_align_size is not None:
        extend_len = extend_len // truncation_align_size * truncation_align_size
else:
    extend_len = chunk_tokens_limit // self.page_size * self.page_size
    if truncation_align_size is not None:
        extend_len = extend_len // truncation_align_size * truncation_align_size
    end = (prefix_len + extend_len) // self.page_size * self.page_size
    extend_len = end - prefix_len
if extend_len <= 0:
    return AddReqResult.OTHER
is_chunked = True
max_new_tokens = 0
tile_tokens = extend_len
```

**五处：**

1. **`exact_chunk_fill` 直接用 limit**（再对齐一次）——**目标是「让批恰好装满 `chunked_prefill_size`」**，所以不做页对齐的向下取整。
2. **`limit` 是 `chunk_tokens_limit`（预算模块给出的）而不是 `rem_chunk_tokens`（配置的）** ——注释说明了原因：「so an SWA-capped chunk stays capped」。**即经过 SWA 或其他约束压缩后的 limit 才是真上限。**
3. **否则走「页对齐 + 让 `prefix_len + extend_len` 落在页边界」** ——

```python
end = (prefix_len + extend_len) // self.page_size * self.page_size
extend_len = end - prefix_len
```

**这一步把「chunk 结束位置」对齐到页边界，而不是把「长度」对齐。** 因为 KV 是按页分配的，**只有结束位置对齐才能少占一页。**
4. **`extend_len <= 0` 时 `OTHER`** ——对齐后可能归零（`prefix_len` 不在页边界时尤其容易），此时放弃。
5. **`is_chunked = True` 且 `max_new_tokens = 0`** ——**被切成 chunk 的请求这一轮只做 prefill，不生成任何 token。**

**`add_one_req` 的十一层检查，每一层对应一种「装不下的原因」。**

```python
def add_one_req(self, req: Req, has_chunked_req: bool, truncation_align_size: Optional[int]):
    if (x := self.prefill_max_requests) is not None and len(self.can_run_list) >= x:
        return AddReqResult.OTHER

    if self.chunked_req_waits:
        return AddReqResult.NO_TOKEN

    if req.sampling_params.ignore_eos and self.tree_cache.disable:
        return self.add_one_req_ignore_eos(req, truncation_align_size)

    max_new = self._swa_new_tokens(req)
    total_tokens, state_slots = self._prefill_charge(req)
    if not self.memory_budget.state_slots_fit(state_slots):
        if (isinstance(self.tree_cache, UnifiedRadixCache) and self.tree_cache.buffer_pipeline is not None):
            self.tree_cache.buffer_pipeline.defer_staged_admission(req, "mamba")
        return AddReqResult.NO_TOKEN
    ...
```

**五处：**

1. **第一层是「批数上限」** ——用海象运算符 `(x := self.prefill_max_requests) is not None` 一次性取值并判空。**这是一个同时表达「可能未配置」与「已满」的紧凑写法。**
2. **`chunked_req_waits` → `NO_TOKEN`** ——**「有一个 chunked 请求在等」时整轮都不装新请求**。**因为 chunked 请求占了「唯一的 chunk 槽位」（见后面 `has_chunked_req` 的处理）。**
3. **`ignore_eos` + 缓存关闭时走另一条完全不同的路径（`add_one_req_ignore_eos`）** ——**因为「忽略 eos」意味着「一定要生成到 `max_new_tokens`」，预算算法不同。** 这是一个罕见的双实现。
4. **`state_slots_fit` 在**选形之前**检查** ——因为状态槽位（mamba/hybrid）与 KV 是两类资源，**先看更稀缺的那个能省掉后面的计算。**
5. **`defer_staged_admission` 只在 UnifiedRadixCache + buffer_pipeline 时调** ——把「装不下」的请求登记为「暂缓」，以便流水线后续处理。**这是「拒绝也要留痕」的做法，而它被包在类型检查里，说明只对那一种缓存有效。**

**而 `add_one_req` 里那段最长的 load-back 逻辑，核心是「承诺的 token 必须全部兑现」。**

```python
full_load_tokens = req.host_hit_length
if (self.memory_budget.load_back_needs_full_tokens
        and isinstance(self.tree_cache, UnifiedRadixCache)
        and self.tree_cache.buffer_pipeline is None
        and not (self.tree_cache.linker is not None and self.tree_cache.linker.has_hit(req.rid))):
    full_load_tokens = self.tree_cache.full_load_back_tokens(req.best_match_node)
```

```python
if loaded is None:
    return AddReqResult.OTHER
req.host_loaded_length, req.last_node = loaded
state_slots = self._state_slots_for_req(req)
if 0 < req.host_loaded_length < promised_host_hit:
    raise RuntimeError(
        "HiCache load-back must commit all promised FULL tokens or none: "
        f"req={req.rid} promised={promised_host_hit} loaded={req.host_loaded_length}"
    )
if req.host_loaded_length > promised_host_hit:
    # A load can expose resident FULL behind host-only aux state; its
    # H2D is queued, so keep the approved budget and shrink the work.
```

**五处：**

1. **`promised_host_hit = req.host_hit_length` 在 load-back 之前快照** ——于是「承诺」与「实际」可以比较。
2. **`0 < loaded < promised` 时 `raise RuntimeError`** ——**「必须全兑现或全不兑现」是一条硬不变量。** 注释与消息都写明了。**这是一个「部分成功是被禁止的」的例子**：部分换入会让「已承诺的预算」与实际不符，后续必然出错。
3. **`loaded > promised` 是允许的** ——因为「host-only 的辅助状态后面可能藏着常驻的 FULL 段」。**于是实际可能比承诺的多，此时保持预算不变、缩小工作量。**
4. **`linker.has_hit(req.rid)` 可以跳过「取全量长度」** ——即已经知道长度的情形。
5. **`with self._lock_node(req.last_node)` 包住整个选形** ——注释说「The temporary pin excludes this prefix from the evictable budget」。**即「我要装的这段前缀暂时不能被驱逐」。**

**`_swa_new_tokens` 的 docstring 讲清了一个「顺序错了就会少算」的细节。**

```python
def _swa_new_tokens(self, req: Req) -> int:
    """Tokens a request may still decode, for SWA headroom sizing. Mirrors
    the remaining-then-clip order of add_one_req's max_new: clip-then-subtract
    would zero out a request that has already generated >= CLIP tokens but
    still has a long decode ahead, under-reserving its window."""
    return beam_decode_budget(
        req,
        min(
            max(req.sampling_params.max_new_tokens - len(req.output_ids), 0),
            CLIP_MAX_NEW_TOKENS,
        ),
    )
```

**三处：**

1. **「先减再截」而不是「先截再减」** ——若先截（`min(max_new, CLIP)`）再减 `len(output_ids)`，一个已生成超过 CLIP 个 token 的请求会得到 0，**于是窗口预留不足**。
2. **`max(..., 0)` 在减之后** ——防止已超生成长度时变负。
3. **`beam_decode_budget` 再乘一次** ——因为 beam 的每个候选都要各自的空间。

**`mamba_prefill_chunk_grid` 是一个「多种模式下都要落在网格上」的函数，而它的 docstring 列举了四种情形。**

```python
def mamba_prefill_chunk_grid(tree_cache: Optional[BasePrefixCache] = None) -> int:
    """Grid a truncated prefill cut must land on, or 1 to leave the cut alone.

    DCP donates a mamba checkpoint only when the cached prefix is a whole
    number of kernel chunks from the extend start and also on the radix page.
    A cut off that grid costs the request every later donation. Without DCP,
    #40907 donates from a prefix-relative snapshot, so rounding the cut would
    only drop up to one grid of prefill budget, except where windows retire
    behind the checkpoints (`windows_retire_behind_checkpoints`): a chunk below
    the checkpoint grid takes none, so every cut lands on that grid. Under
    deterministic inference (`deterministic_cuts_on_grid`) every cut lands on
    the kernel chunk grid. A PrefillAdder built before the server config is
    published, as in unit tests, leaves the cut.
    """
```

**四处：**

1. **返回 `1` 表示「不用对齐」** ——于是下游 `if grid <= 1: return x` 就是「原样返回」。
2. **四种模式（DCP / #40907 / windows-retire / deterministic）给出三种不同的网格** ——**这些约束的差别只能靠这段 docstring 理解**，而它是本页最长的一段注释。
3. **「A PrefillAdder built before the server config is published, as in unit tests, leaves the cut」** ——**单测里配置未发布，于是 `1`。** 这让单测的行为与生产不同，是「为可测性留的分支」。
4. **`is_config_namespace_published(...)` 的检查** ——配置系统的「发布」语义在这里被当作「现在的配置是否可信」的判据。**这是一个跨模块的隐式契约。**

**`floor_chunked_tokens` 与 `grid_continuation_limit` 是「向下对齐但绝不让它归零」的两个实现。**

```python
def floor_chunked_tokens(self, trunc_len: int, remaining: int) -> int:
    """Round a *truncated* chunk down to the mamba kernel chunk grid.
    ...
    Leave the cut alone when rounding would empty it: making no progress is
    worse than losing a donation. Under `strict_chunk_grid` such a cut returns 0
    and the caller waits.
    """
    if self.mamba_chunk_grid <= 1 or trunc_len >= remaining:
        return trunc_len
    floored = trunc_len // self.mamba_chunk_grid * self.mamba_chunk_grid
    if self.strict_chunk_grid:
        # A continuation still gets one unit: see `_add_chunked_req` and
        # `grid_continuation_limit`.
        return floored
    return floored or trunc_len
```

```python
def grid_continuation_limit(self, limit: int, remaining: int) -> int:
    """Where windows retire behind the checkpoints, a continuing request's
    chunk limit after the pass's runtime limits: floored onto the grid but
    at least one unit (or the prompt's rest), so it never starves.
    Elsewhere the limit may carry the memory bound, so it stays."""
    if not self.windows_retire_behind_checkpoints or limit >= remaining:
        return limit
    grid = self.mamba_chunk_grid
    return max(limit // grid * grid, min(grid, remaining))
```

**五处：**

1. **`trunc_len >= remaining` 时不对齐** ——因为「这个 chunk 已经到 prompt 末尾了」，不是真正的「切」。**只有真的被切才需要落网格。**
2. **`strict_chunk_grid` 时宁可返回 0** ——注释：调用方会等。**这是「宁可不动也不破坏不变量」的选择。**
3. **非严格时 `floored or trunc_len`** ——**对齐后为 0 就退回原值**（「making no progress is worse than losing a donation」）。**这是一个明确的优先级：进度 > 优化。**
4. **`grid_continuation_limit` 用 `max(..., min(grid, remaining))` 保证「至少一个单位」** ——于是续跑不会饿死。
5. **两个函数都在「对齐会归零」时做不同的事** ——一个退回原值、一个抬高到一个单位。**因为一个是「切」、一个是「限额」，后者可以主动放大。**

**`poll_storage_prefetches` 的 docstring 讲了一个「排序依赖的信息可能永远不来」的问题。**

```python
def poll_storage_prefetches(self, waiting_queue: Iterable[Req]) -> None:
    """Observe finished storage prefetches before ranking. Completion is
    otherwise observed only when admission reaches a request, which a
    request still ranked by its unloaded prefix may never do."""
    if (self.policy not in (CacheAwarePolicy.SHORTEST_PREFILL_FIRST, CacheAwarePolicy.UNIBOOST)
            or not self.tree_cache.can_poll_prefetch_progress()):
        return
    self.tree_cache.poll_prefetch_progress([req.cache_request_handle for req in waiting_queue])
```

**三处：**

1. **「一个请求仍按未加载的前缀排序，于是可能永远轮不到它」** ——**这是一个自锁**：预取完成信息只在「装填到它」时才观察，而它因为排序靠后总也装填不到。
2. **解法是「排序前主动轮询一遍」** ——打破自锁。
3. **只对两种策略做** ——因为只有 `shortest-prefill-first` 与 `uniboost` 的排序**依赖未加载前缀的长度**。**其它策略即使信息不新鲜也不影响顺序。**

**`_shortest_prefill_work` 把「已 staged 的存储前缀」也算进命中。**

```python
def _shortest_prefill_work(self, r: Req) -> int:
    cached = max(
        r.num_matched_prefix_tokens,
        self.tree_cache.staged_storage_prefix_end(r.cache_request_handle),
    )
    return max(1, len(r.origin_input_ids) + len(r.output_ids) - cached)
```

**三处：**

1. **`max(...)` 取两个命中量的较大者** ——「已经匹配的」与「已被 staged 到存储的」。**后者是一个「乐观估计」：预取正在进行，很快就能用。**
2. **`max(1, ...)` 保证工作量至少为 1** ——于是「全部命中」不会被算成 0 而导致除零或无限优先级。
3. **这里用的是 `origin_input_ids + output_ids`，与 `_uncached_len` 不同** ——因为续跑的 chunk 也要算「本轮要重算的部分」。

## 关键取舍

**源码事实：** `CacheAwarePolicy` 五值（`lpm` / `dfs-weight` / `hrrn` / `shortest-prefill-first` / `uniboost`）、`CacheAgnosticPolicy` 四值（`fcfs` / `lof` / `random` / `routing-key`），两者无继承关系，用 `Policy = Union[...]` 承载。

**源码事实：** `_validate_and_adjust_policy` 先试 `CacheAwarePolicy(policy)`；`tree_cache.disable` 时 `UNIBOOST` 放行、`SHORTEST_PREFILL_FIRST` 抛 `ValueError`、其余静默降级为 `FCFS`；两个 Enum 都不匹配时抛 `Unknown schedule_policy`。

**源码事实：** 构造期校验三条耦合：`shortest_prefill_aging_factor` 必须 `math.isfinite` 且 `>= 0`，且非零时策略必须是 `shortest-prefill-first`；`enable_uniboost_gamma_ada` 非零时策略必须是 `uniboost`（否则 `ValueError`）。

**源码事实：** `_determine_active_policy` 在 `policy in (LPM, HRRN) and len(waiting_queue) > WAITING_QUEUE_PREFIX_MATCH_MAX`（128）时返回 `CacheAgnosticPolicy.FCFS`（注释：Turn off the expensive prefix matching and sorting when the #queue is large）。

**源码事实：** 有界 LPM 用 `BOUNDED_LPM_WINDOW_SIZE = 64` 的窗口，状态为 `_bounded_members` / `_bounded_next_members` / `_bounded_next_selected` / `_bounded_skipped` 四个字段；`_should_start_bounded_batch` 用 `self._lpm_gate_calls % RECHECK_PASSES` 做闸门（注释：Ranks sharing a queue execute the same eligible scheduling passes. Wall-clock deadlines can disagree across TP ranks and split admission），并对缓存类型、`disable`、层级缓存、`cache_controller`、SWA、mamba、session radix cache 一律 fail closed（注释：Fail closed for cache modes not represented in the observation study）。

**源码事实：** `_compute_prefix_matches` 对每个请求调 `match_kv_cache`（有副作用地更新 `r.prefix_len`），仅对 `r.prefix_len <= IN_BATCH_PREFIX_CACHING_CHECK_THRESHOLD` 的请求用前 `IN_BATCH_PREFIX_CACHING_DEPRIORITIZE_THRESHOLD` 个 token 在 `waiting_queue_radix_tree`（`RadixCache.create_simulated()`）里查重；命中超过阈值则加入 `temporary_deprioritized`，否则插入一棵占位节点；`shortest-prefill-first` 与 `uniboost` 会先按各自口径排序候选，使「组的首领」与排序顺序一致。

**源码事实：** 各排序函数用 `float("inf")` / `-float("inf")` 表示「降级」与「无活」两个极端；`_sort_by_hrrn` 的键是 `(-waited_tokens/uncached, rid)`，并在 docstring 里写明「调用方必须维护单调递增的 prefill token 计数器与到达时快照」，以及「省略 `processed_tokens` 时退化为 rid 字典序」；`_sort_by_priority_and_fcfs` 与 `_sort_by_longest_output` 都用 `priority_sign`（`1` 或 `-1`）翻转方向，并以 `rid` / 入队时刻作为次级键保证确定性。

**源码事实：** `AddReqResult` 四值，`UNSCHEDULABLE` 的注释说明它是「`PrefillBudget.unschedulable` 时被 abort 而不是排队」；`_refused` 按 `memory_budget.unschedulable` 在 `UNSCHEDULABLE` 与 `NO_TOKEN` 之间选择。

**源码事实：** `_PrefillAdmission` 是 `@dataclass(frozen=True, slots=True)`，`chunk_limit` 的注释说明「shape check、load-back 与 commitment 三处定价必须用同一个 chunk」；`_select_prefill_admission` 与 `_commit_prefill_admission` 分离，中间夹 load-back 与 tile 预算检查。

**源码事实：** `_select_prefill_admission` 用 `full_untruncated_fill_ids` 算 `extend_len`；`chunk_fit_tokens` 在 `exact_chunk_fill` 时用原始长度（注释：so a request whose ceiled length would spill is not needlessly split into a second chunk）；`replay_len` 从 `chunk_limit` 里先扣；`chunk_align=truncation_align_size` 的注释声明「no admitted limit is below it, so a request is never cut to an empty chunk」。

**源码事实：** 切 chunk 两条路径：`exact_chunk_fill` 直接用 `chunk_tokens_limit`（注释：Uses the limit rather than rem_chunk_tokens so an SWA-capped chunk stays capped）再按 `truncation_align_size` 对齐；否则先按 `page_size` 向下取整、再让 `prefix_len + extend_len` 落在页边界；两条都以 `extend_len <= 0` → `OTHER` 收尾，并置 `is_chunked=True`、`max_new_tokens=0`。

**源码事实：** `add_one_req` 的检查顺序：`prefill_max_requests` 已满 → `OTHER`；`chunked_req_waits` → `NO_TOKEN`；`ignore_eos and tree_cache.disable` → 转 `add_one_req_ignore_eos`；`state_slots_fit` 不过 → 可能 `defer_staged_admission` 后 `NO_TOKEN`；否则在 `with self._lock_node(req.last_node)`（注释：The temporary pin excludes this prefix from the evictable budget）内选形。

**源码事实：** load-back 段先快照 `promised_host_hit = req.host_hit_length`，在 `with self._lock_node(req.best_match_node, lock_host=True)` 内 `prepare_load_back` 与 `init_load_back`；`0 < req.host_loaded_length < promised_host_hit` 时 `raise RuntimeError("HiCache load-back must commit all promised FULL tokens or none ...")`；`loaded > promised` 时保持预算并缩小工作量（注释：A load can expose resident FULL behind host-only aux state）。

**源码事实：** `_swa_new_tokens` 用「先减再截」的顺序（注释：clip-then-subtract would zero out a request that has already generated >= CLIP tokens but still has a long decode ahead, under-reserving its window）。

**源码事实：** `mamba_prefill_chunk_grid` 返回 `1` 表示不对齐，四种情形（DCP / #40907 / windows-retire-behind-checkpoints / deterministic）给出不同网格，且「配置命名空间未发布时返回 1」；`floor_chunked_tokens` 在非严格网格下「对齐归零则退回原值」、严格时返回 `0` 让调用方等；`grid_continuation_limit` 用 `max(limit // grid * grid, min(grid, remaining))` 保证至少一个单位。

**源码事实：** `poll_storage_prefetches` 只在 `policy in (SHORTEST_PREFILL_FIRST, UNIBOOST)` 且缓存支持轮询时调用（docstring：Completion is otherwise observed only when admission reaches a request, which a request still ranked by its unloaded prefix may never do）；`_shortest_prefill_work` 取 `max(num_matched_prefix_tokens, staged_storage_prefix_end(...))` 为命中量并保证工作量至少 `1`。

**架构推论：** 「负载越高、策略越简单」是本页最反直觉但最正确的取舍。LPM 的收益随队列长度增长而**递减**（排队延迟开始主导），而它的成本随队列长度**线性增长**。**任何「按收益排序」的调度都应当有这条降级路径**，否则会在高负载时把 CPU 花在优化一个已经不可救的指标上。主核里做「查询计划缓存」「索引选择」时同理：**成本模型必须包含「决策本身的成本」。**

**架构推论：** 分布式确定性要求「闸门不能看时钟」。`_lpm_gate_calls % RECHECK_PASSES` 与 HRRN 的 `processed_tokens` 都是同一件事：**把时间替换成「可复现的计数器」**。主核里做并行 worker 的「是否触发 checkpoint / 是否触发 vacuum」时同理：**任何依赖 wall clock 的判定在多个实例上都会分叉，而分叉的后果是状态不一致而不是慢一点。**

**架构推论：** 「拒绝」必须区分「等一等就好」与「永远不行」。`NO_TOKEN` 与 `UNSCHEDULABLE` 的分野让一个装不下的请求可以被 abort 而不是无限排队。**这是一个必须由资源管理模块回答的问题**（只有它知道「把所有可驱逐的还回来够不够」）。**主核里做内存拒绝（`ERROR: out of memory`）与锁等待超时是同一对语义**：一个可以重试，一个应当放弃。

**架构推论：** 「部分成功是被禁止的」这类不变量必须显式 `raise`。HiCache load-back 的「必须全兑现或全不兑现」如果只靠注释，某次部分加载会让预算记账与实际占用脱节，而症状是「偶发 OOM」。**对 agent 工程最直接的启示是：任何「预取/预分配/预热」的承诺与兑现之间都要有一条显式的不一致检查。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy` | 等待队列排序（策略选择、有界 LPM、前缀去重、各排序实现） |
| `python/sglang/srt/managers/schedule_policy.py` | `CacheAwarePolicy` | 五种懂前缀缓存的策略 |
| `python/sglang/srt/managers/schedule_policy.py` | `CacheAgnosticPolicy` | 四种不懂前缀缓存的策略 |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy._validate_and_adjust_policy` | 策略解析与「缓存关闭时」的调整（UNIBOOST 放行、SPF 报错、其余降级） |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy._determine_active_policy` | 大队列时把 LPM/HRRN 降级成 FCFS |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy._should_start_bounded_batch` | 有界 LPM 的开启判定（按调用计数做闸门，缓存形态 fail closed） |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy._compute_prefix_matches` | 逐请求匹配缓存 + 队内同前缀去重（返回降级集合） |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy._sort_by_longest_prefix` | 按命中前缀长度排序，降级项推到队尾 |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy._sort_by_hrrn` | 用「已处理 token 数」做老龄化的 HRRN |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy._sort_by_dfs_weight` | 委托缓存给 DFS 序 |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy._sort_by_priority_and_fcfs` | 优先级 + 入队时刻 |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy._sort_by_shortest_prefill` / `_shortest_prefill_work` | 最短 prefill 优先及其工作量口径 |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy.poll_storage_prefetches` | 排序前轮询预取进度（避免自锁） |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy.retire_waiting_members` / `mark_admission_skipped` | 有界批的成员退出与跳过记账 |
| `python/sglang/srt/managers/schedule_policy.py` | `AddReqResult` | 四值装填结果（含「不可调度」） |
| `python/sglang/srt/managers/schedule_policy.py` | `PrefillAdder` | 逐请求装填器（预算、选形、load-back、chunk 切分） |
| `python/sglang/srt/managers/schedule_policy.py` | `PrefillAdder.add_one_req` | 装填一个请求（十一层检查与 load-back） |
| `python/sglang/srt/managers/schedule_policy.py` | `PrefillAdder._select_prefill_admission` | 选形（不做分配/发布，只算形状） |
| `python/sglang/srt/managers/schedule_policy.py` | `PrefillAdder._commit_prefill_admission` | 提交选形结果 |
| `python/sglang/srt/managers/schedule_policy.py` | `PrefillAdder._refused` | 把预算拒绝翻译成「等」或「放弃」 |
| `python/sglang/srt/managers/schedule_policy.py` | `PrefillAdder._check_prefill_budget` | 预算检查（含 SWA 预留、状态槽位、跨层命中） |
| `python/sglang/srt/managers/schedule_policy.py` | `PrefillAdder._swa_new_tokens` | SWA 预留的生成量（先减再截） |
| `python/sglang/srt/managers/schedule_policy.py` | `PrefillAdder.ceil_paged_tokens` / `floor_chunked_tokens` / `grid_continuation_limit` | 页与 mamba 网格的对齐 |
| `python/sglang/srt/managers/schedule_policy.py` | `_PrefillAdmission` | 选形结果（含三处定价共享的 `chunk_limit`） |
| `python/sglang/srt/managers/schedule_policy.py` | `mamba_prefill_chunk_grid` / `deterministic_cuts_on_grid` / `windows_retire_behind_checkpoints` | 决定切分必须落在哪个网格上 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/managers/schedule_policy.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/managers/schedule_policy.py)
- [sglang 文档：调度策略与 chunked prefill](https://docs.sglang.ai/advanced_features/server_arguments.html)
- [Sarpatwar 等：HRRN 与响应比优先调度](https://en.wikipedia.org/wiki/Highest_response_ratio_next)

## 与主核 / AI 的关系

调度策略在主核（多模态数据库内核）里对应的是**查询队列的排序与准入**（锁等待队列、`autovacuum` 的工作选取、后台写线程的批装填）。

**第一，「决策本身的成本」必须进入成本模型。** 这里在队列超过 128 时把 LPM/HRRN 降级为 FCFS，理由是前缀匹配的 CPU 开销正比于队列长度、而收益在高负载下被排队延迟淹没。主核里做「索引选择」「连接顺序」时同理：**一个更优的计划如果规划耗时超过执行收益，就是错的选择**。判据是「优化收益是否随规模递减、优化成本是否随规模递增」——两者同时成立时必须有降级阈值。

**第二，分布式确定性的闸门不能看时钟。** `_lpm_gate_calls % RECHECK_PASSES` 与 HRRN 的 `processed_tokens` 都是把时间替换成可复现的计数器。主核里多进程同时决定「是否 checkpoint」「是否启动 vacuum」时，**用事务数/token 数这类单调计数而不是 `time()`**，否则会出现「两个 worker 各自决定、步调分叉」。

**第三，「拒绝」要区分「等一等」与「永远不行」。** `NO_TOKEN` vs `UNSCHEDULABLE` 是这个区分的范本，而它的判据只能由资源管理模块给出（「把所有可驱逐的都还回来够不够」）。主核里 `out of memory` 与锁等待超时是同一对语义：**一个该重试、一个该放弃，混在一起就会让请求永远排队或过早失败。**

**第四，「部分成功」必须被禁止而不是被容忍。** HiCache load-back 的「全兑现或全不兑现」如果不显式检查，部分加载会让预算记账与实际占用脱节，症状是偶发 OOM。**对 agent 工程最直接的启示：预取、预分配、预热这类「先承诺后兑现」的机制，必须有一条「承诺与兑现不一致就报错」的断言**——否则失败会以「偶发资源不足」的形式出现在完全无关的地方。
