---
project: milvus
feature: field-constraints
title: 字段间约束：主键列禁空与向量列维度锁定
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/ddl/util_ddl.go
    symbols: [validateDimension, validatePrimaryKey, ValidateField]
  - path: internal/proxy/util.go
    symbols: [validatePrimaryKey, ValidateFieldAutoID, validateFieldDataColumns]
  - path: internal/rootcoord/util.go
    symbols: [checkFieldSchema, validateStructArrayFieldDataType]
  - path: internal/proxy/dml/util_dml.go
    symbols: [checkPrimaryFieldData, checkFieldsDataBySchema]
  - path: internal/proxy/fieldvalidator/validate_util.go
    symbols: [ValidateUtil, CheckAligned, checkFloatVectorFieldData, checkBinaryVectorFieldData]
  - path: internal/util/schemautil/schema_evolution.go
    symbols: [validateNumericBoundsEvolution, ValidateSchemaEvolution]
---

# 字段间约束：主键列禁空与向量列维度锁定

## 先讲个场景

你在建一个商品向量集合：编号是主键，标题是变长字符串，价格是浮点，向量是 768 维的 `FloatVector`。建集请求发出去，服务端很快回了成功。你开始灌数据，第一批里有一行向量只写了 767 个数——大概是哪个环节把最后一维截掉了。你以为引擎会好心补个零，或者至少报错时告诉你"缺少第 768 维"，结果拿到的是一条参数错误：`the dim (767) of field data(vec) is not equal to schema dim (768)`。它既不补零，也不指出具体哪一维，只把两个数字摆出来让你自己回去对。

你又试第二件事：把主键字段声明成可空（`Nullable` 为真），想着"有些外部数据暂时没有编号，先空着，后面再补"。这次在建集阶段就被拦了，报 `primary field not support null`。同一个"空值"概念，在标题这种普通标量列上是允许的，在主键列上却连 schema 都过不了。更奇怪的是，你想把已经建好的集合的向量维度从 768 改成 1024，中继累升级一遍，建集时明明能写的 `dim` 参数，在变更请求里却怎么也改不动——报错是 `cannot change or remove the dimension`。

这三条疑问指向同一个设计决定：Milvus 把"字段之间必须成立的关系"尽可能提前到建集那一刻判死，把"写入数据与声明一致"的校验做成写入路径上不可绕过的关卡。主键的唯一性与类型在建集期定死，向量维度在建集期锁定且演进期不许改，空值允许性按字段角色逐格决定。这一页就沿着"建集声明 → schema 落库 → 写入校验 → 演进限制"四段，把这些约束落实在哪几个函数上讲清楚，并顺带纠正一个常见误读——向量列并不是一律禁空，源码允许可空向量列，只是它走的是另一套按有效行数对齐的规则。

## 一句话职责

字段间约束把三类关系变成可执行检查：主键列唯一且类型只能是 `Int64` 或 `VarChar`、不允许 `Nullable`；稠密向量列的 `dim` 由 `validateDimension` 在建集时锁定、写入时由 `ValidateUtil.CheckAligned` 逐列比对、演进时由 `validateNumericBoundsEvolution` 禁止修改；普通标量列可通过 `Nullable` 或缺省值允许缺字段。约束分三层生效——Proxy 的 DDL 校验、RootCoord 的 schema 落库校验、写入路径的字段数据校验——任何一层不满足都直接返回参数错误，不做补零、不做隐式填充。

## 机制是什么

### 它判死的是什么

**第一，主键列的身份约束。** `validatePrimaryKey` 扫描集合的所有普通字段，遇到第二个 `IsPrimaryKey` 就报 "there are more than one primary key"，遇到类型既不是 `DataType_Int64` 也不是 `DataType_VarChar` 就报 "the data type of primary key should be Int64 or VarChar"；如果一个主键都没找到且集合不是外部集合，同样报错。建集时判死这些，写入路径就不必每次重问"这次的主键类型对不对"。

**第二，主键列的禁空约束。** RootCoord 的 `checkFieldSchema` 里有一条 `if fieldSchema.GetNullable() && fieldSchema.IsPrimaryKey`，命中就报 "primary field not support null"。Proxy 的 `checkPrimaryFieldData` 在写入期又查一遍：先 `GetPrimaryFieldSchema` 取出主键定义，再 `if primaryFieldSchema.GetNullable()` 报同样的错。两道检查一前一后，前者让非法 schema 进不了元数据，后者让写入侧不必信任上游传来的 schema。

