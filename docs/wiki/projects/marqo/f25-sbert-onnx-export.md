---
project: marqo
feature: sbert-onnx-export
title: SBERT_ONNX 导出与会话 provider 选择
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/s2_inference/sbert_onnx_utils.py
    symbols: [SBERT_ONNX, ModelCache, BaseTransformerModels, Invalid, Ignore, _get_paths, _get_onnx_provider, _prepare, _convert_to_onnx, _load_sbert_session, normalize, mean_pooling, encode, load]
  - path: src/marqo/s2_inference/s2_inference.py
    symbols: [_load_model, vectorise, get_model_properties, _get_model_loader]
  - path: src/marqo/s2_inference/model_registry.py
    symbols: [_get_sbert_onnx_properties, _get_model_load_mappings, load_model_properties]
  - path: src/marqo/s2_inference/configs.py
    symbols: [get_default_device, get_default_seq_length]
  - path: src/marqo/s2_inference/hf_utils.py
    symbols: [mean_pooling]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [indexing_device, search_device]
---

# SBERT_ONNX 导出与会话 provider 选择

## 先讲个场景

用户在创建索引时写了 `model="onnx/all-MiniLM-L6-v2"`，然后像往常一样 `add_documents`。writing 侧只看到一句 `s2_inference.vectorise(...)`，跟用 `sbert/` 或 `hf/` 前缀时一模一样。可这一次的调用链拐了个弯：注册表的 `type` 是 `sbert_onnx`，loader 查到的是 `SBERT_ONNX` 类——它不继承 `Model` 基类，构造期先算好 ONNX 文件路径、先问 onnxruntime 有哪些执行 provider，然后才在 `load()` 里依次做三件事：加载 tokenizer 与 torch 模型、把权重导出成 `.onnx` 文件、建一个推理会话。第一次加载因此明显慢——它要跑一次真实的导出；之后再查同一个 `(model_name, device)` 缓存键，直接复用那份已经建好会话的实例。

更微妙的是设备。用户配的 `indexing_device` 是 `"cuda:0"`，可这台机器装的 onnxruntime 没有编译 CUDA provider。`SBERT_ONNX` 不会报错，也不会让调用失败——它悄悄把执行 provider 设成 `CPUExecutionProvider`，日志里只留一行 `onnx_provider:CPUExecutionProvider`。同一份配置放到有 CUDA 的机器上就走 `CUDAExecutionProvider`，两条路的算子落点不同、数值可能有细微差别，但上层代码一个字都不用改。

还有一处静默：导出的 `.onnx` 文件如果已经存在，而 `enable_overwrite` 又是默认的 `False`，`_convert_to_onnx` 会整段跳过——连一行日志都不打。用户换了底层的 torch 模型权重，却忘了打开覆盖开关，会话会加载旧文件。这一页就把这条链从构造期的路径与 provider 决策，一路拆到导出参数、会话建立与 `encode` 的实际推理，把每一步的判定条件与静默行为讲清楚。

## 一句话职责

`SBERT_ONNX` 在构造期经 `_get_paths()` 定下导出文件位置、经 `_get_onnx_provider()` 定下执行 provider（非 `cpu` 且可用 provider 里有 CUDA 才用 CUDA，否则静默回落 CPU）；`load()` 按 `_prepare` → `_convert_to_onnx` → `_load_sbert_session` 三步把 torch 模型导出成 `.onnx` 再建 `InferenceSession`；`encode` 用 tokenizer 生成输入、喂给会话、取第一个输出经 `mean_pooling` 与可选归一化后返回张量。

## 机制是什么

### 它处在加载链的哪一格

`_load_model(model_name, device)` 用 `get_model_properties` 取出维度与分词上限，用 `_get_model_loader` 按 `type` 取到类，然后一句 `loader(model_properties['name'], device=device, embedding_dim=..., max_seq_length=...)` 构造对象、再调 `model.load()`。`type='sbert_onnx'` 对应的类就是 `SBERT_ONNX`。注意构造时传的第一个位置参数是注册表里的真实 `name`（例如 `sentence-transformers/all-MiniLM-L6-v2`），不是带 `onnx/` 前缀的用户可见名——前缀只决定 loader，不进文件名以外的逻辑。注册表里 onnx 那组属性共有十条，每条都带 `tokens`（默认分词上限）与 `dimensions`（向量维度），维度随底层模型从 384 到 768 不等；`_load_model` 从属性里取 `tokens` 传给构造函数的 `max_seq_length`，导出与编码时的 tokenize 都受它限制。

### 它为什么单独成类

