---
project: faiss
feature: gpu-migration-resources
title: GPU 索引迁移与资源管理：克隆搬运、GpuResources 显存池与流
page_type: feature
schema_version: 2
refs:
  - path: faiss/gpu/GpuCloner.h
    symbols: [ToCPUCloner, ToGpuCloner, ToGpuClonerMultiple, index_cpu_to_gpu, index_gpu_to_cpu, index_cpu_to_gpu_multiple]
  - path: faiss/gpu/GpuCloner.cpp
    symbols: [clone_Index, index_cpu_to_gpu, index_gpu_to_cpu, copy_ivf_shard, clone_Index_to_shards]
  - path: faiss/gpu/GpuResources.h
    symbols: [GpuResources, AllocType, MemorySpace, AllocInfo, AllocRequest, GpuMemoryReservation, initializeForDevice]
  - path: faiss/gpu/StandardGpuResources.h
    symbols: [StandardGpuResources, StandardGpuResourcesImpl, setTempMemory, noTempMemory]
  - path: faiss/gpu/StandardGpuResources.cpp
    symbols: [initializeForDevice, getDefaultTempMemForGPU, allocMemory, deallocMemory, kNumStreams]
  - path: faiss/gpu/GpuIndex.cu
    symbols: [GpuIndex, copyFrom, copyTo, searchImpl_ex_, addPaged_ex_]
---

# GPU 索引迁移与资源管理：克隆搬运、GpuResources 显存池与流

## 先讲个场景

你在 CPU 上花十分钟训好一个 `IndexIVFPQ`，一亿条向量、`ntotal` 满，`is_trained = true`。现在想用 GPU 搜索加速，最省事的做法不是重新训一遍，而是写 `gpu_index = index_cpu_to_gpu(&resources, 0, cpu_index)`，把现成索引「搬」到显存里。这条调用会返回一个 `GpuIndex*`——它在显存里重建了码本、倒排表和预计算表，然后你用完全相同的 `search` 接口查它。反向也有 `index_gpu_to_cpu` 把 GPU 索引搬回主机内存。

但第一次这么做的人常有两个错觉。第一，以为 GPU 搜索天然比 CPU 快，结果小库上反而更慢——因为数据得先经 PCIe 总线搬进显存，查询向量要传下去、结果要传回来，这套固定开销在小库上盖过了 GPU 的算力优势。第二，以为 `GpuResources` 只是个「设备号包装」，其实它统一管着显存池（Temporary/Device/Unified 三种空间）、默认流、异步拷贝流、备用流和 cuBLAS 句柄，并且会在析构时强制检查「所有分配都已归还」，否则断言失败。

这一页按源码把三件事讲透：CPU↔GPU 的克隆迁移具体搬了什么、数据跨越主机与设备的搬运层级与固定成本、以及 `GpuResources`（以 `StandardGpuResourcesImpl` 为实现）如何建池建流、分配与归还显存。最后用一个「库规模—加速比」的拐点解释为什么「库够大才值得上 GPU」。

## 一句话职责

`index_cpu_to_gpu` / `index_gpu_to_cpu` 经由一组 `Cloner` 子类把 CPU 索引与 GPU 索引互相转换：克隆器用 `dynamic_cast` 识别索引类型、在目标侧构造对应索引、再调 `copyFrom` / `copyTo` 搬数据；`GpuResources` 是 GPU 侧资源提供者，统一持有显存分配器、CUDA 流与 cuBLAS 句柄；`StandardGpuResourcesImpl::initializeForDevice` 在首次使用时建好临时显存池、pinned 内存、默认流、异步拷贝流、备用流与 BLAS 句柄，析构时逐一销毁并断言分配已清空。

## 机制是什么

### 迁移是「另建一个索引再搬数据」，不是原地改类型

CPU 索引和 GPU 索引是两个不同的类族：`IndexIVFFlat` 与 `GpuIndexIVFFlat`、`IndexPQ` 与 `GpuIndexIVFPQ` 等。`index_cpu_to_gpu(provider, device, index, options)` 的实现很短——构造一个 `ToGpuCloner`，再 `return cl.clone_Index(index)`。真正的迁移在 `ToGpuCloner::clone_Index` 里：一串 `dynamic_cast` 判断源索引类型，逐个构造对应的 GPU 索引。

比如 `IndexFlat` → `new GpuIndexFlat(provider, ifl, config)`；`IndexIVFFlat` → 先 `new GpuIndexIVFFlat(provider, d, nlist, metric_type, config)`，需要时 `reserveMemory(reserveVecs)`，再 `res->copyFrom(ifl)`；`IndexIVFPQ` → `new GpuIndexIVFPQ(provider, ipq, config)`。反向的 `ToCPUCloner::clone_Index` 对称：`GpuIndexFlat` → `new IndexFlat()` 再 `ifl->copyTo(res)`，`GpuIndexIVFFlat` → `new IndexIVFFlat()` 再 `copyTo`。

