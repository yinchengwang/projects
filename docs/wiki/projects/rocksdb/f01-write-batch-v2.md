---
project: rocksdb
feature: write-batch-v2
title: "RocksDB WriteBatch：12 字节头（sequence 8 + count 4）加变长 Op 记录；WriteBatchInternal 的 SetSequence 与 InsertInto 把一整批按 op 逐条打进 MemTable"
page_type: feature
schema_version: 2
refs:
  - path: db/write_batch.cc
    symbols: [WriteBatch, WriteBatchInternal, Handler, MemTableInserter, Iterate, InsertInto, Count, SetCount, Sequence, SetSequence, GetFirstOffset, Clear, Put, Delete, DeleteRange, SingleDelete, Merge, PutCF, DeleteCF, SingleDeleteCF, DeleteRangeCF, MergeCF, PutCFImpl, MaybeAdvanceSeq, SeekToColumnFamily, PostProcess, entry, kTypeValue, kTypeDeletion, kTypeSingleDeletion, kTypeMerge, kTypeBeginPrepareXID, kTypeEndPrepareXID, kTypeCommitXID, kTypeRollbackXID, kTypeNoop, ColumnFamilyMemTables, WriteThread, Writer, WriteGroup, SequenceNumber, rep_]
---

# RocksDB WriteBatch

<figure class="wiki-viz" data-viz="rocksdb-f01-write-batch" data-kind="flow-chart" data-title="RocksDB WriteBatch：12 字节头 + 变长 Op 记录与序号分配"></figure>

## 先讲个场景

你要把三条修改原子地写进数据库：先 `Put("key","v1")`，再 `Delete("key")`，`Put("key","v2")`。所谓「原子」意味着对读者来说只有「这三条都生效」或「都没生效」两种可见结果，不会断在中间。RocksDB 的做法是在内存里把它攒成一个 `WriteBatch`：一串按顺序排好的操作记录，加一个头（放序号与条数）。写的时候整批一次写进日志，再逐条打进 MemTable；每条记录拿到的序号是「批头序号 + 自己在批内的下标」。

所以 `WriteBatch` 是「一条变长的记录流」：头定长 12 字节，后面每条 op 各自说明自己多长。

把一个批次当成一场运动来看更清楚。你在代码里一次面连调三个 `Put`/ `Delete`，它们不是三次独立写，而是被先造成一个 `WriteBatch` —— 一段带头的字节串；然后整体一次交给 `DB::Write`。对于后面的流水线，这个批次只是 `Slice`（指针 + 长度），既不知道它里面几条 op、也不知道它是不是一个事务。

这就是为什么批次的编码形式很关键：它要能被当作不透明的字节串写进日志、也要能被逐条读出来撞进内存表。

## 一句话职责

- `WriteBatch::rep_` 是一段字节串：前 8 字节是 `sequence`，接下来 4 字节是 `count`，其后是 `count` 条变长 op 记录。
- `WriteBatchInternal` 是一组静态函数：`Sequence`/`SetSequence`/`Count`/`SetCount`/`GetFirstOffset` 读写头，`InsertInto` 把整批交给一个 `MemTableInserter` 逐条 Handler。
- 每条 op 的「类型」是第一个字节（`kTypeValue`、`kTypeDeletion`、`kTypeSingleDeletion`、`kTypeMerge` 等）；列簇相关的类型后面还带一个 `varint32` 的 `column_family_id`。

- 它同时是“一批修改”的表达和“序列号分配”的承载：头里存一个基准序号，每条 op 不再带序号。
- 它是一段可以原样写进 WAL 、原样被 `Iterate` 解析的紧凑字节，不存在“对象空间”与“字节空间”的两套表示。

## 机制是什么

### 头部布局（文件开头的注释就是规范）

`db/write_batch.cc` 顶部的注释把 `rep_` 的布局写死了：

    WriteBatch::rep_ :=
      sequence: fixed64
      count: fixed32
      data: record[count]

也就是头 12 字节（`kHeader`）；`GetFirstOffset` 就返回 `WriteBatchInternal::kHeader`。每条 record 的开头是一个 `kType*` 字节，后面跟 `varstring`——`varint32` 长度 + 字节。已知的类型有十余种：`kTypeValue`、`kTypeDeletion`、`kTypeSingleDeletion`、`kTypeRangeDeletion`、`kTypeMerge`，各自的「列簇版」（`kTypeColumnFamilyValue` 等，带 `column_family_id` 的 varint32），还有预处理事务的 `kTypeBeginPrepareXID`/`kTypeEndPrepareXID`/`kTypeCommitXID`/`kTypeRollbackXID`、`kTypeNoop` 等。

