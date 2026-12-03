---
project: orientdb
feature: sql-parser-statement-cache
title: SQL 语句解析与 LRU 语句缓存
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/com/orientechnologies/orient/core/sql/parser/OStatementCache.java
    symbols: [OStatementCache, LinkedHashMap, removeEldestEntry, getStatement, parse, mapSize, originalStatement]
  - path: core/src/main/java/com/orientechnologies/orient/core/sql/parser/OrientSql.java
    symbols: [OrientSql, SelectStatement, MatchStatement, WhereClause, parse, parseScript, OStatement, OSelectStatement]
---
## 一句话职责

把一条 SQL 文本变成可复用的 `OStatement` 语法树：先由 JavaCC 生成的 `OrientSql` 做词法与语法解析，再由 `OStatementCache` 用 LinkedHashMap 实现的有界 LRU 缓存挡住重复解析；本层不生成执行计划、不访问存储、不写 WAL。

## 机制是什么

OrientDB 的 SQL 前端不是解释器式的「边读边执行」，而是**解析一次、树形复用**。`OStatementCache` 的类注释写得很直白：它是「an LRU cache for already parsed SQL statement executors」，并且「stores itself in the storage as a resource」，同时「acts as an entry point for the SQL parser」。这决定了它的双重身份：既是解析器门面，又是数据库级资源。

缓存的键是完整的 SQL 字符串，值是一个 `OStatement`。命中时直接返回同一个语法树对象；未命中时调用 `parse` 新建 `OrientSql`，`osql.parse()` 产出 `OStatement`，再把原始文本写回 `result.originalStatement`。这一步很关键：语法树本身不保留原文，缓存层替它记住，后续的错误消息与执行计划缓存都以原文为键。

`OrientSql` 是 JavaCC 自动生成的解析器，源文件里能看到 `SelectStatement`、`MatchStatement`、`WhereClause` 等成百上千个产生式方法，以及 `parseScript`、`parse` 两个 public 入口。语句类型并不只有 SELECT：CREATE CLASS、ALTER SECURITY POLICY、BEGIN/COMMIT/ROLLBACK、HA SYNC 等 DDL 与事务语句都走同一个 `OStatement` 抽象根。换言之，SQL 前端统一处理「数据查询」与「管理命令」两类文本。

## 怎么实现的

`OStatementCache` 的构造函数接收一个 `size`，内部用匿名子类继承 `LinkedHashMap<String, OStatement>`，并覆写 `removeEldestEntry`：`return super.size() > mapSize;`。这就是全部淘汰逻辑——超过阈值时淘汰最老条目，`mapSize == 0` 时 `contains` 与 `getStatement` 都直接绕过缓存走 `parse`。

`getStatement` 的命中路径显式做了 LRU 的「读即刷新」：`synchronized (map)` 块内先 `map.remove(statement)`，再把结果 `map.put(statement, result)`，让该键移动到链表尾部；未命中则在解析完成后再次 `synchronized` 写入。这里有个值得注意的取舍：解析本身**不在锁内**，只有 Map 结构操作在锁内，所以慢解析不会阻塞其它会话的缓存命中，但同一条语句在并发冷启动时可能被解析多次。

异常路径上，`parse` 捕获 JavaCC 的 `ParseException` 与词法层的 `TokenMgrError`，分别交给两个 `throwParsingException` 重载，统一转成 `OCommandSQLParsingException`。这保证了上层只面对一种异常类型，不必知道解析器是 JavaCC 还是别的生成器。`clear()` 则提供缓存清空入口，供配置变更时调用。

与执行计划层的关系是「两段缓存」：语句缓存缓存语法树，`OExecutionPlanCache` 缓存执行计划；后者有 `onSchemaUpdate`、`onIndexManagerUpdate` 等失效钩子，前者只按容量淘汰。这个分工让文本完全相同的语句跳过解析，但 schema 变化仍能通过计划缓存的失效机制让执行策略更新。

## 关键取舍

**源码事实：** `OStatementCache` 的构造函数用 `new LinkedHashMap<String, OStatement>(size)` + `removeEldestEntry` 实现有界 LRU，`mapSize` 为 0 时 `contains` 与 `getStatement` 都退化为直接 `parse`；`parse` 返回前写 `result.originalStatement = statement`，并把 `ParseException` / `TokenMgrError` 统一包装为 `OCommandSQLParsingException`。`OrientSql` 是生成的解析器，公开 `parse` 与 `parseScript`，产生式覆盖 `SelectStatement`、`MatchStatement`、`WhereClause` 等。

**架构推论：** 文本到语法树的缓存键选择最简单也最脆弱——多一个空格就是另一个键；OrientDB 选择不做规范化，把成本留在客户端。

**架构推论：** 解析在锁外、Map 操作在锁内，冷启动重复解析被有意容忍，换取热路径上更短的临界区。

**架构推论：** 语法树与执行计划分两层缓存，让「文本不变」与「schema 不变」成为两个独立的失效维度。

**而有一处主核明显更强：** 主核 `engine/db/` 的 query 层把解析结果纳入可观测的 catalog/准备语句管理，缓存命中与失效有明确边界；OrientDB 的语句 LRU 没有命中率指标外露，`originalStatement` 也只是字符串回写，缺少机构化的 prepared statement 生命周期管理。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/main/java/com/orientechnologies/orient/core/sql/parser/OStatementCache.java` | `OStatementCache` | 语句 LRU 缓存与解析入口 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/parser/OStatementCache.java` | `LinkedHashMap` / `removeEldestEntry` | 有界 LRU 淘汰 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/parser/OStatementCache.java` | `getStatement` / `parse` | 命中刷新与未命中解析 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/parser/OStatementCache.java` | `mapSize` / `originalStatement` | 容量开关与原文回写 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/parser/OrientSql.java` | `OrientSql` | JavaCC 生成的解析器 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/parser/OrientSql.java` | `SelectStatement` / `MatchStatement` / `WhereClause` | SELECT/MATCH/WHERE 产生式 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/parser/OrientSql.java` | `parse` / `parseScript` / `OStatement` | 单语句与脚本解析入口 |

## 参考

- [OrientDB 源码仓库](https://github.com/orientechnologies/orientdb)
- [OrientDB SQL 语法文档](https://orientdb.com/docs/3.2/sql/SQL-Syntax)
- [JavaCC 官方文档](https://javacc.github.io/javacc/)
- [PostgreSQL EXECUTE 准备语句文档](https://www.postgresql.org/docs/current/sql-execute.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 query 层（解析、catalog、执行器分层），本机制给出四条 agent 工程启示。

**其一，解析与执行要分成两段缓存。** 语句缓存以文本为键缓存语法树，执行计划缓存以语义为键缓存计划；agent 系统同理应把「提示词模板解析」与「工具调用计划」分开缓存，避免模板微调就作废全部计划。

**其二，原文必须回写到语法树。** `originalStatement` 让错误消息与计划缓存都能追溯到输入；agent 的结构化输出也应保留原始 prompt，便于审计与回放。

**其三，临界区只包结构操作。** 解析在锁外、Map 操作在锁内，冷启动重复解析被容忍；agent 的共享状态更新同样应把慢 I/O 移出锁。

**其四，异常要收敛成一种上层类型。** `ParseException` 与 `TokenMgrError` 统一转成 `OCommandSQLParsingException`；agent 的工具调用失败也应归一为单一错误类型。

**而有一处主核明显更强：** 主核的 catalog 能查询准备语句与执行状态，OrientDB 的语句 LRU 只有容量淘汰、没有可观测的命中/失效视图——「系统当前缓存了什么、为何失效」在 agent 系统里同样必须可回答。
