---
project: elasticsearch
feature: merge-with-deletes
title: Merge 与删除文档：软删除标记、保留查询与合并时的物理回收
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [deleteInLucene, softUpdateDocument, softDeletesField, SOFT_DELETES_FIELD, softDeletesPolicy]
  - path: server/src/main/java/org/elasticsearch/index/engine/SoftDeletesPolicy.java
    symbols: [SoftDeletesPolicy, getRetentionQuery, getMinRetainedSeqNo, minRetainedSeqNo, retentionOperations, retentionLockCount, acquireRetentionLock, setLocalCheckpointOfSafeCommit]
  - path: server/src/main/java/org/elasticsearch/index/engine/PrunePostingsMergePolicy.java
    symbols: [PrunePostingsMergePolicy, OnlyLiveDocsPostingsEnum, liveDocs, fullyDeletedSegment, wrapReader, nextDoc]
  - path: server/src/main/java/org/elasticsearch/index/engine/SizeTrackingOneMerge.java
    symbols: [SizeTrackingOneMerge, mergeFinished, segmentDropped, mergedSegmentSizeInBytes]
  - path: server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java
    symbols: [setDeletesPctAllowed, setExpungeDeletesAllowed, DEFAULT_DELETES_PCT_ALLOWED, DEFAULT_EXPUNGE_DELETES_ALLOWED]
---

# Merge 与删除文档：软删除标记、保留查询与合并时的物理回收

## 先讲个场景

对一个文档执行 DELETE，随后搜索它，会发现它已经查不到了；但去看段的物理文件，磁盘占用却没立刻变小。这不是 bug，而是 Elasticsearch 的删除语义：删除并不把文档从段文件里抹掉，而是给它打一个软删除标记（tombstone），让它对查询不可见。之所以不直接物理删除，是因为段是不可变的——要抹掉一条文档就得重写整个段，代价太高；而且副本恢复、跨集群复制与 `_changes` API 还需要读这段历史。这些被标记删除的文档要等到合并时才被真正丢掉：合并把旧段里的存活文档读出来写进新段，那些不该再保留的软删除文档就不会进入新段，磁盘空间随之回收。理解这一页的关键是三条线如何交汇：删除时写入标记、保留策略决定"哪些标记还能丢"、合并时按判定跳过文档。

<figure class="wiki-viz" data-viz="es-mergedel-skip-flow" data-kind="flow-chart" data-title="合并中跳过已删除文档的判定"></figure>

## 一句话职责

Merge 与删除文档机制的职责是：用软删除标记代替物理删除以保留恢复与变更历史，在合并时依据保留查询与 liveDocs 判定逐条跳过不该保留的删除文档，从而在不破坏副本一致性的前提下回收被占空间。

## 机制是什么

### 删除不是擦除，而是打标

`InternalEngine.deleteInLucene` 的注释写得非常直接：删除并非硬删文档，而是用 soft-update 语义写一条 tombstone 文档，它带着 `Lucene.SOFT_DELETES_FIELD` 标记，让 Lucene 的 `SoftDeletesRetentionMergePolicy` 能在合并时保留它（用于副本恢复与 CCR）。具体做法是先 `ParsedDocument.deleteTombstone(...)` 造出带 `_tombstone`、`_seq_no`、`_version` 的文档，给它 `doc.add(softDeletesField)`，然后：若文档本来就已删除或是一次陈旧重放，走 `indexWriter.addDocument(doc)` 新增一条；否则 `indexWriter.softUpdateDocument(new Term(IdFieldMapper.NAME, delete.uid()), doc, softDeletesField)`，把老版本标记为软删除并写入新版本。

### 标记的意义是"查询不可见 + 合并可回收"

软删除文档对普通搜索不可见，因为 Lucene 的 liveDocs 位图把它排除在命中之外；但它仍在段文件里占空间。空间能否回收取决于合并决策：只有参与合并的段被重写时，被跳过的删除文档才不会进入新段。这就是"删除后磁盘不缩、合并后才缩"的根源。删除比例门槛 `DEFAULT_DELETES_PCT_ALLOWED = 20.0` 由 `MergePolicyConfig.setDeletesPctAllowed` 投射给策略——删除文档占比越高，段越可能成为合并候选，回收越早发生。

### 保留策略决定"哪些删除还能丢"

