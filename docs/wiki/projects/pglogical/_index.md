---
project: pglogical
page_type: overview
display_name: pglogical
repo: https://github.com/2ndQuadrant/pglogical
license: NOASSERTION
language: C
stars: 1244
stars_as_of: 2026-11-29
refs:
  - path: pglogical.c
    symbols: [_PG_init]
  - path: pglogical_node.c
    symbols: [create_node]
  - path: pglogical_functions.c
    symbols: [pglogical_create_node]
  - path: pglogical_repset.c
    symbols: [create_replication_set]
---

# pglogical

## 一句话职责

pglogical 的机制参考页：覆盖它在 6 个机制分组里的 28 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（28 篇 / 6 组）

### A 节点、接口与订阅

- [节点与接口目录的建模](a01-topic01.md)
- [本地节点与三个默认复制集](a02-topic02.md)
- [订阅创建与复制集重叠检查](a03-topic03.md)
- [订阅变更：启停、接口、延迟与转发源](a04-topic04.md)
- [槽名生成与缩短哈希](a05-topic05.md)

### B 复制集、列裁剪与行过滤

- [复制集的 DML 开关矩阵](a06-d-m-l.md)
- [表级复制信息缓存与失效](a07-topic07.md)
- [复制集加表/加序列与依赖登记](a08-topic08.md)
- [行过滤表达式的解析与源端执行](a09-topic09.md)
- [队列表：DDL/SQL 与 TRUNCATE 的消息化](a10-d-d-l-s-q-l.md)

### C 输出插件与协议

- [逻辑解码回调装配与启动初始化](a11-topic11.md)
- [启动参数解析与二进制兼容](a12-topic12.md)
- [启动消息的单次协商](a13-topic13.md)
- [原生协议消息族与二进制 datum](a14-datum.md)
- [关系元数据缓存与失效](a15-topic15.md)

### D worker、事务与反馈

- [worker 共享内存槽与 generation](a16-worker-generation.md)
- [manager 守护与 apply worker 拉起](a17-manager-apply.md)
- [apply 消息分派与事务边界](a18-apply.md)
- [multi-insert 批量优化](a19-multi-insert.md)
- [LSN→flush 反馈与受控停止](a20-l-s-n-flush.md)

### E 快照、初始同步与表同步

- [一致性快照与复制槽快照](a21-topic21.md)
- [订阅初始化状态机](a22-topic22.md)
- [结构 dump/restore 与 COPY 数据](a23-dump-restore.md)
- [单表同步与 catchup 交接](a24-catchup.md)

### F 冲突、序列与观测

- [副本标识索引与冲突检测](a25-topic25.md)
- [冲突裁决策略与时间戳](a26-topic26.md)
- [序列批量同步与缓存自适应](b01-topic27.md)
- [复制槽确认位点与订阅监控](b02-topic28.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/2ndQuadrant/pglogical`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pglogical 源码仓库](https://github.com/2ndQuadrant/pglogical)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pglogical 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
