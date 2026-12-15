---
project: qdrant
feature: scalar-quantile-interval
title: 码本训练分位：quantile 截断定标量编码区间
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/types.rs
    symbols: [ScalarQuantizationConfig, quantile, mismatch_requires_rebuild, memory_placement]
  - path: lib/quantization/src/quantile.rs
    symbols: [find_quantile_interval, take_random_vectors, SAMPLE_SIZE, find_min_max_from_iter]
  - path: lib/quantization/src/encoded_vectors_u8.rs
    symbols: [alpha_offset_from_min_max, find_alpha_offset_size_dim, encode_value, encode_int8_query, postprocess_score]
  - path: lib/quantization/src/encoded_vectors.rs
    symbols: [DistanceType, VectorParameters]
---

# 码本训练分位：quantile 截断定标量编码区间

## 先讲个场景

标量量化把每个浮点维度映到一个字节。要映，得先知道值域从哪到哪——最低值记为 `offset`，最高值减最低值除以 127 得到步长 `alpha`，然后每个值按 `(value - offset) / alpha` 取整。问题出在离群点：如果一百万条向量里混进几条数值特别大的异常向量，用全量极值定 `min/max` 就会把值域撑得很宽，绝大多数正常值挤在码表中间很窄的几档里，127 个档位白白浪费，量化精度反而下降。

`ScalarQuantizationConfig` 的 `quantile` 参数就是用来掐掉这些尾巴的。它是一个 0.5 到 1.0 之间的浮点，语义是"保留中间多大比例的值域"：`quantile=0.99` 表示两头各砍掉 0.5% 后取剩下的范围定 `offset/alpha`。离群点被夹到端点（截断），中间的正常值重新摊满 127 档。数值上调到 1.0 或不设置，则退回用全量极值——也就是不截断。

这里有个容易误解的点：`quantile` 越大，保留的比例越高、截断越少、区间越宽，异常值对码表的拉伸越严重；`quantile` 越小，砍得越狠、区间越窄、截断越猛。所以它是一个权衡旋钮，不是"越大越好"。这一页从分位截断的动机出发，拆到采样与 `select_nth_unstable_by` 的边界搜索、区间到 `alpha/offset` 的换算、截断对分布的影响，以及它与 TurboQuant 逐坐标分位的区别。

<figure class="wiki-viz" data-viz="qdrant-scalar-quantile-sample-steps" data-kind="step-machine" data-title="扫描样本统计分位定编码上下限：采样、选第 k 小、取上下界的推进"></figure>

## 一句话职责

`quantile` 是 `ScalarQuantizationConfig` 里的可选分位参数（范围 0.5–1.0）：训练标量码本时由 `find_quantile_interval` 从采样值里对称裁掉两头 `(1-quantile)/2` 的分位、取中间段的上下界，再换算成 `alpha/offset`，让离群值被截到端点、正常值摊满 127 档；不设置或取 1.0 则用全量极值。

## 机制是什么

### 它解决什么

**第一，抗离群点。** 全量极值对异常值极其敏感——一条极端向量就能撑大整个值域。分位截断把两端固定比例的值排除在定界之外，超出边界的值在 `encode_value` 里被 `clamp(0, 127)` 夹到端点。码本因此聚焦在绝大多数数据的分布上。

**第二，把 127 个档位用在刀刃上。** 区间越贴合主体分布，`alpha` 越小，相邻档位代表的真实值差越细，量化误差越低。截断换来的是"有效档位增多"——同样的 127 档覆盖更窄、更有代表性的范围。

**第三，成本可控。** `find_quantile_interval` 不是把全部数据读进来排序，而是用 `take_random_vectors` 抽最多 `SAMPLE_SIZE=5000` 条向量，再对采样后的扁平值数组做两次 `select_nth_unstable_by`（选第 k 小，O(n) 均摊）而不是全排序。样本量与数据量解耦，超大库训练也不会爆炸。

### 它不解决什么

