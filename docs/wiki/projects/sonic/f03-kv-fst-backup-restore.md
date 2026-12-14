---
project: sonic
feature: kv-fst-backup-restore
title: KV 与 FST 的备份恢复：两套存储各自导出、分别回灌
page_type: feature
schema_version: 2
refs:
  - path: server/src/channel/command.rs
    symbols: [dispatch_trigger, BACKUP_KV_PATH, BACKUP_FST_PATH, CONTROL_TRIGGER_ACTIONS]
  - path: core/src/store/kv/backup.rs
    symbols: [backup, restore, dump_action, backup_item, restore_item, create_new_backup_flush, restore_from_latest_backup]
  - path: core/src/store/fst/backup.rs
    symbols: [backup, restore, dump_action, backup_item, restore_item, FstStorePathMode]
  - path: core/src/store/fst/mod.rs
    symbols: [FstStorePathMode, as_stream, count_words]
  - path: core/src/store/kv/pool.rs
    symbols: [close, open, store_access_lock]
---

# KV 与 FST 的备份恢复：两套存储各自导出、分别回灌

## 先讲个场景

你是 Sonic 的运维，半夜被叫起来：一台机器的数据目录被误删了一个 collection。你手上有昨天定时跑出来的备份目录，目录里只有两个子文件夹——`kv` 和 `fst`。你原本以为「备份」就是把整个数据目录 `tar` 一份，恢复时解压覆盖回去就完事。可你打开备份目录一看，KV 那侧是按 collection 哈希命名的子目录，里面是 RocksDB 的 backup engine 格式；FST 那侧是 `<collection>/<bucket>.fst.bck` 这样的纯文本，一行一个词。两边完全不是同一种东西。

这不只是文件格式不同。`TRIGGER backup <path>` 一条命令要同时导出两套形态迥异的数据：RocksDB 必须用官方 backup engine 做一致性快照，因为直接拷贝正在打开的 SST 文件会读到半写的状态；FST 图是不可变的，但增量词还留在内存的 `pending` 集合里，导出的必须是「已 consolidate 的图」的流式遍历结果。恢复时更麻烦：KV 要先关掉池里的 store、删掉旧目录、再用 `restore_from_latest_backup` 回灌；FST 要关掉图、删掉旧文件、逐行读文本再 `SetBuilder::insert` 重建。两条路各走各的，没有任何跨存储事务把它们绑在一起。

这一页就把这条运维链路从 `dispatch_trigger` 一路拆到两套 `backup_item` / `restore_item`，讲清每条命令怎么分派、每个条目怎么序列化、以及「只恢复一边」为什么会造成索引不一致。

## 一句话职责

`ChannelCommandControl::dispatch_trigger` 把 `TRIGGER backup/restore <path>` 拆成 `kv_pool.backup/restore(path/kv)` 与 `fst_pool.backup/restore(path/fst)` 两次独立调用，各自通过 `dump_action` 遍历目录、对每个 collection（KV）或 bucket（FST）执行 `backup_item` / `restore_item`，并在每个条目上拿对应池的写锁，使备份窗口内没有新的 store acquire。

## 机制是什么

### 一条控制命令，两次独立备份

`CONTROL_TRIGGER_ACTIONS` 列出三个动作：`consolidate`、`backup`、`restore`。`dispatch_trigger` 用 `data_part` 与 `last_part` 做参数匹配，`backup` 分支只接受恰好一个路径参数，否则返回 `InvalidFormat("TRIGGER backup <path>")`。路径随后被拆成两个子目录：`kv_pool.backup(&path.join(BACKUP_KV_PATH))` 与 `fst_pool.backup(&path.join(BACKUP_FST_PATH))`，其中 `BACKUP_KV_PATH = "kv"`、`BACKUP_FST_PATH = "fst"` 是写死在 `command.rs` 顶部的常量。只有两次调用都返回 `Ok` 才回 `Ok(vec![Ok])`，任一次失败就回 `InternalError`——注意这是「逻辑与」的短路还是顺序执行要看 Rust 的 `&&`：它先跑 KV，失败则 FST 根本不执行。所以一次失败的备份可能只写出了 KV 半边。

