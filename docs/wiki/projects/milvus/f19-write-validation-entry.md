---
project: milvus
feature: write-validation-entry
title: 写入校验：类型、维度与主键冲突的入口拦截
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/dml/task_insert.go
    symbols: [InsertTask, PreExecute, checkMaxInsertSize]
  - path: internal/proxy/dml/util_dml.go
    symbols: [validateFieldDataColumns, fillFieldPropertiesOnly, checkFieldsDataBySchema, checkPrimaryFieldData, CheckDuplicatePkExist, hasDuplicates]
  - path: internal/proxy/fieldvalidator/validate_util.go
    symbols: [ValidateUtil, Validate, CheckAligned, checkFloatVectorFieldData, checkBinaryVectorFieldData, checkVarCharFieldData, WithNANCheck, WithMaxLenCheck]
  - path: internal/proxy/dml/task_upsert.go
    symbols: [UpsertTask, PreExecute]
  - path: pkg/util/merr/errors.go
    symbols: [ErrParameterInvalid, ErrParameterTooLarge, ErrCollectionSchemaMismatch, ErrDataIntegrity]
---

# 写入校验：类型、维度与主键冲突的入口拦截

## 先讲个场景

用户用 SDK 往一个集合写 1000 行，其中向量字段声明是 768 维 FloatVector，主键是 Int64，标题是最大长度 128 的 VarChar。这批数据在到达 proxy 之前只是客户端拼出来的一组列：主键列 1000 个整数、向量列若干 float、标题列若干字符串。如果向量长度写成 768 之外的数，或者标题超过 128 字，或者同一批里出现两个相同主键，这段字节一旦进了消息流，下游 datanode 会按 768 维去解读向量，可能把下一行的头部当成向量尾巴，落成一个不可读的段。

所以 Milvus 在 proxy 的入口就把这些坏数据拦下来。`InsertTask.PreExecute` 在真正分配 RowID、时间戳之前，先确认集合存在与 schema 版本一致，再按 schema 核对列名、列数、字段类型、向量维度、字符串长度、主键重复，最后才把消息交给 msgstream。这一页讲的不是"有哪些校验规则"的清单，而是这些规则**按什么顺序跑、每一步拦下哪类坏数据、报错落在哪个错误码**，以及为什么校验必须发生在落盘之前。把错误拦在入口，代价只是 proxy 多扫几遍内存；若放行到下游，一个坏段要重新加载、重新建索引，代价高得多。

Upsert 走同一套入口：`UpsertTask.PreExecute` 先做自己的 FieldOp 与主键检查，合并完字段后复用 `checkFieldsDataBySchema`、`validateFieldDataColumns`、`ValidateUtil` 与 `checkMaxInsertSize`。理解一条校验链，就能同时看懂普通插入与部分更新两扇门。两扇门的差别只在入口的额外检查——upsert 多了主键分类与字段合并——但尾段的字段校验、维度对齐与体积上限完全一致，这正是 f18 里部分更新能安全复用插入编码路径的前提。

## 一句话职责

`InsertTask.PreExecute` 与 `UpsertTask.PreExecute` 在写入入口按"存在性 → 字段集合 → 主键约束 → 类型与值 → 维度与行数 → 消息体积"的次序串联校验，任一步失败即以 `ErrParameterInvalid`、`ErrParameterTooLarge` 或 `ErrCollectionSchemaMismatch` 等错误返回，保证进入 msgstream 的消息已经能被 datanode/querynode 按 schema 正确解读，不会落盘成不可读的段。校验与物化交错进行：每道检查只在它需要的形态上跑，维度检查看的是物化后的完整列，体积检查量的是含生成字段与时间戳的最终消息。

## 机制是什么

### 校验链是一条有序流水线，不是一堆并列开关

