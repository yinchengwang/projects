---
project: deepspeed
feature: injection
title: 模块注入
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/module_inject/__init__.py
    symbols: [replace_module]
  - path: deepspeed/module_inject/auto_tp.py
    symbols: [AutoTP, ReplaceWithTensorSlicing, Loading, _replace_module, set_tensor_parallel_config]
  - path: deepspeed/module_inject/layers.py
    symbols: [LinearAllreduce, LinearLayer, EmbeddingLayer, Normalize]
---
## 一句话职责

不改用户模型的一行代码，就把张量切分、梯度归约、量化包装插进模型的每一层里。

## 机制是什么

**这是 DeepSpeed 最独特的一个机制**——**它解决的是「用户已有 HuggingFace 模型代码，怎么加上并行能力」**。

**问题的本质**：**要让模型支持张量并行，**每层 Linear 都要改成「按列切 + 输出 all-reduce」**。**但用户不可能为每个模型改代码**。

**DeepSpeed 的解法是「运行时替换模块」**：

1. **遍历模型的模块树**；
2. **找到该替换的层**（**Linear / Embedding / LayerNorm**）；
3. **换成自己实现的版本**（**`LinearAllreduce` / `EmbeddingLayer` / `Normalize`**）；
4. **把权重按切分规则重新加载**。

**替换完的模型在功能上等价，但计算行为变了**——**「看起来还是那个模型，其实每个 Linear 后面都插了一次 all-reduce」**。

**第二个要点是「权重加载与模块替换必须协同」**。**替换后的模块要按切分后的形状加载权重**——**所以「找到层」与「加载权重」是一个原子操作**，**不能分两步做**。

**第三个要点是「要能还原」**——**`revert_transformer_layer` 把模块换回去**，**用于「加载未切分的 checkpoint」或「调试」**。

## 怎么实现的

**`module_inject/__init__.py` 只有 11 行，但导出面很清晰**：

```python
from .replace_module import replace_transformer_layer, revert_transformer_layer, ReplaceWithTensorSlicing, GroupQuantizer, generic_injection
from .module_quantize import quantize_transformer_layer
from .replace_policy import HFBertLayerPolicy
from .layers import LinearAllreduce, LinearLayer, EmbeddingLayer, Normalize, set_autotp_mode, SubParamLinearLayer, SubParamLinearAllreduce
from .policy import DSPolicy
from .autotp_config import TPLayerSpec, AutoTPConfig, PartitionType, AutoTPPresets, merge_autotp_configs
```

**三个关键导出**：

1. **`replace_transformer_layer` / `revert_transformer_layer`**：**替换与还原**；
2. **`generic_injection`**：**「通用注入」**——**不针对特定模型架构的注入入口**；
3. **一组「策略」类**：`HFBertLayerPolicy` / `DSPolicy` / `AutoTPConfig` / `AutoTPPresets`。

**「策略（Policy）」这个抽象是本组的核心**——**「每个模型架构的『哪些层该切、怎么切、权重名怎么映射』是一条策略」**。

**`AutoTPConfig` 与 `AutoTPPresets` 说明「配置驱动的切分」**——**不用写代码，指定「哪些层按列切、哪些按行切」就行**。

**`AutoTP` 是「自动张量并行」的实现**——**1241 行**。

**它的构造函数参数揭示了「注入需要知道什么」**：

```python
class AutoTP():
    def __init__(self,
                 module,
                 all_reduce_linears,
                 prefix,
                 state_dict,
                 linear_layer_setting,
                 orig_layer_impl,
                 keep_module_on_host=False,
                 partition_config: Optional[AutoTPConfig] = None,
                 vocab_parallel_lm_head=False,
                 model_config=None,
                 tp_grain_size: int = 1,
                 training_mode: Optional[bool] = None):
```

**九个关键参数**：

- **`module`**：**要改造的模型**；
- **`all_reduce_linears`**：**哪些 Linear 需要输出 all-reduce**（**按列切的就需要**）；
- **`prefix`**：**权重名前缀**（**用于从 state_dict 里定位权重**）；
- **`state_dict`**：**权重字典**；
- **`linear_layer_setting`**：**各 Linear 的切分设置**；
- **`orig_layer_impl`**：**原始实现**（**用于还原**）；
- **`partition_config`**：**`AutoTPConfig` 形式的切分配置**（**可含自定义模式与预设**）；
- **`vocab_parallel_lm_head`**：**是否对 lm_head 做词表并行**；
- **`tp_grain_size`**：**切分粒度**（**1 表示按输出维度逐个切**）。

