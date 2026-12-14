---
project: vald
feature: calculate-num-ratio
title: calculateNum 按 ratio 调整转发 k：在副本覆盖率下界之上插值
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/search.go
    symbols: [calculateNum, prepareSearch, doSearch, selectAggregator, forwardSearchConfig]
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [aggregationSearch, searchSubsetCount, searchQuorum]
  - path: pkg/gateway/lb/service/gateway.go
    symbols: [GetAgentCount, Addrs]
  - path: pkg/gateway/lb/handler/grpc/option.go
    symbols: [WithReplicationCount, defaultOptions]
---

# calculateNum 按 ratio 调整转发 k：在副本覆盖率下界之上插值

## 先讲个场景

客户端发一次 `Search`，配置里写着 `num = 10`：我要十条全局最相似的向量。集群里有五个 agent，同一个向量按三副本分散在三台机器上。网关要把请求广播出去，问题来了——每个 agent 该回几条？

如果每个 agent 都回十条，五个 agent 合计五十条候选，网关再从中去重排序挑十条。这当然能召回最优结果，但候选量是最终需求的五倍，聚合器的合并成本和网络传输都跟着涨。如果每个 agent 只回两条（`10 × 3/5 = 6`，其实应该是六条），又怕远端分片的冷门候选在 agent 侧就被截掉、全局 Top-10 漏掉。vald 的做法是给一个 `ratio` 旋钮：不填时按副本覆盖率算一个最小的转发值，填了就在这个下界之上按 ratio 往 `num` 方向插值。

这里有个容易被名字误导的点：这一节说的是"按副本占比**调整**转发 k"——`ratio` 越大，每个 agent 回的候选越接近 `num`，召回越好、合并越贵；`ratio` 为零或没填时退到覆盖率下界，最省但召回偏低。它从不在 `num` 之上乘一个放大系数。

还有一个更隐蔽的分叉：字段**缺省**与**显式给零**走的是两条完全不同的路。`ratio` 字段为空时 `calculateNum` 根本不会被调用，转发值直接等于 `num`，但网关会走两波子集广播、首波只打一部分 agent；字段存在且值为零时才会调 `calculateNum` 算出覆盖率下界，此时反而打全部 agent。也就是说，两者省的是不同环节——前者省 RPC 轮次，后者省每条回包的条数。把"不填 ratio"和"ratio 设为零"当成同一件事，就会误判一次搜索到底打了几个 agent、每个 agent 又回了几条。这一页就把 `calculateNum` 的公式、`prepareSearch` 怎么调用它、以及它与两波子集广播为什么互斥讲清楚。

## 一句话职责

`prepareSearch` 从配置取 `num`、从网关取活跃 agent 数，若 `ratio` 非空则调 `calculateNum` 算出转发值 `fnum`：无 `ratio` 或 `ratio <= 0` 时取 `ceil(num × replica/agents)`，`ratio > 0` 时在下界与 `num` 之间插值再减一并保证不低于下界；`fnum <= 0` 时回退到 `num`，最终交给 `selectAggregator` 与 `forwardSearchConfig`。

## 机制是什么

### 它解决什么

**第一，把"全局要多少"和"每个分片问多少"分开。** 客户端的 `num` 是对最终合并结果的要求，转发的 `fnum` 是对每个 agent 局部结果的要求。两者不相等正是广播聚合能省流量的前提——每个分片只回自己最好的一小撮，网关合并后才得到全局 Top-k。`calculateNum` 就是用副本覆盖率把这两个数联系起来的那座桥。

**第二，用副本覆盖率给出一个数学下界。** 设集群有 `agents` 个 agent、数据按 `replica` 副本分散，那么任意 `agents - replica + 1` 个 agent 必然覆盖每个副本组至少一份。对应到条数，每个 agent 至少回 `num × replica / agents` 条，合并起来才可能凑出 `num` 条不重复的全局结果。`minRatio = replica / agents` 就是这个覆盖率，`ceil(num × minRatio)` 是转发值的下界。

**第三，给召回与成本一个连续旋钮。** `ratio` 从零到一变化时，转发值从下界线性插值到接近 `num`。`ratio = 0` 时最省，`ratio = 1` 时每个 agent 几乎回满 `num`，召回最好但合并最贵。注意源码只判 `ratio <= 0`，没有对大于一的值做钳制——超出约定范围的 ratio 会按同一个公式继续外插，这是调用方的责任。

