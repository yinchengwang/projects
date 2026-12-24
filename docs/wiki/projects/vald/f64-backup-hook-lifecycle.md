---
project: vald
feature: backup-hook-lifecycle
title: "backup hook 生命周期：前置能换上下文，后置只在 Close 成功后看结果"
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/sidecar/service/observer/hook.go
    symbols: [BackupInfo, Hook, BeforeProcess, AfterProcess]
  - path: pkg/agent/sidecar/service/observer/observer.go
    symbols: [observer, hooks, backup, StorageObserver]
  - path: pkg/agent/sidecar/service/observer/option.go
    symbols: [WithHooks, Option]
  - path: pkg/agent/sidecar/usecase/sidecar/sidecar.go
    symbols: [sidecar, Start, metricsHook]
  - path: internal/observability/metrics/agent/sidecar/sidecar.go
    symbols: [MetricsHook, sidecarMetrics, BeforeProcess, AfterProcess, uploadKey]
  - path: pkg/agent/sidecar/service/observer/observer_test.go
    symbols: [TestObserver_backup_closeError, recordHook, signalHook, runBackup]
---

# backup hook 生命周期：前置能换上下文，后置只在 Close 成功后看结果

## 先讲个场景

备份不只是“把目录传上去”。在打包开始之前，系统可能需要改动这次备份的上下文——例如换成带截止时间或带自定义值的上下文，让后面的遍历、上传都受它约束；在备份成功提交之后，又可能想知道“这次备份花了多久、传了多少字节、写到了哪个桶”。vald 的 sidecar 给备份留了两个扩展点：`BeforeProcess` 在真正碰文件与存储之前运行，可以返回新的上下文；`AfterProcess` 在写入器 `Close` 成功之后运行，拿到填满的 `BackupInfo`。两个方法都返回 `error`，但失败的含义完全不同：前置失败让这次备份根本不会开始，后置失败时对象早已提交，回不去。本页讲清这两个钩子什么时候被调用、能拿到什么、报错意味着什么，以及仓库里唯一的成品实现——上传指标钩子——是怎么用它们的。无论是要给备份加超时与取消、还是想在成功之后记录耗时与字节数，都得先知道这两个回调在 `backup` 函数的哪一行之间运行。

## 一句话职责

`observer.Hook` 定义备份的两个生命周期回调：`BeforeProcess(ctx, info) (context.Context, error)` 在 `backup` 的最前面按切片顺序执行，可替换后续使用的上下文并中止本次备份；`AfterProcess(ctx, info) error` 只在 `sw.Close()` 成功之后执行，观察已填好的 `BackupInfo`，返回错误会让 `backup` 以失败返回。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f64-hook-sequence" data-kind="sequence-diagram" data-title="BeforeProcess 换上下文 → 打包上传 → Close 提交 → AfterProcess；后置钩子在大功告成之后"></figure>

钩子的类型定义在 `pkg/agent/sidecar/service/observer/hook.go`，整个文件只有两个类型：`BackupInfo` 与 `Hook`。`observer` 结构体上用一个切片字段 `hooks []Hook` 收集它们，通过 `observer.WithHooks(hooks ...Hook)` 选项从外部传入。备份入口 `backup(ctx)` 的开头先建 `BackupInfo`：`bi := &BackupInfo{StorageInfo: o.storage.StorageInfo()}`，再写 `bi.StartTime = time.Now()`。然后才是前置钩子的循环：`for _, hook := range o.hooks { ctx, err = hook.BeforeProcess(ctx, bi); if err != nil { return err } }`。这里有一个要点：循环里把返回的 `ctx` **覆盖**到了函数参数变量上，因此后面所有用到 `ctx` 的地方——trace span、`context.WithCancel(ctx)` 交给写入器、`io.Copy` 的取消、以及后置钩子的入参——继承的都是最后一个前置钩子返回的上下文。

