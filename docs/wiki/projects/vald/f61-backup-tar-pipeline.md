---
project: vald
feature: backup-tar-pipeline
title: backup 的 tar 管道：元数据前后 stat 守一致性，失败先取消写入器
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/sidecar/service/observer/observer.go
    symbols: [observer, backup, indexDir, originDir, errSaveInProgress, postStopCheckInterval]
  - path: pkg/agent/sidecar/service/observer/hook.go
    symbols: [BackupInfo, Hook, BeforeProcess, AfterProcess]
  - path: pkg/agent/sidecar/service/storage/storage.go
    symbols: [Storage, bs, Writer, Reader, initCompressor, initBucket]
  - path: pkg/agent/sidecar/service/observer/observer_test.go
    symbols: [TestObserver_backup_abortOnFailure, TestObserver_backup_tarCloseError, TestObserver_backup_metadataChangedAborts, TestObserver_backup_failureNotGroupError, TestObserver_backup_originLayout, TestObserver_backup_saveInProgress]
---

# backup 的 tar 管道：元数据前后 stat 守一致性，失败先取消写入器

## 先讲个场景

一个 agent 正在把新一代索引写进目录，sidecar 的备份循环恰好在这个时刻被唤醒。备份要做的是一次整目录打包：把目录里的索引、两份 KVS 和 `metadata.json` 一起变成 tar 流，送进对象存储。问题在于这两件事可以同时发生——agent 可能在 `Walk` 走到一半时改写索引文件或替换元数据。如果备份不加判断，它可能把两代文件混进同一个归档，并且因为是流式上传，连“传完之后再检查一遍”的机会都没有。backup 函数给出的答案是三条并行的防线：遍历前先取一份元数据的 `os.FileInfo`，遍历中按布局检查是否有文件比它新，遍历完再比对一次并仅在一致时才关闭写入器；而任何失败都必须先取消写入器上下文再关闭，否则对象存储会把半截字节当成完整对象提交。本页拆开这个函数，看清 tar 管道、管道错误传播与“提交”这个动作的确切位置。

## 一句话职责

`observer.backup` 把活动索引目录经 tar 流写入对象存储，在遍历前后用元数据 `stat` 与 origin 布局的 mtime 检查拒绝混代归档，并在失败路径先取消写入器上下文，成功路径才以 `Close` 提交。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f61-backup-tar-pipeline-sequence" data-kind="sequence-diagram" data-title="stat、tar 管道、上传三段时序：失败先取消再关 writer"></figure>

入口是 `o.backup(ctx)`。它先构造一份 `BackupInfo`（带存储信息与起始时间），按顺序执行 `hooks` 的 `BeforeProcess`；随后用 `indexDir()` 得到三个值：要遍历的目录 `dir`、元数据路径 `metadataPath`、以及 `inPlace` 标志。接着 `os.Stat(metadataPath)` 取到 `pmfi`，这就是“遍历前”的那一份元数据身份。然后创建 `io.Pipe()`、派生可取消的 `wctx := context.WithCancel(ctx)`，用 `o.storage.Writer(wctx)` 取得对象写入器 `sw`，并用 defer 安排失败路径上的先取消再关闭。打包在另一个 goroutine 里用 `tar.NewWriter(pw)` 配合 `filepath.Walk(dir, ...)` 完成，主流程则是 `io.Copy(sw, prr)`，边读边写，不落地成临时文件。整份归档的成员包括目录本身与其中每个文件，文件在归档内的名字由 `filepath.Rel` 得到，因此恢复解包后能还原出同样的相对层级。压缩如果不开启，写入器的字节就是原始 tar；开启时，写入器的 `Close` 还会负责刷新压缩器的缓冲。

