---
project: postgres
feature: ssi-predicate-locks
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/lmgr/predicate.c
    symbols: [CheckForSerializableConflictOut, CheckForSerializableConflictIn, PredicateLockRelation]
---

# SSI 谓词锁与冲突检测

<figure class="wiki-viz" data-viz="postgres-a04-ssi-predicate-locks" data-kind="flow-chart" data-title="SSI 与谓词锁：SIREAD、冲突图与危险结构"></figure>

## 一句话职责

SSI 谓词锁记录可串行化事务读过的数据范围，并据此发现可能破坏串行化顺序的读写依赖。

## 先讲个场景

两个可串行化事务同时跑：事务 A 先 SELECT COUNT(*) 数了一遍订单表，事务 B 随后往订单表 INSERT 一行，然后 B 提交，A 也提交。若没有额外机制，这两个事务看上去都成功，但合起来的结果等同于「先跑 B 再跑 A」或「先跑 A 再跑 B」都说得通 —— 只是 A 从没见过 B 的那一行。这就是写偏斜（write skew）：快照隔离允许它，可串行化不允许。
SSI 的做法不是让读阻塞写（那样并发性全没了），而是**事后检测**：给 A 记一个「读过订单表（以及读过的那些行的范围）」的痕迹，B 写时查一下有没有人读过这里。有，就记一条依赖边。当出现危险的形状 —— 两个边连成一个「枢纽」且被指向的一方先提交 —— 就中止其中一个事务。
这页讲的就是这条路径的实现：谓词锁（SIREAD）、冲突图（rw 依赖）、以及提交前后那些检查与清理。

还有一个常被误解的地方：SSI 不是在读的时候就决定「谁该死」，而是**在冲突图里看到危险结构时**才决定。这个「事后」的性质使它总能走完而不阻塞任何读，但代价是被中止的事务往往已经做了很多工作，应用只好重试。

## 数据结构长什么样

### `SERIALIZABLEXACT`：每个可串行化事务一张小卡片

`SERIALIZABLEXACT` 在共享内存 `PredXact` 的数组里，字段不多但都关键：`vxid`、`prepareSeqNo` / `commitSeqNo`（提交顺序的两段编号，不是严格顺序，用了它就得往保守方向判）、`outConflicts` / `inConflicts` 两条冲突边链表、`predicateLocks`（本事务持有的 SIREAD 链表）、`finishedLink` / `xactLink` 两个链表节点、`possibleUnsafeConflicts`（只读事务用）、`topXid`、`xmin`、`flags`、`pid`、`pgprocno`。

`flags` 是一堆位：`SXACT_FLAG_COMMITTED`、`SXACT_FLAG_PREPARED`、`SXACT_FLAG_ROLLED_BACK`、`SXACT_FLAG_DOOMED`、`SXACT_FLAG_CONFLICT_OUT`、`SXACT_FLAG_READ_ONLY`、`SXACT_FLAG_RO_SAFE`、`SXACT_FLAG_SUMMARY_CONFLICT_IN/OUT` 等等。注释特别提醒：`SxactIsCommitted` 蕴含 `SxactIsPrepared`，因为 PREPARED 位在提交后不会清。

### 谓词锁的三种对象与两级表

- **`PREDICATELOCKTARGETTAG`**：四个 32 位字段，`dbOid`、`relId`、块号、偏移。用 `SET_PREDICATELOCKTARGETTAG_RELATION` / `_PAGE` / `_TUPLE` 三个宏分别填。粒度就在「填到第几个字段」上。
- **`PREDICATELOCKTARGET`**：哈希表项，`tag` 做键，`predicateLocks` 是挂在这个目标上的所有谓词锁组成的链表。
- **`PREDICATELOCK`**：键是 `PREDICATELOCKTAG{ myTarget, myXact }` 两个指针，带 `targetLink` 与 `xactLink` 两个链表节点、一个 `commitSeqNo`。
- **`RWConflictData`**：冲突边节点，挂在 `reader->outConflicts` 与 `writer->inConflicts` 上，两边各有一个链接。
- **`LOCALPREDICATELOCK`**：本地哈希表的项，`held` 与 `childLocks` 两个字段 —— 仅供提升粒度用的优化数据，不加锁、允许与共享表略有偏差。
- **`PredXactListData`**：`availableList` / `activeList`、`SxactGlobalXmin` 与它的计数、`WritableSxactCount`、`LastSxactCommitSeqNo`、`CanPartialClearThrough`、`HavePartialClearedThrough`、`OldCommittedSxact`（旧提交的「哑」事务）。

