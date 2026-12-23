---
project: vald
feature: initcontainer-restorer-restore
title: "initcontainer 的 restorer 恢复流程：先把索引拉回本地，再让主容器启动"
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/sidecar/service/restorer/restorer.go
    symbols: [Restorer, restorer, New, Start, PreStop, startRestore, restore]
  - path: pkg/agent/sidecar/service/restorer/option.go
    symbols: [Option, defaultOptions, WithErrGroup, WithDir, WithBlobStorage, WithBackoff, WithBackoffOpts]
  - path: pkg/agent/sidecar/usecase/initcontainer/initcontainer.go
    symbols: [run, New, Start, PreStop, Stop]
  - path: pkg/agent/sidecar/usecase/sidecard.go
    symbols: [New]
  - path: internal/backoff/backoff.go
    symbols: [backoff, Backoff, Do, doRetry, retry, nextDuration, addJitter, Close]
  - path: internal/file/file.go
    symbols: [WriteFile, writeFileWithContext, Join]
---

# initcontainer 的 restorer 恢复流程：先把索引拉回本地，再让主容器启动

## 先讲个场景

一个 agent Pod 被重新调度到新节点，本地的索引目录是空的，只有对象存储里留着一份之前 sidecar 上传的备份。如果主容器先启动，agent 进程会在空目录上初始化一份新索引，等到 sidecar 的空闲时刻再把备份拉回来，两者就会打架；如果恢复和主容器并行，agent 可能在目录只写了一半时就打开它。vald 的选择是把恢复放进 **initcontainer**：在同一个 sidecar 镜像里换一个模式启动，Pod 的 `initContainers` 先于主容器运行，这个容器把对象存储里的备份拉回本地目录，**进程退出**之后 kubelet 才启动主容器。这样主容器里的 agent 一启动，索引就已经在盘上了。本页拆开这条路径：谁在什么时机拉起恢复、对象不存在为什么不算失败、失败时如何清掉写了一半的文件、退避重试为什么放在函数外面、以及为什么恢复完要给自己发一个 SIGTERM。

## 一句话职责

`restorer` 把对象存储里的备份归档取回并解包到 `WithDir` 指定的目录：`Start` 先启动 `storage`，再在一个 goroutine 里用可选退避反复执行 `restore`，逐条解 tar 并用 `file.WriteFile` 不覆盖地落盘；无论成功失败，结束后向本进程发 `SIGTERM`，使 initcontainer 进程退出、kubelet 放行主容器。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f63-restorer-sequence" data-kind="sequence-diagram" data-title="initcontainer 的恢复时序：拉流、解包、落盘都发生在进程 SIGTERM 之前"></figure>

Pod 里这个 initcontainer 的定义（chart 模板 `statefulset.yaml` 的 `initContainers`）只是一个普通容器：镜像取 sidecar 的镜像，环境变量 `VALD_AGENT_SIDECAR_MODE=initcontainer`，卷里挂载与主容器相同的索引目录。进程入口按 `cfg.AgentSidecar.Mode` 选 usecase：`usecase.New` 用 `config.SidecarMode` 把字符串转成枚举，`INITCONTAINER` 分支返回 `initcontainer.New(cfg)`，其余情况（`SIDECAR` 与未知值）落到 `sidecar.New(cfg)`。因此“initcontainer”不是另一种二进制，而是同一个 sidecar 程序的一个运行模式。

`initcontainer.New(cfg)` 的装配顺序：建共享错误组 `eg := errgroup.Get()`；`blobstorage.New(cfg, eg)` 用 sidecar 配置里同一份 `BlobStorage`、`Filename`、`FilenameSuffix`、`Compress` 建出 `storage.Storage`（s3 或 cloudstorage，加可选的压缩器）；用 `restorer.New` 建 `restorer.Restorer`，传入 `WithErrGroup(eg)`、`WithDir(cfg.AgentSidecar.WatchDir)`、`WithBlobStorage(bs)`、`WithBackoff(cfg.AgentSidecar.RestoreBackoffEnabled)` 与 `WithBackoffOpts(cfg.AgentSidecar.RestoreBackoff.Opts()...)`。随后建 gRPC/REST 服务端与可选的 observability，返回 `&run{...}`。

`run.Start(ctx)` 的顺序是：若有 observability 先启动它；若 `r.rs != nil`，调 `r.rs.Start(ctx)`，它返回 `rsech` 与错误；再 `sech = r.server.ListenAndServe(ctx)`；最后在错误组里起一个 goroutine 轮询 `ctx.Done()`、`rsech`、`oech`、`sech`，把非 nil 错误送进自己返回的 `ech`（`io.EOF` 被当作 nil）。`run.PreStop` 直接路由到 `r.rs.PreStop(ctx)`；`run.Stop` 关服务端与 observability。也就是说，恢复不是在 `run.Start` 里同步阻塞完成的，而是在 restorer 自己的 goroutine 里跑，同时 HTTP/gRPC 服务已经起来。

