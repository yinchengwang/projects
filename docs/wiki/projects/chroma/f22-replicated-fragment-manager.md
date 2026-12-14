---
project: chroma
feature: replicated-fragment-manager
title: ReplicatedFragmentManager 复制管理：多副本一致性只在这一层收口
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/interfaces/repl/mod.rs
    symbols: [create_repl_factories, ReplicatedFragmentManagerFactory, ReplicatedManifestManagerFactory, StorageWrapper]
  - path: rust/wal3/src/interfaces/repl/fragment_manager.rs
    symbols: [ReplicatedFragmentOptions, ReplicatedFragmentUploader, FragmentReader, StorageWrapper, BookKeeping, compute_mask, compute_mask_from_counts, process_quorum_results, QuorumOutcome, read_repair_bytes]
  - path: rust/wal3/src/interfaces/repl/manifest_manager.rs
    symbols: [ManifestManager, init, assign_timestamp, publish_fragment, garbage_applies_cleanly, garbage_is_applied, apply_garbage]
  - path: rust/wal3/src/quorum_writer.rs
    symbols: [write_quorum]
  - path: rust/wal3/src/interfaces/mod.rs
    symbols: [FragmentManagerFactory, ManifestManagerFactory, FragmentUploadFaultInjector, fragment_upload_replica_fault_label, FRAGMENT_UPLOAD_REPLICA_FAULT_LABELS]
  - path: rust/wal3/src/lib.rs
    symbols: [FragmentUuid, unprefixed_fragment_path, fragment_path]
---

# ReplicatedFragmentManager 复制管理：多副本一致性只在这一层收口

## 先讲个场景

单区域部署里，一个片段写到一个对象存储桶就算落盘；清单里记一条路径，读方按路径取回字节。把同样一套代码搬到多区域部署，问题立刻变了形状：同一批消息被写到三个区域，哪个算成功？三个区域返回的字节数不一样怎么办？某个区域网络抖动了十分钟，是否要永远把它踢出写集合？读请求打到本地区域发现片段缺失，但另一个区域明明有，该不该顺手补回去？

这些问题没有一个是「存储客户端」能回答的，因为它们涉及多个副本之间的比较、仲裁与恢复。Chroma 把答案集中在复制实现里：`ReplicatedFragmentManagerFactory` 装配出 `ReplicatedFragmentUploader` 与 `FragmentReader`，前者用 `write_quorum` 等多区域仲裁并校验各副本返回的一致性，后者按首选区域优先读取并在缺副本时后台补写；`ReplicatedManifestManagerFactory` 则把清单交给 Spanner，用事务把片段登记与区域登记写在一起。上层 `LogWriter`、`LogReader`、`GarbageCollector` 看到的仍是同一对工厂 trait，一行代码都不用改。

这一页要讲清楚三件事：工厂与 `StorageWrapper` 的职责如何分工、一次多副本上传里每一步改了哪些字段、以及为什么「多副本一致性只在这一层收口」不是口号而是源码里可验证的事实。

<figure class="wiki-viz" data-viz="chroma-rfm-graph" data-kind="graph-relate" data-title="ReplicatedFragmentManagerFactory 与 StorageWrapper 的持有关系：谁指向谁、谁被谁共享"></figure>

## 一句话职责

`ReplicatedFragmentManagerFactory` 把 `write`、`repl` 选项、`preferred` 下标、`storages`、`read_repair_semaphore` 与可选故障注入器装成一个单元，产出走 `write_quorum` 仲裁的 `ReplicatedFragmentUploader` 和带后台读修复的 `FragmentReader`；`ReplicatedManifestManagerFactory` 用 Spanner 的 `log_id` 与 `local_region` 把片段和区域登记写进同一事务，从而把多副本一致性收在工厂与上传器这一层。

## 机制是什么

### 工厂只做装配，仲裁与修复交给它产出的对象

`ReplicatedFragmentManagerFactory` 有六个字段：`write: LogWriterOptions`、`repl: ReplicatedFragmentOptions`、`preferred: usize`、`storages: Arc<Vec<StorageWrapper>>`、`read_repair_semaphore: Arc<Semaphore>`、`fault_injector: Option<Arc<dyn FragmentUploadFaultInjector>>`。它自己不写任何字节，只有三个动作入口：`build_fragment_uploader()` 造上传器，三个 trait 方法 `make_publisher`、`make_consumer`、`make_fragment_uploader` 分别把上传器装进 `BatchManager`、造 `FragmentReader`、以及直接返回裸上传器。

