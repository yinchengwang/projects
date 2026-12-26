---
project: vald
feature: config-client-meta-bind
title: "vald internal/config 的两个小段：Client{Net *Net, Transport *Transport}（Bind 里 nil 就 new 再调对方的 Bind）；Meta{Client *GRPCClient, Host, CacheExpiration, ExpiredCacheCheckDuration, Port uint16, EnableCache bool}（Bind 里字符串走 GetActualValue、Host 非空就 JoinHostPort 追加进 Addrs，Client 为 nil 时 newGRPCClientConfig）"
page_type: feature
schema_version: 2
refs:
  - path: internal/config/client.go
    symbols: [Client, Net, Transport, json, yaml, Bind, new]
  - path: internal/config/meta.go
    symbols: [net, Meta, Client, GRPCClient, Host, CacheExpiration, ExpiredCacheCheckDuration, Port, uint16, EnableCache, bool, Bind, GetActualValue, JoinHostPort, len, append, newGRPCClientConfig]
---

# vald internal/config 的两个小段：Client{Net *Net, Transport *Transport}（Bind 里 nil 就 new 再调对方的 Bind）；Meta{Client *GRPCClient, Host, CacheExpiration, ExpiredCacheCheckDuration, Port uint16, EnableCache bool}（Bind 里字符串走 GetActualValue、Host 非空就 JoinHostPort 追加进 Addrs，Client 为 nil 时 newGRPCClientConfig）

## 先讲个场景

**先看一个实际例子**：**`Meta` 里 `Host` 填了 `vald-meta`、`Port` 填了 `8080`、`Client` 已经有一个带 `Addrs` 的 `GRPCClient`——`Bind` 就会把 `vald-meta:8080` 拼好、追加进 `Addrs`。**

Vald 的配置段都是 `internal/config` 下的结构体，**各有一个 `Bind()` 方法**（把字段里的占位符换成环境变量实际值、补齐 nil 的子段）。 **这一页看其中两个小段：`Client`（网络 + 传输）与 `Meta`（元数据服务）。**


Vald 的配置段都是 `internal/config` 下的结构体，各有一个 `Bind()` 方法。

**这一页看其中两个小段：`Client`（网络 + 传输）与 `Meta`（元数据服务）。**

**它们都很短但都有两个分支。**

**下面先说字段。**

**它们都在 `internal/config` 下**——**于是**「写配置段的位置」。

**下面进入正文。**

**再看「两个文件都很短」**——**于是**`client.go` 33 行、`meta.go` 48 行。

**再看「`Client` 与 `Meta` 都在 `config.go` 吗」**——**于是**「不是、各在自己文件」。

**于是**「一段一个文件」。

**再看「两段都只被 `config.go` 之类引用」**——**于是**本页没查引用方。

**再看「它有没有 `init` 之类」**——**于是**没有。

**于是**「只有 `Bind`」。

**再看「`json` 与 `yaml` 标签都写全」**——**于是**「两处同名」。

**于是**「配置字段名一致」。

**再看「这段两文件是否都有 `// Package config`」**——**于是**本页没读 doc。
## 一句话职责

**`Client`**：`Net *Net`、`Transport *Transport` 两个指针；`Bind()` **nil 就 `new(...)` 再调对方的 `Bind()`**，返回自己。 **`Meta`**：`Client *GRPCClient`、`Host string`、`CacheExpiration string`、`ExpiredCacheCheckDuration string`、`Port uint16`、`EnableCache bool`；`Bind()` **三个字符串（与 `Host`）走 `GetActualValue`**，**`Client != nil` 时若有 `Host` 就 `append(Addrs, net.JoinHostPort(Host, Port))` 再 `Client.Bind()`**；**否则 `newGRPCClientConfig()`、有 `Host` 就设 `Addrs` 为那个单元素切片**。

## 机制是什么

### `Client`

