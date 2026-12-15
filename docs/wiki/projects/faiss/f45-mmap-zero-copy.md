---
project: faiss
feature: mmap-zero-copy
title: mmap 内存映射与零拷贝加载：视图替换、缺页与页缓存共享
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/mapped_io.h
    symbols: [MmappedFileMappingOwner, MappedFileIOReader, mmap, filedescriptor]
  - path: faiss/impl/mapped_io.cpp
    symbols: [PImpl, operator, data, size]
  - path: faiss/impl/maybe_owned_vector.h
    symbols: [MaybeOwnedVector, create_view, is_owned, MaybeOwnedVectorOwner]
  - path: faiss/impl/index_read.cpp
    symbols: [read_vector_base, read_index_up, ZeroCopyIOReader]
  - path: faiss/index_io.h
    symbols: [IO_FLAG_MMAP, IO_FLAG_MMAP_IFC, IO_FLAG_READ_ONLY, IO_FLAG_SKIP_IVF_DATA]
  - path: faiss/invlists/OnDiskInvertedLists.cpp
    symbols: [OnDiskInvertedLists, do_mmap, prefetch_lists, update_totsize]
---

# mmap 内存映射与零拷贝加载：视图替换、缺页与页缓存共享

## 先讲个场景

你手上有一个 180 GB 的 `IndexIVFFlat` 索引文件，机器内存只有 64 GB。按常规做法调 `read_index("huge.idx")`，程序开始读：先把四个字节的 fourcc 读出来，再读 `d`、`ntotal`，然后一层层把倒排表里的 codes 和 ids 全部 `resize` 出来再 `READVECTOR` 填进去。180 GB 的字节从磁盘流进用户态堆，撑到一半就被 OOM 杀掉。更气人的是，你其实只想对这 180 GB 做一次 Top-k 查询，真正碰到的向量可能不到 1%。

于是你查文档，发现 `read_index` 有个 `io_flags` 参数，里面有两个跟 mmap 有关的标志：`IO_FLAG_MMAP_IFC` 和 `IO_FLAG_MMAP`。你试着传进去，再调 `read_index("huge.idx", IO_FLAG_MMAP_IFC)`——这次打开几乎瞬间返回，`ntotal` 也读出来了，但进程驻留内存几乎没涨。查询时，随着搜索扫过若干条倒排链，内存才一点点涨起来，而且涨到几十 GB 就不再涨了。

这两个标志走的是两条不同的实现路径，别混为一谈。前者让 `MaybeOwnedVector` 从「自己拥有一段 `std::vector`」变成「持有一个指向文件映射区的视图」，读完一个字段就把刚分配的堆内存换成视图、把堆副本释放掉——源码注释把这件事叫 view-substitution（视图替换）。后者把 `ArrayInvertedLists` 转成 `OnDiskInvertedLists`，倒排表整个落在一段 `MAP_SHARED` 映射里，按需调页。这一页讲的就是这两条路径各自的入口、数据结构与省掉的那次拷贝，以及为什么大索引「打开飞快」不是玄学。

## 一句话职责

mmap 加载让 `read_index` 的读端在遇到可映射字段时，用 `MappedFileIOReader::mmap` 直接从映射区取地址、经 `MaybeOwnedVector::create_view` 建成共享视图，把「磁盘→用户态堆」的那次全量拷贝换成「文件页缓存→进程地址空间」的按页触碰；`IO_FLAG_MMAP_IFC` 管 `IndexFlatCodes` 系与 HNSW 的码向量，`IO_FLAG_MMAP` 管把倒排表转成 `OnDiskInvertedLists`。

## 机制是什么

### 一次「读」，两种动作：copy 与 quasi-read

