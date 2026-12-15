---
project: lancedb
feature: rte-write-lsm-single-shard
title: RTE 写路径：LSM 追加与单分片约束
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/merge/lsm.rs
    symbols: [enable_rte, disable_rte, lsm_dispatch_decision, LsmDispatch, LsmPlan, LsmMode, execute_lsm_merge_insert, resolve_input_shard, resolve_batch_shard, ShardWriterCache, lsm_merge_result]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [create_lsm_plan, reject_unsupported, pk_columns, build_read_context, base_scanner, plain_plan, exclusion_watermarks]
  - path: rust/lancedb/src/query.rs
    symbols: [use_rte]
  - path: rust/lancedb/src/query/wal_fusion.rs
    symbols: [with_pk_fallback, PkFusion]
  - path: rust/lancedb/src/table.rs
    symbols: [enable_rte, disable_rte]
---

# RTE 写路径：LSM 追加与单分片约束

## 先讲个场景

一个实时推荐系统每秒要写入上万条用户行为，如果每次 upsert 都重写整张表的数据文件，写放大和延迟都无法接受。开发者希望新写先落在「轻量追加层」里，读的时候把追加层与基准表合起来看，等后台攒够一批再收进基准表。LanceDB 把这条路径叫 RTE（real-time engine）：给表安装一个写规格（`enable_rte`），之后的 `merge_insert` 走 Lance 的 MemWAL 分片写入器（LSM 风格的追加），未收敛的数据位于活动/冻结的内存表与 SSTable 里，基准表保持不动。

这条路径有两个硬约束，源码里反复强调。第一，每次 `merge_insert` 调用只能落到一个分片——所有行必须按安装的分片规格路由到同一个 shard，跨分片直接报错。第二，读侧只支持有限查询形态（普通扫描、全文检索、向量检索），不支持的形态要么显式报错并要求 `use_rte(false)` 回退基准表，要么在混合检索碰到 `_rowid` 时走主键替代方案。本页讲清这两条约束从哪里来、写与读各自怎么走。Lance 内核的 MemWAL/SSTable 内部结构不在本仓，本页只写到 lancedb 的分派、校验、写入器调用与读计划交接处。

<figure class="wiki-viz" data-viz="lancedb-rte-write-lsm-layers" data-kind="layer-graph" data-title="追加写层与基准表各持一份数据的分层图"></figure>

## 一句话职责

`enable_rte` 给表安装 MemWAL 写规格，让 `merge_insert` 经 `lsm_dispatch_decision` 分派到单分片追加写入器；读侧 `create_lsm_plan` 把基准表、未收敛 SSTable 与内存表一起扫并按主键去重，不支持的形态报 `NotSupported` 并要求 `use_rte(false)`。

## 机制是什么

### RTE 是装上去的写规格，不是建表选项

`enable_rte(table, spec)` 给表安装一个 `RTEWriteSpec`，它选择三种分片策略之一：`bucket` 按标量列哈希分桶、`identity` 按标量列原值分片、`unsharded` 把所有写路由到单一分片。安装动作由 Lance 的 `InitializeMemWalBuilder` 完成——构造与校验分片规格都在内核里，lancedb 只负责选择策略、过守卫、调 `builder.execute()`。一张表只能带一个规格：已有时再装会报「an RTE write spec is already set on this table and cannot be changed」，因为已写入的 SSTable 都归在旧规格下。移除由 `disable_rte` 完成，它先 drain 并关闭缓存的写入器，确认 MemWAL 全部收敛进基准表，再 drop 掉 MemWAL 索引。

### 写规格装上前要过四道守卫

