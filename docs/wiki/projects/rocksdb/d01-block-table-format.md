---
project: rocksdb
feature: block-table-format
title: 块式 SSTable 格式与迭代器
page_type: feature
schema_version: 2
refs:
  - path: table/block_based/block_builder.cc
    symbols: [BlockBuilder, Add, Finish]
  - path: table/block_based/block_based_table_builder.cc
    symbols: [BlockBasedTableBuilder, WriteBlock, Add, Flush]
  - path: table/format.cc
    symbols: [Footer, BlockHandle]
---

<figure class="wiki-viz" data-viz="rocksdb-d01-block-table-format" data-kind="flow-chart" data-title="块式 SSTable 格式与迭代器：前缀压缩、restart 点与两级索引"></figure>

## 一句话职责


用前缀压缩 + 重启点把有序 KV 编成数据块，再由 footer 中的 BlockHandle 定位索引与元块，形成可二分查找的不可变 SST 格式。

把有序的内部键值流写成 RocksDB 默认的块式 SST 文件：切成约 4 KB 的数据块，块内对键做前缀压缩并每 16 条留一个完整键的 restart 点供二分，索引块复用同一 BlockBuilder 记录「每块最后键 → 块句柄」，文件末尾的 Footer 只存索引与元索引句柄和 magic，使打开文件只需读尾部即可定位任意数据块。

## 先讲个场景

一个 SST 文件里可能有几十万条按内部键排好序的键值。点查一个键时，当然不能从头扫。BlockBasedTable 的做法是把有序的键值流切成一个个数据块（默认约 4 KB 一块），块内相邻的键往往共享很长的公共前缀（内部键以 user key 开头，同一前缀的键挨在一起），于是块内做前缀压缩；但纯前缀压缩后无法随机访问，所以每隔固定条数留一个「完整键」的起点（restart point），块尾附上这些起点的偏移数组。查找时先在索引块里找到目标可能落在哪个数据块，再在数据块的 restart 数组上二分、落进一个小区间后线性扫描几条。

文件末尾固定放一个 Footer，里面只有两个句柄：索引块在哪里、元索引块在哪里，再加一个 8 字节的 magic。于是打开文件只需读末尾几十个字节，就能顺着索引找到任意一个数据块。这一页讲的就是这套「数据块前缀压缩 + 两级索引 + 尾部 Footer」的物理格式。

## 数据结构长什么样


### 一个数据块内部的字节

`BlockBuilder` 把所有 entry 拼进一个 `std::string buffer_`：

| 部分 | 编码 | 说明 |
|---|---|---|
| 每条 entry 头 | `varint32 shared` + `varint32 unshared` + `varint32 value_length` | 前缀长度、剩余键长、值长 |
| key 增量 | `char[unshared]` | 键去掉公共前缀后的剩余字节 |
| value | `char[value_length]` | 原样存放 |
| 块尾 restarts | `uint32[num_restarts]` | 每个 restart 点的 entry 起始偏移（相对块首） |
| 块尾计数 | `uint32 num_restarts` | restart 点个数 |

restart 点每 `block_restart_interval`（默认 16）条出现一次：该条 entry 的 `shared = 0`，key 完整存储；它的偏移被 `restarts_.push_back(buffer_.size())` 记下。`BlockBuilder` 的成员就是 `buffer_`、`restarts_`、`counter_`（距上一个 restart 的条数）、`last_key_`、`finished_`。

### 索引块：同样是 BlockBuilder 写出的块

索引块由同一个 `BlockBuilder` 构造，只是每条 entry 的 key 是「该数据块的最后一个内部键」，value 是一个 `BlockHandle` 的 varint 编码（偏移 + 长度）。因此索引块内部也是前缀压缩的——相邻数据块的最后键同样共享前缀；索引块自己有 restart 数组，也有一个位于元索引里的句柄。若数据块很多，索引可能采用两级的 `TwoLevelIterator`（顶层索引 → 子索引 → 数据块）。

### `BlockHandle` 与 `Footer`

