---
project: chroma
feature: prefetch-segment
title: PrefetchSegment 段预取：查询起步就把 blockfile 搬进缓存
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/operators/prefetch_segment.rs
    symbols: [PrefetchSegmentOperator, PrefetchSegmentInput, PrefetchSegmentOutput, PrefetchSegmentError, num_blocks_fetched]
  - path: rust/types/src/segment.rs
    symbols: [prefetch_supported, filepaths_to_prefetch, num_shards]
  - path: rust/blockstore/src/provider.rs
    symbols: [prefetch]
  - path: rust/worker/src/execution/orchestration/get.rs
    symbols: [initial_tasks, PrefetchSegmentInput]
  - path: rust/worker/src/execution/orchestration/knn_filter.rs
    symbols: [initial_tasks, PrefetchSegmentInput]
  - path: rust/worker/src/execution/orchestration/log_fetch_orchestrator.rs
    symbols: [PrefetchSegmentInput, PrefetchSegmentOperator]
---

# PrefetchSegment 段预取：查询起步就把 blockfile 搬进缓存

## 先讲个场景

一次向量查询要读好几个段：向量段里搜近邻、记录段里取 id、元数据段里做过滤。这些段的数据不在本地内存里，而是以 blockfile 的形式放在对象存储上。如果等到算子真正要用某块数据时才去拉，查询就要在关键路径上等一次网络往返——而搜索是分步的，过滤完才搜近邻、搜完近邻才做投影，每一步都可能冒出一次新的远程读取，延迟一层层叠加。

`PrefetchSegmentOperator` 就是来解决这件事的。它在查询的 `initial_tasks` 阶段——也就是拉日志、做过滤之前——就把这次查询会用到的段按文件清单批量预热进 `BlockfileProvider` 的缓存。等后面的算子真要去读某个 blockfile 时，数据已经在本地，读延迟从关键路径上消失。这不是预计算查询结果，只是把「搬数据」这件 I/O 提前到与主链并行的时间窗口里做。

这件事有三个容易低估的点。第一，预取是「按段整批搬」而不是「按 id 精确取」——它把段 `file_path` 里登记的所有 blockfile 路径都拉进缓存，不挑具体查哪些记录。第二，不是所有段都支持预取：只有元数据段、记录段、SPANN 段与量化 SPANN 段四类支持，HNSW 段走的是另一条加载路径。第三，预取任务在可观测性上被刻意「脱离」主链——span 用 `parent: None` 创建，只以 `add_link` 关联，让主查询的耗时统计不被预热时间污染。这一页就把这三个点和预取的完整链路讲清楚。

## 一句话职责

`PrefetchSegmentOperator` 检查段类型是否支持预取，从段的 `file_path` 清单里取出当前分片的全部 blockfile 路径，用 `FuturesUnordered` 并发调用 `BlockfileProvider::prefetch` 把每个 blockfile 装进缓存，返回拉入的块数；它被各查询编排器在 `initial_tasks` 阶段并行派发，把远程 I/O 从查询关键路径上挪走。

## 机制是什么

### 预取是一个独立算子，不是某个读取的副作用

`PrefetchSegmentOperator` 定义在 `rust/worker/src/execution/operators/prefetch_segment.rs`，是一个零字段结构体，`new()` 返回默认实例。它实现了 `Operator<PrefetchSegmentInput, PrefetchSegmentOutput>`，并且覆写了三个控制任务行为的钩子：`get_type()` 返回 `OperatorType::IO`，明确标记这是 I/O 算子；`errors_when_sender_dropped()` 返回 `false`——注释写明「We don't care if the sender is dropped since this is a prefetch」，即主链不再等结果也无所谓；`can_cancel()` 返回 `false`——预取一旦开始就不中途取消。

这三个钩子联合起来刻画了预取的语义：它是一次「尽力而为、不需回执、不可取消」的后台 I/O。与那些必须把结果交回编排器的算子（过滤、投影）不同，预取的 `Output` 里那个 `num_blocks_fetched: usize` 甚至标了 `#[allow(dead_code)]`——源码根本不读它，它只是给测试断言用的。

### 只有四类段支持预取

