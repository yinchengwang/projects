---
project: faiss
feature: fastscan-simd-layout
title: FastScan 快速扫描：4 位码块交错布局、量化查找表与 SIMD 并行累加
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexFastScan.h
    symbols: [IndexFastScan, init_fastscan, bbs, qbs, M2, ntotal2, codes, compute_codes, compute_float_LUT, make_knn_scanner, compute_quantized_LUT, get_block_stride, fast_scan_code_size]
  - path: faiss/IndexFastScan.cpp
    symbols: [add, pq4_pack_codes_range, remove_ids, merge_from, check_compatible_for_merge, init_fastscan, search, search_dispatch_implem, search_implem_12, search_implem_14, compute_quantized_LUT, estimators_from_tables_generic]
  - path: faiss/impl/fast_scan/fast_scan.cpp
    symbols: [pq4_pack_codes, pq4_pack_codes_range, CodePackerPQ4, make_fast_scan_knn_scanner, pack_1, unpack_1, block_size]
  - path: faiss/impl/fast_scan/fast_scan.h
    symbols: [pq4_pack_codes, CodePackerPQ4, FastScanCodeScanner, make_fast_scan_knn_scanner]
  - path: faiss/impl/fast_scan/dispatching.h
    symbols: [make_fast_scan_scanner_impl, ScannerMixIn, make_range_scanner_impl, make_partial_range_scanner_impl]
  - path: faiss/impl/fast_scan/kernels_simd256.h
    symbols: [kernel_accumulate_hacc_block, accumulate_hacc_simdlib, lookup_2_lanes, kSegmentSq]
  - path: faiss/impl/CodePacker.h
    symbols: [CodePacker, block_size, pack_1, unpack_1, nvec]
  - path: faiss/impl/CodePacker.cpp
    symbols: [CodePackerFlat, pack_all, unpack_all, block_size]
  - path: faiss/utils/quantize_lut.cpp
    symbols: [round_uint8_per_column]
---

# FastScan 快速扫描：4 位码块交错布局、量化查找表与 SIMD 并行累加

## 先讲个场景

PQ 的 ADC 搜索已经比暴力快很多：查询前先把查询到各子码本中心的距离算成一张表，扫库时每条码只做 M 次查表加法。但当库里有上亿条 8 字节 PQ 码时，这 M 次查表仍然是一条一条做的——每处理一条码，CPU 都要按它的 M 个字节分别索引距离表，访存零散、 lanes 空着。你希望一次装进一条向量寄存器就能同时算 32 条码的距离，把「逐条查表」变成「一批查表」。

FastScan 就是 faiss 给这件事的答案，但它有一个硬前提：只支持 **4 位**子量化器。8 位 PQ 的码本有 256 个中心，一张距离表装不进 SIMD 寄存器；4 位只有 16 个中心，表小到可以塞进寄存器反复复用。为了把 M 个 4 位子编号打包成 SIMD 友好的形态，FastScan 把码从「按条连续」改成「按块交错」：每 `bbs` 条（通常 32 或 64）的同一子量化器编号被抽出来挨个放，再每两条打包成一个字节。这样一次加载 32 字节，就拿到了 64 个子编号，正好铺满一条 SIMD 寄存器 lanes。

这一页讲清四件事：码为什么要重排成按块交错、重排后的内存布局长什么样、查找表怎么量化成 8 位再被 SIMD 查找指令消费、以及一次扫描怎么在向量寄存器里累加出多条距离。读完你会明白 FastScan 的吞吐提升来自「并行槽位 + 连续访存」，而代价是入库前的重排训练和 `nbits == 4` 的硬约束。

<figure class="wiki-viz" data-viz="faiss-fastscan-interleaved-blocks" data-kind="array-segments" data-title="码重排后按块交错的内存布局：从按条连续到按子量化器分块"></figure>

## 一句话职责

`IndexFastScan` 把 PQ/AQ 的 4 位码用 `pq4_pack_codes` 重排成每 `bbs` 条一块、按子量化器交错打包的布局，查询时把浮点距离表经 `compute_quantized_LUT` 量化成 8 位高低两张表，再由 `make_fast_scan_knn_scanner` 分派到 SIMD kernel 一次累加一整块码的距离，换来数倍扫描吞吐。

## 机制是什么

### 为什么必须 4 位：寄存器里的查找表

