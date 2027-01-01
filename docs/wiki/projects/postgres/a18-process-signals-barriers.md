---
project: postgres
feature: process-signals-barriers
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/ipc/procsignal.c
    symbols: [ProcSignalInit, SendProcSignal, EmitProcSignalBarrier]
---

# 进程信号与屏障

<figure class="wiki-viz" data-viz="postgres-a18-process-signals-barriers" data-kind="flow-chart" data-title="进程信号与全局屏障：ProcSignal 槽位与代数"></figure>

## 一句话职责



ProcSignal 将带原因标记的进程通知与可等待的全局状态屏障统一到共享进程槽机制中。

ProcSignal 将带原因标记的进程通知与可等待的全局状态屏障统一到共享进程槽机制中。每个进程在共享内存里有一格：一个 PID、一组原因标志位、一个「已吸收到第几代屏障」的计数。

ProcSignal 将带原因标记的进程通知与可等待的全局状态屏障统一到共享进程槽机制中。每个进程在共享内存里有一格：一个 PID、一组原因标志位、一个「已吸收到第几代屏障」的计数。

## 先讲个场景



后台进程之间常需要「请你停一下、更新点状态」：让所有后端释放已打开的文件句柄、让它们知道数据校验和的状态变了、让它们去处理一次缓存失效。发这些通知最直接的办法是送信号 —— 可信号是稀缺资源，而且信号处理器里能做的事受严格限制（不能分配内存、不能拿大部分锁）。
PostgreSQL 的办法是：**用同一个 SIGUSR1，把「为什么」放到共享内存里**。每个进程在共享内存里有一格，格子里有一组布尔标志，每种原因一位。发信号的人先在自己的标志位置上打个勾，再向目标发送信号；目标收到信号后，在处理器里逐位检查、清位、把对应的工作交给中断检查阶段的函数去做。
这套东西还承担「全局屏障」：有时发起者要确认「所有进程都已经注意到某个变化」，而不是仅仅「发出去了」。做法是把所有格子的某一位都置上，并把一个全局代数加一；每个进程吸收完这一位之后，就把自己的代数写成全局代数。发起者等所有人的代数追上来 —— 这就是一次确认。
这一页讲 `ProcSignal` 的槽位、发信号的路径、覆盖在它之上的屏障协议；顺带也讲同一个文件里的 `Barrier`（另一套「等待所有参与者到齐」的小工具，两者名字像但不是同一个东西）。

## 数据结构长什么样



### `ProcSignalSlot`

字段按声明顺序：`pg_atomic_uint32 pss_pid`、`int pss_cancel_key_len`、`uint8 pss_cancel_key[MAX_CANCEL_KEY_LENGTH]`、`volatile sig_atomic_t pss_signalFlags[NUM_PROCSIGNALS]`、`slock_t pss_mutex`、`pg_atomic_uint64 pss_barrierGeneration`、`pg_atomic_uint32 pss_barrierCheckMask`、`ConditionVariable pss_barrierCV`。

注释交代了哪些字段能被免锁读：`pss_pid` 可以不加锁读（找槽位时的初步筛选）；`pss_signalFlags` 用 `volatile sig_atomic_t` 就是为了让信号处理器能在不拿锁的情况下安全读它。屏障那三个字段「不受 pss_mutex 保护」—— 它们各自都是原子的。

### `struct ProcSignalHeader`

只有一个字段 `pg_atomic_uint64 psh_barrierGeneration`，后面紧跟 `ProcSignalSlot psh_slot[FLEXIBLE_ARRAY_MEMBER]`。整个头部是一块共享内存，在 `ProcSignalShmemInit` 里初始化：每个槽的 mutex、pid=0、每个 signal flag=false、**barrierGeneration = PG_UINT64_MAX**（空闲槽「看起来已吸收一切」）、checkMask=0、条件变量初始化。

### 槽位数量

`NumProcSignalSlots = MaxBackends + NUM_AUXILIARY_PROCS`。注释说这是按 ProgNumber 分配槽位：后端一个，每种辅助进程一个（假设同一种辅助进程最多一个，除了 IO worker）。

### 两个枚举

