---
project: weaviate
feature: object-validation
title: 对象校验：属性类型、向量形状与引用完整性
page_type: feature
schema_version: 2
refs:
  - path: usecases/objects/add.go
    symbols: [AddObject, addObjectToConnectorAndSchema, validateObjectAndNormalizeNames, validateUUID, checkIDOrAssignNew]
  - path: usecases/objects/validation/model_validation.go
    symbols: [Validator, Object, ValidateExistence, ErrorNotFoundInDatabase, CheckMultiTargetRefWithoutClass]
  - path: usecases/objects/validation/properties_validation.go
    symbols: [properties, extractAndValidateProperty, cRef, stringVal, intVal, stringArrayVal]
  - path: usecases/objects/validation/vector_validation.go
    symbols: [vector, vectorShapes, validateMultiVectorTokens, isMultiVectorShaped]
  - path: adapters/repos/db/shard_write_put.go
    symbols: [putObjectLSM, rejectDroppedObjectVectors, ValidateBeforeInsert]
  - path: usecases/objects/references.go
    symbols: [validateRefTargetExistence, validateReferenceName]
---

# 对象校验：属性类型、向量形状与引用完整性

## 先讲个场景

你往一个集合写对象，连续收到三条长得完全不一样的报错。第一条是 `invalid object: invalid text property 'title' on class 'Article': not a string, but float64`——你写了个数字给文本字段。第二条是 `vector "title_vec" in collection "Article" is configured as multi-vector: expected an array of token vectors, got a single vector`——你把单向量塞给了多向量字段。第三条是 `validate reference: no object with id <uuid> found`——你引用了一个不存在的对象。

三条报错来自三个不同的包、三个不同的时机。第一条在 `usecases/objects/validation` 的属性解析器里，第二条在同包的向量形状检查里，第三条在引用存在性校验里——它们都在对象落桶之前发生，但彼此不共享一个统一的"校验框架"，而是各自实现、各自包错误文案。更让人困惑的是第四种情况：你漏写一个属性，本以为会收到"必填项缺失"，结果写入**成功了**。因为 Weaviate 的模式里根本没有 `required` 字段——它只校验"你写进来的属性必须在模式里存在、类型必须对"，不校验"模式里的属性你是否都写了"。只有 `geoCoordinates` 的经纬度、`phoneNumber` 的 input 这类结构体内部字段才有"缺一不可"的硬要求。

这一页要讲清楚的是：一次写入到底过了哪几道关，每道关拦下什么，报错为什么分成"invalid object 用户输入错误"与"内部错误"两类，以及为什么所有校验必须在对象落桶之前完成——不是风格问题，而是 `skipUpsert` 会让重放失去补做的机会。

## 一句话职责

`Manager.validateObjectAndNormalizeNames` 先校验 UUID 与集合存在性，再交给 `validation.Validator.Object`：它依次做 `vector`（向量目标名、dropped 索引、单/多向量形状）与 `properties`（属性名归一化、按 `DataType` 逐类型解析、引用 beacon 存在性）。校验通过后才有时间戳、向量化与 `DB.PutObject`；分片层还会在 `putObjectLSM` 里再做一次 `ValidateBeforeInsert` 维度校验。三处合并构成了"脏数据不落桶"的防线。

## 机制是什么

### 校验分三层，不在一处

**第一层是 `usecases/objects` 的入口校验。** `Manager.AddObject` 在拿到请求后先查 `object.Class` 非空、`resolveNS` 命名空间、鉴权、内存压力、租户激活与 schema 版本等待，然后 `addObjectToConnectorAndSchema` 才调 `checkIDOrAssignNew`（为空则生成 UUID，否则转小写）与 `validateObjectAndNormalizeNames`。后者只做三件事：`validateUUID`（`uuid.Parse`）、查集合在 fetchedClasses 里、把剩下的交给 `validation.Validator.Object`。

**第二层是 `validation.Validator` 的格式与引用校验。** `Object(ctx, class, incoming, existing)` 依次调 `v.vector(...)` 与 `v.properties(...)`。前者管向量目标名与形状，后者管属性名归一化与逐类型解析、引用的结构/存在性。这一层会在过程中**规范化**对象：属性 key 首字母小写、nil 值删除、beacon 补全类名、向量从 legacy 转到命名向量表——所以它不是纯检查，还是一次"把输入压成唯一形态"的整形。