恢复分支同构：`kv_pool.restore(&path.join("kv")) && fst_pool.restore(&path.join("fst"))`。这个顺序意味着 KV 先被回灌、FST 后回灌；若 KV 成功而 FST 失败，库处于「KV 在新时点、FST 还在旧时点」的不一致状态，没有任何回滚。

<figure class="wiki-viz" data-viz="sonic-backup-restore-dispatch" data-kind="flow-chart" data-title="TRIGGER backup/restore 的分派：一条命令如何拆到两套 store 的独立备份路径"></figure>

### 两个池实现同一个接口形状，但内部完全不同

`KvStorePool` 与 `FstStorePool` 各自在 `backup.rs` 里实现 `pub fn backup(&self, path: &Path) -> Result<(), io::Error>` 与 `pub fn restore(...)`。签名相同，语义完全不同：

- **KV**：`backup` 先 `fs::create_dir_all(path)`，若 `kv_store_config.path`（数据根）不存在就直接 `Ok(())`——KV 目录是第一个 store 打开时才建的，没有库就没有备份。然后 `dump_action("backup", 数据根, 备份根, &Self::backup_item)`。
- **FST**：`backup` 同样先建目录，若 `fst_store_config.path` 不存在就返回空。`dump_action` 多传一个 `FstStorePathMode::Permanent` 参数，因为 FST 文件按模式分三种后缀，备份必须以Permanent模式读源文件。

`dump_action` 是目录遍历器：KV 版 `fs::read_dir(read_path)` 后只处理 `file_type().is_dir()` 的条目（每个 collection 一个目录），把目录名当十六进制哈希交给 `fn_item`；FST 版是两层循环——外层遍历 collection 目录，内层遍历 bucket 文件，用 `strip_suffix(fst_extension)` 筛出 `.fst` 文件（`.fst.tmp` 与 `.fst.bck` 会被跳过），再交给 `fn_item`。两个 `dump_action` 的共同点是 `?` 传播第一个错误：任何一个条目失败，整个备份立刻中止，不做部分成功标记。

### 备份条目：RocksDB 引擎 vs 文本流

KV 的 `backup_item` 做五件事：拿写锁 → 删除旧的备份目录 → 建新目录 → 打开 backup engine → 创建快照。最讲究的是打开方式：代码先查池里有没有该 collection 的 store，有就 `create_new_backup_flush(&store.database, true)`（先 flush 再备份，把 memtable 里可能还没写 WAL 的数据落盘）；没有就 `self.open(store_id, |_| {})` 打开一个临时连接，用 `create_new_backup`。注释写明了原因——RocksDB 拒绝在同一进程内打开已持 `LOCK` 的库，所以不能无条件 `open`。

FST 的 `backup_item` 不调任何引擎：它 `File::create` 一个 `.fst.bck` 文件，包上 `io::BufWriter`，`self.open(store_id)` 打开图后 `as_stream()` 拿到 `fst::set::Stream`，`while let Some(word) = stream.next()` 逐词 `write_all(word)` 再写一个换行。变量 `count_words` 一路累加，最后打进 info 日志。这是真正的流式序列化——它从不把整张词表读进内存，大词表的备份内存占用是常数级的。

### 恢复条目：先关、再删、再灌

KV 的 `restore_item` 拿写锁后强制 `self.close(store_id, None)` 把 store 从池里摘掉，然后 `fs::remove_dir_all` 删掉旧库目录、`create_dir_all` 重建，最后用 backup engine 的 `restore_from_latest_backup(&kv_path, &kv_path, &DBRestoreOptions::default())` 回灌最新备份。它总是恢复「最新」那一份，没有按时间点选择的入口。