**构造中的一段注释很重要**：

```python
# Per-model TP metadata threaded through every layer / helper so each AutoTP instance
# shards by its own model's kv-head / grain values and keeps its own training mode.
# None is kept in the layers so they keep following set_autotp_mode, as before.
self.tp_meta = AutoTPMeta.from_model_config(model_config, tp_grain_size, training=training_mode)
```

**「每个模型一份 TP 元数据，穿过每一层与辅助函数」**——**「切分规则取决于模型配置（kv head 数、粒度）」**。

**「`None` 保留在层里，让它们继续跟随 `set_autotp_mode`」**——**说明「全局模式开关」与「每模型配置」可以共存**，**优先级要明确**。

**紧接着的一段是「保护性拒绝」**：

```python
if self.partition_config is not None and any(
        is_replicated_kv_attention(child, self._replicates_kv_block) for child in self.module.modules()):
    # update_mp_params still uses model-wide head counts here, which would leave
    # ranks without query rows with empty attention attributes.
    raise NotImplementedError("AutoTP doe...")
```

**「配置冲突时直接 `NotImplementedError`」**——**理由写得很清楚**：「`update_mp_params` 在这里用的是模型级的 head 数，**这会让没有 query 行的 rank 拿到空的 attention 属性**」。

**「与其产生一个静默错误的模型，不如明确说『这条路没实现』」**——**这是极好的工程纪律**。

**`_replace_module` 是「递归替换的核心」**：

```python
def _replace_module(self, r_module, prev_name='', prev_class_name=''):
    if prev_name == '' and prev_class_name == '':
        self._configure_gathered_column_tie_fallbacks()

    for name, child in r_module.named_children():
        if getattr(child, "_is_autoep_layer", False):
            full_name = prev_name + '.' + name if prev_name else name
            self._replace_autoep_shared_experts(child, full_name)
            continue
        ...
        checking_key = self.prefix + '.' + class_name + '.' + name + '.' if class_name != "" else self.prefix + '.' + name + '.'
        if Loading.is_load_module(child) and self.state_dict is not None:
            if any(checking_key in item for item in self.state_dict):
                Loading.load(child, self.state_dict, checking_key, self.mp_group)
            else:
                continue
```

**四个关键点**：

1. **「`prev_name` 与 `prev_class_name` 双参数维护完整路径」**——**`class_name` 的构造逻辑是「父类名 + '.' + 父名」**；
2. **「`checking_key` 是「前缀 + 类名 + 层名 + '.'」**——**末尾的 `'.'` 很关键**：**它保证「`model.layers.0` 不会匹配到 `model.layers.01`」**；
3. **「`Loading.load(child, self.state_dict, checking_key, self.mp_group)`」**——**加载时传了通信组**，**因为切分后的加载需要知道自己属于哪个 rank**；
4. **「`else: continue`」**——**「state_dict 里没有这个层，就跳过」**——**这是为了处理「模型定义里有但 checkpoint 里没有的层」**（**比如新增的 bias 或 rope 缓存**）。

**`Loading` 类负责「权重加载」**——**`is_load_module` 判断「这个模块类型要不要加载」、`load` 与 `load_buffer` 分别处理参数与 buffer**。

**`ReplaceWithTensorSlicing` 是「替换成张量切片版」**——**替换后的模块名**。

**`set_tensor_parallel_config` 是「设置 TP 配置」**——**全局开关。

**`layers.py` 里那些替换后的模块**：

- **`LinearAllreduce`**：**按列切的 Linear，输出要 all-reduce**；
- **`LinearLayer`**：**按行切的 Linear**（**输入要 all-reduce**）；
- **`EmbeddingLayer`**：**切分的 Embedding**；
- **`Normalize`**：**切分的 LayerNorm**；
- **`SubParamLinearLayer` / `SubParamLinearAllreduce`**：**「子参数」版本**（**对应 LoRA 之类的附加参数**）。

**「按列切与按行切的两种 Linear 分开定义」**——**这正是张量并行的两种基本操作**（见 TGI 的 [b01](../tgi/b01-weights.md)）。

## 关键取舍

**源码事实：** `deepspeed/module_inject/__init__.py`（11 行）导出 `replace_transformer_layer` / `revert_transformer_layer` / `ReplaceWithTensorSlicing` / `GroupQuantizer` / `generic_injection`（`replace_module.py`）、`quantize_transformer_layer`（`module_quantize.py`）、`HFBertLayerPolicy`（`replace_policy.py`）、`LinearAllreduce` / `LinearLayer` / `EmbeddingLayer` / `Normalize` / `set_autotp_mode` / `SubParamLinearLayer` / `SubParamLinearAllreduce`（`layers.py`）、`DSPolicy`（`policy.py`）、`TPLayerSpec` / `AutoTPConfig` / `PartitionType` / `AutoTPPresets` / `merge_autotp_configs`（`autotp_config.py`）。

