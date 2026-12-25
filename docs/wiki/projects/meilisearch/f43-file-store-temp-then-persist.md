---
project: meilisearch
feature: file-store-temp-then-persist
title: "更新文件的两段生命：先以临时名写入磁盘，再改名落位；目录里的 UUID 是唯一标识"
page_type: feature
schema_version: 2
refs:
  - path: crates/file-store/src/lib.rs
    symbols: [UPDATE_FILES_PATH, Error, CouldNotParseFileNameAsUtf8, IoError, PersistError, UuidError, Result, FileStore, new, new_update, new_update_with_uuid, get_update, update_path, snapshot, compute_total_size, compute_size, delete, all_uuids, File, from_parts, into_parts, persist]
---

# 更新文件的两段生命：先以临时名写入磁盘，再改名落位；目录里的 UUID 是唯一标识

## 先讲个场景

一次更新任务（比如批量导入几万条文档）往往要带一个文件：JSONL、CSV 或 NDJSON。这个文件在上传期间是不完整的——写一半崩了、网络断了、客户端取消了，都会在磁盘上留下半份数据。

如果直接按最终名字写，那么崩溃之后目录里就有一个「看起来可用」的不完整文件。若在临时名下写、写完再改名，目录里只会出现两种文件：**不存在**，或者**完整**。

`FileStore` 就是这个小模块的全部内容：它把「临时名写入 → 改名落位」这件事包起来，并且用 UUID 作为文件名与句柄。


这两点合起来，使「上传」这件事对读取方完全不可见，直到最后一刻；而「最后一刻」是一次改名，不涉及任何数据搬运。于是大文件上传不会出现「读到一半」的中间态，也不会因为复制而多占一份空间。
## 一句话职责

`FileStore` 只持有 `path: PathBuf` 一个字段；`new_update()` 在目录里建一个 `NamedTempFile`、生成一个 UUID、把「临时文件 + 目标路径」打包成 `File`；调用方往 `File` 里写（它实现了 `Write`），写完后调 `File::persist()` 改名落位。其余方法都在这个目录上工作：按 UUID 取文件、算大小、删文件、列全部 UUID、把某个文件复制进快照目录。

## 机制是什么

### `File` 同时持有「现在在哪」与「将来该在哪」

`File` 只有两个字段：`file: NamedTempFile` 与 `path: PathBuf`。前者是已经创建的临时文件（`tempfile` crate 负责给它一个随机名并保证 `Drop` 时清理），后者是它「落位后」的路径——`self.path.join(uuid.to_string())`。

两者在 `new_update` 里同时算出：先 `NamedTempFile::new_in(&self.path)`，再 `Uuid::new_v4()`，再 `self.path.join(uuid.to_string())`。注意临时文件与目标文件**在同一个目录里**——这一点是 `persist` 能工作的前提（见下）。

`persist()` 只有一句：`self.file.persist(&self.path)`。`tempfile` 的 `persist` 是「把临时文件改名到给定路径」，成功返回 `StdFile`，失败返回 `PersistError`。同一目录内的改名在主流文件系统上是原子操作，于是「目录里出现这个 UUID 文件」这件事恒等于「文件内容已完整写完」。

`new_update_with_uuid` 是同一个流程，只是 UUID 由调用方给（`Uuid::from_u128(uuid)`）。**这暴露了一个边界**：同名目标已存在时，`persist` 会覆盖它。源码没有在写入前检查目标是否存在，也没有在这条路径上加任何防护。

<figure class="wiki-viz" data-viz="meili-f43-filestore-two-phase" data-kind="flow-chart" data-title="两段生命：临时名写入、写完后改名落位"></figure>

### 目录里只有 UUID 与点开头的临时名

`all_uuids()` 用 `path.read_dir()` 逐条读目录项，做三件事：取 `file_name()`；非 UTF-8 报价错误；**名字以 `.` 开头的直接跳过**，其余用 `Uuid::from_str` 解析，解析失败报价错误。

这条 `starts_with('.')` 规则不是随意加的：`NamedTempFile::new_in` 生成的临时名就是点开头的隐藏文件名。于是「列出全部 UUID」与「跳过未完成的上传」是同一件事——凡是被 `persist` 落位的都是纯 UUID 形状，凡是还在写或写了一半的都是点开头的临时名。

这个设计让「目录内容」与「语义状态」一一对应：一个纯 UUID 名 = 一个已完成的更新文件；一个点开头名 = 一个尚未完成的上传；没有第三种。

<figure class="wiki-viz" data-viz="meili-f43-filestore-dir-states" data-kind="matrix-grid" data-title="目录里可能的四种条目与各自的语义"></figure>

