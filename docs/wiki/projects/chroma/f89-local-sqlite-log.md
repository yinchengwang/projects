---
project: chroma
feature: local-sqlite-log
title: LocalStorage 与 SqliteLog：本地模式用文件与 SQLite 顶替，但接口相同不等于语义相同
page_type: feature
schema_version: 2
refs:
  - path: rust/storage/src/local.rs
    symbols: [LocalStorage, LocalStoraegError]
  - path: rust/storage/src/lib.rs
    symbols: [Storage]
  - path: rust/log/src/sqlite_log.rs
    symbols: [SqliteLog]
  - path: rust/log/src/log.rs
    symbols: [Log]
  - path: rust/log/src/in_memory_log.rs
    symbols: [InMemoryLog]
  - path: rust/sqlite/migrations/embeddings_queue/00001-embeddings.sqlite.sql
    symbols: [embeddings_queue]
---
# LocalStorage 与 SqliteLog：本地模式用文件与 SQLite 顶替，但接口相同不等于语义相同

## 先讲个场景

开发时用本地模式跑一遍写入再查询，不想起 S3、log-service 或 Postgres。这个模式里，对象文件落到本机目录，由 `LocalStorage` 负责读写；写入日志记录落到本地 SQLite 表，由 `SqliteLog` 负责入队与读取。两者都嵌在统一的 Rust 枚举后面：`Storage::Local` 与 `S3`、`Object`、`AdmissionControlledS3` 并列，`Log::Sqlite` 与 `Log::Grpc`、`Log::InMemory` 并列。这样的安排让上层代码几乎不用知道后端是谁，但也意味着有些方法在本地只能用错误表示“分布式才有”。先看两个例子：一个查询写入两条记录，再按偏移读回；另一个把对象放进本地目录后删掉它。前者只经过 SQLite，后者只经过文件系统。

对使用本地持久化客户端的开发者来说，这些细节决定哪些行为可以测试、哪些会失败：文件写入会直接覆盖同名文件；日志写入成功后还会尝试驱动本地合拢管理器；读取一个尚未写过数据的集合会得到空列表而不是错误。下面按接口矩阵、数据落点与一次写入的时序三层展开。

<figure class="wiki-viz" data-viz="chroma-local-matrix" data-kind="matrix-grid" data-title="LocalStorage 与 SqliteLog 的方法能力矩阵"></figure>

## 一句话职责

`LocalStorage` 把对象键映射为根目录下的文件路径，用标准库文件接口实现读写、删除、重命名、复制与一层目录列举；`SqliteLog` 把操作记录写入 `embeddings_queue` 表、按 topic 与 `seq_id` 读回，并在有本地 compactor 句柄时请求 backfill 与 purge。两者都依赖本机文件系统，无服务端口、无网络连接。两者分别实现存储与日志两种本地后端。前者的语义是文件系统读写，后者的语义是表驱动的日志队列与本地合拢消息。这里没有第三方对象存储或远程日志服务，本地模式所需的状态都留在本机。它们共同的边界是：统一枚举只统一签名，能力差异由各实现显式报错。读写文件时不经过对象存储服务，读写日志时也不经过远端日志服务。

`InMemoryLog` 是第三个本地实现，只把记录保存在内存里，供测试与最小路径使用；它和 `SqliteLog` 一样挂在 `Log` 枚举下，部分方法尚未实现，因此不能当作可选的持久化日志。

## 机制是什么

### LocalStorage 的键就是路径

`LocalStorage::new(root)` 只保存 `root: PathBuf`，`path_for_key` 直接做 `root.join(key)`，> 这里只是路径拼接，不做规范化、不做哈希、也不做前缀隔离。因此键里的相对路径会落在 root 之下对应位置；`put_bytes` 会先 `create_dir_all(parent)`，但 `create_dir_all(...).unwrap()` 在父目录创建失败时直接 panic，而 `std::fs::write` 失败则包装成 `StorageError::Generic`。`get` 先用 `exists()` 检查文件是否存在，再调用 `read` 读出全部字节；之所以不是直接读，是为了在文件缺失时给出带路径的专用错误，而不是笼统的读写失败。文件存在但不可读时返回 `Generic`，不存在时返回带路径的 `NotFound`。这种存在性预检查本身有竞态——两次调用之间文件可能被删，此时 `read` 返回 I/O 错误而非 `NotFound`，读路径不会把它翻译成前者。与之对应，`put_bytes` 的 `create_dir_all` 使用 `unwrap()`，失败会直接 panic。

