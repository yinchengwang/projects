---
project: vald
feature: blobstorage-construct-s3-cloudstorage
title: "blobstorage 构造：同一份 sidecar 配置里切出 S3 与 cloudstorage 两条桶实现"
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/sidecar/usecase/internal/blobstorage/blobstorage.go
    symbols: [New]
  - path: pkg/agent/sidecar/service/storage/storage.go
    symbols: [Storage, bs, New, initCompressor, initBucket, Start, Stop, Reader, Writer, StorageInfo]
  - path: pkg/agent/sidecar/service/storage/option.go
    symbols: [Option, defaultOptions, WithErrGroup, WithType, WithBucketName, WithFilename, WithFilenameSuffix, WithS3Opts, WithS3SessionOpts, WithCloudStorageOpts, WithCloudStorageURLOpenerOpts, WithCompressAlgorithm, WithCompressionLevel]
  - path: internal/config/blob.go
    symbols: [BlobStorageType, S3, CloudStorage, AtoBST, Blob, S3Config, CloudStorageConfig, CloudStorageClient]
  - path: internal/db/storage/blob/blob.go
    symbols: [Bucket]
  - path: internal/db/storage/blob/s3/s3.go
    symbols: [New, Open, Close, Reader, Writer]
  - path: internal/db/storage/blob/s3/session/session.go
    symbols: [Session, New, Session]
  - path: internal/db/storage/blob/cloudstorage/cloudstorage.go
    symbols: [New, Open, Close, Reader, Writer]
  - path: internal/db/storage/blob/cloudstorage/urlopener/urlopener.go
    symbols: [URLOpener, New, URLOpener, signingOptions]
---

# blobstorage 构造：S3 与 cloudstorage 两条桶实现

## 先讲个场景

vald agent 的 sidecar 需要把索引备份到对象存储：开发机上常用兼容 S3 的 MinIO，生产上可能是 AWS S3，也可能是 GCS 或通过 gocloud 接入的其他云存储。sidecar 与 initcontainer 两种模式都要读同一份 `AgentSidecar` 配置，都要按 `blob_storage.storage_type` 决定用哪个桶；如果各自写一遍装配代码，新增一个配置项时两处很容易漏掉一个，恢复与备份的存储路径就会悄悄分叉。于是仓库里放了 `blobstorage.New`，在一个地方把 sidecar 配置翻译成 `storage.Storage`：先搭公共的 HTTP 客户端，再把 S3 与 cloudstorage 两套选项各自传进 `storage.New`，真正建桶则延后到 `Start`。本页顺着这条链路看：类型字符串怎么变成枚举、两套 SDK 对象在哪一层才建、为什么有些选项在 `New` 时就被忽略、以及两条路径的关闭与读流语义差异。

最常见的困惑是“明明两个桶只要选一个，为什么配置里两套字段都要有、出错又为什么拖到启动才报”。原因在于构造分两步：`blobstorage.New` 只做选项收集，几乎不触碰网络也不验证存储类型；`Start` 才按类型挑出其中一套并建立会话或 URL opener，另一套原样留着不消费。把这两步分清楚，就能解释为什么只写 S3 配置时 cloudstorage 的必填项为空不会报错、而未知的 `storage_type` 要到 `Start` 才返回 `ErrInvalidStorageType`，也能解释为什么配置错误能在不会真的去连桶的情况下被单测覆盖。

## 一句话职责

`blobstorage.New` 接收 sidecar 配置、进程错误组与可选的客户端选项，先用 `AgentSidecar.Client` 的一组网络参数建 `*http.Client`，再调用 `storage.New` 把所有存储类型、桶名、文件名、S3 会话与桶选项、cloudstorage 的 URL/写入头/凭证选项、压缩算法与级别装配进 `bs` 结构体；`Start(ctx)` 时才按类型实例化 S3 或 cloudstorage 的桶并打开它。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f65-blobstorage-fork" data-kind="flow-chart" data-title="blobstorage.New 只装选项，Start 才按 AtoBST 选 S3 或 cloudstorage，非法类型返回 ErrInvalidStorageType"></figure>

