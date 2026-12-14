---
project: qdrant
feature: proxy-segment
title: ProxySegment 代理段：优化期继续承接写入
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/proxy_segment/mod.rs
    symbols: [ProxySegment, UnsyncedProxySegment, finalize, sync_deleted_mask, propagate_to_wrapped, replicate_field_indexes]
  - path: lib/shard/src/proxy_segment/segment_entry.rs
    symbols: [search_batch, point_version, upsert_point, delete_point, version, persistent_version]
  - path: lib/shard/src/segment_holder/proxy.rs
    symbols: [unproxy_segments]
  - path: lib/shard/src/optimize.rs
    symbols: [optimize_segment_propagate_changes, finish_optimization, unwrap_proxy]
  - path: lib/segment/src/pending_changes/mod.rs
    symbols: [PendingChanges, ProxyChanges, persisted_version]
---

# ProxySegment 代理段：优化期继续承接写入

## 先讲个场景

一个集合在线服务了几天，可追加段里堆了几万个点，HNSW 图还没建。优化器决定把这些段合并重建，输出一个带图的只读段。麻烦在于：重建一个大段要花几十秒，而这几十秒里用户的 upsert 和删除不会停。如果你直接把这些段从 holder 里摘下来重建，写入就无处可去；如果你锁定这些段不让写，在线服务的延迟会随重建时长一路飙上去；如果你边重建边允许写原段，重建出来的新段就会漏掉这段窗口里的更新，换段瞬间把用户刚写进去的点弄丢。

qdrant 的解法是给每个待优化段套一层 `ProxySegment`。原段被冻结、不再接受写入，代理段顶在 holder 里对外冒充这个段：读请求同时查「冻结的原段」和「代理暂存的新点」，删请求只在代理里记一笔墓碑，优化线程则安心地从冻结的原段读数据、在后台建新段。等新段建好，再把代理期间攒下的那批变更补进新段，最后原子地把代理换成新段。整个过程用户无感：写不丢、读不重、换段没有空窗。

这里有三个真正需要拆开的问题。第一，写请求被代理截获后到底存在哪里，为什么它不是简单地在原段尾部追加。第二，读请求同时面对原段和代理两份数据时，同一个 id 在两个地方各有版本，怎么保证只取最新的那个、结果不重复。第三，优化失败或并点失败时，代理为什么必须原封不动留下来继续服务，而不是跟着一起撤掉。这一页就沿着代理段的完整生命周期把这三条链路讲透。

## 一句话职责

`ProxySegment` 是包在冻结段外面的一层可读写代理：它把 upsert/删除/索引变更暂存在自己的 `PendingChanges` 与独立日志文件里，读时把自己缓冲的变更叠加到原段结果上并用版本戳去重，后台优化完成后再把暂存变更补进新段、由 `unproxy_segments` 原子换段并删除代理；任何并点失败都不撤代理，保证优化期在线可用与写入不丢。

## 机制是什么

### 代理是一个「冻结段 + 一层变更缓冲」的复合体

`ProxySegment` 的核心字段只有几样：`wrapped_segment` 指向被代理的原段，`pending_changes` 是这一层的变更缓冲，`deleted_mask` 是原段删除位图的快照，`version` 记录本代理见过的最大操作号，`wrapped_config` 是原段配置副本。它本身不持有任何向量或 payload 文件——所有物理数据仍在原段目录里，代理只是在原段目录里多开了一个属于自己的 pending changes 日志文件。这就是为什么代理很轻：创建一个代理 ≈ 打开一个日志文件 + 克隆一个锁句柄，而不是复制一份段。

代理的语义是「把原段当成只读底座，所有新变化写进另一处」。它对自己明确声明不可追加：`ReadSegmentEntry::is_proxy()` 返回 `true`，`adjusted_info` 里 `is_appendable` 恒为 `false`。所以 holder 的能力分派不会再往代理里塞需要真正追加的写入——upsert 到代理的三个入口 `upsert_point`、`upsert_point_raw`、`upsert_moved_point` 全部直接返回 `service_error("Upsert is disabled for proxy segments")`，向量更新、删向量、改 payload 也一律拒绝。真正承接新点写入的是 holder 里另外那一个「临时可追加段」（COW 段），代理接住的只是删除、索引变更和向量名变更这一小类操作。这一分工是理解全页的前提：**代理不替原段存新向量，新向量进 COW 段；代理只负责在读到原段时把「哪些点被删了、哪些索引被改了」这件事叠加上去**。

