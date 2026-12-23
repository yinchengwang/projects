---
project: vald
feature: storage-abstraction-compression
title: "storage 抽象与压缩编码链：Reader/Writer 只谈流，gob/gzip/lz4/zstd 四选一"
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/sidecar/service/storage/storage.go
    symbols: [Storage, bs, New, initCompressor, initBucket, Start, Stop, Reader, Writer, StorageInfo]
  - path: pkg/agent/sidecar/service/storage/option.go
    symbols: [Option, defaultOptions, WithErrGroup, WithType, WithBucketName, WithFilename, WithFilenameSuffix, WithS3Opts, WithS3SessionOpts, WithCloudStorageOpts, WithCloudStorageURLOpenerOpts, WithCompressAlgorithm, WithCompressionLevel]
  - path: pkg/agent/sidecar/service/storage/info.go
    symbols: [StorageInfo]
  - path: internal/config/compress.go
    symbols: [CompressAlgorithm, GOB, GZIP, LZ4, ZSTD, AToCompressAlgorithm]
  - path: internal/config/blob.go
    symbols: [BlobStorageType, S3, CloudStorage, AtoBST, Blob]
---

# storage 抽象与压缩编码链：Reader/Writer 只谈流，gob/gzip/lz4/zstd 四选一

## 先讲个场景

巡检镜像里，一个 agent Pod 的 sidecar 每写完一代索引就把活动目录打成 tar，恢复用的 initcontainer 再把对象拉回本地解包。索引体积很大，直接上传原始 tar 很慢，于是在配置里加一行压缩算法。问题是：备份、恢复、对象存储这三方怎么各自只改一行？能不能换一种对象存储而不重写备份代码？算法名写错了，是在启动时就报错还是等第一次备份才失败？读写两侧的配置必须一致，否则压缩器会把未压缩的字节当成压缩流，或者解压器会把 tar 头当压缩块的一部分。本页讲 `pkg/agent/sidecar/service/storage` 这个包：它用 `Storage` 接口把备份、恢复和对象存储隔开，用 `bs` 包把压缩器和桶拼在一起，用四个 `With*` 选项把算法和级别交给通用 `compress.Compressor` 接口。读完本页应当能回答：默认配置下压缩是开还是关、四种算法各自怎么建流式读写器、两边为什么会同时读到同一份压缩设置，以及换存储时到底哪一层在变、哪一层不动。

## 一句话职责

`storage.New(opts...)` 构造的 `bs` 把一个 `blob.Bucket`（s3 或 cloudstorage 实现）和一个可选的 `compress.Compressor` 组合起来，对外只暴露 `Reader(ctx) (io.ReadCloser, error)` 与 `Writer(ctx) (io.WriteCloser, error)` 等五个方法：Reader/Writer 先向桶要 `filename+suffix` 对应的流，再在原始流外包一层压缩或解压器。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f62-storage-layers" data-kind="arch-layers" data-title="四层各自只认下一层的接口：换存储不碰备份，开压缩不碰上传"></figure>

`Storage` 接口只有五个方法：`Start(ctx) (<-chan error, error)`、`Stop(ctx) error`、`Reader(ctx) (io.ReadCloser, error)`、`Writer(ctx) (io.WriteCloser, error)`、`StorageInfo() *StorageInfo`。备份方的 observer 只调 `Writer`，恢复方的 restorer 只调 `Reader`，两者都不关心下面挂的是 gzip 还是 zstd，也不关心桶是 S3 还是云存储。接口下面真正干活的是 `bs` 结构体：

- `Start(ctx)` 在第一次调用时执行 `initBucket(ctx)`：按 `storageType` 走 `config.AtoBST` 的两个分支之一，建出 `b.bucket`，然后 `b.bucket.Open(ctx)`；返回一个容量为 1 的错误通道 `ech`，当前实现不会往里面写任何东西，只是让调用方拿到一个可读的通道。
- `Stop(ctx)` 在 `b.bucket != nil` 时调 `b.bucket.Close()`，否则返回 `nil`。s3 实现的 `Close()` 是空操作；cloudstorage 实现的 `Close()` 在桶未打开时返回 `ErrBucketNotOpened`。
- `Reader(ctx)` 与 `Writer(ctx)` 结构对称：先向桶要 `b.filename+b.suffix` 对应的读端或写端，再按 `b.compressor != nil` 决定要不要包一层压缩器；包装失败时把刚打开的桶流关掉，并用 `errors.Join` 把两个错误合并返回。
- `StorageInfo()` 把 `storageType`、`bucketName`、`filename+suffix` 汇报给 observer，作为 `BackupInfo` 里的存储信息。

