---
project: opensearch
feature: tiered-merge-selection
title: TieredMergePolicy 分层：从大小取整、预算到可控的写放大
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/TieredMergePolicyProvider.java
    symbols: [TieredMergePolicyProvider, DEFAULT_FLOOR_SEGMENT, DEFAULT_MAX_MERGE_AT_ONCE, DEFAULT_MAX_MERGED_SEGMENT, DEFAULT_SEGMENTS_PER_TIER, DEFAULT_DELETES_PCT_ALLOWED, setDefaultMaxMergesAtOnce, setMaxMergesAtOnceToDefault]
  - path: server/src/main/java/org/opensearch/index/OpenSearchTieredMergePolicy.java
    symbols: [OpenSearchTieredMergePolicy, regularMergePolicy, forcedMergePolicy, setFloorSegmentMB, setMaxMergedSegmentMB, findForcedMerges, findForcedDeletesMerges]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [IndexSettings, setDefaultMaxMergesAtOnce, updateMaxMergesAtOnce]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, forceMerge]
  - path: server/src/main/java/org/opensearch/index/TieredMergePolicyProvider.java
    symbols: [TieredMergePolicyProvider, DEFAULT_RECLAIM_DELETES_WEIGHT]
---

# TieredMergePolicy 分层：从大小取整、预算到可控的写放大

## 先讲个场景

凌晨两点，你的实时索引刚经历十分钟的流量峰值。后台刷新留下三十多个段：有几百 KB 的小段，有 20 MB 的中间段，也有昨天留下来、带十万条删除标记的 2 GB 大段。现在你以为「十个小段合成一个大段」就够了，可实际要回答的问题有三个：大段带删除，值不值得单独重写一次；先合大段还是先清小段；几个小段合起来已经超过目标尺寸，能否只合其中一部分。

这三个问题不能靠一个「固定合并十段」的规则解决。TieredMergePolicy 把段大小先变成候选层级，把候选删文档数折算成可回收容量，再用合并代价挑选一个尺寸尽量均衡、值得付出重写成本的组合。分层的含义在于**怎样看待候选集合、怎样设合并预算和怎样约束结果大小**，而不是把目录树切成互不跨越的抽屉。本页沿着 OpenSearch 的配置入口和 Lucene 选段调用走，区分正常合并、强制合并、只清删除三种需求；线程并发和文件落地分别留到后两页。

## 一句话职责

`TieredMergePolicy` 在普通合并触发时从不可变段中挑出值得重写的组合，以大小、可回收删除和分层预算约束段数量与写放大；`TieredMergePolicyProvider` 把这个算法装配进 OpenSearch，`OpenSearchTieredMergePolicy` 则把**强制合并**从普通尺寸约束中分流出去，而不是另造一套分层算法。

## 机制是什么

### 先收束长尾，再允许大段存在

写入产生的段很多小且大小不稳定。策略用 `floor_segment` 给它们设一个选择时的体量下限：小于阈值的段不再按实际字节差细分，避免所有小段挤成独立候选。这样，两个 100 KB 段与一个 8 MB 段的差异没有字面上那么大；一个已经达到几十兆的段，则不应该常被拿来陪小段重新翻转。源码的 selector 注释把 floor 与 per-tier 放在一起说明的是**同层允许的非满尺寸段数**，并没有要求这段必须排在其他层之前才能被选中。

另有两种不同的容量含义。`max_merge_at_once` 限制一次普通合并的**段成员数**，`max_merged_segment` 限制合成后的**估算尺寸**，`segments_per_tier` 提供大小档位的**保留数量**。真实段小且数量多时，一次合并更受成员数控制；接近容量上限时，再添一个成员就会触碰尺寸条件。所以调高段数上限不必允许无限大的单次输出，调低输出上限也不必强制每次只合一个同层段。

### 估算容量和挑代价不是同一件事