`enable_rte` 在安装前检查：① 表必须可写（`ensure_mutable`）；② 具名维护索引如果存在必须先查得到、再交给 `validate_maintained_indexes_with` 校验，无名集合不解析（它是 Lance 重建 MemTable 时重读的意图，后建的索引无需再调一次）；③ 表上不能有计算列或物化视图定义——未收敛层里的行对 refresh 不可见；④ 必须有未强制主键——RTE 的写与读都按主键解析行，没有主键的表即使装了规格也不可写。注意第③条的理由写得很清楚：未收敛层里的行在 refresh 时不可见，所以这两种结构不允许与 RTE 共存。

### 追加写层与基准表各持一份数据

装了规格之后，写不再进基准表，而是进 MemWAL 的分片写入器：活动与冻结的内存表、以及落盘的 SSTable。基准表保持不动，直到外部 compaction 把这些行收进去。读侧因此必须同时看三处：基准表、尚未收敛的 SSTable、会话内缓存写入器的内存表。`build_read_context` 从各分片的磁盘 manifest 组装快照，再用本会话 `ShardWriter` 的内存视图覆盖活动分片——这样连还没 flush 的写也能被读到。收敛的判据是「compaction 水位且被查询依赖的每个索引都追上」：`exclusion_watermarks` 取二者最小值，水位以下 SSTable 才被跳过。

### 单分片约束来自写入器的_cache 结构

`ShardWriterCache` 是每张表持一个打开写入器的缓存，放在 `DatasetConsistencyWrapper` 里，与数据集同生命周期、跨多次 `merge_insert` 复用。注释写得很直白：一个数据集一次只写一个分片；要把写路由到另一个分片，必须先通过 `close_rte_writers` 关掉当前写入器。`ShardWriter::put` 取 `&self`，所以缓存写入器上的并发 put 是安全的；`close` 会消费写入器，所以缓存项用 `RwLock<Option<ShardWriter>>` 包起来。写入器还记着 `dir_id`——别的进程可能 drop 并重建 MemWAL，留下绑定到旧目录的缓存写入器。这就是「一次调用只能一个分片」的结构性来源：不是人为限制，而是单个缓存写入器的固有属性。

<figure class="wiki-viz" data-viz="lancedb-rte-upsert-shard-machine" data-kind="step-machine" data-title="一次 upsert 在追加写层内的推进步骤"></figure>

## 数据结构长什么样

### 三种分片模式与 RTEWriteSpec

`RTEWriteSpec` 的三个变体分别带不同参数：`Bucket { column, num_buckets, writer_config_defaults, maintained_indexes }`、`Identity { column, ... }`、`Unsharded { ... }`。写入器配置默认值是一串键值对，最终交给 `shard_writer_config_from_defaults` 构造 `ShardWriterConfig`（它默认带 `SHARDING_SPEC_ID = 1`），可以覆盖 `enable_memtable` 等参数。分片规格里记录 transform 名："bucket"、"identity"、"unsharded"，`resolve_lsm_mode` 据此还原 `LsmMode`；bucket 还要求 `num_buckets` 参数存在且大于零，否则报运行时错误。

### LsmDispatch 与 LsmPlan

`lsm_dispatch_decision` 的产物是 `LsmDispatch`：要么 `Standard`（没有写规格适用，走标准 merge 路径），要么 `Lsm(LsmPlan)`。`LsmPlan` 装三样东西：`mode: LsmMode`、`dir_id: String`（目标 MemWAL 的目录 id）、`writer_config_defaults: HashMap<String, String>`。分派决策发生在源数据规范化之后、构造底层 `LanceMergeInsertBuilder` 之前，所以条件规范化与字段校验对两条路径都生效；区别只在最终交给谁写。

### LsmMode 的三种路由

`LsmMode` 有 `Bucket { spec }`（按桶分片，桶号来自评估器返回的 Int32）、`Identity { spec }`（按路由列原值编码成字节）、`Unsharded`（固定单一分片 id）。`SHARD_NAMESPACE` 是一个硬编码的固定 UUID，用来派生确定性的分片 id——写死是为了让派生结果跨进程稳定。`unsharded_shard_id()`、`bucket_shard_id(n)`、`identity_shard_id(&bytes)` 三个函数把路由结果转成 `Uuid`。

