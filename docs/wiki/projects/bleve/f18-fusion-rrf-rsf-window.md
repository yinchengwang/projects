---
project: bleve
feature: fusion-rrf-rsf-window
title: "分数融合的两种算法：RRF 按名次取倒数、RSF 按窗口内最小最大值归一，共用一套稳定排序"
page_type: feature
schema_version: 2
refs:
  - path: fusion/fusion.go
    symbols: [FusionResult]
  - path: fusion/rrf.go
    symbols: [formatRRFMessage, ReciprocalRankFusion]
  - path: fusion/rsf.go
    symbols: [formatRSFMessage, RelativeScoreFusion]
  - path: fusion/util.go
    symbols: [sortDocMatchesByScore, scoreBreakdownForQuery, sortDocMatchesByBreakdown, getFusionExplAt, finalizeFusionExpl]
---

# 分数融合的两种算法：RRF 按名次取倒数、RSF 按窗口内最小最大值归一，共用一套稳定排序

## 先讲个场景

一次查询同时跑全文检索与若干个 KNN 子查询，每条命中有三种分数：FTS 的主分数，以及每个 KNN 子查询各一份、存在 `ScoreBreakdown` 里的分项分。这些分数彼此不可比——BM25 的绝对值与余弦相似度不在同一个尺度上。

融合要解决的就是「怎么把不同尺度的分合成一个」，Bleve 提供两种：**RRF（倒数名次融合）** 只看名次不看分数，**RSF（相对分数融合）** 把窗口内的分数按最小最大值归一。两者共用同一套排序工具与解释树拼装。

选择哪一种不是精度问题，而是「你相信什么」：相信名次稳定就用 RRF，相信分数间距有信息就用 RSF。两条路径的输入形状相同——一份命中集合、一张权重表、一个窗口大小、一个子查询数——因此调用方可以在同一套请求上切换算法，而不必改数据结构。

两者的输出形状也相同：`FusionResult{Hits, Total, MaxScore}`。差别藏在返回项内部——`Hits` 里的分数已经被改写为融合分，而在融合过程中每个命中的 `ScoreBreakdown` 会被清空。也就是说调完这两个函数之后，原始的 FTS 分与各子查询分都不再可读。

## 一句话职责

`ReciprocalRankFusion(hits, weights, rankConstant, windowSize, numKNNQueries, explain)` 先把 FTS 命中按分数降序排，用 `1/(rankConstant+i+1)` 作为名次倒数乘以权重，再对每个 KNN 子查询按 `ScoreBreakdown[queryIdx]` 重排并累加同类贡献，最后清除分项分并统计最高分。`RelativeScoreFusion(hits, weights, windowSize, numKNNQueries, explain)` 结构相同，但贡献改成「(分数 − 窗口最小值) / (最大值 − 最小值)」再乘权重。两者都返回 `FusionResult{Hits, Total, MaxScore}`。

## 机制是什么

### 两边都把「窗口」当成唯一的取用范围

两个函数的第一段都是同一个早退：`nHits == 0 || windowSize == 0` 就返回空结果、`Total = 0`、`MaxScore = 0.0`。这条把「窗口为零」当成「不产生任何结果」，而不是「全部取用」。

RRF 里还有一句预计算：`rankReciprocals[i] = 1.0 / float64(rankConstant+i+1)`，注释说明是「预先算好名次倒数，避免后面反复做除法」。长度是 `limit = min(nHits, windowSize)`。

注意名次从 1 起算（`rankConstant + i + 1`，其中 `i` 从 0 开始），于是第一个命中的倒数总是 `1/(rankConstant+1)`。`rankConstant` 是那个经典的平滑常数，源码没有给默认值——它由调用方传入。

### RRF 的跨源累加有两条不同的终止条件

