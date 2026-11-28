---
project: sglang
feature: model-runner
title: 模型执行器
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/model_executor/model_runner.py
    symbols: [ModelRunner, ModelRunnerOutput]
  - path: python/sglang/srt/model_executor/forward_batch_info.py
    symbols: [ForwardBatch]
---

# 模型执行器

## 一句话职责

`ModelRunner` 把调度器给出的一个 `ScheduleBatch` 翻译成一批 GPU 张量（`ForwardBatch`），跑一次前向，再把结果收成一个 `ModelRunnerOutput`——它是「CPU 的批概念」与「GPU 的张量概念」之间唯一的翻译层。

## 机制是什么

这里有两个几乎同名但角色相反的类，必须分清：

| 类 | 所在文件 | 是什么 | 谁建 |
|---|---|---|---|
| `ForwardBatch` | `forward_batch_info.py` | **前向输入**：`input_ids`、`req_pool_indices`、`seq_lens`、`out_cache_loc` 等一整套张量 | `ForwardBatch.init_new(...)` |
| `ModelRunnerOutput` | `model_runner.py` | **前向输出**：`logits_output` + 若干可选旁路产物 | `ModelRunner.forward(...)` |

`ForwardBatch` 的字段注释是这份契约最直接的说明。必填只有七个：`forward_mode`、`batch_size`、`input_ids`、`req_pool_indices`、`seq_lens`、`out_cache_loc`、`seq_lens_sum`。其余几十个字段全是可选的，并且**按来源分了三组，注释明写了分组标题**：

- 「Borrowed from ScheduleBatch: GPU tensors（cross-stream; clone targets for stream isolation）」——这些是从调度批里**引用过来的**，不拥有；
- 「Borrowed from ScheduleBatch: config / flags（by-value）」——布尔与配置量，按值拷；
- 「Borrowed from ScheduleBatch: host metadata（CPU lists / mirrors）」——CPU 侧镜像。

**「借用而不是复制」是这个结构的核心事实，也是它的主要风险来源。** 注释里留了一条 FIXME：

> these are currently aliased by reference from ScheduleBatch. Once they are cloned/relayed into FB-owned copies at the boundary, move them out of "Borrowed" into a dedicated "Forward-resolved snapshot" group.

也就是说：**跨流（scheduler copy stream vs forward stream）共享同一块张量，靠的是调用方保证时序**，而不是靠所有权。这个隐患在 `_reset_new_request_rows` 的注释里被直接点出：

> On the forward stream, outside every CUDA graph: orders a reused row's reset after its previous request's last forward.

**「行复用要显式排序」正是借用模型的代价**——`req_pool_indices` 指向的池槽位可能被上一个请求用过，重置必须排在它的最后一次前向之后，否则就是数据竞争。

## 怎么实现的

**`ForwardBatch.init_new` 是一条很长的「填表」流程，且开头就声明了一条纪律。**

```python
# init_new must not mutate ScheduleBatch; use explicit forward overrides.
```

但紧接着下面就有一处自相矛盾，被注释坦白承认：

```python
# TODO(seq-lens-removal): the whole ScheduleBatch seq_lens family ... is slated
# for removal ... so this init_new-time backfill onto the ScheduleBatch is
# tolerated for now despite the init_new-must-not-mutate-SB rule.
if batch.seq_lens_sum is None and seq_lens_cpu is not None:
    batch.seq_lens_sum = int(seq_lens_cpu.sum())
```

**一条规则明写着，马上就被一处「暂时容忍」的违反。** 这种注释比遵守规则本身更有信息量：它告诉你「这条边界正在被技术债侵蚀，且作者知道」。判断代码可信度时，这类「规则 + 已知例外 + 迁移计划」的三段式说明比沉默的违规安全得多。

**`capture_hidden_mode=None` 的语义是「不覆盖，取服务端配置的最大值」。**

```python
capture_hidden_mode=None 表示 no override：capture the server's configured
maximum so lower-mode requests can share one graph.
```

**「取最大值」是为了让不同请求共用一张 CUDA 图**——若按每个请求各自的需求建图，图的数量会爆炸。这是个典型的「用一个更宽的契约换取图复用」的取舍。

**`extend` 模式的字段在 decode 与 idle 下是 `None`。**

```python
if batch.forward_mode.is_decode_or_idle():
    extend_seq_lens = extend_prefix_lens = extend_logprob_start_lens = None
```

**不是「填 0」而是「填 None」**，因为下游要区分「prefill 的段长为 0」与「根本没有段长这个概念」。这与指标那套「0 与未采集」的区分是同一条纪律。

