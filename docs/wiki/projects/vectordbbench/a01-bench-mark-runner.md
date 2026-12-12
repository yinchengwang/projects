---
project: vectordbbench
feature: bench-mark-runner
title: BenchMarkRunner 的基准生命周期
page_type: feature
schema_version: 2
refs:
  - path: vectordb_bench/interface.py
    symbols: [BenchMarkRunner, SIGNAL, benchmark_runner, global_result_future]
  - path: vectordb_bench/backend/task_runner.py
    symbols: [TaskRunner, CaseRunner, RunningStatus]
  - path: vectordb_bench/backend/assembler.py
    symbols: [assemble_all]
  - path: vectordb_bench/backend/utils.py
    symbols: [kill_proc_tree]
  - path: vectordb_bench/restful/app.py
    symbols: [get_status, run, stop]
---

# BenchMarkRunner 的基准生命周期

## 先讲个场景

你在一台压测机上起 `vdbbench` 的 Streamlit 页面，勾了三种用例：Milvus 的 1M 性能用例、pgvector 的 100K 性能用例、一个容量用例。点下 Run Your Test 之后，页面右上角出现一行小字：`Running Task 2 / 3`，底下一条进度条走到三分之二。你切到另一个标签页去看文档，五分钟回来刷新，进度是 `Running Task 3 / 3`；再点一下 Stop，进度条消失，按钮变回可点。整个过程里页面没有连过一次数据库，也没有在任何地方读过"目前跑到第几个用例"这种状态——它只调了一个方法，然后每秒问一次"还在跑吗"。

于是有五个很自然的问题。第一，那个 `2 / 3` 里的两个数字分别是谁算的？第二，为什么不直接看后台线程或进程活没活着？第三，从"点了按钮"到"进度条动起来"中间那几百毫秒里，如果用例装配失败（比如某个库的客户端包没装），页面怎么知道该报错而不是一直显示在跑？第四，Stop 按钮到底杀了什么——是不是只把界面上的旗子降下来，后台还在闷头往库里灌数据？第五，最难想清楚的那个：如果同时开两个浏览器标签都点一次 Run，会发生什么，为什么？

答案都落在 `vectordb_bench/interface.py` 的 `BenchMarkRunner` 这一个类里，而且只有一百来行。它做的事也不复杂：**记住"当前这一批任务"是哪个对象、把这一批任务交给一个子进程去串行跑、在子进程每跑完一条用例时从管道里收一个信号、把这信号翻译成"进度前进一格"**。但它的几个决定都很硬：

- 整个进程里只有**一个** `BenchMarkRunner` 实例，叫 `benchmark_runner`，在模块 import 时就被 new 出来；
- "有没有任务在跑"这件事的**唯一权威**是 `self.running_task` 这个字段，而不是线程表或进程表；
- 父进程与子进程之间只有**一条单向管道**，方向永远是子 → 父，父进程从不用它下发命令；
- 停止不是"请求子进程优雅退出"，而是直接对整棵子进程树发 `SIGTERM`，两秒后再补 `SIGKILL`。

这一页要讲的就是这四条决定合起来形成的那个生命周期：一次 `run()` 从提交到结果落盘，中间的每一个状态是谁写的、写在哪、谁在读；以及一个最反直觉的细节——**进度不会自己前进，必须有人来问**。看懂之后你会明白为什么 Streamlit 页面要用一个每秒重跑的 fragment 来渲染状态，会明白为什么停止之后不能再提交，也会明白这个设计在多进程部署时会立刻失效。

## 一句话职责

`BenchMarkRunner` 是 vdbbench 的**运行门面**：它持有唯一的 `benchmark_runner` 单例，用 `run(tasks, task_label)` 把一批 `TaskConfig` 装配成 `TaskRunner` 并用一个 `spawn` 子进程串行跑完，用 `has_running()` 从 `mp.Pipe` 里抽取子进程上报的 `SIGNAL`（`WIP` 带用例下标、`SUCCESS` 无载荷、`ERROR` 带错误串）来推动 `CaseRunner.status` 从 `PENDING` 走到 `FINISHED`，用 `get_tasks_count()` 与 `get_current_task_id()` 给出"共几条 / 已完成几条"，用 `stop_running()` 关掉收端并杀掉整棵子进程树。

## 机制是什么

### 它解决什么

四个具体问题，每一个都对应类里的一段代码：

1. **让"当前这一批"有唯一归属**。一批任务提交之后，界面需要的不是"某个函数正在执行"这种瞬时信息，而是"这一批一共几条、每条对应哪个 `TaskConfig`、跑到第几条了"。这三件事只能挂在一个能活过多次界面刷新的对象上，所以有了 `TaskRunner`（一个批次）与 `CaseRunner`（批次里的一条），而 `BenchMarkRunner` 就是持有当前 `TaskRunner` 的那只手。Streamlit 的脚本模型每次交互都会从头重跑一遍，任何放在局部变量里的状态都会丢，这就是"状态必须挂在模块级单例上"的真正原因。
2. **让长任务不阻塞界面**。一次 1M 规模的性能用例要跑几十分钟，中间还要下载数据集、建索引。如果 `run()` 是同步的，Streamlit 那个线程会被占死，页面连 Stop 都点不动。所以真正的执行被交给了 `concurrent.futures.ProcessPoolExecutor` 的一个 worker，`run()` 只负责提交然后立刻返回。
3. **让"进度"这件事不需要查询子进程**。子进程是一个独立的 Python 解释器，父进程没法随手读它的局部变量。要拿进度，只有三条路：共享内存、写文件、或者开一条 IPC 通道。vdbbench 选了第三条，而且把它做到最窄——一条管道，三个信号，载荷分别是一个整数、一个 `None`、一个字符串。
4. **让"停"真的停**。基准测试最怕的不是跑得慢，而是"以为停了、其实还在往被测库里灌数据"，那样下一轮测出来的数字全是脏的。所以停止路径不做礼貌协商：对每条 `CaseRunner` 调一次 `stop()`（停掉它手上的并发搜索线程池），再对当前进程的全部子进程 `SIGTERM`，等两秒，还活着就 `SIGKILL`。

