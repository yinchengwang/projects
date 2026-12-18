---
project: sonic
feature: fst-immutable-graph-pending
title: FST 不可变图与 pending 增量：写进集合攒批、合并写临时文件再原子替换
page_type: feature
schema_version: 2
refs:
  - path: core/src/store/fst/mod.rs
    symbols: [FstStore, FstStorePending, FstStorePathMode, push_word, pop_word, should_consolidate, WORD_LIMIT_LENGTH]
  - path: core/src/store/fst/pool.rs
    symbols: [FstStorePool, consolidate, consolidate_item, acquire, build, open, store_path]
  - path: core/src/config.rs
    symbols: [FstStoreConfig, FstStorePoolConfig, FstStoreGraphConfig, consolidate_after, max_words]
---

# FST 不可变图与 pending 增量：写进集合攒批、合并写临时文件再原子替换

## 先讲个场景

想象一个自动补全词表：用户每推一条新词，系统都要能按前缀查、按编辑距离纠错、按字典序遍历。最直接的做法是每次有新词就改一遍磁盘上的词表文件，但 FST（有限状态转换器）是压缩后的**不可变**结构——它把所有词按字典序编码成一张状态图，想加一个词就得重排它后面的所有状态，没法像哈希表那样原地插一项。

Sonic 的做法像记账本：磁盘上放一张已发布的 FST 图，平时只读；新来的词不直接改图，而是记进内存里的 `pending.push` 集合，要删的词记进 `pending.pop` 集合。等积累到一定时间，后台整理任务把「旧图 + push − pop」一次性合并成一张新图，先写到临时文件，写完再改名覆盖旧图。这样写操作永远只碰内存集合，磁盘图始终是一份完整、可直接 mmap 的快照；哪怕整理到一半崩溃，旧图也还在原处。

这一页要讲清三件事：为什么新词写进集合后不会立刻被查询看到、整理任务按什么节奏触发、以及为什么必须用临时文件加改名而不是直接覆盖。

<figure class="wiki-viz" data-viz="sonic-fst-pending-steps" data-kind="step-machine" data-title="push_word 把词放进 pending.push 集合"></figure>

## 一句话职责

`FstStore` 持有一张只读的 `fst::Set` 图与内存里的 `pending.push` / `pending.pop` 两个 `HashSet<Vec<u8>>`；`push_word` / `pop_word` 只改集合并在需要时把桶登记进 `graph_consolidate`，`FstStorePool::consolidate` 按 `consolidate_after` 间隔把登记过的桶逐个重建成 `.fst.tmp` 再 `rename` 成 `.fst`，随后关闭内存句柄让下次访问重新打开新图。它不负责把词映射到文档 ID，也不在查询时合并 pending。

## 机制是什么

### 它解决什么

**第一，解决不可变图的增量更新。** FST 的构建要求输入按字典序、且只能从头构建。`push_word` 不碰 `graph`，只把词字节放进 `pending.push`；`pop_word` 只放进 `pending.pop`。写路径因此是 O(1) 的集合插入，不触发任何文件 IO 或状态图重排。

**第二，解决同一词的反复增删。** `push_word` 先把词从 `pending.pop` 里移除（抵消之前未合并的删除），再判断是否已在 `graph` 里；`pop_word` 对称地先把词从 `pending.push` 移除。两个集合互斥地记录「相对当前磁盘图的净变化」，所以先 push 再 pop 同一个词不会留下任何待合并项，合并时不会做无用功。

**第三，解决合并频率与写放大。** 每次 `push_word` / `pop_word` 成功都调 `should_consolidate`，但它只是把桶 id 放进 `graph_consolidate` 并把 `last_consolidated` 重置为当前时间——相当于一次**去抖**：只要还有新写入，合并时间就往后推；真正合并要等 `consolidate` 被调用且距上次重置超过 `consolidate_after` 秒。写放大因此被压到固定频率，而不是每个词重建一次图。

### 它不解决什么

**其一，不在读路径合并 pending。** `lookup_begins`、`lookup_typos`、`list_words`、`count_words` 全部只读 `self.graph`，没有任何代码去查 `pending.push` 或扣除 `pending.pop`。所以 `push_word` 返回 true 不代表这个词立刻能被 FST 查询到，必须等一次 consolidate 把临时图改名成正式图、且旧句柄被关闭后重新 `open` 才能看到。这是理解本页最关键的一条。

