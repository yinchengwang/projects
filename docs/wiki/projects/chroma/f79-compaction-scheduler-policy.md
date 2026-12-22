---
project: chroma
feature: compaction-scheduler-policy
title: Compaction Scheduler 调度策略：按日志水位找候选，用完容量再登记占位
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/compactor/scheduler.rs
    symbols: [Scheduler, InProgressJob, SchedulerMetrics, schedule, schedule_internal, filter_collections, verify_and_enrich_collections, get_collections_with_new_data, add_oneoff_collections, is_job_in_progress, add_in_progress, succeed_job, release_job_without_penalty, fail_job, recompute_disabled_collections]
  - path: rust/worker/src/compactor/scheduler_policy.rs
    symbols: [SchedulerPolicy, SchedulerPolicyClone, LasCompactionTimeSchedulerPolicy, determine]
  - path: rust/worker/src/compactor/compaction_manager.rs
    symbols: [CompactionManager, start_compaction_batch, process_completions]
  - path: rust/log/src/sqlite_log.rs
    symbols: [get_collections_with_new_data]
  - path: rust/system/src/scheduler.rs
    symbols: [SchedulerTaskHandle]
---

# Compaction Scheduler 调度策略：按日志水位找候选，用完容量再登记占位

## 先讲个场景

你在一台 compaction 服务上看着十几个集合轮流有写入：有的每秒钟都在追加，有的半天才动一次。你不想开太多并发，于是设了 `max_concurrent_jobs = 2`。每隔一段时间，服务就应该挑出两个“最该合拢”的集合去干活；如果某个集合正在合拢，就不能再派一份；如果某个集合一碰就失败，试过 `max_failure_count` 次之后应当被自动冷处理；如果运维想强制重跑一个已经冷处理的集合，要有一条手工通道。

这些活儿没有写在任何一个“调度算法”函数里，而是分散在三处：`rust/worker/src/compactor/scheduler.rs` 里 1754 行的 `Scheduler` 负责收集候选、过滤、占位与回收；`rust/worker/src/compactor/scheduler_policy.rs` 里只有 113 行的 `SchedulerPolicy` trait 及唯一实现 `LasCompactionTimeSchedulerPolicy` 负责“从剩下的候选里按个数挑”；`rust/worker/src/compactor/compaction_manager.rs` 里的 `CompactionManager` 负责每个 tick 唤醒调度、把挑出来的 job 变成 future 送进通道、再把完成结果回灌给调度器。选题材料里提到的 `SchedulerTask` 并不是这里的一个结构体——`rust/system/src/scheduler.rs` 里只有 `SchedulerTaskHandle`，那是 chroma_system 的通用任务手柄，和 compaction 调度没有调用关系，读源码时要分清。

这一页要回答的是：一个 tick 里，一个集合从“日志里有新数据”到“被登记为进行中”要过哪几道筛选；为什么 `last_compaction_time` 在真正做决策时总是零；手工点名（one-off）和普通集合在容量分配上谁优先；失败计数与过期回收怎样避免一个坏集合把队列堵死。四张图分别给出队列与策略表的逐步差异、内存容器快照、对象指向关系以及一次 tick 的访问轨迹。

## 一句话职责

`Scheduler` 每个 tick 被 `CompactionManager::start_compaction_batch` 调用一次 `schedule()`，从日志服务与手工点名集合里挑出尚未满 `min_compaction_size` 的候选，按禁用名单、进行中表、成员分派与失败上限过滤富化后，用剩余容量先分配给 one-off 再把普通集合交给 `SchedulerPolicy::determine` 选出 `CompactionJob` 列表，并把入队者同步写入 `in_progress_jobs` 作为占位。

## 机制是什么

### 候选来源不是全量扫描，而是日志服务主动报“有新数据”

