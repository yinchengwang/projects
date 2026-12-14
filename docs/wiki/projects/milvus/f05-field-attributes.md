---
project: milvus
feature: field-attributes
title: 字段属性：主键、自增与时间戳字段的语义
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/util.go
    symbols: [ValidateFieldAutoID, validatePrimaryKey, autoGenPrimaryFieldData, parsePrimaryFieldData2IDs]
  - path: internal/proxy/dml/util_dml.go
    symbols: [checkPrimaryFieldData, autoGenPrimaryFieldData, parsePrimaryFieldData2IDs]
  - path: internal/allocator/id_allocator.go
    symbols: [IDAllocator, idCountPerRPC, syncID, processFunc, Alloc]
  - path: pkg/util/typeutil/schema.go
    symbols: [GetPrimaryFieldSchema, IsPrimaryFieldDataExist, IsAutoPKField, AppendSystemFields]
  - path: pkg/common/common.go
    symbols: [RowIDField, TimeStampField, RowIDFieldName, TimeStampFieldName, StartOfUserFieldID]
  - path: internal/rootcoord/create_collection_task.go
    symbols: [appendSysFields, validateSchema, hasSystemFields]
---

# 字段属性：主键、自增与时间戳字段的语义

## 先讲个场景

你在建一张事件表：`id` 想让服务端自己发号，`user_id` 是业务主键，`event_time` 记录事件发生时刻，`embedding` 是 768 维向量。你写下字段清单，心里默认"主键就是唯一键、自增就是数据库帮我数、时间戳就是我给什么它存什么"。结果第一次写入就撞上三个问题。

第一，你同时把 `id` 和 `user_id` 都标成主键，服务端在建集阶段就拒绝了，理由是主键只能有一个；你又试着把自增标在 `user_id` 这个字符串列上，发现自增只允许标在主键上，而主键又只能是 Int64 或 VarChar 两种类型。第二，你开了自增之后还想自己传 `id`，服务端直接回一句"auto id 开启时不能自己指定主键字段"，除非集合属性里显式允许。第三，你以为 `Timestamp` 这列是自己的 `event_time`，写进去才发现这是系统预留列——用户不能声明同名，它由消息的时间戳填充，跟事件时间根本不是一回事；真正的事件时间要用 `Timestamptz` 类型的普通字段。

这三个问题都不在"怎么调 API"这一层，而在 schema 的字段属性上：`IsPrimaryKey`、`AutoID` 两个布尔，加上两个系统保留字段的固定编号。这一页把这三个属性各自的语义、互斥关系和写入期的行为逐条拆开。

## 一句话职责

主键属性（`IsPrimaryKey`）声明一行由哪个字段唯一标识，自增属性（`AutoID`）让 Proxy 在写入时用分配器生成的 RowID 回填这个主键，时间戳则由两套东西承担：系统保留列 `Timestamp`（编号 1）记录消息时间供可见性与去重判断，用户可声明的 `Timestamptz` 字段记录事件时间供排序过滤。三者中主键只有一列、自增只能落在主键上、系统时间戳列禁止用户声明。

更具体地说，主键把"哪一行是哪一行"收敛到一个字段上：主键值必须存在、必须唯一、类型只能是 Int64 或 VarChar，压缩对齐、删除标记、同主键去重和结果回填全都围绕它展开，所以建集期就用 `validatePrimaryKey` 把个数和类型一次定死。自增不是与主键并列的另一种列属性，而是附着在主键上的一种取值方式：`ValidateFieldAutoID` 规定自增字段最多一个、必须是主键、结构体数组子字段不许自增；一旦开启，客户端默认不能再自己带主键值，写入路径改用分配器批量领来的号段回填。时间戳这一侧必须分清两套语义：编号 1 的 `Timestamp` 是引擎的内部账本，由消息时间填充、服务于可见性水位与去重；用户想记录"事件发生时刻"要声明独立的 `Timestamptz` 字段，走普通字段的默认值校验，不能占用系统列。这三条属性在建集校验、写入取值、系统列注入三个环节分别落地，彼此互斥又彼此依赖。

