---
project: postgres
feature: shared-memory-allocation
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/ipc/shmem.c
    symbols: [ShmemInitStruct]
  - path: src/backend/storage/ipc/shmem_hash.c
    symbols: [ShmemInitHash]
---

# 主共享内存分配

<figure class="wiki-viz" data-viz="postgres-a12-shared-memory-allocation" data-kind="flow-chart" data-title="主共享内存分配：ShmemIndex 与固定容量分配器"></figure>

## 一句话职责

主共享内存机制在启动期规划并建立一个进程间共享的固定区域，再以命名分配让各后端访问共同状态。

## 先讲个场景

后端之间要共享的东西太多了：缓冲池、锁表、`ProcArray`、提交日志缓存、WAL 缓冲区、共享哈希表……这些东西必须在进程之间可见，又不能走文件。PostgreSQL 的做法是：postmaster 在启动时建起一段共享内存，所有后端通过 `fork()` 继承同一份映射，于是它们拿到的是**同一个地址**。
这份前提带来一个极大的便利：共享结构里可以直接用普通指针 —— 指向 `BufferDesc` 的指针、指向 `PGPROC` 的指针、指向哈希表项的指针，在哪个进程里解引用都是对的。代价是不好做动态内存：大小在启动那一刻就定死，之后只能往里「划」（bump 分配），划出去的不能还回来。
这页讲的就是这段共享内存的「登记处」：`ShmemIndex`（名字到地址的目录）、分配器 `ShmemAllocator`、以及两套接口（新式 `ShmemRequestStruct` 回调三段式，旧式 `ShmemInitStruct`）。这也是 `pg_shmem_allocations` 这个视图的数据来源。

顺带一个对照：今天还有另一种共享内存叫 DSM（动态共享内存），可以随连接建立、随连接消失。两者最大的差别不在「动态还是静态」，而在**进程间地址是否一致** —— 一致才能用裸指针，不一致就只好用偏移量。

## 数据结构长什么样

### 段里的三件套

- **`PGShmemHeader`**（`ShmemSegHdr`）：段头。`totalsize` 是整段大小，`content_offset` 是真正内容开始的位置。
- **`ShmemAllocatorData`**（`ShmemAllocator`）：分配器，紧跟在段头后面。字段只有五个：`free_offset`（水位）、`shmem_lock`（自旋锁）、`index`（`HASHHDR *`，`ShmemIndex` 的控制头）、`index_size`、`index_lock`（`LWLock`，保护 `ShmemIndex` 的增删查）。
- **`ShmemIndexEnt`**：目录条目。`char key[48]`、`void *location`、`Size size`（请求的）、`Size allocated_size`（实际给的，含对齐）、`bool initialized`。

### 目录本身也是共享哈希

`ShmemIndex` 是 `HTAB *` —— 后端的私有句柄，指向共享内存里由 `ShmemAllocator->index` 指着的 `HASHHDR`。它由 `shmem_hash_create` 初始化（`InitShmemAllocator` 里那一行注释说明为什么不能调 `ShmemInitHash`：那时目录还不存在）。初始化之后，它把自己也登记进去，条目名就是 `"ShmemIndex"`。

### 请求描述符

`ShmemRequest` 是一个私有内存里的结构：`options`（`ShmemStructOpts *`）、`kind`（`SHMEM_KIND_STRUCT` / `SHMEM_KIND_HASH` / `SHMEM_KIND_SLRU`）、`index_entry`。`pending_shmem_requests` 这张链表在请求阶段累积它们；`registered_shmem_callbacks` 是注册的回调表。这两种都活在 `TopMemoryContext` 里 —— 每进程私有，不是共享的。

### `PGShmemHeader`

它是 `shmem_segment` 的头，由 postmaster 的 `CreateSharedMemoryAndSemaphores` 填：`totalsize`（整段字节数）、`content_offset`（内容起点，至少要越过结构体本身）、以及 `num_backends` 等统计字段。`ShmemBase` 就是它，`ShmemEnd = ShmemBase + totalsize` —— 于是「这个指针在不在共享内存里」就是两个比较（`ShmemAddrIsValid`）。

### `ShmemAllocatorData` 的五个字段

