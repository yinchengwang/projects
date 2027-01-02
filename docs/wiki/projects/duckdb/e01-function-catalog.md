---
project: duckdb
feature: function-catalog
title: 函数集与重载分派
page_type: feature
schema_version: 2
refs:
  - path: src/include/duckdb/function/function_set.hpp
    symbols: [ScalarFunctionSet, TableFunctionSet, GetFunctionByArguments]
  - path: src/include/duckdb/function/function.hpp
    symbols: [Function, SimpleFunction, FunctionProperties, FunctionSignature]
  - path: src/include/duckdb/catalog/catalog_set.hpp
    symbols: [CatalogSet, CreateEntry, GetEntry, DropEntry]
---
<figure class="wiki-viz" data-viz="duckdb-e01-function-catalog" data-kind="flow-chart" data-title="函数集与重载分派：FunctionProperties、FunctionSet 与 CatalogSet"></figure>

## 一句话职责



函数目录把同名不同签名的函数组织成 `FunctionSet`，按参数类型绑定重载，并把稳定性、NULL 处理等属性登记进目录。

DuckDB 把每个函数做成带名字、FunctionSignature 与 FunctionProperties 属性的对象，同名重载归入 FunctionSet（ScalarFunctionSet 等），绑定时由 GetFunctionByArguments 按实参类型选出匹配重载；函数集合包装为 CatalogEntry 存入 CatalogSet，CreateEntryInternal 把旧条目压入事务 undo 让目录变更可回滚。

DuckDB 把每个函数做成带名字、FunctionSignature 与 FunctionProperties 属性的对象，同名重载归入 FunctionSet（ScalarFunctionSet 等），绑定时由 GetFunctionByArguments 按实参类型选出匹配重载；函数集合包装为 CatalogEntry 存入 CatalogSet，CreateEntryInternal 把旧条目压入事务 undo 让目录变更可回滚。

## 先讲个场景


你写下 `SELECT upper(name), round(amount, 2) FROM t`。引擎要做两件事：第一，`upper` 和 `round` 到底是什么——是内建函数还是扩展注册的函数？同一个名字可能对应好几个签名（`round(x)` 与 `round(x, n)` 是两个重载），要按你传的实参类型挑出最合适的那一个。第二，选定之后，优化器还要知道这个函数是不是确定性的（参数是常量时能不能提前算）、碰到 NULL 会不会自动返回 NULL、会不会抛错、能不能并行重排——这些回答不是从函数体里推出来的，而是函数注册时随签名一起声明的一组属性。

所以 DuckDB 里的函数是一个带名字、带签名、带属性，并且通常一组重载一起存在的对象，而不是一个裸函数指针。它们被登记在 catalog 里：目录是一个事务可见的「名字到条目」的映射，条目里包着函数对象。扩展注册的函数也走同一条路，因此对 SQL 层的解析者来说，内建函数与扩展函数没有任何区别。这一页讲函数对象与函数集、重载如何按实参选择，以及目录集合怎样保存它们。

## 数据结构长什么样






### 函数对象的层次

`function.hpp`：`class Function { Identifier name; }` → `class SimpleFunction : public Function { FunctionSignature signature; }` → 各类具体函数：`ScalarFunction : BaseScalarFunction<ScalarFunction>`（`scalar_function.hpp`）、`AggregateFunction`、`WindowFunction`、`TableFunction : BaseTableFunction, SimpleFunction`（`table_function.hpp`）、`PragmaFunction`、`TypeFunction` 等。`FunctionSignature` 是一个参数列表（`vector<FunctionParameter> parameters`）加 `LogicalType return_type`；`FunctionParameter` 带 `type`、`name` 与 `FunctionParameterKind kind`。签名提供 `AddParameter`、`AddKeywordOnly`、`AddPositionalOnly`、`AddArgs`、`AddKwargs` 等构造辅助，以及 `Equal`、`IsSameOverload` 等比较方法。

### `FunctionProperties`

