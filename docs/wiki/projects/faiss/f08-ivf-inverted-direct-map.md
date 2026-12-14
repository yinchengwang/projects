---
project: faiss
feature: ivf-inverted-direct-map
title: IndexIVF 倒排列表与直接映射
page_type: feature
schema_version: 2
refs:
  - path: faiss/invlists/InvertedLists.h
    symbols: [InvertedLists, ArrayInvertedLists, add_entry, list_size, get_ids, get_codes, ScopedIds]
  - path: faiss/invlists/InvertedLists.cpp
    symbols: [add_entries, list_size, get_ids, resize, update_entries]
  - path: faiss/invlists/DirectMap.h
    symbols: [DirectMap, lo_build, lo_listno, lo_offset, Hashtable, NoMap, Array]
  - path: faiss/invlists/DirectMap.cpp
    symbols: [remove_ids, get, set_type, add_single_id, Hashtable]
  - path: faiss/IndexIVF.cpp
    symbols: [add_core, reconstruct, remove_ids, make_direct_map, search, add_with_ids]
  - path: faiss/IndexIVF.h
    symbols: [IndexIVF, invlists, direct_map, nlist]
---

# IndexIVF 倒排列表与直接映射

## 先讲个场景

你建了一个 `IVF4096,Flat` 索引，灌进一百万条向量，查询跑得很欢。某天业务要「把 id 为 88123 的那条向量原样取回来」，你很自然地写 `index->reconstruct(88123, buf)`——程序却抛了一条 `direct map not initialized`。你查文档，发现还得先调一句 `index->make_direct_map(true)` 才能重构。更奇怪的是，补上这句之后，之前已经灌进去的一百万条向量依然重构不了，只有重新 `add` 的才行。

第二周又要按 id 删除一批向量。你发现 `remove_ids` 在默认配置下要扫过所有倒排链表，而在打开直接映射、并且用 `IDSelectorArray` 传入 id 列表时，它却能按 id 直接定位到桶和偏移，几乎瞬间完成。但换成 `add_with_ids` 灌进来的任意 id 后，删除又可能报「remove not supported with this direct_map format」。

这些现象都指向同一个设计：**倒排列表把向量按归属分桶存放，查询时只读少数桶所以快；但「按 id 反查一条向量在哪」这个反向问题，倒排结构本身回答不了**。faiss 用一张可选的 `DirectMap` 表专门补这个反向索引，而它默认是关闭的。这一页讲清楚倒排表在内存里怎么分段、直接映射怎么把 id 翻译成桶内偏移，以及这张表开着和关着时删除与重构的代价差在哪。

## 一句话职责

`IndexIVF` 把向量按粗量化器分配的列表号分门别类地存进 `invlists`（倒排表），查询时只探 `nprobe` 个列表而不是全库；`DirectMap`（直接映射）是一张可选的反向表，把外部 id 翻译成一个编码了「列表号 + 桶内偏移」的 64 位 `LO`（list-offset），从而支持 `reconstruct` 按 id 取回单条向量、以及 `remove_ids` 按 id 定点删除。两者分工明确：**倒排表管正向的「分区存储与局部扫描」，直接映射管反向的「按 id 定位」**。

## 机制是什么

### 倒排：把全库切成 nlist 个桶，查询只扫被探中的桶

普通 `IndexFlat` 把全部向量放在一个连续数组里，查询要和每一条都比一遍。`IndexIVF` 先训练一个粗量化器（通常是 k-means 得到的 `nlist` 个中心），入库时用 `quantizer->assign` 给每条向量算一个最近中心号 `list_no`，把向量（或其压缩码）存进对应编号的桶；查询时先用 `quantizer->search` 找出查询向量最近的 `nprobe` 个中心，只对这几个桶做扫描。桶数 `nlist` 与探桶数 `nprobe` 把「扫多少条」这件事变成了可调旋钮：`nprobe = 1` 时只扫一个桶，`nprobe = nlist` 时退化成全扫描。

### 倒排表是可替换的后端，默认实现是数组分段

`InvertedLists` 是一个抽象基类，只规定了两个字段 `nlist`（桶数）与 `code_size`（每条码的字节数），以及 `list_size`、`get_codes`、`get_ids`、`add_entry` 这一组纯虚读写接口。默认的 `ArrayInvertedLists` 用两个 `std::vector` 数组来实现：`codes` 与 `ids`，每个都是长度 `nlist` 的向量，第 `i` 项装第 `i` 个桶的内容。也就是说，**桶与桶之间不是在一个大数组里用偏移切开的，而是每个桶各自持有一段连续内存**；桶内追加就是在这段内存尾部 `resize` 再 `memcpy`，返回的起始下标就是这条记录的 `offset`。

