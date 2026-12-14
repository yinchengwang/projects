---
project: chroma
feature: logreader-scan-from-manifest
title: LogReader 从 Manifest 扫描读取：续读到哪算哪
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/reader.rs
    symbols: [Limits, scan_from_manifest, LogReader, scan_with_cache, post_process_fragments, ranges_overlap]
  - path: rust/wal3/src/manifest.rs
    symbols: [round_to_boundary, oldest_timestamp, next_write_timestamp]
  - path: rust/wal3/src/interfaces/mod.rs
    symbols: [ManifestConsumer, ManifestBoundsAndWitness]
  - path: rust/wal3/src/snapshot_cache.rs
    symbols: [SnapshotCache]
  - path: rust/log-service/src/lib.rs
    symbols: [read_fragments, read_fragments_via_cache, read_fragments_via_log_reader]
---

# LogReader 从 Manifest 扫描读取：续读到哪算哪

## 先讲个场景

你在写一个日志消费者，任务是把 chroma 集合里从位点 41 开始的变更逐批拉出来喂给下游索引。LogService 的 `PullLogs` 每批只给你 `batch_size` 条，你的循环是「拉一批、处理、记住最后一条的位点、下一批从那里继续」。这里有三个绕不开的问题。

第一，起始位点 41 可能正好落在某个片段的中间——片段覆盖 `[1, 100)`，你要的是 `[41, 91)`。读方不该把整个片段的 100 条都解析出来再丢掉前 40 条，而应该在解析后按位点裁剪。第二，`batch_size` 是一个上限：如果一批里横跨了三个片段、总共 500 条，你不能一次全读进内存，必须按 `max_records`、`max_bytes`、`max_files` 三个维度截断，读到哪算哪并返回下一位点。第三，也是最隐蔽的：起始位点可能落在已经被折叠进快照的旧区间里，内存中的 manifest 只有指向快照的指针、没有实际片段，这时一个纯内存的 `scan_from_manifest` 根本答不了，必须换一条会加载快照的路径。

这三件事分别对应源码里的三段：`scan_from_manifest` 在内存里按位点筛片段、`post_process_fragments` 按 Limits 截断、`scan_with_cache` 在需要时展开快照树。这一页就把这三者从起始位点参数到返回下一位点的全过程拆开，顺带讲清「同一份读取逻辑在不同层各存一份」和「几条工作线在时间上如何重叠」。

## 一句话职责

`LogReader` 是 wal3 日志的读取门面：它持有 `FragmentConsumer` 与 `ManifestConsumer` 两个泛型后端，`scan_from_manifest` 用一份已加载的 manifest 做纯内存筛选，`scan_with_cache` 则加载 manifest 并按需展开快照树，`post_process_fragments` 按 `Limits` 的三个上限把片段列表截断并置 `short_read`；三者一起实现「从指定位点续读、读到上限就停、返回片段让调用方推出下一位点」。

## 机制是什么

### 它解决什么

**第一，把「位点续读」变成一次内存筛选。** `scan_from_manifest(manifest, from, limits)` 接收一份已加载的 manifest 和一个起始位点，先按 `limits.max_records` 算出半开区间 `[from, from+max_records)`，再筛出与该区间重叠的片段、按 `start.offset()` 排序、逐段验证连续性。整个过程不碰对象存储——读方只要手里有 manifest，就能在内存里回答「从 41 开始该读哪几个片段」。这正是上一页讲的「读日志不遍历对象存储」在读取侧的具体兑现。

**第二，把上限做成三个正交的旋钮。** `Limits` 有 `max_files`、`max_bytes`、`max_records` 三个 `Option<u64>`，分别限制返回的文件数、总字节数、记录数。三者独立生效，`post_process_fragments` 依次应用。调用方按需组合：LogService 的 `read_fragments_via_cache` 给的是 `max_files = batch_size + 1`、`max_records = batch_size`、`max_bytes = None`——多给一个文件是为了跨过片段边界时仍能凑够记录数。

