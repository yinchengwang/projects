---
project: colbert
feature: colbert-model
title: ColBERT 模型骨架
page_type: feature
schema_version: 1
refs:
  - path: colbert/modeling/colbert.py
    symbols: [ColBERT, query, doc, mask, forward, compute_ib_loss, nway]
  - path: colbert/modeling/base_colbert.py
    symbols: [BaseColBERT, class_factory, bert, linear]
  - path: colbert/modeling/hf_colbert.py
    symbols: [HF_ColBERT, LM]
---
## 一句话职责

定义一个把 BERT 类模型改造成「词级向量编码器」的模型骨架：查询走 `query`、文档走 `doc`，训练时按 `nway` 组装正负例并算 in-batch negatives 损失。

## 机制是什么

**`ColBERT` 自己不实现 Transformer**，它站在 `BaseColBERT` 的肩上，而 `BaseColBERT` 又用 `class_factory` 在 HuggingFace 模型外面套一层薄壳。三层分工：

- **`class_factory(name_or_path)`**（`hf_colbert.py`）：读 `AutoConfig.from_pretrained(..., trust_remote_code=True)`，用 `base_class_mapping` / `model_object_mapping` 把 `bert-base-uncased`、`roberta-base`、`xlm-roberta-base`、`electra`、`mdeberta-v3` 等映射到对应的 `PreTrainedModel` 与 `Model`；若 config 有 `auto_map`，则走 `get_class_from_dynamic_module` 支持远程自定义模型。它返回一个**内部类 `HF_ColBERT(pretrained_class_object)`**，docstring 说这是「Shallow wrapper around HuggingFace transformers」，新增参数都定义在这一层，以保证 `{from,save}_pretrained` 和 `init_weights` 正确作用。
- **`BaseColBERT(torch.nn.Module)`**：docstring 说自己是「Shallow module that wraps the ColBERT parameters, custom configuration, and underlying tokenizer」。它用 `from_existing(load_from_checkpoint(...), colbert_config)` 组装配置，用 `self.model = HF_ColBERT.from_pretrained(...)` 加载模型，`self.raw_tokenizer = AutoTokenizer.from_pretrained(...)`，然后 `self.eval()`——**evaluation mode 是默认**。它用属性 `bert` / `linear` / `device` / `score_scaler` 把内部模型能力暴露出去。
- **`ColBERT(BaseColBERT)`**：docstring「handles the basic encoding and scoring operations in ColBERT. It is used for training」。`__init__` 用 `colbert_config.total_visible_gpus > 0` 设 `self.use_gpu`，若 `mask_punctuation` 为真则构造 `self.skiplist`（把 `string.punctuation` 每个符号及其 token id 都列为跳过项），并记下 `self.pad_token = self.raw_tokenizer.pad_token_id`。

**核心洞见：查询与文档走不同掩码策略。** `query` 用 `self.mask(input_ids, skiplist=[])`——**查询端的标点不屏蔽**；`doc` 用 `self.mask(input_ids, skiplist=self.skiplist)`——**文档端标点被屏蔽**。

## 怎么实现的

**`query(input_ids, attention_mask)`** 把输入搬到 `self.device`，`Q = self.bert(input_ids, attention_mask=attention_mask)[0]`，过 `self.linear(Q)` 投影到 `dim` 维，再按 mask 置零并用 `torch.nn.functional.normalize(Q, p=2, dim=2)` 做 L2 归一化返回。

**`doc(input_ids, attention_mask, keep_dims=True)`** 先断言 `keep_dims in [True, False, 'return_mask']`，取 `D = self.bert(...)[0]` 过 `linear` 后乘 mask 并归一化。**GPU 下 `D = D.half()`**——文档向量在模型出口就降到半精度。然后按 `keep_dims` 三分支：`False` 时转成 CPU 并按 mask 把每个 passage 压成变长列表 `[d[mask[idx]] for idx, d in enumerate(D)]`；`'return_mask'` 时返回 `(D, mask.bool())`；`True` 时直接返回张量。

**`mask` 方法极简**：`[[(x not in skiplist) and (x != self.pad_token) for x in d] for d in input_ids.cpu().tolist()]`——**同时排除 skiplist 与 pad token**。

**训练前向 `forward(Q, D)`** 把查询和文档分别编码（`D, D_mask = self.doc(*D, keep_dims='return_mask')`），然后 `Q_duplicated = Q.repeat_interleave(self.colbert_config.nway, dim=0).contiguous()`——**每个查询按 nway 复制，对应同批的正负文档**，再 `scores = self.score(Q_duplicated, D, D_mask)`。`self.score` 在 `similarity == 'l2'` 时手写 `(-1.0 * ((Q.unsqueeze(2) - D_padded.unsqueeze(1))**2).sum(-1)).max(-1).values.sum(-1)`（负平方欧氏距离的 MaxSim），否则委托 `colbert_score`。若 `use_ib_negatives`，额外返回 `compute_ib_loss`。

**`compute_ib_loss` 是 in-batch negatives 的标准套路加一个陷阱排除**：先算全量 `(Q, D)` 分数矩阵，经 `colbert_score_reduce`，再把「自己和同 nway 组的正例」从负例列表里剔除（`all_except_self_negatives` 用两段 `range` 拼出每个 query 的负例下标），最后对每行做 `CrossEntropyLoss`，标签是 `torch.arange(0, Q.size(0)) * nway`——**每个查询的正例在其 nway 块的首位**。

**扩展加载的纪律写在 `try_load_torch_extensions`：条件 `if hasattr(cls, "loaded_extensions") or use_gpu: return`——GPU 不加载分段 MaxSim 扩展，只有 CPU 才 `load(name="segmented_maxsim_cpp", ...)`， verbose 由环境变量 `COLBERT_LOAD_TORCH_EXTENSION_VERBOSE` 控制。**

