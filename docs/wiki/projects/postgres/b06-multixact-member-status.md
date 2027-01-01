---
project: postgres
feature: multixact-member-status
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/multixact.c
    symbols: [MultiXactIdCreate, GetMultiXactIdMembers, MultiXactIdIsRunning]
---

# MultiXact 成员与状态

<figure class="wiki-viz" data-viz="postgres-b06-multixact-member-status" data-kind="flow-chart" data-title="MultiXact 成员与状态：两段 SLRU、不可变集合与水位保护"></figure>

## 一句话职责


MultiXact 把多个事务 ID 及其 tuple lock/update 状态编码为一个可存入 tuple xmax 的共享成员集合，并回答成员是否仍运行。

单个 tuple 可能同时被多个事务持有共享锁，或需要记录锁持有者与更新者的状态；一个 xmax 不能只表达单一事务 ID。MultiXact 为成员集合分配 MXID，成员包含 `xid` 与 `MultiXactStatus`，分别记 tuple 锁模式和更新/删除状态。持久表示拆成 offset SLRU（每 MXID 的成员起点）及 member SLRU（成员 XID 与状态位），另有本地缓存以减少重复 I/O。

## 先讲个场景


考虑一行被三个会话同时 `SELECT ... FOR SHARE`。这三把共享锁并不互相冲突，所以三个事务都能成功；可 PostgreSQL 要在行上留下「它被谁锁着」的记录 —— 而元组头里的 `xmax` 只有一个事务号的位置。如果一个会话又去 `UPDATE` 这一行，它也得在这个位置上记下自己，并等前面那些共享锁释放。这时 `xmax` 需要表达的就成了一组事务及各自不同的角色。
MultiXact 就是为这件事发明的：给一组 `(事务号, 状态)` 起一个 32 位的编号，元组的 `xmax` 里填这个编号。别人看到这个编号，去两张系统表里查：先在一张「偏移表」里查到这组成员的起点，再到「成员表」里顺着读出每一个事务号与它的状态。状态码说明这个事务对这个元组持的是哪种锁，或者它是不是那个更新/删除者。
这一页讲这套机制的数据结构与读写路径：成员是什么、存在哪里、怎么创建（包括为什么相同的集合会被复用）、怎么读出来、以及怎么判断「这组里还有没有活着的事务」。事务号本身是否已提交由 b09 的事务状态机制回答，SLRU 缓冲池的通用管理在 b08。

## 数据结构长什么样


### `MultiXactMember` 与状态

`MultiXactMember` 只有两个字段：`TransactionId xid` 与 `MultiXactStatus status`。状态枚举列出了事务在元组上的角色：`MultiXactStatusForKeyShare`、`ForShare`、`ForNoKeyUpdate`、`ForUpdate`，以及真正改动了元组的 `NoKeyUpdate`、`Update`、`Delete`。宏 `ISUPDATE_from_mxstatus` 判断某个状态是不是「更新型」。一个合法的成员集合里至多有一个更新型成员 —— 因为只有一个人能持有行上的排他修改权。

`MaxMultiXactId` 是 `0xFFFFFFFF`，`InvalidMultiXactId` 是 0。MXID 的环绕比较用专门的宏（`MultiXactIdPrecedes` 等），与 XID 的比较类似但不能混用。

### `MultiXactStateData`

共享内存里的全局状态。字段：`nextMXact`、`nextOffset`、`finishedStartup`、`oldestMultiXactId`、`oldestMultiXactDB`、`oldestOffset`、`multiVacLimit`、`multiWarnLimit`、`multiStopLimit`、`multiWrapLimit`。结构之后紧跟着两片按后端编号索引的数组：`OldestMemberMXactId[]`（普通后端 + 预备事务）与 `OldestVisibleMXactId[]`（只有普通后端）。

这四个 limit 与事务号的防环绕阈值一一对应：越过 `multiVacLimit` 就催 autovacuum，越过 `multiWarnLimit` 开始告警，越过 `multiStopLimit` 直接拒绝再分配，越过 `multiWrapLimit` 就来不及了。

