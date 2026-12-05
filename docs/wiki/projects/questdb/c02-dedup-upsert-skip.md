---
project: questdb
feature: dedup-upsert-skip
title: Dedup 的 UPSERT 与 SKIP
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/io/questdb/std/Vect.java
    symbols: [dedupSortedTimestampIndex, mergeDedupTimestampWithLongIndexAsc, dedupMergeStrBinColumnSize]
  - path: core/src/main/c/share/dedup.cpp
    symbols: [Java_io_questdb_std_Vect_dedupSortedTimestampIndex, Java_io_questdb_std_Vect_mergeDedupTimestampWithLongIndexAsc, merge_dedup_long_index_int_keys]
  - path: core/src/main/c/share/dedup.h
    symbols: [dedup_column, column_pointer, get_null_value]
  - path: core/src/main/c/share/dedup_comparers.h
    symbols: [compare_dedup_symbol_column, compare_str_bin_dedup_column]
  - path: core/src/main/java/io/questdb/cairo/DedupColumnCommitAddresses.java
    symbols: [DedupColumnCommitAddresses, setDedupColumnCount, getAddress]
  - path: core/src/main/c/share/ooo.cpp
    symbols: [Java_io_questdb_std_Vect_mergeShuffle8BitWithTop, Java_io_questdb_std_Vect_oooMergeCopyStrColumn, Java_io_questdb_std_Vect_radixSortLongIndexAscInPlace]
---
## 一句话职责

去重（dedup）回答的是「同一时间戳（可选再加若干去重键列）上有多行时，保留哪一行」。QuestDB 把它做在**提交路径上**：`Vect` 暴露若干 `native` 方法，实际实现在 `core/src/main/c/share/dedup.cpp`；Java 侧只负责把「哪些列参与比较、每列的基址/长度/列顶/null 值」按 `dedup.h` 的 `dedup_column` 结构摆进一块原生内存，然后把这块内存的地址交给 C++。它不负责决定「这次提交要不要去重」（那是 `WalUtils.WAL_DEDUP_MODE_*` 与表定义的事），也不负责排序（排序由 `Vect.radixSortLongIndexAscInPlace` 等例程先做）。它回答的问题是：**「一个有序索引里，哪些行要留、哪些行要丢」。**

## 机制是什么

**两种保留策略：UPSERT 留最后、SKIP 留最先。** `Vect.dedupSortedTimestampIndex` 的 javadoc 写得最清楚：「时间戳与全部去重键列都相等的行构成一组，组内保持提交顺序」；`isSkipMode` 为 false（DEDUP UPSERT）时「每组最后一行获胜」，为 true（DEDUP SKIP）时「每组第一行获胜、后续行被丢弃」。C++ 侧 `dedup_sorted_timestamp_index` 的注释与之一一对应，并额外承诺一条实现性质：**支持原地操作**（`index_out == index_in`），因为它「从不写到正在读的位置之后」。

**两种去重粒度：只看时间戳、或时间戳 + 键列。** 只看时间戳的是 `dedup_sorted_timestamp_index`（不带 keys），带键的是 `dedup_sorted_timestamp_index_with_keys`；后者用「稳定排序」形成分组，于是组内仍是提交顺序，UPSERT/SKIP 的语义才成立。合并侧的对应物是 `mergeDedupTimestampWithLongIndexAsc`，它把「已有分区的有序时间戳」与「新的 O3 索引」归并，并按同一套 `isSkipMode` 语义决定「新行替换同时间戳的旧行」还是「旧行留下、新行丢弃」。

**四个错误码是契约的一部分。** C++ 侧定义了 `error_not_sorted = -1`、`no_timestamp_duplicates = -2`、`error_out_of_range = -3`（`constexpr int64_t`）。Java 侧 `dedupSortedTimestampIndexIntKeysChecked` 就靠 `-1` 判断「传进来的数据没排序」，并用 `assert dedupRowCount != -1` 把它变成一个可读的断言消息：「unsorted data passed to deduplication」。`-2` 则是一个正向短路：**没有重复时间戳时直接返回 `merge_index_format(index_count, ...)`，不做任何 shuffle**。

