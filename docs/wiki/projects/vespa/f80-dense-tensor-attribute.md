---
project: vespa
feature: dense-tensor-attribute
title: DenseTensorAttribute：固定单元向量与分缓冲区存储
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/dense_tensor_attribute.h
    symbols: [DenseTensorAttribute, _denseTensorStore, extract_cells_ref, get_vector, get_vectors, prefetch_vector]
  - path: searchlib/src/vespa/searchlib/tensor/dense_tensor_attribute.cpp
    symbols: [DenseTensorAttribute, extract_cells_ref, get_vector, get_vectors, prefetch_vector]
  - path: searchlib/src/vespa/searchlib/tensor/dense_tensor_store.h
    symbols: [DenseTensorStore, RefType, DataStoreType, max_dense_tensor_buffer_size, TensorSizeCalc, BufferType, _concreteStore, _tensorSizeCalc, _bufferType, _type, _empty, getRawBuffer, allocRawBuffer, get_typed_cells, get_vectors, prefetch_vectors, getArraySize, get_max_buffer_entries]
  - path: searchlib/src/vespa/searchlib/tensor/dense_tensor_store.cpp
    symbols: [DenseTensorStore, TensorSizeCalc, BufferType, clean_hold, allocRawBuffer, holdTensor, move_on_compact, store_tensor, get_tensor, cap_max_entries]
  - path: searchlib/src/tests/tensor/dense_tensor_store/dense_tensor_store_test.cpp
    symbols: [DenseTensorStoreTest, require_that_we_can_store_1d_bound_tensor, require_that_correct_empty_tensor_is_returned_for_1d_bound_tensor, get_counts, require_that_array_size_is_calculated_correctly, require_that_max_entries_is_calculated_correctly]
  - path: vespalib/src/vespa/vespalib/datastore/entryref.h
    symbols: [EntryRefT, offset, bufferId, offsetSize]
  - path: eval/src/vespa/eval/eval/cell_type.h
    symbols: [CellTypeUtils, mem_size]
  - path: eval/src/vespa/eval/eval/cell_type.cpp
    symbols: [CellTypeUtils, mem_size]
  - path: vespalib/src/vespa/vespalib/datastore/datastore.h
    symbols: [DataStoreT]
  - path: vespalib/src/vespa/vespalib/datastore/datastorebase.h
    symbols: [getEntryArray]
  - path: searchlib/src/vespa/searchlib/tensor/tensor_store.h
    symbols: [TensorStore, consider_compact, reclaim_all_memory]
---

# DenseTensorAttribute：固定单元向量与分缓冲区存储

## 先讲个场景

一个检索服务为每个文档保存一维或二维的稠密向量。一个字段的维度、坐标类型在 schema 中固定，一次查询可能顺序取出大量文档的向量，计算距离，再决定要不要扩展候选。系统没有必要为了每个独立的浮点数组重新解释形状，也不适宜每次读向量都先找一份通用对象。条件适合时，可以把不同文档的内容排进相同步长的格子；让我们沿一条读路径看它：先确认有效条目，再经过缓冲区编号和偏移得到 CPU 地址，最后把相同形状的单元交给调用者。这条路说明了定长存储的快路径，也留下旧引用和压缩后的搬迁需要单独管理。

`DenseTensorAttribute` 和 `DenseTensorStore` 是这种选择的实现：属性对象选择稠密存储，为父类提供定长向量读出；存储对象按类型计算每格长度，切分多块缓冲区，用空闲格子和位置信息管理它们。这里说“共享”指的是拥有同一套 `ValueType` 描述和同一缓冲区布局，不是说所有文档写同一个格子，也不是所有字段共享全局邻居表。理解这些局部限制，比背 `DenseTensorStore` 这个名字更重要。

<figure class="wiki-viz" data-viz="vespa-dense-store-layout" data-kind="struct-layout" data-title="DenseTensorStore 的格宽、对齐与缓冲区分层"></figure>

