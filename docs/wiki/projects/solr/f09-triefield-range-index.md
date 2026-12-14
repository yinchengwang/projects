---
project: solr
feature: triefield-range-index
title: TrieField 的数值范围索引
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/TrieField.java
    symbols: [TrieField, DEFAULT_PRECISION_STEP, precisionStepArg, precisionStep, init, getPrecisionStep, createField, createFields, getSpecializedRangeQuery, getDocValuesRangeQuery]
  - path: solr/core/src/java/org/apache/solr/legacy/LegacyNumericTokenStream.java
    symbols: [LegacyNumericTokenStream, incrementToken, reset, incShift, TOKEN_TYPE_FULL_PREC, TOKEN_TYPE_LOWER_PREC]
  - path: solr/core/src/java/org/apache/solr/legacy/LegacyNumericUtils.java
    symbols: [longToPrefixCoded, intToPrefixCoded, prefixCodedToLong, prefixCodedToInt, splitRange, splitLongRange, splitIntRange, SHIFT_START_INT, SHIFT_START_LONG]
  - path: solr/core/src/java/org/apache/solr/legacy/LegacyNumericRangeQuery.java
    symbols: [LegacyNumericRangeQuery, newIntRange, newLongRange, newFloatRange, newDoubleRange, NumericRangeTermsEnum, nextSeekTerm, accept]
  - path: solr/core/src/java/org/apache/solr/schema/NumericFieldType.java
    symbols: [NumericFieldType, getDocValuesRangeQuery]
---

# TrieField 的数值范围索引

## 先讲个场景

你在做一个商品库，价格字段要支持"200 到 500 之间"这样的区间查询。如果每个价格只作为一个精确词项存进倒排索引，范围查询就得把区间里每一个整数都查一遍——int 有 40 多亿个取值，逐个查显然不现实。TrieField 的做法是把同一个数值按多个精度写进索引：完整精度一个词项，再按 `precisionStep` 逐级削掉低位生成更粗的词项。查询"200 到 500"时，粗粒度词项可以先整块命中或整块排除，只有边界附近才需要下到细粒度层看具体值。

这就是"trie"这个名字的来历——它把数值空间组织成一棵按精度分层的树，范围在树上可以被切成少数几个子树。更准确地说：低精度词项覆盖的数值区间大，命中时能代表一大批文档；不重叠的粗节点可以整块跳过，不必逐值比较。

需要说明的是，TrieField 从 Solr 7.0 起已经标记 `@Deprecated`，官方建议改用 `PointField`。但它在老索引里仍然大量存在，而且它展示的"多精度分层 + 范围拆分"思路是理解数值索引演进的钥匙。这一页按源码把它讲清楚，同时明确指出哪些是历史机制、不要再在新项目里模仿。

<figure class="wiki-viz" data-viz="solr-triefield-precision-tree" data-kind="tree-ops" data-title="一个数值按精度递减生成多层索引项"></figure>

## 一句话职责

TrieField 把数值按多个 `precisionStep` 编码成一组前缀词项写入倒排索引，范围查询用 `LegacyNumericUtils.splitRange` 把区间拆成若干粗粒度子区间，再由 `LegacyNumericRangeQuery` 在词项枚举里跳到子区间边界，实现先粗后细的剪枝。

## 机制是什么

### 一个数值生成多个精度的词项

`LegacyNumericTokenStream.incrementToken` 每次 `incShift()` 把 shift 推进一个 `precisionStep`，`shift == 0` 时给出完整精度词项并标 `TOKEN_TYPE_FULL_PREC`，其余精度标 `TOKEN_TYPE_LOWER_PREC`，且 `positionIncrement` 设为 0。shift 小于 `valSize`（int/float 为 32，long/double/date 为 64）时持续产出词项。于是值 400 会在 shift=0、8、16、24 各留一条词项——粗层词项代表一个 256 宽的桶，细层词项精确到个位数。

### 前缀编码让词项可按字典序比较

`LegacyNumericUtils.intToPrefixCoded` / `longToPrefixCoded` 把数值翻转符号位后按 7 位一组编码，首字节写 `SHIFT_START_INT + shift` 或 `SHIFT_START_LONG + shift`。高位的 shift 排在词项前面，字典序与数值序一致。解码时 `prefixCodedToInt` / `prefixCodedToLong` 把 7 位字节拼回并左移 shift 位。这套编码是"一个词项代表一个数值区间"的物理基础。

### precisionStep 决定分层粒度

