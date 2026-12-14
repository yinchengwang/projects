---
project: meilisearch
feature: external-internal-docid-mapping
title: 文档 ID 的外部到内部映射：业务主键怎么压成 u32 位图下标
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/external_documents_ids.rs
    symbols: [ExternalDocumentsIds, DocumentOperation, DocumentOperationKind, get, apply, to_hash_map]
  - path: crates/milli/src/update/available_ids.rs
    symbols: [AvailableIds, new, next]
  - path: crates/milli/src/update/index_documents/transform.rs
    symbols: [available_documents_ids, new_external_documents_ids_builder, replaced_documents_ids, DocumentLimitReached]
  - path: crates/milli/src/update/index_documents/typed_chunk.rs
    symbols: [DocumentOperation, write_typed_chunk_into_index, put_documents_ids]
  - path: crates/milli/src/index.rs
    symbols: [Index, DOCUMENTS_IDS_KEY, documents_ids, put_documents_ids, external_documents_ids]
  - path: crates/milli/src/lib.rs
    symbols: [DocumentId, BEU32]
---

# 文档 ID 的外部到内部映射：业务主键怎么压成 u32 位图下标

## 先讲个场景

你调用 meilisearch 的批量写入接口，丢进去一批 JSON，每篇都带一个业务主键：`{"id":"SKU-2024-001","title":"..."}`。搜索返回的命中里，`id` 还是那个字符串，但引擎内部从来不用这串字符参与检索。倒排表里的文档号是一个紧凑的 `u32`，位图用它当下标，行存数据库用它当键——如果每篇文档都背着 "SKU-2024-001" 这样的字符串走遍全链路，倒排压缩、RoaringBitmap、按位求交集这些手段全部失效。

于是 milli 在写入口做了一次翻译：外部 ID（字符串）通过一张映射表换成内部 ID（u32），之后所有数据结构只用内部 ID。你再写一次同样主键的文档，引擎不会分配新号，而是复用旧号、走更新路径；你删除一篇，映射项被移除，内部号进入「可用 ID」池等待复用。这套机制解释了三个常见疑问：为什么重复主键是更新而不是新增、为什么删了文档后位图里不会再有它、以及为什么文档数量有上限。

这一页讲的就是这张映射表：`ExternalDocumentsIds` 如何把字符串主键映射到 `u32`、`AvailableIds` 怎么分配与回收内部号、以及一次写入里「查映射→决定新增还是更新→写回映射与位图」的完整链路。

## 一句话职责

`ExternalDocumentsIds` 是一张 LMDB 数据库（`Str → BEU32`），把业务主键字符串映射到内部 `DocumentId(u32)`；写入时用 `get` 查已有映射、查不到就从 `AvailableIds`（「0..max 中的空洞 + max+1 起的新号」）取一个新号，`apply` 把 Create/Delete 操作写回映射，同时更新主文档位图 `documents_ids`——内部号既是行存数据库的键，也是所有倒排位图的下标。

## 机制是什么

### 它解决什么

**第一，把变长业务键换成定长整数。** 外部 ID 是任意字符串，长度不定，无法当位图下标；内部 ID 是 `u32`，紧凑、定长、可直接做位运算。`ExternalDocumentsIds` 包一层 `Database<'static, Str, BEU32>`，键是字符串、值是大端 u32；一次 `get(rtxn, external_id)` 就把业务主键翻译成内部号。所有倒排库（`word_docids` 等）存的 RoaringBitmap 里装的都是这个 u32，位图压缩与交集运算才成立。

**第二，保证主键唯一与更新语义。** `transform.rs` 里处理每篇文档时，先查 `new_external_documents_ids_builder`（本次批次的增量映射），再查持久化的 `external_documents_ids`。查到旧号就复用它、把旧号记进 `replaced_documents_ids`，走更新路径；查不到才从 `available_documents_ids.next()` 取新号。同一主键在批次里出现两次，第二次会命中 builder 里的条目、复用同一个号——这就是「重复主键走更新而不是新增」。

