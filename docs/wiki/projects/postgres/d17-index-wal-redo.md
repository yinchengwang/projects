---
project: postgres
feature: index-wal-redo
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/nbtree/nbtxlog.c
    symbols: [btree_redo, btree_xlog_startup, btree_xlog_cleanup]
  - path: src/backend/access/hash/hash_xlog.c
    symbols: [hash_redo, hash_mask]
  - path: src/backend/access/spgist/spgxlog.c
    symbols: [spg_redo, spg_xlog_startup, spg_xlog_cleanup]
---

# 索引 WAL redo（合并篇）

<figure class="wiki-viz" data-viz="postgres-d17-index-wal-redo" data-kind="flow-chart" data-title="索引 WAL redo：B-tree、Hash 与 SP-GiST"></figure>

## 一句话职责


索引 WAL redo 按资源管理器与操作码重放已记录的页变更，使崩溃恢复及备库页面回到一致状态。

WAL redo 是按记录分派的确定性重放：`btree_redo`、`hash_redo`、`spg_redo` 等按 info 操作码调用各操作的处理函数，用 `XLogReadBufferForRedo` 取页并以页 LSN 判定是否需要应用，通过重建整页（B 树 split 的 `_bt_restore_page`）、写入 tuple、设置 opaque 与链接、更新 metapage 来恢复主库决定的物理状态，最后设置页 LSN 并标脏。

## 先讲个场景


前面的章节讲的是各种索引在「正常运行」时怎么改页：B 树插入/分裂、Hash 的桶链与位图、SP-GiST 的占位元组。但一台数据库会崩溃、掉电、或者主库把日志传给备库。这个时候需要的不是「重新执行一遍那些操作」，而是**照着日志把页变成主库曾经的样子** —— 也就是redo。
索引的 redo 有几个特点，理解它们之后看源码会容易得多。第一，**它只看 WAL 记录**：记录里写了哪一页、在该页的哪个位置写什么，或者哪两页要整页重建。它不会去读堆表、不会调用索引 opclass 的算法（对，连比较函数都不调），因此具有确定性。第二，**它检查页的 LSN**：如果这一页已经比这条记录新，说明这个改动早就应用过了，直接跳过 —— 这让重复的恢复与主备之间的重放都不会把页改坏。第三，**它按记录里固定的步骤重建结构**：比如分裂要先建两边的内容再改链接，SP-GiST 的移动要先放新目标再于旧位置放 redirect。
这一页讲三种索引的 redo：B-tree（`btree_redo`、`btree_xlog_split` 等）、Hash（`hash_redo`、`hash_xlog_add_ovfl_page` 等）、SP-GiST（`spg_redo` 与各 `spg_xlog_*`）。也会讲到 redo 里两个容易被忽视的细节：临时内存的 per-record 管理（opCtx），以及用于页面一致性比较的 mask 函数。

## 数据结构长什么样


### WAL 记录：资源管理器 + 操作码 + 块引用

每条索引的 WAL 记录都有三项标识：**资源管理器号**（`RM_BTREE`、`RM_HASH`、`RM_SPGIST`、`RM_GIN`、`RM_GIST` 等）、**info 操作码**（这一 AM 自己定义的、表示「这是插入/分裂/删除/加节点」的小整数），以及它涉及的**块引用**。块引用指向一个数据块，可以带「整页映像」「页上一段数据」「初始化标志」三类附加内容之一。对于会写多页的操作（例如分裂），一条记录把这几页的改动都带上，一次重放一起完成。

redo 函数里的具体「数据结构」其实是**目标索引页自己的结构**：B 树的 `BTPageOpaqueData` 与 high key、`BTMetaPageData` 里的根；Hash 的 `HashPageOpaqueData` 与 `HashMetaPageData`、bitmap 页中的位；SP-GiST 的 `SpGistInnerTuple` / `SpGistLeafTuple` / 特殊元组。redo 的工作就是按记录把这些结构从「旧状态」推到「记录所描述的末态」。

### 分派的形态

