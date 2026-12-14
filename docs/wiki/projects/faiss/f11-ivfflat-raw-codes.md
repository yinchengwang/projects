---
project: faiss
feature: ivfflat-raw-codes
title: IVFFlat 倒排存原向量：列表内精确比较与最高内存占用
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexIVFFlat.cpp
    symbols: [IndexIVFFlat, add_core, encode_vectors, decode_vectors, reconstruct_from_offset, get_InvertedListScanner, by_residual, code_size]
  - path: faiss/IndexIVFFlat.h
    symbols: [IndexIVFFlat, IVFFlatScanner, distance_to_code, scan_codes, IndexIVFFlatDedup]
  - path: faiss/utils/simd_impl/IVFFlatScanner-inl.h
    symbols: [IVFFlatScanner, distance_to_code, scan_codes]
  - path: faiss/invlists/InvertedLists.h
    symbols: [InvertedLists, ScopedCodes, ScopedIds, get_codes, get_ids, list_size]
  - path: faiss/invlists/InvertedLists.cpp
    symbols: [ArrayInvertedLists, add_entries, codes, ids]
  - path: faiss/impl/expanded_scanners.h
    symbols: [run_scan_codes1, scan_cnt, ResultHandler]
  - path: faiss/IndexIVF.cpp
    symbols: [search_preassigned, scan_one_list, cur_nprobe]
---

# IVFFlat 倒排存原向量：列表内精确比较与最高内存占用

## 先讲个场景

你用工厂字符串 `IVF4096,Flat` 建了一个索引，`d = 128`，库里灌了三百万条向量。你发现两件反直觉的事。第一，`search` 返回的近邻和 `IndexFlat` 全扫描的结果**几乎一模一样**——只差在少数被粗量化器分到别的桶里的边界向量上。第二，这个索引的内存占用和 `IndexFlat` 几乎相同，`d * 4` 字节一条都没省；换成 `IVF4096,PQ16` 时内存能降到原来的十六分之一。

于是有三个问题：既然内存没省，`IVF4096,Flat` 到底换来了什么？为什么列表内的比较是「精确」的，而 PQ 版本是近似的？以及，为什么 `add_core` 里有一行 `FAISS_THROW_IF_MSG(by_residual, "by_residual not supported for this index")`——残差不是 IVF 的标配吗？

答案都指向同一件事：`IndexIVFFlat` 是 IVF 家族里唯一**不压缩向量**的成员。它把倒排列表当成「按中心分好组的原始向量表」，查询时只扫 `nprobe` 个列表，但在列表内部逐条拿完整浮点向量算真实距离。这一页沿真实的 `add_core` / `encode_vectors` / `distance_to_code` 路径，把「存原向量、列表内精确比较、内存最贵」这三件事串起来。

## 一句话职责

`IndexIVFFlat` 在 IVF 的粗分桶骨架上，把每个倒排条目的 `code_size` 设成 `sizeof(float) * d`，直接存原始向量（`by_residual = false`）；入库时按粗分配号把原向量 memcpy 进列表，查询时 `IVFFlatScanner` 在探查列表内逐条调 `distance_to_code` 算精确距离并维护堆。它用内存换精度：桶内零量化误差，代价是每向量 `4d` 字节——IVF 家族里最高。

## 机制是什么

### 倒排列表只是「分组」，不是「压缩」

IVF 的核心动作有两步：粗量化器把向量分到 `nlist` 个桶，查询时只探 `nprobe` 个桶。这一步天然就是召回/速度的权衡，与桶里存什么无关。`IndexIVFFlat` 在第二步之后**不做任何事**：桶里每条还是 `d` 个 float，和 `IndexFlat` 的 `codes` 数组内容完全一样，只是被拆成了 `nlist` 段并按桶号归组。

这解释了开头第一个问题：换来的不是内存，是**扫描量**。全扫描要算 `ntotal * d` 次乘加，IVFFlat 只算 `nprobe / nlist` 比例的那部分——代价是落在未探查桶里的真近邻会被漏掉。