**源码事实：** `deepspeed/module_inject/auto_tp.py`（1241 行）定义 `class AutoTP`（构造参数 `module` / `all_reduce_linears` / `prefix` / `state_dict` / `linear_layer_setting` / `orig_layer_impl` / `keep_module_on_host` / `partition_config: Optional[AutoTPConfig]` / `vocab_parallel_lm_head` / `model_config` / `tp_grain_size` / `training_mode`）；`self.tp_meta = AutoTPMeta.from_model_config(model_config, tp_grain_size, training=training_mode)`，注释「Per-model TP metadata threaded through every layer / helper…None is kept in the layers so they keep following set_autotp_mode, as before.」；配置冲突时 `raise NotImplementedError`（注释「update_mp_params still uses model-wide head counts here, which would leave ranks without query rows with empty attention attributes.」）；`_replace_module(r_module, prev_name='', prev_class_name='')` 递归遍历 `named_children()`，构造 `checking_key = self.prefix + '.' + class_name + '.' + name + '.'`，`Loading.load(child, self.state_dict, checking_key, self.mp_group)`，state_dict 无该层时 `continue`。

**架构推论：** 「运行时替换模块而不是改用户代码」是**「零侵入式扩展」**的标准形态。**这与主核的「SPI / 扩展机制」是同一思想**——**「内核不该要求用户改自己的代码」**。

**架构推论：** 「策略（Policy）抽象」把**「模型架构的差异」**从**「注入机制」**里抽出来。**这与 PG 的 `TableAm` / `IndexAm` 是同一形态**——**「每个实现注册自己的策略，核心只管调度」**。

**架构推论：** 「替换与加载必须原子」揭示了**「模块的形状与权重的形状要同时确定」**。**这与 PG 的「改列类型要同时改数据」是同一纪律**。

**架构推论：** 「配置冲突时明确 `NotImplementedError` 而非静默错误」是**「宁可不支持，不要给错答案」**。**主核的多模态内核遇到类似情况（如「某种模态组合未实现」）应该照此办理**。

**架构推论：** 「`checking_key` 末尾加 `'.'`」是一个**「防止前缀误匹配」的细节**。**这是所有「按名字查找」逻辑都要注意的**——**主核的 catalog 查找同理**。

**而有一处主核明显更强：「替换要能被检验」。** **DeepSpeed 的 `revert_transformer_layer` 能换回去，**但**「换回去之后模型还能用吗」没有自动验证**；**PG 的 `ALTER TABLE` 有完整的 catalog 校验与 `ANALYZE`**。

