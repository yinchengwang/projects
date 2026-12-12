---
project: hyrise
feature: table-chunk
title: Table 的水平切分与 chunk 容器
page_type: feature
schema_version: 2
refs:
  - path: src/lib/storage/table.hpp
    symbols: [append_chunk, append_mutable_chunk, target_chunk_size, _chunks, acquire_append_mutex]
  - path: src/lib/storage/table.cpp
    symbols: ["Table::append", "Table::append_mutable_chunk", "Table::append_chunk", "Table::remove_chunk"]
  - path: src/lib/storage/chunk.hpp
    symbols: [Chunk, DEFAULT_SIZE, MAX_SIZE, _segments, mark_as_full, try_set_immutable]
  - path: src/lib/storage/chunk.cpp
    symbols: ["Chunk::size", "Chunk::set_immutable", "Chunk::try_set_immutable"]
  - path: src/lib/storage/value_segment.hpp
    symbols: [ValueSegment]
  - path: src/lib/memory/zero_allocator.hpp
    symbols: [ZeroAllocator]
---

# Table 的水平切分与 chunk 容器

## 先讲个场景

你接到的任务很朴素：在内存里放一张 TPC-H 的 `lineitem`，六百万行、十六列，然后让一条只用到两列的查询跑起来。最直觉的存法是行存——一行十六个字段挤在一条记录里，六百万条记录排成一个数组。这样一次全表扫描要把六百万乘十六列的全部字节读一遍，而你只需要其中两列：剩下十四列的数据被搬进缓存、又原封不动地扔出去，带宽全花在没用的事情上。

换成列存，每一种列一条连续的数组，扫描就只碰那两条数组。听上去问题解决了，但新的麻烦立刻冒出来。一次 `INSERT` 追加一行，得往十六个列数组的末尾各写一个值——这不是"追加一条记录"，是"同时改十六个地方"。六百万行的列向量也没法整体替换：想让新数据对读者可见、想给这一块单独做压缩、想在某个事务把行都删完之后把它整块扔掉，都得有一个"可以拿来当单位的块"。而且如果一整列就是一个数组，两个线程往同一个数组末尾写，只能靠一把大锁。

HyRise 的答案是切两刀。第一刀沿行方向把表切成固定大小的 **Chunk**，第二刀在 Chunk 内部沿列方向切成 **Segment**。切完之后，扫描拿到列裁剪的好处——一个 Chunk 里只读需要的段；而 Chunk 这个单位又足够小，小到可以被整体压缩、整体标记为不可变、整体物理删除，也可以让两个线程各写各的块。这一页讲的就是这一刀怎么落下去：Table 这个类到底存了什么、块是怎么造出来的、为什么它的块容器不是 `std::vector`、以及一个"满了"的判断落在哪一行代码上。

## 一句话职责

`Table` 只保存列定义、表类型、是否用 MVCC 和一个块大小预算，**一行行数据都不直接持有**；它按 `_target_chunk_size` 把行水平切成 `Chunk`，每个 Chunk 内每列对应一个 `Segment`，所有块装在 `tbb::concurrent_vector<std::shared_ptr<Chunk>, ZeroAllocator<std::shared_ptr<Chunk>>>` 里，逐槽用 `atomic_load` / `atomic_store` 读写，物理删除只把槽位置空、从不搬移。

## 机制是什么

### 它解决什么

三件事，每件都对应一个具体的性能或正确性收益：

1. **列裁剪需要一个连续的物理基础**。一个 Segment 内部同类型的值是连续存放的 `pmr_vector`，扫描一条列向量就是一次线性遍历，没有指针追逐、没有变长解码。这是"只读两列就只搬两列"能成立的前提。
2. **分块是并行、压缩、失效三件事的公共交易单位**。算子可以按 Chunk 切开并行；不可变的 Chunk 可以交给后台 `ChunkCompressionTask` 把 `ValueSegment` 换成编码后的段；MVCC 的删除插件可以按 Chunk 判定"这一块已经没有可见行了"然后整块物理删掉。这三种操作都需要一个"粒度足够小、边界足够清楚"的东西，Chunk 就是它。
3. **追加写不能碰已经写好的数据**。新行只会进最后一个可变块，前面所有块一旦变成不可变就可以被任意多个读者并发读，不需要加锁。写者与读者在"块"这个粒度上自然分开，锁的范围就被压到"往表里加一个新块"这一小段。

### 它不解决什么

- **不做行号到位置的索引**。`Table` 没有任何"第 n 行在哪"的结构；一次按行号取值是把每个块的 `size()` 累加起来线性找到块，再在块内偏移。真正高效的路径是调用方自己拿着 `RowID`（块号加块内偏移）直接跳。
- **不保证块内有序**。`Chunk` 上的 `individually_sorted_by` 只是后来由排序或聚簇算子挂上去的元数据，Table 从不校验它，也不维护它。
- **不做编码**。Chunk 造出来时装的是 `ValueSegment`，编码是后台任务通过 `replace_segment` 原子换掉某个槽位的结果，属于另一条路径。
- **不提供事务语义**。可见性在 `MvccData` 里，`Table` 只负责把 `MvccData` 和块一起造出来、一起装上。
- **不做紧凑化**。物理删除留下的是空槽，不是搬移；槽位数只增不减。

