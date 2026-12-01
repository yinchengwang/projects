---
project: duckdb
feature: function-catalog
title: 函数集与重载分派
page_type: feature
schema_version: 1
refs:
  - path: src/include/duckdb/function/function_set.hpp
    symbols: [ScalarFunctionSet, TableFunctionSet, GetFunctionByArguments]
  - path: src/include/duckdb/function/function.hpp
    symbols: [Function, SimpleFunction, FunctionProperties, FunctionSignature]
  - path: src/include/duckdb/catalog/catalog_set.hpp
    symbols: [CatalogSet, CreateEntry, GetEntry, DropEntry]
---
## 一句话职责

函数目录把同名不同签名的函数组织成 `FunctionSet`，按参数类型绑定重载，并把稳定性、NULL 处理等属性登记进目录。

## 机制是什么

DuckDB 的函数不是裸函数指针，而是带签名的对象。`function.hpp` 定义基类 `Function`（持有 `Identifier name`）与 `SimpleFunction`（持有 `FunctionSignature signature`），`SimpleFunction::GetKind()` 区分标量/聚合/窗口/表函数等种类。`FunctionProperties` 记录 `stability`、`null_handling`、`errors`、`collation_handling`、`requires_ordered_execution` 以及 `generic_properties`，并提供 `SetFallible()`、`SetVolatile()` 等快捷方法。

重载集合由 `function_set.hpp` 定义：`ScalarFunctionSet`、`AggregateFunctionSet`、`WindowFunctionSet`、`TableFunctionSet` 都继承 `FunctionSet<T>`，提供 `GetFunctionByArguments(context, arguments)`。`ScalarFunctionSet` 还有 `SetFallible`、`SetStability`、`SetArgProperties`、`SetStatisticsCallback`，它们通过 `ApplyToFunctions` 批量作用到集合内每个重载——**属性设置是集合级 API，避免逐个重载注册时漏配**。

`CatalogSet` 负责把这些函数对象放进目录。`CatalogSet::CreateEntry` 有 `CatalogTransaction`/`ClientContext` 两套重载，`GetEntry` 支持事务版本可见性，`DropEntry` 处理删除。`catalog_set.cpp` 的 `CreateEntryInternal` 里有一处重要逻辑：若名字不存在先 `StartChain`，若 `should_be_empty` 则 `VerifyVacancy`，最后 `map.UpdateEntry(std::move(value))`，并把旧 entry 压入事务 undo buffer，以便失败时恢复。

## 怎么实现的

`ScalarFunction` 的定义在 `scalar_function.hpp`（继承 `BaseScalarFunction<ScalarFunction>`），`TableFunction` 在 `table_function.hpp`（继承 `BaseTableFunction` 与 `SimpleFunction`）。声明与实现的分离让签名/属性属于 `SimpleFunction` 层，而执行回调属于各函数子类。

绑定时 `FunctionSet<T>::GetFunctionByArguments` 根据用户实参类型在重载里选择最佳匹配；`FunctionProperties` 的属性随后影响优化器：稳定性决定是否可常量折叠，`requires_ordered_execution` 决定能否并行重排，`errors` 决定能否在扫描期应用。目录里的 `CatalogEntry` 版本链让事务内的 `CREATE FUNCTION` 与其它 DDL 一样可回滚。

`FunctionProperties::GetBooleanProperty`（`function.hpp`）允许扩展挂自定义属性（例如 `"duckdb.collation.combinable"`），`GetGenericProperties()` 返回整个 `unordered_map<string, Value>`。这是扩展在不改核心结构的前提下携带元数据的入口。

## 关键取舍

**源码事实：** `src/include/duckdb/function/function.hpp` 定义 `class SimpleFunction : public Function`，持有 `FunctionSignature signature`；`:551` 的 `FunctionProperties` 含 `stability`、`null_handling`、`errors`、`requires_ordered_execution` 与 `generic_properties`，并提供 `SetFallible()`/`SetVolatile()`；`src/include/duckdb/function/function_set.hpp` 的 `ScalarFunctionSet` 提供 `GetFunctionByArguments` 与 `ApplyToFunctions` 批量属性设置；`src/catalog/catalog_set.cpp` 注释「Push the old entry in the undo buffer for this transaction, so it can be restored in the event of failure」。

**架构推论：** 属性跟着函数对象走，优化器无需另查表就知道能否常量折叠/并行；集合级 API 保证同一名字的所有重载属性一致。**目录变更进事务 undo** 让扩展注册与内置 DDL 共享回滚语义。

**架构推论：** `GetGenericProperties` 的 `unordered_map<string, Value>` 是扩展元数据的逃生口，避免为每个扩展改核心结构。

**而有一处主核明显更强：SPI 的双层注册表。** 主核 `src/spi/registry.c` 与 `index_am.h`/`storage_am.h` 把「访问方法能力（AM_CAP_BATCH_SCAN 等）」做成查询表；DuckDB 的函数属性虽丰富，但没有 `pg_am.amcanorder` 那样让优化器按能力枚举索引/函数族的系统目录视图。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/function/function_set.hpp` | `ScalarFunctionSet` | 重载集合与按参选择 |
| `src/include/duckdb/function/function.hpp` | `SimpleFunction` | 签名与函数属性 |
| `src/include/duckdb/function/function.hpp` | `FunctionProperties` | 稳定性/NULL/错误属性 |
| `src/include/duckdb/catalog/catalog_set.hpp` | `CatalogSet` | 函数目录与事务可见性 |

## 参考

- [DuckDB 源码：function_set.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/function_set.hpp)
- [DuckDB 源码：function.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/function.hpp)
- [DuckDB 源码：catalog_set.cpp](https://github.com/duckdb/duckdb/blob/main/src/catalog/catalog_set.cpp)
- [DuckDB 文档：扩展概览](https://duckdb.org/docs/extensions/overview)

## 与主核 / AI 的关系

主核 `engine/db/` 的注册面由 SPI 承担：`src/spi/registry.c` 管理访问方法，`index_am.h`/`storage_am.h` 声明 `AM_CAP_BATCH_SCAN` 等能力位，`catalog.c` 的表/列元数据是结构化可查的。但它没有「同名函数按参数类型选重载」的函数目录，也没有 `pg_proc`/`pg_am` 那样的系统视图。DuckDB 的 `FunctionSet<T>` + `FunctionProperties` 把签名、稳定性、NULL 语义、错误模式挂在函数对象上，并在 `CatalogSet` 的版本链里参与事务——这更接近 PG 的目录设计。

**有一处主核明显更强：访问方法能力可被优化器枚举。** 主核的 `AM_CAP_*` 位让执行器在 `fill_batch_via_am` 与 `fill_batch_rowwise` 之间选择，类似 PG 的 `pg_am.amcanorder`；DuckDB 的函数属性虽丰富，但缺少让优化器按能力枚举「索引/函数族」的等价系统目录。PG 的 `pg_settings.source`、主核的配置来源分离在这里是另一个对照点：DuckDB 的属性是对象自带的，却不提供「这个属性从哪里来」的溯源。

对 agent 工程最直接的价值有五条。其一，**工具/函数要有签名与属性**：不是只有名字，还要有参数类型、稳定性、是否可抛错。其二，**同名不同参要能分流**：`GetFunctionByArguments` 是重载分派的范例。其三，**属性要集合级批量设置**：避免注册时漏配某个重载。其四，**自定义属性要有逃生口**：`generic_properties` 的 map 让扩展不改核心结构。其五，**注册要进事务**：`CatalogSet::CreateEntry` 把旧 entry 压入 undo buffer，让函数注册可回滚。
