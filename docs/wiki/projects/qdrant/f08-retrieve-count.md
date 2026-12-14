---
project: qdrant
feature: retrieve-count
title: 点检索与计数：Retrieve 按 id 直取与 Count 的 exact 开关
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/count.rs
    symbols: [CountRequestInternal, default_exact]
  - path: lib/shard/src/retrieve/retrieve_blocking.rs
    symbols: [retrieve_blocking, retrieve_over, retrieve_raw_over]
  - path: lib/segment/src/segment/read_view/search.rs
    symbols: [retrieve, retrieve_resolved, retrieve_raw]
  - path: lib/collection/src/collection/point_ops.rs
    symbols: [count, retrieve]
  - path: lib/collection/src/shards/local_shard/shard_ops.rs
    symbols: [count, retrieve]
  - path: lib/segment/src/segment/read_view/payload.rs
    symbols: [estimate_point_count]
---

# 点检索与计数：Retrieve 按 id 直取与 Count 的 exact 开关

## 先讲个场景

你手上有一批外部主键——比如某个推荐系统上一轮召回的 200 个点 id——现在要把这些点的向量与 payload 原样取回来，或者只是想知道「集合里满足 `status == "published"` 的点一共有几个」。这两件事看起来都是「读集合」，但它们走的完全是两条路。

前者是按 id 直取：每个 id 经 id_tracker 换成内部行号，再按行号到向量文件与 payload 存储里捞数据，路径长短只和 200 这个数有关，和集合总量无关。后者是计数：如果 `exact` 开着你得把满足过滤条件的点一个个找出来数，如果 `exact` 关掉则可以从 payload 索引的基数估算里直接拿一个期望值，快得多但索引重建期间可能不准。

qdrant 把这两条读路与向量相似度搜索刻意分开：Retrieve 不做任何距离计算，Count 也不碰近邻图。理解这点很重要——新手常以为「查集合」都要走 HNSW，实际上按 id 取点和计数都绕开了索引搜索路径。这一页就从 `PointRequestInternal` 与 `CountRequestInternal` 两个请求结构出发，拆到 `retrieve_over` 的跨段版本去重、`retrieve_resolved` 的行号直取、`read_filtered` 的逐点命中，以及 `exact=false` 时 `estimate_point_count` 给出的近似值，讲清同集合为什么有三种读法、各自代价花在哪。

<figure class="wiki-viz" data-viz="qdrant-read-three-entry-matrix" data-kind="matrix-grid" data-title="Retrieve、Count 与 Search 三种读入口的路径矩阵"></figure>

## 一句话职责

Retrieve 把外部 id 列表经 `PointRequestInternal` 下发，各段用 `resolve_external_ids` 转内部行号后由 `retrieve_resolved` 按行取向量与 payload，跨段用 `point_versions` 取高版本去重；Count 把 `CountRequestInternal` 下发，`exact=true` 走 `read_filtered` 逐点收集再数长度，`exact=false` 走 `estimate_cardinality` 取 `CardinalityEstimation.exp`，两个路径都在分片 WAL 读限流之后、都不进入向量近邻搜索。

## 机制是什么

### 两条读路共用「选段—扇出—汇总」骨架

无论 Retrieve 还是 Count，Collection 层第一步都是 `select_shards`：按 `ShardSelectorInternal` 选出目标分片，然后把请求克隆成 `Arc` 扇出到每个 shard，用 `FuturesUnordered` 并发收集结果再汇总。Retrieve 的汇总是按请求 id 顺序重排记录（`request.ids.iter().filter_map(...)`），Count 的汇总是把各分片的 `count` 直接相加。这条共用骨架让「读哪些分片」对上层只判定一次。

到了 LocalShard，两条路才分开。Retrieve 经 `SegmentsSearcher::retrieve` 把工作 `spawn_blocking` 扔到阻塞线程池，最终落到 `retrieve_blocking`；Count 在 `shard_ops.rs` 的 `count` 里先看 `request.exact`，真精确就 `read_filtered` 收集点集取 `len()`，否则 `estimate_cardinality(...).map(|c| c.exp)`。

