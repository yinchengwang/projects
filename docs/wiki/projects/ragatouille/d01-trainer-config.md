---
project: ragatouille
feature: trainer-config
title: 训练器与训练配置
page_type: feature
schema_version: 1
refs:
  - path: ragatouille/RAGTrainer.py
    symbols: [RAGTrainer, prepare_training_data, train, ColBERTConfig, use_ib_negatives, warmup_steps]
---
## 一句话职责

把「准备训练数据 → 配置训练超参 → 调用底层 ColBERT Trainer」三步收进 `RAGTrainer`，让微调 Late Interaction 模型只需几行代码。

## 机制是什么

`RAGTrainer` 的 docstring 写得很直白：**「Main trainer to fine-tune/train ColBERT models with a few lines」**。构造参数四个：`model_name`、`pretrained_model_name`、`language_code="en"`、`n_usable_gpus=-1`。构造时它直接 `ColBERT(pretrained_model_name_or_path=..., n_gpu=..., training_mode=True)`——**用 `training_mode=True` 跳过推理 checkpoint 的构造**（`ColBERT.__init__` 里 `if not training_mode:` 才建 `Checkpoint`）。

实例字段给出Training 的完整状态：`negative_miner`、`collection`、`queries`、`raw_data`、`training_triplets`。

**两条入口**：

1. `add_documents(documents)`：追加文档后 `seeded_shuffle(self.collection)`（`utils.seeded_shuffle` 固定 `random.seed(42)`）；
2. `prepare_training_data(raw_data, ...)`：把原始对/三元组归一化成 ColBERT 格式并导出。

`train()` 才真正启动训练：先数 `total_triplets`（有 `training_triplets` 就用其长度，否则 `sum(1 for _ in open(triples.train.colbert.jsonl))`），再构造 `ColBERTConfig(...)` 并交给 `self.model.train(data_dir=self.data_dir, training_config=...)`。

## 怎么实现的

`prepare_training_data` 的输入归一化分三态（由首条样本长度决定）：

- `len(sample)==2` → `"pairs"`；
- `len(sample)==3` 且 `pairs_with_labels=True` → `"labeled_pairs"`（校验 label 必须等于 `positive_label` 或 `negative_label`，否则 `ValueError`）；
- `len(sample)==3` 且不带标签 → `"triplets"`；
- 其他 → `ValueError("Raw data must be a list of pairs or triplets of strings.")`。

它把所有 query 收进 `set()`，用 `_add_to_collection` 把 passage（str / list / dict 三种形态）规范进 `collection`，再 `list(set(self.collection))` 去重 + `seeded_shuffle`。若 `mine_hard_negatives=True`，构造 `SimpleMiner(language_code=..., model_size=...)` 并 `build_index(collection)`。随后交给 `TrainingDataProcessor(...).process_raw_data(...)`。

**一个重要的兜底**：若生成的 `training_triplets` 为空且开了硬负例挖掘，会打印警告（「data too small or the hard negative miner not being able to find enough hard negatives」），然后用 `mine_hard_negatives=False` **再跑一遍**随机负例；否则抛 `ValueError("No training triplets were generated.")`。

`train()` 的超参配置里几个细节值得注意：

- `warmup`：`int(total_triplets // batch_size * 0.1)` if `warmup_steps=="auto"`——**默认取总步数的 10%**；
- `save_every`：`int(total_triplets // batch_size // 10)`——**每 10% 存一次 checkpoint**；
- `nbits` 默认 2（docstring：`2 is usually ideal`）；
- `use_ib_negatives=True`（in-batch negatives）；
- `dim=128`、`doc_maxlen=256`、`maxsteps=500_000`、`learning_rate=5e-6`、`accumsteps=1`。

最后 `self.model.train(...)` 在 `ColBERT.train` 里用 `Run().context(self.run_config)` 包住 `Trainer(triples=..., queries=..., collection=..., config=...)`，并强制 `training_config.nway = 2`，训练后返回 `trainer.best_checkpoint_path()`。

## 关键取舍

