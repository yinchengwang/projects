---
project: bleve
feature: doc-id-stored
title: 文档 ID 与 Store 字段：业务标识、两路写入与回传投影
page_type: feature
schema_version: 2
refs:
  - path: document/document.go
    symbols: [Document, NewDocument, ID, SetID, AddIDField, AddField, VisitFields, StoredFieldsSize]
  - path: document/field.go
    symbols: [Field, Options, Value, ArrayPositions]
  - path: mapping/field.go
    symbols: [FieldMapping, Options, StoreField, IndexField, NewTextFieldMapping]
  - path: index_impl.go
    symbols: [indexImpl, Index, Delete, Document, ErrorEmptyID]
  - path: index/scorch/builder.go
    symbols: [Builder, executeBatchLOCKED, analyze]
  - path: index/scorch/snapshot_index.go
    symbols: [IndexSnapshot, Document, VisitDocument, segmentIndexAndLocalDocNumFromGlobal]
  - path: index/upsidedown/index_reader.go
    symbols: [IndexReader, Document, BackIndexRow, StoredRow]
---

# 文档 ID 与 Store 字段：业务标识、两路写入与回传投影

## 先讲个场景

你第一次给 Bleve 灌数据，顺手把数据库主键 `"order-20261214-001"` 作为 `Index(id, data)` 的第一个参数传进去。搜索命中后，你想把订单详情显示在页面上，却发现搜索结果里只有分数和文档号，标题、金额这些字段都不在——除非你在映射里把它们声明成 `Store: true`。你又想按 id 删掉这篇文档，发现 `Delete(id)` 只要同一个 id 就行，不需要先把文档读出来。

这两件事看似无关，其实是同一个设计：Bleve 把「用哪个标识定位一篇文档」与「回传时能看到哪些字段」拆成两个独立机制。id 是文档的身份，写入、删除、按 id 取回都围绕它；store 是字段的一个索引选项位，决定值是否另存一份供回传。倒排命中的文档号与 store 里的原文分属两套结构，搜索先靠倒排找到候选，再按字段列表回 store 取值填进结果——这就是「倒排命中后还要回 store」的完整答案。

这一页沿这条线讲清四件事：id 在 `Document` 里怎么存、怎么变成 `_id` 字段；store 位怎么从 `FieldMapping` 折进 `Options()`；一次写怎么同时进倒排与 store；以及回传阶段怎么按 `stored` 标记投影出字段集合。

## 一句话职责

`Document` 用独立的 `id string` 作为文档身份，并额外造一个 `_id` 字段进倒排与 store 以支持按 id 查回；`FieldMapping.Options()` 把 `Store` 折成 `index.StoreField` 位，与 `IndexField` 位独立，索引器据此把同一字段的值分别写进倒排和 store；搜索命中后 `IndexSnapshot.Document` 按 id 从 store 取回声明为 stored 的字段，未被声明的字段不参与回传也不参与打分。

## 机制是什么

### id 是独立字段，不是普通 Field

`document.Document` 的结构体里，`id string` 是私有字段，与 `Fields []Field`、`NestedDocuments`、`CompositeFields` 并列存放。`NewDocument(id)` 把它设进去，`ID()` 读取，`SetID()` 改写。`Index(id, data)` 的第一件事就是 `if id == "" { return ErrorEmptyID }`——空 id 直接拒绝，这是全页唯一会显式报错的边界。

但 id 不能只停留在内存结构体里：删除和按 id 回读都要在索引里定位文档。于是 `AddIDField()` 把 id 包装成一个特殊的 text 字段，字段名固定为 `_id`，选项固定为 `index.IndexField|index.StoreField`， analyzer 传 nil（走默认分析）。这一步在 scorch 的 `executeBatchLOCKED` 与 upsidedown 的写入路径里都会调用——kvstore 层写盘前先补上 `_id` 字段，id 因此成为一个既能被倒排查、又能从 store 取回的普通字段。

