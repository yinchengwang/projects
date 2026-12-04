---
project: quickwit
feature: cluster-gossip
title: Chitchat 集群成员与就绪状态
page_type: feature
schema_version: 1
refs:
  - path: quickwit/quickwit-cluster/src/cluster.rs
    symbols: [Cluster, change_stream_with_initial, parse_indexing_tasks, ready_nodes]
  - path: quickwit/quickwit-cluster/src/member.rs
    symbols: [ClusterMember, ENABLED_SERVICES_KEY, READINESS_KEY, is_ready]
  - path: quickwit/quickwit-cluster/src/change.rs
    symbols: [ClusterChange, compute_cluster_change_events, ClusterChangeStream]
  - path: quickwit/quickwit-proto/protos/quickwit/cluster.proto
    symbols: [ChitchatId, NodeState, ClusterService]
---
## 一句话职责

用 chitchat 这个 gossip 库维护一张「谁还活着、谁已经就绪、各自跑哪些服务、各自在索引什么」的成员表，并把成员变化以事件流的形式发给订阅者。

## 机制是什么

Quickwit 不自研成员协议，直接引入 chitchat（同为 quickwit-oss 出品的 gossip 库），只负责把「业务上关心的节点属性」映射成 chitchat 的键值对。`Cluster` 的字段暴露了这条分工：`cluster_id`、`extra_cluster_ids`、`self_chitchat_id`、`gossip_listen_addr`、`channel_factory`、`gossip_interval`，加上一个 `inner: Arc<RwLock<InnerCluster>>`。

**节点身份是「id + 启动时间戳」。** `ClusterMember.node_id` 的注释写明：「The Chitchat node ID is the concatenation of the node ID and the start timestamp: `{node_id}/{start_timestamp}`.」`generation_id` 是 `GenerationId`，注释是「The start timestamp (seconds) of the node」。这条设计让「同一台机器重启」成为一个可区分的事件，而不是同一节点的属性更新。

**成员属性都表达成 chitchat 的字符串键。** 常量集中在 `member.rs`：`GRPC_ADVERTISE_ADDR_KEY = "grpc_advertise_addr"`、`ENABLED_SERVICES_KEY = "enabled_services"`、`PIPELINE_METRICS_PREFIX = "pipeline_metrics:"`、`READINESS_KEY = "readiness"`（值域 `"READY"` / `"NOT_READY"`）、`AVAILABILITY_ZONE_KEY = "availability_zone"`、`STANDALONE_COMPACTORS_KEY = "standalone_compactors"`、`INDEXING_CPU_CAPACITY_KEY = "indexing_cpu_capacity"`。读取靠 `NodeStateExt` 上的小方法：`is_ready` 判 `get(READINESS_KEY) == Some("READY")`，缺失即 false；`availability_zone` 与 `enable_standalone_compactors` 同理。

**就绪是显式的两值状态，不是「活着」。** `Cluster::join` 写入的初始键值里 `READINESS_KEY` 固定初始化为 `READINESS_VALUE_NOT_READY`，之后由 `set_self_node_readiness(true)` 显式翻转。这意味着「进程起来了但还不能服务」是一个可被集群看见的状态，而不是靠健康检查超时猜。

**三种视角：live、ready、以及「就绪快照 + 变更流」。** `live_nodes()` 返回所有活节点，注释解释了为什么需要它：「live nodes is useful for cases where ready nodes isn't specific enough- such as when enabling split compaction, and needing to be sure all nodes in the cluster respect the same merge architecture, regardless of their readiness」；`ready_nodes()` 只留 `is_ready` 为真的；`change_stream_with_initial()` 返回 `(Vec<ClusterNode>, ClusterChangeStream)`，注释说明它比 `change_stream()` 强在哪：「The write lock is held for the duration of the snapshot so the returned pair is consistent: no change event can arrive between the snapshot and the first stream item.」

**变更事件是三态枚举。** `ClusterChange` 只有 `Add(ClusterNode)`、`Update { previous, updated }`、`Remove(ClusterNode)`；`ClusterChangeStream` 是一个 `UnboundedReceiverStream` 的薄包装。

**protobuf 侧的 `cluster.proto` 只服务一条 RPC。** `service ClusterService` 只有一个 `FetchClusterState`，返回 `cluster_id` 与 `node_states`；`NodeState` 由 `ChitchatId` 与一串 `VersionedKeyValue`（带 `version` 与 `DeletionStatus`）组成——gossip 的数据模型被原样暴露成 RPC，好让「抓一次集群状态」成为可远程调用的诊断动作。

## 怎么实现的

