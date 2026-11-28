---
project: sglang
feature: tokenizer-manager
title: 分词器管理器
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/managers/tokenizer_manager.py
    symbols: [TokenizerManager, ReqState]
  - path: python/sglang/srt/managers/multi_tokenizer_mixin.py
    symbols: [MultiTokenizerRouter, MultiDetokenizerRouter]
---

# 分词器管理器

## 一句话职责

`TokenizerManager` 是**唯一同时连接「文本」和「token」两侧**的组件：它把 HTTP 请求变成 token id 推给调度器，把调度器回来的 token id 转成文本推回调用方，并为每个 `rid` 维护一份 `ReqState` 来记住「已经收到哪些、还差什么」；`MultiTokenizerRouter` 则在多 worker 部署里替它做「收口到一个上游、扇出到 N 个下游」的路由。

## 机制是什么

sglang 把「文本 ↔ token」这一层单独抽成进程，于是 `TokenizerManager` 是**唯一持有 tokenizer 对象、且同时与调度器双向通信的进程**。这个位置决定了它必须同时回答四个问题，而每一个都不轻松：

1. **请求怎么变 token**：一批 prompt 要切分、要检测输入格式、要做多模态预处理、要校验长度与采样参数，还要处理 `input_ids` 与 `text` 二选一。
2. **token 怎么变回文本**：这里它**不自己 detokenize**——它把 token 交给 `DetokenizerManager`，再从第二条通道把文本收回来。**两条通道（上行到调度器、下行从 detokenizer）是分开的**。
3. **每个请求记住什么**：`ReqState` 有四十多个字段，从 `out_list`（待发出的输出块）到 `decode_ids`（增量解码状态）到 `lora_released`（幂等释放标记）。
4. **多 worker 时谁收口**：`tokenizer_worker_num > 1` 时，N 个 `TokenizerManager` 进程都在做同样的文本工作，但它们**不能各自与调度器和 detokenizer 建连**（否则调度器要 N 份下行通道、detokenizer 要 N 份上行通道）。于是有一个 `MultiTokenizerRouter` 进程顶替公共地址。

**核心困境是「请求身份」和「传输身份」不是一回事。** 一个 `rid` 是业务身份（在 `rid_to_state` 里唯一），而消息要送到哪个 worker 是**传输身份**（`http_worker_ipc`）。`ReqState` 里不存这个——它被**贴在消息上**（`stamp_http_worker_ipc`）。于是任何「重发」「批量」「扇出」的动作都必须自己带上这条信息，否则响应会回到错误的 worker。

## 怎么实现的

**`ReqState` 的字段分成四组，而分组方式是「什么时候被谁写」。**

```python
@dataclasses.dataclass
class ReqState:
    """Store the state a request."""

    out_list: List[Dict[Any, Any]]
    finished: bool
    event: asyncio.Event
    obj: Union[GenerateReqInput, EmbeddingReqInput]

    # For performance metrics
    time_stats: APIServerReqTimeStats
    last_completion_tokens: int = 1
    # The latest stats the scheduler sent; see RequestOutputStats for when.
    request_stats: Optional[RequestOutputStats] = None
    ttft_observed: bool = False

    dispatched: bool = False
    abort_sent: bool = False
    # obj.input_ids was dropped after dispatch, so the request cannot be dumped.
    prompt_released: bool = False
    # Held at generate_request's pause gate; an abort_all leaves it to run
    # after the pause.
    waiting_at_pause_gate: bool = False

    # Prevent duplicate releases after completion or ownership transfer.
    lora_released: bool = False

    # For streaming output
    last_output_offset: int = 0
```

**四处：**

1. **前四个字段无默认值**，是「一个请求必须有」的东西：输出队列、完成标志、唤醒事件、原请求对象。**其余全是带默认值的开关与累积器**——于是「默认值就是新建请求的状态」。
2. **`dispatched` / `abort_sent` 组合出一个三态**：`(False, False)` 未派发、`(True, False)` 派发了、`(False, True)` 派发前就被 abort、`(True, True)` 派发后被 abort。**`_wait_one_response` 里的判断正是依赖这个组合**（见下）。
3. **`prompt_released` 的注释说明了一个不可逆动作**：「obj.input_ids was dropped after dispatch, so the request cannot be dumped」。**为了省内存把 `input_ids` 置 `None`，代价是崩溃转储拿不到 prompt。** 这个字段就是那个代价的记账。
4. **`lora_released` 的注释是「Prevent duplicate releases after completion or ownership transfer」** ——「ownership transfer」说明 LoRA 的释放在某些路径上会被移交（`_release_lora_once` 返回一个 `asyncio.Task`），所以需要一个标记防止两边都释放。

**文本累积是「惰性拼接」，而不是每步重建字符串。**

```python
text: str = ""
text_chunks: List[str] = dataclasses.field(default_factory=list)

def append_text(self, chunk: str):
    if chunk:
        self.text_chunks.append(chunk)

def get_text(self) -> str:
    if self.text_chunks:
        self.text += "".join(self.text_chunks)
        self.text_chunks.clear()
    return self.text
```

**三处：**

1. **`append_text` 只进 list，`get_text` 才拼接** ——于是「累积 N 个块」是 O(N) 的 list append，而「取全文」是一次 `join`。**若每步都 `self.text += chunk`，累积就是 O(N²) 的字符串拷贝。**
2. **`get_text` 拼接后清空 `text_chunks`** ——于是 `self.text` 是「已拼接的部分」、`text_chunks` 是「未拼接的尾巴」。**两个容器分担一个逻辑值，任何直接读 `self.text` 的代码都会漏掉尾巴**（`get_crash_dump_output` 里用的是 `if self.text or self.text_chunks:` 加 `self.get_text()`，是对的）。
3. **同一个模式在 `DetokenizeState` 里也有一份**（`decoded_text` + `decoded_text_chunks` + `appended_decoded_text_len`）——**两个进程各自维护一份「惰性累积」，因为它们各自都需要避免 O(N²)。**

**`ReqState` 的后半段是十几对 `val` / `idx` 列表，它们的分工是「数值与索引分开存」。**

```python
input_token_logprobs_val: List[float] = dataclasses.field(default_factory=list)
input_token_logprobs_idx: List[int] = dataclasses.field(default_factory=list)
output_token_logprobs_val: List[float] = dataclasses.field(default_factory=list)
output_token_logprobs_idx: List[int] = dataclasses.field(default_factory=list)
input_top_logprobs_val: List[List[float]] = dataclasses.field(default_factory=list)
input_top_logprobs_idx: List[List[int]] = dataclasses.field(default_factory=list)
...
```

