---
project: onyx
feature: chat-turn-execution
title: 对话轮次执行
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/chat/execution.py
    symbols: [ChatTurnExecution, start_chat_turn, host_agent_work, construct_chat_tools, root_response_resumes]
  - path: backend/onyx/chat/process_message.py
    symbols: [prepare_chat_turn, run_chat_turn, process_chat_query]
---
---
project: onyx
feature: chat-turn-execution
title: 对话轮次执行
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/chat/execution.py
    symbols: [ChatTurnExecution, start_chat_turn, host_agent_work, construct_chat_tools, root_response_resumes]
  - path: backend/onyx/chat/process_message.py
    symbols: [prepare_chat_turn, run_chat_turn, process_chat_query]
---
## 一句话职责

把一次对话轮次拆成「准备 → 执行 → 交付」三段：准备阶段把请求固化成一个不可变快照并预留好响应身份，执行阶段在独立线程里跑完所有模型响应并守住停止与截止时间，交付阶段把同一条流同时喂给当前浏览器读者和可重放的缓存缓冲。

## 机制是什么

onyx 的「一次对话」不是一个函数调用，而是一次**有身份、有租约、可停止、可续跑**的长生命周期执行。`execution.py` 的模块 docstring 一句话点题：

```
"""Run chat turns independently of browser connections."""
```

`process_message.py` 开头还留了一段给贡献者的警告：

```
IMPORTANT: familiarize yourself with the design concepts prior to contributing to this file.
An overview can be found in the README.md file in this directory.
```

必须先分清三个层级，否则读源码会完全错位：

- **turn（轮次）**：一次用户输入对应一个根响应，由 `ChatTurnExecution` 拥有；docstring 原话 `"""Own chat response execution, Stop control, and delivery."""`。
- **response（响应）**：一个模型的一条回答。多模型对比时一个 turn 有 2 到 3 个 response（`handle_multi_model_stream` 校验 `n_models < 2 or n_models > 3`），每个 response 跑在自己的 `chat-response` 线程上。
- **step（步）**：一次带工具的 LLM 推理，由 `onyx/agents/` 的共享运行时执行；`chat_max_steps()` 决定上限。

`start_chat_turn` 的 docstring 把 turn 的契约写死了：

```
"""Publish response identity and launch work that outlives its stream reader."""
```

**「活得比读者久」是这套机制的第一性要求**。浏览器关掉只是丢了一个读者，执行线程、保存线程、交付缓冲都继续，直到 `delivery.finished` 与每个 run store 的 `has_owned_work` 都清空。

第二个要点是**三段式解耦**，每段有各自的失败语义：

1. **准备**：`prepare_chat_turn` 把请求落成不可变快照 `ChatTurnSetup`（`models.py` 里 `model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)`），docstring 原话 `"""Capture configuration, load files, then reserve responses before execution. A queued turn starts from its accepted question: ...`。
2. **执行**：`ChatTurnExecution.run` 在非 daemon 的 `chat-control` 线程里轮询控制面与响应面。
3. **交付**：`ChatDelivery` 一份双写——进程内 `ChatStream` 队列给当前读者，cache 里的 `StreamBufferWriter` 给重放。

第三个要点是**「先预留身份，再执行」**。`prepare_chat_turn` 先用 `reserve_chat_response_ids` 拿到 assistant 消息 id，`start_chat_turn` 再把身份包 `response_id_info(...)` 发出去；紧邻的注释解释了顺序：

```
# Stop must identify this response before the client receives its IDs.
```

**停止请求必须先能定位到响应，客户端才允许看到它的 ID**——这是一个很硬的时序约束，反过来做（先发 ID 再登记停止定位）会出现「用户点了停止但打不中」的窗口。

第四个要点是**一个会话同时只有一个 turn**，由 `chat_processing_checker.py` 里的 `ChatTurnAdmission` 用缓存租约实现：`PREPARATION_LEASE_SECONDS = 120`、`ACTIVE_LEASE_SECONDS = 60`，`claim()` 抢、`refresh()` 续、`release()` 放，`release(hand_off=...)` 时把租约直接交给后继 owner——这样「上一个 turn 刚结束、下一个 turn 立刻接上」中间不会闪一下 idle。

第五个要点是**停止与截止时间分两档**。`chat_configs.py` 里 `CHAT_EXECUTION_TIMEOUT_S = 3600`，`ChatTurnExecution.__init__` 把它算成 `self._deadline_at`，注释写：

