---
project: milvus
feature: collection-schema
title: CollectionSchema：集合字段清单与主键声明
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/ddl/task.go
    symbols: [CreateCollectionTask, PreExecute, validatePartitionKey, validateClusteringKey, validateTTL]
  - path: internal/proxy/ddl/util_ddl.go
    symbols: [ValidateField, validatePrimaryKey, validateDuplicatedFieldName, ValidateFieldAutoID, validateDimension, validateMaxLengthPerRow, validateReservedFieldNames, validateDynamicField, validateMultipleVectorFields]
  - path: internal/proxy/util.go
    symbols: [validatePrimaryKey, validateDynamicField, validateMultipleVectorFields, validateReservedFieldNames, enableMultipleVectorFields]
  - path: internal/rootcoord/create_collection_task.go
    symbols: [validateSchema, appendDynamicField, assignFieldAndFunctionID, appendSysFields]
  - path: pkg/util/typeutil/schema.go
    symbols: [CreateSchemaHelper, GetPrimaryFieldSchema, GetVectorFieldSchemas, IsVectorType, GetDynamicField]
  - path: internal/util/schemautil/schema.go
    symbols: [SchemaInfo, NewSchemaInfo, GetPkField, ShallowSchema]
---

# CollectionSchema：集合字段清单与主键声明

## 先讲个场景

你要给一批商品做向量检索。商品有编号、标题、价格、上架时间和一个 768 维的语义向量；另外运营会临时塞一些"这个类目特有的属性"，比如相机的焦段、鞋子的尺码表，事先无法穷举。你在客户端写下这样一份声明：编号是主键、标题是变长字符串、价格是双精度、上架时间是带时区的时间戳、向量是 `FloatVector` 且维度 768。然后 `create_collection` 一次调用，服务端回你一个"建好了"。

接下来发生的事情，大多数人不会去想：**这份声明一旦被接受，它就变成了这个集合的宪法**。此后每一次 insert，Proxy 都要拿这份声明逐字段核对——你少给一个非空字段，写不进去；你多给一个声明里没有的字段，除非开了动态字段，否则也写不进去；你给向量的维度写成 767，写不进去。而查询节点加载这个集合时，读的也是同一份声明，它靠这份声明把段文件里的二进制列还原成有名字、有类型的字段。

所以这一页讲的不是"一个结构体长什么样"，而是**一份被三方共用的契约**：Proxy 拿它校验写入，数据节点拿它序列化落盘，查询节点拿它还原读出。三方看到的字段顺序、字段 ID、类型、维度必须完全一致，任何一方对不上，数据就成了没人能解开的字节。

这也解释了一个新手常见的困惑：为什么"改 schema"这么难？因为在 Milvus 里，这份声明不是配置文件，它是数据本身的解释器。改解释器，历史数据就读不出来了。

## 一句话职责

`CollectionSchema` 是集合的字段清单加元信息容器：它用有序的 `FieldSchema` 数组声明每个字段的 ID、名字、类型与类型参数，用 `is_primary_key` 标出唯一主键，用 `enable_dynamic_field` 决定是否允许声明之外的列，建集时由 Proxy 与 RootCoord 分别校验并补齐系统字段，之后被写入路径与查询路径共同当作数据解释器使用。

## 机制是什么

### 它解决什么

三个具体问题。

**第一，把"一行数据"变成"一组有名字的列"。** 向量数据库存的是列式数据，一段段二进制里并没有字段名。`CollectionSchema` 提供字段 ID 到字段名的双向映射：写的时候按 ID 排布列，读的时候按 ID 找回名字和类型。`internal/util/schemautil/schema.go` 的 `SchemaInfo` 就是干这个的，它把 `CollectionSchema` 包一层，额外维护 `FieldMap`（名字到字段 ID 的并发映射）、`PkField`（主键字段指针）、`HasPartitionKeyField`，让后续按名查 ID 不必每次遍历。

**第二，把校验提前到建集。** 主键缺失、两个主键、向量字段没写维度、`VarChar` 没写 `max_length`——这些问题如果留到写入时才暴露，代价是"写了一半才发现声明本身是错的"。Milvus 的选择是：建集时把所有能静态判定的约束一次判完，宁可让 `create_collection` 返回错误。这就是为什么错误信息里常见"create collection"字样而不是"insert"。

**第三，让"固定列"和"临时列"共存。** 业务总有事先想不到的字段。`enable_dynamic_field` 打开后，RootCoord 会往字段数组末尾追加一个名叫 `$meta` 的 `JSON` 字段，`is_dynamic` 置真。写入时声明之外的键值对被打包进这一列，查询时可以用 `$meta["焦段"]` 这样的路径取出来。**动态字段不是"没有 schema"，而是"schema 里有一列专门装剩下的东西"**。

### 它不解决什么

四条边界，每一条都容易被误解。

- **不做类型演进**。建集之后想改字段类型，只能新建集合再迁数据。`collection_schema` 的 `version` 字段用于在多个节点间对齐版本号，它不是"schema 可以随便升版"的意思。
- **不做数据内容校验**。schema 说这个字段是 `Int64`，它不会检查你塞进来的值是否越界；那是写入路径上 `fieldvalidator` 与 segcore 的事。
- **不负责权限**。它能声明"有哪些字段"，但不能声明"谁能读哪个字段"。
- **不管分片与分区**。`shards_num`、`num_partitions` 都在建集请求的其它字段里，不在 `CollectionSchema` 内。

### 上下游是谁

