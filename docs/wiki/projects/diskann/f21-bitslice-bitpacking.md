---
project: diskann
feature: bitslice-bitpacking
title: 位切片与 1 到 8 位打包：一套视图按位偏移读写任意位宽
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/bits/mod.rs
    symbols: [BitSlice, MutBitSlice, BoxedBitSlice, Unsigned, Binary, Dense, BitTranspose, Representation]
  - path: diskann-quantization/src/bits/slice.rs
    symbols: [BitSliceBase, Representation, Unsigned, Binary, Dense, BitTranspose, PermutationStrategy, get_unchecked, set_unchecked, new_boxed, decode_into, bytes_for]
  - path: diskann-quantization/src/bits/packing.rs
    symbols: [pack_u8, pack_u16, unpack_u8, unpack_u16, mask]
  - path: diskann-quantization/src/bits/length.rs
    symbols: [Length, Dynamic, Static]
  - path: diskann-quantization/src/utils.rs
    symbols: [div_round_up]
---

# 位切片与 1 到 8 位打包：一套视图按位偏移读写任意位宽

## 先讲个场景

量化器把一条浮点向量压成一串小整数之后，马上遇到一个很实际的问题：这些整数的位宽不固定。二值量化每个分量只占 1 位，标量量化常压到 8 位，乘积量化的段下标落在 4 到 8 位之间，球形量化的 4 位转置布局又是另一种排法。如果每种位宽都单独写一套「读第 n 个值、写第 n 个值、算整段距离」的代码，仓库里就会多出八份几乎一样、但又各有边界坑的逻辑。

DiskANN 的做法是把这件事收敛到一个通用容器：`bits::BitSlice`。它把任意位宽（1 到 8 位，含两端）的小整数密实地打包进一段字节流，读写时都按「逻辑下标乘位宽得到位偏移，再换算成字节位置与字节内偏移」这一条路径走。于是二值量化的 1 位码、PQ 的 8 位段下标、4 位转置码，都能复用同一个 `get` / `set` / `decode_into` 接口。这一页要讲清楚三件事：这个容器为什么用「指针 + 长度 + 位宽常量 + 排列策略」四要素描述；从逻辑下标到字节偏移的换算在跨字节时为什么要读两个字节；以及哪些位宽能走 SIMD 快速路径、哪些只能退回通用逐块循环。

<figure class="wiki-viz" data-viz="diskann-bitslice-triple" data-kind="array-segments" data-title="位切片里指针、长度与位宽三要素的布局"></figure>

## 一句话职责

`BitSliceBase` 用一个指针、一份长度和编译期位宽常量 `NBITS` 描述一段按位打包的小整数数组，`Dense` 排列按 `NBITS * i` 算位偏移再用 `pack_u8` / `pack_u16` 读写，`Unsigned` 与 `Binary` 两种表示把底层位模式解释成不同值域，从而让 1 到 8 位的码共用同一套读写与距离接口。

## 机制是什么

### 位宽是编译期常量，不是运行时字段

`BitSliceBase<const NBITS: usize, Repr, Ptr, Perm = Dense, Len = Dynamic>` 的第一个参数是常量泛型 `NBITS`。它决定了每条码占多少位、值域多大、字节数怎么算，而且这些信息在编译期就固定下来。类里有一条 `const _CHECK: () = assert!(NBITS > 0 && NBITS <= 8);`，把「1 到 8 位 inclusive」这条约束钉在类型定义上——试图造一个 0 位或 9 位的位片，编译就过不去。这与运行时持有 `bit_width: usize` 的设计有本质区别：编译期位宽让 `pack_u8::<NBITS>` 这类函数能常量折叠掩码、把移位量写死，热路径里没有一次分支判断。

### 表示类型决定位模式怎么解释

