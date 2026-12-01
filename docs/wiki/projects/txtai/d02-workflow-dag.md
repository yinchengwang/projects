---
project: txtai
feature: workflow-dag
title: 批处理工作流与并发执行
page_type: feature
schema_version: 1
refs:
  - path: src/python/txtai/workflow/base.py
    symbols: [Workflow, process, chunk, schedule]
  - path: src/python/txtai/workflow/task/base.py
    symbols: [Task, OneToMany, filteredrun, postprocess]
  - path: src/python/txtai/workflow/execute.py
    symbols: [Execute, run, pool]
---
## 一句话职责

`Workflow` 把一串 `Task` 串成可批处理的流水线，用 `chunk()` 兼容定长输入与生成器、用 `Task` 的筛选/解包/打包/多动作合并语义变换元素，并通过 `Execute` 在线程池或进程池里并发执行动作，附带 cron 调度能力。

## 机制是什么

**`Workflow` 本身就是「任务列表 + 执行策略」**：`self.tasks = tasks`、`self.batch = batch`（默认 100）、`self.workers = workers`、`self.name`、`self.stream`。构造末尾有一行自适应默认值：`self.workers = max(len(task.action) for task in self.tasks) if not self.workers else self.workers`——**未指定 worker 数时取单个任务的最大动作数**，让每个 action 都能并行。

**`__call__(elements)` 是一个生成器**，docstring 原文 `Executes a workflow for input elements. This method returns a generator that yields transformed data elements.`。流程是 `with Execute(self.workers) as executor:` 创建本次运行的执行器，`self.initialize()` 跑所有任务的初始化钩子，`elements = self.stream(elements) if self.stream else elements` 可选流预处理，然后 `for batch in self.chunk(elements): yield from self.process(batch, executor)`，最后 `self.finalize()`。注意 `finalize()` 在生成器耗尽时才执行——这是惰性求值的隐含语义，调用方若不消费生成器就不会跑 finalize。

**`chunk(elements)` 双路径是刻意设计的**：`if hasattr(elements, "__len__") and hasattr(elements, "__getitem__")` 时对定长输入 `for x in range(0, len(elements), self.batch): yield elements[x:x+self.batch]`（更高效）；否则对生成器逐元素累积，`if len(batch) == self.batch: yield batch; batch = []`，末尾 `if batch: yield batch`。docstring 写明 `# Build batches by slicing elements, more efficient for fixed sized inputs` 与 `# Build batches by iterating over elements when inputs are dynamically generated (i.e. generators)`。

**`schedule(cron, elements, iterations=None)` 把工作流变成定时任务**：先检查 `CRONITER`（顶部条件导入 `from croniter import croniter`，失败置 False），缺失时 `raise ImportError('Workflow scheduling is not available - install "workflow" extra to enable')`。循环 `while iterations is None or iterations > 0`，每次 `schedule = croniter(cron, datetime.now().astimezone()).get_next(datetime)`、`time.sleep(max(schedule.timestamp() - time.time(), 0))`，然后 `for _ in self(elements): pass` 消费整个工作流；异常被 `except Exception: logger.error(traceback.format_exc())` 吞掉并记录，保证调度器不会因单次失败退出。日志会打印 `'%s' scheduler started with schedule %s` 与下一次运行时间。

**`Task` 是真正的数据变换单元**，构造参数有十个：`action`、`select`、`unpack=True`、`column=None`、`merge="hstack"`、`initialize`、`finalize`、`concurrency`、`onetomany=True`、`**kwargs`。docstring 说明 `A task defines two methods, type of data it accepts and the action to execute for each data element.`。`action` 会被标准化成列表：`if not action: action = []`，`elif not isinstance(action, list): action = [action]`。若有 `register` 方法则 `self.register(**kwargs)` 让子类扩展实例成员并校验依赖；若没有 `register` 却传了 kwargs 则 `raise TypeError(f"__init__() got unexpected keyword arguments: {kwargs}")`。

