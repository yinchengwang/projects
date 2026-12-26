---
project: meilisearch
feature: roaring-bitmap-length-codecs
title: "只为了数一个长度就写三个解码器：平铺的除法、容器格式的逐个累加，以及用字节长度反推编码方式"
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/heed_codec/roaring_bitmap_length/mod.rs
    symbols: [RoaringBitmapLenCodec, BoRoaringBitmapLenCodec, CboRoaringBitmapLenCodec]
  - path: crates/milli/src/heed_codec/roaring_bitmap_length/roaring_bitmap_len_codec.rs
    symbols: [SERIAL_COOKIE_NO_RUNCONTAINER, SERIAL_COOKIE, RoaringBitmapLenCodec, deserialize_from_slice]
  - path: crates/milli/src/heed_codec/roaring_bitmap_length/bo_roaring_bitmap_len_codec.rs
    symbols: [BoRoaringBitmapLenCodec, bytes_decode, bytes_decode_owned, DItem]
  - path: crates/milli/src/heed_codec/roaring_bitmap_length/cbo_roaring_bitmap_len_codec.rs
    symbols: [CboRoaringBitmapLenCodec, bytes_decode, bytes_decode_owned]
  - path: crates/index-scheduler/src/timeouts.rs
    symbols: [CONNECT_SECONDS, BACKOFF_SECONDS, REQUEST_SECONDS]
---

# 只为了数一个长度就写三个解码器：平铺的除法、容器格式的逐个累加，以及用字节长度反推编码方式

## 先讲个场景

位图（roaring bitmap）在磁盘上按「解码器」的形态存进 LMDB。最常见的用法是把整个位图解码成结构体，再问它有多少个元素。但有一类查询只需要**数量**，不需要内容——比如「这个词命中了多少文档」。把整个位图解出来只为读一个 `len()`，代价与内容大小成正比。

于是这个目录里的三个类型只做一件事：**从字节切片里数出元素个数**，不解码内容。三种类型对应三种编码：平铺整数数组、标准容器格式、以及「两者之一」的自适应格式。


具体到这个仓，位图被存在 LMDB 的键值对里，键是词项或文档号，值是序列化后的字节。上层有几条路径只问「这个位图有多大」——用于统计、用于决定后续是否值得展开、用于在界面上显示计数。这些路径每次都要读同一段字节，于是「只数不解析」这件事被写成**独立的解码器类型**，而不是在调用处临时算。
## 一句话职责

`RoaringBitmapLenCodec` 解析标准容器格式并累加每个容器的元素数；`BoRoaringBitmapLenCodec` 对平铺的 32 位整数数组直接把字节数除以 4；`CboRoaringBitmapLenCodec` 按**字节长度的阈值**决定该调用前两者中的哪一个。三者都实现 `heed::BytesDecode` 与 `BytesDecodeOwned`，`DItem` 都是 `u64`。

## 机制是什么

### 平铺那一支：除法就是答案

`BoRoaringBitmapLenCodec::bytes_decode` 的全部实现是一行：

```
Ok((bytes.len() / mem::size_of::<u32>()) as u64)
```

**除数用 `mem::size_of::<u32>()` 而不是字面量 4**——这条写法让「每个元素四字节」这条知识与元素类型绑定，而不是与某个魔数绑定。

这一支完全不做校验：字节数不是 4 的倍数时，除法会静默截断，返回一个「看起来合理」但实际错误的数。**这条宽容来自编码端的保证**：写入时必然是 4 的倍数，所以读取时不必检查。

零字节也合法：`0 / 4 = 0`，返回 0。于是「空位图」不需要特殊分支。

<figure class="wiki-viz" data-viz="meili-f44-bitmap-len-three-shapes" data-kind="layer-graph" data-title="按字节长度分派的两支算法"></figure>

### 容器那一支：读头、逐个累加、顺带推进

`RoaringBitmapLenCodec::deserialize_from_slice` 分成四步：

1. 读 4 字节 cookie。等于 `SERIAL_COOKIE_NO_RUNCONTAINER`（12346）则继续读容器数；**等于 `SERIAL_COOKIE`（12347）就立刻报错「run containers are unsupported」**；其他值报「unknown cookie value」。
2. 校验容器数不超过 `u16::MAX + 1`。
3. 读 `size * 4` 字节的容器描述区。
4. 逐容器读「键」与「长度」，累加长度，并按长度决定跳多少字节。

