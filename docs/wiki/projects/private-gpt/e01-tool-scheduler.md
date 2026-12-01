---
project: private-gpt
feature: tool-scheduler
title: 工具处理器管线与双调度器
page_type: feature
schema_version: 1
refs:
  - path: private_gpt/components/tools/tool_pipeline.py
    symbols: [ToolPipeline, contextualize_internal_tools, _processors]
  - path: private_gpt/components/tools/tool_scheduler.py
    symbols: [BaseToolScheduler, LocalToolScheduler, CeleryToolScheduler, register_tool_scheduler, TOOL_TASK_NAME]
---
## 一句话职责

把内置工具处理器按顺序注入到请求中，并把实际工具执行分派到本地进程内或 Celery 任务队列两种调度器。

## 机制是什么

**private-gpt 把「工具有哪些」与「工具在哪执行」分成两层。** 第一层 `ToolPipeline`（tool_pipeline.py，95 行）是 `@singleton`，构造时注入 15 个 processor：`AnthropicToolTranslationProcessor`、`SemanticSearchProcessor`、`TabularDataProcessor`、`DatabaseQueryProcessor`、`WebFetchProcessor`、`WebSearchProcessor`、`SkillManagementProcessor`、`CodeExecutionProcessor`、`BashProcessor`、`TextEditorProcessor`、`PresentFilesProcessor`、`PresentServerProcessor`、`ConvertDocumentsProcessor`、`DescribeImageProcessor`、`TranscribeAudioProcessor`，按这个顺序存进 `self._processors`。**顺序是显式的、写在构造函数里的**——不是靠注册表发现。

**`contextualize_internal_tools(request)` 是唯一的公开方法**：`request_copy = request.model_copy(deep=True)`，然后 `for processor in self._processors: await processor.intercept(request_copy)`，返回副本。**深拷贝 + 逐处理器原地修改**让原请求不被污染，处理器可以顺序叠加修改（如翻译工具描述、注入语义搜索工具）。

**第二层 `BaseToolScheduler` 定义执行契约**：`is_async` property（默认 False）、抽象方法 `execute(request, state_ctx=None, interceptors=None)`、`async_execute(...)`（默认 NotImplementedError）、抽象方法 `cancel(request, task_id=None)`、`cancel_task(task_id)`（默认 False）、`complete(request, response)`（遍历 `request.hooks.tool_result` 调 `invoke_execution_hook`）。**`complete` 把结果钩子作为统一收尾**，本地与远程调度共用。

**两个实现对应两种部署形态。** `LocalToolScheduler`（docstring「Execute tools in-process (no worker dispatch)」）直接 `await execute_tool_request(request, state_ctx=..., interceptors=...)`，异常时 `logger.exception` 并 `build_error_response(request, exc)`；`cancel` / `cancel_task` 都返回 False（**进程内无法取消已开始的执行**）。`CeleryToolScheduler`（docstring「Dispatch tool calls to a dedicated Celery tools worker」）把请求 `model_copy(update={"interceptor_paths": tool_execution_interceptor_paths(interceptors)})` 后 `dispatch_task(task_name=TOOL_TASK_NAME, kwargs={"request_data": request.model_dump(mode="json")}, queue=settings.scheduler.tools.celery_queue, ignore_result=False)`，再用 `await to_thread(wait_for_celery_result, result, callback_timeout_seconds)` 等待。**常量 `TOOL_TASK_NAME = "private_gpt.tools.run"` 是 celery worker 注册的任务名**。

## 怎么实现的

**注册表是可写的**：`_TOOL_SCHEDULERS: dict[str, ToolSchedulerProvider] = {}`，`register_tool_scheduler(mode, provider)` 赋值。模块底部 `register_tool_scheduler("local", LocalToolScheduler)` 注册本地实现；Celery 实现以 `@singleton` 装饰但由配置选择。

**`ToolSchedulerFactory.get()` 是懒加载单例**：`mode = settings.scheduler.tools.mode`，查 `_TOOL_SCHEDULERS`，找不到抛 `ValueError(f"Unknown scheduler.tools.mode: {mode}")`；找到后若 provider 是 `type` 就 `self._injector.get(provider)`（走 DI 拿单例），否则当 callable 调 `provider(self._injector)`。**「类型走 DI、工厂函数直调」让扩展有两种接入方式**。

**Celery 路径的取消更复杂**：`_cancel_task_async` 用 `self._spawn(coro, name=f"cancel_tool_task_{task_id}")` 把取消操作放进 `self._background_tasks` 集合并加 done callback 自动移除；`_cancel_task_sync` 是同步版本；`_async_cancel` 开关决定用哪条路径。**取消本身也可能是耗时操作，因此也被异步化**。

**`execute` 里超时/取消会触发 `await self.cancel_task(str(result.id))` 再 re-raise**——**「等待失败要尝试清理远端任务」**，避免 celery worker 上留下孤儿任务。日志里带 `correlation_id` / `message_id` / `tool_id` / `tool_name` / `queue` 五个字段，**跨服务排障的关联信息齐全**。

**`BaseToolScheduler.complete` 的 hooks 设计**：`for hook in request.hooks.tool_result: await invoke_execution_hook(hook, request, response)`——**结果钩子是统一的后处理扩展点**，与处理器管线形成「请求侧注入 / 结果侧回调」的对称结构。

