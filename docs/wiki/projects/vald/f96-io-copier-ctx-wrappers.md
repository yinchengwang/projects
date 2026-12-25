---
project: vald
feature: io-copier-ctx-wrappers
title: "自研 io 包装的两层：拷贝先问 WriterTo/ReaderFrom，上下文读写器只在调用前查一次并强制关闭底层"
page_type: feature
schema_version: 2
refs:
  - path: internal/io/copy.go
    symbols: [cio, Copy, CopyBuffer, Copier, copier, defaultBufferSize, NewCopier, copyBuffer]
  - path: internal/io/io.go
    symbols: [ReadCloser, WriteCloser, Pipe, EOF, NopCloser, Discard, ErrShortWrite, bufferPool, readAllBufMultiplier, maxReadAllPoolCap, newReadBuffer, ctxReader, NewReaderWithContext, NewReadCloserWithContext, ctxWriter, NewWriterWithContext, NewWriteCloserWithContext, eofReader, NewEOFReader, ReadAll]
---

# 自研 io 包装的两层：拷贝先问 WriterTo/ReaderFrom，上下文读写器只在调用前查一次并强制关闭底层

## 先讲个场景

服务里到处是「把一段字节从一个地方搬到另一个地方」，搬运的双方可能支持更快的整体转移，也可能只支持逐块读写；同时每个调用都挂着可取消的上下文，取消发生时读写要尽早返回错误，但底层持有的文件描述符与管道必须被释放。

vald 在 `internal/io` 里自己包了两层：`copy.go` 是一个带池化缓冲的 `Copier`，`io.go` 是带上下文的读写器包装。两者都不复杂，但各自有一处「先尝试更快路径」的判定与一处「关闭时也要释放底层」的坚持。

还有一层动机：这些包装要同时满足「阻塞读可能很久」与「取消要尽快可见」两个要求，而标准库的 `io.Copy` 与裸读写器都不带取消。包装层能做的只有「发起前看一眼」，这也决定了它的能力上限。

搬运的另一端是内存：每次拷贝都要一块缓冲，若每次都 `make`，高频小拷贝会反复分配。自研包把缓冲放进池里复用，并给池设了一条「多大就不再收回」的上限。

## 一句话职责

`Copy`/`CopyBuffer` 是包级函数，委托给包级单例 `cio`；`NewCopier(size)` 构造一个带缓冲池的实例，`size` 为 0 时用 `16` 个页大小。`NewReaderWithContext`、`NewReadCloserWithContext`、`NewWriterWithContext`、`NewWriteCloserWithContext` 把上下文挂在读写器外面，`Read`/`Write` 在真正调用前检查一次取消；`Close` 无论上下文是否已取消都先关底层。`ReadAll` 用池化缓冲读完并拷出一份新切片。

## 机制是什么

### 拷贝先问两边有没有「整体转移」能力

`copyBuffer` 在拿到缓冲之前先做两次类型断言：`src` 若实现了 `io.WriterTo` 就直接 `wt.WriteTo(dst)` 并返回；否则 `dst` 若实现了 `io.ReaderFrom` 就 `rf.ReadFrom(src)`。两条都不成立才进入逐块循环。

这个顺序与标准库一致：`WriterTo` 优先于 `ReaderFrom`。它意味着「源自己知道怎么最快地写出去」优先于「目标知道怎么最快地读进来」。代价是这两条快速路径**完全绕过缓冲池**，也绕过下面那个按 `LimitedReader` 收窄缓冲的逻辑——快速路径把控制权交给了实现方。

<figure class="wiki-viz" data-viz="vald-f96-io-copy-path" data-kind="flow-chart" data-title="拷贝的三条路径：WriterTo、ReaderFrom 与逐块循环"></figure>

### 缓冲池的 New 读的是原子字段

`NewCopier` 把 `size`（或默认值）用 `atomic.StoreInt64` 写进 `c.bufSize`，然后设置 `sync.Pool[*bytes.Buffer]` 的 `New` 函数：它返回一个容量为 `atomic.LoadInt64(&c.bufSize)` 字节的 `bytes.Buffer`。

`bufSize` 用原子变量而不是普通字段，说明作者考虑到了「池可能在别处被并发取用，而字段可能被改写」的情形；但 `NewCopier` 之后并没有任何路径再去写它。于是这层原子性在当前代码里是防御性的，不承担实际同步职责。

`sync.Pool` 与标准库同名但来自 `internal/sync`。取不到时 `buf` 为 nil，代码显式再建一个——说明这里不假定 `New` 一定被调用（有些池实现会在 `New` 为 nil 时返回 nil）。

