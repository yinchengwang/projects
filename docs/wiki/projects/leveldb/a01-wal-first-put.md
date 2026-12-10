---
project: leveldb
feature: wal-first-put
title: 一次 Put 先写 log 再进 memtable：WAL 先行
page_type: feature
schema_version: 2
refs:
  - path: db/db_impl.cc
    symbols: [DBImpl::Write, BuildBatchGroup, MakeRoomForWrite]
  - path: db/write_batch.cc
    symbols: [WriteBatchInternal::SetSequence, InsertInto, MemTableInserter]
  - path: db/write_batch_internal.h
    symbols: [WriteBatchInternal, ByteSize]
  - path: db/memtable.cc
    symbols: [MemTable::Add, MemTable::Get]
  - path: db/log_writer.cc
    symbols: [Writer::AddRecord, EmitPhysicalRecord]
  - path: db/log_format.h
    symbols: [kBlockSize, kHeaderSize, kFullType, kFirstType]
  - path: db/log_reader.cc
    symbols: [ReadRecord, kBadRecord]
  - path: db/db_impl.h
    symbols: [DBImpl, Writer, writers_, log_, mem_, imm_]
  - path: db/version_set.h
    symbols: [SetLastSequence, LastSequence]
  - path: db/dbformat.h
    symbols: [SequenceNumber, kMaxSequenceNumber]
  - path: db/skiplist.h
    symbols: [FindGreaterOrEqual, RandomHeight]
  - path: util/arena.cc
    symbols: [AllocateFallback]
---

# 一次 Put 先写 log 再进 memtable：WAL 先行

## 先讲个场景

你在写一个对账服务，每笔交易落一条记录，业务方只提一个要求：**`Put` 返回 OK 之后，进程被杀掉、机器重启，这条记录还在**。这个要求听起来理所当然，但它立刻把你逼到一个岔路口。

最直觉的做法是只写内存：开一张哈希表，`Put` 就是往表里塞一个键值，快得惊人。问题是进程一死，表就没了——不是"丢最后几条"，是整张表清零。那退一步，每次 `Put` 直接把数据写进磁盘上的数据文件？也不行：磁盘上的有序文件没法原地插入，你必须重写整个文件或者留下一个随机写的小洞，而且每次 `Put` 都要一次随机写加一次 fsync，吞吐立刻掉到个位数。

leveldb 的答案是**先记流水账，再改账本**。每次写先在末尾追加一条很短的日志记录——追加写是最便宜的磁盘操作，不需要寻道找位置——然后再去改内存里那棵有序的跳表。日志文件是顺序的、只增不改的，所以它便宜；内存里的跳表是随机访问的，所以它快。两者的缺点恰好被对方的优点补上：日志不怕断电，但查询慢；跳表查询快，但断电就没。**把一份修改同时记在两个地方，一个负责耐久、一个负责速度，这就是 WAL（write-ahead log）先行**。

"先行"两个字是全部的重点。不是"顺手也记一份日志"，而是**日志这条记录真正落到文件的缓冲区里之后，才允许动内存**。顺序一换，性质就变了：如果先改内存再写日志，一旦日志这步失败，你已经在内存里造出了一个"读者看得见、磁盘上不存在"的值——它会在下一次读取时被当成正确答案返回，然后在重启时凭空消失。所以这条顺序不是性能优化，它是正确性的一部分。

这一页要讲的就是这几十行代码：一个 `Put` 怎样从公开接口走进 `DBImpl::Write`，怎样排进写者队列，怎样领到一段序号，怎样被切成 32KB 的物理记录，怎样在释放互斥锁的情况下做完 I/O，最后怎样才把内存里那棵跳表和新序号推上去。看懂之后你会明白两件事：为什么 leveldb 的写放大从日志这一层就已经开始，以及为什么"写失败"在这里不是可以重试的错误，而是要整个库进入失败态的事件。

## 一句话职责

`DBImpl::Write` 在互斥锁保护下从 `VersionSet` 领一段连续序号，把这一批变更先写成一条带 CRC 校验的 log 记录（按 `WriteOptions::sync` 决定是否 fsync），**成功之后**才插入 `MemTable`，**最后**才把 `LastSequence` 推到序号区间末端——日志是持久点，memtable 是可见点，序号推进是提交点，三步顺序固定不可交换。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应一类真实事故：

1. **内存数据的断电丢失**。`MemTable` 挂在跳表和 Arena 上，进程退出就归零。log 文件一旦 `Flush` 就已经交给操作系统，进程被杀不会带走；`sync` 打开时还会 `Sync` 到盘片，连机器断电也不带走。重开数据库时按日志号顺序重放，把崩溃前最后几次写原样灌回一个新的 memtable。
2. **一批写的原子可见**。一个 `WriteBatch` 在日志里是**一条逻辑记录**（超过一个 32KB 块时被切成 FIRST/MIDDLE/LAST 多个物理记录）。崩溃可能发生在一条记录的任何位置，读端要么重组成完整的一条、要么整条丢弃，绝不会应用半条。所以"批次里三条操作全成功或全不生效"这件事，是靠日志的记录边界保证的，不是靠内存里的什么标记。
3. **并发写只付一次 I/O 代价**。所有写者排进 `writers_` 队列，只有队首写者推进；它把队列里相邻的批次合并成一条记录、一次追加、一次 fsync，然后一次性唤醒这一组。二十个线程同时写，磁盘上看到的可能只有一条记录。

### 它不解决什么

四条明确的边界：

