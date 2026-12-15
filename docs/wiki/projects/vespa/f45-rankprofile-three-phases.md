---
project: vespa
feature: rankprofile-three-phases
title: RankProfile：排序配置的三相位表达式与阶段定义
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/RankProfile.java
    symbols: [RankProfile, FIRST_PHASE, SECOND_PHASE, GLOBAL_PHASE, getFirstPhase, getSecondPhase, getGlobalPhase, setFirstPhaseRanking, setSecondPhaseRanking, setGlobalPhaseRanking, getRerankCount, getTotalRerankCount, setGlobalPhaseRerankCount, getGlobalPhaseRerankCount, getMatchPhase, MatchPhaseSettings, checkValid, setAttribute, setMaxHits, setTotalMaxHits, getMaxHits, getTotalMaxHits]
  - path: config-model/src/main/java/com/yahoo/schema/derived/RawRankProfile.java
    symbols: [RawRankProfile, derive, deriveRankingPhaseRankProperties, propertyName]
  - path: config-model/src/main/java/com/yahoo/schema/derived/RankProfileList.java
    symbols: [RankProfileList, deriveRankProfiles, areDependenciesReady, processRankProfiles]
  - path: config-model/src/main/java/com/yahoo/schema/processing/RankProfileValidator.java
    symbols: [RankProfileValidator, validate, getMatchPhase, getRerankCount, getKeepRankCount]
  - path: config-model/src/main/java/com/yahoo/schema/DefaultRankProfile.java
    symbols: [DefaultRankProfile]
  - path: config-model/src/main/java/com/yahoo/schema/UnrankedRankProfile.java
    symbols: [UnrankedRankProfile]
  - path: searchlib/src/vespa/searchlib/fef/ranksetup.h
    symbols: [RankSetup, configure, create_first_phase_program, create_second_phase_program]
  - path: searchcore/src/vespa/searchcore/proton/matching/match_tools.cpp
    symbols: [MatchTools, setup_first_phase, setup_second_phase, has_second_phase_rank]
  - path: searchcore/src/vespa/searchcore/proton/matching/match_phase_limit_calculator.h
    symbols: [MatchPhaseLimitCalculator]
  - path: container-search/src/main/java/com/yahoo/search/ranking/GlobalPhaseRanker.java
    symbols: [GlobalPhaseRanker, getGlobalPhaseSetup]
---

# RankProfile：排序配置的三相位表达式与阶段定义

## 先讲个场景

你给搜索应用写 `.sd`，想让排序既准又快。朴素做法是一个表达式把文本分、新鲜度、点击量全算进去，对召回的每一篇文档都算一遍——可点击量这种特征要从属性列读、还可能跨节点，全量算一遍延迟根本扛不住。

Vespa 的答案是把一份排序配置（`rank-profile`）拆成**三段表达式**：`first-phase` 对每篇候选算一个便宜的分，`second-phase` 只对首相位排出的前若干名用更贵的特征重算，`global-phase` 在容器侧把各内容节点返回的候选再跨节点重排一次。三段各带自己的重排数：首相位对应堆大小，次相位对应 `rerank-count` / `total-rerank-count`，全局相位对应 `global-phase rerank-count`。查询用 `ranking.profile` 选一份配置，内容节点和容器按这份配置的分段定义逐阶段算分。

这里有三个需要搞清的点。第一，三段表达式不是三段独立配置，而是**同一份 `RankProfile` 对象上的三个字段**，各自经 `setFirstPhaseRanking` / `setSecondPhaseRanking` / `setGlobalPhaseRanking` 解析成 `RankingExpressionFunction`。第二，相位之间靠重排数衔接——次相位吃的是首位相位的堆，全局相位吃的是各节点的 Top-k，候选集逐段收窄。第三，`match-phase` 是另一回事：它不是打分相位，而是"命中太多时把候选截到可控规模"的降级机制，声明它必须给属性、且必须给 `max-hits` 或 `total-max-hits`，否则部署期校验直接拒绝。这一页就从声明期对象讲到部署期编译、再到查询期按相位执行。

