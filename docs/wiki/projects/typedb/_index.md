---
project: typedb
page_type: overview
display_name: TypeDB
repo: https://github.com/typedb/typedb
license: MPL-2.0
language: Rust
stars: 4533
stars_as_of: 2026-11-29
refs:
  - path: query/query_manager.rs
    symbols: [QueryManager]
  - path: compiler/annotation/inference/type_seeder.rs
    symbols: [TypeInferenceGraph]
  - path: executor/pipeline/pipeline.rs
    symbols: [Pipeline]
  - path: durability/wal.rs
    symbols: [WAL]
---

# TypeDB

## 一句话职责

TypeDB 是以 TypeQL 为查询语言、以类型与角色约束为核心的类型化图数据库，本页作为 10 篇机制页的总览与导航。

## 机制是什么

本次盘点基于 `.cache/repos/typedb` 的 codeload tarball（841 文件，Rust 源文件约 591 个、约 23 万行），Cargo workspace 含 18 个业务 crate。源码里没有经典的规则/推理引擎：全仓 `reasoning` 仅出现在一条注释，`reduction` 指聚合 reduce。承担推导职责的是递归函数加表化求值，相关页面据实说明，不编造规则机制。

本项目按 **5 个机制领域、共 10 篇机制页** 组织，每篇对应一个可独立验证的机制单元。

## 怎么实现的

五个领域依次为：A 查询编译与类型 → B Schema 与中间表示 → C 查询优化与规划 → D 执行与函数 → E 事务与持久化。下表逐篇给出导航，具体边界、实现与取舍以各页正文为准。

## 关键取舍

**源码事实：** 仓库用多 crate workspace 分层，query/ir/compiler/executor/database/storage/durability 各自独立；查询路径按「解析→翻译→注解→变换→规划→执行」分段；持久化由 WAL + IsolationManager + RocksDB 批处理协作完成。

**架构推论：**

- 分层让每层的缓存键与失效条件可以独立设计，代价是跨层协议（统计序号、类型注解）必须显式维护。
- 递归函数与表化替代了独立规则引擎，表达力来自类型系统而非前向链推理。

**而有一处主核明显更强：** `engine/db/` 用 `catalog_read_lock`/`catalog_write_lock`、`wal_group_durable` 与显式 `xid` 建立可审计的元数据与持久化契约；TypeDB 更依赖快照抽象与隐式 guard。主核在「锁与事务号的可审计性」上更强。

## 源码落点

| 领域 | 页文件 | 标题 |
|---|---|---|
| A | [`a01-query-pipeline.md`](a01-query-pipeline.md) | 查询解析、翻译与缓存流水线 |
| A | [`a02-type-inference.md`](a02-type-inference.md) | 模式约束上的类型推断 |
| B | [`b01-schema-define.md`](b01-schema-define.md) | Schema 定义与能力约束写入 |
| B | [`b02-ir-constraint.md`](b02-ir-constraint.md) | IR 约束与合取模式结构 |
| C | [`c01-query-planner.md`](c01-query-planner.md) | 基于统计的束搜索执行计划 |
| C | [`c02-static-transformation.md`](c02-static-transformation.md) | 静态约束消元与关系索引插入 |
| D | [`d01-pipeline-execution.md`](d01-pipeline-execution.md) | 分阶段流水线执行器 |
| D | [`d02-recursive-tabling.md`](d02-recursive-tabling.md) | 递归函数与表化求值 |
| E | [`e01-transaction-snapshot.md`](e01-transaction-snapshot.md) | 事务句柄与可读写快照 |
| E | [`e02-wal-mvcc-recovery.md`](e02-wal-mvcc-recovery.md) | WAL 提交、MVCC 验证与恢复 |

## 参考

- [TypeDB 官方文档](https://typedb.com/docs/home)
- [TypeDB 官方仓库](https://github.com/typedb/typedb)

## 与主核 / AI 的关系

对 agent 工程的整体启示：把查询/任务处理拆成可缓存的分层管线；用显式模式区分不同语义场景；递归任务在规划期识别环并只标断点；持久化用序号与状态记录分离来定义崩溃语义。对照 `engine/db/` 的多模态内核，TypeDB 强在类型表达力与自动优化，弱在锁与事务号的可审计性；agent 应按需组合两者，而不是假定某一种机制天然更优。