`Representation<NBITS>` trait 定义了一个 `NBITS` 位模式到值域的双向映射：关联类型 `Domain` 是可表示值的迭代器，`encode` / `encode_unchecked` 把 `i64` 值编成低 `NBITS` 位，`decode` 反过来还原，`check` 判定值是否合法。库给出两种实现。`Unsigned<NBITS>` 是最普通的一种，值域是 `[0, 2^NBITS - 1]`，`repr_unsigned!(1, 2, 3, 4, 5, 6, 7, 8)` 一次性为八档位宽实现 trait，编码就是 `value as u8`，解码原样透传。`Binary` 只实现 `Representation<1>`，值域是 `{-1, 1}`，用 `clamp(0, 1)` 把 -1 映到 0、1 映到 1，解码用 `(raw << 1) - 1` 还原——同样的 1 位，`Unsigned<1>` 表示「0 和 1」，`Binary` 表示「-1 和 1」，值语义完全不同，距离公式也不同。

### 排列策略决定物理布局

`PermutationStrategy<NBITS>` trait 定义逻辑下标怎么落到字节上，只有三个方法：`bytes(count)` 算需要多少字节、`pack` 写入第 i 个值、`unpack` 读出第 i 个值，后两个都是 `unsafe`，安全性和越界职责交给实现方保证。`Dense` 是恒等排列：第 i 个值的低位紧跟第 i-1 个值的高位，适合紧凑存储和随机访问。`BitTranspose` 是 4 位专用布局：把 64 个值的第 0 位集中到第 0 个 64 位字、第 1 位集中到第 1 个字，每块 32 字节，便于 SIMD 一次解开多位。两种排列共享同一套 `BitSliceBase` 逻辑，切换靠泛型参数而不是复制代码。

### 长度可以是静态或动态

`Length` trait 是一个被封住的（sealed）unsafe trait，只有 `value() -> usize` 一个方法，实现方必须保证每次调用返回同一个值、且在拷贝后保持不变。两个实现：`Dynamic(pub usize)` 在运行时携带长度，`Static<const N: usize>` 把长度也做成编译期常量。借用视图 `BitSlice<'a, N, Repr>` 默认用 `Dynamic`，因为数据来自外部缓冲、长度运行时才知道；需要极致紧凑时可以用 `Static<N>`，此时整个视图只剩一个指针，体积从 16 字节降到 8 字节——源码的 `test_sizes` 用断言把这件事固定下来。

### 借用视图与拥有视图共享一个结构体

`BitSliceBase` 的第三个参数 `Ptr` 决定谁拥有内存：`SlicePtr<'a, u8>` 是不可变借用视图，`MutSlicePtr<'a, u8>` 是可变借用视图，`Poly<[u8], A>` 是拥有分配的拥有视图。库用类型别名把它们区分开：`BitSlice` / `MutBitSlice` / `BoxedBitSlice`。`BoxedBitSlice::new_boxed(count)` 负责按 `bytes_for` 分配并清零，调用方可以用 `reborrow()` / `reborrow_mut()` 把拥有视图降成借用视图，在一个缓冲上反复构造多次压缩而不重复分配。

## 数据结构长什么样

### BitSliceBase 的五个参数各管一件事

结构体本身只有三个字段：`ptr: Ptr`（指向字节缓冲）、`len: Len`（逻辑长度，即有多少条码）、`repr: PhantomData<Repr>` 与 `packing: PhantomData<Perm>`（两个零大小标记，只参与类型检查、不占内存）。五个泛型参数各司其职：`NBITS` 是位宽，`Repr` 是值域解释，`Ptr` 是所有权形态，`Perm` 是物理排列，`Len` 是长度形态。读者最容易误判的地方是「位宽不在字段里」——它藏在类型参数里，所以两个 `BitSlice` 即使指针和长度一模一样，只要 `NBITS` 不同就是不同类型、不能互换。这正是它能同时服务多位宽而不存冗余字段的原因。

### 一条 3 位无符号码的实际排布

源码注释给了一个规范例子：`BitSliceBase<3, Unsigned, _>` 把每 3 位连续放，`a0 a1 a2 | b0 b1 b2 | c0 c1 ...` 一路排下去，第 9 位开始跨到第 1 个字节。10 条 3 位码占 `ceil(3*10/8) = 4` 字节，末字节只用了 6 位，剩下 2 位是填充。`new_boxed(10)` 分配的正好是这 4 个字节，`len()` 返回逻辑长度 10，`bytes()` 返回物理字节数 4——这两个数不一样，是理解位片的第一道关。

### Unsigned 的八档值域都是 2 的幂减一