`ProcSignalReason` 有十项：CATCHUP_INTERRUPT、NOTIFY_INTERRUPT、PARALLEL_MESSAGE、WALSND_INIT_STOPPING、BARRIER、LOG_MEMORY_CONTEXT、PARALLEL_APPLY_MESSAGE、SLOTSYNC_MESSAGE、REPACK_MESSAGE、RECOVERY_CONFLICT。`ProcSignalBarrierType` 有六项：SMGRRELEASE、UPDATE_XLOG_LOGICAL_INFO、CHECKSUM_OFF、CHECKSUM_INPROGRESS_ON、CHECKSUM_INPROGRESS_OFF、CHECKSUM_ON。后者的枚举值直接用作位号（`1 << type`），所以屏障类型最多 32 种。

### 另一个 `Barrier`（barrier.c）

`Barrier{ slock_t mutex; int phase; int participants; int arrived; int elected; bool static_party; ConditionVariable condition_variable; }`。它不是 ProcSignal 的一部分：这是给「一组协作进程在某一点到齐后再继续」用的（并行查询里常见）。`participants` 是期望人数，`arrived` 是已到人数，`phase` 是阶段计数，`elected` 记「最后一个到的人」。### 一个槽位为什么既放信号又放屏障

同一个槽位里既有「原因标志位」又有「屏障代数」，是因为它们服务同一个目的：让别的进程能在不打断对方的前提下留下一条「你该看一下了」的消息。不同的只是要不要回执 —— 普通的通知只关心「对方某天会处理到」，而屏障要求「对方确实处理完了，而且我能知道」。所以普通通知用一组布尔位，屏障用一对单调递增的数（全局代数与本地已吸收代数）。

而且这两种东西的同步方式也刻意分了开：布尔位由自旋锁保护，因为会有读-改-写；而屏障的两个数都是原子量，不加锁 —— 因为加法与读取本身就具有原子语义，加锁反而会在「吸收屏障」这种可能较慢的路径上制造竞争。等待用的条件变量也是每槽一个，避免所有人抢同一个队列。

### 为什么每个进程都要占一格

因为要能被直接寻址。知道对方的进程编号，就能在数组里一次下标找到它的槽位，不用遍历也不用查哈希表。这个数组在共享内存里，长度在启动时就按「最大后端数加辅助进程数」算好。每个槽里的字段虽多，但每个进程只有一个槽，总开销可控。

槽位在进程退出时不会立刻清空，而是由退出回调负责两件事：把进程号写成零，让后来者能用这个槽；把已吸收的代数写成最大值，让任何正在等待这批进程的屏障立刻通过。这两步都在自旋锁下做，做完还会广播该槽的条件变量。

### Barrier 的字段为什么只用一把锁

`Barrier` 只有五个整数字段加一个条件变量和一把自旋锁，所有读写都在锁里。它与 ProcSignal 的不同之处在于参与者是「协作进程中的一小群」而不是所有后端，所以不需要无锁读；用得少，锁竞争也不成问题。真正要小心的是**相位**：它不是时间戳，而是「第几次到齐」的编号，参与者要靠它判断自己是不是等错了地方。

## 机制是什么



ProcSignal 是 PostgreSQL 进程间通知设施。共享槽按 ProcNumber 索引，登记目标 PID、若干信号原因标志和屏障代数；操作系统信号（主要是 SIGUSR1）负责唤醒目标，目标随后在安全的常规执行路径中处理共享标志。单次信号可合并，因此该设施传递的是“有某类工作待处理”的提示，而不是可靠计数队列。

屏障是更强的确认协议：调用方先使相关共享状态可见，再发布屏障类型；每个参与进程在安全路径中执行该类型预先定义的处理动作，并发布已吸收的 generation，调用方可等待所有参与者达到指定代数。它不是由调用方提供任意回调的机制，也不自动保证任意共享状态已处理；调用方须选择能覆盖目标状态的屏障类型。ProcSignal 不负责定义业务状态、不执行通用失效动作，也不是所有数据库锁或事务同步的通用替代品。

