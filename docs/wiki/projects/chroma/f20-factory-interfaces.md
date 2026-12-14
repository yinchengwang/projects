---
project: chroma
feature: factory-interfaces
title: FragmentManager 与 ManifestManager 工厂接口：把存储后端变成可替换的参数
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/interfaces/mod.rs
    symbols: [FragmentManagerFactory, ManifestManagerFactory, FragmentPointer, FragmentPublisher, FragmentConsumer, ManifestPublisher, ManifestConsumer, FaultInjectingFragmentManagerFactory, FragmentUploadFault]
  - path: rust/wal3/src/interfaces/s3/mod.rs
    symbols: [create_s3_factories, S3FragmentManagerFactory, S3ManifestManagerFactory]
  - path: rust/wal3/src/interfaces/repl/mod.rs
    symbols: [create_repl_factories, ReplicatedFragmentManagerFactory, ReplicatedManifestManagerFactory, StorageWrapper]
  - path: rust/wal3/src/interfaces/batch_manager.rs
    symbols: [BatchManager, FragmentPin]
  - path: rust/wal3/src/writer.rs
    symbols: [LogWriter, make_publisher, make_consumer]
  - path: rust/wal3/src/reader.rs
    symbols: [LogReader, make_consumer]
---

# FragmentManager 与 ManifestManager 工厂接口：把存储后端变成可替换的参数

## 先讲个场景

你要给 WAL3 写一组单元测试：验证「上传失败时清单不应该发布」「读方只认清单里登记过的片段」「同一条日志在三个副本里只能算一次」。这些判定逻辑都在 `LogWriter` 和 `LogReader` 里，但它们天生抱着对象存储：写要 PUT parquet、读要 GET 清单、发布要改 ETag。若把 `Storage` 直接焊死在结构体字段上，测试就必须起一个真的 S3 兼容服务，或者往代码里塞一堆条件编译的假分支。

Chroma 的解法不是给测试开后门，而是把「怎么拿到管理器」这件事本身变成接口。`LogWriter` 与 `LogReader` 都不持有具体的 S3 客户端，而是持有一对工厂：一个负责片段的发布与读取，一个负责清单的初始化、发布与读取。生产环境把 `create_s3_factories` 造出的 S3 工厂传进去；复制部署把 `create_repl_factories` 造出的多副本工厂传进去；测试则可以传一个只做记账的 `RecordingFactory` 或被 `FaultInjectingFragmentManagerFactory` 包一层的假工厂。被测代码的每一行都不需要知道后端是谁。

这里有一个容易被忽略的事实：`FragmentManagerFactory` 这个名字并不产出某个叫 FragmentManager 的对象。它产出的是三种角色——`Publisher`、`Consumer`、`Uploader`——加一个 `preferred_storage` 与一份写选项。`ManifestManagerFactory` 同样产出 `Publisher` 与 `Consumer`。所谓「管理器工厂」其实是「一组相关对象的装配点」，理解这一点才能解释为什么测试注入假存储时不用改生产代码：生产代码只跟装配点的输出类型打交道。

<figure class="wiki-viz" data-viz="chroma-fm-slots" data-kind="space-scale" data-title="两组工厂接口的关联类型与方法槽位：四个加五个 vs 三个加三个"></figure>

## 一句话职责

`FragmentManagerFactory` 用四个关联类型（`FragmentPointer`、`Publisher`、`Consumer`、`Uploader`）和五个方法把片段侧的对象装配集中到一处，`ManifestManagerFactory` 用三个关联类型和三个方法做同样的事；上层 `LogWriter`、`LogReader`、GC 只依赖这两个 trait，于是 S3 单区域与多副本 Spanner 两套实现可以互换，测试也能注入只记账或故意故障的假工厂。

## 机制是什么

### 两个 trait 的分工边界

`interfaces/mod.rs` 把工厂分成两组的依据不是「谁访问存储」，而是「写的是不可变片段还是可变的清单指针」。片段一旦上传就不再改动，所以片段侧需要的是**生产新对象**（`make_publisher`）、**读取既有对象**（`make_consumer`）和**单独上传**（`make_fragment_uploader`）；清单会被反复追加、压缩成快照、应用垃圾文件，所以清单侧需要的是**初始化**（`init_manifest`）、**打开可写句柄**（`open_publisher`）和**打开只读句柄**（`make_consumer`）。

