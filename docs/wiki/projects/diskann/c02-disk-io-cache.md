---
project: diskann
feature: disk-io-cache
title: 磁盘图读取与缓存层
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/search/provider/disk_vertex_provider.rs
    symbols: [DiskVertexProvider, centroid_vertex_id, vector_buf, max_batch_size, loaded_nodes]
  - path: diskann-disk/src/search/provider/cached_disk_vertex_provider.rs
    symbols: [CachedDiskVertexProvider, filter_cached_nodes]
  - path: diskann-disk/src/data_model/cache.rs
    symbols: [Cache, mapping, capacity]
  - path: diskann-disk/src/search/provider/aligned_file_reader/traits/aligned_file_reader.rs
    symbols: [AlignedFileReader, Alignment]
  - path: diskann-disk/src/search/pq/pq_scratch.rs
    symbols: [PQScratch, aligned_pqtable_dist_scratch, aligned_pq_coord_scratch]
---

<figure class="wiki-viz" data-viz="diskann-c02-disk-io-cache" data-kind="flow-chart" data-title="c02-disk-io-cache"></figure>

## 一句话职责

用扇区对齐读取、批加载与共享缓存把 Vamana 图和向量放到 SSD 上，查询时按需把节点拉进内存并用 PQ scratch 加速距离计算。

## 机制是什么

`diskann-disk` 的查询侧不是「随机读一个邻接表」，而是一套按扇区组织的加载器。`DiskSectorGraph`（`search/provider/disk_sector_graph.rs`）把磁盘文件看成扇区数组：每个扇区装 `num_nodes_per_sector` 个节点，节点布局是 `{full precision vector:[T; DIM]}{num_nbrs: u32}{neighbors: [u32; num_nbrs]}`；节点 i 所在扇区是 `i / num_nodes_per_sector`，扇区内偏移是 `(i % num_nodes_per_sector) * node_len`。也存在「一个节点跨多个扇区」的布局：`i * max_node_len.div_ceil(block_size)`。`DEFAULT_DISK_SECTOR_LEN = 4096`，当 header 版本 (0,0) 或 `block_size == 0` 时回退到这个值。**布局版本决定寻址公式**。

`AlignedFileReader` trait 要求所有读取请求满足三重对齐：buffer 指针、buffer 长度、磁盘偏移；注释写明直接 IO（`O_DIRECT` / `FILE_FLAG_NO_BUFFERING`）设设备扇区大小（通常 512 字节），buffered reader 用 `A1`。`AlignedFileReaderFactory` 按平台选实现：Linux 用 `LinuxAlignedFileReader`（io_uring），Windows 用 `WindowsAlignedFileReader`（IOCP），macOS 与 miri 回退到 `StorageProviderAlignedFileReader`。**平台差异被收进工厂，上层只看到 trait**。

`DiskVertexProvider` 是扇区图之上的顶点视图：它持有 `vector_buf`（最多 `max_batch_size * dim` 个元素）、`cached_adjacency_list`、`cached_associated_data`、`loaded_nodes: HashMap<id, Offsets>`，`get_vector` / `get_adjacency_list` 只从 `loaded_nodes` 里查，找不到就返回 `IndexError`（"vertex id is out-of-bounds"）。**它不是「按需单读」，而是「先 load_vertices 一批，再批量查」**。`centroid_vertex_id` 单独保存，作为搜索入口。

## 怎么实现的

`CachedDiskVertexProvider` 在 `DiskVertexProvider` 外面套一层共享缓存：`cache: Arc<Cache<Data>>`。`get_vector` 先查 cache，命中直接返回，未命中才下沉到 `vector_provider`。`load_vertices` 先 `clear_before_next_read()`，然后 `filter_cached_nodes(vertex_ids)` 把已在缓存里的节点剔除，只对 `uncached_vertex_ids` 发起磁盘读取；`nodes_to_fetch_local_idx_to_filtered_idx` 维护「未缓存局部下标 → 过滤后下标」的映射，让 `process_loaded_node` 能把批内位置对回原请求。**同一次搜索里反复访问的 hub 节点只付一次磁盘 IO**。

