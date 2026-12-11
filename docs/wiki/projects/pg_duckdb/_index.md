---
project: pg_duckdb
page_type: overview
display_name: pg_duckdb
repo: https://github.com/duckdb/pg_duckdb
license: MIT
language: C++
stars: 3320
stars_as_of: 2026-11-29
refs:
  - path: src/pgduckdb.cpp
    symbols: [_PG_init]
  - path: src/pgduckdb_node.cpp
    symbols: [CancelInterruptsHoldoffGuard]
  - path: src/utility/main_thread_dispatcher.cpp
    symbols: [PendingWork]
  - path: src/pgduckdb_types.cpp
    symbols: [NumericAsDouble]
---

# pg_duckdb

## 一句话职责

pg_duckdb 的机制参考页：覆盖它在 8 个机制分组里的 31 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（31 篇 / 8 组）

### A 嵌入初始化与扩展注册

- [shared_preload_libraries 加载与 _PG_init 钩子六处注册](a01-shared-preload-libraries-p-g-init.md)
- [DuckDBManager 实例初始化与中途失败回滚](a02-duck-d-b-manager.md)
- [duckdb schema 元数据缓存与 duckdb_only_functions](a03-duckdb-schema.md)
- [duckdb.postgres_role 权限闸门](a04-duckdb-postgres-role.md)

### B 查询决策与计划桥接

- [planner_hook 的下推决策树](a05-planner-hook.md)
- [DuckdbPrepare 与 INSERT 源 SELECT 的公用表表达式下移](a06-duckdb-prepare-i-n-s-e-r-t.md)
- [CreatePlan 与 CustomScan 节点构造](a07-create-plan-custom-scan.md)
- [INSERT 写入 Postgres 表时的 ModifyTable 缝合](a08-i-n-s-e-r-t-postgres.md)

### C 执行器桥接

- [DuckdbScanState 生命周期与资源释放](a09-duckdb-scan-state.md)
- [流式执行与分块拉取](a10-topic10.md)
- [取消与中断的静默窗口](a11-topic11.md)

### D 主线程调度器

- [PendingWork 队列与 ProcessPending](a12-pending-work-process-pending.md)
- [Scope 作用域、事务代与清理回调](a13-scope.md)
- [PostgresFunctionGuard 与全局进程锁的主线程闸门](a14-postgres-function-guard.md)

### E Postgres 表扫描

- [表函数注册与投影、谓词下推开关](a15-topic15.md)
- [谓词反译成 Postgres SQL 表达式](a16-postgres-s-q-l.md)
- [PostgresTableReader 与并行工作进程初始化](a17-postgres-table-reader.md)
- [扫描终止与失败清理状态机](a18-topic18.md)

### F 类型映射与转换

- [PG 列类型到 DuckDB 逻辑类型的映射](a19-duck-d-b.md)
- [DuckDB 值到 PG 值的转换与数值拆解](a20-duck-d-b-2.md)
- [时间戳、日期边界与符号翻转](a21-topic21.md)
- [TOAST 与线程安全解压](a22-t-o-a-s-t.md)

### G DDL 与事务边界

- [ProcessUtility hook 与 DDLType 状态机](a23-process-utility-hook.md)
- [建表插入与物化视图的类型固化](a24-topic24.md)
- [事务回调与混合写禁令](a25-topic25.md)
- [DuckDB 临时表与提交时清行语义](a26-duck-d-b-3.md)

### H 外部数据、扩展与配置

- [COPY 语句转发到分析引擎](b01-c-o-p-y.md)
- [扩展安装、自动加载与版本跟踪](b02-topic28.md)
- [远端数据库连接串与会话提示](b03-topic29.md)
- [凭据脱敏与日志、查询标识清零](b04-topic30.md)
- [双轨参数与初始化后不可变约束](b05-topic31.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/duckdb/pg_duckdb`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pg_duckdb 源码仓库](https://github.com/duckdb/pg_duckdb)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pg_duckdb 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
