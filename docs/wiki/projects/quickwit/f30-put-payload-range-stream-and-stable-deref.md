---
project: quickwit
feature: put-payload-range-stream-and-stable-deref
title: "上传负载只要实现「长度」与「按区间取字节流」两个方法，整包读取就自己长出来；以及把 Bytes 无拷贝交给 OwnedBytes 的那层包装为何能声明稳定解引用"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-storage/src/payload.rs
    symbols: [PutPayload, PutPayloadClone, len, range_byte_stream, byte_stream, read_all, box_clone]
  - path: quickwit/quickwit-storage/src/stable_deref_bytes.rs
    symbols: [StableDerefBytes, Bytes, StableDeref, OwnedBytes, Deref, deref, into_owned_bytes]
  - path: quickwit/quickwit-storage/src/storage_factory.rs
    symbols: [StorageFactory, backend, resolve, UnsupportedStorage, new, StorageResolverError, StorageBackend, Storage]
  - path: quickwit/quickwit-datetime/src/lib.rs
    symbols: [parse_date_time_str, parse_timestamp, parse_timestamp_float, parse_timestamp_int, DateTimeInputFormat, DateTimeOutputFormat, StrptimeParser]
---

# 上传负载只要实现「长度」与「按区间取字节流」两个方法，整包读取就自己长出来；以及把 Bytes 无拷贝交给 OwnedBytes 的那层包装为何能声明稳定解引用

## 先讲个场景

把一份数据上传到对象存储，要支持**分片上传**：大对象切成若干片，分别上传，再由服务端拼起来。于是「待上传的数据」必须能回答两个问题：

1. **总共多长**（用于规划分片）；
2. **某个字节区间的内容**（用于取第 n 片）。

只要这两个问题答得上来，其余操作——取整包字节流、把整包读进内存——都可以**由这两个问题推导出来**。写入这段接口的代码正是这么做的：三个方法里有两个带默认实现。

另一处是「零拷贝地把一种 owned bytes 类型转成另一种」：`bytes::Bytes` 与 `tantivy::directory::OwnedBytes` 是两个不同的句柄类型，但都只是「一块带长度的字节」。转换需要一个中间类型来声明「它的解引用结果在移动后仍然有效」。


第三层麻烦在**孤儿规则**。`OwnedBytes::new` 要求它的参数实现 `StableDeref`；而 `bytes::Bytes` 没有实现那个 trait（它属于另一个库）。想「直接传过去」是不允许的——**于是需要一个本仓的类型来提供这条实现。**
## 一句话职责

`PutPayload` 规定 `len()` 与 `range_byte_stream(range)` 两个必须实现的方法，并给 `byte_stream()` 与 `read_all()` 提供默认实现（前者调后者）。`StableDerefBytes(pub Bytes)` 是一个 `Deref<Target=[u8]>` 的包装，并为它 `unsafe impl StableDeref`，从而让 `into_owned_bytes` 能把 `Bytes` 无拷贝变成 `OwnedBytes`。

## 机制是什么

### 三个方法，只有一个必须真写

```
fn len(&self) -> u64;

#[async_trait]
async fn range_byte_stream(&self, range: Range<u64>) -> io::Result<ByteStream>;

async fn byte_stream(&self) -> io::Result<ByteStream> {
    let total_len = self.len();
    let range = 0..total_len;
    self.range_byte_stream(range).await
}
```

**`byte_stream` 是一行转发**——取 `0..len()` 的区间，交给那个必须实现的方法。**没有额外逻辑、没有自己的错误处理。**

`read_all` 更复杂一些：

```
let mut reader = self.range_byte_stream(range).await?.into_async_read();
let mut data: Vec<u8> = Vec::with_capacity(total_len as usize);
tokio::io::copy(&mut reader, &mut data).await?;
Ok(OwnedBytes::new(data))
```

**四步：调 `range_byte_stream` 拿流 → 转成异步读适配器 → 按 `total_len` 预分配 `Vec` → 拷贝进 `Vec` 并包成 `OwnedBytes`。**

`Vec::with_capacity(total_len as usize)` 这个**预分配是按「负载自报的长度」**——若实现方报的长度与实际流出的字节不符（多了或少了），这条预分配就白算。而 `tokio::io::copy` **不校验读到的总数是否等于 `len()`**：读少了就用短的数据、读多了会继续写进 `Vec`（它会被扩容）。

