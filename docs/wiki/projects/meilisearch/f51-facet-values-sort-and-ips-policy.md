---
project: meilisearch
feature: facet-values-sort-and-ips-policy
title: "分面值排序的三个变体（缺省的字母序、精确的计数、可能跳值的采样计数）与它们到引擎 OrderBy 的双向映射；以及一个「先解析、再按 IP 策略检查」的解析器包装：只要有一个地址不合规就整体拒绝、报 BadUri"
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch-types/src/facet_values_sort.rs
    symbols: [FacetValuesSort, Alpha, Count, SampledCount, OrderBy, Lexicographic, From, Default]
  - path: crates/http-client/src/ureq/resolver.rs
    symbols: [ExternalRequestResolver, new, resolve, inner, ip_policy, DefaultResolver, IpPolicy, Resolver, check_socket_addr, ResolvedSocketAddrs, BadUri]
---

# 分面值排序的三个变体（缺省的字母序、精确的计数、可能跳值的采样计数）与它们到引擎 OrderBy 的双向映射；以及一个「先解析、再按 IP 策略检查」的解析器包装：只要有一个地址不合规就整体拒绝、报 BadUri

## 先讲个场景

用户对一个分面（比如「品牌」）要**按字母排**或**按每个值的记录数排。** **于是有一个枚举三个值。** **而「按计数」又分：精确地数、还是采样估——一个快、一个准。**

另一边：**程序要请求一个外部的 URL**——**得防 SSRF**：解析出来的 IP 不能是内网/回环之类。**于是有个「外部请求解析器」：先解析、再查每个地址。**


第二层麻烦是**「要请求的外网地址里藏内网」**：解析出来后不能全信。**

**两件事各看一小段。**

**下面分几段来看。**


用户看一个分面（比如品牌）时，可选按字母排、或按每个值出现的记录数排。


这两种排序偏好的背后，是「准但慢」与「快但不全」的取舍。


下面两件小事分开看，一件在类型层、一件在 HTTP 客户端里。


哪一边都有它自己的小难题，这一页各取一篇短小的代码来看。

**一句结束：三个排序选项，一个 IP 检查包装。**
## 一句话职责

`FacetValuesSort` 是 `meilisearch-types` 里的公开枚举：`Alpha`（`#[default]`）、`Count`、`SampledCount`，带 `#[routes::request(...)]` 与一批 derive；**两个 `From` 实现**把它与 `milli::OrderBy` 互相转换（`Alpha ↔ Lexicographic`、`Count ↔ Count`、`SampledCount ↔ SampledCount`）。`ExternalRequestResolver` 是 `http-client` 里的一个结构：一个 `DefaultResolver` 加一个 `IpPolicy`；`resolve` 先让内层解析、再逐个 `check_socket_addr`、**有一个不合规就整批拒绝、返 `BadUri("Rejected URI")`**。

## 机制是什么

### 那个枚举的三个变体

```
pub enum FacetValuesSort {
    #[default] Alpha,
    Count,
    SampledCount,
}
```

**`Alpha` 是默认的**——**注释说「按字母升序，A 到 Z」。**

**`Count`**——**注释说「按计数从多到少」，而那个计数是「结果里含这个分面值的记录数」。** **于是不是全库里的总数。**

**`SampledCount`**——**也按计数从多到少，但「引擎会用采样决定「把哪些分面值纳入计数」」**——**注释说「快，但可能跳过重要值」。** **于是精确性与速度的取舍。**

### 那个 `From<FacetValuesSort> for OrderBy`

```
impl From<FacetValuesSort> for OrderBy {
    fn from(val: FacetValuesSort) -> Self {
        match val {
            FacetValuesSort::Alpha => OrderBy::Lexicographic,
            FacetValuesSort::Count => OrderBy::Count,
            FacetValuesSort::SampledCount => OrderBy::SampledCount,
        }
    }
}
```

