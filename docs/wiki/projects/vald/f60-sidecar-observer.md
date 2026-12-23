---
project: vald
feature: sidecar-observer
title: sidecar observer：按 metadata.json 事件与定时检查触发索引目录备份
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/sidecar/service/observer/observer.go
    symbols: [StorageObserver, observer, New, Start, PostStop, startTicker, startBackupLoop, onWrite, onCreate, isValidMetadata, terminate, requestBackup, indexDir, watchDirs, originDir, postStopCheckInterval, errSaveInProgress]
  - path: pkg/agent/sidecar/service/observer/option.go
    symbols: [defaultOptions, WithBackupDuration, WithWatch, WithTicker, WithPostStopTimeout]
  - path: pkg/agent/sidecar/usecase/sidecar/sidecar.go
    symbols: [sidecar, Start, Stop]
  - path: pkg/agent/internal/metadata/metadata.go
    symbols: [Load, Metadata, IsInvalid, AgentMetadataFileName]
  - path: pkg/agent/sidecar/service/observer/observer_test.go
    symbols: [TestObserver_backup_originLayout, TestObserver_onWrite_originMetadata, TestObserver_startBackupLoop_saveInProgressNotReported, TestPostStopCheckInterval]
---

# sidecar observer：按 metadata.json 事件与定时检查触发索引目录备份

## 先讲个场景

线上三节点集群里，左侧的 agent 一直在写向量，建好的索引最终要出现在同一个目录树里。运维的诉求听上去很朴素：索引一落盘就该被备份到对象存储，而且不要靠人工定时打包。把这句话翻成代码会遇到几个必须回答的问题：目录里哪一次写入才算“落盘完成”；如果文件系统的事件丢了或合并了怎么办；备份正跑着时又来了新的事件，是排队还是丢弃；Pod 被删的时候怎么保证最后一版能送走。vald 的 sidecar observer 就是围绕这四个问题搭起来的：它的主循环并不自己写文件，而是把目录事件、定时检查与关闭前兜底收敛成“请求一次备份”，真正的打包上传交给另一条路径完成。读懂它的关键是认清**什么信号会触发备份**，以及**信号丢了为什么不一定丢数据**。

## 一句话职责

`StorageObserver` 监听索引目录里的 `metadata.json` 写入事件，结合定时检查与进程关闭前的最后等待，向备份循环投递请求；它只决定“什么时候值得备份”，不负责文件如何打包与上传。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f60-sidecar-observer-triggers" data-kind="flow-chart" data-title="三条触发路径：写入事件、定时检查、关闭前兜底"></figure>

<figure class="wiki-viz" data-viz="vald-f60-sidecar-observer-timeline" data-kind="timeline-gantt" data-title="写入与备份的时间关系：备份在后台循环里串行执行，不会与写入共享栈"></figure>

<figure class="wiki-viz" data-viz="vald-f60-sidecar-observer-machine" data-kind="step-machine" data-title="从目录事件到出队列：元数据是信号，索引目录则是覆盖对象"></figure>

observer 由 `New(opts ...Option)` 构造，默认选项包括 `WithBackupDuration("10m")`、`WithPostStopTimeout("2m")`、`WithWatch(true)` 与 `WithTicker(true)`。它持有四类东西：一个 `watch.Watcher`、一个 `errgroup.Group`、一个 `storage.Storage`（打包与上传的落点）、以及容量为 1 的 `chan struct{}`。`Start` 依次启动 watcher、ticker、storage 与备份循环，再把各路返回的错误通道汇入一条 `ech` 交给上层；四路通道里任何一路返回非空错误，都会被转发到 `ech`，由调用方决定是否上报。如果某一路启动阶段就失败，`Start` 会关闭 `ech` 并立刻把错误返回，不会留下只启动了一半的后台工作。

