---
project: rocksdb
feature: wal-format-writer
title: WAL 分块记录格式与写入
page_type: feature
schema_version: 2
refs:
  - path: db/log_writer.cc
    symbols: [Writer, AddRecord, EmitPhysicalRecord, kHeaderSize]
  - path: db/log_format.h
    symbols: [kHeaderSize, kBlockSize, RecordType]
---

<figure class="wiki-viz" data-viz="rocksdb-b01-wal-format-writer" data-kind="flow-chart" data-title="WAL 分块记录格式与写入：32 KB 块、7 字节头与分片类型"></figure>

## 一句话职责


把逻辑写记录切成固定大小块内的物理记录，附加 CRC 与类型标签后顺序写入 WAL 文件，作为崩溃恢复的重放源。

把一条条 WriteBatch 字节流按 32 KB 定长块写进预写日志：每条物理记录由 4 字节校验和、2 字节长度、1 字节类型组成，超长记录按首片/中片/尾片拆分续写到下一块，块尾不足一个头时填零对齐，并用类型字节携带压缩声明、时间戳大小与前驱日志校验信息。

## 先讲个场景

进程正在写 RocksDB，每条 `WriteBatch` 先被追加到 WAL 再进 MemTable。此时机器断电。重启后恢复线程要从 WAL 里把每一条批原样读出来重放。它面对的是一串连续的字节，怎么知道哪 4 字节是校验和、哪条记录在哪结束、一条记录跨了块怎么拼？

RocksDB 的答案是 LevelDB 沿用下来的分块日志格式：文件切成固定 32 KB 的块，每块里放若干物理记录，每条物理记录以 7 字节头开始——4 字节 masked CRC32c、2 字节负载长度、1 字节类型。一条逻辑记录（一个 WriteBatch）放不下时被切成 First、Middle…、Last 若干分片，跨块续写。类型字节既说明分片位置，也携带元数据：压缩声明、时间戳大小、前驱 WAL 校验信息，甚至最高位被规定为「可安全忽略」位以支持格式演进。

理解这套格式，才能理解为什么恢复能精确定位损坏点、为什么老版本能读新版本写的文件而不报错、以及为什么每条物理记录的头里要同时有长度和类型两个字段。

## 数据结构长什么样


### 物理记录头

普通（legacy）头 7 字节：

| 偏移 | 宽度 | 字段 | 说明 |
|---|---|---|---|
| 0..3 | 4 | checksum | masked crc32c，覆盖 type、payload（以及 recyclable 的 log number） |
| 4..5 | 2 | length | 负载字节数，小端 16 位 |
| 6 | 1 | type | `RecordType` 枚举值 |

recyclable 头 11 字节：在 type 之后多 4 字节 `log_number_` 的低 32 位。`Writer` 的成员 `header_size_` 在构造时按 `recycle_log_files` 决定取 `kHeaderSize`(7) 还是 `kRecyclableHeaderSize`(11)，`block_offset_` 记录当前块内写到的位置。

### RecordType 枚举（`db/log_format.h`）

`enum RecordType : uint8_t` 的取值：`kZeroType=0`（预分配文件保留）、`kFullType=1`、`kFirstType=2`、`kMiddleType=3`、`kLastType=4`；回收复用的 `kRecyclableFullType=5` … `kRecyclableLastType=8`；`kSetCompressionType=9`；`kUserDefinedTimestampSizeType=10`、`kRecyclableUserDefinedTimestampSizeType=11`；`kPredecessorWALInfoType=130`、`kRecyclePredecessorWALInfoType=131`。常量 `kRecordTypeSafeIgnoreMask = 1 << 7`：未知类型若第 8 位置位，reader 应安全忽略。`kMaxRecordType` 是 `kRecyclePredecessorWALInfoType`。

### Writer 的构造状态

