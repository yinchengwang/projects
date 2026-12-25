---
project: manticoresearch
feature: scroll-sorter-key-boundary
title: "Manticore 的滚动位置：从页尾提取排序键，再用范围和排序器接续"
page_type: feature
schema_version: 2
refs:
  - path: src/sorterscroll.cpp
    symbols: [ScrollSorter_T, PushMatch, SetupRefMatch, FreeDataPtrAttrs, CanCreateScrollSorter, CreateScrollSorter, CreateScrollRangeFilter, ParseScroll, AddScrollFilter, SetupScroll]
  - path: src/sorterscroll.h
    symbols: [CreateScrollSorter, ParseScroll, SetupScroll]
  - path: src/sphinx.h
    symbols: [ScrollAttr_t, ScrollSettings_t, CSphQuery]
  - path: src/sphinxfilter.cpp
    symbols: [AddQueryFilter]
  - path: src/searchdsql.cpp
    symbols: [CSphQuery, FormatScrollSettings, CreateFilterTree]
  - path: src/sphinxjsonquery.cpp
    symbols: [FormatScrollSettings]
  - path: src/sortcomp.h
    symbols: [MatchRelevanceLt_fn, MatchGeneric1_fn]
  - path: src/daemon/api_search.cpp
    symbols: [m_tScrollSettings, m_sSortAttr, m_fValue]
---

# Manticore 的滚动位置：从页尾提取排序键

## 先讲个场景

用户已经看完一个查询的前十条商品，想继续看后十条。如果服务只记得最后一条的排序位置，下一轮就能把“不在这一位置之前的候选”当成附加条件重新枚举。这样不用在每次请求时都让一个连接保存完整的结果列表，但也不能把最后一条理解为某种随时可回滚的暂存记录。Manticore 的 `ScrollSettings_t` 记录排序文本与边界值，`Sort` 一侧据此建立范围，`ScrollSorter_T` 还把边界作为本地排序器前面的一个检查。

本页从 `FormatScrollSettings` 写到 `ParseScroll`、`SetupScroll` 和 `CreateScrollSorter`。它解释的是这一层怎样表达位置与过滤，而非所有网络 API 都用指定语法取下一页。索引是否含有新文档、另一请求是否更新、不同节点是否一致以及连接重建，均须由别处说明。并且 `sphinxjsonquery.cpp` 与 `searchd.cpp` 会调用格式化函数，并不意味着每个 SQL 聚合或分片滚动已经由本页证明可支持。

## 一句话职责

Manticore 用 `ScrollAttr_t` 保存有序位置的信息，以活动排序的首键构造范围过滤器，并选用可选的 `ScrollSorter_T` 再检查本地候选；返回格式化函数从已交付切片取得最后一项，供调用者携带到下一次查询。

## 机制是什么

### 先确定要在哪一页之后继续

<figure class="wiki-viz" data-viz="manticoresearch-f21-scroll-sequence" data-kind="sequence-diagram" data-title="有游标的查询先从结果切片生成位置，下一轮解出位置并将范围加入查询"></figure>

`FormatScrollSettings` 是返回方向的一部分。它检查已请求的位置状态、聚合结果列表与交付切片，再解析原排序子句，从最后输出项提取键。`ScrollSettings_t` 把同样的概念反向带进请求。`ParseScroll` 的解码和 JSON 结构读取、`SetupScroll` 的排序一致性检查与 id 要求、`AddScrollFilter` 新增的门槛，不是同一次调用中的四个无差别步骤。有的入口直接给属性值，有的来自己方生成的 JSON 文本，因此即使返回中有可携代码，也不能把任意网页字符串或别库游标当作有效位置。

这一层没有一张持久的服务端结果集合。它构造的是一条可运行的范围条件和一个核对键的模板。所谓滚动位置在这里更像是下一页的查找入口：排序不再单靠过滤集合来排序，还必须知道上一页实际包含哪些项。若过滤集本身都与原查询不同，例如原排序和位置里的排序子句不一，可能到达不了下一批原来的候选；源码用显式检查避免悄悄替换。它也不规定跨连接的时间或快照语义，不把同一 token 当成对所有人的发布。

### 位置的两种作用：改写条件与守卫排序

<figure class="wiki-viz" data-viz="manticoresearch-f21-scroll-boundary" data-kind="struct-layout" data-title="位置表、排序值和返回方向各自保存什么，值不等于返回的行本体"></figure>

