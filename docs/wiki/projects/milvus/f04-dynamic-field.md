---
project: milvus
feature: dynamic-field
title: 动态字段：未声明列的自由写入与读取
page_type: feature
schema_version: 2
refs:
  - path: internal/rootcoord/create_collection_task.go
    symbols: [appendDynamicField, validateSchema]
  - path: internal/proxy/ddl/util_ddl.go
    symbols: [validateDynamicField]
  - path: internal/proxy/util.go
    symbols: [verifyDynamicFieldData, doCheckDynamicFieldData, checkDynamicFieldData, autoGenDynamicFieldData]
  - path: internal/proxy/dml/util_dml.go
    symbols: [doCheckDynamicFieldData, checkDynamicFieldData]
  - path: internal/proxy/dml/task_insert.go
    symbols: [InsertTask, PreExecute]
  - path: internal/proxy/dql/util_dql.go
    symbols: [translateOutputFields, GetDynamicField, ParseIdentifier]
  - path: pkg/util/typeutil/schema.go
    symbols: [GetDynamicField]
---

# 动态字段：未声明列的自由写入与读取

## 先讲个场景

你在做日志类宽表：不同业务线往同一张集合里写事件，每条事件除了固定的 `ts`、`user_id`、`event_name` 和向量之外，还会带一堆各自特有的属性——支付线带 `amount`、`currency`，埋点线带 `page_url`、`referrer`，实验线带 `variant`、`bucket`。这些属性事先无法穷举，今天加一个明天删一个。如果每加一个属性就 `AlterCollection` 加一列，运维会被拖死。

开启动态字段（`enable_dynamic_field = true`）之后，你可以直接把这些没声明过的键塞进写入对象，服务端会把它们打包进一列名为 `$meta` 的 JSON 列；查询时你可以用 `$meta["amount"]` 或直接写 `amount` 把它取回来。这里有三个值得追问的点：第一，"允许未声明列"在 schema 里到底留下了什么痕迹；第二，写入时这些键是怎么被收拢、又怎么防止覆盖固定列；第三，读取时一个没声明过的名字凭什么能被解析成 `$meta` 里的一个路径。这一页沿"建集注入 → 写入收集 → 读取解析"三段把这条链走完。

## 一句话职责

动态字段不是"没有 schema"，而是 schema 里预留了一列 `$meta`（`DataType_JSON`、`IsDynamic = true`）：建集时由 `appendDynamicField` 注入，写入时由 `doCheckDynamicFieldData` 把未声明键值收拢进这一 JSON 列并拒绝覆盖固定列，读取时由 `translateOutputFields` 把未声明的字段名解析成 `$meta["xxx"]` 的嵌套路径。

## 机制是什么

### 它解决什么

**第一，把"未知列"变成"已知的一列"。** 开启动态字段后，RootCoord 在 schema 的 `fields` 数组末尾追加一个真实的 `FieldSchema`：名字是 `$meta`、`DataType` 是 `JSON`、`IsDynamic` 为真、`Nullable` 为真、默认值是字节串 `"{}"`。此后所有路径都把它当普通字段处理——它有 `field_id`、`type_params`、会进段文件的列。**"开没开动态字段"这件事，最终体现为 schema 里有没有这一列，而不是某个散落的布尔判断。**

**第二，写入时把静态键和动态键分开。** 客户端有两种写法：显式填一个 `IsDynamic = true` 的 `FieldData`（里面是 JSON map），或者干脆把未声明键当普通列塞进来。`doCheckDynamicFieldData` 处理两种情况：发现 `IsDynamic` 的列就把它的字段名改成 `$meta`，交给 `verifyDynamicFieldData` 校验；没发现就在末尾补一列默认 `"{}"` 的 `$meta`。校验会拒绝 JSON 里出现 `$meta` 自己这个键，也会拒绝与任何静态字段同名的键——**动态列不能覆盖固定列**。

**第三，读取时给未声明名字一个落点。** `translateOutputFields` 遇到不在 schema 里的输出字段名、且集合开了动态字段时，用 `planparserv2.ParseIdentifier` 把它解析成列表达式，再确认该列就是 `$meta`，把嵌套路径记进 `userDynamicFieldsMap`。这样像 `amount` 这种从未声明过的名字，就能被翻译成对 `$meta["amount"]` 的读取。

