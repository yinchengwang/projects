---
project: pulsar
page_type: overview
display_name: pulsar
repo: https://github.com/apache/pulsar
license: Apache-2.0
language: Java
stars: 15369
stars_as_of: 2026-11-23
refs:
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/ServerCnx.java
    symbols: [State]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/BrokerService.java
    symbols: [BrokerService]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/Producer.java
    symbols: [Producer]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/Consumer.java
    symbols: [Consumer]
---

# pulsar

## 一句话职责

pulsar 的机制参考页：覆盖它在 8 个机制分组里的 89 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（89 篇 / 8 组）

### A 协议入口与连接

- [handleLookup 的 topic 查找响应](a01-handle-lookup-topic.md)
- [handleProducer 的 producerId 预占与异步建连](a02-handle-producer-producer-id.md)
- [buildProducerAndAddTopic 的 topicEpoch 协商](a03-build-producer-and-add-topic-topic-epoch.md)
- [handleSend 到 sendReceipt 的发布回执链](a04-handle-send-send-receipt.md)
- [handleSubscribe 的订阅建立](a05-handle-subscribe.md)
- [handleAck 的确认入口与 topic 转移拒绝](a06-handle-ack-topic.md)
- [handleFlow 的 permit 注入与读唤醒](a07-handle-flow-permit.md)
- [连接关闭时的生产者与消费者清理](a08-topic08.md)
- [schema 校验与 producer 创建门禁](a09-schema-producer.md)

### B 命名空间归属与 topic 加载

- [getBrokerServiceUrlAsync 的 bundle 查找链](a10-get-broker-service-url-async-bundle.md)
- [NamespaceBundles.findBundle 的哈希切分](a11-namespace-bundles-find-bundle.md)
- [findBrokerServiceUrl 的所有权三分支](a12-find-broker-service-url.md)
- [searchForCandidateBroker 的候选选择](a13-search-for-candidate-broker.md)
- [acquireOwnershipOrRedirect 的临时所有权](a14-acquire-ownership-or-redirect.md)
- [createPersistentTopic0 的 topic 加载链](a15-create-persistent-topic0-topic.md)
- [topicLoadingContext 队列与加载节流](a16-topic-loading-context.md)
- [topics 映射的 CompletableFuture 占位](a17-topics-completable-future.md)
- [multiLayerTopicsMap 的三层索引](a18-multi-layer-topics-map.md)
- [getTopicPoliciesBypassSystemTopic 的 local/global 策略](a19-get-topic-policies-bypass-system-topic-local.md)
- [unloadServiceUnit 的 bundle 卸载](a20-unload-service-unit-bundle.md)
- [handleOwnershipTakenOver 的接管 fencing](a21-handle-ownership-taken-over-fencing.md)

### C Producer 与写入路径

- [addProducer 与 topicEpoch 的并发准入](a22-add-producer-topic-epoch.md)
- [独占与共享 producer 的准入差异](a23-producer.md)
- [publishMessage 的四道发布门禁](a24-publish-message.md)
- [isDuplicate 的三态判定与分叉](a25-is-duplicate.md)
- [去重状态的 replayTask 恢复与快照](a26-replay-task.md)
- [transactionBuffer 的发布顺序保证](b01-transaction-buffer.md)
- [asyncAddEntry 的批处理线程移交](b02-async-add-entry.md)
- [OpAddEntry 的 OPEN 到 COMPLETED 状态机](b03-op-add-entry-o-p-e-n.md)
- [internalAsyncAddEntry 的状态分派](b04-internal-async-add-entry.md)
- [ledger 滚动与 createComplete 回调](b05-ledger-create-complete.md)
- [metadataMutex 下的 ledger 列表更新](b06-metadata-mutex-ledger.md)
- [addComplete 的持久化回执](b07-add-complete.md)
- [fence 恢复与 readyToCreateNewLedger](b08-fence-ready-to-create-new-ledger.md)

### D Entry cache 与读路径

- [RangeEntryCacheImpl 的写入与复制](b09-range-entry-cache-impl.md)
- [RangeCache 的 PageKey 与槽位布局](b10-range-cache-page-key.md)
- [Inserter 的顺序插入与去重](b11-inserter.md)
- [asyncReadEntriesByPosition 的缓存读穿](b12-async-read-entries-by-position.md)
- [PendingReadsManager 的重叠读合并](b13-pending-reads-manager.md)
- [InflightReadsLimiter 的读 permit 获取](b14-inflight-reads-limiter-permit.md)
- [readAhead 的预读与引用计数](b15-read-ahead.md)
- [isCompleteRangeAnswer 的缺槽防护](b16-is-complete-range-answer.md)
- [releaseUndeliveredEntry 的引用归还](b17-release-undelivered-entry.md)
- [invalidateLedger 的损坏恢复](b18-invalidate-ledger.md)

