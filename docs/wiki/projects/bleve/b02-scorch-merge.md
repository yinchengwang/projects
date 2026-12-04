---
project: bleve
feature: scorch-merge
title: 段合并计划与执行
page_type: feature
schema_version: 1
refs:
  - path: index/scorch/mergeplan/merge_plan.go
    symbols: [Plan, MergePlanOptions, DefaultMergePlanOptions, MaxSegmentsPerTier, TierGrowth, SegmentsPerMergeTask, ScoreSegments, CalcBudget]
  - path: index/scorch/merge.go
    symbols: [mergerLoop, ForceMerge, planMergeAtSnapshot, mergeBatch, parseMergePlannerOptions]
---
## 一句话职责

在后台持续判断「现在该把哪几个段合成一个」，把选中的段重写成一个新段文件，并在过程中处理「合并期间又有新删除」这类并发变化。

## 机制是什么

合并分两层：**计划器**（纯函数，`mergeplan` 包，不知道文件系统存在）与 **执行器**（`Scorch.mergerLoop` + `planMergeAtSnapshot`，负责真读写）。

计划器的输入是一组 `Segment` 接口（`Id`、`FullSize`、`LiveSize`、`HasVector`、`FileSize`、`LiveFileSize`）与一份 `MergePlanOptions`，输出是一个 `MergePlan`——里面只有若干 `MergeTask`，每个 task 是一组该合并的段。`MergePlanOptions` 的字段就是策略旋钮：`MaxSegmentsPerTier`（每层最多几段）、`MaxSegmentSize`（合并后最大文档规模）、`MaxSegmentFileSize`（带向量的段最大文件字节）、`TierGrowth`（每层增长倍率）、`SegmentsPerMergeTask`（每个任务几段）、`FloorSegmentSize`（小段按此下限计）、`FloorSegmentFileSize`（同上，文件口径）、`ReclaimDeletesWeight`（回收删除的权重）、以及两个可注入的函数 `CalcBudget` 与 `ScoreSegments`。

默认值 `DefaultMergePlanOptions` 是：每层 10 段、最大段 500 万（按文档计）、最大段文件 4 GiB、层增长 10 倍、每任务 10 段、段下限 2000、回收删除权重 2.0。另有 `SingleSegmentMergePlanOptions` 专门用于「强制合成单段」：每层 1 段、层增长 1.0、段下限 1<<30，实际效果是把所有段视为同层、必须全部合并。

设计上刻意模仿 Lucene 的 TieredMergePolicy：源码注释直接标注灵感来源与一篇可视化博客。核心思想是**分层预算**——不是「超过 N 个段就合并」，而是先算出「这么多字节的数据，理想情况下需要几个段」，超预算才动。

两个预置选项集分别服务两种场景，差别只在「要不要一次压平」。`DefaultMergePlanOptions` 是「常态巡航」的配置，目标是让段数稳定在预算附近；`SingleSegmentMergePlanOptions` 是「压成一个段」的配置，它把 `MaxSegmentsPerTier` 设为 1、`TierGrowth` 设为 1.0、`FloorSegmentSize` 与 `FloorSegmentFileSize` 都设成极大值，效果是把所有段压到同一层、于是每一轮都倾向合并、直到只剩一个段。`ForceMerge` 传 nil 时用的正是后者。

`BudgetCurrency` 是「用什么口径算预算」的枚举：`FileSizeBudget` 用段文件的存活字节数，`LiveSizeBudget` 用逻辑存活大小。选择规则写在 `BudgetCurrency()` 里——`FloorSegmentFileSize > 0` 就走文件口径，否则走逻辑口径。这个开关存在的理由是：段里一旦带向量，逻辑大小（文档数）与实际文件大小会严重脱节，按文档数算出来的预算会把文件撑爆。

## 怎么实现的

`plan` 的流程是教科书式的候选打分。开头两个短路：段数 ≤ 1 直接返回 nil；options 为 nil 用默认值。接着按 `LiveSize` 降序排序（保证候选顺序稳定），扫描一遍求出最小 `LiveSize` 与最小 `LiveFileSize`，同时筛出「可合并段」：`liveSize < MaxSegmentSize/2`，若该段有向量还要额外满足 `liveFileSize < MaxSegmentFileSize/2`——注释解释了为什么带向量的段要双重判定：按文档数算合格，但文件可能已经太大。

预算计算走 `CalcBudget`：从最小段的尺寸（先 `RaiseToFloorSegmentSize`/`RaiseToFloorSegmentFileSize` 抬到下限）作为第一层尺寸，逐层累加 `MaxSegmentsPerTier`、每层尺寸乘 `TierGrowth`，直到剩余总量小于一层的容量，最后用 `math.Ceil` 收尾。返回的整数就是「理想段数」。用哪个尺寸口径由 `BudgetCurrency()` 决定：`FloorSegmentFileSize > 0` 时用文件大小，否则用存活大小。

