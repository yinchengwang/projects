---
project: usearch
feature: storage-query-scalar-dual
title: 存储标量与查询标量可以不同
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [import_row, import_rows, export_row, no_rmscast_kit_t, rmscast_ladder]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [staged_rows_bytes, import_staged_rows, import_rows_, vectors_view_t]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [search, vector_dtype_k, staged_rows_bytes, export_row]
  - path: include/usearch/dense/types.hpp
    symbols: [cast_k, rmscast_k, rows_view_t]
  - path: c/usearch/types.h
    symbols: [usearch_rows_view_t, usearch_scalar_t]
---

# 存储标量与查询标量可以不同

## 先讲个场景

一个服务的索引用 i8 存储——上亿行向量每行每维只有一个字节，内存放得下、扫描也快。但调用方手里的查询向量是用户实时算出来的 f32，没有经过任何量化。如果要求"查询必须与存储同标量"，服务就得在入口处先把所有查询自己压成 i8，还得保证压的方法与建库时一模一样，否则两套量化规则给出的距离不可比。USearch 不这么要求：批量 `search` 的注释写得很清楚，"one query per row, in any scalar NumKong casts into the stored one; each thread imports its own"——每行查询可以是任意能 cast 到存储标量的类型，每个线程自己导入。库内部有一个专门的转换层：把查询降到存储标量写进 staging，或者在某些路径上把存储行升宽到更宽的算术类型再处理。调用方因此可以保留 f32 的计算精度直到最后一刻，存储侧也不必为查询改格式。这一页讲清楚两条转换路线各自在哪一段发生、成本落在哪里、以及为什么"查询端提精度"通常不划算。它把前几页的标量机制收束成一条统一的入口纪律。

## 一句话职责

索引的存储标量由建库时决定，查询标量可以不同；转换层在扫描前把查询降到存储标量写进 staging，或在需要时把行升宽，让算术始终在同一宽度上进行，输出再按调用方要求的标量导出。

## 机制是什么

### 两个标量，一个转换层

`ram_indexes_t` 有一个 `vector_dtype_k`，来自索引模板参数 `scalar_t::dtype()`——这是存储标量，所有向量行按它落盘与驻留。批量查询的入参是 `rows_view_t`，它自带 `dtype` 字段，描述调用方传进来的查询标量。两者可以不同。连接它们的是 `import_rows_` → `import_staged_rows` → `import_rows` → `import_row` 这条链：入口接受任意 NumKong 能 cast 的标量，出口一律是存储标量。单条 `search(vector_view_t query_vector, ...)` 的注释则说查询"in the shards' stored scalar type"——快捷路径要求调用方已转好，而批量路径替你转。这个分工说明转换层的位置是明确的：它属于查询入口，不属于距离核。

### 路线一：把查询降到存储标量

`import_row` 是这条主线的核心。它先看 `source.dtype == scalar_type_::dtype()`：相同就 `memcpy` 逐字节搬，一次转换都不做；不同就调 `elementwise_kit_type_::cast` 把源行转成目标标量。角距场景另有一条特殊分支——目标标量有收窄核、源是 f32/f64 时，先按单位 RMS 缩放再窄化，让有限刻度花在方向上。这两个分支把"查询 f32、存储 i8"这类组合变成一次确定的 cast：查询在入口被压成 i8，之后的图游走、候选打分、范数推导全都按 i8 进行。查询精度因此等于存储精度，不是因为不能更高，而是因为算术必须对齐。

### 路线二：把行升宽到算术标量

另一条路线不是改造查询，而是改造取数：距离核在加载阶段把窄存储值升宽到更宽的算术类型。前两页已经见过多例——`f16_haswell_quads_kit_t` 用 `nk_load_f16x8_to_f32x8_haswell_` 把 f16 升到 f32，`e4m3_skylake_quads_kit_t` 用 `nk_load_e4m3x16_to_f32x16_skylake_` 把 FP8 升到 f32，`e4m3_diamond_quads_kit_t` 用原生 FP8 转换升到 f16。更贴近本页主题的是 f64 查询：`staged_rows_bytes` 的注释点明它先留一条 f32 行的空间给"a f64 input widens through"，再由 `import_row` 把 f64 cast 到 f32、然后窄化到存储标量。也就是说，升宽主要发生在两段——导入时的 f64→f32 中转、距离核加载时的窄标量→f32/f16 升宽。它们不是"把存储行升到查询标量"的通用能力，而是"为了在更宽累加器上算"的定点措施。

