---
project: tantivy
feature: snippet-fragments-highlight-ranges
title: "摘要生成：按字节切候选片段、按词项权重挑一个、把重叠的高亮区间先排序去重再合并"
page_type: feature
schema_version: 2
refs:
  - path: src/snippet/mod.rs
    symbols: [DEFAULT_MAX_NUM_CHARS, DEFAULT_SNIPPET_PREFIX, DEFAULT_SNIPPET_POSTFIX, FragmentCandidate, try_add_token, Snippet, empty, is_empty, to_html, fragment, fragment_range, highlighted, set_snippet_prefix_postfix, search_fragments, select_best_fragment_combination, sort_and_deduplicate_ranges, merge_overlapping_ranges, collapse_overlapped_ranges, is_sorted, SnippetGenerator, create, set_max_num_chars, snippet_from_doc, snippet]
---

# 摘要生成：按字节切候选片段、按词项权重挑一个、把重叠的高亮区间先排序去重再合并

## 先讲个场景

搜索命中之后要给出一段「摘要」，把命中词用 `<b>` 圈出来。这件事看起来是字符串替换，实际有三件事要决定：切多长、切哪一段、多个高亮位置重叠时怎么合并。

切多长由字符数决定，但分词器给的是**字节偏移**；切哪一段由「这段里有几个命中词、每个词多重要」决定；高亮合并则必须先排序去重再合并区间，否则 HTML 里会出现交叉或重复的标签。

这三件事还互相牵制：分段边界靠字节判断会便宜但语义不对，靠字符判断正确但要在每个 token 上遍历一次；挑段用的分数来自词项权重，而权重又依赖索引里的文档频率。

还有一层容易被跳过：输出是 HTML。原文里若有 `<`、`&`、引号，必须转义，否则摘要本身会变成注入点；而用来包裹高亮的标签不能转义，否则就看不见效果。同一段字符串里两类字符的处理方式相反。

## 一句话职责

`SnippetGenerator` 保存三样东西：词项到权重的映射、该字段的分词器、片段的最大字符数（默认 150）。`snippet` 用三站流水线生成结果：`search_fragments` 沿 token 流切候选片段并累加命中分数，`select_best_fragment_combination` 挑分数最高的一段（同分时偏向更靠后、更短的），`Snippet::to_html` 把片段内的高亮区间折叠后逐段转义输出。

## 机制是什么

### 切片段的条件是「字节超了且字符也超了」

`search_fragments` 维护一个从当前起点开始的候选片段，逐 token 推进。分界判断是两个条件同时成立：

```
(next.offset_to - fragment.start_offset) > max_num_chars
&& text[fragment.start_offset..next.offset_to].chars().count() > max_num_chars
```

第一个条件用**字节**做快速排除，第二个条件才真正数**字符**。注释解释了为什么要两个：「偏移是字节，字符至少一个字节，所以只有当片段超过 max_num_chars 字节时才需要真的数字符」。这是一步优化：绝大部分情况下第一个条件为假，也就永远不会调用 `chars().count()`。

切出边界后，只有 `score > 0.0` 的片段才被保留——没有命中任何词项的片段被直接丢弃，不参与后续挑选。新片段从当前 token 的**起点**（`offset_from`）开始，而不是从分界处继续，于是相邻候选片段会有重叠。

### 挑选是「分数最高，同分取更靠后更短」

`select_best_fragment_combination` 用 `max_by` 在候选里挑。比较函数先比 `score`（`partial_cmp` 失败时按相等处理）；分数相等时比较 `(start_offset, stop_offset)` 的**逆序**——`(right.start, right.stop).cmp(&(left.start, left.stop))`。

这个逆序的效果是：在全序比较里，`start` 更**小**的会被判为更大……反过来说，`max_by` 选出的就是 `start` 更大、即更靠后的那一个；若起点相同，则 `stop` 更小的那个（片段更短）胜出。这两个偏好都不是「必然更好」，只是「同分时给一个确定的答案」，避免结果随迭代顺序漂移。

<figure class="wiki-viz" data-viz="tantivy-f24-snippet-pipeline" data-kind="flow-chart" data-title="三站流水线：切候选、挑一段、折叠区间并转义"></figure>

### 区间折叠是三段：排序去重、合并、断言

