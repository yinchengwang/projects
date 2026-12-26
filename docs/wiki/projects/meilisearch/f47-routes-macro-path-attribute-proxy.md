---
project: meilisearch
feature: routes-macro-path-attribute-proxy
title: "路由属性宏只做「代理」与「生成名字」：拒掉已在别处声明的三个参数、把其余原样拼回给下游宏，再按函数名造一个结构体"
page_type: feature
schema_version: 2
refs:
  - path: crates/routes-macros/src/path.rs
    symbols: [try_path, proxy_attrs, has_security, override_tag, request_body, has_no_request_body, meta, parser, ident, is_method, value, lookahead1, peek, parenthesized, parse_terminated, format_ident, quote, TokenStream, Diagnostic, ItemFn, LitStr, Path, SpanDiagnosticExt]
---

# 路由属性宏只做「代理」与「生成名字」：拒掉已在别处声明的三个参数、把其余原样拼回给下游宏，再按函数名造一个结构体

## 先讲个场景

有一批 HTTP 路由以函数的形式写出来。每个函数上都挂一个**过程宏**，它要把这块「路由元信息」转成下游文档宏能识别的形式，并且顺手生成一个**以函数名为基础的结构体**，供路由注册表去索引。

这类宏最容易犯的错是**把上游宏的语法当成自己的语法**——于是上游加了新参数、本宏就不认识。

`try_path` 的应对是：**「白名单是少数，其余一律代理」**。它只对三个参数做否定判断（海浪拒掉），其余的**解析成语法树再原样拼回去**。


第二层麻烦在**「生成的代码要对下游宏无害」**。这个宏把属性交给 `utoipa::path` 去展开；若它自己改了语义（比如换掉了方法、换掉了路径），下游就会生成错误的文档。

而这套「代理」的边界很清楚：**它只抹平「写法差异」，不抹平「语义差异」**。于是「路径与方法」这些语义信息被拒绝，而 `responses` 这类纯语法信息被转手。
## 一句话职责

`try_path(attr, item)` 解析属性、拒掉 `tag`/`tags`、`path` 与 HTTP 方法三类参数；其余按「带括号」或「带等号」两种形态原样代理。随后强制要求 `security` 参数存在、按函数名 `format_ident!("__path_{fun_name}")` 生成结构体名、并为它生成 `impl routes::Path` 与可选的 `PathWithBody`。

## 机制是什么

### 三个「拒」的理由各不相同

```
if path.is_ident("tag") || path.is_ident("tags") {
    Err(attr_arg.path.span().error("Unsupported parameter `tag` and `tags`. Use `override_tag` ..."))
} else if path.is_ident("path") {
    Err(... "the path is already specified in the API declaration.")
} else if is_method(path) {
    Err(... "the method is already specified in the API declaration.")
}
```

三条错误消息各自讲清一个理由：

- **`tag`/`tags`**：不接受，但**给了替代品** `override_tag`（「Use `override_tag` if you don't want to inherit the tag」）；
- **`path`**：因为路径已经在别处声明过了；
- **方法**：同上。

**「给了替代品」与「不给替代品」的差别值得注意**：标签可以改（所以有 `override_tag`）、路径不能改（因为它是从别处来的）、方法不能改。**这三条拒绝各有各的语义，而不是一律「不支持」。**

### 代理的两种形态

```
if lookahead.peek(syn::token::Paren) {
    // ident () 或 ident(内容)
    parenthesized!(content in attr_arg.input);
    ... quote! { #path(#content) }
} else if lookahead.peek(Token![=]) {
    // ident = expr
    attr_arg.input.parse::<Token![=]>()?;
    let right_hand: syn::Expr = attr_arg.input.parse()?;
    quote! { #path = #right_hand }
} else {
    return Err(lookahead.error());
}
```

**两条分支对应 `syn` 元属性的两种写法**：带括号的（参数列表）与带等号的（赋值）。第二种还**专门把 `request_body` 的右值解析成 `syn::Type` 而不是 `syn::Expr`**——因为那个位置只接受一个类型。