**第三，回收删除留下的号。** 删除文档时，`typed_chunk.rs` 往 `operations` 里压一个 `DocumentOperationKind::Delete`，`apply` 把映射项从 LMDB 删掉；同时 `docids.remove(docid)` 把它从主位图移除。下次写入时 `AvailableIds::new(&documents_ids)` 会算出 `0..max` 之间所有不在位图里的空洞，优先复用它们——所以删除后的内部号会被重用，位图保持紧凑。

<figure class="wiki-viz" data-viz="meilisearch-external-internal-docid-mapping-struct" data-kind="struct-layout" data-title="外部文档 ID 字符串与内部 u32 的两张映射表布局"></figure>

### 它为什么值得单独讲

这条映射是 milli 全部倒排与位图的前提。往上是用户写的 JSON 主键，往下是 `documents` 行存库、`word_docids` 倒排库、`documents_ids` 主位图——它们全部用内部号寻址。理解这层翻译，才能明白为什么「命中结果能还原出原始主键」需要一次反查（`to_hash_map` 或迭代 `documents` 库），以及为什么文档上限由 `u32` 与 `DocumentLimitReached` 决定。

### 它不解决什么

- **不保存反向映射的独立结构。** 映射只存「外部→内部」，没有「内部→外部」的数据库；要反查得迭代映射库（`to_hash_map`）或从 obkv 文档里读主键字段。
- **不保证内部号稳定跨删除。** 删除后号进空洞池会被复用，同一主键重新写入可能拿到不同内部号。
- **不处理并发冲突。** `apply` 遇到「删不存在的文档」会 `panic!`，遇到同一外部 ID 的多个操作「结果未定义」——调用方要保证操作列表干净。
- **不限制外部 ID 长度。** 映射键是任意字符串，长度限制来自分词/字段层，不在这张表里。

### 上下游是谁

- **上游**：`transform.rs` 处理文档批次，构建 `new_external_documents_ids_builder` 与 `available_documents_ids`；`typed_chunk.rs` 汇总 `operations`。
- **下游**：`apply` 写映射库，`put_documents_ids` 写主位图；`documents` 库以内部号为键存 OBKV 行。
- **邻居**：`index.rs` 的 `external_documents_ids()` 暴露映射供动态搜索规则等模块查号；搜索命中后靠它把内部号翻译回业务主键。

## 数据结构长什么样

### ExternalDocumentsIds 是一张 LMDB 数据库

`pub struct ExternalDocumentsIds(Database<'static, Str, BEU32>)` 是一个 newtype，包着 heed 的 LMDB 数据库句柄。`Str` 是键编码（外部主键字符串），`BEU32` 是值编码（大端 u32，即内部号）。`get(rtxn, external_id)` 做一次 LMDB 点查返回 `Option<DocumentId>`；`iter(rtxn)` 返回 `RoIter<Str, BEU32>` 顺序迭代；`to_hash_map` 把整张表读成 `HashMap<String, DocumentId>`（仅用于调试）。

`apply(wtxn, operations)` 接收一批 `DocumentOperation { external_id, internal_id, kind }`：Create 分支 `self.0.put(wtxn, &external_id, &internal_id)`，Delete 分支 `self.0.delete(wtxn, &external_id)`，删不到就 `panic!("Attempting to delete a non-existing document")`。注释明确：同一外部 ID 出现多个操作时结果未定义——这是调用方的责任。

### DocumentId 是 u32，位图直接拿它当下标

`crates/milli/src/lib.rs` 里 `pub type DocumentId = u32`。主文档集合 `documents_ids` 是一份 RoaringBitmap（存在 `main` 库的 `DOCUMENTS_IDS_KEY = "documents-ids"`），记录当前所有存活内部号。倒排库里的位图也是同一套号：`word_docids` 的值是按字段分开的 RoaringBitmap，`documents_ids` 与它们求交集就得到「某词在某字段的命中文档」。内部号紧凑直接决定位图压缩率——号越密，Roaring 的容器越省。

### AvailableIds 先填空洞再往后发新号

