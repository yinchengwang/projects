---
project: manticoresearch
page_type: overview
display_name: Manticore Search
repo: https://github.com/manticoresoftware/manticoresearch
license: GPL-3.0
language: C++
stars: 12097
stars_as_of: 2026-11-22
refs:
  - path: src/indexfiles.cpp
    symbols: [g_dIndexFilesExts, RemoveOutdatedFiles]
  - path: src/sphinx.cpp
    symbols: [CSphHitBuilder, DoclistEndEntry]
  - path: src/sphinxrt.h
    symbols: [RtSegment_t, RtWordReader_c]
  - path: src/sphinxpq.cpp
    symbols: [DoMatchDocuments, QueryGetRejects]
  - path: src/sphinxquery/sphinxquery.h
    symbols: [XQNode_t, sphOptimizeBoolean]
  - path: src/sphinxrt.cpp
    symbols: [MergeNChunks, ProgressiveOptimize]
  - path: src/replication/wsrep_cxx.h
    symbols: [GlobalTid_t, Writeset_i]
---
## 一句话职责

Manticore Search 是 Sphinx 搜索库的现代分支：一个把「倒排索引 + 实时写入 + 分布式复制」压进单个 C++ 进程的搜索引擎，同时提供 MySQL 协议（SphinxQL）与 HTTP JSON 两套接口。

## 机制是什么

**它不是「又一个 Elasticsearch」。** 从 2001 年的 Sphinx 到 2017 年分叉出的 Manticore，这套代码的骨架一直没变：**磁盘索引是一族同前缀文件，实时索引是「内存段 + 磁盘 chunk」两级结构，二者共用同一套 doclist 编码。** 理解它只需要抓住三条主线。

**第一条主线是「文件族 + 变长编码」。** 一张表落盘为 19 个同前缀文件（`g_dIndexFilesExts` 表驱动，`INDEX_FORMAT_VERSION = 74`），`.sph` 是 JSON 头、`.spi` 是词典、`.spd` 是文档列表、`.spp` 是命中位置、`.spe` 是跳表。doclist 的条目字节格式在源码里被逐字段写清（docid 增量 / 命中数 / 单命中内联 / 字段掩码 + hitlist 增量），注释给的实测是「每文档最少 4 字节、平均 4 到 6 字节」。**这套编码从 Sphinx 时代沿用至今，是这套系统最核心的资产。**

**第二条主线是「不可变段 + 事务累加器」。** `RtSegment_t` 把词、文档、命中、行、blob 拆成五块只增不改的紧凑向量，删除只改位图与原子计数；一次写入的全部内存态在 `RtAccum_t` 里，提交时排序一遍就生成新段，再由 binlog 兜住持久性。**段数超过 `MAX_SEGMENTS = 32` 就触发合并，合并出的 chunk 再与旧 chunk 按 optimize 策略归并。**

**第三条主线是「查询树 + 布尔重写 + 两套剪枝」。** 查询文本经 bison 解析成 `XQNode_t` 树（词节点或逻辑节点，15 种操作符），按字段与 zone 打上 `XQLimitSpec_t` 限制，再由 `sphOptimizeBoolean` 做十条规则的重写。执行期有两条剪枝路径：普通检索靠 skiplist 跳读 doclist，percolate 反向检索靠「词哈希表 + 布隆过滤器」在整段层面否掉不可能命中的查询。

**它还背着一个 Sphinx 时代的历史包袱：兼容性。** `searchdhttpcompat.cpp` 专门做 Elasticsearch API 兼容，`SearchdCommandV_e` 保留了一整套二进制命令版本号（`VER_COMMAND_SEARCH = 0x128`），`IndexFiles_c` 的每个扩展名都带最低版本号以读得懂老表。**「能让十年前的索引继续打开」是这套代码的一条隐性契约。**

