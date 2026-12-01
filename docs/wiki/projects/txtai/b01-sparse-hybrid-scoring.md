---
project: txtai
feature: sparse-hybrid-scoring
title: 稀疏评分与混合融合
page_type: feature
schema_version: 1
refs:
  - path: src/python/txtai/scoring/base.py
    symbols: [Scoring, search, issparse, isweighted]
  - path: src/python/txtai/scoring/bm25.py
    symbols: [BM25, computeidf, score]
  - path: src/python/txtai/embeddings/search/hybrid.py
    symbols: [Hybrid, LogOdds, convex, rrf, logodds, calibrate, fuse]
---
## 一句话职责

把关键词/稀疏向量评分抽象成 `Scoring`，给出 BM25 的 `computeidf`/`score` 两个公式，再用 `Hybrid` 按稀疏索引的归一化属性自动选择 `logodds`、`convex` 或 `rrf` 三种融合策略，把稠密与稀疏两路结果合成一个排序列表。

## 机制是什么

**`Scoring` 基类把「稀疏索引」和「词权重器」分成两种角色**。docstring 极简（`Base scoring.`），但方法语义分工清楚：`issparse()` 的注释是 `Check if this scoring instance has an associated sparse keyword or sparse vector index.`；`isweighted()` 的注释是 `Check if this scoring instance is for term weighting (i.e.) it has no associated sparse index.`；实现上 `isweighted()` 直接 `return not self.issparse()`。也就是说同一个 `Scoring` 对象要么带稀疏索引可检索，要么只作为词权重器给向量模型用（例如给查询词做 IDF 加权），二者互斥且由 `issparse()` 一个谓词决定。

**基类还有两个描述分数分布性质的谓词**：`isnormalized()` 的 docstring 是 `Check if this scoring instance returns normalized scores.`；`isbayes()` 是 `Check if this scoring instance uses Bayesian (BB25) normalization.`。这两个谓词不决定「能不能搜」，而是决定混合时该用哪种融合公式——这是 txtai 设计里最独特的一点：**融合策略由稀疏侧的统计性质自动选择，不靠用户拍脑袋**。

**`BM25` 是继承 `TFIDF` 的 32 行小类**，只覆写两处。`__init__` 读两个可配参数 `self.k1 = self.config.get("k1", 1.2)`、`self.b = self.config.get("b", 0.75)`；`computeidf(freq)` 返回 `np.log(1 + (self.total - freq + 0.5) / (freq + 0.5))`；`score(freq, idf, length)` 返回 `idf * (freq * (self.k1 + 1)) / (freq + k)`，其中 `k = self.k1 * ((1 - self.b) + self.b * length / self.avgdl)`。这正好是 Robertson/Sparck Jones 的经典 BM25 形式：IDF 用带 0.5 平滑的对数，词频饱和用 k1 控制，文档长度归用 b 控制，`avgdl` 来自父类 `TFIDF.index()` 里 `self.avgdl = self.tokens / self.total`。

**`TFIDF` 父类承担了所有索引工程**。它有 `self.total`（文档数）、`self.tokens`（总词数）、`self.avgdl`、`self.docfreq`/`self.wordfreq`（Counter）、`self.idf`、`self.tags`（标签加权）、`self.terms`（当 `config["terms"]` 为真时建立的真正倒排索引）、`self.documents`（当 `config["content"]` 为真时存原文）。`index()` 里先算 `self.tokens = sum(self.wordfreq.values())`、`self.avgfreq = self.tokens / len(self.wordfreq.values())`、`self.avgdl = self.tokens / self.total`，再 `idfs = self.computeidf(np.array(list(self.docfreq.values())))` 逐个写入 `self.idf`，还算出 `self.avgscore = self.score(self.avgfreq, self.avgidf, self.avgdl)` 供归一化使用。`weights(tokens)` 把每个词映射成 BM25 权重，并对 `self.tags` 中的标签词做 `max(maxWeight * (tags[tokens[x]] / maxTag), weight)` 提升。

**`Hybrid.__init__` 是一段三分支策略选择**：`if scoring.isbayes(): self.method = self.logodds`；`elif scoring.isnormalized(): self.method = self.convex`；`else: self.method = self.rrf`。类 docstring 把三条规则写得明确：`Log-odds conjunction for Bayesian (BB25) normalized scores`、`Convex combination for default normalized scores`、`Reciprocal Rank Fusion (RRF) for unnormalized scores`。`__call__` 只是 `return self.method(vectors, weights, limit)`——策略对象在构造时绑定，查询期零分支。

## 怎么实现的