### 为什么删除要留在代理，而不是直接打在原段上

原段已被冻结：优化线程正拿它当输入读文件建新段，此刻往原段写删除位就会让「建图读到的内容」与「用户看到的删除」互相打架。代理于是把删除记进 `pending_changes`：`delete_point` 先抬本代理的版本，再对原段里的内部行号调 `register_delete_point`，登记一条 `ProxyDeletedPoint { local_version, operation_version }`，同时把 `deleted_mask` 对应位标 1。之后所有读路径——`search_batch`、`retrieve`、`count`、`scroll`、`facet`、`order_by`——都会查一遍 `deleted_points`，把被代理删掉的点过滤掉。删除因此是在读时「叠加」生效的，原段文件一个字节都不改。

### 两阶段构造：`UnsyncedProxySegment` 与 `finalize`

代理创建有一个很讲究的类型技巧。`UnsyncedProxySegment::new` 只做打开日志、克隆配置、记录版本这些不需要独占锁的事，此时 `deleted_mask` 故意留空。它不直接返回可用的 `ProxySegment`，而是返回一个带 `#[must_use]` 标记的 `UnsyncedProxySegment`——唯一把它变成可用代理的方法是 `finalize`，而 `finalize` 内部调用 `sync_deleted_mask` 从被冻结的原段读一次删除位图。这把「掩码何时同步」写进了类型系统：调用方必须在拿到 holder 写锁、原段确实冻结之后才能 `finalize`，既不可能忘记同步，也不可能同步两次。源码注释给出了一段真实的失败场景：如果掩码在原段冻结前读取，一个抢跑进来的 upsert 会把新点放到掩码长度之外，而带打分的搜索路径把越界行号一律当作已删除，于是这个活点会从过滤 KNN 里凭空消失，尽管 scroll/count/retrieve 还看得见它。两阶段构造就是为了让这种竞态在类型层面无法发生。

### 写入为什么不会因为代理而卡住 WAL 确认

代理缓冲的变更会被 `PendingChanges::flusher` 持久化进原段目录里的 append-only 日志。`persistent_version` 报告「日志文件已覆盖到的最大操作号」，代理的 `StorageSegmentEntry::persistent_version` 取「原段持久化版本」与「日志持久化版本」的最大值。这一行是 WAL 水位的关键：它让 WAL 可以确认到只活在代理缓冲里的那些操作之后——重启时不重放整段 WAL，而是先把 pending changes 日志重放到原段，再走常规 WAL 回放。所有变更都带版本门控，重放一条已经应用过的记录是空操作，所以重复重放无害。换句话说，代理不仅要内存里正确，还必须在崩溃语义上正确：它是 WAL 与段之间的一段可持久化缓冲，而不是易失的临时状态。

<figure class="wiki-viz" data-viz="qdrant-proxy-write-sequence" data-kind="sequence-diagram" data-title="优化期写请求被代理截获、删除记入 pending changes、优化线程同时读原段建新段的时序"></figure>

## 数据结构长什么样

### `ProxySegment` 的字段表

| 字段 | 类型 | 作用 | 谁写它 |
|---|---|---|---|
| `wrapped_segment` | `LockedSegment` | 指向被冻结的原段（也可能是另一层代理） | 构造时定，不再改 |
| `deleted_mask` | `Option<BitVec>` | 原段删除位图快照，用于快速过滤；仅包装原段时有值 | `finalize` → `sync_deleted_mask` 一次写入 |
| `pending_changes` | `PendingChanges` | 变更缓冲 + 独立日志文件 | 删点/索引/向量名变更时追加 |
| `deleted_deferred_count` | `usize` | 代理替原段挡下的 deferred 点数，用于计数校正 | `delete_point` 递增 |
| `wrapped_config` | `SegmentConfig` | 原段配置副本，`redact` 时判断向量名是否过期 | 构造时克隆一次 |
| `version` | `SeqNumberType` | 本代理见过的最大操作号，参与段版本合并 | `delete_point` 等写路径抬升 |

注意 `deleted_mask` 是 `Option`：包装另一个代理时没有自己的位图可同步，此时为 `None`。`deferred_point_count` 用 `saturating_sub(deleted_deferred_count)` 把代理挡下的 deferred 点扣掉，避免计数里多算。