`free_offset` 是当前水位：所有已分配区域都在 `[content_offset, free_offset)` 里。`shmem_lock` 是 `slock_t` 自旋锁，只保护 `free_offset` 的推进 —— 所以每次分配都要取一次，但临界区极短。`index` 与 `index_size` 是 `ShmemIndex` 的哈希头与它占的大小。`index_lock` 是 `LWLock`，保护的是目录的**内容**（不是水位），因此和 `shmem_lock` 是两个粒度的锁。

### 目录条目为什么记 `size` 与 `allocated_size` 两个数

`size` 是调用者请求的字节数；`allocated_size` 是实际从水位上切走的部分，包含对齐造成的填充。两者不同，是因为 `ShmemAllocRaw` 把起点对齐到了缓存行。`pg_shmem_allocations` 的 `size` 与 `allocated size` 两列就是它们。另外 `initialized` 是给「分配了但还没初始化」状态用的：`attach` 遇到 `initialized == false` 的条目会直接报错。

### `ShmemIndex` 的初始化路径

这个哈希表本身也是共享内存里的一块，所以在它的控制头存在之前没法用。`InitShmemAllocator` 的处理是：先用 `ShmemAlloc` 把 `HASHHDR` 划出来，再直接调 `shmem_hash_create(...)`（绕开 `ShmemInitStruct`），然后手工插入一条 `"ShmemIndex"` 记录，各字段都填成自己。这一步是纯引导性质的。

### 三种 kind 与它们各自的初始化

`ShmemRequestKind` 只有三个值：`SHMEM_KIND_STRUCT`（不透明区域）、`SHMEM_KIND_HASH`（共享哈希表）、`SHMEM_KIND_SLRU`（共享的简单 LRU 缓冲）。三者共用同一套「名字 → 目录条目」的流程，区别只在拿到那块内存之后做什么：结构体只是把指针赋给调用方的全局变量；哈希表调 `shmem_hash_init` 建出 `HTAB`；SLRU 把 `SlruDesc` 的字段挂上去。attach 时也是同样三分：直接赋指针、`shmem_hash_attach`、`shmem_slru_attach`。

### 共享哈希的分配器

`shmem_hash_allocator` 只有 `next` 与 `end` 两个指针，`ShmemHashAlloc` 就是「向上对齐、`next += size`」。一但空间不够返回 `NULL`。因为表是 `HASH_FIXED_SIZE`，所有分配都发生在初始化那一刻、之后不再发生，所以这个分配器不需要加锁 —— 注释里写明了这一点。

## 机制是什么


Postmaster 建立主共享内存段，后端继承或重新附接该映射；该机制提供固定大小命名对象分配以及建立于其上的共享哈希表。传统主共享内存映射在所有进程中位于相同地址，因此其中可使用普通指针。它不同于 DSM：DSM 段可在服务生命周期中动态创建，映射地址不保证一致，跨进程引用需用偏移或 DSA 指针。

该层不提供对象级自动回收：主共享内存分配后不能释放。哈希表删除条目可复用其自身空闲链表中的槽位，但不等同于释放整块共享区域。新增扩展的主共享内存需求应在启动请求阶段申报；启动后可用空间有限且不保证足够。

Postmaster 建立主共享内存段，后端继承或重新附接该映射；该机制提供固定大小命名对象分配以及建立于其上的共享哈希表。传统主共享内存映射在所有进程中位于相同地址，因此其中可使用普通指针。它不同于 DSM：DSM 段可在服务生命周期中动态创建，映射地址不保证一致，跨进程引用需用偏移或 DSA 指针。

该层不提供对象级自动回收：主共享内存分配后不能释放。哈希表删除条目可复用其自身空闲链表中的槽位，但不等同于释放整块共享区域。新增扩展的主共享内存需求应在启动请求阶段申报；启动后可用空间有限且不保证足够。

换个说法：这是「一整块、所有进程看到同一地址、只划不还」的内存。它属于存储管理设施中最底层的一环 —— 它自己不定义对象语义，谁来用（缓冲区、锁表、`ProcArray`）由调用它的子系统决定。

## 怎么实现的


新式接口以 `ShmemRequestStruct`/`ShmemRequestHash` 及注册回调分阶段工作：request 回调汇总所有子系统所需容量，随后 postmaster 分配总段，再由 init 回调初始化对象；EXEC_BACKEND 子进程还需重建请求信息并 attach。`shmem.c` 的主初始化为分配器和 `ShmemIndex` 建立基础设施，索引记录名称、大小与区域位置。