前置循环之后才是备份主体：在（可能已被替换的）`ctx` 上启动 span，记录 `storage_type`、`bucket_name`、`filename` 三个属性；`indexDir()` 决定目录布局；`os.Stat(metadataPath)` 取遍历前基线；`io.Pipe` 加 `context.WithCancel(ctx)` 交给 `o.storage.Writer(wctx)` 拿到 `sw`；tar 打包 goroutine 与 `io.Copy(sw, prr)` 并行；等待打包协程后第二次 `os.Stat` 并比对元数据的同一文件、修改时间与大小。校验通过才 `swClosed = true` 并 `sw.Close()`。

后置钩子在 `sw.Close()` 成功返回之后：先 `bi.EndTime = time.Now()`，再 `for _, hook := range o.hooks { err = hook.AfterProcess(ctx, bi); if err != nil { return err } }`，全部成功才 `log.Infof("finished to backup directory %s", o.dir)` 并返回 nil。钩子的调用顺序与切片顺序一致，前置全部跑一遍（直到某个出错），后置也只在前置全部成功、备份主体成功、Close 成功后才开始跑。

`WithHooks` 的实现在 `pkg/agent/sidecar/service/observer/option.go`，把传入的钩子追加到 `o.hooks`。仓库里给这个切片赋值的地方只有两类：sidecar 的 usecase 装配时传入的一个指标钩子，以及测试里的替身。`pkg/agent/sidecar/usecase/sidecar/sidecar.go` 里：当 `cfg.Observability.Enabled` 为真时构造 `metricsHook = metrics.New()`（`metrics` 指向 `internal/observability/metrics/agent/sidecar`），并在 `observerOpts` 中追加 `observer.WithHooks(metricsHook)`；未启用可观测性时不传任何钩子。这说明钩子机制当前唯一的生产消费者是上传指标。

## 数据结构长什么样

`BackupInfo` 有四个字段：`StartTime time.Time`、`EndTime time.Time`、内嵌的 `*storage.StorageInfo`、`Bytes int64`。`StorageInfo` 来自 `pkg/agent/sidecar/service/storage/info.go`，三个字符串字段 `Type`、`BucketName`、`Filename`；因为内嵌是指针，`BackupInfo` 可以通过 `bi.Type`、`bi.BucketName`、`bi.Filename` 直接读取这三个值。`StartTime` 在 `backup` 开头、前置钩子之前写入；`EndTime` 只在 `sw.Close()` 成功之后、后置钩子之前写入；`Bytes` 由 `bi.Bytes, err = io.Copy(sw, prr)` 写入，即实际写给 `sw` 的字节数（开启压缩时是压缩后的数量）。可见在 `BeforeProcess` 阶段，`Bytes` 是零值、`EndTime` 是零值，只有 `StorageInfo` 与 `StartTime` 有意义；在 `AfterProcess` 阶段四项都已填好（除非某个前置钩子的上下文中断导致 subject 未走到后置）。

`Hook` 接口只有两个方法，签名不对称：`BeforeProcess(ctx context.Context, info *BackupInfo) (context.Context, error)` 与 `AfterProcess(ctx context.Context, info *BackupInfo) error`。区别不是笔误——前置钩子有机会把新的 `context.Context` 交还给 `backup`，让后续步骤（以及更靠后的钩子）使用它；后置钩子只返回错误，没有回传上下文的通道，因为备份已经结束，没有需要被新上下文影响的步骤。两者接收的都是同一个 `*BackupInfo` 指针，所以前置钩子对 `bi` 的修改会被后续步骤与后置钩子看到。

`observer.hooks` 是 `[]Hook`，元素是接口值；`WithHooks` 接收变长参数并把它们追加到 `o.hooks`；`hooks` 的默认值为空。生产实现 `sidecarMetrics`（`internal/observability/metrics/agent/sidecar/sidecar.go`）的 `MetricsHook` 接口内嵌 `metrics.Metric` 与 `observer.Hook`，所以同一个对象既能注册仪表又能被当作 `Hook`。它内部有一个互斥锁 `mu` 保护两个字段：`info *observer.BackupInfo`（最近一次成功备份的信息）与 `uploads map[uploadKey]int64`，键 `uploadKey` 是 `{storageType, bucketName, filename}` 三个字符串。测试里的替身 `recordHook` 只有一个 `after int` 计数；`signalHook` 有 `before chan struct{}` 与 `after atomic.Int64`。

