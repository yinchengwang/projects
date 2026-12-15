---
project: faiss
feature: hamming-bitops
title: 汉明距离与位运算加速：异或、popcount 与平台分派
page_type: feature
schema_version: 2
refs:
  - path: faiss/utils/popcount.h
    symbols: [popcount32, popcount64]
  - path: faiss/utils/hamming_distance/common.h
    symbols: [hamdis_t, hamdis_tab_ham_bytes, generalized_hamming_64, hamming]
  - path: faiss/utils/hamming_distance/hamming_computer.h
    symbols: [HammingComputer4, HammingComputer8, with_HammingComputer, HammingComputerDefault_tpl]
  - path: faiss/utils/hamming_distance/hamming_computer-generic.h
    symbols: [hamming_popcount_tail, HammingComputer64_tpl, HammingComputerDefault_tpl]
  - path: faiss/utils/hamming_distance/hamming_impl.h
    symbols: [hammings_knn_hc_impl, hammings_knn_mc_impl, HCounterState, hamming_range_search_impl]
  - path: faiss/utils/hamming.cpp
    symbols: [hammings, hammings_knn_hc, hamming_batch_size, with_simd_level_with_vpopcnt]
  - path: faiss/impl/simd_dispatch.h
    symbols: [get_simd_fallback, AVAILABLE_SIMD_LEVELS_BASE_WITH_VPOPCNT]
---

# 汉明距离与位运算加速：异或、popcount 与平台分派

## 先讲个场景

你手上有两条 768 位的图像感知哈希，想知道它们像不像。最直白的做法是把每一位拆成 0 或 1，写个循环逐位比较、不同就加一——768 次迭代，每次一次分支判断。查 100 万条候选就是 7.68 亿次循环，光分支预测失败就能吃掉几个毫秒。但你隐约知道有更快的办法：两条位串异或一下，得到的整数里有多少个 1，就是有多少位不同。而"数一个整数里有多少个 1"这件事，现代 CPU 有专门指令，一条搞定 64 位。768 位只要 12 条指令。

这就是汉明距离的位运算加速。faiss 把这件事做成了一整族工具：底层 popcount32/popcount64 封装编译器内建指令；HammingComputer 系列按码长把比较器变成编译期类型；hammings 顶层按平台 SIMD 等级分派到 AVX2、AVX512、AVX512_VPOPCNT、NEON、RVV 或标量实现。你调一次 hammings 或 hammings_knn_hc，看到的整数距离背后可能走了完全不同的机器路径，但结果一致——这正是分派设计要守住的承诺。

这一页专讲距离计算这条内核链，不重复 f41/f42 的索引结构。你会看到三件事：逐字节异或后怎么高效数 1；向量变宽时优势怎么放大；以及同一份源码为什么在不同机器上跑出不同机器码、却给出同一个整数。需要提醒一句：很多文章说 faiss 用"256 项查表逐字节计数"，源码里那张 hamdis_tab_ham_bytes 表确实还在，但当前汉明内核已经改用 popcount 与 SIMD 为主，表更多是历史遗留与广义汉明的参考实现。本页按实仓写，不照抄旧说法。

## 一句话职责

把两条等长位串的异或结果交给 popcount 数 1 得到汉明距，再按码长选 HammingComputer 特化、按 CPU 特性选 SIMD 实现，同一接口在不同平台走不同快路径而返回同一个整数距离。

## 机制是什么

### 汉明距就是异或后的 popcount

两条位串 a、b 的汉明距定义为不同位的个数。位运算恒等式把这个定义变成三步：a 与 b 逐字异或，相同位得 0、不同位得 1；对异或结果数 1 的个数；累加各字结果。faiss 的距离类型 hamdis_t 定义为 int32_t——注释说这是为了在"向量尺寸灵活性"与"内存占用、缓存未命中"之间保留余地，没有直接压成更窄的整数。

popcount.h 是全库最底层的封装：Windows 上 popcount32 用 __popcnt、popcount64 用 __popcnt64，其他平台用 __builtin_popcount 与 __builtin_popcountll。这几个内建通常编译成单条 POPCNT 指令，一次处理 32 或 64 位。所谓"位运算加速"的根就在这里：原本 768 次带分支的位比较，变成 12 次无分支的硬件计数。

