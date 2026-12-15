---
project: chroma
feature: local-segment-manager
title: LocalSegmentManager 本地段管理：单机模式把段落到磁盘并自己收拾
page_type: feature
schema_version: 2
refs:
  - path: rust/segment/src/local_segment_manager.rs
    symbols: [LocalSegmentManager, LocalSegmentManagerConfig, LocalSegmentManagerError, hnsw_index_pool, live_indexes, get_hnsw_reader, get_hnsw_writer, delete_hnsw_index, cleanup_deleted_indexes, validate_persisted_checkpoint, segment_exists]
  - path: rust/segment/src/local_hnsw.rs
    symbols: [LocalHnswIndex, LocalHnswSegmentReader, LocalHnswSegmentWriter, Inner, close, mark_deleted, ensure_usable, validate_persisted_checkpoint]
  - path: rust/log/src/local_compaction_manager.rs
    symbols: [LocalCompactionManager, LocalCompactionManagerConfig, LocalCompactionMetrics]
  - path: rust/sqlite/migrations/sysdb/00011-index-cleanup.sqlite.sql
    symbols: [index_cleanup]
  - path: chromadb/segment/impl/manager/local.py
    symbols: [LocalSegmentManager, SEGMENT_TYPE_IMPLS, prepare_segments_for_new_collection, delete_segments, get_segment, hint_use_collection, _instance, callback_cache_evict]
  - path: chromadb/config.py
    symbols: [is_persistent, persist_directory, chroma_segment_cache_policy]
---

# LocalSegmentManager 本地段管理：单机模式把段落到磁盘并自己收拾

## 先讲个场景

在一台开发机上跑 `chromadb.PersistentClient(path="./chroma")`，不启 S3、不启 gRPC worker、不启对象存储网关。写入的一批向量要落到本地 HNSW 段，查询又要从同一批文件里读回来；删掉一个集合后，那些段文件也得从磁盘上清掉，否则日积月累会撑爆硬盘。问题是：谁来管这些文件的生命周期？如果让每个查询算子自己打开 natice HNSW 索引，两个并发调用就可能同时拿到同一个文件的写句柄；如果缓存了索引又不关文件描述符，几千个集合会把进程的 `RLIMIT_NOFILE` 耗尽。

Chroma 给单机模式准备的是 `LocalSegmentManager`。Rust 侧它持有三个关键状态：`hnsw_index_pool`（`Arc<dyn Cache<IndexUuid, LocalHnswIndex>>`）、`live_indexes`（按 `IndexUuid` 分区的 `AysncPartitionedMutex`，内部是 `HashMap<IndexUuid, Weak<RwLock<Inner>>>`）、`persist_root`（本地持久化根目录）。读、写、校验、删除都经过它，文件只在有界的磁盘操作里打开，靠弱引用与缓存淘汰事件协调生命周期。Python 侧同名类则管 `SegmentType` 到实现类的映射、`is_persistent` 开关与文件句柄 LRU。这一页讲这套本地管理器如何在「不需要对象存储」的前提下，仍把并发、缓存、崩溃恢复和删除授权处理得井井有条。

## 一句话职责

`LocalSegmentManager` 是本地 HNSW 段的获取、缓存、校验与删除门面：`get_hnsw_reader` / `get_hnsw_writer` 先从 `hnsw_index_pool` 取，未命中则用 `live_indexes` 分区锁串行化构造，缓存里放 `LocalHnswIndex`（内部是 `Arc<RwLock<Inner>>`）；`delete_hnsw_index` 只在 sysdb 删除已提交且 `index_cleanup` 表有授权记录时，才 `mark_deleted`、移除缓存条目并 `remove_dir_all(persist_root/segment_id)`；`cleanup_deleted_indexes` 在启动与每小时重试排队删除。Python 侧同名类用 `SEGMENT_TYPE_IMPLS` 分派 SQLite 元数据段与本地 HNSW 向量段，在 `is_persistent` 下用 LRU 管理打开的文件句柄。

