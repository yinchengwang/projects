---
project: chroma
feature: storage-s3-object-backends
title: Storage 与 S3Storage：统一访问门面之上，键命名与对象语义仍然独立
page_type: feature
schema_version: 2
refs:
  - path: rust/storage/src/lib.rs
    symbols: [Storage, StorageError, PutMode, GetOptions, ETag]
  - path: rust/storage/src/s3.rs
    symbols: [S3Storage, DeletedObjects, confirm_same, get_object_error_to_storage_error]
  - path: rust/storage/src/object_storage.rs
    symbols: [ObjectStorage, ObjectStorageProvider, UpdateVersion, is_oneshot_upload, multipart_get, HttpClientWrapper]
  - path: rust/storage/src/config.rs
    symbols: [S3StorageConfig, ObjectStorageConfig, LocalStorageConfig, AdmissionControlledS3StorageConfig]
---

# Storage 与 S3Storage：统一访问门面之上，键命名与对象语义仍然独立

## 先讲个场景

WAL3 写日志片段，块管理写根块，索引提供者写多个文件，它们都需要读、写和列出对象。要是每个组件都直接拿 S3 客户端，换成测试目录、另一种对象服务或准入包装，就得一套套改调用。仓库的 Rust 存储模块给出一个统一 `Storage` 入口，让组件继续调相同的 `get`、`put_bytes`、`list_prefix` 等方法。对象放在哪里、本地有没有同一路径、上传要开多少连接，仍是另一层问题。

选题把这处写作 `ObjectStorage` 与 `S3Storage` 常并称选题中的两个实现，但其实是不同的类。回源码后要纠正：`rust/storage/src/lib.rs` 里用的是 `Storage` 具名枚举，分支还有 `LocalStorage` 和 `AdmissionControlledS3Storage`。`S3Storage` 用 AWS SDK 调桶和键；`object_storage.rs` 的同名类型则用 `object_store`。它才是这一存储 crate 中从环境构建 GCS 客户端的适配器，不是 GCS 的通用声明式接口。不同后端在门面上给出相似读写结果，但条件写、流上传、拷贝改名与错误映射不是逐方法完全同构。

<figure class="wiki-viz" data-viz="chroma-storage-s3-access" data-kind="struct-layout" data-title="三个字段层：统一访问、AWS 客户端与 object_store 适配"></figure>

## 一句话职责

`Storage` 包装存储变体、在分派入口统一常用读写结果与错误类型；`S3Storage` 用 AWS SDK 对配置的桶完成对象操作。`ObjectStorage` 以 `object_store` 承接同类键访问，本地和准入则是其他变体。路径的命名留给 WAL3、块管理和索引等上层，本存储层不擅自推出一套共享目录规范。

## 机制是什么

### 门面只分派，不规定所有后端行为相同

`Storage` 的 `get`、`get_with_e_tag`、`put_bytes`、`delete` 等按枚举分支调用各后端。`Storage::get` 对 S3 和包装器会传递 `GetOptions`，但 S3 分支使用自带的读取入口，本地分支只接 key。不能让读者以为同一套优先级、强一致性和事后的刷新策略已在所有后端实施相同保证。`result` 里的字节和可选 `ETag` 是接口可以共同表达的形状；在 S3 `get_with_e_tag` 可能没有 ETag，调用者必须按 `Option` 处理，而不是至少有一个字符串的比较保证。

`S3Storage` 的 `bucket: String` 是可复制的桶名，`client` 是 AWS SDK 句柄，另外有上传分片、下载分片和指标字段。S3 的 `copy_object` 明确把桶放在 `.bucket(self.bucket)`，源键来源以 `format!("{}/{}", self.bucket, src_key)` 构造 `copy_source`，目标键由单独的 `.key(dst_key)` 指定。读删列举则按桶和 key 或 prefix 分别设置。这些源码动作说明桶与对象名在不同参数上进入 API，不是把顶层 `Storage` 对象序列化成一个统一的路径结构。

上层例如 WAL3 会把一个前缀传给 `create_s3_factories`，然后由片段路径或快照路径完成拼接。段文件、清单和索引片段在存储里都只是键值对象，布置规则如 `/log/`、`manifest/` 等属于各模块的路径函数。因此，换后端要保持的是已有键字符串和读写条件的含义；不意味着换存储时会重排整个集合布局。首图以短键结构展示这个边界，不表示所有键强制分属同一棵有目录对象的树。

### 小对象一次提交，大对象走分片也有前提

