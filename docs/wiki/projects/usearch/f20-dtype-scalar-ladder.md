---
project: usearch
feature: dtype-scalar-ladder
title: dtype_t 标量阶梯：从 f64 到 u1x8
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/types.hpp
    symbols: [dtype_t, dtype_name, dtype_named, dtype_bits, dtype_bytes, f64_k, u1x8_k]
  - path: include/usearch/dense/types.hpp
    symbols: [nk_dtype_of, packed_bytes, rows_view_t]
  - path: src/dense_kits.hpp
    symbols: [dense_ladder_dtypes_t, dense_dtypes_t, dtype_list, kept_dtypes]
  - path: src/dense_index.cuh
    symbols: [with_variant, refuses_geometry]
---

# dtype_t 标量阶梯：从 f64 到 u1x8

## 先讲个场景

你手上有一批上千万条的嵌入向量，准备建一个图索引。第一件事不是想图怎么连，而是决定"每一维用一个什么东西来存"。同一个引擎既能把每维存成 8 字节的双精度浮点，也能把它压到 1 位——一字节装下八个维度。这两个决定的差距不是一点点：一百万维的库，前一种吞掉几百兆，后一种只需三十分之一。精度当然也跟着掉，从几乎无损一路掉到只能表达"这一位是 0 还是 1"。

USearch 把这一串选择做成一个枚举 `dtype_t`，从最宽的 `f64_k` 一路排到最窄的 `u1x8_k`，中间有 `f32`、`bf16`、`f16`、四种八位浮点、有符号与无符号整数，以及两种半字节打包家族。选哪个标量是构造期的一次决定：它同时定下每行占多少字节、距离核用哪一套、检查点里写什么类型标记。这一页讲清楚这条阶梯怎么排、每往下一档牺牲了什么、以及一个"本构建没编译"的标量在什么时候被挡下来——读完你会明白，量化阶梯不是一组松散的选项，而是一条按字节卖精度的连续刻度。

## 一句话职责

`dtype_t` 是 USearch 侧统一的存储标量词表：`dtype_bits` 给出每维占位，`dtype_name` / `dtype_named` 在词表与 interchange 头里的字符串之间来回翻译，构建期再由 `dense_ladder_dtypes_t` 与 `dense_dtypes_t` 把这条阶梯裁成"本构建真正编译了哪些标量"，交给 `with_variant` 在构造索引时逐档校验。

## 机制是什么

### 一套词表，四种身份

同一个标量在一次构造里会以四种形式出现：interchange 头与命令行里的字符串、`dtype_t` 枚举成员、NumKong 的 `nk_dtype_t`、以及最终选中的内核变体。这四者是同一个决定的不同投影，不是四份要分别维护的配置。`dtype_name` / `dtype_named` 负责字符串与枚举互转，`nk_dtype_of` 负责枚举到 NumKong 类型的翻译，构建期清单与 `with_variant` 负责从类型走到内核。把身份收敛到一处，是"换标量不用改图代码"这个承诺能成立的前提——每一层只认这一种身份，不需要额外配置来对齐。

### 编译期阶梯与运行期清单

理解这条阶梯要分清两层。枚举 `dtype_t` 是编译期就完整存在的词表——无论构建怎么配，`f64_k` 到 `u1x8_k` 的所有成员都在那里，`dtype_name` 能把它们全部翻成字符串。但"本构建真正能用的标量"是一张运行期可查询的清单 `dense_dtypes_t`，它由 `kept_dtypes` 按编译宏过滤生成。两层分离带来一个好处：解析层永远认识完整的词表，所以一个没编译的标量也能被正确识别、给出精确的错误原因，而不是在解析阶段就含糊地变成 unknown。用户能从报错里看到"这个标量本构建没编译"而不是"这个标量不认识"，修复方向一目了然。

### 一条按宽度排序的枚举

`dtype_t` 定义在 `include/usearch/utilities/types.hpp`，是一个 `enum class dtype_t : u32_t`。注释把它的定位写得很清楚：它是"USearch 侧的词表"，读取器把 interchange 格式里的各种拼写解析成它。枚举的成员从 `unknown_k = 0` 开始，然后按族分组、由宽到窄排列：浮点族 `f64_k`、`f32_k`、`bf16_k`、`f16_k`、`e5m2_k`、`e4m3_k`、`e3m2_k`、`e2m3_k`；有符号整数族 `i64_k` 到 `i4x2_k`；无符号整数族 `u64_k` 到 `u1x8_k`；此外还有不透明位、键与文本族。这条顺序不是随意的——同一族内越往后越窄，读者一眼就能看出"精度换容量"的方向。

