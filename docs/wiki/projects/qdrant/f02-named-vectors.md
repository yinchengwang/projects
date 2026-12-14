---
project: qdrant
feature: named-vectors
title: 命名向量：多路向量同点共存与按名分槽
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/data_types/named_vectors.rs
    symbols: [NamedVectors, CowVector, from_ref, merge, insert, preprocess]
  - path: lib/segment/src/data_types/vectors.rs
    symbols: [VectorInternal, VectorRef, NamedVectorStruct, DEFAULT_VECTOR_NAME, NamedQuery]
  - path: lib/segment/src/segment/segment_ops.rs
    symbols: [replace_all_vectors, update_vectors, insert_new_vectors]
  - path: lib/segment/src/segment/entry.rs
    symbols: [upsert_point, all_vectors]
  - path: lib/segment/src/common/mod.rs
    symbols: [check_named_vectors, check_vector_against_config]
  - path: lib/segment/src/data_types/tiny_map.rs
    symbols: [TinyMap, CAPACITY]
---

# 命名向量：多路向量同点共存与按名分槽

## 先讲个场景

你在给一篇技术文章建索引。正文用 768 维文本向量做语义检索，配的是 `Cosine`；同一篇文章的封面图用 512 维视觉向量做以图搜图，配的是 `Euclid`。这两路向量属于同一个点——同一个 `id`、同一份 payload——但你希望查询时各走各的路：文本查询只按文本向量的相似度排序，图片查询只按图片向量的距离排序，谁也别干扰谁。

如果你用过只支持一个向量槽位的库，第一反应是建两个集合，各自用一份 id 把数据对齐；于是同一份 payload 要写两遍，删除要点两次，聚合时还要在应用层把两个 Top-k 拼起来。qdrant 的选择是让这一点同时持有两路向量：建集合时把 `vectors` 写成 `{"text": {...}, "image": {...}}`，写入时点携带一个「名字 → 向量」的映射，查询时用 `using` 指名道姓地挑一路。

接下来你会遇到三个必须讲清的细节。第一，两路向量的维度不同、度量不同，为什么可以住进同一个点，而单槽位集合里的 `size` 又是不变式？第二，如果你只对点写了 `text` 一路、没写 `image`，这一点还会不会被检索到，`image` 槽位里到底留下了什么？第三，`upsert`（整点替换）与 `update_vectors`（局部更新）在「未提到的名字」上行为相反，一个清空、一个保留——这个分歧落在源码的哪一行？

这一页把「命名向量」这件事从 API 的 `NamedVectorStruct` 一路拆到 segment 的 `NamedVectors`、按名字索引的 `vector_data` 以及三条写入路径，说明一个点如何同时挂多路规格不同的向量，又为什么只查一路时只读一个槽。

## 一句话职责

`NamedVectors` 是点的「按名分槽」容器：它用一个 `TinyMap` 把向量名映射到稠密、稀疏或多值向量，名字是点的局部键，规格（维度、度量、存储类型）不在点上而在集合配置的 `VectorDataConfig` 里。写入时按名字逐个校验维度、逐个按各自度量做预处理，再逐槽写进各自的 `VectorStorage`；查询时 `NamedQuery::using` 选一个名字，`search` 只打开那一个槽的索引。

这一职责可以再拆成三条：第一，它是**点的向量容器**，不是集合规格的副本——它只回答「这个点有哪些向量、各自叫什么」，不回答「这个槽该多长、用什么度量」；第二，它是**按名分派的路由表**，写入时名字决定写哪个 `vector_data` 槽，查询时名字决定读哪个 `vector_index`；第三，它是**种类统一层**，稠密、稀疏、多值三种向量被收进同一个 `CowVector` 枚举，调用方用 `VectorRef` 这一把借用视图就能处理三者的校验与打分，而不必为每个种类写一套入口。

三条职责合起来解释了为什么叫「命名向量」而不是「多向量」：重点不在一个点能装几路向量，而在每一路都有一个稳定、可查询、贯穿写入与读取的名字。没有名字，多路向量只能在结果里靠下标区分；有了名字，`using="image"` 就能在查询里精确点名，而底层只需一次字典查找。