### ETag 是子进程内的默认哈希

`etag_for_bytes` 用 `std::hash::DefaultHasher` 对字节求值，`get_with_e_tag` 返回 `(bytes, Some(etag))`，但 `put_bytes` 返回 `Ok(None)`，不给出写入后的 ETag；每次读取都会重新计算。`DefaultHasher` 的算法未在标准库中固定跨 Rust 版本，因此这个 ETag 只适合本地一致性与测试对比，不能与 S3 的实体标签互换。`confirm_same` 直接返回 `StorageError::NotImplemented`；条件写、并发检测不在本地实现中。

### 写入选项被忽略

`put_bytes` 的 `_options: PutOptions` 只留下注释 `TODO: Handle options`，无论调用方传什么都不会做条件检查或原子替换。`put_file` 先 `read` 本地文件再调 `put_bytes`；`put_stream` 把整个流收进 `Vec<u8>` 后一次性交给 `put_bytes`，对大对象不会流式落盘。`delete_many` 逐个 `remove_file` 并收集成功键与错误，`NotFound` 记为对应错误、其他 I/O 错误记为 `Generic`，返回值总是 `Ok`。`put_bytes` 同时不做 fsync。

### list_prefix 只列一层

`list_prefix` 把 `prefix` 当目录打开，不存在则返回空向量；存在时 `read_dir` 只枚举直接子项的文件名，不递归也不拼接前缀，所以它描述的是目录条目而非完整的对象键列表。`rename` 与 `copy` 都会先创建目标父目录再调用 `std::fs::rename` 与 `std::fs::copy`。`LocalStorage` 的错误类型 `LocalStoraegError` 名称中的拼写错误是源码原样，不能改为 `LocalStorageError`。删除接口没有回退或重试：`delete` 对不存在文件返回 `Generic`；`delete_many` 把 `NotFound` 单独列入 `errors`，单个键失败不影响其余键继续删除。

### SqliteLog 的持仓与一次性初始化

`SqliteLog` 持有 `SqliteDb`、`tenant_id`、`topic_namespace`，以及两个 `OnceLock`：`compactor_handle` 与 `max_batch_size`。它不保存待合拢队列。实现上是派生 `Clone` 的，克隆不会带走已设置的值。`init_compactor_handle` 与 `init_max_batch_size` 只能各设置一次，重复设置分别返回 `CompactorHandleSetError` 与 `MaxBatchSizeSetError`，状态码 `FailedPrecondition`。未设置时 `push_logs` 使用 `DEFAULT_MAX_BATCH_SIZE = 999`，并在提交后因为 `compactor_handle.get()` 为 `None` 而跳过 backfill 与 purge。

`OnceLock` 的选择意味着初始化是幂等的“只写一次”：并发或多处注册同一句柄时，第二个设置者得到错误而不是覆盖前值；读取方 `get()` 在未设置时返回 `None`，所以 `push_logs` 可以在没有本地合拢器时照常入库，只是不发送后续的 `BackfillMessage` 与 `PurgeLogsMessage`。`max_batch_size` 同样只在未设置时回退到默认值，显式设置一个更小的数字可以降低单条 INSERT 语句的绑定参数数量，避免触及 SQLite 的变量上限；`get_max_batch_size` 读 `PRAGMA compile_options` 的做法也正是为此服务。

### topic 由租户、命名空间与集合拼成