### 上下游是谁

- **上游**：`StorageManager` 持有表的生命周期；`Insert` 算子是唯一会"追加新块"的执行期调用方，它先用 `acquire_append_mutex()` 拿锁占位，再在锁外拷贝数据；建表与测试路径走 `Table::append` 与 `append_mutable_chunk`。
- **下游**：`Chunk` 只认一个 `Segments`（`pmr_vector<std::shared_ptr<AbstractSegment>>`）；`AbstractSegment` 的具体实现（`ValueSegment`、各种编码段、`ReferenceSegment`）决定一个值怎么被读出来。
- **邻居**：`MvccDeletePlugin` 会在另一个线程里把某个槽位的 `shared_ptr` 换掉或置空——这是整个容器必须走原子访问的直接原因；执行引擎里的 `GetTable` 算子负责把 `nullptr` 槽位过滤掉，之后所有算子都可以假定拿到的块非空。

<figure class="wiki-viz" data-viz="table-chunk-ownership" data-kind="graph-relate" data-title="Table、Chunk、Segment 三层拥有关系：块容器里为什么会出现空槽"></figure>

## 数据结构长什么样

### 字段声明顺序：元数据在前，块容器在后

`Table` 的成员按语义排了两段。前四个是"这张表是什么"：

| 字段 | 类型 | 语义 |
|---|---|---|
| `_column_definitions` | `TableColumnDefinitions` | 列名、类型、是否可空，顺序即 ColumnID 顺序 |
| `_type` | `TableType` | `Data`（真实数据）或 `References`（位置列表） |
| `_use_mvcc` | `UseMvcc` | 是否给每个块配 `MvccData` |
| `_target_chunk_size` | `ChunkOffset` | 每个新块的段要预留多少行 |

第五个成员才是块容器 `_chunks`，之后依次是四组软约束、值聚簇列、表统计、`_append_mutex`、两种索引的统计信息、表级索引，最后是 `mutable std::optional<uint64_t> _cached_row_count`。这个顺序不是随手排的：构造函数初始化列表必须按声明顺序写，否则编译器会报重排警告；而把 `_chunks` 放在元数据之后，读代码时先知道"表长什么样"，再看到"数据装在哪"。

关键不在顺序，在**类型**。`_chunks` 不是 `std::vector<std::shared_ptr<Chunk>>`，而是 `tbb::concurrent_vector` 加一个自定义分配器。

### `_chunks` 为什么是这个类型

三个约束一起把容器选择逼死了：

1. **要能并发追加**。两个 Insert 算子可以同时往同一张表加块，`std::vector` 的 `push_back` 在扩容时会搬移全部元素，正在读旧地址的线程立刻悬空。
2. **槽位要能被单独原子替换**。物理删除就是把某槽位的 `shared_ptr` 置空，而读者可能正在读它。用 `std::atomic_store` / `std::atomic_load` 操作 `shared_ptr` 才有"读到的要么是旧值要么是新值、引用计数不会漏"的保证。
3. **分配器必须把内存清零**。`ZeroAllocator` 只是 `tbb::cache_aligned_allocator` 加一句 `memset` 归零。为什么要多这一句，见下面第五步——它是"未初始化槽位读起来等于空"的唯一来源。

### Chunk 里装的是段，不是行

`Chunk` 的私有成员只有十来个，但每一个都在讲一件事：

- `_segments`：`pmr_vector<std::shared_ptr<AbstractSegment>>`，长度等于列数。
- `_mvcc_data`：可为空。数据块在启用 MVCC 时非空；引用块必须是空——`Chunk` 构造函数里那条断言说得很明白，引用块隐式使用被引用表的 MVCC 信息。
- `_is_mutable` 与 `_reached_target_size`：两个 `std::atomic_bool`。**它们是两个独立状态**，一个说"还能不能写"，一个说"是否已到达目标行数、允许被改成不可变"。
- `_indexes`、`_pruning_statistics`、`_sorted_by`：都是"块变成不可变之后才允许挂"的附加信息。
- `_invalid_row_count`：被逻辑删除的行数，`const` 方法也能加，因为删算子拿的是 `shared_ptr<const Chunk>`。
- `_cleanup_commit_id`：MVCC 删除插件分两步走时用的标记，只能被设置一次。

### 三层，不是二维矩阵

容易把列存想成一张二维表：行是一个维度、列是一个维度，交点是一个值。实际结构是三层：`Table` 持有若干个 `Chunk`，每个 `Chunk` 持有若干 `Segment`，每个 `Segment` 持有这一列在**这一块里**的那些值。

所以"某个值"的坐标是三元组：块号、列号、块内偏移。这也解释了 `Chunk::size()` 为什么能写得那么短——最后一行直接返回第 0 个段的大小：

```cpp
ChunkOffset Chunk::size() const {
  if (_segments.empty()) {
    return ChunkOffset{0};
  }
  const auto first_segment = get_segment(ColumnID{0});
  return first_segment->size();
}
```

前面那个空段判断在正常构造下永远不成立（构造函数已经断言段列表非空），它防的是裸构造出来的半成品对象。真正要记住的是最后一行：块的行数**只由第 0 段决定**。

