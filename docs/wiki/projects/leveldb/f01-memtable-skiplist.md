---
project: leveldb
feature: memtable-skiplist
title: "LevelDB 的 MemTable 与 SkipList：每条记录编成一条变长内部键，插进带随机高度的跳表；Get 只走一次 Seek 并按 tag 的最低位分辨值还是墓碑"
page_type: feature
schema_version: 2
refs:
  - path: db/memtable.cc
    symbols: [MemTable, KeyComparator, InternalKeyComparator, MemTableIterator, NewIterator, ApproximateMemoryUsage, GetLengthPrefixedSlice, EncodeKey, Add, Get, VarintLength, EncodeVarint32, EncodeFixed64, DecodeFixed64, GetVarint32Ptr, kTypeValue, kTypeDeletion, LookupKey, memtable_key, user_key, SequenceNumber, ValueType, NotFound]
  - path: db/skiplist.h
    symbols: [SkipList, Node, kMaxHeight, GetMaxHeight, NewNode, RandomHeight, FindGreaterOrEqual, Equal, Insert, Contains, Iterator, Valid, key, Next, Prev, Seek, SeekToFirst, SeekToLast, max_height_]
---

# LevelDB 的 MemTable 与 SkipList：一条内部键、一张跳表

<figure class="wiki-viz" data-viz="leveldb-f01-memtable-skiplist" data-kind="flow-chart" data-title="LevelDB 的 MemTable 与 SkipList：一条内部键记录 + 一张节点永不删除的跳表"></figure>


## 先讲个场景

LevelDB 的数据先落进内存表 `MemTable`，写满再刷成磁盘上的 SST 文件。内存表要同时做三件事：追加写入、按键查找、按序遍历（刷盘时要把整张表按序读出来）。

它用的是最朴素的一种结构——**跳表**，而且是「只有节点、没有删除、只增不减」的跳表：节点一旦插进去就不再移动，value 长度变长变短也不会影响别人的内存布局。这一页把 `db/memtable.cc`（138 行）与 `db/skiplist.h` 放在一起讲：它们合起来就是 LevelDB 的写路径前半截。

一个具体的读请求能把这条路走完：客户端 `Get("foo")` 进来，`DBImpl` 先把用户键与一个序列号包成内部键（也就是 `LookupKey` 做的事），再先问内存表。内存表的一次查找只做两件事——把查找键编码成带长度前缀的字节串，然后在跳表上从最高层往下跳。找到的那条记录，如果是值就返回、如果是墓碑就报 `NotFound`、如果根本没找到就交给下一层。整个过程不碰磁盘。

所以内存表的设计目标其实很窄：**让写入只是追加一段字节，让查找与遍历都走同一张有序结构**。它不负责淘汰、不负责持久化、也不负责反射删除——那些都在别的文件里。

一个具体的读请求能把这条路走完：客户端 `Get("foo")` 进来，`DBImpl` 先把用户键与一个序列号包成内部键（也就是 `LookupKey` 做的事），再先问内存表。内存表的一次查找只做两件事——把查找键编码成带长度前缀的字节串，然后在跳表上从最高层往下跳。找到的那条记录，如果是值就返回、如果是墓碑就报 `NotFound`、如果根本没找到就交给下一层。整个过程不碰磁盘。

所以内存表的设计目标其实很窄：**让写入只是追加一段字节，让查找与遍历都走同一张有序结构**。它不负责淘汰、不负责持久化、也不负责反射删除——那些都在别的文件里。

## 一句话职责

- `MemTable` 是一张引用计数的内存键值表：`Add` 追加一条记录，`Get` 做一次跳表查找，`NewIterator` 给刷盘或合并迭代器提供按序遍历。
- 表的底层是 `SkipList<const char*, KeyComparator>`：键的类型是「指向 arena 里一段字节的指针」，比较靠 `KeyComparator` 把两段字节按 Varint 长度前缀先解出来，再交给 `InternalKeyComparator`。
- 跳表本身没有删除：删数据通过写入一条墓碑（`kTypeDeletion`）表达，物理删除只在整表析构时发生。

## 机制是什么

### 一条记录长这样

