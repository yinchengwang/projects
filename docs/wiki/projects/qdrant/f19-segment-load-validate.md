---
project: qdrant
feature: segment-load-validate
title: 段加载与校验：load_segment 按段内清单装配
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/segment_constructor/segment_constructor_base/segment.rs
    symbols: [load_segment, normalize_segment_dir, NewSegmentToken, SegmentVersion]
  - path: lib/segment/src/segment_constructor/segment_constructor_base/create_segment.rs
    symbols: [create_segment, open_vector_storage, open_dense_vector_data, prefill_vector_storage, check_vector_name_path]
  - path: lib/segment/src/id_tracker/format_detection.rs
    symbols: [IdTrackerFormat, detect_local, from_presence]
  - path: lib/segment/src/index/hnsw_index/hnsw.rs
    symbols: [HNSWIndex, open, load_or_derive_config]
  - path: lib/segment/src/index/hnsw_index/graph.rs
    symbols: [check_base_vector_layout_compatibility]
  - path: lib/segment/src/segment/snapshot_validation.rs
    symbols: [validate_restored_segment, validate_sparse_vector_index, validate_compressed_index]
---

# 段加载与校验：load_segment 按段内清单装配

## 先讲个场景

节点重启，磁盘上有一堆 UUID 命名的段目录。有的目录是正常保存的，有的目录是上次崩溃时写了一半留下的——缺版本文件、目录名不是合法 UUID、甚至某个向量索引文件被截断了。加载器要先决定哪些目录算段，再对每个合法目录把向量、图、payload、映射表一份份打开并绑成一个可用的 `Segment`。如果它对坏目录照单全收，查询就会打到一个半装配的对象上：id tracker 有映射但向量存储没打开，或者图参数与向量布局对不上，搜索时才会以最隐蔽的方式崩掉。

qdrant 的做法是把加载做成一条有明确边界的流水线。`normalize_segment_dir` 先清掉明显不完整的目录、把非法目录名改名；`load_segment` 再读版本文件、拒绝高于当前程序的版本、按旧版本做状态迁移；`Segment::load_state` 读出段配置；`create_segment` 按配置逐份打开文件、逐份校验，最后才在一个 `Ok(Segment { ... })` 表达式里把对象组装出来。任何一步的 `?` 都直接返回错误——**不存在「返回半个段」这种结果**。这一页讲这条装配链的顺序、校验点、以及哪些不一致是硬错误、哪些被有意转换成重建或补齐。

## 一句话职责

`load_segment` 是从磁盘段目录重建 `Segment` 的唯一入口：先用 `normalize_segment_dir` 清理残留，再读版本文件做兼容判断与迁移、读 `segment.json` 得到配置，然后由 `create_segment` 按配置逐份打开 payload 存储、id tracker、向量存储、payload 索引、量化向量与向量索引并校验路径/版本/布局，全部成功后一次性构造 `Segment`；任一步失败即返回错误，不产出半装配段。

## 机制是什么

### 加载依据的是段内状态文件与路径约定，不是外部清单参数

需要先厘清一个容易望文生义的点：`load_segment` 的签名里没有「清单」参数。它接收 `path`、`uuid`、`deferred_internal_id`、`stopped`、`ignore_missing_version` 五个参数，装配依据是段目录内的 `version.info`（由 `SegmentVersion::load_universal` 读）、`segment.json`（段状态，含配置）以及各组件的固定路径约定（`vector_storage-<name>`、`vector_index-<name>`、`payload_index` 等）。快照恢复场景里另有一份 `SegmentManifest`，它决定解包后哪些文件存在；加载器看到的是已经落地的文件集合，而不是拿一份清单去逐个点名打开。把这件事说清楚，才能理解「按清单装配」在这里的真实含义：**按段内持久化的配置与版本标记装配，而非按某个外部传进来的 manifest 对象装配**。

### 入口先洗目录，再谈加载

`normalize_segment_dir` 做三件事：把扩展名为 `deleted` 的目录当残留删掉；用 `SegmentVersion::load_universal` 检查版本文件，缺失就删目录（用 `safe_delete_with_suffix` 改名再删）；最后把目录名强转成合法 UUID，不合法就 `Uuid::new_v4()` 改名并 `sync_parent_dir`。这三步发生在 `load_segment` 之前，目的是让「能被加载的目录」满足两个前提：有版本文件、目录名是 UUID。源码注释把缺版本文件的目录解释为「上次保存时崩了」——这正是 f17 里 `SegmentVersion::save` 被刻意放到最后一步的原因：版本文件是「这个段已经建好」的提交标记。

