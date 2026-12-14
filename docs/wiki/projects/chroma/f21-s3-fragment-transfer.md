---
project: chroma
feature: s3-fragment-transfer
title: S3FragmentUploader 与 S3FragmentPuller：片段在对象存储与本地之间的唯一定位
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/interfaces/s3/fragment_uploader.rs
    symbols: [S3FragmentUploader, upload_parquet, preferred_storage, storages]
  - path: rust/wal3/src/interfaces/s3/fragment_puller.rs
    symbols: [S3FragmentPuller, read_bytes, parse_parquet, read_fragment]
  - path: rust/wal3/src/interfaces/s3/manifest_reader.rs
    symbols: [ManifestReader, manifest_load, manifest_head, snapshot_load]
  - path: rust/wal3/src/interfaces/s3/mod.rs
    symbols: [create_s3_factories, read_bytes, parse_parquet, snapshot_load]
  - path: rust/wal3/src/interfaces/batch_manager.rs
    symbols: [upload_parquet, IfNotExist, LogContentionRetry]
  - path: rust/wal3/src/lib.rs
    symbols: [unprefixed_fragment_path, parse_fragment_path, fragment_path]
  - path: rust/wal3/src/manifest.rs
    symbols: [manifest_path, unprefixed_manifest_path]
---

# S3FragmentUploader 与 S3FragmentPuller：片段在对象存储与本地之间的唯一定位

## 先讲个场景

一批日志已经攒成 parquet，现在要把它放到对象存储上，再让另一台机器把它读回来。听上去只是「上传一个文件、下载同一个文件」，但真正要回答的问题有三个。

第一，文件叫什么名字。同一个集合里可能有上万个片段，名字必须让不同的片段不会撞车，还得让读方仅凭清单里的记录就能反推出路径。第二，写冲突怎么处理。两个写者用同一个号段上传时，对象存储不会帮你判断谁该赢；若覆盖发生，清单就会指向一份可能被改写过的字节。第三，读回来的 parquet 里的位点究竟是绝对位点还是相对偏移——这决定了读方要不要再加一个起始位点。

Chroma 把这三件事分给了三个对象：`S3FragmentUploader` 负责把字节按唯一路径 PUT 上去并顺手标记脏位点，`S3FragmentPuller` 负责 GET 字节并按「绝对位点」解析 parquet，`ManifestReader` 负责用强一致性读清单、用 ETag 做条件头校验、并借缓存展开快照。三者都由 `create_s3_factories` 一次性装配出来，共享同一份 `Storage`、`prefix` 与 `snapshot_cache`。这一页讲的就是这条上传—下载—清单读取的短链，以及为什么片段文件在存储上能被唯一定位。

<figure class="wiki-viz" data-viz="chroma-sft-matrix" data-kind="matrix-grid" data-title="片段键命名的判定矩阵：号型、路径前缀、偏移模式与清单见证的组合"></figure>

## 一句话职责

`S3FragmentUploader` 用 `PutMode::IfNotExist` 把 parquet 写到 `prefix/log/...` 下并把位点标脏，`S3FragmentPuller` 按同一路径取回字节并以绝对位点解析，`ManifestReader` 从 `manifest/MANIFEST` 强一致读清单、用 `ETag` 做见证、经 `SnapshotCache` 展开快照——三者共用一套路径构造规则，因此片段文件在对象存储上能被唯一定位。

## 机制是什么

### 路径构造是唯一性的第一道保证

`unprefixed_fragment_path` 按 `FragmentIdentifier` 分两支。SeqNo 分支生成 `log/Bucket={:016x}/FragmentSeqNo={:016x}.parquet`，桶号由 `seq_no.bucket()` 给出，目的是把读打散到不同前缀；源码注释同时说明，2018 年之后对象存储已不只按 `/` 拆分，这个桶前缀的收益其实早已被质疑，但格式保留至今。UUID 分支生成 `log/Uuid={uuid}.parquet`，没有桶前缀。`fragment_path(prefix, path)` 只做一件事：`format!("{prefix}/{path}")`。

`parse_fragment_path` 是这个规则的逆运算：取路径最后一个 `/` 之后的基本名，剥掉 `.parquet` 后缀，再按 `FragmentSeqNo=` 或 `Uuid=` 前缀解析。前者要求十六进制数字，后者走 UUID 解析，其余一律返回 `None`。清单里记的 `path` 是**不带前缀**的相对路径（上传函数成功后返回 `unprefixed_path`），所以读方拿到片段后必须自己拼上 `prefix` 才能 GET——这就是为什么 `S3FragmentPuller` 内部持有 `prefix` 字段。