`create_repl_factories` 是成对构造入口，先 `assert!(preferred < storages.len())` 与 `assert_eq!(regions.len(), storages.len())`，再把 `repl_options.max_concurrent_read_repairs` 变成信号量容量，最后返回一个片段工厂和一个清单工厂。两个断言把「区域列表与存储列表长度不一致」「首选下标越界」挡在构造期，避免运行期到某个副本才 panic。

`with_fault_injector` 让测试可以给工厂塞一个故障注入器，随后 `build_fragment_uploader` 用 `.with_fault_injector(...)` 把它传给上传器。生产路径里 `fault_injector` 是 `None`，测试路径里它是一个 `Arc<dyn FragmentUploadFaultInjector>`——区别只在装配那一行。

### StorageWrapper 是区域、存储、前缀与错误计数的四元组

`StorageWrapper` 的四个字段是 `region: String`、`storage: Storage`、`prefix: String`、`counter: Arc<AtomicU64>`。`counter` 是这个结构体在多副本路径上最有意思的部分：它不是统计成功次数，而是统计**错误次数**，并参与 `compute_mask` 的淘汰判定。每个副本一个 `StorageWrapper`，它们被装进 `Arc<Vec<StorageWrapper>>` 同时传给上传器与读取器——上传器用它决定写集合，读取器用它决定回退顺序与修复目标。`Arc` 让两边看到同一份计数器，写侧踩到的错误会立刻影响后续写集合。

单区域实现 `S3FragmentUploader` 也复用了这个结构体，只造一个 region 为 `local` 的包装器，`counter` 始终为零——因为单区域没有「淘汰某个副本」的概念。

### 两份工厂的号型必须一致

`ReplicatedFragmentManagerFactory` 的 `type FragmentPointer = FragmentUuid`，`Publisher` 是 `BatchManager<FragmentUuid, ReplicatedFragmentUploader>`，`Consumer` 是 `FragmentReader`，`Uploader` 是 `ReplicatedFragmentUploader`。`ReplicatedManifestManagerFactory` 的 `type FragmentPointer` 同样是 `FragmentUuid`，`Publisher` 与 `Consumer` 都是 `repl::ManifestManager`。

号型一致不是装饰：清单的 `publish_fragment` 接收 `&FragmentUuid`，片段的路径由 `unprefixed_fragment_path` 按 `FragmentIdentifier::Uuid` 生成 `log/Uuid={uuid}.parquet`。`assign_timestamp` 每次直接 `FragmentUuid::generate()`，不像 S3 那样从清单的 `enumeration_offset` 推导位点。也就是说，复制模式的片段身份与位点推进是**解耦**的：UUID 负责唯一性，Spanner 的 `enumeration_offset` 负责顺序。

### 六个复制选项各有默认值

`ReplicatedFragmentOptions` 有六个字段，每个都带 `#[serde(default = "...")]`：`minimum_allowed_replication_factor` 默认 1、`minimum_failures_to_exclude_replica` 默认 1000、`decimation_interval_secs` 默认 30、`slow_writer_tolerance_secs` 默认 15、`enable_read_repair` 默认 true、`max_concurrent_read_repairs` 默认 128。两个 Duration helper `decimation_interval()` 与 `slow_writer_tolerance()` 把秒数转成 `Duration`。单元测试逐条验证这些默认值，还验证 JSON 缺字段时补默认值、显式给值时覆盖默认值。

`minimum_allowed_replication_factor` 默认 1 值得停下来看：它意味着不配置时「一个副本成功就算写成功」，而不是「多数派」。多副本的一致性强度是一个明确的旋钮，不是内建假设。

<figure class="wiki-viz" data-viz="chroma-rfm-steps" data-kind="step-machine" data-title="一次多副本上传逐步推进：compute_mask、仲裁、计数、一致性校验、清单发布各改了什么"></figure>

## 数据结构长什么样

### 工厂与清单工厂的字段对照

| 工厂 | 字段 | 产出 |
|---|---|---|
| `ReplicatedFragmentManagerFactory` | `write`、`repl`、`preferred`、`storages`、`read_repair_semaphore`、`fault_injector` | `BatchManager<FragmentUuid, ReplicatedFragmentUploader>` / `FragmentReader` / 裸上传器 |
| `ReplicatedManifestManagerFactory` | `spanner`、`regions`、`local_region`、`log_id` | `repl::ManifestManager`（既是 Publisher 也是 Consumer） |

`preferred` 决定读优先从哪个区域开始，也决定 `preferred_storage()` 返回哪一个；`local_region` 是清单侧的区域名，用于 SQL 里的 `fragment_regions.region = @local_region` 过滤。两个「区域」表达的是同一个概念，但一个以下标形式存在、一个以字符串形式存在，因为对象存储列表按序、Spanner 行按键。