`collapse_overlapped_ranges` 先调 `sort_and_deduplicate_ranges`（按 `(start, end)` 排序后 `dedup`），再调 `merge_overlapping_ranges`。后者有一个 `debug_assert!(is_sorted(...))`，说明它**假定输入已排序**——若直接调用而跳过第一步，在开启 debug 断言时会失败，在 release 下则可能产生错误结果。

合并规则写得很细：只有 `last.end > range.start` 才视为真重叠并扩展 `last.end`；`last.end == range.start`（相邻）**不合并**，而是压入新区间。但两个函数上方的文档示例里却写着 `[0..1, 1..2] -> [0..2]  # adjacent, merged`——示例与实现对「相邻是否合并」的说法不一致。实现的行为是「相邻不合并」，这一点只能从代码判断，不能信注释里的示例。

<figure class="wiki-viz" data-viz="tantivy-f24-snippet-range-merge" data-kind="state-diff" data-title="四种区间关系的处理：分离、相邻、重叠、完全包含"></figure>

## 数据结构长什么样

### 候选与结果各带一份偏移

| 结构 | 字段 | 偏移基准 |
|---|---|---|
| `FragmentCandidate` | `score`、`start_offset`、`stop_offset`、`highlighted: Vec<Range<usize>>` | 相对**原文** |
| `Snippet` | `fragment`、`fragment_range`、`highlighted`、`snippet_prefix`、`snippet_postfix` | 高亮相对**片段** |

候选里的高亮区间由 `try_add_token` 直接 `push(token.offset_from..token.offset_to)` 得来，基准是原文；挑中之后 `select_best_fragment_combination` 把每个区间减去 `fragment.start_offset`，才变成片段内偏移。这一步若漏掉，`to_html` 会按片段长度切片并越界。

`Snippet::empty` 最特别：它把 `snippet_prefix` 与 `snippet_postfix` 都设成**空串**，而不是默认的 `<b>`/`</b>`。于是「空摘要」`to_html` 出来是空字符串而不是「带标签的空串」。`is_empty` 判的是 `highlighted.len() == 0`，不看 `fragment` 是否为空——一个没有命中词的片段即使有正文也判为空。

### 权重来自文档频率的倒数

`SnippetGenerator::create` 收集查询里该字段的所有词项（用 `BTreeSet` 去重），对每个词项取 `doc_freq`；只要大于 0，权重就是 `1.0 / (1.0 + doc_freq as Score)`。于是出现在很多文档里的常见词权重低，罕见词权重高——片段得分是这些权重的累加。

`doc_freq` 为 0 的词项被跳过：说明它在索引里根本不存在，不可能命中，也就不参与评分。`as_str()` 返回 `None` 的词项（例如数值字段）也 `continue`——摘要只处理文本词项。

### 三个默认值决定输出形态

| 常量 | 值 | 作用范围 |
|---|---|---|
| `DEFAULT_MAX_NUM_CHARS` | 150 | `create` 构造时的片段上限，可用 `set_max_num_chars` 改 |
| `DEFAULT_SNIPPET_PREFIX` | `<b>` | `Snippet::new` 的默认前缀 |
| `DEFAULT_SNIPPET_POSTFIX` | `</b>` | `Snippet::new` 的默认后缀 |

三个值都是常量而非字段：`max_num_chars` 是 `SnippetGenerator` 的字段，可在构造后调 `set_max_num_chars` 覆盖；前后缀则存在 `Snippet` 里，只能用 `set_snippet_prefix_postfix` 在拿到摘要之后改。于是「换标签」这件事发生在生成完之后，生成阶段永远用默认值。

`Snippet` 的 `Debug` 派生会把前缀与后缀一并打印，日志里能看到实际使用的标签，这在排查「为什么高亮标签不是 `<b>`」时是第一手线索。

### 片段与原文的对应关系是一对偏移

`Snippet` 同时持有 `fragment`（片段文本）与 `fragment_range`（它在原文里的字节范围）。这两者冗余：`fragment` 的全部内容就是 `text[range]`。保留两份额外信息的原因是调用方需要不同东西——展示用 `fragment`，定位与二次截取用 `fragment_range`。

高亮区间在 `Snippet` 里是相对片段的，因此它不能直接与 `fragment_range` 相加得到原文位置；要算原文位置，得把每个区间的端点加上 `fragment_range.start`。这个换算源码没有提供辅助函数，调用方要自己做。

