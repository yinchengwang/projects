---
project: usearch
feature: nk-dtype-of
title: nk_dtype_of：列类型到 NumKong 类型的映射
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/types.hpp
    symbols: [nk_dtype_of, dtype_of, packed_bytes, rows_view_t]
  - path: include/usearch/utilities/types.hpp
    symbols: [dtype_t, dtype_named, dtype_name]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [import_row, import_rows, no_rmscast_kit_t, rmscast_ladder]
  - path: src/dense_kits.hpp
    symbols: [scalar_dtype_pairs_k, usearch_scalar_of, nk_dtype_of]
---

# nk_dtype_of：列类型到 NumKong 类型的映射

## 先讲个场景

你决定把索引存成 bf16，于是构造时传进去一个字符串 `"bf16"`。接下来发生的事情分两段：第一段把字符串认成 USearch 自己的 `dtype_t` 枚举成员，第二段把这个枚举翻译成 NumKong 距离核认识的 `nk_dtype_t`。这两段各有一张表，各管一头的词表。真正巧妙的地方在于第二段：翻译只做"认不认识这个标量"，不做"本构建有没有为它编译内核"——后者是另一道关。于是同一套图遍历代码，只要这张映射表认得这个标量，距离核就自动换成对应的一套，走图、剪枝、水印这些代码一行都不用改。

反过来，如果映射表不认得某个标量，它不会"就近"按 f32 算，而是明确回落到 unknown。这个回落不是失败本身，而是一枚信号灯：下游的构造流程看到 unknown 就能在碰设备之前拒掉，不会让一个错配的标量悄悄溜进热路径。这一页讲清楚这两张双向表怎么覆盖、unknown 在哪里被拦下、以及"存一种标量、用另一种标量查询"时取数到底在哪一步发生转换——这正是"精度损失发生在取数而不是运算"这句话的落点。

## 一句话职责

`nk_dtype_of` 把 USearch 的列类型 `dtype_t` 翻译成 NumKong 的 `nk_dtype_t`，反向的 `dtype_of` 再从 NumKong 类型翻回来；两张表都是完整 switch，未覆盖项一律回落各自的 unknown，让"换存储标量不改图代码、未知标量不被静默降级"两个承诺同时成立。

## 机制是什么

### 两张词表，两个方向

USearch 自己有一套标量词表 `dtype_t`，NumKong 有另一套 `nk_dtype_t`。两者成员大部分一一对应，但名字不同、用途不同：`dtype_t` 是 interchange 格式与 API 层的身份，`nk_dtype_t` 是距离核取数时的类型。`dense/types.hpp` 里的 `nk_dtype_of(dtype_t)` 做正向翻译——`f64_k` 到 `nk_f64_k`、`bf16_k` 到 `nk_bf16_k`、`i4x2_k` 到 `nk_i4_k`、`u1x8_k` 到 `nk_u1_k`。紧接着的 `dtype_of(nk_dtype_t)` 做反向翻译——`nk_i4_k` 回到 `dtype_t::i4x2_k`、`nk_u1_k` 回到 `dtype_t::u1x8_k`。注释写得很清楚：前者返回的是"NumKong 存这一列所用的 dtype"，后者返回的是"SafeGraphs 有对应 token 的列 dtype"。

### 名字不同也要对上

有几个映射不是字面直翻，正是这张表存在的理由。`dtype_t::i4x2_k` 映射到的是 `nk_i4_k`，名字并不逐字对应——因为 NumKong 那边按"一个存储值里的半字节宽度"命名，USearch 这边按"一个字节装几个维度"命名。`u4x2_k` 同理落到 `nk_u4_k`，`u1x8_k` 落到 `nk_u1_k`。如果调用方自己拼名字，这几处一定会拼错；把对应关系集中在 switch 里，就只剩一处要维护。反向表把这些名字再翻回 USearch 侧的拼写，检查点头写回的标量名因此和用户输入保持一致。

### 未覆盖项回落到 unknown

两张表的最后一行都是 `default: return ...unknown_k`。正向表的 default 返回 `nk_dtype_unknown_k`，反向表返回 `dtype_t::unknown_k`。这个回落有三种触发场景：一是传入的枚举值本身是 `dtype_t::unknown_k`（字符串解析失败留下的）；二是某个新加入的枚举成员还没在表里补上对应行；三是 opaque 位族、uuid、utf8 这些本来就不参与距离核的类型。三种场景都收敛到同一个 unknown，下游只需判一个值。这正是"错配会在哪一步被拦下"的答案：在映射表的 default 分支变成 unknown，再由构造流程的清单检查转为明确的错误码。