### 它不解决什么

四条边界，都是读这段代码时最容易高估它的地方：

- **不提供"任务被持久化"的保证**。`running_task`、`latest_error`、`global_result_future` 全在内存里。进程重启之后，"上一批跑到哪了"这个问题没有任何答案，只有已经 `flush()` 到磁盘的 `result_*.json` 还留着。也就是说：**运行中的进度是易失的，只有完成的结果是持久的**。
- **不提供多实例一致性**。`benchmark_runner` 是模块级对象，一个解释器里只有一份。用 `uvicorn --workers 4` 或 Streamlit 的多 session 部署时，每个进程各有一份 `running_task`，于是"已经有一个任务在跑"这个判断只在单进程内成立，四个 worker 可以同时提交四批任务，一起压同一个数据库。这个设计假定"一台机器、一个进程、一个人"。
- **不做"取消即回滚"**。`stop_running()` 会把 `global_result_future` 置空，但那只是丢引用，**不是** `future.cancel()`。如果 future 还没开始执行，它仍然会在池里跑起来；已经开始的，靠 `kill_proc_tree()` 把进程杀掉。被杀的那一刻，被测库里那些已经插入的行不会回滚——那是被测数据库的事，不是门面的事。
- **不保证信号一定被处理完**。`_try_get_signal()` 全仓只有一个调用点：`has_running()`，而 `run()` 自己不抽管道。如果父进程从提交之后就再也没人调过 `has_running()`（比如界面被关掉了），管道里的信号就一直躺着，`running_task` 永远是那个非 `None` 的对象，"在跑"这个状态永远不会结束。

### 上下游是谁

- **上游是三个入口，都汇到同一个单例**：Streamlit 前端在 `submitTask` 的 `runHandler` 里调 `set_drop_old` / `set_download_address` / `run`，并用一个 `run_every` 定时重跑的 fragment 调 `has_running()` 与另外两个计数方法；REST 服务在 `/run` 里先 `has_running()` 再 `run`，`/get_status` 里三个方法一起调，`/stop` 里只调 `stop_running()`；命令行在 `run` 之后直接 `while benchmark_runner.has_running(): time.sleep(1)`，捕获 `KeyboardInterrupt` 时调 `stop_running()`。三条入口没有任何一个自己实现进度逻辑，这是这张图最想说明的事。
- **下游是装配器与执行器**：`Assembler.assemble_all(run_id, task_label, tasks, dataset_source)` 负责把 N 个 `TaskConfig` 变成一个 `TaskRunner`（里面是 N 个 `CaseRunner`），并可能抛 `FilterNotSupportedError`；`CaseRunner.run(drop_old)` 负责真正跑一条用例并返回 `Metric`。门面自己不做任何一次插入、查询或建索引。
- **邻居是管道**：`mp.Pipe()` 返回的两端一分为二——收端留给父进程，发端只作为参数传给子进程，父进程此后不再持有它。方向的单向性是刻意的：父进程要表达"停"，走的是信号（`kill_proc_tree`），不走这条管道。

<figure class="wiki-viz" data-viz="vdb-benchmark-runner-layers" data-kind="arch-layers" data-title="Streamlit、REST、CLI 三条入口都汇到同一个 benchmark_runner 单例，再向下分成装配、子进程执行与管道回报四层"></figure>

## 数据结构长什么样

### 五个字段与一个全局变量

`BenchMarkRunner` 的实例状态少得有点意外，`__init__` 里只设了四个字段，第五个字段要等第一次 `run()` 才被创建：

| 字段 | 类型 | 初值 | 谁写 | 谁读 |
---|---|---|---|---|
| `running_task` | `TaskRunner \| None` | `None` | `run()` 成功后赋值；`SUCCESS` / `ERROR` / `_clear_running_task` 置 `None` | `run()` 的前置检查、`has_running()`、两个计数方法、停止路径 |
| `latest_error` | `str \| None` | `None` | `run()` 开头清空；`ModuleNotFoundError` / `FilterNotSupportedError` / `ERROR` 信号写入 | 前端在"没在跑"时渲染 `st.error` |
| `drop_old` | `bool` | `True` | 只有 `set_drop_old()` 写 | 子进程里的 `_async_task_v2` 读 |
| `dataset_source` | `DatasetSource` | 按环境变量定 | `set_download_address()` 或构造时 | `Assembler.assemble_all` 用它决定数据集从哪下 |
| `receive_conn` | `Connection` | **不存在** | 只在 `run()` 里 `mp.Pipe()` 之后创建 | `_try_get_signal()`、`_clear_running_task()` |

第五行值得单独说：`__init__` 里**没有** `self.receive_conn = None`。这个属性是 `run()` 执行到 `self.receive_conn, send_conn = mp.Pipe()` 那一行时才被凭空创建出来的。直接后果是：在第一次 `run()` 之前调 `stop_running()`，会走到 `_clear_running_task()` 里的 `if self.receive_conn:` 并抛 `AttributeError`。这不是理论风险——REST 的 `/stop` 是任何时候都能被 curl 到的，而它无条件调 `stop_running()`。