### 它不解决什么

- **不支持多级路径**。源码明确写着 `$meta["A"]["B"] not allowed for now`，`nestedPaths` 长度不是 1 就报错。
- **不支持用户自己声明动态列**。`validateDynamicField` 会拒绝任何显式 `IsDynamic = true` 的用户字段，这一列只能由 RootCoord 注入。
- **不支持动态字段做主键、分区键或结构体数组子字段**。`validateSchema` 与结构体字段校验都会拦。
- **不做类型约束**。动态键的值只是 JSON，没有 schema 为它声明类型，字段类型体系（上一页讲的 `FieldData` 分派）在这一列上退化为"JSON 字节"。
- **不保证键名永恒不变**。`skipStaticFieldNameCheck` 打开时（部分更新后的兼容场景），`$meta` 里与静态字段同名的键是被允许的——这是在 schema 演进后的特例。

### 上下游是谁

- **上游**：建集请求里的 `EnableDynamicField` 开关；写入消息里的 `IsDynamic` 列或未声明键；查询请求里的输出字段名与表达式。
- **下游**：`autoGenDynamicFieldData` 产出的 `FieldData` 进入消息流；segcore 把 `$meta` 当 JSON 列存进段；查询侧把 `userDynamicFieldsMap` 交给结果回填。
- **邻居**：导入路径 `internal/util/importutilv2/{csv,json}/row_parser.go` 用 `GetDynamicField(schema)` 决定把未识别的列归到 `$meta`；外部表刷新会保留 `IsDynamic = true` 的 `$meta` 字段。

<figure class="wiki-viz" data-viz="milvus-dynamic-collect" data-kind="flow-chart" data-title="动态字段名收集与固定字段合并的分支：已声明字段先匹配、剩余键归入动态区"></figure>

## 数据结构长什么样

### 注入的 `$meta` 字段定义

`appendDynamicField` 在 `EnableDynamicField` 为真时追加的字段，逐字段如下：

| 成员 | 值 | 含义 |
|---|---|---|
| `Name` | `$meta`（`MetaFieldName`） | 保留名，用户不能自己取 |
| `Description` | `"dynamic schema"` | 描述 |
| `DataType` | `DataType_JSON` | 用 JSON 列承载所有未声明键 |
| `IsDynamic` | `true` | 标记这是动态列 |
| `Nullable` | `true` | 允许空行 |
| `DefaultValue` | `ValueField_BytesData{"{}"}` | 没有动态键时是空 map |

注意 `DefaultValue` 用的是 `ValueField` 的 `BytesData` 分支，装的是字节串 `"{}"`，不是 JSON 结构。这与写入时 `autoGenDynamicFieldData` 生成的默认 `"{}"` 一致——没给动态值的行会以空 JSON map 落盘。

### `autoGenDynamicFieldData` 造出的 `FieldData`

写入侧补默认列时，构造的 `FieldData` 是：

```go
fd := &schemapb.FieldData{
    FieldName: common.MetaFieldName,   // "$meta"
    Type:      schemapb.DataType_JSON,
    Field: &schemapb.FieldData_Scalars{
        Scalars: &schemapb.ScalarField{
            Data: &schemapb.ScalarField_JsonData{
                JsonData: &schemapb.JSONArray{Data: data},
            },
        },
    },
    IsDynamic: true,
}
```

其中 `data` 是每行一个 `[]byte`，长度等于 `insertMsg.NRows()`；没给动态值的行填 `"{}"`。紧跟着有一段很细的判断：只有当 schema 里的动态字段满足 `Nullable` 或有 `DefaultValue` 时，才给这个 `FieldData` 设 `ValidData`（全 `true`）。源码注释解释了原因：2.5 版本的集合（不可空、无默认值）里，`CheckValidData` 期望 `len(ValidData) == 0`，多设反而出错。这是一个"同一个字段名在不同版本 schema 下有效性表示不同"的兼容细节。

### 读取侧的三个映射

`translateOutputFields` 在处理输出字段时维护三张映射：`resultFieldNameMap`（真正要返回的列，动态字段统一记成 `$meta`）、`userOutputFieldsMap`（用户看到的字段名，保留 `$meta["xxx"]` 原样）、`userDynamicFieldsMap`（动态路径，键是 `nestedPaths[0]`）。三者分工明确：存储侧只读 `$meta` 一列，用户侧能看到多个逻辑字段，回填时靠 `userDynamicFieldsMap` 从这一列里取值。**一列 JSON 对外呈现成多个字段，靠的就是这套映射。**

