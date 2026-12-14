---
project: chroma
feature: manifest-snapshot-pointer
title: Manifest 清单与 SnapshotPointer：读日志为何不必遍历全部片段
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/manifest.rs
    symbols: [Manifest, SnapshotPointer, Snapshot, manifest_path, unprefixed_snapshot_path, apply_snapshot, apply_fragment, round_to_boundary, scrub]
  - path: rust/wal3/src/lib.rs
    symbols: [Fragment, LogPosition, FragmentIdentifier, SnapshotOptions, LogReaderOptions]
  - path: rust/wal3/src/reader.rs
    symbols: [Limits, scan_from_manifest, LogReader, scan_with_cache, post_process_fragments]
  - path: rust/wal3/src/snapshot_cache.rs
    symbols: [SnapshotCache]
  - path: rust/wal3/src/interfaces/s3/manifest_reader.rs
    symbols: [ManifestReader]
  - path: rust/wal3/src/interfaces/mod.rs
    symbols: [ManifestConsumer, ManifestBoundsAndWitness]
---

# Manifest 清单与 SnapshotPointer：读日志为何不必遍历全部片段

## 先讲个场景

你在排查一条 chroma 集合的写入延迟，打开对象存储桶想数一数日志里到底有多少个 parquet 片段。桶里有几千个 `log/Bucket=.../FragmentSeqNo=....parquet`，还有一堆 `snapshot/SNAPSHOT.<hexdigest>` 文件。你的第一反应是：读日志是不是要把这几千个文件挨个列出来、挨个打开、挨个解析？如果真是这样，一次 PullLogs 的代价就会随日志长度线性增长，读到最后积了几万个片段时根本没法用。

但源码给出的答案是：读方从来不遍历对象存储里的片段文件。`LogReader` 只做一件事——加载一份叫 `manifest/MANIFEST` 的小文件，然后在内存里回答「从位点 X 开始该读哪几个片段」。这份 manifest 传递性地命名了属于这个日志的每一个文件：它直接列出还没被合并的 `fragments`，并用一组 `SnapshotPointer` 指向已经被压缩掉的旧片段集合。片段再多，manifest 本身被 `SnapshotOptions` 的阈值钳在有限大小——默认片段指针上限是 `(1<<19)/256 = 2048` 条，快照指针上限约 `(1<<18)/142 ≈ 1847` 条。

于是三个问题浮出来。第一，manifest 既列出片段又指向快照，这两类指针怎么拼接成一条连续的位点区间？第二，快照是内容寻址且不可变的，manifest 却会被反复覆盖，这两者的分工依据是什么？第三，读方凭什么相信一份 manifest 是自洽的——谁来保证片段之间不断档、setsum 对得上？这一页就把 Manifest、Snapshot、SnapshotPointer 三者的字段、指向关系与那一整套 `scrub` 不变式讲清楚，顺便解释「读日志不需要遍历对象存储」这句话在代码里到底靠什么兑现。

## 一句话职责

`Manifest` 是一份会被覆盖的元数据文件，它用一个 `fragments: Vec<Fragment>` 加一个 `snapshots: Vec<SnapshotPointer>` 覆盖日志的全部位点区间；`SnapshotPointer` 是指向不可变快照的六字段指针（setsum、路径、深度、起止位点、字节数），`Snapshot` 则把一批旧片段或旧快照折叠成内容寻址的不可变文件。读方只加载 manifest，就能在内存里定位任意位点落入哪个片段或快照，从而把「遍历对象存储」变成「一次小文件读取加几次定点拉取」。

## 机制是什么

### 传递命名：manifest 是日志的目录，不是日志本身

`manifest.rs` 开头的模块注释把话说得很直白：一份 manifest 传递性地命名对象存储里属于这个日志的每一个文件。所谓「传递」，是指它并不直接列出所有历史片段——那会让 manifest 无限膨胀——而是列出最新的、还没被折叠的 `fragments`，再加上若干 `SnapshotPointer`，每个指针再指向一份 `Snapshot`，后者内部可以嵌套更多 `SnapshotPointer`。顺着这棵树往下走，才能枚举出全部文件；但绝大多数读取根本不需要走完这棵树，因为你要的位点通常只落在最近的一两个片段里。

这份设计把「元数据体积」和「历史长度」解耦了。日志写十年，片段总数可能是百万级，但 manifest 永远只保留最近两千来个片段指针，更早的全部折叠进快照树。这就是为什么读方加载一次 manifest 就够——它拿到的不是一个文件列表，而是一个「如何按需找到任意位点」的索引。

### 不可变快照与可覆盖 manifest 的分工

