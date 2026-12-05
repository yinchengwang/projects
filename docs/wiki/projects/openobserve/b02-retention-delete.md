---
project: openobserve
feature: retention-delete
title: 保留期删除与延迟清理
page_type: feature
schema_version: 1
refs:
  - path: src/compaction/src/retention.rs
    symbols: [generate_retention_job, delete_by_date, delete_from_file_list, level_prune_cutoff]
  - path: src/compaction/src/deleted.rs
    symbols: [delete, drain, pause_before_removal]
  - path: src/db/src/compact/retention.rs
    symbols: [process_stream, is_deleting_stream]
  - path: src/compaction/src/lib.rs
    symbols: [run_retention, run_delay_deletion]
---
## 一句话职责

这条机制负责把「已经超过保留期的时间区间」从**文件清单**里摘掉，再在之后某个时刻把对应的**对象存储文件**真正删掉。它分两段：`retention` 生成删除任务并按天删清单，`deleted` 做延迟的物理删除。它不负责合并（那是 `b01-compaction-merge`），也不负责压缩编码。它要回答的问题是：**哪些小时/天已经过期、清单里的行怎么删、删完之后对象什么时候能安全消失。**

## 机制是什么

删除被拆成「逻辑删除」与「物理删除」两个阶段，中间隔着文件清单表。

**第一阶段：算过期区间，按天登记。** `generate_retention_job` 的输入是 `lifecycle_end`（保留期边界）、org/stream 标识、以及 `extended_retentions`（扩展保留期，一段段 `TimeRange`）。它先求该 stream 的**最早日期**：从 `file_list` 里 `get_min_date(...)` 取，若 `cfg.compact.file_list_dump_enabled` 打开还要跟 dump stream 的 `get_min_date` 取更早的那个——注释写明了理由：dump 是清单的转储，可能比主表记得更早。把最早日期拼成 `"{min_date}/00/00+0000"` 解析成时间，若 `created_at >= lifecycle_end` 就直接返回（这个 stream 的数据都还在保留期内）。然后算出「最后一个仍保留的时刻」`last_retained_time = lifecycle_end - extended_data_retention_days`，构造原始删除区间 `[created_at, lifecycle_end)`，再用扩展保留期做减法得到最终要删的若干区间。

**按天切分由 `generate_deletion_dates` 做。** 它把 `[start, end)` 按 `day_micros(1)` 一天天往前走，**只输出被完整覆盖的天**——条件是 `start + day_micros(1) <= end`，所以末尾那个不完整的半天不会成为独立任务。源码注释：`only for the days fully covered by the range, the day end falls into is still within the retention period`。每一天输出一对 `("%Y-%m-%d", "%Y-%m-%d")`，即左闭右开的日期串。

**第二阶段：删清单行。** `delete_by_date(org_id, stream_type, stream_name, (start_date, end_date))` 先 `file_list::query(...)` 出这个日期范围内的文件，然后 `delete_from_file_list` 把行删掉。删完之后还有一步容易被忽略：`prune_partition_time_level` —— 它把 `settings.partition_time_level.changes` 里「只描述已被删掉的那些天」的记录摘掉，并且注释特别强调：`a whole-settings write must start from what is stored, not from a cached copy`，所以它用 `infra::schema::get_from_db(...)` 而不是缓存。剪枝的截止点由 `level_prune_cutoff` 算：`retention_days <= 0` 返回 `None`（无保留期概念），否则取 `min(extended_retention_days 的最小 start, now - retention_days * day)`——**扩展保留期若比基础保留期更早，就以更早的那个为准**，否则会把还有效的分区级别历史剪掉。

**第三阶段：延迟物理删除。** 文件清单里有 `file_list_deleted` 表，`query_deleted(org_id, time_max, BATCH_SIZE)` 取待删行（`BATCH_SIZE = 10000`）。`deleted::delete(org_id, time_max)` 是宽松模式，`deleted::drain(org_id, time_max)` 是严格模式。两者走同一个 `delete_batch(org_id, time_max, strict)`，区别在错误处理：宽松模式忽略「not found」（文件已删或派生对象从未写过），严格模式失败就保留行、下次重试。