### Retrieve 的本质是行号直取加版本去重

`retrieve_blocking` 先在一段有界读锁内把段句柄快照下来（`non_appendable_then_appendable_segments`），随后释放 holder 锁再执行读取——这样长查询不会长时间占住段集合的写锁。快照顺序把不可追加段排在前面，是为了让版本比较有个确定起点。

`retrieve_over` 的核心是两张 `AHashMap`：一张 `point_version` 记每个 id 见过的最高版本，一张 `point_records` 存最终记录。对每一段先 `segment.point_versions(ids)` 批量取版本，若已有版本不低于当前段版本就直接跳过这个点，只有更高版本才放进 `newer_version_points` 交给该段的 `retrieve`。这就是「同一 id 在多个段都有副本时取最新一份」的实现——不靠扫描全集合，靠版本号比较。

### 段内 Retrieve：id 到行号再到字节

段内 `SegmentReadView::retrieve` 先 `id_tracker.resolve_external_ids` 把外部 id 切成 `resolved_ids` 与 `resolved_offsets` 两条平行数组，再交给 `retrieve_resolved`。后者按 `with_vector` 选出的向量名逐个调 `vectors_by_offsets` 取向量字节，按 `with_payload` 调 `requested_payloads` 取 payload，塞进一开始按 id 建好的空 `SegmentRecord`。没有请求向量时 `vectors` 保持 `None`，连清理都不用——这是默认不返回向量的性能来源。

<figure class="wiki-viz" data-viz="qdrant-retrieve-id-lookup-trace" data-kind="trace-path" data-title="Retrieve 经 id 映射直达目标行取点的轨迹"></figure>

### Count 的双路径：精确数点与近似估算对照

`CountRequestInternal` 只有一个业务字段 `filter`，加一个 `exact: bool`。`exact` 默认由 `default_exact()` 返回 `true`，注释明确写着「false 更快但索引进行中可能不准」。精确路径 `read_filtered` 遍历所有段的 `read_filtered(None, None, filter, ...)`，把每段命中的点 `flatten` 收进 `BTreeSet`，最后 `all_points.len()` 就是计数——这是货真价实的逐点命中集合，和过滤搜索用的同一套条件校验。近似路径调 `estimate_cardinality`，逐段 `estimate_point_count` 再 `merge_independent` 合并，拿 `exp` 作为期望值。

### 三者都不走向量相似度

Retrieve 不计算距离，Count 不取近邻，只有 Search 才经 HNSW 图或全扫描找 TopK。三者共享 id_tracker 与段句柄，但入口契约、限流成本与汇总方式都不同：Retrieve 按 id 数计费（`check_read_rate_limiter("retrieve", || request.ids.len())`），Count 按基础成本加过滤成本计费（`BASE_COST + filter_rate_cost(filter)`），Search 按搜索数计费。理解这层分离，才知道为什么「取 200 个点」不会被算成「做 200 次搜索」。

## 数据结构长什么样

### PointRequestInternal 与 CountRequestInternal

`PointRequestInternal` 装 `ids: Vec<PointIdType>`、`with_payload: Option<WithPayloadInterface>`、`with_vector: WithVector`。`with_vector` 既可以是布尔开关，也可以是向量名选择器——`retrieve_points` 这个便捷函数就构造 `WithVector::Selector(vector_names)`，只取指定名字的向量，payload 则设成 `Bool(false)`。

`CountRequestInternal` 极简：`filter: Option<Filter>` 与 `exact: bool`，用 `#[serde(default = "CountRequestInternal::default_exact")]` 让缺省值为 true。REST 与 gRPC 的 `exact` 字段各自转换过来，某些参数组合（如 `exact` 与 `max_sparse_dims`）在 API 层就被拒绝——因为一个承诺精确、一个引入近似，语义冲突。

### retrieve_over 的两张映射表