### 输出侧还有第三条转换

`export_row` 负责反方向：把存储行或 f32 结果按调用方要求的标量写回输出。它同样先看目标 dtype 是否等于源 dtype，相同就 `memcpy`，不同就调 `elementwise_kit_type_::cast`。C 接口把这条能力显式暴露为 `outputs_scalar` 字段——注释写着"the scalar type to export as, converted from storage where it differs"。因此一次完整调用里可能出现三个标量：查询入参标量、存储标量、输出标量。三者可以各不相同，转换只发生在入口取数一次与出口写回一次，中间扫描不转。这是理解"成本落在哪一段"的关键。

<figure class="wiki-viz" data-viz="usearch-dual-scalar-routes" data-kind="flow-chart" data-title="存储与查询标量不一致时的两条转换路线"></figure>

## 数据结构长什么样

### 入参视图：rows_view_t 自带标量

`rows_view_t` 同时记录逻辑列数 `columns`、每行物理字节与 `dtype`。调用方传来的查询矩阵不需要预先统一格式——每行查询按 `dtype` 解释，入口函数据此决定 memcpy、cast 还是 rmscast。批量 `search` 的注释说得很直白："in any scalar NumKong casts into the stored one"。`vector_view_t` 则是单条查询的视图，`search` 的快捷形态要求它已在存储标量里。两个视图共用同一套 dtype 词表：C 接口的 `usearch_rows_view_t` 也带自己的 `scalar` 字段，Python / Rust / JavaScript 绑定沿同一词表把标量传到调用层。视图携带标量，是转换层能够"按入参决定动作"的前提。

### 中转区：staged_rows_bytes 的两段布局

`staged_rows_bytes(dtype, rows, columns)` 算出的字节数分两段：第一段是 `reserved_bytes(columns * sizeof(f32_t))`，给 f64 输入降宽用的 f32 中转行；第二段是 `reserved_bytes(rows * packed_bytes(dtype, columns))`，给导入后的存储标量行。`import_staged_rows` 把这两段切开：前段交给 `import_row` 的 `widened` 参数，后段交给目标的 `matrix_span<scalar_type_>`。布局的意义在于"转换只做一次"——中转区随 traversal 上下文预分配并复用，每个查询在自己的槽里导入，不会在热路径上反复申请。`import_rows_` 用 assert 保证 `staged_queries.numel()` 不大于预留字节，把容量约定固化在入口。

### 存储视图：vectors_view_t 与行布局

`vectors_view_t` 是"one verb's queries in the stored scalar"——转换完成后，查询以存储标量的形态存在，布局与索引里的向量行一致。`import_rows_` 返回这个视图，后续的 `dots_`、`norms`、`invoke_scores_` 都接收它。对 i8 存储，视图里每行是每维一字节；对 u1x8 存储，每行是打包位串；对 FP8 存储，每行是每维一字节但按 FP8 解释。上层算法完全不关心查询原本是什么标量——它看到的只有存储标量视图。这正是"查询精度不必等于存储精度"的实现基础：精度差异在入口就被抹平，算法层保持单一形态。

### 窄标量在核内升宽的寄存器

第二种转换不在 staging 里，而在 kit 的加载函数与累加状态里。`f16_haswell_quads_kit_t` 的 `step_vec_t` 是 `nk_b256_vec_t`，但它只装 8 个 f16——注释解释"the trampoline addresses off `scalar_t`, so the narrower source stride is handled correctly"：源按 f16 的两字节取，加载时升宽到 f32 才填满 256 位寄存器。`f16_skylake_quads_kit_t` 用 `nk_load_f16x16_to_f32x16_skylake_`，`step_dimensions = 16`；`e4m3_skylake_quads_kit_t` 用 `nk_load_e4m3x16_to_f32x16_skylake_`。这些加载函数把"存储宽度与算术宽度分离"做成编译期零件，上层只看到统一的 `load_step` 名字。理解这一层才能明白：所谓"把行升到查询标量"在源码里其实是"把窄存储行升到更宽的算术类型"，两种说法指向同一件事的不同视角。