六个 loader 里，五个走 `Model` 基类或其子类，只有 `CLIP` 与 `SBERT_ONNX` 是链外类。`SBERT_ONNX` 声明为 `class SBERT_ONNX(object)`，理由藏在它的状态里：它要持有 `session`、`onnxproviders`、`fast_onnxprovider`、`export_model_name`、`enable_overwrite` 这些与"加载好的模型"无关、而与"导出产物和运行时环境"有关的字段。这些字段塞进 `Model` 的五个基础字段里并不自然，所以作者选择独立实现，只保留 `load()` 与 `encode()` 两个同名方法满足 `vectorise` 的鸭子契约。理解这一点，就能解释为什么它不是 `Model` 子类却仍能进同一张缓存表——准入看的是方法形状，不是继承关系。

### 构造期就做完的两件决策

大多数编码器的设备处理在 `load()` 或 `encode()` 里，`SBERT_ONNX` 不同：它在 `__init__` 末尾直接调 `_get_paths()` 与 `_get_onnx_provider()`。也就是说，导出路径与 provider 在对象构造完成的那一刻就已定型，之后 `load()` 只按这个既定结果执行。这一点解释了为什么 provider 选择不出现在 `load()` 的三步时序里——它已经提前发生了。

### 导出与建会话是解耦的两步

`load()` 的三步里，`_convert_to_onnx` 负责"把 torch 权重落成一个文件"，`_load_sbert_session` 负责"从这个文件建一个可执行的会话"。中间靠 `export_model_name` 这个字符串连接：导出写它，会话读它。这个解耦带来一个直接后果——即使导出被跳过（文件已存在且不覆盖），会话仍会正常建立，只是读的是磁盘上的旧文件。

### 它不解决什么

不做进度反馈：整个导出过程只有完成时的两行日志，没有"导出中"的事件。不校验导出文件与当前模型是否匹配：只要路径存在就跳过导出，没有哈希或版本比对。不做 provider 回退的显式上报：缺 CUDA 只写一条 info 日志，`self.device` 仍保留用户传进来的值，调用方看属性会误以为跑在 CUDA 上。不负责形状归一——那是 `vectorise` 末尾 `_convert_vectorized_output` 的事。另外，类里定义了 `BaseTransformerModels`、`Invalid`、`Ignore` 三个辅助类，但在本版快照里没有被 `SBERT_ONNX` 的任何方法引用——不要把它们当成生效的过滤规则。

## 数据结构长什么样

### 构造参数与实例字段

`__init__` 接收十个参数：`model_name_or_path`、`device`、`cache_folder`、`onnx_folder`、`onnx_model_name`、`embedding_dim`、`enable_overwrite=False`、`max_seq_length=128`、`lower_case=True`。其中 `lower_case` 被存成 `self.do_lower_case`，供 `_prepare` 里的 `AutoTokenizer.from_pretrained(..., do_lower_case=self.do_lower_case)` 使用。其余九个字段原样存到同名属性。

```python
self.fast_onnxprovider = None
self.onnxproviders = None
self.model_path = None          # 本版快照中初始化后未被读写
self.export_model_name = None
self.model = None
self.tokenizer = None
self.session = None
self._get_paths()
self._get_onnx_provider()
```

`self.model_path` 是一个遗留字段：它在 `__init__` 里被置 `None`，全文再没有第二处引用。与之相对，`self.export_model_name` 才是真正参与导出与会话的字符串。读源码时不要把两者混成一个。

### ModelCache 的两个路径来自环境变量

`ModelCache` 类只有两个类属性：`onnx_cache_path = os.environ.get('ONNX_SAVE_PATH', './cache/models_onnx/')` 与 `torch_cache_path = os.getenv('SENTENCE_TRANSFORMERS_HOME', './cache/models/')`。`_get_paths` 在 `onnx_folder` 为 `None` 时取前者并 `Path(...).mkdir(parents=True, exist_ok=True)`——这是整条链里唯一的副作用式建目录；`cache_folder` 为 `None` 时取后者，但只赋值、不建目录也不使用。换句话说，`cache_folder` 在这份快照里是个接收了却不生效的参数。

### 导出文件名的派生

```python
if self.onnx_model_name is None:
    self.onnx_model_name = f"{os.path.basename(self.model_name_or_path.replace('/', '_'))}.onnx"
self.export_model_name = os.path.join(self.onnx_folder, self.onnx_model_name)
```

模型名 `sentence-transformers/all-MiniLM-L6-v2` 经 `replace('/', '_')` 变成 `sentence-transformers_all-MiniLM-L6-v2`，`basename` 在这一步没有变化，再拼 `.onnx`。用户也可以显式传 `onnx_model_name` 覆盖这个派生规则。文件名里不含设备、维度或分词上限——同一模型不同配置会落到同一个文件，这也是"改配置必须手动开覆盖"的根源之一。

