---
project: weaviate
feature: graphql-reference-nested-expansion
page_type: feature
schema_version: 2
refs:
  - path: adapters/handlers/graphql/local/get/class_builder.go
    symbols: [classBuilder, classObject]
  - path: adapters/handlers/graphql/local/get/class_builder_references.go
    symbols: [referenceField, makeResolveRefField, makeResolveClassUnionType]
  - path: adapters/handlers/graphql/local/get/class_builder_nested.go
    symbols: [nestedField, parseNestedProperties]
  - path: adapters/handlers/graphql/local/get/class_builder_fields.go
    symbols: [extractProperties, extractInlineFragment, extractFragmentSpread, resolveGet]
  - path: entities/search/select_property.go
    symbols: [SelectProperty, SelectClass, SelectProperties, Indexed]
  - path: usecases/traverser/traverser_get.go
    symbols: [GetClass, probeForRefDepthLimit]
  - path: adapters/repos/db/search.go
    symbols: [Search, ResolveReferences]
  - path: adapters/repos/db/crud.go
    symbols: [MultiGet]
  - path: adapters/repos/db/refcache/cacher.go
    symbols: [Cacher, Build, findJobsFromResponse, dedupJobList, fetchJobs, parseAndStore, storeResults]
  - path: adapters/repos/db/refcache/resolver.go
    symbols: [Resolver, Do, parseObjects, parseSchema, parseRefs, resolveRef]
---

# 引用与嵌套展开：选择子树、按层取数和结果回填

## 先讲个场景

维护手册有标题、正文和一组 `parts` 链接，每个链接指向作者，作者又有所属部门。前端列表只取手册标题和每个作者的姓名、部门编码；它不需要正文、作者简介或部门其他属性。若先带回路标再让客户端逐个发请求，一次批次可能拖成一串请求；若把被引用的完整记录一股脑复制进手册，对象又会重复且越来越臃肿。这里需要同时表达两件事：要沿哪条路径取何字段，以及如何把多个起点访问到的对象装配回多层结果。

本页把“引用展开”拆成三个不同的视图。GraphQL 查询表达可选的类和字段；解析得到的 `SelectProperties` / `SelectClass` 子树记下用户沿哪条引用路径继续；`refcache.Resolver` 和 `Cacher` 负责比对这些路径、按层取回候选并形成 `LocalRef`。对象中的普通嵌套值 `object` 或 `object[]` 是另一种值形状，其内部没有独立被引用实体的标识，不应以此替代本页的交叉引用链。读完这条路径，也能判断“同一查询内不重复查”实际省在哪一层，为什么多个类、分片和多层路径仍可能产生多次存储调用。

## 一句话职责

`referenceField` 把引用属性公布为 GraphQL union 列表，`extractProperties` 把内联片段或具名片段解析为带目标类、子字段和附加选项的 `SelectClass`；查询端完成后，`DB.ResolveReferences` 建本次请求的作用域 `Cacher` / `Resolver`，按层收集并批量取引用，再用选中的子树形成嵌套结果。它不把引用双边表当成对象内容，也不负责复制被引用对象的存储记录或把所有级联更新变成事务。

## 机制是什么

### 先有足够的类型，再能问清单条路径

查询包含手册的 `parts`，而每条连接可能指向不同类，比如作者或外部目录。`classBuilder` 扫描类时，`classField` 调 `classObject` 并记录 `knownClasses`。`referenceField` 会根据该属性的目标类构造 union，再把已知对象类型取出来构成结果列表。因为字段可能有多个类，请求需要 `... on 作者` 这样的片段才能写其专属字段；没有目标条件或结构与实际类型不符，就不能假定所有对象都提供同一组属性。

`extractInlineFragment` 和 `extractFragmentSpread` 两种入口最终都调用 `extractProperties`，但其目标类名的来源不同：前者从内联片段的类型条件验证，后者从片段定义中找类型。后者源码明确借助片段所在源文本和命名来提取类名，这属于实际协议的适配约束，不能想当然认为任何 GraphQL 写法都产生同样的内部计划。提取结果通过 `SelectClass` 保存，形式一致的命名片段带来共享定义，但本页不把其书写便利当成分片之间的网络请求优化。