## 机制是什么

### 名字是点的局部键，规格是集合的全局规则

理解命名向量的第一件事是把两个层分开。集合侧用 `VectorsConfig` 声明「有哪些名字、每个名字什么规格」：`Single(VectorParams)` 是单向量路径，隐含名字是常量 `DEFAULT_VECTOR_NAME`（空字符串）；`Multi(BTreeMap<VectorNameBuf, VectorParams>)` 是具名路径，键就是用户给的名字。这个结构在 f01 已经展开过，这里只取一个结论：**规格不随点走**。

点侧用 `NamedVectors` 只装数据。它的唯一字段是 `map: TinyMap<CowKey, CowVector>`，也就是说「名字 → 向量」这个映射本身就是点的全部向量信息：没有 `size`，没有 `distance`，没有任何配置字段。一个 768 维的 `text` 和一个 512 维的 `image` 能同居一点，正是因为点这一层根本不比较它们的维度——比较发生在写入时，拿每个名字去查集合配置里那一份 `VectorDataConfig.size`。

`Cow` 的用法值得单独看：`CowKey` 和 `CowVector` 都可能是借来的或拥有的。查询构造出来的 `NamedVectors::from_ref` 借一个名字和 `VectorRef`，避免复制；真正入库时 `into_owned` 把借来的键与值都变成拥有版。这一设计让「按名字临时拼一组向量去查」和「把向量持久化进段」共用同一个容器类型，而不是两套结构。

### 三个向量种类都能挂到同一个名字下

`VectorInternal` 有三个变体：`Dense`、`Sparse`、`MultiDense`。对应的借用视图 `VectorRef` 也有三个变体，`NamedVectors::get` 返回的正是这个借用视图。用户在 API 层提交的 `NamedVectorStruct` 是同样的四分法：`Default`（无名的稠密向量）、`Dense`（具名稠密）、`Sparse`（具名稀疏）、`MultiDense`（具名多值），REST 与 gRPC 的转换层把它变成 segment 侧的 `VectorInternal` 或这一页的 `NamedVectors`。

所以「多路向量」不只是多路稠密向量。同一个点可以同时有一个稠密槽、一个稀疏槽和多值向量槽（ColBERT 风格），只要集合配置里为这些名字分别声明了对应的参数类型。命名机制关心的是「按名字分派」，不关心槽里装的是哪一种向量；种类匹配由校验层负责。

### 按名字分槽让「只查一路」变成一次字典查找

查询侧的选路很直接。`NamedQuery<T>` 带一个 `using: Option<VectorNameBuf>`，`get_name()` 在没有 `using` 时返回 `DEFAULT_VECTOR_NAME`，否则返回名字本身。到了 segment 的读视图，`search_batch` 先按 `vector_name` 从 `self.vector_data` 里取出那一份 `VectorData`，再只调这一份的 `vector_index().search(...)`；取不到名字就直接返回 `vector_name_not_exists`，不会退回到别的槽。

这意味着：一个集合有十个具名向量槽，一次查询只碰其中一个；其他九个槽的 HNSW 图、量化码、原始向量文件一个字节都不读。「多路共存」的代价是写的时候每槽都要写，收益是读的时候按名字精确选路，不会把文本向量和图片向量塞进同一个度量空间里比较。

### 为什么 `TinyMap` 而不是 `HashMap`

`NamedVectors` 的底层是 `tiny_map::TinyMap`，内联容量 `CAPACITY = 3`：前三个名字直接存在栈上的定长数组里，超过三个才溢出到堆。这是一个典型的「常见情况极小化」选择——大多数集合只有一两个向量槽，此时一条点的向量映射不产生堆分配；而一次查询构造的临时命名向量往往也只有一个名字。

这个选择也解释了为什么 `merge` 和 `insert` 都是原地改这个 map：`merge` 遍历另一个 `NamedVectors`，逐项 `insert` 覆盖同名键；`insert`/`insert_ref` 分别插入拥有版和借用版。点的向量数量小到可以内联，是 qdrant 能把「每槽一次 `update_vector`」的循环写在热路径上的前提。

