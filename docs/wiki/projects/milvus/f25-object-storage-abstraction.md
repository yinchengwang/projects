---
project: milvus
feature: object-storage-abstraction
title: 对象存储抽象：本地与云存储统一接口
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/types.go
    symbols: [ChunkManager, FileReader, ChunkObjectInfo, ListAllChunkWithPrefix]
  - path: internal/storage/factory.go
    symbols: [ChunkManagerFactory, PersistentStorageRootPath, NewChunkManagerFactoryWithParam, newChunkManager, NewPersistentStorageChunkManager]
  - path: internal/storage/local_chunk_manager.go
    symbols: [LocalChunkManager, NewLocalChunkManager, Write, MultiWrite, Read, Exist, WalkWithPrefix]
  - path: internal/storage/remote_chunk_manager.go
    symbols: [RemoteChunkManager, NewRemoteChunkManager, Write, MultiWrite, Read, Size, mapObjectStorageError]
  - path: pkg/util/merr/errors.go
    symbols: [ErrIoKeyNotFound, ErrIoFailed, ErrIoTooManyRequests, ErrIoUnexpectEOF]
  - path: pkg/util/merr/utils.go
    symbols: [IsRetryableErr]
---

# 对象存储抽象：本地与云存储统一接口

## 先讲个场景

同一段 binlog，在一次测试里落在开发机的本地目录，在生产里落在 MinIO 或 S3 桶，在另一些部署里落在 Azure Blob 或 GCS。调用它的写入器、读取器、压缩器不应该关心这件事——它们只持有某个路径字符串和一个"能读能写"的对象。Milvus 把这一层差异收进 `ChunkManager` 接口：上层拿统一的方法集操作字节，工厂按配置决定背后是本地文件系统还是某个云对象存储 SDK。

真正的难点不在"定义一组读写方法"，而在三件事：路径语义要统一（本地是完整文件路径，远端是桶相对对象键，都不能再自己拼前缀）、错误语义要统一（不同 SDK 的"不存在""限流""权限拒绝"要翻译成同一套 Milvus 错误码）、重试语义要统一（哪些失败可以重试、哪些是永久 corruption）。这一页按这三条线走，讲清楚一个写入请求如何穿过抽象层落到本地盘或云端，以及两种后端的失败表现为什么不能混用错误码。

清单里"先建文件再顺序写、最后确认大小"的描述需要修正：本地 `Write` 是**一次原子发布**（`WriteFileAtomic`），云 `Write` 是一次 PUT；大小确认（`Size`）是独立的读侧操作，不在写往返里。写这页按真实调用链走，不照抄那个理想化描述。

## 一句话职责

用一个 `ChunkManager` 接口统一本地与云对象存储的读写列举，由工厂按 `StorageType` 选后端，由错误映射层把各家 SDK 的失败翻译成带可重试标记的 Milvus 错误。

## 机制是什么

### 接口把路径语义钉死

`ChunkManager` 定义了一组方法：`RootPath`、`Path`、`Size`、`Write`、`MultiWrite`、`Exist`、`Read`、`Reader`、`MultiRead`、`WalkWithPrefix`、`Mmap`、`ReadAt`、`Remove`、`MultiRemove`、`RemoveWithPrefix`、`Copy`。接口的注释特别强调：传进来的路径已经是后端命名空间里的**完整键**，实现绝不再自己拼 `RootPath`。远端键是桶相对对象键（例如 `files/insert_log/...`），本地键是完整文件系统路径；V3 manifest 与 loon 文件系统用同一套键，所以一个路径不需要在 manifest、ChunkManager 与磁盘之间转换。这条约定是"换存储不动上层"的前提——若每个实现自行拼前缀，换后端时上层路径就得改。

`FileReader` 接口在 `io.Reader`、`io.Closer`、`io.ReaderAt`、`io.Seeker` 之上加了 `Size()`，让大文件读侧能按偏移分段读取而不必整块载入。`ChunkObjectInfo` 携带 `FilePath` 与 `ModifyTime`，供 `WalkWithPrefix` 列举时用；`ListAllChunkWithPrefix` 把这个回调封装成切片，供 GC 等批量场景使用。

### 工厂按配置选后端

