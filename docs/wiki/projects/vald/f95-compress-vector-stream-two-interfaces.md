---
project: vald
feature: compress-vector-stream-two-interfaces
title: "向量压缩的四条实现：同一接口下，字节接口与流接口走的不是同一条路径"
page_type: feature
schema_version: 2
refs:
  - path: internal/compress/compress.go
    symbols: [Compressor, CompressVector, DecompressVector, Reader, Writer]
  - path: internal/compress/gob.go
    symbols: [NewGob, gobCompressor, CompressVector, DecompressVector, Reader, Writer, gobReader, gobWriter, Read, Write, Close]
  - path: internal/compress/lz4.go
    symbols: [NewLZ4, lz4Compressor, CompressVector, DecompressVector, Reader, Writer, lz4Reader, lz4Writer]
  - path: internal/compress/zstd.go
    symbols: [NewZstd, zstdCompressor, CompressVector, DecompressVector, Reader, Writer, zstdReader, zstdWriter]
  - path: internal/compress/lz4_option.go
    symbols: [LZ4Option, defaultLZ4Opts, WithLZ4Gob, WithLZ4CompressionLevel]
---

# 向量压缩的四条实现：同一接口下，字节接口与流接口走的不是同一条路径

## 先讲个场景

索引目录里存着大量向量，落盘前要压缩。同一份数据有两种用法：一是一次性拿到整个 `[]float32` 再压成 `[]byte`，二是在读写索引文件时把它当作流来用。前者关心「压完多少字节」，后者关心「能不能接在 `io.ReadCloser` / `io.WriteCloser` 链上」。

两种用法对失败的定义也不一样：一次性压缩只要字节完整即可，出错就整块作废；流式使用则要处理「压缩器关闭失败但下游还需要关闭」「读端提前放弃但解码器有后台协程」这类部分失败。把它们当成同一件事的两种调用形式，就容易漏掉收尾动作。

Vald 的 `compress` 包用同一个 `Compressor` 接口同时提供这两类方法。看起来只是四组方法的简单组合，但真正实现时两种用法的差别远不止调用形式：字节接口必须一次成型（包括写入结束标记与校验和），流接口则要把「谁负责关闭下游」「出错时怎么合并错误」讲清楚。更麻烦的是 gob 这类编码器按消息为单位读写，而压缩器按字节流工作，两者之间还需要一层缓冲。

## 一句话职责

`Compressor` 声明四件事：`CompressVector` 与 `DecompressVector` 走整块字节，`Reader` 与 `Writer` 走流。`gob` 只提供编码本身，`gzip`、`lz4`、`zstd` 各自把 gob 的输出包进真实压缩算法，并通过构造函数注入的选项组合成具体的 `Compressor`。包内还有 `zstd`、`lz4`、`gzip`、`gob` 四个子目录，说明这些实现不是直接调用第三方库，而是先在自己的子包里定义一层 `New()`。

## 机制是什么

### 字节接口是「gob 后压缩」，顺序不可交换

`lz4Compressor.CompressVector` 先调 `gobc.CompressVector(vector)` 拿到 gob 字节，再把它写进 lz4 写入器。反过来（先压缩再编码）没有意义：gob 编码的是 Go 的 `[]float32` 结构，lz4 压缩的是字节流，两者输入类型不同，顺序在类型层面就固定了。`zstdCompressor` 与 `gzipCompressor` 同理。

`gobCompressor` 是这条链的基座，它自己不做压缩，只做 `Encode(vector)`：`CompressVector` 新建缓冲区、`NewEncoder(buf).Encode(vector)`、返回 `buf.Bytes()`；`DecompressVector` 反过来 `NewDecoder(...).Decode(&vector)`。它存在的意义是让上层压缩器不必各自处理 Go 值的序列化。

### 压缩级别的语义被显式改写

`lz4` 的压缩级别在两个地方被同一个规则改写：正数才走 `NewWriterLevel`（慢速高压缩模式），其余一律走默认的快速写入器。注释写得很明确：`pierrec/lz4` 把任何非零级别都当成高压缩，而 Helm 的默认值是 `-1`，若原样传下去就会让「默认配置」意外变成慢速模式。因此 `CompressVector` 里写的是 `NewWriterLevel(buf, max(l.compressionLevel, 0))`，`Writer` 里则是 `if l.compressionLevel > 0`。两处代码形式不同，但遵守同一条规则。