**`forward_mode.is_extend_without_speculative()` 是一个三段合一的判定，其内部做了三件事**：算 `extend_is_final_cpu`（每个请求这一块是不是它的最后一块）、判断 `contains_last_prefill_chunk`、并从 `decoding_reqs` 里排除已经在 decode 的请求。**「这块是不是最后一块」是 chunked prefill 的关键信息**——它决定这一块之后要不要开始生成 token。

**`ModelRunner.forward` 用五层上下文把一次前向包起来。**

```python
with (
    canary_ctx,                 # 金丝雀：只在非 draft 且配了 manager 时生效
    step_span_ctx,              # NVTX 区间，名字含 forward_mode / draft / forward_id
    record_ctx,                 # draft worker 在这一段禁用专家分布记录
    recorder.with_forward_pass(self.forward_pass_id, forward_batch) as recorder_outputs,
    get_forward().scoped(forward_batch=forward_batch),
):
    output = self._forward_raw(forward_batch, pp_proxy_tensors)
```

**五个构造就有三处「条件为空上下文」的模式**（`contextlib.nullcontext()`）——`canary_ctx` 在没配 manager 或本身是 draft worker 时退化成空上下文；`record_ctx` 在 draft worker 上才启用「禁用记录」。**这样 `with` 语句的形态固定，只在语义上有差别**，比自己写 `if...else` 两个分支干净。

注意 `record_ctx` 与 `recorder.with_forward_pass` 是**互相抵消**的：前者禁记录，后者开记录。注释解释了原因：「Draft batches can also use TARGET_VERIFY; ownership comes from the runner.」——**同一个 `forward_mode` 在 target 与 draft 上有不同的归属**，所以判断必须来自 runner（`self.is_draft_worker`）而不是来自批的模式。

**`_forward_raw` 之后有一串「旁路收集器」，每一个都是「有就调、没有就跳过」。**

```python
if not self.is_draft_worker and (placement := getattr(self.model, "expert_placement", None)) is not None:
    placement.on_forward_end(forward_batch)
if not self.is_draft_worker and (experts_capturer := get_global_experts_capturer()) is not None:
    output.routed_experts_output = experts_capturer.on_forward_end(...)
if (indexer_capturer := get_global_indexer_capturer()) is not None:
    output.indexer_topk_output = indexer_capturer.on_forward_end(...)
output.kv_weight_version_record = KvWeightVersionRecord.maybe_capture(model_runner=self, forward_batch=forward_batch)
```

**四个收集器写进了同一个 `ModelRunnerOutput` 的四个可选字段。** 这让「路由专家分布」「索引器 topk」「KV 权重版本」这些旁路能力不需要改主前向路径——**它们都是「前向结束后顺手取走」的**。代价是 `ModelRunnerOutput` 从一个「结果」变成了「结果 + 一堆可选观测」。

`no_copy_to_cpu = not get_schedule().disable_overlap_schedule` 这一句决定收集器要不要把数据拷回 CPU。**重叠调度下不拷**（因为 CPU 正在忙下一批），非重叠调度下拷——**同一份数据在两种调度模式下的可用时机不同**。

**`ModelRunnerOutput` 只有两个必填字段。**

```python
logits_output: Union[LogitsProcessorOutput, PPProxyTensors]
can_run_graph: bool
```

`logits_output` 的联合类型是关键：**流水线并行的中间 stage 没有 logits，只有要往下一 stage 传的张量**（`PPProxyTensors`）。所以「输出」在这里既可能是最终结果也可能是管道中间物。

`can_run_graph` 是**前向自己报告的「这次能不能用 CUDA 图」**，而不是外面猜的。后面三个收集器都把它当参数传进去（`can_run_graph=output.can_run_graph`），**说明旁路数据的采集方式取决于主前向走的是图还是 eager 路径**。

**`SamplingPrewarmResult` 是「预热时观测到的内存需求」。**

```python
@dataclass(frozen=True)
class SamplingPrewarmResult:
    sampling_input_bytes: int = 0
    sampling_headroom_bytes: int = 0
```

`frozen=True` + 两个默认 0 的字段，说明它是一个**纯返回值**（不可变、可缺省）。`prewarm_sampling` 提前跑一次采样路径，把要多少内存观测出来——**这是「先量再分配」而不是「先分配再报错」**，显存预算在大模型推理里是硬约束。

**`resolve_draft_attention_backend` 的 docstring 纠正了一个容易错的归属。**

> It belongs to the runner, not the process: target and draft coexist.

**注意力后端是 runner 级配置而不是进程级**——因为投机解码下 target 与 draft 两个 runner 并存，可能用不同后端。这条注释把「作用域」这件事写明了，而作用域搞错是配置类 bug 最常见的来源。