## 机制是什么

### 为什么本地模式不需要对象存储

分布式模式下段文件在 S3，`BlockfileProvider` 每次读都要走存储层；单机嵌入式模式把段直接放在本地盘。Rust 侧 `LocalSegmentManagerConfig` 只有一个必填语义字段 `persist_path: Option<String>`——它一旦为 `Some`，`try_from_config` 就启动一个每 3600 秒触发的清理任务。Python 侧 `is_persistent` 为真时把 `_vector_segment_type` 从 `HNSW_LOCAL_MEMORY` 切成 `HNSW_LOCAL_PERSISTED`，并用 `persist_directory` 作为根目录。两条线都没有出现 S3 client 或远程存储配置——这是「不需要对象存储」在代码层面的直接证据。

`hnsw_index_pool` 的注释写得很清楚：它控制的是常驻索引（resident indexes），不是文件句柄。本地 HNSW 只在有界的磁盘操作期间打开文件，与缓存容量无关。这个区分是理解整个管理器的前提：淘汰一个索引条目会触发 `close()` 关掉 native FD，但缓存里放的对象本身不持有打开的文件。

### 两级缓存与弱引用

`hnsw_index_pool` 是第一级：键是 `IndexUuid`，值是 `LocalHnswIndex`。缓存通过 `from_config_with_event_listener` 构造，附带一个 mpsc channel；淘汰事件进入后台任务，任务对淘汰的 index 调 `close()`。默认配置 `default_hnsw_index_pool_cache_config()` 是 `CacheConfig::Memory(FoyerCacheConfig { capacity: 65536, .. })`——容量按「索引个数」而不是字节算，`impl Weighted for LocalHnswIndex` 的 `weight()` 恒返回 1。

`live_indexes` 是第二级：`AysncPartitionedMutex<IndexUuid, HashMap<IndexUuid, Weak<tokio::sync::RwLock<Inner>>>>`，以 parallelism 16 分区。它不拥有索引，只保存弱引用。作用有两个：其一，缓存未命中时串行化构造过程，避免两个并发调用各建一个 native writer；其二，保留刚被淘汰但仍有调用方在用的索引身份，让「重新插入」不会误关正在返回的索引。代码里多处 `live.retain(|_, index| index.strong_count() != 0)` 清掉失效弱引用。

### 删除要授权，不靠目录缺席

`delete_hnsw_index` 的第一道检查是 `segment_exists(segment_id)`——查 `SELECT EXISTS(SELECT 1 FROM segments WHERE id = ?)`；只要 sysdb 里还在，就直接返回 Ok，不动文件。第二道检查是 `SELECT EXISTS(SELECT 1 FROM index_cleanup WHERE segment_id = ?)`；没有这条授权记录也返回 Ok。只有两道都通过，才继续 `mark_deleted`（置 `Inner.deleted = true` 并 `close_fd()`）、从 `live_indexes` 移除弱引用、从 `hnsw_index_pool` 移除缓存条目、`remove_dir_all(persist_root.join(segment_id.to_string()))`、最后 `DELETE FROM index_cleanup WHERE segment_id = ?`。

`index_cleanup` 表的建表 SQL 注释把这条纪律写死了：「Record intentional deletion in the same transaction as the segment removal. Absence from the catalog alone must never authorize deleting index files.」也就是说，目录里找不到段记录**不能**作为删文件的理由——必须先有显式的清理授权行。这是防误删的关键闸门：一个尚未提交的删除、或一个回滚的事务，不会留下授权行，文件因此保留。

### 恢复：校验 checkpoint 再清日志

