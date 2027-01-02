---
project: rocksdb
feature: transaction
title: 悲观事务与锁管理
page_type: feature
schema_version: 2
refs:
  - path: utilities/transactions/transaction_base.cc
    symbols: [TransactionBaseImpl, TryLock, GetForUpdate, Put]
  - path: utilities/transactions/pessimistic_transaction.cc
    symbols: [PessimisticTransaction, PessimisticTransactionDB, TryLock]
---

<figure class="wiki-viz" data-viz="rocksdb-e02-transaction" data-kind="flow-chart" data-title="悲观事务与锁管理：TransactionBaseImpl 的私有写集与 PessimisticTransaction 的 TryLock"></figure>

## 一句话职责


把一组写入包成带锁、带快照、带保存点的事务，逐步加锁并校验快照后再提交到 DB。

在 KV 引擎之上叠一层可选的事务组件：公共层 TransactionBaseImpl 用 WriteBatchWithIndex 保存未提交写与保存点栈、用锁跟踪器记录已锁键；悲观层 PessimisticTransaction 通过 LockManager 做点锁或范围锁，按「加锁→取快照→校验快照→失败回滚锁」保证隔离，提交时把私有写集转成普通 WriteBatch 走 DB::Write。

## 先讲个场景

你在做一次转账：先从账户 A 扣款，再给账户 B 加款，两条写必须原子生效——别人不能在中间看到 A 扣了而 B 没加的状态。RocksDB 的 `TransactionDB` 提供 `BeginTransaction`：你调 `tx->Put("A", "900")`、`tx->Put("B", "1100")`，这两条暂时不写数据库，而是被追加到事务私有的一个带索引的批次里；你调用 `tx->Get("A")` 时能读到自己刚写的 `"900"`，因为读先查自己的批次、再查数据库。此时另一个事务若也来改 A，它会尝试对 A 加锁，加不上就等（或超时）；如果两个事务互相等待对方持有的锁，就会形成死锁被检测出来并中止其中一个。最后你调 `tx->Commit()`，两条写才作为一个批次进 WAL 与 MemTable，锁被释放。

这套「私有写集 + 锁 + 快照」的组合就是 RocksDB 的事务实现：它不改变引擎的存储结构，而是在 KV 引擎之上叠一层可选的组件。这一页讲悲观事务，即默认风格——写入前先加锁，读取要锁时用 `GetForUpdate`。

## 数据结构长什么样


### `TransactionBaseImpl` 的成员

`TransactionBaseImpl`（`utilities/transactions/transaction_base.h`）是策略无关的公共层，它持有：

- `WriteBatchWithIndex write_batch_`：事务的全部未提交写。它由一个按顺序记录写入的 `WriteBatch` 加一棵按 key 有序的索引（内部用跳表）组成，因而既能「按顺序取回写」用于提交，也能「按 key 查找」用于读自己。
- `std::vector<SavePoint> save_points_`：保存点栈；`SavePoint` 记录 `WriteBatchWithIndex` 内的偏移与锁计数等。
- `TrackedKeys tracked_locks_`：记录本事务已对哪些 key 加过锁、锁是否排他、`tracked_at_seq` 等。若使用点锁管理器，可查每个 key 的锁状态；范围锁管理器下只记「加过锁」的近似。
- `const Snapshot* snapshot_` 与 `SnapshotContext`：事务快照，首次需要时创建（惰性）。
- `TransactionDB* txn_db_`、`ColumnFamilyHandle*` 相关状态、`TransactionOptions txn_options_`、`TransactionState state_`、`TransactionID id_`。

### `TransactionOptions`