### 两个同源的 `doCheckDynamicFieldData`

值得注意的是，`doCheckDynamicFieldData` 与 `checkDynamicFieldData` 在 `internal/proxy/util.go` 和 `internal/proxy/dml/util_dml.go` 里各有一份，内容一致：`util.go` 那份被 DQL/Upsert 等路径引用，`util_dml.go` 那份被 DML 的写入路径引用。这与 f01 里提到的现象同源——`ddl` 包拆分时复制过去的同源副本。对动态字段来说，两份实现当前逐字一致，所以行为没有分歧；但改动时只落一处会让另一条写入路径保留旧行为，这是读这段代码时容易踩的坑。

### `translateOutputFields` 的完整分支表

把输出字段处理的四种情形放一起看，动态字段的位置就清楚了：

| 输出字段情形 | 条件 | 结果 |
|---|---|---|
| schema 里的普通列 | `allFieldNameMap` 命中 | 直接进 `resultFieldNameMap`，按列返回 |
| 未声明名字，开启动态 | `EnableDynamicField` 为真且 `ParseIdentifier` 成功 | 统一记成 `$meta` 列，`userDynamicFieldsMap` 记路径 |
| 未声明名字，未开动态 | `EnableDynamicField` 为假 | 报 `field xxx not exist` |
| 已声明但不是向量/数组等可取回类型 | `CanRetrieveRawFieldData` 为假 | 报 `not allowed to retrieve raw data` |

`ParseIdentifier` 的回调里还藏着一个检查：解析出的列 ID 必须等于 `$meta` 的 `FieldID`，否则报"not support getting subkeys of json field yet"。这是说普通 JSON 列（非动态）的子键不能这样取——只有 `$meta` 开这个口子。

<figure class="wiki-viz" data-viz="milvus-dynamic-layout" data-kind="struct-layout" data-title="动态字段在行记录中的键值段布局：$meta 列内的 JSON map 与长度前缀"></figure>

## 怎么实现的

### 第一步：建集时注入，且必须在校验之后

RootCoord 的 `prepareSchema` 里，`validateSchema` 先跑完，之后才调 `appendDynamicField`。顺序是关键：如果先注入 `$meta` 再校验，用户自己写的 `$meta` 就会和注入列撞名，`hasSystemFields` 之类的保留名检查也会把注入列算进去。**校验的边界就是权限的边界**——注入进来的列天生可信，不参与用户级检查。

同一段收尾还有个分支：`typeutil.NewStorageColumnResolver(schema).IsMilvusTable()` 为真时，给注入列的 `ExternalField` 也设成 `$meta`，供外部表场景映射物理列名。

### 第二步：用户不能自己造动态列

`validateDynamicField`（`internal/proxy/ddl/util_ddl.go`）遍历字段，任何 `IsDynamic` 为真的字段都返回 `cannot explicitly set a field as a dynamic field`。真正的 `$meta` 是 RootCoord 事后追加的，那时这条校验已经跑完——**校验顺序本身构成了"谁能定义动态列"的权限边界**。结构体数组的子字段也有类似检查：`is_dynamic` 只允许出现在特定位置。

### 第三步：写入前先做动态字段校验

`InsertTask.PreExecute` 在字段校验阶段调 `checkDynamicFieldData(it.schema, it.insertMsg)`；Upsert 走同样的入口。这个函数是 `doCheckDynamicFieldData(schema, insertMsg, false)` 的薄包装——`skipStaticFieldNameCheck = false` 表示严格模式，动态键不许撞静态字段名。

### 第四步：两条收拢分支

`doCheckDynamicFieldData` 先遍历 `insertMsg.FieldsData`：

- 发现有列的 `IsDynamic` 为真，就把它的 `FieldName` 改写成 `common.MetaFieldName`（`$meta`），然后调 `verifyDynamicFieldData` 校验。这是"客户端显式给了动态列"的分支。
- 遍历完没发现，就生成 `NRows()` 个 `"{}"` 的字节切片，调 `autoGenDynamicFieldData` 造一列 `$meta` 追加到 `FieldsData` 末尾。这是"客户端没给动态值"的分支——即使一行动态键都没有，这一列也会出现，只是每行都是空 map。

