---
project: solr
page_type: overview
display_name: Solr
repo: https://github.com/apache/solr
license: Apache-2.0
language: Java
stars: 1706
stars_as_of: 2026-11-22
schema_version: 1
refs:
  - path: solr/core/src/java/org/apache/solr/core/SolrCore.java
    symbols: [SolrCore, getSearcher, reload]
  - path: solr/core/src/java/org/apache/solr/schema/ManagedIndexSchema.java
    symbols: [ManagedIndexSchema, persistManagedSchemaToZooKeeper]
  - path: solr/core/src/java/org/apache/solr/search/QParser.java
    symbols: [QParser, getParser]
  - path: solr/core/src/java/org/apache/solr/handler/component/FacetComponent.java
    symbols: [FacetComponent, getFacetCounts]
  - path: solr/core/src/java/org/apache/solr/cloud/LeaderElector.java
    symbols: [LeaderElector, joinElection]
---
## 一句话职责

Solr 把 Lucene 的段式倒排索引包装成一台可配置、可分布、可在线改 schema 的搜索服务器：ConfigSet 定装配、Searcher 定快照、managed schema 定字段、commit 定可见性、组件链定查询形状、分面定聚合、ZooKeeper 定协调、term 与 peer-sync 定副本一致。

## 机制是什么

本组选出的 10 个机制都能在源码里逐行验证，覆盖一条完整链路：**装配（A）→ schema 与写入（B）→ 查询解析与组件链（C）→ 缓存与分面（D）→ 集群（E）**。

四个独有面值得先点出来。其一，**配置是可共享对象、core 是它的一个绑定**：`ConfigSet` 的类注释写 "Immutable"，`solrConfig` 字段是 `final`、`schema` 是 `volatile`；`SolrCore.reload(ConfigSet)` 不是就地改配置，而是 `cloneForReloadCore` 造一个新 core 再换指针，并显式 `newIndexWriter(core, false)` 以便让 writer 读上新配置。

其二，**searcher 是可引用计数的可替换快照**：`SolrCore` 用 `_searcher` 加 `_searchers` / `_realtimeSearchers` 两个双端队列管理，`searcherLock` 与 `openSearcherLock` 两把锁有明确锁序（注释写 "one can acquire the openSearcherLock and then the searcherLock, but not vice-versa"），`maxWarmingSearchers` 默认 1 提供背压；`openNewSearcher` 内部用 `DirectoryReader.openIfChanged` 判「索引到底有没有变」，没变就复用同一个 searcher 而不重建。

其三，**托管 schema 的并发控制是一个整数**：`persistManagedSchemaToZooKeeper` 用 `zkClient.setData(path, data, schemaZkVersion)` 做 CAS，遇 `BadVersionException` 抛 `SchemaChangedInZkException`（CONFLICT / 409），`SchemaManager.doOperations` 在超时窗口内 `getFreshManagedSchema` 重读后重试。

其四，**分片选主是 ZK 顺序节点加 term 双闸**：`LeaderElector.joinElection` 建 `EPHEMERAL_SEQUENTIAL` 节点，`checkIfIamLeader` 只认 `seqs.get(0)` 且只 watch 前驱；即便当上队首，`ShardTerms.canBecomeLeader` 还要判 `term == maxTerm`，不够格就 `rejoinLeaderElection`。而 `ZkShardTerms` 的类注释把 term 变更限制成三条严格规则，其中「把某些副本抬到比 leader 更高的 term」必须以集合只读为前提——只读在这里是一道保证「term 变更」与「旧 leader 仍可写」不重叠的屏障。

这四条合起来构成一套一致的工程立场：**凡是被广泛读取的东西都做成不可变快照 + 指针替换，凡是有竞争的地方都用版本号或序号而不是锁**。`ConfigSet` 的 `volatile schema`、`ClusterState.copyWith`、`ShardTerms` 的不可变实例、`ManagedIndexSchema` 的浅拷贝，都是同一条立场在不同层面的重述；代价是每次变更都要造新对象、每个读取点都要自己去拿「最新那份」，好处是读路径上几乎不出现锁。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：**A 核心容器与配置（2 篇）、B schema 与写入路径（2 篇）、C 查询解析与组件链（2 篇）、D 缓存与分面聚合（2 篇）、E SolrCloud 集群（2 篇）**。

