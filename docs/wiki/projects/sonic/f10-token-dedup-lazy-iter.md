---
project: sonic
feature: token-dedup-lazy-iter
title: 词元去重与惰性迭代：UniqueBy 与 TokensIter 如何省掉重复索引和提前展开
page_type: feature
schema_version: 2
refs:
  - path: core/src/lexer/token.rs
    symbols: [UniqueBy, new_with_hasher, seen, TokensIter, Token, TokenSpan, hash, size_hint, PreprocessorOutput]
  - path: core/src/util/hash.rs
    symbols: [NoopU32HasherBuilder, NoopU32Hasher, write_u32, finish]
  - path: core/src/store/types.rs
    symbols: [StoreTermHash, From]
  - path: core/src/executor/push.rs
    symbols: [push, UniqueBy, add_term_to_iids, set_iid_to_terms, add_iid_to_terms]
  - path: core/src/store/kv/util.rs
    symbols: [prepend_u32_list]
---

# 词元去重与惰性迭代：UniqueBy 与 TokensIter 如何省掉重复索引和提前展开

## 先讲个场景

`PUSH` 一段文档时，同一个词往往出现很多次：技术文章里 `index`、`search` 反复出现，长文档里某些词甚至几十上百次。如果把每个词元都写进 KV 的 posting，倒排列表里会挂着一堆重复的 IID——同一个对象对同一个词贡献多条 posting。这在功能上不影响查询（去重可以在读侧做），但会把写放大与存储放大好几倍。

Sonic 的选择是在写入路径上就把重复词合并成一份：`push` 拿到的 `UniqueBy` 迭代器只吐出每个词哈希第一次出现的 token，后面重复的都被吞掉。与此同时，词元本身不是一次性展开成 `Vec<Token>`，而是 `TokensIter` 每次 `next()` 借出一个；调用方要多少个就取多少个，搜索侧未凑够结果时可以提前停。这两个机制叠在一起——**一个在写侧去重、一个在读侧惰性**——共同支撑了「只存 id 的轻量索引」这条主线。

问题是这两个机制看着简单，细节里却藏着几处硬约束：`UniqueBy` 为什么必须允许自定义哈希器，而且写入路径非要塞进 `NoopU32HasherBuilder`？`TokensIter::size_hint` 为什么转发给底层 slice 而不是自己算？去重与惰性相遇时，同一段文本的两次遍历会不会重复计算词哈希？这一页就围绕 `UniqueBy` 与 `TokensIter` 这对搭档，把去重判定、惰性吐出和二者的协作讲清楚。

## 一句话职责

`UniqueBy<I, F, T, H>` 用一个 `HashSet<T, H>` 记住已经见过的映射值（词哈希），`next()` 只对首次出现的项放行；`TokensIter<'s>` 按 `TokenSpan` 逐条借出 `Token`，`size_hint` 直接转发底层 slice 迭代器；`push` 用 `UniqueBy::new_with_hasher(input.tokens(), Token::hash, NoopU32HasherBuilder)` 把两者接起来，重复词只索引一次。

## 机制是什么

### 写侧去重：为什么用 HashSet 而不是先排序

`UniqueBy` 是一个通用的迭代器包装器，定义里三个字段：`inner: I`（底层迭代器）、`seen: HashSet<T, H>`（已见集合）、`map: F`（从元素提取比较键的函数）。`next()` 的核心只有几行：

```rust
for next in self.inner.by_ref() {
    if self.seen.insert((self.map)(&next)) {
        return Some(next);
    }
}
None
```

对底层每吐一个元素，先 `map` 出比较键再 `seen.insert`：插入成功说明第一次见到，放行；失败说明重复，继续下一个。它不排序、不缓存整个流，只保留一个不断增长的哈希集合。**这是流式去重**：内存随唯一元素数增长，与总元素数无关（在重复率高的场景省很多），代价是必须从头到尾消费才能知道全部唯一项。Sonic 的写入路径正好需要这种语义——文档的所有词都要过一遍，不存在「提前停」。

### 自定义哈希器：已哈希的词不该再哈希一次