`Writer(WritableFileWriter* file, uint64_t log_number, bool recycle_log_files, bool manual_flush)`：保存 `dest_`、`log_number_`、`block_offset_(0)`、`manual_flush_`、`recycle_log_files_`，设 `header_size_`；并在构造函数里预计算 `type_crc_[i] = crc32c::Value(&t, 1)` 这个 256 项的 CRC 表——对每个可能的类型字节先算好 CRC 初值，写记录时直接从表中取。

### 一条逻辑记录的物理分片

假设逻辑记录长 L 字节、当前块剩余空间 R。若 R < header_size_，先填零跳到新块；然后一个分片能装 `avail = R' - header_size_` 字节。第一片取 `min(L, avail)`，类型 `kFirstType`（若 L <= avail 则是 `kFullType`）；后续片依次 `kMiddleType`；最后一片 `kLastType`。每片的负载长度写在头的 length 字段里，reader 按它读取。

### 为什么每个字符都值得说清楚

把 WAL 文件想象成一盒排好的抽屉：整盒固定长度三十二千字节，每隔这么多字节就换一个新盒子，盒子之间没有任何间隔标记，读的人只能靠偏移量自己数。每个抽屉里的东西有三样：先是一根标签条，写着这份内容的校验码、长度和类别；紧接着就是内容本身，长度正好等于标签上写的数。因为标签长度固定、标签自己又明确写了后面跟多少字节，读的人从盒子开头一路往下，每读一个标签就能跳过一个完整的抽屉，永远不会迷路。

标签上的三样各有分工。校验码管「这份内容有没有被写坏」，长度管「内容到哪里结束」，类别管「这一片是独立一条，还是长记录的第一片、中间片、最后一片」。前两样是数值，最后一样其实是一张很小的词表：零留给预分配的空白文件，一到四分别是完整、开头、中间、结尾，五到八是文件回收复用时同名不同编号的版本，九用来声明后面所有记录采用哪种压缩算法，十和十一记录用户自定义时间戳占几个字节，一百三十和一百三十一是给日志链做前后校验用的。一百二十八这一位被单独约定为「可以安全忽略」：往后新增的类别只要把这一位置上，旧版本的读程序遇到它就会静静地跳过去，而不会大喊文件损坏。这样的安排让格式可以一代代往前长，而旧程序依旧能读新程序写出的日志。

除了类别，长度的上限也值得留意。它只有两个字节，所以一片内容最多六万五千五百三十五字节；而块本身只有三万二千七百六十八字节，减去七个字节的头，实际一片最多也就三万二千七百六十一字节。回收复用的文件用的是另一种头，在类别后面再多四个字节，存的是日志编号的低三十二位；它让读程序能识别「这一片并不是当前这份日志的内容」，从而在文件被反复复用时跳过上一次留下的旧记录。之所以只说低三十二位，是因为要靠这三十二位撞车需要复用大约四十亿份之前的日志，这在现实中根本不会出现，省下四个字节更划算。

### 一个小例子把字段对起来

假设格式是普通（非回收）模式，当前写到块内偏移一百处，要写一条五字节负载的完整记录。因为剩余空间远大于头长，既不用填零也不需要拆分；头里的长度写五，类别写一，校验码是对「类别字节加这五个负载字节」整体算出来的。写完后偏移从一百变为一百一十二，文件里就多了这十二个字节的东西。下次再写就从一百一十二接着往下。读程序拿到这一片，先校验，再看类别是一，就知道整条记录就在这里，不需要再等后续分片。

## 机制是什么



**WAL（Write-Ahead Log）是 RocksDB 持久性的第一道闸门**：写线程先把 `WriteBatch` 字节流追加到 WAL 并 flush，再插入 memtable。**顺序写日志保证即使进程崩溃，未刷盘的数据也能重放**。

