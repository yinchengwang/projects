---
project: diskann
feature: linalg-sgemm-shape-checks
title: "线性代数外壳：先查三张矩阵的长度，再把累积模式翻译成累加还是覆盖"
page_type: feature
schema_version: 2
refs:
  - path: diskann-linalg/src/lib.rs
    symbols: [MatrixName, SgemmError, check_matrix, sgemm, sgemm_aat_lower, sgemm_aat_lower_add, svd_into, random_distance_preserving_matrix]
  - path: diskann-linalg/src/faer.rs
    symbols: [sgemm_impl, sgemm_aat_lower_impl, sgemm_aat_lower_add_impl, sgemm_aat_lower_operation, svd_into_impl, random_distance_preserving_matrix_impl]
  - path: diskann-linalg/src/common.rs
    symbols: [Transpose, is_transpose, forward, call]
---

# 线性代数外壳：先查三张矩阵的长度，再把累积模式翻译成累加还是覆盖

## 先讲个场景

一个量化流程要在 N 个向量之间算内积矩阵：`A` 是 `m × k` 的行主序切片，目标是 `m × m` 的对称矩阵。调用方拿到的是 `&[f32]` 与 `&mut [f32]`，长度和形状是两套独立信息——`m`、`k` 是参数，长度是切片事实。若两者不一致，底层库可能读越界或写出错误区域。

更麻烦的是「目标矩阵要不要保留旧值」这件事没有一个统一写法：调用方既要表达 `c = alpha·a·b`，也要表达 `c = beta·c + alpha·a·b`，而这两个式子的差别只在一个可选的缩放系数上。若把两种语义混在底层库的默认行为里，调用方就无法判断一次乘法到底是重置还是追加。

DiskANN 的线性代数外壳把这件事挡在最前面：三条 `check_matrix` 把每张矩阵的「声明形状」与「实际长度」对上，并把乘法溢出的情况单独归成一类错误；校验通过后才交给实现层。第二个需要翻译的是累积语义：调用方用 `beta` 的存在与否表达「覆盖」还是「累加」，而底层库（faer）已经不再接受任意缩放系数，于是外壳自己先缩放着色，再选 `Accum::Add` 或 `Accum::Replace`。

## 一句话职责

`lib.rs` 提供五个公开函数：通用矩阵乘 `sgemm`、两个只写下三角的 `A·Aᵀ` 变体、以及 `svd_into` 与 `random_distance_preserving_matrix`。前三个都先走 `check_matrix`，再调 `faer.rs` 里的 `*_impl`；`svd_into` 用断言而不是 `Result` 校验长度；随机距离保持矩阵用标准正态取样加 QR，并对 `R` 的对角为负的列翻转 `Q` 的符号。

## 机制是什么

### 长度检查分两类错误

`check_matrix` 的流程是：先 `rows.checked_mul(cols)`，溢出就返回 `DimensionOverflow { matrix_name, rows, cols }`；否则把乘积与 `actual_len` 比对，不等返回 `InvalidMatrixDimensions`。两类错误的 `Display` 文本不同：前者说「`a * b` would overflow usize」，后者给出期望的 `rows × cols` 与实到的长度。`MatrixName` 枚举只有 `A`、`B`、`C` 三个取值，各自带上形如 `a (m * k)` 的展示文本，于是同一条错误能指明是哪张矩阵、按哪个形状算的。

`sgemm` 按 `A`、`B`、`C` 顺序三次调用它，参数是 `(m, k)`、`(k, n)`、`(m, n)`。转置标志不改变这三对形状的含义：文档写明，无论 `atranspose` 取什么，`m` 都是 `a` 的行数、`k` 都是 `a` 的列数——转置只在实现层解释成「按另一方向的步长读同一段数据」。

<figure class="wiki-viz" data-viz="diskann-f94-linalg-check-flow" data-kind="flow-chart" data-title="三张矩阵依次校验：先判溢出再比长度，任何一步失败都不进实现层"></figure>

### beta 的存在与否决定累积模式

`faer` 0.22 之后不再接受任意 `beta`，所以 `sgemm_impl` 自己处理：`beta` 为 `Some(scale)` 时，若 `scale != 1.0` 就先 `c *= Scale(scale)`，然后选 `Accum::Add`；为 `None` 时选 `Accum::Replace`，完全不碰目标矩阵的原有内容。于是公开文档里那句「若 `beta` 为 `None`，目标 `c` 被完全覆盖」在实现上等价于「不做预缩放 + Replace」，而不是一条独立分支。

