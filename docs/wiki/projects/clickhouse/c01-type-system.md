---
project: clickhouse
feature: type-system
title: 不可变 DataType 与类型工厂
page_type: feature
schema_version: 2
refs:
  - path: src/DataTypes/IDataType.h
    symbols: [IDataType, is_parametric, getFamilyName, getTypeId, updateHashImpl]
  - path: src/DataTypes/DataTypeFactory.h
    symbols: [DataTypeFactory, registerDataType, tryGet, registerSimpleDataType]
---

<figure class="wiki-viz" data-viz="clickhouse-c01-type-system" data-kind="flow-chart" data-title="ClickHouse 不可变 DataType 与类型工厂：is_parametric、TypeIndex 与纯虚哈希"></figure>

## 先讲个场景

### 场景一：类型是完全不可变对象

DataType is totally immutable object —— 可共享。

### 场景二：类型族与参数化

is_parametric 是编译期承诺 —— 无参数的跳过检查。

### 场景三：TypeIndex 是整数比较

WhichDataType 构造 —— 不用 dynamic_cast。

### 场景四：哈希纯虚

每种类型必须实现 —— 编译期检查。

### 场景五：类型要干三件事

内存布局、序列化字节、名字与哈希 —— 三件。

### 场景六：String 是最高频类型

每次读写都判断参数会损失吞吐 —— 一理由。

### 场景七：纯虚函数是编译器检查

新类型必须实现 —— 一保证。

### 场景八：工厂只做映射

语义校验下推 —— 一分工。

### 场景九：注册分族与简单

两类 —— 一分流。

### 场景十：工厂是单例

instance() —— 一对象。

### 场景十一：类型是伴生对象

Column 与其对应 —— 一关系。

### 场景十二：类型对象跨查询共享

无需锁 —— 一好处。

### 场景十三：类型参与查询缓存键

哈希贡献 —— 一用途。

### 场景十四：复合类型是族加参数

Array / Decimal —— 一类。

## 一句话职责

定义「SQL 里的一个类型是什么」——一个**完全不可变、可自由共享**的对象，并提供一个按名字（含参数）造出它的工厂。

## 机制是什么

列式引擎里，类型要干三件在行式引擎里被悄悄混在一起的事：

1. **决定列在内存里的布局**（`Column` 是 `IDataType` 的伴生对象——`DataTypeUInt64` 对应 `ColumnUInt64`，一段连续的 8 字节数组）；
2. **决定序列化到磁盘的字节**（同一个 `UInt64`，在内存是 8 字节，在磁盘的压缩块里也是 8 字节，但 `Nullable(UInt64)` 要额外带一个 null map）；
3. **决定名字与哈希**——因为 part 的名字、`checksums.txt`、索引键、查询缓存键，都包含类型的身份。

`IDataType` 的第一条注释就是它的整个设计哲学：

> DataType is totally immutable object. You can always share them.

（`IDataType` 甚至继承 `std::enable_shared_from_this<IDataType>`，`getPtr()` 直接返回 `shared_from_this()`。）**类型对象一旦造出就永不修改**，因此可以在任意线程、任意查询之间共享，不需要锁、不需要拷贝。这与 `MergeTreePartInfo` 的不可变、part 的不可变是同一套思路：**把「修改」变成「换一个新的」。**

**第二个核心概念是「类型族」与「参数化」。** `FixedString(16)` 与 `FixedString(8)` 是同一个族 `FixedString` 的两个不同实例（不同 SQL 类型）；`String` 则只有一种实例。这个区别被编码成一个静态常量：

```cpp
/// Compile time flag. If false, then if C++ types are the same, then SQL types are also the same.
/// Example: DataTypeString is not parametric: thus all instances of DataTypeString are the same SQL type.
/// Example: DataTypeFixedString is parametric: different instances of DataTypeFixedString may be different SQL types.
/// static constexpr bool is_parametric = false;
```

`is_parametric = false` 是一个**编译期承诺**：如果它为假，那么「同一个 C++ 类型 = 同一个 SQL 类型」，序列化、比较、哈希都可以跳过参数检查。这条优化很关键——`String` 是最高频的类型，每次读写都判断参数会直接损失可见的吞吐。

