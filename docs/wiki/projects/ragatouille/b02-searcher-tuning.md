---
project: ragatouille
feature: searcher-tuning
title: 搜索器与检索参数
page_type: feature
schema_version: 1
refs:
  - path: ragatouille/models/index.py
    symbols: [PLAIDModelIndex, _load_searcher, Searcher, force_fast, ncells, ndocs, centroid_score_threshold, _upgrade_searcher_maxlen]
---
## 一句话职责

按需加载 ColBERT `Searcher`，按集合规模与 `k` 动态调 `ncells` / `ndocs` / `centroid_score_threshold`，并提供 `force_fast` 快通道。

## 机制是什么

`PLAIDModelIndex.search` 是检索总入口。它先读 `force_fast = kwargs.get("force_fast", False)` 并断言是 `bool`，然后把「搜索器是否为空 / 是否要强制换索引」作为重载条件：`if self.searcher is None or force_reload: self._load_searcher(...)`。`force_reload` 由 `ColBERT.search` 在 `index_name != self.index_name` 时置位——**换索引才重载搜索器**。

`_load_searcher` 用 `Searcher(checkpoint=..., config=None, collection=..., index_root=self.config.root, index=index_name)` 构造上游搜索器，然后按两条路径配置：

- **`force_fast=False`（默认）**：`ndocs=1024`、`ncells=16`；集合 `< 10000` 时降到 `ncells=8` / `centroid_score_threshold=0.4`；`< 100000` 时 `ncells=4` / `threshold=0.45`；更大集合用默认 k。**小集合提高 ncells 以保证候选够多**。
- **`force_fast=True`**：`ncells=1`、`threshold=0.5`、`ndocs=256`——**少扫 cell、少取文档，牺牲召回换速度**。

## 怎么实现的

`search` 在真正查询前做三层动态调整：

1. **`k` 上限裁剪**：`if k > len(self.searcher.collection)` 则打印 WARNING 并把 `k` 降到集合大小——**防止 topk 越界**。
2. **`ncells` 补足**：`if k > (32 * ncells)` 则 `ncells = min((k // 32 + 2), base_ncells)`。注释说明「For smaller collections, we need a higher ncells value to ensure we return enough results」。**先记下 `base_ncells` / `base_ndocs`，查询后恢复**，避免参数污染后续请求。
3. **`ndocs` 放大**：`ndocs = max(k * 4, base_ndocs)`——**取 k 的 4 倍候选，给过滤/重排留余量**。

接着按 query 类型分流：单串走 `query_length = int(len(query.split(" ")) * 1.35)` → `_upgrade_searcher_maxlen(...)` → `_search(query, k, pids)`；列表走 `longest_query_length = max(...)` → `_batch_search(query, k)`。`_upgrade_searcher_maxlen` 把长度钳在 `[32, base_model_max_tokens]`，注释写「Keep maxlen stable at 32 for short queries for easier visualisation」，并同时改 `searcher.config.query_maxlen` 与 `checkpoint.query_tokenizer.query_maxlen`——**配置与 tokenizer 必须同步**。

`_batch_search` 把 query list 编成 `{i: x}`，调用 `searcher.search_all(queries, k=k)`，再把结果 `todict().values()` 拆成三元组列表；`_search` 则直接 `searcher.search(query, k=k, pids=pids)`。`pids` 来自 `ColBERT.search` 里 `doc_ids` 到 `docid_pid_map` 的展开——**按文档 id 过滤在检索前就完成**。

## 关键取舍

**源码事实：** `ragatouille/models/index.py` 的 `_load_searcher` 在 `force_fast` 分支写死 `ncells=1` / `centroid_score_threshold=0.5` / `ndocs=256`，默认分支按 10000 / 100000 两档阈值切 8/4/16 个 cell；`search` 里 `if k > (32 * self.searcher.config.ncells)` 与 `ndocs=max(k * 4, base_ndocs)`，并在返回前调用 `configure` 恢复 `base_ncells` / `base_ndocs`。

