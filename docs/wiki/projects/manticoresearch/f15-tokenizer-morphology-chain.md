---
project: manticoresearch
feature: tokenizer-morphology-chain
title: 分词链：字段过滤、词干、中文与 ICU —— 从原文到索引词的四级预处理
page_type: feature
schema_version: 2
refs:
  - path: src/sphinx.h
    symbols: [ISphFieldFilter, FieldFilterMode_e, FieldFilterOptions_t, sphCreateRegexpFilter]
  - path: src/fieldtext.cpp
    symbols: [FilterAndStripText, PrepareFieldText, CreateIndexHtmlStripper]
  - path: src/indexsettings.h
    symbols: [Preprocessor_e, CSphIndexSettings, CSphTokenizerSettings, m_ePreprocessor, m_eJiebaMode]
  - path: src/tokenizer/tokenizer.h
    symbols: [ISphTokenizer, SetBuffer, GetToken, Setup, Clone]
  - path: src/dict/dict_base.h
    symbols: [CSphDict, GetWordID, ApplyStemmers, HasMorphology, sphCreateDictionaryCRC]
  - path: src/dict/template_dict_traits.cpp
    symbols: [TemplateDictTraits_c, ApplyStemmers, StemById]
  - path: src/dict/word_forms.h
    symbols: [CSphWordforms, ToNormalForm, m_dNormalForms]
  - path: src/cjkpreprocessor.h
    symbols: [CJKPreprocessor_c, FieldFilterCJK_c, CreateFilterCJK, CheckTokenizerCJK]
  - path: src/jieba.h
    symbols: [CheckConfigJieba, SpawnFilterJieba]
  - path: src/icu.cpp
    symbols: [sphSpawnFilterICU, sphCheckConfigICU]
  - path: src/indexer.cpp
    symbols: [sphSpawnFilterICU, SpawnFilterJieba, SetFieldFilter]
---

# 分词链：字段过滤、词干、中文与 ICU —— 从原文到索引词的四级预处理

## 先讲个场景

同一段文字 `<p>The running dogs are running</p>`，写进一张英文表时可能被切成 `the` / `run` / `dog` / `are` / `run`，写进一张开了中文预处理的表时又被按词边界重新切分，写进一张配了正则字段过滤器的表时可能连标签里的属性名都被当成词。对开发者来说，这中间发生了什么经常是个黑盒：明明是同一句原文，为什么改一个 `preprocessor` 设置就换了命中结果？为什么索引时开了 Jieba，查询时也要开同样的模式？为什么 HTML 标签不会出现在搜索词里，但 `html_index_attrs` 里声明的属性又能被搜到？这一页把「一段字段文本变成可索引词」的完整链路拆开：先是字段过滤器（正则替换、HTML 剥离、CJK 预处理）作用在原始字节上，再是分词器按配置切词与归一大小写，接着词典把词做词形归并、词干化，最后算出 WordID 写入词表。**关键在于：这是一条有严格顺序的流水线，每一级都可能改变后面看到的字节；而且中文/ICU 预处理被刻意做在「字段过滤器」这一级、用索引级开关控制，不是分词器的一个参数。** 理解了这条顺序，就能解释「为什么每一步都可能改变命中」，也能理解索引与查询必须用同一套配置这条铁律。

## 一句话职责

把字段原文依次交给 `ISphFieldFilter`（正则 / HTML stripper / `CJKPreprocessor_c`）、`ISphTokenizer`（`SetBuffer` + `GetToken` 按游标切词、大小写折叠）、`CSphDict`（`ApplyStemmers` 依次做词形归并、词干、后词形归并）与 WordID 编码，最终产出一串 `SphWordID_t`；中文分词由 `CSphIndexSettings::m_ePreprocessor`（`Preprocessor_e::ICU` / `JIEBA`）这一索引级开关决定，通过 `SpawnFilterJieba` / `sphSpawnFilterICU` 在字段过滤器层生成，而不是分词器参数。

## 机制是什么

### 流水线有四层，不是一步到位

**第一层是字段过滤器 `ISphFieldFilter`。** 它在 `src/sphinx.h` 里是一个极小的接口：`Apply(sField, iLength, dStorage, FieldFilterMode_e)` 把输入字节变换后写进 `dStorage`，`GetSettings` 回吐设置，`Clone` 支持带 `FieldFilterOptions_t` 的克隆。`FieldFilterMode_e` 有三个取值——`DOCUMENT`（索引文档字段）、`KEYWORDS`（查询关键词）、`QUERY`（查询语法本身，含字段选择器、短语与转义），这是同一个过滤器既能处理入库文本又能处理查询串的原因。过滤器可以串成链：`FieldFilterCJK_c` 内部持有 `m_pParent`（上一级过滤器）与 `m_pPreprocessor`，`CreateFilterCJK` 把两者包成一个新的过滤器——**「包装」而不是「替换」是这条链能叠加的前提**。