`validate_persisted_checkpoint(&self, segment, watermark)` 在丢弃重放记录前先验证磁盘 checkpoint。它先确认 `persist_root` 存在，再拼出 `persist_root.join(segment.to_string())`，然后看 `live_indexes` 里是否有该索引的活跃 `Inner`：若有，走 `LocalHnswIndex::validate_persisted_checkpoint`；否则 `spawn_blocking` 调模块级 `validate_checkpoint`。方法注释列出三种「不允许清理」的情况：文件缺失、结构损坏、checkpoint 需要重放。新版 checkpoint 必须覆盖 `watermark`，即使文件验证走了缓存路径。调用方（local compaction manager）负责把校验与后续清理串行化，它通过自己的消息队列做到这一点。

### Python 侧的同名类

`chromadb/segment/impl/manager/local.py` 里的 `LocalSegmentManager` 是 Python 客户端路径上的段管理器。它持有 `_instances: Dict[UUID, SegmentImplementation]`、`segment_cache: Dict[SegmentScope, SegmentCache]`、`_lock: Lock`。`get_segment(collection_id, type)` 先按 `MetadataReader` / `VectorReader` 决定 scope，查 scope 缓存拿 Segment，再在 `_lock` 里调 `_instance(segment)` 以「原子地」创建实例——源码注释明说实例必须原子创建，所以用锁保证只有一个线程构造。`_instance` 按 `SEGMENT_TYPE_IMPLS` 映射类型到类路径：`SQLITE` → `SqliteMetadataSegment`、`HNSW_LOCAL_MEMORY` → `LocalHnswSegment`、`HNSW_LOCAL_PERSISTED` → `PersistentLocalHnswSegment`。

`is_persistent` 时它还维护 `_vector_instances_file_handle_cache`，容量由 `min(_max_file_handles / PersistentLocalHnswSegment.get_file_handle_count())` 算出，逐出回调 `close_persistent_index()`。这就是 Python 侧避免撞上 OS 文件句柄上限的做法。`chroma_segment_cache_policy == "LRU"` 且 `chroma_memory_limit_bytes > 0` 时，向量段用 `SegmentLRUCache`，逐出回调 `callback_cache_evict` 会 `instance.stop()` 并删 `_instances` 条目。

<figure class="wiki-viz" data-viz="chroma-lsm-arch-layers" data-kind="arch-layers" data-title="LocalSegmentManager 所在的层次：上接编排器与客户端，下接本地 HNSW 与 SQLite"></figure>

## 数据结构长什么样

### `LocalSegmentManager` 的六个字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `hnsw_index_pool` | `Arc<dyn Cache<IndexUuid, LocalHnswIndex>>` | 常驻索引缓存，淘汰时触发 close |
| `live_indexes` | `AysncPartitionedMutex<IndexUuid, HashMap<IndexUuid, Weak<RwLock<Inner>>>>` | 16 分区的弱引用注册处，串行化构造 |
| `eviction_callback_task_handle` | `Option<Arc<JoinHandle<()>>>` | 后台任务：接收淘汰事件并 close FD |
| `cleanup_task` | `Option<Arc<CleanupTask>>` | 周期性清理任务，`Drop` 时 abort |
| `sqlite` | `SqliteDb` | 查询 segments / index_cleanup 表 |
| `persist_root` | `Option<String>` | 本地持久化根目录 |

`CleanupTask` 的 `Drop` 实现调用 `self.0.abort()`——管理器被丢弃时主动 abort 清理任务，避免后台任务持有已释放状态。任务本体是一个 `tokio::time::interval(3600s)` 的无限循环，每次 tick 先 `validate_persisted_checkpoint` 再清授权队列；周期是硬编码的 3600 秒，不暴露在配置里。

### Python 侧 `_instance` 的原子创建

Python 侧 `_instance(segment)` 是惰性工厂：若 `segment["id"]` 不在 `_instances`，按 `SEGMENT_TYPE_IMPLS` 找到类路径、`get_class` 取出类、构造实例、`start()`、登记进 `_instances`。`get_segment` 调用它时外面套了 `with self._lock`，注释写明「实例必须原子创建，所以用锁保证只有一个线程构造」。这与 Rust 侧用 `live_indexes` 分区锁串行化构造是同一类问题的两种语言解法：避免两个并发调用各建一个索引实例、各自持有文件句柄。区别是 Python 用一把全局 `threading.Lock`，Rust 用 16 个分区的异步锁——后者的并发度更高。