**这条「信任自报长度」是本接口的前提**：它假定 `len()` 准确。若某实现报错了长度，「读整包」与「取区间」就会不一致——而接口不做交叉校验。

<figure class="wiki-viz" data-viz="quickwit-f30-payload-three-methods" data-kind="flow-chart" data-title="只要实现两个"></figure>

### 对象安全的克隆：两个 trait 加一个装箱实现

```
pub trait PutPayloadClone {
    fn box_clone(&self) -> Box<dyn PutPayload>;
}
impl<T> PutPayloadClone for T where T: 'static + PutPayload + Clone { ... }
impl Clone for Box<dyn PutPayload> { fn clone(&self) -> Box<dyn PutPayload> { self.box_clone() } }
```

这是 Rust 里「给 trait 对象加 `Clone`」的标准做法，三个部件各自负责一件事：

- `PutPayload` 继承 `PutPayloadClone`（于是**任何实现 `PutPayload` 的类型都必须能装箱克隆**）；
- 一个覆盖全域的实现让「`PutPayload + Clone + 'static` 的类型自动获得 `box_clone`」；
- 一个 `Clone` 的装箱实现让 `Box<dyn PutPayload>` 本身可克隆。

**为什么需要克隆？** 分片上传时每一片都可能要重试，而重试需要再拿一份负载去发请求——**一个负载要被多个分片任务同时持有**，于是它必须是 `Clone`。

`impl<T> PutPayloadClone for T where T: 'static + ...` 里的 **`'static` 约束是必须的**——trait 对象默认带 `'static`，若实现不保证这一点，装箱就会失败。

### `StableDeref` 的契约与一句 SAFETY 注释

```
pub(crate) struct StableDerefBytes(pub Bytes);

impl Deref for StableDerefBytes {
    type Target = [u8];
    fn deref(&self) -> &[u8] { &self.0 }
}

unsafe impl StableDeref for StableDerefBytes {}
```

`StableDeref` 是 `stable_deref_trait` 这个库定义的标记 trait——**它没有方法，只有一条安全契约**：`Deref` 返回的引用在「拥有者移动之后」仍然有效（地址不变）。

那句 SAFETY 注释说明了这条契约为什么成立：

> 「`Bytes` stores its payload behind a stable heap pointer; moving the `Bytes` (and thus the `StableDerefBytes`) does not invalidate the slice returned by `deref`.」

**关键在于「`Bytes` 把负载存在一个稳定的堆指针后面」**：`Bytes` 本身是一个「指针 + 长度 + 引用计数」的小结构，移动它只是把小结构拷来拷去，堆上的那块数据不动。于是 `deref` 返回的 `&[u8]` 指向的地址不随移动而变。

而模块的文档也写明了这条性质的用处：「`Bytes` dereferences to a heap-allocated slice whose address does not change when the `Bytes` itself is moved, which is exactly the contract `StableDeref` requires.」


把这三条放在一起看，这一页的三个接口有一个共同策略：**把「必须做什么」压到最小，把「还能怎么做」写成默认或包装**。上传负载只要求两个方法、工厂只要求两个方法、`StableDerefBytes` 只要求一个 `deref`。

顺带一提，`read_all` 里那句 `into_async_read()` 是把一个字节流变成一个 `AsyncRead` 适配器——**于是 `tokio::io::copy` 这种只认 `AsyncRead` 的工具就能用上它**。这条适配是「流式接口」与「读取接口」之间的桥。
## 数据结构长什么样

### 一个只有两个方法的接口，与它背后的「工厂」

`storage_factory.rs` 是另一份极简接口：

```
#[async_trait]
pub trait StorageFactory: Send + Sync + 'static {
    fn backend(&self) -> StorageBackend;
    async fn resolve(&self, uri: &Uri) -> Result<Arc<dyn Storage>, StorageResolverError>;
}
```

**两个方法：报「我是哪种后端」、按 URI 建一个存储对象。** 这条设计的意图是「让调用方先问后端类型、再决定要不要解析」——于是不支持的 URI 可以在真正尝试之前被拒。