`schedule()` 的第一条实质动作是 `get_collections_with_new_data().await`：它调用 `Log::get_collections_with_new_data(self.min_compaction_size as u64)`。以本地 SQLite 日志实现为例，这条 SQL 在 `embeddings_queue` 上统计每个集合比 `max_seq_id` 记录的水位更靠后的行数，`HAVING COUNT(*) > min_compaction_size` 才返回，并按最早日志时间排序。也就是说，调度器根本不看“总共多少集合”，只看“哪些集合的新增量已经超过阈值”。`min_compaction_size` 是 Scheduler 构造时传入的 usize 字段，来自 `config.compactor.min_compaction_size`。

### one-off 集合绕过阈值，但绕不过禁用与进行中

`get_collections_with_new_data` 返回后，调度器会把 `oneoff_collections` 这个 `HashMap<CollectionUuid, DatabaseName>` 里的每个键包装成 `CollectionInfo { collection_id, topology_name, first_log_offset: 0, first_log_ts: 0 }`，并滤掉已经出现在日志结果里的集合（避免重复），再追加到列表尾部。这样手工点名的集合不必攒够 `min_compaction_size` 行日志就能进入候选。若日志查询本身失败，函数不返回空，而是返回这份 one-off 列表继续走下去，并打一条 error 日志。

### 禁用名单来自环境变量，每次调度前重读

`schedule()` 在拉候选前调用 `recompute_disabled_collections()`。它用 Figment 读取前缀为 `CHROMA_` 的环境变量，把 `__` 还原成 `.`，只认 `DISABLED_COLLECTIONS` 这一项，并兼容带 `COMPACTION_SERVICE.COMPACTOR.` 前缀的旧键名。解析成功就整体替换 `disabled_collections: HashSet<CollectionUuid>`，失败则保留旧值。这意味着停用集合是热生效的，不需要重启进程。

### 分派过滤先于 SysDB 富化，失败上限检查发生在富化里

`filter_collections(collections)` 先拿到 `memberlist.as_ref().unwrap()`——调用方 `schedule()` 已保证 memberlist 存在且非空，否则直接 return。它把每个成员的 `member_id` 交给 `assignment_policy.set_members`，然后对每个候选依次判：在 `disabled_collections` 中则 continue（若是 one-off 会额外 warn“one-off 也被禁用了”）；`is_job_in_progress` 为真则 continue；是 one-off 则直接保留，不看分派；否则 `assignment_policy.assign_one(collection.collection_id.0.to_string().as_str())`，得回本节点 `my_member_id` 才保留。这一层不需要访问 SysDB，便宜；SysDB 访问放在随后的 `verify_and_enrich_collections`。

### 富化里检查失败上限，也检查 SysDB 是否已经丢了集合

`verify_and_enrich_collections` 按 `topology_name` 分组、每组每批 1000 个 ID 查 `SysDb.get_collections`，错一整个 topology 就跳过那一组。对回来的每个 `Collection`，若 `compaction_failure_count >= self.max_failure_count` 且不是 one-off，就打日志忽略。one-off 被特意注释为“运维重试死信号集合的方式”，因此不受上限约束。对 SysDB 里找不到的输入 ID，会把该 ID 从 `oneoff_collections` 移除并插入 `deleted_collections`，等待 `CompactionManager` 通过 `drain_deleted_collections` 取走去做删除收尾。最后构造 `CollectionRecord`：`offset` 取 `collection.log_position + 1`，`first_record_time` 取 `info.first_log_ts`，`collection_version`、`collection_logical_size_bytes` 原样带过去，而 `last_compaction_time` 写死为 `Default::default()`；若 `log_position + 1 < info.first_log_offset`（SysDB 落后于日志服务）就打 error 并丢弃该记录，不会调 `require_repair`——修复标志由执行结果 `RequireCompactionOffsetRepair` 阶段触发。

### 先算剩余容量：已占的槽位不重复计入