### 查表是历史路径，popcount 是当前主力

faiss/utils/hamming_distance/common.h 里有一张 256 项的 hamdis_tab_ham_bytes 表，第 i 项是字节 i 的二进制表示里 1 的个数——例如 0 对应 0、1 对应 1、3 对应 2、255 对应 8。这是经典的"逐字节异或后查表累加"做法，不需要硬件 POPCNT 指令，一次查一个字节。但在当前源码全仓搜索，这张表只有定义、没有调用者；真正的内核走的是 popcount64 与 SIMD。理解这一点很重要：读旧资料时看到的"查表法"描述在当前版本已经过时，实际快路径是硬件计数。广义汉明 generalized_hamming_64 也用位技巧而非查表——它通过连续右移或把每个字节的位折叠到最低位，再用掩码 0x0101010101010101 取出每字节标记，最后 popcount 一次得到"有多少个字节不同"。

### 按码长选比较器，把循环里的分支消掉

HammingComputer 系列的关键思想是：把常见的 code_size 变成编译期常量。hamming_computer.h 里 HammingComputer4 用一个 uint32_t 存查询、HammingComputer8 用一个 uint64_t；generic.h 里 16、20、32、64 字节各有专用类型，例如 HammingComputer64_tpl 用八个 uint64_t 成员，hamming 方法展开成八次 popcount64 相加。with_HammingComputer 按 code_size 分派到对应类型，其余长度落到 HammingComputerDefault_tpl。好处是内层循环没有"根据长度分支"的开销，编译器能把查询字放进寄存器——注释明确写"希望编译器内联 hamming 并把 a0、a1 放进寄存器"。

### 尾字节用 Duff's device 展开，再单独扫余数

HammingComputerDefault_tpl 处理任意长度：set 时把 code_size 拆成 quotient8 与 remainder8。hamming 调 hamming_popcount_tail，后者先用 switch 加 fallthrough 的 Duff's device 把整字循环按 8 路展开，每个 case 一条 popcount64(a64[i] ^ b64[i])；再对 remainder8 个尾字节按 4、2、1 字节分别用 popcount32 处理。对不对齐的 nbytes（比如 ncodes%8 不为 0），hammings_ragged_fixed 用 memcpy 只读 REM 个尾字节到局部变量，高位补零，这样 popcount 不会越过位串边界读到相邻向量的字节。

<figure class="wiki-viz" data-viz="faiss-hamming-xor-popcount-machine" data-kind="step-machine" data-title="逐字节异或后计数的推进过程：a 与 b 异或、popcount 累加、尾字节单独收尾"></figure>

### 平台分派决定了同一函数跑哪条机器路径

顶层 hammings、hammings_knn_hc、hammings_knn_mc 等都不直接算距离，而是包一层 with_simd_level_with_vpopcnt。这个模板按编译期可用等级与运行时 CPU 特性选出最高的那档：x86 的回退链是 AVX512_SPR → AVX512_VPOPCNT → AVX512 → AVX2 → NONE，ARM 是 ARM_SVE → ARM_NEON → NONE，RISC-V 是 RISCV_RVV → NONE。get_simd_fallback 定义了每档失败时退到哪一档。AVX512_VPOPCNT 档需要 Ice Lake 或 Zen 4 之后的 VPOPCNTDQ 指令，能一次对 512 位寄存器做字节级 popcount；没有这档就退回普通 AVX512 或 AVX2；都没有就走标量 NONE。上层代码只看到模板实例化，不同档位对应不同 TU 里的 fixSL 特化，靠 SL 模板参数区分 mangled name，避免链接期冲突。

### 两条 Top-K 路径：堆与计数桶

选距离之外还要选"怎么收集最近的 k 个"。hammings_knn_hc_impl 用最大堆：heapify 后逐条算距，距离小于堆顶就 maxheap_replace_top 替换，按 hamming_batch_size（默认 65536）分批防止内存爆掉。hammings_knn_mc_impl 则用一个反直觉但更快的办法：汉明距取值只能是 0 到码长乘 8 的整数，取值空间有限，于是开 nBuckets 等于 bytes_per_code 乘 8 加 1 个桶，每条候选按距离落到对应桶；HCounterState 的 update_counter 维护一个动态阈值 thres，收集到 k 个就把阈值往下挪一档，最终按距离从小到大扫桶输出。堆路径适合 k 小、候选多的常规场景，计数路径在码长有限、距离分布集中时能省掉大量堆调整。

