---
project: sonic
feature: executor-suggest-word
title: "自动补全的那个执行器方法：先拿 FST 读锁再取图、只认「恰好一个词」的输入（多一个少一个都算错）、前缀用归一化词而长度用原始词、容错由词长区间定、结果只吐键、拿不到图就报错"
page_type: feature
schema_version: 2
refs:
  - path: core/src/executor/suggest.rs
    symbols: [Executor, suggest, StoreItemPart, PreprocessorOutput, QuerySearchLimit, ExactSizeIterator, DoubleEndedIterator, fst_pool, lock_read_access, acquire, tokens, as_original, len, into_normalized, typo_factor, typo_factor_word_lengths, suggest_words, app_conf]
---

# 自动补全的那个执行器方法：先拿 FST 读锁再取图、只认「恰好一个词」的输入（多一个少一个都算错）、前缀用归一化词而长度用原始词、容错由词长区间定、结果只吐键、拿不到图就给空但不是无词也为错

## 先讲个场景

用户在搜索框里敲了半个词——**想看到「可能的完整词」。** **这就是自动补全（suggest）**。

**而敲进去的那段东西要先经过「预处理」（分词、归一化）**——**因为索引里的词是归一化过的。**


第二层麻烦是**「敲进去的东西要先分词，而索引里的词是归一化过的」**。

**而建议出来的是一列词、带容错。**

**一句结束：一个词、一个前缀、一个容错。**

**下面分几段看。**

**一句结束：补全看前缀，容错看词长。**


用户在搜索框里敲了半个词，想看到可能的完整词，这就是自动补全。


下面先看这个方法收什么、给什么，再看它内部的几步。


输入要经过分词与归一化，索引里的词也是归一化过的。


所以这段代码在两个东西上较真：输入有几个词、词长落在哪一档。


下面看这个方法的样子，以及它一次调用里发生的事。

**下面分两段来看。**
## 一句话职责

`Executor::suggest(&self, collection, bucket, input: PreprocessorOutput, limit) -> Result<Option<impl ExactSizeIterator<Item = String> + DoubleEndedIterator>, ()>`：拿 FST 读锁 → 从 `fst_pool` 取那个图 → **若输入恰好一个词**：量它原来的长度、取它归一化后的形式、按长度算容错因子、调 `fst_store.suggest_words(...)` → **有的就给迭代器、没有的就给 `None`** → **否则 `Err(())`**。

## 机制是什么

### 先锁、再取图

```
let _fst_read_guard = self.fst_pool.lock_read_access();
if let Ok(fst_store) = self.fst_pool.acquire(collection, bucket) {
```

**拿一张「读锁」**——**注释说：锁的引用放在上下文里、防止在用它的时候那个图被删。** **然后从 `fst_pool` 按集合与桶取图。**

**于是「锁」与「取」是两步**：**先拿锁、再取图。** **那条注释就是解释为什么要这么久地持有锁。**

### 只认「恰好一个词」

```
let mut tokens = input.tokens();
if let (Some(token), None) = (tokens.next(), tokens.next()) {
```

**`tokens.next()` 第一次拿到第一个词**、**再 `next()` 一次应当拿不到（`None`）。** **于是：** **有且只有一个词**时进入；**一个也没有（`(None, _)`）或有两个以上（第二次不是 `None`）都掉出 if、走 `Err(())`。**

**这个写法值得记**：**`(Some(token), None)` 这个模式**既检查「至少有第一个」、又检查「没有第二个」。

### 一个词的两种「样子」

```
let len = token.as_original().len();
let term = token.into_normalized();
```

**长度用「原始的」（`as_original().len()`）、拿去比的前缀用「归一化后的」（`into_normalized()`）。**

**于是两种来源**：**`len` 用来查容错表**；**`term` 用来喂给 `suggest_words`。** **为什么分开——归一化可能改变长度（比如小写化、变音符号之类）；这段代码用原始长度定容错。**

### 容错因子：看长度落在哪一档

```
let max_typo_factor = typo_factor(len, &self.app_conf.search.typo_factor_word_lengths);
```