- **上游**：客户端 SDK 把用户的对象声明序列化成 protobuf 字节，塞进 `CreateCollectionRequest.schema`；Proxy 的 `CreateCollectionTask` 是第一道关。
- **下游**：RootCoord 的 `createCollectionTask` 是第二道关，也是唯一有权"改 schema"的地方——它追加动态字段、分配字段 ID、追加 `RowID` 与 `Timestamp` 两个系统字段，然后把最终形态写进元数据。
- **邻居**：数据节点（`internal/flushcommon`）与查询节点（`internal/querynodev2`）都通过 `MetaCache` 拿到同一份 schema；前者用它建写缓冲、估单行大小，后者用它构造 segcore 的 `CCollection`。

<figure class="wiki-viz" data-viz="milvus-schema-fields" data-kind="struct-layout" data-title="CollectionSchema 的字段数组与 EnableDynamicField 开关"></figure>

## 数据结构长什么样

### CollectionSchema 的成员

`schemapb.CollectionSchema` 是 protobuf 生成的 Go 结构体，字段名在 Go 侧是首字母大写的导出字段，protobuf 侧是下划线风格。真正参与运行时语义的有这么几组：

- `fields`：`[]*FieldSchema`，**有序**。顺序不是装饰，`assignFieldAndFunctionID` 正是按这个顺序从 100 开始逐个分配 `field_id`。同一份 schema 在三次分配里拿到的 ID 必须一样，否则历史段文件就对不上列。
- `enable_dynamic_field`：布尔开关。它是**唯一**能决定"是否追加 `$meta`"的输入。
- `description`：集合描述，建集时会走 `validateCollectionDescription` 检查字符。
- `functions`：`[]*FunctionSchema`，声明 BM25、MinHash 这类"由某字段算出另一字段"的函数。它引用字段用的是**名字**（`InputFieldNames` / `OutputFieldNames`），建集时才被翻译成 `InputFieldIds` / `OutputFieldIds`。
- `struct_array_fields`：`[]*StructArrayFieldSchema`，把一组子字段打包成一个"结构体数组"字段。它有自己的 `field_id` 命名空间，但和普通字段共用一套去重规则。
- 其余：`name`、`db_name`、`version`、`properties`、`auto_id`，以及外部表相关的 `external_source` / `external_spec` / `FileResourceIds`。`properties` 里塞的是键值对形态的集合级配置（一致性级别、时区、TTL、最大字段 ID 等），不是字段声明。

### FieldSchema 的成员

`schemapb.FieldSchema` 是这一页的主角，十九个槽位里有一半会参与校验：

| 成员 | 作用 | 谁在管 |
|---|---|---|
| `field_id` | 字段在段文件与消息里的唯一编号 | RootCoord 的 `assignFieldAndFunctionID` 分配，系统字段固定为 0 与 1 |
| `name` | 字段名，用户可见 | Proxy 的 `ValidateField` 走 `validateFieldName` 检查字符合法 |
| `is_primary_key` | 主键标记 | `validatePrimaryKey` 保证全局最多一个 |
| `data_type` | `DataType` 枚举 | `validateFieldType` 拦掉 `String` 与 `None` |
| `type_params` | 键值对，装 `dim`、`max_length`、`max_capacity` 等 | `validateDimension` / `validateMaxLengthPerRow` |
| `index_params` | 建索引时用的参数，含 `metric_type` | 索引任务，建集阶段只做维度相关校验 |
| `auto_id` | 是否由服务端生成主键值 | `ValidateFieldAutoID`，只允许主键置真 |
| `is_partition_key` | 分区键标记 | `validatePartitionKey`，类型受限、不许为空 |
| `is_clustering_key` | 聚类键标记 | `validateClusteringKey`，类型走 `IsClusteringKeyType` |
| `nullable` | 是否允许空值 | 主键不允许；RootCoord 的 `checkFieldSchema` 会拦 |
| `default_value` | 默认值，`ValueField` 联合类型 | 主键不允许；`Array`、向量、非动态 `JSON` 都不允许 |
| `element_type` | `Array` / `ArrayOfVector` 的元素类型 | `validateArrayFieldSchema` |
| `is_dynamic` | 是否为动态字段 | `validateDynamicField` **拒绝用户显式置真** |
| `type_schema` | 嵌套数组的类型描述 | 只允许出现在结构体数组里 |
| `element_nullable` | 元素是否可空 | 只允许 `Array` / `ArrayOfVector` 子字段 |
| `external_field` | 外部表的物理列名映射 | 外部表专用 |

### DataType 的三段区间

枚举取值在 `internal/core/src/common/Types.h` 里有一份 C++ 镜像，两边的数值必须对齐，否则 C 内核解不了 Go 写出的 schema：

```text
标量   0 ~ 11      None=0, Bool=1, Int8=2, Int16=3, Int32=4, Int64=5, Float=10, Double=11
变长   20 ~ 26     String=20, VarChar=21, Array=22, JSON=23, Geometry=24, Text=25, Timestamptz=26
向量   100 ~ 106   BinaryVector=100, FloatVector=101, Float16Vector=102,
                   BFloat16Vector=103, SparseFloatVector=104, Int8Vector=105, ArrayOfVector=106
```

C++ 侧的名字与 protobuf 不同（`VECTOR_FLOAT`、`VECTOR_SPARSE_U32_F32`、`VECTOR_ARRAY`），但数值必须逐个对齐——`Types.h` 里紧挨着枚举的注释就写着「See also: milvus-proto/proto/schema.proto」。这是一条只能靠人守的约定：哪儿多挪了一个数字，C 内核就会把 Go 写出的列解释成另一种类型。

