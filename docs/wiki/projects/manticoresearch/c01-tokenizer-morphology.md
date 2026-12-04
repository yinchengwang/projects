---
project: manticoresearch
feature: tokenizer-morphology
title: 分词器、映射表与词形归并
page_type: feature
schema_version: 1
refs:
  - path: src/tokenizer/tokenizer.h
    symbols: [ISphTokenizer, ESphTokenizerClone, GetToken, SetCaseFolding, SPH_CLONE_QUERY]
  - path: src/tokenizer/lowercaser.h
    symbols: [CSphLowercaser, CHARS_COUNT, CHUNK_BITS, ToLower, AddRemaps]
  - path: src/dict/dict_base.h
    symbols: [CSphDict, GetWordID, HasMorphology, ApplyStemmers, sphCreateDictionaryCRC]
  - path: src/dict/stem/sphinxstem.h
    symbols: [stem_en, AotMorphologyId_e, sphParseAotMorphology, sphAotLemmatize, sphAotTransformFilter]
  - path: src/dict/word_forms.h
    symbols: [CSphWordforms, CSphStoredNF, m_dNormalForms]
---
## 一句话职责

文本进索引之前要过三道工序：切词、折叠大小写、把词折回原形；本页讲这三道工序各自的数据结构与调用顺序，以及为什么它们的顺序被写死。

## 机制是什么

**分词器在 Manticore 里不是一个函数而是一个有状态的游标对象。** `ISphTokenizer` 的协议是：`SetBuffer( buf, len )` 设定这一次要处理的字节区间，然后反复 `GetToken()` 取下一个词元，直到返回空。围绕这个游标挂着一大票布尔状态：`GetBoundary()`（词元前是否有边界字符）、`WasTokenSpecial()`、`WasTokenSynonym()`、`TokenIsBlended()` / `TokenIsBlendedPart()` / `TokenIsBlendedHead()`（混合字符处理）、`GetOvershortCount()`（这个词之前被跳过的过短词数）。**这些状态不是装饰：短语查询要靠边界与位置，混合字符要拆成多个词元但共享位置，过短词要计数以维持位置编号连续。**

**克隆模式是一个 9 值的枚举。** `ESphTokenizerClone` 的取值不是「索引/查询」两档，而是更细：`SPH_CLONE_INDEX`、`SPH_CLONE_QUERY`、`SPH_CLONE_QUERY_WILD_EXACT_JSON`、`SPH_CLONE_QUERY_WILD_EXACT`、`SPH_CLONE_QUERY_WILD_JSON`、`SPH_CLONE_QUERY_WILD`、`SPH_CLONE_QUERY_EXACT_JSON`、`SPH_CLONE_QUERY_EXACT`、`SPH_CLONE_QUERY_`、`SPH_CLONE`。**每一档的差别在于「把哪些字符当特殊字符」**：通配模式要让 `*?%` 保持特殊，精确模式要把它们当普通字符，JSON 模式还要额外保护 `=`、`(`、`)` 等结构化字符。这解释了 `CSphLowercaser` 为什么会有一整排 `LOWERCASE_CLONE` 宏生成的缓存克隆。

**大小写折叠是一张分块稀疏表。** `CSphLowercaser` 声明 `CHARS_COUNT = 0x30000`（196608 个码位）、`CHUNK_BITS = 8`、`CHUNK_SIZE = 0x100`、`CHUNK_COUNT = 0x300`，数据本体是 `CSphFixedVector<DWORD> m_dData` 加一个 `DWORD* m_pChunk[CHUNK_COUNT]` 指针数组。**稀疏的含义很直接：没被 remap 过的码位所在的块根本不分配**，`m_pChunk[code>>8]` 为空就说明这一整块 256 个码位全是恒等映射。`ToLower( iCode )` 的内联实现只有五行：越界直接返回原码位、块为空返回 0（表示「这个词元到此结束」）、否则返回块内偏移的值。