两边共享的上半段在 `blobstorage.New`。先 `cfg.AgentSidecar.Client.Net.Opts()` 取网络选项、`net.NewDialer` 建拨号器，再把拨号器与 `Transport.RoundTripper` 里的一组参数（TLS 握手上限、最大空闲连接、每主机连接、负载超时、响应头上限、读写缓冲区、强制 HTTP/2 等）传给 `client.New`。`clientOpts` 作为追加参数排在公共选项之后，sidecar 模式会传入 `cfg.AgentSidecar.Client.Transport.Backoff.Opts()`，initcontainer 不传。任何一步失败都直接返回错误。

随后 `blobstorage.New` 把配置拆成几组选项交给 `storage.New`：`WithErrGroup`、`WithType`、`WithBucketName`、`WithFilename`、`WithFilenameSuffix`；S3 相关的是 `WithS3SessionOpts` 与 `WithS3Opts`；cloudstorage 相关的是 `WithCloudStorageURLOpenerOpts` 与 `WithCloudStorageOpts`；另有 `WithCompressAlgorithm` 与 `WithCompressionLevel`。`storage.New` 把 `defaultOptions` 与传入选项合并，依次套到 `bs` 上，再 `initCompressor`，然后返回 `Storage` 接口；此时桶还没建。

桶的实例化发生在 `Start`：`initBucket(ctx)` 把 `storageType` 字符串交给 `config.AtoBST`，`config.S3` 分支做 session → S3 桶，`config.CloudStorage` 分支做 urlopener → cloudstorage 桶，其他值返回 `ErrInvalidStorageType`；建好后调 `bucket.Open(ctx)`，失败则返回错误。

## 数据结构长什么样

`storage.bs` 是整个构造过程的载体，字段可以分成四组。身份与键：`storageType string`、`bucketName string`、`filename string`、`suffix string`，它们只用于 `initBucket` 和 `StorageInfo`；其中文件名在后两者里被拼成 `b.filename + b.suffix`，`StorageInfo` 返回的 `Type` 来自 `config.AtoBST(b.storageType).String()`。压缩：`compressor compress.Compressor`、`compressAlgorithm string`、`compressionLevel int`。桶与错误组：`eg errgroup.Group`、`bucket blob.Bucket`。两套仍未展开的选项切片：`s3Opts []s3.Option`、`s3SessionOpts []session.Option`、`cloudStorageOpts []cloudstorage.Option`、`cloudStorageURLOpenerOpts []urlopener.Option`。字段零值没有默认的压缩器、没有桶，S3 与 cloudstorage 的选项切片在构造时全部填上、但只有选中的那套会被消费。

`defaultOptions` 只有四条：`WithErrGroup(errgroup.Get())`、`WithCompressAlgorithm("gzip")`、`WithCompressionLevel(-1)`、`WithFilenameSuffix(".tar.gz")`。前三条与四条意味着调用方只要补上类型、桶名、文件名三项就能构造出一个可用的 gzip 备份存储。注意类型与桶名没有默认值，忘了传 `WithType` 会在 `Start` 时走到 `ErrInvalidStorageType`，而不是在 `New` 时失败。

配置侧的结构是 `internal/config/blob.go` 的 `Blob`，含 `S3 *S3Config`、`CloudStorage *CloudStorageConfig`、`StorageType string`、`Bucket string` 与 `Bind()` 方法。`Bind` 把环境变量占位符（`GetActualValue`）替换成真实值，并对为 nil 的子配置就地 `new`，因此 `cfg.AgentSidecar.BlobStorage.S3` 与 `.CloudStorage.Client` 在 `blobstorage.New` 里可以不加判空直接取字段。`BlobStorageType` 是 `uint8` 枚举，`S3 = 1 + iota`、`CloudStorage` 紧随其后；`String()` 返回 `s3` 与 `cloud_storage`，`AtoBST` 忽略大小写匹配这两个字符串，其余值（包括空串与 `unknown`）都落到 0。

`blob.Bucket` 接口只有五个方法：`Open`、`Close`、`Reader(ctx, key)`、`Writer(ctx, key)`，`storage.bs` 通过它统一对待两种桶。S3 侧的具体实现是 `internal/db/storage/blob/s3` 的 `client`，持有错误组 `eg`、读器 `reader`、写器 `writer`、S3 服务 `service`、桶名与 `maxPartSize`、`maxChunkSize`、`readerBackoffEnabled` 及 `readerBackoffOpts`；cloudstorage 侧是 `internal/db/storage/blob/cloudstorage` 的 `client`，持有 `url`、`urlOpener`、延迟打开的 `bucket` 与读写选项。S3 会话 `sess` 持有 endpoint、region、accessKey、secretAccessKey、token、maxRetries 与一组布尔开关；`urlOpener` 只持有 `client *http.Client` 与 `credentialsFilePath`、`credentialsJSON` 两个凭证字段。

