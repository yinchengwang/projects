---
project: ragatouille
feature: triplet-generation
title: 训练三元组生成
page_type: feature
schema_version: 1
refs:
  - path: ragatouille/data/training_data_processor.py
    symbols: [TrainingDataProcessor, _make_individual_triplets, _get_new_negatives, export_training_data, _make_data_map]
---
## 一句话职责

把原始的相关对、带标签对或三元组统一归一成 ColBERT 训练格式 `(query_id, positive_id, negative_id)`，并按配额生成负例、导出三个训练文件。

## 机制是什么

`TrainingDataProcessor`（276 行）是训练数据的「编译器」：输入原始文本对，输出 ColBERT 可读的 id 三元组。

构造时先把 `collection` / `queries` / `negative_miner` 存下来，调 `_make_data_map()`，然后初始化 `training_triplets = []`。`_make_data_map` 用两次 `enumerate` 建立 `query_map: query_text → query_id` 与 `passage_map: passage_text → passage_id`——**文本到 id 的双向转换表**，注意 key 是文本本身（要求文本可哈希且唯一）。

`process_raw_data` 是分派器（24–64 行）：

- `negative_miner is None and mine_hard_negatives` → `ValueError("mine_hard_negatives is True but no negative miner was provided!")`;
- 有 miner 就设 `negative_miner.min_rank = hard_negative_minimum_rank`;
- 按 `data_type` 分到 `_process_raw_pairs` / `_process_raw_labeled_pairs` / `_process_raw_triplets`;
- 最后 `if export: export_training_data(data_dir)`。

## 怎么实现的

三条处理路径都遵循同一骨架：用 `defaultdict(lambda: defaultdict(list))` 把数据按 query 聚合成 `{"positives": [...], "negatives": [...]}`，再按需 `_get_new_negatives`，最后 `_make_individual_triplets`。

**`_get_new_negatives` 的两条路径**（109–134 行）：

- `mine_hard_negatives=True`：`hard_negatives = self.negative_miner.mine_hard_negatives(query)`，过滤掉已在 positives/negatives 的，再 `random.sample(candidates, min(n_new_negatives, len(candidates)))`;
- 否则：从 `self.collection` 随机采样 `min(n_new_negatives, len(collection))`，同样排除已知正负例。

**`_make_individual_triplets` 的配额逻辑**（66–107 行）最有意思：

- 无正例或无负例直接返回 `[]`；
- 正例只有一个时，`for n in negatives` 生成全部组合；
- 正例多个时，`max_triplets_per_query = 20`，`negs_per_positive = max(1, 20 // len(positives))`，先每个正例随机抽若干负例，若不足 20 个，再用 `itertools.product(all_pos_texts, negatives)` 随机洗牌后补足，并且 `if [q, p, n] not in triplets` 去重。**每 query 最多 20 个三元组是硬上限**。

`_process_raw_labeled_pairs` 把 label 映射成字符串键 `"positives"` / `"negatives"`，非法 label 抛 `ValueError`；注释里有一句「Convert labeled pairs intro training triplets」（原文拼写如此）。

`export_training_data` 写三个文件：

- `queries.train.colbert.tsv`：`{idx}\t{query}`，其中 tab 与换行被替换成空格；
- `corpus.train.colbert.tsv`：`{idx}\t{document}`，同样清洗；
- `triples.train.colbert.jsonl`：`random.seed(42); random.shuffle(training_triplets)` 后用 `srsly.write_jsonl` 写出。**docstring 说 `{path} should ideally be dvc versioned`——数据版本化靠外部约定**。

## 关键取舍

**源码事实：** `ragatouille/data/training_data_processor.py` 的 `_make_individual_triplets` 原文有 `max_triplets_per_query = 20`、`negs_per_positive = max(1, max_triplets_per_query // len(all_pos_texts))`、`random.seed(42)`；`_get_new_negatives` 的两条路径分别用 `self.negative_miner.mine_hard_negatives(query)` 与 `random.sample(self.collection, ...)`；`export_training_data` 的 docstring 写「{path} should ideally be dvc versioned」。

**架构推论：** 20 个三元组的硬上限防止热门 query 支配训练集，是「按 query 均衡采样」的实用做法；代价是正例多的 query 实际采样不均。

**架构推论：** 正负例去重靠 `if x not in passages["positives"] and x not in passages["negatives"]`，**文本相等即视为同一文档**——重复文本会被误合并。

**架构推论：** `random.seed(42)` 在多个函数里重复设置，保证可复现，但全局随机状态被修改，**对调用方的其他随机逻辑有副作用**。

**而有一处主核明显更强：**主核用 `COPY` 导入外部数据有明确的格式校验、错误码和事务边界；ragatouille 的导出靠「ideally be dvc versioned」这样的约定，**没有内建的数据版本/校验和**，训练数据是否与代码匹配要人工保证。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ragatouille/data/training_data_processor.py` | `TrainingDataProcessor` | 三元组生成主类 |
| `ragatouille/data/training_data_processor.py` | `_make_data_map` | 文本→id 映射 |
| `ragatouille/data/training_data_processor.py` | `process_raw_data` | 三态分派 |
| `ragatouille/data/training_data_processor.py` | `_get_new_negatives` | 硬负例/随机负例 |
| `ragatouille/data/training_data_processor.py` | `_make_individual_triplets` | 每 query 最多 20 三元组 |
| `ragatouille/data/training_data_processor.py` | `export_training_data` | 导出三个训练文件 |

## 参考

- [RAGatouille 源码：data/training_data_processor.py](https://github.com/AnswerDotAI/RAGatouille/blob/main/ragatouille/data/training_data_processor.py)
- [ColBERT 训练数据格式说明](https://github.com/stanford-futuredata/ColBERT)
- [DVC 数据版本化文档](https://dvc.org/doc/start/data-management/data-versioning)

## 与主核 / AI 的关系

三元组生成对应主核（多模态数据库内核 `engine/db/`）的「**外部数据导入与内部格式转换**」。

**其一，文本→id 映射对应 SQL 的 OID/row_id。** `query_map` / `passage_map` 把文本压成整数 id，与主核 catalog 用 Oid 统一标识对象同构——**内部计算用紧凑 id，外部展示用原文**。

**其二，三态输入归一对应类型输入函数。** pairs/labeled_pairs/triplets 三种形态收敛到统一的 `defaultdict` 结构，对应 PG 的 `COPY` 通过各类型 `typinput` 归一——**入口多态、内部统一**。

**其三，配额上限对应 resource quota。** `max_triplets_per_query = 20` 防止热门 query 支配训练集，对应主核对长事务/大对象的资源约束——**公平性是显式策略，不是偶然结果**。

**其四，导出文件对应逻辑备份格式。** `queries/corpus/triples` 三份文件像 `pg_dump` 的中立格式——**可外部版本化、可人工审查**。

**但有一处主核明显更强：数据校验与版本绑定。** 主核有 `COPY` 的错误码与事务边界；ragatouille 靠「ideally be dvc versioned」的约定，**文件与代码版本没有强制绑定**，训练数据漂移难以发现。

对 agent 工程最直接的价值有五条。其一，**「多种输入形态归一到统一内部表示」**。其二，**「文本 id 化后再做计算」**：agent 处理大规模文本先建映射。其三，**「按实体配额采样」**：防止热门项支配训练集。其四，**「中间产物要可版本化可审查」**。其五，**「随机种子要局部化」**：避免污染调用方的随机状态。