入口校验不是一个大的 `if` 把所有规则塞进去，而是按依赖关系排成序列。先有集合与 schema（`GetCollectionInfo`/`GetWriteSchema`），才知道按什么规则校验；再确认字段列集合与 schema 对得上，才知道每个字段该用什么类型校验；然后才能查主键、查类型、查维度；最后所有字段都补齐、物化完（含函数输出字段与读回的旧字段），才能量整条消息的大小。顺序本身就是设计：早一步的规则是晚一步规则的前提，报错次序也对应着用户的改错顺序——先改集合名，再改列名，再改类型，最后改值。

### 三道大闸：集合层、列层、值层

第一道在集合层：集合名是否合法、集合是否存在、请求的 `schemaTimestamp` 是否与当前集合一致。版本不一致直接返回 `ErrCollectionSchemaMismatch`（码 109）——客户端拿着旧 schema 拼的数据，按新 schema 解读必然错位。第二道在列层：`validateFieldDataColumns` 数列数、查列名；`checkFieldsDataBySchema` 查重复字段、系统字段、缺字段与 AutoID 规则；`CheckDuplicatePkExist` 查同批主键重复。第三道在值层：`ValidateUtil.Validate` 按每字段类型分派检查，`CheckAligned` 核对行数与向量维度。三道闸分别回答"跟谁写""写哪些列""列里的字节对不对"。

### 错误码把失败分了类

所有校验错误都走 `pkg/util/merr`。`ErrParameterInvalid`（1100）是输入错误的主体，`ErrParameterMissing`（1101）管缺参，`ErrParameterTooLarge`（1102）管超限，`ErrCollectionSchemaMismatch`（109）管 schema 版本错，`ErrDataIntegrity`（1009）多用于读端解析失败。这些错误多数带 `InputError` 错误类型，因此客户端能区分"我传错了"与"服务端故障"，决定该改请求还是该重试。矩阵图会把常见的失败类型与这些码对起来。

### 校验与物化交错进行

`PreExecute` 一边校验一边改写消息：先 `genFunctionFields` 生成 BM25/MinHash 等函数输出字段，再分配 RowID 与时间戳，`addNamespaceData` 补命名空间列，`checkAndFlattenStructFieldData` 摊平结构字段，`fillFieldPropertiesOnly` 从 schema 填 `FieldId`/`Type`/`ElementType`，`NormalizeFP32ToFP16BF16VectorFieldData` 做精度转换。这意味着后面的校验看到的是**物化后的完整消息**：比如 `checkMaxInsertSize` 量的是含生成字段、RowID、时间戳在内的最终 protobuf 大小，而不是用户最初上传的那几列。校验与改写交错，是为了让每道检查看到它该看的形态。

### 主键冲突在入口就被拒

`CheckDuplicatePkExist` 只看用户这一批里的主键：先按字段名找到主键列，再按 `LongData`/`StringData` 取出切片，用泛型 `hasDuplicates[T comparable]` 建 `map[T]struct{}` 扫一遍。重复就返回 true，调用处报"duplicate primary keys are not allowed in the same batch"。它不查"主键是否已存在于集合里"——那是 upsert 的 `retrieveByPKs` 干的事（见 f18）。入口这道闸拦的是同一批内自相矛盾的数据：两条同主键记录谁先谁后没有定义，落盘只会制造两个版本竞争，不如在入口拒绝。

### 类型与维度检查收在 ValidateUtil 一处

`ValidateUtil` 持有四个开关：`checkNAN`、`checkMaxLen`、`checkOverflow`、`checkMaxCap`，由 `WithNANCheck`、`WithMaxLenCheck`、`WithOverflowCheck`、`WithMaxCapCheck` 注入。insert 与 upsert 都在最后一步用同一组选项构造它。`Validate` 先按字段类型 switch 到专门的检查函数——向量查数组是否为空与 NaN，VarChar 查最大长度，JSON 查可读性，Geometry 把 WKT 转成 WKB，ArrayOfStruct 直接 panic "unreachable, array of struct should have been flattened"（因为它本应在前面被摊平）——再统一 `fillWithValue` 与 `CheckAligned`。类型差异收在一个文件里，调用点只负责编排。