## 数据结构长什么样

### 目录句柄没有缓存也没有索引

`FileStore` 不维护「有哪些 UUID」的内存列表。每次 `all_uuids()` 都重新读一遍目录。这条选择让模块无需处理「内存里的列表与磁盘不同步」，代价是枚举成本随文件数增长——而更新文件的数量通常不多，这个代价可以忽略。

### 一个路径、两个字段、四种错误

| 对象 | 形态 | 说明 |
|---|---|---|
| `FileStore` | `{ path: PathBuf }` | 只是一个目录句柄，`new()` 会 `create_dir_all` |
| `File` | `{ path: PathBuf, file: NamedTempFile }` | 目标路径与临时文件同时持有 |
| `UPDATE_FILES_PATH` | `"updates/updates_files"` | 快照里放更新文件的子目录 |

`Error` 有四个变体：`CouldNotParseFileNameAsUtf8`（目录项名字不是 UTF-8）、`IoError`（`std::io::Error` 的透明包装）、`PersistError`（`tempfile::PersistError` 的透明包装）、`UuidError`（`uuid::Error` 的透明包装）。三个 `#[error(transparent)]` 说明它不做语义加工——底层错误原样透传，只是换了个类型。

`FileStore::new` 用 `create_dir_all` 而不是 `create_dir`：如果目录已存在就什么都不做，因此**重复构造是幂等的**。返回 `Result` 只为了把「建不了目录」这件事报出去。

### `UPDATE_FILES_PATH` 是快照约定而非本模块的路径

### 四种错误各自的来源

`PathBuf` 而不是 `&Path`：`FileStore` 要活过 `new()` 返回的瞬间，必须自己持有目录路径。而 `new` 的签名是 `impl AsRef<Path>`，接受所有能转成路径的类型——这让调用方可以传 `&str`、`PathBuf` 或任何实现了该 trait 的值。

`File::into_parts` 与 `from_parts` 是一对互逆操作：前者把两个字段拆出来交还调用方，后者把一组现成的部分重新包成 `File`。这对函数的存在说明「`File` 没有额外不变式」——它不校验临时文件与目标路径是否在同一目录，也不校验 UUID 是否一致。

`CouldNotParseFileNameAsUtf8` 只可能在 `all_uuids` 里产生——目录项的名字不是 UTF-8；`IoError` 覆盖建目录、建临时文件、打开、删除、复制五类文件操作；`PersistError` 只来自 `tempfile` 的 `persist`；`UuidError` 只在解析文件名时出现（v4 生成的 UUID 本身不会解析失败）。

四类里只有第一类是「本模块自己定义」的语义错误，其余三类都是底层错误原样上抛。这种「只造必要的语义错误」的写法让调用方可以精确匹配「名字不合法」这一种情形，而不必从 `io::Error` 里翻 `ErrorKind`。

`snapshot(uuid, dst)` 把源文件复制到 `dst/updates/updates_files/<uuid>`：先 `dst.as_ref().join(UPDATE_FILES_PATH)`、`create_dir_all`、再 `push(uuid.to_string())`、最后 `std::fs::copy`。

也就是说这个常量描述的是**快照目录的内部结构**，而不是 `FileStore` 自己的目录结构。`FileStore` 的目录本身是扁平的——只有 UUID 名的文件，没有子目录。这条不对称值得注意：源侧扁平、快照侧分层，两侧的布局由不同的调用方约定。

<figure class="wiki-viz" data-viz="meili-f43-filestore-snapshot-copy" data-kind="layer-graph" data-title="源目录扁平、快照目录分层，复制跨越两种布局"></figure>

## 怎么实现的

### 错误处理有三处不一致

`get_update` 与 `delete` 在失败时先 `tracing::error!` 再返回错误；`snapshot` 与 `new_update` 直接 `?` 返回，不记日志。这不是疏忽而是取舍不同：`get_update`/`delete` 是「按 UUID 找文件」的操作，失败往往意味着调用方传了个不该存在的 UUID，日志有助于定位是谁传的；`snapshot` 是批量流程中的一步，失败由上层统一处理。

`compute_total_size` 里有一处刻意的容错：`total += self.compute_size(uuid?).unwrap_or_default()`。它对「某个 UUID 解析失败」用 `?` 上抛，但对「这个文件取不到大小」用 `unwrap_or_default()` 吞掉并计为 0。于是**单个文件消失不会让总量统计失败**——统计口径是「还能读到的部分之和」。

`all_uuids` 的返回类型是 `impl Iterator<Item = Result<Uuid>>`：迭代器本身可能读目录失败（那一次 `?`），但**每个元素各自是 `Result`**。调用方可以选择跳过坏条目继续，也可以 collect 成 `Result<Vec<_>>` 一次失败就停——测试里用的正是后者。

