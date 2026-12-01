---
project: prometheus
feature: labels-histogram
title: 标签与直方图
page_type: feature
schema_version: 1
refs:
  - path: ./model/labels/labels_common.go
    symbols: [Labels, Builder]
  - path: ./model/histogram/histogram.go
    symbols: [Histogram]
---
## 一句话职责

这两份文件定义了 Prometheus 序列模型的两块地基：`model/labels/labels_common.go`（245 行）定义 `Label`、`Labels` 的公共行为与 `Builder`，负责「序列身份」的构造、校验和变换；`model/histogram/histogram.go`（655 行）定义 `Histogram` 与 `Span`，负责「样本值」中原生直方图这种复杂类型的内存表示与遍历。`labels_common.go` 顶部常量给出身份语义的锚点：`MetricName = "__name__"` 的注释标注了 `Deprecated` 并建议改用 `schema.Metadata`，`AlertName = "alertname"`、`BucketLabel = "le"`，以及两个内部分隔符 `labelSep = '\xfe'`（用于 `Bytes` 返回开头）、`sep = '\xff'`（用于 `Bytes` 与 `Hash`）。源码明确「labels package is providing label transport, agnostic to semantic meaning of each label」——它只搬运标签，不解释业务含义；而 `Histogram` 的注释则直说「encodes a sparse, high-resolution histogram」并附上设计文档链接，两者都不做查询、不做 I/O。

## 机制是什么

`Label` 只是 `type Label struct { Name, Value string }`，但 `Labels` 的具体表示是可选的（构建标签 `slicelabels` / `dedupelabels` / 默认 `stringlabels`），`labels_common.go` 通过 `Range(func(Label))` / `Get` 等公共接口把差异屏蔽掉。`stringImpl(addSpace bool)` 展示了统一的输出逻辑：栈上开 `var bytea [1024]byte`，用 `bytes.NewBuffer(bytea[:0])` 避免堆分配，写 `{` 后 `ls.Range` 逐项写 name/value；若 `model.LegacyValidation.IsValidLabelName(l.Name)` 为假就用 `strconv.AppendQuote` 加引号，值一律 quote。注释写「StringNoSpace is like String but does not add a space after commas」。`Map()` 把标签集转成 `map[string]string`，`FromMap` 则遍历 map 后调 `New(l...)` ——**`New` 会排序**（在 `stringlabels.go` 里是 `slices.SortFunc(ls, ...strings.Compare)`），所以 map 到 Labels 的方向必然是有序的。`IsValid(validationScheme)` 对 `__name__` 走 `validationScheme.IsValidMetricName`，其余标签走 `IsValidLabelName` 与 `model.LabelValue(l.Value).IsValid`，注释说明 legacy 模式要额外调用专用检查器。`MarshalJSON` / `UnmarshalJSON` / `MarshalYAML` / `UnmarshalYAML` 都以 map 为中介。

`Builder` 是「基标签 + 删除集 + 添加集」的三段式结构：`NewBuilder(base)` 初始化 `del: make([]string, 0, 5)`、`add: make([]Label, 0, 5)` 后 `Reset(base)`。`Del(ns...)` 先从 `add` 里移除同名项再追加到 `del`；`Keep(ns...)` 遍历 base，把不在白名单中的名字放进 `del`；`Set(n, v)` 的注释是「A value of "" means delete that label」，值为空就转 `Del(n)`，否则先查 `add` 里是否已有同名项并覆盖，没有才追加。`Get(n)` 的注释点出一个微妙点：「Del() removes entries from .add but Set() does not remove from .del, so check .add first」——先查 add，再查 del，最后回退到 `b.base.Get(n)`。`Range(f)` 在栈上开 `var addStack [128]Label` 与 `var delStack [128]string`，复制 add/del，注释说明「Take a copy of add and del, so they are unaffected by calls to Set() or Del()」，然后先 Range base 过滤掉被删/被覆盖项，再输出 add 中的项。文件末尾 `yoloString(b []byte) string` 用 `unsafe.String(unsafe.SliceData(b), len(b))` 做零拷贝转换。

`Histogram` 的字段逐项都在注释里给出语义：`CounterResetHint` 的四种取值 `UnknownCounterReset` / `CounterReset` / `NotCounterReset` / `GaugeType`；`Schema` 的合法值「-4 <= n <= 8 for exponential buckets」，每个 2 的幂被切成 `2^n` 个对数桶，边界按 `2^(2^-n)` 递增，另一个合法值是 `-53` 表示由 `CustomValues` 定义的 custom buckets；`ZeroThreshold` / `ZeroCount` 描述零桶；`Count` 总观测数；`Sum` 的注释点明「This is also used as the stale marker」。稀疏性来自 `PositiveSpans` / `NegativeSpans []Span` 与 `PositiveBuckets` / `NegativeBuckets []int64`，后者「The first element is an absolute count. All following ones are deltas relative to the previous element」。`Span{Offset, Length}` 的注释说明 Offset 是与上一个 span 的间隔（第一个 span 可以是负数），Length 是连续桶个数。`Histogram` 的长注释还画了 schema 0 下正负桶索引与边界的示意图，并强调「Which bucket indices are actually used is determined by the spans」。`CustomValues` 的注释说它是 interned 的、须视为不可变并按引用复制，且仅在 custom bucket schema 下使用，此时 `ZeroThreshold` / `ZeroCount` / `NegativeSpans` / `NegativeBuckets` 都不使用。