`S3Storage::put_stream` 依据 `is_oneshot_upload(total_size_bytes)` 选择收集后单次提交，或边走边拼出分片。单次分支用 `collect_stream` 按声明的总字节检查；读完后实际不等就被拒绝。大流分支不把整个流缓存在内存，但其 `multipart_upload_stream_inner` 按片装填 `part_buf`，按 parts 顺序请求上传。流块比一片剩余空间更大时留下 `leftover`，下一片先用它。流实际比声明短会返回错；超过声明或读尽后还有非空尾也要失败。失败后代码会尝试 `abort_multipart_upload`，清理失败另行忽略但不掩盖原错误。

这是 `S3Storage` 能从输入流逐片上传的真实路径。`ObjectStorage::put_stream` 并不是接受这些参数的同源实现；统一 `Storage::put_stream` 分派给 Object 变体时直接返回 `NotImplemented`。同样，`ObjectStorage::put` 从内存 `Bytes` 切分片，上传条件的另一套判断在 `is_oneshot_upload(total_size_bytes, options)`：小对象，或条件写种类 `IfMatch`、`IfNotExist`，走 `oneshot_put`；其他大普通对象走 `multipart_put`。GCS 的条件 multipart 限制写进源码注释。即便都叫 multipart，也须区分对象库的完整上传句柄与 Chroma 自己逐次发起上传的 AWS 分支。

<figure class="wiki-viz" data-viz="chroma-storage-backends-branch" data-kind="flow-chart" data-title="同名的读写操作：对象大小、操作种类和适配分支各不相同"></figure>

### 键前缀的匹配和返回值的处理

`S3Storage::list_prefix` 先设 `list_objects_v2` 的桶、1000 条分页以及 `.prefix(prefix)`，再由 `.into_paginator()` 取得所有页。它是拿到对象的完整键列表，而不是列出桶的策略或路径层级。`ObjectStorage::list_prefix` 的底层 `list` 也会逐页迭代成 `meta.location.to_string()`。空串不是“本层没前缀”的魔法特殊值，S3 逻辑会把空字符串传作.list 的前缀；返回与输入前缀匹配的对象名 nécess。路径中的 `/` 只是合法字符，匹配的是字符串，不能用此结果证明存在代表父目录的对象。

第二图按同一桶的五条短键演示前缀选择。目录层、顶层文件与子前缀都只是键的结构示意。前缀 `col-b/log` 不一定有任何命中，按列表语义只是空数组。真实 s3 实现对于一次列表内部的错误响应和外部传输错误，或分页终点，走流迭代的错误处理；没有为这些情况返回局部成功表。另要注意 `ByteStorage` 类型只是 handle，逻辑桶名的实际创建属于配置工厂或服务运维。

<figure class="wiki-viz" data-viz="chroma-storage-prefix-tree" data-kind="tree-ops" data-title="沿 call 的前缀列举：返回匹配键，不返回不存在的目录或另一个前缀"></figure>

## 数据结构长什么样

### Storage 枚举和每个变体保存的是不同句柄

`Storage` 在枚举中分别塞入 `S3(s3::S3Storage)`、`Object(object_storage::ObjectStorage)`、`Local(local::LocalStorage)` 和 `AdmissionControlledS3(admissioncontrolleds3::AdmissionControlledS3Storage)`。它是编译期区分后端的包装类型；底层实际 trait 对象藏在 Object 的字段里，也藏在准入包里的 `ACStorageProvider`。几类字段不是共享的固定结构，各自在 enum match 分支中被访问。该文件不定义称作 `Storage trait` 的 Rust 抽象，前端层也不能凭扩展名 `.rs` 猜方法签名。

`S3Storage` 的字段可以有 `bucket: String`、`client: aws_sdk_s3::Client`、`upload_part_size_bytes`、`download_part_size_bytes` 和 `metrics: StorageMetrics`。`S3StorageConfig` 的配置默认大小分别是上传 5 MiB 与下载 8 MiB，不应当被当作 Rust 结构体字节宽度。同名调用可共同拿着 `Arc` 或 clone 出的 `Storage`；桶名复制与客户端克隆并不把各后端的内存实现统一成同尺寸。对图中字段只讲归属及用途，不把逻辑引用的大小当磁盘格式，也没有源代码给出的 ABI 布局可计算。

### 包装类型、请求数据与回执均分离

