---
project: postgres
feature: heap-wal-redo
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/heap/heapam_xlog.c
    symbols: [heap_redo, heap2_redo, heap_mask]
---

# Heap WAL redo

<figure class="wiki-viz" data-viz="postgres-c12-heap-wal-redo" data-kind="flow-chart" data-title="堆页 WAL 重放与一致性掩码"></figure>

## 一句话职责


Heap redo 按 WAL 中的 heap/heap2 操作重建堆页状态，并为一致性检查屏蔽允许存在差异的非持久提示字节。

`heap_redo` 与 `heap2_redo` 是堆表两个资源管理器的重放回调，按操作码把记录分给 `heap_xlog_insert`、`heap_xlog_delete`、`heap_xlog_update`、`heap_xlog_prune_freeze` 等函数；`heap_mask` 为一致性检查提供堆页的掩码。

## 先讲个场景



主库上的每一页都在被修改：往页里插一行、把某一行的删除事务号写上、更新时插一个新版本并把旧版本指向它、把死行的行指针回收、把老的行冻结、设置某一页「所有行对所有事务都可见」的位。每一次修改都会先写一条 WAL 记录（写清楚改的是哪一页、怎么改）。数据库崩溃重启或者备库追主库时，恢复进程就会按这些记录，在页上把同样的改动重新做一遍。这一步叫重放（redo）。
负责堆页重放的是两个资源管理器的回调：`heap_redo` 与 `heap2_redo`。它们按记录头里的操作码把工作分给一系列具体函数 —— 插入归 `heap_xlog_insert`、删除归 `heap_xlog_delete`、更新归 `heap_xlog_update`、剪枝与冻结归 `heap_xlog_prune_freeze`，等等。重放时必须遵守一个基本纪律：**它只能依据这条记录与它看到的页面本身来判断该做什么**。主库执行时知道的那些上下文（当前事务、内存里的快照状态、执行器在干什么）在这里都不存在，也不能假设。
这一页讲这些重放函数的共同骨架、各个主要操作的实现要点、可见性图为什么常常要单独处理、为什么遇到自相矛盾的状态要直接中止恢复，以及最后一个用于一致性检查的页掩码。它不涉及主库如何生成并写出这些记录。

## 数据结构长什么样



### 记录的主数据

每条记录的主数据是一个按操作码而异的头结构。插入用 `xl_heap_insert`（两个字段：偏移号 `offnum` 与标志 `flags`）；删除用 `xl_heap_delete`；更新用 `xl_heap_update`（旧行的偏移与事务号、新行的偏移与事务号、标志等）；锁用 `xl_heap_lock` 或 `xl_heap_lock_updated`；原地改用 `xl_heap_inplace`。剪枝与冻结的记录没有单一固定头，它是一段被标志位分成若干节的变长数据：有冻结计划数组、重定向对数组、死亡偏移数组、未用偏移数组；它们由 `heap_xlog_deserialize_prune_and_freeze` 从块数据里解出来（描述器也用它，所以两边一致）。批量插入的块数据里是一串「每行的头 + 该行的数据」。行本身的数据则以另一种形式出现：一个 `xl_heap_header`（包含 `t_infomask2`、`t_infomask`、`t_hoff` 三个字段）后面跟着行的属性数据区 —— 行头里的事务字段由记录的主数据（或这个 `xl_heap_header` 与记录里的 xmin/xmax）补齐，其余属性和空值位图从块数据里按原样复制。

### 块引用与它的编号

一条堆记录一般引用一到两三个块，每个块引用在记录里有一个编号。插入的记录引用两个：主数据块（编号在 `HEAP_INSERT_BLKREF_HEAP` 这个常量里）与可见性图页（`HEAP_INSERT_BLKREF_VM`）。更新可能引用四个：旧页、新页，以及它们各自的可见性图页。这些编号是 redo 函数里 `XLogReadBufferForRedo(record, 编号, &buffer)` 的参数。取页时由通用框架按块引用的定位信息找到文件与块号。

### 重放动作与页的 LSN