`run` 第一步就检查 `input.segment.prefetch_supported()`，不支持就返回 `PrefetchSegmentError::UnsupportedSegmentType`。这个判断转发到 `rust/types/src/segment.rs` 的同名方法，用 `matches!` 匹配四种段类型：`BlockfileMetadata`、`BlockfileRecord`、`QuantizedSpann`、`Spann`。

这个白名单很关键：HNSW 段不在其中。HNSW 索引是整图加载进 provider 的，走自己的 `HnswIndexProvider` 缓存路径，不通过 blockfile 逐块预取。量化 SPANN 与 SPANN 则把索引拆成多个 blockfile（中心图、posting list、量化码、标量元数据），恰好适合按文件清单批量预热。理解这个白名单，才能明白「预取」在 chroma 里不是通用的「把任意数据搬近」原语，而是专门针对 blockfile 类段的加载加速。

### 文件清单按段类型与分片号生成

`filepaths_to_prefetch(shard_index)`（同样在 `rust/types/src/segment.rs`）按段类型生成要预取的路径清单：

- 量化 SPANN：从 `QUANTIZED_SPANN_CLUSTER`、`QUANTIZED_SPANN_EMBEDDING_METADATA`、`QUANTIZED_SPANN_SCALAR_METADATA` 三个键各取一个路径，按 `shard_index` 定位到具体分片；
- SPANN：从 `POSTING_LIST_PATH` 键取一个路径；
- 元数据段与记录段：遍历 `file_path` 里的所有键，跳过 `USER_ID_BLOOM_FILTER`（布隆过滤器有独立的加载路径），每个键按 `shard_index` 取对应分片路径。

`shard_index` 为 `Some(index)` 时取 `paths.get(index)`，为 `None` 时取 `paths.last()`（`new()` 默认就是 None，注释说「Will only prefetch active (last) shard by default」——只预热当前活动分片，也就是最后一个）。这个设计让预取范围随分片收敛：一个分片上的查询只预热这个分片的 blockfile，不搬别的分片。

### 并发拉取与块数累计

拿到路径清单后，`run` 对每个路径起一个 async 闭包：先用 `Segment::extract_prefix_and_id` 从路径里解析出前缀与 blockfile id，再调 `input.blockfile_provider.prefetch(&blockfile_id, prefix)`。所有闭包收进 `FuturesUnordered`，用 `while let Some(result) = futures.next().await` 逐个收割结果，每成功一个就把 `count` 累加到 `total_blocks_fetched`，最后返回 `PrefetchSegmentOutput { num_blocks_fetched }`。

`BlockfileProvider::prefetch` 本身是一个枚举分发：HashMap provider 直接 `unimplemented!()`（内存 provider 无需预热），Arrow provider 才真正走 `arrow::provider::prefetch`。返回值是拉入的 block 数量。这解释了为什么 `num_blocks_fetched` 在测试里可以断言——`test_loads_blocks_into_cache` 先构造段并 flush 到 provider（写穿缓存，预取返回 0），再 `clear()` 清缓存后重跑（返回大于 0）。这个测试把预取的效果钉得很死：它确实往缓存里装了东西。

<figure class="wiki-viz" data-viz="chroma-ps-space-scale" data-kind="space-scale" data-title="四类段在不同分片规模下可预取的 blockfile 清单条目数对比"></figure>

### 编排器在起步阶段并行派发预取

预取算子本身不决定何时跑，是各查询编排器在 `initial_tasks` 里派发它。三个典型调用点：

- `GetOrchestrator::initial_tasks`（get.rs）：派两个预取任务，分别预热记录段与元数据段，与拉日志任务并行；
- `KnnFilterOrchestrator::initial_tasks`（knn_filter.rs）：派三个预取任务，预热向量段、记录段、元数据段，再按 `ReadLevel` 决定是否拉日志；
- `LogFetchOrchestrator`：在日志拉取链里也派 `PrefetchSegmentOperator`，用 `PrefetchSegmentInput::new_with_shard` 预热相关段。

三处的写法高度一致：`wrap(Box::new(PrefetchSegmentOperator::new()), PrefetchSegmentInput::new_with_shard(segment, provider, Some(shard_index)), ctx.receiver(), cancellation_token)`，然后用一个 `tracing::info_span!(parent: None, "Prefetch ... segment", segment_id = %segment.id)` 包住，主 span 用 `add_link` 关联它。这种重复不是冗余——它让每种查询都能在起步阶段按自己需要的段集合并发预热，而无需改动预取算子本身。