对一段候选，删文档数不能当成「合并后仍占这么多盘」。源码类注释明确说估算基本容量时要补偿删除比例。因此，一个 1 GB、仅一半文档存活的段，会比同队列的无删除段更便宜；具有实际恢复价值的高删除段也有机会进入值得处理的组合。`deletes_pct_allowed` 则处理另一个问题：允许整个索引内留下多少比例的死文档而不急于清理。它不是「单段一旦越过这个百分比就必须立刻合并」的绝对阈值。

候选偏移和实际重写都使用近似估计。Lucene 的选段逻辑按删文档折算容量、估计结果尺寸和衡量候选代价；文件系统压缩、压缩后块边界和实际删除标记均可能在细节上让落地尺寸与简单相加不同。把估算当预检可以避免明知无益的重写，但它不保证产出逐字节等于预算。

### 代价衡量平衡，而预算决定要不要动手

选段以代价最小的组合为方向。偏斜看最大成员与最小成员的体量关系，回收量看删文档占总体重多大一块，总量看这次要做多少工作。若一个组合 OOM 风险不是主要问题，跨档相差过大却回收极少的文档，反而不如用几个接近的段换掉更多小文件。高删除段有利，但不会「删除比例高就把所有大小约束失效」；结果大小与删除清空收益同时影响决策。

注意源码中的 `reclaim_deletes_weight` 仍然可读且 **被标为 `Property.Deprecated`**，默认 `DEFAULT_RECLAIM_DELETES_WEIGHT` 是 2；设置描述见到该键是可调不假，但原文也标出弃用。它不是新 API 的诀窍，也不能仅因字段留着就推定当前 Lucene 的代价函数必须具名使用这个权重。本页把删除价值写成算法契约，不会把每条代码的系数凭空补全。

### 什么时候必须退休大段

一个索引只有七八个小段，其中几个大段从没被合并过，用户查的是更少的 reader。若预算按全索引总段数硬计算，可能永远要求反复小段合并来凑数。分层预算避免这种退化：历史大段可以继续占着自己的层级位置，后台只处理拥塞和回收有收益的层。反过来，若一个分片真的累积超过普通策略可容纳的目标尺寸，5 GB 的默认普通上限会限制继续放大，此时需要看层级实际分布、变更上限或选择低峰做过整段整理，而不是断言「段越少就一定对新写更快」。

## 数据结构长什么样

### Provider 持有容器，Lucene 持有算法状态

```text
TieredMergePolicyProvider
  tieredMergePolicy : OpenSearchTieredMergePolicy
    regularMergePolicy : TieredMergePolicy   // 源自父类 in
    forcedMergePolicy  : TieredMergePolicy   // 输出尺寸无上限
  logger, mergesEnabled
  defaultMaxMergeAtOnce : int                 // 普通合并成员数的回退值

Lucene findMerges 的输入
  segments     : 当前待观察段及其删除/估算体量
  mergingSegments : 已交给执行侧、不能重复挑选的段
  maxMerges    : 可同时执行的合并连接受限
输出
  MergeSpecification : OneMerge 的集合，而非已写入的段

OneMerge 的语义
  成员：一组待读旧段；非成员上的删除也可能随重写被筛掉
  结果：尚未提交的优化现场、待提交段与现场清理对象
```

这里最有价值的边界是「输出是合并建议」。Provider 中的 `mergesEnabled` 是 OpenSearch 包装开关；而 Lucene 策略本身只根据输入算选段。两者不该画成同一个图里「勾选就立即在盘上生成段」的步骤。`mergeFactor`/`minMergeSize` 等数字属于 LogByteSize 分支，不应挪到 Tiered 配置树里。

### 从候选窗口到建议对象，谁持有什么

候选体量不是 `SegmentCommitInfo` 必须永久新增的一个字段。它是在策略计算期间和一组段一起临时维护 apportioned bytes（分配推断体量），供偏斜、最小大小和候选选择重复使用；离开这次算法输入后，段自己仍有真实大小、文档数和 delCount。输出 `MergeSpecification` 的核心是一组 `OneMerge`：每个对象记录要重写的成员和后续计划，实际结果只有在执行侧完成后才有最终文件。读者看到建议列表就以为旧段已被揽走，是现代码与数据层最容易混合的地方。

