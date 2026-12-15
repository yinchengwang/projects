---
project: chroma
feature: record-segment-flusher
title: RecordSegmentWriter 与记录段刷盘：合拢后封段不再修改
page_type: feature
schema_version: 2
refs:
  - path: rust/segment/src/blockfile_record.rs
    symbols: [RecordSegmentWriter, RecordSegmentWriterShard, RecordSegmentFlusher, RecordSegmentFlusherShard, apply_materialized_log_chunk, MAX_OFFSET_ID]
  - path: rust/segment/src/bloom_filter.rs
    symbols: [BloomFilterManager, BloomFilter, BloomFilterFlusher, commit]
  - path: rust/blockstore/src/types/writer_options.rs
    symbols: [BlockfileWriterOptions, fork, ordered_mutations, with_cmek]
  - path: rust/types/src/segment.rs
    symbols: [Segment, new_shard, get_shards]
  - path: rust/segment/src/types.rs
    symbols: [ChromaSegmentFlusher, flush_key]
---

# RecordSegmentWriter 与记录段刷盘：合拢后封段不再修改

## 先讲个场景

一批 10 万条写入进了 worker：新增、更新、删除混在一起，用户 id 还是乱序的。如果把这些变更直接打进已经落盘的文件，你需要处理页分裂、原地覆盖、并发读者看到半更新状态这一整套麻烦。Chroma 的做法不是这样：它先把这一批变更物化成一张「最终状态表」，交给 `RecordSegmentWriter` 在内存里攒成四个全新的 blockfile，攒完了 `commit` 成 `RecordSegmentFlusher`，再由 flusher 一次性写到对象存储，得到一组新的文件路径。旧文件一个字节都不动，新文件写出去之后也再不修改。

这个「写满即封闭」的纪律带来一个很强的性质：任何时刻开始读的读者，只要拿到某个版本的 `file_path` 清单，就能一直读到一致的内容——不会有另一个写者在背后改动它正在读的文件。多个读者可以并发持有同一个段，彼此不需要锁。代价是每次写入都要产生一整批新文件，靠后台 compaction 回收旧版本。

这一页要讲清楚这条链路：`RecordSegmentWriter` 怎么从 `Segment` 构造、物化日志怎么在分片上应用、`commit` 为什么是两个阶段的交界、以及 flusher 到底把哪些文件键写到了对象存储。最后解释为什么「已封闭段能被任意多读者并发读」不是一句架构宣传，而是由 `commit(self)` 的签名与 `Option<BlockfileWriter>` 的 `take()` 共同保证的。

<figure class="wiki-viz" data-viz="chroma-rsf-layers" data-kind="layer-graph" data-title="RecordSegmentWriter 与 Flusher 的先后交接：同一份数据在四层各存一份"></figure>

## 一句话职责

`RecordSegmentWriter` 把物化后的记录变更按 `RecordSegmentWriterShard` 并行应用进四个内存 blockfile（id 双向映射、数据记录、offset 水位）与一个 bloom filter，`commit(self)` 消费自身、`take()` 出每个 writer 交给 `RecordSegmentFlusher`；flusher 再把不可变 blockfile 刷到对象存储，返回按逻辑键分组的路径清单，此后这个段版本只读不改。

## 机制是什么

### writer 是段的「可变视图」，flusher 是「持久化句柄」

`RecordSegmentWriter` 只有三个字段：`shards: Vec<RecordSegmentWriterShard>`、`pub id: SegmentUuid`、`segment: Segment`。源码在 `segment` 字段上留了 TODO：`SegmentUuid` 与 `segment.id` 冗余，将来要删。这个 TODO 本身说明 writer 是围绕一个已有 `Segment` 描述构造出来的，而不是凭空建段。

`from_segment` 先调 `segment.get_shards()` 拿到分片描述，再对每个 shard 造一个 `RecordSegmentWriterShard::from_segment` future，用 `futures::future::try_join_all` 并发等待。所以 shard 数是段元数据的属性，不是写入器硬编码的常量。`create_new_shard(&mut self, collection, blockfile_provider, bloom_filter_manager)` 则通过 `self.segment.new_shard()` 生成新分片描述、构造 writer shard 并 push 进 `shards`——扩容时 writer 自身是可变的，但一旦 commit，这份可变性就被消费掉了。

`commit(self)` 的 `self` 按值接收，这是整个不可变性故事的起点：调用之后你手里不再有 writer，只有 flusher。flusher 持有的是 `BlockfileFlusher` 而非 `BlockfileWriter`，源码里没有任何从 flusher 回到 writer 的路径。已经进入 flusher 的 blockfile 在类型层面就不能再 `set` 或 `delete`。

### 四个 blockfile 与一个水位

