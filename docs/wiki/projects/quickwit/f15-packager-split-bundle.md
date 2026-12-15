---
project: quickwit
feature: packager-split-bundle
title: Packager 的 split 打包：把索引目录压成可上传的 bundle 文件
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/actors/packager.rs
    symbols: [Packager, process_indexed_split, list_split_files, create_packaged_split, try_extract_terms, MAX_VALUES_PER_TAG_FIELD, serialize_fields_metadata]
  - path: quickwit/quickwit-indexing/src/models/packaged_split.rs
    symbols: [PackagedSplit, PackagedSplitBatch]
  - path: quickwit/quickwit-storage/src/split.rs
    symbols: [SplitPayloadBuilder, get_split_payload, SplitPayload, footer_range]
  - path: quickwit/quickwit-directories/src/hot_directory.rs
    symbols: [write_hotcache]
  - path: quickwit/quickwit-storage/src/bundle_storage.rs
    symbols: [BundleFileRanges, BundleFileRangesVersions]
---

# Packager 的 split 打包：把索引目录压成可上传的 bundle 文件

## 先讲个场景

`IndexSerializer` 刚刚把一个内存索引封口成一个 `IndexedSplit`：磁盘上是一堆 tantivy 段文件加 `meta.json`，分散在一个临时目录里。这个目录不能直接丢到对象存储——S3 上的 split 必须是一个**单文件**，而且搜索侧打开它时只允许一次范围请求就可能拿到元数据。Packager 的工作就是把「一个目录」变成「一个文件」：先清点目录里到底有哪些段文件，从倒排索引里抽出 tag 值，算出首次搜索必读的热区并写成 hotcache，最后按固定顺序把所有字节拼成一个 `SplitPayload`。整个过程不压缩字节，只是拼接——「打包」在这里指的是 bundling 而不是 compression。用户看不到这一步；但如果打包前的文件清单检查失败，坏 split 就不会被上传到远端。打包也是索引管道里少数几个「能看到确定性产物」的阶段：清单排序、元数据排序、footer 长度字段都以固定字节序写出，同一个 `IndexedSplit` 打包两次会得到逐字节一致的结果，这让本地测试与回放变得可靠。

## 一句话职责

`Packager` 是跑在 Blocking 运行时上的 actor：对每个 `IndexedSplit` 清点必要的段文件、从字段词典抽 tag、生成 hotcache 与字段元数据，组装成 `PackagedSplit`，再交给 `SplitPayloadBuilder` 统一拼成尾部带 `BundleFileRanges` 与 hotcache 的单文件布局。

## 机制是什么

### 打包前的清单检查

`process_indexed_split` 第一件事是 `split.index.load_metas()`，紧接着 `assert_eq!(index_meta.segments.len(), 1)`。这是一个硬断言：一个 split 必须恰好一个 tantivy 段，多段或零段都会在打包前直接 panic——这就是「必要文件不齐全就失败」的第一道闸。`list_split_files` 然后把 `meta.json` 放进清单，再遍历 `index_meta.list_segment_files()` 返回的所有候选路径；每个候选都 `try_exists()` 才被加入，不存在就跳过。tantivy 会列出一些可选组件但不一定真的写出，所以这个存在性检查是必需的。最后清单被 `sort()` 排序，保证打包顺序确定、可复现。

### tag 值从倒排词典反抽

`create_packaged_split` 遍历配置里的 `tag_fields`。对每个字段，它从每个 segment reader 拿 `inverted_index(named_field.field)`，然后调 `try_extract_terms` 把词典里所有 term 读出来。抽取前先看总 term 数：`num_terms > MAX_VALUES_PER_TAG_FIELD` 就直接 `bail!`，测试环境阈值是 6，生产是 1000。错误被 `warn!` 记录下来，字段不会注册任何 tag——源码注释写明这只会损害 split 剪枝，不影响结果正确性。类型分支也很全：`U64`、`I64`、`F64`、`Bool` 从 term 的前 8 字节反解，`Bytes` 直接拒绝（"tags collection is not allowed on `bytes` fields"），其余按 UTF-8 解。抽出的值通过 `append_to_tag_set` 写进 `BTreeSet<String>`——注意 tag 带 `字段名!` 的存在标记与 `字段名:值` 的值项两套，测试里 `tag_bool!` 与 `tag_bool:true` 都在集合里。