**`Task` 的核心语义是「筛选后处理，未选中者原样通过」**。`__call__` 里若是 list 走 `filteredrun(elements, executor)`，否则走 `run(elements, executor)`。`filteredrun()` 先 `indexed = list(enumerate(elements))` 给每个元素打上位置 id（注释明确 `# These are enumerate-generated process positions, not application ids.`），再 `data = [(x, self.upack(element)) for x, element in indexed if self.accept(self.upack(element, True))]`——`accept()` 的判定是 `(isinstance(element, str) and re.search(self.select, element, re.IGNORECASE)) if element is not None and self.select else True`，即只有字符串元素配 `select` 正则才过滤。之后 `results = self.execute([self.prepare(element) for _, element in data], executor)`，最后 `filteredpack()` 把结果按位置填回，未命中的元素 `elements.append(element)` 原样通过。

## 怎么实现的

**`Execute.run(method, function, args)` 是并发总入口**：`if method and len(args) > 1: pool = self.pool(method); if pool: return pool.starmap(function, args, 1)`；否则 `return [function(*arg) for arg in args]`。注意 `len(args) > 1` 的门槛——单元素不值得开池。`pool(method)` 惰性创建：`"thread"` → `ThreadPool(self.workers)`；`"process"` → `Pool(self.workers, context=torch.multiprocessing.get_context("spawn"))`，注释解释 `# Importing torch.multiprocessing will register torch shared memory serialization for cuda`。`__del__`、`__enter__`/`__exit__` 与 `close()` 保证池被关闭并 join。

**`Task.execute()` 把动作排队或立即执行**：对每个 action，`index = self.column[x] if isinstance(self.column, dict) else self.column`，`inputs = [self.extract(e, index) for e in elements] if index is not None else elements`，然后 `outputs.append((action, inputs) if executor else self.process(action, inputs))`。若有 executor 则 `outputs = executor.run(self.concurrency, self.process, outputs)`。多 action 且输入是 `Iterator` 时直接 `raise ValueError("Iterator inputs are not supported for multi-action tasks")`，注释 `# Reject single-pass inputs without consuming or buffering them.`——避免静默消费一次性生成器。

**`postprocess(outputs)` 四种合并模式**：单 action 时 `return self.single(outputs[0])`，其中 `if self.onetomany and isinstance(outputs, list): outputs = [OneToMany(output) if isinstance(output, list) else output for output in outputs]`；`merge` 为假时原样返回；`"vstack"` 走 `self.vstack(outputs)`，若结果是 numpy/torch 张量则切成 `OneToMany(list(results[x:x+size]))`，注释的行式合并示例是 `[[a1, a2], [b1, b2], [c1, c2]] = [a1, a2, b1, b2, c1, c2]`；`"concat"` 走 `self.concat(outputs)`；默认 `"hstack"` 走 `self.hstack(outputs)`，列式合并示例是 `[(a1, a2), (b1, b2), (c1, c2)]`。

**`OneToMany` 是一个只实现 `__iter__` 的标记类**（518 行文件的最后 17 行），docstring `Encapsulates list output for a one to many transformation.`。`filteredpack()` 与 `run()` 都用它区分「一个输入产生多个输出」：`if isinstance(result, OneToMany): elements.extend([self.pack(element, r) for r in result])`，否则 `elements.append(self.pack(element, result))`。`concat()` 的注释强调 `# Only skip empty values: 0 and False are data, as the tabular pipeline's concat already treats them`，实现是 `return [". ".join([str(y) for y in x if y is not None and y != ""]) for x in self.hstack(outputs)]`。

## 关键取舍

**源码事实：** `src/python/txtai/workflow/base.py`（184 行）中 `Workflow.__init__` 的默认 worker 数为 `max(len(task.action) for task in self.tasks) if not self.workers else self.workers`；`chunk()` 的定长分支注释为 `# Build batches by slicing elements, more efficient for fixed sized inputs`；`schedule()` 缺失依赖时抛 `ImportError('Workflow scheduling is not available - install "workflow" extra to enable')` 且异常只记日志 `logger.error(traceback.format_exc())`。`src/python/txtai/workflow/execute.py`（102 行）的 `run()` 门槛是 `if method and len(args) > 1`，进程池用 `Pool(self.workers, context=torch.multiprocessing.get_context("spawn"))`。`src/python/txtai/workflow/task/base.py`（518 行）中 `accept()` 的判定为 `isinstance(element, str) and re.search(self.select, element, re.IGNORECASE)`，`execute()` 对多动作迭代器抛 `ValueError("Iterator inputs are not supported for multi-action tasks")`，`concat()` 的注释为 `# Only skip empty values: 0 and False are data`。

