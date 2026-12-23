---
project: lancedb
feature: blob-column-descriptors
title: Blob 列与描述符：大对象按描述符返回
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/blob.rs
    symbols: [BlobDescriptor, BlobDescriptorSource, open_native_blob_file, blob, blob_with_options, BLOB_STORAGE_TYPE, ensure_blob_storage_version, ensure_blob_column, take_blob_ranges_aligned, take_blobs_aligned, take_blob_files_aligned, take_blob_files_by_offsets]
  - path: rust/lancedb/src/query.rs
    symbols: [Select]
  - path: rust/lancedb/src/table/datafusion.rs
    symbols: [BaseTableAdapter, BlobSchema, blob_scan_error, blob_materialize]
  - path: rust/lancedb/src/table/datafusion/blob_nulls.rs
    symbols: [is_descriptor, references_descriptor, nullable_descriptor_fields, read_schema, mask_array, MaskBlobNulls]
  - path: rust/lancedb/src/table/datafusion/blob_materialize.rs
    symbols: [BlobScanExec, Provenance, with_provenance, can_defer_blob_cast, materialize, MaterializeBlobsExec, BlobV2BatchRewritePlan]
  - path: rust/lancedb/src/table/datafusion/blob_coerce.rs
    symbols: [coerce_blob_expr, coerce_blob_list_expr, AbsentBlobIsNull, ancestor_nulls]
  - path: rust/lancedb/src/table/computed_columns.rs
    symbols: [projected_blob_field, bind, transform_blob_field, blob_runtime_schema, plan_declarations]
  - path: rust/lancedb/src/table/refresh.rs
    symbols: [fill_stream, configure_blob_inputs, blob_array_from_binary]
  - path: python/python/lancedb/schema.py
    symbols: [blob]
---

# Blob 列与描述符：大对象按描述符返回

## 先讲个场景

一个文档检索系统把正文、向量和附件分开：向量用于召回，附件可能是几兆字节发票，也可能是几字节的标题片段。调用方需要检索时先拿少量结果，再打开其中一份原件。若检索算子的结果列直接带附件字节，后台扫出一百个候选就可能把百份原件先读进内存，再按 `limit` 留下十条。Blob 列把这两个决定拆开：SQL 扫描得到的是轻量定位，调用方拿着行引用或描述符再取内容。

这里有两个“描述符”不能混称。SQL 读取列时的描述符讲清楚字段结构与行定位，可能含 `data` 或 `uri` 的写入结构体是另一回事；取数之后 `BlobDescriptor` 又携带表版本、分支与列路径，可以重新打开读取句柄。数据在写入时是原始字节，运行时还可能变成二进制的虚拟布局；理解这些表示在各接口之间谁变换、谁保持不变，比记住一个结构体名字更重要。

<figure class="wiki-viz" data-viz="lancedb-g610-blob-descriptor-layout" data-kind="struct-layout" data-title="SQL BlobDescriptor 与 Blob v2 写入逻辑结构体不是同一布局"></figure>

## 一句话职责

`blob` 声明带有扩展标记的 Blob v2 列，`blob_with_options` 把阈值交给依赖内核；写入 coercer 把二进制、字符串或逻辑结构体对齐到目标列。默认 SQL 和 DataFusion 读取用行复制的描述符在计划推荐输出中替代载荷，执行层为描述符保留有效性并校验字段含义，再显式调用的取数、文件句柄或原生拷贝才涉及真实载荷。二进制逻辑结构体的写入表示与 SQL 返回的可重开描述符分别承担不同契约。

## 机制是什么

### 一个声明，两种表达

`blob` 返回 Arrow 字段，子项依序是 `data: LargeBinary`、`uri: Utf8`、`position: UInt64`、`size: UInt64`，全部可空；字段 metadata 由依赖 `lance::blob::blob_field_with_options` 建立，含 `lance.blob.v2` 的扩展名。二进制放 `data`，外链地址放 `uri`，用 `position` 与 `size` 选对象中的逻辑片段。Blob 是语义类型，原生长 `LargeBinary` 是字节类型，相同字节并不自动具有附件语义。