`RecordSegmentWriterShard` 的字段按用途分成三组。第一组是四个 `Option<BlockfileWriter>`：`user_id_to_id`、`id_to_user_id`、`id_to_data`、`max_offset_id`——用 `Option` 是为了 `commit` 时能 `take()` 出来。第二组是 `max_new_offset_id: Arc<AtomicU32>`，记录本批写入引入的最大 offset id。第三组是身份与辅助结构：`id: SegmentUuid`、`bloom_filter: Option<BloomFilter<str>>`、`bloom_filter_manager: Option<BloomFilterManager>`、`prefix_path: String`。

源码注释解释了为什么 offset id 水位单独占一个 blockfile：`// TODO: for now we store the max offset ID in a separate blockfile, this is not ideal, we should store it in metadata of one of the blockfiles`。这不是设计上的最优解，而是当前实现的选择——水位必须落盘，否则下批写入不知道从哪里分配 offset id，但作者承认它应该塞进某个 blockfile 的元数据里。

### 从已有文件路径 fork，还是从头建

`RecordSegmentWriterShard::from_segment` 先检查 `segment.r#type != SegmentType::BlockfileRecord` 并返回 `InvalidSegmentType`。随后按 `segment.file_path` 是否已有内容分两条路：

- **新段**：用 `BlockfileWriterOptions::new(prefix)` 直接建四个空的 blockfile writer。
- **已有段（compaction/fork 场景）**：从 `file_path` 里取 `USER_ID_TO_OFFSET_ID`、`OFFSET_ID_TO_USER_ID`、`OFFSET_ID_TO_DATA`、`MAX_OFFSET_ID` 四个路径，用 `Segment::extract_prefix_and_id` 拆出前缀与 UUID，校验四个前缀一致（不一致返回 `InvalidPrefixPath` 类错误），再对每个旧 UUID 调 `BlockfileWriterOptions::new(prefix).fork(uuid)` 建 writer。`MissingFile` 与 `IncorrectNumberOfFiles` 两个错误变体分别兜住「键缺失」与「shard 数不匹配」。

`BlockfileWriterOptions` 定义在 `rust/blockstore/src/types/writer_options.rs`，带 `mutation_ordering`（默认 `Unordered`）、`fork_from`、`prefix_path`、`max_block_size_bytes`、`cmek` 五个字段。`ordered_mutations()` 的文档明确写：调用方必须按 key 升序提供 mutation，否则实现可以报错；`fork(Uuid)` 把 `fork_from` 设成某个已有 blockfile。记录段用的是默认无序模式——因为物化日志的 user id 顺序不可控；元数据段的稀疏索引用 `ordered_mutations()`——因为 positing 按 offset id 升序写。

### bloom filter 是可选快路径，不是正确性依赖

`BloomFilterManager` 用 `BloomFilterScope` 决定哪些集合启用 bloom filter：`None` 全关、`All` 全开、`Some(ids)` 只对显式列出的 collection UUID 开。`is_enabled_for_collection` 在 writer 构造期决定是否注入 `bloom_filter`。`AddNew` 分支里 `bf.insert(log_record.get_user_id())`；删除分支**不移除**——测试注释直说 `Deleted IDs are still in the bloom filter (can't remove from BF)`。所以这个 filter 只能做「肯定不存在」的否定判断，假阳性由查询层再查 blockfile 消除。

`BloomFilterManager::commit(bf, &prefix_path)` 做两件事：按 `{prefix}/bloom_filter/{id}` 生成存储路径，把 filter 的 `deep_clone()` 插进内存缓存，再 `bf.into_bytes(storage, path)` 产出一个 `BloomFilterFlusher`。读路径上 `get(path, allow_storage_fetch)` 先查缓存，缓存未命中且允许时从存储拉取并回填。注意这里的缓存是「写后即热」：刚 commit 的 filter 已在缓存里，同一进程内的后续读不用等对象存储 GET。

<figure class="wiki-viz" data-viz="chroma-rsf-flow" data-kind="flow-chart" data-title="物化日志按四种操作分叉：AddNew、Update/Overwrite、Delete、Initial 各改哪几个 blockfile"></figure>

## 数据结构长什么样

### writer  shard 的字段布局

| 字段 | 类型 | 作用 | commit 时的去向 |
|---|---|---|---|
| `user_id_to_id` | `Option<BlockfileWriter>` | 用户 id → offset id | `take()` → commit → flusher |
| `id_to_user_id` | `Option<BlockfileWriter>` | offset id → 用户 id | `take()` → commit → flusher |
| `id_to_data` | `Option<BlockfileWriter>` | offset id → `DataRecord` | `take()` → commit → flusher |
| `max_offset_id` | `Option<BlockfileWriter>` | 全局水位，键为 `MAX_OFFSET_ID` | `take()` → commit → flusher |
| `max_new_offset_id` | `Arc<AtomicU32>` | 本批最大新 id，`fetch_max` 聚合 | 写入 `MAX_OFFSET_ID` 后丢弃 |
| `id` | `SegmentUuid` | 段身份 | 带进 flusher shard |
| `bloom_filter` | `Option<BloomFilter<str>>` | 用户 id 否定查询 | `manager.commit` → flusher |
| `bloom_filter_manager` | `Option<BloomFilterManager>` | 序列化与缓存 | 仅 commit 时用一次 |
| `prefix_path` | `String` | 对象存储前缀 | 传给 bloom filter 路径生成 |

