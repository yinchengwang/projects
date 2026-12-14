---
project: tantivy
feature: directory-lock-meta-commit
title: 目录锁与 meta.json 原子提交：多进程写不坏、崩溃能回到上次完整提交
page_type: feature
schema_version: 2
refs:
  - path: src/directory/directory.rs
    symbols: [Directory, try_acquire_lock, acquire_lock, retry_policy, atomic_write, sync_directory, atomic_read, DirectoryLock, DirectoryLockGuard]
  - path: src/directory/managed_directory.rs
    symbols: [ManagedDirectory, garbage_collect]
  - path: src/directory/directory_lock.rs
    symbols: [Lock, INDEX_WRITER_LOCK, META_LOCK]
  - path: src/index/index_meta.rs
    symbols: [IndexMeta, SegmentMeta, opstamp, schema, segments, with_schema]
  - path: src/indexer/segment_updater.rs
    symbols: [save_metas, SegmentUpdater, META_FILEPATH]
  - path: src/index/index.rs
    symbols: [Index, writer_with_options, open]
  - path: src/reader/mod.rs
    symbols: [IndexReader, reload]
---

# 目录锁与 meta.json 原子提交：多进程写不坏、崩溃能回到上次完整提交

## 先讲个场景

你写了一个服务，两个进程指向同一个 tantivy 索引目录：一个进程持续灌数据，另一个进程要 reopen 索引做搜索。你没多想，两边都 `Index::open` 然后各自 `writer()`。结果第二个进程直接收到 `TantivyError::LockFailure`，提示「已经有 IndexWriter 在这个 Directory 上，无论在进程内还是进程外」。你换成先关掉第二个 writer 只在第一个进程里写，但搜索侧又遇到另一个更隐蔽的问题：它在 `reload()` 读到 `meta.json` 指向的段文件，刚要打开，写侧的 GC 把那个段删了——你拿到一个「文件不存在」的错，明明这份段在半秒前还是当前提交。

再看崩溃恢复。一次 commit 要写段文件、写删除位图、最后改 `meta.json`。如果进程在改 `meta.json` 之前被 kill，目录里会留下一堆没有被引用的段文件；如果 `meta.json` 写到一半掉电，重启后读到的可能是一份半截 JSON。tantivy 对这两种情况给出的承诺很明确：**要么这次 commit 完全可见，要么完全不可见，绝不会看到写到一半的索引**。撑起这个承诺的是三样东西——两把文件锁、`Directory::atomic_write` 的一次调用替换、以及「先 sync 目录再写 meta」的顺序。

这一页讲清楚这套机制：锁怎么表达「写互斥、读可并发」，两把锁各自保护什么，`meta.json` 里到底存了什么让它能当恢复点，以及崩溃后那些孤立文件为什么是安全垃圾而不是索引的一部分。

## 一句话职责

`Index::writer_with_options` 先拿 `INDEX_WRITER_LOCK`（非阻塞、独占 writer），`ManagedDirectory::garbage_collect` 在删文件前拿 `META_LOCK`（阻塞、读写互斥）；所有提交最终收敛成 `save_metas` 里一次 `directory.atomic_write("meta.json", buf)`——在此之前先 `sync_directory` 确保段文件落盘。锁负责「谁可以同时动目录」，atomic_write 负责「meta 只有旧版或新版两种状态」，两者合起来给出多进程下的提交原子性。

## 机制是什么

### 两把锁，两种用途

`src/directory/directory_lock.rs` 只定义了两个全局锁。`INDEX_WRITER_LOCK` 对应文件 `.tantivy-writer.lock`，`is_blocking = false`——拿不到就立刻返回 `LockError::LockBusy`，被 `writer_with_options` 包成 `TantivyError::LockFailure`。它的语义写在注释里：**同一时刻只允许一个进程写 tantivy 索引**；锁文件残留说明上次进程被 kill，确认没人写后可以手动删。

`META_LOCK` 对应 `.tantivy-meta.lock`，`is_blocking = true`——拿不到就重试。它保护的不是 writer，而是「reader 打开段」与「GC 删除段」之间的竞态。注释直说：理想情况下这里该用 `RWLock` 语义（读可并发、写互斥），但在 Windows 上难做，于是用文件锁模拟——reader 侧 reload 拿锁读清单、writer 侧 GC 拿锁删文件，两边互斥。源码解释得很清楚：若没有这把锁，会出现的坏序列是「进程 B 加载了新的段列表 → writer 改了 meta.json → GC 启动 → GC 删掉了 B 还没打开的、本该有用的文件」。

### 锁在 Directory trait 上，不在 IndexWriter 里