### 读写头的四个函数

- `Count(b)` = `DecodeFixed32(b->rep_.data() + 8)`；
- `SetCount(b, n)` = `EncodeFixed32(&b->rep_[8], n)`；
- `Sequence(b)` = `DecodeFixed64(b->rep_.data())`；
- `SetSequence(b, seq)` = `EncodeFixed64(b->rep_.data(), seq)`。

注意这四条**不检查** `b` 能不能写：`SetSequence` 要求 `rep_` 里已经排好了 12 字节头。

### 写一条 op 的接口

对外是 `WriteBatch::Put(column_family, key, value)`，内部落到 `WriteBatchInternal::Put(b, cf, key, value)`；它把 `kTypeValue`（或列簇版）字节写进 `rep_`，再写 `PutLengthPrefixedSlice(key)` 与 `PutLengthPrefixedSlice(value)`，最后 `SetCount(b, count + 1)`。`Delete` 只写类型字节与 key；`DeleteRange` 写两个 key；`Merge` 写 key 与 value；`SingleDelete` 写 key。`PutEntity`、`Delete` 等接口里还会检查默认列簇的 timestamp 尺寸是否一致（`GetColumnFamilyIdAndTimestampSize`）。

### Iterate 怎么把字节读回 op

`WriteBatch::Iterate(Handler* handler)` 委托给 `WriteBatchInternal::Iterate(wb, handler)`：从 `GetFirstOffset` 开始，每次读一个 tag 字节，按 type 决定要读几个 `varstring`，再把它们分别调 `handler->PutCF(cf, key, value)` / `handler->DeleteCF(cf, key)` 等。读到的条数与头里的 `count` 不一致就报 Corruption——这是对「紧凑格式依赖隐式 count」的一致化检查。

### 一批走几个地方

一个 `WriteBatch` 在一次写里会经过两处：先被当作字节层写进 WAL（当一条日志记录的 payload）；再被 `InsertInto` 交给 `MemTableInserter`，逐条变成内存表里的 `Add(sequence, value_type, key, value)`。两个用途看的是同一段字节，这正是这套编码设计的目的。

### 为什么是 varint 而不是固定长度

每条 op 里的 key 与 value 用 `PutLengthPrefixedSlice`：先写一个 `varint32` 长度，再写字节。小 key、短 value 只占 1 字节的长度；不限制字节内容（任意二进制）。与固定长度相比，它省了硅谷也崯还适应不同长度的键；代价是解析时要先读长度、且必须用到长度才能继续。

## 数据结构长什么样

### 头 12 字节

| 偏移 | 宽度 | 名字 | 读写函数 |
|---|---|---|---|
| 0..7 | 8 | `sequence` | `Pattern`/`Sequence`/`SetSequence` |
| 8..11 | 4 | `count` | `Count`/`SetCount` |
| 12.. | 变长 | `data` | `Iterate` 依次解析 |

`rep_` 的类型是 `std::string`，`WriteBatch` 的构造函数还可带 `reserved_bytes` 预分配。`Size()` 就是 `rep_.size()`。

### 一条 record 的二进制

一条 Put 记录：`[0x01]`（kTypeValue）+ `[varint32 key_len][key]` + `[varint32 value_len][value]`。带列簇的版本在类型字节后多一个 `[varint32 column_family_id]`。一条 Delete 记录只有类型 + key。这个 «type 字节选形态» 的写法与 LevelDB 的 WriteBatch 相同。

### SavePoint 的三个字段

`struct SavePoint { size_t size; uint32_t count; uint32_t content_flags; }`——`size` 是 `rep_` 的长度、`count` 是元素数。`SavePoint` 用于批内「先记位置、不行再回退」的场合：把 `rep_` 的尾部截回 `size`、把 `count` 恢复成存下的值即可。

### MemTableInserter 的字段（Handler 子类）

它持有 `sequence_`（下一条要用的序号）、`cf_mems_`（列簇的 memtable 集合）、`flush_scheduler_`、`trim_history_scheduler_`、`ignore_missing_column_families_`、`recovering_log_number_`、`db_`、`concurrent_memtable_writes_`、`prot_info_`、`has_valid_writes_`、`selected_cf_ids_`、`rebuilding_trx_` 等。另有 `seq_per_batch_` 与 `write_after_commit_`／`write_before_prepare_`／`unprepared_batch_` 三个事务语义开关。