四个 `Option` 是因为 `commit(mut self)` 要逐个 `take()`，拿走后原字段变成 `None`。这是 Rust 里表达「所有权转移且不能复用」的惯用写法：编译器保证同一个 writer shard 不可能被 commit 两次。字段顺序本身也透露了写入优先级：两张 id 映射先建，数据记录随后，水位表单独，bloom filter 与 manager 收尾。构造 writer shard 时四个 blockfile 都通过 `blockfile_provider.write::<K, V>(options)` 按各自的类型参数创建——`user_id_to_id` 是 `<&str, u32>`，`id_to_user_id` 是 `<u32, String>`，`id_to_data` 是 `<u32, &DataRecord>`，`max_offset_id` 是 `<&str, u32>`。泛型参数就是落盘时的键与值类型，编译器在写入点检查 `set`/`delete` 的参数是否匹配。

`Arc<AtomicU32>` 的选择也值得展开。writer shard 实现了 `Clone`，源码注释说这些 `Option` 是「so that we can take() them when we commit」。如果水位用一个裸 `u32`，clone 出来的 writer 之间就会各自计数；用 `Arc` 则所有 clone 共享同一个计数单元。`fetch_max` 而不是普通赋值，是因为一批日志内多条 `AddNew` 乱序到达，必须先取最大值才能保证水位不回退。

### flusher  shard 的字段布局

`RecordSegmentFlusherShard` 的字段是 `id: SegmentUuid`、四个 `BlockfileFlusher`（`user_id_to_id_flusher`、`id_to_user_id_flusher`、`id_to_data_flusher`、`max_offset_id_flusher`）、`serialized_bloom_filter: Option<BloomFilterFlusher>`。对照 writer shard 的字段表可以发现：每一份可变 writer 都有一份不可变 flusher 对应，唯独 `max_new_offset_id` 这个计数不在 flusher 里——它已经被固化成 `max_offset_id` blockfile 里的一个值。

`RecordSegmentFlusher` 本身只有 `shards: Vec<RecordSegmentFlusherShard>` 与 `pub id: SegmentUuid`。`count()` 把所有 shard 的 `id_to_user_id_flusher.count()` 相加，得到段内的记录数——用反向映射的行数而不是 `id_to_data`，因为两者在正常状态下行数相等，但反向映射是 bloom filter 之外最稳定的计数源。

### 落盘后的五个逻辑键

`RecordSegmentFlusherShard::flush` 返回的 `HashMap<String, Vec<String>>` 固定包含五个键（bloom filter 启用时）：

| 逻辑键 | 常量 | 来源 |
|---|---|---|
| `user_id_to_offset_id` | `USER_ID_TO_OFFSET_ID` | `flush_key(prefix, user_id_to_id_flusher.id())` |
| `offset_id_to_user_id` | `OFFSET_ID_TO_USER_ID` | `flush_key(prefix, id_to_user_id_flusher.id())` |
| `offset_id_to_data` | `OFFSET_ID_TO_DATA` | `flush_key(prefix, id_to_data_flusher.id())` |
| `max_offset_id` | `MAX_OFFSET_ID` | `flush_key(prefix, max_offset_id_flusher.id())` |
| `user_id_bloom_filter` | `USER_ID_BLOOM_FILTER` | `serialized_bloom_filter.path()` |

`flush_key(prefix_path, id)` 在 `rust/segment/src/types.rs` 里：前缀为空返回 uuid 字符串（兼容历史集合），否则返回 `{prefix}/{id}`。上层 `ChromaSegmentFlusher::flush` 对三变体分派，record 这一支最终把这个 map 交回 worker，写进集合版本的 segment 信息里。**路径清单就是封段契约：一旦写进去，这些文件不会再被改写。**

五个键的名字本身就是数据字典：`user_id_to_offset_id` 回答「这个用户 id 对应哪个内部编号」，`offset_id_to_user_id` 回答反向问题，`offset_id_to_data` 回答「这个编号的完整记录是什么」，`max_offset_id` 回答「分配到了哪里」，`user_id_bloom_filter` 回答「这个用户 id 肯定不存在吗」。前三个构成 record 段的主体查询路径，第四个服务于写入分配，第五个是可选加速。reader 侧的 `RecordSegmentReaderShard` 恰好按前四个键加载四个 `BlockfileReader`，bloom filter 路径单独记在 `bloom_filter_path` 字段里——写侧五个键与读侧五个字段一一对应，没有多余也没有遗漏。

