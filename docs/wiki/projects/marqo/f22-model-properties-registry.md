---
project: marqo
feature: model-properties-registry
title: MODEL_PROPERTIES 注册表与 load_model_properties 合并
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/s2_inference/model_registry.py
    symbols: [load_model_properties, _get_model_load_mappings, _get_clip_properties, _get_sbert_properties, _get_hf_properties, _get_sbert_onnx_properties, _get_sbert_test_properties, _get_random_properties]
  - path: src/marqo/s2_inference/s2_inference.py
    symbols: [MODEL_PROPERTIES, vectorise, get_model_properties, _get_model_loader, _load_model, _create_model_cache_key]
  - path: src/marqo/s2_inference/sbert_utils.py
    symbols: [SBERT, TEST]
  - path: src/marqo/s2_inference/random_utils.py
    symbols: [Random]
  - path: src/marqo/s2_inference/hf_utils.py
    symbols: [HF_MODEL]
  - path: src/marqo/s2_inference/configs.py
    symbols: [get_default_seq_length]
---

# MODEL_PROPERTIES 注册表与 load_model_properties 合并

## 先讲个场景

你写 `client.create_index("demo", model="hf/all_datasets_v4_MiniLM-L6")`，只用了一个字符串，没告诉 marqo 向量多少维、文本最多多少个 token、到底用哪个 Python 类去加载。可索引照样建起来了，`knn_vector` 映射里的维度是对的，搜索时查询文本也被同一个模型编码成同维向量。这些参数从哪来？答案是模块加载时就构造好的一张大表：`s2_inference.py` 顶部 `MODEL_PROPERTIES = load_model_properties()`，把 CLIP、SBERT、HF、ONNX、测试、随机六组属性字典合并成 `{'models': {...}, 'loaders': {...}}`，一张表管住"模型名 → 维度/分词上限/类型"和"类型 → 加载器类"两次查找。

更有意思的是短名：`sentence-transformers/all-MiniLM-L6-v2` 这个全名，用户也能写成 `all-MiniLM-L6-v2`，因为注册时给 SBERT 组额外生成了去掉前缀的别名。但你若写 `hf/all-MiniLM-L6-v2`，底层模型名相同、维度相同，却会走另一个加载器类——一个前缀之差，加载逻辑完全不同。这一页就把这张表怎么拼出来、六组各有什么、合并顺序谁覆盖谁、以及两次查找如何各自抛 `KeyError` 一次讲清楚。理解它，才能明白"写个模型名就能用"背后到底查了几次字典，以及为什么短名与全前缀名不是一回事。

## 一句话职责

`load_model_properties()` 把六组模型属性字典依次 `update` 合并成一张 `models` 表，并把六种 `type` 字符串映射到后端 loader 类放进 `loaders` 表；`s2_inference.py` 在导入时把这张表固化为 `MODEL_PROPERTIES`，`_load_model` 通过"先查属性拿 type、再查 loaders 拿类"两次查找实例化模型。

## 机制是什么

### 注册表是两张独立的表

`load_model_properties()` 最后组装出 `all_properties`，只有两个顶层键：`all_properties['models'] = model_properties` 与 `all_properties['loaders'] = dict()`。`models` 里每个键是用户可写的模型名，值是含 `name` / `dimensions` / `tokens` / `type` / `notes` 的属性字典；`loaders` 里每个键是 `type` 字符串（`clip` / `sbert` / `test` / `sbert_onnx` / `random` / `hf`），值是后端类本体（如 `CLIP`、`SBERT`）。两次查找是解耦的：模型名决定属性，属性里的 `type` 再决定类。所以"加一个模型"要改两处——属性表里加条目，确保它的 `type` 在 loaders 里有对应类。

### 六组属性生成函数

`model_registry.py` 定义了六个 `_get_*_properties()` 函数，各返回一张字典：

