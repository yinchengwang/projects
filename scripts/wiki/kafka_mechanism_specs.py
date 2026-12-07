# -*- coding: utf-8 -*-
"""Kafka 机制清单（分布式日志 / 流平台）。

盘点范围：`.cache/repos/kafka` 7703 文件。核心 Java/Scala 源码分布：
`clients/src/main/java` 1357 文件 / 178616 行（生产者、消费者、协议、record 格式）、
`server/src/main/java` 175 / 21407、`server-common/src/main/java` 153 / 17480、
`core/src/main/scala` 51 / 23027（ReplicaManager、Partition 等服务端核心）、
`storage/src/main/java` 123 / 24926（UnifiedLog、LogSegment、索引、LogCleaner）、
`metadata/src/main/java` 179 / 27570（QuorumController、MetadataImage）、
`group-coordinator/src/main/java` 114 / 46658、`transaction-coordinator/src/main/java` 21 / 1955、
`raft/src/main/java` 91 / 18588（KRaft）。

Kafka 的机制可以按「存储 → 复制 → 元数据 → 客户端 → 协调」五条主线切分。
"""

GROUP_ORDER = [
    'A-日志存储与索引',
    'B-副本复制与高水位',
    'C-KRaft 元数据',
    'D-客户端批处理与拉取',
    'E-协调者与日志压缩',
]