### 逐块循环里有两处「不信任对方」

循环体做三件事：从 `src` 读到缓冲区、把读到的部分写进 `dst`、累加已写字节。中间两处判定值得单看：

其一，写完检查 `nw < 0 || nr < int(nw)`——**写出的字节数比读到的还多，或为负**，属于实现违约。若此时没有错误返回，构造一个 `invalid write result`；若有错误，把 `nw` 归零并按错误返回。

其二，`nr != int(nw)` 时返回 `io.ErrShortWrite`。这条是「写了一半」的标准信号，让上层知道数据没全写进去。

读侧的错误处理里有一条注释：对 `er == io.EOF` 先做指针相等比较再走 `errors.Is`，注释写明这是「在 unwrap 遍历前做的快速指针身份检查」。于是正常结束走最快的那条分支。

<figure class="wiki-viz" data-viz="vald-f96-io-write-checks" data-kind="state-diff" data-title="三种写结果：正常、短写与违约（写多或负数）"></figure>

## 数据结构长什么样

### 一个实例两个字段

| 字段 | 类型 | 用途 |
|---|---|---|
| `pool` | `sync.Pool[*bytes.Buffer]` | 复用缓冲，`New` 按 `bufSize` 建 |
| `bufSize` | `int64`（原子读写） | 每次拷贝前读一次，可被 `LimitedReader` 收窄 |

包级单例 `cio = NewCopier(0)` 使用默认大小 `16 * syscall.Getpagesize()`。于是「默认缓冲」与「页大小」绑定，而不是某个固定字节数。

逐块路径里还有一处按需收窄：若 `src` 是 `*io.LimitedReader` 且 `l.N >= 1 && size > l.N`，把 `size` 改成 `l.N`。这避免「只剩几十字节却仍按整页缓冲读」的浪费。注意它只对逐块路径生效——两条快速路径根本看不到这段。

`copier` 的字段只有两个，但它们的组合方式决定了行为：`bufSize` 影响「每次读多少」，`pool` 影响「缓冲从哪来」。二者都在构造时确定，之后不再改变；逐块路径每次会重新读一次 `bufSize`，因此若将来有条路径改写它，效果是「下一次拷贝用新尺寸」，而不是「当前这次中途变化」。

`bufSize` 同时被两处使用：池的 `New` 用它决定新建缓冲的容量，逐块路径用它决定单次读的上限，且在拼出实际尺寸时还要受「缓冲当前容量」与「`LimitedReader` 剩余量」双重约束。这三处读的是同一个值，但用途不同，改一处就要同时确认另外两处仍然成立。

`Copier` 是接口而不是具体类型：`NewCopier` 返回 `Copier`，调用方拿不到 `copier` 的字段。这条封装让池与尺寸的实现细节留在包内，外部只能用 `Copy` 与 `CopyBuffer` 两个方法；代价是无法针对单个实例调整尺寸，要换尺寸只能新建一个。

### 上下文读写器是两个对称的结构

`ctxReader` 与 `ctxWriter` 各两个字段：`ctx` 与底层接口。构造函数先做非空校验，`ctx == nil` 返回 `ErrContextNotProvided`，底层为 nil 返回 `ErrReaderNotProvided` 或 `ErrWriterNotProvided`。两组构造函数（`NewReaderWithContext` 与 `NewReadCloserWithContext`）返回**同一个类型**，区别只在返回的接口是 `io.Reader` 还是 `io.ReadCloser`。

这意味着 `ctxReader` 的 `Close` 方法在「只是 Reader」的用法下也存在，只是调用方拿不到——`io.Reader` 接口里没有 `Close`。

### 别名层让调用方不必直接依赖标准库名字

`io.go` 开头用 `type` 块把 `Reader`、`Writer`、`Closer`、`ReadCloser`、`WriteCloser`、`PipeReader` 全部别名到 `io` 包的对应类型；`var` 块又把 `Pipe`、`EOF`、`NopCloser`、`Discard`、`ErrUnexpectedEOF`、`ErrClosedPipe`、`ErrNoProgress`、`ErrShortWrite`、`ErrShortBuffer` 别名过来。

这一层的用途是「让本包成为唯一入口」：包内其它文件只需引用 `internal/io`，就能同时拿到自研的 `Copier` 与标准库的那组类型，不必两处 import。代价是这些别名没有任何额外语义——它们与标准库对象是同一份，不会因为经过本包就获得新行为。

## 怎么实现的

### 读写在调用前检查一次取消

`ctxReader.Read` 与 `ctxWriter.Write` 都是先 `select` 到 `ctx.Done()` 就返回 `(0, ctx.Err())`，`default` 分支直接调用底层。检查只发生在调用**之前**，不覆盖「调用进行中」这段时间——底层的一次阻塞读不会被这次检查打断。

