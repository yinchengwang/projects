---
project: chroma
feature: snapshot-cache
title: SnapshotCache 快照缓存：热读路径不必反复解析整份快照树
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/snapshot_cache.rs
    symbols: [SnapshotCache, get, put]
  - path: rust/wal3/src/interfaces/s3/mod.rs
    symbols: [snapshot_load, uncached_snapshot_load]
  - path: rust/wal3/src/reader.rs
    symbols: [with_cache, scan_with_cache, cache]
  - path: rust/wal3/src/gc.rs
    symbols: [drop_snapshot, replace_snapshot]
  - path: rust/log-service/src/lib.rs
    symbols: [PersistentSnapshotCache, CachedBytes, snapshot_cache_for_collection, cache_key, get_errors]
  - path: rust/wal3/src/lib.rs
    symbols: [SnapshotPointer, Snapshot]
---

# SnapshotCache 快照缓存：热读路径不必反复解析整份快照树

## 先讲个场景

一次 PullLogs 请求要从位点 5000 开始扫日志。`LogReader` 先加载清单，发现位点落在某个快照指针的覆盖范围内——快照是一棵树，根指针指向若干子快照，子快照再指向真正存放记录的 parquet 片段。要拿到 5000 之后的记录，读方必须沿指针一层层展开，直到凑齐所有相关片段。展开一个快照意味着一次对象存储 GET 加一次 JSON 反序列化；一棵深度三、每层四个节点的树就是十几次往返。

问题是同一个集合的热读请求往往高度重叠：几十个查询都落在同一份快照覆盖的位点上，每次都从头展开一遍同样的树。更糟的是 GC 也要展开同一批快照来计算删除计划——读路径与回收路径重复做同一件事。

`SnapshotCache` 就是把"指针 → 已展开快照"这份映射缓存起来的 trait。它只有 `get` 与 `put` 两个异步方法，可以是一个真正的持久缓存（`PersistentSnapshotCache`），也可以是一个什么都不做的空实现 `()`。读方拿到缓存后，展开树时先查缓存，命中就省掉一次 GET 与反序列化；未命中才回源，并把结果写回缓存。这一页讲这份缓存的键如何构造、缓存错误为什么被当作未命中、以及读路径与 GC 路径如何共用它。

<figure class="wiki-viz" data-viz="chroma-sc-segments" data-kind="array-segments" data-title="SnapshotCache 的缓存键被切成的连续分段：集合 ID、固定分隔符与快照路径"></figure>

## 一句话职责

`SnapshotCache` 是一个只有 `get`/`put` 的异步 trait，把 `SnapshotPointer` 映射到已反序列化的 `Snapshot`；生产实现 `PersistentSnapshotCache` 用 `{collection_id}::snapshot::{path_to_snapshot}` 作键把快照字节存进持久缓存，读方展开快照树与 GC 计算删除计划时先查它，命中即跳过对象存储 GET 与 JSON 解析，从而让热读路径不必反复展开同一棵树。

## 机制是什么

### 为什么快照值得单独缓存

WAL3 的清单为了保持小巧，把大量片段指针折叠进快照树：一个根快照可以递归引用子快照，子快照再引用片段。读方从清单里筛出与查询位点重叠的顶层指针后，必须逐层展开。这意味着一条读路径的成本是"树高 × 每层节点数"次对象存储往返，而同一位点的重复请求会重复支付这笔成本。快照一旦写入就不可变——它由快照路径（内含摘要）唯一命名，内容永不改变。不可变性是缓存能安全成立的根基：不需要失效协议，键相同就代表内容相同。

### trait 只有两个方法，且可为空实现

```rust
#[async_trait::async_trait]
pub trait SnapshotCache: Send + Sync + 'static {
    async fn get(&self, ptr: &SnapshotPointer) -> Result<Option<Snapshot>, Error>;
    async fn put(&self, ptr: &SnapshotPointer, snapshot: &Snapshot) -> Result<(), Error>;
}
```