`Add(SequenceNumber s, ValueType type, const Slice& key, const Slice& value)` 先在 `arena_` 里申请一段连续内存，然后依次写入：

1. `key_size`：`varint32` 的 `internal_key.size()`，也就是「用户键长度 + 8」。
2. `key bytes`：用户键的原始字节。
3. `tag`：`uint64((sequence << 8) | type)`，用 `EncodeFixed64` 写 8 字节。
4. `value_size`：`varint32` 的 `value.size()`。
5. `value bytes`：值本身。

也就是说一条记录的字节数是 `VarintLength(internal_key_size) + internal_key_size + VarintLength(val_size) + val_size`，`internal_key_size` 就是 `key_size + 8`。代码末尾有一个 `assert(p + val_size == buf + encoded_len)` 校验写完的指针正好落在申请段的末尾。

### 跳表的键为什么是指针

`typedef SkipList<const char*, KeyComparator> Table;`——键不是 `Slice` 而是 `const char*`。因为比较函数需要知道「长度在哪儿」，而长度是写在字节段开头的 varint；`KeyComparator::operator()` 里用 `GetLengthPrefixedSlice(aptr)` 各取一个 `Slice`，再调 `comparator.Compare(a, b)`。

`InternalKeyComparator` 的比较规则是 LevelDB 全部内部排序的根：**用户键按升序，同一个用户键内按序列号降序**。这样一次查找拿到的最前面那条就是最新版本。

### 查一次的过程

`Get(const LookupKey& key, std::string* value, Status* s)` 先用 `key.memtable_key()` 拿到「带长度前缀的查找字节串」，然后 `iter.Seek(memkey.data())`——一次跳表查找定位到第一条不小于它的节点。若有效，连解析：

- 读出 `key_length`；
- 用 `comparator_.comparator.user_comparator()` 比较用户键是否相等；
- 取出 `tag = DecodeFixed64(key_ptr + key_length - 8)`，用 `tag & 0xff` 判类型：`kTypeValue` 就把值拷进 `*value` 并返回 `true`；`kTypeDeletion` 设 `*s = Status::NotFound(Slice())` 并返回 `true`；其他情况落到 `return false`。

注意三点：**不在这里比对序列号**（注释写明 Seek 已经跳过了太大的序列号）；**返回 true 意味着「这条表给出了确定答案」**，NotFound 也是一个答案；返回 false 才是「这张表里没有这条键，继续看下一层」。

### 迭代器怎么包装

`MemTableIterator` 包住 `Table::Iterator`，`Seek` 先 `EncodeKey(&tmp_, k)` 把目标键变成带长度前缀的串，再转给底层；`key()` 返回 `GetLengthPrefixedSlice(iter_.key())`（内部键），`value()` 则是「内部键之后的下一段长度前缀串」。`status()` 永远返回 `Status::OK()`——内存表没有 I/O 错误。

### 跳表怎么找到一条记录

`FindGreaterOrEqual(key, prev)` 从 `head_` 出发，层级从 `GetMaxHeight() - 1` 开始：

- 读当前节点的 `Next(level)`，如果它「排在 key 之前」（`KeyIsAfterNode(key, next)` 为真），就顺着这条链往前走一步；
- 否则这一层走不动了：把当前节点记进 `prev[level]`（如果调用方传了 prev），然后 `level--` 降到下一层；
- 降到第 0 层时，`next` 就是「第一个不小于 key 的节点」，直接返回。

`key()` 与 `value()` 都只是对原始指针位移的薄封装：`key()` 用 `GetLengthPrefixedSlice` 读内部键，`value()` 则从内部键之后的数据再读一次长度前缀。不拷贝、不构造新对象——这是它是「零开销封装」的原因。

### 为什么比较要先读长度

`GetLengthPrefixedSlice(const char* data)` 里面是 `GetVarint32Ptr(p, p + 5, &len)`，注释写明「+5：我们假定 p 没有被破坏」——最多读 5 个字节判断一个 varint32。因为每条记录开头先放长度，`KeyComparator` 才能在一段没有终止符的字节里安全地切出 `Slice`。若改用 C 字符串或固定长度键，这段解码就可以省掉，但 LevelDB 选择了支持任意二进制键。

### 跳表怎么找到一条记录

