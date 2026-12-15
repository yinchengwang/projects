---
project: marqo
feature: encoder-family
title: 编码器家族：CLIP、SBERT 与 HF 的 encode 与归一化
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/s2_inference/sbert_utils.py
    symbols: [Model, SBERT, TEST, SentenceTransformer, normalize_embeddings, convert_to_tensor]
  - path: src/marqo/s2_inference/hf_utils.py
    symbols: [HF_MODEL, AutoModelForSentenceEmbedding, mean_pooling, cls_pooling, AutoTokenizer]
  - path: src/marqo/s2_inference/clip_utils.py
    symbols: [CLIP, _is_image, encode_image, encode_text, get_allowed_image_types, format_and_load_CLIP_image]
  - path: src/marqo/s2_inference/random_utils.py
    symbols: [Random, sentence_to_hash]
  - path: src/marqo/s2_inference/model_registry.py
    symbols: [_get_model_load_mappings, load_model_properties]
  - path: src/marqo/s2_inference/s2_inference.py
    symbols: [vectorise, _convert_vectorized_output]
---

# 编码器家族：CLIP、SBERT 与 HF 的 encode 与归一化

## 先讲个场景

同一个索引里，用户可以写三个模型名：`sentence-transformers/all-MiniLM-L6-v2`、`hf/all-MiniLM-L6-v2`、`ViT-B/32`。前两个指向的底层权重其实是同一份 `sentence-transformers/all-MiniLM-L6-v1` 系列的 Sentence Transformer，但走的是两条完全不同的加载路径——前者交给 `SBERT` 类，后者交给 `HF_MODEL` 类；第三个则交给 `CLIP`，它能同时编码文本和图片。用户感受不到差别：三次 `vectorise` 调用都返回 `List[List[float]]`，都能写进同一个 `knn_vector` 字段。

更值得琢磨的是归一化。SBERT 的 `encode` 默认 `normalize=True`，内部用 `nn.functional.normalize(..., p=2, dim=1)` 把每行缩成单位向量；CLIP 走的是 `outputs /= outputs.norm(dim=-1, keepdim=True)`；HF 则把 `self.model.normalize` 设成布尔量，由 `AutoModelForSentenceEmbedding.forward` 决定要不要缩放。三条路写在不同文件里，用的是三套写法，却在做同一件事。而建索引时写进 `_meta.neural_settings` 的 `normalize_embeddings` 布尔量，查询时被原样传给 `vectorise`，再透传到这些 `encode`——一旦建索引与查询用了不同的值，内积检索的分数口径就对不上了。

于是三个问题浮出来：这些编码器到底共享了什么、各自独立实现了什么；为什么 CLIP 与 SBERT_ONNX 不继承 `Model` 基类却照样能被 `vectorise` 调用；以及归一化开关在每一家里具体落到哪一行。答案分散在五个文件里，靠一份 loader 映射表和一个同名 `encode` 约定串起来。这一页就把这张家族图谱和归一化路径讲清楚。

## 一句话职责

模型注册表的 `_get_model_load_mappings` 把六种 `type` 绑到六个后端类：`SBERT`、`TEST`、`HF_MODEL`、`Random` 继承 `sbert_utils.Model` 基类，`CLIP` 与 `SBERT_ONNX` 是独立类；它们都提供 `load()` 与 `encode()` 两个同名方法，`vectorise` 只依赖这份鸭子类型契约，用 `encode(content, normalize=..., **kwargs)` 调用，不检查继承关系。归一化由各家 `encode` 自己实现：`SBERT`、`CLIP`、`HF_MODEL` 在返回前按 L2 逐行缩放，`TEST` 与 `Random` 忽略该开关。

## 机制是什么

### 一份基类，四个继承者，两个链外类

`sbert_utils.py` 里的 `Model` 是一个极简基类：`__init__` 存下 `model_name`、`device='cpu'`、`batch_size=2048`、`embedding_dim`、`max_seq_length`；`load()` 与 `encode()` 都只有一句 `pass`。它不定义任何共享的推理逻辑，只统一了构造参数与两个方法名。`SBERT` 与 `TEST` 在 `sbert_utils.py` 里继承它，`HF_MODEL` 在 `hf_utils.py` 里、`Random` 在 `random_utils.py` 里继承它——四个类分属三个文件，靠同一个基类对齐接口。

