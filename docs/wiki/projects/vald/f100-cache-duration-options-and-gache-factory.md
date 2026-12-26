---
project: vald
feature: cache-duration-options-and-gache-factory
title: "Vald 缓存层的选项与工厂：三条「不合法就静默退回默认」的规则（其中检查周期多了非正数校验）、一个只认 gache 的类型枚举，以及构造时那一次唯一会报错的类型分支"
page_type: feature
schema_version: 2
refs:
  - path: internal/cache/option.go
    symbols: [Option, defaultOptions, WithExpiredHook, WithType, WithExpireDuration, WithExpireCheckDuration, cacher]
  - path: internal/cache/cache.go
    symbols: [cache, New, expiredHook, expireDur, expireCheckDur, cacher, New, GACHE, gache, ErrInvalidCacherType]
  - path: internal/cache/cacher/cacher.go
    symbols: [Cache, Start, Get, Set, Delete, GetAndDelete, Type, Unknown, GACHE, String, ToType]
  - path: internal/cache/gache/gache.go
    symbols: [cache, New, gache, expiredHook, expireDur, expireCheckDur, Start, SetDefaultExpire, SetExpiredHook, EnableExpiredHook]
---

# Vald 缓存层的选项与工厂：三条「不合法就静默退回默认」的规则（其中检查周期多了非正数校验）、一个只认 gache 的类型枚举，以及构造时那一次唯一会报错的类型分支

## 先讲个场景

一个缓存对象要能配置：**默认类型、默认过期时长、默认检查周期**，还要能挂一个「过期时回调」。

**怎么把这几项传进去？** 这个包用了「函数式选项」——**每个选项是一个函数**——**而选项拿到不合法的值时，选择「静默不改」。


第二层麻烦是**「这些配置怎么传进去、传错了怎么办」**：有几项各有自己的合法范围。

**一个缓存对象、四种配置、一个后端。**

**一句话：静默退回默认，只有类型会报错。**

**下面逐个看四个选项。**

**两种静默、一种报错。**

**各有各的合法范围。**

**下面按函数与字段看。**

**配置通道里最常见的一种写法。**

**下面逐条看下来。**

**最后那个类型枚举只有两个值。**

**再加上那个唯一会返回错误的类型分支。**

**一句结束：传错就沉默，四个选项里只有类型名会被拒绝、只认一种后端。**
## 一句话职责

`Option[V]` 是 `func(*cache[V])` 的类型别名；`defaultOptions` 给三个默认（类型 `gache`、过期 `30m`、检查 `5m`）；三个 `With*` 各自在参数不合法时直接返回、不报错。`New[V]` 依次套 `defaultOptions` 与传入的选项，再按类型枚举分派——**只有一个 `case`、其余情况返回 `ErrInvalidCacherType`。

## 机制是什么

### 函数式选项：每个选项就是一个「改对象的函数」

```
type Option[V any] func(*cache[V])

func defaultOptions[V any]() []Option[V] {
    return []Option[V]{ WithType[V](cacher.GACHE.String()), WithExpireDuration[V]("30m"), WithExpireCheckDuration[V]("5m") }
}
```

**默认是「把三个选项当作函数调一遍」**——**三个函数的实参就是三个默认值（`"gache"`、`"30m"`、`"5m"`）。**

**`New` 里那行 `append(defaultOptions[V](), opts...)` 把默认放前面、用户传的放后面**——**于是后调的那些会覆盖前面的。** **这是函数式选项里「默认在前」的常规做法。

**`Option` 带一个类型参数 `V`**——**于是「这个选项属于哪种缓存值」在类型里。** **`cache[V]` 只声明了四个字段、没有任何方法**（**本页能确认这四个字段：过期回调、过期时长、检查周期、后端**）。

### 三个 `With*` 的校验强度各不相同

| 选项 | 校验 | 不通过时 |
|---|---|---|
| `WithExpiredHook(f)` | `f != nil` | 不改 |
| `WithType(mo)` | `len(mo) != 0` | 不改；否则交给 `ToType` |
| `WithExpireDuration(dur)` | 非空 → `timeutil.Parse` | 解析失败不改 |
| `WithExpireCheckDuration(dur)` | 非空 → 解析成功 → **`d > 0`** | 任一不满足不改 |

