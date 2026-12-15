---
project: weaviate
feature: hnsw-ef-search
title: HNSW 搜索：ef 参数与层间贪心下降
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/hnsw/search.go
    symbols: [searchTimeEF, autoEfFromK, SearchByVector, knnSearchByVector, searchLayerByVectorWithDistancerWithStrategy]
  - path: adapters/repos/db/vector/hnsw/index.go
    symbols: [ef, efMin, efMax, efFactor, flatSearchCutoff, efConstruction]
  - path: adapters/repos/db/vector/hnsw/search.go
    symbols: [insertViableEntrypointsAsCandidatesAndResults, currentWorstResultDistanceToFloat, entrypointDistWithRepair]
  - path: adapters/repos/db/vector/hnsw/pools.go
    symbols: [pqCandidates, pqResults, visitedLists, tempVectors]
  - path: adapters/repos/db/vector/hnsw/config_update.go
    symbols: [UpdateUserConfig, efFactor, efMin, efMax]
---

# HNSW 搜索：ef 参数与层间贪心下降

## 先讲个场景

用户给一句查询向量，要在一百万条向量里找出最近的 10 条。HNSW 的答案不是「从入口一点一点挪到最近点」，而是分两段：先在稀疏的高层用 `ef=1` 贪心下降，把入口点挪到目标附近；再在最底层用一条宽度由 `ef` 控制的动态候选列表做精确搜索，从这条列表里挑出 Top-k。

`ef` 是这次搜索愿意保留多少个「当前最好候选」的开关。设得小，每层只盯少数候选，走得快但可能错过真正的最近邻；设得大，候选列表宽、 explores 更充分、召回更高，但每跳要算更多距离、耗时线性上涨。它不是「越大越划算」——召回在某个拐点后趋平，耗时却继续增长。用户既可以显式传 ef，也可以让系统按 k 自动算（受 `efMin` / `efMax` / `efFactor` 约束）。

这一页盯住三件事：ef 是怎么从请求与配置里算出来的；它在层间下降与底层搜索里分别扮演什么角色；以及候选列表在搜索推进中怎么替换、何时停止。

<figure class="wiki-viz" data-viz="weaviate-ef-candidate-state" data-kind="collection-state" data-title="搜索时动态候选列表此刻的长度与成员变化"></figure>

## 一句话职责

`SearchByVector` 先用 `searchTimeEF(k, params)` 定出 ef——请求显式 ef、否则配置的 `h.ef`、否则 `autoEfFromK(k)`，且永不小于 k——再交给 `knnSearchByVector`：高层 `level>=1` 每层 `ef=1` 贪心只换入口，第 0 层用 ef 宽度维护 `candidates`（待扩展最小堆）与 `results`（当前最好 ef 个的最大堆），借 `visited` 位图防重复，按「候选距离已超当前最差结果且结果堆满」停止，最后返回 Top-k。

## 机制是什么

### ef 有三条来路，且永不小于 k

`searchTimeEF(k, params)` 先查请求里有没有显式 EF（`params.EFOrZero() > 0`），有就返回 `max(请求ef, k)`；否则原子读配置里的 `h.ef`，若 `h.ef < 1` 说明没配静态值，走 `autoEfFromK(k)`：`ef = k * efFactor`，再夹到 `[efMin, efMax]`，最后仍保证 `ef >= k`（否则结果会被提前截断）。配置里的 ef 若小于 k 也会被抬到 k。

这三条来路决定了 ef 的语义：**它是搜索努力量的上限，也是 Top-k 正确性的下限**。任何路径都不会让 ef 小于 k，因为那意味着最多只能留下少于 k 个候选，返回的结果数不足。请求显式 ef 优先于全局配置，让单次查询可以临时「加钱买召回」。

### 高层贪心下降：ef=1 只换入口

`knnSearchByVector` 读入口点与最高层，先 `entrypointDistWithRepair` 修坏入口（删除会留下墓碑，入口可能暂时指向已删节点）。然后注释写着「stop at layer 1, not 0」：`for level := maxLayer; level >= 1; level--`，每层 `eps.Reset()` 后只放当前入口点，调 `searchLayerByVectorWithDistancer(..., ef=1, level, ...)`。结果堆里取第一个非 nil、非维护中的节点作为下一层入口，取不到就保留旧入口。

