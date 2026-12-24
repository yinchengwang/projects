---
project: vald
feature: embedded-kvs-bbolt-pogreb
title: "bbolt 与 pogreb 嵌入式键值：包装层打开、写入、遍历与清理各有什么保证"
page_type: feature
schema_version: 2
refs:
  - path: internal/db/kvs/bbolt/bbolt.go
    symbols: [Bbolt, bbolt, defaultBucket, New, Set, Get, AsyncSet, Close]
  - path: internal/db/kvs/bbolt/option.go
    symbols: [Option, WithReadOnly, WithTimeout, WithNoSync]
  - path: internal/db/kvs/pogreb/pogreb.go
    symbols: [DB, db, New, Set, Get, Delete, Range, Len, Close]
  - path: internal/db/kvs/pogreb/options.go
    symbols: [deafultOpts, Option, WithPath, WithBackgroundSyncInterval, WithBackgroundCompactionInterval]
  - path: internal/db/kvs/bbolt/bbolt_test.go
    symbols: [TestNew, Test_bbolt_GetSetClose, Test_bbolt_AsyncSet]
---

# bbolt 与 pogreb 嵌入式键值

## 先讲个场景

不同服务需要保存少量本地元数据或中间结果。用上 Redis 意味着多一个要连的服务，用上索引持久化又不一定符合需要，因此 vald 还封装了两种本地键值引擎：bbolt 的接口以桶内字节键值表示，pogreb 的接口传字符串键、并支持遍历和计数。使用方可以在进程内打开这些结构，把元数据表与提交状态存在本地。

两个包很相似，包装函数也能找到同名方法；但打开时的工作、可用的操作、错误返回以及清理所触及对象都不一样。把某个包的“默认桶”、“异步批写”、“写入后同步”、“移除路径”当成另一个包也具备，会得到错误的心智模型。本页围绕仓库实际源码介绍，不展开外部引擎内部的页组织结构、哈希算法或压缩格式，因为这些不是描述 vald 封装所必需又可从当前包直接证实的。

## 一句话职责

bbolt 封装打开指定文件并保证目标桶存在，向调用者提供桶内 Set、Get、AsyncSet 和 Close；pogreb 封装打开指定存储路径及驱动的后台选项，暴露 Set、Get、Delete、Range、Len、Close。两者保存裸字节值，并分别将提交、遍历、清理中的部分责任交给所调用的外部键值引擎。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f72-compare" data-kind="matrix-grid" data-title="同名并不意味着相同接口：bbolt 用桶内事务，pogreb 层有 Range、Len 和 Delete"></figure>

bbolt 的公开接口是 `Set(key, val []byte) error`、`Get(key []byte) ([]byte, bool, error)`、`AsyncSet(eg errgroup.Group, key, val []byte)` 与 `Close(remove bool) error`。这个接口没有直接暴露 Delete、遍历或计数；而这些可能由外部引擎提供，或由别的用途另用引擎能力，不能据此说这些操作在本层接口中可写。pogreb 的 `DB` 有 Set、Get、Delete、Range、Len 与 Close，另外有自己的键类型 string 和回调遍历的 bool 返回值。同为元数据用途，并不意味着两种引擎的内部模型、错误约定、配置名字或工作负载表现一致。

两份新函数都不是只有一句 `Open`。bbolt 的 `New(file, bucket, mode, opts...)` 先把选项套至 `bolt.Options`，检查选项错误，再调用 `bolt.Open`，紧接着做 `db.Update` 创建指定桶。如果创建失败会关闭刚开的句柄。pogreb 的 `New` 同样先套选项，但其默认包括路径和后台同步间隔，选项错误按是否属于 `ErrCriticalOption` 分流，最后将路径与可选驱动 Options 送给 `pogreb.Open`。调用者得到有效接口的前提和错误的检视对象都不同。

## 数据结构长什么样

bbolt 的 `bbolt` 只有三件状态：`db *bolt.DB` 是外部引擎句柄；`file string` 是 Delete 关闭选项需要操作的路径；`bucket []byte` 是打开阶段选定、之后读写使用的桶名。默认名称在源码常量 `defaultBucket` 定义为 `vald-bbolt-bucket`。桶名在内存里是字节数组，而对外读写使用的是键值字节数组。读到的字节受驱动租用与分配语义约束，所以 Get 特意在事务结束前把值复制出来。