### provider 的二元取值

`_get_onnx_provider` 只读两个值：`onnxruntime.get_available_providers()` 装进 `self.onnxproviders`，然后按 `self.device` 判定：

| device | 可用 provider 含 CUDA | `fast_onnxprovider` |
|---|---|---|
| 恰好 `'cpu'` | 任意 | `CPUExecutionProvider` |
| 其它任意字符串（含 `'cuda'`、`'cuda:0'`、乃至无意义串） | 含 | `CUDAExecutionProvider` |
| 其它任意字符串 | 不含 | `CPUExecutionProvider`（静默回落） |

这里有两个容易看漏的判定：其一，判据是 `self.device == 'cpu'` 这个精确相等，不是 `startswith('cuda')`——所以任何非 `'cpu'` 的字符串都走 cuda 分支；其二，回落只改 `fast_onnxprovider`，不改 `self.device`，日志用 `logger.info(f"device:{self.device}")` 打的仍是原值。

### 会话与 tokenizer 两个对象的分工

`_prepare` 造出的两个对象在后续各管一段：`self.tokenizer` 在 `_convert_to_onnx` 里 tokenize 写死的样例句、在 `encode` 里 tokenize 用户真实输入，两次都用 `padding=True, truncation=True, max_length=self.max_seq_length, return_tensors='pt'`；`self.model` 只在导出期被追踪计算图，会话建成之后就不再参与推理。换句话说，torch 模型是"编译期"的材料，会话是"运行期"的执行体，两者在实例里同时存在但只有后者处理用户请求。这也解释了为什么导出被跳过时仍能正常编码——只要磁盘上的 `.onnx` 在，`self.model` 从头到尾不被调用也不影响 `encode`。

### 五个动态轴名字与两段输入

导出时 `input_names` 列三个：`input_ids`、`attention_mask`、`token_type_ids`——恰好是 BERT 类 tokenizer 的标准三件套，`args=tuple(inputs.values())` 按字典插入顺序与之一一对应。`output_names` 列两个：`start`、`end`。`dynamic_axes` 把五个名字都绑到同一份 `symbolic_names`，即每个名字的第 0 维是 `batch_size`、第 1 维是 `max_seq_len`。值得记的是名字的来处：这套 `start`/`end` 是问答模型的输出命名，而这里导出的是裸 `AutoModel` 的 token 级嵌入——名字沿用了旧语义，但 `encode` 只取第一个输出当嵌入用。读源码时若按"问答起止位置"去理解这两个输出，就会误判 `encode` 的意图。

<figure class="wiki-viz" data-viz="marqo-onnx-provider-fallback" data-kind="flow-chart" data-title="cuda 请求但 onnxruntime 缺 CUDA provider 时的静默回落分叉"></figure>

## 怎么实现的

### 第一步：缓存未命中才构造，构造即定型

`vectorise` 用 `(model_name, device)` 作缓存键，未命中时进 `_load_model`。这一步对 ONNX 与对其它编码器完全一样：查属性、查 loader、构造、`load()`。差异从构造开始——`SBERT_ONNX.__init__` 除了存字段，还立即执行 `_get_paths()` 与 `_get_onnx_provider()`。所以当一个 `SBERT_ONNX` 实例出现在 `available_models` 字典里时，它的导出路径与 provider 早就定好了。这也是为什么在 `load()` 的三步时序里看不到 provider 选择：它在对象创建那一刻就已完成。

### 第二步：_get_paths 定下导出位置并建目录

`_get_paths` 依次处理三个字段。`onnx_folder` 为空时取 `ModelCache.onnx_cache_path`（环境变量 `ONNX_SAVE_PATH`，默认 `./cache/models_onnx/`），并用 `Path(self.onnx_folder).mkdir(parents=True, exist_ok=True)` 建目录——`exist_ok=True` 让重复调用不报错。`cache_folder` 为空时取 `ModelCache.torch_cache_path`（`SENTENCE_TRANSFORMERS_HOME`，默认 `./cache/models/`），但这之后没有再被引用。`onnx_model_name` 为空时从模型名派生：把斜杠换成下划线、取 basename、拼 `.onnx`。最后把文件夹与文件名 `os.path.join` 成 `export_model_name`。整段没有存在性冲突检测——两个不同模型若派生出同名文件，会互相覆盖。

### 第三步：_get_onnx_provider 问可用 provider 再决策