### `PendingChanges` 缓冲了什么

`PendingChanges` 内部持有一个 `ProxyChanges`，它把三类变更分开存放：点删除（`DeletedPoints`，键是外部点 id，值是 `ProxyDeletedPoint`，带 `local_version` 与 `operation_version` 两个版本）、payload 索引变更（`ProxyIndexChanges`，记录建/删字段索引）、向量名变更（`ProxyVectorNameChanges`，记录要删掉或换 schema 的向量名）。除此之外它还有 `pending_persist`（还没落日志的操作队列）、`level`（代理层数，决定日志文件名后缀）、`expected_file_len`（日志预期长度，检测半截写入）、`persisted_version`（日志已覆盖的最大版本）和一个 `is_alive_lock`（组件析构后让已捕获的 flusher 失效，不再往可能已删除的目录追加）。

`ProxyChanges` 的两条核心动作是 `propagate` 与 `exclude_applied`：前者把缓冲变更按版本门控应用到目标段；后者在并点的两阶段里排除「已经补进新段的那批」，只留增量。所有操作都带版本号，所以重复传播是幂等的——这正是失败重试安全的根因。

### 代理层的日志文件命名

每次创建代理都用 `Uuid::new_v4()` 生成一个新日志文件，文件名含 `level` 与随机 id，绝不复用来历代理留下的同名日志。包装已有代理时 `level` 递增，所以「优化代理 + 快照代理」各写各的日志，互不覆盖。重启时目录里发现的所有日志按 level 分层回放（同层按版本），因此多个同层遗留文件也能按正确顺序应用。日志路径由 `pending_changes_log_path` 生成，前缀是 `LOG_FILE_PREFIX`。

### 读路径怎样叠加两份数据

代理的读分两种手法。若 `deleted_mask` 有值且存在代理删除，就走 `query_context.fork().with_deleted_points(deleted_mask)`：把位图塞进查询上下文，原段搜索时直接用它跳过删除位，避免额外构造过滤器；若没有位图（包装的是代理）或走的是 retrieve/count/facet 这类路径，则调 `add_deleted_points_condition_to_filter`，把代理删除的点 id 合成一个 `Condition::HasId` 塞进 `must_not`。两条路的目的相同：让原段返回的结果里不含代理已删的点。

向量名变更用 `redact_with_vector`、`redact_filter` 把「代理打算删除或换 schema 的向量名」从请求里抹掉；若搜索的目标向量本身就是过期的，`search_batch` 直接短路返回「每条查询一个空结果」——语义是「新向量在这个段里还没建索引」。`adjusted_info` 则把过期向量的计数扣掉，把段类型标成 `Special`，让统计数字与用户看到的一致。

<figure class="wiki-viz" data-viz="qdrant-proxy-dual-version-state" data-kind="collection-state" data-title="同一 id 在冻结原段与代理缓冲里各有一个版本，读时取高版本并过滤代理删除"></figure>

## 怎么实现的

### 第一步：holder 决定要不要给代理配一个 COW 段

优化开始时，`optimize` 先拿 holder 的可升级读锁，看除了待优化段之外还有没有别的可追加段。如果没有，就创建一个临时 COW 段（`create_temp_segment`），让代理期间真正的新点写入有个去处；如果已有别的可追加段，就不必额外创建。这个判断直接决定代理在写路径里的角色：代理只挡删除与索引变更，新 upsert 落 COW 段，holder 会把 upsert 路由到据点所在的段集合上。COW 段创建后要先 `sync_segment_manifest` 注册进清单、再 `SegmentVersion::save` 落版本文件，顺序不能反——防止慢建段期间写进一个尚未注册的段。

### 第二步：两阶段构造代理，先建再冻结再 `finalize`

对每个待优化段调 `UnsyncedProxySegment::new`，拿到未同步的代理。若本轮有 COW 段，先用操作号 0 调一次 `replicate_field_indexes`，让 COW 段具备与原段一致的字段索引。随后拿 holder 写锁，原段在这一刻真正冻结；此时才对每个代理调 `finalize`，从已冻结的原段读一次删除位图。源码在此处还有一条 `debug_assert_matches!`，断言被包装的绝不是另一层代理——优化路径只允许代理原始段，否则内层代理可能与原段共享写状态，破坏删除传播的前提。第二次 `replicate_field_indexes` 在写锁内补做，因为优化段可能在第一次之后变过索引，概率小但代价可控。