| 对象／观察量 | 谁改变它 | 是否已反映磁盘动作 |
|---|---|---|
| 原始 `SegmentCommitInfo` 与实时 delCount | 写入、更新、删除和被接受的优化结果 | 是，原始事实而非折算因子 |
| 候选体量、删除折算和成本累计 | 本次策略计算，同一批输入可得同一决策 | 否，只是估算工作视图 |
| `MergeSpecification` 与待执行 `OneMerge` | 选段后由 `findMerges` 返回 | 尚未写出，也不保证所有候选立刻运行 |
| 清理删除的候选 | `findForcedDeletesMerges` 按阈值返回建议 | 阈值只筛机会，不等于筛中即输出 |
| 最终新段和存活文档数 | 合并读写、过滤和提交协议 | 确认产出后才是旧磁盘结构的替代物 |

这个数据结构边界也解释了为什么一个字段既能影响选段又能影响索引容忍度，却不负责改变数据内容：把预算和原始计数分开保存，选定一个可执行组合时就不必修改业务段；后台重写失败也不会在未扫描的段上留下假删除结果。表中的估算与真实事实分开，而不是对磁盘另外保存一份全局可调注册表。

### 配置对象的对应关系

| OpenSearch 设置 | 默认值／下界 | 对选择的影响 | 装配细节 |
|---|---|---|---|
| `index.merge.policy.floor_segment` | 16 MB | 小段在分层选择时按该大小取整 | 通过 `setFloorSegmentMB` 在 MB 口径下转发，同时配置 regular 和 forced |
| `index.merge.policy.segments_per_tier` | 10.0／≥2.0 | 每档可容纳的段数，越小越倾向归并 | 路由到 `setSegmentsPerTier`，两个实例都同步 |
| `index.merge.policy.max_merge_at_once` | 30／≥2 | 正常合并一次最多取多少成员 | 有集群回退值的动态入口，不是所有场景固定 30 |
| `index.merge.policy.max_merged_segment` | 5 GB | 普通合并产物的估算上限 | 只更新 regular；forced 保持无穷，不能只读这个 getter 推理 |
| `index.merge.policy.deletes_pct_allowed` | 20.0／5–50 | 索引内删除容忍度 | 按整体索引考虑，不是逐段触发比例 |
| `index.merge.policy.expunge_deletes_allowed` | 10.0／≥0 | force merge 清理删除时，单段回收阈值 | `setForceMergeDeletesPctAllowed` 两实例均更新 |
| `index.compound_format` | Lucene `DEFAULT_NO_CFS_RATIO` | 输出大小达到条件时是否写 CFS | Provider 通过 `parseNoCFSRatio` 解析开关或 [0,1] 数字 |

下图按类注释的提出顺序说明分层：取整降低小段差异、删除折算区分工作量、低频大段保留，再通过有限窗口控制输出。不是固定版式中的标准算法伪代码。

<figure class="wiki-viz" data-viz="os-tiered-layers-tree" data-kind="tree-ops" data-title="Tiered 分层：小段取整、带删除段与大段怎样进入选段"></figure>

## 怎么实现的

### 01｜从段体量得到候选层级

在 OpenSearch 子树中，完整的 `findMerges` 算法来自 Lucene 的 `TieredMergePolicy`，不是本仓 `TieredMergePolicyProvider` 重写的。读本体时把文件里的两个 `TieredMergePolicy` 和 provider 文件区分开：provider 的职责是把字节配置、默认值、动态更新对接到嵌套对象；Lucene 才决定在段达到多少规模后为它们设置候选大小档位。OpenSearch 注释所说「大约等大」「不级联合并」是选段目标的来源，不能把旧文档里的默认数字当当前值。

对很小的普通段，实际大小会先被提升到 floor；候选的体量因此不再是文件字节字面大小，而是加权后的选择体量。大段不会被「向上归到某个 32 GB 层」这种构造取代。层更像大小段的预算档，算法可以跨档扫描但避免无价值地过度制造更大输出。因此，图中四条带是例子，不是源码创建的四把户桶，也不是精确严格的互斥边界。