### Store 与 Index 是两位独立的开关

`FieldMapping.Options()` 把 `Store` 折成 `index.StoreField` 位，把 `Index` 折成 `index.IndexField` 位，两者互不影响。`NewTextFieldMapping` 默认把两者都设为 true，所以同一个文本值默认既进倒排、又进 store。也可以只开 Index（能搜不能取回），或只开 Store（能取回不能搜）。`Field` 接口的 `Options()` 把这个位集交给索引器，索引器按位决定值写往哪几路。

这里要区分「能被搜索」与「能出现在结果字段里」：倒排负责前者，store 负责后者，docvalues 又是第三路（facet 与排序用）。 store 位不参与任何打分计算——打分只读倒排里的词频与统计量。

### 一次写入走两路，命中后还要回 store

索引器消费 `Document.VisitFields()` 时，对每个 `Field` 做两件事：按 `IndexField` 位把分析后的词项写进倒排（词 → 文档号 + 词频），按 `StoreField` 位把原始值写进 store（文档号 → 字段名 + 值）。两路在同一次批写里完成，但落到不同结构。查询时倒排先给出命中的文档号，要展示原文就按 id/文档号去 store 取——这一步就是「回 store」。

`IndexSnapshot.Document(id)` 展示了完整的回读：它先用 `_id` 字段建一个 TermFieldReader 查 id，拿到全局文档号并换算出段内局部号；再用 `VisitDocument(localDocNum, ...)` 遍历该文档的 stored 值，按值的类型字节（`t`/`n`/`i`/`d`/`b`/`g`/`s`）还原成对应的 Field 加进结果 Document，同时把 `_id` 跳过、把字节数累加到 `StoredFieldsSize`。这就是「结果里只有 stored 字段」的落点。

### 删除按 id，不按字段内容

`Delete(id)` 拿到 id 后直接 `i.i.Delete(id)`，底层在 back index 里按 id 找到倒排条目并标记删除，从不读字段内容。upsidedown 的 `IndexReader.Document(id)` 也先查 `backIndexRowForDoc` 确认文档存在，再用 `NewStoredRow(...).ScanPrefixForDoc()` 的前缀迭代器把该文档的所有 StoredRow 扫出来——id 在这里是 store 行的前缀键。id 与字段内容的分工由此贯通：定位靠 id，展示靠 stored 行。

<figure class="wiki-viz" data-viz="bleve-id-doc-layout" data-kind="struct-layout" data-title="Document 里独立的 id 与 Fields、以及 _id 特殊字段的存储位置"></figure>

## 数据结构长什么样

### Document：id 与字段项分开存

| 字段 | 类型 | 作用 |
|---|---|---|
| `id` | `string`（私有） | 文档身份，`ID()`/`SetID()` 访问，删除与回读围绕它 |
| `Fields` | `[]Field` | 普通字段列表，VisitFields 遍历它们写倒排/store |
| `NestedDocuments` | `[]*Document` | 嵌套子文档，id 形如 `父id_$路径_$下标` |
| `CompositeFields` | `[]*CompositeField` | 复合字段（如 `_all`），AddField 自动分流到这里 |
| `StoredFieldsSize` | `uint64` | 回读时累加的未压缩 stored 字节数，用于 IO 统计 |

`AddField(f Field)` 对 `*CompositeField` 做类型判断，是复合字段就塞进 `CompositeFields`，否则进 `Fields`。`StoredFieldsBytes()` 返回累计字节数。这个结构说明 id 不是 Field——它是 Document 的元数据，只在 `AddIDField()` 时才被物化成一个 `_id` Field。

### Field 接口：值、选项与分析产物的封装

`document.Field` 接口的方法包括 `Name()`、`ArrayPositions()`、`Options()`、`Analyze()`、`Value()`、`NumPlainTextBytes()`、`Size()`、`EncodedFieldType()`、`AnalyzedLength()`、`AnalyzedTokenFrequencies()`。`Value()` 返回原始字节（store 写它），`Analyze()` 产生词项（倒排写它），`Options()` 给索引器指路。一个字段对象同时携带「原文」与「分析后的词」，两路写入共享同一个对象。