### 直接映射：一张 id 到 LO 的反向表

倒排表回答「第 i 个桶里有哪些 id」，但不知道「id 88123 在第几个桶的第几格」。`DirectMap` 用三种模式补这个缺口：`NoMap`（默认，零内存，什么也不记）、`Array`（id 连续从 0 增长时，直接用一个数组按 id 下标查）、`Hashtable`（任意 id 时用哈希表查）。表里的值是一个 `uint64_t` 的 LO：`lo_build(list_id, offset)` 把列表号放在高 32 位、偏移放在低 32 位，`lo_listno` 与 `lo_offset` 分别把两段取出来。所以一次按 id 重构是两级跳转：先在直接映射里把 id 翻成 LO，再从 LO 拆出列表号和偏移去倒排表里取码。

### 为什么直接映射默认关闭

维护这张表要付两份代价：内存上，`Array` 模式要给每条向量存一个 64 位 LO，`Hashtable` 模式还要额外维护键；写入上，每 `add` 一条都要同步更新映射。对只需查询、不重构、不按 id 删除的场景，这笔开销纯属浪费。所以 faiss 让默认 `NoMap`，把选择权交给使用者。代价是：**默认状态下 `reconstruct` 与按 id 的 `remove_ids` 都不可用或要走笨路径**。

<figure class="wiki-viz" data-viz="faiss-ivf-invlist-segments" data-kind="array-segments" data-title="ArrayInvertedLists 按列表分段：每个桶各自持有 ids 与 codes 一段连续内存"></figure>

## 数据结构长什么样

### `InvertedLists` 抽象基类的最小契约

```cpp
struct InvertedLists {
    size_t nlist;     // 桶的数量
    size_t code_size; // 每条码的字节数

    virtual size_t list_size(size_t list_no) const = 0;
    virtual const uint8_t* get_codes(size_t list_no) const = 0;
    virtual const idx_t* get_ids(size_t list_no) const = 0;
    virtual size_t add_entry(
        size_t list_no, size_t n_entry, const idx_t* ids, const uint8_t* code);
};
```

只读三件套 `list_size` / `get_codes` / `get_ids` 是纯虚，每个后端必须自己实现；写入口 `add_entry` 有默认实现（内部循环调单条版本）。抽象基类存在的意义是**让 IVF 的扫描循环不依赖具体存储**：`IndexIVF::search_preassigned` 只通过 `get_codes` / `get_ids` 取数据，至于这些字节是在内存数组里、在 mmap 文件里还是按块压缩的，扫描代码一概不问。

### `ArrayInvertedLists` 的双数组分段

```cpp
struct ArrayInvertedLists : InvertedLists {
    std::vector<MaybeOwnedVector<uint8_t>> codes; // 二进制码，长度 nlist
    std::vector<MaybeOwnedVector<idx_t>> ids;     // 外部 id，长度 nlist
};
```

`codes[list_no]` 与 `ids[list_no]` 一一对应：同一桶里第 `offset` 条的 id 在 `ids[list_no][offset]`，它的码在 `codes[list_no]` 的第 `offset * code_size` 字节起。`add_entries` 先取 `o = ids[list_no].size()` 作为起始偏移，把 `ids` 和 `codes` 各自 `resize` 追加，再 `memcpy` 进去，最后 `return o`——这个返回值就是新记录在该桶内的偏移，正是直接映射要存的东西。`MaybeOwnedVector` 而非裸 `vector` 是为了支持 mmap：序列化读入时可以让它指向映射页而不是复制。这个细节让倒排表的存储后端可以透明切换——代码里看到的是一段连续字节，至于它来自堆内存还是磁盘映射页，调用方一概不问。代价是 `MaybeOwnedVector` 在析构时要判断自己是否拥有底层内存，拥有才释放，映射页则交给外部生命周期管理。对 CRUD 路径没有影响，但它解释了为什么 `resize` 在映射视图上可能不可用——那类后端会自己实现一套写入接口。

### LO 的位布局：一个整数装下两级坐标

```cpp
inline uint64_t lo_build(uint64_t list_id, uint64_t offset) {
    return list_id << 32 | offset;
}
inline uint64_t lo_listno(uint64_t lo) { return lo >> 32; }
inline uint64_t lo_offset(uint64_t lo) { return lo & 0xffffffff; }
```

