---
project: usearch
feature: attend-online-softmax
title: attend：在线 softmax 与跨分片注意力合并
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [attention_rescoring, attend, walk_]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [attend, attend_if, attend_token, attention_sink]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [values_step]
  - path: include/usearch/dense/types.hpp
    symbols: [softmax_state_t]
  - path: include/usearch/dense/vram_index.cuh
    symbols: [vram_merge_attention]
  - path: include/usearch/dense/vram_nvidia_indexes.hpp
    symbols: [await_every_shard, launch_merge_attention_]
---

## 先讲个场景

假设一次查询有若干头，库里的键与值分成几片存放。要对某 token 的所有被游走打分者做 softmax，并把权重乘回所有值向量。若要先把所有 logits 完整存下来再计算指数、最大值与分母，缓冲区就要随覆盖面增长；若每片先各自归一化，几个各自加起来为一的结果又不能直接相加：它们的最大基准可能不同，权重也不一定是整个问题的份额。

USearch 用两份状态解决这件事。每个头维护最大 logit 与相对于此最大值的指数和，每批新评分到来时先选新的最大，必要时把原累加器整体乘一个修正系数，再加入吸引到的新值行。这份在两批之间搬走的“,未归一化和”可以跨块、跨分片与别的路径继续合并。这一页把它在 RAM 中如何边走边算，以及 GPU 已归一化分支如何用另一条合并路径合起来讲清。

<figure class="wiki-viz" data-viz="usearch-f48-softmax-flow" data-kind="flow-chart" data-title="在线 softmax：只改最大尺度和两份累加，不重扫之前的行"></figure>

## 一句话职责

`attend` 在 walk 为一条 token 的各头选出并评分的一批键上，用值和键的索引关系读出 value 行，计算每个头的 softmax 加权和。RAM 把未归一化的加权值放在输出缓冲区，在有限状态的 `carry` 中保存最大与指数和，最后一并归一；GPU 分布式路径可以按片算归一化中间行，再用联合最大值与各自 partition 合成。

## 机制是什么

**降低的是中间显存需求，不是取消 softmax。** 到结束时仍会为已参与键求权重、把值加权相加并除以 partition。没有“先截去所有极小权重”的算法步骤；walk 决定哪些键被介绍给此计算，predicate 决定它们是否进入统计。积压的键不会因不带递增的 logit 而被提前丢弃，最大值记忆是数值稳定的重标度，不是剪枝阈值。

**分数来自键，乘上的却是值。** `attention_rescoring` 同时是走图的 rescoring 与一个带有状态的计算器。每批按头对该批 keys 算点积，点积经 `score_scale` 和 `log2e` 化为以二为底的 logit；拿同批键去调用 `value_lookup` 找出独立存储的 value 行，并写入对应的 `outputs` 头行。每头有自己的最大值、分母与值累加行。一 key 一个值行时，一行可服务多个查询头；但多头之间各自的分数与权重不共享，因此不能把输出当作一次普通内积的集合。

**RAM 一次走图可同时服务一块头的导航与输出。** `walk_` 的 rescoring 读到整个评分批次，头 0 的查询向量是主查询，排序仍按现有导航规则；其他头会重算自己的点积，并把点积汇总到性能统计用的结果中，使净距离反映 `maxₕ⟨qₕ,k⟩`。返回值里的 `maxₕ` 也进入前讲距离，仍决定前沿，不是最后的注意力加权值。多头工作不是一个池里彼此独立的注意力任务。

**RAM 的分片是像接力棒一样传递 carry，不是每片独立结束。** `ram_indexes::attend_if` 对每 token 调用一次 `attention.clear()`，把同一个可写输出、一个 carry 段和值查表传入各分片 `walk_`。一片结束后没有重新归一，下一片直接接着改前片的最大、指数和与值行。直到最后才 `finish()`。因此文档说“每条查询行一份 carry，以合并其他分支”，这里的复用指写出一份可延展的状态；不要误解为所有片独立归一后的拼接。

