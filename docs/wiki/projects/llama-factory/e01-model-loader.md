---
project: llama-factory
feature: model-loader
title: 模型加载与补丁
page_type: feature
schema_version: 1
refs:
  - path: src/llamafactory/model/loader.py
    symbols: [load_model, load_tokenizer, load_config, TokenizerModule]
  - path: src/llamafactory/model/patcher.py
    symbols: [patch_model, patch_config, patch_tokenizer, patch_valuehead_model]
---
## 一句话职责

按精度/量化/模型类型选对加载器，加载后再打一组补丁修正配置、生成参数与词表大小。

## 机制是什么

**「加载模型」不是一句 `from_pretrained` 就完了**——**要回答四个问题**：

1. **用什么类加载**（**CausalLM / Seq2SeqLM / ImageTextToText / TextToWaveform**）；
2. **是否用加速加载**（**unsloth / liger kernel**）；
3. **配置要改什么**（**量化配置、rope scaling、注意力实现**）；
4. **加载后要补什么**（**generation config、词表 resize、value head**）。

**LlamaFactory 把这三件事拆成「加载前改配置（`patch_config`）→ 选类加载（`load_model`）→ 加载后打补丁（`patch_model`）」**。

**第二个要点是「按 config 类型动态选加载类」**——**用 `type(config) in AutoModelForX._model_mapping.keys()` 判断**。**这是「用类型映射而非模型名字符串」的更稳健做法**。

**第三个要点是「generation config 的自动修正」**——**如果 `do_sample=False` 但设了 temperature/top_p，`patch_model` 会把 `do_sample` 改成 True**。**「配置不自洽就修正」是一个主动的容错**。

## 怎么实现的

**`load_model` 的加载类选择**：

```python
if type(config) in AutoModelForImageTextToText._model_mapping.keys():  # image-text
    load_class = AutoModelForImageTextToText
elif type(config) in AutoModelForSeq2SeqLM._model_mapping.keys():     # audio-text
    load_class = AutoModelForSeq2SeqLM
elif type(config) in AutoModelForTextToWaveform._model_mapping.keys(): # qwen omni
    load_class = AutoModelForTextToWaveform
else:
    load_class = AutoModelForCausalLM
```

**四种加载类按 config 类型选择**——**「配置对象的类型」是「模型能力」的可靠信号**。

**「`model_args.train_from_scratch`」分支**——**`from_config(...)` 而非 `from_pretrained(...)`**。**「从头训练」与「续训」是两条路径**。

**`patch_model` 的 generation config 修正**：

```python
gen_config = model.generation_config
if not gen_config.do_sample and (
    (gen_config.temperature is not None and gen_config.temperature != 1.0)
    or (gen_config.top_p is not None and gen_config.top_p != 1.0)
    or (gen_config.typical_p is not None and gen_config.typical_p != 1.0)
):
    gen_config.do_sample = True
```

**「设了采样参数却没开采样 → 自动开采样」**——**因为「设了 temperature=0.7 却 do_sample=False」几乎肯定是用户搞错了**。**这与主核的「配置自洽性检查」一致**，**但这里是「自动修正」而非「报错」**。

**`patch_model` 的 generate 方法替换**：

```python
if getattr(model.config, "model_type", None) not in ["minicpmv", "minicpmo"] and "GenerationMixin" not in str(model.generate.__func__):
    model.generate = MethodType(GenerationMixin.generate, model)
```

**「某些模型没有正确的 generate 实现，就注入标准的」**——**`MethodType` 动态绑定**。**这就是 DeepSpeed 式的「注入」手法**。

**`resize_embedding_layer` 的注释值得注意**：

> Pass the explicit list of newly added tokens so their exact embedding rows can be located and initialized, even when they land in a model's pre-existing padding zone.

**「新增 token 可能落在模型原有的 padding 区」**——**所以要传明确的 token 列表，精确初始化对应行**。**这是一个很隐蔽的数值正确性细节**。

**`TokenizerModule` 是「tokenizer + processor 的容器」**——**多模态时 processor 也要加载**。

## 关键取舍

**源码事实：** `src/llamafactory/model/loader.py`（255 行）定义 `def load_model(tokenizer, model_args, finetuning_args, is_trainable=False, add_valuehead=False)`（`init_kwargs = _get_init_kwargs` → `config = load_config` → `patch_config` → `apply_liger_kernel` → unsloth 分支 → 按 `type(config) in AutoModelForX._model_mapping.keys()` 选 ImageTextToText / Seq2SeqLM / TextToWaveform / CausalLM → `train_from_scratch` 用 `from_config`）、`load_tokenizer` / `load_config` / `class TokenizerModule`。

**源码事实：** `src/llamafactory/model/patcher.py`（544 行）定义 `patch_model`（docstring 相关：generation config 修正 `if not gen_config.do_sample and (temperature/top_p/typical_p != 1.0): gen_config.do_sample = True`；`model.generate = MethodType(GenerationMixin.generate, model)`；`prepare_valuehead_model`；`resize_embedding_layer` 注释「Pass the explicit list of newly added tokens so their exact embedding rows can be located and initialized, even when they land in a model's pre-existing padding zone」）、`patch_config` / `patch_tokenizer` / `patch_valuehead_model` 等。

