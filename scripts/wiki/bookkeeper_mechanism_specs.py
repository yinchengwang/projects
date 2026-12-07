# -*- coding: utf-8 -*-
"""Apache BookKeeper 机制清单（分布式日志存储）。

盘点范围：`.cache/repos/bookkeeper` 3325 文件。Java 源码主体在
`bookkeeper-server/src/main/java/org/apache/bookkeeper/`，602 个 `.java` 文件，
子包：auth / bookie / client / conf / discover / meta / metastore / net /
processor / proto / replication / server / tls / util / zookeeper 等。

BookKeeper 的机制可以按「客户端写入/读取 → 服务端 Journal 与 EntryLog → 元数据与放置
→ 复制与自愈 → 协议与部署」五条主线切分。
"""

GROUP_ORDER = [
    'A-客户端写入与读取',
    'B-服务端 Journal 与 EntryLog',
    'C-元数据与放置策略',
    'D-复制与自愈',
    'E-协议与部署',
]

S = 'bookkeeper-server/src/main/java/org/apache/bookkeeper'

MECHANISM_SPECS = [
    # ---------- A 客户端写入与读取 ----------
    {
        'feature_group': 'A-客户端写入与读取',
        'feature': 'ledger-handle-write',
        'title': 'LedgerHandle 的追加写与 quorum',
        'page_file': 'a01-ledger-handle-write.md',
        'boundary': '负责一个 ledger 的追加写、ensemble 与 write/ack quorum 参数的实际使用、以及写入确认的等待；不负责服务端落盘、不负责元数据持久化。',
        'refs': [
            {'path': S + '/client/LedgerHandle.java',
             'symbols': ['LedgerHandle', 'addEntry', 'getCurrentEnsemble']},
            {'path': S + '/client/BookKeeper.java',
             'symbols': ['BookKeeper', 'createLedger', 'openLedger']},
        ],
    },
    {
        'feature_group': 'A-客户端写入与读取',
        'feature': 'ledger-read-fence',
        'title': '读取、关闭与 fencing 语义',
        'page_file': 'a02-ledger-read-fence.md',
        'boundary': '负责按 entryId 读取条目、关闭时冻结 ledger、以及「最后确认条目」（LAC）的读语义；不负责副本修复、不负责元数据版本推进。',
        'refs': [
            {'path': S + '/client/LedgerHandle.java',
             'symbols': ['LedgerHandle', 'readEntries', 'close', 'getLastAddConfirmed']},
            {'path': S + '/client/LedgerHandleAdv.java',
             'symbols': ['LedgerHandleAdv', 'addEntry']},
        ],
    },
    # ---------- B 服务端 Journal 与 EntryLog ----------
    {
        'feature_group': 'B-服务端 Journal 与 EntryLog',
        'feature': 'journal-write-ahead',
        'title': 'Journal 预写与 LastLogMark 检查点',
        'page_file': 'b01-journal-write-ahead.md',
        'boundary': '负责写入前的日志落盘、强制刷盘请求的排队与「已持久到哪个位置」的检查点；不负责条目最终存放、不负责元数据。',
        'refs': [
            {'path': S + '/bookie/Journal.java',
             'symbols': ['Journal', 'logAddEntry', 'ForceWriteRequest', 'LastLogMark']},
            {'path': S + '/bookie/storage/EntryLogger.java',
             'symbols': ['EntryLogger', 'addEntry']},
        ],
    },
    {
        'feature_group': 'B-服务端 Journal 与 EntryLog',
        'feature': 'entrylogger-storage',
        'title': 'EntryLog 分文件存储与位置索引',
        'page_file': 'b02-entrylogger-storage.md',
        'boundary': '负责把条目写进固定大小的日志文件、维护「条目在哪个文件什么偏移」的索引、以及旧文件的垃圾回收；不负责 journal、不负责 ledger 元数据。',
        'refs': [
            {'path': S + '/bookie/storage/EntryLogger.java',
             'symbols': ['EntryLogger', 'addEntry']},
            {'path': S + '/bookie/FileInfo.java',
             'symbols': ['FileInfo']},
        ],
    },
    # ---------- C 元数据与放置策略 ----------
    {
        'feature_group': 'C-元数据与放置策略',
        'feature': 'ledger-metadata',
        'title': 'Ledger 元数据与版本化接口',
        'page_file': 'c01-ledger-metadata.md',
        'boundary': '负责 ledger 元数据（ensemble、quorum、状态）的读写接口与版本推进；不负责条目数据、不负责副本放置算法。',
        'refs': [
            {'path': S + '/meta/LedgerManager.java',
             'symbols': ['LedgerManager', 'createLedgerMetadata']},
            {'path': S + '/meta/AbstractZkLedgerManager.java',
             'symbols': ['AbstractZkLedgerManager']},
        ],
    },
    {
        'feature_group': 'C-元数据与放置策略',
        'feature': 'ensemble-placement',
        'title': 'Ensemble 放置与机架感知策略',
        'page_file': 'c02-ensemble-placement.md',
        'boundary': '负责为 ledger 选「哪些 bookie 组成 ensemble」，并实现机架/区域感知的放置；不负责元数据存储格式、不负责数据复制。',
        'refs': [
            {'path': S + '/client/RackawareEnsemblePlacementPolicyImpl.java',
             'symbols': ['RackawareEnsemblePlacementPolicyImpl']},
            {'path': S + '/client/DefaultEnsemblePlacementPolicy.java',
             'symbols': ['DefaultEnsemblePlacementPolicy']},
        ],
    },
    # ---------- D 复制与自愈 ----------
    {
        'feature_group': 'D-复制与自愈',
        'feature': 'auditor-underreplication',
        'title': 'Auditor 与副本不足检测',
        'page_file': 'd01-auditor-underreplication.md',
        'boundary': '负责扫描全部 ledger 判断「副本数是否低于期望」并标记为待修复；不负责搬数据、不负责元数据存储。',
        'refs': [
            {'path': S + '/replication/Auditor.java',
             'symbols': ['Auditor']},
            {'path': S + '/meta/LedgerUnderreplicationManager.java',
             'symbols': ['LedgerUnderreplicationManager']},
        ],
    },
    {
        'feature_group': 'D-复制与自愈',
        'feature': 'replication-worker',
        'title': 'ReplicationWorker 的副本修复与下线',
        'page_file': 'd02-replication-worker.md',
        'boundary': '负责从健康副本读出条目、写回缺失的 bookie、并更新 ensemble；同时提供节点下线的编排入口。不负责检测（那是 Auditor）。',
        'refs': [
            {'path': S + '/replication/ReplicationWorker.java',
             'symbols': ['ReplicationWorker']},
            {'path': S + '/server/http/service/DecommissionService.java',
             'symbols': ['DecommissionService']},
        ],
    },
    # ---------- E 协议与部署 ----------
    {
        'feature_group': 'E-协议与部署',
        'feature': 'bookie-netty',
        'title': 'Bookie 网络服务与客户端连接',
        'page_file': 'e01-bookie-netty.md',
        'boundary': '负责 bookie 侧 TCP 服务与请求解码、以及客户端到单个 bookie 的连接与超时；不负责 quorum 决策、不负责元数据。',
        'refs': [
            {'path': S + '/proto/BookieNettyServer.java',
             'symbols': ['BookieNettyServer']},
            {'path': S + '/proto/PerChannelBookieClient.java',
             'symbols': ['PerChannelBookieClient']},
        ],
    },
    {
        'feature_group': 'E-协议与部署',
        'feature': 'bookie-server-auth',
        'title': 'BookieServer 装配与安全接入',
        'page_file': 'e02-bookie-server-auth.md',
        'boundary': '负责 BookieServer 的启动装配、TLS 上下文构建与认证提供者的加载；不负责请求语义、不负责存储。',
        'refs': [
            {'path': S + '/proto/BookieServer.java',
             'symbols': ['BookieServer']},
            {'path': S + '/tls/TLSContextFactory.java',
             'symbols': ['TLSContextFactory']},
            {'path': S + '/auth/AuthProviderFactoryFactory.java',
             'symbols': ['AuthProviderFactoryFactory']},
        ],
    },
]