触发信号有两个来源：watcher 的 `onWrite`/`onCreate` 回调，以及 `startTicker` 里定时读一次 `indexDir()` 的元数据。两者都只在文件读得出来、且 `IsInvalid` 为假时调用 `requestBackup`。真正的备份动作在 `startBackupLoop` 这个独立 goroutine 里，`select` 依次等 `ctx.Done()` 与 `<-o.ch`，收到信号就调用 `o.backup(ctx)`。所以“监听索引目录”的准确含义是：**观察者监听的是元数据文件这个信号，而备份覆盖的目录范围另由 `indexDir()` 决定**。它只读元数据并检查 `IsInvalid`，不打开索引或映射文件核对字节数，也不关心文件是 Faiss 的单文件索引还是 NGT 的若干图文件；它与 Faiss 还是 NGT 的索引无关；元数据的缺失、空文件、空 JSON 与格式错误由 `metadata.Load` 分别返回错误，能解析但被标为无效的文件则交给触发逻辑按“不备份”处理。真正决定目录里要打包哪些文件的，是备份函数对活动目录的整体遍历，触发侧只提供一个“现在可以去看一眼”的时机。

关闭路径单独成章。`PostStop` 不依赖运行期的 watcher 与信道，而是新建一个只服务于关闭过程的 watcher：元数据路径的事件会往本地信道发信号；非元数据路径的事件只更新 `last` 原子时间戳；定时器每隔 `postStopCheckInterval` 醒一次，若距最近一次非元数据写入超过 `postStopTimeout`，才调用一次备份。这条路径的意义是等 agent 的写入安静下来，才去打最后一份包。运行期与关闭期的分歧只发生在收尾取舍上：前者追求每次有效落盘都尽快备份，后者宁可多等一个安静窗口，也不愿在 agent 仍在写索引时给半成品打标签。

## 数据结构长什么样

observer 的私有字段决定了它能做什么：`w` 是文件 watcher，`eg` 是它与各 goroutine 共用的错误组，`storage` 提供 `Writer`，`ch` 是容量 1 的信号信道，`dir` 与 `metadataPath` 是监听根与元数据位置，`hooks` 是备份前后的扩展点，`checkDuration`、`postStopTimeout`、`watchEnabled`、`tickerEnabled` 是开关与时间参数。默认选项把它们初始化为两个时间：备份周期取 `WithBackupDuration("10m")`，关闭等待取 `WithPostStopTimeout("2m")`，两个开关默认真；`WithWatch` 与 `WithTicker` 让侧车可以关掉事件监听或定时器，只保留另一半。上层 `sidecar.go` 里 `observer.WithTicker(cfg.AgentSidecar.AutoBackupEnabled)` 接的是自动备份开关，`observer.WithBackupDuration` 接的是自动备份的时长；这两个配置名与观察者字段名并不一一对应，读配置时别按字段名去猜开关名。钩子 `hooks []Hook` 的接口是 `BeforeProcess(ctx, *BackupInfo) (context.Context, error)` 与 `AfterProcess(ctx, *BackupInfo) error`，`BackupInfo` 里装着起始时间、结束时间、存储信息和写出字节数，观察者本身不填这些数值，它只是在调用备份前后按顺序执行。

目录布局的判断全落在函数上：`originDir()` 在根目录下拼出 `origin`；`indexDir()` 先看 `<dir>/origin/metadata.json` 是否存在，存在就返回 origin 布局并标记 `inPlace=true`，否则退回根目录；`watchDirs()` 同样按 origin 是否已存在决定监听一个还是两个目录。这里的 `inPlace` 不是旁观者的猜测，而是由“origin 下有没有元数据”推断出的写入方式：有则说明当前一代正被原地改写，这会让备份函数启用更严格的顺序检查。元数据文件在根目录与 origin 下是同一个名字，备份或恢复时用哪一份由这个判定函数统一决定，别处不再各自拼路径。`inPlace=true` 时，根目录下的 `metadata.json` 反而是 agent 不再使用的旧副本，观察者的 `isMetadataPath` 却仍接受两种位置，因为事件可能来自旧路径，校验的是事件指向的那份文件。

