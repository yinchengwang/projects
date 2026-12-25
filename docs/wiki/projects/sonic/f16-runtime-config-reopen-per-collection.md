---
project: sonic
feature: runtime-config-reopen-per-collection
title: "运行时配置不是热改开关：按集合登记、关掉库再重开，任务按集合过滤"
page_type: feature
schema_version: 2
refs:
  - path: server/src/channel/command.rs
    symbols: [dispatch_config, config_set, config_reset, merge, match_reset]
  - path: core/src/executor/mod.rs
    symbols: [Executor, DynamicConfig, DynamicConfigStore, DynamicConfigSonic, DynamicConfigRocksDb, RocksDbMemtable, set_dynamic_conf]
  - path: server/src/tasker/runtime.rs
    symbols: [Tasker, tick, run]
  - path: core/src/store/kv/pool.rs
    symbols: [KvStorePool, acquire, close]
---

# 运行时配置不是热改开关：按集合登记、关掉库再重开，任务按集合过滤

## 先讲个场景

运维人员在开启实验接口的实例上输入一条控制命令，期望某些 collection 的后台整理或刷写动作暂停，也能切换 RocksDB 的写入相关选项，而不用重启进程。命令确实返回 OK；随后该 collection 下一次访问时看起来照旧可用，但在 `INFO` 或继后日志里，关联数据库的连接却被关闭又打开了。若把这一操作理解成“配置文件中某个参数被从进程内存里改了”，只观察单条 `SONIC.*` 主字段是否生效，就容易漏掉真正被改动的是 **该 collection 对应的那个 KV 库**。

这条命令只接受深度一的 collection 名，不接收 bucket 名；它的作用域也不是整个进程。动态配置表保存的是某个集合哈希对应的几组 `Option`，而任务轮询另外按集合哈希筛选。因此这里要分清：进程退出时走的是人工强制路径，定时器走的是通常路径；运行时命令改的只是每个集合关闭/重开和定时任务的跳过条件。

## 一句话职责

`CONFIG <collection> SET …` 读取该集合现有的动态配置，合并输入的键值（单独出现的键按 `true` 处理），再调用 `Executor::set_dynamic_conf`。后者在 KV 池写锁内先 `close` 这个集合的数据库，再 `acquire(true, …)` 以覆盖后的 `Options` 重开，成功后才把新配置写进 `DynamicConfigStore`。`RESET` 把指定的键置回 `None`，无参时用默认配置。后台的 `Tasker::tick` 依据集合哈希读取这些 `Option`，决定某一动作是否跳过。

## 机制是什么

### 命令层只允许集合级寻址与有限的键名

`dispatch_config` 要求参数先给出集合（`StoreItemBuilder::from_depth_1` 拒绝带 bucket 的标识），随后才区分 `SET` 与 `RESET`。`merge` 只有六个键：三个 `sonic.*` 布尔、两个 `rocksdb.*` 布尔、一个 `rocksdb.memtable` 枚举（`default` 或 `vector`）。未知键记警告并返回 `not_found`，非法值返回 `invalid_meta_value(key[value])`。`RESET` 用 `match_reset!` 把每个键映射到具体字段，无参数时换成 `DynamicConfig::default()`；这两个分支都会调用同一个 `set_dynamic_conf`。

<figure class="wiki-viz" data-viz="sonic-f16-config-scope" data-kind="matrix-grid" data-title="命令一次只指向一个集合，配置项分属两族：任务跳过与 RocksDB 重开选项"></figure>

### 生效点分两条，不是一份配置文件

三个 `disable_*` 只影响定时任务筛选，不改变 KV 或 FST 写入规则；`disable_auto_compactions`、`unordered_write` 与 `memtable` 通过重开的 RocksDB 实例进入数据库选项。`set_dynamic_conf` 先关闭再重开，因此在这个集合下一次写或查之前，旧库句柄不再从池中取出；重开失败会返回错误，新配置不写入 `dynamic_conf_store`。不能把一个键的 `Some(false)` 与字段缺失视为同一含义，也不能把未登记在表中的集合推断成全部任务已禁用。

## 数据结构长什么样

### 两层 Option 记录显式值与默认行为

`DynamicConfig` 只含 `sonic` 与 `rocksdb` 两族；每个字段类型为 `Option<bool>` 或 `Option<RocksDbMemtable>`。`None` 表示命令没有请求这项设置，任务读取时配 `unwrap_or(false)` 或返回“不跳过”；`Some(false)` 则是明确恢复启用该类任务。`serde` 不参与这条路径，命令采用空白分隔，`part.split_once('=')` 找到的键值也原样送入 `merge`；值不是 `1` 或省略等宽松布尔，只有字符串 `true`、`false` 通过 `parse_bool`。

