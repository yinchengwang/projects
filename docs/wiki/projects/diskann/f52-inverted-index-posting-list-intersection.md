---
project: diskann
feature: inverted-index-posting-list-intersection
title: 倒排索引与 posting list 求交：字段值编码成 KV 键，值下挂文档位图，AND 时把位图逐项求交
page_type: feature
schema_version: 2
refs:
  - path: diskann-label-filter/src/kv_index/generic_index.rs
    symbols: [GenericIndex, new, normalize_field, reverse_key, serialize_key_list, deserialize_key_list]
  - path: diskann-label-filter/src/kv_index/inverted_index_provider_impl.rs
    symbols: [insert, delete, update, batch_insert]
  - path: diskann-label-filter/src/kv_index/query_evaluator_impl.rs
    symbols: [evaluate_query]
  - path: diskann-label-filter/src/kv_index/posting_list_accessor_impl.rs
    symbols: [get_posting_list]
  - path: diskann-label-filter/src/traits/posting_list_trait.rs
    symbols: [PostingList, PostingListAccessor, RoaringPostingList, intersect, union, difference]
  - path: diskann-label-filter/src/traits/query_evaluator.rs
    symbols: [QueryEvaluator, evaluate_query, is_match, count_matches]
  - path: diskann-label-filter/src/traits/inverted_index_trait.rs
    symbols: [InvertedIndexProvider]
  - path: diskann-label-filter/src/traits/key_codec.rs
    symbols: [KeyCodec, DefaultKeyCodec, encode_field_value_key]
---
# 倒排索引与 posting list 求交：字段值编码成 KV 键，值下挂文档位图，AND 时把位图逐项求交

## 先讲个场景

给向量库补上布尔属性过滤，有一种经典答案叫倒排索引：预先为每个“字段值”维护一张表，表里写着哪些文档拥有这个值；查询 `color=red AND size=large` 时，把两张表取出来求交集，交集里的文档就是同时满足两个条件的文档。`diskann-label-filter` 的 `GenericIndex` 就是这么一种索引：它把字段名和取值编码成一个字节键，把文档编号集合序列化后当作这个键的值，存在任意实现 `KvStore` 的后端里。比如某服务把每篇文档打上颜色和尺寸两个标签，想快速找出“红色且大号”的商品或文档，按理只需查两张预先维护好的名单、取交集即可，不必逐篇检查。与上一页的位图属性存储相比，这里是“从值查文档”：前者按向量 id 问它带哪些标签，后者按标签问命中哪些向量，两种视图分别服务于逐点判定和集合求交。本页按真实代码讲清楚三件事：键与值怎么组织、写入删除怎么维护两张互逆的表、`evaluate_query` 又是如何把语法树翻成 posting list 的并交运算的。

<figure class="wiki-viz" data-viz="diskann-f52-posting-segments" data-kind="array-segments" data-title="一个键下的 posting list：文档 id 去重并按升序存放"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f52-posting-segments.html" title="一个键下的 posting list：文档 id 去重并按升序存放" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`GenericIndex<S, PL, K>` 把 `InvertedIndexProvider`（增删改与批量操作）、`PostingListAccessor`（按键取一张 posting list）与 `QueryEvaluator`（把 `ASTExpr` 求值成一个 posting list）三个 trait 实现在同一个结构上。`PostingList` 抽象了文档集合的运算，`RoaringPostingList` 是其中一种实现；`DefaultKeyCodec` 负责把字段值编码成有序字节键。图上说“文档 id 升序”，这是集合有序枚举的性质，并不是源码里有一段手写的双指针求交循环。

## 机制是什么

