---
project: lancedb
feature: mirrored-object-store-write-mirror
title: 镜像对象存储与写镜像
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/io/object_store.rs
    symbols: [MirroringObjectStore, MirroringObjectStoreWrapper, MirroringUpload, PrimaryOnly, WrappingObjectStore, primary_only, test_e2e, test_copy_when_source_is_missing_from_secondary]
  - path: rust/lancedb/src/database/listing.rs
    symbols: [ListingDatabase, MIRRORED_STORE, connect_with_options, connect_manifest_enabled_namespace_database, prepare_namespace_root, create_table, open_table, drop_tables, store_wrapper]
  - path: rust/lancedb/src/table.rs
    symbols: [NativeTable, create, create_from_namespace, open_with_params, dataset]
---

# 镜像对象存储与写镜像

## 先讲个场景

团队希望在集群本机放一份低延迟的写入缓存，而表仍然由远端主存储保存。给对象存储加一个写入包装器，看起来像是在每个文件写入后顺带复制一份。实际读这份源码时，两个方向必须一起看清：本地包装器对数据对象先写次存储，再写主存储；它跳过以 `_latest.manifest` 结尾的对象，也不改写列表查询和读取的目标。因此它不能被当成“先写缓存后提交”的提交引擎，更不是一个读路径的负载均衡器。

镜像最容易误解的是一致性和调用范围。主库里的表可能通过普通 URI 建立，而不是通过带镜像参数的连接；实际写入时又可能不经对象存储接口。有些读取接口还会把主存储的路径带来更广的一层缓存。调试时应检查当前写路径是否真的给了包装器，以及一个调用最终落到了哪一层，而不是只看两个目录是否都突然多出文件。

<figure class="wiki-viz" data-viz="lancedb-g69-mirror-write-graph" data-kind="graph-relate" data-title="主存储、次存储与调用者：镜像包装器只覆盖部分写接口"></figure>

## 一句话职责

`MirroringObjectStore` 是实现了 `ObjectStore` 的组合型写入适配器。`MirroringObjectStoreWrapper` 在指定表 URI 上把次存储和原始主存储组合成一个新对象；`MirroringUpload` 把分段上传的完成与中止成对协调。连接层负责从 URI 提取 `mirroredStore` 并传递包装器，不负责把每一份文件读出来检查、追加确权标记或自动把主存储作为远端备份的一部分。

## 机制是什么

### 写入包装器在既有接口里做分流

`ObjectStore::put_opts` 是单对象写入入口。非主独有路径先向 `secondary` 写入，再向 `primary` 写入；只有 `Path::primary_only` 为真时只写主存储。该判断只看 `filename() == "_latest.manifest"`，所有其他名字包括有版本号的文件、分片、索引及普通附件都归入镜像分支。所以注释的“不镜像清单文件”并不是所有往后以 `.manifest` 结尾的文件都不拷贝。

`get_opts`、`list`、`list_with_delimiter` 明确委托给主对象存储。它们没去寻找本机缓存、比较文件的完整度或选择最快的节点。包装器内部持有两份 `Arc<dyn ObjectStore>`，所谓主与次在本文件只是两个接入对象；决策来自接口方法及路径名，不来自测速、时钟或内容大小。

### 路径筛选不代替提交语义

包装器没有直接实现新的表版本的事务协议。它拦截的是底层 `ObjectStore` 调用，版本发布协调、表操作以及其他 Lance 内部行为主要在依赖内核，不在本仓。它先于主存储写次存储，不能仅凭这两行对一般写入称之为“主存储成功后镜像”。冲突时以调用顺序为准；旧注释写的“先次后主”比另一行关于耐用存储的概述更有源码支持。

### 两种上传路径，不同粒度

小对象走 `put_opts`：`bytes.clone()` 交给次存储，原负载交给主存储。它是不是逐字节复制，由具体对象存储实现。分段上传则由 `put_multipart_opts` 先为两边各开一个上传对象：主独有的路径直接保留原上传对象；其余路径把两个上传对象包成 `MirroringUpload`。每个片段调用先发次存储 `put_part`，再发主存储；完整提交同样是先次后主。`complete`、`abort` 若对方失败，将错误向上返回，不发生自动补偿。

