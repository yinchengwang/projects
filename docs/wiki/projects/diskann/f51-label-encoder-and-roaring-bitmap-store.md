---
project: diskann
feature: label-encoder-and-roaring-bitmap-store
title: 标签编码与位图属性存储：字符串属性先编成 u64，再用 Roaring 位集合按内部 id 存取
page_type: feature
schema_version: 2
refs:
  - path: diskann-label-filter/src/encoded_attribute_provider/roaring_attribute_store.rs
    symbols: [RoaringAttributeStore, new, attribute_accessor, delete, id_exists, set_element]
  - path: diskann-label-filter/src/encoded_attribute_provider/attribute_encoder.rs
    symbols: [AttributeEncoder, InternalAttribute, new, insert, get]
  - path: diskann-label-filter/src/encoded_attribute_provider/encoded_attribute_accessor.rs
    symbols: [EncodedAttributeAccessor, new, visit_labels_of_point, visit_labels_of_points]
  - path: diskann-label-filter/src/set/roaring_set_provider.rs
    symbols: [RoaringSetProvider, RoaringTreemapSetProvider, IdentityHasher, insert, delete_from_set]
  - path: diskann-label-filter/src/set/roaring_set.rs
    symbols: [intersection, union, insert, remove, contains]
  - path: diskann-label-filter/src/traits/attribute_store.rs
    symbols: [AttributeStore]
---
# 标签编码与位图属性存储：字符串属性先编成 u64，再用 Roaring 位集合按内部 id 存取

## 先讲个场景

过滤条件如果是“部门是一个枚举值里的某个字符串”，在向量的图遍历里，每访问一个候选点，都要把 `dept == "rd"` 拿去和这个点携带的标签比一遍。标签是字符串，比较落在一对 `String` 的相等判断上；一次带过滤的图搜索要触碰成百上千个候选节点，这种字符串比较就成倍出现。`diskann-label-filter` 里有一张对照表和一套位图存储：写入阶段把每个“字段名 + 值”的属性对映射成一个递增的 `u64` 编号，之后查询只认这个编号；向量 id 到编号集合、编号到向量 id 集合都放在 Roaring 容器里，集合的求交与求并直接交给容器的位运算。想看这个设计，得同时看三块：`AttributeEncoder` 怎么分配和查找编号，`RoaringAttributeStore` 怎么用三把锁维护正向和反向两张表，以及 `RoaringTreemapSetProvider` 里包装的 Roaring 容器本身能做什么。

<figure class="wiki-viz" data-viz="diskann-f51-store-layout" data-kind="struct-layout" data-title="RoaringAttributeStore 的三个字段：编码器、正向索引、反向索引"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f51-store-layout.html" title="RoaringAttributeStore 的三个字段：编码器、正向索引、反向索引" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`AttributeEncoder` 把结构化的属性（字段名加取值）一一映射为 `u64`；`RoaringAttributeStore` 是 `AttributeStore` 的位图实现，内部维护这三者，写入和删除时保持它们一致；`EncodedAttributeAccessor` 是它暴露给查询侧的只读视图，回答“某个向量带有哪些属性 id”；`RoaringTreemapSetProvider` 把 key 映射到能装 `u64` 元素的 `RoaringTreemap`，给位图提供通用容器接口。

## 机制是什么

先把“编码”和“位图”两层分开：编码器是一张从完整属性到整数的哈希表，它不关心谁带了哪些标签，只管分配与查找编号；位图存储关心成员关系，正向表 `index` 记录每个向量持有哪些编号，反向表 `inv_index` 记录每个编号被哪些向量命中。查询时要判断某个字符串属性是否成立，只需在编码器里查到编号，再去对应的位图集合取元素或做运算。需要提醒的是，这两个数据结构在源码里不是靠一个方法自动串起来的：`RoaringAttributeStore::attribute_accessor` 只把正向表 `index` 交给访问器，`attribute_map()` 则把编码器交给查询侧；反向表 `inv_index` 只在写入与删除时内部维护，没有公开取用方法。也就是说，这套存储被检索路径使用时，是拿编码器把条件转成编号、再问候选点的属性集合是否包含该编号，而不是把反向表当查询入口。

