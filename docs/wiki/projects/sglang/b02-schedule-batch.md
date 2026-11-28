---
project: sglang
feature: schedule-batch
title: 批对象
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/managers/schedule_batch.py
    symbols: [ScheduleBatch, Req]
  - path: python/sglang/srt/managers/schedule_batch.py
    symbols: [ReqKvInfo, NextBatchPlan]
---

# 批对象

## 一句话职责

`Req` 是「一个请求的全部可变状态」（其中 `ReqKvInfo` 是它占用的设备侧资源账本），`ScheduleBatch` 是「这一轮要喂给 GPU 的一组请求及其并行张量视图」，`NextBatchPlan` 是「这一轮跑的批 + 仍在跑的批」这两字段的结果。

## 机制是什么

这三样东西看起来只是数据结构，但它们承载了整套调度里最容易被破坏的两类不变量。

**第一类：一个请求的 KV 同时有四个「长度」，而它们必须互不越界。**

```python
# Device KV a request holds outside the prefix cache. Always present on the Req;
# whether any KV is held is `holds_kv` (a row is registered).
# Match observations and scheduling state stay on the Req itself.
req_pool_idx: Optional[int] = None  # req_to_token row, the register for the slots

# The request's own KV is [cache_protected_len, kv_allocated_len). Only the
# methods below write the lengths.
cache_protected_len: int = 0  # Tree cache owns [0, here) (matched or inserted)
# This request already inserted [0, here) into the tree; later inserts count
# a hit only on the nodes past it, so a request counts each node once.
cache_inserted_len: int = 0
kv_committed_len: int = 0  # KV content committed up to here, <= kv_allocated_len
kv_allocated_len: int = 0
```

**四个长度的语义完全不同：**

| 字段 | 含义 | 谁关心它 |
|---|---|---|
| `cache_protected_len` | 树缓存拥有 `[0, 这里)`，请求不能释放 | 释放路径（不能把树的东西还掉） |
| `cache_inserted_len` | 已经插入树的长度 | 插入路径（避免重复计费） |
| `kv_committed_len` | KV 内容已提交到这里 | 重放/续跑（从这之后重算） |
| `kv_allocated_len` | 槽位已分配到这里的 | 内存池（释放多少） |

**而注释里那句「Only the methods below write the lengths」是一条自律纪律** ——四个字段都是裸 `int`（没有 property、没有 setter）,**所以它只能靠「不要直接赋值」来维持**。这条纪律的价值在于：**任何一个长度混用都会表现为「内存缓慢泄漏」或「KV 被提前覆盖」**，而两者都不会立刻报错。

**第二类：一个批是「可变列表 + 一堆并行张量」的双重表示，两者必须同步。**

```python
# === Core: request list (ForwardBatch derives lora_ids / rids / positions from it) ===
reqs: List[Req]

# === Global config and shared resources (engine-lifetime; identical across batches) ===
req_to_token_pool: ReqToTokenPool = None
token_to_kv_pool_allocator: BaseTokenToKVPoolAllocator = None
tree_cache: BasePrefixCache = None

# === Batch-variant scheduler state (per-batch; not read by ForwardBatch) ===
batch_is_full: bool = False
```

**`ScheduleBatch` 的字段被注释分成四段**：核心请求列表、引擎生命周期共享资源、批级调度状态、以及「跨到 `ForwardBatch` 的 GPU 张量」。**于是「删一个请求」不是 `self.reqs.pop()` 就够了——**所有以它为一维的张量都要同步过滤，且那些「可以为 None」的字段要判断要不要保留 `None`。

## 怎么实现的

**`ReqKvInfo` 的十六个方法全是「对四个长度的受控写入」，而它们的 docstring 就是这张账本的记账规则。**

```python
def set_row_len(self, end: int) -> None:
    """The row holds exactly [0, end), all of it committed."""
    self.kv_allocated_len = end
    self.kv_committed_len = end

def allocate_decode(self, num_tokens: int) -> None:
    """A decode step holds num_tokens more slots and commits them at
    allocation, before the step runs."""
    self.kv_allocated_len += num_tokens
    self.kv_committed_len += num_tokens

def allocate_spec_decode(self, end: int) -> None:
    """A speculative step holds at least [0, end) and commits nothing; a
    reservation an earlier step left past end stays."""
    self.kv_allocated_len = max(self.kv_allocated_len, end)

def allocate_prealloc(self, fill_len: int) -> None:
    """PD decode: the preallocated row holds [0, fill_len)."""
    self.kv_allocated_len = fill_len

def commit_prealloc(self, fill_len: int) -> None:
    """PD decode: [0, fill_len) counts as committed, since the prefill
    node computes it and the transfer writes its KV."""
    self.kv_committed_len = fill_len
```

**五处：**

1. **普通 decode 的「分配即提交」** ——`allocate_decode` 同时加两个长度。**因为 decode 的 token 在分配的那一刻就确定要算，不像 prefill 那样可能被截断。**
2. **投机解码用 `max` 而不是 `+=`** ——注释「a reservation an earlier step left past end stays」。**投机步可能比上一步「更短」（草稿全被拒），那时不能把已分配的槽位退回**——因为退回意味着下次还要重新分配，而它本来就在。
3. **`allocate_prealloc` 是「赋值」而不是累加** ——因为 PD 分离的预分配是「把行设成刚好 `fill_len`」，不是一个增量。
4. **`commit_prealloc` 与 `allocate_prealloc` 分开** ——因为「槽位已分配」与「KV 真的写进去了」之间隔着一次跨节点传输。**这正是不变量 `kv_committed_len <= kv_allocated_len` 的存在理由。**
5. **`truncate` 是唯一同时压四个量的方法**：