## 一句话职责

`RankProfile` 用 `FIRST_PHASE` / `SECOND_PHASE` / `GLOBAL_PHASE` 三个常量把三段打分表达式存为 `RankingExpressionFunction`，用 `rerankCount` / `totalRerankCount` / `globalPhaseRerankCount` 三段重排数控制各相位候选规模；`RawRankProfile.derive` 把三段表达式编译成属性键值写进 `rankprofiles.cfg`，查询期 `RankSetup` 按选中配置创建各相位排名程序逐段算分。

## 机制是什么

### 三段表达式是同一对象上的三个字段

`RankProfile` 类注释把自己定义为"a named set of ranking settings"。它有三个静态常量 `FIRST_PHASE = "firstphase"`、`SECOND_PHASE = "secondphase"`、`GLOBAL_PHASE = "globalphase"`，对应三个 `RankingExpressionFunction` 字段 `firstPhaseRanking`、`secondPhaseRanking`、`globalPhaseRanking`。`setFirstPhaseRanking(String)` 等三个 setter 调 `parseRankingExpression(PHASE, List.of(), expression)` 把字符串解析成函数，解析失败抛带 "Invalid first-phase function" 等文案的 `IllegalArgumentException`。

三个 getter 都有继承回落：`getFirstPhase()` 先看自己的 `firstPhaseRanking`，没有就 `uniquelyInherited(RankProfile::getFirstPhase, "first-phase expression")` 从继承的父配置里找唯一一份。`uniquelyInherited` 的语义是"多份父配置各定义了不同值就报错，只有一份定义了才继承"——这避免了多继承时排序表达式来源不明。

### 三段重排数：候选集怎么逐段收窄

`RankProfile` 有 `rerankCount`、`totalRerankCount`（都是 `Optional<Integer>`）与 `globalPhaseRerankCount`（`int`，缺省 -1）。前两者控制次相位：一个节点内重排多少、跨所有节点重排多少；后者控制全局相位重排多少。`getRerankCount` / `getTotalRerankCount` 同样走 `uniquelyInherited` 继承。

`RawRankProfile` 把这些数翻译成内部属性键：`rerankCount` 写进 `vespa.hitcollector.heapsize`（注意首相位堆大小就是用 rerank-count 表达的），`keepRankCount` 写 `vespa.hitcollector.arraysize`，`globalPhaseRerankCount` 写 `vespa.globalphase.rerankcount`。另有 `vespa.globalphase.rankscoredroplimit`、`vespa.hitcollector.rankscoredroplimit`、`vespa.hitcollector.secondphase.rankscoredroplimit` 三个丢弃阈值。这些键在查询期被 `HeapSize::lookup`、`GlobalPhase` 等读取，形成"配置 → 属性 → 运行时旋钮"的完整链。

### 部署期编译：从表达式到属性键值

`RankProfileList.deriveRankProfiles` 先为 `default` 造一份 `RawRankProfile`，再按 `areDependenciesReady` 检查依赖就绪程度，分批 `processRankProfiles` 用线程池并发构造。`RawRankProfile` 构造函数里第一件事是 `rankProfile.compile(queryProfiles, importedModels)`，拿到编译后的 profile；注释刻意强调不要长期持有 `RankProfile`（"very large and memory hungry"）。

`RawRankProfile.Deriver.derive` 遍历 rank properties，遇到 `RankingExpression.propertyName(FIRST_PHASE)` 等三个相位键就把值解析成 `RankingExpression`、存进 `firstPhaseRanking` / `secondPhaseRanking` / `globalPhaseRanking`，其余属性原样保留。然后 `deriveRankingPhaseRankProperties` 分别把三段表达式的属性补回列表。最终所有属性被 `compress` 成压缩字节存进 `compressedProperties`，导出时再解压成 `rankprofiles.cfg` 的 property 列表。