watcher 的创建位置也说明了它的角色：`New` 里用 `watch.WithOnWrite(o.onWrite)` 与 `watch.WithOnCreate(o.onCreate)` 注册回调，监听目录来自 `watchDirs()`。它**不递归**子目录，因此后来才出现的 `origin` 目录必须靠 `onCreate` 中的 `watchOrigin` 调 `w.Add(name)` 补上；若既不预先监听又不补加，origin 下的元数据事件就永远不会到达回调。运行期的元数据校验走 `isValidMetadata`，它内部就是 `metadata.Load(path)` 再取反 `IsInvalid`；读失败时把错误返回给 watcher，读成功但标为 invalid 时调用 `terminate()`，向自身发送 `SIGTERM` 并返回结果。因为文件系统通知不携带内容，回调每次都要重新打开文件确认它是有效的元数据，这也让一次晚到的通知仍能正确判断当前状态。每次事件只携带一个文件名，没有附带内容或大小；所以进入 `onWrite` 后的一切判断都基于对当前文件的重新读取，这从根上决定了它只能对“此刻”的元数据做决定，无法回放历史通知。

## 怎么实现的

### 把事件转成信号

`onWrite` 首先用 `isMetadataPath(name)` 过滤：只有根目录的 `metadataPath` 与 origin 下的 `AgentMetadataFileName` 算是“元数据”。普通索引文件和两份 KVS 即使被改写，也只返回 `nil`，不会自行嵌套打包。`onCreate` 多做一步：先 `watchOrigin(o.w, name)`，当事件名正好是 origin 目录且它确实存在时调用 `w.Add`，这样后续写入 origin 的元数据也能被看到，再走与 `onWrite` 相同的校验流程。两条回调都是“先判是不是元数据、再决定要不要请求备份”；唯一不做备份的动作是 `terminate`，它只向自己发信号。

### 校验元数据并在无效时终止

`isValidMetadata` 把读取错误与内容无效分成两种结果：前者让回调返回错误，由 watcher 把错误交给上层；后者调用 `terminate()`。`terminate` 通过 `os.FindProcess(os.Getpid())` 拿到自己再发 `syscall.SIGTERM`，它不是同步退出，也不是调用备份。这样设计的原因是：一份被明确标为 invalid 的元数据意味着 agent 自己都不认为目录可用，顺着它打包只会把坏文件固化进备份；而读取失败可能只是文件正在被替换的瞬时状态，交给上层重试更合适。事件路径与 ticker 路径在这里的处理**并不相同**：`startTicker` 遇到无效元数据只记警告然后 `continue`，不会终止进程。

### 容量为 1 的请求信道

`requestBackup(ctx)` 用 `select` 尝试把 `struct{}` 送进 `o.ch`，若通道已满就只写一条 Debug 日志并返回 `nil`。调用方永远不阻塞：watcher 回调不会被备份速度拖住，ticker 也不会因为备份慢而堆积 goroutine。代价是并发来的多个请求会合并：容量 1 只能记住“还有一次待办”，多出来的信号被丢弃。被丢掉的只是重复的通知，不是目录内容——备份循环处理完前一次之后取到那个信号，会重新读当时最新的目录，所以中间漏掉的通知不会造成永久遗漏，只要后续还有事件或定时检查。

### 独立的备份循环

`startBackupLoop` 先给 `o.ch` 分配容量 1 的通道，再起一个 goroutine 在 `for` 里 `select`。收到信号就执行 `o.backup(ctx)`：若错误是 `errSaveInProgress`，说明目录正处于 agent 原地写入的中间状态，记一条 Info 后 `continue`，交给下一次机会；其他错误记 Error 并通过 `ech` 上报，但循环本身继续运行。这与“watcher 回调直接调 backup”有本质区别：上传可能很慢，放进独立循环不会卡住事件处理；错误也只上报、不终止整个 sidecar。

### 定时检查为何与事件并存

`startTicker` 每次到点都重新读 `indexDir()` 的元数据，检查无误后调用同一个 `requestBackup`。事件路径依赖文件系统通知的可靠性与合并行为；定时检查提供了一条兜底路径，即使某次写入事件没有到达或没有产生事件，也能在下一个周期补上。两条路都只做校验与投递，不做打包；它们共享同一个容量 1 的通道与同一个备份循环。这意味着即使事件与定时器几乎同时触发，最终也只会有一次备份启动，而不会出现两份并发的上传。