**四处都「静默返回」**——**于是传一个拼错的时长字符串、缓存会悄悄用默认的 `30m`。** **这条在 `WithExpireDuration` 上尤其值得记：** 它的文档只说「当 `dur` 是正确参数时设置」——**并没有说「不合法会报错」。

**`WithExpireCheckDuration` 的文档多了一句「empty, invalid or non-positive values keep the default」**——**第三个条件（非正）是它独有的。**

**那句文档里的「non-positive」**——**即「零」与「负数」都退回默认。** **而它为什么多这条，写在 `gache.go` 的 `Start` 上：「`expireCheckDur` 非正时什么也不做——因为底层定时器对这样的间隔会 panic」**。

**于是这条校验的来历是：** **底层会 panic、于是上层把它拦在「选项」这一关**。

<figure class="wiki-viz" data-viz="vald-f100-cache-option-guards" data-kind="flow-chart" data-title="选项函数：不合法就不改"></figure>

<figure class="wiki-viz" data-viz="vald-f100-two-layer-config" data-kind="matrix-grid" data-title="两层各有一份同样的配置"></figure>

### `New[V]` 的类型分派只有一个 `case`

```
switch c.cacher {
case cacher.GACHE:
    return gache.New[V](
        gache.WithExpireDuration[V](c.expireDur),
        gache.WithExpireCheckDuration[V](c.expireCheckDur),
        gache.WithExpiredHook[V](c.expiredHook),
    ), nil
default:
    return nil, errors.ErrInvalidCacherType
}
```

**「只有一个 `case`」是这个文件最显眼的一处**——**类型枚举里只有 `Unknown` 与 `GACHE` 两个值。** **于是「选一个缓存后端」这件事目前没有可选项：唯一能成功的是 `gache`。

**`cacher` 字段也存的是那个「已解析的类型」**——**它由 `WithType` 通过 `cacher.ToType(mo)` 得到**。**若 `mo` 不是一个认得的名字，`ToType` 返回 `Unknown`**——**于是落进 `default`、构造返回 `ErrInvalidCacherType`。

### 那个 `ToType` 与 `String` 是一对

| 方向 | 实现 | 大小写 |
|---|---|---|
| `String()` | `GACHE` → `"gache"`、其余 → `"unknown"` | 小写输出 |
| `ToType(str)` | 小写化后比较 | 大小写都收 |

**输出小写、输入经 `strings.ToLower` 后比较**——**于是 `GACHE`、`Gache`、`gache` 都认。** **不认识的一律 `Unknown`。

**而 `Unknown` 的 `String()` 是 `"unknown"`**——**它与「一个叫 unknown 的类型」同形**——**不过没有那种类型。

### `Cache[V]` 接口的五个方法

```
type Cache[V any] interface {
    Start(context.Context)
    Get(string) (V, bool)
    Set(string, V)
    Delete(string)
    GetAndDelete(string) (V, bool)
}
```

**五个方法、没有 `error` 返回值**——**于是「取不到」用「零值 + false」表示（不是错误）。** **`GetAndDelete` 是「取了又删」的原子组合——接口里单独有一项。** **`Start` 收一个上下文、不收返回值（没有「启动失败」这一说）。**


把这两层放在一起看，这一页的主题是**「函数式选项的校验风格」**：合法就改、不合法就直接返回。

**`defaultOptions[V]()` 每次被调用都新建一个切片**——**于是它不会被某次 `append` 改坏。**
## 数据结构长什么样

### `cache[V]` 的四个字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `expiredHook` | `func(context.Context, string, V)` | 过期时的回调 |
| `expireDur` | `time.Duration` | 过期时长 |
| `expireCheckDur` | `time.Duration` | 检查周期 |
| `cacher` | `cacher.Type` | 后端类型 |

**四个字段都私有**——**于是外面只能经选项改。** **注意「上限」与「条数」这类容量字段没有**——**这个缓存层只管「多久过期、多久查一次」，不管容量。

**`expiredHook` 的签名带三个参数**：上下文、键、值——**于是回调能拿到「哪个键、原来是什么值」。

### 下层那个 `gache` 也有同样的四个字段

`gache[V]` 结构里的字段是：一个底层 `gache.Gache[V]`、`expiredHook`、`expireDur`、`expireCheckDur`——**与本层同样的三个配置项。** **于是「选项这一层只做校验与默认」、真正的行为在下层。

**两层各有一份同名同义的同形字段**——**这是「适配器」的典型样子。

### `cacher.Type` 是一个 `uint8` 枚举