### 版本判断分三档：太新拒绝、太老拒绝或迁移、缺失看场景

`load_segment` 读到的 `stored_version` 与 `SegmentVersion::current()` 比较：若存储版本高于程序版本，直接返回 "Data version ... is newer than application version. Please upgrade the application"，不做任何猜测性降级；若 `major == 0 && minor < 3`，返回不兼容错误；`0.3` 走 `load_segment_state_v3` 把旧状态转成当前格式并 `save_state`，`<=0.5` 走 `load_segment_state_v5`，之后 `SegmentVersion::save` 写回新版本号。版本文件缺失时，只有 `ignore_missing_version == true` 才放行——这个开关的注释限定它只能用于「本进程刚用 `ready: false` 建好、还没写版本文件」的段，生产加载一律传 `false`。

<figure class="wiki-viz" data-viz="qdrant-load-version-fork" data-kind="flow-chart" data-title="版本文件缺失、过新、过旧时的拒绝与迁移分叉，以及布局不符的硬错误"></figure>

### 装配顺序是依赖顺序，不是随意排列

`create_segment` 的顺序有明确依赖：先校验每个向量名不会越出段目录（`check_vector_name_path`）；再开 payload 存储；再根据可追加性探测 id tracker 格式（`IdTrackerFormat::detect_local`）；再按配置打开每个稠密/稀疏向量存储；再开 payload 索引（它依赖 payload 存储、id tracker 与向量存储三个句柄）；再对每个向量数据做 `open_dense_vector_data`，里面先 `prefill_vector_storage` 对齐点数，再加载量化向量，最后 `open_vector_index`（依赖向量存储、id tracker、payload 索引与量化向量）。向量索引必须最后开，因为它持有前面几份的 Arc 引用。这个顺序决定了「任一步失败」的代价：前面打开的句柄都是局部变量，随 `Err` 返回一起被丢弃，不会泄漏一个对外可见的半成品。

### 一步失败就整体放弃，靠的是 Rust 的错误传播与最后一次性构造

`Segment` 结构体只在 `create_segment` 的最后一行 `Ok(Segment { ... })` 被构造。在此之前所有组件都放在局部变量里，任何 `?` 提前返回都会让它们按栈展开顺序析构。这比「先 new 一个空 Segment 再逐字段填」安全得多：后者会留下一个字段不全的对象，除非额外写状态位并保证每个读取点检查。源码的写法把「原子性」变成了语言层面的事实——**函数签名只能返回 `OperationResult<Segment>`，成功时对象必然完整**。这也是「静默降级被刻意禁止」的结构性保证：没有半装配态可以悄悄返回。

### 哪些不一致是硬错误，哪些被转成补齐或重建

并不是所有不一致都报错。`check_vector_name_path` 拒绝含 `ParentDir`、`RootDir`、`Prefix` 的向量名（来自不可信快照，防路径逃逸）；版本过新、版本过旧且 <0.3、内联图向量布局不符、持久化稀疏索引的 datatype 与段配置不符——这些都是硬错误或校验失败。相反，`prefill_vector_storage` 发现向量数与 id tracker 点数不等时，不报错而是 `prefill_deleted_entries` 补删除位；HNSW 配置缺文件时 `load_or_derive_config` 从向量存储派生配置；持久化稀疏索引版本与当前不同时 `validate_compressed_index` 返回 `Ok(())`，交给加载时重建。这条区分很重要：**校验的目标是「不加载一个会误读磁盘字节的对象」，而不是「任何不一致都停机」**。

<figure class="wiki-viz" data-viz="qdrant-load-assembly-steps" data-kind="step-machine" data-title="从版本检查、状态读取到逐份打开组件、最后一次性构造 Segment 的装配推进"></figure>

## 数据结构长什么样

### 加载入口的五个参数