FST 的 `restore_item` 拿写锁、`self.close(store_id)`、删掉 `.fst` 文件，然后建 `BufWriter<File>` 与 `BufReader<File>`，把 `SetBuilder` 立在目标文件上，`for word in reader.lines()` 每读一行就 `builder.insert(word)`，最后 `finish()` 生成新图。注意它读的是 `FstStorePathMode::Backup` 后缀（`.fst.bck`），写的是 `Permanent` 后缀（`.fst`）——`dump_action` 传入的 `path_mode` 正是用来在两侧之间切换后缀的。

### 并发闸门：为什么 backup/restore 要拿写锁

两个 `backup_item` / `restore_item` 都在开头拿 `store_access_lock.write()` 或 `graph_access_lock.write()`，注释写明「prevents store to be acquired from any context」。这把锁覆盖整个条目处理：备份期间，任何走 executor 的查询在 `lock_read_access()` 处就会阻塞，不会 acquire 到正在备份的 store，也不会在恢复删文件时读到半截状态。代价是所有 collection 的备份串行——同一时刻只有一次 backup_item 在跑，因为写锁是独占的。对运维操作来说这个代价可以接受。

<figure class="wiki-viz" data-viz="sonic-backup-restore-item-stream" data-kind="step-machine" data-title="FST backup_item 逐个词条写入 .fst.bck：流式序列化而不是一次性加载"></figure>

## 数据结构长什么样

### 备份目录的两套布局

备份根目录下只有两个子目录，名字由 `BACKUP_KV_PATH` / `BACKUP_FST_PATH` 固定：KV 侧是 `kv/<collection_hash>/`（RocksDB backup engine 格式，每个 collection 一个完整快照目录）；FST 侧是 `fst/<collection_hash>/<bucket_hash>.fst.bck`（行分隔文本，每个 bucket 一行一词）。两层布局正好映出存储分层：KV 按 collection 一个库，FST 按 collection+bucket 一个图。

### `FstStorePathMode` 三档后缀

| 模式 | 后缀 | 谁用 |
|---|---|---|
| `Permanent` | `.fst` | 正式图，查询与备份源 |
| `Temporary` | `.fst.tmp` | consolidate 写新图的临时文件 |
| `Backup` | `.fst.bck` | 备份导出与恢复源 |

`extension()` 方法把枚举翻译成后缀，备份用 `Permanent` 读源、用 `Backup` 写目标；恢复反过来。`strip_suffix(fst_extension)` 让 `dump_action` 只挑后缀精确匹配的文件——临时文件不会被误备份。

### RocksDB backup engine 的三个对象

`DBBackupEngineOptions::new(path)` 指定备份存放目录，`rocksdb::Env::new()` 提供文件环境，`DBBackupEngine::open(&options, &env)` 拿到引擎实例。备份调用 `create_new_backup(&db)` 或 `create_new_backup_flush(&db, true)`，恢复调用 `restore_from_latest_backup(&db_dir, &wal_dir, &options)`。三个对象都是函数内局部量，离开 `backup_item` / `restore_item` 即被 drop——备份引擎不进池、不缓存。

### 行分隔文本的格式约束

`.fst.bck` 每行一个词，无转义、无长度前缀。`fst::Set` 的词是任意字节串，但 Sonic 只把合法 UTF-8 的词写进图（`FstStreamIterator` 用 `str::from_utf8` 过滤非 UTF-8），所以 backup_item 直接 `write_all(word)` 是安全的。恢复时 `reader.lines()` 按行读，`SetBuilder::insert(&str)` 逐条插回。这个格式极简，代价是词本身不能含换行——而 Sonic 的分词器把换行当分隔符，不会产生含换行的词。

### 三条路径的读写职责对照

把 KV 备份、FST 备份、KV 恢复三条路径放在一张表里，能看出它们对「关店、删旧、写新」三步的取舍差异：

