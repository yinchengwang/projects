---
project: sonic
feature: store-pool-shared-lock
title: store 池的打开、复用与读写锁闸门
page_type: feature
schema_version: 2
refs:
  - path: core/src/store/kv/pool.rs
    symbols: [KvStorePool, acquire, lock_read_access, lock_write_access, close, KvStoreId, from_atom]
  - path: core/src/store/fst/pool.rs
    symbols: [FstStorePool, acquire, lock_read_access, lock_write_access, FstStoreId, from_parts, store_path, consolidate]
  - path: core/src/store/generic.rs
    symbols: [StoreGenericPool, StoreGenericPoolExt, proceed_acquire_cache, proceed_acquire_open, proceed_janitor, dispatch_erase]
  - path: core/src/executor/macros.rs
    symbols: [executor_kv_lock_read, executor_kv_lock_write]
  - path: core/src/executor/count.rs
    symbols: [counto, countb, countc]
---

# store 池的打开、复用与读写锁闸门

## 先讲个场景

你把 Sonic 服务跑起来了，客户端每秒发来几百条 `QUERY`，散落在几十个 collection、上百个 bucket 上。你打开 `INFO`，看到 `kv_open_count` 和 `fst_open_count` 两个数——它们是进程当前打开的 store 数量。你本来以为「每个 bucket 一个 RocksDB 目录、一个 FST 文件」，查询时临时打开、用完就关，那 `open_count` 应该随并发查询上下起伏才对。可它稳定在一个不大不小的数上：长期被查的那批 bucket 一直在池里，很久没人碰的才在某个时刻悄悄消失。

这时有三个问题会同时冒出来。第一，两条并发 `QUERY` 打到同一个 collection，会不会各自 `DB::open` 一次同一个目录？RocksDB 的 `LOCK` 文件不允许同一进程内重复打开，真这么做第二条就报错了。第二，运维发来 `TRIGGER consolidate` 或一次备份，它要把整张 FST 图重写、删掉旧文件，如果这时正好有读者在流式遍历这张图，读的是旧文件句柄还是新文件？第三，`FLUSHC` 这种清空命令要求「一个读者都不能在」，它凭什么保证这一点——靠的是锁，还是靠调用方自觉？

答案藏在两个池结构里：`core/src/store/kv/pool.rs` 的 `KvStorePool` 与 `core/src/store/fst/pool.rs` 的 `FstStorePool`。它们把「按 id 缓存已打开的 store」和「谁可以碰这批 store」拆成了两组完全不同的锁：前者是 `pool` 这个 `RwLock<HashMap<…, Arc<…>>>` 加一把 `Mutex` 型的 acquire 锁，后者是 `store_access_lock` / `graph_access_lock` 这把 `RwLock<()>` 闸门。这一页讲清楚这两组锁各自管什么、为什么必须分开，以及一次 acquire 从缓存命中到真正打开文件要走几步。

## 一句话职责

`KvStorePool` 与 `FstStorePool` 是「按 id 缓存已打开 store 的池」：所有 store 通过 `acquire` 获取，命中缓存就递增 `last_used` 并返回一个 `Arc` 克隆，未命中才真正打开文件并写入池；池上的 `store_access_lock` / `graph_access_lock` 是一把进程级的读写闸门，只读 executor（search、list、suggest、counto）持读锁，清空、备份、恢复、janitor 与 FST 整图重写持写锁，从而让读者与破坏性操作互斥。

## 机制是什么

### 两组锁，各管一件事

最容易混淆的就是「池的锁」和「访问的锁」。它们虽然都是 `RwLock`，管的却不是同一件事。

池本身是 `pool: Arc<RwLock<HashMap<KvStoreId, Arc<KvStore>>>>`（KV）与 `graph_pool: Arc<RwLock<HashMap<FstStoreId, Arc<FstStore>>>>`（FST）。这把 `RwLock` 只保护「id → store」这张映射的读写：查缓存时拿读守卫，插入或移除时拿写守卫，拿完就放，绝不跨越一次实际的查询或写入。它是一把**短临界区**的锁。