<figure class="wiki-viz" data-viz="vald-ratio-curve" data-kind="curve-plot" data-title="ratio 从零到一时转发 k 与最终 Top-k 的关系曲线"></figure>

### 它不解决什么

- **不保证召回最优。** 转发值是估算而非精确覆盖证明：即使每个 agent 回满 `num`，远端分片里第 `num+1` 名的候选仍可能被截掉，而它在全局可能是第一名。`ratio` 调的是概率，不是确定性。
- **不在 `num` 之上放大。** 按公式，插值上界是 `num`；减一之后转发值甚至略小于 `num`。所谓"放大"只是相对覆盖率下界而言，绝不是把 `k` 乘个大于一的系数发出去。
- **不读取两次 agent 数。** `prepareSearch` 先调 `GetAgentCount` 得到 `replica` 局部变量，再把它作为参数传给 `calculateNum`；源码里有一处专门针对"配了 ratio 时重复查询 agent 数"的回归测试。
- **不钳制大于一的 ratio。** `ratio > 1` 时 `(1 - minRatio) * ratio` 会超过 `1 - minRatio`，插值结果超过 `num`，源码没有任何上限判断。

### 上下游是谁

- **上游**：`doSearch` 调 `prepareSearch`，后者读 `payload.Search_Config` 的 `GetNum()` 与 `GetRatio()`；`GetAgentCount` 返回 `len(g.Addrs(ctx))`，即网关当前看到的活跃 agent 地址数。
- **下游**：`selectAggregator(algo, num, fnum, replica)` 用 `fnum` 构造聚合器，`forwardSearchConfig(cfg, aggr.GetFnum())` 把 `fnum` 写进转发配置的 `Num` 字段；`aggregationSearch` 随后按 `ratio` 是否存在决定走子集广播还是全量广播。
- **配置**：`WithReplicationCount(rep)` 设置 `server.replica`（数据副本数），来自 Helm 的 `Gateway.IndexReplica`；`defaultOptions` 里默认副本数是三。

## 数据结构长什么样

### 三个输入与一个输出

`calculateNum` 的签名是 `func (s *server) calculateNum(num uint32, ratio float32, agents int) (n uint32)`。三个输入分别是：客户端要的条数 `num`、配置里的比率 `ratio`、活跃 agent 数 `agents`。方法 receiver 上的 `s.replica` 是配置的副本数。返回值 `n` 是转发给每个 agent 的条数，随后被 `prepareSearch` 转成 `int` 存进 `fnum`。

这里有个命名细节容易看错：`prepareSearch` 里那个局部变量叫 `replica`，但它装的是 `s.gateway.GetAgentCount(ctx)` 的返回值，也就是 agent 数量；真正的数据副本数是 `s.replica`。`calculateNum` 的 `agents` 参数接收的正是这个局部变量。所以公式里的 `minRatio = s.replica / agents` 是"配置副本数 ÷ 活跃 agent 数"，两个来源不能混。

### 下界 sn 与插值 n

函数内部算了两个值：`sn = ceil(num × minRatio)` 是覆盖率下界，`n = ceil(num × (minRatio + (1 - minRatio) × ratio))` 是按 ratio 插值的结果。最后返回时做两道保护：`n == 0` 或 `n - 1 < sn` 时返回 `sn`，否则返回 `n - 1`。

为什么要减一？源码没有注释解释这个设计选择，只能如实记录行为：最终转发值比插值结果小一，除非触发下界保护。这使 `ratio = 1` 时返回值略小于 `num`——不是正好等于 `num`，而是 `ceil(num × 1) - 1 = num - 1`。把这一点当成"ratio=1 回满 num"会差一条，自审时容易被抓。

### fnum 的回退与传递

`prepareSearch` 里 `fnum` 初始为零，只有 `cfg.GetRatio() != nil` 才调 `calculateNum` 赋值；随后 `if fnum <= 0 { fnum = num }`。这意味着两件事：没给 `ratio` 时 `fnum` 直接等于 `num`（不是下界！），给了 `ratio` 且算出零时也回退到 `num`。

<figure class="wiki-viz" data-viz="vald-ratio-matrix" data-kind="matrix-grid" data-title="副本数与 agent 数组合下的最小覆盖格"></figure>

