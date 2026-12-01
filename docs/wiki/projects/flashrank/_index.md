---
project: flashrank
page_type: overview
display_name: FlashRank
repo: https://github.com/PrithivirajDamodaran/FlashRank
license: Apache-2.0
language: Python
stars: 1015
stars_as_of: 2026-11-29
refs:
  - path: flashrank/Ranker.py
    symbols: [Ranker, RerankRequest, rerank]
  - path: flashrank/Config.py
    symbols: [model_file_map, model_url]
---
## 一句话职责

把检索结果在送进 LLM 之前重排一遍的超轻量 Python 库：不依赖 torch/transformers，只用 onnxruntime 在 CPU 上跑 cross-encoder，也支持 listwise 的 GGUF 大模型。

## 机制是什么

**flashrank 的全部实现都压在 `flashrank/` 包的三个文件里**：`Config.py`（21 行）放模型表与下载 URL，`Ranker.py`（250 行）放请求结构、初始化、下载、分词与两条推理路径，`__init__.py`（1 行）只导出 `Ranker` 与 `RerankRequest`。**README 把定位写成「Ultra-lite & Super-fast Python library to add re-ranking to your existing search & retrieval pipelines」**，并强调「No Torch or Transformers needed. Runs on CPU.」——**轻量是它最硬的约束**。

**第一条机制面是「模型注册表 + 双后端分派」。** `Config.model_file_map` 把 7 个模型名映射到具体文件（TinyBERT/MiniLM/MultiBERT/rank-T5/esci 是 `.onnx`，rank_zephyr 是 `.gguf`，miniReranker_arabic 是 `.onnx`）；`default_model` 是 `ms-marco-TinyBERT-L-2-v2`。`Ranker.__init__` 用 `model_name in listwise_rankers` 判断走哪条后端：命中就 `from llama_cpp import Llama` 构造 `self.llm_model`（`n_ctx=max_length`、`n_threads=8`），否则构造 `ort.InferenceSession` 与 tokenizer。**这是「一张表 + 一个集合」完成分派，没有工厂类、没有继承体系**。

**第二条机制面是「HF 直下载 + zip 缓存」。** `Config.model_url` 指向 `huggingface.co/prithivida/flashrank/resolve/main/{}.zip`，`hf_endpoint` 允许用环境变量覆盖；`_prepare_model_dir` 先看 `model_path` 在不在，不在才下载。**惰性准备 + 一次解压，之后只从缓存读**。

**第三条机制面是「双推理路径 + 双分数归一化」。** `rerank` 里 `self.llm_model is not None` 走 listwise：拼 RankGPT 风格的 system/user/assistant 消息，让 LLM 输出 `[n] > [m]` 再按编号回填；否则走 pairwise：把 `(query, passage["text"])` 批量 encode 成 `input_ids`/`attention_mask`/可选 `token_type_ids`，喂 ONNX 拿 logits，**按 `logits.shape[1] == 1` 在 sigmoid 与 softmax 之间切换**，最后写回 `passage["score"]` 并降序排序。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 请求与入口（2 篇）**、**B 模型注册与来源（2 篇）**、**C 缓存与模型准备（2 篇）**、**D 分词与词表（2 篇）**、**E 推理路径（2 篇）**。

**A 组讲「数据进、对象出」。** 请求结构那一篇讲 `RerankRequest` 只有 `query` 与 `passages` 两个字段，`passages` 缺省是 `[]`——**请求载体极小，元数据由调用方自己挂在 dict 里**。初始化那一篇讲 `__init__.py` 的两行导出，以及 `Ranker.__init__` 如何用 `listwise_rankers` 把同一个类岔到 `Llama`（GGUF）或 `InferenceSession`（ONNX）两条后端，还用 `ImportError` 提示 `pip install flashrank[listwise]`。

**B 组讲「描述模型在哪、叫什么」。** 模型注册表那一篇讲 `model_file_map` 的 7 项字面映射与 `default_model` 的选型；Hugging Face 下载源那一篇讲 `hf_endpoint` 的环境变量覆盖、`urljoin` 拼出的 zip URL 模板，以及 `listwise_rankers` 这个只有 `rank_zephyr_7b_v1_full` 的集合如何决定后端分支。

**C 组讲「模型怎么落到本地」。** 缓存目录那一篇讲 `cache_dir` → `model_dir` → `model_path` 三级路径与 `_prepare_model_dir` 的惰性检查；流式下载那一篇讲 `requests.get(..., stream=True)`、`iter_content(chunk_size=8192)` 配 tqdm 进度条、`raise_for_status`、`extractall` 解压与 `os.remove` 清理临时 zip。

**D 组讲「文本怎么变成张量」。** 分词配置那一篇讲 `_get_tokenizer` 读 `config.json`/`tokenizer_config.json`/`special_tokens_map.json`/`tokenizer.json`，用 `min(model_max_length, max_length)` 截断、`pad_token_id` 填充、str 与 dict 两类 token 分别用 `add_special_tokens` 与 `AddedToken(**token)` 注册；词表加载那一篇讲可选 `vocab.txt` 的逐行读取、`OrderedDict` 保序，以及 `ids_to_tokens` 反向映射的重建。