真正决定「这个 store 现在能不能被用」的是另一把锁：`store_access_lock: Arc<RwLock<()>>` 与 `graph_access_lock: Arc<RwLock<()>>`。它是一个零大小的占位锁，只借 `RwLock` 的读写语义——多个读者可以同时 `read()`，写者 `write()` 时把所有读者挡在外面。池对外暴露 `lock_read_access()` 与 `lock_write_access()` 两个方法，分别返回 `RwLockReadGuard<'a, ()>` 与 `RwLockWriteGuard<'a, ()>`，调用方把守卫绑定到一个局部变量，让它的生命周期覆盖整段操作。

<figure class="wiki-viz" data-viz="sonic-store-pool-acquire-path" data-kind="graph-relate" data-title="KvStorePool 与 FstStorePool 的 acquire 路径：id 到 store 的两层映射与两组锁"></figure>

换句话说：**池锁保护容器，访问锁保护语义**。前者短、后者长；前者每次查映射都要拿，后者一次查询只拿一次。把它们分开的理由很实在——如果把访问语义也压进 `pool` 这把 `RwLock`，那么一个查询就得全程持有映射的读守卫，期间 janitor 想淘汰一个过期 store 就拿不到写锁，整个池会被一条慢查询钉住。现在的拆法让「淘汰」与「查询」各走各的锁，只在真正需要互斥的破坏性操作上才把访问锁升级成写。

### acquire 的四步：先算 id，再上 acquire 锁，再查缓存，最后才打开

`KvStorePool::acquire` 的签名带四个参数：`create_if_missing: bool`、`collection: StoreItemPart`、一个可选的 `write_guard: Option<&mut RwLockWriteGuard<'a, HashMap<KvStoreId, Arc<KvStore>>>>`、以及一个 `override_options: impl FnOnce(&mut rocksdb::Options)` 闭包。逐段看：

1. **算 id**：`let store_id = KvStoreId::from_part(collection)`，把借来的 collection 字符串哈希成固定大小 id。FST 侧对应 `FstStoreId::from_parts(collection, bucket)`，因为它按 collection+bucket 两级开图。
2. **上 acquire 锁**：`let _acquire = self.store_acquire_lock.lock().unwrap()`。源码注释写得很直白——这防止同一个 collection 上的两个数据库被同时打开。FST 侧的同名锁是 `graph_acquire_lock`。这是一把 `Mutex`，不区分读写：任何一次「打开新 store」都是串行化的。
3. **查缓存**：如果调用方传了 `write_guard`（说明它已经持有映射的写守卫），就直接读它；否则 `let store_pool_read = self.pool.read().unwrap()` 拿读守卫。命中就调 `StoreGenericPoolExt::proceed_acquire_cache`。
4. **未命中才打开**：先算 `can_open_db = create_if_missing || self.kv_store_config.store_path(store_id).exists()`。只读路径传 `create_if_missing = false`，数据库目录不存在时直接 `return Ok(None)`——绝不因为一次查询就在磁盘上凭空造一个空库。存在则走 `proceed_acquire_open`，它调 `build`（内部 `self.open(store_id, override_options)`，`DB::open(&db_options, path)`），成功后把 store 包进 `Arc` 插入映射。

`override_options` 是 `FnOnce` 而不是一个Options值，因为某些调用点（比如只读打开）需要在打开前临时改 RocksDB 选项，而这份改动只对这一次打开生效，不进池、不污染后续 acquire。`build` 还会给新 store 填上 `last_used`、`last_flushed`、一把独立的 `lock: RwLock<()>`，以及 `iid_incr_per_bucket` 缓存——后三者都属于「这个 store 自己的状态」，不属于池。

### 命中缓存为什么还要上 acquire 锁