**第四个可验证的横切事实是「同一件事在多处独立实现」。** doclist 的单命中内联在磁盘写入器（`CSphHitBuilder::DoclistEndEntry`）与 RT 段写入器（`CreateSegmentHits_T` 里的 `uEmbeddedHit`）各有一份；「跳过多少条采一个点」在 `.spe` 的 skiplist 与 RT 段的 `RtWordCheckpoint_t` 各有一套（前者默认 32，后者由 `iWordsCheckpoint` 传入，percolate 用 128）；「按字段限制」在 `XQLimitSpec_t` 的 `FieldMask_t` 与 doclist 的 `GetMask32()` 各有一份 32 位掩码。**读这套代码时要假定「同一个概念在不同层有不同的实现与不同的常量」，不能从一处推广到另一处。**

**第五个事实是「硬机制靠外挂、本仓做粘合」。** 持久性靠 binlog（`BINLOG_VERSION = 17`，只收一个 `FnWriteCommit` 回调）；复制靠 wsrep/Galera（甚至要文本级修补 `grastate.dat`）；二级索引靠外部库（`secondary/secondary.h` 不在本仓）；列式与向量侧靠 `mcl` 子模块（`.gitmodules` 里唯一的登记项）。**这解释了为什么本仓的胶水代码格外厚：它把四个外部依赖的能力缝成一个看起来统一的搜索引擎。**

## 怎么实现的

本文按 **5 个机制域、共 10 篇机制页** 组织：**A 索引格式与倒排（2 篇）**、**B 实时索引与反查（2 篇）**、**C 分词与解析（2 篇）**、**D 属性与索引维护（2 篇）**、**E 合并与分布式（2 篇）**。

**A 组讲「东西怎么写下去」。** 索引文件族那一篇讲 **19 种扩展名各自的最低版本门槛**（4 到 66 不等，`.spl` 与 `.settings` 故意不随迁）、`TryRename` 的「正序改 + 逆序回滚」、`INDEX_FORMAT_VERSION = 74` 的来源，以及 JSON 头为什么通篇用 `NamedValNonDefault`（默认值不落盘）。doclist 编码那一篇讲 **单命中内联**（位置直接塞进 doclist，省掉一次 hitlist 随机读）、`field_mask` 的 32 位上限、skiplist 采样点的三条差分技巧（第一条不写、减去已知下界、零增量合法），以及查询期 `RawReader_t` / `BlockReader_t` 两种读取策略与 2 的幂预读门。

**B 组讲「实时与反向」。** RT 段那一篇讲 `RtSegment_t` 五块分区（词/文档/命中只读，行/blob 带锁）、`m_uRows` 与 `m_tAliveRows` 的分离、`GetMergeFactor()` 只有 `return m_uRows;` 一行、`MAX_SEGMENTS=32` 与 `MAX_PROGRESSION_SEGMENT=8` 的四个退出点，以及 binlog 为什么只收一个 `FnWriteCommit` 回调。percolate 那一篇讲 `DoMatchDocuments` 的「段级剪枝 + 按查询起协程」、`bOnlyTerms` 这个正确性敏感的标志、三层判定（段级词表 → 段级布隆 → 行级），以及 `MatchingWork` 里显式的栈深检查。

**C 组讲「文本怎么变成词、语句怎么变成树」。** 分词那一篇讲 `ISphTokenizer` 的有状态游标协议、`ESphTokenizerClone` 的 9 种模式、`CSphLowercaser` 的分块稀疏表（`CHARS_COUNT = 0x30000`、`CHUNK_BITS = 8`）与五份缓存克隆，以及 `ApplyStemmers` 的三段顺序（词形 → 词干 → 词形）。查询树那一篇讲 `XQNode_t` 的双形态不变式、私有化词与子节点以保证哈希永不过期、`sphMarkCommonSubtrees` 的两遍重排，以及 SphinxQL（bison `%pure-parser`）与 HTTP（15 项端点表）两条入口如何在语句层汇合。

**D 组讲「列怎么定位、辅助索引怎么选」。** 属性那一篇讲 `SmallAttrLocator_t` 的 bit 偏移定位、`IsBitfield()` 这条「能不能直读」的判据、`CSphMatch` 的静态/动态两半、blob 池的行内布局（第 0 格是长度所以默认偏移为 1），以及 docstore 布局是 schema 的纯函数。二级索引那一篇讲 `RowidIterator_i` 的六动作协议、`SelectIterators` 的能力组合 × 代价枚举、交集算法里 `i = 0` 重置的必要性，以及两处 cutoff 限制。