### 上传是两件并发的事，不是一件

`S3FragmentUploader::upload_parquet` 把两个 future 用 `futures::future::join` 并发跑：第一个是 `interfaces::batch_manager::upload_parquet` 真正 PUT 字节，第二个是 `mark_dirty.mark_dirty(pointer.1, messages_len)` 把位点标脏。两者的错误优先级写得很明确——先看上传错误，上传失败就直接返回；上传成功后再看标脏错误，且 `Error::LogContentionDurable` 被当作成功吞掉。单区域部署构造的 `storages` 只有一个 `StorageWrapper`，region 字面量是 `local`，`preferred` 恒为 0，`successful_regions` 返回空向量表示「所有区域默认成功」。

真正的 PUT 在 `batch_manager::upload_parquet` 里：`construct_parquet` 先把消息编成 parquet 并算出 setsum，然后 `PutOptions::default()` 叠加 `P0` 优先级与 `PutMode::IfNotExist`，若给了 Cmek 再叠加加密头。PUT 成功返回三元组 `(unprefixed_path, setsum, buffer.len())`。错误分三类：`PermissionDenied` 立即失败不重试；`AlreadyExists` 与 `Precondition` 说明路径已被占，转成 `LogContentionRetry` 交给上层重试；其他错误走指数退避，单次退避封顶十秒，总耗时超过二十秒就放弃。

### 下载把「绝对位点」写进了代码注释

`S3FragmentPuller::parse_parquet` 与 `parse_parquet_fast` 都明确把 `starting_log_position` 丢掉，转调 `super::parse_parquet(parquet, None)`，源码注释写着「S3FragmentPuller deals with absolutes; we therefore do not pass an offset」。对应的 `read_fragment` 也传 `None`。这跟复制模式正好相反——复制路径传 `Some(starting_log_position)`，因为 UUID 片段里的记录用相对偏移。两套实现的差异被压在对 `parse_parquet` 的实参上，上层 `LogReader` 完全不介入。

`read_bytes` 先走 `super::read_bytes(&storage, &prefix, path)`，后者拼好路径后以 `P0` 优先级 GET；`StorageError::NotFound` 被转成 `Ok(None)`，表示「没这个片段」是正常结果而不是故障。puller 再把 `None` 转成带路径的 `StorageError::NotFound` 错误——这样上传侧与下载侧对「不存在」的语义不一致是故意的：底层共享的 `read_bytes` 把不存在当信号，trait 层把它当错误。

### ManifestReader 是清单侧的读端

`ManifestReader` 持有四个字段：`options`、`storage`、`prefix`、`snapshot_cache`。`manifest_load` 调 `ManifestManager::load`，拿到 `(Manifest, ETag)` 后把 ETag 包成 `ManifestWitness::ETag`；`manifest_head` 先 `let ManifestWitness::ETag(e_tag) = witness else` 拒绝非 ETag 见证，再调 `ManifestManager::head` 做条件检查。清单路径由 `manifest_path(prefix)` 给出，固定是 `prefix/manifest/MANIFEST`，并且读取时带 `with_strong_consistency()`——清单是唯一允许覆盖的元数据文件，所以必须强一致读。

`snapshot_load` 把读取委托给 `s3::snapshot_load`，后者先查 `snapshot_cache`，命中直接返回，缓存错误只记 `tracing::event!(Level::ERROR, name = "cache error")` 然后回源；未命中才走 `uncached_snapshot_load`，后者拼 `format!("{}/{}", prefix, pointer.path_to_snapshot)`，用 `P0` GET 并按 JSON 解析，非 NotFound 错误指数退避最多三次。清单缓存与快照缓存走两套完全不同的路径和见证机制。

<figure class="wiki-viz" data-viz="chroma-sft-cache" data-kind="cache-hierarchy" data-title="从内存到对象存储的层级：清单、快照、片段字节分别停在哪一层"></figure>

## 数据结构长什么样

### S3FragmentUploader 的四个字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `options` | `LogWriterOptions` | 提供 `throttle_fragment` 退避参数 |
| `preferred` | `usize` | 首选存储下标，单区域构造时是 0 |
| `storages` | `Arc<Vec<StorageWrapper>>` | 只装一个 region 为 `local` 的包装器 |
| `mark_dirty` | `Arc<dyn MarkDirty>` | 上传后标脏位点 |

