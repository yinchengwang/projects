---
project: tantivy
feature: fastfield-bitpacked-random-access
title: fast field 的位压缩随机访问：min 加位宽，按下标直接取值
page_type: feature
schema_version: 2
refs:
  - path: columnar/src/column_values/u64_based/bitpacked.rs
    symbols: [BitpackedReader, BitpackedCodec, BitpackedCodecEstimator, num_bits]
  - path: columnar/src/column_values/u64_based/mod.rs
    symbols: [serialize_u64_based_column_values, load_u64_based_column_values, ColumnCodec]
  - path: columnar/src/column_values/stats.rs
    symbols: [ColumnStats, amplitude]
  - path: bitpacker/src/bitpacker.rs
    symbols: [BitPacker, BitUnpacker, get, get_range]
  - path: src/fastfield/readers.rs
    symbols: [FastFieldReaders]
---

# fast field 的位压缩随机访问：min 加位宽，按下标直接取值

## 先讲个场景

假设一个索引段里有 1000 万篇文档，每篇有一个 `price` 字段（以分计，取值在 100 到 9999 之间），另有一个 `timestamp` 字段。用户按价格区间筛选，或者按时间排序取前 20 条，或者对命中文档求平均价格。这些操作有一个共同要求：**给定 DocId，直接拿到这个文档的字段值**，而且要好几次、随机地拿，不能为了读第 500 万号文档而从头解压前 499 万个值。

倒排索引做不到这件事。倒排是词项到 DocId 列表的映射，回答了“哪些文档有这个值”，但“第 7 号文档的 `price` 是多少”这种提问方式需要另一套结构：**每个 DocId 一行、字段值一列**的列存。tantivy 把这个结构叫 fast field——名字来自 Lucene 的 doc values，意思是可以按需、低延迟地随机访问。

问题是列存如果按定长八字节存每个值，1000 万个值就是 80MB；而实际值域只跨了 0 到 9899 这约 9900 个取值，只需要 14 位就能表达。于是 `columnar` 里的 `BitpackedCodec` 做三件事：先减掉列最小值把值域锚在 0 附近、再按列内最大最小值的跨度算出足够表示所有值的**位宽**、最后把每个归一化后的值以这个位宽首尾相接地写进字节流。读的时候完全反过来：第 `idx` 个值的起始位是 `idx * num_bits`，从那个位偏移读一个 64 位机器字、右移、与掩码相与，再乘上步长加回最小值，答案就出来了。整个过程没有索引表、没有解压缓冲区、没有逐项查表。

这一页把这条路径拆开来看：头里到底存了什么、位流怎么排布、一次 `get_val` 经过哪几步、位宽从窄到宽的成本怎么变化，以及哪些地方并不是“位压缩列存”那么简单。

<figure class="wiki-viz" data-viz="tantivy-fastfield-bitpacked-header" data-kind="struct-layout" data-title="ColumnStats 头：min、gcd、跨度与行数"></figure>

## 一句话职责

`BitpackedCodec` 把一个已映射为 `u64` 的列写成“可变长 VarInt 统计头 + 连续位流”，`BitpackedReader::get_val(doc)` 以 O(1) 的位运算把第 `doc` 个值还原出来，中间不需要任何按 DocId 建立的索引。

## 机制是什么

### 两个视角：写入时定宽，读取时定址

位压缩的经典做法是按块分组（比如每 128 个值一组、每组各用自己的位宽），那样随机访问要先定位块头再解码。tantivy 这里对 u64 列走的是更直白的一条：**整列一个位宽**，由 `ColumnStats` 的 `amplitude() / gcd` 决定；所有值连成一条没有对齐间隙的位流。这换来极简的寻址公式，代价是位宽被整列的最大值撑大——这也是为什么后面还有 `Linear` 与 `BlockwiseLinear` 两种编解码器参与浮动选择。

### 为什么用 min 而不是直接存原值