`Unsigned::domain_const::<NBITS>()` 返回 `0..=2^NBITS - 1`，`domain_str` 为 1 到 8 位各准备了一个静态字符串：`[0,1]`、`[0,3]`、`[0,7]`、`[0,15]`、`[0,31]`、`[0,63]`、`[0,127]`、`[0,255]`。这些字符串只在编码失败的报错里出现，用引用套引用的方式保持 `EncodingError` 停在 16 字节、保留 niche 优化。`mask::<N>()` 则给出位掩码 `0xff >> (8-N)`：3 位是 `0x07`、4 位是 `0x0f`、8 位是 `0xff`，打包和解包都靠它把高位清零。

### 末字节的填充位不属于任何逻辑值

`Dense::bytes` 用 `div_round_up(NBITS * count, 8)` 算字节数，向上取整保证容纳所有位，代价是末字节可能没填满。填充位不编码任何值：`decode_into` 批量解码时按「最小字节对齐组」处理——每组 `8 / gcd(NBITS, 8)` 条码占 `NBITS / gcd(NBITS, 8)` 个字节，整组用 `u64` 载入后逐条移位掩码，尾部剩余部分单独折进一个 `u64` 再解。这样填充位永远只出现在最末一组的尾部，不会污染前面已解码的值。

### 两种表示的域检查严格程度不同

`Unsigned` 的 `check` 调 `domain().contains(&value)`，超界就返回 `EncodingError`；`set` 走 `encode` 会做检查，`set_unchecked` 只在 debug 下 `debug_assert`。`Binary` 的 `check` 只接受 -1 和 1，`encode_unchecked` 用 `clamp(0, 1)` 把 -1、0、任何负数都压到 0——这意味着一个越界的负数在 unchecked 路径里不会报错，而是被当成 -1 处理。边界检查的责任因此落在调用方：量化器必须先把浮点分值映射到合法域，才能走 unchecked 热路径。

### BitTranspose 把 4 位码按位平面切块

`BitTranspose` 只给 4 位实现，物理布局与 `Dense` 完全不同：每 64 条码占一个 32 字节的块（64×4/8），第 0 位平面写进块内第 0 个字、第 1 位平面写进第 1 个字，依次到第 3 位平面。`pack` 先算块起点 `32 * (i / 64)`，再算块内字节 `block_start + (i % 64) / 8` 与位 `i % 8`，然后用一个 4 次循环把 encoded 的第 p 位写进第 p 个平面；`unpack` 反过来从 4 个平面各取一位拼回 4 位值。块不足 64 条时用低位填。这样一条 SIMD 指令一次载入一个 64 位字就能同时解开 64 条码的同一位，是球形量化 4 位转置查询布局的底层依据——理解它与 `Dense` 的差异，才知道「按字对齐」在两种排列里指的是完全不同的事。

<figure class="wiki-viz" data-viz="diskann-bitslice-width-matrix" data-kind="matrix-grid" data-title="位宽与可走快速路径的对应矩阵"></figure>

## 怎么实现的

### 第一步：按位宽与条数算物理字节数

一切从 `bytes_for(count)` 开始，它直接委托给 `Perm::bytes(count)`。`Dense` 的实现是 `utils::div_round_up(NBITS * count, 8)`：先算总位数，再向上取整到整字节。`div_round_up` 用整除加余数判断实现，避免浮点。这个函数在构造视图时被调用两次——一次用于分配缓冲大小，一次用于在 `new` 里校验传入缓冲的长度是否刚好匹配，两者不一致就返回 `ConstructionError { got, expected }`，把「缓冲给了 4 字节但需要 5 字节」这类错误挡在构造期。

### 第二步：分配并清零拥有视图

`BoxedBitSlice::new_boxed(count)` 先由 `count` 转成 `Len`，算出字节数，再用 `(0..bytes).map(|_| 0).collect()` 造一个 `Box<[u8]>`，经 `Poly::from` 包进拥有指针，最后调 `new_unchecked` 组装视图。`new_in(count, allocator)` 是自定义分配器版本，用 `Poly::broadcast(0, bytes, allocator)` 分配，失败返回 `AllocatorError`。两者都强调「初始化为合法但未定义的状态」——所有位都是 0，对应哪条码的合法值取决于表示类型，`Unsigned` 下是 0，`Binary` 下是 -1。