把 `BackupInfo` 的四个字段按钩子阶段列一张表，差别一目了然。`BeforeProcess` 运行时：`StorageInfo`（含 `Type`、`BucketName`、`Filename`）已填，来自 `storage.StorageInfo()` 的现拼结果；`StartTime` 已填，是刚取的 `time.Now()`；`Bytes` 还是零值，因为 `io.Copy` 尚未开始；`EndTime` 还是零值，因为还没到写它的位置。`AfterProcess` 运行时：四个字段全部有效——`Bytes` 是 `io.Copy(sw, prr)` 写回的字节数，`EndTime` 是 `Close` 成功后取的 `time.Now()`；`StartTime` 不变；`StorageInfo` 不变。若备份主体或 `Close` 失败，后置钩子不会运行，因此不会出现“后置钩子里 `Bytes` 有值而 `EndTime` 是零值”的正常场景。

接口层面再看一次：`Hook` 的两个方法都以 `*BackupInfo` 为第二个参数，指向同一个结构；`BeforeProcess` 返回 `context.Context` 与 `error` 两个值，`AfterProcess` 只返回 `error`。`observer.hooks` 的类型是 `[]Hook`，由 `WithHooks(hooks ...Hook)` 追加；选项的 `Option` 类型是 `func(o *observer) error`，所以传入的钩子如果不是 `Hook` 实现会在编译期被拒绝。`sidecarMetrics` 用 `uploadKey{storageType, bucketName, filename}` 三个字段索引 `uploads`，键完全取自 `BackupInfo` 内嵌的 `StorageInfo`：同一个桶、同一个文件名、同一种存储类型对应同一个计数格子；改变配置里的文件名会让计数落到新的键上。测试替身的字段更简单：`recordHook.after` 是普通 `int`，`signalHook.before` 是带缓冲通道、`signalHook.after` 是 `atomic.Int64`，因为后者被设计为在多个用例中可以并发安全地累加。

## 怎么实现的

### 入口处建 BackupInfo，先给钩子只读的“半成品”

`backup` 的第一行是构造 `bi`：`&BackupInfo{StorageInfo: o.storage.StorageInfo()}`，然后 `bi.StartTime = time.Now()`。`StorageInfo()` 在 `storage` 包里的实现是每次现拼 `Type`、`BucketName`、`Filename` 三个字符串，不依赖任何运行时状态。这一时刻的 `bi` 还没有 `Bytes` 与 `EndTime`，所以 `BeforeProcess` 拿到的是一份“这次备份将要写到哪里、叫什么名字、什么时候开始”的描述，而不是结果。如果某个前置钩子试图在此阶段读取 `Bytes`，得到的是零值；源码注释没有把这一点当作限制，但字段的写入点决定了它。

### 前置循环：顺序、替换上下文、出错即返回

前置循环没有 defer、没有 recover、没有逆序，写的就是顺序执行：对 `o.hooks` 的每个元素调 `BeforeProcess(ctx, bi)`，把返回的 `ctx` 赋回参数，出错立即 `return err`。因此第 i 个钩子收到的 `ctx` 是第 i-1 个钩子返回的那个（第一个收到的是调用方传进来的），而 `backup` 返回错误时还没进主体——没有 `io.Pipe`、没有 `o.storage.Writer`、没有 tar goroutine，远端对象也不会被创建或改动。多个钩子中前面的成功、后面的失败时，前面已做的准备（如自己打开的临时资源、改过的 `bi` 字段）不会自动撤销；钩子机制没有“前置回滚”的回调，清理责任在钩子实现自己身上。

### 主体继承新上下文：为何返回值是 context.Context

