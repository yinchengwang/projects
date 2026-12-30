---
project: pebble
page_type: overview
display_name: Pebble
repo: https://github.com/cockroachdb/pebble
license: BSD-3-Clause
language: Go
stars: 5100
stars_as_of: 2026-12-30
schema_version: 1
refs:
  - path: read_compaction_queue.go
    symbols: [readCompactionQueue, readCompactionMaxQueueSize]
---

## 一句话职责

Pebble 是 CockroachDB 的 LSM 树存储引擎（Go 实现），把 WAL、memtable、多层 SSTable 与各种压缩策略组合成一个可崩溃恢复的键值存储。

- [**f02 ApproximateMidKey**](f02-approximate-mid-key.md) —— “只用元数据与索引块估计区间中点”的实现

## 机制是什么

本库的机制页从**读压缩队列**开始：迭代器读得多了会记下待压缩的键区间，最多保留最近五条，数据库后台在有条件时取出来排一次压缩。该队列是一张长度固定的小区间表，不按排序而按插入顺序维护。

## 怎么实现的

每篇机制页都按同一张清单拆解：先讲清问题场景，再讲数据结构、实现细节、一次操作里的数据变化、关键取舍与边界。本页是总览，真正的逐行机制见各页。

## 关键取舍

- **写小页**：每次只讲清一个机制单元，不把几个主题塞进一张图。
- **可执行的门禁**：字数、结构、引用、图与清单都由脚本逐条校验。

## 源码落点

- [读压缩队列](/D:/opensource-repos/key-value/pebble/read_compaction_queue.go#L8-L94)

## 参考

- [Pebble 源码仓库](https://github.com/cockroachdb/pebble)
- [Pebble 文档入口](https://github.com/cockroachdb/pebble/blob/master/docs/index.md)

## 与主核 / AI 的关系

Pebble 的读压缩与分层压缩是主核 LSM 设计的直接参照：何时压缩、压缩哪些区间、由谁触发，都可以在这组页面里找到答案。