`ScrollAttr_t` 有属性名 `m_sSortAttr`、下降标志 `m_bDesc`、逻辑类型 `m_eType`，还有 `m_tValue`、`m_fValue` 和 `m_sValue` 三个值字段，用于不同类别。`ScrollSettings_t` 则有 `m_sSortBy`、`m_bRequested` 和位置列表 `m_dAttrs`。例如一个键是浮点分数，就按该类型的入口读 `m_fValue`，不能把整数 `m_tValue` 当作同一个数。`m_bRequested` 默认是 true，SQL 选项、JSON 与 API 路径会按收到的参数写入；它只管是否有意请求返回游标，并不表示该查询一定已经带有位置范围，也不保证读取到位置表就应继续翻页。

从结果中拿的最后一项也还不是完整输出行。格式化代码先从交付范围切出 `dMatches`，再取最后一个来提取按排序子句需要的键。若最后一页返回的 id 是结果一个投影，它是验证携带位置的条件之一；还有哪些业务列不属于位置集合。字段是否可见、是否改成别名、字符串怎样打包解码或分数能否和普通属性一样比较，都会影响是否进入生成的格式。处在不同输出阶段时，看不到某列并不能证明服务端排序器没把它用作键。

## 数据结构长什么样

### 从位置样本建立排序用的参考模板

`ScrollSorter_T<COMP>` 拥有被包装的 `m_pSorter`、自己的 `m_tScroll`，还持有用于比较的 `m_tRefMatch`、静态项 `m_dStatic`、比较状态 `m_tState`。`SetupRefMatch` 取内层真正使用的 schema，按该 schema 的动态大小重置参考匹配；设置静态区指针之后逐键填值。权重排序写 `m_iWeight`，普通数值与浮点值写对应的属性定位。数据指针型的字符串会装进可读取的指针属性，非字符串整数按设计参数放入适合的槽位。因此参考模板不由业务文档的完整内容组成，比较只沿相关排序列读。

输入排序器还得提供当前比较器、属性 schema 和位置。`SetSchema` 转交内层并重建参考，`SetState` 保存状态供比较。克隆会把同类新包装与原比较器、schema 克隆配置起来；对池化指针变成独立指针的处理会先释放旧引用，后经由下层转换再重新准备。这个维护路径说明包装持有查得到的临时边界材料，不能只移动一个值字段就期待底层与边界同步。析构时针对可能分配过字符串或打包的指针键释放资源；这不是持久游标存储或跨线程共享的可变对象。

### 位置通过类型化文本送回查询

`ParseScroll` 首先解码 URL-safe 的编码形式，损坏的文本会返回解码错误；成文本后读取 JSON，缺字段或类型不合就拒绝。`order_by_str` 给回排序文本，`order_by` 数组里每项读 `attr`、`desc`、`type` 和 `value`。字符串、浮点和其它走整数解析的分支给 `ScrollAttr_t` 设不同的单值标签，因此本身也限制哪些数据能通过一个位置被还原。这里用 `ParseScroll` 只组装 `ScrollSettings_t`，不能凭函数名字说它已校验完整 SQL；`SetupScroll` 随后还核对活动排序和 id。

生成侧 `FormatScrollSettings` 的 JSON 中，排序列序数与解析器使用的规则对应，生成的 `m_bRequested` 并不从任意不受信任的字符串改写。搜索本地和外部搜索协议各自有结构传送，例如标准搜索处理接收排序文本、位置表及标志再写入查询。特征页不指定所有协议版本号和名字。对整个游标内容，能 base64 解码或让自己写出 JSON 并不能代替它属于正确的请求、索引和排序；对一个码只判“有人输入过”的做法会丢失实际位置约束。

## 怎么实现的

### 解出位置后，先使排序与过滤相容

<figure class="wiki-viz" data-viz="manticoresearch-f21-scroll-prepare" data-kind="flow-chart" data-title="SetupScroll 检查排序，补第一个键范围，再去选择实际的排序器包装"></figure>

`SetupScroll` 在位置表为空时直接放行，普通查询不因此强制改变排序或新增 id 要求。有位置表时，原来值是默认的 `@weight desc` 可把活动顺序换成保存的 `order_by_str`；明确写成自定义排序且与保存排序不同就会返回错误。源码还有必须出现的 `id`，这并不取消其它首键，也不能保证所有格式都接受同样的 id 类型。通过检查后调用 `AddScrollFilter`，与“格式化为下一码”的时机、所需返回行并不完全相同。

`AddScrollFilter` 取第一位置。若它标成字符串类型或为满足混合检索的分数属性，直接返回，因此不是所有滚动的过滤都无条件新建范围；对应的特殊路径如 `AddHybridScrollPostFilter` 可把融合分数作为独立后过滤。普通情况下从 `CreateScrollRangeFilter` 取范围：浮点位置选 `SPH_FILTER_FLOATRANGE`，其它选 `SPH_FILTER_RANGE`。下降时写最大边界，上升时写最小边界；位置表长度为一时把对应边界排他的属性打开，一般多位置则保留包含边界；唯一的判定是位置数量，没有确认该键的名称是 id。该新建条件由一个辅助函数加进查询过滤器，之后仍须由扫描与收集路径实际处理，不能把“写进过滤器列表”当作已经返回新一批。