两段执行完成后，主流程再调 `io.NewReaderWithContext(ctx, pr)` 把管道读端包一层可取消的读器，然后 `io.Copy(sw, prr)` 一直到打包写端关闭管道；`bi.Bytes` 记录这次拷贝写出的字节数。随后主流程做第二次 `os.Stat(metadataPath)` 得到 `mfi`，比较它与 `pmfi` 是否为同一文件、修改时间与大小是否不变；只有全部相同才把 `swClosed` 置位并 `sw.Close()`，然后填 `EndTime`、执行 `AfterProcess` 钩子返回。任意一步出错，`defer` 会先 `cancel()` 再 `sw.Close()`。`storage.Writer` 返回的写入器可能是裸的云端写入器，也可能是包了一层压缩器的写入器（`initCompressor` 按配置选择 gob、gzip、lz4 或 zstd）；对备份函数而言它只是“写入的字节会被存到对象里，Close 完成提交”的抽象。`Storage` 接口另有 `Start`、`Stop`、`Reader`、`StorageInfo` 四个方法：`Reader` 是恢复流程用的读路径，与备份无关；`Start` 在 observer 启动时打开桶；`Stop` 由 `PostStop` 在最后调用。所以备份看到的是一个已经打开、尚未关闭的存储。入口先调用 `BeforeProcess` 钩子，意味着带指标或上下文的扩展可以在真正碰文件之前介入；`BackupInfo` 的 `Bytes` 在 `io.Copy` 时被写入，是传输期间就可见的进度值。

## 数据结构长什么样

先看函数里几个具体对象。`dir`、`metadataPath`、`inPlace` 来自 `o.indexDir()`：它检查 `<dir>/origin/metadata.json` 是否存在，存在就取 origin 作为活动目录并令 `inPlace=true`，否则取根目录；这套判断与 observer 的目录布局共用，备份与触发不会对同一个目录得出不同结论。`pmfi` 与 `mfi` 都是 `os.FileInfo`，备份只用它们的三个属性：是否指向同一文件（`os.SameFile`）、`ModTime()` 与 `Size()`；两者比较时的任何一次 `os.Stat` 失败都会让本次备份以错误结束，不会退回更宽松的判断。后面的比较靠这三个属性回答一个问题：遍历期间元数据有没有换人。它们描述的是元数据文件本身，而不是整个目录。比对之所以用 `os.SameFile` 而不只比路径与大小，是因为 CoW 切换会把新目录换到活动位置，同一路径可能已经指向另一份文件。

管道两端是 `pr, pw := io.Pipe()` 的同步通道，写端由 tar 协程填充，读端被 `io.NewReaderWithContext(ctx, pr)` 包装后喂给 `io.Copy(sw, prr)`；`Storage.Writer` 返回 `io.WriteCloser`，`Close` 的语义是完成上传（例如 S3 的多段上传收尾）。`wctx` 与 `cancel` 成对出现：`wctx` 交给写入器，任何提前返回都会触发 `defer cancel()`。协作关系上，打包由 `o.eg.Go` 启动并由 `sync.WaitGroup` 计数，主流程在第二次 stat 之前先 `wg.Wait()`，保证遍历确实结束。

`BackupInfo` 定义在 `hook.go`：包含 `StartTime`、`EndTime`、内嵌的 `*storage.StorageInfo` 与 `Bytes`。存储信息给出三样东西：存储类型、桶名与最终对象名（`filename+suffix`），所以同一个桶会被反复覆盖写；文件名与后缀的组合决定了远端对象的名字，恢复流程读的也是这个组合。restorer 侧的 `Reader` 会先向桶要对象，再按同样配置套一层解压器，读写两侧必须配对；备份函数自己不关心 `Reader`，它只保证交出的字节流是一份完整 tar。`BackupInfo` 里还有两个时间字段：`StartTime` 在钩子之前就写入，`EndTime` 只在 Close 成功后才填，因此中途失败时 `EndTime` 保持零值。`Bytes` 是这次拷贝实际写给写入器的字节数，它可能是压缩后的数量，取决于存储是否配置了压缩层；失败的备份则没有可依赖的字节数。钩子 `Hook` 有两个方法：`BeforeProcess(ctx, info) (context.Context, error)` 可以替换上下文，`AfterProcess(ctx, info) error` 只在成功提交后调用。错误值里有两个特殊名字：`errSaveInProgress` 表示遍历中看到原写布局下的文件比元数据新，`metadata changed during backup` 一类的错误表示元数据在遍历期间变了；前者在备份循环与关闭路径中被当作可重试而非致命错误。

## 怎么实现的

### 先取身份，再开管道

