---
project: pgaudit
page_type: overview
display_name: pgaudit
repo: https://github.com/pgaudit/pgaudit
license: NOASSERTION
language: C
stars: 1734
stars_as_of: 2026-11-29
refs:
  - path: pgaudit.c
    symbols: [AuditEventStackItem]
  - path: sql/pgaudit.sql
    symbols: [count]
  - path: README.md
    symbols: [select]
---

# pgaudit

## 一句话职责

pgaudit 的机制参考页：覆盖它在 6 个机制分组里的 32 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（32 篇 / 6 组）

### A 模块装载与配置

- [shared_preload_libraries 装载门禁](a01-shared-preload-libraries.md)
- [pgaudit.log 的 token 解析与位图编译](a02-pgaudit-log.md)
- [pgaudit.log_level 的校验与 assign](a03-pgaudit-log-level.md)
- [pgaudit.role 与对象审计开关](a04-pgaudit-role.md)
- [GUC 变量的超用户权限约束](a05-g-u-c.md)

### B 审计事件与栈

- [审计事件栈的压栈、弹栈与错误清理](a06-topic06.md)
- [AuditEvent 的字段与生命周期](a07-audit-event.md)
- [审计日志的 CSV 字段拼装与输出](a08-c-s-v.md)
- [statementId 与 substatementId 编号](a09-statement-id-substatement-id.md)
- [internalStatement 自查询抑制](a10-internal-statement.md)
- [creating_extension 期间的语句抑制](a11-creating-extension.md)

### C 分类决策与会话审计

- [审计事件分类与 class 位图决策](a12-class.md)
- [ROLE 类与 password 脱敏](a13-r-o-l-e-password.md)
- [system catalog 噪音过滤与会话审计](a14-system-catalog.md)
- [SET 语句的 MISC_SET 细分](a15-s-e-t-m-i-s-c--s-e-t.md)
- [函数与 DO 块审计](a16-topic16.md)

### D read/DML 与对象审计

- [read/DML 按 RTE 的对象级审计](a17-read-d-m-l.md)
- [audit role 与 ACL 权限匹配](a18-audit-role.md)
- [COPY 的 READ/WRITE 双路径](a19-c-o-p-y-r-e-a-d.md)
- [CREATE TABLE AS 的双事件记录](a20-c-r-e-a-t-e-t-a-b-l-e.md)
- [log_relation 逐关系展开](a21-log-relation.md)

### E 钩子链与特殊语句

- [ExecutorStart/CheckPerms/End 三钩子接力](a22-executor-start-check-perms.md)
- [ProcessUtility：前后两段与特殊语句](a23-process-utility.md)
- [object_access 钩子与函数调用](a24-object-access.md)
- [事件触发器与扩展安装顺序](a25-topic25.md)
- [错误处理与 aborted 事务](a26-aborted.md)

### F 字段、边界与运维

- [完全限定对象名的生成](b01-topic27.md)
- [rows 字段的延迟采集](b02-rows.md)
- [parameter 日志与长度上限](b03-parameter.md)
- [log_statement 与 log_statement_once 的取舍](b04-log-statement-log-statement-once.md)
- [审计日志的边界与常见误解](b05-topic31.md)
- [审计日志与标准日志的协作](b06-topic32.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/pgaudit/pgaudit`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pgaudit 源码仓库](https://github.com/pgaudit/pgaudit)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pgaudit 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