`FindGreaterOrEqual(key, prev)` 从 `head_` 出发，层级从 `GetMaxHeight() - 1` 开始：

- 读当前节点的 `Next(level)`，如果它「排在 key 之前」（`KeyIsAfterNode(key, next)` 为真），就顺着这条链往前走一步；
- 否则这一层走不动了：把当前节点记进 `prev[level]`（如果调用方传了 prev），然后 `level--` 降到下一层；
- 降到第 0 层时，`next` 就是「第一个不小于 key 的节点」，直接返回。

`key()` 与 `value()` 都只是对原始指针位移的薄封装：`key()` 用 `GetLengthPrefixedSlice` 读内部键，`value()` 则从内部键之后的数据再读一次长度前缀。不拷贝、不构造新对象——这是它是「零开销封装」的原因。

### 为什么比较要先读长度

`GetLengthPrefixedSlice(const char* data)` 里面是 `GetVarint32Ptr(p, p + 5, &len)`，注释写明「+5：我们假定 p 没有被破坏」——最多读 5 个字节判断一个 varint32。因为每条记录开头先放长度，`KeyComparator` 才能在一段没有终止符的字节里安全地切出 `Slice`。若改用 C 字符串或固定长度键，这段解码就可以省掉，但 LevelDB 选择了支持任意二进制键。

## 数据结构长什么样

### 五个成员

| 成员 | 类型 | 作用 |
|---|---|---|
| `comparator_` | `KeyComparator` | 保存一个 `InternalKeyComparator`，比较两段可变长记录 |
| `refs_` | `int` | 引用计数，`Ref` 加一、`Unref` 减一归零即 `delete this` |
| `arena_` | `Arena` | 所有记录与跳表节点的内存池，整块分配、不复用 |
| `table_` | `SkipList<const char*, KeyComparator>` | 跳表本体 |
| — | — | 注意析构函数是私有，只能经 `Unref` 触发 |

### 跳表的节点与高度

`Node` 的布局是「若干层指针 + 键」，每层指针指向下一节点；节点高度在插入时随机决定：

- `kMaxHeight = 12`，即最多 12 层；
- 新节点高度由 `RandomHeight()` 给出，概率随层数递减（1/4 的提升概率，注释在 `RandomHeight` 里）；
- 维护一个 `max_height_`，每层由 `head_` 哨兵节点开头，`FindGreaterOrEqual(key, prev)` 从最高层向下走，顺路把每层的「前驱」记进 `prev` 数组——这个数组正是 `Insert` 要用的。

### 不变式（头文件注释里写明的）

1. 已分配的节点在跳表析构前**永不被删除**；
2. 节点挂进跳表后，除 `next`/`prev` 指针外的内容**不可变**；只有 `Insert` 会改表，并且用 release 语义把新节点发布出去；
3. 读不需要内部锁，但要求「读的过程中这张表不被销毁」（由外部生命周期保证）。

### 查找时 `prev` 数组的用途

`FindGreaterOrEqual` 的 `prev` 参数是给 `Insert` 准备的：它把每一层的「前一个节点」写下来，`Insert` 后边就能直接改这些节点的 `next`。`FindGreaterOrEqual` 的注释说得很直白：「如果 prev 非空，就把 `prev[level]` 填成每一层的相对前驱」。`Contains` 传的是 `nullptr`——它只关心结果，不关心路径。

### 节点数组的布局（文字版）

```
Node:  [ key ][ atomic<Node*> next_[0] ][ next_[1] ] ... [ next_[height-1] ]
                ^ 第 0 层                ^ 第 1 层
```

头文件里 `next_[1]` 只声明了一个元素，多出来的高度靠 `NewNode` 申请时**多给 `(height - 1)` 个指针**的字节；这是 C++ 里常见的「变长结构体内联数组」写法。第 0 层是完整的单链表，上层是每隔若干节点才出现的「快车道」。

### 查找时 `prev` 数组的用途

`FindGreaterOrEqual` 的 `prev` 参数是给 `Insert` 准备的：它把每一层的「前一个节点」写下来，`Insert` 后边就能直接改这些节点的 `next`。`FindGreaterOrEqual` 的注释说得很直白：「如果 prev 非空，就把 `prev[level]` 填成每一层的相对前驱」。`Contains` 传的是 `nullptr`——它只关心结果，不关心路径。