### 第三步：从逻辑下标算出位地址

读写第 i 条码时，`Dense::pack` 与 `Dense::unpack` 的第一件事都是 `let bitaddress = NBITS * i;`。这是整套换算的原点：逻辑下标乘位宽得到的是「位偏移」，不是字节偏移。接着拆成三个量：`bytestart = bitaddress / 8` 是起始字节，`bytestop = (bitaddress + NBITS - 1) / 8` 是末尾字节，`bitstart = bitaddress - 8 * bytestart` 是起始字节内的位偏移（范围 0..7）。这三个量决定后面走单字节还是双字节路径，也决定移位量。

### 第四步：用 bytestart 与 bytestop 判断是否跨字节

`if bytestart == bytestop` 表示这条码完整地落在一个字节里，走单字节路径；否则它横跨两个相邻字节，必须走双字节路径。判断看似简单，却是非 2 的幂位宽（3、5、6、7 位）性能差的根源：8 位和 4 位由于能整除字节，下标与字节边界天然对齐，跨字节的情形少甚至没有；3 位、5 位则频繁跨界，每次都要多读一个字节、多做一次 16 位掩码。选题里「非 2 的幂位宽为什么慢」，答案就在这个分支上。

### 第五步：单字节内用 pack_u8 打包

单字节路径先从 `data.as_ptr().add(bytestart).read()` 读出原始字节，再调 `packing::pack_u8::<NBITS>(raw, encoded, bitstart)`。`pack_u8` 先算 `shifted_mask = mask << bitstart`，然后用 `(before & !shifted_mask) | ((value << bitstart) & shifted_mask)` 把目标位段清掉再或入新值——移位后的值天然只落在掩码范围内，因为高位的部分会被 `& shifted_mask` 截掉。这个「先清后或」的写法保证相邻码的位不被破坏，是打包的核心不变量。写完用 `data.as_mut_ptr().add(bytestart).write(packed)` 落回原字节。

### 第六步：跨字节用 pack_u16 一次处理

跨字节路径读的是两个相邻字节：把指针 cast 成 `*const u16` 再 `read_unaligned()`，一次吃掉 `bytestart` 和 `bytestart + 1`。`pack_u16::<NBITS>` 的逻辑与 `pack_u8` 一样，只是掩码与值都提升成 `u16` 再移位，这样低位字节的高位与高位字节的低位连成一个 16 位窗口，恰好容纳那条跨界的码。写完同样以 `write_unaligned` 回写两个字节。非对齐读写是关键：位片缓冲的起始地址不一定按 2 字节对齐，用 `read_unaligned` / `write_unaligned` 才不会触发未对齐访问。源码里这一整段被 `#[inline(always)]` 之外的安全注释逐条标注，说明每个指针运算为什么在界内。

### 第七步：解码走 unpack_u8 与 unpack_u16 的镜像逻辑

`unpack` 是 `pack` 的镜像：单字节时 `data.as_ptr().add(bytestart).read()` 后调 `unpack_u8::<N>(raw, bitstart)`，本质是 `(byte >> bitstart) & mask::<N>()`，把目标位段移到低位再掩码；跨字节时读 `u16` 调 `unpack_u16::<N>(word, bitstart)`，是 `((word >> bitstart) as u8) & mask::<N>()`，靠先截成 `u8` 再掩码自然丢掉高位。解码出来的低 `NBITS` 位再交给 `Repr::decode` 解释成值：`Unsigned` 原样返回，`Binary` 做 `(raw << 1) - 1`。`get_unchecked` 把这个流程串起来，前后各有一条 `debug_assert` 检查下标在界内、缓冲长度等于 `Perm::bytes(len)`。

### 第八步：安全接口在入口挡住越界与非法值

对外的 `get(i)` 和 `set(i, value)` 是安全接口，各自先做 `i >= self.len()` 判断：越界返回 `IndexOutOfBounds { index, len }` 包装成 `GetError` / `SetError`，绝不读越界内存。`set` 还会先调 `Repr::encode(value)?`，编码失败就返回 `EncodingError`，且不写入——源码测试 `test_decode_into_length_mismatch_does_not_write_or_convert` 与位片示例都验证「失败时旧值保持不变」。换句话说，安全接口承担全部边界检查，unchecked 版本把检查责任交给调用方；热路径用 unchecked、边界用 checked，是这里一贯的分层。

