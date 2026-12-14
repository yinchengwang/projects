---
project: sonic
feature: rocksdb-open-params
title: RocksDB 打开参数与只读访问视图：配置怎么变成 Options，WAL 怎么被关掉
page_type: feature
schema_version: 2
refs:
  - path: core/src/config.rs
    symbols: [Config, KvStoreDatabaseConfig, write_ahead_log, compress, compression_type, wal_recovery_mode, default_write_buffer_size, validate]
  - path: core/src/store/kv/pool.rs
    symbols: [KvStorePool, open, acquire, create_if_missing, default_merge_operator, set_use_fsync, from_atom]
  - path: core/src/store/kv/mod.rs
    symbols: [KvStore, do_write, access_read_only, access_read_write, KvStoreActionReadOnly, disable_wal]
  - path: server/src/config.rs
    symbols: [Config, parse, defaults_toml, read_config]
  - path: server/src/channel/mode.rs
    symbols: [ChannelMode, from_str, to_str]
  - path: server/src/channel/command.rs
    symbols: [COMMANDS_MODE_SEARCH, COMMANDS_MODE_INGEST, COMMANDS_MODE_CONTROL, CONTROL_TRIGGER_ACTIONS]
---

# RocksDB 打开参数与只读访问视图：配置怎么变成 Options，WAL 怎么被关掉

## 先讲个场景

你要把 Sonic 的冷数据目录挂到一台只做查询的机器上，期望它「只读打开」，于是去配置文件里找 `read_only = true`。翻遍 `CONFIGURATION.md`、`config.cfg` 和 `defaults_toml()`，你会发现根本没有这个键——仓内也没有任何 `DB::open_read_only` 调用。能拿到的最接近的东西是两件完全不同层的事：一是 `store.kv.database.*` 下面那一大堆 RocksDB 打开参数（压缩、WAL、并行度、缓冲区、恢复模式），它们在 `KvStorePool::open` 里被翻译成 `rocksdb::Options`；二是 `KvStore::access_read_only` 返回的 `KvStoreActionReadOnly`，它只是**一次调用的只读视图**，不是数据库以只读方式打开。

更微妙的是 `write_ahead_log` 这个布尔：它不改变打开参数，而是在**每次写入**的 `WriteOptions` 上调用 `disable_wal(true)`。所以关掉 WAL 并不让库变成只读，它让写入更快、但掉电后未刷盘的那部分数据可能丢。真正决定「这台连接能发什么命令」的是连接握手时的 `ChannelMode`：search 模式的白名单里没有 `PUSH`，ingest 模式的白名单里没有 `QUERY`。想做「离线只读查询部署」，正确做法是连 search 模式，而不是去找一个不存在的只读打开开关。

这一页就沿三条线拆清楚：配置字段怎么逐项翻译成 `Options`、WAL 开关怎么落到写路径、以及「只读」在这套代码里到底指哪一个对象。

## 一句话职责

`KvStoreDatabaseConfig` 是配置结构的第三层，承载 RocksDB 的全部打开参数；`impl From<&KvStoreDatabaseConfig> for rocksdb::Options` 用一次解构把它们翻译为 `Options`，再由 `KvStorePool::open` 加上 `override_options` 回调打开每个 collection 一个的 DB；`write_ahead_log` 单独走 `do_write` 的 `WriteOptions.disable_wal`；所谓只读由 `access_read_only` 的视图和 `ChannelMode` 的命令白名单共同实现。

## 机制是什么

### 配置分三层，打开参数只在最里层

`server/src/config.rs` 的 `Config::parse` 用 `config` crate 按「内置默认值 → 配置文件 → 环境变量」三层叠加，最后 deserialize 成两个结构：`ServerConfigTemp`（`channel`、`server`）与 `sonic::Config`。后者在 `core/src/config.rs` 里包含 `normalization`、`tokenization`、`stopwords`、`search`、`store` 五个分组。`store` 再分 `kv` 与 `fst`，`KvStoreConfig` 里才有 `pool`、`database`、`path`、`retain_word_objects`。`KvStoreDatabaseConfig` 因此是从服务配置走到存储参数的第三跳，标了 `#[serde(deny_unknown_fields)]`——写错一个键会在启动反序列化阶段直接失败，而不是静默使用默认值。