**`supports_sampling_observer` / `supports_forward_observer` 与对应的 setter 构成一对「能力门禁」。**

```python
@sampling_observer.setter
def sampling_observer(self, observer):
    if observer is not None and not self.supports_sampling_observer():
        raise ValueError("sampling observers are not supported by the configured sampling path")
    self._sampling_observer = observer
```

**赋值时校验而不是使用时校验**——错得早。而 `supports_sampling_observer` 的判据是「没开 dLLM 且没有投机算法」，`supports_forward_observer` 还额外要求「不是 draft worker 且不是 MLX 平台」。**把兼容性判定写成方法而不是散落的 if**，让「哪些路径支持观测」有一个可查询的答案。

**`ModelRunner.forward` 里 `self.forward_pass_id += 1` 是全类唯一的自增序号。** 它同时被 NVTX 区间名、专家分布记录、金丝雀（`single_forward_indices=[0]`）三处用到——**一个单调 ID 让三条独立的观测链能对齐到同一次前向**。

## 关键取舍

**源码事实：** `ForwardBatch` 必填字段七个，其余按「借用 GPU 张量 / 按值配置 / CPU 镜像」三组标注，注释明确说这些是 `ScheduleBatch` 的别名引用。

**源码事实：** 代码里有一条 FIXME 承认借用模型是过渡态，计划改成「FB 自有拷贝」并新开一组「Forward-resolved snapshot」。

**源码事实：** `init_new` 声明「must not mutate ScheduleBatch」，但紧接着对 `batch.seq_lens_sum` 做了一次回填，注释说明这是为 `seq_lens` 系列字段将来移除而暂时容忍的例外。

**源码事实：** `capture_hidden_mode=None` 表示取「服务端配置的模式与请求模式的最大值」，目的是让不同请求共用一张 CUDA 图。

**源码事实：** decode 与 idle 模式下 `extend_seq_lens` / `extend_prefix_lens` / `extend_logprob_start_lens` 置 `None` 而非 0。

**源码事实：** `forward` 用五个上下文包裹，其中三处是条件式 `nullcontext()`；`record_ctx` 在 draft worker 上禁用专家记录，与 `recorder.with_forward_pass` 的开启互相抵消，判断依据是 `self.is_draft_worker` 而非批的模式。

**源码事实：** `_forward_raw` 之后有四个旁路收集器依次调用（专家放置、路由专家捕获、索引器 topk、KV 权重版本），全部写入 `ModelRunnerOutput` 的可选字段。

**源码事实：** `no_copy_to_cpu` 的取值是 `not get_schedule().disable_overlap_schedule`。

**源码事实：** `ModelRunnerOutput.logits_output` 是 `LogitsProcessorOutput | PPProxyTensors` 的联合类型；`can_run_graph` 由前向自己报告并传给各收集器。

**源码事实：** `resolve_draft_attention_backend` 的 docstring 明确「注意力后端属于 runner，不属于进程」。

**源码事实：** 观测器的 setter 在赋值时校验能力，不满足直接抛 `ValueError`。

**架构推论：** 「借用张量 + 靠调用方保证时序」是一种**性能优先的所有权模型**。复制一份 `seq_lens` 只有几百字节，但复制 `out_cache_loc` 这种每步都变的索引张量会在热点路径上凭空多一次拷贝与同步。代价是所有跨流访问点都必须显式排序——`_reset_new_request_rows` 那条注释就是这份代价的账单。

**架构推论：** 「必填七个 + 几十个可选」的结构说明 `ForwardBatch` 承担了**三种不同生命周期的数据**：每步都变的核心张量、每批不变的配置、以及只对特定模型/特性有意义的扩展位。把它们塞进一个 dataclass 让调用点十分简短，但代价是**任何一处拼错字段名都只会在很深的地方炸**，且无法从类型上看出「这个模式下哪些字段必须非空」。

**架构推论：** 「输出 = 主结果 + N 个可选旁路」让扩展性极好但模糊了「结果」的语义。当 `ModelRunnerOutput` 里四个字段都是可选观测时，**调用方无法从类型上判断「这个字段是 None 是因为没开这个特性，还是因为开了但这次没数据」**。这与指标那套「用 None 表达未采集」是同一个问题，只是这里没有合理解法。

