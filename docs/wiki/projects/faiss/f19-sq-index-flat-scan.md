---
project: faiss
feature: sq-index-flat-scan
title: IndexScalarQuantizer 标量量化索引：字节码平铺、距离表查表与全库 TopK
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexScalarQuantizer.h
    symbols: [IndexScalarQuantizer, sq, search, sa_encode, sa_decode, get_FlatCodesDistanceComputer]
  - path: faiss/IndexScalarQuantizer.cpp
    symbols: [IndexScalarQuantizer, train, search, sa_encode, sa_decode, select_InvertedListScanner, scan_codes]
  - path: faiss/impl/ScalarQuantizer.h
    symbols: [ScalarQuantizer, SQDistanceComputer, query_to_code, QuantizerType]
  - path: faiss/impl/ScalarQuantizer.cpp
    symbols: [compute_codes, decode, get_distance_computer, select_InvertedListScanner]
  - path: faiss/impl/DistanceComputer.h
    symbols: [FlatCodesDistanceComputer, distance_to_code]
  - path: faiss/utils/Heap.h
    symbols: [maxheap_heapify, maxheap_reorder, minheap_heapify, float_maxheap_array_t]
---

# IndexScalarQuantizer 标量量化索引：字节码平铺、距离表查表与全库 TopK

## 先讲个场景

你有两百万条 float32 向量，`d = 64`，直接存要 512 MB。你想压成 8 位每维——一条向量 64 字节，库只剩 128 MB。你选了 `QT_8bit`，建索引、训练、入库、查询一气呵成。查询时你以为它会「先把每条码解码回浮点，再算一遍 64 维欧氏距离」——如果真是这样，解码和浮点运算会把压缩省下的时间全吃掉。

实际路径不是这样。`IndexScalarQuantizer::search` 并不解码库向量。它先让 `ScalarQuantizer` 给查询算一张「每维到各档距离」的表，然后用一个 `InvertedListScanner` 逐条码扫描：`scan_codes` 内部逐维取档号、查表、累加，得到近似距离，边扫边用一个堆保留最优的 k 条。整个过程里库向量始终是字节码，从不还原成 float——只有 `sa_decode` / `reconstruct` 才会解码，那是另一条路径。

三个问题随之而来。第一，字节码在 `codes` 数组里怎么排——8 位、4 位、6 位各占多少？第二，查询时的「距离表」和「候选堆」各自处于什么状态、什么时候被写？第三，码宽从 4 位加到 8 位、再从 8 位加到 16 位，体积和误差怎么联动，拐点在哪？这一页讲 `IndexScalarQuantizer` 索引层如何组织存储与搜索；量化器内部（四种范围统计、Lloyd-Max 码本）在 f17 已经讲过，这里只把结论当黑盒用。

## 一句话职责

`IndexScalarQuantizer` 是一个不带倒排的标量量化索引：它继承 `IndexFlatCodes`，用 `ScalarQuantizer` 把每条向量按维量化成定长字节码平铺存储，查询时通过 `select_InvertedListScanner` 拿到扫描器，对查询预计算逐维距离表、扫全库字节码查表累加近似距离，并用最大堆（L2）或最小堆（内积）维护全局 TopK。

## 机制是什么

### 索引层与量化器的分工

`IndexScalarQuantizer` 只做三件事：持有 `ScalarQuantizer sq`、把 `sq.code_size` 抄进继承来的 `code_size`、在 `search` 里把查询和库码交给扫描器。真正的量化算法——档位边界、代表值、SIMD 编码器——全在 `sq` 里。这个分工让同一个 `ScalarQuantizer` 既能服务扁平索引（`IndexScalarQuantizer`），也能服务倒排索引（`IndexIVFScalarQuantizer`，见 f17 提到的 `encode_vectors` / `add_core`）。本页聚焦扁平这一支。