### 配置与错误

`LocalSegmentManagerConfig` 两个字段：`hnsw_index_pool_cache_config`（默认 Foyer 内存缓存，容量 65536）与 `persist_path: Option<String>`。前者注释强调「控制常驻索引，不是文件句柄」。`LocalSegmentManagerError` 六个变体：`Deleted`（映射 `NotFound`）、`Sqlite`（映射 `Internal`）、`Io`（`Internal`），以及三种转发自 `LocalHnswSegmentReaderError`、`CacheError`、`LocalHnswSegmentWriterError` 的错误，后者各自保留自己的 code。

### 磁盘上的分段布局

持久化根目录按 segment 分段：`persist_root.join(segment_id.to_string())` 是每个段独占的目录。删除时对这整个目录调 `remove_dir_all`，不存在（`NotFound`）视为成功。Python 侧 `_get_segment_disk_size` 同样用 `persist_directory / str(segments[0]["id"])` 取目录大小——「一个集合一个段目录」是本地模式的共同约定。

`live_indexes` 用 `with_parallelism(16, HashMap::new())` 把 `IndexUuid` 分到 16 个分区，每个分区一个异步互斥锁与一张 HashMap。这不是磁盘分段，但它是运行期状态被切成的 16 个连续槽位——不同 UUID 落到不同分区，可以并行构造；同一 UUID 必然落在同一分区，构造被串行化。

<figure class="wiki-viz" data-viz="chroma-lsm-array-segments" data-kind="array-segments" data-title="本地段的目录分段与 16 分区锁槽：一个 segment 一个目录，一个 UUID 一个分区"></figure>

### Python 侧的缓存分层

| 缓存 | 键 | 值 | 逐出回调 |
|---|---|---|---|
| `segment_cache[METADATA]` | collection_id | `BasicCache` 的 Segment | 无特殊动作 |
| `segment_cache[VECTOR]` | collection_id | `BasicCache` 或 `SegmentLRUCache` | `callback_cache_evict` |
| `_vector_instances_file_handle_cache` | collection_id | `PersistentLocalHnswSegment` | `close_persistent_index()` |
| `_instances` | segment["id"] | `SegmentImplementation` | `stop()` + 删除条目 |

四层缓存的粒度不同：scope 缓存按集合记 Segment 元数据，实例表按 segment id 记实现对象，文件句柄缓存按集合记打开文件的实体。`hint_use_collection` 会同时预热 `MetadataReader` 与 `VectorReader` 两类，并在持久化模式下 `open_persistent_index()` 后把它塞进文件句柄 LRU。

### `LocalCompactionMetrics` 的两个计数器

Rust 侧本地恢复路径专门定义了 `LocalCompactionMetrics`，持有两个 OTel 计数器：`local_log_replay_attempts`（含失败的日志重放尝试）与 `local_purge_checkpoint_inspections`（清日志前检查持久化 checkpoint 的次数）。它们通过 `LocalCompactionMetrics::new(meter)` 注册，在 `try_from_config` 里 `registry.get::<LocalCompactionMetrics>().unwrap_or_default()`——取不到时用全局 meter 造一个默认实例。这两个计数器把「恢复是不是反复重放」「清理是不是真的检查了 checkpoint」变成可观测数据：调用方在 `validate_persisted_checkpoint` 前后能看到检查次数，从而判断本地段是否满足「校验后清日志」的前提。源码注释把这两个字段称为「expensive local recovery work」的计数器——它们度量的正是这一节最贵的两步操作。

## 怎么实现的

### 读路径：三级查找

