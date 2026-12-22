---
project: qdrant
feature: collection-management-api
title: 集合管理 API：建、改、删、快照四条动作怎么落进同一条元操作通道
page_type: feature
schema_version: 2
refs:
  - path: src/actix/api/collections_api.rs
    symbols: [create_collection, update_collection, delete_collection, WaitTimeout]
  - path: lib/storage/src/content_manager/collection_meta_ops.rs
    symbols: [CollectionMetaOperations, CreateCollectionOperation, UpdateCollectionOperation, UpdateCollection, DeleteCollectionOperation]
  - path: lib/storage/src/dispatcher.rs
    symbols: [submit_collection_meta_op, await_consensus_sync]
  - path: lib/storage/src/content_manager/toc/collection_meta_ops.rs
    symbols: [perform_collection_meta_op, update_collection, delete_collection]
  - path: lib/storage/src/content_manager/toc/create_collection.rs
    symbols: [create_collection]
  - path: lib/storage/src/content_manager/consensus_manager.rs
    symbols: [propose_consensus_op_with_await]
  - path: lib/collection/src/collection/collection_ops.rs
    symbols: [update_hnsw_config_from_diff, recreate_optimizers_background]
  - path: lib/collection/src/config.rs
    symbols: [CollectionConfigInternal, is_core_config_updated]
  - path: lib/storage/src/content_manager/snapshots/mod.rs
    symbols: [do_create_full_snapshot, do_delete_full_snapshot]
  - path: src/common/collections.rs
    symbols: [do_create_snapshot]
---

# 集合管理 API：一个带参数的集合，怎么写进目录，又怎么被改

## 先讲个场景

数据团队用一份脚本上了新项目：建一个名为 `support_tickets` 的集合，先把 HNSW 的 `ef_construct` 调低想快点建图，等压测发现召回率不够，再发一个 PATCH 把它提高到 128，顺手把 `on_disk_payload` 关掉想省内存。运维同时关掉了一个副本，结果 PATCH 返回成功，但他们查索引仍然发现部分段落还在用旧参数；再过两天的备份任务请求“给我一份集合快照”，脚本里用的却是另一条路径。

这三件事看起来都是“管集合”，但走的并不是同一条内部通道：创建和改配置是带参数的元操作，删除也是元操作，而生成快照是另一类动作。本章沿着 REST 集合管理接口把请求先送到哪、被谁校验、失败了会不会留下半个集合、改完配置以后什么时候才真正生效串起来。读完应该能回答：为什么同一个 PUT 发两次，第二次并不等于幂等成功；为什么 PATCH 的返回码不能当作“新索引已建好”；快照接口为什么需要比普通读写更高的权限。

## 一句话职责

集合管理 API 是 Qdrant 控制面的入口层，它把 HTTP 上的“建集、改集、删集、改别名、看集群信息”这类请求翻译成 `CollectionMetaOperations` 这组已定型的元操作，再交给 `Dispatcher` 走共识与应用；读取类接口则直接拿当前 `TableOfContent` 里的 `Collection` 状态返回。本页聚焦前一类写操作，顺带说明同一路由文件里相邻的快照与集群操作处在哪些不同的实现位置。

## 机制是什么

### HTTP 路由只是薄薄的一层翻译

`src/actix/api/collections_api.rs` 里，创建是 `PUT /collections/{collection_name}`，改配置是 `PATCH`，删除是 `DELETE`，三者处理器都把 `Json` 请求体交给 `CreateCollectionOperation::new` 或 `UpdateCollectionOperation::new` 构造出操作对象，再统一走 `dispatcher.submit_collection_meta_op(...)`。处理器本身没有重试、没有加锁、也不去比较旧配置，它只负责把路径里的名字和请求体装进一个枚举变体，然后等结果。

读取类则完全是另一条路：`get_collections`、`get_collection`、`get_collection_existence` 等处理器用 `dispatcher.toc(&auth, &pass)` 直接取当前 `ToC`，再调用 `do_get_collection` 这类公共读函数。它们不需要共识，响应速度也完全由内存里的目录决定，因此“刚建完集合、另一台节点立刻列举却看不到”是共识传播时延的正常现象，不是读接口的 bug。

### 先过校验，再决定要不要进共识

`CreateCollectionOperation::new` 里除了 `validate()` 还调用 `validate_vector_names()`。注释写得很直白：派生的 `Validate` 只检查 `BTreeMap` 的**值**，不检查**键**，所以向量名的合法性要另外手动跑一遍；gRPC 的 proto 约束可能落后于内部约束，因此把校验放在构造操作对象这个所有入口共用的咽喉处，比放在某一个 HTTP 处理器里更可靠。校验失败的请求拿不到任何操作对象，后面也就不会碰共识。

