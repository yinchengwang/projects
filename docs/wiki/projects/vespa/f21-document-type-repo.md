---
project: vespa
feature: document-type-repo
title: DocumentTypeRepo：文档类型注册表与按名查找
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/documentmodel/DocumentTypeRepo.java
    symbols: [DocumentTypeRepo, typeById, typeByName, getDocumentType, getTypes, add, LinkedHashMap]
  - path: config-model/src/main/java/com/yahoo/documentmodel/NewDocumentType.java
    symbols: [NewDocumentType, Name, getFullName, getName, getId, hashCode, equals]
  - path: config-model/src/main/java/com/yahoo/documentmodel/DocumentTypeCollection.java
    symbols: [DocumentTypeCollection, getDocumentType, getTypes]
  - path: document/src/vespa/document/repo/i_documenttype_repo.h
    symbols: [IDocumentTypeRepo, getDocumentType]
  - path: document/src/vespa/document/repo/documenttyperepo.h
    symbols: [DocumentTypeRepo, IDocumentTypeRepo, getDocumentType, getDataType, getAnnotationType, forEachDocumentType, getDefaultDocType, findRepo]
  - path: document/src/vespa/document/repo/documenttyperepo.cpp
    symbols: [DocumentTypeRepo, configureDocTypes, ApplyNewDoctypeConfig, findNeeded, createSimpleTypes, createEmptyStructs, fillStructs, fillDocument, addDataTypeRepo, addDefaultDocument, getDocumentType, lookupRepo, inheritDataTypes]
---

# DocumentTypeRepo：文档类型注册表与按名查找

## 先讲个场景

喂入端拿到一条 JSON，里头写着 `{"fields": {...}}` 与一个类型名 `mydoc`。它要做的第一件事不是解析字段值，而是问一句「`mydoc` 是什么类型」——只有拿到类型定义，才知道有哪些字段、每个字段什么数据类型、哪些字段是继承来的。这个「按名字换类型对象」的动作走的就是 `DocumentTypeRepo`。部署期 Java 侧用 `com.yahoo.documentmodel.DocumentTypeRepo` 把每份 `.sd` 声明的类型登记进 `typeByName` 与 `typeById` 两张表；运行期 C++ 侧用 `document::DocumentTypeRepo` 从 `documenttypes.cfg` 重建一份等价的注册表，喂数据、序列化、查询取字段都从它查。同一个逻辑概念在两个进程里各有一份实现，但对外承诺一致：给定类型名或数字 id，返回一个 DocumentType；查不到就返回空，让调用方立刻失败而不是猜一个默认类型。

这里有个容易被文档误导的坑：把同名类型重复登记进 Java 注册表并不会「覆盖旧值」——`add` 方法先检查 `typeByName.containsKey` 与 `typeById.containsKey`，任一命中就抛 `IllegalArgumentException("Document type ... is already registered")`。结论虽然仍是「同名类型的两份声明不会共存」，但机制是拒绝而不是静默替换。这一页把两端注册表的结构、查找路径、构建时序与所有权关系拆开讲，并说明为什么配置变更时换掉的是整个 repo 对象而不是原地改字段。

<figure class="wiki-viz" data-viz="vespa-doctyperepo-slots" data-kind="collection-state" data-title="注册表里按名与按 id 两路映射的槽位状态"></figure>

## 一句话职责

`DocumentTypeRepo` 是一份不可变的文档类型注册表：Java 侧用 `LinkedHashMap<Name, NewDocumentType>` 与 `LinkedHashMap<Integer, NewDocumentType>` 双索引支持按名/按 id 查找并对重复登记抛错，C++ 侧用 `DocumentTypeMap`（id 到 `DataTypeRepo` 的 map）从 `DocumenttypesConfig` 装配出 `DocumentType` 与全套数据类型，向喂入、序列化与查询端提供同一个 `getDocumentType` 契约。

## 机制是什么

### 一个契约，两份实现

Java 侧 `DocumentTypeRepo implements DocumentTypeCollection`，接口 `DocumentTypeCollection` 声明 `getDocumentType(Name)`、`getDocumentType(int)` 与 `getTypes()` 三个方法；`getDocumentType(String name)` 是 Java 类自己加的便捷重载，内部 `new NewDocumentType.Name(name)` 后委托给按 `Name` 的查找。C++ 侧 `DocumentTypeRepo : public IDocumentTypeRepo`，基类只声明一个纯虚 `getDocumentType(std::string_view name) const noexcept`，派生类再额外提供按 `int32_t` 的重载与 `getDataType`、`getAnnotationType`、`forEachDocumentType` 等。两处都用「注册表」这个词，但 Java 那份活在 config-model 的部署模型构建期，C++ 那份活在 document 库里、由节点加载配置后构造。调用方不关心实现在哪，只依赖「按名查类型」这一条稳定契约。

