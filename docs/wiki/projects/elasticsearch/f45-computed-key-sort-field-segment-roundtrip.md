---
project: elasticsearch
feature: computed-key-sort-field-segment-roundtrip
title: "索引排序键在段里只存「不能算」的壳：三个字段的读写往返、两个拒绝钥匙的方法，与一个「永远有序」的比较器"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/ComputedKeySortField.java
    symbols: [PROVIDER_NAME, nullsFirst, ComputedKeySortField, nullsFirst, getIndexSorter, cantComputeKeys, getComparator, equals, hashCode, InOrderComparator, after, compare, setTopValue, value, getLeafComparator, Provider, readSortField, writeSortField]
  - path: server/src/main/java/org/elasticsearch/index/CloseUtils.java
    symbols: [SUCCEEDED, executeDirectly, NO_SHARDS_CREATED_EXECUTOR]
  - path: server/src/main/java/org/elasticsearch/index/TimestampBounds.java
    symbols: [updateEndTime, startTime, endTime, toString]
---

# 索引排序键在段里只存「不能算」的壳：三个字段的读写往返、两个拒绝钥匙的方法，与一个「永远有序」的比较器

## 先讲个场景

时序索引按「截断到整点的时间戳」排序。这个排序键不是文档里的原始字段，而是由映射里的表达式算出来的——比如把 `@timestamp` 按一小时向下取整。索引写入时用一个能算键的排序字段，保证段内文档的物理顺序符合这条排序。

问题出在**读回**：从段里读出来的索引排序，只保存了「按什么排序」，不保存「怎么算」。而 Lucene 的 `SortField` 接口里既有「给搜索用的比较器」，也有「给合并排序用的比较器」，两者都隐含「能从文档取值」的能力。这些读回来的壳必须**在这两个方法上拒绝工作**，同时在第三个方法上撒谎——否则会静默地给出错误结果，而不是报错。


问题的本质是**「声明」与「能力」被拆到了两个地方**：段文件里只能放声明（因为段是合并、复制的单位，不能携带一段可执行的映射逻辑），而算法留在映射侧。两者需要能被对齐校验，否则「段里的排序是否真的符合索引排序」这件事无法检查。于是段里那份声明必须能被读回、能被比较，却不能被当作算法来用。
## 一句话职责

`ComputedKeySortField` 是「索引排序键」在段里的表示：三个字段（键文本、是否反序、缺失键排前还是排后）、一个写入/读回的正反序列化、两个在被问「怎么取值」时抛 `IllegalStateException` 的方法、以及一个**报告所有文档都已有序**的比较器。它旁边的 `CloseUtils` 与 `TimestampBounds` 是同一个包里另外两个「小而精确」的工具，本页一并说明它们的边界。

## 机制是什么

### 两个拒绝、一个撒谎

`getIndexSorter()` 返回的 `IndexSorter` 里，`getComparableProviders` 与 `getDocComparator` **都直接抛** `cantComputeKeys()`。这两个方法正是「合并段时怎么重排」的入口——它们需要从文档里取出键值。壳没法算，于是拒绝。

`cantComputeKeys()` 的异常消息写得很具体：`"index sort key [" + getField() + "] read from a segment can't compute keys"`。**它点名了「从段里读回来的」这一来源**，与「从映射构建的排序字段」形成对照——后者是能算的，注释里明确说「由 `IndexSortParser#resolve` 从映射构建的那个才能算」。

`getComparator(int, Pruning)` 却返回一个 `InOrderComparator`，而它的 `compareBottom(doc)` 与 `compareTop(doc)` 恒返回 `after`——一个非零的常数。于是**任何文档都与前一个「不相等，且按排序方向看是排在其后的」**。

注释解释了为什么需要这个撒谎：「只有 `CheckIndex` 会用段里读回来的排序比较文档」，而「报告每个文档都在前一个之后」会让比较在这个排序字段处停下。也就是说：**这个方法的存在不是为了正确排序，而是为了让一个只做检查的调用方不把事情闹大**。

三个方法的分工构成了这份代码的核心张力：对真正需要算键的调用方（合并、搜索）拒绝，对一个只做一致性检查的调用方假装一切有序。

<figure class="wiki-viz" data-viz="es-f45-computed-key-three-answers" data-kind="layer-graph" data-title="三个入口的三种回答：两处抛异常、一处恒报有序"></figure>

### 缺失键的哨兵值由「反序」与「排前」共同决定