`PutOptions` 有 `mode`、`priority`、可选 `cmek`，Set 的方法有 `with_mode`、`with_priority`、`with_cmek`。`PutMode` 是 `IfMatch(ETag)`、`IfNotExist`、`Upsert` 三个分支，而不是三个布尔值组成的参数表。带 ETag 的方式把比较对象放在变体里。`GetOptions` 由优先级、`requires_strong_consistency` 和 `request_parallelism` 构成，`with_strong_consistency` 或 `with_parallelism` 选择；装配后再传给支持它的层。`DeleteOptions` 主要是优先级的载体。对于可忽略选项的后端，同一个参数表不足以证明一致性等语义一致。

`ObjectStorage` 存 `bucket`、`store: Arc<dyn ObjectStore>`、上传与下载的 part size 以及 metrics。`new` 拒绝任一分片尺寸为 0。配置工厂用 `GoogleCloudStorageBuilder::from_env`，连桶名、重试数量与总重试时长一起构建。它还有一个 `UpdateVersion { e_tag, version }` 序列化后得到的 ETag 表达。`S3Storage` 则是从 SDK 返回的首尾或响应元数据提取字符串 ETag。两者的实现细节不同，但上层读 `ETag(pub String)` 即可；业务若比较版本，要知道构造它的是哪一个后端的元信息。

### 同一项删除结果在两层上用法不同

### 枚举字段和配置不能混为磁盘布局

`Storage` 的四个变体分别保存对应后端的具名对象；显式分派后才会调用其方法。因此它们与其他 Rust 结构体一样有运行时对象布局，但不能把 `S3Storage` 的配置数值当成 ABI 字节宽，也不能假设 S3 与对象库有同样的内在存储宽度。图以字段归属而不是内存偏移解释运行时保存什么。

`DeletedObjects { deleted, errors }` 从 `s3.rs` 共用导出。S3 `delete_many` 向一个批量删除请求提交对象标识符表，再把响应里的 `deleted` 与 `errors` 分装。Object 的批量实现是并发 `buffer_unordered(32)` 的单对象删除，每个成功 key 与每条失败写到同名的两个数组。多个对象并不意味着一次原子事务，也不能从 `Ok(DeletedObjects)` 推成“这条请求整体删除成功”。调用方还要逐个看 `errors`。AWS 批删除中 NotFound 与 SlowDown 也有成组的错误表示。`Storage::delete_many` 保留这种回执；并非用一个裸整数掩盖。

## 怎么实现的

### 从键调用到请求：两种客户端不同的接线

在 AWS 分支，`S3Storage::get`、head、上传、删除和列出等调用经过 `aws_sdk_s3` 的操作构造器。`get_with_e_tag` 从对象读响应取内容与版本；`get` 为部分上层接口把内容包装成 `Arc<Vec<u8>>`。读取错误经 `get_object_error_to_storage_error` 映射：NoSuchKey 变 NotFound，SlowDown 变 Backoff，AccessDenied 变 PermissionDenied，另有 InvalidObjectState 走 Generic。调用方拿统一的 Result 之后还可以匹配具体变体；泛化的错误应答并没有解释任何对象的字节状态。源码文件头把此适配称为简单键值存储，也指出早期就是取整文件，流式读索引并非这里已完成的默认行 8。

Object 分支使用对象库提供的 `get_opts` 或 `put_opts`。对象库 `Error` 的 NotFound、AlreadyExists、Precondition 等映射到对应 `StorageError`；服务端具体错误链中的存储名和文本用于判断哪些 GCS 错误应返回 `Backoff`。其 HTTP wrapper 在客户配置时，对 `Cmek::Gcp(resource)` 去掉请求 extensions 里的值后写入 `GCP_CMEK_HEADER`。条件普通上传由 `PutMode` 转成对象库 `PutOptions.mode`，而 multipart stub 只装配分片和 CMEK 等扩展，不能据此补出已应用的条件写。两者之间的差别恰恰要求调用者按真实能力选择路径。

### 分片读取的是对象大小，和文件结构无关

`ObjectStorage::partition(total_size, chunk_size)` 把总尺寸按片切为若干左闭右开范围，最后一段到总长。多段 `multipart_get` 先 `head` 取得对象大小，再给缓冲区逐片映射到 `GetRange::Bounded`；回包长度与预定不同会被判错。任务并发数等于片数，随后要求全部请求成功再交给调用者，并一起保留元数据的版本。这个并行选项来自 `GetOptions.request_parallelism`，否则走 `oneshot_get`。反过来，`get_opts` 中的还送来的参数不一定跨分支透传；例如 `oneshot_get` 使用 Default 的对象库请求参数，不能将一致性选项的发送自动推断为已支持。

