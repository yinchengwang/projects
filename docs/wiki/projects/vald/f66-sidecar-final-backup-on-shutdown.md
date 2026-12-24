---
project: vald
feature: sidecar-final-backup-on-shutdown
title: "sidecar 关闭前的最终备份：PostStop 见 metadata 事件即备份，无事件则等写入静默超过 PostStopTimeout，收尾后才关存储"
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/sidecar/service/observer/observer.go
    symbols: [observer, Start, PostStop, startTicker, startBackupLoop, onWrite, onCreate, isValidMetadata, terminate, requestBackup, backup, postStopCheckInterval, postStopCheckDivisor, maxPostStopCheckInterval]
  - path: pkg/agent/sidecar/service/observer/option.go
    symbols: [defaultOptions, WithBackupDuration, WithWatch, WithTicker, WithPostStopTimeout]
  - path: pkg/agent/sidecar/usecase/sidecar/sidecar.go
    symbols: [New, PreStop, Stop, PostStop]
---

# sidecar 关闭前的最终备份

## 先讲个场景

滚动发布时 agent Pod 被删除、kubelet 向容器进程发终止信号。此时 agent 可能刚写完一份索引，metadata.json 已经落盘，但 observer 的备份通道里还排着上一次请求，或者写入目录的最后一个文件刚关掉、距离下一轮定时备份还很久。如果 sidecar 收到终止信号就直接退出，最新的索引就只留在被删掉的 Pod 里。vald 的处理是：sidecar 的 `PostStop` 把收尾交给 observer 的 `PostStop`，后者在同一个 `ctx` 下起一个**专属 watcher** 和一个短周期检查 ticker —— 看到 metadata.json 的写或创建事件就直接备份；若没有事件，则等目录写入安静超过 `PostStopTimeout` 后在 ticker 上备份；两者都调用同一份 `backup` 闭包。最终备份在 `PostStop` 返回之前完成，存储的 `Stop` 挂在 `PostStop` 的 defer 上最后关闭。本页拆开这条路径：谁在什么时机被调、专属 watcher 与正常运行的 watcher 有什么不同、时间参数各自是谁、失败时怎么继续。还要留意一个接入层细节：真正调用的是 `run.PostStop`，而不是 `run.PreStop`；sidecar 的 `run.Stop` 不关闭存储，存储的关闭被 observer 挂在 `PostStop` 自己的 defer 上。把调用顺序和 observer 内部的三分支循环对上，就能算出从终止信号到最终对象提交之间经历了哪些等待。
## 一句话职责

`observer.PostStop(ctx)` 在 sidecar 停止阶段运行：用 `watch.New` 带 `WithOnWrite`/`WithOnCreate` 回调起一个时长受 `ctx` 约束的 watcher，与一个每 `postStopCheckInterval(o.postStopTimeout)` 到期一次的 ticker 一起 `select`；watch 回调在 metadata.json 路径上向容量 1 的 `ch` 非阻塞地投信号、否则刷新 `last` 写时间戳，主循环收到 `ch` 立即调 `backup`，收到 ticker 且 `time.Since(last) > o.postStopTimeout` 时也调 `backup`；`backup` 先 `metadata.Load`、无效则跳过，再调 `o.backup(ctx)`；函数返回时经 defer 调 `o.storage.Stop(ctx)`。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f66-poststop-trigger" data-kind="flow-chart" data-title="PostStop 的两条触发路径：metadata 事件写 ch 立即备份；无事件时 ticker 等待写入静默超过 PostStopTimeout 才备份"></figure>

`PostStop` 的实现比“等一会儿再备份”精确得多。首先它挂一个 defer：无论函数以什么方式返回，都调用 `o.storage.Stop(ctx)`，若关闭出错则与原错误 `errors.Join`。这保证最终备份期间存储仍可用。接着定义 `finalize` 助手：返回 `ctx.Err()`，但 `context.Canceled` 被归一为 nil —— 正常关停取消 ctx 不算失败；只有期限超出或别的错误才向上报。

