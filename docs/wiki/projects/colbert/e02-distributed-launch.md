---
project: colbert
feature: distributed-launch
title: 分布式索引启动
page_type: feature
schema_version: 1
refs:
  - path: colbert/indexer.py
    symbols: [Indexer, index, erase, get_index, launch_without_fork]
  - path: colbert/infra/launcher.py
    symbols: [Launcher, launch, setup_new_process, run_process_without_mp, set_seed]
  - path: colbert/infra/run.py
    symbols: [Run, context, config, print_main]
  - path: colbert/utils/distributed.py
    symbols: [init, barrier, ALREADY_INITALIZED]
---
## 一句话职责

把索引任务按 rank 分发到多进程/多 GPU，管理共享队列、随机端口、进程组初始化与生命周期，让 `CollectionIndexer.encode` 能在每个 rank 上并行跑。

## 机制是什么

**`Indexer`（`indexer.py`，98 行）是索引任务的用户门面**，但它自己不做编码——`docstring` 明确「Use Run().context() to choose the run's configuration. They are NOT extracted from config」。它的职责是：

- `configure(**kw_args)` 更新配置；`get_index()` 返回索引路径；
- `index(name, collection, overwrite=False)` 做覆盖策略校验、建目录、决定是否启动；
- `erase(force_silent=False)` 只删 `.json`（含 metadata/doclen/plan）与 `.pt` 文件，默认删前 `time.sleep(20)` 给用户反悔窗口；
- `__launch(collection)` 调 `Launcher(encode)` 真正分发任务。

**`overwrite` 的取值集合写在 assert 里**：`[True, False, 'reuse', 'resume', 'force_silent_overwrite']`。`force_silent_overwrite` 静默擦除，`True` 带 20 秒延迟擦除，`'reuse'` 不重跑，`'resume'` 跳过已存在 chunk。

**核心洞见：单 rank 且 `avoid_fork_if_possible` 时走无 fork 路径**，否则用 `mp.Manager()` 建共享 list/queue 走多进程路径。

## 怎么实现的

**`Launcher`（`launcher.py`，166 行）的核心是 `launch(custom_config, *args)`**：

```python
return_value_queue = mp.Queue()
rng = random.Random(time.time())
port = str(12355 + rng.randint(0, 1000))  # randomize the port to avoid collision on launching several jobs.
all_procs = []
for new_rank in range(0, self.nranks):
    new_config = type(custom_config).from_existing(custom_config, self.run_config, RunConfig(rank=new_rank))
    args_ = (self.callee, port, return_value_queue, new_config, *args)
    all_procs.append(mp.Process(target=setup_new_process, args=args_))
```

**随机端口避免多任务端口冲突**；每个 rank 拿一份 `from_existing` 叠加出的配置（只改 `rank`）。启动前 `torch.cuda.empty_cache()`（注释「Clear GPU space (e.g., after a Searcher on GPU-0 is deleted)」），然后 `proc.start()`，用 `return_value_queue.get()` 收集每个进程的返回值并按 `(rank, val)` 排序，`return_all=False` 时只返回第一个，最后 `proc.join()`。

**`launch_without_fork`** 断言 `nranks == 1` 且 `avoid_fork_if_possible`，直接 `run_process_without_mp(self.callee, new_config, *args)`——**避开 spawn 的开销**。

**`setup_new_process` 是每个子进程的入口**：`set_seed(12345)`（固定种子），设置 `MASTER_ADDR=localhost`、`MASTER_PORT=port`、`WORLD_SIZE=nranks`、`RANK=rank`、`CUDA_VISIBLE_DEVICES=gpus_[:nranks]`，再 `nranks_, distributed_ = distributed.init(rank)` 并 `assert nranks_ == nranks`，最后在 `with Run().context(config, inherit_config=False)` 里调 `callee(config, *args)`，把 `(rank, return_val)` 放回队列。

**`distributed.init(rank)`**（`utils/distributed.py`，37 行）用模块级 `ALREADY_INITALIZED` 保证只初始化一次：从 `WORLD_SIZE` 环境变量读 nranks，`if is_distributed and torch.cuda.is_available()` 才 `torch.cuda.set_device(rank % num_gpus)` + `torch.distributed.init_process_group(backend='nccl', init_method='env://')`。`barrier(rank)` 只在 `rank >= 0 and nranks > 1` 时调 `torch.distributed.barrier(device_ids=[...])`。

**`Run`（`infra/run.py`，95 行）是单例 + 上下文栈**：`__new__` 保证唯一实例，`__append`/`__pop` 维护 `stack`，`config` 属性返回 `stack[-1]`。`context(runconfig, inherit_config=True)` 用 `RunConfig.from_existing(self.config, runconfig)` 叠加后入栈，`finally` 里出栈——**配置作用域像 Python context manager 一样可嵌套**，注释里的示例展示了嵌套 `Run().context` 改 experiment。

**`Indexer.__launch` 的两条路**：`nranks == 1 and avoid_fork_if_possible` 时 `launch_without_fork(config, collection, shared_lists=[], shared_queues=[], verbose)`；否则 `mp.Manager()` 建 `nranks` 个 `manager.list()` 与 `manager.Queue(maxsize=1)`，调 `launcher.launch(...)`。这些共享结构传给 `CollectionIndexer.run(shared_lists)`，用于 k-means 训练时跨 rank 传样本（fork 模式）。