**其二，不保证合并一定成功。** `consolidate_item` 里打开旧图、创建临时文件、构建、改名任一环节出错都只打日志；`finish` 失败时不清空 pending、也不返回需要关闭。图仍停在旧版本，下一轮再试。

**其三，不做全量重建。** 它只遍历旧图流与排序后的 push 列表做归并，不会去扫描其它来源；pop 集合里的词在归并时直接跳过。

**其四，不限制单个桶无限增长。** `check_over_limits` 在 push 与合并时都检查 `max_words` 与图大小上限，超限就拒绝或提前 break，避免 FST 膨胀到不可用；被拒绝的词不会进 pending。

### 上下游是谁

上游是写入路径：`push` 把词哈希写进 KV 倒排后，会调 FST 层的 `push_word` 让补全/纠错图认识这个词；`pop` 删除文档时对称调 `pop_word`。下游是查询路径：`lookup_begins` 用受限正则前缀匹配，`lookup_typos` 用 Levenshtein 自动机，`list_words` 直接流式枚举，三者都建立在 `graph` 上。`FstStorePool` 负责按 `(collection_hash, bucket_hash)` 管理多个 `FstStore` 的获取、缓存、清理与合并调度；tasker 周期调 `pool.consolidate(false, ...)`。

## 数据结构长什么样

### FstStore 的字段布局

| 字段 | 类型 | 作用 |
|---|---|---|
| `graph` | `fst::Set` | 磁盘 `.fst` 文件 mmap 出来的只读状态图，所有查询只读它 |
| `target` | `FstStoreId` | `{collection_hash, bucket_hash}`，决定 `.fst` 路径与合并登记键 |
| `pending` | `FstStorePending` | `push` / `pop` 两个 `Arc<RwLock<HashSet<Vec<u8>>>>` |
| `last_used` | `Arc<RwLock<SystemTime>>` | 供 pool 的 janitor 判断是否闲置可关闭 |
| `last_consolidated` | `Arc<RwLock<SystemTime>>` | 去抖计时器：每次写成功重置为 now |
| `graph_consolidate` | `Arc<RwLock<HashSet<FstStoreId>>>` | pool 级待合并登记表，多个 store 共享 |
| `action_config` | `FstStoreActionConfig` | 是否启用 prefix / fuzzy 查询 |

`FstStorePending` 的两个集合键都是 `Vec<u8>`（词的 UTF-8 字节），不是 `String`：FST 层按字节比较与插入，直接存字节省掉合并时的转换。`graph_consolidate` 与 `last_consolidated` 都是 `Arc<RwLock<...>>`，因为 `FstStore` 被包在 `Arc` 里跨线程共享，多个线程可能同时 push 同一个桶。

### 路径与三种后缀

`FstStorePathMode` 有三个变体：`Permanent` → `.fst`、`Temporary` → `.fst.tmp`、`Backup` → `.fst.bck`。`store_path(id, mode)` 拼成 `<fst.path>/<collection_hash:x>/<bucket_hash:x><ext>`：每个集合一个目录，目录下每个桶一个文件，哈希用十六进制小写。合并时读 `Permanent`、写 `Temporary`、最后 `fs::rename(tmp, final)` 覆盖 `Permanent`。备份路径 `.fst.bck` 供备份/恢复路径使用，不在合并热路径里。

### 两个上限与一个去抖阈值

`WORD_LIMIT_LENGTH = 40`：超过 40 字节的词直接拒绝（`word_over_limit` 返回 true），因为 FST 对超长词表现差。`FstStoreGraphConfig` 里的 `max_words` 限制单个 pending.push 集合与合并后图的总词数，`consolidate_after`（默认 180 秒）决定从最后一次写入起至少等多久才真正合并。配置校验要求 `consolidate_after < pool.inactive_after`，否则启动时 panic——合并间隔必须小于闲置关闭时间，不然桶可能在合并前就被 janitor 关掉。

### 为什么用 HashSet 而不是 BTreeSet

`pending.push` 与 `pending.pop` 都是 `HashSet<Vec<u8>>`：写路径只关心「有没有这个字节串」与插入/删除，哈希集合给 O(1) 的成员判断与去重；FST 插入要求有序，所以合并时才把 push 收集成 `Vec<&[u8]>` 排一次序，转 `VecDeque` 与旧图流归并。若写路径直接用有序集合，每次插入都要比较字节串并维持树结构，高频写入时比哈希慢。`Vec<u8>` 作为键而不是 `String`，省掉合并时把字节再转成字符串的开销，也允许 FST 层按原始字节比较。

