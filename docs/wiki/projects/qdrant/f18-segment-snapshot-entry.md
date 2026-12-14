---
project: qdrant
feature: segment-snapshot-entry
title: 段快照入口：SnapshotEntry 打包段文件与增量日志
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/entry/snapshot_entry.rs
    symbols: [SnapshotEntry, take_snapshot, take_snapshot_with_pending_changes_logs, visible_pending_changes_log_files, get_segment_manifest]
  - path: lib/segment/src/segment/snapshot.rs
    symbols: [SEGMENT_MANIFEST_FILE_NAME, take_snapshot_with_pending_changes_logs, snapshot_files, updated_files, _get_segment_manifest]
  - path: lib/segment/src/data_types/manifest.rs
    symbols: [SegmentManifest, FileVersion, file_versions, or_segment_version]
  - path: lib/shard/src/proxy_segment/snapshot_entry.rs
    symbols: [visible_pending_changes_log_files, get_segment_manifest]
  - path: lib/collection/src/shards/local_shard/snapshot.rs
    symbols: [take_snapshot, proxy_all_segments_and_apply]
---

# 段快照入口：SnapshotEntry 打包段文件与增量日志

## 先讲个场景

你要给一个正在服务的集合做快照。最朴素的想法是「把段目录整个 tar 一遍」，但这条路马上撞上两堵墙。第一，段目录里除了向量、图、payload 这些正式文件，还可能躺着优化代理和快照代理留下的 pending changes 日志——有些日志已经并回段里等着删，有些正是这次快照必须带上、否则恢复后会漏掉删除的增量。无脑整目录照搬，会把该带的与不该带的混在一起。第二，快照期间用户还在写，直接对段持读锁打包会阻塞写入几十秒，而且打出来的「这一刻」在每个段之间对不齐。

qdrant 的做法是把「快照一个段」抽象成 `SnapshotEntry` trait：它不交出段对象本身，只回答三件事——段的 id 是什么、该段有哪些「可见」的 pending changes 日志、以及如何把这些文件与清单一起写进 tar。调用方拿这个 trait 就能打包，不必知道背后是普通段还是被代理包着的段。快照前所有段先一起被套上代理，把写入引到临时段，于是每个段都冻结在同一时刻；快照时 `take_snapshot` 只挑段文件和可见日志入 tar，不整目录复制；`SegmentManifest` 逐文件记版本，让增量快照只打包真正变过的文件。这一页讲这三个动作怎么配合，以及为什么活段与快照副本互不影响。

## 一句话职责

`SnapshotEntry` 是段对快照的统一入口：它用 `take_snapshot` 把段文件与可见的 pending changes 日志按 `SegmentManifest` 的版本记进 tar，用 `visible_pending_changes_log_files` 决定哪些日志要带、哪些要排除，代理段则把自己的日志追加进被包装段的快照；快照通过代理冻结瞬间状态，活段继续写主目录，恢复时靠清单与日志重放定格到创建那一刻。

## 机制是什么

### 快照不复制目录，而是按清单挑文件

`SnapshotEntry::take_snapshot` 的默认实现只有一件事：调 `take_snapshot_with_pending_changes_logs`，并把 `visible_pending_changes_log_files()` 的结果作为要打包的日志传进去。`Segment` 的实现里，`snapshot_files` 函数按组件逐类取文件——向量索引、向量存储、量化向量、payload 索引、payload 存储、id tracker——再单独追加 `segment.json`（段状态）与版本文件 `VERSION_FILE`，最后追加那批可见日志。每个文件路径都被剥掉段目录前缀，落到 tar 的 `files/` 子路径下。这里没有任何「遍历段目录全部条目」的代码：**入 tar 的清单来自各组件主动报告的文件集合，不是目录里碰巧存在什么**。这正是「快照不整目录照搬」的第一层含义。

### 清单逐文件记版本，而不是一个段版本号糊弄