压缩层由 `New(opts...)` 里的 `initCompressor()` 一次性建好：它先合并 `defaultOptions` 与传入的选项，然后按 `compressAlgorithm` 走 `config.AToCompressAlgorithm` 的分支。不压缩的唯一方式是把这个字段设成空字符串；但 `defaultOptions` 已经把算法默认设为 `"gzip"`，所以想关闭压缩必须在配置里显式给空值。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f62-storage-compress-branch" data-kind="flow-chart" data-title="initCompressor 的分叉：空串不套层；gob/gzip/lz4/zstd 四选一，其余报错"></figure>

`bs` 的字段分成三组：压缩组有 `compressor compress.Compressor`、`compressAlgorithm string`、`compressionLevel int`；桶组有 `bucket blob.Bucket`、`bucketName`、`storageType`，以及两套实现各自的选项切片 `s3Opts`、`s3SessionOpts`、`cloudStorageOpts`、`cloudStorageURLOpenerOpts`；再加上 `filename`、`suffix` 两个拼对象名的字段和共享的 `eg errgroup.Group`。`defaultOptions` 里有四条：`WithErrGroup(errgroup.Get())`、`WithCompressAlgorithm("gzip")`、`WithCompressionLevel(-1)`、`WithFilenameSuffix(".tar.gz")`。这四条决定了“什么都没配”时的行为：压缩是开的，算法是 gzip，级别是 -1（库自定默认），对象名以 `.tar.gz` 结尾。

`StorageInfo` 只有三个字符串字段：`Type`（`config.AtoBST(b.storageType).String()` 的结果，可能是 `"s3"`、`"cloud_storage"` 或 `"unknown"`）、`BucketName`、`Filename`（拼好的 `filename+suffix`）。它出现在 observer 记录的 `BackupInfo` 里，也被备份日志使用。`blob.Bucket` 接口在 `internal/db/storage/blob/blob.go`，只有 `Open(ctx) error`、`Close() error`、`Reader(ctx, key) (io.ReadCloser, error)`、`Writer(ctx, key) (io.WriteCloser, error)` 四个方法——没有压缩、没有 tar、没有重试，重试完全由具体桶实现内部决定。`compress.Compressor` 接口在 `internal/compress/compress.go`，有 `CompressVector`、`DecompressVector`、`Reader(src) (io.ReadCloser, error)`、`Writer(dst) (io.WriteCloser, error)` 四个方法；`storage` 只使用 `Reader` 与 `Writer` 两个流式方向，向量压缩那两个方法是为了同一接口能服务 agent 内部的向量存取。

`config.CompressAlgorithm` 是 `uint8` 枚举：`GOB = 1`、`GZIP`、`LZ4`、`ZSTD` 依次递增，`AToCompressAlgorithm` 对输入做 `strings.ToLower` 后匹配 `"gob"`、`"gzip"`、`"lz4"`、`"zstd"`，未匹配返回 0。因为 `"gob"` 对应的枚举值是 1，0 永远不会被当作合法算法，`switch` 的 `default` 分支就能准确识别拼写错误。`config.AtoBST` 同理，匹配 `"s3"` 与 `"cloud_storage"`。

把这几个结构的字段名与职责对着看：`bs` 里与桶交互的只有 `bucket` 一个字段，旁边四份选项切片只服务于装配那一刻；与压缩交互的只有 `compressor` 一个字段，旁边的 `compressAlgorithm` 与 `compressionLevel` 在建好之后不再被读取。`filename`、`suffix` 两个字符串不参与任何分支判断，只参与拼字符串。`StorageInfo` 是 `StorageInfo()` 每次现拼的一次性值对象，不是 `bs` 上缓存的字段。`blob.Bucket` 的四个方法里没有名字或后缀的概念，key 对桶来说就是一个不透明字符串；`compress.Compressor` 的四个方法里没有 key、没有上下文，只有流与字节切片。所以换一个存储实现，只需要实现 `Open`、`Close`、`Reader`、`Writer` 四个方法并返回能用的流；换一个压缩算法，只需要实现四种方法并让 `Reader`/`Writer` 完成双向转换。版本演进时最常改动的两处也在这里：`defaultOptions` 决定默认就压缩，“配置项是否有零值语义”则决定不清空就会沿用默认值——这种套路在选项模式里很常见，但它意味着“没写这一项”和“写了空字符串”是两种不同状态。

最后看四种流对象在类型层面上的差异。gzip、lz4、zstd 的写入器都持有两个接口值：压缩库自己的写入器（负责把字节变成压缩块）和底层的 `io.WriteCloser`（负责把块送进桶）；读取器则持有压缩库的读取器与底层 `io.ReadCloser`。gob 的写入器只持有底层写入器与一个编码器，读取器持有底层读端、一个解码器，外加 `buf []byte` 和偏移 `off` 两个游标状态，因为它的解码必须以整条 record 为单位。三种压缩器的读取器与写入器在类型上都是不同的具体类型（`gzipReader`、`gzipWriter` 等），但对外都只以 `io.ReadCloser`、`io.WriteCloser` 出现，`bs` 的 `compressor` 字段也只认 `compress.Compressor` 接口，从来不依赖具体类型。

