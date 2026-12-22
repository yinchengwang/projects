---
project: qdrant
feature: quota-manager-memory-disk-gates
title: 配额 QuotaManager：内存与磁盘两道闸
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/quota/manager/mod.rs
    symbols: [QuotaManager, load_or_init, set_config, status]
  - path: lib/shard/src/quota/manager/enforce.rs
    symbols: [QuotaManager, check_update, check_capacity, exceeded, ExceededVerdicts, threshold]
  - path: lib/shard/src/quota/manager/measure.rs
    symbols: [QuotaManager, DiskFit, fits_on_disk, available_bytes, disk_capacity_bytes]
  - path: lib/shard/src/quota/meter.rs
    symbols: [Meter, reusable, MEASUREMENT_TTL]
  - path: lib/shard/src/quota/config.rs
    symbols: [QuotaConfig, QuotaLimits, DEFAULT_RELEASE_MARGIN_PERCENT]
  - path: lib/shard/src/quota/check.rs
    symbols: [Resource, percent_of]
  - path: lib/shard/src/quota/manager/store.rs
    symbols: [Store, QUOTA_CONFIG_FILE]
  - path: lib/storage/src/content_manager/toc/mod.rs
    symbols: [update_quota_config]
  - path: lib/storage/src/content_manager/mod.rs
    symbols: [ConsensusOperations, SetQuotaConfig]
  - path: src/actix/api/quota_api.rs
    symbols: [get_quotas, update_quotas, collect_peer_usage]
  - path: lib/collection/src/shards/replica_set/update.rs
    symbols: [ShardReplicaSet, update_impl]
  - path: lib/shard/src/operations/mod.rs
    symbols: [CollectionUpdateOperations, consumes_quota]
---

# 配额 QuotaManager：内存与磁盘两道闸

## 先讲个场景

一个三节点的 Qdrant 集群里，某个节点的磁盘快满了。这时新的 upsert 涌进来，如果不加任何限制，每个点写进 WAL 和段文件都会继续吃掉最后那点磁盘，直到 filesystem 写失败或进程被杀，这个节点连同它上面的其他分片一起崩掉。另一台节点上的内存也快到顶了——jemalloc 的驻留内存随着段加载和查询缓存慢慢爬升，主机开始 swap，延迟雪崩。

Qdrant 给出的答案不是"自动扩容"，而是两道**进程级**的闸：内存使用率超过阈值就拒绝消耗内存的更新，磁盘使用率超过阈值就拒绝消耗磁盘的更新。"集群级"指的是配置由 Raft 共识统一下发到所有节点，每个节点用同一套阈值执行；而**测量和判定是节点本地的**——内存、磁盘是这台机器的资源，别的节点未超限不代表这台没超。这一页讲 QuotaManager 怎么做这三件事：读配置、量读数、判闸门，以及为什么读写路径的检查点放在入口而不是段里。

## 一句话职责

QuotaManager 持有节点的内存与磁盘两个百分比阈值，以带滞回的判定决定当前节点此刻是否还接受消耗资源的写操作；超过阈值就拒，回落到阈值以下一个"释放余量"才恢复接受。

## 机制是什么

### 配置从哪来：设置值作为初值，配额文件覆盖

`QuotaConfig` 来自存储设置里的 `quotas`（对应配置文件里的 `storage.quotas`），它是**初值**。真正的权威是存储目录根下的 `quota.json`（`QUOTA_CONFIG_FILE`）。`QuotaManager::load_or_init(storage_path, from_settings)` 调 `Store::load_or_init`：若 `quota.json` 不存在，就以 `from_settings` 作为种子写入它；若存在，则加载它并校验。所以运维可以改配置文件、也可以用 API 改；改过之后重启，读的是 `quota.json` 而不是设置——测试 `persisted_config_takes_priority_over_settings` 就锁定了这个优先级。读取后还会 `ensure_valid()`：配额阈值是 1% 到 100% 的整数，0 或大于 100 都不允许；非法配置会让节点启动失败，而不是"悄悄变成不限制"。

### 配置怎么下发：共识

分布式模式下，`TableOfContent::update_quota_config` 不会直接改本地，而是把 `ConsensusOperations::SetQuotaConfig(config)` 交给 Raft 提案；提交后各节点在应用状态机时调用 `set_quota_config` 写入本地 `QuotaManager`。单机模式下则直接 `set_config`。`wait` 参数决定是提案后立即返回还是等提交确认。这样阈值变更的顺序与所有其他元数据变更共享同一个共识日志，不会出现半cluster 新规则、半cluster 旧规则。