`btree_redo` / `hash_redo` / `spg_redo` 都是一个 switch：把 `info` 的低几位（去掉通用位 XLR_SPECIAL_REL_UPDATE 之类的）拿出来，分派到每个操作自己的处理函数。处理函数的签名统一：`(XLogReaderState *record)`，它从 `record` 里取块号与数据，读或建缓冲，动页，设置页 LSN，释放。B-tree 的处理函数里还有几个带额外参数的（`btree_xlog_insert` 带 `isleaf`、`ismeta`、`posting` 三个布尔标志，`btree_xlog_split` 带 `newitemonleft`，这些标志由 info 操作码里编码）。

### redo 用的辅助接口

`XLogReadBufferForRedo(record, blockno, &buf)`：取 record 的第几个块引用所指的页；它先比较该页的 LSN 与记录 LSN，若页已更新则返回 `BLK_DONE`（不用动），否则返回 `BLK_NEEDS_REDO` 并把缓冲置于可写状态。`XLogInitBufferForRedo(record, blockno)`：初始化一块新页（例如新建的右兄弟页或根页）。还有 `XLogRecGetBlockData` 取该块的数据段、`XLogRecGetBlockDataInline` 等。这些接口在 `xlogutils.c` 与 `xlogrecord.h` 里。### 记录里的三类块内容

索引 WAL 记录注册一个块时有三种典型的携带方式。第一种是**整页映像**：记录里带着这一页改完后的完整字节（当本次改动的量超过某阈值时，主库宁可存整页而不是增量），redo 直接把映像拷进目标页即可 —— 这种记录最强壮，也最费日志。第二种是**增量数据片段**：记录只带「这一项要放在这个偏移」之类的数据，redo 需要先把现有页读进来，再在它上面加这一项 —— B 树插入、Hash 插入都是这种。第三种是**初始化（页本不存在）**：块号指向的页刚刚被分配，记录只带页的类型/参数，redo 用该 AM 自己的初始化函数建页（建页头与 opaque），再补齐其余内容。同一个处理函数经常要同时处理后两种，于是开头往往是：先看这块有没有页映像、没有就初始化。

### 被重放的两类结构

redo 手里有两类数据结构。第一类是**记录解析出来的视图**：`XLogReaderState` 与它的块引用（块号、数据指针、长度、是否整页映像、初始化的页类型），以及 `xl_*` 系列的记录体（例如 B 树 split 记录的 `xl_btree_split`：它记着左页、右页、右页的右邻块号、新项放哪边；`xl_hash_add_ovfl_page` 记着新页、是否分位、metapage 的标志；`xl_spg_*` 汇总每种操作的入参与块号）。这些 `xl_*` 结构定义在各 AM 的 `*xlog.h` 头里，是「主库写 WAL 与备库读 WAL」双方共同遵守的格式。

第二类是**目标页自己的结构**（第一节已述）：B 树的 opaque 与 high key、Hash 的 opaque 与 bitmap、SP-GiST 的 inner/leaf/特殊元组。redo 的重建工作就是让页上的这些字节与 `xl_*` 描述的状态一致。值得注意的是这里没有「事务」或「快照」参与，也没有 opclass 函数调用：用到的只有页上的格式常量与拷贝/设置字段的代码。

### 内存结构与 mask 的接口

每个 AM 的 redo 在 startup 时建一个 `MemoryContext`（如 `btree_xlog_startup` 里创建的 `opCtx`），以及可能用到的静态数组 `replacetuples`、`replacetupdesc`（B 树 redo 重建页时用来「按记录里的项重新装页」的临时元组数组）。这些不是持久数据，但它们是处理函数能被反复调用的工作区。`*_mask(char *pagedata, BlockNumber blkno)` 的接口则很直白：拿到一页的字节副本与块号，把它认为「不可确定」的字段抹成常量（checksum、未用空间、允许不同步的 hint 位），然后返回给比较器。它只改副本，不动真页。

## 机制是什么



WAL record 描述索引操作及涉及的 block、数据片段或初始化标志。每个索引资源管理器的 redo dispatcher 按 info 操作码分派具体动作；页面从 WAL 的 block 引用读取或初始化，按记录内容重建、更新 tuple、opaque 状态及链接，最后设置 record end LSN 并标脏。`XLogReadBufferForRedo` 等接口负责依据页面 LSN 决定是否需要重做。