### 节点数组的布局（文字版）

```
Node:  [ key ][ atomic<Node*> next_[0] ][ next_[1] ] ... [ next_[height-1] ]
                ^ 第 0 层                ^ 第 1 层
```

头文件里 `next_[1]` 只声明了一个元素，多出来的高度靠 `NewNode` 申请时**多给 `(height - 1)` 个指针**的字节；这是 C++ 里常见的「变长结构体内联数组」写法。第 0 层是完整的单链表，上层是每隔若干节点才出现的「快车道」。

## 怎么实现的

### Add：不查重、不覆盖

`MemTable::Add` 直接 `arena_.Allocate`，然后把 5 个字段顺序写进去，最后 `table_.Insert(buf)`。它**不检查键是否已经存在**——同一用户键、不同序列号的记录可以共存，这是 LSM 的常态：同一个键在一张内存表里出现多次，靠比较器里「序列号降序」决定谁先被读到。`SkipList::Insert` 的前置条件是「列表里没有与 key 相等的条目」，这里的相等是**严格按比较器相等**，而比较器带序列号，所以同键不同序号并不相等。

### 内存大小就是 Arena 的大小

`ApproximateMemoryUsage()` 直接返回 `arena_.MemoryUsage()`。跳表节点与记录的字节都从同一个 Arena 里切出去，所以这个数是「这张表占了多少」，不需要再逐节点数。`MemTable` 不单独统计节点数、也不做容量上限判断；什么时候轮转由外部（`DBImpl` 的写路径）按这个近似值决定。

### Get 返回 bool 的三含义

| 返回值 | `*s` | 含义 |
|---|---|---|
| `true` | 空（默认 OK） | 内存表里找到了这个键的最新值，直接是确定答案 |
| `true` | `NotFound` | 内存表里最近的一条是该键的墓碑，说明它「存在但已删除」，不用再向下看 |
| `false` | 未改 | 内存表没有这条键，调用方继续去 `imm_` 或 SST 里找 |

这一层「bool + status」的组合是 LevelDB 读路径的一个关键约定：**bool 表示有没有结论，status 表示结论是什么**。

### 序列号与类型被塞进同一个 64 位 tag

`tag = (s << 8) | type`。低 8 位是类型（`kTypeDeletion = 0x0`、`kTypeValue = 0x1`），高 56 位是序列号，所以 `kMaxSequenceNumber` 最大取到 `(1<<56)-1`。这个布局让「按序列号降序」和「按类型」可以一次比较完成，也解释了 `kValueTypeForSeek` 为什么取「编号最大的 ValueType」（查某序列号时，要让同序列号的存在记录排在墓碑前面）。

### Insert：先想清楚「谁来同步」

`SkipList` 的头注释把线程模型写得很清楚：**写要求外部同步，读不需要内部锁**。`Insert` 开头就有一个 TODO 注释，说明这里可以直接用无屏障的 `FindGreaterOrEqual`，因为调用方已经串行化了；注释也提醒这一步只是优化机会。`DBImpl` 那边确实用一个写锁把对内存表的 `Add` 串起来。

### 新层从 head_ 出发

如果新节点的高度超过了当前的 `max_height_`，`Insert` 会先把 `prev[i] = head_` 把这些新层的「前驱」设成头节点，再用 `max_height_.store(height, std::memory_order_relaxed)` 抬高表高。注释解释了为什么可以不额外加同步：并发读者若看到新高度，要么看到 `head_` 上新层的空指针（马上降到下一层），要么看到已经挂好的新节点。

### 挂链的顺序

`x->NoBarrier_SetNext(i, prev[i]->NoBarrier_Next(i))` 先把新节点在每层接到原后继上，再 `prev[i]->SetNext(i, x)` 用 release 语义把新节点发布出去。先接后继、后改前驱这个顺序保证了并发读者任何时候看到的都是一条完整的链。

### 内存从哪来