`function.hpp` 的 `FunctionProperties` 是函数的属性包：`FunctionStability stability`（`CONSISTENT` / `VOLATILE` / `CONSISTENT_WITHIN_QUERY`）、`FunctionNullHandling null_handling`（`DEFAULT_NULL_HANDLING` / `SPECIAL_HANDLING`）、`errors` 相关字段、`collation_handling`（`FunctionCollationHandling`）、`requires_ordered_execution`，以及 `generic_properties`（`unordered_map<string, Value>`）。方法有 `SetStability`、`SetNullHandling`、`SetFallible()`、`SetVolatile()`、`GetBooleanProperty(name, default)`、`GetGenericProperties()`。

### `FunctionSet<T>` 与 `CatalogSet`

`function_set.hpp`：`template <class T> class FunctionSet` 持有 `vector<shared_ptr<T>> functions`，有 `GetFunctionByArguments(ClientContext &, const vector<LogicalType> &)` 与 `ApplyToFunctions(lambda)`。子类 `ScalarFunctionSet`、`AggregateFunctionSet`、`WindowFunctionSet`、`TableFunctionSet`。

`CatalogSet`（`catalog_set.hpp`）：注释「The Catalog Set stores (key, value) map of a set of CatalogEntries」。成员 `CatalogEntryMap map`。方法 `CreateEntry(CatalogTransaction, name, unique_ptr<CatalogEntry>, ...)`、`CreateEntry(ClientContext &, ...)`、`DropEntry(...)`、`GetEntry(...)`、`GetEntryDetailed(...)`、`CreateEntryInternal(...)` 等；另有 `case_insensitive_map.hpp` 保证名字大小写不敏感。

### 签名里的参数种类

一个函数签名除了参数的类型与返回类型，还写明每个参数在调用语法里的种类：普通参数按位置传入、只能按位置传入的参数、只能按名字传入的参数、可以展开成任意多个的重复参数，以及接收一组「名字与值」的关键字参数。种类之所以进入签名而不只是绑定器的约定，是因为它影响重载匹配：一个函数可能同时有按位置和按名字调用的两条路径，也可能接收任意个数的参数让实际参数个数在绑定期才确定。每个参数还可以有名字与默认值，这样调用时可以省略有默认值的末尾参数。签名之间的相等判断会考虑到这些信息，避免把只有参数种类不同的两个签名误判为同一重载。

### 目录条目的版本链

目录里一个名字对应的不是单个条目对象，而是一条条目版本链：每次创建、替换或删除这个目录对象，都往链上追加一个新版本，每个版本带着它的创建事务与删除事务标识。一个读取者（带着自己的事务）沿链找到对自己可见的那一版：在它开始之前创建且未被删除的，或是它自己事务内新创建的。旧版本不会被立刻释放：如果另一个更早的事务还在用，它仍然需要被看到。因此目录条目的链与数据行的多版本是同一个思路，只是对象是表、视图、函数、类型这些模式对象。创建失败时，被替换的旧条目已经从链上被挪走，事务的撤销缓冲里记着它就足以在回滚时把它放回原位。

### 函数集合本身怎么被保存

同名函数的一组重载是一个容器：内部按函数种类的不同存着指向各具体函数对象的共享指针向量，同时记住共同的函数名。容器对外最常用的操作就是按参数类型选出匹配的重载，以及对所有重载批量应用同一项属性设定。注册时，先构造好各个具体函数对象（每个带自己的签名与执行回调），把它们放进对应种类的容器，再由这个容器构造出一个目录条目，存入目录映射。因而「名字到重载集合到具体函数」是三层：目录层管名字与可见性，集合层管同名下的多签名，函数对象层管单个实现的签名与属性。

## 机制是什么


DuckDB 的函数不是裸函数指针，而是带签名的对象。`function.hpp` 定义基类 `Function`（持有 `Identifier name`）与 `SimpleFunction`（持有 `FunctionSignature signature`），`SimpleFunction::GetKind()` 区分标量/聚合/窗口/表函数等种类。`FunctionProperties` 记录 `stability`、`null_handling`、`errors`、`collation_handling`、`requires_ordered_execution` 以及 `generic_properties`，并提供 `SetFallible()`、`SetVolatile()` 等快捷方法。

