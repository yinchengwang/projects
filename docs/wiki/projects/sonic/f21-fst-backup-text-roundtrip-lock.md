---
project: sonic
feature: fst-backup-text-roundtrip-lock
title: "词表备份不是复制文件：遍历出一行一词的文本，恢复时整图重建成 FST；以及那个会挡住所有上下文的单图写锁"
page_type: feature
schema_version: 2
refs:
  - path: core/src/store/fst/backup.rs
    symbols: [FstStorePool, backup, restore, dump_action, backup_item, restore_item, FstStoreId, FstStorePathMode, graph_access_lock, close, open, try_from_hex]
---

# 词表备份不是复制文件：遍历出一行一词的文本，恢复时整图重建成 FST；以及那个会挡住所有上下文的单图写锁

## 先讲个场景

前缀与纠错查询依赖一张**不可变的词表图**（FST）。每个「集合 + 桶」各有一张图，落成一个文件。要备份它，最直接的想法是**复制文件**——但那样备份出来的东西不可读、无法核对、也无法跨版本导入。

做法换成了**遍历导出**：打开图、逐个取词、每词写一行文本；恢复时反过来，一行一行喂给 FST 构建器重建。代价是备份体积可能大于原文件（文本比压缩过的图大），收益是**备份可读、可人工检查、可跨实现导入**。


第三层麻烦是**锁的范围**。备份一张图要读它的一切；恢复一张图要替换它的文件。两者都必须排除「别人正在用这张图」。而排除的粒度不是整个池、也不是集合，而是**一张图**——于是别的桶的备份可以并行进行。

这个粒度决定了备份一个大数据集时会发生什么：**每个桶各停一下，而不是整个数据集停一次**。
## 一句话职责

`backup(path)` 把配置路径下的所有词表图导出成一棵「集合目录 / 桶文件」的文本树；`restore(path)` 把这棵树重建成 FST 写回配置路径。两者共用 `dump_action` 那套两层目录遍历，差异只在「读哪、写哪」与「用哪个单条目处理函数」。

## 机制是什么

### 备份与恢复是对称的两半，共用一次遍历

`dump_action(action, path_mode, read_path, write_path, fn_item)` 是这份文件的核心：它遍历 `read_path` 下的**每个集合目录**、再遍历该目录下的**每个桶文件**，对每个桶调一次 `fn_item(self, write_path, bucket_path, collection_hash, bucket_hash)`。

备份与恢复的区别只有三处：

| | 备份 | 恢复 |
|---|---|---|
| `path_mode` | `Permanent` | `Backup` |
| `read_path` | 配置里的图目录 | 备份目录 |
| `write_path` | 备份目录 | 配置里的图目录 |
| 单条目函数 | `backup_item` | `restore_item` |

**两条路径复用同一套遍历，是这份代码最主要的结构决定。** 若备份与恢复各写一套遍历，「忽略非目录项 / 忽略非文本文件名 / 按扩展名筛选」这三条规则就会有两份实现，日后容易漂移。

而 `path_mode` 决定**扩展名**（`Permanent` 是图文件的扩展名、`Backup` 是备份文件的扩展名），于是「从哪读、往哪写」与「认哪个扩展名」被绑在一起——**遍历时用读侧的扩展名筛选，写入时用写侧的扩展名命名**。

<figure class="wiki-viz" data-viz="sonic-f21-fst-backup-text-roundtrip" data-kind="flow-chart" data-title="备份是文本，恢复要重排"></figure>

### 三层跳过：目录类型、名字编码、扩展名

遍历里连续三道筛选，跳过的理由各不同：

1. **`file_type.is_dir()` 为假** → 跳过，并打 `trace!`「Found non-directory entry」；
2. **`file_name.to_str()` 为 `None`** → 跳过，并打 `warn!` 附上 `as_encoded_bytes()`；
3. **`strip_suffix(fst_extension)` 为 `None`** → 跳过，并打 `trace!`「wrong extension」。

