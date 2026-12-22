---
project: chroma
feature: default-embedding-function
title: DefaultEmbeddingFunction 默认模型：ONNX MiniLM 延迟到首次调用才下载并推理
page_type: feature
schema_version: 2
refs:
  - path: chromadb/api/types.py
    symbols: [DefaultEmbeddingFunction, validate_embedding_function]
  - path: chromadb/utils/embedding_functions/onnx_mini_lm_l6_v2.py
    symbols: [ONNXMiniLM_L6_V2, _verify_sha256, _download, _normalize, _forward, tokenizer, model, _download_model_if_not_exists, get_config, build_from_config]
  - path: chromadb/api/models/CollectionCommon.py
    symbols: [CollectionCommon, _embed]
  - path: chromadb/utils/embedding_functions/schemas/__init__.py
    symbols: [validate_config_schema]
---

# DefaultEmbeddingFunction 默认模型：ONNX MiniLM 延迟到首次调用才下载并推理

## 先讲个场景

第一次装好 Chroma，写三行代码建一个集合、加两条文档、查一次相似度，没配任何 API key，也没手动下载模型，查询居然返回了结果——只是在第一次 `query` 时卡了十几秒。这十几秒去哪了？它既不是网络请求到远端 API，也不是向量库在建 HNSW 索引，而是 `DefaultEmbeddingFunction` 在背后把 `ONNXMiniLM_L6_V2` 的权重文件从对象存储下载下来、校验 SHA-256、解压到用户目录、建好 Tokenizer 会话，再做分词、跑 ONNX 前向推理、做带注意力掩码的均值池化与 L2 归一化。

这一页讲清这条「默认路径」：`DefaultEmbeddingFunction` 本身只是个薄壳，真正干活的是 `chromadb/utils/embedding_functions/onnx_mini_lm_l6_v2.py` 里的 `ONNXMiniLM_L6_V2` 类；模型文件住哪、六个文件缺一即重下、下载重试只针对校验和不匹配、`preferred_providers` 如何决定推理后端、推理时如何按 32 条分块并保证每条不超过 256 个 token、以及为什么它与集合层的 `_embed` 有特殊关系。

再补一个场景：把同一段代码放进容器镜像的用户会问，为什么构建阶段一切正常、冷启动的第一次请求却超时？因为模型文件在 `Path.home() / ".cache" / "chroma" / "onnx_models"` 下，镜像里若没预热这个目录，下载与解压就落到了生产请求的路径上。知道了缓存位置与六个文件清单，就可以在构建镜像时预先放好文件，让生产环境真正不联网也能用默认嵌入。

## 一句话职责

`DefaultEmbeddingFunction` 作为协议的默认 `EmbeddingFunction` 实现，用空配置标识自己（`name()` 返回 `"default"`、`get_config()` 返回空字典），被调用时才延迟导入并构造 `ONNXMiniLM_L6_V2()(input)`，由后者负责模型的按需下载/解压/缓存、分词与前向推理，把文本列表变成归一化后的 `float32` 向量列表；它不联网调用外部推理服务。

## 机制是什么

### 它解决什么

**第一，零配置即可用。** `DefaultEmbeddingFunction` 的 `max_tokens()` 返回 256，`name()` 返回 `"default"`，`get_config()` 返回 `{}`，`build_from_config(config)` 只调 `validate_config` 后 `return DefaultEmbeddingFunction()`。所以任何没指定嵌入函数的集合都能用它，且它的配置 JSON 只有一个名字不带参数。

**第二，推理全在本地进程，但模型按需获取。** 构造函数 `DefaultEmbeddingFunction.__init__` 只判断 `if is_thin_client: return`，不做任何下载；真正导入 `onnx_mini_lm_l6_v2` 的时机在 `__call__` 内部（`from chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import ONNXMiniLM_L6_V2`，注释说是为避免循环导入），然后实例化并调用。`ONNXMiniLM_L6_V2.__init__` 只做参数校验与三个依赖的导入，`model` 与 `tokenizer` 都是 `@cached_property`，第一次被访问才建会话或读文件，而 `_download_model_if_not_exists()` 在 `__call__` 开头就调——所以首次调用的等待集中在下载、解压与建立会话。