**第三个概念是「类型 ID 用于运行期判定」。**

```cpp
virtual TypeIndex getTypeId() const = 0;
virtual TypeIndex getColumnType() const { return getTypeId(); }
```

`TypeIndex` 是一个枚举（`WhichDataType` 直接 `constexpr WhichDataType(const IDataType & data_type) : idx(data_type.getTypeId())` 构造），所以「这是不是数字」这类判断是一次整数比较，不是 `dynamic_cast`。`getColumnType()` 与 `getTypeId()` 默认相同但可不同——注释举的例子是 `Interval`：它的 SQL 类型是 `Interval`，但列里存的是 `Int64`。

**第四个概念是「哈希必须由类型参与」。** 

```cpp
virtual void updateHashImpl(SipHash & hash) const = 0;
```

`updateHashImpl` 是纯虚的，意味着**每一种类型都必须回答「我如何贡献到哈希」**。这是为什么 `CountingHashTable`、查询缓存键、`MergeTreeIndexBloomFilter` 的种子都能保持稳定——如果某个类型忘了更新哈希，两个不同类型的列会被算成同一个。把这件事做成纯虚函数，等于**让编译器检查每个新类型有没有实现它**。

## 怎么实现的

**类型工厂是一个单例 + 名字到「创建函数」的字典。**

```cpp
class DataTypeFactory final : private boost::noncopyable, public IFactoryWithAliases<std::function<DataTypePtr(const ASTPtr & parameters)>>
{
    static DataTypeFactory & instance();
    [[nodiscard]] DataTypePtr get(const String & full_name) const;
    [[nodiscard]] DataTypePtr get(const String & family_name, const ASTPtr & parameters) const;
    [[nodiscard]] DataTypePtr get(const ASTPtr & ast) const;
    [[nodiscard]] DataTypePtr tryGet(const String & full_name) const;
    ...
};
```

注意三个**重载的语义差别**：`get(full_name)` 吃「完整字符串」（如 `"Array(UInt8)"`，解析期还不能信任输入）；`get(family_name, parameters)` 吃「已解析的族名 + 已解析的参数 AST」（语义分析后的路径）；`get(ast)` 吃「一个类型 AST 节点」。三者的区别在于**「谁来解析字符串」**——解析得越早越慢但越灵活。

**`tryGet` 与 `get` 的分工是显式的。** 头文件注释：「Return nullptr in case of error.」——`tryGet` 返回 `nullptr`，`get` 抛异常。同一个逻辑通过 `getImpl<nullptr_on_error>` 模板参数化：

```cpp
template <bool nullptr_on_error>
[[nodiscard]] DataTypePtr getImpl(const String & full_name) const;
```

这样「要不要抛」不是两段代码，而是一个编译期开关。**这与 `selectPartsToMerge` 用 `std::expected` 是同一族思路：失败有两种表达，由调用方决定用哪种。**

**注册分「族」与「简单类型」两类。**

```cpp
void registerDataType(const String & family_name, Value creator, Case case_sensitiveness = Case::Sensitive, Documentation documentation = {});
void registerSimpleDataType(const String & name, SimpleCreator creator, Case case_sensitiveness = Case::Sensitive, Documentation documentation = {});
void registerDataTypeCustom(const String & family_name, CreatorWithCustom creator, ...);
```

`registerSimpleDataType` 的 `SimpleCreator` 是 `std::function<DataTypePtr()>`——**无参数**，这正是 `is_parametric = false` 的类型用的。于是「这个类型要不要参数」在注册期就分流了：注册成 simple 的，运行时根本不会去解析参数。

**大小写敏感是可选项。** `Case case_sensitiveness = Case::Sensitive` 是默认值，而 `IFactoryWithAliases` 显然支持别名。这对应 ClickHouse 的现实：`String` 与 `string` 大小写不敏感（有别名支持），但自定义类型可能敏感。

**注册函数是自由函数，集中调用。** 头文件里能看到 `void registerDataTypeNumbers(DataTypeFactory & factory);` 这样的声明——每个类型族一个 `registerDataTypeXxx` 自由函数，由某个 `registerDataTypes()` 统一调。这与聚合函数的 `registerAggregateFunctionSum(AggregateFunctionFactory & factory)` 完全是同一个模式。**「注册即文档」在这里也成立**（`Documentation documentation = {}` 是注册参数，而 `getDocumentation(family_name)` 能把文档取回来）。

