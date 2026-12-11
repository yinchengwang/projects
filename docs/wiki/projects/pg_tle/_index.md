---
project: pg_tle
page_type: overview
display_name: pg_tle
repo: https://github.com/aws/pg_tle
license: Apache-2.0
language: C
stars: 414
stars_as_of: 2026-11-29
refs:
  - path: src/tleextension.c
    symbols: [ExtensionVersionInfo]
  - path: src/datatype.c
    symbols: [pg_tle_create_shell_type]
  - path: src/clientauth.c
    symbols: [clientauth_init]
  - path: src/passcheck.c
    symbols: [passcheck_init]
---

# pg_tle

## 一句话职责

pg_tle 的机制参考页：覆盖它在 6 个机制分组里的 31 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（31 篇 / 6 组）

### A 入口、分流与保留区

- [shared_preload_libraries 装载与钩子安装](a01-shared-preload-libraries.md)
- [ProcessUtility 钩子接管 CREATE/ALTER EXTENSION](a02-process-utility-c-r-e-a-t-e.md)
- [PG_TLE_MAGIC 与双旗标状态机](a03-p-g--t-l-e--m-a-g-i-c.md)
- [pgtle schema 保留区与函数保护](a04-pgtle-schema.md)

### B TLE 制品与注入防护

- [control 函数与 version 函数命名契约](a05-control-version.md)
- [控制串解析：数据库函数与文件双通道](a06-topic06.md)
- [双层美元引号防注入](a07-topic07.md)
- [生成函数名长度与 requires 上限](a08-requires.md)

### C 版本图与升级路径

- [版本图从函数名抽边](a09-topic09.md)
- [Dijkstra 最短路径与平局规则](a10-dijkstra.md)
- [install path 从可安装版本起步](a11-install-path.md)
- [CREATE EXTENSION 的装配流程](a12-c-r-e-a-t-e-e-x-t-e-n-s-i-o-n.md)
- [ALTER EXTENSION UPDATE 逐版本推进](a13-a-l-t-e-r-e-x-t-e-n-s-i-o-n.md)
- [安装/卸载 API 族与软失败](a14-a-p-i.md)

### D 脚本执行、隔离与目录维护

- [execute_sql_string 逐语句推进](a15-execute-sql-string.md)
- [脚本变量替换与引号字符检查](a16-topic16.md)
- [搜索路径与消息级别暂存](a17-topic17.md)
- [trusted 判定与超级用户分支](a18-trusted.md)
- [制品依赖与 pg_dump 顺序](a19-pg-dump.md)
- [SET SCHEMA 与成员维护](a20-s-e-t-s-c-h-e-m-a.md)

### E 可信语言与类型系统

- [shell/base 类型三段式创建](a21-shell-base.md)
- [I/O 函数契约校验](a22-topic22.md)
- [C 版本桥接函数与 prosrc 标记](a23-prosrc.md)
- [运算符函数与 bytea 签名](a24-bytea.md)
- [类型对齐、存储与尺寸上限](a25-topic25.md)

### F 全局钩子与特性注册

- [feature_info 注册与 sql_drop 联动](a26-feature-info-sql-drop.md)
- [passcheck 钩子与直连模式](b01-passcheck.md)
- [passcheck 动态后台进程与共享内存](b02-passcheck-2.md)
- [clientauth 钩子与 256 槽队列](b03-clientauth.md)
- [clientauth worker 与确认协议](b04-clientauth-worker.md)
- [feature_proc 与 GUC 名单解析](b05-feature-proc-g-u-c.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/aws/pg_tle`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pg_tle 源码仓库](https://github.com/aws/pg_tle)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pg_tle 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