**架构推论：** 「worker 数默认取最大动作数」让并行度与任务结构自动对齐，无需手工调参；但如果某个任务有 100 个 action，会瞬间拉起 100 个 worker，缺少上限保护。

**架构推论：** 「定长切片 / 生成器累积」两条 chunk 路径说明批处理不是抽象问题而是数据形态问题；强行统一会要么牺牲性能要么破坏惰性。

**架构推论：** `OneToMany` 用「标记类」而非返回值形状来区分一对多，使 `hstack` 合并产生的 tuple 不会被误判为一对多；这是用类型标签解决歧义的轻量手法。

**架构推论：** 「未选中元素原样通过 + 位置 id 回填」让筛选型任务天然可组合（前一个任务不处理的元素继续流下去），但 `filteredpack()` 里的 `positions.setdefault(pid, index)` 意味着同一元素若被多个 action 命中，只取第一个结果。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `engine/db/src/batch.c` 与 `exec_batch.c` 提供批量执行，但更重要的是它有 WAL、MVCC 与 `latch_lock()`/`latch_unlock()` 配对纪律——批处理中断后可从日志恢复，可见性由快照决定。txtai 的 `schedule()` 用 `try/except` 吞掉所有异常并继续下一轮，工作流中途失败时已处理的元素与未处理元素没有事务边界；`Execute.close()` 也只是关闭线程池，没有未完成工作的补偿逻辑。agent 长任务需要「失败可重放」时，主核的 WAL 语义明显更可靠。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/python/txtai/workflow/base.py` | `Workflow` | 任务串接与生命周期（184 行） |
| `src/python/txtai/workflow/base.py` | `process` / `chunk` / `schedule` | 批执行、双模式切批、cron 调度 |
| `src/python/txtai/workflow/task/base.py` | `Task` / `filteredrun` / `postprocess` | 筛选、打包、四种合并（518 行） |
| `src/python/txtai/workflow/task/base.py` | `OneToMany` | 一对多标记类 |
| `src/python/txtai/workflow/execute.py` | `Execute` / `run` / `pool` | 串行/线程/进程执行（102 行） |

## 参考

- [txtai 源码仓库](https://github.com/neuml/txtai)
- [txtai Workflow 文档](https://docs.txtai.io/latest/workflows)
- [Python multiprocessing 官方文档](https://docs.python.org/3/library/multiprocessing.html)

## 与主核 / AI 的关系

txtai 的 Workflow 与主核的批量执行/调度层都在处理「把大量元素按批变换」，但可靠性模型差距明显。主核 `engine/db/src/batch.c`、`exec_batch.c`、`exec.c` 把批处理纳入 SQL 执行器，`engine/db/src/wal/` 记录变更，`engine/db/src/txn/mvcc.c` 用 `mvcc_snapshot` 固定可见性，`engine/db/src/common/latch.c` 提供成对锁；`tools/check_deps.sh` 强制分层门禁。txtai 用 `Execute` 包装 `ThreadPool`/`Pool`，并发模型清晰但没有持久化与恢复。

**逐项对照：** `Workflow.chunk()` 对应主核 `batch` 模块的批切分；`Task.select` 正则过滤对应主核 `WHERE` 谓词下推；`filteredrun()` 的位置 id 回填对应主核按 row_id 定位记录；`Execute.pool("process")` 的 spawn 上下文对应主核的并行 Hash Join 思路（都是用多进程换吞吐）；`postprocess` 的 hstack/vstack 对应主核执行器的投影与聚合。主核 `EXPLAIN` 能展示批处理的代价与路径，Workflow 没有。

对 agent 工程最直接的五条启示。其一，**批处理要按数据形态分两条路**（可切片 vs 生成器），别强行抽象；其二，**并行度可默认对齐任务结构**，但要加上限防止资源爆炸；其三，**一对多用显式标记类**，避免与合并产生的 tuple 混淆；其四，**筛选型任务要让未命中元素原样通过**，组合性远好于「过滤即丢弃」；其五，**长任务必须有可恢复性**——agent 工作流应借鉴主核 WAL 的思路记录进度，而不是像 `schedule()` 那样用 try/except 吞异常后继续，否则失败批次的数据一致性无从保证。