`_get_onnx_provider` 先 `self.onnxproviders = onnxruntime.get_available_providers()` 拿到当前安装支持的 provider 列表，紧接着记一条 `logger.info(f"device:{self.device}")`。判定分两支：`self.device == 'cpu'`（精确相等）直接把 `fast_onnxprovider` 设为 `'CPUExecutionProvider'`；否则检查 `'CUDAExecutionProvider' not in self.onnxproviders`——不在就仍设 CPU，在才设 CUDA。末尾再记一条 `logger.info(f"onnx_provider:{self.fast_onnxprovider}")`。整个函数不抛异常、不改 `self.device`、`不 return 值`，只写实例字段。所谓"静默回落"就是指这条路径：用户请求了非 CPU 设备，但因为环境缺 CUDA provider，实际用 CPU 执行，唯一的痕迹是一条 info 日志。

### 第四步：load 的第一步 _prepare 加载 tokenizer 与 torch 模型

`load()` 的函数体只有四行：依次调 `_prepare()`、`_convert_to_onnx()`、`_load_sbert_session()`，最后 `logger.info(f"loaded {self.onnx_model_name} succesfully")`。`_prepare` 用 `AutoTokenizer.from_pretrained(self.model_name_or_path, do_lower_case=self.do_lower_case)` 建 tokenizer，用 `AutoModel.from_pretrained(self.model_name_or_path)` 建 torch 模型，然后 `self.model.eval()`。`eval()` 把模型切到推理模式——这对导出很关键，因为 dropout 与 batch normalization 在训练模式下会引入随机性。注意这里用的是 `AutoModel` 而非任何带任务头的模型类，导出的图是裸 transformer 的输出，这也解释了后面为什么要用 `start`/`end` 两个输出名去套问答模型的命名习惯。

### 第五步：_convert_to_onnx 用写死样例句追踪计算图

`_convert_to_onnx` 第一件事是 `st = ['hello, how are you']`——一句写死的英文样例，跟用户数据无关。它存在的唯一理由是给 `torch.onnx.export` 一个具体输入来追踪（trace）计算图。`inputs = self.tokenizer(st, padding=True, truncation=True, max_length=self.max_seq_length, return_tensors='pt')` 把这句样例 tokenize 成张量字典。真正的导出只在 `if self.enable_overwrite or not os.path.exists(self.export_model_name)` 成立时发生：要么用户显式开了覆盖，要么文件根本不存在。两个条件都不满足时整个 `with torch.no_grad():` 块被跳过，连 `Model exported at: ...` 那行日志都不会打——这是最容易被忽略的静默。

### 第六步：torch.onnx.export 的十个参数

导出调用把模型、`args=tuple(inputs.values())`、`f=self.export_model_name`、`opset_version=11`、`do_constant_folding=True`、`input_names=['input_ids','attention_mask','token_type_ids']`、`output_names=['start','end']`、`dynamic_axes={...}` 交给 `torch.onnx.export`。`args` 用 `tuple(inputs.values())` 而不是显式列出三个张量，依赖 tokenizer 返回字典的插入顺序恰好是 input_ids、attention_mask、token_type_ids——这个顺序与 `input_names` 一一对应。`opset_version=11` 固定了算子集版本，`do_constant_folding=True` 让导出期做常量折叠优化。输出名 `start`/`end` 沿用的是问答（question answering）模型的命名，但这里的输出实际是 token 级别的嵌入——名字与语义并不吻合，这一版没有改。

### 第七步：dynamic_axes 让 batch 与序列长度都不固定

`symbolic_names = {0: 'batch_size', 1: 'max_seq_len'}` 被赋给五个名字的 `dynamic_axes`：三个输入 `input_ids`、`attention_mask`、`token_type_ids` 与两个输出 `start`、`end`。第 0 维标成 `batch_size` 意味着一次会话可以喂任意条句子，第 1 维标成 `max_seq_len` 意味着序列长度也不固定。这正是"批量大小不必固定"的实现——不是运行期动态 resize，而是导出期就把这两维声明成符号。代价是导出时要覆盖的 shape 组合更宽，某些针对固定 shape 的优化无法做，但换来的是同一份 `.onnx` 既能编码单句也能编码一批。

### 第八步：_load_sbert_session 从文件建推理会话

`_load_sbert_session` 先 `sess_options = onnxruntime.SessionOptions()`，紧接着有一行被注释掉的 `graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_ENABLE_ALL`——当前版本不做图级优化。然后 `self.session = onnxruntime.InferenceSession(self.export_model_name, sess_options, providers=[self.fast_onnxprovider])`。注意 `providers` 是一个只含一个元素的列表，用的是构造期定下的 `fast_onnxprovider`，不是运行时重新探测。会话一旦建成就挂在实例上，后续 `encode` 直接复用——这也是"第一次慢、之后快"的分界点：第一次要导出加建会话，之后只走 `session.run`。