`timestamp` 列的取值可能是 `1700000000` 这样的秒级时间戳，任意相邻两个数的差异虽小，绝对值却很大。若直接对原值算位宽，`compute_num_bits(max_value)` 会给到 31 位，几乎等于原样存 `u32`。换成 `compute_num_bits(max_value - min_value)` 之后，只要列里时间的跨度是几天（约 60 万秒），位宽就降到 20 位。读取时把 `min_value` 乘回、加回即可——`min_value` 在头里只存一份。

### gcd 归一化

`ColumnStats` 里还有一个 `gcd`，是每个元素减去最小值后这些差值的最大公约数。价格以分为单位、实际都取整数元时，差值全是 100 的倍数，`gcd` 就是 100，位宽从 14 降到 7。写入时每个值先减 `min_value` 再除以 `gcd`；读取时反着来：`min_value + gcd * unpacked`。这也是 `BitpackedReader::get_range` 里 `gcd == 1 && min_value == 0` 时跳过还原循环的优化依据。

### 谁在用这个 reader

`columnar/src/column_values/u64_based/mod.rs` 里的 `load_u64_based_column_values` 先读首字节得到 `CodecType`（`Bitpacked = 0`、`Linear = 1`、`BlockwiseLinear = 2`），再分派到对应 `ColumnCodec::load`。当三段都参与估算时，`serialize_u64_based_column_values` 会对每个候选 codec 调 `estimate` 取字节数最小者——所以“位压缩列存”这个说法要收窄一点：它是 u64 列的三种候选编码之一，由数据形态决定是否被选中；而 `columnar` 之上还有字典编码、多值、可选列等另一层结构，`BitpackedCodec` 只负责一层数值序列。

<figure class="wiki-viz" data-viz="tantivy-fastfield-bitpacked-layout" data-kind="array-segments" data-title="按 DocId 排列的位流：每个值恰好占 num_bits 位"></figure>

## 数据结构长什么样

先看写入头。`ColumnStats` 在 `stats.rs` 里是四个 `u64`，但序列化时并不写成四个定长字段，而是四个 VarInt：

| 顺序 | 序列化内容 | 说明 |
|---|---|---|
| 1 | `VInt(min_value)` | 列的最小值，原样存 |
| 2 | `VInt(gcd)` | 差值的最大公约数，非零；为 0 时反序列化直接报错 |
| 3 | `VInt(amplitude / gcd)` | 跨度除以步长，解码时乘回 `gcd` 得到 `max_value - min_value` |
| 4 | `VInt(num_rows)` | 行数，即这个列的 DocId 数 |

`ColumnStats::amplitude` 就是 `max_value - min_value`。`stats.rs` 的单元测试里有一条：`min=1, gcd=3, max=3001, num_rows=10` 序列化后正好 5 字节——四个数的 VarInt 都只占一字节。**位宽并不单独存在头里**：`BitpackedCodec::load` 反序列化出 `stats` 后调用 `num_bits(&stats)`，即 `compute_num_bits(stats.amplitude() / stats.gcd)` 现算出来；`BitpackedCodecEstimator::estimate` 也调同一个函数，保证写入时的估算与读取时的解码一致。

再看读取侧的 `BitpackedReader`，它只有三个字段：`data: OwnedBytes`（统计头之后的位流，已经在 `load` 里 `advance` 掉头部的字节）、`bit_unpacker: BitUnpacker`、`stats: ColumnStats`。`BitUnpacker` 两个字段 `num_bits: usize` 与 `mask: u64`——掩码在 `new(num_bits)` 时算好：`num_bits == 64` 时是 `!0u64`，否则 `(1u64 << num_bits) - 1`。`load` 阶段还会按位宽把 `BitpackedReader` 特化成 `BitpackedReader<const NUM_BITS>` 的若干实例，`1..=8`、`16`、`20`、`24`、`32`、`64` 有专属常量，其余共用 `u8::MAX` 哨兵走通用路径——这是让编译器把位宽当编译期常量优化掉的写法。

