---
project: ragatouille
feature: multi-vector-metadata
title: 多向量索引元数据
page_type: feature
schema_version: 1
refs:
  - path: ragatouille/models/colbert.py
    symbols: [_save_index_metadata, _write_collection_files_to_disk, _get_collection_files_from_disk, _invert_pid_docid_map, pid_docid_map, docid_pid_map, docid_metadata_map]
---
## 一句话职责

在 ColBERT 多向量索引旁边维护一份「块位置 ↔ 文档 id ↔ 文档元数据」的 JSON 映射，让检索结果能从 passage id 回连原文与元数据。

## 机制是什么

`ColBERT` 构造时就声明了四个相关字段：`collection = None`、`pid_docid_map = None`、`docid_pid_map = None`、`docid_metadata_map = None`。**这些映射不在 colbert-ai 的索引里，而是 RAGatouille 自己加的一层旁路数据**。

三份文件的职责：

- `collection.json`：块文本列表（`collection`），检索结果按 `id_` 直接 `self.collection[id_]` 取回内容；
- `pid_docid_map.json`：`{块位置 pid: 文档 id}`，**从检索命中的 passage 找回文档**；
- `docid_metadata_map.json`（可选）：`{文档 id: 元数据 dict}`，通过 `document_id in self.docid_metadata_map` 判断要不要在结果里加 `document_metadata`。

另有 `metadata.json` 里的 `RAGatouille.index_config` 段——**把索引配置塞进上游元数据文件的命名空间**，避免与 colbert-ai 自己的字段冲突。源码注释写：`Ensure that the additional metadata we store does not collide with anything else.`

## 怎么实现的

`_invert_pid_docid_map` 用 `defaultdict(list)` 把 `{pid: docid}` 倒排成 `{docid: [pid, ...]}`——**一篇文档切成多块时，一个 docid 对应多个 pid**。这是 `doc_ids` 过滤能工作的关键：`ColBERT.search` 里 `for doc_id in doc_ids: pids.extend(self.docid_pid_map[doc_id])`，把文档 id 展开成块位置传给 `Searcher`。

`_save_index_metadata` 做三件事：

1. 读现有 `metadata.json`；
2. `index_config = self.model_index.export_metadata()`，加 `index_name`，塞进 `model_metadata["RAGatouille"] = {"index_config": index_config}`；
3. 写回 `metadata.json`，再调 `_write_collection_files_to_disk()`。

`_write_collection_files_to_disk` 用 `srsly.write_json` 写 `collection.json` / `pid_docid_map.json` / 可选 `docid_metadata_map.json`，并在末尾**重新计算 `self.docid_pid_map = self._invert_pid_docid_map()`**——注释写「update the in-memory inverted map every time the files are saved to disk」。

加载路径 `_get_collection_files_from_disk`：读 `collection.json`；`docid_metadata_map.json` 不存在则置 `None`；`pid_docid_map.json` 缺失时抛带解释的 `FileNotFoundError("ERROR: Could not load pid_docid_map from index!", "This is likely because you are loading an older, incompatible index.")`。**因为 JSON 的 key 都是字符串，加载时显式 `int(key)` 转回整数**，再重建倒排表。

`add_to_index` 的更新流程体现了多向量索引的复杂度：先按 `new_pid_docid_map[pid] not in pid_values` 过滤重复文档，再从 `max(self.pid_docid_map.keys(), default=-1) + 1` 开始分配新 pid，最后 `self.collection + new_collection` 并 `_save_index_metadata()`。`delete_from_index` 则按 docid 找 `pids_to_remove`，交给 `model_index.delete(...)`，再从 `collection` / `pid_docid_map` / `docid_metadata_map` 里同步剔除。两处都打印 `WARNING: ... support is currently experimental!`。

## 关键取舍

**源码事实：** `ragatouille/models/colbert.py`（747 行）的 `_get_collection_files_from_disk` 在 `pid_docid_map.json` 缺失时抛出带「older, incompatible index」提示的 `FileNotFoundError`；`_save_index_metadata` 写 `model_metadata["RAGatouille"] = {"index_config": index_config}`；`add_to_index` 与 `delete_from_index` 都打印 `WARNING: ... currently experimental!`，且 `add_to_index` 留有 `# TODO This has inconsistent behavior for duplicates.`。