`UniqueBy::new`（默认 `std::hash::RandomState`）与 `UniqueBy::new_with_hasher(inner, map, hasher)`（可指定 `H`）两个构造器并存。`push` 用的是后者，哈希器是 `NoopU32HasherBuilder`。前文已述这个哈希器原样返回 u32 输入、把 `write(&[u8])` 设成 `unreachable!()`。把它接到 `UniqueBy` 的前提是 `map` 函数 `Token::hash` 返回的 `StoreTermHash` 已经是 xxHash32 的结果——**已均匀分布，再哈希纯属浪费**。这条约定写在 `StoreTermHash` 的 doc 注释里：`Remember to use NoopU32HasherBuilder, as StoreTermHash values are already hashed (by xxHash)!`。

<figure class="wiki-viz" data-viz="sonic-dedup-uniqueby-gate" data-kind="flow-chart" data-title="UniqueBy::new_with_hasher 的去重判定：seen.insert 成功才放行，NoopU32HasherBuilder 省掉二次哈希"></figure>

### 读侧惰性：TokensIter 每次只借一个

`PreprocessorOutput::tokens()` 不返回容器，而返回 `TokensIter`：它持有 `spans: std::slice::Iter<'s, TokenSpan>` 与两段文本切片。`next()` 从 `spans.next()` 取一个 span，按它的四个区间切原文与归一化文本，造出一个 `Token` 返回。整个过程**零分配**——token 是值类型，字段都是借用切片与副本；没有 `Vec`、没有 `String` 克隆。调用方拿到一个 token 就处理一个，处理完丢掉，下一次再借下一个。

这个惰性在搜索侧尤其有用。查询时引擎按 `alternates_try` 逐步扩展候选词，一旦凑够 `limit` 个结果就提前返回；如果预处理阶段就把所有 token 全展开成 `Vec<Token>`，这笔分配对「提前停」的路径是纯浪费。`TokensIter` 把展开推迟到真正需要的那一刻，调用方停在哪就只付到哪。再次强调它是零分配的：`next()` 造出的 `Token` 是栈上的值类型，`original` / `normalized` 是指向 `PreprocessorOutput` 两段文本的借用切片，`kind` / `start` / `end` / `index` 是从 span 复制的标量，`hash` 是 `Rc::clone`。一次 `tokens()` 调用本身也只是造三个字段的迭代器，不触碰堆。

对写入路径而言，惰性还带来一个副作用上的好处：`PreprocessorOutput` 的 span 表始终完整保留所有词的位置，去重只影响「哪些词被写」，不影响「原文里有哪些词」。所以高亮与短语位置可以从原文区间独立重建，不必依赖去重后的词序列——这与「只存 id、不存文档」的总体设计一致：位置信息留在内存态，落盘后只留词到 id 的映射。

### size_hint 的转发：让上层能精确预分配

`TokensIter::size_hint()` 直接返回 `self.spans.size_hint()`，并且实现了 `ExactSizeIterator::len()` 返回 `self.spans.len()`。因为底层是 slice 迭代器，长度精确已知——预处理结束后 token 数就定了，惰性只是延后取值，不改变数量。上层若想预分配容器（例如去重集合的 `with_capacity_and_hasher(inner.size_hint().0, hasher)`），拿到的就是准确下界。`UniqueBy::size_hint` 则把下界压成 `min / 2`：注释称之为「sweet spot」——预分配一半、保证唯一项超过一半时最多一次扩容，避免为每条都按最坏情况分配。

### 哈希缓存：两次遍历共享一个 OnceCell

`TokenSpan` 里存的是 `hash: Rc<OnceCell<StoreTermHash>>`，`TokensIter::next` 用 `Rc::clone` 把它塞进新造的 `Token`。`Token::hash()` 在 `Rc` 上 `get_or_init`，第一次调用才算 `StoreTermHash::from(normalized)`，之后各次遍历共享同一个结果。对放行的 token 而言，这个设计让「去重判定算出的哈希、写 KV 键时直接复用」成为现实：`UniqueBy` 的 `map = Token::hash` 与写入循环里的 `token.hash()` 落在同一个 `OnceCell`，同一个 token 的 xxHash32 只算一次；重复词虽然各自也算哈希，但都在去重阶段被吞掉，不进入写入循环。