这里有一个关键边界：`GpuIndex::copyFrom` 的基类实现只搬五个标量字段——`d`、`metric_type`、`metric_arg`、`ntotal`、`is_trained`。真正的向量数据、倒排表、码本由各子类在自己的 `copyFrom` 覆盖里搬。所以「迁移」不是一个原子动作，而是「构造目标索引 → 搬元数据 → 搬结构数据」的分层协作。

### 一条单列不支持的索引会直接拒绝

`ToGpuCloner::clone_Index` 末尾的 `else` 分支抛 `This index type is not implemented on GPU.`。这不是所有索引都能搬——只有 `IndexFlat`、几种 SQ/IVF/PQ、以及编译开启 cuVS 时的 `IndexHNSWCagra` 等有对应 GPU 实现。写迁移代码前要先确认索引类型在支持清单里，否则会在运行时抛异常而不是静默降级。

### `GpuResources` 是「资源提供者」而非资源本身

`GpuResources` 是抽象类，定义了一组纯虚方法：`initializeForDevice`、`getBlasHandle`、`getDefaultStream`、`setDefaultStream`、`getAlternateStreams`、`allocMemory`、`deallocMemory`、`getTempMemoryAvailable`、`getPinnedMemory`、`getAsyncCopyStream`、`supportsBFloat16`。`GpuResourcesProvider` 只提供一个 `getResources()` 返回 `shared_ptr<GpuResources>`，这层间接是为了避免把 `shared_ptr` 直接暴露给 Python 绑定。

真正干活的默认实现是 `StandardGpuResourcesImpl`（通过 `StandardGpuResources` 包装）。它在每个 GPU 设备上维护几张以 device id 为键的表：`defaultStreams_`、`alternateStreams_`、`asyncCopyStreams_`、`blasHandles_`、`allocs_`、`tempMemory_`。这些表决定了「一个设备一套资源」，并且都是懒初始化——第一次用到该设备时才建。

### 显存分为三种空间与若干分配类型

`MemorySpace` 有三档：`Temporary`（临时设备内存，保证在一次顶层索引调用结束时可复用）、`Device`（`cudaMalloc`/`cudaFree` 的常规设备内存）、`Unified`（`cudaMallocManaged` 的统一内存）。`AllocType` 更细：`FlatData`（GpuIndexFlat 的原始向量矩阵）、`IVFLists`（每个倒排表的存储）、`Quantizer`（PQ/SQ 码本）、`QuantizerPrecomputedCodes`（IVFPQ 的预计算表，常达数百 MiB 到 1 GiB）、`TemporaryMemoryBuffer`（StandardGpuResources 预分配的临时栈区）、`TemporaryMemoryOverflow`（栈区不够时回退到 `cudaMalloc` 的溢出分配）。

`AllocInfo` 把类型、设备号、内存空间、流打包成一条分配的描述；`AllocRequest` 再加一个 `size`。`AllocInfo::stream` 字段很讲究：它记录「这块内存在哪条流上排序」——如果缓存命中一块上次在流 3 上用的内存、这次请求来自流 4，内存管理器会用事件或流同步让流 4 等流 3 的 GPU 工作完成，保证返回的内存无数据竞争。这是为什么显存分配必须由 `GpuResources` 集中管理，而不是各处直接 `cudaMalloc`。

<figure class="wiki-viz" data-viz="faiss-gpu-migration-arch-layers" data-kind="arch-layers" data-title="CPU 索引到 GPU 索引的迁移分层：克隆器造目标、copyFrom 搬数据、GpuIndex 只在显存里搜"></figure>

## 数据结构长什么样

### 三个克隆器各管一个方向

| 克隆器 | 方向 | 关键成员 / 方法 |
|---|---|---|
| `ToCPUCloner` | GPU → CPU | `merge_index`、`clone_Index` |
| `ToGpuCloner` | CPU → 单 GPU | `provider`、`device`、`clone_Index`；继承 `GpuClonerOptions` |
| `ToGpuClonerMultiple` | CPU → 多 GPU | `sub_cloners`、`copy_ivf_shard`、`clone_Index_to_shards` |

`ToGpuClonerMultiple` 持有 `std::vector<ToGpuCloner> sub_cloners`，每个对应一个设备和一份资源；它的 `clone_Index_to_shards` 会把一个 CPU 索引切成多片、每片交给一个 `ToGpuCloner`。构造函数先断言 `provider.size() == devices.size()`，再为每个设备 emplace 一个子克隆器。

