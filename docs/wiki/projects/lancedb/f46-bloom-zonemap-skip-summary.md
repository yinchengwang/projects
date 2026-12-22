---
project: lancedb
feature: bloom-zonemap-skip-summary
title: BloomFilter 与 ZoneMap：从构建参数到跳过不匹配组的证据
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index/scalar.rs
    symbols: [BloomFilterIndexBuilder, ZoneMapIndexBuilder, number_of_items, probability, scalar_index_parameters]
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [make_index_params, scalar_index_params, validate_index_type, get_index_type_for_field, test_create_zonemap_index, test_create_builtin_scalar_index]
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [supports_scalar_index, supports_btree_field, supports_zonemap_field]
---

# BloomFilter 与 ZoneMap：从构建参数到跳过不匹配组的证据

## 先讲个场景

用户查某个编号是否存在，或者取一个日期范围内的订单。本仓提供的两个构造器分别叫 `Index::BloomFilter` 与 `Index::ZoneMap`。可以设置期望假阳性概率，也可以换一个列；省下多少 I/O，却还要靠具体查询和 Lance 的执行事实。先分清两件事：Bloom 的小摘要可以帮助一个等值过滤器略过不可能命中的行组；ZoneMap 用区间摘要拒绝某些范围条件无法命中的行组。这里讲的“跳过”是证明不需要工作，而不是先读出每一行，再让客户端决定丢弃哪些结果。以一个曾经装满旧订单的区间说明：本次只要近期订单，若旧区间的全部日期都早于开区间，就没有必要从其中返回任何日期符合的行；若新区间还夹着不符合条件的记录，摘要仍能证明它有可能性。这两种情形要分开判断。LanceDB 负责把索引族、类型检查与参数接给依赖，不要把某个具体布局或一条理论公式当成这个仓库里已经存在的执行器。

<figure class="wiki-viz" data-viz="lancedb-bloom-zonemap-space-scale" data-kind="space-scale" data-title="摘要省空间：省的是不必查看的负载，不是把匹配的证据省掉"></figure>

## 一句话职责

`BloomFilterIndexBuilder` 调用者用 `number_of_items`、`probability` 表达每个 Bloom filter 的构建期望；`ZoneMapIndexBuilder` 不带局部参数。本地路径验证或序列化后，以 `BuiltinIndexType::BloomFilter` 或 `ZoneMap` 交给 Lance。查询跳过与最终验证不由这两个结构体执行。

## 机制是什么

### Bloom 是过滤证据，并非精确查值结构

`BloomFilterIndexBuilder` 的文档明确说 Bloom filters 可加速等值、成员过滤，靠跳过不可能命中的行组，候选还要检查以去掉假阳性。它比 B-tree 或 bitmap 小，却不如两者精确；所承诺的查询条件只到等值。对一个编号用过滤条件证明“这个组没有匹配”，就能避免把这个组当作候选。反过来，某个组通过检查并不代表它包含该编号。

核验不能省去。摘要可能说“也许有”，原件才能说“确有对应行”。这类逻辑不是由本仓 `Candidate::maybe` 或 `verify` 函数实现；这些名称也不是要模拟的 API。真正调用、读取候选和验证由依赖完成。

### ZoneMap 是范围可能性的证据，不是精确索引

`ZoneMapIndexBuilder` 的说明是：对“ranges of rows”存 min/max，用不匹配的区间排除 zone。对某个目标值，若区间下界或上界已经证明目标不可能在其中，这个 zone 可以略过；区间确实可能含目标时，仍须按实际行判断。一个组中即使只有一个值命中整个范围，整个区间也可能被当作候选。把“最大、最小值之间”理解成“中间每个值都有”，就会错误地把摘要当成连续枚举或完整记录。

Bloom 与 ZoneMap 都存在“不确定”的路线，代价与产生不确定的原因并不一样。Bloom 的假阳性是有界概率要表达的问题；ZoneMap 的范围覆盖更像按数据分布决定剪枝效果。两者适用于等值或范围时，不能因为结论都可以为“可能”，就互认构建器、参数或精度承诺。

<figure class="wiki-viz" data-viz="lancedb-bloom-zonemap-trace-path" data-kind="trace-path" data-title="不命中先于返回：摘要提供证据，查询条件仍是结果的门"></figure>

## 数据结构长什么样

### Bloom 的构造器只有两个可选参数

