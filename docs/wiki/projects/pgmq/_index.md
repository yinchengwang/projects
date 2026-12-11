---
project: pgmq
page_type: overview
display_name: pgmq
repo: https://github.com/tembo-io/pgmq
license: PostgreSQL
language: PLpgSQL
stars: 5420
stars_as_of: 2026-11-29
refs:
  - path: pgmq-rs/src/queue/mod.rs
    symbols: [create]
  - path: pgmq-rs/src/pg_ext/mod.rs
    symbols: [as_ref]
  - path: pgmq-rs/src/queue/diesel/query.rs
    symbols: [create_query]
  - path: pgmq-rs/src/queue/macros.rs
    symbols: [create]
---

# pgmq

## 一句话职责

pgmq 的机制参考页：覆盖它在 8 个机制分组里的 32 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（32 篇 / 8 组）

### A 队列表与元数据模型

- [队列表与归档表的字段布局](a01-topic01.md)
- [message_record 与 JSONB 消息信封](a02-message-record-j-s-o-n-b.md)
- [队列名校验与 format_table_name 的注入防线](a03-format-table-name.md)

### B 建队、销毁与索引维护

- [create 系列：建表、索引与元数据的幂等落点](a04-create.md)
- [create_unlogged 的 WAL 取舍](a05-create-unlogged-w-a-l.md)
- [drop_queue 与 purge_queue 的清理路径](a06-drop-queue-purge-queue.md)
- [FIFO 索引的 GIN 加速与批量补建](a07-f-i-f-o-g-i-n.md)

### C 入队与批量写入

- [send 的多重载与延迟投递](a08-send.md)
- [send_batch 的参数校验与 unnest 插入](a09-send-batch-unnest.md)
- [消息 id 序列与递增顺序](a10-topic10.md)

### D 出队、租约与可见性

- [read 的 SKIP LOCKED 租约与并发读取](a11-read-s-k-i-p.md)
- [条件读取与 message @> 过滤](a12-message.md)
- [read_with_poll 的轮询循环](a13-read-with-poll.md)
- [pop：读即删的一次性消费](a14-pop.md)
- [set_vt 与 ack 的语义](a15-set-vt-ack.md)

### E FIFO 分组与并行读取

- [read_grouped：分组内 FIFO 的排序与加锁](a16-read-grouped-f-i-f-o.md)
- [read_grouped_head：多组并行取头](a17-read-grouped-head.md)
- [read_grouped_rr：分层轮询的组优先级](a18-read-grouped-rr.md)
- [create_fifo_index 与 headers GIN 索引](a19-create-fifo-index-headers.md)

### F 分区、归档与保留策略

- [分区队列的 pg_partman 接入与 search_path 恢复](a20-pg-partman-search-path.md)
- [partition_col 的选取与 archived_at 映射](a21-partition-col-archived-at.md)
- [归档表改造为分区表的 rename/LIKE 路径](a22-rename-l-i-k-e.md)
- [archive 与 delete 的返回语义](a23-archive-delete.md)
- [metrics 与 default_partition_length 告警](a24-metrics-default-partition-length.md)

### G 通知、主题路由与可观测

- [插入通知的触发器与节流状态](a25-topic25.md)
- [send_topic 与路由键到编译正则的匹配](a26-send-topic.md)
- [bind_topic 与 list_topic_bindings 的管理面](b01-bind-topic-list-topic-bindings.md)
- [list_queues 与 pg_monitor 的列级授权](b02-list-queues-pg-monitor.md)

### H Rust 客户端与安装迁移

- [Rust Queue trait 与 impl_queue 宏的抽象](b03-rust-queue.md)
- [Duration<U> 单位换算与参数类型收敛](b04-duration.md)
- [安装的 advisory lock 与 __pgmq_migrations 状态机](b05-advisory-lock.md)
- [QueueName 与版本号的静态校验](b06-queue-name.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/tembo-io/pgmq`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pgmq 源码仓库](https://github.com/tembo-io/pgmq)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pgmq 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
