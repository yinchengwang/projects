---
project: faiss
feature: index-io-serialization
title: 索引 IO 序列化与反序列化：fourcc 分派、字段顺序与防御性校验
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/io.h
    symbols: [IOReader, IOWriter, fourcc, VectorIOReader, VectorIOWriter]
  - path: faiss/impl/io_macros.h
    symbols: [READ1, WRITE1, READVECTOR, WRITEVECTOR, READ1_BOOL, WRITEXBVECTOR]
  - path: faiss/impl/io.cpp
    symbols: [fourcc, fourcc_inv, fourcc_inv_printable]
  - path: faiss/impl/index_write.cpp
    symbols: [write_index, write_index_header, write_ivf_header, write_direct_map]
  - path: faiss/impl/index_read.cpp
    symbols: [read_index_up, read_index_header, IndexNestingGuard, read_index_binary_header, read_binary_ivf_header]
  - path: faiss/index_io.h
    symbols: [IO_FLAG_SKIP_IVF_DATA, IO_FLAG_READ_ONLY, IO_FLAG_MMAP_IFC, IO_FLAG_MMAP]
---

# 索引 IO 序列化与反序列化：fourcc 分派、字段顺序与防御性校验

## 先讲个场景

你花两小时训好一个 `IVF4096,PQ64` 索引，把 `write_index(index, "prod.idx")` 写进文件，第二天用 `read_index("prod.idx")` 读回来，一切正常。然后你升级了 faiss 版本，或者把文件交给一个同事——他的 faiss 是三年前的老版本，读同一个文件直接抛：`Index type 0x70715149 ("IxPQ") not recognized`。或者更糟：文件在传输中坏了几个字节，读回来的 `d` 变成了一个天文数字，程序尝试分配几百 GB 然后被 OOM 杀掉。

这两类事故的答案都在同一段路径上。faiss 的持久化格式不是自描述的 JSON，也不是带 schema 的表格，而是"按字段顺序裸写二进制"：文件开头四个字节是 fourcc 类型标签，紧接着是父类字段、子类字段、数组长度与数组内容，一路排下去。读端没有字段名的帮助，只能按写端同样的顺序一个个 READ1 回来。顺序错一位，后面全错位。为了不让损坏文件把进程搞崩，读端塞了一整套防御：维度范围检查、ntotal 非负检查、bool 编码合法性、反序列化循环上限、向量字节上限、递归深度上限。

这一页讲这条"写—读"链的每一环：fourcc 怎么编码与解码、WRITE1 与 READVECTOR 宏怎么工作、组合索引怎么递归写父类再写子类、读端怎么按标签分派到对应子类、以及兼容性到底在哪里被守住。先说清一个容易误解的点：faiss 的格式里**没有独立的版本号字段**。所谓"格式版本不符显式拒绝"，落到实处是"fourcc 标签变了、或标签不在读端支持列表里就抛异常"，加上一批 legacy 标签的兼容分支。把这一点记牢，才不会在文件里找一个根本不存在的版本字节。

## 一句话职责

`write_index` 先用 fourcc 四字节标签标明具体索引类型，再按"父类字段→子类字段→数组"的固定顺序裸写二进制；`read_index` 读首标签分派到对应子类、按同序读回，并对维度、数量、bool 编码、循环次数与递归深度做防御性校验。

## 机制是什么

### fourcc：四字节类型标签，不是版本号

fourcc（four character code）是一个 uint32_t，由四个 ASCII 字符按小端序拼成。`fourcc(const char sx[4])` 把 sx[0] 到 sx[3] 依次放在字节 0 到 3：`x[0] | x[1] << 8 | x[2] << 16 | x[3] << 24`。所以字符串 `"IxPQ"` 编码成整数 0x70715149。读端用 `fourcc_inv_printable` 把整数还原成可读四字符，错误信息里两个数都给出来——"+0x%08x (\"%s\") not recognized" 这种格式让诊断能一眼看出是哪个类型不认识。

关键认知：fourcc 标的是"这个类是什么"，不是"格式是什么版本"。index_write.cpp 的注释说得很直白——"fourcc 是任意分配的；当类发生变化（加字段或废弃字段）时，fourcc 可以被替换；新代码应该能读旧的 fourcc 并填进新类"。所以版本演进的手段是**换标签 + 保留旧分支**，而不是读一个版本号再分支。老版本 faiss 读到新标签，因为它的分派表里没这一项，就走默认分支抛"not recognized"——这就是"版本不符显式拒绝"的真实机制。

### 格式的内容就是类的字段：父类先写，子类后写

