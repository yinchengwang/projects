---
project: milvus
feature: distance
title: 距离计算与校验
page_type: feature
schema_version: 2
refs:
  - path: ./pkg/util/distance/calc_distance.go
    symbols: [L2ImplPure, IPImplPure, CosineImplPure, ValidateMetricType, CalcFloatDistance]
---

<figure class="wiki-viz" data-viz="milvus-e02-distance" data-kind="flow-chart" data-title="Milvus 距离计算与校验：L2、IP、Cosine 的纯 Go 实现与并发矩阵"></figure>

## 一句话职责

`calc_distance.go` 提供 L2/IP/Cosine 的纯 Go 标量实现、度量字符串校验和批量距离计算：先严格检查维度与向量长度，再按每个左向量启动一个 goroutine 并发算完整距离矩阵。

## 机制是什么

文件顶部有一段关键注释：“Delete in #25663 Remove calc_distance / Add back partially as clustering feature needs to calculate distance between search vector and clustering center”。也就是说它不是查询主路径的高性能内核，而是聚类等场景需要的独立小工具，因此实现刻意保持“纯”与可读。

三个 `*ImplPure` 都是对 `[]float32` 的直白循环：
- `L2ImplPure(a, b)` 累加 `(a[i]-b[i])*(a[i]-b[i])`，返回平方欧氏距离，不开根；
- `IPImplPure(a, b)` 累加 `a[i]*b[i]`；
- `CosineImplPure(a, b)` 在一趟循环里同时累加 `sum`、`normA`、`normB`，返回 `sum / sqrt(normA*normB)`。

紧接着三个可替换函数变量 `L2Impl`、`IPImpl`、`CosineImpl` 默认指向 Pure 实现。注释和结构允许在构建标签/初始化路径里换上 SIMD/汇编实现，而上层批量函数只认这些变量。

度量名常量只有 `L2`、`IP`、`COSINE`（全大写字符串）。`ValidateMetricType` 先拒绝空串（`metric type is empty`），用 `strings.ToUpper` 归一化后检查三者，成功返回大写形式，失败返回原名与 `invalid metric type`。这是“大小写不敏感、结果规范化”的输入处理，和查询路径的度量枚举保持一致。

### 为什么保留 Pure 实现

胖的 SIMD 版本要靠指令集检测与派发；这组纯 Go 函数是可读的参考实现，也是没有 SIMD 的架构的兜底。

### 为什么并发粒度是左向量

每个左向量与所有右向量算距离彼此独立：按行划分天然无冲突，所以不需要同步原语。

### 可替换实现的意义

SIMD 与汇编实现能在不改上层代码的情况下接入 —— 变量做派发点是 Go 里最轻的抽象。

### 一处文件各司其职

这个文件只有三件事：纯函数算距离、校验命令行式的输入、用 goroutine 铺开矩阵 —— 没有索引结构、没有存储。

## 怎么实现的

`ValidateFloatArrayLength(dim, length)` 要求 `length != 0 && length%dim == 0`，否则 `invalid float vector length`。注意它没有显式检查 `dim > 0`，这一步由 `CalcFloatDistance` 前置完成。`CalcFFBatch` 按 `rightNum = len(right)/dim` 逐个右向量计算距离；switch 只处理 L2/IP/COSINE，其他度量保持 `distance := -1.0` 初始值，说明调用方必须先校验。

`CalcFloatDistance(dim, left, right, metric)` 是公开入口：
1. `dim <= 0` 直接报 `invalid dimension`；
2. 用 `strings.ToUpper` 归一化并校验度量，非法报 `invalid metric type`；
3. 分别对 `left` 与 `right` 调 `ValidateFloatArrayLength`，失败直接返回；
4. 计算 `leftNum = len(left)/dim`、`rightNum = len(right)/dim`；
5. 分配 `distArray := make([]float32, leftNum*rightNum)`；
6. 对 `i in [0,leftNum)` 为每个左向量启动一个 goroutine，`CalcFFBatch(...)` 写 `distArray[i*rightNum+j]`；
7. `waitGroup.Wait()` 后返回结果。

源码注释写着“Multi-threads to calculate distance. TODO: avoid too many go routines”。这意味着并发度是左向量数量而非 CPU 核数——如果左向量很多，会创建大量 goroutine；但每个 goroutine 内部写的是result 数组中自己独占的一段，没有数据竞争。

错误全部用 `merr.WrapErrParameterInvalidMsg` 生成，把维度/长度/度量错误归类为参数错误，而不是内部错误；这与调用方“先验证用户输入、再计算”的预期一致。

### 函数变量做派发