`MappedFileIOReader` 是 `IOReader` 的子类，但它重写了两个语义完全不同的入口。`operator()` 是常规读：它内部调用 `mmap` 拿到映射区地址后，还要走一次 `memcpy` 把字节搬进调用方给的缓冲——这是真拷贝。而 `mmap()` 是「准读」：它只返回映射区里的一个地址，并把读游标 `pos` 往前推，一个字都不搬。注释写得很直白——`perform a quasi-read that returns a mmapped address, owned by mmap_owner`。零拷贝省掉的就是 `operator()` 里那次 `memcpy`，前提是该字段的容器能接受「指向别处的视图」而不是「自己的一段堆」。

### 文件到地址空间：谁真正调页

`MmappedFileMappingOwner` 持有一个 `PImpl`，在 Unix 分支里用 `mmap(nullptr, filesize, PROT_READ, MAP_SHARED, fileno(f), 0)` 把整个文件映射进地址空间，随后调 `madvise(address, filesize, MADV_RANDOM)` 告诉内核这是随机访问模式，别做顺序预读。Windows 分支对应 `CreateFileMapping` + `MapViewOfFile`。注意文件描述符在映射建立后就可以关掉——映射区本身维持对文件的引用。这些动作都发生在**构造 `MmappedFileMappingOwner` 的那一刻**，代价只有一次 `fstat` 和一次映射系统调用，跟文件大小基本无关。真正的字节搬运推迟到第一次触碰某个虚拟地址时由内核的缺页处理完成：页缓存里没有就从磁盘读进来，有了就直接把页表项指过去。所以「打开飞快、查询时慢慢涨内存」是整个机制的必然结果，而不是什么懒加载技巧。

这里的共享是关键。映射用 `MAP_SHARED`，意思是进程地址空间里的那段虚拟内存**就是**内核页缓存里的那几页，不是它的副本。同一台机器上如果两个进程映射同一个索引文件，它们共享同一份页缓存——第二个进程几乎不额外占物理内存。这正是零拷贝省掉的那次拷贝：常规 `read` 走的是「磁盘→页缓存→用户态堆」，页缓存到堆之间有一次 `memcpy`；映射后堆这一份消失了，搜索代码直接读页缓存映射出来的地址。

### 谁能当视图：`MaybeOwnedVector` 的两态

零拷贝不是对所有字段都成立，它要求字段的容器能被「换成视图」。`MaybeOwnedVector<T>` 就是这个容器：它有两个互斥状态，由 `is_owned` 区分。`is_owned == true` 时数据在自己撑的 `owned_data`（一个 `std::vector<T>`）里，`c_ptr`/`c_size` 指向这段堆；`is_owned == false` 时数据在别处，`view_data`/`view_size` 记下地址与长度，`owner` 记下谁持有底层资源，`c_ptr`/`c_size` 指向视图。对外统一暴露 `data()`、`size()`、`operator[]`，所以上层搜索代码完全看不出自己读的是堆还是映射页——它只管按 `c_ptr` 取字节。

`create_view(address, n_elements, owner)` 是建视图的工厂：它把 `is_owned` 置 `false`、`view_data` 指向映射地址、`owner` 存进共享指针，然后返回。返回的视图一旦 `move` 赋值回目标字段，目标原来撑的那段堆就随临时对象析构被释放——这就是源码注释说的「堆分配被 mmap 视图替换释放」。反过来，凡是视图状态调用的写操作（`resize`、`clear`、`insert`、`erase`、`at`、`begin`）都用 `FAISS_ASSERT_MSG(is_owned, "This operation cannot be performed on a viewed vector")` 挡住：映射进来的只读视图不能被原地改。这解释了一个重要边界——**映射加载的索引是只读的**，想改就得先想办法让它重新 owning。

### 两条标志的分工

`IO_FLAG_MMAP_IFC`（`1 << 9`，IFC 即 IndexFlatCodes）是较新的通用路径：它让 `read_index_up` 在入口处检测到该标志后，自动构造 `MmappedFileMappingOwner` 与 `MappedFileIOReader`，再把 reader 传给递归的 `read_index_up`。注释明确说它是临时方案，期望将来跟 `IO_FLAG_MMAP` 合并。它覆盖的是 `IndexFlatCodes` 派生索引（如 `IndexFlatL2`、`IndexPQ`、`IndexScalarQuantizer`）的 `codes` 字段以及 HNSW 的存储向量。判断「这个 reader 支不支持映射」靠 `dynamic_cast<MappedFileIOReader*>`，转成功了才走视图分支，否则老老实实按普通 reader 读。

