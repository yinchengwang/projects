---
project: llama.cpp
feature: vocab-tokenizer
title: 词表与分词器
page_type: feature
schema_version: 1
refs:
  - path: src/llama-vocab.cpp
    symbols: [llama_vocab, llama_tokenize, llama_token_to_piece]
---

# 词表与分词器

## 一句话职责

把文本变成 token、把 token 变回文本——并支持六种完全不同的分词算法（SPM、BPE、WPM、UGM、RWKV、PLaMo）。

## 机制是什么

**分词器不是「一个算法」，而是「一族算法」**。**不同的模型家族用不同的分词算法，而它们的行为差异极大**。

llama.cpp 支持的类型（从 `llama_vocab_type` 枚举看）：

- **`SPM`**：**SentencePiece**（LLaMA 用）——**字节级 BPE 带字节回退**；
- **`BPE`**：**GPT-2 风格**的字节级 BPE；
- **`WPM`**：**WordPiece**（BERT 用）；
- **`UGM`**：**Unigram**（T5 用）；
- **`RWKV`**：**贪心分词**；
- **`PLAMO2` / `PLAMO3`**：**Aho-Corasick + 动态规划**。

**「字节回退（byte fallback）」是 SPM 最关键的特性**：**当一个字符没法用词表里的 token 表示时，就拆成单字节的 token**。**这保证了「任何 UTF-8 文本都能被表示」**——**这是 LLaMA 系模型能处理任意语言与任意代码的基础**。

**第二个难点是「有些分词器是有状态的」。** **SentencePiece 的 SPM 分词不是无状态的**——**它的合并决策依赖于前一步的结果**。**所以 llama.cpp 的 `llm_tokenizer_spm_session` 是「会话」**——**每次分词要新建一个会话对象**。

**这与 HF 的 `transformers` 一致**（SPM 需要维护一个「合并队列」），**但 llama.cpp 的实现更轻**。

**第三个难点是「token → 文本」不是简单查表」。** **有些 token 的字节表示是「不完整的 UTF-8 序列的一部分」**（比如一个中文字符被拆成 3 个字节 token，**每个单独看都不是合法 UTF-8**）。**所以反解码时要把相邻 token 的字节拼起来再解码**——**遇到不完整序列要等下一个**。

## 怎么实现的

**`llama_vocab` 是词表主体**，**实现在 `src/llama-vocab.cpp`（4859 行）**。

**第一个值得看的是 `naive_trie`**——**一个手写的字典树**：

```c
struct naive_trie {
    naive_trie() : has_value(false), value(0) {}
    // no recursion: a token from the GGUF can be long
    void insert(const char * key, size_t len, int32_t value = 0) {
        naive_trie * node = this;
        for (size_t i = 0; i < len; i++) {
            node = &node->children[key[i]];
        }
        node->has_value = true;
        node->value = value;
    }
    std::pair<const char *, size_t> get_longest_prefix(const char * key, size_t len, size_t offset = 0) const {
        ...
    }
    const struct naive_trie * traverse(const char c) const { ... }
    std::map<char, struct naive_trie> children;
    bool has_value;
    llama_token value;
};
```

**四个设计点**：

- **「不用递归：GGUF 里的 token 可能很长」**——**这个注释说明了一个真实的攻击面**：**一个几万个字符的 token 名，用递归插入会爆栈**。**所以是迭代实现**；
- **`children` 是 `std::map<char, naive_trie>`**——**按字符有序的映射**。**为什么用 `map` 而不是 `unordered_map`？** **因为 `map` 的节点是稳定指针**——**`&node->children[key[i]]` 拿到的指针在整个 trie 生命周期内有效**。**如果是 `unordered_map`，rehash 会让指针失效**。**这是 C++ 容器选型中的一个关键细节**；
- **`get_longest_prefix` 返回 `pair<const char*, size_t>`**——**返回「最长前缀有多长」而不是「找到的节点」**，**因为调用方要的是「消耗了多少字节」**；
- **`traverse(c)` 返回单个子节点**——**这是分词时的热路径**：**逐字符往下走**。

**「手写 trie 而不用标准库」的理由在注释里没写，但结构本身说明了**：**它要支持「最长前缀匹配」这种特定操作**，**而且要能被 C API 访问**。

**第二个是 `llm_symbol`**——**分词的中间表示**：