### 分页查询是旁路

`wrap_paginated` 返回 `Some(original)`，没有以次存储替代分页列表。读取列表和分页列表共用主视角。把本机镜像当独立可读目录直接打开时，你面对的是另一个目录与路径，不是这个包装器提供的读接口；它也不承诺你建出来的镜像目录有一棵能自行加载、覆盖全部版本和提交元数据的完整表。

## 数据结构长什么样

### 三个真实结构，一条包装关系

| 结构 | 字段 | 关系与含义 |
|---|---|---|
| `MirroringObjectStore` | `primary: Arc<dyn ObjectStore>`、`secondary: Arc<dyn ObjectStore>` | 同一次调用同时持有两份实现；方法选择哪个接口是行为，不是字段可选 |
| `MirroringObjectStoreWrapper` | `secondary: Arc<dyn ObjectStore>` | 只存镜像目标，等连接打开表或建表时与原始主存储组合，避免事先硬编码主对象 |
| `MirroringUpload` | `primary: Box<dyn MultipartUpload>`、`secondary: Box<dyn MultipartUpload>` | 分段上传两个句柄，用于各片、提交与清理的顺序协调 |
| `BlobLocationItem::Proxy` | `size: u64` | 这是远端 blob 的代理取数项，非本地镜像对象的位置；两者不能按名称替代 |
| `PrimaryOnly` | 对 `Path` 实现的 `primary_only` | 只决定 `_latest.manifest` 一类路径是否只去主存储；没有字段记录复制状态或复制版本 |

连接上的 `ListingDatabase::store_wrapper` 是 `Option<Arc<dyn WrappingObjectStore>>`，与日常的 `object_store` 和 `storage_options` 并列。它保存一个可通过 `wrap` 生成的工厂能力，而不在连接上长期保存一个已包装好的主对象。`mirroredStore` 的原始值只在连接建表分支里取出，转换成 `LocalFileSystem::new_with_prefix(path)` 后装入包装器；它不是被原样转成远端地址。

包装器的实现语义来自 Lance 的 `WrappingObjectStore`，由主内核在构造表写入参数时使用；本仓能核对的是 trait 调用、表参数传入点与测试路径。依赖仓库不在本仓，故不能从这里的字段推断 Lance 所有写操作的栈布局，或认定每次都使用 `put_multipart_opts`。

### 定位文件时不要把“缓存”写成“所有文件”

`Path` 是对象存储路径，不是本机临时文件句柄。`primary_only()` 是名称谓词，覆盖的是所有文件名正好等于 `_latest.manifest` 的对象。`_versions` 中带版本号的清单、暂存清单及分片/附件并不是靠这个名字自动跳过的主独有集合。测试 `test_copy_when_source_is_missing_from_secondary` 还把一次 `1.manifest` 定稿作为主存储上的目的地；在复制目标为主独有路径时，不去读次存储里可能根本不存在的来源，而是执行主侧 `copy_opts`。

注意路径筛选与调用类型筛选是两张表。对于 `put_opts`，非主独有路径需要次侧先成功；对于 `copy_opts`，次侧 `NotFound` 不妨碍主侧继续；对于 `get_opts`，方法不查这张名称表。三处的分支对象都与 `Path` 或输入请求有关，但不能把一处有效的筛选条件跨方法套用。这也解释了为什么同一个路径在主侧可读时，次侧副本可能没写成功，但仍未必体现为主侧不可读。事务可能失败、数据写入接口可能重放，而包装器本身没有一份跨这两个操作的判真状态可供调用者查询。

`ListingDatabase::uri`、`base_path`、`new_table_config`、`read_consistency_interval` 等仍是常规目录数据库的字段。镜像没有增加副本读分布字段，也不自动增加一套读一致性配置。`Table::dataset()` 返回本地表包装器；这个字段并不携带一个可供用户选择的主、次读取端点。连接持有的对象存储、包装对象和表格本身不是三份可变数据内容，它们代表的都是接入路径和状态外壳；只有完成写入，两边目录上的内容才发生变化。