`FragmentManagerFactory` 的五个方法里，`make_publisher` 返回 `Publisher`，`make_consumer` 返回 `Consumer`，`make_fragment_uploader` 返回 `Uploader`，`preferred_storage` 返回 `Storage`，`write_options` 返回 `LogWriterOptions`。注意 `make_fragment_uploader` 与 `make_publisher` 并不重复：前者给 GC 之类的流程单独上传一份对象，后者把上传器装进 `BatchManager` 参与攒批。测试里的 `RecordingFactory` 就靠返回的 `RecordingUploader` 数 `upload_attempts`，验证故障注入真的短路了上传。

`ManifestManagerFactory` 只有三个方法：`init_manifest(&Manifest)` 做一次性建库，`open_publisher()` 给出可写句柄，`make_consumer()` 给出只读句柄。它没有 `preferred_storage`——清单的位置由实现自己决定，S3 实现用对象存储路径，复制实现用 Spanner 表和一个 `log_id`。

### 关联类型决定了整个类型链的风格

`type FragmentPointer: FragmentPointer` 这条约束让工厂自己选择片段编号方式。trait 本身要求候选类型实现 `try_create`、`identifier`、`fragment_start`、`bootstrap` 四个方法。仓里有两个实现：二元组 `(FragmentSeqNo, LogPosition)` 与 `FragmentUuid`。前者的 `try_create` 只在 `FragmentIdentifier::SeqNo` 时返回 `Some`，`fragment_start` 给出位点；后者只在 `Uuid` 时返回 `Some`，`fragment_start` 留默认 `None`，`bootstrap` 直接生成一个新 UUID。

这个选择往下传导得很深：`BatchManager<FP, U>` 的第一个类型参数是工厂的 `FragmentPointer`，`ManifestPublisher<FP>`、`ManifestConsumer<FP>`、`FragmentUploader<FP>` 全都带同一个参数。换句话说，一个工厂的关联类型一旦选定，写路径上「先占号再上传再发布」的整条链就都被钉成了同一种编号风格。S3 单区域用 SeqNo 配位点，复制模式用 UUID，两条路径不能混用——这正是 `S3FragmentManagerFactory` 与 `ReplicatedFragmentManagerFactory` 各自的 `type FragmentPointer` 不同的原因。

### 三、四类角色各自的契约有多宽

`FragmentPublisher` 是里面最宽的接口：它包含 `acquire_fragment_pin`、`push_work`、`take_work`、`finish_write`、`wait_for_writable`、`until_next_time`、`upload_parquet`、`read_json_file`、两个存储查询、一对 `shutdown_prepare` / `shutdown_finish`，以及 `write_garbage` 和 `reset_garbage`。`FragmentConsumer` 窄得多，只有 `read_bytes`、`parse_parquet`、`parse_parquet_fast`、`read_fragment`，外加一个有默认实现的 `read_parquet`——默认实现先 `read_bytes` 再 `parse_parquet`，把「取字节」和「解释字节」拆成两步。

`ManifestPublisher` 覆盖发布与维护两条线：`recover`、`manifest_and_witness`、`assign_timestamp`、`publish_fragment`、`garbage_applies_cleanly`、`apply_garbage`、`compute_garbage`、快照与清单的读写、`shutdown`、`destroy`，以及 `load_intrinsic_cursor`。`ManifestConsumer` 则只有 `snapshot_load`、`manifest_head`、`manifest_load`、`update_intrinsic_cursor`、`load_intrinsic_cursor`，另有 `manifest_bounds_and_witness` 与 `scan_partial` 两个带默认实现的便利方法——后者默认返回 `Ok(None)`，表示「这个后端不支持局部扫描」。

### 故障注入是工厂的包装器，不是后端的分支

`FaultInjectingFragmentManagerFactory<F>` 持有一个被包装的工厂 `inner` 和一个可选的 `Arc<dyn FragmentUploadFaultInjector>`。`FragmentUploadFaultInjector` 有两个方法：`fault_for_upload` 给普通上传定故障，`fault_for_replica_upload(replica_idx)` 给第几个副本定故障，默认返回 `None`。故障值只有两种：`Unavailable` 与 `Delay(Duration)`。

