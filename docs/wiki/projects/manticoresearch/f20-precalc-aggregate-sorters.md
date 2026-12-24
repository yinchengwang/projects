---
project: manticoresearch
feature: precalc-aggregate-sorters
title: "预计算计数排序器：由索引统计建立一条单组摘要，普通 Push 不等于实时聚合"
page_type: feature
schema_version: 2
refs:
  - path: src/sorterprecalc.cpp
    symbols: [FastBaseSorter_c, FastCountDistinctSorter_c, FastCountFilterSorter_c, CreatePrecalcSorter, GetPrecalcSorterName]
  - path: src/queuecreator.h
    symbols: [PrecalculatedSorterResults_t, SphQueueSettings_t]
  - path: src/queuecreator.cpp
    symbols: [QueueCreator_c, CanCalcFastCountDistinct, CanCalcFastCountFilter, CanCalcFastCount, FetchPrecalculatedValues]
  - path: src/sortergroup.cpp
    symbols: [CreateGroupSorter]
  - path: src/sphinxsort.cpp
    symbols: [CreateSorter, ApplyImplicitCutoff]
  - path: src/sphinxsort.h
    symbols: [ISphMatchSorter, IsPrecalc, CanBeCloned, PushGrouped, Flatten]
  - path: src/daemon/search_handler.cpp
    symbols: [SphQueueSettings_t, m_fnGetCountDistinct, m_fnGetCountFilter, m_fnGetCount]
---

# 预计算计数排序器

## 先讲个场景

查询只有一个汇总结果，例如所有候选的普通计数，或一个受过滤条件限制的数量。如果计数现在已经可以由索引统计给出，就不必把每个匹配都交给组收集器重新归并。但一个 `SELECT` 里带文本条件、表达式、KNN 或分组统计的时候，并不是同一套计算规则。先查请求的资格与索引能回答的问题，再决定用哪一个排序器。

这一层不做召回，也不把所有普通排序器加速为同一个对象。`PrecalculatedSorterResults_t` 支持三种候选数，工厂依据优先级选择两个具体类之一。它们继承组排序器的接口，却只需一条已经具有最终统计值的匹配模板。普通 `Push` 的调用仍要遵守接口，但已经初始化的摘要不会把后续输入再次加到统计值上。下页讨论的其他组统计和近似计数并不随这个选择自动改变。

## 一句话职责

`QueueCreator_c` 根据查询形状和提供者回调取得候选统计，`CreatePrecalcSorter` 用 distinct、单项筛选或无筛选计数的结果构造排序器。`FastBaseSorter_c` 负责单模板的持有与输出，两个子类负责将预计算值填入相应槽位。

## 机制是什么

### 从查询形状到可用于构造的数字

<figure class="wiki-viz" data-viz="manticoresearch-f20-precalc-gate" data-kind="flow-chart" data-title="三条候选统计来自不同的前提，构造排序器前需拿到索引回答"></figure>

`FetchPrecalculatedValues` 在自身资格检查通过时才向提供者要数。以隐式单组结果、没有显式聚合、文本查询或 KNN、不受拒答的 INNER JOIN 为主要前提，`CanCalcFastCount` 处理无筛选计数，`CanCalcFastCountFilter` 处理只含一项过滤的计数，`CanCalcFastCountDistinct` 处理 distinct。各自还会核对 distinct、隐式分组和实际回调和属性。没有合适结果时三个字段仍为 −1，不能当作真实负统计。在 `SpawnQueue` 的预分组路线才把这三项送给 `CreateSorter` 与 `CreateGroupSorter`。

普通总数和不重复的对象计数是不同的汇总口径。索引二级统计里用于某项 distinct 的预计算值，不能拿字典键数或返回行数替代它。这个分支把输入分类为预结果，降低的是组比较和逐匹配计数的工作量。有无其它聚合、筛选重复次数、排序规则和开关支持仍须核对，选中哪一项不是让客户端只根据函数名向任意查询要求快速计数。