每次操作都调用 `get_embeddings_queue_topic_name(tenant_id, topic_namespace, collection_id)` 生成 topic；`get_collections_with_new_data` 的 SQL 用 `CONCAT('persistent://', ?, '/', ?, '/', collections.id)` 复现同一形式。`SqliteLogConfig` 默认 `tenant_id` 与 `topic_namespace` 都是 `"default"`，`LogConfig` 的 `Sqlite` 变体 serde 别名是 `sqlite`，`Default` 的 `LogConfig` 却是 `Grpc`。配置文件需写明 `sqlite` 才会选中本地日志。

### push_logs：序列化、分块、单事务

`push_logs` 对空记录直接返回，不检查句柄也不发送消息；空记录是合法的无操作输入，连事务都不会开启。有记录时才做逐条转换：元数据里的 `SparseVector` 直接报 `Unimplemented`，`document` 被插入到元数据的 `chroma:document` 键后整体 `serde_json::to_string`；编码为 FLOAT32 的向量经 `bytemuck::cast_slice` 转成字节。记录里的向量若是 INT32，同样会在读取路径触发 `unimplemented!()`。随后 `begin()` 开启一个事务，按 `max_batch_size` 分块，每块用 `QueryBuilder` 生成多行 `INSERT INTO embeddings_queue`，绑定 topic、id、operation 代码、向量字节、编码与元数据。所有块都在同一个 `tx` 内执行，最后一次性 `commit`，提交失败会回滚整个批次。

### 提交之后的 backfill 与 purge

提交成功后若 compactor 句柄存在，`push_logs` 依次发送 `BackfillMessage` 与 `PurgeLogsMessage`。purge 的结果先被检查，若失败会记错误日志但不立即返回；随后 `backfill_result??` 先把 backfill 的错误抛出，最后才返回 purge 结果。也就是说 backfill 失败优先暴露，仅 purge 失败时也不会被静默吞掉。

### read：按偏移与时间过滤

`read` 使用 SQL 从 `embeddings_queue` 选择 `seq_id > offset`、topic 匹配、且 `CAST(strftime('%s', created_at) AS INTEGER) <= end_timestamp_ns / 1e9` 的行，按 `seq_id` 升序；读取端若 `batch_size` 为负数则 `LIMIT` 被省略，读取所有满足条件的行。每行把 `vector` 的字节按编码还原成 `Vec<f32>`，`metadata` 里的 `chroma:document` 被取出作为 `document`，其余字段作为元数据。`INT32` 编码分支是 `unimplemented!()`，`scout_logs` 直接返回 `NotImplemented`；`read` 则是完整实现。

### 分区维护、偏移与清理

`get_collections_with_new_data` 联表 `collections`、`segments`、`embeddings_queue`、`max_seq_id`，统计每个集合中 `seq_id` 大于已记录偏移的行数，只返回数量超过 `min_compaction_size` 的集合，并按最早日志时间排序。`update_collection_log_offset` 用 `INSERT OR REPLACE INTO max_seq_id` 把给定 `new_offset` 写到该集合所有 segments 的 `id` 上。

<figure class="wiki-viz" data-viz="chroma-local-hierarchy" data-kind="cache-hierarchy" data-title="LocalStorage 与 SqliteLog 所在的本地层级"></figure>

## 数据结构长什么样

`embeddings_queue` 表结构来自迁移文件：`seq_id INTEGER PRIMARY KEY`、`created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP`、`operation INTEGER NOT NULL`、`topic TEXT NOT NULL`、`id TEXT NOT NULL`、`vector BLOB`、`encoding TEXT`、`metadata TEXT`。`seq_id` 自增由 SQLite 主键语义给出，代码插入时不显式指定；`topic` 把所有集合写入同一张表，读、清、统计都靠它过滤。

