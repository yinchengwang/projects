---
project: marqo
feature: vectorise-cache-normalize
title: vectorise：模型缓存键、编码与输出形状归一
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/s2_inference/s2_inference.py
    symbols: [vectorise, _create_model_cache_key, available_models, _load_model, _convert_vectorized_output, _check_output_type, clear_loaded_models, _float_tensor_to_list, _nd_array_to_list, get_model_properties, _get_model_loader]
  - path: src/marqo/s2_inference/configs.py
    symbols: [get_default_device, get_default_normalization, get_default_seq_length]
  - path: src/marqo/s2_inference/types.py
    symbols: [FloatTensor, Tensor, ndarray]
  - path: src/marqo/s2_inference/model_registry.py
    symbols: [load_model_properties]
  - path: src/marqo/s2_inference/sbert_utils.py
    symbols: [Model, SBERT, encode]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [vectorise, indexing_device, search_device, add_documents, _vector_text_search]
---

# vectorise：模型缓存键、编码与输出形状归一

## 先讲个场景

用户在 `Index.search()` 里丢进一句自然语言 `"一只坐在沙发上的猫"`，设置了神经检索。请求一路走到 `neural_search.py`，那里只留下一句调用：`vectorise(model_name, text, device=search_device, normalize_embeddings=...)`。用户没有告诉它权重在哪个目录、模型加没加载、底层编码器吐回来的是 PyTorch 张量还是 numpy 数组——这些东西统统被这一个函数吞掉了。

下一次查询再来一句几乎相同的调用，模型却不会重新下载一遍；可如果把 `search_device` 从 `cpu` 换成 `cuda:0`，同一个模型名会被加载成两份独立实例，各占一份显存或内存。更微妙的是形状：无论编码器返回一维张量、二维 numpy 数组，还是一串张量组成的列表，`vectorise` 交给调用方的永远是 `List[List[float]]`。连"一句话"这种最天然的单项输入，拿到的都是外层多套一层的二维结构。

于是三个问题一起浮出来：缓存到底按什么键复用，为什么换设备会重新加载；一份形状各异的输出是怎么被压成同一种返回类型的；以及为什么空输出不是空列表而是一个异常。答案都在 `s2_inference.py` 这二百多行里，核心是三样东西：一个二元组缓存键、一个加载函数、一个输出归一函数。这一页就把这三样东西逐一拆开。

## 一句话职责

`vectorise(model_name, content, device, normalize_embeddings, **kwargs)` 用 `(model_name, device)` 二元组在模块级字典 `available_models` 里复用已加载编码器，未命中就经 `_load_model` 查注册表、取 loader、构造并调用 `load()`；随后把 `normalize` 与 `kwargs` 透传给编码器的 `encode()`，最后由 `_convert_vectorized_output` 把张量、数组、列表三种输出统一成二维浮点列表，零长度或不支持的嵌套类型分别抛 `ValueError` 与 `TypeError`。

## 机制是什么

### 两张并列的模块级对象：状态与注册表

`s2_inference.py` 顶部紧挨着两行：`available_models = dict()` 与 `MODEL_PROPERTIES = load_model_properties()`。前者是运行时状态——一个进程里已经加载好的编码器实例；后者是静态元数据——模型名到维度、分词上限、类型的映射，以及类型到 loader 类的映射。两者职责严格分开：注册表回答"这个模型该怎么构造"，缓存回答"这个模型是不是已经构造过了"。`vectorise` 每次调用都先碰缓存，只有在缓存未命中时才沿着注册表走一次加载路径。

### 缓存键是二元组，而且只含两个字段

`_create_model_cache_key(model_name, device)` 的函数体只有一句：拼出 `(model_name, device)` 然后返回。键是元组而不是拼出来的字符串，意味着设备名是键的一部分——`('random', 'cpu')` 与 `('random', 'cuda:0')` 是两个完全不同的键，各自对应一份实例。这一点直接解释了场景里的"换设备重新加载"：不是缓存失效，而是换了一把钥匙。

反过来，键里**没有** `normalize_embeddings`，没有 `**kwargs`，也没有任何分词长度或精度参数。归一化是调用 `encode` 时才传进去的运行时开关，因此同一个已加载实例可以被交替用"归一化"和"不归一化"调用，不必重新加载；这是有意的分工，而不是遗漏。

### 加载路径：两次查表，一次构造，一次 load