```
# Each response run cancels itself at this time and records a DEADLINE failure.
```

`execution.py` 又加了一个 `_DEADLINE_BACKSTOP = timedelta(seconds=30)` 的 turn 级兜底，注释同样直白：

```
# Each response run ends itself at the turn deadline. The turn cancels later only
# when work outlives that, e.g. preparation that never started a run.
```

**第一档是自愈，第二档是防漏**：response run 自己到点收尾并记 `RunFailureKind.DEADLINE`；如果连 run 都没起来（例如准备阶段卡住），才由 turn 在截止时间再加 30 秒时强制取消。

第六个要点是**非流式入口复用同一条链**。`run_chat_turn` 的 docstring：

```
"""Run one chat turn for in-process, non-streaming callers, to completion
or until tool calls wait for the user.

These callers read one response, so the turn offers no agent tools, and
a VM command's app request that asks is refused, not held for a card.
"""
```

它在 `new_msg_req.model_copy(update={"accepts_follow_ups": False, "stream": False})` 上跑同一条 `handle_stream_message_objects`，最后由 `gather_stream_full` 把包序列收成一个 `ChatFullResponse`。**没有第二条执行路径**，这是 onyx 这套设计最省事的地方：流式与非流式只在「谁来读完这条流」上不同。
## 怎么实现的

**第一段：`prepare_chat_turn` 把请求固化成快照。** 这段有 700 多行，顺序很讲究，每一步都在防一类事故：

- `_load_session` 先 `require_document_set_access` 再看 `chat_session_id`，没有 id 就用 `create_chat_session_from_request` 建会话，最后 `verify_user_files`——**访问校验排在资源加载之前**。
- `admission.claim(chat_session.id)` 的注释是 `# Reserve the session before model setup or changes to its message tree.`。**先抢会话，再动消息树**，否则两个请求可以同时往同一棵树里挂节点。
- `_select_models` 里每个模型都要过 `check_llm_cost_limit_for_provider` 与 `check_model_spend_limits`——**成本上限在「接受客户端之前」检查**，不是等跑完再算。
- 再往下有一长段连续判定，注释密集得惊人：

```python
# One sandbox serves one user, and anonymous visitors share one
# user. Incognito cleanup does not reach the sandbox's files. Two
# models must not change one session directory at once, so a
# multi-model turn has no sandbox tools and publishes no files;
# the web's file cards rely on it. ...
```

沙箱工具的发放条件是：非匿名、会话属主是自己、来源不是 Slack/Discord bot、非 incognito、**只选了一个模型**、非 deep research，最后才看 `sandbox_tools_available()`。注释还补了一句 `A resumed run skips the node check, so its saved sandbox calls keep their tools.`——**续跑不重新探测节点，否则保存下来的沙箱调用会因为节点暂时不可用而失去工具**。

- `question_tool` 同类判定：`approval_mode == ApprovalMode.INTERACTIVE and not agent_host and len(selected_models) == 1 and not new_msg_req.deep_research`——**只有能停下来等用户的轮次才给提问工具**。
- 然后 `calculate_reserved_tokens` 预估上下文，注释写 `# Reserve against the placeholder-substituted text sent to the model, so long directory values cannot invalidate the reservation.`——**按替换过占位符的文本估算**，否则用户目录里那种超长值会让预留量失真。
- 结尾才 `reserve_chat_response_ids`，并用 `zip(..., strict=True)` 把模型与 id 一对一绑死。

失败路径同样收得紧：`except BaseException` 里对已预留的 response 调 `fail_response_start__no_commit`，注释 `# A suspended response keeps its saved state for another attempt.`，`finally` 里 `admission.release()`。**准备阶段崩了也要留一条错误响应**，否则队列会一直以为「还有东西在跑」。

**第二段：`start_chat_turn` 只做四件事。** 它不跑模型，只发布身份、起线程、把上下文变量换掉：

```python
mode_token = CURRENT_INCOGNITO_RECORD_MODE_CONTEXTVAR.set(mode.value if mode else None)
session_token = CURRENT_CONTENT_FREE_SESSION_ID_CONTEXTVAR.set(
    str(setup.chat_session_id) if content_free else None
)
```

注释 `# The recording context is copied into workers and restored on the caller before launch returns.`（README 里的说法）对应的是 `finally` 里两个 `reset(session_token)` / `reset(mode_token)`——**contextvar 换了必须还回去**，不然同一个线程上的下一次请求会带着上一次的 incognito 策略。