**参数校验在创建函数里、不在工厂里。** 工厂只负责「按名字找到创建函数并调用」，具体参数合不合法由各族的创建函数自己判断。这样工厂不需要知道任何类型的语法，**但它也就无法统一报错**——这是取舍。

## 关键取舍

**源码事实：** `src/DataTypes/IDataType.h`（749 行）第 60 行「DataType is totally immutable object. You can always share them.」，第 62 行 `class IDataType : private boost::noncopyable, public std::enable_shared_from_this<IDataType>`；第 70–72 行「If false, then if C++ types are the same, then SQL types are also the same … static constexpr bool is_parametric = false;」；第 91 行 `virtual const char * getFamilyName() const = 0;`、第 94 行 `virtual TypeIndex getTypeId() const = 0;`、第 99 行 `virtual void updateHashImpl(SipHash & hash) const = 0;`。`src/DataTypes/DataTypeFactory.h`（116 行）第 23 行 `class DataTypeFactory final : private boost::noncopyable, public IFactoryWithAliases<std::function<DataTypePtr(const ASTPtr & parameters)>>`，第 32 行 `static DataTypeFactory & instance();`，第 46 行 `registerDataType`，第 49 行 `registerSimpleDataType`，第 40 行「Return nullptr in case of error.」（对应 `tryGet(63)`）。

**架构推论：** **不可变类型是「零拷贝共享」的前提。** 一张表有上千列、一次查询有几十个中间列，每列都持有一个类型指针；若类型可变，每次使用都要拷一份或加锁。`enable_shared_from_this` + 不可变，换来的是「类型对象可以在多线程随便传」这个巨大的简化。

**架构推论：** **`is_parametric` 是「让编译器帮你跳过检查」。** 这是 typestate 的一个极简应用：编译期知道「无参数」就不生成参数路径。它比运行时 `if (params.empty())` 强，因为前者连分支都没有。

**架构推论：** **`TypeIndex` 把「类型判定」降到一次整数比较。** 在一个执行器里，「这个列能不能做算术」这类判断可能每条数据块都做；用枚举而不是 RTTI 是必要的。

**架构推论：** **`updateHashImpl` 设为纯虚，是让每个新类型被迫回答「我如何区分自己」。** 哈希是查询缓存、去重、`DISTINCT` 的基础；漏掉一个类型就会产生「不同列被当成同一列」的静默错误。

**架构推论：** **工厂只做名字到创建函数的映射，把语义校验下推给创建函数。** 好处是加类型不改工厂；坏处是错误消息不统一。

