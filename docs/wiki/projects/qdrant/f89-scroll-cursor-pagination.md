---
project: qdrant
feature: scroll-cursor-pagination
title: Scroll 游标分页：按外部编号翻阅，不漏掉被过滤的槽位
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/collection/point_ops.rs
    symbols: [scroll_by, ScrollResult]
  - path: lib/collection/src/shards/local_shard/shard_ops.rs
    symbols: [scroll_by, local_scroll_by_id]
  - path: lib/collection/src/shards/local_shard/scroll.rs
    symbols: [internal_scroll_by_id, scroll_records]
  - path: lib/segment/src/segment/read_view/scroll.rs
    symbols: [should_pre_filter, filtered_read_by_index, filtered_read_by_id_stream, read_filtered]
  - path: lib/segment/src/id_tracker/point_mappings.rs
    symbols: [iter_from, iter_from_with_behavior]
  - path: lib/collection/src/collection/search.rs
    symbols: [merge_from_shards]
  - path: lib/shard/src/scroll.rs
    symbols: [ScrollRequestInternal, default_limit, default_with_payload, load_profile]
---

# Scroll：用编号接续遍历，而不是猜下一条在哪里

## 先讲个场景

要备份一个有过滤条件的商品集，每批只取一百条记录。服务端可能刚合并了段、删去了部分编号或换过索引；调用方手上只有上一批的 `next_page_offset`，并不想对全库按分数排序。如果自己用「已读到总第几条」去翻页，过滤掉的记录就难以分配在一页的名额里；若按已返回点的最大编号再加一，也很难处理混合编号以及下一页的首个命中点。Scroll 把分页断点写进响应，把过滤与跳过交给存储执行。这里的“滚动”是**由数据库给出续页位置的遍历方式**，不是先把向量图滚一遍，也不是永远没有次序。更实际的情形是消费者按批次写入文件、下游收到一批再确认消费；即使 SQL 客户端能记住上一页返回的所有记录，隔了一夜，它未必还能知道哪些记录曾经满足过滤、哪些只是今天新插入的。数据库返回的不透明游标来自执行中确已读到的边界。理解它的起点不是自建计数，而是由数据库给出的下一次读取入口；一次调用要同时知道返还批以及这个入口从哪里来。

## 一句话职责

`Collection::scroll_by` 将同一个 `ScrollRequestInternal` 分发到分片、聚合并按需要去重，返回 `ScrollResult { points, next_page_offset }`。默认的按编号滚动以外部点编号为范围锚点，在过滤后仍有效的点中选一段，多取一个判尾项并只返回这个选项给调用方作为下一游标；只请求符合条件的记录，不靠相似度找点。它可以携带字段排序，但那是另一条分支，不从编号游标续页。

## 机制是什么

### 游标是位置边界，不是已返回条数

默认 Scroll 的 `offset: Option<PointIdType>` 在请求里写作 `offset`，输出对应 `next_page_offset`。它表示从哪一外部编号开始读，包含该编号；无偏移从有效起点开始。它不是 SQL 风格「跳过前 N 条」的 `OFFSET`，也不是从上次返回页中最后一个编号继续往后加一。返回序号和存储内部槽位可以随段变化，编号仍有可比含义。

### 有 ID 次序，却没有向量分数的排序

Qdrant 按编号遍历时确实有确定的次序，合适把它叫范围游标分页；“Scroll 不做任何排序”只在这个意义上是粗糙概括。它没有以相似度决定先取哪一条，不需要 `query` 或 `order_by`。响应 `Record` 不带查询相似度作为该模式的选择依据。若某次公共查询用了 `ScrollOrder::Random` 或 `ByField`，走的是另一套请求和结果路径；本页守住它们的接口边界，避免把所有名字含 Scroll 的结果混作一个不变量。

### 下一页的断点可能还没交付给用户

