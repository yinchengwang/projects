---
project: vespa
feature: attribute-header
title: AttributeHeader：属性标签、张量参数与装载兼容性
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/attribute/attribute_header.h
    symbols: [AttributeHeader, _basicType, _collectionType, _tensorType, _hnsw_index_params, _extra_tags, _createSerialNum, _version, addTags, add_patchable_tags, extractTags, get_hnsw_index_params, set_tensor_counts]
  - path: searchlib/src/vespa/searchlib/attribute/attribute_header.cpp
    symbols: [AttributeHeader, internalExtractTags, extractTags, addTags, add_patchable_tags, distance_metric, hnsw_max_links_tag, tensor_total_cell_count_tag]
  - path: searchlib/src/vespa/searchlib/attribute/attributefilewriter.cpp
    symbols: [AttributeFileWriter, writeHeader, addTags, update_header, open, close]
  - path: searchlib/src/vespa/searchlib/attribute/attributefilesavetarget.cpp
    symbols: [AttributeFileSaveTarget, setup, close]
  - path: searchlib/src/vespa/searchlib/attribute/attributevector.cpp
    symbols: [AttributeVector, save, createAttributeHeader, headerTypeOK, hasLoadData]
  - path: searchlib/src/vespa/searchlib/attribute/readerbase.cpp
    symbols: [ReaderBase, extractCreateSerialNum]
  - path: searchcore/src/vespa/searchcore/proton/attribute/attribute_initializer.cpp
    symbols: [headerTypeOK, extractHeader, AttributeInitializer, readHeader, tryLoadAttribute, setupEmptyAttribute, loadAttribute]
  - path: searchlib/src/vespa/searchlib/tensor/tensor_attribute_loader.cpp
    symbols: [can_use_index_save_file, TensorAttributeLoader]
  - path: searchlib/src/vespa/searchlib/tensor/tensor_attribute.cpp
    symbols: [TensorAttribute, getVersion, onInitSave]
  - path: searchcore/src/vespa/searchcore/proton/attribute/attribute_initializer.h
    symbols: [AttributeInitializer, _header_ok]
  - path: searchlib/src/vespa/searchlib/common/create_and_freeze_times.cpp
    symbols: [CreateAndFreezeTimes, get_flush_duration, from_system_us]
  - path: searchlib/src/tests/attribute/attribute_header/attribute_header_test.cpp
    symbols: [AttributeHeaderTest, verify_roundtrip_serialization, populate_header]
---

# AttributeHeader：属性标签、张量参数与装载兼容性

## 先讲个场景

属性列要保存到文件，里面也许是一张小整数表，也许是一列带 HNSW 图参数的张量。读文件的组件不能只根据字段名猜每四个字节是什么，也不应在开始解析后才从内容推断出列的形状。保存者应把基本类型、集合类型、张量类型与索引相关的选项交给读文件的一方；`AttributeHeader` 就是这些元数据与 `GenericHeader` 标签之间的翻译层。

但头不能替代数据本身。一个文件声明它是张量且给出了图配置，仍可能因为磁盘数据损坏而装载失败；一个旧文件没有张量统计标签，也可能依然能读。头中还会出现估计的磁盘空间、冻结时刻和创建序列号，这些是排等、估算、校验和身份线索，不是向量或排序分数。下面的路径区分谁写标签、谁在关闭时补写、谁决定是否接受已读出的属性类型。

<figure class="wiki-viz" data-viz="vespa-header-tags-layout" data-kind="struct-layout" data-title="AttributeHeader：逻辑标签与真实文件偏移分开看"></figure>

## 一句话职责

`AttributeHeader` 将类型、配置、版本、数量与保存统计映射为文件标签，并由属性初始化和张量装载器用来判断兼容性；它只描述列和文件，不承载该列的逐文档数据。

## 机制是什么

属性列保存时通常不是把一份 C++ 结构体直接转为磁盘字节。`AttributeFileWriter` 先构建 `vespalib::FileHeader`，由上下文填入通用信息，经 `AttributeHeader::addTags` 写属性业务标签，随后按直接 IO 对齐写出头。内容在后续写入，关闭时会重新读头并补冻结时间、块大小或张量统计。`extractTags` 是逆方向：先建立带文件名的默认 `AttributeHeader`，再依据读到的基本类型决定如何处理张量、谓词或集合参数。这样扩展字段可以有条件出现，而老的或非目标类型文件不会被迫包含它们。

