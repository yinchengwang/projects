---
project: vespa
feature: direct-tensor-attribute
title: DirectTensorAttribute：直接张量属性的共享指针存储
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/direct_tensor_attribute.h
    symbols: [DirectTensorAttribute, _direct_store, set_tensor, setTensor, update_tensor, get_tensor_ref, get_vector, get_vectors]
  - path: searchlib/src/vespa/searchlib/tensor/direct_tensor_attribute.cpp
    symbols: [DirectTensorAttribute, set_tensor, update_tensor, get_tensor_ref, get_vector, get_vectors]
  - path: searchlib/src/vespa/searchlib/tensor/direct_tensor_store.h
    symbols: [DirectTensorStore, TensorSP, TensorStoreType, _tensor_store, _subspace_type, _empty, add_entry, get_tensor_ptr, store_tensor, store_encoded_tensor, get_vectors, encode_stored_tensor]
  - path: searchlib/src/vespa/searchlib/tensor/direct_tensor_store.cpp
    symbols: [DirectTensorStore, TensorBufferType, clean_hold, add_entry, holdTensor, move_on_compact, update_stat, start_compact, get_tensor]
  - path: searchlib/src/vespa/searchlib/tensor/tensor_attribute.cpp
    symbols: [TensorAttribute, setTensorRef, internal_set_tensor, consider_remove_from_index, onCommit, getTensor, prepare_set_tensor, complete_set_tensor, getVersion]
  - path: searchlib/src/vespa/searchlib/tensor/vector_bundle.h
    symbols: [VectorBundle, subspaces, cells, num_cells]
  - path: searchlib/src/vespa/searchlib/tensor/empty_subspace.cpp
    symbols: [EmptySubspace]
  - path: eval/src/vespa/eval/eval/typed_cells.h
    symbols: [TypedCells, create_non_existing_attribute_value, non_existing_attribute_value]
  - path: searchlib/src/vespa/searchlib/attribute/createsinglefastsearch.cpp
    symbols: [AttributeFactory, createSingleFastSearch]
  - path: searchlib/src/vespa/searchlib/tensor/tensor_attribute_saver.cpp
    symbols: [TensorAttributeSaver, save_tensor_store, save_dense_tensor_store]
  - path: searchlib/src/vespa/searchlib/tensor/tensor_attribute_loader.cpp
    symbols: [TensorAttributeLoader, load_tensor_store]
  - path: searchlib/src/tests/tensor/direct_tensor_store/direct_tensor_store_test.cpp
    symbols: [DirectTensorStoreTest, heap_allocated_memory_is_tracked, move_on_compact_allocates_new_entry_and_leaves_old_entry_alone, get_vectors, get_counts]
---

# DirectTensorAttribute：直接张量属性的共享指针存储

## 先讲个场景

一条商品记录带着稀疏的特征张量：有值的标签可能很多，也可能只有极少数，形状不被每行固定长度声明。读者需要拿到整张张量参与排序，而不是先把它压进一个固定宽度格子。属性层因此保留通用 `Value` 对象，文档槽只记哪个条目装着它，条目再持有堆上对象的智能指针。这样更新时能替换引用，同形状或不同内容的张量也不被假定为同一个常数大小。

另一条路径也需要它：同一个张量值可能以共享指针形式出现在不同条目的存储接口中，但文档更新是否复用对象由调用者在哪一层决定。直接存不等于所有值自动去重，稀疏张量也不是“只存非零值，因此索引和标签免费”。从读路径看，文档号先到引用，再到 `shared_ptr`，最后经 `Value::cells()` 和 `index()` 取得视图。这个额外跳转换取对象层面的通用性；当字段要进入 HNSW 图时，属性还须通过 `DocVectorAccess` 提供可解释的子空间编号和子空间大小。

<figure class="wiki-viz" data-viz="vespa-direct-store-layout" data-kind="struct-layout" data-title="DirectTensorStore：文档槽、智能指针条目与堆上张量分开"></figure>

