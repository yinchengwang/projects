---
project: postgres
feature: dynamic-shared-memory
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/ipc/dsm.c
    symbols: [dsm_create, dsm_attach, dsm_detach]
  - path: src/backend/storage/ipc/dsm_impl.c
    symbols: [dsm_impl_op, dsm_impl_pin_segment, dsm_impl_unpin_segment]
---

# 动态共享内存 DSM

<figure class="wiki-viz" data-viz="postgres-a13-dynamic-shared-memory" data-kind="flow-chart" data-title="动态共享内存：dsm 的控制段与生命周期"></figure>

## 一句话职责

DSM 在服务运行期间创建、附接和销毁可动态管理的共享内存段，并跟踪其映射生命周期。

## 先讲个场景

并行查询要起几个工作进程，它们得共享一块缓冲区（放元组、放中间结果）；共享缓冲区要读同一份「段元数据」；还把一块内存里的消息队列（`shm_mq`）挂上去。这些块要在**运行时**产生、用完就还给系统 —— 启动时根本不知道要多少块。
这就是动态共享内存（DSM）。它的接口是三件事：`dsm_create` 建一个新段、`dsm_segment_handle` 拿到一个整数句柄、`dsm_attach(handle)` 让别的进程映射进来。句柄很小、可以塞进主共享内存或后台工作进程的参数里；收到的人自己 `dsm_attach`，拿到的是**它自己进程里**的地址 —— 每个进程的地址可能不一样，所以不能跨进程传裸指针。
这页讲的是它的两半：`dsm.c` 的高层（描述符、控制段、引用计数、资源所有者、detach 回调），以及 `dsm_impl.c` 的低层（把同一套语义落到 POSIX `shm_open`、System V `shmget`、Windows file mapping、或者 `mmap` 的文件上）。

还有一个前提容易被忽略：DSM 之所以能「动态」，正因为段是平台对象（POSIX 共享内存名、System V 的 shmid、Windows 的 file mapping）。高层代码能做的只是给这些对象分配一个编号、数清谁还挂着 —— 销毁与解除映射终究是系统调用。

## 数据结构长什么样

### `dsm_segment`：每个后端的私有描述符

定义在 `dsm.c` 内部（`dsm.h` 只暴露不透明指针）。字段：`node`（`dsm_segment_list` 的链表节点）、`resowner`（登记到的资源所有者，可为空）、`handle`、`control_slot`（在控制段表里的下标）、`impl_private`（平台相关私有数据，比如 Windows 的 `HANDLE`）、`mapped_address` 与 `mapped_size`（本进程的映射，未映射时地址为空）、`on_detach`（`slist_head`，detach 回调链表）。

每个进程还有一张 `dsm_segment_list`（`dlist_head`），把所有已 attach 的描述符串起来 —— 用于退出时逐个 `dsm_detach`，也用于阻止同一句柄重复 attach。

### 控制段：`dsm_control_header` 与 `dsm_control_item`

控制段是 postmaster 启动时用 `dsm_impl_op(DSM_OP_CREATE, ...)` 建的一个普通 DSM 段，句柄写进 `PGShmemHeader.dsm_control`。它以 `dsm_control_header` 开头：`magic`（`PG_DYNSHMEM_CONTROL_MAGIC`）、`nitems`、`maxitems`，后面跟一个变长数组 `item[]`。

每项 `dsm_control_item`：`handle`、`refcnt`、`first_page` 与 `npages`（主段预留区分配的页）、`impl_private_pm_handle`（Windows 专用）、`pinned`。`refcnt` 的注释把语义写得很明白：**2 及以上表示活着，1 表示正在死，0 表示空槽**。所以「引用数」不是字面的进程数，创建时起步就是 2。

### 预留区与句柄

若配了 `min_dynamic_shared_memory`，主段里会预留一块区域，由 `FreePageManager` 管理，按 4KB 页分配。这类段的句柄不是随机数，而是从一个专用区间算出来的（`make_main_region_dsm_handle`），所以 attach 时能从句柄直接认出「这是主段里的」。其余句柄由 `pg_prng_uint32() << 1` 生成，只取偶数，避开保留的 `DSM_HANDLE_INVALID`。

### `on_detach` 回调节点

`dsm_segment_detach_callback` 是一个单链表节点：`function`（`on_dsm_detach_callback`）、`arg`（`Datum`）、`node`。它存在 `TopMemoryContext` 里，挂在 `seg->on_detach` 上。`on_dsm_detach(seg, fn, arg)` 把它压到表头，`cancel_on_dsm_detach` 按 `(function, arg)` 配对移除，`reset_on_dsm_detach` 则一把清空且**不执行**回调。

