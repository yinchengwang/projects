---
project: artemis
page_type: overview
display_name: artemis
repo: https://github.com/apache/artemis
license: Apache-2.0
language: Java
stars: 1073
stars_as_of: 2026-11-29
refs:
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/ActiveMQServerImpl.java
    symbols: [ActiveMQServerImpl]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/postoffice/impl/PostOfficeImpl.java
    symbols: [PostOfficeImpl]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/postoffice/impl/BindingsImpl.java
    symbols: [BindingsImpl]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/postoffice/AddressManager.java
    symbols: [AddressManager]
---

# artemis

## 一句话职责

artemis 的机制参考页：覆盖它在 9 个机制分组里的 86 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（86 篇 / 9 组）

### A 服务器启动与地址队列生命周期

- [ActiveMQServerImpl 的两段初始化与组件编排](a01-active-m-q-server-impl.md)
- [createQueue 重载链的默认值注入](a02-create-queue.md)
- [createSharedQueue 与共享队列的查找复用](a03-create-shared-queue.md)
- [addAddressInfo 与地址生命周期](a04-add-address-info.md)
- [WildcardConfiguration 的地址通配匹配](a05-wildcard-configuration.md)
- [start 与 stop 的组件生命周期](a06-start-stop.md)

### B 地址、队列与绑定

- [AddressManager 的绑定表与地址表](a07-address-manager.md)
- [BindingsImpl 的三张索引与版本戳](a08-bindings-impl.md)
- [addBinding 的独占与轮转分流](a09-add-binding.md)
- [CopyOnWriteBindings 的路由名索引与 BindingIndex](a10-copy-on-write-bindings-binding-index.md)
- [version 版本戳与路由上下文复用](a11-version.md)
- [QueueConfiguration 的字段布局](a12-queue-configuration.md)
- [RoutingType 中 ANYCAST 与 MULTICAST 的语义差异](a13-routing-type-a-n-y-c-a-s-t.md)
- [FilterImpl 的过滤器解析与匹配](a14-filter-impl.md)
- [DivertImpl 的消息复制与转发](a15-divert-impl.md)
- [FQQN 全限定队列名与 CompositeAddress](a16-f-q-q-n-composite-address.md)
- [队列的 last value、exclusive 与 maxConsumers](a17-last-value.md)

### C 消息路由与 PostOffice

- [PostOfficeImpl 的字段与依赖](a18-post-office-impl.md)
- [route 的 refCount 门禁与重复检测](a19-route-ref-count.md)
- [checkAddress 的自动创建与回滚标记](a20-check-address.md)
- [simpleRoute 与 bindings.route](a21-simple-route-bindings.md)
- [getNextBinding 的轮转与负载均衡](a22-get-next-binding.md)
- [MessageLoadBalancingType 的四档策略](a23-message-load-balancing-type.md)
- [routeUsingStrictOrdering 与 GroupingHandler](a24-route-using-strict-ordering-grouping-handler.md)
- [redistribute 的消息复制与重新路由](a25-redistribute.md)
- [maybeSendToDLA 的死信回退](a26-maybe-send-to-d-l-a.md)
- [processRoute 的三路分流](b01-process-route.md)
- [storeDurableReference 的消息与引用双写](b02-store-durable-reference.md)

### D 队列内状态机与消费者分发

- [QueueImpl 的三段引用集合](b03-queue-impl.md)
- [addTail 的调度、直投与异步三分支](b04-add-tail.md)
- [deliverAsync 与 MAX_SCHEDULED_RUNNERS](b05-deliver-async-m-a-x--s-c-h-e-d-u-l-e-d--r-u-n-n-e-r-s.md)
- [deliver 的消费者轮转与 HandleStatus](b06-deliver-handle-status.md)
- [acknowledge 的五参数重载与重投](b07-acknowledge.md)
- [checkRedelivery 与重投](b08-check-redelivery.md)
- [ScheduledDeliveryHandlerImpl 的计划投递](b09-scheduled-delivery-handler-impl.md)
- [Redistributor 与 hasUnMatchedPending](b10-redistributor-has-un-matched-pending.md)
- [独占消费者与 getGroupConsumer](b11-get-group-consumer.md)
- [SlowConsumerReaperRunnable 的慢消费者治理](b12-slow-consumer-reaper-runnable.md)
- [reload 与重启恢复](b13-reload.md)

### E 持久化日志与事务