请求侧的临时数据同样值得记下来：`storage` 自身没有队列、没有缓冲池、没有锁；所有可变状态要么在 `bs` 的配置字段里（构造后只读），要么在每一次调用局部创建的流与 goroutine 里。`Start` 里唯一的共享状态是 `b.bucket`，而它只在启动阶段写一次，之后只读。因此从数据结构的视角看，这个包是“配置对象 + 一对流工厂”，理解它只需要记住三件事：谁被包在谁外面（压缩器包住桶流）、关闭从外到内、以及文件名只是 `filename+suffix` 的拼接结果。

## 怎么实现的

### 构造顺序：先定选项，再建压缩器，桶推迟到 Start

`New(opts...)` 先 `new(bs)`，把 `defaultOptions` 和传入的选项依次作用到它上面，任一选项返回错误就用 `errors.ErrOptionFailed` 包一层（附带出错的选项值）返回。之后调用 `b.initCompressor()`：这一步只构造压缩器对象，不打开任何流；错误直接返回，不再包 `ErrOptionFailed`。桶不在 `New` 里建，因为 cloudstorage 的 URLOpener 需要 `ctx` 来开桶，而 `New` 没有 `ctx`。`initBucket(ctx)` 直到 `Start(ctx)` 才第一次执行，并且每次调用 `Start` 都会执行一次（没有“已初始化就跳过”的判断）。`Start` 里的 `ech := make(chan error, 1)` 只是把通道交给调用方，没有 goroutine 向它发送，调用方若选择监听也只是永远等不到错误。

### 算法分支：gob 只编码，三种压缩器带级别

`initCompressor` 的 `switch` 有五个出口。`GOB` 分支调用 `compress.NewGob()`，不带级别选项；gob 是 `encoding/gob` 风格的编码器，把每次 `Write` 的 `[]byte` 编成一条带长度前缀的 record，读取时逐条解码回字节流，它不减少体积。`GZIP` 分支调用 `compress.NewGzip(compress.WithGzipCompressionLevel(b.compressionLevel))`；`LZ4` 分支调用 `compress.NewLZ4(compress.WithLZ4CompressionLevel(b.compressionLevel))`；`ZSTD` 分支调用 `compress.NewZstd(compress.WithZstdCompressionLevel(b.compressionLevel))`。`default` 返回 `errors.ErrCompressorNameNotFound(b.compressAlgorithm)`，把原始字符串放进错误里便于定位配置拼写。

级别参数只对 gzip 与 zstd 直接生效：`defaultOptions` 给的 -1 会被传给 gzip 的 `NewWriterLevel` 与 zstd 的 writer 选项。LZ4 的 `Writer(dst)` 有自己的判断：`compressionLevel > 0` 时用 `lz4.NewWriterLevel(dst, l.compressionLevel)`，否则用默认的 `lz4.NewWriter(dst)`。`GOB` 分支忽略级别字段。四种算法名的比较都先经过 `strings.ToLower`，配置写 `"GZIP"` 与 `"gzip"` 等价。

### 四种压缩器的流式 Reader/Writer 形状

gzip、lz4、zstd 的 Reader/Writer 都是“适配器”结构：保存压缩库的流对象与底层 `src`/`dst` 引用，`Read` 直接转发给压缩库，`Close` 先关压缩库流再关底层流，两处错误用 `errors.Join(dst.Close(), err)` 合并。gob 的形状略有不同：`gobReader` 里有一个 `buf []byte` 与偏移 `off`，`Read` 先把当前 record 里剩余字节拷贝给调用方，拷完后调用 `decoder.Decode(&gr.buf)` 取下一整条 record；`gobWriter.Write` 每次 `encoder.Encode(&p)` 把整块字节作为一条 record 写出；`gobReader.Close` 与 `gobWriter.Close` 只关底层流，没有额外缓冲要冲。因此四种算法在流层面都满足 `io.Reader`/`io.ReadCloser` 与 `io.Writer`/`io.WriteCloser`，`storage` 与 `backup` 不需要知道区别。

### Reader：先开桶流再包解压器，失败就把桶流关掉

`Reader(ctx)` 的第一句是 `r, err = b.bucket.Reader(ctx, b.filename+b.suffix)`。s3 的实现会创建一个管道与一个在错误组里运行的 goroutine：循环用 `GetObject` 以 `Range: bytes=offset-(offset+maxChunkSize-1)` 拉取块，把块内容 `io.Copy` 进管道写端，按块大小推进 `offset` 直到读到不足一块。遇到 `ErrBlobNoSuchBucket`、`ErrBlobNoSuchKey` 或 `ErrBlobInvalidChunkRange` 这类不可重试错误时，它记录警告并结束（读端随后拿到 EOF）；其他错误会交给 `getObjectWithBackoff` 的退避重试，重试耗尽后经 `pw.CloseWithError` 传给读端。cloudstorage 的实现直接 `c.bucket.NewReader(ctx, key, c.readerOpts)`；如果错误码是 `gcerrors.NotFound`，它记录警告并返回 `io.NopCloser(io.NewEOFReader())`——也就是说，“对象不存在”在云存储路径上和空对象无法区分。