`get` 返回 `Option<Snapshot>`：命中是 `Some`，未命中是 `None`，两者都是正常路径；只有真正的错误才走 `Err`。`put` 把指针与快照配对写进缓存。`()` 类型的实现让"没有缓存"成为一个零成本的合法配置——`get` 永远返回 `Ok(None)`，`put` 什么都不做。`Arc<dyn SnapshotCache>` 也有实现，把调用转发到内部对象，这样缓存可以被多个读者共享而不需要每个都持有具体类型。

### 生产实现：PersistentSnapshotCache

`PersistentSnapshotCache` 持有四个字段：`collection_id`、`cache`（`Arc<dyn PersistentCache<String, CachedBytes>>`）、以及三个 `Counter<u64>` 指标——`get_errors`、`serialization_errors`、`deserialization_errors`。它把一个通用的字符串键值缓存适配成 WAL3 需要的快照缓存。三个计数器把"缓存层自己出问题"与"快照真的取不到"分开：缓存故障不该让读请求失败，只该被记指标后回源。

### 缓存键的结构

```rust
fn cache_key(&self, ptr: &SnapshotPointer) -> String {
    format!("{}::snapshot::{}", self.collection_id, ptr.path_to_snapshot)
}
```

键由三段拼成：集合 UUID、固定字面量 `::snapshot::`、快照文件路径。集合 ID 在前保证不同集合的快照不会串；路径在后保证同一集合里不同快照各有自己的条目。这个键与清单缓存的键 `cache_key_for_manifest_and_etag(collection_id)` 是两套独立命名空间——前者按快照粒度，后者按集合粒度，互不干扰。

### CachedBytes 与加权缓存

`CachedBytes` 是一个 `bytes: Vec<u8>` 加 `version: Option<u64>` 的包装，`new(bytes)` 把 version 设为 1。它实现 `chroma_cache::Weighted`，`weight()` 返回字节数——底层缓存按字节数做淘汰，而不是按条目数。这很重要：一份大快照可能占几兆字节，若按条目计权，少量大快照就会把缓存撑爆。

### get：所有错误都降级为未命中

`PersistentSnapshotCache::get` 先构造键，调底层 `cache.get(&key)`：

- 命中且反序列化成功 → 返回 `Ok(Some(snapshot))`。
- 命中但 JSON 损坏 → `deserialization_errors.add(1, &[])`，记 warn，返回 `Ok(None)`。
- 底层缓存报错 → `get_errors.add(1, &[])`，记 warn，返回 `Ok(None)`。
- 未命中 → 返回 `Ok(None)`。

注意三条失败路径全部返回 `Ok(None)` 而不是 `Err`。这是刻意的降级：缓存是加速手段，不是数据来源；缓存坏了就从对象存储取，读请求照样能成功。`put` 那边同理——序列化失败记 `serialization_errors` 后 `return Ok(())`，不阻断调用方。

### snapshot_cache_for_collection：缓存可关可开

`LogService` 的这个方法根据 `self.cache` 是否为 `Some` 决定返回什么：有缓存就包一个 `PersistentSnapshotCache`（带上三个指标计数器的克隆），没有就返回 `Arc::new(())`——空实现。于是上层所有代码都只面对 `Arc<dyn SnapshotCache>`，不需要知道当前部署有没有缓存。这个模式让嵌入式部署（无外部缓存服务）与分布式部署（有 Redis 之类）共用同一套读取代码。

### 读路径：scan_with_cache 的逐层查缓存

`LogReader` 持有一个 `cache: Option<Arc<dyn SnapshotCache>>`，`with_cache` 方法可以设置它。`scan_with_cache` 按层展开快照树时，对每个待展开的指针并发执行一段异步块：先查 `cache.get(s)`，命中直接返回；未命中才调 `manifest_consumer.snapshot_load(s)` 回源，成功后 `cache.put(s, snap)` 写回。每层用 `try_join_all` 等待全部展开，再把子快照与片段并入下一轮。若没有配置缓存，则完全跳过 get/put，直接 `snapshot_load`。