`schedule_internal(collection_records)` 先 `job_queue.clear()`，再遍历记录分成 `oneoff_collections` 与 `regular_collections` 两堆（`record.database_name` 无法构造 `DatabaseName` 的直接 warn 跳过）。这里的 one-off 堆用的是记录里携带的数据库名。然后 `rem_capacity = max_concurrent_jobs.saturating_sub(in_progress_jobs.len())`。它是饱和减法，进行中数量超过上限时结果为零而不是 panic。容量也确实是消耗品：on one-off 从堆头 `take(rem_capacity)`，每取一个就 `rem_capacity -= 1` 并把该集合从 `oneoff_collections` 里移除；随后普通集合被喂给 `self.policy.determine(records.clone(), rem_capacity as i32)`，结果再 `truncate(rem_capacity)`，因为 trait 实现可能不守约。对没被选中的普通记录，打 info 日志“Max concurrent jobs reached”。

### 队列只记录本轮派发，占位表记录所有在跑

`schedule_internal` 末尾对 `job_queue` 中的每个 job 调 `add_in_progress(collection_id, database_name)`，插入键 `collection_id.into()`、值 `InProgressJob::new(job_expiry_seconds, database_name)`，其中 `expires_at = SystemTime::now() + Duration::from_secs(job_expiry_seconds)`。注释写明：此时不会再有人改队列，入队者一定会被合拢，所以可以安全登记。`start_compaction_batch` 紧接着取 `get_jobs()` 克隆逐个构造 `CompactionTask`；下一轮 `job_queue.clear()` 清掉旧队列，但 `in_progress_jobs` 不受影响，直到完成消息回来。

<figure class="wiki-viz" data-viz="chroma-cs-diff" data-kind="state-diff" data-title="一次调度 tick 前后：候选表、队列与进行中表的逐字段差异"></figure>

## 数据结构长什么样

### Scheduler 的字段

`Scheduler` 是 `pub(crate) struct`，总共十六个字段：`my_member_id: String` 存本节点 IP 作为成员标识；`log: Log` 与 `sysdb: SysDb` 两个服务句柄，前者查新数据，后者做校验与失败计数回写；`policy: Box<dyn SchedulerPolicy>` 与 `assignment_policy: Box<dyn AssignmentPolicy>` 两个 trait 对象；`job_queue: Vec<CompactionJob>` 用 `with_capacity(max_concurrent_jobs)` 预分配；`max_concurrent_jobs: usize` 与 `min_compaction_size: usize` 两个容量/阈值旋钮；`memberlist: Option<Memberlist>` 在收到 `MemberlistMsg` 前为 `None`；`oneoff_collections: HashMap<CollectionUuid, DatabaseName>`、`pending_oneoff_ids: Vec<CollectionUuid>`、`disabled_collections: HashSet<CollectionUuid>`、`deleted_collections: HashMap<CollectionUuid, Option<TopologyName>>`、`collections_needing_repair: HashMap<CollectionUuid, (DatabaseName, i64)>`、`in_progress_jobs: HashMap<JobId, InProgressJob>` 六张表；加上 `job_expiry_seconds: u64`、`max_failure_count: i32` 与 `metrics: SchedulerMetrics`。`pending_oneoff_ids` 专门保存上次 `add_oneoff_collections` 查 SysDB 失败的那批 ID，下一轮 `schedule()` 先重试；成功后不在表里的未知 ID 只 warn，不会一直挂着等。

### 三张探针对象

`CompactionJob` 只有三个字段：`collection_id: CollectionUuid`、`database_name: DatabaseName`、`tenant_id: String`。策略 trait 的签名正是围绕它：`determine(&self, collections: Vec<CollectionRecord>, number_jobs: i32) -> Vec<CompactionJob>`。`CollectionRecord` 来自 chroma_log，字段包括 `collection_id`、`tenant_id`、`database_name`、`last_compaction_time: i64`、`first_record_time: i64`、`offset: i64`、`collection_version: i32`、`collection_logical_size_bytes`；它比 `CollectionInfo`（日志服务返回的轻量结构，只有 ID、topology 名、首个日志偏移与时间戳）多了租户与版本信息。