redo 重放的是主库已决定的物理变更，不重新运行 SQL、opclass 算法或索引选择策略。它不等于完整事务提交协议，也不负责生成原始 WAL。页面锁在恢复中通常可逐页获取而非复现主路径的跨页锁耦合；Hot Standby 需要保护读者时，特定记录仍会取 cleanup lock 或执行 recovery conflict 处理。

redo 的核心是「把一条已经提交到 WAL 的物理变更，原样应用到页上」。它有两层含义：一是**逐块、逐字段的确定性**——记录里已经写清楚哪一页、哪个偏移、什么字节，处理函数不自己做决策；二是**可重入**——同一记录被处理两次不会让页变成另一个样子，靠的是页 LSN 与记录 LSN 的比较。因此 redo 不必知道事务、不必知道 SQL、也不必知道操作原本为什么发生。

redo 的核心是「把一条已经提交到 WAL 的物理变更，原样应用到页上」。它有两层含义：一是**逐块、逐字段的确定性**——记录里已经写清楚哪一页、哪个偏移、什么字节，处理函数不自己做决策；二是**可重入**——同一记录被处理两次不会让页变成另一个样子，靠的是页 LSN 与记录 LSN 的比较。因此 redo 不必知道事务、不必知道 SQL、也不必知道操作原本为什么发生。

把 redo 理解成「记录驱动的页编辑」比较准确：每条处理函数说「从记录取几个块，对每块看看该不该改，按记录里的字节改动它，设 LSN，放掉」。真正有意思的复杂性不在这个骨架，而在每个操作的具体顺序与细节 —— 哪一页先、哪个字段先写 —— 这些细节由主库「原来怎么改的」决定，并且必须保证在任何一步中断后再重放仍然正确。

## 怎么实现的



1. 资源管理器先由 WAL 系统初始化记录解析态；B-tree `btree_redo`、Hash `hash_redo`、SP-GiST `spg_redo` 各自屏蔽通用 info bits，再 switch 到按操作类型划分的处理函数。
2. 处理函数解析主记录及 block data，调用 `XLogReadBufferForRedo` 或 `XLogInitBufferForRedo`。需要初始化页时依本 AM helper 建页头和 opaque；已有页只有在 redo 判断需要时才应用 delta，完整页映像恢复也可能还要补充未包含在映像里的 opaque 标志。
3. B-tree 按 insert/split/newroot 等记录恢复索引 tuple、兄弟链、高键和根元数据；插入父 downlink 时清除孩子页 incomplete-split 标记。`btree_xlog_split` 从 WAL 中分离左右页 tuple 数据重建页面。
4. Hash 按 record 重放 bucket/overflow 页、bitmap 和 metapage。split allocation 更新 bucket 元数据及进行中 flags；overflow add/squeeze 更新前后链接和 bitmap。Hot Standby 对需要的清理操作取得 bucket cleanup lock，避免扫描跨越结构变更。
5. SP-GiST `spg_redo` 分派 add leaf、move leafs、add node、pick split、vacuum 等操作。移动/分裂时 redo 先安装新目标 tuple，再把旧位置替换为有效 redirect，随后按记录更新 parent downlink，避免中间出现悬空链接。
6. 各页修改后设置 WAL end LSN 并标脏；B-tree 与 SP-GiST 对每条记录在专用操作 memory context 中分配临时对象，dispatch 结束后 reset，startup 创建 context，cleanup 删除。
7. B-tree `btree_mask`、Hash `hash_mask`、SP-GiST `spg_mask` 处理页面一致性测试前的非确定字段或未记录 hint，避免把合法差异当作 WAL redo 不一致。

从实现组织上看，每种 AM 的 redo 有几个固定部分：一个 `*_redo` 的 switch 按操作码分派；一组 `*_xlog_*` 处理函数，每个对应一种记录；若干初始化/校验辅助（页头、opaque、新页）；以及 `*_xlog_startup` / `*_xlog_cleanup` 管理 per-record 的临时内存（opCtx）与 `*_mask` 供一致性比较。

一个容易被忽略但很重要的点是「记录里数据的粒度」：有的记录带着「整页映像」（当页面的改动超过阈值，比如整页被重写，WAL 可以直接存整页，redo 直接拷贝即可）；有的只带「要插入的那一项」等增量（数据走独立的 `XLogRegisterBufData`，redo 用 `XLogRecGetBlockData` 取到）。处理函数对这两种方式都要支持，所以常见写法是先取页、再看有没有块数据。