构造时 `code_size = sq.code_size`，`is_trained` 按 qtype 分档：`QT_fp16`、`QT_8bit_direct`、`QT_bf16`、`QT_8bit_direct_signed` 四种不需要学范围，构造完就是 `true`；其余 qtype 要训练，`is_trained = false`。这个判定与 f01 讲的「基类默认 `true`、需要训练的索引自己改回 `false`」是同一套纪律——`IndexScalarQuantizer` 自己把无需训练的类型重新置回 `true`。

### 字节码怎么平铺：每维一档，逐行排列

`codes` 是 `ntotal * code_size` 的连续数组，第 i 条向量占 `[i*code_size, (i+1)*code_size)`。码长由 qtype 决定：

| qtype | 每维位数 | `code_size`（d 维） | 是否需要训练 |
|---|---|---|---|
| `QT_8bit` / `QT_8bit_uniform` | 8 | `d` 字节 | 是 |
| `QT_4bit` / `QT_4bit_uniform` | 4 | `(d+1)/2` 字节 | 是 |
| `QT_6bit` | 6 | `(d*6+7)/8` 字节 | 是 |
| `QT_fp16` / `QT_bf16` | 16 | `d*2` 字节 | 否 |
| `QT_8bit_direct` / `QT_8bit_direct_signed` | 8 | `d` 字节 | 否 |
| `QT_0bit` | 0 | 0 字节 | 否 |

8 位模式最直观：第 j 维的档号就是 `codes[i*d + j]`，一字节一档。4 位模式两个档号挤一字节，取第 j 档要做一次位移与掩码。6 位更绕，档号可能跨字节边界——`PQEncoderGeneric` 类的位打包技巧在这里同样适用。这种布局让「取第 j 维档号」成为 O(1) 寻址，是查表加速的前提。

### 搜索路径：扫描器 + 距离表 + 堆

`IndexScalarQuantizer::search` 的骨架是三层嵌套。外层 `#pragma omp parallel` 为每个线程造一个 `InvertedListScanner`：`sq.select_InvertedListScanner(metric_type, nullptr, true, sel)`。中层 `omp for` 把 `n` 条查询分给线程。内层对每条查询做四步：

1. 按度量初始化堆：L2 用 `maxheap_heapify`（距离大的在堆顶，便于淘汰最远的），内积用 `minheap_heapify`。
2. `scanner->set_query(x + i*d)`：扫描器在这条查询上预计算逐维到各档的距离表。
3. `scanner->scan_codes(ntotal, codes.data(), nullptr, D, I, k)`：顺序扫全部字节码，每条查表累加出近似距离，命中就替换堆顶。
4. `maxheap_reorder` / `minheap_reorder` 把堆整理成有序结果。

关键在于第 2、3 步之间的复用：`set_query` 只付一次建表成本（`d × 2^bits` 次距离计算），之后 `scan_codes` 扫 N 条码时每条只做 d 次查表加法。库向量从头到尾是字节码，不解码、不还原 float。

### 距离表与候选堆的状态分工

搜索过程中有三块状态。查询距离表 `d × 2^bits` 在 `set_query` 时写一次，之后全程只读；库码 `codes` 全程只读；堆 `D`/`I`（`n*k` 个距离与标签）是唯一被反复写的块，每条码最多触发一次 `heap_replace_top`。这种「两读一写」的访问模式很关键：距离表只有几 KB（d=64、8 位时 64×256×4 = 64 KB），能留在缓存里；堆更小（k  typically 10），常驻 L1；只有顺序扫过的字节码流在动内存带宽。

`sel` 参数从 `params->sel` 取，传给 `select_InvertedListScanner`——与 `IndexPQ` 直接拒绝 `IDSelector` 不同，SQ 扁平索引支持查询期掩码，扫描器在进堆前判断候选是否被选中。

### 它不解决什么

不建倒排、不剪枝：查询扫全部 `ntotal` 条码。不做精确搜索：近似距离来自档位中点替换。不保证线程安全共享：`sq` 在多线程下只读，`codes` 只读，但每个线程必须各自持有扫描器——源码正是在 `omp parallel` 区内构造 scanner，而不是在外面共享一个。度量只接受 `METRIC_L2` 与 `METRIC_INNER_PRODUCT`，其余 qtype 组合在 `search` 入口被拒。

