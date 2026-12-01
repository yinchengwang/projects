---
project: llama-factory
feature: tuner
title: 训练编排
page_type: feature
schema_version: 1
refs:
  - path: src/llamafactory/train/tuner.py
    symbols: [run_exp, Worker]
---
## 一句话职责

按配置选择「本地训练还是 Ray 分布式、哪种微调方法、哪个 trainer」，并把它们装配起来。

## 机制是什么

**这是 LlamaFactory 的「总调度」**——**用户只调一次 `run_exp()`**，**内部完成所有选择**。

**第一层选择：本地 vs Ray**：

```python
def run_exp(args=None, callbacks=None) -> None:
    args = read_args(args)
    ...
    ray_args = get_ray_args(args)
    if ray_args.use_ray:
        _ray_training_function(ray_args, config={"args": args, "callbacks": callbacks})
    else:
        _training_function(config={"args": args, "callbacks": callbacks})
```

**「一个布尔（`use_ray`）切换整个执行后端」**——**本地与分布式两套路径，**对用户是同一个入口**。

**第二层选择：训练方法**——**`_training_function` 内部按 `finetuning_args` 选 PT / SFT / RM / DPO / PPO / KTO 的 trainer**。

**第三个要点是「Worker 是 Ray 的远程执行体」**——**`Worker.__init__` 设置可见设备与 `LOCAL_RANK`**。

**`_setup_env_visible_devices` 处理三种加速器**——**CUDA / Ascend / supa**：

```python
RAY_NOSET_VISIBLE_DEVICES_LIST = [
    "RAY_EXPERIMENTAL_NOSET_CUDA_VISIBLE_DEVICES",
    "RAY_EXPERIMENTAL_NOSET_ASCEND_RT_VISIBLE_DEVICES",
    "RAY_EXPERIMENTAL_NOSET_SUPA_VISIBLE_DEVICES",
]
```

**「同一套代码支持多家硬件厂商」——用「环境变量列表 + `get_device_name()` 动态取 accelerator id」**。

**第四个要点是「export_model 的校验链」**——**三个连续的 ValueError**：**没指定 export_dir / 量化前要先 merge adapter / 不能给已量化模型 merge adapter**。**每个错误都是「先决条件」**。

## 怎么实现的

**`run_exp` 极短（十几行）**——**它是「门面（Facade）」**：**把所有复杂度委托给下游**。

**`export_model` 展示了一条完整的「推理就绪模型」装配链**：

```python
tokenizer_module = load_tokenizer(model_args)
tokenizer = tokenizer_module["tokenizer"]
processor = tokenizer_module["processor"]
template = get_template_and_fix_tokenizer(tokenizer, data_args)
model = load_model(tokenizer, model_args, finetuning_args)  # must after fixing tokenizer to resize vocab
```

**注释「must after fixing tokenizer to resize vocab」是一个关键依赖**——**模板会修正 tokenizer（**比如加特殊 token**），**模型必须在那之后加载才能正确 resize 词表**。

**「装配顺序有依赖，注释写明」是极好的实践**——**否则有人会把 `load_model` 提前，得到一个词表大小不对的模型**。

**`export_model` 的 dtype 决策**：

```python
if getattr(model, "quantization_method", None) is not None:
    setattr(model.config, "torch_dtype", torch.float16)
else:
    if model_args.infer_dtype == "auto":
        output_dtype = getattr(model.config, "torch_dtype", torch.float32)
        if output_dtype == torch.float32:  # if infer_dtype is auto, try using half precision first
            output_dtype = infer_optim_dtype(...)
```

**「量化模型用 fp16；未量化且 dtype=auto 时优先试半精度」**——**「自动选择要有一条明确的降级路径」**。

## 关键取舍

**源码事实：** `src/llamafactory/train/tuner.py`（376 行）定义 `def run_exp(args=None, callbacks=None)`（`args = read_args(args)`，`get_ray_args(args)`，`if ray_args.use_ray: _ray_training_function(...) else: _training_function(...)`）、`def export_model(args=None)`（三个 ValueError「Please specify export_dir」「Please merge adapters before quantizing the model」「Cannot merge adapters to a quantized model」，装配链 `load_tokenizer` → `get_template_and_fix_tokenizer` → `load_model` 且注释「must after fixing tokenizer to resize vocab」）、`class Worker`（`_setup_env_visible_devices` 处理三种 `RAY_EXPERIMENTAL_NOSET_*_VISIBLE_DEVICES`）、`_training_function` / `_ray_training_function`。

**架构推论：** 「门面把复杂度委托给下游」是**「一个入口 + 多层选择」**。**这与主核的「SPI 调度器」是同一思想**——**用户只调一个函数，内部按配置分派**。