函数顺序值得逐个看：`indexDir()` 之后紧跟 `os.Stat(metadataPath)`，如果此时 stat 失败就立即返回 `failed to stat metadata before backup walk`，连管道都还没建。取 `pmfi` 早于 `io.Pipe()` 与 `storage.Writer`，保证后面任何时刻读到的新元数据都能与这个基线比较。`pr` 的关闭在 defer 里统一安排，`wctx` 的 `cancel` 也在 defer 里；但 `sw.Close()` 不在无条件的 defer 中，而是包在一段受 `swClosed` 保护的逻辑里：成功路径会自己关闭一次并检查错误，defer 看到 `swClosed` 为真就不再重复。这样“关闭”的意义只有一个——成功路径的最后一步，或失败路径里被取消上下文之后的清理。

### tar 协程里只做两件事

打包 goroutine 里，`filepath.Walk(dir, fn)` 对每个条目先检查上下文是否已取消，再检查 `Walk` 传入的错误；接着是 origin 布局的顺序检查（下节展开），然后 `tar.FileInfoHeader(fi, path)` 生成头，`filepath.Rel(dir, path)` 取相对路径并 `filepath.ToSlash` 规范化为归档内名字，`tw.WriteHeader(header)` 写出。目录条目写完头即返回；普通文件则只读打开，用 `io.NewReaderWithContext(ctx, data)` 包装后 `io.Copy(tw, d)`。每个文件的 `Close` 由 defer 处理，错误只记日志。函数结束时 `tw.Close()` 的错误会被并入返回值——注释说明一个在写完头之后被截短的文件只有 `Close` 时才能报错，如果只写日志，损坏的归档仍可能被提交。

### 管道两端如何传播错误

打包 goroutine 的最后一行是 `if e := pw.CloseWithError(walk()); e != nil { log }`，然后返回 `nil`。这是整个错误协议的关键：`walk()` 返回的错误通过 `CloseWithError` 送到管道读端，主流程的 `io.Copy` 随即失败并返回该错误；成功时 `walk()` 为 `nil`，`CloseWithError(nil)` 等价于 `Close`，读端读到 EOF。打包协程不把错误返回给 `o.eg`，源码注释说明了原因：那是进程级的错误组，若把一次可重试的备份失败交给它，会取消守护进程的上下文，把一次本来可以下轮重试的问题升级成整个进程退出。因此它只负责把错误穿过管道；打包协程自身不会被错误组取消，它的停止时机只由管道读端关闭和上下文取消决定。读端一旦因错误提前返回，`defer pr.Close()` 会让下一次写管道报错，打包协程随即结束。

### 失败时为什么不能只记日志

主流程的所有提前返回都靠 defer 收尾：`pr.Close()` 让管道松开，`cancel()` 让写入器的上下文失效，`sw.Close()` 发出清理动作。若失败时不调用这几步，打包协程可能仍卡在写管道上，上传器也可能一直等待最终请求。代码把“取消”放在关闭之前，并在成功路径上把 `swClosed` 置位，保证 defer 不会二次关闭已经成功提交的写入器。这三件事的顺序本身就是协议的一部分，改动顺序就可能把拒绝变成提交。

### 错误路径先取消再关闭

主流程在 `io.Copy(sw, prr)` 返回错误后直接 return；若错误是 `context.Canceled` 且 `context.Cause(ctx)` 非空（例如同一错误组里的其他任务先失败），返回的是那个原因而非泛化的“上下文已取消”。正常读完还要等 `wg.Wait()`，再 stat 元数据并比对；不一致就 return，同样不会走到 `sw.Close()`。所有这些提前 return 都会触发 defer：先是 `cancel()`，再 `sw.Close()`，且 Close 的错误只记日志、不覆盖主错误。由于 `sw` 的 `Close` 才会发出上传器的最终请求，对一个已被取消的上下文发这个请求，就会让最终请求失败而不是把已写出的字节标记为完成；成功路径自己关闭时 `swClosed=true`，defer 不会再关一次。

### origin 布局的顺序检查

