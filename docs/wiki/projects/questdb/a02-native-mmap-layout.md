---
project: questdb
feature: native-mmap-layout
title: 原生内存布局与 mmap
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/io/questdb/cairo/vm/MemoryCMRImpl.java
    symbols: [MemoryCMRImpl, ofWithSizeFromHeader, munmap, madviseOpts]
  - path: core/src/main/java/io/questdb/cairo/vm/MemoryCMARWImpl.java
    symbols: [MemoryCMARWImpl, extend, mremap, appendAddress]
  - path: core/src/main/java/io/questdb/std/Files.java
    symbols: [mmap, mmapNoCache, mmap0, mremap0, munmap0, MAP_RW, MADV_WILLNEED_REQUEST_SIZE]
  - path: core/src/main/c/share/files.c
    symbols: [Java_io_questdb_std_Files_mmap0, Java_io_questdb_std_Files_munmap0, Java_io_questdb_std_Files_msync]
  - path: core/src/main/c/share/column_type.h
    symbols: [VarcharAuxEntryInlined, VarcharAuxEntrySplit, ArrayAuxEntry]
  - path: core/src/main/java/io/questdb/cairo/VarcharTypeDriver.java
    symbols: [VarcharTypeDriver, getAuxVectorOffset, appendNull]
---
## 一句话职责

QuestDB 的数据**不在 Java 堆上**：每个列文件被 `mmap` 进进程地址空间，Java 侧拿到的是一个 `long` 地址，所有读写都通过 `Unsafe.getLong`/`putLong` 在这块地址上直接寻址。`Files` 是这一层的唯一入口（`mmap` / `mremap0` / `munmap0` 全是 native），`MemoryCMRImpl` 与 `MemoryCMARWImpl` 把它包成「只读映射」与「可追加映射」两种游标，`column_type.h` 则在 C 侧逐字段重述变长列的 aux 结构，保证 JNI 两端看到同一份内存布局。它不决定数据该写到哪个分区，也不决定 commit 何时可见——它只回答「一列数据在内存里长什么样、怎么按行寻址」。

## 机制是什么

**映射是共享的、按文件粒度的。** `Files.mmap` 先经 `fdCache.toOsFd` 拿到 OS 级 fd，再进 `mmapCache.cacheMmap` 复用已有映射；C 侧 `Java_io_questdb_std_Files_mmap0` 把 `MAP_RO` / `MAP_RW` 翻译成 `PROT_READ` / `PROT_READ|PROT_WRITE`，固定用 `MAP_SHARED` 调 `mmap`。`MAP_SHARED` 意味着写进映射的字节直接落页缓存，内核负责回写——这就是 QuestDB 不需要 `write()` 就能持久化的原因，也是它必须显式调 `msync` 才能控制耐久点的原因（`Java_io_questdb_std_Files_msync` 在 `MS_ASYNC` 与 `MS_SYNC` 之间切换）。

**「只读」与「可追加」是两种游标，不是两种文件。** `MemoryCMRImpl` 是 contiguous mapped readable，`of` 里 `openFile` 后按给定 `size` 映射；`MemoryCMARWImpl` 是 contiguous mapped appendable readable writable，多一个 `appendAddress` 指针与 `extendSegmentMsb`（段增长按 2 的幂），`extend` 时走 `mremap`。前者用于读者，后者用于写者，同一个 `.d` 文件在两端被映射成不同能力。

**变长列的 aux 结构在 C 头文件里逐字段重述。** `column_type.h` 定义 `VarcharAuxEntryInlined`（`uint8_t header` + `uint8_t chars[9]`，短串内联）、`VarcharAuxEntrySplit`（`uint32_t header` + `uint8_t chars[6]` + `uint16_t offset_lo` + `uint32_t offset_hi`，长串指向 data 区）、`ArrayAuxEntry`（`uint64_t offset_48` + `int32_t data_size`），全部 `#pragma pack(push, 1)`。这三者的字节数与字段顺序必须与 Java 侧 `VarcharTypeDriver` 完全一致，否则 JNI 读出来就是垃圾。

**行寻址是「基地址 + 行号 × 固定宽度」。** 定长列的 `addressOf(offset)` 就是 `pageAddress + offset`；变长列要先查 aux：`VarcharTypeDriver.getAuxVectorOffset(row)` 算出这一行的 aux 条目在哪，再根据 `header` 判断是内联还是分裂，分裂时再去 data 区按 `offset` 取。`appendNull` 则往 aux 与 data 各写一个空标记。

## 怎么实现的

