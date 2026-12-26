---
project: bleve
feature: token-frequency-and-index-stats
title: "词频表的两把开关：要不要词向量（位置那列）、要不要频次规范（计数那列）；以及一张按名字建的索引统计表，读时加读锁、用两个原子计数，把整张表 JSON 化"
page_type: feature
schema_version: 2
refs:
  - path: analysis/freq.go
    symbols: [TokenFrequency, TokenStream, FieldIndexingOptions, TokenFrequencies, TokenFreq, TokenLocation, IncludeTermVectors, SkipFreqNorm, ArrayPositions, Start, End, Position, Frequency, SetFrequency, Locations, Term]
  - path: index_stats.go
    symbols: [IndexStat, IndexStats, statsMap, MarshalJSON, NewIndexStats, Register, UnRegister, String, searches, searchTime, indexes, mutex, json, atomic, indexStats]
---

# 词频表的两把开关：要不要词向量（位置那列）、要不要频次规范（计数那列）；以及一张按名字建的索引统计表，读时加读锁、用两个原子计数，把整张表 JSON 化

## 先讲个场景

分析器把原文切成「词流」之后，索引器要的是一张**「词 → 出现几次 + 出现在哪儿」**的表。

**同一个词可能出现多次**——**于是要把它归到一条里、计数加一、位置追加。** **而有些场景不要位置、有些不要计数**——**于是两个开关各管一列。**

另一件事：一个索引要能报「查过几次、共用多久、底层存储的统计」——**于是有一张把多个索引的统计放在一起的表。**


第二层麻烦是**「一个进程里多个索引的统计怎么摆在一起」**：查几次、多久、底层怎么样。

**两件事都在「索引」这条线上。**

**下面分开看。**

**这一节到此。**

**下面逐个看。**

**这一节结束。**

**下面按字段与实现分开讲这些细节、���带上几条边界。**

**下面按词频表与统计表两个文件分开看。**

**这两个文件合起来一百来行、各自不到八十五行。**
## 一句话职责

`TokenFrequency(tokens, arrayPositions, options)` 收一个词流、一个数组位置、一个选项位，返回 `map[string]*TokenFreq`。每个 `TokenFreq` 有 `Term`、`Locations`、以及一个频率；`options.IncludeTermVectors()` 决定要不要位置、`!options.SkipFreqNorm()` 决定要不要计数。`IndexStats` 是一张 `map[string]*IndexStat` 加一个读写锁，三个方法（`Register`/`UnRegister`/`String`）；`IndexStat` 是两个原子计数与一个指向索引的指针，外加 `MarshalJSON`。

## 机制是什么

### 开头那句「按词流长度开表」

```
rv := make(map[string]*index.TokenFreq, len(tokens))
```

**`len(tokens)` 只是「容量提示」**——**于是表一开始就按「最多可能有多少个不同的词」预留。** **若每个词都不同、一次都不扩容；若有很多重复、那只是多占些内存。**

### 开关一：`IncludeTermVectors()`

**要词向量时，先开一块与词流等长的位置数组**：

```
tls := make([]index.TokenLocation, len(tokens))
tlNext := 0
```

**于是「每条出现一个 `TokenLocation`」**——**而它们在数组里按出现次序排。**

**每个位置填四样**：`ArrayPositions`（那个数组位置、**同一个切片赋值给每个位置**）、`Start`、`End`、`Position`。

**`ArrayPositions` 那项值得记**：**它是「这个字段在哪个数组位置」（比如嵌套数组的下标）**——**同一批词流里的每个位置都拿到同一个 `arrayPositions`。** **于是那几个 `TokenLocation` 里那个字段是同一个切片。**

**那个 `tlNext` 是手工游标**：**每处理一条、`+1`。** **于是 `&tls[tlNext]` 取到的是「这一条的位置」。**

**把 `&tls[tlNext]` 挂到那个条目下**：