FTS 段：循环 `i < nHits`，但只在 `i < windowSize` 时取用；并且**遇到 `hit.Score == 0.0` 就 `break`**。注释写的是「从这里开始没有 FTS 分数了」。窗口之外的命中不参与，但它们的分数被显式置 0（`hits[i].Score = 0.0`）。

KNN 段：对每个 `queryIdx`，先 `sortDocMatchesByBreakdown(hits, queryIdx)` 把该子查询的分排到前面、缺席的排到后面，然后循环里检查 `scoreBreakdownForQuery(hits[i], queryIdx)` 是否存在——`i >= windowSize` **或**该分项缺席就 `break`。

两条终止条件的差别在于「缺席」的表示方式：FTS 用「分数为 0」当哨兵，KNN 用「键不存在」当哨兵。前者是数值约定，后者是 map 语义。

<figure class="wiki-viz" data-viz="bleve-f18-fusion-two-algorithms" data-kind="flow-chart" data-title="两种融合的四段结构：早退、排序、逐源累加、收尾"></figure>

### RSF 把归一化的基准定在窗口内部

RSF 的 FTS 段先数出 `ftsLimit`：从头扫，遇到 `Score == 0.0` 就停，再 `min(ftsLimit, windowSize)`。然后取 `max = hits[0].Score`、`min = hits[ftsLimit-1].Score`、`denom = max - min`。

归一化是 `norm = (hit.Score - min) / denom`，但 `denom > 0` 不成立时直接取 `norm = 1.0`。这条兜底的含义是「窗口内所有分数相同」——此时所有命中都被视作同样好，而不是都归零。

KNN 段的基准各自独立：每个子查询自己数 `knnLimit`、自己取该子查询的第 0 名与第 `knnLimit-1` 名作为 max/min、自己算 `denom`。`knnLimit == 0` 时 `continue`，跳过这个子查询。

<figure class="wiki-viz" data-viz="bleve-f18-fusion-rsf-normalize" data-kind="state-diff" data-title="归一化的三种情形：正常区间、单一取值（denom 为零）与缺席"></figure>

## 数据结构长什么样

### 结果只有三个字段

| 字段 | 类型 | 含义 |
|---|---|---|
| `Hits` | `search.DocumentMatchCollection` | 融合后按新分数排序的前 `windowSize` 条 |
| `Total` | `uint64` | 即 `len(hits)`，**不是**原始命中总数 |
| `MaxScore` | `float64` | 遍历时记录的融合后最高分 |

`Total` 的赋值是 `uint64(len(hits))`（RSF）或同形（RRF 收尾处），因此它反映的是「返回了多少条」，而不是「一共命中了多少条」。把 `Total` 当作命中总数会低估。

`MaxScore` 在收尾的同一个循环里顺带算：`if hit.Score > maxScore { maxScore = hit.Score }`。这条在 `explain` 分支之后、`hit.ScoreBreakdown = nil` 之前，因此它看到的是已经完全累加过的分数。

### 分项分用 map 而不是切片

`ScoreBreakdown` 的类型是按键索引的映射（`scoreBreakdownForQuery` 里写的是 `hit.ScoreBreakdown[idx]` 并取第二个返回值为「是否存在」）。用 map 而不是定长切片，带来的第一个后果是**缺席可以表示**：某个命中可能只被部分子查询检索到，此时该子查询的键根本不存在。

第二个后果是排序必须显式处理缺席。`sortDocMatchesByBreakdown` 的三层比较里，「只有一个有分」那一支把有分的放在前面；这正是为了让 RRF/RSF 的 KNN 段能在「遇到缺席就 break」的前提下正确工作——缺席者必须先被排到窗口之外。

若把 `ScoreBreakdown` 换成定长切片并用 0 表示缺席，那么「分恰好为 0 的真命中」与「该子查询没检索到这条」就无法区分，`break` 会提前终止，导致后半段本应计入的命中被跳过。

### 分项分与解释树是两套独立的附加物