位流本身的排布：第 `idx` 个值占第 `idx * num_bits` 到 `idx * num_bits + num_bits - 1` 位，低位在前（小端）。`BitPacker::write` 用一个 64 位的 `mini_buffer` 把每个值左移到当前已写的位数上，写满 64 位就 `to_le_bytes` 落盘；一个值跨过 64 位边界时它把自己拆成两半：先填满低位缓冲并落盘，再把剩余的高位放回 `mini_buffer`。`close` 调用 `flush`，把尾部不足 64 位的部分按 `div_ceil(8)` 截成需要的字节斜着写出。因此位流的长度精确等于 `(num_rows * num_bits).div_ceil(8)` 字节，没有按项对齐的填充。

**数据分三层看。** 第一层是列内的统计头 `ColumnStats`，四个 VarInt 写完即止，`BitpackedCodec::load` 读完它就把数据游标推进到位流的起点；第二层是位流本身 `OwnedBytes`，长度由 `num_rows × num_bits` 向上取整到字节，没有任何按值对齐的填充，也没有任何偏移表；第三层是内存里的 reader，`BitpackedReader` 持有 `data`、`bit_unpacker`、`stats` 三个字段，其中 `BitUnpacker` 存 `num_bits: usize` 与预计算的 `mask: u64`（`num_bits == 64` 时取 `!0u64`，否则 `(1u64 << num_bits) - 1`）。三层里只有头是变长的，位流与 reader 的布局都由头的四个数唯一决定。

**把三个字段和取值公式对上。** `get_val` 的三行式里，`stats.min_value` 来自头，`stats.gcd` 来自头，`unpacker().get(doc, &self.data)` 用的是数据区；`doc` 不经过任何查表，直接作为乘数的乘数进入位地址。`BitpackedReader` 还在 `load` 之后被 `bitpacked::load::<T>` 按 `bit_unpacker.bit_width()` 特化成一组带 `const NUM_BITS` 的实例，位宽 `1..=8`、`16`、`20`、`24`、`32`、`64` 有专属常量，其余共用 `u8::MAX` 哨兵走通用路径，编译器因此能把掩码与移位量当成立即数。

**同一列在更高层的包装。** `FastFieldReaders` 提供 `u64`、`i64`、`f64` 等按类型取列的方法；字符串走字典编码列，先把字节映射成字典里的序号再取序号，缺失值走可选列索引，多值字段另有列索引把 DocId 映射到值区间。`BitpackedCodec` 只负责最底下的“一个 u64 值一个位置”，上层三种包装各有自己的索引结构，遇到它们时不要套用本页“没有索引”的结论。

## 怎么实现的

### 写入：两遍扫描，先估算再落盘

`serialize_u64_based_column_values` 是 u64 列的统一入口。第一遍 `for val in vals.boxed_iter()` 把每个值 `to_u64()` 后喂给 `StatsCollector`，同时喂给每个候选 codec 的 `estimator.collect`。`BitpackedCodecEstimator::collect` 是空实现——它不需要额外状态，因为位宽只由 `ColumnStats` 决定，而 `StatsCollector` 已经记下了 min、max、gcd。`estimate` 返回 `stats.num_bytes() + (num_rows * num_bits).div_ceil(8)`：头部 VarInt 的字节数加上位流字节数。

选择发生在 `min_by_key(|(num_bytes, ..)| *num_bytes)`。只有 3 种 codec 都估算失败才会报 `No available applicable codec`。选中后写出 1 字节 `codec_type`，再调 `best_codec_estimator.serialize(&stats, &mut vals.boxed_iter()...)`——这是第二遍迭代。`BitpackedCodecEstimator::serialize` 先 `stats.serialize(wrt)` 写四个 VarInt，然后创建 `BitPacker` 和一个 `DividerU64::divide_by(stats.gcd.get())` 除法器（避免每个值做一次硬件除法），循环里 `bit_packer.write(divider.divide(val - min_value), num_bits, wrt)`，最后 `close`。

### 加载：读头、爬山、特化

`BitpackedCodec::load(mut data)` 先 `ColumnStats::deserialize(&mut data)`。注意 `OwnedBytes` 作为 `Read` 时会推进自身偏移，所以 deserialize 结束后 `data` 正好指向位流的第一个字节。随后 `num_bits(&stats)` 算出位宽、`BitUnpacker::new(num_bits)` 建立掩码，构造 `BitpackedReader`。`bitpacked::load::<T>` 拿到这个 reader 后按 `reader.bit_unpacker.bit_width()` 做 `match` 特化，再经 `map_column_values` 套上一层单调映射还原成调用方要的字段类型（例如 `i64` 时间戳、`f64` 浮点）。