同一个块里所有段长度必须相等，否则"块有多少行"就没有答案。这条不变量在构造函数里被断言成"块不能没有段"，在 `append` 里被断言成"段数必须等于值数"。

### 空洞是数据结构的一部分

`chunk_count()` 返回的是 `_chunks.size()`，源码注释特意写明它是"最后一个块的编号加一"，而不是"活着的块数"。因为 `remove_chunk` 只做一件事：

```cpp
std::atomic_store(&_chunks[chunk_id], std::shared_ptr<Chunk>{});
```

槽位留在原地，值变成空。于是块号永不回收、永不重排，任何已经发出去的 `RowID` 都不会因为别的块被删而失效；代价是容器的"长度"和"内容"不再是一回事，所有遍历都必须先判空。

<figure class="wiki-viz" data-viz="table-fields" data-kind="struct-layout" data-title="Table 的字段声明顺序：四个元数据字段之后才是块容器，且容器类型不是 std::vector"></figure>

## 怎么实现的

### 第一步：构造函数只算预算，块容器留空

两个构造函数都走同一个初始化列表。第一个是主力：

```cpp
Table::Table(const TableColumnDefinitions& column_definitions, const TableType type,
             const std::optional<ChunkOffset> target_chunk_size, const UseMvcc use_mvcc, ...)
    : _column_definitions(column_definitions),
      _type(type),
      _use_mvcc(use_mvcc),
      _target_chunk_size(type == TableType::Data ? target_chunk_size.value_or(Chunk::DEFAULT_SIZE) : Chunk::MAX_SIZE),
      _table_indexes(table_indexes) {}
```

`_target_chunk_size` 那一行是整页第一个值得停下来的地方。它把三件事在一次求值里解决掉：数据表没给预算就用 `Chunk::DEFAULT_SIZE`；引用表一律用 `Chunk::MAX_SIZE`；给了一个可选值就用那个值。**从这一行往下，`_target_chunk_size` 再也不会是"未设置"状态**，所以后面所有读它的地方都不需要判空，也不需要写"如果没设就按默认"的兜底分支。

紧随其后是三条调试断言：预算不得超过 `Chunk::MAX_SIZE`；引用表不许设预算；设了就必须大于零。三条一起把非法输入挡在构造期，而不是等某次插入越界才炸。

第二个构造函数接一批现成的块，它委托给第一个（数据表传 `Chunk::DEFAULT_SIZE`、引用表传 `std::nullopt`），然后执行 `_chunks = {chunks.begin(), chunks.end()}`。这条路径是给算子输出表用的：先把 Chunk 全部造好，再一次性装进 Table，避免在 `concurrent_vector` 上反复追加——`append_chunk` 的注释明确推荐这种写法。

### 第二步：先按列定义造段，再拿段造块

`append_mutable_chunk()` 干的事就三步，但每一步都有讲究：

```cpp
void Table::append_mutable_chunk() {
  auto segments = Segments{};
  for (const auto& column_definition : _column_definitions) {
    resolve_data_type(column_definition.data_type, [&](auto type) {
      using ColumnDataType = typename decltype(type)::type;
      segments.push_back(std::make_shared<ValueSegment<ColumnDataType>>(column_definition.nullable, _target_chunk_size));
    });
  }
  ...
  append_chunk(segments, mvcc_data);
}
```

循环遍历的是 `_column_definitions`，所以段的下标顺序 **等于** 列定义顺序 **等于** ColumnID 顺序。这三个顺序始终是同一个，后面所有"按列号取段"的代码都靠这一点，任何一处打乱都只会在 Debug 断言里暴露、在 Release 里静默错位。

`resolve_data_type` 负责把运行期的 `DataType` 变体变成一个编译期类型 `T`，因为 `ValueSegment` 是模板——`ValueSegment<int32_t>` 和 `ValueSegment<std::string>` 是两个完全不同的类，值在内存里的排布也不同。表的列类型是运行期才知道的，所以这层"变体到模板"的转换必须在造段时做一次，之后整块的生命周期里都用具体类型。

### 第三步：段的容量是预留，不是预填

`ValueSegment` 的构造函数只有两行有效逻辑：

```cpp
ValueSegment<T>::ValueSegment(bool nullable, ChunkOffset capacity) : BaseValueSegment(data_type_from_type<T>()) {
  _values.reserve(capacity);
  if (nullable) {
    _null_values = pmr_vector<bool>();
    _null_values->reserve(capacity);
  }
}
```

注意是 `reserve` 而不是 `resize`。`reserve` 只把容量要过来，`size()` 仍然是零——块造出来的那一刻是"有预算但没行"的状态。这个区别决定了后面两件事：`Chunk::size()` 返回零，而 `ValueSegment::append` 里的断言 `size() < _values.capacity()` 已经在保护一块 65535 行的空间。

为什么必须先要容量而不是让它自然增长，理由写在 `Insert` 算子的注释里：增长会触发重分配，重分配会让已经发出去的段指针和裸数组指针全部失效，而插入的第二步是在**不持锁**的情况下按这些指针写数据的。预算不是优化，是并发正确性的前提。

### 第四步：MVCC 数据按同一个预算分配