**第三，向量列的维度约束。** `validateDimension` 从字段的 `TypeParams` 里找 `DimKey`，找不到报 "dimension is not defined"，值解析失败报类型错，`dim <= 1` 报 "should be in range 2 ~"，稠密向量的上限是 `ProxyCfg.MaxDimension`、二进制向量的上限是这个值乘 8 且必须是 8 的倍数。稀疏向量完全相反：`IsSparseFloatVectorType` 命中时只要 `TypeParams` 里出现 `dim` 就报 "dim should not be specified for sparse vector field"——因为它的维度由数据推导，不是声明出来的。

### 它不解决什么

- **不补零、不拉伸。** 写入的 `Dim` 与 schema 的 `dim` 不一致时，`CheckAligned` 直接返回参数错误，没有任何"把 767 补到 768"的兜底。
- **不校验字段之间的业务关系。** 价格必须大于零、标题长度与类目匹配这类语义不在这一层；这里只管字段的身份、类型、可空性与维度。
- **不校验向量数值本身的正负或有限性。** 那是字段值校验器的事；维度对齐只比较元数据里的 `Dim`。
- **不允许多主键。** 复合主键在源码里明确不支持，`primaryKeyNum > 1` 直接报错。
- **不把"向量列禁空"当铁律。** 向量字段同样可以声明 `Nullable`（f02 里讲过可空向量列的 `LogicalToPhysicalMapping`）；真正禁空的是主键列，以及未声明 `Nullable`、又没缺省值的任何非空列。

### 上下游是谁

- **上游**：建集请求里的 `CollectionSchema`、`FieldSchema`、`TypeParams`，以及变更请求里的 `AlterCollectionSchema` 计划。
- **下游**：写入任务 `InsertTask` 的 `checkPrimaryFieldData`、字段值校验器 `ValidateUtil`、segcore 侧把 proto 列转成 Arrow 列的路径。维度信息一路传到 C++ 侧的 `field_meta->get_dim()`，成为最后一道一致性检查的基准。
- **邻居**：分区键、聚类键、动态字段各有自己的身份校验，与主键/维度约束并列在同一批 DDL 校验函数里，但互不依赖。

<figure class="wiki-viz" data-viz="milvus-constraint-null-matrix" data-kind="matrix-grid" data-title="字段类型 × 空值允许性判定格：主键列禁空、普通列可空、向量列按有效行数对齐"></figure>

## 数据结构长什么样

### 约束存在哪里

`FieldSchema` 里与这一页直接相关的字段是 `IsPrimaryKey`、`DataType`、`AutoID`、`Nullable`、`DefaultValue`、`TypeParams` 和 `ElementType`。它们分三类角色：`IsPrimaryKey`/`AutoID` 决定主键身份，`Nullable`/`DefaultValue` 决定缺字段时怎么办，`TypeParams` 里的 `dim`/`max_length`/`max_capacity` 决定列宽上界。约束不放在独立配置里，而是跟字段定义住在一起——这样任何拿到 schema 的组件都能就地校验，不需要第二份元数据。这也意味着约束是随集合元数据一起复制的：建集成功后，Proxy、RootCoord、DataNode、QueryNode 与 segcore 看到的字段属性来自同一份 protobuf，任何一处改了本地副本都不会影响别处，反过来任何一处按本地副本做校验都可能与别处不一致——所以 Milvus 的策略是让所有组件都只读这份 schema，把"谁能改 schema"收敛到 DDL 流程一条路径上。

| 属性 | 归属 | 建集期校验 | 写入期用途 |
|---|---|---|---|
| `IsPrimaryKey` | 字段身份 | `validatePrimaryKey` 限唯一、类型白名单 | `checkPrimaryFieldData` 决定主键值来源 |
| `Nullable` | 字段可空性 | `checkFieldSchema` 禁止主键为真 | 缺字段时补空列、有效位图对齐 |
| `DefaultValue` | 缺字段回填 | 主键禁用；类型必须与字段类型匹配 | `checkFieldsDataBySchema` 用 `GenEmptyFieldData` 补列 |
| `TypeParams[dim]` | 向量列宽 | `validateDimension` 锁定 2 ~ MaxDimension | `CheckAligned` 比对请求 `Dim` |
| `AutoID` | 主键生成方式 | 只主键可开 | 自增分支从行号生成主键 |