## 一句话职责

`DirectTensorAttribute` 把逐文档的张量引用交给共享 `Value` 指针的 `DirectTensorStore`，实现直接读写、部分更新、空值回退与向量访问；值的生命周期、代际回收、图挂接和持久化由它与 `TensorAttribute` 共同维护。

## 机制是什么

### 直接张量是对象寻址，不是稠密格宽计算

`DenseTensorStore` 把每个有效张量的单元字节放进按类型确定步长的格子；`DirectTensorStore` 让底层条目是 `TensorSP`，而 `Value` 自身带有类型、细胞、索引与堆上内存统计。读一个已有的张量因而可以只返回 `const Value&`，不需要重新构造一份完整值。代价是少一条由格宽统领的紧贴数组路线；单位置的读取仍须逐步解析引用和 `Value` 的成员。

名称里的直接指直接取对象引用，不表示每条向量已经展开为可直接进行内积的浮点数组，也不表示索引天然互斥。读操作还有 `get_vector`、`get_vectors`、`getTensor` 与 `get_tensor_ref`，它们面向不同对象或时间边界，不能互换。尤其 `get_tensor_ref` 在缺少有效指向时会返回属性自己的空值；一个有效指向也可以装着一个空形状或零值张量，两种情况不能仅用细胞数辨认。

### 文档槽、数据存储和值对象各管一层

属性侧的 `_refVector` 每文档一项，由父类管理提交上限、代际和更换引用。底层 `_tensor_store` 每个条目占一个 `shared_ptr<Value>`，`TensorBufferType` 的 `clean_hold` 清除归还对象；实际堆上内存单独计入缓冲区统计。父类持有的存储引用指向派生类的 `_direct_store`，这套所有者不是一个独立复制出的文档数组。张量类型在配置和 `SubspaceType` 中可共享，内容是各 `Value` 对象自己掌握的东西。

### 空值在读取、索引和回退里各有入口

`get_vector` 会先查有效引用以及本次子空间是否落在 `vectors.subspaces()` 内，再调用 `cells(subspace)`。两条失败路径在源码里共用一个空子空间返回值，而 `get_tensor_ref` 经 `get_tensor_ptr` 判空后使用 `*_emptyTensor`。`get_vectors` 则直接返回 bundle；无有效引用时子空间计数为零，不能访问一个有效子空间来冒充缺值。`EmptySubspace` 的 `TypedCells` 带非存在属性值标志，与父类配置建成的空 Tensor 是不同对象。

<figure class="wiki-viz" data-viz="vespa-direct-read-compare" data-kind="state-diff" data-title="get_tensor_ref 与 getTensor：已有对象的视图与拥有副本"></figure>

## 数据结构长什么样

### 成员与所有权表

| 成员或类型 | 实际内容 | 读法 |
|---|---|---|
| `TensorAttribute::_refVector` | 每文档一条原子引用 | 这是文档槽；无效引用是空地址语义，不是堆上全零对象 |
| `DirectTensorStore::_tensor_store` | `DataStore<TensorSP>` | 以条目引用定位智能指针；条目持有对象，不由文档槽直接持有负载 |
| `TensorSP` | `std::shared_ptr<vespalib::eval::Value>` | 允许条目复制与搬移时共享引用计数；拥有关系在存储条目中 |
| `TensorBufferType` | 继承 `BufferType<TensorSP>` | 构造器传最小数组 `MIN_BUFFER_ARRAYS` 与引用偏移容量，`clean_hold` 有专属清理逻辑 |
| `_subspace_type` | 由张量类型构建的 `SubspaceType` | 细胞类型、子空间单元数与单子空间的字节长 |
| `_empty` | 由同一子空间类型构造的 `EmptySubspace` | 为无可用细胞时提供带标志的投影，不写进有效文档的值 |
| `_direct_store` | 属性拥有的具体存储实例 | 父类持有其 `TensorStore` 引用；这是多态接口，不是另一份负载 |