### ReplicatedFragmentUploader 的状态

| 字段 | 类型 | 谁改它 |
|---|---|---|
| `options` | `ReplicatedFragmentOptions` | 构造时定，运行期只读 |
| `writer` | `LogWriterOptions` | 构造时定，传给 `upload_parquet` |
| `preferred` | `usize` | 构造时定 |
| `storages` | `Arc<Vec<StorageWrapper>>` | 共享；`counter` 由上传失败递增 |
| `bookkeeping` | `Arc<Mutex<BookKeeping>>` | `compute_mask` 里改 `last_decimation` |
| `fault_injector` | `Option<Arc<dyn FragmentUploadFaultInjector>>` | 测试装配时设 |

`BookKeeping` 只有一个字段 `last_decimation: Instant`，构造时取 `Instant::now()`。源码注释特意说明 `elapsed()` 从零开始，`elapsed() >= interval` 的条件意味着**要先等一个完整间隔**才会做第一次 decimation。

### 仲裁结果的三种归类

`QuorumOutcome` 是上传器内部枚举，三个变体：`Success((String, Setsum, usize))`、`ConsistencyError(String)`、`InsufficientQuorum`。`QuorumWriteResult<E>` 是 `Option<Result<(String, Setsum, usize), E>>` 的别名：`Some(Ok(...))` 是某副本成功，`Some(Err(...))` 是某副本失败，`None` 是被 `write_quorum` 超时取消的慢副本。

`process_quorum_results` 取第一个成功结果为 `canonical`，之后每个成功结果都要逐项比对路径、setsum 的 hexdigest 与字节数，任一项不同就返回 `ConsistencyError`；成功数达到 `minimum_allowed_replication_factor` 才返回 `Success`，否则 `InsufficientQuorum`。被取消的 `None` 与失败的 `Some(Err(_))` 都不计入成功数。

### 错误计数的衰减规则

`compute_mask_from_counts(counts, minimum_failures_to_exclude)` 先把计数转 `f64` 求均值与标准差，阈值是 `mean + 2.0 * stddev`；某副本被保留的条件是 `count <= threshold || threshold < minimum_failures_to_exclude`。后半句很关键：当整体错误水平还没超过门槛时，即使某个副本高于两个标准差也不淘汰，避免刚起步时误伤。

`compute_mask` 在拿锁后先检查 `last_decimation.elapsed()`，超过 `decimation_interval`（默认 30 秒）就把 `last_decimation` 重置并把每个 `counter` 减半，实现时间衰减的错误率——曾经短暂故障的副本会随计数衰减逐步回到写集合，而不是被永久排除。

### 故障注入的标签集合

`FRAGMENT_UPLOAD_REPLICA_FAULT_LABELS` 是硬编码的三个字符串 `wal3.fragment_upload.0`、`.1`、`.2`，`fragment_upload_replica_fault_label(idx)` 按下标取，越界返回 `None`。`FragmentUploadFault` 只有 `Unavailable` 与 `Delay(Duration)` 两个变体。上传器构造每个副本的 future 时先查 `fault_for_replica_upload(idx)`，命中延迟就 `tokio::time::sleep`，命中不可用就直接返回 gRPC `Unavailable`。

### Spanner 清单的三张表与字段分工

`init` 一次写入三处：`manifests` 行记 `log_id`、`setsum`、`acc_bytes`、`writer`、`enumeration_offset`、`ignore_dirty`、`updated_at`；`fragment_regions` 按每个区域插一行 `(log_id, ident, region)`；`fragments` 表则由 `publish_fragment` 逐片段插入 `log_id`、`ident`、`path`、`position_start`、`position_limit`、`num_bytes`、`setsum`。三张表的关系是：`manifests` 是单点元数据，`fragments` 是追加的片段清单，`fragment_regions` 是每个片段「实际到了哪些区域」的事实表。

`decode_optional_log_position` 把 Spanner 里的 `i64` 位点转回 `LogPosition`，负数直接判 `CorruptManifest`；`decode_intrinsic_cursor` 再多一步过滤，只接受 offset 大于 0 的游标。`region_compaction_offset(intrinsic_cursor, initial_offset)` 的回退顺序是：先取 intrinsic cursor，没有就取初始位点，再没有就从 offset 0 开始——GC 计算每个区域的回收边界时都以它为基准。`partial_scan_query_limit(max_files)` 用 `checked_add(1)` 再转 `i64`，溢出就返回 `None`，表示不设上限。

### 清单见证为什么不用 ETag