`AvailableIds::new(docids: &RoaringBitmap)` 的构造很讲究：取 `docids.max()` 当 `last_id`，造一个 `0..last_id` 的位图、`-= docids` 得到空洞集合，然后把「空洞迭代器」与「`last_id+1 ..= u32::MAX` 的范围迭代器」链起来。没有文档时（`max() == None`）直接从 `0..=u32::MAX` 开始。`next()` 就是 `self.iter.next()`——先吐出所有空洞号，再吐单调递增的新号。这保证删掉的内部号被优先复用，位图不会无限增长。

### 写入批次里的三个临时结构

`transform.rs` 的 `Transform` 结构持有：`available_documents_ids: AvailableIds`（号源）、`replaced_documents_ids: RoaringBitmap`（本次被更新的旧号）、`new_external_documents_ids_builder: FxHashMap<SmartString, u64>`（本次批次新增/更新的外部→内部映射）。注意 builder 的值是 `u64` 而非 `DocumentId`，写进 FST 时再转成 u32——这是 historic 实现细节，读者不要以为映射本身是 64 位。

### DocumentOperation 连接映射与位图

`DocumentOperation { external_id, internal_id, kind }` 是映射变更的最小单元，`kind` 是 `Create` 或 `Delete`。`typed_chunk.rs` 在写 OBKV 行时同步生成这些操作：OBKV 非空就 `Create`（`docids.insert`），空了就 `Delete`（`docids.remove`）；最后统一 `external_documents_docids.apply(wtxn, operations)` 与 `index.put_documents_ids(wtxn, &docids)`——两张表在同一次事务里一起变。

### 主位图与倒排位图共用一套编号

`documents_ids` 存在 `main` 库的 `DOCUMENTS_IDS_KEY = "documents-ids"`，是一份 RoaringBitmap。它不是唯一一份位图：`word_docids`、`word_prefix_docids`、`word_pair_proximity_docids` 等倒排库的值也都是 RoaringBitmap，里面装的同样是内部 `DocumentId`。查询「某词在某字段的命中」时，引擎取该词的倒排位图与 `documents_ids` 求交，交集里的每个 u32 既是行存库 `documents` 的键，也是位图下标。这就是为什么内部号必须紧凑：号越密，Roaring 的容器越少、压缩率越高，交集运算越快。

`Index::put_documents_ids` 与 `Index::documents_ids` 是这对位图的写读入口。写路径在 `typed_chunk.rs` 末尾调用前者把更新后的 `docids` 落盘，搜索路径在构造 search context 时用后者拿到当前存活集合。删除文档之所以能「立刻从结果消失」，不是因为倒排被重写，而是因为这份主位图不再含它的号——所有倒排交集自然把它滤掉。

### 映射库为什么用 LMDB 而不是内存 HashMap

外部主键可能成千上万，若把整张映射表放内存，启动时要全量加载、占用随文档数线性增长。LMDB 是内存映射的持久化 KV，`get(rtxn, external_id)` 走 B-tree 点查、页由操作系统按需换入，查号的成本落在毫秒级且内存可控。`to_hash_map()` 会把整张表读成 `HashMap`——代码注释明确说它只是「debug 用的 helper」，不在搜索热路径上。这与「把业务键压成整数、检索走位图」的整体取向一致：热路径只碰紧凑整数，变长字符串留在持久化 KV 里按需查。

<figure class="wiki-viz" data-viz="meilisearch-external-internal-docid-mapping-steps" data-kind="step-machine" data-title="插入一条文档时查映射分配内部 ID 的步骤"></figure>

## 怎么实现的

### 第一步：批次开始时准备号源

`Transform::new` 从 `index.documents_ids(rtxn)` 拿当前主位图，构造 `AvailableIds::new(&documents_ids)`，同时初始化空的 `replaced_documents_ids` 与 `new_external_documents_ids_builder`。号源一旦建好，整个批次就按「先填空洞、再发新号」的顺序发号，不会重复。

### 第二步：每篇文档先查增量映射

处理一篇文档时，代码 `match self.new_external_documents_ids_builder.entry(external_id.into())`：`HEntry::Occupied` 说明本批次已经处理过这个主键，直接复用号；`HEntry::Vacant` 才去查持久化映射。先查增量表这一步很关键——它让同批次内重复主键走同一条路径，不产生第二个号。