```python
def truncate(self, end: int) -> None:
    """The row keeps at most [0, end): every length past end drops to it."""
    self.kv_allocated_len = min(self.kv_allocated_len, end)
    self.kv_committed_len = min(self.kv_committed_len, end)
    self.clamp_evicted_seqlens(end)
```

**注意它不压 `cache_protected_len` 与 `cache_inserted_len`** ——因为那两个是「树的所有权记录」，**截断请求自己的行不能改变树的账。** 这个「哪些长度该跟着截、哪些不该」的判断，是这套账本里最容易错的地方。

**`truncate_committed` 是只压一个的特例。**

```python
def truncate_committed(self, end: int) -> None:
    """Committed drops to end if it is past it; nothing else changes."""
    self.kv_committed_len = min(self.kv_committed_len, end)
```

**「只压 committed 不压 allocated」** ——于是分配还留着、但已提交的部分缩了。**这对应「投机验证发现有 token 被拒」的场景：槽位还在（下次还能用），但内容不算数。**

**`window_evicted_seqlens` 是「按 sub-pool 名的游标字典」，因为一个请求可能横跨多个窗口。**

```python
# Each window's slots in [window_dead_lo(page_size), get_evicted_seqlen(its
# sub-pool)) are freed; every window keeps its own cursor, by sub-pool name.
window_evict_floor: int = 0  # [0, here) never window-evicted (prefill-aware SWA)
window_evicted_seqlens: dict[str, int] = dataclasses.field(default_factory=dict)
```

```python
@property
def max_evicted_seqlen(self) -> int:
    return max(self.window_evicted_seqlens.values(), default=0)

def get_evicted_seqlen(self, sub_pool: str) -> int:
    return self.window_evicted_seqlens.get(sub_pool, 0)

def evicted_seqlens(self) -> dict[str, int]:
    """Every window's cursor by sub-pool name, as a copy."""
    return dict(self.window_evicted_seqlens)
```

**四处：**

1. **字典而不是单个整数** ——因为滑动窗口注意力可能有多个池（每层或每组一层），**每个池的淘汰进度不同。**
2. **`max_evicted_seqlen` 用 `default=0`** ——空字典时返回 0，而不是抛 `ValueError`（`max` 对空序列会抛）。
3. **`evicted_seqlens()` 返回**副本**，而 `get_evicted_seqlen` 返回单值** ——因为外部若拿到字典引用就能绕过方法直接改。**这是一处「故意复制」的防御。**
4. **`clamp_evicted_seqlens` 就地改所有游标** ——被 `truncate` 调用。**注意它遍历的是 `items()` 并就地赋值？** 实际实现是遍历 `self.window_evicted_seqlens.items()` 然后写回同名键——**在 Python 里改值不改键是安全的**，但如果实现改成「删旧键加新键」就会抛 `RuntimeError`。

**`window_dead_lo` 是本页最精细的一个计算，它的对齐有条件。**

```python
def window_dead_lo(self, page_size: int) -> int:
    # Lowest position this request may free itself in any window: above the
    # tree-owned prefix and above the eviction shield, page-aligned upward.
    lo = max(self.cache_protected_len, self.window_evict_floor)
    if page_size > 1 and lo > self.cache_protected_len:
        lo = ceil_align(lo, page_size)
    return lo
```

**三处：**

1. **下界取「树拥有的」与「淘汰护盾」的较大者** ——两条独立约束，任一都不允许越界。
2. **只有 `lo > cache_protected_len` 时才向上对齐** ——即**只有当「护盾」是决定性因素时才需要对齐**。若下界就是树的前缀长度，那它是「树给的精确位置」，**对齐会把它推过树的所有权边界**，导致释放掉树的东西。
3. **`page_size > 1` 才对齐** ——页大小为 1 时对齐是恒等操作，跳过可以省一次计算。

**这条「对齐可能越界，所以只在安全时才对齐」的推理没有任何注释** ——它只体现为 `and lo > self.cache_protected_len` 这半句。**这是本页最值得指出的「隐式正确性」：条件存在但没人解释为什么。**

**`reset_for_retract` 用 `assert` 把前置条件变成可执行的检查。**

```python
def reset_for_retract(self) -> None:
    """A retracted request, its row already released, starts over: the tree
    prefix, the committed length and the mamba state are reset."""
    assert not self.holds_kv, "expect it is already released"
    self.clear_tree_prefix()
    self.mamba_pool_idx = None
    ...
    self.kv_needs_clear = False
    self.kv_committed_len = 0
```

**三处：**

1. **`assert not self.holds_kv`** ——「行已释放」是前提，否则重置会丢掉「还占着槽位」这个事实，导致泄漏。
2. **它清掉八个 mamba 字段** ——因为 mamba 状态是比 KV 更「有身份」的资源（每个请求独占一个池索引 + ping-pong 缓冲），**重试必须从头分配。**
3. **它不复位 `kv_allocated_len`** ——因为 `holds_kv` 已断言为假，而 `is_kv_released` 的定义是 `kv_allocated_len == 0 and max_evicted_seqlen == 0`，所以**这个断言实际上等价于「`kv_allocated_len` 已经是 0」**。

**`Req.init_next_round_input` 是「每轮开始前把请求重新对齐到当前状态」，而它里面有三处条件分支值得单独看。**

```python
input_len = len(self.full_untruncated_fill_ids)

# Streaming sessions reuse committed KV from the session slot, so
# custom logprob_start_len is not supported — override to -1.
if (self.session is not None and self.session.streaming and self.return_logprob
        and self.logprob_start_len >= 0):
    logger.warning(...)
    self.logprob_start_len = -1

# Pass the full array with a raw-token cap (limit) instead of slicing,
# avoiding an O(context) copy per prefill-batch build.
token_ids_to_match = self.full_untruncated_fill_ids
key_limit: Optional[int] = self._compute_max_prefix_len(input_len)

# Disable prefix caching when embed overrides are present: same token IDs
# with different override vectors must not share cached KV values.
if self.positional_embed_overrides is not None:
    token_ids_to_match = array("q")
    key_limit = None
```

