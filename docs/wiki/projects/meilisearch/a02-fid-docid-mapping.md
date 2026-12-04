---
project: meilisearch
feature: fid-docid-mapping
title: 字段号与文档号三级映射
page_type: feature
schema_version: 1
refs:
  - path: crates/milli/src/fields_ids_map.rs
    symbols: [FieldsIdsMap, next_id, nested_ids, MutFieldIdMapper]
  - path: crates/milli/src/external_documents_ids.rs
    symbols: [ExternalDocumentsIds, DocumentOperation, DocumentOperationKind]
  - path: crates/milli/src/documents/mod.rs
    symbols: [DocumentsBatchIndex, obkv_to_object, DOCUMENTS_BATCH_INDEX_KEY]
---
## 一句话职责

一次检索要跨三级 id 才能落地：用户给的外部主键 → 内部 `DocumentId`（u32），字段名 → `FieldId`(u16)→ 批次内的临时字段号，三张映射表各管一段。

## 机制是什么

三级映射各有一个类型：

1. **外部主键到内部文档号**：`ExternalDocumentsIds(Database<'static, Str, BEU32>)`。键是用户写的字符串主键，值是 `DocumentId`（u32）。它自己不存停用表也不存软删表，全部合并到一个库里——注释在 `is_empty` 上还留着旧设计的痕迹：「Returns `true` if hard and soft external documents lists are empty.」。
2. **字段名到字段号**：`FieldsIdsMap`，三个字段 `names_ids: BTreeMap<String, FieldId>`、`ids_names: BTreeMap<FieldId, String>`、`next_id: Option<FieldId>`。双向映射加一个分配游标。
3. **批次内字段号**：`DocumentsBatchIndex(pub BiHashMap<FieldId, String>)`，一次文档写入在内存／临时文件里用的局部编号，用 `bimap` 保证双向。它被序列化成 obkv 的一个特殊条目，键是 `DOCUMENTS_BATCH_INDEX_KEY = u64::MAX.to_be_bytes()`，注释说「it is the absolute last key of the list」——用最大键把索引放在最后，读侧顺序扫到末尾就知道映射在哪。

三者语义不同，混用会出错：`FieldsIdsMap` 是**索引级持久**的，`DocumentsBatchIndex` 是**批次级临时**的，`ExternalDocumentsIds` 是**跨批次持久**的。写入时先建批次映射，落库时归一到索引映射。

## 怎么实现的

`FieldsIdsMap::insert` 是分配器的核心：

```rust
match self.names_ids.get(name) {
    Some(id) => Some(*id),
    None => {
        let id = self.next_id?;
        self.next_id = id.checked_add(1);
        self.names_ids.insert(name.to_owned(), id);
        self.ids_names.insert(id, name.to_owned());
        Some(id)
    }
}
```

两个细节值得注意：返回值是 `Option<FieldId>`，`FieldId = u16`，`next_id` 走到 `u16::MAX` 后 `checked_add(1)` 返回 `None`，于是 `insert` 返回 `None` 表示「字段号用尽」——上层 `PrimaryKey::new_or_insert` 把它翻译成 `UserError::AttributeLimitReached`。**字段数上限是类型宽度，不是配置项**，而且一旦用尽只能重建索引，因为老的 `next_id` 已持久化在 `main` 库的 `fields-ids-map` 键里。

`nested_ids` 用 B 树区间做「子树查询」：

```rust
self.names_ids
    .range(name.to_string()..)
    .take_while(|(key, _)| key.starts_with(name))
    .filter(|(key, _)| crate::is_faceted_by(key, name))
    .map(|(_name, id)| *id)
```

`range(name..)` 从 `name` 起、`take_while(starts_with)` 截断——这是把 B 树的有序性直接当成分层字段的前缀索引，`is_faceted_by` 再排除 `name` 恰好是别人前缀的误命中（例如 `a` 与 `ab`）。代价是每次都要走一次区间迭代，好处是没有额外的层级索引结构。

`ExternalDocumentsIds::apply` 处理的是**操作序列**：

```rust
for DocumentOperation { external_id, internal_id, kind } in operations {
    match kind {
        DocumentOperationKind::Create => { self.0.put(wtxn, &external_id, &internal_id)?; }
        DocumentOperationKind::Delete => {
            if !self.0.delete(wtxn, &external_id)? {
                panic!("Attempting to delete a non-existing document")
            }
        }
    }
}
```

注释把契约写明：「If the list contains multiple operations on the same external id, then the result is unspecified.」并且在 `# Panics` 段列出两条：删不存在的、建已存在的。也就是说**这一层不做幂等**，幂等由上层（批次合并与文档操作归并）保证。删除走 `panic!` 而不是返回错误，是把「不该发生」当成不变量违反处理。

`DocumentsBatchIndex::insert` 则相反，它是惰性分配：

```rust
None => {
    let field_id = self.0.len() as FieldId;
    self.0.insert(field_id, field.to_string());
    field_id
}
```

批次内字段号 = 当前映射长度，简单且密集，因此批次内的字段号是「遇到顺序」而非字典序——与索引级的 `FieldsIdsMap` 分配顺序可以完全不同。落库时 `obkv_to_object` 用批次映射把 obkv 字段号翻译回字段名，再用索引映射翻成正式字段号。