看起来奇怪：缓存命中只是读一下 map、clone 一个 `Arc`，为什么也先 `store_acquire_lock.lock()`？原因是「查缓存」和「打开并插入」必须作为一个不可分割的整体。设想两条并发 acquire 同时未命中：如果不在外层串行，它们会各自 `DB::open` 同一个目录，第二条撞上 `LOCK`；或者两条都打开成功，后插入的覆盖先插入的，先返回的那条 `Arc` 变成池外孤儿。现在的写法把「检查—打开—插入」整段包在一把互斥锁里，代价是所有首次打开串行、热查询的缓存命中也要争这把锁，换来的是「同一个 id 永远只有一个 store 实例」。

缓存命中后立即 `proceed_acquire_cache`：把 `last_used` 写成 `SystemTime::now()`，再 `Arc::clone` 返回。写 `last_used` 要拿 store 自己的 `RwLock`，这是一次极短的写；它的意义是让 janitor 认为这个 store「刚被用过」，从而不会在下次扫描时淘汰它。热查询越频繁，`last_used` 越新，store 就越稳地留在池里——这就是「重复查询不用每次重新打开文件」的完整机制。

### janitor：先关闸，再扫描，再淘汰

`StoreGenericPoolExt::proceed_janitor` 是池的回收器。顺序很关键：

1. `let _access = self.access_lock().write().unwrap()`——**先把访问锁升级成写**，注释写明这阻止任何上下文再 acquire store。这一步让「淘汰」和「使用中」互斥。
2. `let store_pool_read = self.read().unwrap()`——拿映射读守卫，遍历所有符合 filter 的项。
3. 对每个 store 读 `last_used`，算 `elapsed()`。这里有一段专门的容错：虚拟化环境里系统时钟可能倒退，`elapsed()` 会返回负向误差，代码 `unwrap_or_else` 把它归零，避免 `unwrap()` 崩溃进而**毒化互斥锁**（poisoned mutex）。这是很实在的工程细节——一个时钟回拨不该让整个池永久不可用。
4. `elapsed >= consider_inactive_after_secs()`（来自配置 `pool.inactive_after`）的 id 收集进 `removal_register`。
5. 若有要删的，先 `drop(store_pool_read)` 释放读守卫，再拿写守卫逐个 `remove`，最后用 `RwLockWriteGuard::downgrade` 把写守卫降级回读守卫返回——这样调用方拿到的仍是「池的只读视图」，却避开了再次加锁。

<figure class="wiki-viz" data-viz="sonic-store-pool-lock-matrix" data-kind="matrix-grid" data-title="读写锁互斥矩阵：search/list/counto 持读锁，flushc/backup/restore/janitor 持写锁"></figure>

### executor 侧的读锁：谁来持、持多久

池只是提供 `lock_read_access()` / `lock_write_access()`，真正决定持锁的是 executor 层：

- `search`、`list`、`suggest`、`push`、`pop`、`counto`、以及已弃用的 `legacy_countb` 在入口处 `let _fst_read_guard = self.fst_pool.lock_read_access()` 或 `let _kv_read_guard = self.kv_pool.lock_read_access()`（有的两个都拿）。守卫用下划线开头绑定，只为让生命周期覆盖整个函数体。
- `FLUSHC`（`flushc`）同时拿 `kv_pool.lock_write_access()` 与 `fst_pool.lock_write_access()` 两把写锁，清空两边。
- `FLUSHB`（`flushb`）拿 `kv_pool` 读锁 + `fst_pool` 写锁——桶级 flush 只重写 FST 图，KV 仍可并发读。
- 备份/恢复（`backup.rs`、`fst/backup.rs`）在每个条目的 `backup_item` / `restore_item` 里拿对应池的写锁，保证备份时 store 不被 acquire。
- `proceed_erase_collection` 先 `self.close(store_id, None)` 把 store 从池里摘掉，再 `fs::remove_dir_all`。

这里有一处必须讲清的边界：**`acquire` 本身不检查访问锁**。访问锁是 executor 层在调用 `acquire` 之前主动拿的。也就是说，「清空不会和查询交错」并非因为 acquire 会自我阻塞，而是因为所有正规查询路径都会先拿读锁；如果有代码绕过 executor 直接调 `pool.acquire()` 而不持访问锁，写锁操作照样能和它并发。这是约定式的保护，不是强制式的。