`Directory` trait 用默认方法提供 `acquire_lock`：`try_acquire_lock` 调 `directory.open_write(lock.filepath)`；如果文件已存在，`open_write` 返回 `OpenWriteError::FileAlreadyExists`，映射成 `TryAcquireLockError::FileExists`。阻塞锁用 `retry_policy(true)`（100 次重试、每次 100ms），非阻塞锁用 `no_retry()`。拿到锁后返回一个 `DirectoryLock`，其内部是 `DirectoryLockGuard`，guard 的 `Drop` 会删除锁文件——所以正常情况下锁随 guard 离开作用域自动释放。

这里有个必须记住的边界：**锁的可靠性依赖文件创建/删除的原子性，而不同 Directory 实现可以自己重写 `acquire_lock`**。`MmapDirectory` 和 `ManagedDirectory` 都重写了这个方法。上层 `IndexWriter`、`ManagedDirectory::garbage_collect` 只调 trait 方法，不关心底层是文件锁、内存锁还是别的机制——这就是「换存储后端不动索引代码」的由来：`Directory` 抽象把 WORM（write-once-read-many）语义固定下来，锁只是它的一个默认能力。

### meta.json 是唯一的提交点

`IndexMeta` 结构体序列化到磁盘上的 `meta.json`，字段包括：`index_settings`、`persisted_custom_extensions`、`segments`（`Vec<SegmentMeta>`）、`schema`、`opstamp`、`payload`。`SegmentMeta` 里带着段 UUID、`max_doc`、`num_deleted_docs` 与删除 opstamp。所以 reopen 时判断「索引版本」靠的是 `opstamp` + 段清单：opstamp 是最后一次 commit 的序号，段清单列出当前可搜索的全部段。

`meta.json` 本身没有格式版本号（这一点和词典、docstore 等各自带版本字节的文件不同）——兼容靠 serde 的 `#[serde(default)]`：新增字段（如 `persisted_custom_extensions`）缺省反序列化为空。写入时 serde_json 序列化成 pretty JSON 再补一个换行。整个文件作为一个字节数组交给 `atomic_write`，因此读者永远只会读到旧版或新版。

<figure class="wiki-viz" data-viz="tantivy-dir-lock-meta-layers" data-kind="arch-layers" data-title="Index 到 Directory trait 到两把文件锁的分层：锁由底层实现"></figure>

### 原子提交到底原子在哪

`save_metas` 只有几行，但顺序是关键：先 `serde_json::to_vec_pretty(metas)`，挂一个 `fail_point!("save_metas")` 测试钩子，然后 `directory.sync_directory()?`，最后 `directory.atomic_write(&META_FILEPATH, &buffer[..])?`。注释明确写：「要么失败——meta.json 保持不变并返回错误；要么成功——meta.json 被写入并 flush」。

**先 sync 目录再写 meta** 这一顺序保证了：一旦 meta 指向了新段，那些段文件在磁盘上已经是持久的。反过来若在 sync 前写 meta，掉电后可能出现「meta 指向的段文件还在页缓存里没落盘」的坏状态。`atomic_write` 的契约写得更狠：reads can never *observe* a partially written file——读者观测不到部分写入的文件。在 `MmapDirectory` 里这通常意味着「写临时文件 + rename」。`Directory` trait 把这个语义定为接口的一部分，每个实现负责兑现。

### 崩溃后的目录内容：孤立段是安全垃圾

一次失败的提交会留下什么？段文件、删除位图可能已经写完，但 `meta.json` 因为 `fail_point` 或掉电没更新。此时 `IndexMeta.segments` 仍指向旧段集合，那些新段文件不在清单里。它们对搜索不可见——reader 只读 meta 的段清单。下一次成功启动时，`ManagedDirectory::garbage_collect` 会算「living files」集合（从当前 meta 的段清单推导），不在集合里的托管文件在拿到 `META_LOCK` 后被删除。源码注释把这个竞态场景写得非常具体（见上）。所以「原子」不是指磁盘上没有中间产物，而是指**读者永远只看到 meta 指向的那一份完整状态**。

### 它不解决什么

- **不保证跨多台机器的分布式写互斥。** `INDEX_WRITER_LOCK` 依赖共享文件系统上文件创建/删除的原子性； NFS/S3 这类对象存储不满足这个前提。
- **不自动清理残留的 `.tantivy-writer.lock`。** 进程被 kill 后锁文件可能还在，`writer_with_options` 的文档明说：确认没有别的 writer 后可以手动删。
- **不保护段文件被误删。** GC 的保护只在 `META_LOCK` 覆盖的窗口内；手动 `directory.delete()` 一个被 meta 引用的段文件仍会让索引损坏。
- **不把 meta.json 当配置热更新通道。** schema 变更、tokenizer 注册变更不会自动反映到已打开的索引——schema 在 meta 里只是序列化进去，改了 schema 要重建索引。

### 上下游是谁