### 取单个值：get_val 的位运算

`BitpackedReader::get_val(doc)` 一行：

```
self.stats.min_value + self.stats.gcd.get() * self.unpacker().get(doc, &self.data)
```

而 `unpacker()` 在 `NUM_BITS` 为特化常量时直接 `BitUnpacker::new(NUM_BITS)`，否则返回保存的实例。真正的机器指令落在 `BitUnpacker::get` 里，有五步，全部是寄存器运算加一次 8 字节内存读：

1. `addr_in_bits = idx * num_bits`，得到该值所在的精确位地址；
2. `addr = addr_in_bits >> 3`，定位到包含它的字节；
3. `bit_shift = addr_in_bits & 7`，算出它在该字节里的位偏移；
4. 从 `data[addr..addr+8]` 按小端拼成 `u64`，右移 `bit_shift` 位；
5. 与 `mask` 相与，得到去掉高位的裸值。

边界处理：若 `addr + 8 > data.len()`（最后一个值靠近位流尾部，后面不足 8 字节仍可读），走 `get_slow_path`，只读剩余字节。位宽为 0（整列同值）时 `get` 直接返回 0，`BitpackedReader::get_range` 则直接 `output.fill(min_value)` 而完全不解码。

<figure class="wiki-viz" data-viz="tantivy-fastfield-bitpacked-read" data-kind="step-machine" data-title="get(idx)：乘法定位、单次 8 字节加载、移位掩码、乘加还原"></figure>

### 为什么一次加载够：8 字节窗口覆盖一个值

`num_bits` 最大有效值在 `BitUnpacker::new` 里有断言：`assert!(num_bits <= 56 || num_bits == 64)`，注释写明“57..63 位的值被禁止”，因为实现依赖一次未对齐的 8 字节读。一个值从字节内任意位偏移开始最多 64 位宽，加上最多 7 位的前导偏移，需要 71 位才可能跨 9 字节——但 `num_bits <= 56` 时最坏 56 + 7 = 63 ≤ 64 位，稳落在一次 8 字节读内；`num_bits == 64` 时起始偏移必为 0，硬对齐，同样一次读够。57 到 63 位这个“会跨过 8 字节边界又没对齐到字节”的区间被直接禁掉，代价是浪费了几档位宽，换来热循环里无分支的单次加载。

### 批量读取：把单值公式从奇偶变体里省掉

`BitPacker` 不止有单值 `get`。`BitUnpacker::get_range` 对连续区间解码：先检查末尾是否离数据尾部不足 8 字节，不足就退化成逐值调 `get`；否则走优化路径——`num_bits <= 14` 或 `== 16` 时一次加载解 4 个值，`<= 28` 或 `== 32` 时一次加载解一对，而输出长度正好是 64 且 `num_bits <= 8` 时一次加载解 8 个。这里的拆分依据是“前导偏移 7 位 + 一组值正好放进 64 位”：7 + 4×14 = 63、7 + 2×28 = 63、7 + 8×7 = 63。这个 64 值一组的形态正对应聚合列源里的 `COLLECT_BLOCK_BUFFER_LEN`。

### 整列与块的区分：别把这里和 postings 的位打包混起来

postings 的 `compress_block_unsorted` 是 128 个文档一块、块内各用自己的位宽，块与块之间靠 skip 索引跳；那里的“位打包”服务于顺序扫描与块级跳过。fast field 的 u64 `BitpackedCodec` 是整列统一位宽、直接乘法寻址，没有块头也没有跳表。另一个容易混淆的是 `Linear` 系编码器：同样调用 `BitPacker`/`BitUnpacker`，但它存的不是减去 `min_value` 的差值，而是“与拟合直线的偏差”（`LinearReader::get_val` 是 `line.eval(doc).wrapping_add(bitpacked_diff)`），位宽由最大最小偏差决定，对时间戳这类近似单调的列通常比纯 bitpacked 更窄。