<figure class="wiki-viz" data-viz="milvus-write-validation-order" data-kind="flow-chart" data-title="写入校验的先后分支：从集合存在到列集合、主键、类型、维度与消息体积"></figure>

## 数据结构长什么样

### ValidateUtil：四个开关加一个字段集合

`ValidateUtil` 的字段是 `checkNAN`、`checkMaxLen`、`checkOverflow`、`checkMaxCap` 四个布尔，以及 `storedFields`（`typeutil.Set[string]`）。`ValidateOption` 是 `func(*ValidateUtil)`，每个 `With...Check` 选项只翻转一个布尔。`WithStoredFields` 是给 partial update 用的：它标注哪些字段是读回来的旧值，避免新加的 JSON 深度检查把"写入时合法、现在被制度判超深"的旧文档也判失败。这个细节说明校验器会随时间演进，但旧数据不该被新规则追溯处罚。

### schemaInfo 与 SchemaHelper

`schemaInfo` 包装集合的字段表与 `SchemaHelper`。`validateFieldDataColumns` 遍历 `schema.GetFields()` 数期望列数（跳过系统字段与 BM25/MinHash 输出字段），再把结构字段的子字段数加进去；`fillFieldPropertiesOnly` 用 `GetUserFieldFromNameDefaultJSON` 把 schema 里的 `FieldID`、`DataType`、`ElementType` 写回每个 `FieldData`。校验器因此不需要自己维护"类型表"——schema 是唯一的权威来源，客户端上传的 `Type` 字段会被覆盖而不是被信任。

### FieldData 的两套 valid_data 表示

写入入口先调 `validateAndNormalizeFieldDataValidData`：它把 SDK 可能同时带来的 legacy valid_data 与 field-specific valid_data 归一成一套，两者不一致就报 "field %s has different legacy and field-specific valid_data"。`Validate` 循环里再调一次 `ValidateAndNormalizeFieldDataValidData`，把归一动作压到所有检查之前。`CheckAligned` 算向量期望行数时会看 `GetFieldDataValidData(field)`：nullable 且有 validData 时用 `GetValidNumber(validData)`，否则用传入的 `numRows`——这决定了"可空向量列"里数据字节数该按有效行还是按总行算。

### 错误码常量

`pkg/util/merr/errors.go` 里 `ErrCollectionSchemaMismatch = newMilvusError("collection schema mismatch", 109, false, WithErrorType(InputError))`、`ErrParameterInvalid = newMilvusError("invalid parameter", 1100, false, WithErrorType(InputError))`、`ErrParameterMissing`（1101）与 `ErrParameterTooLarge`（1102）紧随其后，`ErrDataIntegrity` 是 1009。包装函数如 `WrapErrParameterInvalidMsg` 在 `utils.go` 里把具体消息挂到这些基码上。`merr.Code(err)` 提取码，`merr.WrapErrAsInputError` 把内部错误标成输入错误——客户端看到的错误码因此稳定，不随文案变化。把这些码与失败类型做成一张对应格（见后面的 matrix 图），用户改客户端时就能按码定位是哪道检查拒绝了自己。

### 归一化的 valid_data 是维度检查的隐含输入

`validateAndNormalizeFieldDataValidData` 在入口与 `Validate` 循环里各调用一次。它把 SDK 可能同时带来的 legacy valid_data 与 field-specific valid_data 收敛成一套表示，两种表示不一致时报 "field %s has different legacy and field-specific valid_data"。这套归一让后面的 `CheckAligned`、`fillWithValue` 与向量行数计算都只读一种 valid_data——否则"同一行在两套位图里一个有效一个无效"会让维度计算产生分歧。归一化本身不改任何值，只是把双重真相压成单一真相。

### schemaInfo 是字段属性的唯一来源