`ProcSignal` 给每个进程一个槽位，用同一个 `SIGUSR1` 携带「有事情要你注意」，具体原因写在槽位的标志位里。发信号者填位、发信号；接收者在信号处理器里清位并把活分派出去。所有槽位按 `ProcNumber` 索引，所以知道对方编号就能一步定位。

在它之上还叠了「全局屏障」：若发起者必须确认**所有**进程都注意到某个变化，就把所有槽的某一位都置上、把全局代数加一；每个进程吸收完后把「已吸收代数」追上去，发起者等它们追上来。屏障用来同步的是一类必须全体生效的全局配置变化（比如打开或关闭数据校验和、关闭所有已打开文件）。

同一个文件里的 `Barrier` 是另一码事：它让一组协作进程在某一点到齐后再一起往下走，可以让参与者静态或动态增减。

`ProcSignal` 给每个进程一个槽位，用同一个 `SIGUSR1` 携带「有事情要你注意」，具体原因写在槽位的标志位里。发信号者填位、发信号；接收者在信号处理器里清位并把活分派出去。所有槽位按 `ProcNumber` 索引，所以知道对方编号就能一步定位。

在它之上还叠了「全局屏障」：若发起者必须确认**所有**进程都注意到某个变化，就把所有槽的某一位都置上、把全局代数加一；每个进程吸收完后把「已吸收代数」追上去，发起者等它们追上来。屏障用来同步的是一类必须全体生效的全局配置变化（比如打开或关闭数据校验和、关闭所有已打开文件）。

同一个文件里的 `Barrier` 是另一码事：它让一组协作进程在某一点到齐后再一起往下走，可以让参与者静态或动态增减。

## 怎么实现的



共享内存中的 `ProcSignalHeader` 持有全局屏障代数和 `ProcSignalSlot` 数组。槽含原子 PID、取消密钥、受自旋锁保护的原因标志、屏障检查掩码、已确认代数及条件变量。`ProcSignalInit` 使用当前进程槽，清除遗留标志并登记 PID；设置 PID 与读取全局代数间使用内存屏障，避免新加入进程漏掉已经发布的屏障。退出回调清空 PID、把代数置为最大值以免等待者卡在已退出槽，并唤醒条件变量等待者。

`SendProcSignal` 可由 ProcNumber 快速定位，也可按 PID 搜索。它在槽锁下核对 PID 并置相应原因标志，再发送 SIGUSR1；同一原因短时间重复置位可能合并，失败时返回错误而不是保证投递。信号处理器只设置待处理状态，实际工作延迟到安全的中断处理路径。

`EmitProcSignalBarrier` 对所有槽发布指定类型检查位，递增全局 generation，再逐槽设置 barrier 原因并唤醒已登记进程。进程在 `ProcessProcSignalBarrier` 路径按该类型执行固定处理动作，并在动作完成后更新自身 `pss_barrierGeneration`、广播条件变量。`WaitForProcSignalBarrier` 逐槽等待目标 generation；它读取代数而非检查掩码，因为掩码会先于实际动作完成而清除。结束时再执行内存屏障，约束调用方之后的共享状态访问顺序。调用方必须确保屏障类型对应的固定动作正是所需处理步骤。

屏障可能中断所有后端，源码明确不适合高频调用。并发加入者因初始化时读取最新 generation 而可视为已具备此前可见状态；退出槽通过最大代数越过等待。屏障调用者需要负责在发出前发布状态，并确保对应类型的处理动作覆盖真正要同步的缓存或全局状态。

`ProcSignalInit` 写自己的 `pss_pid`（带写屏障），清掉残留标志，读取当前全局屏障代数作为自己的起点；退出时由 `CleanupProcSignalState` 清 PID 并把代数置成最大值（免得屏障等它）。`SendProcSignal` 在槽位自旋锁下设置 `pss_signalFlags[reason]` 再 `kill(pid, SIGUSR1)`；没有 `ProcNumber` 时线性扫槽。接收端的 `procsignal_sigusr1_handler` 逐位 `CheckProcSignal` 并调对应 `Handle...Interrupt`，最后 `SetLatch`。

