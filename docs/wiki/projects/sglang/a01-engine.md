---
project: sglang
feature: engine
title: 引擎门面与多进程拉起
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/entrypoints/engine.py
    symbols: [Engine, SchedulerInitResult]
---

# 引擎门面与多进程拉起

## 一句话职责

`Engine` 是「一次推理部署」的句柄：它在主进程里持有 `TokenizerManager`，用 `mp.Process` 拉起调度器（每 TP×PP rank 一个）与 detokenizer（可多份，前面加一层 router），并把「谁活着、谁挂了、怎么退出」收敛成一个 `SchedulerInitResult` 加一个 `SubprocessWatchdog`。

## 机制是什么

`Engine` 的类 docstring 直接把架构写成了三条：

```python
"""
The entry point to the inference engine.

- The engine consists of three components:
    1. TokenizerManager: Tokenizes the requests and sends them to the scheduler.
    2. Scheduler (subprocess): Receives requests from the Tokenizer Manager, schedules batches, forwards them, and sends the output tokens to the Detokenizer Manager.
    3. DetokenizerManager (subprocess): Detokenizes the output tokens and sends the result back to the Tokenizer Manager.

Note:
1. The HTTP server, Engine, and TokenizerManager all run in the main process.
2. Inter-process communication is done through IPC (each process uses a different port) via the ZMQ library.
"""
```

**关键在「三个组件、两个进程边界、三个角色在同一台机器上」这个形状。** 于是 `Engine` 的核心困境不是「怎么推理」（那是 `Scheduler` 的事），而是：

**拉起一批进程、让它们互相找到、并且能干净地一起死掉。**

这三件事各自有难点：

- **拉起**：数量由 TP×PP×DP×detokenizer_worker_num 乘出来，还分「由本进程 fork」和「由 data parallel controller 代 fork」两种模式；
- **找到**：IPC 地址由 `PortArgs` 分配，但 detokenizer 多份时每份要私有地址，然后由一个 router 顶替公共地址——**地址在拉起过程中被临时改写**；
- **一起死**：`atexit` 注册了 `shutdown()`，但它必须在「进程树已经成形」和「还没成形」两种状态下都不崩。

## 怎么实现的

**`__init__` 里有一行看起来多余、实际是为了接住半初始化状态。**

```python
# Pre-initialize tokenizer_manager so the atexit handler in
# shutdown() won't hit AttributeError.
self.tokenizer_manager = None

# Shutdown the subprocesses automatically when the program exits
atexit.register(self.shutdown)
```

**`atexit.register(self.shutdown)` 在第 338 行，而 `tokenizer_manager` 到第 355 行才被赋真值。** 如果中间任何一步抛异常（`_launch_subprocesses` 里的校验、端口占用、模型加载失败），进程退出时 `shutdown()` 会被调用，而那时 `self.tokenizer_manager` 若没被预置就会出现 `AttributeError`——**一个掩盖原始异常的二次异常**。**预置成 `None` 是把「属性缺失」变成「值是 None」，于是 `shutdown` 里的 `isinstance` 判断能正常工作。**

**`__init__` 还会把「这次是怎么被调起来的」记进 `server_args`，而记法有一个前提。**

```python
msgspec.Struct.__setattr__(
    server_args,
    "_launch_command",
    "Engine(" + ", ".join(f"{k}={v!r}" for k, v in redact_server_args_secrets(kwargs).items()) + ")",
)
```

**三处：**

1. **用 `msgspec.Struct.__setattr__` 直接绕过分片对象的 setter** ——`ServerArgs` 是 msgspec 结构，普通赋值可能被拒。**而 `_launch_command` 是以下划线开头的伪字段**，用来让日志/诊断能回答「这个进程当初是哪个 API 调用建起来的」。
2. **`redact_server_args_secrets(...)` 在拼字符串之前做** ——注释说明日志里也要脱敏，而这里连 `repr` 的入参都换成了脱敏版本。**两个地方（`_server_args_for_logging` 与这里）都调了同一个脱敏函数，是这个文件里少见的防护一致性。**
3. **第一条注释解释了为什么这里能拿到 `log_level`**：「There was no command line, so the call is what the operator asked for. `log_level` is filled in above when absent, so it shows here even when the caller did not pass it.」——**即记录的是「补完默认值之后的入参」，而不是用户原样传的**。这是一个刻意的选择：诊断要看实际生效的。

**`_launch_subprocesses` 的顺序不是随意的，中间有一次「快照—发布—失败回滚」。**