index_write.cpp 开头的注释是理解整个格式的钥匙："I/O 格式就是类的内容。对象有继承时，用一个 fourcc 表明这是哪个子类。这种情况下先写父类的字段，再写子类的字段。"这带来一个硬约束：所有要序列化的类必须有**无参构造函数**，字段留到读入时再填，无参构造必须给所有字段合理默认值。你看到的 `IndexBinaryIVF::IndexBinaryIVF() = default` 与各种 `= default` 构造，不是为了省事，而是反序列化契约的一部分。

### WRITE1 与 READVECTOR：裸写与带长度的数组

io_macros.h 里所有宏都以 `f` 作为固定的 IOWriter/IOReader 变量名，用宏而非函数是为了报错时能带行号。`WRITE1(x)` 展开成 `WRITEANDCHECK(&x, 1)`，即把 x 的内存按 sizeof(x) 写 1 个；读写都检查返回值等于请求数量，否则抛带文件名与 strerror 的错误。`WRITEVECTOR(vec)` 先写一个 size_t 长度，再写 vec.data() 的整块内存；对应的 `READVECTOR` 读出长度后先做两道检查——总量不超过可配置字节上限（默认 1 TB）与 size 乘以元素大小不溢出——再 resize 并读入。`WRITEXBVECTOR` 是给 IndexFlat 的 MaybeOwnedVector 用的兼容写法，把字节数除以 4 当"浮点个数"写，为了 backwards compatibility。

`READ1_BOOL` 尤其讲究：它不直接把字节读进 bool（非规范编码在 C++ 里是未定义行为，会触发 UBSan 的 invalid-bool-load 检查），而是先读成 uint8_t、用 `(b != 0)` 做语言定义的转换、再把转换后 bool 的存储字节比对回去。不一致就抛"invalid bool encoding 0x%02x"。这个细节说明读端把二进制文件当**不可信输入**对待——损坏或恶意构造的字节不能靠未定义行为"碰巧通过"。

<figure class="wiki-viz" data-viz="faiss-io-field-segments" data-kind="array-segments" data-title="序列化文件按字段顺序排布的段落布局：fourcc 在最前，父类字段、子类字段、数组依次排布"></figure>

## 数据结构长什么样

### 公共头 write_index_header 的字段顺序

每个浮点索引分支开头都调 `write_index_header(idx, f)`，它按固定顺序写六个量：

| 序号 | 字段 | 类型 | 备注 |
|---|---|---|---|
| 1 | `d` | int | 向量维度 |
| 2 | `ntotal` | idx_t | 已入库条数 |
| 3 | `dummy` | idx_t | 固定写 `1 << 20`，占位 |
| 4 | `dummy` | idx_t | 再写一个同样的占位 |
| 5 | `is_trained` | bool | 训练状态 |
| 6 | `metric_type` | MetricType | 度量类型 |
| 7 | `metric_arg` | float | **仅当 metric_type > 1 时写** |

两个 dummy 是历史遗留的位置，今天不承载信息，但读端必须照样 READ 两个 dummy 才能对齐。`metric_arg` 是条件字段——只有 Lp 这类需要参数的度量才写。读端 `read_index_header` 严格镜像这个顺序，并在读 `d` 与 `ntotal` 后立刻校验：`d` 必须在 0 到 `(1<<20)+1` 范围内，`ntotal` 必须非负。范围检查放在最前面，是为了让损坏文件在分配内存之前就被拒。

### fourcc 标签与索引类型的一一对应

write_index 是一长串 `dynamic_cast` 链，每个分支写自己的 fourcc：

| fourcc | 索引类型 | 分支特有内容 |
|---|---|---|
| `"IxFI"` / `"IxF2"` / `"IxFl"` | IndexFlat 的 IP / L2 / 其它度量 | `WRITEXBVECTOR(codes)` |
| `"IxPq"` | IndexPQ | PQ 码本、codes、search_type 等 |
| `"IxHe"` | IndexLSH | nbits、rotate_data、thresholds、codes |
| `"IwPQ"` / `"IwQR"` | IVFPQ / IVF 量化族 | `write_ivf_header` + 量化器 |
| `"IHNf"` / `"IHNp"` 等 | HNSW 家族 | levels、offsets、neighbors、entry_point 等 |
| `"IBxF"` / `"IBwF"` | 二值 Flat / 二值 IVF | `read_index_binary_header` 系列 |
| `"null"` | 空指针 | 仅一个标签，用于 HNSW 的空 storage |

同一个类因配置不同会有多个标签（如 IndexFlat 的三种度量、HNSW 的多种存储组合），读端每个标签各有一个分支。这是"用标签换版本"的具体形态：配置差异也 encoded 进标签，读端不必先读一个配置字段再分支。

### write_ivf_header 的递归结构