## 机制是什么

### 它解决什么

**第一，把"哪一行是哪一行"收敛成一个字段。** 建集校验里 `validatePrimaryKey` 遍历 `Fields`，数出标记为 `IsPrimaryKey` 的字段个数，超过一个就报"有多个主键"，一个都没有就报"主键未指定"（外部集合例外，可以没有）。它还把主键类型卡死在 `Int64` 与 `VarChar` 两种：浮点、布尔、向量都不行。这是一条很硬的约束——Milvus 的主键不是"随便一列加个唯一索引"，而是行身份的载体，压缩、删除、去重、结果回填都按它对齐。

**第二，把"谁发号"这件事写进 schema。** `AutoID` 是主键字段上的一个布尔。它为真时，写入路径不再信任客户端传来的主键，而是用分配器生成的号回填；为假时，客户端必须自己给主键。`ValidateFieldAutoID` 再补三条约束：自增字段最多一个、自增字段必须是主键、结构体数组的子字段不许自增。这样"自增"和"主键"不是并列关系，而是**自增附着在主键上的一种取值方式**。

**第三，把系统列和用户列分开。** `RowID`（编号 0）与 `Timestamp`（编号 1）是系统保留字段，编号从 0 开始，用户字段从 `StartOfUserFieldID`（100）开始。RootCoord 的 `validateSchema` 用 `hasSystemFields` 检查用户是否声明了 `RowID`、`Timestamp`、`$meta`、`$namespace_id` 这几个名字，声明了就拒绝。建集收尾时 `appendSysFields` 把这两列追加进 schema，类型都是 Int64、`IsPrimaryKey` 为假。换句话说，用户看到的表和引擎真正存的表不是同一张：引擎在末尾悄悄加了两列。

### 它不解决什么

- **不保证自增号连续。** 分配器是批量从 RootCoord 领号段，写入失败、事务回滚、进程重启都会留下空洞；它只保证全局唯一与单调不重复。
- **不把时间戳当业务排序键。** 系统列 `Timestamp` 服务于 MVCC 可见性与按主键去重，用户想按事件时间排序要用 `Timestamptz` 字段，两者混用会得到"按写入先后而非事件发生先后"的结果。
- **不为普通字段做唯一约束。** 只有主键有唯一语义；其他列即使值重复也完全合法。
- **不允许多主键或复合主键。** 校验只数个数，没有"联合主键"的概念，两个字段都标主键一定被拒。
- **不让自增主键支持全部类型。** 虽然主键允许 VarChar，但自增发号的源头是 int64 的 RowID；VarChar 主键要走自增只能把这些整数转成十进制字符串。

### 上下游是谁

- **上游**：建集请求里的 `FieldSchema`（带 `IsPrimaryKey`、`AutoID`、`DataType`、`Nullable`），以及集合属性里的 `allow_insert_auto_id` 开关。
- **下游**：Proxy 的写入任务 `checkPrimaryFieldData` 负责最终取值，结果填进 `InsertMsg.FieldsData` 与返回的 `IDs`；分配器 `IDAllocator` 提供号段；RootCoord 在 schema 落库时追加系统列。
- **邻居**：分区键与聚类键也是字段上的布尔标记，但它们走的是路由与物理排序，不参与行身份；动态字段的 `$meta` 是另一个保留名，同样由系统注入。

<figure class="wiki-viz" data-viz="milvus-attr-matrix" data-kind="matrix-grid" data-title="主键、自增、时间戳三类属性在字段类型上的适用矩阵"></figure>

## 数据结构长什么样

### 主键字段的两个布尔