源码中 `BloomFilterIndexBuilder` 直接包含两个私有字段：`number_of_items: Option<u64>` 与 `probability: Option<f64>`。没有在这里保存位数组、哈希种子、位长或每行映射，也没有声明“若干原始记录”或客户端可访问的块页。静态类型 `Option<u64>` 与 `Option<f64>` 分别表达“尚未填写”和“已有期望值”两种状态。前者可以写入很大的整数，并不预留相应数量的元素；后者接受有限浮点数，也不意味着内核用普通哈希查表的二值结果替代这个概率目标。两者都带 `skip_serializing_if = "Option::is_none"`；默认构造后序列化得到空对象，只填写一个字段时也只序列化一个字段。`scalar_index_parameters` 断言了两个单独填写的 JSON 形态。

`number_of_items` 的文档定义为一个 Bloom filter 所覆盖的行数，缺省文档值 8192，可被 Lance 的 `LANCE_BLOOMFILTER_DEFAULT_NUMBER_OF_ITEMS` 覆盖。它是配置用的预期规模，外层 setter 没有从实际记录数推算它，也不返回算出来的位数。设成 1、2 或 4096 不代表真正构出一张有 n 行的表；调大这个值可能改变内核为摘要预留的布局或假阳性情形，但具体选择由内核解释。

`probability` 的文档指明是每个 filter 期望的假阳性概率，默认文档值 0.00057，可被 `LANCE_BLOOMFILTER_DEFAULT_PROBABILITY` 覆盖。这里的数值是构建参数而不是实测准确率、回读统计或已验证保证。外层不填入默认值，不读这两个环境变量；没有覆盖时用依赖的默认值。即便上层文档和底层实际代码使用相同默认技巧，升级依赖之后仍需以实际环境和实现为准。

### ZoneMap 的空结构体不装每个 zone 的边界

`ZoneMapIndexBuilder {}` 是用于 serde 序列化的空结构，没有公共 setter、zone 大小、行的分块规则、min 和 max 的数组。即便已经创建索引，也不能到ZoneMap 不做哈希位数组的位串编码，所以没有对应的可调概率。这里的最小值和最大值也不要求在构造器里传出，需由扫描准备或索引训练从实际记录获得。区间摘要和原始列是相邻的读取对象，后者并未被删除。不能据这两张请求对象反推出各值已经形成哪些位或区间。页中示意“行组、边界覆盖”仅仅解释这个概念；不把示意分组大小当作本仓制定或 Lance 默认的块布置。

## 怎么实现的

### 适配层先确认索引族与字段，再决定参数如何交付

`get_index_type_for_field` 把 `Index::BloomFilter` 映射到 `IndexType::BloomFilter`，把 `Index::ZoneMap` 映射到 `IndexType::ZoneMap`。随后 `make_index_params` 是两种不同的握手。Bloom 分支用 `serde_json::to_value(params)` 序列化整个构造器，创建 `ScalarIndexParams::for_builtin(BuiltinIndexType::BloomFilter)`，再 `.with_params(&params)`；序列化失败便报 `Error::InvalidInput`。ZoneMap 则经 `scalar_index_params` 传入 `BuiltinIndexType::ZoneMap` 与 `supports_zonemap_field(field)`，没有可传给后端的用户概率或条目数。

`scalar_index_params` 将支持的布尔值交给 `validate_index_type`。不支持时生成 `Error::Schema`，消息列出该索引名、字段名和 Arrow 数据类型。这不是在扫描真实值。`supports_scalar_index` 的工作是让插件生成 `new_training_request("{}", field)`；`supports_btree_field` 和 `supports_zonemap_field` 进一步检查值不是 Arrow Null，因为文档说明 Lance 会接受 Null 供训练，但这些索引会遗漏表达 `IS NULL` 的能力。即便 Null 能通过更一般的训练请求，也不等于它能被这里的范围剪枝入口接受。

外层没有在本地以专门的 Bloom 字段校验模式拦下这些类型：外层负责本仓已知字段类的排除、JSON 交接和 setter 合法范围，缺失的校验或具体合法性最后还需由构建请求的响应核实；不能将其说成外层对列数据作了完整预检。

### 参数在 setter 中的拒绝，是立即可见的错误

`BloomFilterIndexBuilder::number_of_items` 遇到零直接返回 `Error::InvalidInput`，因为必须大于零。`probability` 要求 `is_finite()` 且严格大于 0、小于 1；零、一、负值、NaN 和无穷都不放在可选字段里等待内核猜测。`scalar_index_parameters` 对零条目以及多组非法概率作断言，同时对合法输入确认序列化只含已设置的字段。校验的是能否形成请求，不是预测最终桶数或字节成本。