`IO_FLAG_MMAP`（值里含 `IO_FLAG_SKIP_IVF_DATA | 0x646f0000`）是老路径，语义是「把 `ArrayInvertedLists` 当 `OnDiskInvertedLists` 加载」。它不走 `MappedFileIOReader`，而是在读到倒排表时由 `OnDiskInvertedListsIOHook` 处理：`read_ArrayInvertedLists` 要求 reader 是 `FileIOReader`（注释写 `mmap only supported for File objects`），然后直接在原文件上做映射。它还会配合 `IO_FLAG_READ_ONLY` 决定映射保护位，配合 `IO_FLAG_ONDISK_SAME_DIR` 重写文件名路径。

<figure class="wiki-viz" data-viz="faiss-mmap-cache-hierarchy" data-kind="cache-hierarchy" data-title="磁盘文件、内核页缓存与进程虚拟地址的三层关系：映射共享的是哪一段"></figure>

## 数据结构长什么样

### `MappedFileIOReader`：一个游标加一个共享 owner

```cpp
struct MappedFileIOReader : IOReader {
    std::shared_ptr<MmappedFileMappingOwner> mmap_owner;
    size_t pos = 0;
    size_t operator()(void* ptr, size_t size, size_t nitems) override;
    size_t mmap(void** ptr, size_t size, size_t nitems);
    int filedescriptor() override;
};
```

`pos` 是唯一的读游标。字段表里没有缓冲区——因为它不拥有字节，字节都在 `mmap_owner` 指向的映射区里。所有读操作都从 `pos` 出发：`mmap()` 算出 `*ptr = mmap_owner->data() + pos`，再推进 `pos += size * actual_nitems`；`operator()` 在这个地址上做 `memcpy`。`filedescriptor()` 在这个实现里直接 `return -1` 并留了 `// todo`，是个未完成的接口——任何依赖真实 fd 的路径都不能用它。

### `MmappedFileMappingOwner` 与它的 `PImpl`

```cpp
struct MmappedFileMappingOwner : public MaybeOwnedVectorOwner {
    explicit MmappedFileMappingOwner(const std::string& filename);
    explicit MmappedFileMappingOwner(FILE* f);
    ~MmappedFileMappingOwner();
    void* data() const;
    size_t size() const;
    struct PImpl;
    std::unique_ptr<PImpl> p_impl;
};
```

它继承 `MaybeOwnedVectorOwner`——那个只有虚析构的空接口，存在的唯一目的是让 `MaybeOwnedVector::owner` 能用一个 `shared_ptr` 把底层资源「拴住」：只要还有任何一个视图活着，`owner` 的引用计数就不归零，映射区就不会被 `munmap`。`PImpl` 是把平台相关的映射句柄藏进 `.cpp` 的惯用法，Unix 版本只有 `ptr` 与 `ptr_size` 两个字段，析构里 `munmap(ptr, ptr_size)`；Windows 版本多一个 `mapping_handle`，析构里 `UnmapViewOfFile` 加 `CloseHandle`。

| 字段 | 类型 | 作用 |
|---|---|---|
| `mmap_owner` | `shared_ptr<MmappedFileMappingOwner>` | 持有映射区，决定何时 `munmap` |
| `pos` | `size_t` | 映射区内的读游标，单调递增 |
| `p_impl->ptr` | `void*` | 映射区基址，`data()` 返回它 |
| `p_impl->ptr_size` | `size_t` | 文件字节数，`size()` 返回它 |

### `MaybeOwnedVector<T>` 的两态字段

| 状态 | `is_owned` | 数据所在 | 指针/长度 | owner |
|---|---|---|---|---|
| 拥有 | `true` | `owned_data`（堆） | `c_ptr = owned_data.data()` | 通常空 |
| 视图 | `false` | 外部映射区 | `c_ptr = view_data` | 指向 `MmappedFileMappingOwner` |