注意第一条分支里 `return verifyDynamicFieldData(...)`——它一旦找到动态列就返回，不会再看后面的列。这与"动态列只有一列"的不变量一致。

### 第五步：校验 JSON map 的三道关卡

`verifyDynamicFieldData` 只处理字段名为 `$meta` 的列。它逐行 `json.Unmarshal` 成 `map[string]interface{}`，失败就报"only json map is supported"——**JSON 数组、标量都不合法，必须是对象**。然后依次检查：键里不能有 `$meta` 自己（防止自嵌套）；`skipStaticFieldNameCheck` 为假时，键不能与 schema 里任何静态字段同名。第二道关卡就是"动态列不覆盖固定列"的实现——比如集合已经声明了 `amount` 列，`$meta` 里就不能再塞 `"amount"`。

`skipStaticFieldNameCheck` 为真的场景（部分更新后 schema 演进，`$meta` 里可能合法地含有已成为静态列的键）会跳过第二道检查，注释写得很清楚。

### 第六步：读取时把未声明名字翻译成路径

`translateOutputFields` 遍历用户请求的输出字段：先在 schema 的 `allFieldNameMap` 里找，找到就当普通列处理；找不到且 `EnableDynamicField` 为真时，走动态分支——`planparserv2.ParseIdentifier(schema.SchemaHelper, outputFieldName, callback)` 解析标识符。回调里拿 `expr.GetColumnExpr().GetInfo()`，用 `GetDynamicField()` 确认 `columnInfo.FieldId` 就是 `$meta` 的 ID；再取 `NestedPath`，长度必须是 1（`not support getting multiple level of dynamic field for now`）。

两种写法都能work：`amount` 这种裸名字，`nestedPaths[0]` 就是 `amount`，`outputFieldName == nestedPath`，直接用；`$meta["amount"]` 这种显式形式，`nestedPaths[0]` 是 `amount` 但 `outputFieldName` 是整个字符串，于是把 `dynamicNestedPath` 改成 `nestedPaths[0]`。最后 `resultFieldNameMap[$meta] = true`、`userOutputFieldsMap[outputFieldName] = true`、`userDynamicFieldsMap[dynamicNestedPath] = true`。

### 第七步：从 schema 拿动态字段

`GetDynamicField` 有两个入口：`pkg/util/typeutil/schema.go` 的包级函数（按 `IsDynamic` 从 schema 的字段里找）和 `SchemaHelper` 的方法。`translateOutputFields` 用的是后者（`schema.SchemaHelper.GetDynamicField()`），导入解析器 `row_parser.go` 用的是前者。两者都回答同一个问题："这个 schema 的动态字段是哪个"，只是入口形态不同。

<figure class="wiki-viz" data-viz="milvus-dynamic-trace" data-kind="trace-path" data-title="一次带动态字段插入的字段分发轨迹：每个字段先查 Schema 再决定归属"></figure>

## 一次操作里数据怎么变

拿一次具体的插入看三列怎么走：集合声明了 `id`（主键）、`vec`（向量），开启动态字段；写入对象里除了这两个，还带了 `amount`、`currency`、`page` 三个未声明键。

| 步 | `id` / `vec` | 未声明键 | `$meta` 列 |
|---|---|---|---|
| 客户端 | 声明列的值 | `amount=99`, `currency=CNY`, `page=home` | 无（隐式） |
| `checkDynamicFieldData` | 不动 | 未发现显式 `IsDynamic` 列 | 补默认 `"{}"` 列 |
| 结果 `FieldsData` | `id`, `vec` | 三个键仍散在请求里 | 一列，每行 `"{}"` |
| 真实动态写法 | 不动 | 客户端直接给 `IsDynamic=true` 的 JSON map 列 | 该列改名 `$meta`，校验后保留 |
| segcore 落盘 | 各自的列 | — | `$meta` JSON 列，逐行字节 |

这里有个容易混淆的点：上表里"补默认 `"{}"` 列"与"真实动态写法"是两条互斥的分支。走显式 `IsDynamic` 列那条路时，客户端把未声明键打包成一个 JSON map 列，服务端把它改名成 `$meta` 并校验；走隐式那条路时，服务端补一列空 `{}`。**所以要用动态字段，客户端必须显式把未知键放进 `IsDynamic` 列——光在对象里多写几个键而不用动态列形态，服务端不会自动把它们收进 `$meta`。**