**源码事实：** `ragatouille/RAGTrainer.py`（238 行）的 `prepare_training_data` docstring 写「Will process into a ColBERT-ready format and export to data_out_path」；`train` 的 docstring 逐条解释 `nbits`（「2 is usually ideal」）、`learning_rate`（「3e-6 - 2e-5 depending on data size」）、`warmup_steps`（「Auto will default to 10% of total steps」）。代码里 `warmup=int(total_triplets // batch_size * 0.1) if warmup_steps == "auto" else warmup_steps`、`save_every=int(total_triplets // batch_size // 10)`、`training_config.nway = 2`（在 `ColBERT.train` 中）。

**架构推论：** 把「数据准备」与「训练」拆成两步，让数据可以导出、复用、版本化（`export_training_data` 单独暴露），代价是调用方必须记得先 `prepare_training_data`。

**架构推论：** 空三元组时自动降级为随机负例，是「不让数据小到跑不起来」的实用兜底，但会悄悄改变训练数据分布——**警告只打印在 stdout**。

**架构推论：** 用 `set()` 去重 + `seed=42` 洗牌保证可复现，但 `set` 会丢失顺序，**不同运行间的 passage id 分配依赖 hash 顺序的稳定性**。

**而有一处主核明显更强：**主核把「执行了什么、参数来自哪」写进 `pg_settings.source` 与 `EXPLAIN`，而 `RAGTrainer.train()` 的配置只存在于 Python 对象里，**训练结束后无法回答「这次训练用了什么超参、数据版本是什么」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ragatouille/RAGTrainer.py` | `RAGTrainer` | 训练门面类 |
| `ragatouille/RAGTrainer.py` | `prepare_training_data` | 三态数据归一化 |
| `ragatouille/RAGTrainer.py` | `train` | 组装训练超参 |
| `ragatouille/RAGTrainer.py` | `ColBERTConfig` | 训练配置对象 |
| `ragatouille/RAGTrainer.py` | `use_ib_negatives` / `warmup_steps` | in-batch 负例与预热步数 |
| `ragatouille/utils.py` | `seeded_shuffle` | 固定种子洗牌 |

## 参考

- [RAGatouille 源码：RAGTrainer.py](https://github.com/AnswerDotAI/RAGatouille/blob/main/ragatouille/RAGTrainer.py)
- [ColBERT 训练说明](https://github.com/stanford-futuredata/ColBERT)
- [Hugging Face 模型仓库](https://huggingface.co/colbert-ir/colbertv2.0)

## 与主核 / AI 的关系

训练器与主核（多模态数据库内核 `engine/db/`）在「**长流程怎么编排、配置怎么落地**」这个问题上同构。

**其一，两阶段流程对应 DDL + DML。** `prepare_training_data` 产出可导出的训练文件，`train` 消费这些文件——与主核「先建表/建索引、再写入/查询」的两阶段同构，**中间产物可检查、可版本化**。

**其二，配置对象对应 `pg_settings.source`。** `ColBERTConfig` 把 bsize/nbits/lr/warmup 打包传给 Trainer，但没有「来源/默认值/是否被覆盖」的标记；主核的 GUC 能回答「这个值来自配置文件还是 ALTER SYSTEM」。

**其三，自动降级对应兼容路径。** 空三元组时降级为随机负例，与主核 GUC 旧参数名映射到新参数同构——**兼容旧行为但会改变语义，需要明确警告**。

**其四，可复现性对应 WAL 的可重放。** `seeded_shuffle(seed=42)` 让数据顺序可复现，对应主核用 WAL 保证崩溃后可恢复到一致状态——**确定性是调试长流程的前提**。

**但有一处主核明显更强：配置与执行的可观测性。** 主核的 `EXPLAIN` 与执行共用决策函数、VACUUM 输出六列统计；`RAGTrainer.train()` 把 warmup/save_every 算完就交给底层，**训练过程没有等价的「EXPLAIN ANALYZE」来核对实际用的参数与数据规模**。

对 agent 工程最直接的价值有五条。其一，**「长流程拆成数据准备与执行两步」**：agent 的训练/ETL 要留下中间产物。其二，**「输入格式分派要显式且报错清楚」**：agent 接多种输入先判型。其三，**「空结果要有降级或明确失败」**：agent 别静默产出空训练。其四，**「固定种子保证可复现」**：agent 的随机采样要能重放。其五，**「超参要随产物一起落盘」**：否则训练不可审计。