<figure class="wiki-viz" data-viz="vald-f95-compress-two-paths" data-kind="flow-chart" data-title="字节接口与流接口：gob 在前、压缩在后，但结束时机与关闭责任不同"></figure>

## 数据结构长什么样

### 四个实现共用一个接口，字段各自不同

| 实现 | 持有的字段 | 本页关注的区别 |
|---|---|---|
| `gobCompressor` | `transcoder gob.Transcoder` | 只做编码，不做压缩；`Reader`/`Writer` 直接包编解码器。 |
| `lz4Compressor` | `gobc Compressor`、`lz4 lz4.LZ4`、`compressionLevel int` | 组合 gob 与 lz4；级别在两个入口按同一规则映射。 |
| `zstdCompressor` | `gobc Compressor`、`zstd zstd.Compressor`、`eoptions []zstd.EOption` | 没有级别字段，改为把编码器选项透传给 `NewWriter`。 |
| `gzipCompressor` | `gobc Compressor`、`gzip gzip.Gzip`、级别字段 | 与 lz4 结构相近，但压缩库自己解释级别。 |

三类压缩实现都通过 `append(defaultXxxOpts, opts...)` 合并选项，把默认选项放在前面、调用方选项追加在后；`defaultLZ4Opts` 是 `WithLZ4Gob()` 与 `WithLZ4CompressionLevel(0)`。于是「不传任何选项」得到的对象是「gob + 快速 lz4」，而不是一个没有 gob 依赖的空壳。

`WithLZ4Gob` 在选项函数里新建一个 `NewGob(opts...)` 并赋给 `gobc`，说明 gob 层本身也可被替换（例如换成另一组 `GobOption`）；`WithLZ4CompressionLevel` 则只写字段、始终返回 `nil`，所以它是唯一不会被 `ErrOptionFailed` 包装的选项。

`gzipCompressor` 的结构与 lz4 几乎同构：`gobc`、`gzip`、`compressionLevel` 三个字段，构造函数同样先建 `gzip.New()` 再逐项应用默认选项。差别在于它的两个流类型都持有 `io.ReadCloser` 而非 `io.Reader`：`gzipReader` 的 `r` 字段类型是 `io.ReadCloser`，因此 `Close` 可以对 `r` 与 `src` 各调一次并合并错误；`lz4Reader` 与 `zstdReader` 的内部 `r` 只是 `io.Reader`，关闭责任自然落到 `src` 上。

### 字节接口与流接口的返回物不同

| 方法对 | 返回 | 谁持有缓冲区 |
|---|---|---|
| `CompressVector` / `DecompressVector` | `[]byte` / `[]float32` | 实现内部新建 `bytes.Buffer`，`Bytes()` 交出切片，生命周期由调用方负责。 |
| `Writer(dst)` / `Reader(src)` | `io.WriteCloser` / `io.ReadCloser` | 包装类型同时持有压缩器与 `dst`/`src`，关闭动作把两段责任合在一起。 |

这条差别解释了为什么两类方法的错误处理措辞不同：字节接口可以「错就整块丢弃」，流接口不能——已经写进 `dst` 的字节无法撤回，只能保证关闭被尝试过并把两个错误都报出来。

`gobReader` 的两个字段 `buf` 与 `off` 构成一个「已解码但未交付」的滑动窗口：`Read` 先用 `for gr.off >= len(gr.buf)` 判断窗口是否耗尽，耗尽就清空 `buf` 并 `Decode` 下一条消息，成功后 `copy(p, gr.buf[gr.off:])` 并推进 `off`。解码失败时它把 `buf` 截回零长再返回错误，因此一次失败不会留下半条消息供下次读到。这个缓冲区属于 reader 自身，不是调用方的切片，读写两端的边界因此天然不对齐。

四个压缩器都不缓存「已压缩结果」：每次 `CompressVector` 都新建缓冲区并重新编码，`zstdCompressor` 的 `eoptions` 只在构造写入器时被读取。于是同一向量压两次得到的是两份独立字节，调用方若要复用应当自己持有返回值，而不是期望实现内部做记忆。

## 怎么实现的

### 字节接口必须显式关闭写入器