`byte_size()` 返回 `c_size * sizeof(T)`，`operator==` 用 `memcmp` 比较两段数据——视图与拥有态之间可以直接比较，因为它们对外都表现为连续字节。写操作全带 `FAISS_ASSERT_MSG(is_owned, ...)`：这是视图只读性的执行点，不是靠文档约定。

`MaybeOwnedVector` 还定义了完整的拷贝构造、移动构造与两个赋值运算符，目的是让「拥有态↔视图态」的转换安全：拷贝构造会连同 `is_owned`、`owned_data`、`view_data`、`view_size`、`owner` 一起复制，然后按当前状态重算 `c_ptr`/`c_size`——拷贝视图时 `c_ptr` 仍指向原映射区，`owner` 的共享指针也一并复制，所以映射区的生命周期被延长到最后一个视图析构为止。移动构造把 `owner` 转移给新对象并把原对象的 `owner` 置空，避免两份对象在析构时重复释放。赋值运算符采用「构造临时对象再 `swap`」的写法：`operator=(const MaybeOwnedVector& other)` 先 `cloned(other)` 再用 `swap(*this, cloned)`，`operator=(MaybeOwnedVector&& other)` 同理用 `moved(std::move(other))`。这个写法正是视图替换能成立的关键——`target = std::move(mmapped_view)` 时，旧的拥有态数据被 swap 进临时对象、函数返回即析构，于是堆副本被释放。

`owner` 字段的注释写得很直白：它「可以为 `nullptr`，存在的唯一目的是避免棘手的内存/资源泄漏」。对拥有态向量，没有底层外部资源，`owner` 就是空；对视图态，它必须指向真正持有那块内存的 `MaybeOwnedVectorOwner` 子类——在 mmap 路径里就是 `MmappedFileMappingOwner`。整个设计把「谁释放内存」的问题收敛成一个 `shared_ptr` 的引用计数：只要还有视图引用映射区，`MmappedFileMappingOwner` 的析构（以及其中的 `munmap`）就不会发生，索引对象析构后也不会留下悬空指针。

### `OnDiskInvertedLists`：把倒排表铺进一段映射

```cpp
struct OnDiskInvertedLists : InvertedLists {
    std::vector<List> lists;      // nlist 条，每条记 size/capacity/offset
    std::list<Slot> slots;        // 空闲块
    std::string filename;
    size_t totsize;               // 映射总字节数
    uint8_t* ptr;                 // mmap 基址
    bool read_only;               // 映射是否只读
    LockLevels* locks;
    OngoingPrefetch* pf;
    int prefetch_nthread;         // 默认 32
};
```

每条倒排表在映射区里是一段连续区间：先 `codes[capacity * code_size]`，紧跟 `ids[capacity]`，前 `size` 个元素有效，其余未初始化。`lists[i]` 里的 `offset` 是字节偏移、`capacity` 是分配容量、`size` 是实际条目数。扩容时 `update_totsize` 会先 `munmap` 旧区、`truncate` 文件到新大小、再 `do_mmap` 重建映射——所以增量添加很慢，头文件注释直接建议用默认 `ArrayInvertedLists` 累积、再用 `merge_from` 一次性转成紧凑的 OnDisk。

### 四个标志的取值关系

| 标志 | 值 | 作用 |
|---|---|---|
| `IO_FLAG_READ_ONLY` | `2` | 映射用 `PROT_READ`，`OnDiskInvertedLists.read_only = true` |
| `IO_FLAG_SKIP_IVF_DATA` | `8` | 不读倒排表数据，只读长度 |
| `IO_FLAG_MMAP` | `SKIP_IVF_DATA \| 0x646f0000` | 把 `ArrayInvertedLists` 转 `OnDiskInvertedLists` |
| `IO_FLAG_MMAP_IFC` | `1 << 9` | 让 `IndexFlatCodes` 系与 HNSW 的向量走视图替换 |