`GpuClonerOptions` 承载迁移选项：`useFloat16`、`usePrecomputed`、`reserveVecs`、`indicesOptions`、`allowCpuCoarseQuantizer`、`useFloat16CoarseQuantizer`、`deterministic_tie_break` 等。这些选项在 `clone_Index` 里被翻译成目标 GPU 索引的 config 字段——比如 `useFloat16` 对 `IndexFlat` 变成 `GpuIndexFlatConfig::useFloat16`，对 `IndexIVFPQ` 变成 `GpuIndexIVFPQConfig::useFloat16LookupTables`。多 GPU 版本另有 `GpuMultipleClonerOptions`，控制是分片还是复制。

### `GpuResources` 的关键方法分组

| 分组 | 方法 | 作用 |
|---|---|---|
| 初始化 | `initializeForDevice` | 首次用到某设备时建池建流 |
| 流 | `getDefaultStream`、`setDefaultStream`、`getAlternateStreams`、`getAsyncCopyStream` | 默认流、用户覆盖、备用流、异步拷贝流 |
| 内存 | `allocMemory`、`deallocMemory`、`getTempMemoryAvailable`、`getPinnedMemory` | 分配/归还、查询临时余量、拿到 pinned 缓冲 |
| 计算 | `getBlasHandle`、`supportsBFloat16` | cuBLAS 句柄与能力查询 |
| RAII | `allocMemoryHandle` | 返回 `GpuMemoryReservation`，析构自动归还 |

`GpuMemoryReservation` 是一个 RAII 对象：构造时记下 `res`、`device`、`stream`、`data`、`size`，`release()` 或析构时调 `deallocMemory`。这让临时分配不需要手写成对 `allocMemory`/`deallocMemory`——用栈对象的作用域管理生命周期。

### `StandardGpuResourcesImpl` 的常量与表

`kNumStreams = 2`（每设备的备用流数）、`kDefaultPinnedMemoryAllocation = 256 MiB`（异步 CPU↔GPU 拷贝的 pinned 内存）、`k4GiBTempMem = 512 MiB`、`k8GiBTempMem = 1 GiB`、`kMaxTempMem = 1536 MiB`。`getDefaultTempMemForGPU(device, tempMemSize_)` 按设备显存大小把请求的临时内存量调整到合适值——小卡给 512 MiB，大卡最多 1.5 GiB。

构造时 `tempMemSize_(getDefaultTempMemForGPU(-1, max))` 先用「设备号 -1 + 请求量取最大」算出默认规模，`pinnedMemSize_(kDefaultPinnedMemoryAllocation)`、`allocLogging_(false)`。注意这不是立刻分配——真正的分配发生在 `initializeForDevice`。

### `AllocInfo::stream` 的三流同步语义

`AllocInfo::stream` 不是随意的一个 CUDA 流，而是「这块内存下一次被谁用」的承诺。注释举的例子：一块缓存内存上次在流 3 上用完、这次请求来自流 4，内存管理器会用事件或流同步让流 4 等流 3 的 GPU 工作完成，保证返回的内存无数据竞争。这意味着显存池不是无脑复用——每次命中都要根据流的先后关系插入同步点。三种内存空间对流的处理也不同：`Temporary` 保证在一次顶层索引调用退出、使用它的流都完成后即可复用，`Device` 与 `Unified` 则跟随显式的 `deallocMemory`。把流信息塞进分配描述，是「缓存复用」与「正确性」能同时成立的关键。

### `GpuIndexConfig` 的关键开关

`GpuIndex` 构造函数收的 `GpuIndexConfig` 里，`device` 决定落在哪张卡，`memorySpace` 选 `Device` 还是 `Unified`（后者要求设备支持 CUDA 8 全统一内存、CC 6.0+），`use_cuvs` 决定是否走 NVIDIA cuVS 路径。构造时 `config_.device < getNumDevices()`、`dims > 0`、`memorySpace` 合法三道校验缺一不可——设备号越界、维度为零、不支持的统一内存都会当场抛错。`minPagedSize_ = kMinPageSize` 给后续分页搬运定下最小页大小，`setMinPagingSize` 可覆盖。

### 资源 getter 与换流同步

每个 getter 都先 `initializeForDevice(device)`（懒初始化），再从对应表里取：`getBlasHandle` → `blasHandles_[device]`，`getDefaultStream` → 优先 `userDefaultStreams_`（用户覆盖）否则 `defaultStreams_[device]`，`getAlternateStreams` → `alternateStreams_[device]`，`getAsyncCopyStream` → `asyncCopyStreams_[device]`。`getPinnedMemory` 是例外，不做初始化，直接返回 `(pinnedMemAlloc_, pinnedMemAllocSize_)`。

`setDefaultStream(device, stream)` 是一个容易被忽略的同步点：若设备已初始化且新流与旧流不同，它调 `streamWait({stream}, {prevStream})` 让**新流等旧流**——否则一系列新调用可能与旧流上的在途工作乱序。cuVS 分支还会用 `raft::resource::set_cuda_stream` 更新 raft 句柄的流。`revertDefaultStream` 做反向操作：删掉用户覆盖，让 `newStream` 等 `prevStream` 再恢复默认流。这套「换流必同步」的纪律，是 `AllocInfo::stream` 之外另一处保证跨流正确性的机制。

