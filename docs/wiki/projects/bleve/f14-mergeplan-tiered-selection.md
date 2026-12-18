---
project: bleve
feature: mergeplan-tiered-selection
title: 合并计划的分层挑选：预算、评分与候选名单
page_type: feature
schema_version: 2
refs:
  - path: index/scorch/mergeplan/merge_plan.go
    symbols: [Plan, plan, MergePlanOptions, DefaultMergePlanOptions, MaxSegmentsPerTier, FloorSegmentSize, ReclaimDeletesWeight, BudgetCurrency, RaiseToFloorSegmentSize, CalcBudget, ScoreSegments, rosterCandidate]
  - path: index/scorch/merge.go
    symbols: [mergerLoop, planMergeAtSnapshot, parseMergePlannerOptions, ForceMerge, mergeBatch]
---

# 合并计划的分层挑选：预算、评分与候选名单

## 先讲个场景

一个长跑的搜索服务，每分钟都有一批新文档写入。Scorch 每批写都造一个不可变段，段一旦发布就不再改。几小时后，索引里躺着几千个段：大的几十万文档，小的只有几十个文档，其中一些还积累了一堆逻辑删除。查询一个词要逐个段查倒排、再归并结果，段数一多，单次查询的 CPU 开销和文件句柄数就跟着涨。

这时后台合并器醒来做一件事：不是把所有段无脑拼成一个巨段，而是先问「现在允许多少个段存在」，再在允许的预算里挑出**哪几个段合在一起最划算**。小段和大段不会被硬凑到同一批——因为合并一个大段意味着把它整个重写一遍，写放大极高；而把一堆体量相近的小段拼起来，既减少段数又几乎不浪费 IO。删除比例高的段则被优先考虑，因为合并正好能把那些逻辑删除的文档真正丢掉。

这套挑段逻辑就是 `mergeplan` 包。它是一个**纯函数式的计划器**：输入一段 `Segment` 接口切片和一份 `MergePlanOptions`，输出一个 `MergePlan`，里面是一组 `MergeTask`。计划器不读文件、不写文件、也不碰索引的根快照——它甚至不知道这些任务会不会被执行、以什么顺序执行。执行是 `scorch` 包里 `mergerLoop` 与 `planMergeAtSnapshot` 的事。把「挑哪些段」与「怎么合段」切开，是这个设计最关键的一条缝：调参的人只改选项，合并执行的人只管把任务落地。

`<figure class="wiki-viz" data-viz="bleve-mergeplan-tier-tree" data-kind="tree-ops" data-title="段按大小分层进入合并候选：只有体量相近的段才被放进同一批"></figure>`

## 一句话职责

按段大小的对数层计算「应该保留多少段」的预算，再用打分函数从候选段里挑出体量相近、删除可回收的批次，输出一组待合并的段名单，不负责执行合并。

## 机制是什么

### 计划器是一个纯函数

`Plan(segments, o)` 只是对 `plan(segments, o)` 的一层包装。它没有全局状态，也不持有索引引用。输入的每个段只需实现 `Segment` 接口的六个方法：`Id()` 给稳定排序键，`FullSize()` 给逻辑删除前的完整大小，`LiveSize()` 给存活数据大小，`HasVector()` 标记是否含向量，`FileSize()` 与 `LiveFileSize()` 给落盘文件大小。计划器只靠这几个数字做决定，因此同一组段、同一份选项，无论跑多少次都得到同一份计划——这让计划本身可以被单测、被 `ToBarChart` 画成 ASCII 调试图、也可以被 `DumpQuery` 之类的工具旁路观察。

### 三步走：过滤、算预算、滚动挑批

`plan` 的主干分三段。第一段是**过滤与排序**：先把输入切片复制一份（不改调用方的顺序），按 `LiveSize` 从大到小排；同时记录全场最小的 `LiveSize` 与最小的 `LiveFileSize`，并筛出「够小」的段进入 `eligibles`。够小的判据是 `liveSize < MaxSegmentSize/2`；含向量的段还要额外满足 `liveFileSize < MaxSegmentFileSize/2`，避免把向量文件塞进超过 4GiB 的合并输出。

