---
project: vespa
feature: query-canonicalizer-shape
title: 查询规范化：QueryCanonicalizer与形状收敛
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/QueryCanonicalizer.java
    symbols: [QueryCanonicalizer, queryCanonicalization, canonicalize, recursivelyCanonicalize, canonicalizeThis, collapseLevels, collapseFalse, removeDuplicates, CanonicalizationResult, error, success, isError]
  - path: container-search/src/main/java/com/yahoo/prelude/query/CompositeItem.java
    symbols: [CompositeItem, extractSingleChild, getItemIterator, getItemCount, subitems]
  - path: container-search/src/main/java/com/yahoo/prelude/query/NonReducibleCompositeItem.java
    symbols: [NonReducibleCompositeItem, extractSingleChild]
  - path: container-search/src/main/java/com/yahoo/prelude/query/EquivItem.java
    symbols: [EquivItem]
  - path: container-search/src/main/java/com/yahoo/prelude/query/FalseItem.java
    symbols: [FalseItem, ItemType]
  - path: container-search/src/main/java/com/yahoo/prelude/query/WeakAndItem.java
    symbols: [WeakAndItem, getTargetHits, getTotalTargetHits]
  - path: container-search/src/main/java/com/yahoo/search/query/properties/DefaultProperties.java
    symbols: [DefaultProperties, MAX_QUERY_ITEMS]
  - path: container-search/src/main/java/com/yahoo/prelude/query/parser/AllParser.java
    symbols: [AllParser]
  - path: container-search/src/main/java/com/yahoo/search/query/rewrite/RewriterFeatures.java
    symbols: [RewriterFeatures]
---

# 查询规范化：QueryCanonicalizer与形状收敛

## 先讲个场景

用户在 YQL 里写 `and(a, and(b, c))`，另一个人写 `and(and(a, b), c)`——逻辑上都是"三个词全中"，可打到内容节点的查询树形状却不同。容器里又有 Searcher 把词拆成 `equiv`、又有人插入 `weakAnd` 包一层，树形越绕，核内优化器要处理的节点越多，缓存键也越难稳定。Vespa 的做法是在查询下发前跑一遍 `QueryCanonicalizer`：它不改查询语义，只整理形状——去掉空节点、把同型嵌套拍平、重复项删掉、单孩子节点直接换成那个孩子、遇到 FALSE 就按与或的语义收缩。整理完再数一遍节点数，超过 `maxQueryItems` 上限就拒绝。这一页拆开 `canonicalize` 的递归顺序、五种改写动作各自动了哪类节点、哪些位置类项被明确保护不许合并，以及规范化为什么同时服务于"形状收敛"与"非法查询拦截"两个目标。读懂之后你会明白，为什么两个写法不同的查询最后能命中同一份缓存，以及为什么规范化不是优化器——它只动形状，不动语义。

## 一句话职责

`QueryCanonicalizer` 在查询下发前从根到叶递归遍历查询项树，用 `collapseFalse`、`collapseLevels`、`removeDuplicates` 与 `extractSingleChild` 把不同写法收敛成同一形状，同时检查空查询与节点数上限，返回 null 表示合法、错误消息表示拒绝。

## 机制是什么

### 它有两个入口，一个共享内核

`canonicalize(Query query)` 从 `query.getModel().getQueryTree()` 取树，并从属性链读 `DefaultProperties.MAX_QUERY_ITEMS` 作为上限（缺省 10000）；`canonicalize(QueryTree tree)` 把上限设为 `Integer.MAX_VALUE`，表示不设限。`private canonicalize(QueryTree, Integer maxQueryItems)` 才是内核。这个分层让调用方按需选择：完整请求走带上限的版本，纯树操作走无限版本。返回值故意保持老 API 形态——`result.error().orElse(null)`，合法返回 null、非法返回错误字符串。调用方（如 `AllParser`、`RuleEngine`、`GroupingExecutor`、`RewriterFeatures`、`NGramSearcher`）拿到非 null 就把它塞进 Result 的错误里，查询不会下发。

### 递归是"孩子优先"