构造函数这一行把两个布尔组合成一个 `Long` 常量：

```
super(key, Type.LONG, reverse, nullsFirst == reverse ? Long.MAX_VALUE : Long.MIN_VALUE);
```

`SortField` 的第四个参数是「缺失值」。当 `nullsFirst == reverse` 时用 `Long.MAX_VALUE`，否则用 `Long.MIN_VALUE`。

这条表达式可以逐格验证：`reverse = false, nullsFirst = true` → `true == false` 为假 → `MIN_VALUE`。在正序里，最小值的文档排最前，符合「缺失排前」。`reverse = false, nullsFirst = false` → `false == false` 为真 → `MAX_VALUE`，正序里排最后，符合「缺失排后」。`reverse = true, nullsFirst = true` → 相等 → `MAX_VALUE`，反序里最大值排最前。四种组合都对。

注释还加了一句边界：「键值恰好等于该哨兵值时会与缺失键并列，与长整型字段的行为一致」。这是**已知且接受**的退化——键空间的一端被让给了哨兵。

<figure class="wiki-viz" data-viz="es-f45-computed-key-null-sentinel" data-kind="matrix-grid" data-title="两个布尔的四种组合与四个哨兵值"></figure>


这三个回答的正确性依赖一条外部事实：「只有 `CheckIndex` 会用段里读回来的排序比较文档」。这条事实写在 `getComparator` 的注释里，是本文件最脆弱也最关键的一处假设——一旦有别的调用方拿它当真比较器，排序就会在无报错的情况下错乱。
## 数据结构长什么样

### 三个字段、两个内部类、一个静态提供者

| 成员 | 形态 | 作用 |
|---|---|---|
| `PROVIDER_NAME` | `"ComputedKeySortField"` | 段里登记提供者的名字 |
| `nullsFirst` | `boolean`，`final` | 缺失键排前还是排后 |
| `key` / `reverse` | 继承自 `SortField` | 键文本与方向 |
| `InOrderComparator` | `private static final class` | 恒报「已在其后」的比较器 |
| `Provider` | `public static final class extends SortFieldProvider` | 读写往返 |

`InOrderComparator` 的 `after` 字段在构造时按 `reverse` 定出：`reverse ? 1 : -1`。注释解释了这层反号：「`CheckIndex` 对反序会把比较结果乘 -1」。也就是说比较器给出 `after` 之后，外层的乘法再把它翻成正的「排在后面」。**符号的翻转发生在两个地方，必须互相抵消**，否则反序索引会被判成无序。

`value(int slot)` 返回 `null`、`setTopValue` 与 `setBottom` 与 `copy` 都是空实现、`setScorer` 空实现——这些方法的存在只是为了满足接口，全部无副作用。

`Provider` 的 `readSortField` 读三个东西：`readString()` 得到键、两个 `readByte()` 分别判为 `== 1` 得到两个布尔；`writeSortField` 对称地写 `writeString` 与两个 `writeByte`。**布尔被写成 0/1 字节而不是 `readBoolean`**——这是 Lucene 这部分 API 的形状，也意味着「反序列化时只有恰好等于 1 才是真」。

<figure class="wiki-viz" data-viz="es-f45-computed-key-roundtrip" data-kind="state-diff" data-title="三个字段的写入与读回"></figure>


### 两个内部类为什么都在这个文件里

`InOrderComparator` 与 `Provider` 都写成嵌套类而不是独立文件，因为它们**只对这一个排序字段有意义**：比较器的行为是「对任何键都报有序」，提供者的读写只服务这三个字段。放在同一个文件里让「三者必须一起成立」这条约束变得显而易见——改字段就要同时改读写，改语义就要同时改比较器。

`InOrderComparator` 的 `compare(int, int)` 返回 0 而 `compareBottom`/`compareTop` 返回常数，这两类的语义不同：前者比的是「堆里两个槽的键」，后者比的是「槽与当前文档」。注释写「报告每个文档都在前一个之后」，落到的正是后者——因为 `CheckIndex` 走的是逐文档的 `compareBottom`。

`FieldComparator<Void>` 的泛型参数是 `Void`，于是 `value(int slot)` 只能返回 `null`、`setTopValue` 只能接收 `null`。**用 `Void` 而非任意类型，让「这个比较器没有值」这件事写在类型里**——调用方想取值也取不到。