第二段是**算预算**。`CalcBudget(eligibles 总量, 最小段大小, o)` 模拟一条对数增长的「理想段阶梯」：第一层每段 `firstTierSize` 字节，每层最多 `MaxSegmentsPerTier` 段，上一层装满就把层大小乘 `TierGrowth`，继续往上装，直到把总量铺完。得到的 `budgetNumSegments` 就是「在理想状态下，这么多数据应该被摊成多少段」。当前候选段数超过这个预算，就有活要干。

第三段是**滚动挑批**。只要 `len(eligibles)+numMergeTasks > budgetNumSegments`，就从 `eligibles` 里枚举所有连续起点，每个起点向后收集最多 `SegmentsPerMergeTask` 个段，得到一个候选名单 `roster`。每个名单交给 `ScoreSegments` 打分，选分数最低的（越低越好）作为本轮 `best`。把 `best` 变成一个 `MergeTask`，从 `eligibles` 里移除这些段，再回到循环——直到段数降到预算以内、或者再也凑不出合法名单。

### 打分：平衡 × 体积 × 删除回收

`ScoreSegments` 的公式有三项。第一项 `balance` 用最大段的抬高后大小除以全组抬高后大小之和，衡量这批段是不是「差不多大」；比值越接近 1 说明越均衡。`RaiseToFloorSegmentSize` 把小于 `FloorSegmentSize` 的段一律抬到这个地板，防止一堆几字节的微小段把分母搅乱、形成长尾。第二项是 `totAfterSize^0.05`，一个非常温和的惩罚，让大批量合并略微吃亏——指数刻意取得很小，避免为了避开大合并反而挑出一堆质量差的微小合并。第三项 `nonDelRatio^ReclaimDeletesWeight`，其中 `nonDelRatio = totAfterSize/totBeforeSize`：删除越多，这个比值越小，分数越低，越容易被选中。`ReclaimDeletesWeight` 默认 2.0，注释里提醒 3.0 已经接近过高。

### 两个预算口径

`BudgetCurrency()` 决定预算以什么为单位：若 `FloorSegmentFileSize > 0` 走 `FileSizeBudget`，用文件字节数；否则走 `LiveSizeBudget`，用存活数据量。这个开关是给向量段准备的——向量的内存段大小与落盘文件大小差别很大，用文档数口径会误判。默认选项里 `FloorSegmentFileSize` 为零，所以走 `LiveSizeBudget`；`SingleSegmentMergePlanOptions` 把它设成 1<<40，于是强制走文件口径。

### 与执行器的边界

`mergerLoop` 拿到新 epoch 的根快照后调 `planMergeAtSnapshot`。后者默认只把实现了 `segment.PersistedSegment` 的段交给计划器——内存段由持久化路径上的 `mergeAndPersistInMemorySegments` 处理，不走这个分层计划。计划返回空就记 `TotFileMergePlanNone` 直接返回；非空则为每个 `MergeTask` 建一个 `mergeBatch`，分配新的 `newSegmentID` 与 `.zap` 文件名，调 `segPlugin.MergeUsing` 真正合段。计划器只决定「合谁」，执行器决定「何时合、怎么合、合完怎么引入」。

`<figure class="wiki-viz" data-viz="bleve-mergeplan-roster-state" data-kind="collection-state" data-title="候选名单的状态：按层级与体量排序，逐轮挑出得分最低的一批"></figure>`

## 数据结构长什么样

### Segment 接口：计划器看到的全部世界

```go
type Segment interface {
    Id() uint64
    FullSize() int64
    LiveSize() int64
    HasVector() bool
    FileSize() int64
    LiveFileSize() int64
}
```

六个方法全是只读的。注意 `FullSize` 与 `LiveSize` 的差就是逻辑删除占的空间；计划器不接收「删除列表」，只看这两个数字的比值。`Id()` 是 uint64，用作稳定排序与去重键——`removeSegments` 用指针相等（`segment == r`）从 eligibles 里剔除已选段，并重排后保持剩余段的相对顺序稳定，这让计划可复现。

### MergePlanOptions：可调的旋钮

