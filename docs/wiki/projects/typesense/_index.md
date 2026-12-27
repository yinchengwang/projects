---
project: typesense
page_type: overview
display_name: Typesense
repo: https://github.com/typesense/typesense
license: GPL-3.0
language: C++
stars: 27166
stars_as_of: 2026-11-23
refs:
  - path: include/index.h
    symbols: [Index, search_args]
  - path: include/art.h
    symbols: [art_tree, art_leaf]
  - path: include/posting_list.h
    symbols: [posting_list_t]
  - path: include/store.h
    symbols: [Store]
  - path: src/raft_server.cpp
    symbols: [ReplicationState::write]
  - path: include/match_score.h
    symbols: [Match]
  - path: include/collection.h
    symbols: [Collection]
---
## 一句话职责

一个以「开箱即用的模糊搜索」为第一目标的全内存搜索引擎：倒排与所有辅助索引常驻内存，RocksDB 只承担持久化与请求日志，一致性由单主 Raft 把每个写请求变成复制日志来保证。

## 机制是什么

Typesense 的自我定位写在仓根的 `DESIGN.md` 里，七条动机几乎每条都对应一处代码取舍：简单（默认配置就该能用）、开箱即用的容错（不牺牲速度与内存）、全内存（磁盘只做持久化与未索引大字段）、读多写少、快但不牺牲相关性、聚焦搜索而非通用数据存储、可用性优于一致性。这份动机表是理解全仓的钥匙：它不是「更小的 Elasticsearch」，而是「把查询延迟压进 200ms 的检索服务」。

**机制地图是三层同心圆。**

**内圈是内存索引。** 每个字段一棵 ART（`include/art.h`），键是以 `\0` 结尾的词项，叶子挂分块倒排（`include/posting_list.h` 的 `posting_list_t`）；短倒排走紧凑柔性数组（`posting.h` 的 `compact_posting_list_t`），超过 64 个 uint32 才升级成 256 元素一块的块链。所有文档号与位置落在 FOR 位压缩整数数组上（`array_base.h` / `array.h` / `sorted_array.h`，编码由外部库 libfor 提供）。主倒排之外还有六份旁路索引：数值 `num_tree_t`、facet 四片哈希表、字符串排序 `adi_tree_t`、geo 的 S2 词项表，以及 `sort_index` 与 `geo_array_index`。

**中圈是集合与文档。** `Collection`（`include/collection.h`）持有一套 `field` 模式、一份 `Index`、覆盖规则与默认排序字段；模式里有静态字段与动态字段两类，前者强类型、后者靠 `.*` 或正则兜底。用户看到的字符串 `id` 与内部自增的 `seq_id` 是两套编号，一切内存索引都用 `seq_id` 做键，改 ID 只需换一条映射而不是搬索引。

**外圈是写入与复制。** 写请求经 `ReplicationState` 变成 braft 日志，`on_apply` 只丢进 `BatchedIndexer` 队列、按集合名哈希分线程，再由 `Index::batch_memory_index` 分两遍：4 窗口并行验证 + 按字段并行写索引。持久化走 `Store`（`include/store.h`），它是 RocksDB 的唯一封装，用一套 `$` 前缀把文档、id 映射、集合元数据、请求日志塞进同一个 KV 空间。

**相关性模型是这套架构里最反直觉的一点：没有 BM25，也没有 tf-idf。** 全仓搜索 `BM25`/`tf-idf`/`idf` 零命中。`Match::get_match_score`（`include/match_score.h`）把「唯一词数 / 窗口内命中数 / 纠错代价 / 邻近度 / 是否精确」压进一个 `uint64_t`，多字段再叠字段权重，排序就是整数比较。

**盘点范围**：`.cache/repos/typesense` 共 200 个文件（codeload tarball，无 .git 元数据）。`src/` 33 文件 23537 行（`index.cpp` 5573 行、`collection.cpp` 3168 行是两大主体）；`include/` 顶层 54 文件 55058 行（另有 `include/tsl/` 3 文件 3322 行），其中自研头文件 42 个 7801 行、vendored 12 个 47257 行（`json.hpp` 876KB、`sparsepp.h` 219KB、`sse2neon.h` 342KB 占大头）；`include/tsl/` 3 文件 3322 行（`htrie_map` 用于查询期 qtoken 集合）；`test/` 52 文件 28345 行（`collection_test.cpp` 183KB、`collection_filtering_test.cpp` 99KB 为主）；`src/main/` 3 文件 447 行；`cmake/` 10 个依赖下载脚本。**自研代码约 3 万行 C++**，属于小而密的检索服务。

## 怎么实现的