注释接着写：快照是内容寻址且不可变的，manifest 会被覆盖。内容寻址体现在路径上——`unprefixed_snapshot_path(setsum)` 直接用 setsum 的十六进制摘要拼出 `snapshot/SNAPSHOT.<hexdigest>`，同样的内容永远落到同样的路径，写一次就再也不改。manifest 则固定在 `manifest/MANIFEST` 这个路径上被反复重写。

这个差异带出一个关键后果：**manifest 内嵌 ETag 做条件写，快照不需要**。ETag 是对象存储给每次覆盖返回的版本号，写入方用它做 compare-and-swap，保证两个 writer 不会互相覆盖对方的清单更新。快照因为路径已经由内容决定，不存在「覆盖」这件事，自然也不带 ETag。`ManifestWitness` 在 S3 实现里就是 `ManifestWitness::ETag(e_tag)`，`ManifestReader::manifest_head` 拿它去比对远端有没有变。

### 三者如何拼成一条连续区间

`Manifest` 里的 `snapshots` 和 `fragments` 是两个独立的向量，但它们共同描述一条从 `oldest_timestamp()` 到 `next_write_timestamp()` 的连续位点轴。`oldest_timestamp` 取所有片段和快照指针里最小的 `start`，`next_write_timestamp` 取最大的 `limit`；两边都空时用 `initial_offset` 或从 1 开始。`scrub` 会强制检查：快照之间前一个的 `limit` 等于后一个的 `start`，片段之间同样首尾相接，最后一个快照的 `limit` 等于第一个片段的 `start`。三段拼接出的位点轴没有空洞，这是「按位点定位」能成立的前提。

<figure class="wiki-viz" data-viz="chroma-msp-graph-relate" data-kind="graph-relate" data-title="Manifest、SnapshotPointer 与 Snapshot 的指向关系：谁被谁持有、边上是哪个字段"></figure>

### 一份清单如何解决三个排障问题

回到开头那三个困惑，现在可以逐条给答案。第一，manifest 确实是一份平铺文件列表吗？不是——它只平铺最近的片段，更早的区间折叠进快照树，所以桶里几千个 parquet 文件在清单里可能只对应十几个指针。第二，为什么读日志这么便宜？因为 `pull_logs` 那一侧拿到的起点是一个 `LogPosition`，`scan_from_manifest` 直接在内存里按位点筛出重叠片段，不再去列桶；只有起点落在已折叠区间时才顺着 `path_to_snapshot` 补拉一次快照。第三，清单怎么自证没坏？`scrub` 用 setsum 对账和位点首尾相接两道不变式把断裂、重叠、篡改都拦在读取之前，读方因此可以放心地把清单当索引用。这三点合起来才构成「读日志不遍历对象存储」这句结论的完整论据，缺任何一条都只是半成品。

### 快照树与清单的共同边界

还要补一层边界感：manifest 与快照树描述的是同一个日志的同一条位点轴，只是详细程度不同。manifest 是可变的近端视图，快照是不可变的远端归档；两者通过 `SnapshotPointer` 衔接，而指针里的 `start`、`limit` 就是衔接的接缝。 GC 删除旧片段时改写的是 manifest 里的 `collected` 与片段向量，快照文件本身因为内容寻址不会被改。理解这条分工，才能解释为什么 `scan_from_manifest` 在内存里查不到目标时会返回 `None` 而不是报错——它不是失败，而是明确告诉你「这段区间已经被折叠，去快照里找」。读方据此分路：`None` 走 `scan_with_cache` 展开快照树，直接命中片段则省掉这一步。

### 它不解决什么

它不存放记录本身。`Fragment` 只是指向 parquet 文件的元数据（路径、seq_no、start、limit、字节数、setsum），真正的日志字节在 `log/...parquet` 里，要靠 `LogReader::read_parquet` 单独拉。它也不保证片段一定还在——GC 会删除旧片段并改写 manifest，读方如果持有一份过期 manifest，可能指向已经不存在的对象，这时 `snapshot_load` 会报「snapshot is missing」。它更不做快照压缩算法本身：生成快照的判定在 `generate_snapshot`，把快照写进对象存储并 `apply_snapshot` 是上层 writer 的职责，manifest 只负责内存里的结构变换。

### 上下游是谁