**`Alpha` 映射成 `OrderBy::Lexicographic`**——**名字换了：前端说「字母」、引擎说「字典序」。** **另两个同名。** **于是「层的名字」与「引擎的表示」被这个 `From` 桥接起来。**

### 反方向的 `From<OrderBy>`

```
impl From<OrderBy> for FacetValuesSort {
    match val {
        OrderBy::Lexicographic => FacetValuesSort::Alpha,
        OrderBy::Count => FacetValuesSort::Count,
        OrderBy::SampledCount => FacetValuesSort::SampledCount,
    }
}
```

**一对一地映回来**——**于是**「引擎那套也可以还原成 API 那套」。 **于是**这是「API 表示 ↔ 引擎表示」的双向转换。

### 那个 `#[routes::request(setting, no_error)]` 属性

**一个过程宏（属性）**——**本页只按它出现在枚举上方说它把「这个类型当设置项」接进来。** **`no_error`** 那一个词本页不展开。

### `ExternalRequestResolver` 的两个字段

```
pub struct ExternalRequestResolver { inner: DefaultResolver, ip_policy: IpPolicy }
```

**一个默认解析器 + 一个 IP 策略。** **`new(ip_policy)` 把两者装进去**——**`DefaultResolver::default()` 是内层**。

### `resolve`：解析 → 逐个检查 → 有一个不行就全拒

```
let resolved = self.inner.resolve(uri, config, timeout)?;
for socket_addr in &resolved {
    if self.ip_policy.check_socket_addr(*socket_addr).is_err() {
        return Err(ureq::Error::BadUri("Rejected URI".into()));
    }
}
Ok(resolved)
```

**先 `self.inner.resolve(...)`**——**拿到底层解析结果**（`ResolvedSocketAddrs`）。**出错就经 `?` 传出。**

**然后对每个地址 `self.ip_policy.check_socket_addr(*socket_addr)`**——**`is_err()` 为真就立刻返回 `Err(BadUri("Rejected URI"))`。** **于是**只要有一个地址被策略拒、**整批都拒**（不是过滤掉它、留下别的）。

**全通过就 `Ok(resolved)`**——**于是**返回的是原样的解析结果。

<figure class="wiki-viz" data-viz="meili-f51-facet-values-sort-variants" data-kind="flow-chart" data-title="分面值的三种排序：字母、精确计数、采样计数"></figure>

<figure class="wiki-viz" data-viz="meili-f51-resolver-check-each-addr" data-kind="matrix-grid" data-title="先解析、再逐个查：有一个不合规就整批拒"></figure>


把这两层放在一起看，这一页的两件小事是**「分面排序的枚举」与「外部请求的解析器包装」**。**

**那个 `#[routes::request(setting, no_error)]` 是与路由有关的一个属性**——**于是**这个枚举能当设置项。**

**那个枚举有三个变体，没有数据**——**于是**它是「纯选项」。**

**那个 `IpPolicy` 是来自 `crate::policy` 的一个类型**——**于是**它与解析器不在一个模块。**

**那个 `From` 是一个 trait**——**于是**能用 `.into()` 转。**
## 数据结构长什么样

### 那个枚举只有三个变体

**没有数据**——**于是**它是一个纯标签。 **带 `Copy`/`Clone`**——**于是**能按值拷。 **带 `Default`**——**于是**有缺省。

### `ExternalRequestResolver` 两个字段

**`inner: DefaultResolver`**（ureq 的默认解析器）、**`ip_policy: IpPolicy`**（IP 策略）。**于是**它「包着」一个解析器。 **`#[derive(Debug)]`。**

### 那个 `OrderBy`

**来自 `milli` 那个 crate**——**于是**是引擎那边的枚举。 **本页只按三个变体名说它的对应关系。**

### `ureq::Error::BadUri`

**一种错误变体**、**带一个字符串**——**这里给的是 `"Rejected URI"`。** **于是**被拒绝时对外只有这一句。


### 那个枚举的 derive 列表

