---
project: milvus
feature: distance-metric-adapt
title: 向量距离计算与度量类型适配：L2、内积与余弦如何各选其核
page_type: feature
schema_version: 2
refs:
  - path: pkg/util/distance/calc_distance.go
    symbols: [L2ImplPure, IPImplPure, CosineImplPure, ValidateMetricType, CalcFloatDistance, CalcFFBatch, L2, IP, COSINE]
  - path: pkg/util/distance/calc_distance_amd64.go
    symbols: [init, IPImpl, L2Impl, CosineImpl, asm]
  - path: internal/core/src/common/Utils.h
    symbols: [IsMetricType, PositivelyRelated, strcasecmp]
  - path: internal/core/src/query/SearchBruteForce.cpp
    symbols: [PrepareBFSearchParams, CheckBruteForceSearchParam, PopulateBruteForceIndexParams, METRIC_TYPE]
---

# 向量距离计算与度量类型适配：L2、内积与余弦如何各选其核

## 先讲个场景

你在建集合时给向量字段声明了 `metric_type = COSINE`，写入一批已经归一化过的语义向量，查询时却忘了在搜索请求里带同样的度量，或者把一个按 L2 建的索引拿去做内积查询。系统不会 quietly 给你一个"差不多"的结果：要么在校验处直接抛 `invalid metric type`，要么在索引搜索入口断言 `Metric type of field index isn't the same with search info`。

三个疑问随之而来。第一，用户写的字符串 `"ip"`、`"L2"`、`"cosine"` 大小写不一，引擎靠什么把它们收敛到同一组核？第二，L2、内积、余弦三个核在数学上只差几步，为什么切换度量必须重建索引而不是原地改个参数？第三，"余弦要先归一化"这句话在这份源码里到底落在哪里——是写入阶段的预处理，还是距离核内部？这一页只讲本仓真实存在的距离代码：Go 侧的 `pkg/util/distance` 三个纯函数与 AVX2 钩子，C++ 侧的度量字符串判定与暴力搜索参数装配。内核 knowhere 不在本仓，涉及它的部分只写到"字符串被传下去"为止。

## 一句话职责

`pkg/util/distance` 用 `L2ImplPure`、`IPImplPure`、`CosineImplPure` 三个纯函数实现三种度量的标量距离，用 `ValidateMetricType` 把大小写不一的度量字符串收敛成 `L2`/`IP`/`COSINE` 三选一，`CalcFloatDistance` 按左向量并发算出距离矩阵；C++ 侧用 `IsMetricType` 与 `PositivelyRelated` 判定度量身份与排序方向，暴力搜索用 `PrepareBFSearchParams` 把度量写进 knowhere 配置。

## 机制是什么

### 三个纯函数：差异只有几步算术

`calc_distance.go` 的三个实现都只接收两个 `[]float32`，逐维遍历后返回一个 `float32`。

`L2ImplPure` 累加 `(a[i]-b[i])*(a[i]-b[i])`，返回的是**平方欧氏距离**，没有开方。`IPImplPure` 累加 `a[i]*b[i]`，返回内积。`CosineImplPure` 一个循环里同时累加三项：内积 `sum`、模方 `normA`、`normB`，返回 `sum / sqrt(normA*normB)`。

这里有两个容易记错的点。其一，L2 核返回平方距离，排序单调性与真欧氏距离一致（平方是单调函数），所以最近邻顺序不变，但阈值型范围查询若直接拿这个值当半径会偏大。其二，余弦的归一化**就在核内部完成**——本仓没有独立的 `NormalizeVector` 预处理函数（`wiki_refs --locate NormalizeVector` 零命中）。选题里"归一化在预处理阶段完成"的说法对本快照不成立：归一化是 `CosineImplPure` 除法那一步，以及 AVX2 钩子里等价的除法表达式。

三个函数被装进三个可替换的函数变量 `L2Impl`、`IPImpl`、`CosineImpl`，默认值分别指向对应的 Pure 实现。这个间接层是为 SIMD 钩子准备的。

### 度量字符串：大小写收敛与三选一白名单