- **不保证 `sync=false` 时的机器级持久性**。默认 `WriteOptions::sync` 是 `false`，此时代码只做到 `Flush`——把用户态缓冲交给操作系统页缓存。进程崩溃（含 `kill -9`）不丢数据，因为字节已经在内核里；机器掉电或内核崩溃会丢。leveldb 的注释把这层语义说得很清楚：`sync=false` 的写等价于一次 `write()` 系统调用，`sync=true` 等价于 `write()` 加 `fsync()`。
- **不负责把内存变成磁盘上的有序表**。日志只是"重放素材"，真正把数据整理成 SSTable 的是 `MakeRoomForWrite` 触发的 memtable 冻结和后台 `CompactMemTable`。日志先行解决的是"别丢"，落盘分层解决的是"别一直留在内存里"，两件事不重叠。
- **不做冲突检测，也没有事务回滚**。后写的同 key 覆盖先写的，靠序号高低决定谁赢，不产生"写冲突"错误。`WriteBatch` 的原子性是"要么全应用要么全不应用"，不是"要么全提交要么全回滚"——它没有回滚这个动作，只是把整批一起丢弃。
- **不压缩、不归档日志**。日志只增不改，某个 log 文件什么时候可以删，取决于对应的 memtable 是否已经变成 L0 表并被 MANIFEST 记录下来，那是另一条路径的事。

### 上下游是谁

- **上游**：`DB::Put` 与 `DB::Delete` 是最薄的一层，它们把单条操作包成一个只含一条记录的 `WriteBatch`，然后调 `Write`；需要原子批量的调用方直接自己组 `WriteBatch`。
- **下游**：`log::Writer` 负责分块与校验，它只认一个 `WritableFile*`；`MemTable` 负责把同一批字节解释成跳表节点，它只认 `InternalKeyComparator` 和一个 Arena。
- **邻居**：`VersionSet` 提供 `LastSequence` 与 `SetLastSequence`，是序号的唯一权威；`MakeRoomForWrite` 在内存写满时换一个 log 文件号，把"一个 memtable 对应一个 log 文件"这条不变量维持住。

<figure class="wiki-viz" data-viz="put-write-sequence" data-kind="sequence-diagram" data-title="一次 Write 从入队到唤醒下一个写者的往返：哪一步在锁内、哪一步解锁做 I/O"></figure>

## 数据结构长什么样

### WriteBatch 的 12 字节头

`WriteBatch` 只有一个成员 `std::string rep_`，整个批次就是一段字节。开头 12 个字节是固定头：偏移 0 放 8 字节的 `sequence`，偏移 8 放 4 字节的 `count`，之后才是记录流。每条记录以 1 字节 tag 开头：`kTypeValue`（值为 1）后面跟两个变长前缀字符串——先 key 后 value；`kTypeDeletion`（值为 0）后面只跟 key。长度前缀都是 varint32，所以短 key 只占一个字节。

这个头的设计有一个直接后果：**序号属于批次，不属于记录**。`SetSequence` 只写偏移 0 那 8 个字节，`SetCount` 只写偏移 8 那 4 个字节，两者都是定长写。重放时读端先取头里的序号，再让每条记录在它之上依次加一，所以日志里不需要为每条记录单独存序号——省下的字节乘以写入量，是很可观的一笔。

```cpp
// WriteBatch::rep_ :=
//    sequence: fixed64
//    count: fixed32
//    data: record[count]
static const size_t kHeader = 12;
```

`count` 不是装饰：`Iterate` 解完全部记录后会和 `count` 对账，不相等就返回 `Corruption("WriteBatch has wrong count")`。这条对账挡住的是"批次被截断但 tag 还能解"这种半坏状态。

### log record 的 7 字节头

日志的物理记录头是 7 个字节：4 字节 CRC、2 字节长度（小端）、1 字节类型。类型只有四种有效值——`kFullType`（1，整条记录在一个块内）、`kFirstType`（2）、`kMiddleType`（3）、`kLastType`（4），另外 `kZeroType`（0）留给预分配文件的填充区。块大小固定 `kBlockSize = 32768`。

CRC 覆盖的范围**包含类型字节本身**，从头部第 6 个字节开始算 1 加 payload 长度个字节。把类型纳入校验是有意的：类型决定这段字节在重组时的角色，如果类型被改坏而校验还能过，读端会把一个片段当成整条记录交出去。

### memtable 里一条 entry 长什么样

`MemTable::Add` 往 Arena 里排出一条自描述的 entry：

```cpp
//  key_size     : varint32 of internal_key.size()
//  key bytes    : char[internal_key.size()]
//  tag          : uint64((sequence << 8) | type)
//  value_size   : varint32 of value.size()
//  value bytes  : char[value.size()]
```

关键点有三个。第一，开头那个 varint 长度前缀让整条 entry 自己就是跳表的 key——跳表的比较器 `KeyComparator` 正是先解这个前缀拿到 internal key，再交给 `InternalKeyComparator`。第二，`internal_key` 是"用户 key 加 8 字节 tag"，tag 里 `sequence` 占高 56 位、`type` 占低 8 位，所以 `kMaxSequenceNumber` 是 2 的 56 次方减一，底部八位永远留给类型。第三，同一个 user key 的多个版本在跳表里**同时存在**，排序规则是 user key 升序、序号降序，新版本排在旧版本前面——覆盖写不是替换，是插入一个排得更前的节点。

### 三个游标各管一段

写路径上有三个"位置"字段，作用完全不同，混起来最容易读错代码：

| 字段 | 归属 | 语义 | 谁推进 |
|---|---|---|---|
| `logfile_number_` | `DBImpl` | 当前 memtable 对应的日志文件号 | `MakeRoomForWrite` 换文件时 |
| `log::Writer::block_offset_` | `log::Writer` | 当前 32KB 块内已用字节数 | 每条物理记录写完后 |
| `versions_->last_sequence_` | `VersionSet` | 全局已提交的最大序号 | `Write` 末尾 `SetLastSequence` |

三者不在同一个对象上，也不在同一时刻变。日志文件号只在 memtable 切换时变，块内偏移每条记录都变，序号每批变一次。**"提交"这个动作在代码里没有独立函数，它就是 `SetLastSequence` 那一行**。

<figure class="wiki-viz" data-viz="put-owners" data-kind="graph-relate" data-title="Writer、writers_ 队列、log::Writer、MemTable 与 VersionSet 的拥有关系"></figure>