**第三，用官方 ONNX 版本取代 PyTorch 依赖。** 文件头注释写明：为了去掉对 sentence-transformers（进而依赖 pytorch 与 sentencepiece）的依赖，做了等价的 ONNX 版 `all-MiniLM-L6-v2`，代码用来生成/验证模型的源在 chroma-core 的 onnx-embedding 仓库。模型本身是 BERT 结构的 6 层小型模型（类名 `L6_V2` 即 layer 6 v2 之意），输出 384 维向量（对 `all-MiniLM-L6-v2` 的常识性描述，类里不存维度常量，维度由推理输出决定）。

**第四，配置只需保存「用默认」，不需要存模型细节。** `get_config()` 返回空字典，`name()` 返回 `"default"`，重建时无需下载即可构造空壳实例；`validate_embedding_function_conflict_on_create/get` 把名字 `"default"` 视作「未指定」，因此显式传入默认函数不会与配置里的函数冲突。

### 它不解决什么

**其一，不保证首次离线可用。** 模型在 `~/.cache/chroma/onnx_models/all-MiniLM-L6-v2/onnx` 下，没有就要连 `chroma-onnx-models.s3.amazonaws.com` 下载。真正「离线可用」只在模型文件已缓存、依赖已安装之后成立；更准确说它是「不依赖外部推理服务」。源码里 `DOWNLOAD_PATH` 是 `Path.home() / ".cache" / "chroma" / "onnx_models" / MODEL_NAME`，没有跟随环境变量迁移。

**其二，不做长文档截断或分块。** 分词器开了截断与填充到 256，但 `_forward` 又检查 `len(doc_tokens.ids) > self.max_tokens()` 就抛 `ValueError`。两条同时存在意味着超出 256 的输入会被显式拒绝，而不是静默截断。需要长约 256 token 的文档要先行切分。

**其三，不是异步推理，也不批量跨调用缓存。** 每次 `__call__` 都新建一个 `ONNXMiniLM_L6_V2()`（默认路径的 `DefaultEmbeddingFunction.__call__` 里 `ONNXMiniLM_L6_V2()(input)`），实例内部的 `cached_property` 只在这个一次性实例生命周期里有效；模型文件存在磁盘上，但 ONNX `InferenceSession` 并不跨调用复用。想复用会话应直接持有 `ONNXMiniLM_L6_V2` 实例而不是依赖默认壳。

**其四，不保证用了最快的后端。** `preferred_providers` 为空时取 `onnxruntime` 会话全部可用 providers；其中若有 `CoreMLExecutionProvider` 会在构造时从列表中移除，理由是它优化得不如 CPU。

### 上下游是谁

上游是 `CollectionCommon`：构造集合时 `embedding_function` 默认值就是 `DefaultEmbeddingFunction()` 实例；`_embed(input, is_query)` 第一层分支用 `not isinstance(self._embedding_function, DefaultEmbeddingFunction)` 把它排除，于是优先去找 `configuration.get("embedding_function")` 或 schema 里的嵌入函数，都没有才回落到它并调 `__call__`（没有区分查询编码，默认模型两侧是一样的）。下游是 `ONNXMiniLM_L6_V2`：Tokenizer（HuggingFace `tokenizers` 库，来自 `tokenizer.json`）、ONNX Runtime 的 `InferenceSession`（加载 `model.onnx`）、以及 `tqdm` 进度条与 `httpx` 流式下载。注册表条目 `"onnx_mini_lm_l6_v2"` 对应直接使用 `ONNXMiniLM_L6_V2` 类，`"default"` 对应这个薄壳。

<figure class="wiki-viz" data-viz="chroma-default-onnx-lazy" data-kind="tree-ops" data-title="DefaultEmbeddingFunction 首次调用：沿结构逐层访问到的节点"></figure>

## 数据结构长什么样

### `DefaultEmbeddingFunction` 壳类与 `ONNXMiniLM_L6_V2` 的关系

两者不是父子关系：`DefaultEmbeddingFunction` 继承 `EmbeddingFunction[Documents]`，`ONNXMiniLM_L6_V2` 也继承 `EmbeddingFunction[Documents]`，但壳类并不保存一个 `ONNXMiniLM_L6_V2` 字段，而是在 `__call__` 里每次现导入、现实例化、现调用。因此「默认函数」实例上没有 `model`、`tokenizer` 或 `_preferred_providers` 这些字段，只有协议约定；想访问它们必须自己构造 `ONNXMiniLM_L6_V2`。两个类在注册表里各占一个名字：`"default"` 与 `"onnx_mini_lm_l6_v2"`。