**严格模式的开关不只看参数。** `delete_batch` 里有一行关键的重新判定：`let strict = strict || is_org_deleting(org_id).await?;` —— 源码注释解释：`Read after the query, so rows queued by the org's cleanup always meet strict deletion`，即**组织正在被整体删除时，任何批次的删除都必须按严格模式走**，不能因为调用方传了宽松就放过错误。

**「这个 stream 正在被删」是一张分布式可见的缓存表。** `db::compact::retention` 的 `mk_key` 拼出 `{org}/{stream_type}/{stream_name}/{date_range}`（无 range 时是 `all`），`db::put("/compact/delete/{key}", node, ...)` 写入，`process_stream` 把它标成「某节点在处理」，`is_deleting_stream` 查本地缓存 `deleting_streams`，`delete_stream_done` 收尾时同时删 db 键与缓存。`delete_stream` 里还有一个一小时去重：若缓存里有值且 `value + hour_micros(1) > now_micros()` 就返回 `(db_key, false)`——**同一个 stream 同一小时内不重复创建删除任务**。

## 怎么实现的

**「生成任务」与「执行任务」是两个独立的入口，被不同的定时器驱动。** `run_generate_retention_job` 只调 `retention::generate_jobs()`；`run_retention` 从 `db::compact::retention::list()` 取已登记的任务并执行。任务键的形状是 `{org}/{stream_type}/{stream_name}/{retention}`，其中 `retention` 字段要么是字符串 `all`（整 stream 删除），要么是 `start,end` 一对日期。`run_retention` 的注释解释了为什么用**整条 job 字符串**而不是 stream 名去算一致性哈希：`here we use job to get the compactor node, so that we can use different compactor for different job of same stream`——同一个 stream 的不同日期区间可以落在不同节点上并行删。

**节点归属靠一致性哈希，不靠锁。** `get_node_from_consistent_hash(&job, &Role::Compactor, None)` 算出应该由谁做，若 `LOCAL_NODE.name != node_name` 就 `continue`——**没有抢锁、没有心跳，只有「算出是谁就是谁」**。这与 `b01` 的合并路径形成对比：合并要长期持有 stream（有 `node` 字段与锁），删除不需要，因为每一天的任务是幂等的（删同一批清单行两次，第二次删到 0 行）。

**`generate_jobs` 的入口有一道「允许小时」闸门。** 若 `cfg.compact.retention_allowed_hours` 非空，就取当前 UTC 小时，只在这些小时里生成保留期作业，否则直接 `return Ok(())` 并打日志。这是一个**运维旋钮**：让删除集中在业务低峰跑，避免与合并抢 I/O。它同时也把「删除风暴」摊平了——如果一小时一次的定时器每轮都删全量过期数据，那么打开这个配置后每天只有少数几个小时真正在做删除。

**跳过不该删的 stream 用的是白名单式列举。** 遍历 `db::schema::list_all_streams_grouped()` 后先判断 `stream_type == EnrichmentTables || stream_type == Filelist` 就 `continue`，注释写明：`skip data retention for enrichment tables and filelist`——**富化表是配置数据不是遥测数据，文件清单自己也不能被自己删掉**。另外 `run_generate_job` 里还有一层 `BLOCKED_ORGS` 检查，被拉黑的 org 直接跳过。

**过期判定的最后一道快速通道是缓存统计。** `generate_stream_job` 拿到 `retention_end` 之后先算 `retention_end_micros - retention_end_micros % day_micros(1)` 作为「保留期边界那天的零点」，再用 `infra::cache::stats::get_stream_stats(...)` 的缓存统计判断「这个 stream 有没有比边界更老的数据」，没有就跳过、一次数据库调用都不发。注释写得很直白：`quick check with the cached stream stats, if the stream has no data older than the retention boundary we can skip it without any db call`。

**物理删除有分批、错峰、可暂停三个控制点。** 分批是 `BATCH_SIZE = 10000`；错峰是 `OrgLifecycleGuard::acquire(org_id)` —— 宽松删除在「删行」前拿这个 guard，删完 `release`，注释解释：`Lenient deletes may have swallowed errors: decide and remove while no deletion can start`，即**在删除行的这段临界区里不允许组织级清理插入**；可暂停是 `REMOVAL_PAUSE` 全局 `Mutex<Option<RemovalPause>>` 与 `pause_before_removal(org_id)`，返回 `(reached_rx, resume_tx)` 一对 oneshot——这是给测试用的钩子（注释：`Test hook, debug and release-ci builds`），能在「即将从对象存储删」这一刻卡住，验证「删到一半崩溃会怎样」。