### 建集期的维度参数

`validateDimension` 关注的只是 `TypeParams` 里键为 `DimKey` 的那一对值。它通过 `strconv.ParseInt` 解析成 `int64`，所以 "768abc" 这种值报的是解析错，而不是维度错。解析出来之后按向量类型分三条路：二进制向量看 `IsBinaryVectorType`，要求 `dim % 8 == 0` 且不超过 `MaxDimension * 8`；稠密浮点向量不超过 `MaxDimension`；`ArrayOfVector` 的维度按元素类型走同样的分支。稀疏向量是最特殊的一条：`TypeParams` 里根本不许出现 `dim`。这套判断是纯静态的——它只读 schema，不接触任何实际数据。

### 写入列的 Dim 与 ValidData

写入请求里的向量放在 `VectorField` 里，`Dim` 是它的元数据字段，实际数据按类型存在 `FloatArray`、`BinaryVector`、`Float16Array`、`BFloat16Array` 或 `VectorArray` 里。可空列额外带 `ValidData`：一个与逻辑行数对齐的布尔位图。`ValidateUtil.Validate` 一进来先调 `ValidateAndNormalizeFieldDataValidData`，确认新旧两处有效性表示一致；不一致报 "field %s has different legacy and field-specific valid_data"。这是维度对齐之外的另一条隐形约束——同一份数据不能在两处声称不同的有效性。

### 可空向量列的逻辑到物理映射

C++ 侧的 `FieldDataVectorImpl` 里有一层 `LogicalToPhysicalMapping`：可空向量列的数据缓冲按 `valid_count * dim` 分配，行位图按 `(num_rows + 7) / 8` 字节分配，逻辑行号经 `get_physical_offset` 换成物理偏移。有效行占比低于 10% 时映射到 `unordered_map`，否则用 `l2p_vec` 数组。这意味着"行数"在可空列里有两个口径：逻辑行数（含空行）与有效行数（有值的行）。`CheckAligned` 的 `getExpectedVectorRows` 因此对可空列取 `GetValidNumber(validData)`，而不是直接拿 `numRows`——这也是为什么"向量列禁空"是个不准确的概括：引擎明确支持可空向量列，只是对齐规则更复杂。

### 稀疏列为什么没有固定宽度

`FieldDataSparseVectorImpl` 构造时给基类传的 `dim` 是占位 1，真实维度记在 `vec_dim_` 里逐行取最大值。它同样继承有效性映射与 `resize_field_data`，所以可空性与"维度锁定"是两件正交的事：稀疏列既不锁 `dim`，也照样支持 `Nullable`。把这两件事搅在一起，就会误以为"可空=非向量"或"向量=非空"。

<figure class="wiki-viz" data-viz="milvus-constraint-dim-gate" data-kind="flow-chart" data-title="维度校验在写入入口的拦截：767 维直接被拒，不补零、不做隐式拉伸"></figure>

## 怎么实现的

### 第一步：建集期把维度写进 schema

`validateDimension` 是 `ValidateField` 的一环。它把 `DimKey` 解析成整数后先排除稀疏向量，再按上下限判定。这里有两个容易记错的数字：一是 `dim <= 1`，意味着维度 1 也被拒，不是只有 0 被拒；二是二进制向量的上限是 `MaxDimension` 乘 8，因为一个字节装 8 位。建集通过之后，`dim` 成为 schema 的一部分，随集合元数据复制到 Proxy、DataNode、QueryNode 和 segcore。

### 第二步：主键禁空的两道闸

第一道在 `checkFieldSchema`：`Nullable && IsPrimaryKey` 直接拒绝，同时拒绝主键带 `DefaultValue`。第二道在写入期的 `checkPrimaryFieldData`：先 `GetPrimaryFieldSchema`，再检查 `GetNullable()`。两道闸的措辞一样，但触发时机不同——前者让 schema 进不了元数据表，后者防御"从旧版本或外部集合读进来的 schema"。`ValidateFieldAutoID` 排在 `validatePrimaryKey` 之后，因为判断自增是否合法要先知道哪个字段是主键。

### 第三步：演进期维度不可改

