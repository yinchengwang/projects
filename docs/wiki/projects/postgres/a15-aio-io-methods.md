---
project: postgres
feature: aio-io-methods
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/aio/aio.c
    symbols: [pgaio_io_acquire, pgaio_io_release]
  - path: src/backend/storage/aio/method_worker.c
    symbols: [pgaio_worker_submit]
  - path: src/backend/storage/aio/method_io_uring.c
    symbols: [pgaio_uring_check_capabilities, pgaio_uring_context_shmem_size]
---

# 异步 I/O 请求与执行后端

<figure class="wiki-viz" data-viz="postgres-a15-aio-io-methods" data-kind="flow-chart" data-title="异步 I/O 句柄与执行方法"></figure>

## 一句话职责



PostgreSQL AIO 为底层读写提供有界请求句柄与统一完成管理，再由可选执行方法提交或执行请求。

PostgreSQL AIO 为底层读写提供有界请求句柄与统一完成管理，再由可选执行方法提交或执行请求。它把「一个正在飞的 IO」变成一个带状态与回调的对象，调用方只管拿句柄、填请求、等完成。

PostgreSQL AIO 为底层读写提供有界请求句柄与统一完成管理，再由可选执行方法提交或执行请求。它把「一个正在飞的 IO」变成一个带状态与回调的对象，调用方只管拿句柄、填请求、等完成。

## 先讲个场景



一次全表扫描要走很多次读盘。如果每次 `read()` 都同步等结果，一个后端只能让一个盘请求在飞，内核也拿不到合并的机会。可你想「先发三个读，等第一个回来再处理」时，代码就必须记住哪些读还在路上 —— 马上会变成一堆状态标志和分支。
PostgreSQL 的 AIO 子系统把这件事收进了一个对象：`PgAioHandle`。调用方先 `pgaio_io_acquire()` 拿一个句柄，把「读哪个文件的哪个块」填进去，然后 `pgaio_io_start_readv()` 启动它。句柄的状态从「借出」到「定义」到「已暂存」到「已提交」再到「完成」，每一步都有明确的含义；谁都可以在它上面挂回调，被回调通知「做完了」。
这页讲的是这个句柄 API 与它背后的多个执行方法：`sync`（什么都不异步，只是换一套接口）、`worker`（把请求交给专用工作进程去做）、以及可选的 `io_uring`。重点是**请求如何被管理**，至于什么时候发、发多少，是 `ReadStream` 的活。

## 数据结构长什么样



### `PgAioHandle`

前五个字段都很小：`uint8 state`、`uint8 target`、`uint8 op`、`uint8 flags`（`PgAioHandleFlags` 位域）、`uint8 num_callbacks`，然后是两个各 4 元的数组 `callbacks[]` 与 `callbacks_data[]`（`PGAIO_HANDLE_MAX_CALLBACKS = 4`）。接着是 `uint8 handle_data_len`、`int32 owner_procno`、`int32 result`。后面是链表与引用：`dlist_node node`、`ResourceOwnerData *resowner`、`dlist_node resowner_node`、`uint64 generation`、`ConditionVariable cv`、`PgAioResult distilled_result`、`uint32 iovec_off`。

`node` 挂在哪个链表上由状态决定 —— 源码注释列得很清楚：IDLE 挂在本后端的 idle 链表；HANDED_OUT 与 DEFINED 不在链表里；STAGED 在 `staged_ios[]` 数组；SUBMITTED、COMPLETED_IO、COMPLETED_SHARED 在发起者的 `in_flight_ios` 上。

### `PgAioBackend` 与 `PgAioCtl`

共享控制结构 `PgAioCtl` 有 `backend_state` 数组（每个后端一份 `PgAioBackend`）、`iovecs` 与 `handle_data` 数组（按 `PgAioCtl` 统一分配，容量由 GUC 决定）、`io_handle_count` 与 `io_handles`。`PgAioBackend` 有：`io_handle_off`（在 `io_handles` 里的下标）、`idle_ios`、`handed_out_io`、`in_batchmode`、`num_staged_ios`、`staged_ios[PGAIO_SUBMIT_BATCH_SIZE]`（32）、`in_flight_ios`。

### 等待引用与生成号

`PgAioWaitRef{ uint32 aio_index; uint32 generation_upper; uint32 generation_lower; }` —— 可以跨进程传。之所以把 64 位 generation 拆成两半，注释说只是为了「不需要 int64 对齐」。每次句柄被复用 `generation` 加一，等待者拿自己的 `ref_generation` 与它比，不等就说明「我等的那个 IO 早就完了、座位也换人了」。

