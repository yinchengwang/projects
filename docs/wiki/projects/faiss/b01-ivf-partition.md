---
project: faiss
feature: ivf-partition
title: IVF 倒排分区与搜索预算
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexIVF.h
    symbols: [Level1Quantizer, IndexIVFInterface, SearchParametersIVF, search_preassigned, nprobe]
  - path: faiss/IndexIVF.cpp
    symbols: [IndexIVF, search1, quantizer, get_InvertedListScanner]
  - path: faiss/invlists/InvertedLists.h
    symbols: [InvertedLists, ArrayInvertedLists, ScopedCodes, ScopedIds]
---

<figure class="wiki-viz" data-viz="faiss-b01-ivf-partition" data-kind="flow-chart" data-title="Faiss IVF 倒排分区与搜索预算：nlist、nprobe 与三段式扫描"></figure>

## 先讲个场景

### 场景一：用倒排把全库变成局部

一千万条向量，nlist 取 4096 —— 每个桶平均两千多条。查询时探 16 个桶（nprobe=16），只扫三万多条，代价从一千万降到三万。

### 场景二：把 nprobe 当旋钮拧

nprobe 从 1 调到 16 再调到 64，recall@10 跟着涨、延迟跟着涨 —— nprobe 除以 nlist 就是被访问的码比例，这是 faiss 里最直观的精度与速度旋钮。

### 场景三：训练为什么只迭代 10 次

桶数往往很大，粗聚类的 k-means 把 cp.niter 压到 10 —— 注释说 a low # iterations because this is typically used for large clusterings。

### 场景四：换一种桶存储

内存里的 ArrayInvertedLists 换成 mmap 的 OnDiskInvertedLists —— 搜索循环一行不用改，因为倒排表是接口。

### 场景五：给查询加预算

担心一次查询吃满资源：max_codes 限制访问的码数，max_lists_num 限制桶数，max_empty_result_buckets 在连续空桶太多时提前停 —— 哪个先触发就按哪个停。

### 场景六：训练量与 nlist 的关系

每个桶最好有几十到几百个向量：桶太少等于没分区，桶太多则每桶样本太少、质心不稳。nlist 通常取 sqrt(N) 量级。

### 场景七：多个索引共用同一套质心

quantizer 可以是一个独立对象（own_fields 为假时不负责释放）—— 几个索引共用一套质心，省一份内存与一次训练。

### 场景八：自检搜索时间

search1 把 quantization_time 与扫描时间分开累加 —— 慢的时候先看是粗量化慢还是桶内扫描慢，再决定调 nlist 还是调 nprobe。

## 一句话职责

用粗量化器把向量空间切成 `nlist` 个倒排桶，查询时只探 `nprobe` 个桶，把全库扫描压缩成局部扫描。

## 机制是什么

**IVF（Inverted File Index）是 faiss 最核心的分区思想。** 训练阶段用 k-means 得到 `nlist` 个质心，每个向量被分到最近质心对应的桶；查询阶段先用同一个量化器找到最近的 `nprobe` 个桶，只在这些桶里做剩余计算。**召回率由 `nprobe / nlist` 直接控制**——这是 faiss 里最直观的精度/速度旋钮。

`faiss/IndexIVF.h` 把这套结构拆成三个类型：

1. **`Level1Quantizer`**：只持有一级量化器相关字段——`Index* quantizer`、`size_t nlist`、`char quantizer_trains_alone`、`bool own_fields`、`ClusteringParameters cp`、`Index* clustering_index`。注释刻意说「isolates the fields that are independent of the storage of the lists (especially training)」——**量化器训练与桶存储解耦**。
2. **`IndexIVFInterface`**：继承 `Level1Quantizer`，加 `nprobe` 与 `max_codes`，声明纯虚 `search_preassigned`——**「粗分配已做完」的搜索入口**。
3. **`SearchParametersIVF`**：继承 `SearchParameters`，字段比想象中丰富：`nprobe`、`max_codes`、`max_lists_num`、`ensure_topk_full`、`max_empty_result_buckets`、`sel_after_distance`、`quantizer_params`、`inverted_list_context`。每个字段都有精确注释，例如 `max_empty_result_buckets` 说「stop after this many consecutive probed lists add no in-radius results」——**一个用「连续空桶数」提前终止的启发式**。