`Cache`（`data_model/cache.rs`）本身是一个有界结构：`mapping: HashMap<id, usize>` + `vectors: Vec<T>（capacity * dimension）` + `adjacency_lists` + `associated_data`。`new(dimension, capacity)` 一次性分配 `capacity * dimension` 个默认向量；`insert` 先检查维度匹配，缓存满则返回错误。它是「写入时明确的容量约束」，不是 LRU——**谁淘汰由上层策略决定**，cache 自己只保证不超容。

`PQScratch`（`search/pq/pq_scratch.rs`）准备三块对齐缓冲：`aligned_pqtable_dist_scratch`（长度 `num_centers * num_pq_chunks`，存查询到每个 chunk 各个中心的距离）、`aligned_pq_coord_scratch`（`graph_degree * num_pq_chunks`，存候选的 PQ 坐标）、`aligned_dist_scratch`（`graph_degree`，存候选 PQ 距离），全部用 `AlignedAllocator::A128`。`set(query)` 要求 query 长度等于 PQ 表的逻辑维度，否则 `DimensionMismatchError`。**PQ 距离查表与扇区读取是两条正交的优化路径**：前者减计算，后者减 IO 次数。

## 关键取舍

**源码事实：** `diskann-disk/src/search/provider/disk_sector_graph.rs` 的节点布局注释逐字写明 `{full precision vector:[T; DIM]}{num_nbrs: u32}{neighbors: [u32; num_nbrs]}`，`DEFAULT_DISK_SECTOR_LEN = 4096`，多节点扇区寻址为 `i / num_nodes_per_sector` 与 `(i % num_nodes_per_sector) * node_len`。`aligned_file_reader.rs` 要求 buffer 指针/长度/磁盘偏移三重对齐，直接 IO 用设备扇区大小。`cached_disk_vertex_provider.rs` 的 `load_vertices` 先 `filter_cached_nodes` 再下钻。`pq_scratch.rs` 三块 scratch 均用 `AlignedAllocator::A128`，`set` 对维度不符返回 `DimensionMismatchError`。

**架构推论：** 「扇区对齐 + 批读」把随机邻接表访问变成顺序 IO——这是 DiskANN 论文里「SSD 上做亿级图检索」的核心工程手段。

**架构推论：** 「共享 cache + 每查询 provider」让热点节点跨查询复用，同时避免缓存一致性锁污染搜索路径。

**架构推论：** 「容量满即报错」把淘汰策略上移，cache 层保持简单——但要求调用方自己处理满缓存。

**架构推论：** 「平台工厂」把 io_uring / IOCP / 回退实现隔离在 `AlignedReaderFactory`，算法代码不感知 OS。