### 回调表与结果

`PgAioHandleCallbacks` 有四个槽：`stage`、`complete_shared`、`complete_local`、`report`。`PgAioResult` 只有 8 字节：`id` 6 位、`status` 3 位、`error_data` 23 位、`int32 result`；`PgAioReturn` 则把结果和 `PgAioTargetData`（重开文件所需的关系定位、块号、fork 号、是否临时、是否跳 fsync）打包起来。### 这些字段为什么这样排

句柄被设计成一个「小对象」：前五个字节都是单个状态与控制位，后面两个四元数组分别存回调编号与它们的参数。这种紧凑安排的原因是句柄的数量与并发量成正比 —— 每个后端固定分到若干，全都放在共享内存里，所以每个字节都要省着用。真正占地方的是链表节点与那个条件变量，它们让句柄可以被挂在队列上、被别人等待。

注释里有一段专门讲「它挂在哪个链表上取决于状态」：空闲的在每个后端的空闲链表里；被借出和刚定义好的不在任何链表上；已经暂存、等着提交的排在本后端那个固定长度的数组里；提交之后与完成之后的，都挂在发起者的在途链表中。这条对应关系是读这段代码时最值得先记住的东西，因为每个函数的开头基本都是先断言「此刻状态是什么、节点在哪」。

### 两层共享结构

共享控制块里放的是所有后端共用的东西：每个后端的状态数组、所有输入输出向量与句柄数据、以及全部句柄本身。每个后端的状态又包括它自己的空闲链表、借出指针、是否在批处理模式、以及暂存数组和待完成链表。这样分层的好处是：一个后端的空闲链表只由它自己动，不必加锁；而完成回调可能在别的后端发生，那时它只能碰共享的句柄与资源状态，碰不到发起者的本地链表 —— 这正是把那套回调拆成两半的原因。

## 机制是什么



通用层（`aio.c`）管理每后端的 I/O handle 生命周期、结果、回调、资源所有者与等待引用；I/O 调用经由缓冲管理、smgr、md、fd 等层传递 handle，最终由方法后端执行。方法是可替换的执行后端，不是上层读流策略：read stream 决定何时预取/合并，AIO 决定请求如何提交与完成。

worker 方法通过共享提交队列把可安全重开文件的操作交给专用 worker；队列满或不能安全转交的请求会同步执行。io_uring 方法使用 Linux io_uring。启用方法受构建、平台、内核/库能力及配置约束；不能从存在实现源码推断该后端在任意平台始终可用。AIO 也不保证每个请求都真正异步执行。

通用层（`aio.c`）管理每后端的 I/O handle 生命周期、结果、回调、资源所有者与等待引用；I/O 调用经由缓冲管理、smgr、md、fd 等层传递 handle，最终由方法后端执行。方法是可替换的执行后端，不是上层读流策略：read stream 决定何时预取/合并，AIO 决定请求如何提交与完成。

worker 方法通过共享提交队列把可安全重开文件的操作交给专用 worker；队列满或不能安全转交的请求会同步执行。io_uring 方法使用 Linux io_uring。启用方法受构建、平台、内核/库能力及配置约束；不能从存在实现源码推断该后端在任意平台始终可用。AIO 也不保证每个请求都真正异步执行。

所以 AIO 的保证只有三条：句柄有确定的所有者与状态、IO 的完成可以被观察到（回调或等待引用）、以及资源给出的上限是明确的。至于「快不快」，取决于选的方法与当时的负载。

通用层（`aio.c`）管理每后端的 I/O handle 生命周期、结果、回调、资源所有者与等待引用；I/O 调用经由缓冲管理、smgr、md、fd 等层传递 handle，最终由方法后端执行。方法是可替换的执行后端，不是上层读流策略：read stream 决定何时预取/合并，AIO 决定请求如何提交与完成。

worker 方法通过共享提交队列把可安全重开文件的操作交给专用 worker；队列满或不能安全转交的请求会同步执行。io_uring 方法使用 Linux io_uring。启用方法受构建、平台、内核/库能力及配置约束；不能从存在实现源码推断该后端在任意平台始终可用。AIO 也不保证每个请求都真正异步执行。

所以 AIO 的保证只有三条：句柄有确定的所有者与状态、IO 的完成可以被观察到（回调或等待引用）、以及资源给出的上限是明确的。至于「快不快」，取决于选的方法与当时的负载。

## 怎么实现的