`validateNumericBoundsEvolution` 把字段参数分成两类：`max_length` 与 `max_capacity` 是写入期边界，已有行不管多长都仍然可读，所以允许增大或缩小，只要不删掉或改成非正数；`dim` 不同，旧向量是按旧维度编码的字节序列，换一个新维度去解读只会得到 garbage，所以要求 `oldDim == newDim`，不满足就报 "cannot change or remove the dimension"。注释里直接写了这句理由。这条规则让"事后拉长向量列"在 API 层面就不可能，而不是靠数据迁移兜底。

### 第四步：写入期先查字段齐全

`checkPrimaryFieldData` 调 `checkFieldsDataBySchema` 先做一轮结构校验：重复字段名直接拒；系统字段不允许客户端写入；非主键字段开 `AutoID` 直接拒；主键数量大于一直接拒；主键不能带缺省值。然后逐字段比对——缺字段时，若该字段是可空的或有缺省值，用 `GenEmptyFieldData` 补一列全空数据并把 `ValidData` 设成全 false；若两者都没有，报 "fieldSchema(%s) has no corresponding fieldData pass in"。最后比对 `expectedNum` 与 `actualNum`，多传字段也拒。这一轮结束，写入数据的"形状"已经和 schema 一致。

### 第五步：主键数据落地

结构校验通过后，`checkPrimaryFieldData` 才决定主键值从哪来。非自增，或自增但配置允许显式传值，就走 `GetPrimaryFieldData` 从请求里取；自增且没带主键，则先确认请求里没有主键字段，再用 `autoGenPrimaryFieldData` 从行号生成。收尾调用 `parsePrimaryFieldData2IDs` 把主键列转成返回给客户端的 `IDs`。注意此时只是"主键列存在且形状对"，主键值是否为空由字段值校验器的 `CheckValidData` 处理，两者是不同层的检查。

### 第六步：维度对齐发生在字段值校验之后

`InsertTask` 接着调 `validateFieldDataColumns`，然后交给 `ValidateUtil.Validate`。它按字段类型分派到 `checkFloatVectorFieldData`、`checkBinaryVectorFieldData` 等具体校验，最后统一走 `CheckAligned`。后者为每个向量类型算一次 `typeutil.GetDim(fieldSchema)`，再取请求里 `VectorField.Dim`，不等就用 `errDimMismatch` 报 "the dim (%d) of field data(%s) is not equal to schema dim (%d)"。`ArrayOfVector` 更严格：除了外层 `Dim`，还逐行检查 `vector.GetDim() != dim`，因为每一行的向量元素都可能带自己的维度元数据。

### 第七步：C++ 侧还有最后一道

segcore 把插入列转成 Arrow 列时，`arrow_field_utils.cpp` 对 `VECTOR_ARRAY` 再比一次 `row.dim()` 与 `field_meta->get_dim()`，不一致报 "VECTOR_ARRAY row type or dimension does not match schema"。这道检查的存在说明维度一致性不是只靠 Proxy 把关——跨组件传递后，消费端仍会独立验证，避免坏数据在存储层被误解读。

### 第八步：稀疏向量走例外分支

`checkSparseFloatVectorFieldData` 不比对固定维度，因为稀疏列的 `Dim` 本来就不在 schema 里。它的约束换成另一套：下标严格升序、值有限且非负。所以"维度锁定"只针对稠密向量；把稀疏列也套进 `validateDimension` 会在建集期就被拒，这正是 f07 讲过的分支。

## 一次操作里数据怎么变

拿上面那个 768 维集合走一遍：客户端一次插入 100 行，其中第 42 行的 `vec` 只有 767 个数，且这一行主键字段没填。

| 步 | 位置 | 动作 | 结果 |
|---|---|---|---|
| 0 | 建集期 | `validateDimension` 锁定 `dim=768` | schema 带上 `DimKey=768` |
| 1 | 建集期 | `checkFieldSchema` 验主键 `Nullable=false` | 通过；若声明可空则此步就拒 |
| 2 | 写入任务 | `AllocAutoID` 分配系统行号 | 与主键值是两套编号 |
| 3 | 写入任务 | `checkFieldsDataBySchema` 发现主键列缺失 | 主键非 nullable、无缺省值，本应在这里被拒 |
| 4 | 假设主键补齐 | `checkPrimaryFieldData` 取主键、生成 `IDs` | 形状校验通过 |
| 5 | 字段值校验 | `ValidateUtil.Validate` 分派到 `checkFloatVectorFieldData` | 类型检查通过 |
| 6 | 对齐检查 | `CheckAligned` 比较 `Dim=767` 与 `schema dim=768` | 返回 `errDimMismatch`，整批失败 |
| 7 | segcore（未到达） | `arrow_field_utils.cpp` 的维度复核 | 因为第 6 步失败，永远不会执行 |

