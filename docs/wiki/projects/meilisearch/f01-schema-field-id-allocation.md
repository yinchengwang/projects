---
project: meilisearch
feature: schema-field-id-allocation
title: Schema 与字段 ID 分配：milli 把字段名压成 u16 的那一层
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/fields_ids_map.rs
    symbols: [FieldsIdsMap, insert, remove, nested_ids, next_id, MutFieldIdMapper]
  - path: crates/milli/src/fields_ids_map/global.rs
    symbols: [GlobalFieldsIdsMap, LocalFieldsIdsMap, id_or_insert, id_with_metadata_or_insert]
  - path: crates/milli/src/fields_ids_map/metadata.rs
    symbols: [Metadata, MetadataBuilder, FieldIdMapWithMetadata, PatternMatch, metadata_for_field, is_faceted]
  - path: crates/milli/src/lib.rs
    symbols: [FieldId, is_faceted_by]
  - path: crates/milli/src/documents/mod.rs
    symbols: [DocumentsBatchIndex, obkv_to_object, FieldIdMapper]
  - path: crates/milli/src/update/new/extract/searchable/extract_word_docids.rs
    symbols: [run_extraction, should_tokenize, id_with_metadata_or_insert, AttributeLimitReached]
  - path: crates/milli/src/update/index_documents/extract/extract_docid_word_positions.rs
    symbols: [extract_docid_word_positions, searchable_fields_changed, tokens_from_document]
  - path: crates/milli/src/error.rs
    symbols: [FieldIdMapMissingEntry, FieldIdMappingMissingEntry]
---

# Schema 与字段 ID 分配：milli 把字段名压成 u16 的那一层

## 先讲个场景

你往 meilisearch 的索引里灌了一批文档，字段名叫 `doggo`、`doggo.name`、`doggo.breed.name`、`description`。过几天业务调整，你删掉了 `doggo.name` 这个字段——所有文档里都不再写它。再过一周，你又把它加回来，以为它会重新拿回原来的编号。但如果你直接打开索引的 `fields_ids_map`，会发现 `doggo.name` 拿到的不是旧编号，而是一个全新的、更大的数字。

这不是 bug，而是 `FieldsIdsMap::insert` 的刻意设计：新字段的编号来自 `next_id`，而 `remove` 只从两张 BTreeMap 里删条目，**从不回退 `next_id`**。源码里的单元测试把这个行为钉得很死——`title` 起初是 1，删掉再插回来变成 3，而 `id` 仍是 0、`description` 仍是 2。删除留下的编号成了永久空洞。

更让人意外的是第二件事：`doggo` 派生的 `nested_ids("doggo")` 返回的顺序是 `[1, 4, 2]`，既不是插入顺序也不是数字顺序，而是 BTreeMap 按字符串字典序排出来的 `doggo`、`doggo.breed.name`、`doggo.name`。第三件事是编号的上限：`FieldId` 是 `u16`，`next_id` 用 `checked_add(1)` 递增，一旦达到上限，`insert` 就返回 `None`，上层把它转成 `AttributeLimitReached`——一个索引最多只能有 65,536 个字段，且这个数字不是配置，是类型决定的。

这一页讲的就是这层映射：字段名怎么变成 `u16`，为什么删了不复用，嵌套字段怎么按字符串前缀聚在一起，以及这层映射如何被元数据、倒排抽取和 OBKV 回读同时依赖。

## 一句话职责

`FieldsIdsMap` 用两张 `BTreeMap`（名字→编号、编号→名字）加一个只增不减的 `next_id` 把字段名压成 `u16`；`GlobalFieldsIdsMap` 在批量索引时用「本地缓存 + 全局 RwLock」把新字段的分配收敛到一处；`FieldIdMapWithMetadata` 再给每个编号挂上一份 `Metadata`，让可搜索、可过滤、可排序这些能力也都按编号查。所有倒排键、位置键、OBKV 行都以 `FieldId` 为前缀，字段名只存在于这张映射里。

## 机制是什么

### 它解决什么

**第一，把长字符串从每条索引键里赶出去。** `word_docids` 的键是词加字段号，位置索引的键是 `(DocId, FieldId)`，facet 数据库的键里带 `FieldId`。如果这些键都写字段名字符串，同一个 `"description"` 会在每条 posting 里重复出现。`FieldId = u16` 让每条键只多两个字节，而且编码固定为 `BEU16`（`FieldIdCodec = BEU16`），排序与前缀扫描都很便宜。