拿到原始读端 `r` 之后，若 `b.compressor != nil`，执行 `cr, cerr := b.compressor.Reader(r)`。解压器构造失败（例如 gzip 头不合法、流连魔数都不对）时，代码把 `errors.Join(cerr, r.Close())` 返回，而不是只返回 `cerr`：刚打开的桶读端必须关掉，否则 s3 侧为它起的 goroutine 与连接会在每次退避重试中泄漏一份。成功时 `r = cr` 并返回解压后的读端。对 gob 而言，`b.compressor.Reader(r)` 不会返回错误，因为解码器构造时不读流，魔数不合法的错误要到第一次 `Read`/`Decode` 才会暴露。

### Writer：对称的包装，Close 承担两层收尾

`Writer(ctx)` 先 `w, err = b.bucket.Writer(ctx, b.filename+b.suffix)`。s3 的实现每次 `Open` 都会：若上一次的管道读端还在，先 `CloseWithError(io.ErrClosedPipe)` 并等待上一次上传 goroutine 结束，再新建一对管道；然后在错误组里起 goroutine，包装 `safety.RecoverFunc` 运行 `w.upload`——用 `s3manager.NewUploaderWithClient` 配好 `PartSize` 与校验和选项，调用 `client.Upload(ctx, input)` 把管道读端上传到 `Bucket/Key/ContentType`，结束时 `pr.CloseWithError(err)` 把上传结果送回读端并把错误存进 `w.err`。cloudstorage 的实现直接 `c.bucket.NewWriter(ctx, key, c.writerOpts)`，它的 `Close` 负责完成提交。

拿到桶写入器 `w` 之后，若有压缩器，执行 `cw, cerr := b.compressor.Writer(w)`，失败同样 `errors.Join(cerr, w.Close())` 把刚打开的桶写入器关掉。成功时返回 `cw`。这里的 `Close` 是两层：压缩器的 `Close` 先把 gzip/lz4/zstd 的尾部或缓冲冲出去，再调用底层 `dst.Close()`；底层 s3 写入器的 `Close` 关闭管道写端，`wg.Wait()` 等上传 goroutine 结束，若有 `w.err` 就返回它。所以一次成功的 `sw.Close()` 意味着压缩流完整结束、上传 goroutine 正常结束；一次失败的 `sw.Close()` 会把任意一层的错误带回给备份函数，由它决定整次备份失败。

### 两种桶实现的装配：选项各自保留，接口相同

`initBucket(ctx)` 里，`config.S3` 分支先 `session.New(b.s3SessionOpts...).Session()` 得到会话，再 `s3.New(append(b.s3Opts, s3.WithErrGroup(b.eg), s3.WithSession(s), s3.WithBucket(b.bucketName))...)`。注意 `append` 的参数顺序：`b.s3Opts` 在前，内置的三个选项在后，所以调用方无法通过 `s3Opts` 覆盖错误组、会话与桶名；而 `s3Opts` 里可以带 `s3.WithMaxPartSize`、`s3.WithMaxChunkSize`、`s3.WithReaderBackoff` 与 `s3.WithReaderBackoffOpts`。`config.CloudStorage` 分支先 `urlopener.New(b.cloudStorageURLOpenerOpts...).URLOpener(ctx)`，再 `cloudstorage.New(append(b.cloudStorageOpts, cloudstorage.WithURLOpener(uo))...)`，URLOpener 同样在最后、不可被覆盖。两个分支都用 `b.bucket` 接结果；默认返回 `errors.ErrInvalidStorageType`，不会在未知类型上做任何回退。

`usecase/internal/blobstorage.New(cfg, eg, clientOpts...)` 是装配这两个参数组的地方：它先按 `cfg.AgentSidecar.Client.Net.Opts()` 建出拨号器与 HTTP 客户端（sidecar 会追加传输退避选项，initcontainer 不加），再把这些选项分发给 `storage.New`：S3 会话选项从 `cfg.AgentSidecar.BlobStorage.S3.*` 取，云存储选项从 `CloudStorage.*` 取，`WithFilename(cfg.AgentSidecar.Filename)` 与 `WithFilenameSuffix(cfg.AgentSidecar.FilenameSuffix)` 来自同一份配置，压缩算法与级别来自 `cfg.AgentSidecar.Compress`。这正是读写两侧必须同配的原因：sidecar 与 initcontainer 读的是同一份 sidecar 配置，对象名、算法、级别都从那里来。

### 可读性与错误形状：接口下方的重试与缺失语义