**架构推论：** 把映射放在旁路 JSON 而不是向量索引里，让 RAGatouille 不侵入 colbert-ai 的格式；代价是**索引与映射的一致性靠调用方流程保证**，没有事务。

**架构推论：** 每次落盘都重算倒排表，是「以磁盘为真、内存为派生」的选择——与 PG 从 WAL 恢复页面的思路同族。

**架构推论：** 用 `RAGatouille` 命名空间避免字段冲突，是「扩展点要隔离」的实务做法。

**而有一处主核明显更强：**主核的索引元数据在 catalog 里有 `pg_index.indisvalid` / `pg_class.reltuples` 这样的状态与统计，并有 WAL 保证索引与数据一致；ragatouille 的三份 JSON 是**非事务性**的——`add_to_index` 中途失败可能留下向量已更新、映射未更新的不一致状态，源码里 `TODO` 也承认重复行为不一致。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ragatouille/models/colbert.py` | `pid_docid_map` / `docid_pid_map` | 块位置↔文档 id 双向映射 |
| `ragatouille/models/colbert.py` | `docid_metadata_map` | 文档元数据旁路 |
| `ragatouille/models/colbert.py` | `_invert_pid_docid_map` | 正排倒排互转 |
| `ragatouille/models/colbert.py` | `_save_index_metadata` | 索引配置写进元数据命名空间 |
| `ragatouille/models/colbert.py` | `_write_collection_files_to_disk` | 三份 JSON 落盘 |
| `ragatouille/models/colbert.py` | `_get_collection_files_from_disk` | 加载与兼容检查 |

## 参考

- [RAGatouille 源码：models/colbert.py](https://github.com/AnswerDotAI/RAGatouille/blob/main/ragatouille/models/colbert.py)
- [ColBERT 索引格式说明](https://github.com/stanford-futuredata/ColBERT)
- [PostgreSQL `pg_index` 目录文档](https://www.postgresql.org/docs/current/catalog-pg-index.html)

## 与主核 / AI 的关系

多向量索引元数据与主核（多模态数据库内核 `engine/db/`）在「**索引之外的元数据怎么存、怎么保持一致**」这个问题上同构。

**其一，旁路元数据对应 catalog。** `metadata.json` 里的 `RAGatouille.index_config` 与主核 catalog 存索引定义同构，**但主核的 catalog 有事务保护，JSON 没有**。

**其二，双向映射对应列对齐 + 虚拟表。** `pid_docid_map` / `docid_pid_map` 让「块位置 ↔ 文档」双向可达，对应主核向量模态 `vec_items` 虚拟表（`MODALITIES.md` §5）——**一行 = 一个可寻址单元，外部可见性由虚拟表提供**。

**其三，落盘后重算派生结构对应 checkpoint 式索引。** `_write_collection_files_to_disk` 末尾重算倒排表，对应主核向量索引页「故意不写日志、重建即可」的策略（`MODALITIES.md` 坑 M3-6）。

**其四，兼容检查对应 catalog 版本号。** 缺 `pid_docid_map.json` 抛「older, incompatible index」，对应主核 catalog 里的格式版本检查——**老数据要明确拒绝，不能静默误读**。

**但有一处主核明显更强：一致性保证。** 主核用 WAL + MVCC 保证索引与数据一致，VACUUM 回收死版本；ragatouille 的 `add_to_index` / `delete_from_index` 自承 experimental，**向量索引与三份 JSON 之间没有事务边界**，中途失败会留下不一致。

对 agent 工程最直接的价值有五条。其一，**「扩展字段放进专属命名空间」**：agent 给上游格式加字段要避免冲突。其二，**「派生结构从磁盘真源重建」**：agent 缓存要能重算。其三，**「加载旧格式要明确报错」**：agent 不能静默误读历史数据。其四，**「双向映射要一起维护」**：agent 的 id 映射更新要原子化。其五，**「索引与元数据的一致性要有检查工具」**：否则 experimental 功能永远无法转正。