这张表要读出两件事。第一，约束是分层生效的：主键缺失在结构校验层就被挡，维度不符则要到对齐层才被挡；两者报错文案不同、触发函数不同，排障时看错误措辞就能定位到哪一层。第二，整批写入是原子的——第 42 行坏掉导致 `CheckAligned` 返回错误，前面 41 行不会因为已经过了一部分校验就被单独放行。清单里"先查维度再查空值"的说法与实际顺序不符：写入期是先做字段齐全与主键结构校验，再做维度对齐；主键的空值约束更早在建集期就判死了。

再把两种失败路径并排放，会更清楚"报错指向哪道检查"：

| 坏输入 | 停在哪一层 | 错误文案关键词 | 已发生的副作用 |
|---|---|---|---|
| 主键字段声明成 `Nullable` | 建集期 `checkFieldSchema` | `primary field not support null` | 集合元数据尚未写入，无副作用 |
| 一批数据缺主键列 | 写入期 `checkFieldsDataBySchema` | `has no corresponding fieldData pass in` | 系统 RowID 与时间戳已分配，但整批不会下发 |
| `vec` 的 `Dim=767` | 写入期 `CheckAligned` | `not equal to schema dim` | 主键 `IDs` 已算出、字段值校验已跑完，仍整批失败 |
| 建好后请求把 dim 改成 1024 | DDL 演进期 `validateNumericBoundsEvolution` | `cannot change or remove the dimension` | 变更计划未提交，旧集合完全不变 |

一个容易忽略的细节是：维度错误发生在主键 `IDs` 算出之后。也就是说客户端看到的失败请求不会推进任何数据，但 Proxy 内部已经为它消耗过一次主键分配号段；这是"校验靠后"的隐性成本。反过来看，把维度检查提前到 `checkFieldsDataBySchema` 也并不划算——那一步只按 schema 检查列的形状，不解析 `VectorField` 的类型，强行提前就得把字段值分派逻辑复制一遍。Milvus 选择让每个校验只做自己最擅长的事，代价是失败时前面的工作会白做。

<figure class="wiki-viz" data-viz="milvus-constraint-bad-vector-trace" data-kind="trace-path" data-title="一条 767 维坏向量从写入到被拒的轨迹：结构校验先于维度对齐"></figure>

## 关键取舍

### 取舍一：建集判死 vs 写入校验

把主键类型、唯一性、维度上下限放在建集期，代价是集合一旦建好这些属性就不能改；换来的是写入路径面对的是一个已自洽的 schema，`checkFieldsDataBySchema` 和 `CheckAligned` 只需要做"数据与声明是否一致"的比对，不必重新讨论声明本身是否合理。Milvus 明显偏向前者——一个 768 维集合建好后，1024 维的数据没有任何入口能挤进来。

### 取舍二：`dim` 不可变 vs `max_length` 可伸缩

`validateNumericBoundsEvolution` 把两者分开，是理解"为什么维度锁死而字符串长度能改"的钥匙。`max_length` 只限制新写入的数据，旧行按自己当时的字节读出来仍然合法；`dim` 决定怎么解读一段定长字节，改了它旧行就成 garbage。这个区分不是偏好，而是由编码方式决定的物理事实。

### 取舍三：把空值决定权交给字段角色

主键禁空是因为它承担身份；普通标量可空是因为业务上确实有"未知"；向量列可空但要按有效行数对齐，是因为空行不占数据缓冲。引擎没有一刀切地禁掉所有空值，而是让 `Nullable`、`DefaultValue`、`ValidData` 三者配合，把"缺字段"和"有字段但值为空"表达成不同状态。代价是校验规则按类型分叉，读代码时要逐格确认。

## 边界与常见误解

**误解一：以为向量列一律禁空。** 源码允许向量字段 `Nullable=true`，C++ 侧有专门的 `LogicalToPhysicalMapping` 处理可空列；真正无条件禁空的是主键列，以及未声明可空且无缺省值的普通列。

**误解二：以为维度不符会被补零或截断。** `CheckAligned` 的 `errDimMismatch` 是直接报错，没有任何补齐逻辑；哪怕是最后少一个数，也不会被当零处理。