**第三，把「内存答不了」显式化。** `scan_from_manifest` 在两个地方返回 `None`：没有起点早于 from 的片段（说明要读的区间已在快照里），或没有终点晚于上界的片段（说明 manifest 太旧）。`None` 不是错误，而是一个「换路径」的信号——调用方转去 `scan_with_cache`，它会加载快照并继续。这条分路让纯内存快路径和需要 I/O 的完整路径互不污染。

### 它不解决什么

**不返回记录本身，只返回片段引用。** `scan*` 系列的返回值是 `Vec<Fragment>`，真正的记录要靠 `read_parquet` / `parse_parquet` 另行拉取和解析。所以它是一次「定位」而非「取数」。

**不记住下一位点。** `LogReader` 是无状态的读取器，它不维护「上次读到哪」。下一位点由调用方从返回片段的 `limit` 推出——`post_process_fragments` 截断时置 `short_read` 标志，告诉调用方「这次没读完，还有后续」。游标（`CursorStore`、`INTRINSIC_CURSOR`）是另一个组件的事。

**不做一致性快照校验。** `scan*` 不验证片段内容，那是 `scrub` 的职责。它信任 manifest 里的 `start`/`limit`/`num_bytes` 是正确的区间描述。

### 上下游是谁

- **上游**：`LogServer::read_fragments` 先试 `read_fragments_via_cache`，失败则走 `read_fragments_via_log_reader`，后者 `make_log_reader` 构造 `LogReader` 并调用本节的三段扫描。复制模式下还会先走 `scan_partial`。
- **下游**：`scan*` 返回 `Vec<Fragment>`，`read_fragment_record_bytes` 逐片段拉字节、解析出 `(LogPosition, Vec<u8>)`，再按位点过滤拼成 `PullLogsResponse`。
- **邻居**：`SnapshotCache` 给 `scan_with_cache` 提供快照缓存；`ManifestBoundsAndWitness` 提供不拉整份清单的轻量位点视图。

## 数据结构长什么样

### Limits 的三个上限与 UNLIMITED

```rust
pub struct Limits {
    pub max_files: Option<u64>,
    pub max_bytes: Option<u64>,
    pub max_records: Option<u64>,
}
pub const UNLIMITED: Limits = Limits { max_files: None, max_bytes: None, max_records: None };
```

`None` 表示不设限。`Limits` 是 `Copy + Clone + Default`，默认三个都是 `None`，等价于 `UNLIMITED`。这个设计让「无上限读取」和「按某维度截断」用同一个类型表达，调用方不必为「不限」传哨兵值。

### LogReader 的五个字段

```rust
pub struct LogReader<P, FC, MC> {
    _options: LogReaderOptions,
    fragment_consumer: FC,
    manifest_consumer: MC,
    cache: Option<Arc<dyn SnapshotCache>>,
    _phantom_p: PhantomData<P>,
}
```

三个泛型参数分别是 `FragmentPointer`、`FragmentConsumer`、`ManifestConsumer<P>`。`fragment_consumer` 负责拉 parquet，`manifest_consumer` 负责拉清单与快照，`cache` 是可选的快照缓存。`open` 与 `new` 都把缓存初始化为 `None`，`with_cache` 可以后置注入。`open_classic` 是便利构造器，用 S3 的工厂绑定出默认的 reader。

<figure class="wiki-viz" data-viz="chroma-lr-struct-layout" data-kind="struct-layout" data-title="Limits 与 LogReader 的字段顺序、类型宽度与五个组成部分"></figure>

### ManifestConsumer 的读取接口

`ManifestConsumer<FP>` trait 定义了读取侧需要的全部能力：`snapshot_load`、`manifest_head`、`manifest_load`、`manifest_bounds_and_witness`（默认实现）、`scan_partial`（默认返回 `None`）、`update_intrinsic_cursor`、`load_intrinsic_cursor`。`scan_partial` 的默认实现忽略参数返回 `Ok(None)`，意思是「我这个后端不支持部分扫描」；S3 后端就用这个默认行为，复制（Spanner）后端则覆写它。

