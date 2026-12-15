---
project: tantivy
feature: more-like-this-terms
title: MoreLikeThis 的相关文档推荐：从样本文档抽词、按 tf·idf 排序、拼成布尔查询
page_type: feature
schema_version: 2
refs:
  - path: src/query/more_like_this/more_like_this.rs
    symbols: [MoreLikeThis, ScoreTerm, query_with_document, query_with_document_fields, create_query, retrieve_terms_from_doc_address, retrieve_terms_from_doc_fields, add_term_frequencies, is_noise_word, create_score_term]
  - path: src/query/more_like_this/query.rs
    symbols: [MoreLikeThisQuery, MoreLikeThisQueryBuilder, TargetDocument, weight, with_document, with_document_fields]
  - path: src/query/boolean_query/boolean_query.rs
    symbols: [BooleanQuery, new, From]
  - path: src/query/boost_query.rs
    symbols: [BoostQuery, new]
  - path: src/query/term_query/term_query.rs
    symbols: [TermQuery, new]
---

# MoreLikeThis 的相关文档推荐：从样本文档抽词、按 tf·idf 排序、拼成布尔查询

## 先讲个场景

内容站点的文章详情页常有一栏「相关文章」。编辑不想为每篇文章手工挑关键词，用户也不想先想出查询词——最自然的输入就是「这篇文章本身」。tantivy 提供的 `MoreLikeThisQuery` 就是把一篇样本文档变成一条查询：读它的字段值、用字段配置的 tokenizer 切成 term、统计每个 term 在样本文档里的出现次数、再结合全索引的文档频率打分，挑出得分最高的若干 term，最后拼成一条普通的布尔 Should 查询。因此推荐结果里的每篇文档，都是因为「含有样本文档的特征词」而被命中。

这里有个重要的心理预期要纠正： tantivy 的 MoreLikeThis **不是向量相似度、也不是主题模型**，它只是「词层面的特征选择 + 标准倒排查询」。源码注释说实现灵感来自 Apache Lucene、并「closely follows the same implementation」，但最终产物是 `BooleanQuery`——每个候选 term 一个 `TermQuery`（`IndexRecordOption::Basic`，不读词频），外面套一个按得分归一化的 `BoostQuery`，全部以 `Occur::Should` 组进布尔查询。换句话说，执行阶段没有任何专用的「相似 scorer」：`BooleanQuery` 的权重构造、块交集、Top-K 收集器照常工作。理解这一点，后面所有设计取舍都顺理成章。

这篇页讲的是：样本文档的字段值如何从 stored fields 读回、如何被分词与过滤成 term 频率表、候选 term 如何按 `term_frequency × idf` 打分并用一个小顶堆只保留最高分、以及配置错误或空字段时查询如何退化成空结果。

<figure class="wiki-viz" data-viz="tantivy-more-like-this-terms-extract" data-kind="step-machine" data-title="从样本文档抽高频 term 的过程"></figure>

## 一句话职责

`MoreLikeThisQuery::weight` 要求 `EnableScoring` 携带 Searcher，用样本文档（DocAddress 或一组字段值）经 `MoreLikeThis::retrieve_terms_from_doc_fields` 抽出 term 频率表，再由 `create_score_term` 用 `tf × idf` 排序取前若干 term，`create_query` 把它们拼成带 `BoostQuery` 的 `BooleanQuery`，复用普通查询的执行路径。

## 机制是什么

### 输入有两种：文档地址或字段值

`MoreLikeThisQuery` 持有两个字段：`mlt: MoreLikeThis`（全部调参旋钮）与 `target: TargetDocument`。`TargetDocument` 是私有枚举，两个变体：`DocumentAddress(DocAddress)` 表示给一个段号 + 段内 DocId，由引擎从 stored fields 读回字段；`DocumentFields(Vec<(Field, Vec<OwnedValue>)>)` 表示调用方自己提供字段值，不要求这些值来自索引中的某篇文档。构造器 `MoreLikeThisQuery::builder()` 返回 `MoreLikeThisQueryBuilder`，用 `with_document` 或 `with_document_fields` 收口。