## 怎么实现的

### 1. 从 URI 提取局部选项

`ListingDatabase::connect_with_options` 对 URL 查询对逐项检查。键为 `mirroredStore` 时保存其值；额外解析器会把它从传给存储/提交引擎的 `filtered_queries` 中剔除。Windows 的该分支直接返回 `Error::NotSupported`，消息是 `"mirrored store is not supported on windows"`。该判定发生在普通 URI 分支，不是等 `MirroringObjectStore` 内部某次写入失败才报错。没有 scheme 的纯本地路径走 `open_path`，那里 `store_wrapper: None`；不是随便写一个文件目录就会启用镜像。

### 2. 开表与建表才绑定实际对象

识别到镜像值以后，连接取得主对象，然后 `LocalFileSystem::new_with_prefix(path)` 构造次存储，用新包装器 `MirroringObjectStoreWrapper::new` 放入 `write_store_wrapper`。连接保存的是 `Some(Arc::new(wrapper))`。`create_table`、`open_table` 和另一处创建路径把 `self.store_wrapper.clone()` 往下传。`NativeTable::create` 把包装器传给 `params.patch_with_store_wrapper(wrapper)?`，再提交写入；`NativeTable::open_native` 也把可选包装器补进读参数。由此可见连接层确实是共享入口，但参数是否用于全部读写仍由依赖内核对参数和操作类型的处理决定。把 `store_wrapper` 名当成“每个 `get` 都经过它”会与 `MirroringObjectStore::get_opts` 的实际委托矛盾。

### 3. 直接写入：拦截点小而典型

普通 put 的伪代码等价于：如果位置是主独有路径，只调用 `primary.put_opts`；否则，先调用 `secondary.put_opts(location, bytes.clone(), options.clone())`，等它成功返回后才调用 `primary.put_opts(location, bytes, options)`。末尾的 `?` 很重要：镜像渠道在次存储处报错时，主存储调用尚不会开始。若主存储失败，次存储已经成功，接口把这个失败原样返回，没有捕获后回滚或重试。这个析构对象只持有存储句柄，不能假定出函数就消除写了一半的状态。

### 4. 分段上传需要同时登记两个句柄

非主独有路径走 `put_multipart_opts` 时，包装器先调用次存储的构造方法，成功后调主存储的构造。若主侧创建上传句柄失败，已经创建的次上传句柄没有被包装层显式 abort；这是本地失败分支，不应误写为整个操作原子回滚。两者都成功才返回 `MirroringUpload`。这层包装决定每片发送和最终完成时的顺序，并不自建缓存或分块大小。

### 5. 片级顺序及提交/取消

`MirroringUpload::put_part` 先调用 `self.primary.put_part(data.clone())` 和 `self.secondary.put_part(data)`。创建这两个 `UploadPart` 即调用相应方法；返回时才用 `put_secondary.and_then(|_| put_primary)` 把两个异步计算串起来。因此正常等待顺序是次侧片请求完成，再启动主侧的片请求，不该把“已经创建 future”误读为两边一定先并行发送。`complete` 先 `secondary.complete().await?` 再 `primary.complete().await`；`abort` 也先次后主。次存储失败会经 `?` 提前返回，主侧已创建的异步操作不被保证执行；这不等同于保证先后两阶段都完成。

### 6. 删除使用另一套容错

`delete_stream` 不是任何删除都要求镜像与主侧先成功。对于非主独有路径，它先删次存储：`Err(Error::NotFound { .. })` 和 `Ok(_)` 都允许继续；只有其他错误直接返回。次侧 NotFound 被当成已经清理，随后才调 `primary.delete`。主侧结果决定最后是否以该路径成功返回。这里的 NotFound 特判不同于写入 put/put_part 的严格 `?`，也不同于 multipart abort 的主次串行规则。调用者不能把删除映射成与写入相同的复制义务。

### 7. 复制源缺失是预期情形