<figure class="wiki-viz" data-viz="faiss-hamming-simd-level-matrix" data-kind="matrix-grid" data-title="平台 SIMD 档位与可用汉明内核的对应矩阵：从 AVX512_VPOPCNT 一路回退到 NONE"></figure>

## 数据结构长什么样

### 距离类型与查表常量

```cpp
using hamdis_t = int32_t;
inline constexpr uint8_t hamdis_tab_ham_bytes[256] = { 0, 1, 1, 2, ... };
```

hamdis_t 贯穿整个汉明工具族：hammings 的输出缓冲、HammingComputer::hamming 的返回、堆里的 val 数组都用这个类型。查表常量是 256 个 uint8_t，每项是该字节中 1 的个数；编译器常量折叠下它几乎不占运行成本，但当前内核并不引用它，保留更多是历史与广义汉明参考。

### 两个底层内建

| 平台 | popcount32 | popcount64 | 典型机器码 |
|---|---|---|---|
| MSVC | `__popcnt` | `__popcnt64` | POPCNT |
| GCC/Clang | `__builtin_popcount` | `__builtin_popcountll` | POPCNT 或软件展开 |

popcount.h 只有二十来行，却是所有汉明路径的最终落点。上层任何"数 1"的动作，最终都要归结到这两个函数或 SIMD 向量指令。

### 比较器的成员布局

HammingComputer4 只有一个 uint32_t a0；HammingComputer8 只有一个 uint64_t a0；HammingComputer64_tpl 有 a0 到 a7 八个 uint64_t；HammingComputerDefault_tpl 存 const uint8_t* a8 与 quotient8、remainder8 两个整数。成员个数就是"能放进寄存器的查询字数"——专用类型把整条查询摊在寄存器里，通用类型只能持指针、每轮重新读内存。这是两种路径性能差的主要来源。

### 分派开关与批处理常量

simd_dispatch.h 定义 AVAILABLE_SIMD_LEVELS_BASE_WITH_VPOPCNT 作为 with_simd_level_with_vpopcnt 的可用档位集合；hamming.cpp 定义全局 size_t hamming_batch_size 默认 65536，作为 hammings_knn_hc_impl 与 hammings_knn_mc_impl 的分批大小。这两个常量一个管"走哪条机器路径"，一个管"一次扫多少候选"，都是全局可调的工程旋钮，不参与距离数值的定义。

### HammingComputer 的注册矩阵

with_HammingComputer 的 switch 把 code_size 映射到具体类型，这张映射是理解"为什么同一函数有那么多实现"的关键：

| code_size | 专用类型 | 查询字成员 | hamming 实现 |
|---|---|---|---|
| 4 | `HammingComputer4` | 一个 `uint32_t a0` | 一次 popcount64 |
| 8 | `HammingComputer8` | 一个 `uint64_t a0` | 一次 popcount64 |
| 16 | `HammingComputer16_tpl<SL>` | 两个 uint64 | 两次 popcount64 相加 |
| 20 | `HammingComputer20_tpl<SL>` | 两个 uint64 加一个 uint32 | 三次相加，尾巴用 uint32 |
| 32 | `HammingComputer32_tpl<SL>` | 四个 uint64 | 四次相加 |
| 64 | `HammingComputer64_tpl<SL>` | 八个 uint64 | 八次相加 |
| 其它 | `HammingComputerDefault_tpl<SL>` | `const uint8_t* a8` + quotient/remainder | Duff's device 展开加尾扫 |

20 字节这个特化最有意思：源码注释说"对数组应用时 1/2 的 64 位访问是未对齐的，相对完全对齐访问约有 10% 惩罚"，尾巴特意用 uint32_t* 读 a32[4]，而不是读 uint64 的 a[2]——注释写明后者会越过数组末尾触发 AddressSanitizer 报错。为了这 4 个字节，faiss 单独写了一个类型，这就是"码长变编译期常量"策略的细粒度。

### per-ISA 文件与 ODR 契约