`BlockHandle` 两个成员 `offset_`、`size_`（都是 `uint64_t`），`EncodeTo` 用 `PutVarint64Varint64(dst, offset_, size_)` 把两个 varint 顺序写入。`Footer` 固定长度，编码包含 `metaindex_handle_`、`index_handle_`，新版本还有 `checksum` 与 `footer_version`，最后 8 字节是 magic number（由 `TableOptions` 的格式版本决定具体值）。`ReadTableMagicNumber` 读取文件末尾 8 字节来校验这是不是一个合法的表文件，`Footer::DecodeFrom` 再解出两个句柄。

### 表属性与元索引

`TableProperties` 是一个大结构体，记录条目数、删除数、原始键值字节数、键的最小最大值、压缩统计、过滤统计、`column_family_id`、`user_defined_timestamps_persisted` 等；它被序列化写进 properties block。元索引块是一条「块名 → BlockHandle」的表，读者据此按名字找到 properties、compression dictionary、filter 等块。

### 过滤器块与属性块的角色

除了数据块与索引块，文件里还有两类读者会用到的块。过滤器块存放按整文件或按分区构建的位图，读者拿到目标键后先问它「可能含有吗」，回答否就完全不必读数据块，这是减少读放大的第一道闸门。属性块是键值对形式的统计与描述信息，它本身也要被序列化成一个块并写进文件，以便读者在不知道构建过程配置的情况下仍能知道这一文件里有多少条、删除了多少条、压缩算法是什么、各压缩层的字节数、键的最小与最大值等等。这两类块都不按 key 排序、不参与块内二分，它们的位置都通过元索引块以名字索引到。

### 分区索引与两级迭代

当数据块很多时，把所有「最后键到句柄」的条目都放在一个索引块里，会让这个索引块本身变得很大、每次打开都要整个读进来。此时可以把索引也切成若干分区，顶层索引的条目指向分区索引的句柄，分区索引再指向数据块，形成「顶层索引、分区索引、数据块」三级。读者遍历文件时，底层是一个能在数据块之间前进的迭代器，上面套一层索引迭代器，再上面可能还有一层顶层索引迭代器；每次当前数据块耗尽，就往上一层要下一个句柄并加载对应块，这就是所谓两级迭代器的通用形态。

## 机制是什么


**Block-Based Table 是 RocksDB 的默认 SST 格式**。文件头注释（`table/block_based/block_builder.cc`）完整描述了数据块布局：每个 entry 是 `shared_bytes varint32 + unshared_bytes varint32 + value_length varint32 + key_delta + value`；每 K 个 key 做一次 restart point（不压缩前缀、存完整 key）；块尾是 `restarts: uint32[num_restarts] + num_restarts`。**「前缀压缩 + 周期性完整 key」让字典序相近的 key 大幅省空间，同时保留二分查找能力**。

**`BlockBuilder` 还带一个有意思的优化**：匿名命名空间的 `UniformDataTracker` 用 Welford 在线算法计算相邻 restart key 间距的变异系数（CV）。如果 key 分布均匀（CV 低于阈值），可启用 binary search + hash index 的混合索引（`kDataBlockBinaryAndHash`）。**「用运行时统计决定索引结构」是 data path 上的自适应优化**。

**`BlockBasedTableBuilder` 负责整文件结构**：先写数据块，再写 index block（每个数据块的 last key → BlockHandle）、filter block、properties block、compression dictionary，最后写 footer。**每个逻辑块在磁盘上由一个 `BlockHandle(offset, size)` 定位**，footer 存 index handle 与 meta index handle。

**`Footer` 在 `table/format.h` 中声明，其 `DecodeFrom(Slice input, uint64_t input_offset, uint64_t enforce_table_magic_number)` 在 `table/format.cc` 实现；写侧由 `FooterBuilder::Build` 在完成**。`BlockHandle` 的编码同样在 `table/format.cc`（ `BlockHandle::EncodeTo` 用 `PutVarint64Varint64(dst, offset_, size_)`）。文件 magic number 放在文件末尾 8 字节，`ReadTableMagicNumber` 从 `file_size - kMagicNumberLengthByte` 读取。**「magic + footer 在文件尾部」让 reader 一次尾部读就能定位全文件结构**。

**`BlockBuilder` 的构造参数本身就是格式全貌**：`block_restart_interval`、`use_delta_encoding`、`use_value_delta_encoding`、`DataBlockIndexType`、`data_block_hash_table_util_ratio`、`ts_sz`、`persist_user_defined_timestamps`、`is_user_key`、`use_separated_kv_storage`、`uniform_cv_threshold`、`use_common_prefix`。**「一个构造器列出所有格式开关」说明块格式是高度参数化的，而不是一套固定布局**。