**格式定义在 `db/log_format.h`**：文件以 `enum RecordType : uint8_t` 定义记录类型——`kZeroType=0`（预分配文件保留）、`kFullType=1`、`kFirstType=2`、`kMiddleType=3`、`kLastType=4`，以及 Recyclable 系列的 5–8、`kSetCompressionType=9`、用户自定义时间戳类型 10/11，甚至还有用于 WAL 校验的 `kPredecessorWALInfoType=130`。**注释特别说明「Unknown type of value with the 8-th bit set will be ignored」**——这是向前兼容的逃生阀：老版本 reader 遇到新类型记录可以跳过。常量 `kBlockSize = 32768`（32 KB），`kHeaderSize = 4+2+1 = 7` 字节（checksum 4 + length 2 + type 1），recyclable 头多 4 字节 log number。**「固定块 + 定长头」让 reader 能按顺序扫描并精确定位损坏点**。

**`RecordType` 的四分法（Full/First/Middle/Last）是分片机制的核心**：一条逻辑记录可能跨多个 32 KB 块，头部的类型字节告诉 reader 如何拼接。**这是 LevelDB 沿用下来的经典格式**，RocksDB 又叠加了 recyclable、压缩、WAL 校验等扩展。

**块尾不足一个头时填零**：`AddRecord` 里 `leftover < header_size_` 时先 `Append` `leftover` 个零字节再跨块。**注释「we never leave < header_size bytes in a block」既是断言也是格式约定**——reader 因此可以假定「块内剩余空间一定够读一个头」，不需要处理半头情况。

**recyclable 头的额外 4 字节是 log number 的低 32 位**：`EmitPhysicalRecord` 把 `log_number_` 编进 `buf + 7` 并纳入 CRC。注释解释了为什么只存低 32 位——「we will fail to detect an old record if we recycled a log from ~4 billion logs ago, but that is effectively impossible」。**「用概率论证换 4 字节」是格式设计里常见的取舍**。

**`kRecordTypeSafeIgnoreMask` 是第三个设计点**：类型值第 8 位置 1 表示「可安全忽略」。这让新版本能写入新类型记录（如 WAL 校验信息、用户自定义时间戳大小），而老版本 reader 按规则跳过而不报损坏。**「忽略位」把「格式演进」与「向后兼容」从冲突变成正交**。

### 为什么物理记录不直接以长度为界，还要类型字节

长度只告诉你「这一片有多长」，类型告诉你「这一片在整条逻辑记录里的位置」：Full 自成一条；First 开始一条新记录；Middle 续接；Last 结束。没有类型字节，reader 在文件中间开始读（例如从一个旧日志的中间恢复）时无法判断当前字节是逻辑记录的开头还是分片的中段。另外类型字节还兼作元数据通道——压缩声明、时间戳大小、前驱 WAL 校验信息都以「一条类型不同的记录」的形式出现，reader 只需一个 switch 就能把它们与数据记录分开。

### 分片循环的实质：一个「先看还剩多少空间」的循环

每写一条逻辑记录，写程序都进一个循环，循环的每一轮只做三件事：先看当前块还剩多少字节，不够放一个头就把块尾全部填零并回到新块开头；然后在剩余空间里切出尽量大但不超过头后可用容量的一片；再判断这一片是不是整条记录的第一片、是不是最后一片，据此选出类别，把这一片连同它的头交给底层写入并推进块内偏移。只要这条记录还有字节没写完，就再循环一轮：下一轮一开始就会发现块内剩余空间为零，于是回到新块开头继续写剩下的部分。被拆开的几片在物理上分别位于两块的开头和末尾，在读程序看来它们由开头片、若干中间片、结尾片连成一条完整的逻辑记录。

### 为什么长度不能替代类别

有人会问：头里既然有长度，读程序一路按长度跳过不就行了吗，何必要类别字节。问题出在「从中间开始读」的恢复场景。崩溃之后，日志文件的末尾往往有写了一半的片段，而一个旧日志文件被复用后开头还残留着上一轮写的垃圾。如果只有长度，读程序无法判断眼前这一片是某条记录的起点还是中途的一片，只能盲信长度往前跳，一步错则后面全错位。有了类别字节，读程序看到开头片就知道要开始攒，看到中间片发现没有攒过就报「缺少开头」，看到完整片就知道可以立刻交出一条记录；元数据类型也是这样被识别出来的，读程序一段分支就能把数据和声明分开处理。