### 第九步：encode 把 tokenizer 输出喂给会话

`encode(sentences, normalize=True, **kwargs)` 先把单个字符串或无 `__len__` 的对象包成 `[sentences]`，再用 `self.tokenizer(sentences, padding=True, truncation=True, max_length=self.max_seq_length, return_tensors='pt')` tokenize。接着 `ort_inputs = {k: v.cpu().numpy() for k, v in inputs.items()}`——把 torch 张量统一搬到 CPU 再转 numpy，这是 onnxruntime 的输入契约。然后 `ort_outputs = self.session.run(None, ort_inputs)`，`None` 表示要全部输出。这一步是真正的推理：输入三个张量，按导出时声明的动态轴跑，返回两个输出张量。

### 第十步：取第一个输出做 mean_pooling 与归一化

`result = self.mean_pooling(token_embeddings=torch.FloatTensor(ort_outputs[0]), attention_mask=inputs.get('attention_mask'))`。这里只取 `ort_outputs[0]`——对应导出时的 `start` 输出——把它当 token 级嵌入；`end` 输出被完全丢弃。结合前面 `output_names=['start','end']` 的问答命名，可以看出这套代码是从问答模型改造而来，输出名没有跟着语义改。`mean_pooling` 静态方法与 `hf_utils.py` 里的同名实现一致：`input_mask_expanded = attention_mask.unsqueeze(-1).expand(token_embeddings.size()).float()`，再 `torch.sum(token_embeddings * input_mask_expanded, 1) / torch.clamp(input_mask_expanded.sum(1), min=1e-9)`。最后 `if normalize: return self.normalize(result)`，`normalize` 用 `outputs / outputs.norm(dim=-1, keepdim=True)` 按行缩放成单位向量。

### 第十一步：导出被跳过时的三种静默

把前几步的静默点放在一起看，才能理解为什么同一份配置在不同机器上行为不同。第一处静默在 provider：`self.device='cuda:0'` 但缺 CUDA provider 时，`_get_onnx_provider` 只把 `fast_onnxprovider` 设成 CPU，`self.device` 保持原值，info 日志是唯一线索。第二处在导出：`enable_overwrite=False` 且文件已存在时，`_convert_to_onnx` 的 `if` 不成立，整个 `with torch.no_grad()` 块不执行，连 `Model exported at: ...` 都不打——用户看不到"这次没导出"。第三处在输出名：`output_names=['start','end']` 沿用了问答模型命名，但 `encode` 只读第一个输出，第二个被丢弃，读代码时极易误判图里有"起止位置"语义。三处都不是错误，都不抛异常，也都不会出现在返回给调用方的任何字段里。

### 第十二步：导出被跳过时的三种静默

把前几步的静默点放在一起看，才能理解为什么同一份配置在不同机器上行为不同。第一处静默在 provider：`self.device='cuda:0'` 但缺 CUDA provider 时，`_get_onnx_provider` 只把 `fast_onnxprovider` 设成 CPU，`self.device` 保持原值，info 日志是唯一线索。第二处在导出：`enable_overwrite=False` 且文件已存在时，`_convert_to_onnx` 的 `if` 不成立，整个 `with torch.no_grad()` 块不执行，连 `Model exported at: ...` 都不打——用户看不到"这次没导出"。第三处在输出名：`output_names=['start','end']` 沿用了问答模型命名，但 `encode` 只读第一个输出，第二个被丢弃，读代码时极易误判图里有"起止位置"语义。三处都不是错误，都不抛异常，也都不会出现在返回给调用方的任何字段里。

### 第十三步：从构造到首次编码的三次形状变换

把整条链的形状串起来，才能看清第一次请求与后续请求的分界。构造期只有字符串与布尔量：`model_name_or_path`、`export_model_name` 的路径、`fast_onnxprovider` 的名字——没有张量。导出期出现第一组张量：写死样例句 tokenize 成 `(1, L)` 的三个输入，`torch.onnx.export` 追踪出一张把第 0、1 维当符号的图，之后这些张量就被丢弃，图上只留下算子与动态轴声明。首次 `encode` 才出现用户数据的张量：N 句输入经 tokenizer 成 `(N, L)` 的三个张量，转 numpy 喂会话，得 `ort_outputs[0]` 形状 `(N, L, hidden)`；`mean_pooling` 沿第 1 维归一成 `(N, hidden)`，`normalize` 按行缩放仍是 `(N, hidden)`。最后 `vectorise` 的 `_convert_vectorized_output` 看到二维张量直接 `detach().to('cpu').tolist()`，变成 `N × hidden` 的 Python 列表写入 `__chunks`。后续同键请求跳过第二、三、四步（构造、导出、建会话），只重复这最后一次变换——所谓"第一次慢、之后快"，拆开看就是这张形状表里前两行的成本只在首次支付。