**三处：**

1. **`token_logprobs` 是「一维 val + 一维 idx」，`top_logprobs` 是「二维 val + 二维 idx」** ——因为 top-k 每个位置有 k 个候选。**这个形状差异决定了下游要不要展平。**
2. **用 `_val` / `_idx` 而不是「`List[Tuple[float, int]]`」** ——**为了让调度器侧能把它们当**并行的扁平数组**传输**（`app_config` 式的零拷贝思路）。代价是「两个列表必须同步增长」，任何只 append 一个的地方都会静默错位。
3. **`customized_info_accumulated` 与 `customized_info_reported_keys` 是一对**：

```python
customized_info_accumulated: Dict[str, List[Any]] = dataclasses.field(default_factory=dict)
# Accumulated keys written to meta_info. Cumulative streams re-report only
# these, so a subclass can accumulate values it keeps out of responses.
customized_info_reported_keys: Set[str] = dataclasses.field(default_factory=set)
```

**「accumulate 但不 report」** ——于是子类可以累积内部统计（用于指标）而不把它塞进每个响应块。**这是一个「累积」与「暴露」分离的正确设计**，而它的代价是「两份状态要一致维护」。

**`TokenizerManager.__init__` 的初始化顺序有一句注解解释了为什么某一项必须最后。**

```python
# Init the CUDA IPC transport for GPU-resident embedding overrides
self.init_positional_embeds_transport()

# Construct this last so later initialization failures cannot orphan
# the transport's recycler thread.
self.cuda_vmm_feature_transport = CudaVmmFeatureTransport(
    self.server_args, self.mm_processor
)

self.maybe_init_router_registration()
```

**三处：**

1. **`cuda_vmm_feature_transport` 放在最后** ——因为它起一个**回收线程**，而若之后还有初始化步骤失败，这个线程就没有 owner 去停它。**「先建可失败的、后建带背景线程的」是资源初始化的一般顺序。** 注释把这个理由写清了。
2. **`maybe_init_router_registration()` 在它之后** ——因为它要向 router 注册（此时 transport 已就绪，注册后立刻可能收到请求）。
3. **`init_disaggregation(start_pd_bootstrap_service=self.tokenizer_ipc_name is None)`** ——**用一个字段是否为 `None` 决定要不要起服务**。而 `tokenizer_ipc_name` 在 `init_ipc_channels` 里被赋值：单 worker 模式设成 `None`、多 worker 模式设成真实地址。**于是「我是不是多 worker 模式」这个事实被编码成「某个字段是不是 None」**，而不是一个显式布尔。

**`init_ipc_channels` 用同一个分支同时决定「往哪发」和「我是谁」。**

```python
def init_ipc_channels(self, port_args: PortArgs):
    context = zmq.asyncio.Context(2)
    self.recv_from_detokenizer = get_zmq_socket(context, zmq.PULL, port_args.tokenizer_ipc_name, True)
    if get_serving().tokenizer_worker_num == 1:
        self.send_to_scheduler = get_zmq_socket(context, zmq.PUSH, port_args.scheduler_input_ipc_name, True)
        self.tokenizer_ipc_name = None
    else:
        # Use tokenizer_worker_ipc_name in multi-tokenizer mode
        self.send_to_scheduler = get_zmq_socket(context, zmq.PUSH, port_args.tokenizer_worker_ipc_name, False)
        self.tokenizer_ipc_name = port_args.tokenizer_ipc_name
```

**四处：**

1. **`recv_from_detokenizer` 绑的是 `port_args.tokenizer_ipc_name`** ——单 worker 时这就是「公共下行地址」；多 worker 时**它仍然是公共地址，但那个地址实际由 router 持有，worker 绑不上**。**注意这里没有分支：它无条件 `bind=True`（第三个参数 `True`）。** 多 worker 模式下 worker 的 `port_args.tokenizer_ipc_name` 已被 `_init_tokenizer_worker` 换成了私有临时地址，所以绑的是自己的私有地址。**这个「同一个字段在不同进程里含义不同」是整页最绕的地方。**
2. **`send_to_scheduler` 的目标在两种模式下不同** ——单 worker 直连 `scheduler_input_ipc_name`（且 `bind=True`），多 worker 发到 `tokenizer_worker_ipc_name`（`bind=False`，即连接而不是监听）。**`bind` 的语义差异对应「我是这条通道的拥有者」还是「我只是客户端」。**
3. **`self.tokenizer_ipc_name` 被当作「我是谁」的身份标记** ——`None` 表示单 worker，否则是本 worker 的下行地址。它随后被 `stamp_http_worker_ipc` 贴到每条消息上。
4. **`zmq.asyncio.Context(2)` 的 `2` 是 IO 线程数** ——两个通道（收 detokenizer、发调度器）各一个。

**`_dispatch_to_scheduler` 是**唯一**给消息盖章的地方，而盖章只在多 worker 模式下发生。**

```python
def _dispatch_to_scheduler(self, obj: Any) -> Optional[asyncio.Future]:
    if self.tokenizer_ipc_name is not None:
        stamp_http_worker_ipc(obj, self.tokenizer_ipc_name)
    return sock_send(self.send_to_scheduler, obj)

async def _async_dispatch_to_scheduler(self, obj: Any) -> None:
    if self.tokenizer_ipc_name is not None:
        stamp_http_worker_ipc(obj, self.tokenizer_ipc_name)
    await async_sock_send(self.send_to_scheduler, obj)
```

**三处：**

1. **同步与异步两个版本，逻辑完全相同** ——因为它们服务于两条不同的调用路径（Engine 的同步 API 与 HTTP 服务器的异步路径）。
2. **`stamp_http_worker_ipc` 是一个「往消息对象上写字段」的动作** ——于是**消息结构里必须有一个 `http_worker_ipc` 字段**（`BaseReq` 有，`BaseBatchReq` 有 `http_worker_ipcs`）。**这是「传输身份」被塞进「业务消息」的具体代价。**
3. **只在 `tokenizer_ipc_name is not None` 时盖章** ——单 worker 模式不需要，因为下行只有一条通道、谁都收得到。

**`generate_request` 是本页最完整的一段，它的顺序把「暂停闸门」「弹性缩容闸门」「模型更新读锁」「中断清理」串在一起。**

