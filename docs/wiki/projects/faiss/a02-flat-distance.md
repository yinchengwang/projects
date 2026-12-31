---
project: faiss
feature: flat-distance
title: 扁平索引与距离计算
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexFlat.cpp
    symbols: [IndexFlat, IndexFlatCodes, knn_L2sqr, float_maxheap_array_t]
  - path: faiss/IndexFlatCodes.cpp
    symbols: [IndexFlatCodes, add_sa_codes, reconstruct]
---

<figure class="wiki-viz" data-viz="faiss-a02-flat-distance" data-kind="flow-chart" data-title="Faiss 扁平索引与距离计算：IndexFlat、knn_L2sqr 与 Top-K 堆"></figure>

## 先讲个场景
### 场景一：小数据直接查，不做近似

一万条 128 维向量想找最相似的 10 条 —— 建 IndexFlatIP(128)，add 之后调 search(n, x, 10, distances, labels)：每个向量都算一遍距离，结果精确但代价是 O(n·d)。

### 场景二：精度基准

评估 IVF 或 PQ 的召回率前要先有「真值」：IndexFlat 的零近似结果就是那把尺子 —— 近似索引返回的前 K 条与它求交，得到 recall@K。

### 场景三：换一个内积度量

语义检索常用内积（点积越大越相似）：IndexFlatIP 把 metric 锁成 METRIC_INNER_PRODUCT，于是走 float_minheap_array_t 加 knn_inner_product。

### 场景四：Float16 输入的快速路径

numeric_type 为 Float16 且 metric 是 L2 或 IP 时，search_ex 走 knn_L2sqr_fp16 与 knn_inner_product_fp16；其他数值类型回落到基类抛错。

### 场景五：过滤后只搜一部分 id

SearchParameters 里的 IDSelector 让搜索跳过被过滤的向量 —— 扁平索引照样逐个码扫，只是被过滤的 id 不进堆。

### 场景六：先训练再添加？不需要

IndexFlat 的 is_trained 默认 true —— train 是空实现，直接 add 就行；只有 IVF、PQ 这类要先学码本的索引才要调 train。

### 场景七：换掉内部距离计算器

派生索引要实现 get_FlatCodesDistanceComputer：它返回一个 FlatCodesDistanceComputer，distance_to_code 逐个码给距离 —— HNSW 与 IVFFlat 都复用这套。

### 场景八：把码换个地方用

FlatCodes 的 codes 是连续字节数组，可以把整段拿出来存盘或传给别的索引；reconstruct 又能把它解回 float 向量 —— 读写两头都靠 sa_encode 与 sa_decode。

## 一句话职责
用 `IndexFlat` 做无近似的精确 kNN：把向量原样存在 `codes` 里，用 SIMD 距离函数 + 堆维护 Top-K。

## 机制是什么
**`IndexFlat` 是所有索引里最诚实的一个：不压缩、不分区，查询时把每个向量都算一遍距离。** 它的价值是作为精度基准和「小数据够用」的默认实现。

`IndexFlat` 继承 `IndexFlatCodes`，构造函数 `IndexFlat(d_, metric)` 直接把 `code_size` 设为 `sizeof(float) * d_`，`IndexFlatCodes` 再继承 `Index`——**「扁平」在结构上的含义就是「码长 = 原始浮点向量长度」**。`IndexFlatIP` 是 `IndexFlat` 的派生，只把 metric 锁成 `METRIC_INNER_PRODUCT`。

`IndexFlatCodes` 承担所有「定长码数组」的公共逻辑：`add()` 把 `codes` .resize 到 `(ntotal + n) * code_size`，调 `sa_encode` 把输入向量写进尾部，再推进 `ntotal`；`add_sa_codes()` 更进一步，直接 `memcpy` 已编码的码——**「编码」在 flat 里就是内存拷贝**。`remove_ids` 用 `memmove` 原地压缩存活向量，`reconstruct` 走 `sa_decode` 还原。