把上面这些结构按“在哪里被谁消费”再排一遍会更清楚。`bs` 上的四个选项切片与两类 SDK 的内部字段之间的连接点只有 `initBucket`：S3 分支读 `s3SessionOpts` 与 `s3Opts`，cloudstorage 分支读 `cloudStorageURLOpenerOpts` 与 `cloudStorageOpts`，另两片不碰。`blobstorage.New` 建出的 `*http.Client` 以 `session.WithHTTPClient` 与 `urlopener.WithHTTPClient` 两种形式各抄进一份选项，所以它在 `bs` 里出现两次、在两边各自的选项里被保存。`bs.compressor` 是唯一一个在 `storage.New` 阶段就实例化的外部组件，其余“可运行对象”（`*s3sdk.S3`、`s3.client`、`*gcsblob.URLOpener`、`cloudstorage.client`、底层的 `*blob.Bucket`）全部在 `Start` 之后才出现。`StorageInfo` 是不携状态的一次性快照结构，只由 `b.storageType`、`b.bucketName`、`b.filename + b.suffix` 拼出，和桶是否已建无关。另一个值得对照的是 `defaultOptions` 与配置的关系：`defaultOptions` 先于传入选项被套上，所以后来传入的同名选项会覆盖它；`blobstorage.New` 始终会传 `WithCompressAlgorithm`、`WithCompressionLevel`、`WithErrGroup`、`WithType`、`WithBucketName`、`WithFilename`、`WithFilenameSuffix`，其中算法与级别取配置值，配置为空时把字符串置空，等于把默认 gzip 关掉。还有容易忽略的类型细节是 `blob.Bucket` 是接口，`b.bucket` 字段在 `Start` 前是 nil 接口、`Stop` 也据此判断是否关闭；`storage.Storage` 同样是接口，`blobstorage.New` 返回的就是装着 `*bs` 的接口值，调用方拿不到 `bs` 里的任何字段，只能通过 `Start/Stop/Reader/Writer/StorageInfo` 观察它。

## 怎么实现的

### 公共客户端：先于类型分支

`blobstorage.New` 无论哪种存储类型都先建一个 `*http.Client`。网络层用 `client.New`，选项包括自定义 dialer、`WithTLSHandshakeTimeout`、`WithMaxIdleConns`、`WithMaxIdleConnsPerHost`、`WithMaxConnsPerHost`、`WithIdleConnTimeout`、`WithResponseHeaderTimeout`、`WithExpectContinueTimeout`、`WithMaxResponseHeaderBytes`、`WithWriteBufferSize`、`WithReadBufferSize`、`WithForceAttemptHTTP2`。这个客户端被同时放进两组选项：`session.WithHTTPClient(client)` 放进 S3 会话选项，`urlopener.WithHTTPClient(client)` 放进 cloudstorage 的 urlopener 选项。所以两条路径共享同一套连接池与 TLS 设置，不会出现一边走默认传输、一边走自定义传输的情况。initcontainer 模式通过不追加 `clientOpts` 得到不带 backoff 的客户端，但公共选项完全相同。

### 选项盒：所有配置一次传完

`blobstorage.New` 调用 `storage.New` 时是一口气把全部选项递进去的：S3 会话选项里是 endpoint、region、accessKey、secretAccessKey、token、maxRetries、forcePathStyle、useAccelerate、useARNRegion、useDualStack、enableSSL、enableParamValidation、enable100Continue、enableContentMD5Validation、enableEndpointDiscovery、enableEndpointHostPrefix 与 HTTP 客户端；S3 桶选项里是 `s3.WithMaxPartSize`、`s3.WithMaxChunkSize`、`s3.WithReaderBackoff(cfg.AgentSidecar.RestoreBackoffEnabled)` 与 `s3.WithReaderBackoffOpts(...)`；cloudstorage 的 urlopener 选项里是凭证文件路径、凭证 JSON 与 HTTP 客户端；cloudstorage 桶选项里是 `cloudstorage.WithURL`、`WithWriteBufferSize` 与五个写入头（`WriteCacheControl`、`WriteContentDisposition`、`WriteContentEncoding`、`WriteContentLanguage`、`WriteContentType`）。这些 option 函数只把值写进 `bs` 的对应切片，不做类型判断。因此配置里只写 S3 段、cloudstorage 段留空时，`storage.New` 不会因为 cloudstorage 选项里是空 URL 而报错 —— 只有真正走到 cloudstorage 分支时那些值才会被检查。

