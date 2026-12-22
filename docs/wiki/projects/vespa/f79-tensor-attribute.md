---
project: vespa
feature: tensor-attribute
title: TensorAttribute：张量引用、数据存储与可选近邻索引
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/tensor_attribute.h
    symbols: [TensorAttribute, _refVector, _tensorStore, _distance_function_factory, _index, _is_dense, _is_quantized, on_tensor_ref_change, consider_remove_from_index, acquire_entry_ref, setTensor]
  - path: searchlib/src/vespa/searchlib/tensor/tensor_attribute.cpp
    symbols: [TensorAttribute, setTensorRef, internal_set_tensor, consider_remove_from_index, clearDoc, onCommit, prepare_set_tensor, complete_set_tensor, tensor_cells_are_unchanged, addDoc]
  - path: searchlib/src/vespa/searchlib/tensor/tensor_attribute_flags.h
    symbols: [TensorAttributeFlags, use_nearest_neighbor_index_generation_manager]
  - path: searchlib/src/vespa/searchlib/tensor/nearest_neighbor_index.h
    symbols: [NearestNeighborIndex, add_document, prepare_add_document, complete_add_document, remove_document, make_saver, make_loader, make_generation_read_guard]
  - path: searchlib/src/vespa/searchlib/tensor/default_nearest_neighbor_index_factory.cpp
    symbols: [DefaultNearestNeighborIndexFactory, make, HnswIndexConfig]
  - path: searchlib/src/vespa/searchlib/tensor/distance_function_factory.cpp
    symbols: [make_distance_function_factory]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [HnswIndex, add_document, prepare_add_document, complete_add_document, remove_document, remove_node]
  - path: searchlib/src/vespa/searchlib/attribute/createsinglestd.cpp
    symbols: [AttributeFactory, createSingleStd]
---

# TensorAttribute：张量引用、数据存储与可选近邻索引

## 先讲个场景

一个商品推荐服务给每件商品存一个张量属性，同时用同一字段做向量相似度搜索。运营改了一条商品的描述，需要替换它的向量；删掉商品时，还要保证它不再以旧坐标占着图。另一方面，某个团队只想通过属性访问消费张量，做表达式计算而不启用近邻图，也不想为了读一个属性付出建图成本。两者在逻辑上访问同一个张量字段，底层需要保存的东西却不完全相同。

`TensorAttribute` 是这三种事情的公共层：按文档号的引用向量、张量数据存储、以及可能存在的 `_index`。它自己不知道具体如何编排图；近邻索引通过工厂得到，具体距离算法通过距离工厂得到。所以这张机制的阅读重点不是 HNSW 搜索算法，而是这三者怎样连接：什么时候只存值，什么时候建节点，什么时候删节点，又怎样让并非所有读取路径都必须理解一个具体存储类。

<figure class="wiki-viz" data-viz="vespa-tensor-layout" data-kind="struct-layout" data-title="TensorAttribute 的引用、数据与图三块分工"></figure>

## 一句话职责

`TensorAttribute` 按 `DocId` 把序列化 Tensors 接到存储引用上；在有索引配置时驱动近邻索引增删并公开距离工厂。近邻索引并不拥有文档所有权，它从张量属性读取向量，负责导航和候选搜索。

## 机制是什么

### 同一份字段的数据绑定与图构造是两条配置决定

构造器接收名称、属性配置、`TensorStore&` 与一个 `NearestNeighborIndexFactory`。引用向量按照配置的增长策略初始化，距离工厂由距离指标、张量单元类型及维度等参数构造。`_index` 初始为空，只有 `cfg.hnsw_index_params().has_value()` 时才调用索引工厂 `make`。因此没有近邻索引是正常配置，不是字段为空；也不能说只要张量属性的类型是稠密就一定配有 HNSW。

构造索引时传的是 `unquantized_tensor_type().dense_subspace_size()`，同时传 `!_is_dense` 作为索引工厂的 `multi_vector_index`，再传入当前张量类型的单元类型和量化参数，多种实际栏目必须逐件核对。

### 引用向量是文档号和数据片段之间的一次映射