`pgaio_io_acquire` 在当前后端空闲句柄不足时等待已有 I/O 释放；非阻塞版本可返回 NULL。每后端限制最多一个已借出但尚未提交/释放的 handle，以便等待在途操作完成后能够保证有句柄可用。未使用的已借 handle 必须 `pgaio_io_release`。start 接口把请求置为 staged，非批处理时可立即提交；进入 batch mode 时先暂存后统一提交。请求启动后调用者不再直接持有该 handle；可在启动前取得等待引用，并通过完成结果接口获知成功/错误。ResourceOwner 清理负责错误路径上的引用与资源回收。

worker 后端 `pgaio_worker_submit` 先准备 staged 请求，再在提交队列锁可得时逐项入队并唤醒空闲 worker。锁竞争或队列容量不足时，剩余请求改由当前进程同步执行。worker 执行本身也有同步执行条件（例如涉及本地引用、无法安全重开文件时），不是无条件异步。

io_uring 后端先探测内核/liburing 能否以用户提供内存初始化 ring；若支持则计算共享上下文和 ring 所需主共享内存，并初始化每进程 ring 上下文。该探测通过尝试创建 ring 判断能力；失败意味着不能采用该共享内存映射优化，并不等于 PostgreSQL AIO 整体不可用。后端仍需处理 ring 提交、完成及资源清理。

`pgaio_io_acquire` 在当前后端空闲句柄不足时等待已有 I/O 释放；非阻塞版本可返回 NULL。每后端限制最多一个已借出但尚未提交/释放的 handle，以便等待在途操作完成后能够保证有句柄可用。未使用的已借 handle 必须 `pgaio_io_release`。start 接口把请求置为 staged，非批处理时可立即提交；进入 batch mode 时先暂存后统一提交。请求启动后调用者不再直接持有该 handle；可在启动前取得等待引用，并通过完成结果接口获知成功/错误。ResourceOwner 清理负责错误路径上的引用与资源回收。

worker 后端 `pgaio_worker_submit` 先准备 staged 请求，再在提交队列锁可得时逐项入队并唤醒空闲 worker。锁竞争或队列容量不足时，剩余请求改由当前进程同步执行。worker 执行本身也有同步执行条件（例如涉及本地引用、无法安全重开文件时），不是无条件异步。

io_uring 后端先探测内核/liburing 能否以用户提供内存初始化 ring；若支持则计算共享上下文和 ring 所需主共享内存，并初始化每进程 ring 上下文。该探测通过尝试创建 ring 判断能力；失败意味着不能采用该共享内存映射优化，并不等于 PostgreSQL AIO 整体不可用。后端仍需处理 ring 提交、完成及资源清理。

状态机是这一层的骨架：IDLE → HANDED_OUT → DEFINED → STAGED → SUBMITTED → COMPLETED_IO → COMPLETED_SHARED → COMPLETED_LOCAL，每一步都由专门的函数做，并且都在禁止处理中断的状态下改 `state` 字节。

`pgaio_io_acquire` 在当前后端空闲句柄不足时等待已有 I/O 释放；非阻塞版本可返回 NULL。每后端限制最多一个已借出但尚未提交/释放的 handle，以便等待在途操作完成后能够保证有句柄可用。未使用的已借 handle 必须 `pgaio_io_release`。start 接口把请求置为 staged，非批处理时可立即提交；进入 batch mode 时先暂存后统一提交。请求启动后调用者不再直接持有该 handle；可在启动前取得等待引用，并通过完成结果接口获知成功/错误。ResourceOwner 清理负责错误路径上的引用与资源回收。

worker 后端 `pgaio_worker_submit` 先准备 staged 请求，再在提交队列锁可得时逐项入队并唤醒空闲 worker。锁竞争或队列容量不足时，剩余请求改由当前进程同步执行。worker 执行本身也有同步执行条件（例如涉及本地引用、无法安全重开文件时），不是无条件异步。

io_uring 后端先探测内核/liburing 能否以用户提供内存初始化 ring；若支持则计算共享上下文和 ring 所需主共享内存，并初始化每进程 ring 上下文。该探测通过尝试创建 ring 判断能力；失败意味着不能采用该共享内存映射优化，并不等于 PostgreSQL AIO 整体不可用。后端仍需处理 ring 提交、完成及资源清理。

状态机是这一层的骨架：IDLE → HANDED_OUT → DEFINED → STAGED → SUBMITTED → COMPLETED_IO → COMPLETED_SHARED → COMPLETED_LOCAL，每一步都由专门的函数做，并且都在禁止处理中断的状态下改 `state` 字节。