| 参数 | 类型 | 作用 |
|---|---|---|
| `path` | `&Path` | 段目录，应已由 `normalize_segment_dir` 处理过 |
| `uuid` | `Uuid` | 段 id，最好与目录名一致，测试中可传 `Uuid::nil()` |
| `deferred_internal_id` | `Option<PointOffsetType>` | deferred 点起点，仅对可追加段生效 |
| `stopped` | `&AtomicBool` | 加载过程中的取消旗标，打开向量数据时逐段检查 |
| `ignore_missing_version` | `bool` | 是否容忍缺版本文件，只有本进程 `ready: false` 自建段可用 |

`ignore_missing_version` 是这五个里最危险的：传错就会把一个未提交段当正常段加载。源码注释特意把适用条件写成「reloading a segment this same process just built with `ready: false`」，不是「重启时缺版本文件也放过」。

### 段状态与版本文件

`Segment::load_state` 从 `segment.json` 读出 `SegmentState`，其中的 `config` 决定要开哪些向量、用什么存储类型和索引类型。`SegmentVersion` 实现 `StorageVersion`，版本文件由 `SegmentVersion::save` 写入，`load_universal(&MmapFs, path)` 读出。版本文件在 `build_segment` 里是最后写的：先 `save_current_state()`，再在 `ready == true` 时 `SegmentVersion::save`。`NewSegmentToken` 用 `#[must_use]` 提醒调用方「新段必须注册进清单或显式 drop」，把「建段后忘登记」变成编译期警告——这与加载时 `normalize_segment_dir` 删除无版本目录是同一条纪律的两端。

### id tracker 的三种磁盘格式

`IdTrackerFormat` 有三个变体：`Mutable`（可追加，append-only 映射 + 版本日志）、`Immutable`（单个 `id_tracker.mappings` 文件，全量载入内存）、`Disk`（`id_tracker.i2e` + `id_tracker.e2i`，惰性读取）。`detect_local(segment_path, is_appendable)` 调 `from_presence`：可追加段一律 `Mutable`；不可追加段若有 disk 文件就选 `Disk`，否则若有 v1 mappings 文件就选 `Immutable`，都没有则回落到 `Mutable`（刚建好还没写映射文件的段）。加载器不靠猜配置字段，而是看文件是否存在——这让旧段在没有显式格式标记的情况下也能被识别。

### 向量存储与索引的分派

`open_vector_storage` 按 `VectorDataConfig::storage_type` 分派：`Memory` 直接报「RocksDB is not supported in this Qdrant version」；`Mmap`/`InRamMmap` 开定长 mmap；`ChunkedMmap`/`InRamChunkedMmap` 开可追加分块 mmap；`GraphInline` 把向量内联进 HNSW links 文件。`open_vector_index` 按 `index` 分派：`Indexes::Plain` 建 `PlainVectorIndex`（精确扫描），`Indexes::Hnsw` 调 `HNSWIndex::open`。两条分派都由段配置驱动，加载器不会因文件存在就自作主张开索引——配置说 Plain，即便目录里有图文件也不开。

### 图布局兼容性检查

`HnswGraph::check_base_vector_layout_compatibility(expected_size, expected_align)` 取图的 `base_vector_layout()`，只有当 `layout.size() == expected_size` 且 `layout.align() >= expected_align` 时返回 `Ok`，否则报 "Inline graph vector layout mismatch: expected size=... align=..., found=..."。这是加载期少有的、直接以「维度/布局不符」为由拒绝的显式检查，服务于向量内联进图的格式：图文件里每个点携带的向量字节布局必须与存储期望的一致，否则按错误宽度读会静默错位。`GraphVectors::new(graph, len)` 在建内联存储时把图句柄与长度绑在一起，正是这条检查所约束的对象。

### 快照恢复侧的额外校验

`validate_restored_segment` 是快照解包后的前置校验，不属于 `load_segment` 本体，但与它共用「不放过误读磁盘字节」的原则。它对版本 `<=0.5` 的旧段直接跳过（那时还没有稀疏向量），否则读段状态、对每个稀疏向量调 `validate_sparse_vector_index`：持久化类型才校验，按 datatype 分派到 `validate_compressed_index`；索引版本与当前不同就返回 `Ok` 交给加载时重建；存储的索引配置 datatype 与段配置不符则报 `validation_error`；最后 `index.validate()` 真正验 posting list。失败时打 warn 并 `remove_dir_all` 那个索引目录，让加载阶段重建；只读段无法重建，因此会在加载时失败而不是静默降级。