### storage.New：套选项、建压缩器、不建桶

`storage.New` 里先是 `for _, opt := range append(defaultOptions, opts...)` 逐个调用，选项返回错误就用 `ErrOptionFailed` 包住返回值并加上反射出的选项标识。接下来 `initCompressor`：`compressAlgorithm` 为空直接返回，否则 `config.AToCompressAlgorithm` 匹配 `GOB`、`GZIP`、`LZ4`、`ZSTD` 之一，分别 `compress.NewGob()`、`compress.NewGzip(WithGzipCompressionLevel(level))`、`compress.NewLZ4(WithLZ4CompressionLevel(level))`、`compress.NewZstd(WithZstdCompressionLevel(level))`，其他名字返回 `ErrCompressorNameNotFound`。这里没有桶的事，所以构造是廉价的、不触网；坏配置（未知压缩算法）在 `New` 时就暴露，而未知存储类型要到 `Start` 才暴露。

### initBucket：S3 分支

`config.S3` 分支先把 `b.s3SessionOpts...` 交给 `session.New`，得到一个 `Session` 接口，再调它的 `Session()` 拿 `*s3sdk.S3`。会话建立可能失败（例如静态凭证无法检索、配置加载失败），错误原样返回，`Start` 随之失败。拿到 SDK 客户端后调用 `s3.New`，选项顺序是 `b.s3Opts` 在前，追加以 `s3.WithErrGroup(b.eg)`、`s3.WithSession(s)`、`s3.WithBucket(b.bucketName)`。`s3.New` 内部再套自己的 `defaultOptions`，检查 `session` 非 nil，然后创建内部的 writer 与 reader：writer 拿到错误组、service、bucket 与 `maxPartSize`；reader 拿到错误组、service、bucket、reader backoff 开关与 backoff 选项，并且只有当 `maxChunkSize > 0` 时才追加 `reader.WithMaxChunkSize`，源码注释说明传 0 会覆盖 reader 的默认值并破坏分段读取。S3 桶的 `Open` 与 `Close` 都是空操作、恒返回 nil。

### initBucket：cloudstorage 分支

`config.CloudStorage` 分支先 `urlopener.New(b.cloudStorageURLOpenerOpts...)`，这个构造函数会检查 `client` 非 nil，为 nil 时返回 `NewErrInvalidOption("client", ...)`；再由 `URLOpener(ctx)` 真正建出 `*gcsblob.URLOpener`。后者在 `URLOpener(ctx)` 里按优先级拿凭证：先看 `credentialsFilePath`，非空则读文件并 `google.CredentialsFromJSON(ctx, data, storage.ScopeReadWrite)`；否则看 `credentialsJSON`，非空则 `conv.Atob` 之后同样处理；两者都空则 `google.FindDefaultCredentials(ctx, scope)`（依赖应用默认凭证，例如元数据服务器或工作负载身份）。随后 `signingOptions(creds.JSON, scope)` 从 JSON 中识别 `type == "service_account"` 的密钥并填入 SignedURL 所需的 `GoogleAccessID` 等字段，没有 JSON、或类型不是 service account（authorized_user）时返回空的选项。最后用传入的 HTTP 客户端 Transport 与 `gcp.CredentialsTokenSource(creds)` 建出 `gcp.NewHTTPClient`，连同签名选项一起装进 `&gcsblob.URLOpener{Client, Options}`。拿到 opener 后 `cloudstorage.New` 把 `b.cloudStorageOpts` 放在前面、追加 `cloudstorage.WithURLOpener(uo)`；它只是保存 `url` 与 `urlOpener`，真正的 `OpenBucketURL(ctx, c.url)` 发生在桶的 `Open(ctx)` 里。

### Start、Stop：延迟打开与关闭差异

`storage.bs.Start(ctx)` 先 `initBucket(ctx)`，再 `b.bucket.Open(ctx)`，最后返回一个容量为 1、从未写入的错误通道 `ech`。这个通道在返回值里被调用方持有，但 `bs` 内没有任何 goroutine 向它发送；`S3` 与 `cloudstorage` 两个具体桶都不用这个通道。`Stop` 在 `bucket != nil` 时调 `bucket.Close()`，否则返回 nil；S3 桶的 `Close` 恒为 nil，cloudstorage 桶在 `bucket == nil`（没成功 `Open` 过）时返回 `ErrBucketNotOpened`，否则关闭 gocloud 的 `*blob.Bucket`。

