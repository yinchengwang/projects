---
project: qdrant
feature: segment-construction
title: 段构造与新建：build_simple_segment 一次建齐空段文件组
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/segment_constructor/simple_segment_constructor.rs
    symbols: [build_simple_segment, build_simple_segment_with_payload_storage, build_segment_with_two_named_vecs, VECTOR1_NAME, VECTOR2_NAME]
  - path: lib/segment/src/segment_constructor/segment_constructor_base/segment.rs
    symbols: [build_segment, load_segment, normalize_segment_dir, NewSegmentToken, SegmentVersion]
  - path: lib/segment/src/segment_constructor/segment_constructor_base/create_segment.rs
    symbols: [create_segment, open_dense_vector_data, prefill_vector_storage, open_sparse_vector_data]
  - path: lib/segment/src/segment_constructor/segment_constructor_base/paths.rs
    symbols: [PAYLOAD_INDEX_PATH, VECTOR_STORAGE_PATH, VECTOR_INDEX_PATH, get_vector_storage_path, get_vector_index_path, get_payload_index_path, check_vector_name_path]
  - path: lib/segment/src/segment_constructor/segment_constructor_base/id_tracker.rs
    symbols: [create_segment_id_tracker, create_mutable_id_tracker]
  - path: lib/segment/src/types.rs
    symbols: [SegmentConfig, Indexes, VectorDataConfig, SegmentType]
---

# 段构造与新建：build_simple_segment 一次建齐空段文件组

## 先讲个场景

你刚建好一个 Collection，往里写第一批点。分片层发现手上没有可追加段，于是要凭空造一个出来。这个动作看起来只是「建个目录」，但目录建好之后必须立刻能被写入与查询：向量文件要能追加行，id_tracker 要能接受外部 id 到内部行号的映射，payload 存储与 payload 索引要能收字段，向量索引要有一个即使还没建图也能走的路径。任何一个组件晚一步出现，第一批写入就会暴露「半截段」。

qdrant 的答案是 `build_simple_segment`：它按一个最小的 `SegmentConfig` 调 `build_segment`，后者建 UUID 目录、调 `create_segment` 把各组件按固定顺序装配起来，最后写 `segment.json` 与版本文件。段目录一出生，文件组就是完整的；对外它已经是一个可追加的段，只是里面一个点都没有。

这里有三个容易看错的点。第一，`build_simple_segment` 只负责「造配置」，真正的目录与文件在 `build_segment` 和 `create_segment` 里；把三层混成一层，就会误以为它只创建了几个空文件。第二，新建走 `IndexLoadMode::CreateIfMissing`，重启加载走 `IndexLoadMode::LoadExisting`，两条路共用同一个装配函数 `create_segment`，差别在版本文件与已有数据。第三，建段返回的 `NewSegmentToken` 带着 `#[must_use]`，它逼调用方把新段登记进段清单——不登记，段就白建了。这一页就把从 `build_simple_segment` 到版本文件落盘的整条链路拆开。

## 一句话职责

`build_simple_segment` 用一份只含默认命名向量、Plain 索引、无量化、无稀疏向量的 `SegmentConfig` 建一个空段；`build_segment` 生成 UUID 目录并把装配交给 `create_segment`，后者按 payload 存储 → id_tracker → 向量存储 → payload 索引 → 向量索引的顺序建齐文件组，收尾写 `segment.json` 与版本文件，返回段与必须登记的 `NewSegmentToken`。

## 机制是什么

### 三层分工：配置、目录、装配

建段这件事被切成三层，各有明确边界。`build_simple_segment` 在 `simple_segment_constructor.rs` 里，只做一件事：拼出 `SegmentConfig`。它给默认向量名 `DEFAULT_VECTOR_NAME` 配一份 `VectorDataConfig`，`size` 取传入的 `dim`、`distance` 取传入的距离、`storage_type` 取 `VectorStorageType::default()`、`index` 固定为 `Indexes::Plain {}`，量化、多向量配置与 `datatype` 全为 `None`；稀疏向量表留空，payload 存储类型与 `id_tracker_memory` 都取默认值。然后它调 `build_segment(path, &config, None, true)`，把 `ready` 写成 `true`，并把返回的 `(segment, _token)` 里的段摘出来。