<figure class="wiki-viz" data-viz="qdrant-named-vectors-layout" data-kind="struct-layout" data-title="一个点按名字分槽的布局：NamedVectors 的 TinyMap、三种向量种类与集合侧的规格来源"></figure>

## 数据结构长什么样

### `NamedVectors` 的真实形态

```rust
pub struct NamedVectors<'a> {
    map: TinyMap<'a>,              // TinyMap<CowKey<'a>, CowVector<'a>>
}

pub enum CowVector<'a> {
    Dense(Cow<'a, [VectorElementType]>),
    Sparse(Cow<'a, SparseVector>),
    MultiDense(CowMultiVector<'a, VectorElementType>),
}
```

| 组成 | 类型 | 作用 |
|---|---|---|
| `map` | `TinyMap<CowKey, CowVector>` | 名字到向量的映射，内联三槽，超出才上堆 |
| `CowKey` | `Cow<'a, str>` 包装 | 名字可借用（查询临时）或拥有（入库） |
| `CowVector::Dense` | `Cow<[f32]>` | 稠密向量，借用切片或拥有数组 |
| `CowVector::Sparse` | `Cow<SparseVector>` | 稀疏向量，`indices` + `values` |
| `CowVector::MultiDense` | `CowMultiVector` | 多值向量，扁平数组 + 每行的 `dim` |

`from_ref(key, value)` 是只读路径常用的构造器：它新建空 `TinyMap`，插入一条借用的键和借用的 `VectorRef`。`from_pairs` 则接受一组 `(VectorNameBuf, DenseVector)`，全部转成拥有版。`into_owned_map` 把整个映射摊平成 `HashMap<VectorNameBuf, VectorInternal>`，供需要按名字取拥有版向量的调用方使用。

### `VectorRef` 与 `VectorInternal` 的分工

| 侧 | 类型 | 用途 |
|---|---|---|
| 借用侧 | `VectorRef::Dense(&[f32])` / `Sparse(&SparseVector)` / `MultiDense(...)` | 校验、打分、查询，不拷贝数据 |
| 拥有侧 | `VectorInternal::Dense(Vec<f32>)` / `Sparse(SparseVector)` / `MultiDense(MultiDenseVectorInternal)` | 存储、序列化、点记录 |

两者的 `TryFrom` 实现把「种类不匹配」变成显式错误：把 `VectorRef::Sparse` 当稠密向量取会得到 `WrongSparse`，当多值向量取会得到 `WrongMulti`。这类错误与「维度不对」的 `WrongVectorDimension` 是三条独立路径，排障时要分开看。

### 单向量路径的隐含名字

`DEFAULT_VECTOR_NAME` 定义在 `lib/segment/src/data_types/vectors.rs`，值就是空字符串 `""`。它是 `Single` 路径的隐含键：`VectorsConfig::get_params` 只在 `name == DEFAULT_VECTOR_NAME` 时返回参数；`params_iter` 把 `Single` 包装成恰好一项的迭代器。于是上层代码不需要为「这个集合是单向量还是多向量」分叉——单向量只是「名字恰好为空串的一路具名向量」。

这个约定也出现在 `NamedVectorStruct::Default` 上：`Named` trait 的 `get_name()` 对 `Default` 变体返回 `DEFAULT_VECTOR_NAME`，对另外三个变体返回各自的 `name` 字段。REST 里 `{"vector": [0.1, ...]}` 和 `{"vector": {"name": "", "vector": [...]}}` 指向同一个槽。

### 段内按名字挂着的四份结构

`Segment` 的 `vector_data` 是一个 `HashMap<VectorNameBuf, VectorData>`，每个 `VectorData` 自带 `vector_storage`、`vector_index`、`quantization` 等结构。名字在这里第二次出现：第一次是点里的 `NamedVectors.map`，第二次是段里的 `vector_data` 键。写入就是拿第一次的键去索引第二次的表，查询同样如此。