<figure class="wiki-viz" data-viz="faiss-isq-bytecode-layout" data-kind="array-segments" data-title="SQ 字节码按维平铺的数组布局：8 位每维一字节，4 位两维挤一字节"></figure>

## 数据结构长什么样

### IndexScalarQuantizer 的字段

```cpp
struct IndexScalarQuantizer : IndexFlatCodes {
    ScalarQuantizer sq;
    IndexScalarQuantizer(int d, ScalarQuantizer::QuantizerType qtype,
                         MetricType metric = METRIC_L2);
    void train(idx_t n, const float* x) override;
    void search(idx_t n, const float* x, idx_t k, float* distances,
                idx_t* labels, const SearchParameters* params = nullptr) const override;
    FlatCodesDistanceComputer* get_FlatCodesDistanceComputer() const override;
    void sa_encode(idx_t n, const float* x, uint8_t* bytes) const override;
    void sa_decode(idx_t n, const uint8_t* bytes, float* x) const override;
};
```

| 字段 | 来源 | 作用 |
|---|---|---|
| `sq` | 成员 | 量化器本体：qtype、范围参数 `trained`、距离计算机工厂 |
| `code_size` | 继承自 `IndexFlatCodes` | 构造时从 `sq.code_size` 抄，决定每条码占几字节 |
| `codes` | 继承自 `IndexFlatCodes` | `ntotal * code_size` 连续字节码缓冲 |
| `ntotal` | 继承自 `Index` | 已入库向量数，也是 `codes` 的行数 |
| `is_trained` | 继承自 `Index` | 由 qtype 决定初值，`train` 收尾置 `true` |

### 一条码的内部：档号序列

设 `d = 8`、`QT_8bit`，一条向量 `[0.2, 0.7, -1.3, 2.1, ...]` 量化后变成 8 个档号，比如 `[51, 179, 12, 240, ...]`，占 8 字节。第 j 个档号 c 的代表值是 `vmin[j] + (c + 0.5) * vdiff[j] / 256`（非均匀模式每维一对 vmin/vdiff，uniform 模式全维共享）。搜索时查表用的「查询第 j 维到档 c 的距离」和解码用的「档 c 代表值」来自同一个中点定义——查表距离与重构向量是自洽的。

`QT_4bit` 下同样 8 维只占 4 字节：第 0、1 维的档号分别放在字节 0 的低 4 位与高 4 位。寻址公式是 `codes[i*code_size + j/2] >> (4*(j%2)) & 0x0F`。这类位打包让 4 位模式体积减半，但取档号多一次移位——理论压缩比与实测速度不完全同步。

### `SQDistanceComputer` 的接口

`get_FlatCodesDistanceComputer` 从 `sq.get_distance_computer(metric_type)` 拿到一个 `SQDistanceComputer`，设置 `code_size` 与 `codes` 指针后返回。它的核心方法 `query_to_code(const uint8_t* code)` 逐维取档、查表、累加得到一条码的近似距离，`distance_to_code` 是 final，直接转发过去。`query_to_codes_batch_4` 能一次算四条码，SIMD 特化会跨四个累加器展开内层维度循环。

这条接口与扫描器是两套入口：`search` 走 `select_InvertedListScanner` + `scan_codes`（配合堆维护 TopK），`range_search` / `IndexFlatCodes::search` 的默认路径走 `get_FlatCodesDistanceComputer`。两者共享 `sq` 的距离表构建逻辑，只是结果收集方式不同。

### 度量与堆方向的对应

| 度量 | 距离语义 | 堆类型 | 堆顶含义 | 初始化/收尾 |
|---|---|---|---|---|
| `METRIC_L2` | 距离越小越近 | `float_maxheap_array_t` | 当前最远的候选 | `maxheap_heapify` / `maxheap_reorder` |
| `METRIC_INNER_PRODUCT` | 相似度越大越近 | `float_minheap_array_t` | 当前最差的候选 | `minheap_heapify` / `minheap_reorder` |

