---
project: bleve
feature: index-alias-modes-and-error-enum
title: "一个索引别名有两种形态：只指一个索引时什么都透传、指多个时只剩搜索；以及十三个错误常量共用一个整数类型，而其中最后一个在消息表里没有条目"
page_type: feature
schema_version: 2
refs:
  - path: index_alias.go
    symbols: [IndexAlias, Index, Add, Remove, Swap]
  - path: error.go
    symbols: [Error, ErrorIndexPathExists, ErrorIndexPathDoesNotExist, ErrorIndexMetaMissing, ErrorIndexMetaCorrupt, ErrorIndexClosed, ErrorAliasMulti, ErrorAliasEmpty, ErrorUnknownIndexType, ErrorEmptyID, ErrorIndexReadInconsistency, ErrorTwoPhaseSearchInconsistency, ErrorSynonymSearchNotSupported, ErrorTrainingNotSupported, errorMessages, iota]
  - path: index_stats.go
    symbols: [IndexStat, IndexStats, statsMap, MarshalJSON, NewIndexStats, Register, UnRegister, String, indexStats]
  - path: mapping_vector.go
    symbols: [NewVectorFieldMapping, NewVectorBase64FieldMapping]
---

# 一个索引别名有两种形态：只指一个索引时什么都透传、指多个时只剩搜索；以及十三个错误常量共用一个整数类型，而其中最后一个在消息表里没有条目

## 先讲个场景

一个「索引别名」背后可以是一个索引、也可以是好几个。**只有一个时，它就是那个索引的转发门；有多个时，能做的只有搜索**——增删改对一个多索引别名没有单一含义。

另一个是错误处理：需要一个「按类型判断」的错误——**用字符串比不划算**，于是 Bleve 把错误做成一个整数类型的枚举，每一值配一句英文。


第二层麻烦是**「错误要能被程序分支判断」**：若每条错误都是一句不同的字符串、比较起来既慢又容易写错。

再补一句：这两件事都在「接口层」——一个接口决定别名的行为、一个类型决定错误的判断方式。

**两条都在接口层。**

两个字：形态与类别。
**`IndexAlias` 决定能做什么、`Error` 决定怎么认出失败。**

一句是关于「谁」的范围、一句是关于「哪里错了」的分类。

本页就讲这两个。
## 一句话职责

`IndexAlias` 是一个接口：它嵌入 `Index`、再加 `Add`/`Remove`/`Swap` 三个方法。`Error` 是一个 `int` 类型、实现 `Error() string`；十三个常量由 `iota` 编号；`errorMessages` 是一个从 `Error` 到 `string` 的映射。`IndexStats` 是一个登记表，`IndexStat` 是其中一个条目的快照。

## 机制是什么

### 别名的两种形态写在接口注释里

```
type IndexAlias interface {
    Index
    Add(i ...Index)
    Remove(i ...Index)
    Swap(in, out []Index)
}
```

**它 `embed` 了 `Index`**——于是别名**就是**一个索引（多出来三个改成员的方法）。

**注释把两种模式写得很清楚**：

1. **指向单个索引时**：所有索引操作都有效、原样透传给底下那个索引。
2. **指向多于一个索引时**：**唯一合法的操作是搜索**——这时搜索会在所有底层索引上跑、结果合并。

**于是「一个别名指向多个」时，用它做写入会报错**——`ErrorAliasMulti` 那句消息正是「不能在多索引别名上做单索引操作」。

**还有 `ErrorAliasEmpty`**（对空别名做操作）——**「一个也不指」是另一种错**。

**注释补了一句「Add/Remove/Swap 是原子的」**——**于是可以在别的组件正在操作时安全地改底层集合**。这条是靠实现里的读写锁做到的（`indexAliasImpl` 的 `mutex sync.RWMutex`）。

<figure class="wiki-viz" data-viz="bleve-f23-error-enum-message-map" data-kind="flow-chart" data-title="十三个常量，十二句话"></figure>

<figure class="wiki-viz" data-viz="bleve-f23-alias-two-modes" data-kind="matrix-grid" data-title="别名指着几个索引，就只剩一种活法"></figure>

### `Error` 是一个整数类型、`Error()` 就是查表

```
type Error int
func (e Error) Error() string { return errorMessages[e] }
```

**两行**：`Error()` 只是「按这个数去映射里取一句」。**映射缺项时 Go 返回零值——空串**。