`include/rocksdb/utilities/transaction_db.h` 里的事务选项包括：`set_snapshot`（是否在开始事务时就取快照）、`lock_timeout`（默认 DB 级 `default_transaction_options`）、`deadlock_detect`、`deadlock_detect_depth`、`deadlock_timeout_us`、`max_write_batch_size`、`skip_concurrency_control`、`write_batch_track_timestamp_size` 等。`Initialize` 里把 `lock_timeout` 由毫秒转为微秒；`deadlock_timeout_us_ = std::min(txn_options.deadlock_timeout_us, lock_timeout_)`，注释明确「死锁检测必须先于锁超时触发」。

### `TrackedKeys` 与 `TrackedKeyInfo`

`TrackedKeys` 保存「这个 key 被本事务加过锁」。每条 `TrackedKeyInfo` 记着 `tracked_at_seq`（已知该 key 未被修改的序号上界）、是否已加排他锁、加锁次数等。它在 `TryLock` 里被查询（是否 `previously_locked`、是否需要 `lock_upgrade`），在 `TrackKey` 里被更新，在保存点回滚时按计数撤销。

### 锁管理器里的一把锁长什么样

点锁管理器按「列簇加键」定位到一个锁对象，这个对象记录谁以什么方式持有它、谁在排队等待。持有者用事务编号标识，方式分共享与排他两种；等待者排成一个队列，带优先级或先来先得的次序。当一个事务请求一个已被别人排他持有的键时，它进入等待队列挂起或等待超时；若是共享锁且现有持有者也是共享，则可以直接并行加入。死锁检测通过在每个事务的等待信息上维护的等待关系来发现环路——这正是为什么每个事务需要一个全局唯一的编号。

### 保存点里存的是什么

一个保存点只占很少几个数：它记下当时私有写集的字节长度（写集是一段按顺序追加的字节，保存点就是这段字节的长度位置）、被跟踪锁的计数，以及快照引用是否在保存点之后才建立。回滚到保存点时，写集被截断回那个长度，锁跟踪表中「在该保存点之后新加的锁」被释放，而此前的写与锁都保持不变。因为写集本身就是顺序字节，截断是常数时间，不需要逐条撤销写操作。

## 机制是什么


**RocksDB 核心是 KV 引擎，事务是可选的 `utilities/transactions/` 组件**。它定义在 `TransactionDB` 之上，提供 ACID 语义中的原子性、隔离性与（有限）持久性。

**分两层实现**：

- **`TransactionBaseImpl`**（`transaction_base.cc`）是策略无关的公共层：持有 `WriteBatchWithIndex`（写在事务私有索引里、未提交）、保存点栈、锁跟踪器 `tracked_locks_`、快照。它实现 `Put` / `Delete` / `Merge` / `Get` / `GetForUpdate` / `GetIterator`，这些方法都先 `TryLock` 再操作，并把写入追加到事务私有 batch。
- **`PessimisticTransaction`**（`pessimistic_transaction.cc`）在此之上加悲观锁、死锁检测、锁超时、prepare/commit 阶段。另外还有 `OptimisticTransaction` 与 `WritePreparedTxn` 变体。

**核心是「写自己的 batch，读自己的索引」**：事务对 key 的写入先进 `WriteBatchWithIndex`，读时先查自己 batch（未提交读自己的写）、再查 DB（带快照）。**这是事务语义在 KV 引擎上最自然的落地方式**。

**锁的粒度是「点锁」与「范围锁」**：`tracked_locks_->IsPointLockSupported()` 决定能否查点锁状态；否则退化为只记「是否加过锁」的近似。

**`TransactionOptions` 决定事务形态**：`lock_timeout`、`deadlock_detect`、`deadlock_detect_depth`、`max_write_batch_size`、`skip_concurrency_control`、`write_batch_track_timestamp_size`。`Initialize` 里 `lock_timeout_ = txn_options.lock_timeout * 1000`，未设置则回落到 DB 级默认；`deadlock_timeout_us_ = std::min(txn_options.deadlock_timeout_us, lock_timeout_)`——**注释「deadlock timeout should be lower than lock timeout」把「死锁检测必须先于锁超时触发」变成代码约束**。