### 桶内精确比较的含义

`IVFFlatScanner` 的构造函数把 `code_size` 设成 `vd.d * sizeof(float)`，把 `keep_max` 设成 `vd.is_similarity`。它的 `distance_to_code` 把 `const uint8_t* code` 直接 cast 成 `const float* yj` 再调 `vd(xi, yj)`——`xi` 是查询向量，`vd` 是按度量类型分派的 `VectorDistance`。没有查表、没有解码、没有近似：**每条候选算的是查询向量与该原向量的真实距离**。这就是「列表内精确比较」的全部含义，也是它召回只受粗分桶影响的原因。

### 为什么残差在这里被拒绝

残差编码的前提是「桶里有可学的细码本」：先减去粗中心，再对残差做 PQ 或 SQ 编码。`IndexIVFFlat` 没有细码本——桶里就是原向量本身——所以 `by_residual` 对它无意义。构造函数把 `by_residual = false` 写死，`add_core` 与 `encode_vectors` 各有一道 `FAISS_THROW_IF_MSG(by_residual, ...)` 守卫：谁把它改成 `true`，就在入库时立刻报错，而不是悄悄算出一个错误结果。

### 与 `IVFPQ` / `IVFSQ` 的三方对照

| 索引 | 桶内每条内容 | `code_size` | 桶内比较 | 内存/向量 |
|---|---|---|---|---|
| `IndexIVFFlat` | 完整 `d` 个 float | `sizeof(float) * d` | 真实距离（`distance_to_code`） | `4d` 字节 + `id` |
| `IndexIVFPQ` | `M` 个字节码 | `ceil(nbits*M/8)` | ADC 查表近似距离 | `M` 字节 + `id` |
| `IndexIVFScalarQuantizer` | 逐维量化码 | 按 qtype | 查表/解码近似距离 | 约 `d` 字节 + `id` |

三种索引共用同一套粗分桶与 `search_preassigned` 扫描框架，差别只在 `get_InvertedListScanner` 造出哪种 scanner、以及桶里每条码多长。`IVFFlat` 位于「不压缩」这一端：召回最高、内存最贵。

### `IndexIVFFlatDedup`：同族里的去重变体

`IndexIVFFlatDedup` 继承 `IndexIVFFlat`，在 `add_with_ids` 里对每个桶做 `memcmp` 查重：字节完全相同的向量只存一份，用 `instances`（`unordered_multimap<idx_t, idx_t>`）记录「同一条原向量对应的多个 id」。它的 `search_preassigned` 在拿到 `k` 个结果后把重复 id 展开回填，`ntotal` 只累加真正新增的条数。它仍然是「存原向量」，只是把完全相同的原向量合并——精度不变，内存再省一截，代价是入库时每段桶内线性 `memcmp`。

<figure class="wiki-viz" data-viz="faiss-ivfflat-entry-layout" data-kind="struct-layout" data-title="倒排条目里原始向量平铺存储：一条完整浮点向量加一个编号，没有码本字段"></figure>

## 数据结构长什么样

### `IndexIVFFlat` 的构造与字段

```cpp
IndexIVFFlat::IndexIVFFlat(
        Index* quantizer_in, size_t d_in, size_t nlist_in,
        MetricType metric, bool own_invlists_in)
        : IndexIVF(quantizer_in, d_in, nlist_in,
                   sizeof(float) * d_in, metric, own_invlists_in) {
    code_size = sizeof(float) * d;
    by_residual = false;
}
```

构造时把 `code_size` 作为 `IndexIVF` 的参数传进去（基类据此创建 `invlists`），随后又写一遍 `code_size = sizeof(float) * d`——两处值一致。`by_residual` 显式写 `false`，覆盖 `IndexIVF.h` 里的默认值 `true`。默认构造函数 `IndexIVFFlat()` 同样把 `by_residual` 置 `false`（供反序列化先造空对象再填字段）。