这个包装器是「上层不改代码就能注入假行为」的最直接证据：它实现了同一个 `FragmentManagerFactory`，`Publisher` 类型换成 `FaultInjectingFragmentUploader`，其余关联类型直接透传 `inner` 的类型；`make_publisher` 先调 `FragmentManagerFactory::make_publisher(&self.inner)`，再把上传器包一层。`preferred_storage` 与 `write_options` 也是纯转发。单测 `fault_injecting_fragment_manager_factory_short_circuits_uploads` 用 `InjectUnavailable` 造故障，调用 `upload_parquet` 后断言拿到 `tonic::Code::Unavailable`，并断言 `upload_attempts` 仍为零——上传根本没到真实后端。

故障标签也是工厂层定义的常量：`FRAGMENT_UPLOAD_FAULT_LABEL` 是 `wal3.fragment_upload`，`FRAGMENT_UPLOAD_REPLICA_FAULT_LABELS` 是三个硬编码的 `wal3.fragment_upload.0` 到 `.2`，`fragment_upload_replica_fault_label` 按索引取，越界返回 `None`。把标签定义在 trait 所在模块，复制实现就能直接复用，不需要后端自己知道「测试想打哪个副本」。

<figure class="wiki-viz" data-viz="chroma-fm-layers" data-kind="arch-layers" data-title="工厂接口处在装配层：上层 LogWriter/LogReader 只认 trait，下层 S3 与复制两套实现可互换"></figure>

## 数据结构长什么样

### FragmentManagerFactory 的关联类型与方法槽位

| 槽位 | 声明 | 语义 |
|---|---|---|
| `FragmentPointer` | `type FragmentPointer: FragmentPointer` | 片段在清单里的身份与位点表示 |
| `Publisher` | `type Publisher: FragmentPublisher<FragmentPointer = Self::FragmentPointer>` | 攒批、占号、上传、发布的执行体 |
| `Consumer` | `type Consumer: FragmentConsumer` | 读片段字节与解析 parquet |
| `Uploader` | `type Uploader: FragmentUploader<Self::FragmentPointer>` | 脱离攒批流程单独上传 |
| 方法 | `make_publisher` / `make_consumer` / `make_fragment_uploader` | 三个异步构造器 |
| 方法 | `preferred_storage` / `write_options` | 位置偏好与写参数 |

约束写得很紧：`Publisher` 的 `FragmentPointer` 必须等于工厂自己的 `FragmentPointer`，`Uploader` 的泛型参数也是它。所以在编译期就堵死了一类错误——比如让 S3 工厂产出一个用 UUID 编号的发布器，再把它发布给用 SeqNo 编号的清单。

### ManifestManagerFactory 的关联类型与方法槽位

| 槽位 | 声明 | 语义 |
|---|---|---|
| `FragmentPointer` | `type FragmentPointer: FragmentPointer` | 必须与配对片段工厂选同一种编号 |
| `Publisher` | `type Publisher: ManifestPublisher<Self::FragmentPointer>` | 可写清单、快照与垃圾计划 |
| `Consumer` | `type Consumer: ManifestConsumer<Self::FragmentPointer>` | 只读清单与快照 |
| 方法 | `init_manifest` | 首次写入前建清单 |
| 方法 | `open_publisher` / `make_consumer` | 打开写句柄与读句柄 |

注意这里没有 `init_manifest` 的默认实现，也没有「清单已存在就跳过」的语义：S3 实现转调 `ManifestManager::initialize_from_manifest`，复制实现转调 `ManifestManager::init`，各自决定冲突时怎么报错。

### 两套实现的字段对照

| 工厂 | 字段 | 构造入口 |
|---|---|---|
| `S3FragmentManagerFactory` | `write`、`read`、`storage`、`prefix`、`mark_dirty` | `create_s3_factories` |
| `S3ManifestManagerFactory` | `write`、`read`、`storage`、`prefix`、`writer`、`mark_dirty`、`snapshot_cache` | 同上，一次造一对 |
| `ReplicatedFragmentManagerFactory` | `write`、`repl`、`preferred`、`storages`、`read_repair_semaphore`、`fault_injector` | `create_repl_factories` 或 `new` |
| `ReplicatedManifestManagerFactory` | `spanner`、`regions`、`local_region`、`log_id` | 同上，一次造一对 |

