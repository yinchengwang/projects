---
project: diskann
feature: disk-index-reader-per-query-handles
title: 磁盘索引读取器按查询新建：文件句柄随读取器归属，随 Drop 关闭
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/search/provider/aligned_file_reader/traits/aligned_reader_factory.rs
    symbols: [AlignedReaderFactory, AlignedReaderType, build]
  - path: diskann-disk/src/search/provider/aligned_file_reader/traits/aligned_file_reader.rs
    symbols: [AlignedFileReader, read, Alignment]
  - path: diskann-disk/src/search/provider/aligned_file_reader/factory/file.rs
    symbols: [AlignedFileReaderFactory, new, build]
  - path: diskann-disk/src/search/provider/aligned_file_reader/reader/windows.rs
    symbols: [WindowsAlignedFileReader, new, read, MAX_IO_CONCURRENCY]
  - path: diskann-disk/src/search/provider/aligned_file_reader/reader/linux.rs
    symbols: [LinuxAlignedFileReader, new, read, submit_aligned_read, MAX_IO_CONCURRENCY]
  - path: diskann-disk/src/search/provider/aligned_file_reader/platform/windows/file_handle.rs
    symbols: [FileHandle, new, Drop]
  - path: diskann-disk/src/search/provider/aligned_file_reader/platform/windows/ssd_io_context.rs
    symbols: [IOContext, new]
  - path: diskann-disk/src/search/provider/disk_vertex_provider_factory.rs
    symbols: [DiskVertexProviderFactory, create_vertex_provider, get_header, build_cache_via_bfs]
  - path: diskann-disk/src/search/provider/disk_sector_graph.rs
    symbols: [DiskSectorGraph, new, read_graph]
  - path: diskann-disk/src/search/provider/disk_provider.rs
    symbols: [DiskSearchScratch, pooled_for_query, DiskAccessor, new, DiskIndexSearcher]
  - path: diskann-disk/src/search/provider/cached_disk_vertex_provider.rs
    symbols: [CachedDiskVertexProvider, new, clear, io_operations]
---
# 磁盘索引读取器按查询新建：文件句柄随读取器归属，随 Drop 关闭

## 先讲个场景

某团队把 DiskANN 的 Rust 磁盘索引接入高并发检索服务，担心“每个查询打开一个文件句柄会把操作系统句柄耗尽”。合理的问题值得从源码核实，而不是凭经验回答。按并发量分三种情况：低并发时，同一时刻只有一个查询在使用读取器，打开的句柄数通常是一到几个；稳态并发时，每个查询若不能命中空闲 scratch 就新建读取器，句柄数随并发增长；进程重启或 searcher 重建期间，旧的仍随其所有者存活，新的又在创建。答案分两半：这套代码确实没有文件句柄池或读取器池——每次需要读取器时，`AlignedFileReaderFactory::build` 都是新建一个；但新建不等于每个查询都真的打开一个句柄：只有在需要落到“真实文件”路径时，`build` 才会调 `WindowsAlignedFileReader::new` 或 `LinuxAlignedFileReader::new`，由它们在构造函数里打开文件；句柄归读取器所有，`Drop` 时关闭。默认内存的 `DiskSearchScratch` 与共享工厂里的一个读取器、每次查询的 accessor 各管各的，读清楚谁能同时存在，才能算出并发下的句柄上限。

<figure class="wiki-viz" data-viz="diskann-f49-reader-lifecycle" data-kind="sequence-diagram" data-title="一次查询里读取器从工厂 build 出来、被借用读盘、随 scratch 释放的时序"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f49-reader-lifecycle.html" title="一次查询里读取器从工厂 build 出来、被借用读盘、随 scratch 释放的时序" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`AlignedReaderFactory` 负责按需创建 `AlignedFileReader`，每次 `build` 返回一个新的读取器对象，没有池化或复用协议。`WindowsAlignedFileReader` 与 `LinuxAlignedFileReader` 在 `new` 里打开文件、拿到句柄或文件描述符，并把它们放进自己的 `IOContext`；读取器随所属的供给器或临时对象存活，离开作用域时通过 `Drop` 释放句柄这层资源。本页讲的是这种**按对象归属的生命周期**，而不是一个可借还的池；池化的对象是查询 scratch，它在归还时保留读取器，从而间接复用已打开的句柄。