重载集合由 `function_set.hpp` 定义：`ScalarFunctionSet`、`AggregateFunctionSet`、`WindowFunctionSet`、`TableFunctionSet` 都继承 `FunctionSet<T>`，提供 `GetFunctionByArguments(context, arguments)`。`ScalarFunctionSet` 还有 `SetFallible`、`SetStability`、`SetArgProperties`、`SetStatisticsCallback`，它们通过 `ApplyToFunctions` 批量作用到集合内每个重载——**属性设置是集合级 API，避免逐个重载注册时漏配**。

`CatalogSet` 负责把这些函数对象放进目录。`CatalogSet::CreateEntry` 有 `CatalogTransaction`/`ClientContext` 两套重载，`GetEntry` 支持事务版本可见性，`DropEntry` 处理删除。`catalog_set.cpp` 的 `CreateEntryInternal` 里有一处重要逻辑：若名字不存在先 `StartChain`，若 `should_be_empty` 则 `VerifyVacancy`，最后 `map.UpdateEntry(std::move(value))`，并把旧 entry 压入事务 undo buffer，以便失败时恢复。

### 为什么需要「函数对象 + 属性」这一层

如果函数只是一个回调指针，那么优化器要推断「这个函数是不是确定性的、遇到 NULL 会怎样、会不会抛错」就只能靠函数名白名单——这对扩展函数（用户自定义的）完全不可行。把属性作为函数对象的一部分注册，扩展函数与内建函数就能以同一种方式被优化器理解。签名则解决了另一个问题：SQL 是弱类型的（字面量、隐式转换），同一个函数名对不同参数类型要有不同实现；把签名列表作为函数集一起注册，绑定器就能在编译期做出重载决议并插入必要的转换。

## 怎么实现的




`ScalarFunction` 的定义在 `scalar_function.hpp`（继承 `BaseScalarFunction<ScalarFunction>`），`TableFunction` 在 `table_function.hpp`（继承 `BaseTableFunction` 与 `SimpleFunction`）。声明与实现的分离让签名/属性属于 `SimpleFunction` 层，而执行回调属于各函数子类。

绑定时 `FunctionSet<T>::GetFunctionByArguments` 根据用户实参类型在重载里选择最佳匹配；`FunctionProperties` 的属性随后影响优化器：稳定性决定是否可常量折叠，`requires_ordered_execution` 决定能否并行重排，`errors` 决定能否在扫描期应用。目录里的 `CatalogEntry` 版本链让事务内的 `CREATE FUNCTION` 与其它 DDL 一样可回滚。

`FunctionProperties::GetBooleanProperty`（`function.hpp`）允许扩展挂自定义属性（例如 `"duckdb.collation.combinable"`），`GetGenericProperties()` 返回整个 `unordered_map<string, Value>`。这是扩展在不改核心结构的前提下携带元数据的入口。

### `CreateEntryInternal` 怎样保护目录条目

`CatalogSet::CreateEntryInternal` 在写入 `map` 之前处理版本链：如果这个名字此前没有条目，先 `StartChain` 建立一个版本链的开始；如果调用方要求该位置为空（`should_be_empty`），先 `VerifyVacancy` 确认当前没有其它条目占位；随后 `map.UpdateEntry(std::move(value))` 把新条目放进映射，并将旧条目压入事务的 `undo_buffer`（`catalog_set.cpp` 注释：「Push the old entry in the undo buffer for this transaction, so it can be restored in the event of failure」）。`GetEntry` 读的时候则调 `GetEntryInternal` → `GetEntryForTransaction` 沿版本链按事务 ID 找出对该事务可见的版本。于是 `CREATE FUNCTION`、`DROP FUNCTION` 与数据变更一样是事务性的：回滚会把旧条目恢复回来。

### 属性打包与查询