`_refVector` 的类型是 `TypeStableVectorBase<AtomicEntryRef>`，每个元素对应文档号的一段引用。`_tensorStore` 则是存储引用指向的已有张量数据。二者由 `acquire_entry_ref` 串起，后者对引用元素取原子引用；直接去读 `_tensorStore` 前不知道有效的 `EntryRef`，仍不知道要取哪一段张量。

这里的 `AtomicEntryRef` 不是把向量本体内联在数组中的浮点缓冲区，也不是把整个张量装进对象里的智能指针。实际组件由 `DenseTensorAttribute` 等派生类型提供，基类并不知道具体存储是否为稠密；它用 `TensorStore` 的抽象处理存储、读出、保持及压缩回调，因此共同层能承接序列化的稀疏或者稠密值，而不会把页面布局写死为只有一种结构。

### 先更新属性，图要按变化后的世界维护

`setTensor` 先 `checkTensorType`，再调用 `internal_set_tensor`，之后才在 `_index` 存在时 `add_document`。内部写入不是单纯覆盖引用：`consider_remove_from_index` 先检查旧引用，必要时让旧图节点下架；`_tensorStore.store_tensor` 写新存储，`setTensorRef` 用放行语义存新引用并触发 `on_tensor_ref_change`，旧引用最后交给 `_tensorStore.holdTensor`。保持引用和回收分开，让旧查询与新写入不必都串行在同一张图的更新操作上。

这个顺序意味着图需要知道当前点曾经在那张图里，才应该删。`consider_remove_from_index` 的条件是索引存在且当前 `_refVector[docid]` 所指引用有效，不是只看字段有值或只调用一个“向量已改”通知。第一次插入时旧引用无效，这个提前移除选项不会把新点的引用误当旧节点；更新已有值则可以走移除旧节点路径。`clearDoc` 也先调用同一个 helper，然后在旧引用有效时才清引用并保持旧数据。

### 两阶段写入把准备与挂图分开

`prepare_set_tensor` 可以读当前世界，但通过索引的 `prepare_add_document` 取得的是供之后完成写入的 `PrepareResult`。它把新张量作为 `VectorBundle` 传入，附带 `GenerationGuard`；若新旧已存张量单元相同则返回空结果，不把相同点再拆掉重插。这是值单元层面的相等判断，稀疏张量标签改变但单元不变时，也不因此丢掉存储标签更新。

完成步骤则只由属性写线程负责：当没有有效准备结果，重新判断单元是否未变，未变且为稀疏值时仍写新的张量存储以保留标签，无需将点重新放进图；若不是这种情况，内部写入并视 `prepare_result` 是否有效而走 `complete_add_document` 或普通 `add_document`。这不是说所有图的插入都一定在别的线程预先计算好：默认构造的阈值小于一个较小的文档数时，底层会返回特殊准备结果并在完成阶段回退到普通添加，让最初文档能建立彼此间的连接。下面的路径图用一句话画了主要分叉，不会替代这一层实际阈值和回退规则。

<figure class="wiki-viz" data-viz="vespa-tensor-index-branch" data-kind="flow-chart" data-title="索引可选：先写值，非空时再接图更新"></figure>

## 数据结构长什么样

### 三类核心成员分开看

| 成员 | 所在层 | 理解要点 |
|---|---|---|
| `_refVector` | `TensorAttribute` 保护成员 | `TypeStableVectorBase<AtomicEntryRef>`，槽位是文档号；持引用可重定位，读取经 `acquire_elem_ref` |
| `_tensorStore` | 基类中为 `TensorStore&`，派生类提供实际对象 | 真正存放张量内容；抽象方法决定序列化或定长存储，基类不创建其内部布局 |
| `_index` | `unique_ptr<NearestNeighborIndex>` | 配置 HNSW 才建立；节点与导航状态属于索引，图不另存一份文档字段 |
| `_distance_function_factory` | `unique_ptr<DistanceFunctionFactory>` | 根据指标、单元类型、维度和量化配置得到；决定如何计算距离，不等于图 |