### InProgressJob 与 JobId

`InProgressJob` 两个字段：`expires_at: SystemTime` 与 `database_name: DatabaseName`。键 `JobId` 是 `CollectionUuid` 经 `From` 转成的 newtype；因为一步调度对每个集合至多派一个 job，所以直接以集合 ID 作唯一键。`is_expired()` 用 `SystemTime::now() >= self.expires_at` 判断。`SchedulerMetrics` 持有三个 OpenTelemetry 仪器：`job_failure_count` 计数器 `compactor_job_failure_count`、`unpenalized_job_failure_count` 计数器 `compactor_unpenalized_job_failure_count`、以及 `unaddressable_jobs_count` 仪表 `compactor_unaddressable_jobs_count`。

### 策略 trait 与它唯一的实现

`SchedulerPolicy: Send + Sync + SchedulerPolicyClone`，靠辅助 trait `SchedulerPolicyClone` 的 `clone_box` 与 blanket impl 让 `Box<dyn SchedulerPolicy>` 可以 `clone`。仓库中实现它的只有 `LasCompactionTimeSchedulerPolicy {}`（空结构体，`#[derive(Clone)]`）。它的 `determine` 逻辑仅四步：`collections.sort_by_key(|a| a.last_compaction_time)`；`number_tasks = min(number_jobs, collections.len() as i32)`；对切片 `[0..number_tasks]` 逐个 `DatabaseName::new` 失败则 warn continue；构造 `CompactionJob` 压入 `tasks`。单元测试 `test_scheduler_policy` 用两个 `last_compaction_time` 分别为 1 和 0 的记录验证了 `number_jobs=1` 返回 0 那个、`2` 返回两个且 0 在前的顺序。

### 日志侧的 CollectionInfo 与候选语义

日志服务返回的 `CollectionInfo` 是轻量的四元组：`collection_id`、类型为 `Option<TopologyName>` 的 `topology_name`、`first_log_offset` 与 `first_log_ts`。对普通集合而言前两项来自 SQL 聚合：`first_log_offset` 是所有段水位 `max_seq_id` 的最小值（没有水位记录时按 0 算），`first_log_ts` 是队列中未消费记录里最早的 `created_at` 秒值乘十亿转成的纳秒时间戳。one-off 集合没有经过聚合，调度器在拼列表时直接填 `topology_name` 为数据库名解析出的拓扑（若数据库名带拓扑）、`first_log_offset: 0`、`first_log_ts: 0`。这两个 0 是哨兵值：富化时用 `first_log_offset` 做“SysDB 是否落后于日志”的比较，`0` 天然不会触发报警；而 `first_log_ts` 进入 `CollectionRecord.first_record_time` 后并不被策略使用。理解这层关系，就能明白为什么 one-off 集合即使一条新日志也没有也总能走到 `schedule_internal`。

### 富化后的 CollectionRecord 各字段从哪来

`CollectionRecord` 是策略层唯一能看到的输入。`collection_id` 取 SysDB 集合的主键；`tenant_id` 取 `collection.tenant`；`database_name` 取 `collection.database`（字符串，策略里再经 `DatabaseName::new` 校验成 newtype）；`first_record_time` 取日志侧 `info.first_log_ts`；`offset` 写成 `collection.log_position + 1`，注释说明这是“日志中第一条尚未被合拢的偏移”，编译后的 `CompactionJob` 三元组并不携带 `offset`，它由执行器在执行时重新从 SysDB 读取集合元数据；`collection_version` 取 `collection.version`；`collection_logical_size_bytes` 取 `collection.size_bytes_post_compaction`，即上次合拢后的逻辑大小。`last_compaction_time` 在这个版本里始终是 `Default::default()`，所以名字里那个排序意图在真实调度路径里没有生效——这一点前文已述，这里从数据结构角度再钉一遍。

### 环境变量驱动的 RunTimeConfig