| 字段 | 值 | 谁写 | 作用 |
|---|---|---|---|
| `code_size` | `sizeof(float) * d` | 构造函数 | 每条倒排码的字节数，决定 `invlists` 的步长 |
| `by_residual` | `false` | 构造函数 | 禁止残差路径；入库/编码入口各有一道守卫 |
| `invlists` | 指向 `InvertedLists` | 基类 | 桶后端，默认 `ArrayInvertedLists` |
| `direct_map` | 基类成员 | 基类 | `id -> (list_no, offset)` 反向定位 |
| `quantizer` | 基类成员 | 构造传入 | 粗量化器，装 `nlist` 个中心 |

### 结构体字段的完整版图

```cpp
struct IndexIVFFlat : IndexIVF {
    // 继承 Index：d、ntotal、is_trained、metric_type、metric_arg
    // 继承 Level1Quantizer：quantizer、nlist、cp、clustering_index
    // 继承 IndexIVF：invlists、direct_map、code_size、by_residual、max_codes
    InvertedListScanner* get_InvertedListScanner(...) const override;
};
```

把三层合起来看，一个 `IndexIVFFlat` 对象里其实同时活着三套参数：`Index` 那套描述「有多少向量、训没训好、用什么度量」，`Level1Quantizer` 那套描述「粗量化器是谁、切成几个桶、聚类怎么跑」，`IndexIVF` 那套描述「桶后端在哪、反向映射开没开、每条码多长、能不能用残差」。IVFFlat 自己的贡献非常薄——只负责把 `code_size` 定成 `sizeof(float) * d`、把 `by_residual` 关掉、再造出正确的 scanner。这也解释了为什么它的 `.cpp` 只有四百多行：**它没有自己的量化逻辑，所有算法都落在 IVF 基类和桶后端**。

值得注意的是 `code_size` 在继承链里被写了两次：`IndexIVF` 构造函数拿它当参数去创建 `invlists`（决定桶内每条码的步长），IVFFlat 的函数体里再赋值一次。两次值一致，所以桶后端和索引自己看到的步长相同。反序列化路径先调默认构造 `IndexIVFFlat()`（同样置 `by_residual = false`），再从文件读回 `d` 与 `code_size`——若文件里这两个值和桶后端不一致，加载代码会在读到倒排表时按文件的 `code_size` 解释字节，这里没有任何一致性校验。

### 桶内存储：`ids` 与 `codes` 两个平行数组

`ArrayInvertedLists` 为每个桶维护两个 `std::vector`：

```cpp
std::vector<std::vector<idx_t>> ids;        // ids[list_no][j] 是第 j 条的外部 id
std::vector<std::vector<uint8_t>> codes;    // codes[list_no] 长度 = list_size * code_size
```

`add_entries` 先在 `ids[list_no]` 尾部追加 `n_entry` 个 id，再把 `codes[list_no]` resize 到 `(o + n_entry) * code_size`，最后 `memcpy` 拷入码。对 IVFFlat，`code` 参数就是原向量浮点数组的 `const uint8_t*` 视图，拷贝长度 `code_size * n_entry = 4d * n_entry`——**一次纯内存复制，没有任何算术**。

`InvertedLists` 基类提供 `ScopedCodes` 与 `ScopedIds` 两个 RAII 视图：构造时调 `get_codes(list_no)` / `get_ids(list_no)` 拿指针，析构时调 `release_codes` / `release_ids`。这样 mmap 后端的页可以在视图生命周期内保持映射，离开作用域就释放。IVFFlat 的 scanner 在 `scan_one_list` 里拿到的 `scodes.get()` 就是这段缓冲。

### `IVFFlatScanner`：把桶内每条码当一个 float 数组

```cpp
template <typename VectorDistance>
struct IVFFlatScanner : InvertedListScanner {
    VectorDistance vd;
    const float* xi = nullptr;
    void set_query(const float* query) override { this->xi = query; }
    void set_list(idx_t list_no_in, float /*coarse_dis*/) override {
        list_no = list_no_in;
    }
    float distance_to_code(const uint8_t* code) const final;
    size_t scan_codes(size_t list_size, const uint8_t* codes,
                      const idx_t* ids, ResultHandler& handler) const override;
};
```