**四处：**

1. **「流式会话不接受自定义 `logprob_start_len`」→ 强制 `-1` 并告警** ——因为它复用会话槽位里已提交的 KV，**无法从一个任意起点重算 logprob。** 注意它是「改值 + 告警」而不是「报错」，**因为这只是一个精度选项，降级比失败好。**
2. **不切片而用「全长数组 + limit」** ——注释说得很直接：「avoiding an O(context) copy per prefill-batch build」。**在长上下文场景下，每轮复制一遍 prompt 的 token 数组是真实开销。**
3. **`positional_embed_overrides` 存在时把待匹数组换成空数组** ——于是**前缀缓存被彻底禁用**（空数组匹配不到任何东西）。**注释给了理由：同样的 token id 配不同的 override 向量，KV 不能共享。** 这是一个「用一个空值实现功能关闭」的手法。
4. **`key_limit` 同时被置 `None`** ——因为限长是对「要匹配的 token」说的，既然不匹配了就不需要限长。

**而 `_compute_max_prefix_len` 有一条「为什么要少一」的注释。**

```python
def _compute_max_prefix_len(self, input_len: int) -> int:
    # NOTE: the matched length is at most 1 less than the input length to enable logprob computation
    max_prefix_len = input_len - 1
```

**「最多匹配到 `input_len - 1`」** ——因为若整段都命中缓存，就没有「新 token」可以算 logprob 了。**这是一个「功能需求反向约束缓存匹配上限」的例子。**

**`Req.seqlen` 与 `owned_kv_len` 是两个不同口径的长度。**

```python
def seqlen(self) -> int:
    return len(self.origin_input_ids) + len(self.output_ids)

def owned_kv_len(self) -> int:
    return min(self.kv.kv_committed_len, len(self.origin_input_ids))
```

**三处：**

1. **`seqlen` 是「逻辑长度」** ——prompt + 已生成。
2. **`owned_kv_len` 是「物理上真的有 KV 的部分，且不超过 prompt 长度」** ——`min` 保证不越过 prompt。**因为输出 token 的 KV 可能在别的池/别的行里。**
3. **两个都不是「该请求占了多少槽位」** ——那是 `kv_allocated_len`。**三个长度三种用途，混用就会算错预算。**

**`ScheduleBatch.init_new` 从请求列表推导出批级的四个布尔/枚举。**

```python
return_logprob = any(req.return_logprob for req in reqs)
return_hidden_states_mode = get_batch_return_hidden_states_mode(reqs)

batch = cls(
    reqs=reqs,
    ...
    return_logprob=return_logprob,
    has_grammar=any(req.grammar for req in reqs),
    return_hidden_states=return_hidden_states_mode.need_capture(),
    return_hidden_states_mode=return_hidden_states_mode,
    is_prefill_only=all(req.is_prefill_only for req in reqs),
    ...
)
```

**三处：**

1. **三个 `any` 一个 `all`** ——`return_logprob` / `has_grammar` 用 `any`（只要有一个要就整批要）、`is_prefill_only` 用 `all`（全部只 prefill 才算）。**`any`/`all` 的选择就是语义：「整批要不要做这件事」 vs 「整批是不是都属于这一类」。**
2. **`return_hidden_states_mode` 用专门的函数而不是 `any`** ——因为它是一个有序枚举（`NULL` < 某些中间态 < 全捕获），**要取最大值而不是布尔或。**
3. **`device=req_to_token_pool.device`** ——**设备从内存池读，而不是从配置读**。于是「批在哪张卡上」由池决定，不可能不一致。

**`prepare_for_extend` 的 `input_ids` 是「从 fill_ids 里切掉已缓存的前缀」。**

```python
reqs = self.reqs
input_ids = [r.get_fill_ids()[r.prefix_len :] for r in reqs]
extend_num_tokens = sum(len(ids) for ids in input_ids)
seq_lens = [r.extend_end for r in reqs]
orig_seq_lens = [max(r.extend_end, len(r.origin_input_ids)) for r in reqs]
prefix_lens = [r.prefix_len for r in reqs]
extend_lens = [r.extend_len for r in reqs]
```

**四处：**

1. **`[prefix_len:]` 就是「只算没缓存的」** ——这是 prefill 的核心语义，体现在一行切片上。
2. **`extend_num_tokens` 从实际的 `input_ids` 长度求和** ——而不是从 `extend_lens` 求和。**两者理论上相等，但用实际的更安全（长度不匹配会立刻暴露为张量形状错误）。**
3. **`orig_seq_lens = max(extend_end, len(origin_input_ids))`** ——注释在字段处说「The original sequence lengths, Qwen-1M related」。**`max` 是因为截断时 `extend_end` 可能小于原始长度，而在某些长上下文实现里需要「原始长度」而不是「当前长度」。**
4. **`extend_logprob_start_lens` 由独立函数算** ——因为它要综合 `logprob_start_len` / `prefix_len` / `extend_len` / 未截断全长四个量。**这个组合逻辑被抽出去，说明它比看起来复杂。**

**`mix_with_running` 的核心是一条前置不变量。**

```python
# Same invariant as convert_decode_to_extend: the caller ran
# prepare_for_decode, so a tail's prefix is its row length - 1.
if self.spec_algorithm.is_none():
    running_prefix_lens = [s - 1 for s in running_batch.seq_lens_cpu.tolist()]
else:
    # Spec rows sit at the committed base; seq_lens is rebuilt below.
    running_prefix_lens = [r.seqlen - 1 for r in running_batch.reqs]
```

**三处：**