- `_get_clip_properties()`：RN50 / RN101 / RN50x4 / RN50x16 / RN50x64 / ViT-B/32 / ViT-B/16 / ViT-L/14 / ViT-L/14@336px，每条带 `name`、`dimensions`、`notes`、`type: "clip"`。注意这一组**没有 `tokens` 键**。
- `_get_sbert_properties()`：`sentence-transformers/all-MiniLM-L6-v1/v2`、`all-mpnet-base-v1/v2` 与多个 flax 变体，带 `dimensions` / `tokens` / `type: "sbert"`。
- `_get_sbert_onnx_properties()`：同样的模型集合，键换成 `onnx/` 前缀，`type: "sbert_onnx"`。
- `_get_hf_properties()`：同样模型，键换成 `hf/` 前缀，`type: "hf"`；注意键（`hf/all-MiniLM-L6-v2`）与值里的 `name`（`sentence-transformers/all-MiniLM-L6-v2`）不同——前者是用户写的别名，后者是真正传给 HF 加载器的名字。
- `_get_sbert_test_properties()`：`test` 与 `sentence-transformers/test`，维度 16，`type: "test"`。
- `_get_random_properties()`：`random` / `random/large` / `random/small` / `random/medium`，维度 384/768/32/128，`type: "random"`。

### 短名别名的生成

`load_model_properties()` 里有一行单独处理 SBERT：`sbert_model_properties.update({k.split('/')[-1]: v for k, v in sbert_model_properties.items()})`。它把每个全名按 `/` 切分取最后一段作为新键，值复用同一份属性字典。于是 `sentence-transformers/all-MiniLM-L6-v2` 同时有了 `all-MiniLM-L6-v2` 这个短名。只有 SBERT 组享受这个待遇——HF 与 ONNX 组虽然模型集合相同，却没有类似的短名展开。所以写 `all-MiniLM-L6-v2` 能命中，写 `hf/all-MiniLM-L6-v2` 也能命中，但两者的 `type` 不同（分别是 `sbert` 与 `hf`），走的加载器类也不同。

### 合并顺序与覆盖

六组合并的顺序写死在 `load_model_properties()` 里：`model_properties = dict(clip_model_properties.items())` 起步，然后依次 `update(sbert_model_properties)`、`update(test_model_properties)`、`update(sbert_onnx_model_properties)`、`update(random_model_properties)`、`update(hf_model_properties)`。因为各组键的前缀不同（clip 用模型名、sbert 无前缀、onnx 用 `onnx/`、hf 用 `hf/`），实际键冲突很少；但短名别名可能与 clip 的模型名撞车（理论上），那时后 `update` 的组赢。合并顺序隐含了优先级：越靠后的组覆盖能力越强。

<figure class="wiki-viz" data-viz="marqo-registry-two-tables" data-kind="struct-layout" data-title="注册表顶层 models 与 loaders 两张表的结构"></figure>

## 数据结构长什么样

### 顶层结构

`MODEL_PROPERTIES` 的形状可以用两级字典表示：

```python
{
    "models": {
        "ViT-L/14": {"name": "ViT-L/14", "dimensions": 768, "notes": "CLIP ViT-L/14", "type": "clip"},
        "all-MiniLM-L6-v2": {"name": "sentence-transformers/all-MiniLM-L6-v2",
                             "dimensions": 384, "tokens": 256, "type": "sbert", "notes": ""},
        "hf/all-MiniLM-L6-v2": {"name": "sentence-transformers/all-MiniLM-L6-v2",
                                "dimensions": 384, "tokens": 256, "type": "hf", "notes": ""},
        # ... 其余条目
    },
    "loaders": {
        "clip": CLIP, "sbert": SBERT, "test": TEST,
        "sbert_onnx": SBERT_ONNX, "random": Random, "hf": HF_MODEL
    }
}
```

`models` 的键是"用户可写的名字"，`loaders` 的键是"属性里的 type 值"。两者没有直接的键对应关系，必须通过属性字典的 `type` 字段牵线——这正是"两次查找"的由来。

### 属性字典的字段差异

不是每组都有全部字段。`CLIP` 条目有 `name` / `dimensions` / `notes` / `type`，没有 `tokens`；`SBERT` / `HF` / `ONNX` / `test` / `random` 条目有 `tokens`；`random` 条目没有 `notes` 之外的特殊字段。`_load_model` 用 `model_properties.get('tokens', get_default_seq_length())` 取分词上限——`get` 的默认值兜住了 CLIP 没有 `tokens` 的情况，`get_default_seq_length()` 在 `s2_inference/configs.py` 里返回 128。所以"CLIP 用默认 128、SBERT 用注册表里的 128/256"是同一行代码加上字段缺失共同决定的。

### 键与 name 的三种关系