**搜索的核心是「堆」**：`IndexFlat::search` 按 metric 选三种路径——内积用 `float_minheap_array_t` + `knn_inner_product`，L2 用 `float_maxheap_array_t` + `knn_L2sqr`，其余度量走 `knn_extra_metrics`。注释写得很直白：「we see the distances and labels as heaps」。L2 用**最大堆**维护 Top-K（堆顶是当前最远者，便于淘汰），内积用**最小堆**（堆顶是当前最差者）——**同一个 Top-K 问题用两种堆序表达**。

`IndexFlat::search_ex` 是对 Float16 输入的快速路径：仅当 `numeric_type == Float16` 且 metric 是 L2/IP 时才走 `knn_L2sqr_fp16` / `knn_inner_product_fp16`，否则回落到基类 `Index::search_ex` 抛错。

### 为什么输出数组就是堆

float_maxheap_array_t 把 ids 与 val 两个数组本身当成堆的存储：堆顶在下标 0，sift 操作直接在调用方给的缓冲上做 —— 没有额外的结果对象，也没有最后一次拷贝。

## 怎么实现的
**`IndexFlat::search`（980 行文件里的前 60 行）的实现极短。** 先 `IDSelector* sel = params ? params->sel : nullptr`，再 `FAISS_THROW_IF_NOT(k > 0)`；然后按 metric 三分支构造堆对象：`float_minheap_array_t res = {n, k, labels, distances}` 或 `float_maxheap_array_t res = {...}`。**把输出数组直接当堆的底层存储**——没有额外的 Top-K 结果对象，省一次拷贝。

`knn_L2sqr` / `knn_inner_product` 在 `faiss/utils/distances.h` 声明，底层用 SIMD 派发（`faiss/impl/simd_dispatch.h` 被包含）。`IndexFlat.cpp` 后半部分定义了 `FlatL2Dis` / `FlatIPDis` 等 `FlatCodesDistanceComputer` 子类，`distance_to_code` 直接 `fvec_L2sqr<SL>(q, (float*)code, d)`，`symmetric_dis` 算两个码之间的距离——**为 HNSW 等需要「向量间距离」的索引提供复用入口**。

`IndexFlatCodes::search`（`IndexFlatCodes.cpp` 279 行）是通用码数组搜索：从 `get_FlatCodesDistanceComputer()` 拿到距离计算机，逐码扫。派生索引只需实现 `sa_encode` / `get_FlatCodesDistanceComputer`，就自动获得 add/search/reconstruct 全链路——**这是 faiss 里最重要的模板方法模式**。

`IndexFlatCodes::reset()` 有一个细节：`codes.is_owned` 为真才 `clear()`，否则把 `MaybeOwnedVector` 整个替换成新对象。注释写「a view (mmap / zero-copy load) cannot be cleared in place」——**mmap 加载的只读视图不能被原地清空**，这是零拷贝加载引入的生命周期约束。

### FlatCodes 的模板方法

IndexFlatCodes::add 打开头：codes.resize 之后调 sa_encode 写尾部；search 打开头：拿 get_FlatCodesDistanceComputer 然后逐码扫。派生索引只写三个钩子，全链路都有。

## 关键取舍
**源码事实：** `faiss/IndexFlat.cpp`（980 行）的 `search` 用 `float_minheap_array_t`（IP）与 `float_maxheap_array_t`（L2）两个堆类型，注释「we see the distances and labels as heaps」；`search_ex` 仅在 `Float16` + L2/IP 时走 `knn_*_fp16`。`faiss/IndexFlatCodes.cpp`（333 行）的 `add` 用 `codes.resize((ntotal + n) * code_size)` + `sa_encode`，`add_sa_codes` 直接 `memcpy`，`reset` 对 `!codes.is_owned` 的 mmap 视图整个替换容器。

**架构推论：** 「码长等于原始维度」让 `reconstruct` 与 `add` 都是 O(1)  memcpy，代价是零压缩、内存占用最大。

**架构推论：** 「输出数组即堆存储」是极致的内存复用，但把距离与标签两个数组绑成隐式不变量——顺序必须严格对应。

**架构推论：** 「模板方法（sa_encode / distance computer）」让压缩索引复用 flat 的容器逻辑，代价是派生类必须正确实现所有钩子。

**架构推论：** 「mmap 视图不可原地清空」说明零拷贝加载改变了对象所有权语义——**性能优化会改变 API 行为**。