**GPU 合并是另一条通道。** `vram_merge_attention` 在若干已归一化输出与 carry 并存时，先算所有分片的最大 logit，再给每片一个修正系数；总权重是修正后的各片 partition，原分母不变时总权重就是一。仍然有两个关键点：原始 partial 已经除过本片分母，合并要除以新的总权重；返回的 carry 也描述真实联合集合的最大与指数和，这样新分支还可以继续加入。这与 `ram_index` 的 `values_step` 直接使用未归一化累加器不同层。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="usearch-f48-shard-merge" data-kind="state-diff" data-title="Flash 合并：两边已归一化，仍需要联合基准和各自的权重"></figure>

每个头有四块状态：评分阶段暂时保存 logit；两份记忆是 `maximum_score` 和 `partition`；已加权求和的值放在 `outputs`。C++ 的 `softmax_state_t` 只有最大与分母，但对数口径取决于阶段。在线循环里它以二为底；`finish()` 和扫描的 `close()` 再乘 `ln2` 返回自然对数。GPU 的合并内核也按自然对数读取和回写。C 结构的 `usearch_dense_softmax_state_t` 对应这两项，不承载逐键 logit 或逐维输出。

`attention_rescoring` 的行视图 `queries` 属于同一 token，依次是各头的 query；`outputs` 有相同形状，初始化清零，每个头占一行以保存未归一化的加权值。`carry` 按行对应最大与分母。`score_scale` 决定 logit 尺度，`value_lookup` 把键解析成同等维度且同等存储类型的值行，`status` 记录首次失败。分片版的 `shard_value_lookup` 与 `admits_t&` 随片切换键表，状态不随分片重建。调用方提供的 carry 非空时，该任务的最大值和分母由 `clear()` 重置；逐片在进程内传递由执行器管理。跨分支留存的 carry 则必须为同一查询与分区继续使用，调用方负责账本与输出关联，库不识别互不相关的分支。这个任务只能操作自己的 carry 这一行，不能靠传两块无关状态代替事故日志。

它只存最大与分母两个标量，不携带逐键 logit 表。还需要说明，非空外部 carry 只是可写的返回区，软件入口并不会把它当作已有的旧统计；`clear()` 会重新置初值，因此不应把输入和输出当成可以反复累计的同一份余额。判断使用的是预制好的调度上下文还是新增分支，必须看具体接口是否在调用前清空、是否提供额外的合并入口。单纯传入同一块 span 不构成合并协议，更不保证记忆正确。

每个头最后还有一份归一化行和对应的自然对数状态。归一化只改输出分母，对继续积累的下次输入则需要转回运行单位和保留联合分母。`active_k` 与独立的 `carry` 逐行对应，查错时需要区分没有参与的键、未被任何发布者持有的键、查找没有返回有效值行这些边界。

`carry` 不能由两个不相关向量现场变成一块可被合并的记忆；`cpp/README.md` 的例示把返回状态按行提供给调用方，但 C++ 入口不会替两个已调用的分支污染式累加。实际调用者必须自己或者经支持该行为的接口进行合并。也由于 carry 表达的是该头已经覆盖的键集合的摘要，两个重复覆盖相同节点的中间结果加起来不等价于原函数，应像对待有账本的集合状态那样检查分支范围。

输入中显式传入的 carry 若未空，在首次进入前由 `clear()` 对每一行统一置为浮点最低最大、分母为零，输出也清零。因此调用者可以先分配这个输出区，不必预先归零，前一次调用的值不是必须保留的输入。另一方面，当某个内部辅助入口用空 carry 时，RAM 利用遍历上下文创建同数量的工作状态；后续分片向同一内部对象写入。这比在每片各建一份状态再归一次更省控制步骤，却把跨片的正确性交给了同一个对象。读代码时要同时看这两条路径。

<figure class="wiki-viz" data-viz="usearch-f48-ram-clock" data-kind="sequence-diagram" data-title="RAM 分片 attend 时序：一个任务、一个可写状态、末次归一"></figure>

## 怎么实现的

### 1. 进入接口与主查询