<figure class="wiki-viz" data-viz="vespa-rankprofile-three-phase-layout" data-kind="struct-layout" data-title="排序配置里三相位表达式与各自重排数的分段布局：三段各有表达式与 rerank 计数"></figure>

### match-phase 不是打分相位

`MatchPhaseSettings` 是 `RankProfile` 的静态内部类，字段有 `attribute`、`ascending`、`maxHits`、`totalMaxHits`（都是 `Optional<Long>`）、`maxFilterCoverage`（缺省 0.2）、`evaluationPoint`（0.20）、`prePostFilterTippingPoint`（1.0）。它的 `checkValid()` 是两道硬校验：`attribute == null` 抛 "match-phase must specify an attribute"，`maxHits.isEmpty() && totalMaxHits.isEmpty()` 抛 "match-phase must contain max-hits or total-max-hits"。

`RawRankProfile.derive` 把 match-phase 设置翻译成一串 `vespa.matchphase.degradation.*` 属性：attribute、ascendingorder、maxfiltercoverage、samplepercentage、postfiltermultiplier，加 diversity 的四个属性。它走的是命中阶段的降级路径（`MatchPhaseLimitCalculator`），不是打分路径——命中过多时按属性排序截断候选，避免首相位要处理海量文档。这与"三段打分表达式"是两个正交的概念：一个管"留多少候选"，一个管"给候选打多少分"。

### 内建配置：default 与 unranked

`DefaultRankProfile` 与 `UnrankedRankProfile` 都继承 `RankProfile`。`ConvertParsedSchemas` 为每个 schema 加这两份内建配置，使得任一 schema 都有 `default` 与 `unranked` 可用。`RankProfileRegistry.overridableRankProfileNames = Set.of("default", "unranked")` 让这两个名字允许被子声明覆盖，其它名字重名会抛 duplicate 错误。所以 `ranking.profile=default` 总能命中——不是因为全局共享一份，而是每个 schema 都各自注册了一份。

### 它不解决什么

它不提供第三相位之后的第四相位——结构上只有三段。它不在查询期编译表达式——三段在部署期就变成配置属性，查询只选名字。它不让 match-phase 替代打分——降级只截候选规模，不产生排序分。它不自动决定各相位候选数——`rerankCount` 等要么来自 schema 声明，要么由请求覆盖，配置没写就走后端默认。

### 上下游是谁

- **声明来源**：`.sd` 的 `rank-profile` 块经 `SchemaParser.jj` / `ConvertParsedSchemas` 转成 `RankProfile` 对象，`setFirstPhaseRanking` 等被调。
- **继承**：`RankProfileRegistry` 按 schema 名注册，`inheritedNames` / `resolveInheritedProfiles` 处理继承。
- **编译**：`RankProfileList` → `RawRankProfile` → `rankprofiles.cfg`。
- **执行**：内容节点 `RankSetup` 建首/次相位程序（`setup_first_phase` / `setup_second_phase`），容器 `GlobalPhaseRanker` 用 `getGlobalPhaseSetup(profile)` 做全局相位。

## 数据结构长什么样

### RankProfile 的相位字段表

| 字段 | 类型 | 缺省 | 语义 | getter 继承 |
|---|---|---|---|---|
| `firstPhaseRanking` | `RankingExpressionFunction` | null | 首相位打分表达式 | `uniquelyInherited` |
| `secondPhaseRanking` | 同上 | null | 次相位打分表达式 | 同上 |
| `globalPhaseRanking` | 同上 | null | 全局相位打分表达式 | 同上 |
| `rerankCount` | `Optional<Integer>` | empty | 单节点次相位重排数 | `uniquelyInherited` |
| `totalRerankCount` | 同上 | empty | 跨节点次相位重排数 | 同上 |
| `globalPhaseRerankCount` | `int` | -1 | 全局相位重排数 | `>= 0` 才继承 |
| `matchPhase` | `MatchPhaseSettings` | null | 命中降级设置 | `uniquelyInherited` |