`MaxSegmentsPerTier` 是每层最多放几段，`TierGrowth` 是层与层之间的倍率，两者共同定义理想阶梯。`MaxSegmentSize` 限制合并输出的最大存活大小，`MaxSegmentFileSize` 限制含向量段的文件大小上限——超过上限的段既不会被选进候选（在 `plan` 的过滤阶段被挡掉），也不会被加进 roster（`rosterLiveSize+liveSize >= MaxSegmentSize` 时直接 `continue`）。`SegmentsPerMergeTask` 是一次合并最多收几个段，`FloorSegmentSize` 是微小段的抬高地板，`ReclaimDeletesWeight` 控制删除回收的偏好强度。`CalcBudget` 与 `ScoreSegments` 是两个可选的函数字段：留空就走包级默认实现，注入自定义函数就能替换预算算法或评分公式，不需要改 `plan` 的主干。

### 默认值与单段模式

`DefaultMergePlanOptions` 给出 10/10/10 的组合：每层 10 段、层增长 10 倍、每次合并 10 段，`MaxSegmentSize` 是 5,000,000，`FloorSegmentSize` 是 2000，`ReclaimDeletesWeight` 是 2.0。`SingleSegmentMergePlanOptions` 是另一套极端配置：`MaxSegmentsPerTier=1`、`TierGrowth=1.0`、`FloorSegmentSize=1<<30`，意味着预算恒为一大层一段，只有全合才算收敛——这正是 `ForceMerge` 不传选项时默认拿它做全量合并的原因。`ValidateMergePlannerOptions` 只守一条硬线：`MaxSegmentSize` 不得超过 `MaxSegmentSizeLimit`（1<<31-1），因为 hit-1 优化把段内编码限制在 uint31 里。

### rosterCandidate：一轮评估的中间产物

```go
type rosterCandidate struct {
    segments []Segment
    score    float64 // 越低越好
}
```

它不是最终输出，只是「当前枚举到的最佳名单」的暂存。`betterThan` 有一条特殊规则：如果「我」是多段名单、「对手」是单段且该段完全存活（`LiveSize()==FullSize()`），那么我更好；反过来如果我就是那个完全存活的单段而对手是多段，我更差。这条规则压过分数比较，目的是阻止计划器因为分数低而反复挑「一个已经很干净的大段」做无意义的重写。除此之外才比较 `score`，小者胜。

### MergePlan 与 MergeTask

`MergePlan` 只有一个字段 `Tasks []*MergeTask`；`MergeTask` 也只有 `Segments []Segment`。计划器保证「一个段最多出现在一个任务里」——这是 `plan` 注释里的契约，靠每轮 `removeSegments` 实现。不在任何任务里的段表示保持原样、不参与合并。计划器不记录任务的执行顺序、目标文件名、预期输出大小；这些是执行器在 `mergeBatch` 里补的字段（`newID`、`newFilename`、`newDocNums`、`drops` 等）。把计划做得这么薄，是为了让「挑段」这件事完全可测试。

### 与统计计数的对应

`merge.go` 用一组原子计数记录每一步：`TotFileMergePlan` 是调用计划次数，`TotFileMergePlanOk` 是有任务的次数，`TotFileMergePlanNone` 是空计划，`TotFileMergePlanTasks` 是产出的任务数，`TotFileMergePlanErr` 是计划失败数。`TotFileMergePlanTasksSegmentsEmpty` 记录空任务，`TotFileMergePlanTasksErr` 记录执行阶段的错误。运维看这些计数就能区分「没到合并阈值」与「计划器出错」——两者都表现为段数不下降，但根因完全不同。

## 怎么实现的

### 第一步：复制输入并按存活大小降序排

`plan` 一开头就拒绝 `len(segmentsIn) <= 1`：零段或一段没有合并意义，直接返回 `nil, nil`。选项为空则取 `DefaultMergePlanOptions` 的地址。然后 `segments := append([]Segment(nil), segmentsIn...)` 做一次浅拷贝，再 `sort.Sort(byLiveSizeDescending(segments))`。复制是硬要求：后面的 `removeSegments` 会反复重排切片，绝不可以在调用方的快照段列表上原地改。降序排序决定了后续「从每个起点向后收集」的语义——起点总是当前最大的候选段，向后遇到的只会越来越小。

### 第二步：记录最小段大小，筛出够小的候选

循环里 `minLiveSize` 与 `minLiveFileSize` 不断取更小值，初值是 `math.MaxInt64`。这两个最小值后面会被抬高到地板，作为 `CalcBudget` 的第一层大小（firstTierSize）。注意它们是**全场最小**而不是候选集最小——即使某个段太大被淘汰，它的大小仍可能成为阶梯的起点。这是有意的：阶梯描述的是「数据天然的最小粒度」，不该被候选过滤结果改变。