**误解三：以为维度 1 是合法的。** `validateDimension` 判断 `dim <= 1`，维度 1 同样被拒，合法下界是 2。二进制向量还额外要求 8 的倍数。

**误解四：以为稀疏向量也要在 `TypeParams` 里写 `dim`。** 恰好相反，`validateDimension` 见到稀疏字段带 `dim` 就报 "dim should not be specified"。稀疏列的维度由数据推导。

**误解五：以为建好后可以把维度从 768 改成 1024 并让旧数据自动适配。** `validateNumericBoundsEvolution` 明确拒绝，注释写明换维度解读旧向量会得到 garbage；`max_length` 能改不等于 `dim` 能改。

**误解六：以为主键空值只在写入时被检查。** 建集期 `checkFieldSchema` 就已经拒绝 `Nullable && IsPrimaryKey`；写入期 `checkPrimaryFieldData` 又查一次，是防御旧 schema，不是唯一的关卡。

**误解七：以为维度校验只在 Proxy 做一次。** `ValidateUtil.CheckAligned` 在写入侧做一次，segcore 把列转成 Arrow 时 `arrow_field_utils.cpp` 再做一次，两处的基准都是 schema 的 `dim`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/proxy/ddl/util_ddl.go` | `validateDimension` | 建集期锁定稠密向量维度、拒绝稀疏列写 `dim` |
| `internal/proxy/util.go` | `validatePrimaryKey` | 主键唯一性与类型白名单 |
| `internal/proxy/util.go` | `ValidateFieldAutoID` | 自增合法性，排在主键校验之后 |
| `internal/rootcoord/util.go` | `checkFieldSchema` | schema 落库期拒绝主键可空与主键缺省值 |
| `internal/proxy/dml/util_dml.go` | `checkFieldsDataBySchema` | 写入期字段齐全、重复字段与主键数量检查 |
| `internal/proxy/dml/util_dml.go` | `checkPrimaryFieldData` | 主键数据取值与 `IDs` 生成，含禁空复查 |
| `internal/proxy/fieldvalidator/validate_util.go` | `ValidateUtil` | 按类型分派字段值校验并补空值 |
| `internal/proxy/fieldvalidator/validate_util.go` | `CheckAligned` | 比较请求 `Dim` 与 schema `dim`，`errDimMismatch` 在此生成 |
| `internal/util/schemautil/schema_evolution.go` | `validateNumericBoundsEvolution` | 演进期禁止改维度、允许伸缩字符串边界 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`FieldSchema`、`CollectionSchema` 与全部校验函数的出处。
- [Milvus 文档：Schema](https://milvus.io/docs/schema.md)：主键、字段类型与向量维度的用户侧说明。
- [Milvus 文档：Alter Collection](https://milvus.io/docs/alter-collection.md)：哪些字段属性能改、哪些不能改的对外契约。

## 与主核 / AI 的关系

主核的列定义在写入前同样要校验类型与宽度，但把约束集中在一处 catalog 里，而不是像 Milvus 这样分散在 Proxy DDL、RootCoord schema、写入任务、字段值校验器与 segcore 五层。对照这一页，五条工程启示：

1. **身份字段的约束要在最早一层判死。** 主键禁空与唯一性在建集期就定，写入路径只面对已自洽的 schema；给 agent 设计数据结构时，"这个字段是不是身份"应该是创建期问题，不是每次写入都重新讨论的问题。

2. **不可变参数要写明理由，而不只是写死规则。** `dim` 不能改是因为旧字节无法重新解读，`max_length` 能改是因为它只影响新写入。让 agent 生成校验代码时，把"为什么这条不能改"写进注释，比单纯拒绝更能防止后来者误放宽。

3. **同一约束在不同层重复检查是有意的。** 主键禁空在建集与写入各查一次，维度在 Proxy 与 segcore 各查一次——跨组件传递后消费端独立验证，是分布式系统里防坏数据的常规做法，不要当成冗余删掉。

4. **"禁空"要按字段角色区分。** 一刀切禁空会误伤确实需要"未知"语义的标量列；一刀切允许空又会破坏主键身份。让约束跟着字段角色走，才能同时满足两者。

5. **报错文案要能定位到层。** `errDimMismatch` 带字段 dim 与 schema dim 两个数字，主键错误带字段名——这类信息让调用方一眼看出是哪一道检查失败。给 agent 写校验逻辑时，错误信息应当是可判别的诊断数据，而不是笼统的"参数错误"。