`XLogReadBufferForRedo` 返回一个枚举 `XLogRedoAction`：`BLK_NEEDS_REDO`（页需要应用记录）、`BLK_DONE`（无需应用 —— 例如页的 LSN 已经等于或晚于这条记录的 LSN）、`BLK_RESTORED`（该引用带了整页镜像，已经把镜像装上去了，无需再逐字段应用）。这就是重放的幂等性来源：一条记录应用过一次之后，页的 LSN 就至少等于它，再次读到它时判为无需处理。

### 页头里的 `pd_prune_xid` 与标志

重放时会读写页头的两个部位：一个是剪枝提示事务号，插入或更新之后若新的事务号比它更老或它无效，就更新它；另一个是页头的标志位（如「所有行可见」的提示），修改页时会被清掉，要求全页可见时会设上。

### 行在记录里被拆成两半

一条记录对「被写进行里的那个元组」的编码方式与页上的行不完全相同：它不搬整个行头，而是把行头里真正会变化的那部分抽取成一个紧凑的 `xl_heap_header`（只有 `t_infomask2`、`t_infomask`、`t_hoff` 三个字段，几字节），其余部分（空值位图与属性数据）则原样作为块数据跟在后面。事务号（`xmin`、`xmax`）、命令号、`ctid` 这类字段不在 `xl_heap_header` 里，而是由记录的主数据（如 `xl_heap_insert` 或 `xl_heap_update` 里的字段）给出，或者重放时按固定规则算出（命令号设为第一条命令、`ctid` 指向自己）。所以插入重放时，行在栈上的临时缓冲里被重新拼出：先放行头，再照 `t_hoff` 与位图长度把 `xl_heap_header` 之后的数据（位图 + 填充 + 属性数据）拷进去——这一步就是所谓「按旧式兼容布局」处理。

### `xmax` 为 MultiXact 时的特殊情况

行头的 `t_infomask` 有一个位表示 `xmax` 不是单个事务号而是 MultiXact。记录里对这种情况也有对应的处理：删除或锁的重放如果遇到 `HEAP_XMAX_IS_MULTI`，就把后四个字节（`xmax` 字段）当作一个 MultiXact 号来设置，而不是当成事务号；锁升级的记录（`heap2` 的 LOCK_UPDATED）专门描述从只有锁的 MultiXact 变到带更新者的 MultiXact 的过程。这也是为什么 redo 代码里反复出现 `HEAP_CMAX_INVALID`、`HEAP_XMAX_IS_MULTI`、`HEAP_XMAX_LOCK_ONLY` 等标志的清理与设置。

## 机制是什么



`heap_redo` 与 `heap2_redo` 分别分派 heap 与 heap2 resource manager 的记录到具体页面重放程序。执行器依据 block reference 读取 redo buffer；若页面 LSN 已足够新则跳过 heap page 修改，若需要 redo 则按记录提供的字段、tuple 数据和 offset 更新页面，再设置页面 LSN 并标脏。部分操作还要维护 visibility map、FSM 或 hot standby 冲突语义。

本页只讲恢复侧对记录的应用和 page consistency mask，不讲主事务路径如何组装、插入或写出 WAL 记录（那属于 B 组 WAL 生成机制）。它也不替代资源管理器通用恢复框架：XLog 读取记录、处理 FPI/redo action、调用 rmgr 回调；heap redo 解释本 AM 的操作码及数据。对无法识别的操作码或记录与页面状态不相容，代码使用 PANIC 防止带着错误页状态继续恢复。

重放的一切都从「这条记录 + 这一页的现状」出发。判断依据是页的 LSN 与记录中的块引用（是否带了整页镜像），改动依据是记录里的字段与数据。它把主库上一系列复杂的步骤（可见检查、页内查找、空间管理、决定是否设位）的结果直接以「最终改动」的形式再现在这里。所以 redo 函数读起来常常很机械：取字段、改位、插行、设 LSN —— 因为决策在主库上已经做完了。

重放的一切都从「这条记录 + 这一页的现状」出发。判断依据是页的 LSN 与记录中的块引用（是否带了整页镜像），改动依据是记录里的字段与数据。它把主库上一系列复杂的步骤（可见检查、页内查找、空间管理、决定是否设位）的结果直接以「最终改动」的形式再现在这里。所以 redo 函数读起来常常很机械：取字段、改位、插行、设 LSN —— 因为决策在主库上已经做完了。

