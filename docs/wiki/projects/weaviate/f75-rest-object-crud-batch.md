---
project: weaviate
feature: rest-object-crud-batch
title: REST 对象接口：协议适配、CRUD 与批量边界
page_type: feature
schema_version: 2
refs:
  - path: adapters/handlers/rest/configure_api.go
    symbols: [MakeAppState]
  - path: adapters/handlers/rest/handlers_objects.go
    symbols: [objectsManager, addObject, getObject, getObjects, query, deleteObject, updateObject, patchObject, parseIncludeParam]
  - path: adapters/handlers/rest/handlers_batch_objects.go
    symbols: [batchObjectHandlers, addObjects, objectsResponse, deleteObjects]
  - path: usecases/objects/manager.go
    symbols: [Manager, VectorRepo]
  - path: usecases/objects/add.go
    symbols: [AddObject, addObjectToConnectorAndSchema, checkIDOrAssignNew]
  - path: usecases/objects/update.go
    symbols: [UpdateObject, updateObjectToConnectorAndSchema]
  - path: usecases/objects/get.go
    symbols: [GetObject, GetObjects]
  - path: usecases/objects/batch_add.go
    symbols: [AddObjects, addObjects, validateAndGetVector]
  - path: usecases/objects/merge.go
    symbols: [MergeObject, mergeObjectSchemaAndVectorize]
  - path: adapters/repos/db/crud.go
    symbols: [DB, PutObject, DeleteObject]
  - path: adapters/repos/db/index.go
    symbols: [Index, putObject]
  - path: adapters/repos/db/shard_write_put.go
    symbols: [Shard, PutObject, putOne, putObjectLSM]
  - path: adapters/handlers/rest/handlers_graphql.go
    symbols: [setupGraphQLHandlers]
  - path: usecases/traverser/traverser_get.go
    symbols: [Traverser, GetClass]
---

# REST 对象接口：协议适配、CRUD 与批量边界

## 先讲个场景

导入服务先为一条文章建对象，前端随后用同一 UUID 读取它，运营改错作者时一次换掉完整正文，再通过明确删除收回已发布的记录。这些请求共享传输设施、鉴权、对象模型和分片写入规则，却不共用一份可互调的业务函数：REST 查一个已经起好名字的类，GraphQL 先写查询树并选择字段，批量入口一次返回多份结果。读者容易把「同一套数据」误读成「REST 只薄薄包住 GraphQL」。沿着这里的调用追下去，接入层主要做协议与表达方式的转换，另有一个关键例外：执行节点上的 REST 和 GraphQL 可能经不同的用例对象访问同一个库，甚至一个请求查单分片，另一个请求要汇总多分片；但它们最终沿用同一类、同一对象版本、同一存储索引，并不是两套互相独立的数据副本。

## 一句话职责

对象 REST 处理器把 HTTP 的路径 ID、JSON 请求体、查询参数、租户及一致性属性转换为用例调用，再把用例结果映射为状态码与响应体。`Manager` 负责可复用的对象规则；`BatchManager` 组织多对象的预处理和结果归位。`DB` 把对象交给目标索引及分片。GraphQL 路径则经过查询解析、投影和 `Traverser`，不能假定二者有相同的读取范围、返回字段或性能代价。

## 机制是什么

### 两个入口汇到同一存储域，而不是汇到同一个 REST 转发器

REST 处理器接口 `objectsManager` 列明 `AddObject`、`UpdateObject`、`DeleteObject`、`GetObject` 等动作；这些是接口约定，不是声称 GraphQL 也持有同一处理器对象。生产装配代码中的 `setupObjectHandlers` 接入对象管理器和批量管理器，另有 `setupGraphQLHandlers`。对象读取会受选择属性、额外字段及租户影响；GraphQL 聚合走 `Traverser.Aggregate`，单对象修改通常由 REST 发起的 HTTP 请求驱动，两者最终经 `DB` 访问相同的索引与对象桶。不要把共享数据进一步写成整个入口链都共享缓存或事务。