**第二层是 HTML 剥离。** `CreateIndexHtmlStripper` 用 `m_sHtmlIndexAttrs` 与 `m_sHtmlRemoveElements` 两项索引设置配置一个 `CSphHTMLStripper`：前者声明哪些标签属性仍要被索引，后者声明哪些元素的整体内容要丢弃。`FilterAndStripText` 把过滤器与 stripper 串起来：先 `pFilter->Apply(..., FieldFilterMode_e::DOCUMENT)`，把结果写进 `dDestText` 并翻转 `bUseOriginal`；再对 `dDestText` 补一个 `\0` 结尾、调 `pStripper->Strip`、用 `strlen` 截断结果长度。这里有个值得记的细节：`bUseOriginal` 是输入输出两用的标志——进入时表示「源文本还在 `dSourceText` 里」，一旦过滤器或 stripper 改写了文本就翻成 false，表示「有效文本已经在 `dDestText` 里」。`PrepareFieldText` 是它的薄包装：若没人改动文本，就把源原样拷进 `dPrepared`。**两个函数都住在 `lmanticore` 里，让 snippet builder 与 RT 插入路径共用同一份逻辑，避免索引与高亮各自实现一套剥离规则。**

**第三层是分词器 `ISphTokenizer`。** 它是有状态的游标：先 `SetBuffer` 交进一段字节，再反复 `GetToken` 拿下一个词，直到返回空；`Clone(ESphTokenizerClone, iTokenBytes)` 生成索引用、查询用等不同模式的副本，`SetCaseFolding` 配置大小写折叠规则，`Setup` 接收 `CSphTokenizerSettings`。大小写归一由内部的 `CSphLowercaser` 完成——这解释了「Latin 文本为什么比多字节文本快」一类问题的来源。分词器只负责「切」与「归一」，它不认识词干、也不认识中文词边界，那是上下游的活。

**第四层是词典 `CSphDict`。** `GetWordID` 把词变成 `SphWordID_t`，`ApplyStemmers` 做形态处理，`HasMorphology` 告诉上层是否需要索引精确形式，`Setup(CSphDictSettings)` 与 `sphCreateDictionaryCRC` 负责按设置建典。真正的词形顺序写在 `TemplateDictTraits_c::ApplyStemmers` 里：**先 `m_pWordforms->ToNormalForm(pWord, true, ...)` 做词形文件的前置归并，命中就直接返回；否则按 `m_tSettings.m_iMinStemmingLen` 判断词长是否够，够就依次 `StemById` 试各词干器，第一个成功就停；最后若存在后词形（`m_bHavePostMorphNF`），再做一次 `ToNormalForm(pWord, false, ...)`**。这是「词形 → 词干 → 词形」三段顺序的确切出处，也是同义词为什么在词典层生效的机制。

<figure class="wiki-viz" data-viz="manticoresearch-token-chain-flow" data-kind="flow-chart" data-title="ISphFieldFilter 到 CSphDict 的预处理链" data-steps="5"></figure>

### 中文预处理是字段过滤器，不是分词器参数

这是最容易被误解的一点。源码里 `CSphIndexSettings` 有 `m_ePreprocessor`（枚举 `Preprocessor_e`，取 `NONE` / `ICU` / `JIEBA`，默认 `NONE`）、`m_eJiebaMode`、`m_bJiebaHMM`、`m_sJiebaUserDictPath`；而 `CSphTokenizerSettings` 是另一个独立结构，只在 blend chars 等处与 CJK 预处理打交道。`CheckTokenizerCJK(CSphIndexSettings&, const CSphTokenizerSettings&, CSphString&)` 这个函数签名本身就说明了分工：**CJK 预处理的配置同时读索引设置与分词设置，但开关在索引设置里**。原因是中文没有空格，必须先把连续汉字切成带空格的分段，后续按空格切词的分词器才能工作——这个「加空格」的动作发生在字节进入分词器之前，所以它只能挂在字段过滤器层。