**E 组讲「整理与协同」。** 合并那一篇讲 `MergeNChunks` 的「离线构建 + 串行发布」两段、`PublishMergedChunks` 的「逐个探询替换」、classic 与 progressive 两种选块策略的差异（两轮排序的动机），以及 `ActionSequence_c` 的逆序回滚。复制那一篇讲 `GlobalTid_t`（集群 UUID + 序号）、`ViewStatus_e` 三态、`Writeset_i` 的九个动作、五段式 SST 进度，以及「用序号表达能力缺口」的 `SetFilesSeqNo` / `ResetClusterFilesSeqNo`。

**盘点范围**：`.cache/repos/manticoresearch`（codeload tarball，无 `.git`）共 **4069 个文件**；其中 `.cpp/.h/.y/.l` 源码 **733 个文件、285200 行**，全部在 `src/` 之下。顶层单文件体量本身就是架构说明书：`searchd.cpp` 14795 行、`sphinx.cpp` 11643 行、`sphinxrt.cpp` 11211 行、`sphinxexpr.cpp` 9326 行、`searchnode.cpp` 5905 行、`sphinxpq.cpp` 3146 行。子目录分布：`src/std/`（142 文件 / 13260 行，自研容器与协程基座）、`src/replication/`（53 / 8446）、`src/daemon/`（24 / 8742）、`src/dict/`（28 / 5844）、`src/sphinxquery/`（22 / 5619）、`src/tokenizer/`（21 / 3906）、`src/auth/`（18 / 4472）、`src/indexing_sources/`（16 / 5487）。另有 `test/`（1972 文件 / 268859 行端到端用例）与 `manual/`（622 文件文档），都不是 C++ 实现，不入 refs。

- **v2 新增**：[`f01-rt-ram-disk-dual-layer.md`](f01-rt-ram-disk-dual-layer.md) —— RT 双层结构：RAM 段与磁盘 chunk 的 COW 发布与刷盘
- **v2 新增**：[`f02-disk-index-rotate.md`](f02-disk-index-rotate.md) —— plain 索引不可变：构建到 `.new`、动作序列回滚与指针原子替换
- **v2 新增**：[`f03-kill-list-deadrow-map.md`](f03-kill-list-deadrow-map.md) —— 死行位图：删除置位、查询跳读、合并排除的闭环
- **v2 新增**：[`f04-rt-segment-merge-worker.md`](f04-rt-segment-merge-worker.md) —— RT 合并 worker：信号驱动的单步推进、按词归并与安全关停

- **v2 新增**：[`f05-rt-disk-flush-recovery.md`](f05-rt-disk-flush-recovery.md) —— RT 刷盘：固定次序落盘、checkpoint 重建与版本校验

- **v2 新增**：[`f06-binlog-commit-replay.md`](f06-binlog-commit-replay.md) —— binlog 提交与回放：事务块、TID 幂等与错误忽略策略

- **v2 新增**：[`f07-uuid-docid-primary-key.md`](f07-uuid-docid-primary-key.md) —— UUID 主键解析：定长键压缩、租约分配与 RAM/磁盘双查找

- **v2 新增**：[`f08-rt-accum-write-buffer.md`](f08-rt-accum-write-buffer.md) —— RT 写入累加器：行/命中/kill 分缓冲收集、BindAccum 词典绑定与提交回滚分叉

- **v2 新增**：[`f09-settings-fnv-reconfigure.md`](f09-settings-fnv-reconfigure.md) —— 索引设置 FNV 校验：九项哈希判变、CreateReconfigure 比对与在线词典升级

- **v2 新增**：[`f10-disk-chunk-prealloc-load.md`](f10-disk-chunk-prealloc-load.md) —— 磁盘 chunk 预分配：启动加锁读 meta、逐段打开校验与 infix 重建，降低首查延迟