屏障发送 `EmitProcSignalBarrier` 对全部槽 `fetch_or` 位并 `add_fetch` 代数，然后向每个活进程发 `PROCSIG_BARRIER`。接收路径被刻意削成两段：信号处理器只置 `ProcSignalBarrierPending`，真正的 `ProcessProcSignalBarrier` 在 `CHECK_FOR_INTERRUPTS` 里执行，因为 64 位原子操作在信号处理器里可能不安全。处理时先 `atomic_exchange` 取走并清空自己的位掩码；处理失败的位再补回去。

`WaitForProcSignalBarrier` 逐槽检查 `pss_barrierGeneration >= generation`，不满足就在该槽的 `pss_barrierCV` 上带超时地睡。每次超时打一条 LOG 让卡住可见。全部通过后 `pg_memory_barrier()` 再返回。

`BarrierArriveAndWait` 用自旋锁维护 `arrived` 与 `phase`，最后一个到达者推进相位并广播条件变量、返回真表示被选出做串行工作；其余人醒来返回假。`BarrierAttach` / `BarrierDetach` / `BarrierArriveAndDetach` 支持动态参与者，detach 时若只差自己就推进相位释放等待者。

`ProcSignalInit` 写自己的 `pss_pid`（带写屏障），清掉残留标志，读取当前全局屏障代数作为自己的起点；退出时由 `CleanupProcSignalState` 清 PID 并把代数置成最大值（免得屏障等它）。`SendProcSignal` 在槽位自旋锁下设置 `pss_signalFlags[reason]` 再 `kill(pid, SIGUSR1)`；没有 `ProcNumber` 时线性扫槽。接收端的 `procsignal_sigusr1_handler` 逐位 `CheckProcSignal` 并调对应 `Handle...Interrupt`，最后 `SetLatch`。

屏障发送 `EmitProcSignalBarrier` 对全部槽 `fetch_or` 位并 `add_fetch` 代数，然后向每个活进程发 `PROCSIG_BARRIER`。接收路径被刻意削成两段：信号处理器只置 `ProcSignalBarrierPending`，真正的 `ProcessProcSignalBarrier` 在 `CHECK_FOR_INTERRUPTS` 里执行，因为 64 位原子操作在信号处理器里可能不安全。处理时先 `atomic_exchange` 取走并清空自己的位掩码；处理失败的位再补回去。

`WaitForProcSignalBarrier` 逐槽检查 `pss_barrierGeneration >= generation`，不满足就在该槽的 `pss_barrierCV` 上带超时地睡。每次超时打一条 LOG 让卡住可见。全部通过后 `pg_memory_barrier()` 再返回。

`BarrierArriveAndWait` 用自旋锁维护 `arrived` 与 `phase`，最后一个到达者推进相位并广播条件变量、返回真表示被选出做串行工作；其余人醒来返回假。`BarrierAttach` / `BarrierDetach` / `BarrierArriveAndDetach` 支持动态参与者，detach 时若只差自己就推进相位释放等待者。

## 一次操作里数据怎么变



### 一次普通信号的往返

发送方 `SendProcSignal(pid, reason, procNumber)`：给了 `procNumber` 就直接取 `ProcSignal->psh_slot[procNumber]`，`SpinLockAcquire(&slot->pss_mutex)`，若 `pss_pid == pid` 就 `slot->pss_signalFlags[reason] = true`，放锁，`kill(pid, SIGUSR1)`。没给 procNumber 就从 `NumProcSignalSlots - 1` 往前线性扫，用 `pg_atomic_read_u32(&slot->pss_pid) == pid` 找到候选再加锁复核。目标进程在 `procsignal_sigusr1_handler` 里对每个原因调 `CheckProcSignal(reason)`：该位为真就清零并返回真，然后调对应的 `Handle...Interrupt`；最后 `SetLatch(MyLatch)`。

### 一次屏障的全程