| 层 | 名字的角色 | 谁拥有它 |
|---|---|---|
| API 请求 | `NamedVectorStruct.name`（或空串隐含） | 调用方 |
| 点数据 | `NamedVectors.map` 的键 | 点记录 / WAL |
| 段配置 | `SegmentConfig.vector_data` 的键 | 集合配置投影 |
| 段存储 | `Segment.vector_data` 的键 | 段实例 |
| 查询 | `NamedQuery.using`（缺省空串） | 调用方 |

五处名字必须一致，校验才过。这也是「名字写错」与「维度写错」要分开报的原因：前者在 `get_vector_config_or_error` 里就返回 `vector_name_not_exists`，根本走不到维度比较。

### 多值向量的额外一层

`MultiDense` 的名字下装的是一排向量（扁平数组加 `dim`），`CowMultiVector::as_vec_ref` 把它变成 `TypedMultiDenseVectorRef`。预处理时 `NamedVectors::preprocess` 会对这一排里的每个子向量各做一次 `preprocess_dense_vector`，维度检查同样逐个 `multi_vectors()` 比 `size`。也就是说多值槽的 `size` 约束每个子向量的宽度，子向量个数由每条点自己决定——这一点与 f01 的 `MultiVectorConfig` 相互印证。

<figure class="wiki-viz" data-viz="qdrant-named-vectors-routing" data-kind="graph-relate" data-title="名字作为两处索引的键：点内 NamedVectors 与段内 vector_data 按同一名字对上，查询只走一槽"></figure>

## 怎么实现的

### 第一步：请求里的命名向量被摊平成点内映射

REST 的 `NamedVectorStruct` 有四个变体，`From<NamedVectorStruct> for segment::data_types::vectors::NamedVectorStruct` 把它们逐一转成 segment 侧形态；`Named` trait 的 `get_name()` 负责给出每个变体对应的名字。批量写入时 `BatchVectorStructInternal::Named` 是一张「名字 → 一组向量」的表，`into_all_vectors` 用 `transpose_map_into_named_vector` 把它转置成「每条点一个 `NamedVectors`」——转置这一步保证同一批里有些点只给部分名字也能表达。

### 第二步：入库前按名字做两道检查

`SegmentEntry::upsert_point` 开头两行是固定顺序：

```rust
check_named_vectors(&vectors, &self.segment_config)?;
vectors.preprocess(|name| self.config().vector_data.get(name).unwrap());
```

`check_named_vectors` 遍历 `vectors.iter()`，对每个 `(name, vector)` 调 `check_vector`。后者先 `get_vector_config_or_error` 拿到该名字的 `VectorDataConfig`（取不到就报 `vector_name_not_exists`），再 `check_vector_against_config`：`Dense` 比一次长度，`MultiDense` 对每个子向量比一次，`Sparse` 落到稀疏配置分支。注意检查只覆盖点里**出现**的名字，点里没写的名字不检查——因为整点替换时它们会被清空，不存在「漏检旧值」的问题。

`preprocess` 的闭包 `|name| ...vector_data.get(name).unwrap()` 能直接 `unwrap`，靠的就是上一步已经确认每个名字都有配置。它逐项处理：稠密向量按该槽的度量做变换（`Cosine` 在这里被归一化），稀疏向量按 `indices` 排序，多值向量逐子向量做同样的稠密预处理。同一个点上两个槽因此可以有完全不同的变换，这正是「多路共存」落到字节层面的样子。

### 第三步：三条写入路径对「缺失的名字」态度不同

`segment_ops.rs` 里有三个看起来很像的函数，差别全在循环体：

- `replace_all_vectors`：`for (vector_name, vector_data) in self.vector_data.iter_mut()`，取 `vectors.get(vector_name)`，无论 `Some` 还是 `None` 都调 `update_vector(internal_id, vector)`。传 `None` 会把该槽在这一点上标记为删除。文档注释写得很直白：`existing named vectors not specified are deleted`。
- `update_vectors`：`for (vector_name, new_vector) in vectors`，只遍历点里**给出**的名字，未提到的槽一个字节都不碰。这是局部更新语义。
- `insert_new_vectors`：先分配 `new_index = total_point_count()`，然后像 `replace_all_vectors` 一样遍历所有配置槽，缺名的传 `None`，最后 `set_link(point_id, new_index)`。