**桶存储由 `InvertedLists` 抽象承担。** `InvertedLists` 持有 `nlist` 与 `code_size`，提供 `list_size` / `get_codes` / `get_ids` / `add_entry` / `update_entry` / `merge_from` 等虚函数；`ScopedCodes` / `ScopedIds` 是 RAII 包装，`ArrayInvertedLists` 是最简单的内存实现（`std::vector<std::vector<uint8_t>> codes` 与 `ids`）。**faiss 把「怎么存桶」完全交给这个接口**，于是可以有 `OnDiskInvertedLists`（mmap）、`BlockInvertedLists`（PQ 块码）、`HStackInvertedLists` / `VStackInvertedLists`（组合）等变体。

### 为什么 nlist 个质心就能分区

k-means 把空间切成 nlist 个 Voronoi 单元：一个向量离哪个质心最近就进哪个桶。查询时只要附近的向量在附近桶里，探 nprobe 个桶就能捞到大部分真近邻。

## 怎么实现的

**`Level1Quantizer` 构造函数把 `cp.niter` 设为 10**，注释解释「a low # iterations because this is typically used for large clusterings」——IVF 粗聚类的迭代次数刻意压低，因为桶数往往很大。

**`IndexIVF::search1`（1114 行）是单查询搜索的教科书实现。** 流程严格分五步：① `cur_nprobe = min(nlist, params ? params->nprobe : this->nprobe)`——**nprobe 永不超过 nlist**；② `quantizer->search(nx, x, cur_nprobe, coarse_dis, keys, quantizer_params)` 得到桶号与到质心的距离，并计时 `quantization_time`；③ `invlists->prefetch_lists(keys, nx * cur_nprobe)` 预取桶；④ `get_InvertedListScanner(false, nullptr, params)` 拿到扫描器并 `set_query(x)`；⑤ 对每个桶：`FAISS_THROW_IF_NOT_FMT(key < nlist, "Invalid key=...")`，跳过空桶，`scanner->set_list(key, coarse_dis[i])`，用 `ScopedCodes` / `ScopedIds` 取视图，调 `scanner->scan_codes(list_size, ...)`。**「量化 → 预取 → 逐桶扫描」三段式是 IVF 的核心循环**。

`add_search_times(quantization_time, getmillisecs() - t0)` 把量化与扫描耗时分别累加到统计——**faiss 自己就在量测这两个阶段**。

**`SearchParametersIVF` 的预算字段是可叠加的。** `max_codes` 限制访问码数，`max_lists_num` 限制桶数（FastScan 专用），`ensure_topk_full` 让 `max_codes` 至少覆盖 k 个候选，`sel_after_distance` 把 ID 过滤推迟到距离计算之后（仅批式 SQ 扫描实现）。这些字段对应的注释都很务实：**「哪个先触发就按哪个停」**。

**`InvertedListScanner` 是桶内扫描的策略对象。** `IndexIVF::get_InvertedListScanner` 基类抛 `"not implemented"`，由 `IndexIVFFlat` / `IndexIVFPQ` / `IndexIVFScalarQuantizer` 各自实现——**IVF 负责分区，扫描策略由子类决定**，这正是边界所在。

### search1 的三段式

量化（粗分配）→ 预取（把桶数据拿进内存）→ 逐桶扫描（scanner->scan_codes）—— 每一段有自己的计时，慢的时候就知道是哪一段。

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

## 数据结构长什么样

### Level1Quantizer 的字段

Index* quantizer（一级质心索引）、size_t nlist（桶数）、char quantizer_trains_alone、bool own_fields（是否兼职释放）、ClusteringParameters cp（聚类参数，niter 默认 10）、Index* clustering_index。

### IndexIVFInterface 的字段

继承 Level1Quantizer，加 nprobe 与 max_codes，并声明纯虚 search_preassigned —— 粗分配已做完时的搜索入口。

### SearchParametersIVF 的字段组

nprobe、max_codes、max_lists_num、ensure_topk_full、max_empty_result_buckets、sel_after_distance、quantizer_params、inverted_list_context —— 预算字段可叠加。