启动阶段有一个很细的写法：`stream_buffer.open()` 之后再 `setup.admission.publish(...)`，而且整段包在 `try/except` 里把异常存成 `startup_error`，**不抛**。注释两行：

```python
# A published stream ID always has a buffer that resume can serve.
# Stop must identify this response before the client receives its IDs.
```

启动失败不是立刻 raise，而是带着 `startup_error` 进 `turn.run(startup_error=startup_error)`，在流里发一个 `CHAT_STARTUP_ERROR` 包。**错误要落在流上，不能落在调用栈上**——否则客户端拿不到 ID，也无法重放。

自动命名是旁路：`start_thread_with_context(_name_new_chat_session, name="chat-naming", ...)`，注释 `# In parallel with the answer; a failure never touches the turn.`。`_name_new_chat_session` 内部只发一个 `ChatSessionNameInfo`，且带条件 `setup.new_msg_req.accepts_chat_session_name`。

**第三段：`ChatTurnExecution.run` 是双轮询循环。** 主循环体非常直白：

```python
while True:
    # Clear before checking state so a concurrent completion cannot be lost.
    self._completion_changed.clear()
    try:
        self._poll_control()
    except Exception:
        self.cancellation.cancel()
        logger.exception("Chat turn control failed; draining active work")
    try:
        self._poll_responses()
    except Exception:
        self.cancellation.cancel()
        ...
    with self._lock:
        stores = tuple(self._stores)
    if not self._response_workers and not self._admission_released:
        self._clear_processing_status()
```

`# Clear before checking state so a concurrent completion cannot be lost.` 是标准但极易写错的顺序：**先清标志再查状态**，反了就会漏掉一次唤醒。而 `except Exception: self.cancellation.cancel()` 是**故障即收敛**：控制面自己出错就取消全部在执行的工作，把线程往「排空」方向推，绝不带病继续轮询。

`_poll_control` 三件事：`store.poll_control()` 续所有权；`datetime.now(timezone.utc) >= self._deadline_at + _DEADLINE_BACKSTOP` 时 `self.cancellation.cancel("deadline")`；`is_stop_requested(...)` 为真时先 `store.reject_waiting_inputs()` 再 `self.cancellation.cancel()`，注释 `# Before the runs stop, so their requests end rejected and their questions cancelled.`——**先拒掉在等的审批与提问，再停 run**，否则 run 停下来时还挂着一个永远不会被回答的卡片。

`_poll_responses` 逐个 worker 收：`persistence.expire_save()` 处理保存超时（`PERSISTENCE_WAIT_SECONDS = 30.0`），`run.wait_for_idle(timeout=0)` 才收，`run.delivery_failed` 与 `report_gap` 联动，最后 `if not persistence.outcome.done(): raise RuntimeError("Chat response worker finished without an outcome")`——**没有结果就是 bug，直接当异常处理**。

`_emit_message_audit` 每收一个 response 发一条 `AuditAction.CHAT_MESSAGE_SEND`，注释 `# One ``chat.message_send`` event per finished response. ``None`` is a response whose worker failed: the event has no response details.`。里面有两处隐私保护：`record_mode_persists_content(...)` 为假时只写 `extra["incognito"] = True`，不写检索到的文档 id；`query_text` 也只在保留内容时才填，并注释 `# A resumed run carries an empty request; its prompt was sent earlier.`。

**第四段：每个 response 一个线程，工具在这里组装。** `_run_response` 里几个判定值得记：

```python
# Agent tools need a caller that delivers follow-up responses and a
# client that shows them. A multi-model turn has no single answer for
# results to follow.
with_subagents = (
    self._dispatch_pending_messages is not None
    and self.setup.new_msg_req.accepts_follow_ups
    and len(self.setup.responses) == 1
)
```

**子 agent 需要三个条件同时成立**：有人负责后续派发、客户端接受后续响应、且只有一个模型。多模型轮次里「结果该跟到哪条回答」无解，所以直接不给。

`construct_chat_tools` 的 docstring：`"""The configured tools of one response, and the sandbox turn that its root agent's runs end (its on_drained hook) when the turn offers the sandbox tools. Restored and child agents receive the same tools."""`。它先 `cancellation.check()` 再建工具，注释 `# Tools open DB sessions on demand, so model I/O cannot retain a connection.`——**工具按需开会话，模型 I/O 期间不留连接**。沙箱只有一个 turn 对象被 chat agent 与所有 subagent 共享，`if not setup.sandbox_tools: return tools, None`。