**A 组讲「一个 core 怎么站起来」。** 配置那篇讲 **`ConfigSet` 的 final/volatile 分层**、*`SolrIndexConfig` 的 `ramBufferSizeMB = 100` 默认*、*`CachingDirectoryFactory` 按路径缓存 Directory 并引用计数*。searcher 那篇讲 **`onDeckSearchers` 超 `maxWarmingSearchers` 就让路**、*`registerSearcher` 里换指针与减旧引用同一同步块*、*`useColdSearcher` 默认 false 意味着先预热再上桌*。

**B 组讲「字段怎么定义、写入怎么落地」。** schema 那篇讲 **`IndexSchema.isMutable()` 恒 false、可写能力由 `ManagedIndexSchema` 覆写**、*`SchemaManager` 每轮 `getFreshManagedSchema` 后重试而非重放*、*`canApplyWithoutReload` 把纯增量挑出来走不 reload 的快路*。写入那篇讲 **`doNormalUpdate` 先写索引再写 tlog**（注释解释「if we log it, it's definitely been added to the index」）、*硬提交才拿 `getCommitLock()`，软提交跳过*、*`shouldCommit` 判 `writer.hasUncommittedChanges()`*。

**C 组讲「一条查询怎么被拆开再拼回」。** 解析那篇讲 **`getParser` 只在 `qstr.startsWith(QueryParsing.LOCALPARAM_START)` 时剥 `{!...}`**、*`QParserPlugin.DEFAULT_QTYPE` 指向 lucene*、*edismax 先原样解析、失败才 `parseEscapedQuery`*。组件链那篇讲 **`nextStage = Math.min(nextStage, c.distributedProcess(rb))`**、*`HttpShardHandler` 在 `cancellationLock` 内合登记与入队*、*`createMainQuery` 强制分片 `START=0` 并回传 `FIELD_SORT_VALUES`*。

**D 组讲「什么值得缓存、分面怎么补偿」。** 缓存那篇讲 **`filterCache` 键是 Query、`queryResultCache` 键是 `QueryResultKey`**、*`getDocSet` 只在 `largestPossible >= minSetSizeCached` 时缓存*、*有查询限制时不走 `computeIfAbsent` 以免等死*。分面那篇讲 **`selectFacetMethod` 四选一（enum/fcs/fc/uif）**、*overrequest 默认 `ratio 1.5 + count 10`*、*range 分面在分片侧强制 `mincount = 0`*。

**E 组讲「谁在哪、坏了怎么补」。** 集群状态那篇讲 **发布前先 `ensureRegisteredSearcher`、RECOVERING/ACTIVE 与 term 同步变更**、*`ZkStateReader` 重连后重建全部 watcher*、*per-replica-state 把全局 state.json 拆成每副本 znode*。选主与恢复那篇讲 **`canBecomeLeader` 是 `term == maxTerm`**、*`ConnectionLossException` 时先查自己是否已注册*、*`doRecovery` 按 `requireTransactionLog` 分两路*。

**盘点范围**：codeload tarball 共 **9067 文件**，Java **4753 文件 / 943561 行**。核心子树：`search/` 331 文件 / 62845 行（facet 65、join 41、grouping 34）、`handler/` 305 文件 / 66811 行（admin 140、component 62）、`cloud/` 105 文件 / 29595 行（api 45、overseer 9）、`update/` 104 文件 / 24670 行（processor 73）、`core/` 83 文件 / 20921 行、`schema/` 80 文件 / 20281 行、`request/` 22 文件 / 5729 行、`parser/` 8 文件 / 4404 行。集群状态的两个数据类不在 core 里，`ClusterState` 在 `solr/solrj/src/java`、`ZkStateReader` 在 `solr/solrj-zookeeper/src/java`，因此 `--src-prefix` 用三前缀。源码锚点 `solr@codeload-tarball`（无 .git）。