`ram_index::attend` 要求 kernel 为 `nk_kernel_dot_k`，要求 `head_count` 非零且除尽 `queries.extent(0)`；输出形状须与查询行、维度一致，`carry` 单元数须精确匹配行数，输出必须存储连续。不满足就返回形状、配置或布局错误，未启动静默修补。进入后按头块切 queries；它是 `vector_view` 的行空间，横向保持 index 的维度。任务先清本行的状态和输出，然后调用 walk，第一条查询是 block 的第一头。`ram_indexes::attend_if` 还把值 lookup 用 `admit_k` 的索引适配成 `shard_value_lookup` 与可查键的谓词，再统一提交每行任务；执行器只是分派行，不是为每片故障无限重试。

### 2. 先保留调度，再读头

每批评分都有四槽形式的载体，但只按 `count` 看活通道。`scores` 里来自图的距离与点积有各自成员，内积既用于导航也被 attention 当键得分。头零使用现成 `scores`，因为导航本来就要计算，让主头不再重复做一遍。其他头用 `dense::scores` 计算其 query 行相对的相同 key 行；若为补偿型内核且不是头零，要按这一 head 自己的 query 算 `vector_norms`。补偿编码与归一化有差别：同一行归一小数不改变余弦方向某种直觉，不等于绕过实际补偿协议。

### 3. 过滤只筛折叠的列

折叠前，`fold_lanes_` 依据当前 lambda 的键：无谓词则将每个活通道收入，有谓词则批量调用一次准入，把认可槽位聚紧。先保留原下标 `lanes` 以便从 `head_scores` 取值，再让 value lookup 使用经过准入的键。所以如果第 j 个通道被拒，它仍然是导航路径的输入，不过不让任何 head 的 logit、最大值或值行变化。查询对 admitted 子集满足 softmax；与对一次性传入全部节点算出的分布不同，不会把“被拒绝者当权重零”同时保存它的 logit 仍用于最大值。`head_count × value width` 不对时，值 lookup 返回的宽度会触发 `shape_mismatch_k`；`status` 只保留首次错误，后面的批直接提前返回。

### 4. 八头为一组共享 value 的读取

对一个已指定头的组，内循环先准备该批次中各行的权重，每组最多八头，按头循环更新最大值。细节上 `maximum` 初值为 `state.maximum_score`，再看真准的 logit；修正以 `state.maximum_score - maximum` 求。对未准入 lanes 不更新最大值；枚举 `position` 只越过 `folded` 项。该组把每个头的值权重暂存到数组 `weights[position][head]`；最大变化记到 `corrections[head]`。向量循环把这些指数运算批处理，而不是每来一个节点便立刻让旧值乘以一个再次用标量求的 exp。`partition` 和输出使用的正是同一组修正，因此两个和不会误用不同最大尺度。组结束才进入下一个组，下一组再覆盖暂存量。

### 5. 数值上保稳，顺序上要严谨

代码先算 `maximum`，再从旧最大减新最大以得修正。最大值上升时 correction 小于或等于一，避免因为统一到新最大值后把旧分母无限放大；拿本批 logit 减去新最大，也避免直接 exp 巨大正数。logit 缩放是 `score_scale * log2e`，两个底不能混用。`invoke_under_target_` 让 `exp2_loop_` 在对应元素内核目标域运行；指数算出来的是 pre-normalized 权重，不等同于真实 softmax 概率，必须拿分母归一化。遇到浮点极限和域，不能把机制说明当作 IEEE 每个输入的无条件稳定保证。

### 6. 值再标度并融合

实际 `values_step` 先按 64 个列一个 chunk 把最多四个值行各自 cast 成 `f32` 暂存，随后每头先 scale 原目标行（若 correction 非一），再逐行以权重 blend。它用一个块一次放大、多复用，head 的结果分别写自己的行。这里的结果为：先乘 correction 得到新基准的旧和，再叠加本批权重乘 value。修正与权重都由以上状态产生，一个输出的不同列不会使用不同最大值。当 correction 为一时可跳过乘法，输出只 blending 新行；当本批只有首项或旧权重消失时，初始状态仍遵循递推。`assert` 约束输入 width 与 heads，不是用户份额控制。