## 机制是什么

这三个角色的分工是：工厂（`DiskVertexProviderFactory`）持有 `AlignedFileReaderFactory`，它是一种“制造读取器”的描述，只保存文件路径；`create_vertex_provider` 在每次需要查询供给器时调用 `aligned_reader_factory.build()`，得到一个新的读取器；读取器又被传进 `CachedDiskVertexProvider::new` → `DiskVertexProvider::new` → `DiskSectorGraph::new`，最终成为 `DiskSectorGraph.sector_reader` 字段。`DiskSectorGraph::read_graph` 构造一批 `AlignedRead` 后调用 `sector_reader.read(&mut read_requests)`，平台读取器在这个方法里完成实际 I/O。顺序是“先有读取器，再产数据”，不经过中间队列。要强调的一点是：DiskANN 没有“把读取器借给查询，查询结束后还回来”的租借协议。每次 `build` 的返回是一个拥有所有权的读取器对象，谁把它放进自己的字段，谁就为它的存活期负责。一个读取器可以在其所属供给器的多次 `load_vertices`、`process_loaded_node` 调用之间反复使用，也可以随 scratch 一起在多个先后查询之间复用；但它不能同时服务于两个并发查询。

<figure class="wiki-viz" data-viz="diskann-f49-handles-state" data-kind="collection-state" data-title="并发查询时读取器与句柄集合的涨落：从 0 到 N，再随查询释放回 0（示意）"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f49-handles-state.html" title="并发查询时读取器与句柄集合的涨落：从 0 到 N，再随查询释放回 0（示意）" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`AlignedReaderFactory` 的 trait 只有两样东西：关联类型 `type AlignedReaderType: AlignedFileReader` 和 `fn build(&self) -> ANNResult<Self::AlignedReaderType>`。`AlignedFileReaderFactory` 的字段是 `pub file_path: String`，它不缓存读取器，只缓存路径。`build` 的返回类型在 Windows 上是 `WindowsAlignedFileReader`，Linux 上是 `LinuxAlignedFileReader`，macOS 和 miri 下退化为 `StorageProviderAlignedFileReader`。

`WindowsAlignedFileReader` 只有一个字段 `io_context: IOContext`。`IOContext` 有两个成员：`file_handle: FileHandle` 与 `io_completion_port: IOCompletionPort`。`FileHandle` 包着原生 `HANDLE`（Windows 句柄类型），它的 `new` 调 `CreateFileA`，传入 `GENERIC_READ`、`FILE_SHARE_READ`、`OPEN_EXISTING`，以及 `FILE_FLAG_NO_BUFFERING | FILE_FLAG_OVERLAPPED | FILE_FLAG_RANDOM_ACCESS | FILE_ATTRIBUTE_READONLY`。读取器的 `read` 用这个句柄发重叠 I/O，并通过完成端口等待完成。`io_completion_port` 同样由 Windows API 创建并随读取器析构，它是与句柄绑定的等待设施，不是共享对象。`FileHandle` 还实现了 `Default`，给出 `INVALID_HANDLE_VALUE`，使 `IOContext` 可以 `derive(Default)` 以便先占位再赋值；有效句柄只在 `new` 成功后存在。`LinuxAlignedFileReader` 的 `IOContext` 类型不同：它持有 `std::fs::File` 与 `io_uring::IoUring`；`new` 用 `O_DIRECT` 打开文件，把原始 fd 注册进环形队列（`register_files`），之后用 `Fixed(0)` 提交读请求。