| 步骤 | KV backup_item | FST backup_item | KV restore_item | FST restore_item |
|---|---|---|---|---|
| 拿写锁 | `store_access_lock.write()` | `graph_access_lock.write()` | `store_access_lock.write()` | `graph_access_lock.write()` |
| 关 store | 不关，优先复用池中实例 | 不关，只读打开图 | `close(store_id)` 摘除 | `close(store_id)` 摘除 |
| 删旧目标 | `remove_dir_all(备份子目录)` | `remove_file(.fst.bck)` | `remove_dir_all(旧库目录)` | `remove_file(.fst)` |
| 写新目标 | backup engine 快照 | BufWriter 逐词文本 | `restore_from_latest_backup` | SetBuilder 逐行重建 |
| 是否改池 | 否 | 否 | 是（移除映射） | 是（移除映射） |

备份路径都不改池——它们只是读取已有数据写出副本；恢复路径都改池——它们把旧 store 从映射摘除，逼下次查询走冷路径。这个差别解释了为什么 `INFO` 的 open count 在备份前后不变，却在恢复后短暂下降。

### 哈希文件名是可逆的锚点

备份目录里的 `<collection_hash>` 与 `<bucket_hash>` 不是随机数，而是 `StoreItemPart::into_compact()` 产生的 u32 十六进制表示（对应 9 字节键里的 bucket 4 字节段）。`KvStoreId::try_from_hex(collection_hash)` 与 `FstStoreId::try_from_hex(collection_hash, bucket_hash)` 在 backup_item / restore_item 里把字符串反解回 id，从而能定位池里的 store 或算出正式文件路径。这意味着运维仅凭备份目录名就能反推它属于哪个 collection/bucket（前提是知道哈希映射），也让恢复时无需额外清单文件——目录名本身就是索引。

## 怎么实现的

### 第一步：命令解析只认两个参数形态

`dispatch_trigger` 的 `match (data_part, last_part)` 对 backup/restore 都只接受 `(Some(path), None)`。多一个参数或少一个参数都返回 `InvalidFormat`。这里没有对路径做规范化或校验——`Path::new(path)` 直接拼子目录。路径写错时错误来自 `fs::create_dir_all` 或 backup engine，而不是命令解析层。

### 第二步：两次调用的顺序语义

`&&` 短路让 KV 先执行。备份场景里，如果 KV 备份失败（例如磁盘满），FST 备份根本不会启动——备份目录里只留下半个 `kv/` 或干脆什么都没有。恢复场景更危险：KV 恢复成功、FST 失败，服务重启后 KV 的 posting 指向新时点的 IID，FST 词表还是旧的，前缀补全与纠错查不到新词。源码没有为这种半恢复状态写任何检测或补偿，它依赖运维在恢复失败后重跑整条命令。

### 第三步：dump_action 的目录遍历与错误传播

KV 版只遍历一层 collection 目录；FST 版遍历两层并筛后缀。两者都对每个条目调用 `fn_item(self, write_path, entry_path, hash...)`，并用 `?` 在第一个错误处中止。这意味着「部分备份」是可能的：前几个 collection 已经写出，后面的失败会让函数提前返回 Err，但已写出的文件留在磁盘上。下次重跑时 `backup_item` 会先 `remove_dir_all` 或 `remove_file` 删掉旧的同名备份再重建，所以重复执行是幂等的。

### 第四步：KV 备份的「打开还是复用」分叉

`backup_item` 查池：`self.read().unwrap().get(&store_id).map(Arc::clone)`。有 store 就 `create_new_backup_flush(&store.database, true)`——第二个参数 `true` 表示先 flush；这是关了 WAL 的场景下唯一能拿到完整数据的办法。没有 store 就 `self.open(store_id, |_| {})` 开一个临时库，用 `create_new_backup`。这个分叉是必需的：RocksDB 的 `LOCK` 文件让同进程重复打开同一目录失败，而池里的 store 已经占着 `LOCK`。