### 第三步：代理替换进 holder，原段从写集合中消失

`segment_holder_write.replace(idx, locked_proxy)` 把代理以同样的段 id 换进 holder，原段就此从可写集合里消失。必须保留原段 id：正在进行的其它优化可能依赖这个映射不变。换完后 `add_new_locked(tmp_segment)` 把 COW 段也加进 holder，并 `running_optimizations.inc()` 抬升优化计数。至此「冻结原段 + 代理 + COW 段」三件套就位，用户可以继续写，优化线程进入慢速建段阶段。

### 第四步：从冻结原段建新段，代理继续在线服务

`optimize_segment_propagate_changes` 先调 `build_new_segment` 从冻结的原段读数据建新段（建图、写向量与索引文件），这一步可以跑很久。期间用户写进来的删除、索引变更继续堆在代理的 `pending_changes` 里，`pending_changes` 的 flusher 还会把它们落进独立日志。代理读路径把新删除叠加到原段结果上，所以用户看到的集合状态始终包含代理期间的删除。

### 第五步：慢阶段末尾，把第一批变更补进新段

新段建好后，`proxy_changes(proxies)` 取一份所有代理当前缓冲的变更快照，`IndexChangeReplay::of(factory).filter(...)` 过滤掉本轮不需要重放的索引变更，然后 `applied_changes.propagate(&mut optimized_segment, stopped)` 把这批变更按版本门控应用到新段。这份快照会被交给 `finish_optimization`，让快阶段只处理「快照之后新到的」增量——这是并点分两阶段的第一阶段。传播失败时不做换段：`unwrap_proxy` 撤掉代理、COW 段保留，用户继续靠原段 + COW 段服务，优化整体报错退出，下一轮优化会重试。

### 第六步：快阶段冻结更新，补增量、刷盘、写版本、换段

`finish_optimization` 是整段链路里唯一短暂的独占区。它先拿 holder 可升级读锁，再 `acquire_updates_lock()` 冻结所有更新；此时 `proxy_changes` 再取一次代理变更，`changes.exclude_applied(applied_changes)` 排除已补进新段的那批，过滤、传播到新段。接着 `optimized_segment.flush(true)` 强制刷盘——这些变更此前只 durability 在代理日志里，而 WAL 已经确认过它们，必须在新位置落盘才能安全丢弃日志。然后 `SegmentVersion::save` 把版本文件写上，让新段在重启时可加载。源码注释强调这一步必须在换段之前：从换段那一刻起，代理已从 holder 移除，它们的数据只靠延迟销毁存活；若在此之前崩溃，段必须已经 loadable，否则 `normalize_segment_dir` 会把新段当半成品删掉，代理日志又只覆盖了部分变更，用户删除就会在重启后复活。

### 第七步：原子换段与延迟销毁

`writable_segment_holder.swap_new(optimized_segment, proxy_ids)` 一次性把新段换进来、把代理摘下来，段 id 连续。对每个被摘下的代理，`register_segment_drop(optimized_segment_version, ack_pin, proxy)` 把销毁注册成 post-flush 动作：代理的 `persistent_version` 被快照成 `ack_pin`，在刷盘水位覆盖新段版本之前，WAL 确认被钳在这个 pin 上。这是为了处理 copy-on-write 搬点：点的新副本可能还在 COW 段未刷盘，旧段文件必须先留着，WAL 回放才能从磁盘前像重新推导这些搬移。刷盘证明这次优化持久化后，旧段文件才被物理删除。COW 段则调 `remove_segment_if_not_needed` 视情况移除。

