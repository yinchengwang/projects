---
project: swe-agent
feature: batch-trajectory
title: 批量实例与轨迹落盘
page_type: feature
schema_version: 1
refs:
  - path: sweagent/run/run_batch.py
    symbols: [RunBatch, main_multi_worker, run_instance, should_skip, num_workers]
  - path: sweagent/run/batch_instances.py
    symbols: [BatchInstance, SimpleBatchInstance, SWEBenchInstances, _filter_batch_items]
  - path: sweagent/types.py
    symbols: [StepOutput, TrajectoryStep, AgentRunResult]
---
## 一句话职责

把一批 issue 分发到多个 worker 并行求解，断点续跑，并把每一步与最终结果落成 trajectory。

## 机制是什么

**`RunBatch` 是单实例的 `RunSingle` 的批量版本**：`from_config()` 调 `config.instances.get_instance_configs()` 得到 `list[BatchInstance]`，每个实例自带 `env: EnvironmentConfig` 与 `problem_statement: ProblemStatementConfig`。

**`BatchInstance` 是「环境 + 问题」的配对**；`SimpleBatchInstance` 是轻量配置（image_name / problem_statement / instance_id / repo_name / base_commit / extra_fields），`to_full_batch_instance(deployment)` 把它展开成完整实例。**`from_swe_bench()`** 把经典 SWE-bench dict 转成 `SimpleBatchInstance`，其中 `id_docker_compatible = iid.replace("__", "_1776_")` 绕过 Docker 的双下划线限制。

**实例来源是可插拔的 `AbstractInstanceSource`**：`InstancesFromFile` / `InstancesFromHuggingFace` / `SWEBenchInstances`，均支持 `filter` / `slice` / `shuffle`。`_filter_batch_items()` 先按 id 排序 + `random.seed(42)` 固定 shuffle，再 `re.match(filter_, id)`，再 `instances[_slice_spec_to_slice(slice_)]`。

**`main()` 三件事**：按 `num_workers` 分派 → 收集每个实例的 output_dir → `merge_predictions(output_dirs, output_dir / "preds.json")`。**批量运行的最终产物是单个 preds.json**，直接喂给 SWE-bench 评测。

## 怎么实现的

**`main_multi_worker()`（268–289 行）**：
```python
with Live(self._progress_manager.render_group):
    with ThreadPoolExecutor(max_workers=self._num_workers) as executor:
        futures = [executor.submit(self.run_instance, instance) for instance in self.instances]
        try:
            for future in as_completed(futures): future.result()
        except (KeyboardInterrupt, _BreakLoop):
            executor.shutdown(wait=False, cancel_futures=True)
        finally:
            self._progress_manager.print_report()
```
**Ctrl-C 会等正在跑的实例完成，但取消尚未开始的**。日志级别被调成 WARNING，避免多 worker 输出交错。

**`run_instance()`（291–331 行）**的顺序：`register_thread_name(instance_id)` → 加按实例的日志文件 handler → 随机延迟（避免 thundering herd）→ `on_instance_start` → `should_skip()` → `_run_instance()` → `on_instance_end(exit_status=...)` → finally 更新状态表 + 移除 handler。

**`should_skip()`（376–409 行）是断点续跑的核心**：
```python
log_path = self.output_dir / iid / (iid + ".traj")
if not log_path.exists(): return False
content = log_path.read_text()
if not content.strip(): log_path.unlink(); return False
data = json.loads(content)
exit_status = data["info"].get("exit_status", None)
if exit_status == "early_exit" or exit_status is None: log_path.unlink(); return False
return exit_status  # 非 False 表示跳过
```
**空文件 / 无 exit_status / `early_exit` 都删掉重跑；有终态就跳过**。

**`_run_instance()`（333–374 行）**为每个实例新建 agent（`get_agent_from_config(self.agent_config)`）、写 replay config、挂 `SetStatusAgentHook` / `SetStatusEnvironmentHook` / `SetStatusDeploymentHook` 三个状态钩子，`env.start()` → `agent.run(...)` → `env.close()` → `save_predictions()`。**每个实例独占一个 agent 与环境**。

**`_slice_spec_to_slice()`（48–64 行）**支持 `stop` / `start:stop` / `start:stop:step` 三种形式，格式错误给出「behaves exactly like python's list slicing」的提示。

**trajectory 数据结构（`types.py`）**：`StepOutput` 是单步可变状态（query / thought / action / output / observation / execution_time / done / exit_status / submission / state / tool_calls / thinking_blocks / extra_info），`to_template_format_dict()` 排除 `tool_calls`/`tool_call_ids`/`state` 再并入 `state`；`TrajectoryStep` 是落盘的 TypedDict（action / observation / response / state / thought / execution_time / query / extra_info）；`AgentRunResult` 只有 `info` 与 `trajectory` 两个字段。**`StepOutput` 是运行时对象，`TrajectoryStep` 是持久记录，两者刻意分开**。

**`DefaultAgent.save_trajectory()`** 把 `get_trajectory_data()` 的 `{"trajectory", "history", "info", "replay_config", "environment"}` 写进 `<output_dir>/<id>.traj`。**`replay_config` 让每一条轨迹都能在环境里重放**。

## 关键取舍