<figure class="wiki-viz" data-viz="sonic-dedup-token-step" data-kind="step-machine" data-title="TokensIter::next 每次只吐一个 token：span 切片到借用视图的逐步推进"></figure>

### 两层去重各管一段

值得分清的是，这条写入路径上有**两层去重**，作用对象不同。`UniqueBy` 按词哈希去重，让同一个词在一篇文档里只处理一次；它发生在 `push` 的词元循环层。KV 的 `prepend_u32_list` 合并器按 4 字节块去重，让 posting 列表里不出现重复 IID；它发生在 RocksDB 合并层。前者用 `HashSet<StoreTermHash>`、作用于「一篇文档内哪些词要写」；后者用 `HashSet<&[u8]>`、作用于「一个词的 posting 里有哪些 IID」。两层互补而非重复：即使 `UniqueBy` 漏了（比如 `assume_new` 分片写入场景），合并器仍能在存储层兜底。

## 数据结构长什么样

### `UniqueBy<I, F, T, H>`：四个字段的泛型包装

```rust
pub struct UniqueBy<I: Iterator, F, T, H> {
    inner: I,
    seen: std::collections::HashSet<T, H>,
    map: F,
}
```

`T` 是映射键类型（这里是 `StoreTermHash`），约束 `Eq + Hash + Copy`——`Copy` 是因为 `seen.insert((self.map)(&next))` 传值后不再用原键。Iterator impl 用 `I: Iterator<Item = Item>`、`F: Fn(&Item) -> T` 描述元素到键的关系；`H: BuildHasher` 决定集合的哈希策略。四个泛型参数让它对任意「元素→键」映射都可用，但 Sonic 只用一种组合：元素 `Token`、键 `StoreTermHash`、映射 `Token::hash`、哈希器 `NoopU32HasherBuilder`。

### `TokensIter<'s>`：三个字段的借用迭代器

`TokensIter` 只有 `text_original: &'s str`、`text_normalized: &'s str`、`spans: std::slice::Iter<'s, TokenSpan>`。它不拥有文本，只借 `PreprocessorOutput` 的两段字符串与 span 切片。生命周期 `'s` 把迭代器的存活期绑死在输出上——`PreprocessorOutput` 被 drop 后，`TokensIter` 无法继续用，编译期就拦截悬垂引用。

### `Token<'s>`：借用字段加共享哈希

`Token` 的 `original` / `normalized` 是 `&str`，`kind` / `start` / `end` / `index_in_tokenized_text` 是副本，`hash` 是 `Rc<OnceCell<StoreTermHash>>`。`is_special()` / `is_stopword()` / `is_not_stopword()` 是对 `kind` 的轻量判断；`range()` 返回 `start..=end` 的闭区间。`hash()` 与 `into_hash()` 都走同一个 `get_or_init`——前者借 `&self`，后者消费 self 但共享同一个 `Rc`，所以消费前后哈希结果一致。

### `NoopU32HasherBuilder`：只接 u32 的假哈希器

它实现 `BuildHasher::build_hasher` 返回 `NoopU32Hasher { res: 0 }`。后者 `write_u32(i)` 断言 `res == 0` 后赋值、`finish()` 返回 `res as u64`、`write(&[u8])` 直接 `unreachable!()`。对 `UniqueBy` 而言，这保证 `seen` 集合里每个键的哈希值就是词哈希本身：一个已均匀的 u32 直接当 bucket 索引，省掉一次混合计算。误把别的类型塞进来会在 `write` 处 panic，而不是静默变慢——这是「内部约定用硬失败守护」的范例。

### 四个类型如何协作：一张调用链

把这条写入路径上的类型按「谁产出、谁消费」排开，可以更清楚看到惰性视图与去重集合的边界：