### E 订阅、游标与确认

- [PersistentSubscription 的游标绑定](b19-persistent-subscription.md)
- [SubType 到 dispatcher 的映射](b20-sub-type-dispatcher.md)
- [acknowledgeMessageAsync 的累计与单条分叉](b21-acknowledge-message-async.md)
- [markDeletePosition 与 individualDeletedMessages 的分层确认](b22-mark-delete-position-individual-deleted-messages.md)
- [PositionRangeSet 的位图存储与序列化](b23-position-range-set.md)
- [asyncMarkDelete 的游标持久化](b24-async-mark-delete.md)
- [游标恢复与 rollbackPosition 回退](b25-rollback-position.md)
- [asyncReadEntriesWithSkip 的已确认跳过](b26-async-read-entries-with-skip.md)
- [readPosition 与 markDeletePosition 的关系](c01-read-position-mark-delete-position.md)
- [asyncResetCursor 的断连与重置](c02-async-reset-cursor.md)
- [backlog 统计与消息过期](c03-backlog.md)
- [非持久游标与 reader 的生命周期](c04-reader.md)
- [复制订阅 ack 的并发准入](c05-ack.md)

### F Dispatcher 与消费者流控

- [consumerList 的加入与优先级排序](c06-consumer-list.md)
- [flow 到 totalAvailablePermits 的注入](c07-flow-total-available-permits.md)
- [readMoreEntriesAsync 的重复读门闩](c08-read-more-entries-async.md)
- [sendMessagesToConsumers 的轮转分发](c09-send-messages-to-consumers.md)
- [redeliveryMessages 的补发路径](c10-redelivery-messages.md)
- [Key_Shared dispatcher 的按 key 分发](c11-key--shared-dispatcher.md)
- [SingleActiveConsumer 的主动切换](c12-single-active-consumer.md)
- [ConsumerImpl 的入队与流控回补](c13-consumer-impl.md)
- [batchReceivePolicy 的批量接收](c14-batch-receive-policy.md)
- [unAckedMessageTracker 与 ack 超时重投](c15-un-acked-message-tracker-ack.md)
- [chunk 消息的重组与 permit 回补](c16-chunk-permit.md)

### G 分层存储与读回

- [asyncOffloadPrefix 的前缀合法性检查](c17-async-offload-prefix.md)
- [ledgersToOffload 的前缀选择](c18-ledgers-to-offload.md)
- [offloadMutex 下的串行卸载](c19-offload-mutex.md)
- [streamingOffload 的分段缓冲与上传](c20-streaming-offload.md)
- [对象存储索引的构建与落盘](c21-topic73.md)
- [BlobStoreBackedReadHandleImpl 的读回任务](c22-blob-store-backed-read-handle-impl.md)
- [handleUnexpectedEntryId 的读偏移重试](c23-handle-unexpected-entry-id.md)
- [FileSystemManagedLedgerOffloader 的本地实现](c24-file-system-managed-ledger-offloader.md)

### H 协调机制：去重、事务、延迟、压缩与复制

- [两阶段 compaction 的 phaseOne 扫描](c25-compaction-phase-one.md)
- [compaction 的 phaseTwo 与消息重打包](c26-compaction-phase-two.md)
- [BucketDelayedDeliveryTracker 的桶快照](d01-bucket-delayed-delivery-tracker.md)
- [延迟桶快照的恢复与合并](d02-topic80.md)
- [事务元数据存储的 ledger 实现](d03-ledger.md)
- [TopicTransactionBuffer 的正常发布顺序](d04-topic-transaction-buffer.md)
- [PendingAckHandle 的事务确认](d05-pending-ack-handle.md)
- [PersistentReplicator 的 in-flight 读任务](d06-persistent-replicator-flight.md)
- [复制游标 ack 与跳过路径](d07-ack-2.md)
- [replicatedSubscriptionsController 的跨集群水位](d08-replicated-subscriptions-controller.md)
- [retention 与 trimLedger 的回收链](d09-retention-trim-ledger.md)
- [schema 版本与消息元数据校验](d10-schema.md)
- [messageId、sequenceId 与批次索引](d11-message-id-sequence-id.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/apache/pulsar`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pulsar 源码仓库](https://github.com/apache/pulsar)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pulsar 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