### store 自己的锁：`executor_kv_lock_read!` / `write!`

除了池级访问锁，每个 `KvStore` 内部还有一个 `lock: RwLock<()>`。`core/src/executor/macros.rs` 提供两个宏：`executor_kv_lock_read!($store)` 展开成 clone 一个 `Arc` 引用再 `kv_store_reference.lock.read().unwrap()`；`executor_kv_lock_write!` 同理取写锁。 clone 出 `Arc` 再拿守卫，是为了让守卫的生命周期不直接绑在借来的 `&KvStore` 上，避免借用检查器在跨作用域时报错。

这把 store 级锁管的是「同一个 collection 内的写批次与读操作」互斥——比如 `counto` 在 `kv_pool.lock_read_access()` 之后还要 `executor_kv_lock_read!(kv_store)`，因为一次 IID 分配/写入可能同时改多个 bucket 的键，需要 store 内serialize。`countb`、`countc` 走的是更轻的路径：`countb` 只读一个元数据键，不拿 store 级读锁；`countc` 走 `count_collection_buckets` 数文件系统目录，根本不 acquire store。

<figure class="wiki-viz" data-viz="sonic-store-pool-handle-state" data-kind="state-diff" data-title="首次 acquire 与命中缓存时的文件句柄状态：冷启动与热查询的成本差"></figure>

## 数据结构长什么样

### 两个池结构体的字段排布

`KvStorePool` 有五个字段，其中四个是 `Arc` 包裹的锁或映射：`pool: Arc<RwLock<HashMap<KvStoreId, Arc<KvStore>>>>` 是真正的缓存容器；`store_access_lock: Arc<RwLock<()>>` 是进程级访问闸门；`store_acquire_lock: Arc<Mutex<()>>` 串行化首次打开；`store_flush_lock: Arc<Mutex<()>>` 保证同一时刻只有一个 flush 在跑；`kv_store_config: Arc<KvStoreConfig>` 持有打开参数。整个结构体带 `#[derive(Clone)]`，克隆出来的是这些 `Arc` 的共享引用——所以 pool 被多个 executor 持有副本时，它们指向同一份映射与同一组锁。

`FstStorePool` 同构但多一个登记集：`graph_pool` 对应 `pool`，`graph_acquire_lock`、`graph_rebuild_lock`、`graph_access_lock` 对应那三把锁，另外多出 `graph_consolidate: Arc<RwLock<HashSet<FstStoreId>>>`——一个「哪些 FST 图待重建」的登记集合。`push_word` 时会往里插入 id，`consolidate` 扫描的正是这个集合而不是全池。这个差别很重要：FST 图不可变，稀疏变更不适合每次全表扫，所以用 HashSet 记录脏 id。

### id 的两种形状

`KvStoreId` 由 collection 哈希而来（`from_part` / `from_atom`），FST 侧 `FstStoreId::from_parts(collection, bucket)` 同时吃两级。`Display` 实现把它们打印成十六进制的 `<collection_hash>` 与 `<bucket_hash>`，日志里从而能看到是哪个租户的哪张图。`FstStorePathMode` 的三档 `Permanent` / `Temporary` / `Backup` 分别映射到 `.fst` / `.fst.tmp` / `.fst.bck` 三种后缀——同一份 id 在不同模式下落到不同文件，consolidate 用临时文件写新图、`fs::rename` 原子替换，备份用 `.bck` 后缀独立存放。

### store 对象内部

`KvStore` 除 `database: rocksdb::DB` 外，带 `last_used`、`last_flushed`（都是 `RwLock<SystemTime>`）、一把 `lock: RwLock<()>`，以及 `iid_incr_per_bucket: RwLock<HashMap<…>>`。`FstStore` 则带 `graph: fst::Set`、`pending.push` / `pending.pop` 两个 `RwLock<HashSet<Vec<u8>>>` 与 `last_consolidated`。这些字段全是 store 自己的状态，不进池的映射；池只负责「按 id 找到它」和「决定谁此刻能碰它」。