还有一个字段不在实例上，而在模块级：`global_result_future`。它被三处读写——`_run_async` 里赋成 `executor.submit(...)` 的返回值，`_try_get_signal` 收到 `SUCCESS` 时清空，`_clear_running_task` 时清空。既然这三处都在同一个模块里，把它做成实例字段本来也可以；做成模块级 `global` 的代价是，同一个进程里如果存在两个 `BenchMarkRunner` 实例（测试里很容易这么干），它们会互相覆盖这个引用。

### SIGNAL 三个值与线上的载荷

`SIGNAL` 是只有三个成员的枚举，值分别是 0、1、2。真正区分消息的不是这三个数字，而是**载荷的类型**——三种信号对应三种互不重叠的载荷：

| 值 | 名字 | 载荷 | 父进程收到后做什么 | 谁发的 |
|---|---|---|---|---|
| 0 | `SUCCESS` | `None` | 清空 `global_result_future`、把 `running_task` 与 `receive_conn` 置 `None` | 子进程跑完所有用例、结果已 `flush()` 之后 |
| 1 | `ERROR` | 错误字符串 | 写进 `latest_error`，然后走 `_clear_running_task()` 整条清理路径 | 子进程的兜底 `except`，或 `run()` 里的装配异常 |
| 2 | `WIP` | 一个 `int`（用例下标，从 0 起） | `running_task.set_finished(idx)`，把那一格标成 `FINISHED` | 子进程每条用例的 `finally` |

管道上跑的是二元组 `(SIGNAL, payload)`。这个形状有一个好处：父进程的处理逻辑可以用一个 `if/elif/else` 三分支写完，不需要任何"消息类型 + 消息体"的两级解析。也有一个坏处：`SUCCESS` 的 `0` 和 `ERROR` 的 `1` 看起来像退出码，但它们跟子进程的真实退出码毫无关系——子进程即使被 `SIGKILL` 掉，也不会有任何一条 `ERROR` 被发出来。

### 进度视图：两个计数方法落在同一份数据上

进度是 `TaskRunner` 上的一套极小 API：

| 方法 | 实现 | 未运行时返回 | 语义 |
|---|---|---|---|
| `num_cases()` | `len(self.case_runners)` | 门面返回 `0` | 这一批一共几条用例，提交之后**不会再变** |
| `num_finished()` | 数 `status == RunningStatus.FINISHED` 的条数 | 门面返回 `-1` | 已处理完的条数（含失败与超时的） |
| `set_finished(idx)` | `self.case_runners[idx].status = RunningStatus.FINISHED` | — | 点亮一格 |

注意 `-1` 这个返回值：`get_current_task_id()` 在没有任务时返回 `-1` 而不是 `0`，这样前端可以把它和"刚提交、一条都还没跑完"的 `0` 区分开。也注意 `num_finished()` 是**每次现数**，不是维护一个计数器——所以它对顺序完全不敏感，`WIP` 即使乱序到达（管道保证同进程顺序，但异常路径可能让某条用例不经过 `finally`），数出来的结果依然是"点亮了几格"。

`CaseRunner` 的 `status` 初值是 `RunningStatus.PENDING`，由 `Assembler.assemble` 在构造时写死。整个生命周期里只有 `set_finished` 会改它，没有任何地方把它改回 `PENDING`——想重跑同一批，只能重新提交、重新装配一份新的 `TaskRunner`。

<figure class="wiki-viz" data-viz="vdb-run-pipe-roundtrip" data-kind="sequence-diagram" data-title="一次 run 的往返：父进程生成 run_id、建管道、交给子进程；子进程逐条 send WIP，最后 send SUCCESS"></figure>

## 怎么实现的

### 第一步：单例在 import 的时候就存在

`interface.py` 的最后一行是 `benchmark_runner = BenchMarkRunner()`。它不在任何函数里，也不在 `if __name__` 保护块里，所以只要有人 `from vectordb_bench.interface import benchmark_runner`，这个实例就被构造出来了。构造过程本身很轻：设四个字段，然后按环境变量选数据集源——`ALIYUNOSS` 走阿里云 OSS，`IR_DATASETS` 走 ir_datasets，其余情况一律 `DatasetSource.S3`。

单例的收益是三个入口共享同一份状态；代价是把"进程"当成了"应用"的边界。这一点在 Streamlit 下看起来天经地义（一个页面一个进程），在 REST 下就变成了一条隐含约束：`app.run(host="0.0.0.0", port=5000)` 用的是 Flask 的内置服务器，单进程单线程模型，所以门面的单例语义刚好成立；一旦换成多 worker 的 WSGI 容器，`/run` 的"已经有一个在跑就拒"就会失效。

### 第二步：run 的四道闸门与一个空窗

`run()` 的执行顺序是固定的，而且这个顺序本身有信息量：

```python
self.latest_error = ""
if self.running_task is not None:
    return False
if len(tasks) == 0:
    return False
run_id = uuid.uuid4().hex
task_label = task_label if task_label else run_id
self.receive_conn, send_conn = mp.Pipe()
```

前两句是"清错误"和"拒重复提交"，第三句是"拒空提交"，第四句生成 `run_id`，第五句把 `task_label` 兜底成 `run_id`，第六句建管道。**闸门在读 `running_task` 时并不先抽一次管道**——它直接看 `self.running_task is not None`。也就是说，如果上一批任务其实已经在子进程里跑完、`SUCCESS` 还躺在管道里没人取，`run()` 仍然会认为"还在跑"并返回 `False`。