`get_hnsw_reader` 依次尝试三处：第一，`hnsw_index_pool.get(&index_uuid)` 命中就 `ensure_usable()`（检查 deleted / failed 标志）并从 index 构造 reader；第二，拿 `live_indexes.lock(&index_uuid)` 后先 `segment_exists` 确认段未被删，再重复一次 pool.get（防并发填充），若 `live_indexes` 里有可升级的弱引用就复用；第三，都没有就 `LocalHnswSegmentReader::from_segment(...)` 新建，插入弱引用与 pool 后返回。第二处重复 `pool.get` 的注释解释了原因：若等待锁期间别的调用已经填充缓存，重新插入会触发 replace 事件，其监听者会 close 正在返回的索引。

### 写路径：与读路径同构

`get_hnsw_writer` 结构与 reader 几乎对称，只是最终构造 `LocalHnswSegmentWriter::from_index` 或 `from_segment`。两者共享同一个 `LocalHnswIndex`——缓存里放的是索引而不是 reader/writer 对象，所以读写双方通过 `Arc<RwLock<Inner>>` 看到同一份状态。`ensure_usable()` 在每次复用前检查 `guard.deleted` 与 `guard.failed`：失败的 native mutation 会让所有句柄失效，这是注释里「Failed native mutations invalidate every handle」的实际含义。

### 删除路径：四道闸门

`delete_hnsw_index` 顺序是：锁分区 → `segment_exists` 为 true 则返回 → `index_cleanup` 无授权则返回 → 尝试升级弱引用并 `drop(live)` 释放分区锁 → `mark_deleted()` → 移除弱引用与 pool 条目 → 删磁盘目录 → 删授权行。`drop(live)` 的位置很关键：注释写明「已提交的 catalog 删除阻止新加载，保留弱身份供取消/重试，但要释放共享分区锁再等活跃 writer 完成持久化」。若先等 writer 再放锁，会阻塞其他 UUID（同分区）的操作。

### 清理任务：启动与周期重试

`try_from_config` 在 `persist_root.is_some()` 时 spawn 一个循环：`tokio::time::interval(Duration::from_secs(3600))`，每次 tick 调 `cleanup_deleted_indexes()`，失败打 warn。`cleanup_deleted_indexes` 查 `SELECT segment_id FROM index_cleanup ORDER BY segment_id`，逐条解析 UUID 后调 `delete_hnsw_index`，收第一个错误但继续处理其余条目——一条坏记录不会阻塞后续清理。`reset()` 只做 `hnsw_index_pool.clear()`，不删磁盘文件。

### 与 LocalCompactionManager 的装配

`LocalCompactionManager` 的 config 是空结构 `LocalCompactionManagerConfig {}`，`try_from_config` 从 registry 取 `Log`、`SqliteDb`、`LocalSegmentManager`、`SysDb`，metrics 取不到时用 `LocalCompactionMetrics::default()`。它持有 `hnsw_segment_manager: LocalSegmentManager`，在本地 compaction 循环中调用 reader/writer。这说明本地段管理器不自己触发 compaction——它是被 compaction manager 和 frontend 的本地执行器使用的服务。

另一个使用者是 `rust/frontend/src/impls/service_based_frontend.rs` 的本地路径：建集合时用 `LocalSegmentManager::try_from_config(segment_manager_conf, registry)` 构造，再把它注册进 registry 供其他组件取用。`rust/python_bindings/src/bindings.rs` 同样构造 `LocalSegmentManagerConfig` 后注入。这三条装配路径（compaction manager、frontend、Python bindings）共享同一个类型，说明本地段管理器是嵌入式部署的统一入口，而不是某一条调用链的私有实现。

### Python 侧的创建与删除

`prepare_segments_for_new_collection` 返回两个 Segment：一个 vector（`_vector_segment_type`）和一个 metadata（`SQLITE`）。`delete_segments(collection_id)` 遍历 sysdb 返回的段：若实例存在且是 `HNSW_LOCAL_PERSISTED` 调 `instance.delete()`，是 `SQLITE` 调 `instance.delete()`，然后从 `_instances` 移除；最后按 scope 从两个缓存里 pop。`start()` / `stop()` 把所有实例一起启停，`reset_state()` 停掉并清空实例与向量缓存。这里没有 `index_cleanup` 表——Python 侧的删除授权靠 sysdb 的段记录直接驱动，与 Rust 侧「目录缺席不足以授权」的纪律不同。