`reader.Open` 里还有一层细节：`isBlobNotRetryable` 把 `ErrBlobNoSuchBucket`、`ErrBlobNoSuchKey`、`ErrBlobInvalidChunkRange` 归为立即放弃的错误；`getObjectWithBackoff` 只在 `backoffEnabled` 时才包 `bo.Do`，并把可重试错误标成 `true` 让退避循环继续，不可重试错误标成 `false` 立即返回。cloudstorage 侧则把 `gcerrors.NotFound` 转成空读器。两种桶对“对象不存在”的表示并不相同：s3 侧是读到 EOF，cloudstorage 侧也是读到 EOF（空读器），所以上层拿到的表现一致——读到空流；但空流再交给 gzip 解压器会因为没有魔数而报错，交给 `tar.NewReader` 则得到“空 tar”。这两条路径最终分别落到恢复流程的不同分支上，属于 storage 层边界之外的话题。

### 缓存级别与压缩级别的区别

`compressionLevel` 只对 gzip、lz4、zstd 三种有意义的压缩器生效，gob 完全忽略它；它也不是“缓存块大小”或“分片大小”。s3 的分片大小 `maxPartSize` 与读块大小 `maxChunkSize` 是 `s3.Option`，经 `WithS3Opts` 传给 `s3.New` 并分别交给 `writer` 与 `reader`；cloudstorage 的写缓冲 `WithWriteBufferSize` 是 `cloudstorage.Option`。三组选项互不相干：级别影响压缩率与 CPU，分片/读块大小影响请求粒度与并发，写缓冲影响云存储客户端在内存中攒多少字节再上传。

### StorageInfo 与对象名

`StorageInfo()` 每次调用都现拼一个结构返回，`Type` 来自枚举的 `String()`，`Filename` 是 `filename+suffix`。备份与恢复拼 key 用的也是同一个表达式 `b.filename+b.suffix`。后缀不参与算法判断：默认后缀 `.tar.gz` 与默认算法 gzip 只是约定；若把算法改成 zstd 而仍保留默认后缀，对象名会继续叫 `.tar.gz`，恢复时按配置里的算法用 zstd 解压，照样工作。名字给人的暗示不等于解码方式。

### 为什么 gzip 和 zstd 直接给级别，lz4 还要判断一次

gzip 的 `NewWriterLevel` 接受 -1 表示使用库的默认压缩级别，`defaultOptions` 给的正是 -1，直接透传即可。zstd 的选项 `WithZstdCompressionLevel` 同样接受 -1，所以 gzip 与 zstd 的构造代码形如 `compress.NewGzip(compress.WithGzipCompressionLevel(b.compressionLevel))`，一次传下去不再检查。lz4 库的分级 writer 对非正数级别的处理与另外两个不同：`lz4.NewWriterLevel` 的语义要求级别为正，所以 `lz4Compressor.Writer` 先判断 `l.compressionLevel > 0`，为正才调用分级构造，否则退回到不带级别参数的 `lz4.NewWriter`。`CompressVector` 里的 `max(l.compressionLevel, 0)` 是同一个意思的另一处写法。这不影响读写两侧的兼容：级别只影响编码效率，解码器对所有级别的流都能解。

### 为什么 StorageInfo 不带压缩信息

`StorageInfo` 里只有类型、桶名、文件名三个字段，没有算法、级别或格式版本。备份日志与 observer 的 `BackupInfo` 记录的是“存到了哪里、叫什么名字”，不是“怎么编码”。这带来一个运维上的后果：仅看对象名与备份记录无法判断对象是怎么编码的，判断只能来自当前生效的 sidecar 配置。因为 sidecar 与 initcontainer 的 `blobstorage.New` 都从同一份配置读取，运行时两侧天然一致；风险只出现在改动配置之后旧对象尚未重备份或被清理的时间窗口。

### 什么时候不该用这一层压缩

gzip、zstd 默认开启对索引目录是划算的，但有两类场景值得把算法显式设为空字符串：一是排查问题时要看对象里的原始 tar（例如用外部工具直接解包检查 mtime、文件名与元数据）；二是底层存储已经自带透明压缩或去重，再压一层只会增加 CPU 与延迟，而且压缩后的对象使服务端的范围读取与去重都更难。把算法设为空串后，`compressor` 为 nil，`Reader`/`Writer` 直接返回桶的流，其余逻辑不变。

### 源流关闭的两条路径

`Reader` 与 `Writer` 里都有“刚打开桶流、再构造包装器”的两步，第二步失败时都要把第一步的流关掉。s3 reader 的流带有一个 goroutine，若不关闭，该 goroutine 会持续向管道写而无人读；s3 writer 的流更明显：它还占着一对管道与一次上传。这两处 `errors.Join(cerr, r.Close())` / `errors.Join(cerr, w.Close())` 的注释写得很直白：不退避重试中反复泄漏。读者若在别处复制这种组合写法，需要保持这条规则：谁打开，谁在失败路径上也必须负责关闭。

### s3 上传 goroutine 的错误出口