**折叠表有好几份缓存克隆，按用途分。** `LOWERCASE_CLONE( name )` 宏生成「一个 generation 计数 + 一个 `LowercaserRefcountedConstPtr` 缓存 + 一个 `Up##name##Clone()` 惰性重建函数」。源码注释把每份克隆的差异写得很清楚：`Query` 模式只管 `\\`；`QueryWildExactJson` 管 `*?%` 与特殊字符 `=`；`QueryWildExact` 管 `*?%` 与 `\\=()|-!@~"/^$<`；`QueryWildJson` 只管 `*?%`；`QueryWild` 管 `*?%` 与 `()|-!@~"/^$<`。**这是「同一份映射数据的多个视图」，用 generation 号保证任何一次 `AddRemaps` 之后缓存自动失效。**

**词元变成词 ID 靠词典。** `CSphDict` 的抽象接口有两套 `GetWordID`：文本版 `GetWordID( BYTE* pWord )`（**允许就地改写词元**，注释明确说「modified word may become bigger than the original one」，所以调用方必须准备 `3*SPH_MAX_WORD_LEN+4` 的缓冲），二进制版 `GetWordID( const BYTE*, int, bool )`（只用于前缀/中缀索引，**不得改写**）。另有两个变体：`GetWordIDWithMarkers` 接受已带 `MAGIC_WORD_HEAD` 的词并追加 `MAGIC_WORD_TAIL`，`GetWordIDNonStemmed` 跳过词干但会处理已经带标记的词。

**词干的施加顺序被固定在 `ApplyStemmers` 里，而且顺序是有理由的。** `TemplateDictTraits_c::ApplyStemmers` 的步骤是：先用 `strnlen` 量长度并做 `ShouldBypassMorphology` 判断（某些词典格式下形态学被绕过）；再试 wordforms（`m_pWordforms->ToNormalForm( pWord, true, ... )`，第三个参数是 `bBeforeMorphology`）——**命中就 return，不再走词干**；然后判 `m_iMinStemmingLen`（小于等于 1 就全走，否则要求码点数够）并遍历 `m_dMorph` 逐个 `StemById`，命中即 break；最后如果 wordforms 有「形态学之后」的规则（`m_bHavePostMorphNF`），再跑一次 `ToNormalForm( pWord, false, ... )`。**「词形规则 → 词干 → 词形规则」这个三段结构意味着规则文件可以声明自己在形态学前还是后生效。**

**`CSphWordforms` 同时承载词形规则与多词词形。** 它的成员里有 `m_dNormalForms`（`CSphStoredNF` 的向量，每项是一个词串加一个 `m_bAfterMorphology` 布尔）、`m_pMultiWordforms`（`CSphMultiformContainer`，处理「多词 → 单词」这类规则）、以及 `m_hHash`（`CSphOrderedHash<int, CSphString, ...>`，容量声明为 1048576）。`m_bHavePostMorphNF` 是一个提前算好的标志，让热路径不必每次扫一遍规则表。

**AOT 词形是另一条路径。** `src/dict/stem/sphinxstem.h` 里既有传统的 `stem_en`/`stem_ru_utf8`/`stem_cz`/`stem_ar_utf8`/`stem_soundex`/`stem_dmetaphone`，也有一整套 `sphAotLemmatize*` 系列。AOT 的语言用 `AotMorphologyId_e` 枚举（`RU`/`EN`/`DE`/`UK` 及各自的 `_ALL` 变体，外加 `DE_V2`/`DE_V2_ALL`），配置串由 `sphParseAotMorphology` 解析。关键差异写在注释里：**`sphAotLemmatizeRu`/`sphAotLemmatizeDe`/`sphAotLemmatize`（接受 `StrVec_t&` 的版本）「by design used in search time」并返回全部 lemma；而 `sphAotLemmatizeRuUTF8`/`sphAotLemmatizeDeUTF8`（就地改写）「by design used in indexing time」只返回单个最佳 lemma。** 索引期折成一个、查询期展开成多个，是词形系统保证召回率的通用做法。

## 怎么实现的