列表号与偏移各占 32 位，所以单个桶最多容纳 `2^32 - 1` 条记录、`nlist` 最大也是 `2^32 - 1`。这三个内联函数是整个直接映射的编解码核心：写入时用 `lo_build` 打包，读取时用 `lo_listno` / `lo_offset` 拆包。`Array` 模式里 id 为 0 到 `ntotal-1` 的连续整数，`array[id]` 直接存 LO；`Hashtable` 模式里 `hashtable[id]` 存 LO；`NoMap` 模式两个容器都空。

### `DirectMap` 的三种模式

| 模式 | 存储 | 适用 id | 按 id 取 LO | 额外内存 |
|---|---|---|---|---|
| `NoMap` | 无 | 任意（但不支持反查） | 抛异常 | 零 |
| `Array` | `std::vector<idx_t> array` | 连续 0..ntotal-1 | `array[id]` | 每条 8 字节 |
| `Hashtable` | `unordered_map<idx_t,idx_t>` | 任意离散 id | `hashtable.find(id)` | 哈希开销 |

`make_direct_map(true)` 选的是 `Array` 模式——所以它对 `add_with_ids` 传进来的离散 id 会失败：`check_can_add` 里 `if (type == Array && ids) FAISS_THROW_MSG("cannot have array direct map and add with ids")`。要用任意 id，必须显式 `set_direct_map_type(DirectMap::Hashtable)`。这条限制解释了开头场景里「补上 make_direct_map 后旧数据仍不能重构」：建表时按当时 `ntotal` 初始化，旧记录没有登记映射。

### `ScopedIds` 与 `ScopedCodes`：读倒排的 RAII 视图

倒排后端返回的 `get_ids` / `get_codes` 指针在某些实现（如 OnDisk）里需要显式释放。`ScopedIds` 和 `ScopedCodes` 是栈上的 RAII 包装：构造时调 `get_ids` / `get_codes`，析构时调 `release_ids` / `release_codes`。扫描循环里直接用 `ScopedIds idsi(invlists, i)` 拿到第 i 个桶的 id 视图，不必关心后端是否需要释放。这也是直接映射删除路径里逐桶扫 id 时用的工具。

<figure class="wiki-viz" data-viz="faiss-ivf-directmap-relate" data-kind="graph-relate" data-title="直接映射把 id 两级跳转到倒排条目：id → LO → (list_no, offset) → 码"></figure>

## 怎么实现的

### 入库：从分配到落桶的每一步

`IndexIVF::add` 只有一行 `add_with_ids(n, x, nullptr)`。`add_with_ids` 先查 `quantizer` 非空，再调 `quantizer->assign(n, x, coarse_idx)` 算出每条向量的列表号，然后进 `add_core`。`add_core` 开头三道守卫：`coarse_idx` 非空、`is_trained` 为真、`direct_map.check_can_add(xids)`。之后按 `bs = 65536` 分块处理以控制临时内存，对每块调 `encode_vectors` 把向量编成码，再逐条执行 `invlists->add_entry(list_no, id, code)` 拿到偏移，并用 `DirectMapAdd` 把这个 `(id → LO)` 登记进映射。`ntotal` 在末尾统一累加 `n`。

### 写入映射：`DirectMapAdd` 的线程安全封装

直接暴露 `DirectMap::add_single_id` 在多线程入库时会有竞争，所以 `add_core` 用的是 `DirectMapAdd`：它在构造时记下映射、条数与 id 数组，内部开一段 `all_ofs` 缓冲，`add(i, list_no, offset)` 把每条的偏移暂存，析构时才一次性写回映射。这样每个 OpenMP 线程操作自己的缓冲，最后合并，避免了对 `array` / `hashtable` 的并发写。`NoMap` 模式下 `add_single_id` 直接 `return`，一分钱开销不花——这是默认关闭映射仍能高速入库的原因。

### 按 id 重构：两级跳转加越界检查

`IndexIVF::reconstruct(key, recons)` 第一步是 `direct_map.get(key)`。在 `Array` 模式下它检查 `key >= 0 && key < array.size()` 再取 `array[key]`，并保证取出的 LO 非负（`-1` 表示该 id 没有对应条目）；在 `Hashtable` 模式下走 `hashtable.find`，找不到就抛「key not found」；在 `NoMap` 模式下直接抛「direct map not initialized」——这就是开头那条异常的来源。拿到 LO 后用 `lo_listno` / `lo_offset` 拆出列表号与偏移，再校验 `list_no < nlist` 和 `offset < invlists->list_size(list_no)`，最后调 `reconstruct_from_offset(list_no, offset, recons)` 从桶里取码解码。