函数属性的成员以若干具名字段集中在同一结构里（稳定性、空值处理、是否可能出错、排序规则处理、是否要求有序执行、以及通用属性映射），并提供一组读写方法：设置稳定性或空值处理可以直接改对应字段；标记易错或易变更则有专门的便捷方法，它们只是对底层字段赋值的语义化别名。通用属性是一个从字符串键到值的映射，任何扩展都可以往里面挂自己命名的键；核心在查询时不会因为遇到未知键而报错，而是把默认值作为缺省返回。这种设计让新增属性不必改动函数结构体本身，代价是拼写错误只能在运行时表现为「取不到、走了默认值」。

### 属性打包与查询

函数属性的成员以若干具名字段集中在同一结构里（稳定性、空值处理、是否可能出错、排序规则处理、是否要求有序执行、以及通用属性映射），并提供一组读写方法：设置稳定性或空值处理可以直接改对应字段；标记易错或易变更则有专门的便捷方法，它们只是对底层字段赋值的语义化别名。通用属性是一个从字符串键到值的映射，任何扩展都可以往里面挂自己命名的键；核心在查询时不会因为遇到未知键而报错，而是把默认值作为缺省返回。这种设计让新增属性不必改动函数结构体本身，代价是拼写错误只能在运行时表现为「取不到、走了默认值」。

## 一次操作里数据怎么变






### 一次 `upper(name)` 从目录到执行回调

1. Binder 看到函数调用 `upper(name)`：在目录中按名字 `upper` 查 `CatalogSet::GetEntry(transaction, "upper")`，得到一个条目；向下转型为标量函数条目，取回它的 `ScalarFunctionSet`（包含 `upper(VARCHAR)` 以及可能的其它重载）。
2. 对实参 `name` 求类型（设为 `VARCHAR`），调用 `GetFunctionByArguments(context, arguments)`：在重载中匹配到 `upper(VARCHAR) -> VARCHAR`，返回该 `shared_ptr<const ScalarFunction>`。
3. Binder 构造 `BoundFunctionExpression`，内含这个函数对象、实参表达式列表与返回类型；若实参类型与签名不完全一致，会插入隐式 `CAST`。
4. 优化器读取这个函数的 `FunctionProperties`：`upper` 是 `CONSISTENT`，若参数是常量（如 `upper('a')`）可在 `ExpressionRewriter` 阶段折叠为 `'A'`；`DEFAULT_NULL_HANDLING` 表示参数为 NULL 时结果自动为 NULL。
5. 执行时 `ExpressionExecutor::ExecuteFunction` 按函数的执行方式（标量函数回调指针）选一元执行器，把实参向量转换为统一格式并循环调用，结果写进结果向量。

### 一次目录替换在版本链上留下什么

假设会话先创建了一个名为 `myfun` 的函数，随后在同一会话里再次声明同名函数以替换它。第一次创建时，目录集合在这个名字下建立了第一个链节点，条目记着创建它的事务；提交后别的会话按自己的事务可见性可以找到这一版。第二次创建时，新条目被挂在链上并标记旧条目的删除事务，旧条目被放进本事务的撤销缓冲。若本事务提交，其他新开始的事务便看到新版本；若本事务回滚，撤销缓冲里的旧条目恢复成当前版本，链上的新条目作废。在此期间，一个早于第二次创建就已开始的事务仍按自己的快照看到旧版本，不会因为它被别人替换而突然读到新函数。目录变更与数据行的多版本可见性在这里完全是同一条规则。

### 绑定时匹配到无解会怎样

若实参的类型与所有重载都不相容（例如给只接受整数的函数传一个列表），绑定器在调用重载选择之后拿不到任何候选，于是直接抛出绑定错误，并在消息里列出这个函数名以及可用的重载提示。若存在多个都「差不多」的候选，选择过程按类型转换的代价排序，宁可报错也不悄悄挑一个需要多步转换的。调用里带关键字参数时，绑定阶段还会把每个按名字传入的实参与签名中对应的参数名对齐，然后才进入类型匹配；所以同一个函数按位置调用与按名字调用最终会落到同一个重载上，但参数在表达式里的排列顺序可以不同。

## 边界与常见误解