复制路径的 `ManifestWitness` 是 `Position(PositionWitness)`，里面装 `position`（随 append 变化的 `enumeration_offset`）与 `collected`（随 GC 变化的 setsum 十六进制）。S3 路径靠对象存储的 ETag 做乐观并发，Spanner 没有 ETag，于是把「追加」与「回收」两类变化分别编码成两个字段。任何一类变化都会让见证失配，缓存的清单因此失效——这与 S3 清单被覆盖后 ETag 自然变化是同一种效果的两种实现。

<figure class="wiki-viz" data-viz="chroma-rfm-collection" data-kind="collection-state" data-title="此刻三个副本与 Spanner 表里实际装着的元素：区域登记、错误计数、在途读修复"></figure>

## 怎么实现的

### 第一步：装配期就把并发上限定死

`create_repl_factories` 用 `Arc::new(Semaphore::new(repl_options.max_concurrent_read_repairs))` 造出读修复信号量，把它塞进片段工厂；`ReplicatedFragmentManagerFactory::new` 做同一件事。这个信号量由所有共享同一工厂的 `FragmentReader` 共用，限制的是**全局**读修复并发数，不是每个 reader 的。源码注释写明：所有 permit 都被占用时，新的修复请求直接丢弃。

### 第二步：compute_mask 决定这一轮写哪些副本

上传器进入 `upload_parquet` 第一件事是 `self.compute_mask()?`，然后 `assert_eq!(mask.len(), self.storages.len())`。mask 为 `true` 的副本才进入 future 列表，同时把下标记进 `indices`。制造 future 时逐副本克隆 `options`、`prefix`、`region`、`storage`、`messages`、`cmek`，把 `fragment_identifier` 设为 `(*pointer).into()`，`log_position` 设为 `None`——复制路径的片段用相对偏移，所以这里不传位点。

### 第三步：故障注入发生在每个副本的 future 内部

future 先查 `fault_for_replica_upload(idx)`，命中后按变体分叉：`Delay(delay)` 打一条 `tracing::warn!` 带 `fault_label`、`replica_idx`、`region`、`delay_seconds`，然后 `tokio::time::sleep`；`Unavailable` 打 warn 后返回 `Error::TonicError(tonic::Status::unavailable(...))`。标签取不到时回落到字面量 `wal3.fragment_upload.<unknown>`，但三个硬编码标签覆盖了下标 0 到 2，所以正常配置下不会走到回落。

### 第四步：write_quorum 两阶段等待

所有副本 future 交给 `crate::quorum_writer::write_quorum(futures, minimum_allowed_replication_factor, slow_writer_tolerance())`。这个函数分两阶段：第一阶段用 `FuturesUnordered` 并发推进，直到 `ok_count` 达到最小成功数才退出；第二阶段起一个 `timeout` 定时器，继续收集剩余结果，超时就取消未完成的 future。返回向量与输入 future 一一对应，被取消的位置是 `None`。源码开头的注释把要解决的问题写得很直白：一个明确失败的宕机节点好办，难的是部分失败——朴素做法会让系统副本不足。

`slow_writer_tolerance()` 默认 15 秒，是「凑够法定数之后还愿意等多久」的预算；等满这个时间，慢副本就被取消，既不计成功也不计错误。

### 第五步：逐结果记账，成功区域进结果

仲裁返回后，上传器用 `std::iter::zip(indices, results)` 逐项处理：`Some(Ok(_))` 把该副本的 `region` 压进 `successful_regions`；`Some(Err(err))` 给该副本的 `counter.fetch_add(1, Ordering::Relaxed)` 并收进 `errors` 供日志；`None` 是慢副本被取消，既不记错误也不记成功。注意这里改的是共享 `StorageWrapper` 的 `counter`，因此本次踩到的错误会影响下一次 `compute_mask` 的写集合。

### 第六步：一致性校验把三种结局分开

`process_quorum_results(&results, minimum_allowed_replication_factor)` 给出最终判定：`Success((path, setsum, num_bytes))` 被包成 `UploadResult`，`successful_regions` 原样带上；`ConsistencyError(msg)` 转成 `Error::ReplicationConsistencyError`；`InsufficientQuorum` 则逐条 `tracing::event!(Level::ERROR, name = "quorum write failed because of error")` 打日志后返回 `Error::ReplicationError`。这一步是「多副本一致性只在这一层收口」的直接证据：不一致不是在每个存储客户端里发现，而是在收集完所有副本结果后统一比对。

### 第七步：清单发布把区域登记写进同一事务

