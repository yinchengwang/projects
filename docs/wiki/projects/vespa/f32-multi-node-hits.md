---
project: vespa
feature: multi-node-hits
title: 多节点命中分配：totalTargetHits与minTargetHits
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java
    symbols: [NearestNeighborItem, totalTargetHits, minTargetHits, targetHits, resolveTargetHits]
  - path: container-search/src/main/java/com/yahoo/prelude/query/SerializationContext.java
    symbols: [SerializationContext, contentShare, contentShareOf]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/rpc/ProtobufSerialization.java
    symbols: [serializeSearchRequest, createSearchRequestBuilder, contentShare, SerializationContext]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/InterleavedSearchInvoker.java
    symbols: [sendSearchRequest, contentShare, invokerContentShare]
  - path: container-search/src/main/java/com/yahoo/search/searchers/ValidateNearestNeighborSearcher.java
    symbols: [validate, totalTargetHits, minTargetHits]
---

# 多节点命中分配：totalTargetHits与minTargetHits

## 先讲个场景

你的 Vespa 应用有 5 个内容节点，每个节点只持有一部分文档。你想让一次向量查询总共召回 100 个近邻，于是自然地问：能不能写 `targetHits:100`？能，但那意味着**每个节点**都各自搜 100 个，5 个节点合计 500 个候选被归并——超出你的预期 5 倍，延迟也跟着涨。反过来，如果你想让系统按各节点实际持有的内容比例来分摊，让大分片多搜、小分片少搜，同时又不让小分片因为内容太少而「几乎不搜」，就需要另一套参数：`totalTargetHits` 声明全局总数，`minTargetHits` 给每个节点兜底。这一页讲的就是这套「全局总数 → 按份额切段 → 保底托住」的分配机制。它解决的是一个很实际的部署问题：分片不均匀时，如何让每个节点的探索深度既反映它持有的数据量，又不至于浅到拉低整体召回。理解这一页之后，你会明白为什么 Vespa 要求 `targetHits` 与 `totalTargetHits` 二选一——它们是两套完全不同的分配口径。

## 一句话职责

`totalTargetHits` 与 `minTargetHits` 是 `NearestNeighborItem` 上的一对全局命中数参数：前者声明整次查询期望的总命中数，后者保证每个内容节点的最低探索规模；容器在序列化期用 `SerializationContext.contentShareOf` 把总数按内容份额摊到各节点，再用 `Math.max` 以保底数托住，最终落到每个节点上仍是一个 per-node 的 `targetNumHits`。

## 机制是什么

### 单节点口径与全局口径的分工

`NearestNeighborItem` 同时持有 `targetHits` 与 `totalTargetHits` 两个 `Integer` 字段，但它们互斥。`targetHits` 是单节点口径：写 10 就是每个节点各收 10 个，节点越多总候选越多。`totalTargetHits` 是全局口径：写 100 表示整次查询期望 100 个，容器按各节点的 `contentShare` 分摊，大节点多摊、小节点少摊。为什么要分两套？因为部署形态不同：单节点或均匀分片时，手写 per-node 目标最直观；多节点且分片大小不一的时候，全局口径省心，让系统按实际数据量分配。`ValidateNearestNeighborSearcher.validate` 把守这条边界——两者同时设会返回「cannot have both targetHits and totalTargetHits set」，意为容器拒绝混用口径，避免两套分配逻辑打架。

### contentShare 从哪里来

分配的输入是 `contentShare`——「当前查询在本节点上要查的内容占整个查询组全部内容的比例」。`SerializationContext` 持有这个 `double`，工具方法 `contentShareOf(value)` 的实现是 `(int)Math.ceil(value * contentShare)`：乘份额后向上取整。份额来自分发层：`SearchInvoker.search(query, contentShare)` 把份额作为参数往下传，`InterleavedSearchInvoker` 在广播时把它乘以每个 invoker 自身的份额再下发；到了 RPC 层，`ProtobufSerialization.createSearchRequestBuilder` 用 `new SerializationContext(contentShare)` 构造上下文，再调 `queryTree.toProtobufQueryTree(context)` 序列化查询树。也就是说，同一份查询会被序列化成 N 份，每份带不同的 `contentShare`，摊出不同的 `targetNumHits`。这不是近似计算，而是分发层已知的精确比例。

### 两轮分配：先摊份额，再托保底

