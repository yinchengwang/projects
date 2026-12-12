---
project: hyrise
feature: chunk-d-e-f-a-u-l-t--s-i-z-e
title: Chunk 的段容器与 DEFAULT_SIZE 预算
page_type: feature
schema_version: 2
refs:
  - path: src/lib/storage/chunk.hpp
    symbols: [Chunk, DEFAULT_SIZE, MAX_SIZE, Segments, _segments, column_count]
  - path: src/lib/storage/chunk.cpp
    symbols: ["Chunk::Chunk", "Chunk::column_count", "Chunk::append", "Chunk::migrate"]
  - path: src/lib/storage/value_segment.hpp
    symbols: [ValueSegment]
  - path: src/lib/storage/value_segment.cpp
    symbols: ["ValueSegment<T>::ValueSegment", "ValueSegment<T>::resize"]
  - path: src/lib/storage/dictionary_segment/dictionary_encoder.hpp
    symbols: [null_value_id, max_value_id, uncompressed_attribute_vector]
  - path: src/lib/storage/vector_compression/fixed_width_integer/fixed_width_integer_compressor.cpp
    symbols: [_compress_using_max_value, _compress_using_uint_type]
---

# Chunk 的段容器与 DEFAULT_SIZE 预算

## 先讲个场景

你接手一张六万行的内存表，被问到第一个问题就卡住了：**这一个块到底预留了多少行？** 直觉答案是"去 `Chunk` 里找一个记录行数的字段"。你打开 `chunk.hpp`，从头翻到尾：`Segments _segments`、`std::shared_ptr<MvccData> _mvcc_data`、`Indexes _indexes`、几个原子布尔量、一个排序元数据——没有 `_size`，没有 `_capacity`，没有任何地方写着"这个块能装多少行"。行数是算出来的，而这个"算"落在它第 0 个段身上。

第二个问题更绕：默认块大小是 65535 还是 65536？为什么不是更好看的 2 的 16 次方？你在 `chunk.hpp` 顶端找到 `static constexpr auto DEFAULT_SIZE = ChunkOffset{65'535};`，旁边两段英文注释提了 TPC-H SF1、提了字典编码、提了 NULL 会占掉一个值 id。但把注释读三遍你会发现，这个常量**并不在 Chunk 身上生效**：Chunk 的构造函数只收一个现成的 `Segments`，它连"目标大小"这个东西都没有。真正吃下这个数字的，是 `ValueSegment` 的构造参数默认值，以及 `Table` 构造时那句 `value_or(Chunk::DEFAULT_SIZE)`。

所以这一页讲两件互相咬合的事。第一件是**容器**：`_segments` 为什么是 `pmr_vector<std::shared_ptr<AbstractSegment>>` 而不是 `std::vector<AbstractSegment>`，它的下标、它的原子访问、它的迁移路径分别意味着什么。第二件是**预算**：65535 这个数字从哪里来、经由哪几条路径散到整个代码库、以及为什么它一旦变成 65536 就会让压缩率掉一半。两件事在同一个类里，但一个是"装什么"，一个是"装多少"，混着看就会得出"Chunk 有默认大小"这种错误结论。

## 一句话职责

`Chunk` 是一个**段容器**：`_segments` 这个 `pmr_vector<std::shared_ptr<AbstractSegment>>` 是它唯一的数据入口，下标即 ColumnID、长度即列数，行数由第 0 个段反推；`DEFAULT_SIZE`（65535）不是 `Chunk` 的成员，而是一个编译期常量，同时充当 `ValueSegment` 构造参数的默认值和 `Table` 块预算的兜底值。

## 机制是什么

### 它解决什么

三件事，各对应一层真实的约束：

1. **"一个块有多少列"必须是一个可在常数时间内回答的问题**。`_segments` 用一个连续容器按列序装段，于是 `column_count()` 就是容器长度，按列取段就是一次下标访问。这条约束把所有"列号到段"的转换成本压到零，也是为什么 `Chunk` 的构造函数要断言段列表非空——空容器的长度会给出"0 列"这个合法但无意义的答案。
2. **段必须能被整体换掉，而读者手里的旧段仍然可用**。编码是后台任务干的：它把 `ValueSegment` 编码成字典段，然后替换某一个槽位。容器装的是 `shared_ptr`，所以"换"是一次指针替换，正在用旧段的算子拿着自己的引用继续跑完，不会看到半个新段。
3. **"预留多少行"需要一个全局一致的默认值，且这个默认值要能解释**。65535 不是拍脑袋：它让最坏情况（全不相同的列）下的字典 value id 稳定停在 16 位，而这正是定长整数向量能用 2 字节而不是 4 字节编码的前提。

### 它不解决什么