`ReplicatedManifestManagerFactory::open_publisher` 造出持有 `spanner`、`local_region`、`log_id` 的 `ManifestManager`。`assign_timestamp` 只做 `FragmentUuid::generate()`。`publish_fragment` 先做两类溢出检查：`messages_len > i64::MAX as u64` 返回 `ReplicationBatchTooLarge`，`num_bytes` 转 `i64` 失败返回带原因的 `ReplicationConsistencyError`，`enumeration_offset.checked_add(messages_len_i64)` 溢出返回 `LogFull`。

随后进入最多三次的 `read_write_transaction` 循环：读 `manifests` 行的 `setsum` 与 `enumeration_offset`，若调用方给了 `required_fragment_start` 就要求它等于当前 `enumeration_offset`，不等则返回 `LogContentionRetry`；算出 `enumeration_limit`、`updated_setsum = manifest_setsum + setsum`、`updated_acc_bytes = current_acc_bytes.saturating_add(num_bytes)`；向 `fragments` 插一行带 `position_start`、`position_limit`、`setsum`，更新 `manifests` 行，并为 `successful_regions` 里每个区域向 `fragment_regions` 插一行。SDK 内部会重试 `Aborted`，外层循环处理重试耗尽的情况：`Code::Aborted` 按 `next_capped(Duration::from_secs(10))` 退避后继续，三次都没成功返回 `Error::Backoff`。

只登记成功的区域是正确性关键：源码注释写明，否则「滞后的副本会检测不到缺口」，系统会误以为片段在某个区域存在而实际没有。这里把仲裁结果直接喂进清单，完成了从字节一致性到元数据一致性的传递。

### 第八步：读取端首选区域优先，NotFound 记入修复名单

`FragmentReader::read_bytes` 先构造 `indices`：首选 `preferred` 打头，后面接所有不等于 `preferred` 的下标。逐个调用 `interfaces::s3::read_bytes`，`Ok(Some(parquet))` 就 break，`Ok(None)` 与 `StorageError::NotFound` 都记进 `missing_storage_indices` 继续试下一个，其他错误记进 `err` 但不立刻返回。找到数据后调 `read_repair_bytes(path, data, missing_storage_indices)` 再返回字节；一份都没找到且有非 NotFound 错误就返回该错误，否则返回 `Error::internal`。

`read_fragment` 是同一套循环，差别在于它调 `read_fragment_uuid_with_bytes`，后者先用 `parse_fragment_path` 反解出 `FragmentIdentifier`，强制要求 `FragmentIdentifier::Uuid`，然后读字节并解析，返回 `(Fragment, Arc<Vec<u8>>)`——把字节一起带出来是为了修复时不必再读一次。

### 第九步：读修复后台进行且不阻塞读

`read_repair_bytes` 先看 `enable_read_repair` 与 `missing_storage_indices` 是否为空，任一满足就直接返回。否则把缺失下标映射成区域名打一条 `tracing::warn!`，然后逐个 `try_acquire_owned()` 取 permit：拿不到就 `tracing::debug!` 记「semaphore full」并跳过，**不阻塞**。拿到 permit 后拼 `crate::fragment_path(&storage.prefix, path)` 得到完整键，用 `tokio::spawn` 起后台任务 `put_bytes`，permit 随任务移动、完成时释放。任务包在 `tracing::info_span!("read_repair", path, region)` 里，成功与失败各打一条日志。

`parse_parquet` 与 `parse_parquet_fast` 则传 `Some(starting_log_position)` 给 `interfaces::s3::parse_parquet`，因为复制路径的片段用相对偏移——这与 S3 puller 传 `None` 的绝对路径语义正好互补。

### 第十步：GC 判定只看本地区域的区域登记

`garbage_applies_cleanly` 用 SQL 把 `fragments` 与 `fragment_regions` 内连接，过滤 `fragments.log_id`、`position_limit <= threshold`、`fragment_regions.region = @local_region`，把命中的 setsum 累加后与 `garbage.setsum_to_discard` 比较。`garbage_is_applied` 用几乎相同的连接查 `LIMIT 1`，没有行就说明垃圾已应用。源码注释特别强调：常规清单视图会因为 intrinsic cursor 隐藏片段，所以这里必须直接查区域引用，不能把游标推进误当成 GC 完成。`apply_garbage` 先 `check_invariants_for_repl()`，再在事务里算出待删集合并写变更，同样对 `Aborted` 做三次退避重试。

`garbage_is_applied` 的 `threshold` 用 `i64::try_from` 转换，超限直接报 `Overflow`，与 `garbage_applies_cleanly` 里的 `> i64::MAX as u64` 检查是同一类边界处理。

### 第十一步：apply_garbage 的三条 SQL 与一次原子提交

