---
project: qdrant
feature: facet-payload-value-counts
title: Facet 聚合：字段值计数、过采与精确模式
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/collection/facet.rs
    symbols: [FACET_OVERSAMPLE_FACTOR, FACET_MIN_OVERSAMPLE, facet, facet_internal]
  - path: lib/storage/src/content_manager/toc/point_ops_internal.rs
    symbols: [facet_internal, peer_limit]
  - path: lib/collection/src/shards/local_shard/facet.rs
    symbols: [approx_facet, exact_facet, unique_values]
  - path: lib/collection/src/shards/local_shard/shard_ops.rs
    symbols: [facet, check_read_rate_limiter]
  - path: lib/collection/src/shards/remote_shard.rs
    symbols: [facet, FacetCountsInternal]
  - path: lib/segment/src/data_types/facets.rs
    symbols: [FacetParams, FacetResponse, top_hits, FacetValue]
  - path: lib/segment/src/segment/read_view/facet.rs
    symbols: [default_sample_target, approximate_facet, sampled_approximate_facet, full_approximate_facet, collect_candidate_values, facet_values]
  - path: lib/segment/src/segment/entry.rs
    symbols: [facet, unique_values]
  - path: lib/collection/src/shards/replica_set/read_ops.rs
    symbols: [facet, execute_and_resolve_read_operation]
  - path: lib/shard/src/facet.rs
    symbols: [FacetRequestInternal, default_exact]
---

# Facet：一次读出字段的分布，而不是带走一批点

## 先讲个场景

运营要回答“售后工单集中在哪几个渠道”，并不需要具体工单正文，也不需要按标题的语义找相似问题。如果逐个渠道调用 Scroll 再数记录，就得先猜有哪些渠道，对每个取值发过滤查询，还得另查筛过以后还漏了哪些渠道。若先搜出前一百条工单再看它们带哪个渠道，样本是否均衡又由向量相似度决定，不能代表全库分布，这也不会告诉你清单之外还有多少候选。Facet 正是面向这一问题的读取接口：给字段路径和可选过滤，取得 **`(值, 点数)`** 的列表。按一个真实的知识库场景看，管理员想查有多少份文档来自同一来源、停留在同一版本，而并不想查哪些文档语义相似。这里统计的是点记录，不是数组槽位，也不是文档里一个词出现的次数。下文讨论的是这个读取操作，不是建索引、搜索界面上的筛选器控件，或面向所有客户端的一种默认返回。

## 一句话职责

`Collection::facet` 把按 payload 字段取分布的任务交给分片，收集候选值及其点数，合并同值再按计数取前 `limit` 项。`exact: true` 枚举候选值并逐值精确计数；`exact: false` 是默认模式，省掉一部分工作，却不承诺精确。近似路径有**集合入口的预展开**，也有**段内抽样和计数**，它们是两个不同层次；不能理解为“CPU 估一个上下界直接返回”。

## 机制是什么

### 分布读出来，点不会被召回

请求以 `key` 指定 `JsonPath`，可加 `filter` 限制参与统计的点。它没有向量查询字段，也不需要查询向量来给候选值排程。每个命中只有值与计数，`FacetResponse.hits` 不是查询得分榜。输入的 `limit` 是分支数量上限，不是扫描条数；扫描可能横跨很多个段和许多内部点。它在对外的 REST 接口里是 `FacetRequest` 的操作之一，返回模型在 `lib/api/src/rest/schema.rs` 写作 `FacetValueHit`、`FacetResponse`；内部模型和对外类型不能混为一个结构。

### 先扩大分支预算，再在全局收回

近似请求在入口记录原始名额 `response_limit`，只沿近似分支把它变成 `limit * 4` 与一百二十八中的较大者。单个分片拿这更大的名额找自己的热门值，所有分片返回后，入口合并再截回原来的值。内部节点重入 `facet_internal`，不再乘四。精确分支跳过这次放大，但分片仍可各自截取一份热门前缀；这不影响精确性，因为保证的是可见点的单次计数，不是精确模式的最终某分支一定落在每片能看见的前缀里。