`ValidateMetricType` 做三件事：空串报 `metric type is empty`；用 `strings.ToUpper` 把输入统一成大写；只接受 `L2`、`IP`、`COSINE` 三个常量，其他一律 `invalid metric type`。注意它返回的是**规范化后的字符串**——调用方应当用返回值而不是原输入，否则 `"ip"` 会在后续 `switch metric` 里落到 default 分支。`CalcFloatDistance` 自己又重复了一次同样的校验（`metricUpper := strings.ToUpper(metric)`，三选一白名单），没有复用 `ValidateMetricType`——这是历史沉积的重复逻辑，两处规则目前一致。

C++ 侧的判定用 `IsMetricType(str, metric_type)`，内部是 `strcasecmp(str.data(), metric_type.c_str()) == 0`（取反表述为 `!strcasecmp`），同样大小写不敏感。`PositivelyRelated` 则把七个度量归为"越大越近"一类：IP、COSINE、BM25、MHJACCARD、MAX_SIM、MAX_SIM_IP、MAX_SIM_COSINE；L2 不在其中，因此 L2 是"越小越近"。这个布尔直接决定归并时的比较方向：`AssembleChunkVectorIterators` 里 `larger_is_closer = PositivelyRelated(info.metric_type_)`，以及范围查询里距离阈值的比较符方向。

### AVX2 钩子：三个核被整体换掉

`calc_distance_amd64.go` 的 `init` 检查 `cpu.X86.HasAVX2`，命中时把三个函数变量换成 SIMD 实现：`IPImpl = asm.IP`、`L2Impl = asm.L2`、`CosineImpl` 换成闭包 `asm.IP(a,b) / sqrt(asm.IP(a,a)*asm.IP(b,b))`。也就是说，AVX2 路径下余弦仍然没有独立核，而是用内积核算三次（ab、aa、bb）再相除。

`asm/ip_amd64.s` 是生成代码，声明 `// func IP(x []float32, y []float32) float32`，要求 AVX/FMA3/SSE。主循环一次取 32 个 float（Y4–Y7 四个 YMM 寄存器），用 `VFMADD231PS` 做乘加融合，尾部用标量 `VFMADD231SS` 处理不足 32 的元素，末尾四级累加（Y 寄存器两两合并、提取高 128 位、两次 `VHADDPS`）得到最终标量。`asm/l2_amd64.s` 结构对称。**这段汇编只在 AVX2 机器上生效**，非 AVX2 机器走 Pure 的 Go 循环——同一份 API，两条实现，调用方无感。

### 为什么切换度量要重建索引

度量不是查询期参数，而是索引构建期的结构前提。证据有三处：其一，`SearchOnSealedIndex` 开头断言 `reader.Metric() == search_info.metric_type_`——reader 自带一个 metric，不相符直接失败；其二，`FieldMeta.cpp` 在建索引参数里写 `add_index_param("metric_type", metric.value())`，度量被固化进字段的索引元数据；其三，暴力搜索的 BM25/MinHash 参数装配 `PopulateBruteForceIndexParams` 从 `FieldIndexMeta.GetIndexParams()` 读 k1/b 或 band/width，这些参数随索引一起存在。

ANN 索引的图连接、量化中心或聚类结构都是按特定度量算出来的：HNSW 的邻居是"按 L2 最近的点"，换成内积后这些边不再指向正确邻居，量化码本的中心也失去意义。所以度量的切换必须重建索引。这套代码里没有"原地改度量"的路径——只有校验失败或重建。

### 批量距离矩阵与并发

`CalcFloatDistance(dim, left, right, metric)` 算的是左集合每个向量到右集合每个向量的距离矩阵。它先校验 `dim > 0`、左右数组长度都是 `dim` 的整数倍，算出 `leftNum`、`rightNum`，分配 `leftNum*rightNum` 的 `distArray`。`CalcFFBatch` 对单个左向量遍历所有右向量，按 `switch metric` 选三个 Impl 之一写入 `(*result)[lIndex*rightNum+i]`。

并发方式是**按左向量起 goroutine**：`for i := 0; i < leftNum; i++ { waitGroup.Add(1); go CalcWorker(i) }`，每个 worker 调 `CalcFFBatch` 后 `Done()`。源码注释写 `TODO: avoid too many go routines`——左向量数量直接等于 goroutine 数，没有上限，这是这页里最明显的规模风险。用途上，这个函数主要服务聚类（`internal/util/clustering` 算搜索向量到聚类中心的距离），不是在线检索主路径；在线检索的距离算在 knowhere 的 C++ 核里。

### 暴力搜索如何把度量传下去