句柄的所有权层层嵌套：`DiskAccessor` 拥有 `DiskSearchScratch`（经 `PoolOption` 包装），`DiskSearchScratch` 拥有 `vertex_provider`（类型是 `ProviderFactory::VertexProviderType`，生产环境为 `CachedDiskVertexProvider`），后者拥有 `DiskVertexProvider`，再到 `DiskSectorGraph` 的 `sector_reader`。释放 `sector_reader` 时会沿这条链向下释放句柄。`DiskSectorGraph` 结构体声明时特意把 `sector_reader` 放在 `sectors_data` 前面，并注释说明要保证读取器先于 `sectors_data` 被丢弃——读请求借用了 `sectors_data` 里的缓冲区，释放顺序不能反。

`DiskSectorGraph` 把一次读盘所需的全部状态都收在同一个结构体里：`sector_reader` 负责发请求，`sectors_data` 是用 `AlignedAllocator` 分配的一块对齐缓冲区，`cur_sector_idx` 记录已写入到哪个扇区位置，`num_nodes_per_sector`、`node_len`、`num_sectors_per_node` 与 `block_size` 决定偏移换算，`max_n_batch_sector_read` 限制一次能读多少扇区。构造函数按头里的布局信息计算后三项，并为缓冲区预分配；它不接触文件名，文件名只存在于外层的工厂路径中。读取器由 `new` 的实参传入并成为字段。

`FileHandle` 自身持有 `pub handle: HANDLE`，`IOContext` 持有 `file_handle` 与 `io_completion_port`；这些字段不是可选借出状态，没有 `in_use` 标志或空闲队列节点。`CachedDiskVertexProvider` 另外保存 `vertices_loaded_count: u32` 作为统计，它表示已载入的顶点数，不是打开的句柄数；`DiskVertexProvider` 的 `io_operations: u32` 与 `max_batch_size` 也只是读取器内部的计数与容量设置，和句柄生命周期无关。区分这些字段的归属，可以避免把“计数器随查询清零”误读成“句柄随查询归还”。

在数据结构的层次上，句柄位于最底层，只有平台读取器能直接持有它：Windows 下 `FileHandle` 里的 `HANDLE` 与 `IOContext` 里的 `IOCompletionPort` 都是读取器的私有字段；Linux 下 `IOContext` 里的 `std::fs::File` 与 `IoUring` 同理。往上一层，`DiskSectorGraph` 只声明一个泛型成员 `sector_reader: AlignedReaderType`，并不知道里面是句柄还是别的存储实现；再往上一层，`DiskVertexProvider`、`CachedDiskVertexProvider`、`DiskSearchScratch` 逐层按值包含，谁也不再单独引用句柄。`AlignedFileReaderFactory` 的字段 `file_path: String` 只是名字，不是句柄。这种逐层按值持有的结构决定了释放时机：只要外层对象还活着，它包含的读取器就不会释放，句柄就仍然开着；`clear` 方法只重置各层的缓冲区与计数，不替换读取器字段。

<figure class="wiki-viz" data-viz="diskann-f49-create-or-reuse" data-kind="flow-chart" data-title="需要一个读取器时走哪条路：工厂 build 新建，不存在借还分叉"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f49-create-or-reuse.html" title="需要一个读取器时走哪条路：工厂 build 新建，不存在借还分叉" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 前提：v0.63.0 里没有文件句柄池

清单把该项能力写成“复用索引文件句柄，避免每次查询都重新打开文件”，并暗示有一个可以取用与归还的池。在源码根对整个 Rust 工作区（排除 target）搜索 `FileHandlePool`、`handle_pool`、`ReaderPool`、`reader_pool`、`AlignedReaderPool` 均无结果；读取器相关代码中没有任何以池形式管理句柄、把句柄放回空闲集合的类型。`FileHandle` 是直接包住 `HANDLE` 的结构，没有从某个池签出、签回的接口；`WindowsAlignedFileReader::new` 与 `LinuxAlignedFileReader::new` 都直接打开文件。所以本页与清单纠偏：写的是“每个读取器自带句柄、按需新建、随对象释放”的机制。

代码里唯一有类似池形态的是 `ObjectPool<DiskSearchScratch<...>>`。它池化的是每次查询需要的 PQ 暂存、距离缓存与顶点访问器这一整个组合，换来的收益是避免重复分配与训练 PQ 查询表；其中被包着的读取器随之复用，但它不是池的查找键，也不单独起借还号。把它称为“读取器池”会让人误解为存在专门的句柄层级管理。

