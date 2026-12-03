---
project: janusgraph
feature: backend-orchestration
title: Backend 对多后端的编排与能力探测
page_type: feature
schema_version: 1
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/diskstorage/Backend.java
    symbols: [Backend, EDGESTORE_NAME, INDEXSTORE_NAME, LOCK_STORE_SUFFIX, METRICS_STOREMANAGER_NAME, METRICS_INDEX_PROVIDER_NAME]
  - path: janusgraph-core/src/main/java/org/janusgraph/diskstorage/keycolumnvalue/StoreFeatures.java
    symbols: [StoreFeatures, hasTxIsolation, hasLocking, hasMultiQuery, isKeyOrdered, getScanKeyOrder, hasTimestamps]
---

## 一句话职责

把存储、索引、锁、日志和 ID 分配装配成一台图数据库，并用能力探测（StoreFeatures）向上层声明「这个后端能做什么、不能做什么」。

## 机制是什么

JanusGraph 自己不写存储引擎。它的核心定位是**「图语义到宽列存储的编译器 + 运行时」**：底层可以是 Cassandra、HBase、BerkeleyJE、InMemory，索引可以是 Elasticsearch、Lucene、Solr。要让同一套 Gremlin/图逻辑跑在这些能力差异巨大的后端上，就必须有一层「装配 + 协商」，`Backend` 就是这层。

`Backend` 的类注释写得很直白：「Orchestrates and configures all backend systems: The primary backend storage (KeyColumnValueStore) and all external indexing providers (IndexProvider).」它实现 `LockerProvider` 与 `AutoCloseable`，即在自己生命周期里同时管住锁提供者和资源释放。

它管的不是一张表，而是一组固定的逻辑存储。常量 `EDGESTORE_NAME = "edgestore"` 与 `INDEXSTORE_NAME = "graphindex"` 的注释明确写着「These names are fixed and should NEVER be changed. Changing these strings can disrupt storage adapters that rely on these names for specific configurations.」——**存储名是跨适配器的 ABI，不是内部实现细节**。此外还有 `LOCK_STORE_SUFFIX = "_lock_"`、`SYSTEM_TX_LOG_NAME = "txlog"`、`SYSTEM_MGMT_LOG_NAME = "systemlog"`，分别给锁表、事务日志、管理日志留出固定命名空间。`janusgraph_ids` 这类 ID 表名反而被移进了配置，注释说明这是为了「clear the upgrade path from Titan to JanusGraph」。

真正决定「上层能用什么」的是 `StoreFeatures`。它不是一张布尔开关表那么简单，而是一组有因果关系的承诺：`hasTxIsolation` 说事务是否隔离；`hasLocking` 说后端是否支持比较并写式的锁；`hasMultiQuery`、`getMultiSlices` 说能否把多个行键的切片合并成一次批量请求；`isKeyOrdered` / `getScanKeyOrder` 说键的顺序是否可被客户端计算——后者尤其关键，注释说 Cassandra 在 Murmur3 分区器下的 token 顺序就是「确定性但非自然序」，声明这个比较器后，多查询扫描就能用**无损 merge-join** 代替「有界缓冲区」（后者对扫描期间并发写入的恢复能力有上限）。`isKeyConsistent` 则明确是**比全局强一致更弱的「行级强一致」**——JanusGraph 的一致性协议只需要这一条。

## 怎么实现的

**装配顺序是「依赖倒置」的。** `Backend` 从 `GraphDatabaseConfiguration` 读配置，反射加载 `StoreManager` 与 `IndexProvider`，然后按能力组合出高层组件：如果后端 `hasLocking()` 为真就用后端原生锁，否则用 `ConsistentKeyLocker` 在 `edgestore` 旁另开一张锁表模拟；如果配置了缓存就把 `KeyColumnValueStore` 包进 `ExpirationKCVSCache` / `KCVSCache`，再包一层 `MetricInstrumentedStoreManager`；索引侧同理包 `MetricInstrumentedIndexProvider`。**装配期做的抉择，运行期不再重复判断**——这是这类抽象层最重要的纪律。