也正因为如此，重放与主库执行之间的对称性是靠约定维持的：主库改了页的什么地方，就必须在记录里有相应的字段，否则恢复后的页与主库不同。这种对称并不由编译器保证，而是靠开发者在改堆页操作时同时改两边的代码、以及靠 WAL 一致性检查（把主库的整页镜像与备库重放的结果做对比）来发现遗漏。

## 怎么实现的



1. `rmgrlist.h` 将 `RM_HEAP_ID` / `RM_HEAP2_ID` 分别关联到 `heap_redo` / `heap2_redo`，并共享 `heap_mask`。恢复框架提供 `XLogReaderState`；分派器屏蔽通用 info bits 后，以 heap 操作码选择具体处理函数。
2. 单页路径通过 `XLogReadBufferForRedo` 或其 extended 变体获取 buffer 与 `XLogRedoAction`。若 FPI 已应用或页面 LSN 已越过该记录，heap 主页可跳过修改；需要 redo 时持 buffer 内容锁修改。异常 offset、非 normal line pointer、插入失败等以 PANIC 报告记录/页面不一致。
3. `heap_xlog_insert` 从 record header 与 block data 重建 tuple header/data，按记录给出的 offset 用 page API 插入，设置 `t_xmin`、`t_ctid`、可剪枝提示、清理 all-visible 状态，并设置页面 LSN/dirty。multi-insert 与 update 分别按其 compact 数据格式重建多个 tuple 或新版本；delete/lock/in-place 等路径按记录字段更新既存 tuple。
4. heap2 的 prune/freeze redo 反序列化 line-pointer 变更和 freeze plans，执行页面整理/tuple 冻结；multi-insert 复用批量插入逻辑，lock-updated 更新锁定版本。带 snapshot conflict horizon 的记录在 hot standby 上先调用冲突处理，避免仍需旧版本的 standby 查询越过恢复修改。
5. heap 页操作与 VM 并非总能一起按普通 buffer LSN 决定。相关记录按记录 flags 对应重放/清除 VM bits；代码遵守 VM 与页头 all-visible 标志的顺序约束，并在适当时更新 FSM 提示。heap buffer 释放后再做可能的 VM/FSM I/O，避免持 heap 排他锁做 I/O。
6. WAL consistency checking 调用 `heap_mask` 处理 primary image 与 replay image 后比较。它屏蔽 LSN/checksum、hint bits、未用空间、命令 ID，以及未冻结 tuple 的可变事务 hint；但不屏蔽有恢复语义的 moved-partition `ctid` 差异。

关于 `XLogRedoAction` 的三种返回值再明确一下区别：`BLK_NEEDS_REDO` 是「这一页要你自己按记录内容改」；`BLK_DONE` 是「什么都不用做，页已经正确」；`BLK_RESTORED` 是「框架已经把整页镜像装上去了，你不用再改」。后两者常常可以合并处理（函数都只需去收尾释放缓冲），但它们表示的原因不同：一个是页的 LSN 已经够了，另一个是这条记录带了整页镜像（通常是因为它是这页被修改以来的第一次）。

此外，redo 里对缓冲区的使用有明确的规矩：取到的每个缓冲无论是否改动都要释放（`UnlockReleaseBuffer`）；改页之后必须设页 LSN 并标脏；不要同时长久持有两页的排他锁去做 I/O；可见性图页在堆页锁之外处理。这些规矩贯穿在所有函数里。

关于 `XLogRedoAction` 的三种返回值再明确一下区别：`BLK_NEEDS_REDO` 是「这一页要你自己按记录内容改」；`BLK_DONE` 是「什么都不用做，页已经正确」；`BLK_RESTORED` 是「框架已经把整页镜像装上去了，你不用再改」。后两者常常可以合并处理（函数都只需去收尾释放缓冲），但它们表示的原因不同：一个是页的 LSN 已经够了，另一个是这条记录带了整页镜像（通常是因为它是这页被修改以来的第一次）。

此外，redo 里对缓冲区的使用有明确的规矩：取到的每个缓冲无论是否改动都要释放（`UnlockReleaseBuffer`）；改页之后必须设页 LSN 并标脏；不要同时长久持有两页的排他锁去做 I/O；可见性图页在堆页锁之外处理。这些规矩贯穿在所有函数里。