### InvertedLists 的接口

nlist 与 code_size 两个字段；list_size / get_codes / get_ids / add_entry / update_entry / merge_from 等虚函数。ScopedCodes 与 ScopedIds 是 RAII 包装，ArrayInvertedLists 是最简单的内存实现。

### InvertedListScanner 是策略对象

get_InvertedListScanner 基类抛 not implemented；IndexIVFFlat / IndexIVFPQ / IndexIVFScalarQuantizer 各自实现 —— IVF 负责分区，扫描由子类决定。set_query、set_list、scan_codes 是它的三个动作。

### 桶的五种实现

ArrayInvertedLists（内存数组）、OnDiskInvertedLists（mmap 文件）、BlockInvertedLists（PQ 块码）、HStackInvertedLists 与 VStackInvertedLists（水平/垂直组合）—— 都实现同一个 InvertedLists 接口。

### ScopedCodes 与 ScopedIds 的 RAII

两个包装类在构造时借出码与 id 的视图、析构时归还 —— 对应 release_codes / release_ids。磁盘后端要在这里做引用计数。

### list_size 与 id 数组

get_ids(key, ids) 取桶内 id 数组，list_size(key) 返回桶内向量数 —— 扫描器只关心这两样。

### nlist 与桶号的取值范围

桶号是 [0, nlist) 的整数，由 quantizer->assign 给出；search1 里 FAISS_THROW_IF_NOT(key < nlist) 兜底，越界直接抛异常。

### SearchParametersIVF 的 quantizer_params

粗量化器自己的搜索参数（指针）—— 把「找桶」这一步的参数与「扫桶」的参数分开传。

### 质心与粗量化器的形状

quantizer 自身是个 Index（通常是 IndexFlatL2 或 IndexFlatIP），里面放着 nlist 乘 d 的质心矩阵。粗量化就是一次小规模 kNN：查最近的 nprobe 个质心。

### 桶号的来源

桶号就是质心的编号，由 quantizer->assign 给出；向量被分到最近质心的桶里 —— 桶号与质心一一对应。

### list_size 与 get_ids 的组合

扫描前先 list_size(key) 拿到桶长，再 get_ids 取 id 数组、get_codes 取视图 —— 每次扫描都从模板开头的这两个动作开始。

### 预算字段的默认值

默认全为 0 或关闭：0 表示不限（max_codes、max_lists_num），max_empty_result_buckets 只在开启时生效 —— 默认行为就是「全部探到的桶都扫」。

### 码与 id 的两套数组

每个桶有两套数组：codes 存码（长度 list_size 乘 code_size 字节），ids 存向量编号（长度 list_size）—— 两者下标一一对应。

### 空桶与占位

空桶的 list_size 为 0 —— 内存实现里它就是一个空的 vector，扫描时直接跳过；nosize 变体则连桶大小都不记。

### 码的排列

单桶内码是连续字节数组：第 j 条码的地址是桶起始加 j 乘 code_size —— 与扁平索引的寻址方式完全一致。

### 一个桶的三件套

一个桶由 key（bucket key 就是桶号）、codes 数组与 ids 数组组成 —— 扫描器拿到的三个参数正是它。

### nosize 变体

InvertedLists 还有 nosize 变体：不记录每个桶的大小（在当下标什么时候用不确定时省一次统计），查询靠 list_size 的默认实现返回 0。

## 一次操作里数据怎么变

### 一次 add 的落桶

add 时先用 quantizer->assign 给每个向量找最近质心得到桶号，再 add_entries 把码与 id 写进对应倒排表 —— 桶号就是「向量属于哪个质心」。

### 一次 search1 的五步

① cur_nprobe = min(nlist, params->nprobe)，nprobe 永不超 nlist；② quantizer->search 得到桶号与 coarse_dis 并计时；③ prefetch_lists 预取；④ get_InvertedListScanner 并 set_query；⑤ 对每个桶 FAISS_THROW_IF_NOT(key < nlist)、跳空桶、set_list、scanner->scan_codes。

### 一次阶段计时