如果表启用了 MVCC，还要再造一份 `MvccData`，参数是同一个 `_target_chunk_size`：

```cpp
mvcc_data = std::make_shared<MvccData>(_target_chunk_size, MAX_COMMIT_ID);
```

`MvccData` 内部把三组 `CopyableAtomic` 向量 `resize` 到同一个长度，构造时断言 `size > 0`。于是"一个块最多多少行"这个数字同时约束了两处：段的 `capacity` 和 MVCC 向量的长度。两处不相等会立刻出事——写第 65535 行时段还装得下，`set_begin_cid` 却越界。

### 第五步：块容器先占位、再原子填值

真正把块装进表的是 `append_chunk` 的最后两行：

```cpp
auto new_chunk_iter = _chunks.push_back(nullptr);
std::atomic_store(&*new_chunk_iter, std::make_shared<Chunk>(segments, mvcc_data, alloc));
```

为什么不写成一行 `_chunks.push_back(std::make_shared<Chunk>(...))`？因为 `tbb::concurrent_vector` 不保证"`size()` 报出来的元素已经构造完成"。源码注释直接引了 oneTBB 的文档：一个线程看到 `size()` 变成 n，不代表第 n-1 个元素已经写好。如果直接塞 `shared_ptr`，读者可能读到一个半构造的智能指针——指针字段还没写完、引用计数还没设，解引用就是崩溃。

分两步之后，`size()` 的增长与"槽位里有一个合法值"解耦了：先发布一个空槽（读者读到空，跳过），再把完整构造好的 `Chunk` 原子换进去（读者要么读到空、要么读到完整的块）。这是一次典型的"先占位后发布"，代价是多一次原子写，收益是读者永远不需要锁。

### 第六步：为什么这里必须是 ZeroAllocator

占位方案有个隐藏前提：`push_back(nullptr)` 之后那块内存里真的存着"空指针的位模式"。`tbb::concurrent_vector` 扩容时新分配的内存是未初始化的，如果不处理，空槽里躺着的是上一位使用者的垃圾字节，`atomic_load` 会把它当成一个 `shared_ptr`，引用计数一加就炸。

`ZeroAllocator` 就是为这一句话存在的：

```cpp
ValueType* allocate(std::size_t count) {
  ValueType* ptr = tbb::cache_aligned_allocator<ValueType>::allocate(count);
  std::memset(static_cast<void*>(ptr), 0, count * sizeof(ValueType));
  return ptr;
}
```

清零让"未初始化槽位"和"已删除槽位"在语义上合流：两者都是空指针，读者只需要一条判空规则。如果一个容器既会出现未初始化元素、又会出现被置空的元素，却不把两者统一成同一个可判定的值，那么每个读者都得先知道"这个下标有没有被初始化过"——那是另一种复杂度，且无法用一条断言表达。

### 第七步：`Chunk::size()` 只看第 0 段

前面提过这个实现，这里说它的后果。列存里"块有多少行"必须只有一个答案，而段是各自独立增长的。`Chunk::size()` 选择相信第 0 段，等价于宣布一条不变量：**同一块内所有段长度相同**。

这条不变量不是靠运行时检查维持的，而是靠三条约束：

- `Chunk` 构造函数断言段列表非空（空块连行数都无从谈起）；
- `Chunk::append` 断言 `_segments.size() == values.size()`，一次追加给每段各写一个值；
- `Insert` 算子用同一个 `new_size` 对所有段做 `resize`，而且是**倒着遍历列号**，让第 0 列的 resize 最后发生；每列 resize 之后紧跟一句 `std::atomic_thread_fence(std::memory_order_seq_cst)`，resize 之前的那段 MVCC 写（把新行的 `tid` 标给当前事务）后面也有一句。

最后那条是这一页里最容易被忽略的并发细节。注释把理由写得很直白：**第 0 段的 resize 就是"新行数对外可见"的那个动作**。如果它先发生，读者就会按新长度去读其它还没 resize 的段；如果 MVCC 的 `tid` 还没来得及写，读者又会看到一行"行数已经变长、但是不知道归谁管"的空白。两个栅栏一起把顺序钉死：先标 MVCC，再长段，最后才长第 0 段。

### 第八步：测试路径的 `Table::append` 怎样"满了就切"

生产路径由 `Insert` 算子控制，但 `Table::append` 是理解切块时机最短的一段代码：

```cpp
void Table::append(const std::vector<AllTypeVariant>& values) {
  auto last_chunk = !_chunks.empty() ? get_chunk(ChunkID{chunk_count() - 1}) : nullptr;
  if (!last_chunk || last_chunk->size() >= _target_chunk_size || !last_chunk->is_mutable()) {
    if (last_chunk && last_chunk->is_mutable()) {
      last_chunk->set_immutable();
    }
    append_mutable_chunk();
    last_chunk = get_chunk(ChunkID{chunk_count() - 1});
  }
  last_chunk->append(values);
}
```

三个条件任一成立就换块：没有块、最后一块已满、最后一块不可变。第二条和第三条看起来重复，其实覆盖了完全不同的场景——"已满"是容量到了，"不可变"是别人（压缩、或者另一个插入事务）把它封了，此后再往里写就是错的。