- **不存行数**。`Chunk` 没有 `_size` 字段，`size()` 每次回读第 0 个段。所以"块有多大"不是状态，是推导结果。
- **不强制上限**。`DEFAULT_SIZE` 只影响"新段预留多少"，不影响"能写多少"。往一个段里写第 65536 行是否会炸，取决于段的容量，而不是这个常量。
- **不做切分决策**。什么时候换新块由 `Table` 与 `Insert` 判断，`Chunk` 的回答永远是"我还能不能写"（`is_mutable()`），而不是"我该不该被换掉"。
- **不做编码**。`_segments` 里装的是"当前这一列的数据表示"，具体是未编码段、字典段还是引用段，由别的路径决定。
- **不管跨块的行号空间**。块内偏移是 `ChunkOffset`，块号是 `ChunkID`，两者拼成 `RowID`；`Chunk` 只认前者。

### 上下游是谁

- **上游**：`Table::append_mutable_chunk()` 按列定义造出一排 `ValueSegment`，把 `Segments` 交给 `Chunk` 构造函数；`SegmentEncoder` 的后台任务通过 `replace_segment` 换掉槽位。
- **下游**：算子用 `get_segment(ColumnID)` 或者 `segments()` 拿到段；`Chunk::append` 是测试路径，会按段序逐个追加一个值。
- **旁路**：`Import` 会把别的块的 `segments()` 直接交给 `append_chunk`——段容器的拷贝是浅拷贝，段对象被两个块共享；`Chunk::migrate` 会重建整个容器，把段搬到另一块 NUMA 内存上。

<figure class="wiki-viz" data-viz="chunk-segments-layout" data-kind="struct-layout" data-title="Chunk 的成员声明顺序：_segments 是段容器，_alloc 在它前面，两个原子布尔量在它后面"></figure>

## 数据结构长什么样

### 三个 using 先于类声明

`chunk.hpp` 在类之前先定义了三个类型别名，它们决定了 `Chunk` 里所有容器的形状：

```cpp
using Segments = pmr_vector<std::shared_ptr<AbstractSegment>>;
using Indexes = pmr_vector<std::shared_ptr<AbstractChunkIndex>>;
using ChunkPruningStatistics = std::vector<std::shared_ptr<const BaseAttributeStatistics>>;
```

前两个是 `pmr_vector`，第三个是普通的 `std::vector`。这个不对称不是笔误：段与索引对象本身持有多态分配器，容器跟着用 PMR 才能保证"搬内存资源"这件事对容器和元素都成立；而剪枝统计是**不可变**的只读对象，创建之后不再迁移，用不着 PMR 那层间接。

### 成员按"谁拥有什么"分成四段

| 字段 | 类型 | 语义 |
|---|---|---|
| `_alloc` | `PolymorphicAllocator<Chunk>` | 这个块自身的内存来源，`migrate` 的落脚点 |
| `_segments` | `Segments` | 段容器，下标即 ColumnID，长度即列数 |
| `_mvcc_data` | `std::shared_ptr<MvccData>` | 可为空；引用块必须为空 |
| `_indexes` | `Indexes` | 块级索引，建在不可变块上 |
| `_pruning_statistics` | `std::shared_ptr<ChunkPruningStatistics>` | 只读，`atomic_store` 写入 |
| `_is_mutable` | `std::atomic_bool` | 还能不能写 |
| `_reached_target_size` | `std::atomic_bool` | 是否已到目标行数 |
| `_sorted_by` | `std::vector<SortColumnDefinition>` | 排序元数据，块封后才允许挂 |
| `_invalid_row_count` | `mutable std::atomic<...>` | 逻辑删除计数，const 方法也要能加 |
| `_cleanup_commit_id` | `std::atomic<CommitID>` | 两段式清理的标记，只能设一次 |

声明顺序本身就是信息：`_alloc` 排在 `_segments` 之前，因为段容器的分配器要从它派生；两个原子布尔量排在容器之后，因为它们是"容器的状态"而不是"容器的内容"。写构造函数初始化列表时必须按这个顺序，否则编译器会给出重排警告。

### 段容器里装的是"段的引用"，不是段

这一点决定了三件事。**第一**，`get_segment` 返回的是 `shared_ptr` 的副本，调用方拿到之后即使槽位被换掉也安全；源码注释专门写了这句：如果你持有的指针，可以继续用，不会有不一致；但如果你再调一次 `get_segment`，返回的对象可能已经变了。**第二**，`replace_segment` 只需要一次 `atomic_store`，不需要加锁，也不需要等待读者。**第三**，容器的拷贝是浅拷贝——`Import` 把一个块的 `segments()` 交给另一个块的 `append_chunk`，两边共享同一批段对象，物理上并没有复制数据。

### 预算常量声明在哪里、长什么样

```cpp
static constexpr auto MAX_SIZE = ChunkOffset{std::numeric_limits<ChunkOffset::base_type>::max() - 1};
static constexpr auto DEFAULT_SIZE = ChunkOffset{65'535};
```

