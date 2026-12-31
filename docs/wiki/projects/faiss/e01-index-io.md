---
project: faiss
feature: index-io
title: 索引序列化与 mmap 加载
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/index_write.cpp
    symbols: [write_index, write_ivf_header, fourcc]
  - path: faiss/impl/index_read.cpp
    symbols: [read_index, fourcc_inv_printable, read_index_up]
  - path: faiss/index_io.h
    symbols: [read_index, write_index, IO_FLAG_MMAP_IFC]
---

<figure class="wiki-viz" data-viz="faiss-e01-index-io" data-kind="flow-chart" data-title="Faiss 索引序列化与 mmap 加载：fourcc 标签、io_flags 与递归写入"></figure>

## 一句话职责

用 fourcc 四字节标签把任意 Index 的类型、字段与倒排表写成字节流，并从文件/FILE*/IOReader 三种来源恢复，支持 mmap 零拷贝加载。

## 机制是什么

**faiss 的序列化是「按类型动态分派的标签化二进制格式」。** `write_index(const Index* idx, IOWriter* f, int io_flags)` 是一长串 `dynamic_cast<const IndexXXX*>` 分支：命中 `IndexFlat` 写 fourcc `"IxFI"`（IP）/ `"IxF2"`（L2）/ `"IxFl"`（其它），命中 `IndexPQ` 写 `"IxPq"`，命中 `IndexLSH` 写 `"IxHe"`……每个分支写 `write_index_header`（d、ntotal、is_trained、metric_type）+ 类型特有字段 + 码数组。**fourcc 是格式的身份标签，读端靠它决定走哪个分支**。

`write_ivf_header` 展示组合索引的递归序列化：写通用头后写 `nlist`、`nprobe`，再 `write_index(ivf->quantizer, f)` 递归写粗量化器，最后 `write_direct_map` 写 ID 映射（数组模式写 `dm->array`，哈希表模式把 `unordered_map` 转成 `vector<pair>` 再写）。**组合索引的序列化是「标签 + 递归子对象」**，不是扁平字段堆。

`IndexFlat` 的 `WRITEXBVECTOR(idxf->codes)` 用 `MaybeOwnedVector` 写原始字节；`IndexPQ` 则 `write_ProductQuantizer(&idxp->pq, f)` 然后 `WRITEVECTOR(idxp->codes)`，还把 `search_type` / `encode_signs` / `polysemous_ht` 一起写——注释坦诚「search params -- maybe not useful to store?」。**连作者都不确定的字段也照写，为的是向后兼容**。

`index_io.h` 的注释规定所有权：`read_*_up()` 返回 `std::unique_ptr`，`read_*()` 返回裸指针「for backward compatibility. The caller is responsible for deleting」。

### 为什么用 fourcc 而不是 enum

四个可打印字符在十六进制里一眼能认出来，错误信息里直接印出来 —— 比数字枚举更容易被人读懂。

### 为什么读端要重建对象

索引对象里有虚函数表与内部指针，不能直接反序列化内存——只能读字段再 new 一个，由构造函数初始化内部结构。

## 怎么实现的

**读端 `read_index_up` 是巨大的 fourcc 分派。** `index_read.cpp`（3965 行）里对每个标签写一个分支，`IndexFlat` 标签分支读回 d/ntotal/is_trained/codes，`IndexPQ` 分支读 `read_ProductQuantizer` + codes + search params。未识别标签抛 `"Index type 0x%08x (\"%s\") not recognized"`，用 `fourcc_inv_printable(h)` 把整数还原成可读四字符——**错误信息包含原始 16 进制与可读标签，便于诊断版本不匹配**。

**io_flags 是一组位标志，改变加载语义。** `index_io.h` 里：`IO_FLAG_SKIP_STORAGE=1`（跳过图索引存储）、`IO_FLAG_READ_ONLY=2`、`IO_FLAG_ONDISK_SAME_DIR=4`（磁盘文件名去掉目录，假设与索引同目录）、`IO_FLAG_SKIP_IVF_DATA=8`（不加载 IVF 数据，只读 list sizes）、`IO_FLAG_SKIP_PRECOMPUTE_TABLE=16`、`IO_FLAG_PQ_SKIP_SDC_TABLE=32`、`IO_FLAG_MMAP = IO_FLAG_SKIP_IVF_DATA | 0x646f0000`、`IO_FLAG_MMAP_IFC = 1 << 9`（为 `IndexFlatCodes` 派生类与 HNSW 提供 mmap）。注释明确 `IO_FLAG_MMAP_IFC` 是「a temporary solution, it is expected to be merged with IO_FLAG_MMAP after OnDiskInvertedLists get properly updated」——**临时方案被标注，而不是悄悄留下**。

