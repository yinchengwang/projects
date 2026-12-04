---
project: quickwit
feature: storage-abstraction
title: 对象存储抽象与 split bundle 寻址
page_type: feature
schema_version: 1
refs:
  - path: quickwit/quickwit-storage/src/storage.rs
    symbols: [Storage, ObjectMetadata, get_slice, bulk_delete]
  - path: quickwit/quickwit-storage/src/storage_resolver.rs
    symbols: [StorageResolver, resolve]
  - path: quickwit/quickwit-storage/src/bundle_storage.rs
    symbols: [BundleStorage, locate_split_footer_range, SPLIT_FOOTER_TRAILER_MAGIC]
  - path: quickwit/quickwit-storage/src/object_storage/s3_compatible_storage.rs
    symbols: [S3CompatibleObjectStorage, create_s3_client, MD5_CHUNK_SIZE]
  - path: quickwit/quickwit-storage/src/versioned_component.rs
    symbols: [VersionedComponent, MAGIC_NUMBER]
---
## 一句话职责

用一条「按字节区间读写、无目录概念」的 `Storage` 接口屏蔽 S3、Azure、GCS、本地文件与内存，再把单个 `.split` 文件当成一个可随机定位的迷你文件系统来提供 tantivy 目录语义。

## 机制是什么

`Storage` 的注释先定调：「Object storage are the primary target implementation of this trait, and its interface is meant to allow for multipart download/upload.」紧接着一条容易被忽视的约定：「Note that Storage does not have the notion of directory separators. For underlying implementation where directory separator have meaning, The implementation should treat directory separators as exactly the same way object storage treat them.」——即「路径只是键的前缀」，本地文件实现要主动去模拟对象存储的扁平语义，而不是反过来。

**接口以「字节区间」为一等操作。** 除了 `put`、`get_all`、`delete`，它还要求 `get_slice(path, range)`、`get_slice_into(path, range, buffer)`、`get_slice_stream(path, range)` 三个粒度不同的读：前者返回 `OwnedBytes`，中者直接写进调用方缓冲区，后者返回异步 reader。注释对 `get_slice_stream` 还说了一句容易被忽略的话：「Dropping it releases this reader, and shared storage reads stop when their last reader is dropped.」

**默认实现里有两条可复用的纪律。** `default_get_slice_into` 用 `read_exact` 之后再多读一字节，若还能读到数据就报错「range download returned more than {} bytes」——把「多给也比少给危险」写成了断言。`default_copy_to_file` 先写 `{filename}.temp` 再 `persist`（原子改名），`Drop for DownloadTempFile` 里用 `spawn_blocking` 删临时文件；trait 注释还留了一条运维提示：「If quickwit is killed for instance, this may result in the temporary file not being deleted. It is important, upon started to identify these ".temp" files and delete them.」

**`list` 有默认实现，而且默认是「不支持」。** 默认返回一个只含错误的单元素流：`"listing objects is not supported for storage `{}`"`。也就是说「列举」是可选能力，不实现它的后端不必伪装。

**后端解析只看 URI 协议。** `StorageResolver` 的注释是「Returns the [`Storage`] instance associated with the protocol of a URI. The actual creation of storage objects is delegated to pre-registered [`StorageFactory`]. The resolver is only responsible for dispatching to the appropriate factory.」`resolve` 把 `Protocol::Azure/File/Ram/S3/Google` 映射成 `StorageBackend`，其余一律 `StorageResolverError::UnsupportedBackend`。

**split 是「一个文件里的迷你文件系统」。** `BundleStorage` 的注释是「BundleStorage bundles together multiple files into a single file.」，内部靠 `BundleFileRanges` 记录每个成员文件的 `[start, end)`。

**footer 定位有新旧两种布局，新的带固定尾部标签。** `locate_split_footer_range` 先读最后 16 字节（`SPLIT_FOOTER_TRAILER_NUM_BYTES = 8 + 4 + 4`），若尾部四字节等于 `SPLIT_FOOTER_TRAILER_MAGIC = b"QWFT"` 就直接拿到 footer 起点；否则走旧布局：先读最后 4 字节当 hotcache 长度，回退到 bundle 元数据长度字段，再用该长度反推 footer 起点。两种布局并存的原因写在仓库的 split 格式文档里：旧读取器会把最后四字节当 hotcache 长度，因此写入端默认不产出 trailer。

**`VersionedComponent` 是「8 字节头」的统一约定。** 它要求实现给一个 `MAGIC_NUMBER`，`header()` 把 magic 与版本号各 4 字节小端拼成 8 字节；`try_read_component` 先校验 magic 再按版本分派反序列化，magic 不符直接 `bail!("hot directory metadata's magic number does not match")`。

## 怎么实现的