注意 `IO_FLAG_MMAP` 的取值里**按位或进了 `IO_FLAG_SKIP_IVF_DATA`**：这是一个刻意的复用——它让读端在遇到倒排表时跳过常规数据读取，改由 OnDisk hook 接管映射。两个标志不是并列独立的开关，而是一个包含另一个。

<figure class="wiki-viz" data-viz="faiss-mmap-page-fault-steps" data-kind="step-machine" data-title="从打开映射到首次触碰触发缺页：六个推进步骤"></figure>

## 怎么实现的

### 第一步：入口决定是否启用映射 reader

`read_index_up(FILE*, int io_flags)` 与 `read_index_up(const char* fname, int io_flags)` 开头都检查 `(io_flags & IO_FLAG_MMAP_IFC) == IO_FLAG_MMAP_IFC`。成立时构造 `MmappedFileMappingOwner`（可以从文件名或已打开的 `FILE*`），再构造 `MappedFileIOReader reader(owner)`，把 reader 传给递归版本 `read_index_up(&reader, io_flags)`；不成立时构造普通 `FileIOReader`。二进制索引的 `read_index_binary_up` 有一模一样的分支。这一步没有任何字节被读取——它只决定「后面用哪种 reader」。

### 第二步：`read_vector_base` 的模板分派

`read_vector_base(VectorT& target, IOReader* f, beforeknown_size, size_multiplier)` 是视图替换的核心。它先用 `if constexpr (is_maybe_owned_vector_v<VectorT>)` 判断目标容器是不是 `MaybeOwnedVector`——只有这种容器能当视图。然后两次 `dynamic_cast`：先试 `MappedFileIOReader* mf`，成功就按映射路径走；再试 `ZeroCopyIOReader* zr` 作为另一条零拷贝路径；两者都不匹配才回落到普通读。用 `dynamic_cast` 而不是标志位判断，意味着「这个 reader 到底支不支持视图」由 reader 的动态类型说话，不会跟 `io_flags` 不一致。

### 第三步：映射路径的具体动作

在 `mf != nullptr` 分支里，先确定元素个数 `size`：如果调用方通过 `beforeknown_size` 已知长度（比如字段在别处已经读过）就直接用，否则 `READANDCHECK(&size, 1)` 从文件读一个 `size_t`。接着乘上 `size_multiplier`（读 8 位码时长度单位可能是字节而非元素，这里做换算）。然后 `mf->mmap((void**)&address, sizeof(value_type), size)` 拿到映射地址并校验 `nread == size`，最后 `VectorT::create_view(address, nread, mf->mmap_owner)` 建视图并 `target = std::move(mmapped_view)`。

### 第四步：堆副本在哪一刻被释放

`target = std::move(mmapped_view)` 触发 `MaybeOwnedVector` 的移动赋值：它先构造一个 moved 临时对象，再 `swap(*this, moved)`。swap 之后旧的拥有态数据落进临时对象，函数返回时临时对象析构，`owned_data` 那段堆随之释放。源码在 `ilar`（`ArrayInvertedLists` 的 fourcc）分支前专门写了一段注释：resize 与读在每条链上一次完成，让该链的堆分配在下一条分配前就被视图替换释放，从而把峰值堆内存限制在「一条链的量」——这对数百 GB 的 IVF 索引至关重要。

### 第五步：普通读作为回落

如果 reader 既不是 `MappedFileIOReader` 也不是 `ZeroCopyIOReader`，`read_vector_base` 返回 `false`，调用方用常规路径：`resize` 出堆缓冲再读。这条路径保证了同一套 `read_index` 代码在 `io_flags = 0` 时行为完全不变——映射是可选增强，不是必选前提。

### 第六步：`OnDiskInvertedLists` 的映射构建