`CompressVector` 里最容易忽略的一步是 `zw.Close()` 必须在取 `buf.Bytes()` 之前显式调用。lz4 的注释直接写了原因：关闭时才写入帧的结束标记与校验和，如果把它放进 `defer`，那两段会在 `buf.Bytes()` 取走快照之后才追加，返回的字节就是残缺帧。`zstd` 与 `gzip` 的字节接口同样显式 `Close`，只是把它们和错误一起返回。

错误处理也有差别：lz4 在 `Write` 或 `Flush` 失败时返回 `errors.Join(err, zw.Close())`，把原因与关闭结果一起带出；`zstd` 的 `CompressVector` 分步返回，不合并错误。这意味着调用方看到的错误文本取决于具体实现，不能假定统一格式。

### 流接口的责任在关闭时结算

`lz4Writer.Close` 与 `zstdWriter.Close` 结构相同：先关压缩写入器，若失败就返回 `errors.Join(dst.Close(), err)`，否则返回 `dst.Close()`。于是无论压缩器关闭成功与否，下游总会被关闭一次；两种失败都会被保留，不会被后者覆盖。`gobWriter.Close` 简单得多——它只调 `dst.Close()`，因为 gob 编码器不需要收尾。

读取侧不对称：`zstdReader.Close` 会先尝试对内部 reader 做一次类型断言 `interface{ Close() }` 并关闭，再关闭 `src`；注释说明 zstd 解码器有后台 goroutine，只有关闭它才会停。`lz4Reader.Close` 只关 `src`，不做类型断言。这个差异不是风格问题，而是两个库的解码器生命周期不同。

<figure class="wiki-viz" data-viz="vald-f95-compress-close-matrix" data-kind="matrix-grid" data-title="四种实现的字节接口与流接口在关闭、错误合并上的对照"></figure>

## 一次操作里数据怎么变

设一次写入把一段 `[]float32` 存成 lz4 压缩文件。调用方拿到 `Writer(dst)` 后得到 `lz4Writer`，里面持有一个 `io.WriteCloser` 和一个 `dst`。写数据时 `Write` 直接转发给 lz4 写入器，lz4 自行分帧；调用方写完后调 `Close`：先关 lz4 写入器，它写出结束标记，成功后再关 `dst`。若 lz4 关闭报错，`dst` 仍被关闭，两个错误合并返回。

读回时走 `Reader(src)` 得到 `lz4Reader`，`Read` 转发给 lz4 读取器，`Close` 只关 `src`——这里没有 zstd 那种「先关解码器再关源」的两步。

第三个场景是混合使用：先用 `CompressVector` 把一批向量写成文件，再用 `Reader` 从同一文件读回。两步之间没有任何共享状态，压缩级别只在写端生效，读端按帧自行解压；因此写端用了高压缩模式时，读端并不需要知道，也不需要相应配置。这种「写读解耦」让索引目录的迁移更容易，但也意味着一旦写端级别被改小，已有文件的解压路径不变、体积差异只体现在磁盘上。

再看 gob 流路径：`gobWriter.Write` 的行为是把每次传入的切片当作一条消息编码，返回 `len(p)`；`gobReader.Read` 则把一条解码出来的消息放进内部 `buf`，若 `off` 已越过末尾就再解一条，否则把剩余部分 `copy` 给调用方。这意味着「一次 `Write` 对应一条消息」，而「一次 `Read` 可能只拿到半条消息」，两者不对称。若调用方按固定大小切片写入，读回时的边界与写入时并不相同。

最后看字节接口：`CompressVector` 内部把 gob 的输出整段交给压缩器，再整体返回。它与流接口的差别在于缓冲区归属——字节接口返回的是新建缓冲区的切片，流接口返回的是包装好的 `io.ReadCloser`，谁负责关闭、何时可读都不相同。

还有一个顺序差异值得对照：`gzipCompressor.CompressVector` 先建写入器再编码 gob，而 `lz4Compressor` 与 `zstdCompressor` 先编码 gob 再建写入器。两条路径的结果相同，但失败点不同——前者在 gob 编码失败时已经构造了一个未关闭的写入器，后者不会。源码没有为此添加清理分支，说明这类构造失败被视为可忽略的短命对象；调用方不必假定哪种顺序被采用，只要按返回值判断整体成败即可。

## 关键取舍