### 7. 收尾与失败边界

正常走完，`finish()` 对每头用 `partition > 0 ? 1/partition : 0` 作归一因子，把 `outputs` 行乘上；并把二底 maximum 调回自然对数。若某个 head 没纳入项，混合和为零，`partition` 为 0 时显式以零缩放输出；不能把这次成功返回当成曾经有过有效 attention。`operator()` 开头检查 status、lookup 失败会早返回；`ram_index::attend` 在 walk 错、attention 状态错时还返回已有 attended 及相应状态，不继续执行归一或后续 token。可以继续检查统计，但不要假定失败矩阵已经可用。

### 8. 跨片顺序与并发形态

分片版 `attend_if` 的 `attend_token` 在单任务里遍历所有 `watermarks`。它每次使 shard_lookup 和 admits 的 `keys` 指向当前片，再用 `walk_` 继续同一个 `attention`；任务内的 `score_scale`、head_count 与配置共用来防止半途换尺度。对于入参为打包 f32，`outputs` 可以原位，否则在 context 中暂存，最后 `export_row` 写到外部转换格式。不假定因为写两个 shard，就能对同一个 carry 开两线程并行操作；cluster 路径可以分片并行，但接口采用不同的 partial 与合并结构。池中的 token 独立，它们拥有不同 carry 段，所以不同 token 才可占据不同线程。

### 9. GPU 各片的合成

`vram_nvidia_indexes` 的 `attend` 将两条边界明确起来：每片按自己的可见性提交 attend；分片输出和 carry 分别打包，靠事件依次同步后才读，再提交 `launch_merge_attention_` 与输出复制。合并内核按一行一 warp 组织，遍历所有 shard 求联合最大值，再按 `partition * exp2((mₛ−m最大)×log2e)` 求分片总权重。最终对每列先加 `share * partial`，最后写回联合 carry。它不会合并同一 index 里的每一对查询词，也不是把互相不相关的向量分支随意拼成概率分布；必须是同 query、同 head、同一选定的键集合的互斥分支。若分片结果没查到应有行，返回前还检查 missed，以免“更少键的权重和”被当成完整结果。

### 10. 精确扫描、构造与模糊剪枝

`ram_indexes::attend_if` 在 scan 模式经 `attention_sink` 对每列自己的 query 行做逐键在线 softmax；`keep` 从 candidate 的最终 distance 回得 logit，`close` 等全部片结束才归一。与图走版本不同，scan 中头间关系由每行一块软最大呈现，精确通路能覆盖所有发布行，却会读完其范围。两种入口共用 `softmax_state_t`，但读的是一个 token 多头走图叠加、或每列精确扫描等不同执行规则，明白反馈框架不可把两套结果互换使用。

## 一次操作里数据怎么变

设单头已加入集合的 `m=1`、`p=1`、`U=2`。这里 U 是已加权值之和，不在这里临时归一。新批的最大 logit 为 `m'`，本批每项相对 `m'` 的指数权为 `wⱼ`，旧状态修正为 `s=exp2(m−m')`。递推为 `p'=p s+Σwⱼ`、`U'=U s+Σwⱼvⱼ`。若 m' 升高，修正小于一，缩的是之前整个输出和分母，而不是只缩最大值字段。如果 m'=m，修正是一，无需重标度。初态最大为浮点最低值，此时分母的零与累加器同时更新，首次适用项即可累积，无需旧 logit 已是有限值。

一批多个 logit 并不逐一跑两阶段，而是先找批次最大，再同时计算批内权重与旧修正。`partition` 与对应 `U` 共用结果。旧权重不必逐个乘回去，只缩已经合并的和；等价来自指数的乘性。最后临时行才是 `U/p`。所以 m 改变而 p 与 U 不变，或只标定新最大却不缩旧输出，都不符合这里的机制。