`upsert_point` 走的是第一条（已存在点）或第三条（新点），`update_vectors` 这条 `SegmentEntry` 方法走的是第二条。所以「upsert 整点替换」与「update 局部更新」的差别不是调用方传参不同，而是两个不同的函数，在「未提到的名字」上一个是清空、一个是保留。

### 第四步：读路径按名字只开一个槽

`read_view/search.rs` 的 `search_batch` 先 `check_query_vectors(vector_name, ...)`，然后 `self.vector_data.get(vector_name)` 取到那一份，再 `vector_data.vector_index().search(...)`；没有全局遍历。取向量值时 `read_view/vectors.rs` 同样先按名字查 `vector_data`，再读该槽的 `vector_storage`。`all_vectors` 是个例外：它遍历 `view.vector_data.keys()`，对每个名字调一次 `vector_with_behavior`，只把确实存在的收进结果 `NamedVectors`——这正是「部分写入的点仍可检索，且只返回它有的那几路」的实现。

### 第五步：删除一路名字与删除整个点是两回事

集合层有 `delete_vector_name` 这类操作，它把某个名字从配置里移除；点侧则没有「单独删掉某一点的某一路向量」的公开写操作——想清空一路，用不带该名字的 `upsert` 整点写一次即可。删除整个点走 `delete_point_internal`，它只把 id 映射 tombstone 并把 payload 清掉，向量槽位仍留在原地等待优化器回收（详见 f04）。两条路径都不改 `NamedVectors` 的容器形态，改的是「哪个名字还有效、哪个内部行号还可见」。

<figure class="wiki-viz" data-viz="qdrant-named-vectors-partial" data-kind="state-diff" data-title="只写一路与两路都写时点的状态差异：缺失名字的槽被标记删除，点本身仍可检索"></figure>

## 一次操作里数据怎么变

拿一个声明了两路向量的集合举例：`text` 是 4 维 `Cosine`，`image` 是 2 维 `Euclid`，段内有两个 `vector_data` 槽。看三次写入后每个槽的状态。

| 步 | 操作 | `NamedVectors` 内容 | `text` 槽 | `image` 槽 | id 映射 |
|---|---|---|---|---|---|
| 0 | 建集合 | — | 空，配置 size=4 | 空，配置 size=2 | 无 |
| 1 | upsert id=1，只给 `text=[1,1,1,1]` | `{text}` | `[0.5,0.5,0.5,0.5]`（已归一化） | 该行标记删除 | id=1 → 行 0 |
| 2 | upsert id=1，给 `text=[2,0,0,0]` 和 `image=[3,4]` | `{text, image}` | `[1,0,0,0]` | `[3,4]` | id=1 → 行 0（覆盖） |
| 3 | upsert id=1，只给 `image=[1,0]` | `{image}` | 该行标记删除 | `[1,0]` | id=1 → 行 0（覆盖） |
| 4 | 查询 `using="text"` | — | 读槽，点 1 已被标记删除，不返回 | 不读 | — |

先把这张表按「谁变、谁没变」读一遍。第 0 步集合只有配置，没有任何点、任何物理行；第 1 步建立了 id=1 到内部行号 0 的映射，两路向量槽都被「长出来」，只是一路写值、一路标记删除；第 2 步在同一行号上把两个槽都改成新值；第 3 步再次整点替换，把 text 清空而改写 image；第 4 步查询只按名字打开 text 槽，发现该行已被标记删除，于是这个点不再命中。整个过程中内部行号始终是 0——**多路向量的整点替换是在同一行上逐槽改写，而不是给每路向量分配一个新行**。