## 怎么实现的

### 第一步：Put 先被包成一个单记录批次

`DB::Put` 的实现只有三行：栈上造一个 `WriteBatch`，`batch.Put(key, value)`，然后 `Write(opt, &batch)`。`Delete` 同构，只是换成 `Delete`。这意味着单条写和批量写在底层走的是完全相同的一条路，没有为单条写准备快捷通道——这个选择省掉了两套代码，代价是单条写要承担批次头的 12 字节开销。

### 第二步：排队，只有队首写者往前推

`DBImpl::Write` 第一件事是在**栈上**造一个 `Writer` 结构，把 `batch`、`sync`、`done` 填好，`cv` 绑到库的互斥锁上。然后 `writers_.push_back(&w)`，接着是一个等待循环：只要自己还没 `done` 且自己不是队首，就 `w.cv.Wait()`。

这个循环的写法值得细看：它每一轮醒来都重新检查条件，而不是假设"被唤醒就等于轮到我"。条件变量可能虚假唤醒，也可能被 `SignalAll` 连带唤醒；重新检查是唯一安全的写法。被唤醒且已成为队首之后，先看 `w.done` 是否已为真——为真说明前面的队首已经把自己这批顺带合并处理完了，直接返回 `w.status`。

`Writer` 里存的是调用方 `WriteBatch` 的裸指针。所以有一条隐含契约：**调用方必须保证这个批次在 `Write` 返回前一直有效**。`Put` 里那个栈上 `WriteBatch` 正好满足——它活到 `Write` 返回之后才析构。

### 第三步：合并相邻批次（BuildBatchGroup）

成为队首后，第一件正事是 `MakeRoomForWrite(updates == nullptr)`。注意这里的参数：普通写传 `false`，`nullptr` 批次（压缩线程用来催 memtable 落盘的那种）传 `true`，表示"即使还有空间也强制切换"。这个 `force` 直接决定循环里会不会跳过"内存还够就退出"那条分支。

接下来 `BuildBatchGroup` 要把队列里**紧挨着**的批次合并进一条记录。它从队首开始向后扫，遇到两种情况就停：

- **`sync` 边界**：如果当前这个写者要求 `sync` 而队首不要求，立刻断开。理由很实在——队首不做 fsync，把同步写的记录塞进这条不 fsync 的记录里，那个写者会以为自己的数据已经落盘。
- **体积上限**：默认上限是 1MB；如果队首自己的批次不超过 128KB，上限收紧成"队首大小加 128KB"。理由是别让一个小写被一个巨无霸邻居拖慢。

合并有一个容易被忽略的细节：只要真的合并了第二个批次，`result` 就会从 `first->batch` 切换成库自己持有的 `tmp_batch_`。为什么？因为 `SetSequence` 要往批次的头部写序号，如果直接写队首调用方的对象，就等于**改写了别人传进来的批次**。只有一个写者时不做这个复制，直接把调用方的批次当结果用——这是省掉一次内存拷贝的优化，代价是"返回给调用方的批次头里的序号被我们改过"这件事必须能被接受。

### 第四步：先领号，再写 log

```cpp
uint64_t last_sequence = versions_->LastSequence();
WriteBatch* write_batch = BuildBatchGroup(&last_writer);
WriteBatchInternal::SetSequence(write_batch, last_sequence + 1);
last_sequence += WriteBatchInternal::Count(write_batch);
```

这三行的顺序是这一页的核心。先把当前序号读进局部变量，再把 `last + 1` 写进批次头，然后用批次的记录数把局部变量推到区间末端。**注意 `versions_` 里的那个值此时一点没动**——它要等到插入 memtable 之后才更新。

为什么序号必须在写日志之前就烧进批次头？因为**在"还没被 MANIFEST 记住"这个窗口里，日志是序号的唯一载体**。恢复路径从记录里读出的 `sequence` 就是这条记录在内存里应该占的号；如果写日志时还没定号、指望恢复时现编，那么"崩溃前后同一条记录拿到不同序号"就变成必然，覆盖关系和快照可见性全乱。MANIFEST 里那份 `last_sequence_` 虽然也是序号来源，但它只在 `LogAndApply` 时更新，落后于最新一批写——真正把范围推进到"最后一条已写记录"的，是日志里的字节。

### 第五步：AddRecord 把批次切成 32KB 的物理记录

```cpp
mutex_.Unlock();
status = log_->AddRecord(WriteBatchInternal::Contents(write_batch));
```

`AddRecord` 进来时先算 `leftover = kBlockSize - block_offset_`。如果剩余空间不足 7 字节（连头都放不下），先把这 `leftover` 个字节全部写零填满，`block_offset_` 归零。这条不变量在源码里是断言写明的：**一个块里永远不会剩下少于 7 字节的尾巴**。零填充不是为了对齐，它的作用是让块边界干净：读端在 `ReadPhysicalRecord` 里一旦发现缓冲区剩余不足 7 字节，就把这几个字节整体丢掉、去读下一个块，不做任何解析。**如果这里留下的是上一条记录的残尾而不是零，那个"尾"就可能被当成下一条记录的头来解**——长度和类型全是垃圾，读端只能靠 CRC 兜底，而它本可以一开始就不产生这种局面。

这和另一种零字节要分开：`ReadPhysicalRecord` 里还有一处判断 `type == kZeroType && length == 0`，它跳过的是 mmap 型 `Env` 预分配出来的整块空白区，注释里写明了是为 `env_posix.cc` 的预分配服务的。两者都是"看到零就跳过"，但一个在块尾几个字节、一个在整块尺度，别混成一条规则。

然后循环切片：`avail = kBlockSize - block_offset_ - kHeaderSize`，取 `left` 与 `avail` 的较小值作为这一段长度。类型由两个布尔量决定：`begin`（这是第一段）和 `end`（这是最后一段）。两个都真就是 `kFullType`，只有 `begin` 是 `kFirstType`，只有 `end` 是 `kLastType`，都不是就是 `kMiddleType`。每切一段就 `begin = false`，直到 `left` 归零。

