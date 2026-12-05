---
project: openobserve
feature: compaction-merge
title: 文件合并与跨节点作业调度
page_type: feature
schema_version: 1
refs:
  - path: src/compaction/src/merge/job.rs
    symbols: [generate_job_by_stream, job_range, scheduling_level]
  - path: src/compaction/src/merge/file.rs
    symbols: [merge_files, publish_merged_output, generate_inverted_index]
  - path: src/compaction/src/worker.rs
    symbols: [JobScheduler, MergeWorker, MergeBatch]
  - path: src/db/src/compact/files.rs
    symbols: [get_offset, set_offset]
---
## 一句话职责

这条机制负责把「同一 stream、同一小时窗口里的一堆小文件」重写成少量大文件，并把「哪些文件被替换掉了」这件事写回文件清单。它只做整理，不接收写入（那是 A 组），也不管保留期删除（那是 `b02-retention-delete`）。它要回答三个问题：**哪个节点负责这个 stream 的这个小时窗口、这个窗口里挑哪些文件来合、合并结果怎么安全地顶替旧文件。**

## 机制是什么

compaction 分成「生成作业」与「执行合并」两段，中间用一张持久化的作业表隔开。

**生成侧：三个位置合成一个窗口。** 每个 stream 有一个「已整理到哪」的偏移动量，存在 `db/compact/files` 里：`get_offset(org_id, stream_type, stream_name)` 返回 `(i64, String)`——第一个是偏移（微秒时间戳），第二个是「当前正在处理的节点 uuid」。`set_offset` 同时写这两个值。`generate_job_by_stream` 的判定顺序是：

1. 取 `(offset, node)`；若 `node` 非空、不是本机、且 `get_node_by_uuid(&node)` 还活着 → 直接返回（别的节点在干）；
2. 否则抢分布式锁 `/compact/merge/{org_id}/{stream_type}/{stream_name}`，**拿到锁后重新读一次 `(offset, node)`**（源码注释：`maybe other node locked it first`），确认还是没人干才 `set_offset(..., Some(&LOCAL_NODE.uuid))` 把所有权写给自己；
3. 从 stream 的 schema 里取 `created_at`：`offset == 0 && stream_created > 0` 就把 offset 校正到创建时间，`offset == 0` 且没有创建时间则直接返回（`no data`）；
4. 用 `scheduling_level(stream_type, settings, offset)` 决定这个窗口的粒度：支持动态分区的 stream 按 `get_partition_time_level_at(...)` 取（可能按天），其余一律 `PartitionTimeLevel::Hourly`；
5. `job_range(offset, level)` 算出 `(job_offset, job_end)`；
6. 若 `job_end` 还没过去（`!crate::is_past_hour(job_end, now_micros())`）就返回——**未来的时间窗口不生成作业，先等**；
7. `infra_file_list::add_job(...)` 落一条作业，再把 offset 推到 `job_end + 1`。

**窗口边界的算法在 `job_range` / `job_range_end` 里。** `job_range_end(offset, level)` 先把 offset 向下对齐到小时（`offset - offset % hour_micros(1)`），如果是 `Daily` 就再对齐到天并加一整天减 1（`offset - offset % day_micros(1) + day_micros(1) - 1`），否则加一小时减 1。`job_range` 返回 `(offset - offset % unit, job_range_end(...))`——**窗口的 offset 就是窗口的第一个微秒**，这样「这个作业覆盖哪里」与「offset 是什么」是同一个问题。源码注释还点明一个用途：`No file of the job can be newer, so "is the range old enough" is decided against this`，即「够不够老」是拿窗口右边界跟当前时间比的。

**执行侧：三级流水 + 定时续命。** `JobScheduler` 持有一个 `Arc<Mutex<mpsc::Receiver<MergeJob>>>`（容量 1 的通道），启 `num` 个线程，每个线程 `rx.lock().await.recv().await` 取作业——**锁套在 `recv` 外面，等于把「谁拿到下一个作业」串行化**。拿到作业后先 `tokio::spawn` 一个「续命任务」：每 `ttl = max(60, job_run_timeout / 4)` 秒调一次 `infra_file_list::update_running_jobs(&[job.job_id])`，主流程结束时通过 drop 掉 `_tx` 让 `rx.recv()` 返回、续命任务退出。然后调 `merge_by_stream(worker_tx, ...)`，最后若 `job.holds_stream` 为真就 `db::compact::stream::clear_running(&key)` 释放 stream 锁（源码注释：`A daily job holds the stream until it ends; another job must not free it`）。

