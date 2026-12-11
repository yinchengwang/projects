---
project: boltdb
page_type: overview
display_name: boltdb
repo: https://github.com/boltdb/bolt
license: MIT
language: Go
stars: 14626
stars_as_of: 2026-11-23
refs:
  - path: db.go
    symbols: [func]
  - path: tx.go
    symbols: [init]
  - path: node.go
    symbols: [root]
  - path: bucket.go
    symbols: [newBucket]
---

# boltdb

## 一句话职责

boltdb 的机制参考页：覆盖它在 6 个机制分组里的 28 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（28 篇 / 6 组）

### A 文件布局与页头

- [四页初始化与文件布局](a01-topic01.md)
- [page 头与四种标志位](a02-page.md)
- [leafPageElement：key 与 value 的定位](a03-leaf-page-element-key.md)
- [branchPageElement：子节点指针的定位](a04-branch-page-element.md)
- [meta 双 slot：validate 回退与 txid 奇偶写](a05-meta-slot.md)

### B B+ 树与节点

- [node 的内存形态与 inode](a06-node-inode.md)
- [B+ 树搜索：cursor 的栈式 search](a07-cursor-search.md)
- [节点分裂：FillPercent 与 splitIndex](a08-fill-percent-split-index.md)
- [节点 spill：先子后父、分裂与写回父节点](a09-spill.md)
- [节点 rebalance：25% 阈值、兄弟合并与根坍缩](a10-rebalance.md)

### C 事务与 COW

- [Begin 的锁顺序与快照](a11-begin.md)
- [Commit 五步顺序：rebalance、spill、freelist、write、writeMeta](a12-commit-rebalance.md)
- [Rollback 与 pending 回收](a13-rollback-pending.md)
- [长读事务与页回收延迟](a14-topic14.md)
- [脏页写回：write 与 writeMeta 的 fsync 顺序](a15-write-write-meta.md)

### D freelist 与空间管理

- [freelist 的 ids / pending / cache 三段状态](a16-freelist-ids.md)
- [freelist.allocate 的连续块查找](a17-freelist-allocate.md)
- [freelist.write 的 0xFFFF 溢出编码与崩溃恢复](a18-freelist-write.md)
- [allocate：freelist 优先、高水位推进与 mmap](a19-allocate-freelist.md)
- [页池与溢出页的分配](a20-topic20.md)

### E bucket 与游标

- [根 bucket 与嵌套 bucket](a21-bucket-bucket.md)
- [内联 bucket 与 maxInlineBucketSize 的判定](a22-bucket-max-inline-bucket-size.md)
- [Cursor 的 First/Last/Next/Prev](a23-cursor-first.md)
- [Cursor 的 Seek 与 nsearch 边界](a24-cursor-seek.md)
- [cursor 写路径：node() 具体化与失效语义](a25-cursor-node.md)

### F 批次提交与可靠性

- [Batch 合并提交与 trySolo 重试](a26-batch-try-solo.md)
- [Check 一致性检查](b01-check.md)
- [Options：NoSync、StrictMode、NoGrowSync 与只读](b02-options-no-sync.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/boltdb/bolt`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [boltdb 源码仓库](https://github.com/boltdb/bolt)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。boltdb 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