换段之后还有一串容易被忽略的收尾动作，全都在同一个独占区里、按严格顺序完成。代理期间某些点可能处于 deferred 状态——它们的搬移还没落盘，但在代理的读视图里已经可见。`finish_optimization` 从每个代理收集 `deferred_point_ids` 去重成列表，按 100 个一批调 `deduplicate_points`，把这些点在优化段里可能残留的旧版本删掉；即便某个点优化后仍处于 deferred，这一步也只删旧版本、不碰仍可见的新版本。紧接着在释放任何锁之前调 `sync_segment_manifest(None)`：必须先让新段进清单，再让旧段数据进入销毁队列，绝不能出现「新段还没注册、旧段已经删掉」的状态。源码还留了一个 `post_swap_failure_hook` 测试钩子，专门在换段之后注入失败，断言此后的每一步都已经崩溃安全——新段持久且可加载，代理数据被 pin 住直到清理完成。最后才 `drop(update_guard)` 放行更新、`drop(locked_proxies)` 释放对代理的最后一个强引用。这串顺序说明一件事：代理的生命周期终点不是 `swap_new` 那一刻，而是清单同步完成、延迟销毁注册完毕、锁全部释放之后。

### 第八步：`unproxy_segments` 的两阶段撤代理

快照和取消优化走 `SegmentHolder::unproxy_segments`，它同样分两阶段但不换入新段。第一阶段只持可升级读锁、不拿 updates 锁，对每个代理 `propagate_to_wrapped()` 把大部分变更补回原段——这一步可能很慢，但读和更新照常跑。第二阶段才拿 updates 锁冻结更新，再传播一次，吃掉第一阶段期间新到的那点增量（通常为空或很小），最后升级成写锁把代理换回原段。锁的顺序很关键：updates 锁在升级写锁之前拿，让在途更新能拿到自己的读锁跑完，不会和锁升级互锁。

### 第九步：失败时保留代理，不撤不换

`unproxy_segments` 的每一阶段只要 `propagate_to_wrapped` 报错，就立即 `return Err((segments_lock, err))`：holder 一个段都不动，代理原封不动留在里面继续服务。源码注释把理由写得很直白——把没传播完的代理撤掉会永久丢失那些变更。同样，`finish_optimization` 失败时 `unwrap_proxy` 撤代理但 COW 段还在，在线服务退回原段 + COW 段。这是「优化失败不影响在线可用性」的具体落点：失败只意味着这次换段没发生，读写路径始终有完整的段集合在岗。

### 第十步：快照代理叠在原段代理之上

快照路径 `proxy_all_segments` 也用 `UnsyncedProxySegment`，但目的不是重建段而是冻结状态。它先建临时可追加段承接快照期间的写，再给每段套代理、副本字段索引、注册临时段、落版本；最后把代理换进 holder。快照完成后 `unproxy_all_segments` 撤代理。`ProxySegment::snapshot_entry` 里 `visible_pending_changes_log_files` 会把自己的日志加进快照，所以快照文件里带着冻结瞬间的变更——这是下一页「段快照入口」要接的线。

### 第十一步：重启恢复与类型状态防误用

`recover_pending_changes` 在段加载时先列出目录里的所有 pending changes 日志，按 level 分组、同层按起始版本排序：先完整回放所有 level-0 文件，再回放 level-1，以此类推，匹配代理层当初创建的顺序；重放到段上的每条变更都带版本门控，重复应用是空操作。回放完成后由 `PersistedProxyChanges` 决定日志是删除还是保留，从而让「代理期写入」在崩溃后依然生效。

`UnsyncedProxySegment` 的 `#[must_use]` 属性让「创建了却忘了 finalize」在编译期就被编译器警告拦下；`finalize` 消费 `self`，所以一个未同步代理只能被转成一次可用代理。`ProxySegment::new` 只在 `#[cfg(feature = "testing")]` 下存在，把两步合并供测试用；生产代码必须走两阶段，从而在写锁内同步掩码。这些约束不是风格讲究，而是把「掩码同步时机」这件极易搞错的事从「靠注释提醒」变成「类型系统保证」。

### 第十二步：索引变更与 BM25 的读时重解释

代理期间的 payload 索引变更也不是立刻打进原段。`is_wrapped_index_stale` 拿代理的 `index_changes` 与原段当前的 schema 比对：若原段的索引已经不是代理要呈现的那个，`score_bm25` 直接返回空结果——语义是「代理要的那个文本索引在本段还没建好」，和向量名过期时短路查询同理。字段索引的建删则登记进 `pending_changes.index_changes`，等传播时由 `replicate_field_indexes` 对齐到目标段。