键值组织是“三张逻辑表叠在一个 KV 里”。主表：键是编码后的字段值（例如 `color\0S|red`），值是这张 posting list 的序列化字节。反向表：键是 `@R:{doc_id}`，值是这份文档涉及的全部主表键的序列化列表，写入时随属性写一次，删除或覆盖时据此逐个去撤。两者合起来既能回答“哪些文档有这个值”（直接查主表），也能回答“这份文档改了标签该动哪些表”（查反向表）。查询求值只读主表：每个 `Compare` 子树取一张表或扫一段区间，`And` 把子结果逐项求交，`Or` 逐项求并；computed 的交集本身也是一个 posting list，可以直接交给下一轮求交。图里的双指针只是“两个有序 id 序列求交”的教科书行为；v0.63.0 的 `RoaringPostingList::intersect` 实际是 `rb.clone()` 后与另一个位图按位与，复杂度由 Roaring 容器的压缩块决定，不是简单的两指针循环。

<figure class="wiki-viz" data-viz="diskann-f52-two-pointer" data-kind="step-machine" data-title="两条 posting list 求交的双指针行为：谁小谁前进，相等输出并同进（概念示意）"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f52-two-pointer.html" title="两条 posting list 求交的双指针行为：谁小谁前进，相等输出并同进（概念示意）" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`GenericIndex<S, PL, K>` 有三个字段：`store: Arc<S>`（KV 后端）、`_pl: PhantomData<PL>`、`_kc: PhantomData<K>`，外加可选的 `field_normalizer: Option<Arc<dyn Fn(&str) -> String + Send + Sync>>`。`PL` 与 `K` 是零大小标记，只在编译期约束类型；真正存数据的是 `store`。`GenericIndex::new` 把 normalizer 置空；`with_field_normalizer` 可以注入字段名规范化函数，`normalize_field` 在有它时调用它，否则原样返回字段名（注释说默认把点号转成 JSON Pointer 路径，但代码实际不做这种转换，需要调用方自己传函数）。

posting list 一侧，trait `PostingList: Clone + Sized + Send + Sync` 定义了九项能力：`len`、`contains(usize)`、`serialize`、`deserialize`、`empty`、`is_empty`、`insert`、`remove`、`union`、`intersect`、`difference`。`RoaringPostingList` 只有一个字段 `pub rb: RoaringBitmap`，元素是 `u32`：`contains` 与 `insert`、`remove` 都把传入的 `usize` 转成 `u32`，`len` 把 `u32` 长度转回 `usize`。所以它能承载的文档 id 实际上限定在 32 位范围内。序列化全靠 `roaring` 的 `serialize_into` 与 `deserialize_from`；`deserialize` 把 roaring 的错误包成 `PostingListError`。`intersect` 是 `rb.clone()` 再 `&= &other.rb`，返回的新列表与原两侧互不影响。

键编码一侧，trait `KeyCodec` 有两个方法：`encode_field_value_key` 与 `decode_field_value_key`。`DefaultKeyCodec` 的 `decode` 是 `todo!()`，只用编码方向。编码格式是“字段名 + `FIELD_SEPARATOR`（`\0`）+ 类型前缀 + 值文本”：类型前缀常量 `I`、`F`、`S`、`B` 分别对应整型、浮点、字符串、布尔。整数用 `(n as u64) ^ 0x8000_0000_0000_0000` 翻转符号位再输出十六位十六进制，让负数排在正数之前；浮点先取 `to_bits`，非负的翻转最高位、负的按位取反，于是 IEEE 754 的位模式在字节序下也保持大小顺序；字符串原样拼接；布尔编码成 `1`/`0`。空值 `Empty` 走字符串分支变成空串。正因这些编码，同一字段下的数值键能在 KV 的字节范围扫描里按数值排序读出。

键范围还有另一种编码：反向表键 `reverse_key(doc_id)` 生成 `@R:{doc_id}`。其值 `serialize_key_list` 先写四个字节的小端计数，随后对每个键写四个字节的小端长度加键字节；`deserialize_key_list` 逆过程逐项检查是否越界、末尾是否有多余字节，不一致就报 `IndexError::corrupt_data`。正规路径还做了溢出保护，用 `checked_add` 累加总长度。