`restorer.Start(ctx)` 自己也能被当成一个小型运行器：先 `r.storage.Start(ctx)`，再 `r.startRestore(ctx)`，然后起一个 goroutine 把两个子通道上的错误转发到自己的 `ech`；关闭的通道会被置为 nil 以免 `select` 空转。`PreStop` 在 `r.storage != nil` 时调 `r.storage.Stop(ctx)`。

## 数据结构长什么样

`restorer` 结构体有六个字段：`eg errgroup.Group`、`storage storage.Storage`、`bo backoff.Backoff`、`dir string`、`backoffOpts []backoff.Option`、`backoffEnabled bool`。`New` 合并 `defaultOptions`（`WithErrGroup(errgroup.Get())` 与 `WithBackoff(false)`）与传入选项，任一选项出错用 `ErrOptionFailed` 包住返回；只有 `backoffEnabled` 为真时才 `r.bo = backoff.New(r.backoffOpts...)` 建出退避对象，否则 `bo` 为 nil。`WithDir` 对空串不覆盖默认值，`WithBlobStorage` 对 nil 不覆盖。`defaultOptions` 的 `WithBackoff(false)` 说明**没有开启退避时恢复只试一次**。

`Restorer` 接口只有 `Start(ctx) (<-chan error, error)` 与 `PreStop(ctx) error` 两个方法——它不暴露 `restore`，也不返回“恢复完成”的信号；完成与否由进程是否收到 `SIGTERM` 体现。`startRestore` 里有两个通道：`ech := make(chan error, 100)` 用于上报错误；`p, err := os.FindProcess(os.Getpid())` 得到一个指向自己的 `*os.Process`，用来发信号。`backoff.Backoff` 接口在 `internal/backoff/backoff.go`，核心方法是 `Do(ctx, func(ctx) (val any, retryable bool, err error)) (any, error)`；`backoff` 结构体持有 `initialDuration`、`jittedInitialDuration`、`jitterLimit`、`backoffFactor`、`durationLimit`、`maxDuration`、`maxRetryCount`、`backoffTimeLimit`、`errLog` 与一个 `wg`。它的默认值来自 `internal/backoff/option.go` 的 `defaultOptions`：初始 10ms、退避总时限 5m、最大单次间隔 1h、抖动上限 1m、因子 1.5、重试 50 次。

`restore(ctx)` 内部的数据是：`written []string`——本轮尝试新建的普通文件路径清单；管道 `rpr, rpw := io.Pipe()` 与包了上下文的 `pr, pw`；`tr := tar.NewReader(pr)`；以及每次循环的 `header *tar.Header` 与 `target string`。`written` 是这个函数唯一跨迭代累积的状态，它被 defer 捕获：函数以错误返回时逐个 `os.Remove`。`initcontainer.run` 上则有 `eg`、`cfg`、`server`、`observability`、`rs` 五个字段。

把这几组对象对齐看，可以按生命周期分成三层。进程级的只有 `eg errgroup.Group`，它是整个进程共享的错误组，`initcontainer.New` 与 `restorer.New` 拿到的都是 `errgroup.Get()` 返回的同一个对象；`restorer.eg` 只被用来启动两个 goroutine（错误转发与恢复执行），它们都不把尝试级错误返回给它。恢复器级的是 `storage`、`bo`、`dir`、`backoffEnabled`、`backoffOpts`：`storage` 在 `blobstorage.New` 中建好，压缩器与桶都在其中；`dir` 是解包的目标根目录；`bo` 在开启退避时才非 nil。一次尝试级的对象全在 `restore` 函数内部：`written []string`、管道两端的四个包装器、`tar.Reader`、`header`、`target`。它们随函数返回而失效，不会跨尝试共享。`written` 是唯一需要在失败路径被 defer 读取的局部变量，所以它的声明在 `restore` 最前面，defer 紧随其后才建立管道。

`backoff` 结构的字段是纯数值与一个等待组：初始间隔、初始间隔叠加抖动后的值、抖动上限、增长因子、增长的上限阈值、最大间隔、最大重试次数、总时限、是否记错误日志。这些字段在 `New` 时由 `backoffOpts` 填好，之后只在 `nextDuration` 与 `retry` 中读取，不存在并发修改；每次重试循环使用独立的计时器与独立的 `dctx` 期限上下文。`restorer.Start` 返回的 `ech` 容量为 2（供 storage 通道与恢复通道各占一个名额），`startRestore` 的 `ech` 容量为 100，`initcontainer.run.Start` 的 `ech` 容量为 5；这些容量只是防止发送方在接收方稍晚读取时阻塞的缓冲，没有用它们来限流或计数。