- **上游**：`Index::open`/`create` 产出 `Index` 对象；`writer_with_options` 拿写锁；`IndexWriter::commit` 最终调 `SegmentUpdater::save_metas`。
- **下游**：`IndexReader::reload` 通过 `ManagedDirectory` 读 meta、打开段；`garbage_collect` 在 `META_LOCK` 下删孤立文件。
- **邻居**：`Directory::watch` 注册 meta.json 变更回调，只用在不启动轮询的 `OnCommitWithDelay` reload 策略上。

## 数据结构长什么样

### Lock 与 DirectoryLock

```rust
pub struct Lock {
    pub filepath: PathBuf,
    pub is_blocking: bool,
}
```

两个静态实例：`INDEX_WRITER_LOCK` = `.tantivy-writer.lock` / 非阻塞；`META_LOCK` = `.tantivy-meta.lock` / 阻塞。`DirectoryLock` 是拿到锁后的句柄，不持有锁本身的数据，只包着一个 `DirectoryLockGuard`。guard 的两个字段是 `directory: Box<dyn Directory>` 与 `path: PathBuf`——前者是目录的克隆句柄，用于释放时调 `delete`；后者是锁文件的路径。guard 的 Drop 会删除锁文件，删除失败只打日志不 panic。这意味着锁的生命周期完全由句柄的 RAII 决定：调用方把 `DirectoryLock` 移进 `IndexWriter`，writer 活着锁就在；writer 被 drop（正常路径）锁文件随之消失。进程被 kill 或 panic 时 guard 可能来不及 drop，锁文件残留，这与「可手动删陈旧锁」的文档建议一致。

### 两把锁的对照

| 锁 | 文件 | is_blocking | 拿不到时 | 保护的对象 |
|---|---|---|---|---|
| `INDEX_WRITER_LOCK` | `.tantivy-writer.lock` | false | 立刻 `LockBusy` → `LockFailure` | 同一目录只能有一个 writer |
| `META_LOCK` | `.tantivy-meta.lock` | true | 重试最多 100 次 ×100ms | GC 删文件与 reader 打开段的竞态 |

两把锁的文件名都以点开头，放在索引目录根部；它们不是段文件，也不进 `meta.json` 的段清单。DirectoryLockGuard 删除的是这两个文件，而不是受保护的段文件。

### IndexMeta 的字段布局

| 字段 | 类型 | 作用 | 谁写它 |
|---|---|---|---|
| `index_settings` | `IndexSettings` | docstore 压缩、块大小、排序字段 | 建索引时定 |
| `persisted_custom_extensions` | `Vec<String>` | 自定义插件名清单，GC 与 writer/merger 据此 fail-closed | 建索引时定 |
| `segments` | `Vec<SegmentMeta>` | 当前可搜索的段清单 | commit / merge / delete |
| `schema` | `Schema` | 字段定义序列化进 meta | 建索引时定 |
| `opstamp` | `Opstamp`（u64） | 最后一次 commit 的序号 | `Stamper` |
| `payload` | `Option<String>` | 调用方附加的短标识，tantivy 自己不用 | commit 调用方 |

`SegmentMeta` 里 `relative_path(schema)` 按组件拼文件名；删除文件用 `.{delete_opstamp}.del`，所以多个删除版本可以按 opstamp 共存而不覆盖。`with_delete_meta(num_deleted_docs, opstamp)` 构造带删除信息的段元数据，写入 meta 后查询侧据此知道哪些 DocId 已删。

### save_metas 的字节级流程

`serde_json::to_vec_pretty(metas)` → 追加 `\n` → `fail_point!` → `sync_directory()` → `atomic_write(META_FILEPATH, buffer)`。这段流程被一个 fail point 精确切开：测试时可以在 sync 之后、atomic_write 之前注入失败，验证「失败后 meta 未被改动」；也可以在 atomic_write 里注入失败，验证错误处理路径。

### 一把锁的生命周期

`writer_with_options` 拿 `INDEX_WRITER_LOCK` → `DirectoryLock` 被移进 `IndexWriter` 持有 → writer drop 时 guard drop → 锁文件删除。`ManagedDirectory::garbage_collect` 拿 `META_LOCK` → 算 living files → 删除不在集合里的托管文件 → guard drop 释放。两把锁互不嵌套：writer 持有写锁期间可以触发 GC，但 GC 只拿 meta 锁，不会去拿 writer 锁。

### Directory 实现的替换点

`Directory` trait 虽然给 `acquire_lock`、`atomic_write`、`sync_directory` 都提供了默认方法，但 `MmapDirectory` 与 `ManagedDirectory` 按自己的需要重写了其中一部分。上层代码只面向 trait 编程：`Index` 构造 writer 时不知道底层是 mmap 还是内存，`save_metas` 也不知道 `atomic_write` 到底用 rename 还是别的手段。这正是「换存储后端不动索引代码」的具体体现——锁与原子提交的语义由 trait 固定，实现细节由后端 choices 决定。

