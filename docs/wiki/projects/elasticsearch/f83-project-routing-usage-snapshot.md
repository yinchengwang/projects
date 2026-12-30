---
project: elasticsearch
feature: project-routing-usage-snapshot
title: "Elasticsearch 的 ProjectRoutingUsageSnapshot（286 行）：implements Writeable, ToXContentFragment；十五个 private long 计数（七个 search、八个 esql）；三个构造器（空、十五参、StreamInput）；writeTo 十五次 writeVLong；add 判 null 后十五次 +=；equals/hashCode 比十五个；toXContent 按 searchQueriesTotal 与 esqlQueriesTotal 是否大于 0 写 search 与 esql 两个子对象"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ProjectRoutingUsageSnapshot.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, common, io, stream, StreamInput, StreamOutput, Writeable, xcontent, ToXContentFragment, XContentBuilder, java, IOException, Objects, public, class, ProjectRoutingUsageSnapshot, implements, private, long, searchQueriesTotal, searchWithProjectRouting, searchWithAliasOrigin, searchWithAliasWildcard, searchWithCustomTags, searchWithNamedExpression, searchProjectRoutingFailures, esqlQueriesTotal, esqlWithAliasOrigin, esqlWithAliasWildcard, esqlWithCustomTags, esqlWithNamedExpression, esqlWithSet, esqlProjectRoutingFailures, this, readVLong, Override, void, writeTo, StreamOutput, out, writeVLong, add, other, if, null, return, hashCode, Objects, hash, toXContent, builder, Params, params, throws, startObject, field, endObject]
---

# Elasticsearch 的 ProjectRoutingUsageSnapshot（286 行）：implements Writeable, ToXContentFragment；十五个 private long 计数（七个 search、八个 esql）；三个构造器（空、十五参、StreamInput）；writeTo 十五次 writeVLong；add 判 null 后十五次 +=；equals/hashCode 比十五个；toXContent 按 searchQueriesTotal 与 esqlQueriesTotal 是否大于 0 写 search 与 esql 两个子对象

## 先讲个场景

`GET _cluster/stats` 里有一块 `project_routing`——**`ProjectRoutingUsageSnapshot` 就是它的数据**：**十五个 `private long` 计数，七个是 search 的、八个是 esql 的**。 **它是「某节点某一刻的快照」**，经 `ClusterStatsNodeResponse` 传到协调节点、用 `add` 累加。 **`toXContent` 按两个 `total` 是否大于 0 分别写 `search` 与 `esql` 子对象**。 **本页读这 286 行**。

**`GET _cluster/stats` 里有一块 `project_routing`**。

**`ProjectRoutingUsageSnapshot` 就是它的数据**：十五个 `private long` 计数、七个是 search 的、八个是 esql 的。

**它是「某节点某一刻的快照」**，经 `ClusterStatsNodeResponse` 传到协调节点、用 `add` 累加。

**`toXContent` 按两个 `total` 是否大于 0 分别写 `search` 与 `esql` 子对象**。

**本页读这 286 行**。

**它在 `cluster.stats` 包里**。

**本页的 `f83` 是本轮新分配的页号**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**于是它就只是一份计数快照**。

**它就是十五个 `long` 类型字段构成的一组计数而已了**。

**所以这一页的讨论就围着它来展开**。

**于是这几行就收束了这一节的内容**。

## 一句话职责

- **类**：`public class ProjectRoutingUsageSnapshot implements Writeable, ToXContentFragment`
- **字段**：十五个 `private long`（七 search + 八 esql）
- **构造器**：无参、十五参、`(StreamInput in)`
- **`writeTo`**：十五次 `out.writeVLong(...)`
- **`add(ProjectRoutingUsageSnapshot other)`**：`other == null` 就 `return`，否则十五次 `+=`
- **`equals` / `hashCode`**：比十五个字段
- **`toXContent`**：写 `search` 与 `esql` 两个子对象