日志侧的 Rust 类型：`SqliteLog` 含 `db: SqliteDb`、`tenant_id: String`、`topic_namespace: String`、`compactor_handle: OnceLock<ComponentHandle<LocalCompactionManager>>`、`max_batch_size: OnceLock<u32>`。错误类型按操作分开：`SqlitePullLogsError` 含 `QueryError`、`InvalidEncoding`、`InvalidEmbedding`、`InvalidMetadata`、`NotImplemented`；`SqlitePushLogsError` 更多，覆盖 `CompactionError`、`CompactorHandleSetError`、`MaxBatchSizeSetError`、`InvalidMetadata`、`MessageSendingError`、`PurgeLogSendingFailure`、`QueryError`、`GetMaxBatchSizeError`、`Unimplemented`。`SqlitePushLogsError::Unimplemented` 映射到 `ErrorCodes::Unimplemented`，而 `SqlitePullLogsError::NotImplemented` 映射到 `ErrorCodes::Internal`，两者并不一样。

存储侧的类型更简单：`LocalStorage { root: PathBuf }` 是 `Clone`；`StorageConfig::Local(local_config)` 携带 `root: String`，`Configurable::try_from_config` 只接受这一变体，其它变体返回 `StorageConfigError::InvalidStorageConfig`。`Storage` 枚举同时含 `Local(LocalStorage)` 与其它三种，所以调用方可以通过同一枚举调用 `get`、`put_bytes` 等，只是部分扩展能力在本地返回错误或不支持。

`StorageError` 里本地路径会触达的变体包括：`NotFound { path, source }`，`get` 在 `exists()` 为假时给出，`delete_many` 把 `ErrorKind::NotFound` 映射到这里；`Generic { source }`，包住 `std::fs` 与 `std::io` 的大多数错误；`NotImplemented`，`confirm_same` 直接返回；以及 `list_prefix` 遇到非 UTF-8 文件名或 `read_dir` 条目失败时可能产生的 `Message`。`Storage` 的 `Debug` 实现按变体打标签，`Local(_)` 只输出 `Local` 不打印根路径，避免日志里泄露本机目录。

`SqliteLog` 的构造方式也很直接：`SqliteLog::new(db, tenant_id, topic_namespace)` 接收已初始化好的 `SqliteDb` 与两个字符串。它不负责打开数据库文件、执行迁移或创建 `SqliteDb` 连接池，这些由上层在装配阶段完成；`LogConfig::Sqlite(SqliteLogConfig)` 只是配置片段，包含 `tenant_id` 与 `topic_namespace` 两个字段。`Log` 负责把调用分发到具体实现。`SqliteLog` 本身不调用 `SqliteDb` 的初始化入口。`Log` 枚举里 `Sqlite(SqliteLog)` 与 `Grpc(GrpcLog)` 一样按值持有实现，方法都取 `&mut self`。克隆后的 `SqliteLog` 有自己的 `OnceLock`。

表列的读写关系也值得单独列出。读路径的 SQL 取 `seq_id`、`id`、`operation`、`vector`、`encoding`、`metadata` 六列，`created_at` 只出现在时间过滤里而不返回给调用方；`topic` 只在 `WHERE` 中使用。写路径的 INSERT 只列 `topic`、`id`、`operation`、`vector`、`encoding`、`metadata`，`seq_id` 与 `created_at` 由表默认与主键生成。`operation` 列存的是整数代码，借助 `operation_to_code`/`operation_from_code` 在 `Operation` 与数值间转换；`encoding` 列存字符串，读回时经 `ScalarEncoding::try_from` 转回枚举，非法编码返回 `InvalidEncoding`。`vector` 可为 NULL，`encoding` 可为 NULL，源码用 `Option<&[u8]>`、`Option<&str>` 处理缺省。`metadata` 列为 `NULL` 时，`read` 把这一行的元数据与文档都视为缺失；列非空时按 JSON 解析。

