---
project: faiss
feature: ivf-partition
title: IVF 倒排分区与搜索预算
page_type: feature
schema_version: 1
refs:
  - path: faiss/IndexIVF.h
    symbols: [Level1Quantizer, IndexIVFInterface, SearchParametersIVF, search_preassigned, nprobe]
  - path: faiss/IndexIVF.cpp
    symbols: [IndexIVF, search1, quantizer, get_InvertedListScanner]
  - path: faiss/invlists/InvertedLists.h
    symbols: [InvertedLists, ArrayInvertedLists, ScopedCodes, ScopedIds]
---
## 一句话职责

用粗量化器把向量空间切成 `nlist` 个倒排桶，查询时只探 `nprobe` 个桶，把全库扫描压缩成局部扫描。

## 机制是什么

**IVF（Inverted File Index）是 faiss 最核心的分区思想。** 训练阶段用 k-means 得到 `nlist` 个质心，每个向量被分到最近质心对应的桶；查询阶段先用同一个量化器找到最近的 `nprobe` 个桶，只在这些桶里做剩余计算。**召回率由 `nprobe / nlist` 直接控制**——这是 faiss 里最直观的精度/速度旋钮。

`faiss/IndexIVF.h` 把这套结构拆成三个类型：

1. **`Level1Quantizer`**：只持有一级量化器相关字段——`Index* quantizer`、`size_t nlist`、`char quantizer_trains_alone`、`bool own_fields`、`ClusteringParameters cp`、`Index* clustering_index`。注释刻意说「isolates the fields that are independent of the storage of the lists (especially training)」——**量化器训练与桶存储解耦**。
2. **`IndexIVFInterface`**：继承 `Level1Quantizer`，加 `nprobe` 与 `max_codes`，声明纯虚 `search_preassigned`——**「粗分配已做完」的搜索入口**。
3. **`SearchParametersIVF`**：继承 `SearchParameters`，字段比想象中丰富：`nprobe`、`max_codes`、`max_lists_num`、`ensure_topk_full`、`max_empty_result_buckets`、`sel_after_distance`、`quantizer_params`、`inverted_list_context`。每个字段都有精确注释，例如 `max_empty_result_buckets` 说「stop after this many consecutive probed lists add no in-radius results」——**一个用「连续空桶数」提前终止的启发式**。

**桶存储由 `InvertedLists` 抽象承担。** `InvertedLists` 持有 `nlist` 与 `code_size`，提供 `list_size` / `get_codes` / `get_ids` / `add_entry` / `update_entry` / `merge_from` 等虚函数；`ScopedCodes` / `ScopedIds` 是 RAII 包装，`ArrayInvertedLists` 是最简单的内存实现（`std::vector<std::vector<uint8_t>> codes` 与 `ids`）。**faiss 把「怎么存桶」完全交给这个接口**，于是可以有 `OnDiskInvertedLists`（mmap）、`BlockInvertedLists`（PQ 块码）、`HStackInvertedLists` / `VStackInvertedLists`（组合）等变体。

## 怎么实现的

**`Level1Quantizer` 构造函数把 `cp.niter` 设为 10**，注释解释「a low # iterations because this is typically used for large clusterings」——IVF 粗聚类的迭代次数刻意压低，因为桶数往往很大。

**`IndexIVF::search1`（1114 行）是单查询搜索的教科书实现。** 流程严格分五步：① `cur_nprobe = min(nlist, params ? params->nprobe : this->nprobe)`——**nprobe 永不超过 nlist**；② `quantizer->search(nx, x, cur_nprobe, coarse_dis, keys, quantizer_params)` 得到桶号与到质心的距离，并计时 `quantization_time`；③ `invlists->prefetch_lists(keys, nx * cur_nprobe)` 预取桶；④ `get_InvertedListScanner(false, nullptr, params)` 拿到扫描器并 `set_query(x)`；⑤ 对每个桶：`FAISS_THROW_IF_NOT_FMT(key < nlist, "Invalid key=...")`，跳过空桶，`scanner->set_list(key, coarse_dis[i])`，用 `ScopedCodes` / `ScopedIds` 取视图，调 `scanner->scan_codes(list_size, ...)`。**「量化 → 预取 → 逐桶扫描」三段式是 IVF 的核心循环**。

`add_search_times(quantization_time, getmillisecs() - t0)` 把量化与扫描耗时分别累加到统计——**faiss 自己就在量测这两个阶段**。

**`SearchParametersIVF` 的预算字段是可叠加的。** `max_codes` 限制访问码数，`max_lists_num` 限制桶数（FastScan 专用），`ensure_topk_full` 让 `max_codes` 至少覆盖 k 个候选，`sel_after_distance` 把 ID 过滤推迟到距离计算之后（仅批式 SQ 扫描实现）。这些字段对应的注释都很务实：**「哪个先触发就按哪个停」**。

**`InvertedListScanner` 是桶内扫描的策略对象。** `IndexIVF::get_InvertedListScanner` 基类抛 `"not implemented"`，由 `IndexIVFFlat` / `IndexIVFPQ` / `IndexIVFScalarQuantizer` 各自实现——**IVF 负责分区，扫描策略由子类决定**，这正是边界所在。