这个差异在三个入口里的表现完全不同：REST 的 `/run` 在调 `run()` 之前先调了 `has_running()`，那一次调用顺手把管道抽干，所以它不会误判；Streamlit 的 `runHandler` 不调 `has_running()`，但它依赖页面那个每秒重跑的 fragment 已经把状态推到最新；命令行则**根本不看 `run()` 的返回值**，于是被拒的提交在 CLI 里表现为"提交完之后卡在那里等一个旧任务"，用户看到的现象是"我明明点了运行，它却在等上一个"。

### 第三步：run_id 与 task_label 的分工

`run_id` 是 `uuid4().hex`，32 位十六进制、没有连字符。它往下传给 `Assembler.assemble_all`，成为 `TaskRunner.run_id`，再成为 `TestResult.run_id`。`task_label` 如果调用方没给，就直接等于 `run_id`。

两者的用途完全不重叠，混起来会读错代码：

- `run_id` 是**机器用的**，用来把同一批结果归到一起。`ResultCollector.collect` 默认就按 `run_id` 分组，所以同一批里几个不同数据库的结果，会先在内存里合成一个 `TestResult` 再返回。
- `task_label` 是**人用的**，用来给结果文件命名。`TestResult.file_fmt` 是 `result_{日期}_{label}_{db}.json`，占位符里没有 `run_id`。

所以"改了 `task_label` 会不会影响结果分组"这个问题的答案是：不会，分组看 `run_id`；但"两次用了同一个 `task_label` 会不会撞文件名"的答案是：会，同一天同一个 label 同一个库，文件名完全一样。

### 第四步：mp.Pipe 只做单向回报

`self.receive_conn, send_conn = mp.Pipe()` 这一行同时产生两端。父进程把收端存进字段，把发端留在局部变量里只做一件事：作为参数传给子进程。此后父进程的代码里再也拿不到发端——这是刻意断开的，因为父进程对子进程只有一个动作，就是"停"，而"停"走的是信号不是管道。

单向性带来两个直接后果。第一，父进程永远不需要处理"子进程在等我回话"这种状态，管道不会阻塞任何一方。第二，子进程如果被非正常杀掉（比如 OOM killer），发端随进程消失，父进程的下一次 `poll()` 会先返回真、然后 `recv()` 抛 `EOFError`——而 `_try_get_signal()` 里**没有捕获这个异常**，只有 `if/elif/else` 三个信号分支。这条路径上父进程会以一个未捕获异常的形式暴露出来，而不是被翻译成 `latest_error`。

### 第五步：assemble_all 决定执行顺序

管道建好之后才调 `Assembler.assemble_all`。它做三件事：把每个 `TaskConfig` 包成一个 `CaseRunner`（`status` 一律 `PENDING`）、按用例标签分桶、然后按一个固定的拼接顺序排出最终列表——先所有 `Load` 用例，再 `Streaming`，再 `CloudInsert`，最后是按数据库分组的性能用例与云冷延迟用例、以及 FTS 用例。同一数据库内的性能用例再按数据集规模升序排，规模相同时把字符串等值过滤排在前面。

这个列表顺序**就是执行顺序**，因为子进程是拿 `case_runners` 从头到尾 `for` 一遍。所以"容量用例会先跑完再跑性能用例"不是巧合，是拼接顺序的直接结果。

装配阶段的两类异常在这里被就地翻译成"提交成功但带错误"：

```python
except ModuleNotFoundError as e:
    self.latest_error = f"Please install client for database, error={e}"
    return True
except FilterNotSupportedError as e:
    self.latest_error = e.args[0]
    return True
```

注意 `return True`。装配失败在语义上显然是"这次提交没成功"，但返回值是 `True`——因为调用方真正依赖的信号是 `has_running()` 变 `False` 加上 `latest_error` 非空，而不是 `run()` 的布尔返回。这也解释了为什么 CLI 不看返回值也不觉得有问题。

这两条 `except` 还有一个共同的副作用：`receive_conn` 已经建好了，但没有任何一条路径去关它。装配失败后 `running_task` 仍是 `None`、收端仍是打开的，下一次 `run()` 会用新的管道把 `self.receive_conn` 覆盖掉，旧的那一端由 GC 回收。这不是内存泄漏，但确实是一段"建了就没人管"的窗口。

### 第六步：spawn 一个子进程，父进程只留 future

真正的执行入口是 `_run_async`，它做的事只有三行：

```python
executor = concurrent.futures.ProcessPoolExecutor(
    max_workers=1, mp_context=mp.get_context("spawn"))
global_result_future = executor.submit(self._async_task_v2, self.running_task, conn)
return True
```

三个参数各有理由。`max_workers=1` 意味着一个提交里所有用例是串行跑的——这是基准测试的正确性要求，不是偷懒：同时跑两个用例会让它们互相抢 CPU、抢网络、抢被测数据库的连接数，测出来的 QPS 与 P99 全部失真。`mp_context="spawn"` 意味着新进程重新 import 整个模块树，而不是 `fork` 一份父进程的内存镜像——父进程此时可能已经打开了 HTTP 连接、数据库连接、线程锁，`fork` 会把它们原样带过去，子进程一碰就死锁；`spawn` 从干净状态起步，代价是启动慢一点、所有参数必须可 pickle。

第三个细节是：提交的是**绑定方法** `self._async_task_v2`，不是模块级函数。这意味着 `self` 整个对象被 pickle 了一份送进子进程。于是子进程里的 `self` 是父进程那个 `BenchMarkRunner` 的一个**快照副本**——它带着提交那一刻的 `drop_old`、当时的 `running_task`、当时的 `receive_conn`。所以任务运行过程中在父进程调 `set_drop_old(False)`，对正在跑的这批完全不生效，只影响下一批。

### 第七步：子进程的循环与 finally 里的 WIP

子进程里的主循环很朴素，但有三处值得逐字读：