`point_version: AHashMap<PointIdType, SeqNumberType>` 与 `point_records: AHashMap<PointIdType, RecordInternal>` 是 `retrieve_over` 的全部状态。前者判版本，后者存结果。闭包里 `Entry::Occupied` 且已有版本 `>= version` 时直接 `applied += 1; continue`——这个「已见更高版本就跳过」的判断让跨段重复 id 只取最新一份。注意版本信息来自 `segment.point_versions(ids)` 的批量查询，比逐点查快得多。

### SegmentRecord 的惰性装配

`retrieve_resolved` 先一次性按 resolved_ids 建好一张 `AHashMap<id, SegmentRecord>`，每条记录只有 id 与空向量占位。随后按每个请求的向量名调 `vectors_by_offsets` 往里塞向量，再调 `requested_payloads` 往里塞 payload。`with_vector.is_enabled()` 决定 `vectors` 是 `Some(empty)` 还是 `None`——不请求向量时连空 Vec 都不分配。这种「先建壳、再按需填」的装配让多个向量名、payload 开关的组合不需要写多套分支。

### retrieve_raw 的字节副本

`retrieve_raw_over` 与 `retrieve_over` 结构几乎一样，差别只在段内调 `retrieve_raw` 返回 `SegmentRecordRaw`：向量是存储原生字节，payload 也是未解析字节。这条路径服务于分片迁移——跨节点搬点时不希望量化向量被解码再编码造成有损往返，所以直接搬字节。它同样做跨段版本去重，同样先快照段句柄。

### CardinalityEstimation 的三段区间

近似计数拿到的不是单个数，而是 `{min, exp, max}` 三段区间加 `primary_clauses`。`estimate_point_count` 在无过滤时直接返回 `available_point_count_without_deferred()` 的三段同值；有过滤时调 payload 索引的 `estimate_cardinality`，再用 `adjust_for_deferred_points` 按可用点数与总点数调整——把尚未可见的 deferred 点从估算里扣掉。Count 只取 `exp`，但同一结构在过滤规划里被用来排序条件顺序。

### 三种读入口的契约对照

把三条读路并排看，会更清楚它们为什么互不替代：

| 维度 | Retrieve | Count(exact) | Search |
|---|---|---|---|
| 请求结构 | `PointRequestInternal { ids, with_payload, with_vector }` | `CountRequestInternal { filter, exact }` | `CoreSearchRequest` 携带向量与 topk |
| 定位依据 | 外部 id 经 id_tracker 转内部行号 | 过滤条件逐点校验 | 距离度量沿 HNSW 图或全扫描 |
| 是否读向量字节 | 请求时才读 | 不读 | 必读（算距离） |
| 是否算距离 | 不算 | 不算 | 算 |
| 跨段去重 | `point_version` 取高版本 | `BTreeSet` 集合去重 | 分数合并取 TopK |
| 限流成本 | `request.ids.len()` | `BASE_COST + filter_rate_cost` | 搜索数 |

`with_vector` 是 `WithVector` 枚举：可以是 `Bool(false)` 表示完全不取，也可以是 `Selector(vector_names)` 只取指定名字的一路。这正是 f02 多路命名向量机制的直接受益者——Retrieve 只取文本向量而不取图片向量时，向量文件里只走被选中的那一槽。

<figure class="wiki-viz" data-viz="qdrant-count-filter-hits-state" data-kind="collection-state" data-title="Filter 下 Count 逐点命中的计数集合状态"></figure>

## 怎么实现的

### 第一步：Collection 选片并扇出

`Collection::retrieve` 先处理空 id 列表直接返回，然后把 `with_payload` 转成 `WithPayload`，`select_shards` 选出 `(shard, shard_key)` 对，每个分片异步调 `shard.retrieve(...)`。对带 shard_key 的记录回填 `point.shard_key`。`Collection::count` 同样 `select_shards`，每个分片调 `shard.count(Arc::clone(&request), ...)`，最后把各分片 `response.count` 累加成 `CountResult`。

### 第二步：限流与超时

