---
project: tantivy
feature: segment-layout
title: 索引即不可变 Segment 集合
page_type: feature
schema_version: 1
refs:
  - path: src/index/segment_component.rs
    symbols: [SegmentComponent, Postings, Positions, FastFields, FieldNorms, Delete]
  - path: src/index/index_meta.rs
    symbols: [SegmentMeta, IndexMeta, IndexSettings, DeleteMeta, SegmentMetaInventory]
  - path: src/indexer/segment_updater.rs
    symbols: [save_metas, SegmentUpdater]
---
## 一句话职责

把一个 tantivy 索引定义为「一组互不重叠的不可变段 + 一份记录段清单的 meta.json」，并规定每段各组件文件的命名与提交协议。

## 机制是什么

**tantivy 的索引不是一棵可原地更新的树，而是一个段清单。** ARCHITECTURE.md 原文：「A tantivy index is a collection of smaller independent immutable segments. Each segment contains its own independent set of data structures.」段由 UUID 标识，段内所有文档用 `[0, max_doc)` 的紧凑 DocId 表达，DocId 就是入库顺序。紧凑 DocId 空间是后续一切压缩手段的前提，ARCHITECTURE.md 明说：「Having such a compact `DocId` space is key to the compression of our data structures.」

**一个段被切成 8 类组件。** `SegmentComponent` 的变体与文件扩展名一一对应：`Postings` 对应 `idx`、`Positions` 对应 `pos`、`FastFields` 对应 `fast`、`FieldNorms` 对应 `fieldnorm`、`Terms` 对应 `term`、`Store` 对应 `store`、`TempStore` 对应 `temp`、`Delete` 对应 `del`，外加 `Custom(String)` 让自定义插件自带扩展名。文件名格式是「segment-id . ext」。

**删除文件独一份地带 opstamp。** 删除组件的相对路径是 `segment_id . commit_opstamp . del`。ARCHITECTURE.md 解释了原因：同一时刻可能存在多于一个 alive bitset 文件（不同提交点各一份），所以必须把 opstamp 写进文件名才能让它们并存。删除语义也在 `Delete` 变体的注释里写明：「(It was representing deleted docs but changed to represent alive docs from v0.17)」——文件里存的是「谁还活着」，不是「谁被删了」。

**meta.json 是唯一的权威清单。** `IndexMeta` 的注释原文：「This object is serialized on disk in the `meta.json` file. It keeps information about the searchable segments, the index `docstamp`, the schema」。字段为 `index_settings`、`persisted_custom_extensions`、`segments: Vec<SegmentMeta>`、`schema`、`opstamp`、`payload`。其中 `payload` 的注释刻意点明：「Upon commit, clients can optionally add a small `String` payload to their commit to help identify this commit. This payload is entirely unused by tantivy.」即给客户端对齐自己的提交日志用，引擎自身不读。

**`persisted_custom_extensions` 是插件文件的生命线。** 注释说它是「the single source of truth for which custom plugins the index requires: garbage collection keeps their files, and the writer/merger fails closed if an owning plugin is not registered」；老索引反序列化成空 vec，等价于「只有内建插件」。

**段元信息是被跟踪对象，不是普通结构体。** `SegmentMeta` 外层是 `TrackedObject<InnerSegmentMeta>`，由 `SegmentMetaInventory` 统一登记；`DeleteMeta` 只有 `num_deleted_docs` 与 `opstamp` 两个字段，`num_deleted_docs()` 在 `deletes` 为 `None` 时返回 0。`include_temp_doc_store` 是 `Arc<AtomicBool>`，`untrack_temp_docstore()` 把它置 false，等于告诉垃圾回收「这个段的临时 docstore 可以删」——生命周期靠引用计数与标志位，不靠显式删除调用。

## 怎么实现的

