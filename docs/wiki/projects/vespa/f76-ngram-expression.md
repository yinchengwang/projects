---
project: vespa
feature: ngram-expression
title: NGramExpression：在字符串上打 n-gram 标注，不拆散原文
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/NGramExpression.java
    symbols: [NGramExpression, isMutating, setInputType, setOutputType, doExecute, annotateNGramsSimple, typedSpan, toString, equals, hashCode]
  - path: linguistics/src/main/java/com/yahoo/language/process/GramSplitter.java
    symbols: [GramSplitter, split, GramSplitterIterator, hasNext, next, findNext, isIndexable, tokenEnd, toExtractedList, Gram, getStart, getCodePointCount, extractFrom]
  - path: document/src/main/java/com/yahoo/document/annotation/SpanTree.java
    symbols: [SpanTree, SpanTree, spanList]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [ExecutionContext, getCurrentValue, setCurrentValue]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java
    symbols: [Expression, execute, isMutating, requiresInput, setStatementOutput]
  - path: document/src/main/java/com/yahoo/document/datatypes/StringFieldValue.java
    symbols: [StringFieldValue, setSpanTree, convertAnySimpleAnnotations, setSimpleAnnotations, wantSimpleAnnotations, getAnnotationMode, getSimpleAnnotations]
  - path: document/src/main/java/com/yahoo/document/annotation/internal/SimpleIndexingAnnotations.java
    symbols: [SimpleIndexingAnnotations, positions, terms, count, add, ensureCapacity, getFrom, getLength, getTerm]
  - path: linguistics/src/test/java/com/yahoo/language/process/GramSplitterTestCase.java
    symbols: [GramSplitterTestCase, testCornerCases, testSpaceCornerCases, testWithPunctuation, testSurrogatePairs]
  - path: linguistics/src/main/java/com/yahoo/language/simple/SimpleTokenType.java
    symbols: [SimpleTokenType, valueOf]
  - path: indexinglanguage/src/test/java/com/yahoo/vespa/indexinglanguage/expressions/NGramTestCase.java
    symbols: [NGramTestCase, testNGrams, assertSimpleSpan, assertSpan]
---

# NGramExpression：在字符串上打 n-gram 标注，不拆散原文

## 先讲个场景

用户要给一段原文建立固定的三字符片段，但这一段还要原样展示给读者，并且可能已经带有个别内部的标注。直觉做法是把字符串截成列表，再把它交给倒排索引。那样会遇到两个问题：原字段值是否已被改成分片，以及另一些程序仍按原有的编码偏移读内容时是否还对得上。

这里的做法不同。假设原文是 `ab cd`，要在同一字符串上标出 `abc` 和 `bcd`。装入当前值的新对象还是 `StringFieldValue`，`getString()` 仍然给出原文；从对象取语言学标注，才能看到片段所在的区间。它不将一个个片段塞进 Java 列表，也不另行物化多份向量。理解这一点，再看 `NGramExpression` 的分支、偏移与长度怎么算，才能把这条处理链应用到真实文本。

还有一个容易忽略的约束：原文字符串、词项标注与标注的容器不是同一样东西。语言处理器会在某些边界跳过短的剩余词，也可能遇到分隔符或独立符号；因此用户看到的“三连字”不等于开发者在代码里写一个固定步长循环就完事了。把表示的规则与切分的规则分开看，才能判断一段文字为什么在原字符串未变的同时改变了检索用的标注。

## 一句话职责

`NGramExpression` 用语言学组件提供的 `GramSplitter` 为当前字符串里的若干区间添加 n-gram `TERM` 标注，并换入克隆后的当前值。主要路径是简单索引标注，另一条是在语言学 `SpanTree` 上建立完整模式。它不改变原文，不负责字段落点，也不等于把 n-gram 写入一个集合字段。

## 机制是什么

### 连续片段位于原文里，不是在字符串外另列词语

`Gram` 不是一段独立拷贝，而是 `start` 与 `codePointCount` 两个数；`extractFrom` 才按此取原文切片。`GramSplitterIterator` 对输入持有 `UnicodeString`，沿索引边界推进，`GramSplitter.split` 返回惰性迭代器，不预先造好所有片段。构造函数里的 `input`、`n`、`i` 以及 `nextGram` 构成当前游标；语言包中 `SimpleLinguistics` 创建归一化器、转换器、检测器与共享的 `GramSplitter`，多个类可以使用它提供的语言学能力。`NGramExpression` 取得切分的实现并遍历，处理策略不单单由一个语言枚举决定。

