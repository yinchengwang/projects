---
project: flashrag
feature: factory
page_type: feature
schema_version: 1
title: 组件工厂
refs:
  - path: ./flashrag/utils/utils.py
    symbols: [get_dataset, get_generator, get_retriever, get_reranker, get_judger]
---
## 一句话职责

`flashrag/utils/utils.py` 里的五个 `get_*` 函数是 FlashRAG 的"装配台"：它们接收已经算饱的 `Config`，通过 `importlib.import_module` 按名字动态导入类，返回检索器、生成器、重排器、裁判和数据集实例；工厂本身**不解析配置、不实现任何组件算法、不编排流水线**。这种设计把"选择哪一个实现"集中到 166 行代码里，让 `SequentialPipeline.__init__` 只需写 `self.generator = get_generator(config)` 和 `self.retriever = get_retriever(config)`。五个工厂的判断依据并不统一：有的直接读 `config["framework"]` 字符串（`get_generator`），有的读模型的 `config.json` 里的 `architectures[0]` 做架构探测（`get_generator` 判多模态、`get_reranker` 判 Cross/Bi、`get_retriever` 判 clip），有的读 `judger_name` 的子串（`get_judger`），有的按文件后缀逐个试探（`get_dataset`）。这种"多判据混用"是工厂层最显著的真实特征：它不是一张静态的注册表，而是一组针对具体模型生态的启发式分支。工厂还承担了"优雅降级"的职责——`get_retriever` 在 `AutoConfig.from_pretrained` 抛异常时会 fallback 到 `DenseRetriever`；`get_generator` 遇到 tiktoken 不支持的模型名时虽然没有在这里处理，但同一职责在 `PromptTemplate` 和 `OpenaiGenerator` 里都用了 `gpt-3.5-turbo` 兜底。理解这一层，就理解了 FlashRAG 为什么能用一份 YAML 切换 BM25 / E5 / CLIP / vLLM / FastChat / OpenAI 等完全不同的技术栈，而应用代码不用改一行。

从边界看，这五个函数**只做"选择 + 构造"两件事**。它们不做参数校验（`get_judger` 的失败路径是 `assert False`，不是可读异常），不做实例化后的状态管理（缓存、显存、tokenizer 都由组件自己持有），也不记录"为什么选了这个类"。工厂返回的对象与直接手工 `BM25Retriever(config)` 构造出来的对象没有任何区别——工厂的价值在于把散落在调用方的 `if/else` 收敛成一处，让 `SequentialPipeline` 的构造代码可以只有两行。五个函数的判据可以列成一张小表：`get_dataset` 按文件后缀试探；`get_generator` 先看 framework、再看模型 `config.json` 的架构名与键名；`get_retriever` 先看 `use_multi_retriever`、再看方法名、最后看架构名并兜底；`get_reranker` 只看架构名；`get_judger` 只看名字子串。**判据不统一**既是历史积累的结果，也是"研究工具包要快速容纳新论文里的新模型"的必然代价——每篇论文都可能引入一个新的模型系列，硬编码的字符串判断比抽象的能力探测更快落地。代价则是"新增一个模型要改几个地方"没有明确清单，只能靠读源码确认。理解这层，才能解释为什么 FlashRAG 在同一份配置体系下能覆盖如此异构的技术栈，也才能理解它为什么不像成熟框架那样提供统一的组件注册与能力声明。

## 机制是什么

五个工厂共享同一个朴素的模式：**读配置 → 字符串或架构探测 → `getattr(importlib.import_module("flashrag.xxx"), "ClassName")(config)`**。用 `importlib` 而不是模块顶部 `from ... import ...`，目的是避免把所有可选依赖（vllm、fastchat、bm25s、seismic、openai）一次性导入——只有真正选中某个实现时才触发它的依赖。这对研究工具包很关键：用户只跑 BM25 时不需要装 vLLM。