### 类级常量：模型的身份与位置

`ONNXMiniLM_L6_V2` 定义了若干类属性，把「这个模型是谁、从哪来、放哪」写死：

| 常量 | 值 | 含义 |
|---|---|---|
| `MODEL_NAME` | `"all-MiniLM-L6-v2"` | 目录名与模型名 |
| `DOWNLOAD_PATH` | `Path.home() / ".cache" / "chroma" / "onnx_models" / MODEL_NAME` | 解压父目录 |
| `EXTRACTED_FOLDER_NAME` | `"onnx"` | 解压子目录，实际文件在 `DOWNLOAD_PATH/onnx` |
| `ARCHIVE_FILENAME` | `"onnx.tar.gz"` | 下载的归档名，位于 `DOWNLOAD_PATH` 下 |
| `MODEL_DOWNLOAD_URL` | `https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz` | 归档地址 |
| `_MODEL_SHA256` | `913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3` | 归档校验和 |

因此磁盘上第一次成功调用后会出现：`onxx.tar.gz` 归档（下载时落盘，校验不符会删掉重试，校验通过后保留）、`onnx/` 子目录下的 `config.json`、`model.onnx`、`special_tokens_map.json`、`tokenizer_config.json`、`tokenizer.json`、`vocab.txt` 六个文件。

### 实例字段

`ONNXMiniLM_L6_V2.__init__(self, preferred_providers=None)` 只存一个可配置字段 `self._preferred_providers`（列表或 `None`）；构造函数还校验：若非空，每项必须是字符串，否则 `ValueError("Preferred providers must be a list of strings")`；若列表内有重复项（比较 `len(set(...))`），`ValueError("Preferred providers must be unique")`。随后依次导入 `onnxruntime`、`tokenizers` 的 `Tokenizer`、`tqdm` 的 `tqdm`，任一缺失抛 `ValueError`，错误消息给出 `pip install ...` 提示。这三个模块存为实例属性 `self.ort`、`self.Tokenizer`、`self.tqdm`。

两个延迟属性用 `functools.cached_property` 声明：`tokenizer` 读 `os.path.join(DOWNLOAD_PATH, "onnx", "tokenizer.json")` 调 `Tokenizer.from_file`，然后 `enable_truncation(max_length=256)` 与 `enable_padding(pad_id=0, pad_token="[PAD]", length=256)`；`model` 取可用 providers（若 `_preferred_providers` 为空则赋值 `self.ort.get_available_providers()`；若非空但其不是可用集合的子集，抛 `ValueError("Preferred providers must be subset of available providers: ...")`），设置 `SessionOptions()` 的 `log_severity_level = 3` 与 `graph_optimization_level = ORT_ENABLE_ALL`，剔除 `CoreMLExecutionProvider`，最后 `InferenceSession(join(DOWNLOAD_PATH, "onnx", "model.onnx"), providers=..., sess_options=so)`。

### 默认函数壳的字段与名字

`DefaultEmbeddingFunction` 没有自定义字段，只用基类 `__call__` 包装。`name()` 静态方法返回字符串 `"default"`，`get_config()` 返回 `{}`，`max_tokens()` 返回整数 `256`，`build_from_config(config)` 先 `validate_config(config)`（空实现）再 `return DefaultEmbeddingFunction()`。`__init__` 仅在 `is_thin_client` 为真时直接返回。

### 运行期可变的三个位置

上表是类级只读常量。调用过程中真正变化的状态只有三处，且都挂在某一个 `ONNXMiniLM_L6_V2` 实例上：`_preferred_providers` 在首次访问 `model` 时若原为 `None` 会被替换成 `onnxruntime` 的可用 providers 列表；`tokenizer` 与 `model` 这两个 `cached_property` 在首次访问前不在实例字典里，访问后各留下一个已构造对象；`__call__` 的返回是新建的 `list[np.ndarray]`，不被保存到实例。磁盘侧的 `~/.cache` 目录不是类属性而是用户主目录推导的路径，多用户共用一台机器时每个用户各有自己的缓存，互不共享。

### `_forward` 中 ONNX 输入张量的形状

