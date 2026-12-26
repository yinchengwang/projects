---
project: quickwit
feature: tower-box-service-clone-and-box-layer
title: "把任意服务装进一个盒子：先给未来类型装箱、再给克隆开一个口子，然后盒子的每个方法只转发一次；以及让一个「层」也变成可克隆的"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-common/src/tower/box_service.rs
    symbols: [CloneService, BoxService, new, poll_ready, call, clone, Clone, Debug, fmt, Service, ServiceExt, map_future, BoxFuture, Box, Poll, Context, DynClone]
  - path: quickwit/quickwit-common/src/tower/box_layer.rs
    symbols: [BoxLayer, new, layer, Layer, layer_fn, Arc, BoxService, Service, Clone, Debug]
  - path: quickwit/quickwit-common/src/tower/change.rs
    symbols: [Change, Insert, Remove]
  - path: quickwit/quickwit-common/src/tower/mod.rs
    symbols: [BoxError, BoxFuture]
---

# 把任意服务装进一个盒子：先给未来类型装箱、再给克隆开一个口子，然后盒子的每个方法只转发一次；以及让一个「层」也变成可克隆的

## 先讲个场景

一条请求处理链由很多「层」叠起来——限流、超时、重试、指标……**每一层的类型都不同**。若不做处理，叠了十层的类型就是十层嵌套的泛型，**写起来极长、且「换一层」就要改签名**。

`tower` 的答案是 `BoxService`：**一个把具体类型抹掉、只保留行为的盒子**。于是「套了很多层」之后类型仍然只有一种。

而这条路上有**两个障碍**：**服务返回的未来（future）类型各不相同**、以及**盒子要被克隆**。


第二层麻烦在**「盒子自己也要能被克隆」**。而 `Clone` 这个 trait 有一个隐含要求：它要求 `Self: Sized`——于是「一个 trait 对象」本身不能直接实现 `Clone`。

第二层是站在「盒子放进链里」的角度：一条链上每个成长后都可能是一个盒子，**于是链的类型只剩一种**。

第二层麻烦在「层」本身：`Layer` 这个 trait 也有一个关联类型，而那个类型的值各层不同。
## 一句话职责

`BoxService<R, T, E>` 持一个 `Box<dyn CloneService<R, T, E>>`，实现 `Service<R>` 的两个方法（各转发一次）与 `Clone`/`Debug`。`BoxLayer` 把一个「层」包进 `Arc<dyn Layer<...>>` 并实现 `Layer` / `Clone`。`BoxFuture<T, E>` 与 `BoxError` 是两个类型别名。

## 机制是什么

### 第一个障碍：未来类型各不相同

```
pub type BoxFuture<T, E> = Pin<Box<dyn Future<Output = Result<T, E>> + Send + 'static>>;
```

**这个别名把「任何返回 `Result<T,E>` 的 `Send` 未来」统一成一个类型**——`Pin<Box<dyn ...>>` 是异步 trait 对象的标准形态。

`BoxService::new` 里有一行关键：

```
let inner = Box::new(inner.map_future(|fut| Box::pin(fut) as _));
```

**`map_future` 把服务的每个未来都套一层装箱**——于是那个具体服务的 `Future` 类型变成了 `BoxFuture<T, E>`，**这与 `CloneService` 里那条约束 `Future = BoxFuture<T, E>` 对上了**。

**「先给未来装箱、再给整个服务装箱」这个顺序是必须的**：服务的 trait 对象要求它的关联类型是具体已知的。

### 第二个障碍：trait 对象要克隆

trait 对象不能直接 `Clone`（`Clone` 要求 `Self: Sized`）。`CloneService` 用了一个专门的小库 `dyn_clone`：

```
trait CloneService<R, T, E>: Service<...> + dyn_clone::DynClone + Send + Sync + 'static {}
dyn_clone::clone_trait_object!(<R, T, E> CloneService<R, T, E>);
```

**第一行把 `DynClone` 加进 trait 的父 trait**；第二行那个宏生成 `impl Clone for Box<dyn CloneService<...>>`。

**然后 `BoxService` 自己的 `Clone` 就是转发**：

```
impl<R, T, E> Clone for BoxService<R, T, E> {
    fn clone(&self) -> Self { Self { inner: self.inner.clone() } }
}
```