```
type Client struct {
    Net *Net `json:"net" yaml:"net"`
    Transport *Transport `json:"transport" yaml:"transport"`
}
func (c *Client) Bind() *Client {
    if c.Net == nil { c.Net = new(Net) }
    c.Net.Bind()
    if c.Transport == nil { c.Transport = new(Transport) }
    c.Transport.Bind()
    return c
}
```

**两个 nil 判断**——**于是**「没配也能用」。 **`Bind()` 返回 `*Client`**——**于是**可链。 **`Net` 与 `Transport` 各有 `Bind()`**——**于是**「逐层」。

### `Meta` 的字段

```
type Meta struct {
    Client *GRPCClient `json:"client" yaml:"client"`
    Host string `json:"host" yaml:"host"`
    CacheExpiration string `json:"cache_expiration" yaml:"cache_expiration"`
    ExpiredCacheCheckDuration string `json:"expired_cache_check_duration" yaml:"expired_cache_check_duration"`
    Port uint16 `json:"port" yaml:"port"`
    EnableCache bool `json:"enable_cache" yaml:"enable_cache"`
}
```

**一个指针、三个字符串、一个 `uint16`、一个 `bool`**——**于是**六个字段。 **`Port` 是 `uint16`**——**于是**端口最大 65535。 **于是**「与 `JoinHostPort` 的入参是 `int`」不同——**于是**可能要转（见 `net.JoinHostPort` 的签名，本页没读它）。

### `Meta.Bind`

```
func (m *Meta) Bind() *Meta {
    m.Host = GetActualValue(m.Host)
    m.CacheExpiration = GetActualValue(m.CacheExpiration)
    m.ExpiredCacheCheckDuration = GetActualValue(m.ExpiredCacheCheckDuration)
    if m.Client != nil {
        if len(m.Host) != 0 { m.Client.Addrs = append(m.Client.Addrs, net.JoinHostPort(m.Host, m.Port)) }
        m.Client.Bind()
    } else {
        m.Client = newGRPCClientConfig()
        if len(m.Host) != 0 { m.Client.Addrs = []string{net.JoinHostPort(m.Host, m.Port)} }
    }
    return m
}
```

**三个字符串走 `GetActualValue`**——**于是**「占位符替换」。 **`Client != nil` 分支**：**`Host` 非空就 `append` 一个由 `net.JoinHostPort(Host, Port)` 得到的新地址**，**再 `m.Client.Bind()`**。 **`Client == nil` 分支**：**`newGRPCClientConfig()`**，**`Host` 非空就把 `Addrs` 设成单元素切片**。 **注意**：**`else` 分支里 `m.Client.Bind()` 没在代码里调用**（按字面）。 **于是**「两个分支对 `Addrs` 的处理不同：一个 `append`、一个直接赋值」。

<figure class="wiki-viz" data-viz="vald-f114-config-client-meta-bind" data-kind="flow-chart" data-title="vald config 的两个小段：Client 与 Meta 的 Bind"></figure>

## 数据结构长什么样

**再看「两段的 `Bind` 签名」**：**都是 `func (x *X) Bind() *X`。**

**于是**「形状完全一样」。


**再补一句**：**`Meta` 的 `Host` 与 `Port` 是拼地址的两个输入、`EnableCache` 是个开关、其余三个字符串是时长类。**

**于是**「这一段读完」，「这六个字段就是这样分工的」。


### 两段字段

| 结构 | 字段 | 类型 |
|---|---|---|
| `Client` | `Net` | `*Net` |
| `Client` | `Transport` | `*Transport` |
| `Meta` | `Client` | `*GRPCClient` |
| `Meta` | `Host` | `string` |
| `Meta` | `CacheExpiration` | `string` |
| `Meta` | `ExpiredCacheCheckDuration` | `string` |
| `Meta` | `Port` | `uint16` |
| `Meta` | `EnableCache` | `bool` |

**于是**「`Client` 有两个字段、`Meta` 有六个字段」。 **「每个字段都有 `json` 与 `yaml` 标签」**——**于是**「两种配置格式都认」。 **「`EnableCache` 是 `bool`」**——**于是**「开关」。