### 02｜用删除折算有效容量

同一段的删文档数是重写收益的一部分，不是永久存在磁盘上的段隐藏垃圾的全部。Lucene 对候选容量依据 `delCount / docCount` 补偿；文档能被删掉的前提是可回收，软删除或保留条件还要经过整条 merge policy 链才决定是否可见、何时淘汰。OpenSearch `TieredMergePolicyProvider` 本身不负责执行保留查询。选段只看闾缩估算，不能借本页的删除抵扣证明「旧版文档一定能清掉」。

这里的删除是真实删除标记。`deletes_pct_allowed` 是策略容忍的删除阈值，另外 `expunge_deletes_allowed` 是显式清理请求的过滤门限，两条路径不能混写为「都是 20% 或都是 10%」。当开发者把删除上限从 50 调到 5，会比较激进的清理，提高磁盘利用率，也消耗更多后台重写机会。

### 03｜预算推算偏向少量、较大段的布局

类注释对流程径给出名字：先确定索引允许的段预算，然后用大小及删除折算后的结构挑候选。预算把总段数放进对数上界，并结合每层允许个数与低删除比例的修正；它不是只除以一个固定值。预算估算中，每层允许个数的候选值还涉及 `maxMergeAtOnce`，所以成员数上限并非与预算无关。只把两个字段单独看成「十段以上就合」无法解释为何某些大分片超过十条是常态。

这个区分的实践意义是：预算计算的目标不是让每条 running merge 都挤成一致的结果，而是当普通索引的段布局不理想时仍留有决策空间。大段数目可超过 10，小段长尾却不应被堆积无限；总数不同不代表政策失效，只有结合各级带和 `max_merged_segment` 才能判断段是否真的滞留。

<figure class="wiki-viz" data-viz="os-tiered-budget-map" data-kind="matrix-grid" data-title="Tiered 分层矩阵：段体量、删除折算与合并预算的相对位置"></figure>

### 04｜把最大成员数当成窗口，而非硬桶容量

普通合并最多一次处理 `max_merge_at_once` 个成员，这个上限独立于段大小。选出的一段窗口先要能把尾端尺寸控制在预算内：此窗口的容量是能剩下多少的删除估计，而不仅是 segment bytes 相加。大小相关策略原注还提到，输入结束后会用 `max_merge_at_once` 与超线情况判断该段是否需要进一步合并。不要把这个检查误读成一次 `findMerges` 只会遍历一个固定窗口。

若需要合的对象不多，成员数可能低于上限；若大小很接近又到了容量交点，算法会优先把满足需要的段合在一起，而不是机械补满。源码还说明普通合并不追求一次级联解决所有层，连夜追完每个大档会增加总写放大。因此某个单次结果达到 `max_merged_segment` 后，并不保证工具会在同一次调用把它再与已经产生的大段级联。

### 05｜回收删除使代价函数偏向有收益的重写

Lucene 比较候选方案时，数据结构会累计重写量、删文档与可回收集聚合；若只比较段数，把一个保留度极高的大段和一个小段强捏到一组，它可能只减少一个文件便付出大段写字节。带删除的新候选一方面可能减重，另一方面合完后能够更省盘，因此有理由尽管大小略偏斜也在低密度大段上取得回报。反过来，如果删除太少，跨大档合并的额外成本就可能不值得。

OpenSearch 的配置层把这些基础参数暴露给动态 update；权重设置带 deprecated 标记，官方兼容入口存在不等于可以假定代价算法仍直接用这个系数。观察「为什么这段没被选」应回到输入段的估算 deletion、输入窗口、预算以及候选代价，而不是把默認回收设置当唯一理由。这一区别可以避免把图上的示例分数说成 Lucene 源码固定分值。

### 06｜按预计结果容量防止无止境放大

