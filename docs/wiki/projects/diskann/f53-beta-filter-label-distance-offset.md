---
project: diskann
feature: beta-filter-label-distance-offset
title: Beta 过滤：只对命中标签的候选乘折扣，借优先队列改变图搜索方向
page_type: feature
schema_version: 2
refs:
  - path: diskann-providers/src/model/graph/provider/layers/betafilter.rs
    symbols: [BetaFilter, Filter, apply, BetaAccessor, Unwrap, start_point_distances, expand_beam, test_beta_filter]
  - path: diskann/src/graph/glue.rs
    symbols: [SearchStrategy, SearchAccessor, SearchPostProcessStep]
  - path: diskann/src/graph/index.rs
    symbols: [search_internal]
  - path: diskann/src/neighbor/queue.rs
    symbols: [NeighborPriorityQueue, insert, closest_notvisited]
  - path: diskann-benchmark/src/inputs/graph_index.rs
    symbols: [BetaSearchPhase, validate]
  - path: diskann-providers/src/index/diskann_async.rs
    symbols: [test_beta_filtering]
---
# Beta 过滤：只对命中标签的候选乘折扣，借优先队列改变图搜索方向

<figure class="wiki-viz" data-viz="diskann-f53-family-flow" data-kind="step-machine" data-title="BetaAccessor 把起点和邻点的距离逐项交回搜索队列"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f53-family-flow.html" title="BetaAccessor 把起点和邻点的距离逐项交回搜索队列" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 先讲个场景

在可核验的领域里，工程师希望查“支持某个特性的设备”，设备向量已按 Vamana 建图。如果先无条件搜索再筛结果，离查询很近的非匹配设备容易占满 L 个槽位，真正匹配却在几条边之外。思路不是统一扩大整个搜索空间，也不是删掉所有不匹配的点，而是给匹配点计算出的距离乘一个小于一的 beta。两个非负距离在同一个标尺上被改变比例，队列就能重新安排谁先被探索。比如两台很近的普通设备先占住窗口，而几台特性设备更远时，希望搜索愿意为后者再走几条边，这个愿望能否实现仍取决于后面会读到哪张邻接表。本页讲 `diskann-providers` 的通用 `BetaFilter`，机制可在起点分数、展开邻点分数、优先队列和结果后处理四处定位。图里的数字是明确标注的教学例子，不冒充基准实验。

## 一句话职责

`BetaFilter` 把内层搜索策略算出的实数分数偏移一次，标签只决定是否乘 beta；它不删除图上的节点，也不把非匹配点变成不可访问。搜索谁先出队、谁被 L 容量淘汰，仍由原搜索核心的优先队列决定。

再具体一点，它管的是搜索手感，不是筛选权限。比如匹配设备原本排在近邻列表的后面，一次乘四分之一可以给这条支路更高的优先级。可是查询真正要返回哪些 id，仍然要由调用端的输出策略决定。把这两件事混在一起，容易要么误以为分数已改变了原始向量，要么误以为搜索最后只返回了命中设备。前一种担心没有必要，后一种放心则可能让业务结果混入非匹配项。

还要区分两个相近的问题：到底该不该访问一个节点，与先访问哪个节点。访问集合里的去重、已删除或不合格的判定，有自己的谓词；`BetaAccessor` 不接管这些判定。标签命中只改变后一个问题的相对顺序，它常被写作一种软过滤，因为它并不把忽略的点从候选集合里删掉。阅读后面的流程图时，应该看分数进入容量有限的队列之后产生了什么影响，而不只是看某一个距离值有没有变小。

## 机制是什么

偏向发生在搜索中进行属性判定后：这一判定不必把非匹配项扔掉。因此，以下讨论总是把“是否指向匹配属性”和“此轮是否被探索”分开，不能把过滤两字读成白名单保证。

`Filter::apply` 以 `labels.is_match(id)` 分叉：命中返 `distance * beta`，否则原样返回。`BetaAccessor` 实现的 `SearchAccessor` 把两个可能下发距离的方法都包住。`starting_points` 直接委托，起点集合不变；`start_point_distances` 与 `expand_beam` 在回调前处理 `(id, distance)`。上层 `DiskANNIndex::search_internal` 先把起点距离插入 `best`，随后取最近未访问点组成 `beam_nodes`，从 `expand_beam` 收集邻点并插入 `best`。所以改变的不只是展示分数，而是未来哪一点被优先扩展。

