---
project: vald
feature: backup-hook-lifecycle
title: "backup 钩子生命周期：前置可替换上下文并拦住整次备份，后置只在对象提交成功后运行"
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/sidecar/service/observer/hook.go
    symbols: [BackupInfo, Hook, BeforeProcess, AfterProcess]
  - path: pkg/agent/sidecar/service/observer/observer.go
    symbols: [observer, backup]
  - path: internal/observability/metrics/agent/sidecar/sidecar.go
    symbols: [MetricsHook, sidecarMetrics, BeforeProcess, AfterProcess]
---

# backup 钩子生命周期

## 先讲个场景

备份一个正在被 agent 写入的索引目录，不是“把文件打进 tar 再传出去”这么单一。运维侧还想知道：上一次备份究竟传了多少字节？上传用了多久？完成了多少次？若是按存储桶与文件名分开统计，滚动发布之后能逐一核对每个索引最近的备份是否成功。这类记账如果混进 tar 管道，会把统计逻辑和容错逻辑缠在一起；如果等备份返回之后再读，又容易把失败的上传算进去。vald 的做法是把这类横切关注点定义为 `Hook` 接口，由 observer 在一次 `backup` 的开头与结尾按顺序调用，让扩展方在打包前准备、在打包后收尾。本页要讲清楚两个方法的入参、返回值与时机差别：前置钩子拿到的是尚未开始的时间戳和空的字节数，后置钩子拿到的是已提交对象之后的完整结果，却再也改不了上下文。理解这一点，就知道为什么两类失败的处理不一样，也就能预判自己写的钩子出错时会把系统带到哪一步。

## 一句话职责

`Hook` 是一对扩展点：`BeforeProcess(ctx, info) (context.Context, error)` 在一次备份真正开始前被逐个调用，返回的新上下文沿用到整次备份，返回错误则整次备份立即中止；`AfterProcess(ctx, info) error` 只在对象写入器成功关闭之后被调用，用于观察结果与事后记账，返回错误会让 `backup` 返回错误，但对象已提交。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f64-hook-sequence" data-kind="sequence-diagram" data-title="BeforeProcess 换上下文 → 打包上传 → Close 提交 → AfterProcess；后置钩子在大功告成之后"></figure>

`observer.backup(ctx)` 的骨架分成三段。第一段是构造 `BackupInfo`：`StorageInfo` 取自 `o.storage.StorageInfo()`，`StartTime` 置为 `time.Now()`，其余字段（`EndTime`、`Bytes`）保持零值。随后遍历 `o.hooks` 调 `BeforeProcess`：每个钩子返回的上下文成为下一个钩子的入参，也绑给后续的 `tar`、`io.Copy` 与存储写入器；任何一个钩子返回非 nil 错误，`backup` 直接返回，后面的钩子、建流、上传一概不发生。第一段只到钩子循环为止，`trace.StartSpan` 是在循环之后才开始的，所以前置钩子里的动作不在这个 span 之内。

第二段是真正的备份主体：取目录、在走目录前后各 `os.Stat` 一次元数据、建 `io.Pipe`、拿 `storage.Writer(wctx)`、起 goroutine 用 `tar.Writer` 走目录写入管道、主协程把读端 `io.Copy` 进存储写入器并记下字节数，最后 `wg.Wait()`、比对两次 metadata、`sw.Close()` 提交上传。这一段的 `ctx` 就是钩子循环传下来的上下文。

第三段在 `sw.Close()` 成功之后：设置 `bi.EndTime = time.Now()`，再遍历 `o.hooks` 调 `AfterProcess(ctx, bi)`。任何一个后置钩子返回错误，`backup` 直接返回该错误；但此时 `swClosed` 已经是 true，defer 里的清理看到它就不再重复 `Close`，对象已经提交。全部成功后 `backup` 记录“finished to backup directory”并返回 nil。

## 数据结构长什么样