### meta.json 之外的文件不参与提交

除了 meta.json，索引目录里还有词典、倒排、位置、fast field、store、fieldnorm、删除位图等文件。它们各自用 `open_write` 写成不可变文件，写完 terminate；它们不「提交」，只被 meta 的段清单引用。`meta.json` 是唯一会被反复替换的可变文件，也是唯一需要原子性的文件——其他文件的新版本都用新 UUID 命名，不会覆盖旧文件，所以天然没有半写可见性问题。

<figure class="wiki-viz" data-viz="tantivy-dir-lock-meta-sequence" data-kind="sequence-diagram" data-title="抢写锁、写段、sync 目录、替换 meta.json、放锁的时序"></figure>

## 怎么实现的

### 第一步：拿写锁，失败即拒绝

`Index::writer_with_options` 先 `self.directory.acquire_lock(&INDEX_WRITER_LOCK)`，失败时包成 `TantivyError::LockFailure(err, Some("Failed to acquire index lock..."))`。注意这里没有等待、没有排队——非阻塞锁拿不到就是拿不到。这条设计让「误开第二个 writer」立刻暴露，而不是两个 writer 各自攒段、最后在 commit 时互相覆盖。`INDEX_WRITER_LOCK` 的 guard 被整个移入 `IndexWriter::new`，只要 writer 活着，锁就在。

### 第二步：Directory trait 的锁默认是「创建锁文件」

`Directory::acquire_lock` 的默认实现进入循环：`try_acquire_lock` 打开锁文件（`open_write` 遇到已存在文件就报 `FileAlreadyExists`）；成功后 `write.terminate()` 把空文件落盘，返回 `DirectoryLock::from(Box::new(DirectoryLockGuard { directory, path }))`。失败时按 `retry_policy` 决定重试还是返回 `LockError::LockBusy`。阻塞锁重试 100 次 ×100ms（约 10 秒上限），非阻塞锁一次都不重试。

`DirectoryLockGuard` 的 Drop 实现调用 `directory.delete(&path)`，删除失败只打 error 日志——这意味着进程被 kill 或 panic 时锁文件可能残留，这正是源码注释提醒「可手动删陈旧锁」的原因。

### 第三步：段文件先写完，最后才碰 meta

`IndexWriter::commit` 经过 `prepare_commit` 关队列、join worker、让每个段 writer finalize 落盘，然后由 `SegmentUpdater` 执行提交。段文件（倒排、词典、fast field、store、删除位图）各自用 `open_write` + `terminate` 写成一个个不可变文件；这一步完成后调 `save_metas`。顺序不能反：**段文件是 meta 引用的目标，必须先持久化**；`sync_directory()` 正是为这一步兜底——它把新建文件的目录项刷到磁盘。

### 第四步：save_metas 的 fail point 与原子写

`save_metas` 里的 `crate::fail_point!("save_metas", |msg| ...)` 是一个测试钩子：在注入模式下它可以让函数在写 meta 之前返回错误，用来验证「失败后 meta 保持不变」这条承诺。真正落盘的是 `directory.atomic_write(&META_FILEPATH, &buffer[..])`。`Directory::atomic_write` 的 trait 文档要求「reads can never observe a partially written file」，即读端看到的是替换前或替换后的完整内容，不存在中间态。调用方不需要知道底层是 rename、临时文件还是别的技巧。

### 第五步：读侧 reload 只认 meta 的段清单

`IndexReader::reload` 读 meta.json、按 `segments` 列表重建 `SegmentReader`。它不扫描目录——目录里可能有很多未被引用的孤立段文件，它们不是索引的一部分。opstamp 在这里充当版本号：reader 可以比较两次 reload 看到的 opstamp，判断索引是否前进。`Directory::watch` 提供另一种触发方式：注册回调后，meta.json 被 `atomic_write` 修改时会通知 reader，用于 `OnCommitWithDelay` 策略；但 watch 是可选能力，不实现它只会让该 reload 策略失效，不影响正确性。

### 第六步：GC 在 meta 锁下删孤立文件

`ManagedDirectory::garbage_collect` 的第一步就是 `acquire_lock(&META_LOCK)`（阻塞）。注释列出的坏场景是：进程 B 刚读完 meta 的段列表、还没打开段文件，writer 又改了 meta、GC 删了那个文件——B 就会失败。meta 锁把「算 living files」与「删文件」包进同一把锁的临界区；writer 侧在替换 meta 后若触发 GC，也必须拿同一把锁，于是两个操作串行化。删不掉的文件（Windows 上 mmap 文件正被映射）只记日志，不视为失败——下一个 GC 周期会再试。

### 第七步：为什么 meta.json 不需要版本号