<figure class="wiki-viz" data-viz="meilisearch-schema-field-id-allocation-layout" data-kind="struct-layout" data-title="FieldsIdsMap 的两张 BTreeMap 与只增不减的 next_id 布局"></figure>

**第二，让「字段能力」也能按编号查。** `FieldIdMapWithMetadata` 在 `FieldsIdsMap` 外面套了一层 `metadata: BTreeMap<FieldId, Metadata>`。`Metadata` 是一个 11 字段的 `Copy` 结构：可搜索性带权重、exact、sortable、distinct、asc_desc、geo、geo_json、displayed、localized rule id、filterable rule id、sort_by。它是 `MetadataBuilder` 按字段名匹配 settings 里的各种模式规则算出来的，一旦算出就按编号存——查询期只拿 `FieldId` 就能判断「这个字段能不能搜、能不能过滤」。

**第三，给批量索引提供并发安全的分配入口。** `GlobalFieldsIdsMap` 持有一个 `&RwLock<FieldIdMapWithMetadata>` 和一个 `LocalFieldsIdsMap`。多个 indexing thread 各自在本地缓存里查名字，查不到才以读锁再查全局，仍查不到才拿写锁插入。这样绝大多数查找是纯本地的，只有真正的新字段才进临界区，而且同一个名字在全局表里只会拿到一个编号。

### 它不解决什么

- **不回收编号。** `remove` 后 `next_id` 不动，空洞永久存在。这是为了避免旧 posting 里残留的编号被新字段复用后出现「串字段」的灾难性错误。
- **不阻止字段超过 u16 上限。** `insert` 返回 `Option`，到上限时给 `None`；`FieldsIdsMap` 自己不报错，由调用方决定怎么处理（`extract_word_docids` 转成 `UserError::AttributeLimitReached`）。
- **不把元数据按编号持久化。** `metadata` 是从 settings（可搜索字段、过滤规则、排序字段等）现场构建的，换设置重建时 `MetadataBuilder` 会按新规则重算每个字段的 `Metadata`。
- **不统一批处理里的编号。** `DocumentsBatchIndex` 是另一个独立的 `BiHashMap<FieldId, String>`，`insert` 用 `self.0.len() as FieldId` 当编号——它不共享索引里的 `next_id`，只是一次文档批次的临时映射。

### 上下游是谁

- **上游**：`Settings` 里的 `searchable_attributes`、`filterable_attributes`、`sortable_attributes`、`distinct_attribute`、`localized_attributes`、`displayed_attributes` 与排序规则，被 `MetadataBuilder::from_index` 读出来，构造成每个字段的 `Metadata`。
- **下游**：`extract_word_docids` 用 `id_with_metadata_or_insert` 拿到 `(FieldId, Metadata)` 决定是否分词、写哪份倒排；`extract_docid_word_positions` 把 `(DocId, FieldId)` 当 sorter 键；`obkv_to_object` / `obkv_to_json` 用编号反查名字，把行式存储还原成 JSON。
- **邻居**：`DocumentsBatchIndex` 在文档导入阶段做批次内的名字↔编号双向映射；`ExternalDocumentsIds` 做外部主键到内部 `DocId` 的映射，与字段号是两条正交的编号线。

## 数据结构长什么样

### FieldsIdsMap：三字段、两本账

```rust
pub struct FieldsIdsMap {
    names_ids: BTreeMap<String, FieldId>,
    ids_names: BTreeMap<FieldId, String>,
    next_id: Option<FieldId>,
}
```

两个方向各一本账，都是 `BTreeMap` 而不是 `HashMap`——这一点直接决定了 `nested_ids` 的前缀扫描与 `iter()` 的编号序遍历。字段名可以在 `names_ids` 里按字典序 range 扫描，编号可以在 `ids_names` 里按键升序枚举。`next_id` 是 `Option<FieldId>` 而非裸 `u16`，因为到上限后要靠 `None` 表达「再也分不出新号了」。`new()` 把它设成 `Some(0)`。

`insert` 的逻辑只有两层：名字已存在就返回旧编号；否则 `let id = self.next_id?`，随后 `self.next_id = id.checked_add(1)`，再把名字和编号分别插进两本账。注意 `?` 直接把 `None` 传给调用方—— reaching 上限时连一本账都不会改。