## 一次操作里数据怎么变



### 分派：两个大开关

`heap_redo` 取 `info = XLogRecGetInfo(record) & ~XLR_INFO_MASK`，然后按 `info & XLOG_HEAP_OPMASK` 分派：`XLOG_HEAP_INSERT` → `heap_xlog_insert`；`DELETE` → `heap_xlog_delete`；`UPDATE` → `heap_xlog_update(record, false)`；`HOT_UPDATE` → `heap_xlog_update(record, true)`；`CONFIRM`、`LOCK`、`INPLACE` 各归其函数；`TRUNCATE` 在这里是空操作（注释说截断的实际动作已经由 SMGR 的记录做了，这条只为逻辑解码存在）。`heap2_redo` 也一样：三种剪枝操作码（按需、扫描、清理）都进 `heap_xlog_prune_freeze`；`MULTI_INSERT` → `heap_xlog_multi_insert`；`LOCK_UPDATED` → `heap_xlog_lock_updated`；`NEW_CID` 是空操作（逻辑解码用）；`REWRITE` → `heap_xlog_logical_rewrite`。两个 switch 的 default 都 `elog(PANIC, "unknown op code %u")`。注释还有一条说明：heap 的操作不改写行的事务数据（MVCC 数据），因此不需要热备冲突处理；需要的是 heap2 里那些会改已存在行版本的操作。

### 插入的重放

`heap_xlog_insert`：取 `lsn = record->EndRecPtr`；主数据是 `xl_heap_insert`。从块引用 `HEAP_INSERT_BLKREF_HEAP` 取到定位信息，用 `blkno` 与主数据里的 `offnum` 组成目标 TID。先看 `flags & XLH_INSERT_ALL_VISIBLE_CLEARED`：若是，就调 `heap_xlog_vm_clear` 清掉该块的可见性图位 —— 注意这一步写在取堆页**之前**，因为即使堆页已经是最新的（不需要重放），可见性图位仍然要清：可见性图是另一张页，它的 LSN 与堆页无关。然后看 `XLogRecGetInfo(record) & XLOG_HEAP_INIT_PAGE`：是的话用 `XLogInitBufferForRedo` 取页并 `PageInit` 把它是一个空页，动作强制为需要重放（这条记录是这页的第一条）；否则正常 `XLogReadBufferForRedo`。若动作是 `BLK_NEEDS_REDO`：先校验 `PageGetMaxOffsetNumber(page) + 1 < xlrec->offnum` 则 PANIC（要放的位置超出了页尾）；从该块引用的块数据里取数据，前一部分拷成 `xl_heap_header`，后面是行数据；在栈上的缓冲里拼出一个 `HeapTupleHeader`：清零、按位图与对齐算出 `t_hoff`、把 `xl_heap_header` 的三个字段设进去、把 `t_xmin` 设为记录里的 xmin、`t_xmax` 无效、命令号字段设为 `FirstCommandId`、`t_ctid` 设为指向自己（blkno 与 offnum）；`PageAddItem` 按给的位置插进去；若原来这一页不是「全冻结」之类状态还要清掉全可见提示位；更新页头的剪枝提示事务号；`PageSetLSN(page, lsn)`；`MarkBufferDirty`。最后释放缓冲。

### 删除、锁、确认与原地改

`heap_xlog_delete`：先按标志清可见性图位；取页；若需要重放，在 `offnum` 处取到那一行，把它的 `xmax` 设为记录里的删除事务号，按记录中的标志调整 `t_infomask`（例如 `HEAP_XMAX_INVALID` 被清除、`HEAP_XMAX_COMMITTED` 或 `HEAP_XMAX_LOCK_ONLY` 之类被设置）、把行头里可能残留的旧状态清掉，并清掉页头的全可见提示与剪枝提示 xid 中已经失效的部分；然后设 LSN、标脏。`heap_xlog_lock` 对「行锁而不是更新」的情形：把行的 `xmax`、`t_infomask` 改成锁所要求的那组值（可能与 MultiXact 相关）。`heap_xlog_lock_updated`（heap2）处理「锁的同时被更新」的模式。`heap_xlog_confirm` 把一次 speculative 插入「确认」：清除该行的 speculative 标记、把 `t_xmax` 设回无效。`heap_xlog_inplace` 用于页内原地修改：按记录里的字段与数据改行内的一段内容，同样设 LSN。每个函数在取 `offnum` 处的行前都检查行指针是正常的（不是已删除、未用或重定向）且偏移在范围内，否则 PANIC。