### 共享所有权：Arc 把三个东西绑在一起

`FstStore` 被 `FstStorePool` 放在 `Arc` 里跨线程共享，所以字段里凡是需要多线程访问的状态都包了 `Arc<RwLock<...>>`：`pending.push` / `pending.pop` 让不同线程可以同时写同一个桶的增删集合；`last_used` 让 janitor 线程能读到时间戳；`last_consolidated` 让合并线程判断是否到期；`graph_consolidate` 是 pool 级共享的登记表，store 只持有 `Arc` 克隆，往里面插 key 时实际改的是 pool 的集合。`target: FstStoreId` 是两个 `u32` 哈希拼成的值类型（`collection_hash` 与 `bucket_hash`），`store_path` 把它格式化成十六进制目录与文件名；同一个 `target` 在整个生命周期里不变，因此路径与登记键都是稳定的。

### 磁盘布局：一集合一目录、一桶一文件

`FstStoreConfig::path` 是根目录，`collection_path(collection_hash)` 拼 `<root>/<collection_hash:x>`，`store_path(id, mode)` 再拼 `<bucket_hash:x><extension>`。三种后缀 `.fst` / `.fst.tmp` / `.fst.bck` 共用同一目录：合并时 `rename` 只在同目录内改名，保证是原子替换而不是跨文件系统拷贝。备份路径 `.fst.bck` 不参与日常合并，留给备份/恢复流程使用；临时文件以 `.fst.tmp` 结尾，进程崩溃后残留会在下一次 `consolidate_item` 开头被 `fs::remove_file` 清掉。

<figure class="wiki-viz" data-viz="sonic-fst-struct-layout" data-kind="struct-layout" data-title="FstStore 的 graph、pending、last_consolidated 字段"></figure>

## 怎么实现的

### 第一步：push_word 先做三道门

`push_word(word, config)` 首先 `Self::word_over_limit(word)`：`word.len() > 40` 直接返回 false。接着若 `pending.pop` 含这个词就把它移除——抵消一次尚未合并的 pop。然后取 `graph.as_fst()` 检查 `self.graph.contains(&word)`：已在磁盘图里的词不用再 push，返回 false。再调 `check_over_limits(graph_fst.size(), graph_fst.len(), &config.graph)` 判断当前图是否已到大小或词数上限，超限返回 false，避免把注定合并不进去的词堆进集合。

### 第二步：push_word 写集合与去抖

过了三道门后，在 `pending.push` 的读锁里检查：已含该词或 `len() >= config.graph.max_words` 则返回 false。通过后拿写锁 `insert(word_bytes.to_vec())`，调 `should_consolidate()`，返回 true。`pop_word` 完全对称：先移除 `pending.push` 里的同词，再要求 `graph.contains(word)` 为真，再检查 `pending.pop` 是否已含，最后插入并 `should_consolidate()`。

### 第三步：should_consolidate 只登记与重置时间

`should_consolidate` 先读 `graph_consolidate` 看 `target` 是否已在待合并集合里，已在就返回（避免重复登记）。否则插入 `target`，并把 `last_consolidated` 写锁里的时间改成 `SystemTime::now()`——注意是「重置为现在」而不是「设为未来」，`consolidate` 判断的是 `elapsed() >= consolidate_after`，所以每次写都会把「可以合并的时刻」往后推 `consolidate_after` 秒。这就是去抖：持续写入的桶会一直被推迟，直到安静足够久。

### 第四步：pool.consolidate 的三段式

`consolidate(force, filter)` 先拿 `graph_rebuild_lock`，保证同一时刻只有一个合并任务在跑。若 `graph_consolidate` 为空直接返回。第一段在 `graph_access_lock` 写锁下遍历登记表：对每个满足 `filter` 且仍在 `graph_pool` 里的 store，读 `last_consolidated.elapsed()`，系统时钟回拨时按 0 处理；`force` 为真或 elapsed 秒数 ≥ `consolidate_after` 才把 key 加进 `keys_consolidate`。第二段再次拿写锁，把要合并的 key 从 `graph_consolidate` 移除。第三段逐个 key 处理。