### 内层收集器先收到查询本身可接受的候选

`CreateSorter` 将实际配置和候选结果传给组排序器构造，包装是在 `QueueCreator::SpawnQueue` 的普通队列线路中再加一层。`CreateScrollSorter` 先问 `CanCreateScrollSorter`：位置表为空、只包含单独的 id、多查询、缺属性或含有未支持的类别时，保留正常排序器；比较函数不受支持也同样不包装。支持表包含数值、时间戳和浮点数等逻辑类别，字符串指针类型也能通过部分资格。`FormatScrollSettings` 却只给通用多键排序取值，且有字符串变量、方向与输出 id 的额外条件。两种考虑的范围不同，不能以能包装字符串就说 SQL 格式结果也必然能用字符串范围滚动。

通过后，工厂按实际排序函数选择 `ScrollSorter_T<MatchRelevanceLt_fn>`、通用键比较或表达式比较。包装的 `Push` 或批量版本先比较新匹配与参考匹配。`MatchRelevanceLt_fn` 按权重排列后以 rowid 区分相同权重；通用排序按方向与各个键比较。第一项若判断不满足这个对比关系，`PushMatch` 就返回未被接纳，普通范围也不必定是所有复合排序等价实现的唯一条件。通过时再交内层。`PushGrouped` 在当前源码直接委托给内层，不能把普通 Push 的检查推广到所有要求 groupby 的入口。

### 比较动作经过包装后仍由收集器决定最终结果

`GetLength`、`GetTotalCount`、`Finalize`、`Flatten` 与设置属性的方法主要委派给内层。包装本身没有另存一份结果值排序队列或输出数据文件。它只在普通推送前对边界做一次检查，并按照实际比较器解释新记录与包含排序键的模板。`MoveTo` 转给内层，`FreeDataPtrAttrs` 仅到析构或指针转换时处理回收，作为对象生命周期的一部分，而不是一个永久删除远端文档的后台任务。

选定某一段包装不代表背后每一层语义都合一。是否包装、当前页 returned 多少、后面是否能安全继续以及重复与否，需要在对应查询和下层结果上逐一判断；一个排序函数的类型名字不能证明参数值经过验证。若输入不符合内层要求，在 wrapper 这一级转发时不会自行把错误当作空结果，故仅看 Query 准备能否结束或参考模板能否生成也不充分。

## 一次操作里数据怎么变

假设查询按提交时间下降、相等时按 id 下降，第一页得到事件 E7、E6。包装层可从首件建立参考键，比较新候选从后往前，决定普通推送能否交给内层。对已经完成输出的页面，格式器先从切片看出末尾 E6 的完整时间与 id，再把它们写进各自有序位置的备选描述，最后编码成下一次返回可用的游标。例如第一页已经交付 E7、E6，若原条件要求按时间由近到远继续，通常把首键范围朝更早的方向推进。不能拿最后一项的普通属性值代替它在该排序中的数值。

下一轮携带该游标继续查询时，先检验原活动的排序与位置一致，再由其中首个字段新增对应范围。查询仍可附带原文本条件或业务过滤，所以看到某条已经被更早的位置排除，并不说明它不在全量匹配中。假设另一条文档与 E6 时间相同，却有更大的 id，且这两个值都按下降方向排列。单凭时间范围可能把它也放进来，须让 id 等后续排序键参与实际比较；不能由“有时间边界”推断每个并列值已经有序排除。源码对位置表长度为一的情况使用排他范围：上升时排除下界，下降时排除上界。该判定没有核对这个单键的名字是否文档 id，不能把它改写成只有 id 才排他。`SetupScroll` 要求 id 出现在某个位置，也不表示它在首键或唯一键。只有正确解析的游标、相符的查询条件和实际输出路径同时成立，才有机会稳定地继续翻页，不能把所有可生成边界的情况都证明为无重复或遗漏。

输出最后一条与继续取数还有一层资源维护。指针类型的属性可能由临时池持有，包装在变更或析构时要释放自己复制出的材料，内层还要最后转换成独立表示。此机制为了本地能使用正确 key，不承诺一个 token 对任意索引状态还等价于初始排序。续页属于新的查询过程；若请求条件、顺序、映射、索引集合及处理请求的执行实例不同，就不能假定服务端磁盘上仍保留“上次游标”的全局列表来恢复全部。

## 关键取舍