**架构推论：** 「一个布尔切换整个后端」是**「后端可插拔」的最简形态**。**本地与 Ray 两套路径共享同一个 config**。

**架构推论：** 「装配顺序依赖要写注释」是**「隐式依赖显式化」**。**这与主核的「成对 latch_lock/latch_unlock」是同一纪律**。

**架构推论：** 「多家硬件用环境变量列表」是**「用数据驱动适配差异」**。**加一个新硬件只需加一个环境变量名**，**不改代码**。

**而有一处主核明显更强：「执行路径的选择要能被记录」。** **PG 的 `auto_explain` 会记下「实际用了哪个计划」**；**LlamaFactory 的 `run_exp` 选了本地还是 Ray、选了哪个 trainer，**没有对外记录**。

对 agent 工程最直接的价值有五条。其一，**「门面把复杂度委托给下游」**：agent 只暴露一个入口，内部分层选择。其二，**「一个布尔切换整个后端」**：agent 的执行后端要可插拔。其三，**「装配顺序依赖要写注释」**：agent 的初始化顺序要明确。其四，**「用数据驱动适配差异」**：agent 的多平台适配用配置列表。其五，**「执行路径要能被记录」**：agent 要记录选了哪个后端与策略。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llamafactory/train/tuner.py` | `run_exp` | 总入口（门面）：选本地/Ray |
| `src/llamafactory/train/tuner.py` | `_training_function` / `_ray_training_function` | 本地与 Ray 两条执行路径 |
| `src/llamafactory/train/tuner.py` | `export_model` | 推理就绪模型装配链 |
| `src/llamafactory/train/tuner.py` | `Worker` | Ray 远程执行体 |
| `src/llamafactory/train/tuner.py` | `_setup_env_visible_devices` | 三家硬件的可见设备处理 |

## 参考

- [LlamaFactory 源码仓库](https://github.com/hiyouga/LlamaFactory)
- [LlamaFactory 源码：src/llamafactory/train/tuner.py](https://github.com/hiyouga/LlamaFactory/blob/main/src/llamafactory/train/tuner.py)
- [Ray 分布式训练文档](https://docs.ray.io/en/latest/train/train.html)
- [PostgreSQL `auto_explain` 文档](https://www.postgresql.org/docs/current/auto-explain.html)

## 与主核 / AI 的关系

LlamaFactory 的训练编排与主核（多模态数据库内核）的**调度器**在「**一个入口怎么按配置分派到不同执行路径**」这个问题上同构。

**「门面把复杂度委托给下游」在主核里有极其精确的对应：PostgreSQL 的 `standard_planner` 与 `ExecutorStart`。** **用户只发 SQL，**规划器按统计信息选计划，**执行器按计划节点类型分派算子**——**「一个入口，多层选择」**。

**「一个布尔切换整个后端」在主核里有精确对应：PG 的 `parallel_leader_participation` 与各种 `enable_*` 开关。** **一个 GUC 就能让整个查询走并行或串行路径**——**后端可插拔**。

**「装配顺序依赖要写注释」在主核里有教科书级对应：PG 的启动顺序。** **`InitPostgres` 里的每一步都有严格先后**（**共享内存 → 锁 → buffer pool → WAL → catalog**），**代码用顺序本身表达依赖**——**LlamaFactory 用注释说明，PG 用顺序保证**。

**「多家硬件用环境变量列表」在主核里有精确对应：PG 的 `dynamic_shared_memory_type` 与平台条件编译。** **PG 用 `#ifdef` 与运行时枚举支持 Linux / Windows / macOS**，**用数据（枚举值）而非代码分支适配差异**。

**「执行路径要能被记录」在主核里有精确对应：PG 的 `EXPLAIN` 与 `auto_explain`。** **PG 把「实际用了哪个计划节点、代价多少、耗时多少」完整暴露**；**LlamaFactory 的 `run_exp` 没有对外记录选了哪条路径**。

**对 agent 的启示**：**agent 的执行编排也要记录「这次选了哪个模型、哪个工具、哪条路径」**——**否则「agent 行为不对」无法复盘**。

对 agent 工程最直接的价值有五条。其一，**「门面把复杂度委托给下游」**：agent 只暴露一个入口，内部分层选择。其二，**「一个布尔切换整个后端」**：agent 的执行后端要可插拔。其三，**「装配顺序依赖要写注释」**：agent 的初始化顺序要明确。其四，**「用数据驱动适配差异」**：agent 的多平台适配用配置列表。其五，**「执行路径要能被记录」**：agent 要记录选了哪个后端与策略。**