### 近似模式有两个独立的不精确步骤

第一处位于协调边界：远端每片只回一个有限热榜，有的值在全局会靠前，却可能在各片自己的热榜之外。第二处位于段内：面对高基数索引，`sampled_approximate_facet` 先采候选值，再数这些值的全部合格点；候选不被抽到就不会报告。它并不会给每个计数做概率扩容或给出误差界。扩大入口名额可缓解分片间截断，却不保证消除段内候选漏选。

### 计数按可见点，不按物理索引存在性

段内计数有多条实现路线：读索引的计数、遍历过滤结果再分桶、遍历各值的倒排再核实点。`visit_facet_iter` 用 `dedup` 和可见点边界去掉候选中的重复、延迟到不可见的位置，再用 `probe.check` 检查用户过滤。复杂用户条件与“同字段等于该值”的组合，由专门的过滤路径解决；某一值最大的单段原始计数并不自动是最终贡献。跨段及入口的结果是求和，不能不经检查地把同一已删或作废位置算两次。

## 数据结构长什么样

`FacetParams` 字段是 `key: JsonPath`、`limit: usize`、`filter: Option<Filter>`、`exact: bool`，`DEFAULT_LIMIT = 10`，`DEFAULT_EXACT = false`；`limit` 声明了下界一，`exact` 是默认关闭的标志。传入的原始请求可以有 `shard_key`，这是 API 的选择器，不是 `FacetParams` 的统计字段。集合层临时改变的是已解析参数的 `limit`，原值另由 `response_limit` 参数携带。两个整数一个控制取多少候选，一个控制发回多少分支，这正是三次改名额时不能混淆的数据。

`FacetValue` 在 segment 侧是 `Keyword(String)`、`Int(IntPayloadType)`、`Uuid(UuidIntType)`、`Bool(bool)` 的枚举。值本身就参与 `HashMap<FacetValue, usize>` 的键，计数是独立字段；`FacetHit<T>` 持有 `value` 与 `count`，旧类型 `FacetValueHit` 是 `FacetHit<FacetValue>` 的别名。这里的 `Uuid` 内部类型不能直接等同于对外 JSON 中的普通字符串：REST 侧的 `FacetValue` 是未标记的 `String`、`Integer`、`Bool` 三种变体，由转换边界负责适配。

`FacetResponse` 只有 `hits: Vec<FacetValueHit>`，默认响应为空列表。没有为每次结果附上扫描点数、成功证明或误差范围。`FacetHit` 排序先比 `count` 降序，计数相同时按值升序；`top_hits` 借助 `k_largest` 从计数映射挑热门前缀。假定输出有两个热门分支时，只从某一片取回相反顺序的两个值并不能验证它们的全局排序。分片结果借 `FuturesUnordered` 收集，汇入同一个 `HashMap`；一个分片失败便停止以成功的局部结果冒充完整响应。

索引侧以不同精确类型各自管理值及其点映射，先按值的种类解释记录，再处理这些记录对应的点。字符串键进入关键字目录，整数键按数值保存，布尔字段只有两个可能取值，标识符以专门类型记录；同值的副本归在一起，不等于先把它们复制成相同的输出分支。片段实现按需暴露 `unique_values` 和近似 `facet` 两类接口：前者返回 `BTreeSet<FacetValue>` 供精确枚举，先把一个过滤范围内可能看到的类型及值排成集合；后者返回 `HashMap<FacetValue, usize>` 供聚合，同时保存候选与已经统计出来的数量。前者是待查名单，后者已经是本次返回给上层的分布，不应使用同一个集合类型来表达。

