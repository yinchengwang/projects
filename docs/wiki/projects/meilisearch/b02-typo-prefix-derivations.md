---
project: meilisearch
feature: typo-prefix-derivations
title: 查询词的 typo 与前缀派生
page_type: feature
schema_version: 1
refs:
  - path: crates/milli/src/search/new/query_term/parse_query.rs
    symbols: [number_of_typos_allowed, located_query_terms_from_tokens]
  - path: crates/milli/src/search/new/query_term/compute_derivations.rs
    symbols: [find_zero_typo_prefix_derivations, find_one_typo_derivations, compute_fully_if_needed]
  - path: crates/milli/src/search/mod.rs
    symbols: [build_dfa, LEVDIST0, get_first]
  - path: crates/milli/src/search/new/limits.rs
    symbols: [MAX_TOKEN_COUNT, MAX_PREFIX_COUNT, MAX_ONE_TYPO_COUNT, MAX_TWO_TYPOS_COUNT]
---
## 一句话职责

一个查询词先按字数决定允许几个 typo，再用 Levenshtein DFA 在前缀 FST 上扫出候选词，最后收成一个「零/一/二 typo」三档的可求交子集。

## 机制是什么

机制分两段：**解析期决定预算**，**求值期按预算派生**。

解析期由 `number_of_typos_allowed` 返回一个闭包，闭包对每个词给出 0/1/2：

```rust
if !authorize_typos
    || word.chars().count() < min_len_one_typo as usize
    || exact_words.as_ref().is_some_and(|fst| fst.contains(word))
{
    0
} else if word.chars().count() < min_len_two_typos as usize {
    1
} else {
    2
}
```

三个输入都来自索引设置：`authorize_typos`、`min_word_len_one_typo`、`min_word_len_two_typos`，默认值钉在 `index.rs`：

```rust
pub const DEFAULT_MIN_WORD_LEN_ONE_TYPO: u8 = 5;
pub const DEFAULT_MIN_WORD_LEN_TWO_TYPOS: u8 = 9;
```

注意第三条短路：词若出现在 `exact_words` 的 FST 里，**直接 0 typo**——「精确词」不是排序阶段的偏好，而是派生阶段就掐掉的预算。

求值期的容器是 `NTypoTermSubset`：

```rust
pub enum NTypoTermSubset {
    All,
    Subset { words: BTreeSet<Interned<String>>, phrases: BTreeSet<Interned<Phrase>> },
    Nothing,
}
```

三态设计是关键：`All` 表示「还没派生，先当作全宇宙」，`Nothing` 表示「交到空集」，`Subset` 才是真正的候选集合。`union` / `intersect` 按三态分别短路，例如 `Self::All => *self = other.clone()`、`Self::Nothing => {}`——空集吸收、全集让位，避免对未初始化集合做无意义的集合运算。

`QueryTermSubset` 里三档并列：`zero_typo_subset` / `one_typo_subset` / `two_typo_subset`，而 `QueryTerm` 里的 `one_typo: Lazy<OneTypoTerm>` 与 `two_typo: Lazy<TwoTypoTerm>` 是**惰性**的——高 typo 档位的派生只在需要时才算。

## 怎么实现的

`compute_fully_if_needed` 是惰性派生的门：

```rust
if s.max_levenshtein_distance <= 1 && s.one_typo.is_uninit() {
    assert!(s.two_typo.is_uninit());
    self.initialize_one_typo_subterm(ctx)?;
    let s = ctx.term_interner.get_mut(self);
    assert!(s.one_typo.is_init());
    s.two_typo = Lazy::Init(TwoTypoTerm::default());
} else if s.max_levenshtein_distance > 1 && s.two_typo.is_uninit() {
    self.initialize_one_and_two_typo_subterm(ctx)?;
    ...
}
```

两处 `assert!` 是不变量：低预算下绝不会先初始化 `two_typo`。等于说「预算决定算到哪一档」被编译期外的断言守着。

零 typo 档的前缀派生走**数据库前缀迭代**而不是 FST：