三段区间不是巧合：`None=0` 与 `String=20` 是历史遗留（`String` 保留但建集时被拒，只留 `VarChar`），向量的 100 段让"是不是向量"可以粗略按数值判断，但源码里没人这么偷懒——`typeutil.IsVectorType` 明确列举了 `BinaryVector`、`FloatVector`、`Float16Vector`、`BFloat16Vector`、`SparseFloatVector`、`Int8Vector`、`ArrayOfVector` 七个值，少一个就漏判。

稀疏向量有个特殊约定：**它的 `type_params` 里不许出现 `dim`**。`validateDimension` 一进来先判 `IsSparseFloatVectorType`，命中就检查有没有 `dim`，有则直接报错。道理很直接——稀疏向量的维度由数据本身决定，声明一个固定维度是自相矛盾的。

### 动态字段是被追加的字段

`enable_dynamic_field` 不是"一个允许额外列的标志位"，它落地成**字段数组里真实的一列**。RootCoord 的 `appendDynamicField` 在 `enable_dynamic_field` 为真时追加：

```text
Name        = "$meta"
DataType    = JSON
IsDynamic   = true
Nullable    = true
DefaultValue= 字节串 "{}"
Description = "dynamic schema"
```

于是动态字段在后续所有路径里都当普通字段处理：它有 `field_id`（走同一套分配逻辑）、会进 `FieldMap`、会出现在段文件的列里。**"有没有开动态字段"这件事，在 schema 里留下的痕迹是"有没有这一列"，而不是某个布尔值**；两者同时存在，所以要靠 `validateDynamicField` 禁止用户自己造一个 `is_dynamic=true` 的字段，否则会出现两个"动态字段"。

## 怎么实现的

### 第一步：Proxy 把请求字节解成 CollectionSchema

`internal/proxy/ddl/task.go` 的 `CreateCollectionTask.PreExecute` 第一件事是 `proto.Unmarshal(t.Schema, t.schema)`，把用户传来的字节解成一个 `CollectionSchema`。反序列化失败就直接返回 `failed to parse schema for collection ...`——注意此时还没有任何校验，连集合名都还没看。

紧接着两行赋值值得留意：`t.schema.AutoID = false` 与 `t.schema.DbName = t.GetDbName()`。前者是把集合级的 `auto_id` 字段清掉，因为这个版本里 AutoID 是**字段级**语义（`FieldSchema.auto_id`），集合级那个是历史残留；后者是把库名补进 schema，让后续所有环节（元数据、消息、日志）都从同一处取库名，不必再回头问请求。

另有一处分支在处理"恢复"场景：当 `properties` 里带 `preserve_field_ids` 时，schema 里可能已经包含动态字段与 namespace 字段，`takePreservedSystemFields` 会把它们先摘出来单独持有，让后续的用户字段校验只看真正的用户声明，最后 `t.schema.Fields = append(t.schema.Fields, preservedSystemFields...)` 再放回去。这条路径解释了一个容易误读的现象：同一个校验函数在"新建"和"恢复"两条路上看到的东西不一样。

### 第二步：数量上限先拦

字段内容一个都没看之前，先看规模，三段按源码里的顺序：

- `t.ShardsNum` 与 `ProxyCfg.MaxShardNum` 比；
- `typeutil.GetTotalFieldsNum(t.schema)` 与 `ProxyCfg.MaxFieldNum` 比。注意这个函数把结构体数组算成"1 加子字段数"，因为结构体字段本身也占一个字段槽；
- `len(typeutil.GetVectorFieldSchemas(t.schema))` 与 `ProxyCfg.MaxVectorFieldNum` 比。

顺序有讲究：**先判总量再判内容**，因为遍历一份上万个字段的 schema 做逐字段校验本身就是攻击面。上限值来自 `pkg/util/paramtable` 的 `proxy.maxShardNum`、`proxy.maxFieldNum` 与 `proxy.maxVectorFieldNum`，前两者都标了 `refreshable`。

同一步里还有一条硬约束：`vectorFields == 0` 且 `common.enableCollectionWithoutVector` 为假时，直接返回 `schema does not contain vector field`。这就是"没有向量字段的集合"为什么默认建不出来——除非显式打开那个开关（外部表场景要用它）。

### 第三步：主键必须存在且唯一

`validatePrimaryKey` 是一个单次遍历里的三重判定，顺序不能换：

1. 扫到第一个 `IsPrimaryKey` 为真的字段，记下下标；
2. 再扫到第二个，立刻返回 `there are more than one primary key, field name = ...`——错误信息里同时带前一个和后一个字段名，因为用户最常犯的错是复制粘贴时忘了改标记；
3. 对唯一那个主键判类型：只允许 `DataType_Int64` 与 `DataType_VarChar`，其余一律返回 `the data type of primary key should be Int64 or VarChar`。

遍历结束后如果下标还是 -1，说明一个主键都没有，返回 `primary key is not specified`——**只有一个例外**：外部表（`typeutil.IsExternalCollection` 为真）不会被这条判死。

这个例外是怎么成立的，顺序是关键。`PreExecute` 里的调用次序是：先 `validateReservedFieldNames`，再 `injectVirtualPKForExternalCollection`，最后才 `validatePrimaryKey`。也就是说外部表在进主键校验之前，已经被塞进一个 `__virtual_pk__`（`Int64`、`DataType_Int64`、`auto_id = true`）并**插到 `fields` 的最前面**，所以 `idx` 不会是 -1。`validatePrimaryKey` 里那条 `IsExternalCollection` 分支是兜底：万一注入没跑（比如某个内部路径直接构造 schema），也不至于把外部表判成非法。

顺序反过来就会出事：如果先注入再判保留名，用户自己写一个名叫 `__virtual_pk__` 的普通字段就能通过检查，然后和注入的字段重名——源码注释把这条写在 `validateReservedFieldNames` 上方，措辞是"必须在服务端注入虚拟主键之前调用，让检查只作用于用户输入"。