### 更新的重放

`heap_xlog_update(record, hot_update)`：主数据是 `xl_heap_update`，里面有旧行的 `old_xmax` 与 `old_offnum`、新行的 `new_xmax` 与 `new_offnum`，以及若干标志。它先把旧行那一页重放：取旧页，若需要重放，按 `old_offnum` 取行，设它的 `xmax = old_xmax`、调整状态位；若是 HOT 链的更新（同一页、无新索引项），旧行的 `t_ctid` 要设为指向新行的最终位置 —— 这在后面知道新行放在哪里之后完成；若是跨页的，也要把旧行的 `t_ctid` 指向新页上的位置。然后处理新页：带 `XLOG_HEAP_INIT_PAGE` 则初始化取页，否则正常取页；若需要重放，校验偏移不超过页尾，从块数据（`xl_heap_header` 加行数据）拼出新行，设 `t_xmin` 为新版本的样子（从记录的数据里得到的 xmin 或由记录保证），`t_ctid` 指向自己，插进 `new_offnum`，处理全可见提示与剪枝提示。HOT 更新要求新行与旧行在同一页 —— 函数里对此有断言并在同一页缓冲上完成两个修改。两页都处理完，再处理相关的可见性图位，然后释放缓冲。若更新还关联了其他数据（如索引项），在记录里会有对应的其他块引用，但这一函数只管堆页。

### 剪枝与冻结的重放

`heap_xlog_prune_freeze` 先反序列化出四组内容：冻结计划（每个计划：冻结的事务号、要冻结的偏移列表）、重定向对（旧偏移指向新偏移的若干对）、死亡偏移列表、未用偏移列表。然后取页。若需要重放：按数组改动页上的行指针 —— 重定向对把行的指针改成 `LP_REDIRECT` 并指向目标偏移，死亡偏移的项标成 `LP_DEAD`，未用偏移的项标成 `LP_UNUSED` 并清掉它曾占用的空间记录；按冻结计划把对应的行「冻结」（把行头里的 `xmin` 那个字段改成一个特殊值加标记，同时按需要处理 `xmax`）；更新页头的行指针数量与空闲空间统计；若记录要求（比如重放后这一页变成全可见）就设置页头的全可见提示位与可见性图位。这样做出来的页状态与主库执行同样剪枝之后的状态一致，因为主库写入的这几个数组正是它计划要做的改动。

### 可见性图的特殊处理

可见性图位不能被「堆页已经最新就跳过」这条规则涵盖：某条记录改了位，但堆页的 LSN 已经更晚，此时堆页无需重放，可是可见性图位仍然要处理。因此 redo 里有单独的辅助函数处理它：取可见性图页（按它自己的 LSN 判断要不要改），按记录里的标志设置或清除相应的位，标脏，释放。**顺序**上有一个约定：先改堆页、释放堆页的锁，然后再做可见性图页的操作。原因是取可见性图页可能触发 I/O（把它读进来），不能持有堆页的排他锁去做这件事。另一条约定是：可见性图页上同一时刻可能有多条记录改它上面的不同堆页的位，所以它不能用「整页已是某个版本」来跳过，必须按位应用。

### 为什么要 PANIC

当记录与页面的状态自相矛盾时 —— 要放的偏移超出页尾、要改的行指针类型不是期望的（比如记录说这里是正常行，实际却是重定向指针）、插入失败等 —— redo 函数会 `elog(PANIC, ...)` 立刻终止恢复。理由是：后面那些 WAL 记录是基于「这页已经处于记录所描述的状态」写的，如果这一步没做成而继续往后重放，后面的修改会落到一个不同步的页上，错误会扩散到各处。停下来让人看到明确的错误，比悄悄恢复出一个坏库要好。

### 一致性掩码：heap_mask