<figure class="wiki-viz" data-viz="diskann-f51-intersect-state" data-kind="collection-state" data-title="两个标签位图求交前后的集合状态（示意）"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f51-intersect-state.html" title="两个标签位图求交前后的集合状态（示意）" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`AttributeEncoder` 只有两个字段：`attribute_index: HashMap<InternalAttribute, u64>` 与 `running_index: u64`。键 `InternalAttribute` 不是公开的 `Attribute`，而是一个 `pub(crate)` 的副本，持 `field_name: String` 与 `attr_value: AttributeValue`，并据此自动派生 `Hash`、`Eq`。注释说明了为什么要拷贝：公开的 `Attribute` 为了对客户端友好，把哈希与相等定义成只看字段名，这样同一个字段加不同值会撞键，所以编码器内部要用完整属性参与哈希，同时不承担“拿原对象去查”的便利。`AttributeValue` 有五个变体：`Empty`、`Bool(bool)`、`Integer(i64)`、`Real(f64)`、`String(String)`。

`RoaringAttributeStore<IT>` 的泛型参数是向量 id 的类型，约束为 `VectorId + IntoUsize + AsyncFriendly`。三个字段各是一个独立加锁的共享句柄：`attribute_map: Arc<RwLock<AttributeEncoder>>`、`index: Arc<RwLock<RoaringTreemapSetProvider<IT>>>`、`inv_index: Arc<RwLock<RoaringTreemapSetProvider<u64>>>`。注意反向表的键是 `u64` 属性编号，而值是 `RoaringTreemap` 里的 `u64` 向量编号；写入时 `vec_id` 先 `into_usize() as u64` 转换。正向表的键是向量 id 本身，值是属性编号的集合。`EncodedAttributeAccessor<SP>` 只持一个 `locked_attr_index: Arc<RwLock<SP>>`，由 `attribute_accessor()` 用 `index.clone()` 构造，于是持有句柄就能在查询期间加读锁。

`RoaringTreemapSetProvider<Key>` 的结构也是单字段：`index: HashMap<Key, RoaringTreemap, BuildIdentityHasher>`。哈希器 `IdentityHasher` 对整型键直接把值当哈希、`write_u128` 折叠高低于 64 位、字节串回退到 FNV-1a；结构的文档注释写明它假设向量 id 稠密、连续、间隙少。这里要注意它内部是 `HashMap<key, 集合>`：单个 key 对应的是一个 `RoaringTreemap`，并不是“每个 key 一个位图文件或一块裸位数组”。`RoaringTreemap` 本身来自 `roaring` crate，支持 `u64` 元素；另有一个 `RoaringSetProvider` 对应 `u32` 的 `RoaringBitmap`，本存储使用的是前者。`Set` trait 为这两种容器实现了 `intersection`（`self & other`）、`union`（`self | other`）、`insert`、`remove`、`contains`、`len`、`is_empty`、`clear` 与 `empty_set`，集合运算都返回新容器而不是原地改写。

把三者放在一起看层次：最底层是 `roaring` crate 提供的两种容器；往上一层是 `Set` 与 `SetProvider` 这两个 trait，分别描述“一个集合能做什么”和“一张键到集合的表能做什么”；再往上是 `RoaringTreemapSetProvider<Key>` 这张带 `IdentityHasher` 的具体表；最外层 `RoaringAttributeStore` 同时持有编码器和两张表，通过 `AttributeStore` trait 对外提供 `set_element`、`delete`、`id_exists`、`attribute_accessor`。`AttributeStore` 还有关联类型 `AT`（属性类型的抽象），在 `RoaringAttributeStore` 里被具体设为 `u64`，访问器的关联类型 `SetType` 则取 `SP::S`，在这里就是 `RoaringTreemap`。这条类型链也解释了为什么标签表示是“编号的集合”而不是“编号或字符串的混合集合”：上层所有成员判断都建立在整数之上。