**架构推论：** 「赋值时校验能力」比「使用时校验」更值得推广。观测器这类可选能力的赋值通常发生在启动期，而使用发生在每步——**把校验放在赋值处，等于把错误从高频路径挪到低频路径**，且失败时能立刻定位到是谁配错了。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/model_executor/model_runner.py` | `ModelRunner` | 模型执行器主体：初始化、加载、前向、采样 |
| `python/sglang/srt/model_executor/model_runner.py` | `ModelRunner.forward` | 五层上下文包裹的一次前向 + 旁路收集 |
| `python/sglang/srt/model_executor/model_runner.py` | `ModelRunner._forward_raw` | 真正的前向调用（图或 eager） |
| `python/sglang/srt/model_executor/model_runner.py` | `ModelRunner._reset_new_request_rows` | 在 forward 流上显式排在行复用重置之后 |
| `python/sglang/srt/model_executor/model_runner.py` | `ModelRunner.sample` | 采样入口 |
| `python/sglang/srt/model_executor/model_runner.py` | `ModelRunner.prewarm_sampling` | 提前跑采样路径以观测内存需求 |
| `python/sglang/srt/model_executor/model_runner.py` | `ModelRunnerOutput` | 前向输出：主结果 + 可选旁路 |
| `python/sglang/srt/model_executor/model_runner.py` | `SamplingPrewarmResult` | 采样预热的内存观测结果 |
| `python/sglang/srt/model_executor/model_runner.py` | `resolve_draft_attention_backend` | draft runner 的后端归属 |
| `python/sglang/srt/model_executor/forward_batch_info.py` | `ForwardBatch` | 前向输入：三组来源的字段集合 |
| `python/sglang/srt/model_executor/forward_batch_info.py` | `ForwardBatch.init_new` | 从 `ScheduleBatch` 组装前向输入 |
| `python/sglang/srt/model_executor/forward_batch_info.py` | `ForwardBatch.mark_forward_metadata_ready` | 标记元数据就绪（含 replan 等价判断） |
| `python/sglang/srt/model_executor/forward_batch_info.py` | `ForwardBatch.prepare_mlp_sync_batch` | DP 下的跨 rank token 对齐 |
| `python/sglang/srt/model_executor/forward_batch_info.py` | `ForwardBatch.compute_spec_mrope_positions` | 投机解码下的 mrope 位置计算 |
| `python/sglang/srt/model_executor/forward_batch_info.py` | `NgramEmbeddingInfo` | ngram 嵌入的批内索引结构 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/model_executor/model_runner.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/model_executor/model_runner.py)
- [sglang 源码：python/sglang/srt/model_executor/forward_batch_info.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/model_executor/forward_batch_info.py)
- [sglang 文档：核心架构与执行流程](https://docs.sglang.ai/advanced_features/server_arguments.html)

## 与主核 / AI 的关系

「调度批 → 前向批」这一层翻译与主核里「执行器元组 → 存储层访问」是同一个位置：**逻辑单元与物理执行之间的边界**。主核的 `Plan` 描述「要读哪些行」，存储层把它变成「要读哪些页」；`ScheduleBatch` 描述「哪些请求这一轮推进」，`ForwardBatch` 把它变成「要算哪些张量」。**共同的复杂度都在「借用还是复制」这个选择上。**

**借用张量 vs 主核的缓冲页（buffer pin）。** 主核从共享缓冲区取一个页，会 `pin` 住它防止被换出，用完 `unpin`。sglang 的 `ForwardBatch` 直接别名引用调度批的张量，**没有 pin 机制，靠时序保证**。差别在于主核的并发来自多个后端进程（必须显式同步），sglang 的两个流在同一进程内、由同一段 Python 代码顺序发起。**同进程内的顺序性可以替代锁，但一旦引入 CUDA graph 或异步流，顺序就不再由 Python 语句顺序保证**——这就是那条 `_reset_new_request_rows` 注释存在的原因。

**「必填 + 大量可选」vs 主核的 `TupleTableSlot`。** 执行器槽位也是「描述符 + 可选字段」，但数据库用 `tts_isnull` 位图显式区分「这个字段是 NULL」与「这个字段没定义」两件事。sglang 的 `Optional[...] = None` 只能表达前者。**在需要「未定义」与「为空」严格区分的场景，Python 的可选类型不够用，必须自己加一层标记。**

对 agent 工程最直接的价值有四条。其一：**「借用大数据、复制小配置」是基于成本的理性选择**，但必须在每个跨流访问点显式排序，不能靠「反正 Python 是顺序执行的」侥幸。其二：**规则写在注释里但要立刻标注已知例外与迁移计划**——`init_new` 那条「不能改调度批」加「暂时容忍一处回填」的写法，比假装没有例外更可信。其三：**可选能力的赋值要在赋值时校验**，把错误从高频路径挪到启动期。其四：**「取所有请求需求的最大值」能让多个请求共用一张编译图**，这在需要按形状编译图的系统里是通用手法。