两个偏移都是**字节**为单位，不是字符。切片时用 `fragment[start..end]` 才安全；若拿字符下标去切，多字节字符处会 panic。整个模块的偏移语义都建立在「字节下标 + UTF-8 合法边界」这条前提上。

## 怎么实现的

### 高亮输出按区间逐段转义

`to_html` 遍历折叠后的区间：先把「上一个区间结束」到「本区间开始」之间未高亮的文本 `encode_minimal` 后追加，再加前缀、转义高亮文本、加后缀，更新游标；循环结束后把尾巴也转义追加。

转义用 `htmlescape::encode_minimal`，对原文与高亮部分都做。前缀与后缀**不转义**——它们是标签本身，由 `set_snippet_prefix_postfix` 从外部设定；调用方若传入含特殊字符的前缀，会原样进入 HTML。

### 分词器每次克隆一份

`snippet` 里调 `search_fragments(&mut self.tokenizer.clone(), ...)`：不是复用生成器里的那份，而是克隆。原因是 `token_stream` 需要 `&mut`，而 `snippet` 的签名是 `&self`。克隆的代价是每次生成摘要都要复制一次分析器状态；好处是 `SnippetGenerator` 可以并发被读。

`snippet_from_doc` 先把该字段的所有字符串值用一个空格拼起来再 `trim`，然后交给 `snippet`。于是同一字段多值文档的摘要来自拼接后的文本，`fragment_range` 的基准也是这份拼接文本——文档注释专门点明了这一点。

## 一次操作里数据怎么变

设最大字符数 100，正文前 89 字节内出现两个命中词（权重 1.0 与 0.9）。`search_fragments` 逐个 token 推进：每个命中 token 让 `try_add_token` 把 `stop_offset` 抬到该 token 的 `offset_to`、把分数累加到 1.9、把它的字节区间推入 `highlighted`。当某个 token 的 `offset_to` 距起点超过 100 字节、且该段字符数也超过 100 时，切分发生：因为 `score` 已大于零，这段被推入候选，新候选从该 token 的 `offset_from` 开始。

后续 token 继续填充新候选。全部结束后若最后一段也有命中，一并推入。于是候选列表里可能既有短段也有长段，且相邻段重叠。

`select_best_fragment_combination` 从这些候选里挑分数最高的那段。若两段同为 1.9，取 `start_offset` 更大的那段；若起点也相同，取 `stop` 更小的（更短）那段。挑中后把候选的高亮区间整体减去 `start_offset`，构造 `Snippet`。

`to_html` 拿到这段与片段内区间：先排序去重，再合并——`[0..1, 1..2]` 这样的相邻区间按实现**不合并**，输出两对相邻的标签；`[0..2, 1..3]` 这种真重叠会合成 `[0..3]`，只输出一对标签。最后逐段转义并拼接。

再看一个「分数算得出来但片段不要」的情形：设两段命中数相同、权重相同，但因为分段边界落在词的中间，第二段比第一段短。`partial_cmp` 给出相等，比较器转而比 `(start, stop)` 的逆序，`start` 更大者胜——于是后面那段短片段被选中。调用方若期望「从开头摘」，会看到一个偏后的片段。

最后看空结果：整篇没有任何命中词项时，`search_fragments` 只会在末尾把 `score > 0` 的候选推入，而所有候选的分数都是 0，于是列表为空；`select_best_fragment_combination` 的 `max_by` 返回 `None`，走 `Snippet::empty()` 分支，`snippet_prefix` 与 `snippet_postfix` 都是空串，`to_html` 输出空串。这与「找到片段但一个词都没高亮」不同：后者 `highlighted` 为空、`is_empty` 返回真，但 `fragment` 非空，`to_html` 仍会把整段转义后输出。

还有一条与权重相关的边界：`create` 用 `doc_freq` 算权重，若某个查询词在索引里出现 0 次（例如查询里带了索引中不存在的词），它的权重就被整体跳过，不会进入 `terms_text`。于是摘要的挑选只看「确实存在于索引里的词」贡献的分数——查询里那些从不命中的词对挑段毫无影响，这会让「摘要为什么没围绕某个关键词」看起来像 bug，其实是该词从未进入权重表。

## 关键取舍