等等——这与前面的下界说法冲突吗？不冲突，但必须讲清：**没给 `ratio`** 和**给了 `ratio=0`** 是两条不同的路。`ratio` 字段为 `nil` 时 `calculateNum` 根本不会被调用，`fnum = num`；但此时 `aggregationSearch` 会走 `searchSubsetCount` 的两波子集广播（因为条件要求"没有 ratio"），用少打 agent 来省流量，而不是靠每个 agent 少回候选。`ratio` 字段**存在且为零**（`ratio <= 0`）时，`calculateNum` 返回覆盖率下界，此时广播走全量而不是子集。两条路都能省成本，但省的是不同环节：前者省 RPC 次数，后者省每次回包的条数。这正是图规划里"ratio 缺省与显式给出时的计算分叉"要强调的卡点。

### 与 searchSubsetCount 的互斥

`aggregationSearch` 的分叉条件是"副本数大于一、没有 `ratio`、且（grace 未开启或是线性搜索）"。给了 `ratio` 就直接跳过子集路径，走全量广播。这与 `calculateNum` 的调用条件正好互补：有 `ratio` 才算 `fnum` 并按比例缩小每个 agent 的回包，同时全量问所有 agent；没有 `ratio` 就不算 `fnum`（`fnum = num`），但只问 `agents - replica + 1` 个 agent。两条路互斥，避免"既少回候选又少打 agent"叠加到召回崩塌。

### 与 maxAggrPrealloc 的关系

`fnum` 决定每个 agent 回多少条，`num` 决定聚合器最终保留多少条。聚合器的预分配按 `preallocLen(num * replica)` 或 `preallocLen(num + 1)` 算，并被 `maxAggrPrealloc`（4096）钳住。因此 `ratio` 调的是网络回包的规模，而恶意的大 `num` 对内存的冲击由聚合器那一侧的钳位挡住——两者在不同的层。

## 怎么实现的

### 第一步：doSearch 进来先 prepareSearch

`doSearch` 是向量 Search 与 SearchByID 共用的泛型扇出函数。它第一件事是 `replica, aggr, err := s.prepareSearch(ctx, span, cfg)`，出错直接返回。这里的 `replica` 接收的是 agent 数，后面作为 `aggregationSearch` 的参数使用。把 agent 数的查询集中在 `prepareSearch` 一处，正是那个回归测试要守的行为。

### 第二步：prepareSearch 校验配置并取数

`prepareSearch` 先看 `cfg == nil`，非空配置才继续。`num = int(cfg.GetNum())`，`replica = s.gateway.GetAgentCount(ctx)`。`GetAgentCount` 的实现就是 `return len(g.Addrs(ctx))`，即网关客户端当前解析到的 agent 地址数。这个数是动态的：滚动发布时 agent 上下线，它会跟着变，`fnum` 因此也会随请求变化。

### 第三步：按 ratio 是否存在分叉

`if cfg.GetRatio() != nil { fnum = int(s.calculateNum(cfg.GetNum(), cfg.GetRatio().GetValue(), replica)) }`。注意传入 `calculateNum` 的是原始的 `cfg.GetNum()`（`uint32`）与 `ratio` 的 `float32` 值，不是已经转成 `int` 的 `num`。算完若 `fnum <= 0`，回退到 `num`。最后 `return replica, selectAggregator(cfg.GetAggregationAlgorithm(), num, fnum, replica), nil`。

### 第四步：calculateNum 算 minRatio

进入 `calculateNum`，第一行 `minRatio := float64(s.replica) / float64(agents)`。`s.replica` 是 `WithReplicationCount` 设置的副本数，默认三；`agents` 是活跃 agent 数。三副本五 agent 时 `minRatio = 0.6`。若 `agents` 为零会得到 `+Inf`，但正常集群里 `GetAgentCount` 为零时广播本身无目标，这个边界不会走到有意义的结果。

### 第五步：ratio 非正时直接返回下界

`if ratio <= 0.0 { return uint32(math.Ceil(float64(num) * minRatio)) }`。`ratio` 为零乃至负数都走这条路，返回 `ceil(num × minRatio)`。`num = 10`、`minRatio = 0.6` 时返回 6。这条路径没有减一，也没有插值——它就是覆盖率下界本身。由于 `prepareSearch` 只在 `ratio` 字段非空时才调它，这条路径对应"显式给了零 ratio"，与"字段缺省"的 `fnum = num` 不是一回事。

### 第六步：ratio 为正时插值、减一、兜底

先 `n = uint32(math.Ceil(float64(num) * (minRatio + ((1 - minRatio) * float64(ratio)))))`。括号里的插值在 `minRatio`（ratio=0）与一（ratio=1）之间线性变化。再算 `sn := uint32(math.Ceil(float64(num) * minRatio))` 作为下界。最后 `if n == 0 || n - 1 < sn { return sn }`，否则 `return n - 1`。