### 子选择树是递归结构，但不是顺便执行

每个 `SelectProperty` 主要保留字段名、`Refs`（多个引用的候选目标及子选择）、`Props`（用于对象型嵌套的字段选择）与类型旗标。`SelectClass` 有目标 `ClassName`、`RefProperties` 和 `AdditionalProperties`。递归发生在抽取时，例如作者的 `RefProperties` 里又有部门；这也意味着粒度在“某条引用字段下针对某类的片段”处，而不是整个类只有一份全局属性清单。索引构造 `Indexed` 时保留同名属性第一次出现，供重复匹配使用，不能把读取索引当作推理并删除整个树中所有同字段结果。

`resolveGet` 在抽取后授权所选字段，随后把 `properties` 放进 `GetParams`；`Traverser.GetClass` 用 `probeForRefDepthLimit` 查选中的引用链深度，超过配置便报错。它不按链接对象的真实循环次数猜深度，也不对所有普通属性应用同一种递归规则。到数据库这一步，计划中尚未访问的实体仍只是结构化选择；此时没有在图里穷尽所有未来结果。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="p41-ref-plan-tree" data-kind="tree-ops" data-title="查询片段怎样成为嵌套引用选择"></figure>

拿一个缩短的结构来看：`SelectProperty{Name: "parts", Refs: [{ClassName: "作者", RefProperties: [{Name: "name"}, {Name: "unit", Refs: [{ClassName: "部门", RefProperties: [{Name: "code"}]}]}], AdditionalProperties: {…}}]}`。这个示意仅描述结构关系。`parts` 到作者、作者 `unit` 到部门，每一步都还有一层目标类；而 `name`、`code` 是叶字段。它对应 GraphQL 片段路径，不能当作已有 `Schema` 的最终内容；若把 `SelectProperty` 简单理解成列名列表，便看不到为什么同名属性在不同父类型里要有不同处理。

| 表示层 | 字段或组件 | 说明与实际范围 |
| --- | --- | --- |
| 根筛选和投影 | `GetParams.Properties` 与 `AdditionalProperties` | 由请求端选中；分类、过滤和分页负责找出起点，`Properties` 描述回传哪些东西 |
| 引用选择分支 | `SelectClass.ClassName`、`RefProperties`、`AdditionalProperties` | 每条分支规定目标类型、后代选择与向量等附加字段；多个目标暂不能凭引用值的类名预先剪掉 |
| 缓存键与作业 | `multi.Identifier`：类名和对象 ID；`cacherJob` 加上选择树及完成标识 | 一个键可对应多条历史任务，但存储映射以类名和 ID 保存结果；它不是用户业务主键的重新格式 |
| 取回的值 | `models.MultipleRef` 经解析变 `search.LocalRef`，`Fields` 承载已填内容 | 不能与尚未解析的引用直接当成同一种值；解析结果可以递归持有其他引用对象 |
| 最终类型信息 | `Fields` 的 `__refClassType`、`__refClassName`，由 `makeResolveRefField` 补充 | 帮助 union 选型，不能据此认定 GraphQL 片段定义自动转成持久属性 |

`Cacher` 还持有 `store map[multi.Identifier]search.Result`、`jobs []cacherJob` 及 `jobIdx`，并带请求的 `tenant`、附加投影、`groupByIdx` 和并发锁。`resolveRef` 需要组合历史与选择路径，`parseRefs` 遇到多个类型时要分别处理各分支。缓存是在本次解析请求中建立并用于回填的集合，与数据库索引、长期向量缓存不是同一角色。它不会把每一条引用链路一次性全部物化；对象被取到后，再按已选路径识别下一层待办。

最终填出的对象与缓存里的对象在用途上也不同。`search.Result` 有类名、ID、属性映射和附加信息；`search.LocalRef` 则有类型名和一组字段，调用者读取它时便处在 GraphQL 对象的输出层。前者的 ID 帮助确认能否用来填充这个引用，后者完成按目标类和字段填槽；它不是把目标对象重新提交给索引。解析可以改变给最终用户看的嵌套关系，却不会因此多建一个集合、改掉引用记录或失去原来的对象身份。当 `Fields` 内还有下级引用，这些层次会通过同样的局部结构继续表达出来。