<figure class="wiki-viz" data-viz="quickwit-f31-box-service-name-erasure" data-kind="flow-chart" data-title="把任意服务装进一个盒子"></figure>

<figure class="wiki-viz" data-viz="quickwit-f31-box-vs-arc" data-kind="matrix-grid" data-title="Box 与 Arc：两种可克隆的盒子"></figure>

### 一个「层」也变成可克隆的

`BoxLayer` 的实现结构类似，但用的是 `Arc<dyn Layer<...>>` 而不是 `Box`：

```
pub struct BoxLayer<S, R, T, E> {
    inner: Arc<dyn Layer<S, Service = BoxService<R, T, E>> + Send + Sync + 'static>,
}
```

**`Arc` 而不是 `Box` 的理由是「克隆要便宜」**：`BoxLayer` 的 `Clone` 只是一次引用计数加一；而 `BoxService` 的克隆要克隆里面那个服务（**那是一次真正的克隆**）。

**这条差别值得注意**：两个盒子类型同样有 `Clone`，但**一个克隆的开销是加一、一个是调服务的 `clone`**。


把这两层放在一起看，这一页的主题是**「用一层薄薄的包装换来一个统一的类型」**：`BoxService` 抹掉具体类型、`BoxLayer` 抹掉具体层。代价是两次间接寻址与一次未来的装箱。

注释里有一段待删提示，写着等上游的某个版本发布就删——**它让 `Change` 这个枚举成为一个「等上游发布就删」的临时替代品**。

这条 `BoxFuture` 还带一个静态生命周期约束——**于是它不能借用外面的数据**。这条「未来必须拥有全部数据」是 `Box` 与 `Pin` 的组合带来的。

`Change` 这个类型在注释里被标成「与上游那个同名类型相似但可克隆」——**这两条合起来说明「没有直接沿用上游、而是自己写了一个」的实现动机**。

上面那三处（`CloneService`、`BoxLayer` 的 `Arc`、`BoxFuture` 的 `Pin`）合起来就是「让类型消失但不让行为消失」的全部手段。
## 数据结构长什么样

### 三个盒子类型的「里面装什么」

| 类型 | 里面装的 | 克隆开销 |
|---|---|---|
| `BoxService` | `Box<dyn CloneService>` | 克隆里面的服务 |
| `BoxLayer` | `Arc<dyn Layer<...>>` | 引用计数加一 |
| `BoxFuture` | `Pin<Box<dyn Future>>` | 不可克隆（未来只消费一次） |

**前两个的可克隆性来源不同**：`BoxService` 靠里面服务的 `Clone`、`BoxLayer` 靠 `Arc` 的共享。**而 `BoxFuture` 根本不可克隆**——一个未来只能被轮询到完成一次。

### 两个类型别名的分工

```
pub type BoxError = Box<dyn error::Error + Send + Sync + 'static>;
pub type BoxFuture<T, E> = Pin<Box<dyn Future<Output = Result<T, E>> + Send + 'static>>;
```

**`BoxError` 是「任何错误」**——`Box<dyn Error + Send + Sync>`；**`BoxFuture` 是「任何未来」**——`Pin<Box<dyn Future>>`。两者都用了 trait 对象来擦具体类型。

**它们都标了 `Send` 与 `'static`**——于是这个盒子可以跨线程、可以长期持有。

### `Change<K, V>` 是一个带注释的替代品

```
/// A change enum similar to `tower::discover::Change` but cloneable.
// TODO: Remove when the next version of tower (0.4.14?) is released.
#[derive(Debug, Clone)]
pub enum Change<K, V> { Insert(K, V), Remove(K) }
```

**它替代的是 `tower` 里一个不可克隆的同名类型**——注释写明「tower 的版本到了之后可以删」。

**这条 `TODO` 带着一个问号的版本号**（`0.4.14?`）——写注释的人不知道确切版本。**这种「待上游修好就删」的备份代码，注释里带不确定的版本号是常见的。**


### 三个类型参数的顺序

`BoxService<R, T, E>` 里的三个字母各指：**`R` 请求类型、`T` 响应类型、`E` 错误类型**。

**这条顺序沿用了 `tower::Service<R>` 的关联类型命名**——`Request` 是那个 trait 的类型参数、`Response` 与 `Error` 是它的关联类型。**于是同一组字母在服务特征与这个盒子里指同一件事。**