**第一步，UTF-8 分词器的两件私事。** `Tokenizer_UTF8_Base_c` 的构造函数接受 `bDefaultCharset` 与 `iTokenBytes`，前者为真就 `SetCaseFolding( SPHINX_DEFAULT_UTF8_TABLE, sTmp )`。`src/tokenizer/tokenizer_utf8.cpp` 里这个默认表是一行字面串：`"0..9, A..Z->a..z, _, a..z, U+410..U+42F->U+430..U+44F, U+430..U+44F, U+401->U+451, U+451"`。**注意它同时声明了「A..Z 折到 a..z」和「U+410..U+42F 折到 U+430..U+44F」（西里尔大写折小写），还有单独的 ё 处理**——说明默认字符集不是「ASCII 加 latin1」，而是带着明确俄语支持的一套 remap 规则。构造函数还把 `m_bHasBlend` 置假，因为混合字符（blended chars）是可选项。

**第二步，`SetBuffer` 是全状态重置。** 它断言长度非负，设 `m_pBuffer`/`m_pBufferMax`/`m_pCur`，把 `m_pTokenStart`/`m_pTokenEnd`/`m_pBlendStart`/`m_pBlendEnd` 全部置空，`ResetAccum()`，再清 `m_iOvershortCount`/`m_bBoundary`/`m_bTokenBoundary`/`m_bBlended`/`m_bBlendedPart`。**「每换一次缓冲就全部归零」是这套游标协议能安全复用的前提**——同一个 tokenizer 实例可以被成千上万个文档反复使用，靠的就是这个彻底的重置。

**第三步，字符折叠走稀疏表的三级跳。** `CSphLowercaser::ToLower` 的内联实现是：`iCode < 0 || iCode >= MAX_CODE` 原样返回；`pChunk = m_pChunk[iCode >> CHUNK_BITS]`；`pChunk` 为空返回 0；否则 `pChunk[iCode & CHUNK_MASK]`。**`CHUNK_BITS=8`、`CHUNK_MASK=0xFF`，所以每次查表是一次数组下标 + 一次移位 + 一次掩码。** 源码头文件里还留着一大段注释对比 8/9/10 位分块的页内存占用，结论写的是「64 位下 9 位分块更优，但还需要实测」——**这是一处被诚实地留在注释里的待验证决策**。

**第四步，remap 规则的写法与检查。** `AddRemaps( dRemaps, uAddFlags, uResetFlags )` 接收 `CSphRemapRange` 向量；`AddChars( szChars, ... )` 接收字符串形式。另有一个 `CheckRemap( sError, dRemaps, sSource, bCanRemap )` 专门做「有没有别的配置引用了我即将改掉的码位」这项检查——**因为 remap 是跨索引共享的全局表，改一处可能影响别人**。

**第五步，词典的两套入口。** 文本版 `CSphDictCRC<ALGO>::GetWordID( BYTE* pWord )` 的实现：先若 `m_bStopwordsUnstemmed` 为真则用 `DoCrc` 算一次再 `FilterStopword`，过滤掉就返回 0；再判 `pWord[0] >= 0x20`（即不是以 magic 标记开头）就 `ApplyStemmers( pWord )`；然后判 `if ( !pWord[0] ) return 0;`——**注释写明「stemmer might squeeze out the word」，即词干化可能把整个词抹掉**；最后按 `m_bStopwordsUnstemmed` 决定是「不重算 CRC」还是「重算并过滤」。二进制版只有两行：`DoCrc( pWord, iLen )` 后按需 `FilterStopword`。**两套入口的差异很大，选错会得到不同的词 ID。**

**第六步，magic 标记是词 ID 的一部分。** `GetWordIDWithMarkers` 的流程是：跳过首字节施加词干、`DoCrc( pWord+1 )` 得到「不带标记的词 ID」、量长度后在末尾写 `MAGIC_WORD_TAIL` 与 `'\0'`、`FilterStopword` 通过才返回 `DoCrc( pWord )`（**带标记的 CRC**）。`GetWordIDNonStemmed` 则用 `int iOff = ( pWord[0] < ' ' );` 判断有没有前置标记，先按无标记算 CRC 做停用词过滤，再返回带标记的 CRC。**结果是「同一个词在整词查询与精确查询下得到不同的词 ID」，这正是 `=` 精确操作符的实现基础。**