查询则换用 `BLOB_V2_DESC_FIELD` 的结构和 metadata，并且输出子项允许空值。默认读模式下有些原字段的顶层可以为空，原生描述符的子项却不一定各自记录这一空性；直接按顺序拆结构体的 children 会把本应为空的行读成默认值。适配器先给读取 schema 的结构子字段补足空性，再在执行计划中把描述符父级的空掩码传给子项。该调整作用于计划与输出有效性，不改变磁盘上的字节内容。

### 描述符不是只有指针，也有空性与行身份

读取时不能只凭一个 `uri` 跳到内容页。父级为 NULL 的行可能保留旧字节、占位值或原则上不可读的存储槽；把 `data` 读成空二进制，与把整条记录视为缺失，是不同含义。`MaskBlobNulls` 把描述符父级和祖先的有效性向下合并到各描述项，不删行，不改偏移列表，也不物化载荷。因此需要投影子字段时，需先识别它是否在描述符路径上，而不能因为只读一个标量就误以为绕开了整个父结构。

### 三种载体

`BlobOptions` 暴露内联大小上限、专用文件大小上限，Python 的 `blob` 还接入打包文件大小上限。这三种参数写进字段元数据供 Lance 内核决策。本仓能核对的是参数、字段配置和后续读接口；归档器按真实尺寸如何切分文件、何时另起打包对象，由不在本仓的 Lance 实现决定。**内联、打包、专用**是写入归档后的布局；“本地字节、外部 URI、远程位置计划”是调用时看到的输入或取数路径，不能按同样三格一一对应。

### 读取的便宜来自“不投影字节”

取哪一列是第一步。`BlobSchema::Read` 的 provider 支持描述符扫描并默认如此；`BlobSchema::Write` 给 SQL INSERT 的逻辑输入，不承诺能读回普通描述符。查询投影若穿过含 Blob 的父结构，计划可能必须读取父结构；数据访问与父级有效性校验成本因此可能跟着请求扩大。`blob_nulls.rs` 能解析静态 `get_field` 链路，识别绝对安全标量路径，遇到计算或动态路径会保守回看。

## 数据结构长什么样

### 写入侧的四个子项

按 `blob` 与 `BLOB_STORAGE_TYPE` 的声明顺序，一张逻辑结构是 `data` 二进制、`uri` 字符串、`position` 与 `size` 无符号六十四位整数。它们并不都是同一行同时有值的字段解释。Python schema 说明要求一个非空 blob 恰好在 `data` 和 `uri` 二者中选一个：内联用前者，其余子项为空；外链用后者且 `data` 为空，范围选 `position` 和 `size` 同时填或同时空，整体文件是后者，范围长度需正。空字节串还是合法内联内容；整行无附件用空的结构体值表示。不能只因 `size` 为零，就把一个有意义的空附件与缺失记录合并。

阈值是字段级别名而非格式记录：Python 给出 `lance-encoding:blob-inline-size-threshold`、`lance-encoding:blob-dedicated-size-threshold`、`lance-encoding:blob-pack-file-size-threshold`。前两者也由 Rust `BlobOptions` 转发，Rust 的再导出注释指出打包上限没有单独暴露，本仓未给出这三项的统一默认字节数，故不在示例里冒充默认值。插入数据时把原始二进制直接按 blob 子结构的 `data` 列组织，不应该自己给 `size=0` 加虚假字节区间再声称是内联。字段扩展名不能少，否则内核可能当作普通 struct。

### 查询描述符与写结构布局不同

| 对象 | 可以核对的字段或标记 | 回答的问题 |
|---|---|---|
| `blob` 的写入结构 `BLOB_STORAGE_TYPE` | `data: LargeBinary`、`uri: Utf8`、`position: u64`、`size: u64` | 本次写入要交的是哪些字节或位置 |
| Lance 的 `BLOB_V2_DESC_FIELD` | `BLOB_V2_DESC_FIELD` 提供的描述布局；配合 `BlobV2Layout::Descriptor` 或逻辑布局分类，字段清单以 Lance 的常量定义为准 | 存于何处；生产计划是否应返回定位信息 |
| `BlobDescriptorSource` | `uri: String`、`version: u64`、`committed_at_micros: u64`、`branch: Option<String>`、`column: String`、`row_reference: u64`、`row_is_address: bool` | 哪张表哪一个快照、什么行身份，跟哪个列的哪一个值 |
| `BlobDescriptor` | `kind: u8`、`position: u64`、`size: u64`、`blob_id: u32`、`blob_uri: String`、`source: BlobDescriptorSource` | 从 SQL blob 描述取到的结果如何隔离地重开一个附件 |