**架构推论：** 「按 config 类型选加载类」是**「用类型信息做分派」**。**比「模型名字符串匹配」稳健**，**但要求配置类与能力一一对应**。

**架构推论：** 「配置不自洽就自动修正」是**「容错优先于报错」**。**与主核的「猜错就报错」相反**——**这里因为「用户意图明确（设了 temperature）」，自动修正是合理的**。

**架构推论：** 「注入 generate 方法」是**「运行时补丁修复第三方缺陷」**。**与 DeepSpeed 的模块注入同族**，**但更局部**。

**架构推论：** 「新增 token 精确初始化对应行」是**「扩展点要与已有布局协调」**。**padding 区不是「空闲区」，**可能有特殊用途**——**这个细节很容易踩坑**。

**而有一处主核明显更强：「配置修正要能被记录」。** **LlamaFactory 的 `patch_model` 自动改了 `do_sample`，**但没有日志告诉用户「我修正了你的配置」**；**PG 的 `pg_settings.source` 会记录「这个值来自哪里」**。

对 agent 工程最直接的价值有五条。其一，**「按类型信息做分派」**：agent 的后端选择用类型而非字符串。其二，**「意图明确时可自动修正配置」**：agent 的容错要判断用户意图。其三，**「运行时补丁修复第三方缺陷」**：agent 的适配层可注入修复。其四，**「扩展点要与已有布局协调」**：agent 的上下文扩展要小心保留区。其五，**「配置修正要能被记录」**：agent 的自动修正要有日志。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llamafactory/model/loader.py` | `load_model` | 选加载类并加载模型 |
| `src/llamafactory/model/loader.py` | `load_tokenizer` / `load_config` | tokenizer 与配置加载 |
| `src/llamafactory/model/loader.py` | `TokenizerModule` | tokenizer + processor 容器 |
| `src/llamafactory/model/loader.py` | `apply_liger_kernel` | 加速内核注入 |
| `src/llamafactory/model/patcher.py` | `patch_config` | 加载前改配置 |
| `src/llamafactory/model/patcher.py` | `patch_model` | 加载后补丁（generation config / generate / value head） |
| `src/llamafactory/model/patcher.py` | `patch_tokenizer` / `patch_valuehead_model` | 其他补丁 |
| `src/llamafactory/model/patcher.py` | `resize_embedding_layer` | 精确初始化新增 token 行 |

## 参考

- [LlamaFactory 源码仓库](https://github.com/hiyouga/LlamaFactory)
- [LlamaFactory 源码：src/llamafactory/model/loader.py](https://github.com/hiyouga/LlamaFactory/blob/main/src/llamafactory/model/loader.py)
- [HuggingFace `from_pretrained` 文档](https://huggingface.co/docs/transformers/main_classes/model)
- [Liger Kernel 项目](https://github.com/linkedin/Liger-Kernel)

## 与主核 / AI 的关系

LlamaFactory 的模型加载与补丁与主核（多模态数据库内核）在「**加载一个对象后按运行时情况打补丁修正**」这个问题上同构。

**「按 config 类型选加载类」在主核里有极其精确的对应：PostgreSQL 的 `RelKind` 分派。** **PG 按 `pg_class.relkind`（r=表、v=视图、m=物化视图、f=外部表）选不同的打开路径**——**「用对象的类型元数据决定加载方式」**。

**「generation config 自动修正」在主核里有非常有意思的对照：PostgreSQL 的 GUC 依赖修正。** **PG 在某些参数组合下会自动调整（如 `wal_buffers` 自动设为 `shared_buffers` 的 3%）**，**并有 `source` 记录「这是自动设置的」**——**LlamaFactory 自动修正了 `do_sample` 却没记录**——**这是明确的差距**。

**「注入 generate 方法」在主核里有精确对应：PG 的 hook 机制。** **`post_parse_analyze_hook` / `ExecutorStart_hook` 让扩展替换核心函数指针**——**「运行时替换函数实现」两边一致**。

**「新增 token 精确初始化对应行，即使落在 padding 区」在主核里有极其精确的对应：PostgreSQL 的 `pg_attribute.attnum` 与 dropped columns。** **PG 的表可以有「已删除列」（`attisdropped=true`），**其槽位保留不用**，**新增列要用新的 attnum 而非复用被删的槽位**——**「保留区不是空闲区，扩展要避开」**。

**「配置修正要能被记录」在主核里有教科书级对应：PG 的 `pg_settings.source` 与 `sourcefile` / `sourceline`。** **PG 能精确告诉你「这个参数值来自配置文件第几行、还是命令行、还是默认」**——**这是配置排障的黄金标准**。

对 agent 工程最直接的价值有五条。其一，**「按类型信息做分派」**：agent 的后端选择用类型而非字符串。其二，**「配置修正要有日志」**：agent 的自动修正要告知用户。其三，**「运行时补丁修复第三方缺陷」**：agent 的适配层可注入修复。其四，**「保留区不是空闲区」**：agent 的上下文扩展要避开保留槽位。其五，**「配置来源要可查」**：agent 的设置要能追溯到来源。**