和词典（带 `FST_VERSION`）、docstore（带 `DocStoreVersion`）等组件文件不同，`meta.json` 没有版本字节。兼容靠 serde 的 `#[serde(default)]` 与 `#[serde(skip_serializing_if = "Vec::is_empty")]`：新字段缺省反序列化为空值，老版本 meta 仍能读。`UntrackedIndexMeta` 是反序列化用的中间结构，`.track(inventory)` 把裸 `InnerSegmentMeta` 变成受 `SegmentMetaInventory` 跟踪的 `SegmentMeta`——跟踪关系只在进程内存在，不进 JSON。这个设计让「加字段」容易，但「改字段语义」仍需整库重建。

### 段清单为什么必须整体存

`segments: Vec<SegmentMeta>` 不是增量日志，而是每次提交都整体序列化的快照。这样做的好处是 reopen 时只需要读这一个文件就能重建完整的搜索视图——不用回放一段操作历史、也不用扫描目录猜哪些段有效。代价是 meta 随段数线性增长，段多时每次 commit 都要重写整个清单；这正是 tantivy 用合并策略控制段数的另一个动机。`SegmentMeta` 里的 UUID 是段的全局唯一键，删除文件名又嵌了 opstamp，于是「段集合 + 各段删除版本」能被一份 JSON 完全表达。

### 第八步：多进程视角下的完整时序

进程 A 拿写锁 → commit（写段 → sync → atomic_write meta）→ 释放写锁；进程 B 的 reader reload → 读 meta → 打开段 → 拿 meta 锁只是 GC 侧的事（reader 侧读文件的保护来自文件句柄/映射，而不是 meta 锁本身）。若 A commit 时 B 正在 reload：B 要么读到旧 meta（旧段集合仍完整存在，因为 GC 在 meta 锁下不会删 B 已引用但还没打开的文件——这里依赖 B 在锁内完成段列表快照），要么读到新 meta（新段已落盘）。两种都自洽。若 A 在写 meta 前崩溃：meta 指向旧段，孤立新段文件等待下次 GC 回收。

### 两个进程的交错细节

把「A 写、B 读」再拆细一点：A 拿到 writer 锁后，GC 由 writer 内部触发时拿的是 `META_LOCK`；B 的 `IndexReader::reload` 打开段文件时并不直接拿 `META_LOCK`，它依赖的是 Directory 的 `open_read` 契约——「虚拟文件一旦打开，其内容不再变化，删除文件也不影响已有的 FileSlice」。所以真正防止「B 还没打开、文件就被 GC 删掉」的，是 GC 在 meta 锁下算 living files 的那一刻：B 若在 GC 之前完成段清单快照并打开文件，文件句柄保住内容；若 B 在 GC 之后才读 meta，看到的已是不含被删段的清单。锁包住的是「算 living files → 删文件」这段临界区，B 的打开动作靠文件句柄语义兜底。理解这一点才不会误以为 reader 每次 reload 都要抢那把阻塞锁。

两个进程谁先启动无关紧要，因为写锁是互斥入口：先拿到 writer 的那个进程写，另一个更早 open 索引也拿不到 writer。搜索侧则完全不参与互斥——它可以在 writer 写段的同时用旧 Searcher 继续服务，因为段是不可变的。这与「写锁全局、读无锁」的 WORM 设计一致：需要保护的只有「改目录结构」这个动作（新建段、改 meta、删段），读已落盘的段文件天然安全。

### 一次 commit 的 opstamp 来自哪里

`Stamper` 在 `prepare_commit` 阶段分配本次 commit 的 opstamp，这个号先于段文件落盘产生，但直到 `save_metas` 把它写进 meta 才对外生效。若在中间崩溃，这个号被浪费，下一次 commit 从更大的号继续——opstamp 单调不连续。删除操作同样消耗 opstamp 并编进 `.del` 文件名，所以「段清单 + 各段删除 opstamp」一起构成版本视图；reopen 时靠opstamp 比较先后，而不是靠文件修改时间。

### 写锁文件的内容其实不重要

`try_acquire_lock` 打开锁文件后只调 `write.terminate()`——文件里没有写任何内容，它的存在本身就是信号。这是「文件锁」这类机制最朴素的实现：把「是否有 writer」编码成「某个路径是否存在」。正因为锁文件没有内容，进程崩溃后残留的锁文件才无法自证陈旧——谁持有它、什么时候创建的都无从得知，所以文档只能说「确认没有别的 writer 后手动删」。对比之下，meta.json 带完整状态，可以从 opstamp 与段清单判断它属于哪次提交。两种文件的「信息量」差异，正好对应它们各自的角色：一个是瞬时信号，一个是持久状态。

### MmapDirectory 对锁的重写