然后定义 `backup` 闭包：取 `_, mpath, _ := o.indexDir()`，`metadata.Load(mpath)` 读 metadata，读失败记 warn 并返回错误；`metadata.IsInvalid` 为真记 warn 并返回 nil；否则调 `o.backup(ctx)`，如果错误是 `errSaveInProgress` 则记 info 并当作 nil —— 注释说 agent 已经停止，这不是进行中的保存，而是恢复或 `migrate()` 拷贝留下的 mtime，远端已经有这份数据。其它错误原样返回。

之后是时间戳、信号通道与 watcher：`last atomic.Int64` 先置为当前纳秒时间；局部 `ch := make(chan struct{}, 1)`；回调 `f(ctx, name)`：若 `o.isMetadataPath(name)`，非阻塞地 `select { case ch <- struct{}{}: default: }` 后返回 nil，否则 `last.Store(time.Now().UnixNano())` 并 `o.watchOrigin(w, name)`。watcher 用 `watch.New` 带 `WithDirs(o.watchDirs()...)`、`WithErrGroup(o.eg)`、`WithOnWrite(f)`、`WithOnCreate(f)` 建出并赋给 `o.w`；`ctx` 派生的 `wctx` 启动它，defer `o.w.Stop(wctx)`。

循环里三个分支：`ctx.Done()` 返回 `finalize()`；`<-ch` 直接 `return backup()`；`<-ticker.C` 检查 `time.Since(time.Unix(0, last.Load())) > o.postStopTimeout`，超过才 `return backup()`。两种触发都是 **return** —— 一次 `PostStop` 只做一次最终备份，成功或失败都返回，没有循环重试。

## 数据结构长什么样

`observer` 结构体持有 `w watch.Watcher`、`eg errgroup.Group`、`storage storage.Storage`、`ch chan struct{}`、`dir string`、`metadataPath string`、`hooks []Hook`、`checkDuration time.Duration`、`postStopTimeout time.Duration`、`watchEnabled bool` 与 `tickerEnabled bool`。`dir` 与 `metadataPath` 给出基础索引目录与它的 metadata 文件位置，`indexDir()` 在其上叠加 origin 布局的判断；`storage` 是最终备份与最后关闭的对象；`eg` 是进程级错误组，watcher 也挂在它上面；`w` 在正常运行时是 `Start` 启动的 watcher，在 PostStop 时被换成新建的局部 watcher；`ch` 是常规 `requestBackup` 的容量 1 通道，和 PostStop 函数内的局部 `ch` 是完全不同的两个通道；`hooks` 是每次 `o.backup` 都走的前后置钩子（见 f64）。

显式配置只影响三个字段。`WithPostStopTimeout(dur)` 把字符串经 `timeutil.Parse` 解析后存入 `o.postStopTimeout`，空串、解析失败或非正值都被忽略而保留默认；默认来自 `defaultOptions` 的 `WithPostStopTimeout("2m")`。`WithBackupDuration(dur)` 同样解析，但存入的是 `o.checkDuration`，默认 `WithBackupDuration("10m")`；它管的是 `Start` 阶段 `startTicker` 里常规备份 ticker 的周期，不是 PostStop 的静默窗口。`WithWatch` 与 `WithTicker` 两个开关只决定 `Start` 里要不要启动常规 watcher 与常规 ticker；`WithErrGroup(eg)` 只在 eg 非 nil 时覆盖。`WithBackupDuration` 拒绝非正值的注释写的是 `time.NewTicker` 会在非正间隔上 panic，因为解析结果直接喂给常规 ticker。

