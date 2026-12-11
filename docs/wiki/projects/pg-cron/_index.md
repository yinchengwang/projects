---
project: pg_cron
page_type: overview
display_name: pg_cron
repo: https://github.com/citusdata/pg_cron
license: PostgreSQL
language: C
stars: 3928
stars_as_of: 2026-11-29
refs:
  - path: src/pg_cron.c
    symbols: [_PG_init]
  - path: src/job_metadata.c
    symbols: [cron_alter_job]
  - path: src/entry.c
    symbols: [free_entry]
  - path: src/misc.c
    symbols: [get_char]
---

# pg_cron

## 一句话职责

pg_cron 的机制参考页：覆盖它在 6 个机制分组里的 28 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（28 篇 / 6 组）

### A 扩展加载与调度主循环

- [_PG_init 与 shared_preload_libraries 强制加载](a01-p-g-init-shared-preload-libraries.md)
- [cron.* GUC 参数族与生效级别](a02-cron-g-u-c.md)
- [launcher 初始化与 MaxRunningTasks 的多重夹逼](a03-launcher-max-running-tasks.md)
- [主循环四阶段与 CronLoopContext 每轮重置](a04-cron-loop-context.md)
- [信号与 postmaster 死亡的处理](a05-postmaster.md)

### B cron 表达式与秒级间隔

- [Vixie cron 五字段与 bitstr_t 位图布局](a06-vixie-cron.md)
- [@special 展开与 WHEN_REBOOT / DOM_LAST 标记](a07-special-w-h-e-n--r-e-b-o-o-t.md)
- [get_range / get_number 的范围、步长与命名枚举](a08-get-range-get-number.md)
- [$ 月末、DOM/DOW 双字段与 cron.match_dom_and_dow](a09-d-o-m-d-o-w.md)
- [秒级 interval：TryParseInterval 与补跑策略](a10-interval-try-parse-interval.md)

### C 元数据表、缓存与 SQL 接口

- [cron.job 表结构与 RLS 行级可见性](a11-cron-job.md)
- [cron_schedule 家族与 SPI 插入、安全上下文切换](a12-cron-schedule-s-p-i.md)
- [jobname 唯一约束与 on conflict upsert](a13-jobname-conflict.md)
- [job_run_details 审计表与 runid 序列](a14-job-run-details-runid.md)
- [元数据缓存失效链：trigger→relcache→RefreshTaskHash](a15-trigger-relcache.md)
- [cron_alter_job / unschedule 权限校验与升级兼容](a16-cron-alter-job-unschedule.md)

### D 时钟、待跑队列与唤醒

- [ClockProgress 五态与时钟跳变分类](a17-clock-progress.md)
- [StartPendingRuns 的虚拟分钟推进与 wildcard/fixed-time 分流](a18-start-pending-runs-wildcard.md)
- [@reboot 与 pendingRunCount 排队语义](a19-reboot-pending-run-count.md)
- [poll 超时、下一分钟对齐与 interval 到期唤醒](a20-poll-interval.md)

### E 任务状态机与执行路径

- [CronTask 与任务哈希的生命周期](a21-cron-task.md)
- [libpq 路径的 CronTaskState 十态机](a22-libpq-cron-task-state.md)
- [bgworker 路径：DSM / shm_toc / shm_mq 传参与回传](a23-bgworker-d-s-m.md)
- [ExecuteSqlString 的 parse/plan/portal 执行](a24-execute-sql-string-parse.md)
- [取消、启动超时与 RunningTaskCount 回收](a25-running-task-count.md)

### F 反馈、失败恢复与观测

- [GetTaskFeedback 的结果分类与回写](a26-get-task-feedback.md)
- [双路径反馈：notice、warning 与消息类型分派](b01-notice-warning.md)
- [重启恢复与日志分级](b02-topic28.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/citusdata/pg_cron`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pg_cron 源码仓库](https://github.com/citusdata/pg_cron)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pg_cron 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