### 主段预留区的两件记录

`dsm_main_space_begin` 指向预留区起点，`dsm_main_space_size` 是它的大小；这块区域由 `FreePageManager` 用一个位图式结构管着（`FreePageManagerGet` 拿页、`FreePageManagerPut` 还页）。一个主段 DSM 的 `npages` 就是页数，页码即 `first_page`。因为这块属于**主共享内存**，所有进程看到同一地址，attach 时根本不用映射，直接算指针。

### 句柄的编码

`is_main_region_dsm_handle(handle)` 按数值范围判断「这是不是主段预留区里的句柄」。`make_main_region_dsm_handle(slot)` 则反过来由槽号算写。主段句柄的槽号不如随机句柄那样与平台对象一一对应，因此源码对每个用到 handle 的地方都要加这个判断分支 —— 这是「两种来源的段」共存带来的复杂度。

### 平台后端：四个实现文件共用同一签名

`dsm_impl_op(dsm_op op, dsm_handle handle, Size request_size, void **impl_private, void **mapped_address, Size *mapped_size, int elevel)` 按 `dynamic_shared_memory_type` 分派到 `dsm_impl_posix` / `dsm_impl_sysv` / `dsm_impl_windows` / `dsm_impl_mmap`。四者都支持 `DSM_OP_CREATE` / `ATTACH` / `DETACH` / `DESTROY` 四种操作，返回值是成功与否。`elevel` 是个有意思的参数：相同的失败既能按希望处理的级别上报（`DEBUG1` 用于探测），也能按 `ERROR` 用来报错。

### POSIX 实现的样子

`dsm_impl_posix` 用 `shm_open("/PostgreSQL.%u", ...)` 创建并命名（`O_RDWR`，创建时 `O_CREAT | O_EXCL`），用 `ftruncate` 定大小、`mmap` 映射、`shm_unlink` 销毁。attach 时用 `fstat` 拿已有大小，不自己猜。注意它在 `shm_open` / `mmap` 期间会 `ReserveExternalFD()` 一下，把文件描述符预算算进去。

### `dsm_impl_pin_segment` 只在 Windows 有实质动作

其余平台里它什么也不做 —— 共享内存对象只要还有映射就活着，不需要额外引用。Windows 不同：文件映射对象要有人持有句柄才不被清理，所以它用 `DuplicateHandle` 把句柄复制到 postmaster 进程里留存；unpin 时再关掉那个副本。两个函数都通过 `impl_private` 与 `impl_private_pm_handle` 这对参数交流。

## 机制是什么


`dsm.c` 在平台实现之上提供带控制段、引用计数、资源所有者清理与 detach 回调的高层设施；`dsm_impl.c` 则把 create/attach/detach/destroy 委派给 POSIX、System V、Windows 或 mmap 后端。配置了预留主段空间时，新段也可能从主共享内存中切片取得，否则由平台机制创建独立段。与主共享内存不同，DSM 映射地址不保证跨进程相同，结构内应使用偏移或 DSA 指针。

DSM 不是命名共享对象的主段分配器，也不自动定义段内对象格式、同步策略或消息协议；这些由使用者（例如 shm_mq）负责。`dsm_handle` 用于其他进程请求附接，不是可直接跨进程解引用的地址。

`dsm.c` 在平台实现之上提供带控制段、引用计数、资源所有者清理与 detach 回调的高层设施；`dsm_impl.c` 则把 create/attach/detach/destroy 委派给 POSIX、System V、Windows 或 mmap 后端。配置了预留主段空间时，新段也可能从主共享内存中切片取得，否则由平台机制创建独立段。与主共享内存不同，DSM 映射地址不保证跨进程相同，结构内应使用偏移或 DSA 指针。

DSM 不是命名共享对象的主段分配器，也不自动定义段内对象格式、同步策略或消息协议；这些由使用者（例如 shm_mq）负责。`dsm_handle` 用于其他进程请求附接，不是可直接跨进程解引用的地址。

用一句话对比：主共享内存是「一个段 + 固定布局 + 地址一致」；DSM 是「多个段 + 运行期增减 + 地址不一致」。所以 DSM 的一切设计都在围着「怎么在地址不一致的前提下，安全地把一个段传给别的进程、并在没人再用的时候把它收掉」转。

## 怎么实现的