- **v2 新增**：[`f01-solr-core-lifecycle.md`](f01-solr-core-lifecycle.md) —— SolrCore 创建卸载：容器/core/reader 分层、引用计数与摘牌释放

- **v2 新增**：[`f02-core-container-multi-core.md`](f02-core-container-multi-core.md) —— CoreContainer 多核注册表与按名懒加载

- **v2 新增**：[`f03-index-schema-load-validate.md`](f03-index-schema-load-validate.md) —— IndexSchema 先类型后字段的加载与校验

- **v2 新增**：[`f04-schema-field-type-binding.md`](f04-schema-field-type-binding.md) —— SchemaField 类型引用与 createField 行为
- **v2 新增**：[`f05-fieldtype-analyzer-trio.md`](f05-fieldtype-analyzer-trio.md) —— FieldType 索引/查询/多词项三套分析器的分路径取用

- **v2 新增**：[`f06-copyfield-doc-build.md`](f06-copyfield-doc-build.md) —— 建 Document 阶段的字段复制：多对一汇聚与目标分析器

- **v2 新增**：[`f07-dynamic-field-wildcard.md`](f07-dynamic-field-wildcard.md) —— 动态字段按模式长度降序匹配与现场生成缓存

- **v2 新增**：[`f08-docvalues-column-store.md`](f08-docvalues-column-store.md) —— DocValues 按文档号排列的列式字段布局与随机访问缓存

- **v2 新增**：[`f09-triefield-range-index.md`](f09-triefield-range-index.md) —— 数值按精度分层建索引与范围查询剪枝

- **v2 新增**：[`f10-densevectorfield-dimension-encoding.md`](f10-densevectorfield-dimension-encoding.md) —— 固定维度声明、编码分派与维度不符的写入拒绝

- **v2 新增**：[`f11-binary-quantized-densevector-field.md`](f11-binary-quantized-densevector-field.md) —— 二值量化字段：薄子类改写三处，量化格式与全精度重排

- **v2 新增**：[`f12-late-interaction-maxsim.md`](f12-late-interaction-maxsim.md) —— 后期交互字段：多向量打包进 DocValues，lateVector 函数交棒 Lucene 做 MaxSim

- **v2 新增**：[`f13-field-storage-index-switches.md`](f13-field-storage-index-switches.md) —— 字段三开关：属性位联动计算、三份物理表示与查询侧能力检查

- **v2 新增**：[`f14-managed-schema-runtime-evolution.md`](f14-managed-schema-runtime-evolution.md) —— 托管 schema 运行时加字段：锁内重读、浅拷贝、版本 CAS 与 searcher 换代

- **v2 新增**：[`f15-tokenizer-chain-three-stages.md`](f15-tokenizer-chain-three-stages.md) —— TokenizerChain 三级管线：字符过滤、分词、词元过滤的串联与终止信号

- **v2 新增**：[`f16-dual-analysis-index-query.md`](f16-dual-analysis-index-query.md) —— 索引与查询双分析：两份分析器、三份缓存与多词项旁路的一致性

- **v2 新增**：[`f17-reversed-wildcard-filter.md`](f17-reversed-wildcard-filter.md) —— 反转词项让后缀通配走倒排前缀扫描，含 shouldReverse 判定与范围防护

- **v2 新增**：[`f18-synonym-mapping-expansion.md`](f18-synonym-mapping-expansion.md) —— 托管同义词映射经 REST 管理，显式映射与等价映射决定 includeOrig 展开方向

- **v2 新增**：[`f19-stemming-lemmatization.md`](f19-stemming-lemmatization.md) —— 词干过滤器把不同词形归一到同一词干，keywordMarker 保护例外词，两侧同链才能跨词形命中

- **v2 新增**：[`f20-stopword-filtering.md`](f20-stopword-filtering.md) —— 停用词过滤：静态词表与 REST 托管词表，改词表需 reload 才生效

- **v2 新增**：[`f21-char-filter-mapping.md`](f21-char-filter-mapping.md) —— 字符过滤与映射：分词前改写 Reader，按名/按类加载，两侧单侧声明与复用只一次