本文库按 5 个机制领域组织，共 10 篇机制页，顺序对应「数据怎么存 → 怎么写进来 → 怎么被查出来」的完整路径。

**A-索引数据结构** 是存储底座。压缩整数数组决定了一切倒排的内存形态；ART 决定词项如何被定位与前缀遍历。这两篇解释了为什么 Typesense 能在单机内存里装下千万级文档。

**B-倒排与辅助索引** 是查询的两条腿。分块倒排表承担主检索与交集求并；数值/分面/排序索引承担过滤、聚合与排序。前者是「命中」的来源，后者是「约束」的来源。

**C-文档模式与存储** 是契约与落盘。模式决定哪些字段可搜可分面可排序、动态字段如何兜底；RocksDB 封装决定键怎么排、快照怎么生成、复制日志从哪来。

**D-写入与复制** 是写入链路。批量索引管线解释了三级异步（Raft 日志 → 请求队列 → 按字段并行建索引）；Raft 复制解释了单主如何分配顺序、快照如何暂停与替换。

**E-检索与打分** 是读路径。分词/前缀/模糊三件事共用一棵 ART 树；匹配分位打包与 Topster 堆决定最终名次。

### A-索引数据结构（2 篇）

| 页文件 | 标题 |
|---|---|
| [`a01-compressed-int-arrays.md`](a01-compressed-int-arrays.md) | 位压缩整数数组与有序集合 |
| [`a02-art-token-tree.md`](a02-art-token-tree.md) | 自适应基数树与词项索引 |

### B-倒排与辅助索引（2 篇）

| 页文件 | 标题 |
|---|---|
| [`b01-posting-list-blocks.md`](b01-posting-list-blocks.md) | 分块倒排表与批量交集 |
| [`b02-filter-facet-index.md`](b02-filter-facet-index.md) | 数值、分面与排序的辅助索引 |

### C-文档模式与存储（2 篇）

| 页文件 | 标题 |
|---|---|
| [`c01-collection-schema.md`](c01-collection-schema.md) | 集合模式与动态字段 |
| [`c02-rocksdb-store.md`](c02-rocksdb-store.md) | RocksDB 存储封装与键布局 |

### D-写入与复制（2 篇）

| 页文件 | 标题 |
|---|---|
| [`d01-batched-indexing.md`](d01-batched-indexing.md) | 批量索引管线与字段并行写入 |
| [`d02-raft-replication.md`](d02-raft-replication.md) | 单主 Raft 复制与快照 |

### E-检索与打分（2 篇）

| 页文件 | 标题 |
|---|---|
| [`e01-fuzzy-prefix-search.md`](e01-fuzzy-prefix-search.md) | 分词、前缀与模糊纠错检索 |
| [`e02-match-scoring-ranking.md`](e02-match-scoring-ranking.md) | 匹配分位打包与排序聚合 |

- **v2 新增**：[`f01-art-node-growth.md`](f01-art-node-growth.md) —— 自适应基数树四档节点升级：字段排布、copy_header 保留 max_score 与插入下降路径
- **v2 新增**：[`f02-art-fuzzy-search-pruning.md`](f02-art-fuzzy-search-pruning.md) —— 编辑距离剪枝：三行 DP、fuzzy_search_state 三态与 max_score 候选收窄
- **v2 新增**：[`f03-art-exact-range-search.md`](f03-art-exact-range-search.md) —— 数字有序编码 + 四路比较器三态遍历，与 num_tree 旁路范围过滤划清边界
- **v2 新增**：[`f05-posting-list-block-compression.md`](f05-posting-list-block-compression.md) —— 倒排表分块与压缩：三数组布局、块满分裂、压缩 id_offsets 与两形态互转
- **v2 新增**：[`f06-block-intersector-parallel.md`](f06-block-intersector-parallel.md) —— 并行求交：按最短列表块切窗、四 worker 独立推进、边界互斥与条件变量聚合
- **v2 新增**：[`f07-or-iterator-union.md`](f07-or-iterator-union.md) —— 多词并集：curr_index 缓存最小 ID、同值全推去重与惰性推进

- **v2 新增**：[`f04-adi-tree-suggest-rank.md`](f04-adi-tree-suggest-rank.md) —— adi_tree 排序树：scions 计数字典序 rank，remove 收缩独苗链

- **v2 新增**：[`f08-id-list-segment-filter.md`](f08-id-list-segment-filter.md) —— id_list_t 过滤专用轻量分段：compact/full 互补、非最大推进求交与块链维护

- **v2 新增**：[`f09-topster-fixed-capacity.md`](f09-topster-fixed-capacity.md) —— Topster 固定容量小顶堆：收集期剪枝去重、指针堆交换与 distinct 分组两阶段