**而有一处主核明显更强：「顺序扫描要能被观察与解释」。** faiss 的 `knn_L2sqr` 扫完不留下任何执行痕迹；主核有 `EXPLAIN ANALYZE` 报告顺序扫描的行数、耗时与过滤丢弃数，`pg_stat_activity.wait_event_type` 能看当前等待点——**「扫了多少、花了多久」在 faiss 里要靠调用方自己计时**。

对 agent 工程最直接的价值有五条。其一，**基准实现要诚实**：flat 的零近似是判断 PQ/HNSW 召回率的标尺。其二，**堆序与问题语义要对应**：L2 用最大堆、内积用最小堆。其三，**模板方法复用容器逻辑**：让压缩索引只实现编码与距离。其四，**所有权变化要反映到 API**：mmap 视图不能直接 reset。其五，**扫描要有可观测性**：agent 的检索要能报告扫了多少、耗时多少。

## 源码落点
| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/IndexFlat.cpp` | `IndexFlat` | 精确 kNN 索引（980 行） |
| `faiss/IndexFlat.cpp` | `knn_L2sqr` | L2 距离 Top-K 堆搜索 |
| `faiss/IndexFlat.cpp` | `float_maxheap_array_t` | L2 最大堆结果容器 |
| `faiss/IndexFlatCodes.cpp` | `IndexFlatCodes` | 定长码数组基类（333 行） |
| `faiss/IndexFlatCodes.cpp` | `add_sa_codes` | 已编码码的直接 memcpy |

## 参考
- [faiss 源码：IndexFlat.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexFlat.cpp)
- [faiss 源码：IndexFlatCodes.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexFlatCodes.cpp)
- [faiss Wiki：Faiss indexes](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系
faiss 的扁平扫描与主核（多模态数据库内核 `engine/db/`）的向量暴力扫描在「**不做近似时的基线路径**」上同构——主核的 `hnsw_am.c` 在 HNSW 未建好或 `ef` 很小时也要回退到顺序比较。

**「输出数组即堆」对应主核的 `Heap`（`hnsw_internal.h` 的 `h_push` / `h_pop`）**：两者都用堆维护候选集，faiss 用 `float_maxheap_array_t` 直接复用输出缓冲，主核用 `HItem{a, n, cap, max}` 显式管理——**faiss 省内存，主核更通用（同一堆可切换最大/最小序）**。

**「码长 = 原始向量长度」对应主核的 `vstore` 列式存储**：`vstore.h` 注释「一页连续放 K 个向量，同一维度分量挨着」，寻址 `row_id / k` 与 `20 + 槽号 × dim × 4`；faiss 的 `codes.resize((ntotal+n) * code_size)` 是纯线性数组——**主核有分页与目录，faiss 假定连续内存**。

**「mmap 视图不可 reset」对应主核的 `pg_locks` / MVCC 可见性**：主核通过页级锁与快照管理共享存储的一致性，faiss 用 `is_owned` 标志防止零拷贝视图被破坏——**都把「只读共享」当成一等公民**。

**「SIMD 派发」对应主核的 `vec_bench` 对照基准**：主核有 `hnswlib_ref` 做参照实现，faiss 用 `with_simd_level` 在不同指令集间派发——**性能优化都需要基准来证明收益**。

对 agent 工程最直接的价值有五条。其一，**保留诚实基线**：精确搜索是评估近似召回的标尺。其二，**堆序要对准语义**：最大/最小堆别用反。其三，**模板方法复用公共逻辑**：编码与距离可插拔。其四，**只读视图要特殊处理**：zero-copy 改变生命周期。其五，**扫描要可观测**：agent 应报告扫描规模与耗时。

## 数据结构长什么样
### IndexFlat 与 IndexFlatCodes 的字段

IndexFlatCodes 持有 codes（MaybeOwnedVector<uint8_t>，码数组）、code_size（每码字节数）、ntotal（向量数）。IndexFlat 只多 metric 与 metric_arg。codes 的 is_owned 决定它是自己分配的缓冲还是 mmap 视图 —— reset 据此走不同路径。

### Index 基类的字段

int d（维度）、idx_t ntotal（向量数）、bool verbose、bool is_trained、MetricType metric_type、float metric_arg —— IndexFlat 构造时把 is_trained 直接设 true（不需要训练）。

### 堆容器：float_maxheap_array_t

n（查询数）、k（每个查询要的前 K 个数）、ids（标签数组）、val（距离数组）—— 四个字段把「输出缓冲」直接当成堆。float_minheap_array_t 与 maxheap 两个类型只差比较方向。

### 输出数组的两个参数

search 的参数 distances 与 labels 是调用方给的并行数组，布局是 n 行 k 列 —— 索引只往里写、不分配。所以「输出数组即堆的存储」省了一次拷贝。

### MaybeOwnedVector 的 is_owned

codes 若来自 mmap 或零拷贝加载，is_owned 为 false —— 进程不能原地 clear 一个只读映射，于是 reset 把它整个换成新对象。

### 码的地址怎么算

码 i 的地址是 codes.data() 加 i 乘 code_size —— 扁平索引的 code_size 等于 sizeof(float) 乘 d。这个乘法在 add、search、reconstruct 三处都要做，是码数组寻址的唯一定义。

### SearchParameters 与 IDSelector

搜索时可传 SearchParameters：基类只有一个 IDSelector* sel（过滤选择器），所有权归调用方。派生索引可定义自己的子类（如 SearchParametersIVF）。

### MetricType 枚举

METRIC_INNER_PRODUCT（内积、点积越大越相似）、METRIC_L2（平方欧氏距离）与 L1、Linf 等其他度量；metric_arg 是额外参数。IndexFlat 的构造参数 metric 就定死在这里。

### IndexFlatCodes 的派生类

IndexFlat（float 码）、IndexPQ、IndexScalarQuantizer、IndexHNSWFlat 等 —— 只要码定长，就继承它并实现 sa_encode、sa_decode 与 get_FlatCodesDistanceComputer 三个钩子。

### FlatCodesDistanceComputer 接口

distance_to_code 与 symmetric_dis 是两个核心方法：前者给查询到码的距离，后者给两个码之间的距离（HNSW 建图时用）。distance_to_code 在 IndexFlat 里直接调 fvec_L2sqr。

### 码数组的容量与长度

codes 是一个连续字节数组，长度等于 ntotal 乘 code_size。add 时 resize 到 (ntotal+n) 乘 code_size —— 多出来的尾部正好放 n 个新码；remove 后长度跟着 ntotal 缩。

### Index 的虚函数表

Index 里是纯虚与默认实现混合：add 是纯虚，train 默认空实现，search 与 reconstruct 有默认版本 —— 子类继承时只覆盖需要的。IndexFlat 覆盖了 search 与 add。

### IndexFlat 的 metric 分支

search 里按 metric 分三支：METRIC_INNER_PRODUCT 走 minheap 与 knn_inner_product，METRIC_L2 走 maxheap 与 knn_L2sqr，其他走 knn_extra_metrics —— 三个分支各自选堆类型。

### 两个并行数组的绑定

labels 与 distances 是分离的两个指针，但语义上必须一一对应：第 i 个查询第 j 名的标签 labels[i*k+j] 对应距离 distances[i*k+j]。堆操作同时改两边，所以它们的长度必须一致。

### sa_encode 与 Uniform

IndexFlat 的 sa_encode 是 Uniform 拷贝：把输入 float 逐字节写进码。sa_decode 反过来按 code_size 取回 —— 没有压缩也就没有误差。

### 数据类型

IndexFlat 只处理 float32；IndexFlatIP / IndexFlatL2 是它的别名派发，IndexFlat 本身按 metric 决定走哪条分支。

## 一次操作里数据怎么变
### 一次 search 的过程

先拿 sel（可空过滤），再 FAISS_THROW_IF_NOT(k > 0)；然后按 metric 构造 res = {n, k, labels, distances} 当堆；再调 knn_L2sqr 或 knn_inner_product 扫完全部 codes；距离与标签就位后按堆序整理返回。

### 一次 add 的尾变

codes.resize((ntotal + n) * code_size) 之后 sa_encode 逐条把 float 向量拷进尾部，最后 ntotal 加 n —— 新标签就是 ntotal 到 ntotal+n-1 这一区间。

### 一次 reconstruct 的回读

reconstruct(key, recons) 用 sa_decode 把第 key 条码解回 float 向量 —— 扁平索引里这等于拷贝，量化索引里则是解码。

### 一次 reset 的分叉

reset 时看 codes.is_owned：为真就 clear() 并把 ntotal 归零；为假（mmap 视图）就把 MaybeOwnedVector 整个替换成新对象 —— 注释写着 a view (mmap / zero-copy load) cannot be cleared in place。

### 一次 add_sa_codes 的直达

add_sa_codes(codes) 没有 sa_encode 那一步，直接 memcpy 到尾部 —— 当调用方手里已有编码好的码时最省。

### 一次 remove_ids 的原地压缩

remove_ids(sel) 用 memmove 把存活向量往前压：谁被删取决于 sel，压缩后 ntotal 减小 —— 被删向量的码被后面的覆盖，标签随之重排。

### 一次 knn 的批量形状

distances 与 labels 的形状是 n 行 k 列（每个查询一行）—— 调用方给的两个数组必须至少这么大，索引不检查容量。

### 一次 k 大于 ntotal

堆里只能填到 ntotal 条，其余槽位标签为 -1、距离为极值 —— 调用方要按 labels 过滤，别把 -1 当成真命中。

### 一次 search 的参数检查

FAISS_THROW_IF_NOT(k > 0) 在扫之前就检查：k 为 0 没有意义；过滤选择器 sel 为空表示不过滤，所有向量都参与。

### 一次度量不一致的后果

用 L2 距离建的索引按 IP 语义搜，堆序会反（最大堆却按最小距离淘汰）—— 结果不是「相似度最高的」，而是看似随机的子集。

### 一次删后的重排

remove_ids 用 memmove 压完之后，后面向量的标签整体前移；旧标签不再对应原向量 —— 需要稳定 id 的场合要自己维护映射（IDMap）。

### 一次 search 的返回

结果不在新对象里，而是直接写满调用方给的 distances 与 labels —— 第 i 个查询的前 K 个就在下标 i 乘 k 到 i 乘 k 加 k 减一。

### 一次 k 等于 ntotal

每个查询都能拿到全部向量 —— 但此时堆退化成一个带哨兵的全排序，代价最高。

## 边界与常见误解
- 「扁平索引可以直接当真值」不完全是：度量必须与被比较的近似索引一致（L2 对 L2、IP 对 IP），精度还受输入浮点类型影响。
- 「k 可以随便大」：k 大于 ntotal 时堆里会填不满，未命中的槽位标签为 -1；k 为 0 会直接抛 FAISS_THROW_IF_NOT(k > 0)。
- 「码长等于维度就没问题」：code_size 是字节数（sizeof(float) 乘 d），不是元素个数；用错会读到相邻向量。
- 「search_ex 对所有数值类型都快」：只有 Float16 且 metric 为 L2 或 IP 时走 fp16 快速路径，其他数值类型回落到基类抛 unsupported numeric type。
- 「结果已经排好序」：返回值按堆序整理（距离升序），但未命中的槽位是 -1，调用方要自己过滤。
- 「内存不够能靠分页」：扁平索引假定连续内存（codes 是一个大数组），内存不够只能换 IVF、PQ 或 HNSW 这些近似索引。

- 指令集派发：knn_L2sqr 与 knn_inner_product 按 CPU 能力派发到不同 SIMD 实现，结果有浮点舍入差异。
- 线程安全：只读搜索可以在多线程里并行调用同一个 Index，但 add 与 search 不能同时进行。
- 标签的来源：扁平索引的标签就是 add 顺序（ntotal 到 ntotal+n-1），删改之后标签不再连续。

- FlatCodesDistanceComputer 给的是「查询到码」的距离，不是码与码的距离 —— 后者走 symmetric_dis，两者别混。
- 不支持增量的度量：L2 与 IP 有 fp16 快速路径，其他度量（L1、Linf）一律走 knn_extra_metrics 的通用实现，慢不止一点。
