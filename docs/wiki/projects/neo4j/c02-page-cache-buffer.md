---
project: neo4j
feature: page-cache-buffer
title: PageCache 与 PagedFile 缓冲池接口
page_type: feature
schema_version: 1
refs:
  - path: community/io/src/main/java/org/neo4j/io/pagecache/PageCache.java
    symbols: [PageCache, mapping, PagedFile]
  - path: community/io/src/main/java/org/neo4j/io/pagecache/PagedFile.java
    symbols: [PagedFile, io, PageCursor]
  - path: community/io/src/main/java/org/neo4j/io/pagecache/PageCursor.java
    symbols: [PageCursor, next, getInt, putInt]
---
## 一句话职责

提供「文件页 ↔ 内存帧」的映射与固定接口，让上层用可复用 PageCursor 安全读写页，同时把淘汰策略、预读与刷盘策略封装在页缓存实现内部。

## 机制是什么

`PageCache` 是接口，Javadoc 说它是 `A page caching mechanism that allows caching multiple files and accessing their data in pages via a re-usable cursor`。关键的一句话是：`This interface does not specify the cache eviction and allocation behavior, it may be backed by implementations that map entire files into RAM, or implementations with smart eviction strategies`。**接口只定义「页如何被访问」，不定义「页如何被淘汰」**——这是缓冲池的抽象边界。

常量 `PAGE_SIZE = 8192` 定义默认页大小。`RESERVED_BYTES = Long.BYTES * 2` 是 `MULTI_VERSIONED` 打开选项下页尾预留的字节数——给多版本页存版本链元数据。`map(...)` 有多个重载：默认用 `PageCache.pageSize()`，也可显式传 `pageSize`。注释坦承这是历史遗留：`this currently asks for the pageSize to use, which is an artifact or records being of varying size in the stores. This should be consolidated to use a standard page size for the whole cache`。**页大小不统一是 record store 演变留下的技术债**。

`PagedFile` 代表「已映射到页缓存的一个文件」。它定义了一组 `PF_*` 标志位，每一位表达一种页固定语义：`PF_SHARED_READ_LOCK`（共享读锁，隐含 PF_NO_GROW）、`PF_SHARED_WRITE_LOCK`（共享写锁，页标脏但不互斥）、`PF_NO_GROW`（禁止越界导航）、`PF_READ_AHEAD`（顺序扫描预读）、`PF_NO_FAULT`（缺页不加载）、`PF_TRANSIENT`（不更新访问统计）、`PF_EAGER_FLUSH`（写后积极刷盘）、`PF_NO_CHAIN_FOLLOW`（不跟随版本链）、`PF_NO_LOAD`（缺页时内存未初始化）。**这些标志把「页的锁定/预取/刷盘策略」变成调用方的显式选择**。

`PF_SHARED_WRITE_LOCK` 的注释特别值得注意：`write locks are not exclusive. You must use other means to coordinate access to the data on the pages. The write lock only means that the page will not be concurrently evicted`。以及 `the shouldRetry method on write locking cursors always returns false`——**写锁游标不需要重试循环，因为更高层已经保证了数据不冲突；页锁只负责防止并发淘汰**。这是「页级闩锁」与「事务级锁」的职责分离。

`PageCursor` 是抽象基类，Javadoc 给出标准用法模板：`try (PageCursor cursor = pagedFile.io(pageId, pf_flags)) { if (cursor.next()) { do { processPage(cursor); } while (cursor.shouldRetry()); } }`。**try-with-resources 保证释放、`next()` 定位页、`shouldRetry()` 处理页被并发修改的竞态**。单页用 if，多页扫描用 while。`UNBOUND_PAGE_ID = -1` 表示当前页未绑定内存帧（配合 PF_NO_FAULT 使用）。

游标提供 `getByte/getLong/getInt` 及其带 offset 的重载，以及对应的 `put*` 方法。带 offset 的版本不改变当前偏移，不带 offset 的读后自增。** cursor 既是页内定位器又是字节访问器**。

## 怎么实现的

从文件到页内字节有四步。第一，`PageCache.map(storeFile, databaseName, openOptions)` 返回一个 `PagedFile`。`map` 的默认重载传入 `IOController.DISABLED`、`ALWAYS_ALLOW`（EvictionBouncer）、`VersionStorage.EMPTY_STORAGE`、`EMPTY_FILE_TRACKER`——**这些默认参数把“谁能淘汰这页”的策略具体化**。多版本场景可传 `PageCacheOpenOptions.MULTI_VERSIONED` 启用版本链。

第二，`PagedFile.io(pageId, pfFlags, cursorContext)` 返回一个 `PageCursor`，此时页尚未固定。第三，`cursor.next()` 把游标定位到目标页并固定（pin）它；若页不在内存且允许缺页，则触发加载。`shouldRetry()` 检查上次读取期间页是否被并发换出或改变，返回 true 就要重做处理。**do-while-retry 是无锁读一致性的关键**。

