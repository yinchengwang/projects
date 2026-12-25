---
project: quickwit
feature: scroll-context-paging-cache
title: "滚动分页的两块状态：一个存续的上下文缓存，一个自包含的分页游标"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-search/src/scroll_context.rs
    symbols: [ScrollContext, get_cached_partial_hits, clear_cache_if_unneeded, serialize, load, load_batch_starting_at, TrackedValue, MiniKV, put, get, ScrollKeyAndStartOffset, new_with_start_offset, next_page, scroll_key, SCROLL_BATCH_LEN, LOCAL_KV_CACHE_SIZE]
  - path: quickwit/quickwit-common/src/shared_consts.rs
    symbols: [SCROLL_BATCH_LEN]
---

# 滚动分页的两块状态：一个存续的上下文缓存，一个自包含的分页游标

## 先讲个场景

「翻到第 5 页」这件事在分布式检索里比单机复杂：一次请求只取一页，但下一批命中要重新向各 split 发起叶搜索。有两种存法——每次从头重算，或者把上一批结果留在服务端。前者代价高但无状态，后者快但要管过期与容量。

Quickwit 的滚动把状态切成两块：一块是服务端持有的 `ScrollContext`，缓存一批 `PartialHit` 与继续搜索所需的元数据，靠 TTL 与容量上限的 `MiniKV` 存放；另一块是返回给客户端的分页游标 `ScrollKeyAndStartOffset`，自带 ULID、起始偏移、页大小与上一页最后一个命中，能脱离服务端状态被解析。两块的分工决定了「翻页时服务端要不要保存东西」。

这个划分还回答了一个运维问题：服务端重启后，正在翻页的客户端会不会失败？游标能自解析，所以「翻到哪」这一侧不会丢；但缓存没了，下一次翻页就要重新拉批。

## 一句话职责

`ScrollContext` 保存继续搜索所需的一切：split 元数据、原始 `SearchRequest`、按索引的叶搜索元信息、命中总数、每页上限、缓存命中的起始偏移与命中数组、失败 split 与成功 split 计数；`load_batch_starting_at` 用 `search_after` 拉下一批并整批替换缓存。`MiniKV` 是一个带 TTL 与固定容量的内存键值存储，值上挂了一个字节量计数的 `GaugeGuard`。`ScrollKeyAndStartOffset` 负责把「翻到哪」编码成 28 字节前缀加 JSON 尾巴的 base64 串。

## 机制是什么

### 缓存的区间查询有三道早退

`get_cached_partial_hits(doc_range)` 返回落在请求区间内的命中切片。它先做三次判断：区间为空（`end <= start`）返回空；请求起点早于缓存起点返回空；请求起点不在缓存覆盖范围内返回空。三者都不成立时，才把缓存切片按偏移裁掉前缀，再取不超过区间长度的部分。

注意第二、三条判断的关系：`cached_partial_hits_start_offset` 是缓存起点，`cached_partial_hits.len()` 是缓存长度，于是缓存覆盖 `[start, start + len)`。请求起点落在区间外就一律不命中——**即使请求区间与缓存区间有重叠**。这是「不返回部分重叠结果」的策略：要么整段缓存可用，要么完全依赖新的叶搜索。

<figure class="wiki-viz" data-viz="quickwit-f25-scroll-cache-range" data-kind="matrix-grid" data-title="缓存覆盖区间与三种请求区间的交叠情形"></figure>

### 页大小超过批长时主动清缓存

`clear_cache_if_unneeded` 只有一句判断：若 `search_request.max_hits` 大于 `SCROLL_BATCH_LEN`（1000），就清空缓存的命中数组。理由在注释里——缓存一整批是为了服务小于批长的页；若每页请求就超过批长，缓存永远装不下，留着只占内存。

清空只动 `cached_partial_hits`，不动 `cached_partial_hits_start_offset`。于是清空之后起点仍在原处而长度为零，`get_cached_partial_hits` 的第三条判断会让所有请求都返回空——这也正是期望行为。

### 游标是自包含的，不依赖服务端状态

`ScrollKeyAndStartOffset` 四个字段：`scroll_ulid`、`start_offset`、`max_hits_per_page`、`search_after`。`Display` 把它编码成 28 字节定长前缀加 JSON：前 16 字节是 ULID 的 `u128` 小端字节，接着 8 字节起始偏移、4 字节页大小，余下是 `search_after` 的 JSON，整体 base64。`FromStr` 反向解码并做三项校验：base64 解码失败、长度不超过 28 字节、`max_hits` 大于 10000。