### 写操作一律提交给共识，不是直接改目录

`Dispatcher::submit_collection_meta_op` 的第一件事是 `auth.check_collection_meta_operation(&operation)` 做权限判断；接着给 `CreateCollection` 补上 `created_at` 时间戳；如果配置了共识状态，就进入分布式分支：自动分片时先用 `suggest_shard_distribution` 算出分片到节点的分配方案并记下期望操作，再把 `CollectionMetaOperations::CreateCollection` 包进 `ConsensusOperations::CollectionMeta` 交给 `propose_consensus_op_with_await`。这个函数先在超时内等 leader 建立，再用 `broadcast` 通道等待本地应用的回执，同一操作若已在处理中则直接订阅已有的 sender。

### 没有共识时走同步应用

单机部署里 `consensus_state` 是 `None`，`submit_collection_meta_op` 直接生成 UUID 后调用 `toc.perform_collection_meta_op`。这就是“建集改集删集”在单机与集群两种形态下的分岔口：前者是函数调用，后者是提案加等待。

### 建集时的重名判断有两个位置

`TableOfContent::create_collection` 先用一把 `collection_create_lock` 互斥，再在 `collections` 读锁下 `validate_collection_not_exists`；还会检查 `max_collections` 上限与别名是否重名。这些都发生在真正创建 `Collection` 之前。真正插入时还会再校验一次，如果一个同名集合此前已经存在，会把旧的停掉并释放，但源码里那是一个 `debug_assert`，正常路径靠前置检查拒绝。

### 删除也是元操作，可重入

`delete_collection` 在 `collection_create_lock` 下先拆别名映射，再从 `collections` 映射里摘掉集合，优雅停机、`try_unwrap_with_timeout_async` 等它释放，最后把目录挪到删除临时区由阻塞任务清理。如果集合根本不在内存里，只返回 `false`，不报错；这也是删除可以被安全重放的原因，和创建拒重名形成对照。

### 修改配置先比出一份差异

`TableOfContent::update_collection` 不直接改：它先克隆当前配置，用 `apply_collection_config_diffs` 把 diff 应用到副本上做校验，失败就整体放弃；然后用 `is_core_config_updated` 判断核心配置是否变了（`params`、`hnsw_config`、`optimizer_config`、`quantization_config`），变了或有优化器错误时才 `recreate_optimizers_background`，最后无论变没变都 `trigger_optimizers` 叫醒优化器。注释特别说明：如果每次运行都重发同一份配置就重建优化器，会反复取消进行中的优化、留下多余段。

### 优化器在后台重建，不阻塞共识线程

`recreate_optimizers_background` 用状态机做 single-flight：没有任务在跑才起一个，已有则把请求合并成“完成后再跑一遍”。任务里为每个 shard 调 `on_optimizer_config_update`，等全部完成后再检查是否追加了请求。源码注释提醒这个函数不能取消，必须跑完，否则可能留下死掉的 worker。

### 快照和集群操作不在同一个提交通道

`do_create_snapshot` 属于权限检查后直接 `toc.create_snapshot` 的一类动作，full snapshot 的 `do_create_full_snapshot` 需要 `manage()` 权限；它们不经过 `submit_collection_meta_op`。集群改写 `update_collection_cluster` 才走元操作并明确要求分布式模式。所以“集合管理 API”实际包含三种实现形态，不能一概而论。

### 读接口直接看目录

列举集合这类只读操作不走共识，谁拿到当前 `ToC` 写着什么就是什么，这也是控制面与数据面分离的自然结果：控制面决定“长什么样”，数据面（点的读写）才真正决定数据的可见性。

### 路由注册顺序有约束

`config_collections_api` 注释写着顺序很重要：`update_aliases` 必须先注册，否则 `/collections/aliases` 会被 `/collections/{collection_name}` 抢先匹配。这是一个与机制无关却常被踩到的细节：新增子路径时要放进正确的序列位置。

## 数据结构长什么样

元操作集中在 `lib/storage/src/content_manager/collection_meta_ops.rs` 的 `CollectionMetaOperations` 枚举里：`CreateCollection(CreateCollectionOperation)`、`UpdateCollection(UpdateCollectionOperation)`、`DeleteCollection(DeleteCollectionOperation)`、`ChangeAliases`、`Resharding`、`TransferShard`、`SetShardReplicaState`、`CreateShardKey`、`DropShardKey`、`CreatePayloadIndex`、`DropPayloadIndex`、`CreateNamedVector`、`DeleteNamedVector` 以及空载荷 `Nop { token }`。它们是共识日志里的消息，也是各节点应用的输入，因此 `#[serde(rename_all = "snake_case")]` 保证线上序列化稳定。