这个二分直接决定了依赖面。`DocumentAddress` 路径调用 `searcher.doc::<TantivyDocument>(doc_address)` 读回文档，再 `get_sorted_field_values()` 得到按字段号排序的 `(Field, Vec<Value>)` 列表；如果样本文档的字段没有 `STORED` 标志，stored fields 里就没有值可读，后续会走空字段分支报错。`DocumentFields` 路径绕过了这一步——这也是官方注释强调「字段值只会从索引的 stored fields 收集，你也可以自己构造字段值」的原因。

### 分词：用字段自己的 tokenizer

`add_term_frequencies` 遍历每个 `(field, values)`。第一步检查 `field_entry.is_indexed()`：没索引的字段直接 `return Ok(())` 跳过——这是静默跳过，不报错。对文本字段，它从 `TextOptions::get_indexing_options()` 取 tokenizer 名字，再经 `TokenizerManager::get` 拿到 `TextAnalyzer`，对每个字符串值开 `token_stream` 并逐个 token 累加 `HashMap<Term, usize>`；预分词文本走 `PreTokenizedStream`。facet 字段走 `FacetTokenizer`，把层级路径切成 term。U64/I64/F64/Date 按各自类型编码成 `Term` 并累加频率；其余类型（如 bytes、JSON）被 `_ => {}` 分支忽略。

关键点在于**查询侧复用了索引侧的 tokenizer**：同一字段入库时用哪个分析器，抽特征词时就用同一个，避免「入库词与查询词不在同一空间」的低级错误。另一方面，这也意味着 MoreLikeThis 会继承索引配置的副作用——停用词过滤、小写化、词干还原都已经体现在 term 里。

### 打分：tf × idf 与小顶堆

`create_score_term` 先算 `num_docs`：遍历 `searcher.segment_readers()`，把每个 `segment_reader.num_docs()` 累加成 u64。然后对每个候选 term 逐道过滤：`min_term_frequency`（样本文档内出现次数下限）、`searcher.doc_freq(term)`（全索引中含该 term 的文档数）与 `min_doc_frequency`/`max_doc_frequency` 的上下界、`doc_freq == 0` 的零频过滤。过滤后算 `idf = idf(doc_freq, num_docs)`、得分 `score = term_frequency as f32 * idf`，这就是 Lucene 风格 TF-IDF 的核心。

候选集用 `BinaryHeap<Reverse<ScoreTerm>>` 维护——这是一个**小顶堆**：`ScoreTerm` 的 `Ord` 按 `score` 比较，`Reverse` 把最大堆变成最小堆，`peek()` 看到的永远是当前得分最低的 term。当 `max_query_terms` 有值时，堆长超过上限就取堆顶（最低分）与当前 term 比较，只有更高分才替换堆顶；否则直接 `push`。这样只花 O(log K) 就把内存压在 K 个候选上，长文档不会凭数量压过短文档。

<figure class="wiki-viz" data-viz="tantivy-more-like-this-terms-heap" data-kind="collection-state" data-title="候选 term 按得分排序的小顶堆"></figure>

### 产物：普通布尔查询，不是特殊执行路径

`create_query` 先把堆里的 `ScoreTerm` 按得分**降序**重排，取第一名为 `best_score`（空列表取 1.0），然后为每个 term 造 `TermQuery::new(term, IndexRecordOption::Basic)`——不读词频，因为这里只需要「文档是否含有该词」。接着用 `BoostQuery::new(query, score * boost_factor / best_score)` 按相对得分加权：最高分 term 得到 `boost_factor`（默认 1.0），其余按比值缩小。最后 `Occur::Should` 组进 `BooleanQuery::from(queries)`。

这条链路把「相关性」完全表达在数据里：不同 term 的权重差异来自抽词阶段算出的 `tf × idf`，执行阶段只做标准布尔求和。`BooleanQuery::new` 还有一个兼容 Elasticsearch 的细节——若只有 Should 子句且没有 Must/MustNot，`minimum_number_should_match` 默认为 1，即命中至少一个 term 才算匹配；纯 Should 的 MoreLikeThis 查询正落在这条分支上。

### 空字段与空查询的两种失败