**能力探测不是「接口里加个方法」，而是「接口能力的显式声明」。** `StoreFeatures` 的方法覆盖了扫描（unordered/ordered/consistent）、批量（multi-query、batch mutation）、一致性（tx isolation、key consistency）、时间（timestamps、preferred timestamps、cell TTL / store TTL）、局部性（local key partition）、分布式（isDistributed）六个维度。上层代码在读路径上会针对这些能力选择不同算法：例如 `hasMultiQuery()` 为真时，多顶点查询就可以合并成一批，否则退化为逐键请求；`hasCellTTL()` 决定属性过期是在后端自动消失，还是由 JanusGraph 自己读时过滤。

**指标是装配出来的，不是散落在业务代码里。** `Backend` 定义了 `METRICS_STOREMANAGER_NAME = "storeManager"`、`METRICS_MERGED_STORE = "stores"`、`METRICS_MERGED_CACHE = "caches"`、`METRICS_CACHE_SUFFIX = ".cache"`、`METRICS_INDEX_PROVIDER_NAME = "indexProvider"` 这一组常量，用装饰器模式把每个后端调用包成一次计时。**「所有后端调用都是可观测的」是结构保证**：任何新后端只要实现 `KeyColumnValueStore`，就会被统一包上指标层，不需要自己写打点代码。配置里还有 `METRICS_MERGE_STORES` 控制是否把多个 store 的指标合并成一个前缀。

**并行后端操作也有专门配置。** 源码里出现 `PARALLEL_BACKEND_OPS`、`NUM_MUTATIONS_PARALLEL_THRESHOLD`、`PARALLEL_BACKEND_EXECUTOR_SERVICE_*` 一整组常量，说明「把多个 mutation 并行打给后端」是 `Backend` 层的职责，而不是某个具体后端的能力。`BackendTransaction` 里的 `MIN_TASKS_TO_PARALLELIZE = 2` 就是这条路径的启用阈值。

## 关键取舍

**源码事实：** `Backend.java` 的类注释写「Orchestrates and configures all backend systems」，并把 `EDGESTORE_NAME` / `INDEXSTORE_NAME` 标为「fixed and should NEVER be changed」；`StoreFeatures.java` 有 `hasTxIsolation` / `hasLocking` / `hasMultiQuery` / `isKeyOrdered` / `getScanKeyOrder` / `isKeyConsistent` / `hasCellTTL` / `hasTimestamps`；`getScanKeyOrder` 的注释明确点出 Cassandra 的 Murmur3 token 顺序与「lossless merge-join strategy of multi-query scans」的关系；`Backend` 定义 `METRICS_STOREMANAGER_NAME`、`METRICS_MERGED_CACHE`、`METRICS_CACHE_SUFFIX` 等常量。

**架构推论：** **把「后端差异」集中成一张能力表，比在每个调用点写 if-else 更可维护。** 新后端只需回答十几个布尔问题，上层算法自动适配。

**架构推论：** **「行级强一致」是分布式图数据库足够的地基。** JanusGraph 不要求全局事务一致，只要求同一行的读改写有序——这把可用性和扩展性放到了正确性前面。

**架构推论：** **固定存储名是跨版本的兼容契约。** 把 `janusgraph_ids` 移到配置而保留 `edgestore` 硬编码，是「哪些名字属于协议、哪些属于实现」的一次显式划线。