**于是这个类型有两个身份**：它既是「错误码」（可比较、可 switch）、也是「一个 error」（有 `Error()` 方法）。**与 `errors.As`/`==` 之类的用法配合，调用方能按数判断是哪种错。**

### 十三个常量、十二个消息

`const (... ErrorIndexPathExists Error = iota ...)` 从零开始递增——**十三个常量**：

| 值 | 常量 | 消息表里有吗 |
|---|---|---|
| 0 | `ErrorIndexPathExists` | 有 |
| 1 | `ErrorIndexPathDoesNotExist` | 有 |
| 2 | `ErrorIndexMetaMissing` | 有 |
| 3 | `ErrorIndexMetaCorrupt` | 有 |
| 4 | `ErrorIndexClosed` | 有 |
| 5 | `ErrorAliasMulti` | 有 |
| 6 | `ErrorAliasEmpty` | 有 |
| 7 | `ErrorUnknownIndexType` | 有 |
| 8 | `ErrorEmptyID` | 有 |
| 9 | `ErrorIndexReadInconsistency` | 有 |
| 10 | `ErrorTwoPhaseSearchInconsistency` | 有 |
| 11 | `ErrorSynonymSearchNotSupported` | 有 |
| **12** | **`ErrorTrainingNotSupported`** | **没有** |

**最后一个常量在消息表里找不到**——**于是 `ErrorTrainingNotSupported.Error()` 给空串**。**表里十二条、常量十三个**，这正是这页值得看的一处。

**这条不会在编译时报错**——因为映射不是数组、是「键 → 字符串」的表；漏一个键是合法的。


把这两层放在一起看，这一页的主题是**「一个类型两种身份」**：别名既是索引又是集合、`Error` 既是码又是错误。

`Error` 的文档一句话：「a more strongly typed bleve error for detecting and handling specific types of errors」——**强类型的错误，供按类型判断与处理**。

`Error` 那十三个常量里，靠前的几个是「打开索引时可能出的错」——**路径存在、不存在、元数据缺、元数据坏、索引已关**五条。

另有几条是「元数据」的（缺、坏）、以及两个与搜索一致性有关的——**`ErrorIndexReadInconsistency` 与 `ErrorTwoPhaseSearchInconsistency`**。
## 数据结构长什么样

### `IndexStats` 是一个登记表

```
type IndexStats struct {
    indexes map[string]*IndexStat
    mutex   sync.RWMutex
}
```

**它把一个「索引名 → 那个索引的统计快照」记在映射里**。**`NewIndexStats` 返回一个 `&IndexStats{indexes: make(map[string]*IndexStat)}`。** 包级还有一个 `var indexStats *IndexStats`。

**`Register(index Index)`**：加写锁 → `i.indexes[index.Name()] = index.Stats()`。**`UnRegister`**：加写锁 → `delete(...)`。**两者都 `defer Unlock()`。**

**`String()`** 加读锁 → `json.Marshal(i.indexes)` → 若出错返回 `"error marshaling stats"`。**注意：出错时返回那句自造的文字、而不是把错误传出去**——因为它要满足 `String()` 那个无错误的签名。

### `IndexStat` 三个字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `searches` | `uint64` | 用原子读 |
| `searchTime` | `uint64` | 用原子读 |
| `i` | `*indexImpl` | 下面那个真实索引 |

**前两个用 `atomic.LoadUint64` 读**——**因为它们会被并发改**。**而 `i.i.StatsMap()` 是委托给底层索引的。** **`MarshalJSON` 就是把 `statsMap()` 的结果交给 `json.Marshal`**。

### 映射里存的是「快照」而非索引本身

**`Register` 把 `index.Stats()` 塞进映射**——而不是把 `index` 塞进去。**于是之后 `Stats()` 的那些数会变、但登记表里那份是当时拿到的指针**。**它是 `*IndexStat`（一个已经存在的对象）——所以变化仍可见**（若 `Stats()` 每次返回同一个对象的话）。**这一点本页无法确认**——只确认登记表里放的是 `*IndexStat`、不是 `Index`。

### `mapping_vector.go` 整个文件都是 `vectors` 构建标签

```
//go:build vectors
// +build vectors
```

**两句构建约束：新语法 `go:build` 与旧语法 `+build`**——**两者都写是为了兼容**。**这个文件只在带 `vectors` 标签时才编进来**，里面两个函数都委托给 `mapping` 包。