**第三层是分片层的索引校验。** `Shard.putObjectLSM` 在写任何字节之前，对每个命名向量查 `WithVectorIndex(targetVector, ...)` 是否找得到索引，然后 `vectorIndex.ValidateBeforeInsert(vector)`；多向量走 `ValidateMultiBeforeInsert`；legacy 向量仅在模式有索引时校验。源码注释把这一层的位置理由写死：missing index is a failure here，因为对象一旦存进去但没索引，重试时会被判成未变化（`skipUpsert`）而永远补不上。

<figure class="wiki-viz" data-viz="weaviate-object-validate-gates" data-kind="flow-chart" data-title="写入校验的三道门：入口 UUID/类、Validator 格式与引用、分片索引存在性与维度"></figure>

### "必填"到底是什么：自审后的精确说法

清单里写"必填属性缺失会被拒绝"，这句话在实仓里**不成立**。遍历 `usecases/schema`、`entities/models/class.go` 与属性解析代码，模式层的 `Property` 没有 `required` 或 `mandatory` 语义；对象解析器对"模式里没写但请求里写了"的属性报错（`GetPropertyByName` 找不到就返回错误），对"模式里写了但请求里没写"的属性则不报——`properties()` 遍历的是 `incomingObject.Properties`，不是模式属性表。

真正带"缺失即拒"语义的是两类内部字段：`geoCoordinates` 必须有 `longitude` 与 `latitude`（`geoCoordinates is missing required field 'longitude'`），`phoneNumber` 必须有 `input`（`phoneNumber is missing required field 'input'`）。另外空对象会被 `ErrorMissingObject`（"the given object is empty"）拒绝，空类名被 `ErrorMissingClass` 拒绝。写页时我把"必填"精确成"模式未声明的属性被拒 + 复合类型内部字段缺失被拒"，不沿用清单里那句笼统表述。

### 类型校验比对的是"值形态"，不是 schema 的索引开关

`extractAndValidateProperty` 是一个按 `*schema.DataType` 的大 `switch`：每个类型对应一个 `xxxVal` 解析器，解析失败就带上属性名与类名包成 `invalid <type> property '<name>' on class '<class>': <原因>`。例如 `stringVal` 只接受 Go 的 `string`，`intVal` 接受 `json.Number` / `int64` / 整数值 `float64`（带小数就拒），`dateVal` 要求 RFC3339 字符串，`uuidVal` 走 `uuid.Parse`。

数组类型另走 `stringArrayVal` / `intArrayVal` / `numberArrayVal` / `boolArrayVal` / `dateArrayVal` / `uuidArrayVal`，它们先断言是切片、再逐元素复用标量解析器。嵌套对象（`object`、`object[]`）走 `extractAndValidateNestedProperty`，按 `NestedProperties` 递归。所以类型校验比对的是 **JSON 值的运行时形态**（Go 类型 + 格式），而不是"这个属性开了哪些索引开关"——后者是建集合期 `validatePropertyIndexing` 的职责。

<figure class="wiki-viz" data-viz="weaviate-object-type-matrix" data-kind="matrix-grid" data-title="DataType 与合法值形态的对照矩阵：类型校验比对的是 JSON 值形态这一层"></figure>

### 引用完整性：结构、类名、存在性三关

引用的校验分散在几处。`properties()` 遇到 `DataTypeCRef` 时先要求值必须是 `[]interface{}`、每个元素必须是 map、`beacon` 必须是字符串，然后 `crossref.Parse(beacon)`。若 beacon 没带类名，且属性允许多个目标类（`len(prop.DataType) > 1`），`CheckMultiTargetRefWithoutClass` 会在命名空间开启或 `DisableMultiTargetReferencesWithoutClass` 时拒掉——因为不带类名的存在性查询会扫描所有集合。单目标类时用 `namespacing.StripQualification(prop.DataType[0])` 取短类名补全 beacon。

`cRef` 随后把每个元素交给 `parseAndValidateSingleRef`，最终 `Validator.ValidateExistence` 调注入的 `exists` 函数查目标对象。写入引用（`AddObjectReference`）另有一条 `validateRefTargetExistence`：它按候选目标类逐个尝试，任一类里存在就成功；副本不足的 `ErrReplicas` 会被记下但不妨碍其他类回答，只有所有类都拿不到时才返回。

### 向量校验：目标名、dropped 标记、形状

`vector()` 先处理 legacy 与命名向量的过渡：`Vectors["default"]` 在集合有 legacy 索引时被搬到 `Vector`；反过来集合没 legacy 索引却收到 legacy 向量时，若只有一个命名向量就搬过去，零个则报"configured without a vector index"，多个则报"does not have single vector index"。

