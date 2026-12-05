---
project: tdengine
feature: supertable-tagindex
title: 超级表、子表与标签索引
page_type: feature
schema_version: 1
refs:
  - path: source/dnode/mnode/impl/src/mndStb.c
    symbols: [mndProcessCreateStbReq, mndCheckCreateStbReq, mndBuildStbTxnView]
  - path: source/dnode/vnode/src/meta/metaTable.c
    symbols: [metaAddTableTag, metaCreateTagIdxKey, metaUpdateTableChildTableTagValue]
  - path: source/dnode/vnode/src/inc/meta.h
    symbols: [STagIdxKey, SCtbIdxKey, SUidIdxVal, STbDbKey]
  - path: source/dnode/vnode/src/meta/metaQuery.c
    symbols: [metaGetTableEntryByName, metaReaderGetTableEntryByUid, metaOpenStbCursor]
  - path: source/libs/index/src/index.c
    symbols: [indexPut, indexSearch, idxTermSearch, idxSerialCacheKey]
---
## 一句话职责

超级表是 TDengine 的两级元模型：超级表定义「有哪些标签列、有哪些数据列」，子表是某个具体设备（或测点组合）的标签取值。标签索引负责「给定标签条件，快速查出匹配的子表 id 集合」，让查询能跳过不相关的子表。它不管时序数据块的编码，也不决定查询计划怎么选。

## 机制是什么

**超级表是 schema，子表是标签取值的实例。** 一个超级表（`suid`）定义列结构：数据列（时间戳 + 若干值列）与标签列（若干可变类型列）。子表（`uid`）不重复存 schema，只存「属于哪个 suid」+「各标签列的具体取值」。**这个设计让十万子表共享一份 schema** —— 若每个子表都存完整 schema，元数据体积会爆炸。

**标签索引的 key 是「超级表 + 标签列 + 标签值 + 子表」。** `metaCreateTagIdxKey` 构造的 key 包含 `suid`、`colId`（标签列在超级表里的位置）、标签值字节、类型、`uid`。**key 里有子表 id，说明它不是「标签值 → 子表集合」的集合索引，而是「每个 (标签列, 值, 子表) 组合一条记录」的明细索引**。查询时按 `suid + colId + 值` 前缀扫，取出的每条记录给一个 uid。

**有几种索引 key 结构，分别对应不同查询维度。** `STagIdxKey` 是标签索引 key（上面那种），`SCtbIdxKey` 是子表索引 key（按子表名定位），`SUidIdxVal` 是 uid 到元数据的映射值，`STbDbKey` 是表存在于哪个数据库。**四种 key 服务四类查询**：按标签查子表、按名字查子表、按 uid 查元数据、按库列举表。

**没建索引的标签列会被跳过。** `metaAddTableTag` 里有一句 `if (IS_INVALID_TYPE(pTagColumn->type)) continue;  // never indexed, see metaCreateTagIdxKey` —— 某些类型的标签列（如 JSON 或变长二进制）不建索引，查询时只能扫全部子表。**这个「不支持」是显式的，不是遗漏**。

**建超级表走 mnode 事务，但标签索引落在 vnode 的 meta 里。** `mndProcessCreateStbReq` 处理建 STB 请求，`mndCheckCreateStbReq` 校验（重名、列数、类型），`mndBuildStbTxnView` 编出事务视图。**真正的标签索引写入发生在 vnode 的 `metaAddTableTag`**，因为索引数据按 vnode 分布存储 —— mnode 只负责「这个超级表存在」这一事实。

**改标签值要同时改索引。** `metaUpdateTableChildTableTagValue` 在更新子表标签值时，必须删掉旧索引条目、插入新条目。**这个「双写」是标签索引最容易出错的地方** —— 若只改了值没改索引，按标签查询就会漏掉这个子表或误命中。

**标签索引有两套实现：内存索引与磁盘索引。** `source/libs/index` 下的 `indexPut` / `indexSearch` / `idxTermSearch` 是通用索引抽象，支持内存与持久化两种后端。**内存索引快但重启要重建，磁盘索引慢但持久**，选哪个取决于子表规模与重启频率。

## 怎么实现的

查询「标签 `location='bj'` 的子表」的路径：解析 WHERE 条件 → 识别 `location` 是标签列 → 构造 `STagIdxKey(suid, colId_of_location, 'bj', TYPE)` → 调 `indexSearch` 做前缀扫描 → 每条命中记录解出 `uid` → 得到子表 id 集合 → 只扫这些子表的数据。