`ChunkOffset` 是 `uint32_t` 的强类型别名，所以 `MAX_SIZE` 是 4294967294，`DEFAULT_SIZE` 是 65535。两个都是 `static constexpr`：它们不属于任何实例，`sizeof(Chunk)` 里没有它们的份额，任何一处引用都会被编译器折叠成立即数。这也是为什么"改默认块大小"是一次全库重编译级别的改动，而不是改一个配置项。

两个常量在类型上都包了一层 `ChunkOffset`，这一层不是装饰。裸写 `65535` 会在 `target_chunk_size() > 0` 这类比较里悄悄退化成 `int`，而 `ChunkOffset` 参与比较时编译器会要求另一个操作数也是同类，任何"顺手写个 `0` 或 `MAX_SIZE`"的地方都得显式转换成 `ChunkOffset`。强类型把这处隐式转换的成本从运行期挪到了编译期，代价是写起来啰嗦——`MAX_SIZE` 那个表达式里就不得不走一次 `ChunkOffset::base_type`，因为 `std::numeric_limits` 不认识强类型。

<figure class="wiki-viz" data-viz="default-size-budget" data-kind="space-scale" data-title="65535 的预算算术：65535 个值 id 加 1 个 NULL id 刚好填满 16 位，65536 就会顶到 32 位"></figure>

## 怎么实现的

### 第一步：构造函数先断言段列表非空

`Chunk` 的构造函数把参数按值收进来再 `std::move` 进成员，第一件事是断言：

```cpp
DebugAssert(!_segments.empty(),
            "Chunks without segments are not legal, as the row count of such a chunk cannot be determined.");
```

这句断言的理由写得比大多数注释都清楚：**没有段的块，行数无从确定**。这不是防御性编程的空话——`size()` 的实现就是回读第 0 个段，如果没有第 0 个段，这个函数连返回值都给不出来。所以"空块"在类型层面是非法状态，而不是一种需要处理的边界情况。

注意它是 `DebugAssert` 而不是 `Assert`：Release 构建下这段检查不存在。这意味着任何人绕开构造函数手造一个空段列表的块，Release 里 `size()` 会静默返回 0 行。`size()` 里那句 `if (_segments.empty())` 就是给这种"裸构造的半成品"留的兜底——它在正常构造下永远不成立。

### 第二步：三条 Debug 断言把引用段与数据段分开

构造函数在 `HYRISE_DEBUG` 分支里做三件事：每个段不能是 `nullptr`；如果这个块有 `MvccData`，那么段不能是 `ReferenceSegment`；所有段必须"要么全是引用段、要么全不是"。

第二条的理由是引用语义的：引用块不存自己的可见性，它隐式使用被引用表的 `MvccData`。给引用块再配一份 `MvccData`，等于宣布"这个块的可见性与被引用表无关"，那是另一种数据模型。第三条的理由是行数：混合块里第 0 个段可能是值段、第 1 个是引用段，那 `size()` 读第 0 段得到的行数与第 1 段的行数根本不在同一个坐标系里。

这三条都只在 Debug 里成立，所以它们是"给写代码的人看的契约"，不是"给运行时兜的底"。生产路径上保证它们成立的是 `Table::append_mutable_chunk`（全造值段）和算子输出表（全造引用段）。

### 第三步：`get_segment` 与 `replace_segment` 都是原子槽访问

两个函数一个读一个写，实现都只有两行，关键是都不是普通的下标访问：

```cpp
void Chunk::replace_segment(const ColumnID column_id, const std::shared_ptr<AbstractSegment>& segment) {
  Assert(column_id < _segments.size(), "ColumnID out of range.");
  std::atomic_store(&_segments[column_id], segment);
}
```

`std::atomic_store` / `std::atomic_load` 作用在 `shared_ptr` 上，提供的是"引用计数不会漏、读到的要么旧要么新"的保证。为什么这里的原子性比普通容器重要：编码是后台任务，它在另一个线程里替换槽位，而扫描算子可能正在遍历同一批段。用普通赋值的话，读者可能读到引用计数正处于中间状态的指针。

代价也很明确：每一次按列取段都是一次原子读，比普通 `vector` 下标贵。所以 `Chunk` 同时暴露了 `segments()`，返回容器的 const 引用——算子在一次执行里通常要访问所有列，先拿容器再逐个用，比反复调 `get_segment` 便宜。这条路径把原子性换成了"调用方保证不再替换"的约定，属于典型的性能让步。

### 第四步：`column_count()` 直接把 `size()` 强转

```cpp
ColumnCount Chunk::column_count() const {
  return ColumnCount{static_cast<ColumnCount::base_type>(_segments.size())};
}
```

`ColumnCount` 的底层类型与 `ColumnID` 相同（`uint16_t`），所以这个强转隐含一条上限：**一个块最多 65535 列**。头文件的注释把这句写在了 `column_count` 的说明里："返回列数，等于段数，不能超过 ColumnID（uint16_t）"。这条上限从来没被检查过，因为真实表的列数差着三个数量级；但它解释了为什么 `_segments` 用不着 `uint32_t` 的列号。