`GpuIndex(resources, dims, metric, metricArg, config)` 的构造函数做三件校验：设备号小于 `getNumDevices()`、`dims > 0`、`memorySpace` 是 `Device` 或（设备支持时的）`Unified`；然后存下 `resources_`、`config_`、`minPagedSize_`，设 `metric_arg`，最后 `resources_->initializeForDevice(config_.device)`。也就是说，创建一个 GPU 索引就会触发该设备的资源初始化——资源生命周期因此天然覆盖索引生命周期。

<figure class="wiki-viz" data-viz="faiss-gpu-migration-cache-hierarchy" data-kind="cache-hierarchy" data-title="主机内存到显存的搬运层级：pinned 缓冲、总线、显存池与结果回传"></figure>

## 怎么实现的

### 第一步：CPU → GPU 的入口只是一层薄包装

`index_cpu_to_gpu(provider, device, index, options)` 里，`options ? *options : GpuClonerOptions()` 决定用调用方选项还是默认选项，然后 `ToGpuCloner cl(provider, device, ...)`，`return cl.clone_Index(index)`。没有全局状态、没有缓存，每次调用都新建一个克隆器。反向的 `index_gpu_to_cpu` 同样只构造 `ToCPUCloner` 再 `clone_Index`。这层薄包装的好处是「迁移」这件事可以脱离索引类型单独测试；坏处是每次迁移都要重新走一遍 `dynamic_cast` 链。

### 第二步：`clone_Index` 用 `dynamic_cast` 链识别类型

`ToGpuCloner::clone_Index` 的链按顺序检查：`IndexFlat` → `GpuIndexFlat`；`IndexScalarQuantizer` 且 `sq.qtype == QT_fp16` → 特殊分支，构造空 `GpuIndexFlat` 后**分块**搬数据；`IndexIVFFlat` → `GpuIndexIVFFlat` 加 `copyFrom`；`IndexIVFScalarQuantizer` → 对应 GPU 类；`IndexIVFPQ` → `GpuIndexIVFPQ`；编译开启 cuVS 时还有 `IndexHNSWCagra` → `GpuIndexCagra`。都不匹配就抛「This index type is not implemented on GPU」。

`QT_fp16` 的特殊分支值得单独看：它不直接传指针，而是 `bs = 1024 * 1024` 分块，每块先用 `index->reconstruct_n(i0, i1-i0, buffer.data())` 把量化后的向量重建到主机缓冲 `std::vector<float>`，再 `gif->add(i1-i0, buffer.data())` 送进 GPU。循环结束用 `assert(gif->getNumVecs() == index->ntotal)` 校验条数。分块的意义是把峰值主机内存钉在 1M×d 个 float，而不是一次性重建整个索引——一亿条 128 维向量一次重建要 48 GiB 主机内存，分块后只要约 512 MiB。

### 第三步：`reserveMemory` 让空索引先占好显存

对 IVF 类索引，`clone_Index` 在 `reserveVecs > 0 && ifl->ntotal == 0` 时调 `res->reserveMemory(reserveVecs)`。这是给「先搬空的训练好索引、之后再往 GPU 上 add」的场景准备的：先在显存里按预期容量预留空间，避免后续逐条 add 时反复扩容。注意条件是 `ntotal == 0`——已经有数据的索引不能改预留量。

### 第四步：反向迁移与多 GPU 合并

`ToCPUCloner::clone_Index` 对 `IndexShards`/`IndexReplicas` 有一个特殊处理：注释写明「目标是把它合成单个组件」，即逆向 `ToGpuClonerMultiple` 的分片操作。`merge_index(dst, src, successive_ids)` 按目标类型分派：`IndexFlat` 用 `ifl->add(ifl2->ntotal, ifl2->get_xb())`，IVF 类用 `merge_from(*ifl2, successive_ids ? ifl->ntotal : 0)`，其他类型 `FAISS_ASSERT(false && "merging not implemented for this type of class")`。多 GPU 克隆时 `copy_ivf_shard` 把 IVF 索引的第 i 片拷贝到 `idx2`，`clone_Index_to_shards` 负责把整体拆成多片。

### 第五步：`initializeForDevice` 按固定顺序建资源

`StandardGpuResourcesImpl::initializeForDevice(device)` 的第一步是 `if (isInitialized(device)) return`——幂等。然后 `FAISS_ASSERT(device < getNumDevices())` 并 `DeviceScope scope(device)` 切到目标设备。