### 第五步：consolidate_item 打开旧图与临时文件

第三段对每个 key 重新拿 `graph_access_lock` 写锁，从 `graph_pool` 取 store 调 `consolidate_item`。后者先拿 `pending.push` 与 `pending.pop` 的写锁；两者都空则返回 `Ok(false)`（可能之前 push 又 pop 抵消了）。否则 `self.open(store.target)` 打开旧图（文件不存在时用空集），用 `Temporary` 模式拼出 `.fst.tmp` 路径，`create_dir_all` 父目录，`fs::remove_file` 清掉上次崩溃残留的临时文件，再 `File::create` + `BufWriter` + `fst::SetBuilder::new` 准备构建新图。

### 第六步：有序归并旧图与 push

FST 插入必须按字典序。代码把 `pending.push` 的字节收集成 `Vec<&[u8]>` 后 `sort()`，转成 `VecDeque` 作为有序待插入队列。随后流式遍历旧图：若队列头 ≤ 当前旧词，就先把队列里所有 ≤ 旧词的 push 项逐个 `insert`（每插一项都 `check_over_limits`，超限就 `break 'old`）；然后处理旧词——若在 `pending.pop` 里就跳过并记 `count_popped`，否则 `insert` 旧词并记 `count_moved`。旧图流结束后把队列剩余项全部插入（处理空图或 push 词排在旧图末尾之后的情况），同样每项检查上限。

### 第七步：finish 与 rename 原子替换

全部插入完成后 `tmp_fst_builder.finish()` 落盘。成功则拼出 `Permanent` 路径并 `fs::rename(&bucket_tmp_path, &bucket_final_path)`——在同一目录下改名是原子替换，旧 `.fst` 被新文件顶替。随后无论成败都 `pending_push_write.clear()` 与 `pending_pop_write.clear()`，返回 `Ok(should_close)`：成功为 true，失败为 false。

### 第八步：关闭旧句柄让下次访问重新打开

回到 `consolidate` 的循环，若 `do_close` 为真就 `graph_pool.write().remove(key)` 把内存里的 `FstStore` 摘掉。这样正在使用旧 mmap 的读者引用自然结束，下一个 `acquire` 发现池里没有该 key，就调 `build` 重新 `open` 新 `.fst` 建一个 `FstStore`，`pending` 重新为空、时间戳重置为 now。每个 key 处理完 `drop(access_guard)` 并 `std::thread::yield_now()`，避免长循环饿死其它线程。

<figure class="wiki-viz" data-viz="sonic-fst-consolidate-diff" data-kind="state-diff" data-title="consolidate 前后 .fst 与 .fst.tmp 文件"></figure>

## 一次操作里数据怎么变

设桶 B 当前磁盘 `.fst` 里有 `{apple, banana, cherry}`，`pending.push = {}`、`pending.pop = {}`。依次执行：`push_word("date")`、`push_word("apple")`、`push_word("date")`、`pop_word("banana")`。

| 步 | 调用 | graph 是否含 | pending.push | pending.pop | 返回 | last_consolidated |
|---|---|---|---|---|---|---|
| 1 | `push_word("date")` | 否 | `{date}` | `{}` | true | 重置为 now |
| 2 | `push_word("apple")` | 是 | `{date}` | `{}` | false | 不变 |
| 3 | `push_word("date")` | 否 | 已含 date，直接 false | `{}` | false | 不变 |
| 4 | `pop_word("banana")` | 是 | `{date}` | `{banana}` | true | 重置为 now |

此时 `.fst` 仍是 `{apple, banana, cherry}`，查询 `lookup_begins("d")` 查不到 `date`——因为读路径只看 `graph`。等 `consolidate_after` 秒后 `consolidate` 被调用：`consolidate_item` 打开旧图，排序 push 得 `[date]`，归并时 `apple` 保留、`banana` 因在 pop 里被跳过、`cherry` 保留、`date` 在 `cherry` 之后插入，写入 `.fst.tmp`；`finish` 后 `rename` 成 `.fst`，pending 两集合清空，store 从池里移除。下一次 `acquire` 重新打开新图，`lookup_begins("d")` 才返回 `date`，`list_words` 变成 `{apple, cherry, date}`。