走 `IO_FLAG_MMAP` 时，倒排表由 `OnDiskInvertedListsIOHook::read` 处理：读 `nlist`、`code_size`、各链的 `lists`（POD 数组）、空闲 `slots`、文件名与 `totsize`，若没有 `IO_FLAG_SKIP_IVF_DATA` 则调 `od->do_mmap()`。`do_mmap` 根据 `read_only` 选 `"r"` 或 `"r+"` 模式打开文件、选 `PROT_READ` 或 `PROT_WRITE|PROT_READ`，用 `MAP_SHARED` 建立映射后关掉文件描述符。另一条 `read_ArrayInvertedLists` 则把已读进内存的 `ArrayInvertedLists` 就地转成 OnDisk：它要求 reader 是 `FileIOReader`，在映射区里按各链大小紧凑排布 codes 与 ids。

### 第七步：预取把随机访问变成批量调页

映射加载的查询延迟主要来自缺页。`OnDiskInvertedLists::prefetch_lists(list_nos, n)` 提供显式预取：它把有效的链号收集进 `list_ids`，起最多 `prefetch_nthread`（默认 32）个 pthread，每个线程从共享队列取链号，读该链的第一个字节来触发调页，读过就丢。头文件注释建议「当已知一批链将被访问时调用它」。这是把「搜索过程中一条条缺页、随机 IO」变成「查询前一次性并发调页」的手动优化——faiss 不替你决定何时预取，它只提供原语。

## 一次操作里数据怎么变

拿一个 `IndexFlatL2`（`d = 128`、`ntotal = 1000 万`，码就是 1000 万 × 128 个 float ≈ 5 GB），看它从文件加载到第一次查询的六个时刻，只盯四个量：堆上 `codes` 的字节、`codes.c_ptr` 指向哪里、`is_owned`、映射区驻留页数。

| 时刻 | 动作 | 堆上 codes | `c_ptr` 指向 | `is_owned` | 映射驻留 |
|---|---|---|---|---|---|
| 0 | 调 `read_index(fname, IO_FLAG_MMAP_IFC)` 之前 | 0 | — | — | 0 |
| 1 | 构造 `MmappedFileMappingOwner` | 0 | — | — | 0（只建映射） |
| 2 | 读到 `codes` 字段、`resize` 出堆 | 5 GB | 堆 | `true` | 0 |
| 3 | `create_view` + `move` 赋值 | 0（已释放） | 映射区 | `false` | 0 |
| 4 | 第一次 `search` 触碰前几个码 | 0 | 映射区 | `false` | 少量页 |
| 5 | 扫过更多链 | 0 | 映射区 | `false` | 增至触及的页 |

### 第 1、2 步之间的关键窗口

第 1 步只建立映射、不读任何数据，所以 `read_index` 几乎瞬时返回。第 2 步里代码确实短暂 `resize` 出了一份 5 GB 的堆缓冲——这是视图替换策略的代价：它必须先有容器才能读长度，读端没有「直接就地建视图、完全不分配」的捷径。但峰值堆内存被控制在「一个字段的量」：第 3 步马上把它换成视图并释放。对整个索引里所有可映射字段依次如此，峰值就是最大的那个字段，而不是整个索引。

### 第 3 步为什么不算「拷贝」

从字节流动看：磁盘上的码本来在页缓存里，第 2 步的堆缓冲是从页缓存 memcpy 出来的副本，第 3 步把这份副本丢掉、让 `c_ptr` 直接指向页缓存的映射地址。最终留存的数据只有页缓存那一份。所谓「零拷贝」指的就是**稳态下没有用户态副本**，不等于过程中一次都没分配。这一点常被误读——看第 2 步会发现其实分配过又释放了。

### 第 4、5 步：驻留内存由访问模式决定

映射建立后，进程地址空间里这 5 GB 虚拟地址已经「存在」，但物理页要到触碰时才分配。搜索只读它实际扫到的码：扫 1% 的向量，正常情况下只调进对应页（外加页缓存预读的部分）。`MADV_RANDOM` 告诉内核别做激进的顺序预读，所以驻留量更贴近真实访问。`OnDiskInvertedLists` 那条路径上，开发者还可以用 `prefetch_lists` 提前并发调页，把第 4 步的分散缺页合并成一批。

### 一次失败的模式