这个对应关系还解释了为什么 record 段的文件数不会随记录数增长：blockfile 是「很多记录装在一个文件里」的容器，文件数取决于 shard 数与 fork 次数，不取决于单条记录。10 条记录和 1000 万条记录都可能只有四个 blockfile 路径，只是文件体积不同。这也是为什么 `Segment.file_path` 的值用 `Vec<String>` 而不是单字符串——它装的是同一逻辑键下多个 shard 的文件，而不是多条记录。

<figure class="wiki-viz" data-viz="chroma-rsf-struct" data-kind="struct-layout" data-title="writer shard 与 flusher shard 的字段逐项对照：四个 Option 被 take 后交给谁"></figure>

## 怎么实现的

### 第一步：从 Segment 描述展开分片并发构造

`RecordSegmentWriter::from_segment` 接收 `tenant`、`database_id`、`segment`、`blockfile_provider`、`cmek`、`bloom_filter_manager` 六个参数。它先 `segment.get_shards()`，失败映射成 `RecordSegmentWriterShardCreationError::SegmentShard`；然后对每个 shard 生成 `RecordSegmentWriterShard::from_segment` future，用 `try_join_all` 并发等待；最后组装 `{shards: writer_shards, id: segment.id, segment: segment.clone()}`。这里没有事务、没有锁——分片之间彼此独立，失败时整个 `try_join_all` 返回错误，已经构造出来的 writer shard 被丢弃。

### 第二步：新段与已有段走不同的 blockfile 构造路径

`RecordSegmentWriterShard::from_segment` 的类型检查在第一行：非 `BlockfileRecord` 直接 `InvalidSegmentType`。随后看 `segment.file_path`：为空走 `BlockfileWriterOptions::new(prefix)` 建四个新 blockfile；非空则逐个从 `file_path` 取四个键的路径、拆前缀与 UUID、校验前缀一致性，再用 `.fork(uuid)` 建 writer。fork 语义是「以旧 blockfile 为底，叠加本次 mutation」，不是复制一份完整数据——底层 blockstore 的 root writer 会共享未改动的块。

`cmek` 通过 `BlockfileWriterOptions::with_cmek` 传到每个 blockfile，实现客户自带密钥的加密写。bloom filter manager 则被 clone 进 shard，因为每个 shard 都可能需要序列化自己的 filter。

### 第三步：物化日志按四种操作改四个 blockfile

`apply_materialized_log_chunk` 先为每个 shard 找对应的 `RecordSegmentReaderShard`（`record_segment_reader.shards.get(idx).cloned()`），再把 `shard`、`partitioned`、`shard_reader` 三者 zip 成 future 并发执行，最后 `try_join_all`。源码留着 `// TODO: Limit concurrency?`——这是已知的并发度风险点。

每条日志先 `hydrate(record_segment_reader)` 补出完整数据记录，然后按 `MaterializedLogOperation` 分四路：`AddNew` 写四个 blockfile 并 `bf.insert`；`UpdateExisting | OverwriteExisting` 只删旧 `id_to_data` 再写新值，源码注释解释「Offset id and user id do not need to change. Blockfile does not have Read then write semantics so we'll delete and insert」；`DeleteExisting` 删三张映射但不碰 bloom filter；`Initial` 直接 panic，注释称其为 invariant violation。

### 第四步：水位用 fetch_max 在 shard 内聚合

`AddNew` 分支把 `log_record.get_offset_id()` 与当前 `max_new_offset_id` 比较，取较大者。循环结束前用 `self.max_new_offset_id.fetch_max(max_new_offset_id, atomic::Ordering::SeqCst)` 把本 shard 的最大值写回 `Arc<AtomicU32>`。用 `Arc` 是因为 writer 是 `Clone` 的，多个引用可能观察到同一个计数；用 `SeqCst` 是为了在并发应用时得到一个全局一致的最大值。

`max_new_offset_id` 的初值是 0，注释写明「offset id should start from 1, we use this to indicate no new offset id has been introduced」。commit 时 `if max_new_offset_id > 0` 才写 `MAX_OFFSET_ID`——一批纯更新/删除的写入不会动水位，因为没分配新 id。这个细节避免了「水位被写成 0」的 bug。

### 第五步：commit 把 writer 消费成 flusher

`RecordSegmentWriter::commit(self)` 对每个 shard `Box::pin(shard.commit())` 后 `try_join_all`，返回 `RecordSegmentFlusher { shards, id: self.id }`。`RecordSegmentWriterShard::commit(mut self)` 是最关键的一段：四个 `Option<BlockfileWriter>` 逐个 `take().unwrap().commit()` 得到四个 flusher；若水位大于 0，先在 `max_offset_id` 上 `set::<&str, u32>("", MAX_OFFSET_ID, max_new_offset_id)`；然后 `max_offset_id.commit()`；bloom filter 若有则 `manager.commit(bf, &prefix_path)`；最后组装 `RecordSegmentFlusherShard`。