`get_dataset(config)` 是五个里最"物理"的一个：`SUPPORT_FILES = ["jsonl", "json", "parquet"]`，对 `config["split"]` 里的每个 split，按这个顺序拼 `{split}.{file_postfix}`，用 `os.path.exists` 找第一个存在的文件，找到了 `exist_flag = 1` 并 `break`；一个都不存在就 `continue`，因此允许"配置里写了 test/dev，但磁盘上只有 test"这种常见情况而不报错。找到之后还会打印 `Loading {split} dataset from: {split_path}...`。对 `split in ["test","val","dev","train"]` 这四个名字，它把 `config["test_sample_num"]` 与 `config["random_sample"]` 传给 `Dataset` 构造函数；其他名字（例如自定义 split）则不传，从而不做采样。这实际上把"评估集才采样、训练集默认全量"的约定写死在工厂里。

`get_generator(config, **params)` 的分支最有层次：若 `config['framework'] == 'openai'`，直接返回 `OpenaiGenerator`，连本地模型目录都不读；否则打开 `os.path.join(config["generator_model_path"], "config.json")` 读 JSON，取 `arch = model_config['architectures'][0]`，并用 `all(["vision" not in key for key in model_config.keys()])` 判断是不是多模态模型——**注意这是检查键名而不是值**，只要配置里出现任何含 `vision` 的键就判为多模态。判定为多模态就返回 `HFMultiModalGenerator`；否则按 framework 分派：`vllm` → `VLLMGenerator`，`fschat` → `FastChatGenerator`，`hf` 时再看架构名，含 `t5` 或 `bart` 用 `EncoderDecoderGenerator`，其余用 `HFCausalLMGenerator`；全都匹配不上就 `raise NotImplementedError`。

`get_retriever(config)` 先看 `config["use_multi_retriever"]`，为真直接返回 `MultiRetrieverRouter`；否则 `retrieval_method == "bm25"` 走 `BM25Retriever`，`"splade"` 走 `SparseRetriever`；其余情况用 `AutoConfig.from_pretrained(config["retrieval_model_path"])` 取架构，含 `clip` 判为 `MultiModalRetriever`，否则 `DenseRetriever`，而整个 `try` 块外的 `except` 无条件返回 `DenseRetriever`。

## 怎么实现的

`get_reranker(config)` 与 `get_judger(config)` 展示了另外两种判据。前者读 `config["rerank_model_path"]`，用 `AutoConfig.from_pretrained` 取 `architectures[0]`，若小写后含 `forsequenceclassification` 就选 `CrossReranker`，否则选 `BiReranker`——这对应 `reranker.py` 里两种完全不同的打分方式：Cross 把 query 与 doc 拼成对送进 `AutoModelForSequenceClassification`，Bi 用 `Encoder` 分别编码后做矩阵乘。后者更粗暴：`judger_name` 小写后含 `"skr"` 选 `SKRJudger`，含 `"adaptive"` 选 `AdaptiveJudger`，否则执行 `assert False, "No implementation!"`。这里使用的是 `assert` 而不是 `raise`，在 `python -O` 下会被优化掉，是源码里一个真实的健壮性瑕疵。

`utils.py` 里还有三个不属于组件工厂但与"装配"密切相关的工具。`hash_object(o)` 用 `dill.dump` 把任意 Python 对象序列化进 `io.BytesIO`，再用 `hashlib.blake2b` 取摘要，最后 `base58.b58encode(m.digest()).decode()`——这是给缓存键用的"对象级哈希"，比 `str(o)` 稳定得多。`extract_between(text, start_tag, end_tag)` 用 `re.escape` 包住两个标签、`r"(.*?)"` 非贪婪匹配、`flags=re.DOTALL`，有匹配时返回 `matches[-1].strip()`（取最后一个），没有返回 `None`；`extract_between_all` 则返回全部匹配。这两个函数被流水线里的 ReaRAG / 推理解析使用，用于在自由文本里抓结构化片段。`get_device()` 则是一行 `return "cuda" if torch.cuda.is_available() else "cpu"`，被 retriever / generator / encoder 广泛复用——与 `Config._init_device()` 的设备探测是两套独立实现，后者还考虑 `gpu_id` 与 `gpu_num`，前者只看 `torch.cuda.is_available()`。

