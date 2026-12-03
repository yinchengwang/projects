---
project: kuzu
feature: function-extension
title: 函数集合注册与扩展装载
page_type: feature
schema_version: 1
refs:
  - path: src/include/function/function_collection.h
    symbols: [FunctionCollection, get_function_set_fun, getFunctions]
  - path: src/include/catalog/catalog_entry/function_catalog_entry.h
    symbols: [FunctionCatalogEntry, getFunctionSet]
  - path: src/include/extension/extension_manager.h
    symbols: [ExtensionManager, registerStorageExtension, autoLoadLinkedExtensions, lookupExtensionsByFunctionName]
  - path: src/include/extension/extension_loader.h
    symbols: [ExtensionLoader, loadDependency]
---
## 一句话职责

集中注册内置函数集合、把重载集放进目录条目，并管理扩展的装载、依赖与自动发现。

## 机制是什么

Kùzu 的 `function/` 有 175 文件、16387 行，是最大的逻辑模块之一；`extension/` 目录本身还有 654 文件（algo、vector、fts、json 等扩展）。`FunctionCollection` 是这二者的连接点。

`FunctionCollection` 结构极简：一个 `get_function_set_fun`（返回 `function_set()` 的 `std::function`）、一个 `name`、`CatalogEntryType catalogEntryType`，加静态 `getFunctions()`。每个函数族（标量、聚合、表函数、复制函数等）通过一个注册宏把自己的 `getFunctionSet` 静态函数放进大表——`src/function/function_collection.cpp` 里的宏展开成 `{ _PARAM::getFunctionSet, _NAME, CatalogEntryType::SCALAR_FUNCTION_ENTRY }` 这样的行。

`FunctionCatalogEntry` 继承 `CatalogEntry`，持有一个 `function_set functionSet`，对外只给 `getFunctionSet()`。它的 `serialize()` 是 `KU_UNREACHABLE`，注释解释：「We always register functions while initializing the catalog, so we don't have to serialize functions.」——函数集在初始化时注册，不进磁盘格式。

`ExtensionManager` 负责扩展生命周期：`loadExtension(path, context)`、`registerStorageExtension(name, extension)`、`autoLoadLinkedExtensions(context)`、`lookupExtensionsByFunctionName(name)` / `lookupExtensionsByTypeName(name)`，以及 `toCypher()` 把已装载扩展导出成 Cypher 语句。内部维护 `loadedExtensions`、`extensionOptions`、`storageExtensions` 三个容器。

`ExtensionLoader` 是每个扩展必须实现的虚接口，只有 `loadDependency(context)` 一个纯虚方法加 `extensionName` 字段——**扩展自己声明依赖，由管理器按名字装载**。

## 怎么实现的

函数集的结构在 `src/include/function/function.h`：`Function` 有 `name`、`parameterTypeIDs`、`isReadOnly`；`function_set = std::vector<std::unique_ptr<Function>>`。`ScalarOrAggregateFunction` 再带 `returnTypeID` 与 `scalar_bind_func bindFunc`。每个具体函数族实现 `getFunctionSet()` 返回多个重载，例如 `ConcatFunction`、`ContainsFunction` 都在 `vector_string_functions.cpp` 里 push 多个带不同签名的 `ScalarFunction`。

注册走编译期宏表：`FunctionCollection::getFunctions()` 返回所有函数族的描述；catalog 初始化时遍历这张表，按 `catalogEntryType` 创建相应的 `FunctionCatalogEntry`。因为函数集不序列化，每次开库都重新注册——这也让版本升级时函数签名变化无需迁移磁盘格式。

扩展装载走 `ExtensionManager::loadExtension`；自动发现走 `autoLoadLinkedExtensions`，它用 `lookupExtensionsByFunctionName` / `lookupExtensionsByTypeName` 把 Cypher 里出现的未知函数/类型名映射到扩展名。仓内 `extension/` 下有 algo、vector、fts、json、postgres、duckdb、sqlite 等 14 个扩展目录，vector 扩展用 HNSW 索引、fts 用全文索引、algo 用内存图算法——这些都通过同一套扩展接口挂载。

## 关键取舍

**源码事实：** `FunctionCatalogEntry::serialize()` 直接 `KU_UNREACHABLE`，注释写明函数总在 catalog 初始化时注册；`FunctionCollection` 是三字段结构加静态 `getFunctions()`；`ExtensionLoader` 只有 `loadDependency` 一个纯虚方法。

**架构推论：** 函数不进磁盘格式让内置能力可以随版本自由演进，代价是每次开库都要重建函数目录——对嵌入式库可接受。

**架构推论：** 编译期宏表 + 静态 `getFunctions()` 让注册无运行时反射，符号在链接期确定；代价是扩展必须单独编译装载。

**架构推论：** 按函数名/类型名自动发现扩展，让未显式 LOAD 的函数也能触发装载，提升易用性；但名字冲突时需要明确的优先级规则。

**而有一处主核明显更强：`engine/db/` 的 SPI `registry.c` 把 SQL 函数、类型与模态能力统一注册，并通过 `pg_proc` 风格视图对外可查；Kùzu 的 `FunctionCollection` 是编译期表，agent 无法查询「当前有哪些函数与签名」，只能读头文件或调用 `SHOW_FUNCTIONS()`。** Kùzu 的增益是零反射、编译期确定的注册，主核的增益是注册表可查询。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/function/function_collection.h` | `FunctionCollection` | 函数族静态注册表 |
| `src/include/catalog/catalog_entry/function_catalog_entry.h` | `FunctionCatalogEntry` | 函数重载目录条目 |
| `src/include/extension/extension_manager.h` | `ExtensionManager` | 扩展装载与自动发现 |
| `src/include/extension/extension_loader.h` | `ExtensionLoader` | 扩展依赖接口 |

## 参考

- [Kùzu 源码：function_collection.h](https://github.com/kuzudb/kuzu/blob/master/src/include/function/function_collection.h)
- [Kùzu 扩展文档](https://docs.kuzudb.com/extensions/)
- [pybind11 官方文档](https://pybind11.readthedocs.io/)

## 与主核 / AI 的关系

对照 `engine/db/`：主核的 SPI `registry.c` 统一注册函数并提供 `pg_proc` 风格可查询视图；Kùzu 用编译期 `FunctionCollection` + `ExtensionManager` 做零反射注册，扩展自动发现靠函数名/类型名映射。主核有一处明显更强：**注册表可查询**——agent 能直接问「有哪些函数、什么签名」；Kùzu 主要靠 `SHOW_FUNCTIONS()` 或读源码。

对 agent 工程的启示有五条。其一，**注册放在编译期**：无运行时反射，符号链接期确定。其二，**函数不序列化**：能力随版本自由演进。其三，**扩展自己声明依赖**：`loadDependency` 把依赖管理交给扩展。其四，**按名字自动发现扩展**：未显式装载也能触发，提升易用性。其五，**能力注册表要可查询**：主核的 `pg_proc` 优势提醒我们，agent 的工具发现依赖可查询的能力面。