**`#[derive(Debug, Default, Copy, Clone, PartialEq, Eq)]`**——**于是**能打印、能拷、能比较、有缺省。** **于是**它能当值用。**

### 那个 `ExternalRequestResolver` 是 `pub`

**公开结构、私有两个字段**——**于是**外面能构造（经 `new`）、但看不到内部。**

### 那个 `ip_policy` 是值、不是引用

**`IpPolicy` 按值存在结构里**——**于是**它得是 `Clone` 之类，或拷贝进来。** **本页只按它按值存说。**

**一个枚举、一个包装结构、一个错误变体。**

**一个枚举、一个包装、两个方向。**

**没有复杂类型。**

**三个变体、两个字段。**

**一个错误变体。**

**一个纯选项枚举。**

**一个包两层的小结构。**

**一个字段都没多。**


两边的形状都很小：一个没有数据的枚举，与一个包着两层的小结构。


那个枚举有三个变体却没有一个字段，与它成对的是两个方向的转换。


那个包装结构一共两个字段：一个默认解析器、一个按值存的 IP 策略。


它实现的是一个解析器 trait，所以能把内层的解析结果接过来、检查完再原样交回去。


那个枚举上的过程宏把它登记成一个可解析的设置项，值就从请求里来。


与枚举相反，那个解析器包装存的都是活对象，而且两个字段都不对外公开。


两个方向那两次转换加起来不到二十行，各自只有三个分叉，读起来一目了然。


它这个结构里没有错误信息，被拒时只留下一个固定字符串，所以出错范围有限。


枚举那一侧只有三个变体；包装那一侧只有一个解析器与一个策略对象。


整段文档讲到的类型就那么几个，逐个点过之后，下面看它们怎么用。


形状就这些，下面看它们在一次调用里各自怎么变化、走到哪一步。

**两边都只有那几样。**
## 怎么实现的

### 为什么有 `From` 两个方向

**API 层与引擎层的枚举不同**——**于是**要在边界上转。 **正向把用户选项交给引擎、反向把引擎结果还原为 API 形式**（比如回显）。

### 为什么 `Alpha` 对应 `Lexicographic`

**名字不同、意思相同**——**「字母序」与「字典序」在这里是一回事。** **另两个同名**。

### 为什么 `resolve` 要「整批拒绝」

**一个域名可能解析出多个地址**——**若只过滤掉不合规的、剩下的仍可用于请求、但也可能绕成打内网的入口**——**于是这段代码的选择是「有一个不行就拒绝全部」。**

### 本页不展开的

**`IpPolicy::check_socket_addr` 内部怎么判**、**谁设置这个解析器**（`ExternalRequestResolver::new` 的调用方）——**本页都没读。**


**这两个文件都很短：一个是枚举加两个 `From`、一个是二十多行的包装。**

**那个冲突——「`From<FacetValuesSort>` 与 `From<OrderBy>`」是两类**——**于是**不冲突、各自实现。**

**那个 `ExternalRequestResolver` 的 `resolve` 是一个 trait 实现的方法**——**于是**能被 ureq 的解析器接口接受。**

**那个 `DefaultResolver` 是 ureq 的**——**于是**它才是真正解析 DNS 的那个。**

**那个 `resolve` 是 `impl Resolver for ExternalRequestResolver` 里的一个方法**——**于是**它必须与 trait 签名一致。**

**那个 `ExternalRequestResolver` 只有一个方法（除 `new`）**——**于是**它很薄。**
## 一次操作里数据怎么变

**`FacetValuesSort::default()`** → `Alpha`。

**引擎拿到 `OrderBy::from(Alpha)`** → `OrderBy::Lexicographic`。 **`From<OrderBy>` 还原**：`Lexicographic` → `Alpha`。

**`resolve` 一个 URI、解析出三个地址、第二个被策略拒**：前一个通过、第二个的 `check_socket_addr` 返回 `Err` → 立刻 `return Err(BadUri("Rejected URI"))`。 **三个都过** → `Ok(resolved)`、**是内层原样返回的那批**。