**事务变体们共享公共层**：`OptimisticTransaction`、`WritePreparedTxn`、`WriteUnpreparedTxn` 都继承 `TransactionBaseImpl`，差异在锁策略与两阶段提交的实现方式。**「策略变体只覆盖差异」让公共层足够稳定**。

### 为什么「私有写集 + 锁 + 快照」三者缺一不可

`WriteBatchWithIndex` 让事务既能累积任意多条写、又能按 key 读到自己的写，并且只在提交时一次性转成普通批——这是原子性与「读自己写」的载体。锁让并发事务之间按 key 互斥，保证悲观事务的隔离性：写者持排他锁期间别人不能改同一键；读者用共享锁或 `GetForUpdate` 的排他锁。快照给事务一个稳定的读视图（默认取快照在第一次写或第一次读时惰性完成）。三者结合，才能做到「事务看见自己已写的、看不见别人未提交的、也不会在提交时把别人已改的数据覆盖掉」——这正是 `TryLock` 里「加锁后校验快照」那一步的作用。

## 怎么实现的



**`PessimisticTransaction::Initialize`（`pessimistic_transaction.cc`）分配事务 ID**：如果配置的 lock manager 支持范围锁，就用 `reinterpret_cast<TransactionID>(this)`（**对象地址当 ID，因为范围锁管理器自己按对象身份索引**）；否则 `GenTxnID()` 用全局 `std::atomic<TransactionID> txn_id_counter_.fetch_add(1)`。**「两种 ID 来源」说明范围锁管理器与点锁管理器对 ID 的语义要求不同**。

**`TryLock`是锁逻辑的核心**，流程很讲究：

1. `assert(!assume_tracked || !do_validate)` —— 两个参数不能同时为真；
2. `if (UNLIKELY(skip_concurrency_control_)) return s;` —— 跳过并发控制时可完全不加锁；
3. 查已跟踪锁状态：`previously_locked = status.locked`，并计算 `lock_upgrade = previously_locked && exclusive && !status.exclusive`；
4. 只在「没加过锁」或「需要升级」时才真正 `txn_db_impl_->TryLock(this, cfh_id, key_str, exclusive)`；
5. `SetSnapshotIfNeeded()` 惰性取快照；
6. 若需要校验快照，调用 `ValidateSnapshot(column_family, key, &tracked_at_seq)`——**校验必须在锁之后**（注释明确「This must be done after we locked the key」），否则会漏掉加锁瞬间的并发写；
7. 校验失败要回滚刚加的锁：若是升级就降级回共享锁，否则 `UnLock`。

**「加锁 → 校验快照 → 失败回滚锁」这个三步顺序是悲观事务的正确性骨架**。`tracked_at_seq` 记录「已知该 key 未被修改的最早序号」，作为后续同 key 重复加锁的免检提示（注释说明这是 heuristic，「only as a hint to avoid actual check for conflicts」）。

**`TrackKey`（在 `transaction_base.cc` 中由 `Put` / `GetForUpdate` 间接调用）** 把 key 与 `tracked_at_seq` 记入 `tracked_locks_`，并统计加锁次数——**为了让 `RollbackToSavePoint` 能判断「这个锁是不是本保存点内加的、能否安全释放」**。

**`Prepare()` / `Commit()`（第 591 / 682 行）** 把事务私有 batch 转成一次底层 `WriteBatch` 提交。`CommitBatch`负责把索引里的写入转成普通 batch；只有全部成功才把状态从 `STARTED` 推进。**两阶段的必要性在于：prepare 之后崩溃可以恢复已 prepare 的事务（WritePrepared 变体）**。

**保存点是栈**：`SetSavePoint` 压栈，`RollbackToSavePoint` 依据锁跟踪器的加锁计数撤销「本保存点内新增的锁」与写入。**「保存点与锁计数绑定」是回滚能精确到锁的原因**。