`retrieve_terms_from_doc_fields` 在 `field_to_values.is_empty()` 时返回 `TantivyError::InvalidArgument("Cannot create more like this query on empty field values. The document may not have stored fields")`——这是显式的配置错误。但若字段非空、只是所有 term 都被过滤掉（例如全都低于 `min_doc_frequency`），`create_score_term` 返回空向量，`create_query` 造出一个 `BooleanQuery::from(vec![])`：没有 Must/MustNot，也没有 Should，`minimum_number_should_match` 为 0，结果匹配零文档。前者报错、后者静默失败，这是使用 MoreLikeThis 时最常见的困惑来源。

还有一条更早的闸门：`MoreLikeThisQuery::weight` 先取 `enable_scoring.searcher()`，取不到就返回 `InvalidArgument("MoreLikeThisQuery requires a searcher.")`。因为抽词阶段必须访问 Searcher 读文档与统计 doc_freq，这条查询在禁用 scoring 的场景下根本无法构造权重——测试 `test_more_like_this_query_without_searcher_errors` 固化了这个契约。

## 数据结构长什么样

### 调参旋钮的默认值

| 字段 | 默认值 | 含义 |
|---|---|---|
| `min_doc_frequency` | `Some(5)` | 忽略文档频率低于 5 的词 |
| `max_doc_frequency` | `None` | 默认不设上限 |
| `min_term_frequency` | `Some(2)` | 样本文档内至少出现 2 次 |
| `max_query_terms` | `Some(25)` | 只保留得分最高的 25 个词 |
| `min_word_length` / `max_word_length` | `None` / `None` | 不按词长过滤 |
| `boost_factor` | `Some(1.0)` | 最高分 term 的 boost 基准 |
| `stop_words` | `vec![]` | 停用词表默认为空 |

默认值值得留意： `min_doc_frequency = 5` 与 `min_term_frequency = 2` 会过滤掉大量候选——在小索引或样本很短时，很容易一个词都不剩，最终静默返回空结果。官方测试里所有例子都显式把这两个值改成 1，这不是偶然。

### `ScoreTerm`：堆里的元素

`ScoreTerm` 只有 `term: Term` 与 `score: f32` 两个字段，实现 `Eq`（恒真，因为显式 `impl Eq`）与 `Ord`（按 `score.partial_cmp` 比较，`NaN` 或不可比时视为 `Equal`）。`PartialOrd` 直接转调 `Ord`。这三个 trait 让它能塞进 `BinaryHeap<Reverse<ScoreTerm>>`；外层 `Reverse` 把比较方向翻转，于是堆顶是最小分。

### 候选 term 的状态流

| 阶段 | 数据结构 | 内容 |
|---|---|---|
| 读文档 | `TantivyDocument` | stored fields 里的原始字段值 |
| 分词统计 | `HashMap<Term, usize>` | 每个 term 在样本里的出现次数 |
| 过滤打分 | `BinaryHeap<Reverse<ScoreTerm>>` | 按得分最小的堆顶保留 top-K |
| 排序输出 | `Vec<ScoreTerm>` | 降序排列，第一名作为 boost 基准 |
| 查询构造 | `Vec<(Occur, Box<dyn Query>)>` | 每个 term 一条 Should 子句 |
| 最终产物 | `BooleanQuery` | 普通布尔查询，交给 Searcher 执行 |

### 与 BM25 的关系

抽词阶段调用的 `idf(doc_freq, num_docs)` 来自 `crate::query::bm25`，与 BM25 打分共用同一个 idf 函数；但 **tf 的处理不同**：BM25 用饱和函数 `tf_factor` 压制高频词，这里直接用样本文档里的出现次数相乘。因此 MoreLikeThis 的 term 权重是会随重复次数线性上升的，没有 idf 之外的额外上限约束——只是最终结果又被 `best_score` 归一化了。

### `min_doc_frequency` 默认值的双刃剑