`copy_opts` 判断目的地是否为主独有。是则只拷贝到主对象存储；否则先尝试次侧复制，`Ok(())` 或 `Error::NotFound { .. }` 都允许执行主侧复制，其他错误立即返回。源码注释给出原因：次侧可能进程本地且不如主侧持久，来源文件由别的进程写入时本机没有，或者复制开始前已淘汰。因此 copy 并不承诺本地副本包含所有输入；它把可用的旁路缓存尽力复制，主侧仍需能从自己的源位置完成目标写入。这个 NotFound 宽限并不覆盖认证拒绝、服务暂不可用等错误。

### 8. 列表、读取路径与主对象

`get_opts` 把原 `location` 和 `options` 传给主机 `primary`，`list`、`list_with_delimiter` 同样只转发到主对象。包装器并没有实现一种向次侧探测、失败后重试主侧的读取策略；它也在本地切断“会从次侧补读”的一般假设。即使底层实现选择从特定持久后端获取物理字节，本包装器的读路由也仍是调用主对象接口，不能据此说它把每份文件从云上下载到了一个独立缓存。若想让本机也有经过监控的只读副本，本仓这些 API 不提供这样的配置。

### 9. 分页没有镜像入口

`wrap_paginated` 调用的 `original` 属于 `PaginatedListStore`，返回 `Some(original)`，保持为一种主视角的对象存储接口。没有和次对象构造新分页对象、维护游标或检查次序的步骤。读取主侧后，这不意味着镜像的目录迭代内容足以作为校验来源。只读验证要选清楚具体的预期集合，不能要求两边跨所有控制文件、提交日志、暂存文件都相等。

### 10. 连接传递与不支持入口

`prepare_namespace_root` 对 manifest-enabled 命名空间连接检查查询对，出现 `mirroredStore` 或提交引擎选择时会返回 `NotSupported`，不会静默忽略选项。`ListingDatabase` 的构造也有直接从普通存储参数建立 `store_wrapper: None` 的路径。普通开放接口若没有将 wrapper 传递下去，便不会从连接隐式继承一层不可见的复制。把包装器接到另外的调用的 `table.rs` 的方法签名可收起一部分误用：不是所有 `Table` 操作都会自动带镜像；本页仅描述可见配置路径，不能宣称所有客户端入口公开了它。

### 11. 与表级提交、状态刷新分离

`NativeTable` 返回表句柄后，`DatasetConsistencyWrapper` 管理的是数据集、钉住版本和刷新策略。镜像包装的改变不直接改这些字段。它也没把某一镜像文件的读结果作为数据集更新的依据；主化是否成功、表是否已发布新版本仍由 Lance 对应写动作的返回与包装层决定。因此“本地镜像在这台机器的目录有数据”和“远端读者能看见版本 10”是两种不同结论。本仓未定义独立复制核验接口，不能从 `MirroringObjectStore` 推导跨进程恢复、表恢复到灾备集群或不同副本版本审计。

### 12. 本地入口的测试解释了限制

`test_e2e` 特意以 `file-object-store://` 连接主目录。源码注释指出 Lance 对 `file://` 的本地写走 `LocalWriter`，会绕过对象存储包装器；换 scheme 才让同目录的文件经过被包装的存储。该测试自己把 `object_store_wrapper` 放到 `WriteParams.store_params`，随后从主、次目录取文件清单，跳过 `_latest.manifest`、`_versions`、`_transactions` 再比对。这个比对的通过范围有限，并不能替代所有清单字段和版本指针的强一致验证。`test_copy_when_source_is_missing_from_secondary` 与 `test_copy_when_source_disappears_after_head` 则针对复制源出现在次侧、消失后仍从主侧进行的情形。

### 13. 可观测性的自然来源

连接层不会在普通路径另建一套跨仓写入账本，也没有“等待镜像完成”二次阻塞协议来延长步骤。验证主要看实际调用的读写接口、输入的路径、主/次返回和测试替身。例如能给两项存储注入返回版本或失败注入的实现时，可以确定失败的调用是否到达主存储；真实云环境还需考虑缓存、鉴权与对象存储客户端本身的重试。不要用一个磁盘 `mtime` 差异替代对象存储写入确认，也不要以整个目录最终“看起来相同”证明每次写入都做了原子复制或故障恢复。