从实现组织上看，每种 AM 的 redo 有几个固定部分：一个 `*_redo` 的 switch 按操作码分派；一组 `*_xlog_*` 处理函数，每个对应一种记录；若干初始化/校验辅助（页头、opaque、新页）；以及 `*_xlog_startup` / `*_xlog_cleanup` 管理 per-record 的临时内存（opCtx）与 `*_mask` 供一致性比较。

一个容易被忽略但很重要的点是「记录里数据的粒度」：有的记录带着「整页映像」（当页面的改动超过阈值，比如整页被重写，WAL 可以直接存整页，redo 直接拷贝即可）；有的只带「要插入的那一项」等增量（数据走独立的 `XLogRegisterBufData`，redo 用 `XLogRecGetBlockData` 取到）。处理函数对这两种方式都要支持，所以常见写法是先取页、再看有没有块数据。

再补一点关于「记录与执行的对账」：主库在写一条 WAL 之前会把要改的页的改动登记到记录里，然后把页真正改好并设置 LSN。因此一条记录重放后的页应当与主库当时的页一致 —— 这正是 WAL 一致性检查在做的事（`wal_consistency_checking`：对一个测试库的每个资源管理器，把页的原始副本保存、重新执行 redo、再与真实页按 mask 比较）。若某个 redo 处理函数写得不对，这个检查会在测试中报出「WAL redo 不一致」。

另外，redo 中也有「与数据无关」的页改动被跳过：例如页上的 hint 位（B 树的 `LP_DEAD`）允许由扫描在恢复后根据需要再设，所以 mask 忽略它们；反之，元组的删除标记（`LP_UNUSED`）却是结构性的，必须被重放。

## 一次操作里数据怎么变


### B-tree：一条 split 记录的重放

WAL 里 split 记录保存了「左页与右页各自的 tuple 数据」（`btree_xlog_split` 用 `XLogRecGetBlockData` 分别取到）。重放时：先 `XLogReadBufferForRedo` 拿左页，用 `_bt_restore_page` 按数据重建左页的项（清掉旧内容，再逐项 `PageAddItem`），设置它的 high key、opaque 的 `btpo_next`（指向右页）与 `btpo_prev`；再把右页（记录里的块）初始化为新页，重建它的项；右页的 `btpo_prev` 指向左页、`btpo_next` 继承左页原来的右邻（记录里带了），如果右邻存在则把右邻的 `btpo_prev` 改成右页。若 `newitemonleft` 为真，再把新项插进左页的正确偏移。最后设置各页 LSN、标脏。

其它 B-tree 记录：`btree_xlog_insert` 把一项插入指定页（若必要写 high key，把左页的 `pd_lsn` 等更新）；`btree_xlog_newroot` 建新的根页（分配/初始化页），设 metapage 的 `btm_root`/`btm_level`；`btree_xlog_vacuum` 把页上的项标为 `LP_DEAD`（用 `ItemIdSetDead`）；`btree_xlog_delete` 把指定项标为 `LP_UNUSED`（`btree_xlog_unlink_page` 维护删除页时的左右链接并更新父页）；`btree_xlog_dedup` 按记录把一页的多个项合并成 posting tuple（记录里存的是新旧项数组）。这些记录的共同点：**按 WAL 里已经算好的结果写入**，不重算切分点或比较。

### Hash：一条 add_ovfl_page 的重放

`hash_xlog_add_ovfl_page`：记录里带着主桶页、新溢出页、bitmap 页、metapage 这几块。redo 先读旧尾页（记录里的 `primary`）与 metapage，确认该加的位，然后：初始化新溢出页（按传进来的 `page` 数据或零填），把旧尾页的 `hasho_nextblkno` 指向新页，把新页的 `hasho_prevblkno` 设为旧尾页，在 bitmap 页里把对应位置 1，更新 metapage 的 `hashm_spares`，设置各页 LSN。一步不落地按记录做 —— 不重算「该分到哪个位」。`hash_xlog_split_allocate_page` 类似：建新桶的主页、设它的 `hasho_bucket` 与标志、旧桶页设「正在拆分」状态，以及 metapage 的 `hashm_maxbucket`/`hashm_highmask`/`hashm_lowmask`。`hash_xlog_squeeze_page` 处理的是「把一个桶页的内容并到前一页并释放它」的复杂情况：更新前后链接、搬内容、清 bitmap 的位。