### 每维占位：dtype_bits 与 dtype_bytes

`dtype_bits` 是一张 switch：64 位的有 `f64/i64/u64/b64` 返回 64，32 位的返回 32，16 位的 `bf16/f16/i16/u16` 返回 16，八位的四种 FP8 与 `i8/u8` 返回 8；`i4x2_k` 与 `u4x2_k` 返回 4，因为它们把两个四位值塞进一个字节；`u1x8_k` 返回 1，因为它把八个一位值塞进一个字节。名字里的 `x2`、`x8` 正是"一个存储单元装几个逻辑维度"的意思——`dtype_bits` 数的是**逻辑元素**的位宽，不是物理字节。`dtype_bytes` 则只把 8 的整数倍换算成字节，打包家族与 unknown 返回 0：因为它们没有"每元素独占的整字节"。这个 0 不是错误，恰恰是"这一档不能按字节寻址单个维度"的忠实表达。

### 字符串是这条阶梯的入口

外部传来的是字符串——C ABI、检查点头、配置文件里写的都是 `"f32"`、`"u1x8"` 这样的拼写。`dtype_name` 把枚举成员翻回规范字符串，`dtype_named` 做反向解析：匹配到就返回对应成员，任何不认识的名字一律返回 `unknown_k`。这两个函数是成对的（注释写明 "the reverse of dtype_name"），所以 interchange 头里写什么、用户命令行传什么，最终都收敛到这条枚举上。没有字符串能被静默解释成别的标量——认不出就是 unknown，这是后面所有拒绝逻辑的起点。

### 从占位到容量：packed_bytes

知道每维几位之后，一整行的字节数就好算了。`dense/types.hpp` 里的 `packed_bytes(dtype, count)` 返回 `divide_round_up(nk_dtype_bits(dtype) * count, 8)`——按逻辑位数乘维度数，再向上取整到整字节。对打包家族来说，这个向上取整就是"最后不足一字节的几位也占一整字节"；对字节对齐的标量来说，它就是普通的位数换算。距离核取数、检查点写列、暂存区 sizing 都走这个函数，所以"这一行到底多少字节"在全仓只有一个算法，不会出现某个地方按 8 位算、另一个地方按 1 位算的错配。

### 阶梯不是全都要：构建期裁剪

枚举列的是"语言能表达的全部标量"，但一次具体的构建未必为每一种都编译了内核。`src/dense_kits.hpp` 定义了 `dtype_list`——一个编译期的 dtype 清单，带 `index_of` 查表；`dense_ladder_dtypes_t` 是"全部稠密存储标量"的清单，按变体枚举的顺序排；`dense_dtypes_t` 则是用 `kept_dtypes` 按构建宏 `dense_dtypes_compiled_k` 过滤后的清单。`kept_dtypes` 逐个检查 `member_compiled(mask_, usearch_scalar_of(next_))`：这一档在本构建里编译了就留下、没编译就跳过。于是同一份源码，不同构建选项会得到不同长度的阶梯——这是"二进制体积与支持档位一起决定"的编译期一手。

<figure class="wiki-viz" data-viz="usearch-dtype-ladder-matrix" data-kind="matrix-grid" data-title="标量类型、每维占位与取值范围的对应矩阵"></figure>

## 数据结构长什么样

### dtype_t 的分组布局

把 `dtype_t` 摊开看，它是一个扁平枚举，但注释用空行与注释把成员分成五族。第一族是浮点，宽度从 `f64_k` 递减到 `e2m3_k`——注意四种 FP8 夹在 f16 之后、整数之前，它们是"八位但仍是浮点"的中间档。第二族是有符号整数，从 `i64_k` 到打包的 `i4x2_k`。第三族是无符号整数，从 `u64_k` 到最窄的 `u1x8_k`。第四族是不透明位 `b128_k` 到 `b8_k`，第五族是 `uuid_k` 与 `utf8_k`。USearch 侧的量化阶梯只用前三族的数值类型；后两族服务于 interchange 的键与文本，不参与距离计算。这一页聚焦前三族。

### 取值范围由位域切分决定