### Java 侧：两张 LinkedHashMap 与一个 Name 键

Java 类只有两个字段：`private final Map<Integer, NewDocumentType> typeById` 与 `private final Map<NewDocumentType.Name, NewDocumentType> typeByName`，都是 `LinkedHashMap`，所以遍历顺序稳定（先注册的先迭代）。`NewDocumentType.Name` 是关键的值对象：它持有 `name` 与 `id` 两个字段，`Name(String name)` 构造时把 id 设为 `name.hashCode()`，`equals` 只比较 name、`hashCode` 也返回 `name.hashCode()`——所以「按名查找」的键语义就是字符串相等，id 只是随名字附带的派生物。`add(NewDocumentType type)` 先用 `type.getFullName()` 查 name 表、再用它 `.getId()` 查 id 表，任一存在就抛「already registered」，通过后 `put` 进两张表并返回 `this`（可链式注册）。`getTypes()` 返回 `typeById.values()`，即全部已注册类型。

### C++ 侧：id 到 DataTypeRepo 的二级结构

C++ `DocumentTypeRepo` 的私有字段是 `std::unique_ptr<internal::DocumentTypeMap> _doc_types` 与 `const DocumentType* _default`。`internal::DocumentTypeMap` 继承 `std::map<int32_t, std::unique_ptr<DataTypeRepo>>`，额外提供 `findRepo(int32_t)`。每个 `DataTypeRepo` 里装着三样东西：`std::unique_ptr<DocumentType> doc_type`、`Repo repo`（数据类型仓库，含 `_id_map`、`_name_map`、`_tensorTypes` 与所有权列表）、`AnnotationTypeRepo annotations`。也就是说注册表不是「名字到类型」一张平表，而是「文档类型 id → 该类型的完整数据空间」的二级结构：拿到文档类型后还能继续按 id 或名字查它内部的数据类型与注解类型。

### 查找：先算 id 命中，失败再线性扫名字

`DocumentTypeRepo::getDocumentType(std::string_view name)` 的实现有两段：先 `findRepo(DocumentType::createId(name))`，若命中且 `rp->doc()->getName() == name` 就直接返回；否则遍历 `_doc_types` 逐一比对 `p->doc()->getName() == name`。为什么要二次扫描？因为 `createId(name)` 算出的 hash id 与实际注册 id 可能不同（例如配置里显式指定了 internalid），所以先走 O(log n) 的 id 快路径，未命中再退到 O(n) 的名字全扫。`getDocumentType(int32_t type_id)` 就简单得多：`findRepo(type_id)`，有则返回 `repo->doc()`，无则 `nullptr`。`_default` 指向构造器里 `addDefaultDocument` 造出的内建 `document` 类型，通过 `getDefaultDocType()` 暴露。查找失败一律返回空指针而不是抛异常——异常留给构建期（配置非法时抛 `IllegalArgumentException`），运行期查询失败交给调用方判断。

### 构建期：一份配置装配出完整类型空间

C++ 有两个构造入口值得区分：`DocumentTypeRepo(const DocumentType&)` 标注「只用于测试」，它先建默认 document 类型再把单个类型包成 `DataTypeRepo` 加进去；`DocumentTypeRepo(const DocumenttypesConfig&)` 才是生产路径——若 `config.documenttype` 为空而 `config.doctype` 非空走新格式 `configureDocTypes`，否则走旧格式 `createAllDocumentTypes` → `addAllDocumentTypesToRepos` → `configureAllRepos`。`configureDocTypes` 构造 `ApplyNewDoctypeConfig` 并调 `apply()`：`findNeeded()` 先收集所有被引用的类型 idx 并检查齐全，随后按 `createSimpleTypes`（原始类型与张量）、`createEmptyStructs`、`initializeDocTypeAndInheritAnnotations`、`createEmptyAnnotationTypes`、`createReferenceTypes`、`createComplexTypes`（循环直到没有进展）、`fillStructs`、`fillDocument`、`fillAnnotationTypes`、`performStructInherit` 的顺序装配。`createComplexTypes` 里若一轮下来 `_needed_idx_set` 大小不再减少就抛「no progress」——这是「配置缺一个被引用类型就整份构建失败」的实现。