示例批次正好 24 字节（12 字节头加 1 字节 tag、1 字节长度、7 字节 key、1 字节长度、2 字节 value），远小于一个块，所以只产生一条 `kFullType` 物理记录。

<figure class="wiki-viz" data-viz="put-step-log-mem" data-kind="step-machine" data-title="一次 Write 的八步：从组批次到 SetLastSequence，log 字节与 memtable 条目分别在哪步变"></figure>

### 第六步：EmitPhysicalRecord 算 CRC 并落缓冲

每一段都走 `EmitPhysicalRecord`：先把 7 字节头拼好——长度低字节、长度高字节、类型各就位，然后算 CRC。CRC 的算法是"先取类型字节自己的 CRC 作为种子，再把 payload 续上去"，最后 `crc32c::Mask` 做一次变换再写回头部的前 4 个字节。这就是为什么 `log::Writer` 的构造函数里要调 `InitTypeCrc` 把四种类型的种子预先算好——每写一条记录只做一次续算，不重复算那个常量。

拼好之后是两次 `Append` 加一次 `Flush`：先写头，再写 payload，最后 `Flush`。**这里的 `Flush` 是 `WritableFile::Flush`，语义是"把我这一层的用户态缓冲交给操作系统"，不是 fsync**。区分这一点非常要紧：默认 `sync=false` 时，日志字节在这一步就已经离开进程了，所以进程崩溃不丢；但操作系统页缓存还没落盘，机器断电会丢。

### 第七步：InsertInto 把批次拆进 memtable

```cpp
if (status.ok()) {
  status = WriteBatchInternal::InsertInto(write_batch, mem_);
}
```

这个 `if` 是整个机制里最不能删的一行。日志那一步失败时它保证内存里一条记录都不会被插入——所以"写失败了但读者看见了"这种状态在 leveldb 里不可能出现。

`InsertInto` 造一个 `MemTableInserter`，把批次头里的序号赋给它的 `sequence_`，然后让 `WriteBatch::Iterate` 驱动它。每遇到一条 Put，就调 `mem_->Add(sequence_, kTypeValue, key, value)` 并把 `sequence_` 加一；Delete 换成 `kTypeDeletion` 且 value 传空。**同一个 `Iterate` 也被恢复路径复用**，只是那边插的是一个新建的 memtable——这正是"恢复与正常写走同一套插入逻辑"的落点。

`MemTable::Add` 里先算 `encoded_len`，从 Arena 申请一段连续内存，然后按 varint 长度、user key、8 字节 tag、varint 值长度、value 的顺序逐段写进去，最后 `table_.Insert(buf)` 把这条 entry 挂进跳表。跳表插入本身是单线程的（`Insert` 只在持有库锁或恢复时单线程调用），但读路径可以并发——跳表的节点一旦链接好就不再修改，指针用 release 语义发布，读端看到新指针就能看到完整节点。

### 第八步：SetLastSequence 与唤醒

```cpp
mutex_.Lock();
if (write_batch == tmp_batch_) tmp_batch_->Clear();
versions_->SetLastSequence(last_sequence);
```

三件事在这里做完：重新拿锁、清掉临时批次、推进全局序号。`SetLastSequence` 里有一句 `assert(s >= last_sequence_)`——序号只许前进，这是它的全部不变量。

推进完序号，才开始逐个出队：从队首 `pop_front`，只要不是自己就把 `status` 和 `done` 写进去，`Signal` 唤醒；一直弹到 `last_writer` 为止。最后如果队列非空，`Signal` 一下新的队首。**注意这个顺序：先提交序号，再唤醒后继**。反过来的话，被唤醒的写者可能在序号还没推进时就去读 `LastSequence`，拿到一个偏小的值，重新领号时与前面那批撞车。

### 第九步：写满了换 log —— MakeRoomForWrite

`MakeRoomForWrite` 是一个 `while (true)` 的分支链，六条出口按优先级排：

1. `bg_error_` 不 OK：直接把这个错误返回。**这是"一错全错"的落点**——后台出错之后所有写都返回同一个错误，不再尝试。
2. `allow_delay` 且 L0 文件数达到 `kL0_SlowdownWritesTrigger`（8）：解锁睡 1 毫秒，把 `allow_delay` 置假，继续下一轮。注释说明了这 1 毫秒的用途——与其在硬阈值上让一次写等几秒，不如提前给每次写加一点延迟，顺便把 CPU 让给压缩线程。一个写只被延迟一次。
3. 内存还够（`mem_->ApproximateMemoryUsage() <= write_buffer_size`）且不强制：直接 `break`，什么都不做。这是绝大多数写走的路。
4. 内存满了但 `imm_` 还非空：说明上一个 memtable 还在落盘，`background_work_finished_signal_.Wait()` 等它。
5. 内存满了且 L0 文件数达到 `kL0_StopWritesTrigger`（12）：同样等。
6. 以上都不成立：真正切换。先向 `VersionSet` 要一个新文件号、建新的可写文件；成功之后才删旧的 `log_`、关旧的 `logfile_`；然后把 `imm_ = mem_`、`has_imm_` 置真、`mem_` 换成新表、`force` 置假，最后 `MaybeScheduleCompaction()` 叫后台。

六条出口里两个是"等"（4 与 5），一个是"睡一下再来"（2），一个是"立刻报错"（1），一个是"无事发生直接过"（3），只有一个真正动文件（6）。整个切换都在锁内完成，所以"一个 memtable 对应一个 log 文件、log 文件号与该 memtable 的寿命一致"这条不变量不会被并发打破。

### 第十步：崩溃重放走同一条 InsertInto

