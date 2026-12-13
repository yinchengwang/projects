---
project: hyrise
feature: value-segment-n-u-l-l
title: ValueSegment 的值与 NULL 分离
page_type: feature
schema_version: 2
refs:
  - path: src/lib/storage/value_segment.hpp
    symbols: [ValueSegment, _values, _null_values, _null_value_modification_mutex, is_nullable, set_null_value, get_typed_value, null_values]
  - path: src/lib/storage/value_segment.cpp
    symbols: ["ValueSegment<T>::ValueSegment", "ValueSegment<T>::append", "ValueSegment<T>::set_null_value", "ValueSegment<T>::resize", "ValueSegment<T>::is_null", "ValueSegment<T>::get", "ValueSegment<T>::memory_usage", "ValueSegment<T>::copy_using_memory_resource"]
  - path: src/lib/storage/base_value_segment.hpp
    symbols: [BaseValueSegment, is_nullable, null_values]
  - path: src/lib/storage/table.cpp
    symbols: ["Table::append_mutable_chunk"]
  - path: src/lib/operators/insert.cpp
    symbols: [copy_value_range, set_null_value, acquire_append_mutex]
  - path: src/lib/storage/value_segment/value_segment_iterable.hpp
    symbols: [ValueSegmentIterable, NonNullIterator, Iterator, is_nullable, null_values]
---

# ValueSegment 的值与 NULL 分离

## 先讲个场景

你往一张内存表里插入一行：`id` 是主键、绝不为空，`score` 是可空的 `int32_t`，这一行的 `score` 恰好是 NULL。你盯着 `ValueSegment<int32_t>` 的实现找答案：值存在 `_values` 这个整数向量里，NULL 又存在哪里？`int32_t` 没有一个天然的哨兵值能表示 NULL——0 是合法分数，-1 也可能是合法分数。翻遍 `value_segment.cpp`，你找不到任何"往值向量里塞一个特殊整数"的代码。相反，你找到一个单独的布尔向量：`_null_values`。这一行没填分数，`_values` 里那个位置躺着的是默认构造的 `0`，而 `_null_values` 里同一个偏移上躺着一个 `true`。读的时候，必须两个向量一起看，才知道这个 0 到底是"考了零分"还是"根本没考"。

再看第二行：`id` 列根本不是可空列。它的段里连 `_null_values` 都不存在——不是长度为零，是`std::optional` 里压根没装东西。同样是 `ValueSegment`，一列付了一份位图内存，另一列一个比特都不付。区别不在插入时有没有人写过 NULL，而在建段那一刻，`Table` 根据列定义里声明的 `nullable`，决定了要不要给这段分配第二个向量。

这一页就讲这件分离的事：`ValueSegment<T>` 用 `_values` 存真值、用 `optional<pmr_vector<bool>> _null_values` 存"是不是 NULL"，两个向量靠同一个 `ChunkOffset` 对齐。它和前两页的关系是这样的：a01 讲了段在表与块之间怎么被组织，a02 讲了块预留多少行；本页不再重复切分与预算，只追问一件事——一行数据里"值"和"这行没有值"这两件事实，分别住在段的哪个角落，写入时谁改谁，读取时谁先看谁。

## 一句话职责

`ValueSegment<T>` 是未编码段：真值全部放在 `pmr_vector<T> _values` 里，可选的 NULL 标记放在 `std::optional<pmr_vector<bool>> _null_values` 里；同一 `ChunkOffset` 同时索引两个向量，前者存"是什么"，后者存"有没有"。`_null_values` 是否存在，由列定义声明的 `nullable` 在建段时一次性决定。

## 机制是什么

### 它解决什么

三件事：

1. **NULL 不能污染值类型**。`ValueSegment` 是模板，`T` 可以是 `int32_t`、`double`、`pmr_string` 中的任何一种。没有哪种 T 自带一个"绝对不可能出现的值"可以借来当哨兵——`int32_t` 的每个位模式都可能是真值，字符串同理。与其给每种 T 发明哨兵，不如把"是不是 NULL"这件事从值域里彻底搬出去，变成一条独立的布尔轨道。值轨道只存真值，状态轨道只存真假，两个轨道互不借用编码空间。
2. **不可空列不该为不存在的 NULL 付账**。一张表里大多数列也许根本不能为 NULL。如果每段都常驻一个位图，那是每行一个比特、每块 65535 个比特的固定开销。用 `optional` 包起来，不可空列的位图向量连构造都不发生，`is_nullable()` 就是一次 `has_value()` 检查。这条约束让"可空性"从列定义一路传到内存布局。
3. **写入要能在锁外批量进行**。大批量插入拷贝值的时候，一次 `copy_n` 可以把一整段区间的值连续搬完；NULL 位却不能用同样的方式裸写——`vector<bool>` 的元素是位代理，写入本质上是读出整个位字、改一位、写回，多线程并发改同一字会互相覆盖。所以 NULL 位的写入被收束成一个单独的加锁方法，值拷贝与 NULL 标记在 `copy_value_range` 里是分开的两趟。

### 它不解决什么