## 怎么实现的

### 模式分流：同一镜像的两种启动

`pkg/agent/sidecar/usecase/sidecard.go` 的 `New(cfg)` 是分流点：`switch config.SidecarMode(cfg.AgentSidecar.Mode)`，`case config.INITCONTAINER` 返回 `initcontainer.New(cfg)`，`case config.SIDECAR` 落到函数末尾；`default` 也是落到末尾。`config.Mode` 的取值里 `SIDECAR = 1 + iota`、`INITCONTAINER` 紧随其后，`SidecarMode` 按小写字符串匹配。chart 里 `sidecar.initContainerEnabled` 默认 `false`，打开后才会在 Pod 的 `initContainers` 里插入这个容器；`agent.sidecar.config.mode` 在 ConfigMap 模板里写死为 `_VALD_AGENT_SIDECAR_MODE_`，由 kubelet 注入的环境变量替换成 `initcontainer`。`watch_dir` 在模板里按 `agent.ngt.enable_copy_on_write` 选择 `index_path/origin` 或 `index_path`，由同一份 ConfigMap 提供给 sidecar 与 initcontainer。

### initcontainer.New：先建存储，再建恢复器

`New` 的步骤是确定的：`log.Info("Initialized in initcontainer mode")` → `eg := errgroup.Get()` → `blobstorage.New(cfg, eg)`（失败直接返回）→ `restorer.New(...)`（失败直接返回）→ `handler.New()`（gRPC 侧）→ 组装 `grpcServerOptions`（注册 `sidecar.RegisterSidecarServer`，`WithPreStopFunction` 返回 nil）→ 若 `cfg.Observability.Enabled` 建 observability → `starter.New` 配 REST（经 `router.New` 包 `rest.New(rest.WithSidecar(g))`）与 gRPC → 返回 `&run{...}`。注意 `blobstorage.New` 在这里没有传额外的 HTTP 客户端选项，所以 initcontainer 的 storage 用默认传输配置，而 sidecar 模式的 `blobstorage.New` 会额外追加 `cfg.AgentSidecar.Client.Transport.Backoff.Opts()`。

### run.Start：恢复先于服务端监听，但都不阻塞

`run.Start(ctx)` 先起 observability（若有），再 `r.rs.Start(ctx)`；`restorer.Start` 返回错误时 `close(ech)` 并返回；然后 `r.server.ListenAndServe(ctx)`，最后起一个错误聚合 goroutine。该 goroutine 在 `for { select ... }` 里等四路事件：`ctx.Done()` 返回 `ctx.Err()`；`rsech` 上读到 `io.EOF` 就当作 nil；`oech` 与 `sech` 直接取值；任何非 nil 错误再经一次 `select` 送进 `ech`（或 ctx 先取消就返回）。函数末尾 `defer close(ech)`。这意味着 `restorer` 的错误不会直接终止进程，而是作为 runner 返回的错误通道上的一个值；`rsech` 若已被关闭，该分支会读到零值 nil，循环继续。`restorer.Start` 自己的 goroutine 也有同样处理：`sech` 或 `rech` 关闭后置 nil，`ctx.Done()` 时返回（并在 defer 里 `Close` 退避器）。`PreStop` 调 `r.storage.Stop`；`Stop` 只关 server 与 observability。整体上恢复的完成与服务的关闭是分离的两条线：恢复完成后发 SIGTERM，进程退出走标准的 PreStop/Stop 序列。

### startRestore：外层驱动、错误仲裁、发信号

`startRestore(ctx)` 建好 `ech` 与进程句柄之后定义闭包 `restore := func(ctx) (any, bool, error)`：调 `r.restore(ctx)`，出错时记 `log.Errorf("restoring failed: ...")` 并返回 `nil, true, err`（重试），成功返回 `nil, false, nil`。然后在错误组里起 goroutine：`defer close(ech)`；若 `r.backoffEnabled` 调 `r.bo.Do(ctx, restore)`，否则单次调 `restore(ctx)` 拿三值。`Do`/单次调用返回错误时记 `log.Errorf("couldn't restore: ...")` 并尝试把错误送进 `ech`（同时监听 `ctx.Done()`）。之后无论如何都执行 `p.Signal(syscall.SIGTERM)`：若发信号失败且不是 `os.ErrProcessDone`，再记并尝试送进 `ech`，返回该错误。注意闭包里的返回 `retryable=true` 对 `backoff.Do` 的含义是“这个错误可重试”；只有 `Do` 最终放弃（重试次数用尽或总时限到）时才把错误交回 goroutine 经 `ech` 上报。这样，中间某次尝试失败不会让 initcontainer 失败，只有最终放弃才上报。