`recursivelyCanonicalize(Item item, ListIterator<Item> parentIterator)` 先看是不是 `CompositeItem`：是的话先对每个孩子递归，孩子出错立刻返回；孩子全部处理完才 `canonicalizeThis(item, parentIterator)`。为什么孩子优先？因为改写可能删掉孩子——比如把某个 NullItem 从父节点的子列表里移除，若先处理父再处理孩子，父节点基于旧形状做的判断就失效了。孩子优先保证每一层看到的都是已经整理过的子树。

### canonicalizeThis 的五步改写

`canonicalizeThis` 按顺序做五件事：① 若 item 是 `NullItem` 就从父的 iterator 里 `remove()`；② 若不是 `CompositeItem` 直接成功返回；③ `collapseFalse(composite, parentIterator)` 处理 FALSE 孩子，若整个 composite 被替换成 FALSE 就直接成功返回；④ `collapseLevels(composite)` 拍平同型嵌套；⑤ 若是 `EquivItem` 再 `removeDuplicates`；⑥ 若孩子数为 0 就从父移除；⑦ `extractSingleChild()` 若返回一个孩子，就用 `parentIterator.set(child)` 把整个 composite 换成那个孩子。这不是"一步到位"的重写，而是一串小改写依次作用，每一步只管一类节点。

### collapseLevels：只合并同型同设置的节点

`collapseLevels(CompositeItem)` 分两路：`RankItem` 与 `NotItem` 只折第一个孩子（它们语义上只关心首位）；`AndItem`/`OrItem`/`WeakAndItem` 对每个孩子都尝试折。真正动手的 `collapseLevels(composite, iterator)` 有严格条件：孩子的 class 必须与父完全相同（`child.getClass() != composite.getClass()` 就不动）；WeakAnd 还要 `equalWeakAndSettings` 比较 `targetHits` 与 `totalTargetHits`，设置不同就不折。条件满足才 `i.remove()` 删掉孩子、`moveChildren` 把孙辈搬进父的子列表。这就是"不同写法收敛成同一棵树"的核心：嵌套的同型 And/Or 被拍成一层，但 WeakAnd 的目标命中数不同就保留边界——因为那是语义差异，不是形状差异。

### collapseFalse：与/或/非各有规则

`containsFalse` 只看直接孩子里有没有 `FalseItem`。有 FALSE 时：`AndItem` 整个被 `parentIterator.set(new FalseItem())` 替换（与里有假必为假）；`OrItem` 只把 FALSE 孩子删掉（或里的假不贡献）；`NotItem` 与 `RankItem` 看第一个孩子是不是 FALSE——是就整个换成 FALSE，否则删掉其余 FALSE 孩子；其他 composite 不处理。这套规则把查询改写产生的 FALSE 节点按布尔代数化简，同时避免把 FALSE 当作普通叶子留在树里浪费节点数。

### removeDuplicates：只去重等价的短语与块

`removeDuplicates(EquivItem)` 从后往前扫，对每个待删候选 `deleteCandidate`，只在同一 class 的前提下比较三类项：`PhraseItem` 比 `getIndexedString()` 相等、`PhraseSegmentItem` 比 `getIndexedString()` 相等、`BlockItem` 比 `stringValue()` 相等，相等就 `composite.removeItem(i)`。为什么只去重这三类？因为它们承载"同一个词形/同一个块"的语义，重复出现纯粹是改写产生的冗余；其他项（比如带权重的词）即使字面相同也可能权重不同，贸然去重会改语义。

### 形状收敛与缓存

规范化不改语义——拍平 And 的嵌套、去掉单孩子包装、删重复短语，命中集都与改写前一致。它改变的是形状：同一逻辑查询的不同写法收敛到同一棵树。`AllParser` 解析完就调 `canonicalize(root)`，`RewriterFeatures` 在改写后调它做清理——这两处保证进核前的树是"标准形"。形状一致让后续优化器看到的结构可预测，也让查询缓存的键更稳定：两棵被拍平成同一形状的树，序列化后的字节一致，能命中同一份缓存条目。

<figure class="wiki-viz" data-viz="vespa-canonicalizer-step-machine" data-kind="step-machine" data-title="查询项树逐项规范化的推进过程：孩子优先、先去空与 FALSE、再拍平同型、最后抽单孩子"></figure>