一次推理批次（最多 32 条）被组织成三个 `int64` 数组：`input_ids` 形状 `[batch, seq_len]` 来自每条分词后的 `e.ids`；`attention_mask` 同形来自 `e.attention_mask`；`token_type_ids` 由每条的 `np.zeros(len(e), dtype=np.int64)` 组成（因为单句任务没有句对）。它们打包成 `onnx_input` 字典传给 `self.model.run(None, onnx_input)`；取 `model_output[0]` 作为 `last_hidden_state`。随后把 `attention_mask` 扩维为 `[batch, seq_len, 1]` 并广播到隐藏状态形状，`np.sum(last_hidden_state * input_mask_expanded, 1) / np.clip(input_mask_expanded.sum(1), a_min=1e-9, a_max=None)` 做带掩码的均值池化；结果经 `self._normalize(embeddings).astype(np.float32)`，`_normalize` 用 `np.linalg.norm(v, axis=1)` 并把零范数替换为 `1e-12` 防除零。所有批次的数组 `np.concatenate` 后返回二维数组；`__call__` 再逐行包成 `np.array(embedding, dtype=np.float32)` 的列表，交给基类 `__init_subclass__` 的 `normalize_embeddings`/`validate_embeddings`（已是 `list[ndarray]`，直接通过）。

<figure class="wiki-viz" data-viz="chroma-default-download-bytes" data-kind="state-diff" data-title="DefaultEmbeddingFunction 首次调用前后：缓存目录与实例状态逐块对比"></figure>

## 怎么实现的

### 依赖导入与构造校验

`ONNXMiniLM_L6_V2.__init__` 开头把 `preferred_providers` 的合法性检查放在导入依赖之前，所以即使没装依赖，传重复或非字符串也能先几何报错。导入三个包各用 try/except 抛 `ValueError`，这样报错文本统一而明确（例如 `"The onnxruntime python package is not installed. Please install it with `pip install onnxruntime`"`）。注意构造函数仍然需要 `httpx` 与 `tenacity` 在模块顶层可用：模块顶部 `import httpx`、`from tenacity import retry, ...`，缺这两者导入模块就失败，与实例构造校验无关。

### 下载的三次重试与失败语义

`_download` 装饰了 tenacity：`@retry(reraise=True, stop=stop_after_attempt(3), wait=wait_random(min=1, max=3), retry=retry_if_exception(lambda e: "does not match expected SHA256" in str(e)))`。也就是最多三次尝试，每次重试前随机等 1–3 秒，只对「校验和不匹配」这一个异常消息重试，网络异常直接抛出；用尽后原样抛出（`reraise=True`）。下载主体用 `httpx.stream("GET", url)` 流式读取，`content-length` 头取总字节给 `tqdm` 显示进度；每次 `iter_bytes(chunk_size=1024)` 写盘并 `bar.update(size)`。写完后调 `_verify_sha256(fname, self._MODEL_SHA256)`：分块 `f.read(4096)` 更新 `hashlib.sha256`，最后 `hexdigest()` 比较；不等则 `os.remove(fname)` 再抛 `ValueError("Downloaded file ... does not match expected SHA256 hash. Corrupted download or malicious file.")`。

### 缺失判定：六个文件全部存在才算齐

`_download_model_if_not_exists()` 先列 `onnx_files` 六个文件名，逐个检查 `DOWNLOAD_PATH/onnx/<name>` 是否存在，任一缺失就把 `onnx_files_exist` 置 `False` 并退出循环。随后 `os.makedirs(DOWNLOAD_PATH, exist_ok=True)`；对归档文件 `DOWNLOAD_PATH/onnx.tar.gz`，若不存在或不通过 `_verify_sha256` 就调用 `_download` 重新拉取。然后 `tarfile.open(..., mode="r:gz")` 打开，Python 3.12+ 用 `tar.extractall(path=DOWNLOAD_PATH, filter="data")`，更老的版本无 filter 直接 `extractall(path=DOWNLOAD_PATH)`。由此产生的后果：即使六个文件齐全，若归档被删也没事；反过来若归档校验不过而文件齐全也不会触发下载（因为判定以六个文件为准）。更新模型时旧归档与新文件的一致性完全依赖 `MODEL_NAME` 路径隔离。

### tokenizer 与 model 的惰性属性