`UnsupportedStorage` 是这条接口的一个**永远失败**的实现：

```
pub struct UnsupportedStorage {
    backend: StorageBackend,
    message: &'static str,
}
```

它的 `resolve` 永远返回 `Err(StorageResolverError::UnsupportedBackend(...))`。

**这个类型的意义是「用错误实现占住一个位置」**：当某个后端没有编译进来时，注册表里仍然有一个能应答「我是这个后端、但我不能解析」的对象，而不是「注册表里没有它」。**于是调用方拿到的错误里带着那条具体的 `message`**，而不是一句笼统的「不支持」。

`message` 的类型是 `&'static str` 而不是 `String`——**于是这个结构可以被 `Clone` 而不做分配**（它派生 `Clone`）。这条选择让「占位」这件事没有任何堆分配成本。

<figure class="wiki-viz" data-viz="quickwit-f30-stable-deref-trait" data-kind="matrix-grid" data-title="移动句柄与数据不动"></figure>

### `quickwit-datetime` 只是一个 re-export 面

```
pub use date_time_format::{DateTimeInputFormat, DateTimeOutputFormat};
pub use date_time_parsing::{parse_date_time_str, parse_timestamp, parse_timestamp_float, parse_timestamp_int};
pub use java_date_time_format::StrptimeParser;
pub use tantivy::DateTime as TantivyDateTime;
```

**这个 `lib.rs` 没有一行逻辑**，全部是 `pub use`。它的作用是把三个私有模块里的公开项、以及 tantivy 的 `DateTime` 类型，统一从 crate 根部导出。

**最后那一行 `pub use tantivy::DateTime as TantivyDateTime` 值得注意**：它把 tantivy 的类型**改名**后导出——于是调用方写 `quickwit_datetime::TantivyDateTime` 就拿到了 tantivy 的那个类型，不必直接依赖 tantivy。**重命名让「这是谁家的类型」这件事在名字里可见。**


### 三个类型各自只做一件事

`PutPayload` 是「可被分片取用的负载」，`StableDerefBytes` 是「补上稳定解引用契约的包装」，`StorageFactory` 是「按 URI 建存储的工厂」。**三者都不持有复杂状态**：前两个是 trait（无字段），第三个的默认实现只持两个字段。

**这份极简的回报是「实现者只需关心自己的那一件事」**：实现一个上传负载只需想清长度与区间两个问题；实现一个工厂只需想清「我是哪种后端」与「我能不能解析这个 URI」两个问题。

代价是**接口无法表达更细的能力**：比如「这个负载支持流式顺序读吗」或「这个工厂支持列出已有对象吗」——这些都要靠类型转换或另加 trait 来表达。

`StableDerefBytes` 的字段是 `pub Bytes`——**标记为公开**，于是同 crate 内可以直接取出内部的 `Bytes`。这对一个 `pub(crate)` 的类型是合理的：**公开字段省掉一个访问器，代价是任何 crate 内代码都能改它。**
## 怎么实现的

### `into_owned_bytes` 为什么需要中间类型

```
pub(crate) fn into_owned_bytes(bytes: Bytes) -> OwnedBytes {
    OwnedBytes::new(StableDerefBytes(bytes))
}
```

**它不能直接写 `OwnedBytes::new(bytes)`**——虽然 `Bytes` 自己也满足 `Deref<Target=[u8]>`，但它**没有实现 `StableDeref`**（那是 `stable_deref_trait` 库的 trait，而 `bytes` 这个库不该依赖它）。

于是需要一个本仓的包装类型来补这个实现——**`StableDerefBytes` 的全部作用就是「加一条 `unsafe impl`」**。它的 `Deref` 实现也是一行转发。

**这就是「孤儿规则」下的一种常见绕行**：想给外来类型加一个外来 trait 的实现，只能先造一个本地类型。

### 三个稀疏的小接口的共同形状

这一页的三个文件有个共同点：**它们都只声明「做什么」，不提供「怎么做」**：

| 接口 | 必须实现 | 有默认实现 |
|---|---|---|
| `PutPayload` | `len`、`range_byte_stream` | `byte_stream`、`read_all` |
| `StorageFactory` | `backend`、`resolve` | 无 |
| `StableDerefBytes` | `deref` | 无（标记 trait） |