```
if ok { curr.Locations = append(curr.Locations, &tls[tlNext]) } else { ... Locations: []*index.TokenLocation{&tls[tlNext]} ... }
```

**一个词第一次出现时新建条目、位置列表只含这一条**；**之后每次出现都往那个列表追加。** **注意列表里放的是「指向数组元素的指针」**——**于是每个位置只存一份、条目只是引用它。**

### 开关二：`!options.SkipFreqNorm()`

```
if !options.SkipFreqNorm() { curr.SetFrequency(curr.Frequency() + 1) }
```

**「不跳过频次规范」时计数加一**——**这条在两个分支里各出现一次。** **而「跳过」时呢？**——**条目照样建、位置照样记（若要），但频次不再加。**

**于是「跳过频次规范」不等于「不建条目」**——**表还是那张表、只是每个条目的计数值保持原样（新建时是零？还是别的——本页只确认它不被加）。**

<figure class="wiki-viz" data-viz="bleve-f24-token-freq-two-switches" data-kind="flow-chart" data-title="一遍扫描，两种开关"></figure>

<figure class="wiki-viz" data-viz="bleve-f24-index-stats-table" data-kind="matrix-grid" data-title="一张统计表：一把读写锁、两个原子"></figure>

### 两个分支的重复

**「要词向量」与「不要」这两段**各写了一遍建条目、加频次的代码**——**前者多了位置那几行。** **于是「开关一」决定进哪个分支、而「开关二」在两个分支里各被判一次。

**这条「两个开关、一个分支」的组合**：**若都不要位置、但计数——进 else 分支。** **若要位置、但不计数——进 if 分支、跳过加频次那行。** **四种组合都走得通。**

### `IndexStat` 与 `IndexStats`

```
type IndexStat struct { searches uint64; searchTime uint64; i *indexImpl }
```
**两个 `uint64` 加一个指针**。`statsMap()` 把三样放进一个 `map[string]interface{}`：**`index` → 内层索引的 `StatsMap()`、`searches` → 原子读、`search_time` → 原子读。** **`MarshalJSON` 就是「`statsMap()` → `json.Marshal`」。**

```
type IndexStats struct { indexes map[string]*IndexStat; mutex sync.RWMutex }
```
**一个 `map[string]*IndexStat` 加一把读写锁**。**`NewIndexStats()` 造一个空表。**

**三个方法**：`Register(index)` 加写锁、把 `index.Stats()` 以 `index.Name()` 为键放进表；`UnRegister(index)` 加写锁、删那个键；`String()` 加**读**锁、把整张表 `json.Marshal` 成串。


把这两层放在一起看，这一页的主题是**「索引写入与观测的两块小表」**。

**`TokenFrequency` 是包级函数、不是方法**——**于是它不依赖任何分析器状态。**

**那个 `options` 是一个位集**——**两个判断用它的两个位。**

**那个 `String()` 的读锁里 `json.Marshal`**——**于是序列化时不会有别人改那张表。**
## 数据结构长什么样

### `TokenFreq` 的三个字段

| 字段 | 类型（按用法） | 说明 |
|---|---|---|
| `Term` | 词本身 | 那个词 |
| `Locations` | `[]*TokenLocation` | 出现位置列表 |
| 频率 | 一个数 | 被 `Frequency()` / `SetFrequency()` 读写 |

**`Term` 与 `Locations` 是公开可见的**（代码里直接赋 `Term:` 与 `Locations:`）——**于是外面能读。** **而频率走「读一个、加一、写回」这两个方法**——**本页只按调用确认这两个方法存在。**

**注意频率不是直接 `curr.frequency++`**——**而是 `SetFrequency(curr.Frequency() + 1)`**——**于是「读、加、写」三步。**

### `TokenLocation` 的四个字段

| 字段 | 来源 |
|---|---|
| `ArrayPositions` | 调用方传的那个切片 |
| `Start` | `token.Start` |
| `End` | `token.End` |
| `Position` | `token.Position` |