**而「请求类型还在类型参数里」这件事值得注意**：服务被擦掉了具体类型，但**请求类型仍然显式**。于是同一个盒子上只能发一种请求——若想发两种，就得用两个盒子。

### 为什么 `CloneService` 是一个私有 trait

它没有 `pub` 修饰——**于是外面看不到它**。调用方只知道 `BoxService<R, T, E>` 这个类型、看不到「里面必须满足一个私有 trait」这回事。

这条「私有 trait 承载约束」的做法让公共 API 表面更干净：**用户不必知道有 `CloneService` 这么个东西**。

`BoxLayer` 的四个类型参数与 `BoxService` 相同（`S, R, T, E`），**多了一个 `S` 是内层服务的类型**——因为它要产出一个「包着 S 之外那些东西」的层。

`BoxLayer` 的 `Arc` 也标了跨线与静态约束——**于是这个层可以跨线程被共享**。

`BoxService` 的字段是私有的——**于是外面不能直接取出里面那个服务**。

`BoxLayer` 里的 `Arc` 外面有 `dyn`——**类型被擦掉的是那个层，而它的输出类型仍是具体的 `BoxService<R, T, E>`**。

`BoxService` 的类型参数 `E` 没有默认值——**于是使用时必须写全三个**。

`BoxError` 的存在让「任何错误」也有一个统一别名。
## 怎么实现的

### `new` 的三个约束

```
pub fn new<S>(inner: S) -> Self
where
    S: Service<R, Response = T, Error = E> + Clone + Send + Sync + 'static,
    S::Future: Send + 'static,
{ ... }
```

**`where` 里的四条约束加上 `S::Future: Send + 'static` 一共五条。** 其中 `Response = T` 与 `Error = E` 是「关联类型等于」的形式——**这等于说「你的服务输出必须是这个盒子声明的 T、错误必须是 E」**。

**`Clone` 那条约束让「被装进去的服务本身必须可克隆」**——因为盒子的 `Clone` 要克隆它。**若某服务不可克隆，它进不了这个盒子**。

### `poll_ready` 与 `call` 各一行

```
fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), E>> {
    self.inner.poll_ready(cx)
}
fn call(&mut self, request: R) -> BoxFuture<T, E> {
    self.inner.call(request)
}
```

**两个方法各一行转发**——`BoxService` 不改变任何语义，只是把类型擦掉。

**这条「转发」也是 `BoxService` 的全部价值所在**：它是个「透明的盒子」——外面看是一个服务，里面是另一个服务。

### `Debug` 打印的只是一个名字

```
impl<T, U, E> fmt::Debug for BoxService<T, U, E> {
    fn fmt(&self, fmt: &mut fmt::Formatter) -> fmt::Result {
        fmt.debug_struct("BoxService").finish()
    }
}
```

**它只打印 `BoxService` 这个名字、没有字段**——因为里面那个 trait 对象不要求 `Debug`。

**`BoxLayer` 的 `Debug` 也是如此**。这条「打印一个名字就够」在「类型已被擦掉」的盒子上是自然的：**被擦掉的东西也打印不出来。**


`BoxService::new` 里那个 `.map_future(|fut| Box::pin(fut) as _)` 里的 `as _`——**它让编译器把那个 `Pin<Box<...>>` 推到目标类型**。目标是什么由 `BoxService` 的字段类型决定。

`BoxLayer::new` 的签名里有 `<L>(inner_layer: L)`——**层本身的类型也是泛型 L**，只要它满足那四条约束。于是「任何层」都能被装进 `BoxLayer`。

`BoxService` 与 `BoxLayer` 的 `Debug` 都在文件末尾——**它们是「顺带实现」的、逻辑与主路径无关**。

`BoxLayer::new` 里那个 `move` 闭包捕获 `inner_layer`——**层被移进了那个 `layer_fn` 里**，于是它活得和 `BoxLayer` 一样长。
## 一次操作里数据怎么变

设某处 `BoxService::new(my_service)`。`new` 先把 `my_service` 的每个未来套一层 `Box::pin`，再整只装进 `Box<dyn CloneService>`。**此后它的类型参数只剩 `R, T, E`。**