`BlobDescriptor::validate` 看到 `kind > 5`、版本为零、空表 URI 或空列路径时退回无效输入；之后还比较分支 URI、提交时间戳等，而不只相信反序列化字段。`kind` 属于已存描述符的编号，不是运行时“直读、代理、内联”的传输枚举。`position` 是描述符内存储偏移；传输计划能用客户端规定的物理范围，但 SQL 来源描述中的偏移、`size` 等含义需严格沿对应重开逻辑解释。`row_is_address` 决定使用物理行地址还是行标识；它并非用户随意设置的标志。`branch` 的 `None` 表示主分支；路径与分支字符串经规范化，而不能只做原文本比较。

### 旁路有效性与旁路执行计划

`blob_nulls::read_schema`、`mask_array` 处理描述符有效性传播；`BlobScanExec` 持有输入计划、`source: Arc<dyn BaseTable>`、快照 `dataset`、`query` 与执行选项。它透明地继承输入属性，说明其作用不只“把行读出来”这么简单，而是连接行血缘与同一数据快照。`MaterializeBlobsExec` 下有输入计划和重写对象，上挂的是用于重建二进制逻辑布局的 `BlobV2BatchRewritePlan`。`COMMIT` 与否不在这个结构上；它回答的是计划哪一层需要发字节、哪一层只查指针。

| 类型 | 在线状态或字段 | 责任 |
|---|---|---|
| `BaseTableAdapter` | `blob_schema` 是 `Read` 或 `Write`，另外持有读写两层 schema | 为普通表查询与 SQL INSERT 提供真实类型 |
| `Provenance` | `plan`、源 `dataset`、每列源路径的 `fields`，执行侧另加隐藏地址列 | 证明重写所依据的行能回到同一个源行 |
| `AbsentBlobIsNull` | 源表达式、临时结构、目标字段、祖先、被丢弃范围列索引 | 让源值为空而非伪造一个非空外链；子字段有效性参与 |
| `CoerceBlobList` | 源列表表达式、输入项、目标字段、父有效性字段名等 | 让列表的偏移、长度与每一嵌套 Blob 保持对齐 |

`Select` 枚举中 `All`、`Columns`、`Dynamic`、`Expr` 只是选择与表达方式。一个选择在普通列上是取字符串，在 Blob 上却可能触发有效性改写或兼容转换。不要把 `Select::Expr` 的高阶投影理解成彻底绕过 Blob 的封装规则。

## 怎么实现的

### 1. 声明后先把文件格式抬到下限

`ensure_blob_storage_version` 在 `has_blob_columns` 返回真时，读取显式版本或默认 `Stable`，解析成实际文件版本。对于 V1、V2_0、V2_1，会把参数改为 V2_2；已有的 V2_3 等不降级。它只改数据存储版本条件，不自动打开稳定行标识，测试 `storage_version_leaves_stable_row_ids_enabled` 核对已有设定保留。**声明 blob 并不等于冻结某行标识策略**；`blob.rs` 模块说明覆盖建表是新建而非沿用旧表稳定行标识配置，只有其启用且行列符合对应条件时才能依赖行标识在整理后保持稳定。

### 2. 顶层与列表写入走不同的结构转换

`cast_to_table_schema` 在目标列带 blob v2 标记而源结构未精确相同时调 `coerce_blob_expr`。目标须是 struct；输入允许 `Binary`、`LargeBinary`、`BinaryView`，以及字符串视图类和结构体。二进制被放进 `data`，字符串进 `uri`，其余字段按目标类型补空值。合法 struct 必须含 `data` 或 `uri` 的已知子项；重复项在窄化前报错，未知标量子项不能静默丢掉。`named_struct` 把实际需要的字段按声明顺序建立，再用 `get_field` 和必要类型转换抽取、生成目标表达式。这些是比对和投影准备，不是远端扫描。