1. **「调用方已经跑过 `prepare_for_decode`」** ——于是「一行的前缀长度 = 行长度 - 1」。**这是一个跨方法的隐式契约，写在注释里而不是签名里。**
2. **两种算法：普通用 `seq_lens_cpu`（批上的张量值），投机用 `req.seqlen`（请求上）** ——因为投机路径下 `seq_lens` 要重建，批上的值暂时不可信。
3. **`- 1` 的语义**：decode 的「前缀」是「除了这一轮要生成的 token 之外的全部」。**这个 `-1` 在 `mix_with_running` 与 `convert_decode_to_extend` 里各出现一次，且都带注释。**

**而 `merge_batch` 之后立刻重建三样东西，因为 `merge_batch` 会主动丢弃它们。**

```python
# merge_batch drops the Mamba track fields, but checkpoint_kv_cache still
# donates each prefill row's track slot after this forward, so keep the
# prefill rows' tracking. Decode tails are not tracked in a mixed step.
prefill_track = None
if self.mamba_track_indices is not None:
    if get_exec().mamba.enable_mamba_extra_buffer_lazy:
        running_batch.mamba_lazy_undo_prealloc_at_boundary()
    prefill_track = (self.mamba_track_indices, ...)

self.merge_batch(running_batch)
self.out_cache_loc = out_cache_loc
if prefill_track is not None:
    ...
    untracked = torch.zeros(running_bs, dtype=torch.int64, device=indices.device)
    self.mamba_track_indices = torch.cat([indices, untracked])
```

**四处：**

1. **`merge_batch` 无条件把十四个 mamba 字段置 `None`** ——因为「两侧的 mamba 追踪索引不能简单拼接」。**而混批场景恰恰需要「prefill 侧保留、decode 侧填零」，于是 `mix_with_running` 必须自己保存再恢复。**
2. **`mamba_lazy_undo_prealloc_at_boundary()` 在合并之前** ——撤销「边界预分配」，因为混批时不走那条路径。
3. **用「零 + 负一」标记「无追踪」** ——`untracked` 是零索引、`mamba_track_mask` 补 `False`、`mamba_track_seqlens` 补 `-1`。**三种类型用三种「空值」，而不是统一用 `None`（张量里塞不进 `None`）。**
4. **`out_cache_loc` 在 `merge_batch` 之后重新赋值** ——因为 `merge_batch` 会把它置 `None`（理由见下）。**这是一次「先丢弃后重建」的显式配合。**

**`convert_decode_to_extend` 的四条「清残留」注释是本页最能体现「对象生命周期脏」的一段。**

```python
bs = self.batch_size()
self.forward_mode = ForwardMode.EXTEND
# Stale residue from this object's life as a prefill batch; the
# extend-merge path would exclude (silently drop) that req otherwise.
self.chunked_req = None
# Also stale residue; None keeps the prefill result path from
# re-reporting old prefill stats for what is decode work.
self.prefill_stats = None
# Also stale residue: decode rows are never fresh placements, so they
# reset no encoder SWA window and fold no replay rows the vote missed.
if self.encoder_swa_reset is not None:
    self.encoder_swa_reset = [False] * bs
```

**四处：**

1. **`chunked_req` 必须清** ——否则「extend-merge 路径会把这个请求静默丢掉」。**「静默丢掉」是最危险的后果，因为它不报错。**
2. **`prefill_stats` 必须清** ——否则会把 decode 工作报成 prefill 统计。**这是一个「指标说谎」的 bug 类型。**
3. **`encoder_swa_reset` 必须重置成全 `False`** ——因为 decode 行不是「新放置」。
4. **三条注释都用了「stale residue」这个词** ——说明作者把这当成一类系统性问题：**同一个对象在不同 forward mode 之间复用，前一种模式留下的字段对后一种是垃圾。**

**`convert_decode_to_extend` 的 docstring 说明了它为什么存在。**

> View every decode request as a 1-token extend with its context as prefix, making this a plain extend (prefill) batch. Called after the DP mlp-sync when a peer rank runs extend, so this rank replays the extend graphs; requires prepare_for_decode(); token count unchanged.

**「当对端 rank 跑 extend 时，这个 rank 要把自己的 decode 重放成 extend 图」** ——于是「批的类型」不是固有的，而是**由对端决定、可以在同一轮里转换**。**这是数据并行注意力（DP attention）带来的形态要求，也是 `forward_mode` 是可变字段而不是类型参数的原因。**

**`retract_decode` 是「内存不够时踢掉谁」的循环，而它的三个出口都有明确语义。**

```python
sorted_indices = self._get_decode_retraction_order(self.reqs)
sorted_indices = beam_retraction_order(sorted_indices, self.reqs)

retracted_reqs = []
reqs_to_abort: List[Req] = []
first_iter = True
while first_iter or (not self.check_decode_mem(selected_indices=sorted_indices)):
    if len(sorted_indices) == 1:
        # Always keep at least one request
        break
    first_iter = False
    idx = sorted_indices.pop()
    ...
```

**五处：**

1. **`first_iter` 让循环至少跑一次** ——即「先踢一个再检查」，而不是「检查不过才踢」。**因为 `check_decode_mem` 在批已经装不下时一定不过，先踢一个能省掉一次检查。** 但这也意味着**即使内存够，也会先踢掉最不preferred的那个**——这是一个需要读全条件才能发现的行为。

**注意：条件实际是 `while first_iter or (not check...):`，所以第一轮无条件进入。** 这是一个刻意的「至少踢一个」还是 bug，从注释看不出来。**这是本页最值得质疑的一处。**