**第一条是「两个必须 + 两个默认」的典型：** 把可由已有方法推导出的操作写成默认实现，实现方只需要提供最小集合。**这正是「按区间取字节」比「取整包」更基础的原因**——前者不能被后者推导（除非读完整包再切，那样浪费且不支持分片）。

## 一次操作里数据怎么变

设一个负载自报长度 100 MB。分片上传要发第 3 片（区间 `2*16MiB .. 3*16MiB`）：调 `range_byte_stream(range)`，拿到一个只含那一片的 `ByteStream`。**负载没有被整体读进内存**——这是按区间接口的全部收益。

若某处需要整包：调 `byte_stream()` → 内部算出 `0..100MB` → 调 `range_byte_stream`。**同一条实现路径**，只是区间是全长。

若某处要把它读进内存：`read_all()` → 预分配 100 MB 的 `Vec` → `copy` → 包成 `OwnedBytes`。**这条路径会分配整包大小**——于是它只适用于「确实要用整包」的场合。

再看 `into_owned_bytes`：`Bytes` 从网络流收到后，直接 `into_owned_bytes(bytes)` 变成 `OwnedBytes`。**没有拷贝**——`StableDerefBytes` 只是把 `Bytes` 包了一层，`OwnedBytes::new` 内部用它解引用的方式拿到底层数据的指针。

这条「无拷贝」依赖 `StableDeref` 那条契约：`OwnedBytes` 会保存 `deref` 返回的指针，而那个指针必须在 `StableDerefBytes` 被移动后仍然有效。**若 `Bytes` 的实现改成把数据内联在结构里（小对象优化），这条契约就不成立**——那时 SAFETY 注释里的理由就错了。


第六个场景是「一次分片上传重试」：第 3 片失败了，要重发。负载是不可变的（`len` 与区间读取都不修改它），于是重试只需再调一次 `range_byte_stream(同一个区间)`。**「负载可重复读取」是这条接口的隐含前提**——若某实现读取一次后内部游标就前移了，重试会拿到空数据。

这条前提没有写在 trait 文档里。**它是从「分片上传」这个用法反推出来的要求**——而一个只想着「顺序读一遍」的实现者可能写出不满足它的代码。

第七个场景是「`read_all` 读到比自报长度少的数据」：`copy` 返回的字节数比 `total_len` 少，但代码没有检查这个数——**它直接把 `data` 包成 `OwnedBytes` 返回**。于是调用方拿到一个比预期短的对象，而且没有错误。

这条行为有两种可能的来源：负载自报长度错、或者读取过程中流被截断。**两者在返回值上都无法区分，因为代码不做那个比较**。
## 关键取舍

- **两个必须 + 两个默认。** 实现方工作最少；代价是默认实现依赖「自报长度准确」这条未校验的前提。
- **按区间取字节是基础方法。** 离职分片上传；代价是每个实现都要处理区间语义。
- **`read_all` 按自报长度预分配。** 省一次扩容；代价是长度报错时会浪费或多读。
- **用包装类型补 `StableDeref`。** 绕过孤儿规则；代价是多一层类型。
- **`PutPayloadClone` + 装箱实现给 trait 对象加克隆。** 分片可多份持有；代价是实现必须 `Clone + 'static`。
- **`UnsupportedStorage` 用错误实现占位。** 错误消息具体；代价是注册表里永远有一个「在但不可用」的条目。
- **`quickwit-datetime` 全部 re-export。** 调用方不必直接依赖 tantivy；代价是多一层命名。

## 边界与常见误解

- **`len()` 是负载自报的，接口不做交叉校验。** 报错会让 `read_all` 读多或读少。
- **`byte_stream` 与 `read_all` 都经过 `range_byte_stream`。** 只有后者必须实现。
- **`StableDerefBytes` 存在的理由是孤儿规则。** `bytes::Bytes` 不实现 `StableDeref`。
- **`StableDeref` 的契约是「移动后地址不变」。** 若 `Bytes` 改成内联存储，这条不再成立。
- **`PutPayloadClone` 的全域实现要求 `'static`。** 没有它装箱会失败。
- **`UnsupportedStorage` 的 `message` 是 `&'static str`。** 于是它可克隆且零分配。
- **`quickwit-datetime` 没有逻辑。** 它只是三个模块与 tantivy 类型的导出口。