## 一句话职责

`DenseTensorAttribute` 把文档级引用交给固定格宽的 `DenseTensorStore`，提供零拷贝单元视图、空值处理和预取；存储按张量维度及类型定下缓冲区类型，以条目引用读写内容、保持旧值并参与压缩回收。

## 机制是什么

### 稠密是类型限制，但并非每个张量属性都用同一子类

`DenseTensorAttribute` 继承 `TensorAttribute`，构造时把 `_denseTensorStore` 作为 `TensorStore` 参考传给父类，父类不拥有这个具体数组。存储构造器接收 `cfg.tensorType()`，属性用该类型读出格子及元素，并把张量提交、更新、图的挂接等公共操作继续交给父类。这个取舍把通用属性逻辑与高密度访问分开，不能让调用者只从基类名推断获得定长访问优化。

普通 `SINGLE` 张量字段在 `createSingleStd` 中也可能走标签倒排或 `SerializedFastValueAttribute`；选择 `DenseTensorAttribute` 的可见分支是 `tensorType().is_dense()`。维度有界是这种类型声明的形态，数组可放空的引用并能返回零值视图，但不会因此给每份不同长度都分配一份任意长度块。把“没有张量值”和“有一个全零定型张量”区分开来，是这层必须保留的语义；测试中的空引用全零视图不能证明缺少字段已被写入一个有效位置。

### 固定格宽由维度和元素类型共同决定

`TensorSizeCalc` 从 `ValueType` 的每个有界维度相乘得到 `_numCells`，记下 `_cell_type`。`bufSize()` 委托 `CellTypeUtils::mem_size`，最终把单元数乘以本机类型大小。同样是四维以上维度的声明，只改变实际元素为单字节还是多字节，就会改变每个文档需要多少字节；只改变外层的命名轴，在所有维度大小一致时不改变格子字节数。固定的是本存储实例的参数，不是任意字段都能混填同一偏移表。

初始化和读取时，`_type` 是完整的 `ValueType`。元素、维度和零值解释都是从这个描述而来。`_subspace_type` 与单值存储的 `_empty` 服务 `TypedCells`、`VectorBundle` 等返回。`getNumCells` 不因某条文档缺值而变化，因此代码可以用同一元素数读出固定片段，而不用每次把元组类型重新构造一遍。

### 偏移指向一个缓冲条目，而不是另一份文档表

`RefType` 是 `EntryRefT<20>`，`DataStoreType` 使用该引用类型。重构看位置时，条目引用可以拆为缓冲编号和该缓冲内的偏移；`_concreteStore` 通过当前格宽找到对应底层条目。这个位置信息不是内存地址的通用指针：回调压缩时同一条目可能搬去别的缓冲区并换引用，临时向量视图则指向内容的 CPU 可访问地址。两个事物都叫“引用”，但一个用于长期寻址，另一个用于本次读取。

每个 `DocId` 仍得先从父类的引用向量拿到条目引用。`get_vector` 对 `subspace == 0` 使用该引用，其他 subspaces 视作无效，返回空零值视图；`extract_cells_ref` 先要求文档号低于已提交上限。因此固定缓冲区也没有消除文档号与存储的间接层，只是把取得具体地址后的内容清楚地排成一块。

<figure class="wiki-viz" data-viz="vespa-dense-read-trace" data-kind="trace-path" data-title="从一个文档号走到器件的条目偏移"></figure>

## 数据结构长什么样

### 存储内部的成员一层层拆开