每个 `DocumentMatch` 上挂了两个与融合相关的字段：`ScoreBreakdown`（按子查询下标的分数 map）与 `Expl`（解释树）。融合过程把它们当作**输入与旁路**：`ScoreBreakdown` 是读输入，融合结束后被置 `nil`；`Expl` 只在 `explain` 为真时被改写。

`getFusionExplAt(hit, i, value, message)` 的写法值得单独看：它返回一个新节点，`Children` 只有一项 `hit.Expl.Children[i]`——也就是「取原始解释树里第 i 个子节点，包进一个带融合分数与文案的新节点」。下标 `i` 在 FTS 段传 0，在 KNN 段传 `queryIdx+1`；这与 `weights` 的下标约定一致（第 0 项给 FTS）。

`finalizeFusionExpl(hit, children)` 把整份新子节点列表装回 `hit.Expl.Children`，同时把根节点的 `Value` 改为融合后的分数、`Message` 改为 `"sum of"`。于是对外展示的解释树是「融合分是这些分量之和」的形状。

### 权重表的下标约定贯穿两个算法

`weights` 的长度是 `numKNNQueries + 1`：第 0 项给 FTS，第 `queryIdx + 1` 项给第 `queryIdx` 个 KNN 子查询。这条约定在三处重复出现——取权重、拼解释消息、以及 `getFusionExplAt` 的 `i` 参数。源码没有集中定义一个映射函数，因此三处必须同时改才不会错位。

`ScoreBreakdown` 的下标则是从 0 开始的子查询序号，与 `weights` 差一格。这个「差一格」是理解整段代码最容易出错的地方：读 `weights[queryIdx+1]` 与读 `ScoreBreakdown[queryIdx]` 时，同一个 `queryIdx` 在两处的含义不同。

## 怎么实现的

### 两个排序函数，一个稳定一个不保证

`sortDocMatchesByScore` 用 `sort.Slice`（**不稳定**），比较规则是「分数相同则比 `HitNumber` 升序，否则比分数降序」。注释说明加 `HitNumber` 是为了「保证输出确定」。

`sortDocMatchesByBreakdown(hits, queryIdx)` 用 `sort.SliceStable`（**稳定**），比较规则三层：两边都有该子查询分则先比分数降序、同分再比 `HitNumber`；只有一个有分时「有的在前」；都没有时比 `HitNumber`。

两个函数对 `nil` 的处理也不一样：前者直接取 `i.Score`/`j.Score`（默认调用方不会传 nil 元素），后者在取分前先 `left != nil && left.ScoreBreakdown != nil`。这条差异不是疏忽——`sortDocMatchesByBreakdown` 的注释明确写了「把没有分的命中放到末尾」，因此必须容忍 nil 与空 map。

<figure class="wiki-viz" data-viz="bleve-f18-fusion-sort-tiebreak" data-kind="matrix-grid" data-title="两个比较器的判定层次：都有分、只有一个有分、都没有"></figure>

### 收尾有四步，顺序固定

两个函数结尾的动作序列一致：先遍历所有命中——按需 `finalizeFusionExpl`、清除 `ScoreBreakdown`、记录 `MaxScore`；再 `sortDocMatchesByScore(hits)` 按融合分重排；然后若 `nHits > windowSize` 就截断到 `windowSize`；最后构造 `FusionResult`。

顺序不能换：若先截断再算 `MaxScore`，最高分可能落在被截掉的尾部；若先清 `ScoreBreakdown` 再排，KNN 段的排序依据已经消失。

## 一次操作里数据怎么变

设窗口 3、`rankConstant = 60`、权重 `[0.5, 0.5]`，一个 KNN 子查询，共 3 条命中 A/B/C。