**index block 也是块**：它与 data block 共用 `BlockBuilder`，只是 key 是 internal key 而 value 是 `BlockHandle`（编码为 varint 偏移 + varint 长度）。**「索引即数据」让两级查找复用同一套编码与解码逻辑**。

### 为什么用块而不是直接用一个全局有序数组

一个 SST 动辄几十兆，把整个文件作为一个压缩单元既不现实（压缩比差、随机读要解压整文件）也不利于缓存（一次点查要缓存整份数据）。切成约 4 KB 的数据块之后，压缩以块为单位、缓存以块为单位（`BlockBasedTable::Rep` 通过 `BlockCache` 缓存解压后的块），索引只需记录每个块的位置与最后键。块大小因此成了读放大与索引大小的旋钮：块越大，一次读要多解压越多字节；块越小，索引条目越多。

## 怎么实现的


**`BlockBuilder::Add`逐条追加 entry**：比较当前 key 与上一个 key 的最长公共前缀作为 `shared_bytes`，剩余部分写入 `unshared_bytes`；每 `block_restart_interval_` 个 key 强制 `shared_bytes = 0` 并把当前 offset 压入 `restarts_`。value 原样存储不压缩（「Values are stored as-is」）。`Finish`把 restart 数组与数量追加到尾部，返回整个块的 `Slice`。**「块是不可变字节序列」让写完即可计算 checksum 并交给 block cache**。

**`BlockBasedTableBuilder::Add` 把 internal key 写入当前 data block**。当块大小达到 `block_size` 时调用 `Flush` → `WriteBlock` 把块压缩、加 checksum、写入底层文件，并在 index builder 里记录「该块最后一个 internal key → BlockHandle」。`WriteBlock` 的调用点在 builder 内部多处，说明所有逻辑块（data、index、filter、properties）都走同一写入路径。**「统一的块写入路径」保证 checksum 与压缩处理一致**。

**`Footer` / `BlockHandle` 的定位链**：reader 打开文件先读尾部 `kMagicNumberLengthByte` 字节拿到 magic 与 footer，从 footer 解出 index block 的 `BlockHandle`；读 index block 后按 key 二分找到目标 data block 的 handle；再读 data block，在块内用 restart 数组二分。**「两级二分 + 前缀解压」把点查 I/O 降到 2 次块读**。

**块格式的版本演进**：文件头 NOTE1 说明 `format_version >= 4` 的 index block 省略 value_length，因为长度可以从 varint 自描述。**「格式版本号 + 有条件字段省略」是 RocksDB 在紧凑性与兼容性之间的常见取舍**。

**footer 的长度常量说明版本差异**：`kVersion0EncodedLength` 与 `kNewVersionsEncodedLength` 决定读尾部多少字节；`format.h` 还定义 `kMinSupportedBbtFormatVersionForRead` / `...ForWrite` 与 `FormatVersionUses*` 一组谓词（如 `FormatVersionUsesIndexHandleInFooter`、`FormatVersionUsesContextChecksum`、`FormatVersionUsesValueDeltaEscape`、`FormatVersionUsesMetaindexGap`、`FormatVersionUsesCommonKeyPrefix`）。**「用谓词问格式版本能力」比散落的条件判断可靠得多**，也让「哪个版本启用哪个特性」成为可查询的事实。

### 写路径上块与索引的协作

`BlockBasedTableBuilder::Add` 把每条内部键值交给 `data_block`（一个 `BlockBuilder`），同时把它喂给 `filter_block` 的构建器并更新 `TableProperties`。`Flush()` 时：`Slice raw = data_block.Finish()`；若配置了压缩则 `compression_ctx->CompressBlock` 得到压缩后字节；`WriteBlock(handle, block_contents, BlockType::kData)` 把块写到文件并返回 `BlockHandle`；`index_block.Add(last_key, handle.Encode())` 记入索引；若启用了分区索引，还要把 `index_value` 喂给 `index_builder`。`Finish()` 依次 `Flush` 最后一个数据块、写过滤块、写属性块、写元索引块、写索引块，最后构造 `FooterBuilder` 写出 Footer。