`TrieField.DEFAULT_PRECISION_STEP = 8`，`init` 读取 `precisionStep` 参数并归一化：若小于等于 0 或大于等于 64，就把 `precisionStep` 设为 `Integer.MAX_VALUE`，也就是不生成多精度词项；否则保持传入值。`getPrecisionStep()` 返回的是原始参数 `precisionStepArg`，而不是归一化后的值——这个细节在调试"为什么没分层"时很关键。

### 范围被拆成若干子区间

`LegacyNumericUtils.splitRange` 从 shift=0 开始，每轮 `shift += precisionStep`。它用 `mask = ((1 << precisionStep) - 1) << shift` 圈出当前要剥掉的位，`hasLower` / `hasUpper` 判断区间端点是否落在这个桶的内部。若端点不在桶边界，就为两端的残余部分各生成一个子区间；中间的整桶收窄后递归到下一精度。当 `shift + precisionStep >= valSize` 或发生回绕时，把剩余区间交给 `addRange` 收尾。

### 词项枚举按子区间跳转

`LegacyNumericRangeQuery.NumericRangeTermsEnum` 继承 `FilteredTermsEnum`，构造期就把拆分后的子区间边界压进 `rangeBounds` 双端队列。`nextSeekTerm` 取出下一对上下界，若当前 term 已经超过上界就跳过这个子区间，否则返回 max(term, 下界) 作为 seek 目标；`accept` 在 term 超过上界时决定是 NO_AND_SEEK 还是推进到下一区间。这就是"粗节点整块跳过"的代码形态——它跳过的是词项区间，不是文档。

<figure class="wiki-viz" data-viz="solr-triefield-prune-flow" data-kind="flow-chart" data-title="范围查询在粗层与细层之间的剪枝分支"></figure>

## 数据结构长什么样

### 字段层的精度参数

`TrieField` 持有三个相关量：`DEFAULT_PRECISION_STEP = 8` 是默认常量，`precisionStepArg` 是用户在 schema 里传入或默认的原始值，`precisionStep` 是归一化后的实际值。三者分离的意义在于：查询侧要用归一化值构造范围查询，而对外报告要用原始值，避免把"用户没配"误报成"配了 2147483647"。

### 数值类型分派

`TrieField` 通过 `NumberType` 枚举区分 INTEGER、FLOAT、LONG、DOUBLE、DATE 五种类型。`createField` 按类型构造 `LegacyIntField`、`LegacyFloatField`、`LegacyLongField`、`LegacyDoubleField`，日期按 `LegacyLongField` 存毫秒值。每种类型都给 `LegacyFieldType` 设 `setNumericPrecisionStep(precisionStep)`，把分层粒度交给 token stream。

### 五种类型对应的词项宽度

INTEGER 与 FLOAT 走 32 位 valSize，LONG、DOUBLE、DATE 走 64 位 valSize。`LegacyNumericUtils.splitIntRange` 调用 `splitRange(builder, 32, ...)`，`splitLongRange` 调用 `splitRange(builder, 64, ...)`。因此同样的 `precisionStep = 8`，int 只产出 4 层词项，long 产出 8 层。理解这一点才能判断某个字段的索引膨胀程度。

### 前缀词项的字节布局

一个前缀词项由"首字节 + 若干 7 位字节"组成。首字节编码 shift，后续字节从高位到低位每字节存 7 位有效位。`nChars = (((31 - shift) * 37) >> 8) + 1` 这种写法是用位移近似除以 7，避免除法开销。粗精度词项字节更短、覆盖的值域更宽；完整精度词项字节最长、只代表一个值。

### 子区间队列

`NumericRangeTermsEnum.rangeBounds` 是一个 `ArrayDeque<BytesRef>`，成对存放下界与上界。`nextRange` 连续 `removeFirst` 两次取出一对边界，并断言上一对的上界不大于新一对的下界——这个断言保证了区间按字典序单调前进，`nextSeekTerm` 才敢"永不回退地 seek"。

### docValues 的旁路

当字段声明了 docValues 且没有 indexed 时，`getSpecializedRangeQuery` 会走 `NumericFieldType.getDocValuesRangeQuery`，不再用多精度词项；多值且有 docValues 也走默认基于 `toInternal` 的实现。也就是说分层索引只在字段真正 indexed 时生效——`TrieField` 的类注释也明确写了 "For the fast range search to work, trie fields must be indexed"。`getDocValuesRangeQuery` 里的断言 `field.hasDocValues() && (field.getType().isPointField() || !field.multiValued())` 说明它按数值类型分别构造 `numericDocValuesRangeQuery`，浮点多值还要走专门的多值路径，与词项分层完全是两套实现。