**RRF**：`rankReciprocals` 为 `[1/61, 1/62, 1/63]`。FTS 段先按分数降序排出名次，假设是 A、B、C，则 A 得 `0.5 × 1/61 ≈ 0.00820`、B 得 `0.5 × 1/62 ≈ 0.00806`、C 得 `0.5 × 1/63 ≈ 0.00794`。接着 `sortDocMatchesByBreakdown(hits, 0)` 按 A/B/C 的 KNN 分重排，假设变成 C、A、B，则 C 追加 `0.5 × 1/61`、A 追加 `0.5 × 1/62`、B 追加 `0.5 × 1/63`。最终 A 约 0.01626、B 约 0.01600、C 约 0.01614——**名次在两边都靠前的 A 胜出**，这正是 RRF 的设计意图：它只看名次，不关心分数绝对值。

**RSF**：设 FTS 分为 A=10、B=6、C=2，窗口 3 全取，`max = 10`、`min = 2`、`denom = 8`。归一化后 A=1.0、B=0.5、C=0.0，加权后得 A=0.5、B=0.25、C=0.0。KNN 段按该子查询的分重排，设其分为 A=0.9、C=0.7、B=0.1，则 `max=0.9`、`min=0.1`、`denom=0.8`，归一化 A=1.0、C=0.75、B=0.0，追加得 A=1.0、B=0.25、C=0.75。最终排序 A、C、B，最高分 1.0。

若 FTS 三条分数全相同（比如都为 5），`denom = 0`，走兜底：三条的 `norm` 都是 1.0，于是 FTS 段贡献都是 0.5——与 RRF 在同分时仍按 `HitNumber` 分出 1/2/3 名次的做法形成对照。这是两种算法在最常见退化输入上的实质差别。

再看窗口小于命中数的情况：设命中 10 条、`windowSize = 3`。RRF 的 FTS 段只给前三名算倒数，第四名起 `hit.Score = 0.0`；KNN 段同样只看前三名。于是**第十名与第四名在融合后的待遇完全相同（都是 0）**。RSF 更极端：`ftsLimit` 只到 3，`min` 取第 3 名的分数，第四名起被显式置 0 并排除在归一化基准之外——若第 5 名恰好是分数第二高的，它对 `max` 没有任何影响。

第三个对照是 KNN 段缺席：设某条命中只在 FTS 里有分、两个子查询都没检索到它。RRF 里它在两次 KNN 遍历中都不会被计入贡献（`scoreBreakdownForQuery` 返回不存在即 `break`），而它在排序后的位置取决于 `sortDocMatchesByBreakdown` 把它排到多后；若它被排到窗口以内，`break` 会提前发生，后面的命中也被一起跳过。这条路径的后果是「一条缺席的命中可能吃掉整个子查询的贡献」——它之所以不常发生，是因为缺席者总被排到末尾。

RSF 里同一情形走的是 `knnLimit` 统计：从头数到第一个缺席就停，于是 `knnLimit` 恰好等于「有该子查询分的命中数」。缺席者根本进不了 `[0, knnLimit)` 区间，也就不会触发提前终止。两种算法对同一份数据的稳健性差别就来自这里。

## 关键取舍

- **RRF 只看名次，RSF 看分数。** RRF 对分数尺度不敏感、对同分不敏感（仍按名次给不同倒数）；RSF 保留分数间距，但对窗口外与同分敏感。
- **窗口是硬边界。** 两个算法都只取前 `windowSize` 条，窗口外的命中分数被置 0 而不参与；代价是「第 4 名与第 400 名无差别」。
- **归一化基准取自窗口内部。** RSF 的 min/max 只用排名靠前的那几条算；代价是一旦有新的更高分进入窗口，所有旧归一值都会变。
- **解释树是可选旁路。** `explain` 为真时才建 `fusionExpl` map 并改写 `Expl`；代价是两条路径的行为不同，且解释树改写在分数完全算完之后。
- **两个排序器稳定性不同。** 按分数排用 `sort.Slice`、按分项排用 `sort.SliceStable`；代价是「同分时的次序」在两类排序下由不同规则决定。

## 边界与常见误解