### hotcache 是首次搜索的必读集

`build_hotcache` 用 `MmapDirectory::open(split_path)` 打开临时目录，再调 `write_hotcache(mmap_directory, out)`。后者的实现很讲究：它用 `CachingDirectory` 包一层，再用 `DebugProxyDirectory` 记录所有读操作，打开索引并遍历每个 indexed 字段的每个 segment 的倒排索引，把所有读过的 `(path, offset..offset+len)` 收集成切片集合，最后把这些切片写成静态缓存文件。注释说明这就是「启动必读集」：term 词典索引与 docstore 索引是 quickwit 工作必需的，但过大的切片不会被放进 hotcache。搜索侧 `warmup` 读的就是这份缓存——它让 split 打开时的随机 IO 变成一次顺序读。

<figure class="wiki-viz" data-viz="quickwit-packager-check-branch" data-kind="flow-chart" data-title="打包前对 split 目录的检查与失败分支"></figure>

### 字段元数据也要序列化

`serialize_fields_metadata` 把 `IndexMeta` 里的 `FieldMetadata` 列表转成 `ListFieldsEntry`：字段名、类型、是否可搜索（`is_indexed`）、是否可聚合（`is_fast`），再按 `(name, type)` 排序，包进 `ListFieldsMetadata` 序列化成字节。`num_splits` 留 0——注释写明它由搜索 leaf 读这份元数据时填充。`Type::Custom` 直接 `unimplemented!`：quickwit 的 mapping 定义不了自定义类型，这条分支是显式拒绝而非静默降级。

### PackagedSplit 只是中间产物

`PackagedSplit` 有六个字段：`serialized_split_fields`（刚才的字段元数据字节）、`split_attrs`、`split_scratch_directory`、`tags`、`split_files`（排序后的路径清单）、`hotcache_bytes`。它还没有被拼成单文件——真正的文件布局由下游 `Uploader` 调 `SplitPayloadBuilder::get_split_payload` 完成。Packager 在这里只负责「把一切都准备好」：文件在哪、tag 是什么、热区字节是什么、字段元数据是什么。这个分工让打包 actor 不必关心对象存储上传的细节。

这六份材料恰好一一对应最终文件的六个组成部分：`split_files` 提供段文件字节，`serialized_split_fields` 与恢复元数据成为两个命名 payload，`hotcache_bytes` 进入尾部热区，`split_attrs` 与 `tags` 则被 `create_split_metadata` 搬进 `SplitMetadata`。换句话说，打包阶段已经把「数据」与「元数据」两件事分好了家：前者留在这六份材料里等待拼装，后者以 `SplitAttrs` 为载体走 metastore 那条路。两条路在 `Uploader::prepare_split_for_upload` 里才重新汇合——那时 `footer_range` 被算出来并回填进元数据，文件与账本终于对上。

## 数据结构长什么样

### Packager actor 的三个字段

`Packager` 持 `actor_name`、`uploader_mailbox`、`tag_fields: Vec<NamedField>`。`tag_fields` 来自 doc mapper 的配置，决定哪些字段要抽 tag。它的 `ObservableState` 是空元组，没有自己的计数器；队列容量 `Bounded(1)`——一次只处理一个 `IndexedSplitBatch`，因为打包是重活，堆积没有意义。`actor_name` 只是一个字符串标签，用来区分主索引管道的 `Packager` 与合并管道的 `MergePackager`：两者共用同一段实现，只是实例名不同。`task_metrics_label()` 用 `to_task_metrics_label(actor_name)` 把这个名字转成指标标签，让两类打包的耗时能被分开观察。退役快、状态少、可复用，是这段 actor 设计的三个关键词。

### PackagedSplit 的六个字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `serialized_split_fields` | `Vec<u8>` | 字段名、类型、可搜索/可聚合标记的序列化结果 |
| `split_attrs` | `SplitAttrs` | 统计与身份，随数据一路带到 SplitMetadata |
| `split_scratch_directory` | `TempDirectory` | 源目录，Uploader 从里面读文件字节 |
| `tags` | `BTreeSet<String>` | tag 存在标记与值项 |
| `split_files` | `Vec<PathBuf>` | 排序后的必要文件路径 |
| `hotcache_bytes` | `Vec<u8>` | 首次搜索必读集的序列化缓存 |