第三种「既不是括号也不是等号」直接 `lookahead1().error()`——**它把「这是 `syn` 不认识的写法」变成一条编译错误，而不是静默跳过。**

<figure class="wiki-viz" data-viz="meili-f47-route-macro-proxy" data-kind="flow-chart" data-title="属性被代理，名字被生成"></figure>

### `request_body` 的括号形态还要再解析一次

带括号那一条里若 `path.is_ident("request_body")`，它把内容按逗号分隔解析成 `Vec<RequestBodyArg>`，再从中取出 `Content` 那个变体的右值存进 `request_body`：

```
let request_body_args: Vec<RequestBodyArg> = content.parse_terminated(RequestBodyArg::parse, Token![,])?;
for content in request_body_args.iter() {
    if let RequestBodyArg::Content { ident: _, eq: _, right_hand } = content {
        request_body.replace(right_hand.clone());
    }
}
```

**「再解析一次」是为了从语法树里把那个类型抠出来**——光把文本代理过去不够，后面还要用它生成 `impl PathWithBody`。


把这两层放在一起看，这个宏的定位很窄：**目前在语法上做三件拒绝、其余原样转发，再按函数名造一个结构体**。它不负责路由的实际分发——那件事在别处。
## 数据结构长什么样

### 五个局部状态决定生成什么

| 变量 | 类型 | 作用 |
|---|---|---|
| `proxy_attrs` | `Vec<TokenStream>` | 代理过去的那些属性片段 |
| `has_security` | `bool` | 有没有 `security` 参数 |
| `override_tag` | `Option<LitStr>` | 覆盖标签（可选） |
| `request_body` | `Option<syn::Type>` | 请求体类型（可选） |
| `has_no_request_body` | `bool` | 声明没有请求体 |

**前三个是「代理阶段要判断的」，后两个决定「要不要生成 `PathWithBody`」。** 注意 `has_no_request_body` 与 `request_body` 是**两个独立状态而不是一个枚举**——于是若有人同时写了 `request_body = A` 与 `no_request_body`，**`if` 链会让前者先赢**。

### 一个内部枚举解构括号内的参数

```
enum RequestBodyArg {
    Content { ident: ..., eq: ..., right_hand: syn::Type },
    ...
}
```

**它建模的是 `#[utoipa::path]` 里 `content(...)` 这类参数的语法结构**。当 `try_path` 看到 `request_body(...)` 时，把括号里的东西按这个枚举解析、再取其中的类型。


### 一个宏里出现了三种「数据」

这段代码里同时有三类东西被处理：**属性里的语法**（`syn::meta` 的解析结果）、**函数项本身**（`ItemFn`）、以及**要生成出来的代码片段**（`TokenStream`）。

**它们各由不同的库提供**：`syn` 管前两类、`quote` 管第三类。而 `proc_macro2_diagnostics` 提供的是「带 span 的诊断」——**error 消息带上位置信息**，于是编译报错能指到属性里的具体那一处。

这三层的分工是过程宏的标准形状：**解析 → 决策 → 生成**。这段代码里「决策」那一层很薄（几个 `if`），因为大部分工作是「原样搬运」。

### `proxy_attrs` 是一个向量而不是字符串

代理片段被存进 `Vec<TokenStream>`——**每一条属性一片**，最后用 `#(#proxy_attrs),*` 重复展开。

**这条「按片存」的做法让顺序得以保留、也让每条之间的逗号由重复宏自己插入**。若改成拼成一个大字符串，最后展开时就要自己处理逗号分隔——而重复宏 `#(#x),*` 正是为此存在的。

`proxy_attrs` 还有一个隐含的约束：**它里面每一条都必须是 `utoipa::path` 能接受的属性**。因为这个宏原样转发、不校验——于是若调用方写了一条 `utoipa` 不认识的属性，报错会来自下游宏而不是这里。