### 第三步：查持久化映射，分新增与更新

增量表没有时，`external_documents_ids.get(wtxn, entry.key())` 查 LMDB。查到旧号：`self.replaced_documents_ids.insert(docid)` 把旧号标记为「被替换」，并记录 `original_docid`；查不到：`available_documents_ids.next()` 取新号，取不到（位图满了）就返回 `UserError::DocumentLimitReached`。查到的号 `entry.insert(docid as u64)` 写进增量表供后续复用。

### 第四步：内容相同就跳过整篇

拿到 `original_docid` 后，代码从 `index.documents` 读旧 OBKV，与新构造的 `obkv_buffer` 逐字节比较。若完全相等，`replaced_documents_ids.remove(original_docid)`（撤销替换标记）、`new_external_documents_ids_builder.remove(external_id)`（撤销映射变更）、`skip_insertion = true`——这次写入被完全跳过。这是一个重要优化：重复提交内容相同的文档不产生任何索引变更，也不会因「更新」而重算倒排。

### 第五步：内容不同走 merge 路径

若 OBKV 不同，代码按 `IndexDocumentsMethod`（ReplaceDocuments 或 UpdateDocuments）构造 `deladd_operation`，把旧文档与新文档挂到同一个内部号下，交给后续的 del/add 合并流程。这里内部号保持不变——更新一篇文档不换号，只是把该号对应的内容换掉，倒排靠 del/add 位图求差集来更新。

### 第六步：写回映射与主位图

`typed_chunk.rs` 处理完一批后，把累积的 `operations` 交给 `external_documents_docids.apply(wtxn, operations)`：Create 写映射项、Delete 删映射项。同时 `index.put_documents_ids(wtxn, &docids)` 把更新后的主位图写回 `DOCUMENTS_IDS_KEY`。两张表在同一个 LMDB 写事务里更新——要么都变、要么都不变，不会出现「映射有了但位图没有」的中间态。

### 第七步：删除的完整链路

删除一篇文档时，`transform.rs` 有独立的删除路径：`replaced_documents_ids` 或显式删除操作把内部号从 `docids` 移除；`typed_chunk.rs` 生成 `DocumentOperationKind::Delete`，`apply` 把外部→内部映射项删掉。此后 `get(rtxn, external_id)` 返回 `None`，同一主键再写入被当成新文档，`AvailableIds` 会把这个号当空洞优先复用。搜索侧的 `documents_ids` 位图已经不含它，所有倒排位图与该位图求交时自然把它滤掉——已删文档不会残留在结果里。

### 第八步：Internal ID 怎么回到业务主键

搜索命中给出的是内部号 `DocumentId`，要展示给用户得还原外部主键。映射库只存「外部→内部」，没有反向表；代码有两条路：`to_hash_map(rtxn)` 迭代整张映射库建反查表（调试用），或从 `documents` 库以内部号为键读出 OBKV、从里的主键字段取原始字符串。动态搜索规则模块里 `external_documents_ids().get(rtxn, id)` 则是正向用法——把规则里写的外部 ID 翻译成内部号。

### 第九步：上限与失败模式

`AvailableIds` 的空洞池用尽后会一直发 `last_id+1..` 的新号，直到 `u32::MAX`；`next()` 返回 `None` 时 `transform.rs` 抛 `UserError::DocumentLimitReached`。因为 `DocumentId = u32`，单索引文档上限就是 2^32 个——实际受内存与位图成本限制远低于此。另一个失败模式是 `apply` 的 panic：删除不存在的外部 ID 会触发「Attempting to delete a non-existing document」，调用方必须先确认文档存在。

### 第十步：为什么不直接存「下一个号」

既然要发号，为什么不存一个单调递增计数器？因为删除后要复用空洞、位图才能保持紧凑。`AvailableIds` 每次从当前 `documents_ids` 重算空洞集合，天然反映最新删除状态；若用计数器，删除留下的号就永久浪费，位图越来越稀疏，RoaringBitmap 压缩率下降。代价是每次批次开始要扫一遍位图算空洞——对 Roaring 来说这是一次容器遍历，成本可接受。