<figure class="wiki-viz" data-viz="meilisearch-schema-field-id-allocation-machine" data-kind="step-machine" data-title="insert 与 remove 怎样让字段编号只增不减：删除后再插入拿到新号"></figure>

### remove 只删两本账，不碰 next_id

`remove(name)` 先从 `names_ids` 移除，拿到旧编号后再 `ids_names.remove_entry(&id)`。整段没有 `next_id` 的赋值。所以单元测试里 `title` 起初拿 1，删掉后再插拿 3：因为 `description` 在这期间又从 `next_id` 拿了 2。空洞 1 永远不会被重新分配。

这条纪律是正确性的底线：旧 posting 的键里写死了 `(词, FieldId=1)`，如果新字段后来也拿到 1，一次搜索就会把新字段的词当成旧字段的候选返回。宁可浪费编号，也不能复用。

### nested_ids：按字符串前缀，不是按数字

`nested_ids(name)` 先 `self.names_ids.range(name.to_string()..)` 从名字本身开始取一个范围，再 `take_while(|(key, _)| key.starts_with(name))` 只保留前缀匹配的名字，最后用 `crate::is_faceted_by(key, name)` 过滤。因为底层是 `BTreeMap<String, _>`，遍历顺序是字典序，所以 `doggo` 的嵌套编号按 `doggo`、`doggo.breed.name`、`doggo.name` 排成 `[1, 4, 2]`——数字上完全不单调。

`is_faceted_by` 的语义是「字段本身等于 facet，或以 `facet.` 开头」。所以 `doggolution` 虽然字符串上也 `starts_with("doggo")`，但会被这一步过滤掉，单元测试里它确实没出现在结果中。

### FieldId = u16，上限是类型给的

`crates/milli/src/lib.rs` 里 `pub type FieldId = u16`。`next_id = id.checked_add(1)` 在 `id = 65535` 时得到 `None`，此后所有新字段的 `insert` 都返回 `None`。错误枚举里有 `FieldIdMapMissingEntry { field_id, process }`、`FieldidsWeightsMapMissingEntry { key: FieldId }`、`FieldIdMappingMissingEntry { key: FieldId }` 三种对应不同读取场景的缺失错误——注意它们都只是「查不到编号」，而「分不出编号」是另一条错误路径 `UserError::AttributeLimitReached`。

### GlobalFieldsIdsMap：本地缓存 + 全局 RwLock

`GlobalFieldsIdsMap<'indexing>` 只有两个字段：`global: &'indexing RwLock<FieldIdMapWithMetadata>` 和 `local: LocalFieldsIdsMap`。后者自己持三张 `BTreeMap`（名字→编号、编号→名字、编号→Metadata），在 `new()` 时从全局表深拷贝一份。

`id_with_metadata_or_insert` 走三级查找：先查本地缓存；未命中则拿读锁查全局，命中就把结果灌进本地；仍未命中才拿写锁，再次确认后 `global.insert(name)`，然后同时更新本地。写锁内「再次确认」是必需的——两个线程可能同时走到写锁前，第一个线程插入后第二个必须看到它，否则同一个名字会拿到两个编号。`name()` 与 `metadata()` 也遵循同样的「本地未命中则读全局并回填」模式。

### FieldIdMapWithMetadata：编号 → 能力

`FieldIdMapWithMetadata` 包住 `FieldsIdsMap`、一个 `MetadataBuilder` 和 `metadata: BTreeMap<FieldId, Metadata>`。`insert` 先让内层的 `FieldsIdsMap` 分配编号，再 `self.builder.metadata_for_field(name)` 算出能力快照按编号存进去。

`MetadataBuilder::from_index` 从索引 main 库读十项设置：用户定义的可搜索字段、exact 字段、filterable 规则、sortable 字段、localized 规则、distinct 字段、criteria 里的 `Asc`/`Desc`、displayed 字段、sort_facet_values_by。`metadata_for_field` 先查保留字段（向量、geo、geojson），命中就返回一份特殊能力表——例如向量字段的 `searchable`、`sortable`、`distinct`、`asc_desc` 全是 `NoMatch`——否则按各模式的匹配结果组装。匹配结果是 `PatternMatch` 三态：`Match`、`Parent`、`NoMatch`，其中 `Parent` 表示「这个字段本身不是，但它的某个子字段是」。

### 倒排键里的 FieldId