`SoftDeletesPolicy.getRetentionQuery(seqNoIndexOptions)` 返回 `SeqNoFieldMapper.rangeQueryForSeqNo(seqNoIndexOptions, getMinRetainedSeqNo(), Long.MAX_VALUE)`：凡是 seqno 不低于最小保留值的文档（含 tombstone）都要在合并里保留。`getMinRetainedSeqNo` 在保留锁未被持有时计算：当 `retainForPeerRecovery` 为真，取"全局检查点减去保留操作数""保留租约里最小保留序号""安全提交点的本地检查点加一"三者中的最小值；为假时只取全局检查点加一，用最激进的策略回收。保留锁 `acquireRetentionLock` 会让最小保留序号停止前进，保证副本恢复期间所需的操作不会被合并清掉。

### 合并跳过的两道判定

合并时跳过删除文档靠两套机制协同：一是 `SoftDeletesRetentionMergePolicy` 按保留查询决定软删除文档是否保留；二是 `PrunePostingsMergePolicy` 用 `OnlyLiveDocsPostingsEnum.nextDoc()` 在遍历 `_id` postings 时循环跳过 `liveDocs.get(docId) == false` 的文档，把删除文档的 `_id` 从倒排表里裁掉。注释强调它必须套在软删除保留策略之前，否则只有本来就要删的文档才会被裁掉 postings。若整段全被删除（`fullyDeletedSegment = reader.numDocs() == 0`），postings 枚举直接 `AcceptStatus.END` 短路。

## 数据结构长什么样

### Tombstone 文档携带的字段

`ParsedDocument.deleteTombstone` 生成的 tombstone 是一条完整的 Lucene 文档，带 `_tombstone` 标记字段（断言 `doc.getField(SeqNoFieldMapper.TOMBSTONE_NAME) != null`）、`_seq_no`、`_primary_term`、`_version`，再加上软删除字段。`tombstone.updateSeqID(delete.seqNo(), delete.primaryTerm())` 与 `tombstone.version().setLongValue(plan.versionOfDeletion)` 把操作标识钉在文档上。`_seq_no` 是保留判定的关键：保留查询按它框定"哪些文档必须留下"。

### SoftDeletesPolicy 的状态字段

`SoftDeletesPolicy` 持有 `globalCheckpointSupplier`、`localCheckpointOfSafeCommit`、`retentionOperations`、`minRetainedSeqNo`、`retentionLeasesSupplier` 与布尔 `retainForPeerRecovery`。`retentionLockCount` 是锁计数，`acquireRetentionLock` 递增它并返回一个一次性 `Releasable`；只要它大于零，`getMinRetainedSeqNo` 就不推进。`setLocalCheckpointOfSafeCommit` 拒绝检查点倒退，抛 `IllegalArgumentException`——这保证保留下界不会因状态错乱而回退。

### 合并判定涉及的 reader 与 postings

`PrunePostingsMergePolicy.wrapReader` 先从 `reader.getLiveDocs()` 取位图；若为 null（没有删除文档）直接返回原 reader。否则构造 `FilterCodecReader` 包住 `FieldsProducer`，只在 `_id` 字段上返回过滤后的 `TermsEnum`。`OnlyLiveDocsPostingsEnum` 的 `nextDoc()` 用 `do { docId = in.nextDoc(); } while (docId != NO_MORE_DOCS && liveDocs.get(docId) == false)` 跳过删除文档；`accept(BytesRef term)` 里若 `fullyDeletedSegment` 则直接结束枚举。这是一个"读到哪、跳到哪"的流式判定，不额外建全量集合。

### 全删段的大小语义

`SizeTrackingOneMerge.mergeFinished(success, segmentDropped)` 里有一条专门分支：`if (success && segmentDropped)` 时把 `mergedSegmentSizeInBytes` 记为 `OptionalLong.of(0L)`——注释解释"合并出的段被全量删除并丢弃，这次合并没产出字节"。这是删除与合并交汇处的一个边界：合并本身成功了，但新段因为文档全被删而不存在，指标必须如实记为 0，而不是上报一个不存在的段大小。

### 判定所依赖的 seqno 字段布局

保留判定之所以能按序号精确表达"哪些历史还要留"，靠的是 tombstone 与正常文档都携带 `_seq_no` 数值域。`ParsedDocument.deleteTombstone` 按 `seqNoIndexOptions` 决定用 points 还是 doc values 写序号，断言 `_tombstone` 字段存在；`InternalEngine.getIndexWriterConfig` 里 `sequenceNumbersDisabled() && seqNoIndexOptions == DOC_VALUES_ONLY` 时会打开 `pruneSeqNo`，让 `PruningMergePolicy` 把不再需要的 `_seq_no` doc values 一并裁掉。也就是说序号字段本身也参与空间回收——当历史不再被需要，连保留判定用的字段都会被合并清理。