- **字节先筛、字符后数。** 让「片段远未超限」的常见情形完全跳过字符计数；代价是每次切分都要做一次切片与遍历，且 `max_num_chars` 的语义是「字符数」而非「字节数」，调用方必须知道这一点。
- **分数用文档频率的倒数，而非 IDF 原文。** 形式简单、无需额外统计；代价是它与检索打分用的权重不是同一套，摘要里抬高的词与排序里抬高的词未必一致。
- **同分偏好靠后且更短的片段。** 让结果确定；代价是「靠后」这一偏好对「摘要应贴近开头」的直觉是相反的。
- **每次生成摘要克隆一份分词器。** 换取 `&self` 的可并发调用；代价是每次调用都有一次分析器复制。

## 边界与常见误解

- **相邻区间不合并。** 实现用 `last.end > range.start`，等号情形会压入新区间；注释示例里写的「adjacent, merged」与代码不符，应以代码为准。
- **`merge_overlapping_ranges` 假定输入已排序。** 直接调用它而不先排序，会触发 `debug_assert` 或在 release 下静默出错；对外只能用 `collapse_overlapped_ranges`。
- **`Snippet::empty` 的前后缀是空串。** 它的 `to_html` 不会插入 `<b>`；但 `Snippet::new` 构造的普通摘要会插入默认标签。
- **`is_empty` 只看高亮区间数量。** 有正文但无命中词的摘要在 `is_empty` 下仍算空。
- **高亮区间基准会被换两次。** 原文基准进候选，片段基准进 `Snippet`；把两者混用会在切片处越界。
- **前缀与后缀完全不转义。** `set_snippet_prefix_postfix` 传入什么就输出什么；把它们接到用户可控的输入上会直接产生注入面。
- **`fragment_range` 的基准是拼接文本。** `snippet_from_doc` 先把同字段多值用一个空格拼起来再 `trim`，因此 `fragment_range` 是相对这份拼接文本的偏移，不是相对某个单值。
- **同分时的偏好与直觉相反。** 分数相等时选的是 `start` 更大（更靠后）的那段；把「第几段」当成「从前向后第几段」会预期落空。
- **偏移全是字节下标。** 候选切分、高亮区间、`fragment_range` 三处都以字节计；拿字符下标去切片会在多字节字符处 panic。

## 源码落点

- [常量与候选结构](/D:/opensource-repos/search/tantivy/src/snippet/mod.rs#L70-L111)：`DEFAULT_MAX_NUM_CHARS`、前后缀默认值、`FragmentCandidate` 与 `try_add_token` 的 `max` 与累加分。
- [Snippet 与输出](/D:/opensource-repos/search/tantivy/src/snippet/mod.rs#L113-L188)：`empty` 的空前后缀、`is_empty` 的判据、`to_html` 的逐段转义与折叠调用。
- [切候选片段](/D:/opensource-repos/search/tantivy/src/snippet/mod.rs#L210-L244)：字节与字符的双条件、`score > 0` 才保留、新片段从 `offset_from` 起。
- [挑最佳组合](/D:/opensource-repos/search/tantivy/src/snippet/mod.rs#L246-L279)：`partial_cmp` 的同分处理、逆序比较 `(start, stop)`、高亮区间减去片段起点。
- [区间折叠三步](/D:/opensource-repos/search/tantivy/src/snippet/mod.rs#L281-L354)：排序去重、`debug_assert` 的排序前提、`last.end > start` 的合并条件与 `is_sorted`。
- [生成器构造与应用](/D:/opensource-repos/search/tantivy/src/snippet/mod.rs#L397-L495)：词项收窄到字段、`1/(1+doc_freq)` 权重、`snippet_from_doc` 的空格拼接与 `snippet` 的分词器克隆。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/snippet/mod.rs`，本页符号出处。
- [htmlescape 的 encode_minimal](https://docs.rs/htmlescape/)：最小转义的覆盖范围；本页只用它确认「原文与高亮文本都会被转义、标签本身不转义」这一前提。

## 与主核 / AI 的关系

摘要是检索结果里唯一一段面向人的文本，它同时承载「哪一段被展示」与「哪些词被标出」两个决定。这里的规则决定了最终看到的标签形态：相邻区间不合并会让标签成对出现、空摘要不插标签、同分时偏好靠后片段。把这些当成纯展示细节，会在「为什么高亮看起来重复」或「为什么摘要没落在开头」这类问题上找不到原因。