两个 `create_*_factories` 都是成对返回的：调用方拿到 `(S3FragmentManagerFactory, S3ManifestManagerFactory)` 或 `(ReplicatedFragmentManagerFactory, ReplicatedManifestManagerFactory)`。这不是语法糖，而是纪律——两份工厂的 `FragmentPointer` 必须匹配，成对构造把「配错号型」的可能性压到了最低。复制版还会 `assert!(preferred < storages.len())` 与 `assert_eq!(regions.len(), storages.len())`，单区域版不需要这些断言，因为它只有一个 `StorageWrapper`。

### Publisher 实际由谁组成

`S3FragmentManagerFactory::make_publisher` 先 `build_fragment_uploader()` 造出 `S3FragmentUploader`，再交给 `BatchManager::new(write.clone(), fragment_uploader)`；复制工厂同理，交给 `BatchManager<FragmentUuid, ReplicatedFragmentUploader>`。所以 `Publisher` 的真正类型是 `BatchManager<FP, U>`，上传器只是它肚子里的一个字段。理解这一点才能明白为什么工厂同时暴露 `make_publisher` 和 `make_fragment_uploader`：GC 需要的是裸上传器，写路径需要的是带攒批与 pin 的发布器。

`FragmentPin` 是发布器侧的世代凭证：它记着 `coordination`、`generation`、`reserved_bytes`，并带着 `#[must_use = "dropping the pin allows its fragment generation to publish"]`。文档注释明确说 pin 是按世代生效的，带 pin 提交的工作加入取 pin 时打开的那个片段世代；丢弃 pin（验证失败或请求取消）会释放它，不需要显式清理调用。

### 上传结果 UploadResult 的四个字段

工厂接口把上传结果统一成 `UploadResult`，它只有四个字段，却同时承载「数据在哪」与「哪些区域真的写成了」两类信息。`path` 是片段最终在对象存储上的路径；`setsum` 是片段内容的摘要，供清单登记与读方校验；`num_bytes` 是字节数，直接进清单做配额与 GC 判定；`successful_regions` 是成功收到片段的区域列表——单区域部署里它是空向量，含义是「所有区域都算成功」，多区域部署里只填真正收到的那些。

这个字段划分是工厂能互换的关键一环：S3 单区域实现 `S3FragmentUploader` 上传完把 `successful_regions` 固定写成空向量；复制实现 `ReplicatedFragmentUploader` 则在仲裁成功后逐个收集成功副本的 `region`。上层 `LogWriter` 只把这四个字段原样搬进 `Fragment` 与 `publish_fragment` 的参数，不需要为两种后端写两套分支。换句话说，工厂接口不只是统一了「怎么拿到对象」，还统一了「对象返回什么」。

<figure class="wiki-viz" data-viz="chroma-fm-sequence" data-kind="sequence-diagram" data-title="从工厂取管理器到上传、读取与故障注入的跨组件时序"></figure>

## 怎么实现的

### 第一步：上层只写泛型边界

`LogWriter` 的声明带有 `FP: FragmentManagerFactory<FragmentPointer = P>` 与 `MP: ManifestManagerFactory<FragmentPointer = P>` 两个约束，构造函数接收的也是工厂实例而不是具体存储。写路径里 `new_fragment_publisher.make_publisher().await?` 拿发布器，`P::bootstrap(first_record_offset)` 造号，然后 `fragment_publisher.upload_parquet(...)` 上传；清单侧走 `new_manifest_publisher.init_manifest(&new_manifest)`。整段代码没有出现 `S3` 字样。

### 第二步：读路径只调两个 `make_consumer`

`LogReader` 在构造时用 `fragment_factory.make_consumer().await?` 与 `manifest_factory.make_consumer().await?` 各取一个只读句柄，再交给 `Self::open`。也就是说，读侧完全没有 `make_publisher`，工厂的写能力对读者不可见——这个接口划分本身就是一层最小权限。测试里想把读者接到假存储，只需要造一对返回假 consumer 的工厂。

### 第三步：成对工厂保证编号一致