方向搞反会让 TopK 完全错误：`IndexScalarQuantizer::search` 在入口用 `FAISS_THROW_IF_NOT` 做白名单，只放行这两种度量，其余直接抛异常，避免静默算错。这与 f04 讲的「`is_similarity_metric` 决定排序方向」是同一条纪律在索引层的落地。

### 三条不变量与两条读写路径

平铺存储能被 `IndexFlatCodes` 的通用方法直接复用，是因为它守住了三条不变量：`codes.size() == ntotal * code_size` 恒成立、第 i 条起点固定在 `i*code_size`、码长在构造期一次定死不随库内容变。第一条让 `add` 的「先 resize 再写再累加」与 `reset` 的「同时清零」始终对得上；第二条让 `scan_codes` 能把 `codes.data()` 当扁平数组顺序扫；第三条让 `sa_encode` / `sa_decode` 能对称地按同一布局读写。

围绕这份码数组有两条独立路径。**搜索路径**是 `set_query` 建表 → `scan_codes` 查表累加 → 堆收集 TopK，全程码只读、不解码。**重构路径**是 `sa_decode` → `sq.decode` → 档位中点还原浮点，只在 `reconstruct` 或显式解码时走。两者共用同一个档号 c 与同一个 `trained` 范围参数，但从不互相调用——搜索不会因为要算距离就把库码解码，重构也不会去建距离表。把这两条路径分开，是 SQ 索引全扫可用的结构前提。

### 与倒排兄弟的存储对照

| 维度 | `IndexScalarQuantizer`（扁平） | `IndexIVFScalarQuantizer`（倒排） |
|---|---|---|
| 码的位置 | `codes` 连续平铺 | 倒排表按桶号分链存 |
| 每条码内容 | 只有 SQ 档号 | SQ 档号 + 可选粗桶号 |
| 搜索范围 | 全库 `ntotal` 条 | 只扫 `nprobe` 条链 |
| 0 位模式 | 无桶号可依赖，几乎无用 | 用桶中心 `reconstruct` 重构 |

这张对照表点明一个常被忽略的事实：同一个 `ScalarQuantizer` 被两种索引复用，但存储容器完全不同。本页所有关于「平铺数组」「全表扫描」的结论只对扁平这一支成立；带 IVF 的兄弟索引有分桶、残差编码与 0 位专用分支，那是另一套路径。

<figure class="wiki-viz" data-viz="faiss-isq-query-heap-state" data-kind="collection-state" data-title="搜索时距离表只写一次、候选堆反复更新、库码全程只读"></figure>

## 怎么实现的

### 第一步：构造——抄码长、定训练状态

`IndexScalarQuantizer(int d_in, qtype, metric)` 的初始化列表是 `IndexFlatCodes(0, d_in, metric), sq(d_in, qtype)`，函数体按 qtype 决定 `is_trained`，再把 `code_size = sq.code_size`。四个免训练类型重新置回 `true`，其余保持基类或其他路径设好的 `false`——这一步没有任何距离表或码本计算，只是确定「这条路上要不要训练」。

### 第二步：训练——两行转发

`IndexScalarQuantizer::train(n, x)` 只有两句：`sq.train(n, x)` 与 `is_trained = true`。范围统计（minmax / meanstd / quantiles / optim）或预置码本填充全在量化器内完成，索引层不参与。训练产物写进 `sq.trained`，之后编码、建表、查表全部只读它——所以训练完成后量化器可以安全地被多个查询线程共享。

### 第三步：入库——复用 IndexFlatCodes::add