<figure class="wiki-viz" data-viz="meili-f43-filestore-error-paths" data-kind="state-diff" data-title="四处失败处理：两处记日志、一处吞掉、一处逐元素返回"></figure>


还有一个「写入过程中可见性」的具体观察：`File` 实现了 `Write`，但它的 `write` 与 `flush` 直接委托给 `NamedTempFile`。也就是说 `flush` 之后数据已经在临时文件里落盘，但**仍然不是一个可被 `get_update` 打开的文件**——可见性只由改名决定，不由刷盘决定。

这条区别在上传中途崩溃时最明显：磁盘上有一份已经刷过盘的半成品，它占空间、能读，但对 `FileStore` 的任何查询接口都是不存在的。

这四个场景的共同点是「目录内容即状态」：任何时刻看这个目录，都能判断出「哪些上传已完成、哪些还在写」。判断依据只有两条——名字是不是点开头、名字能不能解析成 UUID——不需要读文件内容，也不需要额外的元数据文件。

这四条观察合起来给出的运维结论是：这个目录可以当成「已完成上传的清单」来用。想知道有没有半成品残留，比对「目录里的总条目数」与「`all_uuids` 的数量」即可——差值就是点开头临时名的个数。
## 一次操作里数据怎么变

下面五个场景按「正常完成、崩溃、重名、快照、统计」排列，每个场景只改变一个变量，以便看清哪一步决定了可见性。


先看一次正常完成，它是其余四个场景的基准：写、改名、可见，三步依次发生，中间没有任何一步会同时改变两个状态。
设一次上传开始。`new_update()` 执行三步：`NamedTempFile::new_in(path)` 在目录里建一个点开头的空文件；`Uuid::new_v4()` 生成标识；`path.join(uuid.to_string())` 算出落位路径。返回 `(uuid, File)`。

调用方拿到 `File` 往它写。此时目录里有一个点开头的临时文件，内容随写入增长；`all_uuids()` 看不到它——因为名字以 `.` 开头被跳过。**这一步是整条设计的核心：半成品对读取方不可见。**

写完调 `persist()`。改名成功后目录里多了一个纯 UUID 名的文件，临时名消失。`all_uuids()` 立刻能看到它；`get_update(uuid)` 也能打开它。

再考虑崩溃：写到一半进程被杀。点开头的临时文件留在目录里——`tempfile` 的 `Drop` 清理没机会执行。此后 `all_uuids()` 依然跳过它，所以它不会被当成一个可用的更新文件；但它**占着磁盘空间**，并且这份模块里没有任何代码去清理它。

再看 `new_update_with_uuid(uuid)` 的重复调用：若同名文件已经存在，写完 `persist` 会覆盖——旧文件内容被新内容替换，而调用方可能以为自己在写一个新文件。

最后看 `snapshot`：把某个已落位的文件复制到 `dst/updates/updates_files/<uuid>`。源目录是扁平的、目标是分层的；复制是「读一份、写一份」，不是移动，所以源文件仍在原地。


再补一个「目录增长」的视角：每完成一次上传，目录里多一个 UUID 文件；`compute_total_size` 会遍历所有 UUID 累加大小，`snapshot` 只复制被点名的那个。于是这个目录是一个只增不减的集合，其规模由调用方的清理策略决定，模块本身不提供「过期删除」——`delete(uuid)` 是唯一的删除入口，需要调用方知道要删哪个。
## 关键取舍

还有一条与 `snapshot` 有关的边界：它复制的路径是 `self.path.join(uuid.to_string())`，而 `get_update` 打开的是同一个路径。若某个 UUID 的文件已被 `delete` 删掉，`snapshot` 会在 `std::fs::copy` 处失败——它不区分「文件不存在」与「复制失败」，两者都以 `IoError` 返回。

- **临时名 + 改名，而不是直接写目标路径。** 目录里要么没有、要么完整；代价是崩溃后会留下点开头的残留，本模块不清理。
- **UUID 作为文件名。** 无需额外的名字分配与冲突处理；代价是目录清单不可读，只能靠 `all_uuids` 枚举。
- **点开头即「未完成」。** 用文件系统的命名约定编码状态；代价是任何以点开头的合法文件都会被永久忽略。
- **`new_update_with_uuid` 不检查重名。** 允许调用方指定标识；代价是覆盖旧文件而无声。
- **错误原样透传。** 四类错误各有变体但不加工；代价是调用方要自己判断「文件不存在」与「目录不可读」的区别。