- **gob 编码作为公共基座。** 三种压缩器都依赖 `gobc`，把 Go 值的序列化从压缩实现里剥离。好处是压缩器只处理字节，代价是任何格式变化都要同时改动 gob 层，且压缩产物必须先解码才能拿到向量。
- **默认选项前置。** `append(defaultXxxOpts, opts...)` 让调用方的选项覆盖默认值；`WithLZ4Gob` 在选项函数里新建 gob 实例，说明「换 gob」比「换压缩库」更容易。代价是选项的生效顺序依赖这个拼接位置，写在默认项之前的自定义逻辑不会被执行。
- **级别映射在实现层解决，不在文档层。** lz4 的「非正数即快速模式」规则写在两处代码与注释里，而不是靠调用方约定；代价是同一个「级别」参数在 lz4 与 gzip 上的含义不同——前者是搜索深度档位，后者直接传给标准库。
- **关闭错误合并而不是覆盖。** `errors.Join` 让压缩器关闭失败与下游关闭失败都被看到；代价是调用方无法用单一类型判断「到底哪一步坏了」，需要读错误文本或解包。

## 边界与常见误解

- **字节接口不关闭就不完整。** lz4 的帧结束标记与校验和只在 `Close` 时写出；若把它放进 `defer` 并在其之前读取缓冲区，得到的是缺尾的字节流，解码可能失败或缺少校验。
- **压缩级别在 lz4 上不是越大越慢的连续量。** 只有正数才进入高压缩模式，其余（包括 Helm 默认的 `-1`）都落到快速写入器；把它当成「越小越快」的连续旋钮会误判实际路径。
- **gob 流的读写边界不对称。** `Write` 每次编码一条消息并返回 `len(p)`，而 `Read` 可能跨多次调用才交出一条消息的全部字节；按写入时的切片大小去读回并不成立。
- **gzip 的读端会关闭两段。** `gzipReader.Close` 先关内部 reader、失败时把 `src` 的关闭结果与之合并；lz4 与 zstd 的读端没有这层对称，只关心 `src`。把「关一次就够了」当作所有实现的共性，会在 gzip 路径上漏掉对 `src` 的处理。
- **实现顺序并不统一。** gzip 先建写入器再编码 gob，lz4 与 zstd 先编码再建写入器；失败时前者会留下一个未关闭的写入器。调用方不应依赖某一种顺序来判断资源是否已释放。

## 源码落点

- [接口与四个方法的职责](/D:/opensource-repos/vector/vald/internal/compress/compress.go#L19-L24)：`Compressor` 的字节与流两组入口。
- [gob 基座与流包装](/D:/opensource-repos/vector/vald/internal/compress/gob.go#L26-L134)：`NewGob`、字节接口的编解码，以及 `gobReader` 的缓冲区与 `gobWriter` 的逐次编码。
- [lz4 的级别映射与关闭顺序](/D:/opensource-repos/vector/vald/internal/compress/lz4.go#L46-L156)：`max(level, 0)`、显式 `Close` 后取字节、`errors.Join` 的关闭合并。
- [zstd 的选项透传与读者关闭](/D:/opensource-repos/vector/vald/internal/compress/zstd.go#L32-L161)：`eoptions` 传给 `NewWriter`、`zstdReader.Close` 的两步关闭。
- [lz4 选项与默认值](/D:/opensource-repos/vector/vald/internal/compress/lz4_option.go#L17-L47)：`defaultLZ4Opts` 的两项与 `WithLZ4CompressionLevel` 的规则说明。

## 参考

- [Vald 源码：internal/compress](https://github.com/vdaas/vald/tree/main/internal/compress)：本页依据的源码位置；未在本机编译 Vald，未运行其 Go 测试。
- [pierrec/lz4 的写入器接口](https://pkg.go.dev/github.com/pierrec/lz4/v4)：`NewWriter` 与 `NewWriterLevel` 的差别来源；本页只用 Vald 源码里的调用方式核对，不引用未验证的性能数据。

## 与主核 / AI 的关系

把向量存进索引目录时，「压缩」不止是算法选择，还包括谁来收尾、谁负责关闭：字节接口漏掉一次 `Close` 就会得到残缺帧，流接口漏掉下游关闭就可能泄漏文件描述符。对以向量检索为基础的模型流程而言，这类细节决定了索引能否被完整读回，而不是决定了压缩率高低；把它当成纯性能开关会掩盖数据完整性风险。