共享过滤路径 `share_filter` 也走代理：它先把「向量数据已过期」的 filter user 过滤掉，少于两个就不再共享，否则调 `redact_filter` 把过期的向量名从过滤器里抹掉后再转发给原段。这里有个微妙之处源码注释特意点明：被代理删除的点在 `query_context` 的 BM25 词频统计里仍然被计入，和所有代理路径一致（`fill_query_context`），只有结果集本身会剔除它们——也就是说「统计口径」与「可见结果」在代理期是有意分开的，避免因为删除改变打分基数。这些分支共同说明代理不是简单地把请求转发一遍，而是对每一类读操作都重新解释了「代理叠加后这份数据应该长什么样」。

### 第十三步：一次写请求与一次读请求在代理里的完整回合

把上面几步合起来看一个回合：用户删点 p，holder 把它路由到代理，`delete_point` 抬版本、登记 `ProxyDeletedPoint`、标掩码、追加日志；用户随后查近邻，`search_batch` 发现掩码里有代理删除，用 `with_deleted_points` 把掩码带进原段查询，原段跳过 p 的分布，返回结果已是「原段可见点减去代理删除」；同时 COW 段里若有 p 的新向量，holder 的跨段搜索会把两段结果按版本合并，p 的新版本生效、旧段里的旧版本被删除屏蔽。整个回合里没有一段文件被原地改写，优化线程始终读冻结原段。

<figure class="wiki-viz" data-viz="qdrant-proxy-unproxy-steps" data-kind="step-machine" data-title="优化完成并点、刷盘、写版本、原子换段、延迟删除代理日志的推进步骤"></figure>

## 一次操作里数据怎么变

拿一个只有一个可追加段 S 的集合，跑一轮带代理的优化，只看五个量：段集合、某点 p 的版本、代理缓冲条数、新段版本文件、WAL 可确认水位。

| 步 | 动作 | holder 里的段 | p 的版本来源 | 代理缓冲 | 新段版本文件 | WAL ack |
|---|---|---|---|---|---|---|
| 0 | 优化开始，S 可追加 | `[S]` | S | 0 | 无 | S.persistent |
| 1 | 套代理 + 建 COW 段 C | `[P(S), C]` | P 叠加 S | 0 | 无 | max(S, P) |
| 2 | 删 p（op=42） | `[P(S), C]` | P 记墓碑 42 | 1 | 无 | 仍为 41（日志未刷） |
| 3 | flusher 落日志 | `[P(S), C]` | 日志已覆盖 42 | 1 | 无 | 抬到 42 |
| 4 | 慢阶段：建新段 N | `[P(S), C]` | P 叠加 S | 1 | 无 | 42 |
| 5 | 第一批变更补进 N | `[P(S), C]` | P 仍服务 | 1（快照已取） | 无 | 42 |
| 6 | 快阶段：冻结更新、补增量、flush(N) | `[P(S), C]` | P 仍服务 | 1 | 写入 | 42 |
| 7 | swap_new 换入 N，摘代理 | `[N, C?]` | N | 0 | 就绪 | pin 保护 |
| 8 | 刷盘后删旧文件与日志 | `[N, C?]` | N | 0 | 就绪 | 抬到 N.version |

第 2、3 步之间最值得看：删 p 只是往代理记了一笔，WAL 确认还停在 41，因为代理日志没刷；一旦 flusher 把 42 写进 append-only 日志，`persistent_version` 抬到 42，WAL 才敢确认到 42。这个顺序把「代理缓冲」变成了 WAL 与段之间可靠的一环——重启时不需重放 WAL 里的删 p，只需重放代理日志。

第 6 步的 `flush(true)` 是另一处生死线：若不强制刷盘就换段并销毁代理，删 p 的变更在新段落盘前就失去唯一持久化副本，重启后 p 会复活。第 7 步的 `register_segment_drop` 用 `ack_pin` 把 WAL 确认钳在代理最后的持久化版本上，直到刷盘水位越过新段版本，才允许物理删除旧文件——这就是「换段瞬间没有读写空窗、也没有数据丢失」的实现细节。

### 三次失败分别停在哪

| 失败点 | 发生什么 | 在线状态 |
|---|---|---|
| 建新段报错/取消 | `unwrap_proxy` 撤代理，COW 段保留，孤儿段按 `Cancelled` 清理 | 原段 + COW 段继续读写 |
| 快阶段传播报错 | `unwrap_proxy` 撤代理，已刷的新段不换入 | 原段 + COW 段继续读写 |
| `unproxy_segments` 传播失败 | holder 一段不动，代理留岗，返回锁 + 错误 | 代理继续叠加变更服务 |