观察属性字典里的 `name` 字段，有三种情形：CLIP 组里键与 `name` 相同（`ViT-L/14` → `"ViT-L/14"`）；SBERT 组里键就是 `name`（`sentence-transformers/all-MiniLM-L6-v2` → 同名）；HF / ONNX 组里键带前缀而 `name` 是真实模型名（`hf/all-MiniLM-L6-v2` → `"sentence-transformers/all-MiniLM-L6-v2"`）。`_load_model` 传给 loader 类的是 `model_properties['name']`，不是用户写的键——所以"用户别名"与"实现用的真实名字"是两层，别名只在注册与查表时使用。

### 六种 loader 的来源

`_get_model_load_mappings()` 返回 `{'clip': CLIP, 'sbert': SBERT, 'test': TEST, 'sbert_onnx': SBERT_ONNX, 'random': Random, 'hf': HF_MODEL}`。六个类分别在 `clip_utils.py` / `sbert_utils.py` / `sbert_onnx_utils.py` / `random_utils.py` / `hf_utils.py` 里定义，`model_registry.py` 顶部一次性 import。注册表本身不实现任何推理——它只做"字符串到类对象"的绑定，`load()` 与 `encode()` 的具体逻辑都在各类里。

### 已加载模型的缓存键

`vectorise()` 用 `_create_model_cache_key(model_name, device)` 生成 `(model_name, device)` 元组作为 `available_models` 的键。注意键里**不含 `normalize_embeddings`**：归一化标志在每次 `encode(content, normalize=normalize_embeddings, **kwargs)` 时传入，不参与缓存。所以同一模型实例可以用不同的 normalize 标志调用，不会重复加载。这个键与注册表的 `models` 键是两回事：前者是运行时"已加载实例"的缓存，后者是静态"可加载什么"的目录。

### 静态目录与运行缓存的对照

把两张"表"并排看，最容易分清它们的分工：

| 维度 | `MODEL_PROPERTIES['models']` | `available_models` |
|---|---|---|
| 何时建立 | 模块导入时一次固化 | 首次 `vectorise` 未命中时加载 |
| 键 | 用户可写的模型名（含短名） | `(model_name, device)` 元组 |
| 值 | 属性字典（维度/tokens/type/name） | 已加载的模型实例 |
| 可查询性 | 读全局常量即可 | 只有裸 dict，无状态接口 |
| 生命周期 | 进程存活期间不变 | 可 `clear_loaded_models()` 全清 |

这张对照解释了两个常见困惑。其一，用户能写哪些模型名由左表决定，而"现在加载了哪些"由右表决定——`MODEL_PROPERTIES['models']` 里列出一百个模型，不等于它们都被加载进内存。其二，右表的键保留了用户写的名字（短名就存短名），所以同一底层模型用短名与全名各调用一次，会在右表里占两个键、加载两份实例——注册表做了别名归一，运行缓存却没有。这是"输入层别名"与"运行时实例"之间一处未被消除的重复。

<figure class="wiki-viz" data-viz="marqo-registry-prefix-matrix" data-kind="matrix-grid" data-title="六类模型前缀与 loader 类的对应矩阵"></figure>

## 怎么实现的

### 模块导入时固化

`s2_inference.py` 顶部有 `MODEL_PROPERTIES = load_model_properties()` 与 `available_models = dict()` 两行。前者在模块导入时执行一次，把六组合并固化成全局常量；后者是运行时缓存。这意味着注册表在进程启动时就定好了，运行期间不会动态增加模型——想加模型只能改源码里的 `_get_*_properties()` 并重启。

### load_model_properties 的合并流程

函数开头先 `sbert_model_properties = _get_sbert_properties()`，紧接着一行短名展开 `update({k.split('/')[-1]: v for k, v in sbert_model_properties.items()})`。然后依次调其余五个 `_get_*_properties()` 拿到各自的字典。合并从 `dict(clip_model_properties.items())` 开始，六次 `update` 后存入 `all_properties['models']`。最后遍历 `_get_model_load_mappings()` 的键值对，把每个 loader 类填进 `all_properties['loaders'][key]`。整个函数没有循环外的状态，纯字典操作，返回 `all_properties`。

### 第一次查找：get_model_properties

`s2_inference.py` 的 `get_model_properties(model_name)` 先检查 `if model_name not in MODEL_PROPERTIES['models']`，不在就抛 `KeyError(f"model_name={model_name} not in allowed model names")`；在则返回 `MODEL_PROPERTIES['models'][model_name]`。这是"模型名 → 属性字典"的查找。注意它查的是用户写的键（含短名别名），不是 `name` 字段——所以短名能命中，而真实 HF 名若没被登记成键则不能。