### 还有影响读取和生命周期的辅助状态

`_is_dense` 和 `_is_quantized` 从配置初始化，分别影响索引的多向量标志和量化读取处理。`_subspace_type` 与 `_comp` 描述张量子空间并比较单元；`_emptyTensor` 提供空张量的独立拷贝。`_compactGeneration` 记录存储压缩后的代际，`_memory_usage_empty`、`_memory_usage_at_save_start` 和 `_size_on_disk_factor` 归估算材料，不存储向量本身。

`_memory_usage_at_save_start` 是保存开始时记录的用量样本，不能拿出来当成稳定实测磁盘大小；`_size_on_disk_factor` 是原子双精度数，由保存过程中记录的数据约束到区间，估计方法再结合动态内存量和头部大小。它不能用来证明某个索引图层或某一字段永远固定为某种比例。

### 级联的状态只有一个公共入口

基类把引用向量、存储参考、距离函数工厂和可选图列在相邻的成员位置，但是行为由各自的类承当。引用向量在增长时重定位，通过代际 holder 保持旧条目；存储囊括主要张量内容；图在候选寻址时读取这些向量，并另外保存节点、链接和文档到节点的映射。

引用向量的元素可以为空。`acquire_entry_ref` 没有有效的图依赖，它只拿到该行原子值，再由具体存储决定返回空单元或实际内容。相应接口还提供按 `docid` 的 prefetch 入口，可以鼓励硬件预取行引用，但不等于完成向量读取或决定图搜索路径。所以“先引用再数据条目”的链是可定位关系，不是每次访问都走同一个打包后的检索对象。

| 操作焦点 | 主要入口 | 所改的对象 |
|---|---|---|
| 添加空行 | `addDoc` | 引用向量元素与属性文档数，不把空行视作图节点 |
| 写入或替换张量 | `setTensor`、`internal_set_tensor`、`setTensorRef` | 存储条目、引用槽，及配置过的图成员 |
| 清值或收缩尾部 | `clearDoc`、`clearDocs`、`onShrinkLidSpace` | 引用、保持列表、版本相关范围 |
| 提交与回收 | `onCommit`、`incGeneration`、`reclaim_memory` | 存储和图各自的代际与压缩资源 |

这些动作无论配置有无图，都须关注引用有效性；涉及资源回收时，还要区分数据活引用和图读取代际保护。`get_num_docs()` 返回属性行数而不是图活跃节点数，无法拿它替代图统计或证明两行共有一个向量。

### 文档号引用和底层条目引用不能换序

`DocId` 是这张向量属性中的行号，`EntryRef` 是存储里的条目引用。`setTensorRef` 先确认 `docId < _refVector.size()`，再按 slot 操作 `AtomicEntryRef`。`_tensorStore.get_tensor(ref)` 只拿到存储中的条目，不负责把其他数值当作文档号重新查一次图。`clearDoc` 在成功后返回 `1u`，引用本来就无效则返回零，从而把“已经清过一次”和“确实放掉了引用”区分开来。

## 怎么实现的

### 新增空槽与写值分开

`addDoc` 给引用向量 `push_back` 一个无效引用，再递增 `AttributeVector` 的文档数，并以递增前的计数作为 `DocId`。未提交 LID 上限随更新推进。若引用向量在 push 时从全状态增长，则执行 `incGeneration`；否则执行 `reclaim_unused_memory`。这是一种槽位生长操作，不把空值当作图节点；索引真正新增一条可检索向量还要在有效张量写入后由添加路径推进。

`clearDoc` 和批量 `clearDocs` 的操作也由不同入口承载。前者更新单点未提交 LID 上限，按旧引用有效与否决定是否回调善后；后者从 `lidLow` 遍历到 `lidLimit`，跳过无效引用，直接释放每个有效 slot 的引用并把旧值交给存储保持。两者都能发 `on_tensor_ref_change`，不过每点仍有自己的引用有效性判断。`clearDocs` 的布尔参数在实现中未使用，不能靠参数名假定它改变了回收策略。

### 更新张量不等于直接修改已存内存

