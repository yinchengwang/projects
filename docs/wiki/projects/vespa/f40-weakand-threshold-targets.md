---
project: vespa
feature: weakand-threshold-targets
title: WeakAnd：弱与的阈值与探索目标
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/WeakAndItem.java
    symbols: [WeakAndItem, defaultTargetHits, targetHits, totalTargetHits, resolveTargetHits, toProtobuf, foldSegments, needsFolding, encodeThis, getItemType]
  - path: container-search/src/main/java/com/yahoo/prelude/query/SerializationContext.java
    symbols: [SerializationContext, contentShareOf, contentShare]
  - path: searchlib/src/vespa/searchlib/queryeval/intermediate_blueprints.cpp
    symbols: [WeakAndBlueprint, combine, sort, optimize_self, createIntermediateSearch, always_needs_unpack, set_matching_phase, get_replacement]
  - path: searchlib/src/vespa/searchlib/queryeval/wand/weak_and_search.cpp
    symbols: [WeakAndSearchLR, doSeek, doUnpack, initRange, updateThreshold, initial_wand_threshold, seek_strict, seek_unstrict]
  - path: searchlib/src/vespa/searchlib/queryeval/wand/weak_and_search.h
    symbols: [WeakAndSearch, createArrayWand, createHeapWand, create, getN]
  - path: searchlib/src/vespa/searchlib/queryeval/wand/wand_parts.h
    symbols: [Algorithm, solve_wand_constraint, check_wand_constraint, check_score, get_full_score, find_matching_terms, set_candidate, score_t, StopWordStrategy, MatchParams, DEFAULT_PARALLEL_WAND_SCORES_ADJUST_FREQUENCY]
  - path: searchlib/src/vespa/searchlib/queryeval/wand/weak_and_heap.h
    symbols: [WeakAndHeapT, WeakAndPriorityQueueT, SharedWeakAndPriorityQueueT, getMinScore, adjust, createHeap]
  - path: searchlib/src/vespa/searchlib/queryeval/wand/weak_and_heap.cpp
    symbols: [adjust, is_full, setMinScore]
---

# WeakAnd：弱与的阈值与探索目标

## 先讲个场景

你在做一个商品搜索，用户输入的是一句很长的口语化查询：「无线充电 手机支架 磁吸 快充 便携 桌面」。如果用普通的 `AndItem`，六个词必须全部命中，结果可能只有个位数——大部分商品描述里凑不齐这六个词；换成 `OrItem`，命中一个就返回，结果瞬间膨胀到几十万条，其中绝大多数只沾上一个「手机」，跟用户想要的磁吸无线充电支架相去甚远。Vespa 给出的默认形态是 `WeakAndItem`：它表现得像 Or——命中一个子项就能成为候选——但随着看到的命中越来越多，它逐渐变得像 And，只保留那些累计权重足够高的文档。类注释把它描述成一个 n-of-m 操作符：n 起初是 1，随着命中累积慢慢涨到 m。

这里有三个问题不读源码讲不清楚。第一，那个"攒够了就放行"的目标数到底是多少、谁定的——答案是 `defaultTargetHits = 100`，以及一个把全局目标按内容节点份额折算的 `resolveTargetHits`。第二，阈值不是一开始就固定不动的：搜索迭代器每解包一批命中，就把当前最好的 n 个分数喂给一个共享堆，堆把最低分回写成新的淘汰线，扫描过程中这条线会单调抬高——这就是"越到后面越像 And"的机制本体。第三，目标命中数不是白给的：n 越大，WAND 算法必须在倒排上跳得越深、算越多次距离，`targetHits` 与查询延迟是直接兑换关系。这一页就从 `WeakAndItem` 的字段讲到 C++ 侧的 `Algorithm::solve_wand_constraint`，把阈值怎么形成、探索目标怎么折算、扫描量怎么随 n 变化讲透。