数值上先选 `maximum`，再以 `maximum` 作基准求指数，修正和项的权重被同时计算。代码用 `weights` 按评分位置和头保存这批项，用 `corrections` 保存每头重标系数；`partition` 在乘修正后加上当前项才更新。输出和分母的共同缩放在函数调用位置上紧挨着，不足的一侧由状态检查阻止。最后返回值里的行除了除以自己的 `partition`，已经与所需和一致，没有把所有头部权重先在行上方差归一化再当成自己的总和。

而 Precision 边界并不改变信息量：这些批处理不再重读原始 value 来缩旧输出，因为旧和的组成部分已被压缩在输出矩阵的每个分量中；要撤销一个最大值，同样只改已经合并的前缀状态。新批与旧批之间的先后顺序在实数意义下不影响最终的归一化，浮点求和和指数底数的有限精度仍可能让它们的位级结果不同。

多个批次的边界属于调度，不属于数学权重。今天一批四项，明天一条一条送入，数学值相同时算出的总和一致；但一旦修改广度、过滤谓词或精确扫描范围，覆盖的键集合可能不同，最终权重自然不同。把“两批分步正确”与“所有节点都曾参与”分开验证，可以避免用在线公式掩盖图检索的覆盖问题。

跨片连续 carry 的变化可以看作上述递归沿用至下一片：第二片开始不清零，第一片的 m,p,U 原样输入，第二片分数批更新累计。GPU 独立分支解析则相反：每片已经知道自己的 m,p,U 与归一化 O=U/p。合成时最大取双方较大值，修正权重乘 p，再把各片加权后的 O 加总并除总权重。单步公式生成联合 p 与 U，而 carry 给未来调用继续。前者是顺着走图累计，后者已有归一化结果不能只做直接相加。两路最终若覆盖同样的元素、head 与 scale，在实数意义下应是同一加权和，各种有限精度效果和封锁范围需分开验证。

<figure class="wiki-viz" data-viz="usearch-f48-weight-clock" data-kind="curve-plot" data-title="递推中的值和：同一队 logit 逐步加入，最大值变化会改变尺度"></figure>

## 关键取舍

**数值稳定与统计完整性不同。** 在线形式省下重新计算所有旧 logit 的工作，但不能证明图找回全库最大值是正确的。如果你需要全量精确注意力，选消耗与覆盖不同的 exact 通路；如果图的召回率足够，减小广度也可能减少成本，而不会补回没看见的元素。尾项权重被压小在某种分布中常见，不构成源码保证；该库此算法没有自动丢弃尾项的优化环节。

**多头共走图，值行用缓存友好的分块。** 各头查询可能朝不同方向，导航聚合采用最大头得分，避免只为头零导航。另一方面，一次走图可以省其他头对候选的重复访问，不意味着每个头的分数都完全一样，也不能说一个 query 点上 value 只读一次就保证实际缓存只访问一单位。分值来自各个 query，缩放与修正、值行均可不同。

**时间域与显存域各有不同合同。** 单机 RAM 逐片串接在同一个可写 carry 上，内存状态较为集中；GPU 多片可以并行走图之后合并归一化行，调度与分片同步参与成本。不要按接口名 `attend` 断定所有后端同调度、同合并边界；传非空 `carry` 是否能并入别支，要沿实际入口与后端文档核对。走图选择引起的覆盖损失仍然存在，不因合并公式稳定而消除。

**组合分支时对齐范围与数值预算。** 同一 token 的各头共享走图，但输出是各头独立分布，必要分母、最大与分段输出要在组处理时准备。融合输出可能减少中间读写；接口明确偶发条件：无效 layout、缺失值或失败状态都可能使某些头根本没有完成。真实调用必须显式检查，而不能只看分配缓冲区是否非空。

## 边界与常见误解

