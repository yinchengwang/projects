---
project: flashrag
feature: retriever-utils
page_type: feature
schema_version: 1
title: 检索辅助工具
refs:
  - path: ./flashrag/retriever/utils.py
    symbols: [convert_numpy, judge_zh, load_model, pooling]
---
## 一句话职责

`flashrag/retriever/utils.py`（155 行）是检索器背后的"基础设施层"：它负责把 numpy 类型递归转成可 JSON 序列化的原生类型、判断文本是否中文、按路径加载编码器模型并统一做 `eval()` / `.to(get_device())` / 可选 fp16、以及按三种策略对 transformer 的隐藏状态做池化。它**不负责检索器主体、不负责流水线**——`retriever.py`、`encoder.py`、`judger.py` 都复用这里的函数。这个文件的存在让"检索"与"模型加载/向量后处理"解耦：检索器只关心"拿到查询向量去查索引"，而"查询怎么变成向量"的细节（中文判定、指令前缀、池化策略、图像加载）都收在这里。文件顶部还有一个全局标志 `_has_printed_instruction = False`，注释是 `# trigger instruction print once`，确保"用了什么检索指令"只打印一次，避免批量实验刷屏。

这层的职责可以概括为"把外部世界的杂乱输入变成检索器能用的统一表示"： numpy 分数要变成 JSON 可写类型、任意文本要判断语种、模型目录要变成 `(model, tokenizer)` 二元组、隐藏状态要变成固定长度向量、各种格式的语料要变成带 `contents` 字段的 `datasets.Dataset`。它不碰索引、不执行检索、不拼提示，因此虽然函数名里带着 "retriever"，实际上是被整个项目共享的基础设施——`judger.py` 用 `load_model` 与 `pooling`，`encoder.py` 用 `load_model` / `parse_query` / `pooling` / `parse_image`，`dataset/utils.py` 还有一份独立的 `convert_numpy`。从依赖方向看，这一层处于最底部：它只依赖 `transformers` / `datasets` / `langid` / `PIL` 与同包的 `flashrag.utils.get_device`，不反向依赖任何检索器或流水线类。这种"工具层无状态、只做转换"的分工让检索器实现可以非常薄——`DenseRetriever.load_model()` 只需构造 `Encoder`，而 `Encoder` 内部的四步链路（指令前缀 → 分词 → 前向 → 池化归一化）全部由这些函数拼成。代价是"配置在哪里生效"变得分散：池化策略在 `Config._set_additional_key()` 里推导，在 `retriever.py._check_pooling_method()` 里校验，最终在 `utils.pooling()` 里执行，三处各写一遍，没有单一来源。

从"什么算失败"也能看出这层的定位：`load_corpus()` 遇到不支持的后缀 `raise NotImplementedError("Corpus format not supported!")`；`pooling()` 遇到不支持的方法 `raise NotImplementedError("Pooling method not implemented!")`；但 `judge_zh()` 用 `assert` 检查输入类型、`judge_image()` 对未知类型只警告返回 `False`、`load_corpus()` 找不到 `contents` 与 `text` 时也只警告。**"硬错误"留给真正做不了的事，"软警告"留给"可以猜一个继续跑"的事**——这套错误分级与研究工具包的宽容定位一致，但对生产系统来说，assert 在 `python -O` 下会被优化掉这一点需要特别注意。

## 机制是什么

这层机制可以概括为**"四类小函数 + 一个全局状态"**。

`convert_numpy(obj)` 的 docstring 是「Recursively convert numpy objects in nested dictionaries or lists to native Python types.」。它按类型递归：dict 时 `{k: convert_numpy(v) for k, v in obj.items()}`；list 时 `[convert_numpy(i) for i in obj]`；`np.ndarray` 时 `obj.tolist()`（注释「# Convert numpy arrays to lists」）；`np.integer, np.floating` 时 `obj.item()`（「# Convert numpy scalars to native Python scalars」）；`np.float32` 时 `float(obj)`；其他原样返回。**值得注意的是这个函数在文件里被定义了两次（第 14 行与第 42 行），内容完全相同**——这是一处真实的重复定义，后一次覆盖前一次，行为上没有差别，但说明文件经历过粘贴式修改。它被 `BaseRetriever._save_cache()` 用来把缓存里的 numpy 分数转成 JSON 可写类型，也被 `Item.to_dict()` 从 `flashrag.dataset.utils` 导入的另一份同名函数处理——**项目里有两份独立的 `convert_numpy` 实现**，`dataset.utils` 那份还额外处理 `np.bool_` 与 `np.str_`。