**第 2 道用 `warn!` 而不是 `trace!`**，这是有意的等级选择：非 UTF-8 文件名说明目录里有不是本程序生成的东西，值得让人看见；而「目录里有个非目录项」与「扩展名不符」都是常规情形（比如临时文件），只记 trace。桶那一层同理：`file_type.is_file()` 为假就打 trace。

第 2 道的一个细节：`to_str()` 取不到时，日志打的是 `file_name.as_encoded_bytes()` 而不是 `file_name`——因为 `OsStr` 的 `Debug` 在不同平台上形态不同，**打出原始字节更便于定位**。


把这四条放在一起看，这份文件的形状是清楚的：**一次遍历、两种扩展名、两个方向的处理函数、一把按图取的写锁**。没有额外的元数据文件，也没有进度记录——备份树本身就是它的清单。
## 数据结构长什么样

### 单条目处理函数的四个参数

`fn_item` 的签名是 `&dyn Fn(&Self, &Path, &Path, &str, &str) -> Result<(), io::Error>`——五个参数里第一个是池本身、三个路径、两个字符串。**最终处理函数只用其中四个**：`backup_path`（写侧根）、`collection_hash`、`bucket_hash`；`origin_path` 在备份时被忽略（参数名写成 `_origin_path`），恢复时被当作源。

这条「多传一个用不到的参数」不是疏忽：**它让两个处理函数能共用同一个类型签名**，从而可以传给同一个 `dump_action`。代价是每边各有一个下划线前缀的无用参数。

两个哈希串都是 **十六进制文本形式的 id**：备份前用 `FstStoreId::try_from_hex(collection_hash, bucket_hash)` 转成结构化 id，再用它去 `self.open(store_id)`。**目录名与文件名就是 id 的文本形式**，于是备份树的结构与内存里的 id 直接对应，不需要额外的索引文件。

### `FstStorePathMode` 决定扩展名

`path_mode.extension()` 给出扩展名，而代码里有一处断言：

```
let ext = FstStorePathMode::Backup.extension();
assert!(ext.starts_with("."));
backup_path.join(collection_hash).join(format!("{bucket_hash}{ext}"))
```

**`assert!(ext.starts_with("."))` 是在防止「扩展名忘了带点」这类错误。** 若扩展名写作 `"fst"` 而不是 `".fst"`，拼出来的文件名会是 `hashfst`——一个没有点分隔的怪名字，而遍历侧的 `strip_suffix` 仍能匹配，于是**错误不会暴露，只会让文件名难读**。这条断言把它变成开发期的失败。

<figure class="wiki-viz" data-viz="sonic-f21-fst-lock-scope" data-kind="matrix-grid" data-title="单图写锁与「所有上下文」的范围"></figure>


### 两个扩展名的来源

`FstStorePathMode` 有两个取值：`Permanent` 与 `Backup`，各自给出一个扩展名。**图文件与备份文件用不同扩展名，是这套遍历能复用的前提**——同一个目录层级里，读侧按自己的扩展名筛、写侧按自己的扩展名命名，于是「读图写备份」与「读备份写图」两次遍历各自只看见属于自己那一侧的文件。

若两者共用扩展名，备份目录里的文件就会被下一次备份当成源图打开——**这是一个会立刻炸的错误，但也是「为什么扩展名必须分开」的最好解释**。

### 备份树就是清单

备份目录的结构是「备份根 / 集合哈希 / 桶哈希.扩展名」。**没有清单文件、没有索引、没有版本号**——目录层级本身携带了全部信息：集合与桶的身份就是它们的哈希串。

这条设计的收益是「备份可以手工检查」：把一个集合的备份拷到别处、删掉几个桶、或者用文本工具看某个桶的词表，都不需要一个专门的工具来读。代价是**丢失了元数据**——备份里没有记录这是哪一版、什么时候备的、来自哪个部署。