把这些类型串起来看，存储层是三个 trait 接口拼装的：`KvStore` 的键与值都是字节切片，`PostingList` 的值是 `Vec<u8>`、键是 `Vec<u8>`，`KeyCodec` 负责字段值到 `Vec<u8>`。查询输出 `PL` 类型本身不知道“字段名”“属性值”是什么意思，只知道是一个能插入文档 id、能求交与求并的集合；文档 id 的类型在 `GenericIndex` 里固定为 `usize`，`PostingList` 的方法则固定接收 `usize`。这就是为什么 `RoaringPostingList` 里能看到那么多 `as u32` 与 `as usize` 转换。写侧还有一套“结构信息”存在键值里：反向键 `@R:{doc_id}` 是一份普通 KV 条目，与主表键同处一个命名空间，文档 id 相同的反向键既能从 KV 里按字节查出来，又能被 `store.range` 扫出来；如果外部代码直接对整张 KV 做全量范围扫描，需要注意反向键也会出现在结果里，取 posting list 时只看编码后的字段值键。

字段名规范化的结构是 `GenericIndex` 的第四个字段 `field_normalizer`：一个可选的 `Arc<dyn Fn(&str) -> String + Send + Sync>`。`new` 不装它，`with_field_normalizer` 装。`normalize_field` 有它时调用它，否则返回原字段名。注释里举的例子是把点号换成斜杠，但那只是调用方可以传入的函数示例，引擎自己不做这一步。所有查询比较分支在编码字段值之前都会先调用 `normalize_field`；写入路径的 `insert` 则直接用 `attributes` 里的字段名，因此“写入与查询用同一套名字”是通过调用方一致性来保证的。这层抽象让同一个 `GenericIndex` 能适配不同来源的键风格，也让键空间结构保持不变。

## 怎么实现的

<figure class="wiki-viz" data-viz="diskann-f52-eval-path" data-kind="flow-chart" data-title="evaluate_query 的分派：AND 求交、OR 求并、等值取表、范围扫描"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f52-eval-path.html" title="evaluate_query 的分派：AND 求交、OR 求并、等值取表、范围扫描" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

### 写入：先查表，再插文档，最后写反向表

`inverted_index_provider_impl.rs` 里的 `insert(doc_id, attributes)` 不做“先删旧”的检查，直接对每个 `(field, value)` 编码一个键，调用 `get_or_empty_posting_list` 取出已有列表（没有就给空列表），对其 `insert(doc_id)` 后序列化并 `store.set(&key, &bytes)`。所有键收集进 `keys` 向量，循环结束后把 `reverse_key(doc_id)` 对应的键列表序列化写进 KV，然后返回 `Ok(())`。这里的一个细节：它不再区分“新文档”和“覆盖写”，同一个 doc_id 二次插入且属性变了，旧键上的 id 会残留，直到调用 `delete` 或 `update`；`update` 的实现就是先 `delete` 再 `insert`。`traits/inverted_index_trait.rs` 里那个测试模块自带的参考实现（`reference_impl::GenericInvertedIndex`）反而在 `insert` 开头就检查反向键并在存在时先 `delete`。

### 删除：照反向表把文档从每张表里拿掉

`delete(doc_id)` 先读 `@R:{doc_id}`：不存在就直接 `Ok(())`（注释：文档不存在，无可删）。存在时反序列化出键列表，对每个键读主表当前字节、反序列化成 `PostingList`、`remove(doc_id)`；移除后列表为空就 `store.del(key)` 删掉整张表，否则序列化写回。最后删除反向键。注意这里两次使用 `remove` 返回值的方式不同：参考实现里是 `if pl.remove(label_id)` 才决定写回或删键，而 `GenericIndex` 的实现忽略返回值，直接按 `is_empty()` 判断。主表键和反向键始终成对更新，但整个流程是多次独立的 KV 操作，没有事务包裹。