```python
# This publish replaces whatever was published before it, so the
# rollback below restores that rather than clearing the process: a
# caller that catches the launch error still has the context it had.
context_before_publish = snapshot_context()
publish(server_args, role="tokenizer")

# Nothing below has spawned yet, so a failure here leaves a record the
# caller can hand back -- but only once the publication goes with it:
# the validation stage writes through late resolution, which refuses a
# record that is already published.
try:
    _check_rust_server_warmups()
    if port_args is None:
        port_args = PortArgs.init_new(server_args)
    ...
except BaseException:
    restore_context(context_before_publish)
    raise
```

**四处：**

1. **`publish` 之前先 `snapshot_context()`** ——因为 `publish` 是全局单例替换；**回滚必须恢复「发布前那个」而不是「清空」**，否则一个在同一进程里先建过一个 Engine 的调用方会丢掉它自己的上下文。**注释把这层意思写全了：「a caller that catches the launch error still has the context it had.」**
2. **`publish` 放在校验之前** ——注释解释了原因：**校验阶段的写入走「延迟解析」，而延迟解析拒绝「已发布的记录」**。所以必须先发布、再校验。**这是一条「顺序由下游的拒绝规则决定」的约束**，读者无法从函数名推出来。
3. **`except BaseException` 而不是 `Exception`** ——**因为 `KeyboardInterrupt` 发生在启动期间时也必须回滚上下文**（否则进程被中断后全局上下文停在半发布状态）。
4. **回滚只覆盖「还没 spawn 任何东西」的那一段** ——之后的 `_launch_scheduler_processes` 与 detokenizer 拉起都在 `try` 外。**于是「进程已经起了但后面失败」的情形由 `atexit` → `shutdown()` 兜，而不是由这里的回滚兜。** 两个机制分工明确，但代码里没有一句话把这条分工写下来。

**`_launch_scheduler_processes` 是一个 `classmethod`，而它的可覆盖性是刻意的。**

```python
@classmethod
def _launch_scheduler_processes(cls, server_args, port_args, run_scheduler_process_func, *, placement_group=None):
    """Launch scheduler processes using multiprocessing.
    Override in subclasses for different backends (e.g. Ray).

    Returns:
        Tuple of (SchedulerInitResult, scheduler_procs).
        scheduler_procs is None for RayEngine (uses Ray actors instead).
    """
```

**三处：**

1. **`Engine` 的三个 `*_func` 类属性是「给私有 fork 用的覆盖点」**：`server_args_class` / `init_tokenizer_manager_func` / `run_scheduler_process_func` / `run_detokenizer_process_func`，注释写「Some fields to allow people to override the server args and launch processes for their private forks.」**这是把「内部实现细节」显式升格成「受支持的定制点」。**
2. **`scheduler_procs` 是 `None` 表示「不用 `mp.Process`」** ——`RayEngine` 用 Ray actor。**于是返回一个 `Optional` 而不是空列表**，让「没有本地进程」与「有零个本地进程」可区分（虽然语义上等价，但下游的 `list(scheduler_procs or [])` 说明作者想容忍 `None`）。
3. **`placement_group` 只在非 None 时通过 `launch_kwargs` 传入**：

```python
# Passed only when there is one: this hook is an override point, and a
# subclass written against the three-argument signature must keep working.
launch_kwargs = {"placement_group": placement_group} if placement_group is not None else {}
```

**「亚类可能只实现了三参签名」** ——于是不能无条件传第四个关键字参数，否则老亚类会 `TypeError`。**这是一个「向后兼容地扩展覆盖点」的具体做法**：新参数只在有值时出现。**代价是签名变成事实上的两种形态，类型检查器看不到。**

**`mp.Pipe` 的 `duplex` 参数编码了「谁需要双向通信」。**

```python
reader, writer = mp.Pipe(duplex=prelaunch_dp_schedulers)
```

**当调度器由 DPC 预拉起（prelaunch）时用双向管道** ——因为 DPC 既要拿到 init 信息、又要往下发指令。**而普通模式只读一次 init 信息，所以单向够用。** 后面对 `prelaunched_schedulers` 的处理印证了这一点：

```python
if prelaunch_dp_schedulers:
    prelaunched_schedulers[pp_rank, tp_rank] = (proc.pid, reader)
    writer.close()
else:
    scheduler_pipe_readers.append(reader)
```

**「登记 pid + reader，然后立刻关掉自己这端的 writer」** ——于是父子之间只剩一条 DPC 持有的通道。**`(pp_rank, tp_rank)` 作为字典键说明这个映射是按 rank 坐标的**，而不是按 pid。