`FstStoreId::try_from_hex` 的存在说明了这条依赖：**哈希串必须能被解析回结构化 id**，否则备份树里的一个目录名对恢复毫无意义。若有人手工把目录改名成非十六进制串，恢复会在解析处失败，而不是在使用时失败。
## 怎么实现的

### 备份：先删旧备份、再流式写

`backup_item` 的顺序是：

1. **拿单图写锁**：`let _access = self.graph_access_lock.write().unwrap();`
2. 算备份路径（带 Backup 扩展名）
3. 解析 `store_id`
4. **`fs::remove_file(&fst_backup_path).ok();`** —— 无条件先删，`ok()` 吞掉「文件不存在」
5. 新建文件、包 `BufWriter`
6. `self.open(store_id)` 打开源图，取 `stream()`
7. 逐词 `write_all(word)` 再 `write_all(b"\n")`
8. `info!` 打出词数

**第 4 步「先删」是必要的**：若同名备份已存在，直接 `File::create` 会覆盖——但覆盖前若中途失败，留下的是一个**半写的新文件**，而旧备份已经没了。**先删再建让「失败即没有备份」成为确定状态**，而不是「失败即一个坏备份」。代价是备份失败时原本可用的旧备份也没了——这是「宁可没有、不要坏的」的选择。

**第 7 步的换行是关键**：一行一词，于是恢复时能按行读。这条格式约定让备份成为**不受 FST 内部格式约束的中间表示**——即使图格式升级，旧备份仍可导入。

锁的注释写得明确：**「Acquire access lock (in blocking write mode), and reference it in context. Notice: this prevents store to be acquired from any context.」**——意思是这把写锁**会阻止任何上下文取得这张图**。于是备份期间这张图的所有读都会被阻塞。粒度是「一张图」，不是整个池。

### 恢复：关、删、建、喂、收

`restore_item` 的顺序更复杂：

1. **拿同一个写锁**
2. `FstStoreId::try_from_hex(...)`
3. **`self.close(store_id)`** —— 强制关闭该图的缓存句柄
4. 算出目标图路径
5. **`if fst_path.exists() { fs::remove_file(&fst_path)?; }`** —— 存在才删，且**不吞错误**（这里用 `?`）
6. 新建目标文件包 `BufWriter`，打开备份文件包 `BufReader`
7. `fst::SetBuilder::new(fst_writer)`
8. `for word in reader.lines() { builder.insert(word)? }`
9. `builder.finish()?`
10. `info!` 打出目标与来源

**第 3 步的 `close` 是恢复独有的一步**。备份不需要它（只读），但恢复要替换文件——若池里还缓存着这张图的句柄，替换文件后缓存会指向已删除的旧 inode。**先关再删，是让「替换」这件事对缓存透明。**

**第 5 步与备份的第 4 步形成对照**：备份时「无条件删并吞掉不存在」，恢复时「存在才删且错误上抛」。差异的理由是**错误处理的对象不同**——备份时「不存在」是正常状态，恢复时「删不掉」是真问题（文件被占用）。

**第 8 步没有做任何顺序处理**：`reader.lines()` 是按行读的文本序，而 `fst::SetBuilder::insert` **要求输入按字典序**。于是「备份时的遍历顺序」就决定了恢复能否成功。

这里有一个值得注意的事实：**FST 的 `Streamer` 天然返回字典序的词**（这是 FST 结构的性质）。于是 `backup_item` 写出的文本**恰好已经有序**，`restore_item` 直接喂进去就能成功。**这条依赖没有写在注释里**——它依赖的是「FST 遍历按字典序」这条外部库的性质。

若某个备份文件不是由本程序生成、或行序被打乱，`insert` 会返回错误，被 `map_err` 包成 `io::Error::other("Graph restore word insert failure: ...")`。**错误消息指明了是插入失败，但没有说明是「顺序」问题**——这是一个可改进的诊断点。