`BackupInfo` 是一个嵌入了 `*storage.StorageInfo` 指针的结构体，自带 `StartTime time.Time`、`EndTime time.Time` 与 `Bytes int64` 三个字段。`StorageInfo` 提供 `Type`、`BucketName`、`Filename` 等存储侧描述（也含上下文与压缩相关的信息），因为嵌入的是指针，钩子读到的就是 `o.storage.StorageInfo()` 返回的那份对象上的值；但钩子在 `BeforeProcess` 阶段修改嵌入字段不会影响存储侧真正使用的配置，它只是同一次回调里的一份描述。`StartTime` 在钩子调用前写入，`EndTime` 在 `sw.Close()` 成功后写入，`Bytes` 是 `io.Copy(sw, prr)` 的返回值 —— 即从管道读到并写进存储写入器的字节数，也就是经过压缩或编码之后的字节数，而不是原始 tar 的长度。`io.Copy` 失败时 `Bytes` 可能只记录部分写入的字节，但那条路径不会走到后置钩子。

`Hook` 接口只有两个方法，签名不对称是刻意的：`BeforeProcess` 返回 `(context.Context, error)`，允许把上下文换掉；`AfterProcess` 只返回 `error`，不能在事后替换上下文。`observer` 结构体持有 `hooks []Hook`，来自 `New` 时传入的 `WithHooks(hooks ...Hook)` 选项，该选项把传入的钩子追加到切片里，传 nil 则什么也不做；追加的先后就是两个循环里的执行顺序。内建的 `sidecarMetrics` 定义在 `internal/observability/metrics/agent/sidecar/sidecar.go`，它同时实现 `metrics.Metric` 与 `observer.Hook`（`MetricsHook` 接口）：其 `BeforeProcess` 直接返回 `ctx, nil`；`AfterProcess` 加锁把 `info` 指针存进自身的字段，非 nil 时初始化 `uploads` 映射并以 `uploadKey{Type, BucketName, Filename}` 把计数加一。注意它保存的是 `BackupInfo` 指针本身而不是副本 —— 这一点目前无害，因为指针指向的 `bi` 在调用后再不被写入，但若将来在前置阶段复用同一个 `BackupInfo` 就会出问题。测试替身 `recordHook` 只有一个 `after int` 字段：`BeforeProcess` 原样返回 `ctx, nil`（忽略传入的 `BackupInfo`），`AfterProcess` 把 `after` 加一 —— 它不是生产代码，专门用来断言后置钩子被调用了零次还是一次。

把两边的字段并排放，可以看清一份备份信息的生命周期。`StartTime`、`EndTime` 与 `Bytes` 都是值类型，写入后不再改变；真正会变的是这三个字段从零值走向有效值。嵌入的 `*storage.StorageInfo` 是存储侧结构的指针，钩子通过它读 `Type`、`BucketName`、`Filename` 来给指标打标签、给日志加字段，这些字段在一次备份内是稳定的。metrics 钩子自己的 `sidecarMetrics` 结构体才是真正跨备份存活的数据：一个互斥锁 `mu`、一个最近一次的 `info` 指针、一张以三元组为键的累计表 `uploads`，外加三个预先填好的属性键名。每个备份成功都会把新的指针换进 `info`，而 `uploads` 只增不减；采集回调到来时先锁住、读表、读 `info` 并清空，再解锁，因此读写两侧始终在锁内。`uploadKey` 是三个字符串的结构体，直接按值做 map 的键，不需要再拼接分隔符，也就避免了文件名里含分隔符时发生键冲突。测试侧的 `recordHook` 只有一个 `after int` 计数器，不保留信息也不加锁，因为测试只在单个备份调用返回后读它。

## 怎么实现的

### 两个循环、两种失败出口

`backup` 里有两个独立的 `for _, hook := range o.hooks` 循环，分别位于函数开头与 `sw.Close()` 之后。前置循环出错即 `return err`；后置循环出错同样 `return err`，但两者发生时系统状态完全不同：前置失败时连 `io.Pipe` 与存储写入器都还没建，后置失败时对象已经提交且 `bi` 已填满。源码用 `swClosed` 布尔量区分“成功路径已自己关闭并检查过”与“失败路径留给 defer 兜底”：成功路径在统计钩子之前就把 `swClosed` 置为 true 并调用 `sw.Close()`，此后 defer 看到 true 直接返回；失败路径上它保持 false，defer 先 `cancel()` 存储写入器的子上下文再 `sw.Close()`，并只记录关闭错误、不覆盖原始返回值。前置失败发生在 `sw` 创建之前，此时 defer 还没挂上，所以什么也不会关闭。需要留意的是，后置钩子执行期间仍在这个 defer 的覆盖范围内，若它 panic，defer 会照常运行，但 `swClosed` 已是 true，不会再重复关闭写入器。

