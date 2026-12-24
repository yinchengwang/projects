---
project: diskann
feature: recall-and-exact-groundtruth
title: "召回率与真实近邻：完整的暴力打分为何还要核对并列距离"
page_type: feature
schema_version: 2
refs:
  - path: diskann-benchmark-core/src/recall.rs
    symbols: [RecallMetrics, ComputeRecallError, GroundTruthMode, Rows, knn]
  - path: diskann-tools/src/utils/ground_truth.rs
    symbols: [compute_ground_truth_from_data, compute_ground_truth_from_datafiles, compute_range_ground_truth_from_data, compute_ground_truth_from_datafiles, NeighborPriorityQueue]
  - path: diskann-benchmark-core/src/search/graph/knn.rs
    symbols: [KNN, Metrics, search]
  - path: diskann-benchmark-core/src/search/graph/knn.rs
    symbols: [Aggregator, Summary]
  - path: diskann-benchmark/src/utils/recall.rs
    symbols: [RecallMetrics]
---
## 先讲个场景

一次测试返回了十个编号，标为搜索正确率好，并不够。测试集必须有一份参照答案：对于每个查询，哪些点与它最近，距离或边界条件如何，过滤条件是否相同。若用同一个近似索引生成参照答案，错漏会被一起隐含，后面的比较只是同一种误差相互印证。所以 DiskANN 的两套工具分工明确：离线暴力搜索扫过数据的合法向量得到真实近邻，之后的在线或离线基准将召回结果与答案交集比较。工具的名字虽是 groundtruth，仍需要输入数据、度量、过滤与增删语义对齐，它不是在运行时批量调用索引。尤其遇到并列距离时，候选列表截断不能一刀切；遇到空参考、结果不足或过滤范围变化，也必须区分结构坏、低命中与口径变了。下面将生成真实近邻、从两个集合算分和写入磁盘的顺序分开。


## 一句话职责

召回函数比较每查询的答案编号与实测结果，并保留筛选与并列规则；`compute_ground_truth_from_data` 对输入查询逐批扫描全部纳入范围的基向量，维护每查询的 top-k 队列；同文件还提供带文件的适配层和范围搜索变体，不能混为一种输出。

## 机制是什么

`benchmark-core` 的 `RecallMetrics` 存 `recall_k`、`recall_n`、`num_queries` 与 `average`。这里的 `k` 是交集为该次查询选取的参考近邻数量，`n` 是参考结果中被拿来匹配的最多实测条数。`knn` 先检查 `recall_k <= recall_n`，行数须相符，固定数量的答案模式要求每查询至少 `recall_k` 个参考邻居，并检查外部距离的行数与每行长度。它不是按别处固定值的十个名义值算完就返回。

**完整参考表要保留身份与距离。** `compute_ground_truth_from_data` 为每个查询建 `NeighborPriorityQueue::new(recall_at as usize)`。读入基向量后按其流式编号 `(num_base_points + idx_in_batch)` 构造 `Neighbor`，用 `distance_comparer` 的分值判断进入哪一个查询队列。基向量批处理只改变计算窗口，不是用聚类或近邻索引减少候选；最终该查询仍要从所有合法向量中选。若提供附加数据，它接在已扫基向量末尾继续编号；`skip_base` 则让读取器跳过 foremost 的若干条。复制、删除和过滤标签会因此改变编号或可入队资格。

**召回不是平均总值除全部输入条数。** 源码按每查询实际 `min(groundtruth.len(), recall_k)` 计算分母；零项查询被排除平均分母。若提供 `groundtruth_distances`，最后一个截断位置之后的完全相同距离也并入参考集合，以容忍并列。之后取实测结果的前 `recall_n` 个编号作交集，交叉点数量除以该查询的实际 k。得分是“真实最近邻居被找到的比例”，不是分类精度或平均相似度。


## 数据结构长什么样

`knn` 的第一、三个参数都借 `Rows<T>`，分别放真实邻居、实测结果，可选距离是 `Strided<'_, f32>`。这个抽象可由行主序拥有/借用矩阵或 `Vec<Vec<T>>` 实现。默认 `ncols` 是 `None`，因此核心比对不应假定所有行长度固定。`GroundTruthMode::Fixed` 与 `Flexible` 的区别在缺项处理：固定模式在开扫前验证每行不少于 k，灵活模式可保留较短参考行，按较短者定分母。