```c
struct llm_symbol {
    using index = int;
    index prev;
    index next;
    const char * text;
    size_t n;
};
static_assert(std::is_trivially_copyable<llm_symbol>::value, "llm_symbol is not trivially copyable");
```

**这是一个「双向链表 + 文本指针」的经典设计**：

- **`prev` / `next`**：**双向链表**——**因为 SPM 合并算法需要「在当前位置向左右扩展」**；
- **`text` + `n`**：**指向原文本的指针 + 长度**——**不拷贝文本**；
- **`static_assert(trivially_copyable)`**——**保证它能被 memcpy 放进数组**。

**「不拷贝文本」是性能关键**：**分词一个 100KB 的文档，如果每个 symbol 都拷贝一次文本，内存 churn 会很大**。

**「`text` 是 `const char *` 而非 `std::string`」**——**因为它指向调用方给的原始文本**。

**第三个是 `llm_bigram_spm`——SPM 的合并规则**：

```c
struct llm_bigram_spm {
    struct comparator {
        bool operator()(llm_bigram_spm & l, llm_bigram_spm & r) {
            return (l.score < r.score) || (l.score == r.score && l.left > l.right);
        }
    };
    using queue = std::priority_queue<llm_bigram_spm, queue_storage, comparator>;
    llm_symbol::index left;
    llm_symbol::index right;
    float score;
};
```

**「二元组 + 优先级队列」是 SentencePiece 的核心算法**：

- **每个候选合并是一个二元组（左符号 + 右符号）**；
- **按 `score` 排序**，**分数高的先合并**；
- **同分时按 `left` 排序**——**这个 tiebreak 很重要**：**它保证合并顺序是确定的**，**否则同样的文本会分出不同的 token**。

**「tiebreak 保证确定性」是一个容易被忽略但极重要的性质**——**分词必须确定性，否则前缀缓存的键会不稳定**。

**第四个是 `llm_tokenizer_spm_session`**——**SPM 的会话对象**：

```c
struct llm_tokenizer_spm_session {
    llm_tokenizer_spm_session(const llama_vocab & vocab) : vocab(vocab) {}

    void tokenize(const std::string & text, std::vector<llama_token> & output) {
        // split string into utf8 chars
        int index = 0;
        size_t offs = 0;
        while (offs < text.size()) {
            llm_symbol sym;
            size_t len = unicode_len_utf8(text[offs]);
            sym.text = text.c_str() + offs;
            sym.n = std::min(len, text.size() - offs);
            offs += sym.n;
            sym.prev = index - 1;
            sym.next = offs == text.size() ? -1 : index + 1;
            index++;
```

**几个细节**：

- **「先按 UTF-8 字符切分」**——**每个 symbol 是一个完整的 UTF-8 字符**（`unicode_len_utf8` 给出字节长度）；
- **`sym.n = std::min(len, text.size() - offs)`**——**边界保护**，**防止最后半个字符越界**；
- **`sym.prev = index - 1` / `sym.next = ...`**——**建立双向链表**；
- **`sym.text = text.c_str() + offs`**——**指向原文本，不拷贝**。

**「每个 symbol 是一个 UTF-8 字符」而不是「一个字节」**——**这是「字节回退」的实现基础**：**先按字符切，再对每个字符尝试在词表里找，找不到就退化成字节**。

**第五个是 `llm_bigram_bpe`**——**BPE 的合并规则**（在 7867 行处）。

**BPE 与 SPM 的核心区别**：**BPE 是「贪心地合并最高频的对」**（合并规则在词表里预先算好），**SPM 是「按 score 动态合并」**。**所以 BPE 的分词可以是完全无状态的**（只需查合并优先级表），**而 SPM 需要维护会话**。

**这解释了为什么 `llm_tokenizer_spm_session` 存在而 BPE 没有对应的 session**。

**公共 API 侧**：`llama_tokenize`（文本 → token）、`llama_token_to_piece`（token → 字节片段）。**`llama_vocab_bos` / `_eos` / `_eot` / `_fim_*` 是特殊 token 的访问器**——**FIM（fill-in-middle）是代码补全模型的特殊 token**。

## 关键取舍