`SegmentManifest` 有三个字段：`segment_id`、`segment_version`、`file_versions`。`_get_segment_manifest` 给不同来源的文件分配不同版本：段状态等通用文件记 `Unversioned`（回放时回落到段版本），向量存储文件用 `version_tracker.get_vector(name).or(version)`，payload 存储用 `get_payload()`，不可变文件用 `initial_version`，payload 索引文件按 schema 字段的版本，pending changes 日志记 `Unversioned`。`FileVersion` 只有两个变体：`Version(u64)` 与 `Unversioned`，后者在比较时用段版本替代。这套设计让「哪些文件在两次快照之间变过」可以被精确判断，是增量快照的基础。

### 可见日志的取舍：带什么、不带什么

`SnapshotEntry` 的接口注释把取舍写得很清楚：`visible_pending_changes_log_files` 要带的是「底层段加载时发现的日志，加上从本层往下的每一层活代理的日志」。明确排除两类：包装本段的代理的日志——那种代理的日志只含冻结之后的新变化，不属于快照要定格的瞬间；以及已经撤掉、等待删除的代理日志——那些变更已经并进段里、且段在快照前会先刷盘。普通 `Segment` 的实现很简单：过滤 `pending_changes_logs` 里仍是文件的那些。代理段 `ProxySegment` 的实现则先拿被包装段的可见日志，再把自己的 `pending_changes.log_path()`（若文件存在）追加进去——这就是「代理把自己的日志加进被包装段快照」的落点，也是上一页代理段与这一页真正接上的那根线。

### 三种快照格式，tar 里的布局不同

`SnapshotFormat` 有三档：`Ancient`（<0.11.0，段 tar 是整个目录的拷贝，现已不支持）、`Regular`（每个段一个 `<uuid>.tar`，内部有 `files/` 子目录）、`Streamable`（段目录直接展开在快照里，不再套一层段 tar）。`take_snapshot_with_pending_changes_logs` 按 format 分叉：Regular 把一个流式 tar 写进 `<segment_id>.tar`，Streamable 则在当前 tar 里 descend 到段 id 目录直接写文件。清单文件 `segment_manifest.json` 只在传了 `manifest` 参数时写入，路径是段目录下的 `files/segment_manifest.json`——它记的是这次快照实际包含哪些文件与版本，恢复时据此取舍。

<figure class="wiki-viz" data-viz="qdrant-snapshot-tar-layout" data-kind="array-segments" data-title="快照 tar 里段文件、段状态、版本文件与可见增量日志的段落布局"></figure>

## 数据结构长什么样

### `SegmentManifest` 与 `FileVersion`

| 字段/变体 | 形态 | 作用 |
|---|---|---|
| `segment_id` | `String` | 段目录名（UUID），快照里定位段 |
| `segment_version` | `SeqNumberType` | 段整体版本，代理会把自己的版本覆盖进来 |
| `file_versions` | `HashMap<PathBuf, FileVersion>` | 每个文件相对段目录的路径 → 版本 |
| `FileVersion::Version(v)` | 数字 | 该文件自己的版本 |
| `FileVersion::Unversioned` | serde 为 `null` | 比较时用段版本替代 |

`file_version(path)` 取单文件版本，`file_versions()` 迭代所有 `(path, version)`。`or_segment_version` 是让两种变体能统一比较的关键：`Unversioned` 回落到段版本，`Version` 保留自身。serde 上 `FileVersion` 是 untagged 枚举，`Version(42)` 序列化成 `42`，`Unversioned` 序列化成 `null`——快照里的清单因此是紧凑的 JSON。

### 代理段如何改写清单

`ProxySegment::get_segment_manifest` 先拿被包装段的清单，然后做两处修改：把 `segment_version` 改成本代理的 `version()`，再把本代理的 pending changes 日志文件路径（只取文件名）以 `FileVersion::Version(manifest.segment_version)` 插进 `file_versions`。这样快照清单里就多了一条「本代理日志，版本 = 代理版本」，恢复时知道要在段版本这个点重放它。`segment_id()` 则直接转发给被包装段——快照里段的身份不变，只是内容定格在代理建立的那一刻。

