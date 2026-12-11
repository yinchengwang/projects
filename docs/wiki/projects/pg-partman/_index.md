---
project: pg_partman
page_type: overview
display_name: pg_partman
repo: https://github.com/pgpartman/pg_partman
license: NOASSERTION
language: PLpgSQL
stars: 2857
stars_as_of: 2026-11-29
refs:
  - path: src/pg_partman_bgw.c
    symbols: [_PG_init]
  - path: sql/functions/create_partition.sql
    symbols: [array_length]
  - path: sql/functions/run_maintenance.sql
    symbols: [pg_is_in_recovery]
  - path: sql/functions/partition_data_time.sql
    symbols: [pg_get_expr]
---

# pg_partman

## 一句话职责

pg_partman 的机制参考页：覆盖它在 6 个机制分组里的 28 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（28 篇 / 6 组）

### A 配置表与类型准入

- [part_config 与 part_config_sub 的配置字段布局](a01-part-config-part-config-sub.md)
- [check_control_type 的四类控制列判定](a02-check-control-type.md)
- [check_name_length 的 63 字节截断与后缀保护](a03-check-name-length.md)
- [epoch 四档与时间、文本、UUID 编码器](a04-epoch-u-u-i-d.md)
- [maintenance_order 与自动维护开关](a05-maintenance-order.md)

### B 分区创建与时间/ID 边界

- [分区集创建：从 create_partition 到首轮子分区与默认分区](a06-create-partition.md)
- [时间分区后缀与边界：datetime_string/base_timestamp/epoch 编码器链](a07-datetime-string-base-timestamp.md)
- [ID 分区起点与 offset_id 的对齐计算](a08-offset-id.md)
- [默认分区的创建与忽略默认数据开关](a09-topic09.md)
- [模板表与父表属性继承到新子表](a10-topic10.md)
- [建集准入校验与版本兼容检查](a11-topic11.md)

### C 维护循环与后台调度

- [run_maintenance 的分区集扫描与 premake 补建](a12-run-maintenance-premake.md)
- [后台工作进程：GUC、常驻 master、动态 BGW 与 SPI 调用 run_maintenance_proc](a13-g-u-c-master.md)
- [咨询锁与副本只读保护](a14-topic14.md)
- [维护异常隔离与 maintenance_last_run 重置](a15-maintenance-last-run.md)
- [run_maintenance_proc 的逐集提交与 pg_sleep 间隔](a16-run-maintenance-proc-pg-sleep.md)

### D 保留回收与约束排除

- [保留策略：drop_partition_time/id 的 detach、keep 与 move 分支](a17-drop-partition-time-detach.md)
- [约束排除：apply_constraints 的 min/max 与 optimize_constraint 回退](a18-apply-constraints-min.md)
- [check_default 监控默认分区数据堆积](a19-check-default.md)
- [分区差距补齐 partition_gap_fill](a20-partition-gap-fill.md)
- [取消约束与重建约束过程](a21-topic21.md)

### E 数据回填与撤销

- [partition_data_async 的临时表与 in_progress 标记恢复](a22-partition-data-async-in-progress.md)
- [partition_data_time/id 的批量回填与锁等待](a23-partition-data-time.md)
- [undo_partition 的数据回搬与配置清理](a24-undo-partition.md)
- [partition_data_proc 的非原子循环](a25-partition-data-proc.md)

### F 子分区、编码与外围工具

- [子分区：create_sub_partition 的破坏性重建与 part_config_sub](a26-create-sub-partition-part-config-sub.md)
- [uuid7 时间编解码与不可变性](b01-uuid7.md)
- [外围辅助脚本：唯一性检查、归档与冻结清理](b02-topic28.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/pgpartman/pg_partman`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pg_partman 源码仓库](https://github.com/pgpartman/pg_partman)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pg_partman 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