注意顺序：`set` 水位发生在 `max_offset_id` 这个 blockfile 自己 commit **之前**，所以水位会进这个 blockfile 的同一批 mutation。四个 blockfile 的 commit 都是异步的，但 shard 内部是顺序执行的——先取四个 flusher，再处理水位，再取第四个 flusher。任何一个 commit 出错都会让整个 shard 的 commit 返回错误，上层 `try_join_all` 随后失败，不会产生半成品 flusher 集合。

### 第六步：flusher 刷盘并拼出路径清单

`RecordSegmentFlusherShard::flush` 先 `prefix_path()` 与四个 `id()` 取出路径材料，再并发发起四个 `flush`。每个 flush 成功后，用 `ChromaSegmentFlusher::flush_key` 把 `{逻辑键, 路径}` 插进 `flushed_files`。bloom filter 走 `serialized_bloom_filter.save()`，路径由 `path()` 给出，插在 `USER_ID_BLOOM_FILTER` 键下。`RecordSegmentFlusher::flush` 遍历所有 shard，用 `entry(key).or_insert_with(Vec::new).append(&mut paths)` 把同键路径合并成一个 `Vec<String>`。

这个「按逻辑键聚合 shard 路径」的结构，正好对应 `Segment.file_path: HashMap<String, Vec<String>>` 的类型——flusher 的输出就是下一个版本 segment 的 `file_path`。写回集合版本之后，新的 reader 从这个 map 加载，旧版本的 reader 继续持有旧 map，两者互不干扰。

一个 shard 的 flush 是顺序发起、逐个等待的：四个 `flush` 调用一个接一个 `await`，每个成功后立刻把路径写进 `flushed_files`，任一失败立即返回 Err。多个 shard 之间则由上层 `RecordSegmentFlusher::flush` 顺序遍历——这里没有再用 `try_join_all`。原因不难推断：flush 已经是不可逆的 I/O，并发刷多个 shard 会让失败半途留下部分已上传文件；顺序执行让「已刷了几个 shard」是可追踪的。虽然对象存储不提供跨文件事务，但至少上传顺序是确定的。

bloom filter 的刷盘又多一步：`serialized_bloom_filter.save()` 先把字节写到存储，成功后才把路径插进 `flushed_files`。所以五个键里前四个是 blockfile 的 flush 产物，第五个是 bloom filter 的 save 产物——两者的 I/O 接口不同，但都被抽象成「路径字符串」并入同一个 map。上层拿到 map 后不需要知道哪个键来自哪种存储操作，只要把它写回 `Segment.file_path` 即可。

再往前推一步看 `flush` 与 `commit` 的职责边界。commit 阶段可以重来：如果第一次 `commit` 中途失败，调用方还能从原始 `Segment` 重新 `from_segment` 构造一个全新的 writer 再试；flush 阶段不能重来：对象存储上的路径是确定的，重复 flush 会覆盖或冲突。所以源码把「可以重试的内存构造」放在 commit，把「不可重试的 I/O」放在 flush，并在两者之间用不可变的 `BlockfileFlusher` 做交接。这种切分不是 Chroma 独有的，但在这里被 `Option::take()` 表达得格外清晰——类型系统直接把阶段边界画了出来。

### 水位表与三段对齐

`max_offset_id` 这张表只存一个键：空字符串前缀下的 `MAX_OFFSET_ID`，值是 u32。它不存记录，不参与查询过滤，唯一作用是告诉下一批写入「新的 offset id 从哪里开始」。记录段把用户 id 映射到 u32 的 offset id，这个 u32 是段内身份：HNSW 与 SPANN 的向量位置、`id_to_data` 的 key、元数据索引的 offset 都用同一个 offset id 对齐。如果水位算错，新记录会复用已有 offset id，导致向量指向错误记录——所以这张看似多余的表是三段对齐的基石。

水位在 shard 级由 `Arc<AtomicU32>` 记录，落到磁盘则集中在 `max_offset_id` blockfile 的单个键里。不同 shard 的写入各自 `fetch_max`，但在 flush 后它们会贡献同一个逻辑键下的不同路径；上层查询读水位时取的是所有 shard 路径中的最大值。这种「写入分散、读取归并」的结构与 `Segment.file_path` 的 `Vec<String>` 形态一致。

### 第七步：为什么封段后能被任意多读者并发读

三点共同保证。其一，`commit(self)` 按值消费 writer，调用方手里不再有可写的 writer；四个 `Option` 被 `take()` 后变成 `None`，即使有人保留了旧引用也拿不到 blockfile writer。其二，flusher 只持有 `BlockfileFlusher`，它的 `flush()` 同样按值消费，写完返回的是路径字符串而不是可写句柄。其三，读者从 `Segment.file_path` 构造 `RecordSegmentReaderShard`，加载的是已经落盘的 blockfile；blockfile 本身是 append-only 的不可变结构，更新靠 fork 出新 UUID 而不是原地改。