**三个嵌套的上下文管理器把「子进程的启动环境」全部前置。**

```python
with (
    memory_saver_adapter.configure_subprocess(),
    foundry_adapter.configure_subprocess(server_args),
    numa_utils.configure_subprocess(server_args, gpu_id),
):
    proc.start()
```

**三处：**

1. **`proc.start()` 在三个上下文之内** ——所以每一项配置（内存节省、CUDA graph 持久化、NUMA 绑核）都在 fork 的瞬间生效。
2. **`with maybe_reindex_device_id(gpu_id) as gpu_id:` 又套在外面** ——**GPU id 的映射也是 fork 期的环境**。于是「一个调度器进程的启动环境」由四层组成：device 重映射 → 内存节省 → foundry → NUMA。
3. **`foundry_adapter = activate_foundry(server_args)` 在循环外**，且注释说「Foundry (--cuda-graph-persistence) is activated here at the latest; it wraps every spawn below with its hook preload and environment pins.」**「at the latest」说明它也可以更早激活**（由外部），这里只是保底。

**`wait_for_ready` 是一个闭包而不是一次性调用，因为「就绪」要在多个时机被等待。**

```python
def wait_for_ready():
    infos = _wait_for_scheduler_ready(scheduler_pipe_readers, scheduler_procs)
    # Each PP stage reports only its own L3 pools; give every info the merged layout.
    merge_scheduler_info_layouts(infos)
    scheduler_infos.extend(infos)
    if use_dp_controller and not prelaunch_dp_schedulers:
        for info in infos:
            if SCHEDULER_PIDS_ARG in info:
                all_child_pids.extend(info[SCHEDULER_PIDS_ARG])
```

**四处：**

1. **`scheduler_infos.extend(infos)` 是副作用而不是返回值** ——闭包往 `scheduler_infos` 里追加。**于是「调用两次」会得到双份**。这是一个「闭包 + 可变列表」的经典隐患，而 `SchedulerInitResult.wait_for_ready` 默认是 `lambda: None`，暗示它「可以被调用也可以不被调用」。
2. **`merge_scheduler_info_layouts(infos)` 处理的是「每个 PP stage 只报自己的 L3 池」** ——所以合并必须在所有 info 到齐之后做。**这条注释点出了 PP 分片的信息不完整性问题。**
3. **`all_child_pids` 只在「DPC 且非预拉起」时从 info 里补 pid** ——因为其他模式下 `scheduler_procs` 里已经有 pid 了。
4. **`_wait_for_scheduler_ready(scheduler_pipe_readers, scheduler_procs)` 同时收管道与进程** ——于是它既能读 init 信息，也能检测「进程在报告之前就死了」（对应模块底的 `_scheduler_died_error`）。

**detokenizer 的拉起里有一次「地址的临时改写与还原」。**

```python
router_ipc_name = port_args.detokenizer_ipc_name
worker_ipc_names: List[str] = []
try:
    for i in range(get_serving().detokenizer_worker_num):
        worker_ipc = f"ipc://{tempfile.NamedTemporaryFile(delete=False).name}"
        port_args.detokenizer_ipc_name = worker_ipc
        proc = mp.Process(target=run_detokenizer_process_func, args=(server_args, port_args))
        proc.start()
        processes.append(proc)
        names.append(f"detokenizer_{i}")
        worker_ipc_names.append(worker_ipc)
finally:
    port_args.detokenizer_ipc_name = router_ipc_name
```

**四处：**

1. **`port_args` 被就地改写后再还原** ——每个 worker 启动时看到的 `detokenizer_ipc_name` 是它私有的地址，而启动完成后 `port_args` 恢复成公共地址，供 router 与 tokenizer 使用。**这是一个「用同一个对象传不同值」的手法**，副作用是**若 `proc.start()` 抛异常，`finally` 会还原，但已经启动的 worker 用的是私有地址、router 还没起**——那部分由 `SubprocessWatchdog` 与 `atexit` 兜。
2. **私有地址用 `tempfile.NamedTemporaryFile(delete=False)` 生成** ——于是是个**真实存在的临时文件路径**，但文件本身从不被用作 IPC 端点（ZMQ 的 `ipc://` 会在该路径上建 unix socket）。**`delete=False` 是必需的**（删掉文件后路径就不能 bind 了），但**这个临时文件从此没人清理**——这是一处泄漏，代价是 `/tmp` 里每实例几个空文件。
3. **`names` 用于 `SubprocessWatchdog`** ——于是「哪个 detokenizer 挂了」在 watchdog 的报错里是可读的（`detokenizer_0` / `detokenizer_router`）。
4. **`detokenizer_worker_num == 1` 时完全走另一条分支并提前 `return`** ——**没有 router，没有临时地址**。所以「单 worker」是快路径，「多 worker」多一层进程与一次额外跳转。**默认值是 1，说明多数部署不需要那层 router。**

