---
project: opensearch
feature: seqno-sentinels-min-max
title: "序号的两个哨兵值：-1 表示「一次操作都没有」，-2 表示「还没分配」，min/max 要先认出它们"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/seqno/SequenceNumbers.java
    symbols: [SequenceNumbers, LOCAL_CHECKPOINT_KEY, MAX_SEQ_NO, UNASSIGNED_SEQ_NO, NO_OPS_PERFORMED, UNASSIGNED_PRIMARY_TERM, loadSeqNoInfoFromLuceneCommit, min, max, CommitInfo]
  - path: server/src/main/java/org/opensearch/index/seqno/SeqNoStats.java
    symbols: [SeqNoStats, SEQ_NO, MAX_SEQ_NO, LOCAL_CHECKPOINT, GLOBAL_CHECKPOINT, getMaxSeqNo, getLocalCheckpoint, getGlobalCheckpoint, writeTo, toXContent]
---

# 序号的两个哨兵值：-1 表示「一次操作都没有」，-2 表示「还没分配」，min/max 要先认出它们

## 先讲个场景

分片上的每次写操作都会分到一个序号，从 0 开始递增。于是「还没有任何序号」这件事不能用一个普通数字表示——0 是合法序号。OpenSearch 用两个负数哨兵表达两种不同的「没有」：

- `NO_OPS_PERFORMED = -1`：这个分片上**一次操作都没做过**，序号起点。
- `UNASSIGNED_SEQ_NO = -2`：这次操作**还没被分配到序号**，是主分片在真正执行前占位用的。

一旦把这两个值当成普通数字参与比较，`min` 会算出 −2、`max` 会算出 −1，两者都会污染后续的所有 checkpoint 计算。因此这一组工具函数的全部难点，就是**在比较之前先认出哨兵**。

这两个「没有」的差别还体现在谁能推进它们：`NO_OPS_PERFORMED` 会被第一次成功操作直接顶掉，而 `UNASSIGNED_SEQ_NO` 只在主分片执行前短暂存在，执行后必须立刻变成真实序号，否则 `min`/`max` 的第三支会拒绝它。

这两条差别在实现上表现为：前者是状态，后者是标记。


## 一句话职责

`SequenceNumbers` 是一个纯静态工具类：定义五个常量（两个序号哨兵、一个主分片任期哨兵、以及两个 commit 数据键名），提供 `min`/`max` 的哨兵感知版本、从 Lucene commit 数据里读出 `CommitInfo`、以及一个只有两个字段的 `CommitInfo` 容器。`SeqNoStats` 则把 `maxSeqNo`、`localCheckpoint`、`globalCheckpoint` 三个量打包成可序列化、可转 JSON 的统计对象，并在构造时断言 `localCheckpoint <= maxSeqNo`。

## 机制是什么

### min/max 的分支形状完全相同，但保号方向相反

`min(minSeqNo, seqNo)` 的三支：当前值为 `NO_OPS_PERFORMED` 直接取 `seqNo`；当前值为 `UNASSIGNED_SEQ_NO` 也直接取 `seqNo`；两者都不是时，先检查**入参**不能是 `UNASSIGNED_SEQ_NO`（否则抛 `IllegalArgumentException("sequence number must be assigned")`），再返回 `Math.min`。

`max` 的代码与 `min` 逐字对应，只把最后的 `Math.min` 换成 `Math.max`。

这条对称不是巧合，而是「哨兵优先于数值」这一原则的两份拷贝。**当前值**的两支不校验入参是否为哨兵——若 `minSeqNo` 是 `-1` 而 `seqNo` 也是 `-2`，函数会安静地把 `-2` 当成新的最小值返回。**入参**的校验只发生在第三支，也就是「当前值已经是真实序号」之后。

这个不对称有实际后果：调用的顺序决定了哨兵会不会被吸收。第一次调用时当前值必然是哨兵，于是无论入参是什么都会被直接采用；只有在第二次及以后，入参的合法性才被检查。

<figure class="wiki-viz" data-viz="opensearch-f37-seqno-sentinels" data-kind="matrix-grid" data-title="五个常量与两个哨兵的语义边界"></figure>

### 从 commit 数据读回两个量

`loadSeqNoInfoFromLuceneCommit` 接受一个键值迭代器（Lucene commit 的 user data），初始把两个量都设为 `NO_OPS_PERFORMED`，然后逐条扫描：键等于 `local_checkpoint` 就解析成 `localCheckpoint`，等于 `max_seq_no` 就解析成 `maxSeqNo`，其余键忽略。

两个 `assert` 写在赋值之前：`assert localCheckpoint == NO_OPS_PERFORMED` 与 `assert maxSeqNo == NO_OPS_PERFORMED`。它们的作用不是校验数据，而是**断言「同一个键在 commit 数据里只出现一次」**——若出现两次，第二次赋值前那个 assert 就会在开启断言时失败。这是一个只在调试构建里生效的重复检测。