`resolveTargetHits` 的实现只有几行，把两轮分配写得很清楚。第一轮：`context.contentShareOf(totalTargetHits)` 把全局总数按份额摊到本节点。第二轮：`Math.max(minTargetHits, 摊值)` 用保底数托住结果。这里的 `minTargetHits` 若没设，默认取 100，注释写明「确保至少有一些探索」。为什么要第二轮？因为第一轮在小分片上会摊出很小的值——假设某节点只占 1% 内容，`totalTargetHits=100` 摊下来只有 1，图搜索只找 1 个近邻，这部分召回几乎为零。保底把它托到至少 100，让小分片也「像样地搜」。这两轮顺序不可换：先摊后托，才能让大节点按真实份额多搜、小节点被兜底。

### 保底不是第三个目标口径

一个常见误解是把 `minTargetHits` 当成独立的第三个目标数。它不是。`minTargetHits` 只在 `targetHits` 为空、`totalTargetHits` 非空时参与计算；显式写 `targetHits` 时，`resolveTargetHits` 第一分支直接返回 `targetHits`，保底被完全绕过。同时，`ValidateNearestNeighborSearcher.validate` 还检查 `minTargetHits` 不能大于 `totalTargetHits`——否则保底反超总数，分配失去意义。理解这一点，就能把它定位成「全局分配路径的下限保护」，而不是一套独立的探索目标。

<figure class="wiki-viz" data-viz="vespa-multinode-hit-segments" data-kind="array-segments" data-title="全局目标按内容份额切段并先发保底再发余量的布局"></figure>

## 数据结构长什么样

### 三个字段与互斥关系

`NearestNeighborItem` 中与命中数相关的字段是 `targetHits`、`totalTargetHits`、`minTargetHits`，都是 `Integer` 且初值为空（保底甚至没有默认值字段，默认值 100 写在 `resolveTargetHits` 内）。三者的合法组合只有两种：其一，只设 `targetHits`；其二，设 `totalTargetHits`，可选地设 `minTargetHits`。非法组合有三类：两者都不设、两者都设、`minTargetHits > totalTargetHits`，全被校验器挡下。这组字段的数据结构本身不做约束——它是校验器与序列化逻辑共同赋予它们语义。字段都通过 getter（`getTargetHits` / `getTotalTargetHits` / `getMinTargetHits`）暴露给校验与序列化代码，写入口是 `setTargetHits` / `setTotalTargetHits` / `setMinTargetHits`，由 `YqlParser` 在解析注解时调用。`VespaSerializer` 在把内部查询树还原成 YQL 文本时用这些 getter 把值写回注解，因此三个字段要能无损往返——这也是它们用 `Integer`（可空）而不是 `int`（默认 0）的原因：空值必须能与「显式设了 0」区分开，否则序列化往返会丢掉「用户到底有没有设这个参数」的信息。

### contentShare 的持有者 SerializationContext

`SerializationContext` 是一个不可变的小对象：唯一字段 `private final double contentShare`，构造器接收它，`contentShareOf` 用它计算。类还提供一个 `ignored()` 静态方法，返回 `contentShare=1.0` 的上下文——用于不需要追踪内容份额的场景（例如 `ProtobufSerialization` 里文档摘要请求的序列化，注释写明「Not necessary to track content share for docsum requests」，见 `ProtobufSerialization` 中 `SerializationContext.ignored()` 的调用）。这个设计把「是否做份额分配」变成一个参数选择，而不是两套序列化代码：搜索请求传真实份额，其他请求传 1.0，`resolveTargetHits` 里的 `contentShareOf` 自然退化为恒等（向上取整后仍是原值）。

### 分发层的份额传递

`SearchInvoker` 的 `search(Query, double contentShare)` 与 `sendSearchRequest(Query, double contentShare, Object context)` 把份额作为方法参数一层层传下去。`InterleavedSearchInvoker` 的 `sendSearchRequest` 在广播时计算 `contentShare * invokerContentShare(invoker, group)`——总份额乘以当前子 invoker 在组内的份额，得到发给该子 invoker 的最终份额。`RpcSearchInvoker` 再把它交给 `serializeSearchRequest`，后者构造 `SerializationContext` 并序列化查询树。这条参数链说明：份额不是猜测或配置，而是分发拓扑实时算出的比例，每次查询按目标节点集合动态确定。

### 落到节点后的 per-node 整数