## 数据结构长什么样

`QuotaManager` 是 `lib/shard/src/quota/manager/mod.rs` 里的结构体，字段就是它的四个职责：

- `config: Store` —— 配置存储，`Persisted(SaveOnDisk<QuotaConfig>)` 或测试用的 `Ephemeral(RwLock<QuotaConfig>)`。写入时先落盘再换内存值，保证崩溃只会丢更新、不会"生效了却没持久化"。
- `storage_path: PathBuf` —— 磁盘配额作用在存它的文件系统上。
- `memory: Meter<Option<u8>>` —— 驻留内存百分比的最近一次读数及其时间。
- `disk: Mutex<AHashMap<PathBuf, Arc<Meter<Option<DiskUsage>>>>>` —— 按路径（不是按文件系统）缓存每个路径的磁盘读数。注释说明了为何按路径记：storage、temp、WAL 可能在不同挂载上，而判断谁是谁需要额外的 `statvfs`。
- `exceeded: ExceededVerdicts` —— 两个 `AtomicBool`，各记住上次判定该资源是否超限。它存在的原因就是滞回：说"超限"容易，"解除超限"需要回落到释放余量以下。

`QuotaConfig` 本身四个字段：`enabled`、`max_resident_memory_percent`、`max_disk_usage_percent`、`release_margin_percent`。`QuotaLimits` 是解析后的形态：`enabled` 为假时两个阈值都变 `None`，`release_margin_percent` 未设时解析成 `DEFAULT_RELEASE_MARGIN_PERCENT`（5）。这就是"配额停用"的实现——不是换个判断，而是直接把 `quota` 变成 `None`，与"没有配置阈值"走同一条路径。

`QuotaUsage` 与 `QuotaExceeded` 是上报用的扁平结构：前者两个 `Option<u8>`（`resident_memory_percent`、`disk_usage_percent`，读不出时是 `None`），后者两个 `Option<bool>`（`resident_memory`、`disk_usage`，`None` 表示该资源没被限制、没设阈值或读不出，`false` 表示设了限且当前未超、`true` 表示正在拒写）。`QuotaStatus` 把配置、本节点用量与 `peers: Option<HashMap<PeerId, PeerQuotaUsage>>` 合在一起：`peers` 里每个值带自己的 `usage` 和一个布尔 `exceeded`（任一资源超限即为真），只列出**应答了的** peer——缺席本身就是信息。`DiskUsage` 记录的是一个挂载点的 `used`、`total`、`available` 三个字节数，`percent_of(used, total)` 用 `u128` 计算后截到 0..=100，`total == 0` 时返回 `None` 而不是 100。还有一个 `DiskFit` 枚举：`Fits { available }`、`TooLarge { available, required }`、`Unknown`——它编的是"放不放得下"，不是"配额让不让"。

### 读数：Meter 的缓存策略

`Meter<T>` 只有一个 `Mutex<Option<Sample<T>>>`，`measure()` 时若上次样本未超过 `MEASUREMENT_TTL`（5 秒）且 `is_reusable` 接受它，就返回缓存，否则重测。`reusable(percent, limit)` 的规则是：有值且已知阈值时，只有 `percent < limit` 才可复用。也就是说**低于阈值的读数可以缓存 5 秒，等于或高于阈值时立刻重测**——因为节点正在拒写，客户端在重试，释放了资源就得马上让它们通过，不能等缓存过期。注释还说明"按本次调用的阈值判"而不是读取时的阈值：同一个缓存读数在更严的阈值下可能变成超限。

### 磁盘读数：`DiskFit` 和"关掉配额也涨不动的空间"

测量模块还有一组不经过阈值判定的接口：`available_bytes(path, watch_below)`、`disk_capacity_bytes(path)`、`fits_on_disk(path, required_bytes)`。`fits_on_disk` 返回 `Fits { available }`、`TooLarge { available, required }` 或 `Unknown`。它**不看配额阈值**，只看文件系统还剩多少字节。用途是给"优化器要合并段、WAL 要写新记录"这类需要容量的动作做物理可用性判断：配额超限时拒绝的是更新，不是让系统连自救的整理动作都做不了。

## 怎么实现的

### 判定一个资源：evaluate 的三段式