pogreb 的 `db` 包住 `db *pogreb.DB`、`opts *pogreb.Options` 与 `path string`。这个字段名 `opts` 属于底层选项对象，不是上一级 `[]Option` 的函数集合。`deafultOpts` 在原源码里就是这种拼写，它提供 `WithPath("pogreb.db")` 与 `WithBackgroundSyncInterval(time.Second * 5)`。`WithPath` 不把空字符串写进去；`WithBackgroundSyncInterval` 和 `WithBackgroundCompactionInterval` 在 d.opts 为空时先分配驱动 Options，然后写入各自间隔。开关上半注释说明零或负值的同步/压缩语义，当前实现是把传入值送进驱动，没有代替驱动另写后台调度器。

两边都没有把对象序列化成 JSON 或泛型元数据的接口。值以不透明字节交给引擎，键与值由上层知道如何组织；从哪里恢复、如果读取到非法内容该怎么处理属于调用者，而不在本包装内统一解码。bbolt 的 Option 也直接作用于驱动字段，例如 Timeout、ReadOnly、NoSync 等；pogreb 自己的 Option 只涉及路径与后台选项。不同库都不会因为它们放在同一目录，就变成一个可以互换的协议。

### bbolt 的 Option 与文件路径

默认的 bbolt 选项不是独立保存在结构体中，而是直接写进传给 `bolt.Open` 的 `bolt.Options`。`WithInitialMmapSize`、`WithPageSize`、`WithMlock` 等只设置对应 SDK 字段，是否能够映射或加密存储由引擎与平台决定。包装没有替调用方选择只读、同步或内存映射策略；例如读到 `WithNoSync(true)` 时，应该结合引擎的持久化说明判断它能为业务提供哪种保证，不能把“Set 返回了”的高度概括成掉电后绝对已提交。

`file` 的用途在打开时的 `bolt.Open(file, mode, bopts)` 与关闭的移除步骤出现了两次。Get 与 Set 用的是句柄内部，而不是每次以这个字符串重新打开一个无人关闭的数据库。对比 pogreb，`path` 是交给外部 opening 函数的路径，也是由封装 Close 时清理的对象。因此两种包装虽然都保存路径，打开后所获得的对象仍必须由 SDK 来解释；它不等同于日志文件或对象存储中的键名。

## 怎么实现的

### bbolt 的打开：先打开文件，再保证桶存在

<figure class="wiki-viz" data-viz="vald-f72-open-paths" data-kind="flow-chart" data-title="两边打开时各先做什么：bbolt 显式建桶，pogreb 把路径与已收集的选项交给驱动"></figure>

bbolt 的选项函数签名是 `func(*bolt.Options) error`，按依赖选项顺序挨个应用。`WithTimeout(dur)` 把 Timeout 设为 dur，`WithNoSync(noSync)` 把 NoSync 设为该布尔值，`WithReadOnly(readOnly)` 同样设置；其他选项传入内存映射、页、预加载或释放链表等驱动参数。它们是打包时设置，而不是本包另外开启一套验证。若某个传入函数返回 error，外层以包含该选项标识的错误返回，尚未创建实际数据库。`New` 中 bopts 的累加方式使顺序影响同名项最终值。

`bolt.Open(file, mode, bopts)` 成功后，bbolt 用 `[]byte(defaultBucket)` 作起始值；非空的自定义桶名换成它。随后 `db.Update` 的写入事务中，用 `tx.CreateBucketIfNotExists(bk)` 取得目标桶。这是一个写入事务：已有同名桶不重建，不存在才创建。如果该事务失败，`New` 会 `db.Close()`，并把关闭时的错误用 `errors.Join` 并入返回；返回 nil，不隐藏可能仍然存在的已打开句柄。此处是打开时建桶与命令时使用桶，两阶段不能对调。

### bbolt 的读写：View 内取、Update 内放、拷贝出作用域