### REST 记录是被路由的对象，不是数据库表的替代品

新建通过 `AddObject`，在调用方给出有效规则时可由管理器分配 UUID；已存在 ID 的新建会报冲突型输入错误。完整更新要求类存在，原对象通常先被读取以得到之前的校验上下文，再在权限与校验通过后写入。PATCH 先读取已有属性，再合并本次给出的局部属性并处理向量，不会把没提到的字段理解为删除。读取和列举提供各自用例，带类名的列表在处理器中先经过 `query`，没有类名时走 `GetObjects`，不能把两者都概括为「按 ID 取」或假定它们有相同的输出处理。

## 数据结构长什么样

网络请求体被解码为 `models.Object`。其中 `Class` 与 `Tenant` 决定目标和隔离域；`ID` 是 `strfmt.UUID`，可以与可变的属性分开处理。`Properties` 是属性映射，常规请求中由它提供字符串、数值、数组、引用等值；`CreationTimeUnix`、`LastUpdateTimeUnix` 是对象元信息，时间戳与用户属性不能互相代替。`Vector` 存旧式单向量，`Vectors` 这一组映射容纳命名向量；返回对象的形状并不意味着每次 Get 都把向量完整序列化出来。`Additional` 承载部分模块产生的补充结果，不是自动把所有模块数据都返回给用户。

REST 的 `additional.Properties` 是读取附加项的请求参数，与 `models.Object.Additional` 是两个方向。`parseIncludeParam` 遇到 `vector` 时设置向量返回标记和全部目标向量的标记；没要求这个附带字段，不执行「把已经累计的使用量记到一次单体向量读取」那一路径。`replProps` 保存节点/一致性副本的请求表达，`tenant` 则是隔离作用域；这两个名字相近的效果都不能用类名替代，后者也不能从一次已鉴权的读取悄悄转成得到所有租户数据的许可。`GET /objects` 按类查询时把 `Class`、`Offset`、`Limit`、`After`、`Sort`、`Order`、`Tenant`、`Additional` 装进 `uco.QueryParams`，这与列表处理器接收的一组独立参数不同。

存储侧拿到的是取决于存储适配的 `storobj.Object`，由 `FromObject` 从模型与向量构造。分片内有文档 ID、UUID 对应和对象存储事实；`objectInsertStatus` 记录新的或保留的 `docID`、旧文档、更新时间，以及 `docIDPreserved` 与 `skipUpsert`。这里不是在说每个 REST JSON 都对应一个文档 ID：REST 请求先成为带语义的模型，再用例完成校验与向量计算，适配层才能提交对象及其内部存储表示。

响应也不是统一套一个状态码。成功创建返回对象及其分配后的 ID，取得不存在的单对象映射到未找到，删除成功返回无内容响应。处理器按分类后的错误类型分支，例如 `usageLimits` 超限在适用的写成功生成器中可由 429 表示，输入、租户、授权和内部错误分别走用途分支；对读取异常存在独立映射，不能只看底层 `err != nil` 便声称全部变成同一种 500。

批量载荷包含一个 `objects` 数组。`AddObjects` 把每项映射到带原始下标的批记录，遇到类缺失、无效 UUID 或验证失败时将错误挂在对应项上，按类归组的是尚有资格继续处理的项。`objectsResponse` 按原始顺序构造响应，用每项是否带错误决定成功或失败；`Result`、`Object`、`UUID` 是回执字段。因此批量创建的功能单位是「带逐项回执的请求」，不是「一有坏项就相当于逐项使用普通 POST 再抛同一异常」。批量删除另有 `Match` 条件载荷，`DryRun`、`Output` 和删除时间戳都不是批量新建对象的口令参数。

## 怎么实现的

### 1. 先把 HTTP 表达翻译成确定的写入动作

