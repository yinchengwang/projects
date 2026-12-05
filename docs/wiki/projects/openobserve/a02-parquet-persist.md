---
project: openobserve
feature: parquet-persist
title: Parquet 落盘与文件命名契约
page_type: feature
schema_version: 1
refs:
  - path: src/config/src/utils/parquet.rs
    symbols: [new_parquet_writer, generate_filename_with_time_range, parse_time_range_from_filename, PARQUET_MAX_ROW_GROUP_SIZE]
  - path: src/ingester/src/partition.rs
    symbols: [Partition, PartitionFile]
  - path: src/ingester/src/pack.rs
    symbols: [PackWriter, PACK_MAGIC, PackFooter]
  - path: src/ingester/src/wal.rs
    symbols: [check_uncompleted_lock_files, clean_orphan_par_files]
---
## 一句话职责

这条机制负责把「已经冻结但还在内存里」的不可变表写成**不可变的列式文件**，并保证写到一半进程被杀之后能判断出「哪些文件是完整的、哪些必须删掉」。它到「文件出现在 `data_wal_dir/files/` 下并带一个正确的文件名」为止，不负责把文件登记进分布式文件清单（那是 `db::file_list` 的事），也不负责决定合并与删除（那是 B 组）。它要回答的问题是：**一个 memtable 的若干 stream × 若干小时，要变成几个文件、文件名怎么编、崩溃恢复怎么区分完整与半成品。**

## 机制是什么

落盘有两个形态，共用同一段 Parquet 编码逻辑。

**形态一：一 stream 一小时一文件。** `Partition::persist` 拼出的路径是 `{data_wal_dir}/files/{org_id}/{stream_type}/{stream_name}/{writer_idx}/{hour}/{file_name}.par`。`Partition` 内部是 `BTreeMap<Arc<str>, PartitionFile>`，键是「写分区的 hour 字符串」，所以同一小时的行自然落进同一文件。写之前会按 `config::PARQUET_FILE_CHUNK_SIZE`（`100 * 1024` 行）切块——源码里是 `if cur_num_rows > 0 && cur_num_rows + num_rows > config::PARQUET_FILE_CHUNK_SIZE`，即**按行数切、且块边界对齐到 Batch 边界**，不把一个 batch 拆开。

**形态二：一个 memtable 若干 `.pack` 文件。** `PackWriter` 把所有 stream 的 Parquet 字节当作「segment」追加进少数几个大文件，路径是 `{data_wal_dir}/pack/{idx}/{memtable_id}.{seq}.pack`。模块文档写得很清楚：`all streams of a memtable are appended into a few large pack files instead of one parquet per stream × hour`，且 `Each segment is a complete, self-contained parquet file`——pack 只是把完整的 Parquet 文件首尾相接，**没有改 Parquet 格式本身**，所以读侧可以只取一段 offset..offset+length 就能交给 Parquet reader。

**文件名是元数据的一部分。** `generate_filename_with_time_range(min_ts, max_ts, id)` 拼出的格式是 `{min_ts}.{max_ts}.{ider::generate()}_{id}.parquet`；`parse_time_range_from_filename` 反过来按 `.` 切、取前两段解析成 `(min_ts, max_ts)`，切不出四段就返回 `(0, 0)`；`get_memtable_id_from_file_name` 取最后一个 `.` 之前、最后一个 `_` 之后的数字。也就是说**查询侧不必打开文件就能知道它的时间范围**，这是分区裁剪与合并挑文件的基础，代价是文件名格式一旦改了，历史文件的解析要一起改。

**Parquet 写选项由 `new_parquet_writer` 统一决定。** 它设 `set_write_batch_size(cfg.limit.batch_size)`（注释：`in bytes`）、`set_max_row_group_row_count(Some(PARQUET_MAX_ROW_GROUP_SIZE))`（`128 * 1024` 行）、压缩算法从 `cfg.common.parquet_compression` 或调用方传入；对 `_timestamp` 列**刻意关掉字典编码**并改用 `Encoding::DELTA_BINARY_PACKED`——时间戳是单调递增的，delta 编码比字典省得多。若 `write_metadata` 为真，往 footer 里塞四个 `KeyValue`：`min_ts` / `max_ts` / `records` / `original_size`，这就是「不读数据页就能拿到文件统计」的第二条通道（第一条是文件名）。

**Bloom filter 的 NDV 是算出来的。** 源码注释引用 influxdata 的博客并写明 `the optimal number of NDV is 1000, here we use rg_size / NDV_RATIO`：`bf_ndv = min(records, PARQUET_MAX_ROW_GROUP_SIZE)`，超过 1000 就取 `max(1000, bf_ndv / 100)`。字段列表来自 `bloom_filter_fields`，先 `sort` 再 `dedup`——**顺序稳定意味着同样的输入产生同样的 footer 字节**，这为后续按内容比对文件留下了可能。

