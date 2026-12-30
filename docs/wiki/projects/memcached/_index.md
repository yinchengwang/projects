---
project: memcached
page_type: overview
display_name: Memcached
repo: https://github.com/memcached/memcached
license: BSD-3-Clause
language: C
stars: 13000
stars_as_of: 2026-12-30
schema_version: 1
refs:
  - path: items.c
    symbols: [do_item_alloc, do_item_get]
---

## 一句话职责

Memcached 是纯内存键值缓存（C），数据放在 `item` 结构里，按 slab class 分级分配，按 LRU 段（HOT/WARM/COLD/TEMP）搬运与淘汰。

## 机制是什么

本库的机制页从 **item 头与 LRU 四段**开始：`struct _stritem` 固定头后面按标志位拼出 CAS、键、flags 与值；`slabs_clsid` 低 6 位是 slab class、高 2 位是 LRU 段；命中时靠 `ITEM_FETCHED` / `ITEM_ACTIVE` 两个位决定要不要从 COLD 搬进 WARM。

## 怎么实现的

- [f02 文本协议的分派](f02-text-protocol-dispatch.md)：一行命令从读缓冲到处理函数的路径，按命令字长度分档与 text_cmd_entries[] 第二张表。
- [f01 item 头与 LRU 四段](f01-item-header-and-lru.md)：字段布局、`ITEM_key`/`ITEM_data`/`ITEM_ntotal` 宏、`do_item_alloc` 的分配与 `do_item_get` 的命中搬运。

## 关键取舍

- **写小页**：每次只讲清一个机制单元。
- **可执行的门禁**：字数、结构、引用、图与清单都由脚本逐条校验。

## 源码落点

- `items.c`、`memcached.h`、`items.h`。

## 参考

- [Memcached 源码仓库](https://github.com/memcached/memcached)
- [Memcached 协议文档](https://github.com/memcached/memcached/blob/master/doc/protocol.txt)

## 与主核 / AI 的关系

缓存层的结构设计可以借鉴这里：锁边界写进结构体注释、分类码（class 与段）编进同一个字节、活跃度用两个独立位表达而不是计数器。