### 图规划的一处修正

清单给 array-segments 图的 why 是「把段文件的创建与删除路径被切成的连续分段与偏移」。源码里并没有一个按偏移量切分的数组结构；真实存在的是两个「分段」：磁盘上 `persist_root/{segment_id}` 的目录分段，以及运行期 `live_indexes` 的 16 分区锁槽。本图按这两者画，不编造偏移字段。

<figure class="wiki-viz" data-viz="chroma-lsm-delete-sequence" data-kind="sequence-diagram" data-title="删除一个本地 HNSW 段的时序：compaction/sysdb、manager、缓存与磁盘目录之间的往返"></figure>

## 一次操作里数据怎么变

设 `persist_root = /data/chroma`，集合 C 有一个段 UUID `S1`，其 HNSW 目录 `/data/chroma/S1` 已存在，`hnsw_index_pool` 当前为空，`index_cleanup` 表里刚开始没有记录。

| 步 | 动作 | pool | live_indexes | index_cleanup | 磁盘 |
|---|---|---|---|---|---|
| 0 | 初始状态 | 空 | 空 | 无 | `/data/chroma/S1` 存在 |
| 1 | `get_hnsw_reader(C, S1)` | 空 | 锁分区，空 | 无 | 未打开 |
| 2 | `segment_exists(S1)` = true | 空 | 空 | 无 | 未打开 |
| 3 | `from_segment(...)` 打开索引 | 入池 | 插入弱引用 | 无 | FD 打开 |
| 4 | sysdb 提交删除并插入授权行 | 入池 | 弱引用 | `S1` | 目录仍在 |
| 5 | `delete_hnsw_index(S1)`：`segment_exists` = false | 入池 | 弱引用 | `S1` | 目录仍在 |
| 6 | 授权检查通过，`mark_deleted` | 入池 | 弱引用（deleted） | `S1` | FD 关闭 |
| 7 | 移除缓存与弱引用 | 空 | 空 | `S1` | 目录仍在 |
| 8 | `remove_dir_all(/data/chroma/S1)` | 空 | 空 | `S1` | 目录删除 |
| 9 | `DELETE FROM index_cleanup WHERE segment_id=S1` | 空 | 空 | 无 | 目录已删 |

第 4 步的「先提交删除再插授权行」在同一事务里完成（建表 SQL 注释写明）。如果只有 sysdb 删除而没插授权行，第 6 步会提前返回，磁盘目录保留——这是故意的保守策略。清理任务会在下一小时重试尚未处理的授权行。

### 缓存淘汰时的文件关闭

另一个场景：`hnsw_index_pool` 达到容量，Foyer 淘汰 `IndexUuid(S1)`。mpsc channel 收到事件，后台任务对淘汰的 index 调 `close()`，后者 `inner.write().await.index.close_fd()`。此时若有调用方仍持有从该 index 构造的 reader，它的 `Arc<RwLock<Inner>>` 还活着——FD 被关掉，但对象本身仍在。`live_indexes` 里保存的弱引用能让下一次 `get_hnsw_reader` 复用这个仍在内存的 index，并重新插入 pool；重复插入会触发 replace 事件，监听者会 close 被替换的那个，这正是代码注释里反复警告的竞态。

### 未提交删除的保护