### 保留锁的结构

`acquireRetentionLock` 返回一个 `Releasables.releaseOnce(this::releaseRetentionLock)`，也就是只能释放一次的句柄。它把 `retentionLockCount` 加一，`releaseRetentionLock` 减一，两处都断言计数非负。计数是"有多少个正在进行的恢复/操作需要历史"的计数——不是布尔开关，多个并发的恢复任务可以各自持有一把锁，只有最后一把释放后下界才重新前进。这种计数设计让并发恢复不会互相干扰：`releaseOnce` 保证同一把锁不会被误释放两次导致计数提前归零。

### 保留租约的结构与来源

`getMinRetainedSeqNo` 依赖 `retentionLeasesSupplier.get()` 拿到的 `RetentionLeases`。每条 `RetentionLease` 带一个 `retainingSequenceNumber`，表示持有方"至少还要这个序号之后的操作"。代码用 stream 把所有租约的 `retainingSequenceNumber` 取最小值，没有租约时用 `Long.MAX_VALUE`（相当于"租约不约束下界"）。租约由 periodically sync 的机制维护——注释指向 `RETENTION_LEASE_SYNC_INTERVAL_SETTING`。把租约、全局检查点、安全提交点三个来源取最小，等于说"任何一处还需要历史，就不能清"。

<figure class="wiki-viz" data-viz="es-mergedel-state-diff" data-kind="state-diff" data-title="合并前后删除标记与文档数"></figure>

## 怎么实现的

### 第一步：删除写成 tombstone

`deleteInLucene` 在 `versionMap` 锁内执行。它先造 tombstone 文档并断言字段齐全，再 `doc.add(softDeletesField)` 打上软删除标记。分流条件是 `plan.addStaleOpToLucene || plan.currentlyDeleted`：为真表示文档已删或是陈旧重放，直接 `addDocument` 追加一条新 tombstone；为假则用 `softUpdateDocument` 按 `_id` 精确匹配把旧版本软删除、写入新 tombstone。两条路都保证"旧版本对查询不可见"。

### 第二步：软删除字段在配置时挂好

`InternalEngine.getIndexWriterConfig()` 里 `iwc.setSoftDeletesField(Lucene.SOFT_DELETES_FIELD)` 的注释说明：即便某个引擎禁用了软删除，也要配置这个字段，好让它能打开带软删除的 Lucene 索引。这一步在引擎建 IndexWriter 时做一次，之后所有写入的 tombstone 都沿用同一个字段名，合并时的保留策略也按这个字段识别软删除文档。

### 第三步：包装链把保留查询交给策略

`getIndexWriterConfig` 里 `PruningMergePolicy` 与 `SoftDeletesRetentionMergePolicy` 都接收 `() -> softDeletesPolicy.getRetentionQuery(seqNoIndexOptions)` 这个 supplier。合并真正开始时，策略通过 `wrapForMerge` 把保留查询变成对软删除文档的保留判定：命中查询的软删除文档写进新段，没命中的被跳过。supplier 形式让每次合并都拿到最新的保留下界——保留租约或检查点变化后，下一次合并会自动用新值。

### 第四步：最小保留序号怎么算

`SoftDeletesPolicy.getMinRetainedSeqNo` 在 `retentionLockCount == 0` 时计算。`retainForPeerRecovery` 为真时：先从 `retentionLeases.leases()` 流取 `retainingSequenceNumber` 的最小值（没有租约则用 `Long.MAX_VALUE`）；再算 `minSeqNoForQueryingChanges = Math.min(1 + globalCheckpointSupplier.getAsLong() - retentionOperations, minimumRetainingSequenceNumber)`；最后取它与 `1 + localCheckpointOfSafeCommit` 的较小值。为假时直接 `1 + globalCheckpointSupplier.getAsLong()`。注释分别解释了副本恢复路径（要保留安全提交点之后的操作）与变更 API 路径（只暴露到全局检查点为止）的不同驱动因素。

### 第五步：保留锁冻结下界

副本恢复等场景会 `acquireRetentionLock()`，它把 `retentionLockCount` 加一并返回 `Releasables.releaseOnce(this::releaseRetentionLock)`。只要锁没释放，`getMinRetainedSeqNo` 就跳过重算、返回当前 `minRetainedSeqNo`（方法最后用 `Math.max` 与旧值比较，保证不回退）。注释把它类比为 translog 的 retention lock——作用一样：让一批操作在被释放前不会被合并清掉，避免恢复进行到一半时历史数据消失。

### 第六步：合并中跳过的流式判定