`ShmemInitStruct` 是保留的旧式接口：调用者须在启动请求阶段或相应的启动初始化路径中确保容量已预留，再于 startup hook 中查找或建立命名条目，并依据 `found` 判定是否应初始化内容；它在 `ShmemIndexLock` 独占锁下查找/插入。它与上面的新式 request/init 接口不同，不会自行向集中请求回调登记容量。`ShmemInitHash` 同样是兼容接口，先以估算大小调用 `ShmemInitStruct`，再创建或附接哈希表。共享哈希的目录和元素在创建时一次性预分配，固定容量不能增长，因为底层共享区域不能随表扩展。两者都假设调用方已保证不会并发重复初始化。

新式接口以 `ShmemRequestStruct`/`ShmemRequestHash` 及注册回调分阶段工作：request 回调汇总所有子系统所需容量，随后 postmaster 分配总段，再由 init 回调初始化对象；EXEC_BACKEND 子进程还需重建请求信息并 attach。`shmem.c` 的主初始化为分配器和 `ShmemIndex` 建立基础设施，索引记录名称、大小与区域位置。

`ShmemInitStruct` 是保留的旧式接口：调用者须在启动请求阶段或相应的启动初始化路径中确保容量已预留，再于 startup hook 中查找或建立命名条目，并依据 `found` 判定是否应初始化内容；它在 `ShmemIndexLock` 独占锁下查找/插入。它与上面的新式 request/init 接口不同，不会自行向集中请求回调登记容量。`ShmemInitHash` 同样是兼容接口，先以估算大小调用 `ShmemInitStruct`，再创建或附接哈希表。共享哈希的目录和元素在创建时一次性预分配，固定容量不能增长，因为底层共享区域不能随表扩展。两者都假设调用方已保证不会并发重复初始化。

分配的最底层是 `ShmemAllocRaw`：取自旋锁，读 `free_offset`，对齐到缓存行，看看有没有越过 `totalsize`，过了就返回 `NULL`。`ShmemAlloc` 在这个基础上抛 `out of shared memory`，`ShmemAllocNoError` 则返回空指针让调用方自己处理。

## 一次操作里数据怎么变

### 一次 `ShmemRequestStruct` 到落地

`ShmemRequestStructWithOpts(options)` 把 `options` 复制一份（`TopMemoryContext`）挂进 `pending_shmem_requests`。等所有 `request_fn` 跑完、postmaster 算出总容量并建好段，`init_fn` 阶段会逐个调 `InitShmemIndexEntry`：从分配器 `ShmemAllocRaw` 切一块（按 cache line 对齐），填 `ShmemIndexEnt`（`location`、`size`、`allocated_size`、`initialized=false`），再按 `kind` 做基础初始化 —— `STRUCT` 把 `.ptr` 指向分配处，`HASH` 调 `shmem_hash_init`（内部走 `shmem_hash_create`），`SLRU` 类似。最后 `init_fn` 跑完后条目才算 `initialized=true`。

子进程侧（EXEC_BACKEND）走的是 `AttachShmemIndexEntry`：`hash_search(ShmemIndex, name, HASH_FIND, NULL)` 找到条目，校验 size 一致、`initialized` 为真，再把调用方的指针变量设上，或调 `shmem_hash_attach` / `shmem_slru_attach`。

### 一次「旧式」分配

`ShmemInitStruct(name, size, &foundPtr)`：拿 `ShmemIndexLock` 排他 → `hash_search(HASH_FIND)` → 没找到就 `InitShmemIndexEntry`（内部 `ShmemAllocRaw` 切一块）→ 返回地址。它不调 `init_fn`（那套没有回调），也不需要 —— 「初始化」由调用方看到 `foundPtr == false` 之后自己做。之后 `hash_search(HASH_ENTER)` 把名字挂进目录。

### 一次「目录满了」

`ShmemIndex` 的容量是 `pending_shmem_requests 的个数 + SHMEM_INDEX_ADDITIONAL_SIZE(128)`。注释说这「不是硬上限」—— 如果共享内存还有富余，表还能长大的只有 `HASH_FIXED_SIZE` 之前的那部分本身；源码明确设了 `HASH_FIXED_SIZE`，所以真的就是固定的。

### 一次 `ShmemAllocRaw` 的失败