## 一次操作里数据怎么变

本地概念上放一个有镜像参数的连接 D，主存储是甲、次索引是丙对应的本地目录。没有指定镜像的普通连接不会突然走 D；`mirroredStore` 只在有查询串的 URI 分支被抽取，如果要直接使用包装器，还须由表构造调用把包装器接到约束范围内。一次普通 put 开始，包里带的是对象路径、写入载荷和选项。先检查 `primary_only`，如果不是，这份共享的 `Bytes` 负载经 clone 后进入次侧写入。次侧写成功后，再让主对象写入同一路径。操作的返回跟随主侧结果；如果主侧抛错，数据在次侧可能已经存在。若次侧先失败，主侧这个分支还没有执行。两侧成功与否须由后续查证，包装层不会在此返回一个两侧独立的结果结构。

第二个场景是包含多片的上传。创建时两边各有上传对象；每片调用先向次侧提交该片、成功后才开始主侧片调用，最后 `complete` 同样按这个顺序。如果中途次侧报错，此次 complete 不进行主侧完成。若错误发生在主侧，次侧可能已提交，未完成的主侧对象仍须按具体服务能力处理。事后在次侧看到某个片或完整对象，不能据此说主侧也完成了。

第三个场景是清理和复制。删除时，次侧 NotFound 不被作为错误，随后仍需主侧删除成功。含义不是让主侧找不到也成功，而是把本地副本不存在看作无内容可清理。复制时缺失的主来源可能不在次侧，本仓选择仍向主侧复制。复制成功后读 `get_opts` 仍由主侧来处理；即使次侧存在同名且较新的副本，也不会由包装器偷偷翻到本地。这个读法与“先次后主写”是不对称的，也解释了为什么不能只看平均读延迟判断副本命中。

<figure class="wiki-viz" data-viz="lancedb-g69-mirror-write-steps" data-kind="step-machine" data-title="普通对象的一次写入：先次后主，主失败不自动回滚"></figure>

`get` 永远拿的是主对象不是次副本，若读取失败也不沿次对象回退；大语言模型生成文本的场景并不例外，镜像只对处理它的存储调用有影响。一次向量查询返回的输入版本由数据集确定，不能因某文件在次目录存在就多加一个查询任务。另一侧，`mirroredStore` 参数被缺失或跳过的情形在前置条件里就不同，根本不会到这三个存储方法。

<figure class="wiki-viz" data-viz="lancedb-g69-mirror-latency-model" data-kind="curve-plot" data-title="模型示意：镜像增加写入等待，不是按库规模的线性函数"></figure>

## 关键取舍

这里没有独立的“先写主、确认提交、再异步复制”的队列，也不在发布新版本后为它启动后台镜像。要理解本实现，应把每次对象存储调用的预算和重试作为成本起点。它可能减少某类后续操作重新获取文件的等待，但文件服务不承诺读本地副本。正是这种总体路径选择，使代码要显式处理 NotFound、旁路淘汰和主侧失败；同时它也留下了“镜像目录并不孤立成完整表”的运维要求。

- **旁路重在保存写入机会，而非提供读副本。** 主存储负责读与对象可见性的正常入口，次侧只接受一部分写、删除和复制。选择旁路简化读路径，却保留了本地副本过期、缺失甚至已有而主失败的差异，需要运维另查。
- **先写次再写主是一种成本分配。** 对有意的本地低延迟写入缓存，它可以让后续主提交面对已落本地的对象；但同时交付给用户前多等待一条路径，并把失败责任留给服务逻辑处理。不是以主成功为前提的条件镜像。
- **丢失的本地文件比完整镜像更可能发生。** 例如删除一个本地根本未拥有的对象，如果要求两个位置都报告命中，回收历史对象会失败。对 NotFound 的有限容忍因此是现实设计，不是“没有任何错误”。
- **不自动纠偏避免把局部内容直接读成真值。** 一旦读路径做次侧优先，就可能把半份镜像、较新旧副本或另一个进程产物返回给查询。当前 `get` 只转发主接口，将完整性检查和恢复留给上层或外部流程。
- **代价不随表大小自动放大，也不能精确算常数。** 每次包装增加的是固定的一跳调用与时序安排，很多对象会让这些额外等待累加；队列、连接池、重试、并发批次数量以及服务端的吞吐与限流共同决定实际延迟。本仓没有镜像成功计数、脱离表规模的大延迟曲线或 percentile 基准，不能用概念图替代测量。