```python
async def generate_request(self, obj, request=None):
    self.auto_create_handle_loop()

    # Normalize the request
    obj.normalize_batch_and_arguments()
    self._set_default_priority(obj)
    if (isinstance(obj, GenerateReqInput) and obj.max_thinking_tokens is not None
            and not get_serving().enable_strict_thinking):
        raise ValueError("max_thinking_tokens requires the server to be launched with --enable-strict-thinking")

    self._validate_routed_dp_rank(obj)

    self._init_req_state(obj, request)
    request_states = {rid: self.rid_to_state[rid] for rid in ([obj.rid] if obj.is_single else obj.rid)}
    for state in request_states.values():
        state.waiting_at_pause_gate = True
    try:
        if get_disagg().language_only:
            self._handle_epd_disaggregation_encode_request(obj)

        # Log the request
        self.request_logger.log_received_request(obj, self.tokenizer, request)

        async with self.is_pause_cond:
            await self.is_pause_cond.wait_for(lambda: not self.is_pause)
            for state in request_states.values():
                state.waiting_at_pause_gate = False

        await self._await_elastic_shrink_gate(obj)
        # Again: a shrink may have narrowed the width while this request waited.
        self._validate_routed_dp_rank(obj)

        async with self.model_update_lock.reader_lock:
            await self._validate_and_resolve_lora(obj)
            ...
```

**七处：**

1. **`_init_req_state` 在所有闸门之前** ——所以「请求已登记」早于「请求被允许前进」。**这解释了 `waiting_at_pause_gate` 的必要性**：abort 可能在你等闸门时到来，而那时状态已存在。
2. **`waiting_at_pause_gate = True` 在 `try` 之前设置** ——因为 abort 路径要能看见它。注释（字段处）说「an abort_all leaves it to run after the pause」。
3. **暂停闸门用 `asyncio.Condition` 而不是 `Event`** ——`wait_for(lambda: not self.is_pause)` 会在 `notify_all` 后被重新求值。**于是「暂停期间到达的请求」会在恢复时一起放行。**
4. **`_validate_routed_dp_rank` 被调用两次** ——第二次带注释「a shrink may have narrowed the width while this request waited」。**这是一条「等待期状态可能变化」的重校验**，是本页最值得记的一处防御。
5. **`model_update_lock.reader_lock` 包住了 tokenize 与派发** ——**于是「换权重」与「新请求进入」互斥**。注意它是 `reader_lock`：多个请求可以并发，但权重更新（writer）要独占。
6. **`except BaseException` 里只做一件事：`_release_req_states_on_failure(request_states)`** ——注释解释了为什么必须做：「`_init_req_state` created a `rid_to_state` entry per (sub-)request up front. The normal remover is the scheduler-response path (`_handle_batch_output`), so a failure *before* a request reaches the scheduler ... would otherwise leak those entries forever.」
7. **`raise` 保留原异常** ——清理之后不吞。

**「已派发」与「未派发」的清理方式不同，而代码把这条区分写在了注释里。**

```python
# Drop undelivered states, but abort dispatched requests for scheduler-side
# cleanup.
self._release_req_states_on_failure(request_states)
```

**一处关键含义**：**未派发的请求只需删掉本地状态；已派发的必须发 `AbortReq` 让调度器回收 KV。** 若统一按「删本地状态」处理，调度器那边的请求会永远占着槽位——**一个只在异常路径上出现的泄漏。**

**`_wait_one_response` 里有一个「补发 abort」的补偿分支。**

```python
def _wait_one_response(self, obj, request=None, *, state=None):
    # Dispatch can yield until after a terminal response removes this RID.
    # Callers retain the original state so completion or RID reuse is safe.
    if state is None:
        state = self.rid_to_state[obj.rid]
    if (state.abort_sent and not state.dispatched
            and self.rid_to_state.get(obj.rid) is state):
        # Skipped by _skip_dispatch_if_aborted. Finish it here, once the
        # waiter holds its state, as the scheduler finishes a queued abort.
        self._handle_abort_req(AbortReq(rid=obj.rid))
    return self._stream_one_response(obj=obj, state=state, request=request)
```

**四处：**

1. **`rid_to_state.get(obj.rid) is state` 是身份比较而不是存在性检查** ——因为 `rid` 可能已被复用（新请求用同一个 `rid`）。**用 `is` 保证「还是我这一条」**，这是一个很细的正确性点。
2. **`abort_sent and not dispatched`** ——即「abort 在派发之前就到」。**这类请求被 `_skip_dispatch_if_aborted` 跳过了，所以调度器不知道它存在**；于是本地要模拟一次 abort 完成。
3. **注释「as the scheduler finishes a queued abort」** 说明了目的：让调用方看到与「调度器处理了一个已排队 abort」一致的行为。
4. **`state` 参数允许调用方传入** ——注释说「Callers retain the original state so completion or RID reuse is safe」。**于是函数自己不依赖 `rid_to_state` 的当前内容。**

**`_stream_one_response` 的等待逻辑有两套（有 HTTP 请求 / 无 HTTP 请求）。**

```python
try:
    if request is None:
        # Engine requests have no HTTP client to poll for disconnects.
        await state.event.wait()
    else:
        await asyncio.wait_for(state.event.wait(), timeout=_REQUEST_STATE_WAIT_TIMEOUT)
except asyncio.TimeoutError:
    if (request is not None and not obj.background and await request.is_disconnected()):
        self.abort_request(obj.rid)
        raise ValueError(f"Request is disconnected from the client side (type 1). Abort request {obj.rid=}")
    continue
```

**四处：**

1. **无 HTTP 请求时无限等** ——因为 Engine 调用没有「客户端断开」这个概念，只能等结果或被 abort。
2. **有 HTTP 请求时带超时轮询** ——超时不是错误，而是**检查断开的时机**（`continue` 继续等）。
3. **`not obj.background`** ——后台请求在客户端断开后仍应继续跑（这样才能「提交后台、稍后取结果」）。
4. **用 `raise ValueError` 而不是 `break`/`return`** ——注释说明「Use exception to kill the whole call stack and asyncio task」。**即用异常做「取消」信号**，因为调用栈里有多层 `async for`。

**取输出时先「原子排空」再决定用哪个。**