顺序也重要：**先 `set_immutable` 再建新块**。反过来的话，旧块会永远停在可变状态，压缩任务永远等不到它、`max_begin_cid` 永远算不出来，而新块已经在接收数据——两个可变块同时存在，`last_chunk` 的语义就失去了。

### 第九步：Insert 算子先占位再拷贝，锁只保护占位

生产路径把"造块"和"写数据"拆成两个阶段，中间放锁：

```cpp
{
  const auto append_lock = _target_table->acquire_append_mutex();
  ...
  if (!target_chunk->is_mutable() || target_chunk->size() == target_size) {
    _target_table->append_mutable_chunk();
    ++target_chunk_id;
    target_chunk = _target_table->get_chunk(target_chunk_id);
  }
  ...
  value_segment->resize(new_size);
}
```

锁由 `acquire_append_mutex()` 返回一个 `std::unique_lock<std::mutex>`，作用域结束自动释放。锁内只做两件事：算出这一批要往哪个块的哪个区间写（`_target_chunk_ranges` 记下区间），以及把段 `resize` 到新长度。真正的数据拷贝在锁外做，因为拷贝慢、占位快——注释把这层意图写得很直白。

锁外拷贝还有一个隐含要求：区域内每一行的位置必须已经确定，且不会被别的插入者改动。这就是为什么占位必须先做、也是为什么 `resize` 那条断言写得那么硬：

```cpp
Assert(value_segment->values().capacity() >= new_size, "ValueSegment insufficiently pre-allocated.");
```

如果谁用一个比 `target_chunk_size` 更小的预算建了段，插入会在这里失败，而不是悄悄触发一次重分配、把别的线程手里的指针变成野指针。

### 第十步：从"满了"到"不可变"要经过两个标志

`Chunk` 上有两个独立的原子布尔量，容易看成一个：

- `mark_as_full()` 设置 `_reached_target_size`，实现是一句 `Assert(!_reached_target_size.exchange(true), ...)`，即只允许设置一次。它回答的是"这一块还该不该接收新行"。
- `try_set_immutable()` 设置 `_is_mutable`，前提是三个条件全成立：

```cpp
if (!_reached_target_size || !is_mutable() || _mvcc_data->pending_inserts() != 0) {
  return false;
}
```

即：已经满了、还是可变的、没有在途的插入事务。第三个条件是这个三段式存在的理由——块满了但某个 Insert 事务还没提交，它的数据已经写在段里、可见性还没定；这时封块，`max_begin_cid` 就会在数据尚未生效时被算出来。所以封块的动作被推迟到"最后一个在途插入提交或回滚"那一刻，由 `deregister_insert` 触发：

```cpp
const auto active_inserts = mvcc_data->deregister_insert();
if (active_inserts == 0 && chunk->try_set_immutable()) {
  std::make_shared<ChunkCompressionTask>(table, chunk_id)->schedule();
}
```

谁是最后一个走的谁负责封块，封成功的那一个顺手把压缩任务丢给后台。用 CAS 而不是加锁，是因为"最后一个"这个身份本身就是由计数器的原子减一决定的，不需要额外的互斥。

### 第十一步：封块时顺手把 `max_begin_cid` 算出来

`set_immutable()` 除了把 `_is_mutable` 从真翻成假，还会在块启用 MVCC 且 `max_begin_cid` 仍是初始值时扫一遍所有行的 `begin_cid` 取最大值，再原子地抬上去。不这么做，验证阶段就必须每次重新逐行取值——那是每次事务提交都要付的代价。

它同时有两条断言：块不能是空的（空块的 `max_begin_cid` 无从计算），算完之后不能还是 `MAX_COMMIT_ID`（那意味着块里还有未提交的行）。第二条实际上是在守卫"封块时机"这个不变量：只要封块被推迟到最后一个在途插入结束，这条断言就不会被触发。

### 第十二步：`remove_chunk` 留空洞，`chunk_count` 不缩水

物理删除的实现只有一行原子写，但前面有一条调试版的前置检查：块必须已经被逻辑删除干净（`invalid_row_count() == size()`），且必须是数据表。删完之后 `_chunks` 的长度一点没变。

这个选择换来了两个确定的性质：块号稳定，任何在执行计划里流传的 `RowID` 都不会因为别的块被删而指向错误数据；遍历时"下标"与"内容"解耦，读者只需要一条判空。代价是所有遍历都必须写那个 `if (!chunk) continue;`。

### 第十三步：所有"按行号找值"的地方都得跳过空洞

`row_count()` 是累加每个非空块的 `size()`；`get_row()` 与 `get_value()` 要先定位块再定位偏移：

```cpp
const auto current_size = chunk->size();
row_counter += current_size;
if (row_counter > row_number) {
  const auto variant = (*chunk->get_segment(column_id))[ChunkOffset{...}];
  ...
}
```

块内偏移的算法是 `row_number + current_size - row_counter`，即"把累加超出目标行号的那部分减回去"。这段代码同时也是"两级寻址"最直白的说明：表的行号空间是**虚拟的、拼接出来的**，底层根本没有一条横跨全表的行数组。任何按行号随机访问的调用都要付一次线性扫描，所以 `get_value()` 一进来就有一句 `PerformanceWarning`。