`new` 的签名是 `new(options, storage, prefix, mark_dirty)`，内部造出 `StorageWrapper { region: "local", prefix, storage, counter: Arc<AtomicU64>::new(0) }`，然后把它塞进只有一个元素的 `Vec`，`preferred` 写死 0。这个 `counter` 在单区域路径上无人递增——它是复制模式统计坏副本用的字段，单区域只是复用同一个结构体。

### S3FragmentPuller 的两个字段

`storage: Arc<Storage>` 与 `prefix: String`，构造时第一个参数是 `_: LogReaderOptions`，下划线说明选项被明确丢弃。puller 不像上传器那样需要写选项或标脏回调，它是纯读端。它实现的 `FragmentConsumer` 五个方法里，`read_parquet` 走 trait 默认实现，`read_bytes`、`parse_parquet`、`parse_parquet_fast`、`read_fragment` 各有实体。

### ManifestReader 的四个字段与两套见证

| 字段 | 类型 | 作用 |
|---|---|---|
| `options` | `LogReaderOptions` | 提供 `throttle` 退避参数 |
| `storage` | `Arc<Storage>` | 对象存储句柄 |
| `prefix` | `String` | 所有路径的共同前缀 |
| `snapshot_cache` | `Arc<dyn SnapshotCache>` | 展开快照时先查的缓存 |

`ManifestWitness` 有两个变体：`ETag(ETag)` 给 S3 用，`Position(PositionWitness)` 给 Spanner 用。ManifestReader 只认前者，传入后者会在 `manifest_head` 里走到 `Error::internal`。`PositionWitness` 里的 `collected` 字段是 GC 后的 setsum 十六进制摘要，保证缓存的清单在垃圾应用后失效——但那是复制路径的事，S3 路径靠 ETag 覆盖写自然失效。

### 键命名的四种组合

| 条件 | 路径形态 | 判定 |
|---|---|---|
| `FragmentIdentifier::SeqNo`，路径以 `FragmentSeqNo=` 开头且十六进制可解析 | `log/Bucket=…/FragmentSeqNo=….parquet` | 唯一，解析成功 |
| `FragmentIdentifier::Uuid`，路径以 `Uuid=` 开头且可解析为 UUID | `log/Uuid=….parquet` | 唯一，解析成功 |
| 基本名没有 `.parquet` 后缀 | — | `parse_fragment_path` 返回 `None` |
| 前缀是 `FragmentSeqNo=` 但 UUID 格式 | — | 解析失败，返回 `None` |

加上 `prefix` 之后，同一条相对路径在不同集合前缀下指向不同对象；同一前缀下不同号段指向不同对象。两重隔离共同构成「唯一定位」。

### 退避参数藏在两层 Options 里

上传器持有的 `LogWriterOptions` 有三个字段：`throttle_fragment`、`throttle_manifest`、`snapshot_manifest`。真正被 `upload_parquet` 用到的是 `throttle_fragment`，它被转成 `ExponentialBackoff`；`throttle_manifest` 与 `snapshot_manifest` 分别给清单发布与快照压缩用。puller 的构造参数 `LogReaderOptions` 被写成 `_` 直接丢弃，但这并不代表读端不需要退避——`ManifestReader` 的 `options.throttle` 仍会传给 `snapshot_load` 与 `manifest_load`，退避发生在清单与快照读取层，不在片段 GET 这一层。

`ThrottleOptions` 的默认值写得很具体：批次字节数 64_000_000（两倍 gRPC 最大载荷）、批次间隔 100_000 微秒（100 毫秒）、吞吐 2_000 次每秒、重试余量 1_500 次每秒。前两个字段决定攒批大小与时间，后两个字段决定退避窗口；`ExponentialBackoff::new(throughput, headroom)` 用这两个数把「停机多久该补多少流量」折算成等待时长。上传路径又把单次退避钳在十秒、总时长钳在二十秒，避免一次 S3 抖动把请求拖到客户端超时之后。

### MarkDirty 是上传器持有的最后一个依赖

`MarkDirty` 是一个只有 `async fn mark_dirty(&self, log_position: LogPosition, num_records: usize)` 的 trait，另有 `impl MarkDirty for ()` 的空实现，让「不需要标脏」成为一个零成本的合法配置。上传器持有 `Arc<dyn MarkDirty>`，单区域工厂在 `create_s3_factories` 里把调用方传入的 `mark_dirty` 原样交给它。这个回调把 WAL3 的位点推进与片段上传解耦：片段字节可以先落盘，位点是否算推进由另一层决定；`LogContentionDurable` 被吞掉正是这种解耦的体现——位点别人推进了，但这份字节仍然有效。