`ChunkManagerFactory` 持有 `persistentStorage` 字符串与 `objectstorage.Config`。`PersistentStorageRootPath` 是关键的分派函数：若 `StorageType == "local"`，根路径取 `LocalStorageCfg.Path`；否则取 `MinioCfg.RootPath`。`newChunkManager` 按 engine 字符串分派：`local` 建 `LocalChunkManager`，`remote` / `minio` / `opendal` 建 `RemoteChunkManager`，其他值报"no chunk manager implemented with engine"。`NewChunkManagerFactoryWithParam` 把配置参数（地址、AK/SK、SSL、bucket、IAM、cloud provider、region、超时等）一次性塞进 `objectstorage.Config`，`NewPersistentStorageChunkManager` 是上层唯一需要的入口。

### 本地后端：原子发布与临时文件隐藏

`LocalChunkManager.Write` 先检查目录是否存在，不存在就 `MkdirAll`，然后调 `localstorage.WriteFileAtomic` 原子发布——这模拟了对象存储的 PUT 语义：要么整份可见，要么不可见。`WalkWithPrefix` 显式跳过 `localstorage.IsTemp` 的临时文件，理由写得很直白："unpublished writes are hidden, including one renamed away between reading its directory and stating it"——让列举行为和对象存储一致，不会把正在写入的半成品列出来。缺失的扫描根目录当空列表处理，让重复 GC 不报错。

### 远端后端：一次 PUT 与带重试的读

`RemoteChunkManager.Write` 调 `putObject` 上传整个 `bytes.Reader`，成功后记一条 `PersistentDataKvSize` 指标。`MultiWrite` 只是循环调 `Write` 并用 `merr.Combine` 合并错误——注意它不是批量 API，而是一组顺序 PUT。`Read` 才带重试：`retry.Do` 包住 `getObject` + `read`，`retry.Attempts(readRetryAttempts)` 控制次数，`retry.RetryErr(merr.IsRetryableErr)` 只重试被标记为可重试的错误。`Size`、`Exist` 用 `retry.Handle` 做类似的封装，`Exist` 把 `ErrIoKeyNotFound` 翻译成"不存在，false"。

<figure class="wiki-viz" data-viz="milvus-storage-abstraction-layers" data-kind="arch-layers" data-title="ChunkManager 接口层与本地、云后端实现的分层"></figure>

### 错误映射：把各家 SDK 翻译成同一套码

`mapObjectStorageError` 是错误统一的核心。它先放行已是 Milvus 错误的输入（避免双重包装）、再放行取消/超时，然后按 SDK 错误类型分派：Azure 的 `*azcore.ResponseError`、MinIO 的 `minio.ErrorResponse`、GCP 的 `*googleapi.Error` 各自把错误码映射到 `ErrIoKeyNotFound`、`ErrIoTooManyRequests`、`ErrIoPermissionDenied`、`ErrIoBucketNotFound`、`ErrIoInvalidCredentials`、`ErrIoInvalidArgument`、`ErrIoInvalidRange`、`ErrIoEntityTooLarge` 或兜底的 `ErrIoFailed`。还额外识别 GCS 的 sentinel 错误、`ECONNRESET`（映射为限流）与 `io.ErrUnexpectedEOF`（映射为 `ErrIoUnexpectEOF`）。

这套映射的意义在错误码的"可重试"标记上：`ErrIoKeyNotFound`、`ErrIoFailed`、`ErrIoPermissionDenied` 的 `retriable = false`，`ErrIoTooManyRequests`、`ErrIoUnexpectEOF` 的 `retriable = true`。`merr.IsRetryableErr` 用 `errors.As` 取出标记决定是否重试。于是"云端超时可重试、本地满盘即时报错"有了统一的判定口径——不是按后端类型判断，而是按错误码的标记判断。

### 路径与前缀的两种形态

本地键是完整路径，例如 `/var/lib/milvus/data/insert_log/...`；远端键是桶相对键，例如 `files/insert_log/...`，并且已包含 `minio.rootPath` 前缀。两种键都不以 `/` 开头在远端场景出现；`NewRemoteChunkManager` 用 `strings.TrimLeft(c.RootPath, "/")` 归一化根路径。调用方只需记住"传完整键"，不必关心它在本地是绝对路径、在云端是对象键。这一约定让同一段写入代码在两种后端上跑出同样的路径结构。

<figure class="wiki-viz" data-viz="milvus-storage-write-roundtrip" data-kind="sequence-diagram" data-title="写请求从写入器经 ChunkManager 到本地或云端后端的往返"></figure>

## 数据结构长什么样

### ChunkManager 接口：十七个方法与一条铁律