2. **`len(sorted_indices) == 1` 时 `break`** ——注释「Always keep at least one request」。**保留一个的后果是「可能仍然装不下」，而这由循环外的第二个检查兜住。**
3. **`sorted_indices.pop()` 从尾部取** ——因为顺序是「最preferred 在前」，所以尾部是最不preferred。**注释在 `_get_decode_retraction_order` 里写明了这个约定。**
4. **beam 组不移除、只 abort** ——因为「beam 组不能 retract」（成员行是 lockstep 分配的，拆开就没法续跑）。
5. **三个出口都往 `reqs_to_abort` 里放** ——于是调用方能统一处理「要通知用户失败的那些」。

**而「连最后一个都装不下」有独立的处理段。**

```python
if len(sorted_indices) <= 1 and not self.check_decode_mem(selected_indices=sorted_indices):
    # Even the last remaining request cannot fit in memory.
    # Instead of crashing the scheduler, gracefully abort it.
    last_idx = sorted_indices.pop()
    last_req = self.reqs[last_idx]
    last_req.request_finish(
        FINISH_ABORT(
            "Out of memory even after retracting all other requests "
            "in the decode batch. Aborting the last request.",
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
        )
    )
```

**三处：**

1. **「Instead of crashing the scheduler, gracefully abort it」** ——调度器崩溃会带走所有请求；abort 一个只损失一个。**这是「宁可少服务也不整体崩」的选择。**
2. **`status_code=INTERNAL_SERVER_ERROR`** ——因为这是资源不足，不是用户请求的问题。
3. **`release_req(last_idx, 0, request_retirer, offload_kv=False)`** ——`offload_kv=False` 因为它已经要 abort，**做 host 备份是浪费。**

**`_get_decode_retraction_order` 的排序键决定了「谁先被踢」，而它的方向容易搞错。**

```python
def length_key(req: Req) -> Tuple[int, int]:
    return (len(req.output_ids), -len(req.origin_input_ids))

sorted_indices.sort(key=lambda i: length_key(reqs[i]), reverse=True)
return sorted_indices
```

**四处：**

1. **`(已生成 token 数, -prompt 长度)` 降序** ——于是「生成得多、prompt 短」的排在前面（最preferred）。
2. **语义是「保护已投入的计算」** ——一个已经生成很多的请求踢掉就浪费了那些计算；一个 prompt 长的请求踢掉则「重来成本高」吗？**不，`-len(origin_input_ids)` 降序意味着 prompt **短**的排后面（更可能被踢）。** 这与直觉相反：**prompt 长的请求被优先保护，因为它已经占了很多 KV，踢了重算更贵。**
3. **`reverse=True` + 从尾部 `pop()`** ——**两个方向反转，所以最终「最不preferred」= 生成少 + prompt 长？** 让我按代码推：`sort(reverse=True)` 后索引按 key 降序排列，`pop()` 取最后一个 = key 最小 = `output_ids` 最少、`-origin_input_ids` 最小 = **prompt 最长**。**所以最可能被踢的是「生成少但 prompt 很长」的请求。**
4. **这与注释「most-preferred to least-preferred to keep」一致** ——即「prompt 长的反而先被踢」，因为**踢它释放的 KV 最多**（一行释放最多内存，一次见效）。**这是一个「按释放量取最大」的策略，而它与「保护已投入计算」在 `output_ids` 那一维上是矛盾的**：生成多的被保护（对），prompt 长的被牺牲（因为释放多）。**两个维度方向相反，代码没有注释解释这个权衡。**

**`release_req` 里的 `NOTE` 说明了「立刻用上刚释放的内存」这个紧迫性。**

```python
def release_req(*, req, remaing_req_count, tree_cache, request_retirer, offload_kv=True) -> bool:
    """Returns whether the request can be resumed."""
    resumable = request_retirer.retract(req, offload_kv=offload_kv)
    # NOTE(lsyin): we should use the newly evictable memory instantly.
    num_tokens = remaing_req_count * envs.SGLANG_RETRACT_DECODE_STEPS.get()
    evict_from_tree_cache(tree_cache, num_tokens)

    req.reset_for_retract()
    return resumable
```

**四处：**

1. **返回值是「能不能续跑」** ——于是「踢掉」分成「可恢复（稍后重排）」与「不可恢复（abort）」两种。**这个 `bool` 是整个 retract 机制的分水岭。**
2. **`evict_from_tree_cache` 主动驱逐 `剩余请求数 × 步数` 个 token** ——因为「刚释放的内存要立刻变成可用的」。**若等树缓存自己淘汰，可能要等到下一次分配失败。**
3. **驱逐量是一个**预估值**（`SGLANG_RETRACT_DECODE_STEPS`）** ——这个环境变量控制「一次驱逐够跑几步 decode」。
4. **`req.reset_for_retract()` 在最后** ——它内部 `assert not self.holds_kv`，而 `retract` 已经释放了行。**顺序不能反。**

**`filter_batch` 的「全踢光」分支故意留着脏张量。**

```python
if keep_indices is None or len(keep_indices) == 0:
    # Filter out all requests. Stale tensors are left as-is: is_empty()
    # keys off reqs, so callers drop the batch before a forward reads them.
    self.reqs = []
    self.return_hidden_states = False
    self.return_hidden_states_mode = CaptureHiddenMode.NULL
    return
```

**三处：**

1. **只清三个字段，其余张量留脏** ——注释解释了理由：「`is_empty()` keys off reqs, so callers drop the batch before a forward reads them」。**这是一个依赖调用方纪律的优化：省掉十几次张量操作，代价是「若有人读了脏张量就会得到上一个请求的数据」。**
2. **`return_hidden_states` 与 mode 一起清** ——因为它们是「批级开关」，空批不该声称要捕获隐藏态。
3. **「No need to filter」的中等分支**（`len(keep_indices) == len(self.reqs)`）——提前返回，省掉所有张量索引。

**而正常分支里，`seq_lens_sum` 与 `out_cache_loc` 被置 `None`。**