## 数据结构长什么样

### PrefetchSegmentInput 的三个字段

```rust
pub struct PrefetchSegmentInput {
    segment: Segment,
    blockfile_provider: BlockfileProvider,
    shard_index: Option<u32>,
}
```

三个字段都是私有，`new()` 与 `new_with_shard()` 两个构造器负责填。`new()` 把 `shard_index` 设为 `None`（只预热最后的活动分片），`new_with_shard()` 接受显式的分片号——编排器都用后者，传入 `Some(self.shard_index)`，确保预取与查询落在同一个分片上。

`Segment` 是段的定义描述，携带 `r#type`（决定预取白名单）与 `file_path: HashMap<String, Vec<String>>`（决定预取哪些文件）。`BlockfileProvider` 是缓存与读取的统一入口，预取的最终落点就是它的缓存。

### new 与 new_with_shard 的分工

两个构造器虽然只差一个参数，语义却不同。`new()` 把分片号设为 `None`，注释明确写「Will only prefetch active (last) shard by default」——它面向「只有一个活动分片」的场景，默认预热最后一个分片。而所有查询编排器都走 `new_with_shard`，显式传入 `Some(self.shard_index)`，确保预取的热数据与本次查询落在同一分片上。

这个分工说明预取不是一个「全局越热越好」的操作：如果预热了别的分片，不仅浪费 I/O，还会把有用块从缓存里挤出去。编排器传显式分片号，正是为了让「预热范围 = 查询范围」这条不变量成立。

### PrefetchSegmentOutput 只有一个计数

```rust
pub struct PrefetchSegmentOutput {
    #[allow(dead_code)]
    num_blocks_fetched: usize,
}
```

这个字段没有被生产代码读取——编排器对预取结果的处理 handler 通常什么都不做（比如 `GetOrchestrator` 的 `Handle<TaskResult<PrefetchSegmentOutput, PrefetchSegmentError>>` 方法体只有一行注释「Nothing to do」）。它存在的唯一意义是让测试能验证「清缓存后预取确实拉入了块」。这是一个很典型的「输出为测试而留」的设计。

### 三种错误各自对应一个失败点

`PrefetchSegmentError` 有三个变体：

| 变体 | 来源 | 错误码 |
|---|---|---|
| `ParseBlockfileId(uuid::Error)` | `extract_prefix_and_id` 解析路径失败 | `InvalidArgument` |
| `Prefetch(Box<dyn ChromaError>)` | `BlockfileProvider::prefetch` 拉取失败 | 透传来源错误码 |
| `UnsupportedSegmentType(SegmentType)` | 段类型不在白名单 | `InvalidArgument` |

`ChromaError::code()` 的实现把后两种的来源错误码透传，只有解析与不支持类型归到 `InvalidArgument`。注意解析失败会让整个 `FuturesUnordered` 循环提前 `?` 返回——但预取是尽力而为的，编排器收到错误也只是记录，不会让查询失败（因为 `errors_when_sender_dropped()` 为 false，甚至结果被丢弃都无所谓）。

### 分片号如何决定范围

`shard_index: Option<u32>` 是整个预取范围的控制旋钮。`filepaths_to_prefetch` 对每个段类型的每个路径键，都用 `paths.get(index as usize)`（Some 时）或 `paths.last()`（None 时）取单个路径。这意味着预取是「每个键取一个路径」，而不是「取所有分片的所有路径」。对记录段这种 `file_path` 里可能有多个键（如 id_to_user_id、user_id_to_id、data、metadata 等）的段，预取会把每个键在当前分片的路径都搬进缓存——数量等于键数，不随分片数增长。

这里有个容易忽略的健壮性细节：`paths.get(index)` 返回的是 `Option<&String>`，如果分片号越界（请求的 shard_index 超过段实际拥有的路径数），`get` 返回 None，那个键就被静默跳过，不报错也不补位。这意味着预取对「段分片数少于查询分片号」这种情况是宽容的——它少搬一点数据，但不会让查询失败。这与「预取是加速器而非必需步骤」的整体定位一致。