`CLIP` 在 `clip_utils.py` 里是独立类，`SBERT_ONNX` 在 `sbert_onnx_utils.py` 里声明为 `class SBERT_ONNX(object)`。两者都不继承 `Model`，却能进同一张 loader 表：`_get_model_load_mappings` 返回 `{'clip': CLIP, 'sbert': SBERT, 'test': TEST, 'sbert_onnx': SBERT_ONNX, 'random': Random, 'hf': HF_MODEL}`。注册表只要求类能被 `loader(name, device=..., embedding_dim=..., max_seq_length=...)` 构造、实例有 `load()` 与 `encode()`，不要求 `isinstance(obj, Model)`。

### 鸭子类型契约的实际内容

`vectorise` 对每个缓存实例的调用只有一句：`available_models[key].encode(content, normalize=normalize_embeddings, **kwargs)`。这意味着每个 `encode` 必须接受 `normalize` 这个关键字参数和任意 `**kwargs`。六个实现都写成了 `encode(..., normalize=..., **kwargs)` 或 `encode(..., **kwargs)` 的形式：前一种显式接住，后一种把 `normalize` 吞进 `kwargs` 不处理。`TEST.encode(self, sentence, **kwargs)` 与 `Random.encode(self, sentence, normalize=True, **kwargs)` 属于后一类中的两种写法——TEST 根本不读 `normalize`，Random 读了这个参数但不做缩放。

### 归一化是三套写法、一个目的

| 类 | 归一化实现 | 位置 |
|---|---|---|
| `SBERT` | `nn.functional.normalize(embeddings, p=2, dim=1)` | `sbert_utils.py` 的 `encode`，仅 `normalize=True` 时 |
| `CLIP` | `outputs /= self.normalize(outputs)`，`normalize()` 返回 `outputs.norm(dim=-1, keepdim=True)` | `clip_utils.py` 的 `encode_text` / `encode_image` |
| `HF_MODEL` | `self.model.normalize = normalize`，由 `AutoModelForSentenceEmbedding.forward` 里的 `nn.functional.normalize(embeddings, p=2, dim=1)` 执行 | `hf_utils.py` |
| `TEST` / `Random` | 无缩放 | 各自的 `encode` |

三套写法都沿最后一个维度按 L2 缩放，结果等价：单位范数。差异在于"开关放在哪一层"——SBERT 直接写在 `encode` 里，CLIP 写在两个专用编码函数里，HF 把布尔量下推给 `forward`。`SBERT_ONNX` 还有第四套静态方法 `normalize`，用 `outputs / outputs.norm(dim=-1, keepdim=True)`。

### 它不解决什么

基类不提供任何默认推理，`Model.load()` 与 `Model.encode()` 都是空壳；直接实例化 `Model` 得不到向量。`vectorise` 不校验 `encode` 的返回形状——那是 `_convert_vectorized_output` 的事；也不校验归一化是否真的生效，传 `normalize=True` 给 `TEST` 不会报错也不会缩放。注册表不校验类是否继承 `Model`，只做字符串到类的绑定。此外 `CLIP` 的 `_is_image` 只按后缀名与 URL 判断，不读文件魔数——一个没有后缀的本地图片文件会被判为非图片并抛错。

## 数据结构长什么样

### Model 基类的五个字段

```python
class Model:
    def __init__(self, model_name, device='cpu', batch_size=2048,
                 embedding_dim=None, max_seq_length=None):
        self.model_name = model_name
        self.device = device
        self.model = None
        self.embedding_dimension = embedding_dim
        self.batch_size = batch_size
        self.max_seq_length = max_seq_length

    def load(self): pass
    def encode(self, sentence): pass
```

`_load_model` 构造 loader 时传的是 `name`、`device`、`embedding_dim`、`max_seq_length` 四个关键字参数，`batch_size` 保持默认 2048。`SBERT.encode` 与 `TEST.encode` 都用 `batch_size=self.batch_size` 调底层；`HF_MODEL` 与 `Random` 不读这个字段。基类里的 `self.model = None` 是各家 `encode` 的懒加载判据——SBERT、TEST、HF_MODEL 都在 `encode` 开头写 `if self.model is None: self.load()`，所以即便 `vectorise` 之前没调 `load()`，首次编码仍会补上。