然后逐个 `incomingObject.Vectors` 的 name 查 `class.VectorConfig[name]`：找不到报"does not have configuration for vector <name>"；`modelsext.IsVectorIndexDropped(cfg)` 为真报"vector index for <name> was dropped"——源码注释解释了为什么必须在接收节点就拒：owner 节点的 schema 视图可能滞后于 drop 的 finalize 传播，不在这里挡住，写请求会趁窗口期把永远没人清理的向量字节落盘。最后 `vectorShapes` 按 `indexCfg.IsMultiVector()` 比对 `isMultiVectorShaped(vec)`，双向都拒：`isMultiVector && !multiShaped` 与 `!isMultiVector && multiShaped` 各一条文案；多向量还逐 token 调 `validateMultiVectorTokens` 拒掉 `[[]]` 这种没有有效编码的空 token。

### 报错为什么分两类来源

`Manager.addObjectToConnectorAndSchema` 里，`validateObjectAndNormalizeNames` 返回的普通错误被包成 `NewErrInvalidUserInput("invalid object: %v", err)`——这就是 `invalid object: ...` 那一大类的来源。唯一的例外是 `errors.Is(err, replicaerrors.ErrReplicas)`：它走 `NewErrInternal("validate object: %w", err)`，因为副本不足不是用户输入错，而是集群状态问题。

引用写路径又多一层分类：`AddObjectReference` 把 `validate inputs` 映射到 `StatusBadRequest`、`Forbidden` 映射到 `StatusForbidden`、`validate existence` 映射到 `StatusBadRequest`、但 `ErrReplicas` 映射到 `StatusInternalServerError`。所以同一句"引用校验失败"，可能是 400 也可能是 500，取决于底层是格式错还是副本不够。

### 它不解决什么

不校验模式里的所有属性是否都提供了（没有 required 语义）。不校验向量的维度——维度由 `hnsw.ValidateBeforeInsert` 在数据侧按第一次写入的长度判定，`models.Class` 里没有维度字段。不校验索引存在性在 `usecases` 层——那是分片层的事，且只在 owner 节点做。不提供跨请求的校验结果缓存：每次写都重新解析全部属性与向量。不保证校验过后写入一定成功——schema 版本可能在等待期间变化，向量化模块可能失败，这些错误发生在校验之后。

<figure class="wiki-viz" data-viz="weaviate-object-validate-state" data-kind="state-diff" data-title="校验通过与被拒时的三处桶状态：被拒对象完全不落桶，通过对象同步写对象桶、倒排与向量索引"></figure>

### 上下游是谁

- **上游**：REST / gRPC 的对象写 handler → `Manager.AddObject` / `Manager.UpdateObject` / 批量写入；引用写走 `Manager.AddObjectReference`。
- **下游**：校验通过后 `modulesProvider.UpdateVector` 向量化 → `DB.PutObject` → `Shard.putOne` → `putObjectLSM` 的二次索引校验与落桶。
- **邻居**：自动 schema（`autoSchema`）可能在校验前补出缺失属性；`HashBlobHashProperties` 在向量化后把 base64 媒体转成哈希；`allocChecker.CheckAlloc` 在解析前用 `EstimateObjectMemory` 拒掉超大对象。

## 数据结构长什么样

### `Validator` 的注入依赖

| 字段 | 类型 | 作用 |
|---|---|---|
| `exists` | `func(class, UUID, repl, tenant) (bool, error)` | 引用目标存在性查询，由 `vectorRepo.Exists` 实现 |
| `config` | `*config.WeaviateConfig` | 命名空间开关、`DisableMultiTargetReferencesWithoutClass` |
| `replicationProps` | `*additional.ReplicationProperties` | 透传给 `exists` 的一致性级别 |
| `principal` | `*models.Principal` | 引用目标的命名空间限定 |
| `qualifier` | `namespacing.Qualifier` | 引用目标的 qualify 逻辑 |
| `refCounter` | `MultiTargetRefCounter` | 统计无类名 beacon 被拒次数 |

`exists` 是函数而不是接口，让引用校验可以在测试里用 `fakeExists` 直接替换；`ValidateExistence` 在调用失败且 tenant 非空时会用空 tenant 再查一次，因为引用可能指向非多租户类——源码注释指出只有这第二次调用才真正触达目标分片，因此只有它能报告副本不足。