```python
for idx, runner in enumerate(running_task.case_runners):
    case_res = CaseResult(metrics=Metric(), task_config=runner.config)
    ...
    try:
        case_res.metrics = runner.run(drop_old)
    except (LoadTimeoutError, PerformanceTimeoutError) as e:
        case_res.label = ResultLabel.OUTOFRANGE
        continue
    except Exception as e:
        case_res.label = ResultLabel.FAILED
        continue
    finally:
        c_results.append(case_res)
        send_conn.send((SIGNAL.WIP, idx))
```

第一处是 `drop_old` 的三段式判定：先看 `TaskStage.DROP_OLD` 在不在这一条的 `stages` 里；再看它的 `load_reuse_key()` 是不是等于上一条刚装载过的键（相等就说明数据已经导好了，不必重导）；最后看父进程那个 `drop_old` 总开关。三个条件任意一个说"不用重导"，这条用例就不删旧集合。

第二处是 `continue` 与 `finally` 的配合。异常分支用了 `continue`，看起来会跳过循环体剩下的部分——但 `finally` 依然执行，所以失败与超时的用例**也会**发一条 `WIP`。这就是为什么进度条不会卡在某条坏用例上：坏用例也是"处理过了"。

第三处是 `WIP` 的载荷是 `idx`（刚处理完的那一条的下标），不是"已完成总数"。父进程拿到它就去点亮对应那一格，进度靠 `num_finished()` 现数。如果载荷改成计数器，父进程就得自己维护一个数，一旦中间丢一条 `WIP` 就永久错位；用下标则天然幂等——同一条 `WIP` 收到两次，结果一样。

循环结束后是收尾三连：先造 `TestResult(run_id, task_label, results=c_results)`，再 `display()`（打印表格）与 `flush()`（按库分组各写一份 `result_*.json`），最后 `send_conn.send((SIGNAL.SUCCESS, None))` 并 `close()`。注意 `flush()` 是**按库拆文件**的：它先 `get_db_results()` 把结果按 `DB` 枚举分组，再对每个库调一次 `write_db_file`，所以一批里跑了三个库就会落三份文件。顺序不能换：如果先发 `SUCCESS` 再写盘，父进程会立刻把 `running_task` 清空，界面转去读结果目录，而结果文件可能还没落盘，用户会看到"跑完了但结果列表空着"。

### 第八步：父进程抽管道，has_running 是唯一推进入口

父进程侧只有一个函数读管道：

```python
def _try_get_signal(self):
    while self.receive_conn and self.receive_conn.poll():
        sig, received = self.receive_conn.recv()
        ...
```

`while` + `poll()` 的组合意味着一次调用会把管道里积压的消息全部抽干，所以界面刷新频率低一点也不会丢进度——积压的十条 `WIP` 会在一次 `has_running()` 里被连续消化掉。三个分支的处理已经在信号表里写过，这里只说 `SUCCESS` 分支的一个细节：

```python
elif sig == SIGNAL.SUCCESS:
    global_result_future = None
    self.running_task = None
    self.receive_conn = None
```

三样都清，但**没有** `self.receive_conn.close()`。它直接把引用置空，让连接对象交给 GC。子进程那边已经 `close()` 过了，父进程这一端不显式关掉并不会让描述符泄漏（对象被回收时 `Connection.__del__` 会关），但这也意味着"关闭"这件事在正常路径上是隐式的，只有 `_clear_running_task` 那条路径才显式 `close()`。

`_try_get_signal` 的唯一调用点是 `has_running()`：

```python
def has_running(self) -> bool:
    if self.running_task:
        self._try_get_signal()
    return self.running_task is not None
```

这三行说明了整个生命周期里最反直觉的一点：**状态不自己前进，得有人来问**。没有任何后台线程在盯着管道，没有定时器在轮询。子进程可以早就跑完并 `send` 了 `SUCCESS`，只要父进程没人调 `has_running()`，`running_task` 就一直非 `None`，"在跑"这个答案就一直为真。这也正是 Streamlit 页面为什么要用一个 `run_every` 定时重跑的 fragment、REST 为什么要在 `/get_status` 里同时调三个方法、CLI 为什么要写那个 `while ... sleep(1)`——它们三个都在扮演"抽水机"的角色。

### 第九步：收尾与停止的两条路

正常收尾走 `SUCCESS` 分支，三样清空，`has_running()` 从此返回 `False`，界面转去 `get_results()` 读结果目录。`get_results()` 是个 `@staticmethod`，它不碰任何实例状态，只是把 `ResultCollector.collect` 转调一下——**结果读取与运行状态完全解耦**，这也是"进度易失、结果持久"那条边界的代码体现。

非正常收尾与用户主动停止走同一条路：`_clear_running_task()`。它做四件事，顺序有讲究：

```python
global_result_future = None
if self.running_task:
    for r in self.running_task.case_runners:
        r.stop()
    kill_proc_tree()
    self.running_task = None
if self.receive_conn:
    self.receive_conn.close()
    self.receive_conn = None
```

第一件是丢 future 引用（不是 cancel）。第二件是对每条 `CaseRunner` 调 `stop()`——看实现就知道它只停一件事：`self.search_runner.stop()`，也就是并发搜索那个多进程池；正在插入数据的 `ConcurrentInsertRunner` 不归它管。第三件才是真正的"停"：`kill_proc_tree()` 不传 `pids`，于是它取 `psutil.Process().children(recursive=True)`，也就是**当前进程的全部后代**，逐个发 `SIGTERM`，等两秒，对还活着的发 `SIGKILL`，再等三秒。第四件关掉收端。

