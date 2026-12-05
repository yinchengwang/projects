# -*- coding: utf-8 -*-
"""zookeeper 机制清单（Wiki 生产项目）。

盘点范围：`zookeeper-server/src/main/java` 共 395 个 .java 文件、约 318.6 万字节
（3.05 MB）源码；仓根另有 zookeeper-client / zookeeper-jute / zookeeper-recipes /
zookeeper-contrib / zookeeper-metrics-providers / zookeeper-website 等模块，本清单
只覆盖 server 主模块（唯一包含 quorum 协议实现的模块），源码前缀因此定为
`zookeeper-server/src/main/java`。

包分布（去掉公共前缀 `org/apache/zookeeper/`）：server（78 文件，DataTree、
ZooKeeperServer、SessionTracker、NIO/Netty 连接工厂、请求处理器全部在此）、
server/quorum（59 文件，Zab 选主与广播、QuorumPeer、QuorumCnxManager）、
client（15 文件，客户端连接串解析与 host provider）、server/persistence（10 文件，
FileTxnLog / FileSnap / FileTxnSnapLog）、server/watch（13 文件，watch 管理器）、
server/command（18 文件，四字命令）、server/auth（13 文件，认证提供者）、
server/admin（21 文件，管理 HTTP 接口）、common（36 文件，X509/PathUtils/Time）、
server/util（18 文件，ZxidUtils/BitHashSet/AuthUtil）、server/controller（6 文件）、
根包（40 文件，ClientCnxn / ZooKeeper / ZooKeeperMain 等公共面）。

ZooKeeper 是「分布式协调服务」而非存储引擎：它把一个小规模的内存数据树
（DataTree）用 Zab 协议复制到整个 ensemble，并把「写入的线性一致性 + 一次性
事件通知」作为对外契约。

选定的 10 个机制面（5 组 × 2 篇）：

1. **A-选主与成员**：Zab 的快速选主（`FastLeaderElection` 的 `totalOrderPredicate`
   三元组比较 + `SyncedLearnerTracker` 的法定人数判定）与集群成员模型
   （`QuorumPeer.ServerState` 的 LOOKING/FOLLOWING/LEADING/OBSERVING、
   `QuorumMaj.containsQuorum` 的半数算术、`QuorumCnxManager` 的 peer 间连接拓扑）。
2. **B-请求链与广播**：`RequestProcessor` 责任链（Leader 侧
   `LeaderRequestProcessor → PrepRequestProcessor → ProposalRequestProcessor →
   CommitProcessor → ToBeAppliedRequestProcessor → FinalRequestProcessor`，
   经 `SyncRequestProcessor` 落盘）与 Zab 广播两阶段（`Leader.propose` 入
   `outstandingProposals`、`processAck` 收齐法定 ACK 后 `tryToCommit`、
   `LearnerHandler.syncFollower` 用 DIFF/TRUNC/SNAP 把新 follower 拉齐）。
3. **C-持久化与恢复**：事务日志（`FileTxnLog` 的 ZKLG 魔数 + CRC + 64MB 预分配
   `FilePadding`，`SyncRequestProcessor` 组提交 flush）与快照
   （`FileSnap` 的 ZKSN 魔数、写后追加 CRC seal 的向后兼容设计、
   `FileTxnSnapLog.restore` 的「先载快照再回放日志」）。
4. **D-数据树与会话**：`DataTree` 用 `NodeHashMap` + `DataNode` 表达 znode 树、
   用 `lastProcessedZxid` 做提交点、用 `processTxn` 重放；`SessionTrackerImpl`
   把会话过期做成 `ExpiryQueue` 的分桶轮询 + 独立线程 `expire`。
5. **E-订阅与鉴权**：`IWatchManager` 的两套实现（`WatchManager` 的双向 Map 与
   `WatchManagerOptimized` 的位图 + 惰性清理）与一次性触发语义；ACL 校验
   （`ZooKeeperServer.checkACL` 的 super 短路 + `ProviderRegistry` 的插件式认证
   提供者 + `PrepRequestProcessor.fixupACL` 的 `auth` scheme 展开）。

未单独立页但在总览页给出锚点的两个机制（同样已核对真实符号）：
客户端 packet 收发（`ClientCnxn.SendThread` / `pendingQueue` / `Packet.createBB`）
与四字命令/管理口（`FourLetterCommands` / `CommandExecutor` / admin `Commands`）。

源码锚点：`.cache/repos/zookeeper`（codeload tarball，Apache ZooKeeper 主干）。
"""