`manifest_bounds_and_witness` 的默认实现会调 `manifest_load` 拉整份清单，再抽出 `oldest_timestamp` 与 `next_write_timestamp` 两个位点塞进 `ManifestBounds`。这是对「只要起止位点」的调用方的通用兜底——正确性优先，效率其次。S3 与 Spanner 两个后端都可以覆写成只读清单头部的版本：前者靠对象存储的 range 请求，后者靠 Spanner 的 `load_bounds` 查询。接口把「默认正确」与「实现按需加速」分开，是新后端能零成本接入的关键。

### LogReaderOptions 与节流

`LogReaderOptions` 当前只有一个字段 `throttle: ThrottleOptions`，用 `#[serde(default)]` 标注，缺省时取 `ThrottleOptions` 的默认值。它在 LogReader 里被存成 `_options`——下划线前缀表示「持有但不直接参与扫描逻辑」：`manifest_load`、`snapshot_load` 这些 I/O 由 `manifest_consumer` 执行时，节流参数已经随后端构造注入，reader 自己只在 `Debug` 实现里把它打印出来。所以调大节流不会改变 `scan_from_manifest` 的内存筛选行为，只影响 L1/L2 路径的对象存储往返节奏。

### 三个泛型参数如何绑定后端

`LogReader<P, FC, MC>` 的三个参数构成一条类型链：`P: FragmentPointer` 决定位点对的类型（S3 用 `(FragmentSeqNo, LogPosition)`，复制模式用 `FragmentUuid`），`MC: ManifestConsumer<P>` 必须消费同一种指针类型，`FC: FragmentConsumer` 则独立于指针类型、只负责拉 parquet。类型系统在这里挡住一类严重错误：把 S3 的 reader 配到 Spanner 的清单后端上会因为 `P` 不匹配而编译失败。`open_classic` 用 `create_s3_factories` 一次性配齐三者，`open` 则让调用方自己注入——测试里就靠注入假后端来验证计数与短读行为，无需真实对象存储。

### 位点区间是半开的

`ranges_overlap(lhs, rhs)` 用 `lhs.0 < rhs.1 && rhs.0 < lhs.1` 判定两个 `(LogPosition, LogPosition)` 区间是否重叠。`LogPosition::contains_offset` 用 `start <= offset && offset < end`。全链路统一用半开区间 `[start, limit)`，所以位点 41 属于 `[1, 100)` 而不属于 `[100, 150)`。理解这一点才能算对「从 41 开始读 50 条」的边界。

## 怎么实现的

### 第一步：scan_from_manifest 构造位点区间

函数先把 `from` 与上限合成一个区间。若 `limits.max_records` 为 `Some(max_records)`，检查 `from.offset().saturating_add(max_records) == u64::MAX`——命中就返回 `None`，避免上界溢出成最大值后失去意义；否则上界是 `from + max_records`。若为 `None`，上界取 `LogPosition::MAX`。得到的 `log_position_range` 是半开区间 `[from, upper)`。

### 第二步：两道「答不了」检查

第一道：遍历 manifest 的 fragments，若没有任何片段的 `start <= from`，返回 `None`。含义是「没有起点早于或等于 from 的片段」，即 from 落在所有片段之前的已折叠区间，纯内存查不到，需要快照。第二道：若没有任何片段的 `limit >= upper`，也返回 `None`。含义是「manifest 里的数据还不够远到上界」，即这份 manifest 是陈旧的，或请求超出了已提交日志。

这两道检查是 `scan_from_manifest` 与 `scan_with_cache` 分工的关键：前者只处理「内存清单能完整覆盖请求区间」的情形，任何覆盖不全都退回 `None` 让调用方换路径。

<figure class="wiki-viz" data-viz="chroma-lr-trace-path" data-kind="trace-path" data-title="scan_from_manifest 一次实际轨迹：走过的片段与因 None 而跳过的快照路径"></figure>

### 第三步：筛选、排序、验证连续