`FieldSchema` 里与这一页直接相关的是四个字段：`Name`、`DataType`、`IsPrimaryKey`、`AutoID`，外加一个 `Nullable`。校验顺序是先主键后自增——源码注释明确写着 `ValidateFieldAutoID call after validatePrimaryKey`。原因很直接：自增的合法性判断依赖"这是不是主键"，先判主键才能判自增。

| 属性组合 | 是否合法 | 由哪道校验判定 |
|---|---|---|
| Int64 + 主键 + 非自增 | 合法 | `validatePrimaryKey` 放行，`ValidateFieldAutoID` 无自增可查 |
| Int64 + 主键 + 自增 | 合法 | 自增附着在主键上，写入时由分配器回填 |
| VarChar + 主键 + 非自增 | 合法 | 主键类型允许 VarChar |
| VarChar + 主键 + 自增 | 合法但值由整数转字符串 | `autoGenPrimaryFieldData` 用 `strconv.FormatInt` |
| Float / Bool + 主键 | 拒绝 | 主键类型只能 Int64 或 VarChar |
| 非主键 + 自增 | 拒绝 | `ValidateFieldAutoID` 要求自增字段必须是主键 |
| 两个字段都标主键 | 拒绝 | `validatePrimaryKey` 数出多个主键 |
| 结构体数组子字段 + 自增 | 拒绝 | `ValidateFieldAutoID` 显式遍历 `StructArrayFields` |

这张表里最容易记错的是 VarChar 自增那一行。早期代码里有一段被注释掉的检查，写着"VarChar 主键不支持自增"；现在的实仓放开了，做法是把分配出的 int64 转成十进制字符串。所以"自增只支持整数主键"这个说法在这里已经不准确。

### 分配器的号段结构

`IDAllocator` 是自增发号的实际执行者。它的关键字段有四个：`countPerRPC`（默认常量 `idCountPerRPC = 200000`）、`idStart`、`idEnd`、`PeerID`。它嵌入 `CachedAllocator`，把同步函数设成 `syncID`、处理函数设成 `processFunc`。

```go
const idCountPerRPC = 200000

func (ia *IDAllocator) syncID() (bool, error) {
    need := ia.gatherReqIDCount()
    if need < ia.countPerRPC {
        need = ia.countPerRPC
    }
    resp, err := ia.remoteAllocator.AllocID(ctx, &rootcoordpb.AllocIDRequest{Count: need})
    ia.idStart = resp.GetID()
    ia.idEnd = ia.idStart + int64(resp.GetCount())
    return true, nil
}

func (ia *IDAllocator) processFunc(req Request) error {
    idRequest := req.(*IDRequest)
    idRequest.id = ia.idStart
    ia.idStart += int64(idRequest.count)
    return nil
}
```

`syncID` 一次至少领二十万个号，`processFunc` 每次从 `idStart` 切走一段。这段结构解释了自增的两个性质：号在本地缓存里连续发，所以两次写入之间可能跳号（中间夹着别的需求）；号段来自中心节点，所以不同节点领到的段不重叠，全局不会重复。`Alloc(count)` 返回的是半开区间 `[start, start+count)`，调用方按行数取用。

### 系统列的位置与编号

`pkg/common/common.go` 把系统列的编号和名字定成常量：`RowIDField = 0`、`RowIDFieldName = "RowID"`、`TimeStampField = 1`、`TimeStampFieldName = "Timestamp"`、`StartOfUserFieldID = 100`。用户字段从 100 起编号，正是为了给这两个保留编号腾出空间。

`AppendSystemFields` 的实现是克隆原 schema，再往 `Fields` 末尾追加两个 `FieldSchema`：一个编号 0 名叫 `RowID`，一个编号 1 名叫 `Timestamp`，都是 `DataType_Int64`、`IsPrimaryKey: false`。RootCoord 的 `appendSysFields` 是同一逻辑的另一份实现，额外带上描述文字 "row id" 与 "time stamp"。两份并存说明"追加系统列"既在入库/导入路径用，也在建集落库路径用。