### “复制后换入”不等于文本被改写

`doExecute` 先 `clone` 当前字符串值，再换入上下文；后续修改的是新对象的标注，而非同一对象引用。简单与完整两种分支都没有调用字符串替换方法来把原文改成一串片段。这种值流操作对原始文档值的作用，还要看执行上下文适配器是否拷贝了输入。不能因为 `clone` 而推断它一定复制全部文档；也不能把 `isMutating` 返回假当成不可变对象或不会替换当前引用。

### 同一个语言学标注槽，不追加第二棵树

完整分支的 `setSpanTree(new SpanTree(SpanTrees.LINGUISTICS))` 为该值装入语言学树。`StringFieldValue.setSpanTree` 先将已有简单标注转换成完整表示，再按树名写入映射；同名 `LINGUISTICS` 的旧树会被新对象取代，并非另起一个并行 n-gram 树保留旧语言学条目。简单分支的 `setSimpleAnnotations` 也会先清已有标注，不追加到旧集合。`wantSimpleAnnotations()` 同时检查全局开关和当前值是否为完整模式。重新打标注与累加旧标注因此是两回事。

## 数据结构长什么样

| 对象 | 能确认的布局与值 | 解释 |
|---|---|---|
| 处理状态 | `linguistics`、`gramSize` | 一个持有分词语言学依赖，一个保留片段大小；获得两者的访问器，语言依赖可能是供配置阶段使用的 null |
| 简单标注 | `SimpleIndexingAnnotations` | 处理循环收集起点、码点长度及可选词项；本地临时对象完成才装到输出值 |
| 完整标注 | `SpanTree`、`SpanList`、`Span`、`Annotation` | 语言学树名为 `SpanTrees.LINGUISTICS`，每个片段是叶子区间，带类型和词项标注 |
| 片段游标 | `GramSplitterIterator` 内的 `input`、`n`、`i`、`isFirstAfterSeparator` | `i` 是当前窗口的起点，输入以码点单位消费；不是“已经产出的片段数量” |
| 片段值 | `Gram` 的 `start` 和 `codePointCount` | 两个最终整数，一维范围，没有文本内容备份；区间取文本或比较区间依靠这两个数 |
| 简单容器的实际字段 | `SimpleIndexingAnnotations` 中 `int[] positions`、`String[] terms`、`int count` | 每个条目的一对起点和长度连续放在 `positions`，词项覆盖独立放 `terms`；空位置用 null 表示不要覆盖 |

片段范围、词项和原始文本分开存：简单模式下，词项若与切片相同，`termOverride` 为 null，表示沿用切片；若原文 `Bil` 被小写为 `bil`，存显式词项覆盖。完整模式 `termAnnotation(toLowerCase(gramString), gramString)` 不论是字形相同还是不同，都建立 `AnnotationTypes.TERM` 注解，区分仅由注解是否有值表示。`typedSpan` 添加另一个 `AnnotationTypes.TOKEN_TYPE`。它用 `TokenType.ALPHABETIC.getValue()`，即使原始片段大小写及类型需要保留，这也是该算子的类型选择，并不表示 `PUNCTUATION` 也绝不会出现在原始文本。

简单模式的起始 `positions` 容量为 32 个 int，即十六个条目；`terms` 容量为十六。当新增条目超过词项数组长度，`ensureCapacity` 将两个数组容量各扩倍，并原样复制已有区间和字符串引用，不重新切分已经保存的条目。区间在数组里是条目序号乘二的两个槽，`getFrom` 和 `getLength` 分别读其中一项；词项没有对象级 SpanTree 支撑，而是按同一条目号从字符串数组读取。其他注解类型或大段标点间隔并不能靠 null term 自动成为 TOKEN_TYPE 数据，表示目的比对象数量更根本。