把返回的 `ctx` 覆盖到参数上之后，后面这些点都受它的影响：`trace.StartSpan(ctx, ...)` 的父 span；`indexDir()` 之后的 `os.Stat` 不接收 ctx 但后续检查用它；`context.WithCancel(ctx)` 得到 `wctx` 交给 `o.storage.Writer(wctx)`；打包 goroutine 里每次迭代检查 `ctx.Done()`；`io.NewReaderWithContext(ctx, ...)` 与 `io.Copy`；以及 `sw.Close()` 与后置钩子。一个典型用法是前置钩子用 `context.WithTimeout` 为本次备份设上界：超时后 `ctx.Done()` 关闭，`io.Copy` 返回取消错误，`backup` 走 defer 先取消 `wctx` 再关闭 `sw`，不会提交半截对象。另一种用法是用 `context.WithValue` 注入自定义数据，供钩子本身或同一上下文里其他代码读取。后置钩子拿到的就是这个被替换过的 `ctx`，所以它能看到前置钩子设置的值。

### 后置循环：只在 Close 成功之后

后置循环位于 `err = sw.Close(); if err != nil { return err }` 之后，之前有 `bi.EndTime = time.Now()`。因此 `AfterProcess` 的触发条件是上述所有步骤都成功：所有前置钩子返回 nil、基线与第二次 `os.Stat` 成功且元数据三项一致、`io.Copy` 与 tar 打包无错、`sw.Close()` 成功。如果 `sw.Close()` 失败，函数直接返回，后置钩子一次都不调用——这一点由 `TestObserver_backup_closeError` 固化：该用例用 `recordHook` 记录 `after` 次数，`Close` 返回错误时期望 `wantAfter` 为 0，`Close` 成功时期望为 1。后置循环里 `err = hook.AfterProcess(ctx, bi); if err != nil { return err }` 的写法与前置相同：某个钩子返回错误，后续钩子不再执行。即使前面有钩子抛错，也**不会**执行任何补偿或撤销——对象已经提交，没有删除 API 调用。

### BackupInfo 的计量字段从哪里来

`Bytes` 来自 `io.Copy(sw, prr)` 的返回值：它是主流程经 `NewReaderWithContext(ctx, pr)` 读到并写进 `sw` 的字节总数。`sw` 是 `o.storage.Writer(wctx)` 返回的写入器；开启压缩时它是压缩器写入器，所以 `Bytes` 是压缩后的字节数。`StartTime` 在钩子循环之前取 `time.Now()`，`EndTime` 在 `sw.Close()` 成功后取；两者之差包含前置钩子本身的耗时（如果它们不在 StartTime 之前执行的话——StartTime 写在循环之前，所以前置钩子的时间也算在 `EndTime-StartTime` 之内）。对 `AfterProcess` 的实现来说，这三个值可以计算耗时与吞吐；对前置钩子来说，它们都还没有就绪。

### 生产实现：sidecarMetrics

`internal/observability/metrics/agent/sidecar/sidecar.go` 里 `New()` 返回 `*sidecarMetrics`，三个标签键分别是 `agent_sidecar_storage_type`、`agent_sidecar_bucket_name`、`agent_sidecar_filename`。它的 `BeforeProcess(ctx, _ *observer.BackupInfo)` 直接 `return ctx, nil`，等于没有前置行为。`AfterProcess(_ context.Context, info *observer.BackupInfo)` 的步骤：加锁 `sm.mu.Lock()` 并 defer 解锁；`sm.info = info`；若 `info != nil`：按需创建 `sm.uploads` map，然后 `sm.uploads[uploadKey{info.Type, info.BucketName, info.Filename}]++`；返回 nil。失败路径不会到达这里，因为 `AfterProcess` 只在成功关闭后运行——所以计数与 `info` 反映的是成功提交的备份。可观测性回调在 `Register` 里读取 `sm.uploads` 与 `sm.info`（通过 `o.ObserveInt64`），因此钩子只负责写入，读取发生在指标采集时。

### 装配：WithHooks 只在这里被调用