### 批量操作只是循环

`batch_insert`、`batch_delete`、`batch_update` 在 `GenericIndex` 里都不做批处理：注释明确写着原子性不保证，当前只是顺序调用单个操作，未来可能改为 `batch_set` 等。`batch_update` 对每一项执行 `delete` 再 `insert`，中途出错可能留下部分已更新、部分未更新的状态。想要原子性得由调用方或 KV 后端提供。

### 读取一张表

`posting_list_accessor_impl.rs` 的 `get_posting_list(field, value)`：用默认 codec 编码键，`store.get(&key)`；有字节就 `PL::deserialize`，失败报 `IndexError::serialization`，没有返回 `None`。这里的 `Error` 类型是 `IndexError`，与另一个 `PostingListAccessor` 里的参考实现（模块内 `IndexError(String)`）不是同一个类型。

### AND：按子项顺序求交，空集提前停

`evaluate_query` 的 `And(subs)` 分支：空子项返回 `PL::empty()`；否则先算 `subs[0]` 作为累加器，随后对后面每个子项求值并 `acc = acc.intersect(&result)`，每轮结束检查 `acc.is_empty()`，为空就 `break` 并返回空集。这里有两点值得说：其一，子项顺序就是 AST 里的顺序，求值器没有按 posting list 长度排序、没有优先挑短表、也没有按选择性重排；其二，提前终止的条件是“交集已经为空”，如果累加器非空但它很长、后面的子项很短，它也不会先切换求交顺序。分页或排序的长尾代价由调用方负责。`is_match` 与 `count_matches` 的默认实现都是先 `evaluate_query` 再 `contains` 或 `len`，没有针对单文档判断走捷径。

### OR 与 NOT、NE、空表达式

`Or(subs)` 累加器从空列表起逐项 `union`，没有提前终止；空 `Or` 返回空列表。`Not` 直接返回 `QueryError::unsupported("NOT", ...)`，理由是需要文档全集来算补集；`Ne` 同样报不支持，建议改写查询。一个容易误记的点是空 `And`：它返回的是空列表（不是全集），和逻辑上“空合取为真”的直觉相反；空 `Or` 也返回空列表，这与“空析取为假”一致。源码测试 `test_evaluate_query_and_empty`、`test_evaluate_query_or_empty` 锁定了这两个行为。逻辑节点支持嵌套：外层 `And` 的某个子项可以是一棵 `Or` 子树，求值时会先递归得到那棵 `Or` 的并集位图，再把它当作一个操作数参与外层的求交；由于交集与并集都返回新列表，各子树的结果不会互相污染。

### 等值查询：编码、取表、缺失为空

`CompareOp::Eq(v)` 分支先 `AttributeValue::try_from(v)` 把 JSON 值转成属性值，失败就返回 `QueryError::invalid_query(field, ...)`（测试里 NaN、无穷、null 都走到这里）。成功后把字段名过一遍 `normalize_field`，再查 `get_posting_list`；有表直接返回，没有返回 `PL::empty()`。这就是“未出现过的字段或值给空集而不是报错”。

### 范围查询：按类型前缀扫两段区间

`Gt`、`Gte`、`Lt`、`Lte` 四个分支走同一模式：对规范化后的字段，先用 `get_integer_range_bounds` 得到整数段的 `(start_key, end_key)`，非空就对 `store.range(&start_key[..]..&end_key[..])` 迭代，每个值都反序列化为 posting list 并 `union` 进累加器；随后用 `get_float_range_bounds` 对浮点段做同样的事；两段并起来返回。也就是说，范围查询靠“键的字典序等于数值顺序 + 范围扫描”，一次比较根的求值本身要先并起区间内所有等值项的 posting list，随后再由上层 AND 去与别的子树求交。整数与浮点分属两套类型前缀，所以两段都要扫、再取并集，测试里的 `value` 同时放整数与浮点时，`>= 15` 能同时命中 `15.5` 与 `20`。