对量化 SPANN 段，三个键 `QUANTIZED_SPANN_CLUSTER`、`QUANTIZED_SPANN_EMBEDDING_METADATA`、`QUANTIZED_SPANN_SCALAR_METADATA` 是硬编码的数组，每个键同样按分片号取一条路径。对普通 SPANN 段则只读 `POSTING_LIST_PATH` 一个键——因为 SPANN 的中心图在运行时另外加载，posting list 才是按块存储的主体。

<figure class="wiki-viz" data-viz="chroma-ps-arch-layers" data-kind="arch-layers" data-title="PrefetchSegment 在编排层、算子层、provider 层与对象存储之间的位置与依赖方向"></figure>

## 怎么实现的

### 第一步：编排器在 initial_tasks 里构造预取任务

以 get 为例，`initial_tasks` 先造 `PrefetchSegmentOperator::new()`，配 `PrefetchSegmentInput::new_with_shard(record_segment, provider, Some(shard_index))`，用 `wrap` 包成 `TaskMessage`，附带 receiver 与取消令牌。整个过程不阻塞——任务被投进 dispatcher 后就返回，接着造下一个预取任务与拉日志任务。

### 第二步：用脱离主链的 span 包住预取

每个预取任务都配一个 `tracing::info_span!(parent: None, "Prefetch record segment", segment_id = %segment.id)`。父 span 设为 None，意味着它不挂在当前查询的 span 树下面；主链只通过 `Span::current().add_link(prefetch_span.context().span().span_context().clone())` 建立一个链接。这样追踪系统里能看到预取发生过，但主查询的耗时不会把它算进去。

### 第三步：算子检查段类型白名单

`run` 拿到输入后第一件事是 `if !input.segment.prefetch_supported()`，不支持就直接返回 `UnsupportedSegmentType` 错误。这个检查把四类 blockfile 段与 HNSW 段区分开：前者走这里的逐块预热，后者走索引 provider 的整图加载。

### 第四步：按分片号生成路径清单

`input.segment.filepaths_to_prefetch(input.shard_index)` 返回 `Vec<String>`。量化 SPANN 取三个固定键，SPANN 取 posting list 键，元数据/记录段遍历所有键并跳过布隆过滤器键。每个键只取当前分片的一个路径——预取范围被精确控制在一个分片内。

### 第五步：每个路径解析 id 后并发拉取

对清单里每个路径，`extract_prefix_and_id` 解析出 `(prefix, blockfile_id)`，然后 `blockfile_provider.prefetch(&blockfile_id, prefix)`。所有 future 收进 `FuturesUnordered`——这是关键选择：它不保证顺序，哪个块先拉完就先处理哪个，最大化 I/O 并发。

### 第六步：累计块数并返回

`while let Some(result) = futures.next().await` 逐个收割，`total_blocks_fetched += result?` 累加。任何一个块拉取失败，`?` 就让整个循环提前返回错误——但如前所述，编排器对预取错误并不敏感。成功时返回 `PrefetchSegmentOutput { num_blocks_fetched: total_blocks_fetched }`。

### 第七步：后续算子命中已热的缓存

预取完成后，缓存里已经有这次查询要用的 blockfile。后面 `Filter`、`Knn`、`Projection` 等算子读段时，`BlockfileProvider` 从缓存直接返回，不再走对象存储。这就是「把读延迟从关键路径挪走」的落点——预取本身花的时间与拉日志、建 reader 并行，不额外串在查询前面。

<figure class="wiki-viz" data-viz="chroma-ps-sequence-diagram" data-kind="sequence-diagram" data-title="一次 get 查询中预取任务、拉日志任务与主链算子的时序关系"></figure>

## 一次操作里数据怎么变

用一个两分片（num_shards=2）的查询看预取清单如何随分片号变化。假设一个记录段的 `file_path` 有四个键：`id_to_user_id`、`user_id_to_id`、`data`、`metadata`，每个键下有两条路径（分片 0 与分片 1）；元数据段有三个键：`metadata`、`index`、`string`（各两条路径）。

查询落在分片 0（`shard_index = Some(0)`）。`GetOrchestrator::initial_tasks` 派发两个预取任务：

| 任务 | 段类型 | shard_index | 生成的路径清单 | 预热范围 |
|---|---|---|---|---|
| 预取记录段 | BlockfileRecord | Some(0) | 4 条（四个键各取 paths[0]） | 分片 0 的全部记录段 blockfile |
| 预取元数据段 | BlockfileMetadata | Some(0) | 3 条（三个键各取 paths[0]） | 分片 0 的全部元数据段 blockfile |

