---
project: leveldb
page_type: overview
display_name: LevelDB
repo: https://github.com/google/leveldb
license: BSD-3-Clause
language: C++
stars: 38000
stars_as_of: 2026-12-30
schema_version: 1
refs:
  - path: db/memtable.cc
    symbols: [MemTable, KeyComparator, MemTableIterator]
  - path: db/skiplist.h
    symbols: [SkipList, Node, kMaxHeight]
---

## 一句话职责

LevelDB 是 Google 的嵌入式键值存储引擎（C++），数据先写入内存表，再刷成按层组织的 SST 文件。

## 机制是什么

本库的机制页从**内存表（MemTable）与跳表**开始：追加写入被打包成带长度前缀的记录，插进一张高度随机的跳表；查找只做一次 Seek，用 tag 的低 8 位区分值记录与墓碑。

## 怎么实现的

- [a01 写路径：WAL 先行](a01-wal-first-put.md)：一次写入先落日志再进内存表的顺序。
- [f01 MemTable 与 SkipList](f01-memtable-skiplist.md)：记录格式、跳表查找、Add/Get 的数据变化。

## 关键取舍

- **写小页**：每次只讲清一个机制单元。
- **可执行的门禁**：字数、结构、引用、图与清单都由脚本逐条校验。

## 源码落点

- `db/memtable.cc`、`db/skiplist.h`、`db/dbformat.h`。

## 参考

- [LevelDB 源码仓库](https://github.com/google/leveldb)
- [LevelDB 文档入口](https://github.com/google/leveldb/blob/main/doc/index.md)

## 与主核 / AI 的关系

内存表这一层决定了 LSM 的写路径形态：追加写、有序组织、墓碑表达删除，主核若照此设计可以统一「点查要快」与「刷盘要顺序」。