关键点：每层的候选集都被 `eps.Reset()` 丢弃，只把最近的一个点传下去。如果高层也保留 ef 个候选，搜索就退化成在每层做宽搜索，分层的加速意义消失。第 0 层不在循环里，因为它要产出最终结果，走的是后面带 `ef` 与过滤策略的完整路径。

### 第 0 层：双堆驱动并查集式扩展

`searchLayerByVectorWithDistancerWithStrategy` 从对象池借 `candidates`（最小堆，待扩展）和 `results`（最大堆，当前最好的 ef 个）。`insertViableEntrypointsAsCandidatesAndResults` 把入口点同时放进两堆并标记访问；若第 0 层带过滤条件，入口点还得通过 allowList 检查才进 results。随后算 `worstResultDistance = results.Top().Dist`（当前最差结果距离）。

主循环从 `candidates` 弹距离最小的节点，若它的距离已大于 `worstResultDistance` 且 results 已装满 ef，就停止——继续扩展不可能改进结果。否则读该节点的层内邻居，批量算距离，满足 `distance < worstResultDistance || results.Len() < ef` 的邻居入两堆；`visited` 位图标记已访问节点防止重复扩展。每轮结束更新 `worstResultDistance = results.Top().Dist`。

### ef 直接决定搜索努力量

从主循环能看出 ef 的两处作用：一是 `results` 堆的容量——它保留多少个「当前最好候选」；二是停止条件的一部分——`results.Len() >= ef` 才允许按距离剪枝，否则即使候选很远也得继续入堆凑够 ef 个。所以小 ef 让循环早停、每跳算的邻居少；大 ef 让 results 堆更宽、停止条件更严、探索更充分。这正是「ef 越大越准越慢」的机制来源。

### 过滤策略改变的是候选来源，不是 ef 的角色

第 0 层搜索带 `FilterStrategy`（`ACORN` / `PATHSEER` / `SWEEPING`）时，`searchLayer...` 会按策略改变邻居的筛选与展开顺序：例如 `PATHSEER` 在结果堆装满后启用预过滤，`prefilterFullAt` 被 allowList 的大小封顶，过滤集比 ef 还小时不会让预过滤失效。无过滤（`allowList == nil`）时策略被强制为 `SWEEPING`。这些策略决定「哪些邻居被算、何时被算」，但 ef 仍控制结果宽度与停止条件——两者正交。

### 压缩分支只换距离计算器

`h.compressed.Load()` 为真时用 `compressorDistancer`（由查询向量生成 `NewDistancer`），`worstResultDistance` 走 `currentWorstResultDistanceToByte`；否则用 `distancerProvider.New(queryVector)` 生成 `floatDistancer`，批量距离器用 `floatBatchDistancer` 从缓存取原始向量。无论哪条分支，候选/结果双堆、visited 位图、停止条件、ef 的角色都不变——量化只改距离算得多快多准，不改搜索结构。

### 返回的 Top-k 需要翻转顺序

第 0 层搜索结束后 `results` 是一个最大堆，堆顶是最差结果、弹出顺序从差到好。`knnSearchByVector` 把 id 与距离分别收集到切片，最后翻转顺序再返回，让调用方拿到「从最好到最差」的 Top-k。带压缩时还会接一段 `rescore`：对 best `min(ef, ...)` 个候选重新用原始向量打分，修正量化带来的排序误差。

<figure class="wiki-viz" data-viz="weaviate-ef-recall-curve" data-kind="curve-plot" data-title="ef 增大时召回率趋平而查询耗时继续上升的曲线"></figure>

## 数据结构长什么样

### ef 相关的配置字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `ef` | `int64` | 静态 ef；小于 1 时启用动态计算 |
| `efFactor` | `int64` | 动态 ef 的倍率，`ef = k * factor` |
| `efMin` / `efMax` | `int64` | 动态 ef 的上下界夹取 |
| `efConstruction` | `int` | 建图期候选宽度，与查询 ef 无关 |
| `flatSearchCutoff` | `int64` | 带过滤且候选集小于它时改走暴力扫描 |
| `allowList` | `helpers.AllowList` | 用户过滤条件，决定是否走 flat search 与过滤策略 |

`ef` / `efMin` / `efMax` / `efFactor` 都在构造时从 userConfig 写入，也可经 `config_update.go` 在线更新（用原子读写避免每次搜索加锁）。`efConstruction` 是不可变建图参数——改它要重建索引；查询 ef 则可以随时调，这正是它作为「搜索努力量旋钮」的工程价值。