这里有一个读源码时必须留意的坑：`validatePrimaryKey`、`validateReservedFieldNames`、`validateDynamicField`、`validateMultipleVectorFields`、`ValidateFieldAutoID`、`validateDuplicatedFieldName`、`validateFieldType` **在两个包里各有一份**——`internal/proxy/ddl/util_ddl.go`（`package ddl`）与 `internal/proxy/util.go`（`package proxy`）。真正被 `CreateCollectionTask.PreExecute` 调用的是 `ddl` 包那份；`proxy` 包那份在非测试代码里没有调用点，只有 `internal/proxy/util_test.go` 还在测它，看形态像是 `ddl` 拆分时复制过去的同源副本。两份内容当前近似一致，但改动只有落在 `ddl` 那份才会影响建集。

`validatePrimaryKey` 之外还有第二道同类判定：`ValidateFieldAutoID`。它扫 `auto_id` 为真的字段，要求最多一个，且必须是主键。两者合起来表达的是同一个不变量：**主键在 schema 里只能有一个，且它的生成方式只能有一种**。

### 第四步：字段类型与逐字段参数

`validateFieldType` 先做类型级排除：`String` 不给用（提示改用 `VarChar`）、`None` 不是合法类型、`ArrayOfVector` 只能出现在结构体数组里、顶层 `Array` 不许是嵌套数组。它也会对结构体数组里的每个子字段重复判一遍，并要求子字段只能是 `Array` 或 `ArrayOfVector`。

然后是 `ValidateField` 逐字段过一遍，这是建集校验里最长的一段：

- `validateFieldName` 检查字段名字符集；
- 向量字段走 `validateDimension`：从 `type_params` 里找 `dim`，找不到就报"dimension is not defined"；`dim <= 1` 报"should be in range 2 ~"；二进制向量的维度必须是 8 的倍数且上限是 `ProxyCfg.MaxDimension` 乘 8；稠密向量上限是 `ProxyCfg.MaxDimension`；
- `VarChar` 走 `validateMaxLengthPerRow`：必须给 `max_length`，值必须落在 `(0, MaxVarCharLength]` 区间，`Text` 类型用 `MaxTextLength` 而不是 `MaxVarCharLength`；
- `Array` 走 `validateArrayFieldSchema`：元素类型合法、`max_capacity` 必须在 `(0, MaxArrayCapacity]`，元素是 `VarChar` 时还要带 `max_length`。

**注意 `dim <= 1` 这个判定**：它意味着"维度必须大于 0"这个宽松说法在源码里其实是"至少 2"。文档里常写"维度不能为 0"，实际代码拒绝的是 0 和 1 两个值。

### 第五步：字段名去重发生在结构体改名之后

`PreExecute` 里字段名去重的调用位置特别容易看漏：`validateDuplicatedFieldName` 在 `transformStructFieldNames` **之后**才被调用。

原因在 `transformStructFieldNames` 干什么：它把结构体里的子字段改名为 `结构体名[子字段名]` 的形式。改名的目的是"允许不同结构体里有同名子字段"，但改名又可能撞上用户自己写的一个真叫 `a[b]` 的普通字段。所以顺序必须是先改名、再去重——反过来的话，两条不同结构体下的 `size` 会被误判为重复。

去重本身实现很朴素：一个 `map[string]bool` 累加所有普通字段名、结构体名、子字段名，撞了就报 `duplicated field name %s found`。朴素但也意味着**它是全局的**，不区分命名空间。

### 第六步：动态字段与多向量字段的两次判定

`validateDynamicField` 一共七行：遍历 `fields`，任何 `is_dynamic` 为真的字段都返回 `cannot explicitly set a field as a dynamic field`。它拦的是"用户自己造动态字段"，真实动态字段由 RootCoord 事后追加，那时这条校验已经跑完了——**校验顺序本身就是权限边界**。

`validateMultipleVectorFields` 是新旧版本的分水岭。它遍历字段，遇到第二个向量字段时看包级常量 `enableMultipleVectorFields`：这个常量在 `ddl` 包里（`internal/proxy/ddl/util_ddl.go` 的 `const` 块）被硬编码为 `true`，`proxy` 包那份副本也一样，所以这个版本**支持多向量字段**，函数里的报错分支永远不会走到。留着这段代码是为了在需要退回单向量模式的构建里还能用——读代码时要看清"这个分支现在是死代码"，否则会以为建集时真的限制了一个向量字段。

同一个常量还被查询侧复用：`internal/proxy/impl.go` 与 `internal/proxy/dql/task_search.go` 里都有 `if enableMultipleVectorFields && len(vecFields) > 1` 这样的分支。它们的语义是"**既然支持多向量，那么多个向量字段并存时就必须显式指定 `anns_field`**"，缺了就报 `multiple vector fields exist, please specify anns_field in search_params`。所以这个常量不只是建集校验开关，还是"搜索请求能不能靠 schema 推断出目标向量"的前提条件：单向量时代可以省掉 `anns_field`，多向量时代省不掉。

真正限制向量字段数量的是上一步的 `MaxVectorFieldNum`，默认值来自配置而非这个常量。

### 第七步：RootCoord 把同一份校验再走一遍

Proxy 校验完，请求经 `mixCoord.CreateCollection` 到 RootCoord，`internal/rootcoord/create_collection_task.go` 的 `validateSchema` 从头再判一次。