### 三个哈希表与一个 SLRU

`PredicateLockTargetHash` 与 `PredicateLockHash` 都存在共享内存里，都按 `NUM_PREDICATELOCK_PARTITIONS` 分区（分区锁取 `MainLWLockArray` 的一段）。前者装 `PREDICATELOCKTARGET`，后者装 `PREDICATELOCK`；二者用同一个分区号 —— 注释说这样「目标和它的锁在同一把锁下」。

`SerializableXidHash` 是第三张表：键是 XID，值是 `SERIALIZABLEXID{ tag, myXact }`，也就是「这个事务号对应哪张 SERIALIZABLEXACT 卡片」。事务第一次拿到 XID 时由 `RegisterPredicateLockingXid` 插进去。

已提交、已经没有并发读者关心的旧事务被推进 SLRU（`pg_serial`，`SerCommitSeqNo` 一个值一项），用它把「老事务的提交顺序」记下来，供 `SerialGetMinConflictCommitSeqNo` 查询。

### 两个事务池

`PredXact` 有一个 `availableList` 与一个 `activeList`，`SERIALIZABLEXACT` 在二者之间来回搬（`CreatePredXact` / `ReleasePredXact`）；已提交但还可能有关的挂在 `FinishedSerializableTransactions` 链表上，按提交顺序排，`ClearOldPredicateLocks` 从表头开始清。

### 大小怎么算

`NPREDICATELOCKTARGETENTS()` 是 `max_predicate_locks_per_xact × (MaxBackends + max_prepared_xacts)`；锁表容量取其两倍（注释：平均一个目标被两个事务锁）；`SERIALIZABLEXACT` 的数组容量是 `(MaxBackends + max_prepared_xacts) × 10`；冲突节点的池子再取五倍。三个数都是「按经验乘一个系数」定死的。

### 锁的「两条链」为什么要两条

一条链让「按目标查」只走目标本身：某个页上现在有哪些事务留了 SIREAD 锁，从那里扫一遍就能找到所有读者。另一条链让「按事务查」不用遍历整张哈希表：一个事务结束时要清自己的全部锁，顺着 `xactLink` 走就行。两条链共享同一个节点（`PREDICATELOCK` 里两个 `dlist_node`），删一处即两处同时摘除。

`LOCALPREDICATELOCK` 那张本地表是纯优化：它记录 `held`（自己有没有这个锁）与 `childLocks`（有多少子锁挂在它下面），用途只是判断何时该把粒度提升。它不加锁、也允许与共享表有偏差，源码注释明确说「对正确性没有影响，只影响提升的时机」。

## 机制是什么


PostgreSQL Serializable Snapshot Isolation (SSI) 以快照隔离执行事务，同时追踪读写冲突，识别危险结构并在必要时中止事务。谓词锁是 SIREAD 读痕迹，不像常规锁那样阻止写操作；它用于之后发现 rw-antidependency。锁粒度可从 tuple/page 提升到 relation，以限制跟踪开销。谓词锁也不能消除所有业务层重试：应用须处理 serialization failure。

该机制只为 SERIALIZABLE 事务提供串行化保证，不替代常规锁管理器的互斥/阻塞职责，也不负责一般 MVCC 元组可见性。

PostgreSQL Serializable Snapshot Isolation (SSI) 以快照隔离执行事务，同时追踪读写冲突，识别危险结构并在必要时中止事务。谓词锁是 SIREAD 读痕迹，不像常规锁那样阻止写操作；它用于之后发现 rw-antidependency。锁粒度可从 tuple/page 提升到 relation，以限制跟踪开销。谓词锁也不能消除所有业务层重试：应用须处理 serialization failure。

该机制只为 SERIALIZABLE 事务提供串行化保证，不替代常规锁管理器的互斥/阻塞职责，也不负责一般 MVCC 元组可见性。谓词锁模块自己的一套哈希表、锁与事务卡片，与常规锁管理器（lock.c 的 LOCK / PROCLOCK）完全分开 —— 两者共享的只有 `MainLWLockArray` 里的一段分区锁。