**跨语言结构 `dedup_column` 是逐字段对齐的。** `dedup.h` 里 `#pragma pack(push, 1)` 之后定义 `column_pointer`（`aux_data` / `var_data` / `var_data_len`）与 `dedup_column`（`column_type`、`value_size_bytes`、`column_top`、`column_data`、`o3_data`、`null_value`、`column_var_data`、`o3_var_data_len` 等），注释直接写「Should match data structure described in DedupColumnCommitAddresses.java」。Java 侧 `DedupColumnCommitAddresses` 用一组 `COL_TYPE_32` / `VAL_SIZE_32` / `COL_TOP_64` … 偏移常量镜像同一布局，并注明「The data structure has to match dedup_column struct in dedup.cpp」。

**去重模式是 WAL 事务上的一个字节。** `WalUtils` 里 `WAL_DEDUP_MODE_DEFAULT = 0`（跟随表定义）、`NO_DEDUP = 1`（即使表开了也不去重，「供将来使用」）、`UPSERT_NEW = 2`（键匹配时插新，「最初支持的形态」）、`REPLACE_RANGE = 3`（用新数据替换已有区间）。表级侧另有 `TableUtils.DEDUP_MODE_UPSERT = 0` 与 `DEDUP_MODE_SKIP = 1`。

## 怎么实现的

**Java → C++ 的调用只传地址，不传对象。** `Vect.dedupSortedTimestampIndex(inIndexAddr, count, outIndexAddr, indexAddrTemp, dedupColumnCount, dedupColumnData, isSkipMode)` 全是 `long` / `int` / `boolean`，`dedupColumnData` 就是那块按 `record_bytes` 切分的地址描述数组的基址。C++ 侧 `dedupSortedTimestampIndex` 把参数强转成 `index_t *` 与 `uint8_t *` 后分派到模板函数。

**比较器按列类型分派，不是运行期虚调用。** `dedup_comparers.h` 里为每类列各写一个：`compare_dedup_symbol_column`、`compare_str_bin_dedup_column`、`compare_dedup_varchar_column`，内部再按「定长 / 变长 / 内联 / 分裂」走不同分支。这样 `dedup_sorted_timestamp_index_with_keys` 收到的 `DiffLambda` 是一个编译期确定的特化，循环里没有类型判断。

**列顶（column top）在比较中被当作 NULL。** `dedup_column.get_null_value()` 的注释值得单独记：`null_value` 位于这个 packed 结构的**非对齐偏移**上，所以要「拷出来而不是就地当 T 解引用」——因为编译器可能用 16 字节对齐的 SIMD load 读 `__int128` / `int256`，在非对齐地址上会 fault。这条注释是跨语言内存布局踩坑的直接证据。

**合并时变长列的大小要先算。** `dedupMergeStrBinColumnSize` 的 C++ 实现先比 `dedup_row_count` 与 `no_timestamp_duplicates`：相等就返回普通 `merge_index_format`，否则返回 `dedup_shuffle_index_format`。也就是说「没有重复」这条捷径贯穿到内存分配阶段——省掉的不只是一次排序，还有变长列的搬移。

**O3 合并的基础例程与去重复用同一套索引格式。** `ooo.cpp` 里 `mergeShuffle8BitWithTop` / `16/32/64/128/256` 六档对应不同元素宽度，`oooMergeCopyStrColumn` 处理字符串列，`radixSortLongIndexAscInPlace` 负责把索引排好；`merge_index_format(row_count, reverse_index_item_bytes, segment_bytes, ...)` 编码「这个索引有多少行、反向索引项多少字节、段多少字节」。去重只是在「排好序的索引」上再筛一遍，复用同一套格式。