`min_doc_frequency: Some(5)` 意味着一个词至少要出现在 5 篇文档里才会被纳入候选。对百万级文档的大索引，这能稳定地滤掉拼写错误与极稀有的噪声词；但对只有几十篇文档的测试索引或刚上线的小站，它几乎会滤掉全部候选——每篇文档里只出现一两次的词永远达不到 5 篇门槛。`min_term_frequency: Some(2)` 又要求同一个词在样本文档里至少出现两次，进一步收紧候选集。两个默认值叠加，是「小索引上 MoreLikeThis 静默返回零结果」最常见的原因。源码测试把这两个值一律改成 1，不是随手写的，而是为了绕开这个默认陷阱。

### `HashMap` 到 `BinaryHeap` 的取舍

`add_term_frequencies` 用 `HashMap<Term, usize>` 攒频率，是因为它需要先按 term 聚合——同一个词在样本文档里出现多次，必须累加成一条记录后才能算 tf。这个中间态的大小与样本文档里**不同 term 的数量**成正比，长文档会更大。到了 `create_score_term`，候选被逐个过滤、打分并塞进 `BinaryHeap<Reverse<ScoreTerm>>`，堆的大小被 `max_query_terms` 钉在 25 左右。于是内存曲线是「先随文档长度增长、再收缩到常数 K」：频率表是临时的，堆才是最终产物。这种「先聚合、再流式筛选」的结构避免了把所有候选项一次性排序，也避免了为每条 term 都保留完整文档信息。

### `ScoreTerm` 的 Ord 实现为什么用 partial_cmp

`ScoreTerm` 显式 `impl Eq`（恒真）并让 `Ord::cmp` 调用 `score.partial_cmp(&other.score).unwrap_or(Ordering::Equal)`。`f32` 不满足 `Ord`（可能有 NaN），但 `BinaryHeap` 要求元素实现 `Ord`，于是代码用 `PartialOrd` 转调、再把不可比较的情形降级为 `Equal`。这意味着 NaN 分数的 term 在堆里与其他相等分数的 term 视为同优先级——在正常数据里不会出现，但保证了 trait 契约不会 panic。读这段代码时不要把 `impl Eq` 理解为「所有 ScoreTerm 都相等」，它只是为堆服务的类型标记。

<figure class="wiki-viz" data-viz="tantivy-more-like-this-terms-empty" data-kind="flow-chart" data-title="样本文档无可用 term 时的空查询分支"></figure>

## 怎么实现的

### 第一步：`weight` 强制要求 Searcher

`Query::weight` 实现里第一句是 `enable_scoring.searcher().ok_or_else(...)`。`EnableScoring` 有两种状态：enabled 时携带 Searcher，disabled 时只有 schema。MoreLikeThis 必须访问索引读 stored fields 与 doc_freq，所以禁用 scoring 会立刻返回 `InvalidArgument("MoreLikeThisQuery requires a searcher.")`。这条检查发生在任何字段读取之前。

### 第二步：按 target 类型取字段值

`TargetDocument::DocumentAddress` 分支调 `mlt.query_with_document(searcher, doc_address)`，内部先 `searcher.doc::<TantivyDocument>` 再 `get_sorted_field_values`；`DocumentFields` 分支把 `Vec<(Field, Vec<OwnedValue>)>` 转换成 `Vec<(Field, Vec<&OwnedValue>)>` 后调 `query_with_document_fields`。两条分支最后都进入同一个 `retrieve_terms_from_doc_fields`。

### 第三步：逐字段抽 term 频率

`add_term_frequencies` 先排除未索引字段，再按 `FieldType` 分派。文本字段从 `TokenizerManager` 取该字段配置的 analyzer，对每个 `as_str()` 的值开 token stream，用闭包把每个 token 变成 `Term::from_field_text` 并累加计数；`as_pre_tokenized_text()` 的值走 `PreTokenizedStream`。facet 用 `FacetTokenizer` 处理层级路径。数值与日期字段按各自 `Term::from_field_*` 编码。所有噪声判断都由 `is_noise_word` 统一处理。

### 第四步：噪声词过滤按字节长度