### 映射不是能力判断

最容易混淆的一点是：`nk_dtype_of` 返回非 unknown，只说明 NumKong 有这个 dtype，不说明本构建为它编译了距离核。`src/dense_index.cuh` 的 `with_variant` 在拿到 `nk_dtype_t` 之后还会查 `dense_dtypes_t::index_of(dtype)`——这一步才是"本构建支持不支持"。两道关的顺序是：先翻译，再查清单。所以一个"表认得但构建没编译"的标量会走到清单检查那里，被报成 `unsupported_k` 而不是 `unknown_k`——两种错误指向不同的修复动作。映射表只负责第一段，不多做一格。

### 第二张 C 侧映射表

`src/dense_kits.hpp` 里还有另一张 `nk_dtype_of`，但它接收的是 C ABI 的 `usearch_scalar_t`，不是 `dtype_t`。它靠一个数组 `scalar_dtype_pairs_k` 线性查找：每个元素是一对 `{scalar, dtype}`，找到就返回对应 `nk_dtype_t`，找不到返回 `nk_dtype_unknown_k`；反向的 `usearch_scalar_of` 走同一数组，按 dtype 找 scalar。这张表服务于 C ABI 边界——头文件里写的标量拼写先变成 `usearch_scalar_t`，再进这张表。它与 `dense/types.hpp` 那张表是同一类翻译，只是服务不同的入口，不要把它当成"另一套映射规则"。

<figure class="wiki-viz" data-viz="usearch-nk-dtype-mapping-matrix" data-kind="matrix-grid" data-title="dtype_t 与 nk_dtype_t 两个枚举的双向映射表"></figure>

## 数据结构长什么样

### 正向表：dtype_t 侧

`dense/types.hpp` 的 `nk_dtype_of` 是一个 `constexpr` switch，覆盖 18 个数值成员：`f64/f32/bf16/f16` 直接同名映射，四种 FP8 `e5m2/e4m3/e3m2/e2m3` 同名映射，有符号 `i64/i32/i16/i8` 同名映射，`i4x2` 特殊映射到 NumKong 的四位标量；无符号 `u64/u32/u16/u8` 同名映射，`u4x2`、`u1x8` 分别映射到 NumKong 的无符号四位与一位标量。没有一行做数值换算——这是纯粹的身份翻译。因为函数声明为 `constexpr`，它既能在运行时的构造路径上调用，也能在编译期的清单过滤里参与判定。

### 反向表：nk_dtype_t 侧

`dtype_of` 是正向表的镜像，同样 18 行 switch，把 `nk_*` 一个一个翻回 `dtype_t`。三个打包类型在这里变回带后缀的拼写：`nk_i4_k` 回到 `i4x2_k`、`nk_u4_k` 回到 `u4x2_k`、`nk_u1_k` 回到 `u1x8_k`。表尾 default 返回 `dtype_t::unknown_k`。反向表最重要的用途是写回——从检查点加载、或把索引元数据导出给 C ABI 时，需要把内核侧的 dtype 变回用户认识的拼写，这时就靠它。两张表互为逆，但对 unknown 与未覆盖项都不保证"来回一趟仍是原值"——unknown 经过两次翻译还是 unknown，这是刻意的收敛，不是漏洞。

### 带类型的行视图 rows_view_t

映射结果跟着数据走。`dense/types.hpp` 的 `rows_view_t` 把字节指针、行数、列数、stride 与一个 `nk_dtype_t dtype` 打包成一个视图。`holds<scalar_type_>()` 判断这份视图能否原地当成某种标量看：要求 dtype 正好等于该标量的 dtype，且 stride 非零。`as<scalar_type_>()` 在 `holds` 成立时直接构造带类型的矩阵视图。于是"这批行是什么标量"不是一个外部约定，而是视图自己的字段——算子拿到视图就知道要不要转换，不必靠调用方传一个额外的类型参数。

### C 侧的标量对数组

`src/dense_kits.hpp` 的 `scalar_dtype_pairs_k` 是一个编译期数组，每项有两个字段：C 标量 `scalar` 与 NumKong dtype `dtype`。`nk_dtype_of(usearch_scalar_t)` 与 `usearch_scalar_of(nk_dtype_t)` 都在这个数组上做线性循环——规模只有十几项，线性查找比哈希还快，也省一张表。`dtype_list` 里的 `index_of` 走的是另一条线性查找路径，用来判断一个 dtype 在不在构建清单里。三处查找都是"小表线性扫"，共同构成 C ABI 边界上的类型识别链。

### 取数转换的三个参与者