引用表还额外缓存了行数——`_cached_row_count` 是 `mutable` 的 `optional`，因为引用表建成之后不再变化，缓存一次就够；`DebugAssert` 会核对缓存与重算结果是否一致，防止这个假设被悄悄破坏。

### 第十四步：引用表为什么把预算填成 `MAX_SIZE`

`Chunk::MAX_SIZE` 的定义是 `ChunkOffset{std::numeric_limits<ChunkOffset::base_type>::max() - 1}`。`ChunkOffset` 本体是 `uint32_t`，所以这个值是 4294967294——最大值减一。注释说明理由：**最后一个偏移是留给 `ReferenceSegment` 里表示 NULL 的哨兵值的**，合法行号不能占用它。

引用表不写数据，`_target_chunk_size` 对它没有意义，但字段不能填零：零会让任何"`size() >= 预算`"的判断立刻成立。填 `MAX_SIZE` 的效果是"这个块永远不满"，语义上最接近"不适用"；同时 `target_chunk_size()` 里有一条 `DebugAssert(_type == TableType::Data)`，把"引用表不该问这个数"变成可执行约束。

顺带说清楚那个常量的真实名字：`Chunk` 里的是 `MAX_SIZE` 与 `DEFAULT_SIZE`，源码里**没有**叫 `MaxChunkSize` 的符号；`DEFAULT_SIZE` 也不是 65536 而是 65535，注释解释了原因——字典编码会给 NULL 单独留一个值 id，所以刚好卡在 16 位能表示的范围里，多一行就会把定长整数向量顶到 32 位。

## 一次操作里数据怎么变

拿一张空表走一遍：两列（`int32_t` 的 `a`、可空的 `int32_t` 的 `b`），不开 MVCC，块大小用默认的 65535。先追加 65535 行，再追加 1 行。

| 步 | 动作 | `_chunks` 槽位 | 块 0 的 `a` 段 | 块 1 的 `a` 段 |
|---|---|---|---|---|
| 0 | 建表 | 0 个槽 | 不存在 | 不存在 |
| 1 | 第 1 次追加，`last_chunk` 为空 | 1 个槽，块 0 容量 65535 | size 0，capacity 65535 | 不存在 |
| 2 | 追加到第 65535 行 | 1 个槽 | size 65535，满了 | 不存在 |
| 3 | 第 65536 次追加，`size >= 预算` 成立 | 1 个槽，块 0 被 `set_immutable` | size 65535，`_is_mutable` 为假 | 不存在 |
| 4 | `append_mutable_chunk()` | 第 2 个槽先置空、再填入块 1 | 同上 | size 0，capacity 65535 |
| 5 | 写入最后一行 | 2 个槽，两个块都活着 | 同上 | size 1 |

三点值得留意。**第一步到第二步之间没有任何新块**——`capacity` 一开始就是 65535，追加只是把 `size` 从 0 推到 65535，一次重分配都没有。**第三步的封块发生在造新块之前**，所以任何时刻最多只有一个可变块。**第六万五千五百三十六行落在第二个块的第 0 个偏移上**，行号空间是拼出来的，与物理位置没有任何线性关系。

表中"块 0 的 `a` 段"那一列还漏了一件事：`a` 与 `b` 两段的 `size` 必须同步推进。追加一行时，`Table::append` 把同一个值列表交给 `Chunk::append`，后者遍历 `_segments` 逐个 `append`；任何一段写失败或数量对不上，都会在 Debug 断言里当场炸掉。所以"块有多长"这个问题在整个追加过程中只有一个正确答案，不存在"A 列已经 65535 行、B 列还差一行"的中间态。生产路径用 `resize` 而非 `append` 达成同一效果，一次把一段区间全部拉开，再在锁外逐行填值。

### 如果中间删掉一个块会怎样

假设这两个块里的第 0 块被 `MvccDeletePlugin` 判定为全部行都已失效，于是先逻辑删除（`invalid_row_count` 涨到 65535），再物理删除（槽位 0 置空）。此时 `chunk_count()` 仍然是 2，`row_count()` 降到 1，`get_chunk(0)` 返回空指针，而 `last_chunk()` 依然稳定地指向块 1。

第 1 块的块号**没有变化**，任何已经发出去指向块 1 的 `RowID` 依然有效；但"第 1 行的值"现在落在块 1 的第 0 个偏移上，而不是原先的块 0 里。**行号是逻辑坐标、`RowID` 是物理坐标**，删块只改变前者，后者只有重编号才会变——而这张表从不重编号。这就是"留空洞"换来的东西：块号是稳定标识，不是数组下标。

<figure class="wiki-viz" data-viz="chunk-space-scale" data-kind="space-scale" data-title="target_chunk_size 决定段的预留容量：容量恒定，占用随插入增长，满了就换块"></figure>

## 关键取舍

### 取舍一：块大小固定 65535，而不是按数据分布自适应

放弃的是"每张表都能拿到最合适的块大小"。65535 这个数字来自单线程 TPC-H SF1 上的实测最优，注释也承认"欢迎重新评估"；但它对宽表和窄表一视同仁，对超大表和小表也一视同仁。