1. **「函数重载在运行时才选」——不。** 重载在绑定期就按实参类型选定了，执行期只调用选中的那个函数对象；绑定失败抛 Binder 错误。
2. **「函数就是一个裸函数指针」——不是。** 函数对象带名字、签名（参数类型、种类、返回类型）和属性（稳定性、空值处理、是否抛错等）；优化器读属性、执行器读回调。
3. **「函数的属性只影响执行、不影响优化」——属性恰恰主要给优化器用。** 稳定性决定能否常量折叠，`errors` 决定能否在扫描期安全应用，`requires_ordered_execution` 影响并行重排。
4. **「扩展函数是特殊一类」——不是。** 扩展通过 `ExtensionLoader::RegisterFunction` 把函数集注册进同一个目录，SQL 层解析方式与内建函数一致。
5. **「函数名区分大小写」——目录使用大小写不敏感的映射。** `LOWER`、`lower` 解析到同一函数。
6. **「每个重载要分别设置属性」——集合级 API 可一次设置全部重载。** `ScalarFunctionSet::SetFallible`、`SetStability` 等都通过 `ApplyToFunctions` 作用到集合内每个函数。

7. **「函数属性是给文档看的」——不是。** 稳定性、是否可能出错、是否要求有序执行，都会被优化器在常量折叠、是否可下推与可否并行重排的判断中实际读取。
8. **「一个目录名字只能对应一个函数」——可以对应一组重载。** 目录里存的是函数集合的条目，绑定器取出集合后再按实参类型选具体重载；因此同名但签名不同的函数是同一个目录名字下的多个对象。

## 关键取舍


**源码事实：** `src/include/duckdb/function/function.hpp` 定义 `class SimpleFunction : public Function`，持有 `FunctionSignature signature`；`:551` 的 `FunctionProperties` 含 `stability`、`null_handling`、`errors`、`requires_ordered_execution` 与 `generic_properties`，并提供 `SetFallible()`/`SetVolatile()`；`src/include/duckdb/function/function_set.hpp` 的 `ScalarFunctionSet` 提供 `GetFunctionByArguments` 与 `ApplyToFunctions` 批量属性设置；`src/catalog/catalog_set.cpp` 注释「Push the old entry in the undo buffer for this transaction, so it can be restored in the event of failure」。

**架构推论：** 属性跟着函数对象走，优化器无需另查表就知道能否常量折叠/并行；集合级 API 保证同一名字的所有重载属性一致。**目录变更进事务 undo** 让扩展注册与内置 DDL 共享回滚语义。

**架构推论：** `GetGenericProperties` 的 `unordered_map<string, Value>` 是扩展元数据的逃生口，避免为每个扩展改核心结构。

**而有一处主核明显更强：SPI 的双层注册表。** 主核 `src/spi/registry.c` 与 `index_am.h`/`storage_am.h` 把「访问方法能力（AM_CAP_BATCH_SCAN 等）」做成查询表；DuckDB 的函数属性虽丰富，但没有 `pg_am.amcanorder` 那样让优化器按能力枚举索引/函数族的系统目录视图。

### 注册时的便利与运行时的开销