- **v2 新增**：[`f11-index-attach-detach.md`](f11-index-attach-detach.md) —— 索引 Attach：RenameEx 改名整族文件为零重写迁移，外部文件按哈希去重，Detach 内化为 PopDiskChunk

- **v2 新增**：[`f12-docstore-exprdocstore.md`](f12-docstore-exprdocstore.md) —— docstore 文档存取：块表二分按 RowID 定位、exprdocstore 求值时回取、stored 字段按需开启

- **v2 新增**：[`f13-global-idf-background-task.md`](f13-global-idf-background-task.md) —— 全局 IDF 后台任务：事件触发的串行刷新、mtime 判变重载与查询期统一打分

- **v2 新增**：[`f14-compress-space-reclaim.md`](f14-compress-space-reclaim.md) —— 索引压缩与空间回收：OptimizeTask_t 统一入口、死行判变与离线重写发布

- **v2 新增**：[`f15-tokenizer-morphology-chain.md`](f15-tokenizer-morphology-chain.md) —— 分词链：字段过滤→HTML 剥离→中文预处理→切词→词典词形归一的四级流水线

- **v2 新增**：[`f16-fuzz-expand-suggest.md`](f16-fuzz-expand-suggest.md) —— 模糊扩展与建议：检查点前缀/中缀遍历、OR 树构造与 suggest 的有界 k-buffer 收敛

- **v2 新增**：[`f17-zone-field-limit.md`](f17-zone-field-limit.md) —— zone 限定：查询节点 zone 列表、ranker span 命中判定与 ZONESPAN 约束

- **v2 新增**：[`f18-expr-parse-eval-two-stage.md`](f18-expr-parse-eval-two-stage.md) —— 表达式两段执行：flex/bison 建树、四遍优化折叠与逐命中 Eval

- **v2 新增**：[`f19-query-plan-ranker-binding.md`](f19-query-plan-ranker-binding.md) —— 查询计划与 ranker 绑定：XQNode_t 查询树、qword/ranker 分工与 BSON explain

## 关键取舍

**源码事实：** 十九项扩展名各自带最低版本号（`src/indexfiles.cpp` 的 `g_dIndexFilesExts`），`INDEX_FORMAT_VERSION = 74`（`src/sphinxint.h`），`MAX_SEGMENTS = 32` 与 `MAX_PROGRESSION_SEGMENT = 8`（`src/sphinxrt.cpp`），`DOCLIST_HINT_THRESH` 为 256、`HITLESS_DOC_FLAG` 为 `0x80000000`（`src/indexformat.h`），`CSphLowercaser` 的 `CHARS_COUNT = 0x30000`（`src/tokenizer/lowercaser.h`），`CSphIndexSettings::m_iSkiplistBlockSize {32}`（`src/indexsettings.h`），`PERCOLATE_BLOOM_WILD_COUNT = 32`（`src/sphinxrt.h`），`BINLOG_VERSION = 17`（`src/binlog.cpp`），`WRONG_SEQNO = -1`（`src/replication/wsrep_cxx.h`）。

**架构推论：**

**其一，「一套编码用二十年」。** doclist 的变长编码、skiplist 的采样规则、词典检查点的定长条目，从 Sphinx 时代就没有结构性改动，只靠版本号与「默认值不落盘」往上叠。**代价是这套格式里有大量为兼容而存在的特例**（`m_iSkiplistBlockSize` 在 v.56 前被强制成 128、`LoadStoredQueryV6` 这类历史加载器），**收益是任何存量索引都还能打开**。

**第二个取舍是「不可变段 + 位图删除」。** 删除是 O(1) 的，代价是「已删条目仍占空间」只能靠合并回收，而合并要重写整个 chunk。**这套权衡在「写多删少」下极优，在「写少删多」下会做大量无用功**——`CheckWeCanMerge` 的四个退出点是唯一的缓解。