与表结构同级的还有三张配合表：`collections` 提供集合主键与租户上下文，`segments` 把集合映射到一个或多个 segment，`max_seq_id` 记录每个 segment 的日志偏移。`get_collections_with_new_data` 的联表顺序是 `collections → segments → embeddings_queue → max_seq_id`，其中 `max_seq_id` 用 `LEFT JOIN`，因此从未记录偏移的 segment 也参与统计，`COALESCE(CAST(max_seq_id.seq_id AS INTEGER), 0)` 把缺失值当作起始偏移 0。`update_collection_log_offset` 对每个 `segments.collection = ?` 的行执行 `INSERT OR REPLACE`，所以同一集合下的多个 segment 会共享同一新偏移。这个偏移语义与 `SqliteLog` 用 `topic` 区分集合的写入路径是相容的：集合的租户与命名空间由 `tenant_id`/`topic_namespace` 决定，而非从 `collections` 行读取。

`LocalStorage` 与 `SqliteLog` 的差异还可以从“数据在哪里变化”的角度归纳：前者让每次写入直接落成一个文件，状态由文件系统目录树表达；后者让每次写入落成 `embeddings_queue` 的新行或新旧合计，状态由表行与 `seq_id` 主键表达。前者可以用 `list_prefix` 列举目录了解有哪些键，后者没有对应的列举接口，只能通过 `get_collections_with_new_data` 得知哪些集合有未处理积压。

<figure class="wiki-viz" data-viz="chroma-local-timeline" data-kind="timeline-gantt" data-title="一次本地 push_logs 中事务与后台消息的时序"></figure>

## 怎么实现的

`SqliteLog::read` 与 `push_logs` 都直接基于 `Sqlx` 的 `SqliteDb` 池执行。`get_max_batch_size` 读取 `PRAGMA compile_options` 里的 `MAX_VARIABLE_NUMBER`（源码常量 `PRAGMA_MAX_VAR_OPT`），找不到时用 `DEFAULT_VAR_OPT = 32766`，再按每条记录 `VARIABLE_PER_RECORD = 6` 个绑定参数折算上限。`SqliteDb` 的注释说明连接池可克隆且共享同一组连接，因此 `SqliteLog` 的 `Clone` 共享同一个数据库连接池，而不是复制数据库。

`Log` 枚举把三种实现统一成一组方法。`supports_conditional_transactions` 仅对 `Log::Grpc` 返回真；`push_logs_with_result` 在 `Log::Sqlite` 分支里先检查 `condition`，非空时返回 `PushLogsError::ConditionalWritesUnsupported("sqlite")`；`fork_logs` 对 `Sqlite` 与 `InMemory` 都返回 `ForkCollectionError::Local`；`scout_log_fragments` 对两者都返回 `unimplemented` 的 gRPC 错误。分派完成之后，`push_logs_with_result` 的 `Log::Sqlite` 分支返回一个只含记录数的 `PushLogsResult`，不再为 SQLite 维护额外的提交位点；偏移的推进由调用方另行调用 `update_collection_log_offset` 完成。读取路径没有对 `Sqlite` 的额外限制，`read` 与 `update_collection_log_offset` 都把调用委托给 `sqlite_log`。这种“写入只管入库、游标由上层更新”的分工让同一套上层逻辑可以复用于 Grpc 与 Sqlite 两种日志后端。

`push_logs` 补充说明两点实现细节。其一，`max_batch_size` 只影响 `INSERT` 时每批绑定的行数，不会把一个大 `Vec` 分成多个事务；整个写入只 `begin` 一次。其二，文档虽然是 `record.document: Option<String>`，在写入时会被搬进宿主的 `UpdateMetadata` 中，占用键名 `chroma:document`；因此同名的普通元数据键会被覆盖。清理由公开方法 `purge_logs` 完成，它读取 `get_legacy_embeddings_queue_config` 的 `automatically_purge`，关闭时直接返回；打开时执行 `DELETE FROM embeddings_queue WHERE topic = ? AND seq_id < ?`。`has_purge_work` 复用了相同的 topic 构造与严格边界，只做 `EXISTS` 判断，以便在禁用清理或数据库被重置时得到一致的“是否有活可干”答案。