LocalShard 的 `retrieve` 先 `check_read_rate_limiter("retrieve", || request.ids.len())`，成本就是请求点数；`count` 的成本是 `BASE_COST` 加可选过滤的 `filter_rate_cost`。两者都用 `timeout_or_default_search_timeout` 套一层 `tokio::time::timeout`——超时在请求级报错，不让慢读拖死工作线程。

### 第三步：Retrieve 快照段句柄

`SegmentsSearcher::retrieve` 把工作扔进 `spawn_blocking`，落到 `retrieve_blocking`。它先 `try_read_for(timeout)` 拿有界读锁，把 `non_appendable_then_appendable_segments()` 的 `get_read_arc()` 收集成 Vec 后立即释放 holder 锁——长检索期间段集合仍可增删段，读的是快照里的段句柄。

### 第四步：跨段版本去重

`retrieve_over` 对每段调 `point_versions(ids)`，把更高版本的 id 放进 `newer_version_points`，再 `segment.retrieve(...)` 取记录。`Entry::Occupied` 判断让同一 id 在新段里的旧副本被跳过。找不到版本的点在段内会报 `No version for point`，这是段内部不一致的硬错误，不是「点不存在」的正常结果。

### 第五步：段内行号直取

`SegmentReadView::retrieve` 用 `resolve_external_ids` 把 id 切成平行数组，`retrieve_resolved` 按 `with_vector` 选出的名字逐个 `vectors_by_offsets`、再 `requested_payloads`。deferred 点由 `DeferredBehavior` 决定可见性：`VisibleOnly` 隐藏水位线之后的点，`WithDeferred` 则连只有延迟变更头部的点也解析出来（用于迁移）。

### 第六步：Count 精确与近似分叉

`count` 里 `if request.exact` 为真，`read_filtered` 遍历各段 `read_filtered(None, None, filter, ...)` 收成 `BTreeSet` 再 `len()`；为假则 `estimate_cardinality` 逐段 `estimate_point_count` 后 `merge_independent`，取 `exp`。精确路径带 `DeferredBehavior::VisibleOnly`，与 Retrieve 的默认可见性一致。

### 第七步：汇总返回

Retrieve 按请求 id 顺序 `filter_map` 重排，缺的 id 直接跳过——「没找到的点不出现在结果里」是契约。Count 把各分片计数相加。两者都记 `log_request_to_collector` 与 CPU 利用率，便于慢请求诊断。

## 一次操作里数据怎么变

看一个具体例子：集合有 3 个段，点 42 在段 A（版本 7）与段 B（版本 9）各有一份，点 43 只在段 C。请求 Retrieve ids=[42,43]，with_vector=Selector(["text"])。

| 步 | 动作 | point_version | point_records | 说明 |
|---|---|---|---|---|
| 0 | 快照段句柄 | 空 | 空 | 段 A/B/C 的读句柄进 Vec |
| 1 | 段 A：point_versions([42,43]) | 42→7 | 空 | 42 有版本，43 段内无此点 |
| 2 | 段 A retrieve([42]) | 42→7 | 42→记录(v7) | 按行号取 text 向量与 payload |
| 3 | 段 B：point_versions([42]) | 42→9 | 42→记录(v7) | 9>7，42 进 newer 列表 |
| 4 | 段 B retrieve([42]) | 42→9 | 42→记录(v9) | 高版本覆盖低版本记录 |
| 5 | 段 C：point_versions([43]) | 43→1 | 42→记录(v9) | 43 版本 1 |
| 6 | 段 C retrieve([43]) | 43→1 | 42、43 两条 | 最终按 ids 顺序重排返回 |

关键点在第 3–4 步：版本比较发生在取记录之前，旧副本连字节都不读就被跳过。这就是为什么多段集合里取点不会返回重复记录，也不会取到旧值。