若实际请求页长是 2，读取到 3 个满足条件的编号 `[4, 9, 12]` 时，响应前两项是记录 `4, 9`，`next_page_offset` 是 12。读出多的一项不是泄漏多一条记录，是排队待取的**下一段入口**。最后一段若只有两项且未取到额外项，游标空；若恰能多读一项，即使这一页看起来已经满了，向下读仍可能有下一段。

### 续页看到的是本次扫描视图

上一页对编号的过滤已经生效；下一页将同一编译好的请求过滤再交给执行路径。两次扫描之间可能有写入、删点或合并段，因此“同样的过滤条件”描述查询意图，不等同于跨页冻结的快照。只做读、没有其他写入时，时间演进、页内与跨分片去重仍不致把已跳过项重新纳入合法范围。

## 数据结构长什么样

外层 `ScrollRequestInternal` 的字段是 `offset`、`limit`、`filter`、`with_payload`、`with_vector` 和 `order_by`，`limit` 受 `#[validate(range(min = 1))]` 的非零约束；无字段排序时调用方可不填偏移，也可显式给编号。它不是只存上次页的「已见 ID 数组」，这一个可选值就代表范围边界。`Default` 提供 `limit=Some(10)`、默认带负载、默认不回传向量，向量字段也能用别名来接 `with_vectors`。请求还可由 `load_profile` 以当次过滤和排序字段决定读取需要。它不把向量放在判断下一页的键里。若把 `offset` 填作已返回记录数，检查的是范围还是纯计数并不是能靠类型猜出来的。

当带满额探测项进入段时，各段请求所需的 `limit` 可暂时包含那个多出的名额，而不是收到客户端 `next_page_offset` 的当前页之外另外发一次搜索。尾部编号是接口中的可选外部点编号，其比较定义了范围下界。这份枚举可能传输着数字或 UUID；一般操作者拿到的会是一个编号值。最后一个已交付编号与这个范围之间可隔着从未符合过滤的点，这正说明“下一区间起点”不能从数据页长度估计。

集合返回的 `ScrollResult.points` 是实际交付的 `Record` 列表，`ScrollResult.next_page_offset` 是另一份 `Option<PointIdType>`；两者并非同一份点清单。本页两个可选编号都使用外部编号，输入不填与输出无尾点都可由 `None` 表示，判断由此是否已经到尾还需结合这次扫描的范围和可见点。结果对象不另存得分或偏移计数；把回传记录抄回做存根不会自动补齐没能复制的那个入口。即使选择只带负载，`scroll_records` 对既无向量也关掉负载的取数可以返回只填编号的空记录；这与继续查找下一游标仍是两个行为，关字段不会自动把页读缩小一号。

`DeferredBehavior::VisibleOnly` 下，`iter_from_with_behavior` 的 `Range::from` 读取活动映射，不从另一组待可见条目拼出预览。没有另安排一次事务式分页快照。此为控制读取层次的可见性字段，并不是返回给客户端用来继续发的游标对象。ID 映射的 `iter_from_with_behavior` 使用 `DeferredBehavior::with_deferred_points()` 决定是否合并待生效条目，普通页按 `VisibleOnly` 走 active 编号表。这样存在于内部队列、尚未成为可见点的记录不进入后续页，与把带版本的逻辑覆盖当作一般遍历无关。

## 怎么实现的

### 请求先过默认值，计一小段圆满长度

`Collection::scroll_by` 读取请求的 `limit`，缺省为 `default_limit()`，并拒绝 `limit == 0`。若没有 `order_by`，将 `limit` 改为 `saturating_add(1)` 后把请求发往分片；只在没有 `order_by` 的分支给读取侧多加一个名额；有字段排序则不加这个额外名额，排序键和编号仍决定这些返回点的次序。集合层随后用保留下来的带额名额版本判断是否真正读满，返回时去掉用作信号的尾点。先加再裁，是因为多出来的记录可能来自另一分片；仅要求各片多取一个，并不等于全球化后的最终 ID 顺序必定多一。这里防止整数相加溢出，但读取或返回仍受实际内存、序列化和传输约束。

### 单个分片按可见编号候选起步