再往前想一步：普通检索系统面对这种长查询通常只有两个极端——布尔与要求词词命中，召回太低；布尔或只要一个词命中，噪声太大。弱与把"命中几个词算够"变成一个可以随命中积累动态调整的连续量，恰好填在两个极端之间。Vespa 把它设成默认查询形态不是偶然的：真实用户查询本来就很少精确到一个词都不差，更多是"尽量多命中一些重要词"。理解这个出发点，后面所有关于阈值、权重、目标数的机制才不会显得是在堆参数。

## 一句话职责

`WeakAndItem` 在容器侧携带 `targetHits` / `totalTargetHits` 两个可选字段，经 `resolveTargetHits` 折算成每个内容节点的目标命中数随查询下发；内容侧 `WeakAndBlueprint` 把孩子与权重打包成 `WeakAndSearch`，后者维护一条由共享分数堆回写的动态 `threshold`，用 WAND 上界剪枝跳过不可能超过该阈值的文档，只把累计权重进入前 n 名的候选交给排序。

## 机制是什么

### 它不是 And 也不是 Or，而是一条会抬高的及格线

普通布尔节点对"命中"的判定是布尔的：And 要求所有孩子都命中，Or 只要一个。`WeakAndItem` 把判定换成了一条数值阈值。每个词项带一个整数权重，一篇文档每命中一个词项就累加一次权重，累加和超过当前阈值才算候选。关键在于这条阈值不是常量：系统一开始用一个很低的 `initial_wand_threshold`（至少为 1），随着不断有文档进入前 n 名的分数堆，堆把堆底（当前第 n 名的分数）回写成新的 `threshold`，之后的文档必须超过这条越来越高的线才能入围。所以早期命中一个词就能进，后期必须同时命中多个高权重词——"从 Or 渐变到 And"这句话描述的就是这条及格线的抬升过程。

### 目标命中数 n 是整个机制的旋钮

n 决定了两件事。其一，它决定分数堆的容量：`WeakAndBlueprint` 构造期按 n 建 `WeakAndPriorityQueue`，堆里始终保存当前最好的 n 个分数，堆底就是阈值。其二，它决定探索深度：`WeakAndSearch` 求值时用这条阈值去剪枝——只有估计上界超过阈值的文档集合才值得继续扫描。n 大，堆更难填满、阈值抬得慢，于是要扫更多倒排项才能凑够；n 小，阈值很快抬起来，扫描很快收敛。这就是"目标命中数与扫描量直接兑换"的结构原因。

默认的目标命中数是 100。这个值不在内容节点里写死，而是从容器侧的 `WeakAndItem.defaultTargetHits` 出发、经 `resolveTargetHits` 折算后随查询下发。理解这一点很重要：调参发生在查询项上，不是在建索引时；同一份索引可以用不同的 n 查询，而 n 改变的只是召回阶段的探索强度，不改变倒排数据本身。对长查询来说，n 是把"命中多少词算够"从布尔判断变成连续旋钮的关键——它让查询设计者能在高召回与低延迟之间按业务场景选点，而不是在 And 的全中与 Or 的任中之间二选一。

### 权重与孩子必须按下标对齐

`WeakAndBlueprint` 持有 `_weights` 向量，`addTerm` 时把孩子蓝图和权重同步追加。`sort` 是空实现，源码注释写明"顺序必须和 `_weights` 保持一致"——这是 WeakAnd 与 And/Or 最硬的一个区别：And/Or 可以按代价随意重排孩子，WeakAnd 一旦重排，权重就会错配到别的词项上。`optimize_self` 在按停用词策略删孩子时也必须同步 `_weights.erase`，否则同样错位。这条不变量贯穿 Java 与 C++ 两侧。

<figure class="wiki-viz" data-viz="vespa-weakand-threshold-fork" data-kind="flow-chart" data-title="WeakAnd 按权重累积过动态阈值的判定分叉：阈值如何随分数堆抬高"></figure>

### 它不解决什么