### 这张倒排索引与向量搜索的衔接

`GenericIndex` 只负责属性布尔过滤本身：它的输出是一张命中文档的 posting list。要把结果交给向量搜索，需要调用方把这张列表转成搜索的过滤条件，例如做图遍历时用它判定候选点是否在集合里，或作为白名单下发。本 crate 的 `QueryEvaluator::evaluate_query` 返回的是 `PL`，不直接执行任何近邻搜索；它与上一页的 `RoaringAttributeStore`（按向量取标签集合）是互补的两种视图。

### 求值器的时间与空间特征

把一次查询求值的成本拆开看有三块：其一，为每个比较叶子计算一张 posting list 的代价——等值是一次 KV 读取加一次反序列化，范围是按区间逐项读出并逐个与累加器求并，读出的等值项数越多越贵；其二，逻辑组合的代价——每个 AND 子项一次交集，每个 OR 子项一次并集，两者都新建列表、不考虑操作数大小；其三，中间结果的大小——求值过程中同时驻留哪些位图取决于 AST 形状，`Or` 累加器以及每轮新产生的交并结果都要等下一次覆盖旧值才释放。由此得到的建议是：把最可能筛空的等值条件写在 AND 前面只是让“提前停”更可能发生，而当整个 AND 结果非空时，任何子项的先后都不改变总工作量。若要减少总工作量，需要改写查询本身，例如先算一个窄的范围条件。

另外要区分“求值”和“读表”的入口：`PostingListAccessor::get_posting_list` 是公开的只读接口，能给外部传入 `AttributeValue` 取单键表；`QueryEvaluator::evaluate_query` 吃的是整棵 `ASTExpr` 树并返回结果列表；`is_match` 和 `count_matches` 由 trait 默认提供，内部都先完整求值。若外部只想验证一个具体文档是否满足条件，可以先用 `get_posting_list` 取相关键的表再 `contains(doc_id)`，但要自己处理逻辑组合。最后，`IndexError` 与 `QueryError` 是求值路径上的两种错误类型，前者来自写入与底层存储，后者来自求值与语法层，调用方要注意错误在 `query_evaluator_impl.rs` 里经 `QueryError::from` 互相转换，处理时按变体区分而不是假定来源。

### 与参考实现的关系

`traits/inverted_index_trait.rs` 末尾带 `#[cfg(test)]` 的 `reference_impl` 模块里还有一个 `GenericInvertedIndex`，它实现了同样三个 trait，用来在测试中比对行为；它多做了一件事：`insert` 开头若已有反向键就先删。生产路径应看 `kv_index/` 下的实现。本页的代码引用与行为描述以 `kv_index/` 下的 `GenericIndex` 为准，只有明确写“参考实现”时才指测试模块里的同名类型。

### 键的变换与自定义

`GenericIndex<S, PL, K>` 的泛型让你可以换 KV 后端、换 posting list 实现、换键编码规则。`KvStore` trait 定义 `get`、`set`、`del`、`range`、`batch_set`、`batch_get`、`batch_del`，测试用 `DummyKvStore` 是 `Mutex<HashMap<…>>` 的朴素实现，`range` 在它上面是线性过滤；真实后端如 BfTree 提供有序范围。字段名规范化是唯一可注入的查询侧变换：它只作用于求值时的字段名，不改变已经写入 KB 的键，所以写入与查询必须使用同一套规范化规则，否则查不到。默认 codec 把字段名直接拼进键，若字段名本身含 `\0`，就会与分隔符歧义，这一点代码没有防护。

### 求值器的错误面

`evaluate_query` 返回的 `QueryError` 至少有三种来源：NOT/NE 的不支持操作、等值查询里 JSON 值转 `AttributeValue` 失败的无效查询，以及来自 `store.get`、`range`、`PL::deserialize` 的内部错误。它们都经 `?` 向上抛；AND 循环里某一个子项出错会让整个求值失败，不会把该子项当空集继续。由于错误类型带字段名（无效查询时），调用方可以据此定位是哪个比较条件出了问题。