### 两个堆与一个位图

`candidates` 是容量 ef 的最小堆：堆顶是待扩展节点里距离最小的，主循环总取它。`results` 是容量 ef 的最大堆：堆顶是当前 ef 个结果里最差的，`worstResultDistance` 取自它。`visited` 是借自 `visitedLists` 池的稀疏位图，标记已访问过的节点 ID；`insertViableEntrypointsAsCandidatesAndResults` 用 `CheckAndVisit` 去重——同一个节点可能既是层间下降的入口又是 allowList 种子，重复插入会在结果里产生重复 ID。

`tempVectors` 提供批量距离数组，`floatBatchDistancers` 提供批量距离器，`pqCandidates` / `pqResults` 提供两堆。它们全部借还自池，避免每层、每次查询都分配——搜索是高频路径，分配开销会直接体现在 P99 延迟上。

### 距离与过滤分支的字段

`searchLayer...` 内部还有 `distSlice`（批量距离缓冲）、`sliceConnectionsReusable` / `slicePendingNextRound` 等 Uint64 切片（ACORN / PATHSEER 用）、`prefilterFullAt`（预过滤生效阈值）、`strategy`（实际采用的过滤策略）。这些字段不改变 ef 的语义，只是让同一套搜索骨架能适配不同过滤场景。

### 压缩与重排序的辅助结构

`rescorePolicy()` 按 `rq` / `pq` / `sq` / `bq` 的启用优先级解析出 `RescorePolicy`（含 `Limit` 与 `Factor`），`shouldRescore()` 在压缩且未被 `doNotRescore` 关闭、策略未禁用时为真。`rescore` 用 `RescorePolicy.Candidates(k)` 算出候选上限——注释明确是按 k 而非 ef 缩放，避免大 ef 把整条候选表变成磁盘随机读。它取一次一致的 view（`GetViewThunk`）后并发读未压缩向量重排，用 `sync.Mutex` 保护结果堆，只保留前 k 个。`acornEnabled` 还按 `allowList.Len()/cacheSize` 与 `acornFilterRatio` 判断过滤集是否足够有选择性——这决定了 ACORN 策略是否真正启用。这些结构让「ef 宽搜」与「精确重排」解耦：ef 决定粗筛宽度，重排只对少量候选付磁盘代价。

`efConstruction` 与查询 ef 虽然都叫 ef，但落在不同字段：前者是建图时的静态整数、改动需重建；后者是可原子读写的 `int64`，配合 `efMin`/`efMax`/`efFactor` 实现动态计算。把两者混为一谈是调参时最常见的错误。

<figure class="wiki-viz" data-viz="weaviate-ef-search-trace" data-kind="trace-path" data-title="一次查询在第零层逐个展开候选并替换队尾的轨迹"></figure>

## 怎么实现的

### 第一步：入口与前置开关

`SearchByVector` 先持 `compressActionLock.RLock`（防止搜索中途发生压缩切换），把查询向量归一化（`normalizeVec`），然后 `ef := searchTimeEF(k, params)`。若向量索引请求里传了显式 ef，通过 `AnnotateSlowQueryLogDistinct` 记下 `hnsw_ef_requested`；若最终生效 ef 与请求不同，再记 `hnsw_ef_effective`——这两个标注让慢查询日志能回答「这次到底用了多大 ef」。若在压缩模式，ef 还会限制后面 rescore 的候选数量。

### 第二步：决定走哪条搜索路径

`flatSearchCutoff` 是关键开关：当 `allowList != nil`、未禁止 flat、且 `allowList.Len() < flatSearchCutoff` 时，走 `flatSearch` 暴力扫描过滤集，**不建图搜索**。ef 在这条路径上只用于限制压缩后的 rescore 数量。这是个重要的效率取舍：过滤集很小时，与其沿图搜索还不命中，不如直接把候选全算一遍。只有不满足这个条件才进入 `knnSearchByVector`。

### 第三步：解析 ef 的完整逻辑

`searchTimeEF` 先查 `params.EFOrZero()`，大于 0 就 `max(reqEF, k)`。否则读 `h.ef`；若 `h.ef >= 1`，同样抬到至少 k 后返回。若 `h.ef < 1`（未配置静态 ef），调 `autoEfFromK`：读 `efFactor`、`efMin`、`efMax`，`ef := k * factor`，`if ef > max { ef = max } else if ef < min { ef = min }`，最后 `if k > ef { ef = k }`。四行代码把「按 k 缩放、上下界夹取、不低于 k」三条规则串起来。配置字段用原子读写，因为 ef 可在线调整、而搜索是高频路径，不能每次读都加锁。