再看 Count 的例子：同一集合请求 filter=`status=published`，exact=true。各段 `read_filtered` 分别命中 `{42}`、`{42}`、`{43}`，`flatten` 进 `BTreeSet` 后自动去重，最终 `len()=2`。注意 Count 的去重靠 `BTreeSet` 的集合语义，Retrieve 的去重靠版本比较——两者解决的是同一个「跨段重复」问题，用的是不同手段。若改成 exact=false，`estimate_point_count` 从 payload 索引取基数区间，把三段的 `exp` 合并，可能是 2 也可能在索引重建时给个偏差值——这就是开关的代价。

在这两个数点的例子里，还有一处值得留意：`read_filtered` 收进 `BTreeSet` 的点集与过滤搜索命中的点集是同一批——Count 复用了过滤条件校验，却不调用 `RawScorer`，也不维护候选集。换句话说「哪些点满足 status=published」这个答案被 Retrieve、Count、Search 三者共用，但拿这个答案做什么，三条路各不相同：Retrieve 不用它（按 id 直取），Count 数它，Search 用它过滤候选。这样条件语义只需在一处实现，三种读路不会各自漂移。

如果把 `with_payload` 与 `with_vector` 两个开关也纳入这次操作看，差异更明显。请求里 `with_vector=Selector(["text"])` 意味着只有 text 这一路向量被读回，图片向量虽然在同一个点里存着却根本不碰向量文件里那一槽——这正是多路命名向量「按名分槽」带来的红利。若换成 `with_vector=Bool(false)`，`retrieve_resolved` 连 `SegmentRecord.vectors` 都不分配，`vectors_by_offsets` 一次都不会调用；只有 payload 被按行取出。反过来若要把点整体搬到另一个分片，就走 `retrieve_raw_blocking`：同样这三段、同样的版本去重，但取回的是 `SegmentRecordRaw` 的原生字节，向量不做解码再编码，避免量化向量在搬运中损失精度。三种取法共享同一套行号定位与版本比较，只在「取回来后交出什么形态」这一点上分叉。

从时序上看，整个 Retrieve 操作里真正持有段集合写锁的时间只有收集句柄那几微秒：拿到 `get_read_arc()` 的快照后锁立即释放，后面三段的行号解析、向量读取、payload 读取都在各自段句柄的内部锁下并发进行。Count 的精确路径同理——先收集段句柄，再让每段各自 `read_filtered`。这就是「读路径可扩展」的关键：汇总线程不成为瓶颈，慢段只拖住自己那一路，最终由 `FuturesUnordered` 各自收尾。

## 关键取舍

### 用版本比较换跨段去重

Retrieve 不靠全局唯一段归属，而是每段都可能持有同 id 的副本，读取时用 `point_version` 取最高版本。这让优化期的新旧段并存的查询保持正确，代价是每段都要做一次 `point_versions` 批量查询与比较——对 id 列表长度线性，但省掉了「先查 id 属于哪个段」的路由开销。

### 快照段句柄换锁竞争

`retrieve_blocking` 只在收集句柄时持读锁，检索期间释放。这让长读不阻塞写，代价是检索过程中段集合可能变化，但句柄指向的段本身是不可变或其内部锁自管——读到的是「检索开始那一刻的段集合」。

### exact 开关把精度与速度交给调用方

qdrant 没有替你决定要不要精确计数，而是给一个默认 true 的 `exact`。默认精确保证正确性，追求速度时显式关掉。这个取舍把「索引重建期能不能容忍偏差」的判断留给最了解业务的一方——调试与对账开 true，仪表盘上的实时数字可以开 false。

### 默认不取向量

`with_vector` 默认 false，`retrieve_resolved` 在 `vectors` 是 `None` 时不分配也不填充。按 id 取 payload 的场景省掉了向量文件 I/O。这是「按请求精确取所需字段」的设计，不是取回整点再裁剪。

## 边界与常见误解

**误解一：以为 Retrieve 会走 HNSW。** 不会。它按 id 经 id_tracker 转行号直取，不计算任何距离，也不碰近邻图。只有 Search 才走图或全扫描。

**误解二：以为 Count 默认近似。** 恰好相反，`default_exact()` 返回 true，默认精确。要近似必须显式设 `exact: false`。