`enforce.rs` 的 `evaluate` 是一个小状态机：入参是资源、阈值（`Option<u8>`）、上次的"是否超限"标记、释放余量和测量闭包。顺序是：阈值是 `None` 说明这个资源没设限（或配额停用），直接把标记清掉并返回 `Ok(None)`；否则用 `threshold(limit, was_exceeded, margin)` 算这次比较用的门槛，调用测量；测量返回 `None`（平台读不出）时同样清标记返回 `None`——"读不出"不是"超限"；否则 `used_percent >= threshold` 即超限，写回标记并返回 `Err(resource.rejected(...))`，不超限则写回 `false` 并返回 `Ok(Some(false))`。

`reported(outcome)` 把 `Err` 转成 `Some(true)`、`Ok(Some(v))` 原样保留、`Ok(None)` 是 `None`。于是对外报告的 `exceeded` 有三个值：`Some(true)` 正在拒、`Some(false)` 设了限且当前没超、`None` 没设限或读不出。

### 阈值与滞回：为什么要释放余量

`threshold(limit, was_exceeded, release_margin_percent)`：没超限时返回 `limit`；已超限时返回 `limit.saturating_sub(margin).max(1)`。后者是下限保护——余量比阈值还大时减到 0 就会变成"永不解除"，所以至少是 1。于是阈值 90、余量 5 时：第一次读到 90 超限；回落到 88 仍超限（因为门槛是 85）；掉到 84 才解除，标记清掉后门槛恢复到 90。测试里明确断言了 88 在解除后不算超限——**滞回只在"退出"方向生效，恢复后要重新跨到 90 才会再触发**。错误文案也按这个区分：没到阈值时只说"已到配置阈值并需回落到 X% 以下才重新接受写入"；确实超了才说"exceeding the configured limit of N%"。

### 两个资源一起判、报错取第一个

`evaluate` 对内存和磁盘都调用，即使内存已经超限也要把磁盘判完——因为报告要读两个判定，不判的方案会让一个资源停留在上次的回答上。`QuotaExceeded { resident_memory, disk_usage }` 分别报告各自状态，`any()` 只要有一个为真就说明节点在拒写。`check_update()` 返回第一个错误（内存优先），`exceeded()` 返回报告对象。另一个入口 `check_capacity()` 就是 `check_update()` 的同义调用，给"要在这台机器上落一整份数据"的流程用（例如恢复一个已死副本）；注释说它对配额**生效**——接手一个副本不会让一台满节点变空，没有死锁可避。

### 写路径在哪判：入口与分片集合

`check_update()` 的两处调用点不在 Segment 里，而在更靠上的位置。第一处是分片集合的更新路径：`ShardReplicaSet::update_impl` 里，本地副本处于可更新状态**且**操作 `consumes_quota()` 时调用 `shard::quota::global().check_update()`；失败则把本地从可写集合里剔除，并把这次失败记到结果列表里——配额拒绝只是本节点这一票失败，其他副本凑够 `write_consistency_factor` 时写仍然成功。第二处是某些元数据操作在提交共识之前先判：例如创建 payload 索引、创建命名向量，它们经共识后到达分片时已经过了普通更新路径的检查点，所以必须在提案前就把关，否则一个已提交的操作可能被某个节点因配额拒绝执行。

### 哪些操作消耗配额：consumes_quota

`lib/shard/src/operations/mod.rs` 里 `CollectionUpdateOperations::consumes_quota()` 按操作类别白名单式给出答案：upsert 类（含批量、raw、条件 upsert）为真；更新向量为真；删除向量（按点或按过滤）也为真——注释点明"With CoW all modifications to points create more load"；设置/覆盖 payload 为真，而删除/清空 payload 同样为真，理由相同（写时复制下任何修改都会产生新负载）；纯删除点（按 id 或按过滤）为假；点同步（sync）为假；字段索引与命名向量这类经共识到账的操作在此返回假，因为已在提案前检查过。

### 不在写路径上的：状态上报与边界

`status()` 返回 `QuotaStatus { config, usage, peers }`，本节点的 `usage` 来自 `QuotaManager::usage()`（`resident_memory_percent(None)` + `disk_usage_percent(&storage_path, None)`）。分布式时，`get_quotas` API 用 `collect_peer_usage` 并发向每个 peer 调 RPC，其他节点用 `get_quota_usage` 从自己的全局 `QuotaManager` 读 `manager.usage()` 与 `exceeded().any()` 回答；没回应的 peer 被排除在 map 外。遥测里则是 `QuotaTelemetry { config, exceeded }`，给的是判定而不是原始数字，因为"这个节点是否在拒写"才是运维需要知道的。