这张表也是理解「打包与上传分离」的关键：六份材料里没有任何一个对象存储客户端或上传句柄，全是纯数据与本地路径。正因为如此，同一份 `PackagedSplit` 可以被不同的上传策略消费——普通索引上传到本地 split store，合并管道则把新 split 直接交给 sequencer 排序。

### 打包文件的尾部布局

`SplitPayloadBuilder::get_split_payload` 按严格顺序追加：先每个 `split_files` 的路径作为一个 `FilePayload`，再追加 `SPLIT_FIELDS_FILE_NAME` 的字段元数据字节，再追加 `SPLIT_RECOVERY_METADATA_FILE_NAME` 的恢复元数据字节（可选），最后 `finalize(hotcache)` 把尾部 footer 拼上。footer 的内容依次是：`BundleFileRangesVersions::serialize(&bundle_file_ranges)` 的字节、元数据长度的 4 字节小端、`hotcache` 字节、hotcache 长度的 4 字节小端，可选再有 footer trailer。`footer_range` 从 `current_offset`（正文结束处）到 footer 结束处——这个范围被回填进 `SplitMetadata.footer_offsets`，搜索侧据此一次范围请求读到整个尾部。元数据放在尾部固定区域，是为了让远端读取能先拿索引再取正文。

`BundleFileRanges` 本身只是一个 `HashMap<PathBuf, Range<u64>>`：每个逻辑文件名（段文件、`fields`、恢复元数据等）映射到它在 split 文件里的字节范围。`BundleFileRangesVersions::serialize` 给这份映射套一层版本号，让格式演进时读取方可以按版本选择解析方式。搜索侧 `BundleStorage` 打开文件后，memory 里驻留的就是这张表——下次要读某个段文件，只需按范围发一次 `get_slice`。表小、可缓存、能随机定位，这三点决定了它适合放在尾部。

至于 `footer_range` 本身，它是 `Range<u64>`，由 `SplitPayloadBuilder.current_offset` 在拼装时累加得出：正文结束时 `current_offset` 就是 footer 的起点，加上 `footer_bytes.len()` 就是终点。这个范围被写进 `SplitMetadata.footer_offsets`，成为 metastore 里那条小记录的一个字段——搜索计划拿到它就等于拿到了「去哪里读索引」的地址。

<figure class="wiki-viz" data-viz="quickwit-packager-bundle-layout" data-kind="struct-layout" data-title="打包文件的正文块与尾部 footer 排列"></figure>

## 怎么实现的

### 第一步：process_indexed_split 的硬断言

`Packager::process_indexed_split` 先 `load_metas()` 再 `assert_eq!(segments.len(), 1)`。这不是普通校验失败，而是断言——它表达的是「一个 split 恰好一个段」这条不变量。若上游因 bug 产出了多段索引，这里会直接 panic，坏 split 不可能被静默上传。

### 第二步：Handler 里的 publish lock 检查

`Handler<IndexedSplitBatch>::handle` 先把 batch 里所有 split id 收集成 `Vec<String>` 用于 debug 日志，打一条 `start-packaging-splits`，然后 `fail_point!("packager:before")`。循环里每个 split 打包前都检查 `batch.publish_lock.is_dead()`——若锁已死（例如重分片时 source 杀了锁），打一条 info 后直接 `return Ok(())`，这一批全部跳过。这是打包阶段的放弃检查：既然发布注定不会发生，就没必要浪费 IO 去打包。

### 第三步：逐个 create_packaged_split

每个 split 走 `create_packaged_split`：先 `list_split_files` 清点路径，再建 `reader_builder().reload_policy(ReloadPolicy::Manual)` 的 index reader，取 `fields_metadata()`，对每个 tag field 抽 term，每步之间夹 `ctx.record_progress()` 让 actor 知道还在推进。打包是长活，进度记录让监管层不会误判为卡死。