**只有两个值**：`Unknown`（零值）与 `GACHE`。**于是「枚举的零值是未知」这条让「没被设置过」与「设成了未知」同形。

### 构造时那三次转手

`cache.New[V]` 收到选项后并不是自己造后端，而是调 `gache.New[V]` 并**把三个配置项原样传回去**（`expireDur`、`expireCheckDur`、`expiredHook`）。

**注意它传的是「值」不是「选项」**——**本层已经把值解出来了，再转成下层的选项。** **于是同一份配置在两层各过一遍选项——下层也有自己的 `defaultOptions`、自己的校验。

**这条「选项在两层各跑一次」值得记**——**本层的默认值（30m / 5m）是 `time.Duration`、下层要的是字符串或别的东西取决于下层选项签名；本页只确认「本层把三个值转给下层」这件事。


### `cacher.ToType` 的大小写处理

`switch strings.ToLower(str) { case "gache": return GACHE; default: return Unknown }`——**先小写化再比较。** **于是三种写法都落进同一个 `case`。**

**而 `default` 是 `Unknown`、不是 panic**——**于是「不认识的类型名」在一路静默、只有到 `New` 那个 `switch` 里才变成错误。**

### `timeutil.Parse` 是谁

`WithExpireDuration` 与 `WithExpireCheckDuration` 都调它——**它是 `internal/timeutil` 里的一个函数、把字符串解析成时长。** **本页不展开它的解析语法，只确认「解析失败返回 err」。**

**四个字段、一个枚举、一个五方法接口。**

**这个结构只有时长与类型、没有容量。**

### 那句注释里的「四个默认」

**`defaultOptions` 只给三件：类型、过期时长、检查周期**——**钩子没有默认值（`nil`）。**

**四个选项、三个默认。**

**三件默认、四个字段。**

**三个默认、四种配置、一个接口。**

**四个字段无一与容量有关。**

### 第三个字段的零值

**`expireCheckDur` 的零值（Go 里任何 `time.Duration` 变量的初始值）是 0**——**而零在下层的 `Start` 里被当作「跳过」**——**于是「没设过」与「设成零」同一条路。**
## 怎么实现的

### `expiredHook` 的那条 `f != nil` 校验

**这是四个校验里唯一一个「按 nil 判断」的**——**其余三个看长度或数值。** **于是传一个 nil 回调是「什么都不设」，传一个非 nil 的就设上。

### `gache.go` 的 `New` 三件事

读 `gache.go` 的 `New[V]`（本页只按它开头那几行）：**先 `new(cache[V])`、把 `defaultOptions` 与传入选项依次套上、`SetDefaultExpire(c.expireDur)`、若 `expiredHook != nil` 则 `SetExpiredHook(...).EnableExpiredHook()`。**

**那条链式调用 `c.gache = c.gache.SetExpiredHook(c.expiredHook).EnableExpiredHook()`**——**把「设回调」与「启用回调」连起来写。** **注意它先查 `c.expiredHook != nil` ——于是「不设」与「设了 nil」同一条路。

**而 `Start` 开头那句「`if c.expireCheckDur <= 0 { return }`」是第二次防线**——**即便上层选项没拦、下层也会跳过。** **于是一条非正的检查周期有两处防。

### `Start` 与「底层定时器会 panic」

**注释原文说「the underlying ticker panics for such an interval」**——**于是「零间隔传给 ticker」在这个语言里是 panic、不是返回一个错误。

**这条与「选项静默返回」是同一个设计取向**：**能靠「返回默认」解决的就不报、能靠「跳过」解决的就不 panic。** **而唯一的例外是「类型不认识」——那一步返回 `ErrInvalidCacherType`。


`cache.go` 里的 `New[V]` 返回 `(cacher.Cache[V], error)`——**于是「成功」与「失败」两条路都有出口。** **而失败只可能来自那个 `default`。**

`gache.New[V]` 的返回是 `cacher.Cache[V]`（接口）——**于是上层拿到的不是具体类型、而是那个五方法接口。**
## 一次操作里数据怎么变

`New[V]()`（不传选项）：`defaultOptions` 三件套依次套上 → 字段变成 `gache` / `30m` / `5m`；`switch` 命中 `GACHE` → 交给 `gache.New` → 返回一个可用缓存与 `nil` 错误。

`New[V](WithExpireDuration[V]("forever"))`：默认先设 `30m`，再套这个 → `timeutil.Parse("forever")` 失败 → 直接返回、不改 → **结果还是 `30m`**。**没有任何报错。