三副本五 agent、`num = 10`、`ratio = 0.5` 时：`minRatio = 0.6`，插值 `0.6 + 0.4×0.5 = 0.8`，`n = ceil(8) = 8`，`sn = 6`，`n - 1 = 7 >= 6`，返回 7。测试里"num=10, ratio=0.5, agents=2, replica=1"的用例期望 7，走的是同一套计算：`minRatio = 0.5`，插值 0.75，`ceil(7.5) = 8`，`sn = 5`，返回 `8 - 1 = 7`。

这里还有一个容易被忽略的细节：`math.Ceil` 之后才转 `uint32`。浮点数先向上取整保证不会因截断少算一条，转整数又让插值结果落到一个确定的整数格。`ratio` 是 `float32`，乘上 `float64` 的 `num` 时被提升为 `float64` 计算，所以精度足够，不会因为 `float32` 的尾数短而在取整边界上抖动——但这也意味着"看起来整除"的小数在 `Ceil` 后可能多出一条，比如 `ceil(7.0000001) = 8`。这正是必须用 `Ceil` 而不是直接强制转换的原因。

### 为什么下界是 replica / agents 而不是别的

覆盖率下界的物理含义是：任意一组 agent 要覆盖每个副本组至少一份，需要的 agent 数是 `agents - replica + 1`，占全部 agent 的比例是 `(agents - replica + 1) / agents`。而每个 agent 回的候选条数按同样比例缩放，直觉上应该用这个比例。但源码用的是 `replica / agents`——副本数占比，不是覆盖 agent 数占比。以五 agent、三副本为例，覆盖需要 3 个 agent（60%），副本占比也是 3/5（60%），两者恰好相等；但四 agent、三副本时覆盖需要 2 个（50%），副本占比是 75%，就不等了。这里如实记录源码选择 `replica / agents`，不替它论证最优性——改动这个公式属于算法决策，不在本文范围。

### 第七步：两道保护各自防什么

`n == 0` 保护的是零值回绕。当 `num` 很小、`ratio` 很小而 `minRatio` 非零时，`n` 可能算出零；若此时再执行 `n - 1`，`uint32` 会回绕到 `MaxUint32`，转发一个天文数字。源码里有一条专门针对"`num == 0` 配 ratio 曾返回 `n-1` 回绕"的回归测试，断言结果是零。`n - 1 < sn` 保护的是插值不足：减一之后不能低于覆盖率下界，否则 merge 时可能凑不出 `num` 条不重复结果。两道保护都返回 `sn`，而不是返回一个可能被污染的插值。

### 第八步：fnum 交给聚合器与转发配置

`selectAggregator` 拿 `fnum` 造聚合器：四种实现对 `fnum` 的用途一致——`Send` 收到超过 `fnum` 条回包时只取前 `fnum` 条。`doSearch` 随后 `sreq := buildReq(forwardSearchConfig(cfg, aggr.GetFnum()))`，`forwardSearchConfig` 克隆配置并把 `Num` 写成 `fnum`、`MinNum` 清零。这个 `sreq` 在循环外只构造一次，所有 agent 收到同一份指针。

### 第九步：ratio 决定广播模式

`aggregationSearch` 里，若 `bcfg.GetRatio() == nil` 且副本数大于一、grace 未开或是线性搜索，走 `searchSubsetCount` 计算首波目标数，首波不够再补第二波；给了 `ratio` 则 `searchSubsetCount` 返回零（或被条件直接绕过），走全量 `BroadCast`。因此 `ratio` 字段的有无不仅改变 `fnum`，还改变"问几个 agent"——缺省时省 RPC，显式给出时省每条回包的条数，两条路不会同时省。

<figure class="wiki-viz" data-viz="vald-ratio-flow" data-kind="flow-chart" data-title="ratio 缺省与显式给出时的计算分叉"></figure>

### 第十步：结果如何回到 num

每个 agent 按转发配置的 `Num = fnum` 回局部 Top-fnum，`Send` 再按 `fnum` 截断一次，聚合器按各自的去重排序策略合并。收尾时 `finalizeAggregationResponse` 把结果截到客户端原本的 `num`——注意它读的是原始 `cfg` 而非转发配置，所以 `fnum` 的缩放不会泄漏到最终结果。`num` 与 `fnum` 各管一段：前者是承诺，后者是手段。

## 一次操作里数据怎么变