**崩溃恢复靠 `.lock` 文件。** `ingester/src/wal.rs` 的注释把五个步骤写成了编号清单：写 `.par` → 建 `.lock`（内容是本次产生的文件名列） → 删 `.wal` → `.par` 改名 `.parquet` → 删 `.lock`。于是「进程在哪一步被杀」有四种可区分的残留形态：只有 `.par` 没 `.lock`（第 2 步前被杀，文件不完整，删）；有 `.par` + `.lock`（第 3 步前被杀，文件完整，继续 3/4/5）；有 `.lock` 且 `.par` 已改名（第 4 步前被杀，继续 4/5）；只剩 `.parquet` + `.lock`（第 5 步前被杀，只删 `.lock`）。

## 怎么实现的

**持久化的触发链是 `Immutable::persist` → `MemTable::persist` → `Stream::persist` → `Partition::persist`，逐层把「我要写的那些行」传下去。** `MemTable::persist` 遍历 `self.streams`，把键 `orgId/streamName` 用 `splitn(2, '/')` 拆回两段（拆不出两段就退回调用方传的 `org_id` 与整个键当 stream 名）；`Stream::persist` 遍历各 schema 的 `Partition`；`Partition::persist` 才真正拼路径、切块、写 Parquet。每一层都返回 `(schema_size, Vec<(PathBuf, PersistStat)>)`，把「写了几个文件、多少行、多少字节」一路带上来。

**schema 是逐层合并出来的，不是假定一致。** `Partition::write` 维护 `schema_fields: HashSet<String>`：第一批进来时直接接管 `batch.data.schema()`；后续批次只取「字段名不在集合里」的新字段，用 `self.schema.fields().iter().cloned().chain(new_fields)` 追加到末尾。注意追加顺序是**首次出现顺序**而非字典序——这与 `Partition::read` 返回 `self.schema` 作为读侧 schema 是配套的。写 Parquet 前还要再走一遍 `merge_record_batches("INGESTER:PERSIST", 0, self.schema.clone(), batches)`，把多个 `RecordBatch` 按统一 schema 合并，因为它们的列宽可能不同（有人带了新字段）。源码里还有一处细致的地方：schema 大小变化会 `add`/`sub` 到 `INGEST_MEMTABLE_ARROW_BYTES` 指标上，`Greater` 加、`Less` 减、`Equal` 什么也不做——**内存计量要能双向调整**，否则 schema 反复变化会让指标单调上涨。

**`.par` 是刻意的中间态扩展名。** `Partition::persist` 里 `path.set_extension("par")`，写完后并不改名——改名交给 `wal.rs` 的恢复流程。同时它把 `file_key`（换成 `.parquet` 扩展名的那个路径）与 `file_meta` 插进 `WAL_PARQUET_METADATA` 缓存，这样「文件已写、清单未登记」这段窗口里查询侧也能拿到统计。若是 pack 形态，则 `continue` 跳过落盘，改由 `PackWriter::append_segment(org_id, stream_name, hour, &buf_parquet, &file_meta)` 追加——**两条形态在同一段代码里分叉，差别只有「字节写哪里」**。

**pack 的 trailer 是定长的，可以从尾部倒着读。** 布局是 `[segment...][footer JSON][footer_len u32 LE][footer_hash u64 LE][version u16 LE][magic 8B]`，`PACK_TRAILER_LEN = 4 + 8 + 2 + 8`。倒读的好处是：不必扫描整个文件就能定位 footer；`footer_hash` 用 `Sum64`/`gxhash` 算，用来判「footer 有没有被截断/篡改」；`magic` 是 `O2PACK\\x00\\x01`，`PACK_VERSION` 单独一个 u16——**magic 里带版本、trailer 里又带版本，是两套独立的版本判据**，前者用于快速识别「这不是 pack」，后者用于「这是 pack 但格式升级了」。

**写 pack 先写 `.pack.tmp`，再由 lock 流程收尾。** 模块文档：`Written as .pack.tmp first, finalized via the same .lock recovery flow as the legacy per-stream files`。`check_uncompleted_lock_files` 里对 `.pack.tmp` 有专门分支——`if par_file.to_string_lossy().ends_with(".pack.tmp")` 就 `with_extension("")` 去掉 `.tmp`，普通 `.par` 则换成 `.parquet`。所以**两种形态共用同一份恢复逻辑**，而不是各写一套。