再强调一遍它「事后」的性质：SSI 并不在读的时候就知道谁该回滚，而是在冲突图里出现危险结构时才做决定。所以它从不阻塞读，代价是可能中止一个本来只是有点「接近危险」的事务。

## 怎么实现的


读取路径通过 predicate lock 接口记录访问范围。`PredicateLockRelation` 对整关系登记 SIREAD 锁；更细粒度读由同一模块接口追踪。内存紧张或锁数量达到阈值时，粒度可向更粗对象合并，宁可增加保守冲突也避免无限增长。

读取侧调用 `CheckForSerializableConflictOut`：当表访问方法读到一条已被修改的元组时，它把创建或修改该版本的事务 XID 传进来，本函数判断对方是否也是可串行化事务且与本事务重叠（彼此看不到对方的写），若是就记下一条冲突出边。

写侧调用 `CheckForSerializableConflictIn`：本事务正在写入这条元组，函数检查其他可串行化事务是否已在关系、页或元组粒度上留下谓词锁，若有就记下一条冲突入边。两侧共同维护依赖图与冲突边，重点判断是否形成危险的连续读写反依赖结构；发现危险结构后，结合事务提交/可撤销状态选择牺牲者，避免可能产生不可串行化结果。

SIREAD 锁在事务提交后可能需要保留，直到与之并发的事务完成，因为后者稍后提交的写仍可能证明依赖关系。清理与代际状态使其生命周期长于单次语句。该过程是保守检测：可能中止本可序列化的事务；这是避免错误接受的代价。

读取路径通过 predicate lock 接口记录访问范围。`PredicateLockRelation` 对整关系登记 SIREAD 锁；更细粒度读由同一模块接口追踪。内存紧张或锁数量达到阈值时，粒度可向更粗对象合并，宁可增加保守冲突也避免无限增长。

读取侧调用 `CheckForSerializableConflictOut`：当表访问方法读到一条已被修改的元组时，它把创建或修改该版本的事务 XID 传进来，本函数判断对方是否也是可串行化事务且与本事务重叠（彼此看不到对方的写），若是就记下一条冲突出边。

写侧调用 `CheckForSerializableConflictIn`：本事务正在写入这条元组，函数检查其他可串行化事务是否已在关系、页或元组粒度上留下谓词锁，若有就记下一条冲突入边。两侧共同维护依赖图与冲突边，重点判断是否形成危险的连续读写反依赖结构；发现危险结构后，结合事务提交/可撤销状态选择牺牲者，避免可能产生不可串行化结果。

SIREAD 锁在事务提交后可能需要保留，直到与之并发的事务完成，因为后者稍后提交的写仍可能证明依赖关系。清理与代际状态使其生命周期长于单次语句。该过程是保守检测：可能中止本可序列化的事务；这是避免错误接受的代价。

入口 `GetSerializableTransactionSnapshot` 还有一个特殊分支：`READ ONLY DEFERRABLE` 事务（`XactReadOnly && XactDeferrable`）走 `GetSafeSnapshot`，它会等一个安全快照 —— 等所有并发可写事务结束，成功后直接释放全部谓词锁，之后这个事务就再也不用做 SSI 检查了。

## 一次操作里数据怎么变

### 一次读取留下 SIREAD

`PredicateLockAcquire(targettag)` 三步：本地表里没有、没有被更粗的锁覆盖，才 `CreatePredicateLock` 进共享哈希表；随后 `CheckAndPromotePredicateLockRequest` 沿父链逐级累加 `childLocks`，一旦某个父的计数超过 `MaxPredicateChildLocks`（按 `max_predicate_locks_per_relation` / `max_predicate_locks_per_page` 算），就把粒度提升到那个父。提升成功后会把更细的子锁删掉（`DeleteChildTargetLocks`）。

### 一次「写方发现冲突」

`CheckForSerializableConflictIn(relation, tid, blkno)` 从细到粗对 `targettag` 依次查：先元组（若给了 tid）、再页（若给了块号）、最后关系。每层都调 `CheckTargetForConflictsIn`：拿分区锁的共享锁，查 `PredicateLockTargetHash`，找不到就返回；找到了就遍历 `target->predicateLocks`，对每个属于别人且未被判死刑的锁，置 `FlagRWConflict(对方, 我)`。如果锁的是自己的 SIREAD，就在合适的时机删掉（`!IsSubTransaction()` 时），因为自己写这个元组之后不再需要它。