### 关闭前的另一种监听

`PostStop` 的实现与运行期不同：它把 `ctx` 包成可取消的 `wctx` 新建 watcher，用 `f` 作为 `OnWrite` 与 `OnCreate` 的共同回调。`f` 遇到元数据路径就非阻塞地往本地 `ch`（容量 1）发信号并返回；遇到其他路径则用 `last.Store(time.Now().UnixNano())` 记录最近一次非元数据写入的时间。遇到别的路径则只做两件事：元数据以外的新目录交给 `watchOrigin` 补监听，其余路径把 `last` 原子变量更新为 `time.Now().UnixNano()`。主循环 `select` 三路：`ctx.Done()` 直接返回；`ch` 收到信号就调用一次备份；定时器到点则比较 `time.Since(time.Unix(0, last.Load()))` 与 `postStopTimeout`，超过才备份，并且比较用的 `last` 只由非元数据路径刷新，因此元数据自身的反复写入不会把静默计时一遍遍重置。`postStopCheckInterval(timeout)` 取 `timeout/5`、封顶 2 秒、下限 1 纳秒，避免 `time.NewTicker` 因非正数而恐慌。关闭路径里还有两处注释值得记住：它的本地 `ch` 永远不关闭，因为 `metadata.Store` 会连续发出多个事件，关掉的通道再发送会触发恐慌；它也不在回调里做阻塞发送，而是与运行期一样用非阻塞投递加容量 1 的缓冲。

### 关闭路径上的错误豁免

关闭路径上的 `backup()` 闭包先 `metadata.Load(mpath)`：读取失败记警告并返回该错误；`IsInvalid` 为真直接返回 `nil`（跳过但不报错）；随后调用 `o.backup(ctx)`，若返回 `errSaveInProgress`，注释说明这与恢复或迁移复制留下的新 mtime 有关，远端已有这份数据，于是只记 Info 并返回 `nil`。最后 `PostStop` 用 defer 调 `o.storage.Stop(ctx)`，把停止存储时的错误与主流程的错误用 `errors.Join` 合并，因此即便备份本身成功，存储关闭失败也会被上报；反过来，备份被豁免而返回 `nil` 时，停止存储的错误照样不会被吞掉。

### 上下文取消与函数返回

`finalize` 这个局部函数统一了两条 goroutine 的取消语义：当 `ctx.Err()` 存在且不是 `context.Canceled` 时原样返回（例如超时），取消则视作正常结束。ticker 与备份循环都在 `for` 里先 `select` 上下文再处理业务，所以进程退出时不会留下卡在 `ech` 发送上的 goroutine。运行期 `observer.Start` 还要把 watcher、ticker、storage、备份循环四路错误汇总：它自己在 errgroup 的 goroutine 里循环读取四个通道，仅当 `err != nil` 才写入 `ech`，并在 `ctx.Done()` 时返回上下文错误。

### 布局选择与补监听

`watchDirs()` 只在构造时求值一次：根目录总在，`origin` 存在时才加入。这让启动早期不需要对不存在的路径做监听；后来出现的 `origin` 由 `onCreate` 补加。同样的判断也用于备份范围：`indexDir()` 若看到 `origin/metadata.json`，说明 agent 现在往 origin 里写（CoW 布局的原地写版本），就返回 `inPlace=true`，备份进入 origin 布局下的“文件比元数据新”检查；否则返回根目录与 `inPlace=false`。所以同一个 observer 既能监听也能备份，但它始终只处理一个活动目录。

### 与备份本身的分界

observer 在收到信号后调用 `o.backup(ctx)`，该函数虽然定义在这个文件里，却承担了另一类职责：选定目录、写入对象存储、tar 打包、前后两次 `stat` 元数据、取消写入器等。本页只关心“谁在什么时候发出调用”“调用失败后怎么办”。信号侧的失败策略与备份侧的一致性检查是两层不同的保护：前者防止无效元数据被固化，后者防止半途被打断的目录被当成完整一代。阅读源码时把这两层分开，就不会把 `backup` 里复杂的撤销逻辑误认为触发条件的组成部分。