```python
self.out_cache_loc = None
# Sum is recomputed lazily by ForwardBatch.init_new.
self.seq_lens_sum = None
```

**「惰性重算」** ——`seq_lens_sum` 是 `seq_lens.sum()` 的缓存值，过滤后必然变化，于是**丢弃让下游重算**而不是在这里算一次。**`ForwardBatch.init_new` 是唯一消费者，所以它负责重算。**

**`merge_batch` 的「两侧都有才拼接」有两条，且都带注释。**

```python
# Cat only when both sides hold a real token tensor; otherwise drop to
# None and let resolve_forward_inputs rebuild from the merged
# req_pool_indices. Mismatch arises e.g. with spec_v1, which keeps its
# tensor while a relay-staged side is None -- there the worker rebuilds.
if self.input_ids is not None and other.input_ids is not None:
    self.input_ids = torch.cat([self.input_ids, other.input_ids])
else:
    self.input_ids = None
# Optional under no-verify-sync; drop the mirror if either side absent.
if self.seq_lens_cpu is None or other.seq_lens_cpu is None:
    self.seq_lens_cpu = None
else:
    self.seq_lens_cpu = torch.cat([self.seq_lens_cpu, other.seq_lens_cpu])
```

**四处：**

1. **「有一侧是 `None` 就整体 `None`」** ——因为无法知道缺失的那一侧该填什么。**`None` 的语义是「worker 侧从 `req_pool_indices` 重建」**，于是这是一个**有效的降级路径**而不是缺陷。
2. **「Mismatch arises e.g. with spec_v1」** ——具体点名了会触发它的算法。**这类「哪条路径会产生不一致」的注释极有价值。**
3. **`seq_lens_cpu` 是「镜像」** ——注释用「mirror」这个词，说明它是设备张量的 CPU 副本，用于避免同步。
4. **两条判断用 `and` / `or` 的不同形式** ——第一个是「两个都非空」（`and`），第二个是「有一个为空」（`or`）。**表达能力相同，但写法不同，读者要小心。**

**`merge_batch` 里 `top_logprobs_nums` 的三分支补零是本页最细的一处对齐。**

```python
if self.return_logprob and other.return_logprob:
    self.top_logprobs_nums = self.top_logprobs_nums + other.top_logprobs_nums
    self.token_ids_logprobs = self.token_ids_logprobs + other.token_ids_logprobs
elif self.return_logprob:
    self.top_logprobs_nums = self.top_logprobs_nums + [0] * len(other.reqs)
    self.token_ids_logprobs = self.token_ids_logprobs + [None] * len(other.reqs)
elif other.return_logprob:
    self.top_logprobs_nums = [0] * len(self.reqs) + other.top_logprobs_nums
    self.token_ids_logprobs = [None] * len(self.reqs) + other.token_ids_logprobs
```

**四处：**

1. **per-request 列表必须与 `reqs` 一一对齐** ——于是「一侧不需要 logprob」时要补 `0` / `None` 占位，而不是留短列表。
2. **`0` 与 `None` 是两个不同的空值** ——`top_logprobs_nums` 是整数（0 表示不要），`token_ids_logprobs` 是列表（`None` 表示不要）。
3. **三个分支的第三种（`other` 侧要而 `self` 不要）要前置补零** ——顺序不能错，否则列表会与请求错位。
4. **注意 `top_logprobs_nums` 是 `[0] * len(self.reqs)` 而不是 `[0] * len(other.reqs)`** ——前置补零用 `self` 的长度。**这个长度选错就会静默错位。**

**`NextBatchPlan` 只有两个字段，而它是 `msgspec.Struct`。**

```python
class NextBatchPlan(msgspec.Struct):
    batch_to_run: Optional[ScheduleBatch]
    running_batch: ScheduleBatch
```

**三处：**

1. **两个字段的语义不同**：`batch_to_run` 可能为 `None`（这一轮没排出批，走 idle），`running_batch` 一定存在（可能是空批）。
2. **`msgspec.Struct` 而不是 dataclass** ——**它在进程内传递，用 msgspec 是为了与其它跨进程结构保持同一序列化体系**（虽然这里不序列化，但统一了风格）。
3. **为什么不合并成一个批**：因为「还在跑的请求」与「这一轮要送进 GPU 的请求」是两个集合——前者包含这一轮被推后的请求。**这正是 a02 页里指出的那个区分。**

## 关键取舍

**源码事实：** `ReqKvInfo` 用四个裸 `int` 长度（`cache_protected_len` / `cache_inserted_len` / `kv_committed_len` / `kv_allocated_len`）表示同一行的四种账，注释声明「Only the methods below write the lengths」；`is_kv_released` = `kv_allocated_len == 0 and max_evicted_seqlen == 0`；`truncate` 同时压 `allocated` / `committed` / 各窗口游标但**不压** `protected` / `inserted`。

**源码事实：** `allocate_decode` 同时加 `allocated` 与 `committed`（注释：commits them at allocation, before the step runs）；`allocate_spec_decode` 用 `max` 而非累加（注释：a reservation an earlier step left past end stays）；`allocate_prealloc` / `commit_prealloc` 分开以表达「PD 分离下分配与写入之间的间隔」；`truncate_committed` 只压 `committed`。

**源码事实：** `window_evicted_seqlens` 是按 sub-pool 名的游标字典，`window_evict_floor` 是「永不被窗口淘汰的下界」；`window_dead_lo` 取 `max(protected, floor)` 且**仅当 `lo > cache_protected_len` 且 `page_size > 1` 时**才 `ceil_align`（无注释解释此条件）。

**源码事实：** `reset_for_retract` 以 `assert not self.holds_kv` 作为前置条件，重置树前缀与八个 mamba 字段并把 `kv_committed_len` 归零。