### 第三步：候选资格的双重门槛

`isEligible := liveSize < o.MaxSegmentSize/2`。用一半作为门槛而不是 `MaxSegmentSize` 本身，是为了给合并输出留出余量：两个各小于一半的段合起来才不会直接顶到上限。对含向量的段再加一道 `liveFileSize < o.MaxSegmentFileSize/2`。两道门槛都过了才 append 进 `eligibles`，同时累加 `eligiblesLiveSize` 与 `eligiblesLiveFileSize`。这道过滤把「大段重写」从源头排除——大段仍可能被合并，但要等到它不再是全场最大的一半之后。

### 第四步：按货币口径抬高地板并算出预算

`currency := o.BudgetCurrency()` 返回 `FileSizeBudget` 或 `LiveSizeBudget`。前者把 `minLiveFileSize` 用 `RaiseToFloorSegmentFileSize` 抬高，拿 `eligiblesLiveFileSize` 做总量；后者把 `minLiveSize` 用 `RaiseToFloorSegmentSize` 抬高，拿 `eligiblesLiveSize` 做总量。然后调 `calcBudget`。两个抬高函数都是「取较大者」：`if s > floor return s; return floor`。地板的意义是把微小段当成同一尺寸，避免预算阶梯被几个几乎为空的段带偏。

### 第五步：CalcBudget 怎么爬对数阶梯

`CalcBudget` 先把 `tierSize` 钳到至少 1、`maxSegmentsPerTier` 钳到至少 1、`tierGrowth` 钳到至少 1.0——这是对坏选项的防守，避免死循环。循环里算 `segmentsInTier = totalSize / tierSize`：如果这个数小于 `maxSegmentsPerTier`，说明这一层装得下剩余全部，加上 `ceil(segmentsInTier)` 后 `break`；否则这一层装满，预算加 `maxSegmentsPerTier`，总量减掉这一层的字节数，再把 `tierSize` 乘上 `tierGrowth` 进入下一层。于是 10 倍增长下，预算随总量呈对数增长：数据涨 10 倍，理想段数只多一层。

### 第六步：全删段先单独成批

在滚动挑批之前，`plan` 扫一遍 `eligibles`，把 `LiveSize() <= 0` 的段收进 `empties`。如果有，就先追加一个只含这些段的 `MergeTask`，再用 `removeSegments` 把它们从 `eligibles` 移除。这些段已经没有任何存活文档，合并它们只为回收删除标记与文件，不需要参与打分。把它们提前剥离，也让后续评分分母不会被零值干扰（`ScoreSegments` 遇到 `totAfterSize <= 0` 会直接返回 0）。

### 第七步：枚举起点、收集 roster

外层循环条件是 `len(eligibles) > 0 && (len(eligibles)+numMergeTasks) > budgetNumSegments`。注意括号里加上 `numMergeTasks`：每产生一个任务，段数就在「计划结果」里少一段，所以要用「剩余候选 + 已产出任务数」与预算比较。内层对每个 `startIdx` 从该位置向后走，最多收 `SegmentsPerMergeTask` 段；每收一段前检查 `rosterLiveSize+liveSize >= MaxSegmentSize` 就跳过该段（不是 `break`，后面更小的段仍可能放得进来）。含向量段时再检查文件尺寸和是否超过 `MaxSegmentFileSize`。这是一个**贪心窗口**：受大小上限约束，窗口不必连续。

### 第八步：给每个 roster 打分并选最佳

`rosterScore := scoreSegments(roster, o)` 得到分数，构造 `rosterCandidate`，用 `betterThan` 与当前 `best` 比较。默认 `scoreSegments` 就是包级 `ScoreSegments`；如果选项里注入了自定义函数，这里就走自定义逻辑——这是计划器唯一的扩展点之一。有用的细节：分数越低越好，但 `betterThan` 对「完全存活的单段」有特殊优先级，防止计划器把资源浪费在重写干净大段上。枚举完所有起点后若 `best == nil`，说明没有合法名单，直接把已积累的 `rv` 返回。

### 第九步：合法性检查与移除