### 输出视图：export_row 与 outputs_scalar

`export_row(void const* native, nk_dtype_t native_dtype, rows_span_t target, std::size_t row)` 把一行原生结果写到目标标量。目标 dtype 相同就按 `packed_bytes` 逐字节搬，不同就 cast。源码里的调用点覆盖attend 的输出头、向量行回传、MaxSim 结果列等——凡是"把内部结果交给调用方"的地方都经它。C 接口的 `outputs_scalar` 把选择权交给调用方，`usearch_scalar_t` 提供完整词表。于是输出标量可以比存储标量宽（把 i8 行导成 f32 给人看），也可以更窄（把 f32 分数导成 u8 给前端画热度图）。与查询侧一样，转换只在出口发生一次。

### 编译期策略：cast_k 与 rmscast_k

`vram_dense_kernel_t` 枚举里有 `cast_k`——"casts rows into the stored scalar"——和 `rmscast_k`——"casts rows into the stored scalar, scaled to unit RMS"。VRAM 索引把这两个动词做成设备端内核，注释说明非存储标量的行要"cross a window at a time"，而已在存储标量的行只需一次 pitched copy。这条细节把两条路线统一到同一抽象上：无论 RAM 还是 VRAM，转换都是"一个动词 + 一套按标量实例化的实现"，调用方声明源与目标，实现选 cast 或 rmscast。四个标量身份、三种驻留、两种转换动词交叉组合，却不需要调用方写任何分支。

### 三个标量的职责分工

把整条调用链上的标量列出来：查询入参标量描述用户数据；存储标量决定行布局、距离核族与范数解释；算术标量（可能是 f16/f32 的中间宽度）决定加载时升宽到几位的累加器；输出标量决定导出格式。四者中最稳的是存储标量——建库时确定、贯穿生命周期；最灵活的是查询与输出标量——每次调用可不同。这种分工让索引可以长期用紧凑格式驻留，同时让每次调用按自己的需要表达输入输出。理解这张分工表，就理解了为什么"存储 i8、查询 f32"既合法又不意味着高精度：查询 f32 只在入口存在，评分发生在 i8 域。

<figure class="wiki-viz" data-viz="usearch-dual-scalar-scan-diff" data-kind="state-diff" data-title="转换前后一次扫描的取数与算术差异"></figure>

## 怎么实现的

### 第一步：调用方提交任意可转换的查询

批量 `search` 接收 `rows_view_t queries`，视图自带 dtype。调用方可以直接把 f32 查询矩阵传进来，不必预先量化；源码注释明确这是被支持的用法。单条快捷版 `search(vector_view_t query_vector, ...)` 则要求查询已在存储标量里——它跳过导入，直接进 `search_`。两个入口并存说明转换是可选的便利，不是强制步骤：愿意自己控制的调用方走快捷路径，愿意交给我们转的走批量路径。参数校验会检查查询宽度与维度一致、上下文数量与线程数一致，不一致返回 `config_mismatch_k`。

### 第二步：每个线程按同一套规则导入自己的查询

`search` 把任务散给 executor，每个线程有自己的 `traversal_context_t`，其中 `staged_queries` 已按 `staged_rows_bytes` 预留。线程调 `import_rows_(queries, first, count, traversal)`，后者把请求转给 `import_staged_rows`，再落到 `import_rows` 逐行 `import_row`。因为所有线程走同一个 `elementwise_kit_t` 与 `rmscast_kit_t`，转换规则完全一致——不同线程不会把同一批查询转成不同值。这也是"each thread imports its own"能成立的前提：转换无共享状态、无顺序依赖。

### 第三步：import_row 的三分支判定

`import_row` 先判 `source.dtype == scalar_type_::dtype()`：相等就 memcpy 走人。不相等时，若 `rmscast_kit_type_` 不是 `no_rmscast_kit_t`、kernel 是角距、源是 f32 或 f64，就把 f64 先 cast 到 `widened` 所指的 f32 中转行，再调 `rmscast` 按单位 RMS 缩放并窄化到目标标量；其余情况直接 `cast`。三个分支覆盖"同标量、角距窄化、普通转换"三种情形。`if constexpr` 让不适用标量的分支在编译期被裁掉——bf16 落到 `no_rmscast_kit_t`，压根不生成 RMS 代码。这里完成了最主要的转换：查询从入参标量变成存储标量。