**汇总对象把算分和计时分开。** `knn.rs` 的 `Aggregator` 包住一份参考行集与 `recall_k`、`recall_n`、真值模式，运行 `aggregate` 后产生 `Summary`。该汇总同样承载重复运行的端到端延迟、平均单查询延迟、p90/p99 及平均比较数、跳数。源码明确假设搜索确定性，召回只取第一次运行的结果；延迟却按重复列表保存。看一段报告时，应确认它引用哪次结果，不能把重复计时的所有样本也暗自变成彼此的召回平均。若涉及随机或并发搜索的变化，需要先验证这种假设是否适用于当前实现。

**字段值必须对应正确用途。** 参考中保存的是供搜索目标集合比较的命中编号，距离用于排序和边界并列扩展；实测返回的邻居编号与距离则由另一次调用产生。`Rows<T>` 按行抽取使这两个来源不必置于同一分配方式，但行与行的对应必须明确。对于以真实语义字符串作为 ID 的外部应用，要在进入算分前把答案转换到同一编号体系；契约本身并不把任意 ID 哈希成固定编号，也不证明字符串与某个整数在磁盘上的位置一致。

**批量扫描状态有可查的边界。** 真实近邻生成先组合 `queries.rows()` 与 `neighbor_queues.iter_mut()`，每项都有本查询的距离优先队列。读取器按 `batch_size = 10_000` 分块，循环中的 `data_batch` 清空后装向量，`num_base_points` 在扫描完此批后推进；当前批身份是起始计数加批内下标。`id_to_associated_data` 在读取时按同样次序累积附加值。源结构 `Npq` 表示每查询保存 `Neighbor` 的容器集，不是通过一列纯 ID 就能自行补回所有并列或计算边界。

**输出文件由文件适配层决定。** `compute_ground_truth_from_datafiles` 会根据是否提供过滤位图或标签而选择写出普通近邻格式或范围格式；并非返回的每个节点都进入无过滤 top-k 文件。普通路径调用 `write_ground_truth`，查询数与 `recall_at` 是下标和行宽线索；附加数据存在时还可写关联数据文件。返回值中的真实编号和距离、磁盘上的编码、使 `load_groundtruth` 恢复成的矩阵是三个交接层次，读二进制时不应假设只有本页的 Rust 队列。


## 怎么实现的

### 1. 先规定什么是可比较的实测结果

`KNN` 构造时持有索引、查询矩阵与策略，并检查策略长度若与逐查询设置相符。`Search::search` 的 `id_count` 可提示目标 k，实际执行调用 `index.search_with`，并返回含 `comparisons`、`hops` 的附加指标。这些消耗指标与外部编号结果可以同时保留；后面按交集比较时，不应该拿 hops 当召回分子，也不该把实际返回数不足 n 视为召回函数直接在设置阶段报错。

### 2. 验证输入边界而非补全长列表

`knn` 若结果行数与参考行数不一致会报 `RowsMismatch`；外部距离行数或列宽不合会分别拒绝。`Fixed` 下少于 k 的行会返回 `NotEnoughGroundTruth`，灵活模式则容许空参考并用更小分母。实测结果可行数少于 n 并不一定报错：交集覆盖中自然只能找到已给的编号，不能凭空得到额外候选，所以这些未返回的槽位应该视作没有命中，不引入重复填充来规避低覆盖。

### 3. 内在距离并列使用独立参考距离

从截断位置之后开始，只沿连续具有同一距离的邻接条目扩张集合，直到第一项距离不同或列表到头。来源是 `groundtruth_distances`，实测返回的距离不在这一规则中替代它；所以只有 ID 文件时不会自动获得全部等距答案。相同 ID 被反复给出也不重复计分，因为集合会归并；分数上限由实际参考 k 约束。更深的精度差异应回到抽样与度量来源，不能靠这个布尔并列规则修正错误距离。

### 4. 平均值减少浮点累积次序依赖

源码把每个查询的命中数按真实分母 `this_recall_k` 分组，存在 `BTreeMap<usize,u64>`，收尾每组只除一次，分母用 `u128` 保存乘积，避免大 k 乘查询数溢出。它计算的是每个查询等权的均值，分母不同的查询不是把所有命中数除以相同的名义 k；`num_scored_queries` 是全局参与平均的查询数，零项查询不计入。这里的顺序稳定来自有序分组，并非用上采样把某个小类人为放大。

### 5. 汇总返回是计算报告，不代替原始答案验证

