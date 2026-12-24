---
project: diskann
feature: flat-scan-recall-baseline
title: "平坦索引作为召回基线：按行扫描完整候选，再利用后处理输出前 K"
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/flat/mod.rs
    symbols: [DistancesUnordered, knn_search, SearchPostProcess, SearchStats]
  - path: diskann/src/flat/index.rs
    symbols: [knn_search, SearchStats, escalate, post_process, multithreaded_knn_search, transient_scan_error]
  - path: diskann/src/flat/strategy.rs
    symbols: [DistancesUnordered, distances_unordered, HasId, Scanner]
  - path: diskann/src/flat/test/provider.rs
    symbols: [Visitor, distances_unordered, query_computer]
  - path: diskann/src/flat/test/cases/flat_knn_search.rs
    symbols: [FlatKnnBaseline, run_row, _flat_knn_search]
  - path: diskann/src/neighbor/queue.rs
    symbols: [NeighborPriorityQueue, insert, iter, reconfigure, reserve]
  - path: diskann/src/flat/test/harness.rs
    symbols: [KnnOracleRun, CopyIdsOracle, EvenIdsOnlyOracle, EvenIdsOnly, sort_neighbors]
  - path: diskann-benchmark/src/flat/search.rs
    symbols: [InMemProvider, Visitor, Searcher, Flat, Aggregator, search_all]
---
## 先讲个场景

一批向量只按行保存，还没建图；这时仍想给几个查询找出当前最好的 K 个记录。如果后端已经提供每个候选项的 ID 和分数，就可以读完全部输入，在途中保留最好的几项，再交给上层挑选输出。`diskann::flat::knn_search` 正是这样的顺序参照。它没有为查询先展开图的邻接表，也不保证与另一检索流程在每次同分或预处理约定下输出同样的 ID。

<figure class="wiki-viz" data-viz="diskann-f88-flat-row-scan" data-kind="array-segments" data-title="平面输入行铺开：一维ID定位一条候选，逐行计算一个分数而不是先建邻接边"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f88-flat-row-scan.html" title="平面输入行铺开：一维ID定位一条候选，逐行计算一个分数而不是先建邻接边" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

若已经拿到其他图生成的候选，也可以把它变成流式访问再用这一流程；但平坦端只认公开 trait 的回调约定，不替调用者保证外部访问的分数一定是精确最近邻。真的成功返回前应知道输入多完整，以及哪些步骤会有额外筛选。

## 一句话职责

`DistancesUnordered` 执行一次访问并把候选 `(ID,分数)` 交给回调；`knn_search` 在回调中保留当前最好的 K 个，成功扫描后交给后处理器选择和写出结果。`SearchStats` 记录比较次数与写出条数；基准再用这些输出和真值衡量召回、耗时等。

## 机制是什么

`DistancesUnordered` 要能取得 ID、接受可变访问且可发送共享，类型上的异步方法 `distances_unordered` 接收 `FnMut(Self::Id,f32)`。访问者推进对候选的扫描，实现者负责取数和调用计分器，交给回调时不保证分数已经升序。普通的内存实现每次一行，给一个 ID 和一个分数。这里的“全部”指访问者声称要扫的候选集合所返还的结果，不是自动发现某个文件里所有存在的记录，也不是说一个抽象接口只能有一条成功或仅调用 N 次的路径。

`knn_search` 取 `&mut V`，在队列空时建固定容量 K 的 `NeighborPriorityQueue`。每个回调把 `cmps` 加一并插入相应 ID、分数。之后若访问者报错，已经收到的结果就不足以充当成功的完整结果，`knn_search` 将错误交给上层。访问者正常结束后，后处理还能读取保留下来的访问者状态，以及队列中的 K 个候选、原查询和输出缓冲；它可以将 IDs 复制到结果，也可以依照谓词选择或转换。扫描成功不代表一个字面填满 K 的列表，因为转出个数由后处理决定。

这两个角色可以分开。`InMemProvider` 用已读取的 `Owned<T>` 矩阵提供数据，`Visitor` 用查询生成该类型的 `QueryDistance` 再扫描；`Searcher` 新建访问者，运行搜索并拿到统计。多个任务可以共享已载入矩阵的 Arc 来读，每笔查询却有自己的可变访问状态及队列。扁平模块确有顺序扫描，但“无图边”不是精度白皮书：向量本身要能表示、查询和候选使用的度量、比较分数方向及舍入都应实际对应。