缓存未命中时调 `_load_model(model_name, device=device)`。它先 `get_model_properties(model_name)` 在 `MODEL_PROPERTIES['models']` 里查属性，再 `_get_model_loader(model_name)` 用属性里的 `type` 字段去 `MODEL_PROPERTIES['loaders']` 里查类——两次查找各自独立，任何一次落空都抛 `KeyError`。接着用 `model_properties.get('tokens', get_default_seq_length())` 取分词上限：注册表里 CLIP 那组属性没有 `tokens` 键，这里回落到默认值 128。最后把 `name`、`device`、`embedding_dim`（来自 `dimensions`）、`max_seq_length` 四个参数交给 loader 类构造对象，再调一次 `model.load()` 才算就绪。

值得注意的是，缓存里存的是"已经 `load()` 完的对象"，而不是"构造了一半的壳"。`_load_model` 把整条链走完才返回，`vectorise` 才写字典，所以并发场景下两个线程同时未命中会各自完整加载一次——字典读写没有锁，也没有"占位符"机制去重。

### 输出归一：先软检查，再按容器分三路

`_convert_vectorized_output` 的第一句是 `_check_output_type(output)`。这个函数被注释称作"为了速度而做的软检查"：如果传进来的已经是合法的二维浮点列表，直接原样返回，一点转换都不做。只有不合法时才往下走类型分派。转换完成后它再调一次 `_check_output_type`，两次都不过才抛最终的 `TypeError`。

### 它不解决什么

它不做模型版本校验，缓存键里没有任何版本号或权重时间戳；不做显存/内存回收，唯一的清理入口 `clear_loaded_models()` 是整表清空；不缓存编码结果，只缓存模型对象，同一句话查两次会编码两次；也不保证线程安全，`available_models` 是无锁的普通字典。此外它不负责把文本切成块——那是 `processing/text.py` 的事，查询侧先切块再取首段交给 `vectorise`。

## 数据结构长什么样

### available_models：键二元组、值是鸭子类型对象

```python
available_models = dict()
model_cache_key = (model_name, device)
if model_cache_key not in available_models:
    available_models[model_cache_key] = _load_model(model_name, device=device)
vectorised = available_models[model_cache_key].encode(content, normalize=normalize_embeddings, **kwargs)
```

字典的值没有类型约束。`vectorise` 只要求它有一个接受 `normalize` 与 `**kwargs` 的 `encode` 方法——这是鸭子类型：SBERT、HF_MODEL、CLIP、Random、TEST、SBERT_ONNX 中只有前几个继承 `Model` 基类，CLIP 与 SBERT_ONNX 是独立类，但只要 `encode` 签名兼容就能塞进同一个缓存。缓存键里的 `model_name` 是用户写的注册名（如 `hf/all-MiniLM-L6-v2`），不是属性字典里的真实 `name` 字段。

### _check_output_type 的四道判定

| 顺序 | 判定 | 不通过的结果 |
|---|---|---|
| 1 | `isinstance(output, list)` | 返回 `False`，进入转换分派 |
| 2 | `len(output) == 0` | 抛 `ValueError("received empty input")` |
| 3 | `isinstance(output[0], list)` | 返回 `False`，进入转换分派 |
| 4 | `len(output[0]) == 0` | 抛 `ValueError("received empty input")` |
| 5 | `isinstance(output[0][0], (float, int))` | 返回 `False`，进入转换分派 |

第 5 条注释写得很直白："a soft check for speed reasons"——它只看 `output[0][0]` 一个元素，不逐行扫。合法列表因此第一道就被原样放行；而像 `[['a']]` 这种首元素不是数字的列表会被判为不合法，随后在 `list` 分支里走 `TypeError`。注意两处 `ValueError` 都是**抛异常**，不是返回 `False`：空输出不会变成空列表返回给调用方。

### 三条转换路径与维度处理

| 输入容器 | 一维时怎么处理 | 转换函数 | 最终形状 |
|---|---|---|---|
| `FloatTensor` / `Tensor` | `output.ndim == 1` 时 `unsqueeze(0)` 补首维 | `_float_tensor_to_list`：`detach().to(device).tolist()` | 二维列表 |
| `ndarray` | `ndim == 1` 时 `output[np.newaxis, :]` 补首维 | `_nd_array_to_list`：`tolist()` | 二维列表 |
| `list` | 不补维；按 `output[0]` 的类型选整批转换 | 首元素张量→逐个张量转换；首元素数组→逐个数组转换；其它→`TypeError` | 二维列表 |