## 怎么实现的


**`Writer::AddRecord`（`db/log_writer.cc`）接收一个 `Slice` 与序号**，用 `do { ... } while (s.ok() && (left > 0 || compress_remaining > 0))` 循环分片。每轮先算 `leftover = kBlockSize - block_offset_`；如果剩余空间小于 `header_size_`，就用 0 字节填满块尾（`dest_->Append(Slice("\x00...", leftover))`）并把 `block_offset_` 归零。**注释「Invariant: we never leave < header_size bytes in a block」说明了块的尾部永不足以放一个头**。

**每个分片的类型由 `begin` 与 `end` 两个布尔决定**：`begin && end` → Full，`begin` → First，`end` → Last，否则 Middle；启用 log recycling 时换成对应的 `kRecyclable*Type`。然后调用 `EmitPhysicalRecord(write_options, type, ptr, fragment_length)`。若启用 WAL 压缩，`compress_->Compress` 会把整条记录流式压缩成多个分片，`compress_remaining` 驱动循环继续——**压缩与分片在同一层完成，避免两次拷贝**。

**`Writer::EmitPhysicalRecord`是物理写入的核心**。它把长度写入 `buf[4]`/`buf[5]`（小端 16 位），类型写入 `buf[6]`；CRC 计算很有讲究：构造函数里预计算 `type_crc_[i] = crc32c::Value(&t, 1)`（对类型字节做 CRC），写记录时 `crc = crc32c::Extend(crc, buf+7, 4)`（recyclable 的 log number）、`payload_crc = crc32c::Value(ptr, n)`，再用 `crc32c::Crc32cCombine` 合并，最后 `crc32c::Mask(crc)` 适配存储。**「header 与 payload 分开算再合并」让 CRC 覆盖类型、log number 与数据，且能增量计算**。最后两次 `Append`：头 + payload，并递增 `block_offset_`。

**`Writer::AddCompressionTypeRecord`**要求 `block_offset_ == 0`（必须是 WAL 第一条记录），用 `kSetCompressionType` 记录声明压缩算法，然后创建 `StreamingCompress`。**「格式协商记录放在文件头」让 reader 在重放前就知道如何解压**。

**三处辅助写入路径**：`WriteBuffer` 把缓冲刷到文件；`Close` 关闭并释放 `WritableFileWriter`；析构函数里主动调用 `WriteBuffer(WriteOptions())` 并把线程操作状态临时置为 `OP_UNKNOWN`。**「析构时兜底刷缓冲」是幂等关闭的体现**——即使调用方忘了 flush，数据也不至于丢在用户态缓冲里。

**`MaybeSwitchToNewBlock` 与 `MaybeAddPredecessorWALInfo`**：前者保证元数据记录从新块开头写（避免跨块）；后者在启用 `track_and_verify_wals_` 且前驱信息已初始化时写入一条 `kPredecessorWALInfoType` 记录，用于恢复时校验 WAL 链的顺序。**「链式校验信息」让多文件 WAL 的完整性可以被证明，而不只是逐文件 CRC 通过**。

**压缩声明有硬约束**：`AddCompressionTypeRecord` 第一行就是 `assert(block_offset_ == 0)`，注释「Should be the first record」。写入失败则退化为 `kNoCompression` 并继续。**「自描述格式」带来顺序约束，但用断言把它变成编译期可见的契约**。

### 块尾填充与 `block_offset_` 的维护

`AddRecord` 每轮先 `const int64_t leftover = kBlockSize - block_offset_;`。若 `leftover < header_size_`（`header_size_` 为 7 或 11）：`if (leftover > 0) dest_->Append(Slice("\x00\x00...", leftover))` 把剩余字节填零；然后 `block_offset_ = 0`。随后 `const size_t avail = kBlockSize - block_offset_ - header_size_;` 与 `const size_t fragment_length = (left < avail) ? left : avail;` 决定本片大小。类型判断写作 `bool begin = (left == data->size()); bool end = (left == fragment_length);`——用剩余长度是否等于原始长度判断「是不是第一片」，用「这一片是否吃完了剩余」判断「是不是最后一片」。写完一片后 `block_offset_ += header_size_ + fragment_length`、`left -= fragment_length`，并把 `data` 的指针前移。循环条件是 `while (s.ok() && (left > 0 || compress_remaining > 0))`。