`build_segment` 在 `segment_constructor_base/segment.rs` 里，管的是目录与生命周期：生成 `Uuid::new_v4()` 当段标识、用 UUID 字符串作为目录名、`fs::create_dir_all` 建目录，再调 `create_segment`。`create_segment` 才是真正碰文件的那一层，它把组件一个个打开或创建，最后组装成 `Segment`。三层分开的好处是：测试夹具可以调 `build_segment_with_two_named_vecs` 换一份配置，而不用重写装配逻辑；优化器可以调带 `deferred_internal_id` 与 `ready: false` 的版本建一个「暂不可见」的段，也不用碰配置拼装。

<figure class="wiki-viz" data-viz="qdrant-segment-build-file-steps" data-kind="step-machine" data-title="空段从建目录到建齐各组件的创建推进过程"></figure>

### `create_segment` 是新建与加载的公共装配器

`create_segment` 的注释写得很清楚：它被 `load_segment`（`IndexLoadMode::LoadExisting`）与 `build_segment`（`IndexLoadMode::CreateIfMissing`）共用。也就是说，「建新段」与「打开已有段」不是两套代码，只是同一个装配器的两个模式。装配器接收 `initial_version`、`version`、`segment_path`、`uuid`、`deferred_internal_id`、`config`、`stopped`、`load_mode` 八个参数，逐项打开组件，最后按 `config.is_any_vector_indexed()` 决定 `segment_type` 是 `Indexed` 还是 `Plain`。

共用装配器带来一条重要不变式：新段和老段的文件布局完全一致。否则重启后同一组文件没法用同一份代码打开。这也是为什么 `build_simple_segment` 宁可把索引设成 `Indexes::Plain {}` 也不设 HNSW——Plain 索引不需要图文件，空段一出生就没有图；等写入攒够、优化器建好图，才会换成一个带图文件的只读段。

### `NewSegmentToken` 是一道编译期提醒

`build_segment` 返回的不只是段，还有一个 `NewSegmentToken`。它带 `#[must_use = "a newly built segment must be registered in the segment manifest, or explicitly dropped"]`：调用方要么把段的 UUID 登记进段清单，要么显式写 `let _ = token` 表示这个段不进清单（加载、测试、临时段）。token 里只装 UUID，通过 `id()` 取出；源码注释特意说明它故意没有 `Drop` 炸弹——强制手段只是 lint，不是运行时 panic。这道设计把「建了段却忘了登记」从运行期漏数据提前成编译期告警，但也不至于在测试里制造无法绕过的副作用。

### 版本文件是「这段建好了」的判据

`build_segment` 收尾先调 `segment.save_current_state()` 写 `segment.json`，再在 `ready` 为真时调 `SegmentVersion::save(&segment_path)` 写版本文件。源码注释写得很直白：版本文件是最后写的，因为启动加载时用它判断段是否建完整；没写版本文件的段会被跳过。反过来，`ready: false` 让段处于「本进程可用、重启后被跳过」的中间态，等调用方手动补写版本才算真正就绪。这与 `normalize_segment_dir` 的清洗规则正好对上：目录里没有合法版本文件的，会被当成崩溃残留删掉。

## 数据结构长什么样

### `SegmentConfig` 的四个字段

`SegmentConfig` 只有四个字段：`vector_data` 是向量名到 `VectorDataConfig` 的映射，`sparse_vector_data` 是稀疏向量配置映射，`payload_storage_type` 决定 payload 存储形态，`id_tracker_memory` 决定非可追加段的 id_tracker 内存放置。`is_appendable()` 会遍历所有稠密与稀疏向量配置，只有全部可追加时才返回真——这就是 `create_segment` 里 `appendable_flag` 的来源。`is_any_vector_indexed()` 则看任一向量配置的 `index` 是不是 `Indexes::Hnsw`，决定段的 `segment_type`。