### 空 map 为什么要落盘

即便一行没有任何动态键，`doCheckDynamicFieldData` 也会补一列每行 `"{}"` 的 `$meta`。这让所有行的列结构一致——段文件里 `$meta` 是一列，不会有"某些行缺这一列"的情况。代价是每条记录多几个字节的 `{}` 与有效性位，这正是"动态字段落地成真实列"的直接成本。

### 覆盖冲突在哪一步暴露

假设集合已经声明了 `amount` 列，客户端又在 `$meta` 里塞了 `"amount"`。冲突在 `verifyDynamicFieldData` 的第二道关卡暴露：`skipStaticFieldNameCheck = false`（普通写入）时，遍历 schema 字段发现 `amount` 同名，报 `dynamic field name cannot include the static field name: amount`。注意它不检查类型、不检查值，只看键名。

### 读取时的三种结果

查询 `amount` 有三种可能：集合声明了 `amount` 列——走普通列路径，返回该列；集合没声明但开了动态字段——走 `$meta["amount"]` 路径，从 JSON 里取；集合没声明也没开动态字段——报 `field amount not exist`。**"能不能读出未声明字段"完全取决于 `EnableDynamicField` 开关**，没有任何兜底猜测。

## 关键取舍

### 取舍一：动态字段落成真实列，而不是旁路

`appendDynamicField` 往 `fields` 数组里塞一列 `$meta`，让它参与 `field_id` 分配、段文件列布局、schema 映射。好处是列式存储、序列化、校验都能用同一套逻辑处理，不需要为动态列写旁路。代价是每条记录都为这一列占位（哪怕只是 `{}`），读路径也要多一次 JSON 解析。这是"把一个特例变成常规列"的经典交换。

### 取舍二：校验顺序即权限边界

先 `validateSchema` 拒绝用户显式 `IsDynamic`，再 `appendDynamicField` 注入真正的 `$meta`。调换顺序，用户的 `$meta` 就会与注入列撞名。用"注入前校验、注入后不再校验"划分信任边界，比给每个字段打 `isSystem` 标记更不容易漏。

### 取舍三：严格模式默认拒绝同名键

`checkDynamicFieldData` 传 `false`，动态键撞静态字段就报错。这让"固定列优先"成为硬保证——`$meta` 永远不会遮蔽已声明的列。代价是 schema 演进后老 `$meta` 里可能含有新静态同名键，于是专门开了 `skipStaticFieldNameCheck` 这个特例开关（部分更新路径用）。**用一个默认严格 + 一个显式特例，换掉"动态列悄悄覆盖固定列"的风险。**

### 取舍四：只支持一层动态路径

`translateOutputFields` 明确拒绝 `$meta["A"]["B"]` 多层路径。好处是输出字段的语义简单——一个未声明名字对应 JSON 里的一个键；代价是嵌套对象无法按子键单独投影，只能整块取出来。这与 JSON 索引本身支持多级路径是两回事：这里限制的是"输出字段解析"这一层。

## 边界与常见误解

**误解一：以为开启动态字段就是"没有 schema"。** 恰恰相反，它会在 schema 里追加一列真实字段：`$meta`、`DataType_JSON`、`IsDynamic=true`、`Nullable=true`、默认 `"{}"`。段文件里的列数因此多一列。

**误解二：以为用户可以自己声明一个动态列。** `validateDynamicField` 拒绝任何显式 `IsDynamic=true` 的用户字段。真正的动态列只能由 RootCoord 的 `appendDynamicField` 注入。

**误解三：以为在对象里随便多写几个未声明键就会被自动收进 `$meta`。** 不会。`doCheckDynamicFieldData` 要么发现一个 `IsDynamic=true` 的列并把它改名 `$meta`，要么补一列空 `{}`。客户端必须用动态列形态把未知键打包成 JSON map。

**误解四：以为 `$meta` 里可以有任意 JSON 值。** `verifyDynamicFieldData` 逐行 `json.Unmarshal` 成 `map[string]interface{}`，只接受对象；JSON 数组或标量会报"only json map is supported"。