```rust
let words = ctx.index.word_docids.remap_data_type::<DecodeIgnore>().prefix_iter(ctx.txn, word)?;
let exact_words = ctx.index.exact_word_docids.remap_data_type::<DecodeIgnore>().prefix_iter(ctx.txn, word)?;
for eob in merge_join_by(words, exact_words, ...) { ... }
```

两个前缀迭代器用 `merge_join_by` 归并，`DecodeIgnore` 表示只要键不要值——省的正是把 posting 位图解出来的成本。命中的词插入 `prefix_of`，并且有硬上限：

```rust
if prefix_of.len() >= limits::MAX_PREFIX_COUNT {
    break;
}
```

一 typo 档改走 FST + DFA：

```rust
let dfa = build_dfa(word, 1, is_prefix);
let starts = StartsWith(Str::new(get_first(word)));
let mut stream = fst.search_with_state(Intersection(starts, &dfa)).into_stream();
while let Some((derived_word, state)) = stream.next() {
    let d = dfa.distance(state.1);
    match d.to_u8() {
        0 => (),
        1 => { one_typo_words.insert(...); if one_typo_words.len() >= limits::MAX_ONE_TYPO_COUNT { break; } }
        _ => { unreachable!("One typo dfa produced multipl...") }
    }
}
```

三处设计值得分开看：

- `build_dfa` 在 `search/mod.rs`，按 typo 数选三个 `LazyLock<LevBuilder>` 之一（`LEVDIST0` / `LEVDIST1` / `LEVDIST2`），`is_prefix` 时调 `build_prefix_dfa` 而非 `build_dfa`——最后一个词按前缀匹配，正是「边打字边搜」的实现点。
- `get_first` 取词的第一个字符（按 UTF-8 边界），用来给 `StartsWith` 自动机定位 FST 的起点区间，避免全表扫。
- `Intersection(starts, &dfa)` 是**自动机求交**：前缀范围与编辑距离同时成立才继续走，`dfa.distance(state.1)` 再按实际距离分档，距离 0 的丢弃（那是原词本身），距离大于 1 的走 `unreachable!`——因为构造的自动机最大距离就是 1。

最后 `located_query_terms_from_tokens` 里有三道全局闸：`peekable = query.take(super::limits::MAX_TOKEN_COUNT)`（1000 个 token）、`parts_limit = words_limit.unwrap_or(usize::MAX)` 触顶时提前 `QueryGraph::from_query` 并返回、以及 `token.lemma().is_empty()` 跳过。`MAX_TWO_TYPOS_COUNT` 是 50，比一 typo 的 150 更紧——距离越远候选越不可信，用更小的上限压住爆炸半径。

## 关键取舍

**源码事实：** `index.rs` 里 `DEFAULT_MIN_WORD_LEN_ONE_TYPO = 5`、`DEFAULT_MIN_WORD_LEN_TWO_TYPOS = 9`；`number_of_typos_allowed` 在 `authorize_typos` 关闭、词过短、或词命中 `exact_words` 时返回 0；`limits.rs` 定义 `MAX_TOKEN_COUNT = 1_000`、`MAX_PREFIX_COUNT = 1_000`、`MAX_ONE_TYPO_COUNT = 150`、`MAX_TWO_TYPOS_COUNT = 50`；`compute_fully_if_needed` 用两处 `assert!(s.two_typo.is_uninit())` 守惰性不变量；`find_one_typo_derivations` 里距离大于 1 的分支写着 `unreachable!`。

**架构推论：** 用「字数分段」代替「按词频或按语言统计」决定 typo 预算，规则可解释、可配置、零统计依赖；代价是长短词一视同仁，专有名词与生僻词无法单独豁免（只能靠 `exact_words`）。

**架构推论：** 三态子集（`All` / `Subset` / `Nothing`）让「尚未派生」与「派生为空」在类型上分离，递归下降时不会把未初始化的集合当成空集；代价是所有集合运算都要三分支，漏一个分支就是正确的反面。

**架构推论：** 候选数硬上限（1000/150/50）把最坏情况的派生成本钉住，保证一次查询不会因为某个短前缀而雪崩；代价是命中被截断时结果依赖 FST 的遍历顺序，同样输入不同索引内容可能得到不同的候选集。