`IndexFastScan::init_fastscan` 开头两条断言就是门槛：`FAISS_THROW_IF_NOT(nbits_init == 4)` 和 `FAISS_THROW_IF_NOT(bbs_ % 32 == 0)`。4 位意味着每个子量化器 `ksub = 1 << nbits = 16` 个中心，距离表一行 16 项；`M2 = roundup(M_init, 2)` 把子量化器数补成偶数，好让两个 4 位编号合进一个字节。表小、子编号能半字节打包，这两件事一起让「一条寄存器装多码、查表累加」成为可能。8 位 PQ 不满足 `nbits == 4`，无法走这条路——这是实现约束，不是理论限制。

`code_size = (M_init * nbits_init + 7) / 8` 是逻辑码长（每子 4 位共 M×4 位向上取整到字节），但**这不是 FastScan 的实际存储布局**。实际布局由 `CodePackerPQ4` 决定，一块占 `block_size = ((nsq + 1) / 2) * bbs` 字节，其中 `nsq = M2`。`get_block_stride()` 断言 packer 的 `nvec == bbs` 后返回这个 `block_size`——单一数据源，避免布局计算散落多处。

### 重排：从 matrix 的「行」变成「列」

`pq4_pack_codes` 的核心动作是一个三层循环：先按 `i0` 以 `bbs` 为步长划块，再按 `sq` 以 2 为步长遍历子量化器对，最后按 `i` 以 32 为步长处理一组向量。`get_matrix_column(codes, ntotal, actual_stride, i0 + i, sq / 2, c)` 取的是「第 `i0+i` 条向量的第 `sq/2` 个打包字节」——也就是说，原本按条连续存放的码，被按**列**读出来。这一步把「同一子位置、跨 32 条向量」的编号聚到一起，正是 SIMD 所需的连续访存形态。

取出 32 个字节 `c` 后，代码把它拆成低位 `c0[j] = c[j] & 15` 与高位 `c1[j] = c[j] >> 4`（一个字节装两条 4 位码），再用 `perm0 = {0,8,1,9,...,7,15}` 这张交错表重排：`d0 = c0[perm0[j]] | (c0[perm0[j]+16] << 4)`，`d1 = c1[perm0[j]] | (c1[perm0[j]+16] << 4)`，写入 `codes2[j]` 与 `codes2[j+16]`。效果是每 16 个低位编号与 16 个高位编号分别交错成字节，让相邻 lanes 各持一条向量的编号。大端机器上 `perm0` 换成另一张表以适配字节序。

### 按块交错带来的访存模式变化

重排前，第 i 条向量的 M 个编号散在 `codes[i*code_size ..]` 的连续一段；重排后，一块里 `bbs` 条向量的第 0 个子编号挨在一起、第 1 个子编号紧随其后……一条记录的编号不再连续，而是分布在块内不同 `sq` 段。代价是随机取单条码变麻烦——`CodePackerPQ4::unpack_1` 要先算 `block += (offset / nvec) * block_size`，再从块中把那一条的各段拼回来；收益是扫描时一次顺序读一大块，SIMD 加载指令可以把整块搬进寄存器。这就是清单里那张布局图要表达的卡点：访存模式从「按条读」变成「按块读」。

### 量化查找表：浮点表变成高低两张 8 位表

`compute_quantized_LUT` 先看 `dim12 = ksub * M`，为每条查询分配 `n * dim12` 个浮点，调虚方法 `compute_float_LUT` 填表。随后 `round_uint8_per_column` 对每条查询的表按列做 8 位量化，产出 `normalizers[2*i]`（尺度 a）与 `normalizers[2*i+1]`（偏移 b），用于把量化后的整数距离还原。接着把浮点表逐项截断成 `uint8_t` 放进 `lut + i*M2*ksub`，并对补齐的 `(M2 - M) * ksub` 项 `memset` 为 0。这样一张表变成「低端 + 高端」两张字节表，正好对应 kernel 里 `lut_lo` / `lut_hi` 两个指针。注意补零让 `M2` 为偶数时最后一段不影响距离——加 0 等于没加。

### SIMD 累加：16 位 lanes 分段防溢出

