---
project: sysbench
page_type: overview
display_name: sysbench
repo: https://github.com/akopytov/sysbench
license: GPL-2.0
language: C
stars: 6818
stars_as_of: 2026-11-29
refs:
  - path: src/sysbench.c
    symbols: [sb_report_intermediate]
  - path: src/sysbench.h
    symbols: [sb_more_events]
  - path: src/db_driver.c
    symbols: [db_register]
  - path: src/db_driver.h
    symbols: [db_register]
---

# sysbench

## 一句话职责

sysbench 的机制参考页：覆盖它在 6 个机制分组里的 30 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（30 篇 / 6 组）

### A 驱动骨架与命令调度

- [测试注册表与 sb_test 操作槽](a01-sb-test.md)
- [两阶段命令行解析：先全局后测试专属](a02-topic02.md)
- [prepare / run / cleanup / help 命令分派](a03-prepare-run.md)
- [Lua 脚本加载成 sb_test_t](a04-lua-sb-test-t.md)
- [内置测试与 Lua 测试的统一 ops 接口](a05-lua-ops.md)

### B 线程、屏障与事件循环

- [工作线程创建、初始化超时与 TLS id](a06-t-l-s.md)
- [带 callback 的 sb_barrier：所有线程踩同一条起跑线](a07-callback-sb-barrier.md)
- [默认事件循环与 sb_more_events 终止判定](a08-sb-more-events.md)
- [报表线程、检查点线程与事件生成线程的生命周期](a09-topic09.md)
- [无 pthread_cancel 的平台上的信号取消](a10-pthread-cancel.md)

### C 限流、队列与等待时间

- [tx_rate 模式：指数间隔与环形队列的配对](a11-tx-rate.md)
- [SPMC 环形队列与队列满保护](a12-s-p-m-c.md)
- [排队时间并入事件延迟：queue_time 的计算链](a13-queue-time.md)
- [warmup 期统计关闭与事件上限暂停](a14-warmup.md)

### D 定时器、计数器与直方图

- [每线程定时器与缓存行对齐](a15-topic15.md)
- [sb_timer 的 checkpoint 原子交接与跨线程合并](a16-sb-timer-checkpoint.md)
- [计数器族与单线程汇总](a17-topic17.md)
- [对数分桶的延迟直方图：为长尾留刻度](a18-topic18.md)
- [百分位的三种口径：intermediate / cumulative / checkpoint](a19-intermediate-cumulative.md)

### E SQL 驱动与 oltp 负载

- [驱动注册表与能力描述](a20-topic20.md)
- [连接状态机与重连](a21-topic21.md)
- [预处理语句与参数绑定](a22-topic22.md)
- [批量插入缓冲的攒批、落盘阈值与提交节奏](a23-topic23.md)
- [oltp_common 的表结构与语句模板](a24-oltp-common.md)
- [一次 oltp 事务的事件组成](a25-oltp.md)
- [可忽略错误触发的 RESTART_EVENT 与事件重放](a26-r-e-s-t-a-r-t--e-v-e-n-t.md)

### F 随机数与报告

- [xoroshiro128+ 与每线程种子](b01-xoroshiro128.md)
- [四种分布与 default 分发](b02-default.md)
- [无重复序列生成器](b03-topic29.md)
- [中间报表、checkpoint 与线程公平性](b04-checkpoint.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/akopytov/sysbench`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [sysbench 源码仓库](https://github.com/akopytov/sysbench)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。sysbench 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