`Recover` 先让 `VersionSet` 读 MANIFEST 恢复文件清单，拿到 `LogNumber()`，然后扫目录把所有编号不小于它的 log 文件按升序排好，逐个 `RecoverLogFile`。每个文件里，`log::Reader` 逐条读逻辑记录：`ReadPhysicalRecord` 校验 CRC、校验长度、跳过零填充，`ReadRecord` 按类型重组 FIRST/MIDDLE/LAST 片段。读出一条之后先查 `record.size() < 12`，太小就报 `Corruption("log record too small")` 跳过；然后 `SetContents` 塞进 `WriteBatch`，`InsertInto` 插进一个新 memtable。

内存用量超过 `write_buffer_size` 就先 `WriteLevel0Table` 落一张 L0 表再继续——**恢复期也可能产出新表**，这条路径和正常运行期用的是同一个 `WriteLevel0Table`。序号方面，每读一条就按 `Sequence + Count - 1` 更新 `max_sequence`，全部读完之后如果它比 `versions_->LastSequence()` 大，就推上去。

这条路径解释了"崩溃不会重复占用序号"：**序号的权威有两个来源，一个是 MANIFEST 里的快照，一个是日志里的字节**。`LogAndApply` 每次提交都会把当时的 `last_sequence_` 写进 MANIFEST（`SetLastSequence`），所以恢复时 `VersionSet::Recover` 先从这个快照拿到一个基线；随后 `RecoverLogFile` 按 `Sequence + Count - 1` 算出重放到的最大值，最后只有在这个值更大时才把基线推上去。日志里有 42 号，重放就拿到 42 号；日志里没有 42 号（比如那次写落在页缓存里没到盘、而 MANIFEST 的快照又停在更早的位置），42 号就空着——**序号只保证单调递增，不保证连续**。

### 第十一步：三个崩溃断点各自丢什么

把一次写拆成"日志字节已在页缓存""日志字节已 fsync 到盘""memtable 已插""序号已推进"四个里程碑，崩溃落点只可能在这四段之间。逐段看结果：

- **日志还没 `Flush` 就崩**：`AddRecord` 返回前进程就没了，日志文件里这条记录可能一个字节都没有、也可能头写了 payload 没写完。两种情况恢复时都安全：没有字节就是没有记录；写了半条的话，读端会因为 `kHeaderSize + length > buffer_.size()` 判 `kBadRecord`（或干脆在文件末尾判 `kEof`），整条丢弃。内存里当然也没有。**这次写彻底没发生，调用方也拿不到 OK**。
- **`Flush` 之后、`SetLastSequence` 之前崩**：日志里有一条完整的记录，内存里的插入也可能已经做完，但序号没推进。重开数据库时 `RecoverLogFile` 会把这条记录读出来，用记录里那个 42 号重新插进新 memtable，最后 `max_sequence` 把 `LastSequence` 推到 42。**这次写"补上了"**——对调用方来说它当时没收到返回值，但从数据库状态看它是生效的，这是"写成功但客户端不知道"的经典情形，业务方必须自己带幂等键。
- **`SetLastSequence` 之后、下一个写者被唤醒之前崩**：序号已经推进，日志也已 `Flush`。恢复时序号从日志里重算，结果一样。**这次写完全正常**，只是排队等着的那些写者永远等不到唤醒——它们跟着进程一起没了。
- **`sync=true` 时的额外一段**：`Sync` 失败会走 `RecordBackgroundError`，把 `bg_error_` 置上，之后所有写（包括本函数返回的那个错误）都变成同一个错误。**这一段没有"重试一次就好"的余地**，因为日志文件此刻的状态是不确定的。

四个里程碑换算成持久性等级，正好对应"什么都不保证 / 进程崩溃不丢 / 机器断电不丢"三档。**没有哪一档是"完全保证"**：即使 `sync=true`，如果盘本身撒谎（缓存盘不执行 flush），leveldb 也无从知道——这份信任只能交给硬件。

### 第十二步：为什么记录头是 7 字节、长度只占 2 字节

记录头三段尺寸都不是随便定的。4 字节 CRC 是 `crc32c` 的长度，它在这里的用途不是防恶意篡改，而是防**半写**：一条记录写到一半断电，剩下的字节可能恰好是垃圾，只有校验能把它识别出来。

2 字节长度给了 65535 的上限，也就是说**一条物理记录最多 65535 字节**，而块只有 32768 字节，所以这个上限永远够用，`EmitPhysicalRecord` 里那句 `assert(length <= 0xffff)` 是恒真的。用 2 字节而不是 varint 的理由是读端要能在还不知道内容的情况下快速切分：长度是定长字段，`ReadPhysicalRecord` 读 7 个字节就能算出 payload 边界，不需要先解一个变长整数。

1 字节类型给了 256 种可能，实际只用了 0 到 4 五个值。**为什么不把它压进长度那 2 字节的高位省 1 字节**：因为读端在长度被写坏的情况下必须先知道类型才能决定"这段是片段还是整条"。两者分开，长度坏了顶多丢一块，类型坏了顶多丢一条记录；挤在一起，一个损坏就同时毁掉两个判断依据。

### 第十三步：sync 打开时到底 sync 了几次

一次 `Write` 最多一次 `Sync`，而且它 sync 的是**整条被合并的记录**。如果队列里有五个写者被合并，而只有队首要求 `sync`，那么这一次 `Sync` 就把五个写者的数据一起落到盘上——后面四个等于白捡了持久性。

这一点有直接的使用含义：高并发 + 偶尔有同步写时，同步写的实际代价被摊薄了；但反过来，同步写必须等自己成为队首才能开工——`BuildBatchGroup` 遇到"当前写者要 sync、队首不要 sync"会 `break`，所以同步写永远不会被塞进一个不 fsync 的批次里。它排在一串异步写后面时，先等前面那组提交完，再自己领一段区间、把后面几个异步写者一起带进自己的同步记录。**`sync` 的代价取决于它排在第几位，而不取决于自己批次的大小**。

## 一次操作里数据怎么变

拿一次具体的写走完：库里有 41 号之前的记录，`LastSequence` 是 41；memtable 里已经有 `user:17` 的 20 号版本值 `v1`；现在执行一次 `Put("user:17", "v2")`，`sync` 保持默认 `false`。

