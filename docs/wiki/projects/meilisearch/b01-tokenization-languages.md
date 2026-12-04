---
project: meilisearch
feature: tokenization-languages
title: 文档分词与语言规则
page_type: feature
schema_version: 1
refs:
  - path: crates/milli/src/update/new/extract/searchable/tokenize_document.rs
    symbols: [DocumentTokenizer, process_tokens, tokenizer_builder, MAX_DISTANCE]
  - path: crates/milli/src/localized_attributes_rules.rs
    symbols: [LocalizedAttributesRule, LocalizedFieldIds]
  - path: crates/milli/src/index.rs
    symbols: [STOP_WORDS_KEY, NON_SEPARATOR_TOKENS_KEY, SEPARATOR_TOKENS_KEY, DICTIONARY_KEY, LOCALIZED_ATTRIBUTES_RULES]
---
## 一句话职责

`DocumentTokenizer` 把每个可搜索字段的叶子值切成带位置的词，按分隔符的软硬把邻近度拉开，并按字段的语言规则选分词器。

## 机制是什么

分词在 milli 里不是「一个 tokenizer 走天下」，而是三层叠加：

1. **语言**：`charabia` 提供多语言分词，`milli` 通过 `pub use {arroy, cellulite, charabia as tokenizer, hannoy, heed, rhai}` 把它当作公开依赖重导出。语言选择来自 `LocalizedAttributesRule`——一条规则是「属性模式 + 语言列表」。
2. **停用词与分隔符**：索引级设置里存了三张表，键名都在 `main_key` 下——`STOP_WORDS_KEY`、`NON_SEPARATOR_TOKENS_KEY`、`SEPARATOR_TOKENS_KEY`，外加 `DICTIONARY_KEY`（用户自定义词典）与 `LOCALIZED_ATTRIBUTES_RULES`。
3. **位置**：分词产出的每个词带一个位置号，位置号不是简单的词序号，而是按分隔符类型累加。

`MAX_DISTANCE` 定义在 `tokenize_document.rs` 顶部，注释留着一条未竟的自陈：

```rust
// todo: should be crate::proximity::MAX_DISTANCE but it has been forgotten
const MAX_DISTANCE: u32 = 8;
```

这 8 就是「硬分隔符两侧的词在邻近度上有多远」——它同时被邻近度倒排（`word_pair_proximity_docids`）与位置截断复用，是一个跨模块的隐含常量。

## 怎么实现的

`DocumentTokenizer::tokenize_document` 的流程是「遍历顶层字段 → 判断是否需要分词 → 递归找叶子值 → 逐字段计数位置」：

```rust
if let (_, PatternMatch::NoMatch) = should_tokenize(field_name)? {
    continue;
}
```

`should_tokenize` 返回 `(FieldId, PatternMatch)`，只有 `PatternMatch::Match` 才真正下钻；`Match` / `NoMatch` / 其他状态让 `searchable_attributes` 里的通配模式（`*name`、`name*`）能与「显式列出」区分开。接着按 JSON 类型分派：`Value::Object` 走 `seek_leaf_values_in_object`、`Value::Array` 走 `seek_leaf_values_in_array`、标量直接分词。

字段级位置计数是这段代码最容易读错的地方：

```rust
let position = field_position
    .entry(field_id)
    .and_modify(|counter| *counter += MAX_DISTANCE)
    .or_insert(0);
if *position >= self.max_positions_per_attributes {
    return Ok(());
}
```

同一字段的多个值（例如数组里的多个字符串）之间**空出 8 个位置**，而不是紧挨着——这样「数组第 1 项末尾」与「第 2 项开头」不会被误判成相邻词。位置一旦超过 `max_positions_per_attributes` 就整段字段不再分词，这条上限直接决定 `word_position_docids` 的体积。

`process_tokens` 把分隔符折成位置增量：

```rust
*offset += match *prev_kind {
    Some(TokenKind::Separator(SeparatorKind::Hard)) => MAX_DISTANCE,
    Some(_) => 1,
    None => 0,
};
```

硬分隔符（句号、换行等 charabia 认定的硬边界）加 8，软分隔符加 1，开头不加。随后 `.filter(|(_, t)| t.is_word())` 只留词。所以「位置号」既是词序，也编码了「跨句代价」——邻近度排序规则不需要额外元数据就能区分「同句相邻」与「跨句相邻」。

语言这一侧，`tokenize_field` 对字符串值走 `tokenize_with_allow_list`，语言来自规则的第一个命中：

```rust
let locales = self
    .localized_attributes_rules
    .iter()
    .find(|rule| rule.match_str(field_name) == PatternMatch::Match)
    .map(|rule| rule.locales());
```

`LocalizedFieldIds::new` 把同样的事预先算成 `HashMap<FieldId, Vec<Language>>`，注释写明「Take the first rule that matches」——**规则顺序即优先级，且不做合并**。`all_locales` 还有一条反向语义：任一字段没有 locale，整个索引就返回空列表（当作未本地化）。

`tokenizer_builder` 则是这三张表的装配点：`stop_words` / `words_dict` / `separators` 分别对应索引设置里的停用词、自定义词典与允许的分隔符集合。

## 关键取舍