`NewNode(key, height)` 用 `arena_->AllocateAligned(sizeof(Node) + sizeof(std::atomic<Node*>) * (height - 1))` 申请，等于「一个内联指针数组摊在节点尾巴上」。`Arena` 只给对齐，不做释放——这对应了跳表「节点永不删除」的不变式；直到整个 `MemTable` 析构，`arena_` 连同所有节点一起还给系统。

### Insert：先想清楚「谁来同步」

`SkipList` 的头注释把线程模型写得很清楚：**写要求外部同步，读不需要内部锁**。`Insert` 开头就有一个 TODO 注释，说明这里可以直接用无屏障的 `FindGreaterOrEqual`，因为调用方已经串行化了；注释也提醒这一步只是优化机会。`DBImpl` 那边确实用一个写锁把对内存表的 `Add` 串起来。

### 新层从 head_ 出发

如果新节点的高度超过了当前的 `max_height_`，`Insert` 会先把 `prev[i] = head_` 把这些新层的「前驱」设成头节点，再用 `max_height_.store(height, std::memory_order_relaxed)` 抬高表高。注释解释了为什么可以不额外加同步：并发读者若看到新高度，要么看到 `head_` 上新层的空指针（马上降到下一层），要么看到已经挂好的新节点。

### 挂链的顺序

`x->NoBarrier_SetNext(i, prev[i]->NoBarrier_Next(i))` 先把新节点在每层接到原后继上，再 `prev[i]->SetNext(i, x)` 用 release 语义把新节点发布出去。先接后继、后改前驱这个顺序保证了并发读者任何时候看到的都是一条完整的链。

### 内存从哪来

`NewNode(key, height)` 用 `arena_->AllocateAligned(sizeof(Node) + sizeof(std::atomic<Node*>) * (height - 1))` 申请，等于「一个内联指针数组摊在节点尾巴上」。`Arena` 只给对齐，不做释放——这对应了跳表「节点永不删除」的不变式；直到整个 `MemTable` 析构，`arena_` 连同所有节点一起还给系统。

## 一次操作里数据怎么变

### Add 三次写入

1. `arena_.Allocate(encoded_len)` 从内存块尾部切出一段 `buf`；
2. `EncodeVarint32(buf, internal_key_size)` 写长度，`memcpy` 写用户键，`EncodeFixed64` 写 tag，再 `EncodeVarint32` 写值长、`memcpy` 写值；
3. `table_.Insert(buf)`：取一个随机高度、逐层找插入位置、release-store 把新节点挂进各层。

### Get 三次判断

1. `iter.Seek(memkey.data())` 定位到第一个 `>= memkey` 的节点；
2. 有效则解出 `key_length` 与用户键，用用户比较器判断是否相等；
3. 相等则取 tag，`tag & 0xff` 分派到 `kTypeValue` 或 `kTypeDeletion`。

### 一次读的路径终点

`MemTable` 只看到内存：`db_impl` 先查 `mem_` 再查 `imm_` 再查各层 SST。如果这一层返回 `false`，读就继续往下；返回 `true` 且 `*s` 为 `NotFound`，读就以找不到收场——不会再翻更旧的数据。

### 把 Add 的字节流画出来

一条 `Add(s=7, type=kTypeValue, key="foo", value="bar")` 的记录，申请到的字节串依次是（`|` 只是分隔符，不占字节）：

```
| 0x0b | f o o | tag(8 字节) | 0x03 | b a r |
  ^varint  ^长度 3   ^0x07<<8|0x01  ^值长
  内部键长度 = 3 + 8 = 11
```

`0x0b` 是 varint 编码的 11。总长度是 1 + 11 + 1 + 3 = 16 字节。`buf` 的地址同时就是 `SkipList` 的键——跳表只存这个指针，不拥有也不复制这段字节，它跟着 `arena_` 一起活。

### 读一遍验证一遍

`Get` 从 `iter.Seek` 返回后，先 `GetVarint32Ptr(entry, entry + 5, &key_length)` 拿内部键长度，再用 `internal_key_size - 8` 得到用户键长度去比较；相等后再取紧跟在用户键后面的 8 字节 tag。注意 `key_length - 8` 这个减法：**内部键恒为「用户键 + 8 字节 tag」**，所以用户键长度是不用单独存的。

### 把 Add 的字节流画出来