还有两个常被忽略的类型细节。其一，`AttributeEncoder` 内部键与公开 `Attribute` 的哈希语义不同：二者字段内容相同，但公开类型的 `Eq`/`Hash` 只用字段名，编码器若不拷贝就会把“同字段不同值”当成同一个键。其二，`RoaringAttributeStore<IT>` 的泛型约束、正向表的键类型与反向表的元素类型都依赖向量 id 能转成 `usize` 再转成 `u64`；如果某个向量实现不能在 `usize` 范围内无误差表示，这套转换本身就有前提，而不是任意大小的编号都能无碍存放。读源码时要同时看泛型约束和转换表达式，才不会以为支持任意类型的向量主键。

## 怎么实现的

<figure class="wiki-viz" data-viz="diskann-f51-encode-step" data-kind="step-machine" data-title="从字符串标签到可运算位图：查表得编号，再按编号取位集合"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f51-encode-step.html" title="从字符串标签到可运算位图：查表得编号，再按编号取位集合" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

### 编号分配：只增不减的计数器

`AttributeEncoder::insert(&Attribute)` 先取 `running_index` 放进局部变量 `current_index`，再用 `entry(InternalAttribute::new(attribute)).or_insert_with(...)` 查表：不存在时把 `running_index` 加一并用旧值作为编号；存在时返回原编号。因此第一个属性拿到编号零，重复插入一个相同属性返回同一编号而不占新号。编码器没有删除方法，删除向量标签后编号也不回收，所以编号只增不减；`attribute_index` 的长度与 `running_index` 最终相等，但二者跟踪的东西不同：前者是当前有几个不同属性，后者是下一个要分配的号。

### 查找：携带完整属性的内部键

`AttributeEncoder::get(&Attribute)` 把查询属性转成 `InternalAttribute` 再查表，命中返回 `Some(id)`，否则 `None`。注释坦白这可能是测试用的路径，若上热路径会靠借用技巧优化当前的无谓拷贝；但从语义上它确立了一个约定：查找只认完整属性对，未注册的属性不会临时分配。`AttributeStore` 另一个读取方法是 `id_exists`，它加 `index` 的读锁，问的是这个向量 id 是否在正向表里有条目，与属性内容无关。

### 写入：先清旧、再写新的

`RoaringAttributeStore` 的 `set_element(vec_id, attributes)` 首先拒绝空属性切片，返回 `ANNError::message("A vector must have atleast one attribute.")`。然后按“attribute_map、index、inv_index”的注释顺序依次取三把写锁。找到 `vec_id` 的旧集合时，遍历旧编号，对每个编号调 `inv_index_guard.delete_from_set(&attr_id, &id_u64)`，结果需要 `?` 但返回值被忽略；随后 `index_guard.delete(vec_id)` 删掉旧行。接着遍历新属性：调 `attr_map_guard.insert` 取得编号，先 `inv_index_guard.insert(&attr_id, &id_u64)` 把向量挂到编号下，再 `index_guard.insert(vec_id, &attr_id)` 把编号挂到向量下。最后返回 `Ok(true)`。`RoaringTreemapSetProvider::insert(key, value)` 的内部是 `HashMap::entry(key).or_insert_with(empty_set)` 再对集合插一个元素，重复插入幂等并返回 `false`。

### 删除：双向撤出