`create_s3_factories` 把同一份 `write`、`read`、`storage`、`prefix`、`mark_dirty` 分给两组工厂，只给清单工厂额外塞 `writer` 与 `snapshot_cache`。`create_repl_factories` 把 `write_options` 与 `repl_options` 复制给片段工厂，把 `regions` 与 `spanner`、`log_id` 交给清单工厂，并从 `regions[preferred]` 取出 `local_region`。两份工厂的 `type FragmentPointer` 分别写成同一个具体类型，S3 版是二元组，复制版是 `FragmentUuid`。

### 第四步：故障注入靠关联类型透传

`FaultInjectingFragmentManagerFactory` 的 `type Consumer = <F as FragmentManagerFactory>::Consumer` 与 `type Uploader = <F as FragmentManagerFactory>::Uploader` 完全沿用内层类型，只有 `Publisher` 换成 `FaultInjectingFragmentUploader`。它的 `make_consumer` 直接转发给内层，因此故障只影响上传这条线，读路径不会突然被注入。包装器还提供 `inner()` 与 `into_inner()`，可以在装配层拆开看被包装的是谁。

### 第五步：上传故障按副本索引区分

`fault_for_upload` 与 `fault_for_replica_upload(idx)` 是两个独立方法，后者默认返回 `None`，所以只实现普通故障的注入器不会意外影响复制模式。复制上传器在构造每个副本的 future 时查 `fault_for_replica_upload(idx)`，命中 `Delay` 就 `tokio::time::sleep`，命中 `Unavailable` 就返回 gRPC `Unavailable`；标签用 `fragment_upload_replica_fault_label(idx)` 取不到时回落到字符串 `wal3.fragment_upload.<unknown>`。

### 第六步：测试假工厂只需要实现五个方法

`interfaces/mod.rs` 的测试模块里，`RecordingFactory` 只有 `storage` 和一个 `Arc<AtomicUsize>`；`make_publisher` 调 `BatchManager::new` 并返回，`make_consumer` 返回 `RecordingConsumer`，`make_fragment_uploader` 返回带计数的 `RecordingUploader`，`preferred_storage` 与 `write_options` 各回一行。所有没被用到的 `FragmentConsumer` 方法体都是 `panic!("not used")`——这恰好说明 trait 的方法切分足够细：测试不需要为一个没走到的路径写假实现。

### 第七步：写选项来自工厂而不是全局配置

`write_options()` 让工厂自己决定 `LogWriterOptions`，避免出现「调用方传一份、工厂内部另读一份」的漂移。S3 工厂回 `self.write.clone()`，复制工厂同样回 `self.write.clone()`，故障包装器回 `self.inner.write_options()`。`LogWriter` 在需要节流参数时只问工厂，不改配置就能切换后端行为。

### 第八步：装配层把实现差异收在构造器里

`create_s3_factories` 与 `create_repl_factories` 是仅有的两处「知道具体类型」的公共入口。前者构造的 `S3FragmentManagerFactory::build_fragment_uploader` 只造一个 `StorageWrapper`，region 字面量是 `local`；后者传给 `ReplicatedFragmentUploader` 的是整份 `Arc<Vec<StorageWrapper>>` 和 `preferred` 下标。上层拿到的是同样形状的 trait 对象，不会看到区域列表。

## 一次操作里数据怎么变

以一次「新建日志并写入一批记录」为例，只看工厂这一层发生了什么。

| 步 | 动作 | 片段工厂侧 | 清单工厂侧 |
|---|---|---|---|
| 0 | 装配 | 造出带 `preferred=0`、`storages` 长度为一的 `S3FragmentManagerFactory` | 造出带 `snapshot_cache` 的 `S3ManifestManagerFactory` |
| 1 | `LogWriter` 构造 | 工厂被存成 `new_fragment_publisher` | 工厂被存成 `new_manifest_publisher` |
| 2 | 首条追加 | `make_publisher()` 产出 `BatchManager`，内含 `S3FragmentUploader` | 暂未调用 |
| 3 | 占号 | `P::bootstrap(first_record_offset)` 得到 `(FragmentSeqNo::BEGIN, offset)` | `Manifest::new_empty(writer)` 造空清单 |
| 4 | 上传 | `upload_parquet` 走 `BatchManager` 的上传路径 | 尚未介入 |
| 5 | 建清单 | `UploadResult` 变成 `Fragment`，填进 `initial_offset` 与 `setsum` | `init_manifest(&new_manifest)` 落盘 |
| 6 | 读方接入 | `make_consumer()` 造出 `S3FragmentPuller` | `make_consumer()` 造出 `ManifestReader` |