### 六个类的继承位置与关键字段

| 类 | 定义文件 | 继承 | 独有状态 |
|---|---|---|---|
| `SBERT` | `sbert_utils.py` | `Model` | 复用基类全部字段；`load` 时处理 `max_seq_length` |
| `TEST` | `sbert_utils.py` | `Model` | 无独有字段；`encode` 截前十六列 |
| `HF_MODEL` | `hf_utils.py` | `Model` | `__init__` 里 `max_seq_length` 为 `None` 时补 128；`load` 里多一个 `tokenizer` |
| `Random` | `random_utils.py` | `Model` | 无权重，`load` 把 `self.model` 置 `None` |
| `CLIP` | `clip_utils.py` | 无（独立类） | `model_type='ViT-B/32'`、`tokenizer`、`preprocess`、`truncate=True`、`image_input_processed` |
| `SBERT_ONNX` | `sbert_onnx_utils.py` | `object` | `session`、`onnxproviders`、`fast_onnxprovider`、`enable_overwrite` 等 |

一个容易混的细节：`HF_MODEL` 的 `__init__` 在 `super().__init__` 之后把 `max_seq_length` 从 `None` 改成 128，而 `SBERT.load` 走的是相反方向——`max_seq_length` 为 `None` 时从底层 `SentenceTransformer.max_seq_length` 读回来，非 `None` 时反向覆盖到底层。同样一个字段，一家的默认值在构造期定死，另一家的默认值在加载期从模型取。

### 六个类共享的调用形状

把六个 `encode` 的签名并排看，会发现它们在形状上高度一致：第一个位置参数都叫 `sentence` 或 `sentences`，都能接收单个 `str` 或 `List[str]`，都接 `normalize` 与 `**kwargs`，都返回一个二维的张量或数组。`vectorise` 正是靠这个形状把它们当成同一类东西：先 `str → [str]` 由各家自己做，再按 `normalize` 做不做缩放由各家自己定，最后统一由 `_convert_vectorized_output` 收口。换句话说，这份鸭子契约不是"有个 encode 方法"这么简单，而是"这个方法接受这套参数、返回这种可转换的容器"——只是契约没有写在代码里，而是分散在六个文件各自的实现中。

`SBERT_ONNX` 虽然也在注册表里，但这一页只把它当作"链外的第六个类"点到为止：它独立成类、提供同名 `load`/`encode`、也有自己的一套归一化静态方法，完整的加载链交给下一页展开。把它与 `CLIP` 并列看，能看清一件事：是否继承 `Model` 与能不能被 `vectorise` 调用是两回事，注册表的 `loaders` 映射才是准入名单。

### CLIP 的图片判定四件套

`_is_image(inputs)` 先看输入是不是 `list`：是列表就只取 `inputs[0]` 判类型（空列表抛 `TypeError`），不是就直接判。判定逻辑按首元素类型分三路：

- `str`：先 `os.path.splitext(thing.lower())` 取小写后缀，后缀在 `get_allowed_image_types()` 返回的 `{'.jpg', '.png', '.bmp', '.jpeg'}` 里就返回 `True`；后缀不在集合但 `os.path.isfile` 为真就抛 `TypeError`（明确告诉用户本地文件后缀不对）；不是本地文件时 `validators.url(thing)` 为真返回 `True`，否则落到函数末尾隐式返回 `False`。
- `ImageType`（PIL Image）或 `ndarray`：直接返回 `True`。
- 其它类型：抛 `TypeError`。

`CLIP.encode` 先取 `infer = kwargs.pop('infer', True)`，再 `if infer and _is_image(inputs)` 决定 `is_image`；`infer` 为假时改看 `default` 参数——`'text'` 走文本、`'image'` 走图片、其它值抛 `ValueError`。这就是"同一模型接文本与图片字段"的判定入口。

<figure class="wiki-viz" data-viz="marqo-encoder-family-layers" data-kind="arch-layers" data-title="Model 基类下的四个继承者与链外的 CLIP、SBERT_ONNX"></figure>

## 怎么实现的