`extract_docid_word_positions` 把内部文档号写成 4 字节大端，紧跟着写 2 字节大端的 `field_id`，塞进 `docid_word_positions_sorter`。最终 sorter 序列化后的形态是 `key: (DocId, FieldId)`，`value: KV<DelAdd, KV<u16, String>>`——即位置号到词的映射，并区分删除与新增。所以一个字段编号变了，这一整份中间数据都要重算。

`extract_word_docids` 侧用 `should_tokenize` 闭包拿 `(field_id, pattern_match)`，其中 `id_with_metadata_or_insert` 返回 `None` 就转成 `UserError::AttributeLimitReached`。值得注意的是，当字段不是 `PatternMatch::Match` 时，代码把它当成 `Parent` 而不是跳过，源码注释写明这是历史遗留：为了填满 field_id_map，仍要遍历所有字段。

<figure class="wiki-viz" data-viz="meilisearch-schema-field-id-allocation-diff" data-kind="state-diff" data-title="字段可搜索属性切换前后，由 FieldId 前缀的索引键集合如何变化"></figure>

## 怎么实现的

### 第一步：从零开始分配

`FieldsIdsMap::new()` 造三张空表，`next_id = Some(0)`。第一次 `insert("id")` 取到 0，`next_id` 变成 1；第二次 `insert("title")` 取到 1，变成 2；第三次 `insert("description")` 取到 2，变成 3。重复插入同一个名字不会推进 `next_id`——`names_ids.get(name)` 命中就直接返回旧编号。这套逻辑让「同一字段在多个文档里出现」不会膨胀编号空间：编号是按名字集合的大小增长，不是按文档出现次数增长。

### 第二步：删除制造永久空洞

`remove("title")` 从两本账里各删一条，`next_id` 仍是 3。此时 `insert("title")` 走到 `next_id?` 拿 3，`next_id` 变成 4。编号 1 从此无人使用。源码测试明确断言 `map.name(4) == None`、删后再插得到 3、`iter()` 按 `(0,"id")`、`(2,"description")`、`(3,"title")` 顺序产出——空洞在迭代结果里也是可见的，不会有人把它填回去。

### 第三步：到上限时返回 None 而不是 panic

`insert` 的签名是 `Option<FieldId>`，不是 `FieldId`。`let id = self.next_id?` 这一句在 `next_id = None` 时直接返回 `None`，两本账保持原样。`checked_add(1)` 保证 `u16::MAX + 1` 不会溢出成 0——那会让新字段拿到 0，与最早的字段撞号。调用方必须自己处理 `None`：新流水线里的 `should_tokenize` 把它转成用户错误，告诉调用方字段数超了。

### 第四步：嵌套字段各自拿号，但按字符串前缀聚合

`insert("doggo")` 得 1、`insert("doggo.name")` 得 2、`insert("doggo.breed.name")` 得 4、`insert("description")` 得 5。`nested_ids("doggo")` 不会按 1、2、4 的数字序返回，而是在 `names_ids` 这个字符串 BTreeMap 上从 `"doggo"` 开始 range 扫描，得到字典序的 `"doggo"`、`"doggo.breed.name"`、`"doggo.name"`，映射到 `[1, 4, 2]`。字符串前缀 `doggo.` 后面的部分按字节比较，`.` 的编码小于字母，所以 `breed` 排在 `name` 前面。`doggolution` 虽以 `doggo` 开头，但 `is_faceted_by` 要求「相等或以点号加前缀」，因此被过滤。

### 第五步：为字段挂上能力快照

`FieldIdMapWithMetadata::new(existing_fields_ids_map, builder)` 遍历已有字段的 `(id, name)`，逐个 `builder.metadata_for_field(name)`，收集成 `metadata: BTreeMap<FieldId, Metadata>`。`Metadata` 是 `Copy` 的，读一次就复制一份；`GlobalFieldsIdsMap::LocalFieldsIdsMap` 在构造时 `global.iter_id_metadata().collect()` 把这份快照也拷进本地。

这份设计的关键在于：**能力按名字算一次，之后全按编号查**。改 settings 时 `MetadataBuilder` 按新规则重算，编号不变而能力变了——这正是「改 searchable attributes 要重索引，但字段编号不动」的原因。

### 第六步：并发分配用读锁快路径