### `properties()` 的规范化动作

这个函数边校验边改 `incomingObject.Properties`：

1. `isp == nil` 直接返回"没什么可校验"——这正是"漏写属性不报错"的代码依据。
2. `inputSchema` 必须是 `map[string]interface{}`，否则 `could not recognize object's properties`。
3. 每个 key 先 `LowercaseFirstLetter`，再用 `GetPropertyByName` / `GetPropertyDataType` 查模式——查不到就拒。
4. nil 值 `continue`，最后不写进 `returnSchema`——这就是"写 nil 等于没写"的归一化。
5. `cref` 类型先做 beacon 结构与类名补全，再交给 `extractAndValidateProperty`。
6. 结果写进 `returnSchema[keyLowerCase]`，最后整体替换 `incomingObject.Properties`。

`vectorWeights` 也在这里被 `validateVectorWeights` 校验并写回。

### 数据类型的解析函数分组

| 类别 | DataType | 解析函数 | 关键约束 |
|---|---|---|---|
| 文本 | `text` / `string` | `stringVal` | 必须是 Go `string` |
| 数值 | `int` / `number` | `intVal` / `numberVal` | int 拒小数；支持 `json.Number` |
| 布尔/时间 | `boolean` / `date` | `boolVal` / `dateVal` | date 必须 RFC3339 |
| 标识 | `uuid` | `uuidVal` | `uuid.Parse` 成功 |
| 复合 | `geoCoordinates` / `phoneNumber` | `geoCoordinates` / `phoneNumber` | 内部字段必填 |
| 引用 | `cref` | `cRef` | 必须是数组、元素 map、beacon 字符串、目标存在 |
| 数组 | `text[]` / `int[]` / `number[]` / `boolean[]` / `date[]` / `uuid[]` | `stringArrayVal` 等 | 先断言切片再逐元素解析 |
| 媒体 | `blob` / `blobHash` | `blobVal` | base64 解码 |
| 嵌套 | `object` / `object[]` | `extractAndValidateNestedProperty` | 按 `NestedProperties` 递归 |

`object` 与 `object[]` 的嵌套校验里还有一条与索引开关有关的禁令：嵌套的 `blob` 不能开 `indexFilterable`（顶层没有这条对称校验，是源码里已知的不对称）。

### 为什么"边解析边写回"是必要的

`properties()` 最终把 `returnSchema` 整体赋给 `incomingObject.Properties`，而不是只返回一份解析结果。这不是风格问题：`stringVal` 把 JSON 字符串变成 Go `string`，`intVal` 把 `json.Number` 归一成 `float64`，`dateVal` 把字符串变成 `time.Time`，`uuidVal` 变成 `uuid.UUID`——后续 `analyzeProps`、属性长度 tracker、向量化模块与 `MarshalBinaryDisk` 都依赖这份定型后的值。若校验只报告"通过/失败"而不写回，每个下游都要重新解析一次，而且可能对同一段输入得出不同结果。所以这一层的定位更接近"输入编译器"而不是"门卫"：它把宽松的 JSON 输入翻译成内部唯一形态，顺手把不匹配的输入拒掉。

### 校验期错误文案的两级包装

底层解析器只报短句（`not a string, but float64`、`requires an integer, the given value is ...`），`extractAndValidateProperty` 按 DataType 包一层 `invalid <type> property '<name>' on class '<class>': <原因>`，`addObjectToConnectorAndSchema` 最外层再包 `invalid object: <error>`。排查时从最外层的 `invalid object:` 能立刻判断这是用户输入错而不是集群错；再往里看属性名与类型名，能定位到具体字段；最里层才是值形态不满足的原因。三层文案各管一个维度，也是"错误分类"能落到 HTTP 状态码上的前提。

### 向量形状的判定

`outerVectorLen` 按四种 Go 类型返回外层长度：`[]float32`、`[][]float32`、`[]interface{}`、`[][]interface{}`，其他返回 `-1`。`isMultiVectorShaped` 只对 `[][]float32` 与 `[][]interface{}` 返回 true，对 `[]interface{}` 则看第一个元素是否还是 `[]interface{}`。空向量（`outerVectorLen == 0`）在单向量目标里被删掉当作"没提供"，在多向量且 `vectorizer == "none"` 的目标里被拒——因为没有向量器兜底，也没有合法的多向量空值。

### 引用错误的四类文案