**误解三：以为 Count 的精确路径等于查向量索引。** 精确计数走 `read_filtered` 逐点过过滤条件，返回 `BTreeSet` 的点集长度。它和过滤搜索共用条件校验，但不取向量、不算距离。

**误解四：以为找不到 id 会报错。** `Collection::retrieve` 用 `filter_map` 跳过缺失 id，缺的点不出现在结果里。`retrieve_over` 里 `No version for point` 是段内部不一致的硬错误，与「正常查询缺 id」不是一回事。

**误解五：以为近似计数在索引重建期仍准确。** 源码注释明说 approximate count 在 indexing 期间可能不可靠。`estimate_point_count` 用 payload 索引基数与 deferred 水位调整，索引半建状态时 `exp` 会偏离。

**误解六：以为多段集合取点会返回多个同 id 记录。** `point_versions` 比较版本，旧副本在取记录前就被 `continue` 跳过；最终 `point_records` 每个 id 只有一份。Count 则用 `BTreeSet` 去重。

**误解七：以为 `retrieve_raw` 和 `retrieve` 返回同样的东西。** 前者返回 `SegmentRecordRaw` 的存储原生字节，服务于分片迁移的无损搬运；后者返回解码后的 `RecordInternal`。两者都做版本去重，但数据形态不同。

**误解八：以为 `exact` 与所有搜索参数都能组合。** API 层有交叉校验：`exact=true` 与 `max_sparse_dims` 冲突就被拒——一个承诺精确、一个引入近似，语义互斥。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/shard/src/count.rs` | `CountRequestInternal` / `default_exact` | 计数请求结构与 exact 默认值 |
| `lib/shard/src/retrieve/retrieve_blocking.rs` | `retrieve_blocking` / `retrieve_over` / `retrieve_raw_over` | 段快照、跨段版本去重与字节副本 |
| `lib/segment/src/segment/read_view/search.rs` | `retrieve` / `retrieve_resolved` / `retrieve_raw` | id 到行号直取与惰性装配 |
| `lib/collection/src/collection/point_ops.rs` | `count` / `retrieve` | 选片扇出与结果汇总 |
| `lib/collection/src/shards/local_shard/shard_ops.rs` | `count` / `retrieve` | 限流、超时与 exact 分叉 |
| `lib/segment/src/segment/read_view/payload.rs` | `estimate_point_count` | 近似计数的基数区间与 deferred 调整 |

## 参考

- [Qdrant 官方文档：Points](https://qdrant.tech/documentation/concepts/points/)：Retrieve 按 id 取点与 Count 计数的用户级语义。
- [Qdrant 官方仓库](https://github.com/qdrant/qdrant)：`lib/shard/src/count.rs`、`lib/shard/src/retrieve/retrieve_blocking.rs` 与 `lib/segment/src/segment/read_view/search.rs` 的源码出处。
- [Qdrant 官方文档：Filtering](https://qdrant.tech/documentation/concepts/filtering/)：Count 过滤条件与基数估算的说明。

## 与主核 / AI 的关系

主核同样要区分「按主键直读」「聚合计数」「相似检索」三类读路径，这里给出三点可借鉴的经验。

1. **读路径按语义分开，不共用一条大路。** Retrieve、Count、Search 各有独立入口契约与限流成本，调用方按意图选。对 agent 的检索栈，把点读取、计数、向量搜索做成三条明确接口，比一个带开关的万能接口更难用错。
2. **版本去重放在读取层而非存储层。** 多段副本的取舍靠读取时的版本比较兜住，存储层不必维护全局归属。agent 在多副本/多缓存场景下，读时按时间戳取最新，是一条久经考验的简单规则。
3. **把精度与速度的取舍显式交给调用方。** `exact` 默认 true、可显式关闭，并在 API 层拦下互斥参数组合。agent 生成的查询若允许近似，必须让「允许偏差」成为一个明确选项，而不是在内部悄悄降级。