**行数校验是韧性的一部分。** `Vect.dedupSortedTimestampIndexIntKeysChecked` 把那句 `assert` 保留在热路径上——因为「传进来未排序的数据」是调用方的编程错误，早失败比静默产生错乱的行号好。生产构建里 assert 关闭，但 `-1` 返回值仍会被上游当错误处理。

## 关键取舍

**源码事实：** `Vect.dedupSortedTimestampIndex` 的 `isSkipMode` 决定「留组内最后一行（UPSERT）」还是「留第一行（SKIP）」；C++ 侧 `dedup_sorted_timestamp_index` 明确支持原地操作、`dedup_sorted_timestamp_index_with_keys` 用稳定排序保持组内提交顺序；错误码 `-1/-2/-3` 分别是「未排序」「无时间戳重复」「越界」，其中 `-2` 触发「跳过整个 shuffle」的快路径；`dedup.h` 用 `#pragma pack(1)` 且 `get_null_value` 明确要求 memcpy 而非就地解引用。

**架构推论：**
- **把去重放在提交路径而不是读路径，意味着「读永远看到已去重的数据」。** 好处是查询侧零成本，坏处是写入延后（去重需要排序，排序需要把 O3 段整个读进来）且不可关闭（一旦写了就定型）。
- **「留最后」与「留最先」的差别是语义而非性能。** UPSERT 对应「最新写入获胜」（典型 IoT 补写场景），SKIP 对应「首次写入获胜」（典型去重采集）。QuestDB 用同一个 `boolean` 承载这个语义差异，说明两者在算法上只差「取组首还是组尾」。
- **比较器特化到列类型，是为了让「变长列比较」不拖慢定长列。** 若统一走虚调用，symbol 列的整数比较会被 varchar 的分支拖累。代价是每种新列类型都要新增一对比较器。
- **非对齐 null 值那条注释揭示了一个通用陷阱。** 任何「packed 结构 + 模板读」的组合都可能被编译器的对齐假设击穿；正确做法是 `memcpy` 到对齐的局部变量。
- **错误码而不是异常，是为了让 C++ 侧不依赖 Java 异常机制。** 但这也要求 Java 侧每个调用点都检查返回值，`Checked` 后缀的那层包装就是对这件事的补偿。

**而有一处主核明显更强：** 主核 `engine/db/` 的多模态内核里，关系模态（`modalities/relational/`）配合 `index/btree.c` 的唯一索引能做**约束级去重**——重复键在插入时就报冲突，不需要在提交后排序折叠；`txn/mvcc.c` 还能给出「哪个事务写了这一行」，于是「保留最新」是版本可见性判定的自然结果而不是一次额外的排序。QuestDB 的去重是**提交期的批处理**：它没有唯一约束的概念，也不能在行级说「这一行被谁覆盖了」；它只能在一次提交的索引上跑一遍 C++ 例程，选出保留集。此外主核有 `wal/recovery.c` 保证「去重后的结果」在崩溃后仍可重建，而 QuestDB 的 UPSERT 结果一旦写入列文件就与普通行无异，无法追溯哪些行是「被替换掉的」。

## 源码落点

