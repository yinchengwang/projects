---
project: marqo
feature: random-hash-seed
title: Random 哈希种子模型
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/s2_inference/random_utils.py
    symbols: [Random, sentence_to_hash, _get_sentence_hash, _get_sentences_hash, encode, load]
  - path: src/marqo/s2_inference/model_registry.py
    symbols: [_get_random_properties, _get_model_load_mappings, load_model_properties]
  - path: src/marqo/s2_inference/s2_inference.py
    symbols: [vectorise, _load_model, _create_model_cache_key, _convert_vectorized_output]
  - path: src/marqo/s2_inference/sbert_utils.py
    symbols: [Model]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [vectorise, indexing_device, search_device]
---

# Random 哈希种子模型

## 先讲个场景

压测一条检索链路时，你不想等模型下载几百兆权重，也不想让召回质量干扰链路测试——你只想确认「切块 → 向量化 → 写 OpenSearch → nested knn → 结果合并」这条管子里每一节都通。Marqo 为此准备了一组 `random/` 模型名：`random`、`random/small`、`random/medium`、`random/large`。用户拿它们建索引，写入端照常调 `vectorise`，查询端照常发 msearch，整条调用链一个分支都不用改。

变的只是向量从哪来。选了 `random/`，`vectorise` 缓存里放的是一个 `Random` 实例，它的 `load()` 不做任何下载，只把 `self.model` 置成 `None`。真正产出向量的是 `encode`：它把输入句子经 SHA-256 取一个十六进制摘要，转成整数后对 `10**8` 取模当随机种子，再让 NumPy 的 `np.random.seed` 接收这个种子，最后用 `np.random.rand` 生成指定维度的二维数组。同一句话永远得到同一条向量，换一句话整条向量都变。

这条性质有两面。好的一面是链路可重复：同一批文档两次写入得到相同向量，相同查询两次得到相同结果，便于断言管道行为、对齐维度、排查 JSONL 排布。坏的一面是它完全没有语义：两条意思相近的句子会被哈希成两个毫不相干的种子，产出两条互不相关的向量，内积分数没有任何解释力。所以这个模型只适合打通链路与压力测试，绝不能拿来验证召回质量。这一页就把它从注册表条目、种子算法、单句与多句两条分支，一路讲到出口的形状归一，并把「哪些参数看着生效其实没生效」讲清楚。

## 一句话职责

`Random` 是一个不加载任何权重的测试用编码器：以句子文本的 SHA-256 摘要对 `10**8` 取模为随机种子，用 NumPy 生成二维随机向量；单句用自身哈希、多句用各句哈希的均值，输出形状交给 `vectorise` 的 `_convert_vectorized_output` 统一收口，`normalize` 参数虽在签名里却不做缩放。

## 机制是什么

### 一个不加载权重的编码器

`Random` 定义在 `random_utils.py`，继承 `Model` 基类。它的 `__init__` 只是把参数原样交给 `super().__init__`，没有增加任何自有字段。全部特殊之处集中在两个方法上：`load()` 只有一句 `self.model = None`，不构造模型对象、不读磁盘、不发网络请求；`encode()` 不走任何推理框架，只调用标准库 `hashlib` 与 `numpy`。换句话说，这个「模型」里没有任何可学习的参数，向量完全由随机状态决定，而随机状态又完全由输入文本决定。

模块开头的注释写得很直白：`implements a 'model' that returns a random vector, irrespective of input. does not require a model and is completely random / used for testing purposes`。这段注释是理解它的钥匙——它不是「轻量版语义模型」，而是「披着编码器接口的确定性随机数发生器」。

### 种子从哪来：SHA-256 取模一亿

`sentence_to_hash(sentence)` 是种子算法的全部：`hashlib.sha256(sentence.encode('utf-8'))` 得到摘要对象，`.hexdigest()` 转成 64 位十六进制字符串，`int(..., 16)` 转成大整数，最后 `% 10**8` 把范围压到 0 到 99999999。取模这一步有两个实际作用：一是把数值收进 `np.random.seed` 能接受的 32 位无符号整数区间；二是让种子看起来「短一点」，便于日志与断言里阅读。