- **`Total` 不是命中总数。** 它是返回条数 `len(hits)`；想拿总数要另取原请求的结果。
- **`windowSize == 0` 直接返回空结果。** 它不是「不限制窗口」，而是「一条都不取」。
- **RSF 的 `denom == 0` 时归一值取 1.0。** 全同分被当作全优，而不是全零或全 1/0 之间的某个值。
- **FTS 的「缺席」是分数为 0，KNN 的「缺席」是键不存在。** 两种哨兵不能互换：一个 FTS 分恰好为 0 的真命中会被当成「后面没有命中」而提前终止。
- **融合后 `ScoreBreakdown` 被清空。** 若调用方还想读各子查询的原始分，必须在融合前取走。
- **`sort.Slice` 与 `sort.SliceStable` 在同一函数里并存。** 按分数排用前者（不稳定），按分项排用后者（稳定）；对同分同 `HitNumber` 的元素，两种排序给出的次序可能不同。
- **解释消息里的数值只在 `explain` 为真时才产生。** `formatRRFMessage` 与 `formatRSFMessage` 拼的是文案，若不开启 `explain`，这些格式化字符串不会被构造。
- **`rankConstant` 没有默认值。** 它由调用方传入，源码不校验正负或大小；传 0 会让第一名拿到 `1/1`，传负数会得到负的倒数甚至除零之外的无意义比例。
- **`numKNNQueries` 与 `weights` 长度不匹配时没有保护。** 循环上界取 `numKNNQueries`，而取权重是 `weights[queryIdx+1]`；若权重表偏短，运行期会越界——源码不做长度校验。
- **`nHits < 2` 时两个排序器直接返回。** `sortDocMatchesByScore` 与 `sortDocMatchesByBreakdown` 都在长度小于 2 时早退，因此单条命中的场景下名次与分项都不会被重排。

## 源码落点

- [结果结构](/D:/opensource-repos/search/bleve/fusion/fusion.go#L16-L22)：`FusionResult` 三个字段与包声明。
- [RRF 主体](/D:/opensource-repos/search/bleve/fusion/rrf.go#L25-L123)：早退、`rankReciprocals` 预计算、FTS 段以 0 分为哨兵、KNN 段以键缺席为哨兵、收尾清 `ScoreBreakdown`。
- [RSF 主体](/D:/opensource-repos/search/bleve/fusion/rsf.go#L26-L145)：`ftsLimit` 与 `knnLimit` 的统计、窗口内 min/max、`denom > 0` 兜底为 1.0、收尾的截断。
- [两个排序器](/D:/opensource-repos/search/bleve/fusion/util.go#L19-L76)：`sortDocMatchesByScore` 的 `sort.Slice` 与 `HitNumber` 决胜、`sortDocMatchesByBreakdown` 的 `SliceStable` 与三层比较。
- [解释树拼装](/D:/opensource-repos/search/bleve/fusion/util.go#L78-L94)：`getFusionExplAt` 取 `Children[i]` 再包一层、`finalizeFusionExpl` 写回 `"sum of"` 与融合值。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`fusion/` 目录下的 `fusion.go`、`rrf.go`、`rsf.go`、`util.go`，本页所有符号的出处。
- [Cormack 等提出的 Reciprocal Rank Fusion（SIGIR 2009 论文页）](https://dl.acm.org/doi/10.1145/1571941.1572114)：RRF 的原始定义与 `k` 常数的来历；本页只用它确认「名次倒数求和」这一形式，不引用其实验结论。

## 与主核 / AI 的关系

混合检索的排序质量直接取决于融合规则。两种算法在这里的差别不是精度高低，而是「对什么敏感」：RRF 只吃名次，RSF 吃分数区间。对需要可复现排序的流程而言，还要知道同分时的次序由 `HitNumber` 决定、窗口外的命中被置零且不参与、以及 `Total` 是返回条数而非命中总数——这三点都会让「按分数排序后取前 N 条」的直觉失效。