### 翻译选项是「解构 + if_some」，不靠猜

`From<&KvStoreDatabaseConfig> for rocksdb::Options` 的第一件事是把配置结构整体解构，连 `flush_after` 和 `write_ahead_log` 也列出来但标成不参与翻译。这个写法的意图写在注释里：避免以后新增配置字段时忘记接进 `Options`。接着用 `macro_rules! if_some` 把 `Option<T>` 字段铺开——有值才调用对应的 setter，没值就保持 RocksDB 默认。固定项只有五条：`create_if_missing(true)`、`set_use_fsync(false)`、`set_compaction_style(Level)`、注册名为 `default_merge` 的合并算子，以及把_ENV_ 设进去。

<figure class="wiki-viz" data-viz="sonic-kvcfg-options-map" data-kind="struct-layout" data-title="KvStoreDatabaseConfig 到 rocksdb::Options 的转换：固定项、条件项与不参与的三类字段"></figure>

### WAL 是一个布尔，两处使用

`write_ahead_log` 有两个消费者。翻译 `Options` 时它被刻意忽略（`write_ahead_log: _`），因为 Sonic 不在 DB 层改 WAL 相关打开选项；真正生效的地方是 `KvStore::do_write`：每次写之前新建一个 `WriteOptions`，按配置调用 `disable_wal(true)` 或 `disable_wal(false)`，然后 `database.write_opt(batch, &write_options)`。也就是说 WAL 是**逐批次**决定的，不是打开数据库时定死的。

关闭 WAL 的代价在备份路径上被明确点出来：`kv/backup.rs` 注释说，RocksDB 拒绝在同一进程内重复打开已持有的 DB，所以备份时若 store 在池里就直接拿池里的 `Arc<KvStore>`，而且**必须先 flush**——因为 memtable 里可能还有未持久化、WAL 也没记的写。这段注释正好解释「关 WAL 省资源」的边界：只有配合按时 `flush` 才安全。

### 「只读」是视图和模式，不是打开方式

`KvStore::access_read_only(bucket)` 返回一个 borrow 了 `&KvStore` 和 `StoreItemPart` 的 `KvStoreActionReadOnly`，它只暴露 `get_*` 系列；`access_read_write` 返回 `KvStoreActionReadWrite`，暴露 `write(batch)`。两者共享同一个 `database: DB`，**没有任何权限检查**——它们只是编译期的接口收窄，防止调用方不小心写出。真正的运行时闸门在连接层：`ChannelMode::from_str` 只接受 `search`、`ingest`、`control` 三个字符串，各自的 `handle` 用 `gen_channel_message_mode_handle!` 对照静态白名单，`PUSH` 只在 ingest 名单里，`QUERY` 只在 search 名单里，发错模式的命令得到 `ERR UnknownCommand`。

### 校验在启动期，且只校验三条关系

`core/src/config.rs` 的 `Config::validate` 在 `Config::parse` 尾部被调用，只检查：`write_buffer_size` 不能是 `Some(0)`；KV 的 `flush_after` 必须严格小于池的 `inactive_after`；FST 的 `consolidate_after` 必须严格小于 FST 池的 `inactive_after`。后两条都是「清理动作要早于连接回收」的时序不变量，违反就 `panic!`。其余几十个 RocksDB 参数不做交叉校验，填错要靠 RocksDB 自己报错。

## 数据结构长什么样

### 配置侧字段表

`KvStoreDatabaseConfig` 的字段可以按用途分成四组，理解分组比背字段名更有用：