- **上游**：`LogWriter` 的 `append_batch_internal` 上传 parquet 后调 `manifest_manager.publish_fragment`，后者构造 `Fragment` 并后台批量应用到 manifest；`assign_timestamp` 在写之前先占住一个 `(FragmentSeqNo, LogPosition)` 位点对。
- **下游**：`LogReader` 用 `ManifestReader` 实现 `ManifestConsumer`，`manifest_load` 拉清单，`scan_from_manifest` 在内存里算出该读哪些片段，`scan_with_cache` 则在需要时顺着 `SnapshotPointer` 加载快照树。
- **邻居**：`SnapshotCache` 是一个只有 `get`/`put` 两个方法的 trait，默认空实现 `()` 总是返回未命中；`ManifestBounds` / `ManifestBoundsAndWitness` 是只读起止位点的轻量视图，用于不想拉整份清单的探活路径。

## 数据结构长什么样

### Manifest 的八个字段

```rust
pub struct Manifest {
    pub setsum: Setsum,
    pub collected: Setsum,
    pub acc_bytes: u64,
    pub writer: String,
    pub snapshots: Vec<SnapshotPointer>,
    pub fragments: Vec<Fragment>,
    pub initial_offset: Option<LogPosition>,
    pub initial_seq_no: Option<FragmentIdentifier>,
}
```

| 字段 | 类型 | 语义 | 谁改它 |
|---|---|---|---|
| `setsum` | `Setsum` | 当前所有 fragments 与 snapshots 的校验和总和 | `apply_fragment` 累加、`apply_snapshot` 后由 `scrub` 校验 |
| `collected` | `Setsum` | 已被 GC 收走的片段的校验和，用于让总和仍自洽 | GC 路径 |
| `acc_bytes` | `u64` | 累计写入字节数，用 `saturating_add` 防止溢出 | `apply_fragment` |
| `writer` | `String` | 最近一次改清单的 writer 身份，排障用 | 写入方 |
| `snapshots` | `Vec<SnapshotPointer>` | 已折叠的历史区间指针 | `apply_snapshot` 追加、GC 删减 |
| `fragments` | `Vec<Fragment>` | 未折叠的最近片段 | `apply_fragment` 追加、`apply_snapshot` 用 `split_off` 截断 |
| `initial_offset` | `Option<LogPosition>` | 非空日志的最小位点，用于非空清单的锚点 | 初始化 |
| `initial_seq_no` | `Option<FragmentIdentifier>` | 第一个片段的编号起点 | 初始化 |

`new_empty(writer)` 把八项全置成空：`setsum` 与 `collected` 取默认值、`acc_bytes` 为零、两个向量为空、两个 `Option` 为 `None`。这份空清单是初始化的起点。

### SnapshotPointer 的六个字段与体积预算

```rust
pub struct SnapshotPointer {
    pub setsum: Setsum,
    pub path_to_snapshot: String,
    pub depth: u8,
    pub start: LogPosition,
    pub limit: LogPosition,
    pub num_bytes: u64,
}
```

它关联常量 `JSON_SIZE_ESTIMATE = 142`，是对「序列化成 JSON 大概占多少字节」的估计。这个数字直接喂给 `SnapshotOptions::default_snapshot_rollover_threshold()`：`(1<<18) / 142`，也就是让一份清单里的快照指针JSON总量控制在约 256 KiB。六个字段里，`start` 与 `limit` 是半开区间 `[start, limit)`，`depth` 是快照在树里的层级，`num_bytes` 是它传递引用的字节总数（等于底层 snapshots 与 fragments 的 `num_bytes` 之和）。

`From<&Snapshot> for SnapshotPointer` 只是转调 `Snapshot::to_pointer()`：把快照的 setsum、路径、depth，加上 `minimum_log_position()` 与 `limiting_log_position()` 算出的起止位点，以及 `num_bytes()`，填进指针。这一对方法保证「快照本体」和「清单里的指针」描述的是同一个区间。

### Snapshot 本体：不可变的折叠结果

`Snapshot` 有 `path`、`depth`、`setsum`、`writer`、`snapshots: Vec<SnapshotPointer>`、`fragments: Vec<Fragment>` 六个字段。它有一个重要约束：`scrub()` 会拒绝同时非空的两类内容——`fragments` 和 `snapshots` 不能共存。也就是说，一份快照要么直接装一批片段（depth 从 1 开始），要么装一批更深的快照指针（depth 递增），不会出现两层混装。`depth` 的单调性由 `scrub` 检查：子快照里最大的 depth 必须严格小于当前快照的 depth。

路径同样由内容决定：`unprefixed_snapshot_path(setsum)` 拼出 `snapshot/SNAPSHOT.{setsum.hexdigest()}`，`snapshot_setsum(path)` 则反向从路径里剥出 setsum 摘要，两边互为逆运算。一份快照写出去之后，路径就固定了，这就是为什么它不需要 ETag。

### Fragment 与位点：指针指向的最小单位