### restore：管道、清理清单与 tar 循环

`restore(ctx)` 开一个 trace span 后 `log.Infof("started to restore directory %s", r.dir)`。紧接着定义 `var written []string` 与 defer：若 `err == nil`（命名返回值）直接返回；否则遍历 `written` 逐个 `os.Remove`，错误且不是 `fs.ErrNotExist` 时记 warn。然后建管道：`rpr, rpw := io.Pipe()`；`pr, err = io.NewReadCloserWithContext(ctx, rpr)`，`defer pr.Close()`；`pw, err = io.NewWriteCloserWithContext(ctx, rpw)`。管道写端保留未包装的 `rpw`，因为只有 `*io.PipeWriter` 有 `CloseWithError`。

然后起生产者 goroutine：包装 `safety.RecoverFunc`，defer 里收尾 `rpw.CloseWithError(err)`——用 `CloseWithError` 而不是 `Close`，否则读端只会看到干净的 `io.EOF`，一个被截断的归档就会被误认为完整；随后把本地 `err` 置 nil，注释写明错误要经管道传给 `restore`，不能返回给错误组，否则一次可重试的失败会取消整个守护进程的上下文、终止重试循环。goroutine 主体：`sr, err := r.storage.Reader(ctx)`，若 `io.EOF` 当作成功返回 nil，否则返回错误；把 `sr` 包成带上下文的读器并 `defer` 关闭（关出错只记日志）；`_, err = io.Copy(pw, sr)`，`io.EOF` 当作正常结束，`io.ErrClosedPipe` 当作“读端已经决定结果而关闭”（例如目标已存在）也返回 nil，其余错误返回。可见写侧 goroutine 永远不会把非 nil 错误留在错误组里，所有失败只通过管道送回读者。

读者侧是 `tr := tar.NewReader(pr)` 与 `for` 循环：每轮先检查 `ctx.Done()`（取消则返回 `canceled` 归一化后的原因：若 `context.Cause(ctx)` 非空且错误是 `context.Canceled`，返回 cause 而不是泛化的取消）；`header, err := tr.Next()`，出错先 `canceled` 归一化，`io.EOF` 记一条 info 并返回 nil，其他错误返回。然后 `target := file.Join(r.dir, header.Name)`，`cleanDir := file.Join(r.dir)`；若 `target != cleanDir` 且不以 `cleanDir + 路径分隔符` 开头，记 warn（源码明确提到 `possible tar-slip`）并 `continue` 跳过——注释解释了为什么不再检查 `..` 子串：`file.Join` 已把相对路径解析掉，`../../../etc/x` 会变成 `/etc/x`，只有解析后的前缀检查才可靠。

再按 `header.Typeflag` 分支：`tar.TypeDir` 调 `file.MkdirAll(target, fs.ModePerm)`，失败记 warn 并返回错误；`tar.TypeReg` 调 `file.WriteFile(ctx, target, tr, fs.FileMode(header.Mode))`，失败时记 warn，若是 `errors.ErrFileAlreadyExists(target)` 就**返回 nil**（已有文件当作已恢复，停止本次恢复）；否则把 `target` 记进 `written` 并返回错误；成功也把 `target` 记进 `written`。其他 `Typeflag` 没有 case，循环直接进入下一条。`file.WriteFile` 内部（`writeFileWithContext`）用 `O_CREATE|O_WRONLY` 打开、不截断，先用 `ExistsWithDetail` 检查目标：存在、非零大小或目录都返回 `ErrFileAlreadyExists`；打印目标的父目录不存在则 `MkdirAll`；打开失败包成 `ErrFailedToOpenFile`；随后用带上下文的写入器与 `io.Copy` 复制内容，`defer` 关文件并合并关闭错误。

### backoff：计数、时长、抖动与终止

`backoff.retry` 的循环次数是 `maxRetryCount`，每次失败后若还可重试就先重置一个时长计时器，等待 `jdur`，再调用 `nextDuration(dur)` 把 `dur` 乘 `backoffFactor`，并把结果交给 `addJitter`（抖动幅度为 `min(dur/10, jitterLimit)`，小于 1 纳秒则为零）；`dur >= durationLimit`（即 `maxDuration / backoffFactor`）时候不再增长，直接用 `maxDuration`。整个重试循环受 `backoffTimeLimit` 期限约束（`context.WithDeadline`），到期返回 `ErrBackoffTimeout`；遇到 `context.Canceled`、`context.DeadlineExceeded` 或已经是 `ErrBackoffTimeout` 时立即终止。`backoff` 结构里还有 `isRunning(ctx)` 防止同一上下文重入，`Close` 只是等待 `wg`；`Do` 先跑一次 `f`，若成功或不可重试就直接返回，否则进入 `doRetry`。重试日志记录在 `recordRetryFailure`，是否记由 `errLog` 决定。恢复流程每一次尝试都是完整的 `restore`：重新开流、重新解 tar，所以退避计时从失败返回开始算。