补首维这一步是"单句查询也拿到二维结果"的直接原因：编码器对单句往往吐出一维的 `dim` 长向量，归一化函数用 `unsqueeze(0)` 或 `np.newaxis` 把它抬成 `1 × dim`，`tolist()` 之后自然就是 `[[...]]`。而如果输入本来就是二维张量，`ndim == 1` 不成立，原形状经 `tolist()` 直接变成二维列表。

### 一个容易看漏的设备细节

`_float_tensor_to_list` 的签名是 `(output, device=get_default_device())`——默认设备是 `cpu`。它的实现是 `output.detach().to(device).tolist()`：`detach()` 先把张量从梯度图里摘出来，`to(device)` 再把它搬到指定设备，最后 `tolist()` 转成 Python 列表。也就是说，即便模型正跑在 `cuda:0` 上，默认调用仍会把结果张量搬回 CPU 再转列表。`ndarray` 那条路没有设备概念，直接 `tolist()`。

### 缓存值服从的 encode 契约

缓存值虽然不继承任何基类，却必须提供一个形状稳定的 `encode` 方法：`encode(content, normalize=..., **kwargs)`。表里有六个实现，各自返回的容器并不统一——SBERT 返回二维 `FloatTensor`，HF_MODEL 走 `forward` 返回张量，TEST 返回切片后的张量，CLIP 返回 `numpy()` 后的数组，Random 返回 `ndarray`，SBERT_ONNX 返回 `mean_pooling` 后的张量。正因为返回值容器五花八门，`_convert_vectorized_output` 的三路分派才不是多余的防御，而是这条链路的必要收敛点：管它底层吐什么，出口统一成二维列表。注册表里 `type` 字段决定的是"用哪个类构造"，而 `encode` 的鸭子契约决定的是"这个类能不能塞进缓存"，两者是分开的。

### 归一化开关落在哪一层

`normalize_embeddings` 这个布尔量在 `vectorise` 签名上有默认值 `get_default_normalization()`，也就是 `True`。它一路传到 `encode(normalize=...)`，真正做缩放的是各个编码器自己：SBERT 用 `nn.functional.normalize(..., p=2, dim=1)`，HF_MODEL 把 `self.model.normalize` 设成它再由 `forward` 决定，CLIP 在 `encode_text` / `encode_image` 里除以范数，Random 与 TEST 则忽略它。缓存里不存这个开关，意味着同一实例在不同请求里可以给出不同尺度的向量——内积检索要求建索引与查询时尺度一致，这份一致性靠调用方传同一个值来维持，`vectorise` 不代为记忆。

<figure class="wiki-viz" data-viz="marqo-vectorise-cache-flow" data-kind="flow-chart" data-title="缓存键未命中时的模型加载分叉：二元组键、两次查表与一次 encode"></figure>

## 怎么实现的

### 第一步：算缓存键，而不是拼缓存字符串

`vectorise` 做的第一件事是 `model_cache_key = _create_model_cache_key(model_name, device)`。键是 `(str, str)` 元组，比较与哈希都由 Python 元组直接提供，不需要自己处理分隔符冲突——模型名里哪怕带冒号或斜杠也不会和设备名黏在一起。设备字符串原样进键，`cpu` 与 `cuda:0` 是两个键；至于 `cuda` 与 `cuda:0` 是不是同一个设备，取决于调用方传进来的字符串是否一致，`vectorise` 自己不做归一。

### 第二步：命中判定决定要不要加载

`if model_cache_key not in available_models:` 成立时才调 `_load_model`，把返回值写进字典，同时打一条日志 `loaded {model_name} on device {device} with normalization={normalize_embeddings}`。这条日志里带了 normalization，但缓存键里没有——它是给人看的诊断信息，不参与复用判定。同一模型同一设备第二次调用不再打这条日志，这就是"第一次慢、后面快"的可观测证据。

### 第三步：_load_model 串起两次查表与一次构造

`_load_model` 先 `get_model_properties(model_name)`：模型名不在 `MODEL_PROPERTIES['models']` 就抛 `model_name=... not in allowed model names`。再 `_get_model_loader(model_name)`：先查到 `model_type`，类型不在 `loaders` 里再抛一条带 `model_type=...` 的 `KeyError`。两条错误信息把"模型名写错"和"注册表类型没接上"分开，排障时看消息就能定位。分词上限用 `get('tokens', get_default_seq_length())`，CLIP 组没有 `tokens` 就补 128。四个参数传给 loader 构造函数，紧接着一句 `model.load()`——这一步对 SBERT 是 `SentenceTransformer(...)`，对 Random 只是把 `self.model` 置 `None`，开销差别巨大，但 `vectorise` 一视同仁。