### 上下文如何贯穿整次备份

`BeforeProcess` 的返回值被赋回 `ctx`，于是后续所有用到 `ctx` 的地方都拿到它：`context.WithCancel(ctx)` 生成存储写入器的 `wctx`，`trace.StartSpan(ctx, ...)` 挂在它之下，walk 回调里检查 `ctx.Done()`，文件读取与管道读端包装器用 `NewReaderWithContext(ctx, ...)`。换言之，前置钩子可以通过返回一个带值或带期限的上下文来影响整个备份；但 `wctx` 是 `ctx` 的子上下文，`defer cancel()` 只取消 `wctx`，不会反过来取消外层的 `ctx`。

### 后置钩子看到的对象状态

`sw.Close()` 的返回值被检查：若关闭失败，`backup` 直接 `return err`，后置钩子不会执行。这意味着 `AfterProcess` 被调用时，S3 或 gocloud 的写入器已成功完成最终请求，对象已提交。`bi.Bytes` 在此之前已由 `io.Copy` 写入，`bi.EndTime` 紧挨着钩子循环之前写入，所以后置钩子读到的是完整的四项信息：存储描述、开始时间、结束时间、字节数。源码注释把 `sw.Close()` 放在成功钩子之前讲得很直白：关闭存储写入器才是上传的定稿动作，例如 S3 的多段上传在这一步完成，所以它的错误必须在任何成功钩子之前检查。测试 `TestObserver_backup_closeError` 正是钉住这一条：构造一个关闭时返回错误的写入器，断言 `backup` 返回该错误、`recordHook.after` 为 0，且写入器恰好被关闭一次；关闭成功的对照组则断言错误为 nil、`after` 为 1。

### 内建的 metrics 钩子

`sidecarMetrics` 是唯一随 sidecar 装配的 `Hook`：`usecase/sidecar/sidecar.go` 里 `metricsHook = metrics.New()`，再经 `observer.WithHooks(metricsHook)` 注入。它只在 `AfterProcess` 做事：持锁保存 `info`，以存储类型、桶名、文件名为键把 `uploads` 计数加一。这些数据并不在 `AfterProcess` 里直接上报，而是由构造指标时注册的异步回调 `RegisterCallback` 在采集时读出：先按 `uploads` 映射逐键 `ObserveInt64(uploadTotal, n, ...)` 报告累计成功上传次数，再把 `sm.info` 的 `Bytes` 报为 `uploadBytes`，用 `EndTime.Sub(StartTime)` 换算成毫秒报为 `uploadLatency`，最后把 `sm.info` 置 nil，表示这份延迟与字节数只报一次、下次备份成功后再更新。指标名称常量是 `UploadTotalMetricsName`（`agent_sidecar_completed_upload_total`）、`UploadBytesMetricsName`（`agent_sidecar_upload_bytes`）与 `UploadLatencyMetricsName`（`agent_sidecar_upload_latency`），三个属性键由 `New` 填成 `agent_sidecar_storage_type`、`agent_sidecar_bucket_name` 与 `agent_sidecar_filename`。这个累计计数是单调递增的：注释明确说明可观测计数器必须报告累计总数，而不是每次上传报 1；而字节数与延迟则是“最近一次成功备份”的快照，这两类指标语义不同，不能混在一起读。

### 测试如何钉住时机

observer 的测试并不走公开的 `New`，而是直接构造 `observer{eg, dir, metadataPath, storage, hooks: []Hook{h}}` 后调用 `o.backup(egctx)`，用 `recordHook` 的 `after` 计数核对后置钩子是否被调用。`TestObserver_backup_closeError` 断言关闭写入器出错时 `after` 为 0、成功时为 1；`TestObserver_backup_abortOnFailure`、`TestObserver_backup_tarCloseError`、`TestObserver_backup_metadataChangedAborts`、`TestObserver_backup_failureNotGroupError` 与 `TestObserver_backup_saveInProgress` 覆盖了中途失败的各条路径，它们共同隐含的约定是：这些失败都不触发后置钩子，也不把错误返回给进程级 errgroup；`TestObserver_backup_originLayout` 验证 origin 布局下成功时 `after` 为 1。所以测试层面钉住的只有一条硬断言：后置钩子的调用次数只在前置钩子成功且上传完成之后增加。测试文件里另有 `signalHook`，它在前置阶段发信号，用于关停等待的测试，不属于生产实现。