`SqliteLog` 依赖 `Log` 枚举的外部调用方先完成配置装配。`LogConfig` 的 `Sqlite` 别名允许配置文件写 `"sqlite"`，但默认的 `LogConfig` 是 `Grpc`；`Log::new` 一类的构造不在本页展开，文档只说明分派后的行为。`LocalStorage` 一侧的错误映射同样按字面值暴露：`LocalStoraegError` 作为 `NotFound` 的 `source` 被包在 `Arc` 里，`Storage::Local` 的调用方如果按错误类型匹配，既可能得到 `NotFound` 也可能得到 `Generic`，需要同时处理。

`InMemoryLog` 是另一种实现：`InMemoryLog::new()` 创建结构；`add_log(collection_id, log)` 追加记录到内存。

## 一次操作里数据怎么变

以本地 `push_logs` 为例：调用方经 `Log::push_logs` 进入 `SqliteLog::push_logs`；每条 `OperationRecord` 被校验元数据、择取 `document`、把向量转字节并序列化元数据；随后在一个 SQLite 事务里按批写入 `embeddings_queue`，所有批次成功才 `commit`。提交后若已注册 compactor 句柄，消息 `BackfillMessage` 与 `PurgeLogsMessage` 依次发给 `LocalCompactionManager`，示意图把发送画成调用方线程内的串行片段，实际是异步 `request` 的 `await`。事务提交与后台消息之间没有事务性绑定：purge 失败只会记日志并返回错误，不会回滚已经提交的日志行。

读取时 `read` 过滤 `seq_id > offset`，所以游标语义是“上次读到的偏移”；更新偏移用 `update_collection_log_offset` 写 `max_seq_id`，下一轮 `get_collections_with_new_data` 用同一张表计算待合拢数量。写入与读取都直接访问同一数据库，因此同一进程内的可见性跟随 SQLite 事务提交，而不依赖缓存或对象存储的一致性。

把读写放在一起看，本地日志的完整闭环是：`push_logs` 写入若干行 `embeddings_queue`，每行自带自增 `seq_id`；`read(collection_id, offset, batch_size, end_timestamp_ns)` 以 `seq_id > offset` 为下界、以 `created_at` 换算成秒的上界，返回 `Vec<LogRecord>`，其中每条 `LogRecord` 带 `log_offset` 与 `OperationRecord`；`update_collection_log_offset` 把新偏移写进 `max_seq_id`；`get_collections_with_new_data` 再联表统计每个集合里超过该偏移的未处理行数，超过阈值才提示需要合拢。清理由 `purge_logs(collection_id, seq_id)` 完成，前提是 `get_legacy_embeddings_queue_config().automatically_purge` 为真，否则直接返回成功但不删除任何行；删除条件也是 `seq_id < 给定值`，与 `push_logs` 提交后的 `PurgeLogsMessage` 配合使用。

再用一条具体轨迹加深印象：假设某个集合已有偏移 0，先 `push_logs` 写入三条记录，提交后 `embeddings_queue` 新增三行，`get_collections_with_new_data(min_compaction_size)` 在阈值不大于三时返回该集合。读取端用 `read(collection_id, 0, 2, None)` 拿到按 `seq_id` 排序的前两条，`end_timestamp_ns` 缺省被当作 `i64::MAX`，时间过滤不设上界。随后 `update_collection_log_offset(collection_id, 2)` 把 `max_seq_id` 中这三个 segment 的 `seq_id` 写成 2；下一次 `get_collections_with_new_data` 只统计 `seq_id > 2` 的那一行。如果 `compactor_handle` 已初始化，`push_logs` 的尾部还会把相同的 `collection_id` 通过 `BackfillMessage` 与 `PurgeLogsMessage` 交给本地合拢管理器，由它响应合拢与清理消息。