<figure class="wiki-viz" data-viz="chroma-sft-timeline" data-kind="timeline-gantt" data-title="一次上传中 PUT 与标脏并行、清单读取与快照回源的时间重叠"></figure>

## 怎么实现的

### 第一步：装配阶段一次性配齐三个对象

`create_s3_factories` 接收 `write`、`read`、`storage`、`prefix`、`writer`、`mark_dirty`、`snapshot_cache`，返回一对工厂。片段工厂的 `build_fragment_uploader` 调 `S3FragmentUploader::new`，`build_fragment_puller` 调 `S3FragmentPuller::new`。清单工厂的 `open_publisher` 与 `make_consumer` 分别造 `ManifestManager` 与 `ManifestReader`，后者把 `snapshot_cache` 一并带入。三个对象的 `prefix` 都是同一份克隆，不会出现上传与下载拼出不同根路径的情况。

### 第二步：PUT 前先构造 parquet 并算 setsum

`upload_parquet` 调 `crate::writer::construct_parquet(log_position, &messages, epoch_micros)` 生成字节缓冲与 setsum，然后才发 PUT。也就是说 setsum 是**内容摘要**，不依赖路径；同一批消息交给两个副本上传会得到相同的 setsum 与相同的路径（复制模式里这正是 `process_quorum_results` 校验一致性的依据）。单区域模式下这份一致性不需要比较，因为只有一个写入目标。

### 第三步：IfNotExist 把覆盖变成冲突

`PutMode::IfNotExist` 让对象存储只在目标不存在时接受写入。若路径已存在，返回 `AlreadyExists` 被翻译成 `LogContentionRetry`，交给上层 `LogWriter` 的重试机制；`Precondition` 也走同一分支。这个设计把「两个写者抢同一个号段」从数据覆盖问题降级成调用方重试问题——字节一旦写成就不会被改。

### 第四步：标脏与上传并发，错误有主次

`futures::future::join(fut1, fut2)` 同时等 PUT 与标脏。若两者都失败，返回的是 PUT 的错误，源码注释解释原因：「Prioritize upload error if it exists, as that's the primary operation」。标脏失败里的 `LogContentionDurable` 被视为可接受——它表示位点已经被别人推进，片段本身仍然有效。这个细节让「标脏失败但上传成功」不会误报成整批写入失败。

### 第五步：下载端拒绝相对位点

`parse_parquet` 内部 `super::checksum_parquet(parquet, true, starting_log_position)` 会返回 `uses_relative_offsets`。puller 传 `None`，于是只有「文件用绝对位点」这一支合法；若文件里是相对偏移，`(None, true)` 分支直接 `Err(Error::internal)`。这是一个刻意的不对称：S3 单区域的片段在构造时写的是位点，复制模式的片段写的是偏移，读法必须跟写法一致。

### 第六步：清单读取走强一致与 ETag

`manifest_load` 里的 `manifest_path` 是 `format!("{prefix}/manifest/MANIFEST")`，GET 时 `GetOptions::new(P0).with_strong_consistency()`。清单没有 ETag 会被判成 `CorruptManifest`，反序列化失败同样判 `CorruptManifest`。非 NotFound 的错误走指数退避，最多三次后返回 `Error::StorageError`。`manifest_head` 用 ETag 做条件检查，是清单发布方乐观并发的基础。

### 第七步：快照读取先查缓存再回源

`s3::snapshot_load` 先看 `snapshot_cache.get(pointer)`：命中直接返回；缓存自身出错只 `tracing::event!` 记一条 ERROR，然后照常回源——缓存故障不能让读请求失败。`uncached_snapshot_load` 最多重试三次，NotFound 直接返回 `Ok(None)`，其他错误按 `ExponentialBackoff::new(throttle.throughput, throttle.headroom)` 退避。快照路径里也有摘要，但那是内容地址，不是 ETag 见证。

### 第八步：路径解析把清单记录变成可读对象

读方从清单拿到 Fragment，其 `path` 是不带前缀的相对路径。`LogReader` 调 puller 的 `read_bytes(path)`，后者内部 `super::read_bytes` 拼 `fragment_path(prefix, path)` 得到完整键；`parse_fragment_path` 再从相对路径里反解出 `FragmentIdentifier`，用于校验与 GC 归类。上传时写入的路径、清单里登记的路径、下载时请求的路径，三者用的是同一个构造函数的输出。