## 一次操作里数据怎么变

一次 upsert 落在配额已启用、阈值 90、余量 5 的节点上。

1. **读指标**：`check_update` 进入 `evaluate`，先判内存：算门槛（若此前正常则 90），调 `resident_memory_percent(Some(90))`。若缓存里存着 3 秒前 78% 的读数就直接用，否则重测。78 < 90 → 未超限，标记清 false。再判磁盘：`disk_usage_percent(&storage_path, Some(90))` 得到 91% → 门槛 90，91 >= 90 → 标 `exceeded.disk_usage = true`，返回 `Err(DiskUsage)`。
2. **写路径收到失败**：`update_impl` 把本地这一票判失败，`local_is_updatable = false`。它仍然把操作发给其他副本；若凑够成功门槛，客户端看到成功；否则看到配额错误文案（"Disk usage is at ... exceeding the configured limit of 90%"）。
3. **紧接着的下一次写**：由于 `exceeded.disk_usage` 现在是 true，门槛变成 90-5=85。测量读数 91 ≥ 85 仍超限，继续拒；且因为不满足 `reusable`，每次都会重新测量磁盘。即使读数回落到 88，`88 >= 85` 仍判超限——这就是滞回。
4. **读数回落到 84**：`84 < 85` 两次评估之后，`exceeded.disk_usage` 被写回 false，门槛恢复到 90。这次写放行。
5. **再次冲高到 89**：门槛是 90，89 不算超限——滞回只在退出时生效。只有重新到 90 才再次拒。
6. **运维改阈值**：`PUT /quotas` 带新 `QuotaConfig`，经 `SetQuotaConfig` 共识提交，各节点 `set_config` 落盘 `quota.json` 并 `exceeded.clear()`，让新阈值立刻生效；若把上限调高，不必等旧余量解除。

把同一个场景换个角度看，状态里一共有四样东西在变，而且变的不在同一处。第一是 `exceeded.disk_usage` 那个 `AtomicBool`：它从"没超"翻到"超了"再翻回来，是这台节点自己的局部状态，不经过共识。第二是配置 `Store`：`config` 只有在运维改阈值或节点重启时才会变——阈值本身在整个过程中一直就是 90 和余量 5。第三是 `meter` 里的 `Sample`：它记录上次读数与时间戳，阈值侧发生变化后它并不会被清除，只是当下一次 `measure()` 发现 `reusable` 为假时被新样本替换。第四是集群里的副本成员表：如果这个节点因为配额持续失败被 `handle_failed_replicas` 判为离线，共识里它的副本状态会从 `Active` 变 `Dead`，这已经是另一条路径了——配额本身从不改副本状态。把这四样分开看，就能明白为什么"读到的数值"和"节点的判定"可以同时是对的：数值 84% 时 `exceeded` 可能还是 `true`（余量没清），而数值 88% 时 `exceeded` 可能已经是 `false`（恢复后重新计门槛）。

还有一个容易忽略的细节：写入配额配置时，`set_config` 先 `Store::write` 把新配置写进 `quota.json` 再换内存里的值，所以节点在提交后崩溃也不会出现"内存用了新阈值、磁盘还是旧阈值"的错配；而写入之前 `ensure_valid()` 已经跑过，非法配置根本到不了落盘。相反，如果节点启动时读到的 `quota.json` 是坏的，`load_or_init` 直接失败——宁可启动不起来，也不能把一个读不懂的配额悄悄当成"不限"。

## 关键取舍

1. **按全局而不是按集合限**。内存、磁盘是节点级资源；若按每个集合设限，一个集合巨大会让整台机器先挂掉。代价是"公平性"没有保障——某个集合可以吃掉整份配额。
2. **拒绝发生在入口而不是段里**。段只做本地读写（见第 12 页），配额是进程级策略。放在入口的好处是判断早、可拒绝整批操作；代价是要维护一份"哪些操作消耗配额"的清单，避免在段里到处加分支。
3. **滞回换来的是稳定性**。没有释放余量，资源在阈值附近抖动会让节点每次读数都来回翻转，连带触发分片恢复反复启停。代价是恢复要等更低的门槛，多等一会儿。
4. **配额失败只算一票失败**。一个节点超限，集群可以继续靠其他副本写，运维有时间去清理；但这也意味着超限的节点可能被 `handle_failed_replicas` 当作掉线处理，事后要追数据。
5. **只放行耗资源操作，放行自救动作**。删除点、sync 不消耗配额（不检查）；优化器用 `fits_on_disk` 只看磁盘物理余量、不看阈值——让系统还能自我整理。
6. **读不出不是超限，读不出不算证据**。`None` 读数会把标记清掉并返回 `Ok(None)`，避免一个不支持的平台或一次失败的 stat 让节点永久拒写。