| 成员 | 类型与具体作用 | 不能混淆的部分 |
|---|---|---|
| `_concreteStore` | `DataStoreT<RefType>`，登记缓冲类型并管理其内存 | 是粗粒度的分块结构，不是按 docid 索引的单层 vector |
| `_tensorSizeCalc` | 单元数、元素类型、对齐后长度 | 对齐长度是条目步长，不是所有数据的有效字节数 |
| `_bufferType` | `BufferType`，以 `char` 为数组元素的固定长度条目类型 | 每格大小由独立算出的格宽给进去，不是默认一字节一个向量 |
| `_type` 与 `_subspace_type` | 保存该属性的张量描述及子空间类型 | 多个文档共享类型；这些成员不另存各文档单元 |
| `_empty` | `EmptySubspace`，由张量子空间类型构建 | 无有效引用时返回它提供的零值 TypedCells 视图，不分配新的有效格 |

`BufferType` 继承 `BufferType<char>`，持有可选内存分配器，长度由 `tensorSizeCalc.alignedSize()` 提供。类型注册后，`DenseTensorStore` 调用 `init_primary_buffers` 和 `enableFreeLists`。空闲列表为大小一致的条目服务；先释放位置再重用，可以少让数据区随着删除而一致线性增长。它是一个内存复用机制，与张量在父类保留旧条目所需的时间表不同。

### 常量表里的三项大小与一枚引用

`RefType` 给偏移留了 20 位，所以 `EntryRefT::offsetSize()` 是 1 兆个地址单位，`bufferId()` 使用剩余部分。条目中的偏移按格统计而不是按绝对字节号统计。源码的 `max_dense_tensor_buffer_size` 为 256 MiB；构造 `BufferType` 时以这个字节上限算最多能容纳多少格，再与引用能表达的最大条数取小值。不能把 20 位直接翻译成“最多 20 个缓冲”或“最多只能存 1 TiB”。

以源码背后的 20 位偏移和 32 位总位宽看作，外部缓冲编号容量按 `2^(32−20)` 推算。源码的注释用较小缓冲数说明扩展空间，这与实现中的位容量不是同一约定；代码仍在 `BufferType` 构造时根据可容纳的格数处理限制。256 MiB 也是单块上限，不是加入这个类后的单文档大小建议或整个属性容量上限。极端大的单格，还需同时看清至少一个条目能否装下、对齐和构造器的检查。

### 用精确读法看对齐结果

`_aligned_size` 取决于 `_numCells * 字节宽`，不是只用维度数量选对齐。源码常量把有效字节小于等于 8 的格按 8 对齐，小于等于 16 的按 16 对齐，其余按 32 对齐。例如单精度的一维 `x[1]` 有效长度是 4、缩放步长是 8；单字节 `x[9]` 有效长度 9、缩放步长是 16。实验表明确认名是 `getArraySize`，它返回 `_bufferType.getArraySize()`，也就是每格缩放后的步长。原始内容仍只有有效长度的字节，尾部由另一段清理逻辑处理，不能被当成额外坐标。

| 类型例子 | 有效格宽 B | 步长 A | 以 256 MiB 为上限时，单块格数（纯算术） |
|---|---:|---:|---:|
| `tensor(x[1])` | 4 | 8 | 33,554,432 |
| `tensor(x[3])` | 12 | 16 | 16,777,216 |
| `tensor(x[10],y[10])` | 400 | 416 | 645,277 |
| `tensor<int8>(x[9])` | 9 | 16 | 16,777,216 |
| `tensor<int8>(x[17])` | 17 | 32 | 8,388,608 |
| `tensor<int8>(x[65])` | 65 | 96 | 2,796,202 |

列出的单块数是对已经每格占 `A` 字节的缓冲取容量上界计算，并没有按引用总条数再取最小，也没有代入分配器和底层几何开销；不要直接用表作实际内存承诺。源码测试还检查了 `tensor(x[16777216])`、`x[33554428]`、`x[33554429]` 等边界，说明不能只用一个“每字段最多百万文档”来替代步长、上限和引用位宽的联合判断。

## 怎么实现的

### 初始化先于可分配，且空闲列表有合适前提