组合索引的序列化是递归的。`write_ivf_header` 先 `write_index_header`，再写 `nlist` 与 `nprobe`，然后 `write_index(ivf->quantizer, f)` 递归写粗量化器，最后 `write_direct_map(&ivf->direct_map, f)`。`write_direct_map` 写一个 char 类型的 type（为了与老的 bool 兼容），写 `dm->array` 向量；若类型是 Hashtable，还要把 unordered_map 拷成 vector<pair> 再写。读端 `read_binary_ivf_header` 镜像这套顺序：读二值头、读 nlist、用 `FAISS_CHECK_DESERIALIZATION_LOOP_LIMIT` 限循环、读 nprobe、递归 `read_index_binary(f)` 读量化器。

### IOReader / IOWriter 是抽象字节泵

io.h 定义两个抽象接口：IOReader 与 IOWriter 各自重载 `operator()` 完成块读写，带 name 字段用于报错。具体实现有 FileIOReader、VectorIOReader、MappedFileIOReader 等。write_index 有三个重载——文件路径、FILE*、IOWriter*；read_index 同样有三个入口加 `read_index_up` 的 unique_ptr 版本。三种入口最终汇到同一个按 fourcc 分派的核心，区别只在字节从哪来、到哪去。`IO_FLAG_MMAP_IFC` 打开时，read_index_up(FILE*) 会改用 MappedFileIOReader 实现零拷贝加载，否则用普通 FileIOReader。

### io_flags：同一份文件的多种加载语义

index_io.h 定义一组位标志，改变读端行为而不改文件格式：`IO_FLAG_SKIP_STORAGE=1` 跳过图索引的存储、`IO_FLAG_READ_ONLY=2` 只读、`IO_FLAG_ONDISK_SAME_DIR=4` 把磁盘文件名去掉目录、`IO_FLAG_SKIP_IVF_DATA=8` 只加载 list sizes 不加载数据、`IO_FLAG_SKIP_PRECOMPUTE_TABLE=16`、`IO_FLAG_PQ_SKIP_SDC_TABLE=32`、`IO_FLAG_MMAP` 与 `IO_FLAG_MMAP_IFC=1<<9`。注释明确 `IO_FLAG_MMAP_IFC` 是"临时方案，等 OnDiskInvertedLists 更新后应与 IO_FLAG_MMAP 合并"——临时方案被标注而不是悄悄留下。

<figure class="wiki-viz" data-viz="faiss-io-write-macro-machine" data-kind="step-machine" data-title="写入时逐字段调用 WRITE 宏落盘的推进过程：写 fourcc、父类字段、子类字段、数组长度与内容"></figure>

## 怎么实现的

### 第一步：写入从 dynamic_cast 链开始

`write_index(const Index* idx, IOWriter* f, int io_flags)` 第一件事是判空——idx 为 nullptr 时只写一个 `"null"` 标签返回，这支持 HNSW 里 storage 为空的情况。随后是一长串 `dynamic_cast<const IndexXXX*>(idx)`：命中 IndexFlat 就按 metric_type 选 `"IxFI"`/`"IxF2"`/`"IxFl"`，写 fourcc、调 write_index_header、再 WRITEXBVECTOR 写代码；命中 IndexPQ 写 `"IxPq"`、调 write_ProductQuantizer 写码本、写 codes 与三个搜索参数。每个分支的顺序就是读端该分支的解码脚本，两边必须逐字对应。

### 第二步：write_index_header 逐字段落盘

公共头按 d、ntotal、dummy、dummy、is_trained、metric_type 的顺序写，metric_type 大于 1 时追加 metric_arg。NULL 分支之外，几乎所有浮点索引都先走这一步。两个 dummy 写成固定值 `1 << 20`，读端读进来直接丢弃——这是格式考古的化石：早期版本在这里放过别的字段，今天留着位置保证老文件还能读。这个细节说明二进制格式的兼容成本是长期的：哪怕字段没用了，位置也不能删，否则所有老文件的后续字段会整体错位。

### 第三步：WRITEVECTOR 先写长度再写内容

数组的写法统一是"八字节 size_t 长度 + 裸数据块"。WRITEVECTOR 先 `WRITEANDCHECK(&size, 1)` 写长度，再 `WRITEANDCHECK(vec.data(), size)` 写整块。WRITEXBVECTOR 特殊一点：它要求字节数是 4 的倍数，把 size 记成"浮点个数"再写——这是为了兼容早期把 codes 当 float 数组存的 IndexFlat。读端 READXBVECTOR 反过来乘回 4。任何数组长度写错，读端读到的 size 就会与后面实际字节数不符，轻则读越界报错，重则静默错位。