**S3 后端用一个信号量给所有请求限流。** `S3CompatibleObjectStorage` 有九个字段，其中 `multipart_policy`、`retry_params`、`disable_multi_object_delete`、`disable_multipart_upload`、`checksum_algorithm` 全是行为开关；`put`、`copy_to`、`delete`、`check_connectivity` 一进来就 `REQUEST_SEMAPHORE.acquire().await`。

**上传走单段还是多段由策略算。** `put` 里 `part_num_bytes = self.multipart_policy.part_num_bytes(total_len)`，判据是 `disable_multipart_upload || part_num_bytes >= total_len` 就走 `put_single_part`，否则 `put_multipart`。`upload_part` 里若启用了 MD5 校验就 `BASE64_STANDARD.encode(digest.0)` 塞进 `content_md5`，注释写着「None if checksum isnt md5.」

**MD5 计算分块且抬到 CPU 池。** `MD5_CHUNK_SIZE = 1_000_000`，`compute_md5` 每读一块就 `run_cpu_intensive(move || checksum.consume(&buf[..read_len]))`——把哈希计算从 IO 任务里挪走，避免阻塞 reactor。

**批量删除受 S3 的 1000 键上限约束。** `build_delete_batch_requests` 里 `MAX_NUM_KEYS` 在生产环境是 1_000，在测试环境被改成 3（为了能用小样本覆盖分批逻辑），`delete_paths.chunks(MAX_NUM_KEYS)` 后逐批构造 `Delete` 请求。

**删除是幂等的。** `delete` 在 `Err` 分支里特判 `error.code() == Some("NoSuchKey")` 返回 `Ok(())`，与 trait 注释「This method should return Ok(()) if the file did not exist.」对齐。

**key 与相对路径的互转集中在两个方法里，各带一条 FIXME。** `key` 处理「前缀以 `/` 结尾与否」的四种组合，`relative_path` 反向剥离前缀；两处都留着 `// FIXME: This may not work on Windows.`——是把已知平台缺陷显式记账，而不是假装跨平台。

**root 侧读取只需要一次范围请求。** `BundleStorage::open_from_storage` 先 `storage.file_num_bytes` 拿到长度，再 `locate_split_footer_range` 定位，然后 `get_slice(&bundle_filepath, footer_range)` 一次取回；`open_from_split_bytes` 再把这段字节解析成 `(BundleStorage, hotcache)`。`fetch_split_tail` 还给了一个可配的初始窗口（`DEFAULT_SPLIT_TAIL_WINDOW_NUM_BYTES = 1024 * 1024`），窗口不够才二次读——注释解释了「a larger window downloads more up front but can save range GETs」。

**目录语义由四层叠加出来。** `BundleStorage`（单文件当多文件）→ `StorageDirectory`（Storage 当 tantivy `Directory`）→ 可选 `CachingDirectory`（字节区间缓存）→ `HotDirectory`（预置 hotcache）。这一条在 leaf 篇展开，此处只需记住：`Storage` 只认字节区间，`Directory` 的「文件」概念是上面几层拼出来的。

## 关键取舍

**源码事实：** `storage.rs` 的「Storage does not have the notion of directory separators」、「Dropping it releases this reader」、`default_get_slice_into` 的「returned more than … bytes」、`default_copy_to_file` 的 `.temp` 与「If quickwit is killed for instance, this may result in the temporary file not being deleted」、`list` 默认返回「listing objects is not supported」；`storage_resolver.rs` 的「only responsible for dispatching」与 `unconfigured()` 里「we default to the md5 checksum, as the way we compute crc32c is causing us to emit a checksum header and a trailer, which is not supported by localstack」；`bundle_storage.rs` 的 `SPLIT_FOOTER_TRAILER_MAGIC = b"QWFT"`、`SPLIT_FOOTER_TRAILER_NUM_BYTES = 8 + 4 + 4`、`DEFAULT_SPLIT_TAIL_WINDOW_NUM_BYTES = 1024 * 1024`；`s3_compatible_storage.rs` 的 `MD5_CHUNK_SIZE = 1_000_000`、`MAX_NUM_KEYS` 生产 1000 / 测试 3、两处 `// FIXME: This may not work on Windows.`；`versioned_component.rs` 的 8 字节头与「magic number does not match」。

**架构推论：** 把接口定义在「字节区间」而不是「文件」这一层，是让对象存储与本地磁盘共用一条代码路径的关键；多出来的成本是上层必须自己实现「文件长度」与「目录列举」。

**架构推论：** 给任意外层包装提供统一 trait，于是缓存、重试、计数都能以装饰器形式插入（`SearchSplitCache`、`TimeoutAndRetryStorage`、`CountingStorage`、`CachingDirectory`），不必改后端。

**架构推论：** footer trailer 的引入必须分两期上线（先让所有读取器都认得、再让写入器产出），这是「自描述格式」与「向后兼容」之间的典型权衡；仓库的 split 格式文档把这两期写成了明确的操作步骤。