两个任务各自把路径清单里的每个 blockfile 并发拉进缓存。假设缓存本来是空的，每个 blockfile 含 8 个 block，则记录段预取返回 `num_blocks_fetched = 32`，元数据段返回 24。这两个数字与拉日志任务并行产生，主链在等日志时缓存就已经热了。

换成 `shard_index = None`（`new()` 默认）：`filepaths_to_prefetch` 对每个键取 `paths.last()`，也就是分片 1 的路径。这意味着默认构造的预取会预热最后一个分片——这是给「只有一个活动分片」场景的简化入口，多分片编排器都显式传 `Some`。

再看段类型不支持的情况。若某个编排器误把 HNSW 段交给预取算子，`prefetch_supported()` 返回 false，`run` 立刻返回 `UnsupportedSegmentType(Hnsw)`，`FuturesUnordered` 一个任务都没起，`num_blocks_fetched` 无意义。主链的 handler 收到错误后什么都不做，查询继续走 HNSW provider 自己的加载路径——预取失败不会拖垮查询。

最后看写穿缓存的边界：`test_loads_blocks_into_cache` 里，flush 段时写穿缓存，所以第一次预取返回 0（数据已在缓存）；`clear()` 之后第二次预取返回大于 0。这个对照说明预取的效果只在「缓存冷」时可见——如果缓存本来就是热的，预取是纯粹的 noop。

再补一个越界的例子：假设记录段实际只有两个分片（每个键 2 条路径），而查询传了 `shard_index = Some(5)`。`paths.get(5)` 对每个键都返回 None，于是 `filepaths_to_prefetch` 返回空清单，`run` 里的 `FuturesUnordered` 一个任务都没有，`while let Some(result)` 循环立即结束，返回 `num_blocks_fetched = 0`。整段代码不 panic、不报错——预取温和地把「没有可搬的块」当成正常结果。这对于分片路由出错或段正在重建（路径还没写全）的场景很重要：查询会继续走下去，只是没有预热加速。

最后把这些数字串成一条时间线：t0 时 `initial_tasks` 投出两个预取与一个拉日志；t1 时两个预取的 blockfile 陆续进缓存，拉日志也陆续返回；t2 时 `FilterLogsForShard → Filter → Limit` 在主链推进，缓存已经热了；t3 时 `Projection` 读段全部命中缓存。整个过程里没有任何一步是「等预取做完才继续」——这就是时序图想表达的并行性。

## 关键取舍

**整段预热而不是精确按 id 取。** 预取按段的文件清单整批搬，不挑具体查哪些 offset id。代价是可能预热了本次查询用不到的 blockfile；收益是逻辑极简——不需要先知道查询结果再决定读什么，可以在 `initial_tasks` 阶段就并行启动。对 blockfile 这种以块为单位、块内数据局部性强的存储，多搬几个块的代价通常低于精确索引的复杂度。

**尽力而为、不取消、不等回执。** `errors_when_sender_dropped()` 为 false、`can_cancel()` 为 false、`num_blocks_fetched` 标 `#[allow(dead_code)]`——三个信号共同说明预取是「加速器」而非「必需步骤」。代价是错误被静默吞掉（可能缓存没热，查询变慢但不报错）；收益是预取永远不会成为查询失败的原因，也不会因为主链提前结束而被半途取消留下半成品。

**按分片收敛范围。** `shard_index: Option<u32>` 让每个分片只预热自己的 blockfile。代价是跨分片查询要分别预热多个分片（每个编排实例只管自己那片）；收益是单分片的预取量恒定——不随集合总分片数增长。这与 chroma 全仓的分片路由纪律一致。

**白名单排除 HNSW。** 只有四类 blockfile 段支持预取，HNSW 走独立加载路径。代价是预取不是通用的「搬数据」原语；收益是每种索引类型用最适合自己的加载策略——图索引整图缓存、blockfile 索引逐块预热，不强行统一。

**脱离主链的 span。** 预取用 `parent: None` 的 span，只以 link 关联。代价是追踪树里预取与主查询不是父子关系，排查时需要跨 link 跳转；收益是主查询耗时统计不被后台预热污染，性能数据更真实。

