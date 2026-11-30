---
project: deepspeed
feature: config
title: 配置体系
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/runtime/config.py
    symbols: [DeepSpeedConfig, DeepSpeedConfigError, DtypeEnum, DeepSpeedConfigWriter, HybridEngineConfig, load_config, write_config, print_user_config]
  - path: deepspeed/runtime/zero/config.py
    symbols: [DeepSpeedZeroConfig, ZeroStageEnum]
---
## 一句话职责

把一份 JSON 配置解析成十几个子系统的配置对象，并且对「已废弃的配置」明确报错而不是静默忽略。

## 机制是什么

**DeepSpeed 的配置是一个 JSON 文件**（`ds_config.json`），**里面按「子系统」分块**：

```json
{
  "train_micro_batch_size_per_gpu": 4,
  "zero_optimization": { "stage": 3, "offload_optimizer": {...} },
  "fp16": { "enabled": true },
  "activation_checkpointing": { "partition_activations": true },
  "pipeline": { "micro_batch": 4 },
  "gradient_clipping": 1.0,
  "optimizer": { "type": "Adam", "params": {...} }
}
```

**每个块对应一个子系统**——**「配置的分块结构 = 系统子系统的结构」**。

**第二个要点是「两层配置」**：

- **顶层**：**训练相关的全局设置**（**batch size、梯度裁剪、优化器、学习率**）；
- **子系统块**：**各子系统自己的设置**（**`zero_optimization` / `fp16` / `pipeline` / `activation_checkpointing` …**）。

**第三个要点，也是本组最值得学的一点：「已移除的特性要明确报错」。**

## 怎么实现的

**`DeepSpeedConfigError` 是「配置错误」**——**一个专门的异常类型**。

**而 `_REMOVED_TOP_LEVEL_CONFIG_KEYS` 这个字典是本组最有价值的一段代码**：

```python
_REMOVED_FEATURES_ISSUE = "https://github.com/deepspeedai/DeepSpeed/issues/8489"
_REMOVED_TOP_LEVEL_CONFIG_KEYS = {
    "nebula":
    "Nebula checkpointing has been removed. A leftover 'nebula' block would be ignored and "
    f"checkpoints would silently fall back to local torch.save. See {_REMOVED_FEATURES_ISSUE}.",
    "compression_training":
    "The DeepSpeed compression library has been removed. A leftover 'compression_training' "
    f"block would be ignored and the model would train unquantized. See {_REMOVED_FEATURES_ISSUE}.",
    "amp":
    "NVIDIA Apex AMP integration has been removed. Use DeepSpeed 'fp16', 'bf16', or 'torch_autocast' "
    f"instead. See {_REMOVED_FEATURES_ISSUE}.",
    ...
}
```

**每一个被移除的特性都配了一段详细的说明，内容包含三要素**：

1. **「这个特性被移除了」**；
2. **「如果你的配置里还留着它，会发生什么」**——**「会被忽略，checkpoint 会静默回退到本地 torch.save」**；
3. **「替代方案是什么」**——**「用 fp16 / bf16 / torch_autocast」**；
4. **「工单号」**——**`issues/8489`，方便追溯**。

**「被移除的特性要明确报错而不是静默忽略」是极高明的设计**。**因为「静默忽略」是配置系统最坏的失败模式**——**用户的配置里有 `amp`，程序不报错，但效果完全不是用户想要的**。

**这条纪律对主核与 agent 都有直接价值**：**主核若废弃某个模态或某个 API，同样要有「明确报错 + 给出替代方案 + 给出工单号」的三要素**。

**`DtypeEnum` 是「精度枚举」**，**它展示了 Python 枚举的一个高级用法**：