`ZoneMap` 除了字段支持检查外，构建参数结构没有本地参数可设。Bloom 的设置只针对 Bloom；R-tree 有独立的 `page_size`，不要互相借字段。对于平台分布不均衡的列和混合类型，本仓不提供自适应 Bloom 位长或索引自动改选。将来如果通过通用 `Plugin` 绕过专用变体，也应读对应插件接口，而不是把这里的 JSON 绑定视为所有名字和参数自动可接受。

### 试建索引、读回统计，与验证查询结果不是一个断言

`test_create_builtin_scalar_index` 的 Bloom 示例构造若干 `id` 行、建索引，再从统计里读取 `number_of_items=2`、`probability=0.01`。这是配置被带至构建结果、能被读回的可见证据。查询旁路中它分别测试 `id = 2`、`IS NULL` 和 `id = ''`，计数和正确结果单独断言；只有等值查询的样例对计划包含 `ScalarIndexQuery` 作断言。Bloom 的空串例不提供范围谓词的加速证据，Null 查询也不代表 Bloom 提供空值能力。

`test_create_zonemap_index` 建五行的整值列，在 `i_idx` 上按 `i >= 2 AND i < 5` 查询，读得三行，并核验索引类型、总行与零未索引行。这里验证的是样例过滤结果、索引描述和覆盖统计，并未验证某一段值被跳过、两次磁盘读或真实延迟。`test_create_zonemap_index_on_wider_scalar_types` 还覆盖 `LargeUtf8`、`Binary` 与 `LargeBinary`，测试范围支持、类型和 Null 条件的正确返回，不证明每一种字符串编码、排序规则或分布都有同样的压缩比。

## 一次操作里数据怎么变

对同样一张订单表，假设一个目录字段是高重复的编号，另一列是发生时间。前者想加速“刚好等于某个编号”的检查，后者想裁掉范围之外的日期。第一步只是构造请求：`Index::BloomFilter(BloomFilterIndexBuilder::default().number_of_items(4096)?.probability(0.01)?)` 保存两个期望值；`Index::ZoneMap(ZoneMapIndexBuilder::default())` 保存的只是选择该族。两种请求在本地并未分配实际 Bloom 位集，也没有自己计算每个日期块的最小值和最大值。

提交后，目标列经字段解析，参数走各自的适配分支，再进入 `create_index_builder` 的构建器链。原有记录通过读路径应仍能取回；索引先在受依赖管理的工作中构造并提交。成功后读描述能看到对应的类型，统计开始出现覆盖信息；没有完成后不能把“发起创建”当作所有旧记录已有摘要。外层随后在原生路径刷新已有维护句柄并更新数据集，在远端路径则涉及异步作业，不把这个本地状态写入顺序直接套到服务器上。

查询 `order_id = 'A'` 时，收窄到能加速等值的摘要若得到“肯定不存在”，就不会因它而多出真实匹配。若核验表明该组可能含 A，还需回到实际列值判断并取结果。查询 `created_at` 处于某项范围时，摘要只在能排除整个区间时消去工作；跨边界范围仍可能选到多段。对没有索引、索引不全或摘要不适用的行，不能把外层写好的过滤条件理解为只剩索引给出的候选集。最终逻辑输出始终只有真实满足条件的行。

如果直接更换该表的概率参数，再建索引，则改变的是新请求和随之生成的索引内容，不会把旧的记录改成不同值。本仓这一层的版本发布由依赖完成，替换的结果也需要读取实际索引身份，不能凭调用了几个 setter 推出版本号一定增长或旧文件被改写。

## 关键取舍

**先给 Bloom 留预算。** 例如相同列值大量重复时，高的重复度会减少实际组内不同值的数量，却不能替代对哪组被怀疑命中的观察。要比较摘要，需保持查询条件与记录版本可比；否则新增数据、删除或替换的变化会被误记成不同位数的收益。两个构建器选择的是不同证据形状，实际能逃掉的读块数必须另量。参数省下的是应用程序的组装工作，没有替使用者做出成本选择。 Bloom 的优点是“可以证明不存在，且摘要小”，代价是为省工作而容忍更多可能性。可以调小目标以降低假阳性，但不能把文档默认 0.00057 当成引擎的强制下限。若为覆盖很多新行盲目放大预留规模，摘要未必总是更小。总延迟还取决于是否命中热页、组内真相、回读量和工作并行度。在生产数据上设置观测时，应把摘要构建造成的写入压力、读取时的候选回表，以及新写入导致的覆盖缺口一并计入。单拿目标假阳性概率比较引擎不充分。选用概率目标时，既要比较误判可能带来的回读与验证，也要比较构建和常驻摘要的占用。