`judge_zh(input_str)` 先 `assert isinstance(input_str, str), input_str`，空串直接 `return False`，然后 `detect_result = langid.classify(input_str)`，`if detect_result[0] == 'zh'` 返回 `True`。**注意它用的是统计语言识别库 `langid`，不是正则**；源码里还保留着被注释掉的备选实现 `#return bool(re.search(r'[\u4e00-\u9fff]', input_str))`——两者语义不同：正则版"只要含一个汉字就算中文"，langid 版"整体判定为中文"。这个判断直接影响 BM25 分词器选择（中文用 `stopwords="zh"`，英文用英文词干化）与编码器指令选择（BGE 中文指令）。

`load_model(model_path, use_fp16=False)` 是四行核心：`model_config = AutoConfig.from_pretrained(model_path, trust_remote_code=True)`、`model = AutoModel.from_pretrained(model_path, trust_remote_code=True)`、`model.eval()`、`model.to(get_device())`；若 `use_fp16` 则 `model = model.half()`；最后 `tokenizer = AutoTokenizer.from_pretrained(model_path, use_fast=True, trust_remote_code=True)`，返回 `(model, tokenizer)`。**`AutoConfig` 被加载但没用上**——这处冗余可能是为了触发自定义配置的远程代码加载（trust_remote_code 的副作用）。`Encoder` 与 `SKRJudger` 都用这个函数加载编码器。

`pooling(pooler_output, last_hidden_state, attention_mask=None, pooling_method="mean")` 实现三种池化。开头有一个降级守卫：若 `last_hidden_state is None` 且方法是 `mean`/`cls`，`warnings.warn('last_hidden_state is None, using pooler_output instead.')` 并把方法改成 `'pooler'`。`mean` 分支用 `last_hidden_state.masked_fill(~attention_mask[..., None].bool(), 0.0)` 把 padding 位置置零，再 `last_hidden.sum(dim=1) / attention_mask.sum(dim=1)[..., None]`——**注意分子分母都是 mask 后的，因此padding token 不参与平均**。`cls` 直接取 `last_hidden_state[:, 0]`。`pooler` 直接返回 `pooler_output`。其他方法 `raise NotImplementedError("Pooling method not implemented!")`。

`parse_query(model_name, query_list, instruction=None, is_query=True)` 是"指令前缀"逻辑：单字符串先包成列表；若显式给了 `instruction` 就 `instruction.strip() + " "`；否则调 `set_default_instruction(model_name, is_query=is_query, is_zh=judge_zh(query_list[0]))`——**注意中文判定只看第一条查询**，整批共享同一指令。`set_default_instruction` 只对两类模型有规则：`"e5" in model_name.lower()` 时 query 加 `"query: "`、passage 加 `"passage: "`；`"bge" in model_name.lower()` 时 query 加中文「为这个句子生成表示以用于检索相关文章：」（若模型名含 zh 或 `is_zh=True`）或英文「Represent this sentence for searching relevant passages: 」。其他模型返回空字符串。**这个"按模型名前缀硬编码指令"的做法是 RAG 研究的现实**：E5/BGE 训练时就带这些前缀，不加会掉点。

`_has_printed_instruction` 在 `parse_query` 里被用作一次性打印开关：第一次调用时，若 `instruction == ""` 则 `warnings.warn('Instruction is not set')`，否则 `print(f"Use `{instruction}` as retreival instruction")`（注意 `retreival` 拼写错误），然后置 `True`——**后续所有调用都不再打印**，无论指令是否变化。