一次 `call(req)`：转发到里面那个服务。它返回的 `BoxFuture` 就是装箱过的那个——**调用方拿到的类型里看不见它原来是什么**。

一次 `clone()`：`self.inner.clone()` 克隆里面那个服务。**于是得到第二个盒子、里头是第二个服务。** 两边独立处理请求。

若用 `BoxLayer::new(some_layer)`：构造时把那个层封进 `layer_fn` 再 `Arc::new`。调 `layer(inner)` 时，`layer_fn` 执行：`inner_layer.layer(inner_svc)` 得到外层服务、再 `BoxService::new(...)` 把它装进盒子。**于是「层」的输出统一成了 `BoxService<R, T, E>`**。

若有人 `format!("{:?}", box_service)`：打印出 `BoxService`。


第六条是「同一个盒子被 `layer` 再用一次」：`BoxLayer` 的 `layer(&self, inner)` 拿到的是 `&self`——**它可以被反复调用**（因为它只读那个 `Arc`）。于是同一个层可以套到多个内层服务上。

第七条是「一个层被两处共享」：`Arc` 的克隆共享同一份——**于是「这个层」只有一个实例，被两个地方引用**。

第八条是「一个服务的未来不可跨线程」：`new` 的 where 里要求未来是 Send 且静态——不满足就编译失败。**这条约束把「不能跨线程的未来」挡住。**

第九条是「`BoxFuture` 被 `poll_ready` 返回」：它其实就是 `Service::Future` 的关联类型——**两个方法一个返回 Poll、一个返回 `BoxFuture`**。

第十条是「`BoxService` 的 `Debug` 被格式化」：只打一个名字——**没有字段可打，因为里面那个 trait 对象不要求 Debug**。

第十一条是「同一份 `BoxLayer` 被克隆后分别套到两个服务上」：两个克隆共享同一份层（Arc），各自产出各自的 `BoxService`。

第十二条是「盒子套盒子」：一个 `BoxService` 也可以被 `BoxService::new` 再装一层——**因为 `BoxService` 自己也实现了 `Service`**。

第十三条是「`BoxService` 的 `poll_ready` 在内部未就绪时」：转发到里面的 `poll_ready`，它返回 `Pending` 时盒子也返回 `Pending`。**盒子的语义与里面那个一致。**

第十四条是「`BoxService::new` 收到一个已经装箱的服务」：那条 `as _` 把 `Pin<Box<...>>` 再推到目标类型——**多一层装箱也无碍**。

第十五条是「`BoxError` 的装箱」：把任意错误装成那个别名——**于是错误也像服务一样被擦掉类型**。
## 关键取舍

- **用 `Box` 擦类型。** 类型统一；代价是每次调用有一次间接寻址。
- **用 `Pin<Box<dyn Future>>` 统一未来类型。** 关联类型固定；代价是分配 + `Pin` 的约束。
- **先给未来装箱再装服务。** 满足 trait 对象的关联类型要求；代价是构造时多做一层包装。
- **用 `dyn_clone` 给 trait 对象加克隆。** 盒子可克隆；代价是引入一个小库。
- **`BoxLayer` 用 `Arc` 而不是 `Box`。** 克隆便宜；代价是「层」被共享（而不是各持一份）。
- **`Debug` 只打印名字。** 不要求内部可 `Debug`；代价是调试时看不出里面是谁。
- **`BoxError` 与 `BoxFuture` 都标 `Send + 'static`。** 跨线程、长期持有；代价是约束了内部类型。
- **`Change` 是上游类型的可克隆替代品。** 等上游发布即可删；代价是它带着一个不确定版本号的 TODO。


八条取舍的共同背景是**这条路径在每次请求都要经过**：装箱在构造时做一次、转发在每次请求时做。于是「构造贵一点、调用便宜一点」是合理的选择——**`Box` 的间接寻址比重新解析动态类型便宜得多**。

另外，`BoxService` 的三个类型参数里并没有「层」这个概念——**它只知道自己是一个服务**。而 `BoxLayer` 是给「层」用的——**它产出一个 `BoxService`**。
## 边界与常见误解