**再看一个「`resolve` 内层就出错」**：**`?` 把错传出去**——**于是**没去检查地址。**

**一个细节是那个 `for socket_addr in &resolved`**——**它按引用遍历**、**再 `*socket_addr` 取出来。**

**再看一个「`SampledCount` 那枚举值被引擎认」**：**它有自己的 `OrderBy::SampledCount`**——**于是**一一对应。**

**一个细节是那个 `resolve` 的返回值**：**`ResolvedSocketAddrs`**——**于是**是「一批地址」。**

**再看一个「`check_socket_addr` 给的是 `Ok`」**：**继续下一个**——**于是**全部通过才返回。**

**一个细节是那个 `ureq::Error::BadUri`**——**是一种错误，带一个串**——**这里放「Rejected URI」。**

**再看一个「那三个枚举值都被用到」**：**API 里可传 `count` 或 `alpha` 等**——**本页只按枚举说。**

**一个细节是那个 `sampledCount` 的名字是驼峰**——**本页不改大小写。**

**再看一个「那个 `IpPolicy` 为空集合」**：**策略接受一切**——**本页不推断。**

**一个细节是那个 `check_socket_addr` 的签名**：**收一个 `SocketAddr` 值**——**于是**按值传。**

**再看「`configuration` 传进去的那份」**：**它给内层的 `resolve`**——**于是**解析行为不变。**


下面把两个方向的转换和一个被拒的情形各走一遍。


每次解析调用都会重新跑一遍内层解析，再去逐一核对每个地址。


下面把这些情形写成几个小例子，看看数据从入到出走到哪一步。


一次成功的解析会把一批地址交回来，而每个地址都已通过策略检查。


要是内层解析在第一步就出错，那么后面的逐地址检查根本不会跑到。


注意那句注释的措辞：一个地址被拒时整个请求就被拒，而不是悄悄把它从结果里拿掉。


而成功的路径总是把内层交出来的那一批地址原样返回，不再改动或包装。


如果那个域名解析出一个通过的地址和一个被拒的地址，这次请求也不会成功。


下面几种情形各自对应一个返回值，可以先记住这一句话：成功原样交回、失败整批拒掉，没有第三种结果。

**一个细节是「`timeout` 也传进去」**——**于是**超时是内层管的。**
## 关键取舍

- **三个变体分「字母 / 精确计数 / 采样计数」。** 可选；代价是「API 上多一个 enum」。
- **缺省是 `Alpha`。** 不传时按字母；代价是「想按计数得显式写」。
- **`SampledCount` 是采样的。** 快；代价是「可能跳值」。
- **`Count` 精确。** 准；代价是「慢」。
- **两个方向的 `From`。** 层间互相可转；代价是「名字不完全一致（Alpha 与 Lexicographic）」。
- **解析器「包着」一个默认解析器。** 不重写解析；代价是「多一层」。
- **先解析、再检查每个地址。** 挡住内网；代价是「解析是第一步、策略是第二步」。
- **一个地址被拒、整批拒。** 不留下可用的；代价是「好地址也被拒」。
- **被拒时的错是 `BadUri`。** 简单；代价是「看不出是哪个地址被拒」。


九条取舍的共同背景是**两组各自独立的小改动**。**

**那个 `IpPolicy` 不是错、是一个策略对象**——**于是**它自己判断地址合不合规。**

**它没有自己实现 DNS 解析**——**于是**「只加一层策略检查」。**

**它没有缓存解析结果**——**于是**每次请求都重新解析。**
## 边界与常见误解

- **`Alpha` 对应 `OrderBy::Lexicographic`。** 名字不同。
- **`SampledCount` 是「采样」的计数。** 可能跳值。
- **`resolve` 有一个地址不合规就整批拒绝。** 不是过滤。
- **被拒时的错是 `BadUri("Rejected URI")`。** 不带是哪个地址。
- **枚举缺省是 `Alpha`。** 由 `#[default]` 标。