### 第四步：递归写组合索引

IndexIVF 的写是典型递归：`write_ivf_header` 写完自己的头与 nlist/nprobe 后，`write_index(ivf->quantizer, f)` 把粗量化器整个写一遍——量化器自己也是一个 Index，也会写自己的 fourcc 与头。接着 `write_direct_map` 写映射：一个 char 表示类型（为了与老 bool 兼容），一个 vector 写数组模式的内容，若类型是 Hashtable 再把 unordered_map 拷成有序无关的 vector<pair> 写出。HNSW 分支同理，写完图结构后 `write_index(idxhnsw->storage, f)` 递归写存储。递归的深度因此可以是任意多层，读端必须有对应的防护。

### 第五步：读端先读 fourcc 再分派

`read_index_up(IOReader*, int io_flags)` 开头放一个 `IndexNestingGuard`，然后 `READ1(h)` 读一个 uint32_t。若 h 是 `"null"` 直接返回空指针；否则进入巨大的 if-else 链，每个分支比对一批 fourcc。命中 `"IxF2"` 就 make_unique<IndexFlatL2>() 并 read_index_header 读回字段再 READVECTOR 读 codes；命中 `"IxPQ"` 就 read_ProductQuantizer 读码本再读 codes 与搜索参数。每个分支里都夹着针对该类型的校验，例如 IxFP 分支重复做了 d 的范围检查、n_levels 大于零、batch_size 大于零、codes 大小与 ntotal 匹配。

### 第六步：未识别类型显式拒绝

分派链走到最后仍没命中，抛 `FAISS_THROW_FMT("Index type 0x%08x (\"%s\") not recognized", h, fourcc_inv_printable(h).c_str())`，然后 idx.reset()。这是"格式不符显式拒绝"的落点：不猜、不跳过、不返回空索引冒充成功。错误里同时给出 16 进制与可读标签，是为了让人一眼判断"这是新版本才有的类型"还是"文件坏了"。`fourcc_inv_printable` 在 io.cpp 里把整数按字节还原成可打印字符，不可打印时替换成点号。

### 第七步：递归深度上限防恶意嵌套

`IndexNestingGuard` 是 read_index_up 里的栈上守卫：构造时检查 thread_local 计数 `index_read_nesting_depth` 是否小于 `kMaxIndexNestingDepth = 50`，超过就抛"input may be corrupt or malicious"，否则加一；析构时减一。递归读组合索引时，每层 read_index_up 都压一个守卫，所以嵌套深度被硬性限制在 50 以内。没有这道限制，一个恶意构造的、4 字节标签反复指向组合索引的文件可以让栈无限递归直到溢出。这是把反序列化当不可信输入的又一道防线。

### 第八步：循环上限与向量字节上限

`FAISS_CHECK_DESERIALIZATION_LOOP_LIMIT(nlist, "nlist")` 这类宏散布在读端各处：读倒排列表 nlist、读 HNSW neighbor 数、读 hash 表大小之前，都先确认数量在合理范围，否则拒绝。READVECTOR 则检查 size 不超过 `get_deserialization_vector_byte_limit()`（默认 1 TB）除以元素大小，并且 size 乘元素大小不溢出 SIZE_MAX。两道检查一个管"循环次数别爆炸"，一个管"内存分配别爆炸"。配合 read_index_header 的 d 范围检查与 ntotal 非负检查，读端在真正分配大块内存之前就把绝大多数损坏文件挡住了。

### 第九步：bool 编码合法性与 legacy 兼容分支

READ1_BOOL 不直接读 bool，而是读 uint8_t 再验证规范编码（详见机制节）。这让"文件里某个 bool 位置被改成 0x7F"这类损坏在读取当场被抓，而不是变成一个未定义值的 bool 在后面引发诡异行为。legacy 兼容则体现在分派链里：同一个逻辑类型有多个旧标签，如 IndexPQ 的 `"IxPQ"`/`"IxPo"`/`"IxPq"`，读端在每个分支里按标签差异调整字段读取（例如 `"IxPq"` 分支多读一个字段）。这就是"新代码读旧 fourcc"的落地方式——不是版本号分支，而是一组标签分支。

### 第十步：二值索引有独立的读写链

二值索引走 `write_index_binary` / `read_index_binary`，与浮点链平行。`read_index_binary_header` 读 d、code_size、ntotal、is_trained、metric_type 后校验：d 大于 0 且能被 8 整除、code_size 等于 d/8、ntotal 非负。`read_binary_ivf_header` 再读 nlist（带循环上限）、nprobe，递归 read_index_binary 读量化器并置 own_fields 为 true。二值 Flat 的 fourcc 是 `"IBxF"`，二值 IVF 是 `"IBwF"`。两棵读写树互不混用——你不能把 write_index_binary 的产物交给 read_index 读。