### 为什么要允许钩子替换上下文

一个合理的追问是：为什么 `BeforeProcess` 要返回新的 `context.Context`，而不是只给钩子一个 `error`？答案回到它在 `backup` 里的位置。钩子循环之前只构造了 `BackupInfo`，循环之后才把 `ctx` 用于 `context.WithCancel`、span、管道读端与 tar 走目录。若扩展方希望给这次上传附带一个更短的期限，或者带入一段与请求相关的追踪信息，唯一干净的插入点就是这里：把新上下文交回 `backup`，后续所有派生上下文都自然继承。反过来，若钩子在返回 `error` 时一并取消了自己传入的上下文，由于 `backup` 会直接返回，外层也只会看到钩子返回的那个错误，取消本身没有额外效果。这就是签名允许多一个返回值、同时错误路径保持简单的取舍。

### 新增一个钩子要遵守的约定

新增一种 `Hook` 实现时，至少要遵守四条约定。第一，`BeforeProcess` 必须是幂等或短小的：它会在真正备份之前执行，若抛错则本次备份不会开始、文件不会被读、对象不会被写。第二，若它想让上下文起作用，就要把新的 `context.Context` 作为第一个返回值交给调用方，而不是修改原来那个；`ctx` 本身是不可变的。第三，`AfterProcess` 必须假设对象已经提交，不得尝试回滚或依赖 `BackupInfo` 里的字节数精确等于本地 tar 的大小，因为 `Bytes` 记的是写入存储写入器的字节数，压缩之后通常更小。第四，不要在后置阶段启动与上传耦合的长任务或阻塞调用，后置循环是串行的，某一个钩子慢会推迟整次 `backup` 的返回与埋点。内置 metrics 钩子之所以轻，是因为它只做一次加锁与一次加一；真正的指标聚合交给了采集时的回调。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f64-hook-failures" data-kind="flow-chart" data-title="三类失败三种出口：前置钩子失败整次备份不开始；备份失败后置钩子不跑；后置失败时对象已提交"></figure>

<figure class="wiki-viz" data-viz="vald-f64-hook-capability-matrix" data-kind="matrix-grid" data-title="两个钩子各自能做什么：前置改上下文，后置读结果，生产指标钩子只用了后置"></figure>

一次成功的备份，`BackupInfo` 的变化是：构造时只有 `StartTime` 与存储描述，`EndTime` 为零值、`Bytes` 为零；前置钩子看到的就是这样一份，可以读 `StartTime`、可以替换上下文，但它做不到修改上传目标；随后 tar 管道把目录内容变成字节流，`io.Copy` 把从管道读到并写进存储写入器的字节数写进 `Bytes`；`wg.Wait()` 与 metadata 复核通过后 `sw.Close()` 提交；`EndTime` 被写入；后置钩子读到四个字段都有值，metrics 钩子把这份信息记进 `uploads` 计数。整次结束后 `backup` 返回 nil。随后某次指标采集回调会把累计次数报出来，并把字节数与延迟读走、把 `info` 清空 —— 所以下一次采集如果没有新的成功备份，字节数与延迟两项不会再出现在输出里，而累计次数依旧存在。这一“读一次即清”的细节决定了 `uploadBytes` 与 `uploadLatency` 在 scrape 间隔内有值、备份失败之后会保留上一次成功的值直到被读走。