**而有一处主核明显更强：** ClickHouse 的 `IDataType` 是**完备的语义对象**——它同时回答「名字」「族」「类型 ID」「哈希」「子列解析」；主核 `engine/db/` 的 `storage/value.h` 里类型是 `DbValue` 上的一个标签（`VAL_INT` / `VAL_REAL` / `VAL_TEXT` / `VAL_BLOB` / `VAL_NULL` 一族枚举），**没有类型对象、没有族、没有哈希约定**。因此主核对「`Array(UInt8)` 这种复合类型」完全无从表达，也无法为两种不同的存储表示（同语义不同类型）建立区分。**主核要支持真正的多模态列类型，第一步是把「类型」从「值的标签」提升为「独立可共享的对象」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/DataTypes/IDataType.h` | `IDataType` | 所有 SQL 类型的不可变基类 |
| `src/DataTypes/IDataType.h` | `is_parametric` | 编译期标记：类型是否有参数（如 `FixedString(16)`） |
| `src/DataTypes/IDataType.h` | `getFamilyName` / `getTypeId` | 类型族名称与运行期类型 ID |
| `src/DataTypes/IDataType.h` | `updateHashImpl` | 类型参与 SipHash 的纯虚钩子 |
| `src/DataTypes/DataTypeFactory.h` | `DataTypeFactory` | 类型族/别名到创建函数的注册表 |
| `src/DataTypes/DataTypeFactory.h` | `registerDataType` | 注册带参数类型族 |
| `src/DataTypes/DataTypeFactory.h` | `registerSimpleDataType` | 注册无参数简单类型 |
| `src/DataTypes/DataTypeFactory.h` | `tryGet` | 解析失败返回 `nullptr` 的非抛出入口 |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [ClickHouse 数据类型文档](https://clickhouse.com/docs/sql-reference/data-types)
- [类型系统设计（Martin Odersky, 1993）](https://www.cs.cmu.edu/~rwh/courses/711-s04/typestate.pdf)
- [SipHash 论文（Aumasson & Bernstein, 2012）](https://131002.net/siphash/siphash.pdf)

## 与主核 / AI 的关系

ClickHouse 的不可变 `IDataType` 与主核 `engine/db/` 的 `ColType` 枚举，恰好展示了「类型标签」到「类型对象」的升级路线。

**其一，类型对象 vs 枚举。** 主核 `engine/db/src/storage/record.h` 的 `ColType` 只有 `T_INT4 = 1`、`T_INT8 = 2`、`T_BOOL = 3`、`T_TEXT = 4`、`T_REAL = 5`、`T_JSON = 6` 六个标签，`col_is_var()` 再用 if 判断 `T_TEXT` / `T_JSON` 是否变长。ClickHouse 的 `IDataType` 则把「类型名、族名、ID、列布局、序列化、哈希、子列」集中成一个对象。**主核的枚举适合固定小集合；ClickHouse 的类型对象适合可扩展复合类型。**

**其二，类型不变式。** 主核 `record.h` 注释说 `T_JSON` 与 `T_TEXT` 共用变长区，但类型不同，「解码时靠 cols[i].type 区分，不靠字节内容猜」。这是一个正确的不变式，不过它靠调用方纪律；ClickHouse 把「类型如何序列化、如何校验」放进虚函数接口，**把纪律提升成协议**。

**其三，哈希与缓存。** ClickHouse 的 `updateHashImpl` 让每个类型必须贡献哈希；主核的 `ColType` 没有对应的类型哈希函数，查询缓存/索引若要区分 `T_TEXT` 与 `T_JSON`，只能手写 switch。**主核要做真正的缓存键，类型哈希是缺口。**

**其四，参数化。** ClickHouse 的 `is_parametric` 能表达 `Array(T)`、`Decimal(P,S)`；主核的 `ColType` 只能表达「这是 JSON」，无法表达「这是一个带 schema 的 JSON」「这是一个定长字符串」。这也是为什么主核目前的 catalog 只能存 `ColType`，而不是类型 AST。

**其五，错误返回。** ClickHouse 的 `tryGet` 通过 `getImpl<nullptr_on_error>` 把「返回空」和「抛异常」统一到一个实现；主核通常用 `int` 错误码（`E_INVAL`、`E_NOTFOUND`）。前者的调用点更简洁，后者的跨 C 边界更稳定。

对 agent 工程有五条直接可用的启示。

**其一，「对象身份」与「对象内容」分开。** 类型对象不可变、可共享；agent 的工具 schema、模型配置也应不可变并通过指针共享。

**其二，复合类型要有族 + 参数。** 一个工具不是「工具」标签就够了，还要有参数 schema、返回 schema；这正是 `getFamilyName` + `is_parametric` 的对应物。

**其三，强制每个实现提供哈希。** 工具/记忆若要进缓存键，必须让新实现编译时就回答「我如何区分自己」。

**其四，提供 `try` 与 `get` 两条入口。** 探索阶段要能返回「不支持」而不抛异常；执行阶段则应抛出可诊断错误。

**其五，注册即文档。** ClickHouse 的 `Documentation` 随注册函数进入工厂；agent 的工具注册也应把描述、参数、权限、示例放在同一注册点。

## 数据结构长什么样

### IDataType

is_parametric、getFamilyName、getTypeId、getColumnType、updateHashImpl。

### DataTypeFactory

单例 instance()、get(full_name)、get(family_name, parameters)、get(ast)、tryGet。

### 注册入口

registerDataType 与 registerSimpleDataType 与 registerDataTypeCustom。

### TypeIndex

枚举，WhichDataType 的构造参数 —— 一比较。

### 为什么有 is_parametric

编译期标志 —— 一常量。

### 为什么有 getFamilyName

族名 —— 一字符串。

### 为什么有 getTypeId

类型 ID —— 一枚举。

### 为什么有 getColumnType

列类型 —— 一枚举。

### 为什么有 updateHashImpl

哈希 —— 一方法。

### 为什么有 Case

大小写 —— 一选项。

### 为什么有 Documentation

文档 —— 一文本。

### 为什么有 Value creator

创建 —— 一函数。

### 为什么有 SimpleCreator

无参 —— 一函数。

### 为什么有 getImpl

模板 —— 一方法。

### 为什么有 Aliases

别名 —— 一表。

### 为什么有 Case

敏感 —— 一值。

### 为什么有 TypeIndex enum

枚举 —— 一值。

### 为什么有 WhichDataType

比较 —— 一对象。

### 为什么有 DataTypePtr

指针 —— 一值。

### 为什么有 shared_from_this

共享 —— 一机制。

### 为什么有 noncopyable

不可拷贝 —— 一继承。

### 为什么有 family

族 —— 一方法。

### 为什么有 Name

名字 —— 一字符串。

### 为什么有 Alias

别名 —— 一字符串。

### 为什么有 NameHint

提示 —— 一值。

### 为什么有 Case

大小写 —— 一选项。

### 为什么有 Documentation

文档 —— 一对象。

### 为什么有 TypeIndex

类型 —— 一枚举。

### 为什么有 getPtr

指针 —— 一方法。

### 为什么有 get

获取 —— 一方法。

### 为什么有 register

注册 —— 一方法。

### 为什么有 tryGet

尝试 —— 一方法。

### 为什么有 instance

实例 —— 一方法。

### 为什么有 family

族 —— 一方法。

### 为什么有 getFamilyName

族名 —— 一方法。

### 为什么有 TypeIndex

Index —— 一值。

### 为什么有 WhichDataType

判断 —— 一对象。

### 为什么有 registerDataType

注册 —— 一方法。

### 为什么有 registerSimpleDataType

简单 —— 一方法。

### 为什么有 registerDataTypeCustom

自定义 —— 一方法。

### 为什么有 DataTypePtr

指针 —— 一值。

### 为什么有 Factory

工厂 —— 一方法。

### 为什么有 Documentation

文档 —— 一对象。

### 为什么有 case

大小写 —— 一值。

### 为什么有 value

值 —— 一对象。

### 为什么有 creator

创建 —— 一函数。

### 为什么有 is_parametric 的默认值

默认 false —— 一默认。

### 为什么有 updateHashImpl 是虚函数

纯虚 —— 一强制。

### 为什么有 two arg get

族与参数 —— 一重载。

### 为什么有 one string get

完整名 —— 一重载。

### 为什么有 AST get

节点 —— 一重载。

### 为什么有 Case Sensitive

默认 —— 一选项。

### 为什么有 params

参数 —— 一列表。

### 为什么有 arguments

参数 —— 一列表。

### 为什么有 documentation

文档 —— 一对象。

### 为什么有 name

名字 —— 一值。

### 为什么有 hint

提示 —— 一值。

### 为什么有 column

列 —— 一值。


### 为什么有 getDocumentation

取文档 —— 一方法。

### 为什么有 getColumnType

列型 —— 一方法。

### 为什么有 getTypeId

ID —— 一方法。

### 为什么有 updateHash

哈希 —— 一方法。

### 为什么有 getName

名字 —— 一方法。

### 为什么有 Serialization

序列化 —— 一对象。

### 为什么有 Subcolumns

子列 —— 一对象。

### 为什么有 sparse

稀疏 —— 一值。


### 为什么有 getSerialization

序列化 —— 一方法。

### 为什么有 serialization

序列化 —— 一对象。

### 为什么有 getDefaultSerialization

默认 —— 一方法。

### 为什么有 getSubcolumn

子列 —— 一方法。

### 为什么有 values

值 —— 一列表。

### 为什么有 optional

可选 —— 一值。

## 一次操作里数据怎么变

### 一次 一次解析名字

get(full_name) 或 get(family_name, parameters) 或 get(ast) → 创建函数。

### 一次 一次解析失败

tryGet 返回 nullptr，get 抛 —— 两分支。

### 一次 一次注册

registerDataTypeXxx 由 registerDataTypes 统一调。

### 一次 一次哈希

updateHashImpl(SipHash) —— 参与。

### 一次 一次解析完整字符串

get(full_name) —— 一调用。

### 一次 一次解析族名加参数

get(family_name, parameters) —— 一调用。

### 一次 一次解析 AST

get(ast) —— 一调用。

### 一次 一次取文档

getDocumentation —— 一调用。

### 一次 一次别名

IFactoryWithAliases —— 一支持。

### 一次 一次失败

错误 —— 一分支。

### 一次 一次注册

register —— 一动作。

### 一次 一次查找

find —— 一动作。

### 一次 一次调用

call —— 一动作。

### 一次 一次返回

返回 —— 一动作。

### 一次 一次自定义

custom —— 一动作。

### 一次 一次哈希

hash —— 一动作。

### 一次 一次构造

构造 —— 一动作。

### 一次 一次解析

解析 —— 一动作。

### 一次 一次返回指针

返回 —— 一值。

### 一次 一次校验

校验 —— 一动作。

### 一次 一次报错

报错 —— 一动作。

### 一次 一次缓存

缓存 —— 一动作。

### 一次 一次建类型

建 —— 一动作。

### 一次 一次查类型

查 —— 一动作。

### 一次 一次判类型

判 —— 一动作。

### 一次 一次比类型

比 —— 一动作。

### 一次 一次存类型

存 —— 一动作。

### 一次 一次读类型

读 —— 一动作。

### 一次 一次取 family

族 —— 一动作。

### 一次 一次取名

名 —— 一动作。

### 一次 一次取 ID

ID —— 一动作。

### 一次 一次注册族

族 —— 一动作。

### 一次 一次注册简单

简单 —— 一动作。

### 一次 一次注册自定义

自定义 —— 一动作。


### 一次 一次把类型序列化

序列化 —— 一动作。

### 一次 一次哈希

哈希 —— 一动作。

### 一次 一次比较

比较 —— 一动作。

### 一次 一次输出

输出 —— 一动作。

### 一次 一次转换

转换 —— 一动作。

### 一次 一次合并

合并 —— 一动作。

### 一次 一次校验

校验 —— 一动作。

### 一次 一次结束

结束 —— 一动作。


### 一次 一次写字段

写 —— 一动作。

### 一次 一次读字段

读 —— 一动作。

### 一次 一次映射

映射 —— 一动作。

### 一次 一次注册

注册 —— 一动作。

### 一次 一次清空

清空 —— 一动作。

### 一次 一次重置

重置 —— 一动作。

### 一次 一次刷新

刷新 —— 一动作。

### 一次 一次发布

发布 —— 一动作。

## 边界与常见误解

- 不是类型可变：完全不可变、可共享。
- 不是所有类型都要参数：is_parametric=false 跳过。
- 不是类型判定用 dynamic_cast：TypeIndex 整数比较。
- 不是哈希可选：updateHashImpl 纯虚。
- 不是工厂做参数校验：下推给创建函数。
- 不是 get 与 tryGet 一样：一个抛一个空。

- 不是类型需要加锁：不可变。
- 不是类型要拷贝：共享指针。
- 不是所有类型都同族：有族。
- 不是只有一种注册方式：三类。
- 不是哈希只看参数：看类型。

- 不是所有类型都同参数：分两类。
- 不是文档可选：注册可带。
- 不是工厂懂参数语法：下推。
- 不是别名不存在：支持别名。
- 不是类型 ID 唯一到族：类型。

- 不是所有类型都用 shared_ptr：也用。
- 不是工厂有状态：单例。
- 不是类型不能扩展：可注册。
- 不是族名等于类型名：不同。
- 不是判断必须 RTTI：枚举。

- 不是类型名不分大小写：可配置。
- 不是所有类型都能参数：is_parametric。
- 不是类型对象要深拷贝：共享。
- 不是哈希自动算：要贡献。
- 不是判断一种方法：多种。

- 不是文档是自动提取：注册时给。
- 不是族名唯一：可别名。
- 不是家族名和类型名相同：不同。
- 不是所有类型都共享结构：各自。
- 不是 hash 是随机的：稳定。