当"存储标量 ≠ 查询标量"时，转换靠 `ram_metric.hpp` 里的三个东西配合：`elementwise_ladder` 选出本能力档的按元素转换内核（注释说"Every kit casts every dtype pair"），`rmscast_ladder` 负责在角距场景下按单位 RMS 把 f32/f64 收窄到目标标量（没有合适内核时返回 `no_rmscast_kit_t`），`import_row` / `import_rows` 是实际调用这些内核的地方。三者的分工是：选哪种转换（ladder）、转换的尺度语义（rmscast）、转换发生的时机（import）。

<figure class="wiki-viz" data-viz="usearch-nk-dtype-unknown-flow" data-kind="flow-chart" data-title="映射失败回落到 unknown 并在构造期被拦下的分支"></figure>

## 怎么实现的

### 第一步：字符串解析出 dtype_t

一切从 `dtype_named`（`utilities/types.hpp`）开始。它是一串严格比较：认得 `"bf16"` 就返回 `dtype_t::bf16_k`，认得 `"u1x8"` 就返回 `dtype_t::u1x8_k`，任何不认识的字符串落到末尾返回 `dtype_t::unknown_k`。这里不做模糊匹配、不做大小写归一，也不假设默认值——认不出就是 unknown。反向的 `dtype_name` 把枚举翻回规范字符串，检查点头与元数据导出都用它。

### 第二步：正向映射到 NumKong 类型

`nk_dtype_of(dtype_t)` 把这个枚举翻译成 `nk_dtype_t`。对 `bf16_k` 得到 `nk_bf16_k`，对 `u1x8_k` 得到 `nk_u1_k`（源码里写作 `nk_u1_k`）。若传进来的是 `unknown_k`（上一步没认出字符串），switch 落到 default 返回 `nk_dtype_unknown_k`。翻译这一步不读构建配置、不碰设备，纯粹是查表——所以它可以放心地用在编译期常量求值与运行期构造路径两处。

### 第三步：清单检查把 unknown 变成错误码

`with_variant` 拿到 dtype 后查 `dense_dtypes_t::index_of(dtype)`。查不到时再细分：如果 dtype 是 `nk_dtype_unknown_k` 或本来就不落盘的 `nk_f32_k`/`nk_f64_k`/`nk_i32_k`，报 `usearch_status_unknown_kind_k`（"Unsupported quantization"）；否则报 `usearch_status_unsupported_k`（"本构建的 USEARCH_DENSE_DTYPES 把它排除"）。两个分支的关键差别就是"映射表认不认识"：unknown 说明第一段没过，unsupported 说明第一段过了但第二段没过。用户看错误码就知道该改输入还是换构建。

### 第四步：取数时按 dtype 决定要不要转换

插入或查询把行装进 `rows_view_t`，视图自带 dtype。`import_rows` 先看 `source.holds<scalar_type_>()`：若视图已经是目标标量且 stride 非零，直接切片返回带类型视图，一行字节都不拷；否则逐行走 `import_row`。`import_row` 的第一行再判一次 `source.dtype == scalar_type_::dtype()`——相等就当字节搬，不等就调 `elementwise_kit_type_::cast` 做真正的类型转换。所以"存储与查询标量相同"和"不同"走的是两条完全不同的路径，前者零成本，后者付一次转换。

### 第五步：角距场景的 RMS 收窄

角距只关心方向、不关心模长。当请求的是 angular 且某个 rmscast kit 能把 f32/f64 收窄到目标标量时，`import_row` 走 RMS 路径：先把源行升宽成 f32，再调 `rmscast_kit_type_::rmscast` 按单位 RMS 写进目标标量。注释点明这是为了避免窄浮点浪费指数范围——既然角距看不见模长，就先把向量归一到单位 RMS 再存。`rmscast_ladder` 对没有合适内核的标量回落到 `no_rmscast_kit_t`，这时 `import_row` 跳过 RMS 段，走普通的 `cast` 路径。这一步解释了为什么"精度损失发生在取数而不是运算"：转换在 `import_row` 里做完，距离核拿到的已经是目标标量，之后逐维点积全在同一宽度上进行。

### 第六步：导出时反向翻译

加载检查点或导出元数据时，需要把内核侧 dtype 变回用户侧的标量名。`dtype_of(nk_dtype_t)` 完成反向翻译，C ABI 边界再用 `usearch_scalar_of` 把 `nk_dtype_t` 翻回 `usearch_scalar_t`。`src/lib.hpp` 里把 `usearch_scalar_of(dense::nk_dtype_of(source.value_dtype))` 写进元数据——一次正向加一次反向，保证对外报的标量拼写与用户传进来的拼写一致。这是映射表双向存在的实际意义：不止"进去"，还要能"出来"。