还有一点值得提前区分：源码注释里 `DiskSectorGraph` 把“读取器”放在缓冲区前，提醒释放顺序；`DiskAccessor::drop` 先清 `distance_cache`；`CachedDiskVertexProvider::clear` 调用内部 `clear` 只清缓冲。这些都是内存顺序与复用语义，不表示句柄在每次查询后关闭，也不表示它在查询之间共享。

### 工厂的 `build`：路径换读取器

`AlignedFileReaderFactory::build` 按目标平台调用对应平台的 `new`，把 `self.file_path` 传进去。生产工厂 `DiskVertexProviderFactory::from_disk_index_path` 构造的是 `AlignedFileReaderFactory::new(disk_index_path)`，此对象只记住路径。测试中存在 `VirtualAlignedReaderFactory`，它返回 `StorageProviderAlignedFileReader`，走 `StorageReadProvider` 的虚拟文件系统而不是系统文件；Miri 或 macOS 也回落到这一实现。这条分支的意义是：不是所有“读取器”都对应操作系统句柄，但生产默认的 Windows/Linux 路径会。

### `WindowsAlignedFileReader::new`：打开文件并挂完成端口

它先 `IOContext::new()`（默认值），再 `FileHandle::new(fname)?` 拿句柄，然后 `IOCompletionPort::new(&io_context.file_handle, None, 0, 0)?` 把句柄关联到完成端口。`FileHandle::new` 是 `unsafe` 的，因为它构造原名指针直接调用 Windows API；失败时用 `GetLastError` 映射成 `io::Error`，以 `?` 向上返回。构造失败时句柄并不遗留——`CreateFileA` 返回 `INVALID_HANDLE_VALUE` 的路径并不拥有有效句柄。`read` 每次调用都在 `read_requests` 上按 `MAX_IO_CONCURRENCY`（128）切批，每批先把最多 128 个重叠请求发出去（`ReadFile` 带 `OVERLAPPED`），再用 `get_queued_completion_status` 循环等到该批完成，未完成时短暂睡眠 5 微秒后重查。它是同步阻塞式 API，但一批内多请求并发在途。

### `LinuxAlignedFileReader::new`：`O_DIRECT` 与 `io_uring` 注册

它用 `OpenOptions::read(true).custom_flags(libc::O_DIRECT).open(fname)?` 打开文件，创建 `IoUring::new(MAX_IO_CONCURRENCY as u32)?`，再把文件 fd 注册进环形队列。`read` 与 Windows 类似地按 128 切批，每批对每个请求调 `submit_aligned_read`，它从 `AlignedRead` 取缓冲与偏移构造 `io_uring::opcode::Read`，文件参数用 `Fixed(0)`（已注册的那一个 fd），`submit_and_wait(batch_size)` 后遍历 completion queue 检查错误码。读取器整体在 `io_context` 里持有文件，只要 `LinuxAlignedFileReader` 活着，文件名句柄（fd）就有效。

### 工厂在哪些时点各开一个

`DiskVertexProviderFactory::get_header` 内部 `self.aligned_reader_factory.build()?` 临时创建一个读取器读头，读完即丢弃；`create_disk_vertex_provider`（BFS 预热用）也建一个；`create_vertex_provider` 为每个查询供给器建一个。因此一次带预热的 `from_disk_index_path` 加载、加上若 `load_with` 之后再 `get_header`，会在构造期间先后产生若干个读取器，它们多数是短命对象。`build_cache_via_bfs` 持有自己的临时供给器及其读取器，预取结束函数返回时释放，不留给查询复用。

### 查询阶段：scratch 池复用不改“每次查询新建”