所以「并发读者不需要锁」的前提不是「我们加了读写锁」，而是「根本没有写者能碰这些文件」。同一版本的段文件路径被任意多个 reader 克隆持有，每个 reader 内部还有 `Arc<OnceCell<Option<BloomFilter<str>>>>` 做 bloom filter 的懒加载，进一步减少重复 GET。

### 第八步：fork 让 compaction 在旧段之上生成新段

compaction 场景里，`from_segment` 看到已有 `file_path`，用 `BlockfileWriterOptions::fork(uuid)` 建 writer。旧 blockfile 的根被当作 base，本次写入只产生差异块，flush 后置新的 UUID 并写回 segment 版本；旧版本的文件保留到 GC 确认无人引用后才删。这就是「写满即封闭」与「存储不会爆炸」之间的平衡：每次写入产生新文件，但底层块共享让新文件不必复制全部数据。

### 第九步：错误分类反映了不可变设计的边界

`RecordSegmentWriterShardCreationError` 有 `InvalidSegmentType`、`MissingFile`、`IncorrectNumberOfFiles`、`InvalidUuid`、`BlockfileCreateError`、`BlockfileOpenError`、`InvalidPrefixPath`、`BloomFilterError` 等变体；`ApplyMaterializedLogError` 有 `BlockfileSet`、`BlockfileDelete`、`BlockfileUpdate`、`Allocation`、`Schema`、`FullTextIndex`、`Materialization`、`BloomFilterSerializationError` 等。前者几乎全是「段描述与文件清单不自洽」——说明构造期就把封段的元数据校验完了；后者是运行期写入失败。两类错误分开，让排障时能定位是「段版本坏了」还是「这次写入没成功」。

### 第十步：reader 侧的对称性

`RecordSegmentReaderShard` 持有 `BlockfileReader<'me, &'me str, u32>`、`BlockfileReader<'me, u32, &'me str>`、`BlockfileReader<'me, u32, DataRecord<'me>>`、一个 `u32` 水位、`bloom_filter_manager`、`bloom_filter_path` 与 `Arc<OnceCell<...>>`。它从 `file_path` 加载四个 blockfile 与水位，和 flusher 写出的五个键一一对应（bloom filter 走单独路径）。`load_id_to_data`、`load_user_id_to_id` 等批量加载方法让上层查询可以一次取多个 offset id，减少往返。写侧四个 blockfile、读侧四个 reader、落盘五个逻辑键——三者的对称性是这个机制最直观的结构证据。

### 第十一步：与集合版本的衔接

flusher 输出的路径 map 不会自己写回集合——`ChromaSegmentFlusher::flush` 只返回 map。真正把它写进集合版本的是 worker 的 compaction/apply 编排：拿到新旧 segment 信息，更新 sysdb 里的 segment 文件路径，并推进集合版本。这个分工让 segment 层保持纯粹：它只负责「把这些 blockfile 落到这些路径」，不负责「哪个版本引用这些路径」。版本切换的原子性由 sysdb 承担，而不是由 blockfile 承担。

## 一次操作里数据怎么变

一批混合写入（新增 `doc-7`、更新 `doc-3` 的文档正文、删除 `doc-1`）走完整链路，看四个 blockfile、水位与 bloom filter 各怎么变。

| 步 | 动作 | `user_id_to_id` | `id_to_data` | `max_new_offset_id` | bloom filter |
|---|---|---|---|---|---|
| 0 | `from_segment` | writer 就位（新段为空或 fork 旧段） | writer 就位 | 0 | manager 按集合开关注入 |
| 1 | `AddNew(doc-7)` | 写 `doc-7 → 101` | 写 `101 → DataRecord` | `fetch_max` → 101 | insert `doc-7` |
| 2 | `Update(doc-3)` | 不变 | delete `42` 再写新值 | 不变 | 不变 |
| 3 | `Delete(doc-1)` | delete `doc-1` | delete `9` | 不变 | `doc-1` 仍在 filter 中 |
| 4 | `commit` | `take()` → `BlockfileFlusher` | `take()` → `BlockfileFlusher` | 101 > 0，写 `MAX_OFFSET_ID=101` | `manager.commit` → `BloomFilterFlusher` |
| 5 | `flush` | 路径写入 `user_id_to_offset_id` 键 | 路径写入 `offset_id_to_data` 键 | 路径写入 `max_offset_id` 键 | 路径写入 `user_id_bloom_filter` 键 |
| 6 | 版本切换 | 新 reader 从新 map 加载 | 同左 | 读到水位 101 | 缓存命中，无需 GET |