### snapshot_load：缓存优先，回源兜底

`rust/wal3/src/interfaces/s3/mod.rs` 里的 `snapshot_load` 函数也做同样的事：先 `snapshot_cache.get(pointer)`，命中即返回；未命中或报错（报错时记一条 ERROR 级事件）就调 `uncached_snapshot_load` 真正访问对象存储，后者用 `ExponentialBackoff` 对限流做退避重试。这个函数的调用方包括清单管理器的 `snapshot_load` 实现与 GC 的快照展开——所以缓存同时服务读路径与回收路径。

### GC 路径也查缓存

`Garbage::drop_snapshot` 与 `replace_snapshot` 展开快照时都先查 `snapshot_cache.get(ptr)`，未命中才 `manifest_publisher.snapshot_load(ptr)`，两者都没有才报 `MissingSnapshot`。这意味着刚被读请求展开过的快照，紧接着被 GC 展开时可以直接命中——两个本来独立的路径因为共享同一份缓存而省掉重复往返。

<figure class="wiki-viz" data-viz="chroma-sc-layers" data-kind="layer-graph" data-title="同一份 SnapshotCache 在 LogService、wal3 读路径与 GC 路径三层各存一份的差异"></figure>

## 数据结构长什么样

### 两个 trait 实现与一个空实现

| 类型 | `get` 行为 | `put` 行为 | 用在何处 |
|---|---|---|---|
| `PersistentSnapshotCache` | 查底层缓存 + 反序列化，错误降级为 `None` | 序列化后 `insert`，错误只记指标 | 生产 LogService |
| `()` | 永远 `Ok(None)` | `Ok(())`，什么都不做 | 未配置缓存的部署 |
| `Arc<dyn SnapshotCache>` | 转发到内部对象 | 转发到内部对象 | 所有需要共享缓存的上层 |

三种实现让"有缓存"与"没缓存"在调用方完全同形。测试代码里还有 `TestingSnapshotCache` 与 `MockSnapshotCache`，它们用 `Mutex<HashMap>` 记录 put 了什么，用来断言热点快照确实被写进缓存。

### SnapshotPointer 与 Snapshot 的关系

`SnapshotPointer` 是清单里的轻量指针，字段包括 `path_to_snapshot`、`setsum`、`depth`、`start`、`limit`、`num_bytes`。`Snapshot` 是展开后的完整内容，含 `snapshots: Vec<SnapshotPointer>`、`fragments: Vec<Fragment>`、`setsum`、`path`、`writer`。缓存存的正是"`SnapshotPointer` → `Snapshot`"这一对：键取指针的路径，值是展开后的完整结构。

| 对象 | 体量 | 存放位置 | 谁持有它 |
|---|---|---|---|
| `SnapshotPointer` | 几十字节 | 清单 JSON 里 | `Manifest.snapshots` |
| `Snapshot` | 可达数兆字节 | 对象存储上的 JSON 文件 | 展开后的内存结构 |
| 缓存条目 | 与 `Snapshot` 等大 | 持久缓存（`CachedBytes`） | `PersistentCache` |

### 键的三段与命名空间隔离

```
{collection_id}::snapshot::{path_to_snapshot}
```

第一段是 `CollectionUuid`，第二段是固定字面量，第三段是快照路径（如 `snapshot/SNAPSHOT.<setsum>`）。这个结构与清单缓存键 `{collection_id}::manifest` 不同——命名空间隔离让同一底层缓存可以装两类对象而互不覆盖。路径本身已含内容摘要，所以快照内容变化必然产生新路径，旧键自然失效，不需要显式删除。

### 三个指标的语义