`GlobalFieldsIdsMap::id_with_metadata_or_insert` 的三级查找里，第一级是纯本地 BTreeMap 查询，无锁；第二级是读锁查全局；第三级才是写锁插入。绝大多数字段在第一次出现后就进了本地缓存，后续每个线程查自己的本地表即可。写锁内的二次检查防止同名重复分配——这是典型的双重检查锁定，只是锁的粒度落在整个 `RwLock<FieldIdMapWithMetadata>` 上。

### 第七步：查询期按编号反查能力

搜索时要知道「这个字段可不可搜、权重多少」，`Index::searchable_fields_and_weights(txn, fields_ids_map)` 先把字段名转成 `FieldId`，取不到就返回 `FieldIdMapMissingEntry::FieldName` 错误（带 `process: "searchable_fields_and_weights"`），好让运维能从错误里看出是哪条读取路径出的问题。查到之后再按编号取 `Metadata::searchable` 的权重。类似的路径还有 `distinct`、`sort`、`facet search`——它们都从 `FieldsIdsMap` 出发，而不是重新解析字段名模式。

### 第八步：抽取倒排时按编号写键

`extract_word_docids` 对每个字段名调 `id_with_metadata_or_insert`，拿到的 `FieldId` 直接进 sorter 键；`extract_docid_word_positions` 把 `field_id.to_be_bytes()` 追加到文档号之后，得到 `(DocId, FieldId)` 的中间键。由于 `FieldIdCodec = BEU16`，facet 数据库里的编号编码同样是大端两字节。整条抽取链路里字段名只出现在最外层，一旦编号确定，后续所有中间数据都只认编号。

### 第九步：重索引判定按编号比能力

`searchable_fields_changed(obkv, settings_diff)` 遍历文档的 OBKV，对每个 `(field_id, field_bytes)` 从 `settings_diff.new.fields_ids_map` 取 `metadata`，再与旧设置比较。如果可搜索属性没变，`extract_docid_word_positions` 直接 `continue`，跳过这份文档的搜索索引重算。所以「改了 display 字段」不需要重抽倒排，而「改了 searchable 字段」会把所有文档重新过一遍 tokenizer。判定发生在编号层，不做字符串比较。

### 第十步：回读文档时把编号翻译回名字

`obkv_to_object(obkv, index)` 与 `obkv_to_json(all_fields, fields_ids_map, doc)` 遍历 OBKV 里的 `FieldId`，用 `fields_ids_map.name(field_id)` 取回名字。取不到时返回 `FieldIdMapMissingEntry::FieldId { field_id, process: "obkv_to_object" }`。dump 与 meilitool 这类工具会先 `fields_ids_map.iter().map(|(id, _)| id).collect()` 拿到全部编号，再逐字段回读——所以删除字段后遗留的旧 OBKV 行如果编号不在映射里，回读会明确报错而不是静默丢数据。

### 第十一步：批次映射是另一套编号

`DocumentsBatchIndex(pub BiHashMap<FieldId, String>)` 的 `insert` 用 `self.0.len() as FieldId` 当新编号，靠 `bimap` 保证双向唯一。它不读索引里的 `next_id`，也不做空洞保留——批次是短命的，只需在一次导入内自洽。读完就通过 `transform` 阶段映射到索引的持久 `FieldsIdsMap` 上。把这两套编号混为一谈，就会误以为「字段删了再插应该拿回旧号」。

### 第十二步：保留字段走特殊能力表

`MetadataBuilder::has_reserved_field_metadata` 依次检查向量、`_geo`、`_geojson`。向量字段的能力表几乎全关，只保留 `displayed`；geo 字段的 `searchable`、`distinct`、`asc_desc` 全关，`sortable` 与过滤规则照常匹配，并且 `geo: Match`；geojson 字段额外要求 filterable 才启用。这些特殊字段仍然占 `FieldsIdsMap` 的编号，只是 `Metadata` 不从普通规则算——所以 `_vectors` 也会推进 `next_id`。

## 一次操作里数据怎么变

拿一次「加字段 → 改设置 → 删字段 → 再加回来」的序列，看映射与索引键怎么变：