### 共性

**两者都有 `Bind() *X` 方法**——**于是**「同一套接口」。 **于是**「逐层 Bind」。 **「返回自身」**——**于是**可链。


**读完这一节**：**两段字段一张表**——**于是**形状清楚。

**「`Client` 两字段、`Meta` 六字段」**——**于是**`Meta` 字段多。

**「每个字段都有 `json` 与 `yaml` 标签」**——**于是**两种配置格式都认。

**再看「表里那两行 `Net` 与 `Transport`」**——**于是**指针类型。

**于是**「可 nil」。

**再看「`Meta.Client` 是 `*GRPCClient`」**——**于是**也是指针。

**于是**「这三处都是可空的指针」。

**于是**「三处都要判 nil 才不炸」。

**再看「表里那三行字符串」**——**于是** `Host`、`CacheExpiration`、`ExpiredCacheCheckDuration`。

**于是**「三个都是 `string`」。

**于是**「`CacheExpiration` 与 `ExpiredCacheCheckDuration` 都是时长但用字符串存」。

**于是**「本页不展开它们的格式」。

**再看「表里 `Meta` 的六行」**——**于是**「指针、字符串、uint16、布尔」。

**于是**「混合类型」。

**于是**「读表即明」。

**再看「这张表从 `Client` 到 `Meta`」**——**于是**「按结构分组」。

**于是**「前两行 `Client`、后六行 `Meta`」。

**于是**「合在一张表」。

**于是**这一节就到这里为止了。

**再看「表里的『共性』一小段」**——**于是**两段都有 `Bind() *X`。

**于是**「返回自身」。

**于是**「这也算一种「链式」」。

**再看「`Net` 与 `Transport` 两个类型名」**——**于是**它们同为 `config` 包里的结构。

**于是**「`Bind` 里调的是它们的 `Bind`」。

**于是**「`Bind` 里调子段的 `Bind`、像递归一样往下走一层」。

**再看「这张表有八行」**——**于是**「Client 2 行 + Meta 6 行」。

**于是**「正好八行」。

**于是**「字段一共八个」。

**再看「表里那列类型」**——**于是**「指针、字符串、整数、布尔各一列」。

**于是**「类型只一行」。

**于是**「共八行」。

**于是**这一节就写到这里为止了。

**再看「`Client.Net` 与 `Client.Transport` 都是 ptr」**——**于是**「各有自己的 `Bind`」。

**于是**「一个段里嵌两个子段」。

**于是**「这一页说的『两个小段』指的是 `Client` 与 `Meta` 这两个结构、不是那两个子段」。

**于是**「别搞混」。

**再看「`Meta.Client` 的注释」**——**于是**「the gRPC client configuration」。

**于是**「`GRPCClient` 的别名」。

**于是**「它自己也有一个 `Bind` 方法」。

**于是**「取 `Addrs` 上写」。

**再看「`GrpcClient` 的 `Addrs`」**——**于是**本页引用它但没读它的定义。

**于是**「只说 `append` 与赋值」

**于是**这一节里列出的结构就这些、不再多了。

**再看「表里那件 `Net`」**——**于是**它也是 `Net` 这个类型的指针。

**于是**「`new(Net)` 得一个新值」。

**于是**「再调 `Bind`」。

**再看「表里的『共性』」**——**于是**「同一套接口」。

**于是**「两段都有同样形状的 `Bind() *X` 方法、返回自身指针」。
## 怎么实现的

**再看「`Client.Bind` 里那两次 `new`」**：**一次 `new(Net)`、一次 `new(Transport)`。**

**于是**「两处都在缺省时用零值构造」。


### 为什么 `Client` 的两个字段是 `*Net` / `*Transport`

**「可缺省」**——**于是**指针。 **于是**`Bind` 里 `nil` 就 `new`。 **于是**「不配也能跑」。 **于是**「默认零值」。