### 一次「读方发现写」

`CheckForSerializableConflictOut(relation, xid, snapshot)`：先看 `SxactIsDoomed`，是则报错；自己的 top xid 跳过；用 `SerializableXidHash` 找修改者的 `SERIALIZABLEXACT`；找不到就去 `SerialGetMinConflictCommitSeqNo(xid)` 查已提交旧事务的 SLRU。然后判断 `XidIsConcurrent(xid)`（用快照的 xmin/xmax/xip），不并发就没有冲突。最后 `FlagRWConflict(我, 对方)`。

`FlagRWConflict` 先调 `OnConflict_CheckForSerializationFailure(reader, writer)`：若这次加边形成危险结构，立刻 `ereport(ERROR)` 或在对方标记 `DOOMED`；返回后才真正 `SetRWConflict` 往两条链表上各挂一个节点。

### 一次提交流程上的三个检查点

1. 写一个元组之前，`CheckForSerializableConflictIn` 查别人的 SIREAD —— 这是「我写到了你读的地方」。
2. 读到别人改过的元组时，`CheckForSerializableConflictOut` 查对方是否并发 —— 这是「我读到了你写的地方」。
3. 提交前 `PreCommit_CheckForSerializationFailure` 拿排他锁遍历自己的 `inConflicts`，看「入边指向的事务」是否还有出边回到我（或指向别的写事务），从而发现两跳的危险结构。

前两个是加边，第三个是在**提交这个时刻**再确认一遍形状。三步之外，事务启动时还会登记 `SxactGlobalXmin`，结束时由 `ReleasePredicateLocks` 更新 `SxactGlobalXminCount`，清零时调 `SetNewSxactGlobalXmin` 重新找最小的 xmin。

### 一次「被选中当牺牲品」

`OnConflict_CheckForSerializationFailure(reader, writer)` 在三种结构下判定 `failure`：writer 已提交且带出边；writer 的某条出边指向一个已提交（或已 prepare）的 T2，且 T2 比双方都早；reader 的某条入边来自某个 T0 且 reader 是个可写的已 prepare 事务。真发现结构时，若自己是 writer 或自己是 reader，就 `ereport(ERROR)` 立刻回滚；否则给对方打 `SXACT_FLAG_DOOMED`，它下次检查时自己退出。

## 边界与常见误解

- 以为 SIREAD 会阻塞别人的写：它从不阻塞，只是被写方查到时报冲突。阻塞是常规锁（行锁）的事。
- 以为谓词锁能覆盖任意 SQL 谓词：粒度就三种（元组 / 页 / 关系），范围是关系与页级的保守覆盖，不建模任意表达式。
- 以为提交就能释放：已提交事务的谓词锁要留到所有并发可串行化事务结束，因此清理是滞后的。
- 以为 SSI 保证不会报错：它只保证不出现不可串行化结果；`serialization failure` 必须由应用重试。
- 以为只读事务永远免费：它们要参与 `possibleUnsafeConflicts` 的追踪，直到被证明 safe（或 DEFERRABLE 时等到一个安全快照）。
- 以为 `CheckForSerializableConflictIn` 只需要查最粗的粒度：它必须从细到粗都查，因为粒度提升之前旧锁可能还在更细的层级上。
- 以为 `DOOMED` 会立即生效：它只是一个标记，事务在下次冲突检查或提交时才看到并回滚。
- 以为 `prepareSeqNo` 是一条严格的全序：注释说这两个数加起来只够用来做保守判断，不能假定它是严格的提交顺序。
- 以为谓词锁哈希表只有一个：`PredicateLockTargetHash` 与 `PredicateLockHash` 是两张，分区的「号」由 tag 的哈希决定 —— 同一目标与它的锁总落在同一分区。
- 以为 `xip` 判断用到的事务一定是并发的：`XidIsConcurrent` 先看 xmin/xmax，落在两界之外的不算并发，于是不会记边。

## 关键取舍


