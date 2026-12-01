---
project: faiss
feature: index-io
title: 索引序列化与 mmap 加载
page_type: feature
schema_version: 1
refs:
  - path: faiss/impl/index_write.cpp
    symbols: [write_index, write_ivf_header, fourcc]
  - path: faiss/impl/index_read.cpp
    symbols: [read_index, fourcc_inv_printable, read_index_up]
  - path: faiss/index_io.h
    symbols: [read_index, write_index, IO_FLAG_MMAP_IFC]
---
## 一句话职责

用 fourcc 四字节标签把任意 Index 的类型、字段与倒排表写成字节流，并从文件/FILE*/IOReader 三种来源恢复，支持 mmap 零拷贝加载。

## 机制是什么

**faiss 的序列化是「按类型动态分派的标签化二进制格式」。** `write_index(const Index* idx, IOWriter* f, int io_flags)` 是一长串 `dynamic_cast<const IndexXXX*>` 分支：命中 `IndexFlat` 写 fourcc `"IxFI"`（IP）/ `"IxF2"`（L2）/ `"IxFl"`（其它），命中 `IndexPQ` 写 `"IxPq"`，命中 `IndexLSH` 写 `"IxHe"`……每个分支写 `write_index_header`（d、ntotal、is_trained、metric_type）+ 类型特有字段 + 码数组。**fourcc 是格式的身份标签，读端靠它决定走哪个分支**。

`write_ivf_header` 展示组合索引的递归序列化：写通用头后写 `nlist`、`nprobe`，再 `write_index(ivf->quantizer, f)` 递归写粗量化器，最后 `write_direct_map` 写 ID 映射（数组模式写 `dm->array`，哈希表模式把 `unordered_map` 转成 `vector<pair>` 再写）。**组合索引的序列化是「标签 + 递归子对象」**，不是扁平字段堆。

`IndexFlat` 的 `WRITEXBVECTOR(idxf->codes)` 用 `MaybeOwnedVector` 写原始字节；`IndexPQ` 则 `write_ProductQuantizer(&idxp->pq, f)` 然后 `WRITEVECTOR(idxp->codes)`，还把 `search_type` / `encode_signs` / `polysemous_ht` 一起写——注释坦诚「search params -- maybe not useful to store?」。**连作者都不确定的字段也照写，为的是向后兼容**。

`index_io.h` 的注释规定所有权：`read_*_up()` 返回 `std::unique_ptr`，`read_*()` 返回裸指针「for backward compatibility. The caller is responsible for deleting」。

## 怎么实现的

**读端 `read_index_up` 是巨大的 fourcc 分派。** `index_read.cpp`（3965 行）里对每个标签写一个分支，`IndexFlat` 标签分支读回 d/ntotal/is_trained/codes，`IndexPQ` 分支读 `read_ProductQuantizer` + codes + search params。未识别标签抛 `"Index type 0x%08x (\"%s\") not recognized"`，用 `fourcc_inv_printable(h)` 把整数还原成可读四字符——**错误信息包含原始 16 进制与可读标签，便于诊断版本不匹配**。

**io_flags 是一组位标志，改变加载语义。** `index_io.h` 里：`IO_FLAG_SKIP_STORAGE=1`（跳过图索引存储）、`IO_FLAG_READ_ONLY=2`、`IO_FLAG_ONDISK_SAME_DIR=4`（磁盘文件名去掉目录，假设与索引同目录）、`IO_FLAG_SKIP_IVF_DATA=8`（不加载 IVF 数据，只读 list sizes）、`IO_FLAG_SKIP_PRECOMPUTE_TABLE=16`、`IO_FLAG_PQ_SKIP_SDC_TABLE=32`、`IO_FLAG_MMAP = IO_FLAG_SKIP_IVF_DATA | 0x646f0000`、`IO_FLAG_MMAP_IFC = 1 << 9`（为 `IndexFlatCodes` 派生类与 HNSW 提供 mmap）。注释明确 `IO_FLAG_MMAP_IFC` 是「a temporary solution, it is expected to be merged with IO_FLAG_MMAP after OnDiskInvertedLists get properly updated」——**临时方案被标注，而不是悄悄留下**。

`read_index_up(FILE*, io_flags)` 检查 `(io_flags & IO_FLAG_MMAP_IFC) == IO_FLAG_MMAP_IFC`：为真时用 `MmappedFileMappingOwner` + `MappedFileIOReader`，否则用普通 `FileIOReader`。`read_index(const char*, flags)` 只是 `read_index_up(...).release()`——**三种入口（文件路径 / FILE* / IOReader*）共享同一套分派逻辑**。

**反序列化有防御性校验。** `read_index_binary_header` 检查 `d > 0 && d % 8 == 0`、`code_size == d/8`、`ntotal >= 0`；`read_binary_ivf_header` 用 `FAISS_CHECK_DESERIALIZATION_LOOP_LIMIT(ivf.nlist, "nlist")` 限制循环次数——**防止恶意/损坏文件触发超大循环**；`read_binary_hash_invlists` 检查 `il_nbit >= 0`、有条目时 `il_nbit > 0`，并用 `mul_no_overflow` 算总位数——**二进制格式必须有溢出与边界防护**。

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