二者是 `cached_property`：首次访问 `self.tokenizer` 时才 `Tokenizer.from_file(...)`，并启用截断 256、填充到 256 到 `pad_id=0`；代码注释解释为何是 256 而非 HF 配置的 128（sentence-transformers 取 256）。首次访问 `self.model` 时，若用户没指定 providers 就把 `get_available_providers()` 赋给 `self._preferred_providers`（带一条 debug 日志说明默认取可用集合）；否则验证其为可用 providers 的子集。会话选项关低告警、开全图优化，再剔除 CoreML 后创建 `InferenceSession`。这里 `self.model` 被访问发生在 `_forward` 第一次跑 `self.model.run(...)`，而 `self.tokenizer` 发生在 `self.tokenizer.encode(d)`，都晚于下载（下载已在 `__call__` 开头完成）。

### 前向推理：分批、校验、池化、归一化

`_forward(documents, batch_size=32)` 按 `range(0, len(documents), batch_size)` 切片，每批 32 条。对每条调 `self.tokenizer.encode(d)`；逐条检查 `len(doc_tokens.ids) > self.max_tokens()`，超过 256 就抛 `ValueError(f"Document length {len(doc_tokens.ids)} is greater than the max tokens {self.max_tokens()}")`。然后组 `input_ids`、`attention_mask`、`token_type_ids` 三个 `int64` 的 `np.array` 并 `model.run`。`model_output[0]` 是 `[batch, seq, hidden]`，广播掩码后对序列维求和除以掩码和（下限 `1e-9` 防除零），得到 `[batch, hidden]` 均值向量；`_normalize` 对每行做 L2 归一（`axis=1` 的范数，零值换成 `1e-12`），再 `astype(np.float32)`，追加进 `all_embeddings`；全部批次后 `np.concatenate` 成 `[n, hidden]`。注意 L2 归一化后点积即余弦相似度，所以 `default_space` 返回 `"cosine"`。

### `__call__` 的顺序与输出形态

`ONNXMiniLM_L6_V2.__call__(input)` 的顺序固定：先 `self._download_model_if_not_exists()`，再 `self._forward(input)`，最后 `[np.array(embedding, dtype=np.float32) for embedding in embeddings]` 转回每行一维数组的列表。`DefaultEmbeddingFunction.__call__` 的写法更薄：每次延迟导入 `ONNXMiniLM_L6_V2` 类、实例化并立即调用，意味着默认路径不给用户控制 `preferred_providers`，也不复用会话；它也绕过了显式持有 `ONNXMiniLM_L6_V2` 时的配置持久化。若要 `get_config`/`build_from_config` 序列化或指定 providers，应在集合构造时显式传 `ONNXMiniLM_L6_V2(preferred_providers=[...])` 实例（其 `name()` 是 `"onnx_mini_lm_l6_v2"`，`get_config()` 返回 `{"preferred_providers": self._preferred_providers}`）。

### 配置校验与更新

`ONNXMiniLM_L6_V2.build_from_config(config)` 从 config 取 `preferred_providers`，直接以关键字返回 `ONNXMiniLM_L6_V2(preferred_providers=preferred_providers)`；`get_config()` 返回 `{"preferred_providers": self._preferred_providers}`；`validate_config_update(old_config, new_config)` 方法体是 `pass`（注释说 providers 可以改）；`validate_config(config)` 是静态方法，调 `chromadb.utils.embedding_functions.schemas` 的 `validate_config_schema(config, "onnx_mini_lm_l6_v2")`。源码模块以该类收尾，路径只在类常量 `DOWNLOAD_PATH` 里给出。

### 与集合层 `_embed` 的特殊约定

`CollectionCommon._embed` 第一层用 `not isinstance(self._embedding_function, DefaultEmbeddingFunction)` 排除默认壳，于是：
- 用户传 `DefaultEmbeddingFunction()` 或完全不传时，`_embed` 先看 `configuration.get("embedding_function")`（若配置 JSON 带了另一个函数，就用它）；
- 再看 schema 里 `keys["#embedding"].float_list.vector_index.config.embedding_function` 或 `defaults…`；
- 都没有才回落到 `self._embedding_function.embed_query(input)`（`is_query=True`）或 `__call__`。对默认壳而言基类 `embed_query` 回落到 `__call__`。

所以「默认模型」不是一个写死的分支，而是「一个优先级最低的实现」；集合里配置了别的函数时，默认壳让位。`validate_embedding_function_conflict_on_create/get` 同样把 `name()=="default"` 视为未指定。`DefaultEmbeddingFunction.max_tokens()` 返回 256，与 `ONNXMiniLM_L6_V2.max_tokens()` 一致，供上层预估输入长度。