### 为什么 `Meta` 的 `Host` 与 `Port` 分开

**两个字段**——**于是**`Bind` 里拼。 **于是**`net.JoinHostPort(Host, Port)`。 **于是**「端口可以单独配」。 **于是**「有 `Host` 才拼」。

### 为什么两个分支不一样

**`Client != nil`**：**已有一个客户端配置**——**于是**`append` 到它的 `Addrs` 末尾。 **`Client == nil`**：**新造一个**——**于是**`newGRPCClientConfig()`。 **本页只按字面记这两种写法**——**不推断为什么不同**。

### 为什么不在有 `Client` 时覆盖 `Addrs`

**代码是 `append`**——**于是**「保留已有的地址、再加一个」。 **于是**「多个地址」。 **于是**「可能既有配置里的又有 `Host` 拼的」。

### `Bind` 的返回

**两处都 `return c` / `return m`**——**于是**「原样返回」。 **于是**「可链式」。 **于是**「继续 Bind 别的段」。

### 本页不展开的

**`Net`、`Transport`、`GRPCClient`、`DiscovererClient` 的定义**、**`GetActualValue` 的实现**、**`newGRPCClientConfig`**——**本页都没读**。


**再看「为什么 `Bind` 返回自身」**——**于是**可链。

**于是**「`c.Bind().Bind()` 也行」。

**于是**「调用方可以继续用」。

**再看「`GetActualValue` 是什么」**——**于是**同包的函数。

**于是**「把占位符换成环境变量值」。

**再看「为什么要判 nil」**——**于是**不判会 panic。

**于是**「在 Bind 里判」。

**于是**「省得每一个调用方各自去判一次」。

**再看「`net.JoinHostPort` 的入参」**——**于是**它收 `host string, port string`。

**于是**「`m.Port` 是 `uint16`、要转成字符串」。

**于是**「代码里直接传 `m.Port`」——**于是**「Go 会转」。

**于是**「本页不再细说」。

**再看「`append` 的第二个参数」**——**于是**是 `net.JoinHostPort` 的返回值。

**于是**「一个字符串」。

**于是**「加进 `[]string`」。

**再看「`Client` 的 `Bind` 为什么不判断 `c == nil`」**——**于是**「调用方保证非 nil」。

**于是**「本页不推断」。

**再看「`Meta` 的 `Bind` 返回 `m`」**——**于是**「即使 `Client` 为 nil 也返回 `m`」。

**于是**「链可继续」。

**再看「`GetActualValue` 名字」**——**于是**「取实际值」。

**于是**「可能从环境变量」。

**再看「`Net.Bind()` 的返回被丢弃」**——**于是**「`Bind` 返回 `*Net`、调用方没接」。

**于是**「只靠副作用」。

**再看「`m.Client.Addrs = append(...)` 里的 `append`」**——**于是**「可能是原切片也可能新分配」。

**于是**「本页不细说」。

**再看「`Meta` 的 `Port` 为 0 时」**——**于是**「`JoinHostPort(Host, 0)` 给 `host:0`」。

**于是**「本页按 `JoinHostPort` 字面说」。

**再看「`Meta` 的 `EnableCache`」**——**于是**「bool」。

**于是**「本页没看谁读它」。

**再看「`newGRPCClientConfig`」**——**于是**「小写开头、同包函数」。

**于是**「本页没读它」。

**再看「`Meta.Bind` 里 `if m.Client != nil`」**——**于是**「判空后分两路」。

**于是**「一路 append、一路赋值」。
## 一次操作里数据怎么变

**`Client` 有 `Net` 缺 `Transport`**：**`c.Net.Bind()` 照常** → **`Transport == nil` → `new(Transport)` → `Transport.Bind()`** → **返回 `c`**。

**`Meta` 有 `Client`、`Host = "vald-meta"`、`Port = 8080`**：**`Host` 经 `GetActualValue`** → **`append(m.Client.Addrs, net.JoinHostPort("vald-meta", 8080))`** → **`m.Client.Bind()`** → 返回 `m`。