<figure class="wiki-viz" data-viz="diskann-f88-scan-score-select" data-kind="flow-chart" data-title="从流式回调到候选队列：扫描完成后才交给后处理，扫描成功不等于后处理写出 K 条"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f88-scan-score-select.html" title="从流式回调到候选队列：扫描完成后才交给后处理，扫描成功不等于后处理写出 K 条" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

基准内存提供者是拥有行主序矩阵的 Arc；查询也是拥有矩阵，基准在配置中校验查询列数和数据列数相同，从行获得查询的切片再建其访问者。访问者保存数据借用与 `QueryDistance`，后者是预处理过的查询计算器；它不需要把候选逐条复制到另一个完整矩阵。扫描器实现允许保存扫描状态，后处理读的是同一个扫描器；接口没有为看见它之前的结果再做一次扫描的保证，也没有强迫所有实现都用同样方式记进度。

`NeighborPriorityQueue<I>` 含大小、容量、cursor、auto_resizable 和 search_l；IDs 与 visited 标记放在 `id_visiteds: Vec<(I,bool)>`，距离放在独立 `distances:Vec<f32>`。这里插入候选和继续访问的 cursor 是队列的性质，扫描者另有进度。`flat::knn_search` 为一次查询建固定队列；类似图中的队列虽可配置 unbounded，但不是本入口默认。`cmps` 是回调看到候选并处理的次数，`result_count` 是后处理写出的条数，两都是 u32。可以把一个队列视为只保存当前选出的邻居，不会留下未入选候选供再回读。不能把它们与扫描全库行数、节点向量分量数、或包括读盘和调度的总延迟混同。

字段放得下多少条并不保证一次扫描一定碰到那么多：队列元素数、候选生成进度和实际被后处理选择的数量不是同一个计数。对一次失败之后的复用，还要看数据读取是否重新初始化；不要从表里残留多一行就判断上次已经完成。

基准 `FlatSearch` 的配置含文件、查询、真值矩阵、k、重复数、线程数、度量；`Flat::run` 为若干标量类型注册基准并让迭代配置使用 `search_all`。其记录的不是 合成的实验结果，而是这次搜索配置产生的召回、QPS、延迟分布与平均比较次数。多核任务数、重复次数与 K 的作用不同：线程多并不会把一个不存在的候选变成结果，重复只改变统计采样。实际并发测试与文件读取、查询的测试夹具也不应把测试通过率当召回率。

<figure class="wiki-viz" data-viz="diskann-f88-query-workspace" data-kind="struct-layout" data-title="一组共享只读向量及独立查询状态：输入、QueryDistance、候选队列与输出有不同作用"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f88-query-workspace.html" title="一组共享只读向量及独立查询状态：输入、QueryDistance、候选队列与输出有不同作用" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 1. 一切先从访问者取得分数流

`flat::test::provider::Visitor::distances_unordered` 遍历 `provider.items.rows()`，ID 用行枚举得到，调用计分器后把结果给回调。基准里的 Visitor 亦按行号计算候选；`VectorRepr` 提供对应类型及度量的查询计算器。一个 ID 指向一个节点向量，不能拿该行内一个维度的下标代替。一个分数表示当前查询和候选的距离或约定相似度；与它较大的数值和更优排序方向要由相应度量决定。另一来源可以按不同顺序交出 ID，或中途遇到错误。

<figure class="wiki-viz" data-viz="diskann-f88-k-small-example" data-kind="matrix-grid" data-title="四个回调分数递进演示，K=2仅留下 ID 1 和3：5和4在后续候选到达时被挤掉"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f88-k-small-example.html" title="四个回调分数递进演示，K=2仅留下 ID 1 和3：5和4在后续候选到达时被挤掉" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

### 2. 扫描期间更新队列，但要先查是否中断

`knn_search` 在异步闭包内调用访问者的方法，并在另一个异步边界等待其完成。回调更新计数、插入队列；`escalate` 将扫描的 Err 转成搜索错误。如果读取到一部分分数后访问者返回 Err，立即扫描已给出成果也不能取代完整扫描，因此 `knn_search` 不交付那项成功结果。它仍会返回带统计类型的 Future 的结果包装；解析结果时要看 Result 是否成功。测试的失败 ID 访问器专门检查这一路径，与值本身被忽略的情形不同。