`apply_garbage` 进入最多三次的事务循环后准备三条语句。`stmt1` 选出本地区域持有、位点不超过阈值的片段 `ident`、`setsum`、`position_limit`，逐行把 setsum 累加进 `acc`，同时为每个 ident 生成一条 `delete("fragment_regions", Key::composite(&[&log_id, &ident, &local_region]))`，并把 ident 收进 `HashSet`。`stmt2` 从 `manifest_regions` 读当前 `collected`，用 `Setsum::from_hexdigest` 解析，失败报 `CorruptGarbage`。

`stmt3` 最容易被忽略：它按 `fragments.ident, fragments.path` 分组，用 `HAVING c <= 1` 挑出「区域引用数不超过一个」的片段。`stmt1` 刚把本地区域引用删掉，这里的 `c <= 1` 意味着删完只剩至多一个其他区域持有——源码借它找出可以真正删除 `fragments` 行的对象；删除时还要求 `selected.contains(&ident)`，保证只删本轮处理过的片段。

最后把 `collected = collected + acc` 与 `new_initial_offset = garbage.first_to_keep.offset()` 一起 `update("manifest_regions", ...)`。只有当 `acc == garbage.setsum_to_discard` 时才 `tx.buffer_write(mutations)`，否则返回 `Error::GarbageCollection("setsum to discard does not match available fragments")`——「删除计划与本地实际持有不符就拒绝执行」的最后一道闸。事务返回后若 `err.is_aborted()`，按 `next_capped(Duration::from_secs(10))` 退避重试，三次仍失败把最后一条错误包成结果返回。

### 第十二步：write_quorum 的取消靠丢弃 pending 实现

`write_quorum` 第二阶段用 `tokio::select!` 加 `biased;` 把两个分支排成固定优先级：`maybe_result = pending.next()` 在前，`_ = &mut deadline` 在后。同一时刻若既有 future 完成、又到了截止时间，优先收结果而不是超时——完成的结果不会被误判成慢副本。所有结果按原始下标写回 `results`，两个阶段只写自己拿到的下标，不会互相覆盖。

超时触发 `break` 后直接丢弃 `pending`；`FuturesUnordered` 被 drop 时取消其中所有未完成 future，源码注释写得很清楚：「Dropping pending cancels any remaining futures」。这就是 `None` 的来源，也是慢副本既不计成功也不计错误的原因。单测 `slow_future_cancelled_after_timeout` 用永不完成的 future 验证这一点，`mixed_success_and_error` 验证 `Some(Err)` 与 `Some(Ok)` 都按原下标保留。

### 第十三步：读路径的相对偏移必须配位点

`FragmentReader::parse_parquet` 与 `parse_parquet_fast` 都带 `starting_log_position` 并传给 `interfaces::s3::parse_parquet(.., Some(starting_log_position))`。底层 `checksum_parquet` 返回 `uses_relative_offsets`，`parse_parquet` 对 `(Some(_), true)` 返回成功、对 `(Some(_), false)` 报 internal error。这与 S3 puller 的 `(None, false)` 成功、`(None, true)` 报错正好相反：同一个解析函数用「有没有起始位点」这一位区分两种编码，两种读实现各自把这一位钉死，从不动态判断。

`read_fragment_uuid_with_bytes` 在解析前还做身份校验：`parse_fragment_path(path)` 失败返回 `MissingFragmentSequenceNumber`，拿到的 `FragmentIdentifier` 不是 `Uuid` 则 `Error::internal`。复制路径因此永远不会误读 SeqNo 命名的片段——两种编号风格虽共用路径解析器，但在读取端被显式分流。

<figure class="wiki-viz" data-viz="chroma-rfm-layers" data-kind="layer-graph" data-title="同一份复制配置在四个层的副本：工厂字段、上传器状态、共享存储包装、Spanner 行"></figure>

## 一次操作里数据怎么变

一次三区域、最小复制因子 2、`slow_writer_tolerance` 15 秒的上传，字段形态大致这样演变：

| 步 | 动作 | mask / 结果 | counter 与区域登记 |
|---|---|---|---|
| 0 | 构造工厂 | `preferred=0`，`storages` 三项，`semaphore` 容量 128 | 三个 counter 都是 0 |
| 1 | 首轮上传 | `compute_mask()` 返回 `[true,true,true]` | 尚未改变 |
| 2 | 三个 future 并发 | 区域 0、1 成功，区域 2 返回 `Unavailable` | — |
| 3 | 仲裁 | `write_quorum` 拿到 2 个 `Ok`，进入第二阶段等 15 秒 | 区域 2 的 counter +1 |
| 4 | 归类 | `process_quorum_results` 比对三元组一致 → `Success` | `successful_regions = ["region0","region1"]` |
| 5 | 清单发布 | Spanner 事务插 `fragments` 行，推进 `enumeration_offset` | 只插两条 `fragment_regions` |
| 6 | 后续读 | reader 先试 `preferred=0` 命中 | 区域 2 缺席，触发后台修复 |
| 7 | 修复完成 | `put_bytes` 把字节写到区域 2 | permit 释放，区域 2 成为可用副本 |
| 8 | 30 秒后 | `compute_mask` 发现间隔到期，所有 counter 减半 | 区域 2 的错误计数从 1 变 0 |