**`skip_concurrency_control_` 是一条捷径**：`TryLock` 首行 `if (UNLIKELY(skip_concurrency_control_)) return s;`——配置允许时完全不加锁，把并行控制交给调用方。**「把并发控制变成可关闭的能力」说明锁是可选组件而非内核必需**。

### 为什么范围锁管理器要用对象地址做事務 ID

点锁管理器按 `(column family, key)` 索引锁，事务 ID 只是一个用于识别持有者、检测等待图的整数，用全局原子计数器分配足够。范围锁管理器按区间索引锁，它需要把「事务」当作有身份的实体来比大小（用于检测环与排序），并且它的锁树节点按事务 ID 有序组织；用事务对象的地址作为 ID 可以保证唯一且稳定（事务存活期间地址不变）。`Initialize` 里 `if (lock_manager_->IsRangeLockSupported()) txn_id_ = reinterpret_cast<TransactionID>(this); else txn_id_ = GenTxnID();` 就是在两种管理器之间切换 ID 分配方式。

### `CommitBatch` 做了什么

`CommitBatch(WriteBatch* batch)` 的职责是：把 `write_batch_`（`WriteBatchWithIndex`）里的内容转成可提交的字节。若事务没有使用 WritePrepared 之类需要 prepare 的变体，这一步就是取 `GetWriteBatch()` 并复制/构造最终的 `WriteBatch`；若开启了带时间戳跟踪等选项，还会在提交批里附带提交时间信息。真正写入由 `Commit` 调 `PessimisticTransactionDB::Write` 完成，它还会在写入前做一次锁检查（确保本事务仍持有要写键的锁）并处理 `WriteOptions`。提交成功后 `Clear()` 清空写集、释放跟踪的锁。

### 多列簇与时间戳在事务路径上的处理

事务的许多接口都带一个列簇句柄参数（默认是默认列簇），锁的粒度因此是「列簇内的键」而不是全局的键：同一个键名在不同列簇里互不冲突，锁管理器也按列簇分别组织。若配置了带时间戳的列簇，私有写集中的写入与快照校验都需要考虑时间戳是否被跟踪这一选项，事务选项里为此专门有一个开关控制写批是否携带时间戳大小。提交时，写集转成普通批并连同写选项一起交给数据库的写入口；若事务处于两阶段提交的变体下，提交前还会先写一条带准备标记的记录，使崩溃恢复能够识别「已准备但未提交」的事务并把它重放或回滚。

## 一次操作里数据怎么变


### 两条 Put 到 Commit 期间，结构里各发生了什么

1. `BeginTransaction(write_opts, txn_opts)`：`PessimisticTransaction` 构造，`Initialize` 设置 `lock_timeout_`、`deadlock_timeout_us_`、分配事务 ID（范围锁管理器下用对象地址，否则 `GenTxnID()` 原子自增）。若选项要求，立即取快照。
2. `tx->Put("A", "900")`：`TransactionBaseImpl::Put` 调用 `TryLock(cfh, "A", /*exclusive=*/true)`：加排他锁、`SetSnapshotIfNeeded()`（若之前没有快照则现在取）、`ValidateSnapshot`（若无快照或假设无需校验则跳过）——成功后，把 `("A", "900")` 追加到 `write_batch_`。
3. `tx->Put("B", "1100")`：同上，对 B 加排他锁并追加写。
4. 此时 `tx->Get("A")` 返回 `"900"`：它先在 `write_batch_` 的索引里找到 "A" 的最新写入，直接返回；不会落到数据库，也不会看到别人的修改（如果别人改了 A，他在锁上就加不上）。
5. `tx->Commit()`：`CommitBatch` 把 `write_batch_` 里的写入按顺序转成一个普通 `WriteBatch`（`WriteBatchInternal` 的字节流），调 `txn_db_impl_->Write(write_opts, batch)`，这条路径就是普通写：分配序号、写 WAL、写 MemTable。成功后事务状态变为 `COMMITTED`，释放它持有的所有锁与快照。
6. 若中途 `Rollback()`：清空 `write_batch_`（丢弃未提交写）、释放锁、释放快照；数据库里从未出现过这些写。