## 一次操作里数据怎么变

先用 `GenericIndex::insert(1, {color: red, size: large})`，再 `insert(2, {color: red, size: small})`，然后 `insert(3, {color: blue, size: large})`。第一次写入编码出 `color\0S|red` 与 `size\0S|large` 两个键，主表各自得到只含 1 的位图，反向键 `@R:1` 记录这两个键。第二次写入 `color\0S|red` 已存在，读出 `{1}`，`insert(2)` 后写回 `{1,2}`；`size\0S|small` 是新的，建表写 `{2}`；`@R:2` 记录这两个键。第三次同理，颜色键得到 `{1,2,3}`、尺寸键 large 得到 `{1,3}`，`@R:3` 记下它们。现在查询 `color=red AND size=large`：`evaluate_query` 先求第一项，得到 `{1,2,3}`；再求第二项得到 `{1,3}`；两者 `intersect` 得 `{1,3}`，非空，循环结束返回。若再追加一个条件 `size=small`，它得到 `{2}`，和 `{1,3}` 求交为空，`acc.is_empty()` 成立，立即停止，后面即使还有子项也不再求值。

再看一次更新：`update(2, {color: blue})` 先删后插。删除阶段读 `@R:2`，对颜色 red 键移除 2（变 `{1,3}`，仍非空，写回），对尺寸 small 键移除 2（变空，删键），再删 `@R:2`。插入阶段给颜色 blue 键加上 2（`{2,3}`），并把 `@R:2` 写成只含 `color\0S|blue` 的列表。此后 `color=red AND size=small` 的结果为空，因为第二项直接查不到键返回空列表，第一项是 `{1,3}`，一交即空。可见一次更新对主表的修改完全由反向表驱动：反向表是删除和覆盖的唯一路标。

对照着看单张 posting list 的变化：插入前，颜色 red 键的位图先是 `{1}`，再变成 `{1,2}`，最后变成 `{1,2,3}`；尺寸 large 键从无到 `{1}` 再到 `{1,3}`，small 键只有 `{2}`。每写一个文档都会把涉及的每个键都读出来、插一个 id、写回去。反向键的变化正好相反：每个文档一行，写着它该出现在哪些表里。更新的时刻，先按旧行把文档二从红色表和 small 表里摘掉，small 键因摘空而整条删除，然后按新行把它挂到蓝色表，并把反向行改成只指蓝色表。查询期间这些 KV 都不被修改，`evaluate_query` 新建的位图在使用完后就丢，因此一次查询对索引数据是无副作用的。若更新与查询并发，能否看到一致状态取决于 `KvStore` 后端的读写隔离；`GenericIndex` 自己不额外加锁，`Arc<S>` 只保证共享。

用一次查询观察中间数据的变化：对上面三篇文档求 `And([color=red, size=large])`，第一个子项读表得到位图 `{1,2,3}`，这个位图成为 `acc`；第二个子项读表得到 `{1,3}`；随后 `acc.intersect(&result)` 产生第三个新位图 `{1,3}`，前两个被丢弃。若对同一个 AND 再用一个 size=small 等值条件求交，`acc` 与 `{2}` 求交得到空位图，`is_empty` 为真，循环立即退出，返回空集；此时后续子项既没有查 KV，也没有产生任何结果位图。整个过程里 KV 内容保持不变，变换的是查询过程里位图的生命周期与引用关系。

## 关键取舍

把 posting list 当 KV 的值整体序列化，实现简单、后端只认字节读写；代价是每次插入或删除一个文档都要读出整张列表、反序列化、改一个元素再写回，列表越长写放大越明显。不维护有序数组上的别的位置索引、也不在查询侧重排求交顺序，换来的是求值器短小且与 AST 顺序一致；代价是“短列表先交”的优化缺席，仅有空集提前停的剪枝。