`build_simple_segment` 造出来的配置里，`vector_data` 只有一项，`index` 是 `Indexes::Plain {}`，所以 `is_any_vector_indexed()` 为假，段类型是 `Plain`；所有向量配置可追加，所以 `appendable_flag` 为真。这两个结论贯穿后面所有写入与查询路径。

### 路径常量与命名规则

`segment_constructor_base/paths.rs` 定义三个路径前缀：`VECTOR_STORAGE_PATH` 是 `vector_storage`，`VECTOR_INDEX_PATH` 是 `vector_index`，`PAYLOAD_INDEX_PATH` 是 `payload_index`。`get_vector_name_with_prefix` 把前缀与向量名拼起来：默认向量名（空串）直接用前缀本身，命名向量则拼成 `vector_storage-<名字>` 与 `vector_index-<名字>`。`get_vector_storage_path`、`get_vector_index_path`、`get_payload_index_path` 负责把前缀接到段目录下。

`check_vector_name_path` 在每个向量名进入装配前跑一遍：它拒绝 `ParentDir`、`RootDir` 与 `Prefix` 成分，允许普通成分与当前目录——后者是为了兼容早期接受过 `a/b` 这类名字的段。向量名可能来自不受信任的快照、`segment.json` 或 WAL，所以这一步是路径穿越防护，不是命名美化。

<figure class="wiki-viz" data-viz="qdrant-segment-build-file-group" data-kind="struct-layout" data-title="段目录文件组清单与各自职责：向量存储、向量索引、payload 与映射分开落盘"></figure>

### 三种 id_tracker 形态

`create_segment_id_tracker` 按 `IdTrackerFormat::detect_local(segment_path, appendable_flag)` 探测到的格式分三路：`Mutable` 交给 `create_mutable_id_tracker`，内部调 `MutableIdTracker::open`；`Immutable` 用 `ImmutableIdTracker::open`；`Disk` 用 `DiskIdTracker::open` 并带一个从 `id_tracker_memory_placement()` 换算出的 `Populate`。可追加段只可能是 `Mutable` 形态；只读段才可能用不可变或磁盘形态。`deferred_internal_id` 在装配前先被 `appendable_flag` 过滤一遍——源码注释写明延迟段特性只限可追加段。

### `SegmentType` 的两档与版本字段

`create_segment` 装配的最后一步按 `config.is_any_vector_indexed()` 给 `segment_type` 赋值：任一向量配置（稠密或稀疏）的索引是 `Indexes::Hnsw` 就取 `Indexed`，否则取 `Plain`。新段因为 `build_simple_segment` 明确选了 `Indexes::Plain {}`，一定是 `Plain`。这个字段不是运行时扫文件得出的，而是从配置推导——所以同一份 `segment.json` 加载到哪台机器上，段类型判定都一样。

段与版本有关的字段有三个，容易混：`initial_version` 与 `version` 来自装配参数（新段都是 `None`），`persisted_version` 是一个 `Arc<Mutex<Option<SeqNumberType>>>`，记录已经落到盘的版本。`build_segment` 把前两个都传 `None`；`load_segment` 则从 `Segment::load_state` 读出来再传进去。三者分开的意义在 flush 路径上才显现：内存里的 `version` 可以先走，`persisted_version` 要等组件全部 flush 完才更新。新段建好时三者都是空，第一次写入才把它们推起来。

### `Segment` 结构体持有哪些字段