### 两张 SLRU 的布局

`offset` 区每个 MXID 一个 `MultiXactOffset`（8 字节），`MULTIXACT_OFFSETS_PER_PAGE = BLCKSZ / sizeof(MultiXactOffset)`，8KB 页里 1024 个；`MultiXactIdToOffsetPage` 与 `MultiXactIdToOffsetEntry` 就是除与取余。成员区是按「成员序号」排的：一个 MXID 的成员从自己的 offset 开始，到下一个 MXID 的 offset 为止。所以**成员个数不是存出来的，而是两个相邻偏移相减算出来的**。

成员区的页内布局是分组：`MULTIXACT_FLAGBYTES_PER_GROUP` 为 4，`MULTIXACT_MEMBERS_PER_MEMBERGROUP` 为 4，`MULTIXACT_MEMBERGROUP_SIZE` 为 4×4+4=20 字节；`MULTIXACT_MEMBERGROUPS_PER_PAGE = BLCKSZ / 20`（8KB 时 409 组），`MULTIXACT_MEMBERS_PER_PAGE` 为 409×4=1636。每组前面是 4 个字节的标志位，每个 xid 占 8 位（`MXACT_MEMBER_BITS_PER_XACT`）里存状态。偏移到页与页内位置的换算由 `MXOffsetToMemberPage`、`MXOffsetToMemberOffset` 等内联函数完成，状态位的位置由 `MXOffsetToFlagsOffset` 与 `MXOffsetToFlagsBitShift` 算出。这样把 1 字节的状态紧贴在 xid 旁边，不用为对齐额外浪费。

### 本地缓存

每个后端有一份 `mXactCache`：按 MXID 查成员（`mXactCacheGetById`），也按成员集合查 MXID（`mXactCacheGetBySet`）。它只是加速，不是真相来源：命中就免掉一次 SLRU 读；创建时命中就复用旧 MXID，省一次 WAL 与两张 SLRU 的写入。### 为什么需要两种水位

`OldestMemberMXactId` 回答的是「我这个事务有没有可能成为某条 MultiXact 的成员」。事务在第一次可能做加锁或更新之前，把当时的下一个 MXID 记下来；因为只有从这之后创建的 MultiXact 才可能包含它。它一直保留到事务结束才清掉。

`OldestVisibleMXactId` 回答的是「我读 MultiXact 时，哪些可能还活着」。它是在第一次需要读成员时算出来的：取全局下一个 MXID 与所有后端 `OldestMember` 中的最小值。从此这个事务保证不会去碰比它更老的 SLRU 数据 —— 而截断方（vacuum）只要看所有后端的这两个水位取最小，就知道哪些数据绝对没人会再读。

两个水位的区别在于「谁需要保护谁」：前者是给创建者用的（「我可能被写进哪条」），后者是给读者用的（「我可能读到哪条」）。如果只有前者，一个长事务读了很老的 MXID 却没有做过任何加锁操作，截断方就不知道它还在读；如果只有后者，截断方也不知道哪个活跃事务可能即将成为新 MultiXact 的成员。两者合起来才完整。

### 缓存里的两种索引

本地缓存的条目以成员集合为内容、以 MXID 为标识，同时支持两个方向的查找：`mXactCacheGetById` 给一个 MXID 返回它的成员（读取路径用），`mXactCacheGetBySet` 给一组成员返回已有的 MXID（创建路径用）。前者省一次 SLRU 读，后者省一次分配与写入。缓存有容量上限，超出时按最久未用之类的策略淘汰 —— 因为它只是加速，丢了不影响正确性。

## 机制是什么



单个 tuple 可能同时被多个事务持有共享锁，或需要记录锁持有者与更新者的状态；一个 xmax 不能只表达单一事务 ID。MultiXact 为成员集合分配 MXID，成员包含 `xid` 与 `MultiXactStatus`，分别记 tuple 锁模式和更新/删除状态。持久表示拆成 offset SLRU（每 MXID 的成员起点）及 member SLRU（成员 XID 与状态位），另有本地缓存以减少重复 I/O。