注意 `globalPhaseRerankCount` 用 `-1` 表示"未设置"，与 `Optional` 的 empty 语义等价但实现不同——getter 里 `if (globalPhaseRerankCount >= 0) return globalPhaseRerankCount`，继承条件也是 `c -> c >= 0`。这种"哨兵值 vs Optional"的不一致在同一类里并存，是历史演进的痕迹。

### 相位属性名怎么生成

三个常量是小写无下划线的 `"firstphase"` / `"secondphase"` / `"globalphase"`。`RankingExpression.propertyName(phase)` 把它转成内部属性键（形如 `rankingExpression(firstphase).rankingScript` 一带），`propertyName` 的定义是 `RANKEXPRESSION + expressionName + ".rankingScript"`。`RawRankProfile.Deriver.derive` 正是用 `propertyName(FIRST_PHASE).equals(property.getName())` 判断某条属性是不是首相位表达式——这说明编译产物里相位表达式也是以属性形式存在，只是被单独抽出来解析。

`RankProfile` 里还有一个 `SCHEMA_IDENTIFIER` 正则 `[A-Za-z_][A-Za-z0-9_]*`，用来约束配置名、函数名与常量名的合法性。配置名若带连字符或数字开头，在这层就被拒——三段表达式里引用的函数名也必须遵守这套命名，否则 `parseRankingExpression` 解析不过。这份约束是"配置期就能发现拼写问题"的基础。

### 输入声明与属性类型表

除三段表达式外，`RankProfile` 还持有 `Input`（名字到 `InputType` 与缺省张量的映射）和 `attributeTypes`（一张类型表）。`Input` 是静态内部类，字段是 `Reference name`、`InputType type`、`Optional<Tensor> defaultValue`——查询期 `RankProfileInputProperties` 正是按 `query(name)` 在这张表里找类型，把请求值转成正确维度的张量。`addAttributeType` / `getAttributeTypes` 维护的类型表则让配置里的属性引用有明确类型。

这两张表与三段表达式的关系是"输入契约"与"计算逻辑"：`Input` 声明表达式可以引用哪些外部值、类型是什么，三段表达式在这些名字上做运算。`RawRankProfile` 编译时把 `Input` 信息导出成配置，容器侧才能对请求做类型化转换。声明了 `input query(q) tensor<float>(d[768])` 的配置，若请求给的向量维度不是 768，在容器侧类型转换时就报错，不会把错维张量送进排序程序。

### derive 的属性产出顺序

`derive` 先处理已有 rank properties（把三条相位属性抽出来解析），再依次 `deriveRankingPhaseRankProperties` 三段、字段级 rank 设置、boost/weight 属性、summary features、match features……最后才是重排数与阈值。顺序决定了同名属性的覆盖关系：后写的覆盖先写的。这意味着"用户显式写的 rank property"若与派生出的同名键冲突，以派生值为准。

### rankprofiles.cfg 的形态

导出时 `getRankProfilesConfig` 把每张 `RawRankProfile` 的 `getConfig()` 收集成配置构建器列表。每个 profile 带 name 与一组 fef property（name/value 对）、normalizer、constant、onnx model 等。内容节点启动时按 profile 名装载这份配置，装配成 `RankSetup`：首相位/次相位表达式来自 property，重排数/阈值也来自 property。

| 配置键 | 来自字段 | 运行时读取者 |
|---|---|---|
| `vespa.hitcollector.heapsize` | `rerankCount` | `HeapSize::lookup` |
| `vespa.hitcollector.arraysize` | `keepRankCount` | `ArraySize::lookup` |
| `vespa.globalphase.rerankcount` | `globalPhaseRerankCount` | `GlobalPhase` |
| `vespa.matchphase.degradation.*` | `MatchPhaseSettings` | `MatchPhaseLimitCalculator` |
| firstphase/secondphase/globalphase property | 三段表达式 | `RankSetup.create_first_phase_program` / `create_second_phase_program` |