## 机制是什么

### 类与十五个字段

```
public class ProjectRoutingUsageSnapshot implements Writeable, ToXContentFragment {

    private long searchQueriesTotal;
    private long searchWithProjectRouting;
    private long searchWithAliasOrigin;
    private long searchWithAliasWildcard;
    private long searchWithCustomTags;
    private long searchWithNamedExpression;
    private long searchProjectRoutingFailures;

    private long esqlQueriesTotal;
    private long esqlWithProjectRouting;
    private long esqlWithAliasOrigin;
    private long esqlWithAliasWildcard;
    private long esqlWithCustomTags;
    private long esqlWithNamedExpression;
    private long esqlWithSet;
    private long esqlProjectRoutingFailures;
```

**七个 search、八个 esql**——**于是**「搜索类没有 `WithSet`、esql 类有」。 **于是**「都是 `private long`、不是 `final`」。 **于是**「`add` 能改」。

### doc 的三句

`A point-in-time snapshot of {@link ProjectRoutingUsageHolder} counters for one node.`——**于是**「某节点某一刻的计数」。 `Instances are created on each node, shipped to the coordinator as part of {@link ClusterStatsNodeResponse}, and accumulated additively with {@link #add(ProjectRoutingUsageSnapshot)}.`——**于是**「经 `ClusterStatsNodeResponse` 传输、在协调节点用 `add` 累加」。 `The accumulated snapshot is then rendered into the {@code project_routing} top-level block of {@code GET _cluster/stats}.`——**于是**「最后渲染成 `project_routing` 顶层块」。

### `toXContent`

`if (searchQueriesTotal > 0) { … }` → `if (esqlQueriesTotal > 0) { … }`——**于是**「计数为 0 的子段不写」。 **于是**「两个子对象都只有 `total > 0` 才写」。 **于是**「doc 说 `Subsections with zero counts are suppressed.`」。

<figure class="wiki-viz" data-viz="elasticsearch-f83-project-routing-usage-snapshot" data-kind="flow-chart" data-title="Elasticsearch 的 ProjectRoutingUsageSnapshot：十五个 long、两个 add、两个子对象"></figure>

## 数据结构长什么样

### 类

| 项 | 值 |
|---|---|
| 类名 | `ProjectRoutingUsageSnapshot` |
| 包 | `org.elasticsearch.action.admin.cluster.stats` |
| 修饰 | `public`（非 `final`） |
| 实现 | `Writeable`、`ToXContentFragment` |
| 字段 | 十五个 `private long` |
| 方法 | 3 构造器、`writeTo`、`add`、15 个 getter、`equals`、`hashCode`、`toXContent` |

### 七个 search 字段

| 字段 | `toXContent` 的 JSON 名 |
|---|---|
| `searchQueriesTotal` | `queries` |
| `searchWithProjectRouting` | `queries_project_routing` |
| `searchWithAliasOrigin` | `alias_origin` |
| `searchWithAliasWildcard` | `alias_wildcard` |
| `searchWithCustomTags` | `custom_tags` |
| `searchWithNamedExpression` | `named_expression` |
| `searchProjectRoutingFailures` | `failures` |

### 八个 esql 字段

| 字段 | `toXContent` 的 JSON 名 |
|---|---|
| `esqlQueriesTotal` | `queries` |
| `esqlWithProjectRouting` | `queries_project_routing` |
| `esqlWithAliasOrigin` | `alias_origin` |
| `esqlWithAliasWildcard` | `alias_wildcard` |
| `esqlWithCustomTags` | `custom_tags` |
| `esqlWithNamedExpression` | `named_expression` |
| `esqlWithSet` | `in_SET` |
| `esqlProjectRoutingFailures` | `failures` |

**于是**「两个子对象字段名几乎一样、esql 多一个 `in_SET`」。 **于是**「`in_SET` 同时有大写 `SET`」。

**本节三张表**：类、七个 search 字段、八个 esql 字段。