## 数据结构长什么样

### 三类参与者

| 类型 | 角色 | 在规范化里的动作 |
|---|---|---|
| `NullItem` | 空查询节点 | 直接从父 iterator 删除 |
| `FalseItem` | 永不命中的节点 | 按 And/Or/Not 语义收缩或删除 |
| `CompositeItem` | 复合节点基类 | 递归遍历、拍平、抽单孩子的主要对象 |

`CompositeItem` 持 `private List<Item> subitems = new ArrayList<>(4)`，初始容量 4 暗示典型查询孩子数不多。`getItemIterator()` 给出可增删的 `ListIterator<Item>`——规范化正是在这个迭代器上 `remove()`、`set()`、`add()`。`extractSingleChild()` 的默认实现是"孩子数为 1 就返回那个孩子"，但它是可被覆写的钩子：有些复合项即使只有一个孩子也不能被替换。`PhraseItem` 与 `PhraseSegmentItem` 也覆写了它，在返回孩子时把父的 weight 传给孩子——因为短语的权重不能被丢掉。

### 不可约复合项：规范化的禁区

`NonReducibleCompositeItem extends CompositeItem`，类注释说得很清楚：这类复合项指定的语义在"单孩子换成孩子"后不再成立。它把 `extractSingleChild()` 覆写成 `final` 并返回 `Optional.empty()`——任何改写器调用它都拿不到孩子，于是 `parentIterator.set(...)` 那一步不会发生。仓里有三个类继承它：`WeakAndItem`（弱与的 targetHits 权重）、`MapMatchItem`（映射匹配）、`SameElementItem`（同元素约束）。这三类都是"父节点本身携带语义"的节点，孩子无法替代。这是规范化"明确的禁区"的源码落点：节点即便只剩一个孩子也保留，因为父节点承载的语义不能拆到孩子身上。

### 结果与错误

`CanonicalizationResult` 只有一个字段 `Optional<String> error`。`success()` 造空 Optional，`error(String)` 造带值 Optional，`isError()` 判断存在错误消息。调用方通过 `error()` 拿到 Optional 再 `orElse(null)`，保留"合法返回 null、非法返回字符串"的老 API。

内核在遍历结束后还做两道整体检查：树为空（`query.isEmpty()`）且没别的错误 → `CanonicalizationResult.error("No query")`；节点数（`query.treeSize()`）超过上限 → error 文案带配置上限与实际节点数。后者用 `result = ...` 覆盖前面的结果，所以节点数超限的优先级高于"No query"——超限时用户看到的是"节点太多"而不是"空查询"，更贴近真实问题。

`treeSize()` 数整棵树有多少 Item，包括叶子与复合节点。上限默认来自 `DefaultProperties.MAX_QUERY_ITEMS`（10000），可由属性链覆盖。`canonicalize(QueryTree)` 把上限设为 `Integer.MAX_VALUE`，等于放弃这道检查——用于明确知道树规模可控的内部场景（如改写后的清理）。

### 改写动作对照表

| 动作 | 触发条件 | 结果 |
|---|---|---|
| 删 NullItem | item 是 NullItem | 从父移除 |
| collapseFalse | 直接孩子含 FalseItem | And→FALSE、Or 删 FALSE、Not/Rank 看首位 |
| collapseLevels | 孩子同类（WeakAnd 还要设置相同） | 删孩子、孙辈上提 |
| removeDuplicates | EquivItem 里同类短语/块相等 | 删靠后的重复项 |
| 抽单孩子 | `extractSingleChild()` 非空且孩子数 0 的处理已完成 | 父节点被孩子替换 |
| 整体检查 | 空树或超 `maxQueryItems` | 返回错误消息 |

<figure class="wiki-viz" data-viz="vespa-canonicalizer-shape-diff" data-kind="state-diff" data-title="规范化改写前后查询树等价的对比：嵌套写法与拍平写法收敛成同一形状"></figure>

## 怎么实现的

### 第一步：从 Query 取树与上限