上层调 L2Impl 而不是 L2ImplPure —— 变量默认指向 Pure，构建标签里可改指向别的实现，这就是 Go 里常见的可替换点。

### 度量校验与经口规范

ValidateMetricType 归一化后返回大写，invalid metric type 错误里带着原名 —— 调用方一眼看出传了什么。

### 错误包装的用意

merr.WrapErrParameterInvalidMsg 把错误归类为参数无效 —— 上层按错误类型决定返回给用户的提示。

## 关键取舍

**源码事实：** `pkg/util/distance/calc_distance.go`（147 行）顶部注释为“Delete in #25663 Remove calc_distance / Add back partially as clustering feature needs to calculate distance between search vector and clustering center”；`L2ImplPure` 返回平方和而不开根；`CosineImplPure` 返回 `sum / sqrt(normA*normB)`；`CalcFloatDistance` 注释写“Multi-threads to calculate distance. TODO: avoid too many go routines”；并发写法对每个左向量 `go CalcWorker(i)`。

**架构推论：**

- Pure 实现保证确定性与可测试性，可替换函数变量给性能优化留入口。
- 先校验维度/长度/度量再并发，避免无效输入触发大片 goroutine 后的失败。
- 每行一个 goroutine 的写区间互不重叠，省掉锁，但 goroutine 数随 leftNum 线性增长。
- 用参数错误而非内部错误分类，让上游能给出“你的输入有问题”的明确反馈。