这条设计连接了保存、装载和部分索引重用。`AttributeInitializer` 读头检查创建序列号、目标序列号和类型，再决定装载或安装空列；`TensorAttributeLoader` 另行从同一头恢复 HNSW 配置，判断是否存在可用的保存图。用头引导正确的解析前提，并不意味着任何内容字节组合都会自动通过校验。`AttributeHeader` 的额外标签又让特定目标附加描述，但读取方不能将已知文件名或数据布局当作已验证的凭证。

<figure class="wiki-viz" data-viz="vespa-header-save-load" data-kind="step-machine" data-title="同一份头的写入、闭合回写与装载提取"></figure>

## 数据结构长什么样

### 逻辑成员怎样映射到可读文件头

| 成员或视图 | 写入处及可选性 | 读取和用途 |
|---|---|---|
| `_basicType` | `datatype` 字符串，调用 `BasicType::asString()` | 恢复类型；决定张量和谓词专属标签是否参与解析 |
| `_collectionType` | `collectiontype`；WSET 再加 CreateIfNonExistent 与 RemoveIfZero | 区分集合模式。两开关成组出现，提取时检查对端存在 |
| `_tensorType` | 只有张量写 `tensortype`，值为完整类型说明串 | `internalExtractTags` 从 spec 恢复；不是按 cell type 重建的类型 |
| `_hnsw_index_params` | 可选；存在时写索引类型名及最大邻居、插入探索数、距离名 | 恢复 `HnswIndexParams`。额外读路径分组读，和 `addTags` 的具体分支并不相同 |
| `_numDocs` | `docIdLimit` | 默认一列元数据，来源可为已提交文档上限 |
| `_createSerialNum`、`_version` | 创建序列号非零才写；版本常写出 | 缺失创建序列号按零读取；版本是属性格式或实现的版本指示 |
| `_uniqueValueCount`、`_totalValueCount`、`_memory_usage` | 整数字段，各自有标签 | 统计取样或估计线索，不能从它们导出保存文件一定有哪些附加子文件 |
| `_total_tensor_subspaces`、`_total_tensor_cells` | 张量另写两条整数；未赋值的可选项在头中可用零占位 | 老文件省略时两个 `std::optional` 为空；占位零是保存中的状态，不能当成已写完的精确零 |
| `_predicateParams` | 谓词写 arity、下界与上界 | 提取时三个标签共同形成参数，只出现下界或上界而未成组会触发检查 |
| `_extra_tags` | 保存尾部逐条复制到输出头 | 独立扩展区；不把整个扩展区等同于 HNSW 或 predicate 参数 |
| `_flush_duration` | 从通用创建时刻和冻结时刻求得 | 不是文件里单存的独立属性标签；两时刻有效且先后关系正确才有正值 |

映射的是逻辑标签，不是成员依次挨着排列的 C struct。头部中还有 `frozen`、`fileBitSize`、`desc`、名称、创建与冻结时刻等通用或写入器信息；它们与业务标签共同存在。源类的 C++ 成员储存运行时对象，标签保存字符串、整数等表示。类型之间可能存在重复的字符串元素，不能把头当成需把指针序列化给下游的对象。

### 张量的统计与版本各管什么

张量头的统计把总子空间和总单元分别记录，子空间是一份张量组织中的一个地址切片，单元是带类型的格；合起来说明数据量的一部分，却不是整张图的连通结构。`TensorAttribute::getVersion` 根据 `as_dense` 在稠密与共享张量版本之间选择，保存器再核对所写版本。`AttributeVector::createAttributeHeader` 生成快照时使用类型的数字版本，而不把 `AttributeHeader` 自身指针或 `Value` 的版本写进主头。现在两条版本线分别用于解释属性/张量内容格式，别把它们当成配置变更的序列号。

<figure class="wiki-viz" data-viz="vespa-header-type-check" data-kind="flow-chart" data-title="AttributeInitializer：头的校验结果与后续装载"></figure>

## 怎么实现的

### 类型、集合和挂接接口都由条件组控制

`AttributeHeader::addTags` 先写基本类型与集合类型，而不是全部成员居中统一打包。WSET 的对象同时携带两个布尔开关，提取时若看到 CreateIfNonExistent 则要求 RemoveIfZero 也在，只在两者齐备后才把 `_collectionTypeParamsSet` 置真，写回修正后的集合对象。这个标记让上层知道老文件中是否读出这些详情，避免把没有字段和读到 false 混为一谈。