**E 组讲「怎么打分」。** pairwise 那一篇讲 `encode_batch` 批量产 `input_ids`/`type_ids`/`attention_mask`、`use_token_type_ids` 判定、`astype(np.int64)` 后喂 `session.run`，以及 sigmoid/softmax 两种归一化与 `passages.sort(key=..., reverse=True)`；listwise 那一篇讲 `_get_prefix_prompt`/`_get_postfix_prompt` 的 RankGPT 提示词、`result_map` 编号回填与 `create_chat_completion` 的调用。

**盘点范围**：包目录确定为 `flashrank/`（`--src-prefix flashrank`）；4 个 py 文件共 302 行，其中 `Ranker.py` 独占 250 行；README 与 10 张 PNG 不建页。

## 关键取舍

**源码事实：** `setup.py`（30 行）把 `install_requires` 限定为 `tokenizers`、`onnxruntime`、`numpy`、`requests`、`tqdm`，`extras_require={'listwise': ['llama-cpp-python==0.2.76']}`；`Config.py`（21 行）用 `model_file_map` 7 项映射 + `listwise_rankers={'rank_zephyr_7b_v1_full'}`；`Ranker.py`（250 行）的 `rerank` 只有一条 `if self.llm_model is not None` 分支。

**架构推论：** 「默认只装 5 个轻量依赖」把 torch/transformers 完全排除在默认路径外，符合 README 的「No Torch or Transformers needed」。

**架构推论：** 「listwise 作为可选 extra」把 4GB GGUF 的重量挡在普通用户门外，只有需要大上下文时才装 `llama-cpp-python`。

**架构推论：** 「所有机制挤在一个 250 行文件里」换来了极高的可读性，但也意味着没有接口抽象——换后端要改 `rerank` 本体。

**而有一处主核明显更强：** 主核的模块边界由分层门禁强制（L0–L4 依赖方向），flashrank 只有一个大类承载全部职责，**没有可插拔的后端接口**——若要加第三种推理后端，只能继续往 `rerank` 里加分支。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `flashrank/Ranker.py` | `Ranker` | 初始化、分词、下载与两条推理路径（250 行） |
| `flashrank/Ranker.py` | `RerankRequest` | 请求数据结构（15–25 行） |
| `flashrank/Ranker.py` | `rerank` | 批量重排主方法（178 行起） |
| `flashrank/Config.py` | `model_file_map` | 7 项模型文件注册表 |
| `flashrank/Config.py` | `model_url` | HF zip 下载地址模板 |

## 参考

- [flashrank 源码仓库](https://github.com/PrithivirajDamodaran/FlashRank)
- [flashrank 源码：flashrank/Ranker.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Ranker.py)
- [flashrank 源码：flashrank/Config.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Config.py)
- [CrossEncoder 重排论文（arXiv:2309.01431）](https://arxiv.org/abs/2309.01431)

## 与主核 / AI 的关系

flashrank 的「一张注册表 + 一个集合 + 两条推理分支」与主核（多模态数据库内核 `engine/db/`）在「**用配置驱动执行路径**」这个问题上同构。

**「模型注册表」在主核里有精确对应：`catalog/` 的系统目录表与 `pg_settings` 的默认值表。** PG 用 `pg_class` / `pg_attribute` 记录对象元数据，flashrank 用 `model_file_map` 的 7 项 dict 记录「模型名 → 文件名」。**差别是：PG 的 catalog 有事务保护与一致性约束，flashrank 的 dict 是模块级常量，进程启动后不可变**。

**「HF 下载源可覆盖」在主核里对应 `PGDATA` / `unix_socket_directories` 等启动参数。** PG 的 `pg_settings.source` 会标出参数来自 default 还是 config file，flashrank 的 `hf_endpoint` 只在 import 时拍一次环境变量快照，**运行期无从追溯当前用的是哪个源**。

**「缓存目录三级路径」在主核里对应 `data_directory → base/ → relfilenode`。** 两者都是「根 + 逻辑分区 + 具体文件」的层次结构；flashrank 用 `cache_dir / model_name / model_file` 拼路径，PG 用 OID 定位物理文件。

**「按形状分派的 sigmoid/softmax 双归一化」在主核里对应 `CASE WHEN` 与 `pg_proc` 重载。** PG 根据输入类型选择函数实现，flashrank 根据 `logits.shape[1]` 选择归一化公式——**都是运行时分派**，但 flashrank 用 if，PG 用 catalog 解析。

**「listwise 把排序外包给 LLM」在主核里对应 `ORDER BY` 交给 Tuplesort/B-tree。** PG 的排序有确定性保证并能 spill 到 `work_mem` 之外；flashrank 依赖 LLM 遵守提示词格式，**没有完整性校验，也没有滑动窗口**——这是轻量的代价。

对 agent 工程最直接的价值有五条。其一，**资源集中注册**：模型名到文件名只有一处声明。其二，**外部端点可配置**：`HF_ENDPOINT` 让镜像/离线部署无需改源码。其三，**路径拆三级**：根目录、逻辑分区、具体文件，便于替换某一级。其四，**批量推理优先**：`encode_batch` + numpy 矩阵是吞吐关键。其五，**输出要校验**：LLM 排序路径缺编号校验是生产隐患。