### 批量重构：`reconstruct_n` 走反向全表扫描

`reconstruct_n(i0, ni, recons)` 不依赖直接映射：它从 `list_no = 0` 遍历到 `nlist`，每个桶用 `ScopedIds` 拿到 id 数组，逐个检查 `id` 是否落在 `[i0, i0+ni)` 区间内，命中才调 `reconstruct_from_offset`。这是 O(全库条目) 的代价，但好处是无需建表——**批量取回走扫描，单条取回走映射**，这是两条不同的路径。

### 删除：`NoMap` 的逐桶交换压缩

`IndexIVF::remove_ids` 把活转给 `direct_map.remove_ids(sel, invlists)`，再从 `ntotal` 减去删除数。`NoMap` 模式下它对每个桶开一个 OpenMP 任务，用 `ScopedIds` 拿到 id 数组，走一个交换-压缩循环：遇到 `sel.is_member(idsi[j])` 就把桶内最后一个元素的 id 和码搬到位置 j（`update_entry`），桶长 `l--`，不命中则 `j++`；循环结束后记录每桶删除数，串行调用 `invlists->resize` 把各桶收缩。代价是必须看过每个桶的每条 id。注意它特意把 `resize` 放在串行的第二轮——注释写明并行 resize 在 on-disk 后端上会因收缩而出问题。

### 删除：`Hashtable` 模式的定点删除

`Hashtable` 模式要求选择器必须是 `IDSelectorArray`（否则抛「remove with hashtable works only with IDSelectorArray」），因为它要拿到显式的 id 列表。对每个 id 在哈希表里 `find`，取 LO 拆出 `list_no` 与 `offset`，`erase` 表项；如果这个 offset 不是桶内最后一个，就把最后一个元素的 id 与码搬到该位置，并更新哈希表里那个被搬动元素的 LO（`hashtable[last_id] = lo_build(list_no, offset)`），最后 `resize` 桶。`Array` 模式不支持删除，会抛「remove not supported with this direct_map format」。

<figure class="wiki-viz" data-viz="faiss-ivf-directmap-remove-diff" data-kind="state-diff" data-title="直接映射关闭与开启时 remove_ids 的代价：逐桶全扫对比按 id 定点删除"></figure>

## 一次操作里数据怎么变

用一个小例子看清整条链路。设 `d = 8`、`nlist = 4`、`code_size = 1`（每条向量压成 1 字节），先 `train` 出 4 个中心，再依次 `add` 三条向量，分配的列表号分别是 1、1、2。

| 步 | 动作 | `ids[1]` | `codes[1]` | `ids[2]` | 直接映射（`Array`） |
|---|---|---|---|---|---|
| 0 | 构造，`NoMap` | [] | [] | [] | 空 |
| 1 | `add` x0 → 桶 1 | [100] | [0x3a] | [] | 空（不记录） |
| 2 | `add` x1 → 桶 1 | [100, 101] | [0x3a, 0x7c] | [] | 空 |
| 3 | `add` x2 → 桶 2 | [100, 101] | [0x3a, 0x7c] | [102] | 空 |
| 4 | `make_direct_map(true)` | 不变 | 不变 | 不变 | `array[0]=LO(1,0)`, `array[1]=LO(1,1)`, `array[2]=LO(2,0)` |
| 5 | `reconstruct(1)` | 不变 | 不变 | 不变 | `array[1] → (1,1) → codes[1][1]` |
| 6 | `remove_ids({101})` | [100, 0x7c搬来的码] | [0x3a] | [102] | `array[1]` 仍指向已变动的偏移 |

第 4 步值得细看：`make_direct_map(true)` 是按当时的 `ntotal` 把已有倒排条目逐桶重建映射——`set_type` 会遍历每个桶的每个 offset，把 `ids[list_no][ofs]` 作为键、`lo_build(list_no, ofs)` 作为值写进 `array`。注意 `Array` 模式假设 id 就是 `[0, ntotal)` 的下标，所以上表里的 id 100/101/102 在 `Array` 模式下其实不成立——真实场景里要么用连续 id，要么改用 `Hashtable`。这里用离散 id 是为了让两级跳转看得清楚。