### 容器条目长得像指针，后面才是张量

`TensorBufferType` 的数组元素是智能指针，而每个 `Value` 通常含有 `cells()` 与 `index()` 所提供的两个部分。`get_vectors` 在有效指向时，把 `tensor->cells().data`、`tensor->index().size()` 和 `_subspace_type` 放进 `VectorBundle`，所以 bundle 包含数据起始地址、子空间数、单元类型、单元数和按单元类型核算的字节步长。`VectorBundle::cells(subspace)` 返回一个切片，计数由此步长和子空间的逻辑大小决定，不是 `Value` 内所有细胞平分给任意查询。

数据存储的 hold 和代际回收也不等同于对象析构。`holdTensor` 从条目取出对象，再把它当前的 `get_memory_usage().allocatedBytes()` 一同交给条目层保持；“on hold”可以仍然被自己指向的堆对象本身占用，不只是空条目占了几字节。分配记录调用 `inc_extra_used_bytes`，而 yield 时 `clean_hold` 也更新清理的额外字节数。单独统计指针数组会漏掉线性数据、索引及相关结构分配，不能把有效向量字节乘以文档数当作该类全部内存。

`TypedCells::create_non_existing_attribute_value` 接受固定的元素始址、元素类型和数量，然后设置标志；`non_existing_attribute_value()` 让下层消费者知道这段投影代表缺失的属性值。`EmptySubspace` 在构造时就按 `SubspaceType` 的 `mem_size()` 准备空间，不在每次 `get_vector` 时分别分配一个完整张量。空间大小来自配置的子空间类型，实际调用是否用了有效数据仍由标志与索引编号回答。因此，统计有效长度、比较是否存在、比较两个全零向量，是三件需要明确区分的事。

## 怎么实现的

### 构造先接上父类，再交给自由列表

`DirectTensorStore` 的成员初始化让父类拿到 `_tensor_store` 引用，随后建立唯一的 `TensorBufferType`、子空间类型与空子空间，再调用 `_tensor_store.enableFreeLists()`。构造器未把每条张量复制进一块大缓冲。`DirectTensorAttribute` 先让父类接上 `_direct_store` 并建引用向量，然后构造成员，最后调用 `setup_memory_usage_empty()` 设置空状态基线。这样存储增长、保留字节和估计增量之间才有可比的端点。

### 写值先定对象，再发布条目

带所有权的 `set_tensor` 先由 `checkTensorType` 检查可赋值性，再调用 `store_tensor(std::move(tensor))`。`DirectTensorStore::store_tensor(std::unique_ptr<Value>)` 交给 `add_entry`，后者在底层加一个 `TensorSP`，把对象报告的 allocatedBytes 计入额外占用，返回条目引用。属性随后调用 `setTensorRef` 更新对应 `DocId` 的引用。公共 `setTensor` 接收已有的常量值，先用 `FastValueBuilderFactory::get().copy(tensor)` 构造副本再送入这条路径。因而不是每个 `setTensor` 都共享原来那份数据。

`store_tensor(const Value&)` 同样复制后入条目，`store_encoded_tensor` 先调用 `deserialize_tensor` 再入条目。这些接口让持久化装载可以直接重建一个 `Value`，无须走文档增加流程。源码的指针是 `shared_ptr`，并不是全仓只需一份 FP32 数组的理由。

### 替换引用时旧对象的命由旧条目守住

父类 `setTensorRef` 先把新引用发布到文档槽，再通知可能的索引维护和旧引用保持。旧条目留在 `_tensor_store` 时，它拥有的 `shared_ptr` 支持原先已经有值对象的读者。代际还没有允许回收时，不能因为文档槽已改指别处，就假定原来对象的全部堆内存已释放。`DirectTensorAttribute` 覆写 `setTensor` 的直接路径没有自行再添一层索引提交；替代 `complete_set_tensor` 的父类流程会重算图上的向量、继续更新并发布索引，并在细胞不变时保留避免无效图维护的分支。直接读写和近邻向量访问各自提供所需入口。