- **v2 新增**：[`f10-tokenizer-locale-separators.md`](f10-tokenizer-locale-separators.md) —— 多 locale 分词器：字符流三态、ICU 断词、两张符号表与位置下标产出

- **v2 新增**：[`f11-run-search-pipeline.md`](f11-run-search-pipeline.md) —— 一次 search 的固定阶段顺序：参数归一、filter 前置、候选枚举、并行打分与 facet 收尾

- **v2 新增**：[`f12-token-candidate-enumeration.md`](f12-token-candidate-enumeration.md) —— Token 候选枚举与 next_suggestion：cost 分组枚举、ldiv 组合分解与最小 cost 优先

- **v2 新增**：[`f13-score-results-proximity.md`](f13-score-results-proximity.md) —— score_results 的位置与邻近度：窗口扫描、分数位打包与 scores[3] 三路合成

- **v2 新增**：[`f14-schema-coerce-dirty-values.md`](f14-schema-coerce-dirty-values.md) —— schema 推断与脏值强转：首值定类型的 auto 判定树、六类 coerce 强转链与四档 dirty_values 取舍

- **v2 新增**：[`f15-index-field-dispatch.md`](f15-index-field-dispatch.md) —— 索引写入的字段分派：按字段类型散落到 ART/num_tree/geo/facet/sort，seq_id 串联各子索引

- **v2 新增**：[`f16-delete-reindex-doc-movement.md`](f16-delete-reindex-doc-movement.md) —— 删除与重建的文档搬移：remove 逐索引撤销、seq_id 双向映射清理与 alter 全量重建

- **v2 新增**：[`f17-filter-bitmap-id-intersection.md`](f17-filter-bitmap-id-intersection.md) —— filter 条件求交：范围/等值/地理统一成有序 ID 集，filter_ids 缓冲逐次 and_scalar 收窄

- **v2 新增**：[`f18-facet-counting-bucketing.md`](f18-facet-counting-bucketing.md) —— facet 计数与分桶：写时存哈希、查时按哈希定位桶，计数坐标与展示值分离

- **v2 新增**：[`f19-geo-point-distance-sort.md`](f19-geo-point-distance-sort.md) —— 地理点过滤与距离排序：S2 词项粗筛 + Contains 精判，打包坐标与哨兵值两阶段精排

## 关键取舍

**源码事实：** 全仓没有 BM25 与 tf-idf（grep 零命中），相关性完全由 `Match::get_match_score` 的位打包整数表达，输出不可度量、只能比较。**源码事实：** 所有主结构在内存，`Index` 没有任何序列化入口，重启靠从 RocksDB 重放原始文档重建索引。**源码事实：** `Store` 默认 `disable_wal = true`，主库的持久化顺序由 braft 日志保证；RocksDB 自带的 `get_updates_since` 复制路径在头文件里存在但主流程不用。**源码事实：** 写入是三级异步的：`ReplicationState::write` 只提交日志、`on_apply` 只入队、`BatchedIndexer` 才真正建索引，客户端拿到 200 时文档还不可检索。**源码事实：** 索引的物理布局全部手工管理（`calloc`/`malloc`/`realloc` + `abort()`），包括 ART 节点、倒排块、压缩数组缓冲；没有 RAII 容器包装，也没有内存池。

**架构推论：** 这套设计的核心是「用一个不可度量的整数分换取可预测的延迟」。没有 IDF 就不需要维护全局 `df`、不需要在删除时递减统计、不需要文档长度归一 —— 写入路径因此可以做到「按字段并行无锁」。代价是无法做分数阈值、无法融合多路召回、无法回答「这个结果有多相关」。

**架构推论：** 「全内存 + 重建式恢复」把持久化复杂度降到最低：磁盘上只有原始文档与元数据两样东西，索引只是它们的纯函数。这条选择的隐含前提是「重建成本可接受」，一旦单集合文档量超过内存或重建时间进入小时级，就必须换架构。

**架构推论：** 三级异步把提交与可见彻底解耦，这正是 `DESIGN.md` 里「可用性优于一致性」的具体形态。它同时解释了为什么 `read()` 是空实现、为什么 follower 的读不做一致性检查 —— 整个系统把「稍旧的结果」当成可接受的默认值。

**而有一处主核明显更强：事务边界与索引一致性。** 主核 `engine/db/` 的所有索引都挂在同一套 catalog 与 WAL 下，一次写入有明确的 xid，提交点由日志定义，索引填充与数据变更可以一起回滚；Typesense 的七份索引（主倒排 + 六份旁路）各自更新、各自清理，`batch_index` 写盘失败只能手写「删内存索引 + 重新索引旧文档」的补偿，没有任何跨索引的原子性。

