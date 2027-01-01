---
project: postgres
feature: heap-rewrite
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/heap/rewriteheap.c
    symbols: [begin_heap_rewrite, rewrite_heap_tuple, end_heap_rewrite]
---

# Heap 重写

<figure class="wiki-viz" data-viz="postgres-c05-heap-rewrite" data-kind="flow-chart" data-title="堆表重写：搬运行、冻结并修复版本链地址"></figure>

## 一句话职责


Heap 重写把源堆中仍需保留的 tuple 重新写入目标堆，并在新 TID 变化时维护旧更新链到新位置的对应关系。

它是一套把旧堆表的行按调用者给的顺序写入新堆表的写入器：`begin_heap_rewrite` 建立状态与哈希，`rewrite_heap_tuple` 搬运并冻结单行、修好版本链的 `ctid`，`end_heap_rewrite` 写出剩余行并清理。

## 先讲个场景

有些维护操作需要把整张表重新写一遍，换一个新的物理文件：比如按某个列重新排序一遍（CLUSTER），删掉大量死行后想把空间还回去（VACUUM FULL），或者改一列的存储类型。这些操作的共同做法是：新建一张空表的关系文件，扫描旧表，把需要保留的行一个个写入新文件，写完之后用它替换旧文件。
听上去像一次「复制」，但直接复制会出问题。第一，行头里的插入与删除事务号、事务状态位是可见性判断的依据，一旦丢失或改动，同样的查询在两个版本的表上可能看到不同的行。第二，页上的每一行有一个物理地址（块号与偏移，即 TID），行与行的关系——尤其是同一行被反复更新形成的版本链，它的后继位置用行头的 `ctid` 记着——都依赖这些地址；行被搬到新文件后地址全变了，链就断了。第三，新表还没有任何数据的写入，我们希望它写得快：顺序写页，别像普通插入那样逐页加锁、走共享缓冲池。
`rewriteheap.c` 解决的就是这三件事里的第二、第三件与第一件的一部分：它提供一个「重写写入器」，调用者把决定保留的行按任意顺序交给它，它负责把行头的事务字段原样带过去、按截断点顺便冻结、处理版本链的地址翻译，并把目标页按顺序批量写出。它不决定哪些行该保留、不决定行的顺序、不持有表锁、也不重建索引 —— 这些都是调用者的事。这一页讲这个写入器的状态结构、两张用于链翻译的哈希表、写入与冻结的步骤、顺序问题的两种配对与回溯循环，以及结束时的安全回退。

## 数据结构长什么样


### `RewriteStateData`

源关系 `rs_old_rel` 与目标关系 `rs_new_rel`；批量写入目标页的 `rs_bulkstate`、正在拼的那一页 `rs_buffer` 与它的块号 `rs_blockno`；调用者给的截断点：`rs_oldest_xmin`（用来判断可见性的最老事务）、`rs_freeze_xid` 与 `rs_cutoff_multi`（冻结门槛）；逻辑重写相关：`rs_logical_rewrite` 是否开启、`rs_logical_xmin`、开始时的重写位置 `rs_begin_lsn`、映射文件列表 `rs_logical_mappings` 与计数；一个独立的内存上下文 `rs_cxt`（哈希表、条目、暂存的元组副本全部在这里分配，结束时整个上下文删掉即可）；以及两张核心哈希表 `rs_unresolved_tups` 与 `rs_old_new_tid_map`。

### 哈希键与条目

键 `TidHashKey` 是两个字段：`TransactionId xmin` 与 `ItemPointerData tid`。注释特别提醒：键结构体里可能有填充字节，必须整个清零后再填，否则哈希会算错。为什么要两样都用 —— 同一个 TID 可能先后被不同的行占用，只比 TID 会把已经死掉的行与现在的行误认。`UnresolvedTupData`（等待中的前驱）：键是它期待的「后继的 xmin 与旧位置」，外加 `old_tid`（它自己原来的 TID）与 `tuple`（一份拷贝）。`OldToNewMappingData`（已搬好的后继）：键是它自己的「xmin 与旧位置」，外加 `new_tid`（它在新表里的位置）。

### 逻辑重写的映射