一次五 agent、三副本、`num = 10`、显式配 `ratio = 0.5` 的 Search：

1. **配置入口**：`Search_Config` 带 `num=10`、`ratio=0.5`、可能还有 `min_num` 与 `request_id`。网关此时还没碰这些内容。
2. **取数**：`prepareSearch` 调 `GetAgentCount` 得到 5，`replica = 5`（局部变量是 agent 数）；`s.replica = 3`（配置副本数）。只查一次 agent 地址。
3. **算 fnum**：`cfg.GetRatio() != nil`，调 `calculateNum(10, 0.5, 5)`。`minRatio = 3/5 = 0.6`，插值 `0.6 + 0.4×0.5 = 0.8`，`n = ceil(8) = 8`，`sn = ceil(6) = 6`，`n-1 = 7 >= 6`，返回 7。`fnum = 7`。
4. **构造聚合器与转发配置**：`selectAggregator` 按枚举选一种，`forwardSearchConfig` 克隆配置，把 `Num` 从 10 改成 7、`MinNum` 清零。`sreq` 只构造一次。
5. **广播**：因为 `ratio` 字段非空，跳过 `searchSubsetCount` 的两波子集，走全量 `BroadCast` 问全部五个 agent。每个 agent 回局部 Top-7。
6. **合并与定型**：`Send` 见到超过 7 条的回包只取前 7 条；五种回包合并去重后，`finalizeAggregationResponse` 截到客户端要的 10 条。客户端看到的是十条全局 Top-k，完全不知道转发时每个分片只问了 7 条。

### 与不配 ratio 的对照

同样是五 agent、三副本、`num = 10`，但不填 `ratio`：`calculateNum` 不会被调用，`fnum = num = 10`，转发配置里 `Num` 仍是 10。但 `aggregationSearch` 会走 `searchSubsetCount`，首波只打 `5 - 3 + 1 = 3` 个 agent，不够才补剩下两个。两条路的成本结构完全不同：配 ratio 时打五个 agent、每个回 7 条；不配 ratio 时首波打三个 agent、每个回 10 条。前者省网络条数，后者省 RPC 轮次——哪个更优取决于 agent 数量、候选分布与尾延迟要求。

### ratio=1 的边界

`ratio = 1` 时插值括号变成 `minRatio + (1 - minRatio)×1 = 1`，`n = ceil(num × 1) = num`，`sn = ceil(num × minRatio)`。`n - 1 = num - 1` 通常不小于 `sn`（除非 `num` 很小或 `minRatio` 接近一），所以返回 `num - 1`。这是"接近全量"而非"正好全量"——每条回包比 `num` 少一条，给聚合器留了一点合并余量。把它当成"ratio=1 就回满 num"会在自审时被源码打脸。

### 一次请求里三个数字各归各位

把这条链上的数字列出来，能看清它们谁也不越界：客户端承诺 `num=10`；配置副本数 `s.replica=3`；活跃 agent 数 `GetAgentCount=5`；覆盖率 `minRatio=0.6`；覆盖率下界 `sn=6`；插值 `n=8`；最终转发 `fnum=7`；每个 agent 实际回 7 条；聚合器按 `fnum` 截断到 7 条再合并；`finalizeAggregationResponse` 截到 `num=10` 交还客户端。十个数字里只有两个是配置直接给的（`num` 与副本数），其余都由公式或运行时拓扑推导。排障时若发现结果条数不对，先确认是"转发值算小了导致召回不足"还是"收尾截断错了导致条数不对"——前者看 `calculateNum` 的输入，后者看 `finalizeAggregationResponse`，两者的 owning 函数完全不同。

### agent 数在请求之间会变

`GetAgentCount` 返回的是 `len(g.Addrs(ctx))`，网关客户端随时可能因为滚动发布、扩缩容或熔断而改变地址池。于是同一个客户端配置、同样的 `num` 与 `ratio`，在 agent 数从五变成十时，`minRatio` 从 0.6 掉到 0.3，`fnum` 也跟着下降。这不是 bug——覆盖率下界本就依赖集群规模——但意味着 `fnum` 不是一个可以在客户端缓存的常量。源码把它放在每次 `prepareSearch` 里现算，正是为了跟上拓扑变化。对照之下，配置副本数 `s.replica` 来自 Helm 的 `Gateway.IndexReplica`，是启动期常量，两者一个动态一个静态，不该混为一谈。

## 关键取舍