### `indexAliasImpl` 有五个字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `name` | `string` | 构造时写死 `"alias"` |
| `indexes` | `[]Index` | 底层索引的切片 |
| `mutex` | `sync.RWMutex` | 读写锁 |
| `open` | `bool` | 构造时置 `true` |
| `mapping` | `mapping.IndexMapping` | 当所有底层索引映射相同时可缓存一份 |

**`mapping` 那个字段的注释说「若别名里所有索引有同一份映射，用户可在此设一份、免得每个索引都查一次」**——一条缓存。

**`NewIndexAlias(indexes ...Index)` 返回的是 `*indexAliasImpl`、而不是接口**——具体类型被暴露出来。它的默认名字就是 `"alias"`（不是从底层索引拼的）。

### `IndexStats` 的两个字段与包级变量

`IndexStats` 有映射与读写锁；**包级还有一个 `var indexStats *IndexStats`**，以及 `NewIndexStats()` 构造新的。**这个包级变量是一个「默认的全局登记表」。**

`Error` 是一个 `int` 别名类型——**它的底层类型决定它能取负值**（只是这些常量都是非负的）。

`indexAliasImpl` 的 `indexes` 是一个切片——**它没有长度上限**。

`IndexAlias` 的三个方法各自接受变长或切片参数——**可以一次改动多个**。

**在 Go 里，「没有错误」用 `nil` 表示**——**而这个 `Error` 是值类型**：它的零值是 `ErrorIndexPathExists`，那是一个合法的错误。**于是「没有错误」只能用 `nil`、不能用零值。**

**那个 `mapping` 缓存字段可以为空。**
## 怎么实现的

### `Remove` 用「找到第一个相等的、删掉它」

```
for pos, in := range i.indexes {
    if in == index {
        i.indexes = append(i.indexes[:pos], i.indexes[pos+1:]...)
        break
    }
}
```

**`in == index` 是接口值的相等比较**——**两个接口相等要求「动态类型相同、动态值相等」**。**而 `Index` 的动态值是某个具体类型的指针（比如 `*indexImpl`）——指针按身份比。于是同一个索引对象才相等。**

**删的方式是 `append(a[:pos], a[pos+1:]...)`**——**把后面那段挪到前一个位置**。**这会改变那段的顺序吗？不——它正是「把后面往前挪一格」。** **`break` 让它只删一个。**

**而 `Swap(in, out)` 是「先加、再删」**：`append(i.indexes, in...)` 然后对每个 `out` 调 `removeSingle`。**先加后删意味着中间那一刻集合是两边的并集。** **而它是原子（有锁）的——于是别人看不到那个中间态。**

### `Remove` 收到多个名字

```
for _, in := range indexes { i.removeSingle(in) }
```

**`Remove` 是循环调 `removeSingle`**——**一次删多个。** 注意 `removeSingle` 自己没拿锁、锁在 `Remove` 上——**于是两次删在同一个临界区里。**

### `Add` 用 `append` 就完

```
i.mutex.Lock(); defer i.mutex.Unlock()
i.indexes = append(i.indexes, indexes...)
```

**`indexes ...Index` 是一个变长参数**——**一次能加多个**。**没有去重**——同一个索引加两次会在里面出现两次。


`VisitIndexes` 里那句 `i.mutex.RLock()` 与 `i.mutex.RUnlock()` 没有用 `defer`——**是显式的一对**。

`IndexStats` 的 `UnRegister` 用 `delete(i.indexes, index.Name())`——**删不存在的键不报错**（Go 的映射语义）。

`UnRegister` 与 `Register` 成对——**一个加、一个删**。
## 一次操作里数据怎么变

设先用 `NewIndexAlias(a, b)` 造一个别名（两个索引）。`Name()` 会是 `"alias"`（构造时写死了这个名字）；`open` 为 `true`。

若调 `Search`：`len(i.indexes)` 大于 1 → **在 `a` 与 `b` 上都搜、结果合并**。若调一个写入操作：返回 `ErrorAliasMulti`（「不能在多索引别名上做单索引操作」）。

调 `Remove(a)`：加锁 → `removeSingle` 找到 `a`、把它从切片里挪掉 → 剩 `b`。**这时只剩一个了——按注释它又变回「所有操作都透传」的模式。**

调 `Swap([]Index{c}, []Index{b})`：先加 `c`（现在有 b、c），再删 `b` → 剩 `c`。**在锁内完成，外面看不到「b 与 c 都在」那一刻。**