解析用 `Long.parseLong(entry.getValue())`，没有兜底：commit 数据里这些键若存了非数字，会直接抛 `NumberFormatException`。

### 三个 checkpoint 的约束只有一条

`SeqNoStats` 的构造函数只有一条 `assert`：`localCheckpoint <= maxSeqNo`。注释紧接着解释**为什么另外两条不成立**：「global checkpoint 可以比 maxSeqNo 与 localCheckpoint 都高，因为我们也用这个对象描述 Lucene commit 与实时统计」。

这句话点明了这个类被两种语境共用：既描述落盘的 commit（此时 global checkpoint 可能还没推进到那么远），也描述运行中的实时状态（此时 global checkpoint 可能已经超过本地记录的最大序号）。因此只对 `localCheckpoint <= maxSeqNo` 这一条必然成立的关系做断言。

<figure class="wiki-viz" data-viz="opensearch-f37-seqno-three-checkpoints" data-kind="layer-graph" data-title="三个 checkpoint 的相对位置与唯一断言"></figure>

## 数据结构长什么样


### 五个常量的值为什么这么定

`-1` 与 `-2` 不是随意取的负数：Lucene 的序号从 0 开始，因此任何负数都不会与合法序号冲突；选相邻的两个负数是为了让「未分配」比「没有操作」更小——在这个方向上，任何一次「未分配」都不该把最小值拉得比空分片还低。

任期用 0 而不是负数还有一层原因：任期会写进请求与响应、会参与比较，用 0 让「未分配」在所有合法任期（从 1 起）之前，且不需要额外的分支去识别负数。

五个常量里只有两个是序号语义，一个属于任期，两个是序列化键名。把它们混看会得出「所有常量都在描述序号」的错误印象。

`CommitInfo` 与 `SeqNoStats` 都以 `maxSeqNo` 与 `localCheckpoint` 开头，但前者只用它们做一次回读结果、后者还要再加一个 `globalCheckpoint` 并承担传输职责。两个类不是「简化版与完整版」的关系，而是「回读结果」与「对外统计」两种用途。

`CommitInfo` 的两个字段与 `SeqNoStats` 的前两个字段同名同序，这不是复制粘贴的偶然：`loadSeqNoInfoFromLuceneCommit` 的返回值可以直接转成一个只缺 `globalCheckpoint` 的统计对象，而那个缺失项由调用方另行补齐。这种「同名前缀」减少了字段映射的心智负担。

### 常量清单

| 常量 | 值 | 语义 |
|---|---|---|
| `LOCAL_CHECKPOINT_KEY` | `"local_checkpoint"` | commit 数据里的键名 |
| `MAX_SEQ_NO` | `"max_seq_no"` | commit 数据里的键名 |
| `UNASSIGNED_SEQ_NO` | `-2L` | 序号尚未分配 |
| `NO_OPS_PERFORMED` | `-1L` | 该分片还没执行过操作 |
| `UNASSIGNED_PRIMARY_TERM` | `0L` | 主分片任期尚未分配 |

五个常量全是 `public static final`，`UNASSIGNED_PRIMARY_TERM` 与两个序号哨兵分属不同维度：它描述**任期**而非序号，但同样是「未分配」的占位。它的值是 0 而不是负数——因为任期从 1 开始计数，0 天然可用作「没有」。

两个字符串键名同样是 `public`：`loadSeqNoInfoFromLuceneCommit` 用它们匹配 commit 数据，序列化侧也要写同样的键，共享常量避免两侧拼错。

### 两个容器的字段布局

| 类型 | 字段 | 可序列化？ |
|---|---|---|
| `CommitInfo` | `maxSeqNo`、`localCheckpoint` | 否（只有 `toString`） |
| `SeqNoStats` | `maxSeqNo`、`localCheckpoint`、`globalCheckpoint` | 是（`Writeable` + `ToXContentFragment`） |

`CommitInfo` 的字段是 `public final`，没有 getter——它是个纯数据搬运体，从 `loadSeqNoInfoFromLuceneCommit` 直接递给调用方。`SeqNoStats` 则有私有字段与三个 getter，因为它同时承担传输（`writeTo`/读构造）与展示（`toXContent`）两个职责。

`SeqNoStats` 的读构造是 `this(in.readZLong(), in.readZLong(), in.readZLong())`——三个字段都走 `ZLong`（zigzag 变长编码）。选 `ZLong` 而不是定长 `long`，是因为这三个量**可以取负**（哨兵值），而 `ZLong` 对小幅负数与小正数都只占一两个字节。写侧三个 `writeZLong` 与读侧顺序严格对应，没有版本号前缀。