| 环节 | 类型 | 产出 | 消费方 |
|---|---|---|---|
| 预处理输出 | `PreprocessorOutput` | 原文 + 归一化文本 + span 表 | `tokens()` 造迭代器 |
| 惰性吐词 | `TokensIter` | 每次一个 `Token` 借用视图 | `UniqueBy` 的 `inner` |
| 去重判定 | `UniqueBy` | 放行首次出现的 `Token` | `push` 的写入循环 |
| 已见集合 | `seen()` → `HashSet<StoreTermHash>` | 唯一词哈希 | `set_iid_to_terms` 写反向列表 |

关键点在于 `seen()` 把「去重过程中的副产物」直接变成了「反向词条列表的数据源」。写侧需要「每个词一次」，去重集合恰好就是这个集合——不需要为反向列表再建一个 `HashSet`，也不需要把去重后的 token 收集成 `Vec` 再二次遍历。这是惰性流设计带来的额外收益：中间状态可被多个下游复用，而不必先 materialize 成容器。

### 哈希缓存是唯一的可变共享点

整条链上唯一的共享可变状态是 `TokenSpan.hash: Rc<OnceCell<StoreTermHash>>`。`UniqueBy` 的 `map = Token::hash` 与写入循环的 `token.hash()` 落在同一个 cell：前者在去重判定时触发计算，后者在写 KV 键时直接读缓存。`Rc` 而非 `Arc` 的选择说明这套结构只在单线程内共享——`TokensIter` 的多次遍历、去重器与写入循环都在同一条命令线程上。若改成多线程消费同一个 `PreprocessorOutput`，`Rc` 会在编译期被拒绝，逼调用方显式处理线程安全。

### 与合并器字段的对应

`prepend_u32_list` 也有一个 `seen: HashSet<&[u8]>`，但它和 `UniqueBy::seen` 的键类型不同：前者存 posting 里 4 字节 IID 块的引用，后者存 `StoreTermHash`。这个差异决定了两者的生命周期：`UniqueBy::seen` 活到一次 `push` 结束，随迭代器 drop；合并器的 `seen` 只在一次 RocksDB 合并回调里存在，合并结束即释放。两处都用 `HashSet::with_capacity` 预分配，注释都给出了实测依据——`UniqueBy` 用 `min/2` 的经验值，合并器用 `operands_total_len / WORD_LEN` 的精确上界。

<figure class="wiki-viz" data-viz="sonic-dedup-two-levels" data-kind="struct-layout" data-title="两层去重的结构对照：UniqueBy 的 HashSet<StoreTermHash> 与合并器的 HashSet<&[u8]>"></figure>

## 怎么实现的

### 第一步：`push` 把两套机制接起来

`push` 在拿到 `PreprocessorOutput` 后，先解析 OID→IID，再构造 `let mut tokens = UniqueBy::new_with_hasher(input.tokens(), Token::hash, NoopU32HasherBuilder)`。`input.tokens()` 给惰性迭代器，`Token::hash` 是提取键的函数，`NoopU32HasherBuilder` 是哈希器。这一行把「惰性吐词」与「按哈希去重」拼成一条流：下游 `for token in &mut tokens` 拿到的已经是去重后的词元。

### 第二步：放行 token 的哈希去重与写入共用一次计算

循环里 `let term_hash = token.hash()` 读的是 `Token` 里的 `Rc<OnceCell>`。它和 `UniqueBy` 的 `map`（也是 `Token::hash`）调用的是同一个 cell：去重判定第一次触发 `get_or_init` 算出 xxHash，后面写入循环再 `token.hash()` 直接命中缓存。注意顺序：`UniqueBy::next` 先调用 `map(&token)` 做 insert 判定，只有放行后循环体才用 `token.hash()`——所以哈希一定是在去重阶段算的，不是在写入阶段。

### 第三步：去重后的词写进 FST 与 KV

对每个唯一 token，`fst_store.push_word(&term, ...)` 把词加入词表（返回 false 表示超限，仅记 warn），`kv_action.add_term_to_iids(&mut batch, term_hash, once(iid))` 把这个 IID 前插进 posting。循环结束后，`tokens.seen()` 给出整个去重集合——调用方 `set_iid_to_terms` / `add_iid_to_terms` 把这份集合写成 IID 的反向词条列表。**`seen()` 暴露内部集合是这套设计的关键**：反向词表要「每个词一次」，正好复用去重留下的集合，不必再建一个 `HashSet`。