<figure class="wiki-viz" data-viz="vespa-rankprofile-phase-machine" data-kind="step-machine" data-title="表达式按相位逐步求值：首相位给每篇候选打分、次相位只对前若干名重算、全局相位跨节点重排"></figure>

## 怎么实现的

### 第一步：声明期三段表达式的解析与校验

`RankingExpressionParser` 把 `.sd` 里的 `first-phase expression: ...` 解析成表达式字符串，再经 `setFirstPhaseRanking(String)` 调 `parseRankingExpression(FIRST_PHASE, List.of(), expression)`。三段各自独立解析，任何一段语法错误都在部署期抛 `IllegalArgumentException`，文案带相位名（"Invalid first-phase function" 等）。这一步让写坏的表达式不会进入配置产物。

### 第二步：继承归并与唯一性校验

`uniquelyInherited(Function, String)` 沿 `inherited()` 收集父配置中该字段的值。若多个父配置定义了不同的首相位表达式，它会报错而不是任选一份——这是多继承排序配置的关键约束。三个相位表达式与三个重排数、match-phase 设置都走这一机制，保证"配置来自哪份"始终唯一可判定。`getMatchPhase()` 在类里既有直接返回自己 `matchPhase` 的版本，也有 `uniquelyInherited` 版本，分别服务不同调用路径。

### 第三步：match-phase 的两道校验

`MatchPhaseSettings.checkValid()` 由部署期校验器调用。第一道 `attribute == null` 拒绝——没有降级属性就不知道按什么排序截候选。第二道 `maxHits.isEmpty() && totalMaxHits.isEmpty()` 拒绝——没有目标命中数就不知道截到多少。"给属性"与"给上限"必须同时成立，这正是选题里"声明 match-phase 必须给属性且给 max-hits 或 total-max-hits"的源码根据。`RankProfileValidator` 在 `validate` 里调 `getMatchPhase()`、`getRerankCount()`、`getKeepRankCount()` 做交叉检查，例如重排数与总重排数的组合是否合法。

### 第四步：编译成 RawRankProfile

`RawRankProfile` 构造时 `rankProfile.compile(queryProfiles, importedModels)` 会把函数展开、常量替换、表达式规范化。`Deriver.derive` 再把三条相位属性抽出来解析成 `RankingExpression`，用 `deriveRankingPhaseRankProperties` 重新派生。注意这里有一次"先抽出再派生"的往返：编译期函数展开可能把相位表达式写回成属性，`derive` 必须识别并重新解析，否则会把它当普通属性发出去。

### 第五步：派生顺序与依赖就绪

`RankProfileList.deriveRankProfiles` 不能一次性处理所有配置，因为配置之间可以继承。`areDependenciesReady` 检查一份 profile 的继承依赖是否都已在 `rawRankProfiles` 里，就绪的才进 `processRankProfiles` 并发构造。这样父配置的编译产物先就绪，子配置才能引用它。循环继承由 `RankProfile.verifyNoInheritanceCycle` 在更早阶段拦截。

### 第六步：导出配置并分发

`RankProfileList.export` 用 `RankProfilesConfig.Builder` 把 profile 表写成配置。`getRankProfilesConfig` 逐份调 `getConfig()`，其中 `getRankProperties` 把压缩属性解压成 fef property 列表。这份配置随应用包分发到内容节点与容器——所以"改表达式要重发应用包"：不重发，节点手里的 `rankprofiles.cfg` 还是旧的。

### 第七步：内容节点按相位建程序