顺序的关键在于"先杀进程、再置空 `running_task`"：如果反过来，杀掉之前界面可能已经看到"没在跑了"，而子进程还在往被测库里写。

<figure class="wiki-viz" data-viz="vdb-runner-state-slots" data-kind="collection-state" data-title="running_task、global_result_future 与管道里积压的信号在四个时刻的实况：has_running 读的是管道，不是线程"></figure>

## 一次操作里数据怎么变

拿一次完整的三用例提交走完：前端点了 Run，有三个 `CaseRunner`，其中第二条会在装载阶段超时。

| 步 | 动作 | `running_task` | `global_result_future` | 管道里 | `num_finished()` |
|---|---|---|---|---|---|
| 0 | 起点：只 import 过模块 | `None` | `None` | 无（收端字段都还不存在） | — |
| 1 | `run(tasks, "standard")`：清 `latest_error` | `None` | `None` | 无 | — |
| 2 | `running_task is not None` 为假、`tasks` 非空，两道闸门放行 | `None` | `None` | 无 | — |
| 3 | `uuid4().hex` → 32 位 `run_id`；`task_label` 取传入的 `"standard"` | `None` | `None` | 无 | — |
| 4 | `mp.Pipe()` → 收端进字段，发端留局部变量 | `None` | `None` | 空 | — |
| 5 | `assemble_all` → 一个 `TaskRunner`，三个 `PENDING` 的 `CaseRunner` | 已就绪 | `None` | 空 | 0 |
| 6 | `display()` 打印三行表格 | 已就绪 | `None` | 空 | 0 |
| 7 | `_run_async`：`spawn` 池 + `submit` | 已就绪 | 非空 | 空 | 0 |
| 8 | 子进程启动，case 0 开始装载 | 已就绪 | 非空 | 空 | 0 |
| 9 | case 0 跑完，`finally` 里 `send(WIP, 0)` | 已就绪 | 非空 | **一条 WIP** | 0 |
| 10 | 界面刷新 → `has_running()` → 抽到 `WIP 0` → 点亮第 0 格 | 已就绪 | 非空 | 空 | **1** |
| 11 | case 1 装载超时 → `label=OUTOFRANGE`，`continue`，`finally` 仍 `send(WIP, 1)` | 已就绪 | 非空 | 一条 WIP | 1 |
| 12 | 下一次刷新抽到 `WIP 1` | 已就绪 | 非空 | 空 | **2** |
| 13 | case 2 跑完 → `send(WIP, 2)` → 抽到 | 已就绪 | 非空 | 空 | **3** |
| 14 | 循环结束：`TestResult.display()` 打印表格，`flush()` 按库各写一份 `result_*.json` | 已就绪 | 非空 | 空 | 3 |
| 15 | `send(SUCCESS, None)` + `close()` | 已就绪 | 非空 | **一条 SUCCESS** | 3 |
| 16 | 下一次 `has_running()`：抽到 `SUCCESS` → 三样清空 → 返回 `False` | **`None`** | **`None`** | 无（收端已置空） | — |
| 17 | 界面转去 `get_results()`，从结果目录读回这一批 | `None` | `None` | 无 | — |

四点值得留意。

**第一，第 5 步之后 `num_finished()` 就是 0 而不是 `-1` 了。** 三个用例全是 `PENDING`，数出来是 0，与"没有任务"的 `-1` 靠 `get_current_task_id()` 的返回值区分。界面据此渲染 `Running Task 0 / 3`。

**第二，第 9 步到第 13 步之间，管道里最多只积压一条。** 因为界面是每秒抽一次，而一条用例动辄几分钟。但如果把刷新停掉十分钟，积压就会变多——`while poll()` 保证它们在恢复刷新的那一刻被一次性抽干，进度直接跳到正确值，不会一格一格补动画。

**第三，第 11 步那条 `WIP` 是失败用例发的。** 这就是为什么"进度条走满"不等于"三条都成功了"：`num_finished()` 数的是"处理过"，不是"成功"。要看成功与否，必须等结果落盘后读 `ResultLabel`。

**第四，第 16 步之后 `receive_conn` 是 `None` 而不是一个关闭了的连接。** 再调 `stop_running()` 会走到 `_clear_running_task`，此时 `running_task` 为假、`receive_conn` 为假，两个 `if` 都不进，是一次空操作——不会报错。报错只发生在"一次都没跑过"的那种状态。

### 为什么进度不需要查子进程状态

如果不用管道，父进程要知道进度只剩两条路：读子进程的内存（做不到，进程隔离），或者轮询子进程写的文件/数据库表。后者的问题不在于慢，而在于**它要求子进程维护一份可查询的状态**——那就得决定"写到哪、多久写一次、写坏了怎么办、父进程怎么知道写的是最新的一条"。这套东西的复杂度远高于一条管道。

管道方案的代价是父进程必须"抽"：没人抽就不前进。但这个代价换来的是一个极简的因果链——子进程 `send` 一次，父进程的 `running_task` 就前进一格，中间没有任何第三方存储。整条链上唯一的失败模式是"抽的人不在了"，而那种情况下界面本来也没人在看。

### 三条退出路径的差别

| 路径 | 触发 | 子进程 | 管道 | `latest_error` | 结果文件 |
|---|---|---|---|---|---|
| 正常完成 | 子进程发 `SUCCESS` | 自己退出 | 子进程 `close`，父进程置空 | 保持 `""` | 有，`flush` 过 |
| 子进程内异常 | 兜底 `except` 发 `ERROR` | 自己退出 | 同上 | 写入错误串 | 可能没有 |
| 用户停止 | `stop_running()` | `SIGTERM` → 两秒后 `SIGKILL` | 父进程 `close`，置空 | 不变 | 没有，`c_results` 随进程消失 |