<figure class="wiki-viz" data-viz="meilisearch-external-internal-docid-mapping-flow" data-kind="flow-chart" data-title="删除文档时映射项与主位图同时变更的分支"></figure>

## 一次操作里数据怎么变

假设初始位图 `documents_ids = {0, 1, 3}`（内部号 2 曾被删），映射库有 `"a"→0, "b"→1, "c"→3`：

1. **批次开始**：`AvailableIds::new({0,1,3})` 算出空洞 `{2}`，后面接 `4..=u32::MAX`。
2. **写入 "c"（已存在）**：增量表无，查 LMDB 得 3，`replaced_documents_ids.insert(3)`，`original_docid = Some(3)`。读旧 OBKV 与新内容比较——若相同就跳过；这里假设不同，走 merge，内部号仍是 3。
3. **写入 "d"（新主键）**：查 LMDB 得 `None`，`available_documents_ids.next()` 返回空洞号 2，写进增量表 `"d"→2`。
4. **写入 "d" 第二次**：命中增量表 `Occupied`，直接复用 2，不产生新号——同批次重复主键走更新。
5. **写回**：`operations` 含 `"c"→3 (Create)`、`"d"→2 (Create)`，`apply` 写映射库；`docids` 加入 2、保留 3，`put_documents_ids` 写回 `{0,1,2,3}`。映射库现在有 `"a"→0,"b"→1,"c"→3,"d"→2`。
6. **删除 "b"**：查映射得 1，`docids.remove(1)`，`operations` 压 `"b"→Delete`，`apply` 删映射项。位图变 `{0,2,3}`，映射库没有 "b"。
7. **再写 "e"**：新批次 `AvailableIds::new({0,2,3})` 算出空洞 `{1}`，"e" 拿到号 1。删除 "b" 留下的号被复用，位图保持 `{0,1,2,3}` 紧凑。

应用层感知不到这层串行，只看到任务依次完成。

整条链路里，字符串主键只出现在 LMDB 映射键与 OBKV 文档内容里；倒排、位图、行存键全程用 u32。搜索命中内部号后，要展示主键得反查映射或读 OBKV——这是「压成整数」换来的必要代价。

补充一个批次内的细节。若同一主键在批次里第一次写入时内容相同被跳过，`new_external_documents_ids_builder.remove(external_id)` 会把它的映射变更撤销；第二次再写同样的内容仍然跳过，不会留下「映射改了但文档没写」的不一致。只有当内容真的变化时，增量表里的条目才保留到最终写回。这解释了为什么「幂等导入」在 milli 里是安全的：重复提交相同数据既不产生新文档，也不改写映射。

再看并发维度。批次内的号分配由 `AvailableIds` 这个迭代器独占，天然串行、不会发重号；跨批次的并发导入由 `index-scheduler` 串行化任务（这是另一页的主题），所以映射库不会同时被两个写事务修改。`apply` 的 panic 与「同外部 ID 多操作结果未定义」这两条约束，正是建立在「调用方保证操作列表干净」的前提上——上层任务调度承担了这层责任。

## 关键取舍

**映射表查一次 vs 全链路背字符串。** 多一次 LMDB 点查换来倒排位图压缩与按位运算的高效，这是搜索库的典型取舍：写入与解析多花一点，检索热路径省很多。主核 `engine/db/` 的主键是变长键值、B-tree 定位，不追求位图下标这种极致压缩。

**复用空洞 vs 单调发号。** `AvailableIds` 优先复用删除留下的号，位图紧凑、压缩率高，代价是每次批次要重算空洞、内部号跨删除不稳定。单调计数器简单但浪费号、位图渐稀。

**单表外部→内部 vs 双向映射。** 只存一个方向省空间，反查要迭代或读 OBKV；若存双向表，反查 O(1) 但每次写入要维护两份、事务复杂度翻倍。milli 选择单向，把反查成本放到「展示结果」这条非热路径。

**同事务更新映射与位图 vs 分步。** 两张表在同一 LMDB 写事务里变，保证一致性；代价是写入路径必须把映射操作与位图变更攒到一起提交，不能各写各的。