最值得记的是第 2 步与第 6 步的非对称：写只调片段工厂的 `make_publisher`，读却要把两个工厂的 `make_consumer` 都调一遍。因为读者没有清单就不知道该读哪些片段，而首写者手里本来就有内存中的新清单，可以直接初始化。换成复制工厂时，这张表的行完全不变，只有第 0 步的字段换成 `storages`、`spanner` 和 `log_id`，第 3 步的号型换成 `FragmentUuid`。

故障注入插在第 4 步之前：若工厂被 `FaultInjectingFragmentManagerFactory` 包过一层，`make_publisher` 返回的发布器里的上传器会先查 `fault_for_upload`，命中就返回错误，`upload_attempts` 保持为零。测试因此可以在不碰真实存储的前提下断言「上传失败时没有后续清单动作」。

复制模式在同一张表里的差异集中在第 0 步与第 4 步。第 0 步装配时 `create_repl_factories` 放进工厂的不是单个 `Storage`，而是 `Arc<Vec<StorageWrapper>>` 加 `preferred` 下标与一把限制读修复并发的 `Semaphore`；`repl.regions` 与 `storages` 长度必须相等，否则断言直接失败。第 4 步上传时，`ReplicatedFragmentUploader` 先 `compute_mask()` 得到哪些副本该尝试，再把同一批 `messages` 克隆给每个入选副本，经 `write_quorum` 等法定成功数，最后把成功的区域名填进 `UploadResult.successful_regions`。清单侧的号型也从二元组换成 `FragmentUuid`，但调用顺序一行不改——这正是工厂接口想证明的事：换后端只换最外层构造调用。

第 6 步之后还有一条读方才看得见的差异。`S3ManifestManagerFactory::make_consumer` 造出的 `ManifestReader` 会把 `snapshot_cache` 一起带进去，于是展开快照树时先查缓存；复制工厂的 `make_consumer` 则造出一个连到 Spanner 的 `ManifestManager`，它的清单一致性由数据库事务给出，不需要 ETag 缓存。两条路径对 `LogReader` 暴露的接口完全一样——都是 `ManifestConsumer::manifest_load` 与 `snapshot_load`——所以读者代码里也没有一处 `if s3`。

## 关键取舍

**用关联类型而不是泛型参数传号型。** 工厂写 `type FragmentPointer` 而非 `Factory<P>`，好处是调用方只写一个 `FP: FragmentManagerFactory` 就能同时约束发布器、消费者与上传器；代价是同一个工厂不能服务两种编号风格，想换号型就必须换工厂类型。

**三个构造器而不是一个。** `make_publisher`、`make_consumer`、`make_fragment_uploader` 分开，让 GC 能拿到裸上传器、读者拿不到写能力。代价是 `FragmentManagerFactory` 有五个方法，假工厂必须全实现——测试里那几个 `panic!("not used")` 就是这笔税。

**故障注入做成通用包装器。** 包装器实现同一个 trait，生产装配和测试装配只在最外层差一层 `new(...)`。代价是 `Publisher` 的关联类型变成 `FaultInjectingFragmentUploader`，测试代码的类型标注会变长。

**清单工厂不带 `preferred_storage`。** 清单的位置由后端自己决定，S3 用路径、复制用 Spanner 行。这让复制实现的清单一致性交给数据库事务，而片段一致性仍由仲裁写决定——两种一致性模型被刻意留在两个工厂里，不强行统一。

## 边界与常见误解

**误解一：以为 `FragmentManagerFactory` 会产出一个叫 `FragmentManager` 的对象。** 它一个这样的对象都不产；产出的是 `Publisher`、`Consumer`、`Uploader` 三个角色加一份存储和写选项。名字里的 Manager 指的是「这一组能力的管理入口」，不是具体类型名。