1. 发起者 `EmitProcSignalBarrier(type)`：对所有槽 `pg_atomic_fetch_or_u32(&slot->pss_barrierCheckMask, 1 << type)`，再 `pg_atomic_add_fetch_u64(&ProcSignal->psh_barrierGeneration, 1)` 得到 `generation`，然后循环各槽（`pss_pid != 0`）设 `PROCSIG_BARRIER` 并 `kill`。
2. 各进程收到 SIGUSR1，`HandleProcSignalBarrierInterrupt` 只是置两个置位变量（`InterruptPending`、`ProcSignalBarrierPending`）。真正处理在 `CHECK_FOR_INTERRUPTS` 里调 `ProcessProcSignalBarrier()`。
3. 它先比 `local_gen` 与 `shared_gen`，相等就返回；否则 `pg_atomic_exchange_u32(&MyProcSignalSlot->pss_barrierCheckMask, 0)` 取走并清空掩码，在 `PG_TRY` 里逐类型调用处理函数（`ProcessBarrierSmgrRelease`、`AbsorbDataChecksumsBarrier` 等）。
4. 若某类没吸收成功（返回假）或抛错，`ResetProcSignalBarrierBits(flags)` 把位补回并重设 `ProcSignalBarrierPending`，然后提前返回 —— 下次再试。
5. 全部成功：`pg_atomic_write_u64(&MyProcSignalSlot->pss_barrierGeneration, shared_gen)`，然后 `ConditionVariableBroadcast(&MyProcSignalSlot->pss_barrierCV)`。
6. `WaitForProcSignalBarrier(generation)` 用 `ConditionVariableTimedSleep(&slot->pss_barrierCV, 5000, WAIT_EVENT_PROC_SIGNAL_BARRIER)` 逐槽等待（超时就 LOG 一句），最后 `pg_memory_barrier()`。

### 一次 `BarrierArriveAndWait`

`BarrierArriveAndWait` 在 mutex 下 `++arrived`；若 `arrived == participants`，就 `arrived = 0`、`phase = next_phase`、`elected = next_phase`，放锁后 `ConditionVariableBroadcast` 并返回 **true**（我是被选出的那个）。其他人 `ConditionVariablePrepareToSleep`，循环检查 `barrier->phase == next_phase`，等到就返回 false。如果相位是因为别人 detach 而推进的，那么醒来的人里会有一个被选为 elected。### 一次「等待别人到齐」

到齐型屏障的每次调用是这样一个循环：先在锁下把自己计进已到人数；如果这个数正好等于期望人数，说明自己是最后一个，就把已到数清零、把相位加一、记下自己是这一相的当选者，然后放锁去广播条件变量，返回真。如果不是最后一个，就先注册「准备在条件变量上睡」，再在循环里反复检查：相位是否已经变成了下一相？变了就跳出；没变就睡。醒来后继续检查。这里用的是「准备睡 — 检查 — 睡」的固定顺序，不是「先检查再准备睡」，因为后者会漏掉在自己检查与睡下之间发生的广播。

在这个模型里，「最后一个到的人」天然是当选者，因为它是唯一一个不需要睡的人，可以立刻去干那段必须串行的活；而如果相位是因为有人中途退出而推进的，那么被叫醒的一群人里会再选出一个来接手。这个规则写在了代码的注释里，也是返回值的含义。

### 一次「退出但不再等」

还有一种参与者走了但不想等别人的情况：它把「到达」与「脱离」合在一起，在锁下把自己从参与者里减掉；如果这一减让「已到人数」正好赶上「剩余参与人数」，那它就得负责把相位推进并叫醒其他还在睡的人，而它自己不再回来。这样即使有人中途退出，留下的人也不会永远等下去。

## 边界与常见误解