**`typo_factor(len, 配置)`**——**由「词长」与一份「词长区间配置」定出「容错因子」。** **于是短词错得少、长词错得多——**那是一张表决定的。

**`&self.app_conf.search.typo_factor_word_lengths`**——**配置来自应用的搜索配置。**

### 调那个 `suggest_words`

```
return match fst_store.suggest_words(term, len, limit as usize, max_typo_factor) {
    Some(words) => Ok(Some(words.map(|(k, _)| k))),
    None => Ok(None),
};
```

**四个实参**：**`term`（归一化的词）、`len`（原始长度）、`limit as usize`（数量上限）、`max_typo_factor`（容错因子）。**

**`Some(words)` → `words.map(|(k, _)| k)`**——**那个迭代器吐出的是「键值对」，这里只取键。** **于是返回的东西是「一列词」、不带别的。**

**`None` → `Ok(None)`**——**是「没有建议」、不是错误。** **于是「没有」与「出错」分开。**

### 返回类型的两个限制

**`impl ExactSizeIterator<Item = String> + DoubleEndedIterator`**——**于是这个迭代器能：** 知道剩余数量、也能从两头取。 **于是调用方在把它包进 HTTP 响应时能预知长度、也能反转。**

<figure class="wiki-viz" data-viz="sonic-f27-suggest-single-word" data-kind="flow-chart" data-title="建议词：一个词、按长度定容错、按前缀补全"></figure>

<figure class="wiki-viz" data-viz="sonic-f27-suggest-three-outcomes" data-kind="matrix-grid" data-title="同一句话的两种结果：没有建议，与出错了"></figure>

### 「拿不到图」与「无词」是两种结果

**`if let Ok(fst_store) = ...`**——**取不到图时跳过整个 if、落到 `Err(())`。** **而「取到了图、但里面没有建议」是 `Ok(None)`。** **于是「索引坏了」与「只是没找到」不混。**

**同样，「没有词（空）或两个以上」也落到 `Err(())`。** **于是 `suggest` 的输入必须是「恰好一个词」。**


把这两层放在一起看，这一页的主题是**「按一个词前缀补全、容错随词长」**。

**那个 `typo_factor` 的名字说「容错因子」**——**本页只按它的入与反推用途。**

**那个 `Collection` 与 `Bucket` 是 `StoreItemPart`**——**于是两个定位部分。**

**那个 `fst_pool` 是「图池」**——**于是「按集合与桶取」。**

**那个 `acquire` 的签名本页不展开**——**只按它返回 `Ok(fst_store)`。**

**那个 `PreprocessorOutput` 是预处理的结果**——**于是 `tokens()` 是它的方法。**

**那个 `Collection` 是「集合」**——**于是 `collection` 是一个集合名。**

**那个 `acquire` 是 `fst_pool` 的方法**——**于是它按定位取图。**
## 数据结构长什么样

### 四个实参的分工

**`input: PreprocessorOutput`**——**预处理后的东西**——**它的 `tokens()` 给一个词序列。** **`collection`/`bucket` 两个 `StoreItemPart`**——**定位那个图。** **`limit: QuerySearchLimit`**——**要几个。** **而「容错因子」不是实参、是算出来的。**

### 那个 `token` 有「原始」与「归一化」两种取法

**`as_original()` → 原始的、`into_normalized()` → 归一化的。** **于是同一个词有两种表示。** **那段代码各取一边。**

### 一个返回迭代器的类型

**`impl ExactSizeIterator + DoubleEndedIterator`**——**于是返回的是一段「词表」而不是一个集合。** **而 `Option` 包在外面：** 有 / 没有。

### 那个错误是 `()` 无信息

**`Err(())`**——**什么也不带。** **于是「为什么不行」外面不知道。**


### 返回的是一个迭代器而不是 Vec

**它用 `impl ExactSizeIterator` 返回**——**于是「外面拿到的是一段可以边读边取的词表」。** **没在内部先收集成数组。**

### `Limit` 与 `Offset` 的区别