无论走哪条口径，最终写进 protobuf 的都是 `targetNumHits` 一个整数：`toProtobuf` 调 `setTargetNumHits(resolveTargetHits(context))`。内容节点侧拿到的是 `NearestNeighborTerm._target_num_hits`，构造 `NearestNeighborBlueprint` 时变成 `_target_hits`。也就是说，全局分配只发生在容器序列化期，核内完全看不到 `totalTargetHits`/`minTargetHits` 的概念——它只看到摊好的 per-node 目标，然后按 f31 讲的链路驱动探索。这种「上游分摊、下游统一」的分层让核内实现保持简单：所有节点跑同一套图搜索代码，差异只体现在传入的 k 值上。

<figure class="wiki-viz" data-viz="vespa-multinode-hit-depth-diff" data-kind="state-diff" data-title="只设总数与加设保底时小分片探索深度的差异"></figure>

## 怎么实现的

### 解析期：注解填进三个字段

`YqlParser` 解析 `{totalTargetHits:100, minTargetHits:20}nearestNeighbor(...)` 时，把两个注解分别读成整数，调用 `setTotalTargetHits` 与 `setMinTargetHits` 填进项。常量 `TOTAL_TARGET_HITS = "totalTargetHits"` 与 `MIN_TARGET_HITS = "minTargetHits"` 定义在 `YqlParser`，是注解名匹配的依据。`VespaSerializer` 在反向序列化（把内部查询树还原成 YQL 文本）时用 `getTotalTargetHits()` / `getMinTargetHits()` 把值写回注解，保证往返一致。注意解析期只做「填字段」，不做合法性判断——值可以暂时为 0 或负数，交给校验器统一拦。

### 校验期：三条规则挡住误用

`ValidateNearestNeighborSearcher.validate` 对这三个字段做三项检查。第一，`targetHits` 与 `totalTargetHits` 不能同时非空；第二，两者也不能同时为空；第三，若给了 `totalTargetHits`，它必须 ≥1，且若同时给了 `minTargetHits`，后者不能大于前者。三条规则覆盖「口径混用」「无目标」「保底反超」三类手误。校验发生在查询下发之前（searcher 带 `@Before(GroupingExecutor.COMPONENT_NAME)` 注解），有错直接返回带错误的 `Result`，不再往下走链。这意味着非法的组合永远不会到达 `resolveTargetHits`——后者可以放心假设输入合法，只管分配。

### 分发期：为每个目标节点算 contentShare

`SearchInvoker.search(query, contentShare)` 接收分发层算出的份额。`InterleavedSearchInvoker.sendSearchRequest` 在广播路径上把份额乘以子 invoker 的组内份额，`RpcSearchInvoker.sendSearchRequest` 再把它交给 `serializeSearchRequest`。`ProtobufSerialization.createSearchRequestBuilder` 执行关键一步：`var context = new SerializationContext(contentShare);` 然后 `builder.setQueryTree(queryTree.toProtobufQueryTree(context))`。同一棵查询树被序列化 N 次，每次用不同的 context——这就是「一份查询、N 份目标数」的实现方式。`newSerializationWillBeSimilar` 还做了优化：若新份额与缓存份额差异小于 5%，复用上一次序列化结果，避免重复分配（见 `RpcSearchInvoker`）。

### 序列化期：resolveTargetHits 的两轮分配

对每个节点的序列化，`resolveTargetHits(context)` 依次执行：若 `targetHits` 非空直接返回；否则要求 `totalTargetHits` 非空（为空抛 `IllegalStateException("targetHits or totalTargetHits must be set before this is serialized")`）；取 `minTargetHits`（为 null 则 100）；返回 `Math.max(minTargetHits, context.contentShareOf(totalTargetHits))`。`contentShareOf` 是 `Math.ceil(value * contentShare)`。这两轮分配的结果是一个 `int`，写进 `setTargetNumHits`。向上取整保证小份额不会因截断变成 0；`Math.max` 保证结果不低于保底。两处加起来，就是「摊不匀也不至太浅」的数学保证。

### 节点侧：摊好的整数进入图搜索

内容节点的 `NearestNeighborBlueprint` 拿到摊好的 `targetNumHits`，构造 `_target_hits` 与 `_adjusted_target_hits`。从这里开始，f31 描述的链路原样适用：`perform_top_k` 用 k 与 `k + explore_additional_hits` 搜图，`search_layer_helper` 以距离门槛决定何时停。全局分配参数到此为止，核内不会再看到它们。这个分层是理解两页关系的钥匙：f31 讲「per-node 目标怎么驱动探索」，f32 讲「per-node 目标怎么从全局总数摊出来」。两者串起来才是完整的「用户写总数 → 图里搜多深」的因果链。