- **v2 新增**：[`f20-synonyms-and-query-coverage.md`](f20-synonyms-and-query-coverage.md) —— 同义词与查询覆盖：词组哈希建索引、递归替换变体分别检索、覆盖规则吸收词并改写过滤条件

- **v2 新增**：[`f21-highlight-and-pinned-drop.md`](f21-highlight-and-pinned-drop.md) —— 高亮与 pinned/drop：置顶集按位置交错占槽、hidden/drop 排除优先、高亮按 infix 与普通分支分叉
- **v2 新增**：[`f22-batch-write-queue-indexer.md`](f22-batch-write-queue-indexer.md) —— 批写排队与持久化：Raft 应用日志、按集合散列、分片读回、跳过标记、部分索引失败
- **v2 新增**：[`f23-rest-routes-dispatch.md`](f23-rest-routes-dispatch.md) —— REST 路由与分发：方法/路径匹配、读写准入、正文依赖的鉴权、输入/输出分段
- **v2 新增**：[`f24-api-key-collection-auth.md`](f24-api-key-collection-auth.md) —— API Key 与集合级鉴权：固定键匹配、搜索 HMAC 作用域、参数组合与撤销

- **v2 新增**：[`f25-raft-state-machine-snapshot.md`](f25-raft-state-machine-snapshot.md) —— Raft 状态机与快照恢复：捕集器游标、Checkpoint 重载、追赶上界与安全边界

- **v2 新增**：[`f26-document-memory-index-lifetime.md`](f26-document-memory-index-lifetime.md) —— 多路字段索引、写盘补偿与重启重建：文档投影何时存活，何时重新建立

- **v2 新增**：[`f27-schema-constrained-ingestion.md`](f27-schema-constrained-ingestion.md) —— Schema 约束的文档写入：类型转换与可选空值、动态字段和查询边界

- **v2 新增**：[`f28-document-deletion-lifecycle.md`](f28-document-deletion-lifecycle.md) —— 文档删除、字段清理与更新补偿：索引贡献、正文键和全量 ID 集