`update_tensor` 是读旧值再应用 `TensorUpdate` 得到新值，有变化才调用 `setTensor`。当前实现先 `CHECK(!_is_quantized)`，因为对量化后的原始表示做高层偏置等更新会得到与预期全精度不同的计算。没有旧张量时取决于 `create_empty_if_non_existing`，而创建空张量作基础也不能绕过这项拒绝。没有新值时也不放空点进图，它不是无条件删除。

`getTensor` 先检查文档号小于 `getCommittedDocIdLimit()` 才读引用，没读到就查询存储对无效引用的结果。`prepare_set_tensor` 的 `tensor_cells_are_unchanged` 也检查这个上限，再比较 subspaces 与各单元的 `_comp.equals`。这里做兼容性检查和值比较，并不保证任意调用者都有资格在准备阶段直接把新值写入引用向量；真正修改仍要落到完成步骤或对应写入路径。

### 保旧引用与删索引不是同一件事

更新旧值后，`holdTensor(oldRef)` 不会立刻回收旧张量；`on_tensor_ref_change` 的注释要求它发生在引用换新之后、旧张量放上保持表之前，这样 hook 可以同时看到两个有效引用。基类实现为空，给其他具体张量属性的派生行为留出点。单凭指针已经写入新值不能推断旧张量马上释放，更不能断定所有版本会被合并到一块。

图上也是先移除或整理旧点，再添加新点。默认工厂建立的 `HnswIndex` 调用 `remove_document` 时按 `_id_mapping` 取出该文档的节点编号，逐个 `remove_node`，再释放编号。`remove_node` 会处理入口节点被删时的选择，删除邻居间的相关链接并进行 `mutual_reconnect`，最后移除节点。所以这里的失效来源是属性变值，不是只等着图遍历跳过旧点。代价也显而易见：更新可能包含邻居重连，不能只按“一次写入一条向量”估作单一 memcpy。

### 图与存储的代际回收各管一些资源

`onCommit` 增加属性代际；`before_inc_generation` 把该代际赋给引用向量持有列表和 `_tensorStore`。图的代际处理受 `TensorAttributeFlags::use_nearest_neighbor_index_generation_manager` 约束：当前常量为 true，图索引另持 generation manager，`incGeneration` 和图回收各自推进自己的 reclaim；旧值的公共分支仍可从属性取得 `oldest_used_gen` 并分配。读取图时可用 `make_generation_read_guard` 保护，不能只拿一个任意数字，就认为能代表所有并发读者仍在使用的最老代际。

记忆住的另一个顺序是：压缩搬迁与更新引用要协同。`onCommit` 在存储 `consider_compact` 成立时启动压缩，让上下文接收引用条目范围；压缩可以搬动引用并把新引用写回，存储层常把旧块放进保持列表。图索引另有自己的压缩条件，也可以决定强制刷新资源统计。图压缩、张量存储压缩和 `shrink_lid_space` 是不同触发线与限制，不能看见一次提交就断言一切立即回收。

### LID 收缩要清理有效尾区

`clearDocs` 清掉尾部引用之后，`onShrinkLidSpace` 以当前提交 LID 上限检查引用向量长度，缩为 `committedDocIdLimit`、设置 `setNumDocs`，有图则调用 `shrink_lid_space`。这里不靠每个槽一定都被单独清过才安全，先清引用、让旧数据按代际继续可读，再收缩行空间。图像其中的保留标记、代际回收与 LID 分配必须共同到位，不能把引用向量缩短理解成所有关于这些旧文档的内存都同步消失。

### 保存看得到三者，但公共层不猜具体编码

`onInitSave` 取属性读 guard，检查 `_index` 决定是否要求它创建保存器，并用已提交上限的引用向量快照以及 `_tensorStore` 创建 `TensorAttributeSaver`。图的 `make_saver` 和 `make_loader` 是可选接口成员；载入时有 `_index.get()` 才把相应加载者交给 `TensorAttributeLoader`。因此不存在索引对象时，保存、加载都能走无图分支，只是不能靠公共张量属性类虚构出一张可查近邻图。