### 快照清单的顶层聚合

`SnapshotManifest` 是 `HashMap<String, SegmentManifest>` 的透明包装。分片快照时 `snapshot_manifest()` 遍历 holder 里每段、调 `get_segment_manifest()` 聚成一张总清单；恢复侧 `load_from_snapshot` 反过来从解包的快照目录读每段清单。传进 `take_snapshot` 的 `manifest` 是「请求方希望这次快照对齐到的旧清单」——增量快照时它决定哪些文件可以跳过；请求方用 `segment_id()` 在总清单里查到该段那一册，再以 `Cow::Borrowed` 或 `Cow::Owned(SegmentManifest::empty(...))` 传给段的 `take_snapshot`。一张总清单管所有段，但每个段只看自己那一册，因此段的打包逻辑不需要知道集合里还有多少别的段。

### 清单与 tar 的实际层级

Regular 格式下，段清单写在 `<segment_id>/files/segment_manifest.json`，段文件写在 `<segment_id>/files/<相对路径>`，整个段再被套进 `<segment_id>.tar`；Streamable 格式下，段 id 这一层直接是目录，清单与文件同在 `files/` 下。`SNAPSHOT_FILES_PATH` 常量（值为 `files`）就是这一层的名字，tar 里所有段文件都 descend 到它下面。版本文件与段状态文件和其它文件一起进 `files/`，但不受 `include_if` 过滤——它们是段能被识别与加载的骨架，增量快照也必须带。可见日志同样落在 `files/` 里，保持相对段目录的原路径（剥掉段目录前缀后），恢复时按清单里的键找回去。

### 活段与快照副本的持有关系

快照用的是 `take_snapshot_with_pending_changes_logs`，它从各组件借出文件句柄写进 tar，并不移动或锁定这些文件的物理路径。快照前 `proxy_all_segments` 把所有段换成代理，写入被引到独立的临时可追加段；被包装的段冻结，因此读它们的文件得到的是一个稳定视图。tar 写完后 `unproxy_all_segments` 撤代理，活段继续在原目录接写。快照副本里的文件是 tar 中的一份字节拷贝，和主目录里的活文件从此各走各路——这正是「活段继续写主目录、快照定格创建瞬间」的物理基础。

<figure class="wiki-viz" data-viz="qdrant-snapshot-holding-graph" data-kind="graph-relate" data-title="活段、代理临时段、快照 tar 副本三方持有关系：快照持独立字节、活段继续写主目录"></figure>

## 怎么实现的

### 第一步：先把所有段一起代理，冻结同一瞬间

`take_snapshot` 走 `proxy_all_segments_and_apply`：先建临时可追加段承接快照期间的写，再给每个段套 `UnsyncedProxySegment`、对齐字段索引、注册临时段、落版本，最后一次性把所有代理换进 holder。源码注释强调「所有段同时代理」是为了让被包装的段都停在同一时间点——否则先代理的段与后代理的段之间会有一个写入窗口，快照就不是同一个瞬间的集合状态。`f` 回调在每个段上直接调 `take_snapshot`，每段快照完立刻单独撤代理，让代理尽量短命；整个过程持读锁，防止外部 actor 在代理态改动 holder。

### 第二步：算清单，决定要带哪些文件

如果调用方传了旧清单 `manifest`，`take_snapshot_with_pending_changes_logs` 先算 `_get_segment_manifest`（当前清单），序列化成 `files/segment_manifest.json` 写进 tar，再调 `updated_files(manifest, &updated_manifest)` 得到「相对旧清单变过的文件集合」。之后所有 `blocking_append_file` 都过一道 `include_if`：只打包集合内的文件。若无旧清单，`include_if` 恒真，退化为全量快照。这就是增量快照的实现：不是复制目录，而是比较两次清单的版本差。

### 第三步：`updated_files` 的三条判定