## 边界与常见误解

**误解一：以为预取会加速所有段。** 它只支持元数据段、记录段、SPANN 段、量化 SPANN 段四类。HNSW 段不在白名单，走的是索引 provider 自己的加载路径。

**误解二：以为预取是按查询 id 精确取数据。** 它按段的 `file_path` 清单整段搬，不挑具体 id。精确按 id 的预热发生在 `Projection::run` 里的 `load_id_to_data`，那是段内部另一级的预取。

**误解三：以为 `num_blocks_fetched` 是计费或进度指标。** 它只在测试里被断言，生产代码用 `#[allow(dead_code)]` 标记不读。预取的结果对编排器没有语义价值。

**误解四：以为预取失败会让查询失败。** 不会。`errors_when_sender_dropped()` 返回 false，编排器的预取 handler 通常什么都不做。预取只是加速器，失败最多让查询变慢。

**误解五：以为 `shard_index=None` 会预热所有分片。** 恰恰相反，它只预热最后一个分片（`paths.last()`），注释写明是「active (last) shard」。要预热指定分片必须传 `Some(index)`。

**误解六：以为布隆过滤器也会随段一起预取。** `filepaths_to_prefetch` 对元数据/记录段遍历键时明确 `skip USER_ID_BLOOM_FILTER`。布隆过滤器走独立的加载路径，不在这个清单里。

**误解七：以为 HashMapBlockfileProvider 也能预取。** `BlockfileProvider::prefetch` 对 HashMap 变体直接 `unimplemented!()`。只有 Arrow provider 真正实现逐块预热——内存 provider 本来就在内存里，无需预热。

**误解八：以为预取任务串在查询前面。** 它在 `initial_tasks` 阶段与拉日志任务同时投出，是并行的；而且 span 用 `parent: None` 脱离主链，耗时不计入主查询。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/worker/src/execution/operators/prefetch_segment.rs` | `PrefetchSegmentOperator` / `run` | 零字段算子，检查白名单、并发预热、累计块数 |
| `rust/worker/src/execution/operators/prefetch_segment.rs` | `PrefetchSegmentInput` / `num_blocks_fetched` | 段/provider/分片号三字段输入与仅供测试的输出计数 |
| `rust/types/src/segment.rs` | `prefetch_supported` | 四类段白名单，排除 HNSW |
| `rust/types/src/segment.rs` | `filepaths_to_prefetch` | 按段类型与分片号生成 blockfile 路径清单 |
| `rust/blockstore/src/provider.rs` | `prefetch` | provider 分发：HashMap 不支持，Arrow 真正拉块 |
| `rust/worker/src/execution/orchestration/get.rs` | `initial_tasks` | get 查询并行派发记录段与元数据段预取 |
| `rust/worker/src/execution/orchestration/knn_filter.rs` | `initial_tasks` | knn 查询并行派发向量段、记录段、元数据段预取 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`prefetch_segment.rs` 是本页所有符号的出处，`test_loads_blocks_into_cache` 用清缓存前后的对照验证预取效果。
- [Chroma 官方文档：Collections](https://docs.trychroma.com/docs/collections/overview)：集合与段的基本概念，理解预取面向的 blockfile 存储形态。

## 与主核 / AI 的关系

主核（多模态数据库内核）的 buffer pool 在页面首次访问时才从磁盘加载，属于「按需换入」；Chroma 的预取在查询起步就按段清单批量把 blockfile 搬进缓存，属于「预测性预热」。两者都是用内存换 I/O，但触发时机相反：一个是 miss 时同步加载，一个是 miss 之前异步预热。

对 agent 工程有三条启示。其一，**把可并行的 I/O 提前到起步阶段**：预取与拉日志并行，让主链等待最慢那一步时其他数据已经就位——agent 能在发请求的同时预加载上下文、模型或索引，压缩端到端延迟。其二，**加速器要与正确性解耦**：预取失败被静默吞掉、结果不参与编排决策，这种「best-effort」设计让优化不会因为自身故障拖垮主流程。其三，**可观测性要区分主链与后台**：预取 span 用 `parent: None` 加 link，既保留了「发生过」的证据，又不污染主查询耗时统计——agent 诊断性能时才能分清哪段是真正在关键路径上的等待。