### 读路径上两级定位

`BlockBasedTable::Open` 读 Footer 并解出 `index_handle` 与 `metaindex_handle`，读元索引找到 properties 与 filter，读索引得到 `index_reader`（可能是 `IndexBlockReader` 或分区索引的 `PartitionedIndexReader`）。`Get` 时先用 filter 判断 `KeyMayMatch`，再用 `index_iter->Seek(target)` 找到第一个 `last_key >= target` 的数据块句柄，然后 `BlockFetcher` 读该块（经 block cache；未命中时从文件读、解压、校验）。最后在 `Block::Iter` 上 `Seek` 目标内部键。

## 一次操作里数据怎么变


### 三条键依次 Add 进一个数据块

设 restart 间隔为 3，三条内部键 `"a1"`、`"a2"`、`"a3"`，值各为 `"v1"`、`"v2"`、`"v3"`（这里为讲解把内部键简化为普通字节串）：

1. `Add("a1","v1")`：`counter_=0 < 3`，没有上一条 key（`last_key_` 空），公共前缀为 0。写 `shared=0, unshared=2, vlen=2`，再写 `a1`、`v1`。`last_key_="a1"`，`counter_=1`。此时偏移 0 尚未记入 restarts。
2. `Add("a2","v2")`：`counter_=1 < 3`，与 `"a1"` 的公共前缀长度为 1（`a`）。写 `shared=1, unshared=1, vlen=2`，再写增量 `"2"` 与 `"v2"`。`last_key_="a2"`，`counter_=2`。
3. `Add("a3","v3")`：`counter_=2 < 3`，公共前缀长度 1，写 `shared=1, unshared=1`，增量 `"3"` 与 `"v3"`，`counter_=3`。
4. 第四条 `Add("b0","v4")`：`counter_ == 3` → 不压缩，`restarts_.push_back(buffer_.size())` 记下当前偏移，`counter_=0`，`shared=0, unshared=2`，写完整 `"b0"` 与 `"v4"`；随后 `counter_=1`。

`Finish()` 把 `restarts_` 数组（若干 uint32）与 `num_restarts` 追加到 `buffer_` 尾部并返回整个 `Slice`。这个不可变字节串就是压缩（可选）、算 CRC、写进 SST 的那个数据块。

### 块被刷进文件时发生什么

`BlockBasedTableBuilder::Add` 先调用当前 `data_block.Add`，并累加属性统计、把 key 喂给过滤构建器。当 `data_block.CurrentSizeEstimate()` 达到 `block_size`，调用 `Flush()`：对 `data_block.Finish()` 的字节做压缩（若配置了压缩算法），写进文件得到 `BlockHandle(offset, size)`，再把「这条数据块的最后键 → 这个句柄」追加进 `index_block`。于是文件里每多一个数据块，索引块里就多一条条目。

### 读一个键时文件里哪些字节被访问

假设要查内部键 `user:42@1000`。读者先看过滤器：若整文件过滤器说「一定不含有」，本次查找立即结束，一个数据块都不碰。否则它在索引里找第一个最后键不小于目标的数据块——比如是第 37 号块，于是从块缓存里取它；缓存未命中则按句柄的偏移与长度从文件读这段字节，必要时解压、核对校验和，再放进缓存。在块内，读者先在重启点偏移数组上二分，落到某两个重启点之间，再从那一个重启点开始逐条解码键增量，累加公共前缀还原完整键，比较到找到目标或超过目标为止。若块内没有找到匹配的键，读者就继续看下一层文件或下一个数据块句柄，而不是重新读整个索引。

### 写一个键时文件里哪些字节被改动

写入过程中，数据块是先在内存里由块构建器攒起来的，每来一条键值就向缓冲区尾部追加编码字节并更新统计；攒到估计大小接近目标，就把整个缓冲区交给压缩器（若配置），把结果写入文件并记下它的偏移与长度，然后往索引块里追加一条「这一块的最后键到刚才那个句柄」。因此写一个键只会追加到一个正在攒的数据块缓冲区与内存里的索引缓冲，直到触发了滚动才真正产生一次块级写入。索引块本身也是攒到一定大小（或文件写完）才被压缩并写到文件里的。

## 边界与常见误解