长度判断用的是 `<= 16 + 8 + 4`，也就是「前缀恰好 28 字节但尾巴为空」也会被拒——因为 `search_after` 的 JSON 至少要有内容。`max_hits > 10_000` 的上限与 `clear_cache_if_unneeded` 的阈值是两回事：前者限制客户端能伪造的页大小，后者决定服务端是否留缓存。

<figure class="wiki-viz" data-viz="quickwit-f25-scroll-cursor-payload" data-kind="layer-graph" data-title="28 字节定长前缀与变长 JSON 尾巴，以及解码时的三段校验"></figure>

## 数据结构长什么样

### 上下文与游标的字段不重叠

| 对象 | 字段 | 归属 |
|---|---|---|
| `ScrollContext` | split 元数据、请求、索引元信息、命中总数、页上限、缓存起点与命中数组、失败 split、成功计数 | 服务端（`MiniKV`） |
| `ScrollKeyAndStartOffset` | ULID、起始偏移、页大小、`search_after` | 客户端（base64 串） |
| `MiniKV` | `TtlCache` + 容量上限 `LOCAL_KV_CACHE_SIZE = 1000` | 服务端单例，被 `Arc<RwLock<…>>` 共享 |

两边都带「起始偏移」与「页大小」，但语义不同：上下文的是「缓存覆盖到哪」，游标的是「下一页从哪开始」。把两者当成同一份状态同步，会在缓存失效时算出错误的下一页。

游标的三个定长字段宽度是刻意凑成 28 的：ULID 的 `u128` 正好 16 字节，`start_offset` 是 `u64` 占 8 字节，`max_hits_per_page` 是 `u32` 占 4 字节。三段全用小端写入，因此同一游标在不同字节序的机器上得到相同字节串；尾巴的 `search_after` 用 `serde_json` 直接追加，没有定长约束。

`ScrollContext` 的九个字段没有一个是「游标里的同名字段」的镜像：它有 `max_hits_per_page`（缓存侧的每页上限）而游标有 `max_hits_per_page`（页大小），两者取值来源不同——前者来自原始请求，后者来自逐页推进。`total_num_hits` 只存在于上下文里，游标完全不知道总数。

`ScrollContext` 派生 `Serialize`/`Deserialize`，`serialize` 用 `serde_json::to_string(self).unwrap()`，`load` 用 `serde_json::from_slice` 并对错误加 `context("failed to deserialize context")`。序列化路径的 `unwrap` 说明「上下文一定可序列化」被视为内部不变量，失败属于 bug 而非运行期错误。

### 上下文里有一份请求的副本

`ScrollContext` 的第二个字段是完整的 `SearchRequest`，而不是「所需参数的最小集合」。这意味着每次翻页用的都是与首次请求同源的查询条件：查询串、过滤、排序、`search_after` 都在里面被就地改写（`load_batch_starting_at` 第一句就是把 `search_after` 换成上一页最后一个命中）。

把请求整份存下来的好处是「下一批搜索与首批完全同构」，不需要重新解析客户端传来的条件；代价是上下文体积随请求变大，而 `LOCAL_KV_CACHE_SIZE` 是按条数计的，看不到这个变化。于是「请求很大」与「命中很多」两种情形都以同样的权重占用一个槽位。

`failed_splits` 与 `num_successful_splits` 也进了上下文：说明一次滚动的失败信息会跨页保留，而不是每页重新统计。这为「部分 split 失败但仍返回结果」提供了跨页可见性——调用方翻到第 N 页时仍能看到第 1 页那次失败留下的记录。

## 怎么实现的

### 缓存值用 GaugeGuard 记账字节量

`MiniKV::put` 在插入前构造 `GaugeGuard::new(&SEARCHER_LOCAL_KV_STORE_SIZE_BYTES, payload.len())`，把这份 payload 的字节数加到一个 gauge 上；guard 随 `TrackedValue` 一起存进缓存，条目被移除或过期时随值一起 `Drop`，gauge 自动减去。

于是「当前缓存占多少字节」不需要单独维护累加器，也不需要在删除路径上补一次减法。`get` 只读锁并克隆 `content`，不触碰 guard。`put` 里先算 guard 再取写锁，说明记账发生在插入之前，不会出现「先入表再计数」的窗口。

`LOCAL_KV_CACHE_SIZE` 是 1000 条，注释写明「假设搜索上下文 1MB，最多 1GB」，并留了 `TODO make configurable`。它限制的是**条数**不是字节数；字节量只被观测（gauge），不参与淘汰决策。