三点值得记：其一，`set_list` **忽略 `coarse_dis` 参数**——IVFFlat 不用粗距离修正桶内距离（PQ 的某些模式会用粗距离参与排序），它只信桶内真实距离。其二，`distance_to_code` 是 `final`，因此能被内联——`expanded_scanners.h` 的注释明确说这对 SQ/Flat 这类「距离计算很小」的 scanner 很关键。其三，`scan_codes` 被 `DEFINE_IVFFLAT_SCANNER_METHODS` 宏按 11 种 `MetricType` 各生成一份特化，内部走 `run_scan_codes_fix_C<C>` 这条通用扫描循环。

### `scan_codes` 的热循环

`run_scan_codes1` 是通用扫描骨架（SQ 的四码批处理走 `run_scan_codes4`）：

```cpp
for (size_t j = 0; j < list_size; j++) {
    // （可选）IDSelector 过滤：不通过就 codes += code_size 直接跳过
    handler.stats.scan_cnt++;
    float dis = scanner.distance_to_code(codes);  // final，可内联
    if (C::cmp(threshold, dis)) {
        int64_t id = store_pairs ? lo_build(list_no, j) : ids[j];
        if (handler.add_result(dis, id)) {
            handler.stats.nheap_updates++;
            threshold = handler.threshold;
        }
    }
    codes += code_size;
}
```

`C` 是 `CMax`（L2，距离越小越好）或 `CMin`（内积，越大越好）。`threshold = handler.threshold` 在每次堆更新后刷新：比阈值远的候选只做一次距离计算就被丢弃，连堆都不进。`scan_cnt` 与 `nheap_updates` 两个统计字段让调用方能报告「扫了多少码、更新了多少次堆」，这也是 `IndexIVFStats` 的数据来源。

### `coarse_code_size` 与 `include_listnos`

`encode_vectors` 在 `include_listnos = false` 时直接 `memcpy(codes, x, code_size * n)`；为真时每条码前面多一段 `coarse_size = coarse_code_size()` 的桶号编码，`encode_listno(list_no, code)` 写桶号，`memcpy(code + coarse_size, xi, code_size)` 写原向量。`list_no < 0` 的条目整段 `memset` 成 0。这段前缀只在需要把桶号随码一起序列化/传输时才用，正常入库路径（`add_core` 直接调 `invlists->add_entry`）不经过它。

<figure class="wiki-viz" data-viz="faiss-ivfflat-space-scale" data-kind="space-scale" data-title="同一库规模下 IVFFlat 与编码型倒排的占用比例：每维四字节对每维不足一字节"></figure>

## 怎么实现的

### 第一步：入库走 `add_core`，纯分桶 + 纯拷贝

`IndexIVF::add` 先把分配号算好（`quantizer->assign` 或 `search`），再调 `add_core`。IVFFlat 的 `add_core` 开头四道守卫：`is_trained`、`coarse_idx` 非空、`!by_residual`、`invlists` 非空，随后 `direct_map.check_can_add(xids)`。接着用 `DirectMapAdd dm_adder` 包一层，在 OpenMP 并行区里按 `list_no % nt == rank` 把第 i 条分配给第 rank 个线程——**每个线程负责一组桶，桶内顺序不变**。

```cpp
idx_t list_no = coarse_idx[i];
if (list_no >= 0 && list_no % nt == rank) {
    idx_t id = xids ? xids[i] : ntotal + i;
    const float* xi = x + i * d;
    size_t offset = invlists->add_entry(
            list_no, id, (const uint8_t*)xi, inverted_list_context);
    dm_adder.add(i, list_no, offset);
    n_add++;
} else if (rank == 0 && list_no == -1) {
    dm_adder.add(i, -1, 0);
}
```