hamming_computer.h 只有各 HammingComputer 的前向声明；真正带函数体的特化分散在 hamming_computer-generic.h（NONE）、-avx2.h、-avx512.h、-neon.h、-rvv.h 里。hamming_impl.h 的文件头写了一条 ODR 契约：每个包含它的 TU 必须定义唯一的 THE_SIMD_LEVEL，因为 fixSL 系列模板特化是外部链接、按 SL 键区分 mangled name，两个 TU 共用同一个 SL 值会产生冲突定义。DD 构建下 NONE/AVX2/AVX512/NEON 各占一个 TU，静态构建下只有 hamming.cpp 包含它。这套约束不体现在类型系统里，而是写在注释里——读代码时如果不看这段契约，很容易误以为这些特化会互相覆盖。

## 怎么实现的

### 第一步：公开函数先选平台再选比较器

hammings 的函数体只有一句 with_simd_level_with_vpopcnt 调用，回调里按 ncodes%8 分叉：能整除调 hammings_fixSL，不能整除调 hammings_ragged_fixSL。hammings_knn_hc、hammings_knn_mc、hamming_range_search 等公开函数都是同样的包装形态。这样设计让"平台选型"集中在一个模板里，每个具体内核只关心算距逻辑，不需要各自判断 CPU 特性。

### 第二步：fixSL 特化按码长分派

hammings_fixSL 内部调 with_HammingComputer(code_size, lambda)，lambda 里拿到一个具体的 HammingComputer 类型，再由 hammings_knn_hc_impl 等模板逐条比较。因为类型在编译期确定，hamming 方法被内联，查询字常驻寄存器。这条链是分派的核心：运行时选一次 SIMD 档位，编译期选一次码长类型，之后的内层循环就是纯算术。

### 第三步：堆路径的替换条件

hammings_knn_hc_impl 先 heapify，再对每个候选算 dis = hc.hamming(bs2_)，仅当 dis 小于 bh_val_[0]（堆顶，即当前 k 个里最远的那个）时才 maxheap_replace_top。候选按 hamming_batch_size 分批，批内用 OpenMP 并行。IDSelector 若非空，先 is_member 过滤——被掩码挡住的候选不占堆名额。扫完若 ordered 为真再 ha->reorder() 排序。这条路径的好处是内存恒定在 k 个候选，代价是每次替换要做一次堆下沉。

### 第四步：计数路径的动态阈值

hammings_knn_mc_impl 开 nBuckets 个距离桶与同样大小的 id 缓冲。每个查询一个 HCounterState，初始 thres 设为 d+1（比最大可能距离还大），count_lt 记已收集的小于阈值的个数。update_counter 算 dis 后：若 dis 小于 thres，写入 ids_per_dis[dis*k + counters[dis]++]，count_lt 加一；一旦 count_lt 达到 k 就把 thres 往下减一档并加入该档已有计数。这样阈值会自动收紧到"刚好够 k 个"的位置，最终按桶号从小到大输出距离与标签，不足 k 个时用 -1 标签与 int32 最大值填充。计数路径把堆调整换成桶计数，在距离取值范围小的场景更划算。

### 第五步：尾字节对齐与越界保护

hammings_ragged_dispatch 先按 ncodes%8 选 REM 模板参数，再 hammings_ragged_by_nwords 按 ncodes/8 选 NW；短码（NW 不超过 3）进 hammings_ragged_fixed，把 NW 变成编译期常量换来约两倍速度；长码进 hammings_ragged_var 在运行时循环。ragged_fixed 里查询与候选都用 memcpy 读 REM 个尾字节到 uint64_t 局部变量，高位为零，于是 popcount 只数有效位。这解决了"维度不是 8 倍数时不能读越位串末尾"的正确性问题。

<figure class="wiki-viz" data-viz="faiss-hamming-width-curve" data-kind="curve-plot" data-title="位宽增长时硬件 popcount 与逐位标量的耗时差：位越宽，位运算优势放大越明显"></figure>

## 一次操作里数据怎么变

拿两条 128 位串（16 字节）算一次距离，看每一步的数：

| 步 | 操作 | 中间值 | 说明 |
|---|---|---|---|
| 0 | 取 a = `0x0F`, b = `0x33`（首字节） | — | 只看首字节示意 |
| 1 | 异或 | `0x0F ^ 0x33 = 0x3C` | 不同位变成 1：`00111100` |
| 2 | popcount64 | 4 | 首字节有 4 位不同 |
| 3 | 其余 15 字节各做一次 | 累加 | 共 16 次异或加 popcount |
| 4 | 输出 hamdis_t | 整数 | 范围 0 到 128 |