`MiniKV` 用 `Arc<RwLock<TtlCache<Vec<u8>, TrackedValue>>>` 这一层包装：`Arc` 让多个请求共享同一份缓存，`RwLock` 让并发的 `get` 可以并行、`put` 独占。`Default` 实现创建容量为 1000 的 `TtlCache`，说明缓存是延迟建立的单例——谁先用到谁创建，没有集中的初始化步骤。

`TtlCache` 的淘汰是「最旧条目优先」，注释写明「Once the capacity is reached, the oldest entries are removed」。这与 LRU 不同：它不因访问而续命，只按插入时间排。滚动上下文一旦写入就不再被「读」刷新（`get` 只返回克隆），因此 TTL + 最旧优先的组合与服务端「一批命中活一小段时间」的用法吻合。

### 下一批搜索整批替换缓存

`load_batch_starting_at` 的动作是四步：把 `search_after` 设为上一页最后一个命中；建一个空的 `RootSearchProgress`；调 `search_partial_hits_phase` 完成一次叶搜索；把结果里的 `partial_hits` 整批赋给 `cached_partial_hits`，并把 `cached_partial_hits_start_offset` 设为传入的 `start_offset`。

注释写范围是 `[start_offset, start_offset + SCROLL_BATCH_LEN)`，但代码本身不检查结果长度是否达到批长——它信任叶搜索按 `max_hits` 返回。于是「缓存覆盖区间」的真实长度由搜索结果决定，而非由常量决定。

`next_page` 是游标的推进：`start_offset += found_hits_in_current_page`；若本页命中数小于 `max_hits_per_page` 就把页大小置 0；`search_after` 换成最后一个命中。置 0 是一个哨兵——注释在字段上写明「没有更多文档时设为 0」。于是「页大小为 0」表示「已到末尾」，而不是「拒绝分页」。

## 一次操作里数据怎么变

设首次查询 `max_hits = 50`，远小于批长 1000。`clear_cache_if_unneeded` 不清缓存。`load_batch_starting_at(0, …)` 拉回一批命中（假设 50 条），`cached_partial_hits_start_offset = 0`、长度 50。客户端拿到游标，`start_offset = 0`、`max_hits_per_page = 50`、`search_after` 是第 50 条的那个命中。

请求第 6 页时：`get_cached_partial_hits(250..300)` 判断起点 250 不小于缓存起点 0，且小于 `0 + 50 = 50`？不成立，返回空——因为缓存只覆盖 `[0,50)`。于是服务端重新跑 `load_batch_starting_at(250, …)`，把缓存起点改为 250、内容换成新一批。

若把 `max_hits` 改成 2000，`clear_cache_if_unneeded` 会清空缓存；此后每次取页都返回空、每次都要重新拉批。若游标被客户端篡改把 `max_hits` 写成 20000，`FromStr` 的 `> 10_000` 校验会拒绝解析，这一次翻页直接失败而不是被接受。

还有一种边界情形：某页恰好取到 0 条命中。`next_page(0, last_hit)` 会把 `start_offset` 加 0（不变）、把 `max_hits_per_page` 置 0、把 `search_after` 换成传入的那个命中。此后每次解析该游标都能看到页大小为 0，调用方据此判断「遍历结束」。注意这里 `search_after` 仍被更新，因此「结束」的游标并非空对象，它仍带着最后位置。

再看 `MiniKV` 的淘汰：1000 条上限下第 1001 条写入会顶掉最旧的一条。若那条恰是某人正在翻页的上下文，下一次 `get` 拿到 `None`，服务端只能回退到「从游标重建」这条路——而重建需要重新拉批，也就意味着那次翻页的代价从「读缓存」变成「一次叶搜索」。

还有一条关于字节计数的：`put` 构造的 `GaugeGuard` 记录的是 payload 的字节数，而这个 payload 是 `serialize` 产出的 JSON 字节。于是 gauge 反映的是「序列化后的大小」，与内存中 `ScrollContext` 结构本身的占用不同——后者还包括 `Vec` 的容量余量与 `HashMap` 的桶开销。用这个 gauge 估算进程内存会偏低，但它对「缓存总体是否在增长」这一趋势仍然有效。

由此还能推出一个顺序约束：`put` 的调用方必须先完成 `serialize` 再传 payload，因为 guard 的数值取自 `payload.len()`。若先插入再序列化，gauge 与真实内容就会不一致；源码把这两件事紧挨着（`serialize` 返回 `Vec<u8>`、`put` 接收 `Vec<u8>`），靠的是调用处而不是类型系统来保证。