### 一条批次的字节内容（三条 op）

```
[seq 8B][count 4B][0x01][1B len]"k"[1B len]"v1"  [0x00][1B len]"k"  [0x01][1B len]"k"[1B len]"v2"
```

这里 `0x01` 是 `kTypeValue`、0x00` 是 `kTypeDeletion`。三条记录就是三个独立的小段，不对齐、不做寍作表。`Iterate` 从头后一步步向后走，读到一个 tag 就知道下面要读几个字符串。

### 各种 op 的形态

| 类型 | 类型字节 | 跟什么 |
|---|---|---|
| `kTypeValue` | 0x01 | key + value |
| `kTypeDeletion` | 0x00 | key |
| `kTypeSingleDeletion` | — | key |
| `kTypeRangeDeletion` | — | begin_key + end_key |
| `kTypeMerge` | — | key + value |
| 列族版 | `kTypeColumnFamilyValue` 等 | varint32 cf + （同名后缀） |
| 事务标记 | `kTypeBeginPrepareXID` / `EndPrepareXID` / `CommitXID` / `RollbackXID` | 若干 varstring |
| `kTypeNoop` | — | 无 |

（“—”表示同文件独立命名的常量；需要时查 `db/dbformat.h`。）

### 这里有一个“暗门”：`kHeader`

`WriteBatchInternal::kHeader` 常量取 12；`GetFirstOffset` 返回它。读一条批次的正确起点是 `rep_.data() + 12`；天真地从 0 开始读就会把序号当作类型字节。

### 一条记录的字节图（以 Put 为例）

一条 Put 记录的字节排布是四段：类型字节（`kTypeValue`）、key 的长度 varint、key 字节、value 的长度 varint、value 字节。带列族的版本在类型字节后多一个 cf 的 varint32。同一批次里可以混放带列族与不带列族的 op，解析器靠类型字节就能区分。

### 单元与成员的关系

`WriteBatch` 里只有一个核心成员 `rep_`（`std::string`）与一些辅助字段（如默认列族时间戳宽度）；`WriteBatchInternal` 是一组 static 函数，以 `WriteBatch*` 为第一参数。所以“批次的状态”全在 `rep_` 与它的 `size()` 上，没有单独的“条目列表”对象。

### 一条 Put 记录的字节图

以 Put（键 "k"、值 "v1"）为例，它在 `rep_` 里的字节是四段：类型字节 0x01（kTypeValue）、key 的长度 varint（1）、键字节（1 个字节）、value 的长度 varint（2）、值字节（2 个字节）。一条 Delete 就是 0x00 加 key 的长度加 key。安排成一串后，整个批次就是一段可以被循环读完的字节。

### 䤙 个成员的存在意义

`WriteBatch` 的实例只有一个本质上要靠的成员：`rep_`。头部的两个字段也就是在 `rep_` 这个字节串里按固定偏移存的，这是“结构 = 字节序列”的写法，不经过独立的结构体。`Reserve()` 能预先把 `rep_` 的容量阅大，避免反复动态散间重分配。

## 怎么实现的

### Put 落进 rep_

`WriteBatchInternal::Put` 把类型字节 append 进 `rep_`，再写长度前缀的 `key` 与 `value`，最后 `SetCount(b, Count(b) + 1)`——每加一条 op 顺手把头上的 count 加一。这个「顺手维护」是 count 与实际条数保持一致的唯一机制，没有事后重算。

### Iterate 的主循环

从 `rep_.data() + kHeader` 开始：读一个 type 字节，列簇型再读一个 varint32 的 `column_family_id`，然后按 type 读一到两个 `varstring`，交给 handler 的 `PutCF` / `DeleteCF` / `MergeCF` / `SingleDeleteCF` / `DeleteRangeCF`。读完 `count` 条后还有剩余字节、或提前读完，都判为 Corruption。

### SetSequence 的时机

`WriteBatchInternal::InsertInto` 在开始之前先把 `SetSequence(batch, sequence)` 写进批头——批内每条记录的序号不是逐个存，而是「头里一个 base + 批内下标」。遍历时 `MemTableInserter` 的 `sequence_` 在每条记录处理后由 `MaybeAdvanceSeq()` 推进一步（`seq_per_batch_` 为假时）。

### 序号推进与 seq_per_batch

`MaybeAdvanceSeq(bool batch_boundry)` 的判据是 `if (batch_boundry == seq_per_batch_) sequence_++`。默认（`seq_per_batch_ = false`）每处理一条就推进；开了 `seq_per_batch_` 只在「批边界」推进一次——同一批内所有 key 共享一个序号。

### 列簇怎么找对 memtable

`SeekToColumnFamily(cf_id, &s)` 用 `cf_mems_->Seek(cf_id)` 在列簇 memtable 集合里定位；找不到时，若 `ignore_missing_column_families_` 为真就当作成功跳过，否则置 `InvalidArgument`（"Invalid column family specified in write batch"）。找到就走 `cf_mems_->current()` 拿到对应 memtable。

### 三种 memtable 写入模式

`PutCFImpl` 里：普通路径 `mem->Add(sequence_, value_type, key, value, ...)`；开了 `inplace_update_support` 走 `mem->Update(...)`；若还开了 `inplace_callback` 且类型是 `kTypeValue`，先 `UpdateCallback`，NotFound 时再去 DB 读出前值合并写回。注释强调 `inplace_update_support` 与快照/事务不兼容，所以 `assert(!seq_per_batch_ || !moptions->inplace_update_support)`。

### InsertInto 的入参与调用场合

`WriteBatchInternal::InsertInto` 的注释列了它只能被调用的三种场合：恢复期（`Recovery()`）、`Write()` 里的单线程写线程、`Write()` 中 memtable 被克隆的并发场合。原因是它会调 `memtables->Seek()`，而 `Seek` 保持着有状态的缓存。

### 一批中跳过与推进序号

`InsertInto` 循环遍历 `write_group` 里每个 writer：`w->CallbackFailed()` 就跳过；否则给 `w->sequence` 赋值。若 `!w->ShouldWriteToMemtable()`，只调 `inserter.MaybeAdvanceSeq(true)` 并跳过 memtable 写入——说明「批次存在但不写内存表」也是合法状态。

### 一个解析循环里的错误机会

`WriteBatchInternal::Iterate` 的返回值是 `Status`：条数对不上或字节不够，就返回 `Status::Corruption` 并带一句 "Bad WriteBatch..." 的描述。畸形批次在 `Iterate` 这一步就被拦住。

### 从字节到 op 的最小解析器

自己写一个扫描器（比如统计批次里各类 op 的条数）只需继承 `WriteBatch::Handler` 实现 `PutCF`、`DeleteCF` 等，再调 `batch.Iterate(&handler)`。不要去读 `rep_` 的裸字节——`Iterate` 的 type 分支与 varstring 解析已经把这层复杂度收掉了。

### 两套分派的对应

`WriteBatch::Iterate` 走 `WriteBatchInternal::Iterate`；后者能认出列簇型 op 并调 `PutCF`（列簇版），旧式 `Handler::Put` 只是默认空实现。遇到无法识别的类型返回 Corruption，不会半途猜测。

### WriteBatch 带了什么状态

`WriteBatch` 里除 `rep_` 外，还有几个小字段（如 `default_cf_ts_sz_`）与 `has_valid_sequence` 标记。`rep_` 是唯一可在 `std::string` 上当作“批次字节…”传递的部分；若你把 `rep_` 取出来写日志，这些辅助字段不随它走。

### 错误信息的语气

`Iterate` 报 Corruption 时带上的描述是“Bad WriteBatch…”，意思是读到的字节与头里的 `count` 对不上。这句话不点名具体哪一条 op，只告诉你“批次本身坏了”—— 因为解析已经是逐条跑过的，能报出来的基本都是“数少了或多了”。

## 一次操作里数据怎么变

### 三条 op 的批次

设批头 `sequence = 100`、`count = 3`。记录依次是 value(key="k",v="v1")、deletion(key="k")、value(key="k",v="v2")。遍历时 `MemTableInserter` 从 100 起、每条加一：三条分别拿到 100、101、102。**序号写在批头不是每条**——这正是为什么「批内所有记录共享一段连续序号」这件事不用逐条存。

### InsertInto 的入参

`WriteBatchInternal::InsertInto` 有多个重载，至少三件事：它先造一个 `MemTableInserter`（带上序列号、memtable 集合与各种调度器），对 `write_group` 里每个 writer 依次 `SetSequence(w->batch, inserter.sequence())`、`w->status = w->batch->Iterate(&inserter)`；若 `concurrent_memtable_writes_` 为真，最后还要 `inserter.PostProcess()`。对应的 `InsertInto(writer, ...)` 重载则只处理一个 writer。

### 失败会怎样

任何一条 `Iterate` 返回非 OK，`InsertInto` 就直接把该状态返回给调用方；`Write()` 这条路径会把它记到 `w->status`。也就是说**半批写进 MemTable 的情况是可能的**（前面几条已经 `Add` 到 memtable），批的原子可见性靠写入时的互斥与「在写 MemTable 之前先写完 WAL」这一顺序保证，而不是靠「失败就回滚已经 Add 进去的那些条」。

### `Handler::LogData` 与 `SavePoints`

`Handler` 基类里有一组默认空实现的方法（`Put`、`Delete`、`LogData` 等），用旧式接口；而 `PutCF` 等是按列簇的版本。`WriteBatch::Iterate` 走 `WriteBatchInternal::Iterate`，后者能认出列簇型 op 并调 `PutCF`；遇到不认识的就返回 Corruption。`LogData` 只处理日志数据比较。

### 一条 Put 进批次时发生什么

`WriteBatch::Put` → `WriteBatchInternal::Put`：先 `PutVarint32(&b->rep_, type)`（带列族时先写 cf 的 varint32）；再 `PutLengthPrefixedSlice(&b->rep_, key)`、`PutLengthPrefixedSlice(&b->rep_, value)`；最后 `SetCount(b, Count(b) + 1)`。散换是这里发生的：`rep_` 变长了，头部 `count` 变大了。

### 一条记录进内存表时发生什么

`WriteBatchInternal::InsertInto` 调 `MemTableInserter`：`PutCF(cf, key, value)` → `SeekToColumnFamily` 得到对应列族的 memtable → `mem->Add(sequence_, value_type, key, value, ...)`。这一步 `sequence_` 读自批头，之后 `MaybeAdvanceSeq()` 推进一步。

### 撤回折叠的位置存在：`SavePoint`

`SavePoint` 存的是 `rep_` 的 size 与 `count`。需要“回到某个位置”时把这两个值复制回去。它把“我的拟作的边界”量化成两个整数，不需要对整条批次拷贝。

### 分配序号时谁変丨

用户在构造 `WriteBatch` 时它的 `sequence` 还是 0；`InsertInto` 开头 `SetSequence(batch, sequence)` 把整净序号写进头。用户手动调 `SetSequence` 只在“预先批定好序号”的场合用。

### 一批里的序号如何与记录对齐

当 `seq_per_batch_` 为假时，`MaybeAdvanceSeq` 每过一条记录就 `sequence_++`；这时第 i 条 op 获得的序号就是“基地序号 + i”。开了 `seq_per_batch_` 时，只在“批边界”推进一步，同批内所有记录共享一个序号。这影响快照与事务里“那些记录是同一个时刻的”。

### 一批和一次 memtable 写的差异

在 `InsertInto(write_group, ...)` 这个重载里，每个 writer 都蛋子一个批次，分别 `Iterate`；而另一个重载→取一个批次。两者都共享同一个 `MemTableInserter` 的逻辑，只是“外层逐批循环”还是“由调用方做”。

### 写进去的记录能被读到吗

能。一条 op 经 `PutCF` → `mem->Add(sequence_, type, key, value)` 后，就可以被 `Get` 按 `sequence_` 查到。它与一次普通 `DB::Put` 进入 memtable 的形态完全一样 —— 批次只在进内存表之前存在。

## 关键取舍

- **头定长、体变长**：头只有 12 字节，序号与条数都固定位置，读头是常数；代价是 `rep_` 的解析必须严格按 type 字节走。
- **序号存批头不存每条**：省下每条 8 字节；代价是「批内条件不同」（`seq_per_batch`）时要在遍历中用 `MaybeAdvanceSeq` 决定何时推进。
- **`WriteBatchInternal` 全是静态函数**：不靠虚函数表、不额外分配；代价是这些函数直接写 `rep_[8]` 之类的偏移，改格式要同时改读写两端。
- **`count` 与实际条数不一致时报 Corruption**：把紧凑格式的隐式契约变成显式校验；代价是解析时多一次计数比对。

- **用字节串而不是对象列表**：批次可以原样写 WAL、原样传输、原样校验，不用则各自序列化；代价是表为紧凑字节时要自己管理变长长度。
- **一个批次一个基准序号**：批内下标决定每条记录的序号，这让批头很小，也让“批内顺序”与“序号顺序”天然一致；代价是读每条时必须记着批头的值。
- **类型字节选形态而不是对象类型**：同一段字节串里能混放不同操作，分支在 `Iterate` 里完成；代价是每新增一种 op 就要同时改写与读两边。
- **头里保留 count 并在读时校验**：让紧凑格式的隐式约定变成显式检查；代价是多一次计数。

## 边界与常见误解

- **以为 `SetSequence` 会检查 `rep_` 长度**：不检查；它直接 `EncodeFixed64(b->rep_.data(), seq)`，`rep_` 不足 12 字节就是越界写。
- **以为批内每条记录各带自己的序号**：不；只有批头有 `sequence`，记录里没有序号字段。
- **以为 `count` 由 `Iterate` 计算**：它由每次 append 时 `SetCount(Count(b)+1)` 维护；`Iterate` 只拿它来核对。
- **以为 `Count` 与 `rep_.size()` 是同一量**：前者是 op 条数，后者是字节数。
- **以为 `Iterate` 遇到单列簇 op 也走旧式 `Handler::Put`**：列簇型走 `PutCF`/`DeleteCF`/`MergeCF` 等；旧式方法在 Handler 基类里默认是空的。
- **以为失败会回滚 MemTable**：前面已经 `Add` 的记录不会撤销，原子性由「写 WAL 成功后才写 MemTable」与写锁保证。

- **以为 `rep_` 里有一个字节就是一条记录**：不是；一条记录是一个 type 字段加若干个 varstring。
- **以为「批次就是一个写操作」**：一个批次里可以有多条操作、多个列族、甚至事务标记。
- **以为 `Delete` 会把之前的 `Put` 从批次中拿掉**：不会；它只是再追加一条 `kTypeDeletion` 记录。
- **以为 `count` 可以不同步更新**：`Put`/ `Delete` 都在追加完后 `SetCount(b, Count(b)+1)`；不同步会让 `Iterate` 在读完 `count` 条后报 Corruption。
- **以为 `Put` 写的是完整字符串、不带长度前缀**：它就是“先长度再内容”的 `PutLengthPrefixedSlice`。

- **以为 `WriteBatch::Put` 会马上反映到数据库**：不会；只是向 `rep_` 追加一条记录，要等 `DB::Write` 才生效。
- **以为 `Clear()` 会把头部的序号也清掉**：它是按 rep_ 清空并重置 count（见 `WriteBatch::Clear`），清完后再 Put 时会重设。
- **以为每种 op 类型都带类型字节**：是的，每条 record 的第一字节就是类型字节。
- **以为列族型记录多的是一个固定 4 字节的 id**：它是 varint32，长度变化。
- **以为 `SavePoint` 能回滚已写进 memtable 的记录**：不能；它只能把 `rep_` 截回一个长度与计数。
- **以为 `Iterate` 不会因为多了字节而报错**：读完 `count` 条后若还有剩余，会判为 Corruption。

## 源码落点

- `db/write_batch.cc`：顶部布局注释；`WriteBatch::Clear`（274 行）、`Iterate`（532 行）、`WriteBatchInternal::Iterate`（541 行）、`Count`/`SetCount`（800–806 行）、`Sequence`/`SetSequence`（808–814 行）、`GetFirstOffset`（816 行）、`Put`（876 行起多个重载）、`Delete`（1299 行）、`SingleDelete`（1431 行）、`DeleteRange`（1567 行）、`MemTableInserter`（2045 行）、`MaybeAdvanceSeq`（2230 行）、`PutCFImpl`（2307 行）、`InsertInto`（3296/3330/3359 行）。
- `include/rocksdb/write_batch.h`：`WriteBatch` 类、`SavePoint`、`Handler` 基类、`rep_`、`GetProtectionBytesPerKey`。

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)：`db/write_batch.cc`、`include/rocksdb/write_batch.h`，本页符号的出处。
- [RocksDB WriteBatch 文档](https://github.com/facebook/rocksdb/wiki/Basic-Operations)：批量写与原子性的用法说明。

## 与主核 / AI 的关系

`WriteBatch` 这套「定长头 + type 字节选形态 + 长度前缀串」的布局，是主核做批量事务时最省事的参照：**一个批次就是一段字节**，既能原样写进日志，也能原样做校验（count 对不上就 Corruption）。另一条可以带走的是「序号只在批头、批内靠下标递增」——省内存也让「批内原子可见」在实现上变成一次 `SetSequence`。