`LocalShard::scroll_by` 在无 `order_by` 时调用 `internal_scroll_by_id` 走无字段编排的读取。这一段从可见编号得到候选前，不会先用向量索引生成到所有符合条件点的名单。段内 `read_filtered` 把偏移交给当前的 id tracker；只在普通可见读取所选的路线里，`iter_from_with_behavior` 随 `DeferredBehavior` 选择 active 与待生效映射。普通数字入口用 `range(s..)` 从编号本身找起；UUID 入口只能遍历 UUID 范围。因此混合编号的约定很重要：数字先于 UUID，数字起点后面仍可能接 UUID，UUID 起点之后不再回看数字。内部点槽可乱序，不能用它作为对外游标。

### 过滤不靠先读完再数

在 `segment/read_view/scroll.rs` 中，`should_pre_filter` 比较流式检查开销与预期索引过滤规模，条件足够选择时走 `filtered_read_by_index`，否则 `filtered_read_by_id_stream`。前者从负载索引得到候选内部 ID、再将它们映射成外部编号，遇 `offset` 时用 `external_id >= offset` 判定，并用有限优先队列保留适合的前几条。后者沿编号扫描，逐点检查已编译的过滤上下文，再保留满足的编号。目标都是**满足条件的第一段**，但不意味着每次实际扫描恰好只碰 limit+1 个底层记录；无过滤的前提更不能跳到有其他条件时。

### 分片的多个段各返回一段，`internal_scroll_by_id`

每段只按 `read_filtered(offset, Some(limit), …)` 返回局部候选，小段之间各自保留前若干条，不能直接拼接成全局正确页。`internal_scroll_by_id` 用 `sorted().dedup().take(limit)` 统一外部编号；先裁各段到要求名额，再合成同片的前缀并丢掉重叠副本。这样同一个位置出现在多个段时，它不需要在返回页里出现两次。集合层还要在 `order_by` 缺省时跨分片按编号归并且去重，再比较记录数量决定尾点。

### 尾点只由额外一项交出

`Collection::scroll_by` 中，无字段排序时先看 `points.len() < limit`，不足则没有尾点，否则 `points.pop()` 移除最后一条符合额外名额的记录，先取它的 `id`，再把其余作为当前页返回。这里 `limit` 是加过 1 的版本，所以边界是“本页少于该满额”而不是“少于用户给的页长”。空列表和不进入这一路径的字段排序都直接给 `None`。若分布式合并后去重导致数量不足，即便个别片达到了额外名额，也不会臆造后继；真正的下一页只能在读足额外项后才确定。

### 字段排序的 Scroll 与编号续页不是同一接口
<figure class="wiki-viz" data-viz="qdrant-scroll-cursor-segments" data-kind="array-segments" data-title="Scroll 按编号区间切批：已交付点与尾点分属两个位置"></figure>

`LocalShard::scroll_by` 若 `order_by.is_some()` 且给了 `offset`，返回 `bad_input`，提示用排序的起始条件和过滤来避开已见过的位置。它调用 `internal_scroll_by_field`，集合层按 `order_value`、编号的方向归并，处理同值重复。当前该路径不提供通用 ID 游标，而且有了排序的值还要考虑同值并列的两条记录。结果是可调用 Scroll API 返回按字段顺序的数据，但不是说 `ScrollResult.next_page_offset` 可以用于此模式。

### 集合搜索把排序阶调换成分数
<figure class="wiki-viz" data-viz="qdrant-scroll-limit-peek-steps" data-kind="step-machine" data-title="从 limit 到尾点：Scroll 一次完成的分页步骤"></figure>