### 第十一步：三种入口共用同一分派核心

文件路径、FILE*、IOReader* 三种入口最终都到 read_index_up(IOReader*)。read_index_up(FILE*) 在 `IO_FLAG_MMAP_IFC` 打开时构造 MappedFileIOReader，否则构造 FileIOReader，然后转调核心；read_index(const char*) 构造 FileIOReader 后转调。写端同理。io_flags 不改变 fourcc 与字段顺序，只改变读端"要不要真的读数据、用哪种 reader"——所以同一份文件在不同 flags 下读出的索引结构一致，只是数据完整度不同。

### 第十二步：io_flags 在读分支里改变行为

io_flags 不是读完之后再处理，而是直接嵌进分派分支的条件里。最典型的是倒排列表：`h == fourcc("ilp2") && !(io_flags & IO_FLAG_SKIP_IVF_DATA)` 与 `h == fourcc("ilar") && !(io_flags & IO_FLAG_SKIP_IVF_DATA)` 是两组独立分支——同一个 fourcc，带 `IO_FLAG_SKIP_IVF_DATA` 时只读 list sizes 不读 codes，不带时读全量。还有一组专门的 `ilar` 加 skip 分支，它构造一个"空壳"倒排表，只把 sizes 填进去。`IO_FLAG_SKIP_STORAGE` 让图索引跳过 storage 数据，`IO_FLAG_READ_ONLY` 影响后续能否修改，`IO_FLAG_SKIP_PRECOMPUTE_TABLE` 与 `IO_FLAG_PQ_SKIP_SDC_TABLE` 跳过 PQ 预计算表与 SDC 表。这些标志不改变写出的字节，只改变读端"这一段要不要真的读进来"——所以同一份文件在不同 flags 下能得到数据完整度不同的索引，而字段顺序始终一致。

### 第十三步：内存映射读如何与宏协作

`IO_FLAG_MMAP_IFC` 打开时，read_index_up(FILE*) 构造 MappedFileIOReader，它持有 MmappedFileMappingOwner，把文件映射进地址空间。此后所有 READ1/READVECTOR 都从映射区的当前偏移读取——宏本身不知道底层是文件还是映射，它只调 `(*f)(ptr, size, n)` 这个统一的字节泵接口。这是 IOReader 抽象的价值：读端逻辑与数据来源解耦。对 IndexFlatCodes 派生类与 HNSW，READVECTOR 读入的 codes 可以让 MaybeOwnedVector 指向映射页而非复制，实现零拷贝。代价是映射区的生命周期必须与索引对象绑定——MaybeOwnedVector 的"Maybe Owned"正是为此：拥有的缓冲自己释放，借用的映射页不释放。

### 第十四步：二值读写树的独立分派

write_index_binary 与 write_index 是两棵平行树，读端也一样。read_index_binary_up 开头同样放 IndexNestingGuard，然后 READ1(h) 读 fourcc：`"IBxF"` 分支建 IndexBinaryFlat 并 read_index_binary_header；`"IBwF"` 分支读二值 IVF，先 read_binary_ivf_header（内部递归 read_index_binary 读量化器）；`"IBHf"`/`"IBHc"` 分支读二值 HNSW，再递归读 storage；`"IBMp"`/`"IBM2"` 分支读二值 IDMap。每个分支都调用 read_index_binary_header 做统一校验：`d > 0 且 d % 8 == 0`、`code_size == d/8`、`ntotal >= 0`。这三条把二值格式与浮点格式彻底分开——浮点侧校验的是 d 的范围与 ntotal 非负，二值侧多了一条整除约束。把 write_index_binary 的产物交给 read_index 读，会因为 fourcc 不在浮点分派链里而直接报错。

### 第十五步：错误信息怎么构造

所有拒绝都汇到 FaissException。FAISS_THROW_FMT 把格式串与参数交给异常构造函数，同时塞进 __PRETTY_FUNCTION__、__FILE__、__LINE__，所以 what() 里除了文案还有函数名与位置。`fourcc_inv_printable(h)` 负责把 0x70715149 这样的整数还原成" IxPQ"这样的可读标签，不可打印字节替换成点号——报错里同时给十六进制与可读形式，是为了让人立刻分辨"这是新版本才有的类型"还是"文件某处损坏"。对每个失败点都用不同的具体文案（invalid bool encoding、nesting depth exceeds limit、not recognized、read error in %s），而不是一句笼统的"反序列化失败"。上层若想按错误类型分支，只能匹配这些字符串——faiss 的 C++ 异常没有错误码枚举，这是绑定层要补的活。