`MergeBatch` 是「一个批次要合哪些文件」的载体：`batch_id`、`org_id`、`stream_type`、`stream_name`、`prefix`、`files`，外加一个 `mode: MergeMode`——注释写得明白：`What the merge produces; decided by the scheduler, read by the worker`，**产出形态由调度侧决定，worker 只负责执行**。

**合并本体 `merge_files` 是「下载 → 读 schema → 拼统一 schema → 交给 DataFusion → 发布」。** 它先 `cache_remote_files` 把远端文件拉到本地盘缓存（`Semaphore::new(cfg.limit.cpu_num)` 限并发，且 `scan_size >= cfg.disk_cache.skip_size` 时整批跳过缓存）；再逐个文件用 `read_schema_from_bytes` 读出 schema 并按 `schema.hash_key()` 去重，把所有字段名并成一个 `all_fields` 集合，然后用最新版 stream schema 做 `retain(all_fields)`——**输出 schema 是「最新 schema 与输入字段的交集」**，既有新字段也不丢老列；再建一个 `Session`（`storage_type: Memory`、`target_partitions: DATAFUSION_MIN_PARTITIONS`）和 DataFusion 表，让 SQL 引擎去读；最后 `publish_merged_output` 上传。

**发布是「先本地缓存、再对象存储」，不是事务。** `publish_merged_output` 先 `into_upload_parts()` 拆出 `(data, meta, index_path)`，`ensure!(meta.compressed_size > 0, "merge output compressed size is zero")`，若 `cache_locally` 就先 `file_data::disk::set(key, ...)`，再 `storage::put_with_tier(account, key, bytes, storage_tier)`；索引文件（metrics 的 MIDX）走另一个 key 单独上传，并在缺索引时打 `warn`。

## 怎么实现的

**作业表是持久化的工作队列，不是内存队列。** `infra_file_list::add_job` 往 `file_list_jobs` 写一行，`get_pending_jobs` 取待办，`set_job_pending`/`set_job_done`/`update_running_jobs` 改状态，`check_running_jobs(before_date)` 收割「状态是 running 但太久没续命」的作业，`clean_done_jobs(before_date)` 清已完成。这意味着**合并不是「一次调度决策 + 立即执行」，而是「写下意图 + 谁有空谁来领」**，进程重启后待办作业不丢。

**挑文件的人与合文件的人是两拨。** 生成侧只写 offset 与作业行，完全不碰数据；执行侧从作业行的 `(org_id, stream_type, stream_name, offset)` 反查该窗口的文件列表。这带来一个好处：**同一个 stream 的连续窗口可以由不同节点处理**，只要 offset 的推进是串行的。offset 的推进发生在 `add_job` 之后、合并之前——源码里 `set_offset(..., job_end + 1)` 紧跟在 `add_job` 后面，所以「作业已经登记但还没合并」这段时间里，新数据不会被重复登记成同一窗口的作业。

**"别的节点在干" 用双判据，而不是只靠锁。** 分布式锁是短持有的（抢锁、复查、写 offset、放锁），`node` 字段才是长持有的（整个合并期间）。这两者配合起来：锁负责「谁先写 offset」，`node` 负责「写完之后谁负责干完」。若只有锁没有 `node`，锁一放别的节点就会重复登记；若只有 `node` 没有锁，两个节点可能同时读到 `node` 为空。源码里这两段是分开的，且都带 `get_node_by_uuid(&node).await.is_some()` 判活——**死掉的节点写的 `node` 不算数**。

**「够不够老」与「该不该合」是两个独立判断。** `is_past_hour(job_end, now_micros())` 保证只处理已经结束的窗口（否则正在写的文件会被合进去，然后被删掉）；`generate_old_data_job_by_stream` 另外处理「很久以前但从没合过」的数据：取 `offset - old_data_min_hours` 作为上界、再往前推 `min(stream_retention_days, cfg.compact.old_data_max_days)` 天作为下界，用 `query_old_data_hours` 列出这些小时，逐个 `job_range` 归一化后再去重（注释：`the hours of a daily day all activate the one job of that day`）——**按天分区的 stream 里一天有 24 个小时键，但只该生成一个作业**，靠 `HashSet` 的 `job_offsets.insert(offset)` 去重。