<figure class="wiki-viz" data-viz="sonic-f21-fst-restore-order" data-kind="state-diff" data-title="有序遍历如何让恢复免于排序"></figure>

### 目录不存在时提前返回

`backup` 里有一句提前返回：

```
if !self.fst_store_config.path.exists() { return Ok(()); }
```

注释解释了：**「FST 存储目录在第一次合并时才创建，所以在那之前没有任何东西可备份。」**

**这条提前返回让「空库上做备份」不是错误而是成功**——它创建一个空的备份目录并返回。对照 `fs::create_dir_all(path)?` 在它之前执行：备份目录总是被建出来，即使里面什么都没有。

## 一次操作里数据怎么变

设一个集合 `coll-a`、一个桶，图里三个词：`apple`、`app`、`map`。

`backup("/tmp/bk")`：`create_dir_all` 建出 `/tmp/bk`。配置路径存在，于是进 `dump_action`。读目录拿到 `coll-a`，它是目录、名字是文本、于是建 `/tmp/bk/coll-a`。遍历该目录，拿到桶文件 `hash.bin`（Permanent 扩展名），`is_file` 为真、名字是文本、`strip_suffix(".bin")` 得 `hash`。调 `backup_item`。

`backup_item` 拿写锁、算路径 `/tmp/bk/coll-a/hash.fst.bak`（Backup 扩展名）、先删它、新建、打开源图、流式写。**FST 的流按字典序给出 `app`、`apple`、`map`**，于是文件内容是：

```
app
apple
map
```

`info!` 打出「3 words」。

现在恢复：`restore("/tmp/bk")`。遍历同样的两层，这次读侧是备份目录。拿到 `hash.fst.bak`、`strip_suffix(".fst.bak")` 得 `hash`。调 `restore_item`：拿锁、解析 id、`close` 旧图、目标文件存在就删、新建、`SetBuilder::new`、逐行 `insert("app")`、`insert("apple")`、`insert("map")`、`finish`。

**三个 `insert` 恰好按字典序**，于是成功。若备份文件的行序是 `map`、`app`、`apple`，第一个 `insert("map")` 就成功了、第二个 `insert("app")` 会失败——**因为 `app < map`，而构建器只接受不减的序列**。

再看一次「备份时中途失败」：文件已创建、写到第二个词时磁盘满了。此时退出码非零、函数返回错误，**备份目录里留下一个只含一行的半成品文件**。这段代码**没有清理它**——清理只发生在下一次备份的开头（那条无条件 `remove_file`）。所以「失败后立即恢复」会用一个残缺的备份重建出一张少词的图，**而恢复本身不会察觉**。

这是一条真实存在的数据风险：**备份缺少完整性校验**。备份文件没有校验和、没有词数记录（词数只打在日志里），于是恢复无法判断源文件是否完整。


第六个场景是「目录里混入了别的文件」：桶目录里除了 `.bin` 还有编辑器留下的临时文件 `hash.bin.swp`。遍历时 `strip_suffix(".bin")` 对 `.swp` 不命中，于是打一条 trace 跳过。**备份不会因此失败**——但也会因此**悄悄漏掉**它，而这条漏掉只在 trace 级别可见。

这条等级选择（trace 而不是 warn）是有理由的：临时文件是常规情形，不该每次都喊。代价是「备份少了一个文件」这件事需要主动去翻 trace 才发现。
## 关键取舍

- **备份导出文本而非复制文件。** 可读、可跨版本导入；代价是体积可能更大、且恢复依赖顺序。
- **备份与恢复共用一套遍历。** 筛选规则只有一份；代价是单条目函数签名多一个无用参数。
- **备份先无条件删旧、恢复则存在才删。** 前者让失败即无备份，后者把删不掉当错误；代价是失败会失去旧备份。
- **恢复先 `close` 再换文件。** 缓存不会指向已删的旧 inode；代价是多一次无条件的关闭。
- **非 UTF-8 文件名打 warn、其余跳过打 trace。** 把「不像本程序生成的东西」提到显眼等级；代价是日志里 warn 不只表示错误。
- **空库备份返回成功。** 空备份是合法状态；代价是「备份成功」不代表有内容。