`canonicalize(Query)` 调 `query.getModel().getQueryTree()` 与 `query.properties().getInteger(DefaultProperties.MAX_QUERY_ITEMS)`。上限来自属性链——Searcher 或 query profile 可以覆盖缺省的 10000，让不同租户有不同复杂度预算。另一重载 `canonicalize(QueryTree)` 直接 `canonicalize(queryTree, Integer.MAX_VALUE)`，用于只想整理形状、不想因节点数拒绝的场景。两个入口共用同一个 private 内核，避免规则分叉。

### 第二步：建根迭代器，从根开始

内核 `canonicalize(QueryTree query, Integer maxQueryItems)` 先 `query.getItemIterator()` 拿到根级 iterator，`rootItemIterator.next()` 取出根项，再 `recursivelyCanonicalize(root, rootItemIterator)` 开始递归。`QueryTree` 是 `RootItem` 的子类，根的 iterator 能替换整棵树的语义根——这正是后面 `parentIterator.set(child)` 能把根换掉的前提。

### 第三步：孩子优先的递归

`recursivelyCanonicalize(item, parentIterator)` 对 `CompositeItem` 先建孩子 iterator 逐个递归。孩子的 `parentIterator` 就是它在父里的 iterator，所以孩子自己被 `set()` 或 `remove()` 时，改的是父的子列表——这是整套改写能原地生效的关键。孩子全部处理完才轮到 `canonicalizeThis(item, parentIterator)` 处理父本身。若某个孩子返回错误，递归立即返回、不再处理兄弟节点。

### 第四步：清 NullItem 与非复合项的早退

`canonicalizeThis` 第一步：若 item 是 `NullItem`，`parentIterator.remove()` 把它从父里删掉。第二步：若不是 `CompositeItem`，直接返回 success——叶子节点没有可整理的结构。这两步把"空节点"与"叶子"快速处理掉，让后续逻辑只面对需要整理的复合节点。

### 第五步：FALSE 的语义化简

`collapseFalse` 先 `containsFalse(composite)` 看直接孩子里有没有 `FalseItem`——不递归，只看一层。有 FALSE 时按节点类型分流：`AndItem` 用 `parentIterator.set(new FalseItem())` 把整个与节点替换为 FALSE（与里有假恒假）；`OrItem` 调 `removeFalseIn(composite.getItemIterator())` 把 FALSE 孩子删掉；`NotItem`/`RankItem` 看第一个孩子是否 FALSE，是则整个换 FALSE，否则删掉其余 FALSE 孩子。注意"replaceByFalse" 为真时 `canonicalizeThis` 直接返回，不再做后面的拍平与抽孩子——因为节点已经不在树里了。

### 第六步：拍平同型嵌套

`collapseLevels(composite)` 按类型分两路：`RankItem` 与 `NotItem` 只对第一个孩子调 collapse（它们只对首位有语义）；`AndItem`/`OrItem`/`WeakAndItem` 对每个孩子都调。具体的 `collapseLevels(composite, iterator)` 取 `i.next()` 得到孩子，若 `child.getClass() != composite.getClass()` 就不动；若是 WeakAnd 还用 `equalWeakAndSettings` 比 `getTargetHits()` 与 `getTotalTargetHits()`，设置不同就不动。满足则 `i.remove()` 删孩子、`moveChildren(child, i)` 把孩子的孩子逐个 `toIterator.add(...)` 搬进来。拍平只动同型——And 里嵌 Or 不会被合并，因为语义不同。

### 第七步：去重 EquivItem 的重复短语

若 composite 是 `EquivItem`，调 `removeDuplicates`。它从 `getItemCount()-1` 往前扫，对每个候选与前面所有孩子比 class 与文本：`PhraseItem` 比 `getIndexedString()`、`PhraseSegmentItem` 比 `getIndexedString()`、`BlockItem` 比 `stringValue()`，相等就删靠后的那个。倒序扫描保证删了后面的不影响前面下标。去重只发生在这三类"等价词形"上，带权重的词、不同类的叶子都不碰。

### 第八步：清孤儿与抽单孩子

若 composite 孩子数为 0，`parentIterator.remove()` 把它删掉——拍平或删 FALSE 后可能留下空壳。然后 `composite.extractSingleChild().ifPresent(parentIterator::set)`：只剩一个孩子时，把父节点换成那个孩子。这一步是"写法收敛"的主力：`and(a)` 变成 `a`、`equiv(phrase(x))` 变成 `phrase(x)`。但对 `NonReducibleCompositeItem`，`extractSingleChild()` 返回 empty，节点保留——这就是禁区。