- 以为信号里带着「原因」：信号本身不带参数，原因在共享内存的标志位上；处理器里逐位读。
- 以为同一种原因不会被丢：会。`pss_signalFlags` 是布尔位，同一原因连发两次、中间没处理，目标只看到一次。源码注释明确接受了这一点。
- 以为处理器里就干完了活：它只做最少的事（置位、清位、转调 Handle 函数）；屏障的处理尤其要延到 `CHECK_FOR_INTERRUPTS`。
- 以为 `WaitForProcSignalBarrier` 在等「对方回话」：等的是对方 `pss_barrierGeneration` 追上目标值。
- 以为退出中的进程会让屏障永远卡住：退出时把 `pss_barrierGeneration` 写成 `PG_UINT64_MAX`，没人会等它。
- 以为 `SendProcSignal` 与 `ProcSendSignal` 是一回事：名字相近但来源不同 —— 后者是基于 PGPROC 的 latch 唤醒（见 `proc.c`），前者是这个槽位机制。
- 以为 `Barrier`（barrier.c）和 `ProcSignalBarrier` 是同一个东西：前者是一组进程「到齐再继续」的同步点，后者是「所有后端都注意到某事」的确认协议。
- 以为 `BarrierAttach` 之后就能直接等：动态屏障要先读它返回的 phase，对上当前阶段才能走码，漏了会在半路等错阶段。
- 以为 `pss_barrierCheckMask` 可以无锁读：等待旗要看 `pss_barrierGeneration`，因为位在真正吸收之前就被清了，只有代数是在吸收之后才更新。

## 关键取舍



原因位图加进程信号避免为每种事件维护独立消息队列，且可以自然合并重复通知；代价是接收端必须能从共享状态判断要做什么，不能依赖通知次数。若改为每次事件都写入可靠队列，事件顺序与计数更明确，却需要队列容量、背压和回收协议。屏障代数为“所有进程已观察状态”提供确认，但广播与等待成本随进程数增长，因此只适用于不频繁的全局协调。

- **一个 SIGUSR1 复用多种原因**：省信号，代价是同一原因可能被合并（布尔位）且处理器要逐位检查。
- **原因放共享内存而不是信号参数**：信号 API 本来也不能带参数，而且标志位能并发多个原因；协价是每条原因要给每个进程一个槽位。
- **按 ProcNumber 索引槽位**：发信号 O(1)；代价是槽位数按最大进程数静态分配，且不给编号时退化为线性扫。
- **屏障代数而不是确认应答**：发起者只读每个槽一个单调计数；代价是要等到「代数追上」，且代数的读必须无锁。
- **吸收失败可重试**：先把位置为 0 再处理，失败补回；换成「先处理再清位」会丢掉并发到来的下一次屏障。
- **信号处理器只置位**：重活留给中断检查；代价是通知与处理之间有一段延迟，屏障不能立即生效。
- **真正的工作可被 ERROR 打断**：`ProcessProcSignalBarrier` 用 `PG_TRY` 捕获后把位补回，再重新抛出 —— 能让未吸收的屏障不致丢失。