## 关键取舍

**源码事实：** `indexer.py`（98 行）的 `overwrite` 断言集合是 `[True, False, 'reuse', 'resume', 'force_silent_overwrite']`，`erase` 默认 `time.sleep(20)`；`launcher.py`（166 行）的随机端口是 `12355 + rng.randint(0, 1000)`，`set_seed(12345)`，`CUDA_VISIBLE_DEVICES = gpus_[:nranks]`；`distributed.py`（37 行）用 `ALREADY_INITALIZED` 防重复初始化，`barrier` 只在 nranks > 1 时生效；`run.py`（95 行）的 `Run` 用单例 + `stack` + `context` 管理嵌套配置。

**架构推论：** 「随机端口」是**多作业隔离的轻量级方案**：不引入服务发现，用随机化降低冲突概率。

**架构推论：** 「固定种子 + 每 rank 独立配置」是**可复现并行**：每个进程用相同种子但不同 rank，采样/训练结果可复现。

**架构推论：** 「单 rank 无 fork 捷径」是**避免 spawn 开销**：确认无需并行时直接跑，省去进程间通信。

**架构推论：** 「Run 用 context stack」是**配置的作用域化**：嵌套上下文自动恢复，避免全局配置污染。

**而有一处主核明显更强：「并行执行的可见性与故障处理」。** 主核有 `pg_locks` 与 `pg_stat_activity.wait_event_type` 能观察并发状态；ColBERT 的 `Launcher.launch` 注释留着 `TODO: If the processes crash upon join, raise an exception and don't block on .get() below!`——**子进程崩溃时主进程可能卡在队列读取上**，故障处理还不完整。

对 agent 工程最直接的价值有五条。其一，**「并行任务用随机端口隔离」**：多作业不冲突。其二，**「可复现并行要固定种子 + 显式 rank」**：结果可重放。其三，**「单进程走捷径」**：无并行需求就别 fork。其四，**「配置作用域用 context manager」**：嵌套自动恢复。其五，**「子进程崩溃要能暴露」**：别卡在等待队列上。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `colbert/indexer.py` | `Indexer` / `index` | 索引门面与覆盖策略（98 行） |
| `colbert/indexer.py` | `erase` / `get_index` / `launch_without_fork` | 擦除、路径与单 rank 捷径 |
| `colbert/infra/launcher.py` | `Launcher` / `launch` | 多进程分发与随机端口（166 行） |
| `colbert/infra/launcher.py` | `setup_new_process` / `run_process_without_mp` / `set_seed` | 子进程入口与可复现种子 |
| `colbert/infra/run.py` | `Run` / `context` / `config` / `print_main` | 单例配置栈（95 行） |
| `colbert/utils/distributed.py` | `init` / `barrier` / `ALREADY_INITALIZED` | NCCL 进程组与同步 |

## 参考

- [ColBERT 源码：colbert/infra/launcher.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/infra/launcher.py)
- [ColBERT 源码：colbert/indexer.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/indexer.py)
- [PyTorch torch.distributed 文档](https://pytorch.org/docs/stable/distributed.html)

## 与主核 / AI 的关系

**ColBERT 的分布式启动与主核（多模态数据库内核 `engine/db/`）在「如何组织并发执行且不破坏可复现性」这个问题上同构**：ColBERT 用 rank + barrier + 固定种子；主核用 latch/lock + MVCC xid。

**其一，rank 分发对应主核的 xid 显式传参。** 每个 rank 拿独立配置（只改 rank），像主核要求 xid 显式传参、不藏进共享对象——**执行身份显式化**。

**其二，barrier 对应主核的 latch_lock/latch_unlock 成对。** `CollectionIndexer.run` 四阶段 barrier 与 `distributed.barrier` 确保阶段一致，像主核每个入口成对 latch——**同步点成对且显式**。

**其三，Run context stack 对应主核的配置来源追踪。** 嵌套 `with Run().context` 自动恢复，像 PG 的 `SET LOCAL` 作用域——**配置变更有作用域**。

**其四，随机端口对应主核的锁命名空间隔离。** 随机化端口避免多作业冲突，像主核按表/行加 `pg_locks` 隔离不同对象——**并发资源要隔离**。

**其五，固定种子对应主核的 WAL 顺序确定性。** `set_seed(12345)` 让并行采样可复现，像主核 WAL 顺序决定重放结果——**确定性是可恢复的前提**。

**但有一处主核明显更强：「并发故障要可观测、可恢复」。** 主核有 `pg_locks` / `pg_stat_activity.wait_event_type` 能诊断死锁与等待；ColBERT 的 `Launcher.launch` 留着 TODO：子进程崩溃时主进程可能卡在 `.get()` 上，**没有超时与故障传播**。

对 agent 工程最直接的价值有五条。其一，**「并行身份显式化」**：rank/xid 不藏进共享对象。其二，**「同步点成对」**：barrier/latch 显式。其三，**「配置作用域化」**：context manager 自动恢复。其四，**「并发资源隔离」**：随机端口/锁命名空间。其五，**「子进程故障要传播」**：别卡在等待队列。