`Directory::acquire_lock` 的默认实现用 `open_write` 创建锁文件，但 `MmapDirectory` 重写了 `acquire_lock`（`src/directory/mmap_directory/mod.rs` 有独立实现）。原因是 mmap 后端对文件句柄与内存映射有自己的管理——直接走默认实现可能与它缓存的 FileSlice 语义冲突。`ManagedDirectory` 同样重写了 `acquire_lock`，把它转发给内部包装的目录。上层 `Index` 与 `SegmentUpdater` 始终只调 `Directory` trait 方法，不知道底层用的是哪个实现。这是「WORM 抽象」最实际的价值：锁这件事在 mmap、内存、以及未来的对象存储后端上可以有不同答案，索引逻辑一行不改。

### sync_directory 为什么必须在 atomic_write 之前

POSIX 文件系统的写入有两层缓冲：文件数据本身，以及目录里的「文件名 → inode」映射。`open_write` + `terminate` 只保证段文件的内容写完，不保证目录项已落盘。若在掉电时目录项丢失，段文件里的数据即便完好，也「没有名字」——reader 按 meta.json 里的相对路径打不开它。`sync_directory()` 正是刷这一层：它把新建文件的目录项持久化。`save_metas` 把 `sync_directory` 放在 `atomic_write(meta.json)` 之前，于是得到一条严格序：段数据先落 → 目录项先落 → meta 才发布。任何时刻崩溃，meta 指向的段都能凭名字打开。若把顺序颠倒，就可能出现「meta 说有这个段、目录里却找不到」的坏状态——这正是原子提交承诺要排除的。

### atomic_write 的契约是接口而非实现

`Directory::atomic_write` 的文档只承诺「读者观测不到部分写入的文件」，没有规定实现手段。`MmapDirectory` 通常用「写临时文件 + rename」兑现，因为 POSIX 上 rename 是原子的；内存后端直接替换 `Arc` 指向的内容。`save_metas` 不知道也不关心这些差别——它只传一个字节数组与一个路径。这种「契约留在接口、实现留给后端」的分工，让原子性成为整个 Directory 抽象的一部分：任何自定义 Directory 若把 `atomic_write` 实现成「原地清空再写」，就会悄悄破坏 tantivy 的提交原子承诺，而编译期与门禁都不会提醒。这也是为什么自审要回到 trait 文档去核语义，而不只是看调用点。

### fail point 在测试里怎么验原子性

`save_metas` 里的 `crate::fail_point!("save_metas", |msg| Err(...))` 不是生产逻辑，而是测试钩子。注入后，函数可以在序列化完成、`sync_directory` 之前返回错误。测试据此验证两件事：其一，失败时 `meta.json` 字节不变，reopen 仍看到旧段集合；其二，已经写好的段文件成为孤立文件，等待 GC。这类 fail point 把「原子提交」从一句口号变成可注入、可断言的行为——故障注入思路被用在一个单进程索引库里，说明提交原子性本身就是需要专门测试的边界。

### watch 与 reload 策略的关系

`Directory::watch` 注册一个回调，meta.json 经 `atomic_write` 改动时触发。它只服务 `OnCommitWithDelay` 这个 reload 策略——writer commit 后延迟一小段时间再通知 reader 刷新，把多次连续 commit 合并成一次 reload。源码注释明确说：不实现 watch 的 Directory 只会让该策略失效，不影响其他正确性。所以 watch 是「更快感知提交」的优化通道，不是「能否感知提交」的必要条件；显式调 `reload()` 或轮询 meta 的 opstamp 都能正确工作。把 watch 当必需路径，会误以为自定义 Directory 缺了它就打不开索引。

### 一个提交链上的状态汇总

把整个提交链按「谁持有信息」汇总一遍：锁文件持有「是否有 writer」的瞬时信号；段文件持有「已落的不可变数据」；meta.json 持有「当前生效的段集合 + opstamp + schema + 插件清单」；`SegmentMetaInventory` 持有进程内「哪些段被打开/正在合并」的引用关系（不落盘）。四者只有前三者持久化，且只有 meta.json 会被反复原子替换。writer 崩溃后，锁文件可能残留、孤立段可能残留，但 meta.json 一定是某个完整版本——这就是「回到上一次完整提交」的全部含义：不是回到「干净的磁盘」，而是回到「meta 指向的那份自洽状态」。

<figure class="wiki-viz" data-viz="tantivy-dir-lock-meta-diff" data-kind="state-diff" data-title="提交成功与写 meta 失败后的目录内容：meta 仍指旧段"></figure>

## 一次操作里数据怎么变

拿一个索引目录做一次 commit，只看锁文件、段文件集合与 meta.json 指向：