**每次映射都能省一次 open。** `MemoryCMRImpl.ofWithSizeFromHeader` 的注释写得很直接：单次打开——从偏移 0 的 8 字节头里读出「已提交大小」，然后用同一个 fd `mmap` 那么多字节；「这样省掉了『先读大小再映射』序列里多出来的一次 open，而这条序列在每分区扫描路径上都会走」。这是把「文件头就是长度」这一约定落到 I/O 次数上的优化。

**扩容靠 mremap 而不是 munmap + mmap。** `MemoryCMARWImpl.extend` 只在 `newSize > size` 时走 `extend0`，内部先 `allocateDiskSpace` 再 `TableUtils.mremap`。注释明确了一条失败语义：`mremap0` 失败时「映射仍留在原地址」，调用方仍持有它、必须自己 unmap——这条保证让扩容失败不会把已有数据弄丢。

**写侧还有个「追加水位」的细节。** `MemoryCMARWImpl` 的 `sync()` 在 append-only 时可以只 msync 追加区间、没追加就跳过；但如果 `WalWriter.rollback0` 把游标回退到更低位置再重写同一段，两个水位会相等、导致重写的字节永远不被 msync。代码的处理是把水位下调到回退点——注释里把整个因果链写清了，属于典型的「性能捷径制造出的正确性坑」。

**读侧有 madvise 与「绕过缓存」两个旋钮。** `Files.MADV_WILLNEED_REQUEST_SIZE` 固定为 128 KiB，注释解释：单次 `MADV_WILLNEED` 请求会被内核按设备 `max_sectors_kb` 截断并**静默丢弃**超出部分，所以更大的范围要按内核默认预读大小切片下发。`Files.mmapNoCache` 则传 `mmapCacheKey = 0` 绕过映射缓存，用于流式读——每次映射独立、可以靠 madvise 释放页缓存。

**C 侧的 `files.c` 还有一条与 ZFS 相关的补丁。** 分配文件空间时先 `ftruncate` 到 0 再 `allocate`，然后 `mmap` 把整段 `memset` 成零并 `msync(MS_SYNC)`，注释指向 issue 4756，理由是避免「读到非零字节」这类文件系统副作用。

## 关键取舍

**源码事实：** `Files.mmap` 走 `mmapCache.cacheMmap` 复用映射，C 侧固定 `MAP_SHARED`；`MemoryCMRImpl` 的 `ofWithSizeFromHeader` 明确为了省一次 open 而从文件头读长度；`MemoryCMARWImpl.extend` 用 `mremap` 且失败时保留旧映射；`Files.MADV_WILLNEED_REQUEST_SIZE` 是 128 KiB 并附有「内核会静默截断」的注释；`column_type.h` 的 `VarcharAuxEntryInlined` / `VarcharAuxEntrySplit` / `ArrayAuxEntry` 全部逐字节 pack。

**架构推论：**
- **把数据放在堆外换来了「零 GC 数据路径」。** 仓库 `AGENTS.md` 把这条列为第一设计原则：查询与写入路径上不分配对象。代价是所有生命周期管理都得手写——`MemoryCMARWImpl.close` 必须 `munmap`、`extend` 失败必须保留旧映射，漏一处就是泄漏或悬垂地址。
- **`MAP_SHARED` + 显式 `msync` 把「持久化」变成应用层决策。** 这让 commit mode（`SYNC` / `ASYNC` / `NOSYNC` / `ADAPTIVE`）能落到具体 syscall 上；代价是「什么时候真的落盘」不由文件系统替你保证，写错一处就是崩溃后数据丢失。
- **跨语言结构对齐靠人工复述，而不是 IDL。** `column_type.h` 与 `VarcharTypeDriver` 是两份必须手工同步的定义，仓库里没有生成器。这省掉了构建期代码生成，但每次改 aux 布局都是双份改动 + 一次踩坑风险。
- **映射缓存复用换来低开销，也带来一致性责任。** 同一文件被多个游标映射时共享同一段地址；任何 `mremap` 都会让旧地址失效，所以 `mremap0` 的「失败保留旧映射」承诺格外重要。
- **128 KiB 这个常量是被内核行为倒逼出来的。** 它不是性能调优值而是「再大就会被静默丢弃」的上界，属于必须写成常量并配注释的知识。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `storage/pager.c` + `storage/pager_frame.c` + `storage/page.c` 构成一个**显式的缓冲池**：页有 pin 计数、有替换策略、有脏页回写时机，读者能在一个接口里看清「这一页现在在内存还是得读盘」。QuestDB 用 mmap 把这件事交给了内核：优点是零拷贝、零缓冲池代码，缺点是**没有可控的替换策略**——页缓存满了由内核决定淘汰谁，进程无法表达「这几个分区正在扫描、别淘汰」。主核还有 `storage/freelist.c` 管理空闲页复用，QuestDB 的等价问题变成「分区目录是否可删」，判定靠 `TxnScoreboard` 的读者登记而不是分配器。