`is_noise_word` 用 `word.len()` 取长度——这是 **字节数**，不是字符数，对中文这类多字节文本意味着「一个汉字算三个字符」。长度零、低于 `min_word_length`、超过 `max_word_length`、命中 `stop_words` 都会被视为噪声。源码里 facet 分支对 `is_noise_word` 的判断与其他分支方向相反（facet 是 `if is_noise_word(...)` 时才累加，其它分支是 `if !is_noise_word(...)` 时累加）——这是源码现状，读代码时不要照着「统一过滤噪声」的直觉去推断 facet 分支的行为。

### 第五步：过滤、打分、入堆

`create_score_term` 对每个 `(term, term_frequency)` 依次检查 `min_term_frequency`、调 `searcher.doc_freq(term)` 并对照两个 doc frequency 界限、排除零频词，然后算 `idf` 与 `score`。当 `max_query_terms` 有值时，用 `if score_terms.len() > limit`（注意是严格大于）判断是否需要淘汰：堆顶分数低于当前 term 才 `peek_mut()` 替换。这段代码把「只保留最高分」做成常数内存的流式筛选，代价是堆顶替换一次只动一条。

### 第六步：拼成带权重的布尔查询

`create_query` 先把候选降序排序、算 `best_score`，再逐条造 `TermQuery(Basic)` 与 `BoostQuery(score * boost_factor / best_score)`，以 `Occur::Should` 塞进 `Vec` 后 `BooleanQuery::from`。`from` 直接转调 `BooleanQuery::new`，后者在「只有 Should」时把 `minimum_number_should_match` 设为 1。这条查询随后被 `MoreLikeThisQuery::weight` 交给内层 `BooleanQuery::weight`，编译出标准 `BooleanWeight`。

### 第七步：执行与组合

`MoreLikeThisQuery` 本身不实现 scorer；它只是「在 weight 阶段现造一条内部查询再转发」。因此 `ConstScoreQuery::new(Box::new(more_like_this_query), 2.0)` 能把所有结果的分数压成 2.0（测试验证），`query.count(&searcher)` 也能绕过打分直接计数——这些都建立在「产物是普通 Query」这一事实之上。对调用方而言，MoreLikeThis 与手写一条 `title:foo OR title:bar` 的布尔查询在执行层没有区别。

## 一次操作里数据怎么变

以官方测试里的索引为例：字段 `body` 是 `TEXT | STORED`，样本文档 doc 0 的 body 是 `the old man and the sea`，配置 `min_doc_frequency=1`、`min_term_frequency=1`、`min_word_length=2`、`max_word_length=5`、`stop_words=["old"]`。

| 步 | 动作 | 数据形态 |
|---|---|---|
| 1 | `searcher.doc(doc 0)` | `TantivyDocument` 含 `title=aaa`、`body=…` |
| 2 | `get_sorted_field_values()` | `[(body_field, ["the old man and the sea"])]`（title 未 stored） |
| 3 | tokenizer + 噪声过滤 | `the/old/man/and/sea` 中 `old` 被停用词过滤，其余进频率表 |
| 4 | `HashMap<Term, usize>` | 每个词频率为 1 |
| 5 | `searcher.doc_freq` + `idf` | `sea` 的 doc_freq=2、`old`=3（但已过滤），`man`=3 |
| 6 | `BinaryHeap<Reverse<ScoreTerm>>` | 按 `tf × idf` 保留 top-K |
| 7 | `create_query` | `Should(TermQuery(sea)^1.0, TermQuery(the)^…, …)` |
| 8 | `BooleanQuery::weight` | 标准 `BooleanWeight`，TopDocs 收集 |

测试断言结果是 doc 0、1、3——doc 1 含 `man` 与 `sea`，doc 3 含 `man`，doc 4 仅含 `lady` 不在结果里。第二条查询以 doc 4（`Yes, my lady.`）为样本，结果是 doc 3、4，因为两者都含 `lady`。这两组断言把「抽词 → 布尔命中」的语义钉得很死：推荐边界完全由特征词的有无决定。

### 默认参数为为何会静默失败

若用默认 `min_doc_frequency=5`、`min_term_frequency=2`，对上述 5 篇文档的小索引，样本 doc 0 的 `sea` 只出现 1 次（样本内）、doc_freq=2（全索引），两道门槛都过不了；最终所有 term 被过滤，`create_query` 返回空 `BooleanQuery`，TopDocs 得到零结果。调用方若未检查「结果为空」是配置问题还是真的没相似文档，就会误判功能失效。这也是为什么源码测试一律手工调低门槛。