`CJKPreprocessor_c` 的核心循环是 `Process(buffer, length, dOut, FieldFilterMode_e)`：它调派生类的 `GetNextToken` 拿到一个个词元，再由 `AddTextChunk` 决定如何写进输出。要不要在两个词元间加空格由 `NeedAddSpace` 判定：输出为空不加；查询模式下若任一侧是特殊查询码（`!` `^` `$` `*` `=`，见 `IsSpecialQueryCode`）不加；任一侧是 blend 字符（`IsBlendChar`，靠 `m_dBlendChars` 区间表）不加；两侧都不是空白才加。**这段逻辑直接解释了为什么某些标点会让中文词粘连——它们被配成了 blend 字符。**

**Jieba 与 ICU 是两种可插拔的 `CJKPreprocessor_c` 实现。** `SpawnFilterJieba` 在编译期有 `WITH_JIEBA` 时才真正生成过滤器；否则 `CheckConfigJieba` 把 `m_ePreprocessor` 从 `JIEBA` 降级成 `NONE`，并给一条「Jieba options specified, but no Jieba support compiled; ignoring」的警告——**配置不合法不会让服务启动失败，而是降级并告警**。ICU 路径镜像：`sphCheckConfigICU` 在未编译支持时同样降级到 `NONE`，`sphSpawnFilterICU` 则把 `ICUPreprocessor_c` 交给 `CreateFilterCJK`，并把 `tTokSettings.m_sBlendChars` 传进去。两条路径最终都产出 `FieldFilterCJK_c`，所以下游分词器看不到区别。

### 它不解决什么

- **不做语义理解。** 词干化是规则化的形态归约，不是同义词扩展；同义词靠词形文件与查询期展开，不在这一步。
- **不在查询期重复索引期配置就会自动一致。** 索引开了 Jieba、查询没开，两边切词粒度不同，命中会悄悄变差；配置一致性由使用者保证。
- **不只处理文档。** `FieldFilterMode_e::KEYWORDS` 与 `QUERY` 让同一条过滤器链也作用于查询串，所以过滤规则可能改变查询语义。
- **不保证所有预处理都已编译进二进制。** Jieba 与 ICU 都是可选编译，缺失时降级为 `NONE` 并告警。
- **不把 HTML 属性原样留下。** `html_index_attrs` 声明的属性会被 stripper 保留文本、其它标签被剥离，这是 `CSphHTMLStripper` 的职责。
- **不在这里算 WordID。** 字段过滤、切词、词形归一都产出字节，WordID 由词典的 `GetWordID` 在这一级末尾算出。

### 上下游是谁

- **上游**：`src/indexer.cpp` 建索引时用 `CSphFieldFilterSettings::Setup` + `sphCreateRegexpFilter` 造正则过滤器，再依次 `sphSpawnFilterICU`、`SpawnFilterJieba` 包上中文预处理，最后 `SetFieldFilter` 挂到源与索引上；RT 路径在 `src/sphinxrt.cpp` 的合成配置里用同样的工厂函数，且 `CreateReconfigure` 会按 `bPreprocessorSame` 决定是否复用旧的过滤器链。
- **下游**：`ISphTokenizer` 的 `GetToken` 产词 → `CSphDict::GetWordID` 产 WordID → `CSphIndex` 写入词表与命中位置。
- **查询侧**：`sphinx.cpp` 里 `sphQueryExpandKeywords` 与 `TransformAotFilter` 对解析后的查询树做词形与 AOT 过滤，`GetStatelessDict` 提供无状态词典副本；`FieldFilterMode_e::KEYWORDS` / `QUERY` 让查询串也过过滤器链。

## 数据结构长什么样

### 开在索引级、不在分词器级

把配置画成两层结构会很清楚。`CSphTokenizerSettings`（`src/indexsettings.h`）管的是分词器自身：大小写折叠串、blend chars、ngram 边界等，通过 `ISphTokenizer::Setup` 生效。而 `CSphIndexSettings` 里的 `m_ePreprocessor` / `m_eJiebaMode` / `m_bJiebaHMM` / `m_sJiebaUserDictPath` 是索引级字段，决定「要不要在分词之前插一层中文预处理」。两者唯一的交叉点是 `tTokSettings.m_sBlendChars`——ICU 与 Jieba 的包装函数都读它来决定哪些字符算「粘连字符」。**为什么中文模式是索引级开关？因为它在字段过滤器层生成一条 `FieldFilterCJK_c`，而过滤器链由索引持有（`m_pFieldFilter`），不是由分词器持有。** 这条结论可以从 `RtIndex_c` 的 `m_pFieldFilter` 字段与 `SetFieldFilter` 接口直接验证。