每往下一档，"能表示多少不同的值"与"能表示多大的值"同时缩水。`bf16` 保留与 f32 同宽的指数、砍掉尾数，于是范围几乎不变而精度降到两三张十进制有效位——嵌入向量动辄几万维，单点精度损失被维度摊薄，所以它是默认存储标量。与之相对，`f16` 把尾数加回来，精度更好但指数只剩五位，量级一超过六万多就溢出成无穷。`e4m3` 与 `e5m2` 是两种八位浮点：前者四位指数三位尾数，精度好但范围窄；后者五位指数两位尾数，范围大但更粗。`e3m2`、`e2m3` 继续往"少位指数"方向切分，换来的是更细的相对精度。整数族里 `i8` 能表示 -128 到 127，`u8` 是 0 到 255，`i4x2`/`u4x2` 每维只剩十六级，而 `u1x8` 每维只有 0 和 1 两级。位宽即精度的刻度，在这里是字面意义上的"一位一位往下减"。

### 打包家族的"一个字节装几个维度"

`i4x2`、`u4x2` 名字里的 `x2` 与 `u1x8` 里的 `x8`，是理解这条阶梯的关键。一个字节有八位：四位打包把两个维度塞进一字节（`x2`），一位打包把八个维度塞进一字节（`x8`）。`dtype_bits` 对它们分别返回 4 和 1，说的就是**逻辑维度**的位宽；`dtype_bytes` 返回 0，说的是它们**没有独占整字节**。距离核在读这种行时，先用移位与掩码把一个字节拆成多个维度，再升宽到能累加的整型。这也解释了为什么 `packed_bytes` 要向上取整——维度数不是每字节维度数的整数倍时，尾巴那几个维度仍占一整字节。

### rows_view_t：标量跟着行一起走

取数时的类型信息不丢。`dense/types.hpp` 的 `rows_view_t` 是一个轻量视图，字段有 `start`（字节起点）、`rows`、`columns`、`stride`、`dtype`（一个 `nk_dtype_t`）。`dtype` 字段就是这一批行的标量身份，随着视图在算子之间传递。`holds<scalar_type_>()` 判断这份视图能否就地当成某种标量看（要求 dtype 相同且 stride 非零）；`as<scalar_type_>()` 在 `holds` 成立时把它转成带类型的矩阵视图。一个"存储标量不同但维度相同"的查询进来，靠的就是这个 dtype 字段识别差异——它不假设所有行都是 f32，而是让每批行自带类型标签。

### 构建期清单 dtype_list

`src/dense_kits.hpp` 的 `dtype_list<dtypes...>` 是编译期清单：`size_k` 是元素个数，`dtypes_k` 是一个 `std::array`，`index_of(dtype)` 线性查表、找不到返回 `size_k`。`dense_ladder_dtypes_t` 把全部稠密标量按顺序列进去，`dense_dtypes_t` 是过滤后的子集。`with_variant` 里那句 `dense_dtypes_t::index_of(dtype) == dense_dtypes_t::size_k`，读出来就是"这一档不在本构建支持的清单里"。这份清单同时决定 GPU 变体的设备代码表怎么排——每种编译进来的 scalar 在表里占一对起止位置，没编译的连位置都没有。

<figure class="wiki-viz" data-viz="usearch-dtype-ladder-space" data-kind="space-scale" data-title="一百万维库在 f32 与 u1x8 下的内存占用比例"></figure>

## 怎么实现的

### 第一步：字符串解析成枚举

外部给一个标量拼写，先过 `dtype_named`。它是一串 `if` 比较：`"f64"` 返回 `f64_k`，`"f32"` 返回 `f32_k`，一路到 `"u1x8"` 返回 `u1x8_k`，任何不匹配落到末尾 `return dtype_t::unknown_k`。这里没有任何"就近猜测"——`"f32 "` 多一个空格就是 unknown，`"FP32"` 大小写不符也是 unknown。严格解析是后面所有拒绝逻辑可靠的前提：如果这里把不认识的字符串悄悄当成 f32，后面所有基于 dtype 的判断都会被带偏。

### 第二步：枚举转成 NumKong 标量

到了稠密索引侧，`dense/types.hpp` 的 `nk_dtype_of(dtype_t)` 把 USearch 枚举映射成 NumKong 的 `nk_dtype_t`（下一页专门讲这张表）。`f64_k` 落到 `nk_f64_k`，`u1x8_k` 落到 `nk_u1_k`，`unknown_k` 或任何未覆盖项落到 `nk_dtype_unknown_k`。这一步是"词表翻译"，不是"能力判断"——映射成功只说明 NumKong 认识这个标量，不代表本构建为它编译了内核。能力判断在下一步。