输入是否为有效附件值，额外交给 `AbsentBlobIsNull`：它保留原空掩码，避免把缺值变成“空二进制或空字符串”的非空数据。对于旧两子项目标里没有 `position`、`size`，缺的范围字段会被丢弃；`dropped_ranges` 记录源上被丢掉的区间索引，评估时与源行及祖先空性联合检查。若全为空，可收缩旧结构；若有非空起点或长度，则拒绝写到不能表示范围的旧目标。只接受完全空的范围，不靠任意截断改变业务含义。`children` 和 `with_new_children` 保留祖先与源，使 join 重排或表达式变换之后的有效性仍有上下文。

### 3. 列表转换迟到于遍历之后

`coerce_blob_list_expr` 只识别三种序列数组和它们的对应目标；子项未标记 Blob 时不重写。项名可因 SDK 不同而不一致，按位置识别外层项，再由内部结构体字段按名字匹配。保留原列表 offsets、长度和有效性，而不是把列表压平后再重新分组。代码添加辅助列 `__blob_parent_validity` 记住外层父级是否有效，随后用临时 schema 逐项做 Blob 表达式或递归嵌套转换，重建原集合形态。`CoerceBlobList` 的求值会检查输入和有效性列是否一致、逐条重算子项；失败不会把某个空父项误当字节载荷。这种有效性跟踪使一个结构体里有两个合法 Blob 也不会互相掩盖空值。

### 4. SQL 读模式的描述符不是事情的全貌

`BaseTableAdapter::try_new` 从表 schema 派生读写 schema。读 schema 由投影把 Blob 字段映射为描述符，并保留普通列，再去除表级 metadata；`BlobSchema` 默认 `Read`。`with_blob_schema(Write)` 将输入供给写侧，对扫描采用不同 schema 与校验。`blob_scan_error` 明确报告 v2 扫描需要 `BlobSchema::Read`，提示注册单独读适配器。对于写模式仍不碰 Blob 的标量投影、计数与筛选可能可用，但涉及含 Blob 的整个父结构即可能被要求读模式。问题不只在 SELECT 列表，导出、连接、汇总或插入源查询同样可能换掉数据形状。

### 5. provider 先钉住快照，再影响扫描顺序

`scan` 选择列时，如果读模式的原生表计划暴露描述符，就通过 `query_snapshot` 取得只读快照。后续 `create_plan` 使用该快照，避免扫描与插入重写的两点读取之间表本身向前变化。计划先做描述符空性改写，经 `MetadataEraserExec` 清去控制 metadata，再在需要元数据时包上 `BlobScanExec` 保留快照、原基表、原查询与配置。指纹不是要求读者取消版本控制；恰是固定身份，使重写时能从同一个源重取。用意不同于给原始用户投影的每条记录增加 `_rowaddr`，隐藏地址是在内部执行方案而非普通 `SELECT *` 泄露的系统列。

### 6. 推下过滤的边界不是报错就绕过

Lance 扫描会先执行下推过滤、后经过本仓的描述符有效性掩码。父级可能是 NULL 而原始子项仍有旧值，因此直接下推 `blob IS NULL` 或直接拆原存储子项可能不按公开描述符语义判断。`BaseTableAdapter::supports_filters_pushdown` 对 `references_descriptor` 识别出的表达式保持在上层；静态全路径若是完全落在描述符外或已确认安全标量路径，就可能下推。遇到不熟悉的表达式就保守地检查其参数，`references_descriptor` 对已知安全整路径会跳过根，避免连无关兄弟 Blob 也一起算入。这里不是声称所有 Blob 表达式都能下推，也不是“过滤从不看 Blob”。

### 7. 只有特定类型变化才延迟容器转换

`materialize` 入口若目标 schema 没有 Blob v2 就提前返回。对输入 `ProjectionExec`，若最外层 `CastExpr` 会改变 Blob 节点身份，便检查 `can_defer_blob_cast`：允许从已确认取了描述符的布局转成目标逻辑布局或相容的显式描述符；不可延迟的转换不能靠把叶子裸转回普通大型二进制来假装保留行 provenance。能延迟时故意去掉该一层转换，再由读源重拉真实载荷后按目标 schema 转换。这样先校正类型，再决定整行能否有效重写，而不是把原描述符按字节直接当二进制交出去。非合法结构的投影、普通标量列和无关复合列未必触发这条重写。