### 用户时间字段与系统时间列

Milvus 里"时间戳"有两个完全不同的东西，必须分开记：

| 名称 | 来源 | 编号 | 语义 | 谁能写 |
|---|---|---|---|---|
| `Timestamp` | 系统保留列 | 1 | 消息时间，供可见性判断与同主键去重 | 引擎按消息时间戳填 |
| `Timestamptz` 字段 | 用户声明的普通字段 | ≥100 | 事件发生时刻，供排序与范围过滤 | 客户端写入 |
| `CreatedTimestamp` | 集合元数据字段 | 不适用 | 集合创建时刻，不是行数据 | 元数据层维护 |

RootCoord 建集时对 `Timestamptz` 字段专门调用 `CheckAndRewriteTimestampTzDefaultValue`，校验并改写默认值；这说明用户时间字段走的是"普通字段 + 专门默认值校验"的路，而不是系统列那条路。

<figure class="wiki-viz" data-viz="milvus-attr-autoid" data-kind="step-machine" data-title="自增主键从号段同步到逐行取号的推进步骤"></figure>

## 怎么实现的

### 第一步：建集时先定主键，再定自增

Proxy 的建集任务在校验字段时先调 `validatePrimaryKey`，再调 `ValidateFieldAutoID`。前者确定主键唯一且类型合法，后者确认自增只能落在它身上。两道检查都在请求进入元数据层之前完成，所以"多个主键""自增落在非主键"这类错误在建集那一刻就暴露，不会拖到第一次写入。

### 第二步：写入时按 AutoID 决定主键来源

`checkPrimaryFieldData` 是写入期的主入口。它先查行数、按 schema 校验字段数据，再用 `GetPrimaryFieldSchema` 取出主键定义，并拒绝主键字段声明为 `Nullable`。接着读集合属性里的 `allow_insert_auto_id`，算出 `skipAutoIDCheck`：当主键是自增、客户端又显式带了主键字段、且配置开关或集合属性允许时，跳过自增检查走用户值。

### 第三步：自增分支回填主键

不满足跳过条件时分两种情况。主键不是自增，直接用 `GetPrimaryFieldData` 从写入数据里取；主键是自增但客户端偷偷带了主键，报"auto id 开启且未允许时不能指定主键"；主键是自增且客户端没带，调 `autoGenPrimaryFieldData`，用 `InsertMsg` 里的 `RowIDs`（一组 int64）生成主键字段数据，并把它追加到 `FieldsData` 末尾。Int64 主键直接把这组数当值，VarChar 主键逐条用 `strconv.FormatInt` 转成字符串。最后 `parsePrimaryFieldData2IDs` 把主键字段数据解析成返回给客户端的 `IDs`。

### 第四步：系统列在落库时补齐

RootCoord 的 `validateSchema` 用 `hasSystemFields` 挡住用户声明的保留名，收尾时 `appendSysFields` 把 `RowID` 与 `Timestamp` 追加进 schema。这两列不参与行身份——`IsPrimaryKey` 是假——它们是引擎的内部账本：RowID 是分配器发的行号，Timestamp 是消息时间，两者一起支撑可见性判断与去重。

### 第五步：三类属性互斥的根源

主键唯一、自增附着主键、系统时间列保留，这三条不是三条独立的偏好，而是同一件事的三面：行身份必须唯一且只有一个载体，发号权要么在客户端要么在引擎，时间语义要么归用户字段要么归系统列。把三者混在一个字段上（比如"自增的时间戳当主键"）会同时破坏身份唯一与时间语义，所以校验层在每个入口都把它们拆开。

<figure class="wiki-viz" data-viz="milvus-attr-pk-diff" data-kind="state-diff" data-title="重复主键写入被拒前后的唯一性状态对比"></figure>

## 一次操作里数据怎么变