若换成 768 位串，整字路径做 12 次 popcount64；若用逐位标量循环则做 768 次迭代。位宽扩大 6 倍，标量成本线性涨 6 倍，而 popcount 路径只涨 6 次指令——这就是"向量越宽位运算越划算"的算术根源。在 hammings_knn_hc 里，这个单条距离会被重复 nb 次并在堆顶比较；堆顶门槛让大部分候选只算一次距离就被丢弃，不进堆调整。

### 一次 hammings_knn_hc 调用里缓冲怎么流

拿"1000 条候选、k=10、16 字节码"走一条完整的堆路径，看各缓冲的变化：

| 步 | 动作 | 堆顶 `bh_val_[0]` | 已接纳候选 | 说明 |
|---|---|---|---|---|
| 0 | heapify 初始化 | +∞（中性值） | 0 | k 个槽全是中性值，标签 -1 |
| 1 | 算第 1 条距离 d=3 | +∞ → 3 | 1 | 小于中性值，maxheap_replace_top 写入 |
| 2 | 算第 2 条 d=7 | 3 | 2 | 7 > 3，直接丢弃，不进堆 |
| 3 | 算第 3 条 d=1 | 3 → 1 | 3 | 替换堆顶，被换出的 3 下沉 |
| 4 | 扫完 1000 条 | 10 | 10 | 堆里始终是最近的 10 个 |
| 5 | ordered 为真时 reorder | — | 10 | 按距离升序排列输出 |

关键在第 2 行与第 3 行：堆顶是唯一门槛，d 大于堆顶的候选连堆调整都不做，只花了一次 hamming 的代价。这也是为什么"位运算算得快"在批量查询里会被进一步放大——不仅单次算距快，被拒的候选还省掉了堆操作。

### 换成计数路径的缓冲流向

同一批候选若走 hammings_knn_mc，缓冲形态完全不同：不开 k 个堆槽，而是开 nBuckets 等于 16*8+1 等于 129 个距离桶，每个桶一个计数器。HCounterState 的 thres 初始为 d+1 等于 129。随着候选流入，距离小的先填桶，一旦"小于阈值的候选数"累计到 k，thres 就往下挪一档，把更远的距离档挤出收集范围。输出时按桶号从 0 到 128 扫，直接得到升序结果，不需要最后 reorder。代价是那 129 个桶的计数数组与 ids_per_dis 缓冲要按查询数分配——查询多时这块内存是实打实的，注释里的 HCounterState 就是为控制这块内存而设计的。

## 关键取舍

### 取舍一：把码长变成编译期类型，换掉循环分支

HammingComputer 为常见码长各写一份特化，换来内层循环零分支与寄存器驻留；代价是类型矩阵膨胀，新增一种码长要补多个特化。faiss 用代码量换查询延迟，这是它一贯的做法。

### 取舍二：运行时选 SIMD 档位，统一接口掩盖机器差异

with_simd_level_with_vpopcnt 让同一份源码在老机器走标量、新机器走 AVX512_VPOPCNT。好处是二进制可分发、无需为不同 CPU 编译多份；代价是每次公开调用多一层模板分派，且要维护多个 per-ISA TU 的可用性矩阵与回退链。

### 取舍三：堆与计数两条 Top-K 路径并存

堆路径内存恒定、通用；计数路径在距离取值有限时省掉堆调整，但要开 bytes_per_code*8+1 个桶。faiss 把两者都保留、由调用方按场景选（use_heap 开关），不替使用者决定——把权衡显式暴露，仍是它的灵魂。

## 边界与常见误解

**误解一：以为当前 faiss 汉明内核主要靠 256 项查表。** 表 hamdis_tab_ham_bytes 仍在 common.h，但当前代码里没有调用者；主力是 popcount64 与 SIMD。旧资料的"查表法"说法已过时。

**误解二：以为 popcount 结果一定是硬件指令。** 取决于平台与档位：MSVC/GCC/Clang 的 popcount64 通常用内建指令，但在不支持 POPCNT 的老机器上编译器会展开成软件序列；SIMD 档位不支持时退回 NONE 标量。