### 分片写入器的缓存槽

`ShardWriterCache` 的 `slot: RwLock<Option<(Uuid, Arc<ShardWriterEntry>)>>` 可能是空的（尚未打开写入器），也可能是 `(shard_id, entry)`。`ShardWriterEntry` 带 `dir_id` 与 `inner: RwLock<Option<ShardWriter>>`：`put` 取读锁调用写入器；`close` 取写锁把 `Option` 拿走，使后续 put 报「shard writer was closed before this write」。写入器与之配套的还有 `ShardManifestStore`、`WalTailer` 等 Lance 类型，用于扫描 manifest 与追 WAL 尾。

### 读侧的上下文结构

`build_read_context` 返回 `(Vec<ShardSnapshot>, HashMap<Uuid, InMemoryMemTables>)`：前者是每个分片的快照（当前代次 + 未收敛 SSTable），后者是活动分片与冻结分片的内存表。快照由 `snapshot_from_manifest` 构造，带 spec id 与 current generation，跳过水位以下的 SSTable。WAL-only 模式（`enable_memtable=false`）没有内存表，跳过 live-writer 快照——这也是 Lance 禁止在 WAL-only 模式下维护索引的原因，那种模式只有普通扫描能到读路径。

### 写入侧的常量与确定性派生

`merge/lsm.rs` 顶部一组常量把分片约定固定下来。`SHARDING_SPEC_ID = 1` 必须与 Lance 的 `InitializeMemWalBuilder` 一致，写入器配置默认带着它；三个 transform 名 `BUCKET_TRANSFORM = "bucket"`、`IDENTITY_TRANSFORM = "identity"`、`UNSHARDED_TRANSFORM = "unsharded"` 与 `NUM_BUCKETS_PARAM = "num_buckets"` 是 lancedb 与内核之间的字符串契约——`resolve_lsm_mode` 靠它们把落盘的规格还原成 `LsmMode`。`SHARD_NAMESPACE` 是一个写死的 UUID（`Uuid::from_u128(0x4c53_4d57_5249_5445_5f53_4841_5244_3031)`），用它派生的 bucket/identity 分片 id 因此跨进程稳定。这组常量解释了为什么分片规格装上后不能改：规格 id 与目录绑定，旧 SSTable 都归在它下面。

### 读侧快照的构造细节

`snapshot_from_manifest` 把一个 `ShardManifest` 变成 `ShardSnapshot`：先 `ShardSnapshot::new(shard_id)`，带上 manifest 的 `shard_spec_id` 与 `current_generation`，再遍历 manifest 里的 SSTable，跳过代次小于等于 compaction 水位的那些，把剩下的挂进快照。水位来自 `exclusion_watermarks`，它按分片取「compaction 水位与每个依赖索引 catch-up 水位的最小值」——注释强调不能少算任何一个索引，否则基准臂是 index-only 时那条 arm 会静默少返回行。注意这里的快照是「当前 + 尚未收敛」的集合，与基准表是并列关系而非替代关系。

### 结果投影的收尾

`restore_projection(plan, &query, &pk_columns)` 是 RTE 读计划的最后一步。Lance 为了去重会在内部把主键列追加进结果并保持在那里，而调用方的 `select` 未必请求了这些列；这个函数把没被请求的主键列丢掉，让输出列与查询投影严格一致。`with_pk_fallback` 那条 hybrid 分支也有对称的 `strip`（`PkFusion` 的方法），把代理 `_rowid` 与注入的主键列一并移除。两处「内部加列、返回前去掉」的设计说明：主键与代理 id 只是执行期的 join 材料，不是给用户的数据。

### 向量臂的过取因子