`merge_from_shards` 处理 `CoreSearchRequestBatch`：普通距离打分要先拿向量名对应的距离规则，再定 `LargeBetter` 或 `SmallBetter`；自定义或条件打分有不同的比较。每个搜索候选用对应的 `ScoredPoint` 排序，同 ID 只收一份，在客户端请求上再去偏移并限页。### 两列表对照：相似度顺序、编号顺序
<figure class="wiki-viz" data-viz="qdrant-scroll-vs-search-order" data-kind="state-diff" data-title="同五个点的两种顺序：Scroll 编号范围、Search 分数与字段排序"></figure>
它不维护这个 Scroll 结果结构中的 `next_page_offset`；同一个搜索页已经给出最高排名的若干条，不代表下一轮从排序后的第 N 位直接续读就能避开数据变化带来的重复和缺漏。若确实要连续给用户读一个固定分数排行，还得看应用层、数据快照或请求契约能否提供空间，不能自动获得 Scroll 的保证。

## 一次操作里数据怎么变

设有两个已可见段分别贡献候选 `[4, 9, 11, 12]` 与 `[4, 12, 18]`。第一页没有游标，请求页长 2，集合层给它 3 个名额；分片按自己的视图选若干候选并合并、去重，集合端排序得 `[4, 9, 11, 12, 18]` 的可见前缀（这里只是说明归并片输入，不是声称每次一页由全表排序）的某项 `4` 出现两次；去重后只剩一份。取前三项 `[4, 9, 11]`，把 `11` 暂放为下一游标，[4, 9] 变成用户手上的点。随后用户原样带着 `offset=11` 请求第二页，各段都只看够得着的编号；已交付的 4 和 9 低于起点，关系过滤不需要靠再发「排除上一页」过滤器。前一页尾点的 `11` 也不由“严格大于上一页最大编号”来跳过，而是被包含在下一轮范围内。

如果第二页用 `offset=11` 请求，分片按编号范围起步；假设此时候选仍为 `[11, 12, 18, 23]`，追加一个探测名额后取得 `[11, 12, 18]` 的当前可见次序，去掉作为尾点的 18，用户这次得到 `[11, 12]`。第一轮暂存为尾点的 11 恰是第二轮实际返回的第一条，而再下一轮从 18 接起。这说明游标不是“上一页已经返回的最后一条”，不能把本轮的 12 直接写回去代替 18。如果某一旧游标对应的编号已经被删除，仍需以给定的持久边界范围作为新的起点，由当前可见点接着给，不能为预测下一游标而等它重新出现。不能把 `next_page_offset=None` 解释成“整个集合一个点都没有了”。此外把它写为 JDBC 风格的偏移、或把两个不同分片各自返回的尾点任意相加，都会改变查询本身；执行端的多片额外名额合并才是目前迁就这些差异的位置。

最后一段返回 [23, 31]，尾点无额外候选，`next_page_offset=None`。调用方现在拥有了上一次发出的全部记录，可以停；如果当时只取第一个已返回字段却丢了游标，下一次只能根据实际 id 约束重建查询，它不再是此前那次无并发的遍历承诺。

## 关键取舍

**一页的尾部探测换取正确定位。** 多传播一个带序号的尾项，可以不用纯计数、也可以在最后自然判空。代价是读取可能多一条并将其移出本页；成本还在于过滤后如何找到候选，索引过滤与沿 ID 扫描之间由估计决定，不能假设每个请求都只花与 limit 成正比的查找。

**分片局部多取，避免全局欠缺。** 一个分片多保一条，跨越多个分片后可能多于该页；集合并回时再收束。这样不需要一次取得全库所有候选才能知道尾点，但该页尾点仍由全局合计处理。集合内部最终归并可能不需要全量物化；准备按段局部的前缀、去重再合并仍是必要的。不把每一片当成独立输出页。

**稳定批读与在线变化分开。** Scroll 只要求自己本次扫描的可见性和过滤；它没有把整个多轮遍历封进单个事务。旧游标、删除、新插入或段重组之后，含义正确地维护在同一编号起点，却不承诺应用眼中的历史快照。如果要求跨页的一致性，应处理读一致性与快照或由业务引入边界值、幂等索引，不应在示例里无说明地保证。

## 边界与常见误解

**不是任意顺序的万能抽取。** 默认 ID 次序列按编号定义，且有数字与 UUID 的先后；字段顺序、随机抽样需要不同入口。Scroll 在公共接口下可作为范围遍历，区别于“再按距离排序的 Search”。不应声称所有 `Scroll` 都无排序，也不能把某次 API 带字段排序的结果写成普通 Scroll 的无序样本。