**`merge_files` 的三个提前返回把「没什么可做」挡在昂贵路径之外。** 第一次：`files_with_size.len() <= 1 && !rewrites_single_file` → 返回 `(vec![], vec![])`；下载缓存后第二次：`new_file_list.is_empty() || (new_file_list.len() <= 1 && !rewrites_single_file)` → 返回 `(vec![], gone_files)`；随后 `if new_file_meta.records == 0` 直接 `Err("merge_files error: records is 0")`。注意第二次返回**只带 `gone_files` 不带新文件**——源码注释：`survivors of a merge that produced no output stay; gone rows are still deleted`，即「虽然没合成新文件，但那些已经消失的文件仍然要从清单里摘掉」。

**去重（dedup）在合并里是显式的。** `MergeMode` 决定合并的语义（普通合并 / 会重写单文件 / 指标索引等），`rewrites_single_file()` 是它的一个查询方法——单文件也可能需要重写（例如要重建索引或按新 schema 重排），这时「≤1 个文件就直接返回」的快路径必须被绕过。

**索引在合并里顺带重建。** `generate_inverted_index` 用 `get_stream_setting_fts_fields` / `get_stream_setting_index_fields` 取出该 stream 配的字段，调 `create_tantivy_index` 生成并上传，把 `index_size` 写回 `new_file_meta`。源码注释点明失败时的行为：它把 `merged_files` 打日志后**继续**，不让索引失败阻断数据落盘——`index_size` 留在文件清单里，为 0 就表示「这个文件没有索引」，查询侧据此回退到全扫描。

**存储分层的选择是继承的，不是重算的。** `publish_merged_output` 收一个 `storage_tier` 参数；`merge_files` 从 stream settings 里读出 `storage_type` 传下去。因此合并出来的文件落在和新数据同一层（热/冷），**不会因为合并把冷数据意外拉回热层或反之**。

## 关键取舍

**源码事实：** `generate_job_by_stream` 的三段判定顺序是「node 判活 → 抢锁 → 复查 node → 写 offset」，且 `job_end` 未过就返回；`job_range_end` 对 `Daily` 做 `offset - offset % day + day - 1`；`JobScheduler` 把 `Receiver` 包在 `Arc<Mutex<...>>` 里且通道容量为 1；续命周期 `ttl = max(60, job_run_timeout / 4)`；`MergeBatch::mode` 由调度侧决定；`merge_files` 的三个早退返回与 `records == 0` 的报错；`publish_merged_output` 有 `ensure!(compressed_size > 0)`；`generate_inverted_index` 失败不阻断数据发布；`OPEN_HOUR_MERGE_FILES = 12`（`incremental.rs`）是最近小时增量合并的阈值。

**架构推论：**
- **「意图持久化」的选择让 compaction 变成可重入的。** 作业写在表里，节点崩溃后另一个节点能接着干；offset 已推进说明这个窗口不会再被重复登记。代价是作业表本身成了关键路径上的状态，删作业表等于丢掉「已整理到哪」的记忆。
- **把 `node` 与分布式锁分开，是为了让「长期所有权」与「短期互斥」各用各的机制。** 锁不适合长持有（会阻塞其他 stream 的调度），字段不适合做互斥（不能原子抢占）。两者组合后，崩溃恢复靠 `check_running_jobs` 收割僵尸作业——**这是分布式系统里「租约 + 巡检」的经典写法**。
- **按小时切窗口是对「可预测小文件」的正面回应。** 写入侧每 `max_file_size_in_memory` 或 `max_file_retention_time` 就落一个文件（见 `a01`），一天下来一个活跃 stream 可能有几百个小文件。按小时窗口合并后，每个窗口产出一个大文件，**文件数从 O(写入次数) 降到 O(小时数)**。按天分区时再降到 O(天数)。
- **合并不做事务，靠「先写新文件再摘旧文件」的顺序保证不丢数据。** 新文件上传成功后才把旧文件从清单里摘掉；中途崩溃最多留下「新文件已在存储里但清单还指向旧文件」，此时旧文件仍在、数据仍可读，只是没变小。反过来的顺序（先摘再写）会真的丢数据。
- **索引重建放在合并里做，而不是独立作业。** 因为合并已经把所有输入文件读进内存、已经知道输出文件的字节边界，此时建索引最省一次 I/O。代价是索引质量依赖 `MergeMode` 的实现细节，且「只重编索引」这类操作必须伪装成「单文件重写」（这正是 `rewrites_single_file` 存在的理由）。

**而有一处主核明显更强：** 主核 `engine/db/` 的「整理」是**页级回收**：`txn/vacuum.c` 依据 MVCC 的可见性判定哪些元组已死，`storage/freelist.c` 维护可复用页，`storage/heap_compact.c` 在页内压实元组，整个过程在 pager 的锁保护下、在事务边界内完成，**任何一步失败都能回滚到前一个一致状态**。OpenObserve 的合并是**文件级替换**，没有回滚：新文件上传成功、旧文件从清单摘除，两者之间没有原子性保证，只能靠顺序（先写后摘）把「最坏情况」压到「白干一次」。主核能做到「合并中途崩溃 = 什么都没发生」，OpenObserve 只能做到「合并中途崩溃 = 数据还在，但小文件还留着，下次重来」。