- **用最后一行的键代替每页持有全量结果。** 信封主要保存可表示的首键边界与排序约定，让调用方携带位置重新查询，从而不用在长期对象上留出完整列表。代价是该键的提取和绑定排序要严格满足支持条件，必须有足够信息表达次序。只保存一个位置可能丢掉并列时的完整先后，有些无法表示的键类型也不适用这条路径。
- **范围过滤和本地比较各做一层，但成本不只写过滤器。** 范围便于让索引或过滤过程略过候选，包装也能在普通 Push 前比较参考模板。仍须实际读取、比较及传给已有队列；工程是否有效要用该属性、数据分布和实际执行配置测定。把范围条件加入查询不等于跳过所有输入或实现跨查询去重。
- **有嵌套包装、有特殊输入支持时，不把单一路径推广给全部 SQL、JSON 与聚合。** 构造器可以不包装，格式层也可能不生成码，专用混合后过滤或调用方分片策略另立条件。这样给普通排序保留原有路径、让特殊路径作自己的权衡。代价是调用方须知道常见先条件和当前版本入口的实际支持；仅给游标取名字不足以说明候选的计分和状态。

## 边界与常见误解

- **“滚动就是任意 query 翻页的总开关，返回码等于下一页已经排对。”** 设置只有携带分页位置后才进入排序、范围与 ID 检查，不保证全部 SQL 形状可滚动。仍需实际排序子句与允许位置，不支持的返回可能省略游标。`m_bRequested` 是允许输出，不能证明其他人用了同一条件或下一查询成功。
- **“把上一页最后一行的任何值抄过来就行；首列相等自然会有正确处理。”** 格式器在必要的比较键中读取不同方向的复合排序位置，还把 id 纳入要求。字符串类型须用另有的资格路径判断，非默认比较或同分值要包括后面的 key。对外展示的 id 不能充作所有排序条件下的位置形状，反之参考模板也不携带完整业务行。
- **“第二键一定是下一个新增范围；Push 不接收就是已经落盘。”** `CreateScrollRangeFilter` 只看首个位置，后面的键在当前收集与比较器里参与次序。包装在本地先比再调用；内部收集器也仍是筛选和排序的一部分。不等于所有查询一次全取的列表，更不是一次可撤销事务。
- **“标记了位置的对象能永远返回同一个结果分组，两个节点上也能无缝继承。”** 范围被加入的是新请求。服务不对这一层承诺不同时间的相同快照、复制或滚动会话保留期限；游标是否由哪条邀请支持与多分片结果如何集合要另查。包装释放引用、转换指针和正常 Flatten 也不证明保管了整个索引、保留所有重新排序所需的数据或已经提交用户事务。

## 源码落点

- `src/sphinx.h` 的 `ScrollAttr_t`、`ScrollSettings_t`，以及 `src/sorterscroll.h` 的建立、编码与准备声明，说明位置及排序文本是查询设置的一部分。
- `src/searchdsql.cpp` 的 `FormatScrollSettings`、`AddQueryFilter` 和 `src/sorterscroll.cpp` 的 `CreateScrollRangeFilter`、`AddScrollFilter`，呈现返回切片及加入查询范围的不同步骤。
- `src/sorterscroll.cpp` 的 `ScrollSorter_T`、`PushMatch`、`SetupRefMatch`、`CanCreateScrollSorter` 和 `CreateScrollSorter`，说明边界核验、包装成立条件与底层收集器的关系。
- `src/sortcomp.h` 的 `MatchRelevanceLt_fn` 及 `MatchGeneric1_fn`，支持按实际排序比较值而不是把位置当作某种视觉顺序。

## 参考

- [Manticore Search 源码：滚动排序器](https://github.com/manticoresoftware/manticoresearch/blob/master/src/sorterscroll.cpp)。
- [Manticore Search 源码：响应格式与排序信息](https://github.com/manticoresoftware/manticoresearch/blob/master/src/searchdsql.cpp)：`FormatScrollSettings` 及 `ParseScroll` 的协议调用位置。
- [Manticore 检索分级与排序](https://manual.manticoresearch.com/Searching/Sorting)：用户排序与结果的解释需要结合实际索引和当前版本支持的表达式。

## 与主核 / AI 的关系

文档分页、召回批次与模型的上下文块都可能在上一批后继续取数，但一个令牌携带的排序键并不等同于模型记忆、提示缓存或语义向量。若 AI 依赖分页结果，要说明下一批是按哪一种排序位置而非相关性模型自己决定，查询或索引变化之后不能承诺旧游标必给出原来的文档。可把本页的“首键范围、复合次序、格式可生成”作为分页契约的检查项；它不说明其他库的查询/分片协议具有相同语义，也不以少量偏移优化保证全量召回精度。