在 `filepath.Walk` 的回调里，有一条只对 `inPlace` 生效的规则：若条目是普通文件、路径不是元数据本身、且它的修改时间晚于 `pmfi` 的修改时间，就返回包裹了 `errSaveInProgress` 的错误。原因写在注释里：origin 布局下 agent 原地改写索引文件并最后写元数据，所以比元数据新的文件属于仍在进行中的保存，而遍历结束后的元数据检查看不到这种“还没写完”的状态。反过来，CoW 布局的目录替换可能不保留 mtime（拷贝回退），所以这条 mtime 规则只在 origin 布局启用，由后面的元数据检查负责捕获目录替换。

### 前后 stat：三项都不变才算同一代

遍历并等所有协程结束后，函数再次 `os.Stat(metadataPath)`，失败则返回 `failed to stat metadata after backup walk`。成功时比较三件事：`os.SameFile(pmfi, mfi)` 判断路径是否还指向原来那个文件，`pmfi.ModTime().Equal(mfi.ModTime())` 判断是否被重写，`pmfi.Size() != mfi.Size()` 判断长度是否变化。任何一项不等都返回“index metadata ... changed during backup; the index was saved while it was archived”。源码注释给出理由：agent 写元数据在最后、CoW 切换时也会用新文件替换它，在遍历期间发生替换说明归档里可能混了不同代的文件。这个检查发生在关闭之前，因此返回即代表整次上传会被取消。

### Close 是提交，之后才有成功回调

校验通过后，函数先 `swClosed = true` 再 `sw.Close()`，因为 Close 才是最终确定上传的动作（S3 分片上传的收尾请求），它的错误必须在任何成功钩子之前检查。Close 失败直接返回错误。成功后填写 `bi.EndTime = time.Now()`，按顺序调用 `AfterProcess`，最后记一条 `finished to backup directory` 日志。注意钩子的 `BeforeProcess` 在函数开头、`stat` 之前执行，它可以把上下文换成带截止时间的版本，后续所有步骤都会继承。如果 Close 成功而 `AfterProcess` 返回错误，整次备份会被看作失败，但此时对象已经提交。

### 写入器的上下文为何单独派生

`wctx, cancel := context.WithCancel(ctx)` 的存在只为了在失败路径上先取消、后关闭。若把 `ctx` 直接交给 `storage.Writer`，就没有办法在 Close 之前单独让它失效；若只 Close 不取消，写入器会按正常流程发出完成请求。这与管道两端的取消是两回事：管道靠 `pr.Close()` 与上下文传递让 `io.Copy` 返回，写入器靠 `wctx` 单独受控。读端也有 `io.NewReaderWithContext(ctx, pr)`，写端在每次迭代里检查 `ctx.Done()`，所以上下文取消会同时让打包与上传停止。核心语义是一句话：**失败时不要做最后一次提交**。

### writer 创建失败与压缩层

`o.storage.Writer(wctx)` 若返回错误，函数在建 `sw` 这一步就返回；`storage.Writer` 内部先向桶要一个写入器，再在该写入器外包一层压缩器（如果配置了算法）。`Reader` 与 `Writer` 各自按配置决定是否包一层压缩器，备份只使用 `Writer`。对备份函数而言压缩层的 Close 也承载“把缓冲写完并关闭底层写入器”的语义，所以先取消上下文再 Close 依然能阻止底层提交。这就是为什么该页把“先取消再关”称为协议的一部分，而不是一般的清理顺序。

### 为什么不等，而靠前后两次 stat

有人会问：既然备份与写入可能重叠，为什么备份不直接拿锁阻止 agent 保存？源码给出的路线是无锁观察：备份不阻止写入，而是用两个时间点的元数据身份加上原地布局的 mtime 规则来事后确认“遍历期间没有发生换代”。这种做法的代价是可能偶发拒绝一次备份，由下一个信号重试；好处是 agent 的保存路径完全不需要感知 sidecar，两者只共享目录与元数据这个约定。拒绝时返回常规错误还是 `errSaveInProgress`，决定了上层是上报错误还是静默重试。

### 钩子与错误上报的边界