```python
class DtypeEnum(Enum):
    # The torch dtype must always be the first value (so we return torch.dtype)
    fp16 = torch.float16, "torch.float16", "fp16", "float16", "half"
    fp32 = torch.float32, "torch.float32", "fp32", "float32", "float"
    int8 = torch.int8, "torch.int8", "int8"
    bf16 = torch.bfloat16, "torch.bfloat16", "bf16", "bfloat16"

    # Copied from https://stackoverflow.com/a/43210118
    # Allows us to use multiple values for each Enum index and returns first
    # listed value when Enum is called
    def __new__(cls, *values):
        obj = object.__new__(cls)
        # first value is canonical value
        obj._value_ = values[0]
        for other_value in values[1:]:
            ...
```

**「一个枚举成员可以有多个别名」**——**`fp16` 接受 `"torch.float16"`、`"fp16"`、`"float16"`、`"half"` 四种写法**。**第一个值是规范值**。

**这个技巧让「用户怎么写都行」成为可能**——**而不用在解析代码里写一堆 if/elif**。

**注释还给出了 StackOverflow 的来源链接**——**「这个技巧不是我发明的，是社区标准做法」**。

**`DeepSpeedZeroConfig` 是「ZeRO 配置」**，**它继承 `DeepSpeedConfigModel`（一个 pydantic 风格的模型）**：

```python
class ZeroStageEnum(int, Enum):
    """ Enum class for possible zero stages """
    disabled = 0
    optimizer_states = 1
    gradients = 2
    weights = 3
    max_stage = 3


class DeepSpeedZeroConfig(DeepSpeedConfigModel):
    stage: ZeroStageEnum = 0
    """
    Chooses different stages of ZeRO Optimizer. Stage 0, 1, 2, and 3 refer
    to disabled, optimizer state partitioning, and optimizer+gradient state
    partitioning, and optimizer+gradient+parameter partitioning, respectively.
    """
```

**`ZeroStageEnum` 的四个成员名极具信息量**：

- **`disabled = 0`**；
- **`optimizer_states = 1`**：**切什么**——**直接写「切哪部分」而不是「第几阶段」**；
- **`gradients = 2`**；
- **`weights = 3`**；
- **`max_stage = 3`**。

**「枚举成员名表达语义而不是序号」**——**这比 `STAGE_1` / `STAGE_2` 好得多**。

**「`stage: ZeroStageEnum = 0` 有类型注解 + 默认值 + docstring」**——**这是 pydantic 模型的写法**：**类型即校验，注解即文档**。

**`DeepSpeedConfig` 是「总配置」**，**`HybridEngineConfig` 是「混合引擎（训练 + 推理）」的配置**。

**`DeepSpeedConfigWriter` 是「配置写出器」**——**配合 `write_config` 与 `load_config`**，**DeepSpeed 能把自己的实际生效配置写回文件**。

**「把实际生效的配置写出来」是一个极有价值的能力**——**用户不需要猜「我配的东西到底生效了吗」**。

**`print_user_config` 是「打印用户配置」**——**启动时把配置打一遍**。

## 关键取舍

**源码事实：** `deepspeed/runtime/config.py`（757 行）定义 `class DeepSpeedConfigError(Exception)`、`_REMOVED_FEATURES_ISSUE = "https://github.com/deepspeedai/DeepSpeed/issues/8489"`、`_REMOVED_TOP_LEVEL_CONFIG_KEYS` 字典（`nebula` / `compression_training` / `amp` / `quantize_training` / `sparse_gradients` / `eigenvalue` / `sparse_attention` / `elasticity`，每条消息写明「特性已移除」「残留配置会被忽略并导致什么后果」「替代方案是什么」「See {_REMOVED_FEATURES_ISSUE}」）、`class DtypeEnum(Enum)`（`fp16` / `fp32` / `int8` / `bf16`，每项含多个别名，`__new__` 取首个为规范值，注释「Copied from https://stackoverflow.com/a/43210118」）、`class HybridEngineConfig`、`class DeepSpeedConfigWriter`、`class DeepSpeedConfig`；函数 `load_config` / `write_config` / `print_user_config`。