## 源码落点

- `core/src/main/java/io/questdb/std/Files.java` —— `mmap` 与 `mmapCache.cacheMmap` 的复用路径、`mmapNoCache` 的绕过路径、`mmap0` / `mmapNoCache` / `mremap0` / `munmap0` 四个 native 声明、`MAP_RO` / `MAP_RW`、`MADV_WILLNEED_REQUEST_SIZE`（128 KiB）及其注释、`FdCache`。
- `core/src/main/c/share/files.c` —— `Java_io_questdb_std_Files_mmap0`（`MAP_SHARED` 映射）、`Java_io_questdb_std_Files_munmap0`、`Java_io_questdb_std_Files_msync`（`MS_ASYNC` / `MS_SYNC`）、`syncFileRange0` 的 `sync_file_range` 说明、分配文件时的 `ftruncate` + `memset` + `msync` 序列。
- `core/src/main/java/io/questdb/cairo/vm/MemoryCMRImpl.java` —— `of`、`ofWithSizeFromHeader` 的单次 open 注释、`close` 里的 `ff.munmap`、`changeSize`、`madviseOpts` 字段。
- `core/src/main/java/io/questdb/cairo/vm/MemoryCMARWImpl.java` —— `extend` / `extend0` 的 `mremap`、`mremap` 失败保留旧映射的 try/catch、`sync()` 的追加水位注释、`appendAddress`、`extendSegmentMsb`。
- `core/src/main/c/share/column_type.h` —— `VarcharAuxEntryInlined`、`VarcharAuxEntrySplit`、`ArrayAuxEntry`、`VarcharAuxEntryBoth` 与 `#pragma pack(push, 1)`。
- `core/src/main/java/io/questdb/cairo/VarcharTypeDriver.java` —— `appendNull`、`getAuxVectorOffset`、按 aux 条目解出 `data` 偏移的读路径。

## 参考

- [QuestDB 官方文档：架构总览](https://questdb.com/docs/concept/architecture/)
- [GitHub：questdb/questdb](https://github.com/questdb/questdb)
- [Linux mmap 手册页](https://man7.org/linux/man-pages/man2/mmap.2.html)
- [Linux madvise 手册页](https://man7.org/linux/man-pages/man2/madvise.2.html)

## 与主核 / AI 的关系

主核 `engine/db/` 用显式缓冲池管理页，QuestDB 把页管理交给内核 mmap。这个差异给 agent 五条工程启示：

1. **mmap 省掉了缓冲池代码，也交出了替换策略。** 主核 `storage/pager_frame.c` 能表达「这一帧被 pin 住、不许淘汰」，QuestDB 只能用 `madvise` 给内核提建议。实现扫描类路径时要意识到：mmap 版本无法对「正在扫的分区」施加保护，页缓存压力下这些页会被换出，跨分区大扫描的尾延迟因此不可控。
2. **「失败保留旧映射」这类承诺必须写进注释并被调用方依赖。** `Files.mremap0` 的语义是失败返回 -1 且旧映射仍在原处，`MemoryCMARWImpl.extend0` 的 catch 分支正是靠这条承诺才敢继续用 `pageAddress`。主核 `storage/pager.c` 扩容失败时同样需要一个明确的不变量，否则半扩容状态会污染后续所有读写。
3. **跨语言结构体要当成契约而不是实现细节。** `column_type.h` 与 Java 侧的对应字段是手工复述的，`#pragma pack(1)` 是为了让偏移可预测。若在主核的 C 实现里引入跨进程共享的内存结构，应首选「一个权威定义 + 生成」而不是两份手抄。
4. **内核行为的隐式截断必须显式记录。** `MADV_WILLNEED_REQUEST_SIZE` 之所以是 128 KiB，是因为更大的请求会被设备参数截断并**静默丢弃**。这类「不报错但打折」的行为最容易被 agent 写成性能幻觉，值得在代码里留下带原因注释的常量。
5. **append-only 判断能省 msync，但会与回退路径冲突。** 追加水位那条注释说明：只要游标可以回退重写，就绝不能靠「水位相等」判定无需 flush。主核的 WAL 若也做增量刷盘优化，同样要把「可否回退」作为一个显式属性而不是隐含假设。
