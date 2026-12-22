---
project: lancedb
feature: rerankers-linear-mrr-colbert
title: 其他重排器：线性加权、加权倒数与 ColBERT 词级重排
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/rerankers/linear_combination.py
    symbols: [LinearCombinationReranker, merge_results, _combine_score, _invert_score]
  - path: python/python/lancedb/rerankers/mrr.py
    symbols: [MRRReranker, rerank_hybrid, rerank_multivector]
  - path: python/python/lancedb/rerankers/answerdotai.py
    symbols: [AnswerdotaiRerankers, _rerank, rerank_hybrid]
  - path: python/python/lancedb/rerankers/colbert.py
    symbols: [ColbertReranker]
  - path: python/python/lancedb/rerankers/base.py
    symbols: [Reranker, merge_results, _merge_and_keep_scores]
  - path: python/python/lancedb/query.py
    symbols: [LanceHybridQueryBuilder, _combine_hybrid_results]
  - path: python/python/tests/test_rerankers.py
    symbols: [test_linear_combination_empty_side_keeps_weighted_scores, test_mrr_multivector_rewards_consensus, test_colbert_reranker]
---

# 其他重排器：线性加权、加权倒数与 ColBERT 词级重排

## 先讲个场景

一队人已经由向量路和全文路各挑出若干候选，开发者要在同一批结果里做不同判断：有时愿意相信两路原始分数的强度和方向，有时只想比较它们把谁排在第几，有时需要结合查询词实际读到文档哪段文字。LanceDB 的 Python 重排器包把这些选择做成可替换对象：`LinearCombinationReranker` 读距离和全文分，`MRRReranker` 读各自的位置，`ColbertReranker` 把查询和指定文本列送到词级模型。它们都从 `rerank_hybrid` 的同一个调用点接手，但图表里能看出所需输入、权重约束和最终采用的排序证据并不相同。选择重排器等价于选择要信任的证据，而不只是换一个更复杂的公式。先注意同一个候选表的距离、相关性分和行标识会分别流向不同算法，模型的文本输入又来自另一类字段。开发者若只看模型名字很难分辨这些前置条件，所以还需把各重排器的输入摊开来比对。

<figure class="wiki-viz" data-viz="lancedb-rerankers-input-matrix" data-kind="matrix-grid" data-title="各重排器与所需输入的对应矩阵"></figure>

## 一句话职责

线性重排器把向量距离翻转为相关值后，与全文分加权相加；MRR 重排器按各路排名求加权倒数，多路时除以系统总数；ColBERT 重排器借 AnswerDotAI 模型给合并文档打分，再以模型输出重排。它们是不同算法的适配层，并非前三类算法和索引格式。

## 机制是什么

源码留下两条不同的精度路线。第一条只用排名：`MRRReranker` 从 `_rowid` 的实际次序算倒数，第一名得一，第二名得二分之一，向后递减，缺席视为零。融合后只关心新分数这个相对指标。`LinearCombinationReranker` 另一头需要两列异质原始值：来源距离一列是越小越好，全文得分一列是越大越好，所以源码先把距离变成 `1 - dist`，再让权重作用在已对齐方向的两项上。这要求距离本来就处在预期的数值范围，不能任意把一套稠密距离直接当相关概率。

`ColbertReranker` 的方案不同。候选表里的 `_distance` 或 `_score` 对模型不作为必需输入；合并后真正发给模型的是查询字符串和调用者指定列的文本行。`ColbertReranker` 构造父类时把 `model_type` 固定为 `colbert`，模型名称默认 `colbert-ir/colbertv2.0`，文本列名默认为 `text`。模型词级打分与数据表的多向量列是两层概念，源码并不要求你从 Lance 向量列取再喂进去。预置类仅提供 ColBERT 这一种模型类型，其他类型由父类暴露。

## 数据结构长什么样

三者共同的接缝是 Python `Reranker` 基类和 Arrow 表。混合回调收到 `query` 字符串以及 `vector_results`、`fts_results` 两张 `pa.Table`。基类有 `score` 属性，值为 `relevance` 或 `all`，决定结果是否留下原有分列；有的子类自己在 `return_score="all"` 时显式处理列，以防把原值覆掉或丢掉。它们用 `_rowid` 去重，用 `_relevance_score` 输出最终测量。输出列的类型与列保留策略由各子类处理，过去能看见单独列名的测试不能概括所有模型结果 schema。