### 第十六步：dynamic_cast 链的顺序敏感

write_index 的 if-else 链不是随便排的：`IndexFlatPanorama` 分支必须写在 `IndexFlat` 分支之前。因为 IndexFlatPanorama 是 IndexFlat 的子类，若先判 `dynamic_cast<const IndexFlat*>`，Panorama 会被当成普通 Flat 写，丢掉 n_levels 与 batch_size 字段，读端按 IxFP 分支读时就读不到 cum_sums。同理 `IndexBinaryHNSWCagra` 分支要排在 `IndexBinaryHNSW` 之前。这条纪律是继承层次在序列化里的投影：越具体的类型越靠前，否则会被父类分支"截胡"。写新索引分支时，插错位置不会编译报错，只会静默写错类型——这是动态分派格式特有的陷阱。read_index_up 的标签链没有这个问题（标签是精确相等比较），但写端顺序错了，读端连正确的标签都拿不到。

### 第十七步：legacy 标签分支如何兼容老格式

同一个逻辑类型有多个历史标签，读端为每一档写了细微差异的分支。IndexPQ 的 `"IxPQ"`、`"IxPo"`、`"IxPq"` 三个标签里，注释明确"Old versions of PQ all had metric_type set to INNER_PRODUCT"，所以读到老标签时会在读回 metric_type 后做一次修正；`"IxPo"` 与 `"IxPq"` 分支还会多读或少读一个字段。IndexFlat 的 `"IxFl"` 是"其它度量"的老标签，metric_arg 的读写要与 metric_type 条件保持一致。HNSW 的 `"IHNf"`、`"IHNp"`、`"IHNs"`、`"IHN2"`、`"IHNc"`、`"IHc2"`、`"IHfP"`、`"IHNr"`、`"IH00"` 九种标签对应不同存储类型与搜索模式，`"IH00"` 分支甚至要特殊处理旧版本的缺失字段。这些分支不是设计优雅的产物，而是"新代码必须能读旧 fourcc"这条契约的逐年兑现——每有一个格式变更就多一档标签，读端就多一段兼容逻辑。

### 第十八步：写端失败与读端失败的不对称

index_write.cpp 注释坦承"in this file, the read functions that encounter errors may leak memory"——写端的异常路径不保证回收已分配的资源，但写失败最多留下半截文件，不会让进程崩溃。读端则相反：它花了大力气做防御（循环上限、字节上限、递归深度、bool 规范编码），因为读的是不可信输入，一个坏字节触发的分配错误或栈溢出会直接杀掉服务进程。这种不对称是合理的工程取舍：写端的数据来自内存里活着的对象，可信；读端的数据来自文件、网络或用户上传，不可信。结论是凡"读外部格式"的代码路径，防御预算应当远高于写路径；agent 生成这类代码时也应按这个不对称分配检查密度。

<figure class="wiki-viz" data-viz="faiss-io-version-reject-fork" data-kind="flow-chart" data-title="版本不符与类型未知时的拒绝分叉：fourcc 不识别直接报错，二值维度与循环上限各走一条校验"></figure>

## 一次操作里数据怎么变

拿一个 `IndexFlatL2(d=4, ntotal=2, codes=8 个 float)` 写盘再读回，看字节流怎么流：

| 步 | 写入动作 | 写出的字节 | 读回动作 |
|---|---|---|---|
| 0 | 判定类型 | fourcc `"IxF2"` = 0x32784649 | READ1(h) → 命中 IxF2 分支 |
| 1 | write_index_header | d=4, ntotal=2, dummy, dummy, is_trained, metric=L2 | read_index_header 读六项并校验 d∈[0,1<<20+1] |
| 2 | WRITEXBVECTOR(codes) | size=8（浮点个数），32 字节浮点 | READXBVECTOR 读 size=8 再读 32 字节 |
| 3 | 关闭 writer | 文件落盘 | — |
| 4 | — | — | make_unique<IndexFlatL2>()，字段回填 |
| 5 | — | — | 返回 Index*，d=4、ntotal=2、codes 8 个 |

第 0 步的 fourcc 值按小端算：`'I'=0x49, 'x'=0x78, 'F'=0x46, '2'=0x32`，编码成 `0x49 | 0x78<<8 | 0x46<<16 | 0x32<<24 = 0x32467849`。这里要小心——实际写出的整数由 `fourcc()` 决定，本表重在展示"四个字符拼成一个整数"的机制，具体值以 `fourcc_inv_printable` 的还原为准。

### 写端 View 与读端 View 的边界：MaybeOwnedVector