## 源码落点

- `src/compaction/src/merge/job.rs` —— `job_range_end` 的小时/天对齐、`scheduling_level` 的动态分区判据、`job_range` 的「offset 即窗口首微秒」、`generate_job_by_stream` 的七步判定与锁内复查、`generate_old_data_job_by_stream` 的 `old_data_min_hours`/`old_data_max_days` 与 `job_offsets` 去重、`generate_downsampling_job_by_stream_and_rule`。
- `src/compaction/src/merge/file.rs` —— `merge_files` 的三个早退、`cache_remote_files` 的信号量限并发与 `skip_size`、schema 按 `hash_key` 去重后 `retain(all_fields)`、`Session` 的 `Memory` 存储与 `DATAFUSION_MIN_PARTITIONS`、`publish_merged_output` 的 `ensure!` 与「先缓存再上传」、`generate_inverted_index` 的失败不阻断。
- `src/compaction/src/worker.rs` —— `MergeBatch` 的 `mode` 字段注释、`MergeJob` 的 `holds_stream`、`JobScheduler` 的 `Arc<Mutex<Receiver>>` 与容量 1、续命任务的 `ttl`、`clear_running` 的释放时机、`MergeWorker` 与 `MergeSender`。
- `src/db/src/compact/files.rs` —— `get_offset`/`set_offset`/`get_offset_from_cache`、`CACHES` 本地缓存与 `sync_cache_to_db`、`reset_offset`、`delete_by_org`。
- `src/compaction/src/incremental.rs` —— `OPEN_HOUR_MERGE_FILES = 12` 与 `PENDING_FILES`、`incr_pending_file` 的增量计数。

未建页但相关：`src/infra/src/file_list/mod.rs` 的 `add_job`/`get_pending_jobs`/`check_running_jobs`（作业表的实现）、`src/compaction/src/classifier.rs`。

## 参考

- [OpenObserve 官方文档](https://openobserve.ai/docs/)
- [Apache DataFusion 官网](https://datafusion.apache.org/)
- [OpenObserve GitHub 仓库](https://github.com/openobserve/openobserve)
- [RocksDB Compaction 设计说明](https://github.com/facebook/rocksdb/wiki/Compaction)

## 与主核 / AI 的关系

主核 `engine/db/` 的整理发生在页与元组层、在事务与 pager 锁内；OpenObserve 的整理发生在文件层、靠作业表与 offset 推进。对照两者给 agent 五条工程启示：

1. **长持有与短互斥要用两种机制。** `node` 字段（长）+ 分布式锁（短）是这套调度的骨架。主核若要做跨进程的独占任务（比如「只有一个进程能跑 vacuum」），同样需要「租约字段 + 巡检收割」而不是「一直持锁」——持锁过久会把整条调度链拖死。
2. **「够不够老」必须是个显式判断，且判据来自窗口右边界。** `is_past_hour(job_end, now)` 用窗口的**右**边界而不是左边界，这个细节决定了「正在写入的窗口绝不会被合并」。主核的 checkpoint 若也有「只处理已封存的数据」这类判断，必须明确用的是哪一端。
3. **作业意图要落盘，不要只放内存队列。** `file_list_jobs` 让 compaction 可重入；内存队列在进程重启后等于把待办全丢，而丢掉待办会导致「offset 已推进但数据没合并」——**这类空转比报错更难发现**。agent 写后台任务时，先问「重启后这件事还会被记得吗」。
4. **快路径要有明确的绕过条件，而且这个条件本身要可命名。** `rewrites_single_file()` 是「单文件也可能需要重写」的正式表达，而不是在调用处写 `if files.len() > 1 || need_index` 这种散落条件。主核在 `heap_compact` 里「一个元组也要压实」这类场景同理：**让「为什么不能早退」变成一个函数**。
5. **「先发布后摘除」是可重入的最低要求。** `publish_merged_output` 先 `put_with_tier` 上传新文件，之后才由上层把旧文件从清单摘掉；`generate_inverted_index` 失败只打日志不阻断。这两条合起来保证「任何中途失败最多白干，不会丢数据」。agent 做任何替换型操作（改配置、换索引、迁移文件）都该按这个顺序。