**`Engine` 的 IPC 侧门面方法全是一个形状：构造请求对象 → `tokenizer_manager.generate_request(...)` → 取一次 `__anext__()`。**

```python
generator = self.tokenizer_manager.generate_request(obj, None)

if stream:
    def generator_wrapper():
        while True:
            try:
                chunk = self.loop.run_until_complete(generator.__anext__())
                yield chunk
            except StopAsyncIteration:
                break
    return generator_wrapper()
else:
    ret = self.loop.run_until_complete(generator.__anext__())
    return ret
```

**五处：**

1. **同步 `generate` 用 `self.loop.run_until_complete` 驱动异步生成器** ——于是 `Engine` 既提供同步 API 又不需要在内部起线程。**代价是「一个 Engine 实例在一个时刻只能跑一个 `run_until_complete`」**——`self.loop` 是共享的，**同步 API 天然不可并发**。
2. **`stream=True` 返回的是**同步生成器**（`generator_wrapper`）而不是异步生成器** ——调用方 `for chunk in engine.generate(..., stream=True)` 能正常工作，但**每次 `next()` 都会 `run_until_complete`**，于是「边收边处理」的 CPU 时间与调度器循环争用同一个 loop。
3. **`stream` 分支只在 `StopAsyncIteration` 时退出** ——若底层生成器抛别的异常，它会**穿过 `generator_wrapper`** 直接给到调用方。**这是一个正确的选择**（异常不吞），但它绕过了 `run_until_complete` 的正常收尾路径。
4. **`async_generate` 的差别只有一句：`if stream is True: return generator; else: return await generator.__anext__()`** ——**`is True` 而不是真值判断**，于是 `stream=1` 会走 else 分支。**在这两个方法上这是不一致的：同步版用 `if stream:`，异步版用 `if stream is True:`。**
5. **`generate` 与 `async_generate` 的参数列表逐字重复（近 50 个参数），且 `encode`/`async_encode` 也重复一遍** ——**四份签名、四份 `ReqInput` 构造**。注释用「The arguments of this function is the same as `sglang/srt/managers/io_struct.py::GenerateReqInput`. Please refer to `GenerateReqInput` for the documentation.」把文档责任推给 `io_struct`，**但代码重复仍在**：加一个字段要改四处。

**`_resolve_routed_dp_rank` 把「无意义的参数」归一成 `None`。**

```python
if routed_dp_rank is not None:
    num_dp_ranks = get_parallel().num_dp_ranks
    if num_dp_ranks <= 1 and routed_dp_rank == 0:
        logger.debug(f"routed_dp_rank={routed_dp_rank} is ignored because num_dp_ranks={num_dp_ranks}")
        return None
    if routed_dp_rank < 0 or routed_dp_rank >= num_dp_ranks:
        raise ValueError(f"routed_dp_rank={routed_dp_rank} out of range [0, {num_dp_ranks})")
```

**三处：**

1. **`num_dp_ranks <= 1 and routed_dp_rank == 0` → 返回 `None`** ——「只有一路 DP 时指定 0 号」等价于不指定。**归一化让下游不必处理这个退化情形**，代价是「用户显式指定」与「没指定」在下游不可区分（日志用 debug 级别说明，几乎看不到）。
2. **范围校验在归一之后** ——于是 `routed_dp_rank=5` 在单 DP 时**不会**被归一（因为不等于 0），会走范围校验并报错。**顺序正确：先处理退化，再校验非法。**
3. **正数 `num_dp_ranks` 与 `get_parallel()` 的全局配置耦合** ——`Engine` 的这个方法读的是全局 `parallel` 状态，而不是构造时传入的参数。**在这套代码里全局配置是「发布后只读」的**（见 `_launch_subprocesses` 里的 `publish`），所以读得到；但这也意味着「同一进程里两个不同配置的 Engine」无法共存。

**`SchedulerInitResult` 是一个「形状随部署模式变化」的 dataclass。**