<figure class="wiki-viz" data-viz="manticoresearch-token-settings-struct" data-kind="struct-layout" data-title="CSphTokenizerSettings 与 CSphIndexSettings 的相关字段" data-steps="1"></figure>

### 过滤器链的嵌套结构

一条典型的中文索引过滤器链从内到外是：`sphCreateRegexpFilter` 产出的正则过滤器（若有 `regexp_filter` 配置）→ `CreateFilterCJK(parent, preprocessor, blendChars, error)` 产出的 `FieldFilterCJK_c`。`FieldFilterCJK_c::Apply` 先让 `m_pPreprocessor` 处理出带空格的文本，再调 `m_pParent->Apply` 把结果跑一遍旧链——**顺序是「先 CJK 切分，再正则过滤」**，这与英文链里「先正则、再 HTML stripper」的叠加方向一致：新过滤器包住旧过滤器，调用时新层先动字节。查询时 `Clone(&tFFOptions)` 会带上 `FieldFilterOptions_t::m_eJiebaMode`，保证 Jieba 模式在查询副本里一致。

### 词形容器的哈希与两段归并

`CSphWordforms`（`src/dict/word_forms.h`）持有 `m_dNormalForms`（`CSphStoredNF` 数组，每项含 `m_sWord` 与 `m_bAfterMorphology`）、`m_hHash`（`CSphOrderedHash<int, CSphString, CSphStrHashFunc, 1048576>` 大哈希表）、`m_uTokenizerFNV`（装载时记下的分词器哈希，用来确认词形文件与分词器版本匹配）、`m_bHavePostMorphNF` 与多词形式容器 `m_pMultiWordforms`（`CSphMultiformContainer`，把「多个词 → 一个词组」的映射也纳入同一份文件）。`ToNormalForm(pWord, bBefore, bOnlyCheck)` 按 `bBefore` 选前态或后态表——这正是 `ApplyStemmers` 里两次调用的参数来源；`m_dFiles` 保存原始文件路径，`IsEqual` 用它判断词形文件是否变化，从而决定热重配时能否复用旧词典。把 `CSphDict` 到 `CSphWordforms` 的归并画成关系图，能看清「变体 → 规范词」的边都落在词典层，查询期 `TransformAotFilter` 也读同一份 `GetWordforms()`，所以同义词在索引与查询两侧都能生效。

### Jieba 开与关的切词差异

同样是「中文分词很有意思」，Jieba 关时整句汉字连成一段、按空格切词只能得到一个超长词（或按 ngram 配置切出固定长度的片段）；Jieba 开时 `CJKPreprocessor_c` 插入空格，分词器按词边界切出「中文 / 分词 / 很 / 有意思」。`NeedAddSpace` 的四个抑制条件进一步说明：查询串里的 `!`、`^`、`$`、`*` 等特殊码旁不插空格，blend 字符旁不插空格，所以像 `keyword^2` 这样的权重语法不会被中文预处理拆散。**这条差异就是「中文查询为什么必须配置 preprocessor」的直接答案：索引期与查询期必须产出同一组词边界，否则 WordID 对不上。**

<figure class="wiki-viz" data-viz="manticoresearch-token-jieba-state" data-kind="state-diff" data-title="Jieba 模式开与关时同一句中文的切词" data-steps="3"></figure>

## 怎么实现的

### 第一步：建索引时组装过滤器链

`src/indexer.cpp` 的建索引路径先取 `CSphFieldFilterSettings`，若 `Setup` 成功就 `sphCreateRegexpFilter` 造正则过滤器；紧接着两次包装：`sphSpawnFilterICU(pFieldFilter, tSettings, tTokSettings, ...)` 与 `SpawnFilterJieba(pFieldFilter, tSettings, tTokSettings, ...)`。这两个函数的语义都是「若设置匹配就包一层、否则原样返回」，所以对一张英文表，两次调用都直接返回 true、链保持原样；对一张 ICU 表，前者把 `ICUPreprocessor_c` 交给 `CreateFilterCJK`；对一张 Jieba 表，后者生成 Jieba 预处理器。任一工厂返回错误就 `sphDie` 终止建索引——**离线建索引是「配置错了就别建」的严格模式**。链造好后 `pSource->SetFieldFilter(pFieldFilter->Clone())` 给每个数据源一份副本，`pIndex->SetFieldFilter(std::move(pFieldFilter))` 把主链交给索引。

### 第二步：RT 表的合成配置与热重配