**`convex(vectors, weights, limit)` 是加权分数和**：遍历两路 `vectors`（v=0 稠密、v=1 稀疏），`for uid, score in scores if weights[v] > 0 else []` 跳过权重为 0 的那路；同一 uid 第二次命中就 `uids[uid] += score * weights[v]`；最后 `sorted(uids.items(), key=lambda x: x[1], reverse=True)[:limit]`。前提是两路分数同量纲（归一化），所以左分支只在 `isnormalized()` 时启用。

**`rrf(vectors, weights, limit)` 完全丢弃原始分数，只用排名**：`for r, (uid, _) in enumerate(scores if weights[v] > 0 else [])`，累加 `(1.0 / (r + 1)) * weights[v]`。第 1 名贡献 1.0、第 2 名 0.5、第 3 名 0.333……这使未归一化的 BM25 原始分与余弦分可以直接融合，不需要猜测两路分数的相对尺度。

**`logodds(vectors, weights, limit)` 委托给 `LogOdds()` 实例**，后者 docstring 引用了论文 *From Bayesian Inference to Neural Computation*（Jeong, 2026），并列出三步：`1. Calibrate dense cosine scores via per-query dynamic sigmoid (beta=median, alpha_eff=1/std) to produce logits centered at 0.`、`2. Convert sparse BB25 probabilities to logits.`、`3. Fuse via weighted mean log-odds with confidence scaling.`

**`LogOdds.__call__` 三阶段实现**。阶段一 `rawscores(vectors, weights)` 建立 `uids[uid] = [None, None]` 的双槽结构，稠密分数进 `[0]` 并顺手收集进 `denseraw`，稀疏 BB25 概率进 `[1]`，注释强调 `# Sparse BB25 score: already a calibrated probability`。阶段二 `calibrate(raw)` 只取 `array = [s for s in raw if s > 0]`（过滤非正分），有样本时 `median = statistics.median(array)`、`mean = sum(array)/len(array)`、`std = (...)**0.5`、`alpha = 1.0/std if std > 0 else 1.0`，默认 `(0.0, 1.0)`——注释说明「Same approach as BB25: beta=median, alpha_eff=1/std so the logit for a dense score is alpha * (score - median), centering the median candidate at logit 0」。阶段三 `fuse(uids, weights, densemedian, densealpha)` 用 `scale = n**alpha`（n=2，alpha=0.5，即 √2）做置信度缩放。

**`fuse()` 处理三种命中形态**：两路都有时 `logitdense = densealpha * (rawdense - densemedian)` 并 `max(min(logitdense, 500), -500)` 截断防爆；稀疏概率先 `min(max(psparse, LogOdds.EPSILON), 1.0 - LogOdds.EPSILON)`（EPSILON=1e-10）再 `math.log(psparse / (1.0 - psparse))`；合成 `lbar = weights[0] * logitdense + weights[1] * logitsparse` 后 `fused[uid] = lbar * scale`。只有稠密时用 `logitdense * weights[0]`，只有稀疏时用 logit 乘 `weights[1]`。最后统一 `return {uid: 1 / (1 + math.exp(-score)) for uid, score in fused.items()}` 把 logit 折回概率。

**上层触发点在 `Search.search()`**：`hybrid = self.ann and self.scoring`，混合时稠密/稀疏都取 `limit * 10 if hybrid else limit` 的过采样候选；`if isinstance(weights, (int, float)): weights = [weights, 1 - weights]`，`if not isinstance(weights[0], (list, tuple)): weights = [weights] * len(queries)`；然后 `fusion = Hybrid(self.scoring)`，`return [fusion(vectors, weights[x], limit) for x, vectors in enumerate(zip(dense, sparse))]`。

## 关键取舍

**源码事实：** `src/python/txtai/scoring/base.py`（198 行）中 `isweighted()` 的实现是 `return not self.issparse()`，`isbayes()` 的 docstring 是 `Check if this scoring instance uses Bayesian (BB25) normalization.`；`src/python/txtai/scoring/bm25.py`（32 行）只有 `computeidf` 与 `score` 两个覆写，其中 `k1=1.2`、`b=0.75`、`computeidf` 为 `np.log(1 + (self.total - freq + 0.5) / (freq + 0.5))`，`score` 中 `k = self.k1 * ((1 - self.b) + self.b * length / self.avgdl)`；`src/python/txtai/embeddings/search/hybrid.py`（250 行）的 `Hybrid.__init__` 三分支为 `scoring.isbayes() -> logodds`、`scoring.isnormalized() -> convex`、`else -> rrf`，`LogOdds.EPSILON = 1e-10`，`fuse()` 中 `scale = n**alpha`（n=2，alpha=0.5），logit 截断为 `max(min(logitdense, 500), -500)`，最终 `1 / (1 + math.exp(-score))`。

**架构推论：** 「融合策略由稀疏侧统计量自动决定」避免了手工配置三种公式的负担，也避免了把 BM25 原始分和余弦分直接相加的量纲错误；代价是调用方必须正确实现 `isbayes`/`isnormalized`，否则融合策略静默选错。