三条失败路径的共同点是「失败不换段、代理继续在岗」。这正是选题里那句「并段中途失败时保留代理继续服务」的代码落点：`propagate_to_wrapped` 失败时 `pending_changes` 一条不清，`clear_changes()` 只在传播成功后调用，因此重试会把全部变更重新应用一遍，靠版本门控保证幂等。

## 关键取舍

### 取舍一：代理只挡删除与索引变更，新点写 COW 段

如果把新 upsert 也塞进代理，代理就得拥有完整的向量存储与图，退化成另一个段，两阶段构造和轻量代理的意义就没了。现在的分工让代理只维护「小状态」（删除位、索引、向量名），写入路径仍然落到真正可追加的 COW 段或已有可追加段。代价是一个点可能同时存在于冻结原段和 COW 段，读时要跨段合并按版本去重——这是 holder 本来就有的能力，复用而非新增。

### 取舍二：两阶段构造 vs 直接在构造里同步掩码

若 `new` 里直接同步掩码，调用方可能在还没拿写锁时就创建了代理，掩码读到的是未冻结段，产生前面那个「活点被当删除」的幽灵。把同步推迟到 `finalize` 并用类型强制，代价是 API 多一步、调用方必须理解锁时序；收益是这类竞态从「靠人记得」变成「类型不允许」。这是 qdrant 在这段代码里最刻意的工程设计。

### 取舍三：变更传播做两阶段，慢阶段不阻塞写

一次性传播全部变更最简单，但代理活了很久时缓冲可能很大，传播耗时可观，若全程持 updates 锁会冻结用户写。两阶段把大块传播放在可升级读锁下、更新照常跑，只在第二阶段拿独占锁补那一小段增量。代价是逻辑复杂、锁顺序要严格匹配 flush 函数以防死锁；收益是独占区时间与代理存活时长解耦，始终很短。

### 取舍四：失败保留代理 vs 失败回滚一切

失败就整体回滚（撤代理、删新段）看似干净，但撤代理意味着丢掉缓冲里尚未传播到原段的变更——这些变更的 WAL 已经确认，回滚后无处可寻。选择「代理留岗」把失败代价降到「这次没换成段，下次重试」，代价是失败路径上代理可能长期存在、删除叠加成本缓慢上升。用「长期服务的正确性」换掉了「失败时状态的整洁」。

### 取舍五：日志独立文件 + 版本门控 vs 直接写原段

把代理变更落进独立日志而不直接改原段，是为了让冻结段真的冻结；版本门控让日志回放与重复传播幂等。代价是重启时多一轮「按 level、按版本回放日志」的恢复流程，且日志文件要在刷盘之后才能删。用「恢复时的一点额外工作」换掉了「在线写入永不阻塞、崩溃不丢确认过的变更」。

## 边界与常见误解

**误解一：以为代理会替原段接收 upsert。** 不会。`upsert_point`、`upsert_point_raw`、`upsert_moved_point`、`update_vectors`、`set_payload` 等全部直接返回 `service_error`。真正承接新点写入的是独立的 COW 段或集合里已有的可追加段。

**误解二：以为代理把删除直接打进原段文件。** 不会。删除记在 `pending_changes.deleted_points` 里，读时通过掩码（`with_deleted_points`）或 `must_not` 过滤器叠加生效；原段文件在代理期间完全冻结。只有 `propagate_to_wrapped` 成功后变更才进原段内存状态，原段刷盘才把它写进文件。

**误解三：以为代理的 `deleted_mask` 在 `new` 时就同步好了。** 恰恰相反，`new` 故意留空，`finalize` 才同步一次。未同步代理用 `#[must_use]` 标记、只能经 `finalize` 转成可用代理，就是为了让人没法跳过或重复这一步。

**误解四：以为 `unproxy_segments` 失败会把代理撤掉。** 完全相反：任何传播失败都保留代理、holder 一段不动。撤掉一个没传播完的代理会永久丢掉缓冲变更，所以设计上宁可让代理继续服务。

**误解五：以为换段时可以先把代理摘掉、再慢慢刷新段。** 不行。`optimized_segment.flush(true)` 与 `SegmentVersion::save` 必须在 `swap_new` 之前完成；摘代理后它的数据只靠延迟销毁存活，若这段窗口崩溃，新段必须是 loadable 的，否则旧段复活会连带复活用户删过的点。