```python
# Drain all pending outputs atomically.
out_list = state.out_list
state.out_list = []
finished = state.finished
state.event.clear()

incremental_stream = is_stream and self.incremental_streaming_output
if incremental_stream and len(out_list) > 1:
    out = self._coalesce_streaming_chunks(out_list, obj.rid, state.customized_info_accumulated.keys())
else:
    out = out_list[-1]
    if is_stream and not incremental_stream and state.customized_info_reported_keys:
        ...
```

**四处：**

1. **「交换引用再清空」实现原子排空** ——`out_list` 与 `state.out_list = []` 之间没有 `await`，所以在单线程事件循环里是原子的。**但 `state.event.clear()` 在之后——若在 clear 之前有新的输出进来（不可能，因为没 await），会丢失唤醒。** 代码顺序是对的。
2. **增量流式下多个块要合并（`_coalesce_streaming_chunks`）** ——注释说「coalesce multiple queued chunks to avoid dropping token ids」。**因为增量块是「差分」，取最后一个会丢掉中间的差分。**
3. **非增量流式取 `out_list[-1]`** ——因为非增量块是「全量快照」，最后一个就是最新的。**同一个 `out_list` 在两种模式下语义完全不同。**
4. **`last_output_offset` 字段在 dataclass 里但这段代码没用** ——它属于更早的增量实现路径。**这是一处遗留字段。**

**`_stream_one_response` 末尾对「延迟文本」有一段解释。**

```python
# Resolve deferred text for non-incremental streaming.
# _handle_batch_output sets "text": None on intermediate chunks
# to avoid O(n) string rebuild per step (O(n^2) total).
if (is_stream and not incremental_stream and "text" in out and out["text"] is None):
    out["text"] = state.get_text()
```

**「`_handle_batch_output` 把中间块的 `text` 置 `None`」** ——于是上游明知「下游迟早要全文」，仍然选择「先不拼、等要发的时候再拼」。**这是一条跨函数的隐性协议**：`None` 不是「没有」，而是「请你自己拼」。

**`_result_dispatcher` 是一个类型到处理器的表，而其中两项是「故意忽略」。**

```python
self._result_dispatcher = TypeBasedDispatcher([
    (AbortReq, self._handle_abort_req),
    (OpenSessionReqOutput, self._handle_open_session_req_output),
    (UpdateWeightFromDiskReqOutput, self._handle_update_weights_from_disk_req_output),
    (FreezeGCReq, lambda x: None),
    # For handling case when scheduler skips detokenizer and forwards back to the tokenizer manager, we ignore it.
    (HealthCheckOutput, lambda x: None),
    # Same skip-detokenizer forwarding case as above.
    (ConfigureLoggingReq, lambda x: None),
    (ActiveRanksOutput, self.update_active_ranks),
    (ElasticScaleUpdateReq, self.forward_elastic_scale_update),
    (PauseContinueBroadcastReq, self._handle_pause_continue_broadcast),
])
```

**三处：**

1. **两条 `lambda x: None` 带同一个理由**：「scheduler skips detokenizer and forwards back to the tokenizer manager」。**即调度器有一条绕过 detokenizer 的直连路径，而这几个消息走那条路回来时 tokenizer 无事可做。** 用 `lambda` 而不是留空，是因为 dispatcher 要求每个类型都有处理器。
2. **`ConfigureLoggingReq` 在 tokenizer 侧被忽略，但在 `DetokenizerManager` 侧被真正处理**（`handle_configure_logging_req`）。**同一个消息类型在两个进程里一处理一忽略**，因为它按「谁能改」分工。
3. **`FreezeGCReq` 也是「忽略但必须注册」** ——否则 dispatcher 会把它当未知类型抛错。

**`is_healthy` 与三个属性 setter 用一个私有方法统一「变化时通知」。**

```python
def _set_engine_state_field(self, name: str, value: Any) -> None:
    if value == getattr(self, name, None):
        return
    setattr(self, name, value)
    self._notify_engine_state_changed()

@property
def server_status(self): return self._server_status
@server_status.setter
def server_status(self, value): self._set_engine_state_field("_server_status", value)
```

**三处：**

1. **`server_status` / `gracefully_exit` / `is_pause` 三个都是「属性 + setter → 同一个私有方法」** ——于是「状态变了就通知」这条规则只写一次。
2. **「值没变就不通知」的比较是 `==`** ——对枚举与布尔没问题，但若将来加一个「值语义相等但对象不同」的字段，这里会漏通知。
3. **`is_healthy` 用 `not self.gracefully_exit and self.server_status == ServerStatus.Up`** ——于是「正在启动」不算健康，「优雅退出中」不算健康。**而 `is_ready` 用的是另一个判据**（需要读实现才能确认差别）——**两个词（healthy / ready）在运维语境里含义不同，这里分别编码。**

**`MultiTokenizerRouter` 的 docstring 用三行写清了「两个方向」。**

```python
class MultiTokenizerRouter:
    """A router between tokenizer managers and the scheduler/detokenizer manager.

    Forward: tokenizer managers → router → scheduler.
    Backward: detokenizer manager → router → tokenizer managers.
    Also broadcasts pause/continue to all tokenizer managers for consistent is_pause state.
    """
```

**三处：**

1. **上前下两条通道，方向相反** ——于是 router 必须同时持有「从 worker 收」与「从 detokenizer 收」两个 PULL socket。
2. **`Context(3)`** ——比 worker 的 `2` 多一个：多出来的就是 `receive_from_worker`。
3. **router 自己起一个线程 + 一个独立 event loop**：

```python
self._loop = asyncio.new_event_loop()
self._thread = threading.Thread(target=self._run_loop, daemon=True)
self._thread.start()
self._task = asyncio.run_coroutine_threadsafe(print_exception_wrapper(self.router_worker_obj), self._loop)
self._handle_task = asyncio.run_coroutine_threadsafe(print_exception_wrapper(self.handle_loop), self._loop)
```

**「两个协程跑在自己的循环里」** ——于是 `dispatch_to_scheduler` 可以从外部线程安全地投递：

```python
def dispatch_to_scheduler(self, obj: BaseReq) -> None:
    try:
        asyncio.run_coroutine_threadsafe(
            async_sock_send(self.send_to_scheduler, obj, flags=zmq.NOBLOCK),
            self._loop,
        ).result()
    except zmq.Again:
        logger.warning(f"No scheduler is connected; dropped {type(obj).__name__}.")
```

**`NOBLOCK` + 捕获 `zmq.Again`** ——**「没有调度器连着」被降级成一条 warning 而不是异常。** 这是一个「启动期容错」的选择：router 可能先于调度器就绪。