此机制管理 MultiXact 创建、成员读取、是否仍有运行成员及老化维护；不替代 XID 的提交状态查询（b09）或 CLOG/SLRU 通用缓存（b08），也不提供 heavyweight lock manager 的对象锁等待。已创建的 MultiXact 不可原地追加成员：扩展会生成新 MXID，避免等待旧 MXID 的读者遇到成员集合并发变更。

把 MultiXact 理解成「元组行锁的间接表示」会更容易：元组的 `xmax` 平时是一个事务号，需要表示多个事务时就换成一个编号；这个编号查两张表得到一组 `(事务号, 状态)`。它的读写路径与 b08 讲的 SLRU 通用机制一致，但它有两个自己的特殊点：一是**成员集合不可变**（要改就新建一条），二是**读取需要保护水位**（否则读到一半数据可能被截断）。

它解决的是一个「一格里要放多个东西」的问题。元组头的 `xmax` 只有一个 32 位字段，而一次更新可能与若干把共享锁同时存在。解决办法不是把字段变长（那会让每个元组都付代价），而是把「多个」变成一个编号，再给编号配一张侧表。这与「文件描述符指向打开文件表」「索引指向数据页」是同一种思路：**定长的句柄 + 变长的内容放在旁边**。

与 XID 相比，MXID 还有一点不同：XID 的语义是「这个事务」，而 MXID 的语义是「这一组事务在这一行上的角色」。所以它的状态不是「提交/回滚」这种全局状态，而是每个成员自己的 `MultiXactStatus`。也正因如此，判断一个 MXID 是否还需要保留，要看的是「还有没有成员在运行」，而不是「它自己是否提交」—— 它自己没有提交这一说。

## 怎么实现的



1. `MultiXactIdCreate` 将两组 xid/status 包为 `MultiXactMember` 数组后调用 `MultiXactIdCreateFromMembers`。后者先按成员集合查本地缓存并排序；相同集合可复用已有 MXID，同时拒绝多于一个 update member 的非法集合。
2. 未命中时 `GetNewMultiXactId` 在 `MultiXactGenLock` 下分配 MXID 与成员 offset，并确保 SLRU 页已扩展。`MultiXactIdCreateFromMembers` 标记 checkpoint 延迟，写 `XLOG_MULTIXACT_CREATE_ID` WAL，再由 `RecordNewMultiXact` 将 MXID 起点、下一 MXID offset 和成员/状态写进各自 SLRU，结束关键区后填充本地 cache。
3. `GetMultiXactIdMembers` 先查缓存并建立当前事务 `OldestVisibleMXactId`，再校验请求 MXID 位于 `[oldestMultiXactId,nextMXact)` 有效区间。它从 offset 页取当前与下一个 MXID 的成员偏移，差值确定成员数，再逐页从 member SLRU 读出 XID 和状态位。
4. 每次跨 SLRU 页时按新页取对应 bank lock；不同时持有两个 bank 锁，而是释放前一页锁后再获取下一页锁，防止锁序交叉。无效/越界 offset、零成员或不合理成员计数触发数据损坏错误。
5. `MultiXactIdIsRunning` 取成员后先检查是否为本事务活跃子事务，再逐成员调用 `TransactionIdIsInProgress`；只要任一成员仍运行即返回 true，否则 false。旧已提交的 update member 是否保留与“是否仍运行”不同：这里判断的是成员运行态，不把提交状态直接当成活跃。
6. per-backend `OldestMemberMXactId` 与 `OldestVisibleMXactId` 水位保护可能仍被事务引用的 SLRU 范围；维护路径据此推进 truncation horizon，回收不再可见的 offset/member 段。