顺序是：① 若是第一个被初始化的设备（`defaultStreams_.empty()`）且 `pinnedMemSize_ > 0`，用 `cudaHostAlloc` 分配 pinned 内存（cuVS 编译分支走 `pmr_.allocate_sync`），失败抛带字节数与错误串的异常；② 缓存设备属性 `getDeviceProperties(device)`，断言计算能力 `major >= 3`、warpSize 为 32（ROCm 分支允许 64）；③ 建默认流与异步拷贝流，都带 `cudaStreamNonBlocking`；④ 循环 `kNumStreams` 次建备用流；⑤ `cublasCreate` 建句柄，CUDA 11+ 设 `CUBLAS_MATH_DISALLOW_REDUCED_PRECISION_REDUCTION` 避免 f16 舍入损失；⑥ 断言 `allocs_.count(device) == 0` 后建该设备的分配表；⑦ 断言 `tempMemory_.count(device) == 0` 后 `std::make_unique<StackDeviceMemory>(this, device, getDefaultTempMemForGPU(device, tempMemSize_))` 建临时显存池。

每一步都带断言或错误检查，说明这段代码把「设备状态一致」当成硬约束：流必须能建、cuBLAS 必须能建、分配表必须为空，否则直接失败而不是带病运行。

### 第六步：分配与归还都要带流信息

`allocMemory(const AllocRequest& req)` 先 `initializeForDevice(req.device)`（所以任何分配都隐式触发初始化），零尺寸请求直接返回 `nullptr`。然后 `adjReq.size = utils::roundUp(adjReq.size, 256)`——**按 256 字节向上取整**，与 `cudaMalloc` 的 256 字节对齐保证一致，目的是减少内存事务开销。注意 `GpuResources.h` 的 `allocMemory` 注释写的是「16 字节对齐」，但默认实现用的是 256，读源码时要以实现为准。

`allocLogging_` 打开时，`allocsToString` 会按 `AllocType` 汇总当前所有未归还的分配：数量与字节数，打印成 `Alloc type <name>: N allocations, M bytes`。`allocMemoryHandle(req)` 返回的 `GpuMemoryReservation` 把这套流程包成 RAII——这是推荐的临时内存用法。

`deallocMemory(device, p)` 是对称的归还路径：先断言设备已初始化、指针非空，再在 `allocs_[device]` 里 `find(p)` 并 `FAISS_ASSERT(it != a.end())`——**归还一个没登记过的指针会直接断言失败**，这是防止重复释放和野指针的关键检查。然后按 `req.space` 分派：`Temporary` 调 `tempMemory_[device]->deallocMemory(device, req.stream, req.size, p)` 把栈指针退回去；`Device`/`Unified` 走 `cudaFree`（cuVS 分支走 `req.mr->deallocate`），失败时 `FAISS_ASSERT_FMT` 带 `cudaGetErrorString` 报错。最后 `a.erase(it)` 把账本记录删掉。整个流程里「账本」与「实际显存」始终同步：分配时登记、归还时核对再删除，这正好支撑了析构期的「分配已清空」断言。

### 动态改池大小：`setTempMemory`

`noTempMemory()` 就是 `setTempMemory(0)`——把临时池关掉。`setTempMemory(size)` 只在 `tempMemSize_ != size` 时动作：先用 `getDefaultTempMemForGPU(-1, size)` 按通用规则调整，然后遍历**所有已经初始化的设备** `for (auto& p : tempMemory_)`，对每个 `p.second.reset()` 释放旧池、再 `make_unique<StackDeviceMemory>(...)` 建新池。注释明确说这一步「即使正在跑工作也安全」，因为隐含的 `cudaFree` 会强制同步所有 GPU 与 CPU。这是少见的「运行期可以改、且会隐式全局同步」的资源操作——调用方要知道改一次池大小会让所有设备上的在途工作停下来。

### `getDefaultTempMemForGPU` 的分档规则

这个函数按设备总显存 `totalGlobalMem` 分三档：≤4 GiB 时临时内存上限 `k4GiBTempMem = 512 MiB`；≤8 GiB 时上限 `k8GiBTempMem = 1 GiB`；更大时上限 `kMaxTempMem = 1.5 GiB`。请求量超过该档上限就被截到上限，否则用调用方请求的较小值。`device = -1`（构造函数里算默认值时用）取 `totalGlobalMem = max`，因此落在最后一档、默认请求会被 `1.5 GiB` 截住——但真正初始化具体设备时会再按该卡的实际显存重算一次。分档的意图是「小卡少留临时区、大卡也不无限占」，把临时栈池的显存占用钉在一个可预测的区间。

### 第七步：析构时强制检查「分配已清空」

`~StandardGpuResourcesImpl()` 先 `tempMemory_.clear()`（临时分配器自己是通过本资源分配的，要先清），然后遍历 `allocs_`：任何一个设备还有非空分配表就打印 `StandardGpuResources destroyed with allocations outstanding` 并置 `allocError = true`，最后 `FAISS_ASSERT_MSG(!allocError, "GPU memory allocations not properly cleaned up")`。之后才按表销毁流（`cudaStreamDestroy`）、备用流、异步拷贝流与 cuBLAS 句柄（`cublasDestroy`），最后释放 pinned 内存。