## 一次操作里数据怎么变

一次「上传八个片段然后被另一台机器读回」的链路上，数据形态大致这样变：

| 步 | 位置 | 形态 | 关键动作 |
|---|---|---|---|
| 0 | 内存 | `Vec<Vec<u8>>` 八条消息 | `LogWriter` 攒批完成 |
| 1 | 内存 | `(buffer, setsum)` | `construct_parquet` 编 parquet 并算摘要 |
| 2 | 内存 | `unprefixed_path` | `unprefixed_fragment_path` 生成 `log/Bucket=…/FragmentSeqNo=….parquet` |
| 3 | 对象存储 | `prefix + "/" + unprefixed_path` | `PutOptions::IfNotExist` 写入，绝不覆盖 |
| 4 | 内存 | `UploadResult { path, setsum, num_bytes, successful_regions: [] }` | 与 `mark_dirty` 并发完成 |
| 5 | 清单 | `Fragment { path, setsum, start, limit }` | 写方把相对路径登记进 manifest |
| 6 | 对象存储 | `prefix/manifest/MANIFEST` | 读方 `manifest_load` 强一致 GET，附 ETag |
| 7 | 内存 | `Arc<Vec<u8>>` | puller 按同一相对路径 GET 回字节 |
| 8 | 内存 | `(setsum, records, num_bytes, epoch)` | `parse_parquet(.., None)` 按绝对位点解析 |

最容易看错的是第 2 步与第 5 步：`UploadResult.path` 是**不带前缀**的，清单里也只存这个相对路径；`prefix` 只在真正发 GET/PUT 时才拼上去。这解释了为什么同一个集合换一个前缀（例如 fork 到新集合）时，清单里的片段路径可以原样复用——只要把读方的前缀换掉，字节就去另一个命名空间里找。

第 3 步与第 4 步之间有一处时间重叠：PUT 与 `mark_dirty` 并发，若标脏慢于 PUT，`UploadResult` 要等两者都结束才返回。若标脏返回 `LogContentionDurable`，它被吞掉；若返回别的错误，即使 PUT 成功整次上传也算失败——这样不会出现「字节在存储上、位点却没标脏」的不一致被当作成功。清单读取与快照回源也有类似重叠：命中缓存时清单解析不触发对象存储 GET，未命中时才串行回源，缓存错误被降级为一次回源而不是一次失败。

再看冲突分支怎样改变数据形态。假设两个写者同时拿到同一个 `FragmentSeqNo`，它们会算出**完全相同**的 `unprefixed_path`，也各自构造出字节缓冲；两者的 setsum 可能不同，因为消息内容不同。先到的 PUT 因 `IfNotExist` 成功，后到的拿到 `AlreadyExists`，被翻译成 `LogContentionRetry` 返回给 `LogWriter`。此时对象存储里只有先到者的字节，后到者的字节从未落盘；`mark_dirty` 仍可能对两个写者各调一次，但因为位点相同不会造成重复推进。上层重试时会拿到一个新的号段，重新走第 1 到第 5 步——这就是「冲突不覆盖、重试换号」的完整闭环。

若失败发生在第 4 步的标脏而不是第 3 步的 PUT，形态又不一样：字节已经落在存储上，但 `UploadResult` 不会返回，清单也没有登记它。这个对象成为一个没有清单引用的孤儿片段，只能靠 GC 的宽限期规则回收。源码把这个后果当作可接受的代价——比起让位点错误前进，宁可留下一个暂时没人引用的文件。

## 关键取舍

**IfNotExist 换掉了覆盖写。** 好处是字节一旦落盘就不可变，读方可以放心按路径缓存；代价是重试必须由上层处理，且路径冲突被翻译成 `LogContentionRetry` 而不是静默覆盖。这与 WAL3 整个「不可变片段 + 可变清单」的设计一脉相承。

**相对路径进清单，绝对路径只在 I/O 时拼。** 好处是清单不绑定命名空间，集合前缀变化时条目仍可复用；代价是任何一层忘了拼 `prefix` 就会 GET 到错误路径，所以 `read_bytes`、`snapshot_load`、`manifest_load` 都各自在入口处拼一次。