`ChunkManager` 的方法集覆盖路径解析、大小查询、单写/批写、存在性判断、单读/批读、流式 reader、前缀列举、内存映射、偏移读、单删/批删/按前缀删、拷贝。它像一层"对象存储的最小完备集"：上层任何数据操作都能表达，下层任何后端都能实现。铁律只有一条——路径是完整键，实现不再拼前缀。这条铁律把"存储位置"从业务逻辑里彻底剥离。

把方法按用途分组更容易看清：`Path` 与 `Exist` 解决"文件在不在"，`Read`/`MultiRead`/`Reader`/`ReadAt`/`Mmap` 解决"怎么读"，`Write`/`MultiWrite` 解决"怎么写"，`WalkWithPrefix` 与 `ListAllChunkWithPrefix` 解决"批量发现"，`Remove`/`MultiRemove`/`RemoveWithPrefix`/`Copy` 解决"生命周期管理"。`Size` 单列，因为它是读侧的预算依据而非写的确认。Group 的边界正好对应 Milvus 的真实场景：段加载按前缀发现 binlog、GC 按前缀清理、解码器按偏移分段读、写入器只管整份发布。

### LocalChunkManager：一个 localPath 字段

`LocalChunkManager` 只有 `localPath string` 一个字段，构造时从 `objectstorage.Config.RootPath` 取。`Path` 先 `Exist` 再返回原路径，找不到就 `WrapErrIoKeyNotFound`。`Reader` 用 `Open` 打开文件包成 `LocalReader`，`ReaderAtOffset` 在偏移大于零时 `Seek` 后返回。`Size`、`ReadAt`、`Remove` 都直接调本地文件 API 并包装错误。它不持有连接池、不做重试——本地文件系统的失败通常是确定性的（文件不存在、权限不足、满盘），重试没有意义。

### RemoteChunkManager：客户端、桶与重试计数

`RemoteChunkManager` 持有 `client ObjectStorage`、`bucketName`、`rootPath`、`readRetryAttempts`。`client` 是另一个接口，屏蔽 Azure / GCP Native / MinIO 三套 SDK：`NewRemoteChunkManager` 按 `CloudProvider` 选 `newAzureObjectStorageWithConfig`、`newGcpNativeObjectStorageWithConfig` 或默认的 `newMinioObjectStorageWithConfig`。`rootPath` 用 `TrimLeft(..., "/")` 处理，`readRetryAttempts` 来自配置。`Size` / `Exist` / `Read` 都走 `retry` 包装，把瞬时故障消化在后端内部。

### merr 错误码：可重试标记是核心

`ErrIoKeyNotFound = newMilvusError("key not found", 1000, false)`、`ErrIoFailed = (1001, false)`、`ErrIoUnexpectEOF = (1002, true)`、`ErrIoTooManyRequests = (1003, true)`——第三个参数是 `retriable`。`IsRetryableErr` 用 `errors.As` 找出 `milvusError` 并返回它的标记；`IsNonRetryableErr` 则用白名单把 key-not-found、permission-denied、bucket-not-found、invalid-credentials 一律判为永久失败。读侧重试只信标记，不信后端类型。

### ObjectStorage：远端后端的第二层抽象

`RemoteChunkManager` 并不直接依赖某家 SDK，而是依赖 `ObjectStorage` 接口。`remote_chunk_manager.go` 顶部定义了它：`PutObject`、`GetObject`、`StatObject`、`DeleteObject`、`CopyObject`、`WalkWithObjects`、`RemoveObject`、`CopyObjectCrossBucket` 等。Azure、GCP Native、MinIO 各自实现这组方法，`NewRemoteChunkManager` 按 `CloudProvider` 选一个实现塞进 `client` 字段。所以远端其实有两层抽象：`ChunkManager` 统一本地与云，`ObjectStorage` 再统一三家云 SDK。`BucketName()` 与 `UnderlyingObjectStorage()` 两个访问器保留了对底层客户端的调试入口，但正常业务代码不会用到它们。

### 错误种类与重试标记是一张表

`merr` 把 IO 错误集中定义：`ErrIoKeyNotFound`（1000，不可重试）、`ErrIoFailed`（1001，不可重试）、`ErrIoUnexpectEOF`（1002，可重试）、`ErrIoTooManyRequests`（1003，可重试）。`mapObjectStorageError` 的映射表把 Azure 的 `azureBlobNotFound`、MinIO 的 `minioNoSuchKey`、GCP 的 404 都收敛到第一类；把三家的限流码收敛到第四类；把 `ECONNRESET` 也当限流处理。于是"同一错误在不同后端表现不同"被消解成"同一错误码"，上层只需认这张表。`IsNonRetryableErr` 用白名单反向兜底，把 key-not-found、permission-denied、bucket-not-found、invalid-credentials 一律列为永久失败。