`PrepareBFSearchParams` 把 `search_info.search_params_` 复制成 `knowhere::Json`，然后写 `search_cfg[METRIC_TYPE] = search_info.metric_type_`、`search_cfg[TOPK] = search_info.topk_`。BM25 分支额外装配 `BM25_AVGDL` 与 k1/b，MinHash 分支装配 LSH band 与 element bit width——这两类度量需要索引期参数才能暴力算对。注意**这里没有归一化步骤**：度量字符串原样交给 knowhere，由 knowhere 决定内部怎么处理余弦。`CheckBruteForceSearchParam` 在前一步校验字段数据类型与度量类型匹配（浮点向量对浮点度量、整数向量对整数度量）。

<figure class="wiki-viz" data-viz="milvus-metric-kernel-grid" data-kind="matrix-grid" data-title="度量类型到距离核的映射格：三选一白名单、平方 L2 与余弦的除法步骤"></figure>

## 数据结构长什么样

### 三个常量与三个函数变量

| 名字 | 形态 | 默认值 | 作用 |
|---|---|---|---|
| `L2` / `IP` / `COSINE` | `const string` | `"L2"` / `"IP"` / `"COSINE"` | 白名单与 switch 分支 |
| `L2Impl` | `func([]float32,[]float32) float32` | `L2ImplPure` | 平方 L2，可被 AVX2 替换 |
| `IPImpl` | 同上 | `IPImplPure` | 内积，可被 `asm.IP` 替换 |
| `CosineImpl` | 同上 | `CosineImplPure` | 内积除模长，AVX2 下是闭包 |

函数变量这一层是本页最重要的结构决策：**算法实现可替换，调用点只认函数签名**。`CalcFFBatch` 的 switch 只挑变量，不知道背后是 Go 循环还是汇编。

### 距离矩阵的内存布局

`CalcFloatDistance` 产出 `leftNum*rightNum` 长度的 `float32` 切片，按行优先存放：`(*result)[lIndex*rightNum+i]` 是第 `lIndex` 个左向量与第 `i` 个右向量的距离。这个布局让每个 goroutine 写一段连续内存（同一行），互不重叠——所以并发写无需锁。代价是矩阵本身可能很大：左 1 万、右 100 万时是 400 MB，源码没有分块或流式输出。

### AVX2 汇编的寄存器安排

`asm/ip_amd64.s` 的 `TEXT ·IP(SB), NOSPLIT, $0-52` 声明了栈帧与参数大小（52 字节 = 两个 slice 各 24 字节 + 返回值 4 字节）。`blockloop` 每次处理 32 个 float：四条 `VMOVUPS` 载入四个 YMM，`VFMADD231PS` 把 `(x, y, 累加器)` 三操作数融合乘加进四个独立累加器 Y0–Y3（四个累加器打破依赖链，提升吞吐）。`tail` 用标量处理余下元素，`reduce` 把四个累加器逐级合并到一个标量返回。这是典型的"多累加器 + 尾部标量"SIMD 模式。

### C++ 侧的谓词与配置

`IsMetricType` 与 `PositivelyRelated` 都是 `inline bool`，定义在 `Utils.h`，不进任何运行时结构。`PrepareBFSearchParams` 产出的 `knowhere::Json` 是临时配置对象，生命周期只在一次暴力搜索内；`PopulateBruteForceIndexParams` 填充的 `brute_force_index_params_` 则是 `SearchInfo` 的成员，随计划从建集元数据带过来——它是"旧段缺少新字段时仍能暴力算对 BM25"的兜底来源。

### 汇编主循环的数据通路

内积汇编把两个输入 slice 的 base 指针装进 AX、CX，长度装进 DX，四个 YMM 累加器 Y0–Y3 全部清零。每轮 `blockloop` 比较 DX 与 32，够 32 就载入四个 128 位块到 Y4–Y7，用四条 `VFMADD231PS` 分别把 `(Y4..Y7 × 对应的 CX 块)` 累加进 Y0–Y3，然后把 AX/CX 各前移 128 字节、DX 减 32。不足 32 时跳到 `tailloop`，用标量 `VFMADD231SS` 逐个元素乘加进 X4；最后 `reduce` 把四个 YMM 累加器折成 X0，加上尾部 X4，两次 `VHADDPS` 水平求和，用 `MOVSS` 写回返回值槽 `ret+48(FP)`。整条通路没有分支预测友好的小循环，靠四个独立累加器掩盖 FMA 延迟——这是"用寄存器级并行换吞吐"的典型写法，代价是维度小于 32 时全部走标量尾部，SIMD 优势发挥不出来。