`DiskAccessor::new` 调用 `DiskSearchScratch::pooled_for_query(strategy.scratch_pool, ...)`，它通过 `PoolOption::try_pooled` 取一个 `DiskSearchScratch`。这个池是 `ObjectPool<DiskSearchScratch<...>>`，由 `DiskIndexSearcher::new` 用 `ObjectPool::try_new(&scratch_pool_args, 0, None)` 构造。池里缓存的是 scratch 整体——`distance_cache`、`pq_scratch` 与 `vertex_provider`（含其读取器）。不命中池时 `try_create` 调 `vertex_factory.create_vertex_provider(DEFAULT_BEAM_WIDTH, graph_header)`，那里再 `aligned_reader_factory.build()` 一次。丢弃时 `DiskSearchScratch` 实现 `TryAsPooled`，归还前 `try_modify` 清空 `distance_cache` 与 `vertex_provider.clear()`。`CachedDiskVertexProvider::clear` 会调用内部 `DiskVertexProvider::clear`，只清其缓冲区与计数，不重建读取器、不关闭句柄。于是同一读取器可在该 scratch 的后续查询里复用，这是“对象池”层面的复用，留在若干 scratch 实例中，并非全局句柄池。

### `Drop` 与句柄关闭

`Windows` 的 `FileHandle` 实现 `Drop`：调用 `CloseHandle(self.handle)`，失败时取 `GetLastError` 并 `tracing::warn!` 记录，不 panic。`Linux` 的 `std::fs::File` 在离开作用域时关闭 fd，环形队列也随之析构。`DiskAccessor` 的 `Drop` 只做 `self.scratch.distance_cache.clear()`；此后 `scratch` 依次被 `Drop`，归还池或直接释放其 `vertex_provider`，最终触及读取器。逻辑上句柄由“最内层读取器”的析构关闭；链上任何中间层都没有单独调用关闭 API。

### 池的边界：ObjectPool 与 scratch 何时回池

`ObjectPool::try_new(&scratch_pool_args, 0, None)` 的第二个参数是容量期望，传 0 表示不预先建对象；池对象不是按查询数硬性限流，也不拒绝超出某个数量的对象，检索的是“池里目前有没有空闲的 scratch”。`PoolOption::try_pooled` 在有空闲时取出，没有时走 `try_create` 新建，所以理论上并发查询数可以超过池里已有的 scratch 数；源码没有可配置的 `max_connections`。归还时 `try_modify` 清空 `distance_cache` 与 `vertex_provider.clear()`，失败或无需保留时对象被丢弃，从而关闭其读取器。池里长期驻留的 scratch 会保留自己的读取器与句柄，直到 searcher 本身销毁；这些句柄不随查询结束归还，确实为打开开销节省了不少，但并非场外句柄池。

### 平台的差异：两套读机制，不保证所有目标都开句柄

Windows 分支使用重叠 I/O 加完成端口；Linux 分支使用 `io_uring` 注册文件；macOS 与 miri 分支回落到 `StorageProviderAlignedFileReader`，它从 `StorageReadProvider` 读取，不涉及 `HANDLE` 或 fd。测试用的 `VirtualAlignedReaderFactory` 同样走虚拟存储。可见“句柄占用”只对 Windows/Linux 生产路径成立，而在测试和不支持这些机制的平台里，读取器的创建可能完全不打开文件。

### 计数的粒度：io_operations 是顶点数而非句柄操作数

`DiskVertexProvider::load_vertices` 每被调用一次就 `io_operations += vertex_ids.len()`；它的 `io_operations()` 与 `vertices_loaded_count()` 返回同一个值。`CachedDiskVertexProvider::load_vertices` 对过滤后为空时会直接返回，计数在 `CachedDiskVertexProvider` 这一层不增加；而 `DiskAccessor::ensure_loaded` 用另一份 `IOTracker` 计数。这几处都不是句柄计数，源码也没有暴露“当前打开的句柄数”的计数器或统计。要评估并发下的句柄占用，需要依据下文的结构推算，而不是读某个统计字段。

## 一次操作里数据怎么变

简要走一次带预热的加载与随后查询的链条，观察句柄的打开与关闭时刻：