装配成功返回的 `Segment` 除上面几个版本字段外，还持有：`is_alive_flush_lock`（flush 期间的存活锁）、`segment_path`、`version_tracker`、`id_tracker`、`vector_data`、`appendable_flag`、`append_only_mutations`（来自 feature flag）、`payload_index`、`payload_storage`、`segment_config`、`error_status` 与 `pending_changes_logs`。其中 `vector_data` 是向量名到 `VectorData` 的映射，每个 `VectorData` 又装 `vector_index`、`vector_storage`、`quantized_vectors` 三件套——这正是 `create_segment` 逐向量装配的产物。新段的这些字段都在位，只是存储里还没有行、索引里还没有图，所以「结构完整」与「有数据」是两件事。

## 怎么实现的

### 第一步：`build_simple_segment` 只拼配置

它把一个 `HashMap::from([...])` 塞进 `SegmentConfig.vector_data`，键是 `DEFAULT_VECTOR_NAME.to_owned()`，值是那份 `VectorDataConfig`。注意 `build_segment` 的 `deferred_internal_id` 参数传的是 `None`，`ready` 传的是 `true`。前者意味着新段没有延迟可见水位线，写入即可见；后者意味着版本文件会立刻落盘。`build_simple_segment_with_payload_storage` 与它几乎逐字相同，只把 `payload_storage_type` 换成调用方给的值。`build_segment_with_two_named_vecs` 则插两个向量名 `VECTOR1_NAME`、`VECTOR2_NAME`，各自有独立 `dim`，用来测多路向量共存。

### 第二步：`build_segment` 建目录、发 token

`build_segment` 先 `Uuid::new_v4()`，用 `NewSegmentToken::new(uuid)` 造出必须消费的 token，再把 `segments_path.join(uuid.to_string())` 当段目录。`stopped` 是一个新建的 `AtomicBool::new(false)`——建段过程不允许中途取消。目录用 `fs::create_dir_all` 建好后，立刻调 `create_segment(None, None, ...)`：`initial_version` 与 `version` 都是 `None`，因为新段还没有任何操作号。装配完成后 `save_current_state()` 写 `segment.json`，`ready` 为真时再写版本文件，最后返回 `(segment, token)`。

### 第三步：`normalize_segment_dir` 先清洗目录

这是加载路径的开场，但它解释了新建路径为什么要写版本文件。函数按顺序做三件事：目录扩展名是 `deleted` 的，直接 `safe_delete_with_suffix` 删掉（这是「先改名再删除」遗留的残骸）；`SegmentVersion::load_universal` 取不到版本号的，也当崩溃残留删掉；目录名不是合法 UUID 的，`Uuid::new_v4()` 造一个新名字、用 `rename_while_held` 改名并 `sync_parent_dir` 刷父目录。清洗返回 `Option<(PathBuf, Uuid)>`，返回 `None` 表示目录已被删除，调用方不能继续加载。

### 第四步：`load_segment` 的版本迁移分支

`load_segment` 读到 `stored_version` 后与 `SegmentVersion::current()` 比：相等就跳过；比当前版本新就直接报错，提示升级应用；`major == 0 && minor < 3` 判定为不兼容直接拒；`0.3` 走 `load_segment_state_v3`、`0.4` 与 `0.5` 走 `load_segment_state_v5`，迁移后 `Segment::save_state` 再 `SegmentVersion::save`。读不到版本文件且 `ignore_missing_version` 为假时直接报错，为真时才允许继续——这个开关只给「本进程刚用 `ready: false` 建好、版本文件故意没写」的段用。迁移完成后才调 `Segment::load_state` 与 `create_segment(..., IndexLoadMode::LoadExisting)`。

### 第五步：`create_segment` 的装配顺序

装配顺序是固定的：先对所有向量名跑 `check_vector_name_path`；再 `create_payload_storage`；算出 `appendable_flag` 并过滤 `deferred_internal_id`；探测 `IdTrackerFormat` 并由 `create_segment_id_tracker` 建映射表；接着遍历稠密向量配置调 `open_vector_storage`、遍历稀疏配置调 `create_sparse_vector_storage`；然后 `StructPayloadIndex::open` 把 payload 存储、id_tracker、向量存储三者接起来，`StorageType::from_appendable(appendable_flag)` 让可追加段与只读段用不同索引形态；最后逐向量调 `open_dense_vector_data` / `open_sparse_vector_data`，组装 `vector_data` 映射。