**前一个来自参数、后三个来自词流。** **于是「位置」在这里有两层含义**：**字符偏移（`Start`/`End`）、词序号（`Position`）、以及数组里的位置。**

### `IndexStat.statsMap()` 把三种来源合成一个顶层的映射

**内层索引自己给的统计**（`is.i.i.StatsMap()`）与**两个本层的原子计数**被并成一张 `map[string]interface{}`。**于是外面看到的是「一个 JSON 对象、三个键」。**

**注意那个 `is.i.i` 是「两层间接」**——`is` 是一个 `IndexStat`、`is.i` 是一个 `*indexImpl`、`is.i.i` 才是内层那个真正给统计的东西。**本页只按这行代码确认这个两层结构。**

### `IndexStats` 那个包的级变量

**文件最后一行 `var indexStats *IndexStats`**——**一个包级的默认表。** **于是有一个「进程内唯一的统计表」。**


### 词表的两种键

**`rv` 那个映射的键是 `string(token.Term)`**——**一个词的字符串。** **于是同一个词无论出现几次、只占一个键。** **而那个键与 `TokenFreq.Term` 是两个地方存同一个词——**于是「用它查」与「从条目里读」都能拿到那个词。

### `Frequency()` 与 `SetFrequency()`

**这是 `TokenFreq` 的两个方法**——**一个读、一个写。** **本页只看它们被调用：`curr.SetFrequency(curr.Frequency() + 1)`。** **于是频率那列是可变的、而 `Term` 与 `Locations` 是直接当字段用的。**

### `TokenFreq` 是怎么被造的

**两处 `&index.TokenFreq{...}` 字面量**——**要词向量的那个分支多给两样（`Term` 与 `Locations`）、不要的那个只给 `Term`。** **于是「不要位置」时那个 `Locations` 是零值。**

### 那块位置数组是「按词流开、按出现填」

**数组长度 = 词流长度**——**而「实际填了多少」由 `tlNext` 计、最后等于词流长度。** **于是数组正好填满。**

**三样：一个词表、一个位置数组、一张统计表。**

**一个词一个条目。**

**三个词频字段各一列。**

### 那张统计表没有「遍历」的方法

**这个文件里只有 `Register`/`UnRegister`/`String` 三个方法**——**于是要看那张表、只能经 `String()` 或 `MarshalJSON`。** **而 `String()` 是把整张表序列化。**

**一张表里一项一百来字节？**

**本页不推断体积。**

**不推断体积。**

**这里不推断它的字节数。**
## 怎么实现的

### `Register` 与 `UnRegister` 的锁

**两个方法都是「加写锁 → 改映射 → 解锁（`defer`）」**——**于是「改映射」这件事被锁住。** **而 `String()` 用**读**锁**——**多个读可以同时。**

**于是「注册/注销」是排他的、「读整张表」是共享的。** **而 `IndexStat` 那两个计数用原子读**——**于是「单条统计」的读不需要那把表锁。**

### `statsMap()` 每次新建一个映射

**三行往一个新建的 `map[string]interface{}` 里塞三个键**——**于是每次调它都得一次分配。** **这条是「统计」那一侧的简单做法。**

### `String()` 失败时的那句

```
if err != nil { return "error marshaling stats" }
```
**「序列化失败就返回一句写死的英文」**——**于是 `String()` 不返回错误、只返回一个能读的串。** **而 `MarshalJSON` 那边是返回错误的（正常签名）。**


`Register` 的参数类型是接口 `Index`——**于是它能接受任何实现了它的索引。**

**`UnRegister` 的参数只用 `index.Name()`**——**于是注销的是「同名的那个」。**
## 一次操作里数据怎么变

**一个词流里出现两次同一个词、要词向量、不要跳过频次**：

第一次：新建条目 `Term=那个词`、`Locations=[位置0]`、频次 +1 → 1。
第二次：`ok` 为真 → 往 `Locations` 追加位置1；频次 +1 → 2。
**于是「一个条目、两个位置、频次 2」。**