| 计数器 | 触发点 | 含义 |
|---|---|---|
| `snapshot_cache_get_errors` | 底层 `cache.get` 返回错误 | 缓存服务故障，读请求回源 |
| `snapshot_cache_serialization_errors` | `serde_json::to_vec` 失败 | 写缓存失败，不影响读结果 |
| `snapshot_cache_deserialization_errors` | `serde_json::from_slice` 失败 | 缓存内容损坏，回源重取 |

三个计数器都在 `LogServiceMetrics` 里用 OTel meter 构造，并在构造 `PersistentSnapshotCache` 时克隆进去。它们让运维能区分"缓存服务挂了"与"快照本身坏了"——前者读请求仍成功，后者读请求会报 `CorruptManifest`。

### LogReader 里的缓存槽位

```rust
cache: Option<Arc<dyn SnapshotCache>>,
```

`Option` 而非裸 `Arc` 让"没有缓存"能免掉一次 `Arc` 克隆与虚调用。`with_cache(&mut self, cache: Arc<dyn SnapshotCache>)` 在 reader 构造后注入缓存——`get_log_reader` 创建 reader 后再注入是常见顺序。

### 缓存条目的物理形态

底层 `PersistentCache<String, CachedBytes>` 把每个快照序列化成 JSON 字节数组后交给缓存服务。键是 `{collection_id}::snapshot::{path}`，值是 `CachedBytes`，其 `version` 字段恒为 1——这是给底层缓存做乐观并发用的，但快照不可变，所以版本从不递增。`weight()` 返回 `bytes.len()`，底层按总字节数做淘汰。若一个集合有深度三、每层四个节点的快照树，整棵树展开后约几十兆字节，会占掉相应大小的缓存配额——这就是为什么权重必须按字节而不是按条目算。

### 与清单缓存的对照

`LogService` 里还有一条独立的清单缓存路径：`cache_key_for_manifest_and_etag(collection_id)` 缓存 `ManifestAndWitness`，读时先 `cache.get` 再 `log_reader.verify(c)` 发一次 S3 HEAD 校验 ETag，命中才复用，否则全量 GET。快照缓存完全没有 HEAD 校验这一步——因为快照不可变，键本身就唯一确定内容。这个对照把两类缓存的根本差异摆得很清楚：会变的对象需要"缓存 + 校验"，不变的对象只需要"缓存"。

### 测试替身如何锁住行为

`rust/wal3/tests/` 下的 `TestingSnapshotCache` 与 `MockSnapshotCache` 都用 `Mutex<HashMap<String, Snapshot>>` 实现 get/put，让测试能断言两件事：其一，`scan_with_cache` 展开树时确实把每个回源的快照写进了缓存；其二，第二次扫描相同位点时 `get` 被调用而 `snapshot_load` 没有被调用。这些测试把"命中即跳过对象存储"从一句注释变成可回归验证的性质——若有人误删了 `cache.put` 调用，测试会立刻发现缓存始终为空。

<figure class="wiki-viz" data-viz="chroma-sc-trace" data-kind="trace-path" data-title="一次命中缓存的快照展开轨迹：走过的点与跳过的对象存储 GET"></figure>

## 怎么实现的

### 第一步：为集合构造缓存适配器

`snapshot_cache_for_collection(collection_id)` 检查 `self.cache`。有缓存时构造 `PersistentSnapshotCache`，把集合 ID、底层缓存句柄与三个指标计数器克隆进去；没有时返回 `Arc::new(())`。调用方统一拿到 `Arc<dyn SnapshotCache>`，之后的代码不需要分支。

### 第二步：读请求创建 reader 时注入缓存

`make_log_reader` 先取 `snapshot_cache_for_collection`，把它放进 `FactoryCreationContext`，再让工厂造出 `LogReader`。`LogReader::with_cache` 把 `Arc` 存进自己的 `cache` 字段——这一步让 `scan_with_cache` 能查到缓存。