s3 writer 的 `upload` 出错时先把错误经 `pr.CloseWithError(err)` 送回管道读端，再存进 `w.err`；`Close()` 在 `wg.Wait()` 后检查 `w.err` 并把它作为自己的返回值。因此上传阶段的失败不会在 `Write` 时立即暴露——`Write` 只是往管道里写，管道读端被关闭后下一次写入才返回 `io.ErrClosedPipe` 一类的错误；也可能所有字节都写入成功，直到 `Close` 时才发现上传失败。`backup` 对 `sw.Close()` 的错误做检查正是为了抓住这种情况。

### Start 的返回通道与常见误用

`Start(ctx)` 返回的 `ech` 通道容量为 1，但当前实现从未向它发送数据，也没有启动监听它的 goroutine。调用方若把 `Start` 当成“后台有错误会上报”，会等不到任何信号；真正的错误只来自 `Start` 本身的返回值与后续 `Reader`/`Writer` 的返回值。`Stop` 会调用桶的 `Close`，cloudstorage 在桶未打开时返回 `ErrBucketNotOpened`，所以调用顺序必须先 `Start` 再 `Stop`，这一点在 sidecar 与 initcontainer 的装配中由 usercase 的启动顺序保证。

### 配置从 YAML 到 storage 选项的对应

`config.Blob` 里的 `storage_type` 与 `bucket` 直接进 `WithType` 与 `WithBucketName`；`S3` 配置里的 endpoint、region、access_key、secret_access_key、token、max_retries、force_path_style 等进 `s3SessionOpts`，`max_part_size`、`max_chunk_size` 进 `s3Opts`；`CloudStorage` 配置里的 URL、write_* 头与 `write_buffer_size` 进 `cloudStorageOpts`，凭据文件/JSON 进 `cloudStorageURLOpenerOpts`；`sidecar.filename`、`filename_suffix` 进 `WithFilename`、`WithFilenameSuffix`；`compress.compress_algorithm` 与 `compress.compression_level` 进 `WithCompressAlgorithm`、`WithCompressionLevel`。恢复退避开关 `restore_backoff_enabled` 同时进 `restorer.WithBackoff` 与 `s3.WithReaderBackoff`，并在 `s3.WithReaderBackoffOpts` 里带上 `restore_backoff` 选项，让恢复在 storage 层内部也有重试。把这些对应关系按配置文件逐项对照，就能解释“为什么改了某个字段没有生效”：字段没有接进对应选项，就会被 `defaultOptions` 的默认值取代。

### 测试与行为确认的落点

`pkg/agent/sidecar/service/storage` 包本身只包含四个源文件，行为大多通过与上层联调或依赖注入验证：`defaultOptions` 默认 gzip、未知算法名在 `New` 返回错误、Reader/Writer 包装失败时关掉底层流。阅读或修改这一层时，手工核对的重点是三条：其一，配置里写空串是否真的走到了 `if b.compressAlgorithm == ""` 分支；其二，将算法从 gzip 换成 zstd 后 initcontainer 是否从同一配置读到 zstd；其三，模拟包装失败确认桶流被关闭。这三条各自对应源码里的一处分支，不需要运行真实对象存储即可判断。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f62-storage-stream-layer" data-kind="cache-hierarchy" data-title="一条字节流向下：tar → 压缩器 → 桶 writer；Close 从外向内收尾，错误沿原路回传"></figure>

一次备份里，`observer.backup` 调用 `o.storage.Writer(wctx)` 得到 `sw`，随后 `io.Copy(sw, prr)` 把 tar 管线产生的字节写进去。数据经过的层次是：tar 头与文件内容 →（若启用了压缩）压缩器 → 桶写入器 → 对象存储。不压缩时第二层只是透传，`sw` 直接就是桶写入器；gzip、lz4、zstd 在每次 `Write` 时把字节喂给压缩库并接收压缩块，交给底层；gob 则把每次 `Write` 的字节切片编成一条 record。整个过程中没有临时文件，压缩块边产生边流向桶。

收尾阶段，备份函数在一切检查通过后调用 `sw.Close()`。如果 `sw` 是压缩器写入器，它先结束压缩流（gzip/lz4/zstd 写尾部与缓冲，gob 无额外动作），再关底层 `dst`；这一层若出错，另一层仍会被关闭，两个错误合并后返回。底层 `dst.Close()` 在 s3 里关闭管道写端并等待上传 goroutine，上传成功则对象成为可读的完成态，失败则 `w.err` 被带回；在 cloudstorage 里则完成对象提交。对象从“上传中”变为“完成态”的时机，就是最底层 `Close` 成功返回的时刻。