### 第四步：try_extract_terms 的类型分支

`try_extract_terms` 先累加所有倒排索引的 `num_terms()`，超过阈值就 bail。逐个 term 用 `terms_streamer.next()` 读 `(term_data, _)`，按 `named_field.field_type` 分派：数值类型读前 8 字节并用 `u64_to_i64` / `u64_to_f64` 转换，Bool 只认 0/1，Bytes bail，其余按 UTF-8。任何非法 term 都让整字段抽取失败——宁可少一个 tag，也不能注册错误的 tag 导致剪枝漏搜。

### 第五步：build_hotcache 记录必读集

`build_hotcache` 打开 `MmapDirectory` 后调 `write_hotcache`。后者用 `DebugProxyDirectory::drain_read_operations` 拿到所有读切片，按文件路径分组，对每个索引文件写进 `StaticDirectoryCacheBuilder`。注释确认 term 词典索引和 docstore 索引必进，过大的切片跳过。结束时 hotcache 是内存里的一段 `Vec<u8>`，还没写进 split 文件。

### 第六步：字段元数据序列化

`serialize_fields_metadata` 把每个 `FieldMetadata` 转成 `ListFieldsEntry`，按 name 与 type 排序后塞进 `ListFieldsMetadata`，调它的 `serialize()`。`Type::Custom` 走 `unimplemented!`——这是 quickwit mapping 能表达的类型的显式边界。`num_splits: 0` 的注释说明它由搜索 leaf 读取时填充，打包阶段不知道这个值。

### 第七步：组装 PackagedSplitBatch

所有 split 打包完后，`Handler` 调 `PackagedSplitBatch::new(packaged_splits, checkpoint_delta_opt, publish_lock, merge_task_opt, batch_parent_span)` 发给 Uploader。构造器有两条断言：批次至少含一个 split，且所有 split 属于同一个 `index_uid`——后者用 `tuple_windows()` 两两比对。这两条不变量让下游 `index_uid()` 可以安全地取第一个 split 的值。

### 第八步：Uploader 里才真正拼成文件

`prepare_split_for_upload` 调 `create_split_metadata` 得到 `SplitMetadata`（此时 footer_offsets 还是默认值），再 `create_split_recovery_metadata` 序列化恢复元数据，最后 `SplitPayloadBuilder::get_split_payload(&split_files, &serialized_split_fields, Some(&recovery_bytes), &hotcache_bytes)` 拼出 `SplitPayload`。然后把 `split_payload.footer_range` 回填进 `SplitMetadata.footer_offsets`。这一步说明 Packager 准备的六份材料正好对应文件布局的六个组成部分：段文件、字段元数据、恢复元数据、hotcache，加上统计与 tag 进入元数据。

### 第九步：footer trailer 的可选开关

`SplitPayloadBuilder::finalize` 读 `QW_ENABLE_SPLIT_FOOTER_TRAILER` 环境变量（默认 false）决定是否追加 trailer。trailer 由 `serialize_split_footer_trailer(current_offset)` 生成，记录正文结束偏移，让 `locate_split_footer_range` 能优先走快速路径。这是 f09 讲过的机制：新 trailer 优先，旧布局回退。

### 第十步：空 split 的直通路径

`Handler<EmptySplit>` 把 `EmptySplit` 原样转给 Uploader，不打包。空批次只有 checkpoint 需要推进，没有文件要上传。这条路径与序列化器的空 split 直通对接，让位点穿透整条链。

### 第十一步：从测试看 tag 抽取的口径

`test_packager_simple` 构造一个带 `tag_str`、`tag_many`、`tag_u64`、`tag_i64`、`tag_f64`、`tag_bool` 的索引，打包后断言 tag 集合恰好包含 `tag_bool!`、`tag_bool:true`、`tag_str:value` 等十项。`tag_many` 因为每个文档值不同（9 个值超过测试阈值 6）而整体放弃——测试直接验证了这个取舍。这个测试是理解「tag 抽取失败只影响剪枝、不影响正确性」的最好入口。

<figure class="wiki-viz" data-viz="quickwit-packager-hotcache-timeline" data-kind="timeline-gantt" data-title="一次打包里清点、抽 tag、建 hotcache 与拼装的时序"></figure>