`Provider` 是 `public static final` 的，且必须有一个无参构造——因为 Lucene 按名字反射创建它。`PROVIDER_NAME` 常量只在这里一处定义、被 `super(PROVIDER_NAME)` 与 `getProviderName()` 共用，于是「名字」只有一个来源。

`ComputedKeySortField` 自身不覆写 `getField()`/`getReverse()`——它们来自 `SortField`，因为键文本与方向就存在父类的字段里。子类只额外持有 `nullsFirst` 这一个布尔。

`equals` 用模式匹配 `o instanceof ComputedKeySortField other` 而不是强转加判空，于是「类型不对」与「类型对但内容不同」被合并成一次判断。`hashCode` 里 `Boolean.hashCode(nullsFirst)` 会产生两个不同的常量，与 `super.hashCode()` 按 31 混合——这与 `equals` 里多比较一项是对称的。
## 怎么实现的

### 相等性多比一处，哈希也多混一处

`equals` 是 `o instanceof ComputedKeySortField other && super.equals(other) && nullsFirst == other.nullsFirst`——先模式匹配，再比父类，再比 `nullsFirst`。`hashCode` 对称地写成 `super.hashCode() * 31 + Boolean.hashCode(nullsFirst)`。

**为什么要多比这一项？** 因为 `nullsFirst` 虽然在构造时通过哨兵值影响了父类的字段，但它本身没有被父类记录为一个独立属性。两个排序字段可能哨兵相同而 `nullsFirst` 不同——比如 `(reverse=false, nullsFirst=true)` 与 `(reverse=true, nullsFirst=false)` 都得到 `MIN_VALUE` 吗？回看上表：前者是 `MIN_VALUE`，后者是 `MAX_VALUE`。所以这条具体不会撞。但反序为真、`nullsFirst` 为真与反序为假、`nullsFirst` 为真…逐格对照可以确认四种组合的哨兵各不相同。于是 `nullsFirst` 这一项在 `equals` 里的作用更像是**防御性的显式化**：不依赖「哨兵值已经编码了这个信息」这条间接关系。

<figure class="wiki-viz" data-viz="es-f45-computed-key-three-shapes" data-kind="flow-chart" data-title="两个拒绝点、一个撒谎点与一条反号回路"></figure>

### 同包另两个工具：一个「用当前线程跑异步」，一个「只许往后推」

`CloseUtils.executeDirectly(action)` 把一个「天然异步」的动作（比如关分片）在当前线程上同步执行完，并把它交给 listener 的异常重新抛出来。

实现上它没有用 `PlainActionFuture`，注释给了理由：「也可以但那会因为异常改写与中断处理而难以提取出精确的 Exception——见 #108125」。于是它自己拿一个 `AtomicReference<Exception>`，配一个 `ActionListener.assertOnce(...)` 包住真正的 listener：成功塞 `SUCCEEDED`、失败塞原异常。

`SUCCEEDED` 是一个**静态匿名 `Exception` 子类**，且覆写 `fillInStackTrace()` 直接返回 `this`——不采集栈。这是「用一个对象当哨兵」的典型手法：它永不抛出，只用来区分「成功」与「listener 没被调用过」。

之后的提取顺序是 `SUCCEEDED` → `RuntimeException` 直接抛 → `IOException` 直接抛 → `assert false`（不可达）→ 若仍非 `null` 则包成 `RuntimeException("unexpected exception on shard close", e)` → 若为 `null` 则**什么都不做**。最后那条分支的注释写得很直白：「否则 listener 没完成，这是个 bug，但在这里抛什么都帮不了谁」。**一个明确记录下来的「不处理」**。

`NO_SHARDS_CREATED_EXECUTOR` 是一个 `Executor`，`assert false` 之后仍然 `r.run()`——注释写「万一我们错了，生产环境需要真的把任务跑起来」。于是断言在开发期抓错用，运行期仍保留正确性。

`TimestampBounds` 更小：两个 `long` 字段（`startTime` 与 `endTime`，都是自 epoch 的毫秒），一个公共构造接受两个 `Instant`、一个私有构造接受两个 `long`。唯一的更新方法是 `updateEndTime`，它**只允许把结束时间往后推**：

```
if (current.endTime > newEndTimeMillis) throw IllegalArgumentException(...)
return new TimestampBounds(current.startTime(), newEndTimeMillis);
```

错误消息里同时打印了旧值与新值。**没有对应的 `updateStartTime`**——起始时间在创建后完全不变。这条不对称正是时序索引的语义：起点固定、终点随时间推进。