### 8. 查来源时允许的算子很少

`with_provenance` 对原输入实现一条有白名单的链：先认 `BlobScanExec`，要求它按同一请求再产生带隐藏行地址的扫描；否则只沿单孩子且 `preserves_row_identity` 允许的算子递归。`ProjectionExec` 复制原列表达式并追踪可能别名，只有普通列和由静态字段路径组成的 `get_field` 表达式能作为源路径。其余复杂表达式保留原值，但要求重写目标列确有可证明的来源，不把新算出来的描述符猜成某原行附件。如果允许的算子改变 schema、有多孩子或基数不稳定，则直接报 provenance 错误。连接、合并、聚合或带取整的算子不属于安全复制边界，即使看起来只加了常量也应先通过这一证据链。

### 9. 执行重写时保留源行与目标列

验证后把待装载列按保留原名的内部列名建源 schema，并添加选自行标的隐藏地址；这段输出是 `MaterializeBlobsExec` 的输入。由 `BlobV2BatchRewritePlan::try_new` 配置源列、行身份和重写模式，`preserve_managed` 为 false，让受管理源的载荷成为目标自己拥有的字节，而不是保留原存储引用；调用该类内部变换的细节由 Lance 提供，不由这里重编码一份实现。重写后强制目标 schema 投影，计划属性用 `UnknownPartitioning` 表示新类型后可用的分区等价性质有限，不能继承原描述符的等价属性作为证明。`execute` 每收到一个含隐藏行地址的批次，就对该批的源数据变换，产出目标字节或兼容布局，然后交给上层。

### 10. 与计算列绑定时的语义转换

`computed_columns::bind` 在解析时先用 `blob_runtime_schema` 将所有 Blob 路径替换成运行时 ABI：普通表达式看到未使用的 Blob 是 `LargeBinary`，导出其值的具体路径可能只有该路径参与逻辑装载。与整列暴露描述符不同，表达式不是读表的默认格式；直接引用时不应该把两种表现混作参数。`projected_blob_field` 识别一个直接源字段投影并继承 Blob 类型。规划时若 `plan_declarations` 遇到这种投影，就保留源字段名之外的语义与必要标记，并去掉领域级声明字段以免继承脏状态；新列本身仍可空，尚未填值。

### 11. 刷新按输入路径读取并构造 Blob 输出

`fill_stream` 从冻结的片段扫描，选择表达式根输入列及输出列，包含行标识与含删除行槽位。`configure_blob_inputs` 用 `materialized_blob_ids` 检查每一个被读取的 Blob 路径字段标记和编号，再追加输出列编号，最后设置 `BlobHandling::SomeBlobsBinary(ids)`。解析器只把表达式所需 Blob 读成二进制，而不是把表所有附件都物化。随后删值过滤仅让需要填充的活行贡献输出；重算用同一写入规则。若目标是 Blob，`blob_array_from_binary` 把计算出的 `LargeBinary` 按依赖 `BlobArrayBuilder` 构成适量二进制结构，取 `data` 或 `uri` 的资源，并为 `position`、`size` 填类型化 null；有值就进入真实写入路径。不能在表达式图里随意构造一个看似有指针的普通 struct 来代替这个合法建构过程。

### 12. 一次描述符重开如何获得真实文件

`open_native_blob_file` 先调用 `descriptor.validate`，依据 `source.branch` 找分支 URI，将实际 URI 与描述符核对，再向指定版本签出。签出后用签出的 `dataset.uri()` 再查一次，比较 manifest 的纳秒时间戳与 `committed_at_micros`，确认旧 id 没有对应成同名或后来重建的不同快照。它检查列必为 Blob v2、无列表祖先问题。`row_is_address` 控制 `take_blobs_by_addresses` 或 `take_blobs` 路径，必须恰好取回一个文件；零或多个文件返回错误，区分了 nullable 值的 `None` 与错误的非空编码。签出这个调用只在副本上的 `Dataset` 上发生，所以不会移动用户正在使用的表句柄版本。