**架构推论：** **观测要放在装配层而不是业务层。** 装饰器包一次，所有实现都自动可观测；散落的打点会随实现数量线性膨胀。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 与 WAL 是**自持的、单一实现的**：`catalog/catalog.c` 直接管 schema 元数据，`wal/wal.c` 用 LSN 串起所有更新，`txn/mvcc.c` 用 `Snapshot` 给出全局一致的可见性视图。JanusGraph 用 `StoreFeatures` 换来了「一套图语义跑十种后端」的自由，代价是**没有全局 MVCC**：`hasTxIsolation` 只是后端可选能力，`isKeyConsistent` 明说只保证单行。主核能在单进程里给出确定性的事务顺序与崩溃恢复边界，这是这套能力协商架构换不来的。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/diskstorage/Backend.java` | `Backend` | 编排存储/索引/锁/日志/ID 的总装配器 |
| 同上 | `EDGESTORE_NAME` / `INDEXSTORE_NAME` | 固定逻辑存储名，跨适配器 ABI |
| 同上 | `LOCK_STORE_SUFFIX` / `SYSTEM_TX_LOG_NAME` | 锁表与事务日志命名空间 |
| 同上 | `METRICS_STOREMANAGER_NAME` / `METRICS_INDEX_PROVIDER_NAME` | 指标装饰器的度量前缀 |
| `janusgraph-core/src/main/java/org/janusgraph/diskstorage/keycolumnvalue/StoreFeatures.java` | `StoreFeatures` | 后端能力声明接口 |
| 同上 | `hasTxIsolation` / `hasLocking` / `hasMultiQuery` | 隔离、锁、批量读取能力 |
| 同上 | `isKeyOrdered` / `getScanKeyOrder` | 键序与无损 merge-join 的前提 |
| 同上 | `hasTimestamps` / `hasCellTTL` | 时间戳与 TTL 能力 |

## 参考

- [JanusGraph 源码仓库](https://github.com/JanusGraph/janusgraph)
- [JanusGraph 存储后端文档](https://docs.janusgraph.org/storage/backend/)
- [TinkerPop 官网](https://tinkerpop.apache.org/)
- [Bigtable 论文](https://research.google/pubs/pub27898/)

## 与主核 / AI 的关系

本页与主核 `engine/db/` 的对照，落在「抽象层放在哪里」这个问题上。

**其一，能力探测 vs 分层铁律。** 主核用 `tools/check_deps.sh` 强制 L0→L4 的依赖方向：L2 的 catalog/index 禁依赖 query/spi，L4 的模态之间禁互相 include。JanusGraph 的 `StoreFeatures` 是**运行时协商**而非**编译期分层**：哪个后端能做什么，要等 `Backend` 装配时读配置才知道。前者把约束写进构建脚本，后者写进能力对象。

**其二，多后端适配 vs 单一实现。** 主核只有一个堆表 + pager，`pager_get` 只认页号；JanusGraph 要同时兼容 Cassandra/HBase/BerkeleyJE，`StoreFeatures` 的十几个方法就是「为差异付的税」。**如果你只需要一个后端，这套税完全不必交**——这是主核更轻的原因。

**其三，指标装饰器 vs 手写打点。** `MetricInstrumentedStoreManager` 在装配时包一层，所有后端自动可观测；主核的 `pg_stat_activity` 对应观测散在各执行入口，靠约定调用。装饰器方式对 agent 尤其有用。

**其四，全局 MVCC vs 行级一致。** 主核 `txn/mvcc.h` 的 `Snapshot` 对所有表给出一个统一的一致性视图；JanusGraph 的 `isKeyConsistent` 明示只保证行级。**图遍历往往跨大量顶点，主核的视图更适合「一次查询看到完整世界」。**

对 agent 工程有五条启示：

**一，把环境差异做成能力表。** agent 会接不同的模型、向量库、文件系统，仿 `StoreFeatures` 写一张声明表，比在每个调用点试探更可靠。

**二，固定身份名当协议。** 关键产物名（如 `edgestore`）一旦成为跨组件约定就不要改，可配置的才放进配置层。

**三，观测在装配层统一加。** 装饰器包一次，所有实现自动可观测，避免遗漏。

**四，并行阈值要显式。** `MIN_TASKS_TO_PARALLELIZE = 2` 说明「并行不是默认」，小批量走串行反而更快——agent 的批量工具调用同理。

**五，「降级」比「报错」更实用。** JanusGraph 对不具备 multi-query 的后端退化为逐键请求，agent 对工具能力不足也应设计优雅降级路径。