这个名单不借助整块负载的复制来组成。`unique_values` 接到的是段自己的 `facet_values` 调用，内部处理过滤后点与索引值的关系，再把可以看见的取值带回上层。计数的侧接口则允许调用方只请求几个值，或者列出全部索引值；下文“候选值”并不等于请求的所有筛后点。请求体本身没有装着索引，也没有把所有候选的 postings 拷成公共结构；索引布局留在各段的实现与统计函数中。键里的类型记号、值的规范表示和点数共同描述一行结果；对外显示名称相同，不能反推它一定属于哪种统计键。某个带名称的数字字段，与同一名称下标为另一个类型的记录，不会因为键名相同就自动并成一个分支；筛选范围也可以把大部分类型排除掉。请求没有改变某个字段的数据类型，查询端也不能用强制字符串化的方式将不同值计数到一起。对外传输时，整数依旧数字，布尔的两种值仍能区分，标识符则按其接口约定编码。段里的集合负责去重和枚举，点索引的职责是保留这种去重关系下的真实可见贡献。

## 怎么实现的

### 名额翻倍只发生在集合入口

`Collection::facet` 拿到原始 `limit` 就保存为 `response_limit`。先处理零分支请求：该入口对零返回默认空响应，内部入口也有零分支检查，这和 REST 层声明最小一的门槛是不同层的处理。近似请求随后执行 `saturating_mul(FACET_OVERSAMPLE_FACTOR).max(FACET_MIN_OVERSAMPLE)`，再调用 `facet_internal`。例如原名额十先得四十，再取一百二十八；原名额五十得二百。`saturating_mul` 防乘法的回绕，却不把更大的值钳回预算上限；想得到上限需要额外截断，这里没有这种截断。所以下界足够小名额，不等于所有请求都固定只读相同的数量。

`facet_internal` 不检查 `exact` 来再次放大，它只保留 `request.limit == 0` 的短路，选择目标分片并并发调用 `shard.facet`。本地与远端分片实现同一个 trait 方法：本地走的还是已解析的 `FacetParams`，远端把 `limit` 转成 `FacetCountsInternal.limit` 的 `u64`。远端节点收到后，`TableOfContent::facet_internal` 用 `peer_limit` 承接这个已放大的值，传给 `collection.facet_internal` 两次使用相同的限额，绕开外入口。多跳路由也不会每经过一跳就再乘四。因此入口图示的上下游限额，与段内抽样上限并不共用同一个倍率。

### 分片先认请求模式，再开始计数

每个 shard 的 `facet` 先经过 `check_read_rate_limiter`，基础开销 `BASE_COST` 会因过滤条件增加 `filter_rate_cost(filter)`。调用生成读取任务时，本地 `LocalShard::facet` 根据 `request.exact` 在 `exact_facet` 和 `approx_facet` 之间选择。前者在起点的另一支，后面会分别枚举和计数；后者是理解近似模式的核心。副本集层面的 `facet` 并不在本层重写计数规则，而是经 `execute_and_resolve_read_operation` 选择处理这次读的副本.这里被分发的仍是同一个分片接口，不能仅凭类名就断言远端一定转移了部分的统计或使用另一种排名规则。

### 近似分片对所有段合并计数映射

`approx_facet` 遍历持有的段，通过阻塞运行时执行段读取，并等待读结果到超时。没有在每段各留前 N 条就直接拼榜：代码在注释中提醒，同一个值在不同段的位次可能不同。先用 `reads.reduce` 把每段返回的映射按同值加和；`process_results` 保证进入这步的读结果均成功，再把这一个已合并的映射转成命中对象，用 `k_largest(request.limit)` 取该 shard 的前缀。这里把累加放在分片内部截断之前，而不是让集合端对各段名次做投票。段异常、停止或超时仍有自己的传播路径，超时并不表示残留分片计数可当作正确近似继续发。

### 精确分支用可见集合而非段计数求和