### Store 位在 Options 位集里的位置

`FieldMapping.Options()` 的条件或链里，`Store → StoreField`、`Index → IndexField`、`IncludeTermVectors → IncludeTermVectors`、`DocValues → DocValues`、`SkipFreqNorm → SkipFreqNorm`、`GPU → GPU`。这六位里只有 `StoreField` 决定 store 写入，`IndexField` 决定倒排写入。`NewTextFieldCustom` 等构造函数把位集固化进具体 Field 实现——之后索引器只看 `Options()`，不再回头问 mapping。

### _id 字段：固定名字与固定选项

`AddIDField()` 的实现是一行：`d.AddField(NewTextFieldCustom("_id", nil, []byte(d.ID()), index.IndexField|index.StoreField, nil))`。名字 `_id`、数组位置 nil、值等于 id 的字节、选项固定 Index+Store、analyzer nil。这意味着 id 永远可查（走 `_id` 倒排）且永远可取回（走 `_id` store 行），不受用户映射的 Dynamic 或 Store 开关影响——它是库自己插进去的系统字段。

### 两代索引的 store 落点不同，分工相同

store 的物理写法在两代后端里完全不一样，但「按文档号存字段原文」这个逻辑是一致的。scorch 把 stored 字段压进 `.zap` 段的独立区，`IndexSnapshot.Document(id)` 用 `_id` 倒排定位到段内局部号，再 `VisitDocument` 按类型字节还原字段。upsidedown 把每个 stored 字段写成一行 `StoredRow`，键里含 id、字段号、数组位置，值为 `typ|value`；`IndexReader.Document(id)` 用 back index 确认文档存在，再按 `ScanPrefixForDoc()` 前缀扫出该 id 的所有 StoredRow，`decodeFieldType` 逐行还原。

两处都刻意跳过 `_id` 自己：scorch 的回调里 `if name == "_id" { return true }`，upsidedown 的回读结果里 `_id` 也只是定位用途。这提醒我们 `_id` 是给库用的身份字段，业务回传里通常只关心用户声明的 stored 字段。另外，`StoredFieldsSize` 在 scorch 回读时按未压缩字节累加，注释明确写了「理想情况应统计压缩后的磁盘字节，等有更干净的方式再改」——这是一个已知的不精确统计，别把它当成精确的磁盘占用。

### 数组位置随字段一起进 store

`Field.ArrayPositions()` 返回中间文档与字段的下标数组，多值字段的每个值都带自己的位置。回读时 `IndexSnapshot.Document` 把 `pos` 复制进新 Field（`arrayPos := append([]uint64(nil), pos...)`），upsidedown 的 StoredRow 键里也编码了数组位置。这意味着 store 不只存「值」，还存「这个值在原文档数组里的第几个」——多值字段回传时能还原顺序，靠的就是这份位置信息。

## 怎么实现的

### 第一步：Index 入口校验 id 并造 Document

`indexImpl.Index(id, data)` 先做两个前置检查：id 为空返回 `ErrorEmptyID`，索引已关返回 `ErrorIndexClosed`。通过后才 `document.NewDocument(id)`，再 `i.m.MapDocument(doc, data)` 把字段填进 doc，最后 `i.i.Update(doc)` 交给底层索引。`IndexAdvanced(doc)` 跳过映射直接用现成的 Document，但开头同样检查 `doc.ID() == ""`。id 的校验在门面层完成，底层索引拿到的永远是非空 id。

### 第二步：映射层填字段，store 位随字段一起产出

映射层按 `FieldMapping` 造 Field 时，`fm.Options()` 已经把 Store/Index 等开关折进位集。`processString` 用 `document.NewTextFieldCustom(name, indexes, []byte(value), options, analyzer)` 造字段——options 里带 StoreField 位时，这个字段的值会被 store；不带就只有倒排。映射层不区分「这次写倒排还是写 store」，它只产出带位集的 Field，由索引器统一消费。