**要词向量、但跳过频次**：同样两个位置，但**频次不加**（停在新建时的值）。

**不要词向量、不跳过频次**：条目照建、频次照加，**但 `Locations` 不填**。

**登记一个索引**：`Register(idx)` → `indexes[idx.Name()] = idx.Stats()` → 之后 `String()` 输出那张表的 JSON。


第六条是「`arrayPositions` 是一个空切片」：**每个 `TokenLocation` 的 `ArrayPositions` 就是那个空的**——**于是「不在数组里」与「在空数组里」在此同形，这一点本页只按赋值确认。**

第七条是「词流为空」：**一个条目都不建、返回一个空映射**——**于是空字段的索引不产生词频。**

第八条是「同一个词出现在两个位置、但不要词向量」：**只计频次、列表为空**——**于是「出现两次」这个信息只在频次里。**

第九条是「一个词出现在三个位置��频次该是 3」：**每出现一次 +1**——**于是计数与出现次数相等（若不跳过）。**

第十条是「同一个词条目的 `Locations` 里两个指针指向同一个元素」：**不可能**——**`tlNext` 每次加一、每个元素只挂一次。**

第十一条是「两个词在词流里交替出现」：**两个条目各自计数、各自位置**——**于是「交错」这件事体现在各自的 `Position` 里。**

第十二条是「同一个词的两个位置里那个 `Start` 与 `End` 不同」：**它们就是每次出现的起止**——**于是「它在哪」与「它多长」都能从位置里读到。**

第十三条是「一次都不跳过频次时、那个 `SetFrequency` 会被调几次」：**每出现一次一次**——**于是它被调 `len(tokens)` 次。**

第十四条是「`Register` 同一个名字两次」：**第二次覆盖第一次的那个 `IndexStat`**——**于是只留最后一份。**

第十五条是「`UnRegister` 一个没登记过的名字」：**`delete` 一个不存在的键无事**——**于是它不报错。**

第十六条是「`String()` 在空表上」：**`json.Marshal` 一个空映射 → `{}`**——**于是空表输出一个空对象。**
## 关键取舍

- **词表按词流长度预留容量。** 少扩容；代价是重复词多时多占内存。
- **位置用一块与词流等长的数组、条目存指针。** 每个位置只存一份；代价是要在数组里活着。
- **两个开关、一个分支。** 四种组合都通；代价是两段代码重复。
- **跳过频次不等于不建条目。** 表还是那张；代价是「频次为零/默认」的条目仍会进表。
- **频次走 `SetFrequency(Frequency()+1)`。** 由那个对象管；代价是每次计数两次方法调用。
- **`IndexStats` 用读写锁。** 读写分离；代价是每次登记/注销一把锁。
- **`IndexStat` 的计数用原子读。** 读单条不要表锁；代价是两个 `uint64` 分开读（不保证同时快照）。
- **`statsMap` 每次新建映射。** 简单；代价是一次分配。
- **`String()` 失败返回写死的一句话。** 不尴尬；代价是丢了具体错误。


九条取舍的共同背景是**它们是两块「用起来很直接」的薄层**：不算核心、但省不得。

**`UnRegister` 收整个 `Index` 而只用它的名字**——**于是它不检查「那个索引是不是登记时那一个」。**
## 边界与常见误解

- **跳过频次规范不等于不建条目。** 条目照建。
- **位置列表里是指针。** 指向那块数组里的元素。
- **`ArrayPositions` 是同一个切片。** 每个 `TokenLocation` 拿到它。
- **两个原子计数分开读。** 不是一个原子快照。
- **`String()` 失败不给错误。** 返回一句写死的话。
- **`IndexStats` 的读是共享锁、写是排他锁。** 读写分离。
- **`indexStats` 是包级变量。** 进程内的默认表。