<figure class="wiki-viz" data-viz="milvus-storage-error-diff" data-kind="state-diff" data-title="本地与云端后端的失败表现差异"></figure>

## 怎么实现的

### 第一步：上层拿到工厂与统一句柄

组件启动时用 `NewChunkManagerFactoryWithParam` 读全局参数：先算 `PersistentStorageRootPath`，再把地址、凭证、bucket、provider、超时等塞进 `objectstorage.Config`。上层业务（DataNode 写 binlog、QueryNode 读段、GC 列举对象）只调 `NewPersistentStorageChunkManager(ctx)` 得到一个 `ChunkManager`，之后所有 I/O 都通过它。换后端只需改配置项，不改任何调用点。

### 第二步：写入请求进入统一接口

以写一段 binlog 为例：写入器拼出完整键（本地绝对路径或桶相对对象键），调 `cm.Write(ctx, key, bytes)`。本地实现检查目录、必要时 `MkdirAll`、原子写文件；远端实现把 `bytes` 包成 `bytes.Reader` 调 `putObject`。两者都对上层返回 `error`，成功时都表示"这份字节已经完整落盘/落桶"。`MultiWrite` 在两种实现里都是顺序循环加错误合并，不是某个后端的批量原子操作——这一点必须诚实，不能把"批量写"当成原子事务。

### 第三步：读侧按偏移与流式两条路

读整个文件用 `Read`，它返回 `[]byte`。读大文件的某一段用 `ReaderAtOffset` 或 `ReadAt`，本地实现 `Seek` 后读、远端实现 `getObject(..., offset, ...)`。流式读用 `Reader` 返回 `FileReader`（带 `Size()`），让解码器能按事件长度切分而不必把整个 binlog 载入内存。两条路共享同一套错误映射，因此上层解析器看到的错误语义与后端无关。

### 第四步：列举时隐藏未完成写入

`WalkWithPrefix` 在本地实现里跳过临时文件：写入过程中的半成品文件名符合 `localstorage.IsTemp` 规则，列举时直接忽略；缺失的扫描根当空列表。远端实现的列举天然只看已完成的 PUT 对象。两边对齐后，GC 与段发现逻辑可以共用——不会在本地多看到半份文件、也不会在云端漏掉已提交对象。

### 第五步：失败时按错误码分流

假设一次远端 `Read` 遇到限流：MinIO SDK 返回 `minio.ErrorResponse{Code: SlowDown}`，`mapObjectStorageError` 把它映射为 `ErrIoTooManyRequests`（`retriable = true`），`retry.Do` 见标记后重试。若遇到 KeyNotFound，映射为 `ErrIoKeyNotFound`（`retriable = false`），立即返回，上层按"对象不存在"处理。本地满盘时 `WriteFileAtomic` 返回系统错误，`WrapErrIoFailed` 包成 `ErrIoFailed`（非可重试），立即报错。三种失败走不同路径，但判定口径都是错误码标记，而不是 `if local then ... else ...`。

### 第六步：错误翻译避免双重包装

`mapObjectStorageError` 开头先检查 `merr.IsMilvusError(err)`：若上游已经翻译过，直接原样返回，避免把 Milvus 错误再包一层。取消/超时也原样放行，让调用方的 context 语义不被改写。只有"原始 SDK 错误"才进入类型分派。这条细节保证错误链短路后仍能被 `errors.Is(err, merr.ErrIoKeyNotFound)` 这类判断命中。

### 第七步：换信道不改上层

综合前六步：路径由调用方给完整键、写入由 `Write` 统一、读取由 `Read`/`Reader` 统一、列举由 `WalkWithPrefix` 统一、失败由 merr 码统一。上层数据路径里没有任何 `if storage == "local"` 的分支，分派只发生在工厂创建那一刻。这就是"信道切换不改上层"的实质——**不是运行时热切换，而是部署期一次选择、之后全程同一接口**。

## 一次操作里数据怎么变

看一次跨两种后端的最小写入：调用方要写一段 binlog，键为 `files/insert_log/100/1/10/101/1`，内容 4 KB。