`Random._get_sentence_hash` 是一个静态方法，直接转发到 `sentence_to_hash`。这个转发层本身不做加工，却给多句分支提供了一个可复用的钩子——`_get_sentences_hash` 循环里调的是 `self._get_sentence_hash(sentence)`，而不是直接调模块函数。若有人将来想改单句的种子口径，只需替换这一个方法，多句分支自动跟着变。

### 为什么要固定种子而不是真随机

如果每次调用都用系统时间或纯随机数播种，同一句查询两次会得到两条不同的向量，nested knn 的分数每次都变，链路测试将无法写断言。`Random` 选择「文本决定种子」换来了逐字可复现：只要输入字符串完全一致，字节序列一致，SHA-256 摘要一致，种子一致，NumPy 随机序列一致。代价是它把「随机」与「语义」混在一起——哈希是雪崩式的，输入改一个字，摘要几乎全变，种子随之跳到另一个值，生成的向量与原来毫无关系。这正是它不适合做语义检索的原因，也正是它适合做「这条管子通不通」测试的原因。

### normalize 参数被接住但不生效

`encode(self, sentence, normalize=True, **kwargs)` 在签名里明写了 `normalize`，但函数体从头到尾没有读它。也就是说 `vectorise` 把索引配置的 `normalize_embeddings` 布尔量透传下来后，`Random` 既不按 L2 缩放，也不报错。向量保持 `np.random.rand` 的原始量级——每个分量在 0 到 1 之间，整条向量的范数远大于 1，与 SBERT/CLIP 那几家单位化的向量不在同一尺度。用 `random/` 建的内积索引因此不能与生产编码器混谈分数口径，它只验证「能写进去、能查出来」。

### 它不解决什么

它不下载、不缓存权重，`available_models` 里缓存的只是 `Random` 实例本身；不校验归一化一致性；不做维度自适应——维度完全来自注册表，`embedding_dimension` 为 `None` 或 0 时直接抛 `ValueError`；不处理空列表，空句子列表会抛另一条 `ValueError`；不负责把 ndarray 变成列表，那是 `vectorise` 末尾 `_convert_vectorized_output` 的职责。它也不参与多模态判定：`CLIP` 那套 `_is_image` 分叉与它无关，`random/` 永远只把输入当成文本字符串哈希。

<figure class="wiki-viz" data-viz="marqo-random-hash-seed-steps" data-kind="step-machine" data-title="句子到哈希到取模再到设种子的推进"></figure>

## 数据结构长什么样

### 注册表里四条 random 记录

`_get_random_properties()` 返回一张字典，含四个键：`random`、`random/large`、`random/small`、`random/medium`。每条记录五段信息：`name` 与键同名，`dimensions` 分别是 384、768、32、128，`tokens` 统一为 128，`type` 统一为 `random`，`notes` 为空串。`load_model_properties()` 把六组属性字典按 clip → sbert → test → sbert_onnx → random → hf 的顺序 `update` 合并，`_get_model_load_mappings()` 再把字符串 `random` 绑到 `Random` 类。两条查找是分开的：属性表给维度与分词上限，loader 表给实现类。

这组维度跨度（32 到 768）是刻意留的测试梯度：想让 bulk 请求体小一点就用 `random/small`，想和 768 维生产索引对齐就用 `random/large`。但要注意 `tokens` 字段在这里只是登记表里的一个数字——`Random` 既不 tokenize 也不截断，`_load_model` 把它当 `max_seq_length` 传进构造器后，实例只是存着这个字段，`encode` 从不读它。

### Model 基类提供的五个字段