较大的结果受到 `max_merged_segment` 的估算约束。这个设置是一个估算目标，OpenSearch 文件留随带 Lucene 选择逻辑乘上 delete 折算，文档原注也直说「approximate」；不能用来承诺输出文件大小小于精确的 5 GB 壁障。单次合并若还有一部分可回收的删文档，它可能仍为清理一个低有效容量大段付出单独工作，而不是仅给完全没有删除的整段做美容重写。

若大分片很多 GB、又都有许多目标段，默认 5 GB 上限会让它维持多个段，这是设计换取单次重写可受控的结果。`indices.segments` 类观测看到大段数量超过普通理论值时，第一步是查部署设置和实际段估算，不是凭数字断言策略失效。已经选定的小组合最终落地多大，还受到倒排、向量、压缩与各类数据格式细节影响。

### 07｜一个有限视图避开正在参与合并的成员

`findMerges` 不是把 IndexWriter 全部段直接交出去。当前已经并发的合并持有成员，这些成员由选段输入另外标出；再选它们会导致两个执行线程竞争重写同一批文件。OpenSearch 包装链可能先抠出待移交或不再需要的字段/策略输入，但「不重复选择」始终属于执行协议。一次返回的 `MergeSpecification` 通常能让 IndexWriter 安排若干合并，然而并发还取决于槽位、scheduler 等设施，不是一次挑出几个就同时运行几个。

剔除合并中成员的可见效果是短期少选一部分，而不是段计数已经降下来。观察 pending、running 与 completed 的差异，也解释了运维为何在高峰看到鼓形积压：待写内容不断出现、有人在维护旧段时，策略的挑选范围与预算会有动态状态。阶段分开很多噪声，判断瓶颈时不能一面把淘汰中的段计作已完成，一面估算下一次预算。

### 08｜动态改参的入口比图表更重要

`TieredMergePolicyProvider` 的设置都是索引动态项。把它写进 `IndexSettings` 的更新钩子，除了直接 `setSegmentsPerTier`、`setFloorSegmentSetting`，还需处理 `max_merge_at_once` 的回退：`setDefaultMaxMergesAtOnce` 一方面更新 `defaultMaxMergeAtOnce`，另一方面仅在索引未显式提供该键时把算法改成默认；普通更新则视索引配置是否存在，在回退值与显式覆盖之间选择。由此，删掉覆盖后的值不是长度不可知，而是集群有新默认值。

`OpenSearchTieredMergePolicy` 则通过 filter 覆写两个入口。普通 `findMerges` 和 `findFullFlushMerges` 等由继承方式透传；`findForcedMerges` 走 `forcedMergePolicy`，只清删除的 `findForcedDeletesMerges` 又走 `regularMergePolicy`。构造时 forced 的 `maxMergedSegmentMB` 被设为 `POSITIVE_INFINITY`，所以 `setMaxMergedSegmentMB` 只转给普通实例。常规的 floor、个数、每层容量与删除容忍量则同时发给两个实例。这是有意做业务语义分流，不是两个字段遗留漏同步。

### 09｜层间选择与写放大只有定性曲线，不承诺精确公式

在同一批新写段下，降低每层预算通常更频繁吸收较小的结果，把更多字节向后重写；大段阈值有效拦下低收益合并以后，过小阈值却可造成反复把接近一档的段编成新段。查看下图举出增加每层预算的示意曲线，主要读不同布局的代价趋势，而不把样本点当作实际运行数据。实际轨迹还包含文档合并寿命、段来源、删除比例，以及 `IndexWriter` 允许并发进行的合并数；本仓没有由 `setSegmentsPerTier` 直接算出单一写放大系数的公开方法。

<figure class="wiki-viz" data-viz="os-tiered-amplification-curve" data-kind="curve-plot" data-title="分层策略的示意曲线：侧重写放大、分段体量与删除回收三者的代价"></figure>

### 10｜强制合并能跨尺寸，不意味着清删除有同一路径

