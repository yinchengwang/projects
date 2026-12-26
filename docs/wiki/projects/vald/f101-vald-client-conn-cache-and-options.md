---
project: vald
feature: vald-client-conn-cache-and-options
title: "每个 gRPC 连接一个 vald.Client 的缓存：空连接给一个共用哑客户端、命中直接返、未命中「算或插」、插入时清理已关的连接；以及两个选项：地址列表的追加与客户端覆盖（都接受空值、都返回 nil）"
page_type: feature
schema_version: 2
refs:
  - path: internal/client/v1/client/vald/cache.go
    symbols: [connCachePruneMinSize, ConnCache, Get, Load, getOrInsert, nilSingleClient, sync.Map, LoadOrCompute, DeleteFunc, connectivity, Shutdown, NewValdClient, Target]
  - path: internal/client/v1/client/vald/option.go
    symbols: [Option, defaultOptions, WithAddrs, WithClient, client, grpc.Client]
---

# 每个 gRPC 连接一个 vald.Client 的缓存：空连接给一个共用哑客户端、命中直接返、未命中「算或插」、插入时清理已关的连接；以及两个选项：地址列表的追加与客户端覆盖（都接受空值、都返回 nil）

## 先讲个场景

一个到 Vald 的 gRPC 客户端，往往有**很多条连接**。**而「每条连接对应一个 `vald.Client` 包装」这件事要缓存起来**——**别每次都新建。**
一个到 Vald 的 gRPC 客户端，往往要维护许多条连接，每条都要一个包装。这一节就看这两样。

节点之间有很多条 gRPC 连接，每条连接都需要一个 vald 客户端包装。


**而建这个客户端时怎么传参数**，用的是 Go 的那种「选项函数」。


第二层麻烦是**「建客户端时怎么传参数」**：地址要能加、外部客户端要能换。

**两件事各看一小段。**

**下面看细节。**

**一句结束：一个连接缓存加上两个选项函数，各自都不到六十行，一起读也很短、分量都不大。**


两样都发生在「客户端怎么拿到一条连接、怎么带参数建客户端」这条线上。

**下面把连接缓存与两个选项分开两段，各看一小会儿。**
## 一句话职责

`ConnCache` 是一个 `sync.Map[*grpc.ClientConn, vald.Client]` 加一个 `Get`、一个 `Load`、一个私有的 `getOrInsert`；`connCachePruneMinSize = 8` 是清理的门槛；连接为 `nil` 时 `Get` 返回共用的 `nilSingleClient`。`option.go` 是 `type Option func(*client) error`、一个空的 `defaultOptions`、以及 `WithAddrs`（追加地址）与 `WithClient`（覆盖客户端）两个选项。

## 机制是什么

### `Get` 的三支

```
func (c *ConnCache) Get(conn *grpc.ClientConn) vald.Client {
    if conn == nil { return nilSingleClient }
    if cli, ok := c.m.Load(conn); ok { return cli }
    return c.getOrInsert(conn)
}
```

**空连接 → 那个共用哑客户端**；**表里有 → 还它**；**都没有 → `getOrInsert`。**

**那句「空连接」值得记**：**`conn == nil` 时返回一个共用的 `nilSingleClient`、而不是 `nil`**——**于是调用方拿到一个「能调方法、但什么都不做」的对象。** **这条让「没连接」这件事不会在调用处炸成空指针。**

### `Load` 与 `Get` 的区别

```
func (c *ConnCache) Load(conn *grpc.ClientConn) (vald.Client, bool) {
    if conn == nil { return nil, false }
    return c.m.Load(conn)
}
```

**`Load` 只查、不建**——**返回「客户端 + 是否找到」；而空连接给的是 `(nil, false)`。**

**与 `Get` 的差别有两处**：**一是「空连接」`Get` 给哑客户端、`Load` 给 `nil, false`；二是 `Get` 未命中会建、`Load` 不会。** **于是「想看有没有」用 `Load`，「要用一个」用 `Get`。**

### `getOrInsert`：算或插

```
cli, loaded := c.m.LoadOrCompute(conn, func() vald.Client { return vald.NewValdClient(conn) })
if !loaded && c.m.Len() >= connCachePruneMinSize {
    c.m.DeleteFunc(func(k *grpc.ClientConn, _ vald.Client) bool {
        return k != conn && k.Target() != "" && k.GetState() == connectivity.Shutdown
    })
}
return cli
```