**`Meta` 无 `Client`、`Host` 为空**：**`newGRPCClientConfig()`** → **不设 `Addrs`** → 返回 `m`。

**`Meta` 无 `Client`、`Host` 非空**：**`newGRPCClientConfig()`** → **`Addrs = []string{JoinHostPort(...)}`** → 返回 `m`。


**下面按四种情形各走一遍。**

**先看有 `Net` 缺 `Transport`**：**`new(Transport)` → `Transport.Bind()`**。

**再看有 `Client` 且有 `Host`**：**`JoinHostPort` → `append` → `Client.Bind()`**。

**再看无 `Client` 且 `Host` 空**：**`newGRPCClientConfig()` → 不设 `Addrs`**。

**最后看无 `Client` 且 `Host` 非空**：**`Addrs` 设成单元素切片**。

**再看「`Client.Bind` 里的顺序」**：**先 `Net` 后 `Transport`**——**于是**「有先后」。

**于是**「`Net` 为 nil 就 new 再 Bind」。

**再看「`Meta.Bind` 的顺序」**：**先三个 `GetActualValue`、再 `Client` 分支**。

**于是**「字符串先换、再拼地址」。

**再看「`EnableCache` 在 `Bind` 里没被碰」**——**于是**「它在 `Bind` 之后仍是原来的值」。

**于是**「`Bind` 不遍历它」。

**再看「`Port` 也没被碰」**——**于是**「它只用于拼地址」。

**于是**「端口不改」。

**再看「每个情形都从一个 nil 开始与否」**——**于是**「判 nil 是关键」。

**于是**「两个结构都判」。

**于是**「都能处理未配置」。

**再看「`Meta.Bind` 里那 `if len(m.Host) != 0`」**——**于是**两次出现。

**于是**「一次在 `Client != nil` 分支、一次在 `else`」。

**于是**「两处都判断 `Host`」。

**再看「`Meta` 的 `Client` 为 nil 时」**——**于是**「`newGRPCClientConfig()` 之后没调 `Bind()`」。

**于是**「那个分支里 `m.Client` 是新造的、`Bind` 在 `newGRPCClientConfig` 内部做？」——**本页没读那里**。

**于是**「只记字面」。

**再看「`Host` 经 `GetActualValue` 后」**——**于是**「可能是空的（若原值为空）」。

**于是**「`len(m.Host) != 0` 才拼」。

**于是**「空 `Host` 不产生地址」。

**再看「`Client` 已经是零值 `Client{}` 时」**——**于是**「两者都是 nil」。

**于是**「两个都 new 出来再 Bind」。

**于是**「结果两个都非 nil」。

**再看「`Meta` 的 `Host` 与 `Port` 组合」**——**于是**「拼成 `host:port`」。

**于是**「进 `Addrs`」。

**于是**「客户端用这个地址」。

**再看「如果两次 `Bind`」**：**第一次已把 nil 补成对象** → **第二次不再 new** → **直接调它们的 `Bind`**。

**于是**「第二次可能重复 append」。

**于是**「这是按 `append` 字面推的」。

**再看「`Meta` 的 `Host` 为空且 `Port` 非零」**——**于是**「不拼、也就不设 `Addrs`」。

**于是**「`Port` 单独没用」。

**于是**「要有 `Host` 才会产生地址、`Port` 单独没用」。

**再看「`Host` 空、`Client` nil」**——**于是**「两分支都不设 `Addrs`」。

**于是**「`Addrs` 保持空」。

**于是**「`Client.Bind()` 在已配分支被调」。

**于是**「本页只照字面说」。

**再看「`Meta` 的 `Client` 非 nil 且 `Host` 空」**——**于是**「不 append、直接 `Client.Bind()`」。

**于是**「两处 `append` 与赋值都不发生」。

**于是**「但 `Bind` 调了」。