`addObject` 从一致性参数得到副本属性，把主叫者放入上下文，再交给管理器。成功之后，处理器补齐附加 API 链接，按命名空间规则修整返回类名；它不是把数据库行原封不动当 JSON 发出。完整 PUT 的 `updateObject` 将类、路径对象 ID 和请求体一起交给 `UpdateObject`；用例检查若请求体的 ID 与路径不同会被拒绝。PATCH 则经历合并而不是换名成完整更新，此页以接口和用例命名划清各自责任。

### 2. 用用例决定对象何时真正获得向量与时间

`AddObject` 先拒绝缺类，解析命名空间并做 CREATE 授权，读取版本化的类配置。内存审核、租户激活与 schema 等待都位于正常写入用例里。分配 UUID 后还要自动 schema/租户、字段和向量检查，再写创建和更新时间。只有这些都进入正确状态，`UpdateVector` 才把模块结果写回对象，之后才把对象交到 `vectorRepo.PutObject`。不是「REST 接收 JSON 后立刻写向量桶」，也不是模块在权限检查前就把内容送去外部。

### 3. 完整替换不等于重新编号

`UpdateObject` 在授权、缓存类与内存检查通过后进入内部函数，先证实 ID 与目标对象一致，再读取旧对象。它保存旧创建时间，另写新的更新时间，调用向量更新后以 `PutObject` 提交。所有权重、自动补值、读取前的旧对象和后续写入是不同的阶段；向量的重算策略属于模块提供者，存储层的同向量优化也不能反过来证明每次 PUT 都一定调用外部模型。

### 4. 局部更新先把事实合起来，再算向量

`patchObject` 保留未更改的属性值，`mergeObjectSchemaAndVectorize` 在合并后的对象上执行 `UpdateVector`。对 `none` 类，它还能按旧的对象或命名向量保留值；这并不是对计算向量类无条件沿用旧向量。模块自己也可比较相关属性并复用已算结果。所以「属性变了一定会重新计费」「只改了个字段就绝不可能估值」两者都不应该写成一般规律；在模型未变且判断可复用的条件下，PATCH 可能直接沿用已有向量。末尾仍回到写入与索引维护。

### 5. 读取的协议处理和业务取数要分开看

`getObject` 若要看 `include`，可能为解析模块附加项先加载类，再交由用例取对象；不存在时返回协议层 NotFound。`GetObject` 先鉴权，再用 `getObjectFromRepo`，最后按附加请求构造返回。处理器处理对象属性映射、链接和响应端命名空间修整。附加内容来自模块或存储要求，不能自行把它当作一个额外查询去估计每次读取的延迟。

### 6. 按类的 GET 路由是列表业务的一部分

带类名的 GET 在 `getObjects` 转入 `query`，要求按稳定分页/游标、排序或租户过滤的列举应当按这条读入模型理解；其响应对象数组仍经过附加链接和命名空间修整。不带类名的分支有配置约束，代码可见 `DisableObjectsListWithoutClass` 与命名空间启用时可返回不再可用接口错误，而不是万能扫描库的保证。实现由配置决定行为，不把「列表端点数」写成无视部署开关的统一承诺。

### 7. 删除先定位身份，再清理各索引关系

`deleteObject` 取得副本属性和租户，并调用 `DeleteObject`。用例把有效授权、精确定位类及其他约束检查放在分派存储之前。索引与分片一侧删除对象存储项并从相应索引关系清理。入参的副本参数、对象身份和隔离范围一起决定路径，不能用批量条件替代目标身份和隔离范围，也不能绕开授权。

### 8. 批量创建先分拣，再一次取向量和持久化

`BatchManager.addObjects` 先检查能否访问涉及的类，然后通过 `validateAndGetVector` 准备记录。准备过程处理空类、自动 schema、UUID、属性验证，留下失败下标；成功分组随后调用 `BatchUpdateVector` 并按类回填每个索引的结果。所有准备好的对象再经 `BatchPutObjects` 分配并收集回执。由此可得出：批内验证失败并非都等价于整批请求不能被处理；但批级校验失败或存储返回全局错误仍有自己的失败出口，并无逐项自动独立事务的效果。