通过两道检查后，用 `ranges_overlap` 筛出与区间重叠的片段、克隆成向量，按 `start.offset()` 排序。然后 `covered_until` 从 `from` 出发逐段推进：若某片段的 `start > covered_until`，说明中间有空洞，返回 `None`；若 `fragment.limit > covered_until`，更新 `covered_until`；一旦 `covered_until > upper` 就break。循环结束若 `covered_until < upper`，同样返回 `None`——这补上了「筛出来的片段没有真正覆盖到上界」的漏洞。这套逐段验证保证返回的片段列表是一条从 from 到 upper 的连续链，没有缺口。

### 第四步：post_process_fragments 按三维截断

筛选通过后调用 `post_process_fragments`，它再按 `start.offset()` 排一次序（防御性），然后依次应用三个上限。先看 `max_files`：若片段数超过上限，置 `short_read = true` 并 `truncate(max_files)`。再看 `max_records`：从尾部循环 pop 片段，只要「最后一个片段的 start 减去 from」仍大于 `max_records`，就说明去掉最后一段后剩下的仍能覆盖记录上限，于是 pop 并置 `short_read`。注意这里用的是「最后一个片段的 start - from」而不是最后一段的 limit——注释说，取 start 是因为若前面的片段已经凑够了记录数，就可以把最后一段弹掉。

第三段看 `max_bytes`：同样从尾部 pop，只要所有片段的 `num_bytes` 之和（用 `saturating_add` 累加）超过 `max_bytes`，就 pop 并置 `short_read`。三个循环都保留至少一段（`fragments.len() > 1`），避免返回空列表。

### 第五步：short_read 告诉调用方「没读完」

`post_process_fragments` 通过 `&mut bool` 参数回写 `short_read`。它不进入返回值，而是旁路信号。调用方据此判断是否需要发起下一次读取：`short_read = true` 意味着这次因为某个上限截断了、还有后续数据；`false` 意味着自然读完。LogService 的 `pull_logs` 就是靠「记录数恰好等于 batch_size」来判定是否需要继续，而 `short_read` 是这一判定的底层依据。这个旁路设计让返回值保持纯粹的 `Vec<Fragment>`，不把控制信息混进数据。

### 第六步：scan_with_cache 展开快照树

当 `scan_from_manifest` 返回 `None`（或调用方直接用完整路径）时走 `scan_with_cache`。它先按区间筛出重叠的 snapshots 与 fragments，然后进入一个 `while !snapshots.is_empty()` 循环。每轮把当前层的快照指针映射成一组 future，每个 future：若有 `SnapshotCache` 就先 `cache.get`，未命中则 `manifest_consumer.snapshot_load` 拉快照、拉到后 `cache.put` 回填；没有缓存则直接 `snapshot_load`。用 `futures::future::try_join_all` 并行解析整层。

解析回来后，把每个快照内部的 `snapshots` 追加进待处理队列、`fragments` 追加进结果集——这正是「逐层展开树」的地方：一个快照可能引用更深一层的快照，循环会继续处理，直到队列空。若某个 `snapshot_load` 返回 `None`（快照文件缺失），报 `CorruptManifest("snapshot {path} is missing")`。展开完成后 `fragments.retain(|f| f.limit > from)` 去掉终点不晚于 from 的片段，排序，再交给同一个 `post_process_fragments`。

### 第七步：scan 加一层 manifest 加载

`scan(from, limits)` 是最外层便利方法：先 `manifest_consumer.manifest_load()`，拿不到就报 `UninitializedLog`；拿到后把 manifest 交给 `scan_with_cache`，并把 `short_read` 传进去（只是不向外暴露）。它和 `scan_from_manifest` 的差别是：前者自己加载清单且能展开快照，后者吃现成清单且只做内存筛选。LogService 为了避免重复加载清单，特意不用 `scan`——注释写着「Reuse the already-loaded manifest instead of calling scan() which would load the manifest a second time」。

### 第八步：scan_partial 的后端分路