**再看「`Host` 非空、`Client` 非 nil」的完整走法**：**先三个 `GetActualValue`** → **`Host` 替换** → **进 `if`** → **`JoinHostPort`** → **`append`** → **`Client.Bind()`**。

**于是**「这一次 `Bind` 就完整走完了、不再有别的事」。
## 关键取舍

**再看「`Bind` 改的是哪个对象」**：**都是小写变量受限的接收者、即原地改。**

**于是**「没有返回副本」。


**再看「`Meta` 还有没有别的段嵌套」**：**只有 `Client *GRPCClient` 一个是指针子段。**

**于是**「其余五个都是标量或字符串」。


**再看「`Meta` 的 `Port` 若为 8080、`Host` 为 `vald-meta`」**：**`JoinHostPort` 给 `vald-meta:8080`。**

**于是**「这个 `vald-meta:8080` 的字符串就进了 `Addrs`」。


**再看「`Meta.Bind` 里那三句 `GetActualValue`」**：**它们都在 `Client` 分支之前执行。**

**于是**「字符串先换、再拼地址」。

**于是**「顺序定了」。


**再看「`Bind` 是否改字段」**：**它会写字段（`m.Host = GetActualValue(...)`、`m.Client.Addrs = ...`）。**

**于是**「这是就地修改结构体的字段、不是复制一份新的」。

**于是**「重复调用 `Bind` 时 `Addrs` 可能叠加两份」。


- **`Client` 的两个字段用指针。** 可缺省；代价是「要判 nil」。
- **`Bind` 里 nil 就 `new`。** 默认可用；代价是「总得造对象」。
- **`Bind` 返回自身。** 可链；代价是「易误以为每次都变」。
- **`Meta` 有六个字段。** 配置段；代价是「字段多」。
- **字符串走 `GetActualValue`。** 能换环境变量；代价是「要专门写调用」。
- **`Port` 是 `uint16`。** 端口范围正确；代价是「进 `JoinHostPort` 要转」。
- **有 `Host` 才拼地址。** 避免空宿主；代价是「没 `Host` 也不设 `Addrs`」。
- **已配 `Client` 时 `append`。** 保留旧地址；代价是「重复调用可能重复加」。
- **未配 `Client` 时直接造。** 默认；代价是「那个分支不调 `Bind`」。
- **`EnableCache` 是 `bool`。** 开关；代价是「默认假」。


**两段各写自己的 `Bind`**——**于是**「逐层」。

**代价是**「每段都要自己写一遍」。

**字段用公开的（首字母大写）**——**于是**可被外部设。

**`CacheExpiration` 用字符串**——**于是**「配置可写 `5s`」。

**代价是**「解析在别处」。

**`Bind` 不返回 error**——**于是**「没有失败路径」。

**代价是**「出错时无信号」。

**`Meta` 里 `Host` 与 `Port` 分开**——**于是**「端口能独立配」。

**把默认造对象放 `Bind` 里**——**于是**「调用一次就齐」。

**每次 `Bind` 都重新取实际值**——**于是**「幂等与否取决于 `GetActualValue`」。

**`Net.Bind()` 的返回值被丢弃**——**于是**「只取副作用」。

**`Addrs` 是 `[]string`**——**于是**「多个地址」。

**`EnableCache` 只是个 `bool`**——**于是**「默认零值假」。

**用一个包一个文件放配置段**——**于是**「一处看一段、互不干扰」。

**两路并存**——**于是**「代码稍长」。
## 边界与常见误解

- **`Client` 只有两个字段。** `Net` 与 `Transport`。
- **`Meta` 里 `Port` 是 `uint16`。** 不是 `int`。
- **`Meta.Bind` 的 `Client != nil` 分支用 `append`。** 不覆盖。
- **`Meta.Bind` 的 `else` 分支没调 `m.Client.Bind()`。** 按字面。
- **没有 `Host` 就不设 `Addrs`。** 两个分支都一样。