这不是重复劳动，是**纵深防御**。源码注释把理由写得很直白：Proxy 提前拒绝是为了让客户端先拿到错误，而 RootCoord 才是决策方，所以即便集群里的 Proxy 配置不一致，闸门也依然成立。典型例子是"schema 里必须有向量字段"这条：Proxy 判了一次，RootCoord 也判了一次，两边读的是各自的 `common.enableCollectionWithoutVector` 配置。

RootCoord 这边多出来的判定有：

- `t.Req.GetCollectionName() != schema.GetName()` 时拒绝。**集合名有两个来源**——请求字段与 schema 内部字段，二者必须一致，不一致就是客户端拼装出了问题。
- `checkFieldSchema`：主键不许 `nullable`、主键不许有 `default_value`、`default_value` 的类型必须与字段类型严格匹配（`Int16` 还要判范围）、`VarChar` 的默认值长度不许超过 `max_length`、`JSON` 的默认值必须是合法的 map 形态。
- `hasSystemFields`：拒绝用户把字段命名为 `RowID`、`Timestamp`、`$meta`、`$namespace_id`。
- `validateStructArrayFieldDataType`：结构体数组的子字段只能是 `Array` 或 `ArrayOfVector`，且 `element_type` 必须是合法枚举值。
- `validateFieldDataType`：最后兜底判一次 `DataType_name` 里有没有这个枚举值。

### 第八步：追加动态字段

`prepareSchema` 在校验通过后才调 `appendDynamicField`。顺序再一次是关键：**先校验用户声明，再注入系统列**。如果反过来，用户声明的 `$meta` 就会和注入的撞名。

追加时机也决定了动态字段拿不到"分配 ID"的正常路径——它在 `assignFieldAndFunctionID` 之前被追加，所以会参与 ID 分配。而 `preserve_field_ids` 恢复路径下，动态字段的 ID 是从事先摘出来的 `preservedDynamicFieldID` 里还原的，因为恢复必须保持历史段文件的列 ID 不变。

### 第九步：分配字段 ID 并把函数名翻成 ID

`assignFieldAndFunctionID` 用两个计数器走完整个字段树：先普通字段（`idx` 从 0 递增，`field_id = idx + StartOfUserFieldID`），再结构体数组（结构体本身占一个，其子字段接着往下排）。`StartOfUserFieldID` 是 100，所以在 Milvus 里用户字段的 ID 永远 `>= 100`，0 与 1 被 `RowID` 和 `Timestamp` 占用。

紧接着 `assignFunctionIDsFromFieldNames` 把 `functions` 里的字段名翻成 ID：先建一张"名字到 ID"的表（普通字段加子字段），再逐函数解析 `InputFieldNames` 与 `OutputFieldNames`。任何一个名字找不到就报 `input field %s of function %s not found`。**这就是为什么函数声明必须用名字而不是 ID**——用户根本不知道 ID 会长什么样。

### 第十步：追加系统字段

最后一步 `appendSysFields` 往字段数组末尾追加两个 `Int64` 字段：`RowID`（`field_id = 0`）与 `Timestamp`（`field_id = 1`），都是 `is_primary_key = false`。它们不是用户能写的数据，而是 segcore 用来做行定位与 MVCC 的系统列。

追加之后 schema 的 `fields` 数组就定型了：用户字段 + 动态字段（可能没有）+ namespace 字段（可能没有）+ 两个系统字段。

同一段收尾代码里还有三处不太显眼但会影响后续判定的写入。`appendConsistecyLevel` 把请求里的 `ConsistencyLevel` 写进请求自带的 `properties`（键是 `consistency_level`）：已有合法值就原样保留，键在但值不合法就覆盖，键不存在就补一条。然后 `prepareSchema` 末尾把 `stripCreateOnlyProperties(t.Req.GetProperties())` 的结果整体赋给 `CollectionSchema.Properties`——所以一致性级别虽然长得像建集参数，落地时其实是 schema 属性。`updateMaxFieldIDProperty` 往同一批 properties 里写 `max_field_id`，值取 `maxAssignedFieldIDFromSchema` 算出的最大字段 ID（若请求里已有更大的值就保留更大的），作用是让后续 `AddCollectionField` 知道从哪个号往后接着分，不必再扫一遍全字段。最后 `t.body.CollectionSchema.Version = 0` 把版本号归零，交给元数据层在提交时给一个真实版本。

这三处合起来说明一件事：**`properties` 是 schema 的第二本账**。字段声明在 `fields` 里，而"这批字段的全局编号用到了几号""这个集合按什么一致性级别服务"这类派生信息在 `properties` 里。读 schema 时只看 `fields` 是不够的。

### 第十一步：写入路径怎么用这份 schema

Proxy 的 `InsertTask` 走 `colInfo.GetWriteSchema(ctx)` 拿 schema。这个方法在 `internal/proxy/metacache/schema_cache.go` 里，注释写明它**包含系统字段**，与发布给读路径的版本不同。

拿到之后逐项用：`typeutil.GetPrimaryFieldSchema` 取主键、`checkPrimaryFieldData` 校验主键数据（AutoID 时自动生成、非 AutoID 时要求必须有）、`checkDynamicFieldData` 校验动态字段的键名不能与静态字段撞、`checkAndFlattenStructFieldData` 把结构体数组摊平成普通列。每一处都直接读 schema 的 `fields`，没有第二份字段清单。

数据节点侧则是另一条链：`internal/flushcommon/writebuffer/write_buffer.go` 构造写缓冲时调 `metacache.GetSchema(0)`，用 `typeutil.EstimateSizePerRecord` 算出单行估算大小作为缓冲阈值；建段缓冲时用 `wb.metaCache.GetSchema(timetick)`。`SchemaManager` 接口（定义在 `internal/flushcommon/metacache/schema.go`）只有一个 `GetSchema(timetick)` 方法，注释说明它按时间戳取对应版本的 schema——**这是 schema 变更后 flush 仍能写出正确列的原因**：老段用老 schema，新段用新 schema。