```python
@dataclasses.dataclass
class SchedulerInitResult:
    """Result from launching schedulers."""

    scheduler_infos: List[Dict[str, Any]]
    all_child_pids: List[int] = dataclasses.field(default_factory=list)
    wait_for_ready: Callable[[], None] = lambda: None
    block_until_scheduler_exits: Callable[[], None] = lambda: None
    engine_info_bootstrap_server: Optional[Any] = None
    # Rust-server mode only: a KV bootstrap server the Rust server cannot serve.
    kv_bootstrap_server: Optional[Any] = None
    # Rust-server mode only, for the SIGTERM drain ...
    scheduler_procs: List[Any] = dataclasses.field(default_factory=list)
    rust_listener_procs: List[Any] = dataclasses.field(default_factory=list)
```

**五处：**

1. **两个 `Callable` 字段的默认值是 `lambda: None`** ——于是「没有额外工作要等」与「没实现」不可区分。**这让 `_launch_subprocesses` 可以统一调用 `scheduler_init_result.wait_for_ready()` 而不用判空。**
2. **两个字段带「Rust-server mode only」注释** ——`kv_bootstrap_server` 与 `scheduler_procs` / `rust_listener_procs` 只在 `SGLANG_RUST_SERVER` 模式填充。**于是这个 dataclass 同时承载「Python 模式」与「Rust 模式」两套运行形态**，字段的实际含义取决于外部环境变量。
3. **`all_child_pids` 是 `List[int]` 而 `scheduler_procs` 是 `List[Any]`** ——前者只留 pid（给外部监控用），后者留进程对象（给 SIGTERM drain 用）。**同一个概念两种表示，因为用途不同。**
4. **`engine_info_bootstrap_server` 在 `_launch_subprocesses` 里被事后赋值**（`scheduler_init_result.engine_info_bootstrap_server = engine_info_bootstrap_server`）——**说明它是「拉起调度器之前就已经创建」但在「结果对象生成之后」才挂上去的。** 顺序有点绕：先建 server，再拉起 scheduler，再把 server 挂到结果上。
5. **`block_until_scheduler_exits` 与 `_block_until_follower_schedulers_exit` 同名不同层** ——前者是字段，后者是模块函数。**前者只在非零 rank 分支被赋值**（本文件的 `_launch_scheduler_processes` 里定义的闭包），于是零 rank 上它是那个空 lambda。

**`shutdown` 分三种形态，而第一种是「我不是 owner」。**

```python
def shutdown(self):
    """Shutdown the engine; block until the scheduler subprocess releases
    its GPU context so the caller can immediately reallocate on the same
    device."""
    if self._attached:
        if isinstance(self.tokenizer_manager, TokenizerManager):
            mm_processor = getattr(self.tokenizer_manager, "mm_processor", None)
            if mm_processor is not None:
                mm_processor.shutdown()
            self.tokenizer_manager.cuda_vmm_feature_transport.shutdown()
        return
```

**三处：**

1. **`_attached` 为真时只关自己的两个资源** ——因为 `attach_tokenizer_worker` 建出来的 Engine「没有自己的子进程」，杀掉兄弟进程是灾难。**注释在 `attach_tokenizer_worker` 的 docstring 里写明了：「The returned Engine has no subprocesses of its own」。**
2. **docstring 说明这个函数是**阻塞**的，且阻塞的理由是「让调用方可以立刻在同一设备上重新分配显存」** ——这是一条**可观测的语义承诺**（不是「尽力而为」）。
3. **`getattr(..., None)` 而不是直接访问 `mm_processor`** ——因为只有多模态版本的 `TokenizerManager` 才有它。

**owner 形态下的顺序是关键：先优雅停 daemon，再一刀切进程树。**

```python
# Gracefully stop weight cache daemons *before* the blanket
# kill_process_tree below, so their SIGTERM handlers can unlink the
# .sock/.ready files instead of being SIGKILLed and leaving stale state.
daemon_procs = getattr(self, "_weight_cache_daemon_procs", None)
if daemon_procs:
    self._terminate_weight_cache_daemons(daemon_procs)
    self._weight_cache_daemon_procs = []

kill_process_tree(os.getpid(), include_parent=False, wait_timeout=60)
```

**四处：**