**架构推论：** 参数动态调整是「用启发式换召回与延迟的平衡」：`k` 大时多扫 cell，集合小时提高阈值过滤，**这些阈值都是经验值，没有反馈闭环**。

**架构推论：** 查询后恢复 `base_*` 是必要的状态卫生——搜索器是长驻对象，不恢复会让连续查询互相影响。

**架构推论：** `force_fast` 把三档参数打包成一个布尔开关，调用者无需理解内部参数，**但也就无法单独调 `ndocs` 或 `ncells`**。

**而有一处主核明显更强：**主核用 `EXPLAIN` 让代价与选路可查（`DESIGN.md` §「EXPLAIN 与执行共用同一个决策函数」），ragatouille 的 `ncells`/`ndocs` 调整只在运行时打印 WARNING，**调用者无法知道一次查询实际扫了多少 cell、阈值是多少、召回损失多大**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ragatouille/models/index.py` | `PLAIDModelIndex` | PLAID 搜索实现 |
| `ragatouille/models/index.py` | `_load_searcher` | 搜索器懒加载与分档配置 |
| `ragatouille/models/index.py` | `Searcher` | colbert-ai 搜索器 |
| `ragatouille/models/index.py` | `force_fast` | 快速通道开关 |
| `ragatouille/models/index.py` | `ncells` / `ndocs` | 扫描 cell 与候选数 |
| `ragatouille/models/index.py` | `centroid_score_threshold` | 质心过滤阈值 |
| `ragatouille/models/index.py` | `_upgrade_searcher_maxlen` | query 长度同步到 tokenizer |

## 参考

- [RAGatouille 源码：models/index.py](https://github.com/AnswerDotAI/RAGatouille/blob/main/ragatouille/models/index.py)
- [ColBERT 搜索参数说明](https://github.com/stanford-futuredata/ColBERT)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

搜索器调参与主核（多模态数据库内核 `engine/db/`）在「**执行路径怎么选、选完怎么解释**」这个问题上同构。

**其一，启发式选路。** `ncells` 按集合大小分 8/4/16、`ndocs` 按 k 放大 4 倍，对应主核规则 CBO「大表等值走索引、小表全扫」（`PLAN-v1.1.md` 步骤 4）——**两边都是规则驱动，不是代价模型**。

**其二，候选放大与二次过滤。** `ncells` 多扫、`ndocs` 放大对应主核「ANN 给超集 + 执行器过滤」的保守策略（`MODALITIES.md` §5：不把过滤吸收进 HNSW）——**先召回足量候选，再做精确判定**。

**其三，状态卫生。** 查询后恢复 `base_ncells` / `base_ndocs` 对应主核事务结束后的清理纪律（`DESIGN.md` 的 latch 配对、xid 显式传参）——**长驻对象不能被单次请求污染**。

**其四，`force_fast` 作为策略开关。** 对应主核 `pg_settings.source` 记录的「配置来源」概念：一个布尔值背后是一组参数，但 ragatouille 不记录这个布尔值是谁设的。

**但有一处主核明显更强：执行可解释性。** 主核明确写「EXPLAIN 与真正的执行共用 `plan_push()`」，否则「EXPLAIN 说走索引、实际走全扫，用户就再也不信它了」；ragatouille 的 cell 数、阈值只在代码里写死，查询时不输出选路依据。

对 agent 工程最直接的价值有五条。其一，**「长驻对象要在请求后恢复默认参数」**。其二，**「按 k/数据规模放大候选数」**：agent 检索先取超集再过滤。其三，**「参数开关要打包但要可展开」**：agent 的 fast 模式要能看见内部参数。其四，**「配置与 tokenizer/下游组件同步修改」**：别只改一半状态。其五，**「每次检索要能报告选路依据」**：可解释性是调试代理检索质量的前提。