- **不管已编码段的 NULL 表示**。字典段把 NULL 编成 `null_value_id`，FrameOfReference 段与 LZ4 段各有自己的空值向量。本页只讲未编码的 `ValueSegment`；编码之后这套"双向量"布局会被换成别的形状。
- **不保证"声明可空"就等于"一定会出现 NULL"**。建段时多要了一份位图容量，只代表"允许写 NULL"，不代表真有 NULL 出现。反过来，段里一个 NULL 都没有，它照样带着整个位图。
- **不提供清除 NULL 的操作**。`set_null_value` 没有布尔参数，只能把某一位置从 false 写成 true；true 写回 false 这条路在 API 上就不存在。已经落下去的 NULL 位，靠的是"这个段是新建的、位图全 false"这个初始条件，而不是谁来擦干净。
- **不负责可见性**。一行是 NULL 与一行对当前事务不可见，是两件独立的事：前者看 `_null_values`，后者看 MVCC 的三向量。`ValueSegment` 只管前者。

### 上下游是谁

- **上游**：`Table::append_mutable_chunk()` 逐列读列定义的 `nullable` 标志，逐列造 `ValueSegment`，把标志直接灌进构造参数。算子输出表与解码重建路径则走"现成两个向量"的构造函数。
- **写入方**：`Insert` 算子的第一阶段 `resize` 把两个向量一起扩长，第二阶段 `copy_value_range` 先整段拷值再逐个置 NULL 位；`append` 是单值追加路径，两个向量的 `push_back` 紧挨着。
- **读取方**：点查走 `operator[]`、`get`、`get_typed_value`、`is_null` 四张脸；顺序扫描走 `ValueSegmentIterable`，按可空与否分叉成两个迭代器类；裸向量访问走 `values()` 与 `null_values()`，但后者只给 const 引用。

<figure class="wiki-viz" data-viz="value-segment-layout" data-kind="struct-layout" data-title="ValueSegment 的成员布局：_values 常驻，_null_values 是 optional，mutex 在最后"></figure>

## 数据结构长什么样

### 两个向量，一个常驻一个可选

`ValueSegment<T>` 的保护成员只有三个：

| 字段 | 类型 | 是否常驻 | 语义 |
|---|---|---|---|
| `_values` | `pmr_vector<T>` | 常驻 | 第 i 个元素是第 i 行的值；NULL 行放 `T{}` |
| `_null_values` | `std::optional<pmr_vector<bool>>` | 可选 | 第 i 个元素 true 表示第 i 行是 NULL |
| `_null_value_modification_mutex` | `std::mutex` | 常驻 | 只保护 `set_null_value` 的写入与 `resize` 中空值向量的扩长 |

注意第三行：锁是常驻成员，`optional` 只包住位图向量。不可空段不是"三个字段都没了"，而是其中一个字段空着。所以"不付位图开销"说的是按行计费的那份位图内存，不是说这个对象比不可空的别的段小。多出来的是一个 `optional` 的标志位与一把 `mutex` 的本体——常数级，不随行数增长。

继承链也值得看一眼。`ValueSegment` 继承自 `BaseValueSegment`，后者再继承 `AbstractSegment`。`BaseValueSegment` 定义了两个纯虚函数：`is_nullable()` 与 `null_values()`。基类的注释对后者写得很死：它返回的是一条 NULL 向量，在偏移 i 处为真代表那里的值是 NULL，而且这个向量"不能被写入"。也就是说，规定"空值向量只读"这条规矩的，先不是 `ValueSegment` 自己的注释，而是基类接口的契约。`ValueSegment` 只是把这条契约实现出来。

### 同一个偏移索引两个向量

两个向量的长度在任何时候都相等：`size()` 只看 `_values.size()`，而所有让 `_values` 变长的方法——`append`、`resize`、两个移动构造函数——都同步处理 `_null_values`。于是 `ChunkOffset{2}` 这一个下标，同时是"值向量第 3 个元素"和"位图第 3 个比特"。两个向量的容量在构造末尾被检查过：直传构造要求 `_values.size() == _null_values->size()`，并且因为 `vector<bool>` 的容量语义与普通向量不同，容量只检查 `_values.capacity() <= _null_values->capacity()`，不判等。

<figure class="wiki-viz" data-viz="value-offset-alignment" data-kind="array-segments" data-title="同一 ChunkOffset 在 _values 与 _null_values 里的对齐：NULL 行的值槽放 T{} 默认值"></figure>

### 四张读脸，语义并不等价

单点读值有四个入口，返回类型与失败模式各不相同，全都先查空值向量、再查值向量的顺序也一致：

| 入口 | 返回 | 遇到 NULL 时 | 检查方式 |
|---|---|---|---|
| `operator[]` | `AllTypeVariant` | 返回 `NULL_VALUE` | `at()`，越界抛异常 |
| `is_null` | `bool` | 返回 true | `is_nullable()` 短路后查位图 |
| `get` | `T` | `Assert` 失败 | 断言不是 NULL 再 `at()` |
| `get_typed_value` | `std::optional<T>` | 返回 `std::nullopt` | 内联实现，用 `[]` 不用 `at()` |