### 第五步：KV 恢复的「强制关店」

`restore_item` 第一件事是 `self.close(store_id, None)`，把 store 从池映射里移除。但 close 只是移除 `Arc`，如果还有查询持有克隆，数据库实际还开着。写锁此时已挡住新 acquire，却不保证旧持有者已经退出。紧接着 `fs::remove_dir_all(&kv_path)` 删目录——在 Windows 上若文件仍被占用会失败，在 POSIX 上则可能出现「打开句柄指向已 unlink 文件」的状态。这是恢复路径的一个实际边界：它要求恢复时服务处于低流量或已停止写入的状态，源码靠写锁挡新流量，但不等待旧持有者。

### 第六步：FST 流式备份与逐行重建

FST 的 `backup_item` 用 `BufWriter` + `while let Some(word) = stream.next()` 逐词写；`restore_item` 用 `BufReader::lines()` + `SetBuilder::insert` 逐词读。两边的复杂度都是 O(词数)、空间 O(1)（除 BufWriter 缓冲）。这使大词表备份不会把整张图读进内存。代价是恢复后的 FST 图会按插入顺序重建，和原先 consolidate 写出的图在字节层面未必一致——但 `fst::Set` 的语义（有序、可搜索）不变。

### 第七步：两套存储的一致性靠「同时备份」而非事务

Sonic 没有跨 RocksDB 与 FST 的事务。一致性窗口靠两点缩小：一是 backup 时两边都拿写锁，阻止备份期间的新写入；二是 `&&` 让两次备份紧邻执行。但两次备份之间仍有时间差——KV 的 backup engine 快照与 FST 的 stream 遍历不是同一瞬间的原子快照。如果在 KV 备份完成后、FST 备份开始前有写入（绕过 executor 直接写池的代码），两边就会错位。正常服务路径都持写锁，所以窗口内没有写入；这是一条靠纪律而非机制保证的不变量。

<figure class="wiki-viz" data-viz="sonic-backup-restore-state" data-kind="state-diff" data-title="restore 前后 KV 键与 FST 图的对照：只恢复一边会造成索引不一致"></figure>

## 一次操作里数据怎么变

拿一次 `TRIGGER backup /var/backups/sonic` 走全流程，只看磁盘形态。

1. **命令进入**：`dispatch_trigger` 匹配 `("backup", Some("/var/backups/sonic"), None)`，拼出 `/var/backups/sonic/kv` 与 `/var/backups/sonic/fst`。
2. **KV 备份**：`kv_pool.backup` 建 `kv/` 目录，遍历数据根下的 collection 哈希目录。对每个哈希，`backup_item` 拿写锁，删旧备份目录、建新目录、打开 backup engine。池里有 store 时 `create_new_backup_flush` 先 flush 再快照；快照写入 `kv/<hash>/`。日志记下 collection 哈希。
3. **FST 备份**：KV 成功后才轮到 FST。`fst_pool.backup` 建 `fst/` 目录，遍历 collection 目录与其中的 `.fst` 文件。`backup_item` 拿写锁，打开图，逐词写 `fst/<hash>/<bucket>.fst.bck`，每个词一行，`count_words` 累加。
4. **返回**：两边都 `Ok`，`&&` 结果为真，回 `Ok(vec![Ok])`。`INFO` 里看到的 open count 不变——backup 不往池里留新 store，临时打开的 `origin_kv` / `origin_fst` 随函数返回被 drop。