`PrunePostingsMergePolicy` 的包装在合并读 `_id` postings 时生效。`FilteredTermsEnum.accept(term)` 检查这个 term 的 postings 里是否还有存活文档：`internal.nextDoc() != NO_MORE_DOCS` 才接受该词项；`postings()` 返回的 `OnlyLiveDocsPostingsEnum` 在每次 `nextDoc()` 里跳过 liveDocs 标记为删除的文档。`fullyDeletedSegment` 为真时直接 `END`，整段的 `_id` postings 都不写进新段。这个判定不重建文档集合，只沿着 postings 枚举流式过滤，开销与保留的文档量成正比。

### 第七步：软删除文档何时真正消失

只有软删除文档"没命中保留查询"且所在段参与合并时，它才不会写进新段。`deletesPctAllowed` 默认 20，决定普通后台合并是否认为一个段的删除够多、值得为回收付出重写成本；`expungeDeletesAllowed` 默认 10，服务于强删场景。`SoftDeletesRetentionMergePolicy` 用保留查询兜底：即使删除比例很高，只要某条 tombstone 仍在保留区间内（比如副本还没追上），它就必须留下。两道条件叠加，保证空间回收不会破坏恢复能力。

### 第八步：全删段的合并结果

若一批段里的文档全被删除，合并仍会执行，但 `SizeTrackingOneMerge.mergeFinished` 收到 `segmentDropped = true`，把新段大小记为 0。`ThreadPoolMergeScheduler.MergeTask.getNewSegmentSize` 读到 0，指标如实反映"这次合并没产出段"。这些段文件随后被删除，磁盘空间真正回收——这是"删除比例 100% 时空间完全回收"的源码依据。

## 一次操作里数据怎么变

跟踪一条文档从被删到空间回收的全过程。

| 步 | 对象 | 状态变化 |
|---|---|---|
| 0 | Lucene 段 | 文档 d 在段 s1 中，查询可见 |
| 1 | deleteInLucene | 写入 tombstone，d 被软删除标记 |
| 2 | liveDocs | d 的位被清零，查询不再命中 |
| 3 | 段文件 | d 的原始字节仍在，磁盘不变 |
| 4 | 保留判定 | d 的 seqno 低于 minRetainedSeqNo → 可丢 |
| 5 | 合并读段 | wrapForMerge 的 postings 枚举跳过 d |
| 6 | 新段 | d 不写入，存活文档写入新段 s2 |
| 7 | 段集合 | s1 移除、s2 加入，d 占的空间释放 |

### 标记与回收分离

删除只改可见性，不改物理字节；回收是合并的副产品。把两步分开让删除操作很快（只写一条 tombstone），代价是空间回收延后、且依赖合并何时发生。`retentionOperations` 与保留租约会进一步延后回收，但保证恢复所需的历史还在。

### 保留判定看 seqno

跳过与否不看"是不是删除文档"这个布尔值，而看 seqno 与 `minRetainedSeqNo` 的关系：低于下界的软删除文档可丢，高于等于的必须留。这种按序号的判定让副本恢复能精确地说"从哪个 seqno 开始我还需要历史"。

### 全删段的特殊收尾

若段里所有文档都被删，合并产出的新段被丢弃，`SizeTrackingOneMerge` 记 0 字节。段文件在这种情况下才会真正从磁盘消失——普通的"部分删除"只让新段变小，不会立刻归零。

### 判定链的先后顺序

一次合并对某条软删除文档的处置，由三道判定依次决定：先由 `SoftDeletesRetentionMergePolicy` 看它的 seqno 是否命中保留查询，命中就必须写进新段；未命中的，再由 liveDocs 与 postings 裁剪决定是否跳过；若整段全删，则走 `fullyDeletedSegment` 短路。三道判定分别回答"要不要留""能不能丢""整段怎么办"，缺一都会让空间回收要么过头（破坏恢复）要么不到位（白占磁盘）。

### 删除比例如何推动回收节奏

`deletesPctAllowed=20` 与 `expungeDeletesAllowed=10` 不决定单条文档的去留，而决定"段值不值得合并"。删除占比高的段被优先挑中合并，回收随之提前；占比低的段即使有删除也暂时不合并，空间继续占用。把"回收多少"与"何时回收"分开，让策略选段与合并时的逐条判定各司其职。

<figure class="wiki-viz" data-viz="es-mergedel-reclaim-scale" data-kind="space-scale" data-title="删除比例与回收空间的对比"></figure>

## 关键取舍

### 软删除 vs 硬删除