### 函数变量为何是结构决策

三个 Impl 变量把"算法"与"调用"解耦：`CalcFFBatch` 只写 `switch metric { case L2: L2Impl(...) ... }`，不知道背后是 Go 循环还是 AVX2 汇编。`init` 在包加载时一次性替换，之后所有调用自动走新实现，无需改动任何调用点。代价是每次距离计算多一次间接调用，且编译器无法内联——对于 32 维以上的批量矩阵，这点开销被 SIMD 掩盖；对极低维度的单点查询，Pure 路径反而更直接。

<figure class="wiki-viz" data-viz="milvus-metric-cost-curves" data-kind="curve-plot" data-title="三种核的计算量随维度增长：内积最省、余弦多出两次模长累加"></figure>

## 怎么实现的

### 第一步：三个 Pure 核，逐维算术各不相同

`L2ImplPure` 一个 `for i := range a` 累加平方差，`IPImplPure` 累加乘积，`CosineImplPure` 同一循环累加内积与两侧模方，最后除 `sqrt(normA*normB)`。三者共同点是只读前 `len(a)` 个元素，维度不匹配时不报错——校验在调用方 `CalcFloatDistance` 做。余弦核在 `normA*normB` 为零时会除零返回 NaN，本仓库没有对零向量做特判。

### 第二步：函数变量与 AVX2 替换

`L2Impl`/`IPImpl`/`CosineImpl` 声明时就用 Pure 实现初始化。`init` 里 `cpu.X86.HasAVX2` 为真时整体替换。AVX2 下的余弦是闭包，内部调 `asm.IP(a,b)` 三次，中间穿插两次 `math.Sqrt`。这条路径与 Pure 路径的数值结果可能有 ulp 级差异（浮点累加顺序不同），但排序语义一致。

### 第三步：度量字符串的白名单校验

`ValidateMetricType` 先查空串，再 `strings.ToUpper`，再三选一。`CalcFloatDistance` 内联重复了同样的校验。`CheckBruteForceSearchParam` 在 C++ 侧按数据类型分组校验：浮点向量对浮点度量、整数向量对整数度量，不匹配就 `AssertInfo` 失败。两处语言、两套实现，但规则一致——这是"校验分散"的典型形态，改度量白名单时两处都要改。

### 第四步：批量矩阵按左向量并发

`CalcFloatDistance` 分配矩阵后为每个左向量起一个 goroutine，worker 调 `CalcFFBatch` 写矩阵的一行。`CalcFFBatch` 内部 `switch metric` 选 Impl，未知度量时 `distance` 保持初值 `-1.0`——但因为上层已校验过白名单，这条 default 实际不可达。并发的规模风险写在注释里：`TODO: avoid too many go routines`。

### 第五步：C++ 侧判定身份与排序方向

`IsMetricType` 用 `strcasecmp` 做大小写无关比较；`PositivelyRelated` 把 IP/COSINE/BM25/MHJACCARD/MAX_SIM 系列归为"大即近"。这个布尔在多处消费：`AssembleChunkVectorIterators` 决定迭代器归并顺序，范围查询决定阈值比较方向，group-by 搜索决定候选保留策略。度量身份一旦判定错，排序方向就反了——这是比"算错距离"更隐蔽的错误。

### 第六步：暴力搜索的度量装配

`PrepareBFSearchParams` 把度量与 topk 写进 knowhere 配置，BM25 与 MinHash 各有一组额外参数。`PopulateBruteForceIndexParams` 从 `FieldIndexMeta` 读这些参数填进 `brute_force_index_params_`，供 `index_info` 为空的旧段兜底。索引路径则在 `SearchOnSealedIndex` 入口断言 reader 的度量与查询一致。整套流程里度量始终是"字符串 + 校验 + 传下去"，没有原地转换。

<figure class="wiki-viz" data-viz="milvus-metric-ip-trace" data-kind="trace-path" data-title="一次内积计算的逐维乘加轨迹与 AVX2 下的提前合并"></figure>

## 一次操作里数据怎么变

一次 `CalcFloatDistance(dim=4, left=[a0,a1], right=[b0,b1,b2], metric="ip")` 的数据形态：