`Random` 复用了 `sbert_utils.Model` 的全部状态，构造完一个实例后身上有六个字段：`model_name`、`device`、`model`、`embedding_dimension`、`batch_size`、`max_seq_length`。`_load_model` 调用 `loader(model_properties['name'], device=device, embedding_dim=model_properties['dimensions'], max_seq_length=max_sequence_length)`，所以 `Random.embedding_dimension` 拿到的是注册表里的维度，`max_seq_length` 拿到的是 `tokens`（缺失时回落到配置默认 128），`batch_size` 保持基类默认的 2048 但同样不被使用。唯一被主动改写的字段是 `model`——`load()` 把它设为 `None`，表达「没有权重对象」这一点。

### 单句与多句在种子算法上的差别

| 输入形态 | 种子来源 | 生成语句 | 输出形状 |
|---|---|---|---|
| 单个 `str` | `_get_sentence_hash(sentence)`，即该句自身哈希 | `np.random.rand(1, embedding_dimension)` | `(1, dim)` |
| `List[str]` 且非空 | `_get_sentences_hash(sentences)`，各句哈希累加后整除句数 | `np.random.rand(len(sentence), embedding_dimension)` | `(N, dim)` |
| `List[str]` 且为空 | 不计算种子 | 先抛 `ValueError('recevied empty sentence')` | 无 |

多句的均值种子用整数地板除：`hashes // (i + 1)`，其中 `i` 是 `enumerate` 循环结束时的最后一个下标，也就是句数减一。所以 N 句的总哈希被整除以 N，得到一个落在 `0..(N-1)*10**8 // N` 区间的种子。这意味着一批句子的向量会「一起变」——任何一句改动，均值种子就变，整批向量全部重新生成，而不是只变那一句对应的行。

<figure class="wiki-viz" data-viz="marqo-random-hash-seed-matrix" data-kind="matrix-grid" data-title="单句与多句在种子算法与输出形状上的对应矩阵"></figure>

### 缓存键与随机状态

`vectorise` 的缓存键是二元组 `(model_name, device)`，由 `_create_model_cache_key` 生成。对于 `random/`，键里既没有 `normalize_embeddings`，也没有任何随机种子——种子是每次 `encode` 时由当前输入重算的，不放在实例字段里。这带来两个结果：其一，翻转归一化开关不会触发重新加载，因为缓存键没变；其二，换设备（`cpu` 到 `cuda`）会加载一个新的 `Random` 实例，但由于算法只用 NumPy 的全局随机状态、且每次都先 `np.random.seed`，两份实例对同一句话仍产出相同向量——设备差异在这个模型上没有意义。还有一点值得记下：`available_models` 里存的是实例本身而不是向量结果，所以缓存命中只省掉构造与 `load()` 这一步，`encode` 里的哈希与 `np.random.rand` 每次都会重跑；对这个零权重模型来说，缓存带来的收益其实很小，它主要是为了让所有编码器走同一条调用路径。

## 怎么实现的

### 第一步：注册表把 random/ 绑到 Random 类

用户写 `model="random/small"` 建索引，`create_vector_index` 会从 `_meta.neural_settings` 读模型名，但真正决定「用哪个类」的是 `s2_inference` 这一层。`get_model_properties('random/small')` 在 `MODEL_PROPERTIES['models']` 里查到 `name='random/small'`、`dimensions=32`、`tokens=128`、`type='random'`；`_get_model_loader` 先取 `type`，再到 `loaders` 里查到 `Random`。这两次查找缺一不可：名字不在 models 里抛 `KeyError`，type 不在 loaders 里也抛 `KeyError`。

### 第二步：加载器构造实例并注入维度

`_load_model` 用 `model_properties.get('tokens', get_default_seq_length())` 取分词上限，然后一句 `Random(name, device=device, embedding_dim=32, max_seq_length=128)` 构造对象，紧接着调 `model.load()`。这里的 `load` 只是把 `self.model` 置 `None`，因此整个「加载」阶段没有任何耗时操作。与 SBERT 需要构造 `SentenceTransformer`、ONNX 需要导出文件相比，Random 的首次加载几乎零成本——这是它适合压测的第二个原因。