<figure class="wiki-viz" data-viz="vespa-doctyperepo-feed-sequence" data-kind="sequence-diagram" data-title="喂入端按名查类型再造文档的往返时序"></figure>

## 数据结构长什么样

### Java 侧字段与键

| 字段 | 类型 | 作用 |
|---|---|---|
| `typeByName` | `Map<NewDocumentType.Name, NewDocumentType>` | 按全名查找，键的 `equals` 只看 name |
| `typeById` | `Map<Integer, NewDocumentType>` | 按数字 id 查找 |
| `Name.name` | `String` | 类型全名，`toString()` 直接返回它 |
| `Name.id` | `int` | `Name(String)` 里取 `name.hashCode()`，也可显式传入 |

`add` 的顺序是先查 name 再查 id：先 `typeByName.containsKey(type.getFullName())`，后 `typeById.containsKey(type.getFullName().getId())`。注意这里 `.getId()` 来自 `NewDocumentType` 自身，而不是从 Name 对象读——两者通常一致，但源码确实分别取值，排查「同名不同 id」时要留意这个细节。`getTypes()` 直接返回 `typeById.values()`，因此遍历顺序是 `LinkedHashMap` 的插入顺序，不是字典序也不是 id 顺序。

`getDocumentType(String)` 这个便捷重载值得一提的是它并非接口方法：`DocumentTypeCollection` 只声明按 `Name` 与按 `int` 两个查找，`getDocumentType(String)` 是 Java 类额外加的一层糖，内部 `new NewDocumentType.Name(name)` 再委托。这意味着调用方若持有的是接口类型，必须自己构造 `Name` 键。Name 作为键的语义完全由 `equals`/`hashCode` 决定，两者都只认 `name` 字符串，id 是附加信息——这保证了「按名查找」不会被 id 差异干扰。

### 两端结构的对照

把 Java 与 C++ 两端摊在一起看，能看清「同一份注册、两种实现」的分寸。Java 侧是两张平表：`name → type` 与 `id → type`，类型对象同时被两张表指向；C++ 侧是一张主键为 id 的 map，值里再嵌一个完整的类型空间（doc_type + 数据类型仓库 + 注解仓库），按名查找要走「算 hash id + 二次比对」的回退路径。Java 侧用 `LinkedHashMap` 保证迭代顺序稳定，C++ 侧用 `std::map` 保证按 id 有序——两者都选了有序容器，但排序的键不同。共同点是：一旦建成，同名类型只有一份，外部只能通过查找取得对象，不能原地增添第二份声明。

### C++ 侧 repo 的层级

`DocumentTypeMap` 是 `map<int32_t, unique_ptr<DataTypeRepo>>`；`DataTypeRepo::doc()` 返回 `doc_type.get()`；`Repo` 内部 `_id_map` 与 `_name_map` 都是 `vespalib::hash_map`，分别按 id 与名字索引同一个 `DataType*`；`addDataType(const DataType&)` 遇到同 id 已存在时，若类型相等且名字相同就返回 false 视作合法重定义，否则抛「Redefinition of data type」。`addDataType(unique_ptr<T>)` 只在前者返回 true 时把所有权移入 `_owned_types`——所以 repo 对自己创建的类型负责释放，对外部传入的 `DocumentType` 只存裸指针。

### 不可变性与替换路径

C++ 类显式 `DocumentTypeRepo(const DocumentTypeRepo&) = delete` 与 `operator= = delete`，没有拷贝/赋值；字段是 `unique_ptr<DocumentTypeMap>`，构造后没有任何修改注册表的方法。这与 Java 侧可变的 `add` 形成对照。测试代码里普遍用 `std::shared_ptr<const DocumentTypeRepo>` 持有它（如 `document/src/tests/documentcalculatortestcase.cpp` 的 `getRepo()` 与 `fieldpathupdatetestcase.cpp` 的 `_repo`），因此配置变更时上层换掉的是指向新 repo 的共享指针，而不是在原对象上增删类型——这正是「整体换掉注册表」的技术含义：消费者拿到的是一份稳定快照。

## 怎么实现的

### 第一步：部署期把 .sd 类型登记进 Java 注册表