1. **「一个数据块里每条键都存完整字节」——不是。** 非 restart 点的条目只存与上一条键的公共前缀之后的增量；只有 restart 点才存完整键。restart 间隔默认为 16，因此每 16 条至少有一条完整键。
2. **「块内查找是纯二分」——默认是二分加线性。** 先在 restart 数组上二分定位区间，再在区间内顺序解码至多 `block_restart_interval` 条。启用 `kDataBlockBinaryAndHash` 时还会加一个 hash 表来加速点查。
3. **「索引块是另一套格式」——同一套。** 索引块也由 `BlockBuilder` 写出，同样前缀压缩、同样带 restarts 数组；区别只在键与值的含义。
4. **「Footer 在文件开头」——在文件末尾。** 先读最后 8 字节校验 magic，再按已知的 Footer 长度读回 `index_handle` 与 `metaindex_handle`。
5. **「块内压缩对每个值也做」——值原样存储。** 块内的前缀压缩只作用于键；整体压缩（如 LZ4、ZSTD）是按块对整块字节做的，与键前缀压缩是两层不同的机制。
6. **「格式只有一种固定布局」——高度参数化。** `BlockBuilder` 的构造参数列出了 restart 间隔、是否启用键/值增量编码、块内索引类型、hash 表比例、时间戳大小、是否持久化用户时间戳、是否使用公共前缀等开关，不同版本、不同配置写出的块可以有不同布局。

## 关键取舍


**源码事实：** `table/block_based/block_builder.cc`注释完整给出 entry 格式（shared/unshared/value_length varint32 + key_delta + value）与 trailer（restarts + num_restarts），并说明每 K 个 key 一个 restart point 用于二分查找； `UniformDataTracker` 用 Welford 算法计算 key 间距 CV； `Finish`， `Add`。`table/format.cc` `BlockHandle::EncodeTo` 用 `PutVarint64Varint64(offset_, size_)`， `ReadTableMagicNumber` 从文件末尾读取 magic。`table/block_based/block_based_table_builder.cc` 定义 `BlockBasedTableBuilder::WriteBlock`/`Add`/`Flush`。

**架构推论：** 「前缀压缩 + restart」是 B+ 树页内 key 压缩的 LSM 版，**用顺序性换空间，用重启点换可查找性**。

**架构推论：** 「块不可变 + checksum」让 block cache 可以安全共享块，**缓存层不必理解块的产生过程**。

**架构推论：** 「footer 在尾部」让打开 SST 只需一次尾部随机读，**元数据定位与文件写入顺序天然一致**。

**架构推论：** 「按 CV 自适应索引」说明 hot path 值得为数据分布做特化，但代价是额外状态与分支。

**而有一处主核明显更强：「TOAST 式大字段外置」。** 主核 `storage/value.c` / `record.c` 对超长字段做 TOAST 外置，行内只存指针；RocksDB 的 block 虽然可压缩，但单个 value 仍内联在块中，**超大 value 会撑大块并恶化缓存效率**（后续 blob 机制才解决）。对 agent 工程而言，**「大对象要不要内联」是存储格式设计的早期决策**。

对 agent 工程最直接的价值有五条。其一，**「有序 + 前缀压缩」**：日志/事件按 key 排序后压缩收益大。其二，**「不可变块 + checksum」**：缓存共享必须建立在不可变产物上。其三，**「尾部元数据」**：一次尾部读定位全文件。其四，**「自适应索引」**：热路径可按数据分布特化。其五，**「大对象外置」**：超大字段不要内联进高频块。

### 前缀压缩与随机访问的交换

前缀压缩的压缩率高，因为内部键共享 user key 前缀；但压缩后的键没有固定长度、也不能独立解码，所以不能在压缩流上做二分。RocksDB 用「周期性 restart 点」折中：每 16 条存一个完整键并记偏移，二分在这些完整键上进行，落进区间后再顺序解码。restart 间隔越小，二分越细、但压缩率越低；越大，压缩率越高、但块内线性扫描越长。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `table/block_based/block_builder.cc` | `BlockBuilder` | 数据块构造器（前缀压缩 + restart） |
| `table/block_based/block_builder.cc` | `Add` / `Finish` | 追加 entry 与收尾 restart 数组 |
| `table/block_based/block_based_table_builder.cc` | `BlockBasedTableBuilder` | 整文件 SST 构造 |
| `table/block_based/block_based_table_builder.cc` | `WriteBlock` / `Flush` | 压缩、checksum、写入 |
| `table/format.cc` | `Footer` / `BlockHandle` | 文件尾部元数据与块定位 |