第 2 步最值得注意：更新操作**只改 `id_to_data`**，`user_id_to_id` 与 `id_to_user_id` 都不动。因为 offset id 是记录的内部身份，用户 id 不变，映射就不用改。删除操作则必须同时清理三张映射，否则按用户 id 查会拿到已删除记录的 offset id。bloom filter 的滞后在第 3 步留下一个假阳性：`doc-1` 已经删除，但 filter 仍说「可能存在」，查询会多查一次 blockfile 才确认不存在——这是用一点额外读换「filter 本身不用重建」的取舍。

再看失败路径。假设第 4 步里 `id_to_data` 的 blockfile `commit()` 返回了错误：`RecordSegmentWriterShard::commit` 在拿到四个 flusher 后逐个 `match` 检查，遇到第一个 `Err` 立即返回，此时 `max_offset_id` 的 `set` 还没发生，bloom filter 也不会序列化。`try_join_all` 随后把错误传播到 `RecordSegmentWriter::commit`，上层拿不到 flusher，集合版本不会切换。**失败不会留下一个「部分刷盘」的段**——这是两阶段设计在异常路径上的直接收益，也是为什么错误分类里 `BlockfileSet`/`BlockfileDelete` 与构造期的 `MissingFile`/`IncorrectNumberOfFiles` 必须是两类。

最后看一个跨批次的细节。第 6 步之后如果又来一批纯更新（不分配新 id），新的 writer 会从当前 `file_path` fork 出 blockfile，`max_new_offset_id` 保持 0，commit 时不会写 `MAX_OFFSET_ID`，flush 时第四张表仍然会产出一条路径——它指向的是 fork 出来的新水位 blockfile，内容与上一批相同。也就是说「水位不变」不等于「不写水位文件」，而是「写一个内容相同的水位文件」。这正是 fork 语义的体现：新段总是有一整套自己的四个 blockfile，哪怕其中某个的内容与旧段完全一致。读者据此可以放心：同一版本的段内所有路径都属于同一代，不会出现「新段混用旧段某个 blockfile」的情况——除非是有意的块级共享，而那发生在 blockstore 内部，不暴露在 `file_path` 清单上。

把这张表与 `Segment.file_path` 对照还能发现一个规律：每一批写入都会产出五个键各一条新路径，集合版本推进一次；旧的五条路径仍被旧版本的 reader 持有，直到 GC 判定无引用才删除。一次写入的「数据变化」在逻辑上只有三行，在物理上却是一整套新文件加一次版本切换——record 段的全部复杂度，几乎都来自把这两个视角对齐。

<figure class="wiki-viz" data-viz="chroma-rsf-cache" data-kind="cache-hierarchy" data-title="从 writer 内存到对象存储：四层副本逐级下沉，封段后读者只从最上层缓存与最下层文件取"></figure>

## 关键取舍

### 取舍一：`commit(self)` 按值消费，而不是 `commit(&self)`

按值消费让「写完之后不能再写」成为编译期事实。`Option<BlockfileWriter>` 的 `take()` 把所有权交给 flusher，旧 writer 里的字段变成 `None`。代价是 writer 不能复用——一批写入结束后必须重新 `from_segment` 构造新 writer。这正是「写满即封闭」想要的语义：**可变期短且显式，不可变期长且安全**。

### 取舍二：四张映射换双向查询，水位单独一张表

`user_id_to_id` 与 `id_to_user_id` 让两个方向的查询都快，`id_to_data` 存实际内容，`max_offset_id` 存水位。代价是新增要写四处、删除要删三处，且四者之间没有原子性——靠 `try_join_all` 的失败传播保证「要么都构造成功，要么整批失败」。水位单独成表是作者承认的妥协，TODO 明说应该塞进别的 blockfile 元数据。

### 取舍三：bloom filter 只增不减

删除时不移除 id，换来 filter 的追加写语义与缓存稳定性，代价是假阳性累积。随着删除变多，filter 的准确性下降，查询会越来越多地回落到 blockfile 检查。compaction 重建 filter 时才会清掉 stale 项——`live_count`/`stale_count`/`capacity` 这三个日志字段就是用来观察这个退化过程的。

### 取舍四：分片并发无上限

`apply_materialized_log_chunk` 里的 `// TODO: Limit concurrency?` 明说这件事还没做。分片数多时，每个 shard 同时持有四个 blockfile writer，对象存储并发压力随 shard 数线性放大。好处是小集合写入快，坏处是大集合可能压垮后端——这是留给后续优化的一处明确缺口。

## 边界与常见误解

**误解一：以为 `commit` 就把数据写到了对象存储。** 不是。`commit` 只是把内存 writer 变成 `BlockfileFlusher`，真正的 I/O 发生在 `flush()`。两阶段让「构造可重试、落盘不可重试」的边界显式化。

**误解二：以为封段后还能改一条记录。** 不能。writer 已被消费，flusher 只写一次。修改记录要构造新 writer（通常 fork 旧 blockfile）、应用变更、commit、flush、切换集合版本——这就是 compaction 的路径。