**`print_exception_wrapper` 是「异步协程异常的最后兜底」，而它的动作很激烈。**

```python
async def print_exception_wrapper(func):
    """
    Sometimes an asyncio function does not print exception.
    We do another wrapper to handle the exception.
    """
    try:
        await func()
    except Exception:
        logger.error(f"MultiTokenizerRouter hit an exception: {traceback.format_exc()}")
        kill_process_tree(os.getpid(), include_parent=True)
        sys.exit(1)
```

**三处：**

1. **`kill_process_tree(os.getpid(), include_parent=True)`** ——**把自己和父进程一起杀掉。** 理由是「router 死了整个服务就没用了」，留着半死的进程只会让请求永远等不到响应。**这是一个激进的选边：宁可全崩，不要静默卡死。**
2. **docstring 说的是真实问题**：「Sometimes an asyncio function does not print exception」——**未被 `await` 的协程异常会被 event loop 吞掉**（只有 GC 时才 warning），所以必须显式包一层。
3. **`sys.exit(1)` 在 `kill_process_tree` 之后** ——可能执行不到（进程已被杀），但作为「若杀失败则退出」的兜底。

**`DispatchToScheduler` 的 `await_zmq_send(sock_send(...), mark_forwarded)` 处理「发出去但没确认」的情况。**

```python
forwarded = False

def mark_forwarded():
    nonlocal forwarded
    forwarded = True

try:
    await await_zmq_send(sock_send(self.send_to_scheduler, recv_obj), mark_forwarded)
finally:
    if not forwarded:
        discard_shm_features(recv_obj)
```

**三处：**

1. **`sock_send` 返回一个 future，`await_zmq_send` 等它并回调 `mark_forwarded`** ——于是「确认发出」是一个显式事件。
2. **`finally` 里若没发出去就 `discard_shm_features(recv_obj)`** ——**消息里可能挂着共享内存句柄（多模态特征）**，发不出去就必须还回去，否则泄漏。
3. **这个模式只在 router 的转发路径上出现** ——因为只有这里存在「消息在我手里、可能发不出去」的中间态。**worker 侧直接 `sock_send` 不等确认**，因为它没有 shm 要还。

**`MultiDetokenizerRouter` 的路由键是 `rid` 的 CRC32，而 docstring 解释了为什么不能用别的。**

```python
class MultiDetokenizerRouter:
    """Route scheduler outputs to one of N DetokenizerManager workers.

    Each request is pinned to a worker by hashing its ``rid`` with ``zlib.crc32``
    (deterministic across runs), so all outputs of a rid land on the same
    detokenizer and ``detokenize_state_table`` stays consistent. The route cannot
    be the key: only some outputs of a request carry its ``http_worker_ipc``.
    """
```

**四处：**

1. **路由键必须是「一个请求生命周期内不变、且送达时一定存在」的字段** ——`rid` 满足，`http_worker_ipc` 不满足（「only some outputs of a request carry its `http_worker_ipc`」）。
2. **`crc32` 而不是 Python 的 `hash()`** ——因为 `hash()` 对字符串带随机盐（`PYTHONHASHSEED`），**跨进程/跨重启不稳定**。**而这里需要「所有输出落到同一个 detokenizer」，同一个进程内 `hash` 也行——但 docstring 说「deterministic across runs」，说明还有「重启后行为一致」的诉求（便于复现与调试）。**
3. **`detokenize_state_table` 是「按 rid 的状态」** ——所以「同一个 rid 的所有输出必须到同一个 detokenizer」是硬约束，否则增量解码状态会对不上。
4. **`_pick` 一行**：`self.ipc_name_list[zlib.crc32(key.encode()) % self.num_workers]` ——取模分片。

**控制消息与空批必须广播，而普通消息按 rid 路由。**

```python
def event_loop(self):
    while True:
        recv_obj = sock_recv(self.recv_from_scheduler)

        # Control messages must reach every detokenizer process.
        if isinstance(recv_obj, (FreezeGCReq, ConfigureLoggingReq)):
            for ipc in self.ipc_name_list:
                self._send(ipc, recv_obj)
            continue

        # Single request: route like the batch items of the same rid.
        if isinstance(recv_obj, BaseReq):
            assert recv_obj.rid is not None, f"Single req {type(recv_obj).__name__} has no rid"
            self._send(self._pick(recv_obj.rid), recv_obj)
            continue

        # Batch request.
        if isinstance(recv_obj, BaseBatchReq):
            # Idle/no-op batch (rids=[]): broadcast to all detokenizers
            if not recv_obj.rids:
                for ipc in self.ipc_name_list:
                    self._send(ipc, recv_obj)
                continue
            self._send_batch(recv_obj)
            continue

        raise ValueError(f"MultiDetokenizerRouter got unsupported type {type(recv_obj)}")
```

**五处：**

1. **三类特例：控制消息（广播）、单请求（按 rid）、批（拆开按 rid）** ——第四类直接 `raise`。**这是「白名单分派」：新增消息类型必须显式处理，否则启动即失败。**
2. **空批广播** ——`rids=[]` 是「idle batch」（调度器没排出批时的空消息）。**若不广播，某些 detokenizer 会以为上游停了。**
3. **`assert recv_obj.rid is not None`** ——单请求必须有 `rid`，否则无法路由。**这是一个「类型不保证的不变量用断言兜住」的例子。**
4. **`_send_batch` 先试 `_split_batch_by_key`，失败则逐行拆** ——

```python
targets = [self._pick(rid) for rid in recv_obj.rids]
grouped = _split_batch_by_key(recv_obj, targets)
if grouped is None:
    ipcs = recv_obj.http_worker_ipcs
    for index, target in enumerate(targets):
        one = _handle_output_by_index(recv_obj, index)
        if one is recv_obj:
            raise TypeError(f"Cannot split {type(recv_obj)}")
        one.http_worker_ipcs = None if ipcs is None else [ipcs[index]]
        self._send(target, one)
    return
for target, output in grouped:
    self._send(target, output)
```

**「整批拆成按目标分组」是快路径，「逐行拆」是兜底。** 而逐行拆分时**必须把 `http_worker_ipcs` 也切成一元列表**——否则下游 `_route_rows` 会拿到整批的 IPC 列表而取错位置。**这是一处「拆批时必须同步拆所有 per-row 字段」的细节**，而 `_NOT_SPLIT_FIELDS` / `_UNCHECKED_LENGTH_FIELDS` 两个 frozenset 正是为了自动判断哪些字段能拆、哪些不能。