| 步 | 动作 | 写锁 | 段文件（磁盘） | meta.segments | opstamp |
|---|---|---|---|---|---|
| 0 | 打开索引 | 无 | 段 S0 | [S0] | 5 |
| 1 | `writer_with_options` | `.tantivy-writer.lock` 出现 | S0 | [S0] | 5 |
| 2 | `add_document` ×N | 持有 | S0 + 内存段 | [S0] | 5 |
| 3 | commit：段 writer finalize | 持有 | S0 + S1（新） | [S0] | 5 |
| 4 | `save_metas` sync 目录 | 持有 | S0 + S1 | [S0] | 5 |
| 5 | `atomic_write(meta.json)` | 持有 | S0 + S1 | [S0, S1] | 6 |
| 6 | writer drop，锁文件删除 | 无 | S0 + S1 | [S0, S1] | 6 |

第 3–4 步之间崩溃：S1 在磁盘但 meta 仍指 [S0]，搜索只看到 S0 的数据，这次 commit 的全部文档不可见——符合「要么全有要么全无」。下次 writer 启动、GC 运行时 S1 因为不在 living files 里被删。第 5 步里 `atomic_write` 若失败，meta 保持 [S0]、opstamp 5，S1 同样变成孤立文件。注意 opstamp 的推进：`Stamper` 的号在 `prepare_commit` 阶段就分配了，但只有写进 meta 才对外生效——崩溃后新分配号不会被下一次 commit 复用，opstamp 会出现空洞，这是允许的，它只要求单调不要求连续。

### 提交成功后各文件各自的去向

第 6 步之后，搜索侧看到的是一份干净的快照：`meta.json` 指向 [S0, S1]，每个段的组件文件各自独立成文件，删除位图按 opstamp 命名。若下一次 commit 只改了删除位图（例如 `delete_term` 后），段数据文件不动，只有 `.del` 文件与 meta 里的 `num_deleted_docs` 变化——这说明「提交」并不总是意味着重写全部数据，有时只是替换一份很小的元数据与一张位图。原子性的边界仍然是那一次 `atomic_write`：读端要么看到带删除的 meta 与新 `.del` 文件，要么看到旧 meta 与旧位图，不会看到「meta 说删了但位图还没写完」。

### 为什么这个文件清单不记录 tokenizer

`meta.json` 的 `schema` 字段会把 tokenizer 的名字序列化进去，但不注册 tokenizer 本身。换一台机器打开索引时，如果没在 `TokenizerManager` 里注册同名组件，查询侧分析器与建索引时不一致，结果就是「明明有这个词却搜不到」。源码注释把 `persisted_custom_extensions` 作为自定义插件的单一真相源，但 tokenizer 不在其中——这是 meta 自描述性的一处缺口，也是「配置靠名字」这一主线的代价。

### 一个容易误解的窗口

第 3 步之后、第 5 步之前，磁盘上已经有 S1 文件但 meta 不引用它。此时若另一个进程以只读方式打开索引并自己扫描目录（tantivy 不这么做，但外部工具可能这么干），会「看到」S1 却不知道它是否完整——tantivy 的应对是**把 meta.json 定为唯一真相源**，任何不在段清单里的文件都视为垃圾。这也是为什么 `IndexMeta` 要同时带 `opstamp` 与完整段清单：单看 opstamp 不足以重建段集合，单看段集合不足以判断提交顺序。

## 关键取舍

**锁文件 vs 进程内互斥量。** 用文件锁能跨进程，代价是依赖文件系统语义（NFS、对象存储上不一定可靠），且崩溃后可能残留需要人工清理。进程内 Mutex 可靠但不能跨进程。tantivy 选文件锁，因为「多个进程误开 writer」是更常见的误用，而共享文件系统是默认部署环境。

**非阻塞写锁 vs 阻塞写锁。** writer 锁非阻塞，让误用立刻报错；meta 锁阻塞，让 GC 与 reader 快照之间能等待协调。同一个 `acquire_lock` 默认方法通过 `Lock::is_blocking` 支持两种语义，调用方不用关心重试细节。

**atomic_write vs 自己拼 rename。** trait 把「读者看不到半写文件」定为契约，具体实现自由。上层 `save_metas` 只有一次调用，代码极简；代价是 Directory 实现者必须正确兑现语义——一个写错 `atomic_write` 的自定义 Directory 会让原子提交承诺整体失效。

**meta 无版本号 vs 带版本号。** 好处是加字段容易（serde default），坏处是「字段语义变了但名字没变」无法识别。词典和 docstore 各自带版本字节，因为它们的格式升级更频繁；meta 的字段集合相对稳定，用 serde 兼容就够了。

## 边界与常见误解

**误解一：以为 `INDEX_WRITER_LOCK` 拿不到会等待。** 它 `is_blocking = false`，`writer_with_options` 拿不到立刻返回 `LockFailure`。等待 10 秒的是阻塞锁 `META_LOCK`，两者不要混。

**误解二：以为 meta.json 有格式版本号。** 没有。它靠 serde 的 `#[serde(default)]` 兼容旧字段。真正带版本字节的是词典、docstore 等组件文件。