钩子按切片顺序执行：`BeforeProcess` 有多个，任一返回错误就中止（此时还没有进入备份主体）；`AfterProcess` 也在 Close 成功之后依次执行，任一失败会让本次备份以错误收束。每次写入成功后还会执行 `AfterProcess` 钩子，若钩子返回错误，本次备份就以错误收束。成功但 `AfterProcess` 出错这一情况意味着对象已经提交而调用方看到错误，重试会产生一次覆盖写，这是可以接受的。`backup` 的返回值最终由备份循环处理：`errSaveInProgress` 被吞下并继续，其余错误记日志并通过 `ech` 上报，但循环本身不退出。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f61-backup-tar-pipeline-reject" data-kind="flow-chart" data-title="文件比元数据新、元数据前后不一致两条拒绝分叉"></figure>

<figure class="wiki-viz" data-viz="vald-f61-backup-tar-pipeline-object-state" data-kind="state-diff" data-title="远端对象的前后状态：只有校验通过才 Close 提交，失败不留完成态"></figure>

<figure class="wiki-viz" data-viz="vald-f61-backup-tar-pipeline-scope" data-kind="flow-chart" data-title="备份范围的判定：origin 布局与根目录布局走两条路径"></figure>

在正常一代里，agent 先把索引文件与两份 KVS 写到活动目录，最后写出 `metadata.json`。备份函数被调用时，先 `stat` 这份元数据，然后开始遍历。遍历期间每个条目按相对路径写进 tar，字节流经 `pw → pr → io.Copy → sw` 进入对象存储；如果配置了压缩，写入器会在字节流经过时进行压缩。此时远端的对象处于“上传进行中”的状态，最后一次提交请求尚未发出。如果对象存储要求分段上传，这些段已经在远端存在，但直到 Close 发出完成请求之前，它们组合成的对象还不算可用；恢复流程读不到半成品。遍历完成、等待协程结束后，函数再次 `stat` 元数据并比较三项；若一致，就 `sw.Close()`，上传器发出收尾请求，远端对象变为完成态，新对象替换旧的一份。

若在这段时间里发生了不兼容的变化，会出现三种失败。第一种：origin 布局下遍历中先看到某个普通文件的 mtime 晚于 `pmfi`，`Walk` 返回 `errSaveInProgress`，`CloseWithError` 让读端的 `io.Copy` 失败，主流程返回，defer 取消并关闭写入器。第二种：元数据在遍历期间被重写或替换，遍历照常结束，但第二次 stat 的三项比对不通过，函数在 `sw.Close()` 之前返回，同样走取消与关闭。第三种：打包或上传本身出错，`io.Copy` 或 `tw.Close` 的失败沿管道或返回值上抛。其目的相同：要么一个完整的新文件出现，要么旧文件保留，不会出现写了一半的元数据。如果这次拒绝来自 `errSaveInProgress`，备份循环只记一条 Info 就继续等下一个信号；来自元数据变化或其他原因的错误会记 Error 并通过 `ech` 上报，但循环同样不会退出。恢复流程在下一次读取时就只能看到旧的完整对象，因此“失败的这一次没有污染上一份好备份”是这套顺序最直接的收益。下一轮成功时，新对象会覆盖同一位置，远端始终只保留一份完成态备份。

## 关键取舍

- **流式管道而不是先落盘。** 代码用 `io.Pipe()` 把 tar 打包与上传接在一起，避免在本地再存一份归档，字节直接进入写入器；代价是管道两端必须正确传播错误，打包协程的任何失败都要经 `CloseWithError` 才能让读端停下。同时，打包与上传并行推进，若上传慢，写端会被管道阻塞，反向形成背压，而不会在内存里无限堆积。
- **取消先于关闭。** 对象存储的 `Close` 承担提交语义，所以失败路径必须让最终请求在已取消的上下文上失败。这带来一个需要刻意维持的约定：写入器的上下文要独立派生，成功路径自己关闭并置位，避免 defer 二次关闭。上传器失败时通常需要由存储实现清理自己留下的未完成分片，备份函数不承担这部分。
- **只做检查，不阻止并发写。** backup 不与 agent 共享锁，而是用 `pmfi` 基线、origin 布局的 mtime 规则与遍历后的三项比对来确认一致性；代价是可能误拒一次实际上可用的备份，依靠后续信号或定时周期重试。
- **钩子可观察也可中止。** `BeforeProcess` 能改上下文，`AfterProcess` 只在 Close 成功之后运行；这把“准备”与“确认成功”分开，但也意味着 Close 已成功而钩子失败时，错误不会撤销已提交的对象。