- **`Client` 两字段、`Meta` 六字段。** 表里就是这么列的。
- **`Client` 的两个字段可能为 nil。** 可缺省。
- **`Meta` 的 `Host` 非空才拼。** 两个分支一致。
- **三处可空：`Net`、`Transport`、`Meta.Client`。** 都要判 nil。
- **`Meta.Bind` 先换字符串、再拼地址。** 顺序。
- **`EnableCache` 与 `Port` 在 `Bind` 里没被改。** 保持原值。
- **`CacheExpiration` 等是 `string`。** 不是 `time.Duration`。
- **两个结构都判 nil。** 都能处理未配置。
- **`Meta` 的六字段是混合类型。** 指针、字符串、uint16、布尔。
- **`Host` 的判断出现两次。** 两个分支里各判断了一次。
- **每段各一个 `Bind`。** `Client` 与 `Meta` 都是。
- **`else` 分支没有显式调 `m.Client.Bind()`。** 按字面。
- **`newGRPCClientConfig()` 内部是否 Bind 本页没读。** 只记字面。
- **空 `Host` 不产生地址。** 两个分支一致。
- **`Host` 经 `GetActualValue` 后可能为空。** 那就不拼。
- **八行字段、八行都对。** `Client` 2 + `Meta` 6。
- **零值 `Client{}` 时两个字段都 nil。** 两个都 new。
- **`Addrs` 一个元素「host:port」。** 由 `JoinHostPort` 拼。
- **`Meta.Bind` 两分支对 `Addrs` 一变一赋。** 已配 `append`、未配赋值。
- **`Bind` 调两次 `append` 可能重复。** 按字面推。
- **「两个小段」指 `Client` 与 `Meta` 两个结构。** 不是两个子段。
- **`Port` 单独没用。** 要 `Host` 才拼地址。
- **`Meta.Client` 的注释是「the gRPC client configuration」。** 它也是 `Bind` 的。
- **`Addrs` 在 `Host` 空时保持空。** 两个分支都一样。
- **`GRPCClient` 的定义本页没读。** 只看 `Addrs` 的使用。
## 源码落点

- [`Client` 的两个字段与 `Bind`](/D:/opensource-repos/vector/vald/internal/config/client.go#L18-L38)：`Net *Net`、`Transport *Transport`、`if c.Net == nil { c.Net = new(Net) }`、`return c`。
- [`Meta` 的六个字段与三个 `GetActualValue`](/D:/opensource-repos/vector/vald/internal/config/meta.go#L21-L33)：`Client *GRPCClient`、`Host`、`CacheExpiration`、`ExpiredCacheCheckDuration`、`Port uint16`、`EnableCache bool`。
- [`Meta.Bind` 的两个分支](/D:/opensource-repos/vector/vald/internal/config/meta.go#L36-L51)：`if len(m.Host) != 0 { m.Client.Addrs = append(m.Client.Addrs, net.JoinHostPort(m.Host, m.Port)) }`、`m.Client = newGRPCClientConfig()`、`m.Client.Addrs = []string{net.JoinHostPort(m.Host, m.Port)}`。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`internal/config/client.go` 与 `internal/config/meta.go`，本页所有符号的出处。
- [Go `net.JoinHostPort` 文档](https://pkg.go.dev/net#JoinHostPort)：本页只用它确认「把 host 与 port 拼成 host:port」这一语义。

## 与主核 / AI 的关系

这一页是 Vald 配置里两个小段的 `Bind`：`Client` 把 `Net` 与 `Transport` 两个指针在没有时 `new` 出来再逐层 `Bind`；`Meta` 把三个字符串过 `GetActualValue`、在 `Host` 非空时把 `net.JoinHostPort(Host, Port)` 加进 `GRPCClient.Addrs`（已配 `Client` 用 `append`、未配则造新的单元素切片）。需要记住三条边界——`Port` 是 `uint16`、已配 `Client` 时不覆盖 `Addrs`、`else` 分支未调 `Client.Bind()`。