- **内层解析出错时不去检查地址。** 直接传出。**
- **`resolved` 被按引用遍历。** 每个再解引用。**
- **`SampledCount` 在引擎里也有对应。** 一一对应。**
- **`resolve` 返回一批地址。** `ResolvedSocketAddrs`。**
- **全部通过才返回 `Ok(resolved)`。** 任一不行整批拒。**
- **被拒时那句是 `Rejected URI`。** 固定。**
- **`SampledCount` 的 API 名是驼峰。** 按代码原名。**
- **那个 `#[routes::request]` 表明它是设置项。** 见属性。**
- **`check_socket_addr` 按值收地址。** 不是裸 IP。**
- **`resolve` 传出原样的 `resolved`。** 不过零值。**
- **`resolve` 把 config 与 timeout 都交内层。** 行为由它定。**

- **这三个变体没有附带数据。** 只是名字。


- **默认值是 Alpha。** 由 `#[default]` 标出。


- **把 `Alpha` 当成字典序之外的算法。** 不是，同义词。


- **解析失败时不会再走策略检查。** 错误直接上抛。


- **被拒时整批不返回。** 不是把那一个地址去掉。


- **成功时返回的是内层那批原样。** 没改写。


- **有一好一坏两个地址也整体失败。** 不挑好的用。


- **那个宏属性本页没有展开。** 只看它挂在枚举上。

- **那层包装只做额外检查。** 不改解析。**
## 源码落点

- [`FacetValuesSort` 三个变体与 `#[default]`](/D:/opensource-repos/search/meilisearch/crates/meilisearch-types/src/facet_values_sort.rs#L4-L20)：`pub enum FacetValuesSort { #[default] Alpha, Count, SampledCount }`、`SampledCount` 注释说「可能跳过重要值」。
- [`From<FacetValuesSort> for OrderBy` 的映射](/D:/opensource-repos/search/meilisearch/crates/meilisearch-types/src/facet_values_sort.rs#L22-L30)：`Alpha => OrderBy::Lexicographic`。
- [`From<OrderBy> for FacetValuesSort` 的反向映射](/D:/opensource-repos/search/meilisearch/crates/meilisearch-types/src/facet_values_sort.rs#L32-L43)：`OrderBy::Lexicographic => FacetValuesSort::Alpha`。
- [`ExternalRequestResolver` 的类型与 `new`](/D:/opensource-repos/search/meilisearch/crates/http-client/src/ureq/resolver.rs#L7-L18)：`struct ExternalRequestResolver { inner: DefaultResolver, ip_policy: IpPolicy }`、`new(ip_policy: IpPolicy)`。
- [`resolve`：先内层解析、再逐个查、有一个不行就拒绝](/D:/opensource-repos/search/meilisearch/crates/http-client/src/ureq/resolver.rs#L20-L35)：`let resolved = self.inner.resolve(uri, config, timeout)?;`、`if self.ip_policy.check_socket_addr(*socket_addr).is_err() { return Err(ureq::Error::BadUri("Rejected URI".into())); }`、`Ok(resolved)`。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/meilisearch-types/src/facet_values_sort.rs` 与 `crates/http-client/src/ureq/resolver.rs`，本页所有符号的出处。
- [`ureq` 的 `Resolver` 文档](https://docs.rs/ureq/latest/ureq/index.html)：本页只用它确认「可以自定义解析器来替换默认的那些」这条语义。

## 与主核 / AI 的关系

这一页是两件不相关的小事：一个分面排序的枚举（三个变体、与引擎 `OrderBy` 双向映射）、一个「先解析再按 IP 策略检查」的解析器包装（有一个地址不合规就整批拒绝）。需要记住的三条边界是——`Alpha` 对应 `OrderBy::Lexicographic`、`resolve` 是「有一个被拒就整批拒」而不是过滤、以及被拒绝时对外只有一句 `BadUri("Rejected URI")`。把第三条当成「能看出哪个地址有问题」，会排查不到。