`WithHooks` 在 `observer/option.go` 里把参数追加到 `o.hooks`。`observer.New` 先应用 `defaultOptions` 再应用传入选项；`defaultOptions` 不含 `WithHooks`，所以没有外部注入时 `hooks` 为空，两个循环都不执行。`usecase/sidecar/sidecar.go` 是生产装配：它先建 `observerOpts`（含 `WithErrGroup`、`WithWatch`、`WithTicker`、`WithBackupDuration`、`WithPostStopTimeout`、`WithDir`、`WithBlobStorage`），再按 `cfg.Observability.Enabled` 决定是否追加 `WithHooks(metricsHook)`，然后 `observer.New(observerOpts...)`。`initcontainer` 模式不构造 observer，也就不涉及钩子。若要在外部注入自定义钩子，代码层面需要直接使用 `observer` 包并用 `WithHooks`，这是该选项存在的意义。

### 测试替身如何锁定语义

`observer_test.go` 里有多种钩子替身。`recordHook`：`BeforeProcess` 原样返回 `ctx` 与 nil；`AfterProcess` 把 `after` 计数加一并返回 nil。`signalHook`：`BeforeProcess` 向带缓冲的 `before` 通道非阻塞地发一个信号（用于让测试知道前置已执行），`AfterProcess` 用 `atomic.Int64` 的 `after` 计数。`runBackup` 帮助函数构造一个带 `hooks: []Hook{h}` 的 `observer` 并调用它，用于观察前置与后置的相对顺序、失败时后置是否被跳过等。这些替身都返回 nil 错误，所以它们验证的是“何时被调用、被调用几次”，而错误路径的行为由源码中 `if err != nil { return err }` 直接决定。

### 边界情况：空钩子、顺序依赖、重复调用

`hooks` 为空时，`backup` 的行为与没有引入机制前完全相同——它不是一个必选的扩展点。多个钩子的相对顺序就是切片顺序，前置与后置各自按同一顺序遍历，没有逆序配对；后置钩子彼此独立，一个失败只是不再调用后面的。钩子不是为并发设计的：`backup` 在备份循环里由单个消费者串行调用，前置与后置不会与另一次 `backup` 的钩子重叠，但 `sidecarMetrics` 仍用了互斥锁以防指标回调并发读取。如果同一个钩子实例被放进 `hooks` 两次，它会在前置循环被调用两次、后置循环也被调用两次；机制没有去重。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f64-hook-failures" data-kind="flow-chart" data-title="三类失败三种出口：前置钩子失败整次备份不开始；备份失败后置钩子不跑；后置失败时对象已提交"></figure>

一次成功备份里，`BackupInfo` 的数据变化是这样的：先由 `StorageInfo()` 填上 `Type`、`BucketName`、`Filename`，`StartTime` 写入当前时刻；前置钩子依次执行，可能对 `bi` 做修改（通过指针）、可能替换 `ctx`；进入主体后 `Bytes` 在 `io.Copy` 结束时被写为实际传输的字节数；`sw.Close()` 成功后 `EndTime` 被写入；随后后置钩子逐个执行，各自读取或修改 `bi`（指针共享），`sidecarMetrics` 还会把 `info` 的指针存进 `sm.info` 并给 `uploads` 表里对应三元组的计数加一。全部完成后 `backup` 返回 nil，备份循环继续等下一个信号。

第一次失败形态发生在前置循环：某个 `BeforeProcess` 返回 error，`backup` 立即返回该错误。`bi` 彼时只有 `StorageInfo` 与 `StartTime`，`Bytes`、`EndTime` 为零；没有管道、没有写入器、没有远端对象变化，也不会执行任何后置钩子。第二次失败形态发生在主体：`os.Stat`、元数据三项比对、`io.Copy` 或 `sw.Close()` 任一出错，`backup` 直接返回该错误（失败路径的 defer 先取消 `wctx` 再关闭 `sw`），`bi.EndTime` 保持零值，后置钩子同样不执行，`sidecarMetrics` 的计数也不会因这一次成功而增加。第三次失败形态发生在后置阶段：`sw.Close()` 已成功，对象已经提交到存储桶里；某个 `AfterProcess` 返回 error，`backup` 返回该错误，成功日志不打印，循环里更靠后的后置钩子不再执行。对调用方而言这仍是一次失败的备份，但对象已经在那里，重试会再上传一次并覆盖同名对象——这是机制按设计接受的代价，因为对象存储的提交不可回滚。若所有钩子都成功，`backup` 才返回 nil 并打印 `finished to backup directory`。