`DocumentModelBuilder` 在处理文档引用时调 `model.getDocumentManager().getDocumentType(name)` 按名取已登记的类型，找不到就报错；`NewDocumentType` 的 `getReferenceDataType()` 还会为自身懒造一个 `NewDocumentReferenceDataType` 供引用字段使用。Java 注册表的写入方在部署模型构建链上：每解析出一份文档类型，就以 `add(type)` 登记进双表。`Name(String)` 把名字的 `hashCode()` 当默认 id，所以只要名字相同、同名类型的两份声明就会在 `add` 的 `containsKey` 检查处抛错——不会静默覆盖，也不会出现两份同 id 的类型共存。

### 第二步：配置导出成 documenttypes.cfg

部署期把 Java 模型的类型定义导出为 `DocumenttypesConfig`，再由 `DerivedConfiguration.exportDocuments(DocumenttypesConfig.Builder, String)` 写成 `documenttypes.cfg`。这份配置就是两端注册表之间的唯一桥梁：Java 侧的对象不会跨进程传递，节点拿到的是 cfg 文本，再在本地 C++ 进程里重建一份等价注册表。这也解释了为什么「喂数据、序列化与查询共用同一份注册」——它们共用的是同一份 cfg 派生出的同一份 C++ 快照，而不是各自去读 `.sd`。

### 第三步：节点启动按配置重建 C++ 注册表

`DocumentTypeRepo(const DocumenttypesConfig&)` 检查 `config.documenttype` 与 `config.doctype` 哪一套非空，分别走新旧两条装配路径。先执行 `addDefaultDocument(*_doc_types)` 造出内建 `document` 类型并记入 `_default`——它是所有类型的隐式基类，不来自用户配置。新格式的 `ApplyNewDoctypeConfig` 先用 `findNeeded()` 把配置里出现的 doc idx、struct idx、字段 type idx、数组元素 idx、map 键/值 idx 全部登记为「必需」，再分多轮 `createComplexTypes()`：每轮试着为所有还没建出的复杂类型构造对象，若一轮结束 `_needed_idx_set` 大小不变就抛「no progress」。这种「先收集依赖、多轮推进、无进展即失败」的装配顺序保证引用到的类型必须齐全，否则整份配置构建失败，不会得到半初始化的注册表。

### 第四步：继承与注解在装配中补齐

`ApplyNewDoctypeConfig::initializeDocTypeAndInheritAnnotations` 先按 `docT.contentstruct` 找到内容 struct（找不到抛「missing content struct」），造出 `DocumentType(name, internalid, struct)`；再对每个 `inherits` 条目用 `_made_types[inherit.idx]` 找父类型、用 `_output.findRepo(...)` 找父 repo，把父的 `repo` 与 `annotations` 继承进来。`performStructInherit` 对 struct 的继承做同样的字段合并。`addFieldSet` 把配置里的 fieldsets 写进 `DocumentType::addFieldSet`，`add_imported_fields` 把导入字段名写进 `doc_type`。至此，一份类型定义不再是扁平的名字→对象，而是带继承、字段集合与导入字段的完整类型空间。

### 第五步：查找失败与构建失败的职责分工

构建期遇到的重定义、缺失类型、未知 datatype 都抛 `IllegalArgumentException`——`addDataTypeRepo` 遇到同 id 已存在抛「Trying to redefine a document type.」，`lookupRepo` 找不到抛「Unable to find document type %d.」。运行期 `getDocumentType` 返回 `nullptr`，`getDataType`/`getAnnotationType` 同样返回空。这个分工很关键：配置错误在启动时就炸掉，避免节点带着残缺注册表对外服务；运行期喂入一个不存在的类型名则是可预期的失败，由调用方决定报错还是丢弃文档。任何把注册失败降级为警告的改动都会破坏「类型定义唯一」这条底线。

回看五步：Java 部署期登记 → 导出 cfg → C++ 启动重建 → 继承与注解补齐 → 查找/构建分层报错。`DocumentTypeRepo` 的本质是「把一份类型定义的承诺在两端各实例化一次，且都保证同名类型只有一份」。

## 一次操作里数据怎么变