### 第九步：整体检查与错误返回

遍历结束，`query.isEmpty()` 为真且没有别的错误 → `CanonicalizationResult.error("No query")`。然后 `query.treeSize()` 与 `maxQueryItems` 比，超限 → error 文案带配置上限与实际节点数。最后 `result.error().orElse(null)`：合法返回 null，非法返回字符串。调用方如 `RewriterFeatures` 把错误写进查询的错误列表，查询被挡在下发前。注意错误优先级：节点数超限的赋值覆盖了"No query"，所以超限时报的是超限而不是空查询。

### 第十步：谁在下发前调用它

`AllParser` 解析完查询树就调 `QueryCanonicalizer.canonicalize(root)`；`RewriterFeatures` 在改写流程里调 `canonicalize(qTree)`；`NGramSearcher`、`GroupingExecutor`、`RuleEngine` 也各自在处理前调。多点调用而不是只在链尾调一次，是因为查询树在链中会被多个 Searcher 改写——每次改写后都清理一次，保证后续步骤看到的是标准形。`queryCanonicalization` 常量是它的操作名，用于搜索链排序——框架据此把规范化排改写步骤之间。

### 第十一步：为什么不改语义

拍平 And 嵌套：`and(and(a,b),c)` 与 `and(a,b,c)` 命中集相同；删 NullItem：空节点不贡献命中；删 FALSE（Or 里）：FALSE 不贡献命中；去重 EquivItem 的重复短语：同词形重复不改变"任一命中"的语义；抽单孩子：`and(a)` 与 `a` 命中集相同。每一条改写都能用布尔代数或等价词形解释。反过来，WeakAnd 的同型节点若 `targetHits` 不同就不拍平——那是探索深度差异，拍平会改变召回。禁区与允许区都由"语义是否保持"划出。

<figure class="wiki-viz" data-viz="vespa-canonicalizer-reducible-fork" data-kind="flow-chart" data-title="不可改写的位置类项原样保留的分叉图：可约节点抽单孩子，NonReducibleCompositeItem 原样透传"></figure>

### 它不解决什么

它不做查询改写（把词换成同义词、加层 Rank）——那是 Searcher 与 RuleEngine 的事；它不做核内优化（按代价排孩子、选 Blueprint）——那是 C++ 侧 `Blueprint.sort` 的事；它不改变查询语义，只整理形状；它不序列化查询树——序列化在 `toProtobuf` 里。它管的是"下发前这棵树是不是干净、形状是不是标准"。

### 上下游是谁

- **上游**：`AllParser`、`YqlParser` 等解析器造出初始树，Searcher 链改写它。
- **调用点**：`AllParser`、`RewriterFeatures`、`NGramSearcher`、`GroupingExecutor`、`RuleEngine` 在处理前调 `canonicalize`。
- **被整理的节点**：`NullItem`、`FalseItem`、`CompositeItem` 家族、`EquivItem`、`WeakAndItem`。
- **下游**：形状收敛后的树被序列化下发，节点数受 `MAX_QUERY_ITEMS` 约束。

## 一次操作里数据怎么变

看一条写法绕的查询从解析到下发，规范化对树形做了什么。