同一段代码还说明了一件事：`_segments` 的下标就是 `ColumnID`。构造时按 `_column_definitions` 的顺序 `push_back`，之后所有按列取段的地方都用同一个下标。任何一处打乱顺序，Debug 里会在"段的数据类型与列定义不符"那条断言上炸，Release 里则静默错位。

### 第五步：`DEFAULT_SIZE` 的注释讲了两件事

常量上面那两段注释信息密度很高，值得逐句拆开：

第一段说这是"新块的 `ValueSegment` 预分配大小"，而且"只对装数据的块有意义；装引用段的块根本不用表的 `target_chunk_size`"。这句话把常量与引用表彻底切开——引用表不预留、不写值，它的段是位置列表，与 65535 无关。

第二段说三件事：默认值是在单线程 TPC-H SF1 上测出来的最优，欢迎重新评估；2^16 是个好尺寸，因为唯一列上字典的 value id 最多需要 16 位；100000 会略微超过 16 位，于是定长整数向量要用 32 位而不是 16 位；而不用 65536 是因为要给 NULL 留一个独立的值 id。

最后那句是全页的核心。"不用 65536"不是因为 65536 这个数字本身有什么问题，而是因为**属性向量里最大的那个 id 不是值 id，是 NULL id**。

### 第六步：65535 的算式，一步一步算

把注释翻译成算术。设一个块有 n 行、其中 d 个互不相同的非 NULL 值、并且这一列可空。

字典构建完之后，字典长度是 d，`null_value_id = d`。属性向量里出现的最大 id 就是 `null_value_id`，也就是 d。定长整数压缩器按这个最大值选宽度：不超过 `uint8_t` 上限用 1 字节，不超过 `uint16_t` 上限用 2 字节，否则 4 字节。

于是"用 2 字节"的条件是 `d <= 65535`。最坏情况是全列唯一，此时 `d = n`，条件变成 `n <= 65535`。反过来说：n 取 65536 时，d 最多也是 65536，NULL id 就是 65536，超出 `uint16_t` 上限，属性向量整体跳到 4 字节——**一个值都没多存，宽度翻倍**。

这正是注释里"65535 个值 + 1 个 NULL = 65536 个 id，刚好填满 16 位"的意思。16 位能表示 65536 个不同 id（0 到 65535），最坏情况要占掉 65536 个（65535 个真实值 id 加 1 个 NULL id），正好用满。多一行就溢出，少一行就浪费。65535 是这道不等式唯一的整数解。

### 第七步：`null_value_id` 就是 `dictionary->size()`

这句在 `dictionary_encoder.hpp` 里，写法朴素得像随手写的：

```cpp
const auto null_value_id = static_cast<uint32_t>(dictionary->size());
```

它前面刚刚做完 `sort` + `unique` + `shrink_to_fit`，所以这里的 `size()` 就是去重后的真实值个数 d。后面回填属性向量时，遇到 NULL 就写 `null_value_id`，遇到值就写 `_get_value_id` 算出来的位置。再往后传给压缩器的是 `{max_value_id}`，而 `max_value_id` 被显式赋成 `null_value_id`——注释把理由写了：真实值的 id 最大只到 d-1，是 NULL 把这个上界抬到了 d。

这一段是"65535 预算"真正的落地点。`Chunk::DEFAULT_SIZE` 只是一个建议值，`null_value_id` 才是把建议值翻译成"多少位"的那一步。中间的联系完全是间接的：常量 → 段容量 → 块行数 → 字典长度 → NULL id → 属性向量宽度。

### 第八步：宽度决策落在压缩器的三行分支上

`FixedWidthIntegerCompressor::_compress_using_max_value` 用一个三级 `if` 把 `max_value` 映射成宽度：

```cpp
if (max_value <= std::numeric_limits<uint8_t>::max()) { ... uint8_t ... }
if (max_value <= std::numeric_limits<uint16_t>::max()) { ... uint16_t ... }
return _compress_using_uint_type<uint32_t>(alloc, vector);
```

注意它是拿 `max_value` 与其类型上限比，而不是拿 `max_value` 的位数比。`65535` 恰好等于 `uint16_t` 的上限，所以 `d = 65535` 落在第二档，`d = 65536` 掉到第三档。这个边界是闭区间，差一个整数就是 2 字节与 4 字节的差别。

也注意它优先用 `meta_info.max_value`，只有没给时才扫一遍求最大值。编码器给了，所以生产路径上这次扫描是省掉的——这也是为什么 `DictionaryEncoder` 要显式传 `max_value_id`，而不是让压缩器自己发现。

### 第九步：第一条传播路径——`ValueSegment` 的默认参数

`DEFAULT_SIZE` 最常见的一次出现，是 `ValueSegment` 构造函数的默认实参：

```cpp
explicit ValueSegment(bool nullable = false, ChunkOffset capacity = Chunk::DEFAULT_SIZE);
```