- **先问“在合并哪一层的部分结果”。** RAM 的 `attend` 逐片送进来的是一个尚未归一的累加器与 carry，末次 finish；GPU 的 `vram_merge_attention` 合成的是已归一化的各片行，公式先按联合最大重权，再按新总权重除。同一段时刻不要混写为本页所有分片都是先并行归一后合并。
- **清单说“两分片合并按双方最大值”，真实输入还含 partition 与已归一化结果。** 只看旧最大会漏掉分配比例；只对两个中间行平均会错；反过来把每个 max 直接加也有误。成立条件为同一 row、同一 key/value 覆盖的互补分支，重跑同批可重复计权重，库不凭分支标识自动去重。
- **`score_scale` 并非索引的 `expansion_factor`。** 它决定 logit 的乘子，源码默认常用于缩放头维度；`expansion_factor` 影响送多少候选给评分。二者不在同一层。以二为底 logit 与自然 log 最大必须正确交换，不得把两者误调用同一个常量。
- **`carry` 不是每头临时数组的总名，也不是不消耗空间的魔法记录。** 它只存最大与分母两个标量，不携带逐键 logit 表。维持旧分支各项，仍需所有累加 `outputs`。修改共享输出前需已有正确无别名区间；多线程对同一 token 并发写同一份 carry 不构成库承诺。
- **在线累加不等于实现某一种剪枝。** 小概率尾部不是被阈值删除，而是照常乘 value 加进和；验证取舍时，应比较实际走图、predicate、scan 与设备执行的条件，且不能把例子数值当统计实测。

## 源码落点

1. `include/usearch/dense/types.hpp` 第 366–375 行，`softmax_state_t` 的两个成员；`c/usearch/dense_index.h` 第 2121–2135 行，对外 C 结构的最大与分母说明。
2. `include/usearch/dense/ram_index.hpp` 第 548–703 行：`attention_rescoring`、`clear`、`finish`、每批权重与重标度、谓词过滤、`values_step` 调用；第 4338–4372 行，`attend` 校验与任务循环。
3. `include/usearch/dense/ram_indexes.hpp` 第 1441–1560 行：shared carry 穿过多 shard 与导出；第 3060–3147 行：扫描的 `attention_sink`。
4. `include/usearch/dense/ram_metric.hpp` 第 3087–3120 行：`values_step` 一次扩行、每头 scale、逐行 blend。
5. `include/usearch/dense/vram_index.cuh` 第 2642–2678 行：仅 `vram_merge_attention` 的联合最大、权重份额、就地合并与写回 carry；`vram_nvidia_indexes.hpp` 第 1748–1805 行：窗口提交后合并和返回前检查。
6. `cpp/README.md` 第 513–525 行：每 token 多头 index、调用方拥有 `carry` 的示例，支持跨分支合并用例。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)，本地 RAM/VRAM 头文件为机制基准；本文数值手算样本不是实现输出的测试记录。
- [FlashAttention 论文，arXiv:2205.14135](https://arxiv.org/abs/2205.14135)：分块在线 softmax 与重标度的一般背景；是否用此论文、哪一实现走哪一 GPU 内核仍以 USearch 源码为准。
- 三条图的状态为简化单头递推。归一化前权重为 exp2(logit−当前最大项)，记前缀和；最小值点是连续示例，图中仅展示前六个值，不等同于实际分布曲线。

## 与主核 / AI 的关系

注意力矩阵或查询键/值分离存储的系统，常以不保存全部 logits 为目标。这里可借的工程思路是先把数值上共享的最大与分母做状态，再让计算器 live 的累加行按修正重标，而不把每次新评分当作独立归一化结果。上层若要把图找出的 attention 和另一次窗口、温度或另一头比较，必须对齐查询、头、key、score_scale 与是否已归一；这些不在一个 carry 的两个数里全部表达，分支组合由调用方和具体接口共同约束。

对智能体检索引擎，可以先用键查询定向挑候选，再用值生成表示或读取内容；若把注意力权重用于答案融合，应同时保留键、值关联和失败信息，不把只被导航未折叠的键当成零权重证据。服务端可以采用不同显存路径，在迁移、拆片及缓存分支合并时，应保留联合最大与分母或其可重组的等价信息，并在服务层测试有限精度与功能差异。不要把在线递推当作召回率或近似剪枝的自动保证。