这个顺序很重要：**先断言再销毁**——如果有分配没归还就销毁流和句柄，那些内存会成为孤儿。把「归还」变成析构期的硬检查，等于把显存泄漏从「悄悄累积」变成「立刻断言失败」。

### 第八步：搜索路径里的搬运成本

`GpuIndex::searchImpl_ex_` 与 `addPaged_ex_` 揭示了数据在运行时怎么跨设备。`search_ex` 接收主机侧查询向量，若 `thread_over_batches` 或分页条件不满足就走 `searchNonPaged_ex_`：把整批查询拷到设备、在设备上算、再把结果拷回主机缓冲。若数据量超过阈值则走 `searchFromCpuPaged_ex_` 分页进行：每页先拷一页查询、搜、拷回一页结果，循环直到处理完。`addPaged_ex_` 同理——按 `minPagedSize_`（`kMinPageSize`）把入库向量分页搬运。

这解释了「固定成本」的构成：每次搜索至少两次跨总线拷贝（查询下去、结果上来），加上流同步与内核启动；分页模式还会把一次大拷贝拆成多次小拷贝。库越大，GPU 内的并行搜索省下的时间越多，这些固定成本占比越小；库小则相反。`setMinPagingSize` 让调用方调页大小，是在「单次搬运量」与「页次数」之间取舍。

### 第九步：为什么存在加速拐点

把 CPU 全扫描与 GPU 搜索的总时间写成两条曲线：CPU 侧约是 `N × d × c_cpu`（随库大小 N 线性增长）；GPU 侧是 `T_transfer + N × d × c_gpu`，其中 `T_transfer` 是把索引搬进显存与每次查询搬运的固定成本，`c_gpu << c_cpu`。两条线在某个 `N*` 处相交：`N* = T_transfer / (d × (c_cpu - c_gpu))`。N 小于 `N*` 时搬运成本占主导，GPU 更慢；大于 `N*` 后 GPU 的斜率优势积累，越来越快。这个模型是解释性推导，不是源码里的公式——源码只提供 `T_transfer` 的构成（pinned 缓冲、流同步、分页拷贝）与 GPU 侧的并行算力。

这个模型也解释了几个实践细节：预计算表（`QuantizerPrecomputedCodes`）能拿显存换查询时的距离查表速度，但本身可达数百 MiB，进一步推高 `T_transfer`；`allowCpuCoarseQuantizer` 让粗量化器留在 CPU、只把码表放 GPU，是在「少搬一点」与「多一次跨设备往返」之间取舍；`useFloat16` 把向量压缩一半，直接降低搬运字节数。

<figure class="wiki-viz" data-viz="faiss-gpu-migration-resource-steps" data-kind="step-machine" data-title="GpuResources 初始化推进：建 pinned 缓冲、建流、建 cuBLAS 句柄、建显存池" ></figure>

## 一次操作里数据怎么变

拿一个空的 `IndexIVFFlat`（`d=128`、`nlist=1024`、`ntotal=0`）走一次 CPU→GPU 迁移，只看四个量：CPU 侧 `ntotal`、GPU 索引的 `ntotal`、显存池已用字节、设备流数量。

| 步 | 动作 | CPU `ntotal` | GPU `ntotal` | 显存池 | 设备流 |
|---|---|---|---|---|---|
| 0 | CPU 索引训练完成 | 0 | — | 0 | 0 |
| 1 | `index_cpu_to_gpu(&res, 0, idx)` | 0 | 0 | 池已建，未用 | 默认 1 + 异步 1 + 备用 2 |
| 2 | `ToGpuCloner::clone_Index` 识别 `IndexIVFFlat` | 0 | 0 | 同上 | 同上 |
| 3 | `new GpuIndexIVFFlat(...)` | 0 | 0 | 分配码本与结构 | `GpuIndex` 构造触发 `initializeForDevice` |
| 4 | `reserveMemory(1000000)`（若设置） | 0 | 0 | 预留 IVF 列表空间 | 同上 |
| 5 | `res->copyFrom(ifl)` | 0 | 0→0 | 粗量化中心入显存 | 同上 |
| 6 | 返回 `GpuIndex*` | 0 | 0 | — | 4 条流 + 1 个 BLAS 句柄 |
| 7 | `gpu_idx->add(100000, x)` | 0 | 100000 | 向量分页搬入显存 | 异步拷贝流可能参与 |
| 8 | 程序结束，`res` 析构 | — | — | 必须已全部归还 | 全部 `cudaStreamDestroy` |