对于Hot Standby（备库有读者），Hash redo 里有些操作需要拿 bucket 的 cleanup lock（让正在扫描该桶的读者退出），以免恢复过程中的结构变化让读者读到不一致的链；有些还需要在必要时触发恢复冲突（cancel 备库查询）。

### SP-GiST：先新目标，再 redirect，再父链接

SP-GiST 的几种记录对应它那些元组操作：`xloginsert`（写一个叶元组）、`xlogmoveleafs`（把一批叶元组移到别处）、`xlogaddnode`（在 inner tuple 上加 node，可能把旧 tuple 变 redirect）、`xlogsplit`（把一个 node 分裂成一层新的内部分区）、`xlogpickSplit`（picksplit 结果：新的内层 tuple 与子链）、`xlogvacuum`（清理与占位）、`xlogredirection`（写重定向）、`xlogupdateNodeLink`（改父项 downlink）。它们的重放顺序与主库写顺序一致，关键的顺序是：**先把新目标（新的叶链/新的 inner tuple）装到页上，再把旧位置替换为 redirect（`xlogredirection` 记录的元组），然后更新 parent downlink**。这样即使恢复在中间某一步后再次崩溃、再重放，也不会有父项指向尚未准备好的目标。

### 临时内存：per-record 的 opCtx

B-tree 与 SP-GiST 在 redo 每条记录时需要一些临时对象（比如解析出来的 tuple 数组、重建页用的临时缓冲）。它们在 `btree_xlog_startup`/`spg_xlog_startup` 里为新恢复进程创建 `opCtx` 内存上下文，每条记录开始时记住它、结束时 `MemoryContextReset(opCtx)`；恢复结束的 `*_xlog_cleanup` 删除它。这样内存占用与记录数无关，而不是在恢复日志时一直累积。

### mask：一致性比较时要忽略的字段

`btree_mask(page, blkno)`、`hash_mask`、`spg_mask` 供 WAL 一致性检查（`wal_consistency_checking` 之类）使用：检查会把「主库的页」与「从日志重放出来的页」逐字节比较，但页里有若干字段本质上是不可确定的 —— 例如页头的 checksum、LSN 之外的某些 hint 位（`LP_DEAD` 可以被扫描抢先标记？这类设置主库与备库未必同步）、未使用空间里的残留字节。mask 函数把这些字节抹成常量后比较，避免把合法差异报成错误；但真正的数据差异（tuple 内容、链接号、opaque 标志）不会被抹掉。

## 边界与常见误解


- 以为 redo 会重新执行 SQL 或者重新调用索引的比较/哈希函数：不会。它只按 WAL 里的物理数据写入，不进行任何需要读表或用户函数的工作。
- 以为 redo 会「推算」分裂点或「重新分组」：不会。分裂记录保存了两页各自的内容；redo 只按数据重建。
- 以为 redo 会重演主库的完整加锁顺序：不会。恢复是单线程（或按页的分工），通常只需逐页拿锁；只有备库有读者时才需 cleanup lock 或恢复冲突。
- 以为一条记录只改一页：有些记录（split、add_ovfl_page、newroot、unlink_page）同时改多页，一条记录里带着所有相关块。
- 以为 redo 对已经应用的记录会再次改页：不会，它比较页 LSN；页已比记录新就跳过。这让重放是幂等的。
- 以为 redo 可以随便改页而不更新 LSN：不行，每个动过的页都必须设成记录的 end LSN，否则下次重放会再改一遍。
- 以为 mask 能掩盖任何差异：不能。mask 只抹掉 checksum、未用空间与允许不同步的 hint 位等非确定性字段；真正的数据不同会报错。
- 以为 SP-GiST 的 redo 顺序无所谓：有所谓 —— 先装新目标、再 redirect、再父链接，否则恢复中断时可能留下悬空链接。
- 以为把关掉 WAL（`wal_level` 调低、索引记 WAL 的优化）不会影响 redo：关掉索引 WAL 让这些页的改动不被重放，崩溃后索引会损坏，需要重建（这也是「CREATE INDEX 不记 WAL」这件事的含义，但那属于另一个机制）。
- 以为 redo 会调用 `_bt_restore_page` 之外的分裂逻辑：它用的就是「恢复页」那条专门的路径，与正常运行时的 `_bt_split` 不是同一个函数。

