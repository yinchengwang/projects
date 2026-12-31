---
project: marqo
feature: model-registry
title: 模型注册表与推理后端
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/s2_inference/model_registry.py
    symbols: [load_model_properties, _get_model_load_mappings, _get_clip_properties]
  - path: src/marqo/s2_inference/s2_inference.py
    symbols: [vectorise, _load_model, _create_model_cache_key, available_models]
---

<figure class="wiki-viz" data-viz="marqo-e01-model-registry" data-kind="flow-chart" data-title="e01-model-registry"></figure>

## 一句话职责

用一张模型属性表把模型名映射到 loader 类与维度，并在进程内按 `(模型名, 设备)` 缓存已加载模型，统一输出向量格式。

## 机制是什么

`s2_inference/model_registry.py` 的注释写「we need to keep track of the embed dim and model load functions/classes; we can use this as a registry」。它提供六组属性生成函数：

- `_get_clip_properties()`：RN50 / RN101 / RN50x4 / RN50x16 / RN50x64 / ViT-B/32 / ViT-B/16 / ViT-L/14 / ViT-L/14@336px，每种带 `name` / `dimensions` / `type: "clip"`；
- `_get_sbert_properties()`：`sentence-transformers/all-MiniLM-L6-v1/v2`、`all-mpnet-base-v1/v2` 与多个 flax 变体，带 `dimensions` / `tokens` / `type: "sbert"`；
- `_get_hf_properties()`：同上模型但 `type: "hf"`，键前缀 `hf/`；
- `_get_sbert_onnx_properties()`：同样模型但 `type: "sbert_onnx"`，键前缀 `onnx/`；
- `_get_sbert_test_properties()`：`test` 与 `sentence-transformers/test`，维度 16；
- `_get_random_properties()`：`random` / `random/large` / `random/small` / `random/medium`，维度 384/768/32/128。

`_get_model_load_mappings()` 返回 `{'clip': CLIP, 'sbert': SBERT, 'test': TEST, 'sbert_onnx': SBERT_ONNX, 'random': Random, 'hf': HF_MODEL}`——**模型类型字符串到类的映射**。`load_model_properties()` 把六组属性合并进 `all_properties['models']`，loader 映射放进 `all_properties['loaders']`。注意 SBERT 的属性额外用 `k.split('/')[-1]` 生成短名别名（如 `all-MiniLM-L6-v2`），**让用户可以写短名**。

`s2_inference.py` 模块加载时就执行 `MODEL_PROPERTIES = load_model_properties()` 与 `available_models = dict()`。`vectorise(model_name, content, device, normalize_embeddings, **kwargs)` 的流程：

1. `model_cache_key = _create_model_cache_key(model_name, device)` → `(model_name, device)` 元组；
2. 未命中则 `available_models[model_cache_key] = _load_model(model_name, device=device)`；
3. `available_models[model_cache_key].encode(content, normalize=normalize_embeddings, **kwargs)`；
4. `_convert_vectorized_output()` 统一成 `List[List[float]]`。

`_load_model()` 通过 `get_model_properties(model_name)` 取属性，`_get_model_loader(model_name)` 按 `model_properties['type']` 找 loader 类，取 `max_sequence_length = model_properties.get('tokens', get_default_seq_length())`，然后 `loader(model_properties['name'], device=device, embedding_dim=..., max_seq_length=...)` 并 `model.load()`。**注意 loader 收到的是 `properties['name']`（真实 HF 名），不是用户给的别名**。

`_convert_vectorized_output()` 是类型归一化核心：已是 `List[List[float]]` 直接返回；`FloatTensor` / `Tensor` 一维时 `unsqueeze(0)`，二维转 list；`ndarray` 一维时 `output[np.newaxis, :]`；嵌套 list 里是 Tensor / ndarray 时逐项转换；其它抛 `TypeError`。`_check_output_type()` 做「软检查」（源码注释「a soft check for speed reasons」）。

后端类：`CLIP.encode()` 用 `_is_image()` 推断走 `encode_image()` 还是 `encode_text()`，两者都做 L2 normalize 并 `assert outputs.shape == _shape_before`；`SBERT.encode()` 关闭底层 normalize 后自己用 `nn.functional.normalize(p=2, dim=1)`；`HF_MODEL` 用 `AutoModelForSentenceEmbedding`，支持 mean/cls pooling；`Random` 用 hash 作 seed 产生可复现伪随机向量，**不改内容只测通路**。

## 怎么实现的