## 一次操作里数据怎么变



### 一次 `pgaio_io_acquire` → `start` → 完成

1. `pgaio_io_acquire_nb` 若 `num_staged_ios >= 32`，先 `pgaio_submit_staged()`。若 `handed_out_io` 非空直接 `elog(ERROR)`。`HOLD_INTERRUPTS()` 后从 `idle_ios` 弹一个，断言 `state == PGAIO_HS_IDLE`，`pgaio_io_update_state(ioh, PGAIO_HS_HANDED_OUT)`，记进 `handed_out_io`，按需 `pgaio_io_resowner_register`，设 `ret->result.status = PGAIO_RS_UNKNOWN`。空闲链表为空就返回 `NULL`；`pgaio_io_acquire` 则调 `pgaio_io_wait_for_free()` 再试。
2. 调用方填进 target（文件、块、fork）与 iovec，然后 `pgaio_io_start_readv` 之类走到 `pgaio_io_stage`：断言手里就是 `handed_out_io`，`HOLD_INTERRUPTS()`，置 `op`、清零 `result`，状态改 DEFINED，`handed_out_io = NULL`，跑 stage 回调，状态改 STAGED。
3. `pgaio_io_needs_synchronous_execution` 为真（`PGAIO_HF_SYNCHRONOUS` 或方法说不行）就 `pgaio_io_prepare_submit` + `pgaio_io_perform_synchronously`；否则塞进 `staged_ios[]`，`in_batchmode` 为假时立即 `pgaio_submit_staged()`。
4. 提交后 `state = SUBMITTED`，挂进 `in_flight_ios`。方法做完调 `pgaio_io_process_completion(ioh, result)`：置 COMPLETED_IO、跑 shared 回调、置 COMPLETED_SHARED、`ConditionVariableBroadcast`；若自己是发起者就 `pgaio_io_reclaim`。
5. 等待者走 `pgaio_wref_wait` → `pgaio_io_wait`：若 `generation` 变了直接返回；SUBMITTED 时先问方法的 `wait_one`；DEFINED/STAGED/COMPLETED_IO 就 `ConditionVariablePrepareToSleep` 后睡在 `ioh->cv` 上。

### 一次 worker 提交的退化

`pgaio_worker_submit` 先对每个 staged 调 `pgaio_io_prepare_submit`。然后 `LWLockConditionalAcquire(AioWorkerSubmissionQueueLock)`：拿到就逐个入队，队列满时把剩余部分记成 `synchronous_ios` 留给同步执行，并挑一个空闲 worker `pgaio_worker_wake`；拿不到锁就整个批次都同步执行。`pgaio_worker_needs_synchronous_execution` 的条件是：不是 postmaster 子进程、带 `PGAIO_HF_REFERENCES_LOCAL`（引用了本地内存）、或者 `pgaio_io_can_reopen` 为假（文件没法安全重开）。### 用一句话串起来

拿句柄这一步是「从空闲链表弹出一个，把它标成借出」；启动这一步是「把请求写进去、跑准备回调、排进暂存」；提交这一步是「交给某个执行方法，之后句柄在发起者的在途链表里躺着」；完成这一步是「结果写回、跑共享回调、置完成状态、广播条件变量」；回收这一步是「在发起者那边跑本地回调，把句柄放回空闲链表」。

### 为什么要带着编号等待

句柄是复用的。一个等待者手里握着一个旧引用，但它等的那次 IO 可能早已完成，句柄甚至已经被下一个请求拿去用了。这时如果还按句柄的当前状态去等，就会等错对象。所以每个等待引用上都记着一个版本号，句柄每次被复用就把版本号加一；等待者每次醒来先比版本号，不一致就直接认为「等的那件事已经结束」。这也解释了为什么等待函数在循环里反复检查状态：每一轮都可能发现句柄换人了。

## 边界与常见误解