`add_entry` 返回的 `offset` 是该条在桶内的下标，`dm_adder.add` 把它连同 `list_no` 写进直接映射表。分配失败（`list_no == -1`）的向量不进任何桶，只由 rank 0 记一条映射，将来取回时得到空——**它占了 `ntotal`，却不占桶内空间**。循环结束 `ntotal += n`，注意加的是 `n` 而不是 `n_add`：失败分配的向量也计入总数。

### 第二步：查询在 `search_preassigned` 里只走探查列表

粗分配由 `IndexIVF::search` 完成：它算 `quantizer->search` 得到 `keys` 与 `coarse_dis`（各 `n * cur_nprobe` 个），`prefetch_lists` 预取桶，然后调 `search_preassigned`。后者把 `cur_nprobe` 钳到 `nlist`，校验 `cur_nprobe > 0`，按 `parallel_mode` 分四条路。无论哪条路，每个 `(query, probe)` 对最终都进 `scan_one_list`。

`scan_one_list` 先校验 `key < nlist`，再用 `invlists->is_empty(key, ...)` 跳过空桶；非空桶取 `list_size = invlists->list_size(key)`，受 `list_size_max`（来自 `max_codes` 剩余预算）截断；拿 `ScopedIds` 与 `ScopedCodes` 两个视图，调 `scanner->scan_codes(list_size, codes, ids, handler)`。未被探查的桶**连 `get_codes` 都不会调用**，这是「探查列表数直接决定扫描量」的物理含义。

### 第三步：`get_InvertedListScanner` 造出度量特化的 scanner

```cpp
InvertedListScanner* IndexIVFFlat::get_InvertedListScanner(
        bool store_pairs, const IDSelector* sel,
        const IVFSearchParameters*) const {
    return with_VectorDistance(
            d, metric_type, metric_arg, [&](auto vd) -> InvertedListScanner* {
                return new IVFFlatScanner<decltype(vd)>(vd, store_pairs, sel);
            });
}
```

`with_VectorDistance` 按 `metric_type` 与 `metric_arg` 把度量类型编成模板参数，lambda 拿到的 `vd` 是 `VectorDistance<MetricType, SIMDLevel>`。它同时决定三件事：`distance_to_code` 里算哪种距离、`keep_max` 取真还是假、`code_size` 乘多少（这里恒为 `d * sizeof(float)`）。注意第三个参数 `IVFSearchParameters*` 被丢弃——IVFFlat 没有按查询切换的旋钮，所有预算都在 IVF 基类那一层。

### 第四步：`distance_to_code` 特化把码当 float 读

`IVFFlatScanner-inl.h` 用宏 `DEFINE_IVFFLAT_SCANNER_METHODS(mt)` 为 L2、内积、L1、Linf、Lp、Canberra、BrayCurtis、JensenShannon、Jaccard、NaNEuclidean、GOWER 共 11 种度量生成 `distance_to_code` 与 `scan_codes`。特化体只有三行：

```cpp
const float* yj = (float*)code;
return vd(xi, yj);
```

以及 `return run_scan_codes_fix_C<C>(*this, list_size, codes, ids, handler);`。**没有解码步骤**—— casts 之后就是纯浮点读。这是它比 PQ scanner 快、但比 PQ 占内存的直接原因。

### 第五步：重构与解码都是 memcpy

`reconstruct_from_offset(list_no, offset, recons)` 用 `InvertedLists::ScopedCodes(invlists, list_no, offset)` 拿单条码，`memcpy(recons, ..., code_size)` 原样拷出。`decode_vectors` 逐条 `memcpy(xi, code, code_size)`；`encode_vectors` 在 `include_listnos = false` 时反向 `memcpy(codes, x, code_size * n)`；`sa_decode` 跳过前缀后拷出原向量。整族没有一处量化/反量化算术。

### 第六步：训练只有粗量化一段