### 完整取值和直接取值的粗细不同

`DirectTensorAttribute::get_tensor_ref` 先检查提交后的 `DocId` 上限，取文档引用后调用 `get_tensor_ptr`；无效引用或空对象使它退到 `*_emptyTensor`。它提供 `supports_get_tensor_ref() == true`，特征执行器因此能把排序输出的对象直接指向属性里的值，不必复制整个张量。

`TensorAttribute::getTensor` 同样在提交边界内靠引用查找；若给的是无效 ref，`DirectTensorStore::get_tensor` 返回空指针，有效 ref 则通过工厂复制 `Value`。下游 `closest` 的直接执行器走另一条路线：把直接引用构为 `VectorBundle`，用距离器选择子空间，再借 `index().create_view({})` 找标签。可见取到对象引用并不等于取到查询最后要的标签或距离；获取视图和产生排序结果仍是不同阶段。

### 更新可以重算对象，但不是原地改标签

`DirectTensorAttribute::update_tensor` 先检查没有量化，再找已提交范围内有效的结果；有效对象被取得后，由 `update.apply_to` 生成新值，再调用派生类 `set_tensor` 发布。非存在的情况可选由 `*_emptyTensor` 开始建值；有返回值与否由更新操作决定。由于返回新对象后仍要走替换引用，读者不能认为部分更新只会改共享地址下的几个元素。父类同时留有量化路径的约束，本派生类的低层部分更新明确拒绝量化，不应把它说成通用的量化补丁算法。

### 读取细胞视图有线索，但不是每次都复制

`get_vectors(docid)` 交回 `VectorBundle`，`get_vector(docid, subspace)` 核对编号后交回单个 `TypedCells`。获取这些结构会把一个 `Value` 及其组织与大小转成按文档访问的形式，它们本身不是给调用者的强一致快照。持有指向原细胞地址的视图后，更新、代际恢复和后续重用仍属于生命周期责任。方法标为 `noexcept` 是接口约定，不意味着提交竞态已由签名解决。

### 共享指针的搬运、保持和压缩都能看见

`move_on_compact` 对有效条目拿到旧对象，再通过 `add_entry(old_tensor)` 给一个新条目，把同一对象复制进另一个智能指针槽。因此返回新引用不要求把整份张量线性内容再分配一遍；测试能看到旧引用和新引用都返回同一对象地址。但新 `TensorSP` 条目与指向同一对象的两个引用不是同一件事，仍要登记指针条目与对象的引用计数。`holdTensor` 把旧对象和它报告的分配量挂上保持列表，`clean_hold` 会在清理时把条目置为空智能指针入口。它不能证明当前时间所有仍被别人拿着的对象都消失。

`update_stat` 向上层报告数据存储的内存并据此生成压缩规格；`start_compact` 给父类一个带可搬迁缓冲的上下文。父类 `onCommit` 在存储判定需要压缩时，把它调用到引用向量范围上，搬后要更新引用槽；图的压缩与数据存储的压缩分别判断并推进代际。这样可以把搬运条目与销毁堆上对象、改变图的邻居结构区分开。它不是对每条向量立即调用一次装箱与拷贝；搬运的是一格 `TensorSP` 的引用。

### 读对象和读细胞，两条边界要分清

读 `Value` 只说明它由何类型、细胞和索引构成；需要按子空间取数据时，先看 `VectorBundle` 的 `subspaces()`，再调用 `cells(subspace)`。距离计算、标签视图和统计报告所需的单元范围可以不同，因此有效 `Value` 后面仍有标示“索引提供的有效子空间数目”和“每个子空间的逻辑长度”。`get_counts` 在有效引用时返回两个计数，无效引用返回零计数；空但不是空引用的对象，其计数仍由它自己的索引决定。

<figure class="wiki-viz" data-viz="vespa-direct-missing-branch" data-kind="flow-chart" data-title="get_vector：引用有效与请求范围两道判定"></figure>