### 两个类，内部只有一个可输出模板

<figure class="wiki-viz" data-viz="manticoresearch-f20-sorter-matrix" data-kind="matrix-grid" data-title="distinct、过滤计数和 count(*) 的取值优先次序与目标字段"></figure>

`PrecalculatedSorterResults_t` 有三个初始为 −1 的整数和一个记录被统计属性的字符串。`CreatePrecalcSorter` 先看 `m_iCountDistinct`，再按顺序使用 `m_iCountFilter` 与 `m_iCount`。distinct 分支为 `FastCountDistinctSorter_c`，其余两个都经 `FastCountFilterSorter_c`。后者对无筛选分支传 `count(*)` 作描述名，而不是把无筛选数字存成另一类不同排序器。`m_tLocGroupby`、`m_tLocCount`、`m_tLocDistinct` 是结果 schema 的属性定位，逻辑上分别是固定组号、组计数和 distinct 计数。这些是字段和计数器的角色，源码里的实际对象还携带它所需的组配置与比较状态，不能用本页几个槽位名称替代整个类型布局。

`FastBaseSorter_c` 保留 `m_tData` 与 `m_bDataInitialized`，并继承 `MatchSorter_c` 和 `BaseGroupSorter_c`。模板的第一项不必等于被统计值的代表对象，因为这里主要向调用者展示的是汇总。`GetLength` 在未填时为零，填入后为一。`Finalize` 只是把它交给匹配处理器，`Flatten` 才交换到外部数组并清对象状态。这一类继承普通排序器的设置接口，保存的是一个匹配模板、固定组号和预计算统计；并非逐行维护每列分布。品牌、库存和评分是用户关心的输出主题，实际保留哪些值取决于模板、schema与结果处理。交给上层的是可按接口读取的组结果，不承诺该响应只有计算列。模板可包含初始化时复制和安装的字段，但这些字段不作为后续每组统计的实时输入；普通方法接收的其他记录也可能只用来让扫描继续，不能视作它又收集了一份名单。两者的区别很重要：这里有汇总统计的接口，却没有原始检索结果的逐条存储职责。

## 数据结构长什么样

### 一条模板带数学结果和固定组标签

<figure class="wiki-viz" data-viz="manticoresearch-f20-first-match-state" data-kind="state-diff" data-title="零模板、第一次接受与再次接受：只初始化一次组结果，保留统计槽"></figure>

`FastCountDistinctSorter_c` 另外定义 `m_iCountDistinct` 和 `m_sAttr`，`FastCountFilterSorter_c` 则定义 `m_iCount` 和 `m_sAttr`。父类的 `m_tData` 是 `CSphMatch`，有该排序器所取得 schema 中安装的普通数据、定位器以及整型统计槽。预计算数已由环境交给构造，这里是它的表示与后来写入，不是由该类自算。它在首次接受记录时仍复制原匹配中的重要输入，特别用于构造拥有当前 schema 的结果布局，确保读统计字段时槽位已存在。初始化数值和为保持结果有效而安装的输出字段同时存在，二者不能互相替代；最终给外部的数由预计算提供者负责，而模板的复制与填充是本类的工作。

统计值的来源名通过 `GetPrecalcSorterName()` 得到 `Precalc`，类在 `AddDesc` 把此名称与 `m_sAttr` 记入描述。测试工具看到的排序器类型、要解释的统计列和结果里的数值不是同一个量。distinct 与过滤计数的 m_sAttr 由提供者回调给回，若它取自别名可能有对应的重映射；不能把构造参数的初始默认值，认作后来实际填写的统计属性名。通过这个源名字可以查到计算归属；某业务列有名字，也不代表它被指定为 distinct 属性。

### 提供者返回 -1，与构造出对象是两件事