**孤儿 `.par` 的清扫要等一个时间界。** `clean_orphan_par_files(process_start)` 走整棵 `wal/files` 树，只删**早于 `process_start`** 的文件。源码注释给了理由：`ingestion is already running while this scans, and a fresh .par may belong to an in-flight persist`——即扫描期间新写入正在产生 `.par`，不设时间界就会删掉正在写的文件。它还被明确标注为「expensive」，只能在后台任务里调，而 `check_uncompleted_lock_files` 只扫小的 `wal/logs` 目录，必须**同步地**在 pack 索引重建和 WAL 重放之前跑完。

**row group 大小与文件体积是两个独立旋钮。** `PARQUET_MAX_ROW_GROUP_SIZE = 128 * 1024` 决定一个 row group 最多多少行，`PARQUET_FILE_CHUNK_SIZE = 100 * 1024` 决定一个文件怎么切块。切块用的是行数不是字节数，所以一个文件的实际大小由「行数 × 每行字节数」决定，随列宽浮动。注释里 `set_write_batch_size(cfg.limit.batch_size)` 明确标了 `in bytes`——**这是唯一按字节计的参数，另外两个按行计**，混着看很容易把三者当成同一单位。

## 关键取舍

**源码事实：** `Partition::persist` 的路径是 `files/{org}/{stream_type}/{stream}/{idx}/{hour}/{name}.par`，先写 `.par` 再靠 `.lock` 改名成 `.parquet`；`generate_filename_with_time_range` 拼出 `{min_ts}.{max_ts}.{id}_{memtable_id}.parquet` 且 `parse_time_range_from_filename` 在段数 < 4 时返回 `(0, 0)`；`new_parquet_writer` 对 `_timestamp` 关字典编码、改 `DELTA_BINARY_PACKED`，并把 `min_ts`/`max_ts`/`records`/`original_size` 写进 footer；bloom 的 `bf_ndv` 是 `min(records, 128K)` 再按「>1000 则 /100 且不低于 1000」缩放；`PackWriter` 的 trailer 是 `footer_len(4) + footer_hash(8) + version(2) + magic(8)`；`clean_orphan_par_files` 只删早于 `process_start` 的文件。

**架构推论：**
- **「文件名即索引」是这套设计的地基。** `min_ts`/`max_ts` 编进文件名、`records`/`original_size` 编进 footer，两者合起来让「这批文件里有没有我要的数据」可以在**不打开任何数据页**的前提下回答。查询侧的分区裁剪与合并侧的候选挑选都靠它，代价是文件名变成公开契约——一旦有历史文件，解析函数就不能改语义。
- **`.par` 到 `.parquet` 的改名是一次原子的「提交」。** 用 `rename` 而不是「写完再写一个 finished 标记」，是因为 rename 在同一个文件系统上是原子的，而且改名前后文件内容完全一样。这套做法不需要 fsync 目录也基本安全（虽然严格说 rename 的持久性要 fsync 父目录）。
- **pack 是对「小文件过多」的一次正面回应。** 一 stream 一小时一文件在 stream 数量多、小时多时会产生海量小文件，对象存储的 per-request 成本会被放大。pack 把 N 个完整 Parquet 塞进一个文件，文件数下降一到两个数量级，而**读侧不用改格式**（还是标准 Parquet，只是加了 offset）。这个取舍的代价是「删一个 segment 等于重写整个 pack」，所以 pack 里没有单 segment 删除路径。
- **append-only + 恢复扫描，而不是「两阶段提交 + 事务日志」。** 落盘侧没有事务：它靠「残留形态可枚举」来保证正确性，而不是靠「要么全提交要么全不提交」。这让写入路径极简，代价是恢复时必须把四种残留形态逐个想到，漏一种就会留下脏文件或删掉好文件。
- **切块按行数而不按字节数，是为了让 row group 边界可预测。** 若按字节切，同样的行数在不同列宽下会产生不同 chunk，压缩率与扫描并行度都会飘。按行切让 `PARQUET_MAX_ROW_GROUP_SIZE` 与 `PARQUET_FILE_CHUNK_SIZE` 的关系是纯算术（100K 行 ≈ 128K 行以下，一个文件基本就一个 row group），代价是大字段场景下单个 row group 可能非常大。

**而有一处主核明显更强：** 主核 `engine/db/` 的落盘单位是**页**，且页的写入有完整的一致性协议：`db_ckpt.c` 做检查点、`pager.c`/`pager_frame.c` 管 buffer pool 与脏页回写、`txn/vacuum.c` 做回收，页头里的 `H_LSN` 让恢复能把「页已经刷盘但 WAL 没截断」这类半完成状态对上号。OpenObserve 的落盘单位是**整个文件**，文件内部没有任何可恢复的中间状态——它只有「完整」与「不完整」两态，靠外部 `.lock` 文件区分。这意味着主核可以在崩溃后精确到「第几页的哪个 slot 需要 undo」，OpenObserve 只能做「这个文件整个丢掉，数据从 WAL 重放」；**主核的恢复是收敛的（有明确的终点 LSN），OpenObserve 的恢复是重建式的（重放整个 memtable）**。