最值得记的是第 3 步与第 5 步的因果链：区域 2 的错误计数在这一轮 +1，同时 `successful_regions` 不包含它，于是清单里根本没有它的登记。读方后来从区域 0 命中并触发修复，正是这个「缺席」被后续动作感知到的方式。时钟再走 30 秒，counter 减半，区域 2 回到写集合——一轮故障从发生到自愈，全程没有人工干预。

若三次仲裁都不一致，`process_quorum_results` 会返回 `ConsistencyError`，上传器转成 `Error::ReplicationConsistencyError`，清单完全不会发布，Spanner 里也不会留下这条片段的行。若只是成功数不够，返回的是 `Error::ReplicationError`，区别体现在错误类型上，调用方可以据此决定是否重试。

清单发布这一侧的字段变化另有一条线。首写时 `init` 把 `enumeration_offset` 设为所有片段 `limit` 的最大值（没有片段时取 `initial_offset`，再没有就从 offset 1 开始），`ignore_dirty` 写 `false`，`intrinsic_cursor` 特意写成 0——源码注释解释：不要把日志起始位点当成活跃读者位置，否则 GC 会据此算错下界。之后每次 `publish_fragment` 都在同一个事务里把 `enumeration_offset` 推到 `enumeration_limit`，把 `setsum` 累加成 `updated_setsum`，把 `acc_bytes` 饱和加到 `updated_acc_bytes`。如果调用方带了 `required_fragment_start` 而它与当前 offset 不等，整个事务回滚成 `LogContentionRetry`，调用方重新占位再发——这与 S3 路径靠 `IfNotExist` 把冲突变成重试是同一思路在不同存储上的落地。

读侧修复另有一条时间线。reader 命中首选区域后发现另外两个区域缺失，会同时为它们各起一个 `tokio::spawn`；两个任务共享同一份字节 `Arc<Vec<u8>>`，各自持有一个从 `read_repair_semaphore` 取到的 permit。若信号量只剩一个 permit，第二个修复直接跳过；下次再有读请求命中同一片段时会再试。所有 reader 共享这把信号量，所以总并发修复数不会随 reader 数量线性增长。

## 关键取舍

**最小复制因子默认 1，而不是多数派。** 好处是单副本环境开箱可用；代价是想要强一致必须显式配置。`minimum_failures_to_exclude_replica` 默认 1000 也说明淘汰副本要非常保守——正常工作里偶发错误不该改变写集合。

**错误计数用两个标准差加门槛。** `compute_mask_from_counts` 同时要求「高于均值两个标准差」与「阈值本身已超过门槛」，前者识别异常副本，后者防止早期样本不足时误伤。配合 30 秒减半，坏副本能自动回到写集合。

**仲裁后额外做一致性校验。** `write_quorum` 只保证「足够多个成功」，不保证它们写入的内容相同；`process_quorum_results` 补上路径、setsum、字节数三项比对。把这两步分开，让「等多少副本」与「副本内容是否一致」成为两个独立旋钮。

**读修复用信号量丢弃而非排队。**  permit 拿不到就跳过，读请求本身不被阻塞。好处是修复洪峰不会拖慢在线读；代价是某些缺失副本要等下一次读才会被修复。

**清单只登记成功的区域。** 这让读方与 GC 都能凭 `fragment_regions` 判断哪些副本真的有数据，避免「以为存在其实没有」的持久性 bug；代价是修复完成前，清单视图对滞后区域始终显示缺口。

## 边界与常见误解

**误解一：以为 `ReplicatedFragmentManagerFactory` 自己执行仲裁。** 它只装配；真正的 `write_quorum`、`process_quorum_results`、`compute_mask` 都在 `ReplicatedFragmentUploader` 里。

**误解二：以为 `minimum_allowed_replication_factor` 默认是多数派。** 它的默认值是 1。多副本强度是配置项，不是内建保证。

**误解三：以为被淘汰的副本永久出局。** `compute_mask` 每过 `decimation_interval`（默认 30 秒）把所有 counter 减半，短暂故障的副本会逐步回到写集合。