把这几个字段按「谁读、谁写」排一张表，池的两层职责更清楚：

| 字段 | 归属 | 读的人 | 写的人 | 生命周期 |
|---|---|---|---|---|
| `pool` / `graph_pool` | 池 | 每次 acquire | 首次打开插入、janitor 淘汰、`close` 摘除 | 进程级 |
| `store_access_lock` / `graph_access_lock` | 池 | executor 只读路径 | executor 写路径、backup、janitor | 一次操作 |
| `store_acquire_lock` / `graph_acquire_lock` | 池 | acquire 全程 | acquire 全程 | 一次 acquire |
| `last_used` | store | janitor 扫描 | `proceed_acquire_cache` | store 存活期 |
| `lock` | KV store | `executor_kv_lock_read!` | `executor_kv_lock_write!` | 一次批次 |
| `pending.push` / `pending.pop` | FST store | 查询、consolidate | `push_word` / `pop_word` | 直到整图重写 |

读这张表要抓住一个分界：前三行的值是「池的公共状态」，后三行是「某个 store 自己的状态」。池的公共状态由 `Arc` 在所有持有者之间共享，store 自己的状态随 `Arc<KvStore>` / `Arc<FstStore>` 的克隆一起走——即使某个 store 被 janitor 从池里 `remove`，只要还有查询持有它的 `Arc`，这些字段就继续活着，数据库也继续打开。这正是「移除映射 ≠ 关闭数据库」的结构性原因。

还有一个容易忽略的细节：`store_access_lock` 与 `store_acquire_lock` 虽然名字相近，却分属不同层——前者由 executor 显式持有、覆盖整个操作；后者由 acquire 自己持有、只覆盖「查缓存或打开文件」这一段。前者可以让多个读者并发，后者永远互斥。把它们当成同一把锁，就会得出「查询也会被串行化」的错误结论。

## 怎么实现的

### 只读路径怎么保证不与清空交错

正规只读 executor 的第一行几乎都是同一句：`let _fst_read_guard = self.fst_pool.lock_read_access()` 或 `let _kv_read_guard = self.kv_pool.lock_read_access()`。守卫以下划线命名，只为把它绑在函数栈上，让它活到函数末尾。多个查询可以同时持有读守卫——`RwLock` 允许任意多个读者——所以并发查询不会互相阻塞。写侧如 `flushc` 拿两把写守卫、`flushb` 拿 KV 读加 FST 写，`backup_item` 在每个条目上拿对应池的写守卫，`proceed_janitor` 扫描前先拿写守卫。写守卫存在期间，任何新的 `lock_read_access()` 都会阻塞，直到写守卫 drop。

这套机制的可贵之处在于「写锁一旦拿到，就一定没有读者在池里」——因为读守卫的生命周期恰好覆盖查询全程，不存在中途释放的窗口。代价是慢查询会把写操作挡很久，但对 Sonic 这种「读多写少、清空罕见」的负载是划算的。

### 三种 COUNT 路径的分流

`counto`（数某对象有几个词）先拿 KV 读守卫再 acquire，随后 `executor_kv_lock_read!` 拿 store 内读锁，依次 `get_oid_to_iid`、`get_iid_to_terms`，把词条列表长度转成 u32。它走 KV，因为词与 IID 的映射在 RocksDB 里。`countb`（数某桶有几个对象）只读 `get_object_count()` 这一个元数据键，不拿 store 级读锁。`countc`（数 collection 有几个桶）走 `count_collection_buckets`，直接数 FST 文件系统目录，连 store 都不 acquire。三条路径的权限递减，正好映出「越粗粒度越不需要锁」的原则：越靠近磁盘目录的统计，越不依赖池里的活跃实例。

### 备份与恢复为什么必须拿写锁