`DynamicConfigStore` 包着 `RwLock<HashMap<u32, DynamicConfig, …>>`。存入时用 `StoreItemPart::into_compact()` 作为键，读取时也用同一压缩键：命令层的集合名先构造 `StoreItemPart`，任务轮询则用已打开的 `KvStoreId` 或 `FstStoreId` 的 `as_collection_hash()` 取值。这里没有单独“所有集合”的记录；批次中的每个集合是各自的一条。

`RocksDbMemtable` 的 `Vector` 与 `Default` 都是枚举值，不会进入独立的持久文件。重开时只把 `Vector` 翻成具体的 `MemtableFactory` 与关闭并发 memtable 写；`Default` 与缺失都留在“不加这一项”。`DynamicConfigSonic` 三项的 `PartialEq` 表明结构可以逐字段比较，但命令层不使用等值判断来决定是否重开：`SET` 即使与现状相同也会走同一条关闭/重开路径。

`ConsolidateStats` 之外的这类计数字段并不在动态配置里；任务轮询只从每个集合哈希取出那六项，不把流程状态、打开图或 `last_flushed` 时间混进这张表。因此同一个集合的“抑制某项任务”与实际“这条任务已经访问过该对象”是两个观察：前者是命令登记的布尔，后者是池里的打开条目与各自时间戳。命令清空表项不会移除已在池中打开的对象，更不会改写它们的时长。

| 对象 | 内容 | 本页有效范围 |
|---|---|---|
| `DynamicConfig` | 六个 `Option` 字段 | 命令写、任务读，不直接包含文件路径或锁。 |
| `RocksDbMemtable` | `Default` 与 `Vector` 枚举 | 非映射到别的 memtable 类型；`None` 保持既有 opener 行为。 |
| `DynamicConfigStore` | 集合哈希的读写表 | 只在进程内存；进程重启后不会变回某文件里某行，未见持久化。 |
| KV 池中的库 | 按集合哈希缓存的 `Arc<KvStore>` 句柄 | 配置重开时会关闭；命令并不重开 FST 图。 |

`DynamicConfigStoreReadGuard` 让任务在一次轮询里持有整张表的读锁，表格内的 `iter()` 与 `get()` 都只借用这份哈希，不把某个集合的六个 `Option` 复制成任务对象。`DynamicConfig` 本身是 `Copy` 的小结构，但集合的寻址键仍是压缩后的 `u32`；同一集合在命令与任务两处都必须命中这个值。表里没有某项时按缺失处理：`disable_kv_flush_task` 为 `None` 或 `Some(false)` 的集合都会被任务扫描保留，只有 `Some(true)` 才会被跳过。登记抑制不替某个库做刷写或重开，任务跳过也不会把句柄从池里移除；两张观察面必须分开记录。

## 怎么实现的

### 命令解析只做逐字切分，不做统一反序列化

`SET` 段没有引号支持：参数由 `SplitWhitespace` 拆开，`part.split_once('=')` 后原样交给 `merge`；源码里的 `TODO` 明确记录了“没有带空格的引号值解析”。因此 `rocksdb.memtable=vector` 与单独写 `rocksdb.unordered_write`（当作 `true`）是两种合法输入，但把两个键隔开的空格、大小写与未知后缀都会改变最终进入 `merge` 的字符串；命令层只比较精确的 `true`、`false`、`default`、`vector`。

`dispatch_config` 在第一步用 `StoreItemBuilder::from_depth_1` 拒绝二层标识，所以 `CONFIG a:b SET …` 这类输入不会被解释为某个 bucket 的配置。命令的 collection 参数经过这一构造后得到 `StoreItemPart`，与表里存的集合哈希是同一个寻址空间；它不携带进程级默认值或全局配置路径。

`config_reset` 在有参数时先在 `match_reset!` 里对每个键单独置 `None`，若中途遇到未知键会提前返回错误，局部创建的新配置不会被提交；无任何参数时改为完整默认值，然后同样走重开。因此“RESET 一个键”与“RESET 全部”在表的更新范围上不同，但命令对数据库句柄的影响一致：均会关闭/重开一次。

### 先取配置副本，逐项合并，再重开

`config_set` 用 `get(collection).unwrap_or_default()` 获取旧值副本。`DynamicConfig` 是 `Copy`，局部另存再逐项覆盖；`merge` 对 `sonic` 三项与 `rocksdb` 三项逐项赋值，`memtable` 枚举通过字符串匹配区分 `default` 与 `vector`。一条命令可以带多个键值，但只对已识别的键应用。若中途某项返回错误，`set_dynamic_conf` 不会被调用，所以不会出现“只重开了一半”这种部分应用。