### 第十四步：辅助类与遗留字段在本版快照里未接入

`BaseTransformerModels.names` 是一长串 transformer 模型名元组，`Invalid.paths` 是几个无效路径常量，`Ignore.files` 列了 `flax_model.msgpack`、`rust_model.ot`、`tf_model.h5` 三个文件名。它们看起来像是要做"模型名白名单"或"忽略非 torch 权重文件"的过滤，但在本版 `sbert_onnx_utils.py` 全文里，`SBERT_ONNX` 的任何方法都没有引用这三个类——既不校验模型名在不在 `names` 里，也不按 `Ignore.files` 跳过文件。写这一页时刻意不把它们描述成生效机制：源码里定义了不等于运行期会用。同样未生效的还有 `self.model_path`，它在构造期置 `None` 后从未被读写；`cache_folder` 被 `_get_paths` 赋值成 `ModelCache.torch_cache_path` 后也不再被引用，tokenizer 实际走的是 `AutoTokenizer.from_pretrained` 自己的缓存。这些都是阅读这份快照时能观察到、但没有接进主流程的遗留，与上面那些"静默但生效"的行为要区分开——判断某个字段是否真的参与运行，唯一可靠的方法是顺着 `load` 与 `encode` 的调用链找引用，而不是看类里定义了什么。

### 第十五步：把四条失败模式连成一张清单

排障时最有用的是把"看起来正常但结果不对"的几条路并列：`cuda:0` 却跑在 CPU（看 info 日志）、文件已存在却加载旧权重（看 `enable_overwrite` 与文件时间戳）、`end` 输出被丢弃导致只拿到一半输出（看 `ort_outputs[0]` 的下标）、辅助类看着像过滤却没生效（看 `load`/`encode` 里有没有引用）。四条都不会抛异常，三条连日志都没有。它们共同的错误模式是"状态与意图分离"：`self.device` 记录意图而 `fast_onnxprovider` 记录实际，`export_model_name` 记录路径而文件内容是另一份权重，`output_names` 记录名字而 `encode` 只取一个。再加第五条容易被算进来的：`enable_overwrite` 为假时跳过导出不是 bug，而是"文件存在即视为可复用"的设计取舍——但这份复用判断没有任何内容凭证，所以一旦模型换了却没开覆盖，它就从省时策略变成静默错误。把这五条放在一起，排障路径就很清楚：先看 provider 日志确定实际设备，再核对导出文件时间戳与当前权重是否一致，接着确认 `encode` 用的是 `ort_outputs[0]`，最后检查有没有字段只是"定义了却没接进调用链"。

对上层调用方而言，还有一层间接性要留意：这些状态全都藏在 `SBERT_ONNX` 实例内部，而实例又被 `vectorise` 藏在 `available_models[(model_name, device)]` 这个字典里。也就是说，想确认某个 ONNX 推理到底跑在哪个 provider、用的是哪份导出文件，调用方得先知道缓存键、再取出实例、再读它的 `fast_onnxprovider` 与 `export_model_name`——这三步都不是公开接口，而是对内部结构的直接窥探。`vectorise` 的返回值只有向量列表，`encode` 的返回值只有张量，谁都不把"我实际在哪执行"作为结果的一部分交出来。这正是"状态不可查"的完整含义：不是状态不存在，而是它存在于对象里却不在可观察的返回契约里。主核的"状态可查、路径可解释"在这里有直接对照——一个只能靠读日志与时间戳推断运行位置的库，很难让自动化调用方信任它的输出。

<figure class="wiki-viz" data-viz="marqo-onnx-load-sequence" data-kind="sequence-diagram" data-title="load 里 prepare 到 convert 到 session 三步时序"></figure>

## 一次操作里数据怎么变

走一次完整的 `onnx/all-MiniLM-L6-v2` 首次加载与编码，看每一步的形态：