`delete(vec_id)` 只取两把写锁：`index` 再 `inv_index`，顺序与注释一致。它先看 `index_guard.get(vec_id)`，没有就返回 `Ok(false)`。取到旧集合后遍历每个 `attr_id`，调 `inv_index_guard.delete_from_set(&attr_id, &vec_id_u64)`，把返回值与一个局部布尔变量做与运算，任何一次失败就返回错误 `"Failed to delete id from the inverted index."`，不再继续删除正向行。全部成功后才 `index_guard.delete(vec_id)`，失败则报 `"Failed to delete id from the index."`。这条路径最后既不删 `attribute_map` 条目，也不清空反向表里已经空的集合条目；`RoaringTreemapSetProvider::delete_from_set` 仅当键存在时才对对应集合 `remove`，找不到就返回 `Ok(false)`，而 `Set::remove` 对不存在元素返回 `false` 而不是错误。

### 正向访问器：只读视图

`EncodedAttributeAccessor` 持 `index` 的那个共享句柄，`visit_labels_of_point` 里先取读锁，再 `get(&vec_id)`：有集合则把 `Cow::Borrowed` 交给回调，没有则交 `None`；`visit_labels_of_points` 对多个 id 循环调用同一逻辑。锁中毒时两类方法都通过 `into_inner` 取回守卫继续执行，注释理由是访问者不修改状态，写操作也不会 panic。读锁期间不修改位图；锁在中途抛错会被释放，如果 panic 则 `RwLock` 中毒，被上述路径绕过。

### 位图容器接口：交集与并集

`RoaringTreemapSetProvider` 用宏生成 `SetProvider` 实现：`get` 借出存在的集合为 `Cow::Borrowed`，缺键返回 `None`；`insert_values` 对切片逐元素插；`delete` 整行移除；`clear` 清空整张表。集合层的 `intersection` 和 `union` 分别转发到 `self & other`、`self | other`，在 `roaring_set.rs` 里由宏对 `RoaringBitmap`（`u32`）与 `RoaringTreemap`（`u64`）各展开一次。`insert` 返回 `Ok(insert_result)`，重复元素为 `false`；测试里 `a = {1,2,3}`、`b = {3,4,5}`，交集为 `{3}`、并集为 `{1,2,3,4,5}`，说明这两个运算都新建容器、两侧不变。

### 与检索路径的实际连接方式

在 `diskann-label-filter` 里，`DocumentProvider<DP, ROARING>` 把向量数据供给器和属性存储组合起来，`set_element` 先写向量再由 `guard.id()` 写属性，`release` 时调用 `attribute_store.delete(&id)`。`inline_beta_filter.rs` 的类型签名里出现 `DocumentProvider<DP, RoaringAttributeStore<DP::InternalId>>`，说明该存储是为按点检查标签的过滤路径准备的：图搜索访问一个候选节点时，通过访问器拿它的属性 id 集，再和下推的过滤器比较。它当前的主要读法是点对集合的成员判断：图搜索访问一个候选节点时，通过访问器拿它的属性 id 集，再和下推的过滤器比较。它不把这张存储直接当成一条“字符串到命中向量位图”的发布查询 API（那是下一组 `InvertedIndexProvider` 的领地）。反向表 `inv_index` 在这里的实际作用是维护完整性与提供结构性的间接关系。

### 为什么用 Treemap 而不是短位图

`RoaringTreemap` 支持 `u64` 元素：32 位索引的向量 id 可以装进 `RoaringBitmap`，64 位则不行，测试里用了 `1 << 40` 这样的值来证明覆盖范围。每个键存的是一个完整容器，不是一段连续的位数组；Roaring 自身按分块稀疏方式压缩存储，所以这里说的“位图”是 Roaring 容器的集合语义，而不是与向量数等长的裸字节数组。`IdentityHasher` 让整数键省去哈希计算，适合 id 连续的场景；对这里的大向量 id 仍然直接以原值作哈希，没有乘任意常数，因此若外部传入大量有规律的高位 id，分桶分布依赖哈希表自身的实现处理，而不是由这个哈希器再随机化。

## 一次操作里数据怎么变