`RequestBodyArg` 还有一个「别的变体」——`parse` 的实现没在本文逐行展开，但那段 `if let ... = content` 的写法说明它是一个带多个变体的枚举，只有 `Content` 那个被用到。

`fmt` 类的宏也参与：`format_ident!` 要求前缀是字面量、后面可以接若干个变量。**这里传的是 `"__path_{fun_name}"`——一个大括号包住的变量**，于是生成的名字是「前缀加函数名」。

这些类型都不背所有权：`TokenStream` 是一串被消费的记号，**进到函数里就被解析掉了**。
## 怎么实现的

### 强制要求 `security`

```
let item: ItemFn = syn::parse(item)?;
if !has_security {
    return Err(item.span().error("the attribute `security` is required."));
}
```

**解析完函数项之后，先检查有没有 `security`**——没有就报错，错误展开在**整个函数项**的 span 上（`item.span()`）。

这条要求让每一条路由都必须声明安全语义——**而错误位置指向函数而不是属性**，于是编译报错时编译器会把整段函数标出来。

### 结构体名来自函数名

```
let fun_name = &item.sig.ident;
let struct_name = quote::format_ident!("__path_{fun_name}");
```

**`format_ident!` 把「函数名」与一个前缀拼成一个新的标识符**。于是 `__path_<函数名>` 这个结构体名**由函数名决定、不必手写**。

**这条「名字由宏生成」的做法有个直接的好处**：函数改名，结构体跟着改、注册表里那条也自动跟着变——**不会出现「改名后忘了改注册」的不一致**。

### 三个分支决定 `PathWithBody`

```
let path_with_body = if let Some(request_body) = request_body {
    quote! { impl routes::PathWithBody for #struct_name { fn implemented() { <#request_body as routes::RequestBody>::implemented(); } } }
} else if has_no_request_body {
    quote! { impl routes::PathWithBody for #struct_name {} }
} else {
    quote! {}
};
```

**三支：有类型就实现并转发校验；声明没有就空实现；什么都没说就不生成。**

**注意第三支「什么都没说」是 `quote! {}`（空）**——于是那种情形下**不会为这个结构体生成 `PathWithBody` 实现**。若某处需要它、就会在编译期报「没有这个实现」——**这条是「必须显式说明是否需要请求体」的强制**。

<figure class="wiki-viz" data-viz="meili-f47-body-warning-three-branches" data-kind="matrix-grid" data-title="三种情形三个生成结果"></figure>


`try_path` 返回 `Result<TokenStream, Diagnostic>` 而不是直接返回 `TokenStream`——**把错误当成值返回**，于是每个提前退出点都能带上一条定位精确的诊断。调用方（`lib.rs` 里的属性入口）再决定把它转成编译错误还是别的。

整个过程分成两段：**先用 `meta::parser` 的回调逐条处理属性**（期间累积 `proxy_attrs` 与那三个状态），**再解析函数项并生成代码**。两段的边界是 `attr_parser.parse2(attr)?;` 这一行。

这条「先处理属性、再处理项」的顺序是有意的——**`security` 的强制检查只能在此之前完成**，因为要知道它有没有出现过。

展开的最终形态里，那个 `#[utoipa::path(..., post, path = "", tags = [#override_tag], #(#proxy_attrs),*)]` 属性**挂在原样保留的 `#item` 之前**——于是「属性 + 函数项」这一段对下游来说是完整的。
## 一次操作里数据怎么变

设某条路由函数 `search`，属性里写了 `security(("master_key", []))`、`responses(...)`、`override_tag("search")`、`request_body = SearchQuery`。

解析：`security` 让 `has_security` 置真；`responses` 与 `override_tag` 被代理（`override_tag` 同时存进那个 `Option`）；`request_body = SearchQuery` 把 `SearchQuery` 这个 `syn::Type` 存进 `request_body`。

三个「拒」一个都没触发。解析完函数项，`has_security` 为真，继续。`fun_name` 是 `search`，于是 `struct_name` 是 `__path_search`。