### 死锁发生时数据怎样变化

事务 T1 持 A 的锁、请求 B；事务 T2 持 B 的锁、请求 A。T2 的 `TryLock` 在等 B 时（实际上在等 A 的持有者）触发了死锁检测（等待时间超过 `deadlock_timeout_us_`）：锁管理器检查等待图，发现 T1 → T2 → T1 成环，选定一个牺牲者（比如 T2）并返回 `Status::Busy` 或「检测到死锁」。T2 的 `Put` 收到错误，应用层回滚 T2：清空写集、释放 B 的锁；T1 的请求随即得到满足，继续执行。被牺牲方在数据库里没有留下任何修改。

### 读取一个被别人占着锁的键失败时

假设事务 T2 执行 `tx2->GetForUpdate("A")`，而事务 T1 已对 A 持有排他锁。T2 的 `TryLock` 在锁管理器里排队等待，等待超过 `deadlock_timeout_us_` 后触发一次死锁检测：如果检查未发现环路，就继续等待直到 `lock_timeout_` 到期，于是本次尝试以超时或忙的错误返回。T2 的这次 `GetForUpdate` 因此没有成功，既没有读到值，也没有在跟踪表里留下「已锁 A」的条目（因为加锁本身没成功）。应用层可以据此决定重试或回滚 T2。若锁最终在超时前被 T1 释放，T2 得到锁、按快照读到最新值，并在私有写集里没有任何新写入。

## 边界与常见误解


1. **「RocksDB 的事务和普通 WriteBatch 是两套写入路径」——不是。** `Commit` 最终只是把事务的写集变成普通 `WriteBatch` 走 `DB::Write`；原子性仍由批头序号区间与 WAL 保证。
2. **「事务的读总是看到最新值」——不是。** `Get` 先看自己的写集，再看数据库用事务快照（若已取），因此默认是可重复读；要锁定某键并读，用 `GetForUpdate`。
3. **「悲观事务每写一个键都要加锁」——可以通过选项关闭。** `skip_concurrency_control` 为真时 `TryLock` 直接返回成功，完全不加锁，由调用方负责并发控制。
4. **「加锁顺序无所谓」——有关系。** `TryLock` 先加锁、再校验快照；若校验发现冲突，必须回滚刚加的锁（升级的降级、新加的释放），否则会留下自己并不需要的锁阻塞别人。
5. **「死锁检测先于还是晚于超时无所谓」——有关系。** `deadlock_timeout_us_` 被约束为不大于 `lock_timeout_`，检测必须先触发。
6. **「事务失败后数据库里会残留部分写入」——不会。** 在 `Commit` 成功之前，所有写都只在 `write_batch_` 里；提交是一整批 `WriteBatch`，要么全进要么因错误都不进。

7. **「事务的锁在 Commit 之后还留着」——不会。** 提交成功、回滚、以及事务对象析构时都会释放本事务持有的全部锁并清空写集；只有显式保存点且未回滚的情况下，早先取得的锁会保留到事务结束。
8. **「范围锁下每个点锁的查询结果都是精确的」——不是。** 范围锁管理器不支持按点查询锁状态，跟踪表只能记「这个键被本事务加过锁」这一近似信息；需要精确点锁状态的代码必须确认当前使用的是点锁管理器。

## 关键取舍


**源码事实：** `utilities/transactions/pessimistic_transaction.cc` `std::atomic<TransactionID> PessimisticTransaction::txn_id_counter_(1)`， `GenTxnID`， `Initialize` 在范围锁管理器下用 `reinterpret_cast<TransactionID>(this)` 否则 `GenTxnID()`， `TryLock` 含 `assert(!assume_tracked || !do_validate)`、`UNLIKELY(skip_concurrency_control_)` 短路、`lock_upgrade` 计算、`SetSnapshotIfNeeded()`、`ValidateSnapshot`（注释「This must be done after we locked the key」）与失败时的锁回滚， `CommitBatch`、 `Prepare`、 `Commit`。`utilities/transactions/transaction_base.cc` 定义 `TransactionBaseImpl` 的 `TryLock` / `GetForUpdate` / `Put`。