`CreateCollection` 承载建集参数：`vectors: VectorsConfig`、`shard_number`、`sharding_method`、`replication_factor`、`write_consistency_factor`、`payload`、`id_tracker`、`hnsw_config`、`wal_config`、`optimizers_config`、`quantization_config`、`sparse_vectors`、`strict_mode_config`、`metadata`、`created_at`。多数可选字段的语义是“不填就取服务级默认值”，由 `create_collection` 把这些 `Option` 与 `CollectionConfigInternal` 合并。

`CreateCollectionOperation` 在请求之外多带一个 `distribution: Option<ShardDistributionProposal>`，只在分布式路径上有值；`UpdateCollectionOperation` 则带 `shard_replica_changes: Option<Vec<replica_set::Change>>`，让副本状态迁移与配置修改可以一起提交。`UpdateCollection` 用差量类型：`VectorsConfigDiff`、`OptimizersConfigDiff`、`CollectionParamsDiff`、`HnswConfigDiff`、`QuantizationConfigDiff` 等，每个字段为 `None` 就是“不改”。`DeleteCollectionOperation(pub String)` 只有一个名字。

目录这一侧，持久状态是 `CollectionConfigInternal`（`params`、`hnsw_config`、`optimizer_config`、`wal_config`、`quantization_config`、`strict_mode_config`、`uuid`、`metadata`、`created_at`），内存映射是 `ToC.collections` 的 `RwLock`，以及用于并发保护的 `collection_create_lock`。

日常读接口返回的 `CollectionInfo` 则是另一份视图：它把配置、`payload_schema`、`points_count`、`segments_count`、`status` 等可观察量拼在一起，其中一部分是估算值而非精确计数，所以客户端不该拿它来做数据核对。

同样是“配置”，创建请求、修改请求与落盘后的完整配置并不是同一个类型：创建用的是完整参数，修改用的是每个字段都可为空的差量，落盘的是已经与默认值合并后的全集。读一份旧配置、改掉其中一个字段、再存回去，走的不是同一条表示路径，这一点在给客户端做代码生成时尤其容易忽略。

快照这一侧的结构又是另一份：`SnapshotConfig` 保存 `collections_mapping`（集合名到快照文件名的映射）与 `collections_aliases`（别名到集合名的映射），全量快照把各集合快照与这份配置一起打包。它描述“打包时刻目录里有什么”，与运行时的 `collections` 映射没有共享，所以恢复一份旧快照不会改变现存别名，除非恢复动作本身去重建目录。理解这三组结构的区别——操作、持久配置、快照清单——就不会把“删除集合”与“删除它的快照文件”混为一谈，也不会把读接口返回的估算字段当成权威状态。需要把握的原则是：真正被共识复制的只有第一组，后两组都是某个节点本地的产物；这些内容可以不同步，但都不会反过来改写共识日志里的历史。三者各自的序列化稳定与否也单独对待：只有第一组定义了面向日志的 `serde` 契约，第二组与第三组只服务于本地读取与恢复。

## 怎么实现的

### 一个 PUT 从正文字段到分片分配

`CreateCollection` 在 HTTP 层先被反序列化；如果启用了 `strict_mode_config`，`check_strict_mode` 会按集合约束拒绝某些字段。进入 `submit_collection_meta_op` 时，自动分片模式下先调用 `suggest_shard_distribution`，把请求的 `shard_number` 与对端数换算成分片到节点的映射，并把每个分片的 `initialize_replica` 记进 `expect_operations`，作为后续等待的名单。

### 提案之后还有进度状态要看

源码注释写明：`CreateShardKey` 的等待分三步——等共识接受本机上的操作、等本机全部分片就绪、等远端节点同步到至少当前状态。`CreateCollection` 走的是同一套机制，`collection_create_lock` 保证同一时刻只有一个建集动作在改目录。

### 超时字段的语义

`WaitTimeout` 的定义是 `timeout: Option<u64>`，带 `#[validate(range(min = 1))]`，所以 `timeout=0` 会被校验器拒绝，`Timeout` 默认不传就用服务端默认值。它限制的是调用方愿意为“共识确认 + 同步”等多久，而不是单机形态下的应用时长。