1. `MultiXactIdCreate` 将两组 xid/status 包为 `MultiXactMember` 数组后调用 `MultiXactIdCreateFromMembers`。后者先按成员集合查本地缓存并排序；相同集合可复用已有 MXID，同时拒绝多于一个 update member 的非法集合。
2. 未命中时 `GetNewMultiXactId` 在 `MultiXactGenLock` 下分配 MXID 与成员 offset，并确保 SLRU 页已扩展。`MultiXactIdCreateFromMembers` 标记 checkpoint 延迟，写 `XLOG_MULTIXACT_CREATE_ID` WAL，再由 `RecordNewMultiXact` 将 MXID 起点、下一 MXID offset 和成员/状态写进各自 SLRU，结束关键区后填充本地 cache。
3. `GetMultiXactIdMembers` 先查缓存并建立当前事务 `OldestVisibleMXactId`，再校验请求 MXID 位于 `[oldestMultiXactId,nextMXact)` 有效区间。它从 offset 页取当前与下一个 MXID 的成员偏移，差值确定成员数，再逐页从 member SLRU 读出 XID 和状态位。
4. 每次跨 SLRU 页时按新页取对应 bank lock；不同时持有两个 bank 锁，而是释放前一页锁后再获取下一页锁，防止锁序交叉。无效/越界 offset、零成员或不合理成员计数触发数据损坏错误。
5. `MultiXactIdIsRunning` 取成员后先检查是否为本事务活跃子事务，再逐成员调用 `TransactionIdIsInProgress`；只要任一成员仍运行即返回 true，否则 false。旧已提交的 update member 是否保留与「是否仍运行」不同：这里判断的是成员运行态，不把提交状态直接当成活跃。
6. per-backend `OldestMemberMXactId` 与 `OldestVisibleMXactId` 水位保护可能仍被事务引用的 SLRU 范围；维护路径据此推进 truncation horizon，回收不再可见的 offset/member 段。

补充一处：`MultiXactIdCreateFromMembers` 的注释特别说明它**不要求**调用方先调过 `MultiXactIdSetOldestMember`。原因是有些调用方（例如 vacuum 冻结多事务时）创建的 MXID 里并不包含它自己；如果因此让 vacuum 长期挂着 OldestMember，反而会挡住截断。需要保护时由调用方自己负责，这与 `MultiXactIdCreate`、`MultiXactIdExpand` 的约定不同。

`MultiXactShmemInit` 在共享内存里建立 `MultiXactState` 与两个水位数组，并初始化两个 SLRU 的控制结构（`MultiXactOffsetCtl`、`MultiXactMemberCtl`）。这两个 SLRU 与 CLOG 等使用同一套通用机制（见 b08），但各自有独立的控制块，因此它们的页锁、截断、启动时的一致性恢复都是分开的。

启动时 `MultiXactSetNextMXact` 与 `MultiXactAdvanceOldest` 根据从控制文件或 WAL 里读到的值设定分配器与水位；`TrimMultiXact` 负责把不再需要的 offset/member 段删掉，它依据的是所有后端水位的最小值与 vacuum 报告的 `oldestMultiXactId`。`MultiXactGetCheckptMulti` 则在 checkpoint 时把 `nextMulti`、`nextMultiOffset`、`oldestMulti`、`oldestMultiDB` 交给 checkpoint 记录 —— 恢复时这些值会被重新写回共享状态。

还有一个值得注意的细节：`GetNewMultiXactId` 在越过阈值时要发信号、打警告、甚至去查数据库名，这些操作不能在持有 `MultiXactGenLock` 时做（可能死锁），所以源码先把需要的值拷出来、放锁、再处理。这个「放锁再做慢活」的写法在 PostgreSQL 的共享状态代码里反复出现。

## 一次操作里数据怎么变


### 创建一条 MultiXact