值得特别指出的是**工厂与配置层的耦合是单向的**：工厂只读配置，从不写回。唯一的例外是 `get_refiner`，虽然它不在 manifest 的五个符号里，但被 `SequentialPipeline` 调用，其逻辑展示了工厂可能有多复杂：内置 `DEFAULT_PATH_DICT` 把 `recomp_abstractive_nq` 等名字映射到 Hugging Face 路径；`refiner_path` 优先用 `config["refiner_model_path"]`，为空才查字典；随后 `AutoConfig.from_pretrained(refiner_path)` 取架构，异常时 `print("Warning", e)` 并把 `model_config, arch = "", ""`；最终按 `"recomp" in refiner_name`（再看 `model_config.model_type == "t5"` 决定抽象式还是抽取式）、`'bert' in arch`、`'t5'/'bart' in arch`、`"lingua" in refiner_name`、`"selective-context" in refiner_name or "sc" in refiner_name`、`"kg-trace" in refiner_name` 这一长串 if/elif 选类，完全不匹配才 `raise ValueError("No implementation!")`。注意源码注释 `# 'arch' is lower-cased above, so match lower-case names here.` 明确提醒了大小写陷阱。

这五个工厂合起来构成一条清晰的原则：**"选择逻辑集中、实现逻辑分散"**。`get_*` 函数是唯一允许"根据配置字符串判断该实例化谁"的地方，组件内部只管自己那一种算法。代价是分支密集、判据不统一（字符串比较 / 架构探测 / 文件后缀 / assert），新增一个模型架构往往要同时改工厂与配置派生层。

## 关键取舍

**源码事实：** `flashrag/utils/utils.py`（196 行）定义 `get_dataset`（9–38 行，docstring「Load dataset from config.」，`SUPPORT_FILES = ["jsonl", "json", "parquet"]`，对 `test/val/dev/train` 传 `sample_num=config["test_sample_num"], random_sample=config["random_sample"]`）；`get_generator`（41–69 行，docstring「Automatically select generator class based on config.」，`framework == 'openai'` 早退，读 `generator_model_path/config.json` 的 `architectures[0]`，用 `all(["vision" not in key for key in model_config.keys()])` 判多模态，hf 分支用 `"t5" in arch.lower() or "bart" in arch.lower()` 区分 EncoderDecoder 与 CausalLM，末尾 `raise NotImplementedError`）；`get_retriever`（72–98 行，docstring 用 `r"""` 写了 Args/Returns，`use_multi_retriever` → `MultiRetrieverRouter`，bm25/splade 特判，`try/except` 兜底 `DenseRetriever`）；`get_reranker`（101–109 行，`"forsequenceclassification" in arch.lower()` 分 Cross/Bi）；`get_judger`（112–119 行，`"skr"`/`"adaptive"` 子串匹配，否则 `assert False, "No implementation!"`）。所有实例化都走 `getattr(importlib.import_module("flashrag.xxx"), "ClassName")(config, ...)`。`hash_object` 用 blake2b + dill + base58；`extract_between` 用 `matches[-1].strip()`。

**架构推论：** "用 `importlib` 延迟导入"让可选依赖按需加载，是研究工具包容纳异构后端的必要手段；代价是静态分析工具看不到真实的类依赖图。

**架构推论：** "判据不统一"意味着工厂是一组历史积累的启发式规则，而不是一张声明式注册表；理解它必须逐分支读源码，不能靠接口文档。

**架构推论：** "异常兜底方向不一致"——`get_retriever` 的 `except` 兜底 `DenseRetriever`，`get_reranker` 无兜底，`get_judger` 用 assert，三种失败姿态会让上层收到完全不同的错误形态。

**架构推论：** "只按架构名与名字子串判断"在模型名不规范时会静默选错类，例如一个不包含 `vision` 键但实际是多模态的配置会被当成纯文本生成器。

**而有一处主核明显更强：**「工厂选择的每一步都要能解释」。 PostgreSQL 有 `EXPLAIN ANALYZE`，能把"为什么选这个索引、这个 Join 顺序"连同估算与实测代价打印出来；FlashRAG 的 `get_retriever` / `get_generator` 只返回一个实例，没有任何"我为什么选它"的记录——用户看到跑的是 `DenseRetriever` 却不知道是因为 `retrieval_method` 不是 bm25/splade、还是因为 `AutoConfig` 抛了异常被 `except` 吞掉。主核的可解释执行路径明显更强。