第 1 步里 `image` 槽被「grown and marked deleted」——`insert_new_vectors` 遍历了所有配置槽，对没给的名字传 `None`。所以点不是「只存了一半」，而是「两槽都存在，其中一槽的行被标成不可见」。第 3 步反过来清空了 `text`：这正是 `replace_all_vectors` 的语义，不是 bug。表里的「标记删除」状态并不释放那一路的物理空间，它只是把这一行从可见集合里摘掉；物理行的回收发生在后台优化器（见 f04），这也是为什么「部分写入的点仍可检索」与「缺失名字仍占内存」这两句话能同时成立。

### 如果换成 update_vectors

第 3 步若改走 `update_vectors` 且只给 `image`，`text` 槽会保留第 2 步的 `[1,0,0,0]`；查询 `using="text"` 仍能命中点 1。两种写法的差别只在于调用了哪个函数，而与「点里有没有给 `text`」无关——这也是 `upsert` 被称为**整点替换**的原因。

### 维度与种类错误落在哪一步

如果第 1 步给的是 `text=[1,0]`（2 维），`check_vector_against_config` 会返回 `WrongVectorDimension`，`upsert` 在 `check_named_vectors` 就停下来，`preprocess` 和任何 `update_vector` 都不会执行——两槽都不留半截状态。如果给的是 `text` 名字下挂一个稀疏向量，走的是稀疏配置分支不匹配，报的是种类错误而不是维度错误。名字不存在则更早：在 `get_vector_config_or_error` 处直接返回 `vector_name_not_exists`。

## 关键取舍

### 内联三槽的 `TinyMap` 换掉零分配与通用性

`CAPACITY = 3` 让一到三路向量的点不产生堆分配，代价是超过三路时要退化到堆存储，并且多了一个自研容器要维护。`NamedVectors` 的所有方法都是围绕这个 map 写的，所以「多向量」在这个库里天然是轻量的——这也是它敢把多路向量当作常规能力、而不是高级选项的原因。

### 规格不进点，换掉灵活性

点上只放名字和数据，维度、度量、量化、索引配置全在集合侧。好处是同一份点记录不需要重复携带规格，段内每个槽的定长存储才能成立；代价是「给某一点单独换一个维度」这种表达能力根本不存在，想换模型只能开新槽或新集合。这与 f01 的 `size` 不可变是同一个决定的两面。

### 整点替换与局部更新并存，换掉语义一致

`replace_all_vectors` 与 `update_vectors` 对未提及名字的处理相反。统一成一种会让调用方失去选择：RAG 场景里「重传整篇文档的所有向量」和「只补一个模态的向量」都需要。代价是 API 层必须清楚地区分 `upsert` 与 `update`，混淆的后果是静默清空另一路向量——这类错误不会报错，只会让召回悄悄变差。

### 名字用字符串而非数字编号，换掉可读性

`VectorNameBuf` 是字符串，上限 200 字节且不能含文件系统不安全字符。它让查询里的 `using="image"` 自解释，也让段内文件按名字组织；代价是每次查配置都要做一次字符串哈希或比较。qdrant 把名字数量压得很小（`TinyMap` 内联），正是为了让这点开销可以忽略。

## 边界与常见误解

**误解一：以为多路向量要分批写。**
不需要。一次 `upsert` 的 `vector` 字段本身就是一个名字映射，可以在同一条请求里同时给 `text` 和 `image`，它们共享同一个 payload，共享同一个操作序号。

**误解二：以为没写的名字不会占空间。**
会。`insert_new_vectors` 与 `replace_all_vectors` 都遍历所有配置槽，缺名的传 `None`，把该槽的这一行标记删除。槽位被「长出来」并占位，物理数据要等优化器清理。可见性与内存占用是两回事。

**误解三：以为 `NamedVectors` 里带维度信息。**
不带。它只有 `map` 一个字段，维度在 `SegmentConfig.vector_data[name].size` 里。点里 4 维和 2 维能共存，是因为点这一层从不比较它们。

**误解四：以为 `DEFAULT_VECTOR_NAME` 是某个特殊字符串。**
它是空字符串 `""`。`Single` 路径的隐含名字、`NamedVectorStruct::Default` 的 `get_name()`、查询未给 `using` 时的回退值，三处都指向它。用空串作为具名名字去写 `Multi` 集合也是合法的，会落到同一个隐含槽。