| 步 | 动作 | log 文件 | memtable | `last_sequence_` |
|---|---|---|---|---|
| 0 | 起点 | 已有一条 31 字节记录，块内偏移 31 | 两条 entry，`user:17` 最高版本 20 | 41 |
| 1 | `DB::Put` 组批次 | 未动 | 未动 | 41 |
| 2 | 入队等待队首、`MakeRoomForWrite` 判空间够 | 未动 | 未动 | 41 |
| 3 | `SetSequence(batch, 42)` | 未动 | 未动 | 41 |
| 4 | `AddRecord` 追加 | 31 → 62 字节，多一条 `kFullType` | 未动 | 41 |
| 5 | `sync=false`，跳过 `Sync` | 字节停在页缓存 | 未动 | 41 |
| 6 | `InsertInto` | 未动 | 三条 entry，`user:17` 42 号排到 20 号前面 | 41 |
| 7 | `SetLastSequence(42)` 并唤醒 | 未动 | 未动 | 42 |

三点值得留意。**第一步到第三步，log 文件一个字节都没变**——批次是在内存里拼的，序号也是写在内存里的批次头上。**第四步之后到第六步之前，日志里有、memtable 里没有**：这是唯一一段"已经持久但还不可见"的窗口，它存在的时间很短，而且因为锁已释放、序号还没推进，读者查不到这条记录——从外部看，这次写在第六步和第七步之间不会露出任何中间态。**第六步之后到第七步之前，memtable 里有、序号没推**：读者按 41 号取快照，跳表里那个 42 号节点会因为序列号更大而被 `Seek` 跳过。

<figure class="wiki-viz" data-viz="put-state-diff" data-kind="state-diff" data-title="一次 Put 前后：log 文件尾部多出 31 字节，memtable 多出一条 19 字节的 entry"></figure>

### 为什么日志必须先于 memtable

因为 memtable 里的数据没有独立耐久性，而读者读的是 memtable。如果先插 memtable 再写日志，日志失败时内存里已经有了这条记录，`InsertInto` 外面那个 `if (status.ok())` 就失去意义；更糟的是这次写返回了错误、调用方可能重试或放弃，而读者却已经能读到它——**一个"报告失败但实际生效"的写入，是比丢失更难处理的状态**。

反过来，日志先写、memtable 后插，失败时内存干净，返回错误与事实一致；成功时两边都有，耐久与可见同时成立。这不是风格问题，是两种失败模式下"返回值和现实是否一致"的问题。

### 为什么序号推进必须在插入之后

`SetLastSequence` 是读者可见性的闸门。`Get` 进来先取 `LastSequence()` 当快照号，然后 `Seek` 到"第一个不大于快照号的版本"。如果序号在插入之前就推进了，读者可能拿到一个覆盖了尚未插入内容的快照号——查询会漏掉本该看见的数据，或者更糟，看到一个批次的前半部分而看不到后半部分。

顺序反过来也不行：如果先推进序号再写日志，而日志失败，那么一个"从未持久化的序号"被当成已提交，后续重放会从这个虚高的位置继续编号，中间那段永久空洞——数据看起来丢了，但其实连日志都没有。

### 为什么 memtable 里是"多版本"而不是"覆盖"

`MemTable::Add` 只做插入，不查重、不替换。同一 user key 的两次写产生两个跳表节点，按序号降序排列，新的在前。读的时候 `MemTable::Get` 用 `LookupKey` 构造一个带目标序号的查找键，`Seek` 落在"第一个不小于它的条目"上，天然就是该序号下最新的版本。

这个设计让"覆盖写"变成"遮蔽写"：旧版本还在，只是排在后面永远读不到，直到 compaction 把它丢掉。所以 `Put` 一次同一个 key，磁盘占用是涨的，不是平的——这是 LSM 写放大最直接的一块来源，也是为什么 leveldb 需要 compaction。

## 关键取舍

### 取舍一：默认 `sync=false`，把持久性交给自己选

代价是默认配置下机器断电会丢最近若干次写。代码只做到 `Flush`，字节进了操作系统页缓存就算数。要让"`Put` 返回即落盘"成立，调用方必须显式把 `WriteOptions::sync` 置真，并且接受每次写多一次 fsync 的代价——在机械盘上这是毫秒级的，吞吐会掉一个数量级。

换成默认 `sync=true` 会怎样：单条写的延迟直接由磁盘决定，批量导入这种场景会慢到不可用。**leveldb 选的是"默认快、需要时自己加保险"，代价是把一个正确性开关交给了调用方，而忘记加它的人不会收到任何警告**。

### 取舍二：只有队首写者做 I/O，其余全部排队

代价是写路径上有了一次强制串行化：同一时刻只有一个线程在追加日志、插 memtable。即使你有 32 个核，写的吞吐上限也由这一个线程加磁盘决定。

换成每个写者各自追加、各自 fsync 会怎样：日志文件需要按偏移分配区间，fsync 的次数等于写者数，磁盘会被随机打断，整体吞吐反而更差；而且"一批原子"的语义没了。**用一次串行换掉 N 次 fsync，代价是单次写的排队延迟随并发上升**——这也是为什么 `BuildBatchGroup` 里有那个 128KB 的收紧规则：别让一个小写排在巨无霸后面等太久。

### 取舍三：序号烧进批次头，而不是每条记录各带一个

代价是日志格式有了"隐式依赖"：读端必须相信批次头里的序号，靠 `count` 累加推出每条记录的序号。如果 `count` 和实际记录数不一致，整条记录就被判为损坏（`Iterate` 里有对账），哪怕字节本身完好。

换成每条记录各带 8 字节序号会怎样：日志体积直接涨一截，而且失去了那条对账手段——`count` 和实际数不一致这种损坏就查不出来了。**用一点点格式耦合换掉每条 8 字节的开销和一条自检能力，这个交换在写密集场景里是值的**。