失败时，错误沿原路回传：桶写入器 `Write` 失败（管道写端已关、网络出错）会作为压缩器 `Write` 的错误返回给 `io.Copy`；gob 的 `encoder.Encode` 失败同样让 `Write` 返回错误；`io.Copy` 拿到非 nil 后 `backup` 走 defer 路径：先 `cancel()` 写入器上下文，再 `sw.Close()` 做清理。此时 `sw.Close()` 里的压缩器 `Close` 可能仍会执行，但底层 `dst.Close()` 面对的是已取消的上下文，s3 上传 goroutine 会以被取消结束，对象不会被提交。恢复方向是镜像：`o.storage.Reader(ctx)` 先打开桶读端，再按同一 `compressor` 包一层解压器返回；`restorer` 从返回的读端 `io.Copy` 得到的就是 tar 字节流。若两侧算法不一致，gzip 解压器在第一个字节就报魔数错误；若一侧 gzip 一侧 zstd，报错会更晚、更含混，但最终都会在解包前失败。写入路径上有一个容易忽略的点：压缩器关闭失败时底层 `dst.Close()` 仍会被调用（错误被 `errors.Join` 合并），因此“压缩器报错”并不等于“底层没被关闭”；是否提交由上下文与底层状态共同决定。

## 关键取舍

- **接口只谈流，不谈 tar 与压缩。** `Storage` 与 `blob.Bucket` 都只用 `io.ReadCloser`/`io.WriteCloser` 作为数据单位，tar 打包留在 observer，解包留在 restorer，压缩器只包在字节流外面。换存储实现只换 `blob.Bucket` 的具体类型，备份与恢复代码不变；代价是 `storage` 层不再掌控 tar 的完整性，也无法在坏压缩流时给出目录级错误。
- **构造期失败，运行期不猜。** 未知算法名在 `storage.New` 时返回 `ErrCompressorNameNotFound`，未知存储类型在 `Start` 时返回 `ErrInvalidStorageType`；不会静默回落到默认压缩或默认存储。这让拼写错误立刻暴露，但也意味着错误的默认配置会让 sidecar 启动失败，而不是带病运行。
- **包装失败要关掉已打开的流。** `Reader`/`Writer` 在压缩器构造失败时 `errors.Join(cerr, r.Close())`，把已经打开的桶流关掉。这是为了恢复流程的退避重试不泄漏连接；它的代价是“压缩器错误”与“关闭流错误”会被合并成一个错误返回，调用方可能拿不到最初的错误类型除非用 `errors.Is`/`errors.As` 拆开。
- **默认开 gzip。** `defaultOptions` 把算法默认成 `"gzip"`、后缀默认 `.tar.gz`、级别默认 `-1`。默认即压缩是合理的（索引目录大、压缩通常划算），代价是“关闭压缩”必须显式配置空字符串，且训练或排查时容易误以为默认是直传。
- **两侧必须同配。** 算法、级别、对象名都在同一份 sidecar 配置里，由 sidecar 与 initcontainer 各自的 `blobstorage.New` 读取；没有在对象里记录编码方式的元数据。改动配置后旧的备份只能按新算法解，所以变更算法要么同时保留旧对象、要么接受旧备份无法恢复。
- **s3 与 cloudstorage 的错误语义不同但对上层同形。** s3 用分段 Range 与退避读并识别三类不可重试错误；cloudstorage 用 gocloud 的 `NewReader` 并把 `NotFound` 转成空读器。对“对象不存在”，两边最终都是读到 EOF，但 s3 对传输错误的退避与 cloudstorage 内部的重试策略并不由 `storage` 层统一控制。

## 边界与常见误解

- **“默认不压缩”不成立。** `defaultOptions` 里 `WithCompressAlgorithm("gzip")` 把默认算法设成 gzip，只有显式把 `compressAlgorithm` 配置成空串才不套压缩层。gzip 是唯一不需要额外配置就会启用的算法。
- **“gob 是压缩算法”不成立。** `GOB` 分支构造的是 `compress.NewGob()`，做的事是把每次 `Write` 的字节编码成 record，不减少体积，也不接受级别参数；它与 gzip、lz4、zstd 共用 `Compressor` 接口只是为了统一流式包装。
- **“传错算法名会在写的时候才报错”不成立。** `initCompressor` 在 `storage.New` 时就检查算法并返回 `ErrCompressorNameNotFound`，不会推迟到第一次 `Writer`。
- **“Reader/Writer 可以各自用不同算法”不成立。** `bs` 只有一个 `compressor` 字段，`Reader` 与 `Writer` 共用它；读写两侧的算法由同一份配置决定，不存在按方向分设算法。
- **“对象后缀决定了怎么解压”不成立。** `.tar.gz` 只是默认文件名的一部分；解压方式只取决于 `compressor` 是哪种，后缀改了不影响解码。
- **“压缩级别对所有算法都有效”不成立。** `compressionLevel` 只被 gzip、lz4、zstd 使用，gob 忽略它；lz4 还会把非正数的级别当作“用默认 writer”，并不把 `-1` 原样传给压缩库。
- **“Reader 包装失败时桶流会被自动回收”不成立。** 要显式 `errors.Join(cerr, r.Close())` 才会关掉，这正是源码注释里为了不退避重试中反复泄漏而加的处理；`Writer` 同理。
- **“s3 与 cloudstorage 的 NotFound 行为完全一样”不成立。** s3 的 reader 对 `noSuchKey`/`noSuchBucket` 这类错误直接停止读取让读端得到 EOF；cloudstorage 则显式把 `gcerrors.NotFound` 转成 `io.NopCloser(io.NewEOFReader())`。表现形式都是 EOF，但路径与日志不同。
- **“`blob.Bucket` 规定重试次数”不成立。** `blob.Bucket` 接口里没有重试相关的方法或选项；退避重试由 s3 reader 的 `backoffEnabled` 等实现内部选项决定，cloudstorage 的 GCS 客户端各自处理。