<figure class="wiki-viz" data-viz="chroma-default-first-call-cost" data-kind="curve-plot" data-title="DefaultEmbeddingFunction 一次调用的耗时构成：哪些步骤随输入或参数放大、哪些只在首次出现"></figure>

## 一次操作里数据怎么变

下面是一次从空缓存开始的首次 `query` 的完整数据流（假设依赖已装、`query_texts` 一条）：

| 序 | 位置 | 数据变化 |
|---|---|---|
| 1 | `CollectionCommon._embed(input=query_texts, is_query=True)` | `_embedding_function` 是 `DefaultEmbeddingFunction` → 第一层跳过；若 `configuration.get("embedding_function")` 与 schema 都没有函数，则回落到该默认壳，调 `embed_query` → 基类回落 `__call__` |
| 2 | `DefaultEmbeddingFunction.__call__` | 延迟导入 `ONNXMiniLM_L6_V2`，构造一个实例 `ONNXMiniLM_L6_V2()`（仅校验依赖并导入三个模块），立即 `__call__(input)` |
| 3 | `_download_model_if_not_exists` | 检查六文件 → 缺 → `makedirs` → 归档不存在 → `httpx.stream(GET)` 1024 字节分块写 `onnx.tar.gz`，tqdm 更新进度 |
| 4 | `_verify_sha256` | 4 KB 分块算 SHA-256 与 `_MODEL_SHA256` 比较；相等则继续，不等则删归档、抛异常，`_download` 的 tenacity 规则决定是否最多重试到第三次 |
| 5 | `tarfile.open(...).extractall` | 归档解到 `~/.cache/chroma/onnx_models/all-MiniLM-L6-v2/`，出现 `onnx/` 下六个文件 |
| 6 | `_forward` 进入 → `self.tokenizer` 首次访问 | 读 `onnx/tokenizer.json`，启用截断 256、填充到 256；缓存到实例属性 |
| 7 | 逐条 `encode` 并检查长度 | 每条 `ids` 不超过 256 才继续；组 `input_ids`、`attention_mask`、`token_type_ids`（全部 `int64`，长度一致因为 padding 到定长） |
| 8 | `self.model` 首次访问 → `InferenceSession` | 加载 `onnx/model.onnx`，providers 采用 `get_available_providers()`（去 CoreML），设置会话选项；首次会话初始化本身也要耗时可观 |
| 9 | `self.model.run(None, onnx_input)` | 输出 `last_hidden_state` `[batch,256,hidden]`；掩码广播、均值池化、L2 归一、`astype(float32)`，得 `[batch,hidden]`；多批则 `concatenate` 成 `[n,hidden]` |
| 10 | `__call__` 返回前 | 二维数组拆成每行一个 `np.float32` 数组的列表；包在基类 `__init_subclass__` 包装层里过 `normalize_embeddings`/`validate_embeddings`（已是目标形态，直接返回） |
| 11 | 回到集合层 | `_embed` 返回这组向量，后续查询编排用它计算距离；整个流程中模型只在这一个实例里用过，对象随即丢弃，下次调用从第 2 步重来（但第 3、4、5 步因文件已齐不再执行） |

如果用户第二次调用，变化只在第 1、2 步的实例生命周期与第 8 步：会话重新建立（因为上次的实例已丢弃），模型文件不重下。如果换另一个进程，文件在磁盘上共享，仍只需重建会话。

再看一条批量写入的数据流：`collection.add(documents=[d1, d2, ..., d40])`。`_embed_record_set` 识别出第一个可嵌入字段是 `documents` 后调 `_embed(input=documents, is_query=False)`；默认壳命中回落路径并调 `__call__`，再次延迟导入、新建 `ONNXMiniLM_L6_V2()` 实例；`_forward` 把 40 条切成两批（32 条与 8 条），每批分别 tokenize、检查每条不超过 256 token、运行 `model.run`、掩码池化、归一化，最后 `np.concatenate` 得到 `[40, 384]` 的 float32 数组，逐行包成 40 个数组的列表返回给集合。集合把它们写进 AddRequest 的 embeddings 字段，由此之后的段写入与索引构建不再调用任何嵌入函数。若其中第 33 条有 300 个 token，第一批 32 条正常推理，第二批的 tokenize 检查抛出 `ValueError`；但它发生前模型下载、会话建立、第一批前向都已经完成——错误发生得比预期晚，因为长度检查是在编码后逐条进行的，不是在一开始统一预检。