**偏移与长度。** `GramSplitter` 的 `n` 是码点数，`i` 由 `UnicodeString.nextIndex` 前进码点；识别词是否结束也用码点。这与 Java UTF-16 字符下标不同，辅助代理码点不能当两个字符各占一次窗口移动。测试 `NGramTestCase` 的简单模式 `assertSimpleSpan` 直接检查 from/length，完整模式 `assertSpan` 同时遍历间隔，`testNGrams` 用原文、空白和省略号说明缺口和覆盖各不相同。实现中 `Gram.getStart()` 和 `getCodePointCount()` 是基本数值；不能将某条完整分支末尾的 gap 计算口径未经转换就当成 Java 字符长度推到其它表示上。

**用于排障的对照。** 以示例文本 `ab cd`、n=3 为明确构造的输入，图中把逻辑片段记作区间 [0,3) 和 [3,6)。此例只用来说明接口约定，不声称为源码测试用例的实测遍历值。如果两段之间的分隔符或短词让 `findNext` 跳过，游标返回的是新窗口；先前的起点不会补成片段。真实边界由语言学实现的 `CharacterClasses` 决定。

<figure class="wiki-viz" data-viz="vespa-ngram-window" data-kind="step-machine" data-title="窗口在原文游标推进：两个示例片段的区间来自相邻起点，而非全文笛卡尔组合"></figure>

## 怎么实现的

### 参数进入表达式，切分留给语言学组件

`NGramExpression` 的构造器只保存 linguistics 和 gramSize。类型核验由父类约束字符串输入与字符串输出。注释说明可为语法和构造表达式阶段传入 null，作为不执行的非执行表示，此时不能调用切分器；等实际传入可用组件再执行。`Linguistics` 的访问器按这个执行对象取得 `GramSplitter`，不同于在模型配置里写一个 `embed` 名称的绑定过程，片段长度和切分器在构造时或执行期间已经被明确指定了。

`GramSplitter.split(input, n)` 直接核验非 null 字符串与正整数 n，否则抛出参数异常，而不是返回空迭代器。它对输入持有 `UnicodeString`，在迭代时构造新的 `Gram`。因此加分片段数量和 n 的关系需附加词边界条件：在单一连续词中，正常滑动窗口数量随可用起点递增，短于 n 时通常没有完整窗口；但 `findNext` 对分隔后的首段或独立符号有处理，令结果不只以“长度减 n 加一”的通用计数式为准。类型检查能拦截不够明显的类型错用，不能替语言学组件保证 n 与任意字符组合都产生何种词形。

### 一个词里每次右移一个起点，不写重复窗口

先把 `i` 移到可索引码点：`isIndexable` 检查字母、数字、符号；遇到其它字符增加游标并设置 `isFirstAfterSeparator`。然后从当前码点取至多 n 个码点，`tokenEnd` 看该窗口：首字符是符号时长度为一，否则只看前 n 范围内直到第一个非字母数字位置的码点。如果窗口恰好达到 n，返回该起点与码点长度，且 `i` 只进一位，所以相邻起点可以重叠出不同片段。这里只从左边词起点开始截窗，不是排列或在一个字符位置对四个字符做穷举。

如果不是完整长度，以空词之后的第一个小段或单字符符号为例，即使窗口不足或长度仅一，也允许作为一个片段；之后游标的一位推进并置 `isFirstAfterSeparator=false`。一般短尾和遇到长词边界的中间短段则走“跳过该窗口”路径，把起点移到下一个可索引位置，标记已跨过分隔。正因这些判断，`n` 变大并不会总能稳定得到单一单调的准确长词片段计数；某些段落会直接掉落或被继续跳过。这也解释为什么不能把字段里所有长度 n 的子串直接理解为索引标注。

### 惰性迭代不等于清空原文，也不等于之后不会累计

`findNext` 只在需要时计算下一片段；`hasNext` 可暂存这个 `nextGram`。`next()` 先取已备值或现算，无片段则抛 `NoSuchElementException`；消费后清暂存，下一轮再寻找。迭代结束没有改写源输入，单个片段返回就够，无须一次持有与原文同阶的许多 String；不过算子执行完毕依然会把所有标注加到结果值，所以不能把“迭代器是滑动视图”泛化成“最终没有为搜索引擎词项累计状态”。

### 简单标注在马赛克片段处结束，不维护缺口