一张集合有两个字段：`id`（Int64、主键、自增）和 `embedding`（FloatVector、768 维）。客户端一次写入三行，不带 `id`。

1. **建集结束**：schema 的 `Fields` 里有 `id`（`IsPrimaryKey=true`、`AutoID=true`）与 `embedding`；RootCoord 追加 `RowID`（编号 0）与 `Timestamp`（编号 1），用户字段从 100 起。
2. **分配号段**：Proxy 的 `rowIDAllocator` 从中心领到一段号，假设是 `[500000, 700000)`，`idStart` 落在 500000。
3. **写入校验**：`checkPrimaryFieldData` 发现主键是自增、客户端没带主键字段，进入 `autoGenPrimaryFieldData` 分支。
4. **回填主键**：分配器的 `processFunc` 从 `idStart` 切走三个号 500000、500001、500002，`idStart` 推到 500003。这三个数被写进 `id` 字段的 `LongData`，并追加到 `FieldsData`。
5. **补齐系统列**：`RowID` 列存的正是这三个号（与自增主键同源），`Timestamp` 列存消息时间戳。
6. **返回**：`parsePrimaryFieldData2IDs` 把主键解析成 `IDs` 返回，客户端据此知道三行各自的 id。下次写入若号段还有余量，直接切 500003 起；若用户此时自己塞了一个 `id=500000` 且集合未允许 `allow_insert_auto_id`，校验在追加主键之前就拒绝，原行不动。

整个过程里最值得记的是"自增主键与 RowID 同源"：两者都来自分配器切出的那段号。区别是主键对用户可见、RowID 是系统列；这也解释了为什么自增不保证连续——号段被所有写入需求共享，中间的任何一次分配都会留下空隙。

再来对照一次"用户自己写主键"的写入，就能看清两条分支的差别。假设同一张表的自增被关掉，客户端在写入里直接带 `id=1001`。`checkPrimaryFieldData` 走的是 `GetPrimaryFieldData` 分支：它按 schema 找到主键字段的 `FieldData`，逐行校验非空、类型正确，再把这批值解析成返回的 `IDs`。这时分配器根本不会被调用，号段游标不动，`RowID` 列仍由系统填入另一组号——也就是说，非自增表里"用户主键"与"系统 RowID"是两套独立的编号，前者是业务身份，后者只是物理行号。

第三条路径是自增表里用户违规自己带主键。写入进来时 `IsPrimaryFieldDataExist` 先发现主键字段已经出现，集合属性里又没有 `allow_insert_auto_id`，校验直接返回"auto id 开启时不能指定主键字段"。这里的拒绝发生在主键字段数据被追加到 `FieldsData` 之前，所以既不会覆盖分配器即将发出的号，也不会在消息流里留下半行数据。对客户端而言，这条错误与"重复主键"是同一种拒绝语义：主键是身份而不是可覆盖的槽位，任何想改写它的尝试都在入口被挡回，原行保持不动。

## 关键取舍

**校验前置 vs 校验后移。** 主键类型、自增归属、保留名检查全在建集期做，代价是一张表建好后主键结构不可改，好处是写入路径只面对已经合法的 schema，`checkPrimaryFieldData` 不必每次重查类型白名单。

**中心发号 vs 本地发号。** `IDAllocator` 批量领号再本地切分，用二十万的号段把中心 RPC 摊薄；代价是号段内跳号不可避免、进程崩溃会丢段。换来的是高吞吐写入下不发号瓶颈，且全局唯一性由中心的单调分配保证。

**系统列固定编号 vs 动态分配。** `RowID=0`、`Timestamp=1` 写死在常量里，用户字段从 100 起，代价是编号空间被人为划成两段，好处是任何组件看到一个字段编号就能判断它是不是系统列，不必查 schema 名字。