## 一次操作里数据怎么变

以「一个带两个 tag 字段的 split 从 IndexedSplit 到 PackagedSplit」为例：

| 步 | 触发 | Packager 内部 | 产物 |
|---|---|---|---|
| 0 | 收到 `IndexedSplitBatch` | 收集 split id 打日志，过 `fail_point` | — |
| 1 | `publish_lock.is_dead()` | 活：继续；死：整批跳过 | — |
| 2 | `load_metas` + 断言 | 确认恰好一个段 | — |
| 3 | `list_split_files` | `meta.json` + 存在的段文件，排序 | 路径清单 |
| 4 | tag 抽取 | `tag_str` 成功、`tag_many` 超阈值放弃 | `BTreeSet<String>` |
| 5 | `build_hotcache` | 记录倒排索引与 docstore 的必读切片 | `hotcache_bytes` |
| 6 | `serialize_fields_metadata` | 字段名/类型/标记排序序列化 | `serialized_split_fields` |
| 7 | `PackagedSplit` 组装 | 六份材料齐备 | 中间产物 |
| 8 | `PackagedSplitBatch::new` | 两条断言通过后发 Uploader | 批次 |

第 4 步是关键：`tag_many` 的 9 个不同值超过测试阈值 6，整个字段不注册任何 tag。这不是错误——搜索仍会返回正确结果，只是无法用这个 tag 剪枝。第 5 步的 hotcache 与第 6 步的字段元数据在此时都是内存字节，还没有写进任何文件；真正的文件拼装在 Uploader 里发生。

### 从目录到文件的字节搬运

`split_files` 里的每个路径在 `get_split_payload` 里变成 `FilePayload`，它记录路径与长度，上传时通过 `FsBuilder::offset/length` 按范围流式读——不会把整个文件读进内存。字段元数据与恢复元数据是小字节数组，直接拷进 payload 列表。footer 是最后一段，由 `BundleFileRanges`（文件名到字节范围的映射）加 hotcache 加两个长度字段组成。所有 payload 拼起来就是对象存储上的 split 文件，`footer_range` 精确标出尾部位置。

### 为什么元数据要放在尾部

搜索侧 `BundleStorage::open_from_storage` 先 `locate_split_footer_range` 拿到尾部范围，一次 `get_slice` 读出 `BundleFileRanges` 与 hotcache。有了文件范围映射，后续要读哪个段文件就直接按偏移去取——「先拿索引再取正文」的顺序因此成立。若元数据放在文件头，打开 split 就需要先读头、再跳转读尾，至少两次范围请求。尾部布局把这两次压成一次。

### publish lock 的放弃检查为什么在打包前

打包是这之后最耗 CPU 与 IO 的动作。如果锁已死，说明这一代管道已经被重分片替代，打包出来的 split 永远不会发布。早点放弃既省资源，也避免把过期数据写进对象存储。`packager.rs` 里那句 `// TODO: Remove the junk right away?` 说明临时目录里的半成品现在不立即清理，留给 `TempDirectory` 的生命周期处理。

## 关键取舍

**单段硬断言 vs 容忍多段。** `assert_eq!(segments.len(), 1)` 让多段索引在打包前 panic，而不是打包出一个搜索侧预期之外的文件。换来的是搜索侧可以假设一个 split 只有一个段，代价是上游必须保证单段——这个约束由 `single_segment_index_writer` 在 builder 阶段就满足。

**tag 超限放弃 vs 截断。** 超过 `MAX_VALUES_PER_TAG_FIELD` 就整个字段不注册 tag，而不是只取前 1000 个值。截断会让 tag 集合看起来完整但实际漏值，可能导致剪枝遗漏；整体放弃是保守但正确的选择。

**打包与上传分离 vs 一并完成。** Packager 只准备材料，Uploader 才拼文件与上传。这让打包 actor 不必持有对象存储客户端，也让它能被索引管道与合并管道复用；代价是多一层中间结构 `PackagedSplit`。

**footer 尾部布局 vs 头部布局。** 尾部让打开 split 只需一次范围请求，代价是写 split 时必须先知道所有正文的大小才能算偏移——`SplitPayloadBuilder` 用 `current_offset` 累加解决了这一点。