<figure class="wiki-viz" data-viz="diskann-f53-four-step-machine" data-kind="step-machine" data-title="命中与否的 beta 分叉，以及处理后才进入优先队列"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f53-four-step-machine.html" title="命中与否的 beta 分叉，以及处理后才进入优先队列" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

外层 `BetaFilter<Strategy, I>` 持有内层策略、`Arc<dyn QueryLabelProvider<I>>` 与 `beta: f32`；它的 SearchAccessor 是 `BetaAccessor<Inner>`，里面并存 `inner` 和 `Filter<Inner::Id>`。过滤器是策略级的共享只读引用来回克隆，并非每访问一个图节点新建标签索引。`BetaAccessor` 还实现 `HasId`，因此上层扩展开销能保持为 `Inner::Id`。队列的两列数据是实际下降序列与访问位，插入定位后同时向下移动；这是折扣能让下一次 `closest_notvisited()` 重新选人的直接原因。此处的“优先”是候选分数优先，没有承诺稳定的完整排序或固定的输出纯度。

`Inner: HasId` 是组合的类型门槛。`BetaAccessor` 对外报出的编号应能转发给内层，标签判断也使用同一编号，不能从分数的小数位反推出一个标签编码。如果要写自己的标签源，可以让它查询预先算好的位图或回执，但该查询要符合 `is_match` 的逐点布尔约定。策略里的 `strategy` 与 accessor 里的 `inner` 在构造时靠 `search_accessor` 连起；它们虽然同名字族，并非把原策略对象写回成过滤策略。另一类对象是 `FilterResults`，它只在另一个内联过滤入口作为后处理步骤出现；这个通用的 `BetaFilter` 没有字段指向它，更不会在普通 `SearchStrategy` 上自动把它接好。

队列还区分“有未访问项”与“刚取出一个项”这两个状态。`closest_notvisited` 会把当前起点标为访问过，游标越过后面的已标记项；优先查看前排的标位策略隐含了下降排列。折扣后的新值若插入到了前面，会话就重设游标；靠后的条目仍在容量内时，可能在这轮没出队、留待下次再被看见。也就是说，同一条边在不同轮次贡献的分数不需要改变，但剩余预算可能不足以轮到它。`Filter` 不记住这些游标变化，更不持有结果集合；选择与记载分别由访问器和搜索核心负责。
排位表上的数字必须以相同口径解释。`inner` 吐出的就是这次原始算分的输出，可能来自全精度向量，也可能来自量化器，`BetaAccessor` 不重新读原始向量来纠正它。`f32` 的乘法还有舍入，两个相近的原始分经过折扣后可能同值；优先队列的稳定次序也未必由 beta 保证。教学图显式使用一位小数，队列实现则用实数比较，不能从绘图上的并列推断真实插入顺序。若要记录候选分，请保留原分与是否命中，才不会把“没有插入”错判成“乘完仍太小”这两个不同原因。

<figure class="wiki-viz" data-viz="diskann-f53-beta-curve" data-kind="curve-plot" data-title="固定参数下的教学曲线：beta 是偏向旋钮，不是纯度保证"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f53-beta-curve.html" title="固定参数下的教学曲线：beta 是偏向旋钮，不是纯度保证" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 先构造一次，再在每次分数回调里应用

`BetaFilter::new` 把内层策略、标签源和权重收在一起，没有为查询预先构造属性位图。真正开始的时刻是 `search_accessor`：先让内层策略从真实 provider 绑到查询和上下文，随后把同一个标签源与标量放进 Filter。`get_labels` 暴露的是共享句柄，可查看来源而不替换已经包住的策略。这是策略而非单个固定查询对象；每个绑定后的 accessor 都复用这一份权重参数。

### 起点集合不改，起点的距离也要改

`starting_points` 直接调用 `inner`，所以调用者会拿到同一个集合；`start_point_distances` 却必须把每一次原回调里的 `(id, distance)` 变成 `(id, apply(id, distance))`。上层初始化 `scratch.best` 时只看到新的数，所以起点进入优先队列就可能比未偏移路径早或晚受到影响。这里不是“等找到近邻后再打折”；若起点被折下的值较小，它甚至在首轮排队时就有利于优先扩展。