<figure class="wiki-viz" data-viz="usearch-nk-dtype-import-state" data-kind="state-diff" data-title="同一段查询在不同存储标量下的取数差异"></figure>

## 一次操作里数据怎么变

设一个 128 维的角距查询，索引分别存 f32、bf16 与 u4x2，查询向量都是 f32。三种情形下走图代码完全一样，差别只在 `import_rows` 这一步。

**索引存 f32。** `dtype_named("f32")` → `f32_k`，`nk_dtype_of` → `nk_f32_k`，清单里有它。查询 `rows_view_t` 的 dtype 也是 `nk_f32_k`，`holds<f32_t>()` 成立，`import_rows` 直接返回切片视图。没有字节搬移、没有转换、没有精度损失。距离核读到的就是原始 f32 值。

**索引存 bf16。** 正向映射到 `nk_bf16_k`。查询视图带 `nk_f32_k`，`holds<bf16_t>()` 不成立，逐行走 `import_row`。请求是 angular，若本构建有 bf16 的 rmscast kit，就先把 f32 行按单位 RMS 收窄再写进 bf16 暂存；否则走普通 cast。转换只发生在取数这一次，之后 `invoke_scores_` 里四个候选的累加全在 bf16 对应的累加类型上做。`rows_view_t` 里那枚 dtype 字段，就是这条分叉的唯一输入。

**索引存 u4x2。** 正向映射到 `nk_u4_k`，行按半字节打包。`import_row` 里 `source.dtype != scalar_type_::dtype()`，调转换内核把四位数升宽到目标类型；`packed_bytes` 按"每维四位、每字节两维"算出 64 字节一行的跨度。取数时多一次解包，但内存只占 f32 的八分之一。注意这里没有"先把查询也压成 u4x2"——查询保持 f32、行升宽到能累加的宽度，精度损失只来自存储行那四位。

| 存 f32 | 存 bf16 | 存 u4x2 |
|---|---|---|
| holds 成立，直接切片 | holds 不成，走 import_row | holds 不成，走 import_row |
| 零转换 | RMS 收窄或普通 cast | 解包升宽 |
| 每维 32 位 | 每维 16 位 | 每维 4 位 |
| 距离核读原值 | 距离核读转换后的 bf16 | 距离核读升宽后的值 |

现在把输入改成 `"f32 "`——末尾多一个空格。`dtype_named` 不认，返回 `dtype_t::unknown_k`；`nk_dtype_of` 再落到 `nk_dtype_unknown_k`；`with_variant` 查清单落空，判为 unknown-kind，报 "Unsupported quantization"。构造在这里结束，没有任何一次查询带着错误标量跑起来。同样把输入改成 `"e4m3"` 但构建没编它：正向映射到 `nk_e4m3_k`（表认得），清单查不到（构建没编），报 unsupported。两种拒绝靠"映射表认不认识"精确分开。

### 一张表改一处，全链路跟上

新增一个标量时，需要动的地方是：在 `dtype_t` 加成员、在 `dtype_name`/`dtype_named` 加拼写、在 `nk_dtype_of`/`dtype_of` 加两行、在 C 侧 `scalar_dtype_pairs_k` 加一对、在构建宏与 ladder 里补内核。图遍历、选择器、游走上下文、水印、refine 这些代码一行不改——它们从头到尾只认 `rows_view_t` 里的 dtype 与距离核的 kit，不认具体标量。这就是"换标量不用改图代码"的机制性证据。

## 关键取舍

**集中映射优于散落判断。** 两张 switch 把几百处可能的类型判断收敛成两个函数。代价是新增标量要在多处补表（正向、反向、字符串、C 侧数组），漏一处就会得到 unknown 并在构造期暴露——这比散落各处的 if 链漏判后静默算错要好得多。

**unknown 是信号，不是失败本身。** 映射失败先变成 unknown，再交给下游决定报哪种错。这让同一枚信号能区分"词表不认识"与"构建没编译"两种原因（配合清单检查），错误码就能直接指向修复动作。如果映射表自己就抛错，下游反而失去区分能力。

**取数一次转换优于逐次转换。** `import_rows` 要么整批零拷贝，要么在入口处一次性把行转成目标标量；距离核热路径里不再做类型判断。代价是暂存区要额外占一块内存——这是用空间换"热路径不分派"。