| 组 | 字段（均为 `Option<T>`，除 `flush_after`/`write_ahead_log`） | 落到哪里 |
|---|---|---|
| 内存与缓冲 | `write_buffer_size`、`max_write_buffer_number`、`min_write_buffer_number`、`min_write_buffer_number_to_merge`、`block_cache_size`、`cache_index_and_filter_blocks` | `set_write_buffer_size`（乘 1024）、各 buffer setter、`Cache::new_lru_cache`（乘 MB） |
| 压缩 | `compress`、`compression_type`、`compression_level`、`min_level_to_compress`、`wal_compression_type` | `set_compression_type`、`set_compression_options`、`set_wal_compression_type` |
| WAL | `write_ahead_log`、`wal_ttl_seconds`、`wal_size_limit_mb`、`wal_bytes_per_sync`、`wal_recovery_mode` | 前三条走 `WriteOptions`，后四条走 `Options` |
| LSM 与并行 | `parallelism`、`max_open_files`、`level_zero_*`、`max_bytes_for_level_base`、`max_bytes_for_level_multiplier`、`target_file_size_base`、`max_background_jobs`、`max_subcompactions`、`max_flushes`、`stats_dump_period_sec` | 同名或别名 setter，以及 `Env` 的高低优先级线程数 |

`write_buffer_size` 有个坑：字段注释写着 `WARN: In KB!`，翻译时 `write_buffer_size.map(|n| n * 1024)`，默认值函数给的是 `Some(16384)`，即 16 MB。还有一条 `TODO(major)` 说以后要改成 MB，跟 Kvrocks 对齐——现在千万别按 MB 填。

### 压缩的两个字段与覆盖顺序

`compression` 有两个入口：布尔简写 `compress` 和枚举 `compression_type`。翻译顺序是先 `if let Some(compress)` 设成 `Zstd` 或 `None`，再 `if_some!(db_options.set_compression_type(compression_type))`，所以**显式枚举永远覆盖布尔简写**。而且 `parse_rocksdb_compression_type` 只接受 `none` 和 `zstd`——`snappy`、`zlib`、`lz4` 的分支全被注释掉，原因是 RocksDB feature flag 没编进来。配置里写 `compression = "lz4"` 会启动期报 unknown variant，并列出合法值列表。

恢复模式则是 `parse_rocksdb_recovery_mode` 接受四个值：`tolerate_corrupted_tail_records`、`absolute_consistency`、`point_in_time`、`skip_any_corrupted_record`，同时接受驼峰写法；这是唯一一个「配置字符串 → RocksDB 枚举」里给了两套拼法的字段。

### 后台线程的分配算法

`max_flushes` 不只是一个 setter。当它出现且 `max_background_jobs` 没给时，代码算 `max_background_jobs = max_subcompactions.unwrap_or(1) + max_flushes`；然后 `env.set_high_priority_background_threads(max_flushes)` 让高优先级池专做 flush，`env.set_low_priority_background_threads((max_background_jobs - max_flushes).max(1))` 把剩下的给 compaction。注释说明这是为了纠正 RocksDB 默认只用 1/4 线程做 flush 的行为。最后 `db_options.set_env(&env)` 把这张环境表交给 DB。

### 两个访问视图的结构

```rust
pub struct KvStoreActionReadOnly<'a> {
    bucket: StoreItemPart<'a>,
    store: &'a KvStore,
}

pub struct KvStoreActionReadWrite<'a> {
    bucket: StoreItemPart<'a>,
    store: &'a KvStore,
}
```

两个结构字段完全一样，区别只在 impl：只读侧是 `get_meta_to_value`、`get_object_count`、`get_term_to_iids`、`get_oid_to_iid`、`get_iid_to_oid`、`get_iid_to_terms`；读写侧是 `write(batch)`、`get_new_iid`、`set_*`、`add_*`、`delete_*`。注意 `get_object_count` 虽然是「读」，内部也有一处 `database.put`——它在发现 v1.10.0 遗留的有符号计数损坏时会顺手改正，所以只读视图并非绝对不写盘。

还要注意两个结构的生命周期参数 `'a`：它们都借用了 `&'a KvStore` 与一个 `StoreItemPart<'a>`，意味着视图不能比 store 活得更久。这是 Rust 借用系统给的一道免费约束——一旦 `KvStore` 从池里被移除并释放，任何还活着的视图都无法通过编译。相比之下，RocksDB 的 `DB` 本身是 `Arc` 共享的，池里的 `Arc<KvStore>` 被克隆出去后，即使池条目被删除，底层数据库仍然存活，这正是备份路径能在池外临时持有 DB 引用的原因。理解这层所有权关系，才能明白「只读视图」与「只读打开」为什么不是一回事：前者只是编译期的接口收窄，后者需要数据库以不同模式重新打开，而 Sonic 根本没有提供后者。两个视图都没有任何运行期权限检查，正因为接口已经在类型层面把能调的方法集合切开了。