`DenseTensorStore` 构造顺序先建立 `_concreteStore`、算格宽、再让 `_bufferType` 持有这个格宽与分配器，随后注册类型、初始化初始缓冲、打开空闲列表。三者的构造关系不可反转，因为条目步长必须在分配前确定；类型资料也不能只在读到第一个张量时才临时登记。初始化时分配的初始缓冲并不等于所有候选 buffers 都会预先申请。底层随分配需要增长，具体增长策略不等于总是预分配满理论容量。

`DenseTensorAttribute` 的构造先让父类拿到对 `_denseTensorStore` 的引用，随后构造真正的存储，并调用 `setup_memory_usage_empty`。它在把有效张量填进去之前就建立空状态统计及用于大小估计的基线。作为公共方法看，`_emptyTensor` 与 `DenseTensorStore::_empty` 也并非两个通用 Tensor 副本：前者给父类某些空值路径，后者是定长单元访问在无有效引用时的零值投影；不能把它们合并成每文档持久存的一个 `Value`。

### 分配一格时清掉有效内容后的部位

`allocRawBuffer` 从带类型的空闲列表申请一个条目，取到 `Handle<char>`。拿到 `result.data` 后，依据有效格宽和对齐步长调用 `clearPadAreaAfterBuffer`，把 `bufSize()` 之后的对齐余量置零。这条清理只讲有效格后面的尾部，不是把整条有效内容清零，也不是在明确要求重建空张量时统一覆盖整个格子。

`store_tensor` 则检查输入类型与 `_type` 相等，单元数、单元类型各自相符，分配后把有效负载字节复制进获得的 raw buffer。这一步不是把原 Python、Java 或检索表达式语言对象一起放到格中，也不是将固定张量转换成压缩编码来节省空间。此具体存储的偏移访问基于规则数组；量化若由相关路径由配置开启，须追踪量化值何时形成以及父类怎样处理，不能拿“分配了 raw buffer”就断言量化与未量化形状在所有路径都永久相同。

### 读一条向量的成本是两级寻址加构造轻量视图

`DenseTensorStore::getRawBuffer` 通过 `RefType` 查哪些缓冲、到缓冲内哪个条目，再给出 `const void*`。`get_typed_cells` 遇到无效引用立即返回 `_empty.cells()`，不把空指针解释成一串真实零向量；有效时，它把数据地址、元素类型和单元数装进 `TypedCells`。`get_vectors` 也是同样先排除无效引用，给 `VectorBundle` 一个 subspace、同一缓存地址和子空间形状。但对全部调用链来说，这种取舍用一定的对齐空间，换取可以直接计算的位置，也让读取直接遵循存储类型所提供的数据约定。

`DenseTensorAttribute::get_vector` 取到引用和视图，但没有把向量逐元素复制到一个 `std::vector<float>`。这让这次读出便宜，同时把责任落到调用者：`TypedCells` 是低层视角，应关注它与当前缓冲区内容、代际保护和调用的生命周期。适时的 `prefetch_vector` 会再次取 entry，在 `DenseTensorStore::prefetch_vectors` 中按 64 字节间隔逐点发出预取提示；这是访问局部性的提示，不保证数据已经装入 cache，也不能证明多线程下条目已被任意调用者阅读完毕。

### `get_tensor` 返回视图，不是给每个值打一份独立快照

父类负责提交上限检查和无值情况，存储则对有效 `EntryRef` 用原始地址和类型构造 `DenseValueView`，再放到 `unique_ptr<Value>` 返回；无效引用返回空指针。该对象只是便于表达式层消费的轻量视图，底层仍是存储格上的内容。一个 viewer 的创建并不触发内存复制，提交、覆盖和压缩搬迁前必须追踪读者是否仍在使用旧视图；这里不凭 `unique_ptr` 字样认定背后有独立内存。

测试把正向写入、另存的 `TensorSpec` 与 `DenseValueView` 比较，验证类型和内容语义，同时检查 `get_typed_cells` 路径。另一组 `get_counts` 对有效引用报告一个 subspace、若干单元，对无效引用给零计数；空实际张量仍可能是有有效引用的全零定型值，所以不能只看计数决定是否释放一格的引用。