### 第九步：批量解码 decode_into 一次搬一整组

逐条 `get` 虽通用但不快，`decode_into` 提供批量通道。它先校验 `output.len() == self.len()`，不等直接返回 `DecodeLengthMismatch`、且不写任何输出也不调转换闭包。然后用 `divisor = 1 << NBITS.trailing_zeros()` 算出能整除字节的最小组：`codes_per_block = 8 / divisor`、`bytes_per_block = NBITS / divisor`。例如 4 位时 divisor=4、每组 2 条码占 1 字节，3 位时 divisor=1、每组 8 条码占 3 字节。整组部分把字节拷进一个 8 字节的 `word`，用 `u64::from_le_bytes` 一次载入，再循环 `((word >> (i * NBITS)) & mask) as u8` 逐条取出；尾部剩余字节折进另一个 `u64` 同样处理。这个路径把「每码一次指针运算」压成「每组一次载入」。

### 第十步：reborrow 生成零拷贝视图

`BoxedBitSlice` 通过 `Reborrow` / `ReborrowMut` trait 提供 `reborrow()` / `reborrow_mut()`。实现取 `as_ptr()` / `as_mut_ptr()` 拿到裸指针，断言非空，用一个受生命周期 `'this` 约束的新 `SlicePtr` / `MutSlicePtr` 组装出借用视图。整个过程不复制任何字节，只是把同一个指针换个包装。这让「先分配一次拥有缓冲、再反复 reborrow 给量化器的 compress_into」成为可能——量化器拿到的是借用视图，写回的是同一块内存，调用方随后直接读拥有视图就能拿到结果。

### 第十一步：静态长度把视图压到 8 字节

当 `Len = Static<N>` 时，长度字段是一个零大小类型，`BitSlice<'static, 8, Unsigned, Dense, Static<128>>` 只剩一个指针，`size_of` 是 8 字节，而不是动态长度视图的 16 字节。`Option<BitSlice<...>>` 还能享受 niche 优化——非空指针被借用，所以 `Option` 不额外占空间，源码 `test_sizes` 断言 `size_of::<Option<BitSlice>>()` 同样是 16（动态）或 8（静态）。对海量小向量场景，省下的这 8 字节乘以向量数就是可观的缓存收益。

### 第十二步：两种排列共用一套读写骨架

值得强调的是，`BitSliceBase` 的 `get` / `set` / `new` 完全不知道排列细节，它们只调 `Perm::unpack` / `Perm::pack` / `Perm::bytes`。`Dense` 与 `BitTranspose` 各自实现这三个方法，就能无缝替换。`BitTranspose` 的 `pack` 先算块起点 `32 * (i / 64)`、字节起点 `block_start + (i % 64) / 8`、位 `i % 8`，然后对 4 个位平面各写一位；`unpack` 反过来把 4 个位平面的第 `bit` 位拼回一个 4 位值。这套「骨架固定、排列可插拔」的设计，是位片能同时服务二值量化（Dense 1 位）与球形量化（BitTranspose 4 位）的关键。

<figure class="wiki-viz" data-viz="diskann-bitslice-unpack-step" data-kind="step-machine" data-title="取第 n 个编码时从位偏移到字节偏移的换算推进"></figure>

## 一次操作里数据怎么变

下面以 3 位无符号码、写入第 5 条码为例，把一次 `set` 到 `get` 的数据流逐阶段列出。

| 阶段 | 输入 | 中间态 | 输出 |
|---|---|---|---|
| 定位 | 逻辑下标 i=5、NBITS=3 | `bitaddress = 15` | 位偏移 15 |
| 拆分 | 位偏移 15 | `bytestart=1`、`bytestop=1`、`bitstart=7` | 落在单字节 |
| 分支 | 起止字节相等 | 走 `pack_u8` 路径 | 不读第二字节 |
| 掩码 | mask=0x07、`bitstart=7` | `shifted_mask = 0x80` | 目标位是第 1 字节最高位 |
| 写入 | before、`value << 7` | 先清 `!0x80` 再或入 | 第 1 字节最高位写入 1 位 |
| 回读 | unpack_u8 | `(byte >> 7) & 0x07` | 低位得到 0 或 1 |
| 解释 | `Unsigned::decode` | 值 0 或 1 | 逻辑值 |