### Reader/Writer：统一键名，差异留在桶里

`Reader(ctx)` 调 `b.bucket.Reader(ctx, b.filename+b.suffix)`，若配置了压缩器则用 `compressor.Reader` 包一层，包装失败时 `errors.Join(cerr, r.Close())` 把底层读器关掉再把错误带回（注释解释：不关会泄漏，恢复重试会反复泄漏）。`Writer` 对称。键名固定是 `filename+suffix`，默认 `suffix` 为 `.tar.gz`，即对象名由配置里的文件名与包格式后缀一块拼成，两侧使用同一套 `Reader/Writer` 所以取回时不需要额外元数据。差异在桶实现里：S3 的 `Reader` 调内部 reader 的 `Open`，每次独立，错误直接返回；cloudstorage 的 `Reader` 调 gocloud `NewReader`，遇到 `gcerrors.NotFound` 时记 warn 并返回 `io.NopCloser(io.NewEOFReader())` —— 一个读到 EOF 的空读器而不是错误，这正是首次部署没有备份也能让 restorer 顺利结束的原因；其他错误返回 nil 与 error。两个桶在 `bucket == nil` 时都返回 `ErrBucketNotOpened`。

### 会话细节：v1 选项到 SDK v2 的映射

S3 会话结构体保留了一批 v1 时代的开关，`Session()` 把它们翻译成 v2 选项。`sess.New` 套选项时若某项返回错误只记 warn 并继续，不把错误返回；真正的取会话才返回错误。`Session()` 组装 `config.LoadOptions`：region 非空加 `WithRegion`；accessKey 与 secretAccessKey 同时非空时建 `credentials.NewStaticCredentialsProvider(accessKey, secretAccessKey, token)` 并 `Retrieve` 一次校验，再加 `WithCredentialsProvider`；`maxRetries >= 0` 时加 `config.WithRetryMaxAttempts(s.maxRetries+1)`（v2 的 RetryMaxAttempts 算总次数，v1 的 maxRetries 只算重试）；client 非 nil 加 `WithHTTPClient`。随后用一组函数选项改 `awss3.Options`：endpoint 非空时若无 scheme 就按 `enableSSL` 拼 `https://` 或 `http://` 作为 `BaseEndpoint`，并关闭 Accelerate 与 dual-stack（SDK v2 的端点解析器不允许自定义 BaseEndpoint 与二者同用）；endpoint 为空时才按开关设置 `UseAccelerate` 与 `UseDualStackEndpoint`。`forcePathStyle`、`useARNRegion`、`DisableHTTPS`、关闭 100-continue 的 `ContinueHeaderThresholdBytes = -1`、校验计算改为仅必需时（当 `enableContentMD5Validation` 为假或 endpoint 非空时）也都在这里。`enableParamValidation`、`enableEndpointDiscovery`、`enableEndpointHostPrefix` 在 v2 中没有等价选项，源码注释说它们仅为选项兼容而保留在结构体上，设置了也不生效。

### 为什么 S3 的 open/close 是空操作

S3 的 `client.Open` 与 `client.Close` 都是注释写明“does nothing, always returns nil”的空实现，而 cloudstorage 的对应方法要管理 gocloud 桶的打开与关闭。原因在两者 SDK 形态不同：AWS SDK v2 的 `*s3.S3` 收到请求时按需建立连接，没有需要预先打开或显式释放的桶句柄，`s3.New` 在构造时已经把内部读写器建好；gocloud 的 `*blob.Bucket` 要先由 `URLOpener.OpenBucketURL(ctx, url)` 解析 URL 并建立底层驱动，`Close` 负责释放它。于是 `storage.Start` 里“先 Open 再返回错误通道”的协议对 S3 几乎是空跑，真正可能失败的只有前一步的 `session.New(...).Session()` 与 `s3.New(...)`；对 cloudstorage 来说，URL 解析、凭证加载与桶打开失败都会在 `Start` 时返回错误。调用方不必关心这一差异：只要 `Start` 返回 nil，两种存储都可以直接 `Reader/Writer`。