WAL 一致性检查会把主库传过来的整页镜像与备库重放后的页做比较。但两张页之间本来就有一些合理的差异：页的 LSN、校验和、校验和未用空间里的内容、页级的提示位（比如「全可见」这类不写 WAL 的位）、行头里的**提示位**（已提交/已中止等，它们可以在主库上不带 WAL 地设置，所以主库的镜像与备库重放的结果可能差这些位）、行的命令号（重放时统一设为 `FirstCommandId`，所以比不出意义）、行尾到 MAXALIGN 之间的填充字节、以及 speculative 插入的 `t_ctid`（主库上它可能不是最终位置）。`heap_mask` 逐个处理：先调 `mask_page_lsn_and_checksum` 掩掉页 LSN 与校验和，调 `mask_page_hint_bits` 掩掉页级提示位，调 `mask_unused_space` 掩掉未用空间；再遍历每个行指针，若是正常行，则——若这一行的 `xmin` 还没冻结，把 `t_infomask` 里整个 `HEAP_XACT_MASK` 掩掉（未冻结的行提示位可能不同）；若已冻结，仍掩掉 `xmax` 的两个提示位；把命令号字段写成掩码标记；若是 speculative 的行，把 `t_ctid` 设为「当前块号与自身偏移」以忽略差异；行有存储空间时，把它长度到 MAXALIGN 之间的填充字节写成掩码。**不**掩的是那些有恢复语义的差异 —— 注释特别提到 `HeapTupleHeaderIndicatesMovedPartitions` 的 `ctid` 不能被忽略，因为它也是需要主备一致的信息。

## 边界与常见误解



- 以为重放会重新判断一行是否可见：不会。redo 只是机械地施加记录里的字段与行指针改动，不做可见性判断。
- 以为每条记录都会改页：不会。页的 LSN 已经等于或晚于记录时（或已用整页镜像恢复后），动作是「不需要重放」，函数跳到收尾释放缓冲。
- 以为可见性图的位也会因为堆页无需重放而跳过：不会。可见性图页有它自己的 LSN，单独判断。
- 以为重放时还持有堆页锁去做可见性图页的 I/O：不会。顺序是先改堆页、放锁，再处理可见性图。
- 以为遇到不一致会「跳过这条记录继续」：不会。结构上的矛盾与未知操作码都是 PANIC —— 带错页继续恢复只会更糟。
- 以为重放出来的行拷贝与主库逐字节相同：不是。命令号被设为固定值、提示位可能不同、填充字节是垃圾；这些都由一致性掩码处理。
- 以为掩码把所有差异都抹掉：不。行的 `xmin`/`xmax`、`t_ctid`、事务状态位里的语义部分都保留检查，只是未冻结的提示位被掩。
- 以为 HOT 更新的重放在两页上做：HOT 要求新旧版本在同一页，重放也断言这一点，并在同一页缓冲上完成。
- 以为 `TRUNCATE` 和 `NEW_CID` 的重放做了什么：这两个在真实恢复里都是空操作（实际动作由别的记录或只有逻辑解码需要）。
- 以为 speculative 插入的 `t_ctid` 差异是 bug：不是，主库写这条记录时并不记 `t_ctid`，所以掩码里会把 speculative 行的 `ctid` 统一化。
- 以为更新只改新行：不是，旧行也要被标上删除/更新者并把 `ctid` 指向新版本。

## 关键取舍


- **以页面 LSN 和 redo action 跳过已完成主页修改，而不是无条件重复应用。** 这保留 WAL 重放幂等性并支持 FPI；代价是 VM 相关更新有专门分支，因为共享 VM 页上其他记录可能改变不同 bits，不能仅因 heap 页已新就一概跳过。源码事实见 `heap_xlog_vm_clear` 与 multi-insert 的 VM 注释。
- **用 resource-manager 专用 mask 做一致性比较，而非逐字节要求完全相同。** hint bits、LSN/checksum 和空闲区本来就可能不同，逐字节比较会将正常差异报成恢复损坏；过度屏蔽又会掩盖真实 WAL 漏写，因此 mask 仍保留 tuple 的关键事务/链信息。恢复框架 caller 是 `xlogrecovery.c` 的 `verifyBackupPageConsistency`，它对 replay 与 backup image 都套用 rmgr mask 再比较。
- **redo 中结构性不变量违例用 PANIC，而不是跳过记录继续。** 若 offset 越界或 line pointer 类型非法，后续 WAL 可能基于该页状态继续；继续恢复会扩散不一致。代价是恢复会中断，需要调查 WAL/存储；对无法识别操作码同样 panic，避免静默丢失操作。