### 第六步：`prefill_vector_storage` 补齐行数

`open_dense_vector_data` 在打开量化与向量索引之前先跑 `prefill_vector_storage`：它比较 `id_tracker.borrow().total_point_count()` 与 `vector_storage.borrow().total_vector_count()`，不等就打一条 debug 日志并调 `prefill_deleted_entries(point_count)`。这个补偿针对的是「给已有段新增命名向量」的场景——新加的向量存储是空的，而 id_tracker 里已经有点，不补齐就会行号对不上。新段里两者都是零，这一步是空操作，但它解释了为什么装配器不信任配置文件里的行数。

### 第七步：量化与索引按配置挂载

`open_dense_vector_data` 里，只有 `config.quantization_config(vector_name)` 返回 `Some` 时才调 `QuantizedVectors::load`；否则量化槽位是 `None`。随后 `open_vector_index` 接收一个 `VectorIndexOpenArgs`，里面同时带着 id_tracker、向量存储、payload 索引与量化向量的引用——图索引的过滤搜索要靠这四者协作。稀疏向量永不量化，`open_sparse_vector_data` 直接把 `quantized_vectors` 设成 `sp(None)`。

### 第八步：收尾写状态与版本

装配出的 `Segment` 带着 `initial_version`、`version`、`persisted_version`、`id_tracker`、`vector_data`、`segment_type`、`appendable_flag`、`payload_index`、`payload_storage`、`segment_config` 等字段。`build_segment` 随后写 `segment.json` 与版本文件；这一步之后段才算对外可用。把版本文件放到最后是有意的：如果写状态成功但写版本前崩溃，`normalize_segment_dir` 会把这个目录当残留删掉，不会留下一个「看起来存在但没建完」的段被加载。

<figure class="wiki-viz" data-viz="qdrant-segment-build-reuse-fork" data-kind="flow-chart" data-title="已有段目录存在时走加载与迁移、不存在时走新建的分叉"></figure>

## 一次操作里数据怎么变

看一次 `build_simple_segment(path, 4, Distance::Dot)` 从调用到可用的全过程：

| 步 | 动作 | 目录与文件状态 | 段类型 |
|---|---|---|---|
| 0 | 调用方给出段父目录 | 父目录存在，目标 UUID 目录还不存在 | — |
| 1 | `build_simple_segment` 拼配置 | 尚无文件；配置里只有默认向量，Plain 索引 | — |
| 2 | `build_segment` 造 UUID 与 token | 仍无文件；`NewSegmentToken` 已生成 | — |
| 3 | `fs::create_dir_all` | 空目录出现 | — |
| 4 | `create_segment` 建 payload 存储 | `payload_storage` 文件出现 | — |
| 5 | 建 id_tracker | 映射与版本文件出现，`Mutable` 形态 | — |
| 6 | 开向量存储 | `vector_storage` 文件出现，行数 0 | — |
| 7 | 开 payload 索引与向量索引 | `payload_index`、`vector_index` 出现，无图文件 | — |
| 8 | 写 `segment.json` | 配置与版本信息落盘 | — |
| 9 | 写版本文件（ready 为真） | 段可被重启加载 | `Plain` |

第 4 到第 7 步的顺序不能换：payload 索引的 `StructPayloadIndex::open` 要拿到 payload 存储、id_tracker 与向量存储三者的引用，所以它们必须先存在；向量索引的 `VectorIndexOpenArgs` 又要带上 payload 索引，所以它最后开。这不是代码风格，而是依赖方向。