它不做最终排序——进入前 n 名只是召回，`WeakAndBlueprint::always_needs_unpack` 保证命中带着特征进入后续排序相位，真正打分由 rank profile 完成。它也不保证每个词项都命中：这正是弱与的语义。它不做全集群统一的目标分配——容器只下发折算后的每节点目标，跨节点归并时目标可能略有偏差。`optimize_self` 只负责按停用词策略删孩子，不做 And/Or 那种拍平归并，因为 `WeakAndItem` 继承不可约复合节点。

## 数据结构长什么样

### WeakAndItem 的两个可空字段与三优先级

`WeakAndItem` 用两个 `Integer` 字段表达目标：`targetHits`（每节点目标）与 `totalTargetHits`（全集群目标），都为 `null` 时表示没设。类里有个常量 `defaultTargetHits = 100`，注释写得很清楚——如果都没设，就用 100。`resolveTargetHits(SerializationContext)` 的判定顺序是：先看 `targetHits`，非空直接返回；再看 `totalTargetHits`，非空就调用 `context.contentShareOf(totalTargetHits)` 按当前内容节点的份额折算；最后才回落默认 100。字段用 `Integer` 而非 `int` 是有意的——`null` 是"没设"的信号，与显式设 0 区分开。老 API `getN()` / `setN()` / `nIsExplicit()` 已标记废弃，但仍在用同一组字段，`getN()` 在 `targetHits` 非空且大于 0 时返回它，否则回落到 100。

### 序列化：压缩整数加一个空串

`encodeThis` 先调父类写孩子，再用 `IntegerCompressor.putCompressedPositiveNumber(resolveTargetHits(context), buffer)` 写目标数，然后 `putString("", buffer)` 写一个空索引名。`toProtobuf` 写的是 `ItemWeakAnd`，`setIndex("")` 加 `setTargetNumHits(resolveTargetHits(context))`，再逐个写孩子。也就是说，目标命中数在容器侧就已经折算完毕，下发到内容节点的是一个确定的每节点整数——内容节点不会再按自己的节点数重算。对老协议兼容的还有 `foldSegments()` / `needsFolding()`：若孩子里有 `SegmentItem` 且其 `shouldFoldIntoWand()` 为真，`encode` 会先把这些段摊平成普通词项再序列化，避免段节点在 C++ 侧无法被 WAND 识别。

### Blueprint 侧：分数堆、上界与相位

`WeakAndBlueprint` 的关键字段是 `_scores`（`WeakAndPriorityQueue` 指针）、`_n`、`_weights`、`_stop_word_strategy` 与 `_matching_phase`。`_scores` 是跨多个搜索迭代器共享的堆，接口 `WeakAndHeapT` 只暴露三件事：`adjust` 接受一批新分数、`getMinScore` 返回当前阈值、`getScoresToTrack` 返回容量 n。实现 `WeakAndPriorityQueueT` 用 `vespalib::PriorityQueue`，`adjust` 在堆未满时直接 push，满了且新分数大于堆底时 push 再 pop 堆底，最后 `setMinScore(_bestScores.front())`。另有 `SharedWeakAndPriorityQueueT` 用互斥锁包住 `adjust`，供多线程场景使用。`createHeap(scoresToTrack, thread_safe)` 按 `thread_safe` 选择两种实现。

`WeakAndHeapT` 的构造还藏着一个边界细节：当 `scoresToTrack == 0` 时，它把 `_minScore` 初始化成 `numeric_limits<ScoreT>::max()` 而不是 0。这样即便 n 被设成 0，`getMinScore()` 返回的也是一个不可能被超过的门槛——配合迭代器 `initRange` 里 `_n == 0` 直接 `setAtEnd()`，形成双保险。换句话说，n 的取值从 0 到上千有完整的语义覆盖：0 是"不产生候选"，小值是"宽松召回"，默认值 100 是经验折中，大值则把弱与推向近似全匹配。

### 迭代器侧：双堆、算法状态与动态阈值