### 解码后的类型还原

`BitpackedReader<u64>` 的 `get_val` 返回 `u64`，但业务字段可能是 `i64`、`f64` 或 `DateTime`。路径是 `monotonic_map_column`：把 `u64` 经过 `StrictlyMonotonicMappingInverter::from(...)` 的逆映射还原成目标类型 `T`。约定是这些类型都存在单调的 `MonotonicallyMappableToU64` 双向映射，使得“按 u64 比较大小”与“按原类型比较大小”同序——范围查询正是利用这一点直接把 `[lo, hi]` 映射成 u64 区间，再在 `BitpackedReader::get_row_ids_for_value_range` 里把区间先逆变换成位流里的裸值区间，交给 unpacker 去匹配。

### 范围查询为什么要逆变换

`transform_range_before_linear_transformation` 把外部值域 `[start, end]` 变成位流里的裸值范围：先都 `saturating_sub(min_value)`，再把下界向上取整除 `gcd`、上界向下整除 `gcd`——因为只有 `min + gcd * k` 才可能出现在列里。变换后的区间交给 `bit_unpacker.get_ids_for_value_range`，即逐值比较并收集命中的 DocId。这是纯函数，不依赖任何索引。

## 一次操作里数据怎么变

先看写入侧的状态变化。五个值 `[300, 100, 500, 200, 600]` 进入 `serialize_u64_based_column_values`：`StatsCollector` 逐个收值，`min_value` 从 `u64::MAX` 降到 100，`max_value` 升到 600，`gcd` 在差值的最大公约数上收敛到 100，`num_rows` 累加到 5；随后 `BitpackedCodecEstimator::estimate` 拿到 `ColumnStats`，算 `amplitude = 500`、`500 / 100 = 5`、`compute_num_bits(5) = 3`，报出头部 4 字节（四个 VarInt 各占一字节，值都小于 128）加位流 `(5 × 3).div_ceil(8) = 2` 字节，共 6 字节。与另外两个候选 codec 的估算比较后，如果它最小就被选中。

| 步 | 动作 | 值 / 状态 | 本步改了什么 |
|---|---|---|---|
| 1 | `StatsCollector` 扫五个值 | min=100, max=600, gcd=100, rows=5 | `amplitude`=500 |
| 2 | `num_bits` | `amplitude / gcd`=5，`compute_num_bits(5)`=3 | 每个值 3 位 |
| 3 | `estimate` | 头 4 字节 + 位流 2 字节 | 估算 6 字节，参与选型 |
| 4 | `serialize` 逐值归一化 | 300→2, 100→0, 500→4, 200→1, 600→5 | 每个差值除 `gcd` |
| 5 | `BitPacker` 拼流 | `010` `000` `100` `001` `101` 低位在前连成 15 位 | `mini_buffer` 按 64 位推进，`flush` 写出 2 字节 |
| 6 | `load` | 读四个 VarInt 重建 `stats`，`num_bits`=3，`mask`=0b111 | `data` 游标推进到头之后，指向位流字节 |
| 7 | `get_val(2)` | `bit_addr`=6，`addr`=0，`bit_shift`=6，右移得 `0b100`=4 | `100 + 100 × 4` = 500 |

读取侧看不到中间解压数组：每一次 `get_val(doc)` 都从 immutable 的 `OwnedBytes` 重新算位地址，取完即算完。`get_range(start, output)` 对连续区间也只是把 `output` 填好，再把每个值做一次 `min + gcd × x` 的还原（`gcd == 1` 且 `min == 0` 时跳过）。