第二行有个容易忽略的细节：`ERROR` 只在 `_async_task_v2` 的**最外层** `except` 里发，而单条用例的异常在循环内部就被 `continue` 吞掉了。所以"某个库连接失败"这种单条错误根本不会变成 `ERROR` 信号，只会变成一条 `label=FAILED` 的结果。`ERROR` 信号留给的是循环本身都跑不下去的情况——比如 `running_task` 是空对象、或者 `TestResult.flush()` 写盘失败。

第三行则是全有全无：被杀的那一刻 `c_results` 只在子进程内存里，`flush` 还没发生，所以一条结果都不会落盘。这也是为什么"停止"按钮的语义是"这一批作废"，而不是"存下已经跑完的部分"。

## 关键取舍

### 取舍一：状态放内存单例，而不是放数据库

代价是进程一重启，"上一批跑到哪"就彻底没了；多副本部署时每个副本各自为政，"已经有一个在跑"这个保护形同虚设。换来的是零基础设施：不需要一个 SQLite 表、不需要一把文件锁、不需要在每次状态变化时做一次 IO。对一个"一个人在本机压一个库"的工具来说，这笔交易明显划算——它省掉的不只是代码，还有"状态存储本身出故障"这一整类问题。

### 取舍二：一批任务串行跑，而不是并行跑

代价是总时长等于各条之和。三个用例每条二十分钟，就是六十分钟，没有优化空间。换来的是测量的干净：基准测试里两个用例同时跑，CPU 频率、页缓存、网络带宽、被测库的连接池全都在互相干扰，测出来的 P99 是两者的混合体，谁都不代表真实性能。**用线性增长的墙钟时间，换每一个数字的可归因性**，这是所有严肃基准工具的共同选择。

### 取舍三：一条单向管道回报，而不是双向 RPC

代价是父进程无法向子进程下发任何指令，连"请优雅退出"都做不到，只能发信号杀进程。也意味着如果父进程想知道"子进程当前具体在跑哪个阶段"（装载到 40%？建索引？），管道里没有这类消息——`WIP` 只在一条用例**结束时**发一次。换来的是子进程完全不需要事件循环，不需要处理"父进程发来一条消息"的分支，它的主循环就是一个纯 `for`；也不会出现双向通信里最常见的死锁（两边都在等对方先读）。

### 取舍四：用 `spawn` 起子进程，而不是 `fork`

代价是所有传给子进程的东西都必须可 pickle：`TaskRunner`、`CaseRunner`、`TaskConfig`、`BenchMarkRunner` 自己、以及 `mp.Connection`。这也意味着子进程会重新 import 一遍整个模块树，启动开销从几十毫秒涨到一两秒。换来的确定性很重要：`fork` 出去的进程会继承父进程的所有文件描述符、锁状态与线程状态，而父进程此刻可能正持有 Streamlit 的渲染锁、某个数据库客户端的连接、或者一个 `ThreadPoolExecutor` 的内部锁——任何一个被继承过去，子进程都可能在一个自己没创建的锁上永久等待。**用启动开销换掉一整类"偶发死锁"**，在需要把代码跑几十次的工具里是明确划算的。

## 边界与常见误解

**误解一：以为 `run()` 会先抽一次管道再判断"是否在跑"。** 它只看 `self.running_task is not None`。上一批的 `SUCCESS` 还躺在管道里没被取走时，`run()` 仍会拒绝新提交。REST 的 `/run` 靠先调一次 `has_running()` 绕过了这个坑，CLI 则连返回值都不看——被拒的提交在命令行里表现为"提交之后卡着等一个旧任务"。

**误解二：以为 `run()` 返回 `True` 就是提交成功。** 装配阶段的 `ModuleNotFoundError` 与 `FilterNotSupportedError` 都 `return True`，只是把原因写进 `latest_error`。判断"这次到底有没有跑起来"要看 `has_running()` 是否变真，或者看 `latest_error` 是否非空，不能看返回值。

**误解三：以为 `stop_running()` 任何时候都能调。** 在第一次 `run()` 之前调它，会在 `_clear_running_task` 里的 `if self.receive_conn:` 抛 `AttributeError`——因为 `receive_conn` 这个属性只在 `run()` 里被创建，`__init__` 里根本没有它。REST 的 `/stop` 正好是一条随时可被 curl 到的路径，所以这条边界是能被真实触发的，不是理论洁癖。

**误解四：以为把 `global_result_future` 置空就等于取消了任务。** 置空只是丢引用，没有调 `future.cancel()`。真正让子进程停下来的是 `kill_proc_tree()` 发出的 `SIGTERM` / `SIGKILL`。如果只清 future 不杀进程（代码里没有这种路径，但读代码时容易以为是这个顺序），任务会继续跑完，只是父进程再也收不到它的进度。

**误解五：以为 `WIP` 载荷是"已完成条数"。** 它是"刚处理完的那条用例的下标"，父进程拿它去 `set_finished(idx)` 点亮一格，进度靠 `num_finished()` 每次现数。用下标的好处是幂等：同一条 `WIP` 收到两次，状态一样；换成计数器则一旦丢一条就永久错位。

**误解六：以为进度条走满就代表全部成功。** `WIP` 是在 `finally` 里发的，所以超时（`OUTOFRANGE`）与异常（`FAILED`）的用例同样会推进度。`num_finished()` 数的是"处理过"，要判断成败必须等结果落盘后读每条的 `ResultLabel`。