**时间戳双重语义 vs 单一时间列。** 系统 `Timestamp` 管可见性、用户 `Timestamptz` 管业务时间，两者职责分开。代价是用户要理解"为什么我写的时间不在 Timestamp 列里"，好处是 MVCC 判断不会被用户可篡改的时间值干扰。

## 边界与常见误解

**误解一：以为自增号是连续的。** 分配器按号段切分，写入失败、并发分配、进程重启都会留下空洞；它只保证唯一与整体单调，不保证逐行相邻。

**误解二：以为 VarChar 主键不能自增。** 实仓放开了这条限制：`autoGenPrimaryFieldData` 把分配出的 int64 用 `strconv.FormatInt` 转成十进制字符串填进 VarChar 主键；源码里那句"不支持"已被注释掉。

**误解三：以为 `Timestamp` 列存的是用户写入的事件时间。** 它是系统保留列（编号 1），由消息时间戳填充，服务于可见性与去重。用户想存事件时间要声明 `Timestamptz` 类型字段。

**误解四：以为开了自增还能随便自己传主键。** 默认会报"auto id 开启且未允许时不能指定主键"，只有 `SkipAutoIDCheck` 配置开关或集合属性 `allow_insert_auto_id` 打开时才放行用户值。

**误解五：以为自增主键与 RowID 是两套独立的号。** 它们同源，都来自分配器切出的那段 int64；区别在于主键对用户可见、RowID 是编号 0 的系统列。

**误解六：以为主键可以是任意标量类型。** `validatePrimaryKey` 把类型卡在 Int64 与 VarChar，浮点与布尔都不行；而且主键不能声明为 `Nullable`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/proxy/util.go` | `validatePrimaryKey` | 主键唯一性与类型白名单校验 |
| `internal/proxy/util.go` | `ValidateFieldAutoID` | 自增只能一个、只能落在主键上 |
| `internal/proxy/util.go` | `autoGenPrimaryFieldData` | 自增时用 RowID 数组回填主键字段 |
| `internal/proxy/util.go` | `parsePrimaryFieldData2IDs` | 主键字段数据解析成返回的 IDs |
| `internal/proxy/dml/util_dml.go` | `checkPrimaryFieldData` | 写入期决定主键来源的分支入口 |
| `internal/allocator/id_allocator.go` | `IDAllocator` | 批量领号、本地切分的自增分配器 |
| `internal/allocator/id_allocator.go` | `syncID` | 从 RootCoord 领取号段 |
| `pkg/util/typeutil/schema.go` | `GetPrimaryFieldSchema` | 从 schema 取主键定义 |
| `pkg/util/typeutil/schema.go` | `IsAutoPKField` | 判断字段是否为主键且自增 |
| `pkg/common/common.go` | `RowIDField` / `TimeStampField` | 系统列编号与保留名常量 |
| `internal/rootcoord/create_collection_task.go` | `appendSysFields` | 建集落库时追加两个系统列 |

## 参考

- [Milvus 源码仓库](https://github.com/milvus-io/milvus)：`FieldSchema` 属性、Proxy 校验与分配器的全部符号出处。
- [Milvus Schema 文档](https://milvus.io/docs/schema.md)：主键、自增字段与字段数据类型的官方说明。
- [Milvus 数据模型](https://milvus.io/docs/data_model.md)：主键在行身份与删除、去重中的角色。

## 与主核 / AI 的关系

主核的主键由 catalog 的约束统一声明，AI 侧的接口也常用一个显式 id 字段。对照这一页，四条工程启示：其一，**身份字段要唯一且单一**，多主键与复合主键会把下游所有按 id 对齐的逻辑复杂化；其二，**发号权要写进契约**，自增与用户赋值必须互斥且有一道显式开关，不能靠"谁先填谁算"；其三，**内部账本列要保留独立命名空间**，固定编号加保留名可以让任何组件一眼分辨系统列与用户列；其四，**时间语义要分清"写入时刻"与"事件发生时刻"**，混在一列会让可见性判断和用户排序互相污染。