`kernel_accumulate_hacc_block` 是核心 kernel。注释说明它一次处理 32 条码：低、高字节表分别查找，和保持在 16 位 lanes 里，按 256 个子量化器一段分段（因为 `255 * 256 < 2^16` 不会溢出），每段再以 `low + (high << 8)` 加进 32 位累加器。循环里 `const simd32uint8 c(codes + 16 * sq)` 一次加载 32 字节，`clo = c & mask(15)`、`chi = (simd16uint16(c) >> 4) & mask` 拆出低高 4 位，`lut.lookup_2_lanes(clo/chi)` 用 SIMD 查找指令一次查 32 个距离。四个 `simd16uint16 acc[2][4]` 累加器分别收低位/高位表的两种查表结果的高低位，最后 `combine2x2` 合并、`accu[i] += sums[0][i] + (sums[1][i] << 8)` 落进 32 位数组。`accumulate_hacc_simdlib` 在外层按 `ntotal2/32` 个块推进，每块把累加结果写到 `accu + q*ntotal2 + b*32`——一次 kernel 调用就为一条查询算出 32 条库码距离。

### 实现编号与分派

`search_dispatch_implem` 里 `implem` 默认 0，运行时按 `bbs` 与 `k` 选：`bbs == 32` 选 12，否则 14，`k > 20` 再 `impl++`。`implem == 1` 直接抛「not implemented」；2/3/4 是依赖 `orig_codes` 的旧路径且不支持 `IDSelector`，注释明确「留 implem 为 0 让选择器感知的 kernel 被选中」；12–15 走分块路径，先断言 `ntotal < INT_MAX`，多线程时按查询切片、每线程一个 `thread_context`（`query_factors` 指针按 `i0` 平移）。选 12/13 调 `search_implem_12`，14/15 调 `search_implem_14`。`make_knn_scanner` 转调 `make_fast_scan_knn_scanner`，后者经 `make_fast_scan_scanner_impl<SL>` 按 SIMD 级别分派到 AVX2/AVX512/NEON 的具体实现——动态分派在 `dispatching.h` 里，kernel 看不到具体的指令集类型。

## 数据结构长什么样

### IndexFastScan 的核心字段

| 字段 | 含义 | 约束 |
|---|---|---|
| `nbits` | 每子量化器位数 | `init_fastscan` 断言必须为 4 |
| `M` / `M2` | 子量化器数 / 补齐到偶数的个数 | `M2 = roundup(M, 2)` |
| `ksub` | 每子码本中心数 | `1 << nbits = 16` |
| `bbs` | 一块的向量数 | 构造期给定，必须为 32 的倍数 |
| `qbs` | 查询块大小 | 0 表示用默认值 |
| `ntotal2` | 补齐到 `bbs` 倍数后的向量数 | 尾部填充码是垃圾 |
| `codes` | `AlignedTable<uint8_t>` 打包码 | 按 `block_stride` 分块 |
| `code_size` | 逻辑码长字节 | `(M*nbits + 7) / 8` |

`ntotal` 是真实向量数，`ntotal2 = roundup(ntotal, bbs)` 是补齐后的数目。头注释明说尾部填充码是垃圾（garbage）——它们参与 kernel 的整块计算，但对应的结果会被 result handler 丢弃。`orig_codes` 只在测试时用（由 `IndexPQ` / `IndexAQ` 初始化时设置），供 2/3/4 旧实现读取未打包的原始码。

### CodePackerPQ4 的块布局

`CodePackerPQ4::CodePackerPQ4(nsq, bbs)` 设 `block_size = ((nsq + 1) / 2) * bbs`。`pack_1(flat_code, offset, block)` 先用 `block += (offset / nvec) * block_size` 定位到目标块，`nvec = bbs`；`unpack_1` 反向把块中某一条的码拼回 `code_size` 字节的扁平码。这个 packer 是「逻辑连续码」与「物理交错块」之间唯一的转换点——`add`、`remove_ids`、`merge_from` 都通过它做单条搬运，`get_block_stride` 也从它读 `block_size`。

### IndexFastScan 与 CodePackerFlat 的对照

`CodePackerFlat` 是最简实现：`nvec = 1`、`block_size = code_size`，`pack_all` 直接 `memcpy`，`pack_1` 断言 `offset == 0`。它代表「按条连续」的传统布局；`CodePackerPQ4` 则代表「按块交错」的 FastScan 布局。两者都实现 `CodePacker` 接口的 `pack_1` / `unpack_1` / `block_size`，所以上层搬运代码不必关心底层是哪种形态——这是 faiss 用接口把布局差异隔离掉的例子。

### 量化查找表的双表结构