`WeakAndSearchLR` 是实际求值的模板类，持有 `VectorizedIteratorTerms _terms`、`DualHeap<FutureHeap, PastHeap> _heaps`、`Algorithm _algo`、`score_t _threshold`、`MatchParams _matchParams`、`std::vector<score_t> _localScores`、常量 `_n` 与 `_readonly_scores_heap`。`_heaps` 把词项分成 future（还没到当前候选文档）和 past（已经越过）两组，`Algorithm` 用它们维护当前候选的上界。`score_t` 是 `int64_t`——Vespa 的 WAND 分数是整数，不是浮点。`WeakAndSearch::create` 按孩子数分流：少于 128 个词项用数组堆 `createArrayWand`，否则用二叉树堆 `createHeapWand`，再各按 strict 标志实例化四个模板。这一层把前面所有配置（目标数、权重、停用词策略、严格性、相位）汇成一个可 seek 的迭代器：配置在构造期定死，之后只有阈值随命中动态变化，不会回头改词项或权重。分数堆作为跨迭代器共享状态，靠 `scoresAdjustFrequency` 的批量回写把多线程竞争压到每 4 篇命中一次。

<figure class="wiki-viz" data-viz="vespa-weakand-score-heap-state" data-kind="collection-state" data-title="共享分数堆随扫描推进逐项累积、堆底回写为阈值的状态"></figure>

## 怎么实现的

### 第一步：容器侧折算目标数并随树下发

用户在 YQL 里写 `weakAnd(...)`，解析器造出 `WeakAndItem`。序列化时，`resolveTargetHits` 把 `targetHits` / `totalTargetHits` / 默认 100 三选一折算成整数，写进 protobuf 的 `ItemWeakAnd.targetNumHits`。`contentShareOf` 的实现按当前内容节点的数据份额把全局目标缩小——这意味着同一条查询发到大小不同的分片，各节点的 n 可能不同，小分片拿到的目标更小。折算发生在下发前而非节点侧，好处是内容节点拿到的是一个确定值，不必知道集群拓扑。

### 第二步：内容侧重建带权重的蓝图

反序列化的 `proto_tree_converter` 把 `ItemWeakAnd` 还原成 WAND 节点，`BlueprintBuilderVisitor` 调 `buildWeakAnd` 造 `WeakAndBlueprint`，逐孩子 `addTerm(bp, weight)`——加孩子与加权重是同一个动作，保证下标对齐。构造期还按 n 建堆：`_scores = WeakAndPriorityQueue::createHeap(n, thread_safe)`。`WeakAndBlueprint::combine` 用饱和加法 `sat_sum` 估算命中量，若并集估计小于 n 就用它，否则取 `(n + or_est + 1) / 2` 作为折中估计——这个估计影响优化期排序，但不改变阈值语义。

### 第三步：初始阈值与剪枝上界

`WeakAndSearchLR` 构造时用 `initial_wand_threshold(scorer, terms, matchParams.stop_words)` 设定 `_threshold`。若停用词策略开启自动调整，它扫描所有词项，取"命中距离最小"那个词的最大分数；否则返回 0。最后 `std::max(score_t(1), score)` 保证阈值至少为 1——这是"命中一个低权重词就能入围"的起点。搜索过程中，`Algorithm` 用 `_upperBound`（当前已命中词项的最大分数和）与 `_maxUpperBound`（把 future 词项的最大分数也加上）做两道剪枝：上界已经够高就直接求精确分；连理论最大上界都不够，就继续跳到下一个候选文档。

### 第四步：solve_wand_constraint 的推进循环

`doSeek` 先 `updateThreshold(_matchParams.scores.getMinScore())`——只升不降，把堆底的最新值变成硬门槛——然后按 strict 走 `seek_strict` 或 `seek_unstrict`。核心在 `Algorithm::solve_wand_constraint`：当 `_upperBound` 没超过阈值时，若 `_maxUpperBound` 已超过，说明"再推进一个词项就可能够"，于是 `step_optimal_term` 把 future 堆里贡献最大的词项 seek 到候选并累加分数；否则调 `step_candidate` 换到下一个候选文档。循环直到上界过线或没有 future 可推进。`check_wand_constraint` 是它的非 strict 变体，不允许换候选。这套逻辑让 WAND 跳过大量"命中词很少、分数注定不够"的文档，而不是逐篇算分。