`load_corpus(corpus_path)` 按后缀加载语料：`.jsonl` 用 `datasets.load_dataset('json', ...)`，`.parquet` 用 `datasets.load_dataset('parquet', ...)` 并 `cast_column('image', datasets.Image())`，其他 `raise NotImplementedError("Corpus format not supported!")`。之后有一个宽容分支：`if 'contents' not in corpus.features:` 时尝试 `corpus = corpus.map(lambda x: {"contents": x["text"]})` 并打印「No `contents` field found in corpus, using `text` instead.」，若连 `text` 也没有则 `warnings.warn("No `contents` & `text` field found in corpus.")`。`read_jsonl(file_path)` 是一个 `while True` 生成器，逐行 `json.loads(new_line)` 后 `yield`，读到空行 `if not new_line: return`。

`load_docs(corpus, doc_idxs)` 仅一行 `results = [corpus[int(idx)] for idx in doc_idxs]`——**`int(idx)` 把 numpy 整数索引转成 int**，因为 faiss 返回的 `idxs` 是 numpy 数组。`parse_image(image)` 处理字符串路径或 URL（`requests.get(..., stream=True).raw`）转 `PIL.Image`；`judge_image(x)` 判断是否为可加载图片：字符串以 http 开头或 `os.path.exists` 为真、或本身就是 `Image.Image` 就返回 `True`，否则 `warnings.warn('image type not supported')` 并返回 `False`。

## 怎么实现的

这些函数之间的调用关系揭示了"检索器为何能保持简洁"。

`DenseRetriever.load_model()` 里 `Encoder(model_path=..., pooling_method=..., use_fp16=..., instruction=...)` 最终落到 `Encoder.single_batch_encode()`：先 `parse_query(self.model_name, query_list, self.instruction, is_query)` 加指令前缀，再分词、`.to(get_device())`，然后有 T5 特判——`if "T5" in type(self.model).__name__ or (isinstance(self.model, torch.nn.DataParallel) and "T5" in type(self.model.module).__name__)` 时构造 `decoder_input_ids = torch.zeros((batch, 1), dtype=torch.long)` 并取 `output.last_hidden_state[:, 0, :]`，其他模型才调 `pooling(pooler_output, last_hidden_state, attention_mask, pooling_method)`。最后 `if "dpr" not in self.model_name: query_emb = torch.nn.functional.normalize(query_emb, dim=-1)`，**DPR 模型不归一化**（因为它训练时用的是未归一化的内积），其他模型统一 L2 归一化后 `.astype(np.float32, order="C")` 转成 C 连续数组——`order="C"` 是给 faiss 用的，faiss 要求连续内存布局。这一整条链路里，`utils.py` 提供了 `load_model`、`parse_query`、`pooling`、`get_device` 四个环节。

`DenseRetriever._check_pooling_method()` 与 `pooling()` 构成"双重池化校验"：前者在构造时读模型的 `1_Pooling/config.json` 检查配置一致性（只警告不纠正），后者在运行期真正执行池化。这种"配置期警告 + 运行期执行"的分离是合理的——很多 SentenceTransformer 模型目录里并没有 `1_Pooling/config.json`，所以不能强制校验。

`BM25Retriever` 则只依赖 `judge_zh` 与 `load_corpus` / `load_docs`：语料第一段的 `contents` 交给 `judge_zh`，据此选中文停用词表还是英文 Stemmer。`MultiModalRetriever` 依赖 `parse_image` / `judge_image` 处理图片输入，并在 `load_corpus` 的 parquet 分支里靠 `cast_column('image', datasets.Image())` 得到 PIL 对象。`SKRJudger.encode()` 也用 `pooling(..., "pooler")`——注意它**硬编码 pooler 而不是读配置**，说明这个函数是整个项目共享的"向量化出口"。

`MultiRetrieverRouter` 的缓存序列化依赖 `convert_numpy`：`BaseRetriever._save_cache()` 里 `self.cache = convert_numpy(self.cache)` 后再 `json.dump(..., default=custom_serializer)`，后者专门处理漏网的 `np.float32`（`return float(obj)`，其他类型 `raise TypeError(f"Type {type(obj)} not serializable")`）。**两层防御**说明 numpy 类型在缓存里确实会反复出现（检索分数、文档 id）。