### 退出与主容器：SIGTERM、自进程、PreStop

恢复 goroutine 在 `Do` 返回后执行 `p.Signal(syscall.SIGTERM)`。这就是古典 Go 里的自信号技巧：进程收到 SIGTERM 后按 main 注册的退出路径收尾，`PreStop` 被调用、服务关停、进程以相应状态码退出。kubelet 对 `restartPolicy` 为 `Always` 的 Pod 不会在 `initContainers` 失败时重启容器（而是按 Pod 的重启策略处理整个 Pod），所以若恢复最终失败且进程以非零退出，Pod 会进入重启流程；成功退出码为 0 时 kubelet 认为初始化完成，启动主容器。`run.PreStop` 调 `restorer.PreStop` 进而 `storage.Stop`；`run.Stop` 再关 HTTP/gRPC server 与 observability。`os.ErrProcessDone` 被显式忽略：若进程已经退出，再发信号失败不算错。

### 恢复与后备索引的目录布局

备份范围由 observer 的 `indexDir` 决定：`<dir>/origin/metadata.json` 存在时取 origin 目录，否则取根目录。chart 的 ConfigMap 在开启 copy-on-write 时把 `watch_dir` 设为 `index_path/origin`，否则设为 `index_path`，与 observer 的判定一致。restorer 的 `r.dir` 就是这个 `watch_dir`，所以把对象解包到本地后，文件层级（相对路径）与备份时 `filepath.Rel` 产生的归档名一一对应，agent 的 NGT/FAISS 加载路径就能在约定位置找到索引与 `metadata.json`。tar 头里的目录条目先被创建，普通文件随后写入；`file.WriteFile` 对父目录还会做 `MkdirAll` 兜底，因此即便归档里目录条目的顺序不理想，也能写入。带 `..` 或绝对路径的恶意头会被前缀检查拦下并跳过，不会在目标目录之外落盘。

### 为什么失败要删除“本次写的文件”

`restore` 可能写到一半失败：解压流被截断、磁盘满、磁盘上的权限错误、或者进程被取消。如果这些部分写入的文件留在目录里，重试时它们已经存在，`file.WriteFile` 会报 `ErrFileAlreadyExists`，而恢复循环把“已存在”当作成功返回——于是恢复就“成功”了，但目录里留下了残缺的索引。`written` 清单正是为堵这个洞：每个被 `WriteFile` 碰过的目标（包括写入中失败的）都进清单；失败返回前逐个删除，删不掉且不是“不存在”时记 warn。下次尝试从相对干净的状态开始。**恢复过程设计的语义是“不覆盖已存在的非空文件”**：如果 `watch_dir` 里在恢复开始前已经有自己的文件，恢复遇到它就会停止并当作成功，而不会用备份覆盖它。

### 测试视角：哪些行为是外部约定

恢复的行为约定可以列成几条可验证的断言：配置里 `restore_backoff_enabled=false` 时只尝试一次；为 true 时失败会按 `restore_backoff` 的初始时长、因子、重试次数与总时限重试；对象不存在（或在 cloudstorage 下返回空读器）时恢复到 EOF 并成功退出；中途失败后本次写入的文件被清理；目标文件已存在时恢复停止并成功；tar 里越界路径被跳过；恢复结束进程收到 SIGTERM。`restorer` 包的测试文件多数已被注释掉，这些约定的验证主要靠联调与端到端 Pod 行为，阅读源码时把上面几条与 `restore`、`startRestore` 的代码逐句对上即可。

### 管道两端的生命周期与关闭顺序

一次尝试里有两组带上下文的包装器，顺序不能颠倒：先建读端包装器 `pr` 并 `defer pr.Close()`，再建写端包装器 `pw`；生产者 goroutine 拿到未包装的 `rpw` 用来 `CloseWithError`，拿到包装后的 `pw` 用来 `io.Copy`。生产者退出时先关闭 `sr`（关闭出错只记日志，不改变返回值），然后 defer 里的 `rpw.CloseWithError(err)` 把结果告诉读者并让管道进入关闭状态。读者若已因决定成功（如目标已存在或读到 EOF）而返回，`pr.Close()` 会让管道的另一端写操作报 `ErrClosedPipe`，生产者把这一类错误视为正常结束，返回 nil。若读者还在等数据，而生产者因上传错误提前结束，`CloseWithError` 会让读者的下一次读取得到该错误，这一般表现为 `io.Copy` 失败，`restore` 把它当作失败返回并触发 `written` 回滚。两类关闭先后在不同 goroutine 执行，但由管道自身串行化，不需要额外的互斥。