拿喂入一条 `mydoc` 文档走一遍。第一步，喂入端持有 `const DocumentTypeRepo&`，调 `getDocumentType("mydoc")`：内部先 `DocumentType::createId("mydoc")` 得一个 id，`findRepo(id)` 若命中且名字相符就直接拿到 `DocumentType*`；若 id 不命中（比如配置里给 `mydoc` 指定了别的 internalid）就线性扫 `_doc_types`，比对 `p->doc()->getName()`。第二步，拿到的 `DocumentType*` 用来构造或校验文档：按名字找字段时走 `doc_type->getField(name)`，字段类型若需要更细的定义，再调 `repo.getDataType(*doc_type, id_or_name)`——它先 `findRepo(doc_type.getId())` 定位到该类型的 `DataTypeRepo`，再在其 `Repo` 里 `lookup(id)` 或 `lookup(name)`。第三步，注解类型同理走 `getAnnotationType(*doc_type, id)`。

若传进来的名字是 `unknown`：两段查找都落空，`getDocumentType` 返回 `nullptr`。调用方不能继续取字段——正确做法是立刻报「未知文档类型」并拒绝这条喂入。这就是为什么「注册表缺失会让整条喂入链断掉」：类型对象是文档解析的前置条件，没有它连字段列表都无法确定，序列化更无从谈起。

另一个场景是配置变更。节点加载一份新的 `documenttypes.cfg`，构造一个新的 `DocumentTypeRepo`（旧对象不可拷贝也不开放修改），随后把持有它的 `shared_ptr<const DocumentTypeRepo>` 整体换掉。正在使用旧快照的请求继续按旧类型定义完成，新请求看到新定义——不需要给注册表加锁，也不需要逐个类型对象做原地更新。这里体现的是「不可变快照 + 整体替换」对并发读的友好性，与 Java 侧可变 `add` 的部署期用法形成清晰分界。

最后看一次查找失败的完整后果。假设喂入代码跳过取类型这步，直接按字段名硬造 `FieldValue` 并塞进文档：由于没有类型对象提供字段清单，它无法判断 `unknown_field` 是否属于 `mydoc`；序列化时 `Document` 按自身携带的 `DocumentType` 写字段 id，缺失的定义会让写入端与读取端对同一段字节做出不同解释。相反，走标准路径的喂入在 `getDocumentType` 返回 `nullptr` 那一刻就停下，错误定位在「类型名拼错或没部署对应 schema」这一步，而不是扩散到后面的字段校验与落盘。把类型解析放在整条链的最前面，并用空返回值作为硬失败信号，正是这段时序要传达的操作纪律：宁可第一步就断，也不要带着不完整的类型定义往下走。

## 关键取舍

**双索引 vs 单表。** Java 侧同时维护 name 与 id 两张 map，用空间换两种查找路径；C++ 侧用 id 作主键、`getDocumentType(name)` 先算 hash id 再退化为线性扫描，省掉一张 name 表。代价是后者的按名查找最坏 O(n)，好处是配置里显式 id 与名字 hash 不一致时仍能正确命中。

**构建期抛错 vs 运行期返回空。** 配置里的重定义与缺失依赖一律在构造期抛异常，运行期查不到类型则返回空指针。这让「类型定义非法」成为部署/启动问题而不是线上偶发问题，代价是构建顺序复杂（`findNeeded` + 多轮 `createComplexTypes` + `no progress` 检查）。

**不可变快照 vs 可变注册表。** C++ repo 禁拷贝、构造后不可改，靠上层换共享指针实现整体替换；Java repo 暴露 `add` 供部署期链式注册。两端职责不同：一个在稳定运行的节点上服务并发读，一个在单线程构建期收集声明，因此许可的修改窗口也不同。

## 边界与常见误解