<figure class="wiki-viz" data-viz="qdrant-load-success-vs-abort" data-kind="state-diff" data-title="装配成功段立即可查询与任一步失败后段不被持有的可用性差异"></figure>

## 怎么实现的

### 第一步：目录规范化决定哪些目录有资格成为段

`normalize_segment_dir` 按「残留删除 → 版本文件检查 → UUID 改名」三步走。删除与改名都走 `safe_delete_with_suffix` / `rename_while_held`，并 `sync_parent_dir` 持久化目录变更。一名不合格的目录不会进入加载器视野——这把大量脏数据挡在解析逻辑之外，也解释了为什么 f17 的失败优化路径要显式清理孤儿段：留下的目录若没有版本文件，下次启动会被当作崩溃残留删掉。

### 第二步：版本读取与迁移

`load_segment` 先 `SegmentVersion::load_universal` 读版本，`Some(v)` 时与当前版本比较并迁移；`None` 时按 `ignore_missing_version` 决定报错还是放行。迁移路径里 `load_segment_state_v3` / `load_segment_state_v5` 把旧 JSON 状态转成当前 `SegmentState`，`Segment::save_state` 写回，最后 `SegmentVersion::save` 落新版本标记。迁移失败同样直接返回 `Err`，不会有「旧状态已读、新状态没写成」的段被交付。

### 第三步：读段状态，拿到配置

`Segment::load_state(path)` 读 `segment.json`，计时器 `log_load_timing(path, "load_state", started)` 记录耗时。配置里包含 `vector_data`、`sparse_vector_data`、`payload`、量化与可追加性等全部装配输入。后续 `create_segment` 完全按这份配置走，不再扫描目录猜结构——目录里多出来的文件不会自动被加载，配置里声明但缺失的文件会在打开时报错。

### 第四步：校验向量名路径

`create_segment` 第一件事是遍历 `config.vector_data.keys().chain(config.sparse_vector_data.keys())`，对每个名字调 `check_vector_name_path`。它检查 `Path::new(vector_name).components()`，只要出现 `ParentDir`、`RootDir` 或 `Prefix` 就返回 validation error。源码注释说明向量名可能来自不可信快照（`segment.json`、WAL、pending changes），而它会被拼进 `vector_storage-<name>` 这样的路径——这一步是在装配前堵住路径穿越。

### 第五步：开 payload 存储与 id tracker

`create_payload_storage(segment_path, config)` 先打开 payload 存储。随后 `config.is_appendable()` 决定 `deferred_internal_id` 是否生效、以及 id tracker 的格式探测。`IdTrackerFormat::detect_local` 查两份映射文件是否存在；`MutableIdTracker::open` 的实现里先 `load_versions` 再 `load_mappings`（回放映射需要知道哪些槽位有版本），并对「有版本文件没映射文件」打 `debug_assert!(false)` 与 error 日志、对「有映射没版本」打 warn，说明这些不一致在加载期是被显式标记而不是静默吞掉。

### 第六步：开向量存储

对每个稠密向量，`open_vector_storage` 按配置里的 `storage_type` 与 `dim` 打开对应文件。对稀疏向量则 `create_sparse_vector_storage` 按 `SparseVectorStorageType::Mmap` 打开 mmap 稀疏存储。每个存储打开后都有 `log_load_timing` 记录——加载性能是可观测的，段越大越能定位是哪一份文件拖慢了启动。

### 第七步：开 payload 索引

`StructPayloadIndex::open` 同时接收 payload 存储、id tracker、向量存储集合三个句柄，以及 payload 索引路径、`StorageType::from_appendable(appendable_flag)` 与 `load_mode`。它必须排在三者之后，因为它要建立字段到点的索引并可能依赖向量数据做范围判断。`load_mode` 在 `load_segment` 里是 `IndexLoadMode::LoadExisting`，在 `build_segment` 里是 `CreateIfMissing`——同一个 `create_segment` 靠这个参数区分「加载」与「新建」。

### 第八步：对每个向量数据做补齐、量化与索引