### 压缩器与存储层的分工

`storage.New` 里的 `initCompressor` 只决定压缩器对象，不碰桶。默认算法来自 `defaultOptions` 的 `gzip`、级别 `-1`，而 `blobstorage.New` 会用配置里 `Compress.CompressAlgorithm` 与 `CompressionLevel` 覆盖它们 —— 注意覆盖只发生在值非默认时，若配置里算法为空串，`WithCompressAlgorithm("")` 把它置空，`initCompressor` 看到空串直接返回、不建压缩器，于是读写都是裸流。桶名与类型在 `blobstorage.New` 里没有默认值可依赖，`WithType` 与 `WithBucketName` 把配置值直接写进 `bs`。`StorageInfo()` 每次调用新建一个 `StorageInfo`，`Type` 经过 `AtoBST(...).String()` 归一化，所以配置写 `S3` 大写时信息里显示 `s3`，未知类型显示 `unknown`，而 `Filename` 是拼好后缀的完整对象名。

### 配置里两套凭证为什么可以并存

`Blob` 的 `Bind()` 会同时处理 `S3` 与 `CloudStorage` 两段，`S3Config.Bind` 只替换 `Endpoint/Region/AccessKey/SecretAccessKey/Token/MaxPartSize/MaxChunkSize` 中的占位符，其余布尔与整数字段不动；`CloudStorageConfig.Bind` 替换 `URL`、写入头与 `Client` 里的凭证字段，且若 `Client` 为 nil 就新建一个。这意味着 sidecar 启动时无论选哪一类存储，两段配置都要能通过绑定（例如环境变量不存在时保持原字符串）；而 `blobstorage.New` 会把两套选项都传进 `storage.New`，只是 `Start` 时按类型只消费一套。把 S3 的 access key / secret 写在环境变量里、把 GCS 的 service account JSON 留在配置里，互不干扰；反之，若配置里同时填了两套凭证，选中的那套生效，另一套被静默忽略。

### 测试视角：哪些行为有断言

`blobstorage_test.go` 与 `storage` 包里的测试覆盖了构造结果：默认选项下压缩器为 gzip、文件名后缀 `.tar.gz`；关闭压缩后为裸流；`Start` 时未知类型返回 `ErrInvalidStorageType`；`Reader/Writer` 的键名拼接；cloudstorage 不存在对象时返回空读器；S3 分支缺少 session 时 `s3.New` 返回 option 无效。读这些测试时可以注意到，它们大多绕过真实云服务：要么用假的 `blob.Bucket` 替换，要么只检查 `bs` 上落下的字段，因为真正触网的动作被推迟到了 `Start` 与 `Reader/Writer`，构造阶段是纯内存的。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f65-blobstorage-layers" data-kind="arch-layers" data-title="blobstorage 的分层：usecase 配置 → storage.Storage 抽象 → blob.Bucket 接口 → S3 或 gocloud 桶 → SDK"></figure>

<figure class="wiki-viz" data-viz="vald-f65-blobstorage-matrix" data-kind="matrix-grid" data-title="两种存储类型与配置项对照：S3 用 session 与 s3.Option，cloudstorage 用 URL 与 urlopener.Option，公共项两边都用"></figure>

从一次 `blobstorage.New(cfg, eg, clientOpts...)` 到拿到可用的 `Storage`，数据的变化分两段。第一段是纯内存的装配：`cfg.AgentSidecar.Client` 的网络参数变成 `netOpts`、再变成 `dialer`、再与传输参数一起变成 `*http.Client`；`cfg.AgentSidecar.BlobStorage` 与 `Filename/FilenameSuffix/Compress` 里的字符串与数值被装进一组 `Option`，交给 `storage.New` 后落到 `bs` 结构体的对应字段与四个选项切片上；最后 `initCompressor` 可能建出一个压缩器对象。这一段结束时 `bs.bucket` 仍是 nil，选中类型是哪一种也还没被解释。