1. **解析**：用户输入 `and(title contains "wireless", and(body contains "charging", null))`。`AllParser` 造出根 `AndItem`，两个孩子：叶子 `WordItem(wireless)` 与嵌套 `AndItem`。嵌套 And 里是 `WordItem(charging)` 与一个 `NullItem`。
2. **根层递归**：`recursivelyCanonicalize(root, rootIterator)` 先处理根的两个孩子。第一个孩子是叶子，`canonicalizeThis` 早退成功。
3. **孩子层处理嵌套 And**：对嵌套 And 的孩子先递归。`NullItem` 被 `parentIterator.remove()` 删掉；`WordItem(charging)` 早退。然后处理嵌套 And 本身：`collapseFalse` 无 FALSE 不动；`collapseLevels` 无同型孩子不动；孩子数从 2 变 1；`extractSingleChild()` 返回 `WordItem(charging)`，`parentIterator.set(...)` 把嵌套 And 换成这个叶子。
4. **根层整理**：现在根的孩子是 `WordItem(wireless)` 与 `WordItem(charging)`。`collapseLevels` 检查：根是 AndItem，孩子是 WordItem，class 不同，不拍平；没有 FALSE、不是 EquivItem、孩子数 2，不抽单孩子。根保持。
5. **整体检查**：树非空；`treeSize()` 是 3（根 + 两叶），小于 `maxQueryItems=10000`。`CanonicalizationResult.success()` → 返回 null，查询合法。
6. **另一个写法**：用户改成 `and(and(title contains "wireless", body contains "charging"), null)`。解析后根 And 的孩子是嵌套 And 与 NullItem。递归：嵌套 And 两个叶子孩子早退；嵌套 And 本身孩子数 2、与父同型 → `collapseLevels` 把它拍平，两个叶子上提到根，嵌套 And 被删；NullItem 被删。最终根是 And 带两个 WordItem——与第一种写法收敛成同一棵树。
7. **缓存命中**：两棵树序列化后的字节一致，查询缓存键相同，第二次查询命中第一次的缓存条目——这就是"形状一致"的收益。
8. **禁区示例**：若查询是 `weakAnd(targetHits:10, weakAnd(targetHits:20, a, b), c)`，外层 WeakAnd 的同型孩子因为 `equalWeakAndSettings` 判定 10≠20 不拍平，树保持嵌套。即便某个 WeakAnd 只剩一个孩子，`NonReducibleCompositeItem.extractSingleChild()` 返回 empty，节点不会被替换——弱与目标命中数的绑定不可拆。

这条链最值得记住的是**改写顺序**：孩子优先 → 删空/FALSE → 拍平同型 → 去重 Equiv → 抽单孩子 → 整体检查。顺序不能乱：先删空节点再数孩子数，先拍平再抽单孩子，先整理子树再整理父节点。

### 超上限时发生什么

若用户输入一条带一万个以上词的查询，`treeSize()` 超过 `maxQueryItems`，内核返回 "Query tree exceeds allowed item count. Configured limit: 10000 - Item count: 10045"。调用方把这条消息写进查询错误，查询不下发。注意规范化本身已经跑完——它不是"检测到太大就不整理"，而是"整理完再数"，避免因为冗余节点误判超限。有些冗余（重复短语、空节点）被清掉后，原本超限的查询可能降到上限内而通过——这也是"先整理再检查"的实际收益。

## 关键取舍

**孩子优先 vs 父优先。** 孩子优先保证父节点改写时看到的子树已经整理完，代价是要维护父子双向的 iterator 引用。父优先会基于旧子树做判断，可能留下空壳或重复节点。

**同型拍平 vs 跨型合并。** 只合并 class 完全相同的节点，WeakAnd 还要设置相同。宁可多留几层嵌套，也不冒改语义的风险——And/Or 的同型拍平是安全的，跨型合并会改变布尔结构。

**去重只认等价词形。** EquivItem 里只对短语、短语段、块三类去重，带权重的词不去重。保守的判别条件换来了"绝不误删有差异的项"，代价是重复权重词可能留在树里多占节点。

**不可约节点保留。** `WeakAndItem`、`MapMatchItem`、`SameElementItem` 都继承 `NonReducibleCompositeItem`，把 `extractSingleChild` 封死，单孩子节点保留。多留一个节点换语义保真，这是规范化"不改语义"底线的直接体现。

**多点调用 vs 链尾一次。** 多个 Searcher 各自在处理前调规范化，保证每一步看到的都是标准形；代价是重复遍历树的开销。查询树通常节点数不多，这点开销换来的是各步骤之间形状约定的一致性。

## 边界与常见误解