### CRC 的增量计算

构造函数 `Writer(...)` 里 `for (unsigned int i = 0; i < kMaxRecordType + 1; i++) { unsigned char t = static_cast<unsigned char>(i); type_crc_[i] = crc32c::Value(&t, 1); }`。写记录时 `uint32_t crc = type_crc_[t];`；recyclable 分支 `crc = crc32c::Extend(crc, buf + 7, 4)` 把 log number 纳入；再 `uint32_t payload_crc = crc32c::Value(ptr, n); crc = crc32c::Crc32cCombine(crc, payload_crc, n); crc = crc32c::Mask(crc);`。`Crc32cCombine` 利用 CRC 的线性性质把两段的 CRC 合并为一段的 CRC，避免把类型字节与负载拼到同一个临时缓冲区再算一遍。

## 一次操作里数据怎么变


### 具体字节：一条 5 字节负载的记录

假设 `block_offset_ = 100`，`recycle_log_files = false`，写入一条 5 字节的逻辑记录 `"abcde"`。此时 `leftover = 32768 - 100 = 32668 >= 7`，不填零；`avail = 32668 - 7 = 32661`；`fragment_length = min(5, 32661) = 5`；`begin = true, end = true` → 类型 `kFullType = 1`。

`EmitPhysicalRecord` 写下 12 字节：

- `buf[0..3]`：`Mask(Crc32cCombine(type_crc_[1], crc32c::Value("abcde", 5), 5))`
- `buf[4..5]`：`0x05 0x00`
- `buf[6]`：`0x01`
- 随后是 5 字节 `"abcde"`

`block_offset_` 从 100 变为 112。文件里这 12 字节就是一条物理记录，reader 读到 `type=1` 就知道整条逻辑记录到此为止。

### 跨块时块尾的填充

若 `block_offset_ = 32763`，`leftover = 5 < 7`：`AddRecord` 先写 5 个零字节把块填满，`block_offset_ = 0`；然后在新块开头写头与分片。这 5 个零永远不会被当成记录解析——reader 的 `ReadPhysicalRecord` 在 `block_offset_` 已到块尾或剩余不足一个头时直接跳过该块尾部。

### 压缩打开后的变化

`AddCompressionTypeRecord` 在 `block_offset_ == 0` 时写入一条 `kSetCompressionType` 记录（负载为压缩算法与参数），并创建 `StreamingCompress`。此后 `AddRecord` 不再按原始 `data` 的长度分片，而是把数据喂给压缩器，压缩器输出的字节流再按块切成物理记录；循环条件里的 `compress_remaining > 0` 就是为这种情况准备的。恢复时 reader 读到该声明记录就 `InitCompression`，后续物理记录解压后再拼。

### 写失败与关闭

`EmitPhysicalRecord` 先 `dest_->Append(头)` 再 `dest_->Append(负载)`，任一返回非 OK 立即返回错误，`block_offset_` 只在两次 Append 都成功后才递增。`Writer::Close` 调 `WriteBuffer(write_options)` 把 `WritableFileWriter` 内部缓冲写出去；析构时若还没关也会再调一次 WriteBuffer 兜底。

### 一条长记录被拆开后，读程序怎么拼回去