### 未指定 UUID 时的生成策略

`CreateCollection` 有 `uuid: Option<Uuid>` 与 `created_at`。分布式路径里如果调用方显式给了 UUID，日志会警告并改用新随机 UUID；单机路径会在应用之前补上 UUID。这样迁移到集群时不需要另行生成。

### 修改参数的顺序

`update_collection` 依次处理 `optimizers_config`、`params`、`hnsw_config`、`vectors`、`quantization_config`、`sparse_vectors`、`metadata`，每项调对应 `update_*_from_diff`，都会在写锁内改内存配置并调用 `save` 落盘。随后按前面的判断决定是否重建优化器，最后 `trigger_optimizers`。部分失败会在中途留下已写入的配置，这一点不像理论上希望的全有或全无。

### 新建、删除与白名单的相互作用

权限检查 `auth.check_collection_meta_operation` 是在 `submit_collection_meta_op` 入口做的，而 `create_collection` 里又检查了 `max_collections`；两者都在共识之前完成，因此在集群里稳定失败，不会写入一条注定失败的日志。

### 删除后磁盘清理是延时的

删除只在内存里摘掉并触发后台清理，磁盘上真正 `remove_dir_all` 的耗时与删除接口无关。同一进程中“删了又建同名集合”若发生太快，新的创建把集合标记成一个不存在的状态，随后把旧的停掉，再由上层去等待释放。

### 元操作在只有一个节点时也要落地方可返回

`perform_collection_meta_op` 是一条伴随 `general_runtime` 的同步入口，带 `Nop` 变体作为空操作写入。这使副本、集群元数据可以复用同一套消息结构，而不是为每种动作发明一种广播。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="qdrant-collection-create-consensus-sequence" data-kind="sequence-diagram" data-title="建集请求经共识落盘再广播的往返时序"></figure>

一次 `PUT /collections/support_tickets` 带来三处变化：HTTP 处理器把 JSON 解成 `CreateCollectionOperation`，这是一份内存对象，不碰磁盘；`Dispatcher` 给它补 `created_at`、算分片分布、生成 UUID，然后把 `CollectionMetaOperations::CreateCollection` 包成共识条目提案出去；共识接受后各节点 `apply`，`TableOfContent::create_collection` 在 `collections` 映射里插入新的 `Arc<Collection>`，并调用 `on_peer_created` 把本机分片从初始化状态推到 `Active`。请求方等的是“本地已应用”的回执，`expect_operations` 还要等所有分片的激活信号；只有都等到，才给客户端返回成功。若其中任何一步超时，客户端拿到错误，但提案可能已经进入日志并被别处应用——于是集合可能完整存在、可能只存在一部分。

<figure class="wiki-viz" data-viz="qdrant-collection-rename-conflict-flow" data-kind="flow-chart" data-title="同名建集冲突时的拒绝分叉流程图谱"></figure>

冲突的路径更短。图从“收到建集请求”开始：校验失败直接拒绝；校验通过后，在线上的已存在集合名走 `validate_collection_not_exists` 返回错误；别名映射里有同名条目也报错；到了 `max_collections` 上限还报错。这里没有“存在就覆盖”的分支，因此建集不是幂等的——重复发送第一次成功、第二次报错，调用方需要把这种错误当作“已经存在”处理。

<figure class="wiki-viz" data-viz="qdrant-collection-config-diff-state" data-kind="state-diff" data-title="更新配置前后同集参数生效边界图"></figure>PATCH 的数据变化分两层。配置层：`config_after` 副本先被 `apply_collection_config_diffs` 试算，失败就不写；试算成功才逐项 `update_*_from_diff` 并 `save`，所以新参数立刻体现在后续 `get_collection` 返回的配置里。索引层：已有段不会因为配置改了就自动重写，只有优化器被唤醒、在后台完成合并或重建之后，新的 HNSW/量化参数才会体现在这些段上；期间旧段仍按旧参数服务，直到被新段替换。这解释了“改配置立即返回、但调优效果要等”。对一次调用方来说，他手里的 `get_collection` 响应在 PATCH 返回后已经是新值，但同样时间窗口里发来的检索请求仍可能命中旧段，这不是两个接口互相矛盾，而是数据实体与生效载体不同导致的正常现象。要判断“追平”是否完成，应看优化器的状态与段数量，而不是反复读配置。

## 关键取舍