`validateFieldDataColumns` 与 `fillFieldPropertiesOnly` 都从 `schemaInfo` 取字段表。前者数期望列数（跳过系统字段与 BM25/MinHash 输出字段，加上结构子字段），后者用 `GetUserFieldFromNameDefaultJSON` 把 schema 里的 FieldID、DataType、ElementType 写回每个 FieldData。客户端上传的字段类型字段因此不是真相，而是待覆盖的占位——校验器只信 schema，不信请求自带的类型标签。这一设计把"声明与内容不符"的欺骗挡在了类型检查之前。

<figure class="wiki-viz" data-viz="milvus-write-errors-matrix" data-kind="matrix-grid" data-title="失败类型与错误码的对应格：缺字段、类型错、维度错与主键冲突各归哪道检查"></figure>

## 怎么实现的

### 第一步：集合与 schema 版本

`InsertTask.PreExecute` 先 `validateAndNormalizeFieldDataValidData`，再 `ValidateCollectionName`，用 `GetMetaCache().GetCollectionID` 与 `GetCollectionInfo` 取集合元数据。若请求带了 `schemaTimestamp` 且与 `colInfo.UpdateTimestamp` 不等，`WrapErrCollectionSchemaMisMatch` 返回 109。随后 `GetWriteSchema` 取写 schema，`ValidateTextStorageV3Enabled` 检查文本存储配置。这一步决定了后面所有校验用的字段表是哪一版。

### 第二步：生成函数字段与分配内部 ID

`genFunctionFields(ctx, insertMsg, schema, false)` 生成函数输出字段（BM25、MinHash 等）。接着 `AllocAutoID` 为每行分配 RowID，把每行的 `Timestamps` 填成 `BeginTimestamp`，`SuccIndex` 填成顺序下标。注意此时还没有做类型与维度检查——RowID 与时间戳是内部字段，不会和用户列冲突，先分配可以让后续消息已经是完整形态。

### 第三步：动态字段与结构字段的预处理

集合开启动态字段时 `checkDynamicFieldData` 校验未声明键；`addNamespaceData` 补命名空间列；`checkAndFlattenStructFieldData` 检查结构数组的元素数并把结构字段摊平成子字段。结构字段若在这里没摊平，后面的 `Validate` 遇到 `ArrayOfStruct` 会直接 panic——所以这个 panic 是"前面步骤漏做"的守卫，不是正常路径。

### 第四步：列集合校验

`checkPrimaryFieldData` 先确认 `NumRows > 0`，再调 `checkFieldsDataBySchema`。后者用 `dataNameSet` 查重复字段名，遇到系统字段报 "cannot write system field %s"；按 schema 字段循环，非主键却开 AutoID 报 "only primary key could be with AutoID enabled"，主键带默认值报 "primary key can't be with default value"；字段缺失且既不可空又无默认值时报 "fieldSchema(%s) has no corresponding fieldData pass in"，否则用 `GenEmptyFieldData` 补一列全无效值。最后核对主键至多一个、期望列数与实际列数相等。

### 第五步：主键约束与冲突

`checkPrimaryFieldData` 确认主键字段不可为 nullable，按 AutoID 配置决定取用户主键还是 `autoGenPrimaryFieldData` 生成，再用 `parsePrimaryFieldData2IDs` 转成 ID 返回。在 upsert 路径里，`CheckDuplicatePkExist` 扫同批主键：`FieldData_Scalars` 下取 `LongData` 或 `StringData`，`hasDuplicates` 用 map 去重；主键列缺失报 "must assign pk when upsert"，非标量类型报 "primary field must be scalar type"，有重复则由调用处报 "duplicate primary keys are not allowed in the same batch"。AutoID 分配后还会再查一次，防止分配出的 ID 与用户给的值撞车。

### 第六步：文本兼容性、列名与属性填充

`checkInputUtf8Compatiable` 对 VarChar 与开启 analyzer 的 Text 字段检查 UTF-8 合法性。`validateFieldDataColumns` 数期望列数（跳过 BM25/MinHash 输出、加上结构子字段），列数不符报 "len(columns) mismatch the expectColumnNum"，列名在 schema 里找不到报 "fieldName %v not exist in collection schema"。随后 `fillFieldPropertiesOnly` 把 schema 的 FieldID、DataType、ElementType 写回每个 FieldData——客户端传的 Type 在此被权威值覆盖，避免"声明是向量、实际是标量"的欺骗。