## 关键取舍

**源码事实：** `faiss/IndexIVF.h`（691 行）的 `Level1Quantizer` 注释「isolates the fields that are independent of the storage of the lists」，`SearchParametersIVF` 含 `nprobe` / `max_codes` / `max_lists_num` / `ensure_topk_full` / `max_empty_result_buckets` / `sel_after_distance`；`faiss/IndexIVF.cpp`（1859 行）的 `search1` 用 `cur_nprobe = min(nlist, ...)`、`quantizer->search` 计时、`prefetch_lists`、`scanner->scan_codes` 五步循环；`faiss/invlists/InvertedLists.h`（约 500 行）定义 `InvertedLists` 与 `ScopedCodes` / `ScopedIds`。

**架构推论：** 「nprobe 上限钳到 nlist」是防御性边界，避免无效参数导致越界访问。

**架构推论：** 「量化/扫描分别计时」说明 faiss 把 IVF 视作两阶段流水线，调优要看两段时间。

**架构推论：** 「桶存储接口抽象」让同一套搜索循环能跑内存、mmap 磁盘、分块多种后端——**这是 faiss 可扩展性最强的一处**。

**架构推论：** 「预算字段多且相互叠加」提供精细控制，但也意味着调用方要理解多个旋钮的交互——**灵活性与认知负担的折中**。

**而有一处主核明显更强：「分区策略与执行路径要能被解释」。** faiss 的 `nprobe` 是调用方传入的旋钮，系统不记录「为什么探了这几个桶」；主核有 `EXPLAIN ANALYZE` 展示索引扫描的桶/页命中数，`pg_stat_activity.wait_event_type` 揭示等待点——**「为什么扫这里」在主核是可查询的，在 faiss 是黑盒**。

对 agent 工程最直接的价值有五条。其一，**分区旋钮要显式**：`nprobe` 直接暴露精度/速度权衡。其二，**预算要可叠加**：码数、桶数、空桶数三道闸门。其三，**存储与算法解耦**：`InvertedLists` 让换后端不改搜索循环。其四，**两阶段分别计时**：量化与扫描各自优化。其五，**执行路径要可解释**：agent 的检索要能报告「探了哪些桶、为什么」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/IndexIVF.h` | `Level1Quantizer` | 粗量化器字段隔离（691 行） |
| `faiss/IndexIVF.h` | `SearchParametersIVF` | nprobe/预算旋钮集合 |
| `faiss/IndexIVF.cpp` | `search1` | 量化→预取→逐桶扫描（1859 行） |
| `faiss/IndexIVF.cpp` | `get_InvertedListScanner` | 桶内扫描策略入口 |
| `faiss/invlists/InvertedLists.h` | `InvertedLists` | 倒排桶存储抽象 |
| `faiss/invlists/InvertedLists.h` | `ScopedCodes` / `ScopedIds` | RAII 桶视图 |

## 参考

- [faiss 源码：IndexIVF.h](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexIVF.h)
- [faiss 源码：IndexIVF.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexIVF.cpp)
- [faiss 源码：InvertedLists.h](https://github.com/facebookresearch/faiss/blob/main/faiss/invlists/InvertedLists.h)
- [PostgreSQL EXPLAIN ANALYZE 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

faiss 的 IVF 分区与主核（多模态数据库内核 `engine/db/`）在「**把空间切成可枚举的桶、查询时只访问部分桶**」这个问题上同构——主核的 B+tree 范围扫描与 `index_key.c` 的分区键有同样的影子。

**「nlist 个倒排桶」对应主核的分区与页目录**：`vstore.h` 用 `row_id / k` 定位数据页、`engine/db/src/index/` 用 key 定位索引项；faiss 用 `quantizer->search` 找 `nprobe` 个桶号——**都是「先定位到局部、再局部扫描」的两级寻址**。

**「nprobe 精度旋钮」对应主核的 `enable_bitmapscan` / `enable_indexscan` 等 planner GUC**：都是调用方可调的执行策略开关。主核有 `pg_settings.source` 记录设置来源，faiss 的 nprobe 传进来就消失——**可审计性上主核更强**。

**「InvertedLists 存储抽象」对应主核的 `index_am.h` / `IndexAmRoutine`**：把「怎么存、怎么取」留给访问方法实现，上层只认接口。faiss 的 `ArrayInvertedLists` / `OnDiskInvertedLists` 类比主核的内存索引页与磁盘页。

**「max_codes/max_empty_result_buckets 预算」对应主核的 `work_mem` / `gin_fuzzy_search_limit` 等资源上限**：都是给执行引擎设预算，防止一次查询吃满资源。

对 agent 工程最直接的价值有五条。其一，**分区旋钮要显式暴露**：调用方能直接调精度/速度。其二，**预算要多重可叠加**：码数、桶数、空桶数三道闸门。其三，**存储与算法解耦**：换后端不改搜索循环。其四，**阶段分别计时**：量化与扫描各自优化。其五，**执行路径可解释**：agent 应报告探了哪些桶、为什么。