所以 `std::make_shared<ValueSegment<int32_t>>()` 这个最简形式造出来的段，容量就是 65535。测试里大量这么写，生产路径则由 `append_mutable_chunk` 显式传 `_target_chunk_size`。

这条默认值有一个副作用值得记住：**它让"没传预算"与"传了 65535"变成同一件事**。于是任何忘记传预算的调用点都不会立刻失败，而是悄悄拿到默认预算——这在测试里是方便，在需要不同块大小的场景里是隐患。源码里唯一的显式覆盖出现在表这一侧，`ValueSegment` 自己从不检查这个数字是否合理。

### 第十步：`ValueSegment` 构造函数只 reserve，不 resize

拿到容量之后，段的构造函数做两件事：

```cpp
_values.reserve(capacity);
if (nullable) { _null_values = pmr_vector<bool>(); _null_values->reserve(capacity); }
```

`reserve` 只把内存要过来，`size()` 仍然是 0。所以"块造好了"与"块里有行"是两个状态：前者容量已满额、后者长度为零。这个区别是后面所有并发设计的前提——段的内存地址在造段那一刻就定死了，追加只是把 `size` 推上去，不会触发重分配，也就不会让别的线程手里的裸指针失效。

可空列还要多要一份 `pmr_vector<bool>` 的容量。这份容量按位分配，`memory_usage` 里算它的时候用 `capacity() / CHAR_BIT`。注意"两个向量的容量要对得上"这条检查不在这个构造函数里，而在另一个"直接收现成两个向量"的构造函数末尾；那里的断言只写"值向量容量不超过空值向量容量"，注释解释了为什么不判等：`vector<bool>` 的容量语义与普通向量不同，判等会误伤。用默认预算造段这条路径上，两者都由同一个 `capacity` 调 `reserve`，天然对齐。

### 第十一步：`resize` 的断言把"预算"变成"能力"

`ValueSegment::resize` 是插入路径真正调用的函数，它的 Debug 断言是整条预算链条上唯一的强制点：

```cpp
DebugAssert(size > _values.size() && size <= _values.capacity(),
            "ValueSegments should not be shrunk or resized beyond their original capacity");
```

两个条件各有含义：不能缩小（插入只增不减），不能超过容量（否则这次 `resize` 会触发重分配）。后者正是"预算必须一次要够"的强制表达。`Insert` 算子在锁外拿到段指针之后按指针写数据，如果 `resize` 中途搬了家，那些指针全部悬空——所以这里宁可断言失败，也不允许静默增长。

注意断言的对照物是 `capacity()`，不是 `DEFAULT_SIZE`。这印证了前面那句"预算不是上限"：一个用 100 行容量造出来的段，`resize` 到 101 行照样会失败，但这个失败与 `DEFAULT_SIZE` 无关。常量只是默认值，容量才是事实。

### 第十二步：第二条传播路径——`Table` 的 `value_or`

`Table` 的构造函数用一行把"可选预算"消解成确定值：

```cpp
_target_chunk_size(type == TableType::Data ? target_chunk_size.value_or(Chunk::DEFAULT_SIZE) : Chunk::MAX_SIZE),
```

数据表没给预算就用 `DEFAULT_SIZE`，引用表一律用 `MAX_SIZE`。这行之后，`_target_chunk_size` 在整个 `Table` 的生命周期里不再是"未设置"，所有读它的地方都不用判空。三个 `DebugAssert` 紧跟着把它框住：不得超过 `MAX_SIZE`、引用表不许设预算、设了就必须大于零。

然后 `append_mutable_chunk` 把这个数传给每个新段的构造，`MvccData` 也用同一个数分配。于是"一个块最多多少行"这个数字同时约束了两处：段的容量与 MVCC 向量的长度。两处不相等会立刻出事——段里写得下第 65535 行，`set_begin_cid` 却已经越界。

### 第十三步：第三条传播路径——算子自己的输出块大小

`DEFAULT_SIZE` 还散落在执行层，作为"算子输出表切成多大的块"的默认值。聚合哈希按它算输出块数、`Validate` 按它切并行任务、`IndexScan` 按它切位置列表、`Sort` 与 `UnionPositions` 用它当输出块大小，连哈希连接都拿它乘二当探测端每块的行数。

这些用法与存储层的语义并不完全相同：存储层用它决定"预留多少"，执行层用它决定"切多碎"。共用同一个常量是一种有意的耦合——**如果输出块大小与存储块大小脱节，写回存储时就会频繁遇到"半个块"**。代价是这个常量变成了一个跨层参数：想调它，得同时评估存储预留、字典宽度、并行粒度三件事，任何一件都不能单独优化。

### 第十四步：`MAX_SIZE` 与 `DEFAULT_SIZE` 的分工

两个常量经常被混着看，其实职责相反。`DEFAULT_SIZE` 是**建议**：新段预留多少行，可以被表参数覆盖，也可以被算子无视。`MAX_SIZE` 是**天花板**：4294967294，由 32 位偏移与"最后一个偏移留给引用段的 NULL 哨兵"共同决定，任何表都不能越过。