| 步 | 位置 | 数据形态 | 副作用 |
|---|---|---|---|
| 1 | `vectorise` | 键 `('onnx/all-MiniLM-L6-v2', 'cpu')` 未命中 | 进入 `_load_model` |
| 2 | 构造 `SBERT_ONNX` | `name='sentence-transformers/all-MiniLM-L6-v2'` | `_get_paths` 算出 `./cache/models_onnx/sentence-transformers_all-MiniLM-L6-v2.onnx` 并建目录 |
| 3 | `_get_onnx_provider` | `device='cpu'` | `fast_onnxprovider='CPUExecutionProvider'` |
| 4 | `_prepare` | tokenizer + torch 模型 | 模型切 `eval()` |
| 5 | `_convert_to_onnx` | 样例句 `['hello, how are you']` | 文件不存在 → 导出，五个名字都带动态轴 |
| 6 | `_load_sbert_session` | `export_model_name` 字符串 | 建 `InferenceSession`，挂在 `self.session` |
| 7 | 写缓存 | `available_models[key] = <SBERT_ONNX 实例>` | 之后同键调用只走 step 8 |
| 8 | `encode` | 一批句子 → tokenizer 张量 → `ort_inputs`（numpy） | `session.run` 返回两个输出 |
| 9 | `mean_pooling` + `normalize` | `ort_outputs[0]` → 二维张量 → 单位范数 | 返回给 `vectorise` 归一成列表 |

把 device 换成 `'cuda:0'`，只有第 3 步变化：若可用 provider 含 CUDA，则 `fast_onnxprovider='CUDAExecutionProvider'`；否则仍是 CPU，且 `self.device` 保持 `'cuda:0'`。第 5 步还有一个分叉：如果文件已存在且 `enable_overwrite=False`，导出被整段跳过，第 6 步会加载磁盘上的旧文件——换了模型权重却没开覆盖时，这一步就是错误的来源。

再细看第 8、9 步的数据形状：一批 N 句输入经 tokenizer 变成三个形状各为 `(N, L)` 的张量（`L` 是 padding 后的长度，受 `max_seq_length` 限制），转成 numpy 后交给会话。`ort_outputs[0]` 的形状是 `(N, L, hidden)`，`mean_pooling` 沿 token 维（第 1 维）按 attention mask 加权平均，得到 `(N, hidden)`；`normalize` 再按行缩放，仍是 `(N, hidden)`。返回给 `vectorise` 后，`_convert_vectorized_output` 看到二维张量，`ndim == 1` 不成立，不做补维，直接 `detach().to('cpu').tolist()` 变成 `N × hidden` 的二维列表。写入侧此时拿到 N 行、对应 N 个文本块；查询侧只传一句，`encode` 里被包成 `[sentences]`，同样走一遍后得到 1 行，`_vector_text_search` 再取 `[0]`。两侧在池化与归一上的对称性，正是靠这一步步相同的形状变换维系的。

这张表也标出了缓存的边界：第 1 步的键不含 `enable_overwrite`、不含 `onnx_folder`，也不含归一化开关。用户改了其中任何一项，已存在的缓存实例都不会重建——想让新的覆盖开关或导出路径生效，只能靠 `clear_loaded_models()` 整表清空，或者换一个设备名凑出不同的键。这一点与 provider 决策的"构造期定型"是一脉相承的：整条链一旦构造完成，配置就不随请求变，只随缓存键变。

还有一个常被追问的点：为什么第 4 步要先把 torch 模型 `eval()` 再导出？因为 `AutoModel` 默认处于训练模式，dropout 会随机丢弃激活、batch normalization 会用当前 batch 的统计量；`torch.onnx.export` 靠写死的样例句追踪一次计算图，若处在训练模式，追踪出来的图会带上随机分支，导出的权重文件每次都不同。`eval()` 把这些层切到推理模式，导出的图才是确定的、可复现的。这是导出期才需要、会话期不再关心的一步——会话已经是一张固定的图，没有 dropout 也没有训练态 batch norm。

<figure class="wiki-viz" data-viz="marqo-onnx-export-layout" data-kind="struct-layout" data-title="导出 ONNX 时三个输入名、两个输出名与动态轴的声明"></figure>

## 关键取舍

**构造期定 provider vs 加载期探测。** 把 provider 决策放进 `__init__`，换来的是 `load()` 三步时序干净、会话建立时 provider 已确定；代价是构造后再改 `self.device` 不会重新决策——`fast_onnxprovider` 已经定型。

**静默回落 vs 显式失败。** 缺 CUDA provider 时选 CPU 而不是抛错，换来的是同一份配置在有无 GPU 的机器上都能跑；代价是用户以为在 GPU 上推理，实际在 CPU 上，且 `self.device` 还显示原值。对排障而言，唯一线索是一条 info 级日志。

**文件存在即跳过 vs 内容校验。** `enable_overwrite=False` 且文件存在就不导出，换来的是重复启动不再付出导出开销；代价是没有哈希或版本比对，改权重必须手动开覆盖。文件名里也不含设备或配置，进一步放大了这个风险。