`IndexIVFFlat` 重写了 `train_encoded` 与 `train_ex`，但没重写 `train_encoder`。`train_encoded` 要求 `codec` 非空，直接 `train_q1_encoded(...)` 后 `is_trained = true`——注释写明「没有可训练的残差编码器，因此避免语料级解码缓冲」。`train_ex` 对 `Float16` 走 `train_q1_ex` 原生 fp16 训练，其余类型转发 `IndexIVF::train_ex`。`train` 本身继承基类：跑 `train_q1` 学中心，`by_residual = false` 使基类跳过残差分支，直接进入空的 `train_encoder`，收尾置位。所以 IVFFlat 的训练日志里没有 `Training IVF residual`。

### 第七步：去重变体在桶内做字节比较

`IndexIVFFlatDedup::add_with_ids` 在每桶内用 `InvertedLists::ScopedCodes` 遍历已有条目，`memcmp(codes.get() + o * code_size, xi, code_size) == 0` 即视为重复，记进 `instances` 而不新增条目。它的 `train` 先在训练集上去重（用 `hash_bytes` 做 hash，再 `memcmp` 确认），把去重后的 `x2` 交给父类 `train`。`train_encoded` 与 fp16 训练被显式拒绝——注释说「字节级去重契约无法在编码数据上保持」。

<figure class="wiki-viz" data-viz="faiss-ivfflat-scan-trace" data-kind="trace-path" data-title="查询只扫最近列表并在列表内精确比较：未探查的列表完全不读"></figure>

## 一次操作里数据怎么变

拿 `IVF4,Flat`（`d = 4`、`nlist = 4`、`nprobe = 2`）入库 8 条向量看数据怎么变。四条粗中心把空间分成四块，假设分配结果是桶 0 收 3 条、桶 1 收 2 条、桶 2 收 3 条、桶 3 空。

| 步 | 动作 | 桶 0 条目 | 桶 1 条目 | 桶 2 条目 | `ntotal` |
|---|---|---|---|---|---|
| 0 | 构造完成 | 0 | 0 | 0 | 0 |
| 1 | `train` 学出 4 个中心 | 0 | 0 | 0 | 0 |
| 2 | `add(8, x)`：`assign` 出桶号 | 0 | 0 | 0 | 0 |
| 3 | `add_core` 按桶并行写入 | 3 | 2 | 3 | **8** |
| 4 | `search(1, q, 2)`，`nprobe = 2` | 读 3 条 | 读 2 条 | **不读** | 8 |

第 3 步每条写入的内容是 `id (8 字节) + 16 字节原向量`，桶 0 占 `3 * (8 + 16) = 72` 字节。换成 `IVF4,PQ2`（`nbits = 8`），每条只写 `id + 2 字节码`，同样三条只要 30 字节——**省的是这里**。粗中心表在两者里都存在且大小相同（4 条中心 × `4d` 字节），它不构成差异；`direct_map` 若开启也是两种索引共有的开销。所以内存对比可以干净地归结为「每条码段」这一项：`4d` 对 `M`，乘上 `ntotal` 就是整体差距。当 d=128、M=16 时，三百万条的码段是 1.5 GB 对 48 MB——这一个数字通常就决定了线上选型。

还有一点容易漏：IVFFlat 的 `add_entry` 不做任何算术，仅仅是 vector resize 加 memcpy；而 PQ 的入库要对每条向量跑 `compute_codes`（在残差上逐子空间找最近子中心）。所以 IVFFlat 的入库吞吐通常更高，查询时把成本付在搬更多字节上——**内存与入库时间换查询带宽**，这是它完整的代价画像。

### 一次查询的比较次数

`nprobe = 2` 探桶 0 与桶 1，共扫 5 条，算 5 次 `vd(xi, yj)`，每次读 4 个 float。若 `nprobe = 4`，扫 8 条、算 8 次——桶 2 的 3 条才进入比较；桶 3 空，`is_empty` 直接跳过，`scan_cnt` 不增。**扫描量由「被探查桶里的条目数之和」决定，不是 `nlist` 也不是 `ntotal`**。

### 堆的淘汰过程