主循环条件是 `len(eligibles) > 0 && (len(eligibles)+numMergeTasks) > budgetNumSegments`——即「现有段数 + 已计划任务数」仍超预算就继续。每一轮对每个起点 `startIdx` 尝试构造一个至多 `SegmentsPerMergeTask` 段的候选组（roster），累计尺寸达到 `MaxSegmentSize` 就跳过该段（不是中断，是 continue，所以能跳过超大段继续凑）；带向量的段再加文件大小的同款检查。对每个非空候选组调 `ScoreSegments` 打分，用 `rosterCandidate.betterThan` 挑最优。

`ScoreSegments` 的公式是三因子乘积：`balance`（最大段的存活大小占总存活大小的比例，衡量「大小是否均衡」）× `pow(totAfterSize, 0.05)`（温和地偏向小合并，指数刻意压得很小，注释说太大就会为了躲开大合并而做出糟糕的小合并）× `pow(nonDelRatio, ReclaimDeletesWeight)`（存活/全量之比，强烈偏向能回收删除的合并）。**分数越小越好**。

`betterThan` 在比分数之前先加两条硬规则：如果自己是多段而对方是单段且该单段**全活**（`LiveSize == FullSize`），自己更优；反之自己是单段全活则更差。这条规则避免了「把一个干净的整段拆去和别的段混」这种纯亏的合并。选中后有一条额外门槛：只有 `len(bestRoster) > 1` 或该单段存在删除（`LiveSize < FullSize`）才真的产生任务——一个没有删除的单段没必要重写。

执行侧 `planMergeAtSnapshot` 先决定计划从哪来：`ctrlMsg.ctx` 里若带了 `mergePlanFunc` 就用它（测试与外部定制入口），否则把快照里所有 `PersistedSegment` 挑出来交给 `mergeplan.Plan`。没有任务就计数 `TotFileMergePlanNone` 返回。有任务则对每个 task 建一个 `mergeBatch`（含 snapshots、filenames、segments、drops 位图、新段 id 与文件名 `zapFileName`），跳过 `LiveSize() == 0` 的段，把源文件名登记进 `batch.filenames`（用于合并完成后删除不可删标记），调 `s.segPlugin.MergeUsing(batch.segments, batch.drops, path, cw.cancelCh, s, s.segmentConfig)` 生成新文件，再 `OpenUsing` 打开它，把 `BytesRead` 累加后写回新段。全程受 `closeChWrapper` 控制，索引关闭或 ctx 取消时能在下一个机会点退出。

`mergerLoop` 的调度很讲究。它不需要被唤醒就能干活：每轮先看 `ourSnapshot.epoch != lastEpochMergePlanned` 且没有待处理控制消息，就设成默认控制消息开始一轮。真正阻塞在末尾——把一个 `epochWatcher`（纪元 = 已计划过的纪元）交给 persister 通道，然后等 persister 回关这个通道，或者等 `forceMergeRequestCh`。也就是说 **persister 是 merger 的节拍器**：落盘推进了纪元，合并才跟进，这个「落盘优先」的顺序是有意的。

`ForceMerge` 是外部触发入口：先比 `TotFileMergeForceOpsStarted` 与 `TotFileMergeForceOpsCompleted`，已有强制合并在跑就报「force merge already in progress」；然后校验 options（`ValidateMergePlannerOptions` 只查一条：`MaxSegmentSize` 不得超过 `MaxSegmentSizeLimit` = 2^31-1，注释说明这个上限来自 hit-1 优化与 uint31 编码），构造 `mergerCtrl` 送进 `forceMergeRequestCh`，阻塞等 `doneCh`。

## 关键取舍

**源码事实：** 计划器完全不 I/O，`MergePlanOptions` 的 `CalcBudget` 与 `ScoreSegments` 是可注入函数字段，默认实现是包级函数 `CalcBudget` 与 `ScoreSegments`。**源码事实：** `plan` 对超大段用 `continue` 跳过而不是 `break`，因此一个超大段不会阻塞后面小段的合并。**源码事实：** `mergeplan` 的源码注释明确写着灵感来自 Lucene 的 TieredMergePolicy，并给了可视化博客链接。**源码事实：** `MaxSegmentSizeLimit` 是 `1<<31 - 1`，原因是 hit-1 优化与 max 编码使用 uint31。**源码事实：** mergerLoop 的阻塞点是「把 epochWatcher 交给 persister」，persister 落盘推进纪元后才 `close` 通知，因此合并节奏由落盘驱动而非定时器。**源码事实：** 合并期间新增的删除由 `mergedSegmentHistory` 记录 old→new 文档号映射，`introduceMerge` 里用 `roaring.AndNot` 算出「合并开始后新增的删除」再翻译到新段文档号上。

**架构推论：** 「计划与执行分离」让合并策略可以独立单测（`mergeplan` 有 2.5 万字节的测试文件），也让调用方能注入自定义策略而不改索引实现。