### 第三步：查构建期清单

`src/dense_index.cuh` 的 `with_variant` 拿到 `nk_dtype_t` 后，第一件事是查 `dense_dtypes_t::index_of(dtype)`。如果等于 `size_k`，说明这个标量不在本构建的清单里。这时它会细分两种情况：`dtype` 是 `nk_dtype_unknown_k`、`nk_f32_k`、`nk_f64_k` 或 `nk_i32_k` 时，报 `usearch_status_unknown_kind_k` 并提示 "Unsupported quantization"——因为这些标量本来就不作为存储行出现（f32/f64 与地理 i32 只跨界、不落盘）；其余被映射认识却没编译的标量，报 `usearch_status_unsupported_k` 并提示本构建的 `USEARCH_DENSE_DTYPES` 把它排除在外。两种拒绝的措辞不同，指向的修复动作也不同：前者是"这个标量根本不能存"，后者是"换一个编译了它的构建"。

### 第四步：几何预校验

`refuses_geometry` 在选变体之前再挡一类几何错误：没有维度、子字节行在存储单元中间截断（`dimensions % nk_dimensions_per_value(dtype) != 0`）、或连通度不是 `connectivity_t` 范围内的 2 的幂。它先算 `stored = dense_dtypes_t::index_of(dtype) != size_k`；只有编译进来的标量才检查打包对齐——没编译的由 `with_variant` 拒绝，这里不读它的打包参数。这个先后次序很关键：先确认标量可用，再谈它的几何约束，避免拿一个不存在内核的标量去算"每维几位"。任何一条不满足都返回 `config_mismatch_k`，提示"维度或连通度无法构成一张图"。

### 第五步：按标量选内核并造索引

通过了上面几关，`with_variant` 才按标量进入对应的变体：普通数值标量走 inner / angular / euclidean 三条度量分支，`u1` 位标量走 inner / hamming / jaccard 三条（`bits = dtype == nk_u1_k`）。`make_index` 按选出的 dtype 与 kernel 造出具体索引。注意度量的可用性也随标量变化——给一个位标量请求 angular 会在这一层被拒绝，提示需要位打包标量；这就是"选标量同时选定了可用距离族"的落点。造索引这步拿到的 kernel 是后续所有距离核分派的输入，但具体挑哪一套 CPU 内核是 `quads_ladder` 的事（下一页讲）。

### 第六步：取数沿 dtype 一路传

建好索引后，每次插入或查询把行装进 `rows_view_t`，`dtype` 字段随行一起走。`import` 阶段按这个 dtype 把行导入变体自己的标量——已经持有该标量的类型化视图直接透传，不必重拷。距离核读行时按 `packed_bytes` 算跨度、按 dtype 决定解包与升宽方式。整条链路没有一处把 dtype 丢掉后按默认 f32 处理，所以"存 i8、查 f32"这种不一致在取数这一步就被识别，而不是等到算出错误距离才发现。

<figure class="wiki-viz" data-viz="usearch-dtype-ladder-refusal" data-kind="flow-chart" data-title="构造索引时标量不被支持的拒绝分叉"></figure>

## 一次操作里数据怎么变

假设建一个 128 维、一百万行的稠密索引，分别在 f32 与 u1x8 下走一遍构造。

f32 路径：`dtype_named("f32")` 得到 `f32_k`，`nk_dtype_of` 得到 `nk_f32_k`，`dense_dtypes_t::index_of` 找到它。`refuses_geometry` 算 `nk_dimensions_per_value(f32) = 1`，128 % 1 == 0 通过。`packed_bytes(f32, 128)` 得 512 字节每行，一百万行约 488 MiB。`with_variant` 按用户请求的度量造出 f32 变体，插入时每行按 f32 取数，无需解包。

u1x8 路径：`dtype_named("u1x8")` 得到 `u1x8_k`，`nk_dtype_of` 得到 `nk_u1_k`，清单里找到它。`refuses_geometry` 算 `nk_dimensions_per_value(u1) = 8`，128 % 8 == 0 通过；若维度是 125，余数 5 就会在这里被 `config_mismatch_k` 挡下。`packed_bytes(u1, 128)` 得 16 字节每行，一百万行约 15.3 MiB——正好是 f32 的三十二分之一。距离核读行时把一个字节拆成八个位、升宽后累加，度量只能选 inner / hamming / jaccard。