add_search_times(quantization_time, getmillisecs() - t0) 把量化与扫描耗时分别累加 —— 调优时看这两段时间，而不是总时间。

### 一次超预算的停止

max_codes 用尽、max_lists_num 到顶、或连续 max_empty_result_buckets 个桶没有新结果，都会提前停 —— 三个预算哪个先触发就按哪个停；ensure_topk_full 保证 max_codes 至少覆盖 k 个候选。

### 一次 sel_after_distance

把 ID 过滤推迟到距离计算之后（仅批式 SQ 扫描实现）—— 省掉逐条过滤的开销，但要求后面的结果集能容纳未过滤的候选。

### 一次 prefetch_lists

prefetch_lists(keys, n) 在扫之前把 nprobe 个桶的数据先取进内存 —— 对 mmap 后端尤其重要，少一次 page fault。

### 一次将其加入统计

search1 结束后把量化耗时与总耗时记进 stats —— 这两段时间是调优 IVF 的两个主要依据。

### 一次 nprobe 取 0

nprobe 为 0 意味着一个桶都不探，结果为空 —— 这不是错误，是合法的「什么都不搜」。

### 一次 quantizer 的训练

train 时对样本调 quantizer->train(n, x) 学到 nlist 个质心 —— 之后 add 才能给向量分配桶。

### 一次 ensure_topk_full

max_codes 设了之后可能扫到一半就停、结果不足 k 条 —— ensure_topk_full 让预算至少覆盖 k 个候选，避免返回不足。

### 一次 sel_after_distance 的代价

过滤推迟到距离之后，省掉逐条判断，但要求批式扫描的结果缓冲能放下未过滤的候选 —— 内存换时间。

### 一次 get_codes 的视图

get_codes(key) 返回桶内码的视图（ScopedCodes 包装），不是拷贝 —— 扫描器直接在这个视图上算距离。

### 一次 update_entry

update_entry(key, id, code) 替换桶里指定 id 的码 —— 用于倒排表的原地更新（离线索引重建之外的增量路径）。

### 一次 scan_codes

scanner->scan_codes(list_size, codes, ids, heaps, coarse_dis[i]) 是逐桶扫的最后一步 —— 桶码、桶 id、当前查询的堆、以及到质心的粗距离一起传进去。

### 一次 nprobe 变 16 的连锁

粗量化多找 15 个桶 → 多 15 个 ScopedCodes 视图 → 多 15 次 scan_codes —— 每一步的代价都跟着 nprobe 线性涨。

## 边界与常见误解

- 「nprobe 越大越准」：nprobe 超过 nlist 会被钳住；调到 nlist 就等于全扫，退化成暴力搜索。
- 「没训练就能 add」：nlist 个质心要先学出来，quantizer 未训练时 add 会失败。
- 「桶号可以越界」：search1 里 FAISS_THROW_IF_NOT(key < nlist) 兜底，越界直接抛异常而不是静默跳过。
- 「max_codes 与 max_lists_num 等价」：一个按码数算，一个按桶数算；FastScan 专用 max_lists_num，普通扫描用 max_codes。
- 「把过滤放前面更快」：sel_after_distance 恰恰把过滤推迟到距离之后 —— 只有在批式 SQ 扫描下支持。
- 「OnDisk 与内存实现行为一致」：OnDiskInvertedLists 走 mmap，get_codes 返回视图而非拷贝，预取与生命周期约束不同。
- 「量化时间与扫描时间是同一个东西」：add_search_times 分开记，整体慢的时候要分清是哪一段。

- 训练样本要给够：k-means 的输入少于 nlist 时训练会报错，或者质心重复导致桶极不均匀。
- nlist 太小等于没分区：nprobe 取 1 也扫掉大半数据；nlist 太大则每桶样本太少、训练不稳。

- own_fields 不是装饰：为真时析构会连带释放 quantizer，共享质心的场合要设成 false。
- 多线程：只读搜索可以在多线程并行调 search，但 add 与 search 不能同时进行 —— 倒排表没有细粒度锁。

- 内存估算：码数组是 N 乘 code_size 字节，加上每桶一个 vector 的开销 —— 桶数极大时，每个桶的元数据本身也不能忽略。