| 步 | 动作 | 本地后端 | 云端后端 |
|---|---|---|---|
| 0 | 工厂创建 | `StorageType=local`，根取 `LocalStorageCfg.Path` | `StorageType=minio`，根取 `MinioCfg.RootPath` |
| 1 | 拼完整键 | `/var/lib/milvus/data/files/insert_log/...` | `files/insert_log/...`（桶相对，含前缀） |
| 2 | `cm.Write(ctx, key, bytes)` | `LocalChunkManager.Write` | `RemoteChunkManager.Write` |
| 3 | 落盘动作 | `MkdirAll` 后 `WriteFileAtomic` 原子发布 | `putObject` 一次 PUT 上传 |
| 4 | 成功返回 | 文件整份可见，或整份不可见 | 对象整份可见，或整份不可见 |
| 5 | 读回 | `Read` → `ReadFile` → `[]byte` | `Read` → `getObject` → `read` → `[]byte` |
| 6 | 失败示例 | 满盘 → `WrapErrIoFailed` → `ErrIoFailed(false)` | 限流 → `mapObjectStorageError` → `ErrIoTooManyRequests(true)` |
| 7 | 重试判定 | `IsRetryableErr` = false，立即报错 | `IsRetryableErr` = true，`retry.Do` 重试 |

两个观察点。第一，第 2 步之后两条路径对上层完全同形——同样的 `cm.Write(ctx, key, bytes)` 调用、同样的 `error` 返回类型；差异只存在于第 3 步的具体实现里。第二，第 6 步的错误虽然一个来自文件系统、一个来自 MinIO SDK，最终都变成 `merr` 错误码，重试与否只看 `retriable` 标记。

把失败分支再推一步：云端的 `Read` 第一次遇到 `SlowDown`，`mapObjectStorageError` 把它映射成可重试错误，`retry.Do` 按 `readRetryAttempts` 再试；若重试耗尽仍失败，原始可重试错误向上抛。若第一次遇到的是 `NoSuchKey`，映射成 `ErrIoKeyNotFound`（不可重试），`Read` 立即返回，调用方据此判断"对象缺失"。本地侧没有重试循环：`Exist` 用 `os.Stat`，`IsNotExist` 直接返回 false，`Write` 的 `os` 错误一律 `WrapErrIoFailed`。这种差异不是"本地更弱"，而是本地故障通常是确定性的——重试解决不了满盘或权限问题。

再看一个"写后读"的完整往返。写入器写完一段 binlog 后，校验器要确认对象真的在桶里：先调 `Exist`——远端会做一次 `getObjectSize`，若返回 `NoSuchKey` 就得到 false，调用方据此判断"对象缺失，写可能没成功"；本地 `Exist` 直接 `os.Stat`。若对象存在，再调 `Size` 取字节数，与写入侧 `GetPayloadLengthFromWriter` 累计的期望长度比对。注意这一系列动作都在读侧：云端 `Write` 的 PUT 成功返回时已经保证对象完整可见，不需要再来一次确认；`Size` 的存在是为了"读之前知道要分配多大缓冲"，不是为了确认写成功。把这两件事分开，才能理解为什么接口里 `Write` 与 `Size` 是两个独立方法。

## 关键取舍

### 统一接口 vs 暴露后端特性

`ChunkManager` 只给最小完备集，不暴露某家 SDK 的特有能力（如 multipart upload、生命周期策略）。收益是上层代码完全可移植；代价是需要特殊能力的场景要绕过接口或直接调 SDK。Milvus 选择可移植性优先——binlog 读写的共性远大于各家特性。

### 原子发布 vs 追加写

本地 `Write` 用 `WriteFileAtomic` 而非 `os.WriteFile` 直接覆盖，显式模拟对象存储的"PUT 整份可见"。收益是本地与云端的可见性语义一致；代价是每次写要经历临时文件加 rename，比直接追加稍慢。对"写完才登记"的 binlog 路径来说，这个代价换来的是崩溃时不会留下半份文件。

### 错误码可重试标记 vs 后端类型判断

重试判定走 `merr.retriable` 标记，而不是 `if remote then retry`。收益是新增后端只要正确映射错误码，重试逻辑无需改；代价是映射表必须维护得准——把 `NoSuchKey` 误标为可重试会让重试白跑，把 `SlowDown` 误标为不可重试会放弃本可恢复的请求。

### 顺序 MultiWrite vs 批量 API

两种后端的 `MultiWrite` 都是顺序循环，不是原子批量。收益是实现简单、错误可逐键合并；代价是部分成功时状态不确定——调用方拿到合并错误时，有些键已写入、有些没有。文档必须说清这一点，不能让读者误以为批量写是事务。