**误解七：以为 `_sync_running_task` 是某条正常路径上的一环。** 它是死代码——全仓没有任何调用点。它的写法（`future.result()` 阻塞等待然后清状态）代表的是管道方案之前的旧做法：用阻塞等待代替信号抽取。留着它没有坏处，但读代码时若以为"某处会调它"，就会错误地推断出"任务结束时会被 `result()` 同步一次"。

**误解八：以为 `run_id` 会出现在结果文件名里。** 文件名模板是 `result_{日期}_{task_label}_{db}.json`，`run_id` 根本不在里面。`run_id` 的用途是让 `ResultCollector` 把同一批的多个文件归组；`task_label` 才决定文件叫什么。所以同一天用同一个 label 跑两次同一个库，两次的文件名完全一样，后一次会覆盖前一次。

**误解九：以为停止之后被测数据库会被清理干净。** 停止只杀进程，不回滚任何已经插入的数据。被测库里留着的那些行、那个半建成的索引，都要靠下一次带 `DROP_OLD` 的提交去删。这也是为什么实践里"手动停止"之后最好的动作是重跑一次装载阶段。

**误解十：以为父进程收不到信号时会自己发现子进程死了。** 没有任何心跳机制。子进程被 OOM killer 杀掉之后，父进程的下一次 `poll()` 会返回真，然后 `recv()` 抛 `EOFError`，而 `_try_get_signal()` 只写了三个信号分支、没有捕获这个异常。结果是一次未捕获异常直接冒到调用方，`latest_error` 不会被写，`running_task` 也不会被清。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vectordb_bench/interface.py` | `benchmark_runner` | 模块级单例，import 即构造，三个入口共享 |
| `vectordb_bench/interface.py` | `BenchMarkRunner` | 门面本体：四个实例字段加动态创建的 `receive_conn` |
| `vectordb_bench/interface.py` | `SIGNAL` | `SUCCESS` / `ERROR` / `WIP` 三值，靠载荷类型区分 |
| `vectordb_bench/interface.py` | `global_result_future` | 模块级 future 引用，`submit` 时赋值，两条清理路径置空 |
| `vectordb_bench/backend/task_runner.py` | `TaskRunner` | 一个批次：`run_id`、`task_label`、`case_runners` |
| `vectordb_bench/backend/task_runner.py` | `CaseRunner` | 一批里的一条：`config`、`ca`、`status`、`db` |
| `vectordb_bench/backend/task_runner.py` | `RunningStatus` | `PENDING` / `FINISHED`，进度就是数后者 |
| `vectordb_bench/backend/assembler.py` | `assemble_all` | 把 N 个 `TaskConfig` 排成固定顺序的 `CaseRunner` 列表 |
| `vectordb_bench/backend/utils.py` | `kill_proc_tree` | 无参调用时取当前进程全部后代，`SIGTERM` → 两秒 → `SIGKILL` |
| `vectordb_bench/restful/app.py` | `get_status` | 一次请求调 `has_running` / `get_tasks_count` / `get_current_task_id` |
| `vectordb_bench/restful/app.py` | `run` | 先 `has_running()` 再 `run()`，绕过闸门不抽管道的空窗 |
| `vectordb_bench/restful/app.py` | `stop` | 无条件调 `stop_running()`，第一次运行前调会抛 `AttributeError` |

## 参考

- [VectorDBBench 源码仓库](https://github.com/zilliztech/VectorDBBench)：本页所有符号的出处，`interface.py` 的 `BenchMarkRunner` 与 `backend/task_runner.py` 的 `TaskRunner` 覆盖了整条生命周期。
- [Python 文档：multiprocessing — Pipe 与 Connection](https://docs.python.org/3/library/multiprocessing.html#multiprocessing.Pipe)：`poll()` 与 `recv()` 的语义，以及对端关闭后 `recv()` 抛 `EOFError` 这一行为，是本文"父进程没捕获 EOFError"那条边界的依据。
- [Python 文档：concurrent.futures.ProcessPoolExecutor](https://docs.python.org/3/library/concurrent.futures.html#processpoolexecutor)：`max_workers` 与 `mp_context` 参数的含义，`spawn` 与 `fork` 在继承状态上的差异。
- [psutil 文档：Process.children 与 wait_procs](https://psutil.readthedocs.io/en/latest/#psutil.Process.children)：`kill_proc_tree` 里递归取子进程与两段等待（`grace` 与 `timeout`）的实现依据。

## 与主核 / AI 的关系

主核的存储层有自己的后台任务（刷脏页、合并、重建索引），但没有任何"运行门面"——没有一层代码负责回答"现在有没有任务在跑、跑到第几步、怎么停"。对照这一页，四条可以平移的工程结论：

1. **"有没有在跑"这件事只能有一份权威。** 这里选的是 `running_task is not None` 这一个字段，而不是去问线程池或进程表。凡是"状态"与"实体的存活"分开表达的地方，判断都应该落在状态字段上——线程活着不等于任务在推进，任务在推进也不等于线程活着。
2. **回报走最窄的通道。** 一条单向管道、三个信号、载荷分别是整数、`None`、字符串。通道越窄，"父进程怎么理解子进程"这件事就越不需要协议设计，也就越不容易在版本升级时失配。
3. **进度用下标点亮，不用计数器累加。** 幂等的更新比精确的增量更容易做对：丢一条、重一条都不影响最终结果。所有跨进程上报的进度，都该优先考虑"报告我处理完了哪一个"而不是"我已经处理了几个"。
4. **停止要落到进程树，不能只落到旗子。** `stop_running()` 的最后一步是 `SIGTERM` 加 `SIGKILL`，而不是把某个布尔量置真然后等子进程自己发现。让 agent 生成这类代码时，要明确要求写出"最坏情况下如何强制终止"，否则很容易得到一个"看起来停了、其实还在写"的实现。