`kv/backup.rs` 的 `backup_item` 与 `fst/backup.rs` 的 `backup_item` 都在函数开头拿写守卫。KV 侧还有一层讲究：RocksDB 拒绝在同一进程内打开已打开的库（其 `LOCK` 文件被占），所以代码先查池里有没有该 store——有就用 `Arc` 克隆并 `create_new_backup_flush(&store.database, true)`，先 flush 再备份以兜住 memtable 里未落盘（例如关了 WAL）的写；没有才 `open` 一个临时连接用 `create_new_backup`。FST 侧则是把 `fst::Set` 的 stream 逐词写成换行分隔的文本，恢复时再用 `SetBuilder` 逐行插回并 `finish()`。两者都要在写锁保护下做，因为备份期间若允许 acquire，读到的可能是「旧图 + 已改 KV」的不一致组合。

## 一次操作里数据怎么变

拿「同一个 collection 上先后两次只读查询」来看，重点只看四样东西：`store_acquire_lock`、`pool` 映射、`last_used`、磁盘上的 `LOCK` 文件。

1. **第一次 QUERY 进入**：executor 先 `lock_read_access()` 拿读守卫。此时访问锁上是「一个读者」。
2. **acquire 冷路径**：`KvStoreId::from_part` 算出 id，拿 `store_acquire_lock`，读 `pool` 映射——空。`can_open_db` 为真（目录已存在），`DB::open` 成功，`build` 造出 `KvStore`，`last_used` 设为当前时刻。写守卫插入映射，返回 `Arc`。磁盘上这一刻出现 `LOCK` 文件。
3. **第一次查询结束**：读守卫随函数返回被 drop。访问锁归零。`store_acquire_lock` 早在 acquire 返回时就释放了。池里留下那个 store，`last_used` 停在刚才。
4. **第二次 QUERY 进入**：又拿读守卫。acquire 命中缓存——`store_acquire_lock` 仍会短暂锁一下，读 `pool` 命中，`proceed_acquire_cache` 把 `last_used` 刷成新时刻，`Arc::clone` 返回。**没有 `DB::open` 调用，磁盘 `LOCK` 文件还是同一个进程的那一个**。
5. **janitor 扫描**：拿访问锁写守卫（此刻若还有读者未退出，写锁会等待），遍历 `pool`。第一次查询的 store 若已超过 `inactive_after`，它的 `last_used` 被第二次查询刷新过，所以不会淘汰；而另一个很久没查的 collection 的 `last_used` 过期，被 `remove` 出映射。注意 `remove` 只删映射里的 `Arc`，若此时还有别的线程持有该 `Arc` 克隆，RocksDB 数据库要等最后一个 `Arc` 被 drop 才真正关闭——这是引用计数带来的延迟关闭。

关键的不变式是：**同一个 `KvStoreId` 在池里至多一个 `Arc` 实例**。它是靠 acquire 锁串行化「检查—打开—插入」保证的，而不是靠 RocksDB 的 `LOCK` 来兜底。缓存命中刷 `last_used` 的动作则把「热度」变成了一条可被 janitor 读取的数据，让淘汰策略不需要额外的引用计数表。

FST 侧的同一段旅程有个额外变量。`FstStorePool::acquire` 在缓存命中时并不立即返回：它先 `drop(graph_pool_read)`——源码注释特意强调「必须先释放读引用，否则在本块里再拿写模式的 `RwLock` 会死锁」——然后才可能进入重建或 consolidate 路径。FST 图是不可变的，增量词只活在 `pending.push` / `pending.pop` 两个集合里，读者在 acquire 时拿到的是 `Arc<FstStore>`，它指向的 `graph: fst::Set` 要等 `consolidate_item` 用 `SetBuilder` 重建完成后整体替换。因此「第二次查询命中缓存」在 FST 侧不仅意味着省下一次文件打开，还意味着复用同一批 pending 集合——如果第一次查询刚 `push_word` 了一个新词而 consolidate 还没跑，第二次查询的 FST 图里仍然没有那个词，但它会出现在 pending 里并在下一次整图重写时生效。