### 13. 取回接口主动请求什么

`take_blob_files_aligned` 对行列表交给 `take_blobs`，`take_blob_ranges_aligned` 把 `BlobRangeRequest` 映射成依赖的请求，设置 `preserve_order(true)`；`take_blobs_aligned` 的读取结果同样返回二进制序列。行引用属于具体表，用户错误地传了行位置，应先用 `take_offsets(offsets, with_row_id=True)` 一类入口取标识；直接地址型文件入口还明确拒绝 Realtime/MemWAL。空列表出发得到空结果，无须询问内容。`take_blob_files_by_offsets` 在原生快照上比对可见行数，越界位置拒绝整个批次，再进行索引取回，独立游标来自每个打开的文件而非共享游标。远端服务在拿文件时先查描述符并保留快照；`take_blob_descriptor_sizes` 通过去重 row id 清理重复，对服务没有回声的版本则重取所描述版本，不用新版本的文件长度解释旧行。

### 14. 二进制输入为何不会自然当成附件列

普通布尔的 blob 结构类型并不保证内核写 loader 会自动拆开它；某些连接表达式或远程服务拒绝时，由前面的 `Read`/`Write` 模式限制先拦截。表的逻辑写入转换也不能单独把底层的存储错误变成功。`take_blobs_aligned` 在失败后调用 `map_blob_take_error`，其中对若干依赖错误文案归类；遇到不存在、删除或无法解析请求消息时查询缺哪些标识，给出指向行地址的提示。另有长度不等于所请求行数时拒绝，避免按位置把后续行对错。由依赖提供的错误类型、格式和上传/threshold 编码由 Cargo 引用保证，原生取数与逐批重写调用的对象也来自本仓依赖如此声明；对依赖行为仅按本仓调用契约描述，不假定其内部编码或优化实现。

## 一次操作里数据怎么变

先看一条有图片的普通扫描。表里一行含 invoice 字段。DataFusion 读取前打印的 provider schema 已把 Blob 替换为描述体，计划显示的字段是列表和尺寸式的定位。扫到存储的某行时，父级为空或有效掩码先传播，接着投影描述项；和它同一批里的标题是不含 Blob 的字符串，仍照常返回。原文件如果不是内联布局，扫描端不需要读那几十 MiB。如果需求只有一小块标题和 `id`，连不含 Blob 的父母结构是否被查询选中，都可能影响实际投影；因此性能分析要观察查询的逻辑与物理列，而不能只数 `SELECT` 里写了几个词。

接下来调用者拿到行标识、版本及列名，选择取文件的方式。要访问一页 PDF，可构造 `BlobRangeRequest` 的长度与该页相符；查询返回的是这段字节，不是一份新写入的表列。若要独立定位，SQL 数据得到的 `BlobDescriptor` 可以调用 `open_blob_file`：它签出描述中的分支版本并校验表 URI、替换时间戳、列与唯一映射，再打开原生或远端句柄。在读取句柄前并不更改当前可变表，也没有默认把这整张本地表签出到旧版。旧版本如果因清理已不存在，需要保留的那个快照与缓存就无法替代它。

<figure class="wiki-viz" data-viz="lancedb-g610-blob-copy-axis" data-kind="state-diff" data-title="SQL 读回副本与路径后重读：列、行值与浏览句柄分别改变什么"></figure>

再看目标拷贝。调用者把源查询结果用 SQL INSERT 写到另一张 Blob 表。`materialize` 察觉投影中用 `BLOB_V2_DESC_FIELD` 的描述符是源载荷；它先允许结构转换延迟，再要求所有列可追到单原生表快照。若查询有被禁止的连接或无法证明的计算描述，计划阶段就失败。允许时补隐藏地址列，按行地址在读源里取真实附件并让其归目标拥有，然后执行目标 schema 的转换，写入目标版本。源外部的 URI 明确保留外部存储语义；复制一个描述符不是替目标表授予从未允许的新外部位置。

<figure class="wiki-viz" data-viz="lancedb-g610-blob-kind-tiers" data-kind="flow-chart" data-title="写入说明载体的分支与 SQL 返回定位不是同一张表"></figure>