**误解五：以为 `upsert` 和 `update_vectors` 对没给的名字行为一样。**
完全相反：`replace_all_vectors` 清空未提及的名字，`update_vectors` 保留。前者逐配置槽遍历，后者逐点给出的名字遍历，这个循环起点的差别就是整点替换与局部更新的全部分界。

**误解六：以为一次搜索会把所有槽都查一遍。**
不会。`search_batch` 按 `vector_name` 取单独一份 `VectorData`，只调它的 `vector_index().search`。名字不存在直接报错，不会跨槽回落；只有 `all_vectors` 这种「取回全部向量」的操作才遍历所有名字。

**误解七：以为多值向量的 `size` 限制子向量个数。**
不限制。它限制每个子向量的宽度，`check_vector_against_config` 逐个 `multi_vectors()` 比长度。一个多值槽里每条点装多少个子向量，是点自己的事。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/data_types/named_vectors.rs` | `NamedVectors` | 点的按名分槽容器，唯一字段 `map` |
| `lib/segment/src/data_types/named_vectors.rs` | `CowVector` | 稠密/稀疏/多值三变体，可借用可拥有 |
| `lib/segment/src/data_types/named_vectors.rs` | `from_ref` / `merge` / `insert` | 查询期构造与写入期合并、插入 |
| `lib/segment/src/data_types/named_vectors.rs` | `preprocess` | 按每个名字的 `VectorDataConfig` 逐槽变形 |
| `lib/segment/src/data_types/vectors.rs` | `VectorInternal` / `VectorRef` | 拥有侧与借用侧的三种向量形态 |
| `lib/segment/src/data_types/vectors.rs` | `NamedVectorStruct` / `NamedQuery` | API 层的四变体与查询的 `using` |
| `lib/segment/src/data_types/vectors.rs` | `DEFAULT_VECTOR_NAME` | 单向量路径的隐含空串名字 |
| `lib/segment/src/data_types/tiny_map.rs` | `TinyMap` / `CAPACITY` | 内联三槽的名字映射容器 |
| `lib/segment/src/segment/segment_ops.rs` | `replace_all_vectors` / `update_vectors` / `insert_new_vectors` | 三条写入路径对缺失名字的相反处理 |
| `lib/segment/src/segment/entry.rs` | `upsert_point` / `all_vectors` | 校验与预处理的顺序、按名取回全部向量 |
| `lib/segment/src/common/mod.rs` | `check_named_vectors` / `check_vector_against_config` | 按名字取配置并做维度、种类检查 |

## 参考

- [qdrant 官方仓库](https://github.com/qdrant/qdrant)：`NamedVectors`、`NamedQuery`、`VectorRef` 与三条写入路径的源码出处。
- [qdrant 文档：Named vectors](https://qdrant.tech/documentation/concepts/vectors/)：多向量配置写法、按名写入与 `using` 查询的用户侧说明。
- [qdrant 文档：Upsert points](https://qdrant.tech/documentation/points/)：一次 upsert 里携带多路命名向量的请求格式。

## 与主核 / AI 的关系

主核的多模态内核用「一行多模态列」承载文本、图像等多种表示，命名向量页给出的启示是四条：

1. **让数据自描述「我叫什么」，但不自描述「我多大」。** 名字进点、规格进集合，点记录因此保持轻；给 agent 设计多模态记录时，标识可以随数据走，约束必须集中存放。
2. **按名分槽是可预测的选路。** `using` 一次字典查找就锁定一个索引，不需要在结果里二次过滤。agent 的多种表示检索也应让调用方显式指定通道，而不是把所有通道混排后靠阈值拆开。
3. **「部分写入」要有明确语义。** 清空还是保留未提及的通道，必须落成两个不同的函数而不是一个开关；否则调用方看不出自己正在静默抹掉另一路数据。
4. **缺失通道占位与可见性要分开。** 没写的名字在槽里被标记删除但物理行仍在，这与主核「删除标记 + 后台清理」是同一类设计——查询看见的是可见性位，不是物理存在。