### 第七步：按类型分派的值检查

`fieldvalidator.NewValidateUtil(WithNANCheck(), WithOverflowCheck(), WithMaxLenCheck(), WithMaxCapCheck()).Validate(...)` 是值层的主入口。它对每字段先做 valid_data 归一，再用 `SchemaHelper.GetFieldFromName` 找 schema 类型，然后 switch：`checkFloatVectorFieldData` 在数据为空且字段不可空时报 "array type mismatch"，开了 NAN 检查时 `VerifyFloats32`；`checkBinaryVectorFieldData` 同理；VarChar 在 `checkMaxLen && !AutoID` 时用 `parameterutil.GetMaxLength` 与 `verifyLengthPerRow` 逐行查长度；Geometry 把 WKT 转成 WKB 并写回字段；JSON、整数、浮点、数组、Timestamptz 各有专门分支。

### 第八步：行数与维度的最终对齐

`CheckAligned` 是维度检查的落地点。向量字段用 `GetDim(fieldSchema)` 取 schema 维度，与实际 `field.GetVectors().Dim` 比较，不等报 "the dim (%d) of field data(%s) is not equal to schema dim (%d)"；再用 `funcutil.GetNumRowsOfFloatVectorField` 等按数据字节数反推行数，与 `numRows`（nullable 时按有效行数）比较，不等报 "the num_rows (%d) of field (%s) is not equal to passed num_rows (%d)"。`CheckAligned` 内部闭包 `getExpectedVectorRows` 的可空分支让"5 行里 3 行有效"的向量列按 3 行算字节，这正是可空向量紧凑布局与检查器之间的契约。

### 第九步：消息体积上限

`checkMaxInsertSize(ctx, "insert", insertMsg.Size())` 在物化完成后量整条 protobuf 消息。配置 `MaxInsertSize` 为 -1 时禁用，否则超限返回 `ErrParameterTooLarge`（1102），消息里同时带 op 名与实际大小。注释明确它必须在 proxy 端字段物化之后调用——这样生成字段、RowID、时间戳与 partial upsert 读回的旧字段都算进去。这一步拦的是"单条消息太大拖垮消息流"的资源风险，与前面拦"字节无法解读"的正确性检查互补。

### 第十步：Upsert 复用同一条尾段

`UpsertTask.PreExecute` 先解析 FieldOp、验条件写、查同批重复主键，再按 partial 与否决定要不要读旧行合并。合并完成后，它走与 insert 相同的 `checkFieldsDataBySchema`、`validateFieldDataColumns`、`fillFieldPropertiesOnly`、精度转换与 `ValidateUtil.Validate`（选项同为四个开关），最后 `checkMaxInsertSize(ctx, "upsert", ...)`。区别只在 partial update 会给校验器传 `WithStoredFields` 标注读回的字段，避免新规则追溯旧数据。两条写入路径因此共享同一套入口门禁，不会出现"insert 检验、upsert 漏检"的分叉。

<figure class="wiki-viz" data-viz="milvus-write-conflict-trace" data-kind="trace-path" data-title="一条冲突写入的拦截轨迹：主键查重在落盘前完成，不产生半段数据"></figure>

## 一次操作里数据怎么变

看一个最小实例：集合有主键 Int64、标题 VarChar(128)、768 维 FloatVector 三列，用户提交 2 行，其中第 2 行主键与第 1 行重复、向量长度写成 770。