**`MultiDetokenizerRouter` 的进程入口在异常时也杀父进程。**

```python
def run_multi_detokenizer_router_process(ipc_name_list, server_args, port_args, *, enable_metrics):
    kill_itself_when_parent_died()
    setproctitle.setproctitle("sglang::detokenizer_router")
    configure_logger(server_args)
    parent_process = psutil.Process().parent()

    router = None
    try:
        if enable_metrics:
            start_cpu_monitor_thread("detokenizer_router")
        router = MultiDetokenizerRouter(ipc_name_list, port_args)
        router.event_loop()
    except Exception:
        logger.error(f"MultiDetokenizerRouter hit an exception: {traceback.format_exc()}")
        if router is not None:
            router.socket_mapping.clear_all_sockets()
        parent_process.send_signal(signal.SIGQUIT)
```

**四处：**

1. **`kill_itself_when_parent_died()`** ——父进程死了自己也退，避免孤儿进程持有 IPC 地址。
2. **异常时 `parent_process.send_signal(signal.SIGQUIT)`** ——**发 SIGQUIT 而不是让父进程继续跑**。SIGQUIT 通常触发 core dump 或优雅退出，**这是一个「子进程坏了要拖父进程一起走」的策略**。
3. **`router.socket_mapping.clear_all_sockets()`** ——把所有出向 socket 关掉，让对端（detokenizer worker）立刻感知断连。
4. **`start_cpu_monitor_thread` 只在 `enable_metrics` 时** ——监控线程是可选开销。

**共享内存是「多 worker 加入同一引擎」的唯一通道。**

```python
def write_data_for_multi_tokenizer(port_args, server_args, scheduler_info):
    """Write args information to share memory for multi-tokenizer"""
    main_pid = get_main_process_id()
    current_pid = os.getpid()
    logger.info(f"main process ID: {main_pid}, current process ID: {current_pid}")
    args = (port_args, server_args, scheduler_info)
    args_shm = write_to_shared_memory(args, f"multi_tokenizer_args_{current_pid}")
    args_shm.close()
    return args_shm
```

**四处：**

1. **名字用 `current_pid` 而不是 `main_pid`** ——于是「谁写的」由名字标明。而 `attach_tokenizer_worker` 读的是 `f"multi_tokenizer_args_{parent_pid}"`——**即调用方要传「父进程 pid」，而不是自己的**。**两个函数对「用谁的 pid」取了不同口径，靠调用点约定对齐。**
2. **`get_main_process_id()` 用 `multiprocessing.current_process()._parent_pid`** ——**下划线属性是 CPython 私有字段**。这是一个脆弱依赖。
3. **`pickle.dumps` 整个三元组** ——`port_args` / `server_args` / `scheduler_info` 一起走共享内存。**于是新加入的 worker 不需要任何命令行参数，只要有 pid 就能找到全部上下文。**
4. **`write_to_shared_memory` 会在容量不足时 unlink 重建** ——

```python
try:
    shm = shared_memory.SharedMemory(name=name)
    if shm.size < size:
        shm.close()
        shm.unlink()
        shm = shared_memory.SharedMemory(create=True, size=size, name=name)
except FileNotFoundError:
    shm = shared_memory.SharedMemory(create=True, size=size, name=name)
```

**「先按名字打开、不够大就删掉重建」** ——处理「同名共享内存已存在但太小」。**而 `read_from_shared_memory` 里 `pickle.loads(bytes(shm.buf))` 读的是**整个 buffer**（含尾部未写区域），说明写入时没有长度头——**这依赖 pickle 能忽略尾随垃圾字节**，实际上 `pickle.loads` 遇到多余数据会报错。**这是一个潜在缺陷**（除非 buffer 恰好等于序列化长度：`create=True, size=size` 恰好是 size，`buf[:size] = serialized` 填满，所以凑巧成立）。

**`SocketMapping` 在 router 与 detokenizer 两侧都被用，它是一个「按 ipc 名缓存 PUSH socket」的表。**

```python
class SocketMapping:
    def __init__(self):
        self._zmq_context = zmq.Context()
        self._mapping: Dict[str, zmq.Socket] = {}

    def _register_ipc_mapping(self, ipc_name: str, is_tokenizer: bool):
        type_str = "tokenizer" if is_tokenizer else "detokenizer"
        if ipc_name in self._mapping:
            logger.warning(f"{type_str} already registered {ipc_name=}, skipping...")
            return
        socket = get_zmq_socket(self._zmq_context, zmq.PUSH, ipc_name, False)
        self._mapping[ipc_name] = socket

    def send_output(self, ipc_name: str, output: Any, is_tokenizer: bool = False):
        if ipc_name is None:
            # Some unhandled cases
            logger.warning(f"IPC name is None, output type={type(output)}, skipping...")
            return
        if ipc_name not in self._mapping:
            self._register_ipc_mapping(ipc_name, is_tokenizer=is_tokenizer)
        sock_send(self._mapping[ipc_name], output)
```

**四处：**

1. **懒注册** ——第一次往某个 ipc 名发送时才建 socket。**于是 router 不必预先知道有哪些 worker。**
2. **`ipc_name is None` 时只 warning 并丢弃输出** ——注释「Some unhandled cases」。**这是一个静默丢结果的路径**，只在单 worker 模式下正常（那里不会走这个类）。
3. **`is_tokenizer` 只影响日志文案** ——**socket 类型与行为完全相同**。于是这个参数是一个「为了诊断」的标签，不是配置。
4. **PUSH socket 的 `bind=False`** ——router 是客户端，连到已经存在的 worker 端点。**这与 worker 侧「持有公共地址」形成配对。**

**`MultiHttpWorkerDetokenizerMixin` 是 detokenizer 在多 worker 模式下的第二个事件循环。**

```python
class MultiHttpWorkerDetokenizerMixin:
    def multi_http_worker_event_loop(self: DetokenizerManager):
        ...
```

**从 `run_detokenizer_process` 的分支可以看出两者的关系：**

```python
if get_serving().tokenizer_worker_num == 1:
    manager.event_loop()
else:
    manager.multi_http_worker_event_loop()
```

**「单 worker 用一条 PUSH 回公共地址；多 worker 用 `SocketMapping` 按 `http_worker_ipc` 分发」** ——于是 `init_ipc_channels` 里那句注释成立：「the single `send_to_tokenizer` socket is unused」。

