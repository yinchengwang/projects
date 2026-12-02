---
project: diskann
feature: pipnn-quantization
title: PiPNN 无搜索建图与量化体系
page_type: feature
schema_version: 1
refs:
  - path: diskann/src/graph/pipnn/mod.rs
    symbols: [build_graph, Rows, Dataset, Backend, Kernels, leaf_k, c_max, p_samp, fanout, max_depth]
  - path: diskann-quantization/src/product/train.rs
    symbols: [LightPQTrainingParameters, TrainQuantizer, ncenters, lloyds_reps, BasicTable]
  - path: diskann-quantization/src/scalar/train.rs
    symbols: [ScalarQuantizationParameters, standard_deviations, train]
---
## 一句话职责

用「重叠叶 → 叶内近邻 → RobustPrune」三步构建 Vamana 图，不需要图搜索；同时提供 PQ / 标量 / MinMax 等量化训练的统一实现。

## 机制是什么

`diskann/src/graph/pipnn/mod.rs` 的模块文档把 PiPNN 定义为「Provider-independent graph construction」，并明确「builds a graph without graph search, in three steps」：

1. 数据集被切分成**重叠的叶**（leaf，每叶最多 `c_max` 个点）；
2. 每个点在它所在的每个叶里选 `leaf_k` 个最近邻，选中的配对组成该点的候选列表；
3. 每条超过目标度的候选列表用 Vamana RobustPrune 剪掉。

文档特别说明边界：「The build links dataset points only. It does not select start points, quantize, serialize, or search the graph.」——**PiPNN 只产图，起点/量化/序列化/搜索全部留给上层**。这与 a01 的 `robust_prune` 形成清晰分工：PiPNN 负责「候选从哪来」，RobustPrune 负责「候选怎么剪」。

默认参数写在模块顶部文档：`c_max = 512`、`p_samp = 0.005`、`max_leaders = 1000`、`fanout = [10, 3]`、`max_depth = 30`、`leaf_k = 2`。注释解释：每个点大约加入 30 个叶（fanout 的乘积 10×3），`c_max` / fanout / `leaf_k` 越大，候选越多越近，召回越高但构建越慢。`seed()` 注释很有价值：「A build with the same seed and data samples the same leaves, so a caller can log it to repeat a build」——**可复现性是显式设计目标**。

`ConfigError` 校验 `p_samp ∈ (0,1]`、`fanout` 非空、`max_depth >= fanout 层数`、`max_leaders >= 2`；`DatasetError` 校验至少一个点、至少一维、点数不超 u32 图 ID 上限。

## 怎么实现的

实现上用两个 trait object 抹掉类型差异：`Backend` 通过 `inner::Dataset` trait object 读行，`Kernels` 通过 trait object 按 metric 与 CPU 选分区/叶核；「The element type, architecture and metric stay behind these objects, so the steps compile once. Each step takes ownership of the previous output and frees it when it returns.」——**每步独占上一步输出，所有权即内存释放时机**。

量化侧在 `diskann-quantization`：`LightPQTrainingParameters::new(ncenters, lloyds_reps)` 实现 `TrainQuantizer`，`train` 用 kmeans 对每个 partition 聚类，返回 `BasicTable`；文档列出错误条件（取消请求、NaN/无穷）与 panic 条件（`data.nrows() != schema.dim()`）。`ScalarQuantizationParameters` 的训练步骤写得很细：算 medoid → 各维标准差 → 取最大标准差 s → `dyn = 2.0 * standard_deviations * s` → `scale = dyn / (2^NBITS - 1)`，超出动态范围的值被 clamp；注释还明确「This function is single threaded」。`MinMaxQuantizer` 支持 `try_deserialize` / `serialize`，并有 `build_minmax_max_sim::<A_BITS, B_BITS>` 按位宽生成 SIMD kernel。**三种量化器覆盖「高精度 PQ / 轻量标量 / 位打包 MinMax」三档成本**。

## 关键取舍

**源码事实：** `diskann/src/graph/pipnn/mod.rs`（1084 行）模块文档逐字写「PiPNN builds a graph without graph search, in three steps」，并声明不选择起点、不量化、不序列化、不搜索。默认 `C_MAX = 512`、`P_SAMP = 0.005`、`MAX_LEADERS = 1000`、`FANOUT = [10, 3]`、`MAX_DEPTH = 30`、`LEAF_K = 2`。`diskann-quantization/src/scalar/train.rs` 的 `ScalarQuantizationParameters::train` 注释给出四步算法与 `scale = dyn / (2.pow(NBITS) - 1)`，并标注单线程。`product/train.rs` 的 `LightPQTrainingParameters` 实现 `TrainQuantizer`，返回 `BasicTable`。

**架构推论：** 「无搜索建图」把建图复杂度从 O(n × 搜索) 降到近邻选择 + 剪枝，适合超大规模预构建。

**架构推论：** 「trait object 抹平架构差异」让同一份建图代码同时编译到 x86 / aarch64，SIMD 差异在 kernel 层——与 `diskann-wide` 的分层一致。