`InternalEngine.forceMerge` 接收最大段数和是否清洗。经 OpenSearch 的策略包装后，普通结果上限被绕过，用户可以让多个大段合为一个。如果要求只清删，则 `findForcedDeletesMerges` 仅按强制清删阈值筛选，不会因为「强制」就失去普通尺寸解释。OpenSearch 注释特意把两种 forced 行为与 LUCENE-7976 关联，读 wrapper 的 `forcedMergePolicy`、`regularMergePolicy` 就能确认。强制操作还涉及优化锁、排空与请求等待，这些协同属于策略调用以外的流程。

## 一次操作里数据怎么变

先取一次**正常合并的抽象请求**。设允许普通一次合四段、结果估算上限较大，已有十个可考量的小段，其中带删除的段未在别处并发合并。数字只为说明交汇点，不是源默认值。

| 时点 | 决策者与动作 | 段视图／结果 |
|---|---|---|
| T0 刷新结束 | 新产生若干物理文档都在小段，可能已被标记删除的文档也在其中 | 有多条段，删除标记在原处；不因本页策略调用而自动消失 |
| T1 收到调用 | `findMerges` 检查候选集合，将并发合并中的成员排除 | 全量段分布不变，候选视图可能更小 |
| T2 大小视图形成 | 小于 floor 的短段按层取整，删除段落折算容量；普通大段不能因体量归并忽略估计 | 算出来的成本可折减，实际文档和磁盘段未改写 |
| T3 预算 / 窗口比较 | 比较偏斜、估计总写量、可回收删文档与输出容量 | 选出不超过四段的一个 `OneMerge`；合并在其他槽位可行之前尚不保证执行 |
| T4 返回建议 | 给 IndexWriter 一个或多个候选，scheduler 管理是否需要等待 | 段仍是旧段；被选成员随后与实际运行协议绑定 |
| T5 执行结束 | 输出满足删除与原策略条件的新段，旧段退出可恢复的搜索集 | 新段保留尚未被清掉的文档；目标组合完成，其他候选层次还可能触发工作 |

这里的「预算」不是一次性给段划为永久存储区。T2/T3 重算影响的是同一个候选集合；T4 选出之后是否改 refreshed reader、何时写提交点，与下一次是否运行又是独立门。强制合并不是将 unlimited 插入 `setMaxMergedSegmentMB` 的返回值：它从另一个分支进入 `findForcedMerges`。只删需另看单个有效删除比例，没有被选中的段可原样留在搜索集。

取另一个简单样本，只看一次整理中的三个观察，不做真实磁盘演练。段甲为 80 单位逻辑体量、一半文档删掉；段乙为 60 单位、无删除；段丙为 250 单位且濒临最大普通结果约束。按删除贡献估容量，甲可能折到约 40 单位，这次成员估算约一百；结果容量限制让丙更适合留在候选台上，而非以无删除的整段重写压到乙上凑大组合。当调度器先接走甲、乙到另一个正在跑的组合时，下次调用只看丙与新增段，同样预算却得出不同选择。这三个观察分别验证折算、候选窗口与排除在途成员，不是对任何一次实际索引的精确预测。

## 关键取舍

**同层友好，换溢出与抖动之间的缓冲。** 允许一次合较多相近小段能减少中小段数量，又不用让旧大段卷入每次重写；代价是长尾可能延续几轮、删除标记在大段中比在小段中更难立即消散。应当靠限制单次输出和选择实际收益来判断何时加大合并，而不是追求每层恰好十个。

**预算是软目标，执行窗口是硬约束。** 结果估算、预算与合并成员数都会改变选段结果，但产出大小与压缩后块边界不是同一件事；一个预算合算的组合也可能受当前槽位限制而稍后启动。硬看一次 5 GB 不是正确读法，「绝对不创新段」也不是正确要求。

**普通与强制共享算法，分开结果规则。** `OpenSearchTieredMergePolicy` 用两个实例控制尺寸，而不是建立两个不相关的系统。维护动态设置时不得不逐项转发且保持 forced 的例外，换取普通在线合并不制造不可控大段，而低峰整理仍能制出一个巨大段。