### 第五步：解包时累积分数并回写阈值

`doUnpack(docid)` 先让 `_algo.find_matching_terms` 找齐所有命中词项。若堆不是只读，取 `_algo.get_upper_bound()` 放进 `_localScores`；累积到 `scoresAdjustFrequency`（默认 `DEFAULT_PARALLEL_WAND_SCORES_ADJUST_FREQUENCY = 4`）条时批量调 `scores.adjust(_localScores)` 并清空。批量而非逐条回写是为了摊薄共享堆的锁与原子开销。堆的 `adjust` 把新分数塞进前 n 名，堆满后只有优于堆底的分数才能替换，`setMinScore(front)` 抬高阈值——下一次 `doSeek` 的 `updateThreshold` 就会读到这条新线。

### 第六步：相位决定堆是否可写

`WeakAndBlueprint::set_matching_phase` 把相位记进 `_matching_phase`。`createIntermediateSearch` 里 `readonly_scores_heap = (_matching_phase != MatchingPhase::FIRST_PHASE)`：第一阶段堆可写，靠命中不断抬高阈值；后续阶段只读，用第一阶段定下的原始最小分，不再随本阶段命中改变。源码注释写明这样做是为了保证后续相位能重现第一阶段认定的同一批命中集合——否则第二阶段用被抬高的阈值会漏掉一些第一阶段进过前 n 名的文档。这是"一次召回、多相排序"能自洽的关键。

### 第七步：停用词策略与孩子裁剪

`optimize_self` 在第一次优化时按 `StopWordStrategy` 裁孩子：`should_drop(child_est)` 为真就把命中估计过大的词项（典型的"的""手机"这类高频词）记入 drop 列表，然后逐个 `removeChild(idx)` 并同步 `_weights.erase(begin + idx)`。它保留估计最小的那个孩子——除非 `allow_drop_all()` 为真。`should_drop` 的阈值 `to_abs` 可按绝对条数或按文档总数比例表达；`allow_drop_all` 控制能否把所有孩子删光。裁掉高频词既省扫描，又避免它们用高 estHits 把 ADJUST 距离拉歪。

### 第八步：n 为零与退化的边界

`initRange` 里若 `_n == 0`，直接 `setAtEnd()`——目标为零意味着不产生任何候选，迭代器立即结束。`get_replacement` 在孩子数为零时返回 `EmptyBlueprint`、为一时把唯一孩子提上来。`createFilterSearchImpl` 走 `create_atmost_or_filter`：当 WeakAnd 被用作过滤器时，它退化成"最多命中若干子项"的 Or 过滤，不再维护分数堆。这几条边界说明 WeakAnd 的"权重累积"只在有至少两个孩子、n 大于零的召回路径上才成立。

<figure class="wiki-viz" data-viz="vespa-weakand-target-curve" data-kind="curve-plot" data-title="目标命中数放大时召回与倒排扫描量的权衡曲线"></figure>

## 一次操作里数据怎么变

设一个三分片集群，全局 `totalTargetHits = 300`，某内容节点数据份额为 0.33。看这条查询走完各阶段时，目标数与阈值怎么变。