`Fragment` 定义在 `lib.rs`，六个字段：`path`、`seq_no: FragmentIdentifier`、`start`、`limit`、`num_bytes`、`setsum`。它的 `JSON_SIZE_ESTIMATE = 256` 同样喂给 `SnapshotOptions::default_fragment_rollover_threshold()`：`(1<<19)/256 = 2048`。`possibly_contains_position` 用 `LogPosition::contains_offset(start, limit, offset)` 做半开区间判定。

`LogPosition` 只有一个私有字段 `offset: u64`，注释说它是严格递增、无空洞、覆盖 `[0, u64::MAX)` 的时间戳。`MAX` 常量是 `offset = u64::MAX`，`from_offset` 与 `offset()` 是构造与读取，`contains_offset` 实现半开包含。位点没有第二个分量——所谓「日志位置」在这套实现里就是一个角度唯一的 offset。

### 轻量视图：Witness 与 Bounds

`ManifestAndWitness` 把清单和它的见证绑在一起：`{ manifest, witness }`。`ManifestBounds` 只有 `oldest_timestamp` 与 `next_write_timestamp` 两个位点，`ManifestBoundsAndWitness` 再配上见证。`ManifestConsumer` 的默认实现 `manifest_bounds_and_witness()` 会 `manifest_load()` 整份清单再只抽出这两个数；而 S3 实现可以覆写成只读清单头部的版本，省掉整份反序列化。

<figure class="wiki-viz" data-viz="chroma-msp-collection-state" data-kind="collection-state" data-title="Manifest 此刻的集合状态：fragments、snapshots 与 Snapshot 内部实际装着哪些指针"></figure>

## 怎么实现的

### 第一步：apply_fragment 只做三件加法与一次追加

`Manifest::apply_fragment` 的函数体极短：`self.setsum += fragment.setsum`，`self.acc_bytes = self.acc_bytes.saturating_add(fragment.num_bytes)`，然后 `self.fragments.push(fragment)`。它没有做排序、没有做连续性检查、也没有更新 `next_write_timestamp`——后者是每次现场从向量里现算的。把累加逻辑压到最小，是因为写入热路径上每个片段都会走这里，任何多余的遍历都会直接放大写放大。

`setsum` 用的是普通 `+=`，而 `acc_bytes` 用 `saturating_add`。这个差别不是随意的：`Setsum` 有自己的加法语义（校验和的交换群累加），而字节数是普通 `u64`，在极端写入量下溢出会回绕成小数，`saturating_add` 把它钳在 `u64::MAX`，至少不会假装成「没写多少字节」。

### 第二步：can_apply_fragment 把乱序到达挡在门外

`can_apply_fragment` 判定一个片段能否应用：它的 `seq_no` 要么正好等于 `next_fragment_seq_no()`，要么是 `FragmentIdentifier::Uuid` 变体；并且 `fragment.start.offset() < fragment.limit.offset()`，即区间非空。注释坦白说，早期 wal3 有更多并行写入，这个函数曾经更复杂，现在大部分时候只返回真——除非内部不变式被违反。

这里的变体分流很关键：`SeqNo` 要求严格接续，因为它是按创建顺序分配、需要支持 `successor()` 与基于范围的 GC；`Uuid` 则是全局唯一、按字节排序（UUIDv7 对应时间顺序），不需要接续校验。一条日志的 manifest 里只能有其中一种变体，这由 `scrub_fragment_identifier_uniformity` 强制，后面会讲。

### 第三步：next_fragment_seq_no 从哪里接上

`next_fragment_seq_no()` 先看 `fragments` 里最大的 `seq_no`，返回它的 `successor()`；如果片段为空，就返回 `initial_seq_no` 或 `FragmentIdentifier::BEGIN`（即 `SeqNo(1)`）。`FragmentSeqNo::successor()` 在 `u64::MAX` 时返回 `None`，表示编号耗尽——`assign_timestamp` 拿到 `None` 会打错误日志并拒绝继续分配位点。这条链把「下一个片段编号」完全建立在 manifest 现有内容上，不需要额外的持久计数器。

`FragmentSeqNo::bucket()` 用 `(self.0 / 4096) * 4096` 把编号向下取整到 4096 的倍数，`unprefixed_fragment_path` 用它生成 `log/Bucket=.../FragmentSeqNo=....parquet` 这样的前缀分桶路径。注释说这么做本来是为了分散读取，后来研究发现 2018 年之后对象存储按更多字符分片，已经没必要——但格式保留了下来。

### 第四步：generate_snapshot 为什么故意留一个片段