RT 路径在 `src/sphinxrt.cpp` 里走同一批工厂函数，但多了重配分支。`CreateReconfigure` 比较新旧设置：`bReFilterSame` 与 `bPreprocessorSame` 都为真且 tokenizer 哈希没变时，直接 `pFieldFilter->Clone()` 复用旧链；否则重建——若 `m_tFieldFilter.m_dRegexps` 非空就 `sphCreateRegexpFilter`，再按 `m_ePreprocessor` 走 Jieba 或 ICU 分支。这里有个源码注释值得记：**「Preserve its field-filter chain for unrelated changes, rebuilding the full chain only when another filter input changed」**——重配一个无关设置（比如改 ranker）不该把中文预处理链也拆掉重建。这也解释了 f09 那页讲过的 FNV 校验为什么要覆盖 tokenizer 与 dict 的哈希：`uTokHash` / `uDictHash` 变了自己会触发重建，没变就能省下这份工作。

### 第三步：编译期缺失时的降级

`src/jieba.h` 用 `#if WITH_JIEBA` 把实现与空实现分成两段。编译了 Jieba 时，`CheckConfigJieba` 校验设置、`StrToJiebaMode` 解析模式、`SpawnFilterJieba` 生成过滤器；没编译时，三个函数变成 inline 空壳：`CheckConfigJieba` 看到 `m_ePreprocessor == JIEBA` 就把它改成 `NONE`、写一条「no Jieba support compiled; ignoring」警告并返回 false，`SpawnFilterJieba` 直接返回 true 不动链。**返回 false 在这里不是致命错误**——调用方把它当「配置被降级」的信号，索引照常建，只是没有中文分词效果。ICU 侧 `icu.cpp` 同样是 `#if` 双实现：没编译支持时 `sphCheckConfigICU` 把 `ICU` 降级成 `NONE`，`sphSpawnFilterICU` 直接返回 true。对运维的启示是：**配了 Jieba/ICU 却没生效时，先看启动告警，不要先怀疑查询语法。**

### 第四步：字段文本的实际变换

`PrepareFieldText` 把原始字段字节交给 `FilterAndStripText`。后者维护 `bUseOriginal`：若过滤器返回非零（`iGot`），就把 `dDestText` 裁到 `iGot`、标记 `bFilterApplied=true`、`bUseOriginal=false`，下一段处理就知道有效文本已经在目标缓冲里。若有 stripper，则在 `bUseOriginal` 仍为真时先把源拷进 `dDestText` 并翻转标志，然后补 `\0`、调 `Strip`、用 `strlen` 重新算长度——**`strlen` 截断意味着 stripper 是按 C 字符串工作的，文本中嵌入的 `\0` 会截断后续内容**。RT 插入路径的 `RtAccum_t::FetchEmbeddingsSrc` / `ConcatFromFields` 也调 `PrepareFieldText`，让向量模型看到的文本与索引词看到的文本一致；这正是「同一份字段过滤逻辑被索引与向量两条路径共用」的落点。

### 第五步：分词器的游标协议

过滤后的文本进入 `ISphTokenizer`。调用方 `SetBuffer(text, len)` 后反复 `GetToken()`：每次返回一个指向内部缓冲的词指针，直到为空。这是有状态协议——`GetLastTokenLen`、`GetBoundary`、`GetTokenStart` / `GetTokenEnd` / `GetBufferPtr` 都描述「上一个词」的状态，所以调用方必须在两次 `GetToken` 之间取完这些信息。索引用与查询用是不同克隆模式（`Clone(ESphTokenizerClone, iTokenBytes)`），`ESphTokenizerClone` 的取值决定大小写折叠策略；`SetFilterSchema` / `SetFilterOptions` / `BeginField` 是给 token filter 插件的钩子。**中文预处理不改变这个协议**：它只是在 `SetBuffer` 之前把汉字切段加好空格，分词器依旧按空格切词——这正是它能以「字段过滤器」形态存在的原因。

### 第六步：词典里的三段词形顺序