如果第 4 步改成 `pop_word("date")`（删掉刚 push 还没合并的词）：`pop_word` 先检查 `pending.push` 含 `date`，把它移除；再检查 `graph.contains("date")` 为假，直接返回 false——因为这个词在磁盘图里本来就不存在，不需要登记 pop。这样待合并集合又回到空，consolidate 时 `consolidate_item` 发现两个集合都空直接返回，不做任何重建。

反过来如果先 `pop_word("banana")` 再 `push_word("banana")`：push 时先把 `banana` 从 `pending.pop` 移除，再检查 `graph.contains("banana")` 为真，返回 false——磁盘图里已有它，抵消删除后净变化为零，同样不需要合并。

把合并时的归并顺序走一遍：旧图流按字典序给出 `apple → banana → cherry`，排序后的 push 队列是 `[date]`。遇到 `apple` 时队头 `date > apple`，不插 push，`apple` 不在 pop 里所以原样插入新图；遇到 `banana` 时队头 `date > banana`，`banana` 在 pop 里所以跳过、`count_popped` 加一；遇到 `cherry` 时队头 `date > cherry`，`cherry` 保留；旧图流结束，队列还剩 `date`，补插进新图。最终新图为 `apple, cherry, date`，每个词只写一次，旧图与 push 队列各扫描一遍——这就是归并而不是「先复制旧图再逐个插新词」的价值：FST 不允许乱序插入，归并能保证严格递增。

如果进程在写完 `.fst.tmp`、尚未 `rename` 时崩溃：磁盘上 `.fst` 仍是 `apple, banana, cherry`，`.fst.tmp` 是残片。进程重启后 `acquire` 走 `open` 读 `.fst` 得到旧图，`pending` 是空的（内存状态随进程丢失），下一次有写入并触发 `consolidate` 时 `consolidate_item` 开头先 `fs::remove_file` 清掉残片再重建。代价是崩溃前未合并的 pending 变更（`date` 与 `banana` 的删除）会丢失——它们本来也只在内存里，需要持久化的部分由 KV 侧负责，FST 只是可重建的加速结构，丢了可以按 KV 里的词表重新灌回来。

<figure class="wiki-viz" data-viz="sonic-fst-consolidate-gantt" data-kind="timeline-gantt" data-title="多个 bucket 的 consolidate 在 tasker tick 上的交错"></figure>

## 关键取舍

### 取舍一：不可变图 + 内存 pending，换写延迟与查询延迟

写操作只改内存集合、O(1) 返回，代价是新词在合并前对 FST 查询不可见（只有 KV 侧倒排可见），存在一段可见性延迟。换成每次写入直接重建并替换 FST，写入延迟变成 O(词表大小)，高频写入完全扛不住；换成可写 B-tree 索引，虽然实时可见，但失去 FST 的前缀/编辑距离自动机与压缩优势。

### 取舍二：时间去抖而非按条数触发，换合并时机可预测

`should_consolidate` 每次把 `last_consolidated` 重置为 now，持续写入的桶会被一直推迟合并；好处是合并频率有上限（最多每 `consolidate_after` 秒一次），写放大可控，代价是繁忙桶的新词可能很久不可见。若改成每满 N 条就合并，可见性更及时，但热点桶会反复重写整张大图。

### 取舍三：临时文件 + rename，换崩溃安全

合并先写 `.fst.tmp`、`finish` 成功后 `fs::rename` 覆盖 `.fst`；中途崩溃时 `.fst` 仍是完整旧图，下次合并开头 `fs::remove_file(tmp)` 清掉残留。代价是需要额外一份临时文件空间与一次 rename。直接写 `.fst` 省空间，但中途崩溃会留下半张图，mmap 打开直接失败。

### 取舍四：合并后关闭池内句柄，换 mmap 安全

`consolidate_item` 成功后 `graph_pool.remove(key)`，旧 mmap 由持有 `Arc<FstStore>` 的读者自然释放，下次 `acquire` 重新打开新文件。好处是不用处理「已 mmap 的旧文件被 rename 顶替」带来的平台差异与失效页；代价是下一次访问多一次打开成本，且当前正在查询的线程会继续用旧图直到请求结束——在合并瞬间读到的仍是旧快照，但旧快照本身是完整一致的。

## 边界与常见误解

**误解一：以为 `push_word` 成功后马上能查到这个词。** 不能。`lookup_begins` / `lookup_typos` / `list_words` 只读 `self.graph`，`pending.push` 不参与查询；要等 `consolidate` 把临时图改名并关闭旧句柄后重新打开才可见。