**而有一处主核明显更强：本地存储的确定性与零成本抽象。** 主核 `engine/db/` 直接对本地文件按页偏移 `pread`/`pwrite`，页号即地址，没有「协议解析 → 客户端 → 网络 → 重试」这条链；Quickwit 的 `Storage` 抽象虽然带来了多后端能力，但每一次 `get_slice` 都要过装饰器栈与可能的远程调用，本地部署时这些开销纯属浪费。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-storage/src/storage.rs` | `Storage` | 按字节区间的读写、删除、列举、连接检查 |
| `quickwit/quickwit-storage/src/storage.rs` | `get_slice` | 区间读，返回内存字节 |
| `quickwit/quickwit-storage/src/storage.rs` | `bulk_delete` | 批量删除，允许部分成功 |
| `quickwit/quickwit-storage/src/storage.rs` | `ObjectMetadata` | 列举结果的路径、大小、修改时间 |
| `quickwit/quickwit-storage/src/storage_resolver.rs` | `StorageResolver` | 按 URI 协议分派到已注册工厂 |
| `quickwit/quickwit-storage/src/storage_resolver.rs` | `resolve` | 未支持协议返回 UnsupportedBackend |
| `quickwit/quickwit-storage/src/bundle_storage.rs` | `BundleStorage` | 把单 split 文件当多文件目录 |
| `quickwit/quickwit-storage/src/bundle_storage.rs` | `locate_split_footer_range` | 新 trailer 优先、旧布局回退的定位 |
| `quickwit/quickwit-storage/src/bundle_storage.rs` | `SPLIT_FOOTER_TRAILER_MAGIC` | 尾部标签 `QWFT` |
| `quickwit/quickwit-storage/src/object_storage/s3_compatible_storage.rs` | `S3CompatibleObjectStorage` | S3 兼容后端（单段/多段上传、批量删） |
| `quickwit/quickwit-storage/src/object_storage/s3_compatible_storage.rs` | `create_s3_client` | 从配置与环境构造客户端 |
| `quickwit/quickwit-storage/src/object_storage/s3_compatible_storage.rs` | `MD5_CHUNK_SIZE` | 分块算 MD5 的块大小 |
| `quickwit/quickwit-storage/src/versioned_component.rs` | `VersionedComponent` | 8 字节 magic+版本头的序列化约定 |
| `quickwit/quickwit-storage/src/versioned_component.rs` | `MAGIC_NUMBER` | 每个组件自己的魔数 |

## 参考

- [Quickwit 源码：quickwit-storage](https://github.com/quickwit-oss/quickwit/tree/main/quickwit/quickwit-storage)
- [Quickwit 的存储配置文档](https://quickwit.io/docs/configuration/storage-config)
- [Quickwit 源码：bundle_storage.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-storage/src/bundle_storage.rs)
- [AWS S3 DeleteObjects 的键数上限](https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteObjects.html)

## 与主核 / AI 的关系

Quickwit 的存储抽象与主核 `engine/db/` 的 pager 层都在解决「把字节搬到计算附近」，但一个面向不可靠的远程对象存储，一个面向本地文件系统。

**其一，字节区间 vs 页。** `Storage` 的寻址单位是任意 `Range<usize>`，调用方自己算偏移；主核的寻址单位是固定大小的页，页号即地址，pager 统一管理换入换出。

**其二，装饰器栈 vs 内建缓存。** Quickwit 把缓存、重试、计数做成 `Storage` 的包装层，组合自由；主核的 buffer pool 是 pager 的一部分，缓存与页替换策略绑死。

**其三，footer trailer vs 页头。** 前者是「文件末尾自描述」，让任意读取器无元数据也能打开；主核的页头记录校验和与 LSN，供崩溃恢复判断页是否可信。

**其四，`VersionedComponent` 的 8 字节头 vs 页格式版本。** 前者按组件独立演进，多个版本可共存于同一 split；主核的页格式版本是整库级的，升级要整体重建或写转换路径。

**其五，`MAX_NUM_KEYS = 1000` vs 批量提交。** 前者受上游 API 约束，分批是硬要求；主核的批量写受 WAL 缓冲与组提交约束，分批是为了摊薄 fsync。

对 agent 工程的 5 条启示：其一，**接口定在「字节区间」这一层，多后端与多缓存才可能共存**；其二，**默认实现可以表达「不支持」**，`list` 返回一条错误流比要求所有后端都实现更诚实；其三，**原子替换要配一条清理约定**，`.temp` 文件与「启动时扫描残留」是一对必须同时存在的措施；其四，**把已知平台缺陷写成 FIXME 而不是删掉**，两处 Windows 注释是给后来者的路标；其五，**新格式上线要分「读先写后」两期**，trailer 的 rollout 步骤就是可复制的发布节奏。