### 编码与解码是一对逆运算

写入侧把数值按 shift 编码成前缀词项，读取侧用 `prefixCodedToInt` / `prefixCodedToLong` 反解。两者都以首字节的 shift 信息为准：编码时首字节写 `SHIFT_START_* + shift`，解码时 `getPrefixCodedLongShift` 用首字节减去 `SHIFT_START_LONG` 得到 shift，再把后续 7 位字节拼回并左移。这条对称性保证了任意精度层都能还原出该层代表的数值下界——粗层低位为零，正是"词项代表区间"的量化结果。理解这对逆运算，才能解释为什么同一数值的多层词项在字典序上相邻、却覆盖不同的值域宽度。

<figure class="wiki-viz" data-viz="solr-triefield-term-steps" data-kind="step-machine" data-title="一个数值按 shift 递增逐步生成多精度词项"></figure>

## 怎么实现的

### 第一步：schema 初始化精度

`TrieField.init` 先调父类，再从 args 里移除 `precisionStep`。没有配置时用 `DEFAULT_PRECISION_STEP = 8`。归一化规则只有一条：`precisionStep <= 0 || precisionStep >= 64` 时设为 `Integer.MAX_VALUE`。接着读 `type` 参数，支持 integer、float、long、double、date 五种，非法值抛 `SERVER_ERROR`。

### 第二步：写入时构造带精度的字段

`createField` 先看字段是否 indexed / stored / docValues，三者全关就直接返回 null 忽略。然后建 `LegacyFieldType`，设置 stored、tokenized、omitNorms、indexOptions，按 `NumberType` 设 `LegacyNumericType`，最后 `ft.setNumericPrecisionStep(precisionStep)`。这一步把精度参数装进字段类型，后续 token stream 从它读取。

### 第三步：token stream 逐层吐词项

`LegacyNumericTokenStream` 用 `numericAtt.init(value, valSize, precisionStep, -precisionStep)` 起步，`reset` 把 shift 设回 `-precisionStep`。每次 `incrementToken` 先 `clearAttributes`，再 `incShift()` 返回递增后的 shift，产出对应精度的前缀词项。因为初始 shift 是负的，前几次 `incShift` 可能仍是负值——那些词项由编码函数按 0 处理，等价于完整精度，这正是"多精度从粗到细"能收敛的原因。

### 第四步：编码函数在每一层生成词项

`longToPrefixCoded` / `intToPrefixCoded` 校验 shift 范围（0..63 / 0..31），算出 nChars，首字节写 `SHIFT_START_* + shift`，然后把 `val ^ 符号位` 右移 shift 后逐 7 位写出。粗层词项只有很少几个字节，却代表一个大区间——查询时能用一个词项命中整桶文档。

### 第五步：范围查询构造

`getSpecializedRangeQuery` 按 `NumberType` 分派，调用 `LegacyNumericRangeQuery.newIntRange` / `newFloatRange` / `newLongRange` / `newDoubleRange`，把归一化后的 `precisionStep`、解析后的边界、包含性和 `CONSTANT_SCORE_REWRITE` 传进去。日期类型先经 `DateMathParser.parseMath` 转毫秒再走 long range。若字段有 docValues 但没 indexed，则改走 `getDocValuesRangeQuery`。

### 第六步：区间拆分

`LegacyNumericUtils.splitRange` 把查询区间拆成若干 `(min, max, shift)` 三元组。每轮先算 mask 与两个 has 标志，端点落在桶内部就为两端残余各调一次 `addRange`，中间整桶收窄后进入下一轮。`addRange` 给 maxBound 补上被移走的低位，再委托 `LongRangeBuilder` / `IntRangeBuilder` 编码成前缀词项边界。这一步把"连续区间"变成"少量词项区间"。

### 第七步：词项枚举剪枝

`NumericRangeTermsEnum` 构造期把拆分边界压入队列。`nextSeekTerm` 永远不向后 seek：若 term 已超过当前子区间上界，就 `continue` 到下一对边界；否则取 max(term, 下界)。`accept` 在 term 越过上界时，若 term 还小于下一对的下界就返回 `NO_AND_SEEK`，否则推进到下一区间后重判。不重叠的粗节点因此被整块跳过，只保留真正相交的词项区间被扫描。

### 第八步：读取时反解词项

命中文档后，`TrieField.toObject` 从 `IndexableField` 取 `numericValue()` 直接返回原值；多值 docValues 走 `BytesRef` 分支，用 `prefixCodedToInt` / `prefixCodedToLong` 反解。`indexedToReadable` 同样用这些解码函数把索引词项还原成外部字符串。编码与解码成对，粗层词项解码后低位补零——这正是"低精度词项代表区间"的可观察后果。