PostStop 的局部状态只有三件：`last atomic.Int64`、容量为 1 的 `ch chan struct{}` 与闭包 `f`；此外还有新建的局部 `w`（同时赋给 `o.w`）由 `wctx` 驱动，以及 `ticker := time.NewTicker(postStopCheckInterval(o.postStopTimeout))` 由 defer 停止。注释解释了为什么用原子量与容量 1 的非阻塞发送：回调 `f` 跑在 watcher 的 goroutine 上，主循环读 `last`，两边必须原子；`ch` 永不关闭、只放一个待处理信号，因为 metadata 存储会连发多个事件，若阻塞发送或向已关闭通道发送，会在关停时挂住或 panic watcher goroutine。ticker 间隔由 `postStopCheckInterval(timeout)` 算：`max(min(timeout/postStopCheckDivisor, maxPostStopCheckInterval), time.Nanosecond)`，常量是 `postStopCheckDivisor = 5` 与 `maxPostStopCheckInterval = 2 * time.Second`，即取五分之一、封顶 2 秒、下限 1 纳秒。默认 2 分钟的 timeout 下 ticker 是 2 秒一次，而静默阈值仍是 2 分钟。`TestPostStopCheckInterval` 把这条公式逐点钉住。

把局部状态与配置字段再对照一次：配置字段存的是“时长与开关”，局部状态存的是“这一次 PostStop 的进度”。`postStopTimeout` 在函数开头被读两次——一次用来推导 `NewTicker` 的间隔，一次在每次 ticker 到期时作为静默阈值；如果期间没有任何代码改它（确实没有），两次读到的值一致。`last` 的初值 `time.Now().UnixNano()` 意味着即使从未收到任何写入事件，静默计时也从进入 PostStop 的那一刻开始，因此空目录也会在 timeout 之后走一次 `backup` 闭包：要么因 metadata 缺失读出错误而失败，要么因 `IsInvalid` 跳过。`ch` 的容量 1 意味着信号最多一个在途，回调不会因为主循环暂时在 `o.backup` 里忙而阻塞。局部 `w` 与 `wctx` 只在这次调用期间有效，它并不替代 `o.w` 在正常运行时的角色；函数返回后这个 watcher 已被 `Stop`，常规路径也不再使用它。

## 怎么实现的

### sidecar 的 PreStop 是空实现

`usecase/sidecar` 的 `run.PreStop(context.Context)` 只写 `return nil`。sidecar 装配时把 observer 作为 `r.so` 放进 `run`，`run.Start` 启动 `observability` 与 `r.so`，然后 `r.server.ListenAndServe(ctx)`。真正做最终备份的是 `run.PostStop(ctx)`：`if r.so != nil { return r.so.PostStop(ctx) }`。`run.Stop(ctx)` 则先 `r.server.Shutdown(ctx)` 再在 observability 存在时 `r.observability.Stop(ctx)` 并合并错误。因此“最终备份在 `PreStop` 里”的说法不准确：`PreStop` 是空操作，实际入口是 `PostStop`；它与 `Stop` 的先后由 `internal/runner` 的停止流程决定，而 observer 的 `PostStop` 自己在 defer 里关闭存储。

### Start 阶段的常规路径与 PostStop 的对照

正常运行里 `observer.Start` 依次做：`watchEnabled` 则 `o.w.Start(ctx)` 拿 `wech`；`tickerEnabled` 则 `startTicker(ctx)` 拿 `tech` —— 后者用每个 `o.checkDuration` 到期的 ticker 加载 metadata，有效就调 `o.requestBackup(ctx)`，`requestBackup` 向容量 1 的 `o.ch` 非阻塞发信号（满了记 debug 日志并放弃）；`startBackupLoop` 消费 `o.ch` 调 `o.backup(ctx)`，遇 `errSaveInProgress` 记 info 继续、其它错误记日志并送 `ech`。四路错误在 `ech` 汇聚。`onWrite`/`onCreate` 在 metadata 路径上有效则 `requestBackup`，无效则 `terminate()`：向自身进程发 `SIGTERM`，让容器退出以报告索引损坏。

PostStop 不走这条路：它自建 watcher，在回调里直接更新局部 `last` 或向局部 `ch` 发信号，主循环直接调 `backup` 闭包再调 `o.backup(ctx)`。这样不受容量 1 的 `requestBackup` 通道可能已被占满、或常规备份循环已随 ctx 取消而退出的影响；备份结果直接决定 `PostStop` 的返回值。代价是它只在停止阶段执行一次，没有循环重试。

### indexDir：metadata 在哪里