| 步 | 检查 | 输入状态 | 结果 |
|---|---|---|---|
| 0 | 客户端拼列 | pk=[7,7], vec 长度 [768,770] | 尚未进 proxy |
| 1 | 集合与 schema | schemaTimestamp 匹配 | 通过 |
| 2 | genFunctionFields / 分配 RowID | 无函数字段，2 个 RowID | 消息成形 |
| 3 | checkFieldsDataBySchema | 三列齐全、无重复列名 | 通过 |
| 4 | CheckDuplicatePkExist | pk=7 出现两次 | 返回 1100，整批拒绝 |
| 5 | （假设未重复）ValidateUtil | vec 长度 770 ≠ 768 | CheckAligned 返回 1100 |
| 6 | checkMaxInsertSize | 消息未超限 | 通过 |
| 7 | msgstream 落盘 | 无消息发出 | 磁盘没有半段数据 |

两个观察点。第一，主键冲突在第 4 步就把整批拒了，第 5 步的维度检查根本没机会跑——这就是"报错次序与用户改错顺序对应"的具体含义：先解决重复主键，再解决向量维度，一次只暴露一类问题。第二，任何一步失败都会让消息停在 proxy 内，msgstream、datanode 与对象存储完全不知情，因此不会留下"写了一半的列文件"。相比之下，若没有入口拦截，datanode 按 768 维读 770 长度的数据会把第 770 个 float 当成下一行开头，整段列错位，且错误要到查询时才暴露。

再看维度检查的边界。若向量列是 nullable 且 validData 为 `[true,false,true]`，`CheckAligned` 用 `GetValidNumber` 算出期望 2 行有效数据，只要实际字节数等于 `2*768*4` 就通过——那一行空值不占向量字节。若用户把 validData 写成全 true 却只给了 2 行字节，`the num_rows (2) is not equal to passed num_rows (3)` 会把不一致揪出来。这说明维度检查不仅看"每维多少字节"，还看"有效行数 × 每行宽度"是否自洽。nullable 向量的紧凑布局与检查器之间靠这条契约对齐：写端只存有效行的向量字节、用 validData 标记哪几行有效，读端才能靠同一份位图把值放回正确的行槽。任何一侧改了"有效行"的口径，另一侧立刻会在 CheckAligned 处报错，而不是等到查询时才发现行错位。

最后看错误码的实际使用。schema 版本过期返回 109（`ErrCollectionSchemaMismatch`），客户端应重新拉取 schema 再写；列数不对、类型错、维度错、主键重复都归 1100（`ErrParameterInvalid`），客户端应改请求；单条消息过大返回 1102（`ErrParameterTooLarge`），客户端应拆批。读端若真遇到不可解析的 binlog，报的是 `ErrDataIntegrity`（1009）——那是入口失守后的兜底信号，正常情况下不该由写入触发。

## 关键取舍

### 入口多检查几次 vs 下游少一次错乱

proxy 把校验串成十步，代价是每条写入多几次内存扫描与 map 构造；换来的是 datanode 能无条件信任消息里的行宽与列数，段不会写坏。向量库里一次坏段的修复成本远高于入口多扫一遍字节，这个取舍很明确。

### 权威 schema 覆盖客户端声明 vs 信任请求自带类型

`fillFieldPropertiesOnly` 直接用 schema 的 DataType/ElementType 覆盖 FieldData 上的同名字段。代价是客户端传错类型时报错位置更靠后（在值检查而非属性检查）；收益是杜绝"声明与内容不符"的双源真相，下游永远按 schema 解读。

### 复用同一校验器 vs 为 insert/upsert 各写一套

insert 与 upsert 共用 `ValidateUtil` 与四个开关，只给 partial upsert 加 `WithStoredFields`。代价是校验器要理解"读回来的旧字段"这个例外；收益是两条路径不会出现门禁漂移——这也是 f18 里部分更新能安全复用插入编码路径的前提。

## 边界与常见误解

**误解一：以为入口会查主键是否已存在于集合。** 不查。同批重复由 `CheckDuplicatePkExist` 拦，跨批存在性由 upsert 的 `retrieveByPKs` 判断，两者职责不同。

**误解二：以为向量维度检查发生在建集合时，写入就不再查。** 建集合锁 schema 维度，写入仍由 `CheckAligned` 逐条核对实际字节数，防止客户端拼错。