`dsm_create` 建立后端私有描述符，必要时从预留区的 FreePageManager 分配页，否则以随机句柄循环尝试平台 create。控制段在 `DynamicSharedMemoryControlLock` 下登记 handle、引用计数及主段分配位置；计数从 2 起步，源码注释规定到 1 时触发销毁，因此 2 或以上表示活动状态。这是控制表为区分仍可附接与已进入消亡阶段所用的内部基准，不应把它解读成“恰有两个实际进程引用”；创建时加一的基准并不都代表当前映射参与者。附接方匹配活动条目后再增加引用。

`dsm_attach` 拒绝同一后端对同一 handle 重复附接；查控制段时跳过已进入消亡状态的条目，找到后增加引用，再映射非主段后端对象。句柄已被所有其他参与者释放时可返回 NULL。`dsm_detach` 先运行使用者注册的 detach 回调并解除映射，再减少引用；到达 1 时销毁段或归还预留区页面并释放控制槽。资源所有者负责查询/错误清理，`dsm_pin_mapping` 可延长映射到会话生命周期；硬崩溃遗留段会在 postmaster 启动清理时处理。平台低层 API 的 pin/unpin 是另一层面：主要用于保留无人附接段，Windows 需在 postmaster 中保留/关闭额外句柄。

`dsm_create` 建立后端私有描述符，必要时从预留区的 FreePageManager 分配页，否则以随机句柄循环尝试平台 create。控制段在 `DynamicSharedMemoryControlLock` 下登记 handle、引用计数及主段分配位置；计数从 2 起步，源码注释规定到 1 时触发销毁，因此 2 或以上表示活动状态。这是控制表为区分仍可附接与已进入消亡阶段所用的内部基准，不应把它解读成「恰有两个实际进程引用」；创建时加一的基准并不都代表当前映射参与者。附接方匹配活动条目后再增加引用。

`dsm_attach` 拒绝同一后端对同一 handle 重复附接；查控制段时跳过已进入消亡状态的条目，找到后增加引用，再映射非主段后端对象。句柄已被所有其他参与者释放时可返回 NULL。`dsm_detach` 先运行使用者注册的 detach 回调并解除映射，再减少引用；到达 1 时销毁段或归还预留区页面并释放控制槽。资源所有者负责查询/错误清理，`dsm_pin_mapping` 可延长映射到会话生命周期；硬崩溃遗留段会在 postmaster 启动清理时处理。平台低层 API 的 pin/unpin 是另一层面：主要用于保留无人附接段，Windows 需在 postmaster 中保留/关闭额外句柄。

控制段本身由 `dsm_postmaster_startup` 建立：容量按 `PG_DYNSHMEM_FIXED_SLOTS + PG_DYNSHMEM_SLOTS_PER_BACKEND * MaxBackends` 算（64 + 5×后端数），句柄用偶数（保留值不能撞）。它的句柄写进主段的 `PGShmemHeader.dsm_control`，每个后端由此找到这张登记表。

四个平台实现集中在 `dsm_impl_op` 的分派里，用 `dynamic_shared_memory_type` 这个 GUC 选择。Windows 的 pin 与 unpin 用 `DuplicateHandle` 复制/关闭 postmaster 里的句柄，其余平台为空操作。

## 一次操作里数据怎么变

### 一次完整的 create → attach → detach 循环

- **create**（发起者）：`dsm_create(size, flags)` → 尝试主段预留区（`FreePageManagerGet`）→ 不成则循环 `dsm_impl_op(DSM_OP_CREATE, handle...)` → 拿 `DynamicSharedMemoryControlLock` 找空槽 → 填 `handle`、`first_page`、`npages`、`refcnt = 2` → `nitems` 加一或复用槽。
- **传递句柄**：`dsm_segment_handle(seg)` 返回 32 位 handle；调用方把它放进后台工作进程的启动参数、或另一段共享内存里。
- **attach**（工作进程）：`dsm_attach(h)` → 先查自己的 `dsm_segment_list` 防重复 → 拿锁扫表，`refcnt <= 1` 的槽跳过 → 匹配则 `refcnt++`、记下 `control_slot` → 主段段直接算地址，其余调 `DSM_OP_ATTACH` 映射。
- **detach**：先弹回调、解除映射，再 --refcnt；减到 1 时销毁（平台段 `DSM_OP_DESTROY`，主段段 `FreePageManagerPut`），销毁成功就把 refcnt 置 0 变空槽。

### 出错与失败路径