`onLoad` 的完成回调、保存器持有读 guard 的期间，都涉及后续执行与生命周期。这些只是把需要一起保存或恢复的对象据实暴露，不能由头文件名字推出磁盘文件采用某种全精度、固定步长或自描述格式。稠密具体存储及其版本在后文专门分析。

### 节点规划与完成动作有前后条件

`prepare_add_document` 接口明确传入向量，因为这个时刻新张量尚不在属性引用上；准备结果应保留读 guard，避免准备出来的世界在完成时已找不到对应代际基础。底层在构造阶段区分准备结果类型，完成时若结果不是匹配本 `docid` 的 `PreparedAddDoc`，就用 `add_document`。这个回退尤其在文档少时发生，不是把准备返回空指针一律解释为“该点不需要入图”。

对没有启用索引的属性，`prepare_set_tensor` 返回空是常态；到完成阶段时只在 `_index` 存在时才走有图的区别分支。对启用索引但输入单元没变的点，才可能无节点变化而保留原结果。两类“空”的出现条件和后续动作不同，业务层不应把“没有进行删除和加节点”直接理解成“什么也没写过”。

<figure class="wiki-viz" data-viz="vespa-tensor-ref-change" data-kind="graph-relate" data-title="从值变化到图移除，引用更新与善后互有关联"></figure>

## 一次操作里数据怎么变

### 已有商品换一个向量

先以商品字段更新进入 `setTensor`，在类型检查通过后执行 `internal_set_tensor`。如果此前文档有有效引用且有 `_index`，旧图点被移除；`_id_mapping` 的旧节点释放，入口与邻居可能重连。随后 `_tensorStore.store_tensor` 为新值取得存储引用，不能理解为把文档槽的旧浮点数原地覆盖。

接着 `setTensorRef` 先写新引用；此处的写是释放序，之后触发 `on_tensor_ref_change(docid, old_ref, ref)`，两边暂时都能指到。旧 `oldRef` 若有效则 `holdTensor`，再通道调用索引的 `add_document`，从属性当前向量建立新节点。这条路径与两阶段的 `complete_set_tensor` 不同：后者可使用准备结果完成挂图，并在适当情况下免于普通重建。

因此，换值不是“先删后插入后什么也查不到”的单调时序，也不要求新图成员和某个外部读取者有同一个可见时刻。旧节点已移除、新节点构造完成与旧存储按代际回收，各有自身边界；不能把任何一行描述为全库查询瞬间切换。

### 清掉商品属性

`clearDoc` 在入口取到有效旧引用时，先让图知道该文档应从候选结构中撤下，再更新未提交 LID 上限，写空引用，通知两个引用已变并 `holdTensor` 旧引用。在原先没有引用的情况下，入口仍可能经过图 helper，但该 helper 因其为无效而不删；随后清零和早退返回零。这里图撤下依据是原引用，不是再做一次全存储扫描。

### 只读一个张量而不走图

`acquire_entry_ref` 取原子引用后交给具体 `TensorStore`。即使字段启用了图的维护，读值路径不必先向近邻索引查某个节点。候选查询需要图导航，图再通过其向量访问接口关联到属性向量；两路都能追溯到相同的文档数据，但不是每次读取都先“查图找值”。`nearest_neighbor_index()` 返回的是可选对象指针，索引不存在时为空，上层不能无条件拿来执行近邻查询。

## 关键取舍

### 可选索引让存储与导航分离

属性层的消费者不强制建图，配置了图才为写路径补上删除、准备和添加。代价是更新会呈现两条耦合路径：数据仍是权威的张量素材，图还需要可撤销的成员及自己的代际保持。最小配置只存张量，仍可能须做序列化、尾部对齐、空闲块回收和值更新，不能从“无索引”推出“无成本”。

### 读快路径不打包成通用张量对象

`extract_cells_ref` 等接口在基类未必有实现，`supports_get_tensor_ref`、`supports_get_serialized_tensor_ref` 在基类也使一些具体能力不可假定。具体属性自行提供 `TypedCells` 和合适的值视图。这给寻址和访问省掉统一对象重组的开销，但代价是调用者应知道实现的配置和读/提交约束。直接返回单元引用，不意味着这个基类存了每个向量的智能指针或一份独立 `Tensor` 对象。