**索引扫描是「前缀 range scan」而不是「精确点查」。** 因为 key 的结构是 `suid | colId | 值 | 类型 | uid`，按前三段前缀扫就能拿到所有匹配的子表 id。**这个设计让「同值多子表」的查询是一次扫描而非多次点查**。

**`idxSerialCacheKey` 是 key 的序列化函数。** 它把结构化的 `ICacheKey` 序列化成字节串，供底层 KV 或索引结构使用。**序列化的字节顺序必须与比较顺序一致** —— 否则前缀扫描会漏掉部分结果。这是这类索引实现的核心约束。

**`metaOpenStbCursor` 提供遍历超级表全部子表的能力。** 它打开一个游标，可以逐条读子表元数据。**用途是「查全部子表」的场景**（如 `SELECT COUNT(*) FROM stb` 要先列出所有子表），此时不走标签索引而是全扫。

**`metaGetTableEntryByName` 与 `metaReaderGetTableEntryByUid` 是两条定位路径。** 前者按（库名 + 表名）查，后者按 uid 查。**两者都存在是必要的**：SQL 里写的是名字，执行期用的是 uid，名字到 uid 的转换发生在解析或计划阶段。

**建 STB 的校验包含「标签列数」与「列类型合法性」。** `mndCheckCreateStbReq` 要拒绝「标签列超过上限」「类型不支持」「重名」等情况。**这些校验必须在建表时做完**，因为后续插入数据时不会再检查标签列类型 —— 插入只带值，类型从 schema 推导。

**子表是「首次写入时自动创建」的。** 标准流程是「建超级表 → 直接 INSERT 带标签的数据 → 系统自动建子表」。**这个「隐式创建」让用户不必显式建十万个子表**，代价是自动创建路径必须处理并发（两个线程同时用同一组标签建同一个子表）。

## 关键取舍

**源码事实：** `metaCreateTagIdxKey(suid, colId, 标签值, 类型, uid)` 构造明细索引 key；`STagIdxKey` / `SCtbIdxKey` / `SUidIdxVal` / `STbDbKey` 四种 key 服务四类查询；`metaAddTableTag` 里有 `if (IS_INVALID_TYPE(pTagColumn->type)) continue;  // never indexed`；`metaUpdateTableChildTableTagValue` 必须双写（删旧索引 + 插新索引）；`indexPut` / `indexSearch` / `idxTermSearch` 是通用索引接口；`idxSerialCacheKey` 做 key 序列化；`mndProcessCreateStbReq` / `mndCheckCreateStbReq` / `mndBuildStbTxnView` 是 mnode 侧建表路径。

**架构推论：**

- **「明细索引」而非「集合索引」是 100% 正确性优先的选择。** 若索引是「标签值 → 子表 id 集合」，更新某个子表的标签值就要「从旧集合删、往新集合加」，集合的并发更新容易丢更新。明细索引每条记录独立，删旧插新天然安全。**代价是索引条目数 = 子表数 × 标签列数**，十万子表 × 五个标签 = 五十万条 —— 空间是集合索引的数倍。
- **「不索引所有类型」是必要的显式放弃。** JSON、变长二进制这类无法做有序比较的类型，建了索引也没法前缀扫描。显式 `continue` 比「建了索引但查询时用不上」更诚实 —— 后者会让人误以为查询很快。
- **标签索引的元数据在 vnode 而建表事务在 mnode，这个分裂是分布式架构的必然。** mnode 管「有哪些超级表」的全局视图，vnode 管「本副本上有哪些子表」的局部视图。**代价是「mnode 说表已建好」与「vnode 上索引已就绪」之间有窗口**，客户端可能读到「表存在但查不到子表」的临时状态。
- **隐式创建子表把「并发建同名子表」的问题推到了运行时。** 若两个线程同时 `INSERT` 带相同标签的数据，两者都可能尝试 `metaCreateTagIdxKey`。**必须有幂等处理**（查一次再建，或建失败视为已存在），否则会重复索引条目。
- **key 序列化顺序必须与比较顺序一致，这是一条隐形契约。** `idxSerialCacheKey` 的实现若把「大端」写成「小端」，前缀扫描会静默漏掉结果。**这类 bug 极难发现**（查询结果少了几行，但不报错），只能靠测试覆盖。
- **两套索引实现（内存/磁盘）的取舍在于重启成本。** 十万子表的内存索引重建需要扫全部子表元数据，可能几十秒。**若重启频繁（如容器环境），磁盘索引更合适**；若追求查询延迟，内存索引胜出。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 是**统一的、事务化的元数据存储**：表定义、列定义、索引定义都在 catalog 页里，`catalog_create_table` 与数据插入共用同一个事务边界，**「表存在」与「表可写」在同一时刻生效**。TDengine 把这条路径拆成：mnode 的 `mndProcessCreateStbReq`（全局元数据）→ vnode 的 `metaAddTableTag`（局部索引）→ 子表在首次写入时隐式创建（运行时）→ 标签索引双写（每次改标签）。**同一个「这张子表存在吗」的问题，在主核里查 catalog 一次，在 TDengine 里要问 mnode（表定义）+ 问 vnode（子表元数据）+ 查标签索引（是否存在标签条目）三处**，且这三处的就绪时间不同。主核之所以简单，是因为它只有一份元数据；TDengine 之所以要拆分，是因为超级表可能横跨大量 vnode，把全部子表元数据集中在一处会成为单点瓶颈。