## 怎么实现的

### 从片段到针对类名的任务

在解析请求时，`extractProperties` 见到 `parts` 这样的列表字段，就把它与未选中的属性区别开。遇 `*ast.InlineFragment`，调用 `extractInlineFragment`；具名片段的分支另走 `extractFragmentSpread`。两者读出类名、子字段和附加信息后构造 `SelectClass`，追加到属性的 `Refs`。后续字段抽取继续处理嵌套分支，能用的类名也通过 `classBuilder` 的建树阶段明确。解析出的结构既让读取端知道哪些叶子有价值，也帮助回填时把同名普通属性放在对应的父分支下。

片段不是被直接“打印进一条连接查询语句”。`extractProperties` 的职责就是转成内部选择，在之后 `resolveGet` 里还要做各个属性的授权。某些写法在树的构建与参数验证时就已经被类型系统、权限或格式拒绝；走到引用补全层，并不等于对任何目标都无须再验证形状。不同阶段的失败对象不同，诊断时不能把所有嵌套读取报错归为找不到对象。

### 从根结果生成本层引用作业

`Explorer.GetClass` 将根请求交给检索器，`DB.Search` 在整理分页后的结果后调用 `DB.ResolveReferences`。`ResolveReferences` 对分组请求与普通请求选不同的 resolver 构造方式，再调用 `Do`。此处缓存是新请求中的对象，不是来自上一请求的全局缓存；跟进相同引用路径时，也需复用它在这个请求对外交换的规则。

`Cacher.Build` 先把 `additional`、`groupByIdx` 放好，然后执行 `findJobsFromResponse`。根层先对 `properties.Indexed()` 索引一次，用已解析但未展开的 `models.MultipleRef` 判断哪些属性含有引用。若属性名字与选择分支匹配，`parseSchemaMap` 遍历引用目标分支，解析 beacon，记录类与 ID 及该分支下的 `RefProperties`。不是所有出现在存储对象里的引用都会查，只有被选为展开的位置才会接下相应作业。

作业可能会重复。`dedupJobList` 对比已完成和正在计划的类与 ID，已经完成的条目不作为待取任务重复加入。这个机制不是把内层取数安排在 GraphQL 解析器里乱序重复调用，而是在每轮读取之前处理候选集合。源码注释指出，循环引用使一个 ID 在已完成的作业中有记录，之后不能因新路径再次读取；那不代表每个路径的订阅会被删掉，回填时仍会按所需路径处理共同命中的对象。

### 多标识批量读取与实际请求边界

`fetchJobs` 把未完成作业的 `si` 组成 MultiGet 查询数组。`DB.MultiGet` 逐项保存 `OriginalPosition`，按类名归到索引队列，再调用 `index.multiObjectByID`；此时返回对象的顺序应与待办顺序对应。索引内部继续按分片分组；对应本地分片时调用 `MultiObjectByID`，远端则走专门的远端读取函数。一个层级的任务可能在多个索引或分片各形成调用，所以本页的“批读”不等于一个网络请求包揽整个深层查询。

`Index.multiObjectByID` 经 `ResolveShardByObjectID` 确定分片，再按分片组发批。单分片路径的 `MultiObjectByID` 与跨节点路径结果要按原位置组装。DB 再按原始顺序回填结果，每项非空对象转成 `search.Result`，并把类名与 ID 保留给请求级缓存核对。多租户要由 `tenant` 约束目标索引读取，非空分片查询和不同边界的读取不是仅靠 ID 字符串决定同一范围；节点之间的结果元数据与对象标识也是后续验证的一部分。

### 一个完成标记，为什么会有下一批

`fetchJobs` 得到结果后交 `parseAndStore`。这个函数先把已启动作业标完成，再过滤掉没有 ID 的响应进入下一轮 `Build`，此次传 `properties=nil`。这个参数说明条目已经很具体，不能再假定根查询对下层都相同。当 `properties` 为 nil，`ReplaceInitialPropertiesWithSpecific` 用当前对象的类与 ID 查找所属作业，取原来的 `SelectProperties`；每条子任务携带它自己的后代选择。

