---
project: redpanda
page_type: overview
display_name: redpanda
repo: https://github.com/redpanda-data/redpanda
license: NOASSERTION
language: C++
stars: 12674
stars_as_of: 2026-11-23
refs:
  - path: src/v/kafka/server/connection_context.cc
    symbols: [parse_vcluster_connection_id]
  - path: src/v/kafka/server/handlers/fetch/fetch_planner.h
    symbols: [make_fetch_planner]
  - path: src/v/kafka/server/handlers/fetch/fetch_plan_executor.h
    symbols: [make_fetch_plan_executor]
  - path: src/v/kafka/server/group.cc
    symbols: [member_assignments]
---

# redpanda

## 一句话职责

redpanda 的机制参考页：覆盖它在 17 个机制分组里的 96 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（96 篇 / 17 组）

### A Kafka 协议入口与连接

- [process_one_request 的包长校验与头部解析](a01-process-one-request.md)
- [dispatch_method_once 的按 key 分派与调度组覆盖](a02-dispatch-method-once-key.md)
- [请求限流的三段延迟累加](a03-topic03.md)
- [响应写回与 in-flight 统计](a04-flight.md)

### B Produce 写入路径

- [acks 到一致性级别映射](a05-acks.md)
- [do_produce_topic_partition 的批次校验门禁](a06-do-produce-topic-partition.md)
- [maybe_recompress_batch 函数内的 codec 判定与重压](a07-maybe-recompress-batch-codec.md)
- [partition_append 的跨核移交与 dispatched 阶段](a08-partition-append-dispatched.md)
- [acks=-1 的 quorum_ack 复制等待](a09-acks-quorum-ack.md)
- [validate_batch 的时间戳与 schema 校验](a10-validate-batch-schema.md)

### C Fetch 读取与会话

- [fetch_planner 的按 shard 分组计划](a11-fetch-planner-shard.md)
- [fetch_plan_executor 的占位响应填充](a12-fetch-plan-executor.md)
- [fetch_read_coalescer 的同 key 读合并](a13-fetch-read-coalescer-key.md)
- [fetch_session_cache 的增量会话复用](a14-fetch-session-cache.md)
- [fetch 的 leader epoch 与错误重映射](a15-fetch-leader.md)
- [fetch_memory_units 的读取额度准入](a16-fetch-memory-units.md)

### D 消费者组与偏移提交

- [join_group 的成员加入与去抖计时器](a17-join-group.md)
- [group_state 五态的合法迁移](a18-group-state.md)
- [rebalance 的协议选择与 assignment 同步](a19-rebalance-assignment.md)
- [group_manager 的分区恢复与版本栅栏](a20-group-manager.md)
- [group_recovery_consumer 的组日志回放](a21-group-recovery-consumer.md)
- [heartbeat_expire 的成员摘除](a22-heartbeat-expire.md)
- [group_stm 的 offset 提交与事务 fence](a23-group-stm-offset.md)

### E 日志段与索引

- [offset_tracker 的 committed/stable/dirty 三水位推进](a24-offset-tracker-committed.md)
- [segment_appender 的 write-behind 与 chunk 合并写](a25-segment-appender-write.md)
- [segment 的滚动与新段创建](a26-segment.md)
- [index_columns 的三列稀疏索引](b01-index-columns.md)
- [offset_to_filepos 的二分定位与小范围扫描](b02-offset-to-filepos.md)
- [disk_log_impl 的 gc 与保留策略](b03-disk-log-impl.md)
- [disk_log_impl 的 truncate 与前缀截断](b04-disk-log-impl-truncate.md)
- [batch_cache 的 LRU 回收与连续覆盖判定](b05-batch-cache-l-r-u.md)
- [offset_translator 的 raft 偏移到 Kafka 偏移翻译](b06-offset-translator-raft.md)

### F raft 复制与共识

- [replicate_batcher 的 item 缓存与合并 flush](b07-replicate-batcher-item.md)
- [replicate_entries_stm 的本机追加与并行 RPC](b08-replicate-entries-stm-r-p-c.md)
- [replication_monitor 的多数派与提交等待](b09-replication-monitor.md)
- [consensus::replicate 的一致性级别分派](b10-consensus-replicate.md)
- [vote_stm 的选举与自投票](b11-vote-stm.md)
- [recovery_stm 的 follower 追平与快照安装](b12-recovery-stm-follower.md)
- [group_configuration 的 voter/learner 变更](b13-group-configuration-voter.md)
- [commit_index 与 last_visible_index 的推进](b14-commit-index-last-visible-index.md)
- [persisted_stm 的本地快照持久化](b15-persisted-stm.md)
- [transfer_leadership 的主动切换与 stepdown](b16-transfer-leadership-stepdown.md)
- [append_entries_buffer 的批量入队与结果传播](b17-append-entries-buffer.md)