<figure class="wiki-viz" data-viz="opensearch-f37-seqno-stats-serialization" data-kind="state-diff" data-title="SeqNoStats 的三条出口：流式读写、JSON 渲染与等值判定"></figure>

## 怎么实现的

### 三个出口共享同一组字段

`SeqNoStats` 有三条对外通道，都按同一个字段顺序走：

`writeTo` 依次写 `maxSeqNo`、`localCheckpoint`、`globalCheckpoint`；`toXContent` 先 `startObject("seq_no")`，再按同一顺序写三个字段，最后 `endObject`。于是 JSON 的形状是 `{"seq_no":{"max_seq_no":…,"local_checkpoint":…,"global_checkpoint":…}}`——**多包了一层 `seq_no` 对象**，因为 `ToXContentFragment` 被设计成「嵌在别人的对象里」而非独立文档。

`equals` 用 `getClass()` 而不是 `instanceof`：只有同为 `SeqNoStats` 才可能相等。这是因为 `SeqNoStats` 是具体类、没有子类语义；用 `instanceof` 会让子类对象与父类对象「相等」，而它们的运行时行为可能不同。`hashCode` 用 `Objects.hash` 三件套，与 `equals` 的三字段一致。

### 负哨兵为什么要用 ZLong

这一点值得单独说，因为它解释了序列化格式的选择。`maxSeqNo` 在全新分片上是 `-1`，`localCheckpoint` 也是 `-1`。若用定长 `long` 编码，每个字段固定 8 字节；用 `ZLong` 的 zigzag，`-1` 映射成 `1`、`0` 映射成 `0`，一个字节就够。

而这三个量在正常分片上可能长到很大（序号随操作单调增长），此时 `ZLong` 会退化成多个字节，但也只是按需增长。这条选择在「统计对象被频繁传输」的场景下是有意义的——`SeqNoStats` 会随集群状态与 shard stats 反复广播。

### 断言不是校验，是契约声明

三处 `assert` 各有不同用途：`loadSeqNoInfoFromLuceneCommit` 里的两条用于检测**重复键**；`SeqNoStats` 构造函数里的一条用于声明**必然成立的不等式**。

它们都只在开启断言的构建里生效。这意味着生产构建下，一条损坏的 commit 数据（比如 `local_checkpoint` 大于 `max_seq_no`）不会被拦下，而是建出一个字段关系自相矛盾的 `SeqNoStats`；重复键也不会被检出，后者会覆盖前者。


还有一条与最小值相关但容易忽略的性质：`localCheckpoint` 只会在「缺口被补上」时前进。设序号 3 已完成、序号 2 还没完成，则本地检查点停在 1——它表示「1 及以前全部完成」。于是它追不上 `maxSeqNo`，这条不等式不是巧合而是定义本身。
## 一次操作里数据怎么变

最后一个场景是 checkpoint 的三种「没到」：本地检查点落后于最大序号（有缺口）、全局检查点落后于本地（副本还没确认）、以及两者都停在 `-1`（分片还是空的）。这三种状态在 `SeqNoStats` 里可以同时出现，构造函数的唯一断言只保证第一种关系里的那一半。

设一个全新分片。`maxSeqNo` 与 `localCheckpoint` 都从 `NO_OPS_PERFORMED = -1` 起步。

第一次写入分到序号 0。聚合时调 `max(-1, 0)`：当前值是 `NO_OPS_PERFORMED`，直接返回 `0`，不校验入参。再调 `min(-1, 0)`：同样第一支命中，返回 `0`。于是两个量都成了 0。

第二次写入分到序号 1。`max(0, 1)`：当前值既不是 `-1` 也不是 `-2`，进入第三支，入参 `1` 不是 `UNASSIGNED_SEQ_NO`，返回 `Math.max(0,1) = 1`。`min` 同理留在 0——**最小值不随新操作增长**，它记的是「所有操作都已完成到哪一步」。

现在看一次真实的乱序完成：序号 1 的复制先于序号 0 完成。`localCheckpoint` 仍停在 0（因为 0 还没完成），而 `maxSeqNo` 已经是 1。这就是 `localCheckpoint <= maxSeqNo` 这条断言成立的原因：本地检查点永远追不上最大序号。

再看主分片执行前的占位：操作请求进来时序号还没分，此时它带的是 `UNASSIGNED_SEQ_NO = -2`。若把它错误地喂给已经推进过的 `min`，会命中第三支的校验并抛出「sequence number must be assigned」——**这条异常就是「不许把未分配当成真实序号」的落点**。