### 第四步：转换后的查询算范数

`import_rows_` 返回的 `vectors_view_t` 已经是存储标量视图。扫描路径逐行调 `norms(query_rows.row(row).as_vector())`，用 kit 的 `compute_norms` 算出查询范数写进临时数组。范数必须在转换之后算——转换改变了数值，用源标量算出的范数与存储标量不匹配。角距与欧氏距离都用查询范数参与推导，因此这一步是转换链的正确性收尾：查寻与候选现在不仅同标量，连范数都是按同一解释算出来的。

### 第五步：扫描阶段只做同宽度算术

`dots_` 与 `invoke_scores_` 接收存储标量视图。它们按 `step_dimensions` 分轮，查询加载一次、四个候选各加载一次，四个累加状态并行推进。若 kit 的加载函数带升宽（如 f16 haswell 的 `nk_load_f16x8_to_f32x8_haswell_`），升宽在此发生，但它是编译期固定的实现细节，不是"根据查询标量运行时决定"。对调用方而言，扫描阶段只有一个标量身份——存储标量。没有格式判断、没有分支，这正是把转换放在入口的价值。

### 第六步：定型和归并也不碰标量问题

`convert_to_distances` 按请求度量走 `inner_product_distance_`、`angular_from_dot` 或 `euclidean_from_dot`，产出 f32 距离进优先队列。多分片查询把各分片候选按距离归并，优先级队列里存的始终是 f32 距离，与查询原本是什么标量无关。归并阶段看到的是同构的 `(key, distance)` 对——标量差异早在入口被消化。这条纪律贯穿整个调用链：转换只在一头一尾，中间全同构。

### 第七步：输出按调用方标量导出

当调用方要求回传向量行或分数列时，`export_row` 把内部 f32 结果或存储行转成 `outputs_scalar` 指定的标量。相同就 memcpy，不同就 cast。这一步与查询侧对称：入口把外部数据转进来，出口把内部数据转出去，两个方向都只转一次。C 接口的 `usearch_scalar_t` 词表保证输入输出标量都用同一套枚举表达，不会出现"建库用一套名字、查询用另一套名字"的错位。

### 第八步：VRAM 上同一抽象变成两个内核

VRAM 索引把 `cast_k` 与 `rmscast_k` 注册成设备端内核。已在存储标量的行只做一次 pitched copy；其它标量的行经窗口搬进设备、由内核转成存储标量再写进 staging。`vram_index.hpp` 的注释说"queries in any scalar NumKong casts, imported on the device"，与 RAM 路径的语义完全一致。驻留层变了、实现变成 GPU 内核，但"入参视图带标量 + 转换动词按标量实例化"这一抽象没变。这解释了为什么同一份 API 能同时驱动 RAM、VRAM、NVMe——转换层是跨驻留的共同入口。

### 第九步：为什么不能把查询留宽

有人会问：既然 f16/f32 精度更高，为什么不把查询一直留到距离核再与窄存储行比较？答案是算术必须在同一表示下进行：点积要逐维相乘，两个操作数必须按同一规则解释；若查询是 f32、行是 i8，就得先决定 i8 怎么还原成数值、或者 f32 怎么量化到 i8——无论哪种，都是一次转换，而且发生在每个候选的每一次比较里，远比入口一次转换贵。把转换集中在入口一次完成，既保证语义一致，又把成本压到最低。这不是"不支持混合精度"，而是"混合精度只能存在于转换边界上"。

### 第十步：成本落在哪一段

一次查询的转换成本是 `count × columns` 次 cast：N 条查询、每维 D 个值，入口做 N×D 次转换，之后扫描不再转。相比之下若把转换推到比较阶段，成本会变成"N×候选数×D"次——放大了候选数倍。`staged_rows_bytes` 预留的中转区让这 N×D 次转换在连续内存上完成，缓存友好。因此"查询标量升宽"不会提升召回——查询在入口被降到存储标量后，算术与存储侧完全一样；升宽只可能发生在编译期固定的加载函数里，与调用方传什么标量无关。这直接引出最后一张图的结论：查询端提精度换不来召回，只会让入口转换与内存占用上涨。