**路径拼装在 `SegmentMeta::relative_path` 里集中完成。** 先取 `self.id().uuid_string()`，再按组件追加 `.idx` / `.pos` / `.term` / `.store` / `.store.temp` / `.fast` / `.fieldnorm`；删除组件特殊：`format!(".{}.del", self.delete_opstamp().unwrap_or(0))`。没有删除提交点时用 0 兜底，因此历史删除文件不会因为「不知道 opstamp」被误认。

**读写都经过 Directory 抽象。** `Segment` 只持有 `Index` 与 `SegmentMeta`，`open_read` / `open_write` 把 `relative_path` 得到的相对路径转给 `index.directory()`。于是「段布局」与「文件在 mmap 还是 RAM」彻底解耦，换 `RamDirectory` 或自定义目录都不用改段格式。

**提交是「先刷段文件，再原子换清单」。** 真正写清单的是 `SegmentUpdater::save_metas`：它先取已提交段的元信息，**按 `max_doc` 降序排序**，再构造 `IndexMeta` 调自由函数 `save_metas`。排序那段注释交代了很具体的背景：多线程搜索按段扇出，段按文档数降序能让大段先被调度；注释还提到作者遇到过「静态大索引摊在 5 块 SSD、用 `UnionDirectory` 把 5 个盘的段拼成 meta.json」的用例，为了让吞吐最优才做了这层「lasagna」。

**原子写入是两层保险。** 自由函数 `save_metas` 先 `serde_json::to_vec_pretty`、补一个换行、过一遍 fail_point 注入点，然后 `directory.sync_directory()` 刷目录项，再 `directory.atomic_write` 替换 meta.json。顺序注定了崩溃窗口的性质：先 sync 再替换，才不会留下「指向尚未落盘文件的清单」。

**读取是 atomic_read 加反序列化再登记。** `Index` 侧按 `META_FILEPATH` 做 `atomic_read`，先把 JSON 读成 `UntrackedIndexMeta`，再 `track(&inventory)` 把每个 `InnerSegmentMeta` 变成 `TrackedObject`。这样「刚从磁盘读出来的段」也计入存活，垃圾回收不会把正在用的文件删掉。

**组件是插件化的。** `SegmentComponent::Custom(String)` 与 `IndexMeta::persisted_custom_extensions` 配对，段的文件集合 = 内建组件 + 持久化扩展。`SegmentWriter` 也按插件顺序序列化（倒排、fast field、store、自定义），`SegmentMeta::untrack_temp_docstore` 只在 temp store 被正式 store 取代后调用。

## 关键取舍

**源码事实：** `src/index/segment_component.rs` 的每个枚举变体都带职责注释，`Store` 是「Accessing a document from the store is relatively slow, as it requires to decompress the entire block it belongs to」；`src/index/index_meta.rs` 的 `relative_path` 对删除组件用 `unwrap_or(0)` 兜底，`payload` 声明「entirely unused by tantivy」；`src/indexer/segment_updater.rs` 的 `save_metas` 里 `sync_directory()` 先于 `atomic_write`，且 `committed_segment_metas.sort_by_key(|m| std::cmp::Reverse(m.max_doc()))`。

**架构推论：** 「段不可变 + 清单原子替换」把并发控制从行级锁换成换指针：读侧只要抓住自己那份段清单快照，就完全不受写侧影响。

**架构推论：** 把 opstamp 编进删除文件名，让同一段的多个删除状态天然并存，省掉了版本字段与原地更新。

**架构推论：** 段元信息走 `TrackedObject` 加 inventory，是把 Rust 的所有权模型显式搬到文件生命周期上：文件存亡由「还有没有人持有 SegmentMeta」决定。