### 保持和代际换时间换稳定

写入用新引用并使用放行序发布，旧引用经保持列表推迟回收；图也有自己的读者代际入口。这样做兼顾并发读写，放弃“清完即归还所有内存”的即时性。稳定数据引用和稳定图节点也非同一个原子操作；安全不只来自某个 setter，还依赖写线程约束、snapshot 和 read guard。对量化张量更新特别拒绝，也是为了避免算法看似正常却作用在错误数值表示上的隐患。

## 边界与常见误解

**索引不总是 HNSW，距离工厂本身也不是近邻图。** `_index` 类型是 `NearestNeighborIndex`，默认工厂在该位置选择单向量或多向量图实现。距离工厂来自 `make_distance_function_factory`，按度量、单元类型、维度及量化参数分派，量化后还可能返回不同的工厂；它没有自己维护邻接表。不要从成员名 `_distance_function_factory` 推导出距离函数就是图。

**`_refVector` 只是文档号到存储引用的层，不是全库向量字典。** 各 `DocId` 可指向不同数据条目，保持引用用于旧值连续读取。复制向量内容、保持旧引用、共享注释和压缩搬迁是不同机制，不能把条目的每个 old ref 都当独立热点记录或不可变副本。压缩搬迁时，底层引用可能更换。

**清掉引用不会抹平旧代际带来的可用性。** `clearDoc` 可以先清 row，保持旧条目；其他读者或代际仍需要读取。只有图节点移除后，新图不再从这里做普通近邻推荐，不等于旧张量存储立即可以复用。反过来没有图也照样存在引用重定位与回收要求。

**准备结果不是提交已经完成。** `prepare_set_tensor` 只安排可读世界里计算出的产物，完成要受写线程和属性写入顺序约束。最初添加文档会走普通插入回退，也不能由“没有准备结果”断定它不需要新增点。调用者若先修改了引用却一直没完成图，就会跨过这层本来要配合的边界。

## 源码落点

- [tensor_attribute.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/tensor_attribute.h>) 定义引用向量、存储参考、可选图与距离工厂，且明确 `on_tensor_ref_change` 的前后条件。
- [tensor_attribute.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/tensor_attribute.cpp>) 是置引用、写张量、撤图、两阶段准备、代际回收与缓存生命周期的中心。
- [nearest_neighbor_index.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/nearest_neighbor_index.h>) 定义图接受增删、保存与加载的互相关联的操作；[default_nearest_neighbor_index_factory.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/default_nearest_neighbor_index_factory.cpp>) 与 [hnsw_index.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp>) 给出默认构造与具体删除过程。
- [tensor_attribute_flags.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/tensor_attribute_flags.h>) 是独立的图代际策略标志，阅读回收步骤须同时核对；稠密派生层如何把引用解释为缓冲在下一部分展开。

## 参考

- [Vespa tensor 指南](https://docs.vespa.ai/en/tensor-user-guide.html) 与 [Vespa 近似最近邻指南](https://docs.vespa.ai/en/approximate-nn-hnsw.html)：区分逻辑张量与图的角色，具体对象及参数按上述源码核验。
- [距离工厂实现](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/distance_function_factory.cpp>) 与 [图接口](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/nearest_neighbor_index.h>)：适合对照阅读，勿将本页当成 ANN 搜索算法的完整说明。

## 与主核 / AI 的关系

一个向量数据库只用“每行一个 imutable float 数组”的比喻，容易省掉旧查询可读、删除入图和引用迁移三个责任。主核若要同时接管稠密 ANN 与标量张量，需要将向量数据的权威表示与索引导航分层，跟踪是哪层在保证读者仍可访问，再用统一提交去协调可见性；这里没有用公共类证明那么多一致性。对 AI 重排与推荐，更新模型或索引参数时也要区分字段变更、索引维护和距离行为，否则评估的排序变化来源可能并不是预想的模型效果。