线性重排的默认参数是 `weight` 零点七、`fill` 一、`return_score="relevance"`。`weight` 作用在向量相关值，`fts` 系数自动由一减它得到；构造函数只接受零到一区间。`fill` 不是缺路时直接加相同的权重：源码源码将缺失 FTS 的替代分定为一减 `fill`，缺失向量的替代相关值取 `1 - fill`，然后仍套各自权重。因此缺少全文的贡献为零，空一路时另一路还保留自己的权重。这组替代值是当前源码的统一处理，和类注释只讲一种罚分的简写有出入。`FTS` 的原始得分是越大越好，向量原始得分是越小越好；两列方向在进入组合公式前各自处理。模型类则追加固定名称的相关性分，它并不要求原始得分列已经出现在表上。

候选表里的字段并不全被同一算法同等消费。线性使用 `_distance` 数值时，既在合并后作为字典中每条记录的一个字段，也在整路缺席时补成相关值；MRR 不使用任一数值，只把两台输入的 `_rowid` 当作累加键；模型类只用行标识消重，不从这些键算分。三者输出都要有可以排序的 `_relevance_score`，但如何得到和如何排列这一列不同：线性在全量合并上由相加分值排，MRR 也在合并上按排名和排，ColBERT 先拿文本请求模型，再由返回模型分排序。因此，不能用同一种字面遍扫去猜输入表的列结构，应看实际回调使用与保留逻辑。验证同一行在重排之后是否还能看到原先的分列，需要区分 `score` 属性对应的是保留策略而不是被计算出的数字。该属性在构造对象时确定，真正被用来排序的数字来自该对象算出的候选分或模型分。最后展示的字段还受原始表结构和别的投影影响。若结果缺少某个原始分列，并不意味着本页公式少算了一路。

## 怎么实现的

<figure class="wiki-viz" data-viz="lancedb-linear-combine-step" data-kind="step-machine" data-title="按权重合并两路分数的推进"></figure>

### 线性重排：权重与罚分的边界

`_combine_score` 返回 `weight * vector_score + (1 - weight) * fts_score`。输入顺序明确：第一项来自翻转过向量分数，第二项来自全文分；不能把参数含义反转。`_invert_score` 做的一减只翻转距离，再做任何全集缩放不是这个类的工作。测试构造距离零点零、零点五、零点九和一条全文分一点零，确认距离零并同时命中的记录排在更远的记录之前，别扭地把最终分再取补让最差结果排最前。

`merge_results` 先把向量表逐行放入字典，键是 `_rowid`；全文行循环时若键已存在只补其 `_score`，否则把全文行整个插入。这张字典保留的是两路的字段合并，而不是完整行重复。合并行若缺 `_distance`，就去读取 `fill` 再取反转；缺 `_score`，就读取 `1-fill`。正常的向量行已有距离，FTS 正常行已有分数；默认填充值为一表示：只缺全文时它的相关贡献取零，只缺向量时它的翻转距离也取零。

一路整个为空有独立分支，写法和普通合并不同。向量空时让全文的每一行以 `_invert_score(fill)` 作向量分数，这与两条共用时的缺失向量项保持同一方向；全文空时则让向量行缺失 FTS 用 `1-fill`。`return_score="all"` 分支还给缺失的一路补全相应空列：无向量时补 `_distance`，无全文时补 `_score`，以便结构有得分列但只有一个正常来源。不要据字典填充或 None 判断成空表的命中数一定为零。

### 线性重排：排序在模型之外完成

正常情况下所有合并行得到得分，再创建带 `_relevance_score` Float32 字段的统一 schema，转表并按相关性降序。这里唯一的排序输入是线性组合，未启用分数相近时的模型重评。缺行中的空分还可能为空的替代路径保留 null，而非强行错误地计算。测试 `test_linear_combination_empty_side_keeps_weighted_scores` 把权重取零点二五、填充零点四、单个向量行与单个全文行比较，确认整路缺席仍得到同一公式，不是无条件的平均。换权重改变的是两路证据的占比，不改变哪个字段越大越好。

### MRR：两路之和先各自定位

`MRRReranker` 的 `rerank_hybrid` 分别从左到右给向量表和全文表编号，位置从一算起。它用 `defaultdict(list)` 把每一行标识对应到若干对路由标签和倒数位置，再遍历表计算两路各自的倒数，没出现的路保持零。最终分数是 `weight_vector * vector_rr + weight_fts * fts_rr`。构造器校验两个权重各自零到一，且和与一之差不超过一乘十的负六次方；不同于线性类只要求一个权重在区间，这里的自动补权没有发生。融合表已有 id 后按该映射追回生效分，空选择也要能处理，结果是默认删除原始分列，保留模式下不丢掉两路各自得分。