<figure class="wiki-viz" data-viz="sonic-kvcfg-wal-write-path" data-kind="flow-chart" data-title="write_ahead_log 开与关的写入路径：do_write 在哪一步分叉，关 WAL 后哪段数据没有兜底"></figure>

## 怎么实现的

### 第一步：三层配置叠加发生在 `Config::parse`

`config::Config::builder()` 先 `.add_source(File::from_str(defaults_toml(), Toml))`，再 `.add_source(source)`，最后 `.add_source(Environment::with_prefix("SONIC").separator("__").prefix_separator("_"))`。因此环境变量 `SONIC_STORE_KV_DATABASE__WRITE_AHEAD_LOG=false` 能覆盖配置文件同名项。叠加完先 deserialize 出 `ServerConfigTemp` 和 `sonic::Config` 两份，再调 `back_compat::migrate_channel_search` 处理已弃用的 `channel.search.*`，最后 `core_config.validate()`。注意 `validate` 是 `sonic::Config` 的方法，检查的是 core 侧参数；server 侧的 `tcp_timeout` 之类不参与。

### 第二步：打开动作只有一个入口

`KvStorePool::acquire` 会先看池里有没有该 `KvStoreId`，没有才走 `open`。`open` 里先 `Options::from(&config.database)`，再调 `override_options(&mut db_options)`，最后 `DB::open(&db_options, store_path)`。这个回调是备份路径用的：池里没有目标 store 时，备份用 `self.open(store_id, |_| {})` 以默认选项临时打开一份。也就是说**打开参数全库共用一份配置**，没有「按桶定制 Options」的能力；桶之间靠 9 字节键的 bucket 字段在一个 DB 文件里逻辑分区。

### 第三步：`create_if_missing` 与路径的十六进制编码

`KvStoreId::from_part` 把 collection 名经 `into_compact()` 压成 `u32`（xxHash32 seed 0），`KvStoreConfig::store_path` 用 `format!("{collection_hash:x}")` 拼路径。所以磁盘上每个 collection 一个十六进制命名的目录。反向解析时 `try_from_hex` 用 `u32_from_hex` 还原，代码注释警告必须这么做，否则 roundtrip 会失败。`create_if_missing(true)` 让首次 PUSH 自动建库，`KvStorePool::acquire` 里还有 `create_if_missing || store_path.exists()` 的判断决定是否尝试打开。

### 第四步：合并算子是静态注册的

`db_options.set_merge_operator_associative("default_merge", default_merge_operator)` 在翻译阶段一次性注册。名字是固定的字符串，所有 merge 操作（对象计数、IID 递增、倒排链表前插）共用这一个算子，靠值的前缀字节区分操作类型。这也是为什么配置里没有「选择合并策略」的字段——它不是可调参数，而是格式的一部分。

### 第五步：WAL 的开关落在 `do_write` 而不是 `Options`

再次看 `do_write` 的路径：新建 `WriteOptions` → 读 `self.kv_store_config.database.write_ahead_log` → 决定 `disable_wal(true/false)` → `write_opt(batch, &write_options)`。因为配置存在 `Arc<KvStoreConfig>` 里被每个 `KvStore` 共享，改配置需要重启进程才生效；不存在「运行时热切 WAL」的接口。关闭后，写依然会进 memtable，读也能立刻看到，但只有 RocksDB 自动 flush 或 tasker 的定时 flush 才会真正落盘。

### 第六步：flush 的时序约束由 `validate` 保证