## 怎么实现的

`Histogram` 的方法族围绕「安全复制 + 稀疏遍历 + schema 变换」组织。`Copy()` 是深拷贝：先复制 `CounterResetHint` / `Schema` / `Count` / `Sum`，若 `UsesCustomBuckets()` 则 `CustomValues` 按引用共享（注释：interned, ok to copy by reference），否则复制 `ZeroThreshold` / `ZeroCount` 与正负 spans/buckets；`CopyTo(to)` 则把目标当可复用对象，用 `resize(to.PositiveSpans, len(...))` 尽量复用底层数组，并在 custom schema 分支把不用的字段清零或 `clearIfNotNil`。`ToFloat(fh)` 把整数 delta 桶转成 `FloatHistogram` 的累计值：逐个 `currentPositive += float64(b)`、`currentNegative += float64(b)`，注释说明它是深拷贝且若传入 `fh` 会复用其内存。`Equals(h2)` 的注释列出严格条件：「no new buckets (even empty) and no missing buckets, and all the bucket values match. Spans can have different empty length spans in between, but they must represent the same bucket layout」；`Sum` 用 `math.Float64bits` 按位比较，因为「this method is about data equality rather than mathematical equality」。

遍历由 `regularBucketIterator.Next()` 完成：第一个桶用 `span.Offset` 作为 `currIdx`，后续 `currIdx++`；当前 span 耗尽就跳到下一个并累加 `span.Offset`；`r.currCount += r.buckets[r.bucketsIdx]` 把 delta 还原成累计计数。注释特别说「We have exhausted the current span and have to find a new one. We'll even handle pathologic spans of length 0.」，以及「This protects against index out of range panic, which can only happen with an invalid histogram.」`CumulativeBucketIterator` 只支持没有负桶的直方图，否则 panic；`cumulativeBucketIterator.Next()` 从零桶起步（`posSpansIdx == -1`），用 `emptyBucketCount` 遍历 span 之间的空桶以保证累计值连续，最后 `At()` 返回 `Bucket[uint64]{Upper, Lower: math.Inf(-1), Count: currCumulativeCount}`。

`Validate()` 是数据一致性守门人。它按 schema 分支：`IsCustomBucketsSchema` 时用 `checkHistogramCustomBounds`，并禁止非零 `ZeroCount` / `ZeroThreshold` 与负桶（分别返回 `ErrHistogramCustomBucketsZeroCount` 等）；`IsExponentialSchema` 时检查正负 `checkHistogramSpans` 与 `checkHistogramBuckets`，并禁止 `CustomValues`；其他 schema 返回 `InvalidSchemaError`。最后做总数校验：注释解释若 `IsNaN(h.Sum)`（存在 NaN 观测）只做下界检查 `sumOfBuckets > h.Count` 才报错，否则必须严格相等，因为「NaN observations do not increment the values of buckets (but they do increment the total h.Count)」。`Compact(maxEmptyBuckets)` 通过 `compactBuckets(..., true)` 合并空 span；`ReduceResolution(targetSchema)` 拒绝 custom buckets、custom 目标 schema 以及 `targetSchema >= h.Schema`，注释说这些是 programming errors 所以返回普通 `errors.New` / `fmt.Errorf` 而非 `histogram.Error`。

`Histogram.String()` 把负桶逆序（`slices.Backward(nBuckets)`）、零桶、正桶正序拼成 `{count:N, sum:G, ...}`；零桶边界是 `[-ZeroThreshold, ZeroThreshold]`，`LowerInclusive` 与 `UpperInclusive` 均为 true。`ZeroBucket()` 对 custom bucket 直方图直接 panic「histograms with custom buckets have no zero bucket」。`PositiveBucketIterator` / `NegativeBucketIterator` 分别用 `newRegularBucketIterator(..., true/false, CustomValues)`，负侧传 nil customValues。

## 关键取舍

**源码事实：** `model/labels/labels_common.go`（245 行）`MetricName = "__name__"` 注释「Deprecated: Instead, consider using schema.Metadata structure ...」；「labels package is providing label transport, agnostic to semantic meaning of each label.」`Builder.Set` 注释「A value of "" means delete that label.」；`Builder.Get` 注释「Del() removes entries from .add but Set() does not remove from .del, so check .add first.」；`Builder.Range` 注释「Stack-based arrays to avoid heap allocation in most cases.」