`operator[]` 是 `AbstractSegment` 的虚函数，语义上必须能表达 NULL，所以它返回变体、NULL 时给 `NULL_VALUE`。`get` 则相反，它把话说在前头："只用在你确信没有 NULL 的地方"，真遇到了用 `Assert` 而不是返回什么。`get_typed_value` 定义在头文件里，注释写明了 performance critical、就地内联，不进 cpp。它与 `get` 的区别是后者假设调用方已经验证过，手里只有带类型的值；前者自己查位图、把结果包成 `optional<T>`。

## 怎么实现的

### 第一步：建段时，nullable 决定了可选向量的生死

第一个构造函数是日常入口：

```cpp
explicit ValueSegment(bool nullable = false, ChunkOffset capacity = Chunk::DEFAULT_SIZE);
```

实现只有两步：先对 `_values` 调用 `reserve(capacity)`，若 `nullable` 为真，再把 `_null_values` 赋成一个空的 `pmr_vector<bool>` 并同样 `reserve(capacity)`。两个向量都只预留容量，`size()` 仍然是 0。

这里有两点要分开看。第一，`nullable` 默认 false、`capacity` 默认 `Chunk::DEFAULT_SIZE`，算术细节是 a02 讲过的预算，本页不重复；只记住这个默认实参让"测试里随手 `make_shared<ValueSegment<int32_t>>()`"造出的段是非空的、按默认容量预留。生产路径上这个构造函数几乎总是被显式传参，传的就是下一节要讲的列定义标志。第二，`reserve` 的是容量不是长度，段刚造好时的行数是 0；后面 `Insert` 第一阶段的 `resize` 才把长度推上去、把槽位默认初始化出来。也就是说，"段存在"、"段预留了"、"段有行" 是三个不同状态，顺序不能乱。

### 第二步：Table 逐列把 nullable 灌进段

生产路径造段的唯一集中地点在 `Table::append_mutable_chunk()`。它遍历每一列定义，按列的数据类型 `resolve_data_type` 出具体的 `ColumnDataType`，然后执行同一句构造：

```cpp
std::make_shared<ValueSegment<ColumnDataType>>(column_definition.nullable, _target_chunk_size);
```

`column_definition.nullable` 就是列定义里声明的可空标志，`_target_chunk_size` 是这张表的目标块行数。这意味着可空性不是运行到某一行 NULL 才被发现的事实，而是建表时声明、造段时定格的属性。同一张表的不同块、不同段，`nullable` 完全一致；一张非空列在任何块里都不会偷偷长出位图。反过来，一旦列被声明为可空，哪怕全表一千行没有一个 NULL，每一段也照样预留了一整份位图容量。

### 第三步：另外两个构造函数收的是现成向量

另外两个构造函数不接标志与容量，直接收移动进来的现成向量：

1. `ValueSegment(pmr_vector<T>&& values)`——只收值向量，`_null_values` 保持空状态，段必然不可空。
2. `ValueSegment(pmr_vector<T>&& values, pmr_vector<bool>&& null_values)`——两个都收，末尾两条 Debug 断言把契约钉死：两向量长度相等，且值向量的容量不大于空值向量的容量。后半条注释解释了为什么不判等：`vector<bool>` 用位打包存储，它的容量是按比特数语义走的，与普通向量的容量根本不在一个量纲，判等会误伤合法构造。

这两条构造函数是算子输出与重建路径的入口。凡是手里已经有两份整齐向量的地方——聚合算子的结果列、排序算子的输出列、解码回填值段的路径——都走这里。它们的共同点是：段的可空性不再由声明决定，而是由"构造时到底塞没塞第二向量"决定。塞了，就可空，哪怕里面全是 false；没塞，调用方必须保证真没有 NULL，否则后面的 `null_values()` 会在断言处炸。

### 第四步：is_nullable 就是 has_value，一次短路定生死

```cpp
bool ValueSegment<T>::is_nullable() const {
  return _null_values.has_value();
}
```

判断可空性不需要任何额外状态位，`optional` 本身就是状态位。整个类所有按可空分叉的地方，问的都是这一句。它的廉价是故意选的形状：`append` 每次调用都要问一次，迭代器构建时要问一次，点查的每条读路径都要问一次。如果可空性单独存一个 `bool` 成员，就会多一份"可能与 optional 内部状态不一致"的风险；把状态只留一处，问问题的代码就永远不可能问出第二种答案。

也正因为只有一个状态位，`null_values()` 的那条 Debug 断言才有意义：

```cpp
DebugAssert(is_nullable(), "This ValueSegment does not support null values.");
return *_null_values;
```

不可空段调用 `null_values()`，在 Release 下会直接解引用空 `optional`——那是未定义行为，不是返回空向量。用 Debug 断言而非在 Release 保留检查，是这里的明确取舍：这条调用在合法代码里永远不该发生，保留运行期检查只会给每一次合法的位图访问都加一层分支。

### 第五步：点查先看位图，再看值；is_null 是最短的一条

四个点查入口的骨架一致：先判可空且位图为真，命中则走 NULL 分支，否则读 `_values`。差别只在 NULL 分支与值读取的检查强度。

`is_null` 最短：