`compute_quantized_LUT` 产出的 LUT 形状是 `n × M2 × ksub` 字节。`lut_lo` 指向 `LUT + q*2*16*nsq`，`lut_hi = lut_lo + 16*nsq`——两张表各占 `16*nsq` 字节，紧挨着。kernel 里每处理 32 字节码，`lookup_2_lanes` 对低位和高位分别查一次，共两次 SIMD 查找。`normalizers` 每条查询两个浮点，量化与反量化的关系是 `dist ≈ lut_value / a + b`（在 `search_implem_234` 的 implem 4 分支里能看到 `heap_dis[j] = heap_dis[j] / a + b`）——a、b 由 `round_uint8_per_column` 产出，把浮点表压缩到 0..255 且尽量保留区分度。

双表结构不是偶然：`nbits=4` 意味着一条码的一个子量化器占 4 位，正好可以拆成低 4 位与高 4 位两个 0..15 的索引，各自查一张 16 项的表。`lookup_2_lanes` 用一条 SIMD 指令同时取 16 个字节的低半字节作为索引查 `lut_lo`，再取高半字节查 `lut_hi`，两次查表覆盖 16 个子量化器——这正是 `M2 = roundup(M, 2)` 要把子量化器数补齐到偶数的原因：补齐后的子量化器两两配成一对，分别落在低半与高半，SIMD 通道数刚好整除。若 M 是奇数而没有被补齐，最后一对就凑不齐两条通道，kernel 的定长循环会越界。

### 码的打包方向与 block_stride

`codes` 的物理布局是「按块交错」：第 b 块里连续存放所有向量在第 b 组子量化器上的码，而不是把一条向量的所有子码连续放。`CodePackerPQ4` 的 `block_size = ((nsq + 1) / 2) * bbs` 与 `get_block_stride` 返回的值一致，kernel 用 `codes + i * block_stride` 一步定位到第 i 块。`pack_1(flat_code, offset, block)` 里 `block += (offset / nvec) * block_size` 是反向换算：给定扁平码的第 offset 条，算出这条在哪个块、在该块的第几个槽位。理解这个方向很重要——FastScan 之所以快，是因为 SIMD  kernel 一次加载一个块、对所有向量的同一组子量化器做查表累加，缓存局部性极好；代价是单条向量的码被打散到 M2/2 个块里，随机取一条要多处跳转。

### FastScanStats 的计时槽

`FastScanStats` 有 `t0/t1/t2/t3` 四个 `uint64_t`，构造时清零，全局 `FastScan_stats` 用 `FAISS_API extern` 暴露。它们把一次扫描切成几段计时——是这类底层 kernel 少见的可观测钩子。读到 `FastScan_stats` 时要明白：它报告的是扫描各阶段耗时，不是召回或误差；FastScan 的精度代价来自查找表 8 位量化与 4 位压缩，得在调用方用 recall 曲线评估。

## 怎么实现的

### 第一步：构造期定下所有派生量

`init_fastscan(d, M, nbits, metric, bbs)` 先断言 `nbits == 4`、`bbs % 32 == 0`，再设 `d`、`M`、`nbits`、`metric_type`、`bbs`，算 `ksub = 1 << nbits`，`code_size = (M*nbits + 7)/8`，`ntotal = ntotal2 = 0`，`M2 = roundup(M, 2)`，最后 `is_trained = false`。这一步把「4 位 + 块大小是 32 倍数 + 偶数个子量化器」三个硬约束全部前置——不满足就构造失败，不会等到扫描时得到错位结果。

### 第二步：add 先算逻辑码再重排打包

`add(n, x)` 先断言 `is_trained`，按 `bs = 65536` 分块避免大分配；单块内用 `AlignedTable<uint8_t> tmp_codes(n * code_size)` 接收虚方法 `compute_codes(tmp_codes.get(), n, x)`——这一步和未打包的 PQ/AQ 完全一样，产出「按条连续」的逻辑码。接着 `ntotal2 = roundup(ntotal + n, bbs)`，`n_blocks = ntotal2 / bbs`，`new_size = n_blocks * get_block_stride()`；若容量不够就 `codes.resize(new_size)` 并把新增区间 `memset` 为 0。最后调 `pq4_pack_codes_range(tmp_codes.get(), M, ntotal, ntotal+n, bbs, M2, codes.get(), 0, get_block_stride())` 把新码打包进对应块，收尾 `ntotal += n`。注意 `code_stride` 传 0，让 packer 用默认 `(M+1)/2`。

### 第三步：pq4_pack_codes_range 的增量打包