### 第三步：builder 补 _id 字段并分析

scorch 的 `Builder.executeBatchLOCKED` 遍历批里每个 doc，先 `doc.AddIDField()` 插 `_id`，再 `analyze(doc, nil)` 做分析，然后 `o.segPlugin.New(analysisResults)` 构建段并落盘。注意 `_id` 是在映射之后、建段之前补的——用户映射里的 `_id` 覆盖不了它，因为这是库自己在最后一步插入的系统字段。

### 第四步：索引器按位写两路

分析阶段对每个 Field 调 `Analyze()` 得到词项流，索引器按 `IndexField` 位把词项写进倒排（词 → 文档号），按 `StoreField` 位把 `Value()` 写进 store（文档号 + 字段名 → 值）。两路都发生在同一次 `Update`/`Batch` 里，但没有任何「先写倒排再写 store」的顺序依赖——它们是同一批数据的两种投影。store 位不进打分器的输入，所以一个字段是否 stored 完全不影响相关性分数。

<figure class="wiki-viz" data-viz="bleve-id-write-sequence" data-kind="sequence-diagram" data-title="一次 Index 调用里 _id 补齐、字段分析、倒排与 store 两路写入的时序"></figure>

### 第五步：按 id 回读 store，而不是按倒排命中直接取

`IndexSnapshot.Document(id)` 是回读的落点。它用 `_id` 建 TermFieldReader 查 id（复用倒排路径），拿到全局文档号后 `segmentIndexAndLocalDocNumFromGlobal` 换成段内局部号，再 `VisitDocument` 遍历 stored 值。回调里先跳 `_id`，累 `StoredFieldsSize`，按类型字节把值还原成具体 Field。`IndexReader.Document(id)`（upsidedown）路径不同但逻辑一致：back index 确认存在，再用 StoredRow 的前缀迭代器扫所有 stored 行，`decodeFieldType` 还原字段。两代索引都遵循「倒排找文档号、store 取字段值」的分工。

### 第六步：Delete 只认 id

`Delete(id)` 不读文档内容，直接转发给底层 `i.i.Delete(id)`。底层用 id 在 back index 里标记删除（upsidedown）或在 roaring 位图里置位（scorch）。字段是否 stored、值是什么，都与删除无关——这印证了 id 作为身份字段的独立性。

## 一次操作里数据怎么变

设映射：字段 `title` 默认 text（Store+Index 都开），`internal_note` 显式 `Store=false, Index=true`。现在 `Index("order-1", {"title":"Blue Widget","internal_note":"secret"})`。

| 步 | 动作 | 产物 |
|---|---|---|
| 0 | `Index("order-1", data)` | id 非空，造 `Document("order-1")` |
| 1 | `MapDocument` | title 字段带 Store+Index 位；internal_note 带 Index 位 |
| 2 | `builder.executeBatchLOCKED` | `AddIDField()` 插 `_id`（Index+Store 位） |
| 3 | `analyze(doc, nil)` | 三个字段各自产出词项流 |
| 4 | 建段写倒排 | title/internal_note 的词进倒排；`_id` 的词 "order-1" 也进倒排 |
| 5 | 写 store | title 原文与 `_id` 写 store；internal_note 不写（Store=false） |
| 6 | 搜索命中 "Blue" | 倒排给出文档号，分数来自词频统计 |
| 7 | `Document("order-1")` | 用 `_id` 查到文档号，VisitDocument 取回 title 与 `_id` |
| 8 | 回传结果字段 | 只有 title；internal_note 不在 store 里，取不回来 |

这两路写入还有一个容易忽略的细节：倒排里的词项来自 `Analyze()` 的输出，store 里的原文来自 `Value()`。同一个 Field 对象同时携带两者，所以「搜的词」与「回传的原文」天然对齐——不会出现「命中了别的字段值」的错位。代价是每个 stored 字段都要额外保留一份原始字节，索引体积随 Store 字段数量增长。