```cpp
return is_nullable() && (*_null_values)[chunk_offset];
```

`&&` 的短路语义在这里是承重的：不可空段不会去解引用根本不存在的 `_null_values`。它同时给访问计数加一，记为一次 point 访问。

`operator[]` 在这条骨架外多了一层：它先断言偏移不是 `INVALID_CHUNK_OFFSET`，打一条 `PerformanceWarning` 提醒调用方"写高效算子请绕开我"，计数之后，若可空且为 NULL 返回 `NULL_VALUE`，否则 `_values.at(chunk_offset)`。`at()` 而非 `[]`，是把越界从静默读错变成抛异常——虚函数入口面向的是不确定调用方，宁可慢一点。

`get` 只留给已经确信非 NULL 的调用方：它用 `Assert` 而非 DebugAssert 检查"可空且位图为真"这个组合，命中就当场失败，因为返回一个明知是 NULL 位置上 `T{}` 的 `T` 是最坏的静默错误。`get_typed_value` 则在头文件里内联，因为它是最热的那条点查：判空命中返回 `std::nullopt`，否则直接 `_values[chunk_offset]`——注意它用的是 `[]` 不是 `at()`，信任调用方给的偏移合法。四个入口加上一句统计注释，讲的是同一个道理：读值这件事没有免费的统一入口，每张脸都在"安全"与"速度"之间标了自己的价。

### 第六步：append 是两条 push_back 的并排走

单值追加 `append(const AllTypeVariant& val)` 的逻辑分两叉：

可空段：先取 `variant_is_null(val)`，对空值向量 `push_back(is_null)`，再对值向量 `push_back(is_null ? T{} : boost::get<T>(val))`。也就是说，追加一个 NULL，要同时占一个值槽（内容是 `T{}`）和一个位图比特（内容是 true）。两个向量永远同长，这一步是长度同步最直白的证明。

不可空段：先 `Assert(!is_null)`，是 NULL 就当场拒绝，然后只 `push_back(boost::get<T>(val))`。拒绝的理由写在注释里：段不是可空的却传进来 NULL 值，那是调用方的错误，没有任何降级路径可走。

函数开头还有一条与可空无关的断言：`size() < _values.capacity()`，注释原文是 "ValueSegment is full"。段满了不扩容——容量是建段时 reserve 的，追加只在容量内走，超了就失败。这与 a02 讲的"预算一次要够"是同一条纪律在单段尺度上的复述，本页只点到为止：NULL 分离没有改变这条纪律，位图向量的容量与值向量的容量在建段时就一起要齐了。

头注释还标了一句 "Not thread-safe"。`append` 本身不加任何锁，它假设调用方保证同一段同一时刻只有一个追加者。这与 `set_null_value` 的加锁形成对照：追加是整段独占的慢路径，置位是并发插入时多线程往同一段不同偏移写 NULL 的快路径，两个场景的并发形状根本不同，所以保护策略也不同。

### 第七步：set_null_value 只写 true，锁在方法里

这是整个类唯一一个能单独改某个 NULL 位的方法，头注释用了一整段把设计理由写死：写 `vector<bool>` 不是线程安全的；把空值向量只以 const 引用暴露出去，就能强迫所有人走这个线程安全的方法；这个方法故意不收布尔参数，因为所有条目默认 false，写回 false 既没必要又贵，而且从 true 改回 false 按设计就不需要发生。

```cpp
void ValueSegment<T>::set_null_value(const ChunkOffset chunk_offset) {
  Assert(is_nullable(), "This ValueSegment does not support null values.");
  const auto lock = std::scoped_lock<std::mutex>{_null_value_modification_mutex};
  (*_null_values)[chunk_offset] = true;
}
```

三层意思。第一层，`Assert` 先卡住可空性：不可空段根本没有位图向量，往里写位是无意义操作，快速失败比静默跳过好。第二层，`scoped_lock` 把临界区收成方法体：锁的粒度是一个位，持有时间是集合下标加写一个比特。第三层，赋值语句本身在 `vector<bool>` 上是代理引用赋值——它读出包含目标比特的整个机器字，改一位，写回整个字。两个线程改同一机器字里的不同比特时，不加锁就会丢写；这把锁防的正是这件事。头文件成员注释也把读侧的豁免写明了：读不需要这把锁，因为他们认定这种修改是原子的。这句话的成立条件是只有一个写者语境与对齐字长的位图布局，它是一个声明过的假设，不是免费的真理。

没有布尔参数是个 API 形状的取舍，效果是"清除 NULL"这件事在类型系统层面不存在：任何想"把这一行从 NULL 改成有值"的代码，都找不到方法可调，只能重建段。这在语义上与"NULL 只在插入期落下、之后不变"是一致的——`ValueSegment` 是可变段，但它的 NULL 位是只增的。

### 第八步：resize 两个向量一起长，空值向量在锁里长

`resize(size_t)` 是插入路径真正调用的方法。它先断言新长度严格大于旧长度且不大于容量——只增不减、不越容量，与 `append` 共用同一条纪律。然后 `_values.resize(size)`，若可空，再在 `_null_value_modification_mutex` 的锁内对空值向量 `resize(size)`。