- **v2 新增**：[`f22-multi-field-analysis-paths.md`](f22-multi-field-analysis-paths.md) —— 多字段分析路径：写入阶段复制值到多个字段，查询字段名决定分析器，maxChars 截断影响命中

- **v2 新增**：[`f23-analysis-request-handler.md`](f23-analysis-request-handler.md) —— 分析请求处理器：指定字段与文本即可分阶段复现索引/查询分析，定位线上配置问题

- **v2 新增**：[`f24-position-increment-phrase-match.md`](f24-position-increment-phrase-match.md) —— 位置增量与短语匹配：倒排位置如何验证词序，解释停用词留洞、同义词分叉与短语失配

- **v2 新增**：[`f25-token-payload.md`](f25-token-payload.md) —— 词元载荷 payload：索引侧编码写入、评分阶段解码聚合，只改变分数不改变命中集合
- **v2 新增**：[`f26-stats-component-two-phase-aggregation.md`](f26-stats-component-two-phase-aggregation.md) —— 统计的两次累加：分片局部值、协调节点同构再累加，文档集可因 ex 排除而不同
- **v2 新增**：[`f27-block-cache-bank-empties.md`](f27-block-cache-bank-empties.md) —— 块缓存：银行位图原子占位、maxEntries 少一留空块、已有块拒写、fetch 读后判移除
- **v2 新增**：[`f28-hash-range-query-two-phase-cache.md`](f28-hash-range-query-two-phase-cache.md) —— 哈希区间过滤：两阶段迭代器、按 leaf 的整段哈希缓存、缓存缺失只降速不改结果
- **v2 新增**：[`f29-query-limit-timeout-cancellation-interface.md`](f29-query-limit-timeout-cancellation-interface.md) —— 查询限额三件套：继承超时接口的限额契约、逐文档检查的取消开关、可退出异常的子类
- **v2 新增**：[`f30-marker-interfaces-and-metric-tiers.md`](f30-marker-interfaces-and-metric-tiers.md) —— 标记接口承载语义：字段类型两层标记、指标三层泛型、请求族与提案式工厂
- **v2 新增**：[`f31-block-cache-key-and-unit-enum.md`](f31-block-cache-key-and-unit-enum.md) —— 可变键的克隆约定、手写散列三处要点、访问计数从负一开始、计量单位的符号串
- **v2 新增**：[`f32-shard-request-response-doc-merge-strategy.md`](f32-shard-request-response-doc-merge-strategy.md) —— 分片请求的十六位用途掩码、响应不能实现 equals 的理由、ShardDoc 按 id 判等、MergeStrategy 的代价排序
- **v2 新增**：[`f33-shard-handler-abstract-and-replica-source.md`](f33-shard-handler-abstract-and-replica-source.md) —— 分片处理器六个抽象方法、setShardAttributesToParams 的七行改写、ReplicaSource 的三方法与两套坐标、源码里那条自问名不副实的 TODO
- **v2 新增**：[`f34-snapshot-cli-option-mixins.md`](f34-snapshot-cli-option-mixins.md) —— 两个 picocli mixin：SnapshotNameOptions（--snapshot-name，三快照命令共用）与 RecursiveOption（-r/--recursive，ZK cp/ls/rm 用）；对照 @ArgGroup 互斥组与独立 record 参数
- **v2 新增**：[`f35-cluster-node-lock-and-blockcache-store-interfaces.md`](f35-cluster-node-lock-and-blockcache-store-interfaces.md) —— Solr 三个小接口：Node（一个 getName）、DistributedLock（五个方法）、blockcache.Store（借还缓冲两法）
- **v2 新增**：[`f36-v2-api-endpoint-interfaces.md`](f36-v2-api-endpoint-interfaces.md) —— V2 API 端点接口：@Path + @POST/@GET + @Operation/@RequestBody，返回 Jersey 响应模型
- **v2 新增**：[`f37-solr-v2-endpoint-annotations.md`](f37-solr-v2-endpoint-annotations.md) —— 四个 V2 端点接口（CreateCollection / GetPublicKey / DeleteAlias / MigrateReplicas）的注解与签名
- **v2 新增**：[`f38-node-health-endpoint-interface.md`](f38-node-health-endpoint-interface.md) —— Solr 的 NodeHealthApi：GET /node/health 与两个查询参数
- **v2 新增**：[`f39-backup-deletion-response-body.md`](f39-backup-deletion-response-body.md) —— Solr 的 BackupDeletionResponseBody：collection 与 deleted 两个字段的响应体
- **v2 新增**：[`f40-config-znode-version-response.md`](f40-config-znode-version-response.md) —— Solr 的 ConfigZnodeVersionResponse：znodeVersion 的 overlay 与 params 两个 int
- **v2 新增**：[`f41-active-task-details-constructors.md`](f41-active-task-details-constructors.md) —— Solr 的 ActiveTaskDetails：空构造与 id/query 两参构造
- **v2 新增**：[`f42-balance-shard-unique-request-body.md`](f42-balance-shard-unique-request-body.md) —— Solr 的 BalanceShardUniqueRequestBody：property 必填 + 三个可选字段
- **v2 新增**：[`f43-create-collection-snapshot-response.md`](f43-create-collection-snapshot-response.md) —— Solr 的 CreateCollectionSnapshotResponse：collection、snapshot、followAliases 三个字段
- **v2 新增**：[`f44-shutdown-aware-directory.md`](f44-shutdown-aware-directory.md) —— Solr 的 ShutdownAwareDirectory：只有一个 closeOnShutdown 方法的接口