最后看声明了一列计算出的 Blob。新增声明只改变目标列定义和计算规则，尚未触发每个行值填充。刷新扫描到已有数据，只有需填写活行得二进制，不把空父项强行填实；表达式结果可以产生“小到内联、大到独立文件”的不同归档去向，但该决定委托内核。已填的列再次计划为读列时，普通扫描开始只暴露定位，直至真正需要内容才取回。也就是说，声明、填入、扫描、下载是四次不同动作，不是一次查询就能同时完成的事。

## 关键取舍

- **默认安全读取优先于一次 SQL 字节取全。** 默认读列若直接返回载荷，展示前几个候选就可能会搬回很多用不到的原件。描述符让控制面先停住这个决定，再调用范围接口或打开句柄。代价是调用方必须继续取附件并处理空值、快照和行地址。普通数值列不会因此改名，但调用者需要对 Blob 列换一种读取契约。
- **语义由完整字段保留，不靠位置和名称猜。** 缺了标记的结构只是同形字节；`AbsentBlobIsNull`、列表父空性和 `BlobV2Layout` 必须有足够信息，否则无法区分空值与空字节，或会把子字段当独立值。复杂度花在防止写入误判和读结果解释错误。
- **可疑计算不能当真实来源。** 让 `Provenance` 只沿明确定义的算子走，可能拒绝一些“实际上没改变数据”的复杂查询，但可防止转换与行地址失配并误复制成别行附件。需要 COPY 的表达先写成可追踪的直接列路径，或显式决定是否重建真实文件。
- **版本锁定优先于随取随新。** 旧句柄与描述符将表版本固定，使厚度任意的读取仍能解释最后的字节；代价是旧共享文件不能提前清理。获得最新内容需要重新查询或新开相应句柄，不是在同一描述符上修改表版本。
- **三档归档阈值不可按对象总数静态判定成本。** 内联减少小对象查找，但放大小文件的列文件可能加重访问；独立对象适合大文件随机读时可能增加元数据和操作数。打包是上限内的折中。没有源码内核和实际数据分布，就不把阈值当通用最优值；参数可调、观察有效性的责任留在应用。

## 边界与常见误解

**“`blob` 返回的四个字段就是 SQL 返回的那四个描述字段”不对。** 写入结构 `data`、`uri`、`position`、`size` 在 Python 文档中明确，用来提供内容；空值、外部地址或范围如何组合有确切约定。查询默认用 Lance 的描述布局并保留偏移与有效性等内部语义，`BlobDescriptor` 是另一个含表与快照来源的 Rust 结果。三个结构共同说明本仓的 Blob 契约，但子项数量、含义与持久性不能互换，尤其不能把 SQL 描述符按“二进制字节”强取 `data` 得到内容。

**“三个阈值是三种必须分别对应的数据获取路径”不完整。** 归档阈值决定上面的字段编写供内核选择存储布局；它确实有内联和打包文件等区别，但读取侧还可命中本机、远程范围、外部链接或重复源的映射。不要根据记录长度在应用内独立重算一个与依赖冲突的位置；也不要用 `BlobOptions` 保存值去代替实际 `BlobLocationItem` 选择。同一 blob 的布局可以随更新后更强类型写入或不同支持而不同，但此处仅说明本仓规则。

**“默认只会把主干父结构的一级 Blob 全部替换成描述符”不准确。** `transform_blob_field` 递归到 struct、三种 list 及 map，保留字段 metadata、集合元素层级，顶层物理行为由目标 ABI 决定。`field_tree_has_blob_v2` 也向嵌套结构查找。不过并非所有组合都与行 ID 取文件同样支持，尤其位于列表项内的单项不能靠一个 row id 指定，所以查询描述符得到路径不表示已经授予可按行下载那个元素。

**“SQL 表替换就是普通强类型 COPY，旧字段值得保留”要加条件。** 允许复制范围限于原生源单表快照并具备可证明的行路径；外部引用保留、外部存储授权仍需允许。目标重建 owned 字节可能比“把地址复制过去”贵；当要按源外链读，必须避免误以为取消了对源桶的访问依赖。自己创建的列表流式连接或按公式拼出的定位值也不能伪装成原字段后写入。