`dsm_attach` 找不到句柄（别人已经全部退出）时，它把自己刚建的描述符 `dsm_detach` 掉并返回 `NULL`，由调用方决定怎么办。`dsm_create` 槽位不够时，若带 `DSM_CREATE_NULL_IF_MAXSEGMENTS` 就返回 `NULL`，否则报 `too many dynamic shared memory segments`。`dsm_detach` 本身**不应失败**，失败只打 `WARNING` —— 多半是在事务中止路径上被调用，`ERROR` 没有意义。

### 一次 postmaster 启动时的清理

`dsm_postmaster_startup(shim)` 拿 `pg_global_prng_state` 生成控制段句柄（只取偶数），调 `dsm_impl_op(DSM_OP_CREATE, ...)` 循环直到成功，写 `dsm_control` 的 magic/nitems/maxitems，再把句柄放进 `shim->dsm_control`，并 `on_shmem_exit(dsm_postmaster_shutdown, ...)` 注册退出回调。

「上次的残留」走另一条路：POSIX 与 System V 用 `dsm_cleanup_using_control_segment(old_control_handle)` —— attach 旧控制段，验证 magic 与尺寸，然后对每个 `refcnt != 0` 且不是主段的条目调 `DSM_OP_DESTROY`，最后销毁旧控制段本身。mmap 实现则调 `dsm_cleanup_for_mmap`，它直接扫目录把 `mmap.*` 文件删掉，因为文件系统里留下的东西可能与控制段不一致。

### 一次资源所有者回收

`dsm_create_descriptor` 把 `seg` 用 `ResourceOwnerRememberDSM` 记到 `CurrentResourceOwner`（要先 `ResourceOwnerEnlarge`）。事务/语句结束时资源所有者逐个调用 `ResOwnerReleaseDSM` → `dsm_detach(seg)`。`dsm_pin_mapping(seg)` 做的就是把这条记录 `Forget` 掉、把 `seg->resowner` 置空，于是这个映射不再随语句结束释放。

### 一次 `dsm_detach` 失败

`dsm_impl_op(DSM_OP_DETACH, ...)` 只在 `WARNING` 级别失败；此时描述符的 `mapped_address` 仍会被清空（「假装成功」），`refcnt` 照减。若销毁步骤失败，`refcnt` 留在 1 的「正在死」状态。注释的解释是：进程被杀是更现实的原因，那时它自然在 1 的状态下退出，由 postmaster 在关闭或下次启动时补做。

### 一次 postmaster 关闭

`on_shmem_exit` 注册的 `dsm_postmaster_shutdown` 会把控制段里的登记与平台对象一并收掉；还有 `dsm_detach_all()` 供「继承过映射但不想沾这个系统」的进程使用：它把 `dsm_segment_list` 上的段全部 detach，并额外解除控制段本身的映射。

## 边界与常见误解

- 以为每个进程映射到同一个地址：不保证。跨进程只能传 `dsm_handle`，段内结构用偏移或 DSA 指针。
- 以为 `refcnt` 等于现有进程数：它从 2 起算，1 是「正在销毁」的哨兵。源码注释对此专门写了「这不该被解读成恰好两个进程」。
- 以为句柄可以放心缓存：它来自随机数循环、且槽位会被重用，attach 时还要靠 `refcnt <= 1` 跳过消亡中的条目。
- 以为 `dsm_detach` 是创建者的事：谁 attach 的谁 detach；最后一个放手的人负责销毁。
- 以为 `dsm_pin_mapping` 与 `dsm_pin_segment` 是一回事：前者让本进程的映射活到会话结束，后者让段本身不被销毁，两个不同层次。
- 以为遇到崩溃会泄漏：postmaster 启动时读取上次的控制段，把残留段逐个销毁（mmap 实现则扫目录）。
- 以为 `dsm_impl_pin_segment` 在所有平台都做事：只有 Windows 需要把句柄复制给 postmaster，其余平台是空操作。
- 以为主段预留区是「固定大小」的段：它可以从预留区按页切块分配，用 `FreePageManager` 管页。
- 以为控制段也有引用计数：它没有，也不建 `dsm_segment` —— 它活 postmaster 的整个生命周期。
- 以为 `dsm_cleanup_using_control_segment` 会保留主段里的段：遇到主段句柄直接跳过，因为主段内存随 postmaster 重启一起没了。

## 关键取舍


- **句柄与偏移而非稳定绝对地址**：适配不同映射地址；换成要求同址映射能简化指针使用，但受地址空间布局及平台限制。
- **引用计数与延迟销毁**：允许多个进程独立附接；换成创建者独占生命周期会让工作进程无法安全延长使用期。
- **统一高层清理加多种平台后端**：调用者不直接管理 OS 原语；代价是高层控制表与底层平台状态都需协调。
- **主段预留区优先，不足再走平台创建**：降低创建独立共享对象的需要，但需锁与自由页管理；换成完全依赖外部系统段会牺牲资源管理的一致性。