再补一个恢复后的状态对照，看「只恢复一边」到底错在哪。假设备份时点 KV 里词 `foo` 映射到 IID 7，FST 图里有 `foo`；此后又写入 `bar`，KV 里多出 `bar → IID 8`，FST 增量里也多了 `bar` 但还没 consolidate。此刻做一次不完整恢复：只跑 `kv_pool.restore`，FST 不跑。KV 回到备份时点，`bar → IID 8` 消失；FST 磁盘文件仍是「有 foo、无 bar」的旧图（因为 `bar` 只在内存 pending 里，从未进磁盘）。这时两边恰好一致——但纯属巧合。换成另一个常见情形：备份时 `foo` 已在 KV 与 FST 两边落盘，备份后执行一次 consolidate 把 `bar` 写进 FST 文件，但 KV 的 WAL 关了还没 flush；此时只恢复 KV，`bar` 在图里却不在 posting 里。前缀查询 `BAR` 会返回 `bar` 这个词，搜索 `bar` 却拿不到任何对象 id。源码里没有检测这种错位的工具，只能靠人工比对两侧内容。

完整恢复时，两次 restore 都会 close 池里的对应 store。所以命令返回后池映射里这两个 id 不存在，第一批查询会经历冷启动：KV 侧重新 `DB::open`，FST 侧的 `open` 方法用 `fst::Set::from_path` 从磁盘加载图（图不存在时用 `from_iter` 造空集），`last_used` 重新计时。运维视角上，恢复不是「立刻恢复服务」，而是「让磁盘回到旧时点，流量自然会重新打开它」。

恢复时顺序相反地改变状态：KV 的 `restore_item` 先 close、删旧库目录、backup engine 回灌最新快照到原路径；FST 的 `restore_item` 先 close、删 `.fst`、逐行读 `.fst.bck` 用 `SetBuilder` 重建并 `finish()`。两端都成功后，池映射里已经没有这两个 id 的条目——下一次查询 acquire 会走冷路径重新打开磁盘上刚恢复的库和图。

最容易出错的是第 3 步与第 2 步之间的时间差：如果有人在这段窗口里绕过 executor 直接写了一个词（例如某个测试钩子），KV 快照里没有它而 FST 文本里有它。恢复后这个词存在于词表却不在 posting 里，前缀查询返回它、点进去却是空结果。Sonic 的应对不是事务，而是「所有正规写路径都持写锁」这条纪律。

## 关键取舍

**流式文本 vs 二进制图。** FST 备份选择逐词写文本而不是直接拷贝 `.fst` 文件，换来的是格式可读、可手工编辑、可跨 fst crate 版本恢复；代价是恢复必须逐词 `SetBuilder::insert`，大词表恢复比文件拷贝慢，且重建后的图字节布局可能与原件不同。

**RocksDB backup engine vs 文件拷贝。** KV 侧用官方引擎，得到一致性快照与增量备份能力；代价是备份格式与 RocksDB 版本绑定，不能像 FST 文本那样跨版本手工恢复。

**两次独立调用 vs 跨存储事务。** `&&` 串起两次备份，实现简单、两侧可独立演进；代价是「半备份」「半恢复」状态无人检测，一致性靠写锁与执行顺序维护。

**备份时复用池中 store vs 一律重新打开。** 复用省一次 open，还能 flush memtable 里的未落盘写；代价是 backup_item 必须处理「池里有没有」这个分叉，并依赖 RocksDB 的 LOCK 语义。

## 边界与常见误解

**误解一：以为备份会导出 `pending` 集合里的增量词。** 不会。`backup_item` 遍历的是 `graph: fst::Set` 的 stream，pending 词只在 consolidate 之后才进图。刚 PUSH 但还没 consolidate 的词不在备份里。

**误解二：以为 `TRIGGER backup` 只写一个文件。** 它写整个目录树：KV 侧每 collection 一个 backup engine 目录，FST 侧每 collection+bucket 一个 `.fst.bck`。备份前要确保目标目录可写、空间够放两份完整数据。

**误解三：以为 `&&` 会让任一侧失败时整体回滚。** 不会。它只是短路后续调用，已经写出的文件留在磁盘上。重复执行靠 `remove_dir_all` / `remove_file` 保证幂等，不靠事务。

**误解四：以为恢复后可以按时间点选备份。** `restore_from_latest_backup` 固定取最新一份，没有时间点参数。要做多版本保留得靠运维在目录层面自己管理。