### 错误如何到达调用方

运行期埋着几条错误通道：watcher 回调返回的错误、ticker 的 `ech`、备份循环的 `ech`、存储启动返回的 `ech`。`Start` 把所有非空错误从一条 `ech` 转发给上层，但有一个例外：`errSaveInProgress` 在备份循环里被消化掉（只记 Info 并 `continue`），不会进入这条通道；关闭路径上它也被当作正常情况忽略。这样做的原因写在源码注释里：恢复或迁移留下的新时间戳会让每个周期都看起来像“保存进行中”，若把它当错误上报，会在进程退出时把整次关闭变成失败。

## 一次操作里数据怎么变

设想 agent 完成一代索引的保存：先写索引与 KVS，最后经 `metadata.Store` 写出 `metadata.json`。这一步触发 watcher 的写入事件，`onWrite` 识别出元数据路径，调用 `metadata.Load` 读取成功且 `IsInvalid` 为假，于是 `requestBackup` 把信号放进容量 1 的通道。若此时备份循环正在处理上一次请求，通道里留着一个待办信号，其余并发通知被丢弃；若循环空闲，它会立刻被唤醒并进入 `backup`。从这一刻起，数据的变化发生在另一个函数的职责里：observer 的状态没有改变任何文件，它只是在等待下一个事件或定时检查。

备份进行中，agent 可以继续写下一代；本地目录继续变化，而 observer 的通道可能再次收到信号。备份循环串行执行，因此第二份备份不会与前一份并行上传；前一次若因 `errSaveInProgress` 或元数据前后不一致被拒绝，它不会上报成致命错误，等下一次事件或 ticker 周期再试。等到进程收到停止信号，`PostStop` 换成自己的 watcher：它等待非元数据写入安静超过 `postStopTimeout` 或在元数据事件到来时，调用一次备份并校验结果；随后停止存储。注意这条关闭路径并不复用运行期的通道与 goroutine，而是新建一个局部 watcher、一个局部信号通道与一个按 `postStopCheckInterval` 到点的定时器，结束后通过 `defer w.Stop` 收尾。整条链路里，磁盘上的内容只被 agent 与备份流程改变，observer 维护的只是信道、开关与时间戳这几项控制状态；因此分析一次备份是否发生时，应该分两个问题看：通知有没有送达，以及送达之后的备份能否通过自身的检查并上传成功。通知可能因通道满而被丢弃，检查可能因目录正在被改写而拒绝，上传可能因网络问题而失败；三者各有自己的重试点，不能把它们压成一个“备份任务失败”的笼统说法。

## 关键取舍

- **信号驱动而不是轮询打包。** 事件让备份及时，ticker 让遗漏可补；两者都不在回调里执行传输，避免 watcher 被慢盘拖住。换来的是必须接受“通知可能合并”的语义，所有判断都要在 `backup` 里重新做。
- **通道容量 1 的非阻塞投递。** 简洁、不会阻塞事件线程；代价是并发请求被合并。生产者不关心是否成功入队，只保证自身不阻塞，而消费者每次处理都是基于当时最新的目录。
- **无效元数据终止进程，读取失败只返回错误。** 前者避免顺着坏元数据打包，后者容忍文件替换过程中的瞬时读失败。同一情形在 ticker 路径只跳过，说明两条路径的严格程度并不完全相同。
- **关闭前改用独立的等待策略。** `PostStop` 不依赖运行期状态，通过记录非元数据写入的时间来判断“已经安静”，并在 `errSaveInProgress` 时视为正常跳过，这是为了不让恢复或迁移留下的 mtime 把退出变成失败。这种独立性的代价是两条路径的细节需要分别维护，例如无效元数据在运行期事件里终止进程、在定时检查里只跳过、在关闭路径里返回成功。
- **只监听，不判断内容完整。** observer 只读元数据并检查 `IsInvalid`，不打开索引或映射文件核对字节数；一个目录是否真的能恢复，仍要由备份函数的一致性与后端自身的加载逻辑把关。

## 边界与常见误解