判定写在 `updated_files` 里，按顺序三条：旧清单没有这个文件 → 纳入；旧版本小于当前版本 → 纳入（比较时 `Unversioned` 已回落到段版本，所以三种版本组合——都无版本、一边有版本、都有版本——都能统一比较）；两边版本都是 0 → 仍然纳入，因为源码注释指出版本 0 无法区分「全新的空段」与「刚应用了操作 0 的段」，保守起见总是带上。这三条把「哪些文件变过」收敛成一个确定集合，避免漏带导致恢复后数据缺失。

### 第四步：按组件写文件进 tar

`snapshot_files` 依次处理每个向量数据的索引文件、存储文件、量化文件，再是 payload 索引、payload 存储、id tracker 文件；每取一个文件路径就 `strip_prefix` 掉段目录前缀，过 `include_if` 后 `blocking_append_file`。之后无条件追加段状态文件与版本文件（这两个不走 `include_if`，因为它们是段可用性的骨架）。最后追加可见的 pending changes 日志：`strip_prefix` 后写入，并用 `ok_not_found` 容忍「清单列了但文件已被删除」——日志只有在变更已经持久化到别处后才会被删，所以这种竞态是安全的。

### 第五步：代理日志进清单与 tar

代理段的快照走 `ProxySegment::take_snapshot_with_pending_changes_logs`：它把调用转发给被包装段，并把自己那批 `pending_changes_logs`（含本代理日志）一并传下去。于是被包装段的 `snapshot_files` 在最后一步会把代理日志写进 tar，清单里也早由 `get_segment_manifest` 记好了它的版本。恢复时 `recover_pending_changes` 按 level 回放这些日志，把冻结瞬间之后、但已被快照包含的删除重新应用到段上——快照因此不是「纯段文件」，而是「段文件 + 让这个瞬间状态自洽的增量日志」。

### 第六步：撤代理，活段继续写

回调结束后 `unproxy_all_segments` 把代理变更补回原段、换回原段、移除临时段。快照期间的用户写入落在临时段里，撤代理后这些写入成为 holder 的正常状态；快照 tar 里则完全没有临时段——它只冻结了被包装段的瞬间。活段从代理态恢复后继续写主目录，与快照副本再无瓜葛。

### 第七步：恢复时快照后的写入被丢弃

快照 tar 里的段文件与日志是定格瞬间的字节拷贝。恢复出一份新集合后，之后用户对**活集合**的写入只落在活段主目录，不会回头改快照副本。反过来，从快照恢复出的集合只包含快照瞬间的状态：快照创建之后发生的写入不在 tar 里，恢复自然看不到它们——这就是「恢复快照会丢弃快照后的写入」的直接原因，不是丢了数据，而是快照本就不包含那些写入。版本文件和日志保证 tar 内的状态自洽，不保证它跟上快照之后的现实。

<figure class="wiki-viz" data-viz="qdrant-snapshot-write-diff" data-kind="state-diff" data-title="快照后继续写入时新增点只出现在活段主目录、不在快照副本，恢复会丢弃快照后的写入"></figure>

## 一次操作里数据怎么变

拿一个段 S（当前版本 42，一个 pending changes 日志含 op 40 的删除）做一次 Regular 快照，看四个量：段是否冻结、写入去向、tar 内容、恢复后状态。

| 步 | 动作 | S 状态 | 写入去向 | tar 里的内容 |
|---|---|---|---|---|
| 0 | 快照前 | 可追加 | S 主目录 | 无 |
| 1 | 套代理 + 临时段 T | 冻结（被代理） | T | 无 |
| 2 | 删点 p（op 43） | 冻结 | 代理日志 | 无 |
| 3 | 算清单 + updated_files | 冻结 | T | 清单含段文件 + 日志 |
| 4 | snapshot_files 写 tar | 冻结 | T | 段文件 + op40 日志 + 清单 |
| 5 | 撤代理并回写 | 恢复可追加 | S 主目录 | 不变 |
| 6 | 之后 upsert 新点 q | 可追加 | S 主目录 | 无 q |