**问答命名沿用 vs 语义纠正。** 输出名沿用 `start`/`end`，`encode` 又只取第一个输出当嵌入——这是从问答模型改造留下的痕迹。不改名保持了与导出工具的兼容，代价是读代码时容易误解输出语义。

## 边界与常见误解

- **以为 provider 选择在 `load()` 里发生。** 不在。`__init__` 末尾就调了 `_get_onnx_provider()`，`load()` 只按既定结果建会话；构造后改 `self.device` 不会重新选。
- **以为只有以 `cuda` 开头的设备才走 CUDA 分支。** 判据是 `self.device == 'cpu'` 的精确相等，任何其它字符串都走 cuda 判定分支——哪怕是拼写错误的值，也会尝试 CUDA、缺则回落 CPU。
- **以为回落会改掉 `self.device`。** 不会。回落只写 `fast_onnxprovider`，`self.device` 保留用户原值，看属性会误判运行位置。
- **以为文件存在就一定会被重新导出。** 恰恰相反：`enable_overwrite=False`（默认）且文件已存在时，`_convert_to_onnx` 整段跳过，连日志都不打；会话会加载旧文件。
- **以为 `end` 输出也参与了向量生成。** 没有。`encode` 只取 `ort_outputs[0]`（对应 `start`）做 `mean_pooling`，`end` 被丢弃——输出名是从问答模型沿用来的。
- **以为 `Ignore.files` 会过滤掉非 torch 权重文件。** 本版快照里 `BaseTransformerModels`、`Invalid`、`Ignore`、`self.model_path` 定义了但没有被任何方法引用，不要把它们当成生效机制。
- **以为 `cache_folder` 会改变 tokenizer 的缓存位置。** `_get_paths` 只把它赋值成 `ModelCache.torch_cache_path`，之后没有再使用；tokenizer 走的是 `AutoTokenizer.from_pretrained` 自己的缓存机制。
- **以为动态轴是运行时 resize。** 不是。`dynamic_axes` 在导出期把第 0、1 维声明成 `batch_size`、`max_seq_len` 符号，所以同一文件能接不同 batch 与长度，而不是运行时改形状。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `SBERT_ONNX` | 独立类；构造期定路径与 provider，`load` 三步导出建会话 |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `ModelCache` | 两个来自环境变量的缓存路径 |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `_get_paths` | 派生导出文件名并建 ONNX 目录 |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `_get_onnx_provider` | 二元 provider 决策与静默回落 |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `_prepare` | tokenizer + `AutoModel`，`eval()` |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `_convert_to_onnx` | 写死样例句、`torch.onnx.export`、动态轴 |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `_load_sbert_session` | `InferenceSession(providers=[fast_onnxprovider])` |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `encode` / `mean_pooling` / `normalize` | 会话推理、池化与 L2 归一化 |
| `src/marqo/s2_inference/s2_inference.py` | `_load_model` / `vectorise` | 构造 loader、缓存实例、形状归一 |
| `src/marqo/s2_inference/model_registry.py` | `_get_sbert_onnx_properties` | onnx 前缀的十组属性与 type |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)：`s2_inference/sbert_onnx_utils.py` 的导出与会话实现，本页所有符号的出处。
- [ONNX Runtime 文档：Execution Providers](https://onnxruntime.ai/docs/execution-providers/)：`get_available_providers` 与 `InferenceSession(providers=...)` 的语义。
- [PyTorch 文档：torch.onnx.export](https://pytorch.org/docs/stable/onnx.html)：`dynamic_axes`、`opset_version` 与 `do_constant_folding` 的作用。

## 与主核 / AI 的关系

主核不导出 ONNX，也不选执行 provider，但这套机制对 agent 系统有三点启示。**其一，环境能力要显式探测而不是假设。** `_get_onnx_provider` 用 `get_available_providers()` 问环境再决策，方向是对的；但回落只写 info 日志、不改 `self.device`，让上层无法从状态里看出真实运行位置——给 agent 用的库应当把"实际用的 provider"暴露成可查询字段。**其二，缓存失效要有内容凭证。** "文件存在即跳过"省了导出开销，却把"配置变了要重导"的责任推给用户；主核的 DDL 状态可查在这里有直接对照——服务端应能回答"这份产物对应哪份模型"。**其三，定义了不等于生效。** `Ignore.files`、`BaseTransformerModels.names` 这类看着有用却没接进主流程的代码，是静态阅读最容易踩的坑；无论写 wiki 还是让 agent 理解代码，都要以实际调用链为准，不把"存在定义"当成"运行期生效"。