`LogReader::scan_partial` 直接代理给 `manifest_consumer.scan_partial(from, limits)`。trait 默认实现返回 `Ok(None)`——S3 后端走这条路，表示「不支持部分扫描，请用完整路径」。复制（Spanner）后端覆写了它，调用 `partial_scan(from, limits)` 直接从 Spanner 查询局部片段，避免拉整份 manifest。LogService 的 `read_fragments_via_log_reader` 在 `topology_name.is_some()`（复制拓扑）时先试 `scan_partial`，拿到 `Some` 就直接返回。这让同一份 `LogReader` 在两种部署下选不同的数据源。

### 第九步：缓存快路径先于 LogReader

`LogServer::read_fragments` 的第一选择其实是 `read_fragments_via_cache`：从缓存里取 `ManifestAndWitness`，反序列化出 manifest，直接调 `scan_from_manifest`。这条路径连 `LogReader` 都不构造，纯内存完成定位。只有它返回 `None`（缓存未命中或内存答不了）才落到 `read_fragments_via_log_reader`。后者又分三层：复制拓扑试 `scan_partial`；否则加载 manifest 后先试 `scan_from_manifest`，顺便把 manifest 写回缓存；仍不行才 `scan_with_cache` 展开快照。这是一条「内存缓存 → 内存清单 → 快照展开」逐级降级的链。

### 第十步：Limits 在 LogService 里的具体取值

`read_fragments_via_cache` 与 `read_fragments_via_log_reader` 用的 `Limits` 完全一致：`max_files = batch_size + 1`、`max_bytes = None`、`max_records = batch_size`。`+1` 那个文件是关键：当 from 落在某片段中间时，要凑够 `batch_size` 条记录可能需要跨越到下一个片段，多允许一个文件才不会因为文件数先触顶而少读。`max_bytes = None` 说明字节上限在这个调用点不用，但它保留在 `Limits` 结构里给别的调用方（如 scrub）使用。

### 第十一步：一次续读的完整闭环

把十步串起来：`PullLogs` 带 `start_from_offset = 41`、`batch_size = 50` 进来，LogService 构造 `Limits { max_files: 51, max_records: 50, .. }`，from = `LogPosition(41)`。缓存命中则直接 `scan_from_manifest`，筛出覆盖 `[41, 91)` 的片段、按三维截断、置 `short_read`。缓存未命中则构造 reader、加载 manifest、重复筛选；若 41 落在快照区间，`scan_from_manifest` 返回 `None`，转 `scan_with_cache` 展开快照树拿到实际片段。返回的 `Vec<Fragment>` 交给 `read_fragment_record_bytes` 解析，按位点过滤出 `[41, 91)` 的记录。`short_read = true` 告诉消费者还有下一批，下一位点是最后一条记录位点加一。闭环成立。

## 一次操作里数据怎么变

一次 `PullLogs(start=41, batch_size=50)`，manifest 有片段 `[1,60)`、`[60,120)`、`[120,200)`。

| 步 | 动作 | 结果片段 | short_read |
|---|---|---|---|
| 0 | 构造区间 | `[41, 91)` | — |
| 1 | 重叠筛选 | `[1,60)`、`[60,120)` | — |
| 2 | 排序+连续校验 | 两段连续，`covered_until=120 >= 91` | false |
| 3 | `max_files=51` | 2 段 ≤ 51，不截断 | false |
| 4 | `max_records=50` | 末段 start=60，60-41=19 ≤ 50，不 pop | false |
| 5 | `max_bytes=None` | 跳过 | false |
| 6 | 解析+按位点过滤 | 得到位点 41..90 共 50 条 | — |

如果 batch_size 改成 150，区间变成 `[41, 191)`，三段都重叠；`max_records=150` 时末段 start=120，120-41=79 ≤ 150，仍不 pop，返回三段共 159 条候选，解析后按位点过滤出 150 条。若再把 `max_files` 改成 2，`max_files` 循环先把三段截断成两段并置 `short_read = true`——调用方据此知道还有位点 120 之后的记录没读。三个上限的叠加效果一目了然：先限文件数，再限记录数，最后限字节数。