### 第四步：`prepend_u32_list` 的存储层兜底

即使某条路径让重复 IID 进入 posting，`prepend_u32_list` 合并器也会在 RocksDB 合并时按 4 字节块去重：它用 `HashSet<&[u8]>` 记录 operand 中出现过的块，只把首次出现的写进结果，再用 `seen.contains(existing)` 跳过 existing 里已有的块。注释记录了实测 `operands` 曾长到 13761，所以去重必须 O(n) 平均复杂度——这正是用哈希集合而不是线性扫描的理由。两层去重在这里形成闭环：写侧省下绝大部分重复，存储侧保证最终 posting 不含重复 IID。

### 第五步：惰性迭代与提前停

`TokensIter::next` 每次只从 slice 取一个 span，不预先展开全部 token。这让调用方可以按需求增长：`for token in &mut tokens` 是标准消费方式，但搜索路径完全可以在未凑够结果时提前 `break`——未消费的 span 留在迭代器里，随 `PreprocessorOutput` 一起 drop，不产生任何额外分配。配合 `ExactSizeIterator`，调用方在消费前就能知道总数，用于预分配或决定是否值得走某条分支。

### 第六步：`size_hint` 的两级收缩

`TokensIter::size_hint` 精确转发底层 slice；`UniqueBy::size_hint` 把下界改成 `min / 2`，上界保留。这个收缩是保守估计：唯一项数不会超过总数，但也不会低于「假设一半重复」的估计——注释说这是「sweet spot」，预分配一半让常见重复率下最多一次扩容。去重集合的构造 `HashSet::with_capacity_and_hasher(inner.size_hint().0, hasher)` 用的正是这个下界：既不浪费一半容量，也不至于频繁 rehash。

## 一次操作里数据怎么变

拿一段文本 `search index search index search` 走一遍 `UniqueBy` 与 `TokensIter`。

| 步 | `TokensIter` 吐出 | `map=Token::hash` | `seen.insert` | `UniqueBy` 放行 |
|---|---|---|---|---|
| 1 | `search`（span 0，新 cell） | `H(search)` 算出并缓存 | true（首次） | `search` |
| 2 | `index`（span 1，新 cell） | `H(index)` 算出并缓存 | true（首次） | `index` |
| 3 | `search`（span 2，新 cell） | `H(search)` 再算一次，值相同 | false（重复） | 无 |
| 4 | `index`（span 3，新 cell） | `H(index)` 再算一次，值相同 | false（重复） | 无 |
| 5 | `search`（span 4，新 cell） | `H(search)` 再算一次，值相同 | false（重复） | 无 |

结果：`seen = {H(search), H(index)}`，放行序列 `search, index`。`StoreTermHash` 派生了 `Eq`/`Hash`，所以第 3、5 步算出的哈希值与第 1 步相等，`seen.insert` 靠**值相等**判重。这五个 token 的原文位置仍完整保存在 `PreprocessorOutput` 的 span 表里——去重丢掉的只是「重复词的写操作」，不是「词在原文里的位置」。所以 `set_iid_to_terms` 写出的反向词条列表只有两个词，但高亮时仍能按 span 找到原文里所有出现位置。

把这五步展开到状态机层面，可以看清惰性迭代与去重判定是怎么咬合的。第 1 步 `UniqueBy::next` 进入循环，先调 `self.inner.by_ref().next()`——这里的 `inner` 是 `TokensIter`，它的 `spans` 切片游标从下标 0 指向第一条 span。`TokensIter::next` 借出第 0 条 span，切两段文本造出第一个 `Token`，它的 `hash` 字段是一个全新的 `Rc<OnceCell>`，此时 cell 还是空的。回到 `UniqueBy`，`map` 函数 `Token::hash` 第一次被调用，`get_or_init` 执行 `StoreTermHash::from("search")`，把 u32 结果写进 cell 并返回；`seen.insert` 把这个键放进集合，返回 true，于是 `UniqueBy::next` 立刻 `return Some(next)`——注意此时 `TokensIter.spans` 游标已经推进到 1，但调用方还没拿第二个 token，惰性就体现在这里：推进发生在 `inner.next()`，放行发生在去重判定之后。