第二段从 `Start(ctx)` 开始：`initBucket(ctx)` 用 `config.AtoBST(b.storageType)` 把字符串归到 `S3`、`CloudStorage` 或 0；若是 S3，`session.New(...).Session()` 产出 `*s3sdk.S3`，`s3.New` 用它与 `bucketName`、错误组、S3 桶选项和默认选项建出 `s3.client` 并返回为 `blob.Bucket`；若是 CloudStorage，`urlopener.New(...)` 产出 `URLOpener`，`URLOpener(ctx)` 按凭证来源产出 `*gcsblob.URLOpener`，`cloudstorage.New` 收下 URL、写入头与 opener 包成一个尚未打开的桶包装。接着 `bucket.Open(ctx)`：S3 什么也不做，cloudstorage 调 `OpenBucketURL` 真正建桶；成功后 `Start` 返回错误通道。之后每次 `Reader/Writer` 都以 `filename+suffix` 为键向桶要流，并在有压缩器时套一层读端或写端；`Stop` 时只对非 nil 的桶调 `Close`，cloudstorage 关闭底层桶、S3 直接返回 nil。

值得单独说明的数据变化是“失败时哪些东西留下”。`blobstorage.New` 里建客户端或任何选项函数返回错误时，已经建出的客户端被丢弃，没有任何外部资源需要释放；`Start` 里 `session.Session()` 出错时桶仍为 nil，`Stop` 不会去关一个不存在的桶（返回 nil）；cloudstorage 的 `URLOpener` 出错同理。只有 `Open` 成功之后 `s3.client` 或 `cloudstorage.client` 的 `bucket` 字段才非 nil，`Reader/Writer` 在此之前返回 `ErrBucketNotOpened`。所以判断“存储是否可用”的信号是 `Start` 是否返回错误，而不是 `New`。

拿 S3 的一条实际路径把字段级变化列出来：`storage.New` 把 `storageType` 设为 `"s3"`（或配置里原样的大小写）、`bucketName` 设为桶名、`filename` 设为文件名、`suffix` 设为后缀、`compressAlgorithm` 设为配置算法或空串覆盖默认、`compressLevel` 设为级别；`initCompressor` 按算法建出 `b.compressor`，空串则是 nil。`Start` 时 `AtoBST("s3")` 得到 `config.S3`；`session.New(b.s3SessionOpts...).Session()` 返回 `*s3sdk.S3` 赋给一个临时变量 `s`；`s3.New(append(b.s3Opts, s3.WithErrGroup(b.eg), s3.WithSession(s), s3.WithBucket(b.bucketName))...)` 返回的 `blob.Bucket` 赋给 `b.bucket`；`b.bucket.Open(ctx)` 返回 nil。之后 `Reader(ctx)` 调 `b.bucket.Reader(ctx, filename+suffix)`，有压缩器则再用 `compressor.Reader` 包一层，返回的 `io.ReadCloser` 就先解压再交给 tar 读器；`Stop` 时 `b.bucket.Close()` 返回 nil。这一路里没有任何字段被写回配置，全部状态都在 `bs`、SDK 客户端与桶对象之间流动。

## 关键取舍

- **构造分两段，选项只存不判。** `New` 只建 `bs` 与压缩器，几乎不可能失败（除客户端与选项函数错误）；类型判定、会话建立与 URL 解析都推迟到 `Start`。好处是构造廉价、可单测且无网络副作用；代价是配置错误的暴露时间更晚，且 `StorageInfo()` 在 `Start` 失败后也可能显示 `unknown`。
- **把两套选项都装进同一个 `bs`。** S3 与 cloudstorage 的选项切片同时存在，`initBucket` 按类型只消费一套。这样上层调用方只需传一次全部配置，不必先判断类型；代价是 `bs` 携带着另一套永远不会被用的选项，读代码时要记住它们只在对应分支生效。
- **让两条路径共享一个 `*http.Client`。** 公共网络配置只写一遍，sidecar 追加的 backoff 选项对两类桶同时生效（S3 走 session 的 HTTP 客户端，cloudstorage 走 urlopener 的 HTTP 客户端）；initcontainer 不传追加项，于是两侧在连接策略上只有这一处差别。
- **不存在的对象返回空读器而不是错误。** 只在 cloudstorage 侧如此：`Reader` 把 `gcerrors.NotFound` 翻译成 EOF 读器，换取首次部署时恢复流程不必特殊判空；S3 侧不提供这一翻译，恢复侧要自己承受 S3 返回的 NoSuchKey 错误。

## 边界与常见误解