<figure class="wiki-viz" data-viz="usearch-dual-scalar-latency-curve" data-kind="curve-plot" data-title="查询标量升宽后的召回与延迟曲线"></figure>

## 一次操作里数据怎么变

设一个索引存储标量是 i8，维度 128，一次批量查询进来 16 条 f32 查询。入参视图记着 `dtype = f32`、`columns = 128`；索引的 `vector_dtype_k = i8`。每个线程分到几条查询，`staged_queries` 已按 `staged_rows_bytes(i8, count, 128)` 预留：前一段留一条 128×4 字节的 f32 中转行，后一段留 count 条 128 字节的 i8 行。

**导入一条。** `import_row` 看到源是 f32、目标是 i8，不相等。请求若是角距，i8 没有 rmscast 核（`no_rmscast_kit_t`），直接走 cast：128 个 f32 值经 `elementwise_kit_type_::cast` 写成 128 个 i8 字节，落进 staging。请求若是内积，同样是 cast，只是不经过角距分支。查询现在已是 i8 行，与索引里的行同构。

**算范数并扫描。** `norms()` 从 i8 行算出 sum 与 sumsq。`dots_` 按 kit 的 `step_dimensions` 分轮加载 i8 行，查询加载一次、四个候选并行累加。若选中的是 i8 icelake 档，加载时借 VNNI 做整型点积，累加在 i32 状态里，定型时再按缩放还原成距离。整个过程没有 f32 查询参与——它只存在于调用方的输入缓冲与中转行里。

**归并与输出。** 各分片的 `(key, f32 distance)` 归并按距离排序。若调用方又要求把命中的向量行导回 f32，`export_row` 把 i8 行 cast 成 f32 写进输出视图。一次调用里 f32 出现了两次——入口查询与出口结果——中间全程 i8。这正是"库里存 i8、查询用 f32 也能算"的完整过程：能算是因为入口转了，不是因为核里混算。

| 环节 | 标量 | 发生了什么 |
|---|---|---|
| 入参查询视图 | f32 | 调用方原样提交，视图自报 dtype |
| staging | i8（+ f32 中转行） | `import_row` 一次 cast，f64 才用中转行 |
| 扫描与定型 | i8 算术 / f32 距离 | 加载函数可能升宽，语义仍是 i8 |
| 输出视图 | 调用方指定 | `export_row` 一次 cast |

换一个场景：源查询是 f64、存储是 bf16、请求是角距。`import_row` 先把 f64 行 cast 到中转的 f32 行，再走 `rmscast_ladder`——但 bf16 落到 `no_rmscast_kit_t`，于是直接把 f32 cast 成 bf16。若存储换成 f16，则走 `f16_serial_rmscast_kit_t`，按单位 RMS 收窄后再写进 staging。两条路径的入口字节数不同（f64 是 f32 的两倍），但扫描阶段看到的都是十六位存储行。可见"查询标量不同"影响的只是入口那一段，与核内实现无关。

再看输出侧：把 i8 行导成 f32，每行字节从 128 变 512；把 f32 分数导成 u8，每行从 4 字节变 1 字节，但精度只剩 256 级。两次导出都不影响索引本身——索引里的行始终是 i8。这种"入口出口可宽可窄、中间保持紧凑"的形态，正是紧凑索引能接入宽精度应用的原因。

最后把成本算清：16 条 128 维 f32 查询转 i8，是 16×128 = 2048 次 cast；若每次比较都把 i8 候选升回 f32 再与 f32 查询比，假设每个查询访问 512 个候选，就是 16×512×128 = 1048576 次升宽，相差 512 倍。把转换放在入口不是风格选择，而是数量级上的必然。这一算术也说明为什么"查询端提精度通常不划算"：入口转换的成本已经是 f32 带宽，再宽的查询标量只会让这段更贵，而召回纹丝不动。

## 关键取舍