`exact_facet` 第一步调用自己的 `unique_values`，通过各段 `unique_values` 集合合并为 `BTreeSet`。顺序只是为枚举提供确定次序，不表示全库点数按字典序排序。每个唯一值构造一个 `FieldCondition::new_match`，再把原用户过滤与这个“字段值匹配”的必要条件合并，用 `read_filtered` 在明确指定 `DeferredBehavior::VisibleOnly` 的情况下读合格点并取 `.len()`。点就算在多个段留下不同版本，在这里交的是同一次可见结果中的点数集合，不用“每段分别 count 后累加”冒充精确。枚举、逐值读取都受余下超时的约束，每个逐值计数也共享截止时刻。

精确并不等同于永久不变的定义。两次请求之间插入、删除、过滤字段迁移或更新都能让真实分布变化；如果写条件生效而视图尚未可见，也可能影响这一次的定义。精确固定的是本次逻辑可见点上“统计到的值各有多少条”的语义，不冻结跨请求集合，也不按相关性重排样本。要让两种模式精确训练或精确计费，还需要选定数据版本，不能仅把默认值改成 `true` 后忘记并发窗口。

### 段内先决定是否抽候选，再决定怎么数

`SegmentEntry::facet` 委托 `approximate_facet`，它在有可用点时从 `facet_index_for` 获取 map 索引。若字段不是所需的 map 索引，返回 `MissingMapIndexForFacet`；这不是“值个数为零”的普通空响应。默认 `default_sample_target(request)` 取 `max(request.limit * 10, 1000)`，用的是分片传来的、可能已经过采的参数。另一个下限对应单段的候选目标，不是集合入口那个一百二十八。

当唯一值比样本目标多，且没有过滤或过严过滤的预筛代价不合适时，采用 `sampled_approximate_facet`。有严格过滤且随机取点预期太贵，就否决抽样选路，用 `full_approximate_facet` 处理所有值；不能把 `full_` 前缀当成 `exact: true` 的别名。这种路径仍不包含集合入口为跨片预留的额外候选，它只是该段内不采用抽样候选。这里依据唯一值数、可见点数和过滤估计等选择路线，实际运行哪些索引步骤由这些条件共同决定。

### 采样阶段停在目标或旧值过长的序列

`collect_candidate_values` 从 `iter_random_visible()` 取内部点，有过滤时逐个 `probe.check`。命中点的多值字段会逐个尝试插入候选 `HashSet`，以前没见到的值增加不同值数量；重复出现值增加 `seen_streak`。达到 `MAX_NO_NEW_POINTS = 4096` 也会结束。它是由点流上反复不发生新值触发的停止规则，不是全库共有四千余个值；如果某点带有多值时的目标判断也放在逐个值的循环内，不能简化为固定抽取多少个点的算法。

### 计数阶段把“抽到了哪些值”变成统计范围

无用户过滤的采样路径用 `collect_candidate_values` 得到候选，再由 `get_facet_counts` 对候选直接查索引计数。若带过滤，先从满足条件的随机点流抽候选，再用 `candidate_match_filter` 拼 `MATCH ANY` 并合并原过滤，根据估计代价决定遍历过滤点分桶，还是查看候选值的 postings 并逐个过 `FilterProbe::Lazy`。候选只是选择要读哪些值，不是只统计那些随机点上出现的该值；计数阶段仍可以覆盖抽到候选后的全部合格可见点。样本点用来发现分支，不能用同一批点的频数代替该分支计数。

### 不走抽样的完整近似路线会走很多但未必全走

`full_approximate_facet` 遇到无过滤情况调用 `get_facet_counts`，走一遍已整理的索引计数；有过滤则按估计是否低于 `ITER_FILTER_INDEX_SELECTIVITY = 0.1` 的筛选阈值，选 `visit_filter_iter` 或 `visit_facet_iter`。过滤较窄时遍历筛选到的点写入计数表，过滤较宽时先生成 `RoaringBitmap` 作 `FilterProbe::Precomputed`，再逐值看 postings。选取界限依据 `full_scan_evals`，不是“读取的点实际已经超过十分之一”才切换。两种路线都要得到值对应的合格点数，不把每条内部点编号当作一个与外部点不同的结果。

### 把返回数字的边界写清楚