注释没有解释这个取舍，但从结构上看，它把「取消的及时性」交给底层的实现：包装层只保证「已经取消时不要发起新调用」。

### 关闭无论如何都先关底层

`Close` 的形状是：先把底层当 `io.Closer`（写侧是 `Closer`）尝试关闭，再检查上下文是否已取消。若已取消，返回 `errors.Join(ctx.Err(), err)`；否则返回底层的错误。

注释写得很明确：「即使上下文已结束也要关闭底层读取器，以便释放它持有的管道/文件描述符/协程」。这条规则与 `Read` 的「先查再调」形成对照：读路径在取消后拒绝发起新调用，关闭路径在取消后**仍然**执行。

`errors.Join` 的选择让调用方能同时看到「上下文错误」与「关闭错误」，而不是丢掉其中一个。若底层不是 `Closer`，`err` 为 nil，`Join(nil, nil)` 在有取消时仍会返回取消错误。

### `ReadAll` 读完再拷一份，超限的缓冲不回池

`ReadAll` 从 `bufferPool` 取缓冲（取不到就新建，初始容量 `bytes.MinRead × 2`），用 `safety.RecoverFunc` 包住 `buf.ReadFrom(r)`——把可能的 panic 转成 error。成功时按 `buf.Len()` 新建切片并 `copy` 拷出，**不复用缓冲本体**。

收尾的 `defer` 做两件事：`buf.Reset()`，然后只在 `Cap() <= maxReadAllPoolCap`（`1 << 20`）时才 `Put` 回池。超限的大缓冲被直接丢弃，不进池——这防止「一次读了大文件，池里就长期留着一个巨大缓冲」。

<figure class="wiki-viz" data-viz="vald-f96-io-readall-pool" data-kind="matrix-grid" data-title="ReadAll 的缓冲去向：取池、读入、拷出、按容量决定是否收回"></figure>

## 一次操作里数据怎么变

设用默认 `Copier` 把 10 万字节从普通 `io.Reader` 拷到普通 `io.Writer`。`Copy` 调 `copyBuffer(dst, src, nil)`：两次类型断言都失败，读一次 `bufSize`（`16` 页，在 4 KB 页上是 65536），从池里取一个缓冲（首次取不到就新建），进入循环。

第一轮读 65536 字节、写 65536 字节，`written = 65536`；第二轮读 34464 字节、写 34464 字节，`written = 100000`；第三轮读到 `io.EOF`，`nr` 为 0，直接返回 `written` 与 nil。`defer` 里 `buf.Reset()` 并把缓冲放回池。

若把源换成一个实现了 `WriterTo` 的类型，第一条断言命中，直接返回它的 `WriteTo` 结果——池里的缓冲完全没动，逐块循环也没跑。

若把源换成 `*io.LimitedReader{N: 1024}`，逐块路径把 `size` 收窄到 1024，只读一块就结束。

再看上下文包装：`NewReadCloserWithContext(ctx, f)` 得到一个 `ctxReader`。取消前每次 `Read` 都进 `default` 分支调底层；取消后第一次 `Read` 直接返回 `(0, ctx.Err())`；此时若调用 `Close`，底层仍被关闭，返回的错误是取消错误与关闭错误的 `Join`——若两者都不存在则返回 nil。

第三个场景是短写的判定链：设 `dst.Write` 只写进了 100 字节而读到了 200。此时 `nr < int(nw)` 不成立（100 不大于 200），`ew` 为 nil，于是 `written` 加 100，接着 `nr != int(nw)` 成立，返回 `io.ErrShortWrite`。若 `dst.Write` 返回 `(300, nil)`——写出比读到的多——会命中第一条判定：`nr < int(nw)` 为真且 `ew == nil`，构造 `invalid write result` 返回。两种情形都是「对方违反契约」，但走的分支不同：前者是标准错误，后者是自定义错误。

第四个场景是 `ReadAll` 的容量门槛：读 2 MB 的响应，缓冲从池里取出后 `ReadFrom` 会把它撑到 2 MB 以上，收尾时 `Cap() > 1 << 20`，于是 `Reset` 后**不回池**。下一次读同样大小又要新建一块。这让「偶发大响应」不会把池长期撑大，但也意味着大响应的分配代价每次都要付。