### 第三步：vectorise 用 (model_name, device) 复用实例

`vectorise(model_name, content, device, normalize_embeddings)` 先算缓存键，未命中时调 `_load_model` 存进 `available_models`，命中则直接复用。随后它只做一件事：`available_models[key].encode(content, normalize=normalize_embeddings, **kwargs)`。对 Random 来说，这句调用传进去的 `normalize` 被函数签名接住后丢弃，`**kwargs` 也一律不读。缓存的是实例，不是结果——同一实例对不同句子会重新算种子、重新生成向量。

### 第四步：单句分支——哈希播种生成一行

`encode` 先看 `embedding_dimension` 是否为空或零，不满足就抛 `ValueError('invalid embedding dimension size. check the model registry is correct')`。然后 `isinstance(sentence, str)` 判真时走单句分支：`seed = self._get_sentence_hash(sentence)`，即 `sentence_to_hash` 的转发结果；`np.random.seed(seed)` 设置全局随机状态；`np.random.rand(1, self.embedding_dimension)` 生成一行 N 列的 ndarray。注意这里写的是全局 `np.random.seed`，而不是某个局部随机状态对象的实例——同一进程里别的 NumPy 随机调用会被这次播种影响，这是实现细节，不是可配置的接口。

### 第五步：多句分支——平均种子生成一批

输入不是字符串时进入列表分支：先 `len(sentence) == 0` 抛 `ValueError('recevied empty sentence')`（源码里的 `recevied` 是原始拼写，断言错误文案时要照这个拼）；再 `seed = self._get_sentences_hash(sentence)` 求平均种子，`np.random.seed(seed)` 后 `np.random.rand(len(sentence), self.embedding_dimension)` 一次生成 N 行。这里没有逐句循环播种，整批共享一个种子、一次生成，所以行与行之间的随机序列是连续的一段，而不是各自独立重启。

### 第六步：出口把 ndarray 收成二维列表

`Random.encode` 返回的是二维 ndarray，形状已经是 `(行数, 维度)`。`vectorise` 末尾的 `_convert_vectorized_output` 先跑 `_check_output_type`：ndarray 不是 list，返回 False；随后 `isinstance(output, ndarray)` 命中，`output.ndim == 2` 不触发补维，直接走 `_nd_array_to_list` 调 `.tolist()`，得到 `List[List[float]]`。这条路径没有张量分支、没有嵌套列表分支，是四类编码器出口里最简单的一条。

### 第七步：查询侧同样走单句分支

写入侧传 N 个块得到 N 行向量，查询侧 `_vector_text_search` 先把查询文本切块取首段，再传给同一个 `vectorise`，得到一行向量后取 `[0]`。两条路在 `Random` 这里都落到 `encode` 的单句分支，输出形状天然对称。这也是为什么用它压测能覆盖「写入与查询预处理对称」这条约束——虽然向量没有语义，但形状、维度、JSONL 排布、nested knn 查询体都按真实编码器走了一遍。

<figure class="wiki-viz" data-viz="marqo-random-hash-seed-state" data-kind="state-diff" data-title="同一句两次编码与不同句编码的向量差异"></figure>

## 一次操作里数据怎么变

以 `random/small`（维度 32）为例，看同一句话 `"一只坐在沙发上的猫"` 两次编码、以及换一句话 `"a cat on a sofa"` 后的中间形态：