**第七步，词干施加的三段顺序。** `ApplyStemmers` 的第一句是 `strnlen( pWord, SPH_LEGACY_TOKEN_BYTES+1 )`（`SPH_LEGACY_TOKEN_BYTES = SPH_MAX_WORD_LEN*3`，`SPH_MAX_WORD_LEN=42`）。`ShouldBypassMorphology( GetSettings().GetDictFormat(), iTokenBytes )` 决定是否整体跳过。然后 wordforms 前置规则；然后 `if ( m_tSettings.m_iMinStemmingLen <= 1 || sphUTF8Len( pWord ) >= m_tSettings.m_iMinStemmingLen )` 才进词干循环 `for ( int iMorph : m_dMorph ) if ( StemById( pWord, iMorph ) ) break;`——**注意是 break 而不是 continue：第一个成功的词干器就独占**。最后跑后置 wordforms 规则。

**第八步，设置指纹把形态学配置也纳进去了。** `GetSettingsFNV` 依次把 `m_pWordforms` 指针、停用词数组、`m_iMinStemmingLen`、三个标志位（是否词词典、是否过滤未词干化停用词）、`GetDictFormat()`、`m_dMorph` 数组、以及每个词干器的描述串都混进 `sphFNV64`。**这意味着「改了一个词干器」会让指纹变化，从而让 `IsSameSettings` 判出配置不同**——这是重建索引的判据。

**第九步，AOT 词形在查询期与索引期分道。** `sphAotTransformFilter( pTokenizer, pDict, bIndexExact, uLangMask )` 的注释写明它「creates token filter that returns all morphological hypotheses」并提醒「takes over wordforms from pDict, in AOT case they must be handled by the fitler」。**即：用了 AOT 之后，词形规则的处理权从词典转移到 token filter 上**，因为一个词元可能要变出多个词元，词典的单进单出接口装不下。

## 关键取舍

**源码事实：** `src/tokenizer/lowercaser.h` 的常量是 `CHARS_COUNT=0x30000`、`CHUNK_BITS=8`、`CHUNK_SIZE=1<<CHUNK_BITS`、`CHUNK_COUNT=CHARS_COUNT>>CHUNK_BITS`、`CHUNK_BYTES=CHUNK_SIZE*sizeof(DWORD)`、`CHUNK_MASK=CHUNK_SIZE-1`；`ToLower` 的实现在同文件的内联函数里，三行判据 + 一次查表。`LOWERCASE_CLONE` 宏生成 `mutable volatile int m_i##name##Gen = -1` 与 `mutable LowercaserRefcountedConstPtr m_p##name##LC`，共五个实例：`Query`、`QueryWildExactJson`、`QueryWildExact`、`QueryWildJson`、`QueryWild`。`src/dict/dict_base.h` 里 `GetWordID( BYTE* pWord )` 的注释写着「modified word may become bigger than the original one, so make sure you have enough space」并给出 `char[3*SPH_MAX_WORD_LEN+4]` 的推荐缓冲；`ISphTokenizer` 的克隆枚举是 9 个值。`src/dict/template_dict_traits.cpp` 的 `ApplyStemmers` 顺序是 wordforms 前置 → `m_iMinStemmingLen` 判据 → `for ( int iMorph : m_dMorph ) ... break` → wordforms 后置。`src/dict/stem/sphinxstem.h` 里就地版与返回 `StrVec_t` 版的注释分别写着「by design used in indexing time」与「by design used in search time」。

**架构推论：** 「分词器是有状态游标」意味着**同一个实例不能被两个文档同时使用**，所以索引期要 `CloneIndexingTokenizer()`、查询期要 `Clone( SPH_CLONE_QUERY, ... )`。`RtIndex_i` 里那条 `virtual TokenizerRefPtr_c CloneIndexingTokenizer() const = 0;` 就是为此存在的，注释还点明「instead of cloning for each AddDocument() call we could just call this method and improve batch inserts speed」。

**架构推论：** 「9 种克隆模式」本质是把「哪些字符是特殊字符」做成了编译期分档，**避免了在热路径上做字符串判断**。代价是每加一种查询语法就要加一个枚举值，且五个 lowercaser 缓存克隆要同步维护——一旦漏掉一个，某种查询模式下的通配符就会被错误折叠。