**入口一次转换换中间零转换。** 查询在 staging 里降到存储标量，扫描、定型、归并全程单一形态；代价是查询原本的精度在入口丢失，无法在核内补回。

**紧凑驻留接宽精度调用方。** 索引按一个标量建库并可长期紧凑驻留，每次调用的输入输出标量可各自不同；代价是每次调用都要付入口与出口的 cast。

**升宽是编译期实现细节，不是运行时旋钮。** f16→f32、FP8→f16/f32 的升宽由 kit 的加载函数在编译期固定，调用方不能通过"传更宽的查询"来打开它。

**输出转换保持索引不变。** `export_row` 只影响导出结果，不回写索引行；输出标量宽窄与存储标量解耦，便于对接前端与其它系统。

**跨驻留共用同一抽象。** RAM 用 cast/rmscast kit，VRAM 用同名设备内核，NVMe 同样先导入到存储标量；驻留层不同，转换语义一致。

## 边界与常见误解

**误解一：以为查询 f32 就能按 f32 精度算。** 不是。查询在 `import_row` 被降到存储标量，扫描按存储标量进行；f32 只存在于调用方缓冲与中转行里。

**误解二：以为混合精度能提升召回。** 不能。算术必须同宽度，查询降宽后与存储侧完全一致；升宽由 kit 编译期固定，与查询入参标量无关。

**误解三：以为快捷 `search` 也接受任意标量。** 不接受。单条 `search(vector_view_t query_vector, ...)` 要求查询已在存储标量；任意标量是批量 `rows_view_t` 入口的能力。

**误解四：以为转换发生在每次距离比较里。** 不是。转换只在入口取数一次（N×D 次 cast），不是 N×候选数×D 次；staging 中转区正是为避免重复转换而预留。

**误解五：以为 f64 查询需要 f64 存储。** 不需要。`staged_rows_bytes` 留一条 f32 中转行，`import_row` 先把 f64 降成 f32 再窄化到存储标量，索引不必为 f64 扩容。

**误解六：以为输出标量必须等于存储标量。** 不必。`export_row` 按 `outputs_scalar` 转换，相同则 memcpy、不同则 cast；宽导出与窄导出都合法。

**误解七：以为角距查询的缩放用查询标量决定。** 不对。是否做单位 RMS 由目标存储标量的 `rmscast_kit_t` 决定：f16、FP8 有收窄核会缩放，bf16 落到 `no_rmscast_kit_t` 直接 cast。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/ram_metric.hpp` | `import_row` / `import_rows` / `export_row` | 入口降宽与出口导出的三分支转换 |
| `include/usearch/dense/ram_index.hpp` | `staged_rows_bytes` / `import_staged_rows` / `import_rows_` | 中转区两段布局与每线程导入 |
| `include/usearch/dense/ram_indexes.hpp` | `search` / `vector_dtype_k` | 批量查询接受任意可转换标量 |
| `include/usearch/dense/types.hpp` | `cast_k` / `rmscast_k` / `rows_view_t` | 转换动词枚举与自带标量的入参视图 |
| `c/usearch/types.h` | `usearch_rows_view_t` / `usearch_scalar_t` | C 接口查询视图与标量词表 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：查询导入、staging 布局与导出路径的实现出处。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`nk_cast_*`、`nk_each_rmscast_*` 与 `nk_dot_*_to_f32x*` 升宽内核的定义处。
- [混合精度计算综述（Wikipedia）](https://en.wikipedia.org/wiki/Half-precision_floating-point_format)：存储精度与算术精度分离的典型背景。

## 与主核 / AI 的关系

**转换边界要收敛。** 把标量转换集中到入口与出口两处，中间处理保持单一形态，是控制复杂度的有效手段。任何做多精度系统的设计都应先问"转换发生在哪一段"，而不是到处兼容。

**紧凑存储接宽接口。** 索引按紧凑标量长期驻留、每次调用用自己的输入输出标量，让存储成本与调用便利性解耦——这与主核对存储列类型与查询表达式类型的区分同构。

**别把编译期细节当运行时旋钮。** f16/FP8 的升宽由 kit 在编译期固定，调用方传更宽的查询不会打开它。接口设计要把"可调参数"与"平台实现细节"分清楚，否则使用者会按错误的模型调参。