**`suggest` 只收 `limit`、不收 `offset`**——**而 `list` 收两个。** **于是「补全」是从头起的。**

### 那个 `input` 的 `tokens()`

**`PreprocessorOutput`（预处理输出）有 `tokens()`**——**返回一串词。** **而这里连取两次、判「一个」。**

**四个实参、一个算出来的因子。**

**一个返回：`Option` 包着迭代器。**

**一个词给两种表示。**

**一个输入给一列词。**

**两个定位参数、一个输入、一个上限。**

**一个定义在运行时算的容错。**

**一个 `Executor` 的方法。**

**`self` 只读。**

**一个只读方法。**

**返回一个迭代器。**

**一个只读的 `Executor` 方法。**

**返回的是迭代器。**

**一个 `Result` 包着一个 `Option`、里面一个迭代器。**

**三层：错误、有没有、一串词。**


这个方法的家伙什很少：一个预处理输出、两个定位字段、一个数量上限。


它返回的东西是「一段词表」：能知道剩几个、也能从两头取。


一个词在里面有两种表示，一个进容错表、一个进比对。


整段返回是三层包着的：错误、有没有、以及那串词。


这段代码里没有定义新的结构体，全是已有的类型拼起来。


那几个类型都来自别处：预处理输出、定位字段、查询上限，这里只借用。


那一对「(原始词、归一化词)」来自同一个 token，不是两个输入。


整个方法的返回也是三层：先看成功没成功、再看有没有建议、再取那串词。


这些类型各有各的来处，方法自己没有定义任何新东西。


那串词在返回之后还能随时读，不用先全部收集出来。

**一段词表、包在 `Option` 里、包在 `Result` 里。**
## 怎么实现的

### 为什么先拿读锁再取图

**注释说「把锁的引用放进上下文，防止在用的时候图被删」。** **于是锁的生命期覆盖整个使用过程。** **而「读」锁意味着可以并发读。**

### 为什么只认恰好一个词

**自动补全是「我敲了半个词」——** **多了就没法只对一个前缀补全。** **于是 `(Some(token), None)` 这个模式就拒绝掉了「零个」与「两个以上」。**

### 为什么长度用原始、前缀用归一化

**两个不同的用途**：**长度是给容错表当键的（原始长度更有意义）**；**前缀是拿去和索引里的归一化词比对的。** **两者不能混。**

### 为什么 `Some(words)` 之后还 `.map`

**`suggest_words` 返回的迭代器元素是「(键, 别的)」的元组**——**于是本方法只要键（词本身）。** **于是外面看到的是 `String`。**

### 本页不展开的

**`typo_factor` 的具体实现**（按长度区间怎么算）、**`suggest_words` 内部怎么补全**（前缀 + 容错）、**`PreprocessorOutput::tokens()` 返回什么类型**——**本页都没读。**


**整个文件三十多行**——**是一个小方法。**

**那个 `suggest` 返回一个 `impl Trait`**——**于是返回的具体类型不暴露。**

**那个 `if let Ok` 里的整个块是 `return` 出去**——**于是成功即返回。**

**那个 `app_conf` 是执行器的字段**——**于是「配置读自它」。**

**那个 `tracing::debug!` 打一条「running suggest on word」**——**于是能看是哪个词。**

**那个 `limit as usize` 是一次显式转换**——**于是知道上限是那个类型。**

**那个 `suggest_words` 的返回值是 `Option<…>`**——**于是 `None` 能用 `match` 抓到。**

**那个 `if let` 后面的 `return` 让「成功」在块内就返回**——**于是块后那条只给错误。**
## 一次操作里数据怎么变

**正常**：输入「hel」→ 预处理 → 一个词：原始长度 3、归一化「hel」→ `typo_factor(3, 配置)` → 比如 0 → `suggest_words("hel", 3, limit, 0)` → 一个迭代器 → `.map` 取键 → `Ok(Some(…))`。

**没有建议**：`suggest_words` 给 `None` → `Ok(None)`。**不是错误。**

**输入为空或两个词**：`(None, …)` 或 `(Some, Some)` → 掉出 if → `Err(())`。