`open_dense_vector_data` 先 `prefill_vector_storage`：比较 `id_tracker.total_point_count()` 与 `vector_storage.total_vector_count()`，不等就打 debug 日志并 `prefill_deleted_entries(point_count)`——这是为「给已有段新增命名向量」留下的补齐口，不是错误。然后按配置加载量化向量（`QuantizedVectors::load`），最后 `open_vector_index`。稠密索引若配置 HNSW，`HNSWIndex::open` 用 `load_or_derive_config(&MmapFs, path, &hnsw_config, &vector_storage)`：先试读 `HnswGraphConfig` 文件，缺文件就从向量数量与平均向量大小派生配置（把 KB 阈值的 `full_scan_threshold` 换算成向量数，`checked_div` 保护除零）。图文件本身走 `HnswGraph::open`；内联图向量会经 `check_base_vector_layout_compatibility` 校验布局。稀疏向量走 `open_sparse_vector_data`，`open_or_create_sparse_vector_index` 在加载模式下同样以 `LoadExisting` 语义打开。

### 第九步：检查取消旗标，最后一次性构造

`open_dense_vector_data` 与 `open_sparse_vector_data` 在收尾都调 `check_process_stopped(stopped)`。这意味着一个被取消的加载会在组件打开过程中提前返回，而不是继续把一个用户已经不要的段装配完。所有组件都就绪后，`create_segment` 才写 `Ok(Segment { uuid, initial_version, version, persisted_version, is_alive_flush_lock, segment_path, version_tracker, id_tracker, vector_data, segment_type, appendable_flag, ..., payload_index, payload_storage, segment_config, error_status: None, pending_changes_logs: Default::default() })`。字段 `error_status: None` 是「这个段没有已知错误状态」的初始声明——它之所以可信，正是因为走到这里时所有打开步骤都成功了。

### 第十步：加载完成后的可查询态

`load_segment` 拿到 `Segment` 后直接 `Ok(segment)`，没有额外的「二次校验」阶段。段是否可查询由 holder 决定：它把段以 `LockedSegment::Original` 加入，读视图 `with_view` 借出各组件组成 `SegmentReadView`。加载期的原子性保证让读视图不必检查「组件是否齐全」——这是把复杂度从每次查询挪到一次加载的取舍。

## 一次操作里数据怎么变

拿一个正常段（版本 5、两个稠密向量一个 Plain 一个 HNSW、id tracker 为 immutable 格式）走一次加载，只看六个量：目录状态、版本、配置来源、已打开组件数、取消旗标、对外可见对象。

| 步 | 动作 | 目录/版本 | 配置来源 | 已打开组件 | 对外可见对象 |
|---|---|---|---|---|---|
| 0 | 磁盘上有段目录 | 版本 5 | `segment.json` | 0 | 无 |
| 1 | `normalize_segment_dir` | 版本 5，UUID 合法 | — | 0 | 无 |
| 2 | `load_segment` 读版本 | 5 == current | — | 0 | 无 |
| 3 | `load_state` | 5 | 配置已解析 | 0 | 无 |
| 4 | 校验向量名、开 payload 存储 | 5 | 配置 | 1 | 无 |
| 5 | 探测并打开 id tracker | 5，格式 Immutable | 配置 + 文件存在性 | 2 | 无 |
| 6 | 开两个向量存储 | 5 | 配置 dim/type | 4 | 无 |
| 7 | 开 payload 索引 | 5 | 配置 | 5 | 无 |
| 8 | 补点、量化、开两个向量索引 | 5，图布局匹配 | 配置 + 图文件 | 7 | 无 |
| 9 | `check_process_stopped` → `Ok(Segment)` | 5 | — | 全部 | 完整段 |

第 4–8 步里组件逐个增多，但对外始终「无段」：这些句柄都活在 `create_segment` 的栈帧里。若第 8 步图布局检查失败，前 7 份句柄随 `Err` 返回被析构，holder 拿不到任何对象——这就是「不返回半装配段」的具体表现。

### 三种失败分别停在哪

| 失败情形 | 停在哪一步 | 结果 |
|---|---|---|
| 版本文件缺失且 `ignore_missing_version=false` | `load_segment` 版本读取 | 报 "Segment version file not found"，目录若经 normalize 已被删 |
| 存储版本高于当前程序 | `load_segment` 版本比较 | 报 "Please upgrade the application"，不做降级尝试 |
| 图内联向量布局不符 | `HNSWIndex::open` / `check_base_vector_layout_compatibility` | 报 "Inline graph vector layout mismatch"，先前打开的组件全部丢弃 |
| 稀疏索引 datatype 与配置不符（快照恢复） | `validate_compressed_index` | 报 validation_error，删索引目录待重建；只读段随后加载失败 |