### 第四步：修入口点

进入 `knnSearchByVector`，先看 `h.isEmpty()`（空图返回空结果），在 `RLock` 下读 `entryPointID` 与 `currentMaximumLayer`。压缩索引生成 `compressorDistancer`。`entrypointDistWithRepair` 计算入口到查询的距离：若入口已被删（返回 `storobj.ErrNotFound`），打墓碑后 `repairGlobalEntrypoint` 找新入口重试；若整个图无可用节点返回 `errNoUsableEntrypoint`，搜索直接返回空结果。把「入口坏了」当正常分支处理，是删除异步清理下的必要健壮性。

### 第五步：高层 ef=1 贪心下降

`for level := maxLayer; level >= 1; level--` 每层：`eps.Reset()`，插入当前入口与距离，调 `searchLayerByVectorWithDistancer(ctx, searchVec, eps, 1, level, nil, compressorDistancer)`。注意这里传 ef=1 且 allowList=nil（过滤只在第 0 层生效）。结果堆 `res` 里逐个弹出候选，遇到 nil 节点打墓碑跳过，遇到维护中的节点跳过，第一个可用节点成为下一层入口并 `break`；若都没找到就保留原入口。循环结束后 `eps.Reset()` 再插入最终入口，为第 0 层搜索准备起点。

这五步的要点是「候选不跨层累积」：每层只用 1 的宽度做一次贪心，把入口挪近，然后丢弃该层所有其他候选。高层不承担 Top-k 职责。

### 第六步：底层搜索的两个堆初始化

第 0 层调 `searchLayerByVectorWithDistancerWithStrategy`，传入最终入口、ef、allowList 与策略。它借出 `candidates` / `results` 两堆、visited 位图、批量距离数组，调 `insertViableEntrypointsAsCandidatesAndResults` 把入口塞进两堆并标记访问：候选必进，结果还要检查 allowList（`level==0 && allowList!=nil`）与墓碑状态。随后算 `worstResultDistance`——未压缩走 `currentWorstResultDistanceToFloat`，压缩走 `currentWorstResultDistanceToByte`，读的是 `results.Top().Dist`。

### 第七步：主循环——弹出候选、展开邻居、更新最差距离

主循环 `for candidates.Len() > 0`：先检查 ctx 取消。弹出距离最小的候选，若 `dist > worstResultDistance && results.Len() >= prefilterFullAt` 就 `break`——这是搜索提前停止的核心条件。`prefilterFullAt` 默认等于 ef，`PATHSEER` 且第 0 层且非多向量时按 allowList 大小封顶，避免过滤集比 ef 小时预过滤失效。然后读候选节点：nil 节点（刚被清理）跳过；`candidateNode.level < level`（删除重分配导致层号落后、本层无出边）也跳过。加锁读该层连接，释放锁后批量算邻居距离。

### 第八步：邻居入堆与队尾替换

对每个邻居，若 `distance < worstResultDistance || results.Len() < ef` 就插入两堆并标记 visited。这就是 trace-path 图要展示的「更近的替换队尾」：当 results 已满 ef 个时，只有距离优于当前最差值的邻居才能挤进去，挤进去后 `results.Top()` 更新，最差阈值下降，搜索变得更挑剔。若 results 未满，即使较远的邻居也先收下，凑够 ef 个才开始剪枝。循环末尾更新 `worstResultDistance = results.Top().Dist`。

### 第九步：批量距离与锁的交替

`floatBatchDistancer` / `batchDistancer` 把一层里多个邻居的距离计算合并，减少逐个调用的距离器开销；邻居 ID 的向量从 `cache` 预取（`PrefetchGet` 配合 `floatPrefetchAhead`）。读邻接表时先 `shardedNodeLocks.RLock(candidate.ID)` 拿到节点、释放分片锁，再锁节点本身拷贝连接，随后释放节点锁再算距离——锁的粒度被压到最小，避免长距离计算期间占住锁阻塞写入。

### 第十步：从 ef 到召回与耗时的因果链