## 关键取舍

**源码事实：** `ReqState` 里四个无默认值字段（`out_list` / `finished` / `event` / `obj`）加四十余个带默认值字段；文本用 `text` + `text_chunks` 惰性拼接（`append_text` 只 append，`get_text` 才 join 并清空）。

**源码事实：** `ReqState` 的 `prompt_released` 注释说明「obj.input_ids was dropped after dispatch, so the request cannot be dumped」；`lora_released` 注释「Prevent duplicate releases after completion or ownership transfer」。

**源码事实：** `TokenizerManager.init_ipc_channels` 用 `tokenizer_worker_num == 1` 决定：单 worker 时 `send_to_scheduler` 绑 `scheduler_input_ipc_name`（bind=True）且 `tokenizer_ipc_name = None`；多 worker 时绑 `tokenizer_worker_ipc_name`（bind=False）且 `tokenizer_ipc_name = port_args.tokenizer_ipc_name`；`recv_from_detokenizer` 无条件绑 `port_args.tokenizer_ipc_name`（多 worker 模式下该值已被换成本 worker 的私有临时地址）。

**源码事实：** `_dispatch_to_scheduler` / `_async_dispatch_to_scheduler` 仅在 `tokenizer_ipc_name is not None` 时 `stamp_http_worker_ipc(obj, ...)`。

**源码事实：** `generate_request` 的顺序是：`auto_create_handle_loop` → `normalize_batch_and_arguments` → `_set_default_priority` → `max_thinking_tokens` 前置校验 → `_validate_routed_dp_rank` → `_init_req_state` → 置 `waiting_at_pause_gate=True` → `log_received_request` → 暂停闸门（`is_pause_cond` + `wait_for`，放行后清除 gate 标记）→ `_await_elastic_shrink_gate` → **再次** `_validate_routed_dp_rank`（注释：a shrink may have narrowed the width while this request waited）→ `model_update_lock.reader_lock` 内做 LoRA 解析与 tokenize/派发 → `except BaseException` 调 `_release_req_states_on_failure` 后 `raise`。

**源码事实：** `_wait_one_response` 在 `state.abort_sent and not state.dispatched and self.rid_to_state.get(obj.rid) is state` 时本地补一次 `_handle_abort_req(AbortReq(rid=obj.rid))`（注释：Skipped by _skip_dispatch_if_aborted）。

**源码事实：** `_stream_one_response` 无 HTTP 请求时无限 `await state.event.wait()`；有请求时 `asyncio.wait_for(..., timeout=_REQUEST_STATE_WAIT_TIMEOUT)` 并在超时后检查 `request.is_disconnected()`（跳过 `obj.background`），断开时 `abort_request` 后 `raise ValueError`；取输出时「交换 `state.out_list` 引用 → `finished` → `event.clear()`」，增量流式多块要走 `_coalesce_streaming_chunks`，非增量流式取 `out_list[-1]` 并在 `text is None` 时用 `state.get_text()` 补全。

**源码事实：** `_result_dispatcher` 把 `FreezeGCReq` / `HealthCheckOutput` / `ConfigureLoggingReq` 注册成 `lambda x: None`（注释：scheduler skips detokenizer and forwards back to the tokenizer manager, we ignore it）；`ConfigureLoggingReq` 在 `DetokenizerManager` 侧被真正处理。

**源码事实：** `_set_engine_state_field` 先比较再赋值再通知；`server_status` / `gracefully_exit` / `is_pause` 三个属性都走它；`is_healthy` = `not gracefully_exit and server_status == ServerStatus.Up`。

**源码事实：** `MultiTokenizerRouter` 起独立线程 + 独立 event loop，`Context(3)`（多一个 `receive_from_worker`），两个协程包在 `print_exception_wrapper` 里（异常时 `kill_process_tree(os.getpid(), include_parent=True)` 再 `sys.exit(1)`）；`dispatch_to_scheduler` 用 `zmq.NOBLOCK` 并把 `zmq.Again` 降级为 warning；转发路径用 `await_zmq_send(..., mark_forwarded)`，`finally` 里未发出则 `discard_shm_features(recv_obj)`。

**源码事实：** `MultiTokenizerRouter.router_worker_obj` 对 `TokenizerWorkerRegistrationReq` 收集 `all_worker_ipcs`；对 `PauseGenerationReqInput` / `ContinueGenerationReqInput` 先向所有 worker 广播 `PauseContinueBroadcastReq`，再转发给调度器（`mode == "abort"` 时跳过转发，注释：Skip for abort mode which drains via polling）。

**源码事实：** `MultiDetokenizerRouter` 用 `zlib.crc32(rid) % num_workers` 选 worker（docstring：deterministic across runs；The route cannot be the key: only some outputs of a request carry its http_worker_ipc）；`event_loop` 对 `FreezeGCReq` / `ConfigureLoggingReq` 广播、对 `BaseReq` 断言 `rid is not None` 后按 rid 路由、对空 `rids` 的 `BaseBatchReq` 广播、其余 `raise ValueError`；`_send_batch` 先试 `_split_batch_by_key`（按目标分组快路径），失败则逐行 `_handle_output_by_index` 并把 `http_worker_ipcs` 切成一元列表（`one is recv_obj` 时 `raise TypeError`）。

**源码事实：** `run_multi_detokenizer_router_process` 异常时清 socket 并向父进程 `send_signal(signal.SIGQUIT)`；`SocketMapping` 懒注册 PUSH socket，`ipc_name is None` 时只 warning 并丢弃；`write_to_shared_memory` 在已存在但过小时 unlink 重建。

**架构推论：** 「传输身份贴在消息上」而不是存在状态里，是这套多点路由的根本选择。它的好处是状态结构简单（`ReqState` 不需要知道自己在哪个 worker），代价是**任何转发/拆批/重放的地方都必须自己维护这个字段**——`_send_batch` 里那行 `one.http_worker_ipcs = None if ipcs is None else [ipcs[index]]` 就是这个代价的具体账单。**主核里做「消息要回到正确连接」时同理：把「回哪去」放进会话/连接对象，比贴在每条消息上更不容易漏。**