**源码事实：** `llama_vocab` 实现在 `src/llama-vocab.cpp`（4859 行）；`naive_trie` 用 `std::map<char, naive_trie> children`，注释「no recursion: a token from the GGUF can be long」，提供 `insert` / `get_longest_prefix` / `traverse`。

**源码事实：** `llm_symbol` 含 `prev` / `next`（双向链表）/ `text`（`const char *`）/ `n`，并有 `static_assert(std::is_trivially_copyable<llm_symbol>::value)`。

**源码事实：** `llm_bigram_spm` 用 `std::priority_queue` + 自定义 comparator：`(l.score < r.score) || (l.score == r.score && l.left > r.right)`。

**源码事实：** `llm_tokenizer_spm_session::tokenize` 按 UTF-8 字符切分，`sym.text = text.c_str() + offs`、`sym.n = std::min(len, text.size() - offs)`、`sym.prev = index - 1`、`sym.next = offs == text.size() ? -1 : index + 1`。

**源码事实：** `llama_vocab_type` 枚举含 `NONE` / `SPM` / `BPE` / `WPM` / `UGM` / `RWKV` / `PLAMO2` / `PLAMO3` / `TEST`。

**架构推论：** 「`std::map` 而非 `unordered_map`」是**「指针稳定性优先于哈希性能」**的取舍。**trie 的节点指针必须长期有效**（`insert` 里拿到的 `node` 指针要一直用），**而 `unordered_map` 的 rehash 会失效所有指针**。**这与主核的索引结构选择是同一类问题**——**「结构里存指针」就限制了容器的选择**。

**架构推论：** 「不用递归防栈溢出」揭示了**「不可信输入的长度必须显式设限」**。**GGUF 里的 token 名理论上可以任意长**——**恶意构造的文件能让装载器崩掉**。**主核的多模态记录长度、字段名长度也该有上限**。

**架构推论：** 「tiebreak 保证分词确定性」是**「缓存键稳定性的前提」**。**如果同分合并的顺序不确定，同一文本会分出不同 token，前缀缓存就会时灵时不灵**。**这与 sglang 的「种子乘黄金比例散开」是同一类「用确定性消解歧义」的技巧**。

**架构推论：** 「SPM 有状态而 BPE 无状态」是**「算法本质的差异」**。**BPE 的合并规则是预先算好的静态表，SPM 的合并决策依赖当前文本**。**这决定了「哪种算法能缓存、分词结果能否增量计算」**。

**架构推论：** 「symbol 指向原文本不拷贝」是**「零拷贝表示」**的标准做法。**主核的多模态记录也有同样的问题**——**一段图像数据在解析后要不要拷贝**。**「解析结果引用输入缓冲区」能省一次拷贝，代价是「输入缓冲区必须比解析结果活得久」**。

**架构推论：** 「先按 UTF-8 字符切再退化到字节」是**「先试更粗的粒度，再退到最细」**的通用策略。**这与主核的「先按行读，读不满再按页读」是同一思路**。