### 删除引用意味着还给分配器，但旧视图并非立刻失信

父类更换引用后把旧条目交给存储的 `holdTensor`，后者转发给带类型底层存储的 `hold_entry`。`BufferType::clean_hold` 不把旧条目直接返还给正分配的用户，而按待清理条目及其步长调用 `memset` 清零。因此一项旧格式的浮点内容不能永远留存并偷偷被下一位用户看到。什么时候把它放上保持列表，仍由父类结合值变化、提交与代际决定；分配器是否拿得回来，则可能受仍有旧读者和早先代际影响。

在复用发生前，`_concreteStore` 的空闲列表找一个确定格宽的位置，不是把不同长度的张量依次紧贴打包。这会带来对齐步长中不能承载有效坐标的空间，但避免了在每条向量里额外找变长偏移的复杂性。代价可从 `int8 x[17]` 的例子直接看见：17 字节实际值会占用 32 字节步长；原始值小了，不代表分配器扣除的容量只按 17 计。

### 压缩不是直接搬文件；是重定位格子的引用

`move_on_compact` 取旧格原始地址，分配新格，用 `getBufSize()` 字节复制有效内容并回传新条目引用。`update_stat` 根据底层内存用量与 compaction strategy 更新 `_compaction_spec`。真正启动压缩时，`start_compact_worst_buffers` 提供待搬动的缓冲与 `CompactionContext`；父类在条件满足时把它接到 `_refVector` 的元素范围，让压缩所换的新引用写回属性，再给旧值留相应回收边界。文档号与格内容仍可被访问，但不能把搬后引用误作重新分配或重算向量。

`TensorStore::consider_compact` 还要求底层没有 held buffers。也就是说，有旧代块待回收时，这里不会简单地把它们和新格叠放成一次无条件搬动；从统计看有必要，是要满足这套条件才启动。回收与压缩并非同义词：正常释放按代际回收旧条目，压缩则在合适时机将格子集中并重定位，两者都让资源开销与现行读写活动互相制约。

### 退出、释放和预估都有边界

派生类退出时先 `getGenerationHolder().reclaim_all()`，再 `_tensorStore.reclaim_all_memory()`。这是一条对象析构期的清理路线，不能拿它证明运行期间旧读者一释放某值，父类已调用删除就会立刻执行。运行期间删除则回到保持列表和之后的回收；文件载入及批量清行也走父类控制路径。

统计代码分别看引用向量和 `_tensorStore.update_stat`、旧代际保持字节以及有图时图的统计。类型、内存计量和磁盘估计不应互相代替。例如“每个张量同样大小”成了格式限制，也不表明统一的压缩结果、块重叠与外部缓存开销都消失；更不能用静态图片给出的占比当实际生产采样。

<figure class="wiki-viz" data-viz="vespa-dense-storage-scale" data-kind="space-scale" data-title="按存储分量对照一份定长向量和可选图"></figure>

## 一次操作里数据怎么变

1. **从文档槽找到条目。** 调 `DenseTensorAttribute::get_vector(docid, 0)`，先到父类的 `_refVector` 取 `AtomicEntryRef`，如果有有效条目，将其交给 `DenseTensorStore::get_typed_cells`。这里 `subspace` 不是这个固定数组内的坐标索引。源码只用 `subspace == 0` 决定是否取有效文档引用，不能推断一次调用会返回第几个浮点数。
2. **从定位信息回到字节。** `getRawBuffer(ref)` 通过 `getEntryArray<char>(ref, _bufferType.getArraySize())` 将缓冲号取到 base 指针、再用条目偏移乘步长得到地址。这个地址成为 `TypedCells::data`，类型和逻辑单元计数来自存储元数据。若前面没有有效引用，走得是空子空间分支，不进入这条公式。
3. **覆盖会写新格并交出旧格。** 写入被更新为新张量时，存储验证整个类型一致，从空闲列表取得格、复制有效字节，返回条目引用；父类先发布新的引用，再把旧引用保持。图存在时有自身的维护和读者代际，数据存储通过 `holdTensor` 留下旧格，并在合适代际清零复用。不能把“换条目”和“覆盖相同地址”混为一次只改文档槽的动作。
4. **迁移后旧引用不是新的有效来源。** 当压缩允许进行，`move_on_compact` 给旧条目指定新条目并搬内容，引用向量中被纳入搬迁的元素得到新位置；旧格与旧视图依代际而处于保护。一次提交或空闲释放发生，并不授权已持有旧原始指针的调用者按新偏移继续读旧地址；接收新视图或重新取得引用才是正常路径。