**源码事实：** `sweagent/run/run_batch.py`（442 行）`main_multi_worker()`（268–289 行）用 `ThreadPoolExecutor` + `as_completed`，Ctrl-C 时 `shutdown(wait=False, cancel_futures=True)`；`should_skip()`（376–409 行）删空/无 exit_status/early_exit 的 `.traj`；`_run_instance()`（333–374 行）每实例新 agent + 三状态钩子；`RunBatchConfig.raise_exceptions`/`redo_existing`/`num_workers`/`random_delay_multiplier` 在 81–94 行。`sweagent/run/batch_instances.py`（449 行）`_filter_batch_items()`（67–84 行）先排序再 `random.seed(42)` shuffle；`from_swe_bench()`（173–192 行）用 `_1776_` 替换双下划线。`sweagent/types.py`（102 行）`StepOutput`（15–41 行）与 `TrajectoryStep`（44–52 行）分离。

**架构推论：** 「断点靠终态标签」让重跑只依赖 `.traj` 文件，不需要额外状态数据库。

**架构推论：** 「随机延迟」用少量等待换容器启动的稳定性，是并发与资源的折中。

**架构推论：** 「每实例新 agent/env」保证隔离，代价是启动开销。

**架构推论：** 「运行时 StepOutput vs 持久 TrajectoryStep」让异常中途也保留部分状态，同时持久化格式稳定。

**而有一处主核明显更强：「持久化记录的完整性与可查询性」。** 主核 `engine/db/src/wal/wal.c/h` 的日志有 append/截断/扫描，`engine/db/src/common/crc.c/h` 提供 crc 校验，`engine/db/include/db.h` 的 `db_exec()` 提供 SQL 查询接口；swe-agent 的 `.traj` 是整文件 `write_text(json.dumps(...))`，**没有原子写、没有校验、没有查询语言，断点判断只能 `json.loads` 后读单个字段**。

对 agent 工程的五条启示：其一，**断点续跑靠终态标签**，简单可靠。其二，**并发实例要加随机启动延迟**，避免容器启动惊群。其三，**每实例独占 agent/env**，隔离优先于资源复用。其四，**运行时状态与持久化记录分开建模**。其五，**轨迹写入要原子化并可校验**——参照 WAL 的 append + crc，避免半截 JSON 让续跑误判。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/run/run_batch.py` | `RunBatch` | 批量运行编排器 |
| `sweagent/run/run_batch.py` | `main_multi_worker` | ThreadPoolExecutor 并行调度 |
| `sweagent/run/run_batch.py` | `should_skip` | 读 .traj 终态决定跳过/重跑 |
| `sweagent/run/run_batch.py` | `num_workers` | 并发 worker 数 |
| `sweagent/run/batch_instances.py` | `BatchInstance` | 环境 + 问题陈述配对 |
| `sweagent/run/batch_instances.py` | `SimpleBatchInstance` | 轻量实例配置 |
| `sweagent/run/batch_instances.py` | `SWEBenchInstances` | SWE-bench 数据集来源 |
| `sweagent/types.py` | `StepOutput` / `TrajectoryStep` / `AgentRunResult` | 运行时与持久化数据模型 |

## 参考

- [SWE-agent 源码：run_batch.py](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/run/run_batch.py)
- [SWE-bench 官方仓库](https://github.com/SWE-bench/SWE-bench)
- [Python ThreadPoolExecutor 文档](https://docs.python.org/3/library/concurrent.futures.html)

## 与主核 / AI 的关系

批量调度与轨迹落盘层和主核（多模态数据库内核 `engine/db/`）在「**大量有状态任务如何持久化并可靠恢复**」这个问题上同构。

**`should_skip()` 读 `.traj` 的 exit_status 对应主核 `engine/db/src/wal/recovery.c/h`**：恢复时扫描日志记录，已提交的事务不重放、未完成的回滚；批量续跑时已终态的实例跳过、无终态的删掉重跑——**两者都用持久化记录中的「完成标记」决定恢复动作**。

**`save_trajectory()` 的整文件写对应主核 `engine/db/src/wal/wal.c/h` 的 append 日志**：主核是追加式、带 crc；swe-agent 是覆盖式、无校验。

**`ThreadPoolExecutor` + `register_thread_name()` 对应主核 `engine/db/src/common/latch.h` 的并发设施**：`GLOBAL_STATS_LOCK` 保护总成本，`latch_lock()` 保护共享结构——**并发必须有共享状态的同步点**。

**`_filter_batch_items()` 的 `random.seed(42)` 对应主核 `engine/db` 的可复现性纪律**：固定种子让 shuffle 可复现，等价于测试协议里的固定配置。

**`StepOutput` vs `TrajectoryStep` 的分离对应主核 `engine/db/src/txn/` 的事务状态机 vs WAL 记录**：运行时状态可变、持久记录稳定。

**但有一处主核明显更强：「持久记录的原子性与查询能力」。** 主核 `engine/db/src/wal/` + `engine/db/include/db.h` 提供 append/截断/扫描与 SQL 查询，`engine/db/src/common/crc.c/h` 提供校验；swe-agent 的 `.traj` 是整文件覆盖写，**多线程下若两个进程同时写同一路径会互相覆盖，且没有 crc 校验**，`should_skip()` 只能靠 `json.loads` 是否成功来猜测完整性。

**对 AI 工程，本页五条启示。** 其一，**续跑状态存在结果文件里**，不引入额外状态库。其二，**并发启动加抖动**，避免惊群。其三，**实例间完全隔离**，代价是启动开销但换来可复现。其四，**运行时与持久化模型分离**。其五，**轨迹写入原子化**（临时文件 + rename）并加校验，保证 `should_skip()` 读到的永远是完整记录。