张量的条件更多。只有 `_basicType.type()` 是 `TENSOR` 时才写 `tensortype` 与可选图参数；提取行按 datatype 决定后续分支，并把 `tensortype` 解析成 `ValueType`。从标签读出的可选 HNSW 参数按 dtype 缓存，它可以在构造时不存在，也可以通过 `_hnsw_index_params` 读取。源码若有额外分组参数，也由读取分支纳入，不能只用写端几行推断磁盘上每条信息都由哪个按钮生成。

谓词参数有类似的成组约定，实际关键名是 `predicate.arity` 与上下界字段；`_predicateParamsSet` 只由三元组都有效时置真。元数据读取函数因此更接近带默认值、可观察可选组的分组解析器，而不是遇到没有该类型就报类型错误的通用校验器。

### 写到文件时先用快照，末段再编译已完成信息

文件保存走 `AttributeVector::save`：先提交并做统计，再通过 `onInitSave` 取得保存器。`createAttributeHeader` 把配置、可枚举状态、参数、已提交文档上限、有效值总量/去重计数、已用扣除死字节与保持字节后的内存值、创建序列号和版本写到快照头。对强一致的读取，snapshot 数据的边界另有代际守卫；头只能告诉你当时记录的快照信息。

`AttributeFileSaveTarget::setup` 根据头的内容决定 `.dat` 与哪些附属文件：枚举可以导出一个 unique data writer，需要索引文件的列可再配 `.idx` 或加权集合的 `.weight`。除此之外保存器可以注册自定义后缀，张量图保存器就使用单独文件。它是按需要写出的文件集，不是每个属性都有这五种文件。`AttributeMemorySaveTarget` 可先收集后缀与写入器，若转入文件，文件目标也会逐项打开，并执行同样的末段关闭流程。

`AttributeFileWriter::open` 写出文件头后在普通保存中写内容。`close` 先同步、取文件大小、关闭，再由 `update_header` 重读头、填冻结时刻、写入最终 `fileBitSize`，并把 `_header.add_patchable_tags` 中的统计复制进去，最后重新同步。这里的时间是从 `CreateAndFreezeTimes` 求解；没有有效的成对时刻时，flush duration 可能为零。文件头长度以 4 KiB 对齐，是 IO 布局约束，不意味着每个字段都固定占四个字节。

### 晚到的结果不靠把标签块变长

`add_patchable_tags` 在张量头中先为 subspaces 与 cells 各写一个整数，值由 `value_or(0)` 提供。保存器随内容推进更新这两个统计，结束时回写同位置、同值域的两个整数。测试先验证写后提取能为未赋值的项读出零；设置总数后再调用 patch，头大小保持不变，读出的数字变了。省略这两个标签与值为零是不同来的读取：对无标签文件，两个 optional 不置值；对保存初段，头里仍是待更新的数值。

有 `_enumerated` 且值为真才额外写枚举标记；createSerialNum 为零不写；张量统计只在张量中占位。这不是“所有标签都可任意改写”的许可。类型与配置是靠文件初打开时构建的；同步赋值和冻结点的补写由文件关闭路径控制，类型不可替换，计数也没有变成逐文档索引。

### 读回顺序容许可选，强依赖不静默猜

`AttributeHeader::extractTags(header, file_name)` 用新对象读取所有可识别标签。集合专门的注意事项包括：Switch 组只在 WSET 分支读，非 WSET 未被使用；张量的图参数在 extraction 时另行按组读成对象，这类特定分支可能读取不止写端 `addTags` 中的几枚标签。其组内字段缺失时通过检查暴露，不是从某一项取默认值后把不完整参数当完整对象。解析完张量的 `tensortype` 后比较完整值类型，才能保证调用此后能按列形状和单元类型解释。

版本号不参与所有受访者的同一布尔条件。对张量，保存器 `save_tensor_store` 在接收目标后检查 header version 与 `TENSOR_ATTRIBUTE_VERSION` 相等，稠密分支另检查 `DENSE_TENSOR_ATTRIBUTE_VERSION`。这是写端保护，不等同于属性初始化过程中拿 `version` 比较来拒绝某种类型。初始化对旧或新文件还比较创建序列号与 received serial，接受范围由创建序列号和接收到的序列号共同限定：目标比新建时早会使数据过新；从刷新位置之后开始接收会使数据过旧。只有它们满足目标才走正常装载。关闭补写后的头用于后续读取，哪个属性算已刷新则由外部的刷新位置告知，头不自行宣布已提交。