## 一次操作里数据怎么变

1. **一个未写过的文档。** `addDoc` 给 `_refVector` 压入空 `AtomicEntryRef`，不在此刻分配一个假 `Value`。调用 `get_vector` 时，`get_vectors` 取不到张量指针便给空 bundle；请求哪个编号都得不到真实细胞，`get_tensor_ref` 则能给属性预先建好的空 Tensor 引用。
2. **写入一根浮点稀疏向量。** `setTensor` 复制传入对象，`set_tensor` 验证字段类型后向存储加条目。新文档槽记录有效引用；存储同时记录指针条目与对象分配量。数据本身可以长在任一合法稀疏标签集上，不能要求其字节布局照搬稠密衬垫。
3. **写一个地址相同、内容不同的更新值。** 文档槽可能先指向新条目，原先的条目仍进 hold。若存在快读者或代际保护，原先持有的 `Value` 不会只因为槽值变了就马上失去意义；读结果应在调用约定允许的时间边界获取。
4. **读取特定子空间。** `get_vector(docid, subspace)` 从当前条目取得 bundle，编号低于有效子空间数时返回切片的 `TypedCells`；否则得到标记为不存在的空值投影。即使记录的 cells 全零、形状非空，也不能仅凭这些零断定取到的是越界分支。
5. **提交或压缩。** 对象存储可以选缓冲压缩，沿引用向量搬迁条目；克隆的对象指针仍指向原对象。旧条目保持及清空发生在存储管理阶段，和文档值是否语义非空是独立问题。
6. **部分更新换了值。** 先取原对象给 `apply_to`，得到新的 `Value` 才走存储与槽替换。部分更新的输入只规定如何构造新值，不授权覆盖旧对象的其他单元。若显式空对象被更新，之后的读取同样取决于新索引与条目，不再自动等同于最初的“没有写值”。
7. **保存与装载不保留地址。** 有内容但无效的引用以零长度记录缺值，有效值把张量编码写入流；保存的引用快照用于确定取值范围。读回时按编码类型反序列化成新 `Value`，再向存储加条目。磁盘文件没有保存运行时 CPU 指针或共享计数值，这也不是把指针数组原样转储。

## 关键取舍

### 通用对象换来清楚的读写语义

直接存储不按每张量固定 total size 来定位，因此适合需要读取整个张量、部分更新和遍历不同数据布局的场景。代价把值定位拆成文档槽、存储条目和对象访问，缓存布局也受对象及指标组织影响。把它和一个数组算距离时的差别应当从具体读路径看，而不能把“直接存”解释成必然最快或一定省内存。

### `shared_ptr` 能共享，不会暂缓回收

共享指针能维持活对象所需使用，但不是值属性的一致性协议。槽中引用的替换、对象搬移、旧代际和读者保护共同维持发布边界。仅从语法说 `move_on_compact` 不搬内容是对的；说所有条目永远不回收到堆内存是错的。共享带来的引用计数也有成本，语义是否必要要看真实调用，不能一律把复制改成缓存同一个可变对象。

### 空值和缺失值有实际差别

空引用和显式写入空张量不是同一个存放状态，不过外部读取可能都看到形状信息或空计数。`TypedCells` 的非存在标记是额外可观察信息，因此一条返回视图上的零长、零值不能全按“没写”来处理。排序缺省值、查询过滤和图的候选控制需要分清表现和来源；本页不把某个计算缺省的阈值或 `-inf` 写成构造与读取层都会自动替换的规则。

## 边界与常见误解

**它只在维度很大时选吗？** 选择还要经过字段配置、入口和类型。`AttributeFactory::createSingleFastSearch` 在单值 fast-search 路径，张量标签倒排优先返回 `DirectTensorPostingAttribute`，没有它时非稠密张量返回 `DirectTensorAttribute`，稠密张量不在这里返回直接属性。`AttributeFactory::createAttribute` 对单个属性按 fast-search 选路径，若得到空指针就记录提示、回退常规路径。因此不配置 fast-search 或未匹配该入口，不能直接断言它一定实例化 `DirectTensorStore`。