第五个场景把两条路径对照起来看同一份数据：10 万字节经普通读写器走逐块循环，缓冲取一次、放一次，共推进三轮；同样 10 万字节若源实现了 `WriterTo`，则一次 `WriteTo` 就结束，`bufSize` 读都没读。于是「拷贝的分块边界」不是 `Copier` 的属性，而是「参与方是否支持整体转移」的函数——同一个 `Copier` 实例在不同数据源上会表现出完全不同的分配与分块行为。

## 关键取舍

- **先试 `WriterTo`/`ReaderFrom`，再自己搬。** 尊重两端各自的优化实现；代价是这两条路径绕过缓冲池与 `LimitedReader` 收窄，行为由实现方决定。
- **缓冲池的 `New` 读原子字段。** 让容量可在构造时原子写入；代价是当前没有改写路径，这层原子性只是防御。
- **上下文只在调用前检查。** 保证「已取消就不再发起新调用」；代价是不能打断已经在进行的阻塞读写。
- **关闭时无条件关底层。** 保证资源释放；代价是关一个已取消的流仍可能阻塞在底层关闭上。
- **大缓冲不回池。** 防止池被一次大读「污染」；代价是大缓冲每次都要重新分配。

## 边界与常见误解

- **`CopyBuffer` 传入空缓冲会直接报错。** `len(buf) == 0` 返回 `empty buffer in CopyBuffer`；传 `nil` 才走默认池路径。
- **快速路径不走池。** 一旦 `WriterTo` 或 `ReaderFrom` 命中，缓冲池与 `LimitedReader` 收窄都不发生；把「`Copy` 一定按 `bufSize` 分块」当默认行为会误判。
- **`ctxReader` 的取消不打断进行中的读。** 检查在调用之前；一次阻塞读仍要等底层返回。
- **`ReadAll` 返回的是副本。** 缓冲在 `defer` 里被 `Reset` 甚至丢弃，返回值与池里的对象无关。
- **`Close` 的错误可能被 `Join`。** 取消与关闭错误同时存在时会一起返回；只看错误里的最后一条字符串会漏掉另一半。
- **`ctxReader` 与 `ctxWriter` 不是同一个类型。** 两组构造函数各返回一个结构，读侧写侧字段名不同（`r` 与 `w`），类型也不可互换；把两者当成「一个统一的带上下文包装」会写错断言。
- **`WriteTo`/`ReadFrom` 的错误原样返回。** 快速路径不做任何包装或翻译，`written` 的语义完全由实现方决定，可能与逐块路径的「累计成功字节」不同。
- **`ReadAll` 的初始容量与返回值容量无关。** 池里缓冲的初始容量是 `bytes.MinRead × 2`，但返回值是按 `buf.Len()` 新分配的切片；两者不一定是同一个数量级。

## 源码落点

- [包级入口与实例](/D:/opensource-repos/vector/vald/internal/io/copy.go#L27-L62)：`cio` 单例、`Copier` 接口、`defaultBufferSize` 与池的 `New`。
- [快速路径与逐块循环](/D:/opensource-repos/vector/vald/internal/io/copy.go#L78-L139)：两次类型断言、`LimitedReader` 收窄、写结果的两种异常判定与 `EOF` 的指针快判。
- [别名与池常量](/D:/opensource-repos/vector/vald/internal/io/io.go#L27-L58)：类型别名、错误别名、`bufferPool` 与两个容量常量。
- [上下文读取器](/D:/opensource-repos/vector/vald/internal/io/io.go#L60-L119)：两组构造函数的非空校验、`Read` 的前置检查与 `Close` 的无条件关底层。
- [上下文写入器](/D:/opensource-repos/vector/vald/internal/io/io.go#L121-L180)：与读取器对称的结构与同样的关闭规则。
- [EOF 读取器与 ReadAll](/D:/opensource-repos/vector/vald/internal/io/io.go#L182-L213)：恒返回 EOF 的实现、`safety.RecoverFunc` 包裹与超限缓冲不回池。

## 参考

- [vald 源码仓库](https://github.com/vdaas/vald)：`internal/io/copy.go` 与 `internal/io/io.go`，本页符号出处。
- [Go 标准库 io.Copy 的实现](https://pkg.go.dev/io#Copy)：`WriterTo`/`ReaderFrom` 的优先顺序来源；本页只用它核对「先问源后问目标」这一约定。

## 与主核 / AI 的关系

向量服务的传输路径上，「拷贝」与「取消」是两个高频环节：拷贝决定了搬运数据的代价，取消决定了失败时资源能否及时释放。这里的几个细节直接影响这两点：快速路径会绕过缓冲池、取消不打断进行中的读写、关闭无条件执行、大缓冲不回池。把它们当作标准库的等价实现去推断性能或取消语义，会在长读、大对象与提前取消的交叉点上得出错误结论。