前两条是「不可协商的硬错误」：版本代表格式契约，猜错就会误读字节。第三条是加载期真正按「维度/布局不符」拒绝的路径。第四条属于恢复侧前置校验，它选择「删掉索引让加载重建」而不是「带错索引继续跑」——同样是拒绝静默降级，但把代价落在重建而不是停机。

### 与建段路径的对称关系

`build_segment` 用同一套 `create_segment`，只是 `load_mode` 传 `CreateIfMissing`，并在 `save_current_state()` 之后、最后一步才 `SegmentVersion::save`。返回给调用方的 `NewSegmentToken` 用 `#[must_use]` 要求「注册进清单或显式 drop」。加载侧 `normalize_segment_dir` 删除无版本目录，建段侧版本文件最后保存——两边合起来构成一条提交协议：版本文件出现 = 段可用；版本文件缺失 = 段不算数。f17 里优化器 `finish_optimization` 在换段前 `SegmentVersion::save` 的原因也在这里：换段那一刻起新段必须已经"算数"，否则重启会被清掉。

## 关键取舍

### 取舍一：逐份打开 + 最后构造，而不是先建空对象再填

Rust 的 `?` 让逐份打开天然原子：错误一出现，栈上局部句柄自动释放，`Segment` 对象从未存在过。代价是组件必须在局部变量里绕一圈、依赖顺序要人工排对（payload 索引要等三个句柄，向量索引要等量化与 payload 索引）。换来的是调用方不需要防御"半可用段"，查询路径也无需每次检查字段齐全。

### 取舍二：版本过新直接拒绝，而不是尝试兼容

「存储版本高于程序就要求升级」牺牲了新版本数据被老程序读取的可能性，但避免了老程序按旧格式解释新字节造成的数据损坏。配套的是 `ignore_missing_version` 这种极窄的例外，只给本进程内 `ready: false` 的自建段。用「拒绝未知」换掉「猜测兼容」，是存储层最稳的默认选择。

### 取舍三：不一致分级处理——硬拒绝、补齐、重建

路径穿越、版本越界、图布局不符一律拒绝；点数与向量数不等则补齐删除位、图配置缺文件则派生、稀疏索引版本不同则重建。分级让加载器既不过度敏感（把可恢复的旧格式当灾难），也不过度宽容（把会误读字节的状态放过去）。代价是行为不统一，排障时必须先判断属于哪一类。

### 取舍四：从文件存在性探测 id tracker 格式

不把格式写进配置、而用 `i2e`/`mappings` 文件是否存在来判定，好处是旧段无需格式标记也能加载。代价是 `from_presence` 里有一串优先级规则，且「两个文件都没有」只能回落到 Mutable——这是有意选择的默认值，因为新段就是 Mutable。`MutableIdTracker::open` 再把"有版本没映射"标成错误场景，形成对默认值的兜底。

### 取舍五：快照恢复校验与加载分开

`validate_restored_segment` 不塞进 `load_segment`，因为只有来自不可信快照的段需要"先验 posting list 再加载"。本地自己写出的段不需要这层开销。代价是恢复流程多一个阶段、要记得调用；收益是常规启动路径不为不可信输入付费。

## 边界与常见误解

**误解一：以为 `load_segment` 接收一份 manifest 清单并按它点名打开文件。** 不接收。它按段目录内的版本文件与 `segment.json` 配置装配，文件路径由固定函数推导。快照恢复场景的 `SegmentManifest` 是另一层，决定解包后哪些文件存在。

**误解二：以为加载时会返回「部分可用」的段。** 不会。`Segment` 只在 `create_segment` 最后一次性构造，任一 `?` 提前返回都会丢弃此前打开的全部局部句柄。调用方拿到的要么是完整段，要么是错误。

**误解三：以为缺版本文件总可以用 `ignore_missing_version=true` 放过。** 不行。源码限定它只用于本进程刚以 `ready: false` 建好、尚未写版本文件的段；生产加载传 `false`，缺文件即报错，且 `normalize_segment_dir` 会先把这种目录删掉。

**误解四：以为向量维度不符一定在加载期报错。** 不一定。加载时按配置里的 `dim` 解释向量文件字节长度，显式硬错误主要出现在写入路径（`WrongVectorDimension`）与内联图布局检查（`check_base_vector_layout_compatibility`）。`prefill_vector_storage` 发现点数与向量数不一致时是补齐而非报错。