下一轮仍会执行 `findJobsFromResponse`、去重、Fetch，不过 `parseAdditionalGroup` 或树的路径遍历使结果能继续找到更深的引用。第一轮作者返回中如果选有 `unit`，就产生部门级待办；如果作者对象没有选底层字段或值已解析为普通标量，则不产生新的引用任务。`parseAndStore` 把本轮非空结果按类与 ID 存进 `store` 后退出；在循环引用和已经完整订阅的情形下，下一轮没有额外未完成任务，递归即停止。这一退出条件依靠作业状态，而不是靠递归调用栈中“已经出现过”的粗略禁止访问。

### 回填：重现路径、挑类型、避免伪造结果

缓存完成取数后，`Resolver.Do` 才 `parseObjects`。`parseObject` 对每个根对象遍历字段，若当前字段是 `models.MultipleRef` 并且查询有对应选择分支才继续；`parseRefs` 按 `SelectClass` 逐一调用 `resolveRefs`。同一条边在 GraphQL 中可能对应多个 union 分支，因此一个实际对象在错误类分支不会拿来填充，正确分支才可使它出现。

`resolveRef` 重新解析原生 beacon，把目标 ID 与当前分支的期望类组合成缓存键。若查不到，返回空指针，被上一层跳过；源码在这里提醒可能存在已经删除的对象或类型不匹配。权限、分片或其他读取错误可能在更早已经返回，不能说所有异常都静默消失。若命中，则把结果类名记为 `LocalRef.Class`，`Fields` 为对象 `Schema` 的子字段，继续用该分支的 `innerIdx` 解析下层引用；新一层可通过 `cacher.Get` 返回已读结果，不需要再发一轮取数。`parseRefs` 把各类型分支的 `LocalRef` 合并到这条属性的输出数组。回填可以保留空数组或按协议处理空导航，它们与伪造一条合法引用不同。

### 每一层的附加字段与 union 边界

`resolveRef` 输出对象若选择原始 `vector`，把 `res.Vector` 写入 `Fields["vector"]`；选 `Vectors` 时按名字构造映射，也可以取创建时间和更新时间。`Explorer` 后来将这些信息有限地映射为嵌套 `LocalRef` 的 `_additional`，例如 ID、原始向量、指定槽及时间，它不把父文档的分数、距离或所有模块字段无差别复制给孩子。更深的子对象会继续按自身选择解析，因此向量和引用元数据必须按层的父对象区分。普通附加控制与嵌套子选择不会因为一个共同的 GraphQL 符号就变成同一次取值。

实际 GraphQL 回填时，`makeResolveRefField` 遇到 `search.LocalRef` 就把 `__refClassType` 与 `__refClassName` 放入它的 `Fields`，由 `makeResolveClassUnionType` 把本地类型选回 `knownClasses`。这是内部用来辅助输出类型的信息，不等同于业务属性。`referenceField` 的 `dataTypeClasses` 会附上 `Beacon` 用于无法合适解析的导航形态；而 `extractInlineFragment` 的源码明确拒绝直接以 `Beacon` 为类型的引用分支，不能把这一枚举描述成任意引用都可按此类型深查。

### 普通对象嵌套并不把存储关系变平

`nestedField` 对 `object` 或 `object[]` 类型调用 `parseNestedProperties`，按 `NestedProperties` 递归建 GraphQL 输出对象与 `_Name` 等类型名。此字段的值从属父对象，不存在本页的 `MultiGet` 按 ID 补全这条必经路径。`SelectProperty.Props` 用于该形状，而 `Refs` 是跨对象的引用选择；同属展开查询，但不能把无 beacon 的内部属性值也当一套可任意跨租户追查的引用。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="p41-ref-layer-roundtrip" data-kind="sequence-diagram" data-title="取数、缓存与回填在请求中的分工"></figure>

先假定手册命中三条 connection：其中两条都指向同一位作者，第三条指向另一位；两位作者都选了下属部门编码。用户在查询里只要标题与这些引用字段，不要求查询结果改变被引用对象的原存储。