假设先用 `set_element(1, [dept=rd, lang=Rust])`，再 `set_element(2, [dept=rd, lang=Go])`，接着 `set_element(3, [dept=doc, lang=Rust])`。第一次写入取三把写锁，编码器给 `dept=rd` 分配编号零、给 `lang=Rust` 分配编号一，`running_index` 变二；`inv_index` 得到键零映射集合 `{1}`、键一映射 `{1}`，`index` 得到向量一映射 `{0,1}`。第二次写入时 `dept=rd` 已在表里，插入返回零不增计数，`lang=Go` 分配编号二；反向表键零集合变 `{1,2}`，键二集合 `{2}`，正向表向量二映射 `{0,2}`。第三次写入给 `dept=doc` 分配编号三、`lang=Rust` 返回编号一；反向表键三 `{3}`、键一 `{1,3}`，正向表向量三 `{1,3}`。

现在做一次覆盖写 `set_element(2, [dept=doc])`。三把写锁下，先读出向量二的旧集合 `{0,2}`，分别从反向表键零和键二移除向量二；正向表删掉向量二整行，注意编号二所对应的反向集合此时已变空但仍留着一个空容器。然后插入新属性 `dept=doc`，编码器返回已有编号三；反向表键三集合加进二，变 `{2,3}`；正向表向量二变成 `{3}`。之后一次 `delete(&3)` 只取后两把锁：从编号三的集合里移走三，变 `{2}`；从编号一的集合里移走三，变 `{1}`；再删正向表向量三。编码器里四个条目和 `running_index = 4` 都不变。这就是“编号表只增不删、两种成员关系双向维护、空容器保留”的完整轨迹。

对应的编码器状态可以对照着看。初始 `attribute_index` 为空、`running_index` 为零。写第一个向量时两个新属性依次 `insert`：`dept=rd` 拿到零并让计数器变一，`lang=Rust` 拿到一并让计数器变二。写第二、三个向量时查到的 `dept=rd`、`lang=Rust` 是既有条目，返回值分别是零和一，计数器不变；只有新出现的 `lang=Go` 与 `dept=doc` 各占一个新号，计数器最终变四。覆盖第二个向量的标签后，编码表仍有四个条目，哪怕 `lang=Go` 已经没有任何向量使用；删除第三个向量后同样如此。也就是说，“编号表的生命周期”和“向量集合的生命周期”是分离的：前者随存储存活，后者随写入与删除增删。

最后看访问器的视角。查询拿着 `index` 的读锁去问 `visit_labels_of_point(1)`，得到借用集合 `{0,1}`；问向量三得到 `{1,3}`；问一个已删除的向量一得到 `None`。拿到集合后，判断“是否带 `lang=Rust`”只需要知道编号一在不在集合里；而若先把编号零对应的反向集合与编号一对应的反向集合做一次交集，结果会是一个新容器 `{1}`，两个原容器都不被修改。两种读法的共同前提都是编码器已经把字符串固定成数字，差别只在于运算发生在候选点的正向集合上，还是发生在反向表的集合之间。

## 关键取舍

求交求并都在位图上做这一点，源码里要分两层看：`roaring_set.rs` 的 `Set` trait 确实把 `intersection` 与 `union` 直接转发到容器的 `&` 与 `|`，位图层面的运算能力是现成的；但在 `RoaringAttributeStore` 的查询接入路径（`InlineBetaStrategy`）里，拿来的正向属性集合是逐个候选点的，查询用的是“该集合是否包含这个编号”的成员判断，并没有把多个属性的反向位图做求交求并。成本是同一份信息被存了两份（正向与反向），每次写都要同步两边，删除或覆盖只需比对两张表的条目数，不必重扫所有向量。用 `Arc<RwLock<…>>` 把三份状态挂到同一结构上，让多个访问器共享而不用到处克隆存储；代价是写入要拿多把写锁，并且锁中毒需要显式处理，正向访问器里那些 `into_inner` 就是为这个准备的。

## 边界与常见误解