`judge_zh` 用 langid 而非正则的取舍值得强调。langid 是统计分类器，对短文本（比如只有几个字的查询）可能判错，但它能正确处理"中英混合"的整体语种；正则版虽然简单，但"一个汉字就算中文"在中文语境里几乎总为真，对英文语料里偶尔出现的中文引用也会误判。源码保留被注释的正则版，说明作者在这两种策略之间权衡过，最终选了 langid。

`set_default_instruction` 的指令表非常克制：只覆盖 e5 与 bge 两个系列。这意味着用其他检索模型（contriever、dpr、jina）时 `instruction` 为空，`parse_query` 第一次调用会 `warnings.warn('Instruction is not set')`——**这不是错误，而是"该模型不需要指令"的提示**。全局标志让这个警告只出现一次。

`load_corpus` 的 `text` → `contents` 兜底是又一个宽容设计：很多公开语料用 `text` 字段名，FlashRAG 内部统一用 `contents`。`corpus.map()` 会创建新列而不删旧列，因此下游既能用 `contents` 也能用 `text`——`MultiRetrieverRouter.post_process_result()` 在 rerank 分支里就有 `item["contents"] = item["text"]` 的多模态特判，依赖这个字段共存。

## 关键取舍

**源码事实：** `flashrag/retriever/utils.py`（155 行）顶部 `_has_printed_instruction = False  # trigger instruction print once`；`convert_numpy` 在 14 行与 42 行**重复定义两次、内容完全相同**，docstring「Recursively convert numpy objects in nested dictionaries or lists to native Python types.」；`judge_zh` 用 `langid.classify`，保留被注释的 `#return bool(re.search(r'[\u4e00-\u9fff]', input_str))`；`load_model` 里 `AutoConfig.from_pretrained(..., trust_remote_code=True)` 的返回值未被使用；`pooling` 在 `mean` 前若 `last_hidden_state is None` 则警告并降级为 `'pooler'`，`mean` 用 `masked_fill(~attention_mask[..., None].bool(), 0.0)`；`set_default_instruction` 只对 e5（`query: ` / `passage: `）与 bge（中文「为这个句子生成表示以用于检索相关文章：」/ 英文「Represent this sentence for searching relevant passages: 」）有规则；`parse_query` 只用 `judge_zh(query_list[0])` 判整批语种，首次打印 `Use `{instruction}` as retreival instruction`（`retreival` 拼写错误）或警告 `Instruction is not set`；`load_corpus` 在缺 `contents` 时打印「No `contents` field found in corpus, using `text` instead.」并 `corpus.map(...)`；`load_docs` 用 `corpus[int(idx)]`；`judge_image` 对不支持类型警告「image type not supported」。`flashrag/retriever/encoder.py` 在 `single_batch_encode` 里对 T5 特判、`if "dpr" not in self.model_name` 才归一化、`.astype(np.float32, order="C")`。

**架构推论：** "重复定义 `convert_numpy`"是无害但危险的——两份内容目前一致，未来若只改一份，行为取决于哪份被 import，会造成极难定位的不一致。

**架构推论：** "按模型名硬编码指令前缀"是研究工具包的务实做法，但它把模型特定知识散落在工具函数里，新增模型系列时必须改这里，否则静默掉点。

**架构推论：** "整批共享首条查询的语种判定"在混合语种批量里会出错（第一条是中文、后面是英文时全批加中文指令）。

**架构推论：** "字段兜底与类型兜底密集"说明这套工具面对的是格式混乱的真实研究数据；宽容降低了接入成本，但让"输入到底是什么"变得模糊。

**架构推论：** "一次性打印开关"避免了日志刷屏，却也意味着指令在实验过程中若发生变化不会再次提示——**监督只发生在第一次**。