`indexDir()` 返回三个值：目录、metadata 路径、是否 in-place。规则是 `<dir>/origin/metadata.json` 存在则取 origin 目录与其中的 metadata，并报告 `inPlace=true`；否则取 `<dir>` 与 `o.metadataPath`。`originDir()` 是 `o.dir/origin`，`isMetadataPath(name)` 同时认这两个位置的 metadata 文件名。`watchDirs()` 在 origin 目录存在时返回两者，否则只返回 `o.dir`。PostStop 回调在非 metadata 文件事件上调用 `watchOrigin(w, name)`：当 `name == originDir()` 且它是目录时 `w.Add(name)`，因为 watcher 不递归，origin 目录在监视启动后才创建时不会自动被监视。这些与 observer 任何时候识别“最新索引在哪、metadata 在哪里”用的是同一套函数。

### 时间判定：严格大于

ticker 分支的条件是 `time.Since(time.Unix(0, last.Load())) > o.postStopTimeout`。`last` 初始化为当前时间，此后每次非 metadata 文件事件刷新。如果目录一直在被写入，ticker 每次到期都看到 `time.Since(last)` 小于阈值，就继续等；直到最后一次写入之后经过超过 `postStopTimeout`（默认 2 分钟），某一次 ticker 到期才触发备份。触发时刻最晚是最后一次写入时间加上阈值再加一个 ticker 间隔（不超过 2 秒）。如果目录一直没有写入，初始时间戳到期后第一次满足条件也会触发备份。而 metadata 事件不经过这个判定：到达即把信号放进 `ch`，主循环立即 `return backup()`，不等静默 —— 因为 metadata 落盘本身表示一轮保存已经写完。

### 缓冲 ch 与并发

`f` 里的 `select { case ch <- struct{}{}: default: }` 丢弃重复信号：metadata 连续写多次只会留下一个待处理信号。容量 1 的 `ch` 在 `PostStop` 内创建且从未 `close`，发送无需担心“向已关闭通道发”。`last` 的读写在回调和主循环两个 goroutine 之间用 `atomic.Int64` 读写。退出时 `defer o.w.Stop(wctx)` 先停 watcher，`defer cancel()` 再取消 `wctx`，顺序保证不会有回调在 `PostStop` 返回后访问局部状态。

回调 `f` 收到的是两次事件源共用的同一个函数：`WithOnWrite(f)` 与 `WithOnCreate(f)` 都把它注册给 watcher，因此无论是覆写还是新建，只要路径被 `isMetadataPath` 认定，就会投递一个信号；普通文件的新建与写入都会更新 `last`，并尝试把新出现的 origin 目录加入监视。watcher 本身不被 `PostStop` 启动时的目录集合局限：如果 agent 在关闭前才创建 `origin` 子目录，隐藏的创建事件会触发 `watchOrigin` 把它补进监视，后续的 `origin/metadata.json` 事件才能被看到。`o.watchDirs()` 只返回当时已经存在的目录，源码注释写明 watcher 不递归，不存在的目录会在创建事件到来时再加入。

### 错误处理：读 metadata 出错算失败

与常规的 `onWrite` 不同，PostStop 的 `backup` 闭包在 metadata 无法读取（`metadata.Load` 返回错误）时返回该错误而不是忽略。这会让 `PostStop` 返回此错误（defer 里仍 `storage.Stop`），上层记为关停失败。metadata 存在但 `IsInvalid` 为真则返回 nil —— 明确标记为无效的索引不会尝试上传。`o.backup` 返回 `errSaveInProgress` 时当作成功并记 info 日志，这是唯一一种被压平为 nil 的备份错误；其它错误（对象存储失败、tar 失败、writer 关闭失败）返回给上层。`finalize` 把 `ctx.Err()` 中 `context.Canceled` 变成 nil，其它保留。最后 `o.storage.Stop(ctx)` 若返回错误，与原错误 `errors.Join` 一起返回。

### 与备份内部的一致性检查