### 9. 批量删除和逐对象删除回答不同的问题

批量删除的对象由 `Match` 条件确定，用例方法接收 `DeletionTimeUnixMilli`、`DryRun`、`Output` 与租户。它可能需要找出匹配 ID 并逐条组织实际删除，不能据此宣称它只是循环请求「按 ID DELETE」，也不能从入口重算整个批量匹配的底层复杂度。删除回执可报告每项结果：`DryRun` 让请求先走预演分支，预演不代表条件对象已被删除。

### 10. 状态与回执在回复之前就已形成

`getObjects` 用实际返回结果列表长度设置该页面 `TotalResults`，并不是另外查询出全库总数。批量的 `OriginalIndex` 保存原请求数组的位置，使各分组处理后仍能按原顺序响应。回执、排序和字段过滤这些事实位于用例/处理器交界，真正对象数据和内部 docID 位于更下层；这样返回数组的可见形态与是否逐项已成功写入文档、分片等待和错误恢复不是同一层证据。

### 11. 写入对象与写索引并非一行 JSON 永原子化

`DB.PutObject` 把模型转化为对象，查库的对应索引并调 `Index.putObject`。索引按 schema 与对象归属选择 shard，再由单分片路径进行存储维护。`shard.PutObject` 检查只读和配额，`putOne` 往对象桶写二进制并处理向量及属性索引。底层还有 WAL、变更记录与哈希树；这些交付保证应由具体失败窗口和持久性流程说明。REST 的一个成功回执不意味着 HTTP 客户端自己保证跨请求幂等，也不意味着网络断开就等于服务器没有执行了写入。

## 一次操作里数据怎么变

用一篇题为「港口调度」的文章作示例，把它当作一组可以分别观察的数据，而不是给图片本身编造实测输出。入口收到 ID 为空的 POST 请求，对象只有类与属性映射，没有服务端分配 ID 或时间。管理器生成并检查 UUID，创建与更新时间为同一个取值；解析该类的向量模块后，若确有可用文本和启用的向量化策略，模块把对应向量写进对象表示。随后作为一条新的对象提交到索引，shard 的对象桶取得记录，属性索引与相应向量索引根据对象状态更新。HTTP 回执里的 `id` 可以由这次计算得到，不能只从请求属性是否有字段猜测。

随后客户端把完整 PUT 发给同一路径 ID。用例先把已存在对象读出为旧校验上下文，从请求中核准身份并保存旧 `CreationTimeUnix`，再设新的更新时间。属性也许改变了，只有适用模块选择重新向量化时才得到新向量。shard 据对象的属性、附加数据、向量与内部的 docID 比较决定保留还是换号：可保留既有 docID 而更新记录，也可能用新的 docID 重写路径并让旧索引项失效。对象桶的完整记录、别名关系和索引回复不是同一个数组，因此「属性文字改了」无法单凭这一项决定哪些物理字节必改。

紧接着客户端以 PATCH 只修改一个不参与向量的标签字段。合并对象后必须仍有原来的标题及其他字段，本次局部写只改标签并赋予新的更新时间。向量更新也许因为相关源属性没变而复用旧值，存储也可能因为对象与向量组合可复用索引项而保留文档 ID。这反而是理解向量优化和底层的交界：REST 返回的是操作后的对象值，不能拿来证明存储一定为每次 PATCH 分配新 docID。

若改为对一个目标 ID 做 DELETE，用例授权并调用删除路径，分片从对象桶的对象记录和 docID 中找到要撤销的关系，把删除传播到相关属性、向量队列。某次后续 GET 找不到对象是对象可见性的结果；原始各索引里是否存在旧 tombstone 或尚待回收的段，要由更细的存储流程解释，不能由该 404 单独判断。