再看 `Error`：`ErrorIndexClosed.Error()` → 读表得到 `"index is closed"`。`ErrorTrainingNotSupported.Error()` → 表里没有 → **得到空串**。若用 `errors.Is(err, ErrorAliasEmpty)`：它按值比较 → 成立。若 `fmt.Errorf("context: %w", ErrorAliasEmpty)` 包一层 → `errors.Is` 仍能解到它。

最后看 `IndexStats.String()`：加读锁 → `json.Marshal(indexes)` 得一串 JSON 文本。**若某个 `IndexStat` 的 `MarshalJSON` 出错 → 返回那句 `"error marshaling stats"`。**


第六条是「`VisitIndexes` 遍历中途要改」：它只加读锁 → 遍历是「读的快照」；**若另一个 goroutine 同时 `Add`（要写锁）会等**。

第七条是「`IndexStats.Register` 同一个名字两次」：第二次覆盖那一条——**映射按名字索引，于是后注册者胜**。

第八条是「`String()` 的 `json.Marshal` 失败」：返回那句 `"error marshaling stats"`——**调用方只看到一句不含原因的文字。**

第九条是「`Add` 之后 `len` 变成几」：变长参数 `indexes` 有几个就加几——**`append(i.indexes, indexes...)` 那个三点展开把切片摊开**。

第十条是「`Swap` 的 `in` 与 `out` 有同一个索引」：先加进去、再 `removeSingle` 找第一个相等的删掉——**那个刚加的那个删掉、原来那份还在（若原来有）。**

第十一条是「`ErrorIndexMetaCorrupt` 的 `Error()`」：读表得 `"cannot open index, metadata corrupt"`——**一句能给人看的说明**。

第十二条是「`IndexStats` 里有的条目、索引关了之后再读它的 `String()`」：**那是一个快照、不是索引本身**——于是关了也能 marshal 出来。

第十三条是「`Add` 时持锁的顺序」：先 `Lock()`、`defer Unlock()`——**后面的 `append` 在锁内**。

第十四条是「`IndexStats.Register` 拿到的是 `index.Stats()`」：**那是另一个函数调用的返回值**——本页不展开它怎么造。

第十五条是「`Remove` 一个不存在的索引」：`removeSingle` 遍历完找不到 → 什么都不做。**不报错。**

第十六条是「`Swap` 删一个不存在的」：`removeSingle` 找不到 → 不动。**不报错。**
## 关键取舍

- **别名嵌入 `Index`。** 它本身就是索引；代价是「多索引别名」这个形态下很多方法会报错。
- **一索引与多索引两种语义。** 简单；代价是调用方要先知道它当前指几个。
- **`Add`/`Remove`/`Swap` 加锁原子。** 可并发改；代价是一把锁。
- **`Swap` 先加后删。** 同一临界区里换个集合；代价是中间那一刻集合是并集（外部看不到）。
- **`Add` 不去重。** 简单；代价是同一个索引能出现两次。
- **错误是整数类型。** 可比较、可 switch；代价是「消息」在另一张表里。
- **消息表是映射。** 简单；代价是漏项不报错、给空串。
- **`IndexStats.String()` 出错回一句自造文字。** 满足签名；代价是调用方不知道真的失败了。
- **`vectors` 标签的双写。** 兼容旧工具链；代价是两行一样的意思。


九条取舍的共同背景是**这是 Bleve 的公共 API 表面**：`IndexAlias` 与 `Error` 都是 `bleve` 包里公开的——于是「稳定的签名」比「强类型」重要。

另有一条：**`errorMessages` 用的是 `map[Error]string` 而不是 `[...]string`**——若用数组、漏项会在编译期发现不了但长度不足时 panic；用映射的漏项是「给空串」。**两种都不在编译期报，但后果不同。**
## 边界与常见误解

- **`ErrorTrainingNotSupported` 的 `Error()` 是空串。** 十三个常量、十二个消息。
- **多索引别名只能搜索。** 其它操作报 `ErrorAliasMulti`。
- **空别名报 `ErrorAliasEmpty`。** 与多索引的错分开。
- **`Add` 不去重。** 同一个可以出现两次。
- **`Swap` 先加后删、同一把锁。** 外面看是一次原子替换。
- **`IndexStat` 用原子读两个计数。** 它们会被并发改。
- **`IndexStats` 存的是 `*IndexStat`、不是索引。** 由 `Register` 从 `index.Stats()` 拿。
- **`mapping_vector.go` 整个文件带 `vectors` 标签。** 不带那个标签就不编译。