### 取舍四：`sync` 失败就让整库进入失败态，而不是返回可重试的错误

代价很重：一次 fsync 失败之后，这个 `DBImpl` 实例后续所有写都返回同一个错误，调用方唯一的出路是关库、重开、重新走恢复。这不是"重试一下就好"的接口。

为什么不做成可重试？因为 fsync 失败之后日志文件的状态是**不确定**的——那条记录可能已经在盘上、可能没有。如果允许继续写，后续记录的序号会从这条不确定的记录之后继续编，恢复时可能出现"42 号丢了、43 号却在"的局面，而 `43` 依赖 `42` 的话（同 key 覆盖），结果就是错的数据。**宁可让整库停下，也不接受一个说不清状态的日志**，这是把不确定性挡在数据之外的选择。

### 取舍五：单写者时不复制批次

代价是 `WriteBatch` 头部的序号会被就地改写——调用方传进来的那个对象，`Write` 返回之后它的 `rep_` 前 8 个字节已经不是你填的值了。任何"复用同一个批次再写一次"的用法都会踩到这一点。

换成永远复制进 `tmp_batch_` 会怎样：每次单条 `Put` 都多一次 12 字节加数据的内存拷贝和一次字符串重新分配。**省掉这次拷贝的前提是"批次是调用方的一次性对象"这个隐含假设**，它没写在任何注释里，只写在一个 `if (result == first->batch)` 的分支里。

## 边界与常见误解

**误解一：以为 `sync=false` 就会丢数据。** 实际只在机器断电、内核崩溃这类"操作系统都没了"的情况下丢。进程崩溃（包括 `kill -9`）不丢，因为 `EmitPhysicalRecord` 里的 `Flush` 已经把字节交给了操作系统，`write()` 已经返回。源码注释把这两档语义写得很清楚：`sync=false` 等价一次 `write()`，`sync=true` 等价 `write()` 加 `fsync()`。

**误解二：以为 `AddRecord` 里的 `Flush` 就是 fsync。** 不是。`WritableFile::Flush` 只是把 leveldb 自己这一层的缓冲推给内核，`Sync` 才是真正的 `fsync`。代码里两者是两个不同的调用点：`EmitPhysicalRecord` 每条物理记录都 `Flush`，`Sync` 只在 `options.sync` 为真时由 `Write` 调一次。把这两个混起来，就会得出"每条记录都 fsync 了"的错误结论，进而算错写放大。

**误解三：以为日志是后台线程异步刷的。** 没有这样的线程。`AddRecord` 就在写者自己的线程里同步执行，追加、算 CRC、`Flush` 一气做完；只有 memtable 落盘和 compaction 才有后台线程。这也解释了为什么慢盘上 `Put` 会直接变慢——它确实在等 I/O。

**误解四：以为并发写各写各的日志记录。** 实际只有队首写者动手，其余在条件变量上等；相邻批次会被 `BuildBatchGroup` 合并成一条记录，一次追加一次 fsync。更要紧的是**合并组共享一个命运**：这条记录写失败，整组写者的 `status` 都被设成同一个错误，不存在"我这半条成功了"。

**误解五：以为 `sync` 写者能被合并进任意批次，或者以为合并方向是对称的。** 都不对。`BuildBatchGroup` 里那句是 `if (w->sync && !first->sync) break;`——**当前这批写者要同步、而队首不要同步**时才断开。反过来的组合（队首要同步、后面的不要）是允许合并的，那些后面的写者等于白捡了一次落盘。为什么方向只能这样：队首不做 fsync，把同步写塞进它的记录里，那个写者会以为自己的数据已经落盘。反过来队首要 fsync，把异步写带上，没有人受损。**合并的方向性来自"谁承担 fsync 成本"，不是来自谁能获益**，这是这一小段代码里最容易看反的地方。

**误解六：以为 memtable 里每个 key 只有一条记录。** 不是。每次 `Put` 都插入一个新节点，同 key 多版本共存，按序号降序排列，新版本遮蔽旧版本但旧版本仍然占空间。`MemTable::Get` 之所以能直接 `Seek` 到正确答案，正是因为这个排序把"最新版本"排在了"第一个不小于查找键"的位置上。

**误解七：以为序号每写一条就加一、全局连续。** 序号是按批次预留区间的：`SetSequence` 写入 `last + 1`，然后局部变量一次性加上 `Count`。所以中间那个值在批次写入过程中是"已预留但未提交"的。如果崩溃发生在写日志之后、`SetLastSequence` 之前，重放会从日志里读回同一个序号——**序号跟着字节走，内存里那份 `last_sequence_` 只是缓存，MANIFEST 里那份是快照**。另外日志没落盘的那一批会让序号留下空洞：单调但不连续，这是允许的。

**误解八：以为日志文件写完就可以删。** 不是。旧 log 文件要等对应的 `imm_` 真的落成 L0 表、而且 `LogAndApply` 把新的 `logfile_number_` 写进 MANIFEST 之后，才被 `RemoveObsoleteFiles` 清掉。那条判据在源码里就是一行：`keep = ((number >= versions_->LogNumber()) || (number == versions_->PrevLogNumber()))`——编号小于当前 `LogNumber` 的日志才允许删。中间任何时候崩溃，恢复都能从旧日志里把数据补回来。还有一处容易漏：`RemoveObsoleteFiles` 开头先查 `if (!bg_error_.ok()) return;`，**后台出错之后就完全不回收文件了**，理由是"不知道新版本到底提交没有"，宁可留着垃圾也不误删。**日志的保留期由"数据另有持久副本"这一刻决定，不是由"这个 memtable 已经不在前台"决定**。