MECHANISM_SPECS = [
    # ---------- A 日志存储与索引 ----------
    {
        'feature_group': 'A-日志存储与索引',
        'feature': 'log-segment',
        'title': '日志段与偏移/时间双索引',
        'page_file': 'a01-log-segment.md',
        'boundary': '负责把分区日志切成固定大小的段文件，并维护「偏移 → 物理位置」与「时间戳 → 偏移」两套稀疏索引；不负责副本复制、不负责日志压缩。',
        'refs': [
            {'path': 'storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java',
             'symbols': ['LogSegment', 'append', 'recover', 'baseOffset']},
            {'path': 'storage/src/main/java/org/apache/kafka/storage/internals/log/OffsetIndex.java',
             'symbols': ['OffsetIndex', 'append', 'lookup', 'entrySize']},
            {'path': 'storage/src/main/java/org/apache/kafka/storage/internals/log/TimeIndex.java',
             'symbols': ['TimeIndex', 'maybeAppend', 'lookup', 'lastEntry']},
            {'path': 'storage/src/main/java/org/apache/kafka/storage/internals/log/LogFileUtils.java',
             'symbols': ['LogFileUtils']},
        ],
    },
    {
        'feature_group': 'A-日志存储与索引',
        'feature': 'unified-log',
        'title': 'UnifiedLog 的段管理与 LEO',
        'page_file': 'a02-unified-log.md',
        'boundary': '负责一个分区日志的段集合管理、日志末端偏移（LEO）推进与按偏移/时间的读取入口；不负责副本同步、不负责元数据事务。',
        'refs': [
            {'path': 'storage/src/main/java/org/apache/kafka/storage/internals/log/UnifiedLog.java',
             'symbols': ['UnifiedLog', 'appendAsLeader', 'appendAsFollower', 'logEndOffset']},
            {'path': 'storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java',
             'symbols': ['LogSegment', 'read', 'size']},
        ],
    },
    # ---------- B 副本复制与高水位 ----------
    {
        'feature_group': 'B-副本复制与高水位',
        'feature': 'partition-replication',
        'title': '分区状态机与高水位推进',
        'page_file': 'b01-partition-replication.md',
        'boundary': '负责单个分区在本 broker 上的副本状态（leader/follower）、ISR 集合与高水位（HW）推进；不负责跨分区的负载均衡、不负责元数据提交。',
        'refs': [
            {'path': 'core/src/main/scala/kafka/cluster/Partition.scala',
             'symbols': ['Partition', 'PartitionState', 'highWatermark']},
            {'path': 'core/src/main/scala/kafka/server/ReplicaManager.scala',
             'symbols': ['ReplicaManager', 'appendRecords', 'fetchMessages', 'appendToLocalLog']},
        ],
    },
    {
        'feature_group': 'B-副本复制与高水位',
        'feature': 'replica-fetch',
        'title': '副本拉取与 leader/follower 角色',
        'page_file': 'b02-replica-fetch.md',
        'boundary': '负责 follower 主动向 leader 发起 fetch 请求、leader 按 follower 的 LEO 返回数据并更新其进度；不负责消费者拉取、不负责选主。',
        'refs': [
            {'path': 'core/src/main/scala/kafka/server/ReplicaManager.scala',
             'symbols': ['ReplicaManager', 'fetchMessages']},
            {'path': 'core/src/main/scala/kafka/cluster/Partition.scala',
             'symbols': ['Partition', 'PartitionState']},
            {'path': 'storage/src/main/java/org/apache/kafka/storage/internals/log/UnifiedLog.java',
             'symbols': ['UnifiedLog', 'appendAsFollower']},
        ],
    },
    # ---------- C KRaft 元数据 ----------
    {
        'feature_group': 'C-KRaft 元数据',
        'feature': 'quorum-controller',
        'title': 'QuorumController 的元数据事件写入',
        'page_file': 'c01-quorum-controller.md',
        'boundary': '负责把元数据变更（建 topic、改配置、迁移分区）串行化为事件并追加到 KRaft 日志；不负责 Raft 共识本身、不负责数据面读写。',
        'refs': [
            {'path': 'metadata/src/main/java/org/apache/kafka/controller/QuorumController.java',
             'symbols': ['QuorumController', 'appendWriteEvent']},
            {'path': 'metadata/src/main/java/org/apache/kafka/image/MetadataImage.java',
             'symbols': ['MetadataImage']},
        ],
    },
    {
        'feature_group': 'C-KRaft 元数据',
        'feature': 'kraft-raft',
        'title': 'KRaft 共识与日志复制',
        'page_file': 'c02-kraft-raft.md',
        'boundary': '负责 controller quorum 内部的 leader 选举、日志复制与提交推进；不负责元数据语义、不负责数据面的分区复制。',
        'refs': [
            {'path': 'raft/src/main/java/org/apache/kafka/raft/KafkaRaftClient.java',
             'symbols': ['KafkaRaftClient', 'poll', 'handleFetchRequest']},
        ],
    },
    # ---------- D 客户端批处理与拉取 ----------
    {
        'feature_group': 'D-客户端批处理与拉取',
        'feature': 'producer-batching',
        'title': '生产者累加器与批发送',
        'page_file': 'd01-producer-batching.md',
        'boundary': '负责把应用写入的消息按分区攒成批、在满足大小/时间阈值时交给网络线程发送，并处理重试；不负责 broker 侧存储、不负责事务语义。',
        'refs': [
            {'path': 'clients/src/main/java/org/apache/kafka/clients/producer/internals/RecordAccumulator.java',
             'symbols': ['RecordAccumulator', 'append', 'ready']},
            {'path': 'clients/src/main/java/org/apache/kafka/clients/producer/internals/ProducerBatch.java',
             'symbols': ['ProducerBatch', 'tryAppend']},
            {'path': 'clients/src/main/java/org/apache/kafka/clients/producer/internals/Sender.java',
             'symbols': ['Sender', 'runOnce']},
        ],
    },
    {
        'feature_group': 'D-客户端批处理与拉取',
        'feature': 'consumer-fetch',
        'title': '消费者拉取与位点管理',
        'page_file': 'd02-consumer-fetch.md',
        'boundary': '负责按订阅的分区发起 fetch、解析返回的批次并维护消费位点；不负责组内分配（那是 group coordinator）、不负责 rebalance 协议。',
        'refs': [
            {'path': 'clients/src/main/java/org/apache/kafka/clients/consumer/internals/Fetcher.java',
             'symbols': ['Fetcher', 'collectFetch', 'sendFetches']},
            {'path': 'clients/src/main/java/org/apache/kafka/clients/consumer/internals/ConsumerSubscriptionState.java',
             'symbols': ['ConsumerSubscriptionState', 'subscribe', 'assignFromSubscribed']},
        ],
    },
    # ---------- E 协调者与日志压缩 ----------
    {
        'feature_group': 'E-协调者与日志压缩',
        'feature': 'group-coordinator',
        'title': '消费组协调者与 rebalance',
        'page_file': 'e01-group-coordinator.md',
        'boundary': '负责维护消费组成员、触发并驱动 rebalance、分配分区；不负责消费者本地拉取、不负责消息存储。',
        'refs': [
            {'path': 'group-coordinator/src/main/java/org/apache/kafka/coordinator/group/GroupCoordinatorService.java',
             'symbols': ['GroupCoordinatorService', 'joinGroup']},
            {'path': 'group-coordinator/src/main/java/org/apache/kafka/coordinator/group/GroupMetadataManager.java',
             'symbols': ['GroupMetadataManager']},
        ],
    },
    {
        'feature_group': 'E-协调者与日志压缩',
        'feature': 'log-compaction',
        'title': '日志压缩与 Cleaner',
        'page_file': 'e02-log-compaction.md',
        'boundary': '负责在 cleanup.policy=compact 的分区上按 key 去重保留最新值，产出重写后的段；不负责按时长/大小的删除、不负责副本复制。',
        'refs': [
            {'path': 'storage/src/main/java/org/apache/kafka/storage/internals/log/LogCleaner.java',
             'symbols': ['LogCleaner']},
            {'path': 'storage/src/main/java/org/apache/kafka/storage/internals/log/Cleaner.java',
             'symbols': ['Cleaner', 'clean']},
            {'path': 'clients/src/main/java/org/apache/kafka/common/record/internal/DefaultRecordBatch.java',
             'symbols': ['DefaultRecordBatch', 'RECORDS_OFFSET', 'LENGTH_OFFSET']},
        ],
    },
]