### 第二次查找：_get_model_loader

`_get_model_loader(model_name)` 同样先查 `models` 拿 `model_type = MODEL_PROPERTIES['models'][model_name]['type']`，再检查 `if model_type not in MODEL_PROPERTIES['loaders']`，不在就抛 `KeyError(f"model_name={model_name} for model_type={model_type} not in allowed model types")`；在则返回 `MODEL_PROPERTIES['loaders'][model_type]`。这是"type → loader 类"的查找。两次查找各自有 KeyError：第一次挡"没这个模型名"，第二次挡"有模型但 type 没登记 loader"——后者对应"加模型只改了 models 忘了改 loaders"的失误。

### _load_model 把两次查找串起来

`_load_model(model_name, device)` 依次：`model_properties = get_model_properties(model_name)`、`loader = _get_model_loader(model_name)`、`max_sequence_length = model_properties.get('tokens', get_default_seq_length())`，然后 `model = loader(model_properties['name'], device=device, embedding_dim=model_properties['dimensions'], max_seq_length=max_sequence_length)`，最后 `model.load()` 并返回实例。四个 loader 入参——真实名字、设备、维度、分词上限——全部来自属性字典与默认值，注册表是唯一的来源。

### 六组属性依次 update 的先后

合并顺序 `clip → sbert → test → sbert_onnx → random → hf` 决定了同名键谁赢。实际键前缀大多不冲突，唯一值得注意的是短名别名：`all-MiniLM-L6-v2` 由 SBERT 组生成，而 HF 组的键是 `hf/all-MiniLM-L6-v2`、ONNX 组是 `onnx/all-MiniLM-L6-v2`，都不带短名。所以短名只指向 SBERT 实现，不会因为后面的 HF / ONNX 合并而被覆盖。若未来有人给 HF 组也加短名展开，合并顺序就会让 HF 覆盖 SBERT 的短名——注册表对"同名短名指向谁"没有显式规则，靠合并顺序隐式决定。

<figure class="wiki-viz" data-viz="marqo-registry-merge-steps" data-kind="step-machine" data-title="六组属性字典依次 update 的合并推进"></figure>

## 一次操作里数据怎么变

以用户写 `model="all-MiniLM-L6-v2"` 为例。模块导入时 `MODEL_PROPERTIES` 已经固化：`models` 里既有 `sentence-transformers/all-MiniLM-L6-v2`（SBERT 全名），也有短名 `all-MiniLM-L6-v2`（由 `k.split('/')[-1]` 生成），两者指向同一份属性字典 `{"name": "sentence-transformers/all-MiniLM-L6-v2", "dimensions": 384, "tokens": 256, "type": "sbert", "notes": ""}`。

`vectorise(model_name="all-MiniLM-L6-v2", content=..., device="cpu")` 先算 `model_cache_key = ("all-MiniLM-L6-v2", "cpu")`。若 `available_models` 里没有这个键，调 `_load_model`：`get_model_properties("all-MiniLM-L6-v2")` 命中短名，返回上面那份属性；`_get_model_loader("all-MiniLM-L6-v2")` 取 `type="sbert"`，在 `loaders` 里找到 `SBERT` 类。`max_sequence_length` 取属性里的 `tokens=256`。然后 `SBERT(name="sentence-transformers/all-MiniLM-L6-v2", device="cpu", embedding_dim=384, max_seq_length=256)`——注意 loader 收到的是真实名字而非短名——`model.load()` 后放入缓存。之后 `encode(content, normalize=..., **kwargs)` 产出向量，`_convert_vectorized_output()` 归一成 list。第二次用同一模型名与设备调用，`model_cache_key` 命中，跳过加载直接用缓存实例。

换成 `model="hf/all-MiniLM-L6-v2"`：`get_model_properties` 命中的是 HF 组的条目，`type="hf"`，loader 是 `HF_MODEL`；`name` 同样是 `sentence-transformers/all-MiniLM-L6-v2`，维度 384，`tokens=256`。同一个底层模型名，因为用户选的键不同，走了完全不同的加载器——注册表把"用哪套加载逻辑"交给用户写的那个前缀决定。