`doExecute` 当 `output.wantSimpleAnnotations()` 为真，就用 `annotateNGramsSimple`。每次迭代对 `gram.extractFrom` 得到切片，`toLowerCase` 得索引词；只在规范化改变了字符串时传 `termOverride`。循环调用 `simple.add(gram.getStart(), gram.getCodePointCount(), termOverride)`；早返回前设置到输出对象。这个方法没有遍历尚未处理的文本并创建空格或省略号 gap 标注。它通过测试中可切换的 `SimpleIndexingAnnotations.isEnabled` 走不同表示，测试分别验证不同路径，而不是证明二者词项、gap 或序列化结果逐项相同。

方法的最后把收件器装入克隆字符串值；若原本是全量标注模式，它不会在此产出完整树。条目中的词项仍是 `toLowerCase` 的结果，不受完整模式里另加的 `TOKEN_TYPE` 标注影响。原文 “Bil” 的一个片段可能只存 `bil` 作为覆盖词项，另一片段保持原文大小写且无覆盖；两者都能有原下标，区别只在索引词是否需要显式替换。用户想保留大小写时不应拿这个分支的 TERM 当作已经保留大小写的证据。

### 完整模式用间隔补齐覆盖，并用标记区分可索引片段

简单路径关闭或 `wantSimpleAnnotations` 为假时，先 `output.setSpanTree(new SpanTree(SpanTrees.LINGUISTICS)).spanList()` 得到目标集合。局部 `lastPosition` 起始零，每消费片段，如果该片段在前上次处理末尾之后，就先从缺口起点写入长度、`TOKEN_TYPE=PUNCTUATION` 的 span，再把片段本身写成 `ALPHABETIC` 并加一例词项标注。接着把 `lastPosition` 向前更新到当前片段末端。由于 `GramSplitter` 可能跳过短尾并把起点推进到不同位置，算子可以把这些未被解释成词的片段的间隔也标成非词。这里对缺口统一记标点；源码注释也指出仅需标注为非 term，不等价于对所有 Unicode 字符做严格的标点分类。

片段自身的 term 面向索引词，`typedSpan` 仍使用 alphabetic；源码这里只按这两类写入，不能把测试框架的文本分类推广为所有 Unicode 字符的严格分类。末尾若 `lastPosition` 小于 `output.toString().length()`，再补最后缺口。实际跨度收件器对区间到内部节点的处理，要由 `SpanList.span` 等下层结构决定。若后续需要从索引重建原文或按区间读取，还要看词项标注实际绑定到原文还是其派生表示；`TOKEN_TYPE=PUNCTUATION` 也不等同于该段一定没有进入任何摘要。

### 标出来之后谁来消费，查询是否调用它

这个算子写入的是值的标注，不是所有字段类型都天然支持。真正进入磁盘索引时另有字段分析；倒排词项、原始索引或区间匹配，依赖该索引及其查询模式。`NGramExpression` 保存 `gramSize` 不等于要求所有查询都使用同长度或自动对查询字符串运行同样 DSL；查询端需按所用字段及查询模式了解片段策略。搜索倒排是否真的使用索引，还取决于相关查询和检索实现。从这两个入口看，类名中的 n-gram 指索引标注构造，而非构造 n-gram 距离阈值或最近邻图。

<figure class="wiki-viz" data-viz="vespa-ngram-annotation-state" data-kind="collection-state" data-title="两种标注形态对照：简单片段数组和含空白的完整标注树"></figure>

## 一次操作里数据怎么变

以原文 `ab cd` 和注入切分器返回的重叠区间为例，数据沿着克隆后的字符串值流动，原字段内容先不动。图和以下 walkthrough 只展示一段连续词里的正常滑动分支；当文本是 `en gul` 时，用户实际读出三个片段的第一个是 `en`，并不会因窗口宽度为三就再补成 `eng`。所以操作末尾还须检查语言学输出中真实存在的起点，不能凭空从每一步抽样补全。