- **不是无损编码。** 截断本身是有损的——超界值被夹到端点，丢失了精确幅度。
- **不处理多向量。** 这里讲的是单向量标量量化；多向量另有存储分支。
- **不是逐坐标分位。** 标量 int8 的 `find_quantile_interval` 对所有维度共用一个区间；TurboQuant 才用 `find_quantile_interval_per_coordinate_with_preprocess` 逐坐标算区间。
- **不实时生效。** 改 `quantile` 会触发配置失配检测与后台重建段，不是查询时旋钮。
- **不改变距离度量。** 区间只影响码本，`DistanceType` 的 Dot/Cosine/L1/L2 换算在别处完成。

### 上下游是谁

- **配置入口**：`ScalarQuantizationConfig.quantile`，`#[validate(range(min = 0.5, max = 1.0))]` 校验范围。
- **采样与定界**：`quantile.rs` 的 `find_quantile_interval` → `take_random_vectors` 抽样 → `select_nth_unstable_by` 取中间段 → `find_min_max_from_iter` 出上下界。
- **换算**：`encoded_vectors_u8.rs` 的 `alpha_offset_from_min_max` 把 `(min, max)` 变成 `(alpha, offset)`。
- **编码**：`encode_value` 把值夹到 0..127；`encode_int8_query` 用同一参数编码查询。
- **回分**：`postprocess_score` 用 `multiplier` 与两侧 offset 把整数分还原成近似距离。

## 数据结构长什么样

### ScalarQuantizationConfig：带范围的选项

`ScalarQuantizationConfig` 有 `r#type: ScalarType`（当前只有 Int8）、`quantile: Option<f32>`、`always_ram`（废弃）与 `memory`。`quantile` 的 serde 标注是 `skip_serializing_if = "Option::is_none"`，校验注解 `#[validate(range(min = 0.5, max = 1.0))]` 把范围写死在配置层。文档注释说得很直白："Expected value range in [0.5, 1.0]. If not set - use the whole range of values."——`None` 就是全量极值。

### 采样：take_random_vectors

`take_random_vectors` 用 `rand::seq::index::sample` 在 `0..count` 里无放回抽 `min(count, SAMPLE_SIZE)` 个下标，排序后升序扫描输入迭代器，命中下标才收下向量。`SAMPLE_SIZE` 常量是 5000。源码注释给出采样合理性的依据：分位估计的方差只与样本数 R 有关，把 count 条全读进来并不比 R 个独立同分布样本更准，只是多付 I/O 与计算。这是"抽样代替全扫"的理论背书。

### 分位边界：两次 select_nth

`find_quantile_interval` 把采样向量所有维度摊平到一个 `Vec<f32>`。`cut_index = min((len-1)/2, (selected_count × (1-quantile)/2) as usize)`，再 `max(cut_index, 1)`。接着用 `select_nth_unstable_by` 取 `data_slice_len - cut_index` 处切分，再在头部切片上取 `cut_index` 处切分，留下的中间段交给 `find_min_max_from_iter` 出 `(min, max)`。注意这是两次"第 k 小"选择而非全排序——均摊 O(n)，且只关心两个边界，不需要完整顺序。

### 一个全局区间 vs 逐坐标区间

标量 int8 路径把全部维度的数值摊在一个数组里，得到一个对全向量通用的 `(min, max)`，因此所有维度共享同一 `alpha/offset`。这与 TurboQuant 的 `find_quantile_interval_per_coordinate_with_preprocess` 形成对比——后者用 P-square 估计器逐坐标算上下界，还带 preprocess（旋转）。理解这个区别很关键：标量量化的分位是"全局一把尺"，TQ 的是"每维一把尺"。

### 退化路径

`find_quantile_interval` 在 `count < 127` 或 `quantile >= 1.0` 时返回 `Ok(None)`，调用方 `from_parameters` 就退回 `find_alpha_offset_size_dim(calibration_data)` 算全量极值。换句话说：小样本（不足 127 条）与 `quantile=1.0` 都自动退化为不截断。这不是错误，而是防止样本太少时分位估计失真。

### 摊平数组的边界守卫

摊平后还有两道小守卫：`data_slice_len < 4` 时返回 None（值太少不足以定界），`selected_values.len() < 2` 时也返回 None。`cut_index` 先被 `min` 压到不超过 `(len-1)/2`，再被 `max(cut_index, 1)` 兜底到至少 1，防止 `quantile` 接近 1 时算出 0 导致切不动。这些边界处理让极端参数不崩，而是安全退化——训练阶段最怕的就是边角参数把建段整个搞挂。