把第 4 步拆成两种情形更清楚。情形一：删除事务还没提交，sysdb 里 `segments` 记录仍在、`index_cleanup` 里也没有授权行。此时即使有人手动调 `delete_hnsw_index`，两道闸门都会返回 Ok——目录原封不动。情形二：事务已提交但授权行因故丢失（例如有人直接删了表行），`segment_exists` 为 false 但授权检查也失败，同样返回 Ok，磁盘目录保留。只有「记录消失 + 授权行存在」这个组合才让删除继续。清理任务在启动时和每小时扫描授权表重试，所以一次 IO 失败（比如目录被占用）不会永久卡住——授权行还在，下一轮会再试。代价是磁盘上可能短暂存在「已删段」的目录，直到下一次清理成功。

## 关键取舍

### 取舍一：弱引用而不是强引用

`live_indexes` 只存 `Weak<RwLock<Inner>>`，不阻止索引被回收。好处是缓存淘汰能真正释放内存，坏处是需要 `retain` 清理失效条目、并小心处理「升级失败」路径。用「额外的清理代码」换掉了「内存泄漏」。

### 取舍二：删除要双检查，目录缺席不授权

`segment_exists` 为 false 只是必要条件，`index_cleanup` 有行才是充分条件。好处是防止未提交删除或回滚事务误删文件；坏处是删除操作多一步写表，且清理任务要周期性重试。用「一次额外写表」换掉了「文件误删的灾难性后果」。

### 取舍三：文件句柄与缓存容量解耦

缓存容量 65536 控制常驻索引数量，不控制打开 FD 数；FD 由 mpsc 监听者按需 close。好处是可以缓存很多索引而不耗尽句柄；坏处是「缓存命中」不等于「FD 还开着」，代码路径必须区分两者。注释专门澄清这一点，说明这是经过权衡的设计。

### 取舍四：Python 侧用 LRU 而不是弱引用

Python 侧没有 Rust 那套弱引用注册处，而是用 `_vector_instances_file_handle_cache`（LRU）与 `SegmentLRUCache`。好处是逻辑简单、与 Python 的引用语义契合；坏处是文件句柄上限要手工按 `_max_file_handles / get_file_handle_count()` 计算，而不是由运行时统一管理。

### 取舍五：校验结果缓存指纹

`LocalHnswIndex::validate_persisted_checkpoint` 用 `CheckpointFingerprint::read(path)` 对比上次验证的指纹，指纹未变就直接复用验证结果，`spawn_blocking` 的完整检查只在指纹变化时跑。好处是重复校验不必反复读 native 文件；坏处是指纹读取与检查之间若文件变化会报「checkpoint changed during inspection」错误——用一次额外读取换掉了「用旧检查结论删错日志」。

## 边界与常见误解

**误解一：以为 `hnsw_index_pool` 缓存的是文件句柄。** 不是。它缓存常驻索引对象，FD 只在有界磁盘操作期间打开，淘汰事件才触发 close。注释明确「Controls resident indexes, not file handles」。

**误解二：以为 `live_indexes` 拥有索引。** 它只存 `Weak` 引用，不延长索引生命周期。它有 16 个分区，是为了串行化同一 UUID 的构造，不是为了存储索引本身。

**误解三：以为 sysdb 里段记录消失就可以删文件。** 不行。`delete_hnsw_index` 还要查 `index_cleanup` 授权行；建表 SQL 注释明确「Absence from the catalog alone must never authorize deleting index files」。

**误解四：以为 `reset()` 会清空磁盘。** 它只 `hnsw_index_pool.clear()`，不删 `persist_root` 下的目录。磁盘清理只走 `delete_hnsw_index` 的授权路径。

**误解五：以为缓存命中意味着索引可用。** 命中后仍要 `ensure_usable()` 检查 `deleted` 与 `failed` 标志。native mutation 失败会让所有共享句柄失效，即使对象还在缓存里。

**误解六：以为 Python 与 Rust 的 LocalSegmentManager 是同一份代码。** 不是。Python 版在 `chromadb/segment/impl/manager/local.py`，管 `SegmentType` 映射与文件句柄 LRU；Rust 版在 `rust/segment/src/local_segment_manager.rs`，管 HNSW 索引池与删除授权。它们分属客户端路径与本地服务路径，只是同名。