`QueueCreator::FetchPrecalculatedValues` 通过调用 `m_tSettings` 中的三个可选函数取得候选数。`CanCalcFastCountDistinct` 还要求实际 `m_bEnableFastDistinct` 及 distinct 位置有效，路线在 `SpawnQueue` 预分组时被采用。`CreatePrecalcSorter` 只做非 −1 的判断；没有回调提供值时，跳过占位值。不能把资格函数的布尔返回认作一定已经得到索引结果，也不能直接把 `Precalc` 用于普通扫描，而无需通过 `CreateGroupSorter` 的选择环节。

请求层别的函数 `DetectPrecalcSorters` 和检测类中的 `IsPrecalc` 控制一些线程与筛选器安排。`ApplyImplicitCutoff` 所有参与排序器都是预计算对象时，返回限制为一。执行器也使部分普通过滤或迭代器构建分路：若 `bAllPrecalc`，不再建立旧过滤与常规段迭代器；其余情形仍按当前条件选择路径。因此这是一份特定形状的统计能力，不是任意 JOIN、两路排序或混合多个级联阶段都自动适用，更不是所有查询能够只读一个索引计数字段。

## 怎么实现的

### 先判断什么可以计数

三个资格检查都以查询的结构和分组意图为核心。distinct 前提是隐式组、不带筛选或文本查询、不涉及 KNN 或自连接且无额外聚合；特殊排序规则搭配字符串 distinct 时会被拒。计数版本要求隐式、非 distinct、无额外聚合，并对会改变统计意义的查询条件逐项过滤。`CanCalcFastCountFilter` 要求恰有一项过滤；它与无筛选计数并非逻辑上只差多了一次加总，需要相应的统计源。没有统计资格时构造仍能选择普通组收集器，不能据优化入口不存在直接说搜索不可执行。

### 调用回调得到结果，不为每个筛选猜测数值

`SphQueueSettings_t` 的三个可选函数把某个索引或辅助工具的能力交给 `QueueCreator`。它们分别接受统计属性名、一个 `CSphFilterSettings` 或无参数，返回整数。属性和过滤作为询问域；真正值应由这些回调背后的结构按范围提供。收到 −1 表示没有可用外部数字；实际正数有哪一种统计语义由所选提供者承担。本页的排序器不需要重新检查字典或压缩页，也不负责证明统计是否正确，验证该保证就须看它的来源、配置与更新。

### 工厂直接把候选统计填写到输出位置

`CreateGroupSorter` 先调用 `CreatePrecalcSorter`，有结果就返回它。distinct 类先保存统计值，无过滤计数的同款子类则保存普通数字，描述属性用回调返回的 `m_sAttr` 或 `count(*)`。组号 1 和组计数 1 是内部单组结果的两个固定值，不要与样本统计 27 或过滤计数 19 混算。首项 `CloneMatch` 使用设置好的组器和 schema，把统计安装为可读取结果。后面调用继承的接口时没有按每个文档增加该数值。

### 第一次 Push 才形成可交付结果

两种普通 Push 与 PushGrouped 都以 `PushEx` 实现。还没初始化时，它将首匹配克隆，设组号和计数，写 distinct；有 distinct 独家分支则写计数槽。随后设模板有效并增加 `m_iTotal`。已经初始化时就直接返回 true；对于扫描和归并层来说，这允许后续的候选仍被交给余下流程，而本对象不重新累加。这样可以解释为什么不能看某次 Push 返回真就认定新输入被 unrouted 地放入一份名单。图为逻辑字段与状态，并未把内存排布、实际底层类模板尺寸或 RTT 画成固定值。

### Finalize 与 Flatten 是两个协议

<figure class="wiki-viz" data-viz="manticoresearch-f20-summary-emission" data-kind="sequence-diagram" data-title="模板的实例化、交给 MatchProcessor、换出并清空，不把它当普通候选流"></figure>