`MultiXactIdCreate(xid1, status1, xid2, status2)` 把两个成员放进数组后调 `MultiXactIdCreateFromMembers`；`MultiXactIdExpand` 则先 `GetMultiXactIdMembers` 读出旧成员，把其中已经「没用了」的成员（已提交、或本事务自己的）筛掉，再加上新成员，交给同一个函数。`MultiXactIdCreateFromMembers` 先把数组排序（按 xid，再按 status），查本地缓存有没有相同集合 —— 有就直接返回那个 MXID。然后检查「至多一个更新型成员」，违反就报错。

接下来 `GetNewMultiXactId(nmembers, &offset)`：恢复中调用直接报错；在 `MultiXactGenLock` 排他锁下取 `nextMXact` 作为结果，检查防环绕阈值（越过 stop 限就报错并提示去 VACUUM），把 `nextMXact` 加一、`nextOffset` 加 `nmembers`，若新 MXID 落在新的 offset 页上就保证那一页已存在。返回后代码置上 `MyProc->delayChkptFlags |= DELAY_CHKPT_START` —— 注释说明了原因：必须保证 WAL 记录与两张 SLRU 页的更新之间不能插入一次 checkpoint，否则 checkpoint 可能把还没有新 MXID 的 SLRU 页刷出去，而崩溃恢复从 WAL 之后开始，这个 MXID 就丢了，可数据页却可能已经引用它。

然后组 `xl_multixact_create`（`mid`、`moff`、`nmembers`），`XLogBeginInsert()`、注册这个结构与成员数组、`XLogInsert(RM_MULTIXACT_ID, XLOG_MULTIXACT_CREATE_ID)`。再调 `RecordNewMultiXact(multi, offset, nmembers, members)` 把起点写进 offset 页、把成员写进 member 页。清掉延迟标记、结束临界区、`mXactCachePut` 把新集合放进本地缓存。

### 写入两张 SLRU 的细节

`RecordNewMultiXact` 先定位「本 MXID 的 offset 项」与「下一个 MXID 的 offset 项」。它拿本页的 bank 锁（`SimpleLruGetBankLock(MultiXactOffsetCtl, pageno)`），`SimpleLruReadPage` 把页读进来（不存在则建零页），写入起点；再处理下一项 —— 通常上一轮已经顺手把「下一个」的起点也设好了，但并发时可能后一个 MXID 的创建者先跑到，所以这里的写法是两边都设、以保一致。成员部分类似：算出成员页，拿那一页的 bank 锁，把 xid 与状态位写进去。为了不出现锁序交叉，它不在换页时同时持有两把锁。

### 读一条 MultiXact

`GetMultiXactIdMembers(multi, &members, from_pgupgrade, isLockOnly)`：先查本地缓存；命中就返回。未命中则 `MultiXactIdSetOldestVisible()`（若本事务还没有设置）—— 它是在 `MultiXactGenLock` 排他锁下取 `nextMXact` 与所有后端 `OldestMemberMXactId[]` 中的最小值，记到自己的 `OldestVisibleMXactId` 槽里，从此保证这个值及以后的 SLRU 数据不会被截断。若是只含锁的 MXID 且早于自己的可见水位，直接返回 -1（不可能还在运行）。接着校验范围：小于 `oldestMultiXactId` 报「已不存在」，不小于 `nextMXact` 报「尚未创建」。

然后在 offset 页上读自己的起点，再读下一个 MXID 的起点（若跨页，先放掉旧 bank 锁、再拿新页的 bank 锁），校验：起点非零、下一个非零、两者不等（成员数不为零）、下一个不小于起点、差值不超过 `INT32_MAX`。差就是 `length`。随后 `palloc_array` 出结果，逐个成员计算它在 member 区的页与页内位置；换页时同样先放旧锁再拿新锁；从页里读出 xid，用 `MXOffsetToFlagsOffset` 与 `MXOffsetToFlagsBitShift` 找到状态位，右移后与 `MXACT_MEMBER_XACT_BITMASK` 相与。最后把结果 `mXactCachePut` 进缓存并返回长度。

### 判断是否还在运行