IndexFlat 的 codes 字段类型是 `MaybeOwnedVector<uint8_t>`——它既可以拥有自己的堆缓冲，也可以指向 mmap 映射的页而不复制。WRITEXBVECTOR 在写端要求 size 是 4 的倍数，把字节数除以 4 当"浮点个数"记录，这是为了兼容早期把 codes 当 `float[]` 存的格式。读端 READXBVECTOR 乘回 4 字节数再 resize。这个"除以 4"的换算在今天看没有技术必要，却必须保留——删掉它，老文件里所有 IndexFlat 的 codes 长度都会被读成四分之一，后面字段跟着错位。这正是裸二进制格式"兼容税"的一个微观样本：一个历史上的表示选择，变成了永久的格式约束。

### 一次 mmap 加载的字节流走向

若用 `read_index("prod.idx", IO_FLAG_MMAP_IFC)` 加载一个 IndexFlatL2，字节流不进堆：read_index_up(FILE*) 检查 flags 命中，构造 MappedFileIOReader（持有 MmappedFileMappingOwner），把整个文件映射进地址空间；读端 READ1(h)、read_index_header、READVECTOR 全部从映射区按偏移读取，codes 向量最终指向映射页而非复制出来的堆内存。NTOTAL 与 d 等小字段读进对象自身，大块 codes 零拷贝。代价是映射文件的生命周期必须与索引对象绑定——MaybeOwnedVector 之所以"MaybeOwned"，就是为了表达"这块内存我借用映射、不负责 free"这层语义。注释把 IO_FLAG_MMAP_IFC 标为临时方案，说明作者自己也不满意这套借道设计，但它在 OnDiskInvertedLists 成熟前是可用的折中。

### 嵌套索引的字节布局

换成 `IndexIVFFlat(quantizer=IndexFlatL2, nlist=64)`，字节流变成嵌套结构：

```
"IVF2"(fourcc) → 公共头 → nlist=64 → nprobe=1
  → [递归] "IxF2"(fourcc) → 量化器公共头 → 量化器 codes
  → write_direct_map: type char → array vector → (Hashtable 时) pair 向量
  → 倒排列表: nlist 个 size + 各自的 codes/ids
```

读端按完全相同的顺序展开：读 IVF 头与 nlist/nprobe，递归 read_index 读量化器，read_direct_map 读映射，再按 nlist 个桶逐一读。任何一环写读顺序不一致，后面的桶偏移就会整体错位——这就是为什么"字段顺序"是这一页的核心。

### 版本不符的三个具体出口

| 场景 | 触发点 | 报错 |
|---|---|---|
| 老 faiss 读新标签 | 分派链未命中 | `Index type 0x... not recognized` |
| 文件损坏致 d 越界 | read_index_header | `FAISS_CHECK_RANGE` 失败或 d 范围异常 |
| 恶意超深嵌套 | IndexNestingGuard | `nesting depth exceeds limit of 50` |

三者都不静默降级：要么给出可读的类型信息，要么在分配内存前拒掉，要么在栈溢出前拒掉。这是 faiss 对"不可信输入"的统一态度。

<figure class="wiki-viz" data-viz="faiss-io-read-dispatch-sequence" data-kind="sequence-diagram" data-title="read_index 按类型分派到各子类读过程的时序：读 fourcc、建空对象、递归填充、守卫出栈"></figure>

## 关键取舍

### 取舍一：裸二进制字段顺序，换掉自描述格式的开销

faiss 选择"按字段顺序裸写"而不是 JSON 或带 schema 的格式。换来的是极小的序列化开销与几乎零解析成本——读文件基本就是 memcpy。代价是写读两端必须逐字对齐，任何字段顺序改动都要同步改两边，并且格式考古负担沉重（两个 dummy 留到今天）。

### 取舍二：用 fourcc 换标签而不是版本号

每个配置与类型组合一个标签，读端一个分支。好处是读端不需要先解析版本号再分支，标签本身就编码了类型与配置；坏处是分派链长达数百行、标签数量随配置组合膨胀，且老版本遇到新标签只能"不认识"而非"部分兼容"。

### 取舍三：兼容优先于精简——没用的字段也写

write_index.cpp 注释坦承某些搜索参数"maybe not useful to store?"，但还是写；IndexPQ 的 search_type 等字段照写；两个 dummy 留着。这是"格式稳定比精简更重要"的务实选择，代价是文件里始终有一些今天没人读的字节。

### 取舍四：读端防御换取对损坏与恶意文件的鲁棒性

范围检查、bool 规范编码、循环上限、字节上限、递归深度上限，五道防线换来对不可信输入的安全。代价是每次读取多若干分支检查，以及新增索引类型时必须记得在对应分支补上这些检查——漏一处就留一个漏洞。