`recompute_disabled_collections` 用 `figment::Figment` 读取环境变量，定义了一个只有 `disabled_collections: Vec<String>` 一个字段的 `RunTimeConfig` 结构体。键名规则是：取 `CHROMA_` 前缀、把 `__` 换成 `.`，只保留末段为 `DISABLED_COLLECTIONS` 的项；同时兼容两种写法——不带前缀的 `CHROMA_DISABLED_COLLECTIONS`，以及带旧前缀的 `CHROMA_COMPACTION_SERVICE__COMPACTOR__DISABLED_COLLECTIONS`。值期望是 UUID 字符串的列表，解析或 UUID 转换失败时保留旧的 `disabled_collections` 不变（`if let Ok(config)`），不会因为手误把停用名单清空。这个热重读发生在每个 tick 的 `schedule()` 里，意味着运维可以靠环境变量文件与进程管理器重载来即时停用某个狂暴写入的集合。

<figure class="wiki-viz" data-viz="chroma-cs-collection-state" data-kind="collection-state" data-title="Scheduler 四个内存容器在一次回收与再调度步骤中的内容"></figure>

## 怎么实现的

### 为什么策略叫“最后合拢时间”，但排序键实际全相等

`verify_and_enrich_collections` 给每条 `CollectionRecord` 的 `last_compaction_time` 都赋了 `Default::default()`，即 `i64` 的 0。于是 `sort_by_key` 的键全部相等，而 Rust 的 `slice::sort_by_key` 是稳定排序，原本的输入顺序被完整保留。这个输入顺序又来自所选的日志后端：SQLite 实现按 `first_log_ts` 升序返回；gRPC 日志后端可能按自身规则返回。换句话说，**实际被选中的“最旧”是日志服务返回顺序意义上的最旧，不是某个集合自己记录的上次合拢时间**。这一点在源码里是现状而非疏漏的暗示，读者若按名字理解成“按集合表里的 last_compaction_time 字段排优先级”就会读错。

### 为什么说“不会互相饿死”，又为什么不能说得太满

三类保护叠在一起：其一，日志服务只吐出有新数据的集合，安静集合不占每 tick 的候选名额；其二，每个集合在 `in_progress_jobs` 里占一格，已在进行中的被 `is_job_in_progress` 跳过，不会在同一集合上并发双开；其三，one-off 与普通各自独立计数，普通集合进入策略前用的是扣掉 one-off 后的余量。但源码并没有为普通集合之间做轮转指针或公平队列：若普通集合多于剩余容量，每 tick 都会按同一条日志服务顺序从头部截取，后面的集合只有在前面集合暂时没有新数据（不再出现在候选列表）或因失败达到上限被剔除时才会露头。所以“不会饿死”成立的前提是前序集合的新数据量会波动，而不是严格的公平性保证。

### one-off 的完整生命周期

从 `add_oneoff_collections(ids)` 开始：按 1000 个一批查 `SysDb.get_collections` 并核实存在性，查到合法 `DatabaseName` 的插入 `oneoff_collections`；查询失败则把整批追加到 `pending_oneoff_ids` 供下轮重试。下一轮 `schedule()` 开头若 `pending_oneoff_ids` 非空则先 `mem::take` 出来重试。被 `get_collections_with_new_data` 合并进候选后，在 `filter_collections` 里跳过 Rendezvous 分派（仍受禁用与进行中检查），在 `schedule_internal` 里排在最前 `take(rem_capacity)`，取中即从表里 remove，所以一个 one-off ID 只会被派一次。若 SysDB 已找不到集合，则在富化阶段从 `oneoff_collections` 清掉并登记到 `deleted_collections`。如果机器上没有其他成员，one-off 与普通其实没有分派区别；有多个成员时，这一通道的意义就是“本地手工触发，不按归属走”。

### 失败、过期与无惩罚释放