**join 一次性把自描述写进 gossip。** `Cluster::join` 先构造 `extra_liveness_predicate`：一个节点必须同时有 `ENABLED_SERVICES_KEY` 与 `GRPC_ADVERTISE_ADDR_KEY` 才算「活着」，否则视同未就绪；再构造初始键值三元组（服务集、gRPC 地址、`NOT_READY`），有可用区再加一条、最后补 `standalone_compactors`；然后 `spawn_chitchat(config, initial_key_values, transport)`。

**每秒级的三条后台任务。** join 之后依次 `spawn_metrics_task`、`spawn_catchup_callback_task`、`spawn_change_stream_task`。`catchup_callback` 是一个 `watch::channel(())` 的发送端，chitchat 在追赶完成后回调它——也就是「我刚追上集群状态」这一事件被显式建模，而不是靠 sleep。

**变更判定用有序双流 diff。** `compute_cluster_change_events` 的签名里同时有 `previous_node_states` 与 `new_node_states`，实现用 `previous_node_states.iter().diff_by_key(new_node_states.iter())`；三种 `KeyDiff` 分别处理：`Added` 走 `compute_cluster_change_events_on_added`、`Unchanged` 但 `max_version()` 变了走 `compute_cluster_change_events_on_updated`、`Removed` 走 `compute_cluster_change_events_on_removed`。注释总结说「Compares the digests of the previous and new set of lives nodes, identifies the changes that occurred in the cluster, and emits the corresponding events, focusing on ready nodes only.」

**重入会先发一次 Remove 再发 Add。** `compute_cluster_change_events_on_added` 里若发现同一 `node_id` 已有旧条目，则先判代际：「ignoring node `{}` rejoining the cluster with a lower generation ID」——低代际直接丢弃；否则 `previous_node_entry.remove()`，若旧节点当时是就绪的就先 `event.push(ClusterChange::Remove(previous_node))`，随后对新节点 `warmup_channel(new_node.channel()).await` 再 `push(Add)`。

**就绪翻转会预热 gRPC 通道。** 在 `compute_cluster_change_events_on_updated` 里，判据是 `!previous_node.is_ready && updated_node.is_ready` 才 `warmup_channel(...)`——即「刚变就绪」这一瞬间提前建连，避免第一个请求吃握手延迟。

**订阅有两套语义。** `change_stream()` 在写锁里把当前就绪节点重放成 `Add` 事件再注册订阅者，注释是「so no change can slip through unobserved」；`change_stream_with_initial()` 则把初始集合作为 `Vec` 返回，注释说明「Unlike `change_stream()`, the initial ready set is returned as a `Vec` rather than replayed as individual `Add` events.」`Cluster::wait_for_ready_members` 就用后者，先断言初始集合已满足条件再等后续事件。

**索引任务被序列化成带前缀的键。** `INDEXING_TASK_PREFIX = "indexer.task:"`，`parse_indexing_tasks(node_state)` 从节点键值里抽出所有带该前缀的条目反序列化成 `IndexingTask`；这样控制面只需读 gossip 就能知道「谁在索引哪个索引的哪些分片」，不必再发一次 RPC。

**索引 CPU 容量解析失败按 0 处理。** `parse_indexing_cpu_capacity` 在键缺失时返回 `CpuCapacity::zero()`，解析失败时 `error!` 后同样返回 0——调度器据此判「这台机器暂时不能接活」，而不是崩掉。

## 关键取舍

**源码事实：** `cluster.rs` 的 `MARKED_FOR_DELETION_GRACE_PERIOD`（生产 15 分钟 / 测试 2.5 秒）、`INDEXING_TASK_PREFIX = "indexer.task:"`、`extra_liveness_predicate` 要求两个键都存在、`change_stream_with_initial` 的「held for the duration of the snapshot」；`member.rs` 的六个键常量与 `is_ready` 的「缺失即 false」、`NodeState::size_bytes` 的「TODO: Expose more accurate size of the state in Chitchat.」；`change.rs` 的「ignoring node … with a lower generation ID」与「focusing on ready nodes only」；`cluster.proto` 的 `FetchClusterState` 单 RPC。

**架构推论：** 用 gossip 而不是中心注册中心，让「新增一个 searcher 节点」不需要任何配置变更；代价是成员视图有传播延迟，且「活着」与「就绪」必须拆成两个概念。

**架构推论：** 把节点属性全塞进字符串键值，换来的是「任意新属性都能零协议变更上线」（只要约定好键名），代价是类型安全全靠解析侧兜底，`parse_indexing_cpu_capacity` 的 0 兜底就是代价的具体形态。

**架构推论：** `change_stream_with_initial` 用「快照 + 订阅」在同一个写锁内完成，是避免「漏事件」的标准做法；`change_stream()` 的重放方案则把一致性成本转嫁给调用方。