**误解六：以为代理层之间共用一份 pending changes 日志。** 不共用。每层代理用 `Uuid::new_v4()` 生成自己的日志文件，`level` 递增，包装另一层代理时写自己的后缀；重启时按 level 分层、按版本回放，因此优化和快照同时代理同一段也不会互相覆盖。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/shard/src/proxy_segment/mod.rs` | `ProxySegment` / `UnsyncedProxySegment` | 代理复合体与两阶段构造类型 |
| `lib/shard/src/proxy_segment/mod.rs` | `finalize` / `sync_deleted_mask` | 冻结后同步删除掩码的唯一入口 |
| `lib/shard/src/proxy_segment/mod.rs` | `propagate_to_wrapped` / `replicate_field_indexes` | 变更传播与字段索引对齐 |
| `lib/shard/src/proxy_segment/segment_entry.rs` | `search_batch` / `point_version` | 读时叠加删除与版本去重 |
| `lib/shard/src/proxy_segment/segment_entry.rs` | `upsert_point` / `delete_point` | 写路径：upsert 拒绝、删除登记 |
| `lib/shard/src/proxy_segment/segment_entry.rs` | `version` / `persistent_version` | 段版本合并与 WAL 水位贡献 |
| `lib/shard/src/segment_holder/proxy.rs` | `unproxy_segments` | 两阶段撤代理与失败保留 |
| `lib/shard/src/optimize.rs` | `optimize_segment_propagate_changes` / `finish_optimization` | 慢阶段建段补变更、快阶段换段 |
| `lib/shard/src/optimize.rs` | `unwrap_proxy` | 失败时撤代理保留 COW 段 |
| `lib/segment/src/pending_changes/mod.rs` | `PendingChanges` / `ProxyChanges` / `persisted_version` | 变更缓冲、传播与日志持久化 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`ProxySegment`、`PendingChanges`、`unproxy_segments`、优化链路的全部出处。
- [Qdrant 关于 segment 与优化的文档](https://qdrant.tech/documentation/concepts/storage/)：段、优化器与写时复制的官方说明。
- [Qdrant GitHub PR #7208](https://github.com/qdrant/qdrant/pull/7208)：源码注释引用的 delete 传播正确性讨论。
- [WAL 与段恢复设计说明](https://qdrant.tech/documentation/guides/wal/)：确认水位与重启回放的关系。

## 与主核 / AI 的关系

主核（`engine/db/`）的在线维护同样要在「后台重建结构」与「前台继续读写」之间取舍，对照这一页有五条可迁移的工程经验。

1. **冻结底座 + 增量叠加是通用的在线重建范式。** 代理段让优化线程读一份不变的输入，同时把前台变化记在另一处。给 agent 设计索引重建、compaction、schema 迁移时，都应先问「能不能让重建读不变快照、把增量单独累起来」，而不是原地边改边建。

2. **把易错的时序写进类型，而不是注释。** `UnsyncedProxySegment` 用 `must_use` 与 `finalize` 消费自身，把「写锁内同步掩码」变成类型层面的唯一路径。凡是「必须在某个锁内做一次、且只能做一次」的步骤，都值得用状态类型而不是口头约定来表达。

3. **长时间操作要拆成「慢阶段并发 + 快阶段独占」。** 两阶段传播把大部分耗时放在不阻塞写的地方，独占区只补增量。任何会给 agent 任务带来长尾延迟的维护操作，都应评估能否这样切分，并明确规定锁的获取顺序以防死锁。

4. **失败路径的默认动作是「保留服务态」，不是「回滚一切」。** 代理失败留岗，把失败代价压到「这次没换成、下次重试」。给 agent 的后台任务设计错误恢复时，默认应让在线可服务状态保持完整，而不是为了让状态看起来干净就撤掉还在承担服务的数据结构。

5. **确认水位要覆盖所有临时缓冲。** 代理的 `persistent_version` 让 WAL 敢确认到只活在代理日志里的操作。凡是在主存储之外引入缓冲层（队列、草稿区、代理），都要回答「确认点能不能越过这层缓冲、崩溃后从哪回放」，否则就会出现「用户已收到成功、重启后丢失」的裂缝。