1. **校验**：`dim=4 > 0`，`len(left)=8` 与 `len(right)=12` 都能被 4 整除，`metricUpper="IP"` 命中白名单。任一条不满足就返回错误与 nil 切片。
2. **分配**：`leftNum=2`、`rightNum=3`，分配 `2*3=6` 长度的 `distArray`，初值全 0。
3. **起 worker**：两个 goroutine，分别处理 `lIndex=0` 与 `lIndex=1`，各写矩阵一行，无需锁。
4. **核计算**：`CalcFFBatch` 对 `metric="IP"` 走 `IPImpl(left[0:4], right[i*4:i*4+4])`，四个元素逐维乘加。AVX2 机器上实际调 `asm.IP`，一次载入 4 个 float 走标量尾部路径（不足 32）。
5. **写入**：`distArray[0*3+i]` 与各行的 `distArray[1*3+i]` 被两个 worker 写入不同偏移，最后 `waitGroup.Wait()` 返回完整 2×3 矩阵。

换成 `metric="COSINE"` 时，第 4 步变成 `CosineImplPure` 一个循环累加三项再相除（AVX2 下三次 `asm.IP` 加两次 sqrt），第 1–3、5 步不变。换成 `"L2"` 时返回平方距离，若调用方拿它同 IP 结果直接比较会量纲不一致——这是使用侧的责任。

再看一次"同一个函数变量在两条实现间切换"对数据的影响。假设 `left` 有 1 万行、每行 768 维，右集合 100 行，metric 为 IP。Pure 路径下 1 万个 goroutine 各自在 Go 里跑 768 次 `a[i]*b[i]` 的标量乘加，浮点累加严格按 `i` 递增顺序；AVX2 路径下每个 goroutine 调 `asm.IP`，768 个元素被拆成 24 个 32 元素块进四个累加器，累加顺序变成"四个子stream并行，最后合并"。两者的数学结果相同但浮点舍入路径不同，末位可能有 ulp 级差异——对最近邻排序无影响，但**对"距离恰好相等"的 tie-break 场景可能改变候选顺序**。这正是可替换实现要付的隐性代价。

还有一个值得单独记的规模点：`distArray` 的大小是 `leftNum*rightNum`，上面例子是 100 万个 float32（4 MB）；若右集合涨到 10 万行，矩阵变成 400 MB，且 goroutine 数仍是 1 万。源码的 `TODO: avoid too many go routines` 正是针对后者，而矩阵内存本身没有分块设计。调用方若把这个函数用在大规模两集合比对上，必须自己切分批次。

最后看 C++ 侧的调用形态差异。在线检索不走这张矩阵：`SearchOnSealedIndex` 只把度量字符串写进 `knowhere::Json`，随后 `reader.Search` 在外部 knowhere 库里算出每个查询的 top-k；本页的 `CalcFloatDistance` 服务的是聚类路径（`internal/util/clustering` 算查询向量到聚类中心的距离）。两条路径共享"度量字符串 + 白名单"的语义约定，但计算实现分别在 Go 与 knowhere C++ 里——理解这一点才不会把 Go 距离核误当成在线检索的距离实现。

## 关键取舍

**平方 L2 而非开方。** 省掉一次 `sqrt`，最近邻排序不变；代价是范围查询半径的语义变成平方距离，调用方要注意量纲。

**函数变量而非泛型或接口。** 三个 `func` 变量让 SIMD 钩子能在 `init` 里整体替换，调用点零改动；代价是每次调用有一次间接跳转，且类型系统不再区分三个度量，全靠字符串 switch。

**余弦归一化放在核内。** 不引入独立预处理阶段，调用方无需先归一化向量；代价是每个距离都要重算两侧模长（`normA`、`normB` 对每个右向量重复累加），而预归一化可以让余弦退化为纯内积。AVX2 路径下这个代价变成三次内积核调用。

**按左向量起 goroutine 且不设上限。** 写矩阵行天然无冲突，实现最简单；代价是左向量多时 goroutine 泛滥，源码自己标了 TODO。

## 边界与常见误解

**误解一：以为 L2 核返回真欧氏距离。** `L2ImplPure` 返回平方和，没有开方。最近邻顺序一致，但距离数值不是欧氏距离。