## 边界与常见误解

- **"集群级配额"指配置全局一致，不是用量全局相加。** 每个节点各自量自己的内存和磁盘；`QuotaStatus` 里 `peers` 那个 map 是各节点自报，没回应的 peer 不出现。
- **`check_update` 不检查请求大小。** 它判的是"此刻使用率是否已到阈值"，不是"这次请求会不会把使用率推过阈值"。判定基于上一次的读数（最多 5 秒的缓存），不是预测。
- **超限是百分比的整数比较。** `percent_of` 用 u128 计算再向下取整，不会因饱和乘法少报；90.9% 之类会落在 90 而不是 91。
- **配额停用不是阈值设成 100。** 停用后 `limits()` 返回两个 `None`，判定直接放弃并清掉标记；设成 100 仍会在 100% 时触发。
- **删除点不触发配额检查、更新向量触发。** 别把"写操作"一概而论——`consumes_quota` 是按操作类型挑的，依据是写时复制下会新增负载。
- **`check_capacity` 和 `fits_on_disk` 不是一回事。** 前者执行配额判定（用于是否接新副本），后者只看物理可用字节数（用于优化器）。
- **`enabled` 别与 `enable` 同时写。** 配置把 `enable` 当作别名接受，但两个字段同时出现会触发重复字段错误——源码注释承认这是已知并接受的行为。

## 源码落点

- `lib/shard/src/quota/manager/mod.rs` — `QuotaManager` 结构、`load_or_init`、`set_config`、`status`。
- `lib/shard/src/quota/manager/enforce.rs` — `evaluate`、`check_update`、`check_capacity`、`threshold`、`ExceededVerdicts`。
- `lib/shard/src/quota/manager/measure.rs` — `usage`、`available_bytes`、`fits_on_disk`、`disk_usage_percent`、`resident_memory_percent`。
- `lib/shard/src/quota/meter.rs` — `Meter`、`reusable`、`MEASUREMENT_TTL`。
- `lib/shard/src/quota/config.rs` — `QuotaConfig`、`QuotaLimits`、`DEFAULT_RELEASE_MARGIN_PERCENT`。
- `lib/shard/src/quota/manager/store.rs` — `Store` 的持久化与 `QUOTA_CONFIG_FILE`。
- `lib/storage/src/content_manager/toc/mod.rs` — `update_quota_config` 的分布式与单机分支。
- `src/actix/api/quota_api.rs` — `get_quotas`、`update_quotas`、`collect_peer_usage`。

<figure class="wiki-viz" data-viz="qdrant-quota-manager-state" data-kind="collection-state" data-title="配额管理器此刻各资源读数与超限判定"></figure>

<figure class="wiki-viz" data-viz="qdrant-quota-check-fork" data-kind="flow-chart" data-title="check_update 放行与超限拒绝的分叉判定"></figure>

<figure class="wiki-viz" data-viz="qdrant-quota-hysteresis-curve" data-kind="curve-plot" data-title="磁盘使用升高时超限保释余量的滞回"></figure>

## 参考

- [Qdrant 官方文档：配额配置](https://qdrant.tech/documentation/guides/configuration/)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/shard/src/quota/` 下的 `manager/mod.rs`、`enforce.rs`、`measure.rs`、`meter.rs`、`config.rs`。
- [Raft 共识论文](https://raft.github.io/raft.pdf)：配置经共识下发所依赖的提交顺序保证，见第 72 页。

## 与主核 / AI 的关系

对 RAG 来说，配额是"检索服务别把机器打穿"的最后一道保险。它不承诺业务层的公平——一个批量 upsert 仍可能把节点推到阈值然后让后续请求被拒；它保证的是磁盘写到满之前先停下来、内存涨到 swap 之前先停下来。理解了 `consumes_quota` 的清单，你就知道为什么"删了点"不会因为磁盘满被拦（删除本身不吃配额），而"改向量"会；理解了滞回，你就知道为什么一个节点的配额遥测里 `exceeded` 会是 `true` 而使用率读数已经回到阈值以下。配合第 73 页的写路径看，就能明白为什么"集群里有一台满了"另一种意义上等于"少了一份副本"。