- **误解一：重复注册同名类型会覆盖旧对象。** 不会。Java `add` 用 `containsKey` 检查 name 与 id，命中就抛「Document type ... is already registered」；C++ `addDataTypeRepo` 遇到同 id 也抛「Trying to redefine a document type.」。
- **误解二：`getDocumentType(name)` 只做一次 hash 查表。** 不对。C++ 先 `findRepo(DocumentType::createId(name))`，还要校验 `getName() == name`，否则线性扫所有类型——这是为配置里显式 internalid 准备的回退路径。
- **误解三：注册表查不到类型会抛异常。** 运行期不会。`getDocumentType` 返回 `nullptr`；抛异常的是构建期遇到非法配置（重定义、缺失依赖、未知 datatype）。
- **误解四：`Name` 的 id 是全局唯一分配。** 不是。`Name(String)` 直接取 `name.hashCode()`，只按 name 判等；配置里的 internalid 是另一套值，可能与之不同。
- **误解五：Java 与 C++ 的 DocumentTypeRepo 是同一个类跨语言绑定。** 不是。两者分处 config-model 与 document 库，通过 `documenttypes.cfg` 间接同步，没有跨进程对象传递。
- **误解六：C++ repo 可以拷贝一份再改。** 不能。拷贝构造与赋值都被 `= delete`，`_doc_types` 是 `unique_ptr`；配置变更靠换掉 `shared_ptr<const DocumentTypeRepo>` 实现。
- **误解七：`getTypes()` 返回按名字排序的类型。** 不是。Java 返回 `typeById.values()`，而 `typeById` 是 `LinkedHashMap`，迭代顺序是注册顺序而非字典序。
- **误解八：`_default` 来自配置里第一个文档类型。** 不是。它由 `addDefaultDocument` 在构造器里创建的内建 `document` 类型，与用户配置里的类型无关。
- **误解九：类型对象持有注册表的反向引用，换 repo 要逐个通知类型。** 不会。`DocumentType` 只有字段、继承与 fieldsets，没有指回 `DocumentTypeRepo` 的指针；上层换掉 `shared_ptr<const DocumentTypeRepo>` 即可整体替换，旧请求继续用旧快照。
- **误解十：C++ 的 `addDataType` 对同 id 重定义一律报错。** 分情况。传入同一类型且名字也相同时返回 `false` 视作合法重定义（例如继承时复用父结构），只有类型不等或名字不同才抛「Redefinition of data type」。

## 源码落点

<figure class="wiki-viz" data-viz="vespa-doctyperepo-relations" data-kind="graph-relate" data-title="注册表单向持有类型对象而类型不反向依赖注册表"></figure>

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/documentmodel/DocumentTypeRepo.java` | `DocumentTypeRepo`、`typeByName`、`typeById`、`add`、`getDocumentType` | 部署期双表注册与查名查 id |
| `config-model/src/main/java/com/yahoo/documentmodel/NewDocumentType.java` | `NewDocumentType`、`Name`、`getFullName`、`hashCode`、`equals` | 类型对象与按名判等的键 |
| `config-model/src/main/java/com/yahoo/documentmodel/DocumentTypeCollection.java` | `DocumentTypeCollection`、`getTypes` | 注册表的接口契约 |
| `document/src/vespa/document/repo/i_documenttype_repo.h` | `IDocumentTypeRepo`、`getDocumentType` | C++ 侧对外的最小接口 |
| `document/src/vespa/document/repo/documenttyperepo.h` | `DocumentTypeRepo`、`findRepo`、`getDefaultDocType` | C++ 注册表的字段与公开方法 |
| `document/src/vespa/document/repo/documenttyperepo.cpp` | `ApplyNewDoctypeConfig`、`findNeeded`、`configureDocTypes`、`addDataTypeRepo` | 从配置装配类型空间 |

## 参考

- [Vespa 官方文档：文档类型与 documenttypes.cfg](https://docs.vespa.ai/en/reference/document-types.html)
- [Vespa 源码仓库：DocumentTypeRepo.java](https://github.com/vespa-engine/vespa/blob/master/config-model/src/main/java/com/yahoo/documentmodel/DocumentTypeRepo.java)
- [Vespa 源码仓库：documenttyperepo.cpp](https://github.com/vespa-engine/vespa/blob/master/document/src/vespa/document/repo/documenttyperepo.cpp)

## 与主核 / AI 的关系

**与主核的关系**：`DocumentTypeRepo` 相当于主核的 catalog——把「类型名」解析成「字段与类型的定义」，并给读写路径提供同一个快照。主核值得借鉴的是 C++ 侧的「不可变快照 + 整体替换」：类型定义变更不需要对并发读者加锁，而 Java 侧用 `containsKey` 在部署期拦住重复定义，相当于主核在建 catalog 时拒绝同名关系重复创建。

**与 AI 工程的关系**：给 agent 生成喂入代码时，最容易漏掉的一步正是「先按类型名取 DocumentType，再造文档」。三条可迁移纪律：其一，把名字解析做成显式的前置步骤，查不到就硬失败，不猜默认类型；其二，把注册表的「构建期校验」与「运行期查找」分开——非法定义启动时炸，未知名字运行期返回空交由调用方处理；其三，若系统需要在线换定义，优先用不可变快照整体替换而不是原地修改，让并发读者天然安全。