`add` 没有重写，走 `IndexFlatCodes::add`：查 `is_trained` → `codes.resize((ntotal+n)*code_size)` → `sa_encode` 写到尾部 → `ntotal += n`。`sa_encode` 先查 `is_trained`，再调 `sq.compute_codes(x, bytes, n)`。后者按 qtype 选具体 `SQuantizer`，逐向量调 `encode_vector`，把每个浮点值映射成档号并按 bits 打包。写入位置 `codes.data() + ntotal*code_size` 与行布局严格对齐。

`sa_decode` 同样先查 `is_trained`，再调 `sq.decode`——把档号还原成档位中点的浮点值。这条路径只在 `reconstruct` 或显式解码时走，搜索距离计算不碰它。

### 第四步：查询入口——三道守卫与度量白名单

`search` 依次检查 `k > 0`、`is_trained`、`metric_type` 是否属于 L2/IP 二者之一，任一不满足就抛 `FaissException`。参数里的 `sel` 从 `params->sel` 取出（无参数时为 `nullptr`），传给扫描器工厂。这三道守卫都在并行区之前，失败时不启动任何线程。

### 第五步：每线程一个扫描器

`#pragma omp parallel` 区内，每个线程调一次 `sq.select_InvertedListScanner(metric_type, nullptr, true, sel)` 拿到独立的 `InvertedListScanner`，设 `list_no = 0`（扁平索引没有桶号，直接当列表编号用）。扫描器内部持有查询状态——拿到查询后预计算距离表，这个状态是线程私有的，不能跨线程共享。这正是源码把 scanner 构造放在并行区内的原因。

### 第六步：逐查询的建表—扫码—收堆循环

`omp for` 分派查询。每条查询：按度量 `maxheap_heapify` / `minheap_heapify` 初始化 k 槽堆 → `scanner->set_query(x + i*d)` 建表 → `scanner->scan_codes(ntotal, codes.data(), nullptr, D, I, k)` 扫全库 → `maxheap_reorder` / `minheap_reorder` 整理结果。`scan_codes` 是热循环：对每条码逐维取档号、查表累加，得到的近似距离若优于堆顶就替换。全程不解码库向量。

### 第七步：距离表为什么比解码再算更快

建表成本是 `d × 2^bits` 次距离计算，一次查询付一次。之后扫 N 条码，每条 d 次查表加法。若改成「解码回浮点再算 d 维 L2」，每条要做 d 次还原 + d 次减法平方，且 d 维浮点运算无法复用。当 N 很大（百万级）时，建表成本被摊薄，扫描成本只随维度线性增长且常数极小——这是 SQ 索引全库扫描可用的根本原因，也与 f17 讲的 ADC 表复用是同一个权衡模式。

<figure class="wiki-viz" data-viz="faiss-isq-codewidth-curve" data-kind="curve-plot" data-title="码宽增加时体积上升与误差递减的权衡曲线"></figure>

## 一次操作里数据怎么变

拿 `d = 4`、`QT_4bit`、`RS_minmax`、一条查询扫 3 条码看完整流程。

| 步 | 动作 | `sq.trained` | `codes` | 扫描器距离表 | 堆 |
|---|---|---|---|---|---|
| 0 | 构造 | 空 | 0 字节 | — | — |
| 1 | `train(n, x)` | 4 个 vmin + 4 个 vdiff | 不变 | — | — |
| 2 | `add(3, x)` | 不变 | 3 × 2 = 6 字节 | — | — |
| 3 | `set_query(q)` | 只读 | 只读 | 4 维 × 16 档 = 64 个距离 | 空 |
| 4 | `scan_codes` 扫第 1 码 | 只读 | 只读 | 复用 | 1 个候选 |
| 5 | 扫完第 3 码 + reorder | 只读 | 只读 | 复用 | 有序 TopK |

第 1 步后 `trained` 的 8 个数定义了 4 个独立一维量化器，之后全程只读。第 2 步把 3 条 float 向量压成 6 字节（每条 4 个 4 位档号挤 2 字节）。第 3 步的 64 个距离一次算好，第 4、5 步全程复用。唯一被写的是堆——`D`/`I` 数组里只保留当前最优的 k 条。