## 关键取舍

**源码事实：** `FieldsIdsMap` 的三个字段（`names_ids` / `ids_names` / `next_id`）与 `insert` 里的 `self.next_id = id.checked_add(1)` 共同实现 u16 字段号的单调分配，`AttributeLimitReached` 是耗尽后的用户错误；`nested_ids` 用 `range(name..)` 加 `take_while(starts_with)` 做前缀区间；`ExternalDocumentsIds::apply` 对「删不存在」「建已存在」直接 `panic!` 并在文档里声明同 id 多操作「result is unspecified」；`DocumentsBatchIndex` 用 `self.0.len() as FieldId` 做批次局部编号，`DOCUMENTS_BATCH_INDEX_KEY = u64::MAX.to_be_bytes()` 把它钉在 obkv 末尾。

**架构推论：** 双向 `BTreeMap` 让「名字查号」与「号查名」都是 O(log n)，且天然有序便于遍历输出；代价是两次插入与内存双份占用，`FieldsIdsMap` 因此随索引常驻。

**架构推论：** 批次映射独立于索引映射，让一次导入可以在不知道最终字段号的情况下先做局部编码（甚至先落到临时文件），只把「合并后新增的字段」抬到索引级；代价是同一份文档在批次视图与索引视图里的字段号可能不同，任何漏翻一次的地方都会读错字段。

**架构推论：** 外部主键表不做幂等、出错即 panic，是把检查成本推给上层的选择——上层已有批次归并，能保证一个 batch 内同 id 只留一条。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 层把「关系 → 属性 → 类型」的三级元数据放在系统表里，可由 SQL 查询、受 WAL 与事务保护、可在线演进；这里的字段映射是 `main` 库里的一段 JSON，外部主键表是一张裸 LMDB 库，两者都没有任何可查询的目录视图，字段号耗尽或映射损坏时只能靠 `meilitool` 级别的离线工具处理。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/milli/src/fields_ids_map.rs` | `FieldsIdsMap` | 字段名与 u16 字段号的双向映射 |
| `crates/milli/src/fields_ids_map.rs` | `next_id` | 单调分配游标，耗尽即返回 None |
| `crates/milli/src/fields_ids_map.rs` | `nested_ids` | 用 B 树区间取某字段的全部嵌套子字段 |
| `crates/milli/src/fields_ids_map.rs` | `MutFieldIdMapper` | 可写映射接口，供主键推断时补登字段 |
| `crates/milli/src/external_documents_ids.rs` | `ExternalDocumentsIds` | 外部主键到内部文档号的表 |
| `crates/milli/src/external_documents_ids.rs` | `DocumentOperation` / `DocumentOperationKind` | 建/删两类操作的批量应用 |
| `crates/milli/src/documents/mod.rs` | `DocumentsBatchIndex` | 批次内字段号的双向临时映射 |
| `crates/milli/src/documents/mod.rs` | `obkv_to_object` | 从 obkv 还原 JSON 对象 |
| `crates/milli/src/documents/mod.rs` | `DOCUMENTS_BATCH_INDEX_KEY` | 批次映射在 obkv 里的固定末位键 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 文档：主键与文档 id](https://www.meilisearch.com/docs/learn/core_concepts/documents)
- [bimap：Rust 双向映射库](https://docs.rs/bimap/latest/bimap/)
- [heed：LMDB 的 Rust 封装](https://github.com/meilisearch/heed)

## 与主核 / AI 的关系

主核（`engine/db/`）与这里面对的是同一个老问题：**用户标识与内部序号必须分层，而且分层后的映射本身也要能被扫描与校验**。

**「外部主键到内部文档号」对应主核 catalog 里的表与元组标识映射。** 主核走 PostgreSQL 风格的双层 id（`oid` 与物理元组号），映射在系统表里受事务保护；这里的 `ExternalDocumentsIds` 直接拿字符串当 LMDB 键，优点是省一次间接，缺点是没有目录视图可查「这个 id 属于哪个批次」。

**「字段号 u16 耗尽」对应主核的属性号管理。** 主核把属性登记在 catalog 表里，属性号耗尽是一个可以报错并回滚的事务结局；这里的 `checked_add(1)` 让耗尽变成一次返回 `None`，上层翻译成 `AttributeLimitReached`，但已经分配的号无法回收。

**「批次映射与索引映射分离」对应主核的批量加载与元组可见性。** 主核的批量加载先写堆再建索引，索引项在元组可见后才算有效；这里的批次映射是「局部命名空间」，落库才归一到索引命名空间，思路同构。

**「同一外部 id 多次操作结果未定义」对应主核的约束检查。** 主核会用唯一约束在写入时拒绝重复键；这里把责任交给上层批次归并，等于用一条隐式不变量替代一条显式约束。

对 agent 工程最直接的五条启示：其一，**id 分层要写清楚哪一层持久、哪一层临时**，否则跨层漏翻就是静默错字段；其二，**分配器的耗尽路径必须显式**（`Option` 比溢出更好，但更好的是可回收）；其三，**用有序容器的区间查询代替额外层级索引**，前缀语义可以直接长在 B 树上；其四，**把「不该发生」写成 panic 之前，先确认上层真的兜住了**；其五，**映射表要能被审计**，一张裸 KV 表在故障时几乎无法人工核。