**误解三：以为 `ValidateUtil` 只有一个笼统的"校验"方法。** 它按类型 switch 到十几个专门函数，向量、VarChar、JSON、Geometry、数组各有分支；`CheckAligned` 另外统一查行数与维度。

**误解四：以为客户端传的 `FieldData.Type` 会被信任。** 不会。`fillFieldPropertiesOnly` 用 schema 值覆盖它，schema 是唯一权威。

**误解五：以为 `checkMaxInsertSize` 量的是用户上传的原始体积。** 不是。它在字段物化后调用，含生成字段、RowID、时间戳与 partial upsert 读回的旧字段。

**误解六：以为 `ArrayOfStruct` 的 panic 是正常的类型拒绝。** 不是。它是"结构字段没在前面摊平"的不变量守卫，正常路径根本到不了这个分支。

**误解七：以为所有校验失败都是同一个错误码。** 不是。schema 版本错是 109，输入错误主体是 1100，超限是 1102，读端解析失败是 1009（`ErrDataIntegrity`）。

**误解八：以为 nullable 向量按总行数算字节。** 不。`CheckAligned.getExpectedVectorRows` 在有 validData 时按有效行数算，这正是可空向量紧凑布局的契约。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/proxy/dml/task_insert.go` | `InsertTask.PreExecute` / `checkMaxInsertSize` | 校验链编排与消息体积上限 |
| `internal/proxy/dml/util_dml.go` | `validateFieldDataColumns` / `checkFieldsDataBySchema` | 列数、列名、系统字段、缺字段与 AutoID 检查 |
| `internal/proxy/dml/util_dml.go` | `checkPrimaryFieldData` / `CheckDuplicatePkExist` | 主键约束与同批冲突检查 |
| `internal/proxy/fieldvalidator/validate_util.go` | `ValidateUtil.Validate` / `CheckAligned` | 按类型分派的值检查与行宽维度对齐 |
| `internal/proxy/dml/task_upsert.go` | `UpsertTask.PreExecute` | 合并后复用同一套入口门禁 |
| `pkg/util/merr/errors.go` | `ErrParameterInvalid` / `ErrCollectionSchemaMismatch` | 错误码与输入错误分类 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`task_insert.go`、`validate_util.go`、`errors.go` 的出处。
- [Milvus 插入实体文档](https://milvus.io/docs/insert-entities.md)：主键、向量维度与字段约束的用户侧说明。
- [Milvus 错误处理文档](https://milvus.io/docs/error_code.md)：错误码与错误类型的对外约定。

## 与主核 / AI 的关系

主核 `engine/db/` 在 executor 层做类型与约束检查，坏 tuple 在写入堆页前被拒；Milvus 把同一职责前移到 proxy 的消息入口，按 schema 逐列核对后再放行。对照这一页，六条工程启示：

1. **校验要排在改写之前，但体积检查要排在物化之后。** 让 agent 设计流水线时，按"每一步需要什么形态的数据"排序，而不是把所有检查堆在开头。

2. **权威 schema 覆盖客户端声明。** 让 agent 设计协议时，不要让请求自带的类型标签成为第二真相；服务端应以元数据为准回填。

3. **错误码要能指导用户下一步动作。** 109 改 schema、1100 改请求、1102 拆批。让 agent 设计错误体系时，把"可恢复动作"编码进错误类型而不只是文案。

4. **同批冲突在入口拒，跨批存在性交给查询。** 让 agent 分配职责时，明确"批内自洽"与"全局状态"是两道不同的门。

5. **类型差异收敛到一个分派点。** `ValidateUtil` 用 type switch 加专门函数覆盖所有类型。让 agent 写校验器时，避免把类型判断散落到每个调用点。

6. **新增规则不要追溯处罚旧数据。** `WithStoredFields` 让读回的旧字段豁免新检查。让 agent 演进校验规则时，区分"新写入"与"历史数据"的适用边界。