读程序内部只保留两样状态：一个字符串缓冲区，和一个「当前是否正在拼一条分段记录」的布尔量。它每次向底层要一片物理记录。若拿到的是完整片，而此刻并没有在拼任何东西，就把这片当作一条逻辑记录直接交出去；若正在拼的时候又冒出一个完整片，说明上一条分段记录断了尾巴，于是先报一次「分段记录没有结尾」，再把完整片交出去，这种宽容是为照顾早期写程序留下的小毛病。若拿到的是开头片，先检查是否已有未结束的旧分段，有就同样报错清掉，然后把这一片拷进缓冲区并进入「正在拼」状态。中间片直接追加到缓冲区，若此前并不在拼，就报「缺少分段开头」。最后拿到结尾片，追加后把整段缓冲区作为一条逻辑记录交出去，并把「最后一次交给上层的记录结束位置」记下来——恢复过程正是靠这个位置判断哪些数据已经安全读过、哪些需要从日志文件里重放而不是重新写。

### 元数据类型在读程序里的副作用

读程序遇到普通数据片之外的类型时并不是简单跳过。九号记录是压缩声明，它会被解码成一个「采用哪种压缩算法与参数」的描述，并据此初始化一个解压器，之后读到的每一片都先过这个解压器再交给拼装逻辑；如果这条声明不是文件的第一条记录，读程序会报错，因为写程序那里有断言保证它只能出现在最开头。十号记录告诉读程序用户自定义的时间戳占几个字节，十一号是它的回收版本。一百三十号与一百三十一号是前驱日志的编号与大小，读程序用它来核对这条日志链是否连续、有没有中间被谁删掉了。这些声明本身也带校验和，因此它们一旦被写坏，同样会被当成损坏而报告出去。

## 边界与常见误解


1. **「WAL 记录头里的长度是整条逻辑记录的长度」——不是。** 它是当前这个分片（物理记录）的负载长度，16 位。整条逻辑记录可能由多个分片组成，总长由各分片长度累加得到。
2. **「块大小可调」——不可调。** `kBlockSize = 32768` 是编译期常量，reader 与 writer 共用同一个头文件里的定义；WAL 格式没有把块大小写进文件头，所以任何版本都必须用同一常量。
3. **「遇到未知类型就报损坏」——不一定。** 若未知类型的第 8 位（`kRecordTypeSafeIgnoreMask`）为 1，reader 把它当作可安全忽略的记录跳过；只有未置位的未知类型才按损坏处理。
4. **「填零是浪费空间」——是格式约定。** 块尾剩余不足一个头时填零，使 reader 永远不需要处理「头跨块」的情况；每块最多浪费 6 字节（recyclable 为 10 字节）。
5. **「recyclable 头的 log number 是完整的 64 位」——只有低 32 位。** 注释明确：若复用了约 40 亿个日志以前的文件才会检测不到旧记录，而这实际上不可能发生。
6. **「压缩声明可以写在任何位置」——不行。** `AddCompressionTypeRecord` 断言 `block_offset_ == 0`，且 reader 在 `first_record_read_` 之后遇到 `kSetCompressionType` 会报 "SetCompressionType not the first record"。

7. **「一条 WriteBatch 对应多条逻辑记录」——不对。** 一个 WriteBatch 的字节缓冲区作为一条逻辑记录交给日志写入，它可能被切成多个物理分片，但读回来后仍然是一条完整的逻辑记录；一批与一条逻辑记录是一一对应的。
8. **「长度字段允许一条很长记录不受限制」——受两重限制。** 一是长度字段本身只有十六位，二是块大小固定，所以每一片的上限既不超过六万五千五百三十五字节，也不超过当前块扣除头之后的剩余空间；超长记录只能靠分片延续，不能靠加大单片长度。

## 关键取舍


**源码事实：** `db/log_format.h`定义 `enum RecordType : uint8_t`，含 `kFullType=1`、`kFirstType=2`、`kMiddleType=3`、`kLastType=4` 及 recyclable 变体，注释「Unknown type of value with the 8-th bit set will be ignored」， `kBlockSize = 32768`， `kHeaderSize = 4+2+1`。`db/log_writer.cc`构造函数预计算 `type_crc_[i]`， `AddRecord` 按 `leftover < header_size_` 切块并填零尾，用 `begin`/`end` 选类型， `EmitPhysicalRecord` 用 `Crc32cCombine` 合并 header 与 payload CRC，要求压缩类型记录必须是首条（assert `block_offset_ == 0`）。