**误解七：以为 `cleanup_deleted_indexes` 遇到第一条错误就停。** 不会。它遍历所有 `index_cleanup` 行，记录第一个错误但继续处理其余条目，最后才返回错误。单条坏记录不会阻塞后续清理。

**误解八：以为 checkpoint 校验后就可以无条件清日志。** 不行。文件缺失、结构损坏、或 checkpoint 需要重放都不能清理；新版 checkpoint 还必须覆盖 `watermark`。校验与清理必须由调用方串行化。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/segment/src/local_segment_manager.rs` | `LocalSegmentManager` | 本地 HNSW 段的获取、缓存、校验与删除门面 |
| `rust/segment/src/local_segment_manager.rs` | `live_indexes` | 16 分区弱引用注册处，串行化构造 |
| `rust/segment/src/local_segment_manager.rs` | `get_hnsw_reader` / `get_hnsw_writer` | 三级查找构造 reader/writer |
| `rust/segment/src/local_segment_manager.rs` | `delete_hnsw_index` | 双检查授权后删目录与缓存条目 |
| `rust/segment/src/local_segment_manager.rs` | `cleanup_deleted_indexes` | 启动与每小时重试排队删除 |
| `rust/segment/src/local_hnsw.rs` | `LocalHnswIndex` | `close` / `mark_deleted` / `ensure_usable` 管理共享状态 |
| `rust/log/src/local_compaction_manager.rs` | `LocalCompactionManager` | 装配并使用本地段管理器 |
| `rust/sqlite/migrations/sysdb/00011-index-cleanup.sqlite.sql` | `index_cleanup` | 删除授权表的建表 SQL 与纪律注释 |
| `chromadb/segment/impl/manager/local.py` | `LocalSegmentManager` | Python 侧段类型映射与文件句柄 LRU |
| `chromadb/config.py` | `is_persistent` | 决定向量段走内存还是持久化实现 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`rust/segment/src/local_segment_manager.rs`、`rust/segment/src/local_hnsw.rs` 与 `chromadb/segment/impl/manager/local.py` 是本文全部符号的出处。
- [Chroma 官方文档：persistent client](https://docs.trychroma.com/docs/overview/client-configuration)：本地持久化模式的客户端配置与目录约定。
- [tokio 文档：RwLock](https://docs.rs/tokio/latest/tokio/sync/struct.RwLock.html)：`Inner` 使用的异步读写锁语义。
- [petgraph/缓存淘汰背景](https://docs.rs/foyer/latest/foyer/)：`FoyerCacheConfig` 容量与事件监听器的实现基础。

## 与主核 / AI 的关系

主核用 buffer pool 统一管理页的驻留与淘汰，Chroma 本地模式用索引缓存加弱引用做类似的事，但把删除授权显式做成数据库表。五条工程启示：

1. **缓存对象与文件句柄要分开管理。** 常驻索引数量与打开 FD 数是两个维度，混在一起会在集合多时撞上句柄上限。给 agent 设计资源缓存时，要明确「淘汰释放的是什么」。
2. **破坏性操作要双检查。** sysdb 记录消失只是必要信号，`index_cleanup` 授权行才是充分条件。把「可以删」写成一条显式记录，比从「找不到」推断安全得多。
3. **弱引用能表达「仍被使用中」。** `live_indexes` 不拥有索引，但能让新请求复用正在被别人持有的实例，避免重复构造。给 agent 写并发缓存时，弱引用是表达「存在但可回收」的合适工具。
4. **失败状态也要被共享。** `ensure_usable` 让所有句柄看到同一个 failed 标志，一次 native mutation 失败立刻让全部调用方停下。共享状态的价值不只在于加速，也在于快速传播故障。
5. **周期任务要有退避与重试。** 清理任务每小时重试、遇到单条错误继续处理其余条目、Drop 时 abort——这三点合起来才让后台维护既可靠又不泄漏资源。