引用表被填成 `MAX_SIZE`，效果是"这个块永远不满"。填 0 会让任何 `size() >= 预算` 的判断立刻成立；填 `MAX_SIZE` 则让判断永远不成立，语义上最接近"不适用"。同时 `target_chunk_size()` 里有一条 `DebugAssert(_type == TableType::Data)`，把"引用表不该问这个数"变成可执行约束——两个常量在两个方向上各守一边。

### 第十五步：`migrate` 为什么要重建整个段容器

段容器是 `pmr_vector`，它的分配器绑在一个内存资源上。要给一个块换 NUMA 节点，没法原地改分配器——`pmr_vector` 一旦构造就带着自己的资源。所以 `migrate` 的做法是新建一个绑到目标资源的容器，让每个段用 `copy_using_memory_resource` 复制一份，最后整体替换：

```cpp
auto new_segments = Segments(&memory_resource);
for (const auto& segment : _segments) { new_segments.push_back(segment->copy_using_memory_resource(memory_resource)); }
_segments = std::move(new_segments);
```

两个细节。第一，函数开头有一条硬失败：带索引的块不能迁移。索引对象持有着段指针，段被复制成新对象之后索引就指错了地方，所以这条路径干脆不支持。第二，`_segments` 的替换是一次整体移动，不是逐个槽位原子替换——迁移期间的读者会看到旧容器或新容器，但源与目标不共享段对象，所以不存在"一半新一半旧"的中间状态。

这段代码同时回答了"为什么段容器必须是 `pmr_vector` 而不是 `std::vector`"：没有这层，迁到另一块 NUMA 内存就只能靠"拷贝整个块再替换指针"，而块的持有者是 `shared_ptr`，替换意味着要通知所有持有者——那已经超出单块的职责了。

## 一次操作里数据怎么变

拿一张三列的表走一遍：`a` 是 `int32_t`、`b` 是可空 `int32_t`、`c` 是 `pmr_string`，块预算用默认的 65535，不开 MVCC。只追踪段容器本身。

| 步 | 动作 | `_segments` 长度 | 段 0（`a`）的 size / capacity | 段 1（`b`）的空值向量 |
|---|---|---|---|---|
| 0 | 尚未建块 | 0 | 无 | 无 |
| 1 | `append_mutable_chunk` 造段 | 3 | 0 / 65535 | 已预留 65535 位，size 0 |
| 2 | 构造函数断言通过 | 3 | 0 / 65535 | 同上 |
| 3 | `resize(20000)` | 3 | 20000 / 65535 | 同步 resize 到 20000 |
| 4 | 锁外写值 | 3 | 20000 / 65535 | 写入的 NULL 位被置真 |
| 5 | 插满 65535 行 | 3 | 65535 / 65535 | 65535 |
| 6 | 编码器替换段 | 3（槽位 0 换成字典段） | 字典段，行数仍 65535 | 段 1 可能仍是值段 |

三点值得留意。**第一步到第五步之间容器长度一点没变**：段的数量由列数决定，与行数无关，追加只改段的内容。**第六步换的是指针不是结构**：`replace_segment` 之后容器长度还是 3，下标含义还是列号，唯一变化的是槽位 0 指向一个不同的对象。**空值向量从第一步就预留好了**：它不是"遇到第一个 NULL 才创建"，而是在造段时就按同一个预算要了容量，所以后面的 `set_null_value` 永远不需要分配。

### 如果把预算从 65535 改成 100000

同一张表、同样插满 100000 行，把预算换成 100000，两件事同时变化。段的内存变大：每一列的 `capacity` 从 65535 涨到 100000，三列加起来多出的部分是实打实的常驻内存，即使一行都没写。压缩变差：`c` 列如果走字典编码，最坏情况下字典长度能到 100000，NULL id 也随之到 100000，超过 `uint16_t` 上限，属性向量从每行 2 字节变成每行 4 字节——**压缩后的体积直接翻倍**。

这笔账决定了为什么默认值不肯往上走一点点。65535 是"行数上限"与"属性向量宽度"两条曲线的交点：再往下走，浪费压缩机会；再往上走一格，宽度翻倍。而它之所以不是 65536，只因为属性向量里还要留一个位置给 NULL。

还有一件在这张表里看不出来、但必须记住的事：上表第 4 步"锁外写值"阶段，段容器的长度仍然不变，但**段的内部内容正在被并发改写**。写者手里拿的是第 3 步 `resize` 之后从槽位里取出的那个 `shared_ptr`，它指向的对象在这一刻是稳定的；如果此时后台编码任务恰好把槽位换成了别的段，写者不会受影响——它写的是旧对象，而这个旧对象已经不再被任何新的读者看见。这不是数据丢失，而是"这一块还没到可编码的状态"这个前提被破坏了。所以编码任务只在块封成不可变之后才被调度，段容器的原子替换能力是为"替换之后旧读者平稳退出"准备的，不是为"读写同时进行"准备的。