若需要支持逻辑解码，重写还要记录「某个事务可能看到旧位置的行，它在读旧表时的映射应该指向新位置」。`RewriteMappingFile` 按事务号组织：每个待处理事务一个虚拟文件描述符 `vfd`、已写到的偏移 `off`、一个在内存中的映射链表 `mappings` 与路径（报错用）。这些映射最终写到磁盘上的重写映射文件，供逻辑解码在重放时换算 TID。这一块只在 `rs_logical_rewrite` 为真时启用，不在本页重点。

### 批量写入

`BulkWriteState` 与 `BulkWriteBuffer` 来自 `smgr` 的批量写接口：后者是一块在内存中的页，填满之后交给前者按块号顺序写出。`rs_blockno` 是下一页要写的块号。这样目标页从不经过共享缓冲池，因此不会有驱逐、不会有其他进程看到未完成的重写内容，也省去了锁。

### 三张表的分工与关系

`rs_unresolved_tups` 与 `rs_old_new_tid_map` 的键结构相同（都是 `TidHashKey`），但存的不是同一方向的信息。前者存一个**已经到达但还不能写**的前驱行（连同它的旧 TID 与一份完整拷贝），它等的后继的 `(xmin, 旧位置)` 就是键；后者存一个**已经写好**的后继行的新位置，它自己的 `(xmin, 旧位置)` 是键。所以拿到一个前驱行去查后者，查到就意味着「你的后继已经搬好了」；写完一个后继行去查前者，查到就意味着「有人在等你，现在位置知道了」。两者互为补充，覆盖了两种到达顺序。

第三张表 `rs_logical_mappings` 与链翻译无关，只服务于逻辑解码，它按事务号把映射写到若干文件里，内存中保留每个事务已经写了多少、还剩哪些条目，到一定数量就落盘。三张表都分配在 `rs_cxt` 里，所以结尾一次 `MemoryContextDelete` 就把它们连同副本元组一起回收，不必逐个释放。

## 机制是什么



`begin_heap_rewrite` 建立 `RewriteState`，将源/目标关系、冻结 cutoff、目标块位置、批量写状态和 update-chain 映射表放在独立 memory context 中。上层按扫描结果逐个提交存活或 recently-dead tuple；`rewrite_heap_tuple` 复制事务字段，按冻结 cutoff 冻结可冻结版本，再写入新 heap。映射用于修复仍需保留的更新链 `t_ctid`，因为重写后原 tuple 的物理位置已改变。

这是重写数据面的机制，不负责决定 CLUSTER 排序键、VACUUM FULL 的命令语义、表锁获取或索引重建策略；调用方负责扫描源数据、判断 dead tuple 并传入正确 cutoff。重写结束会写出目标缓冲页、冲刷 bulk writer 并清理状态。这里讲的是 heap rewrite 及新旧映射，不讲普通 tuple 插入布局或 TOAST 的独立压缩规则。

可以把它看成一道「带地址翻译的批量复制」：输入是旧表的行序列与它们原来的物理地址，输出是写到新表里的行序列以及「旧地址 → 新地址」的字典。难点全在这个字典的**建立顺序不可控**：版本链的前驱与后继谁先被扫到，取决于调用者的扫描方式（CLUSTER 按排序键，完全无关物理顺序），所以它必须能处理「后继已到、前驱未到」与「前驱已到、后继未到」两种顺序。

另一件它做的事是「趁重写顺手把能冻的都冻了」。冻结的判断需要截断点，而重写时调用者本来就提供了截断点，于是把 `heap_freeze_tuple` 嵌入到复制过程里没有额外代价。

可以把它看成一道「带地址翻译的批量复制」：输入是旧表的行序列与它们原来的物理地址，输出是写到新表里的行序列以及「旧地址 → 新地址」的字典。难点全在这个字典的**建立顺序不可控**：版本链的前驱与后继谁先被扫到，取决于调用者的扫描方式（CLUSTER 按排序键，完全无关物理顺序），所以它必须能处理「后继已到、前驱未到」与「前驱已到、后继未到」两种顺序。

另一件它做的事是「趁重写顺手把能冻的都冻了」。冻结的判断需要截断点，而重写时调用者本来就提供了截断点，于是把 `heap_freeze_tuple` 嵌入到复制过程里没有额外代价。