### 第一步：注册表决定用哪个类，不决定怎么推理

`load_model_properties()` 把六组属性字典按 clip → sbert → test → sbert_onnx → random → hf 的顺序 `update` 合并，再遍历 `_get_model_load_mappings()` 把六个字符串键绑到类。`vectorise` 链路上 `_get_model_loader(model_name)` 先查属性里的 `type`，再用 type 查 loaders 拿类。因此 `hf/all-MiniLM-L6-v2` 与 `sentence-transformers/all-MiniLM-L6-v2` 虽然 `name` 字段指向同一份权重，type 分别是 `hf` 与 `sbert`，加载器不同、推理路径也不同——前者自己 tokenize 再 forward，后者整段交给 `SentenceTransformer.encode`。

### 第二步：SBERT 整段外包，只在出口做归一化

`SBERT.load` 一句 `SentenceTransformer(self.model_name, device=self.device)` 构造底层模型，然后处理 `max_seq_length`：为 `None` 就从 `self.model.max_seq_length` 读回来，否则把用户给的值写回底层。`SBERT.encode` 先懒加载，再把单个 `str` 包成 `[sentence]`，然后调底层 `self.model.encode(sentence, batch_size=self.batch_size, normalize_embeddings=False, convert_to_tensor=True)`。注意这里刻意传 `normalize_embeddings=False` 并加注释 "seemed inconsistent with the normalization"，把归一化收回自己手里：`if normalize: embeddings = nn.functional.normalize(embeddings, p=2, dim=1)`。返回的是 `FloatTensor`，随后由 `vectorise` 的 `_convert_vectorized_output` 补维转列表。

### 第三步：TEST 只截前十六列

`TEST.load` 同样是 `SentenceTransformer(model_name, device)`，但没有 `max_seq_length` 处理。`TEST.encode` 懒加载、把 `str` 包成列表，再 `return self.model.encode(sentence, batch_size=self.batch_size, **kwargs)[:, :16]`——取所有行的前十六列。这个截断与注册表中 test 组 `dimensions: 16` 对应，`normalize` 被 `**kwargs` 吞掉后传给底层 `encode`，底层可能按自己的 `normalize_embeddings` 语义处理，但 TEST 自己不做 L2 缩放。它是给测试用的轻量模型，不适合拿来讨论归一化一致性。

### 第四步：HF 自己 tokenize、自己 pooling

`HF_MODEL.load` 建两个对象：`AutoModelForSentenceEmbedding(self.model_name).to(self.device)` 与 `AutoTokenizer.from_pretrained(self.model_name)`。`HF_MODEL.encode` 先 `str → [str]`、懒加载，再把 `self.model.normalize` 设成传进来的布尔值，然后用 tokenizer 做 `padding=True, truncation=True, max_length=self.max_seq_length, return_tensors="pt"`，把结果 `.to(self.device)`，在 `torch.no_grad()` 里 `forward`。`AutoModelForSentenceEmbedding` 内部 `AutoModel.from_pretrained` 后设 `eval()`，`pooling` 只认 `'mean'` 与 `'cls'` 两个字符串，其它值抛 `TypeError`。`mean_pooling` 用 attention mask 扩展后加权求和再除以 mask 之和（分母 `clamp(min=1e-9)`），`cls_pooling` 直接取 `model_output[0][:, 0]`。`forward` 末尾按 `self.normalize` 决定是否 `nn.functional.normalize(..., p=2, dim=1)`。

### 第五步：Random 用哈希当种子，不下载权重

`Random.load` 只做一件事：`self.model = None`。`Random.encode` 先检查 `embedding_dimension` 非空非零，否则抛 `ValueError('invalid embedding dimension size. check the model registry is correct')`。单句时 `sentence_to_hash(sentence)` 把 UTF-8 字符串经 SHA-256 转十六进制再转整数，对 `10**8` 取模当种子，`np.random.seed(seed)` 后 `np.random.rand(1, embedding_dimension)`；多句时 `_get_sentences_hash` 把各句哈希累加再整除句数，用平均种子一次生成 `len(sentence) × dim`。`normalize` 参数虽在签名里，函数体里没有用到。

### 第六步：CLIP 按内容类型分叉到两个编码器