## 关键取舍

- **整批替换而不是增量追加。** 缓存只保留当前页附近的一批命中，起点随页移动；代价是跨批翻页必然触发一次新的叶搜索，且重叠区间的请求不会被复用。
- **缓存条数上限而非字节上限。** 容量按条数算，字节量只做观测；代价是「一条上下文很大」时会突破注释里估算的 1GB，而淘汰策略看不到这一点。
- **游标自包含，服务端状态可丢。** 客户端带着 ULID 与偏移就能定位，服务端 `MiniKV` 过期不影响游标可解析；代价是游标里的状态与缓存里的状态必须由服务端逻辑保持一致，二者错位不会被结构发现。
- **页大小 0 表示结束。** 用一个「超出正常范围」的取值当哨兵，避免额外的布尔字段；代价是「页大小为 0」不能表示「合法的空页请求」。

## 边界与常见误解

- **区间重叠不等于缓存命中。** `get_cached_partial_hits` 在请求起点早于缓存起点或超出缓存末尾时直接返回空，不会返回重叠部分；把「有交集就能用一部分」当默认行为会重复拉批。
- **清空缓存不重置起点。** `clear_cache_if_unneeded` 只清数组，`cached_partial_hits_start_offset` 保持原值；此后所有区间查询都会因长度为零而落空。
- **游标校验与缓存策略不是同一套数字。** 解码时 `max_hits > 10_000` 是安全性上限，`SCROLL_BATCH_LEN = 1000` 是缓存策略阈值；两者不能互相替代。
- **`serialize` 的 `unwrap` 是内部不变量。** 上下文序列化失败会 panic 而不是返回错误；调用方无法通过返回值处理这种情况。
- **`failed_splits` 跨页保留，不每页重算。** 它随上下文一起被序列化，因此早期页的失败记录会出现在后续页的上下文里；若把它当成「本页失败」会重复报告同一次失败。
- **游标里的 ULID 只是键，不校验归属。** `scroll_key()` 返回 16 字节 ULID，用作 `MiniKV` 的键；服务端没有把 ULID 与某个客户端或某个索引绑定，能否读到上下文只取决于该键是否仍在缓存里。
- **`next_page` 会消耗游标。** 它取 `self` 而不是 `&self`，返回一个新游标；旧值被移出而非复制。把它当作「可以重复推进同一个游标」会在编译期被所有权规则挡住，而不是在运行期出错。

## 源码落点

- [上下文结构](/D:/opensource-repos/search/quickwit/quickwit/quickwit-search/src/scroll_context.rs#L42-L61)：`LOCAL_KV_CACHE_SIZE` 的注释与 `ScrollContext` 九个字段。
- [区间查询的三道早退](/D:/opensource-repos/search/quickwit/quickwit/quickwit-search/src/scroll_context.rs#L63-L90)：`get_cached_partial_hits` 的边界判断与 `clear_cache_if_unneeded` 的阈值。
- [序列化与拉批](/D:/opensource-repos/search/quickwit/quickwit/quickwit-search/src/scroll_context.rs#L92-L133)：`serialize`/`load` 的对称写法与 `load_batch_starting_at` 的整批替换。
- [TTL 缓存与字节计数](/D:/opensource-repos/search/quickwit/quickwit/quickwit-search/src/scroll_context.rs#L135-L180)：`TrackedValue` 的 guard 字段、`MiniKV::put`/`get` 的锁与容量。
- [游标的编码与校验](/D:/opensource-repos/search/quickwit/quickwit/quickwit-search/src/scroll_context.rs#L182-L268)：28 字节前缀、`next_page` 的哨兵置 0、`FromStr` 的三段校验。
- [批长常量](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/shared_consts.rs#L62-L62)：`SCROLL_BATCH_LEN = 1000`。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-search/src/scroll_context.rs`，本页符号出处。
- [ULID 规范](https://github.com/ulid/spec)：游标里 16 字节标识的来源；本页只用它解释字节宽度，不引用未验证的排序结论。

## 与主核 / AI 的关系

把分页状态放在服务端可以少做重复搜索，放在游标里则让客户端不必粘住某个实例。这套设计把两者都用了：缓存只覆盖「当前批」，游标自带「翻到哪」。对依赖分页遍历检索结果的流程而言，需要知道缓存失效不会让游标失效、但会让下一次翻页变成全量重搜；把二者当成同一份状态，会在跨批与缓存过期处拿到重复或缺失的命中。