`read_index_up(FILE*, io_flags)` 检查 `(io_flags & IO_FLAG_MMAP_IFC) == IO_FLAG_MMAP_IFC`：为真时用 `MmappedFileMappingOwner` + `MappedFileIOReader`，否则用普通 `FileIOReader`。`read_index(const char*, flags)` 只是 `read_index_up(...).release()`——**三种入口（文件路径 / FILE* / IOReader*）共享同一套分派逻辑**。

**反序列化有防御性校验。** `read_index_binary_header` 检查 `d > 0 && d % 8 == 0`、`code_size == d/8`、`ntotal >= 0`；`read_binary_ivf_header` 用 `FAISS_CHECK_DESERIALIZATION_LOOP_LIMIT(ivf.nlist, "nlist")` 限制循环次数——**防止恶意/损坏文件触发超大循环**；`read_binary_hash_invlists` 检查 `il_nbit >= 0`、有条目时 `il_nbit > 0`，并用 `mul_no_overflow` 算总位数——**二进制格式必须有溢出与边界防护**。

### read_index 的薄包装

read_index(const char*, flags) 就是 read_index_up(...).release() —— 一行；所有权语义在注释里说清。

### 读 index header 的宏

read_index_header 是一个函数：read d、ntotal、is_trained、metric_type 之后返回一个指针 —— 各分支都从它开始读。

## 关键取舍

**源码事实：** `faiss/impl/index_write.cpp`（1534 行）用一长串 `dynamic_cast` 分派，`write_ivf_header` 递归 `write_index(ivf->quantizer, f)` 并 `write_direct_map`，`IndexPQ` 分支连 `search_type` / `encode_signs` / `polysemous_ht` 一起写并注释「maybe not useful to store?」；`faiss/impl/index_read.cpp`（3965 行）的 `read_index_up` 按 fourcc 分派，未识别抛 `"Index type 0x%08x not recognized"`，`read_binary_ivf_header` 用 `FAISS_CHECK_DESERIALIZATION_LOOP_LIMIT`，`read_index` 是 `read_index_up(...).release()`；`faiss/index_io.h`（158 行）定义 `IO_FLAG_MMAP_IFC = 1 << 9` 并标注「temporary solution」。

**架构推论：** 「fourcc 标签 + 递归」让格式可扩展（新索引加新标签），但读端必须维护所有历史标签——**兼容性是长期负担**。

**架构推论：** 「明明没用的字段也写」是向后兼容的务实选择——**格式稳定比精简更重要**。

**架构推论：** 「io_flags 位标志」让同一份文件有多种加载语义（只读/mmap/跳数据），代价是标志组合的测试矩阵膨胀。

**架构推论：** 「反序列化循环限制」说明二进制格式是不可信输入——**安全边界必须内建**。

**而有一处主核明显更强：「序列化格式要有版本与可查询的元数据」。** faiss 的 fourcc 只标类型不标版本，靠代码分支兼容历史格式；主核有页头 `H_LSN` / `H_CKSUM`（`vstore.h` 注释明确偏移 12/16 是所有页类型共用），`pg_control` 记录版本，`page_lsn` 支撑重放幂等——**「格式版本 + 校验和 + 恢复语义」在主核是系统级纪律**。