`flush_after` 与池的 `inactive_after` 必须严格小于关系，在 `validate` 里 `panic!`。原因在 `KvStorePool::flush` 的扫描逻辑：只有还留在池里的 store 才会被 flush；一旦 `inactive_after` 先到、连接被回收，未 flush 的数据就只能靠 WAL 或进程正常退出的清理路径。有了 `flush_after < inactive_after`，每个 store 至少有一次机会在回收前被主动刷盘。关 WAL 时这条约束就是唯一的数据安全网。

### 第七步：只读视图在 executor 里的实际用法

`Executor::search` 一开始 `executor_kv_lock_read!(kv_store)` 拿池的读锁，然后 `let kv_action = kv_store.access_read_only(bucket)`；`count.rs`、`flusho.rs`、`pop.rs` 里凡是只读取映射也走同一个方法。写入侧则统一 `access_read_write` 再 `write(batch)`。这里没有动态检查：如果有人把只读视图误传给需要写的函数，编译期就过不去；如果用户从 search 模式强行发 `PUSH`，拦他的是命令白名单，在到 executor 之前。

### 第八步：模式白名单是运行时唯一闸门

`COMMANDS_MODE_SEARCH`、`COMMANDS_MODE_INGEST`、`COMMANDS_MODE_CONTROL` 三个静态数组定义在 `command.rs`，`message.rs` 的三个 `ChannelMessageMode::handle` 实现用宏把它们和 dispatch 函数绑在一起。宏先 `ChannelMessage::extract` 把命令转成大写，再判 `command.is_empty() || COMMANDS.contains(command)`：不在白名单直接返回 `Err(UnknownCommand)`。所以「只读部署」的可行组合是：配置里 `write_ahead_log = true`（保证已有数据不丢）+ 只开 search 模式连接（保证没法发写命令）+ 不让 ingest 客户端连到这台机器。这不是一个开关，而是三条独立措施。

<figure class="wiki-viz" data-viz="sonic-kvcfg-mode-command-matrix" data-kind="matrix-grid" data-title="ChannelMode 与命令白名单的冲突矩阵：哪种连接能发 PUSH，哪种只能 QUERY"></figure>

## 一次操作里数据怎么变

拿一次 `PUSH` 走完全程，只看配置与写入状态六个量：

| 步 | 动作 | `Options` | `WriteOptions.disable_wal` | 数据位置 | 谁能观察到 |
|---|---|---|---|---|---|
| 0 | 进程读 `defaults_toml` + 配置文件 + 环境变量 | 尚未构造 | — | — | — |
| 1 | `Config::parse` 反序列化并 `validate` | 尚未构造 | — | 配置在内存 | 启动日志 |
| 2 | 首个 PUSH 触发 `acquire` → `open` | 由 `From` 生成，`create_if_missing=true` | — | 新建空的 DB 目录 | 文件系统 |
| 3 | `do_write` 开始 | 不变 | 由 `write_ahead_log` 决定 | batch 还在内存 | 无 |
| 4 | `database.write_opt` 返回 | 不变 | 不变 | memtable（可能无 WAL） | 同进程查询可见 |
| 5 | `flush` 扫描到超过 `flush_after` | 不变 | 不变 | SST 文件 | 重启后可见 |

最值得注意的是第 4 到第 5 步之间的窗口：`write_ahead_log = false` 时这段写只在 memtable 里。进程正常退出会走 flush，机器掉电则这段丢。`get_object_count` 的兼容修复也说明计数与 IID 递增这两个键可能短暂不一致——它发现 `ObjectCount` 为负或大于 `IIDIncr + 1` 时会用后者覆盖前者，等于承认「计数键在批量合并中间态可能算错」。再看第 2 步：`Options` 一旦构造就跟随这个 `KvStore` 对象直到关闭，中途改配置文件不会影响它；只有进程重启才会重新走一遍 `From` 翻译。所以「改压缩参数要重启」不是运维习惯，而是这条数据流的必然结果——编译期就没有任何把新配置塞进已打开 DB 的入口。

### 只读连接的三次拒绝

| 动作 | 发起模式 | 拦在哪一层 | 结果 |
|---|---|---|---|
| `PUSH c b o "text"` | `search` | `gen_channel_message_mode_handle!` 的白名单判断 | `ERR UnknownCommand`，不进 executor |
| `QUERY c b "term"` | `ingest` | 同一处白名单 | 同样被拒 |
| `TRIGGER backup` | `search` | 同上 | control 命令只在 control 模式可用 |