- **“cloudstorage 的 `New` 和 S3 一样在构造时就建好了桶”不成立。** `cloudstorage.New` 只保存 `url` 与 `urlOpener`，真正的 `OpenBucketURL(ctx, url)` 在 `Start` 调 `bucket.Open(ctx)` 时才发生；`url == nil` 或 `urlOpener == nil` 的错误也因此迟至 `Open` 才返回。
- **“`blobstorage.New` 会根据 `storage_type` 报未知类型错误”不成立。** 类型分流在 `storage.bs.initBucket` 里，由 `storage.Start` 触发；`New` 只把类型字符串存进 `bs.storageType`。
- **“S3 的 `Open`/`Close` 会做连接校验或释放资源”不成立。** `s3.client` 的 `Open` 与 `Close` 都是注释写明什么都不做、恒返回 nil 的空实现；真正可能失败的是 `session.Session()` 与 `s3.New`。
- **“cloudstorage 的 `Close` 永远无害”不成立。** 未成功打开时 `Close` 返回 `ErrBucketNotOpened`；又因为 `storage.bs.Stop` 只在 `bucket != nil` 时调用，只有桶对象已建但 `Open` 失败的场景才会暴露这一点。
- **“s3 会话的 `enableParamValidation` 等开关会生效”不成立。** 源码注释说明 `enableParamValidation`、`enableEndpointDiscovery`、`enableEndpointHostPrefix` 在 AWS SDK v2 中没有对应项，只为兼容保留在结构体上。
- **“配置了 endpoint 时 Accelerate 与 dual-stack 仍然有效”不成立。** 自定义 `BaseEndpoint` 时 SDK v2 的端点解析器拒绝二者并用，`Session()` 在这条路径上显式把它们关掉，只在 endpoint 为空时按 `useAccelerate` 与 `useDualStack` 设置。
- **“S3 读不到对象会像 cloudstorage 一样返回空读器”不成立。** `gcerrors.NotFound` 的翻译只在 cloudstorage 客户端的 `Reader` 里；S3 的读器把 reader 打开时的错误原样返回。
- **“cloudstorage 的写入头只在写时才有意义所以构造时不校验”** —— 五个写入头与 `WriteBufferSize` 只是选项，是否合法要由底层 gocloud 驱动在使用时判断。

## 源码落点

| 路径与符号 | 关注点 |
| --- | --- |
| `pkg/agent/sidecar/usecase/internal/blobstorage/blobstorage.go` | `New`：公共 HTTP 客户端、一次性组装全部选项 |
| `pkg/agent/sidecar/service/storage/storage.go` | `bs` 字段、`New`、`initCompressor`、`initBucket`、`Start`、`Stop`、`Reader`、`Writer`、`StorageInfo` |
| `pkg/agent/sidecar/service/storage/option.go` | `defaultOptions` 与各 `With*` 选项 |
| `internal/config/blob.go` | `BlobStorageType`、`AtoBST`、`Blob`/`S3Config`/`CloudStorageConfig` 与 `Bind` |
| `internal/db/storage/blob/blob.go` | `Bucket` 接口 |
| `internal/db/storage/blob/s3/s3.go`、`session/session.go` | S3 桶客户端与 SDK v2 会话映射 |
| `internal/db/storage/blob/cloudstorage/cloudstorage.go`、`urlopener/urlopener.go` | gocloud 桶包装与 GCS 凭证/签名选项 |

## 参考

- [blobstorage.go](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/usecase/internal/blobstorage/blobstorage.go)
- [storage.go](https://github.com/vdaas/vald/blob/master/pkg/agent/sidecar/service/storage/storage.go)
- [internal/config/blob.go](https://github.com/vdaas/vald/blob/master/internal/config/blob.go)
- [internal/db/storage/blob/s3/s3.go](https://github.com/vdaas/vald/blob/master/internal/db/storage/blob/s3/s3.go)
- [internal/db/storage/blob/cloudstorage/urlopener/urlopener.go](https://github.com/vdaas/vald/blob/master/internal/db/storage/blob/cloudstorage/urlopener/urlopener.go)

## 与主核 / AI 的关系

把多种对象存储接到同一份备份配置上，vald 给出的模式是“opt-in 选项盒 + 延迟工厂”：上层只描述配置，底层工厂在启动时按类型选实现，共享的 HTTP 客户端策略同时注入两条路径。对 AI 训练检查点、向量索引快照这类需要同时兼容自建存储与多家云厂商的系统，这套分层让新增一种存储只需在 `initBucket` 加一个分支、在 `blobstorage.New` 加一组选项，而不必改动备份/恢复业务；代价则是配置校验被分散到构造与启动两个时刻，读 gate 语义时要记得分别看。