**而有一处主核明显更强：** 主核 `engine/db/` 的全文模态里没有 typo 派生这一层——`ft_index.h` 的检索语义是「只有命中至少一个 query 词才进结果」，`tokenizer.h` 把分词规则钉死后词必须精确相等；它用「不做模糊」换来了完全可解释的评分（BM25 的 df/tf/dl 都是精确量）。meilisearch 的 BM25 之外还有这层派生，召回强但「为什么这个词被算命中」只能靠 `_rankingScoreDetails` 事后观察，且截断上限让同一查询的可复现性依赖索引内容。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/milli/src/search/new/query_term/parse_query.rs` | `number_of_typos_allowed` | 按词长与精确词表决定 0/1/2 档预算 |
| `crates/milli/src/search/new/query_term/parse_query.rs` | `located_query_terms_from_tokens` | 把 token 流切成带位置的查询词 |
| `crates/milli/src/search/new/query_term/compute_derivations.rs` | `compute_fully_if_needed` | 惰性派生的门与不变量断言 |
| `crates/milli/src/search/new/query_term/compute_derivations.rs` | `find_zero_typo_prefix_derivations` | 用两库前缀迭代归并出前缀词 |
| `crates/milli/src/search/new/query_term/compute_derivations.rs` | `find_one_typo_derivations` | FST 上自动机求交派生一 typo 词 |
| `crates/milli/src/search/new/query_term/ntypo_subset.rs` | `NTypoTermSubset` | 三态候选子集与交并短路 |
| `crates/milli/src/search/mod.rs` | `build_dfa` / `LEVDIST0` / `get_first` | 三档 Levenshtein 自动机与前缀起点 |
| `crates/milli/src/search/new/limits.rs` | `MAX_PREFIX_COUNT` / `MAX_ONE_TYPO_COUNT` / `MAX_TWO_TYPOS_COUNT` | 候选数硬上限 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 文档：typo 容忍度](https://www.meilisearch.com/docs/learn/relevancy/typo_tolerance)
- [Levenshtein automata 原理](https://blog.burntsushi.net/transducers/)
- [fst：Rust 的有序自动机库](https://github.com/BurntSushi/fst)

## 与主核 / AI 的关系

主核（`engine/db/`）的全文模态选择「不派生」，meilisearch 选择「派生但有界」——这是检索系统里最根本的一次取舍分歧。

**「字数决定 typo 预算」对应主核 `bm25.h` 的 `FT_BM25_K1` / `FT_BM25_B` 钉死。** 主核注释说「钉死，不做成可配置 —— v1.3 不需要调参」；meilisearch 把预算钉成 5 与 9 两个字数阈值，同样是不调参的思路，但把它做成了设置项。

**「FST 上自动机求交」对应主核的字典二分。** 主核 `ft_segment.h` 说字典区必须连号，「读侧按连续区间二分查词」；meilisearch 用 FST 自动机在字典上做范围 + 距离的联合剪枝。前者只能精确查，后者能模糊查，代价是后者引入了遍历顺序依赖。

**「候选数硬上限」对应主核 `FT_MERGE_THRESHOLD = 8`。** 主核用段数阈值决定何时合并，把最坏代价钉在合并里；meilisearch 用候选数上限把最坏代价钉在派生里。

**「三态子集」对应主核 `ft_tomb.h` 的删除标记集合。** 主核用一份全局 doc_id 集合表达「被删」，语义单一；meilisearch 的三态表达「未定/有/无」，语义更强也更难维护。

对 agent 工程最直接的五条启示：其一，**模糊匹配的预算要能一句话解释**（字数阈值就是这种规则），否则线上调不动；其二，**默认值要集中在一处并写清依据**（5 与 9 都是显式常量）；其三，**惰性派生要配不变量断言**，`is_uninit` 的 assert 让「算错档位」在开发期就炸；其四，**候选上限要把遍历顺序的影响考虑进去**，截断即不确定性；其五，**「未初始化」与「空集」必须在类型上分开**，三态枚举是成本最低的做法。