**误解五：以为 `.fst.tmp` 也会被备份。** `dump_action` 用 `strip_suffix(".fst")` 精确筛选，`.fst.tmp` 与 `.fst.bck` 都不匹配，不会被当成源。

**误解六：以为恢复会把 store 重新打开。** `restore_item` 只 close 并回灌磁盘；池映射里没有该 id，下次 acquire 才走冷路径打开。恢复命令本身不预热缓存。

**误解七：以为备份目录里的哈希只是文件名。** 它们是 `into_compact()` 的 u32 十六进制形式，与 9 字节键里的 bucket 段对应；`try_from_hex` 能从目录名反解出 store id。目录布局本身就是索引。

**误解八：以为只恢复 KV 就一定不一致。** 若备份后 FST 增量词从未 consolidate 落盘，只恢复 KV 时两边可能恰好都停在旧时点。这种一致纯属时序巧合，源码里没有校验对齐的工具。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/channel/command.rs` | `dispatch_trigger` | backup/restore 命令分派与 `&&` 顺序 |
| `server/src/channel/command.rs` | `BACKUP_KV_PATH` / `BACKUP_FST_PATH` | 两个子目录常量 `kv` / `fst` |
| `core/src/store/kv/backup.rs` | `backup` / `restore` / `dump_action` | KV 目录遍历与条目调度 |
| `core/src/store/kv/backup.rs` | `backup_item` / `restore_item` | flush 快照、close/删/回灌 |
| `core/src/store/fst/backup.rs` | `backup` / `restore` / `dump_action` | FST 两层目录遍历与后缀筛选 |
| `core/src/store/fst/backup.rs` | `backup_item` / `restore_item` | 逐词文本流与 SetBuilder 重建 |
| `core/src/store/fst/mod.rs` | `FstStorePathMode` | 三档后缀 Permanent/Temporary/Backup |
| `core/src/store/kv/pool.rs` | `close` / `open` | restore 前置摘除与临时打开 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/store/*/backup.rs` 与 `server/src/channel/command.rs`，本页所有符号出处。
- [RocksDB Backup Engine 文档](https://github.com/facebook/rocksdb/wiki/Backup-And-Checkpoints)：backup engine 的快照与恢复语义。
- [fst crate 文档](https://docs.rs/fst/latest/fst/)：`Set`、`SetBuilder` 与 `Stream` 的不可变图模型。
- [Sonic PROTOCOL.md](https://github.com/valeriansaliou/sonic/blob/master/PROTOCOL.md)：`TRIGGER` 控制命令的协议定义。

## 与主核 / AI 的关系

主核 `engine/db/` 的 WAL redo/undo 让每次写入可回放，恢复是日志重放而不是两套存储各自快照。对照这一页，五条启示：

1. **跨存储的复合操作必须声明原子性边界。** Sonic 的「KV 快照 + FST 文本」靠 `&&` 串接，半恢复状态无人检测。给 agent 设计多存储写入时，要么引入事务协调器，要么把「可能不一致」写成可观测状态。
2. **流式序列化适合大结构。** FST 逐词写文本、内存 O(1)，是可直接复用的模式；让 agent 写导出功能时优先考虑流而不是全量加载。
3. **复用活跃资源要处理分叉。** KV backup 既要复用池中 store（flush memtable），又要处理池里没有时的临时打开。这类「热路径/冷路径」分叉是备份类功能的常见复杂度来源。
4. **一致性靠纪律不如靠机制。** 所有正规写路径持写锁才让两次备份窗口内无写入；若有代码绕过，一致性就破。把拿锁封装进不可绕过的入口，比到处写注释更可靠。
5. **恢复不预热缓存是有意解耦。** 命令只回灌磁盘，下次查询自然冷启动打开。这让恢复逻辑简单，但运维要预期恢复后第一批查询会慢。