**`LoadOrCompute` 一步完成「有就取、没有就算一个插进去」**——**并且第二个返回值 `loaded` 告诉我们「这个值是不是本来就在」。** **于是**并发下多个调用者里只有一个会真的去 `NewValdClient`。

**`if !loaded && c.m.Len() >= connCachePruneMinSize`**——**只有「我插进去的是新的」且「表够大了」才清理。** **那个 `>=` 与 `connCachePruneMinSize = 8` 说明「表里有 8 条或以上才开始清」。**

### 清理的条件（三个「且」）

```
k != conn && k.Target() != "" && k.GetState() == connectivity.Shutdown
```

**三条**：**不是刚插进来的那个连接**；**它有非空的目标（`Target() != ""`）**；**它的状态是 `Shutdown`。**

**第一条 `k != conn`**——**于是刚才插的那个不会被自己删掉。** **第三条**用 `connectivity.Shutdown`（那个包的连通性状态）判**「已经关了」。**

**而那个 `Target() != ""`**——**本页只按代码说「目标为空的连接不删」。** **为什么这样——代码里没有注释解释。**

### 注释里的那两个词

**`ConnCache` 的注释说：按 `grpc.ClientConn` 的包装是「lock-freely and opportunistically」缓存、**在插入新条目时**机会性地清理已关连接。**

**「lock-free」**——**它用 `sync.Map`（Go 里为并发读多写少设计的那种）、没有自己拿锁。** **「opportunistic」**——**清理没有定时器：只在新插入时顺手做。** **于是「没人再插新连接、那些已关的就留着」。**

<figure class="wiki-viz" data-viz="vald-f101-conn-cache-lookups" data-kind="flow-chart" data-title="每个连接一个客户端：缓存、未命中就建、顺手清掉已关的"></figure>

<figure class="wiki-viz" data-viz="vald-f101-option-addrs-and-client" data-kind="matrix-grid" data-title="两个选项：地址追加，客户端覆盖"></figure>

### `WithAddrs`：追加还是替换

```
func WithAddrs(addrs ...string) Option {
    return func(c *client) error {
        if addrs == nil { return nil }
        if c.addrs != nil { c.addrs = append(c.addrs, addrs...) } else { c.addrs = addrs }
        return nil
    }
}
```

**一个可变参数**——**于是 `WithAddrs("a", "b")` 这样写。** **传 `nil` 就直接返回、不动**——**于是「没给地址」是安全的。**

**「原来有就 `append`、没有就直接赋值」**——**于是「再加一个地址」与「第一次设地址」两种情形分开。** **注意那两处：`c.addrs = append(c.addrs, addrs...)` 是**追加**；若调用方期望「替换」这一点会出乎意料。** **本页只按这行代码说它是追加。**

### `WithClient`：非空才覆盖

```
func WithClient(cl grpc.Client) Option {
    return func(c *client) error {
        if cl != nil { c.c = cl }
        return nil
    }
}
```

**「非空才覆盖」**——**于是传一个 `nil` 也不会把原来的客户端清掉。**

**两个选项都返回 `error`、但都只 `return nil`**——**于是它们实际上不产生错误。** **而那个 `Option` 签名留着 `error` 这一位——**本页只按签名确认。


把这两层放在一起看，这一页的主题是**「客户端层的两件小事」**：一个连接缓存、两个选项函数。

**那个 `ConnCache` 没有构造函数、没有 `NewConnCache`**——**于是零值就能用。**

**那个 `Load` 不会建**——**于是它可以被当作「只读」来用。**

**那个 `Get` 的签名只收一个连接、只返回客户端**——**于是「有没有」由它自己判断。**

**两个选项的返回值类型相同、都是 `Option`**——**于是可以放进同一个切片。**

**`ConnCache` 的 `Load` 与 `Get` 的名字与 `sync.Map` 的一样**——**但语义不同。**
## 数据结构长什么样

先说形状：缓存内部是一张以连接指针为键、客户端为值的表，选项是一个把某个字段改一下的函数。

先说形状：缓存里是连接到客户端的一张表，选项是改两个字段的函数，默认一个选项也没有。