若把默认壳派生一次：`class MyDefault(DefaultEmbeddingFunction): pass`，它仍是 `DefaultEmbeddingFunction` 的 `isinstance`，`_embed` 依旧把它排除在第一层外；它若不重写 `__call__`，行为不变。反过来若给默认壳传入用户自定义的 providers，它也没有参数入口——构造签名只有 `self`；需要 providers 时请直接用 `ONNXMiniLM_L6_V2`。

<figure class="wiki-viz" data-viz="chroma-default-cost-tradeoff" data-kind="curve-plot" data-title="DefaultEmbeddingFunction 随参数变化的取舍：批大小与批次数的关系，以及三条源码硬边界"></figure>

## 关键取舍

### 用 ONNX 代替 PyTorch

去掉 sentence-transformers、pytorch、sentencepiece 依赖换来更小的安装体积与更轻的推理栈，代价是要自己实现分词后的前向：掩码、池化、归一化全部由 `_forward` 与 `_normalize` 手写。它对 `all-MiniLM-L6-v2` 的结果与参考实现一致，前提是用了官方发布并校验哈希的 ONNX 文件。

### 惰性下载与校验优先

不在导入时下载，避免仅 `import chromadb` 就耗带宽；把 `tokenizer` 与 `model` 设成 `cached_property`，避免仅仅实例化就加载模型。下载先校验归档 SHA-256，校验通过才解压，解压用 Python 3.12 的 `filter="data"` 防路径穿越；旧版本没有过滤器是已知取舍。重试只针对校验和不匹配，因为网络错误由 httpx/调用方处理，而重复下载损坏文件无意义。

### 六文件齐全判定而非校验每次

运行时只判存在不验哈希：完整的六文件即认为模型可用，不再对解压后的每个文件重新算哈希。好处是每次冷启动检查很快，代价是被本地篡改的文件不会被告警。

### 默认壳每次新建实例

`DefaultEmbeddingFunction.__call__` 每次 `ONNXMiniLM_L6_V2()` 新建并调用——简单到没有任何全局状态需要清理，线程安全面最小（每个调用各自的实例、各自的会话），但牺牲了会话复用。如果批量或高频用默认模型，应在集合构造时显式传入自建的 `ONNXMiniLM_L6_V2` 实例，让 `_embed` 直接调它，从而在同一实例上复用 `model` 与 `tokenizer` 的 `cached_property`。

## 边界与常见误解

**误解一：默认嵌入是网络 API。** 不是。它只下载模型归档，推理在本地 onnxruntime 中进行；网络来源是 `chroma-onnx-models.s3.amazonaws.com`，与 OpenAI 等服务无关。

**误解二：第一次调用慢是集合建索引慢。** 第一次等待主要来自下载归档、解压、构建 Tokenizer 与 ONNX 会话；HNSW 构建在集合写入后才发生，与嵌入模型下载是两条耗时线路。

**误解三：默认函数会把模型配置写进集合配置。** `DefaultEmbeddingFunction.get_config()` 返回 `{}`，`name()` 为 `"default"`，集合配置里只出现名字；模型路径、providers 不在配置里。想持久化 providers 得用 `ONNXMiniLM_L6_V2` 类名 `"onnx_mini_lm_l6_v2"`。

**误解四：超出 256 token 的文档会被静默截断。** 虽然 Tokenizer 启用了 `enable_truncation(max_length=256)`，但 `_forward` 在编码后检查 `len(doc_tokens.ids) > max_tokens()` 抛 `ValueError`；先触发的是一句话里的长度异常，需要自行切分文档。

**误解五：`preferred_providers` 写什么都会生效。** 不在 `onnxruntime.get_available_providers()` 内的值会在首次访问 `self.model` 时抛 `ValueError`；`CoreMLExecutionProvider` 即使可用也会被从列表里移除。

**误解六：下载失败三次是因为三次都在重试网络。** 重试条件仅匹配异常信息里的 `"does not match expected SHA256"`；其他异常（断网、DNS 失败、HTTP 错误）当次即抛。

**误解七：以为默认模型能处理任意长度的文档。** 分词器的 `enable_truncation(max_length=256)` 与 `_forward` 里的长度检查同时存在：前者是 TensorFlow 风格截断配置，后者在编码后以 `len(doc_tokens.ids) > max_tokens()` 显式抛 `ValueError`，不要在业务上依赖静默截断。