- **以页 LSN 判断是否重放**：重放幂等，也支持整页镜像；代价是改别的页（可见性图）的动作要单独判断。
- **结构违例 PANIC**：不带着可疑页继续恢复；代价是恢复会中止，需要人工介入。
- **未知操作码 PANIC**：防止静默漏掉记录。
- **先改堆页后改可见性图**：避免持有堆页锁做 I/O；代价是两页更新之间存在窗口，靠 WAL 与重放顺序保证最终一致。
- **掩码而不是逐字节比较**：容忍提示位、命令号、填充等合理差异，同时保留有语义的字段检查；代价是需要为每种资源管理器维护自己的掩码规则。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/heap/heapam_xlog.c` | `heap_redo` | 把 heap record 操作码分派到 insert/delete/update/lock 等页面重放逻辑 |
| `src/backend/access/heap/heapam_xlog.c` | `heap2_redo` | 分派 prune/freeze、multi-insert、lock-updated 与 rewrite 类 heap2 记录 |
| `src/backend/access/heap/heapam_xlog.c` | `heap_mask` | 规范化恢复前后允许变化的页面字段，供 WAL consistency 比较使用 |
| `src/include/access/rmgrlist.h` | `RM_HEAP_ID`、`RM_HEAP2_ID` | 将两类 resource manager 接到对应 redo callback，并登记共享 heap mask |
| `src/backend/access/transam/xlogrecovery.c` | `verifyBackupPageConsistency` | redo 后对页副本应用 rmgr mask 并比较一致性 |

- `src/backend/access/heap/heapam_xlog.c`：本文所述全部重放函数与掩码。
- `src/backend/access/transam/xlogutils.c`：`XLogReadBufferForRedo`、`XLogInitBufferForRedo` 等取页辅助。
- `src/backend/access/rmgrdesc/heapdesc.c`：与 redo 共用的剪枝记录反序列化函数 `heap_xlog_deserialize_prune_and_freeze`。
- `src/backend/access/heap/heapam.c`：记录生成一侧的对应实现（用于对照阅读）。

## 与主核 / AI 的关系


暂无直接对应。区分 redo 与 WAL 生成尤其重要：redo 消费已编码记录并更改数据页，生成侧才决定何时、如何把变更描述写入日志；二者不能互相替代。

redo 函数是「显式记录最终改动」这一思想的直接体现：与其在恢复时重算决策，不如把决策的结果（改哪一行、改成什么）记下来，恢复只管应用。代价是记录必须带足够的细节，否则恢复时还得猜；收益是恢复路径可以非常简单、确定、可验证。它对变化只写「结果」而不写「过程」的做法，也解释了为什么再复杂的业务规则在 redo 里都看不到了。

## 参考



- [PostgreSQL 官方源码：heap WAL redo](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam_xlog.c) —— 支撑 heap/heap2 分派、页面变更和 mask 行为
- [PostgreSQL 官方源码：WAL 恢复与一致性检查](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogrecovery.c) —— 支撑 redo 框架及 backup page consistency 比较
- [PostgreSQL 官方源码：resource manager 列表](https://github.com/postgres/postgres/blob/master/src/include/access/rmgrlist.h) —— 支撑 redo/mask 回调接线

- [PostgreSQL 源码：heapam_xlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam_xlog.c)
- [PostgreSQL 源码：xlogutils.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogutils.c)
- [PostgreSQL 官方文档：WAL 内部（开发者）](https://www.postgresql.org/docs/current/wal-internals.html)
- [PostgreSQL 官方文档：WAL 一致性检查](https://www.postgresql.org/docs/current/app-pgverifybackup.html)

- [PostgreSQL 源码：heapam_xlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam_xlog.c)
- [PostgreSQL 源码：xlogutils.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogutils.c)
- [PostgreSQL 官方文档：WAL 内部（开发者）](https://www.postgresql.org/docs/current/wal-internals.html)
- [PostgreSQL 官方文档：WAL 一致性检查](https://www.postgresql.org/docs/current/app-pgverifybackup.html)