`handler.threshold` 初值由 `heap_heapify` 置成最差候选（L2 是最大堆堆顶，内积是最小堆堆顶）。第 1 条进来先占满堆；第 2 条若更近就替换堆顶并下沉；之后每条先与 `threshold` 比一次，远的直接丢弃。`search_preassigned` 收尾 `reorder_result` 把堆按距离排序，`labels` / `distances` 才是最终 Top-k。IVFFlat 与 IVFPQ 在这一步完全共用代码——差别只在于喂进来的 `dis` 是真实距离还是 ADC 近似距离。

### 直接映射的写入时机

`dm_adder.add(i, list_no, offset)` 在每条写入后同步更新直接映射表。`list_no == -1` 的条目记成 `(-1, 0)`，将来 `reconstruct` 查到这个映射会返回空结果而不是越界读。若调用方没建直接映射（`direct_map` 是 `NoMap`），`check_can_add` 与 `add` 都变成空操作，桶里只存 id，重构要用 `(list_no, offset)` 而不是原 id。

## 关键取舍

### 取舍一：不压缩换桶内零误差

IVFFlat 的量化误差只有粗分桶带来的「漏检」——凡是被探查桶里的向量，距离都是精确的。PQ 版本即使探到了真近邻所在桶，ADC 查表仍有量化误差。用 `4d` 字节换这一点精度，在 `d` 小、库不大、内存充足时是划算的；`d = 768` 时每向量 3 KB，百万条就是 3 GB，通常要换编码型倒排。

### 取舍二：扫描快但内存带宽压力大

`distance_to_code` 每读一条候选就要从内存搬 `4d` 字节；PQ 只需 `M` 字节码加一张常驻的查找表。所以在 `nprobe` 相同的前提下，IVFFlat 的算术更精确但带宽更吃紧——对 SIMD 友好的 float 数组恰能抵消一部分，这也是 faiss 为它单独做 `IVFFlatScanner-inl.h` 内联特化的原因。

### 取舍三：`by_residual` 写死而非可配置

残差对 IVFFlat 无意义（没有细码本），faiss 选择「构造函数置 false + 两道显式拒绝」而不是让它成为可调参数。代价是用户在工厂字符串里写 `IVF...,Flat` 后若手动把 `by_residual` 改成 true，会在 `add_core` 收到明确异常——比静默算错好。

### 取舍四：去重变体用入库时间换内存

`IndexIVFFlatDedup` 在每条入库时对目标桶做线性 `memcmp`，把完全相同的向量合并。库里重复多时省内存明显；重复少时就是白白多扫一遍桶。`train` 也先去重，训练集很大且重复多时能省 k-means 开销。

## 边界与常见误解

**误解一：以为 `IVF4096,Flat` 是「不量化的 IVF，所以召回等于 1」。** 不对。粗分桶本身就会漏检：真近邻若落在未探查的桶里，无论桶内存得多精确都找不到。`nprobe = nlist` 时召回才回到 1，但那就退化成全扫描加分组开销。

**误解二：以为 `by_residual = false` 是能让用户切换的选项。** 对 `IndexIVFFlat` 它是硬约束：`add_core` 与 `encode_vectors` 都有 `FAISS_THROW_IF_MSG(by_residual, "by_residual not supported for this index")`，改成 true 会在入库期抛异常。

**误解三：以为 `code_size` 指外部 id 的字节数。** 不是。`code_size = sizeof(float) * d` 只算向量本体；`idx_t` 的 id 存在平行的 `ids` 数组里，由 `ArrayInvertedLists::add_entries` 单独维护，不计入 `code_size`。

**误解四：以为 `set_list` 用 `coarse_dis` 修正距离。** IVFFlat 的 `set_list` 显式忽略这个参数，桶内只信 `distance_to_code` 的结果。粗距离仅用于「选哪几个桶」，不参与桶内排序。

**误解五：以为 `list_no == -1` 的向量会被丢弃。** 它不进任何桶，但 `ntotal` 照加、直接映射记 `(-1, 0)`。查询结果里不会出现它，统计总数时却算在内。