**误解三：以为崩溃后会留下「半提交的 meta.json」。** 不会。`atomic_write` 让读端只看到替换前或替换后的完整文件；半写的段文件会作为孤立文件留下，但不在段清单里，对搜索不可见。

**误解四：以为 GC 会删掉所有不在 meta 里的文件。** 它只删 `ManagedDirectory` 托管的文件（维护在 `meta_informations.managed_paths` 里）。手工放进目录的无关文件不在托管集合里，GC 不碰。

**误解五：以为 `opstamp` 连续。** 它单调但不连续：commit 前分配的号若因崩溃没写进 meta，下一次会从更大的号继续。opstamp 用来比较先后，不用来数 commit 次数。

**误解六：以为 `Directory::watch` 是 reload 的必需路径。** 不是。watch 只服务 `OnCommitWithDelay` 策略；不用它时 reader 靠显式 `reload()` 或轮询也能正确工作。它是一个「更快感知提交」的可选通知通道，注册后 meta.json 经 `atomic_write` 改动会触发回调；自定义 Directory 不实现 watch 只会让该策略失效，其余 reload 行为完全不受影响。

**误解七：以为 `sync_directory()` 与 `atomic_write()` 可以互换顺序。** 不能。顺序写反会让 meta 先指向尚未落盘的段文件，掉电后出现「元数据在、数据在页缓存里丢失」的坏状态，这正是原子提交要排除的。当前的「先 sync 目录、再原子写 meta」是整条提交链的正确性支点，fail point 也刻意插在这两步之间供测试验证。

**误解八：以为 meta.json 里的段清单是「已经打开的文件列表」。** 不是。它是「当前应该可搜索的段集合」，磁盘上允许存在不在这个清单里的孤立文件（写了一半、或上次崩溃留下的），它们不是索引的一部分。reader 从清单出发建段读端，不从目录扫描出发反推清单——这个方向性是崩溃恢复正确的基础。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/directory/directory.rs` | `Directory` | WORM 抽象；`acquire_lock` / `atomic_write` / `sync_directory` 的契约 |
| `src/directory/directory.rs` | `try_acquire_lock` | 用 `open_write` 创建锁文件，区分 FileExists 与 IoError |
| `src/directory/directory_lock.rs` | `INDEX_WRITER_LOCK` | 非阻塞写锁，`.tantivy-writer.lock` |
| `src/directory/directory_lock.rs` | `META_LOCK` | 阻塞锁，`.tantivy-meta.lock`，保护 GC 与 reader 快照 |
| `src/directory/managed_directory.rs` | `garbage_collect` | 在 meta 锁下算 living files 并删孤立文件 |
| `src/index/index_meta.rs` | `IndexMeta` | meta.json 结构：段清单 + schema + opstamp |
| `src/indexer/segment_updater.rs` | `save_metas` | sync 目录后一次 atomic_write 提交 |
| `src/index/index.rs` | `writer_with_options` | 拿写锁并构造 IndexWriter |

## 参考

- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`Directory` trait、两把锁与 `save_metas` 的出处。
- [tantivy ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：不可变段与 meta.json 作为提交点的架构说明。
- [tantivy docs.rs：Directory](https://docs.rs/tantivy/latest/tantivy/directory/trait.Directory.html)：`atomic_write`、`acquire_lock`、`sync_directory` 的 API 契约。
- [Lucene 的 IndexWriter 锁与提交](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/package-summary.html)：同类「写锁 + 原子提交」设计的对照。

## 与主核 / AI 的关系

主核 `engine/db/` 用 WAL + MVCC + buffer pool 支撑原地更新，tantivy 用「不可变段 + meta 原子替换」把更新做成批量的全有全无。对照这一页，四条工程启示：

1. **提交点要收敛成一个原子操作。** tantivy 所有写入最后都归到 `atomic_write(meta.json)` 一次调用；给 agent 设计事务/提交路径时，也应让「生效」发生在一个不可 fence 的原子点，而不是散落在多个文件的写入里。
2. **锁的语义要写在名字和注释里。** 两把锁一把非阻塞、一把阻塞，保护的分别是 writer 互斥与 GC/reader 竞态，注释直接画出坏场景。含糊的「一把全局锁」会让调用方误用。
3. **把「不可变」做成架构假设。** 段文件一旦落盘就不再改，所以 reader 可以安全地持有文件句柄；原地更新的系统必须引入 latch、脏页与 WAL 才能给出同等保证。
4. **崩溃恢复靠「清单 + 落盘顺序」而不是靠清理。** meta 指向的段必须先 sync 再发布，孤立文件交给 GC；这套纪律让恢复逻辑极简。agent 写存储系统时，应优先保证「发布前数据已持久」，而不是依赖事后修复半写状态。