**不是只在分片里判断有没有下一页。** 尾点需要集合端的额外候选和去重结果；只看某一分片的 limit+1 结果就容易做错。`saturating_add` 也只防溢出，不能把 usize::MAX 的名额当成一次可以安全传输的真实资源请求。

**不是只保存上一页尾部的已交付记录。** 响应里每个尾点的真实含义和 `next_page_offset` 的来源差一个位置；无法把返回编号后面含义随 UUID 次序变化的点都当成“编号比它大”，需保留服务端返回的类型化游标。若使用带 `order_by` 的 Scroll，不该用 `offset`，因为执行端直接拒绝，应重新设计该返回页边界的过滤。

**不是快照、不是事务的所有保证。** 默认读取会排除未可见的 deferred 项；这不代表多页之后仍能读到与第一页同一历史。过滤能减少返回点，却不保证对端持久化核对全部已有返回点，也不能自动避免段移动、删除、插入带来的游标留空或后续补入。这些条件应决定是否采用额外快照或增量同步。

## 源码落点

| 源码 | 关键符号 | 作用 |
|---|---|---|
| `lib/collection/src/collection/point_ops.rs` | `scroll_by` | 默认值、多取一项、全局合并和游标尾点 |
| `lib/collection/src/shards/local_shard/shard_ops.rs` | `scroll_by`、`local_scroll_by_id` | 字段排序与 ID 滚动分流，offset 搭配字段排序时拒绝 |
| `lib/collection/src/shards/local_shard/scroll.rs` | `internal_scroll_by_id`、`scroll_records` | 多段首部合并去重，可选记录字段读取 |
| `lib/segment/src/segment/read_view/scroll.rs` | `read_filtered`、`should_pre_filter`、`filtered_read_by_index`、`filtered_read_by_id_stream` | 按选择性与页长选择过滤读法 |
| `lib/segment/src/id_tracker/point_mappings.rs` | `iter_from_with_behavior` | 编号作为范围下界，普通读取的可见性 |
| `lib/collection/src/collection/search.rs` | `merge_from_shards` | 搜索按分数排序、去重与重放 offset 的有条件应用 |

## 参考

- [Qdrant 点列表与滚动接口](https://qdrant.tech/documentation/concepts/points/#scroll-points)：外部参考，看滚动请求、游标与返回示例。
- [Qdrant 过滤接口](https://qdrant.tech/documentation/concepts/filtering/)：外部参考，区分业务条件、字段范围与 Scroll 游标的职责。
- [Range 数值范围过滤](f46-range-histogram-numeric-filter.md)：结合条件与索引估选，理解 Scroll 过滤多条候选时为何不一定真按条数线性扫描。
- [重分片](f70-resharding-shard-count-change.md)、[Reader 一致性](f71-read-consistency-all-majority-quorum.md)：读取视图与段变化不必在第一页后的多轮自动冻结。

## 与主核 / AI 的关系

主核若要实现导出游标，宜沿用「值边界包含项 + 探测结果」这两种分离的状态，而不是把游标做成可撤消的修改。一般关系表主键、可比较的复合键或外部提供的顺序值可作边界；需要多维排序时不能为了省事就把偏移数当成健壮游标。Qdrant 的查询结构提示应该同时暴露遍历的类型选择、是否带字段排序以及尾点是否真的可用，数据为空或超出访客权限时应只报当前视图的事实。

对 AI 上下文，适合滚动的是把长期记忆按稳定编号分批检查、重算权限清单或按时间抽取数据，而非用相似度排名去证明哪一次召回完整。若只是当前请求的前 K，排序搜索可以表达需要；若要做可断点日更，连续性还依赖快照、版本或可序列化的边界。给工具调用层保留准确的游标和搜索参数，可以避免把模型给出的「下一页从最后一个点数开始」变成看不见的重复记录。