1. **初始**：`names_ids = {}`，`ids_names = {}`，`next_id = Some(0)`。
2. **插入 `title`**：`title → 1`（假设 `id` 已占 0），`next_id = 2`。`MetadataBuilder` 算出 `Metadata { searchable: (Match, weight=0), displayed: Match, ... }`，按编号 1 存进 `metadata`。
3. **抽取倒排**：`should_tokenize("title")` 拿到 `(1, Match)`，写入的 posting 键里带字段号 1；位置 sorter 的键是 `(DocId=42, FieldId=1)`，大端编码为 4 字节文档号加 2 字节 `00 01`。
4. **把 `title` 从 searchable 列表移除**：编号不变，`Metadata::searchable` 变成 `(NoMatch, None)`。`searchable_fields_changed` 发现字段 1 的能力变了，于是重新抽取；词 `hello` 从字段 1 的 posting 中删除，但 OBKV 行与文档号完全不动。
5. **删掉 `title` 字段**：两本账各删一条，`next_id` 仍是 2（或更大）。旧 posting 里字段号 1 的残留键成为孤儿，靠删除流程的 DelAdd 标记清掉。
6. **再加回 `title`**：拿到新编号 3，`next_id = 4`。此时 `nested_ids`、`searchable_fields_ids`、facet 数据库全部按新编号工作；旧编号 1 的空洞永久保留。

再看 `GlobalFieldsIdsMap` 在并发抽取里的行为。两个 indexing thread 同时遇到一个新字段 `author`：线程 A 查本地缓存未命中，拿读锁查全局也未命中，于是拿写锁再次确认后 `global.insert("author")` 拿到编号 4，并把 `(author, 4, Metadata)` 灌进自己的本地表。线程 B 几乎同时查本地未命中、读全局时可能看到也可能没看到 4——若没看到就也走到写锁，但写锁内的二次检查会发现全局已经有了，直接拿现成的 4 回填本地。两个线程最终用同一个编号写 posting，不会分叉。这就是为什么写锁内那段「再次确认」不能省：它把「乐观查找」的竞态关在了锁里。

最后看 fan-out 到各数据结构时编号的形态。`word_docids` 的键里是 `FieldId` 编码后的两字节；位置 sorter 的键是 4 字节文档号加 2 字节字段号；facet 组键里的 `FieldIdCodec = BEU16` 同样是大端两字节；OBKV 行的键是字段号、值是字段字节。回读时只要给出一组编号，`obkv_to_json` 就能按 `fields_ids_map.name(id)` 把行还原成 JSON 对象。一个字段在整个生命周期里只经历一次「名字→编号」的转换，之后所有数据结构都只认这个 `u16`——这就是 meilisearch 能在倒排键上省空间、又能在删除后保持数据一致的根本原因。

整段过程里最值得记住的是：**编号是身份，名字只是入口**。字段一旦拿到编号，后续的倒排、位置、facet、OBKV 全以编号为准；改设置改变的是编号对应的 `Metadata`，不是编号本身；删字段留下空洞是为了防止旧数据被新字段误认。

<figure class="wiki-viz" data-viz="meilisearch-schema-field-id-allocation-routing" data-kind="graph-relate" data-title="FieldsIdsMap 与 Metadata、倒排抽取、OBKV 回读之间的指向关系"></figure>

## 关键取舍

**u16 紧凑 vs 字段数上限。** `FieldId = u16` 让每条 posting 只多两字节，代价是 65,536 个字段的天花板。对全文搜索来说这个上限很宽裕，但它是硬上限，且删除不复用意味着实际可用数还会缩水。

**BTreeMap vs HashMap。** 两张表都用 BTreeMap，牺牲常数级查找换来两个能力：按名字字典序做嵌套前缀扫描，按编号升序做稳定迭代。前者支撑 `nested_ids`，后者支撑 `iter()` / `ids()` / `names()` 的一维顺序——dump 工具正是靠这个顺序重建文档。

**空洞保留 vs 编号紧凑。** 删除不回退 `next_id` 会让编号越来越稀疏，但换来的是「旧 posting 永远不会被新字段误读」。在不可变段 + 批量合并的架构里，旧数据可能还活着，编号复用等于拿正确性换空间，不划算。

**本地缓存 vs 单一全局表。** `GlobalFieldsIdsMap` 让每个 indexing thread 缓存一份，查名走快路径；代价是 `LocalFieldsIdsMap` 深拷贝了三张 BTreeMap，字段多时内存冗余明显。但字段数通常远小于文档数，这个代价可以接受。

## 边界与常见误解