`pq4_pack_codes_range` 与全量版 `pq4_pack_codes` 的区别是只处理受影响的块：`block0 = i0 / bbs`、`block1 = ((i1-1)/bbs) + 1`，逐块 `codes2 = blocks + b * block_stride`。对每块内部仍走同样的 32 路拆分：`get_matrix_column(codes, i1-i0, actual_stride, i_base+i, sq/2, c)` 取列（注意这里的 `i_base = b*bbs - i0` 把全局块号映射回本批内的偏移），拆低高位、按 `perm0` 交错、写 `codes2`。`add` 用它是为了支持追加——不必每次重打包整库。它还有一个重要性质：用 `|=` 写入（在 RaBitQ 的注释里明确提到），所以目标块必须先清零，这正是 `add` 里 `memset` 新增区间的原因。

### 第四步：remove_ids 与 merge_from 都经 packer 单条搬运

`remove_ids(sel)` 用双指针 `j` 压缩：遍历 `i`，被选中的跳过，否则 `if (i > j) { packer->unpack_1(codes.data(), i, buffer.data()); packer->pack_1(buffer.data(), j, codes.data()); }`，最后 `j++`。搬完若 `nremove > 0`，`ntotal = j`、`ntotal2 = roundup(ntotal, bbs)`、`codes.resize(ntotal2/bbs * get_block_stride())`。`merge_from(other)` 先 `check_compatible_for_merge`（要求 `other` 也是 `IndexFastScan`，`M`/`bbs`/`d`/`code_size` 全相等，且 `typeid` 相同），再逐条用两个 packer `other_packer->unpack_1(...)` + `packer->pack_1(...)` 搬到 `ntotal+i`，最后 `other->reset()`。两条路径都只靠 `pack_1`/`unpack_1` 这个接口，不直接碰交错布局——布局细节收敛在 packer 里。

### 第五步：search 按度量选堆方向

`search(n, x, k, distances, labels, params)` 先断言 `k > 0`，从 `params->sel` 取选择器，造一个空的 `FastScanDistancePostProcessing`；`metric_type == METRIC_L2` 时调 `search_dispatch_implem<true>`（距离越小越好，用最大堆维护 TopK），否则调 `<false>`（内积越大越好，用最小堆）。`is_max` 模板参数一路传到 `CMax`/`CMin` 类型选择：`search_dispatch_implem` 里 `Cfloat = conditional<is_max, CMax<float,int64_t>, CMin<float,int64_t>>`，`C = conditional<is_max, CMax<uint16_t,int>, CMin<uint16_t,int>>`。度量方向在编译期固化，不在扫描循环里判断。

### 第六步：implem 选择与多线程切片

`search_dispatch_implem` 里 `impl = implem`（默认 0）；为 0 时按 `bbs == 32 ? 12 : 14`、`k > 20` 再加 1 决定。`impl` 落在 12–15 时断言 `ntotal < INT_MAX`、算 `nt = min(omp_get_max_threads(), n)`；若 `nt < 2`（单核或单查询）直接调一次 `search_implem_12/14`，否则 `#pragma omp parallel for num_threads(nt)` 按查询切片 `i0 = n*slice/nt`、`i1 = n*(slice+1)/nt`，每片复制一份 `thread_context` 并把 `query_factors` 指针前移 `i0`，输出到 `distances + i0*k` / `labels + i0*k`。切片让每条查询独立成堆，最后按查询下标拼回结果——没有跨查询归并。

### 第七步：量化查找表的生成

`compute_quantized_LUT(n, x, lut, normalizers, context)` 先算 `dim12 = ksub * M`，`unique_ptr<float[]> dis_tables(new float[n*dim12])`，调虚方法 `compute_float_LUT(dis_tables.get(), n, x, context)` 填浮点表。然后两条循环：第一条对每条查询调 `round_uint8_per_column(t_in, M, ksub, &normalizers[2*i], &normalizers[2*i+1])` 得到尺度与偏移；第二条把浮点逐项截断进 `uint8_t` LUT，`t_out[j] = int(t_in[j])`，并对补位区 `memset(t_out + dim12, 0, (M2-M)*ksub)`。虚方法 `compute_float_LUT` 由具体索引（PQ、SQ、AQ 等）实现——FastScan 只管「表怎么量化、怎么查」，不管「表怎么算」，这是它能适配多种量化器的关键。

### 第八步：SIMD kernel 的一次块累加