再看一个失败例子：`model="all-MiniLM-L6-v2-typo"`。`get_model_properties` 第一次查找就抛 `KeyError("model_name=all-MiniLM-L6-v2-typo not in allowed model names")`，`_load_model` 中断，`vectorise` 不会走到缓存写入。这是第一次查找的兜底。第二次查找的兜底要在人为破坏注册表时才触发——比如某组属性的 `type` 写成 `"sbert_typo"`，`loaders` 里没有这个键，`_get_model_loader` 抛 `KeyError("... for model_type=sbert_typo not in allowed model types")`。两个 KeyError 分别守住"模型名"与"类型"两道门。

最后看 CLIP 的边界：`model="ViT-L/14"` 的属性里没有 `tokens` 键，`_load_model` 的 `model_properties.get('tokens', get_default_seq_length())` 落到默认值 128，loader 拿到 `max_seq_length=128`。这不是"CLIP 的分词上限就是 128"的声明，而是"缺字段时的兜底值"——读注册表时别把默认值误当成 CLIP 的固有属性。

为了把注册表与运行缓存的分工再压实，补一个短名与全名并用的例子。假设用户先用 `all-MiniLM-L6-v2` 搜了一次，缓存键是 `("all-MiniLM-L6-v2", "cpu")`，加载了一份 `SBERT` 实例；随后换成全名 `sentence-transformers/all-MiniLM-L6-v2` 再搜，虽然 `get_model_properties` 返回的是同一份属性、`_get_model_loader` 也返回同一个 `SBERT` 类，但缓存键变成 `("sentence-transformers/all-MiniLM-L6-v2", "cpu")`，于是又加载一份实例。两份实例的底层模型名相同、设备相同，却因为用户写的键不同而共存——这说明别名归一只发生在"查属性"这一步，运行缓存原样保留了用户的输入字符串。若换成 `hf/all-MiniLM-L6-v2`，缓存键再次不同，这次加载的还是 `HF_MODEL` 而不是 `SBERT`——同一个底层模型，因为前缀不同，可以同时以三种加载器的形态驻留。这不是错误，而是注册表设计与缓存键设计之间没有做统一归一化的直接结果；对容量管理敏感的场景要特别留意这种"同模多实例"。

<figure class="wiki-viz" data-viz="marqo-registry-lookup-flow" data-kind="flow-chart" data-title="取模型属性与取 loader 的两次查找分叉"></figure>

## 关键取舍

**两张表分离，换 loader 只改一处。** `models` 只管属性、`loaders` 只管类，靠 `type` 字段牵线。好处是同一类可以被多个模型名共享（六个 SBERT 别名都指向 `SBERT` 类）；代价是"加模型"必须同时保证 `type` 在 loaders 里存在，否则第一次查找过了、第二次查找抛错。

**合并顺序隐式定义优先级。** 六次 `update` 没有显式的冲突检测，同名键后写覆盖先写。在键前缀基本不冲突的当下没问题，但短名别名若将来重叠，谁赢只能靠读合并顺序推断——注册机制没有为"同名冲突"提供声明式规则。

**短名只给 SBERT。** `k.split('/')[-1]` 只作用于 SBERT 组，HF 与 ONNX 没有同样待遇。这让 SBERT 模型用起来最短，但也让用户容易混淆 `all-MiniLM-L6-v2`（sbert）与 `hf/all-MiniLM-L6-v2`（hf）——两者底层模型名相同，加载逻辑却不同。

**缓存键不含归一化标志。** `(model_name, device)` 两元组让同一模型在不同设备各有一份实例，避免跨设备搬运；归一化每次 `encode` 传入。好处是同一实例可灵活切换归一化；代价是缓存键无法表达"同一模型的不同归一化配置"，若将来要按配置缓存得改键结构。

**注册表在导入时固化。** 启动时算一次、运行期只读，简单且无并发问题；代价是不能动态注册新模型，加模型必须改源码重启。

## 边界与常见误解

1. **两次查找各有 KeyError**。`get_model_properties` 挡"模型名不在 models"，`_get_model_loader` 挡"type 不在 loaders"；后者对应"加模型忘加 loader"的失误。

2. **loader 收到的是 `name` 不是用户键**。用户写 `hf/all-MiniLM-L6-v2`，loader 收到 `sentence-transformers/all-MiniLM-L6-v2`——别名只在查表时用，实现层用真实名字。