## 关键取舍

**源码事实：** `private_gpt/components/tools/tool_pipeline.py`（95 行）的构造函数显式注入 15 个 processor，`contextualize_internal_tools` 用 `request.model_copy(deep=True)` 后逐个 `await processor.intercept(request_copy)`。`private_gpt/components/tools/tool_scheduler.py`（302 行）定义 `TOOL_TASK_NAME = "private_gpt.tools.run"`、`_TOOL_SCHEDULERS` 与 `register_tool_scheduler`；`LocalToolScheduler` docstring「Execute tools in-process (no worker dispatch)」且 cancel 恒返回 False；`CeleryToolScheduler.execute` 用 `dispatch_task(... queue=self._settings.scheduler.tools.celery_queue, ignore_result=False)` 并 `await to_thread(wait_for_celery_result, ...)`；`ToolSchedulerFactory.get()` 按 `isinstance(provider, type)` 决定走 `injector.get` 还是直接调用。

**架构推论：** 「处理器顺序硬编码」让行为可预测、易调试，但**新增工具必须改构造函数**，不如注册表式扩展灵活。

**架构推论：** 「深拷贝请求再逐 processor 修改」保证原请求不变，但**15 次深拷贝发生在入口一次、后续是原地修改**，处理器之间的隐式依赖靠顺序保证——**顺序错了没有显式校验**。

**架构推论：** 「本地 cancel 恒 False」是诚实的语义（进程内无法取消），但**调用方必须能容忍取消失败**，不能假设 cancel 一定生效。

**架构推论：** 「类型走 DI、工厂函数直调」提供了两种扩展路径，但**同一注册表里混放两类 provider**，工厂函数需要自己处理 injector 依赖。

**而有一处主核明显更强：「任务取消与状态要可查询且可审计」。** private-gpt 的 `_background_tasks` 是进程内集合，**没有持久化的任务状态视图**；PG 的 `pg_stat_activity` / `pg_locks` 能查询运行中语句与锁等待，`pg_cancel_backend` 的取消结果也可见。

对 agent 工程最直接的价值有五条。其一，**「工具注入与执行要分层」**：管线负责有哪些工具，调度器负责在哪执行。其二，**「处理器顺序要显式且可预测」**：不要靠隐式发现。其三，**「请求副本要深拷贝」**：避免处理器污染原请求。其四，**「远端执行失败要清理」**：超时后 cancel。其五，**「任务状态要可查询可取消」**：agent 长任务要有状态视图。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/components/tools/tool_pipeline.py` | `ToolPipeline` | 15 个处理器的管线 |
| `private_gpt/components/tools/tool_pipeline.py` | `contextualize_internal_tools` | 深拷贝后逐个 intercept |
| `private_gpt/components/tools/tool_scheduler.py` | `BaseToolScheduler` | 调度器抽象契约 |
| `private_gpt/components/tools/tool_scheduler.py` | `LocalToolScheduler` | 进程内执行 |
| `private_gpt/components/tools/tool_scheduler.py` | `CeleryToolScheduler` | 任务队列执行 |
| `private_gpt/components/tools/tool_scheduler.py` | `register_tool_scheduler` | 注册扩展调度器 |
| `private_gpt/components/tools/tool_scheduler.py` | `TOOL_TASK_NAME` | celery 任务名 |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [private-gpt 工具调度源码](https://github.com/zylon-ai/private-gpt/blob/main/private_gpt/components/tools/tool_scheduler.py)
- [Celery 官方文档](https://docs.celeryq.dev/en/stable/)

## 与主核 / AI 的关系

private-gpt 的双调度器与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**同一操作可以在本地或远程执行，且状态可管理**」这个问题上同构。

**「Local / Celery 双调度器」在主核里有对应：PG 的并行查询与远程 FDW。** `enable_parallel_query` 决定是否在本地 worker 并行，`postgres_fdw` 把执行下推到远端；private-gpt 用 `scheduler.tools.mode` 选择本地/Celery——**「执行位置是可配置的策略」**是共同点。

**「工具注入管线」在主核里有对应：` planner` 的钩子与 `ExecutorStart` / `ExecutorRun` 钩子。** **「在请求进入执行前按顺序注入能力」**是相同架构。

**「深拷贝请求再修改」在主核里有对应：`planned statement` 与 `portal` 的分离。** 计划是共享的不可变对象，portal 是每次执行的可变状态——**「不污染原请求」**。

**「cancel 恒 False」在主核里有对应：`pg_cancel_backend` 只能在语句执行中生效，某些等待状态不可取消。** **「取消能力要诚实表达」**是共同纪律。

**而有一处主核明显更强：「任务取消与状态要可查询且可审计」。** private-gpt 的 `_background_tasks` 是进程内集合，**没有持久化任务视图**；PG 的 `pg_stat_activity` / `pg_locks` 可查询运行语句与锁等待，取消结果可见。

对 agent 工程最直接的价值有五条。其一，**「工具注入与执行要分层」**。其二，**「处理器顺序要显式可预测」**。其三，**「请求副本要深拷贝」**。其四，**「远端执行失败要清理」**。其五，**「任务状态要可查询可取消」**：长任务要有状态视图。**