把校验放在操作构造处，而不是只放在 HTTP 提取器，是因为同一份操作会从 REST、gRPC、内部复制三条路进来，任何一条漏检都可能让不一致的操作进入共识日志。代价是 `CreateCollectionOperation::new` 成为一个越来越“重”的构造函数，字段一多，它要做的名字检查、嵌套校验就都要同步维护，且 gRPC 的 proto 约束必须与这里保持同步。

写操作统一走共识、读操作直接看目录，是控制面系统最常见的一致性折中：目录变更少而重要，值得排队、编号、可回放；列举请求多而且容忍轻微滞后，没必要也让它们过一遍日志。代价是“刚写完立刻读”在集群里不一定可见，测试里要区分“写入成功”和“跨节点可见”。

改配置不强制重建优化器，而是用 single-flight 后台任务合并多次请求并延后生效，换来的是共识线程不被长时间的优化打断、连续 PATCH 不会反复取消进行中的优化；代价是新参数对旧段生效有延迟，并且要接受“配置已新、索引旧”的中间态。

## 边界与常见误解


- 建集不是 upsert：同名已存在会被 `validate_collection_not_exists` 拒绝，而不是覆盖；想改参数用 PATCH，PATCH 不会顺带覆盖没提到的字段，`None` 就是保持不变。
- `timeout` 只控制等待，不撤销操作。请求超时后，共识可能已经提交，集合可能已经存在或被部分应用。
- 快照不是元操作：`do_create_snapshot` 与 `do_delete_full_snapshot` 分别要 `write().extras()` 与 `manage()` 权限，且不经过 `submit_collection_meta_op`，不能因为同属管理接口就预期它们走共识。
- `max_collections`、同名别名冲突都是建集失败的合法原因，不在名字校验之中。
- `recreate_optimizers_background` 只在核心配置变化或优化器有错时触发；重发同一份配置只是重新唤醒优化器，不会取消正在进行的优化。
- 清单里“写类操作经共识落盘后广播”对应的是分布式形态；单机形态没有共识，`submit_collection_meta_op` 直接 `perform_collection_meta_op`。
- `get_optimizations`、`get_collection_memory` 这类观测接口在鉴权后用 `unchecked` 的验证通行证直读目录，它们不改变任何状态，也不参与共识，不该被当成管理写入。
- 有人以为 PATCH 之后立刻检索就能用上新 HNSW 参数，或者以为返回成功就代表所有节点都已完成同步；源码只保证本地应用与一定时限内的同步尝试，超时是警告而不是回滚。
- 删除接口对不存在的集合返回 `false` 而非报错，这让运维脚本可以放心重放删除；创建接口则相反，重复建集一定报错，两者不对称是设计选择而非疏漏。
- 修改配置失败时可能已经写入前几项，所谓“要么全改要么不改”只在校验阶段成立，落盘阶段是逐项进行，不能当成事务。

## 源码落点

HTTP 入口在 `src/actix/api/collections_api.rs` 的 `create_collection`、`update_collection`、`delete_collection` 与 `WaitTimeout`；元操作定义在 `lib/storage/src/content_manager/collection_meta_ops.rs`；提交与共识等待在 `lib/storage/src/dispatcher.rs` 的 `submit_collection_meta_op` 与 `await_consensus_sync`；应用在 `lib/storage/src/content_manager/toc/collection_meta_ops.rs` 的 `perform_collection_meta_op`、`update_collection`、`delete_collection`；建集实现与拒绝条件在 `lib/storage/src/content_manager/toc/create_collection.rs`；提案等待在 `lib/storage/src/content_manager/consensus_manager.rs` 的 `propose_consensus_op_with_await`；配置差异落盘与优化器重建在 `lib/collection/src/collection/collection_ops.rs`；核心配置判定在 `lib/collection/src/config.rs` 的 `is_core_config_updated`。

## 参考

- [Qdrant 集合管理文档](https://qdrant.tech/documentation/concepts/collections/)：公开接口的语义说明，用于对照源码中的拒绝条件与默认值。
- [Qdrant 优化器文档](https://qdrant.tech/documentation/optimization/)：解释优化器如何从段产生新段，本页只涉及其被重建的触发点。

## 与主核 / AI 的关系

对检索主核来说，本页给出了一条可复用的控制面模板：把“集合形状”的改动抽象为一条可序列化的元操作，用一个入口统一校验与去重，再交给共识或单机应用；读路径则允许直接读目录。对模型侧的运维工具，最重要的是三个边界：创建冲突要当作“已存在”处理、配置变更的生效是分层的、超时错误不等于失败。把这三条写进工具描述，模型才不会在脚本里“重发一次建集”或者把 PATCH 的 200 当作索引已经调优完成。