- **位图求交求并能力是容器的，不是存储子系统的查询路径。** `Set::intersection` / `Set::union` 对任意两个 `RoaringTreemap` 成立，但 `RoaringAttributeStore` 既没有“按字符串取位图”的公开方法，它的检索接入也是按候选点查属性集合是否成员命中。把“位图上求交求并”理解成该存储的查询实现，是常见的过度引申。
- **这里的位图不是连续 bit 数组。** 每个 key 对应一个 Roaring 容器，稀疏稠密的编码由 `roaring` crate 决定；源码注释还假定向量 id 稠密，因此不是为极稀疏的 id 设计的。
- **编码器不认识“未注册”以外的语义。** `get` 对没写过的属性只返回 `None`；`insert` 只在写入时由存储调用。查询侧不能靠 `get` 自动注册属性。
- **编号不回收。** 删除向量或覆盖属性都不会删编码表条目，`running_index` 只增。因此频繁变更标签会让编码表增长到曾出现过的不同属性数。
- **删除是两步非原子的。** 先删反向表成员，再删正向行；中途出错会返回错误，反向条目可能已经部分移除。它没有跨表事务，并发写入靠同一把写锁排他。
- **空反向容器会保留。** `delete_from_set` 把集合清空但不删 `HashMap` 键，`RoaringTreemapSetProvider::count()` 仍会算这个键。
- **属性为空切片会被拒。** `set_element` 检查 `attributes.is_empty()` 并返回错误，不存在“把属性设成空集”的操作；要彻底移除请用 `delete`。

## 源码落点

| 位置 | 符号 | 作用 |
|---|---|---|
| `diskann-label-filter/src/encoded_attribute_provider/attribute_encoder.rs` | `InternalAttribute`、`AttributeEncoder`、`insert`、`get` | 完整属性到 `u64` 的映射与递增分配 |
| `diskann-label-filter/src/encoded_attribute_provider/roaring_attribute_store.rs` | `RoaringAttributeStore`、`set_element`、`delete`、`id_exists`、`attribute_accessor` | 三份共享状态与双向维护 |
| `diskann-label-filter/src/encoded_attribute_provider/encoded_attribute_accessor.rs` | `EncodedAttributeAccessor`、`visit_labels_of_point` | 正向表的只读访问器 |
| `diskann-label-filter/src/set/roaring_set_provider.rs` | `RoaringTreemapSetProvider`、`IdentityHasher`、`insert`、`delete_from_set` | key 到 Roaring 容器的通用表 |
| `diskann-label-filter/src/set/roaring_set.rs` | `intersection`、`union`、`insert`、`remove`、`contains` | 容器上的集合运算与成员操作 |
| `diskann-label-filter/src/traits/attribute_store.rs` | `AttributeStore` | `delete`、`id_exists`、`set_element`、`attribute_accessor` 接口 |

## 参考

- [Roaring bitmap 官网](https://roaringbitmap.org/)：分块压缩位图的背景，`RoaringBitmap`（32 位）与 `RoaringTreemap`（64 位）的关系。
- [Rust `std::sync::RwLock`](https://doc.rust-lang.org/std/sync/struct.RwLock.html)：读写锁与中毒机制的说明。
- [`roaring` crate 文档](https://docs.rs/roaring/latest/roaring/)：按位与、按位或等位运算语义。

## 与主核 / AI 的关系

主核 `engine/db/` 若要支持带标签过滤的向量检索，可以借鉴这里的“先编码、再位集运算”的分层：字符串只在写入时落地一次，重查询反复做的是整型成员判断。对 AI 应用，当过滤标签是固定枚举（租户、语言、类型）时，这套映射几乎没有动态成本；当标签高度开放（用户自定义的临时标签）时，编码表只增不删的特点就意味着内存会持续增长，需要额外的清理策略。还应留意这套存储目前并不直接提供“标签到命中向量”的查询入口，复用时要把反向表暴露出来或者采用下一节的倒排方案。