换来的是两件实在的东西。第一是**段内值 id 的位宽可控**：唯一列在一万行以内时字典只需要十几位编码，65535 让定长整数向量稳定停在 16 位；如果块大小随手设成十万，字典 id 就要 32 位，压缩收益直接腰斩。第二是**容量可预测**：每块的内存占用在造块那一刻就确定，没有"随着数据变多而慢慢变大"的抖动。

### 取舍二：块容器用 `concurrent_vector`，而不是 `std::vector`

放弃的是连续内存和缓存友好。`concurrent_vector` 的元素不是整体连续存放的，按下标访问要经过分段索引，比 `vector` 多一层间接；对一个"经常遍历全部块"的算子来说，这是实打实的开销。

换来的是并发追加与按槽原子替换。`std::vector` 扩容要搬移全部元素，搬移期间任何持有旧地址的线程都会读到悬空指针；而"物理删除某一块"这个动作在 `vector` 上只能靠搬移实现，那会让块号失效。**用一点遍历开销换掉"块号永不失效"这个保证，是这一层最重要的一笔交易**。

### 取舍三：删除留空洞，不搬移

放弃的是紧凑。一张表删掉大量块之后，`_chunks` 里可能大半是空槽，容器的长度远大于活着的块数；遍历的成本与"历史上曾经有过多少块"相关，而不是与"现在有多少块"相关。

换来的是块号稳定。执行计划里的 `RowID`、索引里的位置、MVCC 清理事务记下的块号，全都可以长期有效。搬移意味着所有外部持有者都要被通知重编号——那是一套分布式一致性问题，而空洞只是一种遍历成本。

### 取舍四：预分配 `reserve`，而不是按需增长

放弃的是"空块几乎不占内存"。一个刚造出来的块，`size` 是 0，但 `capacity` 已经是 65535 行，这段内存确实已经要过来了；对一张有一千个块的表，这笔预算是实打实的。

换来的是插入路径上**没有重分配**。重分配会让裸数组指针和段指针失效，而插入的第二步正是在锁外按这些指针写数据；如果允许增长，锁外拷贝就必须重新加锁，那整个"先占位再拷贝"的并发设计就崩了。预分配不是内存优化，是锁粒度的前提。

## 边界与常见误解

**误解一：以为 Chunk 是"一批行的副本"。** 不是。Chunk 是切分后的**唯一**存放位置，表里没有第二份行数据。`Table::get_row()` 之所以能拼出一整行，是因为它临时从各个段里取值组装，不是因为它有一份行视图。理解这一点才能明白为什么"改一行"必须写到具体的段里。

**误解二：以为 `_target_chunk_size` 是硬上限。** 它不是 `Chunk` 的性质，只属于 `Table`；`Chunk` 完全不知道自己的"目标大小"是多少。上限出现在两个地方：`ValueSegment::append` 里的 `size() < capacity()` 断言，和 `Table::append` / `Insert` 里"满了就换块"的判断。用 `append_chunk` 直接塞进一个更大的块是合法的，只要段的容量撑得住；真正不可越过的是 `Chunk::MAX_SIZE`，那是 32 位偏移与 NULL 哨兵共同决定的架构上限。

**误解三：以为 `chunk_count()` 就是活着的块数。** 它是槽位数（最后一个块号加一），包含被物理删除后留下的空槽。源码注释特意点明这一点，还挂了一个议题号，说明这是被踩过的坑。要数真块得自己遍历判空。

**误解四：以为 `Table` 用锁保护 `_chunks`。** 没有。`_chunks` 本身是并发容器，元素访问走 `std::atomic_load` / `std::atomic_store`。`_append_mutex` 保护的不是容器，而是"算区间、占位"这段逻辑的串行化——它保证两个 Insert 算子不会算出重叠的写入区间。把这两件事混起来，就会误以为读操作也要拿 `_append_mutex`。

**误解五：以为块满了就能立刻变成不可变。** 不能。要先由 `mark_as_full()` 打上"到达目标大小"，再由最后一个退出的插入事务通过 `try_set_immutable()` 真正封块。中间隔着 `pending_inserts()` 这个计数器，因为数据已经写进段里、可见性还没定的那个窗口必须被尊重。

**误解六：以为 `remove_chunk` 会把后面的块往前挪。** 不会。它只把槽位置空，`chunk_count()` 一点不变。这是为了让块号成为稳定标识，代价是所有遍历都要判空。

**误解七：以为引用表也有块大小预算，只是没用到。** 引用表构造时 `_target_chunk_size` 被填成 `Chunk::MAX_SIZE`（4294967294），并且 `target_chunk_size()` 里有 `DebugAssert(_type == TableType::Data)` 直接拦住误用。填 `MAX_SIZE` 而不是 0，是为了让"永远不满"成为默认语义，而不是让每个比较都立刻成立。

**误解八：以为默认块大小是 65536，因为 2 的 16 次方更整齐。** 是 65535。注释写得清楚：字典编码给 NULL 单独留了一个值 id，用 65535 才能在"唯一列"场景下让定长整数向量稳定停在 16 位；多一行就顶到 32 位，压缩率直接掉。