两个下三角变体把这个二选一挪到了更上层：`sgemm_aat_lower` 走 `Accum::Replace`，`sgemm_aat_lower_add` 走 `Accum::Add`，二者共用 `sgemm_aat_lower_operation`。它们的文档明确区分用途——目标矩阵没有先前的项时用前者，已有初始项时用后者——并把「只改下三角」写成契约。

## 数据结构长什么样

### 转置标志与矩阵名是两种描述

| 对象 | 取值 | 本页关注的边界 |
|---|---|---|
| `Transpose` | `None`、`Ordinary` | 只描述「用原矩阵」还是「用其转置」；`forward` 与 `call` 各给一个转发/惰性求值的入口，后者保证只执行一个分支。 |
| `MatrixName` | `A`、`B`、`C` | 只用于错误文本，不参与计算；`Display` 里带形状提示。 |
| `SgemmError` | `InvalidMatrixDimensions`、`DimensionOverflow` | 一个报「长度不对」，一个报「乘积不可表示」；两者的字段足以重建当时的形状。 |

`Transpose::call` 的实现是 `match` 后分别闭包求值，两条分支都按值传闭包。这与 `forward`（直接传两个现成的值）相比，好处是转置路径上的 `MatRef::from_row_major_slice(...).transpose()` 只在真正需要时构造；如果写成先算两个视图再选一个，非转置路径也要付出一次视图构造。因对象只是零尺寸枚举，`is_transpose()` 成了实现层和上层判断共用的唯一开关。

### 三类长度约束的表达方式不同

| 入口 | 长度不对时的行为 | 依据 |
|---|---|---|
| `sgemm` | 返回 `SgemmError` | `check_matrix` 三次调用，先算 `rows × cols` 再比长度。 |
| `sgemm_aat_lower` / `_add` | 返回 `SgemmError` | 校验的是 `A` 的 `m × k` 与 `C` 的 `m × m`，比通用乘法少一张矩阵。 |
| `svd_into` | `assert_eq!` 直接 panic | 四段长度逐一断言，返回类型只有成功一种取值。 |

### 随机距离保持矩阵依赖 QR 而非 Gram-Schmidt 手写

`random_distance_preserving_matrix_impl` 先按 `dim × dim` 取标准正态样本填进 `Vec<f32>`，再以行主序视图求 QR 分解，取 `compute_Q()` 后逐列检查 `R` 的对角：为负就翻转 `Q` 对应列的符号，最后把 `Q` 拷回原缓冲区返回。注释说「实际上应当正交，行列式为 +1 或 −1」——翻转符号这一步正是为了让 decomposition 的符号约定不影响结果，代价是额外一趟 `dim` 次列遍历。

这个函数与前面三个不同：它没有长度参数，`dim` 同时决定输入与输出规模，因此不需要 `check_matrix`。它也不返回错误——样本与分解都在内部完成，失败只可能来自内存分配。

三者共用同一批参数（`m`、`k`、`n`），却对「错误如何暴露」做了不同选择。前两类把错误交给调用方处理，第三类把长度视为使用前提。这个差别不是随手写的：SVD 的输出是三段长度互不相同的缓冲区（`min(m, n)`、`m × m`、`n × n`），一旦任何一段长度不符，后续拷贝就会越界，因此选择在入口处直接断言。

`svd_into` 的返回类型写成 `Result<(), impl std::error::Error + 'static>` 而实现里只返回 `Infallible`，说明签名给「以后可能失败」留了位置；调用方若用 `?` 传播，拿到的是永远为 `Ok` 的分支。这与 `sgemm` 用具体错误类型的设计取向相反：一个把错误类型写死以便在文案里带形状，一个用 `impl` 隐藏具体类型以便后端可换。

`SgemmError` 实现 `std::error::Error`，因此可以用 `?` 从任何返回 `Box<dyn Error>` 的流程里冒泡；`MatrixName` 的 `Display` 文本让错误能说明是哪张矩阵算错了形状，而不是只报「长度不匹配」。这两点为测试里逐字断言的错误文案提供了稳定来源。

## 怎么实现的

### 视图构造把行主序切片解释成矩阵