三份工具的共同点是**都在为「一个几乎不该出错的地方」做精确防御**：排序壳防的是「有人拿它算键」、`executeDirectly` 防的是「异步关闭吞掉异常类型」、`TimestampBounds` 防的是「终点被改小」。
## 一次操作里数据怎么变

设一条索引按 `DATE_TRUNC(1 hour, @timestamp)` 做索引排序、正序、缺失键排前。

写入阶段用从映射构建的排序字段（能算键）。段写完，排序信息被 `Provider.writeSortField` 写进段：`writeString("DATE_TRUNC(1 hour, @timestamp)")`、`writeByte(0)`（不反序）、`writeByte(1)`（缺失排前）。**只写了这三样，没有写任何计算方式。**

备份恢复时 `Provider.readSortField` 读回：键文本、`reverse = false`、`nullsFirst = true`。构造时 `false == false`…等一下，是 `nullsFirst == reverse` 即 `true == false` 为假，于是缺失值取 `Long.MIN_VALUE`。得到一个「知道自己是什么排序、但不会算」的壳。

此后若有一次段合并尝试用这个壳：`getIndexSorter().getDocComparator(reader, maxDoc)` 抛 `IllegalStateException ("... can't compute keys")`。合并被挡住——**这是有意的：合并必须用能算键的排序字段，不能拿壳去凑**。

若 `CheckIndex` 拿它比较文档：`getComparator` 返回 `InOrderComparator(after = -1)`（反序为假），`compareBottom` 恒返回 `-1`，`CheckIndex` 乘 -1 后得到正数，判为「排在其后」。**检查通过**——壳没有被用去真的排序，只是让它别在检查里报出假阳性。

再看 `updateEndTime`：当前 `[1000, 2000]`，新起点仍是 1000、新终点 3000。`2000 > 3000` 为假，通过，返回 `[1000, 3000]`。如果新终点是 1500，`2000 > 1500` 为真，抛 `IllegalArgumentException`，消息里给出 `[2000]` 与 `1500`。**终点只能单调不减**。

最后看 `CloseUtils.executeDirectly` 的一个失败路径：动作把 `IOException("disk full")` 交给 listener。`onFailure` 把它塞进引用；`executeDirectly` 取出来，`instanceof IOException` 命中，原样抛出——**异常类型没有被包一层 `ExecutionException`**，这正是它绕开 `PlainActionFuture` 的理由。若动作给的是一个 `CheckedException` 以外的奇怪异常，则会走到 `assert false` 那一行，然后被包成 `RuntimeException("unexpected exception on shard close", e)`。


再看一个与 `equals` 有关的场景：两个壳 `(reverse=false, nullsFirst=true)` 与 `(reverse=false, nullsFirst=false)` 的键文本相同。父类层面它们只有缺失值不同（`MIN_VALUE` 与 `MAX_VALUE`），`super.equals` 已经能区分。再看 `(reverse=false, nullsFirst=true)` 与 `(reverse=true, nullsFirst=false)`：前者 `MIN_VALUE`、后者 `MAX_VALUE`，也能区分。于是四种组合的壳两两不等——`nullsFirst` 那一项在当前实现下确实是冗余的，但把它写出来能保证「将来若哨兵策略改变，相等性仍然正确」。

第七个场景是读写往返的一个细节：`writeByte((byte)(sortField.nullsFirst ? 1 : 0))` 写的是 1 或 0，而 `readSortField` 判的是 `in.readByte() == 1`。于是任何非 1 的字节都被读成「假」——包括理论上不该出现的 2 或负数。这条不对称在正常数据下不可见，但它说明**解码比编码宽松**。
## 关键取舍

- **壳只存三样，不存算法。** 段里的排序声明可以自校验；代价是任何需要算键的路径必须用另一份排序字段，壳在那些方法上直接抛。
- **两个拒绝 + 一个撒谎。** 拒绝合并与搜索，假装检查通过；代价是这份代码的正确性依赖「只有检查会调第三个方法」这条外部事实。
- **缺失值用两端哨兵。** 四个组合各决定一个常量，不需要额外的 `nullsFirst` 参与排序；代价是键等于哨兵值时与缺失并列。
- **`executeDirectly` 自己拿监听器而不是 `PlainActionFuture`。** 能精确提取原始异常类型；代价是手写哨兵与三分支提取。
- **`updateEndTime` 只许往后推，没有 `updateStartTime`。** 起点不可变、终点单调；代价是不能事后纠正起始时间。