<figure class="wiki-viz" data-viz="vald-f64-hook-capability-matrix" data-kind="matrix-grid" data-title="两个钩子各自能做什么：前置改上下文，后置读结果，生产指标钩子只用了后置"></figure>

这张矩阵把两个阶段在八个属性上逐列对照：入参、能否替换上下文、能否中止、能否读到 `Bytes`/`EndTime`、对象是否已提交、执行次数、内建 `sidecarMetrics` 的行为、测试替身 `recordHook` 的行为。横向看每一行，同一个事实在 `BeforeProcess` 与 `AfterProcess` 的答案多半相反：一个拿得到改写权却看不到结果，一个看得到全部结果却改不了任何东西。纵向看每一列，差异都来自调用点位于 `sw.Close()` 之前还是之后；这也是阅读这份代码时最该记住的分界线——这把钩子当作“提交成功通知”，还是当作“操作开始前的干预点”，决定了某个回调能不能被安全地写成有副作用的逻辑。

另外，若前置钩子替换的上下文带截止时间而在主体中超时，表现与主体失败相同：`io.Copy` 返回取消类错误、`backup` 返回错误、后置钩子不执行，`EndTime` 保持零值。还要提防一种常见写法错误：在后置钩子里调用会失败的外部服务（例如远程告警接口）并返回其错误，会让本来已经成功的备份被报告为失败；如果这种“事后上报”失败不该影响备份结果，钩子应吞掉上报错误并自行记日志，只把真正需要让调用方知道的问题返回出去。

## 关键取舍

- **后置钩子只在成功的 Close 之后运行。** 注释写明 Close 是上传完成的最终动作，所以它的错误必须先检查再跑任何成功钩子。好处是 `AfterProcess` 的语义干净——“它被调用了就代表这次备份已提交”；代价是失败路径上没有任何后置回调，想统计失败次数只能看日志或外部信号。
- **`BeforeProcess` 返回上下文而 `AfterProcess` 不返回。** 前置能影响后续所有步骤（超时、取消、注入值），后置则只能观察结果；签名的不对称正是生命周期位置的反映。它带来的约束是后置钩子无法改变已经发生的传输，也不能通过上下文影响备份——唯一能做的“影响”是返回错误。
- **钩子失败不会回滚。** 前置失败时什么都没发生（无需回滚）；后置失败时对象已提交（回滚不了）。介于两者之间的主体失败由 `backup` 自身的 defer 负责先取消再关闭写入器。钩子机制本身不提供补偿回调，也不记录“谁失败”。
- **钩子按顺序、不逆序配对。** 前置与后置都按切片顺序遍历，不是栈式进出；第 i 个前置的后置对应仍是第 i 个元素。这让顺序可预期，但不适合把前置/后置当成一对必须嵌套的括号来用。
- **生产上唯一的钩子是指标钩子。** 它在 `BeforeProcess` 什么都不做，只在 `AfterProcess` 记录，这符合“观察者不改行为”的保守用法；机制本身提供了更强的能力（改上下文并中止），但当前仓库没有使用它，也没有以配置方式暴露自定义钩子。
- **不持久化、不序列化。** 钩子是进程内的 Go 接口，随 observer 的构造一并装配，没有通过配置发现或插件加载；扩展必须改代码并重新编译。

## 边界与常见误解