分词器产出的词进入 `CSphDict::GetWordID`。在模板词典里，真正的形态处理在 `TemplateDictTraits_c::ApplyStemmers`：开头用 `ShouldBypassMorphology(GetDictFormat(), iTokenBytes)` 判断是否跳过（某些词典格式不做形态）；接着 `m_pWordforms->ToNormalForm(pWord, true, m_bDisableWordforms)` 查前态表，命中就 `return`，**不再做词干**；未命中才按 `m_tSettings.m_iMinStemmingLen` 检查 UTF-8 词长，够长就遍历 `m_dMorph` 逐个 `StemById`，第一个成功即停；结束前若 `m_bHavePostMorphNF` 为真，再做一次 `ToNormalForm(pWord, false, ...)` 查后态表。这段代码把「词形文件优先于词干」写死在顺序里——所以运营维护的同义词文件能覆盖词干器的结果，而后态词形又能修正词干之后的写法。`CSphWordforms::m_dNormalForms` 里的 `m_bAfterMorphology` 标记就是区分前后两态的键。

### 第七步：查询侧的对齐

查询串走的是同一条链但入口不同。`sphinx.cpp` 里解析查询树后，`sphQueryExpandKeywords(&tParsed.m_pRoot, tSettings, iExpandKeywords, bWordDict)` 按 `KWE_*` 选项扩展关键词——`ExpandKeyword` 会按设置决定是否加精确形式、前缀形式；`TransformAotFilter(tParsed.m_pRoot, tArgs.m_pDict->GetWordforms(), *tArgs.m_pSettings)` 用同一份词形容器做 AOT 过滤。字段过滤器这边，`ISphFieldFilter::Apply` 的 `FieldFilterMode_e::KEYWORDS` 与 `QUERY` 分支让查询串也过正则与 CJK 预处理；Jieba 查询克隆通过 `FieldFilterOptions_t::m_eJiebaMode` 保持模式一致。**索引期与查询期共享「词形文件 + 过滤器工厂 + 大小写折叠配置」这三样，是命中正确性的核心不变量**；其中任何一样不一致，WordID 就会对不上，表现为「明明有这个词却搜不到」。

### 第八步：多级链的组合顺序为什么重要

把四层叠起来看，顺序的必要性就显出来了。HTML stripper 必须在分词之前——否则标签名和属性名会变成词；正则过滤器必须在 stripper 之前（`FilterAndStripText` 先 filter 后 strip）——否则正则看到的是剥过的文本，匹配模式要跟着改；CJK 预处理必须在分词之前——否则汉字连成一段，分词器无从下手；词形与词干必须在 GetWordID 之前——否则每个变体会占不同的 WordID，同义词搜不全。这条顺序不是设计选择，而是由数据依赖决定的：**每一级都消费上一级的输出字节**。反过来，一旦某级配置在索引与查询之间不一致，错误会沿链传播且无法在下游修复——这也是为什么 `CheckTokenizerCJK` 同时读 `CSphIndexSettings` 与 `CSphTokenizerSettings` 来做一致性校验。

### 第九步：从原文到 WordID 的一次完整推进

一段 `<p>The running dogs</p>` 在英文表上：正则过滤器（若有）先替换目标模式；`CSphHTMLStripper` 剥掉 `<p>` 与 `</p>`，保留文本；分词器按空格切出 `The` / `running` / `dogs`，大小写折叠成 `the` / `running` / `dogs`；词典 `ApplyStemmers` 先查词形文件（未命中），再词干化成 `run` / `dog`；`GetWordID` 给出 3 个 WordID。同一段文字在 Jieba 表上：字段过滤器先由 `CJKPreprocessor_c` 处理出带空格的汉字分段（英文片段照旧），后面的词形/词干对汉字通常无形态可归约，直接按词编码。**两条路径的差异全部发生在进入分词器之前**，后面三层完全共用——这正是「预处理链」这个抽象的价值：中文支持没有侵入分词器与词典。

## 一次操作里数据怎么变

以一张配了 `preprocessor = jieba` 的表插入一行中文文档为例：

1. **组装**：建表时 `RtIndex_c` 的合成配置跑 `SpawnFilterJieba`，把 Jieba 预处理器包成 `FieldFilterCJK_c` 挂到 `m_pFieldFilter`；若未编译 Jieba 支持，`CheckConfigJieba` 已把 `m_ePreprocessor` 降级为 `NONE`。
2. **字段过滤**：`RtAccum_t::AddDocument` 路径取字段原文，`PrepareFieldText` 调 `FilterAndStripText`，`FieldFilterCJK_c::Apply` 让 `CJKPreprocessor_c` 把汉字切成带空格的词元，`NeedAddSpace` 按 blend 字符与特殊查询码决定是否插空格。
3. **切词**：过滤后的字节进 `ISphTokenizer`，`SetBuffer` 后反复 `GetToken`，得到一串词；大小写折叠由 `CSphLowercaser` 完成。
4. **形态归一**：每个词进 `CSphDict::ApplyStemmers`，先查 `CSphWordforms` 前态表，再按需 `StemById`，最后查后态表。
5. **编码**：`GetWordID` 把归一后的词变成 `SphWordID_t`，写进 RT 段的词表与命中位置。
6. **查询对齐**：用户输入同一句中文，查询克隆带 `FieldFilterOptions_t::m_eJiebaMode`，走同样的 CJK 预处理与词典归一，得到相同 WordID，命中才能对上。