- **v2 新增**：[`f29-collection-drop-aliases-locks.md`](f29-collection-drop-aliases-locks.md) —— 集合删除、别名解析与过滤批量删除：对象出借锁、持久键范围和候选游标
- **v2 新增**：[`f30-importer-disk-write-compensation.md`](f30-importer-disk-write-compensation.md) —— 导入失败时移除内存写入并尝试恢复旧文档，区分新文档写批与导入汇总
- **v2 新增**：[`f31-compact-posting-full-representation-switch.md`](f31-compact-posting-full-representation-switch.md) —— 词项倒排的紧凑与分块两态：按字槽余量重试、满块分裂和偏移基准的搬移
- **v2 新增**：[`f32-system-metrics-proc-rounds.md`](f32-system-metrics-proc-rounds.md) —— 系统指标来源：磁盘 statvfs、jemalloc 六项计数器、CPU 两次采样相减、网络只认两个网卡名
- **v2 新增**：[`f33-sorted-array-bounds-search-bits.md`](f33-sorted-array-bounds-search-bits.md) —— 有序压缩数组：两次下界定界、界内递归共用分界点、五字节头与 1.3 倍增长
- **v2 新增**：[`f34-cvt-trie-leaf-partial-prefix.md`](f34-cvt-trie-leaf-partial-prefix.md) —— 只实现叶子分支的前缀树：指针低位存标签、叶子块三段布局、写与读完成度不一致
- **v2 新增**：[`f35-file-utils-hardlink-copy-move.md`](f35-file-utils-hardlink-copy-move.md) —— 目录复制先硬链接再复制、不递归枚举、移动的自引用守卫、双缓冲指针交换
- **v2 新增**：[`f36-app-metrics-double-buffer-rps-latency.md`](f36-app-metrics-double-buffer-rps-latency.md) —— 四张稀疏哈希表的双缓冲与读写锁、计数除窗口得速率、均值与防除零、输出补零
- **v2 新增**：[`f37-option-result-and-stackprinter.md`](f37-option-result-and-stackprinter.md) —— Option 的两条成功路径与删掉的默认构造、StackPrinter 的两段式符号化与 popen 读输出
- **v2 新增**：[`f38-option-result-wrapper.md`](f38-option-result-wrapper.md) —— Option 模板的四字段、两构造、四读法与「读错那边静默给默认值」，默认构造被删
- **v2 新增**：[`f50-option-and-exectime-utility.md`](f50-option-and-exectime-utility.md) —— Option<T> 两态结果类（is_ok / get 不检查状态 / 错误码 uint32_t）与 ExecTime 静态起点 + log 微秒
- **v2 新增**：[`f51-http-client-header-blocking.md`](f51-http-client-header-blocking.md) —— HttpClient 头：私有构造单例、静态 api_key/ca_cert_path、curl 回调、五个同步动作（delete 默认超时 120000）与 post_response_async
- **v2 新增**：[`f52-thread-local-vars.md`](f52-thread-local-vars.md) —— thread_local_vars：四个线程局部变量（写日志序号 + 三个断路搜索状态），fork 后要手初始
- **v2 新增**：[`f53-number-t-commented-out.md`](f53-number-t-commented-out.md) —— include/number.h 里被注释掉的 number_t：is_float + intval 位模式
- **v2 新增**：[`f54-server-utils-launch-declarations.md`](f54-server-utils-launch-declarations.md) —— Typesense 的 typesense_server_utils.h：启动期的五个自由函数与全局 server

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/index.h` | `Index` | 全部索引的持有者与检索主入口，1038 行头文件 |
| `include/index.h` | `search_args` | 一次检索的全部输入与输出容器 |
| `include/art.h` | `art_tree` | 每字段一棵词项树 |
| `include/art.h` | `art_leaf` | 变长叶子，挂倒排容器 |
| `include/posting_list.h` | `posting_list_t` | 分块倒排表（256 元素一块） |
| `include/store.h` | `Store` | RocksDB 唯一封装，含复制与快照能力 |
| `include/match_score.h` | `Match` | 匹配分位打包的唯一实现处 |
| `include/collection.h` | `Collection` | 集合：模式、Index、覆盖规则、默认排序字段 |
| `src/raft_server.cpp` | `ReplicationState::write` | 写请求变日志，非主则转发 |
| `src/index.cpp` | 5573 行 | 索引与检索的全部主要逻辑，单文件最大 |
| `src/collection.cpp` | 3168 行 | 文档生命周期与模式变更 |
| `DESIGN.md` | 七条动机 | 全仓取舍的出处：简单、容错、全内存、读多写少、快、聚焦搜索、可用性优先 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [Typesense 官方文档](https://typesense.org/docs/)
- [Typesense 设计说明](https://github.com/typesense/typesense/blob/master/DESIGN.md)
- [ART 论文：The Adaptive Radix Tree](https://db.in.tum.de/~leis/papers/ART.pdf)
- [libfor 压缩库](https://github.com/cruppstahl/libfor)
- [braft Raft 实现](https://github.com/baidu/braft)

## 与主核 / AI 的关系

主核 `engine/db/` 是「从零手写的多模态数据库内核」，Typesense 是「借用成熟组件拼起来的检索服务」。把两者并排放，能看清「数据库」与「索引服务」的分界线在哪里。

**其一，持久化的归属。** 主核自持 pager、heap、WAL、B-tree，页的读写与恢复全在自己手里；Typesense 把持久化整体外包给 RocksDB，连复制日志都借 `GetUpdatesSince`。对 agent 的启示：**自持存储换来的是语义自由（可定义提交点、可定义一致性），借用组件换来的是开发速度**；选哪条取决于你是否需要「精确的恢复语义」。

**其二，相关性模型的可度量性。** 主核的 BM25 输出 double，可做阈值、可融合；Typesense 的位打包整数只能比较。对 agent 的启示：**如果召回结果要参与融合（例如 RAG 里的多路召回加权），分数必须是可度量的；如果只做单一排序，整数位打包更省事也更快**。

**其三，索引一致性的代价。** 主核的多模态索引挂在同一套 catalog 与 WAL 下；Typesense 的七份索引各自更新。对 agent 的启示：**每增加一份派生索引，就多一处「与主数据不同步」的风险**；要么有统一事务，要么必须把「重建」做成常规能力。

**其四，容量与内存的绑定。** 全内存设计让 Typesense 的查询延迟极稳定，但集合规模受内存硬约束，且重启要重建索引。主核的 buffer pool 让「数据大于内存」成为可运行状态。对 agent 的启示：**「全部装进内存」是一个只能在特定规模下成立的假设**，选它就要同时准备「规模超限时的降级路径」。

**其五，字段并行的启发。** `batch_memory_index` 按字段而不是按文档并行，因为它改的是「每字段一棵树」这种天然分片的结构。对 agent 的启示：**并行度应由目标数据结构的分片边界决定**；先看结构，再定线程数，比先定线程数再去加锁要省一个量级。