**第五段：先放会话，再发停止包。** `run()` 收尾这段有一个很具体的顺序：

```python
# Saves have drained; release the chat before the stream ends,
# so a client that sees the end can send again at once.
if not self._response_workers and not self._admission_released:
    self._clear_processing_status()
```

**会话先放、流后关**。客户端只要看到流结束就能立刻再发；反过来先关流再放会话，用户会撞上一个「还在处理中」的错误。

`_clear_processing_status` 里还有一个 `save_late_stop` 闭包，注释 `# A Stop of this turn, even after its answer finished, pauses the queue.`——**答案已经出完但停止请求到得晚，仍然要暂停队列**。这是用户意图优先于时序的取舍。

**第六段：agent host 是「没有 root 的 turn」。** `host_agent_work` 的 docstring：

```
"""Start agents' queued work on the selected branch when no chat turn hosts it.

The host starts no root run. It holds chat admission through its first
scan, so hosts and turns do not start the same work, then hands it to the
resume of a parked root response that can continue. It runs on the calling
thread until the agents it started release their leases.
"""
```

它用 `bind_run_store(..., root_response=None, on_child_released=dispatch_pending_messages)`，然后 `while store.has_owned_work: time.sleep(_CANCEL_POLL_INTERVAL_S); store.poll_control()`。**host 不造 root，只做租约与派发**；`_CANCEL_POLL_INTERVAL_S = 0.25` 是同一个轮询节奏常量，turn 与 host 共用。

**第七段：派发器是「下一件事」的唯一入口。** `dispatch_pending_chat_messages` 的 docstring 很长，核心两句：`"""Start the chat's next queued work through chat admission.` 与 `A parked root response whose waits all ended continues first, on any branch.`。它先 `read_repaired_chat_inbox`（其中 `interrupt_ownerless_responses` 把「属主进程已死」的响应记成打断态，注释 `A crashed owner's lease expires without a terminal status.`），再按优先级选：可续跑的根响应 → 排队 turn → agent host。续跑启动失败时的重试表在文件头：

```python
# Delays before each retry of a resume whose start failed for a moment.
RESUME_RETRY_DELAYS_S = (1.0, 2.0, 4.0, 8.0, 16.0)
```

而 `RETRYABLE_START_ERRORS = (OperationalError, DatabaseTimeoutError, RedisError, TimeoutError, AgentBusy)` 决定了哪些错误值得重试。**只有基础设施抖动重试，业务错误直接落成失败响应**——`fail_suspended_response` 把不能续跑的响应写成失败态，避免每次轮询都重试一次。

**第八段：`process_chat_query` 是文本进历史前唯一的改写点。** docstring `"""Apply query hooks before user text enters chat history or the pending queue."""`，实现只有几十行却把三种情况都理清了：

```python
# The hook sends query text and email externally; respect content egress policy.
mode = chat_session.incognito_record_mode
if not message_text.strip() or (mode is not None and not mode.fires_hooks):
    return message_text
```

空文本直接返回；incognito 模式下 `fires_hooks` 为假就直接返回——**因为 hook 会把查询文本与邮箱发到外部**。调用时显式把 `user_email` 置空（`# Anonymous and some SSO users have no email.`）。`HookSkipped` / `HookSoftFailed` 都退回原文，只有 hook 明确返回空查询才抛 `OnyxErrorCode.QUERY_REJECTED`。**软失败不阻塞用户，硬拒绝才报错**。

## 关键取舍