**拿不到图**：`acquire` 给 `Err` → 掉出 if → `Err(())`。

**取到图、但 `suggest_words` 给的迭代器是空的**：**`Some(words)` 里没有元素** → `Ok(Some(空迭代器))`。


**再看「输入是两个词」**：`tokens.next()` 给第一个、`tokens.next()` 也给它 → 不匹配 `(Some(token), None)` → 掉出 if → `Err(())`。**

**一个细节是 `limit as usize`**：**那个上限字段是 「`QuerySearchLimit`」 一个数值类型**——**这里转成 `usize`。**

**再看「一个建议也没有、但迭代器存在」**：`Some(空迭代器)` → `Ok(Some(空))`。**

**一个细节是那个 `suggest_words` 的返回**：**`Option` 包着迭代器**——**于是「没东西」有两种：`None` 与空的 `Some`。**

**再看「那个返回里的键」是 `String`**——**于是外面直接拿到词。** **不是引用、也不是 `&str`。**

**一个细节是那个 `map` 只丢第二项**——**于是「第二项是什么」本页不改它。**

**再看「那个 `fst_store` 是借出来的视图」**：**它在块里、块结束就没**。**

**一个细节是那个 `limit` 的类型**——**本页只按它转成 `usize` 的用法说。**

**再看「那个 `as_original().len()` 是字节还是字符」**：**本页不推断**——**只按「它取原始词的长度」。**

**再看「`max_typo_factor` 是什么类型」**——**本页不推断**——**只按它传给 `suggest_words`。**

**一个细节是那个 `debug!` 打的是归一化的 `term`**——**于是日志里是归一化的。**

**再看「输入是空的那个 `tokens()`」**：**第一 `next()` 就是 `None`** → `(None, None)` 不匹配 → `Err(())`。

**一个细节是 `(Some(token), None)` 那个模式**——**它先要第一个、再看第二个。**

**再看「那个 `as_original`」是一个借用**——**于是长度读完就完。**

**一个细节是 `into_normalized` 返回一个词**——**于是 `term` 是「那个归一化后的词」。**

**再看「那个返回的迭代器被包在 `Option` 里」**——**于是外面先看有没有、再取。**


再看一个正常词的调用顺序：取锁、取图、取两个 next、量长度、算因子、调补全。


每一次调用都要重新拿锁、取图，没有缓存。


下面再逐条看几种输入各自走到哪里。

**一个细节是那个 `limit` 是「上限」**——**于是返回的词最多这么多。**
## 关键取舍

- **先拿 FST 读锁再取图。** 防图被删；代价是锁的生命期覆盖整个过程。
- **只认恰好一个词。** 语义清晰；代价是「多个词」变成错误、不处理。
- **一个词两种表示。** 长度与容错、前缀与比对各取所需；代价是要分清。
- **容错因子来自配置里的词长区间。** 可调；代价是「多一份配置。
- **`suggest_words` 收四个实参。** 显式；代价是调用点长。
- **结果只取键。** 返回 `String`；代价是「别的信息被丢」。
- **`Option` 区分有/没有。** 没有不是错；代价是「多一层」。
- **错误是 `()`。** 简单；代价是「为什么」不知道。
- **返回迭代器而不是集合。** 惰性；代价是「两个 trait 约束」。


九条取舍的共同背景是**一个自动补全执行器**。

**那个 `Err(())` 连「哪个条件不满足」都不说**——**于是外面不知道是没图还是词数不对。**

**那个 `suggest` 不写 `async`**——**于是它是同步的。**

**它没有 caching**——**于是每次调用都去取图、取词。**

**那个 `Err(())` 也没有日志**——**于是调用方可能不知道错在哪。**
## 边界与常见误解

- **输入必须恰好一个词。** 零个或两个以上给 `Err(())`。
- **长度用原始、前缀用归一化。** 两者不同。
- **拿不到图与没有建议不同。** 前者 `Err`、后者 `Ok(None)`。
- **返回迭代器只给键。** 不带别的。
- **错误是 `()`。** 不带信息。
- **返回迭代器还满足两个 trait。** 能知道剩余数、也能两头取。