把所有重载放在一个集合里注册并支持集合级属性设置，减少了漏配；但重载数量一多，绑定期为了选择最佳匹配要做类型兼容性检查，绑定成本随重载数增长。属性包用通用的字符串键值映射（`generic_properties`）让扩展能挂自定义信息而不必改核心结构，代价是这些属性的含义只有读过它们的优化器/扩展才知道，核心无法校验。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/function/function_set.hpp` | `ScalarFunctionSet` | 重载集合与按参选择 |
| `src/include/duckdb/function/function.hpp` | `SimpleFunction` | 签名与函数属性 |
| `src/include/duckdb/function/function.hpp` | `FunctionProperties` | 稳定性/NULL/错误属性 |
| `src/include/duckdb/catalog/catalog_set.hpp` | `CatalogSet` | 函数目录与事务可见性 |

### 符号与文件对应

- `src/include/duckdb/function/function.hpp`：`Function`、`SimpleFunction`、`FunctionSignature`、`FunctionParameter`、`FunctionProperties`、`FunctionStability`、`FunctionNullHandling`、`FunctionKind`。
- `src/include/duckdb/function/function_set.hpp`：`FunctionSet<T>`、`ScalarFunctionSet`、`GetFunctionByArguments`、`ApplyToFunctions`、`SetFallible`、`SetStability`。
- `src/include/duckdb/function/scalar_function.hpp` / `table_function.hpp`：`ScalarFunction`、`TableFunction`。
- `src/include/duckdb/catalog/catalog_set.hpp` / `src/catalog/catalog_set.cpp`：`CatalogSet`、`CreateEntry`、`CreateEntryInternal`、`DropEntry`、`GetEntry`、`CatalogEntryMap`。
- `src/include/duckdb/main/extension/extension_loader.hpp`：`ExtensionLoader::RegisterFunction`。

## 参考




- [DuckDB 源码：function_set.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/function_set.hpp)
- [DuckDB 源码：function.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/function.hpp)
- [DuckDB 源码：catalog_set.cpp](https://github.com/duckdb/duckdb/blob/main/src/catalog/catalog_set.cpp)
- [DuckDB 文档：扩展概览](https://duckdb.org/docs/extensions/overview)

- [DuckDB 文档：函数与扩展（CREATE FUNCTION 与扩展注册）](https://duckdb.org/docs/stable/sql/expressions/overview)
- [DuckDB 源码：function_set.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/function_set.hpp)
- [DuckDB 源码：catalog_set.cpp](https://github.com/duckdb/duckdb/blob/main/src/catalog/catalog_set.cpp)

- [DuckDB 文档：函数重载与类型推导（SQL 函数概览）](https://duckdb.org/docs/stable/sql/expressions/overview)
- [DuckDB 源码：function.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/function.hpp)
- [DuckDB 源码：catalog_set.cpp](https://github.com/duckdb/duckdb/blob/main/src/catalog/catalog_set.cpp)

- [DuckDB 文档：函数重载与类型推导（SQL 函数概览）](https://duckdb.org/docs/stable/sql/expressions/overview)
- [DuckDB 源码：function.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/function.hpp)
- [DuckDB 源码：catalog_set.cpp](https://github.com/duckdb/duckdb/blob/main/src/catalog/catalog_set.cpp)

## 与主核 / AI 的关系

主核 `engine/db/` 的注册面由 SPI 承担：`src/spi/registry.c` 管理访问方法，`index_am.h`/`storage_am.h` 声明 `AM_CAP_BATCH_SCAN` 等能力位，`catalog.c` 的表/列元数据是结构化可查的。但它没有「同名函数按参数类型选重载」的函数目录，也没有 `pg_proc`/`pg_am` 那样的系统视图。DuckDB 的 `FunctionSet<T>` + `FunctionProperties` 把签名、稳定性、NULL 语义、错误模式挂在函数对象上，并在 `CatalogSet` 的版本链里参与事务——这更接近 PG 的目录设计。

**有一处主核明显更强：访问方法能力可被优化器枚举。** 主核的 `AM_CAP_*` 位让执行器在 `fill_batch_via_am` 与 `fill_batch_rowwise` 之间选择，类似 PG 的 `pg_am.amcanorder`；DuckDB 的函数属性虽丰富，但缺少让优化器按能力枚举「索引/函数族」的等价系统目录。PG 的 `pg_settings.source`、主核的配置来源分离在这里是另一个对照点：DuckDB 的属性是对象自带的，却不提供「这个属性从哪里来」的溯源。

对 agent 工程最直接的价值有五条。其一，**工具/函数要有签名与属性**：不是只有名字，还要有参数类型、稳定性、是否可抛错。其二，**同名不同参要能分流**：`GetFunctionByArguments` 是重载分派的范例。其三，**属性要集合级批量设置**：避免注册时漏配某个重载。其四，**自定义属性要有逃生口**：`generic_properties` 的 map 让扩展不改核心结构。其五，**注册要进事务**：`CatalogSet::CreateEntry` 把旧 entry 压入 undo buffer，让函数注册可回滚。