### G Seastar 调度与跨核

- [seastar 调度组覆盖与跨核 invoke_on](b18-seastar-invoke-on.md)
- [ssx::thread_worker 的专用线程任务移交](b19-ssx-thread-worker.md)
- [work_queue 与 checkpoint_mutex 的协作](b20-work-queue-checkpoint-mutex.md)
- [sharded_ptr 与 single_fiber_executor 的封装](b21-sharded-ptr-single-fiber-executor.md)

### H 压缩与日志压缩

- [stream_compressor 的 zstd 异步流式压缩](b22-stream-compressor-zstd.md)
- [produce 侧 broker 重压缩的 codec 选择](b23-produce-broker.md)
- [key_offset_map 的 key→最新 offset 维护](b24-key-offset-map-key.md)
- [两阶段日志压缩的 key reducer 与段重写](b25-key-reducer.md)
- [archiver 的分段上传与 manifest 同步](b26-archiver-manifest.md)
- [cloud_storage::remote 的对象存储读写](c01-cloud-storage-remote.md)
- [retention 与云 GC 的协调](c02-retention.md)

### I 集群控制与事务

- [rm_stm 的幂等 producer 状态机](c03-rm-stm-producer.md)
- [topic_table 的分区元数据与跨核同步](c04-topic-table.md)
- [controller_backend 的分区创建与回收](c05-controller-backend.md)
- [partition_balancer_planner 的副本重排](c06-partition-balancer-planner.md)
- [members_backend 的节点加入与下线](c07-members-backend.md)
- [id_allocator_stm 与事务 id 分配](c08-id-allocator-stm.md)

### J 元数据请求与认证

- [api_versions 的协商门禁](c09-api-versions.md)
- [SASL 握手与认证的状态推进](c10-s-a-s-l.md)
- [create_topics 的分区配置校验](c11-create-topics.md)
- [metadata 请求的分区与 leader 填充](c12-metadata-leader.md)
- [consumer_group_heartbeat 的存活上报](c13-consumer-group-heartbeat.md)

### K 读取细节与恢复

- [offset_for_leader_epoch 的纪元定位](c14-offset-for-leader-epoch.md)
- [delete_records 的前缀删除](c15-delete-records.md)
- [batch_reader 的批次解码与压缩适配](c16-batch-reader.md)
- [readers_cache 的段读取器复用](c17-readers-cache.md)
- [compaction_controller 的调度触发](c18-compaction-controller.md)

### L 消费者组元数据与事务

- [offset_commit 的元数据落盘](c19-offset-commit.md)
- [offset_writer 的批量偏移写入](c20-offset-writer.md)
- [group_tx_tracker_stm 的事务组状态](c21-group-tx-tracker-stm.md)
- [describe_groups 的状态与成员汇总](c22-describe-groups.md)

### M 存储抗损坏与后台任务

- [file_sanitizer 的文件完整性检查](c23-file-sanitizer.md)
- [segment_deduplication_utils 的重复批过滤](c24-segment-deduplication-utils.md)
- [backlog_controller 的积压背压](c25-backlog-controller.md)
- [compacted_index_writer 的压缩索引落盘](c26-compacted-index-writer.md)

### N 集群运维与恢复

- [cluster_recovery_manager 的分区恢复编排](d01-cluster-recovery-manager.md)
- [data_migration_backend 的数据迁移](d02-data-migration-backend.md)
- [feature_manager 的版本特性门控](d03-feature-manager.md)
- [drain_manager 的节点排空](d04-drain-manager.md)
- [self_test_backend 的磁盘自检](d05-self-test-backend.md)

### O 认证、配额与主题校验

- [ACL 与 SASL 认证后的授权判定](d06-a-c-l-s-a-s-l.md)
- [client_quota 的吞吐配额计算](d07-client-quota.md)
- [topic_validators 的配置合法性检查](d08-topic-validators.md)
- [offset_metadata 的 epoch 与提交时间戳](d09-offset-metadata-epoch.md)
- [producer_state_manager 的幂等状态回收](d10-producer-state-manager.md)

### P 云主题与分层数据

- [cloud_topics 的读写分层](d11-cloud-topics.md)
- [shadow_link 的元数据转换](d12-shadow-link.md)
- [datalake 用量统计的节流](d13-datalake.md)
- [usage_manager 的指标聚合](d14-usage-manager.md)

### Q 可观测性与请求细节

- [kafka_probe 的请求指标采集](d15-kafka-probe.md)
- [queue_depth_monitor 的并发深度限制](d16-queue-depth-monitor.md)
- [fetch_metadata_cache 的分区元数据缓存](d17-fetch-metadata-cache.md)
- [log_eviction_stm 的日志驱逐状态](d18-log-eviction-stm.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/redpanda-data/redpanda`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [redpanda 源码仓库](https://github.com/redpanda-data/redpanda)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。redpanda 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