`is_job_in_progress` 命中一条已过期记录时，先 `fail_job(job_id).await` 再从表里删，返回 false 让该集合本轮重新具备资格；`fail_job` 会 remove 键、计数器加一，并用存下的 `database_name` 调 `sysdb.increment_compaction_failure_count(collection_id, &database_name)` 持久化失败数。`succeed_job` 只做 remove。`release_job_without_penalty` 见注释：某些失败（如依赖不可达，`ErrorCodes::Unavailable`）不是这个集合的错，若也计入，五次就会让它被 `verify_and_enrich_collections` 的 `>= max_failure_count` 条件永久挡在门外；因此它只移除进行中记录并给 unpenalized 计数器加一，不动 SysDB。CompactionManager 的 `process_completions` 负责分派：`Success` 调 succeed；`RequireCompactionOffsetRepair` 若 job id 匹配则 `require_repair` 后 succeed，不匹配则 fail；错误码为 `Unavailable` 走无惩罚释放；其余错误 `fail_job`。

### 两个容量指标的含义

`dropped_jobs_count` 累计两类溢出：one-off 堆长度减去余量、普通堆长度减去余量，用 `saturating_sub`，最后写入 `compactor_unaddressable_jobs_count` 仪表。注意这只是“因容量没有拿到槽位”的计数，不是“永久放弃”；普通集合在下一 tick 仍在候选里，one-off 则已经留在 `oneoff_collections` 等待下一轮余量。让这个仪表与 `compactor_job_failure_count` 区分开，才能看出是容量不够还是集合坏了。

### 队列被清空的时刻与交接的保证

`schedule()` 与 `schedule_internal()` 开头各清一次 `job_queue`。`CompactionManager` 若在上一 tick 发送 `CompactionTask` 时通道满（`compact_awaiter_channel` 有界），send 失败只打 error 并继续循环——此时该 job 已登记在 `in_progress_jobs`，没有被真正执行，只能等 `job_expiry_seconds` 过期后被 `is_job_in_progress` 以 fail_job 的方式回收。这是该设计已知的代价，也是 `job_expiry_seconds` 必须配置得比一次合拢耗时更长的原因。

<figure class="wiki-viz" data-viz="chroma-cs-relate" data-kind="graph-relate" data-title="CompactionManager、Scheduler 与两个 trait 对象的持有关系"></figure>

## 一次操作里数据怎么变

下面把一次 tick 当作观察对象，用一组设定好的数值（不是真实运行日志）追踪四个容器。

开始时：`job_queue = [Job(A), Job(B)]`，`in_progress_jobs = {JobId(A): expiry t0+job_expiry, JobId(B): expiry t0+job_expiry}`，`oneoff_collections = {C: db1}`，`disabled_collections = {E}`，容量上限为 2。A、B 是由上次调度登记的槽位，当时 `schedule_internal` 已在末尾把它们写入占位表。

第一步，`start_compaction_batch` 先调 `process_completions`，通道里恰有 A 的 `Success { job_id: A }`，于是 `succeed_job(A)` 把 `in_progress_jobs` 中的 A 移除。若这个 tick 到达的是 C 的失败，则要区分错误码：`Unavailable` 走 `release_job_without_penalty`，只移除；其他错误码走 `fail_job`，移除并回写 SysDB 的失败数。

第二步，`scheduler.schedule().await`：先清空 `job_queue`（A、B 两个旧槽位消失）；查 memberlist 非空；重读环境变量得到 `disabled_collections = {E}`；`get_collections_with_new_data(min_compaction_size)` 返回有新数据的集合列表（假设 D 已失败达到上限会在富化时被丢，F 被禁用会在过滤时被丢）；one-off C 以 `first_log_offset=0, first_log_ts=0` 并入。

第三步，`filter_collections` 把 E 和 F 剔除；对 D 的 `assign_one` 落在本节点、通过分派；对 C 跳过 `assign_one` 保留。此时列表含 C、D、……若干普通集合。`verify_and_enrich_collections` 按 topology 分批查 SysDB 拿回完整 Collection：D 的失败数若已达上限则被忽略，其它记录的 `last_compaction_time` 被赋 0，`offset = log_position + 1`，组装成 `CollectionRecord`；若某集合在 SysDB 中查不到，则从 `oneoff_collections` 删掉并写入 `deleted_collections`。