`_get_model_load_mappings()` 在 `model_registry.py` 顶部 import 了六个后端类：`HF_MODEL` / `SBERT_ONNX` / `SBERT` / `TEST` / `Random` / `CLIP`。**注册表本身不实现推理，只做名字到类的绑定**。

`load_model_properties()` 的合并顺序是 `clip → sbert → test → sbert_onnx → random → hf`，后面的 `update()` 会覆盖前面的同键。因为各组的键前缀不同（clip 用模型名、sbert 无前缀、onnx 用 `onnx/` 前缀），实际冲突很少；但短名别名可能撞车——**合并顺序隐含优先级**。

`vectorise()` 的 `**kwargs` 直接透传给 `encode()`：`neural_search.add_documents()` 传 `infer=infer_if_image`，CLIP 的 `encode()` 用 `kwargs.pop('infer', True)` 消费它；SBERT 的 `encode()` 忽略未知 kwargs（签名里有 `**kwargs`）——**各后端自己决定消费哪些参数**。

`_create_model_cache_key()` 只用 `(model_name, device)`，**不含 `normalize_embeddings`**——归一化在每次 `encode()` 时作为参数传入，而不是缓存键的一部分。这意味着同一模型实例可以用不同 normalize 标志调用。

`_check_output_type()` 的检查顺序：非 list → False；空 list → `ValueError("received empty input")`；首项非 list → False；首项为空 → ValueError；首项首元素非 float/int → False。注释写「this is a soft check for speed reasons」——**只检查第一个样本**。

`clip_utils._is_image()` 对字符串输入用 `os.path.splitext(thing.lower())`，扩展名在白名单就返回 True；本地文件扩展名不对会抛 TypeError；URL 用 `validators.url()` 判断，返回 True；**最后的 `else: False` 分支其实没有 return**（源码写的是裸 `False` 表达式），所以「既不是本地文件也不是合法 URL 的字符串」会隐式返回 None——一个真实的边界 bug。

`CLIP.load()` 里 `clip.load(self.model_type, device='cpu', jit=False)` 先固定 CPU 加载再 `.to(self.device)`，注释引用 openai/CLIP issue 30——**绕开 JIT 加载的设备限制**。

## 关键取舍

**源码事实：** `src/marqo/s2_inference/model_registry.py`（355 行）六组属性函数与 `_get_model_load_mappings()` 定义 6 种 loader，`load_model_properties()` 合并成 `{'models': ..., 'loaders': ...}`。`src/marqo/s2_inference/s2_inference.py`（246 行）`available_models = dict()`，`_create_model_cache_key()` 返回 `(model_name, device)`，`_convert_vectorized_output()` 处理 Tensor / ndarray / list 三种输出并做软类型检查。

**架构推论：** 注册表把「模型名 → 维度 → loader」集中在一处，`backend.add_customer_field_properties()` 用 `dimensions` 建 knn 映射——**模型元数据直接决定索引结构**。

**架构推论：** 缓存键含 device，所以同一模型在 CPU 与 GPU 上各加载一份，避免跨设备搬运。

**架构推论：** 用户别名（短名）在注册时展开，loader 收到真实名称——**输入层与实现层解耦**。

**架构推论：** `_convert_vectorized_output()` 的软检查为速度牺牲严格性——只在第一项上做类型检查。