`LSM_OVERFETCH_FACTOR = 2.0` 是向量/FTS 臂的过取倍数。默认 1.0 时，一个因跨代次主键去重而被挡掉的候选会让源恰好取满 k、却返回少于 k 个活行；upsert 经常制造这种被挡候选，所以每路多取一些来填满结果页。这个常量是「去重发生在合并阶段」这一事实的直接后果——扫描器只在最后按主键挑新一代，前面各臂无法预知哪些候选会被挡掉。

<figure class="wiki-viz" data-viz="lancedb-rte-read-merge-sequence" data-kind="sequence-diagram" data-title="读请求先查追加层再合并基准表的时序"></figure>

## 怎么实现的

### 第一步：enable_rte 安装写规格

`enable_rte` 先 `ensure_mutable`，再取 dataset 看 `mem_wal_index_details().await?` 是否已存在——已存在就报不可改。接着处理维护索引：具名集合逐个查表上索引名，缺失报「maintained index '…' does not exist on this table; it has …」，存在则交给 `validate_maintained_indexes_with` 校验；无名集合不解析，让 Lance 每次重建 MemTable 时重读意图。然后 `checkout_latest()`、克隆数据集、查计算列与物化视图定义、查未强制主键，四道守卫全过后按 `RTEWriteSpec` 变体给 `initialize_mem_wal()` 构建器配 `bucket_sharding` / `identity_sharding` / `unsharded`，附加维护索引与写入器配置默认值，最后 `builder.execute().await` 完成安装并换句柄。

### 第二步：merge_insert 进入分派判断

表层 `merge_insert` 的 builder 配置完之后，`execute_merge_insert` 会调 `lsm_dispatch_decision`。它先看 `params.use_rte == Some(false)`——显式关掉就走标准路径，不管有没有规格。否则取 dataset 的 `mem_wal_index_details`：没有规格时，`use_rte(true)` 会报「use_rte(true) was set but the table has no RTE write spec」，未设置则回标准路径。有规格时继续三道校验：表的未强制主键不能为空；`on` 必须等于主键（或留空默认用主键）；`is_upsert_only` 必须为真——只开无条件的匹配更新 + 未匹配插入，不开源侧删除、不带任何条件。

### 第三步：解析分片模式

`resolve_lsm_mode(details)` 从 MemWAL 详情里取第一个分片规格，再取第一个字段，按 transform 名分派。bucket 模式解析 `num_buckets` 参数并要求大于零；identity 模式直接接受；unsharded 模式忽略字段。其他 transform 报运行时错误。解析出的 `LsmMode` 连同 `dir_id` 与写入器配置默认值装进 `LsmPlan`，作为写入阶段的路由依据。

### 第四步：收集并对齐整批输入

`execute_lsm_merge_insert` 先遍历 `new_data` 流，跳过空 batch；若输入含 Arrow JSON 字段就先 `convert_json_columns` 转成物理存储类型（包括 JSONB）；每个 batch 再经 `align_batch_schema` 对齐目标 schema，累加 `total_rows`。这一段在写任何东西之前完成，因为 `ShardWriter::put` 对批向量是原子的——任何在这里抛出的校验失败都不会留下半写状态。空输入直接返回 `lsm_merge_result(0)`，连写入器都不会取。

### 第五步：算出唯一目标分片

`resolve_input_shard` 遍历所有 batch，为每个非空 batch 调 `resolve_batch_shard` 得到分片 id；若 `validate_single_shard` 为假且已有一个 shard_id，后续 batch 直接跳过（只按第一行路由）。每个 batch 的结果与已见 id 比较，不一致就报「input batches route to multiple shards; each merge_insert call must target a single shard」。`resolve_batch_shard` 在校验模式下保留整批、否则只切第一行：bucket 模式用 `evaluate_lsm_shard_values` 评估规格，取第一个 Int32 桶号，逐行比对是否相同，不同就报「input row 0 hashes to bucket A but row N hashes to bucket B」并提示「pre-shard the input, or set validate_single_shard(false) to route by the first row only」；identity 模式把每行路由列编码成可比字节，逐行比对，不一致报「input rows have differing values for identity-sharding column」；null 路由值报「identity sharding does not support null routing values」。