`bestRoster` 只有在 `len > 1`，或者 `len == 1 且 LiveSize() < FullSize()`（单段但有删除可回收）时才会变成真正的 `MergeTask`。这是最后一道闸门：合并一段没有删除的段毫无收益。通过后 `numMergeTasks++`，再 `removeSegments(eligibles, bestRoster)` 把这些段移出候选池。移除保持剩余顺序稳定，所以下一轮枚举的顺序与上一轮一致，计划结果可复现。

### 第十步：评分公式的三项如何共同起作用

把 `ScoreSegments` 展开看：`balance = RaiseToFloorSegmentSize(segments[0].LiveSize()) / totAfterSizeFloored`。因为段是按降序排的，`segments[0]` 是这批里最大的段；它占总量的份额越接近 1，说明大小越悬殊（一个大段 dominates），份额越小说明越均衡。`score = balance * pow(totAfterSize, 0.05)`：指数 0.05 极小，意味着批次大小对分数的直接影响很弱，主要靠 `balance` 做主排序。最后 `score *= pow(nonDelRatio, ReclaimDeletesWeight)`：一批若有一半是删除，`nonDelRatio` 约 0.5，平方后分数降到约四分之一，优先级大幅上升。三项相乘而不是相加，是为了让「删除多」能把一个本来体量不均衡的批次也拉到前面。

### 第十一步：执行器如何接住计划

`mergerLoop` 在 `ourSnapshot.epoch != lastEpochMergePlanned` 时才安排一次新计划，并先触发 `EventKindPreMergeCheck`；没有事件处理器时默认继续，处理器返回 false 就 `DecRef` 后重试——注意它不阻塞等待，而是 `continue OUTER`，因为长时间等待期间根快照可能已经有更多新段。`planMergeAtSnapshot` 若从 ctx 里拿到 `mergePlanFunc` 就用自定义计划，否则只筛 `segment.PersistedSegment` 交给 `mergeplan.Plan`。计划返回后逐个任务建 `mergeBatch`：分配 `newSegmentID`、`newFilename`，取各段的 `deleted` 位图放进 `drops`，调 `MergeUsing` 得到 `newDocNums`。

### 第十二步：失败与取消的清理路径

`planMergeAtSnapshot` 用 `defer` 保证无论成功失败都清掉 `ineligibleForRemoval` 保护：成功时删掉 `batch.filenames` 的保护，让旧段文件后续可被回收；失败时关掉 `batch.new` 并 `unmarkIneligibleForRemoval(batch.newFilename)`，避免半成品文件被当成受保护文件永久留下。`mergerLoop` 收到 `segment.ErrClosed` 会区分「用户取消」与「索引关闭」：前者关掉 `doneCh`、清 `ctrlMsg` 后继续循环，后者直接跳出。`ForceMerge` 用 `TotFileMergeForceOpsStarted/Completed` 两个计数判断是否已有强合在进行，避免并发触发两次全量合并。

### 第十三步：调参怎么落地

`parseMergePlannerOptions` 先把 `DefaultMergePlanOptions` 拷到局部变量，把持久化选项里的 `MaxSizeInMemoryMergePerWorker` 填进 `FloorSegmentFileSize`；若配置里有 `scorchMergePlanOptions`，就用 `MarshalJSON`/`UnmarshalJSON` 覆盖这份结构，最后调 `ValidateMergePlannerOptions` 挡住超限的 `MaxSegmentSize`。所以调参有两层入口：全局默认在 `mergeplan` 包里，单索引覆盖在 scorch 配置的 `scorchMergePlanOptions` 里。改完选项后，下一次 epoch 变化就会用新预算与新评分——已经产出的合并任务不会被撤回。

`<figure class="wiki-viz" data-viz="bleve-mergeplan-budget-curve" data-kind="curve-plot" data-title="合并阈值变化时段数与写放大曲线：阈值越严写放大越高"></figure>`

## 一次操作里数据怎么变

假设索引里有 12 个段，存活大小分别是（降序）900、800、700、600、500、400、300、200、100、50、20、10（单位任意），`MaxSegmentSize=2000`、`MaxSegmentsPerTier=10`、`TierGrowth=10`、`SegmentsPerMergeTask=10`、`FloorSegmentSize=100`。所有段都小于 `MaxSegmentSize/2=1000`，全部进入 `eligibles`，总量 4580，最小段 10 被抬到 100。