**误解五：以为动态键可以覆盖固定列。** 严格模式下 `verifyDynamicFieldData` 遍历 schema 字段，动态键只要与任何静态字段同名就报错。只有 `skipStaticFieldNameCheck=true` 的部分更新兼容场景才放行。

**误解六：以为 `$meta` 里还能再放一个叫 `$meta` 的键。** 第一道关卡就拦了：`cannot set json key to: $meta`，避免自嵌套。

**误解七：以为 `$meta["A"]["B"]` 能取出来。** `translateOutputFields` 要求 `NestedPath` 长度恰好为 1，多级路径报"not support getting multiple level of dynamic field for now"。

**误解八：以为没写动态值的行就没有 `$meta` 列。** 每行都有，`doCheckDynamicFieldData` 会补一列每行 `"{}"` 的 `$meta`；只有 `Nullable` 或有默认值时才额外设 `ValidData`，2.5 集合要求 `len(ValidData)==0`。

**误解九：以为动态字段读不出来时是空值。** 没声明且没开动态字段时，`translateOutputFields` 直接报 `field xxx not exist`，不返回空。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/rootcoord/create_collection_task.go` | `appendDynamicField` | 建集末尾注入 `$meta` JSON 列 |
| `internal/proxy/ddl/util_ddl.go` | `validateDynamicField` | 拒绝用户显式声明动态列 |
| `internal/proxy/util.go` | `doCheckDynamicFieldData` | 写入期两条收拢分支：改名 or 补默认列 |
| `internal/proxy/util.go` | `verifyDynamicFieldData` | JSON map 校验：对象、无 `$meta` 键、不撞静态字段 |
| `internal/proxy/util.go` | `autoGenDynamicFieldData` | 构造 `$meta` FieldData，含 `ValidData` 的版本兼容 |
| `internal/proxy/dml/util_dml.go` | `checkDynamicFieldData` | DML 侧严格模式包装（另一份同源实现） |
| `internal/proxy/dml/task_insert.go` | `InsertTask` / `PreExecute` | 写入前调用动态字段校验的入口 |
| `internal/proxy/dql/util_dql.go` | `GetDynamicField` / `ParseIdentifier` | 读取侧把未声明名字翻译成 `$meta["xxx"]` |
| `pkg/util/typeutil/schema.go` | `GetDynamicField` | 包级动态字段查询，导入解析器使用 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：本文所有符号的出处，`internal/proxy` 与 `internal/rootcoord` 覆盖建集、写入与读取三段。
- [Milvus 动态字段文档](https://milvus.io/docs/dynamic_field.md)：用户侧的动态字段声明、写入与查询说明。
- [milvus-proto 仓](https://github.com/milvus-io/milvus-proto)：`$meta` 字段的 `FieldSchema` 与 `FieldData` protobuf 定义源头。

## 与主核 / AI 的关系

主核 `engine/db/` 的多模态列在 catalog 里为每一列登记 `ColDesc`，未知列写入时会被 schema 检查直接拒绝；Milvus 的动态字段则是"预留一列 JSON，把未知键全塞进去"，用一列换掉"每加一个属性就改 schema"。两者都在回答"schema 之外的属性怎么办"，主核选择拒绝并要求显式演进，Milvus 选择容纳并集中到一列。

四条工程启示：

1. **把特例变成常规项，能省掉一整套旁路逻辑。** `$meta` 作为真实列参与 `field_id` 分配、段布局与校验，其他组件无需为动态列写第二套代码。给 agent 设计扩展点时，"预留一个通用容器列"往往比"处处开特例"更省心。
2. **校验顺序就是权限边界。** 先拒绝用户定义动态列、再注入系统动态列，用顺序划出"谁有权定义"的线。这比给每个字段打信任标记更不容易漏。
3. **默认严格 + 显式特例，胜过默认宽松。** 动态键撞静态字段默认报错，`skipStaticFieldNameCheck` 只在明确的兼容场景打开。给 agent 设计"宽松模式"时，把它做成有名字、有理由的例外，而不是默认行为。
4. **对外呈现可以比存储更丰富。** 一列 `$meta` 通过 `userDynamicFieldsMap` 对外呈现成多个逻辑字段。给 agent 设计数据模型时，"存储形态"和"用户可见形态"可以用映射层解耦，不必一一对应。