**而有一处主核明显更强：清单的自我描述与可审计性。** 主核 `engine/db/` 的 catalog 是可用 SQL 查的目录（表、索引、依赖关系都在系统目录里，改动有事务保护）；tantivy 的 `meta.json` 只是一个 JSON 文件，没有格式版本号、没有 schema 变更历史、也没有「谁引用了这个段」的可查询视图——inventory 的引用关系只活在进程内存里。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/index/segment_component.rs` | `SegmentComponent` | 8 类段组件与扩展名的枚举 |
| `src/index/segment_component.rs` | `Postings` / `Positions` / `Terms` | 倒排、位置、词典三类检索组件 |
| `src/index/segment_component.rs` | `FastFields` / `FieldNorms` | 列存与单字节 fieldnorm |
| `src/index/segment_component.rs` | `Delete` | alive bitset（带 opstamp 命名） |
| `src/index/index_meta.rs` | `SegmentMeta` | 单段元信息（被 TrackedObject 跟踪） |
| `src/index/index_meta.rs` | `IndexMeta` | meta.json 的完整结构与序列化 |
| `src/index/index_meta.rs` | `IndexSettings` | 索引级设置（docstore 压缩、排序等） |
| `src/index/index_meta.rs` | `DeleteMeta` | 删除计数与删除 opstamp |
| `src/index/index_meta.rs` | `SegmentMetaInventory` | 段存活登记表 |
| `src/indexer/segment_updater.rs` | `save_metas` | 排序 + sync 目录 + 原子替换清单 |
| `src/indexer/segment_updater.rs` | `SegmentUpdater` | 单线程消费段更新队列的驱动器 |

## 参考

- [tantivy 仓库的 ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)
- [tantivy 源码：src/index/segment_component.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/index/segment_component.rs)
- [tantivy 源码：src/index/index_meta.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/index/index_meta.rs)
- [Lucene 的段与提交点设计](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/package-summary.html)
- [PostgreSQL 系统目录文档](https://www.postgresql.org/docs/current/catalogs.html)

## 与主核 / AI 的关系

tantivy 的段清单与主核 `engine/db/` 的 catalog 回答的是同一个问题——「这次查询该读哪些文件」——但一个用 JSON 快照，一个用系统目录加事务。

**其一，段清单 vs catalog。** `IndexMeta` 对应主核 catalog 里的表/索引条目；主核改动要过 WAL 与两阶段提交，tantivy 靠 `atomic_write` 的 rename 语义。前者可回滚，后者只能「要么旧要么新」。

**其二，alive bitset vs 行级删除标记。** tantivy 把删除做成段外的一份位图，配合 opstamp 命名并存；主核 `engine/db/` 走 MVCC，用 xid 与快照判断可见性，删除是写一条新版本而不是改位图。位图方案的读路径更便宜，但必须靠合并才能真正回收空间。

**其三，`TrackedObject` inventory vs 引用计数式表缓存。** 主核用 buffer pool 的 pin/unpin 管页，tantivy 用 inventory 管段元信息；两者都是「还有人引用就不回收」，但主核的面是页级、tantivy 的面是段级。

**其四，`persisted_custom_extensions` vs `pg_extension`。** 两者都记录「这个库依赖哪些扩展」，但主核/PostgreSQL 侧可以 SQL 查询并做依赖拓扑，tantivy 只在打开失败时 fail closed。

**其五，组件文件 vs 表空间。** 段的 8 类组件是「一个段的多种表现」，映射到主核是多张物理文件；主核没有把「同一逻辑单元的多种物理表现」做成枚举，而是交给存储层自行组织。

对 agent 工程的 5 条启示：其一，**清单要有格式版本号**，`meta.json` 缺这一项让跨版本诊断只能靠猜；其二，**崩溃窗口的顺序要写进注释**，`sync_directory` 先于 `atomic_write` 这种细节别人看不出来；其三，**文件命名里带上定序信息**（opstamp）比维护一份映射表更抗并发；其四，**清单排序可以是性能决策**，但要在注释里留下理由，否则后人会当噪声删掉；其五，**给客户端留一个引擎不解释的 payload 字段**，能让上层把索引提交与自己的日志对齐。