### 第四步：encode 只透传，不解释

拿到实例后，`vectorise` 调 `available_models[model_cache_key].encode(content, normalize=normalize_embeddings, **kwargs)`。这里 `normalize` 是显式关键字参数，`kwargs` 原样转发。编码器各有各的运气：SBERT 的 `encode` 用 `nn.functional.normalize(embeddings, p=2, dim=1)` 逐行缩放；CLIP 的 `encode` 接收 `infer` 与 `default`，靠 `_is_image` 决定走图像还是文本；TEST 直接忽略 `normalize`，返回前十六列；Random 的 `encode` 只认 `normalize` 这个名字但不缩放。`vectorise` 不校验这些差异——它假设所有 loader 都遵守同一份 `encode` 约定，这正是鸭子类型的代价。

### 第五步：软检查先放行已经合规的输出

编码结果进 `_convert_vectorized_output`。第一句 `_check_output_type(output)` 若返回 `True`，函数直接 `return output`，不碰它。多数 sentence-transformers 模型返回的就是二维张量，要走的是下面的分支；但自定义 loader 如果自己返回了 `List[List[float]]`，这条快路径能省掉整轮转换。反之，空列表在这一步就抛 `ValueError`，根本到不了类型分派。

### 第六步：按容器类型分三路补维与转换

张量分支先看 `ndim`：一维就 `unsqueeze(0)`，再交给 `_float_tensor_to_list` 做 `detach().to(device).tolist()`。数组分支同样先看 `ndim`，一维就 `output[np.newaxis, :]`，再 `_nd_array_to_list`。列表分支不补维，而是按 `output[0]` 的类型整批处理：首元素是 `FloatTensor` 就把每个元素走 `_float_tensor_to_list`，是 `ndarray` 就走 `_nd_array_to_list`，否则抛 `unsupported nested list with elements of type ...`。整个 `else` 分支（既不是张量、也不是数组、也不是列表）抛 `unsupported output type of ...`——自定义模型返回元组就会落在这里。

### 第七步：fp16 与二次校验收尾

如果 `fp16` 为真，转换后的列表会再过一遍 `np.array(output).astype(np.float16).tolist()`。注意 `vectorise` 调用 `_convert_vectorized_output` 时没有传 `fp16`，所以用公开入口走不到这一支——它是留给直接调归一函数的内部路径的。最后再调一次 `_check_output_type`，通过就返回；不通过就抛 `unable to convert input of type ... to a list of lists of floats`。两道检查夹着一次转换，构成"要么原样、要么转成合法二维列表、要么明确报错"的三种结局。

<figure class="wiki-viz" data-viz="marqo-vectorise-output-state" data-kind="state-diff" data-title="一维张量补成 1×N 前后的形状差异与空输入抛错位置"></figure>

## 一次操作里数据怎么变

拿一句中文查询和 `random` 模型（维度 384、设备 `cpu`、归一化打开）走一遍，只看每一步的类型与形状：

| 步 | 位置 | 数据形态 | 关键动作 |
|---|---|---|---|
| 1 | `vectorise` 入口 | `content = "一只坐在沙发上的猫"`（单个 `str`） | 算出键 `('random', 'cpu')` |
| 2 | 缓存判定 | 字典里还没有这个键 | `_load_model` → 查表 → `Random.load()` 把 `self.model` 置 `None` |
| 3 | 写缓存 | `available_models[('random', 'cpu')] = <Random 实例>` | 之后同键调用直接复用 |
| 4 | `encode` | 编码器内部 `isinstance(sentence, str)` 成立 | `Random` 自己包成 `[sentence]`，用句子哈希当种子，`np.random.rand(1, 384)` |
| 5 | 编码返回 | `ndarray`，形状 `(1, 384)` | 已是二维，`ndim == 1` 不成立，不补维 |
| 6 | `_check_output_type` | 不是 `list` → `False` | 进入转换分派 |
| 7 | 数组分支 | `output.tolist()` | 变成 `[[0.12, ...]]`，长度 384 |
| 8 | 二次检查 | `output[0][0]` 是 `float` → `True` | 原样返回 `List[List[float]]` |