第 4 步的跳跃是这段代码最精巧的地方：`if len <= 4096` 时跳 `len * 2` 字节（每个元素 2 字节的数组容器），否则跳 `1024 * 8` 字节（固定 1024 个 8 字节的位图容器）。**4096 这个界正好是位图容器的容量**（1024 个 64 位字、每个字 64 位、共 65536 位覆盖 4096 个可能值附近的范围）。

而累加用的是 `u64::from(读到的 u16) + 1`——**长度字段存的是「元素数减一」**，因为 roaring 格式里 0 长度的容器不允许出现，于是用 0 表示「1 个元素」。

注释里有一句 `// FIXME should be exported in the RoaringBitmap crate`——**这段解析本该由位图库提供，但那里没暴露，于是本地抄了一份**。这是一处明确的「上游缺能力，下游承担重复」的注释。


三个机制共享同一个前提：**数量的答案能从头部的少量字节推出来，不需要展开任何内容**。平坦格式靠「每四个字节一个值」，容器格式靠「每个容器报出自己的长度」，自适应格式靠「总长度是不是超过了头部」。三条都是算术，没有一条需要读到元素本身。

顺便一提，同仓还有一处同样「把约定放进常量」的做法：`index-scheduler` 的 `timeouts.rs` 用三个惰性静态量从环境变量读取代理的三个超时，各自带默认值。**「名字与默认值写在一起、读取只发生一次」是这个仓里反复出现的形状**。
## 数据结构长什么样

### 三个零大小类型

| 类型 | 形态 | 算法 |
|---|---|---|
| `RoaringBitmapLenCodec` | 空结构体 | 解析容器格式 |
| `BoRoaringBitmapLenCodec` | 空结构体 | 字节数除以 4 |
| `CboRoaringBitmapLenCodec` | 空结构体 | 按字节长度分派 |

三者都是**零大小类型**：没有任何字段，只在类型层面承载「用哪个算法」这条信息。这是 Rust 里给「编解码器」建模的常规做法——它不需要实例状态，只需要实现 trait。

`mod.rs` 只做两件事：声明三个子模块、把三个类型 `pub use` 出去。**模块负责组织，类型负责算法**。

<figure class="wiki-viz" data-viz="meili-f44-bitmap-len-threshold" data-kind="matrix-grid" data-title="阈值两侧的两套字节布局"></figure>


### 为什么分成三个文件

三种编码的解析逻辑差异很大：一个是纯算术、一个是格式解析、一个是分派。**各自一个文件让「改哪一套编码的读取器」这件事一眼可见**，也让每份代码都短到可以被一次读完。

代价是三个类型都要各自实现两个 trait，共六处实现体。其中四处在语义上是纯粹的转发——**Rust 里 trait 的样板代码无法自动消除**，只能靠「实现体只有一行」来降低阅读成本。

### 两个常量与一个外部常量

本目录自己声明了两个 cookie 常量 `SERIAL_COOKIE_NO_RUNCONTAINER = 12346` 与 `SERIAL_COOKIE = 12347`——它们是 roaring 格式的固定值，写成本地名是为了不依赖位图库内部的私有常量。

而分派用的 `THRESHOLD` 则是**从编码器模块导入**的：它必须与编码侧的阈值完全一致，所以不能在本目录另抄一份。**两个本地常量与一个外部导入**的对比，正好对应「格式是公开的」与「约定是本系统私有的」两类知识。

### 输出类型为什么是 `u64`

位图的元素上限是 32 位无符号整数范围（4294967296 个可能值），用 `u32` 也能装下。选 `u64` 的理由是**让「累加不溢出」这条性质在类型层面成立**：容器数最多 65536、每个容器最多 4096 个元素，乘积的理论上限是 268435456，`u32` 也够——但用 `u64` 后不必论证这一点。

代价是每个返回值多 4 字节，而这类调用通常只发生在统计路径上，代价可以忽略。

`BytesDecodeOwned` 的存在是为了「从自有字节解码」的场景：某些调用方拿到的是 `Vec<u8>` 而不只是一个借用切片。三个类型在这两个 trait 上的实现体完全相同，因为**算法只读字节、不管所有权**。这条重复是 trait 设计带来的，不是作者疏忽。
## 怎么实现的

### 分派靠字节长度，不靠标志位

`CboRoaringBitmapLenCodec::bytes_decode` 只有一条判断：