### 装载前比较的是字段契约，并非文件名的暗示

`headerTypeOK` 比较基础类型枚举、集合类型枚举，再在有明确读出的集合细节时比较完整集合配置。对张量，直接用 `header.getTensorType() != cfg.tensorType()` 比较完整张量类型。对谓词，只在参数存在时比 arity 与界限。它并不要求 HNSW 参数相等才能通过类型检查，这一分工决定改图参数时的行为。

`AttributeInitializer::tryLoadAttribute` 用头是否合规分路：配置类型允许时创建属性并调 `load`；`load` 返回失败则整个尝试返回空指针。若头已被标记为过旧、过新或类型不符，则调用 `setupEmptyAttribute`，按指定原因记录提示并建立空属性，再以来源 serial 提交。这种拒绝不会改写已存在的数据文件。它避免把旧字节当新类型读取，也不等于恢复旧数据；后续查询结果是否为空和持久数据是否还在，要分开看。

张量加载使用的头也是 `AttributeHeader`，但解释路径不同。`can_use_index_save_file` 查看配置和头各自是否有图参数，且比较最大连接数及距离指标；其中一个缺图配置就返回 false。`TensorAttributeLoader` 能在后续装载时重建图，所以这里更像是图文件重用的观察，不可把它说成整个原始张量数据必被拒绝。头中 `nearest_neighbor_index` 的标识由写端一键写出，但读图是否可重用由 loader 判断。

## 一次操作里数据怎么变

1. **提交后尝试保存。** 属性由 `createAttributeHeader` 取得配置、文档上限、版本、序列号等的一个快照。保存目标打开目标 dat，必要时建附属文件写入器。早期的张量统计可以是零占位，打开的私有头在产生有效内容前无可用的最终计数。
2. **向写入器灌入内容。** 张量或枚举等 saver 写数据并不断累计子空间、单元量；内存累加后由外层调 `set_tensor_counts` 等更新保存头。打开时已经写出的标签仍是副本，不是会自动随内存同步更新的视图。
3. **关闭并回写。** `AttributeFileWriter::close` 等待正常同步并取大小，关闭后在末尾把头重新读出，补冻结时刻和比特长度，移入新的 patchable 计数与布尔状态，重新写回并同步。普通写失败不能用后面一次补写标签当内容校验成功。
4. **初始装载提取。** `AttributeInitializer::readHeader` 从已刷新序列号的 dat 读头。创建序列号要与当前接受范围相容，类型和集合形式也要与当前字段相符。资格满足后创建配置对应的属性，调用张量或数值加载器恢复值。
5. **部分类型不符或版本过新。** 该次启动记提示并安装按当前配置建的空列，而不是读取并存成另一列的数据；一旦写入器完成同步、关闭与补写，外部读取器才能看到更新后的总计数与冻结标记，这类记录是可继续追踪保存过程的元数据。在写值开头，如果有人提前读到更新前的占位计数，也不能仅据此判断属性为空；因为写标签只说明保存已经开始。
6. **同一张量头送来另一套图配置。** 类型检查可以放行，图的存盘复用另计。HNSW 的距离或最大邻居参数不匹配会增加不从保存图复用的路径，抽取头数据时还要正确恢复参数；不能因头写着 `hnsw` 就认为所有参数改名后都能原样接上。

## 关键取舍

### 头部少写一些，读回就要说明哪些没提供

许多标签故意是可选依赖，源 gtest 检查了 HNSW 有无、参数多组距离以及张量计数缺失时的返回。新统计可以给旧文件没有的 optional 留下明确空值。读端不把“缺值”和“实际已写完的零”统一推理，只有确实无需它的规则才用默认值。这个兼容能力会带来更多分支，但对判断图能否复用、列是否为空等有帮助。

### 在关闭前看到头和可以读取数据不是同一时刻

冻结标记与文件的字节数由关闭路径补写，传输或使用头前要遵守保存协议。直接检验磁盘中最终完整头，需要在文件关闭后读取。保存期间只凭已看到 `datatype` 或 `tensortype` 不足以宣称已读到所有内容；保存数据者给出的冻结时刻与序列号也不代表界面查询随时能看到那一瞬的统计。

### 配置文件兼容和数据字节可读是两层闸门