| 步 | f32 | u1x8 |
|---|---|---|
| dtype_bits | 32 | 1 |
| 每行字节（128 维） | 512 | 16 |
| 一百万行占用 | ≈488 MiB | ≈15.3 MiB |
| 可用度量 | inner / angular / euclidean | inner / hamming / jaccard |
| 取数方式 | 直接读 32 位 | 一字节拆八位再升宽 |

现在换一个"本构建没编译 e4m3"的场景：`dtype_named("e4m3")` 得到 `e4m3_k`，`nk_dtype_of` 认识它、映射成 `nk_e4m3_k`，但 `dense_dtypes_t::index_of` 返回 `size_k`。`with_variant` 判定它不是 f32/f64/i32/unknown，于是返回 `usearch_status_unsupported_k`，构造在碰任何设备、任何行之前就失败。读者在运行时永远不会遇到"半支持 e4m3"的索引——要么这个构建完整支持它，要么构造期就拒了。

### 一个标量贯穿四张表

值得注意的是，上面四次转换（字符串→dtype_t→nk_dtype_t→构建清单→内核变体）用的都是同一个"标量身份"，只是表达形式不同。它们不是四份独立配置，而是同一决定在不同层的投影。改存储标量时，你只改最外面那一次选择，后面三层自动跟着走——这正是下一页 `nk_dtype_of` 映射表与再下一页 `quads_ladder` 能力阶梯能"只改一处"的基础。

### 从拒绝分支看构造期的完整时序

把上面两次构造排成一条时间线，更能看出"构造期就挡住"的分量。第一次调用 `usearch_dense_init` 传入 `quantization = u1x8`、`dimensions = 128`、`metric = inner`：入口先把字符串解析成 dtype_t，再转 nk_dtype_t，再查清单——三步全在本地完成，尚未碰设备、尚未分配一行内存。任何一步失败都直接返回状态码，调用方拿不到句柄，也就无从发动一次"半支持"的查询。第二次把 quantization 换成 e4m3、但构建时没把它编进来：前两步照过，第三步在清单里落空，返回 unsupported。可以看到，拒绝发生在"分配与内核装载之前"，这正是运行时不会出现半支持组合的原因——不是运行时小心翼翼地检查，而是那种组合根本没有机会被构造出来。

### 打包缩放的算术细节

u1x8 那 15.3 MiB 不是凭空算出来的。`packed_bytes(nk_u1_k, 128)` 先取 `nk_dtype_bits(u1) * 128 = 128` 位，再 `divide_round_up(128, 8) = 16` 字节——128 恰好是 8 的整数倍，所以没有尾部浪费。若维度改成 125，`refuses_geometry` 会因 125 % 8 != 0 提前挡下，根本走不到算字节这一步。反过来换成 i4x2（每维 4 位），128 维得 64 字节每行、一百万行约 61 MiB，是 f32 的八分之一；这些比例都能用同一条 `packed_bytes` 公式算出来，不必查表或实跑。把量化收益做成可复算的算术，是做容量规划与选型的前提。

## 关键取舍

**宽度即精度。** 这条阶梯的核心取舍直白得近乎残酷：每往下一档，内存减半，可表示的值也少一截。f64 到 f32 几乎无损，bf16 拿精度换范围，到了 u1x8 就只剩两级。选哪一档不是"越好越选最宽"，而是看数据集的维度、规模与召回目标——大库往往宁可牺牲单点精度换容量。

**打包家族的复杂度转移。** i4x2、u4x2、u1x8 把内存压到极致，代价是取数要先解包、升宽，算术路径更长。省下的字节是用内核里的移位掩码换来的，不是凭空消失。这也是为什么 packing 家族的 `step_dimensions` 往往很大（u1x8 的串行档是 128）——一次多解一些维度才能摊薄解包开销。

**严格拒绝优于静默降级。** 一个没编译的标量在构造期就被挡，而不是运行时"先按 f32 算着"。后者会让用户拿到一个结果看似正常、精度却完全错位的索引，排查成本极高。`unknown_k` 与 `unsupported_k` 两种状态码把"词表不认识"和"构建没编译"分开，报错就能直接指向修复动作。

**默认标量是工程判断。** 注释点明嵌入向量常用 bf16：它保留 f32 的指数范围，避免了 f16 在大量级处溢出的陷阱。默认不取最宽的 f64，也不取最省的 u1x8，而是取"范围够用、精度可忍、内存减半"的中间档——这是量化阶梯上一次典型的折中选择。