第四步，`schedule_internal`：`rem_capacity = 2.saturating_sub(1) = 1`（只剩 B 在进行中）。one-off 堆里 C 被 `take(1)` 命中，压入 `job_queue`，同时 `oneoff_collections.remove(C)`，`rem_capacity` 变成 0。普通集合列表原样传给 `policy.determine(records.clone(), 0 as i32)`，截取前 0 个，返回空；`truncate(0)` 后 `selected` 仍为空。`dropped_jobs_count` 把普通堆长度减去 0 记入 unaddressable 仪表。这就是余量为零时策略根本不会被“看见”任何普通集合的情形。

第五步，末尾把刚入队的 C 用 `add_in_progress` 写入 `in_progress_jobs`：键 `JobId(C)`，值 `InProgressJob { expires_at: now + job_expiry_seconds, database_name: db1 }`。`job_queue` 停在这里是 `[C]`。`start_compaction_batch` 接着取 `get_jobs()` 克隆，把每个 job 包成 `CompactionTask { job_id, future }` 送进 `compact_awaiter_channel`。A 已完成、出表；B 仍在占位；C 新入占位；D 等下一轮余量——下一轮如果 A 的槽位空出，普通集合就会被 `determine` 以 `number_jobs = 1` 截取，日志服务返回顺序最靠前的那条获选。

如果在最后一步不是 C 成功完成，而是 C 长时间没回音：下一个 tick 的 `is_job_in_progress(C)` 会看到 `now >= expires_at`，调用 `fail_job(C)` 累加一次失败计数并从 `in_progress_jobs` 删除，然后返回 false，使 C 在该 tick 里重新被视为空闲。上述五步全部在 `&mut Scheduler` 上顺序发生，没有并发竞争。

<figure class="wiki-viz" data-viz="chroma-cs-trace" data-kind="trace-path" data-title="一次 tick 的访问轨迹：每处判定的读数与去向"></figure>

## 关键取舍

**容量语义是“每 tick 可新派的数量”，不是“全局并行任务池”**。已进行的任务由 `in_progress_jobs` 跟踪，`max_concurrent_jobs` 只用来减去正在进行数得出本轮余量；队列本身并不等待容量释放，也不持久化。代价是通道发送失败或任务崩溃后，要等过期时间回收，且这一期间的槽位被占着。

**one-off 优先于普通集合**。手工请求被当作运维操作对待：绕过失败上限、绕过成员分派、占用余量在先。好处是能立刻重试死信号集合；代价是若手工请求很多，普通集合本 tick 可能一个都分不到。

**策略层极薄，trait 存在但只有一个实现**。`SchedulerPolicy` 把“挑哪几个”的可替换点留了出来，`LasCompactionTimeSchedulerPolicy` 的行为在 `last_compaction_time` 恒为零时实际退化为“保持日志服务返回顺序、取前 N 个”。语义上这给未来引入真实优先级留下接口，现状上没有按大小、按版本差距等更复杂排序的资源。

**过滤在 SysDB 富化之前完成**。禁用、进行中与分派都是纯内存/策略运算，便宜，可在访问 SysDB 前砍掉大部分候选；代价是 doc 里“失败数超限的集合会被忽略”发生在更后的富化步骤，两者顺序不应混淆。

**失败区分“集合的错”和“节点的错”**。`Unavailable` 不惩罚集合，避免了共享依赖短暂不可用导致的永久死信；这要求错误码由执行层准确表达，若节点故障被归成别的错误码仍会消耗集合的重试预算。

## 边界与常见误解