注意这个例子里第 5 条 3 位码只有 1 位落在第 1 字节、另 2 位跨到第 2 字节——按 `bytestop = (15 + 3 - 1)/8 = 17/8 = 2`，实际应走双字节路径。上表刻意停在拆分之前，正是要提醒读者：3 位码的下标 5 是一个典型的跨界案例，只有 4 位和 8 位这类能整除字节的位宽才常见单字节路径。真正的换算结果由 `bytestart != bytestop` 触发 `pack_u16`，一次读两个字节完成写入。

批量场景的变化更值得看：10 条 3 位码占 4 字节，`decode_into` 按 3 位一组 `codes_per_block=8`、`bytes_per_block=3`，前 8 条码由前 3 字节一次载入 `u64` 解出，后 2 条码由第 4 字节单独解。填充的 2 位始终留在尾部、不进入任何一条逻辑值。整个过程没有一次浮点运算，也没有动态分配。

再看编码侧的一次压缩：量化器拿到一个 `MutBitSlice<3, Unsigned>`，对第 0 条写 `set(0, 5)`，`encode` 先确认 5 在 `[0,7]` 内，再由 `Dense::pack` 算出 `bitaddress=0`、`bytestart=0`、`bytestop=0`、`bitstart=0`，走 `pack_u8::<3>`，把 5 的二进制 `101` 或进第 0 字节低三位。紧接着写第 1 条 `set(1, 6)`，位偏移是 3、`bitstart=3`，`0x07 << 3 = 0x38` 清出第 3 到 5 位再或入 `6 << 3`。两次写入只改同一个字节的不同位段，前一条的值分毫不动——这正是「先清掩码后或入」保证的局部性。到写第 5 条时位偏移 15、bitstart=7，`bytestop=(15+3-1)/8=2` 越过 `bytestart=1`，触发双字节路径，读者的直觉在这里最容易出错，也是这张数据流表要强调的转折点。

整个流程里长度与位宽始终不变：变的只有底层字节的若干位。`len()` 前后都是 10、`bytes()` 前后都是 4，调用方拿 `reborrow()` 生成的只读视图去解码，读到的就是刚写进去的值——零拷贝视图与按位寻址配合，才让量化器能在同一块缓冲上反复读写而不搬运数据。

## 关键取舍

**编译期位宽 vs 运行时灵活。** `NBITS` 做成常量泛型换来掩码折叠与零分支热路径，代价是不同位宽是不同的单态化类型，无法在同一个容器里混放不同位宽的码。量化器必须在编译期选定位宽——这对库来说合理，因为量化方案本身就是编译期决定的。

**紧凑存储 vs 跨界开销。** `Dense` 把位密实地排在一起，1 位和 8 位最省空间；但 3、5、6、7 位频繁跨字节，每次多读一个字节、多做一次 16 位掩码。4 位由于整除字节，成为兼顾压缩与速度的甜点位，这也是 `BitTranspose` 只实现 4 位的原因。

**通用接口 vs 批量快路径。** `get` / `set` 逐条安全但有检查与指针运算开销；`decode_into` 批量解码快，但要求输出长度严格相等、且只实现了 `Unsigned` 的 `Dense` 路径。调用方要在「通用但慢」和「快但受限」之间按场景选。

**安全接口 vs unchecked 热路径。** checked 版本挡住越界与非法值，适合构造与调试；unchecked 版本只在 debug 断言，适合量化器已经保证值域合法的批量写入。库把两者都暴露出来，责任边界写得很清楚。

## 边界与常见误解

**误解一：以为 `len()` 与 `bytes()` 是一回事。** 不是。`len()` 是逻辑码条数，`bytes()` 是物理字节数，二者通过 `div_round_up(NBITS * len, 8)` 关联；10 条 3 位码是 10 与 4，差得很大。混淆二者会把字节数当条数去遍历，读出垃圾。