第四，用户在游标上调用 `getInt(offset)` / `putLong(value)` 等方法读写页内字节。关闭游标时 unpinned，页可被淘汰。写锁模式下页被标脏，淘汰时会刷盘。

`PF_READ_AHEAD` 标志让页缓存识别顺序扫描并预取后续页；`PF_NO_FAULT` 让调用方自己判断 `getCurrentPageId() != UNBOUND_PAGE_ID`，避免为冷数据触发 I/O。`PF_TRANSIENT` 让一次性扫描不污染 LRU 统计。**这些标志把「访问模式」的知识从页缓存实现移到调用方，让调用方按语义选择**。

## 关键取舍

**源码事实：** `PageCache.PAGE_SIZE = 8192`、`RESERVED_BYTES = Long.BYTES * 2`（多版本预留）。接口注释明确「不规定淘汰策略」。`PagedFile` 定义 9 个 `PF_*` 标志，`PF_SHARED_WRITE_LOCK` 注释强调 `write locks are not exclusive` 且 `shouldRetry always returns false`。`PageCursor` 的模板用 `try-with-resources + do-while(shouldRetry())`，`UNBOUND_PAGE_ID = -1`。

**架构推论：** 「接口不规定淘汰策略」让页缓存可替换——**抽象边界划在「访问方式」而非「实现算法」**。

**架构推论：** 「页锁不等于数据锁」把并发控制分成两层——**页级防淘汰、事务级防冲突，各司其职**。

**架构推论：** 「shouldRetry 无锁一致性」让读路径不需要拿全局锁——**乐观重试换取高并发**。

**架构推论：** 「PF_* 标志把访问模式显式化」让预读/刷盘策略可由调用方裁剪——**策略参数化优于隐式猜测**。

**而有一处主核明显更强：** Neo4j 的 `PageCache` 接口把淘汰策略完全交给实现，但 `PF_*` 标志与 `shouldRetry()` 把复杂性推给每个调用方；主核 `engine/db/` 的 `storage/pager.c` 把 pin/unpin、dirty 标记与 LRU 淘汰封装在单一实现里，上层只需 `pager_get_page()` / `pager_put_page()`。**对 agent 工程而言，「复杂一致性逻辑收敛到一处」比「暴露给每个调用方自行正确处理」更不容易出错**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/io/.../pagecache/PageCache.java` | `PageCache` | 文件到页缓存的映射接口 |
| `community/io/.../pagecache/PagedFile.java` | `PagedFile` | 页固定标志 PF_* 与 io() |
| `community/io/.../pagecache/PageCursor.java` | `PageCursor` | 页内读写游标与 shouldRetry 协议 |

## 参考

- [Neo4j 页缓存配置文档](https://neo4j.com/docs/operations-manual/current/performance/memory-management/)
- [Neo4j 源码：io/pagecache](https://github.com/neo4j/neo4j/tree/2026.10/community/io/src/main/java/org/neo4j/io/pagecache)
- [数据库缓冲池概念](https://en.wikipedia.org/wiki/Buffer_pool)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `storage/pager.c`，页缓存接口给 agent 工程五条启示。

**「访问接口与淘汰策略解耦」对应主核的 pager 抽象。** 主核 `pager.c` 向上只暴露页读写，LRU 与刷盘在实现内部；Neo4j 的 `PageCache` 接口同样不规定淘汰算法。**agent 的资源管理（内存、上下文窗口、工具连接）也应把「怎么用」与「怎么回收」分开。**

**「页锁不等于数据锁」对应主核的 `latch_lock()` 与 xid 显式传参。** 主核用成对 latch 保护结构、用 xid 保护事务；Neo4j 用 PF 锁防淘汰、用更高层锁防数据冲突。**agent 并发访问共享状态时，要区分「结构保护」与「语义一致性」两类锁。**

**「shouldRetry 乐观重试」对应主核的 MVCC 快照读。** 主核用快照避免读阻塞写；Neo4j 用 do-while-retry 处理页被并发换出。**agent 读共享缓存时也应有「检测到变化就重做」的协议，而不是持有长锁。**

**「PF_* 标志显式化访问模式」对应主核的 `record.c` 变长字段策略。** 主核让调用方选择读定长前缀还是全量；Neo4j 让调用方选择预读、缺页策略。**agent 调用工具时，也应显式声明「是否需要预取」「是否允许冷启动」，而不是依赖隐式默认。**

**主核更强的一点：** 主核把 pin/unpin、dirty 标记与淘汰收敛在 `pager.c` 一处，上层 API 简单；Neo4j 的 `PageCursor` 要求每个调用方正确使用 try-with-resources 与 shouldRetry 循环。**「一致性逻辑集中在一处」能减少 agent 系统里因调用方遗漏协议而导致的隐蔽 bug。**