**误解三：以为 hamdis_t 越窄越好。** 它固定为 int32_t，注释明确是在灵活性、内存与缓存之间取的折中，不是随便选的宽度。

**误解四：以为 ragged 路径会把尾字节填充位算进距离。** 不会。尾字节用 memcpy 只读 REM 个有效字节，高位补零，popcount 只数有效位。

**误解五：以为 hammings_knn_mc 也用堆。** 它用距离桶与动态阈值 thres，不用堆；堆是 hammings_knn_hc 的路径。两者输出同一个 Top-K，但内部机制不同。

**误解六：以为广义汉明就是普通汉明。** generalized_hamming_64 数的是"有多少个字节不同"，不是"有多少位不同"；它用位移折叠加掩码加 popcount 实现，跟普通汉明是两个语义。

**误解七：以为压成 int16 会更省且够用。** hamdis_t 固定 int32_t 是刻意折中：位宽更大时距离可能超过 255，int16 会溢出；用更窄类型省下的那点内存，在大规模扫描里远不如缓存未命中的代价，注释把这个权衡写得很明白。

**误解八：以为每张图都会自动用最高档 SIMD。** with_simd_level_with_vpopcnt 的可用集合包含 AVX512_VPOPCNT，但能否实例化取决于编译期是否定义了 COMPILE_SIMD_AVX512_VPOPCNT；没编进去的 TU 在运行时即使 CPU 支持也走不到那档，会按回退链落到 AVX512 或 AVX2。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/utils/popcount.h` | `popcount64` | 平台内建封装，数 1 的底层落点 |
| `faiss/utils/hamming_distance/common.h` | `hamdis_tab_ham_bytes` | 256 项查表常量（历史路径，当前无调用） |
| `faiss/utils/hamming_distance/common.h` | `generalized_hamming_64` | 广义汉明的位移折叠实现 |
| `faiss/utils/hamming_distance/hamming_computer.h` | `with_HammingComputer` | 按码长选比较器类型 |
| `faiss/utils/hamming_distance/hamming_computer-generic.h` | `hamming_popcount_tail` | Duff's device 展开加尾字节扫尾 |
| `faiss/utils/hamming_distance/hamming_impl.h` | `hammings_knn_hc_impl` | 最大堆路径的逐条比较与替换 |
| `faiss/utils/hamming_distance/hamming_impl.h` | `hammings_knn_mc_impl` | 计数桶路径与动态阈值 |
| `faiss/utils/hamming.cpp` | `hammings` | 顶层 SIMD 分派与对齐分叉 |
| `faiss/impl/simd_dispatch.h` | `get_simd_fallback` | 每档 SIMD 失败时的回退目标 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`hamming`、`popcount`、`simd_dispatch` 的实现，本页所有符号的出处。
- [Hamming distance（Wikipedia）](https://en.wikipedia.org/wiki/Hamming_distance)：汉明距的定义与位运算背景。
- [Intel Intrinsics Guide: POPCNT](https://www.intel.com/content/www/us/en/docs/intrinsics-guide/)：硬件 popcount 指令的语义与延迟说明。

## 与主核 / AI 的关系

对 agent 与系统设计有五条启示：

1. **把热点计算收敛到单一原语。** 所有汉明路径最终都归到 popcount，统一了度量衡，也让优化有明确落点。让 agent 生成计算密集代码时，应先找出那个可被单一原语表达的核心。

2. **用编译期类型消掉运行时分支。** 码长特化让内层循环没有长度判断。给 agent 写热循环时，能提升到编译期常量就别留到运行时。

3. **接口统一、实现可多档。** 同一 hammings 在不同 CPU 走不同机器码却返回同一整数——这是可移植性的好范式：把平台差异封在分派层，别泄漏到调用方。

4. **算法选择留给用户，不替他决定。** 堆与计数两条路径并存、use_heap 开关显式。让 agent 设计库时，把这类权衡做成旋钮而非隐藏启发式。

5. **旧说法要回源码核。** 查表法的旧描述与当前实现不符，照抄会误导。给 agent 的语料与提示里，凡涉及"某库怎么实现"的断言，都应标注核对版本与源码路径。