### 展开仍然沿用内层的邻居发现机制

`expand_beam` 把内层迭代器、访问谓词与回调传递下去，外层只在最终回调套一次 Filter。访问谓词排除已经到过的节点，并不排除缺少目标标签的节点；标签状态是另一个维度。上层先把候选放进 `neighbors`，这个临时容器收集完毕后，再逐个插入 `best`，所以一个节点分数的先后不要求下层回调必须严格有序。`inner()` 可以取得内层可变引用，但只读 Filter 的路径才是这里的权重应用路径。

### 应用到优先队列的两处通道

`search_internal` 用 `start_point_distances` 初始化，用 `expand_beam` 加候选；两处通向同一个 `NeighborPriorityQueue`。其 `insert` 若收到 NaN 会忽略入队；固定容量满时，新元素比末项还差则直接丢弃。否则定位后放进有序两列，容量满时截掉末尾。若插入位置处在游标前面，会回退游标，让新接收的更好候选还有机会成为前沿。这个操作按队列分数走，没有参数叫 beta；`BetaFilter` 的工作在输入这些数时就完成了。若查询真的需要只交付符合要求的对象，则内核中带候选判定的过滤约定是 `FilteredAccessor`；它和本页按缩放后分数输出的包装是两套接口，工程上不应把后者当成它的实现。

### 起点初始化与邻点回填分开观察

### 推理不可跨越搜索预算

`test_beta_filtering` 里先算原始真值，再按 beta 改参考分数，注释本身承认可能损失准确度；它说明的是测试如何核验排序分数，不能据它宣称缩小 beta 永远改善召回。固定图、近距离和非匹配选择会改变哪些点落在预算内，加点标签数据也会改变路径。所以理解比例折扣必须与调用者什么时候停、从哪里开始、一次看几个前沿一起阅读。图上的曲线只表示典型取舍，不计算在库的精确期望。

## 一次操作里数据怎么变

先用非负距离样本逐行算一遍：假设查询带 k=2、L=3、beta=0.25，已发现 A=5、B=6 同属非匹配，C=8 匹配，D=14 匹配。A、B 分别保留 5、6，C 从 8 变为 2，D 从 14 变为 3.5。原顺序 A、B、C、D；换分后 C、D、A、B，第 4 条在固定容量三的插入处被挤出，留驻窗口为 C、D、A。如果下一层只有 C 通向未见过的匹配点 E，换分前 C 会被 A、B 挡住；而换分后 C 是最小前沿分数，该匹配方向先展开。若 E 的原始距离是 3，命中后就是 0.75，使它在后续窗口里更靠前；这里只是表上推演，没有运行这次查询。

把下一个点 E 的分数回填时，成本没有因此凭空消失。上层先向 C 要邻接表，内层查未访问候选并算原始距离，外层根据 E 的标签折距；`cmps` 随拿到本批邻点增加，`hops` 随本轮前沿数增加。再次接入队列时，E 应被访问谓词限制为没有见过，标签仍可反复查。没有嵌入更正的原始距离不会覆盖已经缓存的向量或距离；每当尚未访问的 id 经展开到达，都重新执行一次这条缩放分支。

如果 E 是找到的匹配点，它低于其他非匹配的折后值，可能成为下一轮前沿。反过来，若 C 命中的只是通过标签，但它的邻居全是未命中，折距也没能实现把其它分支带来。观察“原本会被挡住的 C 已出队”与“查到了 E”是两个层次的事实；最后返回的 top-k 还受输出策略影响，哪怕 E 已在队列里也不等于保证最终结果。这个区别把局部偏移、路径变化和召回评价分开，避免把一个乘法当成完整答案。

同样的个体分数可以放在两张不同邻接关系的图里。假设第一张图的 C 通向 E，第二张图的 C 只通向已看过的近点，换分后两张图都可以先出队 C，却只有第一张能把 E 送回来。即使送入优先队列，E 仍需在剩余预算里被取出并展开，才算真正影响下一段路径。说明 beta 为什么有意义的依据是这些后续访问，而不是当前折出的某个更小数字；若要验证效果，应固定图、预算和起点，逐轮查看队列与发现集合，而不只比较同一个节点的原始距离。