第 2 步的删除进的是代理日志，不在快照 tar 里——因为它是冻结之后的新变化，不属于要定格的瞬间。tar 里带的是冻结前就存在的 op 40 日志（第 4 步）。代理日志在撤代理时并回 S，所以活集合里 p 被删，但快照恢复出的集合里 p 还在（快照定格在 op 40 之后、op 43 之前）。这不是 bug，而是快照语义的精确边界。

第 6 步的新点 q 只出现在 S 主目录。若日后从这个 tar 恢复，集合里没有 q——快照后的写入被丢弃。恢复侧靠清单里的版本与日志重放到「快照瞬间」，不尝试追赶现实。

### 三种格式下的 tar 形态对照

同一个段在 Ancient / Regular / Streamable 三种格式下，tar 里的路径完全不同。Ancient 把一个段目录整体塞进 `<uuid>.tar`，文件直接躺在 tar 根（`segment.json`、`CURRENT`、SST 文件…），没有 `files/` 这一层，也没有清单；`take_snapshot_with_pending_changes_logs` 遇到它会打 `debug_assert!(false)` 并返回 `Unsupported snapshot format`。Regular 把段写成 `<uuid>.tar`，内部先 descend 到段 id 目录、再 descend 到 `files/`，所有段文件与清单都在 `files/` 下。Streamable 不套段 tar，直接在当前 tar 流里 descend 到段 id 目录写 `files/`。同一份快照功能要同时服务「兼容旧归档」和「高效流式传输」两种目标，格式分叉就是这条兼容带的落点。

### 恢复侧的镜像流程

恢复时 `SnapshotManifest::load_from_snapshot` 扫描解包后的快照目录，对每个段目录读它的清单；每个段的清单列出该段在 tar 里包含哪些文件、各自什么版本。`recover_pending_changes` 再按 level 与版本回放那些随快照带出来的代理日志。于是「创建时写清单 + 带日志」与「恢复时读清单 + 回放日志」是一对镜像动作：创建侧决定定格什么，恢复侧据此重建那个瞬间。任何一侧对清单的理解出现偏差（漏带文件、错记版本）都会在另一侧变成数据缺失，所以源码在所有这些地方都用 `debug_assert!` 校验路径仍在段目录内——`_get_segment_manifest` 里有一条 `path.starts_with(&self.segment_path)` 的断言，防止文件路径越出段目录。`strip_prefix` 负责把绝对路径剥成相对路径，两者一起把「tar 里的路径」约束在段目录之内。

## 关键取舍

### 取舍一：按组件报文件 vs 整目录 tar

整目录复制简单直接，但会把未传播的代理日志、临时文件一并带上，恢复时状态不确定。按组件报文件让「什么进快照」成为显式决策，代价是每个组件要实现 `files()` / `immutable_files()`，且新增组件容易漏报。qdrant 选择前者，因为快照的正确性比实现的省事重要得多。

### 取舍二：可见日志只带活代理链，不带包装者与已撤代理

包装本段的代理日志只含冻结后的变化，带进去会让快照"看到未来"；已撤代理的日志变更已在段里、段又先刷了盘，带进去是冗余。排除它们让 tar 精确对应一个瞬间。代价是 `visible_pending_changes_log_files` 的逻辑要分清代理层级与存活状态，不能简单列目录。

### 取舍三：增量快照靠清单版本差 vs 全量复制

版本差让连续快照只带变化的文件，省 IO 与存储；代价是版本分配要仔细（向量、payload、索引各有独立 tracker 版本），且版本 0 的歧义要专门兜底。qdrant 用三条判定规则把歧义收敛掉，用「保守多带」而非"聪明猜测"处理不确定。

### 取舍四：快照期间代理所有段 vs 逐段加锁

逐段加锁会让各段冻结时刻不一致，集合级快照失去原子性；同时代理所有段保证同一瞬间，写入走临时段不阻塞。代价是代理态期间 holder 持读锁、不能做其它写锁操作，且要为每段付一份代理与日志开销。用"锁范围换快照一致性"是这里的核心交换。

## 边界与常见误解

**误解一：以为快照是把段目录整个打包。** 不是。`snapshot_files` 按组件逐类取文件，只加段状态与版本文件及可见日志，目录里其它文件不会自动进 tar。