第 6 步的 `GpuIndex::copyFrom` 基类实现只搬五个标量；`copyFrom` 的覆盖者再搬结构数据。第 7 步的 10 万条向量不是一次拷完——`addPaged_ex_` 按 `minPagedSize_` 分页，每页一次主机→设备拷贝。第 8 步是最容易被忽略的：**如果 GPU 索引还持有资源、或者某次临时分配没有通过 RAII 归还，`~StandardGpuResourcesImpl` 会断言失败**，报「GPU memory allocations not properly cleaned up」。这是迁移代码里最常见的收尾 bug——不是搜索算错，而是程序退出时崩在资源析构。

### 空索引与满索引的两条路径

`if (reserveVecs > 0 && ifl->ntotal == 0) res->reserveMemory(reserveVecs)` 只给空索引预留。若 `ntotal > 0`（已有数据），走 `copyFrom` 直接搬，预留被跳过——因为预留需要知道最终规模，而已有数据的规模就是 `ntotal`。`QT_fp16` 的 SQ 分支更特殊：它不调 `copyFrom`，而是分块 `reconstruct_n` + `gif->add`，因为 FP16 SQ 存的是量化码，必须先重建回 float 才能送进 GPU flat 索引。

### 多 GPU 的资源配对

`ToGpuClonerMultiple(providers, devices, options)` 断言 `provider.size() == devices.size()`，然后每个设备一个 `ToGpuCloner`。`clone_Index_to_shards` 把 IVF 索引按列表切分，每片给一个设备。`GpuResourcesProvider` 层的存在让 Python 绑定可以传一个 provider 列表而不直接碰 `shared_ptr`——这是 C++ 接口为绑定层做的让步。

### 迁移完成后的资源归属陷阱

`index_cpu_to_gpu` 返回的 `GpuIndex*` 内部 `shared_ptr<GpuResources> resources_` 指向传入资源；调用方必须在 GPU 索引全部销毁后才能释放 `GpuResources`（或其 provider），否则析构顺序会反过来触发「资源已释放但索引还在用」的悬空引用。`GpuResourcesProviderFromInstance` 正是为「从已有 shared_ptr 造一个 provider」而生——它自己不拥有资源，只是转发 `getResources()`。所有权的正确顺序是：先销毁 GPU 索引、再销毁 provider、最后让资源对象的最后一个 `shared_ptr` 释放。

## 关键取舍

### 取舍一：搬数据而非重训

克隆迁移让「CPU 训、GPU 查」成为一条低成本路径：不用在 GPU 上重新跑 k-means 或 PQ 训练。代价是显存里多一份完整数据拷贝，且搬运本身要花时间。对训练昂贵、查询频繁的场景这笔账划算；对一次性查询则未必。

### 取舍二：显存池用栈式分配而非每次 `cudaMalloc`

`Temporary` 空间走 `StackDeviceMemory`，预分配一大块（512 MiB–1.5 GiB）后按栈指针分，速度快；不够时溢出到 `cudaMalloc` 并记为 `TemporaryMemoryOverflow`。用空间换分配速度，代价是峰值显存占用高，且溢出分配打破了「栈式」的性能承诺。

### 取舍三：集中式流与同步

所有分配都带 `stream` 标记，复用时自动同步流，避免数据竞争。把同步责任集中在 `GpuResources`，调用方就不用自己管事件与流序；代价是每次复用缓存内存都可能触发一次流同步，高并发下这是隐藏开销。

### 取舍四：pinned 内存加速拷贝但占主机内存

默认 256 MiB pinned 内存用于异步 CPU↔GPU 拷贝。pinned 内存不可换页，DMA 更快；代价是这部分主机内存被锁定，且分配失败会直接抛异常（不降级到普通内存）。

### 取舍五：支持白名单而非通用克隆

`dynamic_cast` 链只覆盖少数索引类型，不支持的直接抛错。这让每个支持的类型可以定制搬运方式（`QT_fp16` 分块重建、IVF 预留、CAGRA 只搬图），代价是新索引必须回来补分支，且用户不能搬任意自定义索引。

## 边界与常见误解

**误解一：以为 `index_cpu_to_gpu` 是原地改变索引类型。** 它 new 一个全新的 GPU 索引再搬数据，原 CPU 索引完全不变。两者是独立对象，各自管理自己的内存。

**误解二：以为所有 CPU 索引都能搬到 GPU。** `ToGpuCloner::clone_Index` 末尾对不支持类型抛 `This index type is not implemented on GPU.`，只有白名单里的类型有对应 GPU 实现。

**误解三：以为 `GpuResources` 只是设备号。** 它管显存池、三种内存空间的分配、默认/备用/异步拷贝流、cuBLAS 句柄与 pinned 内存，并在析构时强制检查分配归还。

**误解四：以为 `GpuIndex::copyFrom` 一次搬完所有数据。** 基类版只搬五个标量（d、metric_type、metric_arg、ntotal、is_trained）；向量、倒排表、码本由各子类覆盖搬。