**误解五：以为配置里声明 HNSW 但图文件缺失会静默退化成精确扫描。** 不会。`HNSWIndex::open` 打开图文件失败会返回错误；只有 HNSW **配置**文件缺失才会从向量存储派生配置，那不等于图文件缺失。Plain 与 HNSW 的分派严格由配置决定。

**误解六：以为稀疏索引校验失败会让段加载失败。** 在可写段上不一定。`validate_sparse_vector_index` 失败时删掉索引目录，让加载阶段重建；只有无法重建的只读段才会因此加载失败。datatype 与配置不符则是明确的 validation_error。

**误解七：以为目录名不重要，只要里面有段文件就能加载。** 重要。`normalize_segment_dir` 会把非法 UUID 目录改名、把 `.deleted` 后缀目录删除，加载器拿到的是规范化后的路径与 UUID。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/segment_constructor/segment_constructor_base/segment.rs` | `load_segment` | 加载入口：版本判断、迁移、状态读取 |
| `lib/segment/src/segment_constructor/segment_constructor_base/segment.rs` | `normalize_segment_dir` | 清残留、验版本文件、规范 UUID 目录名 |
| `lib/segment/src/segment_constructor/segment_constructor_base/segment.rs` | `NewSegmentToken` | 建段后必须注册清单的 must_use 令牌 |
| `lib/segment/src/segment_constructor/segment_constructor_base/create_segment.rs` | `create_segment` | 按依赖顺序逐份打开组件、最后一次性构造 |
| `lib/segment/src/segment_constructor/segment_constructor_base/create_segment.rs` | `prefill_vector_storage` | 点数与向量数不等时补删除位 |
| `lib/segment/src/id_tracker/format_detection.rs` | `IdTrackerFormat` / `detect_local` | 按文件存在性探测 Mutable/Immutable/Disk |
| `lib/segment/src/index/hnsw_index/hnsw.rs` | `HNSWIndex` / `load_or_derive_config` | 图索引打开、配置缺文件时派生 |
| `lib/segment/src/index/hnsw_index/graph.rs` | `check_base_vector_layout_compatibility` | 内联图向量布局不符时硬错误 |
| `lib/segment/src/segment/snapshot_validation.rs` | `validate_restored_segment` | 快照恢复侧的稀疏索引前置校验 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`load_segment`、`create_segment`、`IdTrackerFormat`、图布局校验的全部出处。
- [Qdrant 存储概念文档](https://qdrant.tech/documentation/concepts/storage/)：段、向量存储与索引文件的组织方式。
- [Qdrant 快照与恢复文档](https://qdrant.tech/documentation/concepts/snapshots/)：恢复时段校验与重建的背景。
- [Rust `?` 运算符与错误传播](https://doc.rust-lang.org/book/ch09-02-recoverable-errors-with-result.html)：逐份打开为何天然原子。

## 与主核 / AI 的关系

主核（`engine/db/`）的页面加载同样要处理「磁盘上什么都可能发生」，这一页有五条可迁移的经验。

1. **提交标记最后写，加载前先验提交标记。** qdrant 的版本文件最后保存、缺版本即删目录。给 agent 设计持久化状态写入时，要明确一个"提交点"，并让恢复路径以它为准，而不是扫描到文件就当有效。

2. **复杂对象的装配要保证"完整或不存在"。** 逐份打开 + 最后一次性构造，把原子性交给语言机制。凡是恢复流程会产出多字段对象，都应避免"先建空壳再逐字段填"，否则每个读取点都要防御半成品。

3. **未知版本要拒绝，不要猜。** 存储版本高于程序就要求升级，是最便宜的数据保护。给 agent 的解析器设计兼容策略时，未知版本应默认停机，而不是「尽量按旧格式读」。

4. **不一致要分级：硬错误、补齐、重建。** 路径穿越和版本越界停机；点数差异补齐；稀疏索引版本差异重建。把恢复策略写成明确表格，比"统一报错"或"统一容错"都更接近真实系统需求。

5. **不可信输入单独设一道校验阶段。** 快照恢复段的稀疏索引校验独立于常规加载，让常规启动不为不可信输入付费。给 agent 设计导入通道时，外来数据的校验应作为前置关卡，而不是混进正常读取路径。