`generate_snapshot` 是整套机制里最反直觉的一处。它先尝试折叠已有的快照指针：按 depth 从高到低，收集同层、数量达到 `snapshot_rollover_threshold` 的指针，必要时把更浅的一层也并进来，生成 depth 加一的快照。若这条路走不通，再看 `fragments.len()` 是否达到 `fragment_rollover_threshold`。

重点在片段折叠的循环里那段注释：**生成快照时必须保留最后一个片段**，否则 `max seq no` 就没法计算。原因是低流量日志可能被压缩到所有片段都进了快照，于是每个片段的隐式编号都变成零，把 manifest manager 卡死。代码里显式比较 `fragments` 里最大的 `seq_no` 与当前片段的 `seq_no`，相等的那个（也就是最后一个）不进快照。修复方式朴素直接：留一个片段在 manifest 里，作为编号锚点。这是「正确性靠保留冗余信息」的典型例子——多留一个指针，换掉一整类卡死故障。

### 第五步：apply_snapshot 用 split_off 截断并重挂指针

`apply_snapshot` 先把自身 `scrub()` 一遍，然后做三道校验：快照里的片段数不能多于 manifest 的片段数；逐位 `zip` 比较快照片段与 manifest 片段前缀，任何一个不等就报 `CorruptManifest`。校验通过后，它 `retain` 掉那些已被新快照包含的旧快照指针，再用 `self.fragments.split_off(snapshot.fragments.len())` 把前缀片段切走——`split_off` 返回被切出的部分，原向量只剩尾部。最后 `push` 一个新的 `SnapshotPointer`，由 `Snapshot::to_pointer()` 的等价字段填好，再 `scrub()` 一次收尾。

这段逻辑假设片段按位点顺序排列、且快照是一个连续前缀；setsum 就是用来兜住这个假设被打破的情况。把「移除旧片段」实现成一次 `split_off` 而不是逐个 `remove`，是因为要删的永远是最前面一段，切一刀比循环删除便宜得多。

### 第六步：scrub 的五道不变式

`Manifest::scrub()` 不做任何 I/O，纯内存校验五件事。其一，`self.setsum == calculated_setsum + self.collected`，其中 `calculated_setsum` 是所有快照指针与片段的 setsum 之和；不等就报「expected manifest setsum does not match observed contents」。其二与其三，快照向量内部、片段向量内部，相邻两项的 `limit` 必须等于下一项的 `start`。其四，最后一个快照的 `limit` 必须等于第一个片段的 `start`。其五，若 `initial_offset` 存在，必须等于 `oldest_timestamp()`。最后再查一遍片段标识符一致性。

值得注意的是结尾那行注释：`TODO(rescru): Check the sequence numbers for sequentiality.`——也就是说，scrub 目前**不检查**片段编号是否连续。编号接续性靠 `can_apply_fragment` 在写入时保证，而不是靠读取时的 scrub。把这条记牢，才能理解为什么一份被手工篡改过 seq_no 的 manifest 可能通过 scrub 却在后续写入时被拒。

### 第七步：片段标识符一致性 scrub

`scrub_fragment_identifier_uniformity` 取第一个片段的 `seq_no.as_seq_no().is_some()` 作为基准，遍历其余片段，任何变体不一致就报 `contains mixed FragmentIdentifier variants`。它同时被 `Manifest::scrub` 与 `Snapshot::scrub` 调用。因为 `FragmentIdentifier` 的两个变体排序规则不同（SeqNo 比内层 u64，Uuid 比字节序），混装会让「按顺序拼接」失去意义，所以在元数据层直接禁止。空片段列表会直接返回成功——没得可混。

<figure class="wiki-viz" data-viz="chroma-msp-state-diff" data-kind="state-diff" data-title="apply_fragment 与 apply_snapshot 操作前后 Manifest 字段和指向关系的差异"></figure>

### 第八步：位点定位三兄弟

`contains_position(position)` 遍历片段，任一 `possibly_contains_position` 为真就返回真——注意它只看 `fragments`，不看 `snapshots`。也就是说，落在已折叠区间里的位点不算「manifest 直接包含」，这正好对应 `scan_from_manifest` 的语义：它只处理内存里能直接给出的片段，一旦需要加载快照就返回 `None` 让走 `scan_with_cache`。

`fragment_for_position(position)` 找第一个 `f.limit.offset() >= position.offset()` 的片段，用于「这个位点该写进哪个片段」。`round_to_boundary(position)` 则反过来：先看位点是否落在某个快照的 `[start, limit)` 内，是则返回那个 `start`；再看片段；都不命中但位点正好等于 `next_write_timestamp()` 就返回自身，否则返回 `None`。它的作用是「向下取整到边界」，避免把一个读取起点切在片段或快照中间——读方用它把任意位点对齐到安全起点。