对 agent 工程最直接的价值有五条。其一，**「零侵入式扩展」**：agent 能力的接入不该要求改用户代码。其二，**「策略抽象把架构差异抽出来」**：agent 的模型差异要走策略而非 if/else。其三，**「替换与数据变更要原子」**：agent 的状态结构变更要同步更新。其四，**「宁可不支持，不要给错答案」**：agent 的未实现组合要明确报错。其五，**「按名字查找要防前缀误匹配」**：agent 的工具名匹配要用带分隔符的键。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/module_inject/__init__.py` | `replace_transformer_layer` / `revert_transformer_layer` | 替换与还原 |
| `deepspeed/module_inject/__init__.py` | `generic_injection` | 通用注入入口 |
| `deepspeed/module_inject/__init__.py` | `HFBertLayerPolicy` / `DSPolicy` | 模型架构策略 |
| `deepspeed/module_inject/__init__.py` | `AutoTPConfig` / `AutoTPPresets` / `TPLayerSpec` | 配置驱动的切分定义 |
| `deepspeed/module_inject/layers.py` | `LinearAllreduce` / `LinearLayer` | 按列切与按行切的 Linear |
| `deepspeed/module_inject/layers.py` | `EmbeddingLayer` / `Normalize` | 切分的 Embedding 与 LayerNorm |
| `deepspeed/module_inject/auto_tp.py` | `AutoTP` | 自动张量并行实现 |
| `deepspeed/module_inject/auto_tp.py` | `_replace_module` | 递归替换与权重加载（原子） |
| `deepspeed/module_inject/auto_tp.py` | `Loading` | 权重加载（参数与 buffer） |
| `deepspeed/module_inject/auto_tp.py` | `ReplaceWithTensorSlicing` | 张量切片版模块 |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 源码：deepspeed/module_inject/auto_tp.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/module_inject/auto_tp.py)
- [DeepSpeed 教程：自动张量并行](https://www.deepspeed.ai/tutorials/autotp/)
- [Megatron-LM 的张量并行](https://github.com/NVIDIA/Megatron-LM)

## 与主核 / AI 的关系

DeepSpeed 的模块注入与主核（多模态数据库内核）的 **SPI / 扩展机制** 在「**怎么在不改用户代码的前提下，给已有的东西加上新能力**」这个问题上高度同构——**而且两者面对的困境几乎一样**。

**「运行时替换模块而不是改用户代码」在主核里有极其精确的对应：PostgreSQL 的 `CREATE EXTENSION`。** **用户写 `CREATE EXTENSION vector;`，**不修改任何业务代码**，**但 `vector` 扩展会给 `pg_catalog` 加上新的类型、新的操作符、新的索引访问方法**——**「能力被注入到了既有的类型系统里」**。

**而更贴近的对照是 PG 的 `TableAm` 与 `IndexAm` 框架**：**一个表用 heap 还是用别的实现，**用户不关心，**由访问方法框架决定**。

**DeepSpeed 的「策略（Policy）」抽象与 PG 的 AM 框架是同一形态**：

- **PG**：`TableAmRoutine` 是一个函数指针表，**每个索引类型注册自己的实现**；
- **DeepSpeed**：`HFBertLayerPolicy` / `DSPolicy` / `AutoTPConfig` 描述「这个模型的哪些层怎么切」。

**「替换与权重加载必须原子」在主核里有极其精确的对应：PostgreSQL 的 `ALTER TABLE ... ALTER COLUMN TYPE`。** **改列类型时，**数据与元数据必须一起改**——**PG 用事务保证这一点**。**DeepSpeed 是「先换模块、再按新形状加载权重」**，**如果加载失败，模型就处于半改造状态**。

**这个对照揭示了一个真实风险**：**DeepSpeed 的注入不是事务性的**。**主核的多模态内核若提供类似能力，**必须保证「要么全改、要么不改」**。

**「配置冲突时明确 `NotImplementedError`」在主核里有精确对应：PostgreSQL 的 `feature_not_supported`。** **PG 在遇到不支持的操作时抛 `ERRCODE_FEATURE_NOT_SUPPORTED`**，**而不是做一半**。

**「`checking_key` 末尾加 `'.'` 防前缀误匹配」在主核里有教科书级对应：PostgreSQL 的 catalog 查找。** **PG 查系统表时用 `ScanKeyInit` 精确匹配，**而且 **`pg_class.relname` 上有 `relname` 与 `relname_index` 两个索引**——**后者专门用于「前缀匹配」场景**。

**PG 的 `relname_index` 是「前缀搜索专用索引」**——**这说明「前缀匹配」是真实需求，**但 PG 明确区分了「精确」与「前缀」两种语义**。

**「按列切与按行切的两种 Linear 分开定义」在主核里有非常有意思的对照：PostgreSQL 的索引列顺序。** **PG 的 B-tree 索引支持「多列索引」，**列顺序决定能否用索引**——**「列顺序影响可用的访问路径」**。

**而更贴近的对照是「列存 vs 行存」**——**「按列切」相当于把不同列分给不同核，**「按行切」相当于把不同行分给不同核**。**主核的多模态内核若要并行处理，**这两种切法都要支持**。

**而有一处主核明显更强：「替换之后要能验证等价性」。** **PG 改完表结构后可以 `ANALYZE`、可以 `EXPLAIN` 看计划变化、可以跑回归测试**——**「改造之后系统仍是可验证的」**。**DeepSpeed 的注入没有等价的自动验证**。

**这给 agent 系统的启示很具体**：**agent 若提供「运行时注入能力」（比如动态挂载工具、动态换模型），**必须有「替换后行为等价」的验证手段**——**否则用户无法信任这个机制**。

对 agent 工程最直接的价值有五条。其一，**「零侵入式扩展」**：agent 能力的接入不该要求改用户代码。其二，**「策略抽象把架构差异抽出来」**：agent 的模型差异要走策略而非 if/else。其三，**「替换与数据变更要原子」**：agent 的状态结构变更要同步更新，失败要回滚。其四，**「宁可不支持，不要给错答案」**：agent 的未实现组合要明确报错。其五，**「替换后要有等价性验证」**：agent 的动态能力注入要能证明行为没变。