`New[V](WithExpireCheckDuration[V]("0s"))`：默认先设 `5m`，再套 → 解析成功、但 `d <= 0` → 不改 → **还是 `5m`**。

`New[V](WithExpireCheckDuration[V]("-1s"))`：同上，负的被拦。

`New[V](WithType[V]("redis"))`：默认 `gache` 先设，再用 `"redis"` 覆盖 → `ToType("redis")` 得 `Unknown` → `switch` 落 `default` → 返回 `nil, ErrInvalidCacherType`。

`New[V](WithExpireDuration[V]("1h"))`：解析得 `1h` → 字段被改 → 交给 `gache.New`。


第七条是「同时传两个选项、后一个也不合法」：**后面那个被静默忽略、于是前一个生效**——**覆盖顺序在这里仍然有用。**

第八条是「`WithExpiredHook` 收到一个空函数」：**它非 nil，于是被设上**——**于是一个什么都不做的回调也会被挂。**

第九条是「`WithType` 收到一个空串」：**它直接返回、不覆盖**——**于是默认的 `gache` 留着。**

第十条是「`WithType` 收到 `"GACHE"`」：`ToLower` 后命中、得 `GACHE`——**于是大小写不影响。**

第十一条是「`cacher` 字段被设成 `Unknown` 后构造」：**落进 `default`、返回错误**——**于是「设了一个认不出的类型」在构造时才报。**

第十二条是「一个负的过期时长被传进来」：**`WithExpireDuration` 只看解析成不成功、于是 `"-1s"` 也能解析成功**——**那条 `d > 0` 的校验只加在检查周期上，这里没有。**

第十三条是「两个钩子各传一次」：**后一次覆盖前一次**——**于是只有最后一个生效。**

第十四条是「`WithExpireDuration("0s")`」：**能解析、于是被设成零**——**而零过期时长到下层的含义本页不展开。**

第十五条是「`New` 返回的错误非空」：**此时缓存对象是 nil**——于是调用方要先判错误再用那个对象。

第十六条是「`WithExpireCheckDuration` 收一个正数」：**解析成功、且大于零、于是改**——**那条校验的第三关过了才生效。**

第十七条是「`WithType` 收一个 `"gache "` 带空格」：**`ToLower` 不剪空白、于是得 `Unknown`、构造时报错**——**这条是本页对「认不出的名字」的边界示例。**

第十八条是「`WithExpireCheckDuration` 收空串」：直接返回——**保持默认 `5m`。**

第十九条是「同一个 `Option` 被重复传两次」：**两次都改、以后者为准。**

第二十条是「一个空回调传入、于是 `expiredHook` 非 nil」：**它被设上、于是下层会启用那个钩子。**
## 关键取舍

- **函数式选项。** 可组合；代价是「不合法就静默」这条让错误被吞。
- **默认在前、用户在后。** 覆盖顺序自然；代价是「显式传默认」与「不传」同形。
- **选项带类型参数 `V`。** 类型安全；代价是每个选项都写 `[V]`。
- **三条校验都静默返回。** 调用方代码不被打断；代价是拼错一个字符串只能靠观察值。
- **检查周期多一条非正数校验。** 挡住 ticker 的 panic；代价是与过期时长那条不对称。
- **类型不认识才报错。** 有一条明确的失败通道；代价是整个包里只有这一条。
- **枚举只有两个值。** 简单；代价是 `switch` 只有一个 `case`。
- **下层再守一次非正。** 两处防线；代价是两处要同步改。
- **接口不返回 `error`。** 调用点简单；代价是「为什么取不到」不可见。
- **没有容量配置。** 只管时长；代价是「缓存能长多大」由下层决定。


各条取舍的共同背景是**这是 Go 里一种很常见的配置通道**：`Option` 函数 + 默认值链。
## 边界与常见误解

- **三个选项不合法时静默退回默认。** 不报错。
- **只有「类型不认识」会返回 `ErrInvalidCacherType`。** 其余都不报。
- **检查周期多一道「非正数」校验。** 过期时长那条没有。
- **`Get` 用「零值 + false」表示取不到。** 接口没有 `error`。
- **`Start` 不收返回值。** 启动没有「失败」这一说。
- **枚举的零值是 `Unknown`。** 「没设过」与「设成未知」同形。
- **下层也有同样的三个字段与一道非正校验。** 两处防线。