**误解六：以为 `IVFFlatDedup` 的 `ntotal` 等于灌进去的向量数。** 它 `ntotal += n_add`（真正新增数），重复的不计。查 `ntotal` 会比重复样本的 `add` 调用总数小。

**误解七：以为 `reconstruct` 一定返回原向量。** 只有桶内条目能精确重构；未建直接映射时要用 `(list_no, offset)` 定位，`IndexIVFFlatDedup` 的 `reconstruct_from_offset` 直接抛「not implemented」。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexIVFFlat.cpp` | `IndexIVFFlat` | 构造函数把 `code_size` 设为 `4d`、`by_residual` 置 false |
| `faiss/IndexIVFFlat.cpp` | `add_core` | 按桶号并行分派，原向量 `add_entry` 写入，同步直接映射 |
| `faiss/IndexIVFFlat.cpp` | `encode_vectors` / `decode_vectors` | 带桶号前缀的编码与纯 memcpy 解码 |
| `faiss/IndexIVFFlat.cpp` | `reconstruct_from_offset` | 用 `ScopedCodes` 取单条码再 memcpy |
| `faiss/IndexIVFFlat.cpp` | `get_InvertedListScanner` | 按度量造度量特化的 `IVFFlatScanner` |
| `faiss/IndexIVFFlat.h` | `IVFFlatScanner` | `distance_to_code` / `scan_codes` 声明，`set_list` 忽略粗距离 |
| `faiss/utils/simd_impl/IVFFlatScanner-inl.h` | `distance_to_code` | 直接把码 cast 成 float 数组调 `vd(xi, yj)` |
| `faiss/invlists/InvertedLists.h` | `ScopedCodes` / `ScopedIds` | 桶内码与 id 的 RAII 视图 |
| `faiss/invlists/InvertedLists.cpp` | `ArrayInvertedLists` | `ids` / `codes` 两个平行数组与 `add_entries` 的 resize+memcpy |
| `faiss/impl/expanded_scanners.h` | `run_scan_codes1` | 逐条距离计算、阈值比较、堆更新与 `scan_cnt` 统计 |
| `faiss/IndexIVF.cpp` | `search_preassigned` / `scan_one_list` | 只扫探查列表，跳过空桶，受 `max_codes` 预算截断 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexIVFFlat`、`IVFFlatScanner`、`ArrayInvertedLists` 的源码出处，本页所有符号均来自此。
- [faiss C++ API: faiss::IndexIVFFlat](https://faiss.ai/cpp_api/struct/structfaiss_1_1IndexIVFFlat.html)：`IndexIVFFlat` 的成员与方法接口说明。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：IVFFlat 与 IVFPQ 在精度、内存与速度上的选型依据。
- [Product Quantization 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)：对照阅读「桶内存原向量」与「桶内存 PQ 码」的精度/内存差异。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的向量索引同样面对「分区后桶内存什么」的选择，五条工程启示：

1. **分区与存算是两个正交决策。** IVFFlat 把「按中心分组」与「桶内精确比较」分开：换 PQ 只改后者，不改粗分桶。给 agent 设计索引时，把路由和存储编码解耦，能让两处独立演进。

2. **内存占用要能算到字节。** `code_size = 4d` 与 PQ 的 `M` 之差是可精确预算的。让 agent 报告「每条多少字节、总共多少」，比只报压缩比更有用。

3. **热路径要能被内联。** `distance_to_code` 声明为 `final` 并按度量生成模板特化，让小距离计算不被虚调用吃掉。给 agent 写扫描循环时，值得把最内层做成可内联的具体类型。

4. **不成立的开关要显式拒绝。** `by_residual` 对 IVFFlat 无意义，两道守卫让误用立刻报错。配置系统里对「组合不成立」应当尽早抛错，而不是静默产出错误结果。

5. **统计是可观测性的最小单位。** `scan_cnt` 与 `nheap_updates` 让「探了几个桶、算了几次距离」可报告。agent 执行检索时应当把这类计数暴露出来，才能解释「为什么这次慢、为什么这条没召回」。