`path_with_body` 走第一支：生成 `impl PathWithBody for __path_search`，其 `implemented()` 转发给 `<SearchQuery as routes::RequestBody>::implemented()`。最终展开里还有那个 `#[utoipa::path(post, path = "", tags = [#override_tag], ...)]` 与 `impl routes::Path for __path_search {}`。

**注意那个 `post` 与 `path = ""` 是写死的**——因为方法已经在别处声明（所以本宏拒掉方法参数），路径也已经在别处声明（所以拒掉 `path`）。**这两条写死的值对应的是「这些信息不在这里给」。**

再看一条没有 `security` 的路由：解析阶段一切正常，但 `if !has_security` 那一步返回错误——错误展开在整个函数项上。「the attribute `security` is required.」**这条强制在解析之后、生成之前。**

最后看一条只写 `request_body = X` 而没写 `no_request_body` 的路由：`request_body` 为 `Some(X)`，走第一支；`has_no_request_body` 虽然为假但**不影响**（因为 `else if` 只在 `request_body` 为 `None` 时才看）。**两条同时写时前者赢。**


第六条是「属性列表为空」：`if attr.is_empty() { return Err(attr.span().error("Attribute list cannot be empty")); }`。**空属性直接报错**，而不是生成一个没有 `security` 的路由函数——于是错误消息指向了更早、更准的原因。

第七条是「某条属性既不是括号也不是等号」（比如单独写一个 `deprecated`）：走 `else` 分支、`lookahead.error()` 返回错误。**这是 `syn` 的写法不接受这种形态时的报错。**

第八条是「`override_tag` 没写」：`override_tag` 是 `None`，而最终的展开里写成 `tags = [#override_tag]`——**展开后是 `tags = []`（空数组）**。于是「没写标签」等价于「标签为空」。

这条行为来自宏对 `Option` 的展开语义——**`quote!` 里一个 `Option` 为 `None` 时展开成空**。这与写死的 `tags` 参数配合，让「不覆盖标签」成为一个合法状态。

第九条是「`request_body(X)` 写成了带括号的形态」：走 `RequestBodyArg::parse` 那条、取出 `Content` 的 `right_hand` 存进 `request_body`。**带括号与带等号两种写法最终得到同一个状态**——因为两者都会填进 `request_body`。

这两条路径殊途同归，说明「支持两种 syntax」不等于「两种语义」。**最终生成只看 `request_body` 是不是 `Some`。**

第十条是「同一个函数名被两条路由共用」：两条都会生成 `__path_<同一个名字>`，于是**结构体名重复、编译失败**。这条约束由设计直接带来——**函数名就是路由的身份**。
## 关键取舍

- **白名单拒绝、其余代理。** 上游宏加新参数时本宏不必改；代价是「不认识的参数」会被悄悄代理过去。
- **三种拒绝各有理由、带替代品。** 错误消息信息量足；代价是每条消息都要写。
- **方法固定成 `post`、路径固定成空串。** 对应「这些信息不在这里」；代价是别的 HTTP 方法要多写一份宏。
- **强制 `security`。** 每条路由都必须声明安全语义；代价是「确实没有安全要求」时也得写点什么。
- **结构体名由函数名生成。** 改名自动同步；代价是这个名字对读者不直观。
- **`request_body` 与 `no_request_body` 是两个独立状态。** 各管一种情形；代价是同时写时由 `if` 顺序决定。
- **第三支生成空实现。** 必须显式声明；代价是缺声明会在使用处报编译错。


七条取舍的共同背景是**这个宏的职责被刻意压到最小**：它不发现路由、不分发请求、不做校验——只做「属性转手」与「名字生成」。

反过来看：若把这个宏做得更「聪明」（比如自己校验每条代理的属性、自己推断方法），它就会与下游宏的语法绑死——**上游一改，这里要跟着改**。**保持「只做搬运」是这个宏能长期存活的原因。**
## 边界与常见误解