## 边界与常见误解

- **以为内部号就是业务主键的数字部分**：不是。内部号由 `AvailableIds` 分配，与主键内容无关；"SKU-100" 的内部号可能是 2。
- **以为重复主键会新增文档**：不会。增量表与 LMDB 两道查询复用同一内部号，内容相同甚至整篇跳过。
- **以为删除后内部号永久作废**：不是。`AvailableIds` 把空洞号优先复用，同一主键重新写入可能拿到不同内部号。
- **以为有「内部→外部」的独立数据库**：没有。映射只存 `Str→BEU32`，反查要 `to_hash_map` 迭代或读 OBKV 文档。
- **以为删不存在的文档会返回错误**：会 panic。`apply` 的 Delete 分支删不到就 `panic!("Attempting to delete a non-existing document")`。
- **以为文档上限由字符串长度决定**：不是。`DocumentId = u32`，上限来自 `AvailableIds.next()` 耗尽时抛的 `DocumentLimitReached`。
- **以为映射里的值是 64 位**：不是。LMDB 映射值是 `BEU32`；`new_external_documents_ids_builder` 的 `u64` 只是批次内临时类型，写 FST 时转回 u32。
- **以为一次批次只查一次映射库**：每篇文档先查批次增量表（挡住同批次重复主键），查不到才查 LMDB；两道查询缺一不可。
- **以为删除会把倒排位图里的号抹掉**：不会。删除只改映射库与主位图 `documents_ids`，倒排位图原样保留；检索时靠与 `documents_ids` 求交把已删号滤掉。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/external_documents_ids.rs` | `ExternalDocumentsIds` / `get` / `apply` | `Str→BEU32` 映射库，查号与 Create/Delete 写回 |
| `crates/milli/src/update/available_ids.rs` | `AvailableIds` / `new` / `next` | 先填空洞再发新号的分配器 |
| `crates/milli/src/update/index_documents/transform.rs` | `new_external_documents_ids_builder` / `replaced_documents_ids` | 查映射决定新增/更新，内容相同跳过 |
| `crates/milli/src/update/index_documents/typed_chunk.rs` | `DocumentOperation` / `put_documents_ids` | 写 OBKV 时同步生成映射操作与位图变更 |
| `crates/milli/src/index.rs` | `Index` / `DOCUMENTS_IDS_KEY` / `documents_ids` | 主位图的读写与外部映射的访问入口 |
| `crates/milli/src/lib.rs` | `DocumentId` / `BEU32` | 内部号类型与 LMDB 值编码 |

## 参考

- [meilisearch 官方仓库](https://github.com/meilisearch/meilisearch)：milli 引擎的全部源码，本页符号出处。
- [meilisearch 的架构文档](https://github.com/meilisearch/meilisearch/blob/main/docs/learn/what_is_meilisearch.md)：文档、任务与索引的整体数据流。
- [RoaringBitmap 论文与实现](https://github.com/RoaringBitmap/CRoaring)：紧凑位图为什么依赖稠密整数下标。
- [heed（LMDB 的 Rust 封装）文档](https://docs.rs/heed/latest/heed/)：`Database<Str, BEU32>` 的键值编码语义。

## 与主核 / AI 的关系

主核 `engine/db/` 的主键是变长键值、经 B-tree 定位，行槽按页管理；milli 把业务主键翻译成 u32 后，所有检索结构都能用位图与紧凑整数，把「写入时多查一次映射」换成「检索时极致压缩」。两者都是「外部标识→内部定位」的翻译层，只是内部定位的形态不同。

对 agent 工程的启示有三条。其一，**把变长标识压成定长整数是检索性能的前提**：agent 设计搜索结构时，先想清楚内部寻址用什么，再让外部主键在入口处翻译。其二，**删除要连映射一起清**：只从位图删、忘了删映射，主键就会被当成已存在而走更新路径， resurrect 幽灵文档。其三，**失败要显式而非静默**：`apply` 删不存在的文档直接 panic，让错误在源头暴露——agent 生成的删除逻辑必须前置存在性检查，不能依赖底层「温柔地忽略」。