`kernel_accumulate_hacc_block(nsq, codes, lut_lo, lut_hi, accu)` 把 `accu[0..31]` 清零，按 `seg` 以 `kSegmentSq = 256` 分段（防止 16 位累加溢出），段内按 `sq` 以 2 为步长：`simd32uint8 c(codes + 16*sq)` 加载 32 字节，`clo = c & mask(15)`、`chi = (simd16uint16(c) >> 4) & mask(15)` 拆出两组 4 位编号；`lut_lo + 16*sq` / `lut_hi + 16*sq` 是两张表的当前位置；`lut.lookup_2_lanes(clo)` / `(chi)` 各得一组 32 个距离；四个累加器 `acc[t][0..3]` 分别收低位/高位查表结果本身与其右移 8 位。段末 `acc[t][0] -= acc[t][1] << 8`（修正 16 位回绕）、`combine2x2(...).storeu(sums[t])` 落回标量数组，最后 `accu[i] += sums[0][i] + (sums[1][i] << 8)` 合并成 32 位距离。一次调用把 32 条库码对一条查询的距离全算出来。

### 第九步：外层块循环与结果落地

`accumulate_hacc_simdlib(nq, ntotal2, nsq, codes, LUT, accu)` 按 `block_stride = 32*nsq/2` 推进：对每条查询 `q`，`lut_lo = LUT + q*2*16*nsq`、`lut_hi = lut_lo + 16*nsq`；对每块 `b < ntotal2/32`，调 `kernel_accumulate_hacc_block(nsq, codes + b*block_stride, lut_lo, lut_hi, accu + q*ntotal2 + b*32)`。结果数组按「查询 × 补齐后向量数」排布，块内 32 个距离连续。result handler（由 `make_knn_scanner` 一并返回）随后把距离与标签按 `is_max` 方向塞进堆——FastScanCodeScanner 把「kernel + handler」绑在一起，通过虚接口暴露给搜索驱动，动态分派边界在 `dispatching.h`。

### 第十步： estimators_from_tables_generic 的参考路径

`IndexFastScan.cpp` 里还有一个非 SIMD 的参考实现 `estimators_from_tables_generic`：对每条码造 `BitstringReader bsr(codes + j*code_size, code_size)`，循环 `m` 用 `bsr.read(nbits)` 读出每个 4 位编号，`dis += dt[c]`、`dt += ksub`，若有 `pq2x4_scale` 则最后两个子量化器乘这个尺度。它走的是「按条连续、逐子读编号」的老路，用来和 SIMD 打包路径做结果对照——读代码时别把它误当成生产扫描路径，它吃的是 `orig_codes`（未打包），不是 `codes`（交错块）。

### 第十一步：从入库到扫描的完整闭环

把前面串起来：构造期 `init_fastscan` 定下 `nbits=4`、`bbs`、`M2` 与块步长 → `compute_codes` 产出按条连续的 4 位逻辑码 → `pq4_pack_codes_range` 按 `perm0` 交错重排、装进 `codes` 的块 → 搜索期 `compute_quantized_LUT` 把浮点距离表量化成高低两张 8 位表 + `normalizers` → `make_fast_scan_knn_scanner` 按 SIMD 级别分派 → `accumulate_hacc_simdlib` 逐块把 32 条码×16 子量化器的查表加法铺在向量 lanes 上 → result handler 按度量方向维护 TopK。吞吐来自「一条寄存器算 32 条」与「块内连续访存」，代价是 4 位量化误差、8 位表量化误差、入库重排开销，以及尾部补齐码的浪费。

## 一次操作里数据怎么变

拿 `d = 64`、`M = 16`、`nbits = 4`、`bbs = 32`、`M2 = 16`、`ksub = 16`、4 条向量入库后一次查询。

| 步 | 动作 | 数据形态 | 关键状态 |
|---|---|---|---|
| 0 | `init_fastscan` | — | `code_size=8`，`M2=16`，`bbs=32`，`block_stride=128` |
| 1 | `compute_codes` | 4×8 字节逻辑码 | 按条连续，每条 16 个半字节 |
| 2 | `pq4_pack_codes_range` | 32×8=256 字节交错块 | 尾部 28 条是填充垃圾 |
| 3 | `compute_quantized_LUT` | 1×16×16 字节 LUT + 2 浮点 | 高低两张表，各 256 字节 |
| 4 | `kernel_accumulate_hacc_block` | 32 个 int32 距离 | 一次算 32 条码 |
| 5 | result handler | TopK | 按 `is_max` 方向入堆 |