`model_validation.go` 顶部集中声明了一批常量：`ErrorMissingObject`、`ErrorMissingClass`、`ErrorInvalidCRefType`、`ErrorNotFoundInDatabase`（`%s: no object with id %s found`）、`ErrorInvalidProperties`，以及一组关于 `beacon` / `locationUrl` / `type` 参数个数的 `ErrorMissingSingleRef*` / `ErrorCrefInvalidURI*`。`ErrMultiTargetRefWithoutClass` 是独立的哨兵错误。这些常量集中在一个文件里，是排查"这条报错是谁生成的"最快的入口。

## 怎么实现的

### 第一步：入口的六道前置检查

`Manager.AddObject` 在校验对象之前先过六关：`object.Class == ""` 直接 `ErrorMissingClass`；`resolveNS` 处理命名空间；`AuthorizeAndRequireActiveNamespace` 做 CREATE 鉴权；`allocChecker.CheckAlloc(EstimateObjectMemory(object))` 挡住内存压力；`EnsureTenantActiveForWrite` 与 `WaitForUpdate` 保证 schema 版本可见；然后才进 `addObjectToConnectorAndSchema`。

后两步容易被当成校验的一部分，但它们是**并发正确性**措施而不是格式校验：租户激活与自动 schema 都会写 schema，向量Repo 的分片解析必须看到最新版本，否则会按旧模式写到错误分片。

### 第二步：UUID 与集合存在性

`validateObjectAndNormalizeNames` 先 `validateUUID(incoming)`——`uuid.Parse(obj.ID.String())`，解析失败的错误会被上层包成 `invalid object: ...`；然后查 `fetchedClasses[incoming.Class]`，缺集合报 `class %q not found in schema`。注意 `checkIDOrAssignNew` 在这两步之前已经把空 ID 生成好、把大写 ID 转小写了，所以这里的 UUID 通常是合法的——除非调用方给了一个格式错误的非空串。

### 第三步：`Validator.Object` 的顺序

`Object` 只有三行有效逻辑：`incoming.Class == ""` 报 `ErrorMissingClass`；`v.vector(ctx, class, incoming)`；`v.properties(ctx, class, incoming, existing)`。**向量先于属性**。这个顺序有实际后果：如果对象同时有非法向量名和非法属性类型，用户先看到向量错误。把它反过来也没有正确性问题，但错误优先级会变——调试时要记住"先向量后属性"才能预测第一条报错。

### 第四步：向量校验的六个分支

`vector()` 的分支顺序：默认命名向量搬运 → legacy 向量在无 legacy 索引时的两种搬运/报错 → 逐个命名向量的 `VectorConfig` 存在性与 dropped 检查 → 零配置却收到命名向量的报错 → `vectorShapes`。`vectorShapes` 内部再分：空向量处理 → 多向量/单向量形状双向比对 → `validateMultiVectorTokens`。

`ValidateBeforeInsert` 不在这里，而在分片层。这是"维度校验推迟到数据侧"的直接结果：schema 里没有维度字段，`hnsw.insertBatch` 第一次写入时把维度存进 `h.dims`，此后 `ValidateBeforeInsert` 拿它与来向量比。所以本页第三条场景里的"多向量塞了单向量"能在入口被拒，但"768 维塞进 768 维集合里的 512 维向量"只能在分片层被拒。

### 第五步：属性校验的逐类型解析

`properties()` 对 `inputSchema` 的每个键做 `LowercaseFirstLetter` → `GetPropertyByName` → `GetPropertyDataType`。找不到属性就返回错误——这是"模式拦截"的落点，请求里出现模式没声明的属性会被拒，反过来模式里有但请求里没写的属性不受影响。

`extractAndValidateProperty` 按 DataType 分派到对应解析器。每个解析器都是"断言 Go 类型 + 可选格式校验"：例如 `intVal` 对 `json.Number` 调 `Int64()`，对 `float64` 检查 `typed == float64(int64(typed))`（拒小数），其余类型直接报 `requires an integer`。解析成功后 `properties()` 把结果写进 `returnSchema` 的小写 key——所以响应里看到的属性名与请求里的大小写可能不同。

### 第六步：引用校验的四层

引用的完整性检查分四层，各管一段：