- **两个词的输入给 `Err(())`。** 不匹配那个模式。
- **上限被转成 `usize`。** 它是那个查询上限类型。
- **`None` 与空的 `Some` 是两种。** 都算「没建议」。
- **建议本身无语义顺序保证。** 只是迭代器。
- **返回的迭代器给的是 `String`。** 不是引用。
- **`map` 只丢第二项。** 第一项是词。
- **`fst_store` 只在块里。** 借来的。
- **那个 `limit` 被转 `usize`。** 用它当上限。
- **长度是「原始词的长度」。** 本页不推断字节或字符。
- **那个 `into_normalized` 消费那个 token。** 之后不能再用它。
- **日志打的是归一化后的词。** `term`。
- **容错因子的类型本页不推断。** 只看传参。
- **空输入给 `Err(())`。** 第一个 `next` 就是 `None`。
- **那个模式先取第一个。** 再看第二个。
- **`as_original` 是借用。** 只量长度。
- **`into_normalized` 给一个词。** 就是 `term`。
- **先看 `Option` 再取迭代器。** 两层。

- **方法和错误都不带信息。** `Err(())` 什么也不说。

- **`limit` 是上限。** 最多这么多词。
## 源码落点

- [`suggest` 的签名与返回类型](/D:/opensource-repos/search/sonic/core/src/executor/suggest.rs#L14-L20)：`pub fn suggest(&self, collection: StoreItemPart, bucket: StoreItemPart, input: PreprocessorOutput, limit: QuerySearchLimit) -> Result<Option<impl ExactSizeIterator<Item = String> + DoubleEndedIterator>, ()>`。
- [先拿 FST 读锁再取图](/D:/opensource-repos/search/sonic/core/src/executor/suggest.rs#L21-L24)：`let _fst_read_guard = self.fst_pool.lock_read_access();`、`if let Ok(fst_store) = self.fst_pool.acquire(collection, bucket)`、注释「prevents the graph from being erased while using it」。
- [只认恰好一个词的 `(Some(token), None)` 模式](/D:/opensource-repos/search/sonic/core/src/executor/suggest.rs#L25-L27)：`let mut tokens = input.tokens();`、`if let (Some(token), None) = (tokens.next(), tokens.next())`。
- [长度用原始、前缀用归一化](/D:/opensource-repos/search/sonic/core/src/executor/suggest.rs#L28-L30)：`let len = token.as_original().len(); let term = token.into_normalized();`。
- [按词长区间算容错因子](/D:/opensource-repos/search/sonic/core/src/executor/suggest.rs#L31-L32)：`let max_typo_factor = typo_factor(len, &self.app_conf.search.typo_factor_word_lengths);`。
- [调 `suggest_words`、只取键、`None` 给 `Ok(None)`](/D:/opensource-repos/search/sonic/core/src/executor/suggest.rs#L36-L39)：`fst_store.suggest_words(term, len, limit as usize, max_typo_factor)`、`Some(words) => Ok(Some(words.map(|(k, _)| k)))`、`None => Ok(None)`。
- [掉出 if 的那条给 `Err(())`](/D:/opensource-repos/search/sonic/core/src/executor/suggest.rs#L42-L44)：末尾 `Err(())`。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/executor/suggest.rs`，本页所有符号的出处。
- [`ExactSizeIterator` 文档](https://doc.rust-lang.org/std/iter/trait.ExactSizeIterator.html)：本页只用它确认「能知道剩余数量」这条约束。

## 与主核 / AI 的关系

这一页是一个自动补全的执行器方法：锁 → 取图 → 只认一个词 → 两种表示各用一边 → 按词长区间算容错 → 调补全、只取键。需要记住的三条边界是——「恰好一个词」是硬要求（零个或两个以上都给 `Err(())`）、长度用原始而前缀用归一化、以及「没有建议」是 `Ok(None)` 而「拿不到图」是 `Err(())`。把第二条当成一回事，会在变形敏感的输入上算错容错档。