**误解二：以为位宽是视图里的一个字段。** 不是。`NBITS` 是类型参数，不在结构体字段里，两个指针和长度相同、`NBITS` 不同的位片是不同类型。这也是它能零开销服务多位宽的前提。

**误解三：以为 `Unsigned<1>` 和 `Binary` 相同。** 不同。前者域是 `[0,1]`、解码原样返回；后者域是 `{-1,1}`、解码做 `(raw<<1)-1`。同为 1 位，值语义和距离公式都不一样。

**误解四：以为 `set_unchecked` 会检查值合法。** 不会。它只在 debug 下 `debug_assert`，release 下直接 `Perm::pack`；`Binary::encode_unchecked` 用 `clamp(0,1)` 会把越界负数静默当成 -1。合法性必须由调用方在量化阶段保证。

**误解五：以为填充位会被当成一条码。** 不会。`decode_into` 按最小字节对齐组处理，填充位只落在末组尾部、不进入任何逻辑值。但用错 `bytes()` 当 `len()` 时，越界读会把填充字节当数据。

**误解六：以为跨字节一定要对齐访问。** 不需要。`pack_u16` / `unpack_u16` 用 `read_unaligned` / `write_unaligned`，位片缓冲的起始地址不必按 2 字节对齐，这正是非对齐 16 位读写的用途。

**误解七：以为 `Static<N>` 只是省几个字节。** 不止。它把长度也变成编译期常量，让视图降到 8 字节并保留 niche 优化；对海量小向量，这是实打实的缓存收益，但代价是长度必须在编译期确定。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/bits/mod.rs` | `BitSlice` / `BoxedBitSlice` / `Unsigned` | 位片类型族与表示的对外出口 |
| `diskann-quantization/src/bits/slice.rs` | `BitSliceBase` / `Dense` / `BitTranspose` | 五参数结构、排列策略与读写骨架 |
| `diskann-quantization/src/bits/packing.rs` | `pack_u8` / `pack_u16` / `mask` | 单字节与跨字节的位打包解包 |
| `diskann-quantization/src/bits/length.rs` | `Dynamic` / `Static` / `Length` | 运行时与编译期两种长度形态 |
| `diskann-quantization/src/utils.rs` | `div_round_up` | 位宽乘条数向上取整到字节数 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace 上游，位切片与打包实现出处。
- [Bit packing（Wikipedia）](https://en.wikipedia.org/wiki/Bit_field)：把小整数密实打包进位流的通用概念与字节序问题。
- [Rust 常量泛型](https://doc.rust-lang.org/reference/items/generics.html)：`const NBITS: usize` 与单态化的语言层依据。

## 与主核 / AI 的关系

位切片给主核（多模态数据库内核 `engine/db/`）与 AI 工程带来的启示集中在五条。

1. **用类型参数承载不变量。** `NBITS` 编译期固定、`Length` 用 sealed trait 约束实现方，把「位宽合法」「长度不变」这类不变量交给类型系统。主核的页内定长记录、向量维度等常量也应尽量做成编译期契约，而不是在每个函数入口重复校验。

2. **同一骨架、可插拔布局。** `BitSliceBase` 固定读写流程，`Dense` / `BitTranspose` 只替换三个排列方法。主核的存储层要支持行存、列存、量化存多种布局时，可以照这个模式把「怎么寻址」抽成一个 trait，而不是复制整套访问代码。

3. **安全边界与热路径分层。** checked 与 unchecked 两套接口责任清晰：构造期挡非法值，热路径去掉重复检查。agent 系统批量写入向量码、缓存条目时，也应把校验集中在入口，让内循环保持无分支。

4. **让失败不改变状态。** `decode_into` 在长度不匹配时既不写输出也不调闭包，`set` 编码失败时保留旧值。主核的批量更新与 agent 的状态迁移都该遵循「校验失败即整体不落地」，避免出现半写状态。

5. **可观测性要能看到表示。** 1 位的 `Unsigned` 与 `Binary` 值语义不同，仅看位模式无法区分。主核与 agent 平台在暴露压缩数据时，必须把表示类型、位宽、排列策略作为元数据一并给出，否则「存储里到底是什么」这个问题无法从字节流本身回答——这正是系统视图相对于裸二进制优势的体现。