- 以为 `io_method` 只有 worker 与 io_uring：还有 `sync`。sync 仍走 AIO 接口，只是所有 IO 都同步执行 —— 一套代码两种执行方式。
- 以为 AIO 保证真的异步：`PGAIO_HF_SYNCHRONOUS`、方法自己判定需要同步、worker 队列满或锁竞争、`io_method=sync`，都会让请求当场做完。
- 以为提交后还能用句柄：`start` 之后句柄就「被消费」了，要等用它得事先 `pgaio_io_get_wref()` 拿等待引用。
- 以为句柄值能一直当身份证：句柄会被复用，比较时必须同时带 `generation`；`pgaio_io_was_recycled` 就是干这个的。
- 以为每个后端可同时借出很多句柄：只有 `handed_out_io` 一个。超过就 `elog(ERROR, "API violation: Only one IO can be handed out")`。
- 以为 stage 回调在提交后跑：它在提交前（STAGED 之前）跑，用来准备资源；提交后只有 complete 与 report。
- 以为 `complete_local` 也在别的后端跑：它只在发起者回收句柄时执行；`complete_shared` 才可能在任意后端上跑（因此只能碰共享内存）。
- 以为 io_uring 总是可用：要构建时带 USE_LIBURING、非 EXEC_BACKEND、且内核/库能力探测通过；它还会探测能否用用户提供的内存初始化 ring，失败只是不能省映射，不代表 AIO 不可用。
- 以为 worker 是唯一执行方式：worker 只是默认；worker 数（io_min_workers / io_max_workers）、空闲超时、队列大小（io_worker_queue_size）都是可调的。

## 关键取舍



- **统一 handle API 与多个执行方法分层**：存储层不绑定 worker 或 io_uring；换成每个存储层直接调用 OS 异步 API，会让平台差异渗入缓冲/文件路径。
- **有限 handle 池与背压**：资源不足时等待或返回空；换成无限排队会把内存与内核请求压力转为不可控积压。
- **worker 队列退化同步执行**：保证队列竞争/满时仍能推进；换成只允许排队会增加失败分支或阻塞等待。
- **io_uring 用户内存能力探测**：减少每个 ring 的额外映射数量，但依赖较新的内核/库能力；不能把优化能力当作 AIO 正确性的前提。

- **统一 handle API 与多个执行方法分层**：存储层不绑定 worker 或 io_uring；换成每个存储层直接调用 OS 异步 API，会让平台差异渗入缓冲/文件路径。
- **有限 handle 池与背压**：资源不足时等待或返回空；换成无限排队会把内存与内核请求压力转为不可控积压。
- **worker 队列退化同步执行**：保证队列竞争/满时仍能推进；换成只允许排队会增加失败分支或阻塞等待。
- **io_uring 用户内存能力探测**：减少每个 ring 的额外映射数量，但依赖较新的内核/库能力；不能把优化能力当作 AIO 正确性的前提。
- **完成拆成 shared 与 local 两段**：shared 可以在任何后端跑（只碰共享内存），local 只在发起者回收时跑；代价是两段之间要经过条件变量与状态发布，换来的是「IO 能在任何地方完成，资源归还却只由主人做」。
- **每后端只许一个借出的句柄**：牺牲了一点自由度，换来「等待在途 IO 就一定能腾出句柄」的保证。