对 agent 工程最直接的价值有五条。其一，**「分词必须确定性」**：agent 的前缀缓存依赖 token 序列稳定，**同分合并的 tiebreak 不能省**。其二，**「指针稳定性限制容器选择」**：agent 若在结构里存指针，**容器就不能用会 rehash 的**。其三，**「不可信输入要显式设长度上限」**：agent 的输入解析要防栈溢出。其四，**「零拷贝表示的代价是生命周期约束」**：agent 的解析结果引用输入时，**输入要活得更久**。其五，**「先粗后细的退化策略」**：agent 的解析可以照此分层退化。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llama-vocab.cpp` | `llama_vocab` | 词表主体 |
| `src/llama-vocab.cpp` | `llama_tokenize` | 文本 → token |
| `src/llama-vocab.cpp` | `llama_token_to_piece` | token → 字节片段 |
| `src/llama-vocab.cpp` | `naive_trie` | 手写字典树（迭代实现防栈溢出） |
| `src/llama-vocab.cpp` | `llm_symbol` | 分词中间表示（双向链表，零拷贝） |
| `src/llama-vocab.cpp` | `llm_bigram_spm` | SPM 的二元组合并规则与优先级队列 |
| `src/llama-vocab.cpp` | `llm_bigram_bpe` | BPE 的合并规则 |
| `src/llama-vocab.cpp` | `llm_tokenizer_spm` | SPM 分词器 |
| `src/llama-vocab.cpp` | `llm_tokenizer_spm_session` | SPM 的有状态会话 |
| `src/llama-vocab.cpp` | `llm_tokenizer` | 分词器基类 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：src/llama-vocab.cpp](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-vocab.cpp)
- [SentencePiece 论文（arXiv:1808.06226）](https://arxiv.org/abs/1808.06226)
- [llama.cpp 文档：分词器](https://github.com/ggml-org/llama.cpp/blob/master/docs/tokenization.md)

## 与主核 / AI 的关系

llama.cpp 的词表与分词器与主核（多模态数据库内核）在「**把一段任意字节变成可索引的离散单元**」这个问题上完全同构——**主核的多模态索引要解决的正是这件事**。

**「字节回退保证任何文本都能表示」在主核里有精确对应：「多模态的原始表示必须能无损映射到存储单元」。** **主核的图像 embedding 可能有维度不匹配的问题**——**要么重采样到固定尺寸（丢信息）、要么用变长存储 + padding**。**「宁可退化到最细粒度也不丢信息」是同一个原则**。

**「先按 UTF-8 字符切、再退化到字节」对应主核的「先按对象切、再退化到原始字节」。** **主核的一条多模态记录若是「图像 + 文本」，解析时先按模态边界切；某个模态解析失败时，退化成存原始字节**。**「两级粒度」是所有异构数据存储的标准结构**。

**「分词必须确定性」在主核里有更严格的对应：「索引键必须确定性」。** **主核的向量索引要算哈希（LSH）、倒排索引要算词项哈希**——**哈希必须是确定性的，否则同样的内容会被索引到不同的桶**。**llama.cpp 的分词 tiebreak 与主核的哈希函数是同一类要求**。

**「`std::map` 而非 `unordered_map`（指针稳定性）」在主核的索引结构里也有体现。** **PostgreSQL 的 B-tree 页内用 `ItemPointer` 而不是裸指针**——**因为页可能被移动**；**而某些内存索引（如 `rdtree`）用固定槽位而不是哈希表**。**「结构里存了指针就限制了容器选择」是通用的 C/C++ 约束**。

**「不可信输入的长度要显式设限」在主核里有非常具体的对应：SQL 字符串的长度、标识符的长度、嵌套层数。** **PostgreSQL 的 `MaxAllocSize` / `NAMEDATALEN` / 递归深度限制**——**每一个都是「防止某个输入把系统打垮」的显式上限**。**llama.cpp 的「token 名可能很长所以不用递归」是同一类防护**。

**「零拷贝表示的代价是生命周期约束」在主核里有一个著名的对应：TOAST 的指针。** **PostgreSQL 的 TOAST 指针在数据被压缩或外置后变成「指向外部 chunk 的指针」**——**读的时候才展开**。**这与 llama.cpp 的 `llm_symbol` 指向原文本是同一形态**。

**但有一处主核明显更复杂：「分词的语义与检索的语义要分开」。** **llama.cpp 的词表是「模型输入的单位」；主核的多模态除了「模型输入的单位」还要承担「检索的单位」**——**倒排索引的词项、向量索引的维度切分、LSH 的哈希带，这些全都要与「存储的单位」对齐**。**llama.cpp 只需要对齐模型，主核要同时对齐模型与检索**——**这正是主核更复杂的原因**。

**「SPM 有状态而 BPE 无状态」在主核里对应「有的模态解析有状态、有的没有」。** **图像的切分（tiling）是纯函数**（同样的图同样的切法），**但视频的时序解析可能依赖上下文**（前后帧的运动估计）。**主核的多模态解析器因此也要区分「有状态」与「无状态」**。

对 agent 工程最直接的价值有五条。其一，**「分词必须确定性」**：agent 的前缀缓存依赖 token 序列稳定，同分合并的 tiebreak 不能省。其二，**「指针稳定性限制容器选择」**：agent 若在结构里存指针，容器就不能用会 rehash 的。其三，**「不可信输入要显式设长度上限」**：agent 的输入解析要防栈溢出。其四，**「零拷贝表示的代价是生命周期约束」**：agent 的解析结果引用输入时，输入要活得更久。其五，**「模型输入单位与检索单位要对齐」**：agent 的记忆检索若按 token 切分，**切分方式必须与分词一致**。