真实近邻生成函数的流式编号只是输入次序；独立索引可采用不同的外部 ID。适配层须确认实测编号如何映射，并保证查询次序不变。查询数、单个邻居数和不同运行复测的次数并非一个量。正确读取这样的报告，应先检查本次参照与数据文件、度量、k 与 n 是否配对，再看平均召回，最后看延迟或开销的统计。平均值反映分数构成，不能解释为何某条查询高、另一条低，排查时仍应阅读逐查询结果与过滤条件。

### 6. 离线最高精度要读遍合法数据

`compute_ground_truth_from_data` 只为读取读入内存块，并未把整个大库聚合为一个向量。然而每块仍与每一个查询的所有有效基向量打分，完整检索负担约随输入查询数、基向量和距离运算增长。内部使用线程池，但源码的批内并行是 `par_iter_mut` 遍历每个查询；新增/插入附加数据阶段是外层再逐项跑。有线程池不等于每个查询分散在所有线程上，更不是近似检索只扫一部分图。

### 7. 过滤与集合快照应在生成答案前明确

`query_bitmaps` 为每查询提供允许项集合，代码检查基向量索引能否转成 `usize`，不在集合内或不能转换就跳过入队。若外部带基/查询标签，适配层先构出对应的查询位图。范围真值的阈值也需约定为源码所用的小端排序分值：较小的 L2 与负内积等，和内积数值大者更相似不同。过滤真实近邻是最小范围中的全部合法近邻，不能用未过滤全局 top-k 后再筛来替代；两者在选择性低时并不等价。

### 8. 附加动态数据要处理编号，而不是拼上不算

`insert_iter` 的每项向量附在绕过后的基向量计数后，并仍检查同一位图；它会使实际被考虑的点集合不同于只有初始库文件。对于需要删去一部分初始点的实验，`skip_base` 跳过前若干条；返回值与附加数据会随有效起始位置变化。若你的索引已从快照继续插入、或删除并非整齐前缀，必须构造与目标活集相同的输入次序和位图，本函数不猜数据库删除日志，也不自行匹配外部 ID。

### 9. 查询与参照的差异会偷偷放大成绩

查询文件由 `read_bin::<V>` 读成向量矩阵，`distance_comparer` 按查询维度构造。若 base 与 query 的维度、度量不符合，代码应得到错误的专门检查；不能靠数字看起来合理就忽略。索引较早建好之后，若再更新、删除或重建，旧的 groundtruth 可能不再匹配。混用多个数据集文件、改变归一化、重新编号而没有同步真值，召回统计就会比较不同对象。这些问题属于对齐输入，和 `knn` 的集合交集公式本身无关。

### 10. 范围真值是另一条语义

同一文件还提供 `compute_range_ground_truth_from_data`，按半径收集命中而不是只保留前 `recall_at` 个。调用者要用对应半径、度量与过滤参数来比较，不能把普通 top-k 近似返回数除以范围答案规模就当作百分比。本页的统计核心按 top-k 的 `knn` 公式解释，并指出工具存在范围接口，不声称对整套范围实现已做实际测量。范围答案本身也要与索引返回的半径规则相符，否则大小和交集口径不能直接解释。

## 一次操作里数据怎么变

先用一个查询来观察计算的变化：离线扫描存好一批参考近邻与排序分值，随后将其转换成 `Rows` 与逐项距离。外层先验证条数关系，再对参考截断；边界处取上同距项，作为本次实际用于比对的集合。实测结果是另一个行集，其本次第 n 槽以后不会参与交集。求出一个交集数后，以实际参考 k 计数；若该查询参考量为零，则只跳过它，不除以零。处理所有非零查询才汇总出均值。

若再插入一个同样靠边界并列取胜的查询，第二项会把它的命中计数计入同样的求和阶段，不同分母各分一组；其参考量虽然较短，也仍是一个独立查询。发生在过滤只留下零个参考的查询时，需要固定与灵活模式的各自规则；应按每个模式拒绝或接受，而不是将空参考误当成一条正常零分，又把自己的分母扩大。调整精度、选取 k 与增大 n 是不同步骤，某些结果会改变交集，有的查询若根本没有返回相应项，把窗口增大也未必让实际与参考集合产生更多交集。实际返回的十项是否都在参考里，以及扩展后的窗口新增了多少真实命中，要分别检查。这也是为什么源码保存了多个度量和时间，而不只报一个正确的比例。

还应注意固定的距离表不是实测结果的替身。参考的距离在第一个查询末尾记录了并列为真的依据，实测距离哪怕一时显示成别的数，也不把参考集合重建。实际库返回不到 n 个候选时，k 与 n 的校验仍不要求补齐；可计分的只可能是已经拿到的结果。这些区别贯穿一次比较，不能把某个最终平均值增长误说成排序模型已经改进。