**误解二：以为 `make_fragment_uploader` 和 `make_publisher` 重复。** 前者给 GC 等流程单独上传，后者把上传器装进 `BatchManager` 参与攒批与 pin。测试里的 `RecordingFactory` 正是靠前者数上传次数。

**误解三：以为故障注入要改后端实现。** 不需要。`FaultInjectingFragmentManagerFactory` 在 trait 层包装任意 `F`，`Publisher` 换成带故障的上传器，其余关联类型透传；`fault_for_replica_upload` 还默认返回 `None`，普通故障注入不会影响复制副本。

**误解四：以为两个 `create_*_factories` 只是省了几行样板。** 它们强制两份工厂成对出现且号型一致。手动分别构造 S3 片段工厂与复制清单工厂在类型上就会被 `FP` 与 `MP` 的约束挡住。

**误解五：以为 `FragmentConsumer::read_parquet` 是必须实现的方法。** 它有默认实现，先 `read_bytes` 再 `parse_parquet`；真正必须实现的是后两个。`ManifestConsumer::scan_partial` 同样有默认实现，返回 `Ok(None)` 表示后端不支持局部扫描。

**误解六：以为 `FaultInjectingFragmentManagerFactory` 的 `Consumer` 也会被包一层。** 不会。它的 `type Consumer` 直接取内层类型，`make_consumer` 纯转发；故障只发生在上传这条写路径上。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/interfaces/mod.rs` | `FragmentManagerFactory` | 四关联类型与五方法的片段侧装配契约 |
| `rust/wal3/src/interfaces/mod.rs` | `ManifestManagerFactory` | 三关联类型与三方法的清单侧装配契约 |
| `rust/wal3/src/interfaces/mod.rs` | `FragmentPointer` | 号型约束与两种实现 |
| `rust/wal3/src/interfaces/mod.rs` | `FragmentPublisher` | 最宽的写侧角色契约 |
| `rust/wal3/src/interfaces/mod.rs` | `FragmentConsumer` | 读侧契约与 `read_parquet` 默认实现 |
| `rust/wal3/src/interfaces/mod.rs` | `FaultInjectingFragmentManagerFactory` | 测试故障注入的通用包装器 |
| `rust/wal3/src/interfaces/s3/mod.rs` | `create_s3_factories` | 单区域实现的一次性成对装配 |
| `rust/wal3/src/interfaces/repl/mod.rs` | `create_repl_factories` | 复制实现的成对装配与断言 |
| `rust/wal3/src/interfaces/batch_manager.rs` | `FragmentPin` | 按世代生效的片段预留凭证 |
| `rust/wal3/src/writer.rs` | `LogWriter` | 只依赖工厂 trait 的写路径 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/interfaces/` 下两个工厂 trait、S3 与 repl 两套实现的出处。
- [Rust 官方文档：关联类型](https://doc.rust-lang.org/book/ch19-03-advanced-traits.html)：关联类型如何把多个关联类型绑在同一实现上，对应 `FragmentPointer` 的强约束。
- [Chroma 官方文档](https://docs.trychroma.com/)：WAL3 在整体架构中的位置与对象存储日志的设计背景。

## 与主核 / AI 的关系

这组工厂接口是「依赖倒置」在存储层的教科书式落地：上层算法只认抽象装配点，后端差异被压到两个构造器里。对主核与 agent 工程有三条可迁移的经验。

其一，**把可替换性做成类型约束而不是配置开关**。主核的 WAL 与 buffer pool 靠目录层级与配置选择实现，切换存储往往要改配置并重启；Chroma 的工厂在编译期就固定了号型与角色，配错后端是类型错误而不是运行期异常。Agent 系统若要支持多后端，接口应当先把「哪几样东西必须成套出现」写进类型。

其二，**测试注入点要放在装配层而非业务层**。`FaultInjectingFragmentManagerFactory` 让故障成为工厂的一个包装，被测代码一行不改；这比在业务函数里写 `if cfg!(test)` 干净得多，也让故障场景能进生产灰度验证。

其三，**最小权限要体现在接口划分上**。读者只能拿到 `make_consumer` 的结果，`ManifestConsumer` 根本没有发布方法。给 agent 设计工具接口时，读工具与写工具应当由不同的工厂方法产出，而不是一个大对象上挂满能力再靠约定不使用。