如果 reader 不是 `MappedFileIOReader`（例如调用方传的是自定义 `IOReader`），`dynamic_cast` 返回 null，第 3 步不发生，`codes` 保持 owning 状态——索引照常可用，只是 5 GB 堆副本一直在。映射是「能成就成、不能成就回落」的增强，不会因为没有映射 reader 而报错。反过来，`IO_FLAG_MMAP_IFC` 配上一个普通 `FileIOReader` 时，`read_index_up(FILE*)` 入口会自己把 `FILE*` 升级成 `MappedFileIOReader`，所以常见用法不会踩这个坑。

<figure class="wiki-viz" data-viz="faiss-mmap-memory-state-diff" data-kind="state-diff" data-title="全量读入与映射加载在打开耗时、稳态内存、首次查询与可写性上的四项差异"></figure>

## 关键取舍

### 取舍一：视图替换，而不是「一开始就零分配」

理论上可以让读端在分配容器前就判断「这个字段能映射」，直接建视图、完全不碰堆。faiss 没这么做，而是先按老逻辑 `resize` 再替换。代价是一次短暂的大分配，收益是读端代码几乎不用改——`read_vector_base` 的回落路径仍是原来的 `resize` + 读，映射只是在末尾插一步 swap。**用一次可回收的峰值分配，换来了对既有读代码的最小侵入**。

### 取舍二：只读视图，牺牲可写性换安全

`MaybeOwnedVector` 的视图态把所有写操作用 `FAISS_ASSERT_MSG` 挡掉。这意味着映射进来的索引不能原地 `add`——想加数据得先让字段重新 owning。换来的是「不会出现写穿只读映射、把文件改坏」这类问题，也让 `owner` 的共享指针语义简单：映射区只读共享，不存在写时复制的复杂性。**用可写性换掉了共享安全**，这和 `IO_FLAG_READ_ONLY` 的语义一脉相承。

### 取舍三：两套标志并存，而不是统一成一套

`IO_FLAG_MMAP_IFC` 的注释坦白它是临时方案，期望跟 `IO_FLAG_MMAP` 合并。但历史上 `OnDiskInvertedLists` 与 `IndexFlatCodes` 的存储结构差异太大（一个是指针+zones 的倒排表，一个是连续 codes 数组），强行统一会让两边都别扭。faiss 选择让两套并存、各自演进。**用接口碎片化换掉了模型强行统一的复杂度**，代价是调用方得记住哪个标志管哪类字段——传 `IO_FLAG_MMAP` 想让 flat 索引零拷贝是无效的，得传 `IO_FLAG_MMAP_IFC`。

### 取舍四：`dynamic_cast` 分派，而不是标志透传

读端不检查 `io_flags` 来决定某字段是否映射，而是看 reader 的动态类型。这让 `read_vector_base` 与上层标志解耦：同一个读函数既能服务映射 reader，也能服务普通 reader 和 `ZeroCopyIOReader`。代价是运行时类型检查的开销与 RTTI 依赖，但相对于动辄 GB 的 IO 可以忽略。**用一点运行时开销换掉了读逻辑的条件分支爆炸**。

## 边界与常见误解

**误解一：以为 `IO_FLAG_MMAP` 和 `IO_FLAG_MMAP_IFC` 是一回事。** 前者把 `ArrayInvertedLists` 转成 `OnDiskInvertedLists`，走 `OnDiskInvertedListsIOHook`，只管倒排表；后者走 `MappedFileIOReader` + `MaybeOwnedVector::create_view`，管 `IndexFlatCodes` 派生索引与 HNSW 的向量。给 `IndexFlatL2` 传前者不会让它的 codes 零拷贝。

**误解二：以为映射后完全不分配内存。** 第 2 步的 `resize` 是真实分配，只是第 3 步马上释放。稳态下没有用户态副本，但过程中有峰值。理解这一点才能解释为什么加载超大索引时仍需要能容纳最大单个字段的内存。