缓存里只放指针，连接对象本身和客户端对象本身都不归它所有。删除一条缓存只是把那个键值对拿掉，不会去关连接。

先说形状：一个 `sync.Map`、两个被选项改的字段、一个空的选项切片作为默认值放在那里。

### `ConnCache` 只有一个字段

```
type ConnCache struct { m sync.Map[*grpc.ClientConn, vald.Client] }
```

**一个带类型的 `sync.Map`**、**键是连接指针、值是 `vald.Client` 接口。** **于是「一个连接一条缓存」。**

**用连接指针当键**——**于是同一个连接对象处处命中同一条。** **而「两个不同的连接对象指向同一目标」就是两条缓存——**这条是「按对象、不是按目标」的直接后果。

### 三个计数常量

**`connCachePruneMinSize = 8`**——**那个「表够大」的门槛。** **它是一个包内常量。** **于是「8」是一个写死的数、不可配。**

### 那两个选项的共同形状

**都是「返回一个 `func(*client) error`」**——**于是它们都是把「怎么改那个 `client`」包一层。** **`defaultOptions` 是个空的切片**——**于是默认没有任何选项。**

### 那个 `nilSingleClient`

**它是包内的一个值、没在这个文件里定义**——**本页只按这里「空连接就返回它」确认存在。** **它的名字说「一个空安全的单客户端」。**


### 那个 `sync.Map` 为什么能当「无锁缓存」

**它内部会分读/写两份视图**——**于是「读」多半不用拿那把互斥。** **本页只按 `sync.Map` 的语义说、不展开实现。** **而它的 `LoadOrCompute` 那个方法把「取或算」做成一步——**于是不会「先查没有、再插入时别人也插了」。**

### 那个 `vald.Client` 是接口

**按这里的用法，`vald.Client` 是一个接口（`vald.NewValdClient(conn)` 返回它）**——**于是缓存的是接口值。** **`nilSingleClient` 也是一个 `vald.Client`。**

### 那两个选项各改一个字段

**`WithAddrs` 改 `c.addrs`、`WithClient` 改 `c.c`。** **于是「选项」就是「把某个字段改一下」。**

**一个常量、一个带字段的结构、一个空切片。**

**那份 `sync.Map` 的键是 `*grpc.ClientConn`、值是 `vald.Client`。**

**三个名字：常量、结构、选项类型。**

**常量、结构、方法，各归各。**

**`Option` 是一个函数类型、不是结构。**

**那个 `sync.Map` 的零值就能用。**

**两个选项可以放进同一个切片。**
## 怎么实现的

### 为什么清理在「插入成功」那条分支里

**因为那时表刚变大、最有可能「够大了」**——**于是借这次插入做一次遍历删。** **而在每次 `Get` 都清会加重读路径、在每次 `Load` 都清会改「只读」的语义。**

**那个 `!loaded` 的检查**——**若这次是「命中」、就不清。** **于是「清理」的频率等于「插入新连接的频率」。**

### 为什么用 `LoadOrCompute`

**它在并发下保证「算一次」**——**于是两个 goroutine 同时 `Get(同一个 conn)`、不会建出两个客户端。** **所以这个文件叫「lock-free」：** 锁不在调用方手里，在 `sync.Map` 里。

### 两个选项的「静默」

**它们遇到 `nil` 就直接返回、不报错**——**于是「选项不生效」也看不出。** **本页只说这个事实、不评价。**

### 本页不展开的

**`c.addrs` / `c.c` 这两个字段的定义**在 `client.go` 里、本页没读。**于是「选项改了哪两个字段」只按这两处赋值确认。**


**`ConnCache` 的方法接收者是 `*ConnCache`**——**于是「指着一个实例」。** **而它自身是零值可用的（那个 `sync.Map` 零值就可用）——**本页只按 `sync.Map` 的零值语义说。**

**那个 `option.go` 里的 `defaultOptions` 是 `[]Option{}`、不是 `nil`**——**于是「空的切片」。**

**两个选项函数的闭包各捕获一个参数**——**于是返回的 `Option` 记住它。**

**`getOrInsert` 是私有的**——**于是外面只能走 `Get` 或 `Load`。**

**`NewValdClient` 来自 `apis/grpc/v1/vald` 那个包**——**于是「怎么建」是它的事。**
## 一次操作里数据怎么变