锁的位置值得注意：值向量的扩长不在锁里，空值向量的扩长在锁里。原因是值向量在这一阶段还没有对外可见的并发读者（真正的发布点在下一节的倒序 resize 里），而空值向量的扩长要动 `pmr_vector<bool>` 的位图存储本身，与 `set_null_value` 的写入是同一类操作，必须互斥。扩长之后，两个向量新添的位置分别是默认构造的 `T{}` 与 false——这正是 `Insert` 第二阶段敢先扩后填、且只置 true 不清 false 的前提。

### 第九步：Insert 第一阶段先标 tid、再 fence、再倒序 resize

理解 `resize` 与 `set_null_value` 的分工，必须看它在并发插入里的上下文。`Insert` 的执行分两阶段，第一阶段全程持有 `acquire_append_mutex()` 取得的锁，做的事情是预留行；第二阶段放锁，拷贝值与置 NULL 位。

第一阶段里与空值向量相关的顺序是刻意排的。对新预留的每一行，先把 MVCC 数据的 `tid` 标成当前事务 id——行先被登记成"正在被我修改"，然后才轮到扩段；接着一道 `atomic_thread_fence(std::memory_order_seq_cst)`，把 tid 的写入在所有线程眼里排到段扩长之前；最后按列号倒序逐段 `resize(new_size)`，每段之后再一道 fence。倒序的理由头注释写得很直白：`Chunk::_segments.front()` 是第一个段，它的 `size()` 决定整个块对外可见的行数，所以它必须最后扩，行数的"发布"只能发生在全部分段都扩完之后。

把这三步连起来看：NULL 位图的扩长发生在标完 tid、过完 fence 之后的倒序 resize 里。此时其他线程就算看到行数，也只会看到 tid 非零、行不可见；等第二阶段放锁写值时，它们可以安全地按偏移往位图里置位——因为位图长度已经与值向量对齐，且置位走的是带锁方法。第一段（front）的扩长被排在最后，等于给整块所有列的扩长提供了一个统一的发布时刻，任何一列提前扩都不会被误读成整块有新行。栅栏位置、先标 tid 再 fence 再倒序 resize，这三件事的先后就是这条路径的全部正确性。

### 第十步：copy_value_range 先整段拷值，再逐个置 NULL 位

第二阶段在锁外执行，逐列调用模板函数 `copy_value_range<T>`。它有两条路：

快路径，源段本身就是 `ValueSegment<T>`：先 `std::copy_n` 把一整段区间的值向量连续拷过去，源与目标的值槽一一对应，NULL 行在目标里的值槽也会被拷成源端的那份 `T{}`。然后若源段可空，逐个遍历源位图，凡是 true 就在目标段同偏移上调用 `set_null_value`。注意它只置 true、不清 false：目标段的位图是 `resize` 时在锁里新建的，全 false，所以只有置位、没有清除的需要。值拷贝走裸向量批量，NULL 标记走加锁逐个置位，两趟分开的节奏就是第六节说的锁形状决定的。

慢路径，源段是别的编码段：用 `segment_with_iterators<T>` 拿到源迭代器，逐元素把 `source_iter->value()` 写进目标值向量，并行地用 `source_iter->is_null()` 判断要不要在目标同偏移置 NULL 位。这一趟不区分源段可空与否，统一按元素访问——因为编码段的迭代器已经把"值"与"是否 NULL"打包成一个位置对象递过来了。

两条路殊途同归：写进目标段的一切，最终都收束为"值向量批量赋值 + 位图逐个置 true"。目标段的 NULL 位从头到尾只有被置真的机会，这是因为目标段是全新扩长的段。任何假设"先把位图清零再重填"的复用写法都会在这种 API 形状面前失败——这不是疏忽，是设计把重写整行这件事推给了重建段。

### 第十一步：顺序扫描按可空分叉，位置对象也分叉

批量读的入口是 `ValueSegmentIterable`。它的 `_on_with_iterators` 先按可空与否分叉：可空段用内部的 `Iterator` 类，它同时持有值迭代器与空值迭代器，解引用时把三元组装成 `SegmentPosition<T>`——值、NULL 标记与本行偏移；不可空段用 `NonNullIterator`，只持值迭代器，解引用给出 `NonNullSegmentPosition<T>`，它的 `is_null()` 是编译期恒 false。这不是实现细节：`SegmentPosition` 的头文件注释说它的成员特意加了对齐，好让自动向量化更容易吃下去。两种位置对象的身体形状不同，模板实例化出的算子代码也就不同——可空列的扫描圈里每步背着一个布尔字段，不可空列的扫描圈里连字段都不存在。

带位置过滤的点查版同样分叉：`PointAccessIterator` 按偏移表同时取两个向量的元素，`NonNullPointAccessIterator` 只取值的。两类迭代器都以引用形式捕获整个段，访问计数走的是 pos_list 的类型而非点查。所以"扫描一份可空列"与"扫描一份不可空列"的差异，最终没有留在业务代码的分支里，而是沉进了迭代器类型与位置对象的形状——调用方写同一套循环，不同段类型喂给它不同的元素类型。