内容节点 `Matcher` 里 `_rankSetup->configure()` 读属性、`compile()` 编译。`MatchTools::setup_first_phase` 调 `_rankSetup.create_first_phase_program()`，`setup_second_phase` 调 `create_second_phase_program()`。`has_second_phase_rank()` 检查 `getSecondPhaseRank().empty()`——没写次相位表达式就不建次相位程序，查询直接省掉这一步。首相位程序对所有命中候选算分；次相位程序只作用在堆里前 `rerankCount` 名。

### 第八步：全局相位在容器侧执行

多节点各自返回本地 Top-k 后，`GlobalPhaseRanker` 用 `evaluator.getGlobalPhaseSetup(query.getRanking().getProfile())` 按同一 profile 名取全局相位配置。`GlobalPhase` 子对象带 `rerankCount`（来自 `vespa.globalphase.rerankcount`）与 `rankScoreDropLimit`。全局相位在容器侧跨节点合并重排，与内容节点内的次相位分工明确：一个管节点内精排，一个管跨节点终排。

### 第九步：命中降级与打分的边界

`MatchPhaseLimitCalculator` 在计算 hitcollector 上限时读 match-phase 的降级属性。命中阶段若候选超过 `maxHits`/`totalMaxHits`，按 `attribute` 排序截断，再交给首相位打分。这条链把"命中多少"与"怎么打分"分成两个旋钮：前者控制进入排序的候选规模，后者控制候选的分值。两者可独立调优——这也是三相位结构能成立的前提：首相位拿到的已经是被 match-phase 收窄过的集合。

<figure class="wiki-viz" data-viz="vespa-rankprofile-matchphase-fork" data-kind="flow-chart" data-title="match-phase 用 max-hits 或 total-max-hits 降级：声明必须给属性且给一个上限"></figure>

### 第十步：继承与内建配置的交互

`DefaultRankProfile` 与 `UnrankedRankProfile` 是每份 schema 都有的内建配置。用户自定义配置可 `inherits default` 继承它，再用自己的三段表达式覆盖。`setFirstPhaseRanking` 一旦显式设置，`getFirstPhase` 就返回自己的值而非继承值——"显式优先、继承兜底"在三段上都成立。`RankProfileRegistry.extractName` 处理全局配置键 `[global]`，让跨 schema 的共享配置也能被引用。

## 一次操作里数据怎么变

看一份 schema 声明与一次查询，三相位配置从文本到分值的完整演变。

1. **声明**：`.sd` 里 `rank-profile myrank { first-phase { expression: bm25(title) } second-phase { expression: bm25(title) + 2*click; rerank-count: 100 } global-phase { expression: nativeRank; rerank-count: 50 } }`。`setFirstPhaseRanking` 等把三段字符串各解析成 `RankingExpressionFunction`。
2. **继承归并**：若不显式写 `inherits`，三段都用自己声明的值；缺哪段就 `uniquelyInherited` 从父配置取。
3. **部署编译**：`RankProfileList.deriveRankProfiles` 确认依赖就绪后构造 `RawRankProfile`。`compile()` 展开函数，`Deriver.derive` 抽出三条相位属性重新解析，`vespa.hitcollector.heapsize=100`、`vespa.globalphase.rerankcount=50` 等被写进属性列表并压缩。
4. **分发**：`rankprofiles.cfg` 推到内容节点与容器。节点启动，`RankSetup.configure()` 读属性、`compile()` 建程序骨架。
5. **查询到来**：请求带 `ranking.profile=myrank`。内容节点 `VespaBackend.search` 已校验名字存在，`Matcher::match` 用 myrank 的配置。
6. **命中降级**：`MatchPhaseLimitCalculator` 若发现 myrank 声明了 match-phase 且命中过万，按降级属性排序截断到 `maxHits`，进入首位相位的候选被压到可控规模。
7. **首相位**：`setup_first_phase` 建的程序对每个候选算 `bm25(title)`，按分排进大小为 `heapsize`(100) 的堆。
8. **次相位**：`has_second_phase_rank()` 为真，`setup_second_phase` 对堆里前 100 名算 `bm25(title) + 2*click`，click 从属性列读——因为只对 100 篇算，读属性列的成本可接受。
9. **跨节点归并**：各节点回本地 Top-k，容器 `GlobalPhaseRanker` 按 myrank 的全局相位配置对前 50 名算 `nativeRank` 重排，返回最终结果。