把 KV 与 FST 两条路径并排看，冷热差异的本质是一样的：冷路径要算 id、争 acquire 锁、真正打开文件、构造 store 状态并插入映射；热路径只算 id、短暂争 acquire 锁、读一次映射、刷一下 `last_used`、clone 一个 `Arc`。前者是毫秒级甚至更慢的磁盘与构造开销，后者是微秒级的内存操作。池存在的全部意义，就是把绝大多数查询压到后一条路径上。

## 关键取舍

**串行化首次打开 vs 并发度。** `store_acquire_lock` 是一把全局 `Mutex`，所有 collection 的首次打开都要排队。拿掉它、改成每个 id 一把细粒度锁能让冷启动并行，但会引入「同一 id 双重打开」和「覆盖孤儿 Arc」两类竞态。Sonic 选择宁可让冷启动慢一点，也不在存储层引入难以复现的打开竞态——毕竟冷启动是一次性的，热查询依然并发。

**访问锁放在 executor 而不是 acquire 里。** 好处是 acquire 保持纯粹（只管缓存与打开），可以被只读路径和写路径共用；坏处是保护变成约定式——必须每个 executor 都记得先拿读锁。源码里 `list`、`search`、`suggest`、`push`、`pop`、`counto` 都在入口写了那段 `lock_read_access()` 并附上「prevents the graph from being erased」的注释，说明作者清楚这是纪律而非强制。

**`RwLock<()>` 而不是更复杂的生命周期管理。** 访问锁用完即释放，守卫通过 `_guard` 变量绑到栈上靠 RAII 自动 drop。没有引用计数、没有租约、没有超时。代价是「持锁时间 = 整个操作时长」，一个慢查询会让备份/清空一直等，但换来的是极简的正确性论证：写锁拿到时，一定没有读者在池里。

**时钟回拨归零而不是 panic。** janitor 对 `elapsed()` 的负误差选择记日志并归零，而不是 `unwrap()`。这是虚拟机/容器环境下很现实的选择——一次 NTP 校时不该毒化锁、让整个 store 池永久失效。

## 边界与常见误解

**误解一：以为访问锁在 `acquire` 内部自动加。** 不是。`acquire` 完全不碰 `store_access_lock` / `graph_access_lock`；那两把锁由 executor 在调用 acquire 之前显式拿。绕过 executor 直接调池方法就得不到保护。

**误解二：以为 `get_object_count` 的 `COUNTB` 查询也要拿访问锁。** 不需要。`countb` 直接 `kv_pool.acquire(false, ...)` 读一个元数据键，没有 `lock_read_access()`；`countc` 甚至只数文件目录。只有 `counto` 和已弃用的 `legacy_countb` 拿了读锁——它们是会遍历较多数据的路径。

**误解三：以为 `close` 会从磁盘删数据。** `KvStorePool::close` 只是 `store_pool_write.remove(&store_id)`，把 store 从映射摘掉。真正删目录的是 `proceed_erase_collection` 里的 `fs::remove_dir_all`，或 `restore_item` 里先删后建。关池与删盘是两件事。

**误解四：以为 KV 的池按 collection+bucket 两级开，FST 按 collection 一级开。** 正好反过来。KV 是每 collection 一个 RocksDB 目录（`KvStoreId::from_part(collection)`），bucket 只是键里的 4 字节前缀；FST 是每 collection+bucket 一个 `.fst` 文件（`FstStoreId::from_parts`）。这也解释了为什么 `proceed_erase_bucket` 在 KV 侧直接 `Err(())`——它没法只靠 bucket 定位一个可关闭的 store。

**误解五：以为 `last_used` 刷新是原子的、无需锁。** 它在 `proceed_acquire_cache` 里通过 `store.ref_last_used().write().unwrap()` 写，是一把 store 内的 `RwLock`。janitor 读它时用 `read()`；两侧通过这把锁保持一致。时钟回拨时 janitor 用 `unwrap_or_else` 兜底，避免毒化。