**「找不到」在两种模式下含义不同。** `delete_from_storage` 的注释是关键：严格模式下 `storage::del_strict` 已经跳过缺失对象，所以此时「not found」只可能来自存储本身的问题；宽松模式下 `storage::del` 的「not found」可以安全忽略。代码是 `if let Err(e) = deleted && (strict || !e.to_string().to_lowercase().contains("not found"))` —— **用错误消息字符串判断「not found」是这个实现里最脆弱的一处**，换存储后端时这段要跟着改。

**延迟删除的存在理由是不让「删清单」与「删对象」在同一事务里。** `run_delay_deletion` 是独立入口，只处理 `file_list_deleted` 里的行。这样「过期了」与「对象没了」之间有一段缓冲：读请求若还持有旧的文件清单快照，对象仍在；等清单行被读到的人全部释放之后，物理删除才发生。

## 关键取舍

**源码事实：** `generate_deletion_dates` 只输出 `start + day_micros(1) <= end` 的整天；`generate_retention_job` 在 `file_list_dump_enabled` 时把主表与 dump stream 的最早日期取更早者；`level_prune_cutoff` 在 `retention_days <= 0` 返回 `None`，否则取 `min(extended_retention_days 最小 start, now - retention_days * day)`；`delete_batch` 里 `strict = strict || is_org_deleting(org_id)`；`delete_from_storage` 用 `e.to_string().to_lowercase().contains("not found")` 判缺失；`BATCH_SIZE = 10000`；`delete_stream` 有一小时去重窗口；`run_retention` 用整条 job 字符串做一致性哈希；`generate_jobs` 支持 `retention_allowed_hours` 闸门并跳过 `EnrichmentTables`/`Filelist`。

**架构推论：**
- **两级删除是对「不可逆操作」的标准防御。** 清单行可恢复（重新插入即可），对象删除不可恢复。把两者拆开、中间隔一段时间，等价于给「误删」留了一个观察窗。代价是需要 `file_list_deleted` 这张表与两套定时器。
- **按天切任务让删除天然可并行、可重试。** 一天的删除是幂等的（删 0 行与删 N 行都算成功），所以一致性哈希可以把同 stream 的不同天分到不同节点。若按「整个过期区间」做任务，一次失败就要全量重来。
- **`extended_retention_days` 让「某些天留久一点」不需要额外表。** 它是一段段 `TimeRange`，用区间减法在删除范围里挖洞。这比「每天一行配置」省空间，代价是算法复杂（`generate_deletion_dates` 要处理不完整的头尾天）。
- **允许小时 + 分批 + 暂停钩子，三个旋钮都在「别把系统打挂」上。** 删除是纯 I/O 密集且不可中断（删一半的对象不会回来），所以宁可慢也要可控。相比之下合并可以随时中断（最坏白干），这就是为什么合并没有「允许小时」而删除有。
- **`is_deleting_stream` 的缓存写在 `db` 里而不是本地内存，是为了让所有节点看到同一状态。** 写入时用 `db::put`、读的时候先看本地缓存，是典型的「分布式状态 + 本地加速」。一小时去重窗口也是这个结构的一部分——它让「用户连点两次删除」不会产生两个任务。

**而有一处主核明显更强：** 主核 `engine/db/` 的删除是**事务内的逻辑删除**：`db_delete` 在页内把元组标记为已删、写 WAL（`WAL_DELETE` 带 before 镜像），MVCC 可见性在 `txn/mvcc.c` 里统一判定，物理回收交给 `txn/vacuum.c` 在无人可见时做。**「删了但还能回滚」这件事在内核里是结构性的**——只要事务没提交，旧元组对所有读者的可见性不变。OpenObserve 的删除没有事务边界：它删的是文件清单行，删完那一刻所有读者就看不到这批文件了；虽然有「对象延迟删除」缓冲，但那只是**时间上的缓冲**，不是**可见性上的回滚**。主核能说「这个删除被撤销了」，OpenObserve 只能说「这个对象还没被物理删掉，也许还能人工救回来」。