### 三个数据块的不变与变

`codes` 与 `sq.trained` 从训练完成后就不再变化：一个存库内容、一个存量化规则，都是只读。距离表在每条查询的 `set_query` 时被重写一次，扫描期间只读。堆从空开始，每扫一条码最多更新一次。理解这个「变与不变」的边界，才能解释为什么 `sq` 可以跨查询共享、而 scanner 必须每线程一份——共享的只读数据与私有的易变数据被清晰分开。

### `QT_0bit` 的边界行为

扁平 `IndexScalarQuantizer` 在 `QT_0bit` 下 `code_size = 0`，`codes` 不存任何字节——这是「只算中心距离」的模式（f17 讲过它的 `train` 直接 return）。倒排兄弟 `IndexIVFScalarQuantizer` 为它专门写了分支：`add_core` 只把 ID 塞进倒排表、`decode_vectors` 用桶中心重构、`sa_decode` 从桶号还原中心。扁平这一支没有桶号可依赖，所以 `QT_0bit` 在扁平索引里几乎没有可用信息——这是选型时容易踩的坑：0 位类型是为 IVF-SQ 设计的，不是给扁平索引用的。

### 一次并行搜索的线程账

`omp parallel` 启动 T 个线程，每个线程造一个 scanner、分到 `n/T` 条查询。每条查询建一张表、扫一遍全库。总建表成本 `n × d × 2^bits`，总扫码成本 `n × ntotal × d` 次查表加法——两者都随查询数线性，但后者占大头。线程间没有共享的可写状态（`indexPQ_stats` 那种全局单例在 SQ 扁平索引里不存在），所以扩展性好；代价是每条查询都要各自建表，无法跨查询复用。

## 关键取舍

### 取舍一：字节码平铺换算术寻址

第 i 条在固定偏移、每维一档——O(1) 定位、顺序扫描缓存友好、序列化直接落盘。代价是追加只能 resize 尾部、删除要整体重排或标记墓碑。扁平 SQ 适合批量建库、只读查询；需要局部删除就得换带 `DirectMap` 的倒排家族。

### 取舍二：查表换扫描速度

一次付 `d × 2^bits` 建表成本，换每条码只做 d 次查表加法。库小时建表占比高、未必划算；库越大越划算。这与 PQ 的 ADC 是同一模式，区别在 SQ 逐维独立、表按维组织，PQ 逐段联合、表按子空间组织。

### 取舍三：码宽的二维权衡

4 位体积是 8 位的一半，但每维只有 16 档，误差更大；16 位（fp16/bf16）不压缩一半精度、免训练，但需要两倍空间。档数从 16→256→65536，误差递减但体积翻倍——拐点取决于数据分布与可接受的精度损失。faiss 把码宽作为 qtype 参数交给调用方，不替你选。

### 取舍四：支持 sel 掩码但不支持任意度量

SQ 扁平索引把 `sel` 传给扫描器，在进堆前过滤候选，比 `IndexPQ` 的直接拒绝更灵活；但度量只放行 L2/IP 两种，用入口白名单换「不会静默算错排序方向」。这是「能支持的做扎实、不能支持的早拒绝」的务实选择。

## 边界与常见误解

**误解一：以为搜索时会把字节码解码回浮点。** 不会。`scan_codes` 走的是查表累加路径，解码只在 `sa_decode` / `reconstruct`。这正是 SQ 全扫可用的原因。

**误解二：以为扫描器可以在线程间共享。** 不行。scanner 持有查询状态（距离表），源码在 `omp parallel` 区内为每线程各造一个。共享它会导致查询状态互相覆盖。

**误解三：以为 `QT_0bit` 在扁平索引里好用。** 它 `code_size = 0`，扁平索引没有桶号可依赖，几乎存不下信息。它是为 IVF-SQ 设计的，扁平场景应避开。

**误解四：以为度量可以随便选。** `search` 入口白名单只放行 `METRIC_L2` 与 `METRIC_INNER_PRODUCT`，其他度量抛异常——这不是限制，是防止排序方向搞反导致静默错误。