**误解六：以为 `Arc<Mutex<()>>` 与 `Arc<RwLock<()>>` 可以互换。** 不能。`store_acquire_lock` 用 `Mutex` 是因为「打开新 store」天然是独占动作，没有共享读的需求；`store_access_lock` 用 `RwLock` 正是因为要允许多个只读查询并发。两者语义不同，锁类型也不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `core/src/store/kv/pool.rs` | `KvStorePool` | KV 池：映射 + 访问锁 + acquire 锁 + flush 锁 |
| `core/src/store/kv/pool.rs` | `acquire` | 算 id → 上 acquire 锁 → 查缓存 → 打开并插入 |
| `core/src/store/kv/pool.rs` | `lock_read_access` / `lock_write_access` | 暴露 `store_access_lock` 的读写守卫 |
| `core/src/store/kv/pool.rs` | `close` | 从映射移除 store，不删磁盘 |
| `core/src/store/kv/pool.rs` | `KvStoreId` / `from_atom` | collection 到池 id 的哈希映射 |
| `core/src/store/fst/pool.rs` | `FstStorePool` | FST 池：`graph_pool` + `graph_access_lock` + consolidate 集合 |
| `core/src/store/fst/pool.rs` | `FstStoreId` / `from_parts` / `store_path` | collection+bucket 到 `.fst` 文件路径 |
| `core/src/store/fst/pool.rs` | `consolidate` | 持访问锁写守卫重建整图 |
| `core/src/store/generic.rs` | `StoreGenericPool` / `StoreGenericPoolExt` | 两个池共用的 trait 与缓存/打开/淘汰/擦除逻辑 |
| `core/src/store/generic.rs` | `proceed_acquire_cache` / `proceed_acquire_open` / `proceed_janitor` / `dispatch_erase` | 命中、打开、淘汰、擦除四个共用动作 |
| `core/src/executor/macros.rs` | `executor_kv_lock_read` / `executor_kv_lock_write` | store 内部 `RwLock` 的读/写守卫宏 |
| `core/src/executor/count.rs` | `counto` / `countb` / `countc` | 三种计数路径的锁使用差异 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/store/` 下两个池的实现，本页所有符号出处。
- [Sonic 内部实现说明 INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)：store 按 collection/bucket 分层打开的设计动机。
- [Rust `std::sync::RwLock` 文档](https://doc.rust-lang.org/std/sync/struct.RwLock.html)：读写锁语义、`RwLockWriteGuard::downgrade` 与锁毒化行为。
- [RocksDB 文档：Lock file 与 DB::open](https://github.com/facebook/rocksdb/wiki/Locks)：同一进程重复打开同一目录为何失败。

## 与主核 / AI 的关系

主核 `engine/db/` 把「资源池 + 访问闸门」这两件事做成了显式的组件：页池按连续块发放、latch 成对 lock/unlock、xid 显式传参。对照这一页，五条启示：

1. **缓存容器锁与语义闸门必须分开。** Sonic 的 `pool` 映射锁短、`store_access_lock` 长，两者职责清晰；把语义也压进容器锁会让一条慢查询钉住整个池。给 agent 设计缓存时，这两层要显式区分。
2. **「检查—打开—插入」必须原子。** `store_acquire_lock` 串行化首次打开，避免了重复打开与覆盖孤儿。凡是「懒加载 + 缓存」的结构，这条不变量都要写进代码而不是留给调用方。
3. **约定式保护要配注释纪律。** 访问锁靠 executor 主动拿而非 acquire 强制，源码在每个入口都写了 why 注释。若要让机器生成的代码也遵守，应把拿锁封装进不可绕过的入口，而不是靠注释。
4. **时钟与外部环境不可信。** janitor 对 `elapsed()` 负值归零而非 panic，是「不要让环境问题毒化共享状态」的好例子。
5. **热度的持久化。** `last_used` 把「这个 store 有没有被用」写成可读取的数据，淘汰策略因此无需额外引用计数表。让状态可观测，策略才能简单。
