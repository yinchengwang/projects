---
project: milvus
feature: distance
title: 距离计算与校验
page_type: feature
schema_version: 1
refs:
  - path: ./pkg/util/distance/calc_distance.go
    symbols: [L2ImplPure, IPImplPure, CosineImplPure, ValidateMetricType, CalcFloatDistance]
---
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