## 边界与常见误解

**误解一：以为 dtype_bits 返回的是每维占几个字节。** 不是。它返回的是**位**，而且对打包家族数的是逻辑维度的位宽——`u1x8_k` 返回 1，`u4x2_k` 返回 4。字节数请用 `dtype_bytes`，但要注意打包家族那里返回 0，因为单个维度没有独占整字节。

**误解二：以为 `dtype_bytes` 为 0 是出错。** 不是。0 正是"这一档按位打包、不能按字节寻址单个维度"的表达。一行到底占多少字节请用 `packed_bytes`，它按位乘维度再向上取整。

**误解三：以为映射成功就等于能用。** 不是。`nk_dtype_of` 认识某个标量，只说明 NumKong 有这个 dtype；本构建是否为它编译了内核，要看 `dense_dtypes_t` 清单。两者是两道独立的关。

**误解四：以为 u1x8 索引能算角距。** 不能。位标量只支持 inner / hamming / jaccard；请求 angular 或 euclidean 会在 `with_variant` 里被拒。标量身份决定了可用距离族，这不是配置能改的。

**误解五：以为维度随便填都能用打包标量。** 不能。`refuses_geometry` 要求 `dimensions % nk_dimensions_per_value(dtype) == 0`，u1x8 要求维度是 8 的倍数。128 维可以，125 维不行。

**误解六：以为换标量要改图遍历代码。** 不用。游走、选择器、水印这些机制不认识标量，只在取数处通过 `rows_view_t::dtype` 识别类型。换标量只动类型映射与内核选择，图代码一行不改——这是后面两页的主题。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/utilities/types.hpp` | `dtype_t` / `dtype_bits` / `dtype_bytes` | 标量词表与每维占位、字节换算 |
| `include/usearch/utilities/types.hpp` | `dtype_name` / `dtype_named` | 字符串与枚举的双向翻译 |
| `include/usearch/dense/types.hpp` | `nk_dtype_of` / `packed_bytes` | 标量翻译与一行字节数 |
| `include/usearch/dense/types.hpp` | `rows_view_t` | 带 dtype 标签的行视图 |
| `src/dense_kits.hpp` | `dense_ladder_dtypes_t` / `dense_dtypes_t` / `kept_dtypes` | 构建期标量清单与过滤 |
| `src/dense_index.cuh` | `with_variant` / `refuses_geometry` | 构造期拒绝分叉与几何预校验 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`utilities/types.hpp` 中 `dtype_t` / `dtype_bits` 与 `src/dense_index.cuh` 中 `with_variant` 的实现，本页符号出处。
- [NumKong 数值内核库](https://github.com/unum-cloud/numkong)：`nk_dtype_t` 与各标量的位宽、`nk_dimensions_per_value` 的定义来源。
- [bf16 浮点格式（Wikipedia）](https://en.wikipedia.org/wiki/Bfloat16_floating-point_format)：bf16 保留 f32 指数、牺牲尾数的位域背景。
- [FP8 格式（Wikipedia）](https://en.wikipedia.org/wiki/Fp8)：e4m3 / e5m2 八位浮动的指数尾数切分背景。

## 与主核 / AI 的关系

主核在给 agent 设计向量存储时，第一个要回答的就是"存什么精度"。这一页给出三条可以直接迁移的约束。

**第一，把精度选择做成一条显式刻度，而不是散落的布尔开关。** USearch 用一个 `dtype_t` 枚举把从 f64 到 u1x8 的选择收敛成一处决定，后面所有层都读这一个身份。给 agent 设计量化配置时，与其给"是否量化""是否压缩"几个独立开关，不如给一条有序的精度阶梯——每一档的代价与收益可以直接比较，也不会出现互相矛盾的组合。

**第二，让"不支持"在入口处显式失败。** 一个没编译的标量在构造期就被 `with_variant` 挡下，还区分 `unknown_k` 与 `unsupported_k` 两种原因。这种"入口严拒、内部不降级"的纪律对 agent 系统尤其重要——静默降级会让 agent 以为自己用了高精度，实际算的是粗粒度，错误极难被发现。

**第三，成本要能一眼算清。** `dtype_bits` 与 `packed_bytes` 让"换成这一档省多少内存"变成一次算术，而不需要真去跑一遍。给 agent 做容量规划时，把位宽、行字节、总量做成可查询的纯函数，它就能在构造索引之前回答"这个精度在这个规模下要多少内存"，避免走到一半才发现装不下。