## 关键取舍

**源码事实：** `colbert/modeling/colbert.py`（202 行）中，`__init__` 构造 `skiplist` 的条件是 `colbert_config.mask_punctuation`，`self.use_gpu = colbert_config.total_visible_gpus > 0`；`query` 用 `skiplist=[]`，`doc` 用 `skiplist=self.skiplist` 并 `D.half()`；`forward` 用 `Q.repeat_interleave(nway, dim=0)`；`compute_ib_loss` 注释自承「TODO: Organize the code below! Quite messy」。`BaseColBERT`（120 行）docstring 说「evaluation mode is the default」，`save` 断言路径不能以 `.dnn` 结尾。

**架构推论：** 「查询不屏蔽标点、文档屏蔽标点」是**非对称预处理**：文档里标点往往是无信息噪声，查询里标点可能携带意图。

**架构推论：** 「GPU 半精度、CPU 全精度」是**精度换吞吐**：文档向量占索引主体，GPU 上降半精度直接减半显存。

**架构推论：** 「nway 复制 + 首位正例标签」是**把对比学习编码进 batch 布局**：损失计算不需要显式正负例掩码矩阵。

**架构推论：** 「模型包装分三层」是**把 HF 生态适配与 ColBERT 特有逻辑隔离**：换基础模型只动 `class_factory` 的映射表。

**而有一处主核明显更强：「模型/配置的版本要能闭环追溯」。** `save` 写入 `artifact.metadata` 与 tokenizer，但 `compute_ib_loss` 代码里留着「TODO: Quite messy」，训练细节的可解释性弱；主核的 catalog + WAL + `get_metadata_only()` 版本戳形成了完整的「这次构建用了什么配置」的闭环。

对 agent 工程最直接的价值有五条。其一，**「非对称预处理要显式表达」**：查询与文档用不同掩码策略。其二，**「精度按部件分级」**：主体存储降精度、计算端按需升回。其三，**「对比学习编码进 batch 布局」**：减少运行时分支。其四，**「第三方模型适配收敛到工厂」**：换底座不动主逻辑。其五，**「训练路径的整洁度也是可维护性」**： messy 的 loss 代码要标注而不是放任。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `colbert/modeling/colbert.py` | `ColBERT` | 词级编码器与训练前向（202 行） |
| `colbert/modeling/colbert.py` | `query` / `doc` | 查询/文档编码（不同掩码策略） |
| `colbert/modeling/colbert.py` | `mask` / `skiplist` | 标点与 padding 掩码 |
| `colbert/modeling/colbert.py` | `forward` / `compute_ib_loss` | nway 组装与 in-batch negatives |
| `colbert/modeling/base_colbert.py` | `BaseColBERT` | 参数/配置/tokenizer 的薄包装（120 行） |
| `colbert/modeling/hf_colbert.py` | `HF_ColBERT` / `class_factory` | HF 模型类工厂与线性投影层 |

## 参考

- [ColBERT 论文（arXiv:2004.12832）](https://arxiv.org/abs/2004.12832)
- [ColBERT 源码：colbert/modeling/colbert.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/modeling/colbert.py)
- [HuggingFace PreTrainedModel 文档](https://huggingface.co/docs/transformers/main_classes/model)

## 与主核 / AI 的关系

**ColBERT 的模型骨架与主核（多模态数据库内核 `engine/db/`）在「如何把第三方能力包装成自己的一等公民」这个问题上同构**：ColBERT 用 `class_factory` + `BaseColBERT` 把 HF 的 BERT/RoBERTa/XLM-R 变成词级编码器；主核用 SPI（`spi/registry.c`）把不同模态的访问方法注册到统一接口。

**其一，工厂模式对应 SPI 注册表。** `class_factory` 按模型名查 `base_class_mapping` / `model_object_mapping`，像主核按模态 ID 查注册表拿 `IndexAmRoutine`——**「映射表 + 统一接口」让新后端可插拔**。

**其二，非对称预处理对应主核的读写路径分离。** 查询不屏蔽标点、文档屏蔽标点，像主核的 `COPY` 批量导入走 `heap_insert` 与查询走 `heap_scan` 两套路径——**不同用途走不同处理**。

**其三，半精度文档向量对应主核的页面紧凑布局。** `D.half()` 减半存储，像主核 4096 字节定长页 + 变长偏移数组——**存储密度与解码成本权衡**。

**其四，nway batch 布局对应主核的 MVCC 版本链。** 把正负例关系编码进 batch 下标，像主核把版本可见性编码进 `xmin`/`xmax`——**语义编码进数据结构，减少运行时判断**。

**其五，三层包装对应主核的分层门禁。** `class_factory` / `BaseColBERT` / `ColBERT` 分工，像主核 L0-L4 依赖分层——**每层只做一件事**。

**但有一处主核明显更强：「配置来源与版本要闭环」。** 主核 catalog + WAL + `get_metadata_only()` 保留「这次构建用了什么配置、哪个版本」；ColBERT 的 `save` 虽写 `artifact.metadata`，但训练代码里 `compute_ib_loss` 的「Quite messy」TODO 说明训练路径的可解释性不足。

对 agent 工程最直接的价值有五条。其一，**「第三方能力收敛到工厂」**：换底座不动主逻辑。其二，**「读写预处理分离」**：查询与文档走不同掩码。其三，**「存储精度按部件分级」**：主体半精度、计算按需要升回。其四，**「语义编码进布局」**：减少运行时分支。其五，**「可解释性要覆盖训练路径」**：别只解释推理。