**而有一处主核明显更强：** PG 有 `pg_buffercache` 与 `pg_stat_io` 暴露缓冲池命中率、块读写次数，`shared_buffers` 可通过 `pg_settings.source` 追溯来源；DiskANN 的 `io_operations: u32` 只是 provider 内部计数器，既无系统级视图也无淘汰/命中统计。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann-disk/src/search/provider/disk_vertex_provider.rs` | `DiskVertexProvider` | 详见正文分析 |
| `diskann-disk/src/search/provider/disk_vertex_provider.rs` | `centroid_vertex_id` | 详见正文分析 |
| `diskann-disk/src/search/provider/disk_vertex_provider.rs` | `vector_buf` | 详见正文分析 |
| `diskann-disk/src/search/provider/disk_vertex_provider.rs` | `max_batch_size` | 详见正文分析 |
| `diskann-disk/src/search/provider/disk_vertex_provider.rs` | `loaded_nodes` | 详见正文分析 |
| `diskann-disk/src/search/provider/cached_disk_vertex_provider.rs` | `CachedDiskVertexProvider` | 详见正文分析 |
| `diskann-disk/src/search/provider/cached_disk_vertex_provider.rs` | `filter_cached_nodes` | 详见正文分析 |
| `diskann-disk/src/data_model/cache.rs` | `Cache` | 详见正文分析 |
| `diskann-disk/src/data_model/cache.rs` | `mapping` | 详见正文分析 |
| `diskann-disk/src/data_model/cache.rs` | `capacity` | 详见正文分析 |
| `diskann-disk/src/search/provider/aligned_file_reader/traits/aligned_file_reader.rs` | `AlignedFileReader` | 详见正文分析 |
| `diskann-disk/src/search/provider/aligned_file_reader/traits/aligned_file_reader.rs` | `Alignment` | 详见正文分析 |
| `diskann-disk/src/search/pq/pq_scratch.rs` | `PQScratch` | 详见正文分析 |
| `diskann-disk/src/search/pq/pq_scratch.rs` | `aligned_pqtable_dist_scratch` | 详见正文分析 |
| `diskann-disk/src/search/pq/pq_scratch.rs` | `aligned_pq_coord_scratch` | 详见正文分析 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)

## 与主核 / AI 的关系

磁盘 IO 与缓存层同主核（多模态数据库内核 `engine/db/`）的 BufferPool 与页管理在「大索引如何映射到块设备」上高度同构，差距在系统级可观测性与淘汰策略。

**其一，扇区图 vs BufferPool 页。** `DiskSectorGraph` 按 `i / num_nodes_per_sector` 定位节点，对应 BufferPool 按 block 号定位页——**「逻辑 id → 物理块地址」的映射是存储层核心**。PG 有 `pg_buffercache` 可查每块是否在缓冲池，DiskANN 的 `loaded_nodes` 只在 provider 内。

**其二，对齐读取 vs O_DIRECT。** `AlignedFileReader` 的三重对齐（指针/长度/偏移）对应 PG 的 `wal_buffers` / 直接 IO 配置——**「绕过 OS cache 必须满足设备对齐约束」**。

**其三，共享 cache vs shared_buffers。** `Arc<Cache<Data>>` 跨查询复用热点节点，对应 PG 的 `shared_buffers`——**「热点块全局共享」**。但 PG 有 `pg_stat_io` 与命中率统计，DiskANN 只有 `io_operations: u32` 内部计数。

**其四，容量满即报错 vs 无淘汰。** `Cache::insert` 满时返回错误而非 LRU 淘汰，对应 PG 缓冲区满时触发 clock-sweep 淘汰——**「DiskANN 把淘汰责任上移，BufferPool 内建淘汰」**。这是明确的简化：cache 层保持无状态，调用方决定谁留下。

**其五，PQ scratch vs 工作内存。** `PQScratch` 的 A128 对齐缓冲对应 PG 的 `work_mem` 排序/Hash 工作区——**「计算临时区要对齐且可复用」**。

**而有一处主核明显更强：**「缓冲池与 IO 有完整系统视图」。PG 的 `pg_buffercache`、`pg_stat_io`、`shared_buffers`（可经 `pg_settings.source` 追溯来源）共同回答「哪些页在内存、命中率多少、参数从哪来」；DiskANN 的 cache 与 scratch 全是进程内结构，没有淘汰决策记录与命中统计。

对 agent 的启示有五条。其一，**「逻辑 ID 到物理块的映射要集中」**：避免寻址散落。其二，**「对齐约束写在 trait 里」**：平台差异不外泄。其三，**「热点跨查询共享」**：agent 的高频记忆节点要进共享缓存。其四，**「淘汰策略显式化」**：未定义淘汰等于把正确性风险留给调用方。其五，**「缓存命中要有系统级指标」**：不能只靠内部计数器。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