**它能把稀疏张量化成普通密集 float 向量吗？** 不会。细胞类型、稀疏标签索引、每子空间的形状与计数仍由 `Value` 和 `VectorBundle` 描述。大而稀疏、单个 Value 只占少条非零项与所有对象支持任意维度是两个不同观察；内存效率还取决于索引及标签表示，仍需按存储层统计。

**有 HNSW 图就用它当稠密内存布局吗？** 不是同一层。属性父类通过工厂选图，向量访问由 `get_vectors` 提供，图按配置保存其邻接结构。数据存储仍存 `Value`，并不因为图存在就变成固定格子。图参数能不能成立还受量化类型与向量有效表示限制，需要到工厂和距离器查。

**缺少张量一定让某次排序返回负无穷吗？** 本页能确认的是返回的空子空间带 `non_existing_attribute_value()` 标记，距离消费者用这个标记走专门处理。不能跳过计算器就直接概括成所有计算、所有排名及过滤上下文都自动给相同分数。最差距离和它是否已进入排序结果是两回事。

## 源码落点

- [direct_tensor_attribute.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/direct_tensor_attribute.cpp>) 的 `setTensor`、`update_tensor`、`get_tensor_ref`、`get_vector` 是对象、模态和缺值分流的直接证据；[direct_tensor_attribute.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/direct_tensor_attribute.h>) 给出成员与 `DocVectorAccess` 耦合面。
- [direct_tensor_store.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/direct_tensor_store.cpp>) 给出 `TensorBufferType`、额外占用、hold、压缩引用复制及复制读取；[direct_tensor_store.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/direct_tensor_store.h>) 的 `TensorSP` 与 `_tensor_store` 说明对象由指针条目持有。
- [tensor_attribute.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/tensor_attribute.cpp>) 的 `setTensorRef`、`onCommit`、`complete_set_tensor`、`getTensor` 提供父类的发布与读取边界。[vector_bundle.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/vector_bundle.h>) 和 [typed_cells.h](<D:/opensource-repos/vector/vespa/eval/src/vespa/eval/eval/typed_cells.h>) 分别说明切片和非存在标志。
- [createsinglefastsearch.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/attribute/createsinglefastsearch.cpp>) 的 `createSingleFastSearch` 和 [direct_tensor_store_test.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/tests/tensor/direct_tensor_store/direct_tensor_store_test.cpp>) 的占用统计、压缩及切片测试帮助区分实现与配置条件。

## 参考

- [张量指南](https://docs.vespa.ai/en/tensor-user-guide.html)：文档张量与索引张量的概念入口；具体对象和引用边界以本节源码为准。
- [属性参考](https://docs.vespa.ai/en/reference/schema-reference.html#attribute)：字段声明语境；`fastSearch` 是选择具体实现的可见条件之一。
- [直接张量实现](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/direct_tensor_store.cpp>) 与 [实现测试](<D:/opensource-repos/vector/vespa/searchlib/src/tests/tensor/direct_tensor_store/direct_tensor_store_test.cpp>)：验证指标单元，不替代生产内存采样。
- [前页：稠密张量属性](f80-dense-tensor-attribute.md)：固定格宽、对齐、分缓冲区是另一条设计；不要把格宽或对齐字节数套到这里。

## 与主核 / AI 的关系

当向量系统需要用整对象参与排序或支持细粒度更新时，要独立比较原始值布局、定位表、索引和旧值占用。共享引用能减少一份对象或便于采用不可变视图，却不消除内容拷贝、引用计数和并发发布代价。若用稀疏特征做召回，读者还需要折扣和筛选，并对照它表示的是只有少数非零元素，还是复合形状有大量空白。可用本页的 `VectorBundle`、内存统计和缺值标记检查主核设计是否有相似边界；这里的源码不构成检索吞吐、内存比例或最差距离实际排名的基准承诺。