1. **取输入并克隆。** 上游给出字符串当前值。父类先检查输入存在；进入 `doExecute` 后克隆它并换入上下文中的当前值。此时内容长度和文本仍相同，结果对象还不包含新的词项表。
2. **选择标注容器。** `wantSimpleAnnotations()` 真时使用 `SimpleIndexingAnnotations`；否则先创建语言学 SpanTree 的根 SpanList。这个选择在迭代之前发生，算子不会先分别生两条切分轨迹再挑结果。
3. **获取第一个片段。** 切分器寻找可索引起点并计算游离窗口。满足可索引片段规则后，完整分支先为起点到词尾之间的非词跨度加标，简单分支只记片段，不创建 gap。它从词项和类型标注两路起步，不是先整体拆串再挑选输出类。
4. **切片并移动游标。** 对片段提取原文字符串。简单分支只把规范化改变的部分写入一个可选词项；完整分支写叶子 span 与 term、token 类型标注。下一次 `findNext` 从已推进的码点位置开始，不等同把上个片段从原字符串删除后重算剩余迁移动后的下标。若未到窗口下一片段，游标会跳过短词尾部，并把内部位置记成新的首段或符号入口。
5. **结束和处理空缺。** 简单分支直接返回；完整分支给尚未覆盖的尾部补标点标注。返回上下文中的字符串值有原有字面内容，简单分支的集合仅含片段，完整分支还可含 gap。真正字段增量已在输出文档中，不等于已有持久化索引文件。

再以**按同一段文字逐值看数组**为例：加入第一个未改写的片段时，`positions` 的条目对为起点和码点长度，`terms[0]` 是 null，`count` 由零变一；如果切片是小写改写，则该词项向非 null 变化。后一个相邻片段按同规则追加在 `count=1` 的位置，早先的值不被改写。若条目数到了十六再来一个，旧数组先扩大的同时拷贝之前的内容；否则只写入新槽。完整模式中的 gap 不占简单数组的 count，树容器用代码路径另外管理。

<figure class="wiki-viz" data-viz="vespa-ngram-yield-window" data-kind="curve-plot" data-title="连续长词示例下 n 增长的影响：在允许起点上，窗口数下降；短文本边界另算"></figure>

## 关键取舍

### 把原值与检索解释分开，牺牲一点对象开销

值本身继续存原文，便于摘要或后续命令直接读文字；规则与词项可以在同一对象上以标注保存，不必扩展字段类型。简单表示用平铺数对与改写字面项省去树对象，适用于已经不必从标注列表回转完整标注对象图的消费方。完整表示可表达缺口及类型信息，也便于通过区间访问原文，代价是多组注解对象。两者不是可以互相原样读取同名的 Map 和树，切换表示时要看下游的读接口或配置条件。

### 信赖语言学分词，而不是自造一条“长度 n 正则”

可索引区间依赖语言学提供的字符分类、字符和标点规则。工程可换具体语言学依赖，而算子把输出描述集中在标注而不是重实现每个语言规则。这个取舍带来兼容不同文本的优势，也意味着同一个 n 未必在不同配置中得到完全一样的位置、码点切分和数量。不能从某个模型给出的示例直接推定任何语言文字都有固定结果；只有读装进来的语言学实现，才能知道该例的 `CharacterClasses` 和归一化是否会改变窗口。

### 存储表达与查询成本不能只看一条曲线

连续普通词长度大时，窗口起点增加有限，窗口数反而随 n 增长而下降；这是生成长词 n-gram 标注的粗略计数，不是查询集完备性或总索引体积的基准。短于 n 的段可能仍有一个片段，空字符不造片段，非连续可索引段被拆开处理，重叠片段还未必得到相同词项去重；在 Venn 或查询命中场景，短 n 通常可召回更多但可能更多误命中，选择 n 仍需文本与倒排策略。页面配方中“去重集合大小严格比线性慢”的说法不是这个类能直接保证的结论，源码不把这些片段汇成去重 Set。

## 边界与常见误解

- **“输出应该变成 n-gram 数组。”** 不是；输出仍是 `StringFieldValue`，结果可找的是带范围的词项标注。把原文切出来后写成数组，应由另行选择的目标类型和映射逻辑负责。标注表也并非打过就有倒排，存进目标字段还要看字段角色及后端。
- **“先过滤重复子串节省标注。”** `annotateNGramsSimple` 是逐片段包装并送收件器，完整分支也逐片段写 span；没有以片段字符串集合去重这个步骤。相同字形多次出现一般会有多个区间，可能仍需后续词项统计，不应混同成“先去重再计数”。
- **“长度减 n 加一就可决定所有结果，n 再大一定更好。”** 只有在连续有效区间的常见数学计数假设下才适合用这个公式；真实 `GramSplitter` 会遇长词、符号、空白、尾段和句首短尾。小 n 通常会给出更密的片段，但调用方仍要验证索引本体、查询端匹配规则与日志，不能把 n 作为自动校准的全部旋钮。
- **“只是标注就会保留全部 gap 或旧语言学树。”** 代码清楚区分两格式：第一种不造 gap，第二种才把未片段覆盖的区段按`PUNCTUATION`写；更换成新语言学树也不能在没有下层数据前断言保留了原先的所有其它标注。测试特意分别验证二者而非将两者等同。
- **“浅克隆能证明原值绝无变化。”** 本算子的文本切片取法不改字符串；克隆对象、SpanTree、词项注解属于不同层。后续 analyzer、写输出或对象编解码是否进一步拷贝，要看相应路径，不能把本类的 clone 当成完整事务。`isMutating=false` 只标记返回内容和原值语义的关系，并不消除对象形态与引用变化。