第 6 步暴露一个易被忽略的事实：`NoMap` 的交换压缩会把桶内最后一个元素搬到被删位置，这会改变该元素的 offset。若此时开着 `Array` 映射且 id 连续，搬动后的 `array[last_id]` **不会自动更新**——因为 `Array` 模式的 `remove_ids` 分支根本不处理映射，它直接抛异常。因此「开直接映射 + 按 id 删除」这个组合只有 `Hashtable` 模式能正确工作，它会在搬动时同步改写 `hashtable[last_id]`。

### 三个容易混淆的“第几条”

倒排体系里同时存在三种编号：外部 id（`add_with_ids` 传入或自动生成的 `ntotal + i`）、列表号 `list_no`（粗量化器分配，范围 `[0, nlist)`）、桶内偏移 `offset`（`add_entries` 返回的起始下标）。直接映射存的是后两者的打包值 LO，键是第一者。`reconstruct(88123)` 里的 88123 是外部 id；`reconstruct_from_offset(list_no, offset)` 里的两个数是后两者。把外部 id 当成桶内偏移，是新手最常犯的错位。

### 顺序对不对：先建映射再 add，还是反过来

两种顺序都能工作，但成本不同。先 `set_direct_map_type(Hashtable)` 再 `add_with_ids`：每条入库时 `add_single_id` 同步登记映射，一次遍历完成。先 `add` 再 `make_direct_map(true)`：`set_type` 要事后全表扫描重建映射，多一遍 O(ntotal) 的代价；而且若当初用离散 id 却选了 `Array` 模式，这一步会因为 id 与下标不符而埋下隐患。批量入库场景应当一开始就选对模式。

## 关键取舍

### 取舍一：默认 `NoMap`，把反向能力做成可选

faiss 的核心场景是「建库、批量查询」，绝大多数用户不需要按 id 取回单条。默认 `NoMap` 让这部分用户零内存、零写入开销。代价是 `reconstruct` 默认不可用、按 id 删除要走全表扫。这与 faiss 一贯的「把权衡交给调用方」一致——想要能力就显式打开，而不是默认替你买单。

### 取舍二：`Array` 与 `Hashtable` 两种模式的分工

`Array` 用连续下标换最快的 O(1) 查找，代价是只支持从 0 开始的连续 id，且不支持删除；`Hashtable` 支持任意离散 id 和定点删除，代价是哈希表内存与哈希计算。`make_direct_map(true)` 图省事选 `Array`，要任意 id 就得手动切 `Hashtable`。这个分工把「id 是否连续」「要不要删除」两个问题暴露给了使用者。

### 取舍三：倒排后端可替换，但直接映射与后端耦合

`InvertedLists` 是抽象基类，可以换成 on-disk、分块等后端，扫描循环不受影响。但直接映射的删除路径会 `dynamic_cast<BlockInvertedLists*>`：块存储后端在 `NoMap` 下走自己的 `remove_ids`，在 `Hashtable` 下直接抛「remove with hashtable is not supported with BlockInvertedLists」。也就是说「存储可换」这个承诺在删除这条路上并不完整。

### 取舍四：删除用交换压缩，而不是保持顺序

桶内删除不保留原有次序：把末尾元素搬到空位，再收缩数组。这让删除成为 O(被删数) 的操作（有映射时）或 O(全桶) 的操作（无映射时），代价是桶内 id 顺序被打乱。对最近邻搜索而言顺序本就无所谓，所以这是笔划算的交易；但它直接导致「搬动后必须更新映射」的额外复杂度。

## 边界与常见误解

**误解一：以为建完索引就能 `reconstruct`。** 默认 `NoMap` 下 `direct_map.get` 直接抛「direct map not initialized」。必须先 `make_direct_map(true)` 或 `set_direct_map_type(Hashtable)`。

**误解二：以为 `make_direct_map(true)` 之后旧数据也能重构。** 它按当时的 `ntotal` 重建映射，之后新增的条目会通过 `DirectMapAdd` 自动登记；但如果你在 `NoMap` 期间灌的数据 id 不是连续的，`Array` 模式下这些条目的映射本身就是错的。

**误解三：以为 `make_direct_map(true)` 支持任意 id。** 它选的是 `Array` 模式，`check_can_add` 明确拒绝 `add_with_ids` 传 id。要用离散 id 得显式切到 `Hashtable`。

**误解四：以为开着直接映射就能按 id 删除。** `Array` 模式的 `remove_ids` 直接抛异常，只有 `Hashtable` 模式支持，而且要求选择器是 `IDSelectorArray`。