- **以为删了字段再加回来会拿回旧编号**：不会。`remove` 不碰 `next_id`，测试里 `title` 从 1 变 3。空洞永久保留，这是为了避免旧 posting 里的编号被新字段复用。
- **以为 `nested_ids` 按编号升序返回**：不是。它扫的是 `names_ids` 这个字符串 BTreeMap，`doggo` 的结果是 `[1, 4, 2]`，字典序而非数字序。
- **以为 `FieldsIdsMap` 与 `DocumentsBatchIndex` 共用编号**：不是。后者用 `self.0.len() as FieldId` 自己发号，只是一次导入批次内的临时双向映射；删除后长度缩短还可能重复发号，但批次短命，无碍持久索引。
- **以为 `FieldId` 上限可配置**：不是。它是 `pub type FieldId = u16` 的类型上限，`insert` 到顶返回 `None`，抽取侧转成 `AttributeLimitReached`；`checked_add(1)` 防止溢出回绕到 0 撞号。
- **以为 `Metadata` 跟着编号一起持久化**：不是。它由 `MetadataBuilder::from_index` 从 settings 现场重算，按编号缓存；改 settings 后重算，编号不变。因此「改 searchable 字段」触发重索引，但不会重排编号。
- **以为 `_vectors`、`_geo` 不占字段号**：它们照样进 `FieldsIdsMap` 并推进 `next_id`，只是 `metadata_for_field` 会给它们一份特殊能力表（向量字段几乎全关）。
- **以为查不到字段编号总会报同一个错**：不是。`FieldIdMapMissingEntry::FieldName` 用于按名字查不到的场景，`FieldId { field_id, process }` 用于按编号反查名字的场景，`process` 字段明确标出是哪条读取路径。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/fields_ids_map.rs` | `FieldsIdsMap` | 两本 BTreeMap + `next_id`；`insert` 单调发号、`remove` 留空洞、`nested_ids` 字典序前缀扫描 |
| `crates/milli/src/fields_ids_map/global.rs` | `GlobalFieldsIdsMap` | 本地缓存 + 全局 RwLock 的三级查找与双重检查插入 |
| `crates/milli/src/fields_ids_map/metadata.rs` | `FieldIdMapWithMetadata` / `MetadataBuilder` | 按编号挂 `Metadata`；从 settings 重算能力快照 |
| `crates/milli/src/lib.rs` | `FieldId` / `is_faceted_by` | `FieldId = u16` 上限；嵌套字段的前缀判定 |
| `crates/milli/src/documents/mod.rs` | `DocumentsBatchIndex` | 批次内独立的双向编号映射，与持久字段号不同源 |
| `crates/milli/src/update/new/extract/searchable/extract_word_docids.rs` | `should_tokenize` | 按名字拿 `(FieldId, Metadata)`；超限时转 `AttributeLimitReached` |
| `crates/milli/src/update/index_documents/extract/extract_docid_word_positions.rs` | `searchable_fields_changed` | 按编号比较旧新能力，决定要不要重抽倒排 |
| `crates/milli/src/error.rs` | `FieldIdMapMissingEntry` | 编号正查/反查失败的带上下文错误 |

## 参考

- [meilisearch 官方仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/fields_ids_map/` 下的字段号映射实现，本页所有符号的出处。
- [milli 源码文档](https://docs.rs/milli/latest/milli/)：`FieldsIdsMap`、`Index` 与文档抽取流水线的公开 API。
- [Meilisearch 文档：settings 与 filterable attributes](https://www.meilisearch.com/docs/learn/configuration/settings)：哪些设置变更会触发重索引，以及过滤与分面属性的语义。

## 与主核 / AI 的关系

主核 `engine/db/` 的 catalog 用名字标识列，查询 `SELECT title FROM t` 时由执行器现场解析名字到列序号；列的编号随表结构变更可以重排，因为每一行都携带自己的类型与偏移描述。milli 反过来：字段名只在写入入口出现一次，之后所有结构都以 `u16` 编号为身份，换来极紧凑的 posting 键和稳定的前缀扫描。

对 agent 工程的启示有三条。其一，**身份一旦压缩就不要复用**：删除留空洞看似浪费，实则防止不可变数据里的旧身份被新对象误认——agent 设计资源 ID 时同样要区分「可回收的句柄」与「永久的身份」。其二，**把能力快照挂在身份上**：`Metadata` 按编号缓存，改设置只重算不重排，让「配置变了」与「身份变了」成为两件正交的事，排障时能明确定位。其三，**上限要来自类型而不是配置**：`u16` 把 65,536 这个天花板写进编码格式，所有层共享同一个约束，不会出现「配置允许但编码装不下」的裂缝；代价是到顶时必须在每个入口显式处理 `None`。