## 源码落点

- `src/compaction/src/retention.rs` —— `generate_jobs` 的 `retention_allowed_hours` 闸门与 `EnrichmentTables`/`Filelist` 跳过、`generate_stream_job` 的 `retention_end` 与缓存统计快判、`generate_retention_job` 的最早日期（含 dump stream 比较）与扩展保留期区间减法、`generate_deletion_dates` 的整天条件、`delete_by_date` 与 `delete_from_file_list`、`prune_partition_time_level` 与 `level_prune_cutoff`、`delete_all`。
- `src/compaction/src/deleted.rs` —— 模块文档 `Delayed deletion of compacted files.`、`BATCH_SIZE = 10000`、`REMOVAL_PAUSE` 与 `pause_before_removal`、`delete`（宽松）/`drain`（严格）、`delete_batch` 的 `strict || is_org_deleting`、`OrgLifecycleGuard` 的临界区、`delete_from_storage` 的 `not found` 判定、`drop_unreachable_rows`、`metrics_index_key`（索引文件跟着一起删）。
- `src/db/src/compact/retention.rs` —— `mk_key` 的四段键、`delete_stream` 的一小时去重、`process_stream` 的节点标记、`is_deleting_stream` 的缓存查询、`delete_stream_done` 的双删、`list`/`cache`/`watch`。
- `src/compaction/src/lib.rs` —— `run_generate_retention_job`（只生成）、`run_retention`（取列表并执行，用整条 job 做一致性哈希）、`run_delay_deletion`、`run_generate_job` 的 `BLOCKED_ORGS` 检查。

未建页但相关：`src/db/src/file_list/mod.rs` 的 `query_deleted`/`list_deleted`/`remove_deleted_unless_org_deleting`、`src/db/src/compact/organization.rs` 的组织级清理。

## 参考

- [OpenObserve 官方文档：数据保留与存储](https://openobserve.ai/docs/)
- [OpenObserve GitHub 仓库](https://github.com/openobserve/openobserve)
- [PostgreSQL 官方文档：VACUUM](https://www.postgresql.org/docs/current/sql-vacuum.html)
- [Apache Parquet 文件格式规范](https://parquet.apache.org/docs/file-format/)

## 与主核 / AI 的关系

主核 `engine/db/` 的删除在事务与 MVCC 之内、物理回收在 `vacuum` 与 `freelist` 之间；OpenObserve 的删除在文件清单与对象存储之间、靠两级延迟。对照两者给 agent 五条工程启示：

1. **不可逆操作要拆成「可回滚的记账」与「不可回滚的执行」两段。** 清单行删除可重做，对象删除不可逆；把两者分开、中间留时间窗，是这类系统的通用写法。主核的 `vacuum` 也遵循同一形状：先在 `txn` 里判定死元组（记账），再在 `freelist` 里归还页（执行）。agent 做任何「删数据」的功能，先问「哪一半可以反悔」。
2. **幂等性是分片并行的前提。** 删除按天切分，所以同一个 stream 的不同天能分到不同节点、失败重试也不用去重。主核若要把 `vacuum` 分片，同样需要「按页 id 分片、每片幂等」这个性质，而不是「按时间分片但每片依赖上一片状态」。
3. **严格/宽松两种错误策略要能动态升级，不能只由调用方决定。** `strict = strict || is_org_deleting(org_id)` 是这条的落点：语境（组织正在被删）比参数更权威。主核的 `db_close`/`db_recover` 若也有「宽松模式」，必须在检测到「库正在被销毁」时自动升级为严格。
4. **用错误消息字符串判语义是最脆弱的一处，要显式承认。** `contains("not found")` 在换存储后端时会静默失效——它不会报错，只会把「文件不存在」当真实错误、或者把真实错误当不存在。agent 遇到这类代码必须在注释里标出来（这段注释就标了），并在有类型化错误可用时优先用类型。
5. **「保留期」是层层兜底的：全局配置 → 组织默认 → stream 设置 → 扩展区间。** `level_prune_cutoff` 取 `min(extended_start, retention_cutoff)` 正是「宁可多留」的表达。主核的 `#define` 型配置若也要支持分层覆盖，必须明确「哪一层取 min、哪一层取 max」，否则覆盖顺序会让最保守的那层失效。