### 第六步：取写入器并追加

解析出 shard_id 后，`shard_writer_config_from_defaults` 把默认配置转成 `ShardWriterConfig` 并塞进内存索引注册表。`table.dataset.shard_writer().writer_for_shard(dataset.as_ref(), &plan.dir_id, shard_id, config).await?` 取出（必要时打开）该分片写入器，随后 `writer.put(batches).await?` 一次原子追加整批。返回 `lsm_merge_result(total_rows)`——注意这里只有行数，插入/更新/删除的 breakdown 要等 compaction 才知道，所以结果里的 version 与各类 row 计数都是 0，只有 `num_rows` 是写入总行数。

### 第七步：读请求进入 RTE 路由

`create_plan` 决定读路径：表带写规格且查询没设 `use_rte(false)` 时，走 `create_lsm_plan`。它先 `reject_unsupported(&query)`，再检查句柄不是 time-travel 版本——钉住版本的句柄不能和活的 WAL manifest 混读，否则会看到请求版本之后写的行，报「cannot read from a time-traveled dataset version; set use_rte(false)」。接着取 MemWAL 详情、主键列、查询依赖的维护索引名，组装读上下文，再按查询形态分派到 `vector_plan`、`fts_plan` 或 `plain_plan`。

### 第八步：拒绝不支持的查询形态

`reject_unsupported` 是一个集中式守卫，逐项报 `NotSupported` 并附上统一的「set use_rte(false) to read the base table only (results will exclude un-compacted RTE data)」提示。被拒的形态包括：多个查询向量、向量+全文混合、按 `_rowid`/`_rowoffset` 的 take、`with_row_id`、reranker/hybrid、`order_by`、`scan_in_order(true)`、向量搜索的 `query_parallelism` / `search_effort` / 距离范围 / `use_index(false)`、向量或全文的 postfilter、动态列投影、Substrait 过滤器。`where` 过滤器**不**被拒——所有 arm 都经 `LsmScanner` 当预过滤器处理。向量侧额外有 `LSM_OVERFETCH_FACTOR = 2.0`：跨代次主键去重会挡掉一些候选，所以每路多取一些以填满结果页。

### 第九步：组装读上下文

`build_read_context` 先用 `exclusion_watermarks` 算每个分片的可丢弃水位（compaction 水位与所有依赖索引 catch-up 的最小值），再 `list_mem_wal_latest_shard_ids()` 拿分片 id，用数据集自己的 object store（不是新建 registry，否则会漏掉 `memory://` 与自定义注册存储）为每个分片建 `ShardManifestStore`，取最新 manifest 组装快照。最后用会话内缓存写入器的 `read_snapshot` 覆盖活动分片：它的 manifest 与内存表是权威的，能覆盖还没 flush 的写。WAL-only 模式跳过这一步，因为 `in_memory_memtable_refs` 在该模式会报错。

### 第十步：构造扫描器并合并三种 arm

`base_scanner` 用 `LsmScanner::new(dataset, snapshots, pk_columns).with_mem_wal_dir_id(dir_id)` 构造扫描器，把内存表按分片挂上，设置投影与过滤器（SQL 过滤器在客户端用 `SessionContext` 解析成表达式以便给出字段未找到的诊断，DataFusion 表达式直接透传，Substrait 报 NotSupported）。`plain_plan` 加 limit/offset 后 `create_plan`；`fts_plan` 要求单列且显式列，检查维护索引覆盖，否则拒绝；`vector_plan` 走向量 arm。三路最终都在 `LsmScanner` 内部按主键去重——新代次胜出——因此未收敛的数据也能被正确读到。

### 第十一步：时间旅行与 hybrid 的例外