`CLIP.load` 用 `clip.load(self.model_type, device='cpu', jit=False)`（固定先在 CPU 加载，注释链到 OpenAI CLIP issue 30），再把模型 `.to(self.device)`，tokenizer 设为 `clip.tokenize`，并 `eval()`。`CLIP.encode` 先 `infer = kwargs.pop('infer', True)`，再按上一节的 `_is_image` 判定走 `encode_text` 还是 `encode_image`。文本分支用 `self.tokenizer(sentence, truncate=self.truncate).to(self.device)`，`torch.no_grad()` 里 `self.model.encode_text(text)`；图片分支先用 `format_and_load_CLIP_images`（列表）或 `format_and_load_CLIP_image`（单个）把输入统一成 PIL 图，再 `torch.stack([self.preprocess(_img).to(self.device) ...])` 后 `self.model.encode_image(...)`。两分支都在归一化时记录 `_shape_before`，除完范数后 `assert outputs.shape == _shape_before`，最后 `_convert_output` 按设备返回 `numpy()` 或 `cpu().numpy()`。

### 第七步：归一化开关从建索引传到查询

建索引侧 `add_documents` 从 `index_info.neural_settings[NsField.index_defaults][NsField.normalize_embeddings]` 取出布尔量传给 `vectorise`；查询侧 `_vector_text_search` 从同一份 `_meta.neural_settings['index_defaults']['normalize_embeddings']` 取出传给 `vectorise`。`vectorise` 把它原样传给 `encode(normalize=...)`。所以在 SBERT / CLIP / HF 三条路上，建索引与查询只要读的是同一份 `_meta`，缩放行为就一致；而内积（`space_type: innerproduct`）打分依赖向量尺度，一侧单位化一侧不单位化会让分数不可比。注册表并不替调用方检查这件事——它只管维度与 loader，不管归一化是否对称。

<figure class="wiki-viz" data-viz="marqo-encoder-clip-branch" data-kind="flow-chart" data-title="CLIP 按 _is_image 与 default 参数分叉到 encode_image 或 encode_text"></figure>

## 一次操作里数据怎么变

同一句 `"一只坐在沙发上的猫"`、同一份配置 `normalize_embeddings=True`，分别走 SBERT、HF、Random 三家，看中间形态：

| 步 | SBERT | HF_MODEL | Random |
|---|---|---|---|
| 构造 | `SentenceTransformer(name, device)` | `AutoModelForSentenceEmbedding(name).to(device)` + tokenizer | `self.model = None` |
| 输入归一 | 单 `str` → `[str]` | 单 `str` → `[str]` | 单 `str` → 单句分支 |
| 前向 | `model.encode(..., normalize_embeddings=False, convert_to_tensor=True)` | tokenizer → `no_grad` → `forward` | `sha256 → seed → np.random.rand` |
| pooling | 底层自己做 | `mean_pooling` 或 `cls_pooling` | 无 |
| 归一化 | `nn.functional.normalize(p=2, dim=1)` | `forward` 里同款调用 | 无 |
| 返回类型 | `FloatTensor` | `FloatTensor` | `ndarray (1, 384)` |
| 出口 | `_convert_vectorized_output` → 二维列表 | 同左 | 同左 |

把归一化开关从 `True` 翻到 `False`，前两家的最后一步不再缩放：`SBERT.encode` 跳过 `nn.functional.normalize`，`HF_MODEL` 把 `self.model.normalize` 设成 `False`、`forward` 不再调用同一行。向量尺度从单位范数变成 raw 输出的量级，但形状、`List[List[float]]` 出口、缓存键 `(model_name, device)` 全都不变——缓存键里没有归一化开关，所以这次翻转不会触发重新加载。Random 那一列完全不动。

这三列的对照还暴露出一个隐藏约束：`SBERT` 与 `HF_MODEL` 走的是底层 sentence-transformers 权重（`name` 字段指向 `sentence-transformers/all-MiniLM-L6-v*`），所以两条路编码出的向量在同一归一化设置下应当方向一致、可以互相比较；`Random` 用句子哈希播种，同一句话恒定、不同句之间毫无语义关系，它只适合打通链路而不适合验证召回质量。注册表的 `type` 字段把这两种用途分开：`test` 与 `random` 是测试与压测用的短向量，`sbert`/`hf`/`clip`/`sbert_onnx` 才是生产编码路径。用户在索引里选错家族，维度可能被 `knn_vector` 映射接受，但检索语义完全不同——注册表只校验维度，不校验用途。