**源码事实：** `tokenize_document.rs` 里 `const MAX_DISTANCE: u32 = 8` 的上方写着「todo: should be crate::proximity::MAX_DISTANCE but it has been forgotten」；`process_tokens` 对硬分隔符加 `MAX_DISTANCE`、软分隔符加 1；字段内多值之间用 `.and_modify(|counter| *counter += MAX_DISTANCE)` 拉开；`LocalizedFieldIds::new` 的注释是「Take the first rule that matches」，`all_locales` 在任一字段无 locale 时直接返回空 `Vec`。

**架构推论：** 把「跨句距离」压进位置号，让邻近度规则只看整数差值就能区分同句与跨句，省掉一张「句子边界」表；代价是位置号空间被放大 8 倍，`max_positions_per_attributes` 会更快触顶。

**架构推论：** 语言规则「首个命中即生效、不合并」让行为可预测、配置可增量覆盖；代价是一个字段无法声明「多语言混排」，只能靠 charabia 内部的语言检测兜底。

**架构推论：** 位置上限按字段截断而不是按文档，保证单字段贡献有界；代价是长字段尾部内容不进位置倒排，只能靠 `word_docids` 命中（有结果但排序吃亏）。

**而有一处主核明显更强：** 主核 `engine/db/` 的分词器把规则钉在头文件注释里并逐条对应测试（`tokenizer.h` 列出 6 条规则，并说明「分词规则是索引格式的一部分」，超长词截断而不在截断处再切），还明确把中文等非 ASCII 字节当分隔符以避免「一堆乱码 term」；meilisearch 把多语言能力交给 charabia 后，语言选择、停用词、分隔符、词典四张表分散在 `main` 库的不同键上，没有任何一处能读出「这个字段最终用了哪套切分规则」——排查分词问题时只能反推。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/milli/src/update/new/extract/searchable/tokenize_document.rs` | `DocumentTokenizer` | 遍历文档字段并逐字段分词 |
| `crates/milli/src/update/new/extract/searchable/tokenize_document.rs` | `process_tokens` | 按分隔符软硬累加位置号 |
| `crates/milli/src/update/new/extract/searchable/tokenize_document.rs` | `tokenizer_builder` | 按停用词/词典/分隔符装配 charabia 分词器 |
| `crates/milli/src/update/new/extract/searchable/tokenize_document.rs` | `MAX_DISTANCE` | 跨句位置间隔常量 8 |
| `crates/milli/src/localized_attributes_rules.rs` | `LocalizedAttributesRule` | 属性模式到语言列表的规则 |
| `crates/milli/src/localized_attributes_rules.rs` | `LocalizedFieldIds` | 字段号到语言的预计算表 |
| `crates/milli/src/index.rs` | `STOP_WORDS_KEY` / `DICTIONARY_KEY` | 停用词与自定义词典 |
| `crates/milli/src/index.rs` | `SEPARATOR_TOKENS_KEY` / `NON_SEPARATOR_TOKENS_KEY` | 允许与排除的分隔符集合 |
| `crates/milli/src/index.rs` | `LOCALIZED_ATTRIBUTES_RULES` | 语言规则的持久化键 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 文档：语言与本地化](https://www.meilisearch.com/docs/learn/configuration/settings)
- [charabia：多语言分词库](https://github.com/meilisearch/charabia)
- [Unicode 文本分割算法 UAX-29](https://www.unicode.org/reports/tr29/)

## 与主核 / AI 的关系

分词是「索引格式的一部分」这句话在两边都成立，但落地方式不同：主核把规则钉在常量与注释里，meilisearch 把规则拆成四张可配置表。

**「位置号编码分隔符代价」对应主核 `ft_segment.h` 的 `FtPosting`。** 主核的 posting 只有 `doc_id` / `tf` / `dl` 三个字段，没有位置；它的邻近度靠多词查询时重扫原文，而 meilisearch 把位置直接写进倒排键前缀。主核省了位置倒排的体积，meilisearch 省了重扫。

**「多值之间空 8 位」对应主核合并时的 doc_id 唯一性检查。** 主核 `ft_merge.h` 明确写「检测到重复就报 E_CORRUPT」，把跨段的同 doc_id 当错误；meilisearch 用一个虚构的位置间隔把「同字段多值」的语义隔开，避免它们互相算邻近。

**「首个命中的语言规则即生效」对应主核的分层门禁。** 主核用 `tools/check_deps.sh` 强制依赖方向，不让模态互相 include；meilisearch 用「首个命中即 break」保证规则之间不叠加。两者都是把「顺序即语义」写进实现。

**「位置上限按字段截断」对应主核的 `FT_MAX_TOKEN_LEN = 64` 截断。** 都是用一个硬上限换取有界的存储增长，代价都是尾部内容只能降级命中。

对 agent 工程最直接的五条启示：其一，**分词规则必须被当成格式而非策略**，写入与查询两端要共用同一个入口；其二，**把多值字段的边界显式编码进位置**，别指望查询侧猜；其三，**硬上限要写清在哪一层截断**（词、位置、文档），否则降级命中难以解释；其四，**规则优先级要么钉成首个命中，要么明确合并语义**，二者混用在排查时几乎没有线索；其五，**同一常量被两个模块复用时要提升到公共位置**——`MAX_DISTANCE` 的 todo 就是反例。