一次前置钩子失败的备份：钩子循环中的某个钩子返回错误，`backup` 带着该错误返回，`Bytes` 与 `EndTime` 都还是零，没有对象产生，也不会有任何 post-backup 统计变化。若钩子切片里还有后续钩子，它们既不会执行前置也不会执行后置；若先前某个钩子的前置已经执行，它同样收不到后置 —— 两个循环的短路规则一致，但前置成功不保证后置一定会来。一次备份主体失败（文件读取错误、metadata 复核变更、`sw.Close()` 失败等）：错误同样从 `backup` 返回，后置钩子不被调用，defer 会先 `cancel()` 再 `sw.Close()` 以阻止部分对象提交，写入器只关闭一次；由于没有成功的后置，`uploadBytes` 与 `uploadLatency` 保留上一次成功备份的数值，`uploadTotal` 不变。一次后置钩子失败的备份：`sw.Close()` 已成功，对象已提交，`Bytes`、`EndTime` 都已写入；metrics 钩子若排在出错钩子之前已经执行，若排在之后就不会被调用，而 `backup` 最终返回后置钩子的错误。对于调度方而言，这看起来像一次备份失败，但实际上对象已经换成了新的那一份。

## 关键取舍

- **前置允许换 ctx、后置不允许。** 签名的不对称把“影响流程”的能力只留给开始之前；事后只能观察与报错，不能倒过来左右已经提交的结果。
- **取消由错误返回触发，而不是钩子主动取消对象。** 前置失败直接短路，任何资源都不分配；后置失败只是错误值，系统没有回滚钩子或撤销提交的接口。
- **内置 metrics 只放在后置。** 上传成功之后计数才有意义，失败路径的观测交给日志与错误，而不是指标钩子。

## 边界与常见误解

- **“后置钩子失败会撤销上传”不成立。** 后置钩子在 `sw.Close()` 成功之后运行，对象已经提交；返回错误只让 `backup` 返回错误，不会回滚。
- **“备份主体失败时后置钩子仍会被调用以做清理”不成立。** 只有 `sw.Close()` 成功之后才会进入后置循环，所有中途失败的路径都会 return，后置钩子没有“无论成败都运行”的语义。
- **“前置钩子能看到 `Bytes` 与 `EndTime`”不成立。** 调用时 `EndTime` 为零值，`Bytes` 也尚未通过 `io.Copy` 写入；它只能读到 `StartTime` 与存储描述。
- **“钩子可以修改 `BackupInfo.Bytes` 来影响 metrics 计数或存储”不成立。** `BackupInfo` 是传给回调的载体，存储写入器不读它；`Bytes` 的数值只由 `io.Copy` 写入。
- **“每个钩子的前置与后置一定成对执行，后置失败会跳过指标上报或影响其它钩子”需要更精确地理解。** 某个前置钩子失败时，该钩子和它之后的钩子都不会进入后置；后置循环是同一个切片从头遍历，某个后置钩子失败则它之后的也不再执行。
- **“钩子在 trace span 内执行”不成立。** `trace.StartSpan` 在前置循环之后才开始，因此前置钩子的动作不在 `StorageObserver.backup` 的 span 里；后置钩子则在 span 的 defer `End` 之前执行，算在内。
- **“`BeforeProcess` 返回的 ctx 可以取消整个 sidecar”不成立。** 它只是被用作后续操作的父上下文，本身不会取消进程级 errgroup 的上下文。

## 源码落点

| 路径与符号 | 关注点 |
| --- | --- |
| `pkg/agent/sidecar/service/observer/hook.go` | `BackupInfo`、`Hook` 接口定义 |
| `pkg/agent/sidecar/service/observer/observer.go` | `backup` 中钩子循环、`io.Copy` 记字节、`EndTime` 写入与 span 起止 |
| `pkg/agent/sidecar/service/observer/observer_test.go` | `recordHook` 与备份各路径的断言 |
| `pkg/agent/sidecar/service/storage/info.go` | `StorageInfo` 字段 |

## 参考

- [observer/hook.go](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/hook.go)
- [observer/observer.go](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/observer.go)
- [observer/observer_test.go](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/observer_test.go)

## 与主核 / AI 的关系

钩子是一对“前可干预、后只观测”的扩展点，这个模式在数据库与 AI 训练流水线里都常见：写入前的校验与上下文注入、写入后的审计与计数。vald 的取舍在于把事后扩展明确限制在提交之后，让“对象已存在”成为后置失败的唯一事实；如果需要在失败时做补偿，就得在前置或备份主体层来做，而不是指望后置钩子。