| 步 | 句子一（第一次） | 句子一（第二次） | 句子二 |
|---|---|---|---|
| UTF-8 编码 | 同一字节序列 | 同一字节序列 | 不同字节序列 |
| SHA-256 十六进制摘要 | 相同 64 位串 | 相同 64 位串 | 完全不同 |
| 转整数后对 `10**8` 取模 | 种子 S1 | 种子 S1 | 种子 S2 |
| `np.random.seed` | 设为 S1 | 重设 S1 | 设为 S2 |
| `np.random.rand` | `(1, 32)` 数组 A | 数组 A 逐元素相等 | `(1, 32)` 数组 B，与 A 无关 |
| `_convert_vectorized_output` | `[[...32 个 float...]]` | 与第一次列表完全相同 | 另一份 32 维列表 |

关键在「设种子」这一步是覆盖式写入：第二次编码会重新 `np.random.seed(S1)`，把随机状态拨回起点，所以 `np.random.rand` 从头生成同一段序列，两次结果逐元素相等。换句子则 S2 与 S1 在数值上没有相关性，数组 B 与 A 之间也不存在任何语义距离关系——内积算出来只是一个随机量，不能读作相似度。

把输入从单句换成两句列表 `["猫", "沙发"]`，种子变成两句哈希之和整除 2，`np.random.rand(2, 32)` 一次产出两行。若把其中一句改成 `"小狗"`，均值种子变化，两行都会变。这个「牵一发动全身」的性质在测试里既是优点（能确认整条批处理链路被触发）也是陷阱（不能拿它断言「只改了一行」）。

一起看归一化开关的影响：把 `normalize_embeddings` 从 `True` 翻到 `False`，`vectorise` 传给 `encode` 的 `normalize` 值变了，但 `Random` 不读它，输出向量一字不差。这一点与 SBERT/HF 那两家形成鲜明对照——后两家会因此跳过或执行 L2 缩放。也因此，用 `random/` 的索引无法暴露「建索引与查询归一化口径不一致」这类问题；要测那类问题必须用生产编码器。

从整条管道看，Random 参与的写入与查询在数据形态上依然完整：写入侧逐字段切块后，每块经这一模型得到一行定长向量，写进 `__vector_<字段>` 对应的 nested 结构；查询侧一句文本走单句分支得到一行向量，发 msearch 后按最高块分归并。向量本身无语义，但分块数、维度、JSONL 行数这些结构量都是真的——压测真正验证的是这些结构约束，而不是召回相关度。

## 关键取舍

**确定性优先于随机性。** 名字叫 Random，实际是「文本哈希播种的确定性随机」。`np.random.seed` 每次覆盖写入，保证同句同向量；牺牲的是跨句子的统计独立性——相邻两句的哈希在数值上独立，但语义上毫无关系。这个取舍让链路测试可写断言，同时明确排除了召回质量验证。

**注册表给维度，算法不管语义。** 四条 random 记录提供 32/128/384/768 四档维度，方便对齐不同生产索引的 `knn_vector` 映射；`Random` 只把维度当 `np.random.rand` 的列数，从不检查它是否与底层语义模型匹配。好处是接新维度只改注册表一行，代价是用户选错维度也能跑通，不会得到任何警告。

**零权重、零加载成本。** `load()` 只置 `None`，首调没有下载与导出开销，适合压测反复启停。代价是这个「模型」没有可迁移的知识，换设备、换归一化开关都不改变输出，测试中观察到的行为不能外推到生产编码器。

**形状归一外包。** `Random` 只保证返回二维 ndarray，把列表化交给 `vectorise` 的 `_convert_vectorized_output`。这让新编码器只需守一条「返回张量/数组/列表」的鸭子契约；代价是单独使用 `Random.encode` 时拿到的是 ndarray，而非 `vectorise` 出口的 `List[List[float]]`。

## 边界与常见误解