### 第九步：estimate_size 与体积控制

`estimate_size()` 遍历每个片段，累加 `size_of::<Fragment>()` 加 `path.len()`，最后再加上 `size_of::<Manifest>()`。它不把快照指针算进去，是个偏保守的估计——主要用于判断清单是否大到该触发抓取优化。真正的体积钳制发生在 `generate_snapshot`：`SnapshotOptions` 的两个阈值按「JSON 体积预算除以单个指针的估计字节数」算出来，让快照指针总量约 256 KiB、片段指针约 512 KiB。元数据体积因此有上限，不会因为日志写久了就无限膨胀。

### 第十步：apply_garbage 的破坏性收尾

`apply_garbage(garbage)` 接收一个 `Garbage` 描述，返回 `Option<Self>`——`None` 表示没有实际工作可做。它先复制一份清单、套用垃圾描述、再 `scrub()`。收尾有两道守卫：新清单的 `oldest_timestamp()` 不能晚于 `garbage.first_to_keep`（否则要保留的日志被删了），`next_write_timestamp()` 必须与旧清单一致（否则删过头把末尾也动了）。这是唯一一处会让 manifest「丢信息」的路径，所以它比 `apply_fragment` 谨慎得多：先算新状态、先校验、再决定是否替换。

### 第十一步：读方如何消费这三者

`LogReader` 自己不解析清单格式，它把这件事交给泛型参数 `MC: ManifestConsumer<P>`。`scan_from_manifest` 是纯内存函数：先按 `limits.max_records` 算出位点区间 `[from, from+max_records)`，再检查 manifest 里有没有起点早于 from 的片段、有没有终点晚于上界的片段——任一没有就返回 `None`，表示「需要快照或清单太旧，这里做不了」。检查通过后，筛选与区间重叠的片段、按 `start` 排序、逐段验证连续性，最后交给 `post_process_fragments` 按 `max_files`/`max_records`/`max_bytes` 截断。

`scan_with_cache` 是完整版：它把重叠的快照指针也收集进来，逐层 `snapshot_load` 展开快照树，直到没有待处理的快照；有 `SnapshotCache` 时先查缓存、 miss 再拉对象存储并回填。每层用 `futures::future::try_join_all` 并行加载，缺任一快照就直接报 `CorruptManifest`。这样「按清单定位」和「必要时展开快照」两条路就接上了。

### 第十二步：为什么读日志不需要遍历对象存储

把前面十一步串起来看，答案就清楚了。对象存储里那几千个 parquet 文件从来没有被「列举」过：写入时每个片段的位置被 `apply_fragment` 记进 manifest，折叠后被 `apply_snapshot` 换成一个 `SnapshotPointer`；读取时 `manifest_load` 一次小文件读取拿到全部指针，`scan_from_manifest` 在内存里按位点二分式筛出目标片段，只有确实落在折叠区间的位点才顺着指针去拉对应的快照文件。整个过程的 I/O 次数与「日志总长度」无关，只与「这次要读的区间跨越多少个片段或快照」有关。这就是清单机制的收益：把线性扫描换成索引查找。

## 一次操作里数据怎么变

跟一次完整的「写入—折叠—读取」走一遍，只看四个字段：`fragments.len()`、`snapshots.len()`、`setsum`、`next_write_timestamp()`。假设片段编号从 1 开始，每个片段 4 条记录。

| 步 | 动作 | fragments | snapshots | setsum | next_write |
|---|---|---|---|---|---|
| 0 | `new_empty` | 0 | 0 | 默认 | `offset 1` |
| 1 | `apply_fragment` #1 `[1,5)` | 1 | 0 | S1 | 5 |
| 2 | `apply_fragment` #2 `[5,9)` | 2 | 0 | S1+S2 | 9 |
| 3 | `generate_snapshot`（阈值=2） | 2 | 0 | 不变 | 9 |
| 4 | 快照落盘后 `apply_snapshot` | 1 | 1 | S1+S2+S3 | 9 |
| 5 | `apply_fragment` #3 `[9,13)` | 2 | 1 | S1+S2+S3+S4 | 13 |
| 6 | `scan_from_manifest(from=10)` | — | — | 只读 | 命中 #3 |

第 3 步最值得看：`generate_snapshot` 想折叠前两个片段，但注释要求保留最大 seq_no 的那个片段，于是 #2 被留下、只有达到阈值的部分进快照。若阈值设成 1 且不留锚点，manifest 会变成 `fragments=[]`、`snapshots=[S3]`，此时 `next_fragment_seq_no()` 只能回退到 `initial_seq_no`，编号从零重来——这就是注释里说的「把 manifest manager 卡住」。保留末片段是为了让位点与编号两条链都不断。