`Set` 每次经 `b.db.Update` 执行，在事务回调内拿 `tx.Bucket(b.bucket).Put(key, val)`，再把结果返回。这个辅助函数没有逐字节检查或归一化；空值写入成功时是否读回存在键取决于引擎实际结果，本层仅处理 `Get` 的 nil 返回值。`Get` 用 `b.db.View` 在只读事务中取 `tx.Bucket(b.bucket).Get(key)`；找不到时直接返回回调的 nil。找到后 `make([]byte,len(ret))` 并 `copy`，因为源码注释明确指出来自引擎的结果只在事务作用域内有效。回调结束后若拿到新切片就返回 `val,true,nil`，否则返回 `nil,false,nil`；View 自身回报错误时返回 `nil,false,err`。

这里有两类 nil 的差别。缓冲区只对存在值分配，事务中若读到 nil 就不会执行 make 和 copy，最后 ok 明确是 false。源码测试 `Test_bbolt_GetSetClose` 的已有例证包括：Set 后可得到 ok true 与等于输入值的字节，Get 不存在键返回 nil、false、nil；持久化测试先 Close(false) 再 New 打开同一路径读取，删除测试 Close(true) 后文件不存在。这些是源码测试的覆盖意图，本页并未运行并声称它们全部通过。事务的读写必须通过引擎 API，而不是从驱动句柄直接绕过。

### bbolt 的 AsyncSet：把写包成组内任务

`AsyncSet(eg,key,val)` 没有返回每个键的 error，而是直接 `eg.Go` 执行 `b.db.Batch` 中的桶 Put。调用者提供 errgroup 是接口设计的一部分；等待整组结果仍由该对象定义，包装没有另外记录完成的键或暂停待发的队列。这里的“异步”是用外部 errgroup 承接写入，不是由本包装自建一组缓冲、批量提交线程或重试表，也不能凭方法名给 SDK 某条策略下结论。批处理实际如何打开事务与调度由该 Batch 调用完成，应在验证架构时分别检查。

普通 Set 与 AsyncSet 都可能与其它并发操作同时发生，代码没有额外的外层锁来把整个写入组、读取和关闭包进一个大事务。bbolt 与调用者约定由引擎提供并发能力；上层若要等待一批写入，应保留 errgroup 并调用 Wait；Get 只是观察到当时能读到的内容，不要以提交了一个 Go 任务来保证其马上可见。这个模块的 Close 还会调删除路径，调用者需要与在途异步写协调生命周期，不是本页替它解决的所有权问题。

### pogreb 的打开选项：非关键错误记录后还能尝试打开

pogreb 的 `New` 将默认选项在前再执行调用者传入项，一旦某个 Option 返回错误，先构造带选项的 `ErrOptionFailed`。源码再用 `errors.As` 检测它是否包含 `ErrCriticalOption`：匹配就 log.Error 并返回 nil 与错误，不调用驱动打开。其他选项错误只以警告记录，随后继续循环与打开。所以不能概括成“所有选项错误都会让 pogreb.New 失败”。另一方面，选项回调本身也直接写驱动字段；非关键错误之后的值怎样、由哪个函数返回，不在此处替调用者隐式回滚。

pogreb 在构造的最后调用 `pogreb.Open(db.path, db.opts)`。路径和驱动选项的默认值承接外部 SDK 的注释，该包装不像 bbolt 那样显式创建每个桶。没有路径选项会沿用 `WithPath` 默认值；外部驱动在路径不存在时的创建行为不是由 vald 的循环实现，也不能从 bbolt 自己 `bolt.Open` 的文件创建行为简单移植。源码的测试 `TestNew` 用例用 `WithPath(t.TempDir())`、关闭后台同步建立实例，还有先 Close(false) 再在同一路径 New 进行重启。这给路径复用提供前的例证，不等同于本页做了实测恢复。

### 包装层没有提交什么额外保证

两者都在单次写入或关闭动作之外保留明确的外部责任。若程序反复写入并马上停机，应该考虑所配的同步策略与合适的 Close；若进入 Range 的业务处理失败，回调不能自动返回错误码，签名只有 bool，包装准确地只表达继续还是停止，业务层需另记错误。本页所说的外部模型仅来自引擎提供的调用面，不能把索引持久化中的临时文件、重命名、目录同步或备份元数据协议移植过来。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f72-open-sequence" data-kind="sequence-diagram" data-title="pogreb 的往返：构造后 Set、Get、遍历或关闭，各调用收尾条件不同"></figure>