`o.backup` 本身在走目录前后各 `os.Stat` metadata 一次，比较 `SameFile`、`ModTime`、`Size`，变了就报 “metadata changed during backup”。在同一 in-place 布局下，如果遍历中见到比遍历前 metadata 的 mtime 更新的普通文件，会以 `errSaveInProgress` 失败并中止上传。PostStop 闭包把 `errSaveInProgress` 视为正常跳过（远端已有，或者那是恢复或迁移拷贝留下的 mtime），不会让关停因为 mtime 语义而失败；而真正的“备份期间 metadata 变化”在停止时理论上不会出现，因为 agent 进程已停，但若仍出现，它是一个普通错误被上报。

### 与 PreStop、Stop 的顺序关系

sidecar 的 `run` 只实现了空的 `PreStop`、关服务端和观测系统的 `Stop`，以及转调 `r.so.PostStop(ctx)` 的 `PostStop`。真正关闭存储的 `o.storage.Stop(ctx)` 挂在 observer `PostStop` 的 defer 上。runner 在 sctx 取消后依次调用 `PreStop`、`Stop`、`PostStop`，因此顺序是“停止对外服务（`server.Shutdown`）、再做最终备份、最后在 PostStop 返回前释放存储”。对外请求不会在备份期间继续进来，而备份需要的存储通道仍在。gRPC `handler.New(handler.WithStorageObserver(so))` 在 `PostStop` 期间仍可被调用。

### 参数的实际含义

`WithBackupDuration` 存进 `o.checkDuration`，驱动 `startTicker` 里的 `time.NewTicker(o.checkDuration)`，即周期性检查 metadata 并请求备份的间隔。`WithPostStopTimeout` 存进 `o.postStopTimeout`，PostStop 用它做两件事：推导 ticker 间隔（`postStopCheckInterval`）以及判定写入静默是否足够久。配置里这两个值来自 `pkg/agent/sidecar/config`，在 `usecase/sidecar/sidecar.go` 装配时分别以 `AutoBackupDuration` 与 `PostStopTimeout` 喂给 `observer.WithBackupDuration` 与 `observer.WithPostStopTimeout`。`WithWatch`、`WithTicker` 只控制 `Start` 阶段是否启动常规 watcher 与 ticker；PostStop 自己新建 watcher 与 ticker，不受这两个开关影响。

### 测试怎么钉住这些行为

`observer_test.go` 里有 `TestPostStopCheckInterval`：验证除数 5、封顶 2s、下限 1ns，以及典型值。`signalHook` 在 `BeforeProcess` 里向测试通道发信号，让 `o.backup` 停在钩子处可控地保持“备份进行中”，用来观察并发备份的跳过行为。`TestObserver_startBackupLoop_saveInProgressNotReported` 验证备份循环不把 `errSaveInProgress` 当错误上报。其余 `TestObserver_backup_*` 覆盖备份主体在 origin 布局、metadata 变化、关闭错误等情况下的返回值，从而决定 PostStop 闭包会拿到什么错误。测试一般直接构造 `observer` 并注入假存储、临时目录与 metadata，不依赖真实网络。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f66-poststop-state" data-kind="step-machine" data-title="PostStop 的状态推进：等信号或静默 → 读 metadata → 备份一次 → defer 关存储"></figure>

<figure class="wiki-viz" data-viz="vald-f66-poststop-timeline" data-kind="timeline-gantt" data-title="关闭后的时间轴：写入静默窗口、最终备份与 PostStop 返回后的存储关闭"></figure>

用一段带数字的推演走一遍。设 `PostStopTimeout=2m`，ticker 间隔为 `min(2m/5, 2s)=2s`。t0 时刻关闭信号到达，`PostStop(ctx)` 被调用，`last` 初始化为 t0，watcher 在 `o.watchDirs()` 上启动。情形一：t0+5s 时 agent 写完 metadata.json，watcher 回调 `f` 识别出它是 metadata 路径，向 `ch` 非阻塞放入信号并返回；主循环的 `<-ch` 分支立即 `return backup()`，此刻不等静默，`backup` 读到的 metadata 有效，于是调 `o.backup(ctx)`，tar 与上传完成后返回 nil，`PostStop` 的 defer 执行 `o.storage.Stop(ctx)`，随后返回 nil。一次推演里每个状态的变化：`last` 只在普通文件事件上改写，metadata 事件不碰它；`ch` 至多容纳一个信号；ticker 到期只读 `last`；真正改变外部世界的是 `o.backup(ctx)`，它把目录打成 tar 上传，成功后对象才出现；最后 defer 改的是存储的连接状态。可以把这几件东西的心智模型分开：`last` 与 `ch` 是同一进程内的同步原语，ticker 是时间推进器，`o.backup` 是副作用，`o.storage.Stop` 是收尾。