**源码事实：** `backend/onyx/chat/execution.py`（1272 行）定义 `class DispatchPendingMessages(Protocol)`（docstring 说明 `retry_resume` 语义）、`root_response_resumes`、`start_chat_turn`、`_name_new_chat_session`、`class ChatTurnExecution`（`"""Own chat response execution, Stop control, and delivery."""`）、`bind_run_store`、`host_agent_work`、`construct_chat_tools`、`create_chat_agent`；模块常量 `_CANCEL_POLL_INTERVAL_S = 0.25`、`_DEADLINE_BACKSTOP = timedelta(seconds=30)`、`chat_turn_work = WorkTracker()`。`ChatTurnExecution.__init__` 建 `self._audit_actor = actor_from_user(user)`（注释 `# Built here, in the request, so it carries the request's credential.`）、`self.delivery = ChatDelivery(stream_buffer, query_observation=query_observation)`、`self.cancellation = CancellationSignal()`、`self._response_workers: dict[Future[Run | None], ChatResponsePersistence]`、`self._stopped_models: set[int]`、`self._response_stops: dict[int, OverallStop]`，注释 `# Each model gets one stop, including models still preparing at cancellation.`；末尾 `self._deadline_at = datetime.now(timezone.utc) + timedelta(seconds=CHAT_EXECUTION_TIMEOUT_S)` 配注释 `# Each response run cancels itself at this time and records a DEADLINE failure.`。`reject()` 里 `self._response_future.set_exception(error)`，并在注释 `# The chat is released before its stream ends, so a client that sees the end can send again at once.` 下起 `chat-status-cleanup` 线程。`_publish` 的判定为 `if not self.cancellation.cancelled or isinstance(packet.obj, (ToolApprovalResolved, ToolQuestionResolved))`，注释 `# A resolution reports a saved outcome, such as the rejection or cancellation of a Stop, so the card shows it after the turn stops.`。`run()` 主循环注释 `# Clear before checking state so a concurrent completion cannot be lost.`；`_poll_responses` 有 `raise RuntimeError("Chat response worker finished without an outcome")`；`_turn_stop` 在 `self.cancellation.reason == "deadline"` 时返回 `RunFailure(kind=RunFailureKind.DEADLINE, message="The chat turn reached its time limit.")`，`self._stopped_by_user` 时返回 `overall_stop(RunStatus.CANCELLED, None)`。`construct_chat_tools` docstring 含 `Restored and child agents receive the same tools.`，注释 `# Tools open DB sessions on demand, so model I/O cannot retain a connection.`；`host_agent_work` docstring 含 `The host starts no root run.` 与 `It runs on the calling thread until the agents it started release their leases.`。

**源码事实：** `backend/onyx/chat/process_message.py`（1694 行）定义 `_load_session`、`_select_models`、`process_chat_query`、`prepare_chat_turn`（docstring `"""Capture configuration, load files, then reserve responses before execution. ..."""`）、`read_repaired_chat_inbox`、`dispatch_pending_chat_messages`、`streaming_error_as_onyx`、`_stream_chat_turn`、`handle_stream_message_objects`、`handle_multi_model_stream`、`_find_markdown_link_end`、`remove_answer_citations`、`gather_stream_full`、`run_chat_turn`。文件头常量 `RESUME_RETRY_DELAYS_S = (1.0, 2.0, 4.0, 8.0, 16.0)` 与 `USER_INPUT_PENDING = ("Answer the pending requests or questions before you send a message")`。`prepare_chat_turn` 内注释含 `# Reserve the session before model setup or changes to its message tree.`、`# A resumed run skips the node check, so its saved sandbox calls keep their tools.`、`# Reserve against the placeholder-substituted text sent to the model, so long directory values cannot invalidate the reservation.`、`# A suspended response keeps its saved state for another attempt.`。`run_chat_turn` docstring 原文 `"""Run one chat turn for in-process, non-streaming callers, to completion or until tool calls wait for the user. ..."""`，末尾 `return gather_stream_full(packets, response_future)`。`process_chat_query` 注释 `# The hook sends query text and email externally; respect content egress policy.` 与 `# Anonymous and some SSO users have no email.`。`gather_stream_full` 里 `outcome = response_future.result(timeout=CHAT_RESPONSE_WAIT_TIMEOUT_S)`（`chat_configs.py` 中该值为 3600），`pending_tool_approvals=list(waiting.values()) if awaiting_user else []`。

**架构推论：** 「准备/执行/交付」三段各自有独立的失败语义，是这套设计最值钱的地方。准备失败留下一条错误响应并使用户可见；执行失败落在流上、按模型隔离（一个模型挂了另外两个照跑）；交付失败用 `report_gap()` 明确告诉客户端「这条流不完整，请重新加载」，而不是静默丢包。三段混在一个函数里就没有这种分级——任何一处异常都只能整轮失败。

**架构推论：** 把「活的比读者久」放在第一性位置，就把「客户端断开」从控制信号降级成了纯展示事件。`ChatDelivery` 双写（进程内队列 + 缓存缓冲区）代价是内存与缓存 IO 翻倍，换来的是断线重连只重放不算重算。这与数据库把「连接断开」和「事务中止」分开是同一类抽象：会话级别的连接不是执行的所有者。