pogreb 的 `Set` 把字符串键经 `conv.Atob(key)` 转为字节，直接 `d.db.Put` 并返回错误。业务查询是另一条路径，它并不自动读回所写记录，也不统一解码数据。若目标键先前不存在，Get 的缺失返回是 false，而非异常本身；若调用方只是把查找视作关键条件，则应先区分存在性与引擎读出错误，再决定重试或转为空值。把 nil 当可写回的业务空记录，会与 miss 混在一起。`Get` 用 `conv.Atob` 查外部驱动；若驱动报错，返回 nil、false、错误；若查回的字节切片为 nil，仍无错则返回 nil、false、nil；只有存在非 nil 值才是该值和 true。这个包装没有另分配副本或返回由上层解释的条目标志，其数据就是从驱动取的切片，因此数据在引擎中的可见性、可变性按所用驱动，不能根据 bbolt 的事务拷贝习惯外推为相同拷贝语义。

`Delete` 经 `conv.Atob` 调外部 `Delete`，注释明确键不存在不产生错误。调用者若需要先确认存在，应在引用层面使用 `Has` 这样的驱动方法；而本封装的 `DB` 接口未暴露 Has，不意味着引擎不存在这个能力。`Len` 每次调 `Count()`。范围遍历先取 `Items` 迭代器，逐轮 select context；在检查上下文及调用 `Next` 后，ErrIterationDone 当成功结束，其他错误才返回。先转为字符串的键交给回调，值原样交给回调。

回调最易误读的是返回 bool。收到一项后如果它返回 false，Range 结束并返回 nil；回调是 bool 参数Context 取消被观察到时同样返回 nil；调用者要辨认提前结束还是读尽，不能只看 err == nil，也不能假定循环结束就已完成全部数据同步。获取下一条与处理回调之间，若发生取消，要由下一轮观察或回调自行控制。

<figure class="wiki-viz" data-viz="vald-f72-range-cancel" data-kind="flow-chart" data-title="pogreb.Range：迭代完成、回调 false、context 取消都返回 nil，其他驱动错才返回 err"></figure>

关闭与提交也分别有明示位置。bbolt 的 Close 先 `b.db.Close()`，再把 remove 为真时的 `os.RemoveAll(b.file)` 错误加入返回；它不额外先调 Sync。pogreb 的 Close 则显式先 `d.db.Sync()`，然后 `d.db.Close()`，两处错误都用 join 保留，真 remove 时再对 `d.path` 调用 RemoveAll 并收集错误。即使前面有错误，代码仍尝试后面的操作。不能把成功关闭数据库等价于删除操作成功，也不能多写一个源码没有的 bbolt Sync 顺序来代替它的真实清理。

<figure class="wiki-viz" data-viz="vald-f72-sync-trace" data-kind="trace-path" data-title="写入与刷新位置：bbolt 的 Set/AsyncSet 分别进 Update/Batch，pogreb 的后台刷新选项由驱动执行"></figure>

## 关键取舍

- **分别暴露桶内字节与字符串键模型。** bbolt 包内固定开放一个桶，让上层读写目标空间时免于每次指定；pogreb 直接用字符串键并提供 Range。两者接口不完全一致，但都把底层引擎职责隔离在包内，不为抽象相似而掩盖能力差异。
- **bbolt 读时复制、pogreb 返回原引擎值。** 复制的目的是处理事务后缓冲区的有效范围，牺牲每项读的额外分配，交换不返回释放后的内存；pogreb 的对应操作依驱动返回，非同一保证。上层若需要长期保留、独立修改缓冲，应结合所用引擎文档确认，而不是只看返回类型。
- **bbolt 的异步写交给外部 errgroup。** 使用者可控制组等待；库避免一个自带队列与调度服务的复杂封装。代价是函数只排任务，错误经由组回传，不等同于立即返回已经完成的 Sync 写。
- **engines 包装尽量浅，默认生命周期仍明显。** bbolt 多一次建桶，pogreb 的 Close 先 Sync。省掉会丢失所需保证，加上则改变了关闭或恢复约定；读者应据存储选择使用合适的清理动作。

## 边界与常见误解