## 边界与常见误解

- **“遍历前后 stat 就够了”不成立。** 遍历开始之前就已经在写的文件（origin 布局原地保存）在开始时的元数据里看不出来，只能靠遍历中文件 mtime 晚于 `pmfi` 的规则发现；关于“一次检查不够”的说法因此是对的：两处检查各挡一类并发写。
- **“先 Close 再 Cancel 也一样”不成立。** Close 会发出完成上传的最终请求，如果上下文仍有效，写入器可能把半截字节提交成对象；顺序必须是先取消再关闭。
- **“打包失败会让后台错误组退出”不成立。** 打包协程返回的错误只经管道传回主流程，故意不返回给 `o.eg`，以免一次可重试的失败取消整个进程的上下文。
- **“失败后远端一定干干净净”不成立。** 取消与关闭阻止的是“完成”提交；已经在进行的上传可能留下未完成的分片，由存储实现处理，恢复流程只读完整对象。
- **“成功后钩子失败会回滚”不成立。** `AfterProcess` 在 Close 成功之后执行，它返回的错误会让备份返回失败，但对象已经提交。
- **“mtime 检查对所有布局都生效”不成立。** 该规则只在 `inPlace=true`（origin 布局）下启用，CoW 目录替换由前后 stat 负责；两种检查的分工取决于目录准备与保存方式。
- **“Close 错误会被 defer 里再次关闭掩盖”不成立。** 成功路径关闭时会先置 `swClosed=true`，defer 不再关闭；只有客户端返回的错误被保留。

## 源码落点

| 路径与符号 | 关注点 |
| --- | --- |
| `pkg/agent/sidecar/service/observer/observer.go` 的 `backup` | 顺序：hooks → indexDir → 第一次 stat → Pipe/writer → tar goroutine → io.Copy → wg.Wait → 第二次 stat → Close → AfterProcess |
| 同函数内的 `filepath.Walk` 回调 | 上下文检查、origin 布局 mtime 规则、tar 头与相对路径、文件内容拷贝 |
| 同文件的 `indexDir`、`originDir`、`errSaveInProgress` | origin 与根目录布局的判定、原地写入标记 |
| `pkg/agent/sidecar/service/observer/hook.go` 的 `BackupInfo`、`Hook` | 前后钩子的签名与可见字段 |
| `pkg/agent/sidecar/service/storage/storage.go` 的 `Writer`、`Reader` | 写入器由桶与可选压缩层组合，Close 语义来自底层 |
| `pkg/agent/sidecar/service/observer/observer_test.go` | 用例覆盖失败中止、tar 关闭错误、元数据变化、origin 布局与保存进行中 |

## 参考

- [observer.go：backup 函数、tar 管道与前后 stat 检查](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/observer.go)
- [observer 钩子定义：BackupInfo 与 BeforeProcess/AfterProcess](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/hook.go)
- [storage：写入器与压缩层、Reader 与 Writer 的配对](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/storage/storage.go)
- [observer 测试：失败中止、tar 关闭、元数据变化与并发写入](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/observer/observer_test.go)
- [sidecar 用量装配：把备份周期、关闭等待与存储传给 observer 的 sidecar 装配用例](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/usecase/sidecar/sidecar.go)

## 与主核 / AI 的关系

对任何“把目录做成一份可恢复快照”的系统，真正的难点不是打包，而是**在并发写入下决定哪一份字节可以被提交**，以及在提交之前发现这一点。vald 的做法把判断放在三个位置：遍历前记住元数据身份，遍历中按布局看文件与元数据的新旧，遍历后重新比对；同时把“提交”绑定到写入器的 Close，并在失败时先取消上下文。对 AI 工程可以借用两点：一是长导出、长备份都要在结束前确认源没有变过；二是流式上传时，“关流”本身就是提交动作，错误处理顺序必须把取消放在关闭之前。只要记住这套机制不以阻止写入为代价，就能理解它为什么偶尔会拒绝一次备份并要求重试。