- **统一 handle API 与多个执行方法分层**：存储层不绑定 worker 或 io_uring；换成每个存储层直接调用 OS 异步 API，会让平台差异渗入缓冲/文件路径。
- **有限 handle 池与背压**：资源不足时等待或返回空；换成无限排队会把内存与内核请求压力转为不可控积压。
- **worker 队列退化同步执行**：保证队列竞争/满时仍能推进；换成只允许排队会增加失败分支或阻塞等待。
- **io_uring 用户内存能力探测**：减少每个 ring 的额外映射数量，但依赖较新的内核/库能力；不能把优化能力当作 AIO 正确性的前提。
- **完成拆成 shared 与 local 两段**：shared 可以在任何后端跑（只碰共享内存），local 只在发起者回收时跑；代价是两段之间要经过条件变量与状态发布，换来的是「IO 能在任何地方完成，资源归还却只由主人做」。
- **每后端只许一个借出的句柄**：牺牲了一点自由度，换来「等待在途 IO 就一定能腾出句柄」的保证。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/aio/aio.c` | `pgaio_io_acquire` / `pgaio_io_acquire_nb` | 取得有界 handle，资源紧张时等待或返回空 |
| `src/backend/storage/aio/aio.c` | `pgaio_io_release` | 归还未实际使用的 handle |
| `src/backend/storage/aio/method_worker.c` | `pgaio_worker_submit` | 提交到共享队列、唤醒 worker 或同步执行 |
| `src/backend/storage/aio/method_io_uring.c` | `pgaio_uring_check_capabilities` | 探测用户提供 ring 内存支持 |
| `src/backend/storage/aio/method_io_uring.c` | `pgaio_uring_context_shmem_size` | 计算 ring 上下文共享内存需求 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/aio/aio.c` | `pgaio_io_acquire` / `pgaio_io_acquire_nb` | 取一个空闲句柄，或等待/返回空 |
| `src/backend/storage/aio/aio.c` | `pgaio_io_stage` | 定稿请求、跑 stage 回调并暂存 |
| `src/backend/storage/aio/aio.c` | `pgaio_io_process_completion` | 跑 shared 回调并广播完成 |
| `src/backend/storage/aio/aio.c` | `pgaio_io_wait` | 等某个 generation 的 IO 完成 |
| `src/backend/storage/aio/method_worker.c` | `pgaio_worker_submit` | 入提交队列或退化为同步执行 |
| `src/backend/storage/aio/method_io_uring.c` | `pgaio_uring_check_capabilities` | 探测内核/库是否支持用户内存 ring |
| `src/include/storage/aio_internal.h` | `PgAioHandle` / `PgAioHandleState` | 句柄字段与九态状态机 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/aio/aio.c` | `pgaio_io_acquire` / `pgaio_io_acquire_nb` | 取一个空闲句柄，或等待/返回空 |
| `src/backend/storage/aio/aio.c` | `pgaio_io_stage` | 定稿请求、跑 stage 回调并暂存 |
| `src/backend/storage/aio/aio.c` | `pgaio_io_process_completion` | 跑 shared 回调并广播完成 |
| `src/backend/storage/aio/aio.c` | `pgaio_io_wait` | 等某个 generation 的 IO 完成 |
| `src/backend/storage/aio/method_worker.c` | `pgaio_worker_submit` | 入提交队列或退化为同步执行 |
| `src/backend/storage/aio/method_io_uring.c` | `pgaio_uring_check_capabilities` | 探测内核/库是否支持用户内存 ring |
| `src/include/storage/aio_internal.h` | `PgAioHandle` / `PgAioHandleState` | 句柄字段与九态状态机 |

## 参考



- [PostgreSQL 18 官方文档：异步 I/O 配置](https://www.postgresql.org/docs/18/runtime-config-resource.html#GUC-IO-METHOD)
- [PostgreSQL 18 官方文档：AIO 相关配置参数](https://www.postgresql.org/docs/18/runtime-config-resource.html)
- [Linux 内核文档：io_uring](https://man7.org/linux/man-pages/man7/io_uring.7.html)
- [PostgreSQL 源码：AIO 子系统说明](https://github.com/postgres/postgres/blob/master/src/backend/storage/aio/README.md)

- [PostgreSQL 18 官方文档：异步 I/O](https://www.postgresql.org/docs/18/runtime-config-resource.html#GUC-IO-METHOD)
- [PostgreSQL 18 官方文档：资源使用配置（I/O 并发）](https://www.postgresql.org/docs/18/runtime-config-resource.html)
- [PostgreSQL 源码：aio.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/aio/aio.c)
- [PostgreSQL 源码：aio README](https://github.com/postgres/postgres/blob/master/src/backend/storage/aio/README.md)

- [PostgreSQL 18 官方文档：异步 I/O](https://www.postgresql.org/docs/18/runtime-config-resource.html#GUC-IO-METHOD)
- [PostgreSQL 18 官方文档：资源使用配置（I/O 并发）](https://www.postgresql.org/docs/18/runtime-config-resource.html)
- [PostgreSQL 源码：aio.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/aio/aio.c)
- [PostgreSQL 源码：aio README](https://github.com/postgres/postgres/blob/master/src/backend/storage/aio/README.md)

## 与主核 / AI 的关系



AIO 是 PostgreSQL 存储读写路径的统一提交/完成基础设施，worker 与 io_uring 是后端实现选择。AI 需分别识别预取策略、请求句柄生命周期与具体执行后端，不能把“请求已提交”说成“已完成”，也不能断言所有路径都异步。

AIO 是把「异步操作」封装成有限句柄 + 状态机 + 完成回调的范例：谁都能挂回调翻译结果，但只有发起者做本地善后。这种「状态发布、两段完成」的模式在同进程/跨进程的异步系统里反复出现。它与上层 ReadStream 的分工也很清楚：一个管「什么时候要」，一个管「怎么去拿」。

AIO 是把「异步操作」封装成有限句柄 + 状态机 + 完成回调的范例：谁都能挂回调翻译结果，但只有发起者做本地善后。这种「状态发布、两段完成」的模式在同进程/跨进程的异步系统里反复出现。它与上层 ReadStream 的分工也很清楚：一个管「什么时候要」，一个管「怎么去拿」。