```
if bytes.len() <= THRESHOLD * mem::size_of::<u32>() {
    BoRoaringBitmapLenCodec::bytes_decode(bytes)
} else {
    RoaringBitmapLenCodec::bytes_decode(bytes)
}
```

**编码方式没有写在任何头部字段里，而是隐含在总长度里。** 这条设计省掉了一个标志字节，代价是「阈值必须被编码端与解码端严格共享」——`THRESHOLD` 从 `roaring_bitmap::cbo_roaring_bitmap_codec` 导入，**同一个常量被两处引用**，这保证了它们不会漂移。

注释写得很清楚：「不超过阈值的整数能塞进这段字节，说明用的是平铺序列化器；否则说明用的是经典格式，且头部占了阈值个整数」。**「头部占阈值个整数」这句解释了为什么阈值同时是分界线与头部尺寸**——自适应格式为了与平铺格式区分，刻意让头部足够大。

### 两个 trait 实现与一个 `map_err`

三个类型都实现了两个 trait：`BytesDecode<'_>`（借字节解码）与 `BytesDecodeOwned`（从自有字节解码）。因为都只产出一个 `u64`，两者的实现体完全一样，后者只是转发给前者。

`RoaringBitmapLenCodec` 的两处实现都用 `map_err(Into::into)` 把 `io::Result` 转成 `heed::BoxedError`——**错误类型被抹成箱装 trait 对象**，于是上层不必知道具体是 IO 错还是格式错。

`RoaringBitmapLenCodec` 的 `deserialize_from_slice` 是关联函数而不是 trait 方法，所以测试能直接调它——**把「核心逻辑」与「trait 适配」分开，让测试不必造出 trait 环境**。

<figure class="wiki-viz" data-viz="meili-f44-bitmap-len-cursor" data-kind="flow-chart" data-title="逐容器累加时的两次推进"></figure>


三个文件里最长的一份是 70 行的容器解析，另两份分别 16 行与 26 行。**长度差异本身就是信息**：解析二进制格式需要的校验与推进远多于纯算术，而分派需要的只是复用。
## 一次操作里数据怎么变

设一个标准格式的位图，两个容器：第一个键 0、长度字段 499（即 500 个元素、数组容器）；第二个键 8000、长度字段 1023（即 1024 个元素、位图容器）。

读 cookie 得 12346，继续读容器数得 2。校验 `2 <= 65536` 通过。读 8 字节描述区。`has_offsets` 为真，于是先跳过 `2 * 4 = 8` 字节的偏移表。

第一个容器：读键 0，读长度字段 499，累加 `499 + 1 = 500`；`500 <= 4096` 成立，跳 `500 * 2 = 1000` 字节。

第二个容器：读键 8000，读长度字段 1023，累加 `1023 + 1 = 1024`，总计 1524；`1024 <= 4096` 成立，跳 `1024 * 2 = 2048` 字节。

——注意这里**第二支跳跃的分支实际走的是 `len <= 4096`**，于是跳 2048 而不是 8192。**「位图容器」与「元素数超过 4096」并不是同义词**：一个位图容器最多装 4096 个元素，所以判断用的是长度而不是容器类型。这意味着**恰好 4096 个元素的位图容器会被当成数组容器处理**——从这个「只数长度」的读取器的角度看，两者跳过的字节数碰巧一致（`4096 * 2 = 8192` 与 `1024 * 8 = 8192` 相等）。**两条分支在边界上汇合，这正是这个判据能工作的原因。**

再看不支持的情形：cookie 低 16 位等于 12347（游程容器），立刻报错。**游程容器在这个读取器里完全不支持**——不是「跳过去」而是「拒绝」，因为跳过的字节数取决于游程内容，没法只读头部就算出来。

最后看自适应分派：一段 8 字节的字节切片，`THRESHOLD` 比如是 4，则 `8 <= 16` 成立，走平铺分支得 2。**一段同样的字节如果被标准格式写入，长度必然大于阈值**——这正是分派的正确性前提。


第六个场景是「容器数为零」：读 cookie 得 12346、读容器数得 0，校验通过，描述区 0 字节，逐个容器循环执行零次，累加结果 0。**空的标准格式位图也返回 0**，与平坦分支的空位图殊途同归。

第七个场景是「描述区之后的偏移表」：`has_offsets` 为真时先 `bytes.consume(size * 4)` 跳过每个容器一个 4 字节偏移量的表。这条跳过是**必须的**——不跳过去，后面的按键与长度读取就会读到偏移量而不是描述。而 `has_offsets` 变量的存在只是为了让这步无条件执行，因为它只在一种 cookie 下为真。
## 关键取舍