把上面的第 6、7 步展开成内存上的动作：加载完成后，`BitpackedReader` 的三个字段分别是 `data`（已推进到头之后的 2 字节位流）、`bit_unpacker`（`num_bits = 3`、`mask = 0b111`）、`stats`（`min_value = 100`、`gcd = 100`、`num_rows = 5`）。调用 `get_val(2)` 时这些字段一个都不变，变化的只是局部变量：`addr_in_bits` 从 `2 × 3 = 6` 开始，`addr = 6 >> 3 = 0`，`bit_shift = 6 & 7 = 6`；`data[0..8]` 被按小端拼成一个 `u64`，右移 6 位再与 `0b111` 相与得到 `0b100 = 4`，最后 `100 + 100 × 4 = 500`。整个调用不写任何共享状态，因此多个线程可以同时对同一个列做 `get_val`。若改成 `get_val(3)`，只会多出一次独立的地址计算：`3 × 3 = 9`、`addr = 1`、`bit_shift = 1`，同样是常数步数；若取的是常量列（位宽为 0），连这次加载也不需要，直接回填 `min_value`。

再看范围查询在这种列上的状态流。准备阶段先从调用方给出的外部值域算出位流里的裸值区间：`transform_range_before_linear_transformation` 把上下界都减 `min_value`（饱和减法，低于最小值时落到 0），下界向上除以 `gcd`、上界向下除以 `gcd`，得到只包含 `min + gcd × k` 形式的闭区间；区间为空则直接返回空结果。扫描阶段由 `BitUnpacker::get_ids_for_value_range` 对请求的 `doc_id_range` 逐个解出裸值并与这个区间比较，命中就把 DocId 推进 `positions`。这一过程不改列数据、也不建临时索引，结果只写进调用方提供的输出向量。

## 关键取舍

**固定位宽的简单换空间宽松。** 整列一个位宽意味着只要有一个离群大值，所有值都按它的位宽付钱。`[100, 200, 300, 50000]` 这种列 `gcd`=100、跨度 49900，位宽 9 位，前三个只需 2 位的值也被撑到 9 位。缓解办法不在 `BitpackedCodec` 内部，而在候选机制里：`Linear` 与 `BlockwiseLinear` 用拟合线残差编码，异常点只撑大残差而不是整列跨度，`estimate` 比较后若更小就会被选中。需要“每块自己的位宽”的严格分块，则要去 postings 那边或更上层的字典编码里找。

**没有块索引，也没有解压缓冲。** `get_val(doc)` 直接算地址，若干次读可以完全独立、乱序。批量读用 `get_range` 按连续区间解码，同样没有中间缓存。代价是当访问模式是顺序全扫时，它不做向量化解压；`get_range` 的 4/8 值分块只是让一个 64 位加载覆盖更多值，并不产生压缩后的批量跳读。

**位宽禁掉 57..63。** 上文已述，这是为了保住“一次 8 字节未对齐读覆盖任意起点的单个值”。超出 56 位要么走特化的 64 位路径（若位宽正好 64），要么由 `compute_num_bits` 给出使整个编码不适用/更多位的估算；对常见数值字段几乎没有影响，对自定义 57 位宽的场景是硬边界。

**未对齐读要求字节窗口。** `get` 的快速路径前提是 `addr + 8 <= data.len()`；同一个列在文件尾部时，最后一个值之后没有 8 字节，前几个值也可能落在“距尾部不足 8 字节”的窗口里，因此由 `get_slow_path` 逐字节兜底。理解这一点能解释为什么 `estimate` 不需要为尾部补 7 字节对齐：位流就是按位紧排的。

<figure class="wiki-viz" data-viz="tantivy-fastfield-bitpacked-widthcurve" data-kind="curve-plot" data-title="位宽、每次取值、整列空间：三者随跨度如何变化"></figure>

## 边界与常见误解

**误解一：“fast field 的位压缩随机访问就是多级 bitpack 格式”。** 在 `columnar` 的 u64 路径里，32 位及以下的整数常走 `BitpackedCodec`：整列一个位宽、乘法寻址；但同一枚举 `CodecType` 下还有 `Bitpacked`、`Linear`、`BlockwiseLinear` 三种 u64 编解码器，并由字节估算选出；更大的整数（如 `u128`）和需要字典的字符串列走的是另一套基于字典/块的编码。这页的“位压缩”特指 `BitpackedCodec` 那条路径。

**误解二：“位压缩列存只用几位存储”直到位宽 32 都能随意取。** `BitUnpacker::new` 的断言只接受 `num_bits <= 56` 或 `== 64`，57..63 会被拒绝；但这不妨碍核算 4 到 32 位的空间与寻址成本——在 4 到 32 区间上乘法寻址都成立，32 位正好是常见 `u32` 字段的天然宽度。