<figure class="wiki-viz" data-viz="default-size-propagation" data-kind="graph-relate" data-title="DEFAULT_SIZE 的三条传播路径：ValueSegment 默认参数、Table 的 value_or、算子的输出块大小"></figure>

## 关键取舍

### 取舍一：一个全局常量管所有表，而不是按数据分布自适应

放弃的是"每张表都拿到最合适的块大小"。65535 对宽表和窄表一视同仁，对一亿行的表和六万行的表也一视同仁；注释里那句"欢迎重新评估"其实是承认这个数字来自一次 2010 年代的实测。

换来的是两件可预测性。第一，**段的容量在造块那一刻确定**，块的内存占用没有随数据变多而抖动的空间，内存估算、NUMA 迁移、批量导入的批大小都能按这个数算。第二，**压缩宽度可预算**：只要坚持 65535，任何唯一列在字典编码后都落在 2 字节一档，优化器不需要为"某些块宽、某些块窄"做特判。自适应块大小会让每块的编码宽度不同，而宽度是模板参数——那就意味着同一列的不同块属于不同的 C++ 类型，整个执行层的类型擦除都要重做一遍。

### 取舍二：预算是"一次要够"，而不是"按需增长"

放弃的是"空块几乎不占内存"。一张表刚建好、最后一个可变块是空的，但它已经占着 65535 行乘列宽的空间；块越多，这笔空账越大。

换来的是插入路径上**没有重分配**，而这是并发正确性的前提，不只是性能优化。`Insert` 分两阶段：锁内占位并 `resize`，锁外按裸指针填值。如果允许段在锁外增长，重分配会把别的线程手里的指针全部变成野指针；要修就得把整个拷贝阶段塞回锁里，锁的粒度从"占位"退化成"拷贝"，并发的全部收益归零。所以这条取舍的真实代价不是内存，而是"必须提前知道块多大"——这也是 `DEFAULT_SIZE` 必须存在的原因。

### 取舍三：段容器装 `shared_ptr`，而不是装段本体

放弃的是内存局部性与一次间接寻址。`_segments` 里每个元素都是一个控制块加一个指针，取一个段要先跳两次；如果容器直接装 `AbstractSegment`，按列取段就是一次偏移计算。对一个每行都要按列取段的扫描算子来说，这是实打实的开销。

换来的是三件事同时成立：**编码可以原地替换**（换指针而不是搬对象）、**旧段在替换后仍然存活**（读者手里的引用不会悬空）、**段可以在块之间共享**（`Import` 直接把一个块的段列表交给另一个块）。如果容器装本体，"替换"就只能是移动赋值，而移动赋值会改掉读者正在读的那个对象——那不是并发问题，是语义问题。

## 边界与常见误解

**误解一：以为 `DEFAULT_SIZE` 是 `Chunk` 的属性。** 不是。`Chunk` 的构造函数不接受任何"目标大小"参数，它连这个常量的名字都不在自己的成员里出现。常量的两个真实入口是 `ValueSegment` 的构造参数默认值与 `Table` 的 `value_or`。一个直接 `Chunk{segments}` 造出来的块与 65535 毫无关系。

**误解二：以为 65535 是 65536 的笔误。** 不是。65536 会让最坏情况下的 `null_value_id` 等于 65536，超出 `uint16_t` 上限，属定长整数向量从 2 字节跳到 4 字节。65535 是"行数不超过 65535"这道不等式唯一的整数解，差一就翻倍。

**误解三：以为 `MAX_SIZE` 是"偏移的上限"。** 它是**行数**的上限（4294967294，即 `uint32_t` 最大值减一）。行数取到这个数时，最大合法偏移是 4294967293，而 `uint32_t` 最大值那个位置由 `INVALID_CHUNK_OFFSET` 占着，它是 `RowID` 的空值标记——`RowID::is_null()` 只比较偏移这一位，比整体比较便宜。如果允许行数逼近 4294967295，合法偏移就会与这个哨兵撞车。

**误解四：以为 `_segments` 是 `std::vector<std::shared_ptr<AbstractSegment>>`。** 不是。它是 `pmr_vector`，分配器绑在内存资源上；正是这层让 `migrate` 能把整块搬到另一块 NUMA 内存而不惊动任何持有者。另外，"元素是 `shared_ptr`"这件事本身也不是随手写的：它同时支撑了编码替换、读者存活与段共享。

**误解五：以为段容器会随着插入而变长。** 不会。容器长度等于列数，从造块那一刻就定死了；插入改的是段内部向量的 `size`。所以"块有几列"是常数时间，"块有几行"是回读第 0 个段。