1. **容器折算**：`resolveTargetHits` 发现 `targetHits` 为空、`totalTargetHits = 300`，调 `contentShareOf` 折成 99，写进 `ItemWeakAnd.targetNumHits=99`。这个 99 随查询树下发，节点侧直接用它建堆。
2. **蓝图构建**：`buildWeakAnd` 造出带 6 个词项、各带权重的 `WeakAndBlueprint`，`_scores` 是容量 99 的堆（此时空），`_n = 99`，初始 `_threshold = 1`。
3. **首次推进**：`doSeek` 把 `_threshold` 更新为 `getMinScore()`——堆空时该值为 0（`scoresToTrack != 0` 时初值 0），所以阈值仍是 1。`solve_wand_constraint` 用 `initial_wand_threshold` 起步，命中一个词就返回候选。
4. **累积回写**：前 4 个候选解包后，`_localScores` 攒够 4 条，`scores.adjust` 把分数塞进堆；堆未满，`getMinScore()` 仍是 0。直到第 100 个候选后堆满，堆底变成第 99 名的分数（比如 3），`setMinScore(3)`，`_threshold` 升到 3。
5. **剪枝生效**：此后的 `doSeek` 用 3 当门槛，只有 `_upperBound >= 3` 的候选才继续算分——只命中一个低权重词的文档被跳过，扫描量明显下降。这就是"命中越多越像 And"的可观测点。
6. **相位切换**：进入第二阶段，`readonly_scores_heap = true`，堆不再被本阶段命中改写，阈值锁在第一阶段定下的值，保证两阶段看到同一批候选。这一锁定很重要：如果第二阶段继续用被本阶段命中抬高后的阈值，那些第一阶段勉强进过前 99 名、但第二阶段打分时权重更低的文档就会被误挡在外，导致首轮召回与重排结果不自洽。源码注释把这条设计意图写得明白——后续相位只用原始最小分，不再由迭代器更新堆。

把数据形态连起来复盘一次：容器侧的一个 `WeakAndItem`（两个可空整数字段）被折算成 protobuf 里的一个 `targetNumHits=99`；内容节点把它变成一个容量 99 的空堆和一条阈值为 1 的判定线；扫描过程中分数一批批进堆，堆底从 0 抬到 3，阈值随之从 1 抬到 3；在第二阶段这条线被冻结，带着前 99 名候选的 match data 进入排序。全程没有改动倒排数据、没有重排词项权重，唯一的变量是那条单调抬升的阈值线——这正是弱与能用一套机制覆盖"命中一个就进"到"必须多词命中"全谱系的原因。

整条链里最值得记住的是**阈值单调不降**：`updateThreshold` 只在新值更大时赋值，`adjust` 只在分数优于堆底时替换。这两处共同保证门槛只会抬高，不会因某个高分文档之后来了一个低分文档而回退——这正是"逐渐收紧"能够成立的前提。

## 关键取舍

**n 大 vs 扫描量。** n 越大，堆越难填满、阈值抬得越慢，WAND 上界剪枝越晚生效，扫描的倒排项越多；n 越小，阈值很快抬高，扫描省但可能漏掉需要多词命中才凸显的好文档。默认 100 是经验值，`totalTargetHits` 让分布式场景按份额把全局目标摊到各节点。

**严格 vs 非严格推进。** `seek_strict` 用 `solve_wand_constraint`，允许 `step_candidate` 换候选文档，召回完整；`seek_unstrict` 用 `check_wand_constraint`，只在当前候选上推进词项，省 but 可能停在不完整命中的文档上。选哪种由蓝图 `strict()` 决定。

**批量回写 vs 实时阈值。** `_localScores` 攒够 4 条才 `adjust`，摊薄了共享堆的锁与原子开销，代价是阈值有最多 4 篇候选的滞后——这段窗口内分数堆还没反映最新命中，门槛略松。

**裁剪高频词 vs 保召回。** `StopWordStrategy` 删掉命中估计过大的词项能省大量扫描，但它假设高频词区分度低；对"手机"这种既高频又可能是核心意图的词，误删会伤召回。`allow_drop_all` 这个开关就是给"宁可不删"留的退路。

## 边界与常见误解

- **以为 targetHits 是全局返回条数，其实是每节点目标。** `resolveTargetHits` 优先用显式 `targetHits`，其次 `contentShareOf(totalTargetHits)`，最后才是默认 100。容器下发的是折算后的整数，节点侧不再重算。

- **以为阈值是常量，其实由共享分数堆动态回写。** 堆满后 `setMinScore(front)` 把第 n 名分数写成新门槛，`doSeek` 的 `updateThreshold` 只升不降。这是"从 Or 渐变到 And"的机制本体。