第 4 步的 setsum 变化也要留意：`apply_snapshot` 本身只是把两个片段换成 `SnapshotPointer`，指针的 setsum 恰好等于被换片段的和，所以总和不变；`scrub` 正是靠这个等式发现「快照内容和指针不一致」的篡改。第 6 步读位点 10 时，`contains_position` 只看 fragments，#3 覆盖 `[9,13)` 命中；若读位点 3，`contains_position` 会返回假，`scan_from_manifest` 也会返回 `None`，读方改走 `scan_with_cache` 去加载快照。

把这两条读取路径放到同一张时间线上看会更清楚。位点 10 落在最近片段 #3 里，`scan_from_manifest` 做完区间重叠筛选和连续性校验后直接返回 `#3` 这一个 `Fragment`，`LogReader` 随后用 `read_parquet` 定点拉这一个文件、解析出记录，全程只碰一次对象存储。位点 3 则落在已经折叠进 S3 的区间里，内存清单里找不到起点早于 3 的片段，`scan_from_manifest` 返回 `None`；读方转去 `scan_with_cache`，它把快照指针 S3 收进待展开集合，调 `snapshot_load` 拉回快照本体，读出其中的片段指针再继续。差别只在「多一次定点拉取」，而不是「从头列举所有文件」——这正是清单机制把随机位点访问成本压到常数级的具体表现。

还有一处细节容易被忽略：`apply_snapshot` 前后 `setsum` 数值不变，是因为新挂上的 `SnapshotPointer.setsum` 恰好等于被切走的那批片段的 setsum 之和。`scrub` 在应用前后各跑一遍，前一遍保证旧清单自洽、快照片段与前缀逐位相等，后一遍保证新清单的对账方程 `self.setsum == calculated + collected` 仍成立。如果中间有人篡改了快照内容却没改指针的 setsum，后一遍 `scrub` 会立刻报「expected manifest setsum does not match observed contents」，把损坏挡在写入持久化之前。换句话说，这张表的每一列变化都有对应的校验点，不是随便改几个数就作数。

## 关键取舍

**可覆盖 manifest + 不可变快照，而不是全部不可变。** 全不可变需要为每个版本写新文件并维护版本链，代价是写放大；全部可覆盖则没有安全的历史折叠点。现在的折中是：热数据放在可覆盖的小清单里，用 ETag 做条件写；冷数据折叠进内容寻址的不可变快照，写一次永不改。用「两种存储语义混用」换掉了「单一语义下的极端代价」。

**setsum 累加 + collected 修正，而不是每次重算。** 每次 `apply_fragment` 只做一次加法，`scrub` 时用 `calculated + collected` 对账。好处是写入 O(1)；代价是 `collected` 必须被 GC 正确维护，否则对账失败会把整份清单判为损坏。这是「增量维护换校验成本」的经典权衡。

**保留末片段当编号锚点，而不是引入独立计数器。** 好处是编号状态与片段数据同处一份清单，不会出现两者不同步；代价是 manifest 永远至少有一个片段，即便它已经很旧。用「一点冗余元数据」换掉了「跨文件的一致性协议」。

**scrub 不查编号连续性，把它放在写入侧。** 读取时 scrub 保持 O(片段数) 的轻量，但代价是拿到一份编号被篡改的清单不会立刻报错，要等到下一次 `can_apply_fragment` 才暴露。源码里那条 TODO 说明这是已知欠账，不是有意设计。

**bounds 视图单独抽象，而不是逼所有调用方拉整份清单。** `ManifestBoundsAndWitness` 让「只要起止位点」的路径能只读清单头部；默认 trait 实现牺牲效率换通用性，S3 实现再覆写优化。这是「接口默认正确、实现按需加速」的分层。

## 边界与常见误解

**误解一：以为 manifest 列出了对象存储里的全部片段。** 它只列出未折叠的最近片段（默认上限 2048 条），更早的全部在快照树里，要顺着 `SnapshotPointer` 逐层展开才能枚举。所谓「传递命名」是顺着指针树走，不是平铺清单。

**误解二：以为快照和 manifest 一样会被覆盖、也带 ETag。** 快照路径由 setsum 的十六进制摘要决定，内容寻址、永不覆写，因此不需要 ETag；只有固定路径的 manifest 才内嵌 ETag 做条件写。`ManifestWitness::ETag` 只出现在清单路径上。