对 agent 工程最直接的五条启示。其一，**选择逻辑要集中在一层**，组件实现不做自我注册。其二，**延迟导入可选依赖**，agent 不必为没用到的后端付安装与启动成本。其三，**判据要统一成一张表**，名字子串 + 架构探测 + 异常兜底混用会积累隐性行为。其四，**选择结果要可解释**，像 `EXPLAIN` 一样记下"根据什么选了谁"。其五，**失败姿态要一致**，agent 调用工具时最怕同一个错误在三条分支里分别表现为异常、断言和静默降级。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `./flashrag/utils/utils.py` | `get_dataset` | 按 jsonl/json/parquet 顺序找 split 文件并构造 `Dataset` |
| `./flashrag/utils/utils.py` | `get_generator` | openai/多模态/vllm/fschat/hf 五路生成器选择 |
| `./flashrag/utils/utils.py` | `get_retriever` | 多检索器/bm25/splade/多模态/稠密五路检索器选择 |
| `./flashrag/utils/utils.py` | `get_reranker` | 按架构名分 CrossReranker 与 BiReranker |
| `./flashrag/utils/utils.py` | `get_judger` | 按 judger_name 子串选 SKRJudger 或 AdaptiveJudger |
| `./flashrag/utils/utils.py` | `hash_object` | dill + blake2b + base58 的对象哈希（缓存键） |
| `./flashrag/utils/utils.py` | `extract_between` / `extract_between_all` | 文本片段抽取（取最后一个匹配） |
| `./flashrag/utils/utils.py` | `get_device` | 基于 `torch.cuda.is_available()` 的设备探测 |

## 参考

- [FlashRAG 源码仓库](https://github.com/RUC-NLPIR/FlashRAG)
- [FlashRAG 工厂函数源码](https://github.com/RUC-NLPIR/FlashRAG/blob/main/flashrag/utils/utils.py)
- [Python importlib 动态导入文档](https://docs.python.org/3/library/importlib.html)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

工厂层要回答的问题是"给定一份声明，具体创建哪个实现"。主核（`engine/db/`）在索引访问方法、执行算子选择上面对的是完全同构的问题，而且它把选择过程变成了可查询的数据。

**其一，工厂的 `importlib` 延迟导入对应 PG 的访问方法注册表。** PG 把 B-tree/Hash/GiST/GIN/Brin 等索引实现注册进 `pg_am`，规划器按 `amcanorder`、`amcanorderbyop` 等能力标志选择；FlashRAG 用字符串分支直接 `getattr(import_module(...), ClassName)`，没有能力标志，只能靠名字猜。

**其二，多判据混用对应 PG 的多级代价估计。** `get_generator` 先看 framework 再看 config.json 的架构名；`get_reranker` 只看架构名；`get_judger` 只看名字子串。PG 则把选择建立在统计信息（`pg_statistic`）与代价模型上，判据虽然复杂但统一在"代价"这一维度上。

**其三，异常兜底对应 PG 的 plan fallback。** `get_retriever` 的 `try/except` 直接返回 `DenseRetriever`，与 PG 在扩展不可用或代价估算失败时退回顺序扫描同构——但 PG 会在 `EXPLAIN` 里标出实际选了什么，FlashRAG 的兜底是无声的。

**其四，数据集按后缀探测对应 PG 的 `COPY` 格式分派。** `SUPPORT_FILES = ["jsonl","json","parquet"]` 逐个 `os.path.exists` 试探，与 PG 根据文件扩展名/内容决定 CSV/TEXT/BINARY 导入路径同构；PG 会在 `COPY` 失败时给出具体行号与格式错误，FlashRAG 只是 `continue` 跳过不存在的 split。

**其五，工厂不写回配置对应 PG 的 catalog 只读查询。** 五个 `get_*` 都只读 `config`，不改变它；这与规划器查 `pg_class`/`pg_index` 但不修改 catalog 同构。**差别是 PG 的选择依据（统计信息）本身是可见、可刷新的（`ANALYZE`），FlashRAG 的选择依据散落在配置值与模型文件里，无法统一刷新。**

对 agent 工程最直接的五条启示。其一，**组件选择集中在一层**，agent 的工具注册表应统一。其二，**延迟导入可选依赖**，别让 agent 启动加载所有后端。其三，**选择依据要可查询**，像 `pg_am` 的能力标志一样暴露出来。其四，**兜底要留痕**，agent 的降级决策必须能被日志追溯。其五，**判据维度要收敛**，agent 选工具时最好基于统一的"能力描述 + 代价"，而不是散落的字符串判断。