RTE 路径上有两个「绕行」值得单列。其一是时间旅行：钉住版本的句柄不能混读活 WAL，`create_lsm_plan` 直接拒绝并建议 `use_rte(false)` 读基准表。其二是 hybrid 检索：向量与全文两腿要按 `_rowid` join，而 RTE 表拿不到稳定 `_rowid`；`with_pk_fallback` 先试正常路径，捕获包含「does not support with_row_id」的错误（与服务端约定的一句话，非错误码），若调用方显式要 `_rowid` 则报明确错误，否则记下这次拒绝并走 `PkFusion` 用主键拼代理 id。这两个例外说明 RTE 不是完全透明的：部分查询形态要以语义受限为代价换取实时可见性。

### 第十二步：关闭与收敛

`disable_rte` 先把缓存写入器 drain 并关闭，再 `ensure_mem_wal_merged` 检查每个分片的 SSTable 与 WAL 尾都已被基准表覆盖——否则 drop 索引会让未收敛行成为孤儿（后装的 MemWAL 会拿到新目录）。检查通过后才 drop `MEM_WAL_INDEX_NAME` 并换句柄。这一步与 `enable_rte` 的「不可改」互为呼应：规格一旦装上是持久状态，要么保持、要么先收敛再整体移除，不存在原地替换。

## 一次操作里数据怎么变

### 一次 upsert 的落点

写规格装上前，upsert 经标准 merge 路径产生新版本、重写受影响分片；装上之后，upsert 把行追加到 MemWAL 的分片写入器——活动内存表、冻结内存表或 SSTable——基准表的数据文件一字不动。版本层面，标准路径每次提交产生新版本；RTE 路径的 `lsm_merge_result` 返回的版本字段是 0，因为真正收敛要等 compaction。调用方如果用版本号做增量同步，必须知道自己走的是哪条路径。

### 未收敛数据怎么被读到

读到的数据 = 基准表 ∪ 未收敛 SSTable ∪ 会话内存表。三路结果按主键去重，新代次胜出。这意味着刚写一行、还没 flush，也能被本会话读请求看到——`read_snapshot` 用缓存写入器的内存视图覆盖了磁盘 manifest。其他会话的写若已 flush 到 SSTable，也会通过磁盘 manifest 被看到；若还在别人的内存表里，则本会话看不到，这是内存表的会话局部性决定的。`exclusion_watermarks` 保证已收敛且索引已追上的代次不会被重复读。

### 跨分片写为什么必须拒绝

假设一次 merge_insert 的两行分别路由到 bucket 0 与 bucket 1。写入器缓存一次只能绑定一个分片，要么静默丢掉另一分片的行（错误），要么打开第二个写入器（破坏「一个数据集一次写一个分片」的约定）。源码选择直接报错，并给出两条出路：预先按分片键切分输入，或设 `validate_single_shard(false)` 只按第一行路由（代价是其余行可能被写到与自身路由键不符的分片）。这个错误发生在写任何东西之前——输入收集、对齐、分片校验全部先于 `writer.put`——所以失败不会留下半批数据。

### 读侧不支持形态为什么宁可报错

如果静默回退到基准表扫描，未收敛的 RTE 行就不会出现在结果里，调用方会以为数据丢了。因此 `reject_unsupported` 宁可报 `NotSupported` 并明确提示「回退基准表会漏掉未收敛数据」，让调用方自己决定。`where` 过滤器之所以允许，是因为 `LsmScanner` 对所有 arm 统一做预过滤，语义能与标准扫描对齐。

## 关键取舍

### 追加写 vs 重写分片

RTE 用追加换写放大：新写不碰基准表分片，代价是读要合并三处、按主键去重，并接受部分查询形态不可用。这是典型的读复杂度换写吞吐，适合高频 upsert、读形态固定的场景。

### 强校验 vs 静默降级

两条硬约束（单分片、支持形态）都选择「报错 + 明确指引」而不是「尽量服务」。好处是不会产生看似成功但结果不完整的写/读；坏处是调用方必须理解约束并自己预处理输入或调整查询。这与 lancedb 其他地方「边界在计划期报错」的风格一致。