<figure class="wiki-viz" data-viz="lancedb-bloom-zonemap-curve-plot" data-kind="curve-plot" data-title="选择摘要参数：对预算和误判都要设上限"></figure>

ZoneMap 的取舍是少存位、少定义参数，对范围不在组内的查询有排除潜力；但组里同时有最小值、最大值适用范围时，无从用这被覆盖的范围断言其他每一行如何。数据分布密集或宽泛、剪枝后的组访问开销、块是否已经缓存，都影响真实收益。应用程序应当把“没有结果”与“没有可用的排除证据”分开观察。例如某列有大量刚追加、尚未被纳入摘要的行，它们仍参与查询，不能只读老组的摘要就报告不存在。给这类过滤器安排验收时，应在当前版本上核对空结果的条件、命中的行，以及实际扫描计划；同时写新行、删除若干行或省略索引后复查，不要把一次旧数据的全量覆盖统计解释为永远成立。这样，摘要负责减少读取，过滤负责交付匹配记录，两者可以分别验证，失败也更容易定位是哪一层没有建立预期证据。

## 边界与常见误解

- **“Bloom 与 ZoneMap 可互换。”** 文档分别把 BloomFilter 的查询局限写在等值，ZoneMap 用最小/最大值排除范围。Bloom 的假阳性要核验，ZoneMap 的命中范围也只是可能包含，本页不把两族都写成精确查找器。
- **“调用 skip 的是一个公开 API。”** 本仓可定位的跳过语义来自构造器的文档、过滤结果与特定查询计划观察；没有将 Lance 的跳过函数、hash 公式或内存块结构写为本仓实现，也不承诺一次查询所有条件都会用索引。
- **“数字就是实测或最终大小。”** `probability` 是目标，`number_of_items` 是组规模假设；默认值在对应文档里说明且环境变量参与，本仓本地适配不查环境变量。摘要是否更省、误判多少要区分评估假设与实测。此外，默认概率还会受环境变量影响，而最终形成容量和状态的对象在 Lance 内，不能把文档做出的估算直接叫成当前索引的已验证属性。
- **“ZoneMap 成功返回三行，说明跳过确实发生。”** 该测试还断言结果，但不计读盘或剪枝数；本页把“逻辑能排除”与“本机已经缺少或少读了什么”分开。
- **“空结构体意味着任何标量都能建或不校验。”** ZoneMap 仍然会检查 `supports_zonemap_field`，不支持的字段在本地报错；两个族的调用错误来源不同，不能只凭列是数值或字符串就判断一定能构建。

## 源码落点

- [Bloom 与 ZoneMap 构建器、校验与序列化测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/scalar.rs)：`BloomFilterIndexBuilder`、`ZoneMapIndexBuilder`、`number_of_items`、`probability`、`scalar_index_parameters`。
- [本地参数适配与集成测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/create_index.rs)：`make_index_params`、`scalar_index_params`、`validate_index_type`、`get_index_type_for_field`、`test_create_zonemap_index`、`test_create_builtin_scalar_index`。
- [字段支持检查](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/utils/mod.rs)：`supports_scalar_index`、`supports_btree_field`、`supports_zonemap_field`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：以本页引用的 Rust 适配代码与本仓测试为事实依据。
- [Lance 依赖仓库](https://github.com/lance-format/lance)：实际 Bloom 结构、区间摘要、块读与验证实现不在本仓可读源码范围；本页未复述其私有布局或算法。
- [标量索引家族](f45-scalar-index-family.md)：八种标量构建器如何被分类和交给 Lance。

## 与主核 / AI 的关系

在向量召回或结构化查询前，给重复编号、权限或时间范围增加跳过信息，可以把注意力留给可能命中的候选。但摘要不能判断模型相关性，更不能替代权限过滤。对调试者和 AI 编码助手，最可靠的做法是同时检查请求参数是否由内核读懂、结果是否仍验证正确，以及真实计划有没有走到预期路径。本页的跳过概念有助于选择索引，不构成针对 LanceDB 计划的实测结果或加速率承诺。