- **`tag`/`tags` 不接受，得用 `override_tag`。** 这条拒绝带替代品。
- **`path` 与 HTTP 方法被动拒绝。** 因为它们在别处声明。
- **宏里写死的 `post` 与 `path = ""`。** 方法和路径不在这里给。
- **`security` 是强制的。** 缺了会在整个函数项上报错。
- **`request_body` 与 `no_request_body` 同时写时前者赢。** `if` 链的顺序决定。
- **三支都不成立时不生成 `PathWithBody`。** 缺少它会在使用处报编译错。
- **`request_body = Type` 的右值是真类型而不是任意表达式。** 因为要拿去生成实现。

- **空属性列表直接报错。** 不会走到「缺 security」那一步。
- **既不是括号也不是等号的属性会触发 lookahead 错误。** `syn` 的元属性只有那两种形态。
- **没写 `override_tag` 时展开成空标签数组。** `Option` 在 `quote!` 里为 `None` 就展开成空。
- **代理过去的属性一律不校验。** 写错会由下游宏报错。
- **`request_body = X` 与 `request_body(X)` 得到同一状态。** 生成只看它是不是 `Some`。
- **`override_tag` 为 `None` 时展开成空数组。** 于是「不覆盖」是个合法状态。
- **两个函数不能有同一个名字。** 结构体名由函数名生成，重名就会冲突。
- **`format_ident!` 里的大括号变量被展开成标识符。** 名字的唯一来源是函数名。
- **`Request` 的语法与语义是两件事。** 两种写法得到同一状态。
- **代理只抹平写法差异。** 语义不同的参数一律拒绝。
## 源码落点

- [三条拒绝各自的理由](/D:/opensource-repos/search/meilisearch/crates/routes-macros/src/path.rs#L21-L41)：`tag`/`tags` 的替代品提示、`path` 与 `is_method` 的「already specified」。
- [两种代理形态](/D:/opensource-repos/search/meilisearch/crates/routes-macros/src/path.rs#L42-L106)：`lookahead.peek(syn::token::Paren)` 与 `lookahead.peek(Token![=])` 两条分支、未命中的 `lookahead.error()`。
- [`request_body` 的括号再解析](/D:/opensource-repos/search/meilisearch/crates/routes-macros/src/path.rs#L47-L60)：`parse_terminated(RequestBodyArg::parse, Token![,])`、`RequestBodyArg::Content { right_hand }` 与 `request_body.replace(...)`。
- [强制 `security` 与生成名字](/D:/opensource-repos/search/meilisearch/crates/routes-macros/src/path.rs#L110-L118)：`if !has_security` 的 `item.span().error(...)`、`format_ident!("__path_{fun_name}")`。
- [三分支决定 `PathWithBody`](/D:/opensource-repos/search/meilisearch/crates/routes-macros/src/path.rs#L120-L139)：`if let Some(request_body)`、`else if has_no_request_body`、`else { quote! {} }`。
- [最终展开](/D:/opensource-repos/search/meilisearch/crates/routes-macros/src/path.rs#L141-L152)：`#[utoipa::path(post, path = "", tags = [#override_tag], #(#proxy_attrs),*)]`、`#item`、`impl routes::Path` 与 `#path_with_body`。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/routes-macros/src/path.rs`，本页所有符号的出处。
- [`quote::format_ident!` 的文档](https://docs.rs/quote/latest/quote/macro.format_ident.html)：本页只用它确认「可以把字面量与变量拼成一个新标识符」这条事实。

## 与主核 / AI 的关系

这是「过程宏做最小加工」的做法：只拒三类与别处重复的参数、其余原样代理、按函数名生成结构体、用三种生成结果逼调用方显式声明请求体。需要记住的三条边界是——`request_body` 与 `no_request_body` 同时写时前者赢、宏里方法固定为 `post` 且路径为空串、以及什么都不说就不会生成 `PathWithBody`。把第一条当「会报错」，会在一条同时写了两个参数的注解里得到一个意外的生成结果。