**误解九：以为 `Write` 失败可以原样重试同一批次。** 分两种，而且两种的处置完全不同。日志追加失败（`AddRecord` 返回错误）时 `if (status.ok())` 挡住了 `InsertInto`，内存干净，库也还能继续用；但日志文件里可能留下半条记录——恢复时那条会因为长度或 CRC 不过被判 `kBadRecord` 整块丢弃，所以重试产生的第二条完整记录不会和它打架。真正致命的是 `Sync` 失败：`RecordBackgroundError` 把 `bg_error_` 置上，此后所有写都立刻返回同一个错误，重试同一批次只会拿到同样的错误，唯一出路是关库重开走恢复。**同一个函数返回的错误，重试语义可能完全不同**，取决于它是哪一步失败的。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `db/db_impl.cc` | `DB::Put` | 单条写包成只含一条记录的 `WriteBatch` |
| `db/db_impl.cc` | `DBImpl::Write` | 排队、领号、写日志、插 memtable、推进序号、唤醒后继 |
| `db/db_impl.cc` | `BuildBatchGroup` | 合并相邻批次，`sync` 边界与体积上限两处断点 |
| `db/db_impl.cc` | `MakeRoomForWrite` | 空间判断、L0 减速/停写、memtable 与 log 文件同批切换 |
| `db/db_impl.cc` | `RecoverLogFile` | 逐条读日志重放进新 memtable，超预算就落 L0 表 |
| `db/write_batch.cc` | `WriteBatchInternal::SetSequence` | 把序号写进批次头偏移 0，写日志之前完成 |
| `db/write_batch.cc` | `InsertInto` | 用 `MemTableInserter` 把批次逐条灌进 memtable |
| `db/write_batch.cc` | `MemTableInserter` | 每条记录消耗一个序号，`sequence_` 自增 |
| `db/write_batch.cc` | `WriteBatch::Iterate` | tag 分派与 `count` 对账，坏批次直接报 Corruption |
| `db/memtable.cc` | `MemTable::Add` | Arena 中排出一条 entry，跳表插入 |
| `db/memtable.cc` | `MemTable::Get` | 用 `LookupKey` 定位同 key 下不晚于快照的版本 |
| `db/log_writer.cc` | `Writer::AddRecord` | 32KB 分块，按 `begin`/`end` 选四种类型 |
| `db/log_writer.cc` | `EmitPhysicalRecord` | 7 字节头、含类型字节的 CRC、`Flush` |
| `db/log_format.h` | `kBlockSize` | 固定 32768，块内偏移与分片都围绕它 |
| `db/log_format.h` | `kHeaderSize` | 4 加 2 加 1，块尾不足 7 字节就零填充 |
| `db/log_reader.cc` | `ReadRecord` | 按类型重组 FIRST/MIDDLE/LAST，返回一条逻辑记录 |
| `db/log_reader.cc` | `kBadRecord` | 校验失败时丢弃整块缓冲，不信任被改坏的长度 |
| `db/db_impl.h` | `Writer` | 批次裸指针、`sync`、`done`、条件变量四件套 |
| `db/db_impl.h` | `writers_` | 写者队列，只有队首推进 |
| `db/version_set.h` | `SetLastSequence` | 提交点：断言只增，写入全局最大序号 |
| `db/dbformat.h` | `kMaxSequenceNumber` | 2 的 56 次方减一，底部 8 位留给类型 |
| `db/skiplist.h` | `FindGreaterOrEqual` | 从最高层下切找第一个不小于目标的节点 |
| `db/skiplist.h` | `RandomHeight` | 每四分之一概率升一层，上限 12 层 |
| `util/arena.cc` | `AllocateFallback` | 超过四分之一块单独分一块，否则新开 4KB 块 |

## 参考

- [leveldb 官方仓库](https://github.com/google/leveldb)：本文所有符号的出处，`db/` 与 `util/` 两个目录覆盖了整条写路径。
- [leveldb 日志格式说明 doc/log_format.md](https://github.com/google/leveldb/blob/main/doc/log_format.md)：32KB 块、四种记录类型与 CRC 覆盖范围的上游说明，与本文第六步逐条对得上。
- [leveldb 实现说明 doc/impl.md](https://github.com/google/leveldb/blob/main/doc/impl.md)：从写入到 compaction 的整体路线图，本文只展开了它的前一段。
- [leveldb 项目文档索引 doc/index.md](https://github.com/google/leveldb/blob/main/doc/index.md)：其余文档的入口，`table_format.md` 是下一页要读的东西。

## 与主核 / AI 的关系

主核的写入路径目前是"先写页再更新缓存"，没有独立的预写日志。对照这一页，五条工程启示：

1. **两个副本各自负责一件事时，顺序就是契约。** 日志负责耐久、memtable 负责速度，谁先谁后决定了"失败之后返回值与现实是否一致"。给 agent 定这类流程时，不能只说"两边都写"，必须把顺序和每步失败后的状态写进规格，否则它很可能选一个人看起来更顺、但破坏一致性的顺序。
2. **"提交点"要显式存在。** 这里它是 `SetLastSequence` 那一行，读者可见性全挂在它上面。如果一段代码里找不到这样一个"一行就能说清提交含义"的地方，通常意味着可见性边界是模糊的，agent 改动时最容易在这里引入竞态。
3. **失败分两类，接口要能区分。** 日志追加失败可以不污染内存、可以重试；fsync 失败必须让整库停下。同一个返回值携带了两种语义，调用方只能靠文档判断——这是 agent 生成重试逻辑时最常见的错误来源，写这类代码时应该把两类错误分成不同的返回值。
4. **批量合并要留反向保护。** `BuildBatchGroup` 里那个 128KB 的收紧规则不是优化，是防御：别让一个小请求被邻居拖住。给 agent 设计任何"批处理提吞吐"的方案时，都要同时给出"小请求的延迟上限"，否则吞吐数字好看、尾延迟爆掉。
5. **格式里的隐式依赖要能被自检。** 序号放在批次头里是省字节的，代价是必须相信 `count`；`Iterate` 里那句对账就是这个隐式依赖的护栏。让 agent 生成紧凑格式时，记得同时要求它生成一条自检——没有自检的紧凑格式，坏起来是静默的。