三条拒绝都发生在命令层，没有一条到 RocksDB。反过来说，一旦一个 ingest 连接拿到手，配置里的任何参数都不能阻止它写——`write_ahead_log = false` 只是让它写得更快、更危险。

### 参数生效时点

| 参数 | 变化后何时生效 | 为什么 |
|---|---|---|
| `compression_type` | 重启，且只对之后新建的 SST 有效 | 打开时定死，旧文件不重写，除非 compact |
| `write_ahead_log` | 重启 | 存在 `Arc<KvStoreConfig>` 里，逐写读取但没有热更新接口 |
| `flush_after` | 重启 | 与 `inactive_after` 一起在 `validate` 时校验 |
| `wal_recovery_mode` | 重启 | 只在 `DB::open` 的 `Options` 里用一次 |
| `max_background_jobs` | 重启 | 同上，且参与 `Env` 线程分配 |

## 关键取舍

### 取舍一：用逐写 `disable_wal` 而不是打开期选项

好处是同一个 DB 可以在不同批次上做不同决定（理论上按配置改），而且 WAL 配置不需要进 `deny_unknown_fields` 的翻译宏。代价是正确性分散到每次写：备份必须记得先 flush，崩溃恢复必须靠 flush 周期。Sonic 用一句注释把后一个义务写在 `backup.rs` 里，但没有机制强制。

### 取舍二：几十个参数交给 RocksDB 默认，只校验三条关系

`if_some!` 让未指定的字段完全不干预 RocksDB 默认行为，升级 RocksDB 时不用同步改配置结构。代价是「哪些组合是危险的」没有校验，例如 `block_cache_size` 注释掉了 `set_block_cache_size`，只通过 `BlockBasedOptions` 生效，填了别处就静默无效。

### 取舍三：只读是接口收窄，不是权限系统

`KvStoreActionReadOnly` 与 `KvStoreActionReadWrite` 字段一模一样，构造成本为零，编译期就能挡住误写。代价是它挡不住「本来就有写权限的连接」——跨连接的访问控制交给 `ChannelMode`，两层之间没有任何绑定。把两层混为一谈，就会得出「配了只读视图就能安全挂冷数据」的错误结论。

### 取舍四：`compress` 布尔简写保留但允许被覆盖

老配置只要写 `compress = true` 就能上 Zstd，新配置可以写 `compression_type = "zstd"` 表达得更精确；两者并存且后者覆盖前者，是向后兼容的常用手法。代价是两个字段语义重叠，排障时要同时看配置里有没有后者。

## 边界与常见误解

**误解一：以为存在 `read_only = true` 这种 RocksDB 打开参数。** 仓内 `DB::open` 是唯一打开入口，没有任何只读打开调用；`access_read_only` 只是每次调用的视图对象，底层仍是同一个可写 `DB`。

**误解二：以为 `write_ahead_log` 在 `Options` 翻译阶段生效。** 翻译时它被显式写成 `write_ahead_log: _` 忽略，真正生效在 `do_write` 的 `WriteOptions.disable_wal`。所以关 WAL 不让库变只读，只让写入少了崩溃兜底。

**误解三：以为 `compress` 和 `compression_type` 可以填任意 RocksDB 压缩名。** `parse_rocksdb_compression_type` 只认 `none` 与 `zstd`，其他四种被注释掉（feature flag 未编入）；显式枚举覆盖布尔简写。

**误解四：以为 `write_buffer_size = 16384` 是 16 GB 或 16 KB。** 字段单位是 KB，翻译时乘 1024，默认值是 16 MB；注释里还挂着一条改成 MB 的 `TODO(major)`。

**误解五：以为只读视图绝不会写盘。** `get_object_count` 是 `KvStoreActionReadOnly` 上的方法，但发现 v1.10.0 遗留的有符号计数损坏时会 `database.put` 一次修复值。