1. **注释说明了为什么必须分开处理**：`kill_process_tree` 大概率用 `SIGKILL`，而 **SIGKILL 不给进程清理机会**，于是 daemon 留下的 `.sock` / `.ready` 文件会成为下次启动的脏状态。**「先 SIGTERM 等一会儿，再 SIGKILL」是所有带落盘副作用的子进程的标准退出顺序。**
2. **`include_parent=False`** ——不能杀掉自己（否则 `finally` 里的清理不执行）。
3. **`wait_timeout=60`** ——**这是「阻塞承诺」的数字**。60 秒是一个不短的上界，说明「等调度器释放 GPU 上下文」可能真的慢。
4. **`finally` 里再关 `mm_processor` 与 `cuda_vmm_feature_transport`** ——**与 `_attached` 分支做的事一样，但这一步在 owner 分支的 `finally` 里**：即使 `kill_process_tree` 抛异常，TCP/ZMQ 与 CUDA VMM 的传输层仍会被关。**两个分支都做同一件事，说明它是「本进程持有的资源」而不是「进程树的资源」。**

**`atexit` + `__enter__`/`__exit__` + 显式 `shutdown` 三条退出路径都要幂等。**

```python
def __enter__(self):
    return self

def __exit__(self, exc_type, exc_value, traceback):
    self.shutdown()
    return False
```

**`return False` 而不是 `None`** ——所以 `with` 块里的异常照常传播。**这一点必须显式写：返回真值会吞掉异常。** 而「`atexit` 注册的 `shutdown` 可能在一个已经 `shutdown` 过的对象上再跑一次」这件事，靠的是各字段被置 `None` / 空列表（`self._multi_tokenizer_shm = None`、`self._weight_cache_daemon_procs = []`）——**没有显式的 `_shutdown_done` 标志**，于是幂等性靠「每个清理动作对已清理状态安全」来保证。

## 关键取舍

**源码事实：** `Engine` 的 docstring 声明三个组件（`TokenizerManager` 在主进程、`Scheduler` 与 `DetokenizerManager` 在子进程），并声明「HTTP server、Engine、TokenizerManager 都在主进程」「进程间通信走 ZMQ、每个进程一个端口」。

**源码事实：** `atexit.register(self.shutdown)` 之前先把 `self.tokenizer_manager` 预置为 `None`，注释说明是为了让提前失败时的 `atexit` 回调不撞 `AttributeError`；`_launch_subprocesses` 里先 `snapshot_context()` 再 `publish(server_args, role="tokenizer")`，失败时 `restore_context(context_before_publish)`（`except BaseException`）。

**源码事实：** `_launch_scheduler_processes` 是 `classmethod`（可被 Ray 等后端覆盖），按 `(pp_rank, tp_rank)` 循环 `mp.Process`，`mp.Pipe(duplex=prelaunch_dp_schedulers)`，并在 `memory_saver_adapter.configure_subprocess()` / `foundry_adapter.configure_subprocess()` / `numa_utils.configure_subprocess()` 三个上下文内 `proc.start()`；`placement_group` 仅在非 None 时作为关键字参数传入（注释：a subclass written against the three-argument signature must keep working）。

**源码事实：** `wait_for_ready` 是闭包，副作用是 `scheduler_infos.extend(infos)`，并调用 `merge_scheduler_info_layouts(infos)`（注释：Each PP stage reports only its own L3 pools）；`all_child_pids` 仅在「有 DPC 且非预拉起」时从 `SCHEDULER_PIDS_ARG` 补充。

**源码事实：** `_launch_detokenizer_subprocesses` 在 `detokenizer_worker_num == 1` 时起单个进程并提前返回；否则为每个 worker 用 `tempfile.NamedTemporaryFile(delete=False)` 生成 `ipc://` 地址、**就地改写 `port_args.detokenizer_ipc_name` 并在 `finally` 还原**，最后起 `run_multi_detokenizer_router_process` 接管原地址。

**源码事实：** `_launch_subprocesses` 的顺序是：`configure_logger` → `server_args.resolve_once()` → `_set_envs_and_config` → `load_plugins`（防御性）→ `check_server_args` → `resolve_auto_parsers` → 快照/发布 → （`_check_rust_server_warmups`、`PortArgs.init_new`、bootstrap server、weight cache daemon）→ 拉起调度器 → 弹性专家备份 → 非零 rank 分支（无 tokenizer、`wait_for_ready`、可选 `SGLANG_BLOCK_NONZERO_RANK_CHILDREN`、SIGTERM 处理、dummy health server）→ Rust 模式分支 → detokenizer → tokenizer manager（`tokenizer_worker_num == 1` 用 `init_tokenizer_manager_func`，否则 `MultiTokenizerRouter`）→ `wait_for_ready` → `_set_startup_time` → 复制 `max_req_len` / `max_req_input_len` → `SubprocessWatchdog(schedulers + detokenizers)` 启动。