**拿一个 `nil` 连接调 `Get`**：返回 `nilSingleClient`、**不进表、不清理。**

**拿一个已在表里的连接调 `Get`**：`Load` 命中 → 还那个客户端。**若表已有 8 条或以上、也不会清理（因为 `loaded` 为真）。**

**拿一个新连接调 `Get`**：`LoadOrCompute` 算一个 `NewValdClient(conn)` 插进去 → `loaded` 为假 → 若表长 ≥ 8 → 遍历删掉「已 `Shutdown`、有目标、且不是这个新连接」的条目 → 返回新客户端。

**`Load` 一个空连接**：返 `(nil, false)`。**`Load` 一个不在表里的连接**：也 `(nil, false)`。**两者分不出「空连接」与「没缓存」。**

**选项**：`WithAddrs("a")` 返回一个函数 → 调它 → `c.addrs` 从未设变 `["a"]`；再调 `WithAddrs("b")` → `append` 成 `["a","b"]`。`WithClient(nil)` 不覆盖。


第六条是「一次 `Get` 命中、而表里恰好有已关的条目」：**不清**——**因为只有 `!loaded` 才进入清理。** **于是「已关的」要等到下一次新插入才被清。**

第七条是「一个连接关了（`Shutdown`）但之后又被 `Get`」：**它还在表里、`Load` 命中**——**于是还给那个旧客户端。** **这条说明「已关的连接不会因为被查就删掉」。**

第八条是「两个不同的连接对象、目标相同」：**两条缓存**——**于是各有一个 `vald.Client`。**

第九条是「`Load` 拿到 `(nil, false)` 之后调方又去 `Get`」：**`Get` 会给一个——**空连接给哑的、未缓存给新算的。**

第十条是「一次并发 10 个 goroutine 对同一个新连接都 `Get`」：**`LoadOrCompute` 只算一次**——**于是只建一个 `vald.Client`。** **而「谁算的」不确定、都拿同一个。**

第十一条是「`WithAddrs` 不传参数」：**`addrs` 是空的可变参数（不是 `nil`）**——**于是 `addrs != nil` 为真、进入 `append`**——**于是什么也没加。**

第十二条是「一个连接被 `DeleteFunc` 删掉之后、再 `Get`」：**表里没有、于是新建一个**——**于是「删了还会再建」。**

第十三条是「`WithClient` 传入同一个客户端两次」：**两次都赋值同一个**——**于是无变化。**

第十四条是「表里 7 条（不到 8）时新插一条」：**变成 8 条、`Len()` 为 8 → 进入清理**——**于是门槛是「插入后够 8」。**

第十五条是「清理删掉了若干条」：**表变小**——**于是下一次插入又可能不到 8、再不清。**

第十六条是「一个已关的连接被删掉之后、另一个未关的仍在」：**只删已关的**——**于是未关的留在表里。**

第十七条是「`Get` 同一连接拿两次」：**同一个 `vald.Client`**——**于是命中。**
## 关键取舍

- **按连接对象缓存。** 一个连接一条；代价是「同目标的两个连接」两条。
- **空连接给哑客户端。** 调用方不会空指针；代价是「拿到的不是 `nil`、得知道它是哑的」。
- **`Load` 与 `Get` 分开。** 「只查」与「要一个」各一个；代价是两者对空连接的返回不同。
- **用 `LoadOrCompute`。** 并发只算一次；代价是回调里要造一个客户端。
- **清理只在插入时做。** 读路径不加负担；代价是「一直不插新条目就不清」。
- **清理要表够大。** 小表不清；代价是 8 条这个门槛是写死的。
- **三条清理条件。** 不删新插的、不删没目标的、只删已关的；代价是「没目标的那种想关也删不掉」。
- **两个选项都接受 `nil`。** 不报错；代价是「不生效」不可见。
- **`WithAddrs` 是追加。** 能多次加；代价是「想替换」得另想办法。


九条取舍的共同背景是**这是一个「每条连接一个包装」的缓存、加两个选项**。

**那个 `nilSingleClient` 共用一个、不是每次新建**——**于是「空连接」这件事只占一个对象。**
## 边界与常见误解

- **删一条缓存只拿掉那个键值对。** 不负责关连接。

- **缓存只存指针。** 连接与客户端对象都不归它所有。