**误解二：以为余弦在写入前有一个独立的归一化预处理函数。** 本仓不存在 `NormalizeVector` 之类的工具（`wiki_refs --locate` 零命中）；归一化就在 `CosineImplPure` 的除法与 AVX2 钩子的等价表达式里。

**误解三：以为 `"ip"` 与 `"IP"` 是两种度量。** `ValidateMetricType` 与 `IsMetricType` 都大小写无关，二者收敛到同一核。但 `CalcFFBatch` 的 switch 不做大写转换，传原始小写给它会落到 `distance = -1.0` 的 default——所以必须用 `ValidateMetricType` 的返回值或 `CalcFloatDistance` 的规范化路径。

**误解四：以为切换度量只需要改查询参数。** reader 自带 `Metric()`，`SearchOnSealedIndex` 入口就断言它与查询一致；度量固化在建集元数据里，切换必须重建索引。

**误解五：以为 `PositivelyRelated` 只判 IP 与 COSINE。** 它还包含 BM25、MHJACCARD 与三个 MAX_SIM 变体，共七个度量都属"大即近"；L2 不在其中。

**误解六：以为本仓实现了 knowhere 的距离核。** `internal/core/src/knowhere` 不存在；本页的 Go 距离函数服务聚类，在线 ANN 距离在外部 knowhere 库里，本仓只负责把度量字符串传下去。因此不要把 `L2ImplPure` 的实现细节套到在线检索上——两者是同语义、不同实现的两套代码，数值可能有 ulp 级差异。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pkg/util/distance/calc_distance.go` | `L2ImplPure` / `IPImplPure` / `CosineImplPure` | 三个标量距离核 |
| `pkg/util/distance/calc_distance.go` | `ValidateMetricType` / `CalcFloatDistance` / `CalcFFBatch` | 白名单校验、并发距离矩阵与单批量 |
| `pkg/util/distance/calc_distance_amd64.go` | `init` / `CosineImpl` | AVX2 钩子与余弦闭包 |
| `pkg/util/distance/asm/ip_amd64.s` | `IP` / `VFMADD231PS` | 内积的 AVX2 融合乘加实现 |
| `internal/core/src/common/Utils.h` | `IsMetricType` / `PositivelyRelated` | 度量身份与排序方向判定 |
| `internal/core/src/query/SearchBruteForce.cpp` | `PrepareBFSearchParams` | 把度量写进 knowhere 配置 |
| `internal/core/src/query/SearchOnSealed.cpp` | `SearchOnSealedIndex` | reader 度量与查询度量的不相符断言 |

## 参考

- [Milvus 源码：pkg/util/distance](https://github.com/milvus-io/milvus/tree/master/pkg/util/distance)：三个距离核、AVX2 钩子与并发批量计算的出处。
- [Milvus 相似度度量文档](https://milvus.io/docs/metric.md)：L2、IP、COSINE 的语义与选型依据。
- [Milvus 索引说明文档](https://milvus.io/docs/index.md)：度量类型与索引绑定、切换度量为何要重建索引。
- [Go x/sys/cpu 包](https://pkg.go.dev/golang.org/x/sys/cpu)：`HasAVX2` 特性探测的实现。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的向量距离同样要把度量与索引绑定，但把度量当成存储元数据的一部分统一校验；Milvus 这里把校验分散在 Go 与 C++ 两侧，各有一套白名单。五条工程启示：

1. **数学等价不等于工程等价。** 平方 L2 与欧氏距离最近邻顺序相同，但数值与阈值语义不同。给 agent 写检索工具时，要显式说明返回值是平方还是开方。
2. **可替换实现要用函数变量收口。** 三个 Impl 变量让 AVX2 与纯 Go 两条路径共享调用点。凡是"同一语义多种实现"，都应先定签名再换实现，而不是在调用处散落条件。
3. **校验规则只写一处。** `ValidateMetricType` 与 `CalcFloatDistance` 重复了白名单，`ValidateMetricType` 与 `IsMetricType` 又跨语言重复。规则漂移时这类重复是 bug 温床。
4. **默认实现要防住未归一化的输入。** 余弦核内部做归一化省了预处理，但对零向量会除零。给 agent 的数值原语应当明确定义零向量与 NaN 行为。
5. **并发原语要带规模上限。** 按左向量起 goroutine 简单但无上限，源码自己标了 TODO。凡是"按输入规模起并发"的代码，都要预置一个预算闸门。