**“状态只有读写二选一，普通表列本来也变化不大”也是误解。** DataFusion 代码专门处理 `BlobSchema::Write` 的读限制、描述符有效性对过滤推下推的阻碍、零值周边和在列表项上传递的祖先空性；这些细节会改变一次查询得到的 null、筛选命中数或可否执行。如果一个位点对外层看是有效记录、但某个子字段为空，另一条路径却只读取底层非空字节，就可能得出错误结论；需要取数的场景应按公开的读模式与结果契约处理。

## 源码落点

- [blob.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/blob.rs#L32-L138)：`BlobDescriptor`、`BlobDescriptorSource` 与 `open_native_blob_file` 的版本、时间戳和行定位路径；[L425-L471](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/blob.rs#L425-L471) `blob`、`BLOB_STORAGE_TYPE`、`blob_with_options`；[L581-L598](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/blob.rs#L581-L598) 存储版本。`take_blobs_aligned` 等取数在 [L769-L889](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/blob.rs#L769-L889)。
- [table/datafusion.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/datafusion.rs#L195-L316)：`BlobSchema`、`BaseTableAdapter`；[L469-L542](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/datafusion.rs#L469-L542)：快照、`BlobScanExec`、扫描模式。`DEFAULT` / `SELECT` 这里均应读作 DataFusion 的原生表适配逻辑，不是远端读取的全部渠道。
- [blob_nulls.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/datafusion/blob_nulls.rs#L27-L150)：`is_descriptor`、`references_descriptor`、`read_schema` 与 `mask_array`。空性传播和项目有效性对照此处源码与正文。
- [blob_materialize.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/datafusion/blob_materialize.rs#L123-L326)：`BlobScanExec`、`Provenance`、`with_provenance`；[L374-L613](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/datafusion/blob_materialize.rs#L374-L613)：`materialize` 与执行重写。内核逐批重写和取附件由依赖执行。
- [blob_coerce.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/datafusion/blob_coerce.rs#L33-L270) 与 [L490-L567](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/datafusion/blob_coerce.rs#L490-L567)：`coerce_blob_expr`、`coerce_blob_list_expr`、`AbsentBlobIsNull`。`cast.rs` 的 [L113-L131](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/datafusion/cast.rs#L113-L131) 连接写入适配。
- [computed_columns.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/computed_columns.rs#L2286-L2460)：`projected_blob_field`、`transform_blob_field`、`bind`；[refresh.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/refresh.rs#L1025-L1116) 的 `materialized_blob_ids`、`configure_blob_inputs`、`blob_array_from_binary` 及 [L1156-L1234](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/refresh.rs#L1156-L1234) `fill_stream`。
- [schema.py](/D:/opensource-repos/vector/lancedb/python/python/lancedb/schema.py#L286-L365)：Python `blob` 输入规则与 `lance-encoding:` 字段 metadata。

## 参考

- [Apache Arrow 列式格式规范](https://arrow.apache.org/docs/format/Columnar.html)：结构体、列表偏移与有效性位图；图中空值与字节区间应分开解释。
- [Apache DataFusion 执行计划](https://docs.rs/datafusion/latest/datafusion/physical_plan/trait.ExecutionPlan.html)：`ExecutionPlan::execute`、子计划与属性；本页重写只用已查到的本仓实现范围。
- [Lance 源码仓库](https://github.com/lance-format/lance)：`BlobV2Layout`、`BlobV2BatchRewritePlan`、原生取数器与打包实现来自依赖；这些组件的内部行为没有复制到本仓正文。

## 与主核 / AI 的关系

多模态检索里把摘要、嵌入和附件分开存，再按点击与展示的时机拉原件，是降低检索前载成本的自然策略。推理先靠向量和文字摘要定位候选，按展示需要再获取原件，避免把大量不需要展示的文件做成模型输入。但检索返回的版本必须能解释可能的附件重开，不能用后来新版的同名行替换。应用若还要在不同表间导入附件，要明确是复制真实 bytes 还是继续依赖外源 URL，后者会延续鉴权与源端生命周期。这个边界由描述符、表模式和实际核心取数的契约决定，不由提示词或模型自身记忆决定。