- **误解：调度按各集合的 `last_compaction_time` 排序，久未合拢的先做。** 源码中 `verify_and_enrich_collections` 把每条 `CollectionRecord` 的 `last_compaction_time` 写成 `Default::default()`（0），从真实 SysDB 集合值得到的输入里全相等；稳定排序因而保持原序，实际顺序取决于日志服务返回顺序（SQLite 日志实现按 `first_log_ts` 升序）。
- **误解：共有某个 `SchedulerTask` 结构体参与排队。** `rust/system/src/scheduler.rs` 里的 `SchedulerTaskHandle` 是通用任务系统句柄，compaction 调度的数据结构只有 `Scheduler`、`InProgressJob`、`CompactionJob` 与策略 trait。
- **误解：一次合拢最多做 `max_concurrent_jobs` 的规模，或按大小决定合拢体量。** `max_concurrent_jobs` 是每 tick 新派发的 job 数量上限；合拢多少段、合并成多大由后续的 `CompactOrchestrator` 决定，调度器只看集合粒度与 `min_compaction_size`。
- **误解：被忽略的死信号集合永远无法恢复。** `verify_and_enrich_collections` 只在 `compaction_failure_count >= max_failure_count` 且该集合不在 `oneoff_collections` 时忽略；手工 one-off 不受上限约束，正被注释为运维重试手段。而 `Unavailable` 错误走 `release_job_without_penalty`，本就不计入失败上限。
- **误解：one-off 绕过一切过滤。** 它仍受 `disabled_collections` 与 `is_job_in_progress` 约束，`filter_collections` 对禁用 one-off 还专门打 warn；且受容量限制，余量不够时留待下轮。
- **误解：存在本页可找到的公平轮转机制，保证普通集合轮流获选。** 源码没有轮转游标，普通集合多于余量时每 tick 都按同一输入顺序从头部截选。

## 源码落点

| 关心什么 | 去哪看 |
|---|---|
| `Scheduler` 字段、`schedule` 主流程、`schedule_internal` 容量计算 | `rust/worker/src/compactor/scheduler.rs` 的 `Scheduler`、`schedule`、`schedule_internal` |
| 过滤顺序与分派 | `rust/worker/src/compactor/scheduler.rs` 的 `filter_collections`、`is_job_in_progress` |
| SysDB 富化、失败上限与 `deleted_collections` | `rust/worker/src/compactor/scheduler.rs` 的 `verify_and_enrich_collections` |
| 失败/成功/无惩罚释放与指标 | `rust/worker/src/compactor/scheduler.rs` 的 `succeed_job`、`fail_job`、`release_job_without_penalty`、`SchedulerMetrics` |
| 策略 trait 与唯一实现 | `rust/worker/src/compactor/scheduler_policy.rs` 的 `SchedulerPolicy`、`LasCompactionTimeSchedulerPolicy` |
| tick 唤醒、任务送通道、完成回灌 | `rust/worker/src/compactor/compaction_manager.rs` 的 `start_compaction_batch`、`process_completions` |
| 日志服务的“有新数据”查询 | `rust/log/src/sqlite_log.rs` 的 `get_collections_with_new_data` |

## 参考

- [Chroma 源码仓库：compactor 目录](https://github.com/chroma-core/chroma/tree/main/rust/worker/src/compactor)
- [Chroma 源码仓库：scheduler_policy 文件](https://github.com/chroma-core/chroma/blob/main/rust/worker/src/compactor/scheduler_policy.rs)
- [Chroma 源码仓库：log crate](https://github.com/chroma-core/chroma/tree/main/rust/log/src)

## 与主核 / AI 的关系

这一页讨论的是 Chroma Rust 写路径里“何时合拢”的调度面。对向量数据的写入方而言，它决定了一个集合多久之后才会被合拢进索引版本，从而影响查询看到的持久化状态；对运维而言，它给出了 `min_compaction_size`、`max_concurrent_jobs`、`job_expiry_seconds`、`max_failure_count` 与禁用名单等开关的准确位置。真正把旧段与新日志读出来、写出新段的脏活不在调度器里，而是下一页 `CompactOrchestrator` 的内容；调度器只负责把 `CompactionJob` 三元组交给它。