`Finalize` 在 `GetLength()` 非零时把地址交给 `tProcessor.Process`。它不要求重新从已经复用的输入流找统计对象，也没有以 Push 次数重新数。`Flatten` 则 `Swap` 到调用者的 `CSphMatch`，旧的模板位置暂时变为传来的内容，同时将 `m_iTotal` 与初始化标志清零、返回一。普通分组器可以输出若干被收集的组，预计算类从初始状态就是零或一，不是简单把所有品种都排入十个最高结果。未经 Push、再次序列化对象的组、将已清空对象再 flatten 都不是普通无重复求结果的等价用法。

### 选择该分支不等于关闭实际执行链

`CreatePrecalcSorter` 启动的是组排序器的构造，不是让整次查询省略 Web、全文或 KNN。只有资格、索引提供者及构造前提符合时所用汇总被简化，本页只读这些支持预计算的路径。`IsPrecalc` 和部分统计器既检测到某物，也没说每个实际请求都会按它的实现结束。混用普通排序器、额外过滤或需要不同的表达手段时，外层不直接把过滤或迭代器的构建当作同一类，`DetectPrecalcSorters` 亦可能影响单线程选择；要具体对照那个入口和所有 dSorters。此时一般统计能力由其它类处理，不能用这篇的 Flatten 返回一取代。

### 支持复制和合并的接口要分开理解

`FastBaseSorter_c` 的 `IsGroupby` 为真，却声明 `CanBeCloned` 返回假、`Clone` 返回空指针。`MoveTo` 有 not-supported 的断言，它不是用于正常计划中把结果分给多个副本的队列。`m_bDataInitialized` 和 `m_tData` 是对象拥有的一份摘要状态；不能把 `IsPrecalc` 为真理解成可以像普通排序器一样任意克隆或者合并，也不能从普通 `Push` 的非错误布尔确认结果已经持久化。涉及是否支持一个配置或是不是被归类为可克隆，应以接口和实际执行条件为准。

## 一次操作里数据怎么变

假设索引提供者告诉队列 distinct 数为 27，字段名为 brand，此时组号和组计数位置已准备好。构造只保存 27 和这一统计的来源名，`GetLength()` 仍为零。第一次收到一个匹配，只是从输入把普通模板复制进来并设置固定组号与组计数，再把 distinct 字段写为 27；`m_iTotal` 加一，模板已可输出。如果另外还有一个筛选计数 19，它属于另一种构造选择，不会把这份 27 改成过滤的 19；另一个对象也不会与本对象一起累加。只有最终交给同一次执行的相应统计器才会决定响应读取哪一值，不能只因为名字相近就把两值合并。

如果再收到一条普通记录，`m_bDataInitialized` 为真，走的是直接返回分支。此时外观与前态一样，结果里仍有 27 个不同值，并未因实际出现第二个 brand 而重新调用去重集合。不是因为统计能应答就能接受任意文本和动态条件，它只报告外部一并交给这一构造的统计。只有统计资格及构造无误时，才由这个具体排序器输出，并在下游按它应处的责任解释。实际响应是否选用这个对象，仍须看外层排序器和对应统计视图。

如果后来走公开的取数接口，`Finalize` 把已经形成的一条组结果交给处理者；其统计是单一结果表示，分别为各类的特定意义。`Flatten` 则从对象移出一个模板并设成未初始化，后续再次请求不能自行产生上一份值。输出一条是模板的协议，不能把这条摘要当成列表里唯一幸存的商品。只有结合随后其余投影、筛选、查询的计数及实际取数结果，才可以解释这条响应在业务中的含义。如果应用还要另作新的统计或过滤，换句话说，所使用的输入应是确定对应版本的文档，并明确是否包含了没有这一汇总思想的分片。

## 关键取舍