## 源码落点

| 源码 | 关键证据 | 作用 |
|---|---|---|
| [NGramExpression.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/NGramExpression.java#L27-L70>) | 状态字段、字符串类型检查、简单/完整模式分支 | 数据的表示选择 |
| [NGramExpression.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/NGramExpression.java#L73-L110>) | 空白填补、区间词项、简单分支早返回 | 两种标注布局具体写入不同 |
| [GramSplitter.java](</D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/process/GramSplitter.java#L12-L46>) | 连续词字母数、滑动迭代器、非法参数的约束 | 迭代器与图计数假设 |
| [GramSplitter.java](</D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/process/GramSplitter.java#L91-L139>) | 最右窗口、尾部短段、分隔、isFirstAfterSeparator、符号处理 | 线性连续词之外的关键分岔 |
| [GramSplitter.java](</D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/process/GramSplitter.java#L160-L198>) | `Gram` 的起止与码点提取 | 片段是区间数据 |
| [NGramTestCase.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/test/java/com/yahoo/vespa/indexinglanguage/expressions/NGramTestCase.java#L72-L163>) | 原文不变、两种格式、显式词项与 gap 期望 | 本仓可核对的测试契约 |
| [SimpleLinguistics.java](</D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/simple/SimpleLinguistics.java#L29-L43>) | 共享字符表、语言能力工厂 | 边界不是独立硬编码字符常量 |
| [SpanTree.java](</D:/opensource-repos/vector/vespa/document/src/main/java/com/yahoo/document/annotation/SpanTree.java#L10-L60>) | 根列表、区间与注解树 | 完整模式的容器形态 |
| [SimpleIndexingAnnotations.java](</D:/opensource-repos/vector/vespa/document/src/main/java/com/yahoo/document/annotation/internal/SimpleIndexingAnnotations.java#L56-L110>) | 位置数组、词项数组、扩容与读槽 | 扁平化不等于去重集合 |
| [StringFieldValue.java](</D:/opensource-repos/vector/vespa/document/src/main/java/com/yahoo/document/datatypes/StringFieldValue.java#L323-L390>) | 按名树映射、简单标注模式与替换 | 更新旧标注不是追加 |
| [GramSplitterTestCase.java](</D:/opensource-repos/vector/vespa/linguistics/src/test/java/com/yahoo/language/process/GramSplitterTestCase.java#L32-L67>) | 短词保留、空白边界与连续词对照 | 图中的长词窗口公式不是全域保证 |
| [ExecutionContext.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java#L80-L85>) | setCurrentValue 只更新当前值成员 | 更新当前值与保存至文档之间的区别 |

## 参考

- [Vespa：索引语言参考](https://docs.vespa.ai/en/reference/indexing-language-reference.html)：片段算子及标注语言的位置对照。
- [Vespa：语言处理](https://docs.vespa.ai/en/linguistics.html)：语言分析、词项与查询匹配的概念背景。
- [Vespa：文本索引与标注](https://docs.vespa.ai/en/text-matching.html)：检索阶段如何使用词项与位置的背景。本文的区间、分支与行为均以本仓实现为准。

## 与主核 / AI 的关系

这个表达式提供的是字符串的可检索切分材料，不计算语言模型相似度，也不决定写出向量字段或图索引。它可与其它脚本算子串联，但只是该串中一个步骤；换语言学组件也可能改切分效果，不意味着模型训练、向量召回或在线服务被调用。向量检索若需要把词元散列成稀疏张量，仍应由后续具体表达式或字段路径建立表示；本页的 `gramSize` 只描述这里的窗口，并不自动等于张量维度、HNSW 参数或查询端召回阈值。