而有一处主核明显更强：`engine/db/` 的向量算子有 SIMD 派发与 `vec_bench` 对照基准，并能在 `EXPLAIN ANALYZE` 里报告扫描规模；这里只是朴素循环，且没有任何耗时/吞吐度量。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/util/distance/calc_distance.go` | `L2ImplPure` / `IPImplPure` / `CosineImplPure` | 三种标量距离实现 |
| `pkg/util/distance/calc_distance.go` | `ValidateMetricType` | 度量字符串校验与归一化 |
| `pkg/util/distance/calc_distance.go` | `CalcFloatDistance` | 批量并发距离矩阵计算 |
| `pkg/util/distance/calc_distance.go` | `L2Impl` / `IPImpl` / `CosineImpl` | 可替换的函数变量 |

## 参考

- [Milvus distance 源码](https://github.com/milvus-io/milvus/blob/master/pkg/util/distance/calc_distance.go)
- [Milvus 相似度度量文档](https://milvus.io/docs/metric.md)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

三个 Pure 函数对应 `engine/db/` 的暴力扫描路径，但主核有 SIMD/索引加速与 `vec_bench` 基准对比；这里只是聚类中心的参考实现。函数变量 `L2Impl` 等类似主核在不同 CPU 特性下派发不同距离内核。

`CalcFloatDistance` 的“每行一个 goroutine”与主核并行 Hash Join 的 worker 划分同族，都是按输入行分片写独立输出区；区别是主核受 work_mem 与并行度参数约束，这里没有上限。`ValidateMetricType` 对应主核对 operator 类的严格校验，错误码用参数错误。

给 agent 的启示：

1. 保留可读的纯实现作为基准，优化实现可在同一函数变量入口替换。
2. 批量计算前先校验全部输入，失败要早且错误分类要准确。
3. 并发分片写独立输出区可以避免锁，但要警惕 goroutine 无上限。
4. 对计算密集路径加基准与耗时观测，不要只靠正确性测试。
5. 度量名大小写归一化后再比较，输出统一形式，减少下游歧义。

## 先讲个场景

### 场景一：既是工具也是可读参考

文件顶部注释：Delete in #25663 Remove calc_distance / Add back partially as clustering feature needs to calculate distance between search vector and clustering center —— 它被删过又被请回来，因为聚类需要它。

### 场景二：算一个距离

L2ImplPure(a, b) 累加 (a[i]-b[i])*(a[i]-b[i])，返回平方欧氏距离不开根；IP 累加 a[i]*b[i]；Cosine 一趟循环里同时累加 sum、normA、normB。

### 场景三：批量算矩阵

CalcFloatDistance(dim, left, right, metric) 返回 leftNum 乘 rightNum 的 float32 矩阵 —— 每个左向量一个 goroutine。

### 场景四：度量名大小写混着用

ValidateMetricType 用 strings.ToUpper 归一化，成功返回大写形式，失败返回原名与 invalid metric type。

### 场景五：换成 SIMD 实现

三个函数变量 L2Impl、IPImpl、CosineImpl 在构建标签或初始化路径里可以被换成 SIMD 与汇编版本 —— 上层只认变量名。

### 场景六：聚类中心要算距离

聚类时每个搜索向量都要和聚类中心算一次距离 —— calc_distance 被请回来正是因为这些场景。

### 场景七：非法度量先报错

度量名传错时先由 ValidateMetricType 报 invalid metric type，而不是算出一堆 -1.0 —— 参数错误在入口处就挡住。

### 场景八：被删过又被请回来

#25663 删掉了 calc_distance，之后因为聚类需要又把一部分加回来 —— 文件头的这段注释就是它的来历。

## 数据结构长什么样

### 输入的两个数组

left 与 right 是 []float32，按一维展开：第 i 个向量的第 j 维是 a[i*dim + j] —— 与 faiss 的 row-major 布局一致。

### 结果矩阵

distArray := make([]float32, leftNum*rightNum)，第 i 行第 j 列是 distArray[i*rightNum + j] —— 与「左向量个数」做行。

### 三种度量的返回

L2 返回平方欧氏距离（不开根）、IP 返回点积、Cosine 返回 sum / sqrt(normA*normB) —— 三种度量的返回值语义完全一致地是「越大越相似还是越小越近」由调用方自己记。

### impl 函数变量

L2Impl、IPImpl、CosineImpl 是可替换的函数变量，默认指向 *ImplPure —— 上层批量函数只认这些变量。

### 度量常量

L2、IP、COSINE 三个全大写字符串 —— ValidateMetricType 校验后返回它们的 capitalized 形式。

### errType 与参数错误

错误都用 merr.WrapErrParameterInvalidMsg 生成 —— 维度、长度、度量错都归为参数错误。

### CalcFFBatch 的签名

按 rightNum = len(right)/dim 逐个右向量算距离 —— switch 只处理 L2、IP、COSINE，其他度量保持 distance := -1.0 初始值。

### dim 与两个数组的关系

dim 是每向量维度，leftNum = len(left)/dim —— 长度必须整除才说明数据成批。

### 返回值与内存所有权

distArray 由函数内 make 分配并返回 —— 调用方拿到的是独立数组，不再引用输入。

### 三种度量的语义

L2 是平方欧氏距离（越小越近）、IP 是点积（越大越相似）、Cosine 是余弦相似度（在 -1 到 1 之间）—— 方向完全不同，调用方别混。

### 错误类型的归属

dim <= 0、长度不整除、度量非法都是 merr.WrapErrParameterInvalidMsg 包装的参数错误 —— 与内部错误区分。

### 并发使用的结构

waitGroup 与 goroutine：每个左向量一个，各自写 distArray 的一行 —— 没有锁、没有通道，只有 wait 等待。

### 左向量与右向量不分主次

left 与 right 数组的语义对称：矩阵的行是 left、列是 right —— 换一下就得到转置矩阵。

### 返回错误而非 panic

所有失败路径都返回 error（merr 包装），而不是 panic —— 与 Go 库函数的惯例一致。

### 空输入的边界

length 为 0 会被拒；dim > 0 但 left 为空时 length%dim 为 0 且 length != 0 不成立 —— 先报错。

### float32 的精度

计算结果用 float32 存 —— 距离可能很大时要注意精度，累加过程用 float32 而不是 float64。

### 一次调用的三个输入

dim、left、right 三个输入决定了一切：长度、形状、结果大小 —— 除此之外没有别的状态。

### 函数是纯的

CalcFloatDistance 不改输入、不用全局状态（除函数变量指向的实现）—— 相同输入得到相同结果，可重入。

### 距离的映射关系

L2 是「越小越近」，IP 与 Cosine 是「越大越相似」—— 返回值语义随度量而变，没有统一成「分数」。

### 长度检查的实现

ValidateFloatArrayLength 只做两个比较：length != 0 与 length%dim == 0 —— 没有分配、没有拷贝，是纯算术校验。

### 两个数组维度一致

left 与 right 的向量维度必须是同一个 dim —— 它们共用参数，调用方不能给不同的维度。

### 错误信息里的值

参数错误消息里通常带实际值与期望值 —— 便于定位是哪个输入不对。

### 并发安全

函数本身不共享可变状态；函数变量只在初始化时设好，运行期改它会引入数据竞争 —— 不要在并发中改。

## 一次操作里数据怎么变

### 一次 CalcFloatDistance 的七步

① dim <= 0 报 invalid dimension；② strings.ToUpper 归一化并校验度量；③ 左右数组各自 ValidateFloatArrayLength（length != 0 && length%dim == 0）；④ 算 leftNum 与 rightNum；⑤ 分配 distArray；⑥ 对 i in [0,leftNum) 每个左向量启动一个 goroutine，CalcFFBatch 写 distArray[i*rightNum+j]；⑦ waitGroup.Wait() 后返回。

### 一次 ValidateFloatArrayLength

要求 length != 0 且 length%dim == 0，否则 invalid float vector length —— 它不显式检查 dim > 0，那一步由 CalcFloatDistance 前置完成。

### 一次并发写

每个 goroutine 写 result 数组中自己独占的一段（第 i 行），没有数据竞争 —— 并发度是左向量数量而非 CPU 核数，注释 TODO: avoid too many go routines。

### 一次 Cosine 的归一化

CosineImplPure 里 normA、normB 同时累加 —— 一趟循环里同时得到点积与两个范数，省一次遍历。

### 一次校验顺序

dim <= 0 先查 → 度量归一化校验 → 左右长度各自检查 —— 顺序错了错误信息会误导。

### 一次 Cosine 的两趟数据

sum、normA、normB 在一趟循环里同时累加 —— 一次遍历同时得到点积与两个范数。

### 一次调度的开销

左向量很多时会创建大量 goroutine —— 源码注释的 TODO 就是建议改成按 CPU 核数分批。

### 一次失败的分支

CalcFFBatch 的 switch 里 for 其他度量保持 distance := -1.0 初始值 —— 没走到的分支不会报错。

### 一次矩阵分配的大小

leftNum 乘 rightNum 个 float32 —— 两边都是百万级时矩阵就是万亿元素，分配会失败，调用方要分块。

### 一次 CalcFFBatch 的 switch

L2 走 L2Impl、IP 走 IPImpl、COSINE 走 CosineImpl → distance := 初始值保持 -1.0 —— 三种度量三条分支。

### 一次左向量数与 goroutine 数相等

for i in [0, leftNum) 里 go func —— 没有 worker pool，没有信号量限制并发。

### 一次 WaitGroup 的等待

waitGroup.Wait() 在循环结束后才调 —— 期间所有 goroutine 并行跑，最后汇总完才返回。

### 一次 ValidateMetricType 的失败返回

失败时返回 (原名, error) —— 原名保留大小写，方便报错时显示用户输入。

### 一次 dim 的边界

dim <= 0 报 invalid dimension；dim 很大时 length%dim 仍要先整除，否则长度检查先失败。

### 一次右向量数为零

rightNum 为 0 时结果数组是空的 —— 循环一次也不跑，返回空矩阵。

### 一次 Cosine 的除法

返回 sum / sqrt(normA*normB)：norm 是先算平方和再开方，而不是先开方再累加 —— 与公式一致。

### 一次 L2 的开根取舍

L2ImplPure 不开根：返回平方欧氏距离 —— 比较排序不变，但数值不是欧氏距离，返回给外部时要说明。

### 一次 IP 的零开销

IPImplPure 只累加 a[i]*b[i]：没有归一化、没有开根 —— 三种实现里最便宜的一个。

## 边界与常见误解

- 「L2 返回的是开根后的距离」：不开根，返回平方欧氏距离 —— 比较大小与开根后一致，但数值不是欧氏距离。
- 「ValidateFloatArrayLength 会校验 dim」：不会，它只查 length != 0 且 length%dim == 0；dim <= 0 由 CalcFloatDistance 前置检查。
- 「度量名必须大写」：不必，strings.ToUpper 归一化后比较；但返回值是大写形式。
- 「非法度量会被兜底」：CalcFFBatch 的 switch 只处理 L2/IP/COSINE，其他度量保持 -1.0 初始值 —— 调用方必须先校验。
- 「并发度与 CPU 核数一致」：不，每个左向量一个 goroutine，源码注释自己写着 TODO: avoid too many go routines。
- 「空向量数组也能算」：length 为 0 会被 ValidateFloatArrayLength 拒掉（length != 0 检查）。
- 「这个函数在查询主路径上」：文件头注释说得很清楚 —— 它是聚类等场景需要的独立小工具，不是高性能内核。
- 「Cosine 的零向量怎么办」：源码里没有显式保护，norm 为 0 会导致 0 除 0 —— 调用方要自己避免零向量。

- Cosine 的数值范围：正常在 -1 到 1；但 zero 向量没保护会得 NaN —— 调用前要过滤零向量。
- 整数度量：这些函数只吃 float32；int8 与 binary 的距离不在这个文件。

- 并发度的真相：并发度是左向量数量而非 CPU 核数；左向量过万时 goroutine 数也过万。
- 返回数组的形状：distArray 是 leftNum 乘 rightNum，若调用方把 left 与 right 当反了，矩阵是转置的。

- 没有向量池：每次调用都新分配结果矩阵 —— 高频小矩阵调用时分配开销不可忽略。
- 没有位宽变体：float32 之外的向量类型（float16、binary）不出现在这个文件里。