### 写入后，一组槽和一组格会分别被约束

写入会代入一份新的定型张量：存储验证完整类型及有效长度，有空闲格就通过它取得位置，复制坐标内容后返回新的条目引用。原有文档槽最终持有这个新位置，并不保证复用原来的格。父类在引用换新后把旧条目放上保持列表，供仍访问旧世界的读者使用。校验一般负载时看固定元素数，读完以后也只应按这个逻辑长度解释 `TypedCells`。

查询读的是特定文档的单元引用。若 `subspace` 非零，这里的派生方法返回空零值视图，并非返回格中某一排的向量。图维护需要承载的多个片段时通过 `VectorBundle` 描述，不能拿 `TypedCells` 的单子空间返回替代多片段读路径。传了正确文档号而没有确认这个条目有效，也没有把无值情况转换成实际的零张量。

删除会返还条目，但旧格不立即失信于已获得的视图。`onCommit` 或后续代际推进可以触发回收和压缩，有读者保护时不能把被保住的格无条件当成对旧视图无影响。压缩把被纳入搬迁的槽改指向新条目，之后再从文档引用取得新位置；已拿旧地址的视图不随槽自动改址，这要求使用前遵守各自生命周期的保护约定。

## 关键取舍

### 选择较小数据区，就接受对齐留下的额外空间

稠密让每个单元可以直接计算偏移，但实际每格不是紧配的 `B` 字节，而是对齐后的 `A` 字节。维度大时额外开销可能相对小，小类型或接近对齐阈值时会很明显。源码也允许小条目使用更紧的 8／16 字节对齐。运行时比较存储开销应使用有效内容和每格步长两列，而不是只看 `int8` 与 `float` 的一半或四分之一比例就断言整份内存也等比例下降。

### 共享的是布局，不是一张写到溢出的向量

拆成多个缓冲区使单块大小可以封顶，地址编码不必依赖一份极大且可能需要整块重分配的数组。调用路径用 `bufferId` 与 `offset` 定位不同区域。压缩时搬动其中某块仍须相应更新引用元素；旧区一直有人读取就会影响回收进度。这里采用保持读取可达的让步方式，所以可申请的运行时内存可能短时同时含活动格与 held 格，而不等于活动文档数乘上 `A`。

### 读出轻便，就由调用约定守住有效性

`extract_cells_ref` 与 `get_vector` 为访问密集数据给出轻量视图，避免每次都重构完整张量对象。轻量不代表可躲过代际与提交顺序；没有能适用该次读取的稳定引用、仍在复用的指针可能读到别的条目。把这些责任都放进对象能够有更通用的接口，但少了一个快的低层级入口。本页选用这个具体存储，就是把低层直接读取的速度换成了更清楚的格子位置。

## 边界与常见误解

**所有稠密字段走同一属性类吗？** 不是。不过具体选用还取决于字段的其它配置和实际入口。真正持有 `DenseTensorStore` 的是 `DenseTensorAttribute`。对普通张量的父类说明，不能替代这层类型判断。对 `SINGLE` 的稠密张量，本页列出的工厂分支是重要依据，但不应泛化成任意数据结构式张量属性。