**召回 vs 成本。** `ratio` 越大每个 agent 回的候选越接近 `num`，远端分片的冷门候选越不容易被截掉，代价是 N 倍候选的合并与传输。`ratio = 0` 回退到覆盖率下界，最省但召回概率最低。这个旋钮没有"正确值"，取决于业务对召回与尾延迟的偏好。

**缺省 vs 显式零。** `ratio` 字段缺省时 `fnum = num`，但走两波子集广播；显式给零时 `fnum` 被压到覆盖率下界，但打全部 agent。两者省的是不同环节，源码用 `cfg.GetRatio() != nil` 而不是 `ratio > 0` 来区分，这个指针判空是整个分叉的开关。

**插值 vs 下界。** `calculateNum` 只在插值结果减一后仍不低于覆盖率下界时才用插值，否则退回下界。这是一道保险：宁可保守一点，也不让转发值低到合并不出 `num` 条不重复结果。

**减一 vs 不减。** 给了 ratio 的路径返回 `n - 1`，没给（或 `ratio <= 0`）时直接返回 `ceil(num × minRatio)` 不减。这个不对称是源码事实，不是笔误——它让 ratio 路径在同等覆盖率下的转发值略保守。

## 边界与常见误解

- **以为 ratio 会把 k 乘个大于一的系数放大，其实转发值永远不超过 num**：插值上界是一，`ratio = 1` 时返回 `num - 1`；所谓"放大"只是相对覆盖率下界而言。
- **以为 `ratio = 0` 与不填 ratio 是一回事，其实走了两条路**：字段为 `nil` 时 `calculateNum` 不被调用、`fnum = num`，但走两波子集广播；字段存在且为零时才算下界，且走全量广播。
- **以为 `ratio = 1` 每个 agent 回满 num，其实返回 `num - 1`**：插值结果减一是源码行为，不要按"回满"去推算候选总量。
- **以为 `replica` 局部变量是配置的副本数，其实它是 agent 数**：`prepareSearch` 里 `replica = s.gateway.GetAgentCount(ctx)`，真正的数据副本数是 `s.replica`；公式 `minRatio = s.replica / agents` 两个来源不能混。
- **以为配了 ratio 会多查一次 agent 数，其实只查一次**：`prepareSearch` 查完把结果作为参数传给 `calculateNum`，源码有一条针对重复查询的回归测试守着这个行为。
- **以为 `ratio > 1` 会被钳到一，其实源码只判 `ratio <= 0`**：超出约定范围的值会按同一公式外插，转发值可能超过 `num`，这是调用方的责任。
- **以为 `num` 与 `fnum` 可以混用，其实前者是最终承诺、后者是转发手段**：`finalizeAggregationResponse` 截到的是原配置的 `num`，转发的 `fnum` 只影响每个 agent 回多少。

## 源码落点

转发值计算在 `pkg/gateway/lb/handler/grpc/search.go` 的 `calculateNum`（公式、下界保护、减一）、`prepareSearch`（取数、分叉、回退）、`doSearch`（调用与只构造一次 `sreq`）、`selectAggregator` 与 `forwardSearchConfig`。agent 数来源在 `pkg/gateway/lb/service/gateway.go` 的 `GetAgentCount` 与 `Addrs`。广播模式选择在 `pkg/gateway/lb/handler/grpc/aggregation.go` 的 `aggregationSearch` 与 `searchSubsetCount`。副本数配置在 `pkg/gateway/lb/handler/grpc/option.go` 的 `WithReplicationCount` 与 `defaultOptions`。

## 参考

- [Vald 官方文档：搜索配置与 ratio](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Vald Search 协议定义（vald/search.proto）](https://github.com/vdaas/vald/blob/main/apis/proto/v1/vald/search.proto)

## 与主核 / AI 的关系

这一页讲的是"把一个全局需求拆成 N 个局部请求时，如何给每个局部定预算"：`calculateNum` 用副本覆盖率算下界、用 ratio 插值、用减一与下界保护兜底，最后把 `num` 与 `fnum` 分开管理。对 AI 应用而言，任何多检索器投票、分片召回、集成搜索都要回答"每个子检索器取多少候选"这个问题。可迁移的经验有三条：用拓扑信息（副本数、分片数）推出下界而不是拍脑袋、给召回与成本一个连续旋钮、把最终承诺与局部预算分别存放以免混淆。但要记住它的前提——覆盖率下界是估算而非精确证明、`ratio` 不钳上限、缺省与显式零走的是两条不同的广播路径。脱离这些前提照搬公式，"省流量"会以某种形式反噬召回。