**误解五：以为倒排表是一个大数组里用偏移切段。** 默认的 `ArrayInvertedLists` 是 `nlist` 个独立 `vector`，每个桶一段连续内存；偏移是桶内下标，不是全局下标。换用 `OnDiskInvertedLists` 等后端时布局又完全不同。

**误解六：以为 `nprobe` 越大越好。** `nprobe` 增大意味着扫描更多桶，召回率上升但延迟线性增长；`nprobe = nlist` 时退化为全扫描，等于放弃倒排的意义。查询侧还有个 `max_codes` 预算，它限制单次搜索最多看多少个码，与 `nprobe` 共同决定延迟。

**误解七：以为直接映射只影响查询。** 它的主要用途反而是删除与重构：`search` 路径根本不读 `direct_map`，只要 `nprobe` 合适，开不开映射对查询延迟几乎没影响。认为「开了映射查询更快」是把两级寻址的方向记反了——它是从 id 反查位置，不是从查询向量找近邻。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/invlists/InvertedLists.h` | `InvertedLists` | 倒排后端抽象基类，`nlist` / `code_size` 与读写纯虚接口 |
| `faiss/invlists/InvertedLists.h` | `ArrayInvertedLists` | 默认实现：`codes` / `ids` 各 `nlist` 段 |
| `faiss/invlists/InvertedLists.cpp` | `add_entries` | 桶尾追加，返回新记录的桶内偏移 |
| `faiss/invlists/InvertedLists.h` | `ScopedIds` | 读倒排 id 的 RAII 视图 |
| `faiss/invlists/DirectMap.h` | `lo_build` / `lo_listno` / `lo_offset` | LO 的打包与拆包 |
| `faiss/invlists/DirectMap.cpp` | `get` | 按 id 取 LO，三种模式各自的分支 |
| `faiss/invlists/DirectMap.cpp` | `remove_ids` | `NoMap` 逐桶交换压缩与 `Hashtable` 定点删除 |
| `faiss/IndexIVF.cpp` | `add_core` | 分配、编码、入桶、登记映射的完整入库路径 |
| `faiss/IndexIVF.cpp` | `reconstruct` / `reconstruct_n` | 单条按映射两级跳转、批量按全表扫描 |
| `faiss/IndexIVF.cpp` | `make_direct_map` | 选择 `Array` 或 `NoMap` 模式 |
| `faiss/IndexIVF.h` | `IndexIVF` | `invlists` 与 `direct_map` 两个成员的所有者 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexIVF`、`InvertedLists`、`DirectMap` 的源码出处，本页所有符号均来自此。
- [faiss C++ API: faiss::IndexIVF](https://faiss.ai/cpp_api/struct/structfaiss_1_1IndexIVF.html)：`make_direct_map`、`reconstruct`、直接映射模式的完整接口说明。
- [faiss wiki: Indexes](https://github.com/facebookresearch/faiss/wiki/Indexing-faiss-vector)：倒排列表与探桶参数 `nprobe` 的使用场景说明。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的向量索引同样面对「按内容分区、按 id 反查」这对正反问题，五条工程启示：

1. **正向结构未必能回答反向问题。** 倒排表擅长按中心分桶扫描，却答不出「某 id 在哪」。给 agent 设计索引时，要显式问一句「反向查询有没有路径」，别假设一种索引能包办所有访问模式。

2. **可选能力要有默认开关与明确报错。** `DirectMap` 默认关闭、未开时抛清晰异常，比悄悄走慢路径或返回错误结果好。agent 写库时也该让「未启用」的能力显式失败，而不是静默降级。

3. **一个整数装两级坐标是一种紧凑编码。** LO 把 `(list_no, offset)` 压进 64 位，查找一次到位。这种「把复合键编成一个机器字」的手法在需要高频反查时值得借鉴，但要写清位宽边界。

4. **搬动式删除要同步所有指向被搬元素的索引。** `Hashtable` 模式在交换压缩后更新 `hashtable[last_id]`，而 `Array` 模式干脆拒绝删除。凡是「删除后重排」的结构，都要把「谁来更新反向指针」列成清单，否则迟早出现悬空映射。

5. **存储抽象的完整承诺要分清边界。** `InvertedLists` 声称可换后端，但删除路径对 `BlockInvertedLists` 有特判和拒绝。给 agent 写插件式架构时，要标清哪些操作对所有后端成立、哪些只在默认后端成立，避免抽象泄漏。