如果换成单句 SBERT 查询，第 5 步会是一维 `FloatTensor` 形状 `(384,)`，第 6 步走张量分支时被 `unsqueeze(0)` 抬成 `(1, 384)`，再 `detach().to('cpu').tolist()`——第 7、8 步完全一致。两条路径在"补首维"上花的心思不同，但在 `vectorise` 的出口处汇合成同一个形状契约。这也解释了为什么写入侧传入一批句子和查询侧传一句话，下游 `_vector_text_search` 都能按同样方式取第一行。

还有一处不对称值得记：缓存键里不含 `normalize_embeddings`。所以第 4 步如果换成 `normalize_embeddings=False`，实例还是同一个 `Random`，只是 `encode` 收到的 `normalize` 不同——Random 的 `encode` 虽然有这个参数却不做缩放，结果一样；换成 SBERT 则结果尺度会变，但不会触发重新加载。

把写入侧也放进来对照，差异更清楚。`add_documents` 在第 242 行调 `vectorise` 时，传的是 `content=content_chunks`（一整批切块文本）、`device=config.indexing_device`、`normalize_embeddings=index_info.neural_settings[...]['normalize_embeddings']`。也就是说，一批 N 个块会被编码器一次编码成 N 行，返回 `N × dim` 的二维列表；而查询侧第 516 行传的是单句（已切块取首段）、`device=config.search_device`，然后在返回值后紧接一个 `[0]` 取第一行。两侧用的是同一个 `vectorise`、同一套输出归一、同一个形状契约——区别只在"输入是批量还是单句"以及"用哪个设备"。形状契约的价值正在于此：查询侧可以放心地对返回值取 `[0]`，因为它确定那一定是个二维列表，哪怕编码器内部对单句走的是一维补维路径。

如果同一个索引建索引时用 `indexing_device='cuda:0'`、查询时用 `search_device='cpu'`，那么两份不同实例会分别出现在缓存的两个键下。它们的权重数值相同（同一模型名加载两次），但因设备不同而是两份独立对象；归一化尺度是否一致则取决于两侧传进来的布尔量——配置里这两个设备是独立字段，用户可以给不同值，而 `_meta.neural_settings` 里的归一化开关是同一个。换句话说，设备可以不同、归一化开关通常相同，而 `vectorise` 只负责前者的缓存隔离，后者由调用方保证。

<figure class="wiki-viz" data-viz="marqo-vectorise-container-matrix" data-kind="matrix-grid" data-title="张量、数组、列表与元组四类输出在归一函数里的分支矩阵"></figure>

## 关键取舍

**缓存键含设备、不含归一化。** 把 `device` 放进键，换来的是"同一模型在 CPU 与 GPU 上各有一份随时可用的实例"，代价是切换设备要重新加载一次，而且旧实例不会被淘汰。把 `normalize_embeddings` 排除在键外，换来的是同一实例可以按请求切换归一化开关，代价是缓存里看不出这份模型"曾经被怎么调用过"，只有日志能追溯。

**软检查换速度。** `_check_output_type` 只看第一个元素，避免了逐行遍历的开销；代价是像 `[[1.0, 'x']]` 这种"首元素合规、后续有脏值"的列表会被当成合法结果直接返回。对一个内部函数来说这是合理的性能取舍——编码器输出通常整批同类型，不会夹杂脏值——但调用方不能指望它做深度校验。

**鸭子类型而非基类约束。** 缓存值只要求有 `encode`，所以 CLIP 与 SBERT_ONNX 不必继承 `Model` 也能挂进同一条路径。代价是签名不兼容只能在运行时暴露：TEST 的 `encode` 不接 `normalize` 命名参数却因为写了 `**kwargs` 而静默吞掉它，行为差异不会被类型系统拦住。

**全清而非逐模型淘汰。** `clear_loaded_models()` 只有一行 `available_models.clear()`，实现极简；代价是没有引用计数、没有空闲超时、没有单模型卸载，加载过的实例会一直待到进程结束或整表清空。

## 边界与常见误解