合并成功后 `set_dynamic_conf` 先完成 `KvStoreId::from_part`，然后在写锁下 `close`。`KvStorePool::close` 把句柄从池移除，不做刷写；这里没有强制 flush，所以丢弃的是内存中的打开对象。随后带 `Some(&mut kv_pool_write_guard)` 复用同一写锁调 `acquire(true, …)`。

重开闭包据新配置分别调用 `options.set_disable_auto_compactions`、`options.set_unordered_write`；memtable 为 `Vector` 时还要 `set_memtable_factory(Vector)` 并把 `allow_concurrent_memtable_write` 设为 `false`。选择 `Default` 或 `None` 不改这项，意味着不能指望 `CONFIG SET rocksdb.memtable=default` 把这个集合从先前设置的 vector memtable 切回默认，只能关闭该集合的数据库另开一个新的。此步实际重新打开时，读的仍是这一集合自己的数据目录。

<figure class="wiki-viz" data-viz="sonic-f16-reopen-check" data-kind="flow-chart" data-title="解析、合并、关旧库与带覆盖选项重开；成功后才写入内存配置表"></figure>

### 配置表与 KV 句柄不在同一次原子提交里

`set_dynamic_conf` 执行顺序是：拿池写锁、关闭旧库、在同一个锁下重开、释放写锁、最后 `insert` 进 `DynamicConfigStore`。若重开返回错误，函数提前返回，令命令得到 `internal_error`；配置表仍是旧值。若重开成功而插入是一步很快的内存写入，两者在时间上并不构成一个由持久化保证的单一事务，但在代码控制流上，插入位于成功路径之后。

这里没有把关闭失败当作单独错误分支：`close` 返回值是单元类型，它从池里移除条目即可。重开之后的新存储用 `new_conf.rocksdb` 的副本构造选项。即使写入表成功，也不保证随后所有读取都从新库取得数据：别的线程可能在表写入之前已持有旧句柄，或在池重新打开后读到由 `acquire` 缓存下来的同一实例。

命令路径的最后一个动作是表插入，在这之前没有任何地方把新配置写进文件。另一台不共享此表的进程读不到它。
反过来，A 的名称经压缩后作为一个 `u32` 键，同名的不同逻辑集合若压缩值相同，表本身不额外分辨，这一点由集合寻址层而不是动态配置表负责。命令的 collection 参数在此前已构造为 `StoreItemPart`，因此表只看到一个哈希，不保存原始文本名。

## 一次操作里数据怎么变

假设一个已登记集合 A，先执行 `CONFIG A SET rocksdb.memtable=vector rocksdb.unordered_write`（第二个键没给等号，被当成 `true`）。合并后局部配置的 `memtable` 为 `Vector`，`unordered_write` 为 `Some(true)`。重开时把 memtable 工厂设为 vector 实现并关闭并发 memtable 写入，之后调 `set_unordered_write(true)`；命令返回 `OK`。这一组只在 A 的库选项上生效，不作用到格式相同的别的 collection，也不改动 FST 桶。局部没有列出的 `disable_janitor_tasks` 等项保持旧值，如果 A 之前设为 `Some(true)`，这一次并未解除该抑制。

紧接着再执行 `CONFIG A RESET`。没有参数，`new_conf` 变成 `DynamicConfig::default()`，六个字段全部为 `None`，然后仍会关闭/重开 A 的 KV 库。新库选项不再携带自动压缩或无顺序写的显式设定，获取状态会跟随现有的 `rocksdb::Options` 默认与配置翻译；之前设置的 vector memtable 不会在重开闭包里被设回默认，故 `Default` 分支只是“不加这一项”。同样，表里的这三个任务开关回到“不跳过”。这个“重置”操作本身也要重开一次库，即使六项原本已全是 `None`。

若同一命令带了未认识的键如 `rocksdb.foo=1`，`merge` 返回 `NotFound`，外层转成协议错误，`set_dynamic_conf` 不被调用。此时既有集合句柄、既有动态配置，以及各自的定时动作都未因这次请求而关闭或重开。如果重开时新库打开失败，原句柄已经从表移除，而 A 的后续访问会再尝试打开；这不是一种可在旧选项上继续使用已关闭实例的方案。若随后重复一次内容完全相同的 `SET`，仍会发生一次重开，因为 `set_dynamic_conf` 不比较新旧配置是否相等。如果只省略某个键，旧表中的该键不会被这次局部合并抹去；只有 `RESET` 会把对应字段显式置 `None`，这也意味着“重置全部”会丢掉先前通过命令设置的全部六项，而不只是本次想替换的那一项。回执都是 `OK`，却对应三种不同的后续控制：局部保留、逐项清空与整表默认。