再想一步：如果把 `title` 的 Store 也关掉，搜索仍能命中 "Blue"，但结果里连 title 都没有——调用方只能拿到文档号与分数，必须自己按 id 去外部存储查详情。这正是有些检索系统的做法：Bleve 只当索引、不当数据存储，`Store` 全关能把索引压到最小。反过来说，把所有字段都开 Store 就把 Bleve 当半个文档库用了，体积与写入放大都要自己权衡。

<figure class="wiki-viz" data-viz="bleve-id-store-diff" data-kind="state-diff" data-title="internal_note 的 Store 从关到开时，搜索结果字段的有无变化"></figure>

### 把 internal_note 改成 Store=true

只改映射的这一位，重新索引后，第 5 步 store 里会多写 internal_note 的原文；第 7 步 VisitDocument 会把它一并还原进结果 Document。倒排内容、命中集合、分数都不变——变的只是回传阶段能看到的字段集合。这正是「stored 字段不参与打分」的直观验证：开关前后搜索排名一模一样，只有结果里的字段多了或少了。

### 空 id 与 id 冲突

`Index("", data)` 与 `IndexAdvanced(空ID doc)` 都在门面层被 `ErrorEmptyID` 拒绝，底层不会见到空 id。用同一个 id 再 `Index` 一次，底层按 id 覆盖旧条目——Upsidedown 会写新的倒排行与 store 行、标记旧的删除；scorch 会生成新段里的新文档，老段里的旧文档靠 roaring 位图被标删。业务 id 的唯一性由调用方保证，Bleve 只保证「同一 id 最终只有一个活文档」。

## 关键取舍

### id 独立存储换定位清晰

把 id 从 Field 列表里拎出来做 Document 的私有字段，再物化成 `_id` Field，让删除、回读、映射三层都能用同一个身份，而不依赖某个用户字段。代价是 `_id` 成为一个系统保留名——用户映射里声明 `_id` 不会生效，因为 `AddIDField()` 在建段前无条件插入。

### Store 与 Index 分离换灵活投影

两位独立让「能搜不能展示」「能展示不能搜」都可行，且 store 不进打分。代价是开发者容易误以为「搜得中就能取回」——必须显式开 Store 才能回传，这是最常见的上手坑。

### 回 store 换展示与排序解耦

搜索命中后按文档号回 store 取原文，让倒排只管相关性、store 只管展示、docvalues 只管排序/facet。代价是一次查询多一次随机访问；好处是三个面可以独立演化（两代索引后端都保留了这个分工）。

### 全局 _id 字段换通用性

用固定的 `_id` text 字段承载身份，让按 id 查找复用普通倒排路径，不必给每个后端写专用索引。代价是 id 也进了倒排字典、占一点索引体积，且 id 的分词行为依赖默认分析器——含特殊字符的 id 要留意 `_id` 查询词与分析后词项是否对齐。

## 边界与常见误解

**误解一：以为 id 是 Fields 里的一个普通字段。** 不是。`Document.id` 是私有元数据字段，只在 `AddIDField()` 时才被物化成名为 `_id` 的 Field，名字和选项都固定。

**误解二：以为搜索命中就能拿到字段原文。** 不对。只有 `Store=true` 的字段进 store，才能被 `Document(id)` 或搜索结果回传；`Index=true` 只让字段可搜。

**误解三：以为 store 字段影响打分。** 不影响。打分只读倒排里的词频与统计量，Store 位不进 scorer。「开关前后排名一模一样、只是字段多了」是正确预期。

**误解四：以为 `Delete(id)` 要先按字段内容找到文档。** 不用。删除只认 id，走 back index 或 roaring 位图标记，与字段值无关。