### 符号与文件对应

- `table/block_based/block_builder.cc` / `block_builder.h`：`BlockBuilder` 的 `Add`、`Finish`、`Reset`、构造参数；匿名命名空间的 `UniformDataTracker`。
- `table/block_based/block_based_table_builder.cc`：`BlockBasedTableBuilder` 的 `Add`、`Flush`、`WriteBlock`、`Finish`。
- `table/format.h` / `table/format.cc`：`Footer`、`BlockHandle` 的编码与解码（`Footer::DecodeFrom`、`BlockHandle::EncodeTo`）。
- `table/block_based/block_based_table_reader.cc`：`BlockBasedTable::Open`、`Get`、`NewIterator`。
- `table/block_based/block.cc`：`Block::Iter` 的 `Seek` 与 restart 数组上的二分。

## 参考



- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [BlockBuilder 源码](https://github.com/facebook/rocksdb/blob/main/table/block_based/block_builder.cc)
- [RocksDB Wiki: BlockBasedTable Format](https://github.com/facebook/rocksdb/wiki/RocksDB-BlockBasedTable-Format)
- [LevelDB Table Format](https://github.com/google/leveldb/blob/main/doc/table_format.txt)

- [RocksDB Wiki：Block-Based Table Format](https://github.com/facebook/rocksdb/wiki/Rocksdb-BlockBasedTable-Format)
- [RocksDB Wiki：Index Block 与 Partitioned Index](https://github.com/facebook/rocksdb/wiki/Index-Block-Format)
- [block_builder.cc 源码](https://github.com/facebook/rocksdb/blob/main/table/block_based/block_builder.cc)

- [RocksDB Wiki：Block-Based Table 格式说明](https://github.com/facebook/rocksdb/wiki/Rocksdb-BlockBasedTable-Format)
- [RocksDB Wiki：分区索引与索引块格式](https://github.com/facebook/rocksdb/wiki/Index-Block-Format)
- [block_based_table_builder.cc 源码](https://github.com/facebook/rocksdb/blob/main/table/block_based/block_based_table_builder.cc)

## 与主核 / AI 的关系

RocksDB 的块式 SST 与主核（多模态数据库内核 `engine/db/`）的 `storage/page.c` + `storage/record.c` 在「**磁盘上如何组织可快速定位的记录**」上给出两种答案。

**「不可变块 + 前缀压缩 vs 可变页 + slotted record」是根本差异。** RocksDB 的块写完后永不修改，用前缀压缩省空间；主核的页是可变缓冲，元组以 slotted 数组组织，支持原地更新。**前者适合一次写入多次读取，后者适合频繁更新**。

**「两级 BlockHandle 二分 vs B+ 树内部页导航」是第二种差异。** RocksDB 从 footer 到 index block 再到 data block 做两次二分；主核从 B+ 树根节点逐层下降到叶子页。**前者是稀疏索引 + 块内二分，后者是稠密树结构**。

**「footer 在尾部 vs 页头元信息」是第三种差异。** RocksDB 把定位信息集中在文件尾，打开时一次读；主核每页头部都有页号、LSN、校验——**元数据分散但每页自描述**。

**「checksum 覆盖整块 vs 页级 CRC」接近同构**，但 RocksDB 的 checksum 与压缩绑定在 WriteBlock 中统一处理。

**而有一处主核明显更强：「TOAST 大字段外置与可见性一致」。** 主核的 TOAST 指针与 MVCC 版本链配合，大字段的旧版本可被 VACUUM 回收；RocksDB 的 value 内联在块里，**大 value 随整块重写，放大 compaction 成本**（blob 机制才缓解）。

对 agent 工程最直接的价值有五条。其一，**「有序 + 前缀压缩」**：按 key 排序的事件日志压缩收益大。其二，**「不可变块 + checksum」**：缓存共享依赖不可变产物。其三，**「尾部元数据」**：一次读定位全文件。其四，**「自适应索引」**：热路径按分布特化。其五，**「大对象外置」**：超大字段不要内联进高频块。