贯穿这六步的不变量是：**索引与查询必须对同一段文本产出相同的词序列**。变体也很清楚：若查询端漏配 Jieba，第 2 步不会插空格，第 3 步切出的词完全不同，第 5 步的 WordID 对不上，表现为零命中；若 HTML stripper 配置不同，索引端剥掉的属性在查询端仍以词存在，命中会偏移；若词形文件在索引后更新，旧索引与新查询的词形表不一致，需要重建索引才能恢复。

把「索引线」与「查询线」并排看会更清楚：两条线都经过字段过滤 → 分词 → 词形归一 → WordID 这四层，唯一的区别是入口——索引线从 `PrepareFieldText` 进入、用 `FieldFilterMode_e::DOCUMENT`；查询线从解析后的查询树进入、用 `KEYWORDS` / `QUERY` 模式，并额外经过 `sphQueryExpandKeywords` 与 `TransformAotFilter`。**两条线共享同一批工厂函数与同一份词形容器，这是「配置一致则命中一致」的全部理由。** 一个运维推论也值得写下来：`m_ePreprocessor` 的变更会触发 `CreateReconfigure` 重建过滤器链（因为 `bPreprocessorSame` 为假），但已经落盘的磁盘索引仍是旧切词结果——所以改中文预处理模式后必须重建索引，热重配只影响 RT 表的新写入。

## 关键取舍

**过滤器链 vs 塞进分词器。** 把 CJK 预处理做成 `ISphFieldFilter` 的包装，代价是要维护「链的顺序」与「索引/查询配置一致」两条纪律；收益是分词器保持简单、中文支持可插拔（`WITH_JIEBA` / ICU 编译开关）、且能与正则过滤器、HTML stripper 任意叠加。

**索引级开关 vs 分词器级参数。** `m_ePreprocessor` 放在 `CSphIndexSettings`，代价是同一张表里所有字段共用一种中文模式；收益是重配逻辑可以按 `bPreprocessorSame` 精确判断要不要重建整条链，不必逐字段比对。

**词形优先于词干 vs 反之。** `ApplyStemmers` 先查词形文件再跑词干，代价是运营维护的词形表能覆盖语言学的词干规则（可能不符合语法直觉）；收益是同义词、专有名词的归一结果完全可控——这对中文人名、品牌名的搜索尤其重要。

**编译期降级 vs 运行期报错。** Jieba/ICU 缺失时降级为 `NONE` 并告警而不是启动失败，代价是「配了却没生效」的静默风险；收益是同一份配置文件能在不同编译产物上部署，不会因为可选依赖缺失而拒绝服务。

**共享字段过滤逻辑 vs 各自实现。** `FilterAndStripText` 放在公共库让 snippet 与 RT 插入共用，代价是要用 `bUseOriginal` 这种双状态标志表达「谁持有有效文本」；收益是索引词与向量输入、高亮片段看到的文本一致，不会出现「搜得到却高亮不出」的错位。

## 边界与常见误解