## 一次操作里数据怎么变

跟踪 int 字段 `price` 取值 400 与查询 `[200, 500]` 的全过程，看五个量：字段配置、写入词项、查询拆分、枚举跳转、结果还原。

| 步 | 阶段 | 关键对象 | 发生的事 | 结果 |
|---|---|---|---|---|
| 0 | 配置 | `precisionStep` | 默认 8，int 的 valSize 为 32 | 产出 4 层词项 |
| 1 | 写入 | `LegacyNumericTokenStream` | shift 从 -8 递增，逐层编码 | 400 产生多个词项 |
| 2 | 查询 | `splitRange` | 区间按 mask 拆成子区间 | 得到若干边界对 |
| 3 | 枚举 | `nextSeekTerm` | 跳过上界之前的子区间 | 只读相交词项 |
| 4 | 还原 | `toObject` | 从 numericValue 取值 | 返回原始数值 |

### 第 0 步：确定分层数

`TrieField.init` 把 `precisionStep` 定为 8（默认），`createField` 按 INTEGER 选 `LegacyNumericType.INT`，valSize 为 32。shift 依次取 0、8、16、24，越过 32 后停止，所以一个 int 值最多产生 4 个有效精度词项。

### 第 1 步：写入多精度词项

`LegacyNumericTokenStream.setIntValue` 用 `numericAtt.init(value, 32, 8, -8)` 起步。每次 `incrementToken` 推进 shift，调用 `intToPrefixCoded` 生成对应层的词项。shift=0 的完整精度词项只代表 400 本身，shift=24 的粗词项代表一个跨 2^24 宽的大区间。

### 第 2 步：把查询区间拆开

查询 `[200, 500]` 经 `newIntRange` 传到 `splitIntRange`，`splitRange(builder, 32, 8, 200, 500)` 从 shift=0 开始。因为端点没有对齐到 256 的桶边界，两端残余被单独成区间，中间对齐部分进入下一精度继续拆，最终得到一小组 `(min, max, shift)` 边界对。

### 第 3 步：在词项字典里跳转

`NumericRangeTermsEnum.nextSeekTerm` 依次取边界对。若当前 term 已超过某子区间的上界，这一区间不可能命中，直接跳过；否则 seek 到下界。`accept` 在 term 越过上界时决定跳到下一区间。整桶命中的粗词项只需一次 seek，不必枚举桶内每个值。

### 第 4 步：还原命中文档的值

命中文档的数值从 `numericValue()` 直接读出；若是从前缀词项反解，则用 `prefixCodedToInt` 拼回并左移 shift 位。`toExternal` 调用 `toObject(...).toString()` 返回可读字符串。至此范围查询完成，代价与字段基数无关，主要取决于区间被拆成多少子区间。

### 再走一遍闭环

回看五步，400 这个数值先被写成四层词项，每层在词项字典里占据一个按 shift 前缀排序的位置；查询 `[200, 500]` 把区间拆成少数子区间，词项枚举只在相交的子区间里 seek；命中后文档号集合直接交给上层，值则通过 `numericValue()` 或反解函数还原。整条链路里没有一步需要枚举区间内的全部 301 个整数——这正是多精度索引相对逐值比较的核心收益，也是为什么当 `precisionStep` 被归一成 `Integer.MAX_VALUE` 时，这条收益会消失。

## 关键取舍

### 取舍一：多精度换查询速度，索引体积增大

每个数值被写成多个词项，`precisionStep` 越小分层越细、查询越快，但词项表越大。`LegacyNumericRangeQuery` 的类注释给出了近似公式与经验值，并强调最佳值只能实测得出。这是典型的以空间换时间。

### 取舍二：负 shift 起步换统一代码路径

`LegacyNumericTokenStream` 用 `-precisionStep` 起步，让前几次 `incShift` 自然产生完整精度词项，避免为 shift=0 单写分支。代价是初看代码时容易误以为会出现非法 shift——实际上编码函数把负 shift 当作 0 处理。

### 取舍三：历史机制用废弃标记而非删除

TrieField 从 7.0 起 `@Deprecated`，源码完整保留供老索引读取，同时注释明确建议改用 `PointField`。好处是升级不破坏存量数据，代价是新读者容易误以为这是推荐方案。这一页的价值有一半正是"识别历史机制"。

### 取舍四：with docValues 的范围查询另走一条路