三份工具的取舍有个共同形状：**在「多知道一点」与「少依赖一点」之间，都选了后者**。壳不试图猜算法、`executeDirectly` 不依赖 `PlainActionFuture` 的异常改写、`TimestampBounds` 不允许重置起点。
## 边界与常见误解

- **壳不能用来合并或排序。** `getIndexSorter()` 的两个方法都抛异常，这是设计而非缺陷。
- **`getComparator` 的比较器永远报「有序」。** 它是给 `CheckIndex` 用的，不能当作真正的比较器依赖。
- **反号在比较器与调用方各出现一次。** 比较器给 `after = reverse ? 1 : -1`，`CheckIndex` 对反序再乘 -1，两者必须互相抵消。
- **`nullsFirst` 在 `equals` 里被单独比较。** 不依赖「哨兵值已编码该信息」这条间接关系。
- **`executeDirectly` 在 listener 从未被调用时什么都不抛。** 注释明确承认这是 bug 但选择不处理。
- **`TimestampBounds` 没有 `updateStartTime`。** 只有终点能推进。

- **`nullsFirst` 的显式比较是防御性的。** 四种组合的哨兵各不相同，当前它冗余；写出来是为了将来改哨兵策略时仍正确。
- **比较器的两个方法与两个内部方法语义不同。** `compare(slot, slot)` 返回 0、`compareBottom(doc)`/`compareTop(doc)` 返回常数；`CheckIndex` 走的是后者。
- **解码比编码宽松。** 编码只写 0/1，解码只认 1 为真，其余字节一律当假。
- **提供者必须有无参构造。** Lucene 按名字反射创建，`PROVIDER_NAME` 是唯一的登记入口。
- **`getField()` 与 `getReverse()` 来自父类。** 子类只额外存 `nullsFirst`，其余三项在 `SortField` 里。
- **`equals` 用模式匹配而不是强转。** 类型不符与内容不符被合并成一判断，`hashCode` 与之对称。
## 源码落点

- [排序字段的声明与哨兵](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/ComputedKeySortField.java#L21-L42)：`PROVIDER_NAME`、`nullsFirst == reverse ? Long.MAX_VALUE : Long.MIN_VALUE`、以及「键等于哨兵会并列」的注释。
- [两个拒绝](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/ComputedKeySortField.java#L44-L63)：`getIndexSorter` 的 `getComparableProviders`/`getDocComparator` 抛异常、`cantComputeKeys` 的消息文本点名「从段里读回」。
- [撒谎的比较器与相等性](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/ComputedKeySortField.java#L65-L105)：`getComparator` 返回 `InOrderComparator`、`after = reverse ? 1 : -1` 与 `CheckIndex` 乘 -1 的注释、`equals`/`hashCode` 多带 `nullsFirst`。
- [读写往返](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/ComputedKeySortField.java#L122-L141)：`Provider` 的 `readString`/`readByte == 1`/`writeByte`。
- [用当前线程跑异步关闭](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/CloseUtils.java#L25-L70)：`SUCCEEDED` 的 `fillInStackTrace` 覆写、`assertOnce` 包装、五段提取顺序、`NO_SHARDS_CREATED_EXECUTOR` 的「断言后仍然 run」。
- [时间界的单向推进](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/TimestampBounds.java#L11-L55)：`updateEndTime` 的比较与消息、两个 `Instant` 构造、`startTime`/`endTime` 的注释「第一个合法 / 第一个不合法」。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/index/` 下的 `ComputedKeySortField.java`、`CloseUtils.java`、`TimestampBounds.java`，本页所有符号的出处。
- [Lucene `SortField` / `SortFieldProvider` 文档](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/SortField.html)：本页只用它确认「排序字段既提供搜索比较器也提供合并用排序器、段里通过 `SortFieldProvider` 读写」这一形态。

## 与主核 / AI 的关系

这是「把一个能力分成『能算』与『只记得』两份」的一个具体做法：映射侧拥有算法、段侧只留声明，两者靠同一套三个字段对齐，而段侧的壳在两个方法上拒绝、在一个方法上撒谎。需要记住的三条边界是——壳不能参与合并、它的比较器永远报有序、以及 `executeDirectly` 在 listener 从未被调用时选择「什么都不做」。把「永远有序」的比较器当成真的比较器依赖，会让排序在没有任何报错的情况下错乱。