整条链最值得记住的是**候选集三段递减**：match-phase 截到万级 → 首相位堆留 100 → 次相位对 100 名重算 → 全局相位对 50 名终排。每段的重排数就是一个漏斗口，越贵的特征放在越靠后的漏斗。

### 配置没写某段时会怎样

若 myrank 只写了 first-phase、没写 second-phase，`getSecondPhase()` 走 `uniquelyInherited` 从继承链找；若继承链里也没有，返回 null。内容节点侧 `has_second_phase_rank()` 检查 `getSecondPhaseRank().empty()` 为真，于是不建次相位程序——查询直接跳过这一步，首相位堆里的分就是最终分。这不是错误，而是"配置决定流水线长度"的正常行为：三段是可选的能力，不是 mandatory 的三步。

同理，只写 first-phase 不写 global-phase 时，容器侧 `getGlobalPhaseSetup(profile)` 找不到配置，直接返回各节点归并后的 Top-k。三段各自独立存在与否，让一份配置可以只用最便宜的首相位，也可以三层全开。这也解释了为什么选题把三段叫"阶段定义"而不是"必须三个都写"——它们是同一对象上三个可选的表达式字段。

### 重排数与请求覆盖的叠加

schema 里的 `rerank-count: 100` 经 `RawRankProfile.derive` 变成 `vespa.hitcollector.heapsize=100` 写进配置。查询若带 `ranking.rerankCount=200`，`ClusterSearcher` 用请求值覆盖 schema 默认，`HeapSize::lookup(rankProperties, setupDefault)` 优先读请求属性，取到 200。所以同一份 myrank 配置能被不同请求用不同堆大小运行——这正是 A/B 不必重发应用包的原因：表达式编译固定，堆大小是旋钮。

要注意 `totalRerankCount` 与 `rerankCount` 是两个独立旋钮：前者管跨所有节点的总数，后者管单节点。`ClusterSearcher` 的回落条件是"两者都空才用 schema 值"，所以只设其中一个，另一个仍走配置默认。想同时收紧两边，得显式都给。

## 关键取舍

**三段而非一段。** 把排序拆成首/次/全局三段，换来"便宜特征全量、昂贵特征少量"的性价比，代价是配置更复杂、要理解三段各自的候选作用域。对大规模检索，这是必要复杂度。

**表达式编译期固定、重排数查询期可调。** 三段表达式在部署期编译进 `rankprofiles.cfg`，改它要重发应用；`rerankCount` 等可由请求覆盖，即改即生效。这让"调旋钮"与"改算法"有不同的运维成本。

**match-phase 与打分正交。** 一个管命中规模、一个管分值，两边可独立配。把降级误当成打分相位会丢掉排序分；把打分误放到降级会拖慢命中。

**哨兵值 -1 与 Optional 并存。** `globalPhaseRerankCount` 用 -1、其余用 Optional，语义一致但写法不同。这是演进痕迹而非设计——读源码时要按各自缺省判断。

## 边界与常见误解