<figure class="wiki-viz" data-viz="qdrant-facet-mode-matrix" data-kind="matrix-grid" data-title="精确与近似 Facet：看谁决定候选范围，再看谁保证计数"></figure>

最后 `approx_facet` 合并同名投票，段内超过目标候选的不建立、分片只回热门前缀、分片计合后回入口再截止，这三项都改变用户所见。`get_facet_counts` 跳过 `count == 0`，遍历路线也跳过没有真正合格点的分支，所以不报告零计数条目；计数结果是可重复确认的数量，但取样不保证选到同一组候选。精确模式最适合必须解释每个分支计数的场景，近似适合从高基数字段快速找主要分支。若请求保留默认不选 `exact`，就不应把返回阈值再乘四称作精确候选覆盖，更不应由榜单推定稀有值不存在。一样是看到五行结果，也不能仅凭其数字较小就认为它们经过验证。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="qdrant-facet-oversample-steps" data-kind="step-machine" data-title="入口放大、扇出合并、出口截断：近似 Facet 的三段"></figure>

以下只跟踪计数，不进行任何写入。假定两片各有三条合格点，用户 `limit=2`、近似模式。索引为片一 `A:3, B:1, C:1`，片二 `A:2, D:3, E:1`。`A` 全库和是五，`D` 是三，`B`、`C`、`E` 各一。入口先把名额从二放大到一百二十八，实际仍可能只有三份不同的段结果；没法凭空把结果集补满。两片都带着一份小榜返回，入口将同名 A 的两个计数相加。先取得合并后的五条分布，再以原始的两条选出 A 五、D 三，响应里没有 B、C、E。输出是两行分支，并没有少算 A 的某些点：A 的全库五条仍参与了最终计数。

这里的“两片”只示范集合协调，不意味着每一片仅有一个段。若第一片有旧段 A 二、新刷入的段 A 一，片内 `approx_facet` 先把它们变成 A 三，再按放大后的名额选局部结果。第二片也要完成自己段的累加再回榜，所以入口接收的不是原始段计数的平铺表。若远端收到的限额已是一百二十八，远端只按这个数工作，不会再从二重新算一次四倍。源计数恰为五没有任何修正项，是因为这些段都计数到了 A 的可见点；样本阶段允许 A 根本不出现在候选里，这一步没有发生。

<figure class="wiki-viz" data-viz="qdrant-facet-shard-state" data-kind="collection-state" data-title="分片映射与已合并热榜：相同值跨片只累加一次"></figure>

若用户只给了原始空过滤并明确设 `exact=true`，入口名额不改，仍按同一查询范围枚举与回数；上例可见值集合上的计数仍是 A 五、D 三，而分布的两份来源是逐值查询，不是加两片各开列的小榜。精确分支会先让各段列出 A、B、C、D、E 的并集，再对每一项调用过滤读取。某分支的 `match` 没有碰到筛选后的点，计数就是零；粗略索引里的死条目不能自行计入返回。发生并发 upsert 时，后续查询可见的分布可能变化；正在返回的这两个数字描述各自读取时的可见点，不承担跨请求一致快照的承诺。响应交付之后统计不继续漂移，哪怕紧随其后的节点重排或采样又选到了别组候选。即使分布式读发生超时重试，也不能把两个成功部分各自交来的表多次累加当作新记录。

## 关键取舍

先算入口大榜再合问题小榜，很多时候只需传输少量键值对，若每片把上万个罕见值全部发回，网络与合并成本会涨；因此选择每片仍截取。代价是热门全局值可能在某片榜外，计数偏低，甚至用户要的第十名根本没回来。入口倍率四和下限一百二十八就是这项取舍的具体折中，不是误差界推导。高基数抽样还减少生成候选时读索引的次数，可代价是非保证缺漏，可能恰好漏掉份额不小的值。