- **“钩子是可配置的扩展点”不成立。** 源码里 `WithHooks` 只在 `sidecar.New` 装配指标钩子（开启 observability 时）与测试中出现；没有配置项从 `cfg` 或环境变量加载自定义 `Hook`。要注入自己的实现必须直接使用 `observer` 包。
- **“AfterProcess 在备份失败时也会被调用来收尾”不成立。** 后置钩子在 `sw.Close()` 成功之后才开始循环；前置失败、主体失败、`Close` 失败的路径都不会调用它。`TestObserver_backup_closeError` 明确断言了这一点。
- **“AfterProcess 返回错误能阻止对象被提交”不成立。** 它运行时 `sw.Close()` 早已成功，对象已提交；它只能让 `backup` 返回错误、跳过后续钩子与成功日志。
- **“前置钩子失败会执行补偿或清理”不成立。** 前置循环出错即返回，没有任何回滚回调；清理前置钩子自己改动的状态是钩子实现的责任。
- **“BeforeProcess 能读到 Bytes 与 EndTime”不成立。** `Bytes` 在 `io.Copy` 时写入，`EndTime` 在 `Close` 成功后写入，两者都在前置循环之后。
- **“AfterProcess 可以替换上下文来影响备份”不成立。** 它只返回 `error`，没有回传上下文的通道，备份此时也已结束。
- **“所有钩子无论前面是否失败都会被调用”不成立。** 循环在第一个返回 error 的钩子处停止，后面的前置与后置钩子都不再执行。
- **“Bytes 字段统计的是原始 tar 字节数”不成立。** `bi.Bytes` 是 `io.Copy(sw, prr)` 写入 `sw` 的字节数，`sw` 在开启压缩时是压缩器写入器，所以是压缩后的数量。
- **“钩子按逆序配对”不成立。** 前置与后置都按切片顺序遍历，没有栈式配对。

## 源码落点

| 路径与符号 | 关注点 |
| --- | --- |
| `pkg/agent/sidecar/service/observer/hook.go` | `BackupInfo` 四个字段与内嵌 `*storage.StorageInfo`、`Hook` 两个方法的不对称签名 |
| `pkg/agent/sidecar/service/observer/observer.go` | `observer.hooks`、`backup` 开头的前置循环与 `sw.Close()` 成功后的后置循环 |
| `pkg/agent/sidecar/service/observer/option.go` | `WithHooks`：把钩子追加进 `o.hooks` |
| `pkg/agent/sidecar/usecase/sidecar/sidecar.go` | 生产装配：observability 开启时追加 `WithHooks(metricsHook)` |
| `internal/observability/metrics/agent/sidecar/sidecar.go` | 唯一生产实现 `sidecarMetrics`：`BeforeProcess` 空操作，`AfterProcess` 记录 `info` 与 `uploads` 计数 |
| `pkg/agent/sidecar/service/observer/observer_test.go` | `recordHook`/`signalHook` 替身、`runBackup`、`TestObserver_backup_closeError` 的 `wantAfter` 断言 |

## 参考

- [hook.go：BackupInfo 与 Hook 接口](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/hook.go)
- [observer.go：backup 中的前后钩子循环](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/observer.go)
- [observer/option.go：WithHooks](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/option.go)
- [usecase/sidecar/sidecar.go：observability 开启时装配指标钩子](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/usecase/sidecar/sidecar.go)
- [metrics/agent/sidecar：sidecarMetrics 的 BeforeProcess/AfterProcess](https://github.com/vdaas/vald/blob/master/internal/observability/metrics/agent/sidecar/sidecar.go)
- [observer_test.go：recordHook 与 TestObserver_backup_closeError](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/observer_test.go)

## 与主核 / AI 的关系

这对钩子展示的是“操作前后两个不同权力的扩展点”的通用设计：前置拿到的是发出新上下文的权力，可以把截止时间、取消条件、附加数据注入到整条操作链路里；后置拿到的是观察结果的权力，只能对已经发生的事做记录或报告。两者都返回错误，但错误的语义不同——一个中止尚未开始的工作，一个标记已经完成的工作为失败。把它借到 AI 与系统工程里，关键是让后置回调只做幂等的事（如存指标、写审计日志），且不要把它当成提交后的回滚点；需要有补偿时，补偿应挂在主体的失败路径上（正如 `backup` 自己对写入器的 defer），而不是依赖后置回调。vald 的指标钩子就是这种保守用法的范例：前置空操作，后置只读结果并加锁写进内存指标表，从不改变备份流程。