**架构推论：** 「事务写私有 batch、读私有索引」把未提交写与已提交数据隔离，**隔离性来自数据结构而非锁粒度**。

**架构推论：** 「加锁后才校验快照」是悲观锁的正确顺序，**顺序一错就会出现写丢失**。

**架构推论：** 「范围锁用对象地址当 ID」说明锁管理器需要与事务生命周期绑定的身份，**ID 语义取决于锁管理器的索引方式**。

**架构推论：** 「保存点绑定锁计数」让回滚精确到锁，**副作用必须可逆登记**。

**而有一处主核明显更强：「事务可见性可查询与可裁决」。** 主核的 `txn/mvcc.c` 用 `xmin/xmax` 与事务快照表支撑可见性判断，并能通过系统视图回答「哪些事务在等锁、谁阻塞谁」；RocksDB 的锁跟踪是事务私有的，**全局等待图只在死锁检测时临时构造，没有常驻可查询的锁视图**（对比主核 `common/lockstat.c`）。

对 agent 工程最直接的价值有五条。其一，**「写私有缓冲、读合并视图」**：agent 的未提交计划与已生效状态分开。其二，**「先加锁后校验」**：并发修改要先获取互斥再验证版本。其三，**「失败要回滚已获取的资源」**：锁、租约、临时文件都要能撤销。其四，**「副作用可逆登记」**：回滚精确度来自登记粒度。其五，**「等待关系要可查询」**：agent 的多任务阻塞链要能可视化。

### 悲观与乐观：什么时候才该加锁

悲观事务在写入前就加锁，优点是冲突早发现、提交时几乎不会失败，适合写冲突频繁的场景；代价是锁表内存、等待与死锁检测的开销，以及长事务持有锁阻塞他人的风险。乐观事务则不加写锁，写入只进私有写集，提交时用快照校验有没有冲突，冲突则提交失败由应用重试——适合冲突少、希望不加锁的场景。二者共享公共层，只是在「什么时候检测冲突」这一点上做出了相反的选择。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `utilities/transactions/transaction_base.cc` | `TransactionBaseImpl` | 策略无关的事务公共层 |
| `utilities/transactions/transaction_base.cc` | `TryLock` | 锁状态查询与加锁委托 |
| `utilities/transactions/transaction_base.cc` | `GetForUpdate` | 读并加写锁 |
| `utilities/transactions/transaction_base.cc` | `Put` | 写入事务私有 batch |
| `utilities/transactions/pessimistic_transaction.cc` | `PessimisticTransaction` | 悲观事务（锁 + 死锁检测） |
| `utilities/transactions/pessimistic_transaction.cc` | `PessimisticTransactionDB` | 事务型 DB 实现 |
| `utilities/transactions/pessimistic_transaction.cc` | `TryLock` | 加锁、快照校验与失败回滚 |

### 符号与文件对应

- `utilities/transactions/transaction_base.h` / `transaction_base.cc`：`TransactionBaseImpl`（`Put`、`Delete`、`Merge`、`Get`、`GetForUpdate`、`TryLock`、`Callback` …）、`SavePoint`、`TrackedKeys`。
- `utilities/transactions/pessimistic_transaction.h` / `.cc`：`PessimisticTransaction`（`Initialize`、`TryLock`、`GetForUpdate`、`Commit`、`Prepare`、`CommitBatch`）、`PessimisticTransactionDB`。
- `utilities/transactions/write_batch_with_index.h`：`WriteBatchWithIndex` 的定义。
- `utilities/transactions/lock/lock_manager.h`、`lock/point_lock_manager.cc`、`lock/range_tree_lock_manager.h`：`LockManager` / `RangeLockManager`。
- `include/rocksdb/utilities/transaction_db.h`：`TransactionOptions`、`TransactionDB`、`Transaction` 接口。