### 第三步：展开树时并发查缓存

`scan_with_cache` 的 `while !snapshots.is_empty()` 循环里，为当前层每个指针构造一个异步块：克隆一份 `Arc`，先 `cache.get(s)`；命中就返回快照，未命中就 `manifest_consumer.snapshot_load(s)` 回源，成功后 `cache.put(s, snap)`。`try_join_all` 并发等待整层，比逐个串行展开快得多。

### 第四步：把展开结果并入下一轮

得到整层结果后，代码用 `std::iter::zip(resolved.iter(), std::mem::take(&mut snapshots))` 把每个结果与它对应的指针配对：成功就把子快照与片段追加进待处理集合，失败就报 `CorruptManifest("snapshot ... is missing")`。这个循环直到没有未展开的快照为止。

### 第五步：命中时跳过什么

一次命中省掉的是 `uncached_snapshot_load` 整条链：对象存储 `get_with_e_tag` 请求、JSON 反序列化、以及失败时的 `ExponentialBackoff` 退避重试。在深度三的快照树上，若每一层都命中，整次扫描的对象存储往返从十几次降到零（清单本身另有缓存路径）。

### 第六步：snapshot_load 的兜底顺序

`snapshot_load` 函数先查缓存，命中直接返回；未命中或报错都记事件后调 `uncached_snapshot_load`。它不区分"缓存明确说没有"与"缓存服务出错"——两者都回源。这个设计让缓存故障对上层完全透明。

### 第七步：GC 复用同一份缓存

`Garbage::drop_snapshot` 与 `replace_snapshot` 也都先查 `snapshot_cache.get(ptr)`。因为 GC 与读请求通常作用于同一集合的同一批快照，读热的快照在 GC 展开时往往仍在缓存里。缓存因此同时降低了读延迟与回收成本。

### 第八步：写回只在回源成功时发生

`get` 未命中 → 回源 → `put` 写回，这条链保证缓存里只出现真实存在过的快照。`put` 用 `serde_json::to_vec` 序列化，失败记指标后静默返回——缓存写失败不影响已经拿到的读结果。下一次读仍会未命中并回源，具备自愈性。

### 第九步：缓存不可变，无需失效协议

快照路径由内容摘要命名，写入后永不改变。因此缓存条目一旦写入就永远有效——不需要 TTL、不需要版本号比对、不需要主动失效。这是快照缓存比清单缓存简单的根本原因：清单会被写入更新，必须用 ETag 做 HEAD 校验；快照则完全不可变。

### 第十步：空实现的零成本路径

未配置缓存时 `Arc<()>` 的 `get` 直接返回 `Ok(None)`，`put` 直接返回 `Ok(())`。`scan_with_cache` 里若 `cache` 为 `None`，连这两个虚调用都省掉。这让嵌入式部署不引入任何额外依赖就能跑通同一套代码。

## 一次操作里数据怎么变

假设一个集合有一棵两层的快照树：根 S0 指向子 S1、S2，S1 指向片段 F1、F2，S2 指向 F3；缓存当前为空。

| 步 | 操作 | 缓存状态 | 对象存储往返 | 结果 |
|---|---|---|---|---|
| 0 | reader 注入缓存 | 空 | — | `cache` 字段为 `Some` |
| 1 | 扫描位点落在 S0 | 空 | GET S0 | 展开 S0，得到 S1、S2 |
| 2 | `put(S0)` | S0 | — | 写回成功 |
| 3 | 展开 S1、S2 | S0 | GET S1、S2 | 各展开一层 |
| 4 | `put(S1)`、`put(S2)` | S0,S1,S2 | — | 写回成功 |
| 5 | 第二次相同查询 | S0,S1,S2 | 0 | 三层全命中，直接得片段 |
| 6 | GC 展开同一棵树 | S0,S1,S2 | 0 | 命中缓存，省掉重复展开 |