**源码事实：** `deepspeed/runtime/zero/config.py` 定义 `class ZeroStageEnum(int, Enum)`（`disabled = 0` / `optimizer_states = 1` / `gradients = 2` / `weights = 3` / `max_stage = 3`）与 `class DeepSpeedZeroConfig(DeepSpeedConfigModel)`（字段 `stage: ZeroStageEnum = 0` 与 `contiguous_gradients: bool = True`，各带 docstring）。

**架构推论：** 「已移除的特性要明确报错并给出替代方案与工单号」是**「配置系统成熟度的最高标准」**。**「静默忽略」是配置系统最坏的失败模式**——**用户以为自己配了 A，系统按 B 跑，且没有任何提示**。

**架构推论：** 「枚举成员名表达语义（`optimizer_states`）而非序号（`STAGE_1`）」是**「自解释的常量」**。**这与 llama.cpp 的 `TENSOR_*` 标志位命名是同一纪律**。

**架构推论：** 「一个枚举成员支持多个别名」是**「把输入的多样性在入口处消化掉」**。**这与 ollama 的 `eos_token_ids` 接受 int/set/None 归一为 set 是同一思路**。

**架构推论：** 「把实际生效的配置写出来」是**「配置系统的闭环」**。**「读配置 → 生效 → 写回」**。**这与 Triton 的 `pg_settings.source`（能问「当前值来自哪一层」）是同一类能力**。

**架构推论：** 「类型注解 + 默认值 + docstring」是**「用类型系统做校验，用 docstring 做文档」**。**主核的多模态内核在 C 语言里做不到这一点**——**「C 里配置校验全靠手写 if」是主核要付的代价**。

**而有一处主核明显更强：「配置错误要能定位到具体字段与取值」。** **DeepSpeed 的 `DeepSpeedConfigError` 消息很详细**，**但 PG 的 pydantic 风格校验能精确指出「`zero_optimization.stage` 应为 0-3，实际是 5」**。**「类型系统做校验」的完整形态在 Python 侧更强**。