`sgemm_impl` 的第一段是三次 `MatRef::from_row_major_slice`：非转置时按 `(m, k)` 与 `(k, n)` 直接取视图；转置时按 `(k, m)` 与 `(n, k)` 取视图再 `.transpose()`。目标矩阵用 `MatMut::from_row_major_slice_mut(c, m, n)`。三处都用 `Transpose::call` 分派，所以一次调用只会构造一组视图。

下三角变体则改走 `faer::linalg::matmul::triangular::matmul`，并把 `BlockStructure::TriangularLower` 标在目标上、两个输入标为 `Rectangular`。源码注释说明：`faer` 只写对角线与下三角，既不读也不写上三角。因此目标矩阵的上半部分保持调用方原值，这与「`m × m` 稠密缓冲区」的对外形状并不矛盾——只是有一半区域不参与。

`svd_into_impl` 取 `a.svd()` 后按三段复制：奇异值拷进 `ColMut`，`U` 拷进 `m × m`，`V` 拷进 `n × n` 的视图再 `transpose_mut()`，于是对外呈现的 `vt` 是列主序。它对 `a.svd()` 的 `unwrap()` 说明这里把「分解失败」视为不可发生。

<figure class="wiki-viz" data-viz="diskann-f94-linalg-accum-modes" data-kind="matrix-grid" data-title="beta 有无、Replace 与 Add、以及下三角两个变体之间的对应关系"></figure>

## 一次操作里数据怎么变

设 `m = 2`、`k = 4`、`n = 3`，`a` 长 8、`b` 长 12、`c` 长 6，`beta` 传 `Some(0.5)`，`alpha = 1.0`。`sgemm` 三次校验全部通过；`sgemm_impl` 先把 `c` 整体乘 0.5，再以 `Accum::Add` 调 `matmul`，结果等价于 `c = 0.5c + a·b`。若改用 `None`，就不做预缩放、选 `Replace`，`c` 的旧值被完全丢弃——注意两种情形下 `matmul` 看到的目标 `BlockStructure` 都是稠密。

若把 `a` 故意传成长 5 的切片，`check_matrix(A)` 先算 `2 * 4 = 8`，与 5 不等，返回 `InvalidMatrixDimensions { expected_rows: 2, expected_cols: 4, actual_len: 5 }`，`Display` 输出「expected 2x4 matrix a (m * k) to have length 8, instead got 5」。这条文案在测试里被逐字断言，因此它不是随手拼的字符串。

若 `m` 与 `k` 都取一个极大值使乘积溢出，`checked_mul` 返回 `None`，错误变成 `DimensionOverflow`，此时不会再拿长度去比较——两种失败的先后顺序由实现固定：先溢出、后长度。

再看下三角：设 `m = 3`、`k = 5`，`c` 长 9。`sgemm_aat_lower` 成功后，`c` 的第 0 列第 1 行以上那些元素保持原值，对角线与下半部分被 `alpha · A · Aᵀ` 替换；紧接着调 `sgemm_aat_lower_add`，同一批位置变成「原下三角 + 新的一轮贡献」。这与「先用 Replace 再 Add」的两个独立调用在结果上一致，但两个函数各自不变量更清晰。

三个下三角调用若拼成一轮量化预处理，实际顺序通常是：先用 `Replace` 把 `A·Aᵀ` 落到空矩阵，再对若干块各自 `Add` 上去。这与通用 `sgemm` 的 `beta` 语义互相独立——后者操作的是完整稠密矩阵，前者只碰一半。把它们混用在同一张目标矩阵上，需要调用方自己保证两次调用的形状参数一致；外壳不会因为「上次调过」而记住任何状态。

顺序反过来会得到不同结果：若先用 `Add` 再调 `Replace`，前一阶段的贡献会被这次覆盖掉。源码没有为这种误用设防，两个函数在形式上完全对等，区别只在内部传的 `Accum` 常量；因此「哪个先调」必须由调用方按业务语义决定，而不是靠函数名暗示。

还有一个边界情形值得单独看：`m = 0` 或 `k = 0`。`check_matrix` 里 `0 × n` 等于 0，只要切片长度也是 0 就通过校验；随后视图构造接受零行或零列矩阵，`matmul` 不产生任何写入。这类调用既不会报错也不会写出数据，与「形状非法」是两回事——零尺寸是合法形状，只是没有元素。

## 关键取舍