## 边界与常见误解

**误解一：以为文件里有一个版本号字段。** 没有。版本演进靠 fourcc 标签变更与 legacy 分支兼容；"版本不符"表现为标签不认识而显式抛错。

**误解二：以为 write_index 与 write_index_binary 可以混用。** 不行。浮点与二值是两棵平行的读写树，二值头校验 d%8==0 与 code_size=d/8，浮点头没有这条。

**误解三：以为 dummy 字段没用就可以不读。** 必须读。写端写了两个 dummy，读端不读就会让后续字段整体错位，即使这两个值本身被丢弃。

**误解四：以为 io_flags 会改变文件格式。** 不改变。io_flags 只改变读端行为（跳数据、mmap、只读），fourcc 与字段顺序不变。

**误解五：以为读到的 bool 一定是规范的 0 或 1。** READ1_BOOL 专门验证规范编码，非法的 0x7F 之类会当场抛"invalid bool encoding"，不是静默当 true。

**误解六：以为组合索引的序列化是扁平的。** 是递归的：IVF 写 quantizer、HNSW 写 storage、Refine 写 base 与 refine，每一层都带自己的 fourcc。

**误解七：以为读错顺序只是数据不准。** 更常见的是直接报错或崩溃——裸二进制没有分隔符，错位后 size 字段读到的是一个巨大的随机数，触发字节上限或内存分配失败。

**误解八：以为 read_index 返回的指针调用方不用管。** `read_index_up` 返回 unique_ptr 自动管理；`read_index` 返回裸指针"for backward compatibility，caller is responsible for deleting"。两种入口的所有权语义不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/io.cpp` | `fourcc` | 四字符拼成 uint32_t 标签 |
| `faiss/impl/io.cpp` | `fourcc_inv_printable` | 报错时把标签还原成可读字符 |
| `faiss/impl/io_macros.h` | `WRITE1` / `READ1` | 单字段裸写与裸读，带行号报错 |
| `faiss/impl/io_macros.h` | `READVECTOR` | 读数组前做字节上限与溢出检查 |
| `faiss/impl/io_macros.h` | `READ1_BOOL` | bool 规范编码校验，防未定义行为 |
| `faiss/impl/index_write.cpp` | `write_index` | dynamic_cast 分派，逐类型写 fourcc |
| `faiss/impl/index_write.cpp` | `write_index_header` | 公共头六字段的固定顺序 |
| `faiss/impl/index_write.cpp` | `write_ivf_header` | IVF 头与量化器的递归写 |
| `faiss/impl/index_read.cpp` | `read_index_up` | 读 fourcc 后按标签分派到子类 |
| `faiss/impl/index_read.cpp` | `IndexNestingGuard` | 递归深度上限 50 的栈守卫 |
| `faiss/impl/index_read.cpp` | `read_index_header` | 公共头读回与 d/ntotal 校验 |
| `faiss/index_io.h` | `IO_FLAG_MMAP_IFC` | 临时标注的 mmap 加载标志 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`index_write.cpp`、`index_read.cpp`、`io_macros.h`、`io.cpp` 的实现，本页所有符号的出处。
- [faiss wiki: Faiss index storage](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)：索引持久化的官方说明与读写示例。
- [FourCC（Wikipedia）](https://en.wikipedia.org/wiki/FourCC)：四字符码的编码约定与历史背景。

## 与主核 / AI 的关系

对 agent 与系统设计有五条启示：

1. **格式要能自描述到"类型可判别"。** faiss 用 fourcc 让读端知道该走哪个分支，老版本遇到新类型显式拒绝而非猜测。给 agent 设计持久化格式时，至少要有一个可判别的类型标识，避免靠内容猜结构。

2. **裸二进制的字段顺序是一份隐式契约。** 写读两端逐字对齐，改一处必须改两处。让 agent 生成这类代码时，应把写与读放在同一处或生成自同一份 schema，避免两处漂移。

3. **把反序列化当不可信输入。** 范围检查、bool 规范编码、循环上限、字节上限、递归深度上限五道防线，缺一处就是漏洞。agent 读外部文件时，这些校验应当默认内建。

4. **兼容是长期成本，不是一次性工作。** 两个无用 dummy 留到今天、一批 legacy 标签分支，都是为兼容老文件付出的持续代价。设计 v1 格式时就要想好演进路径，否则兼容税会逐年累积。

5. **错误要带可诊断信息。** "Index type 0x... not recognized" 同时给出整数与可读标签，让人一眼判断是新类型还是坏文件。给 agent 写解析器时，拒绝信息里应包含足以定位的原始数据，而不是一句笼统的"格式错误"。