**第三个取舍是「往前兼容优先于可观测」。** 这套代码里几乎没有统一的系统视图：预读是否有效只能看 `PrefetchGate_t` 的内部计数、合并为什么没做只能读日志、二级索引为什么没选上只能从 `IteratorDesc_t` 反推。**能力都在，但都需要读源码才知道在哪。**

**第四个取舍是「共识外包」。** 复制完全架在 wsrep/Galera 上，本仓只做 writeset 的编解码与 SST 传输，甚至要文本级修补 Galera 的 `grastate.dat`。**省掉一个分布式协议的复杂度，换来「集群行为的一部分语义只能去读外部文档」。**

**而有一处主核明显更强：**「状态、来源与路径都可查询」。主核（`engine/db/`，PostgreSQL 风格）用 `catalog/catalog.c` + `catalog_stats.c` 把表定义、索引状态、统计量收在一处，`query/exec_explain.c` 与 `query/exec_cost.c` 让「选了哪条路、代价多少」成为可输出的事实，`common/lockstat.c` 让锁等待可统计；Manticore 的对应信息散在 `.sph` 头、`ServedDesc_t`、`SstProgressStatus_t` 与日志里，**没有一个能回答「这张表现在几个 chunk、上次合并省了多少、这条查询为什么没走二级索引」的统一视图**。

## 源码落点