## 源码落点

| 路径与符号 | 关注点 |
| --- | --- |
| `pkg/agent/sidecar/service/storage/storage.go` | `Storage` 接口、`bs` 字段、`New`、`initCompressor` 五个出口、`initBucket` 两个实现、`Start`/`Stop`/`Reader`/`Writer`/`StorageInfo` |
| `pkg/agent/sidecar/service/storage/option.go` | `defaultOptions` 的四个默认值，`WithType`、`WithBucketName`、`WithFilename`、`WithFilenameSuffix`、`WithCompressAlgorithm`、`WithCompressionLevel` 与两套存储选项 |
| `pkg/agent/sidecar/service/storage/info.go` | `StorageInfo` 三个字段 |
| `internal/config/compress.go` | `CompressAlgorithm` 枚举、`GOB`/`GZIP`/`LZ4`/`ZSTD` 值、`AToCompressAlgorithm` 大小写不敏感匹配 |
| `internal/config/blob.go` | `BlobStorageType`、`S3`、`CloudStorage`、`AtoBST` 与 `Blob` 配置结构 |
| `internal/compress/compress.go`、`gzip.go`、`lz4.go`、`zstd.go`、`gob.go` | `Compressor` 四个方法；四个实现的流式 Reader/Writer、关闭顺序与 `errors.Join` |
| `internal/db/storage/blob/blob.go` | `Bucket` 的四个方法 |
| `internal/db/storage/blob/s3/s3.go`、`reader/reader.go`、`writer/writer.go` | S3 桶的装配、分块 Range 读取与退避、上传管道与 `Close` 等待 |
| `internal/db/storage/blob/cloudstorage/cloudstorage.go` | gocloud 桶的 `Open`/`Close`/`NewReader`/`NewWriter`，`NotFound` 转空读器 |
| `pkg/agent/sidecar/usecase/internal/blobstorage/blobstorage.go` | 把 `cfg.AgentSidecar.BlobStorage`、`Filename`、`FilenameSuffix`、`Compress` 装配成 `storage.New` 选项 |

## 参考

- [storage.go：Storage 接口、bs 组合与 initCompressor/initBucket](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/storage/storage.go)
- [storage/option.go：defaultOptions 与各 With 选项](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/storage/option.go)
- [storage/info.go：StorageInfo](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/storage/info.go)
- [internal/config/compress.go：压缩算法枚举与解析](https://github.com/vdaas/vald/blob/master/internal/config/compress.go)
- [internal/config/blob.go：BlobStorageType 与 Blob 配置](https://github.com/vdaas/vald/blob/master/internal/config/blob.go)
- [internal/compress：Compressor 接口与 gob/gzip/lz4/zstd 实现](https://github.com/vdaas/vald/tree/master/internal/compress)
- [internal/db/storage/blob/blob.go：Bucket 接口](https://github.com/vdaas/vald/blob/master/internal/db/storage/blob/blob.go)
- [internal/db/storage/blob/s3：S3 桶、reader 与 writer](https://github.com/vdaas/vald/tree/master/internal/db/storage/blob/s3)
- [internal/db/storage/blob/cloudstorage/cloudstorage.go：gocloud 桶实现](https://github.com/vdaas/vald/blob/master/internal/db/storage/blob/cloudstorage/cloudstorage.go)
- [usecase/internal/blobstorage/blobstorage.go：从配置装配 storage](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/usecase/internal/blobstorage/blobstorage.go)

## 与主核 / AI 的关系

“抽象接口只谈流、实现各自处理传输细节”是存储系统里最常见的一刀：把 tar 与目录语义留在上层，把对象存储与压缩塞在接口下方，换实现时上层零改动。vald 的 `storage` 包还有两个对 AI 工程值得借的点。一是**原则上让错误尽早出现**：未知算法在构造时失败、包装失败要关掉已经打开的流，检查点放在错误能被识别的最早位置。二是**在配置里让读写两侧同源**：算法、对象名、级别都在同一份 sidecar 配置里，没有对象内元数据来指明编码方式，所以任何变更都必须先把两侧当作同一套配置改。对于把向量索引、嵌入缓存或训练检查点存进对象存储的管线，这两点同样适用：读写端的编解码必须同源，流式包装层的错误要原样回传给提交逻辑，否则“已经 Close 成功”这样的假象会把半成品当成可恢复的检查点。