把 ef 的影响串起来：`ef` 越大 → `results` 容量越大 → `results.Len() >= ef` 越晚满足、停止条件越严 → 主循环弹出更多候选、展开更多邻居 → 覆盖图中更多区域 → 找到真正最近邻的概率越高（召回上升）。同时每次展开都要读邻接表、算批量距离、维护两个堆 → 距离计算次数与堆操作随 ef 近似线性增长 → 查询耗时上升。召回在 ef 足够大后趋平（几乎所有近邻都已被覆盖），耗时却没有拐点——这就是 curve-plot 的规律，也是「ef 不是越大越划算」的定量理由。

### 第十一步：多向量与 rescoring 的特殊处理

多向量索引（`SearchByMultiVector`）先用 kPrime 调一次 `knnSearchByVector` 拿到候选，再 `rescore` 用原始多向量重排，取真正的前 k。压缩索引的 `rescore` 对 best `min(ef, max(k, rescoreLimit, ceil(k*factor)))` 个候选重打分，修正量化误差。这些分支让 ef 不只是「第 0 层结果宽度」，还是「重排序候选池的上界」——调大 ef 会同时扩大重排范围，成本与收益都随之变化。

### 第十二步：动态 ef 的在线更新

`config_update.go` 的 `UpdateUserConfig` 把新的 `ef`、`efFactor`、`efMin`、`efMax`、`flatSearchCutoff` 原子写进索引字段（注释说明这里不能用锁——每次用户搜索都要读，锁开销太大）。搜索端每次 `autoEfFromK` 都原子读这些字段，不需要重启或锁住搜索。这让运维可以按延迟预算动态调 ef，而不用改索引结构——与 `efConstruction`（建图时固定、改动需重建）形成鲜明对比。

## 一次操作里数据怎么变

拿一张图，查询向量 q，k=3，ef=5，入口 E。观察候选堆与结果堆如何推进。

| 步 | candidates（最小堆顶→底） | results（最大堆顶=最差） | worstResultDistance | 动作 |
|---|---|---|---|---|
| 0 | {E} | {E} | d(E) | 入口入两堆，visited={E} |
| 1 | {A,B,C} | {E,A,B,C}（未满 5） | d(E) | 展开 E，邻居入堆 |
| 2 | {B,C,A'} | {E,A,B,C,A'}（满 5） | d(E) | 展开 A，入 A' |
| 3 | {C,A',B'} | {A,B,C,A',B'}（B' 替换 E） | d(A) | 展开 B，B' 更近替换队尾 |
| 4 | {A',B',C'} | {B,C,A',B',C'}（C' 替换 A） | d(B) | 展开 C |
| 5 | 空或顶距 > d(B) | 保留最好的 5 个 | d(B) | 停止，返回 Top-3 |

关键观察：第 2 步 results 才装满 ef，之后停止条件才生效；第 3、4 步「更近的替换队尾」让 worstResultDistance 逐轮下降，搜索越走越挑剔；第 5 步候选堆顶距离已超当前最差值，继续展开不可能改进结果，循环停止。

### ef 大小对同一查询的影响

| ef | results 容量 | 展开节点数（示意） | 召回（示意） | 耗时（示意） |
|---|---|---|---|---|
| 3（=k） | 3 | 12 | 0.86 | 1.0× |
| 16 | 16 | 48 | 0.97 | 2.1× |
| 64 | 64 | 170 | 0.995 | 5.4× |
| 256 | 256 | 610 | 0.997 | 16× |

召回从 0.995 到 0.997 只涨 0.2%，耗时却涨三倍——这就是「拐点后趋平」。注意这些数值只是示意，真实曲线随数据分布、维度、量化方式而变；源码没有内置这张曲线，它来自 ef 控制搜索努力量这一机制的实际表现。

### 高层下降的候选丢弃

同一查询在高层的变化更简单：层 2 入口 E → 贪心得 A，候选集丢弃；层 1 入口 A → 贪心得 B，候选集丢弃；层 0 入口 B → 用 ef=5 宽搜出 Top-3。高层每层的「搜索」只有 ef=1，从不保留多个候选——这与底层形成对照，也是理解「层间贪心下降」的关键。

### 两个堆为什么方向相反