**架构推论：** 「BM25 只写两个公式」把索引工程全部留给 `TFIDF` 父类（total/tokens/avgdl/idf/tags/terms/documents），复用与可替换性都很好；但 `BM25` 与 `TFIDF` 的耦合是继承而非组合，改公式会影响所有子类共享的状态语义。

**架构推论：** 「RRF 只用排名不用分数」是对异构评分最稳健的默认路径——不需要任何跨模型校准；但它丢失了分数差距信息，两个排名第 10 和第 100 的文档在融合中只差 0.01。

**架构推论：** 「LogOdds 的逐查询动态校准」用 `median/std` 把当次查询的稠密分中心化，避免不同查询的余弦分布漂移；代价是 `calibrate()` 依赖本次候选集，候选集越小校准越不稳，且 `scale = √2` 是固定置信度而非从数据估计。

**而有一处主核明显更强：** 主核 `engine/db/src/modalities/ft/bm25.c` 把 BM25 公式做成纯函数 `ft_bm25_score(cs, df, tf, doc_len)`，注释写明长度归一是 `k1 * (1 - b + b * dl / avgdl)`，并同时提供 `ft_tfidf_score` 与 `ft_score_linear_bm25` 作为对照；分数路径有 `db_ft_page_reads` 可观测。txtai 的 `BM25.score` 是实例方法、依赖可变字段 `self.avgdl`，且没有「本次融合用了哪种策略、各路贡献多少」的执行视图—— agent 调试时无法回答「为什么这篇文档排在前面」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/python/txtai/scoring/base.py` | `Scoring` | 评分基类（198 行） |
| `src/python/txtai/scoring/base.py` | `search` / `issparse` / `isweighted` | 检索接口与角色判定 |
| `src/python/txtai/scoring/bm25.py` | `BM25` / `computeidf` / `score` | 32 行 BM25 公式 |
| `src/python/txtai/embeddings/search/hybrid.py` | `Hybrid` / `convex` / `rrf` | 三种融合策略选择 |
| `src/python/txtai/embeddings/search/hybrid.py` | `LogOdds` / `calibrate` / `fuse` | BB25 概率对数赔率融合 |

## 参考

- [txtai 源码仓库](https://github.com/neuml/txtai)
- [Reciprocal Rank Fusion 论文](https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf)
- [BM25 原始论文（arXiv:1904.09948）](https://arxiv.org/abs/1904.09948)

## 与主核 / AI 的关系

txtai 的稀疏评分与主核的全文模态在数学上几乎是同一套 BM25，但工程形态不同。主核 `engine/db/src/modalities/ft/bm25.c` 的 `ft_bm25_score` 接收语料统计 `FtCorpus`、文档频率 `df`、词频 `tf` 和文档长度，纯函数无副作用；`ft_index.c` / `ft_segment.c` / `ft_merge.c` 把倒排索引做成分段 + 合并 + tombstone 的落盘结构，`db_ft_search` 只按 BM25 相关性返回命中，并明确「相关性排序不进 SQL 谓词」——理由是 idf/avgdl 是全局统计，执行器拿不到也无法独立重算。txtai 则把 BM25 封装在可变对象里，`TFIDF.index()` 就地更新统计，融合策略在 Python 侧完成。

**逐项对照：** `BM25.computeidf` 对应 `ft_bm25_score` 内的 IDF 计算；`TFIDF.avgdl = tokens / total` 对应 `FtCorpus` 的语料统计；`Scoring.issparse()` 对应主核「这个库有没有全文索引」的 `db_ft_exists`；`Hybrid.convex` 对应主核没有的稠密+稀疏融合层（主核把向量与全文做成两条独立模态，由上层组合）；`Hybrid.rrf` 对应主核 `ft_hit_better` 的分数比较但更稳健；`LogOdds.calibrate` 在架构上对应主核 `EXPLAIN` 想解决的「可解释性」——把中间量暴露出来。主核 `db_ft_page_reads` / `db_vec_page_reads` 的能量守恒式观测，是 txtai 完全缺失的。

对 agent 工程最直接的五条启示。其一，**评分公式要做成纯函数**，输入统计显式传入，才可被单测与对照；其二，**异构分数的融合不能硬加**，要像 `Hybrid` 一样先判断分布性质再选公式；其三，**排名融合（RRF）是没有校准信息时的安全默认**；其四，**逐查询校准要记录 median/std 等中间量**，否则排序不可解释；其五，**给检索路径配可观测计数器**（主核 `db_ft_page_reads`、`db_vec_page_reads` 的思路），让 agent 能证明「融合确实少读了/多读了什么」，而不是只拿到一个最终分数。