### 第十二步：内存、跨 NUMA 拷贝与统计，各算各的账

段的拷贝 `copy_using_memory_resource` 按可空分叉：可空段给两个向量都用新内存资源各拷一份新向量，再走三参构造函数拼回段；不可空段只拷值向量，走两参构造函数。最后把访问计数一起搬过去。这一分叉保证了跨节点迁移之后可空性原样保留，不会因为拷贝路径偷懒变成不可空。

内存估算 `memory_usage` 则给出一个可以手算的公式：先算空值向量那份，为 `_null_values->capacity() / CHAR_BIT` 字节——按容量不按长度，因为预留了就是占着；若存在空值向量，它与 `sizeof(*this)` 一起构成公共部分。然后按类型分账：`pmr_string` 列走字符串向量的专门估算，其余类型按 `_values.capacity() * sizeof(T)` 计。注意这两处都用容量而非长度：一个刚造出来、0 行的空块段，内存账上已经是满额的了——这与第二步的预留语义严丝合缝。

### 第十三步：解码重建时，contains_nulls 决定要不要位图

最后一个入口在编码体系的反方向：把任意段解码回 `ValueSegment` 时，`ChunkEncoder::encode_segment` 的 Unencoded 分支先备好值与空值两份向量，逐元素搬运：非 NULL 把真值写进值向量，NULL 把 `T{}` 写进值向量并举起 `contains_nulls` 旗。循环结束后按旗分叉：见过 NULL 才用两向量构造函数，否则只用值向量构造函数。一个可空的源段，解码后可能变成不可空的 `ValueSegment`——空值向量是否存在，取决于这一趟数据里到底有没有出现过 NULL，而不是源段声明怎么样。这说明"可空"是段的构造属性而非列的属性，同一个可空列的不同块重建后可以互不相同，访问代码因此永远不能把 `is_nullable()` 当列属性来缓存。

<figure class="wiki-viz" data-viz="set-null-value-diff" data-kind="state-diff" data-title="set_null_value 前后对比：只有位图里一个比特变，值向量纹丝不动"></figure>

## 一次操作里数据怎么变

拿一张两列的表走一遍：`a` 是不可空 `int32_t`，`b` 是可空 `int32_t`，目标块用默认预算造段。只追踪 `b` 段，插入三行，其中第 3 行（偏移 2）的 `b` 是 NULL。

| 步 | 动作 | `_values.size()` | `_null_values` 状态 | 偏移 2 的值槽 | 本行判定 |
|---|---|---|---|---|---|
| 0 | `append_mutable_chunk` 造段 | 0，容量已预留 | 存在，容量同步预留，长度 0 | 无 | — |
| 1 | Insert 第一阶段：标 tid、`atomic_thread_fence`、`resize(3)` | 3 | 长度 3，全 false | `0`（默认构造） | tid 非零，不可见 |
| 2 | 倒序检查：`front` 是 `a` 段，最后扩，故 `b` 先扩行数却未发布 | 3 | 同上 | 同上 | 同上 |
| 3 | Insert 第二阶段 `copy_value_range`：`copy_n` 拷值 | 3 | 仍全 false | `0`（源端占位亦 `0`） | 值已落，位未落 |
| 4 | 遍历源位图，偏移 2 为 true，调用 `set_null_value(2)` | 3 | 仅偏移 2 置 true | 不变，仍 `0` | 位已落 |
| 5 | 提交记录：begin_cid 落 commit id、tid 清零 | 3 | 仅偏移 2 为 true | `0` | 可见且 NULL |

三点值得留意。**第 1 步两个向量一起长**：`resize` 先把值向量推到 3，再在锁里把位图推到 3。第 2 步的倒序保证：在 `a` 段（front）扩长之前，整个块对外的行数还是旧的，老读者不会看到这 3 行半成品。**第 3 步与第 4 步是分开的两趟**：值先整体落位，NULL 位再逐个置，中间那一瞬间偏移 2 的值槽里躺着一个 0、位图里却是 false——如果此时被误读，会读出一个假的 0 分，所以可见性靠的是 tid 与 begin_cid，不是靠位图。这也解释了为什么第 4 步只置 true 就够：目标位图从第 1 步起就是全 false 的新位图 nobody 污染过。**第 5 步之后**，同一偏移在两个向量里的组合是（0, true），而一个真实的 0 分行是（0, false）——两者单看值一模一样，必须合看才分得清，这正是本页开头那个问题的完整答案。

### 换 append 路径走同一行

假设不用 Insert，而是对可空段单独 `append(NULL_VALUE)`：函数取到 `is_null` 为真，先给位图 `push_back(true)`，再给值向量 `push_back(T{})`。顺序与 Insert 相反——Insert 是先扩长度、后置位，append 是先置位、再落值——但终态相同：两向量同长，新位置是（`T{}`， true）。对不可空段 `append` 同一个 NULL，则在 `Assert` 处当场失败，两个向量都不变。同一份"一行是 NULL"的事实，在两条写入路径上落地的位置顺序不同，终局形状却被 `size()` 只看值向量这条规则锁死了。

## 关键取舍