- **以为三段是三份独立配置，其实它们是同一份 `RankProfile` 对象上的三个字段**：三个 `RankingExpressionFunction` 与三个重排数都挂在一份配置上，查询用 `ranking.profile` 选一份。
- **以为 match-phase 是第四个打分相位，其实它是命中阶段的降级机制**：`MatchPhaseSettings` 管的是候选规模，不产生排序分；三段打分表达式才是排序。
- **以为 match-phase 只给 max-hits 就行，其实 `checkValid` 还要求给 attribute**：两道校验缺一不可，否则部署期抛 "match-phase must specify an attribute"。
- **以为 `rerankCount` 只控制次相位，其实它写进 `vespa.hitcollector.heapsize`、也就是首位相位的堆大小**：次相位对这个堆里的候选重算，两者通过堆衔接。
- **以为 `globalPhaseRerankCount` 缺省是 0，其实是 -1**：getter 与继承都用 `>= 0` 判断，负数代表未设置。
- **以为改表达式能靠请求参数即时生效，其实三段表达式编译进 `rankprofiles.cfg`、要重发应用包**：查询期只能覆盖 `rerankCount` 等数值旋钮。
- **以为多继承时排序表达式随便取一份，其实 `uniquelyInherited` 在多份值不同时报错**：来源必须唯一，否则拒绝部署。
- **以为全局相位在内容节点算，其实它在容器侧 `GlobalPhaseRanker` 跨节点执行**：次相位才在内容节点内，两者作用域不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/RankProfile.java` | `FIRST_PHASE/SECOND_PHASE/GLOBAL_PHASE` | 三段表达式常量与解析 setter/getter |
| `config-model/src/main/java/com/yahoo/schema/RankProfile.java` | `getRerankCount` | 三段重排数与继承归并 |
| `config-model/src/main/java/com/yahoo/schema/RankProfile.java` | `MatchPhaseSettings.checkValid` | match-phase 两道部署期校验 |
| `config-model/src/main/java/com/yahoo/schema/derived/RawRankProfile.java` | `derive` | 三段表达式抽出重解析、属性派生与压缩 |
| `config-model/src/main/java/com/yahoo/schema/derived/RankProfileList.java` | `deriveRankProfiles` | 按依赖就绪分批并发编译配置 |
| `config-model/src/main/java/com/yahoo/schema/DefaultRankProfile.java` | `DefaultRankProfile` | 每份 schema 的内建 default 配置 |
| `searchlib/src/vespa/searchlib/fef/ranksetup.h` | `RankSetup` | 内容节点按配置建各相位排名程序 |
| `searchcore/src/vespa/searchcore/proton/matching/match_tools.cpp` | `setup_first_phase` | 首/次相位程序的装配 |
| `container-search/src/main/java/com/yahoo/search/ranking/GlobalPhaseRanker.java` | `getGlobalPhaseSetup` | 容器侧全局相位重排 |

## 参考

- [Vespa 文档：Rank profiles](https://docs.vespa.ai/en/reference/rank-profile-reference.html)：first/second/global-phase 的声明语法与重排数。
- [Vespa 文档：Ranking](https://docs.vespa.ai/en/ranking.html)：三分段排序的设计动机与调优建议。
- [Vespa 源码：RankProfile.java](https://github.com/vespa-engine/vespa/blob/master/config-model/src/main/java/com/yahoo/schema/RankProfile.java)：三段表达式与 match-phase 校验的完整定义。

## 与主核 / AI 的关系

三相位结构是"把昂贵计算放到漏斗后段"的经典范例，五条工程启示如下。

1. **分阶段打分是可扩展排序的前提。** 便宜特征全量、昂贵特征只对少量候选——给 agent 设计重排流水线时，先想清楚每阶段吃的候选规模，再决定放什么特征。
2. **重排数是显式的漏斗口。** 每段候选规模都是可调数字，越往后越小。把它们做成旋钮而非硬编码，才能按延迟预算调。
3. **编译期算法与查询期旋钮要分开。** 表达式编译进配置、重排数请求可调——改算法要重发、调旋钮即时生效。分清这条边界是运维与实验设计的基本功。
4. **降级与打分要正交。** match-phase 管候选规模、三段表达式管分值，两个旋钮独立。把两者混在一起会让调优互相干扰。
5. **多来源配置要强制唯一。** `uniquelyInherited` 在多份父配置值不同时报错，宁可拒绝部署也不隐含选择。给 agent 做配置继承时，"来源不明就报错"比"随便取一份"更安全。