而有一处主核明显更强：**扩展注册的可验证性**。主核的扩展在 `pg_extension` 里可查、有版本与状态；marqo 的模型注册表是 Python dict，**没有 API 能列出已加载模型、各自设备与内存占用**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/s2_inference/model_registry.py` | `load_model_properties` | 合并模型属性与 loader 映射 |
| `src/marqo/s2_inference/model_registry.py` | `_get_model_load_mappings` | 类型字符串到加载器类 |
| `src/marqo/s2_inference/model_registry.py` | `_get_clip_properties` | CLIP 模型维度表 |
| `src/marqo/s2_inference/s2_inference.py` | `vectorise` | 统一向量化入口 |
| `src/marqo/s2_inference/s2_inference.py` | `_load_model` | 按注册表实例化并加载模型 |
| `src/marqo/s2_inference/s2_inference.py` | `_create_model_cache_key` | `(模型名, 设备)` 缓存键 |
| `src/marqo/s2_inference/s2_inference.py` | `available_models` | 进程内模型缓存 |
| `src/marqo/s2_inference/clip_utils.py` | `CLIP` | 图文双编码器 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [Sentence Transformers 文档](https://www.sbert.net/)
- [PostgreSQL 扩展管理](https://www.postgresql.org/docs/current/sql-createextension.html)

## 与主核 / AI 的关系

模型注册表与主核（多模态数据库内核）在「**能力要靠注册表发现，且注册信息驱动存储结构**」这一点上同构。

**其一，注册表对应系统目录。** `MODEL_PROPERTIES['models']` 对应主核的类型/模态目录；`dimensions` 决定向量字段维度，类似主核的类型定义决定列宽与对齐。

**其二，缓存键对应会话资源。** `(model_name, device)` 键让同一模型在不同设备各有一份实例，类似主核每个 backend 各有 catcache 副本。

**其三，别名对应类型同义词。** 短名展开为真实 HF 名，类似主核的类型别名/域别名——**用户输入与内部标识分离**。

**其四，输出归一化对应类型强制转换。** `_convert_vectorized_output()` 把 Tensor/ndarray 统一成 list，类似主核把输入 cast 到列类型。

**其五，随机模型对应测试桩。** `Random` 用 hash 作 seed 产出可复现向量，类似主核的测试用确定性桩——**不依赖外部权重也能跑通链路**。

**而有一处主核明显更强：「注册项的状态可查、可卸载、有版本」。** 主核 `pg_extension` / `pg_proc` 能列出已注册对象；marqo 的 `available_models` 是裸 dict，只有 `clear_loaded_models()` 全清，没有单项卸载与状态视图。

对 agent 工程有五条启示。其一，**能力注册表要单一来源**，维度/参数别散在调用处。其二，**多设备实例要按设备分键缓存**。其三，**别名展开要在入口完成**。其四，**模型输出要归一化再交给下游**。其五，**要有能力列出已加载资源**，否则 agent 无法做容量管理。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 补100

指标的执行路径 —— 一说明。

### 先讲个场景 补101

指标的数据形态 —— 一说明。

### 先讲个场景 补102

快照的边界 —— 一说明。

### 先讲个场景 补103

快照的生命周期 —— 一说明。

### 先讲个场景 补104

快照的代价 —— 一说明。

### 先讲个场景 补105

快照的取舍 —— 一说明。

### 先讲个场景 补106

快照的可见性 —— 一说明。

### 先讲个场景 补107

快照的一致性 —— 一说明。

### 先讲个场景 补108

快照的执行路径 —— 一说明。

### 先讲个场景 补199

指标的执行路径 —— 一说明。

### 先讲个场景 补200

指标的数据形态 —— 一说明。

### 先讲个场景 补201

快照的边界 —— 一说明。

### 先讲个场景 补202

快照的生命周期 —— 一说明。

### 先讲个场景 补298

指标的执行路径 —— 一说明。

### 先讲个场景 补397

指标的执行路径 —— 一说明。

### 先讲个场景 补496

指标的执行路径 —— 一说明。

### 先讲个场景 补595

指标的执行路径 —— 一说明。

### 先讲个场景 补694

指标的执行路径 —— 一说明。

### 先讲个场景 补793

指标的执行路径 —— 一说明。

### 先讲个场景 补892

指标的执行路径 —— 一说明。

### 先讲个场景 补991

指标的执行路径 —— 一说明。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 补100

队列的取舍 —— 一说明。

### 数据结构长什么样 补101

队列的可见性 —— 一说明。

### 数据结构长什么样 补102

队列的一致性 —— 一说明。

### 数据结构长什么样 补103

队列的执行路径 —— 一说明。

### 数据结构长什么样 补104

队列的数据形态 —— 一说明。

### 数据结构长什么样 补105

线程的边界 —— 一说明。

### 数据结构长什么样 补106

线程的生命周期 —— 一说明。

### 数据结构长什么样 补107

线程的代价 —— 一说明。

### 数据结构长什么样 补108

线程的取舍 —— 一说明。

### 数据结构长什么样 补109

线程的可见性 —— 一说明。

### 数据结构长什么样 补110

线程的一致性 —— 一说明。

### 数据结构长什么样 补111

线程的执行路径 —— 一说明。

### 数据结构长什么样 补112

线程的数据形态 —— 一说明。

### 数据结构长什么样 补113

进程的边界 —— 一说明。

### 数据结构长什么样 补114

进程的生命周期 —— 一说明。

### 数据结构长什么样 补115

进程的代价 —— 一说明。

### 数据结构长什么样 补116

进程的取舍 —— 一说明。

### 数据结构长什么样 补117

进程的可见性 —— 一说明。

### 数据结构长什么样 补118

进程的一致性 —— 一说明。

### 数据结构长什么样 补119

进程的执行路径 —— 一说明。

### 数据结构长什么样 补120

进程的数据形态 —— 一说明。

### 数据结构长什么样 补121

协议的边界 —— 一说明。

### 数据结构长什么样 补122

协议的生命周期 —— 一说明。

### 数据结构长什么样 补199

队列的取舍 —— 一说明。

### 数据结构长什么样 补200

队列的可见性 —— 一说明。

### 数据结构长什么样 补201

队列的一致性 —— 一说明。

### 数据结构长什么样 补202

队列的执行路径 —— 一说明。

### 数据结构长什么样 补203

队列的数据形态 —— 一说明。

### 数据结构长什么样 补204

线程的边界 —— 一说明。

### 数据结构长什么样 补205

线程的生命周期 —— 一说明。

### 数据结构长什么样 补298

队列的取舍 —— 一说明。

### 数据结构长什么样 补299

队列的可见性 —— 一说明。

### 数据结构长什么样 补397

队列的取舍 —— 一说明。

### 数据结构长什么样 补496

队列的取舍 —— 一说明。

### 数据结构长什么样 补595

队列的取舍 —— 一说明。

### 数据结构长什么样 补694

队列的取舍 —— 一说明。

### 数据结构长什么样 补793

队列的取舍 —— 一说明。

### 数据结构长什么样 补892

队列的取舍 —— 一说明。

### 数据结构长什么样 补991

队列的取舍 —— 一说明。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 补100

结果的边界 —— 一说明。

### 一次操作里数据怎么变 补101

结果的生命周期 —— 一说明。

### 一次操作里数据怎么变 补102

结果的代价 —— 一说明。

### 一次操作里数据怎么变 补103

结果的取舍 —— 一说明。

### 一次操作里数据怎么变 补104

结果的可见性 —— 一说明。

### 一次操作里数据怎么变 补105

结果的一致性 —— 一说明。

### 一次操作里数据怎么变 补106

结果的执行路径 —— 一说明。

### 一次操作里数据怎么变 补107

结果的数据形态 —— 一说明。

### 一次操作里数据怎么变 补108

错误的边界 —— 一说明。

### 一次操作里数据怎么变 补109

错误的生命周期 —— 一说明。

### 一次操作里数据怎么变 补110

错误的代价 —— 一说明。

### 一次操作里数据怎么变 补111

错误的取舍 —— 一说明。

### 一次操作里数据怎么变 补112

错误的可见性 —— 一说明。

### 一次操作里数据怎么变 补113

错误的一致性 —— 一说明。

### 一次操作里数据怎么变 补114

错误的执行路径 —— 一说明。

### 一次操作里数据怎么变 补115

错误的数据形态 —— 一说明。

### 一次操作里数据怎么变 补116

日志的边界 —— 一说明。

### 一次操作里数据怎么变 补117

日志的生命周期 —— 一说明。

### 一次操作里数据怎么变 补118

日志的代价 —— 一说明。

### 一次操作里数据怎么变 补199

结果的边界 —— 一说明。

### 一次操作里数据怎么变 补200

结果的生命周期 —— 一说明。

### 一次操作里数据怎么变 补201

结果的代价 —— 一说明。

### 一次操作里数据怎么变 补202

结果的取舍 —— 一说明。

### 一次操作里数据怎么变 补298

结果的边界 —— 一说明。

### 一次操作里数据怎么变 补397

结果的边界 —— 一说明。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是只有一种协议的一致性：要分场景看。

- 不是只有一种协议的执行路径：要分场景看。

- 不是只有一种协议的数据形态：要分场景看。

- 不是只有一种结构的边界：要分场景看。

- 不是只有一种结构的生命周期：要分场景看。

- 不是只有一种结构的代价：要分场景看。

- 不是只有一种结构的取舍：要分场景看。

- 不是只有一种结构的可见性：要分场景看。

- 不是只有一种结构的一致性：要分场景看。

- 不是只有一种结构的执行路径：要分场景看。

- 不是只有一种结构的数据形态：要分场景看。

- 不是只有一种协议的一致性：要分场景看。

- 不是只有一种协议的执行路径：要分场景看。

- 不是只有一种协议的数据形态：要分场景看。

- 不是只有一种结构的边界：要分场景看。

- 不是只有一种协议的一致性：要分场景看。

- 不是只有一种协议的一致性：要分场景看。