## 关键取舍

选择分数偏向而非统一扩大预算，让每条搜索路径都能在遇到匹配点时调整。如果只是提高 L，近的非匹配候选与远的候选都被保留更多；如果只是按标签硬剪枝，导航有可能因为看不到穿越点而丢失应有的长边。

关闭折扣与过滤是两件事：beta=1 使匹配点分数不变；把标签源定义成永远不匹配，所有分数也原样透传。boost 通过压低匹配值换取偏向，而非给不匹配点加无穷大。缩小 beta 一般会增加匹配候选的相对优先级；大的推荐空间却可能挤压找近点的预算。全匹配时所有点同乘常数，正向有限距离下相对次序一般不倒置，但别忽略数值边界与不同距离的定义。它比不改分更容易沿属性方向展开，却不提供过滤的完备性证明，也不能仅靠除数就断言纯度将增加。

## 边界与常见误解

- **计数规则不只涉及结果 k 个。** `BetaAccessor` 的起点和邻点都会乘，测试断言 `u32::MAX` 作为起点时就是 `32.0 * beta`；并非只给输出 top-k 打折。正式记录的 `cmps` 仍统计本批邻居数量，不是另计“匹配次数”。
- **命中不等于通过输出过滤。** `is_match` 返回 true 的是待鼓励点；后处理默认不把不匹配项踢掉。基准的匹配位图用来定义奖励对象，不应把它作为 `FilterResults` 的别名；强纯度需求需要另一层后处理或明确的过滤式搜索，不同候选队列的输出也不自动因此同等保证。
- **底层构造器不替上层校验参数。** 基准入口 `BetaSearchPhase::validate` 限定 `0.0 < beta <= 1.0`，底层策略构造器没有这个检查；尤其不能把 beta 写零后仍相信它提供硬排除，也不能假定负数、大于一、NaN 都已在入口拦住。
- **标签访问和并发是外边界。** 通用 `is_match` 是同步布尔回执，没有表明它会重试。你给它的标签源能否一致处理并发修改，要从数据供给与位图自身约定核实；分数乘法既不授予访问权，也不承诺并发搜索看见同一个快照。

## 源码落点

通用折距逻辑是 `diskann-providers/src/model/graph/provider/layers/betafilter.rs` 的 `Filter::apply` 与 `BetaAccessor`；嵌套搜索从 `diskann/src/graph/index.rs` 的 `search_internal` 看候选进入流程。`test_beta_filter` 在网格上确认起点与邻点被折距，`test_beta_filtering` 演示精度权衡的测试思路；它们不是精确纯度或某种曲线的实测报告。文献引用可在仓库 `rfcs/` 中查找 Beta 过滤设计背景，但本页只把上述代码作为版本事实。

## 参考

- [Microsoft DiskANN 上游仓库](https://github.com/microsoft/DiskANN)：核对 BetaFilter 与队列源码。
- [Rust trait objects](https://doc.rust-lang.org/book/ch17-02-trait-objects.html)：理解 `Arc<dyn QueryLabelProvider<I>>` 的委托。

## 与主核 / AI 的关系

可以把 beta 当作召回服务里鼓励元数据方向的一个查询旋钮，和 bool 白名单过滤分开测试；知识检索中“仅允许部门文档”的合规要求不能只靠偏向来兑现。主核 `engine/db/` 若要采用，须把权重作用域放在候选计分与结果解释层，并记录命中粒度、参数与是否后过滤。用户看到排序不纯不一定是坏结果；看到仅输出匹配点才能回到后处理保证。

### 核对时该问什么

把原始距离、折扣距离与原分数指向的 id 都留一小段日志，比只打印 beta 更易判断队列究竟挪了谁。若想替换成“绝不输出非匹配”的版本，应当把要求写进后处理或明确过滤路径，不要据此改写 `BetaAccessor` 的职责。主核和检索服务接入时都先从测试索引取证，再讨论阈值：无负标签、起点是否必含、以及查询执行了哪些轮次，决定了这次收益能复现的范围。