第 5 步是热读的收益点：第二次查询不再访问对象存储上的快照文件。第 6 步说明收益外溢到 GC——它计算删除计划时展开的正是这批快照。

第 3 步有个细节：`try_join_all` 并发展开 S1 与 S2，两个 `get` 同时未命中，两个回源请求同时发出。这意味着"并发展开"并不等于"只读一次"——若很多请求在同一时刻冷启动展开同一棵树，它们会各自回源、各自写缓存。这是缓存冷启动的轻微浪费，但因为快照不可变，多个副本内容一致，不会造成错误。

再考虑缓存服务故障。假设第 3 步的 `cache.get(S1)` 返回错误：`PersistentSnapshotCache` 记 `get_errors` 计数、记 warn、返回 `Ok(None)`；reader 把它当未命中，回源取 S1，`put` 时若底层缓存仍报错，序列化后 `insert` 失败不返回错误。整次查询仍然成功——缓存完全降级为透明层。这也是为什么三个 OTel 计数器存在：它们把"降级发生"变成可观测信号，而不是静默吞掉。

最后看一个冷启动的极端情形：十个查询同时落在 S0 覆盖的位点上，缓存为空。十个 reader 各自 `cache.get(S0)` 都返回 `None`，于是十份并发的 `uncached_snapshot_load` 同时打向对象存储。这不是 bug——快照不可变保证十份结果逐字节相同，十个 `put` 写入的是同一个键、同一份值，后写覆盖先写没有任何语义差异。代价是冷启动时多花了几倍往返，但这笔开销只付一次：第十一个查询开始就能命中。若部署在意冷启动尖峰，可以在服务启动后预热热点集合的快照缓存——不过源码里没有这样的预热机制，这是上层可以自行添加的运维手段，而不是 wal3 的内建能力。

## 关键取舍

### 错误降级为未命中，而不是让请求失败

好处是缓存服务的任何故障都不影响读可用性，代价是故障期间所有请求都回源，可能放大对象存储压力。选择降级是因为缓存是加速层而非数据源——让加速层成为单点故障比偶尔慢一点更糟。

### 快照不可变换来零失效成本

好处是不需要 TTL 与版本校验，缓存 hit 就是对的；代价是每次快照内容变化都产生新路径与新缓存条目，旧条目只能靠底层缓存的容量淘汰清理。对快照这种写多读多、内容不变的对象，这个取舍非常划算。

### trait 用两个方法而不是一个通用 get_or_load

把"查"与"写"分开，让 `scan_with_cache` 能并发查整层、统一回源、再统一写回；若做成 `get_or_load(ptr, loader)`，每个指针都得各自携带 loader，反而更难写并发。代价是调用方要自己记住回源后写回——目前所有调用点都做对了。

### 空实现代替 Option 分支

`()` 实现让上层只面对一个 trait 对象，不必到处 `if let Some(cache)`。代价是空实现会走两次虚调用（get/put）却什么也不做——在缓存本就不存在的部署里这是微小的浪费，换来的是代码路径统一。

## 边界与常见误解

**误解一：以为 `get` 返回 `Err` 表示缓存未命中。** 未命中是 `Ok(None)`；`Err` 保留给真正的错误，而 `PersistentSnapshotCache` 把所有底层错误都降级成 `Ok(None)` 了。

**误解二：以为缓存条目需要 TTL 失效。** 不需要。快照按内容摘要命名且不可变，键相同内容必相同；清单才需要 ETag 校验，两者是不同对象。

**误解三：以为缓存键只含快照路径。** 还含集合 ID 前缀，且中间有固定的 `::snapshot::` 分隔符，与清单缓存的命名空间隔离。

**误解四：以为缓存故障会让 PullLogs 失败。** 不会。`get` 的三种失败都记指标后返回 `Ok(None)`，读请求回源；`put` 失败只记指标并静默返回。