GROUP_ORDER = [
    "A-选主与成员",
    "B-请求链与广播",
    "C-持久化与恢复",
    "D-数据树与会话",
    "E-订阅与鉴权",
]

_BASE = "zookeeper-server/src/main/java/org/apache/zookeeper"

MECHANISM_SPECS = [
    # ============ A-选主与成员 ============
    {
        "feature_group": "A-选主与成员",
        "feature": "fast-leader-election",
        "title": "Zab 快速选主与投票比较",
        "page_file": "a01-fast-leader-election.md",
        "boundary": "负责把 LOOKING 状态的对等体通过交换投票收敛到唯一 leader；"
                    "不负责 leader 选出后的数据同步、不负责 peer 间数据连接复用。",
        "refs": [
            {"path": _BASE + "/server/quorum/FastLeaderElection.java",
             "symbols": ["FastLeaderElection", "lookForLeader", "totalOrderPredicate",
                         "getVoteTracker", "checkLeader", "recvqueue", "logicalclock"]},
            {"path": _BASE + "/server/quorum/Vote.java",
             "symbols": ["Vote", "getId", "getZxid", "getElectionEpoch", "getPeerEpoch"]},
            {"path": _BASE + "/server/quorum/SyncedLearnerTracker.java",
             "symbols": ["SyncedLearnerTracker", "addQuorumVerifier", "hasAllQuorums"]},
        ],
    },
    {
        "feature_group": "A-选主与成员",
        "feature": "quorum-membership",
        "title": "集群成员、角色与法定人数",
        "page_file": "a02-quorum-membership.md",
        "boundary": "负责定义成员身份、角色状态机与「多少个成员算通过」的算术；"
                    "不负责投票内容比较、不负责请求在链上的执行顺序。",
        "refs": [
            {"path": _BASE + "/server/quorum/QuorumPeer.java",
             "symbols": ["QuorumPeer", "ServerState", "startLeaderElection",
                         "setCurrentVote", "getQuorumVerifier"]},
            {"path": _BASE + "/server/quorum/flexible/QuorumMaj.java",
             "symbols": ["QuorumMaj", "containsQuorum", "getVotingMembers",
                         "getObservingMembers"]},
            {"path": _BASE + "/server/quorum/flexible/QuorumVerifier.java",
             "symbols": ["QuorumVerifier", "containsQuorum", "getWeight"]},
            {"path": _BASE + "/server/quorum/QuorumCnxManager.java",
             "symbols": ["QuorumCnxManager", "Listener", "SendWorker", "RecvWorker", "toSend"]},
        ],
    },

    # ============ B-请求链与广播 ============
    {
        "feature_group": "B-请求链与广播",
        "feature": "request-processor-pipeline",
        "title": "请求处理链与四段式流水线",
        "page_file": "b01-request-processor-pipeline.md",
        "boundary": "负责把一条客户端请求在服务端串过校验、定序、落盘、回包四段；"
                    "不负责 peer 间投票定序、不负责 znode 的持久化格式。",
        "refs": [
            {"path": _BASE + "/server/RequestProcessor.java",
             "symbols": ["RequestProcessor", "processRequest", "shutdown"]},
            {"path": _BASE + "/server/quorum/LeaderZooKeeperServer.java",
             "symbols": ["LeaderZooKeeperServer", "setupRequestProcessors",
                         "CommitProcessor", "ProposalRequestProcessor",
                         "LeaderRequestProcessor"]},
            {"path": _BASE + "/server/PrepRequestProcessor.java",
             "symbols": ["PrepRequestProcessor", "submittedRequests", "pRequest2Txn",
                         "processRequest"]},
            {"path": _BASE + "/server/SyncRequestProcessor.java",
             "symbols": ["SyncRequestProcessor", "toFlush", "shouldFlush", "flush",
                         "snapCount"]},
            {"path": _BASE + "/server/FinalRequestProcessor.java",
             "symbols": ["FinalRequestProcessor", "processRequest"]},
        ],
    },
    {
        "feature_group": "B-请求链与广播",
        "feature": "proposal-broadcast-commit",
        "title": "提案广播、法定确认与提交",
        "page_file": "b02-proposal-broadcast-commit.md",
        "boundary": "负责 leader 把已定序请求广播给 follower、收齐法定 ACK 后提交，"
                    "以及新 follower 加入时的 DIFF/TRUNC/SNAP 补齐；"
                    "不负责投票选主、不负责本地日志的落盘格式。",
        "refs": [
            {"path": _BASE + "/server/quorum/Leader.java",
             "symbols": ["propose", "processAck", "tryToCommit", "outstandingProposals",
                         "commit", "sendPacket"]},
            {"path": _BASE + "/server/quorum/LearnerHandler.java",
             "symbols": ["LearnerHandler", "syncFollower", "sendPackets",
                         "queueCommittedProposals", "packetToString"]},
            {"path": _BASE + "/server/quorum/AckRequestProcessor.java",
             "symbols": ["AckRequestProcessor", "processRequest"]},
        ],
    },

    # ============ C-持久化与恢复 ============
    {
        "feature_group": "C-持久化与恢复",
        "feature": "txnlog-wal",
        "title": "事务日志追加与预分配",
        "page_file": "c01-txnlog-wal.md",
        "boundary": "负责把已定序事务按 ZKLG 记录格式追加进日志文件并 fsync；"
                    "不负责快照、不负责从日志回放到内存树。",
        "refs": [
            {"path": _BASE + "/server/persistence/FileTxnLog.java",
             "symbols": ["FileTxnLog", "append", "commit", "padFile", "crcValue",
                         "TXNLOG_MAGIC", "LOG_FILE_PREFIX", "truncate"]},
            {"path": _BASE + "/server/persistence/FilePadding.java",
             "symbols": ["FilePadding", "padFile", "setCurrentSize",
                         "calculateFileSizeWithPadding"]},
            {"path": _BASE + "/server/persistence/TxnLog.java",
             "symbols": ["TxnLog", "append", "commit", "iterator"]},
        ],
    },
    {
        "feature_group": "C-持久化与恢复",
        "feature": "snapshot-recovery",
        "title": "快照序列化与恢复回放",
        "page_file": "c02-snapshot-recovery.md",
        "boundary": "负责把整棵树 + 会话表写成 ZKSN 快照、并在启动时选出最新可用快照再回放日志；"
                    "不负责日志追加、不负责运行期的请求定序。",
        "refs": [
            {"path": _BASE + "/server/persistence/FileSnap.java",
             "symbols": ["FileSnap", "serialize", "deserialize", "findNValidSnapshots",
                         "SNAP_MAGIC"]},
            {"path": _BASE + "/server/persistence/SnapStream.java",
             "symbols": ["SnapStream", "sealStream", "checkSealIntegrity",
                         "getOutputStream"]},
            {"path": _BASE + "/server/persistence/FileTxnSnapLog.java",
             "symbols": ["FileTxnSnapLog", "restore", "save", "processTransaction",
                         "getLastLoggedZxid"]},
        ],
    },

    # ============ D-数据树与会话 ============
    {
        "feature_group": "D-数据树与会话",
        "feature": "datatree-znode",
        "title": "数据树、znode 与提交点",
        "page_file": "d01-datatree-znode.md",
        "boundary": "负责内存中的 znode 树形结构、节点版本与提交点 zxid 的推进；"
                    "不负责把变更写成日志或快照、不负责会话超时计时。",
        "refs": [
            {"path": _BASE + "/server/DataTree.java",
             "symbols": ["DataTree", "createNode", "deleteNode", "setData", "processTxn",
                         "lastProcessedZxid", "killSession"]},
            {"path": _BASE + "/server/DataNode.java",
             "symbols": ["DataNode", "stat", "data", "children", "copyStat"]},
            {"path": _BASE + "/server/NodeHashMap.java",
             "symbols": ["NodeHashMap", "get", "put", "remove"]},
        ],
    },
    {
        "feature_group": "D-数据树与会话",
        "feature": "session-expiry",
        "title": "会话跟踪与分桶过期",
        "page_file": "d02-session-expiry.md",
        "boundary": "负责会话 id 分配、超时续约与到期驱逐；"
                    "不负责临时节点的删除动作、不负责客户端重连握手。",
        "refs": [
            {"path": _BASE + "/server/SessionTrackerImpl.java",
             "symbols": ["SessionTrackerImpl", "createSession", "touchSession",
                         "setSessionClosing", "sessionExpiryQueue",
                         "initializeNextSessionId"]},
            {"path": _BASE + "/server/ExpiryQueue.java",
             "symbols": ["ExpiryQueue", "update", "poll", "expiryMap",
                         "nextExpirationTime"]},
            {"path": _BASE + "/server/SessionTracker.java",
             "symbols": ["SessionTracker", "createSession", "touchSession",
                         "isTrackingSession"]},
        ],
    },

    # ============ E-订阅与鉴权 ============
    {
        "feature_group": "E-订阅与鉴权",
        "feature": "watch-manager",
        "title": "watch 注册、触发与清理",
        "page_file": "e01-watch-manager.md",
        "boundary": "负责把「谁关心哪个路径」记下来、在写发生时挑出该通知的 watcher 并删除一次性条目；"
                    "不负责把事件发到客户端 socket、不负责 ACL 校验。",
        "refs": [
            {"path": _BASE + "/server/watch/WatchManager.java",
             "symbols": ["WatchManager", "addWatch", "removeWatcher", "triggerWatch",
                         "watchTable", "watch2Paths"]},
            {"path": _BASE + "/server/watch/WatchManagerOptimized.java",
             "symbols": ["WatchManagerOptimized", "addWatch", "triggerWatch",
                         "pathWatches", "watcherBitIdMap"]},
            {"path": _BASE + "/server/watch/PathParentIterator.java",
             "symbols": ["PathParentIterator", "asIterable", "atParentPath"]},
            {"path": _BASE + "/server/DataTree.java",
             "symbols": ["addWatch", "removeWatch", "getWatches", "triggerWatch"]},
        ],
    },
    {
        "feature_group": "E-订阅与鉴权",
        "feature": "acl-auth",
        "title": "ACL 校验与认证提供者",
        "page_file": "e02-acl-auth.md",
        "boundary": "负责把认证结果变成会话的 Id 列表、并按节点 ACL 判定权限是否足够；"
                    "不负责 watch 触发、不负责路径配额。",
        "refs": [
            {"path": _BASE + "/server/ZooKeeperServer.java",
             "symbols": ["checkACL", "skipACL", "processPacket"]},
            {"path": _BASE + "/server/auth/ProviderRegistry.java",
             "symbols": ["ProviderRegistry", "getProvider", "getServerProvider",
                         "initialize"]},
            {"path": _BASE + "/server/auth/DigestAuthenticationProvider.java",
             "symbols": ["generateDigest", "handleAuthentication", "getScheme", "isValid"]},
            {"path": _BASE + "/server/PrepRequestProcessor.java",
             "symbols": ["fixupACL", "getRecordForPath"]},
        ],
    },
]