### 取消标志与向量参数

`find_quantile_interval` 收一个 `&AtomicBool` 的 `stopped`：抽样循环每次迭代都 `load(Ordering::Relaxed)`，一旦优化被取消就返回 `EncodingError::Stopped`。大库抽样也要能被打断。定界完成后，`VectorParameters` 带上 `dim`、`distance_type`、`invert` 与废弃的 `deprecated_count`——其中 `distance_type` 决定 `multiplier` 用哪个 `alpha` 幂，`invert` 决定最终取不取负。码本参数与距离语义在这里会合。

### 对齐 padding 与码长

标量码并非简单"每维一字节"。`get_actual_dim` 把 `dim` 向上取整到 `ALIGNMENT` 的倍数，`get_quantized_vector_size` 返回 `actual_dim + ADDITIONAL_CONSTANT_SIZE`——多出的常量区存每个向量自己的 `offset`（`parse_vec_data` 用 `read_unaligned` 读出）。所以一条码既有按分位定出的全局 `(alpha, offset)`，又有逐向量保存的 offset，后者让 `postprocess_score` 能把每个向量自己的偏移补回去。分位定的是全局刻度，逐向量偏移补的是个体残差，两者配合才是完整的近似分。

<figure class="wiki-viz" data-viz="qdrant-scalar-quantile-width-curve" data-kind="curve-plot" data-title="quantile 提高时区间宽度与量化误差的变化：过低截断重、过高拉伸大"></figure>

## 怎么实现的

### 第一步：读取配置并校验

训练前，`ScalarQuantizationConfig` 的 `quantile` 经 serde 反序列化并由 `#[validate(range(min = 0.5, max = 1.0))]` 校验。超出范围的配置在建段时被拒绝。`None` 表示不截断——直接走全量极值。

### 第二步：挑校准数据

`from_parameters` 先算 `calibration_data` 与 `calibration_count`——由 `calibration_vectors(orig_data, keep)` 按每点的 `keep` 标志筛出用于拟合的向量。分位不是在所有点上算，而是在校准数据上算。`keep` 让增量场景能只拿一部分点定界。

### 第三步：抽样与摊平

若 `quantile` 为 `Some` 且校准数达标，`find_quantile_interval(calibration_data, dim, calibration_count, quantile, stopped)` 被调用。它先 `take_random_vectors` 抽最多 5000 条，把这些向量的所有维度 extend 进 `data_slice`。`stopped` 原子标志在每次循环里检查，支持训练中途取消。

### 第四步：两次 select 定上下界

`cut_index` 按 `(1-quantile)/2` 算出每头要砍的比例。第一次 `select_nth_unstable_by(len - cut_index)` 把低端切出去，第二次在剩余切片上 `select_nth_unstable_by(cut_index)` 把高端切出去，中间段用 `find_min_max_from_iter` 取最小最大值。若切完不足 2 个值，返回 None 走退化路径。

### 第五步：换算 alpha/offset

`alpha_offset_from_min_max(min, max)` 算 `alpha = (max - min) / 127`、`offset = min`。127 是 int8 量化码的上界（`encode_value` 把值夹到 0..127）。这一步把"值域"翻译成"码本刻度"。

### 第六步：按距离类型算 multiplier

`multiplier` 随 `DistanceType` 变化：Dot/Cosine 是 `alpha * alpha`，L1 是 `alpha`，L2 是 `-2 * alpha * alpha`；`invert` 时取负。注释逐条给出代数推导——因为整数分只保留了码的点积或绝对差，`multiplier` 把 `alpha` 的幂补回去。

### 第七步：编码与截断

`encode_value(value)` 算 `(value - offset) / alpha`，`clamp(0.0, 127.0)` 后 `round`。超出分位上下界的值就是这样被夹到端点的——不是丢弃，而是压到 0 或 127。查询侧 `encode_int8_query` 用同一 `metadata.encode_value` 编码，保证查询与库内码在同一刻度上。

### 第八步：分位变化触发重建