`s3.rs` 的分片上传按循环逐次发出请求，没有把零件统一改成无限并发，有的还会按重试令牌桶和 SDK 自身策略重复发；ObjectStorage 分片并行、SDK 重试和准入层限流是不同层。下文准入数也与这里的“有多少片”不同。块数据被读回后落在内存缓冲或字节流，随后交给调用方。只有共同入口和结果格式的一小部分收敛，矢量的分段结构并未被存储适配层重写成对象列表。两者的对象大小与上传下载设定不能拿来声称同一指数的读取延迟或带宽。

### 条件和改名不能靠后端名字带过

`S3Storage::confirm_same` 发 head 请求，与现返回的 ETag 精确比较。`ObjectStorage::confirm_same` 同样按 head 元数据与给定 ETag 比对，但它得到的是 `UpdateVersion` 转换后的字符串。顶层 `Storage::confirm_same` 把 `Ok(true)` 定义为确定相同，`Ok(false)` 则可能是对象仍在但不能确认，传输问题走 `Err`。调用方不能笼统地把 false 当成对象不存在。即便读到了相等的响应，也要结合请求是否真要求强一致、何时重新确认来判断其操作意义。

`ObjectStorage::rename` 调的是对象库的抽象方法；AWS 显式写成 `copy` 再 `delete` 原键。顺序可见：copy 成功之后若删除旧对象失败，原对象还在，而新副本已在；函数返错后可能两份都在。`AdmissionControlledS3` 在统一门面里对 `rename` 返回 `NotImplemented`，另有局部包装器提供的路径，不应混为所有门面方法都能互换。`confirm_same` 的单头检查并未许诺把源、目标两个位置变成原子的跨对象事务。

## 一次操作里数据怎么变

假设调用者已有内存中的字节和由上层拼好的键。`Storage::put_bytes` 分支后，S3 按大小把数据交给单次或分片上传，Object 按大小及条件写建设请求，Local 写本地文件。`put_file` 的本地文件作为来源，在后端读回后写为对象。**这些接口改变的是指定键的对象内容或元数据**，不自动追加某条集合版本或清理另一个对象。

成功的 put 返回 `Option<ETag>`。`PutMode::Upsert` 可以覆盖同名键，IfNotExist 与 IfMatch 让服务端检查存在性或版本失败条件；失败不应被调用方写成成功的覆盖历史。每条旧快照和其他键仍保留原内容，直到上层索引发布或回收流程改引用。若分区上传到中途报错，代码尝试中止这次上传，失败的中止不覆盖原错误；HEAD 和 LIST 只读不改变对象内容。

对外读取从键找回字节和可选 ETag；空对象、列表返回空、对象不存在必须各自表达，不能把空值当同一种状态。读到的内容以响应快照为准，并不把同一对象的名字转成一个不可变的集合版本号。上层错误处理可按 `NotFound`、`Precondition`、`Backoff` 或权限问题分出逻辑，再通知自己的重试者；这里的存储层不自动补写业务状态。

在例子里，先对键 alpha 写内容 A，再写内容 B。上层描述的版本序列先记为指向 A，随后写新描述指向 B；两次对象写入都不触碰另一份记录的版本或 alpha 所含的字节。该动作不需要调用删除，没有把先前的 A 变成日志段，也没有自动升级快照。前端可能用条件写拒绝已过时的描述更新，但请求是否进到对象层、读到什么错误，必须在对应分支检查，不能由写入例子的成功路径外推。

一次读请求先确定目标桶与键。对强一致选项敏感的调用还要检查后端有没有把它送抵服务，否则返回快照的保证要另行判断。对批量删除，即使是 `Ok` 也要用 `deleted` 和 `errors` 数组查回执；直接丢掉逐项错误会得出比实现更高的完成度。最后的业务结果仍归 caller：它根据对象值、错误和所选版本决定是否使下一步可见。

## 关键取舍

把适配集中到 `Storage` 和显式错误码，上层能写一套本地测试与对象存储重型路径，排障时也仍能看到统一命名。代价是门面不能抹除每个后端不同的事实：同一入口上的 不同分支可接受的选项有差别，至少  `put_stream` 在 Object 变体返回 NotImplemented；S3 的显式复制删键与 GCS 库提供的原语不能合并成必然无中间态的 rename。很多条件与性能开关往往是参数，而不是全局承诺。给出新用途时宁可缩小调用面，也不把某个分支的默认做到所有枚举。