- **句柄与偏移而非稳定绝对地址**：适配不同映射地址；换成要求同址映射能简化指针使用，但受地址空间布局及平台限制。
- **引用计数与延迟销毁**：允许多个进程独立附接；换成创建者独占生命周期会让工作进程无法安全延长使用期。
- **统一高层清理加多种平台后端**：调用者不直接管理 OS 原语；代价是高层控制表与底层平台状态都需协调。
- **主段预留区优先，不足再走平台创建**：降低创建独立共享对象的需要，但需锁与自由页管理；换成完全依赖外部系统段会牺牲资源管理的一致性。
- 控制段的槽位数是固定上限（按 max_connections 估算）：用完时报 `too many dynamic shared memory segments`，不会把表撑大。
- 引用计数从 2 起算、1 是「正在销毁」：多留一个状态用于把「还能挂」与「不能挂」分开，代价是这个数的语义反直觉。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/dsm.c` | `dsm_create` | 分配主段预留页或创建独立段并登记控制信息 |
| `src/backend/storage/ipc/dsm.c` | `dsm_attach` | 按 handle 增加引用并建立本进程映射 |
| `src/backend/storage/ipc/dsm.c` | `dsm_detach` | 回调、解除映射、减引用并在末引用时销毁 |
| `src/backend/storage/ipc/dsm_impl.c` | `dsm_impl_op` | 按配置选择平台 create/attach/detach/destroy 操作 |
| `src/backend/storage/ipc/dsm_impl.c` | `dsm_impl_pin_segment` / `dsm_impl_unpin_segment` | 平台相关的无人附接段保留处理 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/dsm.c` | `dsm_create` | 分配主段预留页或创建独立段并登记控制信息 |
| `src/backend/storage/ipc/dsm.c` | `dsm_attach` | 按 handle 增加引用并建立本进程映射 |
| `src/backend/storage/ipc/dsm.c` | `dsm_detach` | 回调、解除映射、减引用并在末引用时销毁 |
| `src/backend/storage/ipc/dsm.c` | `dsm_postmaster_startup` | 建控制段、初始化登记表 |
| `src/backend/storage/ipc/dsm.c` | `dsm_pin_segment` / `dsm_unpin_segment` | 让段本身不被销毁、以及取消 |
| `src/backend/storage/ipc/dsm.c` | `dsm_cleanup_using_control_segment` | 启动时清理上次遗留的段 |
| `src/backend/storage/ipc/dsm_impl.c` | `dsm_impl_op` | 按配置选择平台 create/attach/detach/destroy 操作 |
| `src/backend/storage/ipc/dsm_impl.c` | `dsm_impl_pin_segment` / `dsm_impl_unpin_segment` | 平台相关的无人附接段保留处理 |

## 参考


- [PostgreSQL 官方文档：动态共享内存类型配置与预留容量](https://www.postgresql.org/docs/18/runtime-config-resource.html#GUC-DYNAMIC-SHARED-MEMORY-TYPE)
- [PostgreSQL 源码：DSM 高层生命周期与平台实现](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/dsm.c)
- [PostgreSQL 源码：DSM 平台后端](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/dsm_impl.c)

- [PostgreSQL 官方文档：动态共享内存类型配置与预留容量](https://www.postgresql.org/docs/18/runtime-config-resource.html#GUC-DYNAMIC-SHARED-MEMORY-TYPE)
- [PostgreSQL 源码：DSM 高层生命周期与平台实现](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/dsm.c)
- [PostgreSQL 源码：DSM 平台后端](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/dsm_impl.c)
- [PostgreSQL 源码：dsm.h](https://github.com/postgres/postgres/blob/master/src/include/storage/dsm.h)

## 与主核 / AI 的关系


DSM 是并行工作进程等机制可复用的共享内存载体；AI 应区分逻辑生命周期管理（dsm.c）与 OS 共享段操作（dsm_impl.c），不应把 handle 当作地址或假设同址映射。

这是一个「带引用计数的资源目录」的典型实现：目录在共享内存里、句柄是随机数、释放靠最后一个引用、崩溃遗留靠启动时扫表。任何需要在多个进程间共享可创建可销毁对象的设计（比如并行任务的中间结果区）都可以照着它来：先有一个表，再有创建与映射，最后用引用计数定生死。