**RMS 收窄只用于角距。** 角距看不见模长，所以能先把向量归一到单位 RMS 再存窄浮点，避免浪费指数范围。内积与欧氏吃模长，不能这么收窄。这个分支由 kernel 参数决定，不是由标量决定——同一个标量在不同度量下走不同取数路径。

## 边界与常见误解

**误解一：以为 `nk_dtype_of` 返回非 unknown 就代表这个标量能用。** 不代表。它只说明 NumKong 有这个 dtype；本构建是否编译了内核，要查 `dense_dtypes_t` 清单。两道关独立。

**误解二：以为 `i4x2_k` 会映射到某个名字带 i4x2 的 NumKong 类型。** 不会。它映射到 `nk_i4_k`——NumKong 按存储值的半字节宽度命名，USearch 按每字节装几个维度命名。这张表就是为了吸收这种命名差异。

**误解三：以为映射失败会静默按 f32 算。** 不会。default 分支返回 `nk_dtype_unknown_k`，`with_variant` 随后报 unknown-kind，构造期就挡住。不存在"悄悄降级到 f32"的路径。

**误解四：以为 `dtype_of` 一定能把 `nk_dtype_of` 的结果翻回原值。** 对参与距离核的 18 个标量成立，但对 unknown 与未覆盖项是"收敛到 unknown"，不保证往返一致。这个收敛是刻意的。

**误解五：以为查询标量必须等于存储标量。** 不必。`holds()` 不等时走 `import_row`，把行升宽或把查询降到存储标量。图遍历代码完全不知道两者不同。

**误解六：以为精度损失发生在距离累加里。** 不。转换在 `import_rows` 入口处一次做完，距离核拿到的已是同一宽度的标量，累加不再做类型判断。损失来自"存成窄标量"这个决定，不来自累加器。

**误解七：以为 `rmscast` 对所有度量都生效。** 只在 angular 且存在对应 rmscast kit 时生效；没有合适内核时回落 `no_rmscast_kit_t`，走普通 cast。内积与欧氏不走这条。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/dense/types.hpp` | `nk_dtype_of` / `dtype_of` | dtype_t 与 nk_dtype_t 的双向 switch 映射 |
| `include/usearch/dense/types.hpp` | `rows_view_t` / `packed_bytes` | 带 dtype 标签的行视图与行字节跨度 |
| `include/usearch/utilities/types.hpp` | `dtype_named` / `dtype_name` | 字符串到枚举的严格解析与反解 |
| `include/usearch/dense/ram_metric.hpp` | `import_row` / `import_rows` | 取数时的零拷贝判定与类型转换 |
| `include/usearch/dense/ram_metric.hpp` | `rmscast_ladder` / `no_rmscast_kit_t` | 角距场景的单位 RMS 收窄与回落 |
| `src/dense_kits.hpp` | `scalar_dtype_pairs_k` / `usearch_scalar_of` | C ABI 边界的标量对查找表 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`dense/types.hpp` 中 `nk_dtype_of` / `dtype_of` 与 `ram_metric.hpp` 中 `import_row` 的实现，本页符号出处。
- [NumKong 数值内核库](https://github.com/unum-cloud/numkong)：`nk_dtype_t` 枚举与各 dtype 的转换内核定义来源。
- [Bfloat16 浮点格式（Wikipedia）](https://en.wikipedia.org/wiki/Bfloat16_floating-point_format)：bf16 与 f32 的位域关系，理解 bf16 取数转换的背景。
- [Apache Arrow 的数据类型映射（官方文档）](https://arrow.apache.org/docs/python/api/datatypes.html)：跨系统标量词表映射的同类工程实践。

## 与主核 / AI 的关系

主核接多种向量来源与多种精度时，这一页给出三条可直接迁移的约束。

**第一，两套词表之间要有且只有一张显式映射表。** USearch 侧与内核侧各有一套标量枚举，靠两个 switch 互转。给 agent 设计多后端类型系统时，与其让每个调用点各自判断类型兼容，不如收敛成一张双向表——漏补一处会在构造期以 unknown 暴露，而不是在运行时算错。

**第二，未知要显式收敛，不能就近猜测。** 映射 default 返回 unknown，再由下游转成精确错误码。agent 系统常面对"没见过的类型/字段"，正确做法是把它标成未知并挡在入口，而不是猜一个最接近的已知类型继续跑——后者会让错误结果看起来完全正常。

**第三，把昂贵转换挪到入口一次做完。** `import_rows` 要么零拷贝，要么在取数处批量转换一次，热路径不再判类型。给 agent 设计批处理管线时，这条"入口归一、内部单一表示"的纪律同样适用——让内层循环只处理一种形态，成本和正确性都更好把控。