**架构推论：** `ChatTurnAdmission` 用「缓存租约 + 显式交接」实现单会话互斥，而不是进程内锁。这让多 pod 部署天然可行，也让 `release(hand_off=...)` 能消除 idle 闪窗。反过来，租约模型必须配 `_check_deadline()`（租约剩余不足 `_ADMISSION_EXPIRY_MARGIN_SECONDS = 5` 就抛 `CacheLockLostError`）与 `refresh()` 续租，否则慢请求会「自己以为自己还持有」。

**架构推论：** 「先预留身份再执行」与「先放会话再关流」两个顺序，都是**把可观测性排在使用之前**。前者保证停止请求有确定的目标，后者保证客户端看到结束就能立刻复用。这类顺序约束无法靠文档约束住，只能像 onyx 那样写在紧邻代码的注释里。

**架构推论：** 停止包按模型记账（`self._stopped_models` 加 `self._response_stops`，注释 `# Each model gets one stop, including models still preparing at cancellation.`），且已经发出过的停止不重复发。多模型轮次里每个模型可能在不同时刻结束，用一个布尔值表示「整体停了」必然漏发或重发。

**而有一处主核明显更强：** 执行的当前状态与历史状态要能被直接查询。onyx 的停止、租约、续跑状态全散在缓存键里（`chatprocessing_fence_*`、`chatstream_*:*`、`chatsessionstop_fence_*_*`），要回答「这个会话现在被谁持有、哪个响应在等什么、上次为什么超时」只能读日志和翻代码。主核 `engine/db/` 有 `pg_stat_activity` 的 `state` 与 `wait_event_type`（一眼看出「在等锁还是在跑」）、`pg_locks`（锁与等待关系成表可查）、`EXPLAIN (ANALYZE, BUFFERS)`（执行路径与每步耗时）、`pg_settings.source`（配置项从哪来）。onyx 的 `_emit_message_audit` 事后能告诉你「这条响应成功还是失败、用了哪些工具、是否被取消」，但**「它此刻卡在哪」没有对应的视图**。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/chat/process_message.py` | `prepare_chat_turn` | 准备阶段：校验、选模型、固化 `ChatTurnSetup`、预留响应 id |
| `backend/onyx/chat/process_message.py` | `process_chat_query` | 查询 hook 改写点，执行前尊重内容外发策略 |
| `backend/onyx/chat/process_message.py` | `dispatch_pending_chat_messages` | 下一件事的唯一派发入口（恢复 / 排队 turn / agent host） |
| `backend/onyx/chat/process_message.py` | `_stream_chat_turn` | 把准备与启动接成流，负责启动失败的降级 |
| `backend/onyx/chat/process_message.py` | `gather_stream_full` | 非流式调用方把包序列收成 `ChatFullResponse` |
| `backend/onyx/chat/process_message.py` | `run_chat_turn` | 进程内非流式入口，复用同一条执行链 |
| `backend/onyx/chat/execution.py` | `start_chat_turn` | 发布响应身份、启动非 daemon 控制线程、返回 `ChatStream` |
| `backend/onyx/chat/execution.py` | `ChatTurnExecution` | 拥有执行、停止与交付，双轮询控制面与响应面 |
| `backend/onyx/chat/execution.py` | `root_response_resumes` | 判断是否有「只等继续」的根响应，用于租约交接 |
| `backend/onyx/chat/execution.py` | `host_agent_work` | 没有 root 的 agent host：续租、扫描、派发后退出 |
| `backend/onyx/chat/execution.py` | `construct_chat_tools` | 单响应工具组装 + 共享沙箱 turn |
| `backend/onyx/chat/models.py` | `ChatTurnSetup` | 冻结的请求快照，跨模型共享 |
| `backend/onyx/chat/chat_processing_checker.py` | `ChatTurnAdmission` | 单会话互斥租约，支持 `release(hand_off=...)` |
| `backend/onyx/chat/stream_buffer.py` | `ChatDelivery` / `StreamBufferWriter` | 实时流与可重放缓存的双写，超预算降级为 gap |
| `backend/onyx/chat/persistence.py` | `ChatResponsePersistence` | 保存单响应结果，独立报告保存失败 |
| `backend/onyx/chat/run_store.py` | `ChatRunStore` | 分支上的 agent 所有权、控制轮询与恢复 |
| `backend/onyx/chat/presentation.py` | `overall_stop` | 唯一的停止原因映射（live / 重放 / Stop 共用） |
| `backend/onyx/chat/README.md` | LLM flow architecture | 设计与理念说明，明确 `CHAT_EXECUTION_TIMEOUT_S = 3600` |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 源码：chat/execution.py](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/chat/execution.py)
- [onyx chat 目录设计说明](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/chat/README.md)
- [PostgreSQL pg_stat_activity 文档](https://www.postgresql.org/docs/current/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW)

## 与主核 / AI 的关系

`ChatTurnExecution` 与主核 `engine/db/` 在「**长生命周期执行的所有权、可观测性、可恢复性**」上给出了一组有意思的对照。

**执行线程与控制线程分离 vs 后端进程。** onyx 把模型/工具/保存放在 `chat-response` 线程，把停止检查与所有权续租放在 `chat-control` 线程；主核把请求处理与后台写页、检查点、 Vacuum 分开。两套设计都承认「一个执行单元不能同时被两个写者推进」，所以都用显式所有权（onyx 是 cache 租约 + `ChatRunStore`，主核是 buffer pool 的 pin/latch 与锁表）。

**租约逾期 vs `pg_locks` 与 `statement_timeout`。** `ChatTurnAdmission._check_deadline()` 在租约快到期时抛 `CacheLockLostError`，`_DEADLINE_BACKSTOP` 在超时后 30 秒兜底取消；主核用 `pg_locks` 暴露锁与等待者，用 `statement_timeout` 中止长语句。差距是**主核的等待关系可查（`wait_event_type` / `blocked_by`），onyx 的租约状态只存在缓存里，出问题只能靠日志推**。

**停止包按模型记账 vs `pg_stat_activity` 的每 backend 状态。** `self._stopped_models` + `self._response_stops` 让多模型轮次里每个模型都能拿到恰好一次停止包，等价于主核为每个 backend 维护独立的 `state` 与 `wait_event`。但主核把这些状态开放为 SQL 视图，onyx 只把停止结果发给客户端，不留可查询的历史。

**流式双写 vs WAL 先行写。** `ChatDelivery.publish` 把包发到进程内队列的同时缓存进 replay buffer，并用同一把 `_publish_lock` 保证两条路径顺序一致；主核先写 WAL 再改数据页，也是用一份日志保证多目的地一致。区别在于 WAL 是可重放且与数据页同生命周期的，onyx 的 replay buffer 有 TTL、大小上限（4 MB），满了就 `report_gap()` 让用户刷新——**可重放性是尽力而为，不是承诺**。

**查询 hook 的内容外发 vs `COPY ... TO PROGRAM` 的权限边界。** `process_chat_query` 注释 `# The hook sends query text and email externally; respect content egress policy.`，incognito 模式 `fires_hooks` 为假时不外发；主核用角色权限、`pg_settings.source` 的可追溯配置来约束外部写入。两者都在入口做「这个动作有没有资格触达外部」的判定，onyx 用会话策略，主核用角色与配置。