- **利用现成的计数，而不是再造一份独立统计。** 能省下对每项反复分组去重的想法来自已知索引摘要。前提是使用范围与时间、过滤、排序规则一致，回调须真实返回可用值。代价是有前提地过滤掉许多字面上相近的查询，不能将其提升成通用计数事实，也不是由本类证明查询的高准确度。
- **让一个类按配置携带统计，不用一个类包含所有计算。** 组号与普通计数的内部字段可相同，构造分支区分 distinct 与别的值。使用单模板接口也能沿用已有结果路径。代价是输出数量语义不同、该类型不能任意克隆或移动，普通方法的返回真未必意味着输入增量已经并入摘要。
- **资格检查与实际构造可以分开。** 某模块可能只检查大致形状，是否由此查询所属的组件得到值最终要靠真实回调和构造数字。这个划分可降低不必要的扫描，应有未获支持时退正常处理的条件。代价要核对工具名、配置开关和实际统计，不能看过资格函数后认定整条请求的性能或结果都由一种针对总数目的优化决定。

## 边界与常见误解

- **“预计算就是实时统计每个新到的行，一个 template 有值就证明完成。”** 真正模板创建在第一次 Push，后续 Push 不改统计槽，计数来自外部提供者；大小为零或未初始化必须按其接口读取。template 有值也不负责外部数据的实时性与实际 SQL 响应总数。
- **“FastCountFilter 用于过滤或 distinct，两个名称都是同一种统计。”** `GetPrecalcSorterName` 都是 `Precalc`，但 distinct 放入 distinct 槽并单独成类，过滤命名类用于过滤计数或无筛选总 count(*)。组号一与组计数一，是单组输出的结构，而非各分类的结果都是同一个。
- **“过滤器、Join、KNN 或一段常规聚合不会影响这种快路径。”** 是否进入有显式资格条件，那几种条件可能排除。即使预计算数字未获取，工厂通常继续普通组排序；碰过字节统计、节省一次迭代的局部安排，不等于全系统忽略应执行的操作。不要从某个回调的结果想象有数据从未被读。
- **“这一步的 Flatten 会把匹配数和所有组输出，把通用 sorter 的对象调用便可全部交换。”** 该类从单结果模板开始且只返回一个，复制及 move 不支持。内部计数或已接受过的 Push 次数不等于返回行数；最终如何转送由支持的真实入口和调用者负责，亦不是持久统计事务。

## 源码落点

- `src/sorterprecalc.cpp`：`FastBaseSorter_c`、`FastCountDistinctSorter_c`、`FastCountFilterSorter_c`、`CreatePrecalcSorter`，统计写入与初始模板输出。
- `src/queuecreator.h` 和 `src/queuecreator.cpp`：`PrecalculatedSorterResults_t` 及 `CanCalcFastCountDistinct`、按过滤计数校验、无筛选计数校验和 `FetchPrecalculatedValues`。
- `src/sortergroup.cpp` 的 `CreateGroupSorter` 与 `src/sphinxsort.cpp` 的排序器创建和限制，说明选择的入口和普通分支。
- `src/sphinxsort.h` 的排序器接口及 `src/sphinx.cpp`、`src/sphinxsort.cpp` 的相关判别，分清预计算类自身和整次执行的保证。

## 参考

- [Manticore Search 源码](https://github.com/manticoresoftware/manticoresearch)：`src/sorterprecalc.cpp`、`src/sortergroup.cpp` 和 `src/queuecreator.cpp`。
- [Manticore 检索与聚合](https://manual.manticoresearch.com/Searching/Grouping_and_aggregations)：排序与聚合的实际 SQL 语义，需和索引提供的预计算结果分开阅读。
- [Manticore 二级索引](https://manual.manticoresearch.com/Server_settings/Searchd)：属性索引、排序规则和相关设置决定统计能力。

## 与主核 / AI 的关系

检索控制面可以根据过滤结果做一个较便宜的全量计数，再为需要的内容取少量文稿，避免把查询结果数量当成全部待展示的内容。这一动机相似于先做计数与候选汇总再取资料，但 Manticore 的预计算分支只报告指定统计，不负责提供高召回或模型答案。若主核或 AI 做分片计数，仍须说明哪份统计是实时样本、哪份是缓存及覆盖什么时间；不会因加速了一次总数而保证所有回答的字段和来源一致。考虑实现时先测构造收益和资格命中，别用本页推断具体工作负载的加速比或召回率。