### 文件写与目录创建的失败语义

两类 `Typeflag` 的错误处理并不相同，这点容易看漏。目录条目的 `file.MkdirAll(target, fs.ModePerm)` 出错时直接返回错误，既不记录也不清理——目录的创建是幂等的，重试时再次 `MkdirAll` 不会因“已存在”失败。普通文件的 `file.WriteFile` 出错时有三条去向：若错误是目标已存在，恢复视为成功并立即返回 nil；其他错误会把目标加入 `written` 再返回错误，由 defer 删除。`WriteFile` 自身在返回前已处理了文件句柄的关闭（`defer` 里合并 `f.Close()` 的错误），所以恢复循环拿到的错误是完整的；打开文件前对父目录的 `MkdirAll` 失败也会包成 `ErrFailedToOpenFile` 返回，进入“回滚并重试”的分支。文件写入使用 `io.Copy` 与带上下文的写入器，若上下文在复制途中被取消，复制会返回取消错误，已写出的部分就是回滚清单要删掉的那个文件。

### 归档里的模式与并发写

`file.WriteFile` 的第四个参数是 `fs.FileMode(header.Mode)`，它只用于新建文件时的权限位；tar 头的 uid、gid、时间戳、访问时间与扩展属性没有被恢复流程使用。恢复是单协程的，按 tar 条目的顺序逐个处理；同一个目标路径不会并发写。对备份侧 observer 而言，备份的是索引目录下的文件，恢复侧只处理目录与普通文件两类条目，这与 `tar.FileInfoHeader` 在实际归档里产生的条目类型一致。

### 与 sidecar 备份的配对关系

sidecar 模式把目录打成 tar 上传（默认 gzip，文件名为 `filename+suffix`），initcontainer 模式读同一个 key、用同一个压缩配置解回 tar、解包到 `watch_dir`。两侧的 `blobstorage.New` 来自同一份 `cfg.AgentSidecar`，所以无需额外元数据就对称；任何使对象内容不是完整 tar（上传截断、压缩层面失败、备份失败残留）的情况都会在恢复时被 `tar.Next` 或解压器发现，导致本次尝试失败、回滚、重试，直到成功或最终放弃。

### 资源与并发注意事项

`restore` 每次尝试会起一个生产者 goroutine 与两对包装读/写器，未关闭的 `sr` 与 `pr`/`pw` 通过 defer 关闭；生产者 goroutine 经 `safety.RecoverFunc` 兜底 panic。`startRestore` 返回的 `rech` 只用于表示“恢复流程已结束（含最终错误）”，容量 100 的错误通道对单次尝试足够。`restorer.New` 把 `backoffEnabled` 的默认值设为 false，只有配置开启才构造 backoff 对象，因此不开退避时既没有退避对象也没有其等待逻辑，行为退化为“一次尝试”。`restore` 不创建临时文件、不做原子重命名：它直接写到最终路径，正确性由“不覆盖已存在文件 + 失败清理本次写入”保证，而不是由临时目录替换保证。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f63-restorer-branches" data-kind="flow-chart" data-title="restore 的三条去向：空对象算成功、中途失败要回滚与重试、EOF 正常返回"></figure>

<figure class="wiki-viz" data-viz="vald-f63-restorer-machine" data-kind="step-machine" data-title="一次 restore 尝试的状态机：失败只回滚本次新建的文件，重试由外层 backoff 决定"></figure>

一条成功的恢复里，数据从对象存储出发：`storage.Reader(ctx)` 向桶要 `filename+suffix` 的读流（若配置了压缩，此时是带解压器的读端），生产者 goroutine 把它 `io.Copy` 进管道写端 `pw`，解压后的字节经 `pr` 被 `tar.NewReader` 提前逐条解析——先读 32 字节以上的 tar 头得到 `header.Name`、`Typeflag`、`Mode` 等，再读该条目对应长度的内容。对目录条目只创建目录；对普通文件，`file.WriteFile` 把 `tr` 当作内容源复制到目标文件，复制期间 `written` 清单里先有“写入前是否已存在”的判定，写入成功后把路径追加进去。循环继续直到 `tr.Next()` 读到归档结束的 `io.EOF`，`restore` 以 nil 返回——此时 `written` 的 defer 看到 `err == nil`，什么都不删；生产者 goroutine 在复制完成后 `rpw.CloseWithError(nil)`，等价于正常关闭，读者读到 EOF。随后 `restore` 闭包返回 `false, nil`，`Do` 结束，goroutine 发 `SIGTERM`，主容器等它退出。磁盘上出现了完整的一棵树，包括 tar 里的目录与所有普通文件。

