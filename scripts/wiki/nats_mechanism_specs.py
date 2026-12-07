# -*- coding: utf-8 -*-
"""NATS Server 机制清单（轻量消息系统）。

盘点范围：`.cache/repos/nats` 600 文件，Go 源码全部在 `server/` 与仓根 `main.go`。
关键实现文件（KB）：jetstream_cluster.go 489、filestore.go 413、stream.go 310、
client.go 217、consumer.go 215、opts.go 211、raft.go 197、jetstream_api.go 187、
server.go 144、accounts.go 144、leafnode.go 128、gateway.go 101、route.go 100、
jetstream.go 93、memstore.go 84、sublist.go、parser.go、monitor.go。

NATS 的机制可以按「主题路由 → 协议接入 → 持久化流 → 集群 → 拓扑与运维」五条主线切分。
源码在 `server/` 与仓根，因此 `--src-prefix` 用 `.` 与 `server` 双前缀（仓根 refs 写 `./main.go`）。
"""

GROUP_ORDER = [
    'A-主题路由与订阅树',
    'B-协议接入与客户端',
    'C-JetStream 持久化',
    'D-集群与共识',
    'E-拓扑与运维',
]

MECHANISM_SPECS = [
    # ---------- A 主题路由与订阅树 ----------
    {
        'feature_group': 'A-主题路由与订阅树',
        'feature': 'sublist-trie',
        'title': '主题订阅树与通配符匹配',
        'page_file': 'a01-sublist-trie.md',
        'boundary': '负责把「谁订阅了哪些主题」组织成前缀树，并在消息到达时按主题（含通配符）找出全部匹配订阅；不负责消息投递、不负责权限判定。',
        'refs': [
            {'path': 'server/sublist.go',
             'symbols': ['Sublist', 'Insert', 'Match', 'Remove', 'SublistResult']},
            {'path': 'server/sublist.go',
             'symbols': ['level', 'node', 'fwc', 'pwc']},
        ],
    },
    {
        'feature_group': 'A-主题路由与订阅树',
        'feature': 'queue-group-dispatch',
        'title': '队列组分发与订阅者选择',
        'page_file': 'a02-queue-group-dispatch.md',
        'boundary': '负责在「同一队列组的多个订阅者」之间选一个投递，以及无队列组时向所有订阅者广播；不负责主题匹配、不负责消息持久化。',
        'refs': [
            {'path': 'server/client.go',
             'symbols': ['processMsg', 'processSub']},
            {'path': 'server/sublist.go',
             'symbols': ['SublistResult', 'Match']},
        ],
    },
    # ---------- B 协议接入与客户端 ----------
    {
        'feature_group': 'B-协议接入与客户端',
        'feature': 'protocol-parser',
        'title': '文本协议解析状态机',
        'page_file': 'b01-protocol-parser.md',
        'boundary': '负责把客户端发来的字节流解析成 PUB/SUB/CONNECT/PING 等命令；不负责命令语义执行、不负责权限校验。',
        'refs': [
            {'path': 'server/parser.go',
             'symbols': ['parseState', 'OP_START', 'OP_PLUS', 'MSG_PAYLOAD']},
            {'path': 'server/client.go',
             'symbols': ['readLoop', 'processConnect']},
        ],
    },
    {
        'feature_group': 'B-协议接入与客户端',
        'feature': 'client-lifecycle',
        'title': '客户端连接生命周期与消息投递',
        'page_file': 'b02-client-lifecycle.md',
        'boundary': '负责一个客户端连接的建立、认证后状态、读写循环与关闭；不负责主题路由、不负责 JetStream 存储。',
        'refs': [
            {'path': 'server/client.go',
             'symbols': ['client', 'readLoop', 'processPub']},
            {'path': 'server/server.go',
             'symbols': ['Server', 'Start', 'createClient', 'AcceptLoop']},
        ],
    },
    # ---------- C JetStream 持久化 ----------
    {
        'feature_group': 'C-JetStream 持久化',
        'feature': 'stream-store',
        'title': 'Stream 与消息存储抽象',
        'page_file': 'c01-stream-store.md',
        'boundary': '负责一个 stream 的消息写入、去重、按序号读取与限额淘汰；不负责消费者位点、不负责跨节点复制。',
        'refs': [
            {'path': 'server/stream.go',
             'symbols': ['stream', 'processInboundJetStreamMsg', 'checkMsgId', 'storeUpdates']},
            {'path': 'server/jetstream.go',
             'symbols': ['jetStream', 'EnableJetStream', 'jetStreamConfigured']},
        ],
    },
    {
        'feature_group': 'C-JetStream 持久化',
        'feature': 'filestore-memstore',
        'title': '文件存储与内存存储后端',
        'page_file': 'c02-filestore-memstore.md',
        'boundary': '负责把消息落到磁盘（分块文件）或内存（跳表），并提供按序号的读写与删除；不负责 stream 语义、不负责复制。',
        'refs': [
            {'path': 'server/filestore.go',
             'symbols': ['fileStore', 'StoreMsg', 'StoreRawMsg', 'LoadMsg', 'Compact', 'deleteFirstMsg']},
            {'path': 'server/memstore.go',
             'symbols': ['memStore', 'StoreMsg', 'LoadMsg']},
        ],
    },
    # ---------- D 集群与共识 ----------
    {
        'feature_group': 'D-集群与共识',
        'feature': 'jetstream-cluster',
        'title': 'JetStream 集群与元数据组',
        'page_file': 'd01-jetstream-cluster.md',
        'boundary': '负责把 stream 的副本分布到集群节点、维护元数据组的 leader 与集群状态；不负责单节点存储、不负责客户端协议。',
        'refs': [
            {'path': 'server/jetstream_cluster.go',
             'symbols': ['jetStreamCluster', 'createRaftGroup', 'monitorCluster', 'defaultMetaGroupName']},
        ],
    },
    {
        'feature_group': 'D-集群与共识',
        'feature': 'raft-replication',
        'title': '基于 Raft 的流复制',
        'page_file': 'd02-raft-replication.md',
        'boundary': '负责 stream 副本之间的日志复制、leader 选举与提交推进；不负责元数据语义、不负责客户端投递。',
        'refs': [
            {'path': 'server/raft.go',
             'symbols': ['raft', 'Campaign', 'Apply', 'State', 'Propose']},
            {'path': 'server/consumer.go',
             'symbols': ['consumer', 'processAck', 'setLeader']},
        ],
    },
    # ---------- E 拓扑与运维 ----------
    {
        'feature_group': 'E-拓扑与运维',
        'feature': 'route-leaf-gateway',
        'title': '集群路由、叶子节点与网关拓扑',
        'page_file': 'e01-route-leaf-gateway.md',
        'boundary': '负责 NATS 服务器之间的三层互联（route 全互联、leaf 边缘接入、gateway 超级集群）与订阅传播；不负责单机路由、不负责 JetStream 存储。',
        'refs': [
            {'path': 'server/route.go',
             'symbols': ['route', 'startRouteAcceptLoop', 'sendSubsToRoute']},
            {'path': 'server/leafnode.go',
             'symbols': ['leaf', 'startLeafNodeAcceptLoop', 'processLeafNodeConnect']},
            {'path': 'server/gateway.go',
             'symbols': ['gateway', 'startGateways', 'startGatewayAcceptLoop']},
        ],
    },
    {
        'feature_group': 'E-拓扑与运维',
        'feature': 'monitoring-accounts',
        'title': '账户隔离与可观测接口',
        'page_file': 'e02-monitoring-accounts.md',
        'boundary': '负责账户级隔离（导入导出服务）与运维查询接口（连接列表、订阅列表）；不负责消息路由、不负责存储。',
        'refs': [
            {'path': 'server/accounts.go',
             'symbols': ['Account', 'AddServiceExport', 'IsExportService', 'AddServiceImport']},
            {'path': 'server/monitor.go',
             'symbols': ['Connz', 'ConnzOptions', 'ConnState', 'ConnInfo', 'newSubsList']},
        ],
    },
]