`ScalarQuantizationConfig::mismatch_requires_rebuild` 的实现就是 `self != other`。改 `quantile` 会让段内配置与目标配置不等，被 `ConfigMismatchOptimizer` 选中重建——新段用新分位重训码本。所以 `quantile` 是建段参数，不是查询参数。

<figure class="wiki-viz" data-viz="qdrant-scalar-quantile-code-distribution" data-kind="state-diff" data-title="全量极值定区间与分位定区间的码分布：截断后码聚拢到中间档，有效档位增多"></figure>

## 一次操作里数据怎么变

一次"给标量量化设 `quantile=0.99` 并建段"的数据流：

| 步 | 动作 | 数据状态 | 结果 |
|---|---|---|---|
| 0 | 配置 | `ScalarQuantizationConfig.quantile=0.99` | 待建段 |
| 1 | 筛校准数据 | `calibration_vectors` 按 keep 筛点 | 校准集就绪 |
| 2 | 抽样 | `take_random_vectors` 抽 ≤5000 条 | 样本向量 |
| 3 | 摊平与选界 | 两次 `select_nth_unstable_by` | 中间段上下界 |
| 4 | 换算 | `alpha=(max-min)/127`、`offset=min` | 码本刻度 |
| 5 | 编码 | `encode_value` 夹到 0..127 | 每维一字节 |
| 6 | 打分 | 整数点积 + `postprocess_score` | 近似距离 |

第 3 步是分位截断的核心：砍掉两头各 0.5% 后取中间界。第 5 步超界值被夹到端点——截断在这里真正发生。

### 把 quantile 调到 1.0

`quantile=1.0` 时 `find_quantile_interval` 返回 None，`from_parameters` 退回 `find_alpha_offset_size_dim` 用校准集的全量 `min/max`。区间不再裁剪，离群值完整纳入——码表被拉伸，正常值挤在中间。这与"不设置"完全等价，两条路最终都走全量极值。

### 样本不足 127 条

`count < 127` 同样返回 None 走全量极值。这个阈值写在 `find_quantile_interval` 开头——样本太少时分位估计不可信，宁可不截断。小集合上的标量量化因此默认不享受分位抗离群的好处。

### 一次区间重训的完整链路

把数据流再走一遍：`from_parameters` 拿 `orig_data` 与 `keep` → `calibration_vectors` 筛出校准集 → 若 `quantile=Some` 且达标，`find_quantile_interval` 抽样两次选界 → 拿到 `(min,max)` 后 `alpha_offset_from_min_max` 换算 → 按 `DistanceType` 算 `multiplier` → 写进 `MetadataInt8` 落盘。查询侧 `encode_int8_query` 读同一 metadata 编码查询，打分侧 `score_point_simple` 按整数点积加 `postprocess_score` 还原。分位只出现在训练这一段；查询与打分拿到的已经是定好的 `alpha/offset/multiplier`，不重算分位。

### 改变 quantile 后的重建成本

改 `quantile` 触发 `mismatch_requires_rebuild`（`self != other`），`ConfigMismatchOptimizer` 选中段、后台重训码本、原子换段。这不是查询时的轻量调整——要重新抽样、重新定界、重新编码全段向量。用户改完立刻查，看到的还是旧段的分位。这条延迟落地的链路与改 `memory`/`always_ram` 完全一样，因为量化配置的失配检测不区分字段。

### 从配置到生效的时间线小结

把三步放在一起看：`quantile=None/1.0` → 全量极值定界；`quantile=Some(达标值)` → 抽样两次选界定界；`count<127` → 退回全量极值。三条路最终都落到 `alpha/offset/multiplier` 写进 metadata，查询与打分拿到的已是定好的刻度，分位只发生在建段训练这一段。`quantile` 越大区间越宽、截断越少、异常值拉伸越严重；越小则相反。这个方向反直觉，配置时按"保留比例"理解最稳妥。

## 关键取舍

**截断抗离群 vs 丢失尾部信息。** 分位让码本聚焦主体分布，代价是超界值被压到端点、精确幅度丢失。对离群点本身不关心的检索场景划算，对尾部敏感的场景要谨慎。