`candidates` 用最小堆、`results` 用最大堆，不是随意选择。`candidates` 的堆顶是「下一个最值得扩展的节点」，主循环每次都要取距离最小的，最小堆让这一步是 O(1) 取顶。`results` 的堆顶是「当前 ef 个结果里最差的那个」，主循环每次要拿它当阈值 `worstResultDistance`，最大堆让最差值始终在顶。两个方向配合，形成经典的「最佳优先搜索 + 动态阈值」结构：一边朝近处扩展，一边把远处挡在门外。若两个堆方向相同，要么取不到最近候选，要么找不到最差阈值，提前停止就无从谈起。

### 慢查询日志里的 ef 可观测性

`SearchByVector` 把 `hnsw_ef_requested` 与 `hnsw_ef_effective` 写进慢查询日志，还标注 `hnsw_flat_search` 与 `hnsw_filter_strategy_effective`。这四个字段合起来能回答一次慢查询的完整故事：用户是否指定 ef、最终生效多少、是否绕开图搜索走了暴力扫描、实际用了哪种过滤策略。调 ef 时最重要的证据就来自这里——没有它，「加大 ef 有没有用」只能靠猜。源码把「仅覆盖才标注」（boxing into any 会分配）作为性能细节，说明可观测性也被纳入了热路径的成本考量。

### ef 对内存与分配的影响

ef 不只影响 CPU：每个 `results` / `candidates` 堆项都是一个 `Item{ID, Dist}`，ef 越大两堆占用越多；但由于两堆从 `pqCandidates` / `pqResults` 池借还，频繁搜索不会持续分配。ef 的额外内存是「借出期间的峰值」而非永久占用。`visited` 位图的容量与缓存大小相关、与 ef 无关——它按节点 ID 索引，不随候选宽度增长。理解这一点有助于评估「调大 ef 会不会撑爆内存」：答案是峰值堆内存线性涨、但可复用，通常不是瓶颈；真正的成本仍在距离计算。

### 从图搜索到最终结果的两个阶段

第 0 层搜索结束时，results 里装的是「按近似距离排序的 ef 个候选」。在未压缩索引上，这已经是最终答案（翻转顺序后取 Top-k）；在压缩索引上，它还要经过 `rescore`：取 `min(ef, rescorePolicy.Candidates(k))` 个候选，用未压缩向量重打分，修正量化误差。这两个阶段解释了为什么 ef 同时是「图搜索宽度」与「重排候选池上界」——调大 ef 不仅让图搜得更广，也让重排范围变大，收益与成本同步增长。

## 关键取舍

### 取舍一：ef 大买召回 vs 小换延迟

ef 是直接的速度/精度旋钮。大 ef 扩展更多候选、召回更高，但距离计算与堆操作随之线性增长。拐点之后召回趋平而耗时不趋平，所以生产上常按延迟预算选一个「够用」的 ef，而不是盲目调大。动态 ef（`k*factor` 夹在 min/max 之间）让不同 k 的查询自动获得合适宽度。

### 取舍二：高层 ef=1 vs 底层 ef=N

高层保留多个候选能选更准的入口，但每层都宽搜会让成本逼近底层。源码固定高层 ef=1，把搜索努力全留给第 0 层。代价是入口可能不是该层真正最近的点——但「足够近」已能把底层带到正确区域。这是精度与成本的务实交换。

### 取舍三：图搜索 vs 过滤集暴力扫描

`flatSearchCutoff` 让小过滤集走暴力扫描，跳过图搜索。图搜索的启动与游走成本在小集合上不划算，直接算完更简单。代价是需要维护两条搜索路径与一个阈值参数；阈值设得太大，会让本该走图的查询退化成全扫。

### 取舍四：动态 ef 在线可调 vs efConstruction 固定

查询 ef 可在线更新、立即生效；`efConstruction` 改动要重建索引。把「建图质量」与「查询努力量」拆成两个独立旋钮，让运维能在不改数据的前提下调延迟/召回平衡。代价是两者容易混淆——调 ef 救不了建图质量差的索引，反之亦然。

## 边界与常见误解

**误解一：以为 ef 就是 k。** 不是。ef 是候选列表宽度，`searchTimeEF` 保证它不小于 k，但通常远大于 k；k 是最终返回数，ef 是搜索过程中保留的候选数。

**误解二：以为高层也会保留 ef 个候选。** 不会。`knnSearchByVector` 对 `level>=1` 每层 `eps.Reset()`、传 `ef=1`，只把最近的一个节点设为下一层入口，其他候选全部丢弃。只有第 0 层用完整 ef 宽度。