`code_size = (16*4+7)/8 = 8` 字节，但一个块占 `((16+1)/2)*32 = 8*32 = 256` 字节，正好装 32 条逻辑码的信息量——重排不改总字节数，只改排列顺序。第 2 步的填充码来自 `codes.resize(new_size)` 后 `memset` 的 0 区间；kernel 仍会算它们，但 result handler 按 `ntotal` 丢弃。第 3 步 LUT 是 `M2*ksub = 16*16 = 256` 字节，高低各半——16 中心的表正好一条寄存器能装。

### 逻辑布局与物理布局对照

逻辑上第 i 条码是 `codes_logical[i*8 .. i*8+7]`，16 个半字节各是一个子编号。物理上块内前 128 字节是「32 条向量的第 0、1 子编号交错打包」，接着 128 字节是第 2、3 子编号……第 i 条的子编号分散在 8 个打包字节段里。清单里那张布局图就是把这两种视角并排，让「按条读」与「按块读」的差异一眼可见。

### 量化 LUT 的精度代价

浮点表经 `round_uint8_per_column` 压到 8 位：每列一个尺度 a 与偏移 b，表项 `int(t_in[j])`。距离算完由 result handler 用 `normalizers` 还原——implements 4 的路径里能看到 `heap_dis[j] = heap_dis[j] / a + b`。量化让表的动态范围受限，当某列距离差异很小时 8 位仍能分辨，差异大时 low 端可能精度不足；这是吞吐换来的额外近似，叠加在 4 位 PQ 的量化误差之上。要评估总误差，得在调用方比较 TopK 与精确检索的 recall。

### 重排成本摊到哪

入库重排是一次性代价：`add` 里每条新向量经 `pq4_pack_codes_range` 打包，只动受影响的块（增量）。查询侧的重排为零——表量化每次查询都做，但表只有 `M2*ksub` 项，相比全库扫描可忽略。所以 FastScan 适合「写少读多」的场景：频繁 add 会让 packer 反复做单条搬运，而一旦入库完成，扫描吞吐就稳定很高。

### 尾部填充块的生命周期

`ntotal2 = roundup(ntotal, bbs)` 把补齐开销明确记在字段里。补齐的码由 `codes.resize` 后填 0，是不带语义的垃圾；kernel 不知道哪些向量是真实的，它按块整批处理，所以填充行的距离也会被算出来。丢弃发生在 result handler：它只对 `id < ntotal` 的候选入堆。这意味着补齐开销最多浪费 `bbs-1` 条的距离计算（bbs 通常为 32，不到一块），换来 kernel 不必处理变长尾部——用一个固定的小浪费换 SIMD 循环的定长与无分支。删除操作时同理：被删向量的码不真正抹掉，而是靠 id 选择器或有效位标记跳过，避免在 packed 码里做昂贵压缩。

## 关键取舍

### 取舍一：4 位硬约束换寄存器级并行

`nbits == 4` 让码本只有 16 个中心、表能塞进寄存器。代价是量化精度低于 8 位 PQ。要更高精度就得退回普通 `IndexPQ` 的 8 位路径——FastScan 不是「更快且更准」，而是「在 4 位精度预算内更快」。

### 取舍二：块交错换连续访存，牺牲随机取码

按子量化器分块让扫描时一次顺序读整块，SIMD 加载高效；但单条取码要 `unpack_1` 跨多个段拼回。`add`/`remove_ids`/`merge_from` 都通过 packer 做单条搬运，正是为了把这份复杂度隔离在一个接口后面。

### 取舍三：8 位表量化换查找速度

浮点距离表压到 8 位高低两张，查找指令能直接吃字节索引。代价是额外量化误差与 `normalizers` 的反量化步骤。`compute_quantized_LUT` 把这一步做成所有量化器共享的前置，具体索引只实现 `compute_float_LUT`——换量化器不改查找与扫描代码。

### 取舍四：尾部补齐码的浪费

`ntotal2 = roundup(ntotal, bbs)` 让库规模向上取整到 32 的倍数，尾部填充码是垃圾但仍占存储、仍被 kernel 计算。库越大浪费比例越低；库很小时（比如几十条）补齐开销占比明显，FastScan 的优势发挥不出来。

## 边界与常见误解

**误解一：以为任意 nbits 都能开 FastScan。** `init_fastscan` 断言 `nbits_init == 4`，8 位 PQ 用不了。这是实现硬约束，不是调参能绕过的。