**绝对位点与相对偏移分属两条实现。** S3 puller 丢掉 `starting_log_position`，复制 reader 传 `Some(...)`。好处是每条路径的语义单一，代价是 `parse_parquet` 必须用 `(Option<LogPosition>, bool)` 的组合做四路判定，任何一边写错都会落到 `Error::internal`。

**缓存错误降级为回源。** `snapshot_load` 遇到缓存错误只记日志继续回源。好处是缓存故障不影响读可用性；代价是缓存层自身的问题只体现在一条 ERROR 日志里，不会反映到请求结果。

## 边界与常见误解

**误解一：以为上传失败后标脏不会执行。** 两者是 `futures::future::join` 并发发起的，上传失败时标脏可能已经发生；代码只是在返回结果时优先报上传错误。

**误解二：以为 `mark_dirty` 的任何错误都会让上传失败。** `Error::LogContentionDurable` 被显式当作成功吞掉，因为它表示位点已被推进，片段本身有效。

**误解三：以为 `S3FragmentPuller` 会把 `starting_log_position` 传给 parquet 解析器。** 它明确丢掉该参数并传 `None`，因为单区域片段存的是绝对位点；传错会触发 `Error::internal`。

**误解四：以为清单里存的是完整 S3 路径。** `UploadResult.path` 与 `Fragment.path` 都是不带前缀的相对路径，`prefix` 只在发请求时由各层自己拼上。

**误解五：以为快照缓存出错会让读请求失败。** 不会，只记一条 `name = "cache error"` 的 ERROR 事件，随后照常回源解析快照。

**误解六：以为 `PutMode::IfNotExist` 遇到已存在路径会覆盖。** 它转成 `LogContentionRetry` 让上层重试；`PermissionDenied` 才是立即失败且不重试的那一类。

**误解七：以为 `S3FragmentPuller` 的构造参数 `LogReaderOptions` 会控制片段 GET 的退避。** 它被写成 `_` 直接丢弃，片段 GET 只在 `read_bytes` 里发一次 P0 请求；退避发生在清单与快照读取层，由 `ManifestReader.options.throttle` 驱动。

**误解八：以为 `mark_dirty` 失败就一定没有字节落盘。** PUT 与标脏是并发的；若标脏返回非 `LogContentionDurable` 的错误，整次上传报错，但字节可能已经在对象存储里，成为一个没有清单引用的孤儿片段，等 GC 回收。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/interfaces/s3/fragment_uploader.rs` | `S3FragmentUploader` | 并发 PUT 与标脏，单区域上传器 |
| `rust/wal3/src/interfaces/s3/fragment_puller.rs` | `S3FragmentPuller` | GET 字节并按绝对位点解析 parquet |
| `rust/wal3/src/interfaces/s3/manifest_reader.rs` | `ManifestReader` | 强一致读清单、ETag 见证、快照加载 |
| `rust/wal3/src/interfaces/s3/mod.rs` | `create_s3_factories` | 一次配齐片段上传器、下载器与清单读者 |
| `rust/wal3/src/interfaces/batch_manager.rs` | `upload_parquet` | 构造 parquet、IfNotExist 写入与退避重试 |
| `rust/wal3/src/lib.rs` | `unprefixed_fragment_path` | 两种号型的唯一路径构造 |
| `rust/wal3/src/manifest.rs` | `manifest_path` | 固定清单路径 `manifest/MANIFEST` |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/interfaces/s3/` 下上传器、下载器与清单读取器的实现出处。
- [Chroma 官方文档](https://docs.trychroma.com/)：WAL3 在整体架构中的位置与对象存储日志的设计背景。
- [Apache Parquet 官方文档](https://parquet.apache.org/docs/)：片段文件的列式格式背景，对应 `construct_parquet` 与解析路径。

## 与主核 / AI 的关系

这条短链展示了对象存储优先的系统如何把「唯一性」做成路径而不是锁。主核 WAL 靠页号与 LSN 在共享内存里定序，Chroma 靠 `FragmentSeqNo` / `Uuid` 编码进文件名，再用 `IfNotExist` 把冲突交给调用方重试。对 agent 工程有三条启示。

其一，**把不可变对象的身份写进键**，读方拿到清单记录就能定位，不需要额外的目录服务。其二，**并发的两个副作用要显式定主次**：PUT 与标脏同发，错误优先级写死在代码里，排障时才能判断哪一步才是根因。其三，**缓存故障降级为回源**是可用的容错策略，但必须配一条可检索的 ERROR 日志，否则缓存层的退化会完全隐形。