另一条路是查询侧：单句先切块取首段，再交给同一个 `vectorise`，用 `search_device` 编码。这一侧传的是一句话，走各家 `encode` 的单 `str` 分支；返回后 `_vector_text_search` 直接对结果取 `[0]`。写入侧传 N 个块得 N 行、查询侧传一句得 1 行，两条路在形状上恰好能对接——同一个 `vectorise`、同一个归一函数、同一个 `encode` 家族，这就是"写入与查询对称"的全部实现基础。

另一个细节藏在返回类型那一栏：`SBERT` 与 `HF_MODEL` 都返回 `FloatTensor`，`Random` 返回 `ndarray`。它们最终能写进同一个向量字段，靠的不是各家自己转列表，而是 `vectorise` 末尾那次统一的 `_convert_vectorized_output`。这一层分工程艺化得很彻底——编码器只管产出"某种二维容器"，形状归一收口在一个函数里；也因此，新增一个编码器类时唯一要守的约定就是"返回张量、数组或由这两种元素组成的列表"，而不是每家都实现一遍转换。

<figure class="wiki-viz" data-viz="marqo-encoder-norm-state" data-kind="state-diff" data-title="归一化为真与假时同一条向量的缩放差异与三家实现的落点"></figure>

## 关键取舍

**继承 vs 鸭子类型。** 四个类继承 `Model`，换来统一构造参数与 `self.model is None` 的懒加载惯例；CLIP 与 SBERT_ONNX 不继承，换来的是不必迁就基类的字段形态（CLIP 需要 `model_type`、`preprocess`，ONNX 需要 `session`、`providers`）。代价是 `vectorise` 无法用 `isinstance` 做校验，签名不兼容只能在运行时暴露。

**归一化下沉到各家。** 基类不写 `normalize` 逻辑，每家用自己顺手的 API——SBERT 与 HF 用 `nn.functional.normalize`，CLIP 用 `outputs /= norm`。好处是各家能用最自然的写法，代价是同一语义三处实现，改一处口径就可能出现行为分叉；`vectorise` 只透传布尔量，不做统一缩放，正是为了避免把已经单位化的向量再缩放一次。

**懒加载放在 encode 里。** SBERT、TEST、HF_MODEL 都在 `encode` 开头 `if self.model is None: self.load()`，即使 `vectorise` 加载时已经调过 `load()`，这里仍保留兜底。好处是单独使用编码器对象不会忘加载，代价是每次 `encode` 多一次判空——对推理开销而言可以忽略。

**CLIP 的内容判定用后缀名而非魔数。** `_is_image` 只看小写后缀与 URL 格式，不打开文件读头部。好处是判定极快且不产生 IO，代价是没有后缀的本地图片会抛 `TypeError`，后缀是 `.jpg` 的文本文件会被当成图片走进 `format_and_load_CLIP_image` 再由 PIL 报错。

## 边界与常见误解