最后考虑一次混合批次：第一项有属性格式错误，第二项具有新 ID，第三项在写入返回时带有逐项错误。最初的用户数组长度始终是三项。校验分拣后，失败项留住原始下标和原因；第二项与其他准备成功项走批量向量化，再基于有效的准备列表交给库写入。响应按三项把回执放回原来的槽位。不能以此声称后面的失败必能回滚其他成功项：本页能确认的是错误的归位和分批执行，以及每个结果必须由自己的状态解释。

## 关键取舍

REST 的值在于资源 URL 和状态码与工具链习惯，容易表达取得某个 ID、指定局部修改与匹配删除；GraphQL 的长处在一次描述条件下的对象形状、嵌套引用和聚合结果。代价是 REST 可能把对象形状、模块参数、租户与副本选择散在多个位置，对每种接口都有适度转换和错误映射。它不为了形式上的双入口相同，强行让两类请求共享同一个转发代码。

单对象入口适合确定改动和明确回执的提交；批量入口把相同或相近准备步骤合并，避免每个对象都单独承担网络准备与一部分计算开销。代价是多对象结果有半成功，调用方必须处理每项状态和失败原因，不能把 HTTP 成功笼统记成整批成功。库内优化保留 docID 或跳过无用的向量索引更新，是用适当的对象比较避免高代价更新；但比较错误、模型源属性选择失配或手动/生成向量模式切换都可能使「看起来没变」的判断不同于用户意图。遇到这样的需求，改对类的模型与来源属性比期望 REST 自动推断更可靠。

## 边界与常见误解

选题说明把 REST 与 GraphQL 的共用夸成了仅序列化差异。源码能看到共同的库和对象规则，但这不等于两种 API 完全镜像：REST 管理对象写入，GraphQL 的检索计划及聚合还经过 Traverser、字段投影和求解；配置、读路径和时延均须分别验证。原文没有要求也不能据此声称二者所有操作都通过同一个具体用例对象。

「REST 有批量端点就是事务」不对。批量创建保留每项失败和回执；退避重试需要避免同一业务重复插入，新 UUID 是身份而请求不是天然幂等键。完整 PUT 替换整个对象，PATCH 合并局部；未提供任何字段的 PATCH 也不能当作清空旧字段。对象的创建时间、更新时间和 TTL 触发删除，不等同于把对象数据清成空值。`DryRun` 是批量删除预演的协议选择，不是每次写入的试运行模式。`GET` 的附加向量请求和验证模型配置、创建对象时已经计算向量是三个不同事实。

### 读、写和批量不是同一个一次调用边界

取得指定对象 ID 与按类列出对象有不同的接口；按类列表经过查询准备，产生当前页结果而不是新的全库总数。PATCH 读取旧表示作为合并和校验的背景，同时保留没有提及的值；PUT 则重新提供完整对象。两者都不是让修改后的字段只影响更下层的向量索引，不改属性存储。客户端观察到的对象响应可以带链接、命名空间修整或模块附加项，存储的记录和内部文档 ID 不应被当作同一份 JSON。

批处理对若干对象先做分类与验证，暴露逐项错误；这意味着一次 HTTP 成功还须逐条读回执。它不能用来推断检查、模型请求及分片写入被实现为一个跨网络可回滚的事务。删除、读写副本路由、schema 等待和幂等性也不由 REST 统一承诺；细看是哪一条处理分支在什么时点回报。

### 一张对象名下的操作不是可互换的动词

新建一个指定 UUID 与完整写入一个已经存在的 UUID 走不同动作：前者的身份冲突会阻止再次插入，后者需要原来对象作背景，虽仍写一份完整新值。把两者当作可无脑重试的同一种 upsert，会让调用方忽略冲突错误或覆盖旧属性。局部更新要区分空映射和未给出的字段，查询支持不一致的额外参数也不意味着存储一定为每个接口增加相同的副本往返。它们的区别不是打字习惯，而是对象身份、字段覆盖范围和结果解释。