## 边界与常见误解

**误解一：以为换存储是运行时热切换。** 分派只在工厂创建时发生一次，之后句柄固定；改后端要重启并改配置。

**误解二：以为 `ChunkManager` 实现会自己拼 `RootPath`。** 接口注释明确要求传完整键，实现绝不再拼前缀。

**误解三：以为本地 `Write` 是追加写。** 它用 `WriteFileAtomic` 原子发布，模拟 PUT；`WalkWithPrefix` 还会跳过临时文件。

**误解四：以为 `MultiWrite` 是原子批量。** 两种实现都是顺序循环加错误合并，部分失败时有些键已落地。

**误解五：以为云端 `Write` 会等 `Size` 确认。** `Write` 一次 PUT 成功即返回；`Size` 是独立的读侧查询，不在写往返里。

**误解六：以为重试按后端类型判断。** `retry.Do` 只看 `merr.IsRetryableErr` 标记，与本地/云端无关。

**误解七：以为所有 IO 错误都可重试。** `ErrIoKeyNotFound`、`ErrIoFailed`、`ErrIoPermissionDenied` 都不可重试；只有 `ErrIoTooManyRequests`、`ErrIoUnexpectEOF` 等少数标记为真。

**误解八：以为 `mapObjectStorageError` 会包裹所有错误。** 已是 Milvus 错误或取消/超时会原样放行，避免双重包装。

**误解九：以为远端只有 MinIO 一种实现。** `NewRemoteChunkManager` 按 `CloudProvider` 支持 Azure、GCP Native 与默认 MinIO 三条路径。

**误解十：以为 `RootPath()` 返回的是完整键前缀。** 它返回的是存储前缀（`minio.rootPath` 或 `localStorage.path`），调用方给出的路径已经包含它。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/types.go` | `ChunkManager` / `FileReader` / `ChunkObjectInfo` | 统一接口、流式读扩展与列举条目 |
| `internal/storage/factory.go` | `PersistentStorageRootPath` / `newChunkManager` | 按 `StorageType` 选本地或云后端 |
| `internal/storage/local_chunk_manager.go` | `Write` / `WalkWithPrefix` | 原子发布与临时文件隐藏 |
| `internal/storage/remote_chunk_manager.go` | `Read` / `Size` / `mapObjectStorageError` | 带重试的读与 SDK 错误翻译 |
| `pkg/util/merr/errors.go` | `ErrIoKeyNotFound` / `ErrIoTooManyRequests` | 带可重试标记的错误码定义 |
| `pkg/util/merr/utils.go` | `IsRetryableErr` | 按标记决定重试的判定函数 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`types.go`、`factory.go`、`local_chunk_manager.go`、`remote_chunk_manager.go` 的出处。
- [MinIO Go SDK 文档](https://min.io/docs/minio/linux/developers/go/API.html)：`ErrorResponse` 与 PUT/GET 的对象存储语义。
- [AWS S3 API 参考](https://docs.aws.amazon.com/AmazonS3/latest/API/Welcome.html)：对象键、PUT 原子性与常见错误码的通用约定。

## 与主核 / AI 的关系

主核 `engine/db/` 的存储层直接操作页与 WAL，不区分本地与云；Milvus 把介质差异收进一层接口，让执行器完全不感知物理位置。对照这一页，六条工程启示：

1. **接口要钉死路径语义。** "传完整键、实现不拼前缀"这条约定比方法列表更重要；让 agent 设计抽象层时，先写清参数的命名空间归属。

2. **原子发布统一可见性。** 本地用临时文件加 rename 模拟 PUT；让 agent 实现跨介质写入时，对齐"整份可见或整份不可见"的语义，别留半份文件。

3. **错误翻译集中在一处。** 所有 SDK 错误先过 `mapObjectStorageError` 再向上抛；让 agent 接多个外部依赖时，先建翻译层，别让上层识别各家错误类型。

4. **重试判定看标记不看类型。** `IsRetryableErr` 只读错误码的 `retriable` 位；让 agent 写重试逻辑时，把"哪些失败可重试"编码进错误定义，而不是散落在调用点。

5. **批量写要说清非原子。** `MultiWrite` 顺序执行、部分失败；让 agent 描述批量 API 时，明确它是便利封装还是事务，避免误导。

6. **列举要对齐未完成写入的可见性。** 本地隐藏临时文件、云端天然只见已提交对象；让 agent 实现 GC 或发现逻辑时，先确认两边列举口径一致。