### 摊不匀在归并时暴露

各节点搜完后，容器把结果归并成全局 Top-k。若没有保底，小分片只搜摊到的极少数候选，它对全局 Top-k 的贡献几乎为零——归并结果实际上只来自大分片，等于花了一份查询的钱却没用到小分片的数据。加保底后，小分片至少探索 minTargetHits 对应的深度，贡献真实候选。这里有个隐含的成本取舍：保底越高，小分片贡献越稳，但每个小分片都按保底搜，总 CPU 成本随分片数线性增长；保底越低越省，但小分片召回可能塌掉。默认值 100 是在这两端之间选的经验折中。

<figure class="wiki-viz" data-viz="vespa-multinode-hit-matrix" data-kind="matrix-grid" data-title="targetHits 与 totalTargetHits/minTargetHits 的生效范围矩阵"></figure>

## 一次操作里数据怎么变

### 解析期：三项字段各就各位

设一个 4 节点部署，份额分别是 0.5、0.25、0.15、0.10，查询写 `{totalTargetHits:100, minTargetHits:20}nearestNeighbor(embedding, q)`。`YqlParser` 解析注解时调用 `setTotalTargetHits(100)` 与 `setMinTargetHits(20)`，项里此刻是 `targetHits=null`、`totalTargetHits=100`、`minTargetHits=20`。注意第三个字段还没有默认值——默认 100 不在字段里，而在后面 `resolveTargetHits` 计算时才临时取用。

### 校验期：三条规则过一遍

`ValidateNearestNeighborSearcher.validate` 扫一遍：`targetHits` 与 `totalTargetHits` 没同时设，没同时为空，`totalTargetHits=100 ≥ 1`，`minTargetHits=20 ≤ 100`。此外还检查查询特征 `query(q)` 是一维索引张量、`embedding` 是兼容的属性字段。全部通过，查询继续下发；任一失败就返回带错误的 `Result`，根本不会进入分配阶段。

### 分发期：一份查询序列化四次

分发层给四个节点分别算份额 0.5、0.25、0.15、0.10。`RpcSearchInvoker` 把份额交给 `serializeSearchRequest`，后者为每个节点各构造一次 `new SerializationContext(份额)`，再调 `queryTree.toProtobufQueryTree(context)`。同一棵查询树被序列化四份，每份带不同的 context——这是「一份查询、四份目标数」的实现方式。

### 分配期：每节点跑一次两轮计算

对每个 context，`resolveTargetHits` 先走第一轮 `contentShareOf(100)`，向上取整得到 50、25、15、10；再走第二轮 `Math.max(20, 摊值)`，得到 50、25、20、20——前两节点按份额，后两节点被保底托到 20。四个节点收到的 protobuf 里 `targetNumHits` 分别是 50、25、20、20，虽然查的是同一棵查询树。若把保底去掉（设成 1 或直接显式写 `targetHits`），摊值原样；若保底设为默认 100，四个节点全被托到 100，总成本从 105 抬到 400。保底数选择就是在「总成本」与「小分片召回」之间调。

### 节点侧与归并：摊好的整数被消费

内容节点拿到摊好的 `targetNumHits`，构造 `NearestNeighborBlueprint._target_hits`，按 f31 的链路搜图：k 与 `k + explore_additional_hits` 决定探索预算，距离门槛决定何时停，返回不超过 k 个近邻。容器把四份结果归并成全局 Top-k。因为没有保底时小分片只搜 10 个，它对全局 Top-k 的贡献几乎为零——等于花一份查询的钱却没用到小分片的数据；加保底后它至少探索 20 个目标的深度，贡献真实候选。这就是两轮分配在数据上的完整旅程。

## 关键取舍

**全局省心 vs 单节点可控**：`totalTargetHits` 按份额自动摊，省去你手算分片规模的麻烦，但各节点目标不固定，依赖分发拓扑；`targetHits` 精确控制每节点目标，代价是你得自己按分片数换算总数。分片数经常变的部署适合前者，固定拓扑且要压住单节点成本适合后者。

**保底托召回 vs 成本随分片数涨**：`minTargetHits` 让小分片不至于浅搜，召回更稳；但每个小分片都按保底搜，总 CPU 随分片数线性增长。默认 100 是折中；分片很多且每片很小时，可以调低保底换取成本，代价是极端小分片的召回下降。