- **不要词向量时分词的 `Locations` 是零值。** 不填。
- **`arrayPositions` 为空时同形。** 不在数组里。
- **不跳过时频次等于出现次数。** 每出现一次加一。
- **每个位置元素只挂到一个条目下。** `tlNext` 递增。
- **`ArrayPositions` 为空的两种情形同形。** 只看赋值。
- **词的多次出现靠 `Position` 区分。** 交错也能分。
- **`SetFrequency` 每次出现调一次。** 共 `len(tokens)` 次。
- **`Register` 同名字覆盖。** 只留最后一份。
- **`UnRegister` 不存在的键无事。** 不报错。
- **那个统计表只有两个入口。** 登记与注销、外加 `String`。
- **`String()` 是那个表的唯一输出。** 要遍历它没别的入口。
- **空表输出一个空对象。** 经 `json.Marshal`。
- **这张表的遍历入口只有一个。** 就是那个 `String()`。
- **空表输出空对象。** 序列化整张表。
- **空表是空对象。** 序列化整张表就是这个结果。
- **`String()` 不报错。** 失败时给一句写死的话。
## 源码落点

- [`TokenFrequency` 开头那张按词流长度开的表](/D:/opensource-repos/search/bleve/analysis/freq.go#L20-L22)：`make(map[string]*index.TokenFreq, len(tokens))`。
- [要词向量时的位置数组与手工游标](/D:/opensource-repos/search/bleve/analysis/freq.go#L24-L36)：`tls := make([]index.TokenLocation, len(tokens))`、`tlNext`、`ArrayPositions: arrayPositions`、`Start/End/Position: token.*`。
- [同一个词第二次出现时往位置列表追加、否则新建条目](/D:/opensource-repos/search/bleve/analysis/freq.go#L38-L48)：`if ok { curr.Locations = append(...) } else { ... Locations: []*index.TokenLocation{&tls[tlNext]} ... }`。
- [那个频次开关](/D:/opensource-repos/search/bleve/analysis/freq.go#L50-L52)：`if !options.SkipFreqNorm() { curr.SetFrequency(curr.Frequency() + 1) }`，以及 else 分支里同样的几行（L56-L70）。
- [`IndexStat` 的三个字段与 `statsMap()`](/D:/opensource-repos/search/bleve/index_stats.go#L24-L40)：`searches uint64`、`searchTime uint64`、`i *indexImpl`、`is.i.i.StatsMap()`、`atomic.LoadUint64(&is.searches)`、`m["search_time"]`。
- [`IndexStats` 的映射、锁与 `Register`/`UnRegister`](/D:/opensource-repos/search/bleve/index_stats.go#L42-L65)：`indexes map[string]*IndexStat`、`mutex sync.RWMutex`、`i.indexes[index.Name()] = index.Stats()`、`delete(...)`。
- [`String()` 的那把读锁与失败时的写死串](/D:/opensource-repos/search/bleve/index_stats.go#L67-L77)：`i.mutex.RLock()`、`if err != nil { return "error marshaling stats" }`、`return string(bytes)`。
- [包级的默认表](/D:/opensource-repos/search/bleve/index_stats.go#L79)：`var indexStats *IndexStats`。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`analysis/freq.go` 与 `index_stats.go`，本页所有符号的出处。
- [`sync.RWMutex` 文档](https://pkg.go.dev/sync#RWMutex)：本页用它确认「读锁共享、写锁排他」这条语义。

## 与主核 / AI 的关系

这一页讲两件小事：一个把词流变成「词 → 位置列表 + 频次」的表（两个开关各管一列），以及一张能登记多个索引统计的表（读写锁 + 两个原子计数 + 整表 JSON 化）。需要记住的三条边界是——「跳过频次规范」不等于「不建条目」、位置列表里的元素指针指向一块预先开好的数组、以及那两个原子计数是分开读的（不是同时的快照）。把第一条当成「词就不会进表」，会在「只搜索不要打分」的那条路径上得到一个空词表。