字段有 docValues 但没 indexed 时，`getSpecializedRangeQuery` 调 `getDocValuesRangeQuery`，绕开多精度词项。好处是不侵入索引结构也能做范围过滤，代价是这条路不再享受 trie 剪枝，速度与词项分层无关。

### 取舍五：词项枚举不保证有序

`NumericRangeTermsEnum` 的注释明确说枚举顺序不保证按 `Term.compareTo`，因为子区间由 `splitRange` 生成。对 `MultiTermQuery` 而言顺序无关紧要——查询只关心匹配集合。这个取舍让拆分算法可以专注于覆盖完整区间，而不必维持全局有序。

## 边界与常见误解

**误解一：以为 TrieField 是推荐方案。** 它从 Solr 7.0 起已 `@Deprecated`，官方建议用 `PointField`。

**误解二：以为 precisionStep 能取任意值。** `init` 把小于等于 0 或大于等于 64 的值归一化成 `Integer.MAX_VALUE`，等于关闭多精度分层。

**误解三：以为 precisionStep 越大查询越快。** 相反，step 越大分层越粗、词项越少，范围查询接近逐值比较；`getPrecisionStep()` 返回的是原始参数，调试时要注意区分。

**误解四：以为不建索引也能走 trie 剪枝。** 类注释明确要求 trie fields 必须 indexed；有 docValues 但没 indexed 会走 `getDocValuesRangeQuery`，与分层无关。

**误解五：以为 int 和 long 有相同的分层数。** int/float 的 valSize 是 32，long/double/date 是 64，相同 step 下后者多一倍层。

**误解六：以为词项枚举按字典序前进。** `NumericRangeTermsEnum` 的注释明确否认这一点，`MultiTermQuery` 不在乎顺序。

**误解七：以为多值字段能用普通排序路径。** `getSortField` 对多值走 `SortedSetSelector` 分支，`getSingleValueSource` 还要求 docValues 为真，否则抛 `BAD_REQUEST`。

**误解八：以为粗层词项解码后仍是原值。** `prefixCodedToInt` / `prefixCodedToLong` 会把被移走的低位补零，粗层词项代表的是一个区间而非精确点。

**误解九：以为 docValues 范围查询也走多精度词项。** `getDocValuesRangeQuery` 按数值类型另建查询，与 `splitRange` / `LegacyNumericRangeQuery` 是两套路径。

**误解十：以为字符串字段也能用 trie 分层。** `TrieField` 只支持 INTEGER、FLOAT、LONG、DOUBLE、DATE 五种 `NumberType`，字符串字段走 `StrField` 等文本类型，没有多精度词项。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/TrieField.java` | `init` / `getSpecializedRangeQuery` | 精度参数归一化与范围查询分派 |
| `solr/core/src/java/org/apache/solr/legacy/LegacyNumericTokenStream.java` | `incrementToken` | 逐层生成多精度词项 |
| `solr/core/src/java/org/apache/solr/legacy/LegacyNumericUtils.java` | `splitRange` / `intToPrefixCoded` | 区间拆分与前缀编码 |
| `solr/core/src/java/org/apache/solr/legacy/LegacyNumericRangeQuery.java` | `NumericRangeTermsEnum` | 词项枚举的区间跳转与剪枝 |

## 参考

- [Apache Solr 官方仓库](https://github.com/apache/solr)：`TrieField`、`LegacyNumericUtils` 的源码出处。
- [Solr 数值字段文档](https://solr.apache.org/guide/solr/latest/indexing-guide/numeric-fields.html)：precisionStep 与 PointField 的官方说明。
- [Lucene PointValues 文档](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/PointValues.html)：替代 trie 的数值索引实现。

## 与主核 / AI 的关系

主核用 B+ 树表达数值区间，TrieField 用多精度词项表达同一件事。五条工程启示：

1. **一个值可以有多个粒度的表示。** 粗层用于剪枝、细层用于精确定位，这种分层思想在范围索引里反复出现。
2. **区间查询要拆成可跳转的子区间。** `splitRange` 把连续区间切成少数词项区间，比逐值枚举高效得多——任何范围查询系统都要回答"怎么把区间映射到存储结构"。
3. **历史机制的废弃要保留可读性。** TrieField 用 `@Deprecated` 加注释指明替代方案，既保住兼容又不误导新用户。
4. **参数归一化要在入口完成。** `init` 把非法 step 一次性归一成哨兵值，后续所有代码只面对"有效精度"，省去层层校验。
5. **顺序无关能简化算法。** 词项枚举不保证有序，换来了拆分算法不必维持全局顺序——先想清楚"哪些性质真的被依赖"，再决定实现约束。