**架构推论：** 「固定块 + 类型字节」让恢复能精确定位不完整记录，代价是块尾最多浪费 7 字节——**用少量空间换可恢复性**。

**架构推论：** 「高位置 1 表示可忽略」是向前兼容的轻量设计：新类型记录能被老 reader 跳过——**格式升级不必同时升级所有 reader**。

**架构推论：** 「CRC 覆盖类型与 log number」防止分片被错误关联到别的 WAL——**校验范围要包含元数据而不只是数据**。

**架构推论：** 「压缩声明记录置于文件头」让格式自描述，但增加了一条必须首写的记录——**自描述性带来启动顺序约束**。

**而有一处主核明显更强：「WAL 记录的结构化查询与组提交可观测性」。** 主核 `wal/wal.c` 与 `wal/wal_hdr.c` 有明确头部结构与 `wal_group.c` 的组提交，锁与等待事件可通过 `common/lockstat.c` 观测；RocksDB 的 WAL 是字节流 + CRC，**缺少「按事务类型查询 WAL 记录」与「组提交组成」的系统视图**。对 agent 工程而言，**「日志格式自描述」与「日志内容可查询」是两个层次的需求**。

对 agent 工程最直接的价值有五条。其一，**「写前日志先落盘」**：agent 的状态变更要先记录再应用。其二，**「分片类型标记」**：长消息分段要标 First/Middle/Last。其三，**「向前兼容忽略位」**：新事件类型要让老消费者能跳过。其四，**「CRC 覆盖元数据」**：校验要包含类型与来源 ID。其五，**「格式自描述」**：在流开头声明版本/编码，避免消费者猜。

### 分块日志格式的代价与收益

固定 32 KB 块让恢复可以按块顺序扫描，并在块边界重新对齐；代价是每块尾部最多浪费 6 字节，且 writer 需要在每轮循环检查剩余空间。若改用变长帧（每帧带长度、不分块），写入更简单，但恢复时一旦长度字段本身损坏就无法重新对齐到下一个记录边界。分片 + 每片自带 CRC + 每片自带类型，使 reader 在丢掉一片后仍能从下一个块首继续尝试恢复——这是为「可恢复性」付的小空间代价。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `db/log_format.h` | `kHeaderSize` | 7 字节物理头（CRC4+len2+type1） |
| `db/log_format.h` | `kBlockSize` | 32 KB 块大小 |
| `db/log_format.h` | `RecordType` | Full/First/Middle/Last 等类型枚举 |
| `db/log_writer.cc` | `Writer` | WAL 写入器 |
| `db/log_writer.cc` | `AddRecord` | 逻辑记录分片 |
| `db/log_writer.cc` | `EmitPhysicalRecord` | CRC 计算与物理追加 |

### 相关文件

- `db/log_format.h`：`RecordType` 枚举、`kBlockSize`、`kHeaderSize`、`kRecyclableHeaderSize`、`kRecordTypeSafeIgnoreMask`、`kMaxRecordType`。
- `db/log_writer.h` / `db/log_writer.cc`：`Writer` 的构造、`AddRecord`、`EmitPhysicalRecord`、`AddCompressionTypeRecord`、`MaybeAddPredecessorWALInfo`、`Close`、`WriteBuffer`。
- `db/log_reader.h` / `db/log_reader.cc`：对端解析器（`Reader::ReadRecord`、`ReadPhysicalRecord`）。
- `db/wal_manager.cc`：WAL 文件集合管理（`WalManager::GetSortedWalFiles`）。

### 符号与文件对应