1. `from_disk_index_path(path, StaticCacheWithBfsNodes(n))` → 工厂 `new` → `setup_cache` 调 `get_header()`：`build()` 新建读取器 R1 读头，返回后 R1 丢弃，句柄关闭。
2. 同一缓存构造过程 `build_cache_via_bfs` 调 `create_disk_vertex_provider(...)`：新建读取器 R2，随临时 `DiskVertexProvider` 存在，被批量读盘使用。期间每次 `get_header` 又临时建读取器读头，读完即丢。
3. BFS 完成、缓存填好，临时供给器丢弃，R2 与其句柄关闭。此时常驻的只有缓存数据与工厂，工厂只保留路径。
4. `load_with` 之后（如果是 `DiskIndexSearcher` 路径）调用 `VertexProviderFactory::get_header`：临时建读取器读头后释放。
5. 第一次搜索：`DiskAccessor::new` → `pooled_for_query` → 池未命中 → `try_create` → `create_vertex_provider` → `build()` 新建读取器 R3，随 `DiskSearchScratch.vertex_provider` 存活。
6. 搜索结束后 `DiskAccessor` 丢弃，`scratch` 归还池；`try_modify` 调用 `vertex_provider.clear()`，不重建读取器。R3 保持打开，直到该 scratch 被清出池或 searcher 销毁，此时读取器析构并关闭句柄。
7. 第二个并发查询池未命中时，又建 R4；两个查询各自持有一个读取器，句柄数随之增加。

把 1 到 7 步的句柄轨迹并排看，会更直观。预热结束那一刻（步骤 3 之后），读取器 R1、R2 均已释放，系统里与这次加载相关的句柄数为零，只剩共享 `Cache` 的数据。之后每次 `get_header` 是“开—读—关”的短脉冲；第一次查询的 R3 一直活到它所属的 scratch 被销毁或该查询归还后再被他人使用。这意味着单纯看“加载完成后”的某一瞬间，会误以为没有句柄在存活；实际句柄的出现由查询驱动。高并发时句柄数按同时存活的 scratch 增长，且顺序查询的池命中可以把它压平。这是一个随负载与池状态变化的量，不能用某个常数替代。

对必须回答“一个服务进程最坏要多少句柄”的部署者，可靠的途径只有根据 `max_concurrent_queries` 与池的容量估算，并留出余量：每个正在执行的查询最多多一个读取器；同时池中空闲的 scratch 也可能各自持有一个读取器；预热与加载阶段是短时间额外的若干。源码没有给出“每索引固定一个连接、所有查询共享”的设计，因此并发请求是句柄数风险的来源，对它的控制应放在调度与并发上限上，而非依赖库自发限制。

再考虑有多个查询但彼此串行的情形：查询 A 结束后其 scratch 回池，查询 B 来临若池中已有空闲 scratch，`try_pooled` 命中，不调用 `build`，所以 R3 被继续使用，句柄数保持不变。可见句柄数取决于“未回池的 scratch 数”（包括正在使用和池中空闲的），而不是累计已服务查询数。同理，池的复用只对先来后到、不在同一时刻重叠的查询起作用；若并发量足够大，多个查询会各自创建 scratch 与读取器，句柄数上升。若某个查询在获取 scratch 时池中已有旧的，但 `try_modify` 失败或对象不便保留，也可能新建读取器。总之，句柄打开的频次由池命中率与并发度共同决定，不存在全局固定数量的句柄可供 N 个并发分用。

## 关键取舍

每次新建读取器是简单、无锁的设计：没有“借出/归还”的同步状态，没有池耗尽时的等待或拒绝策略，读取器的生命周期完全跟随其所属对象。代价是每次创建要构造 `IOCompletionPort`/`IoUring` 并注册文件，少查询或查询间距很长时会有可观的固定成本；同样，重启或重建 searcher 时这些成本会重新出现。同时并发查询数决定同时在手的句柄数，值不值得提供一个共享池，需要按实际吞吐与操作系统句柄上限评估。对象池复用 scratch 已经缓解一部分——同一 scratch 的连续查询能复用读取器与内部缓冲区，但并发数增大时仍会新建。公平地说，scratch 池把连续查询间的打开成本摊薄，并让 `distance_cache` 等缓冲被清零后重复使用；它不提供显式的读取器所有者接口或连接握手。诊断时要区分“池命中”与“句柄存在”：读取器可能早已打开，只是当前查询并未借到它（因为它在池中空闲），也可能当前查询创建了新的而池里仍有别的空闲对象。