再看一个真正会触发 `max_records` 截断的例子。假设 batch_size=50、from=41，但每个片段只有 5 条记录，覆盖 `[1,6)`、`[6,11)`、……、`[96,101)` 共二十段。重叠筛选会选出 `[41,46)` 到 `[86,91)` 十段，`covered_until` 推进到 91，恰好覆盖上界。`max_files=51` 时十段不触顶；`max_records=50` 时循环从尾部检查：末段 start=86，86-41=45 ≤ 50，不 pop，保留十段。若 from=41 而每个片段覆盖 20 条（`[41,61)`、`[61,81)`、`[81,101)`），末段 start=81，81-41=40 ≤ 50，也不 pop。只有当选出的片段「起点跨度」超过 `max_records` 时才 pop——例如四段 `[41,61)`、`[61,81)`、`[81,101)`、`[101,121)`，末段 start=101，101-41=60 > 50，于是 pop 最后一段，`short_read` 置真。这个判定用的是「起点跨度」而非「累计记录数」，是 `post_process_fragments` 里最容易被误读的一行。

### 三条工作线在时间上的重叠

把续读过程放到时间轴上看，三条线是交错的：`scan_from_manifest` 的内存筛选是一条线，`read_parquet` 的对象存储拉取是第二条，`parse_parquet` 与位点过滤是第三条。前两条可以流水线化——`scan` 返回的片段列表一旦确定，就可以把每个片段的 `read_parquet` 并发发出，不必等前一个解析完。第三条则是纯 CPU，紧随拉取之后。在 `scan_with_cache` 里，同一层快照的 `snapshot_load` 用 `try_join_all` 并行，把「展开快照」这条线的多个 I/O 重叠掉。LogService 侧的 `read_fragments_via_cache` 又叠了一层：缓存命中时连第一条线的起点都省了，直接从反序列化后的 manifest 开始。这些重叠不是同一份读取逻辑的副本，而是围绕它的三条不同工作线——`futures::future::try_join_all` 与 `Arc<dyn SnapshotCache>` 分别服务于「并行展开」与「缓存复用」两个目的。

<figure class="wiki-viz" data-viz="chroma-lr-layer-graph" data-kind="layer-graph" data-title="同一份 scan_from_manifest 在缓存层、LogReader 层、快照层各存一份的差异"></figure>

## 关键取舍

**内存快路径 vs 完整路径分开。** `scan_from_manifest` 只吃现成清单、不碰 I/O，答不了就返回 `None`；`scan_with_cache` 才展开快照。好处是缓存命中时零 I/O，代价是两个函数有重复的筛选逻辑。用 `None` 作为分路信号，比抛异常更轻，也比返回一个「可能需要展开」的复杂联合体更简单。

**旁路 short_read vs 返回值携带状态。** `&mut bool` 让返回值保持纯数据，调用方按需读取。好处是接口干净，代价是这个信号容易被忽略——忘了读 `short_read` 就会漏掉「没读完」这一事实。

**LogService 复用已加载的 manifest vs 调 scan。** 注释明说复用是为了避免二次加载。好处是省一次对象存储往返，代价是 LogService 必须自己串 `scan_from_manifest` 与 `scan_with_cache` 两步，逻辑分散在调用方。

**scan_partial 默认返回 None。** trait 用一个「不支持」默认值让新后端零成本接入，S3 后端不用写空实现；复制后端按需覆写。代价是「不支持」要到运行时才暴露，但这里它总是与完整路径配对使用，不会造成功能缺失。

**max_files 用 batch_size+1。** 多给一个文件容错跨片段边界，代价是多解析一个片段的元数据。用 +1 而不是 +N，是因为一次读取最多跨越一个片段边界——片段按位点连续排列，凑够 batch_size 最多多看下一个片段。

## 边界与常见误解

**误解一：以为 `scan_from_manifest` 会加载快照。** 它不会。它是纯内存函数，遇到需要快照的情形返回 `None`，由 `scan_with_cache` 接手。返回 `None` 是「换路径」信号，不是失败。

**误解二：以为 `scan*` 返回记录。** 它只返回 `Vec<Fragment>`（片段引用），记录要靠 `read_parquet`/`parse_parquet` 另行拉取解析。这是一次定位，不是取数。