SSI 不让读写冲突普遍阻塞，从而保留快照隔离的并发性，但支付冲突追踪和偶发回滚成本。若换成严格两阶段锁，冲突在执行时等待，长事务可能阻塞大量读写；SSI 通过事后依赖检测减少等待，但应用必须重试被中止事务，并接受保守误报。

- SSI 不让读写冲突普遍阻塞，从而保留快照隔离的并发性，但支付冲突追踪和偶发回滚成本。若换成严格两阶段锁，冲突在执行时等待，长事务可能阻塞大量读写；SSI 通过事后依赖检测减少等待，但应用必须重试被中止事务，并接受保守误报。
- 谓词锁只到元组/页/关系三级粒度：不做真正的谓词表达式建模，换来实现与内存可控，代价是范围读只能保守地锁在页或关系上。
- 谓词锁必须在内存里、按数量高估预算：共享内存里的目标表、锁表、事务卡片与边池都按连接数乘系数固定大小；超出时不增长而是报错让事务重试。
- 粒度提升用本地表做启发式计数：不加锁、允许轻微偏差，换来决定提升的时机不会成为共享热点。
- 只读事务有「安全快照」这条捷径：可以完全退出 SSI，代价是要么等（DEFERRABLE），要么仍要参与可能的冲突追踪。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/lmgr/predicate.c` | `PredicateLockRelation` | 关系粒度 SIREAD 登记 |
| `src/backend/storage/lmgr/predicate.c` | `CheckForSerializableConflictOut` | 读侧：读到他人修改版本时检查冲突出 |
| `src/backend/storage/lmgr/predicate.c` | `CheckForSerializableConflictIn` | 写侧：检查他人留下的谓词锁即冲突入 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/lmgr/predicate.c` | `PredicateLockRelation` | 关系粒度 SIREAD 登记 |
| `src/backend/storage/lmgr/predicate.c` | `PredicateLockAcquire` | 申请一个谓词锁并按需提升粒度 |
| `src/backend/storage/lmgr/predicate.c` | `CheckAndPromotePredicateLockRequest` | 沿父链累加计数、决定提升到哪一级 |
| `src/backend/storage/lmgr/predicate.c` | `CheckForSerializableConflictOut` | 读侧：读到他人修改版本时检查冲突出 |
| `src/backend/storage/lmgr/predicate.c` | `CheckForSerializableConflictIn` | 写侧：检查他人留下的谓词锁即冲突入 |
| `src/backend/storage/lmgr/predicate.c` | `PreCommit_CheckForSerializationFailure` | 提交前检查危险结构 |
| `src/backend/storage/lmgr/predicate.c` | `ReleasePredicateLocks` | 提交/回滚与安全快照的清理 |
| `src/include/storage/predicate_internals.h` | `SERIALIZABLEXACT` | 事务卡片的字段与标志位 |

## 参考


- [PostgreSQL 文档：可串行化隔离级别](https://www.postgresql.org/docs/current/transaction-iso.html#XACT-SERIALIZABLE)
- [Ports & Grittner, Serializable Snapshot Isolation in PostgreSQL](https://doi.org/10.14778/2367502.2367523)

- [PostgreSQL 官方文档：可串行化隔离级别](https://www.postgresql.org/docs/current/transaction-iso.html#XACT-SERIALIZABLE)
- [Ports & Grittner, Serializable Snapshot Isolation in PostgreSQL](https://doi.org/10.14778/2367502.2367523)
- [PostgreSQL 源码：predicate.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/lmgr/predicate.c)
- [PostgreSQL 源码：predicate_internals.h](https://github.com/postgres/postgres/blob/master/src/include/storage/predicate_internals.h)
- [PostgreSQL 源码：predicate.h](https://github.com/postgres/postgres/blob/master/src/include/storage/predicate.h)

## 与主核 / AI 的关系


SSI 的冲突图与范围读痕迹适合作为正确性分析案例；不能将 SIREAD 当作阻塞式行锁或模型提示缓存。

SSI 的冲突图与范围读痕迹适合作为正确性分析案例；不能将 SIREAD 当作阻塞式行锁或模型提示缓存。它的两个思路对任何并发系统都有借鉴意义：一是「读留下痕迹、写去反查」，二是「先记录依赖、最后统一判定」—— 这比在每个读写点上做全局判断便宜得多。