**源码事实：** `Req.init_next_round_input` 对流式会话强制 `logprob_start_len = -1`（带 warning）、用「全长数组 + `key_limit`」避免 O(上下文) 复制、在 `positional_embed_overrides` 存在时把待匹配数组换成空数组从而禁用前缀缓存；`_compute_max_prefix_len` 返回 `input_len - 1`（注释：the matched length is at most 1 less than the input length to enable logprob computation）。

**源码事实：** `Req` 有三个不同口径的长度：`seqlen`（`origin_input_ids + output_ids`）、`owned_kv_len`（`min(kv_committed_len, len(origin_input_ids))`）与 `kv_allocated_len`。

**源码事实：** `ScheduleBatch` 的字段注释分成四段（核心 `reqs`、引擎生命周期共享资源、批级调度状态、跨到 `ForwardBatch` 的 GPU 张量）；`init_new` 用三个 `any`（`return_logprob` / `has_grammar`）、一个 `all`（`is_prefill_only`）、一个专用聚合函数（`return_hidden_states_mode`），`device` 取自 `req_to_token_pool.device`。

**源码事实：** `prepare_for_extend` 的 `input_ids = [r.get_fill_ids()[r.prefix_len:] ...]`，`extend_num_tokens` 由实际 `input_ids` 长度求和，`orig_seq_lens = max(extend_end, len(origin_input_ids))`，`extend_logprob_start_lens` 由独立函数综合四个量算出。

**源码事实：** `mix_with_running` 依赖「调用方已跑 `prepare_for_decode`，故尾部前缀 = 行长度 - 1」这条不变量（注释写明）；投机路径从 `req.seqlen` 取长度、普通路径从 `seq_lens_cpu` 取；`merge_batch` 会清掉十四个 mamba 字段，故混批前先保存 `prefill_track` 再在合并后补零/负一重建。

**源码事实：** `convert_decode_to_extend` 清三个「stale residue」（`chunked_req` / `prefill_stats` / `encoder_swa_reset`），并说明 `chunked_req` 不清会让「extend-merge 路径静默丢掉该请求」；docstring 说明它由 DP mlp-sync 之后的对端形态决定。

**源码事实：** `retract_decode` 的循环条件为 `while first_iter or (not self.check_decode_mem(...))`（**第一轮无条件进入**），`len(sorted_indices) == 1` 时 `break`（注释：Always keep at least one request），beam 组只能 abort 不能 retract；循环外对「连最后一个都装不下」单独 abort（注释：Instead of crashing the scheduler, gracefully abort it）。

**源码事实：** `_get_decode_retraction_order` 的键是 `(len(output_ids), -len(origin_input_ids))` 且 `reverse=True`，随后从尾部 `pop()`；`release_req` 在 retract 后立刻 `evict_from_tree_cache(tree_cache, remaing_req_count * SGLANG_RETRACT_DECODE_STEPS)`（注释：we should use the newly evictable memory instantly）并返回「是否可续跑」。

**源码事实：** `filter_batch` 在「全踢光」分支只清 `reqs` / `return_hidden_states` / `return_hidden_states_mode`，其余张量留脏（注释：is_empty() keys off reqs, so callers drop the batch before a forward reads them）；正常分支把 `out_cache_loc` 与 `seq_lens_sum` 置 `None`（注释：Sum is recomputed lazily by ForwardBatch.init_new）。

**源码事实：** `merge_batch` 对 `input_ids` 用「两侧都非空才 cat，否则 `None`」（注释：Mismatch arises e.g. with spec_v1）、对 `seq_lens_cpu` 用「一侧为空即 `None`」，并为 logprob 列表做三分支补 `0` / `None` 对齐。

**源码事实：** `NextBatchPlan` 是 `msgspec.Struct`，两字段 `batch_to_run: Optional[ScheduleBatch]` 与 `running_batch: ScheduleBatch`。

**架构推论：** 「一个对象同时有多个长度」是资源管理的核心难点，而这套代码的处理方式是**给每个长度一个明确的所有者，并把写入收进方法**。主核里做缓冲区管理（`buffer` 的 usage count / dirty / LSN）时是同一结构：**长度/状态值的个数总是多于直觉，而每个都要有「谁能写」的约定。** 判据是「这个值如果错了，症状是泄漏还是覆盖」——两者都需要独立的检查点。

**架构推论：** 「`filter` / `merge` 必须逐个字段判断」是「列表 + 并行张量」双重表示的固有代价。**降低这个代价的唯一办法是让「哪个字段可对齐、哪个不可」变成声明而不是代码**（例如一张表标明「按行拼接 / 全体置 None / 需手工重建」），否则每加一个字段都要在三处（`filter` / `merge` / `copy`）重新判断一次，而漏掉一处的后果是静默的形状错位或陈旧数据。

**架构推论：** 「同一对象在多种模式间复用，前一模式留下的字段对后一模式是垃圾」是一个**系统性**问题，而不是个别 bug。`convert_decode_to_extend` 里三条「stale residue」注释是它的症状。**正确做法是让模式转换创建新对象或显式重置一组字段**，而不是逐个打补丁——因为下一个新增的字段不会有对应的补丁。