## 边界与常见误解
- **`flush` 不影响可见性。** 刷盘让数据进临时文件，改名才让文件进入 `all_uuids`。
- **`all_uuids` 每次都重读目录。** 没有内存索引，因此不存在缓存失效问题。

- **`persist` 之后临时文件才「变成」正式文件，不是复制。** 它是同一份数据改名，不产生第二份。
- **`all_uuids` 跳过点开头名字，不跳过「解析失败的名字」。** 后者会变成一个 `Err` 元素而不是被忽略。
- **`compute_total_size` 会吞掉单个文件的大小读取失败。** 它的和是「可读部分之和」，不是「全部文件之和」。
- **`UPDATE_FILES_PATH` 属于快照目录结构，不属于 `FileStore` 目录。** 源侧是扁平的。
- **本模块不清理残留临时文件。** 崩溃后留下的点开头文件会一直占着空间，需要外部清理。
- **删除不通过临时文件机制。** `delete` 直接 `remove_file` 目标路径，没有「先改名再删」的两段过程。
- **`new_update` 生成的是 v4 随机 UUID。** 写入端只用一种版本，读取端接受任何能解析成 UUID 的字符串。
- **`snapshot` 不做存在性检查。** 目标 UUID 不存在时，失败发生在复制那一步并返回 `IoError`。

- **`FileStore` 不知道自己是哪个库的更新目录。** 它只认目录与 UUID，库的归属由调用方在外面维护。
## 源码落点
- **`Uuid::from_str` 接受的不只是 v4。** 任何能解析成 `Uuid` 的字符串都会被当成合法条目，包括 v1/v5 等其他版本的字符串形式。
- **`get_update` 返回的是 `StdFile`，不是 `File`。** 读路径拿到的是一个已打开的标准文件句柄，没有「临时名/目标名」这一对概念。
- **`snapshot` 是复制而非移动。** 源文件留在原地，快照目录里多一份副本；两份内容不共享存储。
- **删除不通过临时文件机制。** `delete` 直接 `remove_file` 目标路径，没有「先改名再删」的两段过程。
- **`new_update` 生成的 UUID 是 v4（随机）。** 与本模块支持的任意版本解析形成对照：写入端只用 v4，读取端接受任何版本。
- **`File::from_parts` 允许从外部拼回一个 `File`。** 即「临时文件 + 目标路径」的组合可以由调用方自行提供，不限于 `new_update` 生成的那一对。

- [错误类型与路径常量](/D:/opensource-repos/search/meilisearch/crates/file-store/src/lib.rs#L8-L32)：四个错误变体、三个 `#[error(transparent)]` 与 `UPDATE_FILES_PATH`。
- [目录句柄与两次建文件](/D:/opensource-repos/search/meilisearch/crates/file-store/src/lib.rs#L33-L63)：`create_dir_all` 的幂等性、`new_update` 的三步、`new_update_with_uuid` 的重复风险。
- [按 UUID 取文件](/D:/opensource-repos/search/meilisearch/crates/file-store/src/lib.rs#L65-L82)：`get_update` 的先记日志再返回、`update_path` 的「路径可能不存在」注释。
- [快照复制](/D:/opensource-repos/search/meilisearch/crates/file-store/src/lib.rs#L84-L95)：源扁平到目标分层的复制与 `create_dir_all`。
- [统计、删除与枚举](/D:/opensource-repos/search/meilisearch/crates/file-store/src/lib.rs#L97-L139)：`unwrap_or_default` 的容错口径、`delete` 的日志、`all_uuids` 的「点开头跳过」与逐元素 `Result`。
- [`File` 的写入与落位](/D:/opensource-repos/search/meilisearch/crates/file-store/src/lib.rs#L141-L168)：两个字段、`from_parts`/`into_parts`、`persist` 与 `Write` 实现。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/file-store/src/lib.rs`，本页所有符号的出处。
- [`tempfile` crate 的 `NamedTempFile` 文档](https://docs.rs/tempfile/latest/tempfile/struct.NamedTempFile.html)：本页只用它确认「临时文件在 `Drop` 时自动删除、`persist` 是改名落位」这两条语义，不引用其平台差异细节。

## 与主核 / AI 的关系

这是「用文件系统命名约定表达状态」的一个极简例子：临时名代表未完成、纯 UUID 名代表已完成、点开头代表对读取方不可见。三条约定合起来让「目录里有什么」直接回答了「有哪些可用的更新文件」，不需要额外的状态表。需要记住的边界是：崩溃残留不会被本模块清理、`new_update_with_uuid` 会静默覆盖同名文件、以及总量统计用的是「可读部分之和」而不是全部文件之和。