`MultiXactIdIsRunning(multi, isLockOnly)` 调 `GetMultiXactIdMembers` 取成员；长度不大于零返回假。先逐个用 `TransactionIdIsCurrentTransactionId` 比对自身（含子事务）—— 这是不需要访问共享内存的便宜路径。再逐个调 `TransactionIdIsInProgress`，只要有一个在运行就 `pfree` 并返回真。都不在运行就返回假。调用它的一方（比如堆元组上判断 xmax 是否还锁着）由此知道这组锁/更新标记是否可以清理。

## 边界与常见误解


- 以为 MultiXact 只是「一堆事务号的列表」：每个成员还带一个状态，说明它对这个元组持什么锁或是不是更新者；状态不同，处理方式也不同。
- 以为成员可以原地追加：不可以。扩展会读出旧成员、筛掉失效的、再创建一条新的 MXID；旧 MXID 的成员集合永远不变，等待旧 MXID 的读者不会看到它悄悄变化。
- 以为成员个数单独存着：不是，是两个相邻 MXID 的 offset 之差算出来的。
- 以为同一个 MXID 里可以有两个更新者：非法。创建时检查，多于一个更新型成员直接报错。
- 以为 `MultiXactIdIsRunning` 查的是「成员是否已提交」：它查的是「是否还在运行」。已提交的更新者仍会在成员列表里被读到，只是不算运行中。
- 以为只含锁的 MXID 与普通的完全一样处理：`isLockOnly` 时，若它早于自己的可见水位，可以不查 SLRU 直接判定为已失效。
- 以为创建 MXID 就是加一：它同时要分配成员偏移、保证两张 SLRU 的页存在、写 WAL 与两页，并在这期间挡住 checkpoint。
- 以为本地缓存是共享的：它是每个后端私有的；别的事务创建的相同集合不在你的缓存里，你会新建一个 MXID —— 这正是源码注释承认的「边角情形不值得去查」。
- 以为 `oldestMultiXactId` 会随创建更新：它由 vacuum 推进，表示「还可能被引用」的下界，不是分配器的下一个值。
- 以为 SLRU 页锁可以同时拿两把：代码明确避免同时持有两个 bank 锁，换页时先放后拿。

## 关键取舍


- **成员集合只追加为新 MXID，不原地扩展（源码事实）**：`MultiXactIdExpand` 读旧成员后筛除已无意义成员并建新集合，避免另一代码路径等待原 MXID 期间成员悄悄变更。替代为原地更新需为每次读取/等待增加成员版本同步与竞争控制。
- **offset 与 member 分区存储（源码事实）**：offset 表按 MXID 定位成员区间，member 区只顺序保存成员记录；取成员需要访问两类 SLRU，增加一次元数据查找，但避免每个 MXID 预留固定大小成员槽，成员数量可变。
- **本地缓存按集合复用 MXID（源码事实）**：缓存命中可减少重复 WAL、SLRU 写与 MXID 消耗；缓存不是持久真相，未命中仍要写入日志/SLRU。若为发现全局重复定义而扫描磁盘，会增加创建热路径开销，源码注释说明边缘情况下不值得。
- **读取路径用水位保护而非长期持有全局截断锁（源码事实）**：记录 oldest visible 水位后，截断方可安全确定页是否仍可能被读取；代价是维护额外 per-backend 状态并在事务结束清理。无保护直接允许并发截断可让成员读取访问已删除页。