**误解三：以为 `short_read` 在返回值里。** 它是 `post_process_fragments` 通过 `&mut bool` 旁路回写的，调用方必须主动读这个标志，否则会漏掉「被上限截断」这一事实。

**误解四：以为位点区间是闭区间。** 全程是半开区间 `[start, limit)`，`ranges_overlap` 与 `contains_offset` 都按此实现。位点 100 不属于 `[1, 100)`。

**误解五：以为 `max_records` 截断看的是最后一段的 limit。** 它看的是最后一段的 `start - from`。注释解释：若前面的片段已凑够记录数，就把最后一段弹掉。这个细节直接决定截断位置对不对。

**误解六：以为 `scan_partial` 在所有后端都有效。** trait 默认返回 `Ok(None)` 表示不支持；只有复制（Spanner）后端覆写了它，S3 后端走默认路径。

**误解七：以为 `scan` 和 `scan_from_manifest` 一样。** `scan` 自己加载 manifest 且能展开快照，`scan_from_manifest` 吃现成清单且只做内存筛选。LogService 特意避开 `scan` 以省一次清单加载。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/reader.rs` | `Limits` | 三个正交上限与 `UNLIMITED` |
| `rust/wal3/src/reader.rs` | `scan_from_manifest` | 纯内存筛选与两道 `None` 检查 |
| `rust/wal3/src/reader.rs` | `post_process_fragments` | 三维截断与 `short_read` 回写 |
| `rust/wal3/src/reader.rs` | `scan_with_cache` / `scan` | 快照树展开与清单加载 |
| `rust/wal3/src/reader.rs` | `LogReader` / `ranges_overlap` | 读取门面与半开区间重叠判定 |
| `rust/wal3/src/interfaces/mod.rs` | `ManifestConsumer` / `ManifestBoundsAndWitness` | 读取接口与轻量位点视图 |
| `rust/wal3/src/snapshot_cache.rs` | `SnapshotCache` | 快照 get/put 缓存 |
| `rust/log-service/src/lib.rs` | `read_fragments` / `read_fragments_via_cache` / `read_fragments_via_log_reader` | 缓存到快照的逐级降级链 |

## 参考

- [Chroma 官方源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/reader.rs` 中 Limits、scan_from_manifest、scan_with_cache 的实现，本页符号出处。
- [Chroma 官方文档：日志与 PullLogs](https://docs.trychroma.com/)：位点续读与批量拉取的接口背景。
- [Rust futures::future::try_join_all 文档](https://docs.rs/futures/latest/futures/future/fn.try_join_all.html)：`scan_with_cache` 并行加载同层快照所用的组合子。

## 与主核 / AI 的关系

主核的 WAL 读取用 LSN 加 buffer pool 定位，Chroma 用位点加 manifest 定位，但两者都要解决「从哪续读、读多少、读到哪停」这三个问题。对照这一页，五条工程启示：

1. **把「答不了」变成显式信号。** `scan_from_manifest` 返回 `None` 表示要换路径，而不是抛异常或返回半成品。给 agent 设计分层读取时，让快路径明确说「我处理不了」比悄悄降级更安全。

2. **用旁路标志传控制信息。** `short_read` 通过 `&mut bool` 回写，让返回值保持纯数据。但要配套约定「必须读这个标志」，否则 agent 生成的调用方容易漏掉。

3. **上限要正交且可组合。** `max_files`/`max_bytes`/`max_records` 各自独立，调用方按需组合。给 agent 的批量接口，把限流维度拆开比塞进一个魔法数更可预测。

4. **逐级降级的缓存链要写清顺序。** 缓存 → 内存清单 → 快照展开，每一级都有明确的触发条件。agent 做多级回退时，把「什么情况进下一级」写成可执行判定，而不是笼统的 fallback。

5. **半开区间要全链路统一。** 从 `ranges_overlap` 到 `contains_offset` 到 `post_process_fragments`，全用 `[start, limit)`。给 agent 的位点逻辑，边界约定必须一处定义、处处遵守，否则差一错误会反复出现。