这也解释了为什么 `min_term_frequency` 这是一个**样本文档内**的频率门槛，而不是全索引频率——它回答的是「这个词在样本里够不够代表性」，全索引的代表性则交给 `min_doc_frequency` 与 idf 处理。把两个维度分开，是这段代码设计上的清晰之处。

### 两条 target 路径的字段形态差异

`DocumentAddress` 路径拿到的 `TantivyDocument` 只含 `STORED` 字段，因此 `get_sorted_field_values()` 返回的是「按 field_id 排序、每个字段一组原始 Value」的有序列表；`title` 字段如果只是 `TEXT` 而未 `STORED`，在这个列表里根本不会出现——测试索引正是把 `title` 设成不 stored，所以抽词只发生在 `body` 上。`DocumentFields` 路径则由调用方直接给 `Vec<(Field, Vec<OwnedValue>)>`，可以来自多篇文档或完全外部的数据，字段集合不受 stored 标志约束。两条路径最终汇入同一个 `retrieve_terms_from_doc_fields`，因此下游的过滤、打分、查询构造完全一致。这也意味着「拿多篇文档的字段拼成一个虚拟样本」是官方支持的用法——`with_document_fields` 的注释明确说这些值可以来自多个文档。

### 从空布尔查询到零命中的具体链路

sample 里所有 term 被过滤后，`create_score_term` 返回空的 `Vec<ScoreTerm>`；`create_query` 里 `best_score` 用 `map_or(1f32, ...)` 取默认 1.0，循环一次也不执行，`BooleanQuery::from(vec![])` 造出一个没有任何子句的布尔查询。`BooleanQuery::new` 遍历空的子句列表，`minimum_number_should_match` 保持 0；执行期没有 Must/Should 子句可以贡献命中，TopDocs 收集到零条。这条链路完全静默，返回的 Query 对象是合法的、只是永远不匹配任何文档。与之对照，`field_to_values.is_empty()` 分支在上游就抛 `InvalidArgument`，两种「空」在错误可见性上截然不同。

## 关键取舍

**从 stored fields 读样本，而不是从倒排读。** 走 `searcher.doc` 意味着样本字段必须 `STORED`，否则 `get_sorted_field_values()` 拿不到值；好处是抽词用的是字段的原始值，与索引期的 tokenizer 配置解耦（但仍复用同一个 tokenizer 名字）。代价是「相关文档推荐」这个看似只读的功能实际上依赖额外的行存。

**用 tf × idf 而非 BM25 的饱和 tf。** 简单线性相乘让高频特征词权重更突出，符合「样本里反复出现的词更能代表它」的直觉；代价是长文档里堆词会拉高权重，没有 BM25 的饱和保护。这里的可比性来自 `best_score` 归一化，而不是绝对分数值。

**小顶堆取 top-K 而非全排序。** `BinaryHeap<Reverse<ScoreTerm>>` 只保留最高分的 K 个，内存与候选总数无关，适合 term 很多的长文档；代价是 `max_query_terms` 一旦设小，就会丢掉长尾词——而长尾词有时恰恰是区分度最高的稀有词。

**报显式错误 vs 静默空结果。** 字段列表为空时报 `InvalidArgument`；term 全被过滤时返回空布尔查询。前者是配置错误，后者是数据现实，语义上分得开，但对调用方不友好——需要在应用层检查空结果并给出提示。

**复用普通 Query 执行路径。** 不引入专用 scorer，让 MoreLikeThis 自动获得布尔查询的全部优化（块交集、WAND、ConstScoreQuery 包装）；代价是所有相似度语义必须在 weight 阶段之前编码进 term 列表，执行期无法调整。

## 边界与常见误解

**误解一：以为 MoreLikeThis 是「语义相似」。** 它是词层面的特征选择，最终只是 Should 布尔查询；同义词、主题、向量都不涉及。