**误解三：以为 `scrub` 会检查片段编号是否连续。** 它检查的是 setsum 对账、位点首尾相接、标识符变体一致、`initial_offset` 锚点，编号连续性那条还是源码里的 TODO。编号接续靠写入侧 `can_apply_fragment` 把关。

**误解四：以为一份 `Snapshot` 里可以同时装片段和快照指针。** `Snapshot::scrub` 明确拒绝这种混装，报「contains both fragments and snapshots」。一份快照要么装片段（depth=1），要么装更深一层的快照指针，两者互斥。

**误解五：以为 `contains_position` 对任意位点都能回答。** 它只看 `fragments`，落在已折叠快照区间里的位点会返回假。这不是遗漏，而是与 `scan_from_manifest`「内存里解决不了就返回 None」的语义配套；这类位点要走 `scan_with_cache` 展开快照。

**误解六：以为 `acc_bytes` 溢出会让清单损坏。** 它用 `saturating_add`，极端情况下钳在 `u64::MAX` 而不是回绕；`setsum` 的累加则是校验和本身的语义，两者不可互换。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/manifest.rs` | `Manifest` | 八字段清单本体；`new_empty` 初始化 |
| `rust/wal3/src/manifest.rs` | `SnapshotPointer` | 六字段快照指针；`JSON_SIZE_ESTIMATE=142` |
| `rust/wal3/src/manifest.rs` | `Snapshot` | 不可变折叠结果；`scrub` 拒绝混装 |
| `rust/wal3/src/manifest.rs` | `manifest_path` / `unprefixed_snapshot_path` | 清单与快照的路径规则 |
| `rust/wal3/src/manifest.rs` | `apply_fragment` / `apply_snapshot` | 清单的两条主变更路径 |
| `rust/wal3/src/manifest.rs` | `generate_snapshot` | 折叠判定与「保留末片段」 |
| `rust/wal3/src/manifest.rs` | `round_to_boundary` / `scrub` | 位点对齐与五道内存不变式 |
| `rust/wal3/src/lib.rs` | `Fragment` / `LogPosition` / `FragmentIdentifier` | 最小单位、位点与编号变体 |
| `rust/wal3/src/lib.rs` | `SnapshotOptions` | 两个体积阈值 |
| `rust/wal3/src/reader.rs` | `scan_from_manifest` / `scan_with_cache` | 内存定位与快照展开 |
| `rust/wal3/src/snapshot_cache.rs` | `SnapshotCache` | 快照 get/put 缓存 trait |
| `rust/wal3/src/interfaces/s3/manifest_reader.rs` | `ManifestReader` | manifest_load / manifest_head 的 S3 实现 |
| `rust/wal3/src/interfaces/mod.rs` | `ManifestConsumer` / `ManifestBoundsAndWitness` | 消费接口与轻量 bounds 视图 |

## 参考

- [Chroma 官方源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/manifest.rs` 中 Manifest、Snapshot、SnapshotPointer 的定义与全部方法，本页符号出处。
- [Chroma 官方文档：WAL3 与对象存储日志](https://docs.trychroma.com/)：WAL3 以对象存储不可变片段加清单为核心的设计背景。
- [Amazon S3 条件写与 ETag 文档](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-requests.html)：manifest 用 ETag 做 compare-and-swap 的语义依据。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）也有「日志—检查点—位点」的三段，但把提交点与目录信息放在共享内存和控制文件里，而 Chroma 把它们放进对象存储的 manifest 文件。对照这一页，五条工程启示：

1. **元数据体积要有硬上限。** `SnapshotOptions` 用「体积预算 ÷ 单指针估计字节」推出阈值，让清单不随历史增长。给 agent 设计带索引的元数据时，先算体积上界，否则日志写久了索引本身会变成瓶颈。
2. **不可变与可覆盖要分开用。** 热数据可覆盖加条件写，冷数据内容寻址加不可变。混用两种语义换来的是写放大与历史折叠的平衡，agent 管状态时应显式区分这两类。
3. **冗余信息可以防卡死。** 保留末片段当编号锚点，是「多存一点元数据换掉一整类故障」的范例。过度追求最小化状态往往把不变量藏进隐式约定。
4. **校验要对账，而不是重算。** setsum 累加加 collected 修正让写入 O(1)，代价是 GC 必须正确维护修正项。agent 维护增量状态时，要同时设计对账方程与修正项的责任人。
5. **已知欠账要显式记录。** 编号连续性那条 TODO 说明校验有缺口。给 agent 的校验流程里，未实现的检查应当有名字和归属，否则「扫过一遍」会被误当成「全部验证过」。