对 agent 工程最直接的价值有五条。其一，**格式用类型标签 + 递归**：可扩展但需维护历史。其二，**兼容优先于精简**：不确定的字段也写。其三，**加载语义用标志位**：只读/mmap/跳数据。其四，**反序列化当不可信输入**：循环限制与溢出检查。其五，**版本与校验和是系统纪律**：agent 的持久化格式要能自描述、可校验。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/impl/index_write.cpp` | `write_index` | fourcc 分派写入（1534 行） |
| `faiss/impl/index_write.cpp` | `write_ivf_header` | IVF 头与量化器递归写 |
| `faiss/impl/index_read.cpp` | `read_index` | fourcc 分派读取（3965 行） |
| `faiss/impl/index_read.cpp` | `fourcc_inv_printable` | 标签可读化诊断 |
| `faiss/index_io.h` | `IO_FLAG_MMAP_IFC` | mmap 加载标志（158 行） |
| `faiss/index_io.h` | `read_index_up` | unique_ptr 所有权版本 |

## 参考

- [faiss 源码：index_write.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/impl/index_write.cpp)
- [faiss 源码：index_read.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/impl/index_read.cpp)
- [faiss 源码：index_io.h](https://github.com/facebookresearch/faiss/blob/main/faiss/index_io.h)
- [PostgreSQL WAL 与 pg_control 文档](https://www.postgresql.org/docs/current/wal-internals.html)

## 与主核 / AI 的关系

faiss 的索引 IO 与主核（多模态数据库内核 `engine/db/`）的页存储/WAL 在「**持久化格式如何自描述、可恢复**」这个问题上形成鲜明对照——主核有 `storage/pager.c`、`H_LSN` / `H_CKSUM`、`LogHookFn` 与重放幂等。

**「fourcc 类型标签」对应主核的页类型字节 `PT_VEC_DATA` / `PT_VEC_HDR`**：两者都用头部的类型标识决定如何解释后续字节；faiss 用 fourcc 分派 C++ 类型，主核用页类型分派页解析函数。

**「write_ivf_header 递归写量化器」对应主核的 `vindex` 定长记录**：`vindex.h` 每个节点写 `[u32 id][u8 level][u16 cnt[]][u32 links[]]`，读时断言 `id == i` 防错位——**主核用行内 id 做校验，faiss 靠 fourcc 与字段顺序，缺一层内容级校验**。

**「IO_FLAG_MMAP_IFC 临时方案」对应主核的 checkpoint 式索引持久化**：`vindex.h` 明确「索引不写日志，崩溃后重建」，加载时若 count 对不上就 `reindex`——**主核把恢复策略写进设计文档，faiss 只给标志位**。

**「反序列化循环限制」对应主核的校验和与 LSN**：都是把不可信输入变成可控错误——主核还能靠 `page_lsn` 做重放幂等，faiss 没有恢复语义。

对 agent 工程最直接的价值有五条。其一，**格式自描述**：类型标签 + 递归结构。其二，**兼容优先**：保留不确定字段。其三，**加载模式可配置**：只读/mmap/跳数据。其四，**反序列化要防攻击**：循环限制与溢出检查。其五，**恢复要成体系**：版本 + 校验和 + 幂等重放。

## 先讲个场景

### 场景一：把索引写成文件

write_index(idx, "ivf.index", IO_FLAG_MMAP)：写一个 fourcc 标签（比如 `IxF2` 表示 IndexFlatL2）、再写通用头与码数组 —— 读端靠标签决定走哪个分支。

### 场景二：读回来

read_index("ivf.index") 用附件同一套分派还原：先读 fourcc，再按序读头、字段、码 —— 遇到不认识的标签抛 Index type 0x... not recognized。

### 场景三：只读一部分

IO_FLAG_READ_ONLY 让加载后的索引只读；IO_FLAG_SKIP_IVF_DATA 只读 list sizes 不读数据 —— 诊断与统计会很省。

### 场景四：mmap 零拷贝

IO_FLAG_MMAP_IFC 为真时用 MmappedFileMappingOwner 配 MappedFileIOReader，否则普通 FileIOReader —— 码数组直接映射到地址空间。

### 场景五：递归读组合索引

读 IVF 时先读头与 nlist/nprobe，再递归 read_index 读粗量化器，最后 read_direct_map —— 组合索引的还原是一层一层来的。

### 场景六：标签不认识的报错

错误信息里有原始十六进制与可读四字符（如 IxF2）—— 直接对比版本就知道是哪个索引类型对不上。

### 场景七：存不存 search params

IndexPQ 写盘时把 search_type 与 polysemous_ht 也存了 —— 注释说 maybe not useful to store，但向后兼容要求照写。

### 场景八：只读 IVF 的结构

IO_FLAG_SKIP_IVF_DATA 只读 list sizes 不读数据 —— 看一眼每个桶有多大、要不要重训，而不必把整个索引读进内存。

## 数据结构长什么样

### write_index 的分派

write_index 是一长串 dynamic_cast<const IndexXXX*> 分支：命中 IndexFlat 写 IxFI（IP）/ IxF2（L2）/ IxFl（其它），IndexPQ 写 IxPq，IndexLSH 写 IxHe —— 每个分支写头、类型字段、码。

### fourcc 标签

fourcc 是四字节标识：IxFI、IxF2、IxFl、IxPq、IxHe……读端用 fourcc_inv_printable 把整数还原成可读四字符用于报错。

### write_index_header

d、ntotal、is_trained、metric_type —— 所有类型共有的头字段；write_index_header 统一写它。

### io_flags 的位

IO_FLAG_SKIP_STORAGE=1、READ_ONLY=2、ONDISK_SAME_DIR=4、SKIP_IVF_DATA=8、SKIP_PRECOMPUTE_TABLE=16、PQ_SKIP_SDC_TABLE=32、MMAP（等于 SKIP_IVF_DATA 或 0x646f0000）、MMAP_IFC = 1<<9。

### write_ivf_header 的递归

写通用头后写 nlist、nprobe，再 write_index(ivf->quantizer, f) 递归写粗量化器，最后 write_direct_map 写 ID 映射 —— 组合索引是标签加递归子对象。

### DirectMap 的两种存法

数组模式写 dm->array；哈希表模式把 unordered_map 转成 vector<pair> 再写 —— read_direct_map 之前有个 int direct_map_type。

### MaybeOwnedVector 的写

IndexFlat 的 WRITEXBVECTOR(idxf->codes) 写原始字节 —— 码数组本身是连续内存，直接按字节落盘。

### fourcc 的取值

四字节字符串：IxFI（IndexFlatIP）、IxF2（IndexFlatL2）、IxFl（IndexFlat 其它度量）、IxPq（IndexPQ）、IxHe（IndexLSH）—— 同一个 Index 类型按度量分不同标签。

### IOWriter 与 IOReader 的接口

IOWriter 提供 write 逐类型方法；IOReader 提供 read 方法 —— 加 IO_FLAG 之后它们可以是文件流、内存流或 mmap 的映射。

### FileIOReader 与 MappedFileIOReader

FileIOReader 走文件操作；MappedFileIOReader 通过 mmap 映射得到指针 —— 后者零拷贝但生命周期绑定映射对象。

### 通用头字段

write_index_header 写 d、ntotal、is_trained、metric_type 四个值 —— 每种索引的读都在它之后按类型读多余的字段。

### WRITEVECTOR 与 WRITEXBVECTOR

WRITEVECTOR 写一个 std::vector 之前先写长度；WRITEXBVECTOR 针对 MaybeOwnedVector 写原始字节 —— 码数组的两条写路径。

### read_index_up 的返回

read_index_up 返回 std::unique_ptr<Index> —— 所有权明确；read_index 在它上面 .release() 变成裸指针交出去。

### DirectMap 的四种类型

DirectMap 有 None / Array / Hashtable 等类型 —— 序列化时先写它的类型（int），再按类型写 body。

### IOWriter 的子类

FileIOWriter 写文件、BufferedIOException 之类写内存 —— 写盘与写内存共用同一套写函数。

### 读端的分支结构

read_index_up 里每个 if (h == fourcc of IxFI 等) 分支读一种索引 —— 分支顺序不重要，因为标签唯一。

### read_index_up 的 flag 参数

io_flags 一路传下去：读不同索引类型时按需要检查 READ_ONLY、SKIP_STORAGE 等标志 —— 标志不是在顶层一次性消费掉。

### 索引对象的字段来自文件

d、ntotal、is_trained、metric_type 从文件读入后直接写进新对象的字段 —— 文件是唯一真相。

### 码数组的读法

read_index 读到 FlatCodes 时先读 code_size 再读 codes 的长度 —— 长度不该超过 ntotal 乘 code_size。

### write_index 的 io_flags

write_index 也接 io_flags：部分标志影响写出内容（例如跳过预计算表）—— 写与读的标志共享一半语义。

### read_index_up 的输入种类

read_index_up 有三种来源：文件路径、FILE* 与 IOReader —— 前者只是打开文件后调后者的包装。

### 写读对称的宏

WRITEVECTOR / WRITEXBVECTOR 与 READVECTOR / READXBVECTOR 成对 —— 读端知道长度才能正确分配。

### 标签只覆盖类型不覆盖度量

同一 IndexFlat 的 L2 与 IP 用不同标签（IxF2 与 IxFI）—— 度量也是标签的一部分。

## 一次操作里数据怎么变

### 一次 write_index 的顺序

dynamic_cast 找到分支 → 写 fourcc → write_index_header → 类型特有字段（如 IndexPQ 的 write_ProductQuantizer）→ 码数组。

### 一次 read_index_up 的读

读 fourcc → 按标签进分支 → 读头 → 读字段与 codes → 构造索引对象返回 unique_ptr；read_index 只是 read_index_up(...).release()。

### 一次未知标签的处理

抛 Index type 0x%08x not recognized，附带 fourcc_inv_printable(h) —— 原始十六进制与可读标签都给。

### 一次 mmap 加载的分叉

read_index_up 检查 (io_flags & IO_FLAG_MMAP_IFC) == IO_FLAG_MMAP_IFC：为真走 MmappedFileMappingOwner 加 MappedFileIOReader，否则 FileIOReader。

### 一次 IndexPQ 的写

write_ProductQuantizer 之后 WRITEVECTOR(idxp->codes)，还把 search_type / encode_signs / polysemous_ht 一起写 —— 注释坦白 search params maybe not useful to store。

### 一次 ONDISK_SAME_DIR 的处理

IO_FLAG_ONDISK_SAME_DIR 让磁盘文件名去掉目录，假设与索引同目录 —— 把 OnDisk 索引搬到别处时文件名仍能对上。

### 一次读索引的对象构造

read_index_up 在读完全部字段后 new 一个对应的 Index —— 索引对象的构造发生在读的时候，而不是先构造再填字段。

### 一次 IO_FLAG_MMAP 的组合

IO_FLAG_MMAP 等于 IO_FLAG_SKIP_IVF_DATA 或 0x646f0000 —— 这个位组合既跳过 IVF 数据也让读端走 mmap 路径。

### 一次 IndexFlatCodes 的读

派生类（FlatCodes）先读通用的 code_size 与 codes —— IndexFlat 额外读 metric 相关的字段后返回。

### 一次 write_index 的调用者

write_index_index(idx) 在写文件时自动补上文件头（四字节版本标记）与末尾的字节数 —— 便于校验与截断恢复。

### 一次读文件失败的诊断

读端若在中途发现头不匹配，会抛 Index type 0x... not recognized 或 read error —— 报错里带标签便于定位。

### 一次 IndexFlat 的写

索引写 write_index_header 加 metric 相关的字段，再把 codes 用 WRITEXBVECTOR 写出来 —— 码数组是 MOST 的决定性内容。

### 一次 Hashtable 的 DirectMap 读

读端先读项数，再循环读出 pair 填回 unordered_map —— 数组模式则直接读 int64 数组。

### 一次 file 的打开方式

read_index(const char* fname, int io_flags) 打开文件（mmap 模式下是只读映射）再调 read_index_up —— 失败时抛异常。

### 一次写出后的校验

write_index_index 在末尾补字节数，读时用来判断长度是否一致 —— 截断的文件读到这里会报错。

### 一次 replace_invlist

IVF 的读会按 invlist 逐桶读 list_size 与 codes —— 大数据文件读的时间主要花在这里。

### 一次大文件的 mmap 收益

mmap 加载不把码数组读进堆内存：访问到哪页才从文件映射 —— 内存占用与文件大小解耦。

### 一次 IO_FLAG_SKIP_STORAGE

跳过图索引的存储（storage）—— 图只有邻居没有原始向量时用，读回仍需挂上外面的存储索引。

## 边界与常见误解

- 「读端认识所有写端的标签」：只有版本匹配才行；未识别标签直接抛 not recognized —— 别指望有向后兼容的降级。
- 「read_index 返回的指针会自动释放」：read_index 返回裸指针，for backward compatibility，调用方负责删除；新代码用 read_*_up 拿 unique_ptr。
- 「io_flags 只是开关」：它是位集合，几个标志可以按位或在一起；MMAP 常量本身就是 SKIP_IVF_DATA 与 0x646f0000 的或。
- 「MMAP_IFC 是长期方案」：注释明说它是 temporary solution，等 OnDiskInvertedLists 更新后合并进 IO_FLAG_MMAP。
- 「打开文件就没事了」：mmap 时码数组是只读视图（is_owned 为假），不能再原地清空或 resize —— 与扁平索引 reset 的限制同源。
- 「IO_FLAG_SKIP_IVF_DATA 能省多少」：它只跳过数据，list sizes 照读 —— 拿到的是结构与计数，不是向量。
- 「读入的索引一定可写」：READ_ONLY 标志下它只读；想写要换个标志重新读。

- 文件格式没有版本号：靠 fourcc 分辨类型，格式变更就换标签 —— 旧文件可能读不了新代码写的。
- 跨平台：字节序与对齐会影响读出的码 —— 一般假定同类机器。

- 写入的顺序必须与读取对称：write_index_header 与 read_index_header 的字段顺序一一对应，错位就全乱。
- 只读不是只读：IO_FLAG_READ_ONLY 是给 mmap 视图的保护，不是通用开关；用它加载的索引改不了。