- **为「数长度」单独写三个解码器。** 避免整图解码；代价是三份解析逻辑要跟着编码格式演进。
- **编码方式隐含在字节长度里。** 省掉一个标志字节；代价是阈值常量必须在两处严格共享。
- **游程容器直接拒绝。** 拒绝比误算安全；代价是启用游程的索引不能被这个读取器处理。
- **长度字段按「减一」存。** 与 roaring 格式一致；代价是多一次 `+1`。
- **平坦分支不做校验。** 编码端保证 4 的倍数；代价是错误输入会静默返回错的数。


五条取舍贯穿同一个权衡：**用「读得少」换「容错差」**。平坦分支不校验、游程容器直接拒、分派依赖阈值——每一处都把成本压到最低，同时把「输入必须来自本系统的编码端」当作前提。
## 边界与常见误解

- **游程容器不受支持，且是报错而非跳过。** 因为跳过它所需的字节数依赖内容。
- **`len <= 4096` 判的是元素数，不是容器类型。** 恰好 4096 的元素会走数组分支，两边跳过的字节数碰巧相等。
- **平坦分支不校验 4 的倍数。** 非法长度会被静默截断。
- **空位图返回 0，无需特殊分支。** 零字节除以 4 得 0。
- **`THRESHOLD` 从编码器模块导入。** 同一个常量被编解码两侧共用，避免漂移。

- **空的标准格式位图返回 0。** 容器数为 0 时循环零次。
- **三份实现的样板代码无法自动消除。** 六处 trait 实现里有四处是纯转发。
- **偏移表必须跳过。** 每个容器一个 4 字节偏移量，跳过之后才是描述区。
- **`has_offsets` 在唯一支持的分支下恒为真。** 它存在只为让跳过无条件执行。
- **返回类型是 `u64` 而不是 `u32`。** 实际取值装得进 `u32`，用更宽的类型是为了免于论证溢出。
- **两个 trait 的实现体完全相同。** 算法只读字节、不关心所有权，重复来自 trait 设计。
- **三个类型都是零大小类型。** 它们不持有任何状态，只在类型层面选择算法。
## 源码落点

- [模块组织](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/roaring_bitmap_length/mod.rs#L1-L6)：三个子模块声明与三个 `pub use`。
- [容器格式解析的四步](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/roaring_bitmap_length/roaring_bitmap_len_codec.rs#L8-L50)：两个 cookie 常量、游程容器报错、`size > u16::MAX + 1` 校验、`len <= 4096` 的两支跳跃。
- [`+1` 与 `FIXME`](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/roaring_bitmap_length/roaring_bitmap_len_codec.rs#L11-L12)：`// FIXME should be exported in the RoaringBitmap crate` 与长度字段的减一存储。
- [平坦分支的除法](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/roaring_bitmap_length/bo_roaring_bitmap_len_codec.rs#L6-L10)：`bytes.len() / mem::size_of::<u32>()`。
- [按长度分派](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/roaring_bitmap_length/cbo_roaring_bitmap_len_codec.rs#L8-L20)：`THRESHOLD * mem::size_of::<u32>()` 的两侧与两条注释。
- [同仓的三个超时环境变量](/D:/opensource-repos/search/meilisearch/crates/index-scheduler/src/timeouts.rs#L1-L12)：`CONNECT_SECONDS`、`BACKOFF_SECONDS`、`REQUEST_SECONDS` 三个惰性静态量与各自的默认值。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/heed_codec/roaring_bitmap_length/` 下三个解码器与 `crates/index-scheduler/src/timeouts.rs`，本页所有符号的出处。
- [Roaring Bitmap 序列化格式说明](https://github.com/RoaringBitmap/RoaringFormatSpec)：本页只用它确认「12346 与 12347 两个 cookie 值、容器长度字段按减一存储」这些格式事实。

## 与主核 / AI 的关系

这是「只读元数据、不读内容」的一个具体做法：为三套编码各写一个只算数量的读取器，并在自适应格式上用字节长度替代标志位。需要记住的三条边界是——游程容器会直接报错而不是跳过、`len <= 4096` 判的是元素数而非容器类型、以及平坦分支不做任何校验。把第一条当成「能处理所有格式」会让启用游程的索引在统计路径上突然失败，而失败点离「谁开了游程」很远。