第 2 步重复同样流程：游标 1 → 2，`index` 的 cell 为空、算哈希、插入成功、放行。第 3 步是关键——游标 2 → 3 又切出 `search`，但这个 token 不是第 1 步那个对象：它是 `TokensIter::next` 用第 2 条 span 新造的，有自己的 `Rc<OnceCell>`。`Token::hash` 的 `get_or_init` 命中的是**那条 span 自己的** cell，不是第 1 步的。也就是说，同词的三次出现对应三个不同的 span、三个不同的 cell，xxHash32 其实算了三次。缓存是「同一 span 被多次遍历时共享」，不是「同词的不同出现位置共享」——`seen` 判重靠哈希值相等，不靠 cell 共享。这个区分很重要：它意味着去重节省的是写放大与 posting 空间，而不是哈希计算；哈希缓存的收益只在「同一 span 被 `tokens()` 反复遍历」时才兑现。

<figure class="wiki-viz" data-viz="sonic-dedup-before-after" data-kind="state-diff" data-title="去重前后一段重复文本的 token 序列：同词位置被折叠，IID 不重复挂载"></figure>

### 边界：空输入、全重复与提前停

三种边界值得单独推演。空输入时 `PreprocessorOutput.spans` 是空 vec，`TokensIter::size_hint` 返回 `(0, Some(0))`，`UniqueBy::new_with_hasher` 用 `with_capacity_and_hasher(0, ...)` 建空集合；`next()` 第一次就走完 `for` 循环返回 `None`，`push` 的写入循环一次都不进，但 OID→IID 的双向映射仍会写——**一个没有任何词的文档也会分配 IID 并落盘两条映射**。全重复输入（如 `search search search`）下，`seen` 只留一个键，放行一个 token，反向词条列表长度为 1，posting 只挂一次 IID；`prepend_u32_list` 此时没有用武之地，因为唯一真正进入批的只有一条 merge。提前停则发生在读取侧：`TokensIter` 实现了 `ExactSizeIterator`，调用方若只取前两个 token 就 `break`，剩下的 span 未消费，随输出 drop，没有产生任何 token 对象之外的分配——这与把全部词展开成 `Vec<Token>` 再取前两个形成鲜明对比。

## 关键取舍

**流式 HashSet 去重 vs 排序去重。** `UniqueBy` 边走边记，内存随唯一数增长、不缓存整个流，适合「全量消费、重复率高」的写入路径；代价是不能提前结束——想知道全部唯一项必须走完。排序去重能一次性得到有序唯一列表，但要先展开整个流，与惰性迭代的初衷冲突。

**惰性借出 vs 拥有式 token。** `TokensIter` 借出视图、零分配、可提前停；代价是 token 生命周期绑死在输出上，调用方不能把它存到别处长期持有。对「一次命令内用完就丢」的 Sonic 执行模型，这个代价几乎为零。

**空哈希器 vs 标准哈希。** `NoopU32HasherBuilder` 省掉一次混合，把误用变成 panic；前提是输入已经均匀。标准 `RandomState` 更安全但多一次 hash，对高频写入是实打实的开销。Sonic 选择把约定写进 doc 注释、用 panic 守护，而不是每次都付保险费。

**两层去重 vs 只在一层做。** 写侧 `UniqueBy` 省下大部分重复写，存储侧 `prepend_u32_list` 兜底保证 posting 无重复 IID。代价是两处都要维护去重逻辑、且作用的键类型不同（词哈希 vs 4 字节块）；好处是任一层被绕过，另一层仍能守住正确性。

## 边界与常见误解