**向上取整 vs 精确份额**：`contentShareOf` 用 `Math.ceil`，宁可多报一点也不把目标截断成零。这让小份额的目标数至少为 1，但累计起来会略高于全局总数——这是用一点点超额成本换取「小分片绝不空搜」的保证。

## 边界与常见误解

- **以为 totalTargetHits 是每节点目标，实际是全局总数。** 它先被 `contentShareOf` 按份额摊，落到节点上才变成 per-node 目标；直接把它当 `targetHits` 用会让每节点都搜总数，成本放大分片数倍。

- **以为 minTargetHits 总是生效，实际只在全局分配路径生效。** 显式设 `targetHits` 时，`resolveTargetHits` 第一分支直接返回，保底被完全绕过；它也不是第三个可独立设置的目标。

- **以为保底默认是字段初值，实际写在 resolveTargetHits 里。** `minTargetHits` 字段初值是 null，默认 100 只在计算时出现；这样单节点路径不会莫名多出 100 的影子。

- **以为份额是配置好的静态值，实际由分发层动态计算。** `contentShare` 来自 `SearchInvoker` 参数链，`InterleavedSearchInvoker` 逐层相乘；目标节点集合变化时份额随之变化，每次查询可能不同。

- **以为保底能超过总数，实际校验器禁止。** `minTargetHits > totalTargetHits` 会在 `ValidateNearestNeighborSearcher` 被拒，错误是「minTargetHits cannot be larger than totalTargetHits」。这个检查放在下发之前，意图很清楚：保底是「全局分配路径的下限」，下限一旦高过上限，分配就失去意义，所以宁可在容器侧直接拒绝，也不让节点收到一份自相矛盾的目标数。

- **以为摊到节点后核内还会二次分配，实际不会。** protobuf 里只有 `targetNumHits` 一个整数，`NearestNeighborTerm._target_num_hits` 拿到的是已经摊好的结果；`NearestNeighborBlueprint` 直接把它当 `_target_hits` 用。全局口径的信息在容器序列化期就被消费干净了，核内完全不知道 `totalTargetHits`/`minTargetHits` 的存在。

- **以为向上取整凑不满总数，实际会略微超出。** 各节点 `Math.ceil(value * contentShare)` 之和通常略大于 `value`——比如四个 0.15 份额的节点摊 100 得到 4×15=60 恰好，但份额不规则时取整误差会累积。Vespa 选择「宁可多搜一点」而不是「因截断让小分片空搜」，这是有意的成本换召回偏向。

## 源码落点

| 落点 | 文件 | 作用 |
|---|---|---|
| 三个命中数字段与 resolveTargetHits | `container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java` | 互斥口径、两轮分配、默认保底 100 |
| 份额计算 | `container-search/src/main/java/com/yahoo/prelude/query/SerializationContext.java` | `contentShare` 持有与 `contentShareOf` 向上取整 |
| 份额传递 | `container-search/src/main/java/com/yahoo/search/dispatch/rpc/ProtobufSerialization.java` | 用份额构造 context 并序列化查询树 |
| 广播份额 | `container-search/src/main/java/com/yahoo/search/dispatch/InterleavedSearchInvoker.java` | `contentShare * invokerContentShare` 逐层相乘 |
| 组合校验 | `container-search/src/main/java/com/yahoo/search/searchers/ValidateNearestNeighborSearcher.java` | 互斥、下限、保底不反超 |

## 参考

- [Vespa 文档：nearestNeighbor 查询算子](https://docs.vespa.ai/en/reference/query-language-reference.html#nearestneighbor)
- [Vespa 文档：近似最近邻搜索](https://docs.vespa.ai/en/approximate-nn-hnsw.html)
- [Vespa 源码：ProtobufSerialization.java](https://github.com/vespa-engine/vespa/blob/master/container-search/src/main/java/com/yahoo/search/dispatch/rpc/ProtobufSerialization.java)

## 与主核 / AI 的关系

`totalTargetHits` / `minTargetHits` 解决的是向量检索从「单节点算法」走向「分布式部署」时的第一道换算：用户关心的是整次查询要召回多少，而核内只认 per-node 的 k，这一对参数加上 `contentShare` 就是把前者翻译成后者的桥。往上，它承接分发层的拓扑信息；往下，它喂给 f31 讲的 `perform_top_k` 探索链。在大规模语义检索与 RAG 场景里，分片数、分片大小与目标召回数三者共同决定一次查询的成本结构——这一页给的分配模型正是调参时判断「该调总数还是调保底」的依据。