3. **短名只给 SBERT**。`all-MiniLM-L6-v2` 由 SBERT 组生成并指向 `type="sbert"`；HF 与 ONNX 没有类似短名，必须写带前缀的全名。

4. **CLIP 没有 `tokens` 字段**。分词上限靠 `get('tokens', get_default_seq_length())` 兜底成 128，这是默认值兜底，不是 CLIP 的固有属性声明。

5. **缓存键不含 `normalize_embeddings`**。`_create_model_cache_key` 只用 `(model_name, device)`；归一化是 `encode` 的入参，不参与缓存键——同一实例可用不同 normalize 标志调用。

6. **注册表不实现推理**。它只做名字到类的绑定，`load()` / `encode()` 都在各自的后端类里；`model_registry.py` 顶部 import 六个类，没有一行推理代码。

7. **合并顺序决定冲突归属**。六次 `update` 无冲突检测，同名键后写覆盖先写；短名别名若重叠，靠合并顺序隐式决定谁赢。

8. **`models` 键与运行时缓存键是两回事**。前者是静态目录（可加载什么），后者是 `(model_name, device)` 的已加载实例缓存；别把 `MODEL_PROPERTIES['models']` 当成"已加载模型列表"。

9. **HF 条目键与 name 不同**。`hf/all-MiniLM-L6-v2` 是用户键，`sentence-transformers/all-MiniLM-L6-v2` 是真实模型名；CLIP 与 SBERT 的键则与 name 相同或为全名。

10. **没有状态查询接口**。`available_models` 是裸 dict，只有 `clear_loaded_models()` 全清，没有单项卸载，也查不到某模型的设备与内存占用——注册表能力可发现，但加载状态不可观测。

## 源码落点

- `src/marqo/s2_inference/model_registry.py`：六个 `_get_*_properties()`（分组属性）、`_get_model_load_mappings()`（type 到类的绑定）、`load_model_properties()`（短名展开与六次 update 合并）。
- `src/marqo/s2_inference/s2_inference.py`：`MODEL_PROPERTIES`（导入时固化）、`vectorise`（缓存键与调用）、`get_model_properties`（第一次查找）、`_get_model_loader`（第二次查找）、`_load_model`（两次查找串联与实例化）、`_create_model_cache_key`（缓存键）。
- `src/marqo/s2_inference/sbert_utils.py`：`SBERT`、`TEST`（两个 loader 类）。
- `src/marqo/s2_inference/random_utils.py`：`Random`（随机伪向量 loader）。
- `src/marqo/s2_inference/hf_utils.py`：`HF_MODEL`（HF 加载与 encode）。
- `src/marqo/s2_inference/configs.py`：`get_default_seq_length`（缺省分词上限 128）。

## 参考

- [Sentence Transformers 文档](https://www.sbert.net/)
- [OpenAI CLIP 模型说明](https://github.com/openai/CLIP)
- [Hugging Face Transformers 文档](https://huggingface.co/docs/transformers/)

## 与主核 / AI 的关系

注册表把"能力要靠单一来源发现、且注册信息驱动存储结构"落到了代码：`models` 表里的 `dimensions` 直接决定 `knn_vector` 映射的维度，`type` 决定用哪个加载器——主核的类型目录（`pg_type` / `pg_proc`）也是同一思路，类型定义决定列宽与可调用的函数。差别在于主核的目录可 `SELECT` 查询、有版本与状态，marqo 的注册表是 Python dict，只在启动时固化，运行期既不能动态注册也查不到"已加载哪些模型、在哪个设备"。**能力可发现、状态不可查**，这是这段机制最值得主核警惕的缺口。

对 AI 工程而言，三点直接可用。其一，**能力注册表要单一来源**：维度、分词上限、加载类集中在一张表里，调用处不散落硬编码。其二，**别名展开要在入口完成**：用户写短名或带前缀的全名，实现层统一拿真实名字——输入层与实现层解耦，换底层模型不影响调用方。其三，**参数要靠类型字段间接绑定**，而不是写死在模型名里——同一个类可以服务多个模型条目。但也要看到反面教训：**状态不可观测会限制 agent 的容量管理**。agent 若要知道"现在加载了几个模型、各占多少显存、能不能再加载一个"，marqo 的裸 dict 答不上来——工具设计应当让"已加载资源"像注册表一样可列举、可查询，否则模型只能盲目调用，遇到 OOM 才知道资源不够。