**误解二：以为 `code_size` 就是实际存储步长。** 不是。`code_size` 是逻辑码长 `(M*nbits+7)/8`；物理块步长是 `CodePackerPQ4::block_size = ((nsq+1)/2)*bbs`。两者数值可能巧合相等（如 M=16、bbs=32 时都是 8×32/32=8 每向量），但含义完全不同——一个是每向量逻辑字节，一个是整块字节。

**误解三：以为 `pq4_pack_codes` 每次都重打包全库。** 不是。`add` 调的是增量版 `pq4_pack_codes_range`，只处理 `[block0, block1)` 范围内的块。全量版只在初次构造等场景用。

**误解四：以为 `implem == 1` 会回落到默认实现。** 不会。`search_dispatch_implem` 里它直接抛「not implemented」。2/3/4 是依赖 `orig_codes` 的旧路径且不支持 `IDSelector`，要选择器必须用 12–15。

**误解五：以为 kernel 一次算一条查询对一条库码。** 不是。`kernel_accumulate_hacc_block` 一次处理 32 条码，把 32 个距离写进 `accu[0..31]`。吞吐提升正来自这 32 个并行槽位。

**误解六：以为尾部填充码会被忽略。** 它们仍参与 kernel 计算，只是结果由 result handler 按 `ntotal` 丢弃。注释明说这些码是 garbage——不要指望它们有有效值。

**误解七：以为 `estimators_from_tables_generic` 是生产扫描路径。** 它是非 SIMD 参考实现，吃 `orig_codes`（按条连续），用来和打包路径对照。生产路径是 `make_fast_scan_knn_scanner` 分派出的 SIMD kernel，吃 `codes`（交错块）。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexFastScan.h` | `IndexFastScan` | 4 位 FastScan 索引的字段与接口 |
| `faiss/IndexFastScan.cpp` | `init_fastscan` | nbits/bbs 断言与派生量计算 |
| `faiss/IndexFastScan.cpp` | `add` | 逻辑码生成与增量打包 |
| `faiss/IndexFastScan.cpp` | `compute_quantized_LUT` | 浮点表量化成高低两张 8 位表 |
| `faiss/impl/fast_scan/fast_scan.cpp` | `pq4_pack_codes` | 全量重排：按列取码、perm0 交错 |
| `faiss/impl/fast_scan/fast_scan.cpp` | `CodePackerPQ4` | 交错块的单条 pack/unpack 接口 |
| `faiss/impl/fast_scan/dispatching.h` | `make_fast_scan_scanner_impl` | 按 SIMD 级别分派 kernel |
| `faiss/impl/fast_scan/kernels_simd256.h` | `kernel_accumulate_hacc_block` | 32 条码的 SIMD 查表累加 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexFastScan` 与 `impl/fast_scan/` 的设计与实现出处。
- [SIMD 快速扫描相关论文与讨论（faiss wiki）](https://github.com/facebookresearch/faiss/wiki)：4 位 PQ 与 SIMD 查找表扫描的工程背景。
- [Product Quantization 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)：子空间量化与 ADC 距离表的理论基础。

## 与主核 / AI 的关系

主核的向量检索按页/行顺序扫描，`IndexFastScan` 则把数据重排成 SIMD 友好的块——两者在「物理布局为访问模式服务」上是同一个道理的两种尺度。五条工程启示：

1. **物理布局要跟着访问模式走。** FastScan 把按条连续改成按块交错，扫描吞吐立刻上一个台阶。给 agent 设计存储时，先问「读是随机还是顺序、一次读几条」，再决定布局——别把逻辑顺序当成物理顺序的默认答案。

2. **硬约束要在入口拒绝。** `nbits == 4`、`bbs % 32 == 0` 都在 `init_fastscan` 断言。给 agent 写高性能库时，把不支持的配置前置失败，比跑到 kernel 内部得到错位结果安全得多。

3. **量化要带反量化参数。** `round_uint8_per_column` 产出尺度与偏移，量化表才能还原成近似距离。给 agent 设计任何「压缩后计算」的链路时，要同时设计误差补偿的元数据，别只存压缩数据。

4. **把布局差异收敛到接口后面。** `pack_1`/`unpack_1` 让 add/remove/merge 不关心交错细节。给 agent 重构存储时，先用接口把「变化的部分」圈起来，调用方就不会被布局改动波及。

5. **性能统计与精度评估要分开。** `FastScanStats` 记各阶段耗时，recall 要在调用方单独测。给 agent 做性能工程时，吞吐与质量是两条独立的观测线——不能因为扫描快就默认结果够准。