**架构推论：** 一个请求在「已登记」与「已派发」之间的窗口是最危险的，因为两侧的资源归属不同。`generate_request` 的 `except BaseException` 与 `_wait_one_response` 的补发 abort 都在处理这个窗口。**判据是「调度器有没有见过这个请求」**：没见过只需本地清理，见过必须发 abort。**主核里做「事务未提交但已经申请了后端资源」时是同一个结构**，区别只是数据库用事务回滚统一兜住，而这里必须手工分类。

**架构推论：** 「等待期间状态会变」这条必须用重校验而不是靠初检。`_validate_routed_dp_rank` 被调用两次，第二次带明确注释。**这类「await 之后重校验」的规律是：任何跨 `await` 的前置条件都必须重验**，因为 await 期间别的协程可能改了全局状态。主核里跨 `sleep`/锁等待之后重读配置是同一件事。

**架构推论：** 「子进程异常杀父进程」是一个激进但合理的选择，前提是**这个子进程是链路的唯一收口**。`MultiTokenizerRouter` 与 `MultiDetokenizerRouter` 都满足（它们各自是上下行的唯一通道），所以它们死了服务不可用，留着半死状态只会让请求永远等。**但同样的策略用在「可降级的旁路」上就是灾难**——判据是「没有它，请求能不能完成」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/managers/tokenizer_manager.py` | `TokenizerManager` | 唯一同时连文本与 token 两侧的进程门面 |
| `python/sglang/srt/managers/tokenizer_manager.py` | `ReqState` | 每请求状态（输出队列、完成标志、派发/中断标记、累积与惰性文本） |
| `python/sglang/srt/managers/tokenizer_manager.py` | `ReqState.append_text` / `ReqState.get_text` | 惰性文本累积（避免 O(n²) 重建） |
| `python/sglang/srt/managers/tokenizer_manager.py` | `TokenizerManager.init_ipc_channels` | 两条 ZMQ 通道的建立（含单/多 worker 的不同 bind 策略） |
| `python/sglang/srt/managers/tokenizer_manager.py` | `TokenizerManager.init_request_dispatcher` | 结果类型 → 处理器的分派表（含三条「忽略」项） |
| `python/sglang/srt/managers/tokenizer_manager.py` | `TokenizerManager.generate_request` | 请求主流程（闸门、重校验、读锁、失败清理） |
| `python/sglang/srt/managers/tokenizer_manager.py` | `TokenizerManager._dispatch_to_scheduler` | 派发前给消息盖传输身份章 |
| `python/sglang/srt/managers/tokenizer_manager.py` | `TokenizerManager._wait_one_response` | 等待前的 abort 补偿（派发前被中断的请求） |
| `python/sglang/srt/managers/tokenizer_manager.py` | `TokenizerManager._stream_one_response` | 原子排空输出、增量合并、延迟文本补全、断连检测 |
| `python/sglang/srt/managers/tokenizer_manager.py` | `TokenizerManager._set_engine_state_field` | 状态字段变化时统一通知 |
| `python/sglang/srt/managers/tokenizer_manager.py` | `TokenizerManager.is_healthy` / `is_ready` | 健康与就绪两个不同判据 |
| `python/sglang/srt/managers/multi_tokenizer_mixin.py` | `MultiTokenizerRouter` | 多 worker 的上下行收口（独立线程与事件循环） |
| `python/sglang/srt/managers/multi_tokenizer_mixin.py` | `MultiDetokenizerRouter` | 按 rid 的 CRC32 把调度器输出分片到 N 个 detokenizer |
| `python/sglang/srt/managers/multi_tokenizer_mixin.py` | `SocketMapping` | 按 ipc 名懒注册 PUSH socket |
| `python/sglang/srt/managers/multi_tokenizer_mixin.py` | `MultiHttpWorkerDetokenizerMixin` | 多 worker 模式下 detokenizer 的分发事件循环 |
| `python/sglang/srt/managers/multi_tokenizer_mixin.py` | `print_exception_wrapper` | 协程异常兜底（打印后杀整个进程树） |
| `python/sglang/srt/managers/multi_tokenizer_mixin.py` | `write_data_for_multi_tokenizer` / `read_from_shared_memory` | 通过共享内存传递加入已有引擎所需的上下文 |
| `python/sglang/srt/managers/multi_tokenizer_mixin.py` | `write_to_shared_memory` | 共享内存写入（容量不足时重建） |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/managers/tokenizer_manager.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/managers/tokenizer_manager.py)
- [sglang 源码：python/sglang/srt/managers/multi_tokenizer_mixin.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/managers/multi_tokenizer_mixin.py)
- [Python 文档：asyncio 同步原语与协程取消](https://docs.python.org/3/library/asyncio-sync.html)

## 与主核 / AI 的关系

`TokenizerManager` 在主核（多模态数据库内核）里没有直接对应物（数据库没有「文本 ↔ 内部表示」这一层独立进程），但它与**协议前端**（backend 的 parse/bind 阶段 + 客户端连接状态机）在结构上同形：都是「把外部输入翻译成内部表示、再记住每个请求走到哪一步」。

**第一，「传输身份」与「业务身份」分离时，转让点必须显式维护。** `rid` 是业务身份，`http_worker_ipc` 是传输身份，后者贴在消息上。**任何转发或拆批的代码都必须自己带上它**——`_send_batch` 里切 `http_worker_ipcs` 那行是唯一的正确写法。主核里做「结果要回到发起它的连接」时同理：**把回向信息放在连接/会话里，比放在每条元组里更不容易漏**（PostgreSQL 的 `RemoteSQL`/portal 就是这样）。

**第二，「已登记未派发」的窗口必须分类清理。** 这条窗口里的请求本地有状态、远端没有资源；一旦越过分派点，清理方式就变了。主核里做「事务已 begin 但还没申请锁」与「已申请锁」的两段清理时同理：**统一按「回滚」处理会漏掉后者需要的显式释放。**

**第三，跨 `await` 的前置条件必须重验。** `_validate_routed_dp_rank` 调两次不是冗余，而是因为等待期间 DP 宽度可能被缩容改变。主核里凡是在锁等待/网络往返之后还依赖之前读到的配置或元数据的地方，都应当重读或校验版本。

**第四，「惰性累积」是 streaming 场景的必备手法。** `text` + `text_chunks` 与 `decoded_text` + `decoded_text_chunks` 是同一个模式的两份实现，都在避免 O(n²)。**对 agent 工程最直接的启示是：流式输出的拼接必须批量 join，而不是逐步 `+=`**——后者在长输出上会变成 CPU 主要开销，而它在短输出的测试里完全看不出来。