**架构推论：** 「全踢光时故意留脏张量」这类优化依赖调用方纪律，**必须有一条「谁读谁是错的」的断言兜底**。这类优化在测试里永远看不出问题（因为没人读），只在某个异常路径有人多读一次时炸。**对 agent 工程最直接的启示是：任何「省掉清理」的优化，都要配一条 debug 断言（`if DEBUG: assert self.reqs`）。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/managers/schedule_batch.py` | `Req` | 单请求状态（prompt/输出 id、采样参数、会话、投机与多模态字段） |
| `python/sglang/srt/managers/schedule_batch.py` | `ReqKvInfo` | 请求的设备侧资源账本（四个长度 + 窗口游标 + mamba 池索引） |
| `python/sglang/srt/managers/schedule_batch.py` | `ReqKvInfo.set_row_len` / `allocate_decode` / `allocate_spec_decode` | 分配与提交的三种入口 |
| `python/sglang/srt/managers/schedule_batch.py` | `ReqKvInfo.allocate_prealloc` / `commit_prealloc` | PD 分离下「分配」与「写入」的分离记账 |
| `python/sglang/srt/managers/schedule_batch.py` | `ReqKvInfo.truncate` / `truncate_committed` | 截断（含窗口游标钳制）与只压已提交量 |
| `python/sglang/srt/managers/schedule_batch.py` | `ReqKvInfo.protect_prefix` / `record_insert` / `clear_tree_prefix` | 树缓存的所有权与「已插入」记录 |
| `python/sglang/srt/managers/schedule_batch.py` | `ReqKvInfo.window_dead_lo` | 窗口可释放下界（含条件性页对齐） |
| `python/sglang/srt/managers/schedule_batch.py` | `ReqKvInfo.reset_for_retract` | 撤销后的状态重置（断言行已释放） |
| `python/sglang/srt/managers/schedule_batch.py` | `Req.init_next_round_input` | 每轮开跑前刷新填充序列并做前缀匹配 |
| `python/sglang/srt/managers/schedule_batch.py` | `Req._compute_max_prefix_len` | 前缀匹配上限（留一个 token 以便算 logprob） |
| `python/sglang/srt/managers/schedule_batch.py` | `Req.seqlen` / `owned_kv_len` | 逻辑长度与「确实持有 KV」的长度 |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch` | 批对象（请求列表 + 并行张量 + 批级状态） |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.init_new` | 由请求列表推导批级开关与设备 |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.prepare_for_extend` | 构造 prefill 的张量视图（按 `prefix_len` 切片） |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.prepare_for_decode` | 构造 decode 的张量视图 |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.mix_with_running` | 把新 prefill 批与运行批合成混批（含 mamba 追踪重建） |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.convert_decode_to_extend` | 把 decode 批视作 1-token extend（清三处残留） |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.check_decode_mem` | 下一步 decode 是否装得下（委托分配器与容量模块） |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.retract_decode` | 内存不足时逐个撤销（beam 只能 abort，最后单独兜底） |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch._get_decode_retraction_order` | 撤销顺序（已生成量 / prompt 长度） |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.release_req` | 释放一个请求并立刻从树缓存驱逐 |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.filter_batch` | 按索引过滤（含「全踢光」的留脏分支） |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.merge_batch` | 合并两个批（逐字段决定 cat 还是置 None） |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch.copy` | 结果处理用的浅快照（显式列出所需字段） |
| `python/sglang/srt/managers/schedule_batch.py` | `release_req` | 模块级释放函数（retract → 驱逐 → 重置 → 返回可续跑） |
| `python/sglang/srt/managers/schedule_batch.py` | `free_beam_member_rows` / `retract_all` | beam 成员行释放与整体撤销 |
| `python/sglang/srt/managers/schedule_batch.py` | `schedule_batch_field_values` | 重叠调度的每步字段快照（单次 C 级读取） |
| `python/sglang/srt/managers/schedule_batch.py` | `NextBatchPlan` | 「这一轮跑的批」+「仍在跑的批」两字段结果 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/managers/schedule_batch.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/managers/schedule_batch.py)
- [vLLM 文档：连续批处理与 KV 缓存管理](https://docs.vllm.ai/en/latest/design/kernel/paged_attention.html)
- [PyTorch 文档：张量索引与 pinned memory](https://pytorch.org/docs/stable/notes/cuda.html#use-pinned-memory-buffers)

## 与主核 / AI 的关系

批对象在主核（多模态数据库内核）里对应的是**执行器的一次「批处理上下文」**：`ScheduleBatch` 之于 GPU 前向，如同 `PlanState` / `TupleTableSlot` 数组之于一次执行器调用；`ReqKvInfo` 之于 KV 池，如同 `BufferDesc` 的引用计数与脏标记之于共享缓冲区。

**第一，「多个长度各有所有者」必须显式化。** 这里的四个长度里，`protected` 与 `inserted` 归树、`allocated` 与 `committed` 归请求，而 `truncate` 只压后两个。主核里 `BufferDesc` 的 `refcount` / `usage_count` / `dirty` / `LSN` 同样是四个互不替代的账。**判据是「这个值错了会泄漏还是会覆盖」**：泄漏需要「释放路径检查」，覆盖需要「写入路径检查」，两者不能共用一条断言。

**第二，`filter` / `merge` 的字段处理应当由声明驱动而非逐处手写。** 这里每个新字段都要在 `filter_batch` / `merge_batch` / `copy` 三处各判断一次（cat / 置 None / 丢弃），漏一处就是静默形状错位。主核里做「元组批的投影与拼接」时同理：**字段级行为应当是一张表（可拼接 / 需重建 / 丢弃），而不是散落在三个函数里的十几次判断。**

**第三，模式转换必须显式清残留。** `convert_decode_to_extend` 的三条「stale residue」是「同一对象跨模式复用」的必然产物，而它的症状是「静默丢掉一个请求」或「指标说谎」。主核里在「顺序扫描 ↔ 索引扫描」之间复用同一状态结构时同理：**任何跨模式复用都必须有一份「本模式不使用的字段」清单，并在转换点清掉。**

**第四，「省掉清理」的优化要有断言兜底。** 全踢光时留脏张量依赖「没人读」这条纪律。**对 agent 工程最直接的启示：流式链路上任何「跳过最终化」的优化，都必须有一条 debug 断言证明后续确实没人读那部分状态**——否则某天新增的一个指标采集就会把上一个请求的数据报出去。