`newFree` 会超过 `totalsize` 时返回 `NULL`；`ShmemAlloc` 把 `NULL` 变成 `out of shared memory` 报错，`ShmemAllocNoError` 则原样返回 `NULL`。另有一处整数溢出检查（`pg_add_size_overflow`），防止 `newStart + size` 回绕。

### 一次后启动分配（扩展的「late request」）

状态机里有一条 `DONE → REQUESTING → AFTER_STARTUP_ATTACH_OR_INIT → DONE` 的回路，给那些没进 `shared_preload_libraries`、直到会话里才加载的扩展用。这时内存余量已经很小，`InitShmemIndexEntry` 拿不到空间就会 `not enough shared memory for data structure`。如果分配成功但初始化失败，条目会留在目录里且 `initialized` 为假 —— 注释说没有清理办法，它一直挂到服务器关掉。

### 一次 `ShmemAllocator` 重置（postmaster 崩溃重启）

`ResetShmemAllocator` 把 `ShmemAllocator` 与 `ShmemIndex` 清零、状态回到 `SRS_INITIAL`、`pending_shmem_requests` 清空 —— 但不清 `registered_shmem_callbacks`，因为重启后还得再跑一遍它们。

### 一次 `shmem_hash_init`（旧式路径）

`ShmemInitHash` 把 `hash_estimate_size(nelems, entrysize)` 算出来，作为尺寸去调 `ShmemInitStruct` —— 注意传的 kind 是 `STRUCT` 而不是 `HASH`（注释说它会自己调用 `shmem_hash_create`）。拿到 `location` 后把 `found` 传进 `shmem_hash_create`：`found` 为真就带上 `HASH_ATTACH` 直接附到已有控制头；为假就把那块区域交给 `shmem_hash_allocator` 从头划。

### 一次读取目录统计

`pg_get_shmem_allocations` 拿 `ShmemIndexLock` 共享锁后 `hash_seq_init` 走一遍表，对每个条目输出名字、偏移、请求大小、实际大小，并把实际大小累加起来。最后补两行：`<anonymous>` 是「已分配但不在目录里」的那部分（水位减掉命名总量），未使用的那行则用 `totalsize - free_offset`。

## 边界与常见误解

- 以为共享内存能像 malloc 那样反复分配释放：不能。分配出去的内存永不归还，`free_offset` 只涨。
- 以为 `ShmemInitHash` 会按需扩容：`HASH_FIXED_SIZE`，目录和元素在创建时一次分完。
- 以为删除哈希条目等于释放内存：条目被挂回该表自己的空闲链表等复用，整块区域还在。
- 以为 `ShmemInitStruct` 会帮你预留空间：它只查/建条目；容量要调用方在 shmem_request_hook 里用 `RequestAddinShmemSpace` 预留。
- 以为两套接口可以混用而不加锁：`ShmemIndexLock` 在查找/插入时是排他的，其他后端同时初始化同名对象是不允许的。
- 以为这段动态内存（DSM）的指针也能在这里用：DSM 在不同进程里的映射地址不同，必须用 offset 或 DSA 指针。
- 以为「启动后还能分配」是常态：可以，但余量很小且不保证；扩展应当进 `shared_preload_libraries`。
- 以为 `ShmemAllocRaw` 只做对齐：它还会检查 `totalsize` 与整数溢出。
- 以为 `free_offset` 是「已用字节数」：它从 `CACHELINEALIGN(content_offset + sizeof(ShmemAllocatorData))` 起步，起点之前的段头与分配器本身不计入。
- 以为 `ShmemIndexEnt` 的 `location` 是相对地址：它是**绝对指针**，在 `pg_shmem_allocations` 里才换算成 `location - ShmemSegHdr` 的偏移。
- 以为 `SHMEM_INDEX_ADDITIONAL_SIZE` 是硬性保留区：「不是硬上限」，但表本身标了 `HASH_FIXED_SIZE`，所以实际上仍未增长。

## 关键取舍


- **启动期集中规划**：换成运行期任意扩容会让各进程的映射/指针与容量协调复杂化；主段采用统一固定容量。
- **固定地址与普通指针**：简化进程间结构访问；换成可变映射地址则需偏移引用，复杂度更高但更适合动态段。
- **命名索引而非可释放堆**：对象生命周期与服务器主段绑定；换成一般堆分配器可回收更灵活，但需额外处理跨进程并发与碎片、指针稳定性。
- **共享哈希固定大小**：预估容量后一次分配，避免底层扩区；代价是无法按需扩表。