### 第十二步：查询路径怎么用同一份 schema

查询节点在 `internal/querynodev2/segments/collection.go` 的 `newCollection` 里用这份 schema 构造 `CCollection`，注释里写着 segcore 的入口是 `NewCollection(const char* schema_proto_blob)`——**schema 是以 protobuf 字节直接交给 C++ 内核的**，Go 侧只做包装。这也解释了为什么 `DataType` 枚举必须在 Go 与 C++ 两边严格对齐。

与写路径的差别在于过滤：Proxy 的 `loadCollectionSchema` 会用 `common.IsSystemField` 把系统字段剔掉，得到的是"读 schema"。所以同一份数据，写路径看到 `RowID`/`Timestamp`，读路径看不到——**"有没有系统字段"是两条路径的分界线**。

`SchemaInfo` 构造时还会调 `typeutil.CreateSchemaHelper`，后者再做一轮去重与唯一性判定（`duplicated fieldName`、`duplicated fieldID`、`primary key is not unique`）。源码注释说明这是防御性的：走到这一步还出现重复，说明 RootCoord 有 bug，所以要报成可重试的内部错误，而不是留个 nil helper 让后面空指针崩掉。

## 一次操作里数据怎么变

拿一次具体的建集走完：用户声明三个字段——`id`（`Int64`，主键，AutoID）、`title`（`VarChar`，`max_length = 200`）、`vec`（`FloatVector`，`dim = 768`），并打开 `enable_dynamic_field`。

| 步 | 动作 | `fields` 数组 | 动态字段 | 字段 ID |
|---|---|---|---|---|
| 0 | 起点：用户声明 | `[id, title, vec]`，全部 `field_id = 0` | 无 | 未分配 |
| 1 | Proxy 反序列化 | 同上，`db_name` 被写入 | 无 | 未分配 |
| 2 | 数量与向量字段检查 | 未动 | 未动 | 未分配 |
| 3 | `validatePrimaryKey` 通过 | 未动 | 未动 | 未分配 |
| 4 | `ValidateField` 逐字段过 | 未动 | 未动 | 未分配 |
| 5 | `validateDuplicatedFieldName` 通过 | 未动 | 未动 | 未分配 |
| 6 | RootCoord `validateSchema` 通过 | 未动 | 未动 | 未分配 |
| 7 | `appendDynamicField` | `[id, title, vec, $meta]` | 出现，`JSON`，可空 | 未分配 |
| 8 | `assignFieldAndFunctionID` | 同上 | 同上 | `id=100, title=101, vec=102, $meta=103` |
| 9 | `appendSysFields` | `[id, title, vec, $meta, RowID, Timestamp]` | 同上 | `RowID=0, Timestamp=1` |

三点值得留意。

**第一步到第六步，`fields` 数组一个元素都没变。** 所有校验都是只读的，包括那些看起来会改东西的——`transformStructFieldNames` 改的是名字，而这份 schema 里没有结构体字段，所以它什么都不做。

**动态字段在第七步才出现，而它在数组里的位置决定了一切。** 因为它排在 `vec` 之后、系统字段之前，所以它的 `field_id` 是 103。如果实现改成"追加到最前面"，历史段文件的列顺序就会整体错位。

**字段 ID 的分配只发生一次，在第八步。** 此后无论多少节点读这份 schema，读到的都是 `100/101/102/103`。这就是为什么 `preserve_field_ids` 那条恢复路径要小心翼翼地把动态字段的 ID 从 `preservedDynamicFieldID` 还原——它跳过了分配这一步，必须自己把正确答案填进去。

<figure class="wiki-viz" data-viz="milvus-datatype-matrix" data-kind="matrix-grid" data-title="字段类型矩阵：标量、向量、稀疏与动态字段的组合"></figure>

### 为什么校验必须先于注入

如果先追加 `$meta` 再校验，会出两个问题。其一，`validateFieldType` 会看到这个 `JSON` 字段，虽然它能过，但用户自己写的 `$meta` 就查不出来了——两个同名字段会同时存在，直到去重环节才报错，错误信息会莫名其妙。其二，`validateDuplicatedFieldName` 会把注入的字段算进去，若用户恰好有个字段叫 `$meta`，报错会指向"重复"，而不是"这是保留名"。

所以 `hasSystemFields`（RootCoord）与 `validateReservedFieldNames`（Proxy）必须在注入之前跑，而注入之后也不再重跑一遍全量校验。**校验的边界就是权限的边界**：注入进来的系统列天生可信，不参与用户级检查。

### 为什么字段 ID 由 RootCoord 分而不是客户端给

因为客户端给的 ID 无法协调。三个客户端并发建三个集合，各自从 100 开始编号毫无问题；但如果允许客户端指定 ID，一旦有人写 0 或 1，就与 `RowID`/`Timestamp` 撞了，而且没有任何一层会拦住它——`validateReservedFieldNames` 拦的是**名字**，不拦 ID。

由 RootCoord 统一分配还带来一个隐含保证：**同一个 schema 在同一集合内，字段 ID 与字段顺序一一对应且稳定**。这让按 ID 排序的列式存储可以放心地假设"第 i 列就是这个集合的第 i 个字段"。

<figure class="wiki-viz" data-viz="milvus-create-validation" data-kind="flow-chart" data-title="建集校验主键唯一与向量字段唯一的分支"></figure>

## 关键取舍

### 取舍一：约束放在建集，代价是"改不了"