**误解九：以为同一个块里各段长度可以不同。** 不行。`Chunk::size()` 只看第 0 段，所以长度不等会让"块有多少行"这个最基本的问题失去答案。构造函数断言段列表非空、`append` 断言段数等于值数，`Insert` 还对第 0 段的 resize 加了内存栅栏——三条都是围着这条不变量转的。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/lib/storage/table.hpp` | `_chunks` | 块容器：并发向量加清零分配器，逐槽原子访问 |
| `src/lib/storage/table.hpp` | `target_chunk_size` | 数据表的块预算访问器，引用表被断言拦住 |
| `src/lib/storage/table.hpp` | `append_chunk` | 装块入口，注释推荐先把块造好再一次性装 |
| `src/lib/storage/table.hpp` | `append_mutable_chunk` | 按列定义造一排 `ValueSegment` 再装块 |
| `src/lib/storage/table.hpp` | `acquire_append_mutex` | 返回 `unique_lock`，锁只护住区间占位 |
| `src/lib/storage/table.cpp` | `Table::append` | 测试路径的切块判断：满、不可变、还是没块 |
| `src/lib/storage/table.cpp` | `Table::append_mutable_chunk` | 段容量取自 `_target_chunk_size`，MVCC 同预算 |
| `src/lib/storage/table.cpp` | `Table::append_chunk` | 先 `push_back(nullptr)` 再 `atomic_store` 的发布方式 |
| `src/lib/storage/table.cpp` | `Table::remove_chunk` | 物理删除只置空槽位，块号不回收 |
| `src/lib/storage/chunk.hpp` | `Chunk` | 块的定义：段列表、MVCC、两个原子布尔量 |
| `src/lib/storage/chunk.hpp` | `DEFAULT_SIZE` | 65535，以及为什么不是 65536 |
| `src/lib/storage/chunk.hpp` | `MAX_SIZE` | 4294967294，最后一个偏移留给 NULL 哨兵 |
| `src/lib/storage/chunk.hpp` | `_segments` | `pmr_vector<shared_ptr<AbstractSegment>>`，下标即列号 |
| `src/lib/storage/chunk.hpp` | `mark_as_full` | 打"已满"标记，只允许一次 |
| `src/lib/storage/chunk.hpp` | `try_set_immutable` | 三段式封块：已满、可变、无在途插入 |
| `src/lib/storage/chunk.cpp` | `Chunk::size` | 只看第 0 段，列存行数不变量的落点 |
| `src/lib/storage/chunk.cpp` | `Chunk::set_immutable` | 翻转可变标志并顺手算出 `max_begin_cid` |
| `src/lib/storage/chunk.cpp` | `Chunk::try_set_immutable` | 由最后一个退出的插入事务调用 |
| `src/lib/storage/value_segment.hpp` | `ValueSegment` | 段的构造函数只 `reserve`，容量即预算 |
| `src/lib/memory/zero_allocator.hpp` | `ZeroAllocator` | 分配即清零，让空槽可判空 |

## 参考

- [hyrise 官方仓库](https://github.com/hyrise/hyrise)：本文所有符号的出处，`src/lib/storage/` 下三个文件覆盖了整条造块路径。
- [hyrise wiki：chunk-concept](https://github.com/hyrise/hyrise/wiki/chunk-concept)：`Chunk` 头注释直接指向这一页，是设计意图的上游说明，与本文讲的"三层而非二维"一致。
- [oneTBB：concurrent_vector 用户指南](https://oneapi-src.github.io/oneTBB/main/tbb_userguide/concurrent_vector_ug.html)：`append_chunk` 注释里引的就是这一页，说明 `size()` 报出的元素不保证已构造完成——先占位再发布这个写法正来自这里。
- [cppreference：shared_ptr 的原子操作](https://en.cppreference.com/w/cpp/memory/shared_ptr/atomic)：`_chunks` 与 `_segments` 的槽位替换走的是这一组函数，理解它能明白为什么删除槽位不需要额外加锁。

## 与主核 / AI 的关系

1. **"切分单位"和"存储单位"必须分开命名。** 这里 Chunk 是切分单位、Segment 是存储单位，两者都叫 chunk 会让"块满了"和"段满了"永远说不清。给 agent 描述数据结构时，一个概念一个名字，比写得短更重要。
2. **预算是构造期算清、运行期只读的。** `_target_chunk_size` 在构造函数里就被消解成一个确定值，之后全类不再判空。这类"把可空性在出口处消灭掉"的做法，是 agent 生成代码时最容易漏的一步——它倾向于在每处使用点写兜底，而不是在入口处收敛。
3. **并发容器要配一条读者能执行的判空规则。** 未初始化槽位与已删除槽位统一成空指针，读者只需要一条 `if (!chunk) continue;`。如果两种"暂时没有"有不同表现形式，读者的分支就会指数增长。
4. **"最后一个离开的人负责收尾"用计数器加 CAS 表达，不要用锁。** 封块的身份由 `pending_inserts` 的原子减一决定，谁减到零谁干活。这个模式在 agent 生成的并发代码里经常被写成加锁查询加标志位，既慢又容易漏掉竞态窗口。
5. **上限值要能和哨兵值对上账。** `MAX_SIZE` 之所以是最大值减一，是因为最后一个偏移被 NULL 占用了。类似的"常量差一"如果不写清理由，下一个人改动时几乎必然出错——这也是这一页里唯一必须回源码逐字核对的地方。