**误解五：以为大库与小库的 GPU 加速比一样。** 搬运有固定成本，小库上 GPU 更慢；只有库规模超过拐点 `T_transfer / (d × (c_cpu - c_gpu))` 后 GPU 才反超。

**误解六：以为临时显存每次都 `cudaMalloc`。** `Temporary` 空间走预分配的栈式池，不够才溢出到 `cudaMalloc`；`Device` 与 `Unified` 才直接走 CUDA 分配。

**误解七：以为资源初始化是立刻完成的。** `GpuResources` 构造只设参数，真正的流、池、句柄在 `initializeForDevice` 首次调用时建；创建 GPU 索引会触发它。

**误解八：以为程序退出时 GPU 内存会自动清理。** `~StandardGpuResourcesImpl` 会断言所有分配已归还；未归还的临时分配（尤其没用 RAII 的）会让程序在析构时失败，而不是静默释放。

**误解九：以为 `useFloat16` 只是查询时省内存。** 它同时降低搬运字节数（查询向量与数据都变窄），对跨 PCIe 的固定成本有直接影响；但某些索引类型（如 QT_fp16 SQ 的分块重建路径）会因此走不同的搬运代码。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/gpu/GpuCloner.h` | `ToCPUCloner` / `ToGpuCloner` / `ToGpuClonerMultiple` | 三个方向的克隆器 |
| `faiss/gpu/GpuCloner.h` | `index_cpu_to_gpu` / `index_gpu_to_cpu` / `index_cpu_to_gpu_multiple` | 迁移入口 |
| `faiss/gpu/GpuCloner.cpp` | `clone_Index` | `dynamic_cast` 链识别类型并构造目标索引 |
| `faiss/gpu/GpuCloner.cpp` | `merge_index` / `copy_ivf_shard` / `clone_Index_to_shards` | 反向合并与多 GPU 分片 |
| `faiss/gpu/GpuResources.h` | `GpuResources` / `AllocType` / `MemorySpace` | 资源接口与显存分类 |
| `faiss/gpu/GpuResources.h` | `AllocInfo` / `AllocRequest` / `GpuMemoryReservation` | 带流的分配描述与 RAII |
| `faiss/gpu/StandardGpuResources.h` | `StandardGpuResourcesImpl` / `setTempMemory` / `noTempMemory` | 默认资源实现与临时内存配置 |
| `faiss/gpu/StandardGpuResources.cpp` | `initializeForDevice` | 建 pinned、流、BLAS 句柄与显存池 |
| `faiss/gpu/StandardGpuResources.cpp` | `allocMemory` / `deallocMemory` / `getDefaultTempMemForGPU` | 分配归还与池大小调整 |
| `faiss/gpu/GpuIndex.cu` | `GpuIndex` / `copyFrom` / `copyTo` | 构造时钉住资源与元数据搬运 |
| `faiss/gpu/GpuIndex.cu` | `searchImpl_ex_` / `addPaged_ex_` | 查询与入库的分页搬运 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`gpu/GpuCloner.cpp`、`gpu/GpuResources.h`、`gpu/StandardGpuResources.cpp` 的原始实现，本页所有符号的出处。
- [faiss wiki: Faiss on the GPU](https://github.com/facebookresearch/faiss/wiki/Faiss-on-the-GPU)：哪些索引支持 GPU、何时值得迁移的官方说明。
- [faiss 论文: Billion-scale similarity search with GPUs](https://arxiv.org/abs/1702.08734)：GPU 搜索的吞吐优势与跨设备搬运成本的实验数据。

## 与主核 / AI 的关系

主核的向量索引层也在做「异构资源切换」的设计，对照这一页有五条工程启示：

1. **迁移是「另建 + 搬运」，不是类型转换。** 给 agent 设计跨后端迁移时，把「构造目标对象、搬元数据、搬结构数据」拆成三步，比塞进一个 `switch` 里更可测、也更容易定位哪一步失败。

2. **资源生命周期要跟对象绑定，并在析构时硬检查。** `GpuResources` 析构时的「分配未清空断言」把泄漏从隐性变成显性。让 agent 写资源类时，配对的分配/归还最好包成 RAII，并在析构期验证不变式。

3. **集中管理同步比散在各处更可维护。** 显存分配带流标记、复用时自动同步，调用方不用懂 CUDA 事件。把「跨组件协调」集中到一个资源层，是降低 agent 生成代码出错率的有效手段。

4. **把固定成本摆到台面上。** GPU 不是无条件更快——`T_transfer` 决定了拐点。给 agent 做性能选型时，要求它同时估计固定成本与斜率，而不是看到「GPU」就默认加速。

5. **白名单 + 明确拒绝优于静默降级。** 不支持的索引类型直接抛错，让调用方立刻知道要换索引；默默回退到 CPU 会掩盖问题。给 agent 写适配器时，明确列出支持的输入类型并在其余情况报错，比猜调用方意图更安全。