## 怎么实现的



1. `begin_heap_rewrite` 在子 `MemoryContext` 中分配 `RewriteStateData`，记录 `rs_old_rel`、`rs_new_rel`、`rs_oldest_xmin`、`rs_freeze_xid`、`rs_cutoff_multi`、目标起始块和 bulk write 状态；建立 `rs_unresolved_tups` 与 `rs_old_new_tid_map` 两张 hash 表处理可能乱序遇到的更新链。
2. `rewrite_heap_tuple` 将源 tuple 的事务字段拷至临时目标 tuple，清理不应原样继承的状态位并调用 `heap_freeze_tuple`；先把新 tuple 的 `t_ctid` 设为无效，表示写入时默认自指，若能解析更新后继再改为后继的新位置。
3. 对指向另一个仍可能存活版本的 tuple，按 `(update xid, old ctid)` 查映射。若后继已写入，直接设置新 `t_ctid` 并删除映射；若后继尚未出现，则把旧 TID 与 tuple 副本放进 unresolved 表，暂缓写入。
4. 写出一个后继版本后得到新 TID。若其旧版本还不是可立即丢弃的 dead tuple，就查 unresolved 表并回溯写出等待中的前驱、修复其新 `t_ctid`；否则记录“前驱 old TID → 后继 new TID”以待后续前驱出现。该处理通过循环逐步解析连续链。
5. `raw_heap_insert` 负责把 tuple 写入目标 heap 的页缓冲并更新新 TID；若数据仍含外部 TOAST 引用或过大，先经 toaster 为新关系处理。页面由 `smgr_bulk` 批量写出，减少逐页普通写入开销。
6. `end_heap_rewrite` 将仍 unresolved 的 tuple 作为安全回退写出并清除其无效 `t_ctid`，随后写最后一页、结束 bulk writer、结束 logical rewrite 映射记录，并删除整个 rewrite memory context，统一释放状态与映射。

关于逻辑重写映射的用途再补一句：逻辑解码在重放历史时会遇到「某个事务读/写了某个 TID」，而重写会让同一个逻辑行换了物理位置；映射文件记录某事务视角下旧地址对应新地址，解码时查阅它。它不是逻辑重写本页主题的核心，但它解释了 `RewriteStateData` 中那几个 `rs_logical_*` 字段的来历。

另外关于性能观察：整表重写往往伴随大量数据，普通插入的每一步都要拿共享缓冲的页锁、可能要为找空闲页去查空闲空间映射；这里目标关系在写入期间无人可见，页是顺序生成的，所以完全可以绕开这些路径，由批量写入器按顺序写出并一次请求底层做较大的写。代价是这条路径不能与正常的并发访问共存 —— 这正是调用者必须先拿适当的表锁的原因。

关于逻辑重写映射的用途再补一句：逻辑解码在重放历史时会遇到「某个事务读/写了某个 TID」，而重写会让同一个逻辑行换了物理位置；映射文件记录某事务视角下旧地址对应新地址，解码时查阅它。它不是逻辑重写本页主题的核心，但它解释了 `RewriteStateData` 中那几个 `rs_logical_*` 字段的来历。

另外关于性能观察：整表重写往往伴随大量数据，普通插入的每一步都要拿共享缓冲的页锁、可能要为找空闲页去查空闲空间映射；这里目标关系在写入期间无人可见，页是顺序生成的，所以完全可以绕开这些路径，由批量写入器按顺序写出并一次请求底层做较大的写。代价是这条路径不能与正常的并发访问共存 —— 这正是调用者必须先拿适当的表锁的原因。

还有一点是 `rewrite_heap_tuple` 会「越写越多」一条链：它每次写完一行都可能从等待表里取出一个前驱再写，直到断链。所以调用者交一行，可能触发多行写入（一条链上的若干版本），这就是它内部写成循环的原因，也是 `free_new` 标志与 `heap_freetuple` 出现的原因 —— 被回溯写出的前驱元组是拷贝出来临时持有的，写完要释放，而调用者最初给的那个元组则归调用者管。

## 一次操作里数据怎么变