**误解二：以为所有 pending changes 日志都要带。** 不是。只带「底层段加载时发现的日志 + 本层往下的活代理日志」；包装本段的代理日志和已撤代理的日志明确排除。

**误解三：以为快照会阻塞写入。** 不会长时间阻塞。快照前所有段被代理、写入引到临时可追加段；快照完撤代理，写入回到活段。读锁只防止 holder 结构被外部改动。

**误解四：以为 `segment_manifest.json` 是可有可无的元信息。** 它是增量快照的取舍依据与恢复的版本指南：清单里的版本决定哪些文件进 tar、恢复时按什么版本重放日志。没有它，增量快照无法正确拼接。

**误解五：以为恢复快照能拿到快照之后的写入。** 不能。tar 只包含冻结瞬间段文件与那一刻之前的可见日志；之后写入落在活段主目录，不在快照副本里，恢复出的集合定格在创建瞬间。

**误解六：以为代理段的快照会把代理日志重复带两次。** 不会。代理的 `visible_pending_changes_log_files` 取被包装段日志再追加自己的，每个日志文件路径唯一；清单里同一路径以 HashMap 键去重，写 tar 时也只写一次。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/entry/snapshot_entry.rs` | `SnapshotEntry` | 段对快照的统一 trait 与默认 `take_snapshot` |
| `lib/segment/src/segment/snapshot.rs` | `take_snapshot_with_pending_changes_logs` | 算清单、写 tar 的主流程 |
| `lib/segment/src/segment/snapshot.rs` | `snapshot_files` | 按组件挑文件、追加状态/版本/日志 |
| `lib/segment/src/segment/snapshot.rs` | `updated_files` | 增量快照的版本差判定三条规则 |
| `lib/segment/src/data_types/manifest.rs` | `SegmentManifest` / `FileVersion` | 逐文件版本与 serde 表示 |
| `lib/shard/src/proxy_segment/snapshot_entry.rs` | `visible_pending_changes_log_files` / `get_segment_manifest` | 代理日志进快照与清单改写 |
| `lib/collection/src/shards/local_shard/snapshot.rs` | `proxy_all_segments_and_apply` | 快照期间全段代理、写入走临时段 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`SnapshotEntry`、`snapshot_files`、`SegmentManifest`、代理快照的全部出处。
- [Qdrant 快照文档](https://qdrant.tech/documentation/concepts/snapshots/)：创建、恢复与增量快照的官方说明。
- [Qdrant 分布式快照与恢复](https://qdrant.tech/documentation/guides/distributed_deployment/)：分片快照在集群中的使用方式。
- [tar 格式说明](https://www.gnu.org/software/tar/manual/)：快照 tar 归档的通用背景。

## 与主核 / AI 的关系

主核（`engine/db/`）的备份与这一页有四个可迁移的工程点。

1. **备份入口应抽象成"贡献什么文件"，而非"交出整个对象"。** `SnapshotEntry` 只暴露 id、可见日志、打包动作，调用方不必知道背后是普通段还是代理。给 agent 设计备份/导出接口时，让被备份方自己声明「哪些字节属于这个瞬间」，比外部遍历目录更可靠。

2. **逐文件版本是增量备份的前提。** `SegmentManifest` 给每类文件分配独立版本，增量快照才能只带变化部分。凡是"周期性快照大状态"的系统，都应先把版本粒度下沉到文件/记录级，否则只能全量。

3. **冻结瞬间要覆盖所有分片；写入要有去处。** 全段一起代理保证集合级一致性，临时段承接写入避免阻塞。给 agent 设计一致性快照时，"统一冻结点 + 独立写入通道"是比逐对象加锁更稳的范式。

4. **明确快照语义边界：定格瞬间，不追赶现实。** 恢复丢弃快照后写入是设计选择而非缺陷。对外说明备份系统时，要把"恢复到哪个点、丢什么"讲清楚，避免使用者误以为快照是实时复制。