基本类型和 TensorType 校验防止用 float 去解析整数、或把不兼容形状当成另一属性操作。它没有证明索引图的每个参数、每次载荷读取甚至所有量化模型都适合延用。让 `AttributeHeader` 同时承担解析和重用决策会混淆可以解释文件头与可以完整恢复列；当前实现让初始化、图加载器、保存器分别检查它们负责的边界。

## 边界与常见误解

**有 HNSW 参数的 `AttributeHeader` 一定会被 load 拒绝吗？** 不总是。`AttributeInitializer` 的类型门控只比较基本、集合及张量类型等；图参数是否相同影响另一条 HNSW 保存图的使用和重建。可能读回头后发现不能复用图文件，也可能在直接图数据路径重复建图。中间需要查 loader 和属性初始化，不能凭页首一句话概括。

**文件里写了 `datatype=TENSOR`，就必有 `tensortype`？** 不满足时并非直接进入普通标量路径，而是会触发完整性结构检查。提取器把它作为张量不可缺失的信息。写端在创建 Tensor `AttributeHeader` 时以配置的真实类型作为 spec 输出；缺失不一定来自某个优雅的旧格式兼容行为。

**有版本号，就意味着存在旧版本迁移器？** `version` 是整数标签，并不等同于可用所有历史布局的一套迁移代码。本页新旧实际读路径另有序列号与属性初始化判断；张量写端具体比较当前熟知版本。读得出版本数字，不等于该版本的数据能自动在新解释下读取。

**所有文件都有相同字段和计数分布？** “文件头”是一个通用标签容器，属性业务头只是其中一部分，且由上下文补充名称、时间、描述等。内存估算的字节数与最终盘上占用的节区、IO 对齐、索引等文件可能不同。看 `get_estimate` 或头里的内存值，不应替代测量整个文件集合。

## 源码落点

- [attribute_header.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/attribute/attribute_header.cpp>) 的 `addTags`、`internalExtractTags` 与 patch 函数是标签集合及条件分组的直接证据；[attribute_header.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/attribute/attribute_header.h>) 的成员表用于区分必需可选项与扩展区。
- [attributefilewriter.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/attribute/attributefilewriter.cpp>) 的 `writeHeader` 和 `update_header` 展现 4 KiB 对齐的初次写与关闭补写；[attributefilesavetarget.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/attribute/attributefilesavetarget.cpp>) 的 `setup` 决定一张标签写哪些文件。
- [attribute_initializer.cpp](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/attribute/attribute_initializer.cpp>) 的 `headerTypeOK`、`tryLoadAttribute`、`setupEmptyAttribute` 是实际兼容门控。[tensor_attribute_loader.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/tensor_attribute_loader.cpp>) 的 `can_use_index_save_file` 区分图重用规则。
- [attribute_header_test.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/tests/attribute/attribute_header/attribute_header_test.cpp>) 给出标签往返、尺寸保持与缺标签测试。使用说明用 [创建与冻结时间](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/common/create_and_freeze_times.cpp>) 核对 flush duration 的来源。

## 参考

- [Vespa 属性参考](https://docs.vespa.ai/en/reference/schema-reference.html#attribute)：字段模式的语境入口；本页的范围是预期持久化和装载参数。
- [AttributeHeader 测试](<D:/opensource-repos/vector/vespa/searchlib/src/tests/attribute/attribute_header/attribute_header_test.cpp>)：参数有无、计数占位、无标签的可选项与数值往返。
- [张量属性装载](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/tensor_attribute_loader.cpp>)：类型合格之后的图文件使用边界，不是属性头的另一套字节布局。
- [Vespa 张量指南](https://docs.vespa.ai/en/tensor-user-guide.html)：索引张量和稠密格子的语义背景；这里仅用来解释张量头为何还要携带形状，不将其作标签布局依据。
- [属性初始化](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/attribute/attribute_initializer.cpp>)：类型和序列号与实际装载结果如何分开处理。

## 与主核 / AI 的关系

向量列落盘时，在读到第一个浮点值之前给出维度、类型、索引选项和格式版本，是主核设计可借鉴的边界。它可以简化解析，也带来更新已有列协议时维护旧客体的要求。头里的“有向量”或“有图”只是标签；真正接受查询还要核对配置、载荷完整性与图文件是否可复用。AI 检索常见缓存或加载失败后静默换成空索引；对照这里的初始化分支，应明确空结果与其背后文件未装载的区别，不能拿头里的旧统计冒充本次已经重建或装载成功。本页没有以单一字段替换、单纯改名或增加版本整数来保证索引重用的承诺。