对 agent 工程最直接的价值有五条。其一，**「已移除的特性要明确报错 + 给出替代方案」**：agent 的废弃 API 与废弃配置要有这条纪律。其二，**「静默忽略是最坏的失败模式」**：agent 的配置项不能「配了没用也不知道」。其三，**「枚举成员名要表达语义」**：agent 的状态枚举不要用裸序号。其四，**「把实际生效的配置写出来」**：agent 要能回答「我到底在用什么配置」。其五，**「输入的多样性在入口消化」**：agent 的参数解析要把多种写法归一。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/runtime/config.py` | `DeepSpeedConfig` | 总配置对象 |
| `deepspeed/runtime/config.py` | `DeepSpeedConfigError` | 配置错误异常 |
| `deepspeed/runtime/config.py` | `_REMOVED_TOP_LEVEL_CONFIG_KEYS` | 已移除特性清单（带替代方案与工单号） |
| `deepspeed/runtime/config.py` | `DtypeEnum` | 精度枚举（每个成员多别名） |
| `deepspeed/runtime/config.py` | `DeepSpeedConfigWriter` / `write_config` / `load_config` | 实际生效配置的写出与读回 |
| `deepspeed/runtime/config.py` | `print_user_config` | 启动时打印配置 |
| `deepspeed/runtime/config.py` | `HybridEngineConfig` | 混合引擎（训练 + 推理）配置 |
| `deepspeed/runtime/zero/config.py` | `ZeroStageEnum` | ZeRO 阶段枚举（成员名表达切什么） |
| `deepspeed/runtime/zero/config.py` | `DeepSpeedZeroConfig` | ZeRO 子系统配置（pydantic 风格） |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 源码：deepspeed/runtime/config.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/runtime/config.py)
- [DeepSpeed 配置文档](https://www.deepspeed.ai/docs/config-json/)
- [DeepSpeed 特性移除说明（issue 8489）](https://github.com/deepspeedai/DeepSpeed/issues/8489)

## 与主核 / AI 的关系

DeepSpeed 的配置体系与主核（多模态数据库内核）的**配置体系**在「**用户给一份声明，系统要把它变成可执行的配置，并且不能有静默的错配**」这个问题上同构——**而主核在 C 语言里要做到这一点要付出额外代价**。

**「已移除的特性要明确报错并给出替代方案与工单号」在主核里有极其精确的对应：PostgreSQL 的 `postgresql.conf` 里的废弃参数。** **PG 会对已废弃的 GUC 报警告**：

```
WARNING:  parameter "wal_keep_segments" does not exist
```

**但 PG 的做法比 DeepSpeed 弱一档**——**它只说「这个参数不存在」，不说「它被移除了，替代方案是什么」**。**DeepSpeed 的做法更完整**。

**主核（`engine/db/`）在这件事上有自己的做法**——**「公开 API 前缀 `db_<模态>_<动作>`，内部错误码 `E_*`，公开层映射为 `DB_E_*`」**——**「废弃的 API 要被映射成公开错误码而不是直接消失」**。**这与 DeepSpeed 的「残留配置项要报错」是同一纪律的两种表达**。

**「枚举成员名表达语义而非序号」在主核里有精确对应：PostgreSQL 的 `LOCKMODE` 与 `AccessExclusiveLock` 之类的锁模式命名。** **PG 的锁模式枚举每个成员名都说明「排他到什么程度」**，**而不是 `LOCK_0` / `LOCK_1`**。

**「一个枚举成员支持多个别名」在主核里有一个技术上的差别**——**C 的枚举做不到这个**。**主核的 `db_<模态>_<动作>` API 可以接受多种参数形态**（**比如 `db_text_open(path, flags)` 里 flags 可以是几个具名常量的组合**），**但「一个常量有多个拼写」在 C 里只能靠手写 if**。**这是主核用 C 写的一个具体代价**。

**「把实际生效的配置写出来」在主核里有教科书级对应：PostgreSQL 的 `pg_settings` 视图。** **PG 能回答「这个参数当前值是多少、来自哪一层（配置文件 / 命令行 / 环境变量 / 会话）」**——**这是比「写出一份配置文件」更强的能力**。

**DeepSpeed 的 `write_config` 写的是「我实际用的配置」，`pg_settings` 查的是「我当前的值与它的来源」**——**两者解决的问题不同但互补**。

**「类型注解 + 默认值 + docstring」在主核里对应「C 的结构体 + 注释 + 编译期常量」**。**PG 用 `pg_config.h` 的 `#define` + `pg_settings.h` 的枚举 + `postgresql.conf.sample` 的注释文档**——**三者拼起来才达到 Python 一个类的效果**。

**而有一处主核明显更强：「配置错误要能定位到具体字段与取值」。** **PG 的类型系统能精确报错**（**`ERROR:  invalid input syntax for type integer: "abc"`**），**而 DeepSpeed 的 pydantic 风格模型只能做类型级别的校验**（**「stage 应为 0-3，实际是 5」**）。

**「静默忽略是最坏的失败模式」对 agent 系统的启示尤其直接。** **agent 的配置项极多**（模型、温度、上下文长度、工具白名单、重试策略、并发数、显存上限…）——**如果某项配错了但被静默忽略，agent 会表现成「参数不起作用」，而用户完全无从察觉**。

**主核的多模态内核若要提供配置，同样必须守住这条**——**「配了但没生效」比「配错直接报错」糟糕得多**。

对 agent 工程最直接的价值有五条。其一，**「已移除的特性要明确报错 + 给出替代方案」**：agent 的废弃 API 与废弃配置要有这条纪律。其二，**「静默忽略是最坏的失败模式」**：agent 的配置项不能「配了没用也不知道」。其三，**「枚举成员名要表达语义」**：agent 的状态枚举不要用裸序号。其四，**「把实际生效的配置写出来」**：agent 要能回答「我到底在用什么配置」。其五，**「当前值的来源要可查」**：agent 的配置排障需要「这个值来自哪一层」的能力。