再看一次重启：段目录已经存在，`normalize_segment_dir` 先删 `deleted` 残骸与无版本目录、必要时改名；`load_segment` 读版本、按需迁移，然后 `create_segment(..., LoadExisting)` 用同一套装配器把文件重新打开。此时 `create_segment` 与新建路径的唯一差别是 `initial_version` / `version` 来自 `Segment::load_state` 而不是 `None`，以及各 `open_*` 函数走「打开已有」而非「创建缺失」。**同一份文件组、同一套装配代码，这是段能被反复开关的物理基础。** 值得注意的是版本字段的差异：新建路径里 `initial_version` 与 `version` 都是 `None`，`persisted_version` 也是空；加载路径里三者都从 `segment.json` 与版本文件恢复。装配器不在乎这个差异，它只按配置打开组件——版本号是段自己带的元数据，不参与「文件怎么摆」的决策。把元数据与物理布局解耦，才让新建与加载能共用一份代码。

为了看清创建期的成本落在哪，把上面各步按「是否碰磁盘」再分一次：第 1 步建目录、第 8、9 步写状态与版本，是三次真正的目录级写入；中间第 4 到第 7 步虽然创建了文件，但都是空文件或空索引结构，写进去的字节很少。也就是说，建段的磁盘开销主要花在目录与元数据上，而不是数据本身。这解释了为什么优化器可以频繁建新段：新段的创建成本低，真正贵的是后续把活点搬进去并重打分那一步。

## 关键取舍

### 取舍一：固定文件组 vs 按需懒建

新段一次性建齐 payload、映射、向量存储与索引，代价是空段也占几个文件和一次目录遍历。收益是写入路径永远不用判断「这个组件建了没」，第一次 `upsert_point` 就能直接写。对一个以段为单位追加的系统，这个取舍很自然：段的创建频率远低于写入频率，把分支成本挪到创建期是划算的。

### 取舍二：`#[must_use]` token vs `Drop` 炸弹

把「登记段清单」的责任交给返回值上的 lint，而不是 `Drop` 里执行动作。好处是测试、加载、临时段可以显式 `let _ = token` 绕过，不需要为了迁就运行时钩子而造假清单；坏处是它只是编译期提醒，用 `_` 故意丢弃仍然能通过。源码注释明确写了「故意没有 Drop 炸弹」——这是把正确性寄托在调用方纪律上的选择。

### 取舍三：Plain 起步 vs 直接建 HNSW

新段用 `Indexes::Plain {}` 起步，写入先走精确扫描；等数据量攒够，优化器另建带 HNSW 的只读段换上去。好处是小段不付建图成本，写入路径不会被图结构调整拖慢；代价是同一批点在优化前后走两条搜索路径。把图当成「段的另一种形态」而不是「段里的可变结构」，是后面 live reload 与代理段机制的前提。

### 取舍四：版本文件最后写

最后写版本文件让「有版本文件」成为段完整的判据，启动清洗可以放心删掉没有版本文件的目录。代价是建段过程中 crashed 的目录会被整段丢弃——即便文件其实已经写好了。用一次重建换一个干净的加载不变量，这是有意的选择。

## 边界与常见误解

**误解一：以为 `build_simple_segment` 会建 HNSW 图。** 它的 `index` 字段写死是 `Indexes::Plain {}`，新段没有图文件，段类型是 `Plain`。

**误解二：以为 `build_simple_segment` 直接创建文件。** 它只拼 `SegmentConfig`；目录由 `build_segment` 建，组件由 `create_segment` 开或建。三层职责不同。

**误解三：以为新建和加载是两套装配代码。** 两者都进 `create_segment`，只差 `load_mode`（`CreateIfMissing` / `LoadExisting`）与版本号来源。

**误解四：以为 `NewSegmentToken` 会在丢弃时自动登记清单。** 它只带 UUID，`#[must_use]` 是编译期告警，没有 `Drop` 逻辑；显式 `let _ = token` 就能绕过。