- **`Register` 同名覆盖。** 映射按名字索引。
- **`VisitIndexes` 持读锁遍历。** 与 `Add` 的写锁互斥。
- **`Swap` 的 `in` 与 `out` 有交集时**先加后删会把刚加的那个删掉。
- **`Add` 是切片 `append`。** 变长参数逐个加进去。
- **`Error` 是 `int` 的别名类型。** 取了负值也是合法值（但常量里没有）。
- **`IndexStats` 存的是快照指针。** 关了索引也能读出登记表里的内容。
- **`IndexStat` 由 `index.Stats()` 提供。** 本页不展开它怎么造。
- **`errorMessages` 是映射、不是数组。** 所以漏项不编译报错。
- **`Remove`/`Swap` 删不存在的索引不报错。** 遍历找不到就什么都不做。
- **`IndexStat` 的两个方法接收者都是指针。** 于是调用方要拿得到那个指针。
- **零值 `Error` 是 `ErrorIndexPathExists`。** 不是「没有错误」；「没有」只能 `nil`。
- **`indexAliasImpl` 的 `open` 初值为真。** 由构造器设。
## 源码落点

- [`IndexAlias` 的两种模式与三个方法](/D:/opensource-repos/search/bleve/index_alias.go#L17-L34)：那段两点的注释、嵌入 `Index`、`Add/Remove/Swap` 签名、以及「Calls to Add/Remove/Swap ... are atomic」那句。
- [`Error` 是 `int`、`Error()` 查表](/D:/opensource-repos/search/bleve/error.go#L31-L38)：`type Error int` 与 `return errorMessages[e]`。
- [十三个常量](/D:/opensource-repos/search/bleve/error.go#L20-L30)：`ErrorIndexPathExists Error = iota` 到最后那个 `ErrorTrainingNotSupported`。
- [消息表：十二条](/D:/opensource-repos/search/bleve/error.go#L40-L56)：`var errorMessages = map[Error]string{...}`、最后一条是 `ErrorSynonymSearchNotSupported`。
- [`IndexStats` 的登记表与锁](/D:/opensource-repos/search/bleve/index_stats.go#L40-L64)：`indexes map[string]*IndexStat`、`mutex sync.RWMutex`、`NewIndexStats`、`Register`/`UnRegister` 的加锁与 `delete`。
- [`IndexStat` 的原子读与 `MarshalJSON`](/D:/opensource-repos/search/bleve/index_stats.go#L22-L38)：`atomic.LoadUint64(&is.searches)`、`statsMap()`、`json.Marshal(m)`。
- [`String()` 出错回一句文字](/D:/opensource-repos/search/bleve/index_stats.go#L66-L76)：`return "error marshaling stats"`。
- [`vectors` 构建标签与两个委托函数](/D:/opensource-repos/search/bleve/mapping_vector.go#L15-L23)：`//go:build vectors` 与 `// +build vectors`、两个返回 `mapping.New*FieldMapping()`。
- [`indexAliasImpl` 的字段与构造](/D:/opensource-repos/search/bleve/index_alias_impl.go#L31-L51)：`name`/`indexes`/`mutex`/`open`/`mapping` 与 `NewIndexAlias` 的默认名 `"alias"`。
- [`Add`/`removeSingle`/`Remove`/`Swap` 的实现](/D:/opensource-repos/search/bleve/index_alias_impl.go#L563-L600)：`append(...)`、`in == index` 的接口相等、`append(i.indexes[:pos], i.indexes[pos+1:]...)`、`break`、先加后删。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`index_alias.go`、`error.go`、`index_stats.go`、`mapping_vector.go`、`index_alias_impl.go`，本页所有符号的出处。
- [Go 的 `error` 接口](https://pkg.go.dev/builtin#error)：本页只用它确认「任何带 `Error() string` 方法的类型都满足 `error`」这条语义。

## 与主核 / AI 的关系

这是「一个类型两种身份 + 一张常量表」的一组做法：`IndexAlias` 既是索引又是可变集合的句柄；`Error` 既是整数又是 `error`。需要记住的三条边界是——`ErrorTrainingNotSupported` 的 `Error()` 是空串（表里没有它）、多索引别名只允许搜索、以及 `Add` 不去重。把第一条当成「所有错误都有话」，会在日志里看到一个「空白的错误消息」而找不到它是什么。