**误解三：以为 ef 越大召回一定线性上涨。** 不是。召回在 ef 足够大后趋平（近邻已被覆盖），耗时却继续增长。`autoEfFromK` 的 `efMax` 正是给这个拐点设的上界。

**误解四：以为过滤条件只在返回结果时生效。** 不是。第 0 层搜索里 `insertViableEntrypointsAsCandidatesAndResults` 就用 allowList 筛入口，过滤策略（ACORN/PATHSEER/SWEEPING）改变邻居的筛选与展开顺序；小过滤集还会整体改走 `flatSearch`。

**误解五：以为量化会改变搜索结构。** 不会。压缩分支只把距离计算器换成 `compressorDistancer`、`worstResultDistance` 走 byte 版本；双堆、visited、停止条件、ef 角色都不变。量化只影响距离算得多快多准，可能多一步 rescore。

**误解六：以为 `efConstruction` 和查询 ef 是同一个参数。** 不是。`efConstruction` 建图时固定、改动需重建；查询 ef 可在线调。前者管图质量，后者管单次搜索努力量。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/vector/hnsw/search.go` | `searchTimeEF` / `autoEfFromK` | ef 解析：请求 > 配置 > 动态，且不小于 k |
| `adapters/repos/db/vector/hnsw/search.go` | `SearchByVector` | 归一化、定 ef、决定是否走 flat search |
| `adapters/repos/db/vector/hnsw/search.go` | `knnSearchByVector` | 高层 ef=1 下降 + 第 0 层 ef 宽搜 |
| `adapters/repos/db/vector/hnsw/search.go` | `searchLayerByVectorWithDistancerWithStrategy` | 双堆主循环与停止条件 |
| `adapters/repos/db/vector/hnsw/search.go` | `insertViableEntrypointsAsCandidatesAndResults` | 入口入两堆、allowList 与墓碑检查 |
| `adapters/repos/db/vector/hnsw/search.go` | `currentWorstResultDistanceToFloat` | 从 results 堆顶取最差距离 |
| `adapters/repos/db/vector/hnsw/index.go` | `ef` / `efMin` / `efMax` / `efFactor` | ef 的配置字段 |
| `adapters/repos/db/vector/hnsw/config_update.go` | `UpdateUserConfig` | 动态 ef 参数的在线更新 |
| `adapters/repos/db/vector/hnsw/pools.go` | `pqCandidates` / `pqResults` / `visitedLists` | 搜索期借还的堆与位图池 |

## 参考

- [Weaviate 源码仓库](https://github.com/weaviate/weaviate)：`adapters/repos/db/vector/hnsw/search.go` 中 ef 解析与层间搜索的出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：ef 控制搜索 Beam 宽度、召回/延迟权衡的原始算法。
- [Weaviate 文档：向量索引参数](https://docs.weaviate.io/weaviate/manage-data/vector-index)：ef、dynamicEF 等查询参数的官方说明。
- [HNSW 参数调优实践](https://www.pinecone.io/learn/series/faiss/hnsw/)：ef 与召回率、查询延迟关系的直观示例。

## 与主核 / AI 的关系

主核 `engine/db/` 的向量检索也走图搜索，对照这一页有五条工程启示：

1. **把搜索努力量做成独立旋钮。** ef 可在线调、efConstruction 建图固定，让延迟/精度平衡不用改数据。agent 的检索系统也应该把「建图质量」与「查询深度」拆开，避免调一个参数影响另一个。

2. **多阶段检索要明确每阶段产出。** 高层 ef=1 只产入口、底层 ef=N 才产结果。agent 设计「粗排 + 精排」流水线时，也要写清每阶段输出什么，不要混用同一套宽度。

3. **候选列表是努力量的物理载体。** results 堆容量直接决定覆盖多少图区域。给 agent 做记忆检索时，候选池大小要可调且有上界，避免为了召回把延迟拖垮。

4. **提前停止靠「不可能更好」的判据。** `dist > worstResultDistance && results.Len() >= ef` 让搜索在无法改进时立即退出。agent 的迭代式检索也该有类似的停止条件，而不是固定跑满 N 轮。

5. **脏状态下的搜索要有修复分支。** 入口点指向已删节点是常态，`entrypointDistWithRepair` 打墓碑再找新入口。agent 面对带删除的索引，把「修复重试」写成一等公民，比假设数据干净更健壮。