### 3. 插入保留前 K，而不是再建一张大距离表

队列未满时可以加入；已满且新项不比当前低分尾部更优，可能不插入，若更优则以保持前 K 的方式更换部分条目。`NeighborPriorityQueue::insert` 对 NaN 直接不插入；它不查重复，源码注释明确重复插入同一 ID 会违反前提。必要时同步 cursor 指向未访问的最小项，而在 Flat 的用法中队列主要提供候选和迭代。`queue.iter().take(k)` 给后处理器一个候选子集，能够减少全表分数的保留量。它不宣称在任意同分取舍、重复输入或不同分数次序下产生唯一 ID 序列。

### 4. 后处理处理的是原访问者和成功扫描后的状态

`SearchPostProcess::post_process` 接收 `&mut V`、查询、候选迭代和输出缓冲。CPU 基准的 `CopyIds` 仅将返回的 ID 写入输出；测试的 `EvenIdsOnly` 只交偶数。写出数量是 `result_count`，返回 `Ok` 说明处理成功，不能单因曾遍历全库而断言每个输出缓冲都满 K。若在回调阶段某候选的分数是 NaN 或依规则缺失，它没有作为正常候选 留下；这是数据有效性边界，不是因为另一个线程恰好比它快才“漏召回”。一个后处理可以输出时转换 ID 的形式，或精排后重新给出分数，这由它的约定负责。

### 5. 正确性的真值不仅是一个结果数

`FlatKnnBaseline` 记录查询、图尺寸、k、排序过的 top-k 分数多重集、有规则的真值 ID 分数、统计及 provider 访问量；测试据访问遍历和结果数检查“每项一次”。分数多重集在一组边界同分时可以一致，但具体堆内淘汰的 ID 未必相同。真值的并列由该测试按分数升序再编号升序固定，不能把这一约定当队列接口的全局排序保证。基准 Aggregator 对若干重复执行计算延迟分布、QPS 与 recall；它用第一次重复的 IDs 与真值来核算，并非只因它是穷尽扫描便无条件记为百分之一百。`EvenIdsOnlyOracle` 是过滤条件下的样本参照，不能对不带过滤的结果直接按更大数量对比。

### 6. 错误、缺失与数值近同要各自解释

扫描失败、最终后处理失败分别走错误分支；进程内共享只读 provider 并不授予某个 `&mut Visitor` 并发使用的权利。多个任务并发测试用正确所有权分别运行各自查询。浮点舍入、不匹配的维度、NaN、或真值来自别的底部度量，均可能使结果与某个期望分数不同。若使用近似值打分，完整扫描仍然只在“真值按同一打分口径”范围内是参照，不能自动满足某个最终全精度标准。这里的评测与重排是上层安排的事情：`knn_search` 本身只管候选、结果和后处理调用。

这类检查从第一项才开始，程序需先读出当前查询，再建立计算器。如果维度不同或另有校验错误，失败可发生在集合扫描之前，不能把扫描中间没有命中错误等同于根本没有错误。在多次调用里也要按每次查询重建涉及它的状态，勿用上一笔的 cursor 预测本次返回。

## 一次操作里数据怎么变

数据对象先读候选，再把可比较分数放进当前的 K 槽。例一 K=2，访问者按 ID 0、1、2、3 交来分数 5、2、4、0，沿过程中只有最少的一侧被保留。收到 5 队列 `[5]`；2 入队 `[2,5]`；4 到来淘汰 5 成 `[2,4]`；0 到来淘汰 4 成 `[0,2]`。因此留下 ID3 和 ID1，ID0 和 ID2 不在最后。若使用另一条扫描顺序，依然得这两个分数项；不能把这种示意当作优先队列保证的遍历顺序。

若在后处理把奇数 ID 清掉，最终可只剩 ID 3；`result_count` 也随实际写出改变，不由最初队列最大 K 自行决定。若在给 ID1 上报前遇到扫描错误，整个调用要返错；即便已看见 0 的分数，也不是成功的两项结果。若扫描完整但某候选是 NaN 未入队，未必因为非法数据而中断，查询可能拿到其下可用的有效项。