## 边界与常见误解

**“先主成功再镜像”与实现相反。** 普通 put 与非独有上传的后段均先 await 次侧，主侧只在次侧成功后执行。主侧失败不回滚次侧；主独有文件名直接跳过第二处。“同步镜像”可以理解为发起在写入调用里的顺序调用，不等于同步事务或两边同成败。

**“读不到就回退到镜像”不符合本包装器。** `get_opts`、列表和复制里“主”的用法不都相同。复制允许次侧缺少来源后再主复制，删除允许次侧 NotFound 后主删除；这不能推成对任意 get 的 NotFound 都回退。分页特例更是直接返回原始列表对象。

**“所有 manifest 都不复制”不精确。** 识别条件是文件名恰好 `_latest.manifest`。带版本、暂存后缀或位于子对象名称里的其他清单不应只靠末尾 `manifest` 词根推断行为。且其他写入失败分支与完成分支的条件不同，上传 abort 无根删除那样的 NotFound 宽容。

**它也不是所有平台的通用开关，也没有覆盖所有写入。** 连接层在 Windows URL 分支拒绝，默认本地路径及命名空间限制各有校验。包装器是给需要对象存储接口的写动作用的；某些路径甚至不经过对象存储接口。同样，次目录被指定为本地文件系统不等于让你把它作为另一张表无条件的读副本。

## 源码落点

- [io/object_store.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/io/object_store.rs#L19-L195)：`PrimaryOnly`、`MirroringObjectStore` 的各对象存储方法、`MirroringUpload` 的片与提交/清理逻辑、`MirroringObjectStoreWrapper::wrap` 与 `wrap_paginated`。
- [database/listing.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/database/listing.rs#L493-L623)：`connect_with_options` 提取 `MIRRORED_STORE`、过滤传参、Windows 拒绝、次存储构造成本地文件系统；`store_wrapper` 经建表、开表和开启表句柄传递。
- [table.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table.rs#L4192-L4201)：`NativeTable::create` 用 `patch_with_store_wrapper`；[L3819-L3825](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table.rs#L3819-L3825) 开表同样注入读参数。可核对的是本仓传参，不把内核行为写成新的本地实现。
- [io/object_store.rs 的测试](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/io/object_store.rs#L270-L444)：`test_copy_when_source_is_missing_from_secondary`、`test_copy_when_source_disappears_after_head` 与 `test_e2e`。

## 参考

- [Lance](https://github.com/lance-format/lance)：`WrappingObjectStore`、`WriteParams::patch_with_store_wrapper` 及对象存储句柄来自依赖；本仓以 Cargo 依赖调用为准，不包含其实现。
- [Apache Arrow Columnar Format](https://arrow.apache.org/docs/format/Columnar.html)：写入以列式记录批次组织，镜像包装作用在文件落盘接口，而非查询结果对象。
- [RFC 9110：Safe and Idempotent Methods](https://www.rfc-editor.org/rfc/rfc9110.html#name-safe-and-idempotent-methods)：复核重试前预测副作用的依据；对象写入失败后的重放仍须由业务和存储接口决定。

## 与主核 / AI 的关系

在离线多模态或推荐数据导入中，批量小文件、训练读取给主库带来的吞吐波动可能明显。近端的写入缓存可以尝试承接这些重复写入，但完整生成中间文件与把写入结果视为持久版本是两件事。调用方若把镜像副本当输入存整张表、重新连接别的库，会碰到主存储路径、版本文件和独有文件名等差异；更稳妥的是把它用于与其目的相同的写入旁路，并将可读表句柄交给查询侧。这样模型检索与生成看到哪一版，仍由正式存储和既有版本控制决定，不用推测一个目录是否是完整另存副本。