**20 位决定的是每格位置，不是总文档数的独立上限。** 引用对象分配给每个已存张量的条目位置按地址单元算，多个缓冲区可扩展；具体一缓冲区最多几个条目还要看步长和 256 MiB 上限。文档可以用空引用占一行，而该行不占有效数据格。把三件事合成一项密度指标，会给出错误的容量预期。

**内存对齐区不是额外的张量读数。** 对齐到 8、16 或 32，对齐到 8、16 或 32 字节，并不要求另外多出一个真实坐标，也不意味着计算出添零后新维度的语义。尾部保证清零是为了复用、初始化及单位视图，实际可读逻辑元素计数始终是 `_numCells`。反过来，有效值恰好全是零的张量完全可以有有效引用，并非默认与空槽相同。

**图不是这里的最大值数组的一部分。** 图占用的数据空间取决于配置及运行时内容，不能从一个文档的“向量小”证明图结构不占空间。近邻查询从自己索引中访问向量，选中到 `get_vector` 之后才读格地址；因此数据存储的展开图大小与 ANN 图不能简单称成同一种比例。图的一部分导航信息，可以由当前支撑它的通用非图张量数值来说明。

## 源码落点

- [dense_tensor_attribute.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/dense_tensor_attribute.h>) 的 `_denseTensorStore` 与覆写方法说明对象如何获取条目视图；[dense_tensor_attribute.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/dense_tensor_attribute.cpp>) 给出提交上限、空 subspace 分支及预取入口。
- [dense_tensor_store.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/dense_tensor_store.h>) 的位宽和类内类型最便于弄清引用与格宽；其构造位宽只在 [entryref.h](<D:/opensource-repos/vector/vespa/vespalib/src/vespa/vespalib/datastore/entryref.h>) 的 `EntryRefT` 和底层 `getEntryArray` 的条目偏移乘步长中合成实际定位。
- [dense_tensor_store.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/dense_tensor_store.cpp>) 是格宽计算、分配清尾、保持和压缩搬迁的直接证据；[dense_tensor_store_test.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/tests/tensor/dense_tensor_store/dense_tensor_store_test.cpp>) 把部分定宽行为写成用例。
- [tensor_attribute.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/tensor_attribute.h>) 是该存储与 `DocId` 槽、可选图对接的父层边界；提交、代际和清除不由定长缓冲类单独完成。

## 参考

- [Vespa 张量指南](https://docs.vespa.ai/en/tensor-user-guide.html)：索引张量类型和单元类型的通用读法；本页的计算以固定格宽实现为准。
- [Vespa 属性参考](https://docs.vespa.ai/en/reference/schema-reference.html#attribute)：属性配置的语境入口；具体 `DenseTensorAttribute` 选择与格宽仍以本页引用的源码为准。
- [DenseTensorStore 实现](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/dense_tensor_store.cpp>) 与 [测试用例](<D:/opensource-repos/vector/vespa/searchlib/src/tests/tensor/dense_tensor_store/dense_tensor_store_test.cpp>)：对齐与缓冲区条目数的例子可直接回查。
- [底层条目引用](<D:/opensource-repos/vector/vespa/vespalib/src/vespa/vespalib/datastore/entryref.h>)：区分偏移宽度与缓冲编号，避免把引用长度误认为内容数据大小。

## 与主核 / AI 的关系

向量真值用定长格保存，标量和图用各自的结构组织，是很多实时检索系统共同面对的取舍。主核自建向量存储时，`num_vectors × dims × sizeof(cell)` 只适用于简单的有效负载估算，还要考虑填充、直接访问和提交后旧版本的保留。AI 检索应用常把 ANN 图的边表、原始张量以及进程外缓存全部混作一层；若用 `int8` 或 `float` 的变化省下空间，必须分别看距离算法、量化结果、每格对齐和图的有效连通性。用小单元并不自动使图更小或搜索更准；本页提供的是存储与寻址证据，可用它评估哪一侧值得精简，但不能当成生产内存剖析。