- **`BoxService` 的克隆会克隆里面的服务。** `BoxLayer` 的克隆只是引用计数加一。
- **`BoxFuture` 不可克隆。** 一个未来只能被消费一次。
- **`BoxService::new` 要求服务 `Clone + Send + Sync + 'static` 且未来 `Send + 'static`。** 不可克隆的服务进不来。
- **两个 `Debug` 只打印类型名。** 里面那个 trait 对象不要求 `Debug`。
- **`BoxService` 的转发不改语义。** 两个方法各一行。
- **`Change` 是临时的替代品。** 注释写明上游版本到了就删。
- **`BoxError`/`BoxFuture` 都要求 `Send + 'static`。** 不能跨线程的类型放不进去。

- **请求类型仍显式。** 同一个盒子只能发一种请求。
- **`CloneService` 是私有 trait。** 外面看不到这个约束。
- **`BoxLayer::layer` 取 `&self`。** 同一个层可套到多个内层服务上。
- **未来不是 Send 的服务进不了这个盒子。** `new` 的 where 约束。
- **`poll_ready` 返回 Poll、`call` 返回 `BoxFuture`。** 两个方法的返回类型不同。
- **`BoxService` 的 `Debug` 只打名字。** 没有字段。
- **克隆的 `BoxLayer` 共享同一份层。** Arc 引用计数。
- **`BoxService` 自己也实现 `Service`。** 于是它可以被再装进一个盒子。
- **`poll_ready` 的语义与里面那个一致。** 盒子只是转发。
- **盒子套盒子是允许的。** 因为 `BoxService` 自己也实现 `Service`。
- **`BoxService::new` 可以再包一个已装箱的服务。** 多一层装箱无碍。
- **`BoxService` 的三个类型参数没有默认值。** 用时必须写全。
- **`BoxLayer::layer` 是 `&self`。** 可以反复调。
- **`BoxError` 也带 Send 与 Sync 约束。** 与 `BoxFuture` 同款。
## 源码落点

- [`CloneService` 与 `dyn_clone`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/box_service.rs#L24-L41)：trait 的父 trait 列表（`Service`、`DynClone`、`Send`、`Sync`、`'static`）、`clone_trait_object!` 宏、全域实现。
- [`BoxService` 的字段与 `Clone`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/box_service.rs#L43-L50)：`inner: Box<dyn CloneService<R, T, E>>` 与 `Clone` 里那一行转发。
- [`new` 与 `map_future` 的装箱](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/box_service.rs#L52-L63)：五条 `where` 约束、`inner.map_future(|fut| Box::pin(fut) as _)`。
- [两个方法的转发](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/box_service.rs#L66-L77)：`poll_ready` 与 `call` 各一行。
- [只打印名字的 `Debug`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/box_service.rs#L79-L84)：`fmt.debug_struct("BoxService").finish()`。
- [`BoxLayer` 的 `Arc` 与 `layer_fn`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/box_layer.rs#L24-L45)：`inner: Arc<dyn Layer<...>>`、`layer_fn(move |inner_svc: S| ... BoxService::new(outer_layer))`。
- [`BoxLayer` 的 `Layer` 与 `Clone`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/box_layer.rs#L47-L61)：`type Service = BoxService<R, T, E>`、`self.inner.layer(inner)`、`inner: self.inner.clone()`。
- [两个类型别名](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/mod.rs#L52-L56)：`BoxError` 与 `BoxFuture<T, E>` 的完整定义。
- [`Change` 的可克隆替代品](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/change.rs#L15-L24)：注释里的「similar to tower::discover::Change but cloneable」、带问号的版本号与两个变体。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-common/src/tower/` 下的 `box_service.rs`、`box_layer.rs`、`change.rs`、`mod.rs`，本页所有符号的出处。
- [tower 的 `Service` trait](https://docs.rs/tower/latest/tower/trait.Service.html)：本页只用它确认「一个服务有 `poll_ready` 与 `call` 两个方法、并带关联的 Future 类型」这条事实。

## 与主核 / AI 的关系

这是「把不同具体类型统一成一种」的一组做法：给未来装箱、给 trait 对象加克隆、两个方法各转发一次、层用 `Arc` 让克隆便宜。需要记住的三条边界是——`BoxService` 的克隆会真的克隆内部服务、`BoxFuture` 不可克隆、两个 `Debug` 只打印名字。把第一条当成「克隆很便宜」，会在一条很热的路径上反复克隆一个带状态的盒子。