文件侧的一次操作更短：`LocalStorage::put_bytes(key, bytes, options)` 先由 `path_for_key` 把根目录与键拼成 `PathBuf`，再 `create_dir_all` 父目录、`std::fs::write` 整块落盘，成功时返回 `Ok(None)`。同名键会被直接覆盖，没有版本或临时文件。随后 `get(key)` 先检查路径存在，再用 `std::fs::read` 读回字节并包进 `Arc<Vec<u8>>`，而 `get_with_e_tag` 在此基础上对同一份字节用 `DefaultHasher` 求哈希，作为 `Some(ETag)` 连同字节一起返回。因为没有写入 ETag 的持久化记录，每次读取都重新计算，内容不变时标签稳定、内容变化时标签随之改变。删除键只是 `remove_file`，`rename` 与 `copy` 先建目标父目录再交给标准库，`list_prefix` 则把前缀当目录列出一层条目。

## 关键取舍

本地后端的取舍是“能跑通主流程，而不追求对象存储的边界语义”：`put_bytes` 忽略条件写选项、返回 `None` ETag，`confirm_same` 返回 `NotImplemented`，这些在本地下不会造成错误，却会让依赖条件写的调用方拿不到预期结果。`SqliteLog` 与 `Log` 的组合把分布式方法显式标为不支持，而不是静默模拟，这有利于测试发现路径依赖。`LogConfig::default()` 是 `Grpc`，所以本地模式必须显式选择 `sqlite`，不会自动退化为本地日志。

性能上，`push_logs` 把所有批次放入单个事务，写入吞吐优于每行一提交，但事务持续时间随批量增大；`read` 只有 topic 与 `seq_id` 两个过滤条件，依赖表上的主键与索引，无 `LIMIT` 的 `batch_size < 0` 会扫描更多行。`put_stream` 与 `put_file` 均为整块读入内存，内存占用与对象大小成正比。

`SqliteLog::push_logs` 里另有一处取舍：`metadata` 为 `None` 时不需要序列化任何额外文档，但只要有 `document`，即使原元数据为空也会构造一个 `UpdateMetadata` 并写入 `chroma:document` 键，因此读取侧总能在有文档时找到该键。读取时若 `metadata` 字符串存在但 `chroma:document` 不是字符串，代码直接 `panic!("Document not found in metadata")`，而不是返回错误；遇到非法的 JSON 则正常返回 `InvalidMetadata`。这反映出本地日志对数据契约的信任程度高于对输入容错的投入。

同一处写出路径在 `metadata` 里含 `SparseVector` 时直接拒绝，而不是把它序列化成 JSON 再读回一个错误类型；这条限制和读取路径只实现 `FLOAT32` 解码相互呼应，说明本地日志只覆盖稠密向量的常见操作记录。

另一个取舍是把本地实现的限制放在运行时错误里而非编译期区分。`Log` 是同一个枚举，本地与分布式共用调用签名，因此编译器无法阻止调用 `fork_logs` 或带 `condition` 的 `push_logs`；运行时通过 `ForkCollectionError::Local`、`ConditionalWritesUnsupported("sqlite")`、`GrpcScoutLogFragmentsError::FailedToScoutLogFragments(...unimplemented...)` 等方式告知调用方。相关分支出现在 `Log::push_logs_with_result`、`Log::fork_logs` 与 `Log::scout_log_fragments` 这三个匹配 `Log::Sqlite` 的位置。这样的设计让同一份上层代码可以面向不同后端编译，但对上层的分支处理提出了要求：在本地模式下不能假定条件写或 fork 一定可用。`LocalStorage` 同理，`put_bytes` 成功返回 `Ok(None)` 在本地是正常路径，在依赖 ETag 比较的调用方眼里却像一次失败的返回值，需要在读取侧重新用 `get_with_e_tag` 计算。

还有一处容易忽略的取舍是清理的边界条件。`purge_logs(collection_id, seq_id)` 删的是 `seq_id < 给定值` 的行，而不是 `<=`；已被消费到偏移 `seq_id` 的那条记录仍留在表里，`read` 用 `seq_id > offset` 也跳过它，因此清理与读取共享同一严格不等号语义。`has_purge_work` 的注释特意说明复用了同样的 topic 与严格边界，避免在重试、关闭自动清理或数据库重置后对“是否还有可清理行”给出不一致的回答。`get_collections_with_new_data` 也只在未处理行数 `COUNT(*) > min_compaction_size` 时报告集合，数量等于阈值时不提示，这与 `read` 的批量边界配合，让合拢调度器只在积压超过设定值时被唤醒。