- **以为六个编码器都继承同一个基类。** 只有 `SBERT`、`TEST`、`HF_MODEL`、`Random` 继承 `Model`；`CLIP` 是独立类，`SBERT_ONNX` 声明为 `class SBERT_ONNX(object)`。它们进同一张 loader 表靠的是 `load` / `encode` 同名方法，不是继承。
- **以为 `hf/` 与 `sentence-transformers/` 前缀只是别名。** 属性字典里 `name` 字段可能指向同一份权重，但 `type` 不同就走不同 loader：`hf/` 走 `HF_MODEL` 自己 tokenize + pooling，`sentence-transformers/` 走 `SBERT` 的 `SentenceTransformer.encode`。
- **以为传 `normalize=True` 就会缩放。** `TEST` 的 `encode` 把 `normalize` 吞进 `**kwargs` 不使用；`Random` 签名里接了这个参数却不做缩放。只有 `SBERT`、`CLIP`、`HF_MODEL`、`SBERT_ONNX` 真的按 L2 缩放。
- **以为 CLIP 会打开图片判断是不是图。** 不会。`_is_image` 先按小写后缀匹配 `.jpg/.png/.bmp/.jpeg`，再判 URL，PIL 图或 ndarray 直接认；没有后缀的本地文件反而抛 `TypeError`。
- **以为 `CLIP.encode` 的 `default` 参数能覆盖显式判定。** 不能。`infer=True`（默认）时 `_is_image` 命中就直接走图片，只有判定为否或 `infer=False` 时才看 `default`；`default` 只接受 `'text'` 与 `'image'`。
- **以为 `HF_MODEL` 的 `max_seq_length` 和 `SBERT` 一样从模型读。** 相反：`HF_MODEL.__init__` 里为 `None` 就补 128；`SBERT.load` 里为 `None` 才从 `SentenceTransformer.max_seq_length` 读回，非 `None` 则覆盖到底层。
- **以为 `mean_pooling` 的分母会除以零。** 它用 `torch.clamp(input_mask_expanded.sum(1), min=1e-9)` 兜底，空 mask 时分母被钳到 `1e-9`，不会抛除零错误。
- **以为 `CLIP.load` 会把模型直接加载到目标设备。** 它固定先 `clip.load(self.model_type, device='cpu', jit=False)`，再 `.to(self.device)`；源码注释链接到 OpenAI CLIP issue 30，说明这是为了绕开 JIT 与设备组合的问题。
- **以为 `TEST` 与 `Random` 返回的向量经过归一化。** 都没有：`TEST` 把 `normalize` 吞进 `**kwargs` 只截前十六列，`Random` 接了参数却不做缩放；它们是测试用途，尺度与生产编码路径不可比。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/s2_inference/sbert_utils.py` | `Model` | 基类：五个字段、两个空壳方法 |
| `src/marqo/s2_inference/sbert_utils.py` | `SBERT` | `SentenceTransformer` + 出口 L2 归一化 |
| `src/marqo/s2_inference/sbert_utils.py` | `TEST` | 同款加载，返回前十六列 |
| `src/marqo/s2_inference/hf_utils.py` | `HF_MODEL` | 自己 tokenize + `no_grad` forward |
| `src/marqo/s2_inference/hf_utils.py` | `AutoModelForSentenceEmbedding` | mean/cls pooling 与 `forward` 归一化 |
| `src/marqo/s2_inference/clip_utils.py` | `CLIP` | 独立类；`_is_image` 分叉到文本/图片编码 |
| `src/marqo/s2_inference/random_utils.py` | `Random` | 哈希种子随机向量，无权重 |
| `src/marqo/s2_inference/model_registry.py` | `_get_model_load_mappings` | 六种 type 到六个类的绑定 |
| `src/marqo/s2_inference/s2_inference.py` | `vectorise` | 鸭子类型调用：`encode(content, normalize=..., **kwargs)` |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)：`s2_inference/` 下六个编码器类与 loader 映射，本页所有符号的出处。
- [sentence-transformers 文档](https://www.sbert.net/docs/package_reference/SentenceTransformer.html)：`SentenceTransformer.encode` 的 `normalize_embeddings` 与 `convert_to_tensor` 参数语义。
- [OpenAI CLIP 仓库](https://github.com/openai/CLIP)：`clip.load`、`clip.tokenize` 与双塔编码器的文本/图片编码接口。

## 与主核 / AI 的关系

主核里没有"多后端编码器"这一层，但这套家族结构对 agent 系统有三点直接启示。**其一，能力发现靠单一注册表。** `_get_model_load_mappings` 把名字绑到类，`vectorise` 只认 `load`/`encode` 两个方法；给 agent 接多种后端时，也应把"有哪些实现"集中在一处，而不是散落在调用分支里。**其二，跨实现的语义要显式写出一致性要求。** 归一化开关在三家里三套写法，靠"都按 L2 逐行缩放"这个口头契约保持一致；主核的执行器应当把这种语义收敛到一处，否则换一个实现就可能出现不可比的结果。**其三，鸭子类型要配契约测试。** 六个类都能进缓存，但 `TEST` 与 `Random` 静默忽略归一化——这类差异不会报错，只能靠契约测试暴露。把"不保证什么"写进测试名，比写进注释更可靠。