**误解六：以为 `DEFAULT_SIZE` 也约束引用表。** 不约束。引用表在 `Table` 构造时把预算填成 `MAX_SIZE`，效果是"永远不满"；它的段是位置列表，不预留值容量，字典编码也与它无关。`ValueSegment` 的默认参数对引用段不生效，因为引用段根本不是 `ValueSegment`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/lib/storage/chunk.hpp` | `Segments` | 段容器类型：`pmr_vector<shared_ptr<AbstractSegment>>`，下标即列号 |
| `src/lib/storage/chunk.hpp` | `_segments` | 唯一的段入口，长度即列数，行数不回存 |
| `src/lib/storage/chunk.hpp` | `DEFAULT_SIZE` | 65535，以及"为什么不是 65536"的两段注释 |
| `src/lib/storage/chunk.hpp` | `MAX_SIZE` | 4294967294，32 位偏移与 NULL 哨兵共同决定的天花板 |
| `src/lib/storage/chunk.hpp` | `column_count` | 直接由容器长度强转，隐含 65535 列上限 |
| `src/lib/storage/chunk.cpp` | `Chunk::Chunk` | 段非空、无空指针、引用段与 MVCC 互斥、全引用或全数据 |
| `src/lib/storage/chunk.cpp` | `Chunk::column_count` | `_segments.size()` 到 `ColumnCount` 的强转 |
| `src/lib/storage/chunk.cpp` | `Chunk::append` | 测试路径：按段序逐个追加，断言段数等于值数 |
| `src/lib/storage/chunk.cpp` | `Chunk::migrate` | 换分配器只能重建容器，带索引的块直接拒绝 |
| `src/lib/storage/value_segment.hpp` | `ValueSegment` | 构造参数的默认容量就是 `Chunk::DEFAULT_SIZE` |
| `src/lib/storage/value_segment.cpp` | `ValueSegment<T>::ValueSegment` | 只 `reserve` 不 `resize`，容量一次要够 |
| `src/lib/storage/value_segment.cpp` | `ValueSegment<T>::resize` | 断言不超过容量，把预算变成硬能力 |
| `src/lib/storage/dictionary_segment/dictionary_encoder.hpp` | `null_value_id` | 等于去重字典长度，把 NULL 顶到最大 id |
| `src/lib/storage/dictionary_segment/dictionary_encoder.hpp` | `max_value_id` | 显式赋成 NULL id，供压缩器选宽度 |
| `src/lib/storage/dictionary_segment/dictionary_encoder.hpp` | `uncompressed_attribute_vector` | 先建成 `uint32_t` 再压，宽度决策在后一步 |
| `src/lib/storage/vector_compression/fixed_width_integer/fixed_width_integer_compressor.cpp` | `_compress_using_max_value` | 三级分支：1 字节 / 2 字节 / 4 字节的边界 |
| `src/lib/storage/vector_compression/fixed_width_integer/fixed_width_integer_compressor.cpp` | `uint16_t` | 65535 落在第二档，65536 跳到第三档 |

## 参考

- [hyrise 官方仓库](https://github.com/hyrise/hyrise)：本文所有符号的出处，`src/lib/storage/` 与 `src/lib/storage/vector_compression/` 覆盖了从常量到宽度的整条链。
- [hyrise wiki：chunk-concept](https://github.com/hyrise/hyrise/wiki/chunk-concept)：`Chunk` 头注释直接指向这一页，是"段容器而非行容器"这条设计意图的上游说明。
- [cppreference：std::pmr::polymorphic_allocator](https://en.cppreference.com/w/cpp/memory/polymorphic_allocator)：解释 `Segments` 为什么是 `pmr_vector`，以及 `migrate` 为什么只能重建容器而无法原地改分配器。
- [cppreference：std::vector&lt;bool&gt;](https://en.cppreference.com/w/cpp/container/vector_bool)：`ValueSegment` 的空值向量是 `pmr_vector<bool>`，它的容量与代理引用语义正是构造函数里那条"不判等容量"断言的来源。

## 与主核 / AI 的关系

1. **常量的作用域要写清楚，否则它会被当成属性。** `DEFAULT_SIZE` 是 `Chunk` 的静态成员，但它不在任何 `Chunk` 实例的行为里生效。给 agent 描述一个类时，"这个常量归谁用"比"这个常量属于谁"更重要——前者决定改坏了谁会炸。
2. **预算类常量要能从注释反推出一道不等式。** 65535 的全部理由可以写成 `d + 1 <= 65536`。写不清算式的魔法数字，下一个人只敢原样复制，不敢动也不理解。
3. **"引用"型容器的浅拷贝语义要显式承认。** 段容器装满 `shared_ptr`，拷贝它不复制段；`Import` 正是靠这一点共享段。如果代码里假设容器的拷贝是深拷贝，就会出现"两个块同时改一个段"的幽灵 bug，而这种 bug 在 Debug 断言里几乎不可见。
4. **只增不减的容器要配一条"容量即能力"的断言。** `resize` 那句 `size <= capacity` 把内存布局的假设写成了可执行检查。没有它，"预算一次要够"就只是一句口头约定，某次调用点漏传参数就会在锁外悄悄重分配。