- **四个方法各做一件事。** Get 拿、Load 查、getOrInsert 建、清理在插入时。

- **空连接不进表。** `Get` 给哑客户端、`Load` 给 `(nil, false)`。
- **清理只在新插入时触发。** 命中不触发。
- **表到 8 条才清。** 门槛是常量。
- **不删刚插的那个、不删没目标的。** 三条条件的其中两条。
- **`WithAddrs` 是追加。** 不是替换。
- **`WithClient(nil)` 不覆盖。** 非空才改。
- **两个选项都返回 `nil` 错误。** 不产生错误。

- **命中不清。** 已关的条目要等下一次新插入。
- **已关的连接仍能被 `Get` 命中。** 不会因为被查就删。
- **`WithAddrs()` 不传参数会进 append。** 什么也没加、不报错。
- **并发 `Get` 只建一个客户端。** 靠 `LoadOrCompute`。
- **删掉的连接再 `Get` 会新建。** 不是永久作废。
- **`WithClient` 传同一值两次无变化。** 直接赋值。
- **门槛按「插入后的长度」算。** 到 8 才清。
- **清理会让表变小。** 下一次可能又不到门槛。
- **只删已关的。** 未关的留着。
- **`Len` 在插入之后读。** 到 8 才清。
- **同一连接拿两次同一个客户端。** 命中。
- **`NewValdClient` 在 `apis/grpc/v1/vald`。** 建法在那边。
## 源码落点

- [`connCachePruneMinSize` 与 `ConnCache` 那个 `sync.Map`](/D:/opensource-repos/vector/vald/internal/client/v1/client/vald/cache.go#L22-L28)：`const connCachePruneMinSize = 8`、`type ConnCache struct { m sync.Map[*grpc.ClientConn, vald.Client] }`、注释里那句「lock-freely and opportunistically prunes Shutdown connections」。
- [`Get` 的三支：空连接、命中、去算](/D:/opensource-repos/vector/vald/internal/client/v1/client/vald/cache.go#L30-L39)：`if conn == nil { return nilSingleClient }`、`if cli, ok := c.m.Load(conn); ok { return cli }`。
- [`Load` 只查、空连接给 `nil, false`](/D:/opensource-repos/vector/vald/internal/client/v1/client/vald/cache.go#L41-L47)：`if conn == nil { return nil, false }`、`return c.m.Load(conn)`。
- [`getOrInsert` 的 `LoadOrCompute` 与 `!loaded` 那一刻的清理](/D:/opensource-repos/vector/vald/internal/client/v1/client/vald/cache.go#L49-L55)：`vald.NewValdClient(conn)`、`c.m.Len() >= connCachePruneMinSize`。
- [三条清理条件](/D:/opensource-repos/vector/vald/internal/client/v1/client/vald/cache.go#L55-L57)：`k != conn && k.Target() != "" && k.GetState() == connectivity.Shutdown`。
- [`Option` 的类型与空的 `defaultOptions`](/D:/opensource-repos/vector/vald/internal/client/v1/client/vald/option.go#L18-L22)：`type Option func(*client) error`、`var defaultOptions = []Option{}`。
- [`WithAddrs` 的追加与空值分支](/D:/opensource-repos/vector/vald/internal/client/v1/client/vald/option.go#L24-L36)：`if addrs == nil { return nil }`、`append(c.addrs, addrs...)`。
- [`WithClient` 的「非空才覆盖」](/D:/opensource-repos/vector/vald/internal/client/v1/client/vald/option.go#L38-L45)：`if cl != nil { c.c = cl }`、`return nil`。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`internal/client/v1/client/vald/cache.go` 与 `option.go`，本页所有符号的出处。
- [`sync.Map` 文档](https://pkg.go.dev/sync#Map)：本页用它确认「并发安全、适合读多写少」这个背景。

## 与主核 / AI 的关系

这一页是「每个连接一个客户端」的缓存：空连接给哑客户端、命中直接返、未命中「算或插」、插入时顺手清掉已关的连接；外加两个选项函数。需要记住的三条边界是——清理只在插入新条目时触发（命中与 `Load` 都不触发）、`WithAddrs` 是追加不是替换、以及清掉的只限「已 `Shutdown` 且有目标」的连接。把第三条忘了，会在「目标为空」的那种连接上发现它永远留在表里。