## 关键取舍


- 源码事实：B-tree 与 SP-GiST 各用按操作生命周期管理的 `opCtx`，redo 完成后 reset；相较将临时对象散落在长期 context，可避免恢复过程按 WAL 记录数累积内存，代价是初始化/清理路径必须正确配对。
- 源码事实：SP-GiST redo 在 move/split 时先写新目标再写 redirect，Hash 和 B-tree 也按各自 WAL 操作顺序修复多页关系。redo 顺序保证崩溃恢复可重放；若只记录最终页而不记录操作顺序，partial-page replay 可能留下指向未准备目标的链接。
- 源码事实：恢复期间通常不重现 primary 上多页锁耦合；但 Hash 在 Hot Standby 针对会改变扫描内容的记录仍取 cleanup lock，B-tree 在 vacuum redo 对待删除页取得 cleanup lock。完全省略读者协调会让备库扫描重复或漏读，而每种记录都复刻 primary 全锁序会增加恢复开销且无并发写者收益。
- 源码事实：页 mask 会忽略 checksum/LSN、未使用空间及允许未 WAL 化的 hint 字段；否则一致性检查会把合法的非决定性差异误报为 redo 错误。mask 不能掩盖 tuple 与结构链接等实质数据差异。

- **记录物理变更而非逻辑操作**：redo 确定、不依赖运行期状态（不读表、不调 opclass）；代价是 WAL 记录更大，且主库必须把算好的结果完整写进去。
- **页 LSN 判定是否已应用**：允许幂等重放、对已完成的操作跳过；代价是每条记录都要访问页的 LSN，且 LSN 必须正确设置。
- **一条记录覆盖多页**：多页修改在崩溃后一起完成，不会出现半截（例如位图置了位但链没连上）；代价是 redo 处理函数要按正确的顺序恢复这几页。
- **恢复时不必复刻主库锁序**：恢复只有它自己在写，省掉复杂的跨页锁；代价是 Hot Standby 有读者时要有额外保护（cleanup lock、恢复冲突）。
- **per-record 的 opCtx**：内存开销与日志长度无关；代价是 startup/cleanup 的配对要正确，否则内存上下文泄漏。
- **mask 用于一致性检查**：能在开发/测试时发现 redo 错误，而不被 checksum、未用空间等合法差异干扰；代价是 mask 要逐 AM 正确维护，漏掩或错掩都会误报或漏报。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/nbtree/nbtxlog.c` | `btree_redo` | 解析 B-tree WAL info 并分派具体页面重做操作 |
| `src/backend/access/nbtree/nbtxlog.c` | `btree_xlog_startup` | 创建 B-tree redo 临时内存 context |
| `src/backend/access/nbtree/nbtxlog.c` | `btree_xlog_cleanup` | 删除 B-tree redo context 并清空全局指针 |
| `src/backend/access/hash/hash_xlog.c` | `hash_redo` | 分派 Hash 初始化、插入、分裂、清理等 WAL 操作 |
| `src/backend/access/hash/hash_xlog.c` | `hash_mask` | 一致性检查前屏蔽合法变化的 hint、空闲区和 line pointer 标志 |
| `src/backend/access/spgist/spgxlog.c` | `spg_redo` | 分派 SP-GiST tuple、split、vacuum 等记录重放 |
| `src/backend/access/spgist/spgxlog.c` | `spg_xlog_startup` | 创建 SP-GiST redo 临时内存 context |
| `src/backend/access/spgist/spgxlog.c` | `spg_xlog_cleanup` | 释放 SP-GiST redo context |

- `src/backend/access/nbtree/nbtxlog.c`：`btree_redo`、`btree_xlog_insert`、`btree_xlog_split`、`btree_xlog_newroot`、`btree_xlog_vacuum`、`btree_xlog_delete`、`btree_xlog_unlink_page`、`btree_xlog_dedup`、`btree_xlog_startup`、`btree_xlog_cleanup`、`btree_mask`。
- `src/backend/access/hash/hash_xlog.c`：`hash_redo`、`hash_xlog_init_meta_page`、`hash_xlog_init_bitmap_page`、`hash_xlog_insert`、`hash_xlog_add_ovfl_page`、`hash_xlog_split_allocate_page`、`hash_xlog_split_page`、`hash_xlog_split_complete`、`hash_xlog_move_page_contents`、`hash_xlog_squeeze_page`、`hash_xlog_vacuum_one_page`、`hash_mask`。
- `src/backend/access/spgist/spgxlog.c`：`spg_redo`、`spg_xlog_startup`、`spg_xlog_cleanup`、`spg_mask` 以及各 `spg_xlog_*`。
- `src/backend/access/transam/xlogutils.c` 与 `src/include/access/xlogrecord.h`：`XLogReadBufferForRedo`、`XLogInitBufferForRedo`、`XLogRecGetBlockData` 等。
- `src/include/access/nbtxlog.h`、`hash_xlog.h`、`spgxlog.h`：各 AM 的 `xl_*` 记录结构定义。

- `src/backend/access/nbtree/nbtxlog.c`：`btree_redo`、`btree_xlog_insert`、`btree_xlog_split`、`btree_xlog_newroot`、`btree_xlog_vacuum`、`btree_xlog_delete`、`btree_xlog_unlink_page`、`btree_xlog_dedup`、`btree_xlog_startup`、`btree_xlog_cleanup`、`btree_mask`。
- `src/backend/access/hash/hash_xlog.c`：`hash_redo`、`hash_xlog_init_meta_page`、`hash_xlog_init_bitmap_page`、`hash_xlog_insert`、`hash_xlog_add_ovfl_page`、`hash_xlog_split_allocate_page`、`hash_xlog_split_page`、`hash_xlog_split_complete`、`hash_xlog_move_page_contents`、`hash_xlog_squeeze_page`、`hash_xlog_vacuum_one_page`、`hash_mask`。
- `src/backend/access/spgist/spgxlog.c`：`spg_redo`、`spg_xlog_startup`、`spg_xlog_cleanup`、`spg_mask` 与各 `spg_xlog_*` 处理函数。
- `src/backend/access/transam/xlogutils.c` 与 `src/include/access/xlogrecord.h`：`XLogReadBufferForRedo`、`XLogInitBufferForRedo`、`XLogRecGetBlockData` 等接口。
- `src/include/access/nbtxlog.h`、`hash_xlog.h`、`spgxlog.h`：各 AM 的 `xl_*` 记录结构。

## 参考


- [PostgreSQL 文档：可靠性与 WAL](https://www.postgresql.org/docs/current/wal-reliability.html) —— 说明 WAL 与崩溃恢复的关系。
- [PostgreSQL 官方源码：B-tree redo](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtxlog.c) —— 支撑 B-tree record 分派与页面恢复流程。
- [PostgreSQL 官方源码：Hash redo](https://github.com/postgres/postgres/blob/master/src/backend/access/hash/hash_xlog.c) —— 支撑 Hash 多页操作重放及页面 mask。
- [PostgreSQL 官方源码：SP-GiST redo](https://github.com/postgres/postgres/blob/master/src/backend/access/spgist/spgxlog.c) —— 支撑 redirect 顺序、页面重建和 context 生命周期。

- [PostgreSQL 官方文档：预写日志（WAL）](https://www.postgresql.org/docs/current/wal.html)
- [PostgreSQL 源码：nbtxlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtxlog.c)
- [PostgreSQL 源码：hash_xlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/hash/hash_xlog.c)
- [PostgreSQL 源码：spgxlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/spgist/spgxlog.c)

## 与主核 / AI 的关系


主核 WAL redo 可参考“记录类型分派、页面 LSN 幂等判断、操作顺序恢复和非决定性字段屏蔽”的通用骨架；B-tree/Hash/SP-GiST 的页语义与恢复细节必须分别实现，不能跨 AM 混用。

redo 是「先写日志再做改动」这条规则的兑现方式：主库在页上做的每个结构改动，都必须在日志里有确定的描述，且重放它不需要任何外部上下文。这里的几个设计值得在其他系统里对照：按页 LSN 判定是否已应用（幂等）、把多页修改放进同一条记录（原子）、用「先新后旧再改链接」的恢复顺序避免悬空引用、以及用 mask 做基于比较的一致性验证。