### 开始：begin_heap_rewrite

它分配 `RewriteStateData` 并在一个子内存上下文中建立两张哈希表（键长 `sizeof(TidHashKey)`）。设定目标起始块号，初始化批量写缓冲。若目标关系需要逻辑重写映射（`RelationIsLogicallyLogged`），还会初始化映射文件列表并记录 `rs_begin_lsn`。之后调用者就可以拿着它，一边扫描旧表一边调用 `rewrite_heap_tuple`。

### 交来一行：rewrite_heap_tuple(state, old_tuple, new_tuple)

调用者已经扫描出一条旧行，并准备了新行的缓冲（`new_tuple`）。第一步，把旧行的事务字段整块复制过去：`memcpy` 复制 `t_choice.t_heap`（即 `HeapTupleFields`：xmin、xmax、命令号），再把 `HEAP_XACT_MASK` 与 `HEAP2_XACT_MASK` 的位从旧行复制到新行，同时故意清掉 HOT 的状态位 —— 新表里还没有 HOT 链，旧行的 HOT 标志不再适用。接着调 `heap_freeze_tuple`，用目标关系目录里记的 `relfrozenxid`/`relminmxid` 和调用者给的 `rs_freeze_xid`/`rs_cutoff_multi`，把已达到门槛的 xmin 或 xmax 就地冻结。这是「顺手做的冻结」：完整重写时多做的这点工作能减少以后的维护负担。

然后判断这一行有没有需要翻译的后继版本。判断条件是：xmax 有效且不表示「只是加锁」，且 `t_ctid` 不指向自己，且不是「行被移到别的分区」的标记、也不是版本化数据特有的偏移。如果满足，说明原行被更新过、且后继版本在旧表里有位置。此时构造键：`xmin = HeapTupleHeaderGetUpdateXid(旧行)`（做更新/删除的那个事务，可能从 MultiXact 中取出），`tid = 旧行的 t_ctid`（后继在旧表的位置）。先 `HASH_FIND` 在 `rs_old_new_tid_map` 里找：**命中**说明后继版本已经被搬过，那里记着它的新位置，就把新行的 `t_ctid` 设成那个新 TID，删掉映射条目，然后往下写。**没命中**说明后继还没被搬过来，此时把新行的一份拷贝和它的旧 TID 存进 `rs_unresolved_tups` —— 键就是刚才那个「后继的 xmin 与旧位置」—— 然后函数返回，不写。新行原本 `t_ctid` 被置成无效，对未参与链的行来说，无效意味着写入时指向自己。

### 写出与回溯：那个 for(;;) 循环

要写的时候：`raw_heap_insert(state, new_tuple)` 把元组放进目标页缓冲，更新它的 `t_self` 为新位置（新 TID）；再为逻辑重写记录一次映射。接下来它要决定「这一行是不是某个更新对里的后继（B），以及它的前驱（A）是否已经在等」。
条件有两个：新行带着 `HEAP_UPDATED` 位（旧行的状态位原样复制过来了），并且新行的 `xmin` 不早于 `rs_oldest_xmin`。第二个条件的含义是：前驱的 `xmax` 等于本行的 `xmin`；如果本行的 `xmin` 还在 `OldestXmin` 之后，前驱只是「刚死不久」（recently-dead），仍可能有快照要看它，所以调用者可能会把前驱也交来，链就必须连上；如果本行的 `xmin` 已经早于 `OldestXmin`，前驱对任何快照都死了、不会被交来，也就不必为它保留映射。
满足条件时构造键：`xmin = 新行的 xmin`，`tid = old_tid`（本行在旧表里的位置，也就是前驱的 `t_ctid` 指向的地方）。在 `rs_unresolved_tups` 里找：**命中**说明前驱已经到达并被暂存了。于是把当前这个新行释放（`free_new`），换成暂存的前驱元组，取出它的旧 TID，把它的 `t_ctid` 设为刚得到的新 TID，删除等待表条目，然后 `continue` —— 回到循环顶部把这个前驱也写出去，接着以它的旧 TID 再查有没有更早的等待者。**没命中**则把「本行的 `(xmin, 旧 TID)` → 新 TID」记进 `rs_old_new_tid_map`：以后前驱到达时一查就知道后继在哪里。不满足条件时什么都不记，直接 `break`。这个循环因此能在一次调用里把一条链从后往前全部写完。