- `core/src/main/java/io/questdb/std/Vect.java` —— `dedupSortedTimestampIndex`（含 `isSkipMode` 的 javadoc）、`dedupSortedTimestampIndexIntKeysChecked` 的 `assert dedupRowCount != -1`、`dedupSortedTimestampIndexManyAddresses`、`mergeDedupTimestampWithLongIndexAsc` 的 UPSERT/SKIP 注释、`dedupMergeStrBinColumnSize` / `dedupMergeVarcharColumnSize` / `dedupMergeArrayColumnSize` 三个变长列大小预估。
- `core/src/main/c/share/dedup.cpp` —— `error_not_sorted = -1` / `no_timestamp_duplicates = -2` / `error_out_of_range = -3` 三个常量、`merge_dedup_long_index_int_keys` 的 UPSERT/SKIP 注释、`dedup_sorted_timestamp_index` 的「原地操作、不写读之后」承诺、`dedup_sorted_timestamp_index_with_keys` 的稳定排序、`Java_io_questdb_std_Vect_dedupSortedTimestampIndex` / `..._mergeDedupTimestampWithLongIndexAsc` 两个 JNI 入口。
- `core/src/main/c/share/dedup.h` —— `#pragma pack(push, 1)`、`column_pointer`（`aux_data` / `var_data` / `var_data_len`）、`dedup_column` 的字段顺序、`get_null_value` 的「非对齐必须 memcpy」注释、`int256` 的高低位比较。
- `core/src/main/c/share/dedup_comparers.h` —— `compare_dedup_symbol_column`、`compare_str_bin_dedup_column`、`compare_dedup_varchar_column`、`read_varchar_size`。
- `core/src/main/java/io/questdb/cairo/DedupColumnCommitAddresses.java` —— `NULL = 0`、`COL_TYPE_32` / `VAL_SIZE_32` / `COL_TOP_64` 偏移族、`RECORD_BYTES`、`setDedupColumnCount`、`getAddress` / `getColReserved1` / `getColReserved2`、类注释「必须匹配 dedup.cpp 的 `dedup_column`」。
- `core/src/main/c/share/ooo.cpp` —— `mergeShuffle8BitWithTop` 到 `256Bit` 六档、`oooMergeCopyStrColumn` 与 `...WithTop` 变体、`radixSortLongIndexAscInPlace`、`merge_index_format` 的 `no_timestamp_duplicates` 分支。
- `core/src/main/java/io/questdb/cairo/wal/WalUtils.java` —— `WAL_DEDUP_MODE_DEFAULT` / `NO_DEDUP` / `UPSERT_NEW` / `REPLACE_RANGE` / `MAX` 五个常量及其逐条注释。

## 参考

- [QuestDB 官方文档：去重与 UPSERT KEYS](https://questdb.com/docs/concept/dedup/)
- [GitHub：questdb/questdb](https://github.com/questdb/questdb)
- [QuestDB 官方文档：乱序提交与去重的交互](https://questdb.com/docs/concept/out-of-order-commit/)

## 与主核 / AI 的关系

主核靠唯一索引 + MVCC 在插入时就地判重，QuestDB 靠提交期排序折叠。这个对照给 agent 四条工程启示：

1. **「约束级去重」与「批处理去重」是两种产品语义，别混用。** 主核 `index/btree.c` 的唯一索引会**拒绝**重复键并给出冲突位置；QuestDB 的 UPSERT 是**接受并覆盖**。做 agent 侧的表设计或迁移脚本时，要明确目标是哪一种：前者可以依赖「写过就一定有」，后者只能保证「最终只有一行」。
2. **跨语言结构体对齐必须有一处权威注释指向另一处。** `dedup.h` 写「Should match ... DedupColumnCommitAddresses.java」，Java 侧写「has to match dedup_column struct in dedup.cpp」——两侧互指，改动时两边都能被找到。主核若是纯 C，这条约束不存在，但一旦加了对外结构（如 SDK 侧），同样需要互指注释。
3. **packed 结构里的非对齐字段必须 memcpy 出来再当类型值用。** `get_null_value` 的注释把「编译器可能用对齐 SIMD load 读 `__int128`」这条原因写清了。主核 `storage/value.c` 里若有类似「从 packed 结构直接读宽类型」的代码，这是同等级的风险点。
4. **快路径要能被数据画像触发。** `no_timestamp_duplicates = -2` 让「本次 O3 无重复」直接跳过 shuffle，甚至跳过变长列的大小预估。这类「常见情形直接短路」的写法在高吞吐写入路径上收益最大，前提是判定本身极便宜（比一遍时间戳）。
5. **留首 vs 留尾要用一个显式布尔表达，不要复制两份代码。** `isSkipMode` 一个参数同时覆盖两种语义，C++ 模板里只差「取组首/组尾」。主核若实现类似的批量合并，也应把策略作为参数而不是复制两套循环——复制出来的两套迟早会漂移。