## 边界与常见误解

- **备份不是文件复制。** 它是遍历导出的文本，体积与格式都与原图无关。
- **恢复依赖备份的行序是字典序。** 这依赖 FST 遍历的有序性，注释里没写。
- **备份没有完整性校验。** 中途失败留下半成品，下次备份才会清掉。
- **恢复时删不掉旧图是真错误。** 而备份时「旧备份不存在」不是错误。
- **备份期间该图的读会被阻塞。** 写锁的粒度是一张图，注释明说「blocks any context」。
- **空配置目录让备份提前返回成功。** 备份目录仍会被创建。

- **备份目录里混入的其他文件只会 trace 级跳过。** 不会报错，也不会被备份。
- **图扩展名与备份扩展名必须不同。** 否则下一次备份会把备份文件当源图打开。
- **备份树没有清单与版本号。** 目录层级本身是清单，但无法告知「哪一版、何时备的」。
- **目录名必须是可解析的十六进制串。** 手工改名会让恢复在解析处失败。
- **空库备份返回成功但不含任何桶。** 备份目录仍会被创建，于是「成功」不等于「有内容」。
## 源码落点

- [备份入口与空库提前返回](/D:/opensource-repos/search/sonic/core/src/store/fst/backup.rs#L14-L36)：`create_dir_all`、`if !path.exists() { return Ok(()) }` 与那句「FST 目录在首次合并时才创建」。
- [恢复入口与路径互换](/D:/opensource-repos/search/sonic/core/src/store/fst/backup.rs#L38-L51)：同一条 `dump_action` 调用里 `Backup` 模式与读写路径交换。
- [共用遍历的签名](/D:/opensource-repos/search/sonic/core/src/store/fst/backup.rs#L53-L70)：`fn_item: &dyn Fn(&Self, &Path, &Path, &str, &str)`、`fst_extension = path_mode.extension()`、`'collections` 标签。
- [三层跳过](/D:/opensource-repos/search/sonic/core/src/store/fst/backup.rs#L74-L120)：`is_dir` 的 trace、`to_str()` 失败的 warn 与 `as_encoded_bytes()`、`strip_suffix` 失败的 trace、以及桶那一层同构的 `is_file`。
- [备份的单条目处理](/D:/opensource-repos/search/sonic/core/src/store/fst/backup.rs#L122-L172)：`graph_access_lock.write().unwrap()`、`assert!(ext.starts_with("."))`、`remove_file(...).ok()`、逐词写 `\n`、词数 `info!`。
- [恢复的单条目处理](/D:/opensource-repos/search/sonic/core/src/store/fst/backup.rs#L174-L222)：`self.close(store_id)`、`exists()` 才删且用 `?`、`SetBuilder::new`、逐行 `insert` 与三处 `map_err` 的错误消息、`finish`。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/store/fst/backup.rs`，本页所有符号的出处。
- [Rust `fst` 库的 `SetBuilder`](https://docs.rs/fst/latest/fst/struct.SetBuilder.html)：本页只用它确认「`insert` 要求输入按字典序、违反顺序会返回错误」这条约束。

## 与主核 / AI 的关系

这是「把二进制结构换成可读中间表示来做备份」的一个具体做法：遍历导出、逐行重建、用同一次目录遍历服务两个方向。需要记住的三条边界是——恢复能成功依赖备份的行序是字典序、备份没有完整性校验因此中途失败会留下半成品、以及备份期间该图的读会被写锁挡住。把第一条当成「反正构建器会排序」，会在一个顺序被打乱的备份文件上得到「插入失败」这种看不出根因的错误。