- **以为 `random/` 会下载一个小模型。** 不会。`Random.load()` 只有 `self.model = None`，全程只用 `hashlib` 与 `numpy`，没有权重文件、没有网络请求。
- **以为 `normalize=True` 会把向量单位化。** 不会。`encode` 签名里接了 `normalize` 却根本不读，输出保持 `np.random.rand` 的原始 0～1 量级，与 SBERT/CLIP/ONNX 那几家的单位向量不可比。
- **以为 `tokens=128` 会截断输入文本。** 不会。`tokens` 被 `_load_model` 当 `max_seq_length` 传进构造器后只是存进 `max_seq_length` 字段，`Random.encode` 从不读它，也不做 tokenize。
- **以为两条语义相近的句子会得到相近向量。** 恰恰相反。SHA-256 是雪崩式的，改一个字种子就跳到另一个值，向量之间无语义关系；它验证链路，不验证召回。
- **以为多句分支逐句独立播种。** 不是。`_get_sentences_hash` 把所有句子哈希累加后整除句数，整批共用一个种子，一次 `np.random.rand(N, dim)` 生成；改任何一句，整批都变。
- **以为空列表会返回空列表。** 不会。`encode` 在列表分支开头就对 `len(sentence) == 0` 抛 `ValueError('recevied empty sentence')`，错误文案里的 `recevied` 是源码原始拼写。
- **以为换设备会换向量。** 不会。种子只由文本决定，算法只用 NumPy 全局随机状态；`cpu` 与 `cuda` 两份实例对同一句产出相同向量，缓存键里的 device 在这里没有实际影响。
- **以为全局随机状态不会被污染。** `np.random.seed` 设的是全局状态，同进程里其他 NumPy 随机调用会受它影响；这是实现细节，调用方若依赖其他随机逻辑需注意。
- **以为 `dimensions` 为 0 会生成空向量。** 源码先拦：`embedding_dimension` 为 `None` 或 0 就抛 `ValueError('invalid embedding dimension size. check the model registry is correct')`，不会走到生成步。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/s2_inference/random_utils.py` | `sentence_to_hash` | SHA-256 摘要转整数后对 `10**8` 取模得种子 |
| `src/marqo/s2_inference/random_utils.py` | `_get_sentence_hash` / `_get_sentences_hash` | 单句转发、多句求均值种子的两个钩子 |
| `src/marqo/s2_inference/random_utils.py` | `Random` | 继承 `Model` 的测试编码器，`load` 不加载权重 |
| `src/marqo/s2_inference/random_utils.py` | `encode` | 单句/多句两条分支，`np.random.seed` 后 `np.random.rand` |
| `src/marqo/s2_inference/model_registry.py` | `_get_random_properties` | 四条 random 模型名与维度/tokens/type |
| `src/marqo/s2_inference/model_registry.py` | `_get_model_load_mappings` | 把 `random` 绑到 `Random` 类 |
| `src/marqo/s2_inference/s2_inference.py` | `_load_model` / `vectorise` | 构造实例、缓存复用、出口形状归一 |
| `src/marqo/s2_inference/sbert_utils.py` | `Model` | 提供五个基础字段与 `load`/`encode` 接口形状 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)：`s2_inference/random_utils.py` 与本页所有符号的出处，以磁盘快照为准。
- [NumPy 随机模块文档](https://numpy.org/doc/stable/reference/random/index.html)：`np.random.seed` 与 `np.random.rand` 的全局状态与取值区间语义。
- [Python hashlib 文档](https://docs.python.org/3/library/hashlib.html)：`sha256` 与 `hexdigest` 的行为说明。

## 与主核 / AI 的关系

主核里没有「测试用伪编码器」这一层，但 `Random` 对 agent 系统有两点直接启示。**其一，链路可测性要靠可复现的桩件。** 用文本哈希播种而不是真随机，让整条写入—检索管道能写确定性断言；agent 的集成测试也应准备这类零依赖、逐字可复现的桩后端。**其二，桩件的边界必须显式声明。** `Random` 忽略归一化、忽略 `tokens`、输出无语义——如果把这些当成真实能力外推，就会得出错误结论；同理，agent 用 mock 跑通的结果必须标注「不代表生产行为」。把「不保证什么」写进文档与测试名，比写进注释更可靠。