1. **结构**：值必须是 `[]interface{}`，元素必须是 map，`beacon` 必须是字符串——不满足就在 `properties()` 里报 `reference property is not a slice` / `reference property is not a map` / `beacon property is not a string`。
2. **格式**：`crossref.Parse` 解析 URI，失败直接返回；`ValidateSingleRef` 还要求目标 ID 小写、`ref.Local` 为真。
3. **类名**：beacon 无类名时按属性目标类数决定——单目标类补全短类名，多目标类在命名空间开启时由 `CheckMultiTargetRefWithoutClass` 拒掉。
4. **存在性**：`ValidateExistence` 调 `v.exists`；写入引用时 `validateRefTargetExistence` 对候选类逐个尝试，任一命中即可。

`AddObjectReference` 在这四层之外还查来源对象存在（`vectorRepo.Exists(ctx, input.Class, input.ID, ...)`），不存在返回 `StatusNotFound`——这是"引用两端都要在"的完整语义。

### 第七步：批量引用的差量校验

`Shard.AddReferencesBatch` 走 `referencesBatcher.storeSingleBatchInLSM`：`mutableMergeObjectLSM` 返回 `previous` 与 `next` 两版对象，`analyzeInverted` 对两版各算一次引用属性，`Delta(prevProps, nextProps)` 得到增减，再写倒排。这是"校验差量而不是全量"的路径——它不重复跑 `Validator.Object`，因为批量引用在 usecases 层已经逐条校验过，分片层只负责把倒排改对。

`mirrorColocatedPropsForReindex` 补上一个副作用：批量引用写会前移 `LastUpdateTimeUnix` 越过 reindex watermark，若同位置还有别的属性正在迁移，backfill 扫描会跳过它，所以在迁移范围内要额外 `mirrorAddToIngest`。这条不在"校验"语义内，但它解释了为什么批量引用写也携带 schema 状态检查。

### 第八步：失败不被重放

校验通过后写入仍可能失败。最需要记的是：`putObjectLSM` 成功但 `updateVectorIndex` 失败时，对象行与倒排已经落盘；重试时 `compareObjsForInsertStatus` 判定内容相同、`skipUpsert = true`，`putOne` 直接返回，**不会重做向量索引**。所以校验的价值不只是"挡脏数据"，还在于让失败模式可预测：入口校验拒绝时什么都没写，分片层失败时可能留下半状态——两者的重试语义完全不同。

## 一次操作里数据怎么变

拿三条写入分别走一遍，看对象在内存与桶里的形态。

**案例一：合法对象。** 请求 `{"class":"Article","id":"<合法UUID>","properties":{"title":"Hello","count":42}}`，集合声明了 `title:text`、`count:int`。

| 步 | 动作 | 对象形态 |
|---|---|---|
| 1 | `AddObject` 前置检查 | Class 非空、鉴权通过、内存够 |
| 2 | `checkIDOrAssignNew` | UUID 转小写 |
| 3 | `validateUUID` + 集合查表 | UUID 合法，集合存在 |
| 4 | `Validator.vector` | 无向量，通过 |
| 5 | `Validator.properties` | `title=string "Hello"`、`count=float64 42` 写回小写 key |
| 6 | `UpdateVector` + `PutObject` | 属性定型，进入分片 |
| 7 | `putObjectLSM` 向量校验 | 无向量可校，跳过 |
| 8 | 落桶 + 倒排 + WAL | 三处同步写入 |

**案例二：属性类型错。** 把 `count` 写成 `"forty-two"`。`stringVal` 不参与，`intVal` 收到 Go `string`，落到 default 分支报 `requires an integer, the given value is 'forty-two'`，包成 `invalid integer property 'count' on class 'Article': ...`，再被 `addObjectToConnectorAndSchema` 包成 `NewErrInvalidUserInput("invalid object: %v")`。此时 UUID 已经小写化、集合已查过，但**没有任何桶被写过**——对象完全没落桶，`objects` 桶、倒排桶、向量索引三处都保持原样。

**案例三：引用目标不存在。** `hasCategory` 写了一条指向不存在 UUID 的 beacon。结构关通过、`crossref.Parse` 通过、类名补全成功，`ValidateExistence` 的 `exists` 返回 `(false, nil)`，于是报 `validate reference: no object with id <uuid> found`。这条错误在 `AddObjectReference` 里被映射到 `StatusBadRequest`。若底层返回的是 `ErrReplicas`，同样的调用会被映射到 `StatusInternalServerError`——同一句"目标没找到"，HTTP 状态码却不同。

### 三处"不存在"的语义差别

属性名不存在（请求里写了模式没声明的属性）→ 解析期拒，用户输入错。引用目标不存在 → 存在性查询拒，写入期保证引用完整性。向量目标名不存在（`VectorConfig` 里没有这个名字）→ `vector()` 拒，防止向量写到没有配置的索引。三者文案都带"找不到"的意味，但触发点分别是 `GetPropertyByName`、`ValidateExistence` 与 `class.VectorConfig[name]` 查表。