**架构推论：** 「seed 可记录」让索引构建成为可审计实验，这是科研级库与产品级库的重要差别。

**架构推论：** 「量化器三档」把内存/精度/速度做成可插拔选择，而不是单一「全精度或 PQ」的二选一。

**而有一处主核明显更强：** PG 的 `CREATE INDEX` 可通过 `pg_settings` 与 `EXPLAIN` 追溯参数与选择率，`pg_index.indisready/indisvalid` 标记构建阶段；DiskANN 的 PiPNN 构建没有等价的系统目录，seed 只靠调用方日志记录。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann/src/graph/pipnn/mod.rs` | `build_graph` | 详见正文分析 |
| `diskann/src/graph/pipnn/mod.rs` | `Rows` | 详见正文分析 |
| `diskann/src/graph/pipnn/mod.rs` | `Dataset` | 详见正文分析 |
| `diskann/src/graph/pipnn/mod.rs` | `Backend` | 详见正文分析 |
| `diskann/src/graph/pipnn/mod.rs` | `Kernels` | 详见正文分析 |
| `diskann/src/graph/pipnn/mod.rs` | `leaf_k` | 详见正文分析 |
| `diskann/src/graph/pipnn/mod.rs` | `c_max` | 详见正文分析 |
| `diskann/src/graph/pipnn/mod.rs` | `p_samp` | 详见正文分析 |
| `diskann/src/graph/pipnn/mod.rs` | `fanout` | 详见正文分析 |
| `diskann/src/graph/pipnn/mod.rs` | `max_depth` | 详见正文分析 |
| `diskann-quantization/src/product/train.rs` | `LightPQTrainingParameters` | 详见正文分析 |
| `diskann-quantization/src/product/train.rs` | `TrainQuantizer` | 详见正文分析 |
| `diskann-quantization/src/product/train.rs` | `ncenters` | 详见正文分析 |
| `diskann-quantization/src/product/train.rs` | `lloyds_reps` | 详见正文分析 |
| `diskann-quantization/src/product/train.rs` | `BasicTable` | 详见正文分析 |
| `diskann-quantization/src/scalar/train.rs` | `ScalarQuantizationParameters` | 详见正文分析 |
| `diskann-quantization/src/scalar/train.rs` | `standard_deviations` | 详见正文分析 |
| `diskann-quantization/src/scalar/train.rs` | `train` | 详见正文分析 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)

## 与主核 / AI 的关系

PiPNN 的无搜索建图与量化训练，同主核（多模态数据库内核 `engine/db/`）的索引构建与数据编码在「如何把高维数据压成可检索结构」上同构，但可复现性与可观测性的落点不同。

**其一，无搜索建图 vs COPY 批量导入。** PiPNN 用「重叠叶 → 叶内近邻 → 剪枝」直接构边，不做逐点图搜索，对应 PG 的 `COPY` 批量装载后一次性 `CREATE INDEX`——**「离线批量构建比在线逐条插入更快」**。PG 的导入进度可通过 `pg_stat_activity` 看，DiskANN 只靠日志。

**其二，量化 vs TOAST。** PQ / 标量 / MinMax 把高维向量压成紧凑编码，对应 PG 的 TOAST 把大字段压缩/外存化——**「大对象要按访问特征分层压缩」**。TOAST 策略写在 `pg_class.reltoastrelid` 可查，DiskANN 的量化类型只在 `QuantizationType` 枚举里。

**其三，seed 可复现 vs 事务日志。** `Config::seed()` 注释说相同 seed 与数据采样到相同叶，可记录以复现构建，对应 PG 的 WAL 让索引变更可重放——**「构建过程要可重演」**。但 PG 的 LSN 是系统级、可查询的，DiskANN 的 seed 只是调用方日志里的一个数。

**其四，trait object 抹平架构差异 vs 算子类分派。** `Backend` / `Kernels` 把元素类型、架构、度量藏在 trait object 后，对应 PG 的 operator class 按类型分派索引方法——**「同一算法适配多种数据表示」**。

**其五，量化三档 vs 存储参数。** PQ/标量/MinMax 三档对应 `pg_class.reloptions` 的 `fillfactor` / `toast_tuple_target` 等可调存储参数——**「成本轴要显式化」**。

**而有一处主核明显更强：**「构建可复现且可审计」。PG 的 WAL + `pg_current_wal_lsn()` + `pg_stat_progress_create_index` 让「何时、以何参数、构建了什么」有系统级记录；DiskANN 只把 seed 留给调用方自行记录，没有内建审计。

对 agent 的启示有五条。其一，**「批量构建优先于逐条」**：大规模知识库先用离线流水线。其二，**「压缩分层」**：高维记忆要按访问频率选量化档位。其三，**「随机性要记录种子」**：可复现实验是 agent 迭代的前提。其四，**「架构差异藏在 trait 后」**：同一检索逻辑跨硬件。其五，**「构建审计要有系统记录」**：不能靠调用方日志。