### 取舍一：双向量分离，而不是给每种 T 发一个哨兵或用 optional<T> 按行存

放弃的是"一行数据的全部事实装在一个元素里"。按行存 `optional<T>` 的写法在教学代码里很常见，但它意味着连续的值向量里每隔几个字节就插一个状态位，批量拷贝值的时候无法 `copy_n` 整段搬，字符串列还得处理每行一个状态位的对齐填充。

换来的是列式的整段操作：值向量是一个货真价实的 `pmr_vector<T>`，可以整段复制、整段交给编码器；NULL 状态压缩成每行一个比特，单独存在另一个向量里，编码器、扫描算子与过滤逻辑各自按自己的节奏读自己那份。代价落在类型上：`T` 的每个位模式都必须保留给真值用，NULL 的表达权完全让渡给了第二向量。想给 `ValueSegment` 增加一种"单向量哨兵模式"作为优化，就得同时改掉读侧全部四张脸与迭代器的位置对象，等于另起炉灶。

### 取舍二：空值向量做成 optional，而不是每段常驻

放弃的是访问路径的统一。代码里到处是 `if (is_nullable())` 的分叉，迭代器要准备两套类，点查的四个入口都要先问可空性。这些分支不是免费的，每一个可空判断都是一次 `has_value` 检查和一次可能存在的跳转。

换来的是不可空列的零位图成本：位图内存按容量算，65535 行的块就是 8KB 出头，乘上列数与块数就是每张宽表的固定税。把这份税按列的声明收，等于是把"可空"从列定义一路编译成了内存布局。统一路径的诱惑在真实代码里输给了这笔账——多一个分支，换一行都不付，值。

### 取舍三：NULL 位只置 true、写入要加锁，而不是裸写位图

放弃的是两样东西：一是把 NULL 改回去的能力，二是无锁写入的理论速度。`set_null_value` 没有布尔参数，清除一个已落的 NULL 没有 API；每次置位都要先拿 `_null_value_modification_mutex`，锁的持有时间虽短， contention 在极端并发下仍是真实成本。

换来的是并发插入时的正确性。`vector<bool>` 的代理写本质上是整字读改写，不加锁的裸写在多线程往同段不同偏移置位时会互相覆盖，这是位图布局决定的物理事实而非谨慎过度。读侧不拿锁，则是把"读不会读到半个字"这条硬件性质写成了代码注释里的明示假设。只置 true 与加锁是同一枚硬币的两面：因为位图新建时全 false、插入期只增，所以"重写"这个麻烦场景被设计消灭了；因为置位是并发的，所以互斥不可省。这笔交易把 GUI 层面的并发正确性，换成了 API 层面少一个置 false 的入口。

## 边界与常见误解

**误解一：以为 NULL 是塞进 `_values` 的某个哨兵值。** 不是。NULL 行在 `_values` 里放的是 `T{}`——`int32_t` 就是 0，`pmr_string` 就是空串——这个位置的真值没有任何意义，只是占位。事实的另一半在 `_null_values` 同偏移的 `true` 上。任何只看 `_values` 写出来的显示逻辑（debug 打印、直方图统计、错误的导出）都会把 NULL 打成 0 或空串，排查这类问题先查是不是绕过了位图。

**误解二：以为 `_null_values` 长度为 0 就代表不可空。** 不是。可空性看的是 `optional` 有没有装东西。非空段长度为 0 时 `_values` 与 `_null_values` 一个是空值向量在预留中、另一个也没数据，两个段在长度上完全一样，区别只在 `has_value()`。刚刚造好、还没 `resize` 的可空段与不可空段，从"行数"这个角度无从区分，只能问 `is_nullable()`。

**误解三：以为声明可空就会按实际 NULL 数量付内存。** 不是。内存按容量付：建段时就按目标块行数把位图容量要满，之后一行 NULL 都不出现也照样占着。反倒是不可空列无论写什么都不会长出位图——税按声明征收，不按案发数征收。

**误解四：以为 `set_null_value` 能把某一行从 NULL 改回有值，或能对不可空段调用。** 都不能。它没有布尔参数，只能写 true；而对不可空段它 `Assert` 失败。想实现"更新一行"的语义，正确的位置不在段内部——段层面的行是只增不改的，更新靠的是新插入加 MVCC 可见性，不是原地改位图。

**误解五：以为 `null_values()` 返回的引用可以拿来改位图，或它的 const 是摆设。** 接口只给 const 版本，头注释明说这样做是强迫调用方走加锁方法。在段外拿位图引用做只读遍历是对的用法（`copy_value_range` 的源侧、扫描过滤的快路径都这么用），需要写就必须回 `set_null_value`；偷偷 `const_cast` 绕过，就是在重新引入那条整字读改写的竞态。