**保存失败独立上报 vs `VACUUM FULL` 与 `TOAST`。** `ChatResponsePersistence` 用 `PersistenceStatus.UNCONFIRMED` / `FAILED` 分开表达「保存还在进行」与「保存失败」，并通过 `expire_save()` 给等待设上限；主核对大字段用 TOAST 外置存储、对空间回收用 VACUUM 分阶段处理，也是把「主流程」与「重活」解耦。onyx 的差异是保存失败会直接发 `RESPONSE_SAVE_ERROR` 到流上，用户可见；主核的后台维护失败通常只落日志或系统视图。

**对 agent 工程，这套机制给出五条直接可用的启示。** 其一，**准备 / 执行 / 交付三段分离**，每段独立定义失败语义，任何一段异常都不该把另外两段拖死。其二，**把「执行比连接活得久」当成第一性原则**：客户端断开只是展示事件，不是取消信号。其三，**互斥用租约而不是进程内锁**，并显式实现交接，避免生命周期缝隙里的 idle 闪窗。其四，**停止要按执行单元记账**，多 agent / 多模型轮次里一个布尔值不够。其五，**模型输出与引用要可验证**：`overall_stop` 统一了停止原因，但响应里的引用号是否真的存在仍未校验——这是 e01 已指出、主核外键约束更强的一层。