- **以为 WeakAnd 会像 And/Or 那样按代价重排孩子，其实 `sort` 是空实现。** 注释写明顺序必须与 `_weights` 对齐；`optimize_self` 删孩子时也必须同步 `_weights.erase`，否则权重错配。

- **以为 `n == 0` 表示"不限制"，其实它立即结束搜索。** `initRange` 里 `if (_n == 0) setAtEnd()`，与向量检索里"k=0 表示不限制"的约定正好相反。

- **以为分数是浮点，其实 `score_t` 是 `int64_t`。** WAND 全程用整数上界做剪枝，`initial_wand_threshold` 用 `std::max(score_t(1), score)` 保证至少为 1。用浮点直觉去推阈值会有偏差。

- **以为后续排序相位会继续收紧阈值，其实堆在相位切换后变只读。** `set_matching_phase` 让 `readonly_scores_heap` 为真，后续相位用第一阶段的原始门槛，避免两阶段看到不同候选集。

- **以为"命中一个词就进结果"，其实进了还得过排序。** WeakAnd 只保证进入前 n 名候选，`always_needs_unpack` 把特征交给后续 rank profile 打分；命中词少但权重高的文档未必排得靠前。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/prelude/query/WeakAndItem.java` | `WeakAndItem` | 两字段、默认 100、三优先级折算与序列化 |
| `container-search/src/main/java/com/yahoo/prelude/query/SerializationContext.java` | `contentShareOf` | 按内容节点份额折算全局目标 |
| `searchlib/src/vespa/searchlib/queryeval/intermediate_blueprints.cpp` | `WeakAndBlueprint` | 建堆、权重对齐、停用词裁剪、相位只读 |
| `searchlib/src/vespa/searchlib/queryeval/wand/weak_and_search.cpp` | `WeakAndSearchLR` | 动态阈值、strict/unstrict 推进、批量回写 |
| `searchlib/src/vespa/searchlib/queryeval/wand/weak_and_search.h` | `WeakAndSearch` | 按词项数与 strict 分派四种实现 |
| `searchlib/src/vespa/searchlib/queryeval/wand/wand_parts.h` | `Algorithm` | WAND 上界剪枝与候选推进 |
| `searchlib/src/vespa/searchlib/queryeval/wand/weak_and_heap.h` | `WeakAndHeapT` | 分数堆契约、共享与线程安全两版 |
| `searchlib/src/vespa/searchlib/queryeval/wand/weak_and_heap.cpp` | `adjust` | 堆满后择优替换并回写堆底分数 |

## 参考

- [Vespa 文档：使用 weakAnd 与 targetHits](https://docs.vespa.ai/en/using-wand-with-vespa.html)：目标命中数的语义与长查询调优入口。
- [Vespa 文档：查询语言中的弱与操作符](https://docs.vespa.ai/en/query-language.html)：`weakAnd` 的写法与布尔连接符对照。
- [Vespa 源码：weak_and_search.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/queryeval/wand/weak_and_search.cpp)：动态阈值与 WAND 推进的实现。

## 与主核 / AI 的关系

WeakAnd 是"召回阶段可调质量旋钮"的典型：n 直接把召回率与扫描延迟绑在一起，阈值单调抬升让长查询在保持高召回的同时抑制噪声。对 AI 检索与 RAG，用户查询往往混着关键词、近邻与过滤条件，`weakAnd` 让"命中部分词即可"成为默认形态，而不需要应用侧自己拼一堆 Or。

五条工程启示：其一，**阈值要单调**——只升不降才能表达"逐渐收紧"，回退会让结果不稳定。其二，**目标要按份额折算**——分布式场景里全局目标与单节点目标必须分开，否则每个分片都按全局值工作会放大开销。其三，**高频项要可裁**——停用词策略把"区分度低的词"变成可配置的裁剪，而不是硬编码词表。其四，**权重与孩子要同序**——任何按位置对齐的两组数据，重排时必须同步，这是最容易踩的错位坑。其五，**共享状态要批量更新**——4 条一批回写堆，用一点阈值滞后换掉大量锁竞争，是高 QPS 下的现实取舍。