**误解三：以为更新操作会改 id 双向映射。** 不会。`UpdateExisting`/`OverwriteExisting` 只删旧 `id_to_data` 再写新值；offset id 与用户 id 都不变。只有 `AddNew` 写双向映射，`DeleteExisting` 删双向映射。

**误解四：以为 bloom filter 能证明记录存在。** 不能。删除后 id 仍在 filter 里，只能用来证明「肯定不存在」，命中时要回 blockfile 确认。

**误解五：以为水位是全局计数器。** `max_new_offset_id` 是每个 shard 一个 `Arc<AtomicU32>`，通过 `fetch_max` 在 shard 内取最大值；全局水位在 commit 时从各 shard 的 `max_offset_id` blockfile 读出。没有跨 shard 的单一原子计数器。

**误解六：以为 `fork` 是复制整个 blockfile。** 不是。`BlockfileWriterOptions::fork(uuid)` 把旧根作为 base，未改动的块共享，只写差异块。这是 compaction 不会把存储撑爆的关键。

**误解七：以为 `MAX_OFFSET_ID` 的值是全局唯一计数器。** 它是「本批写入引入的最大 id」，只有在 `max_new_offset_id > 0` 时才被写入。一批纯删除不会动它，所以 flusher 里第四张表的内容可能与前一批相同——这是有意的，因为水位只记录「分配到了哪里」，不记录「删除到哪里」。

**误解八：以为 bloom filter 的假阳性只来自哈希碰撞。** 更大的来源是删除不移除。碰撞只是概率性的，而 stale id 是确定性的：每删一条记录就多一个假阳性条目，直到下次 compaction 重建 filter 才被清掉。

**误解九：以为 `finish()` 会封段。** 封段只发生在 `commit(self)`。`finish` 是把尚未写完的增量 flush 到 blockfile writer 内部结构的准备动作，之后 writer 仍可 `commit`；真正让 writer 不可写的是 `commit` 按值消费自身。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/segment/src/blockfile_record.rs` | `RecordSegmentWriter` | 三字段外壳，`from_segment`/`create_new_shard`/`commit` |
| `rust/segment/src/blockfile_record.rs` | `RecordSegmentWriterShard` | 四个 `Option<BlockfileWriter>` 与水位、bloom filter |
| `rust/segment/src/blockfile_record.rs` | `apply_materialized_log_chunk` | 四种操作分派，`fetch_max` 聚合水位 |
| `rust/segment/src/blockfile_record.rs` | `RecordSegmentFlusher` / `RecordSegmentFlusherShard` | 不可变句柄与五个逻辑键 |
| `rust/segment/src/blockfile_record.rs` | `MAX_OFFSET_ID` | 水位键，仅在有新 id 时写入 |
| `rust/segment/src/bloom_filter.rs` | `BloomFilterManager` | scope 开关、commit 缓存与 get 回源 |
| `rust/blockstore/src/types/writer_options.rs` | `BlockfileWriterOptions` | `fork`、`ordered_mutations`、`with_cmek` |
| `rust/types/src/segment.rs` | `Segment` / `get_shards` | 分片描述与文件路径清单 |
| `rust/segment/src/types.rs` | `flush_key` | 前缀 + UUID 拼路径 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`RecordSegmentWriter`、`RecordSegmentFlusher` 与 blockfile 的原始实现。
- [Chroma 文档：架构概览](https://docs.trychroma.com/docs/overview/introduction)：segment、compaction 与版本管理的整体设计。
- [Rust `std::mem::take` 文档](https://doc.rust-lang.org/std/mem/fn.take.html)：`Option::take()` 转移所有权语义的标准参考。

## 与主核 / AI 的关系

主核的 WAL + buffer pool 用 LSN 与锁管理实现事务性写入；Chroma 的记录段用「攒批 → 封段 → 切版本」实现最终一致。对照这一页，五条工程启示：

1. **把不可变性做进类型签名。** `commit(self)` 与 `Option::take()` 让「写完不能再写」由编译器保证，比运行时约定更可靠。给 agent 设计有状态对象时，优先用消费式 API 表达阶段转换。

2. **两阶段提交是可重试性的前提。** `commit` 构造可刷盘句柄、`flush` 执行不可重复的 I/O，失败时前者可以重来。给 agent 写多步写入流程时，要把「可重试的纯计算」与「不可重试的副作用」分开。

3. **可选快路径不能变成正确性依赖。** bloom filter 只增不减带来假阳性，但 blockfile 仍是权威数据源。让 agent 引入缓存或过滤器时，必须明确它在失败时退化成什么。

4. **并发度要有上限。** `// TODO: Limit concurrency?` 是一个真实缺口。分片并发能线性提速，也可能线性压垮后端；给 agent 生成并发代码时要显式设置上限。

5. **版本切换与数据落地要分层。** flusher 只返回路径，版本切换交给 sysdb。让 agent 设计多组件更新时，应当指定一份「最终一致凭据」，而不是让每个组件各自宣称完成。