### 会话缓存写入器 vs 全局写入协调

写入器缓存放在数据集包装器里，让同一会话的连续 upsert 复用同一写入器、读能覆盖未 flush 的内存表。代价是不同会话的内存表互不可见，且别的进程重建 MemWAL 会让缓存写入器绑定到失效目录——源码用 `dir_id` 记录并处理这个情况。

## 边界与常见误解

- **RTE 结果里的 version 是 0**：`lsm_merge_result` 只有 `num_rows` 有效，插入/更新/删除 breakdown 与版本要等 compaction；拿它当提交版本做增量同步会出错。
- **「写完马上读一定能读到」只对会话内成立**：本会话写入器的内存表会覆盖读快照；别的会话未 flush 的内存表看不到。
- **跨分片报错发生在写之前**：输入收集、JSON 转换、schema 对齐、分片校验全在 `writer.put` 之前，失败不留半写；不要以为需要先清理再重试。
- **`validate_single_shard(false)` 不是万能开关**：它只按第一行路由，其余行即便哈希到别的桶也写到同一分片；要正确分片必须预切分输入。
- **不支持 `with_row_id`**：RTE 表没有稳定 `_rowid`，暴露的是 `_rowaddr`；hybrid 检索靠 `PkFusion` 拼代理 id 绕行，显式要 `_rowid` 的查询会被拒。
- **时间旅行与 RTE 不兼容**：钉住版本的句柄不能混读活 WAL，`create_lsm_plan` 会拒绝并建议 `use_rte(false)`；那条路读基准表，会漏掉未收敛数据。
- **装规格前必须有主键**：`enable_rte` 检查未强制主键，没有就报错；而且表上不能有计算列或物化视图——未收敛行对 refresh 不可见。
- **关闭规格要先收敛**：`disable_rte` 检查 SSTable 与 WAL 尾都已进基准表，否则拒绝 drop，防止未收敛行变成孤儿。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/merge/lsm.rs` | `enable_rte` / `disable_rte` | 规格安装与移除的四道守卫和收敛检查 |
| `rust/lancedb/src/table/merge/lsm.rs` | `lsm_dispatch_decision` / `LsmDispatch` / `LsmPlan` | 标准/RTE 分派与 upsert 形态校验 |
| `rust/lancedb/src/table/merge/lsm.rs` | `execute_lsm_merge_insert` / `resolve_input_shard` / `ShardWriterCache` | 输入收集、单分片校验与原子追加 |
| `rust/lancedb/src/table/query/lsm.rs` | `create_lsm_plan` / `reject_unsupported` / `build_read_context` | 读路由、形态拒绝与三处数据源组装 |
| `rust/lancedb/src/query.rs` | `use_rte` | 查询级显式关闭实时路径 |
| `rust/lancedb/src/query/wal_fusion.rs` | `with_pk_fallback` / `PkFusion` | hybrid 的 `_rowid` 绕行 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [LanceDB 实时写入文档](https://docs.lancedb.com/guides/)

## 与主核 / AI 的关系

RTE 写路径是「以读复杂度换写吞吐」的极端案例：主核 `engine/db/` 的事务写入追求强一致与即时可见，而这里用分层与去重把未收敛数据也纳入读结果，代价是查询形态受限、版本语义退化。理解这种取舍，才能判断某个场景该用哪条路径。

对 AI 工程而言有四个要点：高频 upsert 场景要预先按分片键切分输入，否则跨分片报错；消费 RTE 写结果时看 `num_rows` 而不是 version；需要 `_rowid` 或 hybrid 时要知道代理 id 绕行的存在与限制；需要钉住版本的历史读时必须关掉 RTE。把「写路径选择 + 读形态约束 + 收敛时机」三件事显式建模，agent 才能在高吞吐与结果正确性之间做出可靠选择。