一条失败的恢复里，管道或循环中的错误会经 `CloseWithError`（生产者）或直接的错误返回（读者）到达 `restore` 的命名返回值 `err`。此时 `written` 里记录过的每个普通文件（包括正在写、只写了一部分的那个）会被 `os.Remove`；目录不一定删除（不代表被误认为已完成，重新创建目录是幂等的）。失败从 `restore` 返回到闭包，闭包记一条日志并返回 `retryable=true`；`Do` 按退避时长等待后再次 `restore`，新一轮用新的 `written` 清单与新的管道，重新从对象存储读。若最终重试耗尽或期限到达，`Do` 返回错误，`startRestore` 的 goroutine 把它送进 `ech`，然后仍发 `SIGTERM`；`run.Start` 的聚合循环把 `rsech` 上的这个错误转发给自己返回的错误通道。另一方面，目标已存在属于“停止且成功”：`restore` 返回 nil，写侧 goroutine 因 `ErrClosedPipe` 也返回 nil，这轮 `restore` 成功并无删除动作；对象不存在（读到空流）则表现为 `tr.Next()` 立刻 EOF，恢复成功且目录保持原状。值得单独说明的是“取消”这条数据变化：若 `ctx` 被取消（例如进程收到退出信号或共享错误组里其他任务失败），读者侧在循环头部或 `tr.Next()` 处读到的错误会被 `canceled` 归一化为 `context.Cause(ctx)`，然后按失败路径返回；`written` 里已创建的文件被删除，闭包返回 `retryable=true`，但 `backoff.retry` 看到错误属于 `context.Canceled` 会立即终止，不再等待；`Do` 返回该错误，goroutine 仍尝试发 `SIGTERM` 并结束。也就是说取消不会留下半成品，也不会引发无意义的重试。

## 关键取舍

- **用 initcontainer 而不是 sidecar 主动拉取。** 恢复放在主容器之前保证“先有索引再有 agent”，代价是恢复失败会让 Pod 启动变慢甚至失败，而不是让 agent 带着历史备份先跑起来。对象存储抖动的容忍因此交给退避重试，而非让 agent 自己重试。
- **不覆盖已存在的文件。** `file.WriteFile` 遇到目标存在就停，且恢复把这一停止当作成功。这样恢复不会踩掉目录里已有的数据；代价是如果目录里残留了同名残缺文件（正常路径不该有），恢复会“成功”而留下坏文件——所以失败清理必须彻底。
- **错误只经管道回传，不交错误组。** 生产者 goroutine 故意不把尝试级错误返回给 `errgroup`，否则一次可重试的失败会取消整个守护进程上下文、打断重试。代价是错误传播路径更绕，读端必须通过 `CloseWithError` 才能区分截断与正常 EOF。
- **单线程逐条解包，不并行写文件。** 恢复顺序由 tar 条目决定，代码简单、可预测；代价是大索引恢复时间与归档解包时间成正比，且不能利用多核。好在它发生在 initcontainer 阶段，与 agent 启动分时。
- **本地已有的文件视为答案。** 恢复不校验已有文件内容是否与对象存储一致，也不根据 mtime 或大小决定是否重试。恢复只负责“本地没有对象里有的东西时补齐”，不做一致性修复；目录里已有非空文件时恢复停止的含义是“这里已经有数据了”。
- **退避由外层负责。** `restore` 自身没有重试循环，每次调用是一个完整的尝试；重试、等待、错误仲裁都在 `backoff` 与 `startRestore` 的闭包里。这样 `restore` 的语义清晰，代价是无法按错误类型决定“这个错误该不该重试”——`retryable` 恒为 true，除了 `Do` 自身对取消/超时类错误的终止。

## 边界与常见误解