## 关键取舍

- **配置是集合粒度。** 用集合哈希作为唯一键，使大量 collection 各自持有不同的实验开关；代价是不能只对某一 bucket 设置任务跳过，也不能用不带集合的全局 `CONFIG` 修改所有集合。名字先经 `StoreItemPart` 压缩成哈希，所以命令指定的文本名与已登记表的哈希必须一致；这是本命令不负责查到的部分。
- **把选项变化落成重开，而非运行时原地修改。** RocksDB 的 `Options` 不是都能在打开的数据库上改变，于是 `close` 后以覆盖函数重新构造并打开。这使命令路径较长、会在该集合上短暂使池内无条目，但保证了新选项是下次打开时给出，而不是对既有打开实例宣称已生效。配置表写入发生在这之后。
- **动态配置只覆盖可选的实验项。** 六个键不足以表示所有可配参数，且表在进程内。命令行中其余配置仍需根据 `config` 文件在启动阶段装载；本层不提供全部历史的动态改动或持久保存。

## 边界与常见误解

- **`CONFIG SET` 不是改 `app_conf` 中的启动项。** `sonic.disable_kv_flush_task` 只被 tasker 的过滤闭包读取；它不重建进程级配置，也不改变退出闭包的强制 `flush(true, |_| true)`。即便集合在该表中设有禁用，退出路径用的过滤仍是全选。
- **`Vector` 与 `Default` 的设置不是两个方向的自由切换。** `Default` 分支不会显式写回默认工厂，只有 `Vector` 才设置新工厂及并发写选项。不能把 `RESET` 理解为恢复某个早期快照；它只是让表里对应 `Option` 缺失并重开一次。
- **写到配置表不等同于对所有已持有的句柄即时换选项。** 数据库重开与表更新是两条操作，其他请求仍可能带着旧库引用；`INFO` 报告的打开数量、命令的 `OK`、以及实际后续查询分别观察，不可由其中一项代替整幅状态。
- **命令成功不表示选项一定被应用成功。** `close` 不返回错误，重开闭包内的 `set_*` 调用若没有可失败返回值，则命令层的 `OK` 只是流程走完；相反，`acquire` 打开失败会变成 `internal_error`。因此同一响应码既可能来自一次完整重开，也可能来自一次已关闭但未成功打开的状态之外的分支，需要看日志与后来的访问。

## 源码落点

- [控制命令分支](/D:/opensource-repos/search/sonic/server/src/channel/command.rs#L1243-L1266)：`CONFIG` 参数的集合与动作。
- [SET 合并与 RESET](/D:/opensource-repos/search/sonic/server/src/channel/command.rs#L1276-L1409)：六个键的白名单、布尔解析、整表默认与键选择性清空。
- [动态配置类型与表](/D:/opensource-repos/search/sonic/core/src/executor/mod.rs#L87-L155)：字段、哈希存取与 `RocksDbMemtable`。
- [关闭与重开实现](/D:/opensource-repos/search/sonic/core/src/executor/mod.rs#L157-L219)：池写锁、选项覆盖、vector memtable 的并发写设置及配置表写入顺序。
- [任务轮询按集合跳过](/D:/opensource-repos/search/sonic/server/src/tasker/runtime.rs#L66-L121)：janitor、flush 与 consolidate 读取表的筛选。

## 参考

- [Sonic 控制命令实现](https://github.com/valeriansaliou/sonic/blob/master/server/src/channel/command.rs)：CONFIG SET/RESET 的源码出处；本页未在运行服务上发送实际控制命令。
- [Sonic 执行器与动态配置](https://github.com/valeriansaliou/sonic/blob/master/core/src/executor/mod.rs)：重开路径与选项覆盖的源码出处；不把一次内存登记当作跨进程持久化的证明。

## 与主核 / AI 的关系

在需要按租户临时关闭后台整理或刷写以保护一次评估运行时，可把这个命令的粒度当作集合级、进程内的实验开关；它并不存档为持久配置，也不能改变退出或手动控制的强制操作。模型上下文和文本内容不会因 memtable 工厂的改变而改变，检索到的词表与 KV 倒排仍分别由各自存储负责。把重开数据库当作一次“配置生效已确认”的检查，应当与旧句柄的存在、任务抑制和命令实际成功分开记录。