## 边界与常见误解

- **双指针求交在本实现里并不存在。** 指南里“谁小谁前进、代价与两表长度和成正比”描述的是有序双列表交集的一般性质；在实现里应看 `RoaringPostingList::intersect`：`rb.clone()` 后按位与，计代价要按 Roaring 位图而不是双指针循环。源码也没有基于文档频率挑选短表、或拿短表文档 id 当跳板去剪枝的逻辑。
- **“前缀过滤”在这个实现里指的是键的类型前缀区间扫描。** 范围查询用字段名加类型前缀（I 或 F）划定下界上界，扫描区间内的每个等值 posting list 并求并，不是“拿短表的文档 id 当跳表去剪枝”。
- **倒排索取的输出是文档集合，不是近邻结果。** `evaluate_query` 只做布尔过滤；把它接到向量搜索、再按结果剪图遍历，那是调用方的编排，本 crate 不提供这段胶水。
- **缺少文档全集，所以 NOT 和 NE 报错。** 求不了补集，要么改写查询，要么由调用方求补。
- **空 AND 返回空集而不是全集。** 与布尔代数习惯不同，源码如此；构造查询时应避免空的 `And` 列表。
- **未命中返回空集，非法值返回错误。** 字段或等值键不存在是正常的空结果；但把 NaN、无穷或 null 放进 `Eq` 会得到无效查询错误。
- **`insert` 不自动清除同一文档的旧标签。** 覆盖写请用 `update`（先删后插），或者先 `delete`；直接对同一 doc_id 再 `insert` 新属性会留下旧键上的成员。批量的三步操作都没有原子性保证。

## 源码落点

| 位置 | 符号 | 作用 |
|---|---|---|
| `diskann-label-filter/src/kv_index/generic_index.rs` | `GenericIndex`、`normalize_field`、`reverse_key`、`serialize_key_list` | 索引结构与反向键格式 |
| `diskann-label-filter/src/kv_index/inverted_index_provider_impl.rs` | `insert`、`delete`、`update`、`batch_*` | 写路径与顺序批处理 |
| `diskann-label-filter/src/kv_index/query_evaluator_impl.rs` | `evaluate_query` | AND 求交、OR 求并、EQ 取表、范围扫描 |
| `diskann-label-filter/src/kv_index/posting_list_accessor_impl.rs` | `get_posting_list` | 按键取 posting list |
| `diskann-label-filter/src/traits/posting_list_trait.rs` | `PostingList`、`RoaringPostingList`、`intersect` | 集合运算与位图实现 |
| `diskann-label-filter/src/traits/key_codec.rs` | `DefaultKeyCodec`、`encode_field_value_key` | 键编码与数值保序 |

## 参考

- [Roaring Bitmap 官网](https://roaringbitmap.org/)：位图交并运算与压缩容器的背景。
- [`roaring` crate 文档](https://docs.rs/roaring/latest/roaring/)：`RoaringBitmap` 的序列化与遍历语义。
- [倒排索引（维基百科）](https://en.wikipedia.org/wiki/Inverted_index)：字段值到文档集合映射的通用概念。

## 与主核 / AI 的关系

主核 `engine/db/` 若要在向量检索里支持等值与范围过滤，这类“按键编码 + posting list 值”的倒排索引可以直接复用，把范围扫描交给按字节序遍历的存储；注意本实现缺少文档全集导致 NOT/NOT EQUAL 需改写，以及写入非原子、`insert` 不清旧的边界。对 AI 检索服务，过滤条件往往变化多端，从倒排求值出的文档集合可以当作候选白名单交给 ANN 搜索，或者用 `is_match` 的思路在遍历中判断节点；代价是每次查询要先算出整个集合，若条件很宽、命中很多文档，集合本身的开销要与后续位图过滤比较后再选。