**误解二：以为样本字段不必 stored。** `DocumentAddress` 路径通过 `searcher.doc` 读值，字段没 `STORED` 就会命中空字段错误；`DocumentFields` 路径才不依赖 stored。

**误解三：以为 `min_doc_frequency=5` 是温和的默认值。** 在小索引或短文档上它极易把全部候选过滤掉，导致静默零结果；官方测试全部显式调成 1。

**误解四：以为 `max_query_terms` 限制的是命中文档数。** 它限制的是拼进布尔查询的 term 数，且堆长判断用严格 `>`，实际保留上限比设定值多 1 条。

**误解五：以为 `is_noise_word` 按字符数算长度。** 它用 `word.len()`，中文一个汉字算 3 字节；`min_word_length=2` 对中文几乎不会过滤任何词。

**误解六：以为 facet 分支与文本分支用同样的噪声过滤方向。** 源码里 facet 分支是 `if self.is_noise_word(...)` 才累加，其它分支是 `if !self.is_noise_word(...)` 才累加，方向相反。

**误解七：以为没有 Searcher 也能用 MoreLikeThis。** `weight` 强制要求 Searcher，否则 `InvalidArgument("MoreLikeThisQuery requires a searcher.")`；禁用 scoring 的场景不可用。

**误解八：以为 `boost_factor` 给每条 term 固定加分。** 它是最高分 term 的 boost 基准，每条 term 得到 `score * factor / best_score`，因此最高分 term 的 boost 才等于 `factor`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/query/more_like_this/query.rs` | `MoreLikeThisQuery`、`TargetDocument`、`weight` | 查询入口、两种样本来源与 Searcher 闸门 |
| `src/query/more_like_this/more_like_this.rs` | `add_term_frequencies` | 按字段类型分词并累加 term 频率 |
| `src/query/more_like_this/more_like_this.rs` | `create_score_term`、`ScoreTerm` | tf·idf 打分与小顶堆 top-K |
| `src/query/more_like_this/more_like_this.rs` | `create_query` | term 到 TermQuery/BoostQuery/BooleanQuery 的转换 |
| `src/query/boolean_query/boolean_query.rs` | `BooleanQuery` | 最终产物与普通布尔执行路径 |
| `src/query/boost_query.rs` | `BoostQuery` | 按相对得分加权 |

## 参考

- [tantivy 源码：more_like_this.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/more_like_this/more_like_this.rs)：抽词、打分与布尔查询构造的完整实现。
- [tantivy 源码：query.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/more_like_this/query.rs)：`MoreLikeThisQuery` 与 builder 的公开接口。
- [Apache Lucene：MoreLikeThis](https://github.com/apache/lucene/blob/main/lucene/queries/src/java/org/apache/lucene/queries/mlt/MoreLikeThis.java)：tantivy 实现的参考来源。
- [tantivy 官方文档：MoreLikeThisQuery](https://docs.rs/tantivy/latest/tantivy/query/struct.MoreLikeThisQuery.html)：调参旋钮的公开说明。

## 与主核 / AI 的关系

主核 `engine/db/` 没有「以一行找相似行」的原生算子，但 MoreLikeThis 的做法对 AI 检索系统仍有直接借鉴意义。

1. **把推荐降级成查询。** 不引入专用执行路径，而是把相似度编码进查询对象的权重，让现有执行器直接服务新功能——这是「用数据表达语义、而不是用代码分支表达语义」的典型。
2. **特征选择比模型更可控。** `tf × idf` 加若干硬阈值虽然朴素，但每一项都能解释、能调参；给 agent 设计检索功能时，这种透明性比黑盒打分更容易排障。
3. **默认值要匹配数据规模。** `min_doc_frequency=5` 对大索引合理、对小索引致命；任何阈值型配置都应附带「适用范围」说明，否则用户会把静默零结果当成 bug。
4. **复用索引期分析器。** 查询侧用同一个 tokenizer 抽词，避免训练/推理空间不一致——这条经验同样适用于 embedding 模型的预处理一致性。
5. **静默失败要有观测。** 字段为空会报错、term 全被过滤却返回空查询；给 agent 使用时应在应用层检查空结果并附带「候选 term 数」一类的诊断，否则功能不可用却无从发现。