- **成员集合只追加为新 MXID，不原地扩展（源码事实）**：`MultiXactIdExpand` 读旧成员后筛除已无意义成员并建新集合，避免另一代码路径等待原 MXID 期间成员悄悄变更。替代为原地更新需为每次读取/等待增加成员版本同步与竞争控制。
- **offset 与 member 分区存储（源码事实）**：offset 表按 MXID 定位成员区间，member 区只顺序保存成员记录；取成员需要访问两类 SLRU，增加一次元数据查找，但避免每个 MXID 预留固定大小成员槽，成员数量可变。
- **本地缓存按集合复用 MXID（源码事实）**：缓存命中可减少重复 WAL、SLRU 写与 MXID 消耗；缓存不是持久真相，未命中仍要写入日志/SLRU。若为发现全局重复定义而扫描磁盘，会增加创建热路径开销，源码注释说明边缘情况下不值得。
- **读取路径用水位保护而非长期持有全局截断锁（源码事实）**：记录 oldest visible 水位后，截断方可安全确定页是否仍可能被读取；代价是维护额外 per-backend 状态并在事务结束清理。无保护直接允许并发截断可让成员读取访问已删除页。
- **成员页按 20 字节一组打包**：4 字节标志加 4 个 xid。每页浪费 12 字节，但避免了对齐问题、省去单独的状态数组。
- **创建期间用 DELAY_CHKPT_START 挡住 checkpoint**：换来「WAL 与 SLRU 页不会在中间被切开刷出」的一致性，代价是这期间 checkpoint 要等创建者退出关键段。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/multixact.c` | `MultiXactIdCreate` | 将两名事务成员与状态交给集合创建路径 |
| `src/backend/access/transam/multixact.c` | `GetMultiXactIdMembers` | 校验有效 MXID 范围并从 offset/member SLRU 重建成员集合 |
| `src/backend/access/transam/multixact.c` | `MultiXactIdIsRunning` | 检查成员是否属于当前事务或 procarray 中仍运行的事务 |

| `src/backend/access/transam/multixact.c` | `MultiXactIdCreate` | 由两个成员创建（封装到 FromMembers） |
| `src/backend/access/transam/multixact.c` | `MultiXactIdExpand` | 读出旧成员、筛除失效、建新集合 |
| `src/backend/access/transam/multixact.c` | `MultiXactIdCreateFromMembers` | 查缓存、分配、写 WAL 与 SLRU |
| `src/backend/access/transam/multixact.c` | `RecordNewMultiXact` | 写 offset 页与 member 页（redo 也复用） |
| `src/backend/access/transam/multixact.c` | `GetMultiXactIdMembers` | 读偏移与成员，填充本地缓存 |
| `src/backend/access/transam/multixact.c` | `MultiXactIdIsRunning` | 判断是否还有成员在运行 |
| `src/backend/access/transam/multixact.c` | `GetNewMultiXactId` | 分配 MXID 与成员偏移，防环绕检查 |
| `src/backend/access/transam/multixact.c` | `MultiXactShmemInit` | 共享状态与本地缓存的初始化 |

## 与主核 / AI 的关系


暂无直接对应。多持有者 tuple 状态集合可作概念参照，但不可与普通锁表或主核事务状态表混为一谈。

MultiXact 展示了一种「把一组值压成一个句柄」的做法：句柄是定长的，内容存到旁路的结构里，内容不可变，要改就换新句柄。这带来两个好处：引用它的地方（元组头）不必变长；读者拿到的内容永远自洽。代价是句柄空间要单独管理环绕与回收，且创建新句柄需要写日志并保证持久。

## 参考


- [PostgreSQL 文档：多事务](https://www.postgresql.org/docs/current/routine-vacuuming.html#VACUUM-FOR-MULTIXACT-WRAPAROUND) —— 支撑 MultiXact 与 wraparound/维护关系。
- [PostgreSQL 官方源码：multixact.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/multixact.c) —— 支撑成员创建、offset/member 存储、读取和运行状态判断。
- [PostgreSQL 官方源码：multixact.h](https://github.com/postgres/postgres/blob/master/src/include/access/multixact.h) —— 支撑成员状态枚举和持久化记录结构。

- [PostgreSQL 官方文档：例程清理与 MultiXact 回卷](https://www.postgresql.org/docs/current/routine-vacuuming.html)
- [PostgreSQL 官方文档：显式锁定](https://www.postgresql.org/docs/current/explicit-locking.html)
- [PostgreSQL 源码：multixact.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/multixact.c)
- [PostgreSQL 源码：multixact_internal.h](https://github.com/postgres/postgres/blob/master/src/include/access/multixact_internal.h)