主键唯一、类型受限、维度必须写、`VarChar` 必须给 `max_length`——这些全部在建集时判死。好处是运行时零疑惑：写入路径拿到 schema 就可以假设它是自洽的，不需要"这次写入的主键类型对不对"这类检查。

代价很直接：**建集之后再想改就是不可能**。想给 `VarChar` 换个更长的 `max_length`、想把 `Int32` 换成 `Int64`、想给已有集合加主键——都只能新建集合、迁数据、切流量。Milvus 后来的 `AddCollectionField` 只允许"加字段"这一种操作，而且是有限制的加法，不是通用的 schema 演进。

换成"宽松建集、写入时再判"会怎样：建集快，但错误暴露在最贵的地方——批量导入跑到第 800 万行才发现主键声明有问题。**这个交换是把痛苦从"运行时"搬到"设计时"**，对向量库这种"导入即重资产"的场景是划算的。

### 取舍二：动态字段落地成真实列，代价是每次读都要多一列

`enable_dynamic_field` 打开后，所有节点都要处理多出来的一列 `JSON`。写路径多一次打包（把零散键值对塞进一个 map 序列化），读路径多一次解包（从 `$meta` 里按路径取值）。存储上，即使一条记录没有任何动态字段，`$meta` 列也占位（默认值 `{}`）。

换成"动态字段完全不进 schema，读写时旁路处理"会怎样：静态路径更快，但每一个需要"遍历所有字段"的地方（列式序列化、schema 校验、字段名映射）都要写两套逻辑，而且动态字段就失去了 `field_id`，无法参与统一的列寻址。**用一个恒定的额外列换掉一整套旁路逻辑**，这是把特例变成常规项的经典做法。

### 取舍三：校验在两个进程各做一遍

Proxy 判一遍、RootCoord 再判一遍，两处代码有重叠但不完全一致（RootCoord 多了默认值类型匹配、系统字段名、外部表 spec 等）。代价是维护两套判定，改规则时容易漏改一处。

为什么不做成一处？因为 Proxy 是无状态、可水平扩展的层，RootCoord 是唯一决策方。如果只在 Proxy 判，一个配置被改过的 Proxy 就能绕过约束；如果只在 RootCoord 判，错误要多走一跳 RPC 才回到客户端，而且 Proxy 无法在入队前快速失败。**两处判定换掉的是"单点信任"**，代价是"规则漂移"的风险。

### 取舍四：多向量字段靠常量而不是配置

`validateMultipleVectorFields` 读的是包级常量 `enableMultipleVectorFields`，硬编码 `true`。这意味着这个分支在当前构建里是死代码，但它的存在让"退回单向量模式"只需要改一个常量。

换成配置项会怎样：运维可以在运行时关掉多向量支持，听起来更灵活——但对一个已经被历史数据依赖的特性，运行时关掉只会让老集合加载失败。**把"能力开关"做成编译期常量，是一种诚实的表达：这个能力已经不能回头了**。

## 边界与常见误解

**误解一：以为 `enable_dynamic_field` 只是个校验开关。** 它实际会改变 schema 的字段数组——RootCoord 的 `appendDynamicField` 会追加一个 `name = "$meta"`、`data_type = JSON`、`is_dynamic = true` 的真实字段。所以"开了动态字段的集合"和"没开的集合"，段文件里的列数不一样。

**误解二：以为维度可以是 1。** `validateDimension` 里判的是 `dim <= 1` 就报错，不是 `dim <= 0`。也就是说维度 1 的向量建不出来。二进制向量还额外要求维度是 8 的倍数。

**误解三：以为稀疏向量也要写 `dim`。** 恰好相反：`validateDimension` 对 `SparseFloatVector` 是先判"有没有 `dim`"，有就报 `dim should not be specified for sparse vector field`。稀疏向量的维度由数据决定，声明固定维度是自相矛盾。

**误解四：以为 `String` 类型可用。** `validateFieldType` 会把 `DataType_String` 直接拒掉，提示"please use VarChar type instead"。枚举里留着 `String = 20` 是历史兼容，不是可用类型。

**误解五：以为多个向量字段会被拒绝。** 这个版本里 `enableMultipleVectorFields` 是硬编码的 `true`，`validateMultipleVectorFields` 的报错分支走不到。真正的上限是配置项 `proxy.maxVectorFieldNum`。

**误解六：以为字段名去重是按命名空间分的。** 它是全局的，而且发生在 `transformStructFieldNames` 把子字段改名为 `结构体名[子字段名]` **之后**。所以不同结构体里的同名子字段不会冲突（名字已经被改写），但用户如果真写了一个叫 `a[b]` 的普通字段，就会和结构体 `a` 的子字段 `b` 撞上。

**误解七：以为主键可以是任意标量类型。** 只有 `Int64` 与 `VarChar`。外部表是唯一例外——它可以完全没有主键，Proxy 会注入一个 `__virtual_pk__` 的虚拟 `Int64` 主键。

**误解八：以为 `auto_id` 是集合级属性。** 这个版本的 AutoID 在 `FieldSchema` 上，`ValidateFieldAutoID` 要求"最多一个字段置真，且必须是主键"。Proxy 反序列化后还会专门把集合级的 `AutoID` 清成 `false`，那是历史残留字段。

**误解九：以为 schema 里字段顺序无所谓。** 顺序决定 `field_id` 分配（`assignFieldAndFunctionID` 按数组下标加 100 递增），也决定动态字段插在哪个位置。恢复路径（`preserve_field_ids`）正是因为要保住这个对应关系，才需要单独还原动态字段与 namespace 字段的 ID。