**不压缩只拼接 vs 真正压缩。** 这里的「打包」是 bundling：段文件字节原样拼接，不做 zstd 压缩。压缩交给 tantivy 自己的段格式与 compressor；打包层保持字节透明，让范围读取与偏移计算保持简单。

## 边界与常见误解

**误解一：以为打包会压缩字节。** 不会。`SplitPayloadBuilder` 只是把 payload 按顺序拼接，「打包」指 bundle 而非 compress。

**误解二：以为多段索引也能打包。** 不能。`assert_eq!(segments.len(), 1)` 会直接 panic——一个 split 必须恰好一个 tantivy 段。

**误解三：以为文件清单是目录 `ls` 出来的。** 不是。它来自 `index_meta.list_segment_files()` 加 `try_exists()`，tantivy 列出的可选组件不一定存在，所以必须逐个查存在性。

**误解四：以为 tag 超限会截断到前 1000 个。** 不。整个字段放弃，只打一条 warn，结果正确性不受影响，剪枝能力受损。

**误解五：以为 `bytes` 字段能当 tag。** 不能。`try_extract_terms` 对 `FieldType::Bytes` 直接 bail。

**误解六：以为 hotcache 是整个索引的缓存。** 不是。它是首次搜索必读的切片集合——倒排索引与 docstore 的关键部分，过大的切片会被跳过。

**误解七：以为 footer 在文件头部。** 在尾部。`footer_range` 记录正文结束到 footer 结束的字节范围，让一次范围请求就能读到元数据。

**误解八：以为 Packager 直接上传文件。** 不。它只产出 `PackagedSplit`，由 Uploader 调 `SplitPayloadBuilder` 拼文件并上传。

**误解九：以为 `num_splits` 在打包时填好。** 不是。`ListFieldsEntry.num_splits` 留 0，由搜索 leaf 读元数据时填充。

**误解十：以为 `publish_lock.is_dead()` 只影响单个 split。** 它让整个批次跳过——检查在循环里，一旦锁死，`return Ok(())` 丢弃全部剩余 split。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-indexing/src/actors/packager.rs` | `Packager` / `process_indexed_split` | 打包 actor 与单段断言 |
| 同上 | `list_split_files` / `create_packaged_split` | 文件清点、tag 抽取与 hotcache |
| 同上 | `try_extract_terms` / `MAX_VALUES_PER_TAG_FIELD` | tag 超限放弃机制 |
| `quickwit/quickwit-indexing/src/models/packaged_split.rs` | `PackagedSplit` / `PackagedSplitBatch` | 中间产物与批次不变量 |
| `quickwit/quickwit-storage/src/split.rs` | `SplitPayloadBuilder` / `get_split_payload` | 单文件拼接与 footer_range |
| `quickwit/quickwit-directories/src/hot_directory.rs` | `write_hotcache` | 首次搜索必读集生成 |
| `quickwit/quickwit-storage/src/bundle_storage.rs` | `BundleFileRanges` | 文件名到字节范围的映射 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-indexing/actors/packager.rs` 与 `quickwit-storage/src/split.rs`。
- [Quickwit split 格式文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)：bundle 文件与 footer 的最终布局。
- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`IndexMeta::list_segment_files` 与段文件组成。

## 与主核 / AI 的关系

主核把磁盘页按固定大小组织、页头放元数据，读写都按页对齐；quickwit 把 split 组织成「变长正文 + 尾部固定 footer」，偏移表在尾部而非头部。两者都在解决同一件事：让读方能快速定位内容，但主核优先原地更新的规整性，quickwit 优先对象存储上的一次范围读。

三条启示：**其一，打包层的职责要窄**——Packager 只准备材料不上传，让重活可复用、可观测。**其二，保守的失败优于看似完整的成功**——tag 超限整体放弃、多段直接断言，都避免了「看起来对但实际漏」的隐蔽错误。**其三，把索引放在尾部是一次范围读换来的设计**——元数据与正文的相对位置不是随便选的，它由访问模式反推。给 agent 设计数据文件时，这三条同样成立：职责收窄、失败保守、布局由读取路径决定。