**误解三：“所有字段都靠 fast field 随机取”。** 只有 schema 里声明 `FAST` 的字段才有列存；`TextField` 默认不产生 fast field。且 `FastFieldReaders` 这一层是按列名取列，字符串与数值、可选（缺失）列与多值列各有包装，最终才落到 `ColumnValues` 的 `get_val`。字符串列不在本页的位流里：它先由字典把字节映射成序号，序号列才可能走 `BitpackedCodec`。

**误解四：“读一个值一定要解压整块”。** `BitpackedCodec` 没有块与解压；一次 `get_val` 是“乘法算位地址 + 一个 8 字节加载 + 移位掩码 + 乘加”。开销是常数级，与列长无关。`get_range` 的批量分块也不是解压缓冲，它只是把若干值在一次 64 位加载里一起取出。

**误解五：“位流字节数直接等于值数 × 位宽 / 8”。** 最后不足 8 位的部分按 `div_ceil(8)` 补齐到字节，而且头部还有四个 VarInt 与一节 codec 标记字节。估算必须把三者都算上：`ColumnStats::num_bytes()`、`(num_rows × num_bits).div_ceil(8)` 与 1 字节 `CodecType`。

**典型边界：空列与全常量列。** 空列 `num_rows = 0`，位宽 `compute_num_bits(0) = 0`，位流长度为 0；全常量列 `amplitude = 0` 同样位宽为 0，`get_val` 只需读头里的 `min_value` 而无需触碰位流，读取立即返回。这也是 `BitpackedReader::get_range` 里 `if NUM_BITS == 0 { output.fill(min_value); return; }` 的分支。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| [bitpacked.rs](D:/opensource-repos/search/tantivy/columnar/src/column_values/u64_based/bitpacked.rs) | `BitpackedCodec` / `BitpackedReader` / `BitpackedCodecEstimator` | 编解码器、reader、估算器三件套 |
| [mod.rs](D:/opensource-repos/search/tantivy/columnar/src/column_values/u64_based/mod.rs) | `serialize_u64_based_column_values` / `load_u64_based_column_values` / `ColumnCodec` | 三种 u64 codec 的选择与分派 |
| [stats.rs](D:/opensource-repos/search/tantivy/columnar/src/column_values/stats.rs) | `ColumnStats` | min、gcd、行程、行数的 VarInt 序列化 |
| [bitpacker.rs](D:/opensource-repos/search/tantivy/bitpacker/src/bitpacker.rs) | `BitPacker` / `BitUnpacker` | 位打包写入与 O(1) 未对齐读取 |
| [readers.rs](D:/opensource-repos/search/tantivy/src/fastfield/readers.rs) | `FastFieldReaders` | fast field 列入口 |
| [linear.rs](D:/opensource-repos/search/tantivy/columnar/src/column_values/u64_based/linear.rs) | `LinearReader` | 对比：拟合线加残差位打包 |

## 参考

- [Tantivy 仓库中的 columnar 位打包编解码器](https://github.com/quickwit-oss/tantivy/blob/main/columnar/src/column_values/u64_based/bitpacked.rs)
- [BitPacker / BitUnpacker 的位读取实现](https://github.com/quickwit-oss/tantivy/blob/main/bitpacker/src/bitpacker.rs)

## 与主核 / AI 的关系

tantivy 是检索系统的主核，fast field 是“结构化过滤与排序”那一半的底座。在线检索里，按数值范围过滤、按字段排序取 Top-K 都依赖它；本页讲的位压缩随机访问保证“取第 k 篇的价格”是常数操作，不必回读文档存储。在 AI 应用的检索与推荐里，常需要按标签、时间、价格这类结构化条件先筛一遍再做排序，或者对召回的候选按数值特征重排，这类路径背后都是 fast field；而它按字段定宽编码的思想与向量索引里为压缩存储做量化是同一个思路——用更少的位表示数值、换更小的内存足迹，代价是精度与偶发的位宽浪费。