- **“索引文件一写就备份”不成立。** 只有 `metadata.json` 写到指定路径、能被解析且 `IsInvalid` 为假，才会请求备份；索引与 KVS 的写入事件被明确忽略。
- **“onWrite 会阻塞直到打包完成”不成立。** 回调只投递信号；打包与上传发生在 `startBackupLoop` 的 goroutine 里，watcher 与 ticker 不等待它。
- **“信号满了就会丢数据”不成立。** 被丢弃的是重复通知；备份每次读当时目录，只要还有事件或定时检查，内容不会被永久略过。
- **“origin 会自动被监听到”不成立。** watcher 不递归，origin 只在启动时已存在或之后由 `onCreate` 补加时才被监听。
- **“关闭路径和运行期完全一样”不成立。** `PostStop` 自建 watcher，用非元数据写入时间判断安静；遇到 `errSaveInProgress` 与 `IsInvalid` 的处理也与运行期不同。
- **清单说法需要修正。** 特性清单把触发描述为“文件写入事件、定时 ticker、关闭前兜底”，实际源码中前两者都要求元数据可读且有效，第三条也先 Load 元数据；并非任何索引文件写入都会出发备份。尤其要区分“目录里发生了写”与“值得打一份包”：前者每天可能成百上千次，后者只在元数据完成、或周期到达且内容有效时才成立。
- **文件系统事件的类型是平台相关细节。** 代码只通过 watcher 的 `OnWrite` 与 `OnCreate` 两个回调接收通知，具体由哪个事件触发、是否合并，是底层 `internal/file/watch` 的行为；本页的结论只建立在回调收到 `name` 之后 observer 如何处理之上。
- **`ch` 永远不会被关闭。** 运行期的通道由 `startBackupLoop` 创建后只被 `requestBackup` 写入、被循环读取，没有关闭点；正的写入方都先判上下文，关闭发生时 goroutine 会通过 `ctx.Done()` 退出，不会向已关闭通道发送。

## 源码落点

| 路径与符号 | 作用 |
| --- | --- |
| `pkg/agent/sidecar/service/observer/observer.go` 的 `New`、`Start` | 装配 watcher、ticker、storage 与备份循环，并汇集错误通道 |
| 同文件 `onWrite`、`onCreate`、`isValidMetadata`、`terminate` | 事件过滤、元数据校验与无效时的自终止 |
| 同文件 `requestBackup`、`startBackupLoop` | 容量 1 的非阻塞投递与独立备份循环 |
| 同文件 `startTicker`、`PostStop`、`postStopCheckInterval` | 定时检查与关闭前的安静等待兜底 |
| 同文件 `indexDir`、`originDir`、`watchDirs` | 活动目录与监听目录的布局判定 |
| `pkg/agent/sidecar/service/observer/option.go` | 默认时长、开关与选项 |
| `pkg/agent/internal/metadata/metadata.go` 的 `Load` | 元数据读取与 `IsInvalid` 的来源 |

## 参考

- [observer 服务实现：事件回调、定时检查、备份循环与关闭路径](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/observer.go)
- [observer 选项与默认值：备份周期、关闭等待与两个开关](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/option.go)
- [agent 元数据格式、Load 与 Store 的原子写入](https://github.com/vdaas/vald/blob/master/pkg/agent/internal/metadata/metadata.go)
- [sidecar 用例装配：把配置项接到 observer 与存储上](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/usecase/sidecar/sidecar.go)
- [observer 测试：origin 布局、保存进行中与关闭检查间隔](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/observer_test.go)

## 与主核 / AI 的关系

对外的备份系统常被写成“文件变化就上传”，但真正的难点在通知与一致性：通知可能重复、合并、丢失，而数据可能正在被改写。sidecar observer 给出的思路是把**触发**与**搬运**拆开：触发侧只做廉价的校验与投递，搬运侧自己重新检查状态；并在关闭时用另一套静止判断兜底。这套结构与主核里“预写日志通知、提交阶段自查”的分工相似，也可用于 AI 服务中模型文件与索引文件的快照。读这一页时还要记住它的边界：observer 不写任何索引文件，也不判断目录内部是否完整，那些都属于备份函数与 agent 自己的保存协议。