1. **根查询完成后仍有未解析的引用。** 起点对象里保存的是带类目的 `MultipleRef`。`Cacher.Build` 识别这三条连接并解析成任务；同一作者的两个标识会缩减为一个待办。另一位作者是另一个标识，不能因为同属作者类就并成一条。查询权限、深度与类型投影在更早阶段已设定，这里不是在遍历整个类复制数据。
2. **本轮传回的作者结果暂存并继续找下层。** `MultiGet` 按分片取回可命中的作者，`search.Result` 里已有的普通字段和尚未解析的部门引用被收进 `store`。`parseAndStore` 把第二层引用按同一机制展开，下一轮处理部门，本次范围有部门结果可用之后返回。若对象识别不中、读取失败或空，不得用占位作者代替，结果和错误以实际调用边界回报。
3. **回到根级逐条形成输出。** 根第一个作者记号和第二个记号都用同一条已取回的作者数据填写各自选择，第三条指向另一位，形成另一个 `LocalRef`。嵌在其下的是部门 `LocalRef`；若只问 `name`，就只在该分支呈现所问内容。这里展示的是一种取值关系，不主张所有实现只能返回一份被共享的 `Fields` 对象，也不能假定每次填回的同一个 map 都可被任意修改而不影响另一个引用位置。
4. **最终交给 GraphQL 而不是存储原生字典。** 每个 `LocalRef` 以目标类名选择相应的 GraphQL 对象类型，按分支字段填充结果。取回的不同层次字段可分别看，缓存也在请求完成后不再作为长期承诺保留。下一次独立查询返回什么，仍由那个查询的范围及数据状态决定；这次读取没有让另一个对象永久持有作者的全部字段。

## 关键取舍

- **按字段和类型范围展开，避免全图复制。** 选择树只保证目标分支需要的数据被补全，而不把没有被选的叶子全部读回。代价是服务端要保存路径、解析片段并在回填时按类型对照，查询写得更深也增加解释和校验负担。
- **按层批量、请求内复用，避免每条连接各自发起读取。** 同一层的多个目标可以共享一次后端批处理，多个路径指向同一作者可以复用结果，循环引用也可正常收敛。代价是结果不再是最简单的单次后端操作，复杂场景可能按层、按索引或分片仍发出多批；读结果并非全局一致性快照。
- **缓存的读取边界与最终输出边界分开。** `Cacher.Get` 按目标类与 ID 验明可用结果，回填时按引用分支与目标类型筛选。查不到时忽略来适应多类过滤与读取期间变化，但也意味着单凭空数组无法区分所有原因，应关联读写错误、数据状态和观测。
- **以明确的类型分支表达引用。** union 和 `LocalRef` 能承载实际类与字段关系，不把“引用了一些东西”当成任意取所有字段。没有按 GraphQL schema 规范选择的类型不能拿另一类的字段来拼接；多态展示需要专门解释，不能同等对待未知字段。

## 边界与常见误解

**清单说“递归拼展开计划统一发分片”，要保留两层精度。** `extractProperties` 确实递归构造类名敏感的 `SelectProperties`，而取数期间 `Cacher.Build` 也是递归的；但递归并不表示只做一次调用。`DB.MultiGet` 按索引、`Index.multiObjectByID` 按分片、远端分片另有远端调用，层与层之间还要等返回后再扫下层引用。按层“一批”的源码意图也不是所有节点都恰好只有一次请求的保证。

**缓存命中的是已取回结果，不是凭空拼接整份手册。** `dedupJobList` 去除重复待办，`storeResults` 把共享作者和它的下级读到本次缓存。`dedupJobList` 在再次收集低层作业时也保留完成标识，循环引用不会无限重读。引用位置仍要逐个在最终结构里出现，不同上下文的子路径可产生多份结果分支，同一 ID 并非只能对应一个最终字段用法。具体详情以 [Cacher.Build](<../../../D:/opensource-repos/vector/weaviate/adapters/repos/db/refcache/cacher.go>) 的注释和实现为准，而不只看注释中的“一个 MultiGet”。

**递归按的是被引用对象及其选择，而不按页面层级命名。** 根手册、作者、部门都是可存储的对象；前者里的列表连接不要求同一次查询的根类和每个后代有同样属性。若部门没有选 `code`，只有选中了其他层的字段，就无法因预想到了这个字段而自动补全。回填是预先验明各分支的取法与实际目标类，再填入已有值。