## 源码落点

- `source/dnode/mnode/impl/src/mndStb.c` —— mnode 侧超级表管理。`mndProcessCreateStbReq`（处理建表请求）、`mndCheckCreateStbReq`（校验）、`mndBuildStbTxnView`（编事务视图）。
- `source/dnode/vnode/src/meta/metaTable.c` —— vnode 侧标签与表元数据。`metaAddTableTag`（加标签并建索引，含「不支持类型跳过」的判断）、`metaCreateTagIdxKey`（构造索引 key）、`metaUpdateTableChildTableTagValue`（更新标签值并双写索引）。
- `source/dnode/vnode/src/inc/meta.h` —— key 结构定义。`STagIdxKey`（标签索引）、`SCtbIdxKey`（子表名索引）、`SUidIdxVal`（uid 映射）、`STbDbKey`（库归属）。
- `source/dnode/vnode/src/meta/metaQuery.c` —— 元数据查询。`metaGetTableEntryByName`（按名字查）、`metaReaderGetTableEntryByUid`（按 uid 查）、`metaOpenStbCursor`（遍历超级表全部子表）。
- `source/libs/index/src/index.c` —— 通用索引层。`indexPut`（写入，含 `idxSerialCacheKey`）、`indexSearch`（多条件查询）、`idxTermSearch`（单条目查询）、`idxSerialCacheKey`（key 序列化）。
- 下游消费者：`source/libs/planner/src/planOptimizer.c` 的 `scanPathOptimize`（用标签索引裁剪子表，见 c02 篇）。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine 数据模型：超级表与子表](https://docs.tdengine.com/basic-features/data-model/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)
- [标签索引与查询优化](https://docs.tdengine.com/tdengine-reference/sql-manual/data-query/)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 的超级表模型代表两种「元数据组织」方式。对照两者，给 agent 五条工程启示：

1. **先问「元数据是集中式还是分布式」。** 主核的 catalog 在一处，TDengine 的超级表定义在 mnode、子表元数据与标签索引在 vnode。**集中式简单但可能成为瓶颈，分布式可扩展但一致性问题多**。选了分布式，就必须接受「就绪时间不同步」这个事实。
2. **明细索引比集合索引更容易保证正确性。** 集合索引的「改值」要跨集合移动，明细索引只需删旧插新。**主核若要做标签/属性的二级索引，优先考虑明细式**（每条记录一个索引条目），除非空间压力极大。
3. **「不支持」要显式表达，不要静默降级。** `IS_INVALID_TYPE` 的 `continue` 配注释说明「永不索引」，比「建了索引但用不上」好得多。**主核的类型系统若某类型不支持索引，应在 `CREATE INDEX` 时直接报错**。
4. **key 序列化顺序必须与比较顺序一致。** 这是范围扫描类索引的隐形契约。主核若实现任何「按前缀扫描」的结构（B+ 树的范围扫、哈希的桶内排序），都要有测试覆盖「字节序与逻辑序一致」。
5. **隐式创建要幂等。** TDengine 的子表首次写入自动创建，必须有「已存在则复用」的逻辑。主核若支持「首次插入自动建分区/自动建表」，同样要处理并发竞态。