- **启动期集中规划**：换成运行期任意扩容会让各进程的映射/指针与容量协调复杂化；主段采用统一固定容量。
- **固定地址与普通指针**：简化进程间结构访问；换成可变映射地址则需偏移引用，复杂度更高但更适合动态段。
- **命名索引而非可释放堆**：对象生命周期与服务器主段绑定；换成一般堆分配器可回收更灵活，但需额外处理跨进程并发与碎片、指针稳定性。
- **共享哈希固定大小**：预估容量后一次分配，避免底层扩区；代价是无法按需扩表。
- 对齐到缓存行而不是仅 MAXALIGN：减少跨缓存行访问带来的问题，代价是多用一点内存、需要记录 `allocated_size`。
- 两套接口并存（新式回调 vs 旧式 ShmemInitStruct）：旧接口能让现成扩展继续工作，代价是两种生命周期混在一起、容易写错容量预留。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/shmem.c` | `ShmemInitStruct` | 命名结构的兼容查找/建立接口 |
| `src/backend/storage/ipc/shmem.c` | `ShmemAlloc` | 从主段分配对齐内存 |
| `src/backend/storage/ipc/shmem_hash.c` | `ShmemInitHash` | 创建或附接兼容共享哈希表 |
| `src/backend/storage/ipc/shmem_hash.c` | `shmem_hash_create` | 配置固定容量共享哈希分配器 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/shmem.c` | `ShmemInitStruct` | 命名结构的兼容查找/建立接口 |
| `src/backend/storage/ipc/shmem.c` | `ShmemAlloc` | 从主段分配对齐内存 |
| `src/backend/storage/ipc/shmem.c` | `ShmemAllocRaw` | 水位线 + 自旋锁 + 缓存行对齐的实际分配 |
| `src/backend/storage/ipc/shmem.c` | `InitShmemAllocator` | 初始化分配器与 ShmemIndex |
| `src/backend/storage/ipc/shmem.c` | `ShmemRequestStructWithOpts` | 新式接口：登记一个命名区域 |
| `src/backend/storage/ipc/shmem.c` | `pg_get_shmem_allocations` | 把 ShmemIndex 摊平成视图 |
| `src/backend/storage/ipc/shmem_hash.c` | `ShmemInitHash` | 创建或附接兼容共享哈希表 |
| `src/backend/storage/ipc/shmem_hash.c` | `shmem_hash_create` | 配置固定容量共享哈希分配器 |

## 参考


- [PostgreSQL 18 官方文档：共享内存与恢复参数](https://www.postgresql.org/docs/18/runtime-config-resource.html)
- [PostgreSQL 官方文档：扩展共享内存初始化](https://www.postgresql.org/docs/18/xfunc-c.html#XFUNC-SQL-FUNCTIONS-RETURNING-SET)
- [PostgreSQL 源码：shmem.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/shmem.c)

- [PostgreSQL 18 官方文档：共享内存与恢复参数](https://www.postgresql.org/docs/18/runtime-config-resource.html)
- [PostgreSQL 官方文档：扩展共享内存初始化](https://www.postgresql.org/docs/18/xfunc-c.html#XFUNC-SQL-FUNCTIONS-RETURNING-SET)
- [PostgreSQL 源码：shmem.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/shmem.c)
- [PostgreSQL 源码：shmem_hash.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/shmem_hash.c)
- [PostgreSQL 源码：shmem.h](https://github.com/postgres/postgres/blob/master/src/include/storage/shmem.h)

## 与主核 / AI 的关系


主共享内存是跨 PostgreSQL 后端的共享状态底座，不等同于应用层缓存服务；AI 可把 request/init/attach 看作容量规划与映射生命周期阶段，但不可据此假设对象支持任意释放或增长。

主共享内存是跨 PostgreSQL 后端的共享状态底座，不等同于应用层缓存服务；AI 可把 request/init/attach 看作容量规划与映射生命周期阶段，但不可据此假设对象支持任意释放或增长。

对理解多进程共享状态的读者来说，这份设计有三处值得记住：容量提前算、地址保持一致、目录只增不减。