**误解三：以为映射进来的索引还能继续 `add`。** 视图态的 `resize`/`clear`/`insert`/`at` 全被 `FAISS_ASSERT_MSG(is_owned, ...)` 挡住。映射索引是只读的，`IO_FLAG_READ_ONLY` 只是让映射保护位也只读，两层都在说同一件事。

**误解四：以为 `MADV_RANDOM` 会预读更多数据。** 恰恰相反，它告诉内核这是随机访问，抑制顺序预读，让驻留内存贴近真实访问。想主动调页得用 `OnDiskInvertedLists::prefetch_lists`。

**误解五：以为 `filedescriptor()` 返回可用 fd。** `MappedFileIOReader::filedescriptor()` 直接 `return -1`，还留着 `// todo`。任何依赖真实文件描述符的路径在这里拿不到东西。

**误解六：以为 `IO_FLAG_SKIP_IVF_DATA` 与 `IO_FLAG_MMAP` 互斥。** `IO_FLAG_MMAP` 的取值本身就按位或进了 `IO_FLAG_SKIP_IVF_DATA`——它靠这个位让常规倒排表读取跳过，好让 OnDisk hook 接管。两者是包含关系，不是并列开关。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/mapped_io.h` | `MappedFileIOReader` | 提供 `mmap()` 准读与 `operator()` 拷贝读两种入口 |
| `faiss/impl/mapped_io.cpp` | `PImpl` | 平台相关的 `mmap`/`munmap` 与 `MADV_RANDOM` |
| `faiss/impl/maybe_owned_vector.h` | `MaybeOwnedVector` | 拥有态/视图态两态容器，`create_view` 建视图 |
| `faiss/impl/index_read.cpp` | `read_vector_base` | 用 `dynamic_cast` 分派映射读与视图替换 |
| `faiss/index_io.h` | `IO_FLAG_MMAP_IFC` | 打开 `IndexFlatCodes`/HNSW 视图替换的标志 |
| `faiss/invlists/OnDiskInvertedLists.cpp` | `do_mmap` | 建立 `MAP_SHARED` 映射，`prefetch_lists` 并发调页 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`mapped_io`、`maybe_owned_vector` 与 `index_io` 的源码出处。
- [faiss wiki: Lower memory footprint](https://github.com/facebookresearch/faiss/wiki/Lower-memory-footprint)：大索引用 mmap 加载以控制内存占用的官方说明。
- [mmap(2) — Linux manual page](https://man7.org/linux/man-pages/man2/mmap.2.html)：`MAP_SHARED`、`PROT_READ` 与缺页调页的系统调用语义。

## 与主核 / AI 的关系

主核要管的是数十 GB 级索引的「打开即可查、内存随访问增长」，faiss 的这套视图替换给出一个可对照的样本，五条工程启示：

1. **零拷贝的收益在稳态，不在过程。** 视图替换先分配再释放，峰值仍要能装下最大字段。给 agent 设计大数据加载器时，要区分「峰值内存」与「驻留内存」，别把零拷贝误解为零分配。

2. **让类型说话，别让标志说话。** `read_vector_base` 用 `dynamic_cast` 判断 reader 能力，读逻辑不依赖上层标志透传。把「能不能零拷贝」做成类型的能力而非布尔参数，能减少大量条件分支和状态不一致。

3. **只读视图要把写操作堵在执行点。** `FAISS_ASSERT_MSG(is_owned, ...)` 让每个写口子自己拒绝，而不是靠调用方自觉。共享映射一旦可写，引用计数与写时复制的复杂度会成倍上升。

4. **懒加载把成本推到访问时，就需要预取原语。** mmap 让打开飞快，但缺页延迟落在查询路径上。提供 `prefetch_lists` 这类手动优化，把「何时批量调页」的决策留给更懂访问模式的调用方，是务实的分工。

5. **临时方案并存比强行统一更诚实。** 两套 mmap 标志各管一类结构，注释坦白待合并。agent 写兼容层时，与其抽象出一个覆盖所有存储形态的统一接口，不如承认差异、显式列出各自适用范围。