**源码事实：** 非零 rank 节点的 SIGTERM 由 `_handle_follower_sigterm` 只打日志（注释：Non-zero ranks cannot drain on their own: rank 0 stops every TP rank via the ShutdownReq broadcast, and the orchestrator's kill timeout is the backstop）。

**源码事实：** `generate` / `async_generate` 都是「构造 `GenerateReqInput` → `tokenizer_manager.generate_request(obj, None)` → 取 `__anext__()`」；同步版用 `self.loop.run_until_complete` 驱动，`stream=True` 时返回一个内部反复 `run_until_complete` 的**同步生成器**；异步版用 `if stream is True`（同步版用 `if stream:`）。`encode` / `async_encode` / `rerank` 同构，共用 `EmbeddingReqInput`。

**源码事实：** `_ensure_event_loop` 三级回退（运行中 loop → 策略取 loop → 新建并设置）；`attach_tokenizer_worker` 从共享内存 `multi_tokenizer_args_{parent_pid}` 读 `port_args`/`server_args`/`scheduler_info`，用 `cls.__new__(cls)` 绕过 `__init__`，`_attached = True`，`_scheduler_init_result` 用 `SimpleNamespace(scheduler_infos=[info], all_child_pids=[])` 伪造成立；docstring 声明「Weight updates and other RPCs must go through the parent Engine」。

**源码事实：** `shutdown` 三形态：`_attached` 只关 `mm_processor` 与 `cuda_vmm_feature_transport` 后返回；owner 先 unlink 共享内存、停 watchdog、**优雅终止 weight cache daemon（注释：so their SIGTERM handlers can unlink the .sock/.ready files instead of being SIGKILLed and leaving stale state）**、再 `kill_process_tree(os.getpid(), include_parent=False, wait_timeout=60)`；`finally` 里再关 `mm_processor` 与 `cuda_vmm_feature_transport`。

**源码事实：** `SchedulerInitResult` 的两个 `Callable` 字段默认 `lambda: None`；`kv_bootstrap_server` / `scheduler_procs` / `rust_listener_procs` 标注为 Rust 模式专用；`engine_info_bootstrap_server` 在 `_launch_subprocesses` 里事后赋值。

**架构推论：** 「进程数由配置乘出来」让拉起逻辑变成一个多维循环加一堆条件分支，而**每个分支都只被少数部署形态覆盖**——单机单卡走不到 DPC 分支、纯 Python 模式走不到 Rust 分支、非零 rank 走不到 detokenizer 分支。**这类代码的正确性只能靠「每种形态都有人跑」，而不是靠单测。** 可维护性的加固点在于**把每种形态的可观测信号打全**（哪条分支被选中、起了几个进程、名字是什么），本文件的 `names` 列表与 startup timing 日志正是在做这件事。

**架构推论：** 「先发布全局配置、再校验」这种顺序是「下游拒绝已发布记录」逼出来的。**当一条链路里有一方对状态敏感时，顺序就成了隐式契约**——而它只写在注释里，重构时极易被打乱，且打乱后的症状是「启动随机失败」。主核里凡是有「全局上下文/会话/GUC 只读锁」的地方，都应当把「谁能写、什么时候能写」做成可检查的前置条件。

**架构推论：** `Engine` 的同步 API 共享一个 event loop，于是**同步路径天然不可并发**。这是「给脚本用」与「给服务用」两种诉求的折中：脚本要 `run_until_complete` 的简单，服务要 `async_generate` 的并发。**同一个对象同时提供两种入口，等于让调用方自己承担「别把同步 API 用在并发场景」的责任**——而这条约束在签名上完全看不出来。