- **负载应当可重复读取。** 分片重试会再取同一区间；这条前提没有写进文档。
- **三个类型都不持有复杂状态。** 接口极简，代价是不能表达更细的能力。
- **`read_all` 不校验读到的字节数。** 读到比自报长度少时照样成功返回。
- **孤儿规则是 `StableDerefBytes` 存在的唯一理由。** 它只为一句 `unsafe impl` 而存在。
- **`read_all` 走 `into_async_read()` 适配。** 于是只认 `AsyncRead` 的工具能用上字节流。
- **`StableDerefBytes` 的字段是公开的。** 同 crate 内可直接取内部的 `Bytes`。
- **`PutPayloadClone` 的全域实现要求 `'static` 与 `Clone`。** 缺一个就装箱失败。
- **`quickwit-datetime` 的重命名让来源可见。** `TantivyDateTime` 这个名字告诉你它来自 tantivy。
- **`UnsupportedStorage` 的 `message` 是 `'static`。** 于是它可克隆且零堆分配。
- **`StorageFactory` 的两个方法都有实际用途。** 先问后端类型，再决定要不要解析。
## 源码落点

- [两个方法加两条默认](/D:/opensource-repos/search/quickwit/quickwit/quickwit-storage/src/payload.rs#L17-L46)：`PutPayload` 的 `len` 与 `range_byte_stream`、`byte_stream` 的一行转发、`read_all` 的四步与 `Vec::with_capacity(total_len as usize)`。
- [给 trait 对象加克隆](/D:/opensource-repos/search/quickwit/quickwit/quickwit-storage/src/payload.rs#L48-L64)：`PutPayloadClone`、带 `'static` 的全域实现、`impl Clone for Box<dyn PutPayload>`。
- [那句 SAFETY 注释](/D:/opensource-repos/search/quickwit/quickwit/quickwit-storage/src/stable_deref_bytes.rs#L18-L29)：`StableDerefBytes(pub Bytes)`、`Deref` 转发、`unsafe impl StableDeref` 与「payload behind a stable heap pointer」的理由。
- [无拷贝的包装函数](/D:/opensource-repos/search/quickwit/quickwit/quickwit-storage/src/stable_deref_bytes.rs#L31-L35)：`into_owned_bytes` 与 `OwnedBytes::new(StableDerefBytes(bytes))`。
- [两个方法的工厂接口](/D:/opensource-repos/search/quickwit/quickwit/quickwit-storage/src/storage_factory.rs#L18-L28)：`StorageFactory` 的 `backend` 与 `resolve`、`Send + Sync + 'static` 三条约束。
- [永远失败的占位实现](/D:/opensource-repos/search/quickwit/quickwit/quickwit-storage/src/storage_factory.rs#L30-L57)：`UnsupportedStorage` 的 `&'static str` 消息、`resolve` 恒返回 `UnsupportedBackend`。
- [六行 re-export](/D:/opensource-repos/search/quickwit/quickwit/quickwit-datetime/src/lib.rs#L14-L22)：三个模块的导出与 `tantivy::DateTime as TantivyDateTime` 的改名。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-storage/src/payload.rs`、`stable_deref_bytes.rs`、`storage_factory.rs` 与 `quickwit-datetime/src/lib.rs`，本页所有符号的出处。
- [`StableDeref` trait 的文档](https://docs.rs/stable_deref_trait)：本页只用它确认「该 trait 是标记 trait、契约是解引用结果在拥有者移动后仍有效」这条事实。

## 与主核 / AI 的关系

这是「把接口压到最小的方法集、用包装类型补上外来的安全契约」的一组做法：上传负载只要求两个方法、整包操作由它们推导、以及那个只为一句 `unsafe impl` 存在的包装类型。需要记住的三条边界是——自报长度不被校验、`StableDeref` 的契约依赖「负载在堆上」、以及 `StableDerefBytes` 的存在全是孤儿规则所致。把第二条当成「永远成立」，会在某个改用内联存储的 `Bytes` 版本上得到一枚悬垂引用。