### 写入目标页：raw_heap_insert

它把元组写进 `rs_buffer` 所代表的页：若这是这一页的第一条就初始化页头，否则按页内偏移追加；然后设 `t_self` 为该页的块号与偏移。若页放不下就结束这一页、请批量写入器写出并开始新的一页。在插入前还要处理外部 TOAST 引用：旧行的大字段指向的是旧关系的 TOAST 表，写入新关系时需要为新关系建立对应的引用（toaster 的常规逻辑），必要时做压缩或拆分。写完的元组还可能带着足够大的头部空间之类的细节调整，由 heap 层的常规工具处理。

### 结束：end_heap_rewrite

首先处理 `rs_unresolved_tups` 里仍然等待的元组：这些是「后继版本一直没来」或「后继是死行、未被调用者交来」的情形。把它们取出来，`t_ctid` 保持无效（指向自己）写出 —— 这是安全回退：不丢失这一行，只是它不再是某个链的中间节点。然后把当前页写完、请批量写入器结束、结束逻辑重写映射，最后删除 `rs_cxt` 释放所有哈希与元组副本，释放 `RewriteStateData`。

### 调用者的另一条消息：rewrite_heap_dead_tuple

调用者扫描旧表时，对于不需要保留的旧行会调用这个函数告诉重写器「这个位置死了」。它不为逻辑重写之外的目的存东西（死行的位置不会被翻译）；在有逻辑重写映射时，这些位置需要被记录为「已死」，以便映射文件中不会把还指向死行的旧 TID 错误地翻译到新位置。

## 边界与常见误解

- 以为重写只复制数据：不是。它必须保留事务字段、清掉 HOT 位、按截断点冻结、并修复版本链的 `ctid`。
- 以为可以按任意顺序交行而链不需要额外处理：可以任意顺序，但代价就是那两张哈希表与回溯循环；没有它们是会断链的。
- 以为 `rewrite_heap_tuple` 会决定哪些行保留：不会。它只处理调用者交来的行；判断可见性、判断 dead 是调用者的事。
- 以为它是 CLUSTER 的实现：不是。它只是 CLUSTER / VACUUM FULL 等调用者使用的重写数据面；排序、表锁、索引重建都在调用者侧。
- 以为结束时还有没配对的元组就是错误：不是。那些元组会被安全写出，只是 `ctid` 指向自己，不再属于一条链。
- 以为哈希键只用 TID：不是。必须是 TID 加插入者的事务号，否则会与以前占用同一位置的行误匹配。
- 以为写入新表走普通的共享缓冲池：不是。目标页在内存里拼满后由批量写入器顺序写出，不经过共享缓冲池的锁与驱逐。
- 以为新表里可以照搬旧行的 HOT 标志：不可以。HOT 链是旧表页内的物理结构，新表还没有对应的链，所以 HOT 状态位被清掉。
- 以为冻结要另外一遍操作：不必。重写时顺手对达到门槛的字段做冻结，既正确又省以后的维护成本。
- 以为新行的 `ctid` 一开始就是自己：它在函数里先被置为无效，靠 `raw_heap_insert` 填入新位置来实现自指；若它是链中的前驱，稍后再被改成后继的新位置。

## 关键取舍


- 源码事实：tuple 顺序可能使更新链后继先于前驱，rewrite 用 unresolved tuple 暂存和 old-to-new TID hash 表解决先后顺序；收尾时未匹配项也写出而不是丢弃。架构推论：内存与 hash 查找换取链关系正确迁移；假定输入总按链顺序排列可省状态，但 `CLUSTER` 等扫描顺序未必保持版本链顺序，可能生成悬空或错误 ctid。
- 源码事实：对 still-recently-dead 的更新链版本可能保留并链接；死 tuple 由 caller 的 `rewrite_heap_dead_tuple` 路径登记，映射匹配使用 update xid 与 TID。架构推论：必须区别“对本次 rewrite 可删除”与“某些 snapshot 仍可能需要的旧版本”；一律只留最新版本会破坏并发 snapshot 所需版本链。
- 源码事实：重写中对达到 cutoff 的 xmin/xmax 可直接冻结，并以 `smgr_bulk` 缓冲目标页。架构推论：在完整重写时顺带减少未来 vacuum 冻结工作，且批量 I/O 提升连续写入效率；若完全保留旧事务年龄，会增加后续维护负担，若逐页普通写则失去顺序批量写带来的调度优势。