一条 `Add(s=7, type=kTypeValue, key="foo", value="bar")` 的记录，申请到的字节串依次是（`|` 只是分隔符，不占字节）：

```
| 0x0b | f o o | tag(8 字节) | 0x03 | b a r |
  ^varint  ^长度 3   ^0x07<<8|0x01  ^值长
  内部键长度 = 3 + 8 = 11
```

`0x0b` 是 varint 编码的 11。总长度是 1 + 11 + 1 + 3 = 16 字节。`buf` 的地址同时就是 `SkipList` 的键——跳表只存这个指针，不拥有也不复制这段字节，它跟着 `arena_` 一起活。

### 读一遍验证一遍

`Get` 从 `iter.Seek` 返回后，先 `GetVarint32Ptr(entry, entry + 5, &key_length)` 拿内部键长度，再用 `internal_key_size - 8` 得到用户键长度去比较；相等后再取紧跟在用户键后面的 8 字节 tag。注意 `key_length - 8` 这个减法：**内部键恒为「用户键 + 8 字节 tag」**，所以用户键长度是不用单独存的。

### 刷盘时怎么把整张表读出来

内存写满之后，刷盘线程会调 `MemTable::NewIterator()`，沿着跳表第 0 层按顺序把记录交出去，每条记录转成 SST 中的条目（内部键与值原样搬走）。这一步没有额外的排序——**跳表本身就是有序的**，刷盘只需要顺序写。这也是内存表选跳表的直接理由：如果用的是哈希表，刷盘前还得先排一次序。

### 写到 `imm_` 再析构

切换内存表时，`DBImpl` 把旧的 `mem_` 变成 `imm_`，并把它 `Ref` 住，直到后台把 `imm_` 刷完才 `Unref`。读路径要依次问 `mem_`、`imm_`、各层 SST——所以 `Get` 的「返回 false 就继续」这条约定，正是让多个内存表可以逐个问过去的接口基础。引用计数归零时 `Unref` 里 `delete this`，析构里还有 `assert(refs_ == 0)` 作为最后一道保险。

## 关键取舍

- **跳表而不是哈希表**：哈希做点查更快，但刷盘与合并需要按序遍历，跳表天然有序；代价是每次查找都要从最高层逐层下降。
- **只增不删**：节点永不移出跳表，删数据靠墓碑。好处是读不需要任何锁与引用管理，不用处理「节点被并发释放」；代价是墓碑会占空间、刷盘后仍然保留，直到压缩时被丢弃。
- **Arena 整块分配**：节点与记录同池，避免逐条 `new` 的开销；代价是整表析构才统一释放，没有逐条回收。
- **键里带序列号**：让同一用户键的多版本共存，也让「先看最新版本」变成比较器的一次排序；代价是每次比较都要解长度前缀。

- **内存表与跳表分层，但不互相知道细节**：`MemTable` 只依赖 `SkipList` 的 `Insert` / `Iterator` 接口，比较规则由 `KeyComparator` 注入；换一种有序结构只需换掉模板参数，`MemTable` 的 `Add` / `Get` 不用动。
- **`ApproximateMemoryUsage` 是近似值**：它把整块 Arena（包括对齐浪费与跳表节点）全算进去，不是逐条累加。好处是便宜，坏处是「写满阈值」的判定依赖块分配器的大小——它给出的量级是对的，不是精确值。

- **内存表与跳表分层，但不互相知道细节**：`MemTable` 只依赖 `SkipList` 的 `Insert` / `Iterator` 接口，比较规则由 `KeyComparator` 注入；换一种有序结构只需换掉模板参数，`MemTable` 的 `Add` / `Get` 不用动。
- **`ApproximateMemoryUsage` 是近似值**：它把整块 Arena（包括对齐浪费与跳表节点）全算进去，不是逐条累加。好处是便宜，坏处是「写满阈值」的判定依赖块分配器的大小——它给出的量级是对的，不是精确值。

## 边界与常见误解

