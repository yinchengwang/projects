---
project: rocksdb
feature: block-table-format
title: 块式 SSTable 格式与迭代器
page_type: feature
schema_version: 1
refs:
  - path: table/block_based/block_builder.cc
    symbols: [BlockBuilder, Add, Finish]
  - path: table/block_based/block_based_table_builder.cc
    symbols: [BlockBasedTableBuilder, WriteBlock, Add, Flush]
  - path: table/format.cc
    symbols: [Footer, BlockHandle]
---

## 一句话职责

用前缀压缩 + 重启点把有序 KV 编成数据块，再由 footer 中的 BlockHandle 定位索引与元块，形成可二分查找的不可变 SST 格式。

## 机制是什么

**Block-Based Table 是 RocksDB 的默认 SST 格式**。文件头注释（`table/block_based/block_builder.cc` 第 10–36 行）完整描述了数据块布局：每个 entry 是 `shared_bytes varint32 + unshared_bytes varint32 + value_length varint32 + key_delta + value`；每 K 个 key 做一次 restart point（不压缩前缀、存完整 key）；块尾是 `restarts: uint32[num_restarts] + num_restarts`。**「前缀压缩 + 周期性完整 key」让字典序相近的 key 大幅省空间，同时保留二分查找能力**。

**`BlockBuilder` 还带一个有意思的优化**：匿名命名空间的 `UniformDataTracker` 用 Welford 在线算法计算相邻 restart key 间距的变异系数（CV）。如果 key 分布均匀（CV 低于阈值），可启用 binary search + hash index 的混合索引（`kDataBlockBinaryAndHash`）。**「用运行时统计决定索引结构」是 data path 上的自适应优化**。

**`BlockBasedTableBuilder` 负责整文件结构**：先写数据块，再写 index block（每个数据块的 last key → BlockHandle）、filter block、properties block、compression dictionary，最后写 footer。**每个逻辑块在磁盘上由一个 `BlockHandle(offset, size)` 定位**，footer 存 index handle 与 meta index handle。

**`Footer` 在 `table/format.h` 中声明（第 314 行 `class Footer`），其 `DecodeFrom(Slice input, uint64_t input_offset, uint64_t enforce_table_magic_number)` 在 `table/format.cc` 第 451 行实现；写侧由 `FooterBuilder::Build` 在第 311 行完成**。`BlockHandle` 的编码同样在 `table/format.cc`（第 88 行 `BlockHandle::EncodeTo` 用 `PutVarint64Varint64(dst, offset_, size_)`）。文件 magic number 放在文件末尾 8 字节，`ReadTableMagicNumber` 从 `file_size - kMagicNumberLengthByte` 读取。**「magic + footer 在文件尾部」让 reader 一次尾部读就能定位全文件结构**。

**`BlockBuilder` 的构造参数本身就是格式全貌**：`block_restart_interval`、`use_delta_encoding`、`use_value_delta_encoding`、`DataBlockIndexType`、`data_block_hash_table_util_ratio`、`ts_sz`、`persist_user_defined_timestamps`、`is_user_key`、`use_separated_kv_storage`、`uniform_cv_threshold`、`use_common_prefix`。**「一个构造器列出所有格式开关」说明块格式是高度参数化的，而不是一套固定布局**。

**index block 也是块**：它与 data block 共用 `BlockBuilder`，只是 key 是 internal key 而 value 是 `BlockHandle`（编码为 varint 偏移 + varint 长度）。**「索引即数据」让两级查找复用同一套编码与解码逻辑**。

## 怎么实现的

**`BlockBuilder::Add`（第 259 行）逐条追加 entry**：比较当前 key 与上一个 key 的最长公共前缀作为 `shared_bytes`，剩余部分写入 `unshared_bytes`；每 `block_restart_interval_` 个 key 强制 `shared_bytes = 0` 并把当前 offset 压入 `restarts_`。value 原样存储不压缩（注释第 18 行「Values are stored as-is」）。`Finish`（第 210 行）把 restart 数组与数量追加到尾部，返回整个块的 `Slice`。**「块是不可变字节序列」让写完即可计算 checksum 并交给 block cache**。

**`BlockBasedTableBuilder::Add` 把 internal key 写入当前 data block**。当块大小达到 `block_size` 时调用 `Flush` → `WriteBlock` 把块压缩、加 checksum、写入底层文件，并在 index builder 里记录「该块最后一个 internal key → BlockHandle」。`WriteBlock` 的调用点在 builder 内部多处，说明所有逻辑块（data、index、filter、properties）都走同一写入路径。**「统一的块写入路径」保证 checksum 与压缩处理一致**。

**`Footer` / `BlockHandle` 的定位链**：reader 打开文件先读尾部 `kMagicNumberLengthByte` 字节拿到 magic 与 footer，从 footer 解出 index block 的 `BlockHandle`；读 index block 后按 key 二分找到目标 data block 的 handle；再读 data block，在块内用 restart 数组二分。**「两级二分 + 前缀解压」把点查 I/O 降到 2 次块读**。

**块格式的版本演进**：文件头 NOTE1 说明 `format_version >= 4` 的 index block 省略 value_length，因为长度可以从 varint 自描述。**「格式版本号 + 有条件字段省略」是 RocksDB 在紧凑性与兼容性之间的常见取舍**。