## 关键取舍

**源码事实：** `ConfigSet` 类注释写 "Immutable" 但 `schema` 字段是 `volatile`；`IndexSchema.isMutable()` 直接 `return false;`；`DirectUpdateHandler2.doNormalUpdate` 的注释写 tlog 写在索引之后，理由是「if we log it, it's definitely been added to the index」；`SolrIndexConfig` 默认 `ramBufferSizeMB = 100`、`useCompoundFile = false`；`QueryResultKey` 的过滤器哈希是 `h += filt.hashCode()`，注释说这是为了让不同顺序得同一哈希；`ShardTerms.canBecomeLeader` 是 `values.getOrDefault(coreNodeName, 0L) == maxTerm`；`SolrConfig` 里 `maxWarmingSearchers` 默认 1、`useColdSearcher` 默认 false；`FacetParams.FACET_OVERREQUEST_RATIO` 默认 1.5、`FACET_OVERREQUEST_COUNT` 默认 10。

**架构推论：** Solr 把「不可变对象 + 指针替换」变成贯穿全栈的默认手法——ConfigSet 换 schema 是换指针、searcher 换代是换指针、ClusterState 更新是 `copyWith` 造新对象。代价是每次变更都要造新对象，收益是读侧完全无锁。

**架构推论：** 三处「先便宜后精确」的两段式设计（overrequest 再 refine、先原样解析再转义重解析、先指纹判等再逐版本比对）说明这套代码的作者默认倾向是「用廉价近似覆盖绝大多数情况，只在异常分支付费」。

**架构推论：** 一致性责任被分散到 ZooKeeper 的版本号、ZK 顺序节点的序号、tlog 的版本号三个不同机制上，每个机制各自成立但没有统一的不变量；这是分布式系统里常见的「局部正确、全局靠约定」。

**而有一处主核明显更强：** 两者在「元数据 vs catalog」「tlog vs WAL」「searcher 快照 vs MVCC 快照」「分片 vs 页」「ZK 版本号 vs 事务 xid」五个问题上同构，但成熟度差距明显——**主核 `engine/db/` 有可被 SQL 自查的 catalog 系统表、带 `before` 镜像与显式中止态（`WAL_ABORT` / `WAL_ABORT_DONE`）的 WAL、由 `src/txn/vacuum.c` 统一裁决回收的 MVCC、以及唯一一条「重放到一致点」的 `src/wal/recovery.c` 恢复路径**；Solr 这五处分别退化为 `/admin/config` 读文件、只能前滚的 tlog、靠调用方自觉 `decref` 的 searcher 引用、以及 peer-sync / replication / replicate-only / fingerprint 四条并行的恢复路径。