**误解五：以为 `CachedBytes` 按条目数计权。** 它实现 `Weighted`，`weight()` 返回字节数——底层缓存按字节淘汰，大快照会占掉更多配额。

**误解六：以为 `()` 实现只是测试占位。** 它是生产路径的一部分：`snapshot_cache_for_collection` 在没有配置缓存时返回 `Arc::new(())`，让嵌入式部署零成本跳过缓存。

**误解七：以为 GC 与读路径用不同缓存。** 它们共享同一个 `Arc<dyn SnapshotCache>`——`Garbage::drop_snapshot` 与 `LogReader::scan_with_cache` 都调 `get`，所以读热的快照能被 GC 直接命中。

**误解八：以为并发展开同一层只会回源一次。** 不会。每个指针各自 `get`，全未命中时各自回源并各自写回；快照不可变保证多份副本内容一致，只是浪费了几次往返。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/snapshot_cache.rs` | `SnapshotCache` | 只有 get/put 的异步 trait，`()` 与 `Arc<dyn>` 两种实现 |
| `rust/wal3/src/interfaces/s3/mod.rs` | `snapshot_load` / `uncached_snapshot_load` | 缓存优先、回源兜底的实际加载函数 |
| `rust/wal3/src/reader.rs` | `with_cache` / `scan_with_cache` | 注入缓存与逐层并发查缓存的展开循环 |
| `rust/wal3/src/gc.rs` | `drop_snapshot` / `replace_snapshot` | GC 展开快照时也先查缓存 |
| `rust/log-service/src/lib.rs` | `PersistentSnapshotCache` | 生产实现：键构造、错误降级、三个指标 |
| `rust/log-service/src/lib.rs` | `CachedBytes` | 带字节权重的缓存值包装 |
| `rust/log-service/src/lib.rs` | `snapshot_cache_for_collection` | 按集合构造缓存适配器或空实现 |
| `rust/wal3/src/lib.rs` | `SnapshotPointer` / `Snapshot` | 被缓存的指针与展开后的完整结构 |

## 参考

- [Chroma 官方源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/snapshot_cache.rs`、`rust/wal3/src/reader.rs` 与 `rust/log-service/src/lib.rs` 中本页符号的出处。
- [Chroma 官方文档](https://docs.trychroma.com/)：集合、日志与快照树的整体架构说明。
- [Rust async_trait 文档](https://docs.rs/async-trait/latest/async_trait/)：trait 上异步方法的实现方式，本页 `SnapshotCache` 的 `#[async_trait]` 来源。

## 与主核 / AI 的关系

主核的缓冲池缓存页且页面可被修改，因此需要脏标记、锁与写回协议。Chroma 的快照缓存只存不可变对象，省掉了整套失效机制，代价是缓存粒度粗、冷启动会重复回源。对照这一页，五条工程启示：

1. **不可变对象是最容易缓存的东西。** 快照按内容摘要命名，键相同即内容相同，不需要 TTL 或版本校验。agent 设计缓存时，先问数据是否不可变——若是，失效问题直接消失。

2. **加速层的故障不该变成主链路故障。** 缓存错误全部降级为未命中并记指标。agent 把缓存、索引、预取这类加速组件接入主链路时，默认应让它们能透明降级。

3. **为降级路径留可观测信号。** 三个计数器分辨 get/序列化/反序列化三种故障。agent 做静默降级时必须同时留下指标，否则"慢了但没坏"的问题会长期不可见。

4. **并发展开与缓存写入要配对。** 每层并发查、回源后写回，让读路径与 GC 共享热点。agent 并行展开树状结构时，把缓存查询放在每个节点的任务里，比在外层做一次批量查询更自然。

5. **空实现是统一接口的好帮手。** `()` 让"没缓存"也遵守同一 trait，避免调用方到处分支。agent 设计可插拔组件时，提供一个正规的空实现，比让调用方写 `Option` 判断更干净。