- **“两者的 Get 返回值在读写之外的内存保证也相同”不成立。** bbolt 在事务内 make 和 copy 后才返回。pogreb 直接返回 d.db.Get 的切片，包装本身并未实现同样复制。字节切片在不同引擎的执行语义不能仅因都叫 []byte 就归纳成同一规则。
- **“pogreb 的 Bool 回调返回 nil 可以停止遍历”不成立。** 这里的回调类型是 bool，false 才会停止并返回 nil；context 取消也在循环的退出条件中。它与 Go 函数经常返回 error 的约定不在一层，不能把 boolean 当成是否继续语义的另一种解释。
- **“pogreb 所有 Option 错误都会中断 New”不成立。** 源码按 ErrCriticalOption 判定，只有匹配的返回；其余记录警告后继续循环与调用 pogreb.Open。不能把某个非关键失败忽略改说成所有失败都被当成功。
- **“bbolt 的 AsyncSet 就是它自己实现的批量定时器”不成立。** `AsyncSet` 是 `eg.Go` 对 `b.db.Batch` 的调用，包装内部没有独立定时器或配置队列。底层可能合并或重试，具体调度需要在引擎合同下讨论；本页不把 vald 绑定当外部实现细节。
- **“bbolt 的删除也有一对公开方法、遍历器项中的值不入库的键和值一样都是字节，一般元数据解码留给调用层。”不成立。** 当前 `Bbolt` 接口不用 Delete、Range、Len 作公开方法，而 `pogreb.DB` 包含这些方法。两个 `Close(true)` 的删除参数都存在，但不是同名方法集一致。
- **“写入或 Close 只影响同一进程、不涉及值本身”不成立。** 你交进去的字节切片被传给 SDK；本层不一定深拷贝，外部如何保留或复用缓冲没有在这两个文件中为你保证。若要复用或释放一个输入缓冲，应读所用引擎的引用说明。
- **“任意一个引擎有问题，本库会悄悄转用另一个”不成立。** 两个 `New` 的外部打开失败，都直接向上返回错误，没有彼此作为回退或自动备份。它们在用途上是独立的包装选择，不组成自动容灾方案。
- **“pogreb 返回 nil 就表示遍历全部成功完成”不成立。** 正常结束、回调停止或上下文已被观察到取消，可以都返回 nil；本包装没有在返回值中另外标出后两者。上层要追踪读了多少、是否必须停下来，需要自己保存相应状态或按用途设计调用。

## 源码落点

| 路径与符号 | 关注点 |
| --- | --- |
| `internal/db/kvs/bbolt/bbolt.go` 的 `Bbolt`、`New`、`Set`、`Get`、`AsyncSet`、`Close` | 默认桶、显式建桶、事务中复制与写入组 |
| `internal/db/kvs/bbolt/option.go` 的 `Option`、`WithTimeout`、`WithNoSync`、`WithReadOnly` | 直传驱动选项与关闭同步参数 |
| `internal/db/kvs/pogreb/pogreb.go` 的 `DB`、`db`、`New`、`Set`、`Get`、`Delete`、`Range`、`Len`、`Close` | 选项分流、裸字节值、迭代停止与显式 Sync |
| `internal/db/kvs/pogreb/options.go` 的 `deafultOpts`、`WithPath`、`WithBackgroundSyncInterval` | 默认路径与后台参数 |
| `internal/db/kvs/bbolt/bbolt_test.go` 的 `Test_bbolt_GetSetClose`、`Test_bbolt_AsyncSet` | 可见的持久化、删除和组等待例子 |

## 参考

- [bbolt 包装与事务入口](https://github.com/vdaas/vald/blob/master/internal/db/kvs/bbolt/bbolt.go)
- [bbolt 选项](https://github.com/vdaas/vald/blob/master/internal/db/kvs/bbolt/option.go)
- [pogreb 包装与迭代](https://github.com/vdaas/vald/blob/master/internal/db/kvs/pogreb/pogreb.go)
- [pogreb 选项](https://github.com/vdaas/vald/blob/master/internal/db/kvs/pogreb/options.go)

## 与主核 / AI 的关系

本地键值引擎可以用来保存元数据表、任务间结果或恢复索引的辅助状态，不因此就成为向量索引本身。主检索或 AI 流程依赖的是怎样从这些字节恢复具有领域意义的值；两个引擎在给同样键输入不同操作时，应看清它提供的可见性、停止和持久化条件。若业务把临时结果在关闭后继续放在本地，就值得验证 SDK 的持久化、显式 Sync 及何时删除；若只用作一次批处理中间表，更应避免将接口里不存在的遍历、事务或自动回退补成普遍承诺。