**采样估计 vs 全量排序。** `take_random_vectors` 只抽 5000 条、两次 `select_nth` 不排序，把训练成本与数据量解耦；代价是分位边界有采样误差，不是精确分位。

**全局区间 vs 逐坐标。** 标量用一把尺覆盖所有维度，实现简单、参数少；代价是不同量纲的维度不能各自定界。TurboQuant 的逐坐标分位更精细但更复杂。

**小样本退化。** `count<127` 或 `quantile>=1.0` 退回全量极值，避免不可信估计；代价是这些情况下没有抗离群能力。

## 边界与常见误解

- **以为 quantile 越大截断越狠。** 相反。越大保留比例越高、区间越宽、截断越少；越小才砍得越狠。
- **以为 quantile=1.0 表示最精细的截断。** 不是。它等价于不设置——`find_quantile_interval` 返回 None，走全量极值。
- **以为分位是全排序取中点。** 不是。用两次 `select_nth_unstable_by` 只定两个边界，不做全排序。
- **以为所有维度各有区间。** 标量 int8 是全向量共用一个 `(min, max)`；逐坐标分位是 TurboQuant 的路径。
- **以为离群值被丢弃。** 不。它们被 `clamp(0, 127)` 夹到端点，仍在库里、仍参与打分，只是幅度被压缩。
- **以为改 quantile 查询立即变。** 不。它是建段参数，改了要靠 `ConfigMismatchOptimizer` 重建段才生效。
- **以为小集合也能分位截断。** 校准数不足 127 时自动退回全量极值，没有截断。
- **以为一条码就是每维一字节。** 实际码长是 `get_actual_dim`（对齐后的维度）加 `ADDITIONAL_CONSTANT_SIZE`，常量区存逐向量 offset；全局分位刻度与逐向量偏移是两套参数。
- **以为抽样读全部数据更准。** 不。分位估计方差只与样本数有关，多读数据只多付 I/O；`SAMPLE_SIZE=5000` 是成本与精度的平衡点。
- **以为改完 quantile 查一次就变。** 不。它是建段参数，要经失配检测与后台重训全段才生效，期间查到的仍是旧段。

## 源码落点

下表把本文关键符号落到真实文件。读码顺序建议：先看配置层的范围校验，再看 `quantile.rs` 的采样与选界，最后看 `encoded_vectors_u8.rs` 如何把上下界变成码本刻度并编码。`quantile.rs` 里标量路径与 Turbo 路径并存，注意只读 `find_quantile_interval`。

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/types.rs` | `ScalarQuantizationConfig` / `quantile` | 配置入口与范围校验 |
| `lib/quantization/src/quantile.rs` | `find_quantile_interval` / `take_random_vectors` | 采样与两次选界定上下限 |
| `lib/quantization/src/quantile.rs` | `SAMPLE_SIZE` / `find_min_max_from_iter` | 采样规模与取界辅助 |
| `lib/quantization/src/encoded_vectors_u8.rs` | `alpha_offset_from_min_max` / `encode_value` | 区间换算与截断编码 |
| `lib/quantization/src/encoded_vectors_u8.rs` | `encode_int8_query` / `postprocess_score` | 查询编码与分数还原 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`types.rs`、`quantile.rs`、`encoded_vectors_u8.rs` 的直接出处。
- [Qdrant 标量量化文档](https://qdrant.tech/documentation/guides/quantization/)：`quantile` 参数的用户侧说明与取值建议。

## 与主核 / AI 的关系

主核（`engine/db/`）若要用有限码表覆盖有离群点的数据，这一页提供四条可迁移经验。

1. **用分位而非极值定界。** 极值被异常值支配，分位聚焦主体；给 agent 设计量化器时，默认提供截断选项。
2. **采样估计即可，不必全扫。** 分位方差只与样本数有关，`SAMPLE_SIZE=5000` 加两次 `select_nth` 就够；给 agent 写训练集拟合时，别默认把全量数据读进内存。
3. **退化路径要显式。** 样本不足或参数取边界时退回安全策略；给 agent 写估计器时，把"什么时候不信任估计"写成明确条件。
4. **参数语义要讲清方向。** `quantile` 越大截断越少，容易反直觉；给 agent 写配置说明时，用"保留比例"而非"截断强度"来命名与解释。