**误解四：以为 `write_quorum` 返回 `Ok` 就等于副本一致。** 它只数成功数；路径、setsum 与字节数的比对在之后的 `process_quorum_results` 里，不一致会转成 `ReplicationConsistencyError`。

**误解五：以为读修复会等待空闲 permit。** `try_acquire_owned()` 拿不到就跳过并打 debug 日志，不阻塞读请求；`enable_read_repair` 为 false 时整个修复分支直接返回。

**误解六：以为清单会登记所有区域。** `publish_fragment` 只为 `successful_regions` 插 `fragment_regions` 行，源码注释明确说这是为了避免「以为片段在某个区域存在」的持久性 bug。

**误解七：以为 GC 可以靠清单视图判断垃圾是否应用。** 常规视图会因 intrinsic cursor 隐藏片段；`garbage_is_applied` 必须直接查 `fragments` 与 `fragment_regions` 的连接。

**误解八：以为复制路径的 parquet 记录和 S3 单区域一样用绝对位点。** `FragmentReader::parse_parquet` 传 `Some(starting_log_position)`，用相对偏移；S3 puller 传 `None`，用绝对位点。

**误解九：以为清单见证在复制路径也是 ETag。** 它是 `Position(PositionWitness)`，用 `position` 跟踪追加、用 `collected` 跟踪 GC；`ManifestReader` 只认 `ETag`，把 Position 传给它会在 `manifest_head` 里走到 `Error::internal`。

**误解十：以为 `garbage_applies_cleanly` 只是把 setsum 相加。** 它的 SQL 过滤里带 `fragment_regions.region = @local_region`，只统计本地区域实际持有的片段；别的区域持有而本地没有的片段不进累加，因此「干净」是对本地区域而言的。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/interfaces/repl/mod.rs` | `create_repl_factories` | 成对构造、长度与下标断言、信号量容量 |
| `rust/wal3/src/interfaces/repl/mod.rs` | `ReplicatedFragmentManagerFactory` | 片段侧装配与故障注入入口 |
| `rust/wal3/src/interfaces/repl/mod.rs` | `ReplicatedManifestManagerFactory` | Spanner 清单侧装配 |
| `rust/wal3/src/interfaces/repl/fragment_manager.rs` | `ReplicatedFragmentOptions` | 六个复制旋钮及默认值 |
| `rust/wal3/src/interfaces/repl/fragment_manager.rs` | `StorageWrapper` | 区域、存储、前缀与错误计数四元组 |
| `rust/wal3/src/interfaces/repl/fragment_manager.rs` | `compute_mask_from_counts` | 两个标准差加门槛的淘汰判定 |
| `rust/wal3/src/interfaces/repl/fragment_manager.rs` | `process_quorum_results` | 三元组一致性校验与三种归类 |
| `rust/wal3/src/interfaces/repl/fragment_manager.rs` | `FragmentReader` | 首选优先读取与后台读修复 |
| `rust/wal3/src/interfaces/repl/manifest_manager.rs` | `publish_fragment` | Spanner 事务里登记片段与成功区域 |
| `rust/wal3/src/quorum_writer.rs` | `write_quorum` | 两阶段等待与超时取消慢副本 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/interfaces/repl/` 下复制工厂、上传器、读取器与 Spanner 清单管理的实现出处。
- [Cloud Spanner 事务文档](https://cloud.google.com/spanner/docs/transactions)：`read_write_transaction` 的 `Aborted` 重试语义，对应清单发布的外层退避循环。
- [Chroma 官方文档](https://docs.trychroma.com/)：多区域部署与 WAL3 在整体架构中的位置。

## 与主核 / AI 的关系

这一层是「分布式一致性放在哪里」的一个清晰样本。主核用共享内存与 WAL 定序，一致性在事务层收口；Chroma 把字节一致性放在上传器的仲裁与三元组比对里，把元数据一致性放在 Spanner 事务里，两者通过 `successful_regions` 串起来，而上层算法完全不感知。

对 agent 工程有三条可迁移的经验。其一，**装配对象与执行对象要分开**：工厂只负责把选项、共享计数器和信号量装好，真正的判定逻辑在执行对象里，测试可以单独替换任一层。其二，**一致性判定要显式分成「数量」与「内容」两步**：`write_quorum` 与 `process_quorum_results` 各自回答一个问题，调参时不会互相干扰。其三，**自愈机制要有衰减**：错误计数永久累加会让系统逐步失去副本，30 秒减半让短暂故障自然消退；读修复用 try-acquire 丢弃而非排队，则保证后台恢复不会拖慢在线请求。