- **以为中文模式是分词器参数，其实它是 `CSphIndexSettings::m_ePreprocessor` 索引级开关**：在字段过滤器层生成 `FieldFilterCJK_c`。
- **以为 Jieba/ICU 是同一套实现，其实是两种 `CJKPreprocessor_c` 派生类**：分别由 `SpawnFilterJieba` / `sphSpawnFilterICU` 包装，但都产出 `FieldFilterCJK_c`。
- **以为没编译 Jieba 会启动失败，其实 `CheckConfigJieba` 把设置降级成 `NONE` 并告警**：先查启动日志再查查询语法。
- **以为词干先生效、词形后补，其实 `ApplyStemmers` 先查词形文件、命中直接 return**：词形优先于词干，之后才可能查后态词形。
- **以为同义词是查询期单独做的，其实 `CSphWordforms` 同时被索引期 `ApplyStemmers` 与查询期 `TransformAotFilter` 使用**：变体在索引与查询两侧都归到同一规范词。
- **以为 HTML 标签一定全部剥离，其实 `html_index_attrs` 声明的属性会被 `CSphHTMLStripper` 保留**：由 `m_sHtmlIndexAttrs` 配置。
- **以为过滤器只作用于入库文本，其实 `FieldFilterMode_e` 还有 KEYWORDS 与 QUERY 两态**：查询串也会过同一条链。
- **以为索引改了 preprocessor 查询就自动对齐，其实磁盘段仍是旧切词结果**：改中文模式后必须重建索引，热重配只影响 RT 新写入。
- **以为 `bUseOriginal` 只是个布尔标志，其实它表示「有效文本在源缓冲还是目标缓冲」**：过滤器或 stripper 改写后翻转，决定后续从哪读。
- **以为 stripper 处理任意二进制安全，其实 `Strip` 后靠 `strlen` 重算长度**：文本中的 `\0` 会截断后续内容。
- **以为 blend 字符只是排版细节，其实 `NeedAddSpace` 在 blend 字符旁不插空格**：它们会让中文词粘连，直接影响 WordID。
- **以为大小写折叠是词典的事，其实它是 `ISphTokenizer` 内部的 `CSphLowercaser` 做的**：`SetCaseFolding` 配置的是分词器，不是词典。

## 源码落点

字段过滤器接口与模式枚举在 `src/sphinx.h` 的 `ISphFieldFilter` / `FieldFilterMode_e` / `FieldFilterOptions_t`，正则过滤器工厂是 `sphCreateRegexpFilter`。字段文本变换在 `src/fieldtext.cpp` 的 `FilterAndStripText` / `PrepareFieldText` / `CreateIndexHtmlStripper`。配置在 `src/indexsettings.h` 的 `Preprocessor_e` / `CSphIndexSettings` / `CSphTokenizerSettings` 及字段 `m_ePreprocessor` / `m_eJiebaMode`。分词器游标协议在 `src/tokenizer/tokenizer.h` 的 `ISphTokenizer` / `SetBuffer` / `GetToken` / `Setup` / `Clone`。词典接口在 `src/dict/dict_base.h` 的 `CSphDict` / `GetWordID` / `ApplyStemmers` / `HasMorphology` / `sphCreateDictionaryCRC`，三段词形顺序在 `src/dict/template_dict_traits.cpp` 的 `TemplateDictTraits_c::ApplyStemmers` / `StemById`，词形容器在 `src/dict/word_forms.h` 的 `CSphWordforms` / `ToNormalForm` / `m_dNormalForms`。中文预处理在 `src/cjkpreprocessor.h` 的 `CJKPreprocessor_c` / `FieldFilterCJK_c` / `CreateFilterCJK` / `CheckTokenizerCJK`，Jieba 在 `src/jieba.h` 的 `CheckConfigJieba` / `SpawnFilterJieba`，ICU 在 `src/icu.cpp` 的 `sphSpawnFilterICU` / `sphCheckConfigICU`。离线组装在 `src/indexer.cpp` 的 `sphSpawnFilterICU` / `SpawnFilterJieba` / `SetFieldFilter`。

## 参考

- [Manticore 官方手册：中文分词与 Jieba](https://manual.manticoresearch.com/Indexing/Chinese_segmentation)
- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册： morphology、词形文件与词干](https://manual.manticoresearch.com/Indexing/Morphology)

## 与主核 / AI 的关系

这一页对应「可组合的预处理流水线」这一通用模式：把文本变换拆成若干可插拔的阶段，每阶段只承诺「字节进、字节出」，再用一个明确的顺序把它们串起来。Manticore 给出三条可借鉴的纪律：**换配置需要的粒度决定开关放在哪一层**（中文模式放索引级，因为重配判断按整表做）、**可选能力编译期降级并告警而不是拒绝服务**（`WITH_JIEBA` / ICU 的 `#if` 双实现）、**索引与查询共用同一批工厂与同一份数据**（过滤器工厂、`CSphWordforms` 双边共用）。对 agent 系统来说，embedding 前的文本清洗、tokenizer 配置、同义词归一都是同一形状：任何一边漏配，检索召回就会静默退化。要特别记住它的边界：**流水线的顺序由数据依赖决定，不能随意重排；而配置一致性必须由外部保证**——引擎能做的是让两边用同一批组件，而不是替你记住两边用了同一批配置。与主核 `engine/db/` 相比，后者几乎没有「文本预处理链」这一层，文本按字节或按 JSON 原样存储；Manticore 把这一层做到极致，代价是配置面更宽、更依赖使用者的纪律。