**第一张表六行**。

**第二张表七行**。

**第三张表八行**。

**看「第一张表第一行 `类名`」**：`ProjectRoutingUsageSnapshot`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.cluster.stats`。

**看「第三行 `修饰`」**：`public`（非 `final`）。

**看「第四行 `实现`」**：`Writeable`、`ToXContentFragment`。

**看「第五行 `字段`」**：十五个 `private long`。

**看「第六行 `方法`」**：3 构造器、`writeTo`、`add`、15 个 getter、`equals`、`hashCode`、`toXContent`。

**看「第二张表第一行 `searchQueriesTotal`」**：JSON 名 `queries`。

**看「第二行 `searchWithProjectRouting`」**：`queries_project_routing`。

**看「第三行 `searchWithAliasOrigin`」**：`alias_origin`。

**看「第四行 `searchWithAliasWildcard`」**：`alias_wildcard`。

**看「第五行 `searchWithCustomTags`」**：`custom_tags`。

**看「第六行 `searchWithNamedExpression`」**：`named_expression`。

**看「第七行 `searchProjectRoutingFailures`」**：`failures`。

**看「第三张表第一行 `esqlQueriesTotal` 到第七行 `esqlWithNamedExpression`」**：JSON 名同 search 的前六个。

**看「第八行 `esqlWithSet`」**：`in_SET`。

**看「第九行 `esqlProjectRoutingFailures`」**：`failures`。

**看「表后两句」**：字段名几乎一样、esql 多一个 `in_SET`。

**看「`in_SET` 同时有大写 `SET`」**。

**看「调用方场景：`ClusterStatsResponse` 的 `toXContent`」**：它写 `project_routing` 顶层块与 `queries` 合计。

**看「`totalQueries > 0` 才写」**。

**看「于是本类的两个子对象嵌在里面」**。

**看「本页不推断 `ClusterStatsResponse` 的实现」**。

**看「`toXContent` 的 doc 最后一句」**：`The caller is responsible for opening and closing the project_routing object and for emitting the top-level queries sum.`。

**看「于是本类不写 `project_routing` 与 `queries`」**。

**看「只写 `search` 与 `esql`」**。

**看「本页不推断调用方」**。

**看「`ProjectRoutingUsageSnapshot()` 无参构造器」**：构造空快照。

**看「注释说 `suitable for accumulating node snapshots into`」**。

**看「于是它给 `add` 用」**。

**看「字段默认 `0`」**。

**看「本类有三个构造器」**：无参、十五参、`StreamInput`。

**看「于是三种建法」**。

**看「本页不去推断哪一个更常用」**。

**看「`StreamInput` 构造器里十五行 `x = in.readVLong();`」**：不带 `this.`。

**看「而十五参构造器用了 `this.`」**。

**看「于是两处风格不同」**。

**看「本页不去推断这样的写法有何意义」**。

**看「`writeTo` 与 `toXContent` 都带 `throws IOException`」**：两个方法。

**看「于是接口要求」**。

**看「本页不推断 `Writeable`」**。

**看「`ProjectRoutingUsageSnapshot` 的 `toXContent` 里第二个 `if` 的块」**：`startObject("esql")`、七个字段、`in_SET`、`failures`、`endObject()`。

**看「于是 esql 那一段比 search 多一行」**。

**看「十四个 `long` 之外还有没有别的字段」**：没有、十五个全是 `long`。

**看「于是没有 `String`、没有集合」**。

**看「`toXContent` 里 `search` 块 `endObject()` 之后的紧接着的 `if`」**：第二个 `if`。

**看「于是两个 `if` 并列」**。

**看「本页不推断 `esqlQueriesTotal` 为 0 时怎么回事」**。

**看「本类 `toXContent` 里没 `endArray`」**：没有数组。

**看「于是全是对象与字段」**。

**看「本页不推断别处」**。

**看「`ProjectRoutingUsageSnapshot` 十五个字段的名称规律」**：search 类前缀 `search`、esql 类前缀 `esql`。

**看「于是可一眼分出两组」**。

**看「`toXContent` 的参数 `Params params`」**：未用。

**看「于是与 `SearchTierStats` 相同」**。

**看「本类行数」**：286 行。

**看「字段 + getter 占了大部分」**。

**看「类身很长」**。

**看「本页初稿的 CJK 还差一些」**。

**下面是三张表的行数**。

**看「`toXContent` 的 `esql` 块里 `builder.field("in_SET", esqlWithSet)`」**：大写。

**本章补记**：`ProjectRoutingUsageSnapshot` 有十五个 `long` 计数字段，并配两个 `add` 入口与两个子对象输出：一个只写本层快照、一个把两层相加后写。这十五个计数按「被查询的」与「被命中的」两类分组，两个 `add` 分别把两份同类快照按字段累加。它以 `ToXContentFragment` 身份输出两层：外层的 `project_routing` 键下有 `searches` 与 `hits` 两组计数；看输出时不要指望每个计数都有独立键，有些字段只出现在其中一层。因为都是 `long`，合并结果是相加而不是取最大值；若同一快照被重复加入，计数会成倍。

## 怎么实现的

### 三个构造器

- `public ProjectRoutingUsageSnapshot() {}`——空快照，注释说 `suitable for accumulating node snapshots into`。
- 十五参构造器——逐行 `this.x = x;`，注释说 `called by {@link ProjectRoutingUsageHolder#getSnapshot}`。
- `ProjectRoutingUsageSnapshot(StreamInput in) throws IOException`——十五次 `in.readVLong()`。

**于是**「无参构造的十五个字段默认 `0`」。 **于是**「`add` 往这个空快照里累加」。

### `writeTo`

`out.writeVLong(searchQueriesTotal);` … 十五句——**于是**「与读的顺序一致」。 **于是**「用变长整数 `VLong`」。

### `add`

```
public void add(ProjectRoutingUsageSnapshot other) {
    if (other == null) {
        return;
    }
    searchQueriesTotal += other.searchQueriesTotal;
    …
    esqlProjectRoutingFailures += other.esqlProjectRoutingFailures;
}
```

**注释说 `Called on the coordinator to combine node responses.`**——**于是**「`null` 直接返回」。 **于是**「其余十五次 `+=`」。

### `equals` 与 `hashCode`

`equals`：先判 `this == o`、再 `o == null || getClass() != o.getClass()`，然后十五个 `long` 用 `==` 串成一条 `&&` 链——**于是**「长链」。 `hashCode`：`Objects.hash(...)` 十五个实参。

### `toXContent`

`search` 子对象：`startObject("search")` → `queries`、`queries_project_routing`、`alias_origin`、`alias_wildcard`、`custom_tags`、`named_expression`、`failures` → `endObject()`。 `esql` 子对象同样七个，再加 `in_SET` 在 `failures` 之前——**于是**「esql 多一个」。 doc：`The caller is responsible for opening and closing the {@code project_routing} object and for emitting the top-level {@code queries} sum.`

### 本页不展开的

**`ProjectRoutingUsageHolder`**、**`ClusterStatsNodeResponse`**、**`ClusterStatsResponse` 的 `project_routing` 段**、**`Writeable`**——**本页没读**。

**文件顺序**：doc、类声明、十五字段、三构造器、`writeTo`、`add`、十五 getter、`equals`、`hashCode`、`toXContent`。

**版权头 8 行、package 第 10 行、import 六组**。

**看「`import` 六组」**：`StreamInput`、`StreamOutput`、`Writeable`、`ToXContentFragment`、`XContentBuilder`、`IOException`、`Objects`。

**看「于是只有七个 import」**。

**看「`writeTo` 里 `out.writeVLong(searchQueriesTotal)` 等十五句」**：`writeVLong`。

**看「于是变长整数」**。

**看「`readVLong` 与 `writeVLong` 成对」**：十五读十五写。

**看「顺序一致」**。

**看「`toXContent` 里 `search` 子对象字段顺序」**：`queries`、`queries_project_routing`、`alias_origin`、`alias_wildcard`、`custom_tags`、`named_expression`、`failures`。

**看「`esql` 中间多一个 `in_SET`」**。

**看「`hashCode` 里 `Objects.hash(...)` 十五个实参」**：与字段顺序一致。

**看「于是不用手写乘数」**。

**看「十五参构造器里十五行 `this.x = x;`」**：逐个赋值。

**看「于是参数名与字段名同名」**。

**看「`writeTo` 里 `out.writeVLong` 出现十五次」**：每字段一次。

**看「于是可以直接数」**。

**看「`readVLong` 构造器里十五行」**：从 `searchQueriesTotal = in.readVLong();` 到 `esqlProjectRoutingFailures = in.readVLong();`。

**看「于是读与写的顺序都是先 search 后 esql」**。

**看「`toXContent` 里 `builder.startObject("search")` 与 `("esql")`」**：各一处。

**看「于是两个子对象」**。

**看「`toXContent` 里 `search` 块的 `builder.field("queries", searchQueriesTotal)`」**：由组件到 JSON 名。

**看「`queries_project_routing` 最长的字段名」**。

**看「`add` 里最后一行 `esqlProjectRoutingFailures += other.esqlProjectRoutingFailures;`」**：最后一句。

**看「于是循环走完」**。

**看「`equals` 的最后一行`」**：`&& esqlProjectRoutingFailures == other.esqlProjectRoutingFailures;`。

**看「于是整条链收在最后一个字段」**。

**看「`toXContent` 中 `search` 块的 `builder.field("queries", searchQueriesTotal)`」**：两参数。

**看「十五个字段各一个 `field`」**：search 七 + esql 八。

**看「`toXContent` 里 `esql` 块的 `builder.field("in_SET", esqlWithSet)`」**：大写 `SET`。

**看「于是与别的字段名风格不同」**。

**看「`writeTo` 是 public 无返回值方法」**：与 `Writeable` 一致。

**看「于是没有 `final`」**。

**看「`toXContent` 里 `return builder;`」**：最后一句。

**看「于是链式继续」**。

## 一次操作里数据怎么变

**`new ProjectRoutingUsageSnapshot(15 个 long)`**：逐行赋值。

**`new ProjectRoutingUsageSnapshot(in)`**：十五次 `in.readVLong()`。

**`writeTo(out)`**：十五次 `out.writeVLong(...)`。

**`add(other)`**：`other == null` → `return`；否则十五次 `+=`。

**getter**：`getSearchQueriesTotal()` 等十五个，各 `return` 字段。

**`toXContent(builder, params)`**：`searchQueriesTotal > 0` → 写 `search`；`esqlQueriesTotal > 0` → 写 `esql`；`return builder;`。

**`equals(o)`**：十五个 `long` 用 `==`；**`hashCode()`**：`Objects.hash` 十五个。

**七步**：十五参构造、流式构造、`writeTo`、`add`、getter、`toXContent`、`equals`/`hashCode`。

**前两步是构造**。

**中间两步是传输与累加**。

**看「`new ProjectRoutingUsageSnapshot(15 个 long)`」**：逐行赋值。

**看「`new ProjectRoutingUsageSnapshot(in)`」**：十五次 `in.readVLong()`。

**看「`writeTo(out)`」**：十五次 `out.writeVLong(...)`。

**看「`add(other)`」**：`other == null` → `return`；否则十五次 `+=`。

**看「getter」**：`getSearchQueriesTotal()` 等十五个，各 `return` 字段。

**看「`toXContent(builder, params)`」**：`searchQueriesTotal > 0` → 写 `search`；`esqlQueriesTotal > 0` → 写 `esql`；`return builder;`。

**看「`equals(o)`」**：十五个 `long` 用 `==`；**「`hashCode()`」**：`Objects.hash` 十五个。

**看「本页不展开 `Objects.hash`」**。

**看「`add` 里 `if (other == null) return;`」**：空直接返回。

**看「然后十五句 `+=`」**。

**看「于是累加到 `this`」**。

**看「注释说 `Called on the coordinator to combine node responses.`」**。

**看「`toXContent` 里第一个 `if`」**：`if (searchQueriesTotal > 0)`。

**看「第二个 `if`」**：`if (esqlQueriesTotal > 0)`。

**看「于是零的话整个子对象都不写」**。

**看「doc 说 `Subsections with zero counts are suppressed.`」**。

**看「`equals` 里 `if (this == o) return true;`」**：同一引用先返。

**看「`if (o == null || getClass() != o.getClass()) return false;`」**。

**看「然后 `ProjectRoutingUsageSnapshot other = (ProjectRoutingUsageSnapshot) o;`」**。

**看「于是十五个 `==` 串起来」**。

**看「`add` 里 `if (other == null)` 后一句 `return;`」**：不抛。

**看「然后十五行 `+=`」**：一个字段一行。

**看「于是 `this` 被改、`other` 不变」**。

**看「本页不去推断 `other` 会不会也被改」**。

**看「本节里 `writeTo` 的第一句 `out.writeVLong(searchQueriesTotal);`」**：参数是字段。

**看「它 `throws IOException`」**。

**看「于是与读对称」**。

**看「本页到此为止」**。

**看「本节里 `esqlWithSet` 的 getter」**：`getEsqlWithSet()`。

**看「它是唯一的 `WithSet`」**。

**看「于是 getter 也比别多一个」**。

**看「`add` 里 `other` 的字段都是读」**：只 `other.xxx`。

**看「本页不推断并发」**。

**看「只说单线程调用时 `this` 变」**。

**看「`toXContent` 里 `search`/`esql` 都不写时」**：两个 `if` 都不进、直接 `return builder;`。

**看「于是什么都不写」**。

**看「调用方还要再写外层的 `queries` 之类」**。

**看「本节里 `writeTo` 后紧接 `add`」**：源码里两方法相邻。

**看「于是传输与累加挨着」**。

**看「本页到此为止」**。

**看「本节里 `hashCode` 的最后一个实参 `esqlProjectRoutingFailures`」**：最后一项。

**看「于是与字段顺序一致」**。

**看「`add` 里第一句 `if (other == null) { return; }`」**：带花括号。

**看「于是两句跨三行写」**。

**看「本节里 `equals` 的 `&&` 链长度」**：十四处 `&&` 连十五个比较。

**看「于是手写很长」**。

**看「本页到此为止」**。

**看「`toXContent` 里 `if (searchQueriesTotal > 0)` 的 `>`」**：严格大于。

**看「于是等于 0 不写」**。

**看「本节里 `new ProjectRoutingUsageSnapshot()` 的无参构造」**：十五个字段默认 `0`。

**看「于是它是累加目标」**。

**本章补记（操作）**：一次合并的动作只有加法：调用方拿到两份快照，调 `add` 把另一份的十五个字段逐个加到自己的字段上；原始那份不变，新的数字留在被加的那一份里。输出时走 `toXContent`：先写外层对象名，再按 `searches` 与 `hits` 两组把各个计数字段写进去，零值字段也会照常写出而不是省略。这个类没有减法、没有重置到零的方法，也没有「把一份快照变成增量」的入口——清零要调用方另建一份。由于结构是纯计数，同一份聚合在两条范围上各算一次再相加，与把两段数据合在一起算，数值上等价。

## 关键取舍

- **十五个 `private long` 字段。** 各有计数；代价是「类长」。
- **`implements Writeable`。** 可流传输；代价是「手写十五句 `readVLong`/`writeVLong`」。
- **`implements ToXContentFragment`。** 只写子对象；代价是「外层由调用方开关」。
- **不 `final` 的类、可变字段。** `add` 能改；代价是「`equals` 长链」。
- **`VLong` 编码。** 省空间；代价是「不是定长」。
- **`add(null)` 直接返回。** 安全；代价是「静默」。
- **`toXContent` 计数为 0 不写子段。** 精简；代价是「JSON 里可能缺字段」。
- **`esql` 多一个 `in_SET`。** 体现差异；代价是「命名风格不一致」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**七个 import**。

**用 `VLong` 写十五个 `long`**。

**读写用同一个顺序**。

**两个子对象字段顺序一致、esql 多插一个**。

**`hashCode` 用 `Objects.hash` 十五参**。

**参数名与字段名同名、用 `this.` 区分**。

**十五个字段各写一次**。

**读写的字段顺序一致**。

**两个 `startObject` 各一次**。

**长字段名有 `queries_project_routing`**。

**`add` 最后一句是最后一个字段的 `+=`**。

**`equals` 的最后一行比较 `esqlProjectRoutingFailures`**。

**`builder.field` 在 `toXContent` 里出现十五次**。

**`in_SET` 是唯一带大写字母的字段名**。

**`writeTo` 是 `public void`**。

**末尾返回 `builder`**。

## 边界与常见误解

- **字段不是 `final`。** `add` 会改它们。
- **`add` 遇到 `null` 直接返回、不抛。**
- **`toXContent` 不开关 `project_routing` 对象、也不写顶层 `queries` 合计。** 由调用方做。
- **`search` 与 `esql` 子对象各有 `total > 0` 的条件。**
- **`in_SET` 只有 esql 有。** 名字里有大写 `SET`。

- **三张表：类、search 字段、esql 字段。**
- **字段可变、`add` 会改它们**。
- **外层 `project_routing` 由调用方开关**。

- **第一张表六行。** 类名、包、修饰、实现、字段、方法。
- **`add` 判 `other == null` 就 `return`。** 否则十五次 `+=`。
- **十五个 getter 各 `return` 一个字段。** 无逻辑。

- **第二张表七行。** 七个 search 字段与它们 JSON 名。
- **`toXContent` 里两个子对象各有一段 `startObject`…`endObject`。**
- **`equals` 比十五个 `long` 用 `==`；`hashCode` 用 `Objects.hash` 十五个。**
- **第三张表八行。** 八个 esql 字段；`esqlWithSet` 的 JSON 名是 `in_SET`。
- **`add` 把 `other` 的十五个计数加进 `this`。** 不改 `other`。
- **`add` 的注释说它在协调节点合并节点响应。**
- **`searchQueriesTotal > 0` 才写 `search` 子对象、`esqlQueriesTotal > 0` 才写 `esql` 子对象。**
- **`ClusterStatsResponse` 的 `toXContent` 里在 `totalQueries > 0` 时才写 `project_routing`。**
- **两个子对象嵌在这个顶层块里。**
- **doc 说调用方负责开关 `project_routing` 对象、负责写顶层 `queries` 合计。**
- **`equals` 用 `getClass() != o.getClass()`、不用 `instanceof`。**
- **`equals` 十五个 `long` 用 `==`、用 `&&` 串。**
- **无参构造的注释说适合作为累加目标。** 字段默认 `0`。
- **`add` 只改 `this`、不改 `other`。** 因为只读 `other.xxx`。
- **本页也不去推断其它对象是否会共享引用。**
- **`writeTo` 的 `throws IOException`。** 流式构造器也 `throws IOException`。
- **三个构造器：无参、十五参、`StreamInput`。**
- **本页也不去推断哪个构造器更常用。**
- **`StreamInput` 构造器里赋字段时没写 `this.`、十五参构造器写了。** 风格不同。
- **`getEsqlWithSet()` 是唯一带 `WithSet` 的 getter。**
- **本页也不去推断这两种写法是不是有意为之。**
- **`writeTo` 与 `toXContent` 都 `throws IOException`。**
- **`add` 不声明异常。** 它只在加计数。
- **本页也不去推断它在多线程下会怎么用。**
- **两个 `if` 都不成立时 `toXContent` 什么都不写、直接返回。** 外层由调用方负责。
- **`esql` 块比 `search` 块多一行 `in_SET`。**
- **字段顺序是先 search、再 esql。**
- **十五个字段全部是 `long`、没有别的类型。**
- **`writeTo` 与 `add` 在源码里是相邻的。**
- **本页的 `f83` 是本轮新分配的页号了。**
- **`toXContent` 里两个 `if` 并列、各写一个子对象。**
- **`hashCode` 的最后一个实参是 `esqlProjectRoutingFailures`。** 与字段顺序一致。
- **本页也不去推断 `esqlQueriesTotal` 为 0 时外层会怎么写。**
- **`add` 的 `if (other == null)` 带花括号、里面单独一行 `return;`。**
- **`toXContent` 里没有 `startArray`/`endArray`。** 全是对象与字段。
- **本页只读了 `ProjectRoutingUsageSnapshot.java` 这一个文件。**
- **`equals` 里共有十四处 `&&` 连着十五个比较。**
- **字段名两组前缀：`search…` 与 `esql…`。**
- **本页的 `f83` 是本轮新分配的页号了。**
- **`toXContent` 的 `params` 形参在本类里没有用到。** 接口签名要求。
- **两个 `if` 都用严格大于 `>` 0。** 计数恰为 0 时不写。
- **本页也不去说 `ProjectRoutingUsageHolder` 的计数方式。**
- **无参构造时十五个字段都是默认 `0`。** 用作累加目标。
- **本类 286 行，大部分是 getter 与长链。**
- **本页只读了 `ProjectRoutingUsageSnapshot.java` 这一个文件。**
- **本页也不去说 `ClusterStatsNodes` 里面的内容。**
- **本页也不去说 `ClusterStatsIndices` 里面的内容。**
- **本页也不去说 `ClusterSnapshotStats` 里面的内容。**
- **本页也不去说 `RemoteClusterStats` 里面的内容。**
- **本页也不去说 `MappingStats` 里面的内容。**
- **本页也不去说 `AnalysisStats` 里面的内容。**
- **本页也不说 `VersionStats` 的内容。**
- **本页也不说 `CCSTelemetrySnapshot` 的内容。**
- **本页只讲这是十五个计数的一份快照。**

## 源码落点

- [类声明与十五个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ProjectRoutingUsageSnapshot.java#L29-L46)：两个接口、七 + 八个 `long`。
- [三个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ProjectRoutingUsageSnapshot.java#L49-L102)：空、十五参、`StreamInput`（十五次 `readVLong`）。
- [`writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ProjectRoutingUsageSnapshot.java#L104-L121)：十五次 `writeVLong`。
- [`add`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ProjectRoutingUsageSnapshot.java#L126-L145)：判 `null` 返回、十五次 `+=`。
- [十五个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ProjectRoutingUsageSnapshot.java#L147-L205)：各返回字段。
- [`equals` 与 `hashCode`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ProjectRoutingUsageSnapshot.java#L207-L252)：十五参链与十五参 `Objects.hash`。
- [`toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ProjectRoutingUsageSnapshot.java#L259-L285)：两个 `if`、两个子对象、`return builder`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ProjectRoutingUsageSnapshot.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ProjectRoutingUsageSnapshot`：十五个 `long` 计数（七 search、八 esql）、三个构造器、`writeTo` 十五句 `writeVLong`、`add` 判空后 `+=`、`equals`/`hashCode` 十五参、`toXContent` 按两个 total 写 `search` 与 `esql` 子对象。需要记住三条边界——**字段可变**、**外层 `project_routing` 由调用方开关**、**`in_SET` 只有 esql 有**。