队列在扫描后只给前 K 的迭代结果，不会让一个过滤条件把之前被淘汰的更好项自动补回。若业务想保留所有符合谓词的候选，优先队列的长度或后处理策略需与它一致；把 K 设得足以容纳全库会增加保留量，未必是本流程必要设计。反之，在队列阶段过滤而在后处理再筛，两者的候选空间不能混称同一个真值定义。

如果后处理器进一步把满足条件的结果排成新顺序，这个顺序同样是处理器输出的一部分，不能反过来声称用来保留候选的堆已经完成稳定全局排序。ID 的标签、分数和给评分口径的关系仍有约定；派生的新 ID 要可追溯原记录。后处理若无法成功转换或写出，也要返回相应错误，而不把一个少项的输出默默解释成上次扫描的正常汇总。记忆从回调里看过的某候选不代替写入结果，这种区别在召回评估时很关键。

## 关键取舍

若后端只能顺序吐数据，平坦接口无需为了查询构造图；每个被考察候选都要算一份分数，返回 K 并不减少这项主要工作，比图少走一条边不必然更快。共享内存矩阵降低重复装载，每次查询仍需自己的预处理计算器和队列。后处理共享让输出约定能复用，但也要求别把过滤、并列、浮点比较条件当成通用的“全扫描就能召回全”。统计的价值在于可测，不替代对结果的解释。

## 边界与常见误解

- **不是完整扫描就必然对任何评价都是召回率一。** 真值、度量、编码、后处理、NaN 和分数并列规则必须一致；两种不同排序约定可以选出不同 ID，不是图搜索才有候选差异。
- **不是 cmps 就是耗时或每条距离比较同一成本。** 它是回调处理的比较次数，向量计算、量化/查表、读盘和等待都必须分批核对；把每行都完成不意味着每行的字节数或算量相同。
- **不是队列满就应不断扩容或先求所有候选项的总排名。** 这里用的是固定 K 队列，可以在流中淘汰；另有驻存所有节点统计的索引流程，不能用另一种对象的接口替代。
- **不是回调无序与输出固定不变相互抵消。** 回调顺序由实现决定；最终后处理器可做转换、筛选排序，并非每个向量在队列里都被维护到完整全排序。同分不应靠当前堆结构去独断整体规则。
- **不是同一个访问者或同一个输出缓冲可无约束并发共享。** 共享的是正确设计的数据读取，每笔查询需要自己的状态与可变所有权；实际性能与召回是不同指标，本页未测任何真机曲线。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann/src/flat/mod.rs` | `DistancesUnordered`、`knn_search`、`SearchPostProcess` | 顺序访问替代与后处理的范围 |
| `diskann/src/flat/index.rs` | `knn_search`、`SearchStats` | 全扫描失败、回调更新、成功后的后处理 |
| `diskann/src/flat/strategy.rs` | `DistancesUnordered`、`distances_unordered` | 流式分数、无序回调、可局部交付后报错 |
| `diskann/src/flat/test/provider.rs` | `Visitor`、`distances_unordered` | 行 ID、维度校验、逐候选计数 |
| `diskann/src/flat/test/cases/flat_knn_search.rs` | `FlatKnnBaseline`、`run_row` | 排序分数与真值、统计断言 |
| `diskann-benchmark/src/flat/search.rs` | `Flat`、`Searcher`、`Aggregator` | 文件载入、线程与重复配置、召回指标 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann/src/flat` 的顺序访问、搜索、后处理及调用接口，以及 benchmark 的平面查询配置。
- [Rust `Iterator`](https://doc.rust-lang.org/std/iter/trait.Iterator.html)：遍历器逐项产出并结束的语言含义，供区分访问者流和截断结果。

## 与主核 / AI 的关系

模型向量先存为普通行数组时，无图扫描也能给几项近邻，适合做小规模开发、评测或顺序存储的粗筛。AI 推理可能先保留多个候选分数，再按应用规则截断、过滤或重排；是否采用以及怎样映射到原记录要由上层确定。如果只是看返回结果猜它最准确，仍可能把预处理、真值和同分差异误认成图索引效果。