- **把形状校验放在外壳，而不是依赖底层库报错。** 底层库面对的是视图，视图构造本身就对非法形状脆弱；先算长度并把溢出单独归成一类，让调用方在进入 `faer` 之前拿到可读的错误。代价是每个入口都要重复一次乘法与比较。
- **只支持行主序稠密矩阵。** 文档直接写明这是简化版 `sgemm`：不支持列主序，也不允许前导维任意步长。这覆盖了 DiskANN 的常见形态，换来视图构造只有一种模式；需要更多特性时文档留了一句「可以作为接口扩展再加」。
- **`beta` 由外壳自行实现。** `faer` 移除任意 `beta` 之后，外壳用「先缩放再选累积模式」补回来，语义保持与 cblas 一致。代价是多一次整矩阵乘法，而它在 `scale == 1.0` 时被跳过。
- **SVD 用断言而非错误返回。** `svd_into` 的长度不匹配直接 panic，返回的 `Result` 只有成功一种取值；这让调用方不必处理形状错误，代价是错用会在运行期中止而不是返回错误。

## 边界与常见误解

- **转置标志不改变参数的形状含义。** 文档写明无论是否转置，`m`、`k` 分别对应 `a` 的行与列；把转置理解成「交换 `m` 与 `k` 的含义」会在校验阶段就传错长度。
- **下三角变体不写上三角，也不读它。** 目标矩阵上半部分保持原值，这不是「写了一半」的中间态，而是契约本身；若调用方期望整张 `m × m` 都被更新，需要改用完整矩阵乘。
- **`svd_into` 会破坏输入 `a`。** 文档明确写「调用后 `a` 的内容处于未定义状态」，这是 LAPACK 的契约而非实现疏漏；把 `a` 复用为后续计算输入会读到不可预期的值。
- **零尺寸矩阵是合法输入。** `m` 或 `k` 取 0 时乘积为 0，切片长度也为 0 即通过校验，运算静默完成而不报错；把「什么都没写」理解成「形状被拒绝」会误判调用结果。
- **错误文案是接口的一部分。** `InvalidMatrixDimensions` 的 `Display` 形如「expected 2x4 matrix a (m * k) to have length 8」，测试里逐字断言；改动展示文本会让依赖文案的外部检查失效。
- **两个下三角函数的先后顺序不被检查。** `Replace` 与 `Add` 在形式上是平级的两个函数，外壳不记录哪张目标矩阵此前被写过；先 `Add` 后 `Replace` 会静默丢弃前一阶段的结果。

## 源码落点

- [错误类型与长度校验](/D:/opensource-repos/vector/diskann/diskann-linalg/src/lib.rs#L17-L107)：`MatrixName` 的展示文本、`SgemmError` 两类分支与 `check_matrix` 的先后顺序。
- [公开矩阵乘与两个下三角变体](/D:/opensource-repos/vector/diskann/diskann-linalg/src/lib.rs#L171-L238)：三张矩阵的校验次序与「先 Replace 后 Add」的两种用途说明。
- [SVD 与随机距离保持矩阵](/D:/opensource-repos/vector/diskann/diskann-linalg/src/lib.rs#L240-L294)：断言式长度检查、LAPACK 契约注释与对随机正交矩阵的约定。
- [实现层的视图构造与累积模式](/D:/opensource-repos/vector/diskann/diskann-linalg/src/faer.rs#L17-L125)：`Transpose::call` 分派、`beta` 的自行处理、三角 `matmul` 的 `BlockStructure` 标记。
- [转置标志的两种转发](/D:/opensource-repos/vector/diskann/diskann-linalg/src/common.rs#L6-L44)：`is_transpose`、`forward`、`call` 的差别与惰性求值意图。

## 参考

- [DiskANN 源码：diskann-linalg](https://github.com/microsoft/DiskANN/tree/main/diskann-linalg)：本页依据的源码位置；未在本机编译该 crate，未运行其 Rust 测试。
- [faer 的矩阵乘接口](https://docs.rs/faer/latest/faer/linalg/matmul/index.html)：`Accum` 与 `BlockStructure` 的语义来源；本页只用源码中的调用方式核对，不引用未验证的性能数据。

## 与主核 / AI 的关系

量化与旋转预处理都建立在这层矩阵运算之上：一次形状校验失败意味着后续所有派生矩阵都不必计算，一次 `beta` 语义理解错误则会让「累加」变成「覆盖」而不报错。对以向量检索为基础的模型流程而言，这类外壳的契约（只支持行主序稠密、输入可能被破坏、下三角只写一半）会直接影响缓存复用与中间结果的可重复性，不能默认它们与通用 BLAS 完全等价。