**误解五：以为空 id 会在底层被拒绝。** 在门面层就被拒了：`indexImpl.Index` 与 `IndexAdvanced` 开头都查空 id 并返回 `ErrorEmptyID`。

**误解六：以为同一 id 写两次会留下两篇文档。** 不会。同一 id 最终只有一个活文档，旧条目被标记删除——业务幂等仍由调用方控制。

**误解七：以为两代索引的 store 回读路径相同。** 结构不同：scorch 用 `_id` 倒排 + `VisitDocument`，upsidedown 用 back index + StoredRow 前缀迭代器；但都遵循「按 id 定位、从 store 取原文」的分工。scorch 的 `StoredFieldsSize` 统计的是未压缩字节，不是磁盘占用，不要拿它当精确的容量指标。

**误解八：以为 store 里的值就是分析后的词项。** 不是。store 存 `Value()` 的原文，倒排存 `Analyze()` 的词项；数组位置 `ArrayPositions()` 也随原文一起进 store，多值字段回传才能还原顺序。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `document/document.go` | `Document` / `ID` / `SetID` | id 作为独立私有字段的存储与访问 |
| `document/document.go` | `AddIDField` | 把 id 物化成 `_id` Field（Index+Store 位） |
| `document/document.go` | `AddField` / `VisitFields` | 字段列表的组织与索引器消费接口 |
| `document/field.go` | `Field` / `Options` / `Value` | 字段同时携带原文与索引选项 |
| `mapping/field.go` | `Options` / `StoreField` / `IndexField` | Store/Index 折成独立位 |
| `index_impl.go` | `indexImpl.Index` / `Delete` / `Document` | 门面层的 id 校验与按 id 操作 |
| `index/scorch/builder.go` | `executeBatchLOCKED` / `analyze` | 建段前补 `_id`、分析字段、写两路 |
| `index/scorch/snapshot_index.go` | `IndexSnapshot.Document` | 用 `_id` 查文档号、VisitDocument 回读 store |
| `index/upsidedown/index_reader.go` | `IndexReader.Document` / `BackIndexRow` / `StoredRow` | 旧后端的 back index + stored 行回读 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`document/document.go` 与 `index/scorch/snapshot_index.go`，本页符号的出处。
- [Bleve 官方文档：Document Mapping](https://blevesearch.com/docs/Document-Mapping/)：字段 Store/Index 开关的配置说明。
- [bleve_index_api 索引契约](https://github.com/blevesearch/bleve_index_api)：`FieldIndexingOptions` 位集与 `FieldVisitor` 接口定义处。
- [Bleve 官方文档：Indexing](https://blevesearch.com/docs/Indexing/)：`Index(id, data)` 的 id 语义。

## 与主核 / AI 的关系

主核 `engine/db/` 的 tuple 必须带主键、存储与索引同层，Bleve 把 id 身份与字段投影拆成三层。对照这一页，四条工程启示：

1. **身份字段与内容字段分开，能让删除/回读/映射各走各的路。** id 独立存储再物化成 `_id`，让三个面复用同一身份。给 agent 设计文档模型时，先把「身份」与「可投影内容」分开，比把所有东西塞进一个字段表要清晰。

2. **「可搜」与「可回传」是两个正交能力，别用一个开关表达。** Store 与 Index 两位独立，让展示与相关性解耦。让 agent 生成索引配置时，默认同时打开容易掩盖误解——最好在文档里显式标注哪些字段只搜不传、哪些只传不搜。

3. **投影发生在回传阶段，不改命中与分数。** 开关 Store 只影响结果字段，不动倒排和打分。给 agent 设计「字段白名单」类功能时，把它放在回传投影层，而不是查询层——这样排序与召回不会被配置意外改变。

4. **系统字段用固定保留名，但要意识到它与用户配置的冲突。** `_id` 无条件插入，用户映射覆盖不了。让 agent 实现「库自动插入的元数据字段」时，要么用明显保留前缀，要么提供覆盖开关，并在文档里写清优先级——否则用户以为配了其实没生效。