## 参考



- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [PessimisticTransaction 源码](https://github.com/facebook/rocksdb/blob/main/utilities/transactions/pessimistic_transaction.cc)
- [RocksDB Wiki: Transactions](https://github.com/facebook/rocksdb/wiki/Transactions)
- [PostgreSQL 事务隔离文档](https://www.postgresql.org/docs/current/transaction-iso.html)

- [RocksDB Wiki：Transactions 概览](https://github.com/facebook/rocksdb/wiki/Transactions)
- [RocksDB Wiki：由事务与快照隔离出发的说明](https://github.com/facebook/rocksdb/wiki/Transactions)
- [pessimistic_transaction.cc 源码](https://github.com/facebook/rocksdb/blob/main/utilities/transactions/pessimistic_transaction.cc)

- [RocksDB Wiki：事务、隔离级别与快照](https://github.com/facebook/rocksdb/wiki/Transactions)
- [RocksDB Wiki：两阶段提交与 WritePrepared 事务](https://github.com/facebook/rocksdb/wiki/Two-Phase-Commit-Implementation)
- [pessimistic_transaction.cc 源码](https://github.com/facebook/rocksdb/blob/main/utilities/transactions/pessimistic_transaction.cc)

## 与主核 / AI 的关系

RocksDB 的悲观事务与主核（多模态数据库内核 `engine/db/`）的 `txn/txn.c` + `txn/mvcc.c` + `common/latch.c` 在「**如何给一组操作加隔离与原子性**」上同构，但架构位置完全不同。

**「插件式事务 vs 内核内事务」是根本差异。** RocksDB 的事务在 `utilities/` 里，核心引擎甚至不知道事务的存在，事务靠「私有 WriteBatch + 锁跟踪器」模拟；主核的 MVCC 与 xid 是内核的一等公民，版本链与可见性判断在存储层内部。**插件式更灵活但语义受限，内核式更强但耦合更深**。

**「加锁后校验快照 vs MVCC 可见性判断」是第二种差异。** RocksDB 的 `TryLock` 必须在锁之后 `ValidateSnapshot`；主核不靠锁保证读已提交，而是靠版本链与 `xmin/xmax` 在读取时判断可见性——**前者是锁 + 校验，后者是无锁多版本**。

**「对象地址当事务 ID vs 显式 xid」是第三种差异。** RocksDB 在范围锁管理器下用 `reinterpret_cast<TransactionID>(this)`；主核显式传 xid 且要求「xid 必须显式传参，不得藏进共享对象」——**显式 ID 更利于日志、恢复与跨进程分析**。

**「保存点锁计数 vs 子事务/回滚点」是第四种差异。** 两者都要登记副作用，主核的纪律是「新入口必须成对 `latch_lock()` / `latch_unlock()`」，让锁生命周期可静态检查。

**而有一处主核明显更强：「全局锁与等待关系可查询」。** 主核有 `common/lockstat.c` 的锁等待统计与系统视图，能回答「谁在等谁、等了多久」；RocksDB 的锁跟踪是事务私有的，**全局等待图只在死锁检测时构造一次，不常驻、不可查询**——对 agent 而言这是关键差距：**多任务卡住时无法回答「谁阻塞了谁」**。

对 agent 工程最直接的价值有五条。其一，**「写私有缓冲、读合并视图」**：未提交计划与已生效状态分开。其二，**「先获取互斥后校验版本」**：并发修改的正确顺序。其三，**「失败回滚已获资源」**：锁、租约、临时文件可撤销。其四，**「副作用可逆登记」**：回滚精度来自登记粒度。其五，**「等待关系可查询」**：阻塞链要可可视化。