**架构推论：** 三因子打分 + 单段全活优先规则，本质是在「段数量」「段大小均衡」「删除回收」三个目标间做加权。这套启发式没有最优解，只能靠可调旋钮。

**架构推论：** 用「落盘推进纪元」驱动合并，牺牲了合并的实时性，换来了「合并在稳定输入上做」的简单性；若合并先于落盘跑，就会反复合并同一批内存段。

**架构推论：** `ForceMerge` 用两个计数器的差值做互斥（没有锁、没有 bool 标志），这是一个轻量的「在飞操作计数」模式，代价是进程崩溃后计数不归零（只在内存里，重启即重置）。

**而有一处主核明显更强：写放大与回收的可解释性。** 主核 `engine/db/` 的 B-tree 页分裂/合并是确定性的、可推理的，页级回收由 `VACUUM` 与空闲空间地图精确驱动；Scorch 的合并是启发式的，写入放大倍数无法从配置直接算出，只能靠统计量（`TotFileMergeZapTime`、`TotFileMergePlanTasks` 等）事后观察。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `index/scorch/mergeplan/merge_plan.go` | `Plan` | 计划器入口，纯函数，不做 I/O |
| `index/scorch/mergeplan/merge_plan.go` | `MergePlanOptions` | 策略旋钮 + 两个可注入的函数字段 |
| `index/scorch/mergeplan/merge_plan.go` | `DefaultMergePlanOptions` | 默认：每层 10 段、段 500 万、文件 4 GiB、层增 10 倍 |
| `index/scorch/mergeplan/merge_plan.go` | `MaxSegmentsPerTier` | 每层段数上限，越小合并越激进 |
| `index/scorch/mergeplan/merge_plan.go` | `TierGrowth` | 每层尺寸增长倍率，决定分层台阶 |
| `index/scorch/mergeplan/merge_plan.go` | `SegmentsPerMergeTask` | 单个任务合并几段 |
| `index/scorch/mergeplan/merge_plan.go` | `CalcBudget` | 按层爬楼梯算出「理想段数」预算 |
| `index/scorch/mergeplan/merge_plan.go` | `ScoreSegments` | 均衡度 × 规模 × 删除回收 三因子打分 |
| `index/scorch/merge.go` | `mergerLoop` | 后台合并协程，以 persister 落盘为节拍 |
| `index/scorch/merge.go` | `planMergeAtSnapshot` | 取计划、建 mergeBatch、调插件 MergeUsing、重开新段 |
| `index/scorch/merge.go` | `mergeBatch` | 一批待合并段 + 新段 id/文件名 + 删除位图 |
| `index/scorch/merge.go` | `ForceMerge` | 外部强制合并，用两个计数差值做互斥 |
| `index/scorch/merge.go` | `parseMergePlannerOptions` | 从配置读 `scorchMergePlanOptions` 并校验 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [Lucene TieredMergePolicy](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/TieredMergePolicy.html)
- [可视化 Lucene 段合并](https://blog.mikemccandless.com/2011/02/visualizing-lucenes-segment-merges.html)
- [zapx 段格式](https://github.com/blevesearch/zapx)

## 与主核 / AI 的关系

主核 `engine/db/` 的空间回收是确定性的（页级空闲空间地图 + `VACUUM`），Scorch 的合并是启发式的（分层预算 + 多因子打分）。这两条路的差别，正好对应 agent 系统里「垃圾回收」与「缓存压缩」的两种做法。

**其一，策略与执行必须分离。** `mergeplan` 是纯函数包，能对着一组假段算出计划并断言结果；`mergerLoop` 只管读写文件。**agent 的上下文裁剪策略也应做成纯函数**（输入是消息列表与预算，输出是保留/丢弃决策），才能真正单测。

**其二，预算式判定优于阈值判定。** 「超过 N 个段就合并」在任何数据规模下都会失衡；「按层算出理想段数再比」自动适配规模。**agent 的记忆压缩同理：不该写死「超过 50 条就摘要」，而应按 token 预算算出「理想保留条数」。**

**其三，多目标要有可调权重，而不是硬编码。** `ReclaimDeletesWeight` 让「回收删除」的优先级可调，注释还特意提示 3.0 已经太大。**凡是有多个互相冲突的目标，都要把权重暴露出来并写下「调到多少会失控」。**

**其四，跳过而非中断。** `plan` 遇到超大段用 `continue`，保证一个异常大的对象不会阻塞整体推进。**agent 处理批量任务时，单条超大输入应被跳过并记录，而不是让整批失败。**

**其五，节拍器要显式。** merger 以 persister 的纪元推进为节拍，避免了「在未落盘的数据上反复合并」。**多阶段流水线里，下游必须以「上游完成」为触发条件，并把这个依赖写在代码结构里，而不是靠 sleep 或轮询。**