- **以为 `UniqueBy` 去重的是整个 token。** 它去重的是 `map` 提取的键（这里是词哈希 `StoreTermHash`），放行的仍是原始 `Token`；同词只放行第一次出现的那个 token，其 span 位置也只保留这一份。
- **以为 `seen()` 是去重后的 token 列表。** 它是 `HashSet<StoreTermHash>`，只存键，不存 token 或位置；`push` 用它写反向词条列表，不是用来高亮。
- **以为 `TokensIter` 会克隆文本。** 它只借 `PreprocessorOutput` 的两段字符串与 span 切片，`next()` 造出的 token 字段都是借用或副本，零分配。
- **以为 `size_hint` 下界就是唯一元素数。** `TokensIter` 的下界是精确总数；`UniqueBy` 把它压成 `min / 2` 做保守预分配，不是真实唯一数估计。
- **以为两层去重重复多余。** 写侧按词哈希去重、存储侧按 posting 里的 IID 块去重，作用在不同层；`UniqueBy` 的 `seen` 不保证 posting 无重复 IID，`prepend_u32_list` 才是存储层的最终保证。
- **以为 `Rc<OnceCell>` 让哈希在多线程间共享。** `Rc` 不是线程安全的，共享只发生在同一线程的多次遍历之间；`TokensIter` 多次调用 `tokens()` 时复用同一个缓存。
- **以为「同词只算一次哈希」。** 缓存 `Rc<OnceCell>` 挂在 span 上，同词的每次出现是不同 span、不同 cell，各自算一次 xxHash32；重复判定靠的是 `StoreTermHash` 的值相等，不是 cell 共享。缓存只在「同一 span 被多次 `tokens()` 遍历」时兑现。
- **以为 `UniqueBy` 会让原文位置也去重。** 它只让「写操作」发生一次；原文每个词的位置仍完整保存在 `PreprocessorOutput` 的 span 表里，高亮时按原文区间仍能找到所有出现。
- **以为去重后收集成 `Vec` 再写更省事。** `push` 直接用 `tokens.seen()` 这个 `HashSet<StoreTermHash>` 当反向词条列表的数据源，省掉一次收集；惰性流让中间状态被多个下游复用，无需 materialize。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/lexer/token.rs` | `UniqueBy` / `new_with_hasher` / `seen` | 按映射键流式去重，暴露已见集合 |
| `core/src/lexer/token.rs` | `TokensIter` / `size_hint` / `ExactSizeIterator` | 惰性借出 token，长度精确转发 |
| `core/src/lexer/token.rs` | `Token` / `hash` / `Rc<OnceCell>` | 词哈希惰性计算与跨遍历共享 |
| `core/src/util/hash.rs` | `NoopU32HasherBuilder` / `write_u32` | 已哈希 u32 的零成本哈希器 |
| `core/src/executor/push.rs` | `push` / `UniqueBy` / `seen` | 去重循环与反向词条写入 |
| `core/src/store/kv/util.rs` | `prepend_u32_list` | 存储层 posting 去重兜底 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：本页符号出处，主文件为 `core/src/lexer/token.rs` 与 `core/src/executor/push.rs`。
- [Rust Iterator::size_hint 文档](https://doc.rust-lang.org/std/iter/trait.Iterator.html#method.size_hint)：惰性迭代器的长度提示与预分配语义。
- [Rust HashSet 自定义 Hasher 文档](https://doc.rust-lang.org/std/collections/struct.HashSet.html)：`BuildHasher` 如何决定集合的哈希策略。

## 与主核 / AI 的关系

主核 `engine/db/` 的倒排写入在段构建阶段就按词聚合、一次性生成 posting，去重发生在批量构建里；Sonic 把去重前移到查询写入路径，用 `UniqueBy` 边走边合并。对 agent 工程有三条启示：其一，**惰性视图 + 精确 size_hint 让「提前停」真正省成本**，不必为未消费的部分付分配；其二，**「已哈希值直接当 bucket」必须用硬失败守护误用**，否则二次哈希的浪费很难被发现；其三，**写侧去重与存储侧兜底要分层**，把正确性全部押在某一层，等于假设那条路径永不被绕过。