### 校验后仍可能失败的两处

`autoSchema` 在校验前可能改 schema，若集群写入失败，错误被 `NewErrInvalidUserInput("invalid object: %v")` 包住——但它不是格式错，是集群错。另一处是 `modulesProvider.UpdateVector`：向量化模块调用失败发生在校验之后、落桶之前，对象仍不会被写入，但错误不是 `invalid object:` 开头。排障时用错误前缀就能区分"校验拒的"与"后续步骤拒的"。

### 三道门共享的失败原则

把三条写入案例放在一起看，会发现"拒绝"发生在哪一层决定的不是能不能重试，而是**重试之后有没有东西要清理**。入口与 Validator 层拒绝时对象完全没碰存储，重试就是一次全新的写，没有任何残留。分片层 `ValidateBeforeInsert` 拒绝时也还没写——`putObjectLSM` 开头那三组循环在所有 bucket 变更之前，所以维度错误同样留下干净状态。真正的例外只有一个：`putObjectLSM` 成功、`updateVectorIndex` 失败。这是整条流水线上唯一一处"前半段已落盘、后半段没做"的窗口，而 `skipUpsert` 让重试不会自动补做。

这也是为什么三道门的顺序是"先宽后严、先便宜后昂贵"：入口检查最便宜（不涉及 IO），Validator 次之（纯内存解析，但会查 `exists`），分片层最贵（要拿 bucket、加锁、实际写盘）。把能拒的尽可能放在前面，既省 IO，又让绝大多数失败落在"没有残留"的干净区。

## 关键取舍

### 取舍一：只校验输入属性，不校验模式完整性

不要求模式里的每个属性都出现在对象里，换来的是写入的宽松与向前兼容（加新属性不需要回填老对象）；代价是"必填"语义只能靠复合类型内部字段（`geoCoordinates`、`phoneNumber`）与上层业务约束表达。这个选择解释了为什么清单里"必填属性缺失"的说法在源码里找不到对应实现。

### 取舍二：边校验边规范化

`properties()` 把 nil 值删掉、把属性名转小写、把无类名 beacon 补全，`vector()` 把 legacy 向量与命名向量互相搬运。好处是下游只面对一种形态；代价是校验函数有副作用，调用方不能假设"校验失败时对象完全没变"——实际上 UUID 小写化、属性名规范化可能已经发生，只是没落桶。

### 取舍三：维度校验推迟到分片层

模式里不放维度，让同一个集合能适配不同 embedding 模型的迁移期。代价是维度错误推迟到第一次写入，且文案来自 `hnsw.ValidateBeforeInsert` 而不是 schema 校验；排查时要跨两层看。

### 取舍四：错误分用户输入与内部两类

`ErrReplicas` 被单独挑出来走 `NewErrInternal`，其他一律 `NewErrInvalidUserInput`。好处是 HTTP 状态码能区分"你写错了"与"集群有问题"；代价是这个分类散落在 `AddObject`、`ValidateObject`、`AddObjectReference` 等多处，每处都要记得处理 `ErrReplicas` 与 `Forbidden`。

### 取舍五：引用存在性在写入期查，读取期不复核

写入时 `ValidateExistence` 保证引用有效，读取时 `resolveRef` 遇到目标已删只静默跳过。好处是写路径强、读路径快；代价是悬空引用会长期留在对象里，完整性随着目标删除而自然衰减。

## 边界与常见误解

**误解一：以为模式支持必填属性。** 不支持。模式属性没有 `required` 语义；只有 `geoCoordinates` 的经纬度、`phoneNumber` 的 input 这类内部字段缺失会被拒。漏写整个属性是合法写入。

**误解二：以为属性类型校验看的是索引开关。** 不看。`extractAndValidateProperty` 按 `DataType` 比对 JSON 值的 Go 类型与格式；`indexFilterable` / `indexSearchable` / `indexRangeFilters` 是建集合期 `validatePropertyIndexing` 管的事。

**误解三：以为向量维度在写入前由 schema 校验。** 不是。维度不在 `models.Class` 里，由第一次写入教给向量索引、之后由 `ValidateBeforeInsert` 比对。入口只校验向量目标名、dropped 标记与单/多向量形状。