**误解五：以为 `ready: false` 的段会立刻被重启加载。** 恰恰相反，`build_segment` 在 `ready` 为假时不写版本文件，启动清洗会把这种目录当残留删掉；调用方必须手动补写版本才能让它持久。

**误解六：以为 `deferred_internal_id` 能用在任何段上。** `create_segment` 里先按 `appendable_flag` 过滤，非可追加段拿不到这个水位线。

**误解七：以为 `check_vector_name_path` 是在拒绝所有带斜杠的名字。** 它只拒绝 `ParentDir`、`RootDir` 与 `Prefix`，普通成分与 `CurDir` 仍允许，这是为了兼容早期已接受的名字。

**误解八：以为 `prefill_vector_storage` 是新段专属步骤。** 它针对的是「给已有段新增命名向量」导致点数与行数不等；新段里两个计数都是零，走的是空操作分支。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/segment_constructor/simple_segment_constructor.rs` | `build_simple_segment` | 拼最小 `SegmentConfig` 并调 `build_segment` |
| `lib/segment/src/segment_constructor/segment_constructor_base/segment.rs` | `build_segment` | 建 UUID 目录、发 `NewSegmentToken`、写状态与版本 |
| `lib/segment/src/segment_constructor/segment_constructor_base/segment.rs` | `normalize_segment_dir` | 加载前删残留与规范化目录名 |
| `lib/segment/src/segment_constructor/segment_constructor_base/segment.rs` | `load_segment` | 读版本、迁移、进入公共装配器 |
| `lib/segment/src/segment_constructor/segment_constructor_base/create_segment.rs` | `create_segment` | 新建与加载共用的组件装配顺序 |
| `lib/segment/src/segment_constructor/segment_constructor_base/create_segment.rs` | `prefill_vector_storage` | 点数与行数不等时补空行 |
| `lib/segment/src/segment_constructor/segment_constructor_base/paths.rs` | `get_vector_storage_path` | 三段路径前缀与向量名拼装 |
| `lib/segment/src/segment_constructor/segment_constructor_base/id_tracker.rs` | `create_segment_id_tracker` | 三种 id_tracker 形态的分派 |
| `lib/segment/src/types.rs` | `SegmentConfig` / `Indexes` | 配置四字段与 Plain/Hnsw 两档索引 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/segment/src/segment_constructor/` 下给出配置拼装、目录管理与组件装配三层实现。
- [Qdrant 文档：Architecture](https://qdrant.tech/documentation/concepts/architecture/)：集合、分片与段的层级关系，以及段作为存储最小单位的定位。
- [Rust `#[must_use]` 属性文档](https://doc.rust-lang.org/reference/attributes/types.html)：编译期提醒返回值必须被使用的语义。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）建表时由 DDL 一次声明完整 schema，Qdrant 建段则是「配置先行、组件按依赖顺序装配、版本文件最后落盘」，五条工程启示如下：

1. **创建期固定结构，写入期零分支。** 空段一次建齐文件组，第一次写入不必判断组件是否存在。给 agent 设计工作目录时也应初始化完整骨架，别把懒建分支散进热路径。

2. **不可变判据要显式落盘。** 「有版本文件」等于「段建完了」，启动清洗据此删残留。agent 的持久化状态同样需要一个最后写入的就绪标记，避免加载到半成品。

3. **必须登记的返回值用 lint 提醒。** `NewSegmentToken` 用 `#[must_use]` 把「建了却没登记」变成编译期告警。agent 创建资源时也应返回带职责的句柄，而不是依赖调用方记得另做一步。

4. **同一装配器服务新建与恢复。** `create_segment` 让两种模式共享文件布局，重启不会漂移。agent 的状态恢复应复用创建路径的同一套装配代码，只换入口参数。

5. **按依赖方向排装配顺序。** payload 索引要等存储与映射，向量索引要等 payload 索引。agent 初始化多组件系统时也应显式排出顺序，而不是靠运行时重试补漏。