**对 AI 工程，这 10 个机制直接可用。** 其一，**分层可变性要显式标注**（`final` 配置 + `volatile` schema）。其二，**热替换要原子**（`registerSearcher` 换指针与减旧引用同块）。其三，**乐观并发用版本号 CAS**（`schemaZkVersion`）。其四，**可见性与耐久性分开**（软提交 vs 硬提交/`writer.commit()`）。其五，**扩展点自报位置**（`distributedProcess` 返回 stage 取最小值）。其六，**近似先于精确**（overrequest 再 refine）。其七，**缓存键要含全部影响输出的参数**（`QueryResultKey`）。其八，**背压放入口**（`onDeckSearchers` 上限）。其九，**恢复分级**（指纹 → 差量 → 全量）。其十，**队列消费必须幂等**（`peek → process → remove`）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `SolrCore` | 一个索引目录与全套可替换快照的容器 |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `getSearcher` | 引用计数与换代的主入口 |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `reload` | 持重载锁克隆新 core |
| `solr/core/src/java/org/apache/solr/schema/ManagedIndexSchema.java` | `persistManagedSchemaToZooKeeper` | schema 的版本号 CAS 写 |
| `solr/core/src/java/org/apache/solr/update/DirectUpdateHandler2.java` | `commit` | 硬/软提交与开新 searcher |
| `solr/core/src/java/org/apache/solr/search/QParser.java` | `getParser` | 本地参数分派解析器 |
| `solr/core/src/java/org/apache/solr/handler/component/FacetComponent.java` | `getFacetCounts` | 四类分面的统一取数入口 |
| `solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java` | `filterCache` | Query 到 DocSet 的位图缓存 |
| `solr/core/src/java/org/apache/solr/cloud/LeaderElector.java` | `joinElection` | ZK 顺序节点选举 |
| `solr/core/src/java/org/apache/solr/cloud/ShardTerms.java` | `canBecomeLeader` | term 闸决定谁够格当主 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 官方参考指南](https://solr.apache.org/guide/solr/latest/index.html)
- [SolrCloud 部署与集群状态](https://solr.apache.org/guide/solr/latest/deployment-guide/solrcloud.html)
- [Lucene 核心 API](https://lucene.apache.org/core/9_0_0/index.html)
- [ZooKeeper 程序员指南](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核是单机多模态内核，一条 WAL 加一套 catalog 就把一致性讲完；Solr 是分布式搜索服务器，一致性问题被拆到 ZK 版本号、term、tlog 版本、searcher 引用四处。两者的可比之处不在功能，而在**每处「谁说了算」都要有一个可验证的判据**。

**其一，给每个机制找到它的判据。** Solr 的判据分别是 `schemaZkVersion`、`term == maxTerm`、`hasUncommittedChanges()`、引用计数归零。agent 的每个决策点也该有一个「怎么算对」的显式判据，而不是凭感觉收敛。

**其二，把默认值当契约。** `maxWarmingSearchers = 1`、`useColdSearcher = false`、`overrequest ratio = 1.5` 这些数字就是产品行为。agent 的 top-k、重试次数、并行度默认值同样应被当成契约来审。

**其三，避免「四条路径各自正确」。** 主核只有一条恢复路径，Solr 有四条。agent 的系统里如果同一个语义存在多套实现，正确性验证成本会指数上升——优先收敛到一条。

**其四，让状态可被自身查询。** 主核的 catalog 能用 SQL 查，Solr 的 configset 只能读文件。agent 的中间状态（任务进度、工具调用记录）应尽可能结构化、可被自身查询，而不是散在日志里。

**其五，读侧无锁靠写侧造新对象。** 这条在 Solr 里出现四次（ConfigSet、ClusterState、searcher、`ManagedIndexSchema`）。agent 的共享状态同样首选这种模型，只在真正必要时才引入锁。

**而有一处主核明显更强：** 主核的一致性由单一事务管理器裁决，任何组件都问同一个真相源；Solr 的四处判据各自维护自己的状态机，**没有单一的「当前真相」入口，任何跨机制的推理都需要人肉对账**。