- **“initcontainer 会一直等到健康检查通过才退出”不成立。** 容器退出只由恢复 goroutine 最终结束后的 `SIGTERM` 触发；它与主容器的 `readinessProbe` 无关，kubelet 是在这个 initcontainer 成功退出之后才启动主容器并开始其探针。
- **“对象不存在会让初始化失败”不成立。** 读到空流就是 `tar.Next()` 的 `io.EOF`，`restore` 返回 nil，容器成功退出；首次部署没有备份时 Pod 照常起来。
- **“恢复会把本地文件覆盖成备份内容”不成立。** `file.WriteFile` 用 `O_CREATE|O_WRONLY`，遇已存在直接返回 `ErrFileAlreadyExists`，恢复把它当作正常停止并返回 nil。
- **“失败重试前目录保持原样”不成立。** `written` 清单里的普通文件会被删除，包括写到一半的那个；不删除的话重试会因“已存在”而立刻成功，把残缺文件留在目录里。
- **“报错就会让 initcontainer 立即失败退出”不成立。** 中间尝试失败只记日志并进入退避；错误只在 `retryable` 关闭（重试用尽、期限到、上下文取消）后经 `ech` 上报；且上报后仍会发 `SIGTERM`。
- **“backoff 默认开启”不成立。** `defaultOptions` 是 `WithBackoff(false)`，只有配置里开启才会构造 backoff 对象并按次数重试；未开启时 `restore` 只尝试一次。
- **“恢复做了原子替换”不成立。** 没有写临时目录再 rename 的步骤，文件直接落在最终路径，正确性依赖“不覆盖 + 失败清理 + 重试从干净状态开始”这三条约定。
- **“失效文件会被恢复流程修复”不成立。** 非空文件一旦存在就让恢复停止；内容一致性不由恢复保证，而由备份对象本身与已有数据各自负责。
- **“带 .. 的 tar 路径会被直接写入目标目录之外”不成立。** `file.Join` 规范化后做目标目录前缀检查，越界条目只跳过并记 warn。
- **“恢复完成后不关闭存储桶”不成立。** `run.PreStop` → `restorer.PreStop` → `storage.Stop` 会关桶；s3 侧 `Close` 是空操作，cloudstorage 侧由 `blob.Bucket.Close` 负责。

## 源码落点

| 路径与符号 | 关注点 |
| --- | --- |
| `pkg/agent/sidecar/usecase/initcontainer/initcontainer.go` | `New` 装配、`Start` 中的顺序与错误聚合、`PreStop` 路由、`Stop` |
| `pkg/agent/sidecar/usecase/sidecard.go` | `New`：`INITCONTAINER` 与 `SIDECAR` 两种模式的分流 |
| `pkg/agent/sidecar/service/restorer/restorer.go` | `New`、`Start`、`PreStop`、`startRestore`、`restore` 的实现 |
| `pkg/agent/sidecar/service/restorer/option.go` | `defaultOptions`、`WithBackoff`、`WithBackoffOpts`、`WithDir` 等选项 |
| `internal/backoff/backoff.go`、`option.go` | `Do`、`doRetry`、`retry`、`nextDuration`、`addJitter`、默认参数 |
| `internal/file/file.go` | `WriteFile`、`writeFileWithContext` 的不覆盖与已经存在判定、`Join` |
| `pkg/agent/sidecar/usecase/internal/blobstorage/blobstorage.go` | initcontainer 用的存储构造，与 sidecar 模式共享配置 |
| `charts/vald/templates/agent/sidecar/configmap.yaml` | `mode`、`watch_dir` 的模板与注入方式 |

## 参考

- [restorer.go：恢复流程 startRestore 与 restore](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/restorer/restorer.go)
- [restorer/option.go：恢复器选项与默认值](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/restorer/option.go)
- [initcontainer.go：初始化容器模式的装配与启动](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/usecase/initcontainer/initcontainer.go)
- [sidecard.go：initcontainer 与 sidecar 的模式分流](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/usecase/sidecard.go)
- [internal/backoff：退避重试的 Do/retry 实现](https://github.com/vdaas/vald/blob/master/internal/backoff/backoff.go)
- [internal/file/file.go：WriteFile 的已存在判断与 Join](https://github.com/vdaas/vald/blob/master/internal/file/file.go)
- [blobstorage.go：为 storage 装配选项](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/usecase/internal/blobstorage/blobstorage.go)
- [sidecar configmap 模板：mode 与 watch_dir](https://github.com/vdaas/vald/blob/master/charts/vald/templates/agent/sidecar/configmap.yaml)

## 与主核 / AI 的关系

恢复流程背后有三个可迁移到任意“从快照重建本地状态”系统的原则。第一，**把恢复放在消费者之前**：让主进程起来时数据已经就位，而不是边服务边补数据；这要求恢复路径有明确的成功信号，vald 用 initcontainer 的进程退出状态充当它。第二，**失败必须清理自己写下的东西**：没有原子替换时，恢复的不覆盖语义与失败回滚必须成对出现，否则重试会把残缺文件误判为已恢复。第三，**重试要放在能看见全局的地方**：把单次尝试写成纯函数、由外层决定等待与放弃，错误才能被统一仲裁；而尝试内部的错误必须沿管道或返回值原样传到仲裁者，不能被吞掉或误当成成功。对训练检查点、向量索引重建、模型权重拉取这类场景，这三点同样是“冷启动能不能扛住存储抖动”的关键。