- **以为缓存键里带着归一化开关。** 没有。`_create_model_cache_key` 只拼 `(model_name, device)`，`normalize_embeddings` 是 `encode` 的运行时参数；同一实例可以被不同归一化设置反复调用，日志里那句 `with normalization=...` 只是给人看的。
- **以为换个设备只是换张量搬运的目标。** 不是。设备进键，换设备就是换缓存条目，会完整走一遍查表、构造、`load()`。`cpu` 与 `cuda:0` 两份实例同时存在，内存或显存按两份算。
- **以为空输出会变成空列表返回。** 恰恰相反：`_check_output_type` 两处零长度检查都抛 `ValueError("received empty input")`，调用方拿不到空列表。
- **以为列表里装什么都能转换。** 不能。`list` 分支只按首元素类型分流 `FloatTensor` 与 `ndarray`，其它类型抛 `unsupported nested list`；整个返回值若是元组，则落到最外层 `else` 抛 `unsupported output type`。
- **以为张量转换是在模型所在设备上做的。** `_float_tensor_to_list` 的默认 `device` 是 `cpu`，所以它先 `detach()` 再 `to('cpu')` 再 `tolist()`；模型跑在 GPU 上也不改变这一步的默认行为。
- **以为 `clear_loaded_models()` 会重置注册表。** 不会。它只清 `available_models`，`MODEL_PROPERTIES` 是模块加载时构造好的静态表，清完缓存下一次调用仍能从注册表重新加载。
- **以为二维检查会逐行验证。** 不会。`_check_output_type` 只看 `output[0][0]`，注释明确说这是为速度做的软检查；深度合法性不在这层保证。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/s2_inference/s2_inference.py` | `vectorise` | 入口：算键、命中复用、编码、归一 |
| `src/marqo/s2_inference/s2_inference.py` | `_create_model_cache_key` | 拼出 `(model_name, device)` 二元组 |
| `src/marqo/s2_inference/s2_inference.py` | `available_models` | 模块级模型实例缓存 |
| `src/marqo/s2_inference/s2_inference.py` | `_load_model` | 两次查表、取分词上限、构造并 `load()` |
| `src/marqo/s2_inference/s2_inference.py` | `_convert_vectorized_output` | 张量/数组/列表三路归一为二维列表 |
| `src/marqo/s2_inference/s2_inference.py` | `_check_output_type` | 软检查，零长度抛 `ValueError` |
| `src/marqo/s2_inference/s2_inference.py` | `clear_loaded_models` | 唯一的整表清空入口 |
| `src/marqo/s2_inference/configs.py` | `get_default_device` / `get_default_normalization` / `get_default_seq_length` | cpu、True、128 三个默认值 |
| `src/marqo/s2_inference/types.py` | `FloatTensor` / `Tensor` / `ndarray` | 三条转换路径的类型来源 |
| `src/marqo/s2_inference/model_registry.py` | `load_model_properties` | 构造静态的 `MODEL_PROPERTIES` |
| `src/marqo/s2_inference/sbert_utils.py` | `Model` / `SBERT` | `load`、`encode` 约定与归一化实现 |
| `src/marqo/neural_search/neural_search.py` | `search_device` / `indexing_device` | 查询侧与写入侧传给 `vectorise` 的设备 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)：`s2_inference.py` 的 `vectorise` 与输出归一函数，本页所有符号的出处。
- [sentence-transformers 文档](https://www.sbert.net/docs/package_reference/SentenceTransformer.html)：SBERT `encode` 的 `normalize_embeddings` 与 `convert_to_tensor` 语义。
- [PyTorch 文档：Tensor.tolist](https://pytorch.org/docs/stable/generated/torch.Tensor.tolist.html)：张量到 Python 列表的转换与设备搬运约定。

## 与主核 / AI 的关系

主核里没有"按模型名缓存编码器实例"这层，但有几个同构点值得对照。**其一，缓存键要显式。** `(model_name, device)` 把影响复用语义的维度写进键，而把不影响复用语义的归一化开关留在调用参数里——这条边界划分与数据库里"缓存键必须覆盖所有影响结果的参数"是同一个道理，漏一个字段就会拿到错结果。**其二，形状契约要收敛在一处。** 三种容器在 `_convert_vectorized_output` 汇合成二维列表，下游不必知道编码器底层是什么；主核的执行器也应把多种存储表示归一成一种输出形态。**其三，软检查要写明代价。** 这里只看首元素换速度，代价写进注释；换成 agent 生成的代码，这种"有意不严格"的地方必须显式声明，否则调用方会误以为是深度校验。**其四，缓存的一致性语义要可回答。** 这份缓存只保证"同键复用实例"，不保证线程去重、不保证设备切换时回收旧实例——把"不保证什么"和"保证什么"一起写清楚，才不会让上层误用。