**误解八：以为指定了 `preferred_providers` 就会永远跳过不可用项。** 代码不做过滤，而是在首次访问 `model` 时用 `set(self._preferred_providers).issubset(set(self.ort.get_available_providers()))` 断言，不满足直接抛 `ValueError`；`CoreMLExecutionProvider` 是唯一会被主动剔除的一项。

**误解九：以为多个进程共用内存里的模型。** 磁盘缓存共享，但 `InferenceSession` 与分词器按实例缓存在进程内存里；每个新进程、乃至默认壳的每次调用各自建立会话。想共享请把 `DefaultEmbeddingFunction` 换成显式持有的 `ONNXMiniLM_L6_V2` 实例，并在同一进程内复用该集合对象。

**误解十：以为 `name()` 的 `"default"` 与 `"onnx_mini_lm_l6_v2"` 配置可互换。** 两者在配置里被当作不同的嵌入函数名：前者配置为空字典、无 providers 可写，后者配置为 `{"preferred_providers": [...]}`；`validate_embedding_function_conflict_*` 用名字比较，混用会被判为冲突或造成重建时找不到对应参数。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `chromadb/api/types.py` | `DefaultEmbeddingFunction` | 默认壳：`name`、`get_config`、`build_from_config`、`max_tokens`、`__call__` |
| `chromadb/utils/embedding_functions/onnx_mini_lm_l6_v2.py` | `ONNXMiniLM_L6_V2` | 模型类与全部类常量 |
| 同上 | `_verify_sha256` | 4 KB 分块 SHA-256 |
| 同上 | `_download` | tenacity 三次重试、`httpx.stream` 分块写盘 |
| 同上 | `_download_model_if_not_exists` | 六文件检查、归档校验、tarfile 解压 |
| 同上 | `tokenizer` / `model` | 惰性加载分词器与 ONNX 会话 |
| 同上 | `_forward` / `_normalize` | 分批前向、长度校验、掩码均值池化、L2 归一 |
| `chromadb/api/models/CollectionCommon.py` | `CollectionCommon._embed` | 把默认壳排在配置与 schema 之后 |
| `chromadb/utils/embedding_functions/schemas/__init__.py` | `validate_config_schema` | ONNX 配置的 JSON Schema 校验入口 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`chromadb/utils/embedding_functions/onnx_mini_lm_l6_v2.py`。
- [ONNX 模型生成仓库](https://github.com/chroma-core/onnx-embedding)：源码注释指向的模型生成与验证工程。
- [Hugging Face：all-MiniLM-L6-v2](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2)：默认模型的原始 Sentence-Transformers 版本。
- [ONNX Runtime 文档](https://onnxruntime.ai/docs/)：`InferenceSession`、`SessionOptions` 与 Execution Providers。
- [Python 官方文档：functools.cached_property](https://docs.python.org/3/library/functools.html#functools.cached_property)：惰性属性语义。
- [Chroma 文档：嵌入函数](https://docs.trychroma.com/docs/embeddings/embedding-functions)：默认嵌入函数与配置的用法。

## 与主核 / AI 的关系

主核（`engine/db/`）若要内置「文本直接建向量索引」，Chroma 的 ONNX 路径展示了三条可借鉴的做法。其一，**默认模型是可选依赖与延迟下载**：导入包不引入权重，只在第一次真正编码时拉取，并按 SHA-256 校验归档；对离线部署，把模型预置到缓存目录即可，文档要写清目录结构与六个文件名。其二，**分词与模型会话应当独立缓存并可在同实例复用**：`cached_property` 在默认壳的一次性调用里看不到收益，若主核提供持久嵌入器，应把一次调用内的复用升级为进程内复用，并允许指定 Execution Providers。其三，**长度与维度约定要显式**：256 token 上限、384 维输出、L2 归一化都应与集合或索引的配置对齐，避免换模型后出现向量不可比。

对 AI 工程的启示：小模型 + 本地 ONNX + 哈希校验是「默认可用」的实用组合；但文档里若只说「离线可用」会误导人，准确的表述是「推理离线、权重可按需下载、缓存后可完全断网」。另外要区分「框架层的默认」与「优先级最低的实现」：Chroma 通过 `isinstance(..., DefaultEmbeddingFunction)` 把默认函数降级为兜底，让集合配置与 schema 有机会覆盖它，这种「默认不是硬编码而是可覆盖的回退」是值得复用的设计。