需要特别区分 MRR 的两种目标职责。它是把两路排名当作候选列表融合，不要求任何一条是人工标定的“正确答案”。这是实现中的倒排名称与一般评测中只看每条查询第一正例的做法不同；不能因此把其混合排序分叫作标注集的平均倒数排名。返回的是完整模型分数。这属于普通重排，不校正模型本身未训练时的概率含义。

### MRR：多系统不拿命中系统数当分母

`rerank_multivector` 接受同类型表或 `LanceVectorQueryBuilder`，并拒绝空列表、异类。它在每个系统中都从一编号，把每个 id 出现的倒数位置集中到表，除以 `len(vector_results)`，所有系统都列进分母，即便某一条文档没出现。代码注释明说这是为了避免把只有一路发现的文档因分母更小反而抬高。因此它和指标上的“平均各系统”相同，而不是条件命中后的平均。去重为真时保留首次遇到的行，为假时保留重复行；默认与基类的去重设置并不必相同，应以各实现签名为准。

### ColBERT：准备用的文本和查询

父类 `AnswerdotaiRerankers` 的构造先推迟加载 `rerankers`，通过 `attempt_import_or_raise` 在需要时才导入，随后创建底层 `rerankers.Reranker`，模型名、模型类型、透传的关键词参数都交给它。回调用 `_rerank` 时先调 `_handle_empty_results`，空表补齐带类型的空相关性列后直接返回；非空才从 `result_set[self.column].to_pylist()` 取文档文本，并生成连续整数作为 `doc_ids`。查询和这些文本送进 `rank`，再逐个按输入文档编号拿出来源分数。源码只是搬运查询和文本，不在这里构造模型词嵌入；具体算法与权重的计算交给外部库。

### ColBERT：保持模型返回后的对齐

模型调用返回分数，此处依据的是文档编号映射，而非以结果顺序为默认。最终分数追加为 Float32 的 `_relevance_score`，并把结果表按它降序；按默认只保留相关性分时移除输入的距离和全文分。父类用于混合查询的 `merge_results` 先按基类规则把同 id 重复消掉，再送查文本；因此相同行在走模型之前只留下一份模型输入。模型回调不重写文档本身，只追加得分并重排，不能把它想象成重新召回全文数据库。

### 继承关系决定调用表现

`ColbertReranker` 文件很短，实际行为在父类上：它构造时将 `model_type` 传给父类；模型默认名称与参数注解在本类确认，而父类还提供单向量和单全文回调。`CrossEncoderReranker` 不是这个父子体系的同义词，它单独用 `sentence_transformers` 路径，读取指定列、将查询和文本发送给其交叉编码器，与 ColBERT 的类布局不同。若想接入另一种只是模型类型不同的排名器，源码可见的是 `AnswerdotaiRerankers` 的参数化入口；不能只改 ColBERT 类名就假定换到了另一种计算体系。

## 一次操作里数据怎么变

给四条候选以相同顺序表示：甲在向量第一、全文第三；乙在向量第三、全文第一；丙只在向量第二；丁只在全文第二。取默认权重的倒数版本，甲是权重乘以一再加另一权乘以三分之一；乙反过来源位置；丙只拿到向量权重的一半；丁只拿到全文权重的一半。乙比分式上由全文第一得更高份加权。按两路缺路都按零对倒数加权，结果可稳定地由同一个行标识把位置贡献汇回。源码的 `test_mrr_multivector_rewards_consensus` 将这种直觉推给三路：文档一仅在一个系统第一，系数为三分之一；文档二有两个系统第一、一个系统第二，最终是 `(0.5 + 1 + 1) / 3` 高于文档一，且文档二在最终名单第一。总分比较不是“出现次数多就算赢”，还看出现时排到多少。

线性方案就会暴露出量纲的作用：若甲、乙向量的距离从零变为远、全文分又处于数倍量级，同样对两路系数权重也只能在那些输入分数本来合适的尺度上比较。反之，当两路只是位置变化，MRR、RRF 等文档中“出现时排到多少”才是贡献的实质，按位分数也不是词频覆盖的预测。`LinearCombinationReranker` 的分数还派上排序前 Combinability 权重，缺一路时并未把它删出考虑，只是参与的能量可能收窄。