**误解十：以为写入路径与查询路径看到的是同一份 schema。** 写路径走 `GetWriteSchema`，包含 `RowID` 与 `Timestamp`；读路径走 `loadCollectionSchema`，用 `common.IsSystemField` 把系统字段滤掉。字段数不一样，但用户字段的 ID 与顺序完全一致。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/proxy/ddl/task.go` | `PreExecute` | 建集第一道关：反序列化、数量上限、逐字段校验 |
| `internal/proxy/ddl/task.go` | `validatePartitionKey` | 分区键唯一、非主键、非空、类型受限 |
| `internal/proxy/ddl/task.go` | `validateClusteringKey` | 聚类键唯一与类型检查 |
| `internal/proxy/ddl/util_ddl.go` | `ValidateField` | 单字段全量校验：名字、维度、`max_length`、`max_capacity` |
| `internal/proxy/ddl/util_ddl.go` | `validateDimension` | 向量维度上下限，稀疏向量禁 `dim` |
| `internal/proxy/ddl/util_ddl.go` | `validateMaxLengthPerRow` | `VarChar`/`Text` 的 `max_length` 必填与区间 |
| `internal/proxy/ddl/util_ddl.go` | `ValidateFieldAutoID` | `auto_id` 只允许主键、最多一个 |
| `internal/proxy/ddl/util_ddl.go` | `validateDuplicatedFieldName` | 结构体改名之后的全局字段名去重 |
| `internal/proxy/util.go` | `validatePrimaryKey` | 主键唯一 + 类型只允许 `Int64`/`VarChar` |
| `internal/proxy/util.go` | `validateDynamicField` | 拒绝用户显式声明动态字段 |
| `internal/proxy/util.go` | `validateReservedFieldNames` | 拒绝 `RowID`/`Timestamp`/`__virtual_pk__` 等保留名 |
| `internal/proxy/util.go` | `validateMultipleVectorFields` | 多向量字段开关（常量，当前恒真） |
| `internal/rootcoord/create_collection_task.go` | `validateSchema` | 第二道关：名字一致、系统字段、默认值、结构体数组 |
| `internal/rootcoord/create_collection_task.go` | `appendDynamicField` | 追加 `$meta` 动态字段 |
| `internal/rootcoord/create_collection_task.go` | `assignFieldAndFunctionID` | 从 100 开始分配字段 ID，函数名翻 ID |
| `internal/rootcoord/create_collection_task.go` | `appendSysFields` | 追加 `RowID`(0) 与 `Timestamp`(1) |
| `pkg/util/typeutil/schema.go` | `CreateSchemaHelper` | 再判一次重复名/重复 ID/主键唯一 |
| `pkg/util/typeutil/schema.go` | `IsVectorType` | 七个向量类型的判定入口 |
| `pkg/util/typeutil/schema.go` | `GetPrimaryFieldSchema` / `GetVectorFieldSchemas` | 从 schema 取主键与向量字段清单 |
| `internal/util/schemautil/schema.go` | `NewSchemaInfo` | 建名字到 ID 的映射，缓存主键指针 |
| `internal/util/schemautil/schema.go` | `ShallowSchema` | 读 schema 的浅拷贝，字段节点仍共享 |
| `internal/flushcommon/metacache/schema.go` | `SchemaManager` | 数据节点按时间戳取 schema 版本 |
| `internal/proxy/metacache/schema_cache.go` | `GetWriteSchema` | 写 schema：包含系统字段 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：本文所有符号的出处，`internal/proxy/ddl` 与 `internal/rootcoord` 覆盖了两道建集关。
- [Milvus Schema 文档](https://milvus.io/docs/schema.md)：字段类型、主键、动态字段的用户侧说明，与本文的枚举取值逐条对得上。
- [Milvus 数据类型参考](https://milvus.io/docs/supported_data_types.md)：`DataType` 各值的语义与限制。
- [milvus-proto 仓](https://github.com/milvus-io/milvus-proto)：`schemapb.CollectionSchema` 与 `FieldSchema` 的 protobuf 定义源头。

## 与主核 / AI 的关系

主核 `engine/db/` 的 catalog 里，表结构是"`sys_table` 一行 + `sys_column` 每列一行"（`ColDesc` 数组深拷贝进 catalog），列身份靠 `table_id` 加列序号；Milvus 的 `CollectionSchema` 是"一个 protobuf 消息里的有序数组"，字段身份靠整数 ID。两者解决的问题一样——给字节流一套解释器——但存法不同：主核把列元数据落成可以按行读写的系统表，Milvus 把整份 schema 作为一个消息原子提交。

四条工程启示：

1. **契约要在最便宜的地方判死。** 主键唯一、维度非零这类约束，建集时判一次的代价是 O(字段数)，留到写入时判的代价是 O(行数 × 重试次数)。给 agent 设计接口时，"能不能提前失败"应该和"能不能成功"一样是硬需求。
2. **系统注入的字段必须和用户字段走不同的校验路径。** `$meta`、`RowID`、`Timestamp` 这些由服务端追加的列如果混进用户校验，会同时产生"误报"和"漏报"。用"注入前校验、注入后不再校验"来划分边界，比给每个字段打一个 `isSystem` 标记更不容易漏。
3. **枚举值跨语言时必须有一份权威镜像。** `DataType` 在 Go 的 `schemapb` 与 C++ 的 `Types.h` 里各有一份，数值必须一致。这类"两份字面量必须相同"的约定，靠人记是记不住的，得靠测试或代码生成。
4. **"能力开关"是常量还是配置，本身是一种表态。** `enableMultipleVectorFields = true` 这个硬编码常量，比一个可热更的配置项更诚实——它说明这个能力已经不能关。给 agent 设计开关时，把"已经不可逆"和"还需要保留退路"分开表达，能省掉大量误配。