## 源码落点

- `src/config/src/utils/parquet.rs` —— `new_parquet_writer` 的 `WriterProperties`（batch size 按字节、row group 按行、`_timestamp` 关字典 + `DELTA_BINARY_PACKED`）、footer 的四个 `KeyValue`、bloom 的 `bf_ndv` 缩放规则、`generate_filename_with_time_range`、`get_memtable_id_from_file_name`、`parse_time_range_from_filename`、`parse_file_key_columns`、`VORTEX_FILE_META_KEY` 与 `encode_vortex_file_meta`。
- `src/ingester/src/partition.rs` —— `Partition` 的 `schema`/`schema_fields`/`files` 三字段、`write` 的字段追加与指标增减、`read` 的 `filter_source_by_partition_key` 过滤、`persist` 的路径拼接与 `PARQUET_FILE_CHUNK_SIZE` 切块、`set_extension("par")` 与 `WAL_PARQUET_METADATA`、pack 分叉与 `PartitionFile::write` 的双指标。
- `src/ingester/src/pack.rs` —— 模块文档的布局图、`PACK_MAGIC`/`PACK_VERSION`/`PACK_TRAILER_LEN`、`PackSegmentMeta` 的八个字段、`PackFooter`、`PackWriter::open_next` 的 `.tmp` 命名、`append_segment`、`read_footer`/`read_segment`、`CONSUMED_FILES` 与 `append_consumed_sidecar`。
- `src/ingester/src/wal.rs` —— 顶部那段五步流程与四种残留形态的注释、`check_uncompleted_lock_files` 的 `.wal` 删除 + `.par`/`.pack.tmp` 改名 + `.lock` 删除、`clean_orphan_par_files(process_start)` 的时间界。
- `src/ingester/src/immutable.rs` —— `Immutable::persist` 与 `persist_table`、`IMMUTABLES`、`PROCESSING_TABLES`、`all_persisted`/`check_persist_done`。

未建页但相关：`src/config/src/config/mod.rs` 里的 `PARQUET_MAX_ROW_GROUP_SIZE`（`128 * 1024`）、`PARQUET_FILE_CHUNK_SIZE`（`100 * 1024`）、`DEFAULT_BLOOM_FILTER_FPP`（`0.01`）。

## 参考

- [Apache Parquet 文件格式规范](https://parquet.apache.org/docs/file-format/)
- [Parquet bloom filter 与 NDV 选取](https://www.influxdata.com/blog/using-parquets-bloom-filters/)
- [Apache Arrow Columnar 格式](https://arrow.apache.org/docs/format/Columnar.html)
- [OpenObserve GitHub 仓库](https://github.com/openobserve/openobserve)

## 与主核 / AI 的关系

主核 `engine/db/` 的持久化是「页 + 检查点 + WAL 截断」的三段式，OpenObserve 是「整文件 + `.lock` 清单 + 重放」。对照两者给 agent 五条工程启示：

1. **中间态要有一个不可能与终态混淆的名字。** `.par` 与 `.parquet` 只差几个字符，但前者是「可能不完整」后者是「一定完整」，恢复逻辑因此可以只靠文件名分派。主核若要加「写一半的溢出文件」，也应使用独立扩展名而不是靠「文件大小对不对」去猜。
2. **元数据要能在不打开数据的情况下拿到，而且要放进不止一处。** OpenObserve 把时间范围放文件名、把统计放 footer、再把两者缓存进 `WAL_PARQUET_METADATA`，形成三级退路。主核的 `catalog` 若某处统计缺失就只能扫页，多一层 footer 冗余会显著降低恢复成本。
3. **恢复代码必须穷举崩溃点，而不是穷举「正常路径的异常」。** `wal.rs` 那段注释把五步流程与四种残留形态一一列出，这是**先写下崩溃点清单、再写代码**的写法。agent 写恢复逻辑时最容易犯的错是「只处理自己想得到的异常」，正确做法是先把步骤编号、再把每步之前/之后的残留形态各列一遍。
4. **清扫类后台任务必须有时间界或状态界。** `clean_orphan_par_files` 只删早于 `process_start` 的文件，因为扫描期间新文件正在产生。主核的 `vacuum`/`freelist` 回收若有类似的全表扫描，同样需要一个「不碰本次运行产生的东西」的判据。
5. **按行切块比按字节切块更容易推理。** `100 * 1024` 行、`128 * 1024` 行两个常量都是行数，只有 `batch_size` 是字节。这种「同类量用同一单位」的习惯让「一个文件几个 row group」变成一道除法题。主核的 `heap.c` 在决定页内 slot 切分时同理：**同一层里不要混用两种计量单位。**