**而有一处主核明显更强：集群状态的可查询性。** 主核 `engine/db/` 的系统目录与 `pg_stat_*` 视图让「谁在等锁、谁持有快照」这类跨进程状态可被 SQL 查询；Quickwit 的成员信息只能通过 `FetchClusterState` 抓一份快照，且 `NodeState` 里全是字符串键值，没有结构化索引，也没有历史。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-cluster/src/cluster.rs` | `Cluster` | chitchat 句柄 + 成员表 + 订阅者集合 |
| `quickwit/quickwit-cluster/src/cluster.rs` | `change_stream_with_initial` | 写锁内取就绪快照并订阅后续变更 |
| `quickwit/quickwit-cluster/src/cluster.rs` | `ready_nodes` | 只返回 is_ready 为真的节点 |
| `quickwit/quickwit-cluster/src/cluster.rs` | `parse_indexing_tasks` | 从 `indexer.task:` 前缀键还原索引任务 |
| `quickwit/quickwit-cluster/src/member.rs` | `ClusterMember` | 节点身份的完整快照（服务集、地址、就绪、可用区） |
| `quickwit/quickwit-cluster/src/member.rs` | `ENABLED_SERVICES_KEY` | 节点启用哪些服务的 gossip 键 |
| `quickwit/quickwit-cluster/src/member.rs` | `READINESS_KEY` | `READY` / `NOT_READY` 两值就绪键 |
| `quickwit/quickwit-cluster/src/member.rs` | `is_ready` | 键缺失即视为未就绪 |
| `quickwit/quickwit-cluster/src/change.rs` | `ClusterChange` | Add / Update / Remove 三态事件 |
| `quickwit/quickwit-cluster/src/change.rs` | `compute_cluster_change_events` | 有序 diff 两版成员状态 |
| `quickwit/quickwit-cluster/src/change.rs` | `ClusterChangeStream` | 无界信道包装的事件流 |
| `quickwit/quickwit-proto/protos/quickwit/cluster.proto` | `ChitchatId` | node_id + generation_id + gossip 地址 |
| `quickwit/quickwit-proto/protos/quickwit/cluster.proto` | `NodeState` | 一组带版本与删除状态的键值 |
| `quickwit/quickwit-proto/protos/quickwit/cluster.proto` | `ClusterService` | 只提供 FetchClusterState 的 RPC 服务 |

## 参考

- [Quickwit 源码：quickwit-cluster](https://github.com/quickwit-oss/quickwit/tree/main/quickwit/quickwit-cluster)
- [chitchat 仓库（quickwit-oss 的 gossip 库）](https://github.com/quickwit-oss/chitchat)
- [Quickwit 源码：cluster.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-cluster/src/cluster.rs)
- [Quickwit 的部署模式文档](https://quickwit.io/docs/deployment/deployment-modes)

## 与主核 / AI 的关系

Quickwit 的集群成员层与主核 `engine/db/` 里的进程内共享状态结构，在「谁在做什么」这个问题上分属两种世界观：一个是去中心的最终一致视图，一个是单实例的强一致共享内存。

**其一，gossip vs 共享内存。** 前者靠周期性交换与版本号收敛，容忍短暂不一致；后者靠 latch 与原子操作，读者要么看到旧值要么看到新值。

**其二，`generation_id` vs 会话号。** Quickwit 用启动时间戳区分「同一个 id 的新生命周期」，让重入成为一个显式事件；主核用后端 PID 与事务号表达同类语义，粒度更细。

**其三，`READINESS_KEY` vs 服务状态位。** 前者的就绪由进程自己置位，集群只负责传播；主核的服务状态由内部状态机维护，外部只能观察不能声明。

**其四，键值属性 vs 系统目录。** 前者扩展零成本、查询靠解析；后者的字段是固定 schema，查询走索引，但加字段要过 DDL。

**其五，`change_stream_with_initial` vs 快照隔离。** 前者用「同一把写锁内取快照并订阅」保证不漏事件；主核用 MVCC 快照保证「一次扫描看到同一时刻」，两者都在对抗同一个问题——「快照与增量之间的缝」。

对 agent 工程的 5 条启示：其一，**把「活着」与「就绪」分成两个概念**，否则滚动发布会被误判成故障；其二，**用启动时间戳参与身份**，同一节点重启才能被识别为不同代际而不是属性漂移；其三，**快照与订阅要在同一临界区内完成**，`change_stream_with_initial` 是这个模式的干净样板；其四，**订阅式一致性要显式建模**，`catchup_callback` 把「追上」变成一个事件，比 sleep 可靠；其五，**解析失败要有确定的退化值**，CPU 容量解析失败按 0 处理，让调度器保守而不是崩掉。