选择分片或整对象缓冲发生在存储层内，目的是可用能力适配，而非替业务寻找分段元和边界。分流大小、并行与 S3/Rust 结构体自身无关；分段文件内容和段引用关系仍由上层负责。统一的接口使换后端少改业务调用，但测试仍要分别核对错误类型、桶名和 key 行为，以及后端的条件操作是否实现。属于库内部贡献的取舍是保留后端特有能力，并明说未实现，不把上层的业务简单写成“所有操作等价”。

## 边界与常见误解

- **两条“对等”线并非一套实现。** `Storage` 是具名枚举，`S3Storage` 走 AWS SDK，`ObjectStorage` 适配 `object_store`；本地和准入是额外分支。源码没有在 `lib.rs` 定义修改全部后端即可自动处理语义的 trait。换一个变体需要编译上的分支和生产 wiring，不能宣称零改动热切换。
- **键规则没有在底层统一收口。** 桶名和对象 key 是不同实参，目录是键中斜线带来的命名惯例。不能把 manifest、段或索引的大范围存储格式套给全部调用；各上层要自己打出完整键。对列表也不是递归遍历文件夹；page 的继续由分页器或流完成，不应称一次函数总是只列一千键。
- **条件和流能力有分支缺口。** `PutMode::IfMatch` 或 `IfNotExist` 在 Object 让其走 oneshot 分支，之后对象库是否支持这些模式仍取决于实际后端与 SDK；普通 multipart 分支不因 `PutOptions` 出现在签名里就有同样的条件写保证。同理，S3 读取代理的 raw 版本可能没有 ETag，`confirm_same` 的 false 也不是离线授权。
- **错误码、对象本体和业务处理分开。** `Backoff` 是可识别信号，不是自动完成重试的保证；`DeletedObjects` 的 errors 即使外层 Ok 仍要检查。S3 的配置在桶已经由运维预置时还要求创建桶权限，源码测试 help 的“public default”说明不是为所有生产部署写出一个自动安全政策。下文准入是存储入口内的容量和调度策略，不能把它当作多租户网络隔离、每后端事务一致性或任意键格式校验。

## 源码落点

- [存储门面](<D:/opensource-repos/vector/chroma/rust/storage/src/lib.rs>)：`Storage` 的分派、`PutMode`、`GetOptions`、`ETag` 和各方法具体可用性。
- [AWS 适配](<D:/opensource-repos/vector/chroma/rust/storage/src/s3.rs>)：`S3Storage`、`DeletedObjects`、逐片流上传、错误映射、`rename` 的复制删除顺序及 SDK 列举。
- [对象库适配](<D:/opensource-repos/vector/chroma/rust/storage/src/object_storage.rs>)：`ObjectStorage`、`ObjectStorageProvider::GCS`、`partition`、本地 `UpdateVersion` 与 `Buffer_unordered` 的读取实现。
- [配置](<D:/opensource-repos/vector/chroma/rust/storage/src/config.rs>)：默认桶、上传与下载分片数值、GCS 的包装配置及本地根目录。具体上层路径仍归 WAL3 和索引提供者；读写参数在调用处形成。

## 参考

- [Chroma 的存储 crate](<https://github.com/chroma-core/chroma/tree/main/rust/storage>)：`lib.rs`、`s3.rs` 与 `object_storage.rs` 的上游源码；本页对照当前检出的实现，不以议题标题推断条件写语义。
- [Chroma 的 S3 SDK 适配](<https://github.com/chroma-core/chroma/blob/main/rust/storage/src/s3.rs>)：`S3Storage` 的原生操作、分片上传与错误翻译；具体位置随版本变化，以函数名检索。 [对象库适配](<D:/opensource-repos/vector/chroma/rust/storage/src/object_storage.rs>)则对照 `multipart_get`、条件写分支与 GCS 错误判定，示例键和尺寸仅作讲解。

## 与主核 / AI 的关系

Chroma 的向量数据库把对象位置留给外部存储，业务搜索算法仍要能把读回字节解释成段或索引。主核的本地页文件与缓冲主要处理页的局部读写；这里讲的对象键和版本条件给多层数据布置提供共同 I/O 门面，不能把相似命名误认作主核已完全实现同一存储框架。对 AI 工程而言，换一个对象存储提供商不会自动提升向量召回或模型能力，相关影响是重试、条件提交与字节可用性的可靠性边界；上层降级、重试预算和版本回收仍需自己明示。