**footer 的长度常量说明版本差异**：`kVersion0EncodedLength` 与 `kNewVersionsEncodedLength` 决定读尾部多少字节；`format.h` 还定义 `kMinSupportedBbtFormatVersionForRead` / `...ForWrite` 与 `FormatVersionUses*` 一组谓词（如 `FormatVersionUsesIndexHandleInFooter`、`FormatVersionUsesContextChecksum`、`FormatVersionUsesValueDeltaEscape`、`FormatVersionUsesMetaindexGap`、`FormatVersionUsesCommonKeyPrefix`）。**「用谓词问格式版本能力」比散落的条件判断可靠得多**，也让「哪个版本启用哪个特性」成为可查询的事实。

## 关键取舍

**源码事实：** `table/block_based/block_builder.cc`（617 行）第 10–36 行注释完整给出 entry 格式（shared/unshared/value_length varint32 + key_delta + value）与 trailer（restarts + num_restarts），并说明每 K 个 key 一个 restart point 用于二分查找；第 56–89 行 `UniformDataTracker` 用 Welford 算法计算 key 间距 CV；第 210 行 `Finish`，第 259 行 `Add`。`table/format.cc`（951 行）第 88–100 行 `BlockHandle::EncodeTo` 用 `PutVarint64Varint64(offset_, size_)`，第 52–86 行 `ReadTableMagicNumber` 从文件末尾读取 magic。`table/block_based/block_based_table_builder.cc` 定义 `BlockBasedTableBuilder::WriteBlock`/`Add`/`Flush`。

**架构推论：** 「前缀压缩 + restart」是 B+ 树页内 key 压缩的 LSM 版，**用顺序性换空间，用重启点换可查找性**。

**架构推论：** 「块不可变 + checksum」让 block cache 可以安全共享块，**缓存层不必理解块的产生过程**。

**架构推论：** 「footer 在尾部」让打开 SST 只需一次尾部随机读，**元数据定位与文件写入顺序天然一致**。

**架构推论：** 「按 CV 自适应索引」说明 hot path 值得为数据分布做特化，但代价是额外状态与分支。

**而有一处主核明显更强：「TOAST 式大字段外置」。** 主核 `storage/value.c` / `record.c` 对超长字段做 TOAST 外置，行内只存指针；RocksDB 的 block 虽然可压缩，但单个 value 仍内联在块中，**超大 value 会撑大块并恶化缓存效率**（后续 blob 机制才解决）。对 agent 工程而言，**「大对象要不要内联」是存储格式设计的早期决策**。

对 agent 工程最直接的价值有五条。其一，**「有序 + 前缀压缩」**：日志/事件按 key 排序后压缩收益大。其二，**「不可变块 + checksum」**：缓存共享必须建立在不可变产物上。其三，**「尾部元数据」**：一次尾部读定位全文件。其四，**「自适应索引」**：热路径可按数据分布特化。其五，**「大对象外置」**：超大字段不要内联进高频块。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `table/block_based/block_builder.cc` | `BlockBuilder` | 数据块构造器（前缀压缩 + restart） |
| `table/block_based/block_builder.cc` | `Add` / `Finish` | 追加 entry 与收尾 restart 数组 |
| `table/block_based/block_based_table_builder.cc` | `BlockBasedTableBuilder` | 整文件 SST 构造 |
| `table/block_based/block_based_table_builder.cc` | `WriteBlock` / `Flush` | 压缩、checksum、写入 |
| `table/format.cc` | `Footer` / `BlockHandle` | 文件尾部元数据与块定位 |

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [BlockBuilder 源码](https://github.com/facebook/rocksdb/blob/main/table/block_based/block_builder.cc)
- [RocksDB Wiki: BlockBasedTable Format](https://github.com/facebook/rocksdb/wiki/RocksDB-BlockBasedTable-Format)
- [LevelDB Table Format](https://github.com/google/leveldb/blob/main/doc/table_format.txt)

## 与主核 / AI 的关系

RocksDB 的块式 SST 与主核（多模态数据库内核 `engine/db/`）的 `storage/page.c` + `storage/record.c` 在「**磁盘上如何组织可快速定位的记录**」上给出两种答案。

**「不可变块 + 前缀压缩 vs 可变页 + slotted record」是根本差异。** RocksDB 的块写完后永不修改，用前缀压缩省空间；主核的页是可变缓冲，元组以 slotted 数组组织，支持原地更新。**前者适合一次写入多次读取，后者适合频繁更新**。

**「两级 BlockHandle 二分 vs B+ 树内部页导航」是第二种差异。** RocksDB 从 footer 到 index block 再到 data block 做两次二分；主核从 B+ 树根节点逐层下降到叶子页。**前者是稀疏索引 + 块内二分，后者是稠密树结构**。

**「footer 在尾部 vs 页头元信息」是第三种差异。** RocksDB 把定位信息集中在文件尾，打开时一次读；主核每页头部都有页号、LSN、校验——**元数据分散但每页自描述**。

**「checksum 覆盖整块 vs 页级 CRC」接近同构**，但 RocksDB 的 checksum 与压缩绑定在 WriteBlock 中统一处理。

**而有一处主核明显更强：「TOAST 大字段外置与可见性一致」。** 主核的 TOAST 指针与 MVCC 版本链配合，大字段的旧版本可被 VACUUM 回收；RocksDB 的 value 内联在块里，**大 value 随整块重写，放大 compaction 成本**（blob 机制才缓解）。

对 agent 工程最直接的价值有五条。其一，**「有序 + 前缀压缩」**：按 key 排序的事件日志压缩收益大。其二，**「不可变块 + checksum」**：缓存共享依赖不可变产物。其三，**「尾部元数据」**：一次读定位全文件。其四，**「自适应索引」**：热路径按分布特化。其五，**「大对象外置」**：超大字段不要内联进高频块。