- 块大小、头长度、可回收头长度、各类别取值、安全忽略位与最大类别：都在 `db/log_format.h` 这一个头文件里以编译期常量给出，写程序与读程序共用同一份定义，所以不存在两边对不齐的可能。
- 写程序一侧的类名叫作日志写入器，它的构造函数根据是否回收复用决定头长，另外两个成员函数分别负责写一条逻辑记录与写一片物理记录，还有专门的函数写压缩声明与前驱日志信息，关闭时有一个函数负责把缓冲刷出。
- 读程序一侧存放于 `db/log_reader.cc`，主要入口是读一条记录，它内部再调用读一片物理记录的函数，所有异常都通过「报告损坏」这个出口上报。
- 日志文件的收集与排序在 `db/wal_manager.cc`，上层恢复时按这个顺序逐个文件重放。

## 参考



- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [WAL 格式源码：db/log_format.h](https://github.com/facebook/rocksdb/blob/main/db/log_format.h)
- [RocksDB Wiki: Write Ahead Log](https://github.com/facebook/rocksdb/wiki/Write-Ahead-Log)
- [LevelDB log_format.txt](https://github.com/google/leveldb/blob/main/doc/log_format.txt)

- [RocksDB Wiki：Write-Ahead Log 格式](https://github.com/facebook/rocksdb/wiki/Write-Ahead-Log-File-Format)
- [log_format.h 源码](https://github.com/facebook/rocksdb/blob/main/db/log_format.h)
- [LevelDB 日志格式文档（RocksDB 沿用的基础）](https://github.com/google/leveldb/blob/main/doc/log_format.md)

- [RocksDB Wiki：WAL 文件格式与回收复用说明](https://github.com/facebook/rocksdb/wiki/Write-Ahead-Log-File-Format)
- [LevelDB 日志格式文档（RocksDB 沿用并扩展的基础）](https://github.com/google/leveldb/blob/main/doc/log_format.md)
- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)

## 与主核 / AI 的关系

RocksDB 的 WAL 写入与主核（多模态数据库内核 `engine/db/`）的 `wal/wal.c` 在「**如何把内存中的变更安全地落到磁盘**」这个问题上给出两种实现风格。

**「字节流 + CRC vs 结构化记录 + 头部」是第一种差异。** RocksDB 的 `EmitPhysicalRecord` 写的是 `crc(4) + len(2) + type(1) + payload`，类型只占一个字节；主核的 `wal_hdr.h` 定义明确的 WAL 头结构，记录类型、长度、xid、LSN 都有独立字段——**结构化记录更占空间，但可以直接按字段解析与查询**。

**「分片类型四分法 vs 整记录写入」是第二种差异。** RocksDB 用 Full/First/Middle/Last 处理跨块记录；主核的 `wal.c` 按页/记录边界写入，超长记录由上层拆分——**分片逻辑放在哪一层，决定了恢复逻辑放在哪一层**。

**「CRC 覆盖元数据 vs 头部校验」是第三种差异。** RocksDB 把类型字节和 recyclable log number 都纳入 CRC，防止分片串档；主核的 `common/crc.c` 也做校验，但更依赖头部字段的显式一致性检查——**前者更紧凑，后者更可读**。

**「recyclable WAL vs WAL 段复用」是第四种差异。** RocksDB 用 `kRecyclable*Type` + log number 低 32 位支持文件回收复用；主核的 WAL 段轮换由 `wal_group.c` 管理，切换点显式记录——**两者都在解决「减少文件创建开销」，但 RocksDB 更偏向格式层，主核更偏向管理层**。

**而有一处主核明显更强：「WAL 的组提交与锁等待可观测」。** 主核有 `wal_group.c` 的组提交与 `common/lockstat.c` 的等待事件统计，能回答「这次 WAL flush 等了谁」；RocksDB 的 WAL writer 是单线程顺序写，**没有对应的「组提交成员与等待链」查询视图**。

对 agent 工程最直接的价值有五条。其一，**「写前日志先落盘」**：状态变更要先记录再应用。其二，**「分片类型标记」**：长消息分段要标边界。其三，**「向前兼容忽略位」**：新事件类型要让老消费者跳过。其四，**「CRC 覆盖元数据」**：校验含类型与来源 ID。其五，**「格式自描述」**：流开头声明版本/编码。