- **v2 新增**：[`f21-scroll-sorter-key-boundary.md`](f21-scroll-sorter-key-boundary.md) —— 滚动位置：从结果切片保存排序键，下一轮范围过滤与排序器复核
- **v2 新增**：[`f22-filter-tree-hashed-leaves.md`](f22-filter-tree-hashed-leaves.md) —— 过滤树：布尔节点递归创建，叶节点按属性和表达式类别选筛选器
- **v2 新增**：[`f23-shared-bulk-pool-publishing.md`](f23-shared-bulk-pool-publishing.md) —— 共享批量导入：按请求加入、槽位逐批写，提交方等待并附加不同块
- **v2 新增**：[`f24-aot-lemma-dictionary-boundary.md`](f24-aot-lemma-dictionary-boundary.md) —— AOT 词形库：资源加载、规则候选与索引包装器的多形式输出
- **v2 新增**：[`f25-knn-prefilter-iterator-choice.md`](f25-knn-prefilter-iterator-choice.md) —— 向量预过滤：逐行条件、图选择与后续距离窗口
- **v2 新增**：[`f26-task-dispatcher-templates.md`](f26-task-dispatcher-templates.md) —— 任务派发器：普通派发器单原子递减、轮转派发器按纤维切片，模板字符串决定并发与批次
- **v2 新增**：[`f27-gcm-nonce-replay-window.md`](f27-gcm-nonce-replay-window.md) —— 集群加密 nonce：方向位与编号共用一个字、启动号时间加随机、256 位滑动窗口防重放
- **v2 新增**：[`f28-grant-wildcard-perm-resolution.md`](f28-grant-wildcard-perm-resolution.md) —— 授权判定：精确/通配命中即返回、空目标 deny 只在无 allow 时生效、备份兜底与无限制档的 deny 优先
- **v2 新增**：[`f29-skiplist-cache-keyed-by-index-and-word.md`](f29-skiplist-cache-keyed-by-index-and-word.md) —— 跳表缓存：两段键的 CRC32 续算、按载荷字节计费、未启用用空指针表达、按索引谓词清除
- **v2 新增**：[`f30-bitmap-backend-dispatch-table.md`](f30-bitmap-backend-dispatch-table.md) —— 位图后端函数表：进程级选序、七个契约条款、模板只认八个原语、匿名命名空间防跨单元合并
- **v2 新增**：[`f31-fnv64-three-variants-and-base64-padding.md`](f31-fnv64-three-variants-and-base64-padding.md) —— FNV 的三种写法（基准对照、带长度、读到零）、uPrev 可接续、Base64 补位公式 (3 - n % 3) % 3
- **v2 新增**：[`f32-fastlog-destructor-emits-log.md`](f32-fastlog-destructor-emits-log.md) —— 两个靠析构输出日志的缓冲、头插法链表与 Print 的 Debug 级别、Swap 的 noexcept
- **v2 新增**：[`f33-string-set-and-warn-varargs.md`](f33-string-set-and-warn-varargs.md) —— StringSet 的私有继承与选择性 using、operator[] 被改成「查」、空串哈希硬编码；sphWarn 的 format 注解与三句输出、sphAssert 的平台条件
- **v2 新增**：[`f34-pseudo-sharding-threads-and-chunk-ctx.md`](f34-pseudo-sharding-threads-and-chunk-ctx.md) —— 线程按权重比例分配（封顶为一的跳过、封顶为负的另算一轮）；上下文合并：搬排序器、四种语义并元数据、借用与拥有两套
- **v2 新增**：[`f35-task-flush-binlog-and-malloc-trim.md`](f35-task-flush-binlog-and-malloc-trim.md) —— 两个自我重排的周期任务：StartRtBinlogFlushing/ScheduleFlushBinlogNext（NextFlushTimestamp、sphInterrupted）、ScheduleMallocTrim（固定周期常量、上次时间戳、无 malloc_trim 时空实现）
- **v2 新增**：[`f36-soundex-stem-in-place.md`](f36-soundex-stem-in-place.md) —— Soundex 词干 stem_soundex：只认纯小写、一表 26 项、码 0 与重复码跳过、补零到 4 位、原地改写
- **v2 新增**：[`f37-hyperloglog-dense-registers.md`](f37-hyperloglog-dense-registers.md) —— HyperLogLogDense_T：精度 14..18、桶数 1<<p、每桶 6 位；Add 取高位当桶、数前导零；Estimate 先线性计数再 HLL 修正
- **v2 新增**：[`f38-taskping-smart-ping.md`](f38-taskping-smart-ping.md) —— Manticore 的 HA 智能 ping：cookie 是时间戳、超时才发、回调自续
- **v2 新增**：[`f39-sphinxversion-product-banner.md`](f39-sphinxversion-product-banner.md) —— Manticore 的 sphinxversion：版本串、版权横幅与七个导出

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/indexfiles.cpp` | `g_dIndexFilesExts` | 19 项扩展名与各自最低版本 |
| `src/indexfiles.h` | `TryRename` | 整族改名 + 逆序回滚 |
| `src/indexformat.cpp` | `IndexWriteHeader` | JSON 头写出，默认值省略 |
| `src/sphinxint.h` | `INDEX_FORMAT_VERSION` | 74 |
| `src/sphinx.cpp` | `CSphHitBuilder` | doclist/hitlist/skiplist 写入 |
| `src/sphinx.cpp` | `DoclistEndEntry` | 单命中内联与掩码两形态 |
| `src/diskqword.h` | `RawReader_t` | mmap 裸指针解码策略 |
| `src/diskqword.h` | `PrefetchGate_t` | 2 的幂自适应预读门 |
| `src/sphinxrt.h` | `RtSegment_t` | 五块紧凑向量的内存段 |
| `src/sphinxrt.cpp` | `CreateSegmentHits` | 累加器一遍扫描成段 |
| `src/binlog.cpp` | `BinlogWriter_c` | 缓冲写 + CRC + 截断回滚 |
| `src/sphinxpq.cpp` | `DoMatchDocuments` | 段级剪枝 + 查询并行 |
| `src/sphinxpq.cpp` | `QueryGetRejects` | 查询 → 哈希词表 + 布隆 |
| `src/tokenizer/lowercaser.h` | `CSphLowercaser` | 分块稀疏折叠表 |
| `src/dict/template_dict_traits.cpp` | `ApplyStemmers` | 词形 → 词干 → 词形 |
| `src/sphinxquery/sphinxquery.h` | `XQNode_t` | 词/子节点双形态的查询树 |
| `src/sphinxquery/transformation.cpp` | `sphOptimizeBoolean` | 十条布尔重写规则入口 |
| `src/searchdhttp.cpp` | `HttpRequestParser_c` | HTTP 请求分字段 |
| `src/schema/locator_impl.h` | `sphGetRowAttr` | 三条路径的属性读取 |
| `src/secondaryindex.cpp` | `SelectIterators` | 能力 × 代价的选路搜索 |
| `src/sphinxrt.cpp` | `MergeNChunks` | 离线构建 + 串行发布 |
| `src/index_rotator.h` | `ActionSequence_c` | 顺序执行 + 逆序回滚 |
| `src/replication/wsrep_cxx.h` | `GlobalTid_t` | 集群 UUID + 序号 |
| `src/searchdreplication.cpp` | `WaitClusterCommit` | 按 last_committed 等提交 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册](https://manual.manticoresearch.com/)
- [Manticore 官方文档：安装与快速开始](https://manual.manticoresearch.com/Quick_start_guide)
- [Manticore 官方文档：SQL 与 HTTP 接口](https://manual.manticoresearch.com/Connecting_to_the_server/MySQL_protocol)
- [Sphinx 搜索引擎历史文档](https://www.sphinxsearch.com/docs/current.html)

## 与主核 / AI 的关系

Manticore 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）是两种搜索引擎工程哲学的对照：**Manticore 是「专用引擎把倒排做到极致」，主核是「通用内核把多种模态统一在页与事务之上」**。

**其一，存储单位。** Manticore 的索引是 19 个同前缀文件、按用途分文件；主核的 `storage/pager.c` 用统一页池管所有模态的内容，`index/btree.c` 管关系索引。**前者按用途切分，后者按页统一。**

**其二，写入路径。** Manticore 的 RT 段只增不改、删除靠位图、回收靠合并整块重写；主核的 `storage/heap.c` 允许原地更新，`txn/mvcc.c` 用 `xmin/xmax` 表达版本，`txn/vacuum.c` 回收。**前者是「追加 + 重写」，后者是「就地 + 整理」。**

**其三，持久性。** Manticore 的 binlog 记录「一个已生成段的整块字节」，`BINLOG_VERSION = 17`，恢复严格度由 `ReplayFlags_e` 参数化；主核的 `wal/wal.c` 是页级 redo，`wal/wal_group.c` 做组提交，`wal/recovery.c` 按 checkpoint + LSN 重放。**前者的日志接近数据本身大小，后者小得多但要求页可随机重放。**

**其四，复制。** Manticore 把共识外包给 wsrep，自己只做 writeset 编解码与五段式 SST；主核的 `repl_*.c` 按模态自持复制，`wal/wal.c` 提供底层记录。**前者薄接入，后者自持。**

**其五，可观测性。** 这是差距最大的一处。主核能回答「这次查询走了哪个索引、代价多少、读了几页、等锁多久」，因为 `query/exec_explain.c`、`query/exec_cost.c`、`common/lockstat.c` 把这些当一等公民；Manticore 的同等信息要靠 `SstProgressStatus_t`、`QueryStats_t`、`CompactionJobStats` 风格的五段耗时日志与 `IteratorDesc_t` 拼凑。**能力都在，缺的是统一的查询面。**

**对 agent 工程的 5 条启示：**

1. **为最高频形态留一条直通路径。** doclist 的单命中内联、percolate 的 `bOnlyTerms` 剪枝、RT 段的单命中内联——三处独立实现同一个直觉：**最常见的情形值得专用快代码**。
2. **不可变快照 + 小可变区。** 段只增不改、行/blob 带锁可改，这个分工让并发读几乎零成本；agent 的任务产物也该尽量不可变，只让必需的元数据可变。
3. **阈值决策要带原因的显式返回值。** `CheckWeCanMerge` 的四个退出点、`RtActionResult_e::TABLE_USABLE`、`SelectIterators` 的两处带文案的提前返回——**「没做」和「做失败」都必须能解释**。
4. **长任务离线构建、短临界区发布。** `MergeNChunks` 的两段式与 `PublishMergedChunks` 的逐个探询替换，是所有后台整理任务的范本。
5. **兼容性用「版本门槛 + 默认值省略」表达。** 19 个扩展名各带最低版本、JSON 头通篇 `NamedValNonDefault`——**向前兼容不需要重构格式，只需要两条纪律**。