## 边界与常见误解

本地存储并不是把对象存储整体替换掉的等价物：`Storage::Local`、`LocalStorage` 只提供文件读写、重命名、复制与删除，没有桶、分片或对象键版本；`SqliteLog` 用同一张 `embeddings_queue` 表承载所有 topic 的写入，靠 `topic` 字段区分集合；`InMemoryLog` 只在内存里维护记录，进程结束即消失。三者共处在同一个二进制里，本地模式只启动它们中的一部分，不需要任何外部服务。运行时只需按配置显式选择本地变体，未选择时仍走分布式分支。

- **接口相同不等于语义相同**：`Storage::Local` 与 `S3` 都有 `put_bytes`，但 `LocalStorage` 忽略 `PutOptions` 且不返回 ETag，条件写与 `confirm_same` 在本地不可用。
- **本地日志不是 WAL3**：`SqliteLog` 把记录存进本机 SQLite 的 `embeddings_queue` 表，没有 WAL3 的清单、片段上传与接收集群；`Log::Sqlite` 不支持 fork 与 `scout_log_fragments`，条件写直接报错。
- **InMemoryLog 只是部分实现**：它不在 `LogConfig` 中提供配置变体，部分 `Log::InMemory` 分支仍是 `todo!()`/`unimplemented!()`，不能当作可选的持久化替代品。
- **`scout_logs` 与 `read` 不同**：`SqliteLog::read` 有完整 SQL 实现，`scout_logs` 返回 `NotImplemented`，本地调用方不能依赖它取得下一偏移。
- **文档提醒**：清单中“接口与分布式版保持一致”只对枚举与 trait 外观成立；能力差异通过 `supports_conditional_transactions` 和各分支的错误显式暴露，参考 `Log::Sqlite` 的匹配分支。

## 源码落点

- `rust/storage/src/local.rs`：`LocalStorage`、`LocalStoraegError`、路径拼接、读写删除、`list_prefix`、`Configurable` 实现。
- `rust/storage/src/lib.rs`：`Storage` 枚举与 `StorageError` 变体。
- `rust/log/src/sqlite_log.rs`：`SqliteLog` 结构、`read`、`push_logs`、`get_collections_with_new_data`、`update_collection_log_offset`、`purge_logs`、错误类型。
- `rust/log/src/log.rs`：`Log` 枚举分派、`supports_conditional_transactions`、`push_logs_with_result`、`fork_logs`、`scout_log_fragments` 的本地错误分支。
- `rust/log/src/in_memory_log.rs`：`InMemoryLog` 与 `InternalLogRecord`。
- `rust/log/src/config.rs`：`LogConfig`、`SqliteLogConfig`。
- `rust/sqlite/migrations/embeddings_queue/00001-embeddings.sqlite.sql`：`embeddings_queue` 表结构。

## 参考

- [SQLite 官网](https://www.sqlite.org/index.html)：`embeddings_queue` 表所用 SQLite 存储与 `PRAGMA` 选项。
- [SQLx 文档](https://docs.rs/sqlx/)：`SqliteDb` 基于的连接池与事务 API。
- [Chroma 本地持久化客户端文档](https://docs.trychroma.com/docs/run-chroma/persistent-client)：本地模式面向单机使用的背景。

## 与主核 / AI 的关系

本地模式让向量集合的写入、朴素查询与索引持久化都能在一台机器上完成，不依赖远程服务；写入的嵌入向量与元数据都进入本地 SQLite 日志表与本地文件。它适合开发、测试和单机演示，但条件事务、分布式分片日志、WAL3 清理与跨节点合拢都不在这个本地底座上。AI 应用侧可以把它理解为“能在本机复现召回流程”的存储最小实现，而不是生产级分布式存储。