**源码事实：** `model/histogram/histogram.go`（655 行）`Histogram` 注释「encodes a sparse, high-resolution histogram」；`Schema` 注释「Currently valid schema numbers are -4 <= n <= 8 ... Another valid schema number is -53 for custom buckets」；`Sum` 注释「This is also used as the stale marker.」；`PositiveBuckets` 注释「The first element is an absolute count. All following ones are deltas relative to the previous element.」；`Equals` 注释「Sum is compared based on its bit pattern because this method is about data equality rather than mathematical equality.」；`Validate` 注释「NaN observations do not increment the values of buckets (but they do increment the total h.Count).」

**架构推论：** 其一，标签身份与语义解耦，让同一套 `Labels` 服务 series key、relabel、告警标签。其二，`Builder` 用「base+del+add」延迟合并，把 relabel 这类高频操作限制在小数组上。其三，直方图用 delta 桶 + span 稀疏表达，空桶不占内存。其四，schema 分支的严格 Validate 把非法组合挡在写入前。其五，按位比较 Sum 让 NaN 与浮点等价性不干扰数据一致性判断。

而有一处主核明显更强：**主核 `engine/db/` 有 catalog 驱动的类型系统、TOAST 透明压缩与 `pg_column_size` / `pgstattuple` 可观测性；Prometheus 的 `Labels` 实现是编译期选择（stringlabels/slicelabels/dedupelabels）且 `Bytes()` 的注释直说「Encoding may change over time or between runs」，`Histogram` 的 span 布局也没有运行时自描述的版本字段**——身份编码与桶布局只能靠代码约定，跨版本持久化需要额外迁移层。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `model/labels/labels_common.go` | `Labels` | 标签集公共行为与身份语义（245 行） |
| `model/labels/labels_common.go` | `Label` | name/value 二元组 |
| `model/labels/labels_common.go` | `Builder` / `NewBuilder` | base+del+add 变更构建器 |
| `model/labels/labels_common.go` | `FromMap` / `Map` | map 与有序标签集互转 |
| `model/labels/labels_common.go` | `MetricName` / `BucketLabel` | 特殊标签常量 |
| `model/histogram/histogram.go` | `Histogram` | 稀疏高分辨率直方图（655 行） |
| `model/histogram/histogram.go` | `Span` | 连续桶区间（Offset/Length） |
| `model/histogram/histogram.go` | `Validate` / `Compact` | schema 一致性与空桶压缩 |
| `model/histogram/histogram.go` | `regularBucketIterator` | delta 桶还原为累计计数 |

## 参考

- [Prometheus 源码：model/labels/labels_common.go](https://github.com/prometheus/prometheus/blob/main/model/labels/labels_common.go)
- [Prometheus 源码：model/histogram/histogram.go](https://github.com/prometheus/prometheus/blob/main/model/histogram/histogram.go)
- [Prometheus 文档：Histograms](https://prometheus.io/docs/concepts/histograms/)
- [OpenMetrics 直方图规范](https://github.com/OpenObservability/OpenMetrics/blob/main/specification/OpenMetrics.md)

## 与主核 / AI 的关系

Prometheus 的 `Labels` + `Histogram` 对应主核 `engine/db/` 的 **tuple 的 key/value 编码 +变长/TOAST 类型**：`Labels` 的排序 name/value 序列 ≈ 主核 tuple 的变长 attribute 数组，`__name__` 作为特殊标签 ≈ 主核的系统列；`Builder` 的 base+del+add ≈ 主核 UPDATE 生成新版本元组而非原地改写；`Histogram` 的 delta 桶 ≈ 主核对稀疏/重复值的压缩表示；`Validate` 的 schema 分支 ≈ 主核对列约束与 domain 的检查；`Sum` 也当 stale marker ≈ 主核用系统列表达可见性状态。**具体对照**：`labels.String()` 的 `{k="v"}` ≈ 主核 `row_to_json` 输出；`Histogram.ZeroBucket()` 对 custom schema panic ≈ 主核对非法类型组合的运行时拒绝；`Histogram.CustomValues` interned 按引用复制 ≈ 主核 TOAST 指针共享。主核更强的一点是**类型与编码自描述、可跨版本演进**，而 Prometheus 把身份编码和桶布局写死在编译期选择里。

对 agent 工程有五条启示。其一，**身份与语义分离**：agent 的事件 key 用结构化标签，业务解释留给上层。其二，**变更用 builder 而非原地改**：agent 的状态更新保留 base 并叠加 del/add。其三，**稀疏结构配 delta 编码**：agent 的直方图/向量数据只存非空项。其四，**复杂类型写入前强校验**：agent 的多模态载荷先过 schema 检查。其五，**特殊值要显式约定**：如 stale marker 复用的字段必须在文档里写清楚。