**架构推论：** 「稀疏分块表」用 `m_pChunk` 指针数组当下标缓存，把查表压到常数级，**代价是每张表固定占 `CHUNK_COUNT` 个指针（8 位分块下是 0x300 个，64 位指针即 6KB）即使只用 ASCII**。源码头文件那段 8/9/10 位对比的注释正是在权衡这笔固定开销。

**架构推论：** 「词干循环 break 而非 continue」意味着**多个词干器不是串联的**：第一个成功的说了算，后面的看不到结果。这要求配置里的人必须知道自己的词干器优先级，否则「加了俄语词干却走英语分支」这种问题很难排查。

**架构推论：** 「索引期折成一个、查询期展开成多个」是词形系统的通用做法，但**它把「召回率 vs 索引体积」的调节权交给了用户**：折得越狠索引越小，展开得越多召回越高但查询越慢。Manticore 通过 `bIndexExact` 参数让调用方选择是否额外保留精确形式。

**架构推论：** 「`GetSettingsFNV` 把形态学配置混进指纹」让「配置变了要重建索引」变成可自动判定的事，**但指纹只覆盖设置不覆盖规则文件的内容**——wordforms 文件改了内容，只要指针没变、描述串没变，指纹就不变。这可能是一个真实的坑。

**而有一处主核明显更强：「分词与形态学的行为可解释」。** 主核 `engine/db/src/modalities/ft/tokenizer.c` 把切词结果作为可观测输出（`test/unit/test_ft_tokenizer.c` 与 `test_text_len.c` 直接断言切出的词元序列），`ft_bm25.c` 的打分也建立在明确的词频口径上；Manticore 的分词器是纯拉取式游标，**除了「这个词最终变成了什么词 ID」之外没有中间观察点**，要查清「为什么搜不到」只能靠反复改配置试。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/tokenizer/tokenizer.h` | `ISphTokenizer` | 有状态分词游标接口 |
| `src/tokenizer/tokenizer.h` | `ESphTokenizerClone` | 9 种克隆模式 |
| `src/tokenizer/tokenizer.h` | `GetToken` | 取下一个词元 |
| `src/tokenizer/tokenizer.h` | `SetCaseFolding` | 设置折叠表配置 |
| `src/tokenizer/lowercaser.h` | `CSphLowercaser` | 分块稀疏折叠表 |
| `src/tokenizer/lowercaser.h` | `ToLower` | 一次移位一次掩码的查表 |
| `src/tokenizer/lowercaser.h` | `CHARS_COUNT` | 0x30000 个码位上限 |
| `src/tokenizer/lowercaser.h` | `CHUNK_BITS` | 8，分块位数 |
| `src/tokenizer/lowercaser.h` | `AddRemaps` | 批量加 remap 规则并递增 generation |
| `src/dict/dict_base.h` | `CSphDict` | 词典抽象（词元 → 词 ID） |
| `src/dict/dict_base.h` | `GetWordID` | 文本版可改写 / 二进制版只读 |
| `src/dict/dict_base.h` | `ApplyStemmers` | 词干施加入口 |
| `src/dict/dict_base.h` | `HasMorphology` | 是否配了形态学 |
| `src/dict/dict_base.h` | `sphCreateDictionaryCRC` | CRC/FNV 词典工厂 |
| `src/dict/template_dict_traits.cpp` | `ApplyStemmers` | 词形 → 词干 → 词形的三段顺序 |
| `src/dict/stem/sphinxstem.h` | `stem_en` | 英语词干器 |
| `src/dict/stem/sphinxstem.h` | `AotMorphologyId_e` | AOT 语言枚举 |
| `src/dict/stem/sphinxstem.h` | `sphParseAotMorphology` | 解析 AOT 配置串 |
| `src/dict/stem/sphinxstem.h` | `sphAotLemmatize` | 索引期就地 / 查询期展开 |
| `src/dict/stem/sphinxstem.h` | `sphAotTransformFilter` | 一词多 lemma 的 token filter |
| `src/dict/word_forms.h` | `CSphWordforms` | 词形规则容器 |
| `src/dict/word_forms.h` | `CSphStoredNF` | 一条词形规则 + 生效阶段 |
| `src/dict/word_forms.h` | `m_dNormalForms` | 规则向量 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方文档：分词与形态学](https://manual.manticoresearch.com/Creating_a_table/NLP_and_tokenization/Data_tokenization)
- [Manticore 官方文档：词形与词干](https://manual.manticoresearch.com/Creating_a_table/NLP_and_tokenization/Morphology)
- [Snowball 词干算法](https://snowballstem.org/algorithms/)

## 与主核 / AI 的关系

分词与形态学是全文检索的第一道工序，Manticore 与主核（`engine/db/`）在这一层的**抽象粒度**差别很大。

**其一，接口形态。** Manticore 用有状态的 `ISphTokenizer` 游标 + `CSphDict` 单进单出，形态学挂在词典内部；主核的 `modalities/ft/tokenizer.c` 与 `tokenizer.h` 把切词做成可独立测试的纯函数式流程，形态学由 SPI 层组合。**前者把状态放在对象里，后者把状态放在调用参数里**。

**其二，字符映射。** Manticore 用 `CSphLowercaser` 的稀疏分块 DWORD 表（每码位一个 DWORD，未用块不分配）；主核的 `modalities/ft/ft_index.c` 把折叠结果直接落进词元缓冲，没有独立的映射表对象。**前者的映射可被单独复用与检查（`CheckRemap`），后者更省内存但不可外部查询**。

**其三，一词多变。** Manticore 靠 `sphAotTransformFilter` 把「一个词元变多个」做成 token filter，绕开词典的单进单出限制；主核的 `spi/pushdown.h` 与 FT 查询层用多 term 展开表达同样的语义。**前者在切词阶段展开，后者在查询规划阶段展开**。

**其四，配置一致性。** Manticore 用 `GetSettingsFNV` 把形态学配置混成指纹，`IsSameSettings` 据此判定是否需要重建；主核的 catalog 直接把分词器配置作为表定义的一部分持久化（`catalog/catalog_write.c`）。**前者靠指纹比对，后者靠定义即状态**。

**其五，可测试性。** Manticore 有 `src/gtests_tokenizer.cpp`（1649 行）与 `gtests_uklemmatizer.cpp`（284 行）专门测分词与乌克兰语词形；主核有 `test/unit/test_ft_tokenizer.c` 与 `test_ft_index.c` 覆盖同类。**两者都用大量单测钉住行为，这是这一层唯一可靠的验证方式**。

**而有一处主核明显更强：「分词结果可以逐词元断言与回放」。** 主核的测试与 `query/exec_explain.c` 能让「这句话切成了哪几个词元、各在哪几个位置」成为可输出的事实；Manticore 的游标接口只把当前词元暴露给调用者，**中间状态（原始位置、是否被折过、是否被过短词跳过）四散在多个 `Get*` 方法里，没有一处能一次性 dump 出来**。

**对 agent 工程的 5 条启示：**

1. **有状态游标必须能彻底重置。** `SetBuffer` 把所有状态归零的写法，是可复用对象在多任务间安全传递的前提；agent 的长驻工具对象也该有这样一个「reset 到干净态」的入口。
2. **同一份数据多个视图，用 generation 号失效。** 五份 lowercaser 缓存克隆靠一个 generation 计数保证一致性，比每处各自判「要不要重建」可靠。
3. **变长改写必须显式声明缓冲要求。** `3*SPH_MAX_WORD_LEN+4` 这条契约写在接口注释里而不是靠 assert 兜，是让调用方事先准备而不是事后崩溃的正确做法。
4. **规则顺序要写进名字。** `bBeforeMorphology` / `m_bAfterMorphology` 这种命名让「这条规则在形态学前还是后」不需要查文档；agent 的流水线规则也该在字段名里带上阶段。
5. **配置指纹要覆盖到「会改变结果的一切」。** `GetSettingsFNV` 漏掉了规则文件内容，这是个真实的隐患；agent 缓存的 key 必须覆盖所有影响输出的输入，宁可多算一个哈希。