**误解六：以为 `validate()` 会校验所有 RocksDB 参数。** 它只查三条：`write_buffer` 非零、`flush_after < inactive_after`、`consolidate_after < inactive_after`；其余靠 serde 类型与 RocksDB 自己。

**误解七：以为环境变量能热更新已打开的库。** `SONIC_STORE_KV_DATABASE__WRITE_AHEAD_LOG=false` 只在启动叠加时生效，`Options` 与 `Arc<KvStoreConfig>` 一旦构造就不再读新值；运行期改环境变量对已有进程毫无影响。

**误解八：以为 `compress = false` 等于「所有层都不压缩」。** 它只把 `set_compression_type(None)` 设进 Options，而 `wal_compression_type` 是独立字段；如果同时配了 WAL 压缩，WAL 照样压缩。两个字段各管一段，别混为一谈。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `core/src/config.rs` | `KvStoreDatabaseConfig` | 全部 RocksDB 打开参数，`deny_unknown_fields` |
| `core/src/config.rs` | `write_ahead_log` | 布尔开关，翻译时忽略、写路径使用 |
| `core/src/config.rs` | `validate` | 三条启动期不变量，违反即 panic |
| `core/src/store/kv/pool.rs` | `impl From<&KvStoreDatabaseConfig> for Options` | 解构 + `if_some!` 的固定项与条件项翻译 |
| `core/src/store/kv/pool.rs` | `open` | `Options::from` → `override_options` → `DB::open` |
| `core/src/store/kv/mod.rs` | `do_write` | 逐批 `disable_wal` 与 `write_opt` |
| `core/src/store/kv/mod.rs` | `access_read_only` | 只读视图的构造点 |
| `server/src/config.rs` | `Config::parse` | 默认值 / 文件 / 环境变量三层叠加 |
| `server/src/channel/mode.rs` | `ChannelMode` | 三种握手模式 |
| `server/src/channel/command.rs` | `COMMANDS_MODE_SEARCH` | 命令白名单，决定 PUSH/QUERY 谁可用 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`Config`、`KvStorePool`、`KvStore` 全部符号的出处。
- [Sonic CONFIGURATION.md](https://github.com/valeriansaliou/sonic/blob/master/CONFIGURATION.md)：`store.kv.database.*` 各字段的用户侧说明。
- [RocksDB Options 文档](https://github.com/facebook/rocksdb/wiki/Options)：`create_if_missing`、`write_buffer_size`、压缩与恢复模式的语义。
- [RocksDB WriteOptions 文档](https://github.com/facebook/rocksdb/wiki/Basic-Operations)：`disable_wal` 对 durability 的影响。
- [RocksDB Backup Engine](https://github.com/facebook/rocksdb/wiki/Backup-Engine)：备份前 flush 的原因，对应 `kv/backup.rs` 注释。

## 与主核 / AI 的关系

主核（`engine/db/`）把打开参数与权限边界都写成可检查的数据；Sonic 把打开参数交给 RocksDB 默认、把只读做成零成本视图、把访问控制做成三个字符串白名单。五条工程启示：

1. **默认值即行为。** `create_if_missing(true)`、`set_use_fsync(false)`、`Zstd` 默认都是「不说就发生」的决策，agent 生成的配置若省略这些字段，得到的是 RocksDB 默认而不是 Sonic 文档里写的默认。
2. **「只读」要分层命名。** 接口级只读视图、数据库级只读打开、连接级命令白名单是三件事，混用会得出错误的部署方案；给 agent 的权限模型应当把三者显式区分。
3. **逐次调用的安全开关必须有配套义务。** `disable_wal` 把持久性责任推给定时 flush 与备份前 flush，这两件事在注释里而不是类型里。
4. **兼容性修复会污染只读语义。** `get_object_count` 在只读视图里写盘，说明「只读接口」遇到历史脏数据时也需要一个明确的处置策略，而不是假装数据总是干净的。
5. **枚举白名单优先于自由字符串。** `parse_rocksdb_compression_type` 拒绝未编入的压缩名，把错误提前到启动期；这比让 RocksDB 在第一次写 SST 时失败要可控得多。