最后看 commit 回读：从 Lucene commit 数据里读到 `local_checkpoint=5`、`max_seq_no=7`，`loadSeqNoInfoFromLuceneCommit` 逐条扫描，两个量分别被赋值，返回 `CommitInfo(7, 5)`。若这两条键都没出现，两个量保持 `-1`——这个结果与「全新分片」无法区分，也正因如此，`NO_OPS_PERFORMED` 被同时用作「没有数据」与「没有操作」两种「没有」。


再看一次跨节点传递：主分片把 `SeqNoStats` 写进集群状态，副本读出来只关心其中的 `global_checkpoint`——它是「可以安全地应用到哪一步」的界。三个字段里两个在传输中只是附带信息，但必须一起传，因为它们构成一个自洽的状态快照；只传全局检查点会让接收方无法校验「本地是否落后」。
## 关键取舍

- **两个负哨兵而不是 Optional。** 用原始 `long` 保持与 Lucene 的序号类型一致；代价是每个比较都要先认出哨兵。
- **min/max 是工具函数而非方法。** 调用方自己持有当前值、自己决定何时更新；代价是哨兵吸收的顺序依赖调用顺序。
- **入参校验只在第三支。** 让「第一次聚合」无需担心入参合法性；代价是「当前值仍是哨兵时传入未分配序号」不会被拦。
- **assert 只声明契约不做事后校验。** 生产构建零开销；代价是损坏数据不会被拦下，重复键也不会被检出。
- **`SeqNoStats` 三字段用 ZLong。** 小值（含负哨兵）只占一两字节；代价是格式不自描述，读侧顺序必须与写侧一致。

## 边界与常见误解

- **`NO_OPS_PERFORMED` 与 `UNASSIGNED_SEQ_NO` 是两回事。** 前者是「分片的历史为空」，后者是「这次操作还没有序号」；把 `-2` 当成「更早的起点」会让 min 永远停在 −2。
- **`min` 与 `max` 不校验当前值里的哨兵。** 只有入参被检查；当前值为 `-2` 时，任何入参都会被直接采用。
- **`SeqNoStats` 不校验 `globalCheckpoint`。** 它可能高于 `maxSeqNo`，注释写明这是为了兼容「描述 commit」与「描述实时统计」两种用途。
- **`toXContent` 的层级比字段名多一层。** 三个字段被包在 `seq_no` 对象里，不是顶层键。
- **`MAX_SEQ_NO` 这个常量名同时是字段语义。** `SequenceNumbers.MAX_SEQ_NO` 是字符串键 `"max_seq_no"`，而 `SeqNoStats` 里另有一个同名私有常量指向同一个字符串；两处必须一致。
- **`CommitInfo` 不可序列化。** 它只有 `toString`，没有 `writeTo`；跨节点传递要用 `SeqNoStats` 而非它。
- **序号的负数区间不可用作业务值。** 任何需要「用负数编码特殊含义」的上层逻辑，都会与这两个哨兵撞车。
- **`SeqNoStats` 的 `equals` 用 `getClass` 而非 `instanceof`。** 同一组数值但类型不同（例如未来出现的子类）不会被判相等。
- **`min`/`max` 对同一个入参可能给出不同结论。** 当前值是哨兵时入参未分配也被接受，当前值已推进时同样的入参直接抛异常。

## 源码落点

- [常量定义](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/SequenceNumbers.java#L43-L62)：两个 commit 键名、两个序号哨兵与主分片任期哨兵。
- [从 commit 回读](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/SequenceNumbers.java#L64-L86)：初值为 `-1`、逐条匹配键、两条重复检测断言、无兜底的 `parseLong`。
- [min 的哨兵感知](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/SequenceNumbers.java#L88-L113)：三支结构与第三支的入参校验。
- [max 的对称实现](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/SequenceNumbers.java#L115-L140)：与 min 逐字对应、只换最后的比较函数。
- [CommitInfo 容器](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/SequenceNumbers.java#L142-L158)：两个 `public final` 字段与 `toString`。
- [SeqNoStats 的断言与三出口](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/SeqNoStats.java#L44-L120)：构造断言的注释理由、读写的 `ZLong` 顺序、`toXContent` 的 `seq_no` 包裹与 `equals` 的 `getClass` 比较。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/index/seqno/SequenceNumbers.java` 与 `SeqNoStats.java`，本页所有符号的出处。
- [Lucene 的 `IndexWriter` 提交数据](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/IndexWriter.html)：本页只用它确认「commit 会携带一组用户自定义的字符串键值」这一机制，不引用其内部实现。

## 与主核 / AI 的关系

序号系统决定了副本之间「哪些操作算已完成」的共同认知。这里的两个哨兵是这个认知的边界条件：`-1` 让空分片有起点，`-2` 让未分配可表达。把这套规则用在任何「进度/水位」类比上都要注意两点——最小值不随新操作增长、全局水位可以高于本地最大值，而唯一的硬约束只有「本地检查点不超过最大序号」。