**而有一处主核明显更强：**「类型与状态转换要有明确契约」。 PostgreSQL 的 `pg_type` / `pg_cast` 定义了类型之间的转换规则，`toast` 与 `varlena` 处理变长值有精确边界，`pg_stat_activity` 记录会话当前状态；FlashRAG 的 `convert_numpy` 是启发式递归、`pooling` 在缺 hidden state 时静默降级、`judge_zh` 只看第一条就代表整批、指令前缀按名字子串硬编码——这些"能跑就行"的转换缺少类型系统与状态记录，主核在这点上明显更强。

对 agent 工程最直接的五条启示。其一，**类型归一化函数只保留一份**，避免同名多定义漂移。其二，**模型特定知识集中成一张表**，别散落在工具函数里。其三，**批量判定要按样本粒度**，别用首条代表整批。其四，**降级路径要告警且可查询**，别只 warn 一次就沉默。其五，**字段名兜底要有文档**，agent 处理外部数据时才能知道 `text` 与 `contents` 的关系。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `./flashrag/retriever/utils.py` | `convert_numpy` | 递归转 numpy 为原生类型（重复定义两次） |
| `./flashrag/retriever/utils.py` | `judge_zh` | langid 语言判定（保留正则版注释） |
| `./flashrag/retriever/utils.py` | `load_model` | 加载编码器，eval + 设备迁移 + 可选 fp16 |
| `./flashrag/retriever/utils.py` | `pooling` | mean / cls / pooler 三种池化与降级 |
| `./flashrag/retriever/utils.py` | `parse_query` / `set_default_instruction` | 按模型名加 E5/BGE 指令前缀 |
| `./flashrag/retriever/utils.py` | `load_corpus` / `load_docs` / `judge_image` | 语料加载、id 取文档、图片判定 |

## 参考

- [FlashRAG 源码仓库](https://github.com/RUC-NLPIR/FlashRAG)
- [FlashRAG 检索工具源码](https://github.com/RUC-NLPIR/FlashRAG/blob/main/flashrag/retriever/utils.py)
- [langid 语言识别库](https://github.com/saffsd/langid.py)
- [SentenceTransformers 池化文档](https://www.sbert.net/docs/package_reference/sentence_transformer/models.html)

## 与主核 / AI 的关系

辅助工具层解决的是"把外部世界的杂乱输入变成内部统一表示"。主核（`engine/db/`）的输入转换经过类型系统与 catalog 的严格约束，两者的成熟度差距在这层尤其明显。

**其一，`convert_numpy` 对应 PG 的类型转换与 `pg_cast`。** PG 的每种类型转换都有注册规则（隐式/赋值/显式），转换失败会报错；FlashRAG 的递归转换靠 `isinstance` 猜类型，两份重复定义还埋着漂移风险。

**其二，`judge_zh` 对应 PG 的 collation 与文本搜索配置。** 语言判定决定分词与指令，与 PG 用 `lc_collate` / `text search configuration`（`english`、`simple` 等）决定分词同构；PG 的配置可按列指定、可查询，FlashRAG 只看第一条样本。

**其三，`pooling` 降级对应 PG 的索引访问方法回退。** 缺 hidden state 时用 pooler 顶替，与 PG 在索引不可用时退到顺序扫描同构；PG 会在 `EXPLAIN` 中明示回退，FlashRAG 仅 `warnings.warn` 一次。

**其四，`load_corpus` 字段兜底对应 PG 的 `COPY` 列映射。** `text` → `contents` 的自动补列，与 PG 按列名/列序导入 CSV 同构；PG 会校验列数、类型与约束，FlashRAG 的 `corpus.map` 只加列不校验。

**其五，一次性指令打印对应 PG 的 `pg_settings.source` 缺失。** 首次打印指令本意是"让配置可见"，但只打一次意味着后续变更不可见——PG 的 `pg_settings` 是持续可查询的当前视图，这才是"配置可见"的正确形态。

对 agent 工程最直接的价值有五条。其一，**归一化函数单一来源**，拒绝同名重复定义。其二，**语言/格式判定按样本粒度**，别用首条代表整批。其三，**降级要留下可见记录**，不只是首次警告。其四，**模型特定规则集中成表**，新增模型只改一处。其五，**把"一次性提示"升级为"可查询状态"**，agent 才能随时知道当前用了什么指令与池化策略。