**误解四：以为 nil 属性值会被当成"写了但为空"。** 不会。`properties()` 对 nil 值直接 `continue`，最终不写进 `returnSchema`——写 nil 等于没写。

**误解五：以为引用目标不存在总返回同一种错误。** 底层是普通"没找到"就包成 `NewErrInvalidUserInput` 并在引用写路径映射 `StatusBadRequest`；底层是 `ErrReplicas`（副本不足）则走 `NewErrInternal` / `StatusInternalServerError`。

**误解六：以为被校验拒绝的对象会留下部分桶状态。** 入口与 Validator 层的拒绝发生在 `DB.PutObject` 之前，三处桶都不写。只有分片层 `updateVectorIndex` 失败才会留下"对象在桶里、向量没建"的半状态，且重试因 `skipUpsert` 不补做。

**误解七：以为多目标类引用可以省略 beacon 里的类名。** 命名空间开启或 `DisableMultiTargetReferencesWithoutClass` 时不行——`CheckMultiTargetRefWithoutClass` 会拒，因为不带类名的存在性查询会退化为扫全集合。

**误解八：以为批量引用写会完整重跑对象校验。** 不会。批量路径在 usecases 层逐条校验，分片层 `referencesBatcher` 只做对象合并与倒排差量，不改向量索引（引用不改变对象自身向量）。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `usecases/objects/add.go` | `validateObjectAndNormalizeNames` | UUID 校验、集合查表、委托 Validator |
| `usecases/objects/add.go` | `addObjectToConnectorAndSchema` | 错误分类：`ErrReplicas` 走 Internal，其余走 InvalidUserInput |
| `usecases/objects/validation/model_validation.go` | `Validator.Object` | 向量校验在前、属性校验在后 |
| `usecases/objects/validation/properties_validation.go` | `properties` | 逐键归一化、nil 剔除、按 DataType 分派 |
| `usecases/objects/validation/properties_validation.go` | `extractAndValidateProperty` | 类型校验的主体：值形态比对 |
| `usecases/objects/validation/vector_validation.go` | `vector` / `vectorShapes` | 目标名、dropped 标记、单/多向量形状 |
| `usecases/objects/validation/model_validation.go` | `ValidateExistence` | 引用目标存在性，tenant 回退与副本错误传播 |
| `usecases/objects/references.go` | `validateRefTargetExistence` | 多候选类逐个尝试，任一存在即通过 |
| `adapters/repos/db/shard_write_put.go` | `putObjectLSM` | 落桶前的索引存在性与维度二次校验 |

## 参考

- [Weaviate 文档：Data types](https://docs.weaviate.io/weaviate/config-refs/schema)：每个 `dataType` 的合法值形态与数组/嵌套类型的约束。
- [Weaviate 文档：References](https://docs.weaviate.io/weaviate/manage-data/relations)：引用的 beacon 格式、目标存在性与多目标类约束。
- [Weaviate 源码仓库：objects/validation](https://github.com/weaviate/weaviate/tree/main/usecases/objects/validation)：`Validator`、属性解析器与向量形状校验的实现。

## 与主核 / AI 的关系

主核把约束写进可声明的目录与可查询的系统视图，Weaviate 把校验写成散落在几个包里的显式函数，靠错误文案前缀区分来源。五条工程启示：

1. **不要假设"必填"存在。** 清单说"必填属性缺失被拒"，实仓没有这个机制。给 agent 写校验规格时，凡是"必填/可选"这类词都要回源码确认是否存在对应字段，否则会写出一篇讲不存在的机制的文档。

2. **校验函数的副作用要显式记录。** `properties()` 边校验边改对象，调用方无法用"失败即无副作用"推理。把"校验即整形"写成契约，比让它隐式发生更容易调试。

3. **错误分类要可判别。** `ErrReplicas` 被单独挑出来，让 400 与 500 有语义差别。给 agent 生成校验层时，用类型化错误而不是字符串匹配，能让上层少写一堆 `strings.Contains`。

4. **维度这类"数据教给索引"的参数要有明确归属。** 它不在模式里、只在索引里，排障路径就跨了两层。凡是运行时才确定的约束，都应在文档里写清"谁第一次写入、谁后续校验"。

5. **写入期校验与读取期容错要成对设计。** 写入时查存在性、读取时静默跳过，组合起来才让分布式删除不至于拖垮查询。但代价是完整性会随时间衰减，需要在监控里单独暴露"悬空引用数"这类指标——Weaviate 没有这样的系统视图，这是主核可借鉴的空间。