## 边界与常见误解

- **没有“文件句柄池”。** 清单标题里的“与文件句柄池”在 v0.63.0 找不到对应实现。代码只有“工厂 `build` 新建 + 读取器 Drop 释放”；`ObjectPool` 池化的是 scratch，不是句柄。不要写成存在获取/归还接口。
- **句柄不是每次查询都新开。** 若 scratch 从池中命中，读取器沿用已有对象；不同查询对同一 scratch 的先后使用不重新打开文件。但并发高峰下每个活跃 scratch 各有一个读取器，句柄数会随并发 scratch 数上升。
- **“打开文件的开销被摊掉”需限定为池命中的对象。** 冷启动的第一次查询与池未命中时仍要支付打开、注册完成端口或环形队列的开销，以及之后的对象销毁。
- **读取器释放顺序敏感。** `sector_reader` 声明在 `sectors_data` 之前，读请求借用了 `sectors_data` 的缓冲；这与句柄关闭无直接关系，但若有人重排字段，析构顺序会变。
- **句柄数不等于 IO 上限。** `search_io_limit` 计的是送入加载的顶点个数（见第 48 页）；一个句柄可支撑多次读盘，多次读可能共享同一读取器。统计 `query_statistics.total_io_operations` 不能拿来当“同时打开了几个文件”。

## 源码落点

| 源码位置 | 符号 | 作用 |
|---|---|---|
| `diskann-disk/src/search/provider/aligned_file_reader/traits/aligned_reader_factory.rs` | `AlignedReaderFactory`、`build` | 工厂接口：只产新读取器 |
| `diskann-disk/src/search/provider/aligned_file_reader/factory/file.rs` | `AlignedFileReaderFactory::build`、`new` | 按平台建 Windows/Linux 读取器，或回落到存储读取器 |
| `diskann-disk/src/search/provider/aligned_file_reader/platform/windows/file_handle.rs` | `FileHandle::new`、`Drop` | `CreateFileA` 打开、`Drop` 里 `CloseHandle` |
| `diskann-disk/src/search/provider/aligned_file_reader/reader/linux.rs` | `LinuxAlignedFileReader::new`、`read` | `O_DIRECT` 打开、注册 `io_uring` fd、按批提交 |
| `diskann-disk/src/search/provider/disk_vertex_provider_factory.rs` | `create_vertex_provider`、`get_header` | 每次创建供给器或取头时调用 `build()` |
| `diskann-disk/src/search/provider/disk_provider.rs` | `DiskSearchScratch::pooled_for_query`、`DiskAccessor::new` | scratch 池取用与新建；持有供给器的读取器 |
| `diskann-disk/src/search/provider/cached_disk_vertex_provider.rs` | `clear`、`load_vertices` | 清理不清句柄；过滤后为空时不调底层 |

## 参考

- [Rust `Drop`](https://doc.rust-lang.org/std/ops/trait.Drop.html)：对象离开作用域时释放资源的语义。
- [Windows `CreateFileA`](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilea)：本页使用的打开参数与标志的原生说明。
- [Linux `open` 系统调用](https://man7.org/linux/man-pages/man2/open.2.html)：`O_DIRECT` 用于绕过页缓存的说明。

## 与主核 / AI 的关系

“没有池、只有按对象生命周期打开关闭”对运维同样有价值：并发上限并不是由库强制，而是由同时存活的 scratch 数决定。主核（`engine/db/`）若在向量检索中接入这层磁盘读取器，应在连接/查询池层面限制并发以免句柄用尽；AI 检索服务部署时也应把这个上限与文件描述符配额一起评估。若要真正引入池或句柄复用，应在 DiskANN 上游设计，而不是照清单假设其已存在。