**误解五：以为 `code_size` 与 qtype 无关。** 强相关：8 位每维一字节、4 位两维一字节、6 位 `(d*6+7)/8`、fp16 每维两字节。选 qtype 就是选码长。

**误解六：以为 uniform 和非 uniform 的搜索表一样大。** 表大小都是 `d × 2^bits`（档位数只由 bits 决定），但 uniform 的档位代表值全维共享一对范围、非 uniform 逐维不同——表内容不同，形状相同。

**误解七：以为 `IndexIVFScalarQuantizer` 与本页是同一个类。** 不是。前者带粗量化器分桶、`train_encoder` 复用 `sq.train`、`encode_vectors` 按残差编码、有专门的 0 位分支；本页讲的是扁平这一支，码全平铺、查询全扫。

**误解八：以为 `sa_decode` 与查询距离用不同的档位值。** 用同一个。查表的「查询到档 c 的距离」与解码的「档 c 代表值」都来自档位中点定义，改了码本两条路径同时变。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexScalarQuantizer.h` | `IndexScalarQuantizer` | 扁平 SQ 索引的类声明与成员 `sq` |
| `faiss/IndexScalarQuantizer.cpp` | `train` | 两行转发：`sq.train` + 置 `is_trained` |
| `faiss/IndexScalarQuantizer.cpp` | `search` | 三道守卫、每线程扫描器、建表—扫码—收堆循环 |
| `faiss/IndexScalarQuantizer.cpp` | `sa_encode` / `sa_decode` | 编码/解码委托给 `sq`，带训练守卫 |
| `faiss/impl/ScalarQuantizer.h` | `SQDistanceComputer` | `query_to_code` 查表接口与四路批量 |
| `faiss/impl/ScalarQuantizer.cpp` | `select_InvertedListScanner` | 按度量选扫描器，支持 `sel` |
| `faiss/utils/Heap.h` | `float_maxheap_array_t` | L2 TopK 最大堆容器 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexScalarQuantizer` 与 `ScalarQuantizer` 的定义与实现出处。
- [faiss wiki: Lower memory footprint](https://github.com/facebookresearch/faiss/wiki/Lower-memory-footprint)：标量量化码宽选择与压缩比建议。
- [Scalar Quantization 综述（Gray & Neuhoff）](https://ieeexplore.ieee.org/document/29144)：标量量化与 Lloyd-Max 最优码本的理论基础。

## 与主核 / AI 的关系

主核把浮点向量原样存在定长 `vstore` 里保留精度，SQ 扁平索引用 8 位字节码换空间——两者在「定长记录换算术寻址」上同构，但精度策略相反。五条工程启示：

1. **可读写的状态要按线程边界切开。** `sq` 与 `codes` 全程只读可共享，扫描器持有查询状态必须每线程一份。给 agent 设计并发组件时，先分清「只读共享数据」与「易变私有状态」，别把它们塞进同一个对象。

2. **预计算表是「一次付、多次省」的通用模式。** 距离表算一次、扫全库复用。agent 系统里凡是重复出现的相似度计算，都应先问「能不能预处理成表或索引」。

3. **选型参数要连着实现路径一起看。** 4 位理论上是 8 位体积的一半，但取档号多一次位运算；`QT_0bit` 在扁平索引里几乎无用。理论压缩比和实测速度/可用性可能脱节——让 agent 选参数时，要连同实现分支一起核对。

4. **入口白名单防止静默错误。** 度量只放行两种，方向搞反会返回完全错误的 TopK。给系统暴露选项时，把不兼容组合挡在入口，比让它跑出看似正常的结果更安全。

5. **「不支持」要在接口层明确。** SQ 扁平索引支持 `sel` 掩码、PQ 索引直接拒绝——同样是能力边界，一个做进扫描器、一个抛异常。给 agent 写组件时，能力边界应当可查询、可预期，而不是藏在执行路径深处。