- **两套哈希 + 回溯循环**：允许调用者按任意顺序交行；代价是内存与一次额外查找。
- **结束时把未配对的元组安全写出**：不丢行；代价是这些行的链不再完整（`ctid` 指向自己）。
- **复制时顺手冻结**：减少以后的 VACUUM 负担；代价是必须由调用者传对冻结截断点。
- **目标页用批量写入器**：顺序、无锁、不占共享缓冲；代价是绕开了共享缓冲的共享与可见性（由调用者保证表锁使这安全）。
- **清掉 HOT 状态位**：新表尚无页内链；代价是热点更新在新表上需要重新积累。
- **`TidHashKey` 同时含 xmin 与 TID**：避免死行与新行占用同一位置造成误匹配；代价是键更大、需要清零填充字节。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/heap/rewriteheap.c` | `begin_heap_rewrite` | 创建 rewrite 生命周期状态、目标 bulk writer 与更新链映射结构。 |
| `src/backend/access/heap/rewriteheap.c` | `rewrite_heap_tuple` | 复制/冻结 tuple 状态、在新旧 TID 间修复更新链并提交目标写入。 |
| `src/backend/access/heap/rewriteheap.c` | `end_heap_rewrite` | 处理未解析的保守残项，写尾页并释放 writer 与全部 rewrite 状态。 |

- `src/include/access/rewriteheap.h`：`RewriteState`、`begin_heap_rewrite`、`rewrite_heap_tuple`、`end_heap_rewrite`、`rewrite_heap_dead_tuple` 的声明。
- `src/backend/access/heap/heapam_handler.c`：`heapam_relation_copy_for_cluster` 作为主要调用者的用法。
- `src/backend/storage/smgr/bulk_write.c`：批量写入器接口。

## 与主核 / AI 的关系


主核没有 PostgreSQL 式 heap tuple 多版本链与 CLUSTER/VACUUM FULL 的统一 rewrite 层。可以参考将跨关系迁移映射和批量写入封装在单次 rewrite state 中；不能认为主核已经采用 `t_ctid` 更新链或同样的冻结规则。

这里的核心思想很通用：当一批对象的标识要从「旧地址」换成「新地址」、而新的分配顺序又与旧顺序无关时，用两张哈希表把「等对方」与「你先到了」两种情形都记下来，并在每个对象分配好新地址后回溯解决所有在等它的对象。这是任何需要保持对象之间引用而重建容器时都会遇到的问题。

## 参考



- [PostgreSQL 文档：VACUUM FULL](https://www.postgresql.org/docs/current/sql-vacuum.html) —— 说明 FULL vacuum 重写表并获得更紧凑布局的行为。
- [PostgreSQL 官方源码：heap rewrite](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/rewriteheap.c) —— 支撑 rewrite state、tuple 映射和收尾流程。

- [PostgreSQL 官方文档：VACUUM FULL 与 CLUSTER](https://www.postgresql.org/docs/current/sql-cluster.html)
- [PostgreSQL 源码：rewriteheap.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/rewriteheap.c)
- [PostgreSQL 源码：rewriteheap.h](https://github.com/postgres/postgres/blob/master/src/include/access/rewriteheap.h)
- [PostgreSQL 源码：bulk_write.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/smgr/bulk_write.c)

- [PostgreSQL 官方文档：VACUUM FULL 与 CLUSTER](https://www.postgresql.org/docs/current/sql-cluster.html)
- [PostgreSQL 源码：rewriteheap.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/rewriteheap.c)
- [PostgreSQL 源码：rewriteheap.h](https://github.com/postgres/postgres/blob/master/src/include/access/rewriteheap.h)
- [PostgreSQL 源码：bulk_write.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/smgr/bulk_write.c)