- **以为规范化会合并所有嵌套节点，其实只合并 class 完全相同且（WeakAnd 时）设置相同的节点**：And 里嵌 Or 不合并，WeakAnd 目标命中数不同不合并。
- **以为规范化改语义，其实每条改写都能用布尔代数解释**：拍平 And、删 NullItem、删 Or 里的 FALSE、抽单孩子都不改变命中集。
- **以为 WeakAnd 只剩一个孩子会被抽成孩子，其实 `NonReducibleCompositeItem.extractSingleChild()` 返回 empty**：弱与目标命中数的绑定不可拆，这是明确的禁区。
- **以为 FALSE 节点一律删除，其实 And 里的 FALSE 会把整个 And 换成 FALSE**：Or 里才只是删掉 FALSE 孩子，Not/Rank 看首位。
- **以为 EquivItem 里所有重复项都删，其实只删同 class 且文本相等的短语/短语段/块**：带权重的词即使字面相同也不碰。
- **以为节点数超限就不整理，其实先整理完再 `treeSize()` 计数**：冗余节点被清掉后可能降到上限内而通过。
- **以为错误返回优先级是"先遇到先报"，其实节点数超限的赋值覆盖"No query"**：超限时报的是超限消息。
- **以为规范化只在解析后跑一次，其实多个 Searcher 与执行器在处理前各调一次**：每次改写后都清理，保证后续步骤看到标准形。
- **以为 `canonicalize(QueryTree)` 也检查节点数上限，其实它传 `Integer.MAX_VALUE`、等于不设限**：只有完整请求入口才从属性链读 `MAX_QUERY_ITEMS`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/prelude/query/QueryCanonicalizer.java` | `canonicalize` / `recursivelyCanonicalize` / `canonicalizeThis` | 递归遍历与五步改写的主流程 |
| `container-search/src/main/java/com/yahoo/prelude/query/QueryCanonicalizer.java` | `collapseFalse` / `collapseLevels` / `removeDuplicates` | 三类具体改写动作 |
| `container-search/src/main/java/com/yahoo/prelude/query/NonReducibleCompositeItem.java` | `extractSingleChild` | 不可约节点的禁区 |
| `container-search/src/main/java/com/yahoo/prelude/query/EquivItem.java` | `EquivItem` | 重复短语去重的容器 |
| `container-search/src/main/java/com/yahoo/prelude/query/parser/AllParser.java` | `AllParser` | 解析后规范化调用点 |
| `container-search/src/main/java/com/yahoo/search/query/properties/DefaultProperties.java` | `MAX_QUERY_ITEMS` | 节点数上限的属性键 |

## 参考

- [Vespa 文档：Query API](https://docs.vespa.ai/en/query-api.html)：查询树、YQL 语法与下发前的处理流程。
- [Vespa 文档：Query profile reference](https://docs.vespa.ai/en/reference/query-profile-reference.html)：`maxQueryItems` 等复杂度上限的配置方式。
- [Vespa 源码：QueryCanonicalizer.java](https://github.com/vespa-engine/vespa/blob/master/container-search/src/main/java/com/yahoo/prelude/query/QueryCanonicalizer.java)：规范化规则与错误返回的完整实现。

## 与主核 / AI 的关系

查询规范化是"在边界上把多样性收敛成标准形"的典型，五条工程启示如下。

1. **标准形是缓存与优化的前提。** 同一逻辑查询的不同写法收敛成同一棵树，缓存键才稳定。给 agent 设计请求归一化时，先想清楚哪些差异是语义差异、哪些只是写法差异，只收敛后者。
2. **改写顺序要显式记录。** 孩子优先、先删后数、先拍平后抽孩子——顺序错了会留下空壳或误判上限。把顺序写进代码注释与文档，比让它藏在调用顺序里更可靠。
3. **禁区比允许区更能说明边界。** `NonReducibleCompositeItem` 用覆写把 `extractSingleChild` 封死，明确"这类节点不可拆"。给 agent 做自动改写时，先标出禁区，再谈允许的规则——否则优化器会在语义边界上翻车。
4. **保守判别优于激进合并。** 去重只认同 class 同文本、拍平只认同型同设置，宁可多留节点也不误改。在正确性敏感的链路上，"少做一点"通常比"多做一点"安全。
5. **校验放在整理之后。** 先规范化再数节点数，让冗余被清掉后重算——这比"先拒绝"更友好，也不会因可清理的冗余误伤合法查询。给 agent 做输入校验时，先归一再校验往往比直接校验原始输入更准确。