- **一个 SIGUSR1 复用多种原因**：省信号，代价是同一原因可能被合并（布尔位）且处理器要逐位检查。
- **原因放共享内存而不是信号参数**：信号 API 本来也不能带参数，而且标志位能并发多个原因；协价是每条原因要给每个进程一个槽位。
- **按 ProcNumber 索引槽位**：发信号 O(1)；代价是槽位数按最大进程数静态分配，且不给编号时退化为线性扫。
- **屏障代数而不是确认应答**：发起者只读每个槽一个单调计数；代价是要等到「代数追上」，且代数的读必须无锁。
- **吸收失败可重试**：先把位置为 0 再处理，失败补回；换成「先处理再清位」会丢掉并发到来的下一次屏障。
- **信号处理器只置位**：重活留给中断检查；代价是通知与处理之间有一段延迟，屏障不能立即生效。
- **真正的工作可被 ERROR 打断**：`ProcessProcSignalBarrier` 用 `PG_TRY` 捕获后把位补回，再重新抛出 —— 能让未吸收的屏障不致丢失。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/procsignal.c` | `ProcSignalInit` | 注册当前进程槽及初始屏障状态 |
| `src/backend/storage/ipc/procsignal.c` | `SendProcSignal` | 设置原因标志并唤醒指定进程 |
| `src/backend/storage/ipc/procsignal.c` | `EmitProcSignalBarrier` | 发布检查类型、代数并广播 |
| `src/backend/storage/ipc/procsignal.c` | `WaitForProcSignalBarrier`、`ProcessProcSignalBarrier` | 等待确认及在安全上下文吸收屏障 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/procsignal.c` | `ProcSignalInit` | 在槽位登记自身并设置屏障代数起点 |
| `src/backend/storage/ipc/procsignal.c` | `SendProcSignal` | 置位并发送 SIGUSR1 |
| `src/backend/storage/ipc/procsignal.c` | `EmitProcSignalBarrier` | 对所有槽置位、推进代数并通知 |
| `src/backend/storage/ipc/procsignal.c` | `ProcessProcSignalBarrier` | 在中断检查中吸收屏障 |
| `src/backend/storage/ipc/procsignal.c` | `procsignal_sigusr1_handler` | SIGUSR1 处理器，按原因分派 |
| `src/backend/storage/ipc/procsignal.c` | `WaitForProcSignalBarrier` | 逐槽等待屏障代数追上 |
| `src/backend/storage/ipc/barrier.c` | `BarrierArriveAndWait` | 协作进程的到齐同步点 |
| `src/include/storage/procsignal.h` | `ProcSignalReason` | 信号原因枚举 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/procsignal.c` | `ProcSignalInit` | 在槽位登记自身并设置屏障代数起点 |
| `src/backend/storage/ipc/procsignal.c` | `SendProcSignal` | 置位并发送 SIGUSR1 |
| `src/backend/storage/ipc/procsignal.c` | `EmitProcSignalBarrier` | 对所有槽置位、推进代数并通知 |
| `src/backend/storage/ipc/procsignal.c` | `ProcessProcSignalBarrier` | 在中断检查中吸收屏障 |
| `src/backend/storage/ipc/procsignal.c` | `procsignal_sigusr1_handler` | SIGUSR1 处理器，按原因分派 |
| `src/backend/storage/ipc/procsignal.c` | `WaitForProcSignalBarrier` | 逐槽等待屏障代数追上 |
| `src/backend/storage/ipc/barrier.c` | `BarrierArriveAndWait` | 协作进程的到齐同步点 |
| `src/include/storage/procsignal.h` | `ProcSignalReason` | 信号原因枚举 |

## 参考



- [PostgreSQL 源码 API 文档：ProcSignal 实现](https://doxygen.postgresql.org/procsignal_8c.html)
- [PostgreSQL 官方文档：后台进程](https://www.postgresql.org/docs/current/bgworker.html)

- [PostgreSQL 源码：procsignal.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/procsignal.c)
- [PostgreSQL 源码：procsignal.h](https://github.com/postgres/postgres/blob/master/src/include/storage/procsignal.h)
- [PostgreSQL 源码：barrier.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/barrier.c)
- [PostgreSQL 官方文档：数据校验和](https://www.postgresql.org/docs/current/app-initdb.html)

- [PostgreSQL 源码：procsignal.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/procsignal.c)
- [PostgreSQL 源码：procsignal.h](https://github.com/postgres/postgres/blob/master/src/include/storage/procsignal.h)
- [PostgreSQL 源码：barrier.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/barrier.c)
- [PostgreSQL 官方文档：数据校验和](https://www.postgresql.org/docs/current/app-initdb.html)
- [PostgreSQL 官方文档：资源使用配置](https://www.postgresql.org/docs/current/runtime-config-resource.html)
- [PostgreSQL 源码：barrier.h](https://github.com/postgres/postgres/blob/master/src/include/storage/barrier.h)

## 与主核 / AI 的关系



屏障使主核能在某些全局状态变更后确认参与进程已经执行对应处理，但屏障协议本身不解释某种状态的语义。AI 应区分操作系统唤醒、原因标志和业务处理完成三个阶段，也不能把普通 ProcSignal 当作确认式消息。

ProcSignal 是「低带宽通知 + 共享状态标志」的标准做法：信号只负责戳一下，信息放在共享内存里读。屏障版还展示了一个可复用的模式：用一个单调计数代替回话通道 —— 想要知道「所有人都看到了」，只要所有人都把自己的游标推到同一个位置。

ProcSignal 是「低带宽通知 + 共享状态标志」的标准做法：信号只负责戳一下，信息放在共享内存里读。屏障版还展示了一个可复用的模式：用一个单调计数代替回话通道 —— 想要知道「所有人都看到了」，只要所有人都把自己的游标推到同一个位置。