- **以为 Get 会比对序列号**：并不会；`Seek` 已经把「序列号太大」的条目跳过去了，Get 只比较用户键是否相等。
- **以为跳表里键必须唯一**：比较器把序列号算进去，同用户键不同序号并不相等，所以可以共存。
- **以为删除会从表里移除节点**：删除只是写一条 `kTypeDeletion`，节点仍在，直到整张表析构。
- **以为 `status()` 能报错**：`MemTableIterator::status()` 恒返回 `Status::OK()`，内存表没有 I/O 层。

- **以为 `SkipList` 会把相等的键顶掉**：`Insert` 的头注释写明「要求列表中没有与 key 相等的条目」，`Insert` 里还有 `assert(x == nullptr || !Equal(key, x->key))`；插入重复键是调用方违规，Debug 构建会直接断言失败。
- **以为 Arena 会给回收内存**：它只增不还；这就是跳表节点能永不被删除的前提。
- **以为 `NewIterator` 返回的迭代器是线程安全的**：头文件只承诺「迭代器有效期间内存表必须活着」，并要求读与写之间由外部保证顺序。

- **以为 `SkipList` 会把相等的键顶掉**：`Insert` 的头注释写明「要求列表中没有与 key 相等的条目」，`Insert` 里还有 `assert(x == nullptr || !Equal(key, x->key))`；插入重复键是调用方违规，Debug 构建会直接断言失败。
- **以为 Arena 会给回收内存**：它只增不还；这就是跳表节点能永不被删除的前提。
- **以为 `NewIterator` 返回的迭代器是线程安全的**：头文件只承诺「迭代器有效期间内存表必须活着」，并要求读与写之间由外部保证顺序。

## 源码落点

- `db/memtable.cc`：`MemTable::Add`、`MemTable::Get`、`MemTable::ApproximateMemoryUsage`、`MemTableIterator`、`GetLengthPrefixedSlice`、`EncodeKey`。
- `db/memtable.h`：`MemTable` 的五个成员与 `Ref` / `Unref`。
- `db/skiplist.h`：`SkipList::Insert`、`FindGreaterOrEqual`、`RandomHeight`、`kMaxHeight`、`Node` 的层级布局。
- `db/dbformat.h` / `db/dbformat.cc`：`InternalKeyComparator`、`ValueType`、`kMaxSequenceNumber`、`ExtractUserKey`。

- `db/memtable.cc`：`MemTable::MemTable`、`MemTable::Add`、`MemTable::Get`、`MemTable::ApproximateMemoryUsage`、`MemTable::NewIterator`、`MemTable::KeyComparator::operator()`、`MemTableIterator`、`GetLengthPrefixedSlice`、`EncodeKey`。
- `db/memtable.h`：`MemTable` 的成员与 `Ref` / `Unref`、`typedef SkipList<const char*, KeyComparator> Table`、私有析构。
- `db/skiplist.h`：`SkipList`、`Node`、`NewNode`、`RandomHeight`（`kBranching = 4`）、`FindGreaterOrEqual`、`Insert`、`Contains`、`Iterator`（`Valid` / `key` / `Next` / `Prev` / `Seek` / `SeekToFirst` / `SeekToLast`）、`kMaxHeight = 12`、`max_height_`。
- `db/dbformat.h` / `db/dbformat.cc`：`InternalKeyComparator::Compare`、`ValueType`、`kMaxSequenceNumber`、`ExtractUserKey`、`ParseInternalKey`。
- `util/coding.h`：`GetVarint32Ptr`、`VarintLength`、`EncodeVarint32`、`EncodeFixed64`、`DecodeFixed64`。

## 参考

- [LevelDB 源码仓库](https://github.com/google/leveldb)：`db/memtable.cc` 与 `db/skiplist.h`，本页全部符号的出处。
- [LevelDB 文档（doc/index.md）](https://github.com/google/leveldb/blob/main/doc/index.md)：说明 memtable 与 SST 的关系。

## 与主核 / AI 的关系

内存表这一层决定了 LSM 的写路径形态：**追加写、按有序结构组织、删除写成墓碑**。主核的写缓冲若照此设计，可以把「点查要快」与「刷盘要顺序」统一在一张有序结构上；若改用哈希，就要为刷盘额外维护一份有序索引。跳表「读无锁、写要外部串行化」的约束也值得记住：它把并发控制完全留给上层，这正是 LevelDB 只用一个写锁就能把写路径串起来的原因之一。