`CalcBudget(4580, 100, o)`：第一层 `tierSize=100`，`4580/100=45.8 >= 10`，预算加 10、总量减 `10*100=1000` 剩 3580，`tierSize` 变 1000；`3580/1000=3.58 < 10`，加 `ceil(3.58)=4` 后结束，预算 = 14。当前 12 段小于 14，**不触发合并**——即使有 12 个段，理想状态也允许 14 个，计划器认为无需动作。这解释了为什么「段数看着不少」却不合并：预算是按对数阶梯算出来的，不是拍脑袋的固定数。

把 `MaxSegmentsPerTier` 调成 3：第一层 `4580/100 >= 3`，预算加 3、总量剩 4280，`tierSize=1000`；`4280/1000 >= 3`，加 3、总量剩 1280，`tierSize=10000`；`1280/10000 < 3`，加 1，预算 = 7。现在 12 > 7，要合。枚举起点时，从 900 开始向后收集，直到累计接近 2000：900+800=1700，再加 700 会到 2400 超过上限，于是跳过 700，继续收 600? 1700+600=2300 也超，跳过；500? 2200 超；400? 2100 超；300? 2000 恰好等于上限，`>=` 条件成立，跳过；200? 1900 收下。这批是 900+800+200，体量不算均衡（`balance` 较大），分数偏高。另一个起点 700 能收 700+600+500+200=2000? 到 2000 会被 `>=` 挡掉，实际收 700+600+500=1800，再加 200 变 2000 被挡，收 100 得 1900……计划器会枚举全部起点，挑体量最均衡、删除回收最多的一批，而不是贪心地只取第一个。假设最终选中 700+600+500 这批，`removeSegments` 把它们移出候选，剩余 9 段、已产出 1 个任务，`9+1=10` 仍大于预算 7，于是进入下一轮，直到剩余候选加任务数不超过 7 才停。每轮淘汰一批，段数像锯齿一样逐级回落到预算线以下，这正是一次批量写入后索引段数的变化轨迹。

| 阶段 | eligibles | 预算 | 动作 |
|---|---|---|---|
| 初始 | 12 段 | 14（默认选项） | 无任务，直接返回 nil |
| 收紧每层上限 | 12 段 | 7 | 进入滚动挑批 |
| 第一轮 | 12→9 段 | 7，已有 1 任务 | 产出 MergeTask(3 段) |
| 第二轮 | 9→6? | 6? | 视剩余段数决定是否继续 |
| 收敛 | ≤7 | 7 | 循环结束，返回 MergePlan |

关键点是：**预算不是「目标段数」而是「允许的段数上界」**。计划器只把超出的部分合掉，合到不超预算就停。这让它天然具备自限性——不会因为一次计划就把整个索引重写一遍。

## 关键取舍

### 取舍一：纯函数计划器换可测试性，换掉对实时状态的感知

`plan` 看不到段文件是否正被别的 goroutine 写、也看不到当前根的 epoch。它只看传入的快照段列表。好处是计划完全可复现、可单测；代价是计划生成到执行之间有一段窗口，期间可能有新段引入。执行器用 `mergedSegHistory` 与 `introduceMerge` 里的删除位图对账来补这个窗口——这是把「计划时刻的状态差异」推给引入阶段处理，而不是让计划器持有锁。

### 取舍二：对数预算换稳定段数，换掉单段最优

阶梯式预算让段数随数据量对数增长，查询延迟因此可控；但它不追求「合并成一段」的极致查询性能。需要单段时用 `SingleSegmentMergePlanOptions` 或 `ForceMerge`——那是一套完全不同的极端参数，写放大极高，只适合离线整理。`DefaultMergePlanOptions` 面向在线写入，刻意保留多个段以避免持续重写大段。

### 取舍三：文件名大小与文件字节双口径，换正确性换复杂度

向量段让「存活大小」与「文件字节数」严重脱节，所以计划器用 `BudgetCurrency` 分出两套口径，并在向量段上做双重门槛。这增加了选项数量和一个运行时分支，但避免了把 3GiB 的向量文件合进超过 4GiB 的输出。若只用文档数或只用一种大小，迟早在向量索引上踩坑。

### 取舍四：注入式 CalcBudget / ScoreSegments 换扩展性，换结果不可预测

两个函数字段允许替换预算与评分算法，不必改 `plan` 主干；但注入的自定义函数若不满足「分数越低越好」「预算为正」等隐含约定，计划器不会校验。这是一个有意的信任边界：扩展点留给熟悉机制的人，默认路径则由经过验证的包级函数保证。