- **不认识的类型名在 `ToType` 里是 `Unknown`、不 panic。** 到构造函数才报错。
- **空函数不是 nil。** 会被设上。
- **空串类型不覆盖默认。** 直接返回。
- **类型名大小写不影响。** 先小写后比。
- **`Unknown` 在构造时报错。** 不是在选项里。
- **负的过期时长能通过校验。** 检查周期那条才拦非正。
- **两次传钩子以后者为准。** 覆盖。
- **零过期时长能通过校验。** 只有检查周期拦非正。
- **出错时返回的缓存是 nil。** 先判错误。
- **正数检查周期才生效。** 第三关。
- **钩子没有默认值。** `defaultOptions` 只给三件。
- **带空格的名字算认不出。** 未做修剪。
- **四个选项、三个默认。** 钩子无默认。
- **`ToType` 的 `default` 是 `Unknown`。** 不 panic。
- **`New` 返回的错误来自 `default` 分支。** 唯一一处。
## 源码落点

- [`Option[V]` 与三个默认值](/D:/opensource-repos/vector/vald/internal/cache/option.go#L17-L27)：`type Option[V any] func(*cache[V])`、`WithType[V](cacher.GACHE.String())`、`"30m"`、`"5m"`。
- [`WithExpiredHook` 的 nil 判断](/D:/opensource-repos/vector/vald/internal/cache/option.go#L29-L35)：`if f != nil { c.expiredHook = f }`。
- [`WithType` 的空串早退](/D:/opensource-repos/vector/vald/internal/cache/option.go#L37-L46)：`if len(mo) == 0 { return }`、`c.cacher = cacher.ToType(mo)`。
- [`WithExpireDuration` 解析失败不改](/D:/opensource-repos/vector/vald/internal/cache/option.go#L48-L58)：`d, err := timeutil.Parse(dur); if err != nil { return }`。
- [`WithExpireCheckDuration` 的那条 `d <= 0`](/D:/opensource-repos/vector/vald/internal/cache/option.go#L60-L72)：`if err != nil || d <= 0 { return }` 与那段「empty, invalid or non-positive values keep the default」。
- [`New[V]` 的选项链与那个只有一个 `case` 的 `switch`](/D:/opensource-repos/vector/vald/internal/cache/cache.go#L27-L43)：`append(defaultOptions[V](), opts...)`、`case cacher.GACHE`、`default: return nil, errors.ErrInvalidCacherType`。
- [`Cache[V]` 的五个方法](/D:/opensource-repos/vector/vald/internal/cache/cacher/cacher.go#L21-L29)：`Start(context.Context)`、`Get(string) (V, bool)`、`GetAndDelete(string) (V, bool)` 等。
- [`Type` 的两个常量与 `ToType`](/D:/opensource-repos/vector/vald/internal/cache/cacher/cacher.go#L31-L56)：`Unknown Type = iota`、`GACHE`、`strings.ToLower(str)`、`ToType` 的 `default: return Unknown`。
- [`gache.New` 里的 `SetExpiredHook(...).EnableExpiredHook()`](/D:/opensource-repos/vector/vald/internal/cache/gache/gache.go#L29-L45)：`SetDefaultExpire`、两条链式调用、`if c.expiredHook != nil`。
- [`gache.Start` 开头那条非正早退](/D:/opensource-repos/vector/vald/internal/cache/gache/gache.go#L47-L56)：`if c.expireCheckDur <= 0 { return }` 与「the underlying ticker panics」那句注释。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`internal/cache/option.go`、`cache.go`、`cacher/cacher.go`、`gache/gache.go`，本页所有符号的出处。
- [`time.Duration` 说明](https://pkg.go.dev/time#Duration)：本页只用它确认「`Duration` 是有符号的纳秒计数、可以 `<= 0` 比较」这条语义。

## 与主核 / AI 的关系

这是 Go 里一种「配置层静默退回默认」的写法：四个选项、三条校验都直接返回、只有「类型不认识」这一条会报错、以及检查周期比过期时长多了一道非正数校验（因为底层定时器会 panic）。需要记住的三条边界是——传一个拼错的时长字符串不会报错、`Get` 用「零值 + false」而不是错误表示取不到、以及那个非正校验在上下两层各写了一遍。把第一条当成「会报错」，会让一个写错的配置被静默忽略、直到缓存行为和预期不符。