**优化写放大不意味着确保查询永远快。** 大分片受默认上限和旧段保留影响，查询可扫到较多 reader。在不同覆盖维度上，最好的响应是把可调策略、观测和低峰强制整理一起考虑；仅调每次合并数量可能无法搬迁已经饱和的大段。

## 边界与常见误解

- **「分层」不是硬桶，也不把任何段四舍五入到最近 2 的幂。** floor 是选择体量的取整下限，不是互斥文件分类；大的段还会因删除折算进入候选，图上的四带只帮助读定性关系。
- **同层超过十段不会立刻且只有十段被合。** 十是 `DEFAULT_SEGMENTS_PER_TIER`，预算依赖总体段数、每层量和其他参数；普通一次最多 30 段也不保证达到 30 才启动。改配置后要重算实际输入。
- **5 GB 是普通结果的估算限制。** 不把它写成单段真实字节上限，更不限制强制全并；对只清删路径继续走 regular，也不因调用名带 force merge 就一律无限。
- **准备折算不证明实际已回收软删除。** 保留查询和后续剪裁由另一包装层决定；选段手中有多少灰文档，与最终新段有多少文档是不同问题。硬删除与软删除不属于单一百分比。
- **`max_merge_at_once` 有集群回退不是 UI 写法。** 源码 `updateMaxMergesAtOnce` 在索引无覆盖时调用回退，否则读取显式值。只查 `TieredMergePolicyProvider` 里一个整数无法看到索引级约定的全部。
- **功能状态不是段状态。** `findMerges` 的结果是建议，下线 reader 和磁盘提交由执行侧决定。只有合并后搜到新正文，不代表这个策略类已经独立保证所有索引持久化。

## 源码落点

| 文件 | 符号 | 读什么 |
|---|---|---|
| `server/src/main/java/org/opensearch/index/TieredMergePolicyProvider.java` | `TieredMergePolicyProvider` / `DEFAULT_MAX_MERGED_SEGMENT` | 当前 16 MB、30、10、5 GB 等默认，动态转发、回退方案 |
| `server/src/main/java/org/opensearch/index/OpenSearchTieredMergePolicy.java` | `setMaxMergedSegmentMB` / `findForcedDeletesMerges` | 强制不限尺寸与清理删除走不同实例 |
| `server/src/main/java/org/opensearch/index/IndexSettings.java` | `setDefaultMaxMergesAtOnce` / `updateMaxMergesAtOnce` | 默认值更新与显式覆盖恢复 |
| `server/src/main/java/org/opensearch/index/engine/InternalEngine.java` | `forceMerge` | 排他优化入口与普通后台合并的界线 |

Lucene 选段本体位于依赖包 `org.apache.lucene.index.TieredMergePolicy`，并不是本仓这个 provider 的源码。实际选择遍历可以对照 Lucene 版本阅读 `findMerges`；迁移版本后先验证预算、cost 和设置兼容再沿用示例参数。

## 参考

- [OpenSearch `TieredMergePolicyProvider`](https://github.com/opensearch-project/OpenSearch/blob/main/server/src/main/java/org/opensearch/index/TieredMergePolicyProvider.java)：类头说明选择流程，构造器给出本地默认。
- [Lucene 的 `TieredMergePolicy`](https://lucene.apache.org/core/core/org/apache/lucene/index/TieredMergePolicy.html)：本体选择参数、方法说明与版本语义。
- [OpenSearch 索引设置](https://docs.opensearch.org/latest/install-and-configure/configuring-opensearch/index-settings/)：分层参数的解释和动态更新使用边界。

## 与主核 / AI 的关系

主核数据库的 compaction 也会把个小历史段归并，同时考虑盘空间及读路径开销。本页最值得借鉴的是把 **成本预测、分层预算、结果上限、执行槽位** 分开定义：若所有含义混成一个因子，模块能合并却不能解释为何整体变慢。对 AI 维护系统，查询分段统计和每次选段日志比凭空调数字有用；能说清哪个候选因删除折算被选、哪个因预算未动，才能让自动调参有凭据。