## 边界与常见误解

**误解一：以为计划器会执行合并。** 不会。`mergeplan.Plan` 只返回任务列表；真正写段、换根是 `mergerLoop` / `planMergeAtSnapshot` 做的。

**误解二：以为所有段都参与挑选。** 只有 `liveSize < MaxSegmentSize/2` 的段（向量段还要文件尺寸达标）才进 `eligibles`；太大段会被跳过，等它相对变小后才可能被合。

**误解三：以为 `plan` 会修改传入的段切片。** 不会。它先 `append([]Segment(nil), segmentsIn...)` 复制，排序与 `removeSegments` 都作用在副本上。

**误解四：以为预算等于目标段数。** 它是允许的上界。当前段数不超过预算时 `plan` 直接不产出任务——段数看着多但不合，往往就是这个原因。

**误解五：以为分数越高越优先。** 相反，`score` 越低越好；`betterThan` 用 `<` 比较。高删除比例会把分数压低。

**误解六：以为每次合并至少两个段。** 单段若 `LiveSize() < FullSize()`（有删除可回收）也会单独成任务，这是合法的回收型合并。

**误解七：以为 `ForceMerge` 只是把默认计划跑一遍。** 它默认换成 `SingleSegmentMergePlanOptions`，并用 started/completed 计数做并发互斥；这是另一条路径。

**误解八：以为 `MaxSegmentSize` 可以随便调大。** `ValidateMergePlannerOptions` 用 `MaxSegmentSizeLimit`（1<<31-1）挡住上限，因为 hit-1 优化的 uint31 编码限制。

**误解九：以为删除的文档会立刻从磁盘消失。** 合并只是把存活文档重写进新段，旧段文件何时删由 `ineligibleForRemoval` 与清理器决定；计划器看到的是删除比例，不执行物理回收。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/scorch/mergeplan/merge_plan.go` | `Plan` / `plan` | 纯函数计划器：过滤、算预算、滚动挑批 |
| `index/scorch/mergeplan/merge_plan.go` | `CalcBudget` | 按对数阶梯计算允许段数预算 |
| `index/scorch/mergeplan/merge_plan.go` | `ScoreSegments` | 平衡度 × 体积 × 删除回收的打分 |
| `index/scorch/mergeplan/merge_plan.go` | `rosterCandidate.betterThan` | 候选名单择优，含干净单段优先规则 |
| `index/scorch/mergeplan/merge_plan.go` | `DefaultMergePlanOptions` | 在线默认参数与单段极端参数 |
| `index/scorch/merge.go` | `planMergeAtSnapshot` | 接住计划、建 mergeBatch、调 MergeUsing |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`index/scorch/mergeplan/merge_plan.go` 与 `index/scorch/merge.go` 的全部符号出处。
- [Lucene TieredMergePolicy 视觉化说明](http://blog.mikemccandless.com/2011/02/visualizing-lucenes-segment-merges.html)：Bleve 分层挑选策略的灵感来源。
- [scorch_segment_api 的 MergeUsing 契约](https://github.com/blevesearch/scorch_segment_api)：段插件执行合并、返回新旧 DocId 映射的接口定义。

## 与主核 / AI 的关系

主核（`engine/db/`）的 LSM 风格压缩与这里的合并计划解决的是同一类问题：后台重写数据以换回查询效率，但两者对「何时合、合哪些」的策略不同。LSM 通常按层级与文件大小固定触发，Bleve 把预算与评分都做成可注入函数，允许按读写比例调参。这提醒我们：**合并策略不是实现细节，而是产品行为**——它直接决定写入放大、查询延迟与磁盘占用三者的平衡点。

对 agent 记忆系统有三条可迁移的经验。其一，**把决策与执行切开**：计划器做成纯函数，策略就能独立测试与替换，执行器专注状态变迁与失败清理。其二，**用预算而不是硬阈值**控制后台工作：预算随数据量对数增长，能让系统规模扩大时仍保持稳定的资源占用。其三，**显式编码取舍口径**：像 `BudgetCurrency` 那样把「按什么单位算」做成一等选项，比在公式里隐式假设更不容易在数据类型变化时出错——向量检索的引入正是这类变化的典型。