**对象的嵌套结构与图中的引用路径不是一回事。** `object` 和 `object[]` 可以有 `Props` 的嵌套输出，但它们不是本页要按 ID 批量补全的外部引用；没有看到一条 `MultiRef` 却看到多层对象也不应推断引用缓存损坏。两种都使用 GraphQL 形式表达层次，但取数来源、类型和生命周期不同。模块参数与复杂查询类型还会另找图与片段解释，不能把所有递归都归入 refcache。

**引用目标不稳定，不等于所有缺项都是异常。** `resolveRef` 在缓存无命中时忽略该情况，`DB.MultiGet` 在索引正在删除等情形的某些代码路径也有其处理；但真实的网络、权限、分片校验或授权失败仍可在别处返回错误。`NoProps` 为真则在 `DB.ResolveReferences` 提前跳过引用读取，这是选择上没有需要，不应用它来反推线上必然恒为成功的完整性承诺。

## 源码落点

- 字段类型和片段：[类构建器主路径](<../../../D:/opensource-repos/vector/weaviate/adapters/handlers/graphql/local/get/class_builder.go>)的 `classObject`；[引用输出](<../../../D:/opensource-repos/vector/weaviate/adapters/handlers/graphql/local/get/class_builder_references.go>)的 `referenceField`、`makeResolveRefField`、`makeResolveClassUnionType`；[内部嵌套类型](<../../../D:/opensource-repos/vector/weaviate/adapters/handlers/graphql/local/get/class_builder_nested.go>)的 `parseNestedProperties`。
- 查询对象和限制：[字段与片段抽取](<../../../D:/opensource-repos/vector/weaviate/adapters/handlers/graphql/local/get/class_builder_fields.go>)的 `extractProperties`、`extractInlineFragment`、`extractFragmentSpread`；[选择结构](<../../../D:/opensource-repos/vector/weaviate/entities/search/select_property.go>)的 `SelectProperty`、`SelectClass`；[查询入口](<../../../D:/opensource-repos/vector/weaviate/usecases/traverser/traverser_get.go>)的 `probeForRefDepthLimit`。
- 组合调用与缓存：[数据库检索](<../../../D:/opensource-repos/vector/weaviate/adapters/repos/db/search.go>)的 `Search`、`ResolveReferences`；[批量读取入口](<../../../D:/opensource-repos/vector/weaviate/adapters/repos/db/crud.go>)的 `MultiGet`；[缓存调度](<../../../D:/opensource-repos/vector/weaviate/adapters/repos/db/refcache/cacher.go>)的 `Build`、`dedupJobList`、`fetchJobs`、`parseAndStore`；[请求回填](<../../../D:/opensource-repos/vector/weaviate/adapters/repos/db/refcache/resolver.go>)的 `Do`、`parseSchema`、`resolveRef`。

## 参考

<figure class="wiki-viz" data-viz="p41-ref-request-store-states" data-kind="collection-state" data-title="请求缓存、作业去重与保留的引用结果"></figure>

- [引用缓存测试](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/refcache/cacher_test.go)、[解析测试](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/refcache/resolver_test.go)与[GraphQL 引用类型测试](https://github.com/weaviate/weaviate/blob/main/adapters/handlers/graphql/local/get/class_builder_references_test.go)可对照去重、选择与返回类型；本页不是对这些测试的实际运行报告。
- [GraphQL Get 字段投影](f73-graphql-get-field-selection.md)解释字段选择与查询入口；[Additional 投影](f81-additional-properties-control.md)解释附加字段的复用边界；本页集中讲每个引用分支如何补全。

## 与主核 / AI 的关系

主核把文档、连接与查询索引分开保存，引用定位依赖对象的类与 ID，跨分片时还要路由到目标数据。解析只是获取用户明示需要的关联信息，提高一次调用的便利，没有改变向量相似度、规则过滤和分片策略。一个模型可以阅读展开后的作者信息提供回答，也可以从扁平或稀疏的对象开始；是否发送全部内容、如何使用向量以及如何处理模型输出，是独立的应用决策。面对被引用对象删除、权限不足或模型回答缺少证据，展开成功本身也不证明后续解释或生成一定能重建当时的数据库事实。