**误解二：以为 `pending.pop` 会从 `graph` 里立刻隐藏词。** 不会。`pop_word` 只是把词记进 `pending.pop`，读路径不检查它；在合并完成前被删的词仍然能被查到，合并时才会在归并循环里被跳过。

**误解三：以为 `should_consolidate` 会立刻触发合并。** 它只把桶 id 放进 `graph_consolidate` 并重置 `last_consolidated`；真正合并要等 tasker 调 `pool.consolidate` 且距最后一次重置超过 `consolidate_after` 秒（或 `force=true`）。

**误解四：以为合并是原地修改 `.fst`。** 不是。它读旧 `.fst` 流、写 `.fst.tmp`、`finish` 后 `fs::rename` 覆盖；旧文件被新文件顶替，旧 mmap 由关闭池内句柄后的引用释放。

**误解五：以为 push 的词一定会进图。** `word_over_limit`（>40 字节）、`check_over_limits`（图大小/词数超限）、`pending.push.len() >= max_words` 任一成立都会返回 false；合并时插入前也会再次检查上限，超限就提前 `break`，剩下的词留在 pending 里等下次（或被拒绝）。

**误解六：以为先 push 再 pop 会留下两条待合并记录。** 不会。`push_word` 会先从 `pending.pop` 移除同词，`pop_word` 会先从 `pending.push` 移除同词；净变化为零时两个集合为空，`consolidate_item` 直接返回不做重建。

**误解七：以为 `consolidate_after` 可以大于 `inactive_after`。** 配置校验会 panic：合并间隔必须严格小于闲置关闭时间，否则桶可能在合并前就被 janitor 关闭。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `core/src/store/fst/mod.rs` | `FstStore` / `FstStorePending` | 只读图、pending 集合与时间戳字段 |
| `core/src/store/fst/mod.rs` | `push_word` / `pop_word` | 写集合、抵消反向变化、上限检查与去抖 |
| `core/src/store/fst/mod.rs` | `should_consolidate` | 登记待合并桶并重置计时器 |
| `core/src/store/fst/mod.rs` | `FstStorePathMode` / `WORD_LIMIT_LENGTH` | 三种路径后缀与词长上限 |
| `core/src/store/fst/pool.rs` | `consolidate` | 三段式调度：筛选、清登记、逐个合并 |
| `core/src/store/fst/pool.rs` | `consolidate_item` | 有序归并旧图与 push、跳过 pop、临时文件改名 |
| `core/src/store/fst/pool.rs` | `acquire` / `build` / `open` | 缓存命中复用或重新打开新图 |
| `core/src/config.rs` | `FstStoreGraphConfig` / `consolidate_after` / `max_words` | 合并间隔与词数上限 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/store/fst/` 下的 `FstStore` 与 `FstStorePool` 实现。
- [fst crate 文档](https://docs.rs/fst/latest/fst/)：`fst::Set`、`SetBuilder` 与自动机查询接口。
- [Sonic 内部原理说明](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)：FST 与 KV 存储的分工。
- [Rust `fs::rename` 文档](https://doc.rust-lang.org/std/fs/fn.rename.html)：同目录原子替换的语义。

## 与主核 / AI 的关系

主核（`engine/db/`）的页级存储同样面对「不可变结构如何增量更新」的问题：WAL 追加是直接写新页，而索引结构往往需要重建。Sonic 的 FST 给出一种通用模式：**把可变部分放进内存 pending 集合，把已发布结构做成只读快照，用周期合并 + 临时文件原子替换发布新版本**。代价是读路径看不到尚未合并的增量——这不是 bug，而是把「写延迟」与「读可见性」解耦的显式取舍。

对 AI 工程有三条启示。其一，**任何只读索引都要回答「新数据何时可见」**：FST 的答案是「下次 consolidate 之后」，调用方若需要实时可见，应把 pending 与图一起查或在应用层合并两份结果，而不是假设写入即生效。其二，**去抖阈值要小于闲置回收阈值**：配置校验 `consolidate_after < inactive_after` 是一条值得抄的纪律，避免资源在发布前被回收。其三，**原子替换靠同目录 rename**：先写临时文件、`finish` 成功再改名，崩溃只会留下临时文件而不会破坏已发布版本；这对任何需要落盘的模型缓存、索引快照都适用。