- [JournalImpl 的 appendAddRecord 同步落盘](b14-journal-impl-append-add-record.md)
- [appendUpdateRecord 与 appendDeleteRecord](b15-append-update-record-append-delete-record.md)
- [compact 日志压缩与回放](b16-compact.md)
- [storeMessage、storeReference 与 storeAcknowledge 三类记录](b17-store-message-store-reference.md)
- [afterCompleteOperations 与 IOCallback](b18-after-complete-operations-i-o-callback.md)
- [TransactionImpl 的提交与回滚](b19-transaction-impl.md)
- [LargeServerMessageImpl 的大消息存储](b20-large-server-message-impl.md)
- [持久化开关与目录配置](b21-topic47.md)

### F 分页与地址容量治理

- [PagingStoreImpl 的字段与依赖](b22-paging-store-impl.md)
- [startPaging 的双重检查](b23-start-paging.md)
- [checkMemory 的 FAIL 与 BLOCK 策略](b24-check-memory-f-a-i-l.md)
- [Page 的文件写入与 depage 恢复](b25-page-depage.md)
- [PageTimedWriter 的批量写入](b26-page-timed-writer.md)
- [PagingManagerImpl 的全局容量](c01-paging-manager-impl.md)
- [PageCounterRebuildManager 的计数器重建](c02-page-counter-rebuild-manager.md)
- [AddressSettings 的地址满策略](c03-address-settings.md)
- [large message 与 paging 的协同](c04-large-message.md)

### G 集群、桥接与高可用

- [ClusterManager 的集群编排](c05-cluster-manager.md)
- [deployClusterConnection 与广播组](c06-deploy-cluster-connection.md)
- [ClusterConnectionImpl 的拓扑传播与 nodeUP](c07-cluster-connection-impl-node-u-p.md)
- [BridgeImpl 的连接与消息转发](c08-bridge-impl.md)
- [ClusterConnectionBridge 的集群专用桥](c09-cluster-connection-bridge.md)
- [store-and-forward 与消息负载均衡](c10-store-and.md)
- [ReplicationManager 的日志与文件同步](c11-replication-manager.md)
- [syncJournalFile 与 syncPages 文件同步](c12-sync-journal-file-sync-pages.md)
- [ScaleDownHandler 的缩容迁移](c13-scale-down-handler.md)
- [FederationManager 联邦](c14-federation-manager.md)

### H 协议桥接与入口

- [ProtonProtocolManager 的 AMQP 连接入口](c15-proton-protocol-manager-a-m-q-p.md)
- [AMQPMessage 的 Core 与 AMQP 转换](c16-a-m-q-p-message-core.md)
- [ProtonServerReceiverContext 的地址与路由类型推断](c17-proton-server-receiver-context.md)
- [MQTTProtocolHandler 的 channelRead 与 act](c18-m-q-t-t-protocol-handler-channel-read.md)
- [MQTT 的 QoS 握手](c19-m-q-t-t-qo-s.md)
- [StompProtocolManager 与 StompConnection](c20-stomp-protocol-manager-stomp-connection.md)
- [OpenWire 兼容协议](c21-open-wire.md)
- [AMQPSessionCallback 的会话回调](c22-a-m-q-p-session-callback.md)
- [SASL 机制协商](c23-s-a-s-l.md)
- [AbstractProtocolManager 的协议抽象](c24-abstract-protocol-manager.md)

### I 消费者确认、流控与运维

- [ServerConsumerImpl 的确认入口](c25-server-consumer-impl.md)
- [ClientConsumerImpl 的 receive 与 handleMessage](c26-client-consumer-impl-receive.md)
- [credits 与 sendCredits 的流控回环](d01-credits-send-credits.md)
- [flow control 与 discountSlowConsumer](d02-flow-control.md)
- [ClientProducerImpl 与 ServerLocatorImpl](d03-client-producer-impl-server-locator-impl.md)
- [ServerSessionImpl 的 commit 与 rollback](d04-server-session-impl-commit.md)
- [management 通知与 ManagementServiceImpl](d05-management-management-service-impl.md)
- [ExpiryReaper 与死信处理](d06-expiry-reaper.md)
- [duplicate detection 的缓存与持久化](d07-duplicate-detection.md)
- [消费者窗口与 queuePrefetch](d08-queue-prefetch.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/apache/artemis`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [artemis 源码仓库](https://github.com/apache/artemis)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。artemis 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