情形二：关闭后目录里没有新的 metadata 事件，但 t0+3s 时 agent 又写了一个普通文件，`f` 走非 metadata 分支：`last.Store(t0+3s)`，并尝试 `watchOrigin`。ticker 在 t0+2s、+4s、+6s……到期，主循环读到 `time.Since(last)` 依次为不到 1s、约 1s、约 3s……只要不超过 2 分钟就继续等。直到某次 ticker 到期时 `time.Since(last)` 严格大于 2 分钟，才 `return backup()`。这给出等待上界：最后一次写入时间加 `PostStopTimeout` 再加一个 ticker 间隔。若 t0 之后从没写过普通文件，`last` 始终是 t0，于是第一个满足 `time.Since(t0) > 2m` 的 ticker 点触发备份。

情形三：等待期间 `ctx` 被取消。主循环 `<-ctx.Done()` 返回 `finalize()`，若错误是 `context.Canceled` 则得到 nil，defer 里停 watcher、取消 wctx、停 ticker，最后 `o.storage.Stop(ctx)`；没有备份发生，桶关闭。若取消原因是期限超出，`finalize` 返回该错误，与 `storage.Stop` 的错误（若有）合并。可见进程能否等到最终备份，完全取决于调用方给的 ctx 活多久。

情形四：`backup` 闭包读到 metadata 但 `IsInvalid` 为真，记 warn 返回 nil，`PostStop` 正常结束并关存储，不上传。若 `metadata.Load` 报错，返回该错误，同样关存储再返回错误。若 `o.backup(ctx)` 返回 `errSaveInProgress`，闭包记 info 后返回 nil，视为已跳过；若返回的是上传错误或 tar 错误，闭包把它返回给 `PostStop`，`PostStop` 不会再用 ticker 重试，直接进入 defer 关存储。这就是一次 PostStop 只触发一次备份的数据变化全景。

## 关键取舍

- **ticker 只做兜底、metadata 事件是快路径。** 没有事件时靠静默超时兜底，有事件时立即备份；合并成一个总是等静默的规则会让 metadata 落盘后还白等两分钟，合并成一个总是不等静默的规则又可能在写入中途打包。
- **用自定义关闭 watcher 而不是复用后台备份循环。** 后台循环的 `requestBackup` 通道容量为 1、满了就丢弃，备份进行中还会因 `errSaveInProgress` 被跳过；专用关闭 watcher 只关心一次最终尝试，自己持有局部通道与静默时间戳，语义更窄也更可预测。
- **只尝试一次，不重试。** 失败就把错误返回并关存储；是否还有时间重试由上层终止宽限期决定，源码没有内建重试循环。
- **`WithBackupDuration` 管常规周期，`PostStopTimeout` 管关停静默。** 两个时长名字容易混：前者是 `startTicker` 的检查周期，后者是 PostStop 的阈值与 ticker 推导来源。
- **defer 关存储。** 无论成功、跳过还是失败，存储都在 `PostStop` 返回前关闭；因此 PostStop 必须自给自足，不能在返回后再依赖存储。

## 边界与常见误解