**误解六：以为 `size()` 会数位图所以两向量中谁变长都算多一行。** `size()` 只看 `_values.size()`。`resize` 里位图变长时段的对外行数不变，行数在 `Insert` 里靠 front 段最后扩长来发布——段内两个向量的长度同步是保证"值与位同偏移"的内部纪律，发布则靠调用方的倒序顺序，两件不能互相代替。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/lib/storage/value_segment.hpp` | `ValueSegment` | 模板本体，`_values` 与可选位图的持有者 |
| `src/lib/storage/value_segment.hpp` | `_values` | 真值向量，NULL 行放 `T{}` 占位 |
| `src/lib/storage/value_segment.hpp` | `_null_values` | `optional<pmr_vector<bool>>`，可空性即此项的 `has_value()` |
| `src/lib/storage/value_segment.hpp` | `_null_value_modification_mutex` | 只保护置位与位图扩长，读不拿锁 |
| `src/lib/storage/value_segment.hpp` | `get_typed_value` | 内联点查，判空命中返回空 optional |
| `src/lib/storage/value_segment.hpp` | `set_null_value` | 头注释声明的只写 true、加锁写入纪律 |
| `src/lib/storage/value_segment.cpp` | `ValueSegment<T>::ValueSegment` | 三个构造的共同守门：长度相等、容量兼容 |
| `src/lib/storage/value_segment.cpp` | `ValueSegment<T>::append` | 双向量并排 `push_back`，满则失败、不可空拒 NULL |
| `src/lib/storage/value_segment.cpp` | `ValueSegment<T>::is_null` | 短路查位图，不解引用空 optional |
| `src/lib/storage/value_segment.cpp` | `ValueSegment<T>::get` | 断言非 NULL 的带类型点查 |
| `src/lib/storage/value_segment.cpp` | `ValueSegment<T>::set_null_value` | 加锁置一个比特为 true |
| `src/lib/storage/value_segment.cpp` | `ValueSegment<T>::resize` | 双向量同步扩长，位图在锁内扩 |
| `src/lib/storage/value_segment.cpp` | `ValueSegment<T>::memory_usage` | 按容量计位图与值向量，不按长度 |
| `src/lib/storage/value_segment.cpp` | `ValueSegment<T>::copy_using_memory_resource` | 双向量同迁，可空性原样保留 |
| `src/lib/storage/base_value_segment.hpp` | `BaseValueSegment` | 定义"空值向量只读"的接口契约 |
| `src/lib/storage/table.cpp` | `Table::append_mutable_chunk` | 逐列把 `nullable` 灌进段构造 |
| `src/lib/operators/insert.cpp` | `copy_value_range` | 快慢两路共同的"拷值+置位"落地 |
| `src/lib/operators/insert.cpp` | `acquire_append_mutex` | 第一阶段临界区，tid 与 resize 的发布栅栏 |
| `src/lib/storage/value_segment/value_segment_iterable.hpp` | `ValueSegmentIterable` | 顺序读按可空分叉成两套迭代器 |

## 参考

- [hyrise 官方仓库](https://github.com/hyrise/hyrise)：本文所有符号的出处，`src/lib/storage/value_segment.hpp` 与 `insert.cpp` 覆盖了双向量结构的全部读写两端。
- [cppreference：std::optional](https://en.cppreference.com/w/cpp/utility/optional)：`_null_values` 的类型本体，解释"可空性即 has_value"为什么是一个廉价而无歧义的状态位。
- [cppreference：std::vector<bool>](https://en.cppreference.com/w/cpp/container/vector_bool)：位打包与代理引用的语义来源，正是 `set_null_value` 要加锁、且只写 true 的物理理由。
- [cppreference：std::scoped_lock](https://en.cppreference.com/w/cpp/thread/scoped_lock)：`_null_value_modification_mutex` 的加锁写法，决定了临界区收束在方法体内的形状。

## 与主核 / AI 的关系

1. **"值"与"有没有值"是两个独立的事实，存储上就该分开。** 给 AI 描述一个列存段时，最容易翻车的是把 NULL 当成值域里的一个特殊元素。分离之后，"这一列里有多少个 NULL、分布在哪"变成对位图的一次扫描，"值域本身"保持干净的连续数组——统计、编码与显示各自只读自己那份，不互相污染。
2. **声明属性要一路传到内存布局，不要在中途变味道。** 列定义的 `nullable` 从建表声明，经 `append_mutable_chunk` 灌进构造，一直管到 `optional` 是否装值。任何一层把它当成"大致的提示"弱化处理，都会让"不可空列不付位图"这笔账在某处对不上。契约的每一步传递都该显式留痕：声明、构造、状态位、内存账，四处要指向同一个事实。
3. **只增的位图要配一把锁，而不是配一个清除入口。** 当一个状态位只能由 false 变 true、且并发写同一机器字真实存在时，正确性靠互斥保证，不靠"大家都小心"。给这种结构加置 false 的入口看起来更完备，实际上引入的是"位图被谁在什么时候改回去过"的全新问题面。约束 API 形状，比约束调用纪律可靠。
4. **发布顺序是并发正确性的一部分，不能只写在注释里祈祷。** `Insert` 的先标 tid、再 fence、再倒序 resize，把"行何时对外可见"做成了有栅栏保证的顺序。AI 或人写的并发代码最常见的错误，是把"数据在内存里"当成"数据已发布"——本页这条链说明，值落位、状态落位与对外可见是三件要分开安排的事，顺序错一位就是读到假 0 的真 bug。