软删除让删除快、保留历史，代价是空间不能立刻回收；硬删除要重写整段，代价高且破坏副本恢复所需的变更历史。ES 选软删除，并靠合并分摊重写成本。

### 保留充分 vs 回收彻底

`retainForPeerRecovery` 为真时保留下界取多个来源的最小值，宁可多留也不让恢复缺数据；为假时只按全局检查点激进回收。这是"正确性优先、可回收空间换安全"的取舍，由索引是否开启软删除与恢复需求决定。

### 流式过滤 vs 全量集合

`OnlyLiveDocsPostingsEnum` 沿 postings 逐条跳过删除文档，不构建"待删集合"。收益是内存占用低、与保留文档量成正比；代价是对每个词项都要走一遍 liveDocs 判定，删除比例极低时也省不掉这部分开销。

### 删除比例触发 vs 强制回收

普通合并按 `deletesPctAllowed=20` 决定是否值得回收，强删按 `expungeDeletesAllowed=10`。前者把成本摊在合并上，后者让用户显式要求"立即清干净"——默认阈值让系统自行权衡，显式接口留给特殊场景。

## 边界与常见误解

**误解一：以为 DELETE 会立刻从段文件里物理删除文档。** 不会。它写入一条带软删除标记的 tombstone，只让文档对查询不可见，物理字节还在。

**误解二：以为删除后磁盘占用会马上下降。** 不会。只有段参与合并、且删除文档没命中保留查询时才会被跳过，空间才回收。

**误解三：以为所有软删除文档在合并时都会被丢掉。** 不。命中保留查询（seqno ≥ minRetainedSeqNo）的必须留下，支撑副本恢复与 CCR。

**误解四：以为保留锁会推进最小保留序号。** 相反。锁计数大于零时下界被冻结，防止恢复期间历史被合并清掉。

**误解五：以为 postings 裁剪会重建文档集合。** 不会。`OnlyLiveDocsPostingsEnum.nextDoc()` 流式跳过删除文档，`fullyDeletedSegment` 时直接短路。

**误解六：以为 `PrunePostingsMergePolicy` 套在哪层都行。** 不行。注释明确它必须在 `SoftDeletesRetentionMergePolicy` 之前，否则只有本来就要删的文档才会被裁掉 postings。

**误解七：以为全删段的合并算失败。** 不算。`segmentDropped=true` 时合并成功、大小记 0，段文件随后被回收。

**误解八：以为 `deletes_pct_allowed` 是"超过就不合并"。** 反过来。删除占比越高越可能触发合并，回收越早发生。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `deleteInLucene` / `softDeletesField` | 写入 tombstone 与软删除标记 |
| `server/src/main/java/org/elasticsearch/index/engine/SoftDeletesPolicy.java` | `getRetentionQuery` / `getMinRetainedSeqNo` / `acquireRetentionLock` | 保留查询与最小保留序号 |
| `server/src/main/java/org/elasticsearch/index/engine/PrunePostingsMergePolicy.java` | `OnlyLiveDocsPostingsEnum` / `fullyDeletedSegment` | 合并中流式跳过删除文档 |
| `server/src/main/java/org/elasticsearch/index/engine/SizeTrackingOneMerge.java` | `mergeFinished` / `segmentDropped` | 全删段的大小语义 |
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `setDeletesPctAllowed` / `setExpungeDeletesAllowed` | 删除比例门槛 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`SoftDeletesPolicy`、`PrunePostingsMergePolicy` 的源码出处。
- [Lucene SoftDeletesRetentionMergePolicy 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/SoftDeletesRetentionMergePolicy.html)：软删除保留策略的原始契约（本仓未包含实现源码）。
- [Elasticsearch 删除 API](https://www.elastic.co/guide/en/elasticsearch/reference/current/docs-delete.html)：DELETE 操作与软删除行为的官方说明。

## 与主核 / AI 的关系

这一页给出的核心经验是：**"逻辑删除"与"物理回收"必须是两步，中间用可查询的历史隔开。** 五点具体经验：

1. **删除写成标记。** tombstone 让删除快且保留历史，重写整段的成本分摊到合并。
2. **保留判定按序号。** seqno 下界让副本恢复能精确表达"还需要多少历史"，比布尔删除标记更可控。
3. **锁冻结边界。** 保留锁让下界在恢复期间不前进，避免"合并跑得比恢复快"导致数据缺失。
4. **跳过是流式的。** 沿 postings 逐条跳过，不建全量集合，内存与保留量成正比。
5. **零字节要如实记。** 全删段合并成功但产出 0 字节，指标区分"没产出"与"没成功"，避免把边界误读成故障。