- **“最终备份在 sidecar 的 `PreStop` 里做”不成立。** `usecase/sidecar` 的 `run.PreStop` 是空实现；真正执行最终备份的是 `run.PostStop`，它转调 observer 的 `PostStop`。
- **“PostStop 会一直重试到成功”不成立。** 循环里两个触发分支都是 `return backup()`，一次只尝试一次；读 metadata 出错或上传失败都直接返回错误并经 defer 关存储。
- **“静默窗口由 `WithBackupDuration` 控制”不成立。** `WithBackupDuration` 存进 `o.checkDuration`，只用于 `startTicker` 的周期；PostStop 的静默判定与 ticker 推导用的是 `o.postStopTimeout`（默认 `2m`）。
- **“metadata 事件也要等静默超时”不成立。** `ch` 分支直接 `return backup()`，不检查 `last`；只有 ticker 分支才比较 `time.Since(last) > o.postStopTimeout`。
- **“关停时会复用正在跑的备份循环”不成立。** PostStop 自建 watcher 与 ticker，回调写到局部 `ch` 与局部 `last`，与后台的 `o.ch` 无关。
- **“目录持续被写时 PostStop 一定会备份”不成立。** 每次非 metadata 写入都刷新 `last`，只要写入持续到 `postStopTimeout` 尚未静默就不会触发；若持续到 ctx 被取消，则备份不会发生，函数返回 nil 或期限错误。
- **“ctx 以 context.Canceled 结束就算关停失败”不成立。** `finalize` 把 `context.Canceled` 归一为 nil，只有期限超出等其它错误才上报。
- **“storage.Stop 在 Stop 阶段才执行”不成立。** observer 的 `PostStop` 末尾经 defer 调用 `o.storage.Stop(ctx)`，保证最终备份时存储还开着、之后必被关闭。
- **“空目录根本不会进入 backup”不成立。** `last` 初始化后若没有事件，ticker 在超过 timeout 后仍会触发 `backup` 闭包，只是 `metadata.Load` 读不到文件会返回错误；只有 metadata 标记为无效时才静默跳过。
- **“PostStop 一定会上传一份新对象”不成立。** 元数据标记无效、metadata 读取失败、`errSaveInProgress` 被压平、ctx 在触发前被取消、或备份本身失败，都不会产生新对象；只有 `o.backup` 成功返回才提交。

## 源码落点

| 路径与符号 | 关注点 |
| --- | --- |
| `pkg/agent/sidecar/service/observer/observer.go` | `PostStop` 的 watcher、`ch`、`last`、ticker 与 `backup` 闭包；`Start`、`startTicker`、`startBackupLoop`、`onWrite`、`onCreate`、`requestBackup`、`postStopCheckInterval` |
| `pkg/agent/sidecar/service/observer/option.go` | `defaultOptions` 的 `10m`/`2m` 默认值，`WithPostStopTimeout`、`WithBackupDuration`、`WithWatch`、`WithTicker` |
| `pkg/agent/sidecar/usecase/sidecar/sidecar.go` | 装配 observer 选项、空的 `PreStop`、`Stop` 只关服务端与 observability、`PostStop` 转调 observer |
| `internal/runner/runner.go` | 取消后依次调用 `PreStop`、`Stop`、`PostStop` |
| `pkg/agent/sidecar/service/observer/observer_test.go` | `TestPostStopCheckInterval`、`signalHook`、`TestObserver_startBackupLoop_saveInProgressNotReported` |

## 参考

- [observer.go：PostStop 与 observer 生命周期](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/observer.go)
- [observer/option.go：默认时长与开关](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/option.go)
- [usecase/sidecar/sidecar.go：sidecar 模式装配与 Stop/PostStop 路由](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/usecase/sidecar/sidecar.go)
- [observer_test.go：PostStop 相关断言](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/observer_test.go)

## 与主核 / AI 的关系

关停阶段的最终备份对任何需要“下线前落盘”的服务都有参考价值：一是把触发条件分成快路径（元数据落盘事件）与兜底路径（写入静默超时）；二是在关停期间另起一套只服务于退出的观察者，而不是寄希望于后台循环在最后一刻还能被唤醒；三是把资源释放挂在收尾的 defer 上确保顺序。数据库的检查点与刷脏页、训练任务的最终 checkpoint 上报面临的都是同一个问题：取消信号之后还留多少时间、由谁保证最后一次写入完成。