精确路径把多个字段值的命中和读取分开完成，能绕过逐段版本叠加的误计，但逐值读可见结果可能扫描远多于一次近似计数的索引。多条并发读需要超时与读取限流，也说明它仍会占用有限计算资源。段内只读索引计数、点流分桶和倒排加过滤三条实现路线各有收益，共享同一字段索引接口不让每个实现无需理解过滤、延迟与取消。源码结构最值得保留的是：**入口掌控分支预算，分片合并前不擅自丢掉局部同值的累加，精确语义落到可见点集合**。

## 边界与常见误解

- **“近似”是近似计数值**：源码把它称为 candidate sampling 加有限分片名额，未见有系统性偏差校正或精确概率保证；小计也可能是被漏选后六个值都是准确计数。
- **少一个整数与少一整个分支是两件事**：扩大了每片限额仍可能漏值；候选集合漏掉一个值，它的全部可见点都不会进统计。两处不因相近数字恰相等而互相抵消。
- **精确默认值不是默认精确**：`exact: true` 才能走 `exact_facet`，`limit=0` 在集合入口返回空；正向 limit 由接口约束。精确不表示对以后写入保持同样计数。
- **不支持所有元数据形状**：slice/range 问“该字段是否落在某个数值区间”不是这个接口的 `key` 统计；Float 没有出现在 `FacetValue` 变体。相同字符串与相同整数不是同一个枚举值。不能仅因为两者都可序列化就把它们混为统计键。
- **不漏记录不存在于近似保证**：统计单位是可见点；带多个取值只多一个分支，不把值之间共用的父点当作重复记录。采样到已有键而停止的旧值连击不等于达到样本目标，两计数应分别看。

## 源码落点

入口实现及两个常量在 `lib/collection/src/collection/facet.rs`，分布映射、排序与 `top_hits` 在 `lib/segment/src/data_types/facets.rs`。分片路线见 `lib/collection/src/shards/local_shard/shard_ops.rs` 和同目录 `facet.rs`；`lib/storage/src/content_manager/toc/point_ops_internal.rs` 的 `peer_limit` 区分的是入口节点与内部节点。**读代码时先找到那次乘四再向里看**；不要把 `lib/segment/src/segment/read_view/facet.rs` 的倍数十当成前面的跨分片倍率，也不要漏掉 `read_entry.rs` 复用相同段内读视图的选择。REST 的 `FacetValue` 输出枚举位于 `lib/api/src/rest/schema.rs`，不是 segment 内部含 `Uuid` 的那个同名枚举。

## 参考

- [Qdrant 文档：Facet 查询](https://qdrant.tech/documentation/concepts/payload/#facet)：可用来对照 REST / gRPC 的操作入口。本页对过采是否重入、候选发现与精确计数范围的说明以源码为准。
- [Qdrant 文档：Search API](https://qdrant.tech/documentation/concepts/search/)：阅读主查询与检索选项所在的接口，不要把本页 Facet 的 `limit` 和 `filter` 当作向量召回参数；客户端版本可能不同。
- 本地源码入口 `lib/collection/src/shards/replica_set/read_ops.rs` 负责读取请求的副本与路由交接；`lib/segment/src/segment/entry.rs` 将通用调用转入可读视图。另外对照 `lib/segment/src/segment/read_only/read_entry.rs`。
- 页内三图：分片合并状态、名额步进和模式矩阵。图中的片数是示例，不是默认启动分片数；点和计数是为了看名字如何归并，不包含实测性能数字。

## 与主核 / AI 的关系

对知识库，可以根据来源、语言、类别或版本先读分布，再决定哪些值为下一轮向量检索建立的过滤条件，不需要先搜出一个有偏的样本。若界面告诉用户“共有多少文档”，应明确这个数来自精确路径；在可选控制项上要区分返回分支不足 `limit`（可能全部枚举）与少了某个分支（近似截断）。主核可以复用三层：按唯一值维护分支统计、入口与执行节点两套预算、精确语义用可见集合而非物理副本求和。对模型的应用，计数必须标记读取时点，不能把长时保留的分布视为当前词表，也不应仅凭热门分支猜测清单外没有需求。