- **表单形的 JSON 字段就是完整对象吗？** 不是。类名、租户、身份、已有对象、版本与向量都可能参与判定。创建请求中缺失的 UUID 可以由库分配；完整替换还要受原对象和时间规则约束；局部合并保留没提的字段。它们不是由同一份 JSON 决定三种结果。
- **读到一个对象和查询到一组对象能否套用同一假设？** 不能。对象和列表有独立的处理器分支，类名、分页或排序、额外字段以及配置开关都能改变处理；返回的清单是本请求的结果，不应靠它反推整库的对象总数。
- **批量回执正常就代表每条都已成功？** 不。每项有独立状态和错误；成功项结果、验证前的失败项和后续存储错误会归位到原请求数组。即便某项被接受，也无法由批量列表推断所有项已经跨网络原子提交。

## 源码落点

[对象处理器](https://github.com/weaviate/weaviate/blob/main/adapters/handlers/rest/handlers_objects.go) 是 HTTP 转换与 `parseIncludeParam` 的入口，[批量处理器](https://github.com/weaviate/weaviate/blob/main/adapters/handlers/rest/handlers_batch_objects.go) 实现批量回执。对象用例由 [写入](https://github.com/weaviate/weaviate/blob/main/usecases/objects/add.go)、[替换更新](https://github.com/weaviate/weaviate/blob/main/usecases/objects/update.go)、[局部合并](https://github.com/weaviate/weaviate/blob/main/usecases/objects/merge.go)、[批处理](https://github.com/weaviate/weaviate/blob/main/usecases/objects/batch_add.go) 分文件承担；按类的列表读取与权限在 [查询用例](https://github.com/weaviate/weaviate/blob/main/usecases/objects/get.go) 的交界观察。底层写入分配见 [DB 对象入口](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/crud.go)、[索引分派](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/index.go) 与 [分片写入](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_write_put.go)。

图中的处理节点命名的是实际职责所在的目录和函数。写入接口、存储错误分类与 schema 版本检查位于 `usecases/objects` 的适配边界；GraphQL 组装及 Traverser 调用属于另一套入口与查询用例。读写同一类型时，需要同时核对处理入口、副本路由与下层写入的落实，不能只看 HTTP 是否返回。

## 参考

以本仓 [REST 装配](https://github.com/weaviate/weaviate/blob/main/adapters/handlers/rest/configure_api.go)、[对象处理器](https://github.com/weaviate/weaviate/blob/main/adapters/handlers/rest/handlers_objects.go) 和 [对象用例目录](https://github.com/weaviate/weaviate/tree/main/usecases/objects) 为源码依据；概念对照请先读本库的 GraphQL Get、Aggregate、对象编码与分片写入章节。它们是寻址路径，不代替验证当前程序包中的部署配置和模型版本。

## 与主核 / AI 的关系

向量库的 REST 对象层在 AI 应用中是数据写入、过滤记录和收回错误内容的操作面。语义相似性查询由 GraphQL 或其它查询入口组织，对象 ID 则让日志、引用、增量更新及删除关联回一条文本或媒体。两层可能经过共用的权限与存储规则，但客户端仍须处理一致性、租户及批量部分成功。写回正确对象才是后续召回与再加工的上游条件。

<figure class="wiki-viz" data-viz="f75-rest-object-entry-layers" data-kind="arch-layers" data-title="REST 与 GraphQL：适配入口、用例与存储层"></figure>

<figure class="wiki-viz" data-viz="f75-rest-object-write-sequence" data-kind="sequence-diagram" data-title="一次 REST 对象写入的调用路径"></figure>

<figure class="wiki-viz" data-viz="f75-rest-object-action-matrix" data-kind="matrix-grid" data-title="对象接口与用例动作对照"></figure>