模型路线不再是“挑出位置”或“用已有分数乘系数”而已：基准表经去重或保留后，用文本列和查询得到新数组，再让整表随分数往下重排，最终交付取决于模型定位，而不是原有全文分。实际绑定的测试会按导入结果和模型可用条件执行，源码测试也可通过 mock 客户端来控制模型输出，因此没有必要依赖一直在线服务才能验证本页的控制流与列搬运。这一层不负责为主核 Lance 内核检查哪些词向量存放在哪张磁盘页；它消费封装后的候选表。

## 关键取舍

线性类的优势是保留分数强度，代价是假定向量翻转后与全文分已经是可比的相关尺度。若数据产生的是自定性的距离，仅靠零到一的权重和对称缺失罚分，不能替模型学习评分校准。模型的优势是根据文本产生与查询相对的细粒度比较，代价是依赖外部模型包、线程与部署环境，还必须将文本列放进候选投影。MRR 的优势是功能小而清晰，对绝对数值鲁棒；其加权系数只给两路信号，不以文档在各路出现的历次数替位置调参。

<figure class="wiki-viz" data-viz="lancedb-rerank-order-diff" data-kind="state-diff" data-title="同一批候选在不同重排逻辑下的次序差别"></figure>

这些重排器都没有凭调用本身内置数据写库或变更索引。仓库中的 Rust 官方核心服务也提供了 `Reranker` 扩展点，但这里讨论的线性、MRR 与 ColBERT 三种具体实现位于 Python 包，不能把其导入名称或参数当成 Rust 平级的公开结构体。对于分布式系统上的实际调度，可能走客户端取回或远程查询，再回到这层，最终谁可执行取决于绑定，而不是这一段纯排名逻辑囊括了网络和存储。

## 边界与常见误解

- **MRR 不要求 Gold Label，也不等于平均命中个数。** 此实现用倒数位置处理每个候选，取各种排名信号的加权偏向；在候选内缺少一路位置就是零，两路之间不取命中来源数作分母。多系统除以的是全部系统数，即使某一行没有入系统。若理解为对所有查询评测标注正例的平均倒数排名，会混淆实际公式。
- **线性重排器的权数和自动为一；其余系数不是自由权重。** `weight` 在零到一时，全文系数就是一减它；大步量原始分可以盖过权重。只有 `fill` 是缺路罚分的参数，在当前实现还影响整路空时的得分，默认的一让缺失侧相关贡献为零，不能把这一默认当成“忽略缺失，直接平均剩余”。向量的最小值也不是通过对整批做归一计算得出，而是写了反向的一减。
- **ColBERT 是 Python 模型适配，不是词向量索引实现。** 构造时加载的是 `rerankers` 库并用 ColBERT 模型系列分数；回调查文档列、传查询和映射模型返回编号，不创建磁盘词向量索引，也不要求 Table 的词向量列直接参与。默认列名 `text` 只是参数；没有该列的候选会取列失败。
- **按分选择还是按位选择要看算法。** RRF 取倒数位置贡献，MRR 取位置加权；线性系数不同，不意味着排名必然不同。只有原始输入发生改变时，排序差别才可归因于尺度使用不同。排序器的输出分布、可解释性和缺少的列也各有边界，不能把这一类的默认 `relevance` 当作不返回原始得分的普遍承诺。

## 源码落点

- `python/python/lancedb/rerankers/linear_combination.py`：线性合并、权重与缺路罚分、`_combine_score` 及 `_invert_score`。
- `python/python/lancedb/rerankers/mrr.py`：混合位置加权和 `rerank_multivector` 的全系统归一。
- `python/python/lancedb/rerankers/colbert.py`、`answerdotai.py`：ColBERT 默认配置、延迟加载模型适配和文档编号对齐。
- `python/python/lancedb/rerankers/base.py` 与 `query.py`：共同预留列、合并、调用和输出。

## 参考

- [LanceDB 仓库](https://github.com/lancedb/lancedb)：本页的实现、继承关系和测试依据。
- [Lance 仓库](https://github.com/lancedb/lance)：向量距离、全文分等先由下层产生，不推定模型池或服务实现。

## 与主核 / AI 的关系

主核把排序器视为可替换的接口；AI 检索常在这些规则间取舍：便宜的倒数加权做基线，数值加权做校准，后来再用更昂贵的模型计算文档与查询的交互。把输入需求与开销摆在一起，比只问“哪一个重排器最好”更适合作为工程选择依据。