**架构推论：** 「优雅停子进程再一刀切」说明**带落盘副作用的子进程不能靠 SIGKILL 收尾**。这条规则在容器化部署里经常被忽略（SIGTERM 之后很快就 SIGKILL），于是留下 stale socket 与 stale ready 文件，下次启动把它们读成「活着」。主核里凡是有「pid 文件 / socket / 锁文件」的组件，退出路径都必须显式清理并在启动时容忍残留。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/entrypoints/engine.py` | `Engine` | 引擎门面（主进程持有 tokenizer，子进程跑调度与 detokenize） |
| `python/sglang/srt/entrypoints/engine.py` | `SchedulerInitResult` | 拉起结果（infos、child pids、两个待调用回调、模式专用字段） |
| `python/sglang/srt/entrypoints/engine.py` | `Engine._launch_subprocesses` | 拉起总流程（环境配置、上下文发布/回滚、三种模式分支） |
| `python/sglang/srt/entrypoints/engine.py` | `Engine._launch_scheduler_processes` | 按 PP×TP 起调度器进程（可覆盖，支持 DPC 预拉起） |
| `python/sglang/srt/entrypoints/engine.py` | `Engine._launch_detokenizer_subprocesses` | 起 detokenizer（单份直连 / 多份加 router） |
| `python/sglang/srt/entrypoints/engine.py` | `Engine._init_tokenizer_worker` | 为多 tokenizer 模式建本进程的 worker（私有 IPC 地址） |
| `python/sglang/srt/entrypoints/engine.py` | `Engine.attach_tokenizer_worker` | 从共享内存加入已有引擎（无自有子进程） |
| `python/sglang/srt/entrypoints/engine.py` | `Engine.generate` / `async_generate` | 生成入口（同步用共享 loop 驱动异步生成器） |
| `python/sglang/srt/entrypoints/engine.py` | `Engine.encode` / `rerank` | 向量与重排入口（共用 `EmbeddingReqInput`） |
| `python/sglang/srt/entrypoints/engine.py` | `Engine.shutdown` | 三形态退出（attached / owner / 半初始化） |
| `python/sglang/srt/entrypoints/engine.py` | `Engine._ensure_event_loop` | 事件循环三级回退 |
| `python/sglang/srt/entrypoints/engine.py` | `Engine._resolve_routed_dp_rank` | DP rank 归一与范围校验 |
| `python/sglang/srt/entrypoints/engine.py` | `init_tokenizer_manager` | 构造 tokenizer manager 并做模板与 parser 自动探测 |
| `python/sglang/srt/entrypoints/engine.py` | `_set_startup_time` | 汇总各 rank 启动耗时并打一条结构化日志 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/entrypoints/engine.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/entrypoints/engine.py)
- [Python 文档：multiprocessing 与进程间管道](https://docs.python.org/3/library/multiprocessing.html)
- [ZeroMQ 文档：IPC 传输](https://zguide.zeromq.org/docs/chapter2/)

## 与主核 / AI 的关系

`Engine` 与主核（多模态数据库内核）在「**把一组进程拉起来并让它们一起活、一起死**」这件事上是同类：PostgreSQL 的 postmaster 也要 fork checkpointer / walwriter / autovacuum launcher / per-connection backend，并在退出时按序收尾。

**启动期失败的两种善后机制必须分工明确。** `Engine` 用「上下文快照回滚」处理「还没 spawn」段，用「`atexit` → `shutdown`」处理「已经 spawn」段。主核里 postmaster 用 `PG_TRY`/`PG_CATCH` 处理未完成的 `fork`，用崩溃重启循环处理已启动的进程。**判据是「有没有产生外部副作用」**：没有副作用才能纯回滚，有副作用就只能事后清理。

**「全局配置先发布、后校验」是一条被下游逼出来的顺序。** 主核里同样存在：`GUC` 一旦生效，某些校验就拒绝在只读状态下做。**这类顺序约束必须写成前置条件而不是注释**，否则重构会打乱它，而症状是「启动随机失败」。

**优雅退出必须区分「有落盘副作用的子进程」与「纯内存子进程」。** 这里 daemon 先 SIGTERM（让它 unlink socket 与 ready 文件）、其余一刀切；主核里 checkpointer 要写完 checkpoint 再退，而普通 backend 直接终止。**容器化环境里 SIGTERM→SIGKILL 的间隔往往短于清理所需时间，所以「启动时容忍残留」与「退出时尽力清理」要同时具备。**

**同一对象同时提供同步与异步入口，等于把并发责任交给调用方。** `Engine.generate` 共享一个 event loop，同步路径不可并发。主核里没有对应物（它是进程模型），但在 AI 侧——**agent 工具链里「同步 SDK 调用」与「异步编排」混用会得到同样的隐性串行**，而它在压测之前不会暴露。

对 agent 工程最直接的价值有三条。其一：**「拉起多进程」的代码要为每种拓扑留可观测信号**（起了几个、叫什么、哪条分支），否则排障只能靠猜。其二：**子进程的退出顺序要按「有没有落盘副作用」分层**，别让一刀切毁掉清理逻辑。其三：**`attach_tokenizer_worker` 这种「子进程只干活、决策权留在父进程」的模式**，对应 agent 里「worker 只执行、状态与 RPC 都归主控」——**把 RPC 收口到一个 owner 能避免多个 worker 各自改全局状态**。
