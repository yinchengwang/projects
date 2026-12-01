---
project: faiss
feature: flat-distance
title: 扁平索引与距离计算
page_type: feature
schema_version: 1
refs:
  - path: faiss/IndexFlat.cpp
    symbols: [IndexFlat, IndexFlatCodes, knn_L2sqr, float_maxheap_array_t]
  - path: faiss/IndexFlatCodes.cpp
    symbols: [IndexFlatCodes, add_sa_codes, reconstruct]
---
## 一句话职责

用 `IndexFlat` 做无近似的精确 kNN：把向量原样存在 `codes` 里，用 SIMD 距离函数 + 堆维护 Top-K。

## 机制是什么

**`IndexFlat` 是所有索引里最诚实的一个：不压缩、不分区，查询时把每个向量都算一遍距离。** 它的价值是作为精度基准和「小数据够用」的默认实现。

`IndexFlat` 继承 `IndexFlatCodes`，构造函数 `IndexFlat(d_, metric)` 直接把 `code_size` 设为 `sizeof(float) * d_`，`IndexFlatCodes` 再继承 `Index`——**「扁平」在结构上的含义就是「码长 = 原始浮点向量长度」**。`IndexFlatIP` 是 `IndexFlat` 的派生，只把 metric 锁成 `METRIC_INNER_PRODUCT`。

`IndexFlatCodes` 承担所有「定长码数组」的公共逻辑：`add()` 把 `codes` .resize 到 `(ntotal + n) * code_size`，调 `sa_encode` 把输入向量写进尾部，再推进 `ntotal`；`add_sa_codes()` 更进一步，直接 `memcpy` 已编码的码——**「编码」在 flat 里就是内存拷贝**。`remove_ids` 用 `memmove` 原地压缩存活向量，`reconstruct` 走 `sa_decode` 还原。

**搜索的核心是「堆」**：`IndexFlat::search` 按 metric 选三种路径——内积用 `float_minheap_array_t` + `knn_inner_product`，L2 用 `float_maxheap_array_t` + `knn_L2sqr`，其余度量走 `knn_extra_metrics`。注释写得很直白：「we see the distances and labels as heaps」。L2 用**最大堆**维护 Top-K（堆顶是当前最远者，便于淘汰），内积用**最小堆**（堆顶是当前最差者）——**同一个 Top-K 问题用两种堆序表达**。

`IndexFlat::search_ex` 是对 Float16 输入的快速路径：仅当 `numeric_type == Float16` 且 metric 是 L2/IP 时才走 `knn_L2sqr_fp16` / `knn_inner_product_fp16`，否则回落到基类 `Index::search_ex` 抛错。

## 怎么实现的

**`IndexFlat::search`（980 行文件里的前 60 行）的实现极短。** 先 `IDSelector* sel = params ? params->sel : nullptr`，再 `FAISS_THROW_IF_NOT(k > 0)`；然后按 metric 三分支构造堆对象：`float_minheap_array_t res = {n, k, labels, distances}` 或 `float_maxheap_array_t res = {...}`。**把输出数组直接当堆的底层存储**——没有额外的 Top-K 结果对象，省一次拷贝。

`knn_L2sqr` / `knn_inner_product` 在 `faiss/utils/distances.h` 声明，底层用 SIMD 派发（`faiss/impl/simd_dispatch.h` 被包含）。`IndexFlat.cpp` 后半部分定义了 `FlatL2Dis` / `FlatIPDis` 等 `FlatCodesDistanceComputer` 子类，`distance_to_code` 直接 `fvec_L2sqr<SL>(q, (float*)code, d)`，`symmetric_dis` 算两个码之间的距离——**为 HNSW 等需要「向量间距离」的索引提供复用入口**。

`IndexFlatCodes::search`（`IndexFlatCodes.cpp` 279 行）是通用码数组搜索：从 `get_FlatCodesDistanceComputer()` 拿到距离计算机，逐码扫。派生索引只需实现 `sa_encode` / `get_FlatCodesDistanceComputer`，就自动获得 add/search/reconstruct 全链路——**这是 faiss 里最重要的模板方法模式**。

`IndexFlatCodes::reset()` 有一个细节：`codes.is_owned` 为真才 `clear()`，否则把 `MaybeOwnedVector` 整个替换成新对象。注释写「a view (mmap / zero-copy load) cannot be cleared in place」——**mmap 加载的只读视图不能被原地清空**，这是零拷贝加载引入的生命周期约束。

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