## 关键取舍

文件式暴力扫描可能很慢却提供几何上的参照；图搜索更快却依赖候选选择和连接。真正有意义的比较是把算法参数、构建工作和真值扫描成本分开。统计用集合交集避开列表排名小差异，因为召回只问有没有命中；它也不会替代精度排序评价。带距离的并列处理以少量额外 ID 换掉边界偶然性，需要生成方同时存距离，不能仅凭无距离的索引结果补出。这里没有表示所有输入或所有情况都由一条召回命中率涵盖。

## 边界与常见误解

- **不是“返回了 k 条就一定算 k 条正确”。** 参考项、实测窗口 n、实际返回数、距离并列都会影响。`NotEnoughGroundTruth` 仅在固定模式等源码条件中校验；实际截短的回退与灵活模式是明确选择。
- **不是实际结果的距离决定并列计入。** 用于比较的是参考表中的 `groundtruth_distances`，且须与 ID 同行同列。没有这些距离并不自动按索引分数制造额外并列。
- **不是 groundtruth 永远是全库无筛选。** 过滤位图、附件、前缀跳过和指标都要与真实可召集合匹配；最小全量扫描能校验几何，不保证符合外部系统的真实标签规则。
- **不是二分真值队列已经给出所有范围答案。** 返回值 `Npq` 靠每个查询队列上限限制前 k，过滤扩缩或只是范围统计应看相应 `compute_range_ground_truth_from_data` 与写出函数，不能拿一个实现覆盖所有模式。
- **不是用了 `par_iter_mut` 就保证满核、没有次序变化或没有内存开销。** 线程数、磁盘批读与距离算子都会影响实际速度；本页只用结构与公式，没有固定性能倍数或测试曲线。

## 源码落点

| 位置 | 符号 | 要点 |
|---|---|---|
| `diskann-benchmark-core/src/recall.rs` | `knn`、`RecallMetrics`、`GroundTruthMode` | 交集分母、并列参考、错误条件 |
| `diskann-tools/src/utils/ground_truth.rs` | `compute_ground_truth_from_data` | 逐批扫描与优先队列 |
| `diskann-tools/src/utils/ground_truth.rs` | `compute_ground_truth_from_datafiles`、`compute_range_ground_truth_from_data` | 文件输入、位图过滤、格式和范围真值 |
| `diskann-benchmark-core/src/search/graph/knn.rs` | `KNN`、`Metrics`、`search` | 搜索输出可提供的命中与消耗信息 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-benchmark-core` 的召回公式及 `diskann-tools` 的真实近邻实现。
- [Microsoft DiskANN 项目介绍](https://github.com/microsoft/DiskANN/blob/main/README.md)：算法背景与官方说明；具体统计口径仍以源码为准。

## 与主核 / AI 的关系

向量检索的目标不只是一个实数得分，而是在给定集合中找到正确邻域。带过滤的 AI 搜索若只报离线 top-k 召回，无法表达选择性很低时真正满足条件的困难。离线暴力参考把优化带来的近似误差与预处理、过滤和查询回答分开，主核可把同样的“可核查参照答卷”用于索引比较。它不代替权限检查或内容安全；召回高也不能说明返回文本或模型响应正确。






<figure class="wiki-viz" data-viz="diskann-f72-groundtruth-layout" data-kind="struct-layout" data-title="固定行宽的真值文件，每查询对应一行，编号与距离另存为可关联的序列"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f72-groundtruth-layout.html" title="固定行宽的真值文件，每查询对应一行，编号与距离另存为可关联的序列" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f72-exact-scan" data-kind="flow-chart" data-title="真实近邻的路线：分批读取合法基向量，在线维护每个查询的前 K 个候选"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f72-exact-scan.html" title="真实近邻的路线：分批读取合法基向量，在线维护每个查询的前 K 个候选" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f72-answer-recall-matrix" data-kind="matrix-grid" data-title="三个尺寸不是同一个：参考长度、k 截断和结果窗口 n 共同决定交集分母"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f72-answer-recall-matrix.html" title="三个尺寸不是同一个：参考长度、k 截断和结果窗口 n 共同决定交集分母" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f72-topk-ties" data-kind="step-machine" data-title="并列边界怎样算入：数量截断之外，看相同距离扩展参考集合"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f72-topk-ties.html" title="并列边界怎样算入：数量截断之外，看相同距离扩展参考集合" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
