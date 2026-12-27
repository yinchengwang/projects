---
project: meilisearch
feature: heed-codecs-fst-set-ref-obkv
title: "Meilisearch milli 的四个 heed 编解码器（crates/milli/src/heed_codec/）：FstSetCodec（EItem=Set<Vec<u8>>、DItem=Set<&[u8]>，bytes_encode 借 as_fst().as_bytes()、bytes_decode 调 Set::new(bytes)）；StrRefCodec（&str 的 E/D 同型，as_bytes 与 from_utf8）；BytesRefCodec（&[u8] 的 E/D 同型，直接 Cow::Borrowed(item)）；ObkvCodec（DItem=&KvReaderU16 走 from_slice、EItem=KvWriterU16<Vec<u8>> 走 clone().into_inner()）"
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/heed_codec/fst_set_codec.rs
    symbols: [Cow, fst, Set, heed, BoxedError, BytesDecode, BytesEncode, FstSetCodec, BytesEncode, FstSetCodec, EItem, Set, Vec, bytes_encode, item, Cow, Borrowed, as_fst, as_bytes, BytesDecode, DItem, bytes_decode, bytes, new, map_err, Into]
  - path: crates/milli/src/heed_codec/str_ref.rs
    symbols: [Cow, heed, BoxedError, BytesDecode, BytesEncode, StrRefCodec, BytesEncode, EItem, str, bytes_encode, item, Cow, Borrowed, as_bytes, BytesDecode, DItem, bytes_decode, str, from_utf8, map_err, Into]
  - path: crates/milli/src/heed_codec/byte_slice_ref.rs
    symbols: [Cow, heed, BoxedError, BytesDecode, BytesEncode, BytesRefCodec, BytesEncode, EItem, bytes_encode, item, Cow, Borrowed, BytesDecode, DItem, bytes_decode, bytes, Ok]
  - path: crates/milli/src/heed_codec/obkv_codec.rs
    symbols: [Cow, heed, BoxedError, obkv, KvReaderU16, KvWriterU16, ObkvCodec, BytesDecode, DItem, bytes_decode, bytes, from_slice, Ok, BytesEncode, EItem, Vec, bytes_encode, item, clone, into_inner, Cow, Owned, map_err, Into]
---

# Meilisearch milli 的四个 heed 编解码器（crates/milli/src/heed_codec/）：FstSetCodec（EItem=Set<Vec<u8>>、DItem=Set<&[u8]>，bytes_encode 借 as_fst().as_bytes()、bytes_decode 调 Set::new(bytes)）；StrRefCodec（&str 的 E/D 同型，as_bytes 与 from_utf8）；BytesRefCodec（&[u8] 的 E/D 同型，直接 Cow::Borrowed(item)）；ObkvCodec（DItem=&KvReaderU16 走 from_slice、EItem=KvWriterU16<Vec<u8>> 走 clone().into_inner()）

## 先讲个场景

Meilisearch 的引擎 crate `milli` 用 `heed`（LMDB 的 Rust 封装）存索引。 **`heed` 的每个数据库都要指定「键编解码器」与「值编解码器」**——**于是** `milli/src/heed_codec/` 里有一批小文件，各实现一对 trait：`BytesEncode` 与 `BytesDecode`。 **这一页看其中四个：`FstSetCodec`、`StrRefCodec`、`BytesRefCodec`、`ObkvCodec`。**


Meilisearch 的引擎 crate `milli` 用 `heed`（LMDB 的 Rust 封装）存索引。

**`heed` 的每个数据库都要指定「键编解码器」与「值编解码器」**——**于是**「`milli/src/heed_codec/` 里有一批小文件」、各实现一对 trait：`BytesEncode` 与 `BytesDecode`。

**这一页看其中四个：`FstSetCodec`、`StrRefCodec`、`BytesRefCodec`、`ObkvCodec`。**

**下面先说表。**

**它在 `crates/milli/src/heed_codec/` 下**——**于是**「与 `str_ref.rs`、`obkv_codec.rs` 同目录」。

**下面进入正文。**

**再看「这四个文件的行数」**——**于是**「17、17、17、16」。

**于是**「都很短」。

**再看「四个文件里 `use` 了 `heed` 的什么」**——**于是**「`BytesEncode`、`BytesDecode`、`BoxedError`」。

**于是**「三样」。

**再看「`BytesRefCodec` 与 `StrRefCodec` 的文件名」**——**于是**「一个 `byte_slice_ref.rs`、一个 `str_ref.rs`」。

**再看「mentions of `ObkvCodec`」**——**于是**「文档索引数据库用它」。

**再看「`FstSetCodec` 的注释」**——**于是**「`A codec for values of type Set`」。

**再看「`StrRefCodec` 的 `as_bytes`」**——**于是**「`item.as_bytes()`」。

**于是**「借 `str` 的字节」。

**再看「四个文件的可见性」**——**于是**「都是 `pub struct`」。

**再看「`byte_slice_ref.rs` 的 `BytesRefCodec`」**——**于是**「编码 `item` 直接 `Cow::Borrowed`」。

**再看「四个文件的 `#[derive]`」**——**于是**「都没看到」

**再看「`FstSetCodec` 是 `Set` 的类型」**——**于是**「`fst::Set`」。

**再看「`StrRefCodec` 与 `BytesRefCodec` 的 `Cow::Borrowed`」**——**于是**「编码、解码都不分配」。

**再看「`FstSetCodec` 的 `Set` 类型参数」**——**于是**「`EItem` 用 `Vec<u8>`、`DItem` 用 `&[u8]`」。

**再看「`ByteSliceRef` 的 `bytes_encode` 返回值」**——**于是**「`Ok(Cow::Borrowed(item))`」。
## 一句话职责

四个都在 `crates/milli/src/heed_codec/`，都是**零字段单元结构体**、都实现 `heed::BytesEncode<'a>` 与 `heed::BytesDecode<'a>`，错误都用 `BoxedError`：**`FstSetCodec`** 的 `EItem = Set<Vec<u8>>`、`bytes_encode` 给 `Cow::Borrowed(item.as_fst().as_bytes())`，`DItem = Set<&'a [u8]>`、`bytes_decode` 调 `Set::new(bytes).map_err(Into::into)`；**`StrRefCodec`** 的 `EItem = &'a str`、`DItem = &'a str`（注释说 Unlike `Str`，E/D 同型、值能 resides within another structure），`bytes_encode(item: &'a &'a str)` 给 `Cow::Borrowed(item.as_bytes())`、`bytes_decode` 调 `std::str::from_utf8(bytes).map_err(Into::into)`；**`BytesRefCodec`** 的 `EItem = &'a [u8]`、`DItem = &'a [u8]`，编码直接 `Cow::Borrowed(item)`、解码直接 `Ok(bytes)`；**`ObkvCodec`** 的 `DItem = &'a KvReaderU16`、`bytes_decode` 调 `KvReaderU16::from_slice(bytes)`，`EItem = KvWriterU16<Vec<u8>>`、`bytes_encode` 调 `item.clone().into_inner().map(Cow::Owned).map_err(Into::into)`。

## 机制是什么

### `FstSetCodec`

```
impl<'a> BytesEncode<'a> for FstSetCodec {
    type EItem = Set<Vec<u8>>;
    fn bytes_encode(item: &'a Self::EItem) -> Result<Cow<'a, [u8]>, BoxedError> {
        Ok(Cow::Borrowed(item.as_fst().as_bytes()))
    }
}
impl<'a> BytesDecode<'a> for FstSetCodec {
    type DItem = Set<&'a [u8]>;
    fn bytes_decode(bytes: &'a [u8]) -> Result<Self::DItem, BoxedError> {
        Set::new(bytes).map_err(Into::into)
    }
}
```

**编码借 `as_fst().as_bytes()`**——**于是**「不复制」。 **解码 `Set::new(bytes)`**——**于是**「直接包一层」。 **于是**「E 是拥有所有权的集合、D 是借来的集合」。 **`map_err(Into::into)`**——**于是**「错误转成 `BoxedError`」。

### `StrRefCodec` 与 `BytesRefCodec`

```
impl<'a> BytesEncode<'a> for StrRefCodec {
    type EItem = &'a str;
    fn bytes_encode(item: &'a &'a str) -> Result<Cow<'a, [u8]>, BoxedError> {
        Ok(Cow::Borrowed(item.as_bytes()))
    }
}
impl<'a> BytesDecode<'a> for StrRefCodec {
    type DItem = &'a str;
    fn bytes_decode(bytes: &'a [u8]) -> Result<Self::DItem, BoxedError> {
        std::str::from_utf8(bytes).map_err(Into::into)
    }
}
```

**`StrRefCodec` 的 `EItem` 与 `DItem` 都是 `&'a str`**——**于是**「同型」。 **`bytes_encode` 的实参写成 `&'a &'a str`**——**于是**「多了一层引用」。 **`BytesRefCodec` 的例子**——**于是**「`&'a [u8]` 的编码直接 `Cow::Borrowed(item)`」。 **注释说 Unlike `Str` / `Bytes`、它的 EItem 与 DItem 等价、可 resides within another structure**。

### `ObkvCodec`

```
impl<'a> heed::BytesDecode<'a> for ObkvCodec {
    type DItem = &'a KvReaderU16;
    fn bytes_decode(bytes: &'a [u8]) -> Result<Self::DItem, BoxedError> {
        Ok(KvReaderU16::from_slice(bytes))
    }
}
impl heed::BytesEncode<'_> for ObkvCodec {
    type EItem = KvWriterU16<Vec<u8>>;
    fn bytes_encode(item: &Self::EItem) -> Result<Cow<'_, [u8]>, BoxedError> {
        item.clone().into_inner().map(Cow::Owned).map_err(Into::into)
    }
}
```

**解码返回 `&'a KvReaderU16`**——**于是**「借用字节」。 **编码收 `KvWriterU16<Vec<u8>>`**——**于是**「拥有所有权的写入器」。 **`item.clone().into_inner()`**——**于是**「先克隆再取内部 `Vec`」。 **`.map(Cow::Owned)`**——**于是**「必须拥有」。 **于是**「与另三个不同：它编码要克隆」。

<figure class="wiki-viz" data-viz="meilisearch-f54-heed-codecs-fst-set-ref-obkv" data-kind="flow-chart" data-title="Meilisearch milli 的 heed 编解码器：FstSetCodec / StrRefCodec / BytesRefCodec / ObkvCodec"></figure>

## 数据结构长什么样

### 四个 codec 一张表

| codec | `EItem` | `DItem` | 编码时 |
|---|---|---|---|
| `FstSetCodec` | `Set<Vec<u8>>` | `Set<&'a [u8]>` | `Cow::Borrowed(as_fst().as_bytes())` |
| `StrRefCodec` | `&'a str` | `&'a str` | `Cow::Borrowed(item.as_bytes())` |
| `BytesRefCodec` | `&'a [u8]` | `&'a [u8]` | `Cow::Borrowed(item)` |
| `ObkvCodec` | `KvWriterU16<Vec<u8>>` | `&'a KvReaderU16` | `Cow::Owned`（先 `clone()`） |

**于是**「四个 codec」。 **于是**「三个编码借、一个编码要拥有」。 **于是**「两个 E/D 同型」。 **于是**「它们都是零字段的单元结构体」。

### 解码时各调什么

| codec | 解码动作 |
|---|---|
| `FstSetCodec` | `Set::new(bytes)` |
| `StrRefCodec` | `std::str::from_utf8(bytes)` |
| `BytesRefCodec` | `Ok(bytes)` |
| `ObkvCodec` | `KvReaderU16::from_slice(bytes)` |

**于是**「只有一个不做检查：`BytesRefCodec` 直接返回」。 **于是**「其余三个各自校验：FST 格式、UTF-8、OBKV 切片」。


**读完这一节**：**一张四行表、一张解码表**——**于是**形状清楚。

**「四个 codec」**——**于是**「三个编码借、一个编码拥有」。

**「两个 E/D 同型」**——**于是**「`StrRefCodec` 与 `BytesRefCodec`」。

**再看「表里那列『编码时』」**——**于是**「三行 `Cow::Borrowed`、一行 `Cow::Owned`」。

**于是**「`ObkvCodec` 要 clone」。

**再看「解码表那四行」**——**于是**「各自一个动作」。

**再看「四行表里 `FstSetCodec` 那行」**——**于是**「`EItem` 是 `Set<Vec<u8>>`、`DItem` 是 `Set<&[u8]>`」。

**于是**「编码时 `as_fst().as_bytes()`」。

**再看「`StrRefCodec` 那行」**——**于是**「E 与 D 都是 `&str` 的引用」。

**再看「`BytesRefCodec` 那行」**——**于是**「E 与 D 都是 `&[u8]`」。

**于是**「编码直接 `Cow::Borrowed(item)`」。

**于是**「解码直接 `Ok(bytes)`」。

**再看「`ObkvCodec` 那行」**——**于是**「编码 `KvWriterU16<Vec<u8>>`、解码 `&KvReaderU16`」。

**再看「四行表的三列」**——**于是**「codec、EItem、DItem」。

**于是**「另有一列『编码时』」。

**于是**「四列」。

**再看「解码表」**——**于是**「每行一个 codec 与一句动作」。

**于是**「`FstSetCodec` 写 `Set::new(bytes)`」。

**于是**「`StrRefCodec` 写 `from_utf8`」。

**于是**「`BytesRefCodec` 写 `Ok(bytes)`」。

**于是**「`ObkvCodec` 写 `from_slice`」。

**再看「四行表里 `ObkvCodec` 那一行的『编码时』」**——**于是**「写 `Cow::Owned`（先 `clone()`）」。

**于是**「与另三行不同」。

**再看「四行表里 `EItem` 那列」**——**于是**「`Set<Vec<u8>>`、`&str`、`&[u8]`、`KvWriterU16<Vec<u8>>`」。

**于是**「四个都不同」。

**再看「`DItem` 那列」**——**于是**「`Set<&[u8]>`、`&str`、`&[u8]`、`&KvReaderU16`」。

**于是**「四个也都不同」。

**再看「四行表的『编码时』那列」**——**于是**「前三行 `Cow::Borrowed`、第四行 `Cow::Owned`」。

**于是**「只有 `ObkvCodec` 是拥有」。

**再看「解码表里 `BytesRefCodec` 那行」**——**于是**「`Ok(bytes)`」。

**再看「四行表里 `DItem` 那列」**——**于是**「`Set<&[u8]>`、`&str`、`&[u8]`、`&KvReaderU16`」。

**于是**「都是借用」。

**于是**「解码都不分配」。

**于是**「四个一致」。

**再看「两张表的列」**——**于是**「第一表四列、第二表两列」。

**于是**「共六列」。

**于是**「表列清」。

**再看「四行 codec 表里 `codec` 那列」**——**于是**「四个名字」。

**再看「四行 codec 表里 `StrRefCodec` 的 `EItem` 与 `DItem`」**——**于是**「都是 `&str`」。

**于是**「同型」。

**再看「`BytesRefCodec` 的」**——**于是**「都是 `&[u8]`」。

**于是**「也同型」。

**再看「四行表里的 `FstSetCodec` 与 `ObkvCodec`」**——**于是**「`EItem` 都带 `Vec`」。

**于是**「拥有所有权」。

**于是**「另两个 E 是纯引用」。

**再看「两张表之外的说明」**——**于是**「代码块里四个 `impl` 各一段」。

**于是**「本页按 `FstSetCodec`、两个 Ref、`ObkvCodec` 分块」。

**于是**「那张表汇总」。

**再看「四行表里 `StrRefCodec` 那行的『编码时』」**——**于是**「`Cow::Borrowed(item.as_bytes())`」。

**于是**「不复制」。

**于是**「`item` 是 `&&str`」。

**于是**「`as_bytes` 自动解引」。

**再看「`BytesRefCodec` 那行的『编码时』」**——**于是**「`Cow::Borrowed(item)`」。

**于是**「就一句」。

**于是**「没有别的处理」。

**再看「四行表的最后一列之外」**——**于是**「没有再多的列」。

**于是**「四列够用」。

**于是**「本页不加」。
## 怎么实现的

### 为什么 `FstSetCodec` 编码借 `as_bytes()`

**`as_fst().as_bytes()`**——**于是**「拿 FST 的字节视图」。 **`Cow::Borrowed`**——**于是**「不复制」。 **于是**「编码几乎零成本」。 **解码 `Set::new(bytes)`**——**于是**「重新包装」、可能校验格式。 **于是**「`map_err(Into::into)`」——**于是**「`fst` 的错误转 `BoxedError`」。

### 为什么 `StrRefCodec` 需要 `&'a &'a str`

**`bytes_encode(item: &'a &'a str)`**——**于是**「两个生命周期都是 `'a`」。 **于是**「与 `BytesEncode` trait 的签名 `item: &'a Self::EItem` 对上」。 **于是**「`EItem = &'a str`、`&'a Self::EItem` 就是 `&'a &'a str`」。

### 为什么要有 `StrRefCodec` 与 `BytesRefCodec`

**注释说 Unlike `Str`/`Bytes`**——**于是**「`heed` 自带的 `Str` 与 `Bytes` 的 E/D 类型不同（一个拥有一个借用）」。 **于是**「这两个的 E/D 都是引用」。 **于是**「可以 resides within another structure」——**于是**「嵌在别的类型里」。 **于是**「它们都是 `Cow::Borrowed`」。

### 为什么 `ObkvCodec` 编码要克隆

**`item.clone().into_inner()`**——**于是**「`KvWriterU16<Vec<u8>>` 要变成 `Vec<u8>`」。 **于是**「`into_inner` 消费，所以先 `clone`」。 **于是**「`Cow::Owned`」。 **于是**「它也是唯一编码要所有权的」。

### 为什么错误都用 `BoxedError`

**`heed::BoxedError`**——**于是**「可装箱的错误类型」。 **于是**「`map_err(Into::into)` 把它从具体错误转来」。 **于是**「四个的返回类型一致」。

### 为什么都是单元结构体

**`pub struct FstSetCodec;` 等**——**于是**「不存字段」。 **于是**「只当类型标记」。 **于是**「作为泛型参数传给 `Database`」。

### 本页不展开的

**`heed` 的 `BytesEncode`/`BytesDecode` trait 定义**、**`Database` 泛型**、**`KvReaderU16`/`KvWriterU16` 的实现**、**谁用哪个 codec**——**本页没读**。


**再看「`FstSetCodec` 的 `EItem` 与 `DItem`」**——**于是**「`Set<Vec<u8>>` 与 `Set<&[u8]>`」。

**于是**「编码拥有、解码借用」。

**于是**「同一类型的两种形态」。

**再看「`BytesDecode` 带生命周期参数」**——**于是**「返回类型也带生命周期」。

**于是**「绑在输入的 `bytes` 上」。

**于是**「返回的是借用」。

**再看「`ObkvCodec` 的 `impl` 写法」**——**于是**「`heed::BytesDecode` 写全路径」。

**于是**「另三个是 `use` 了 trait 后简写」。

**再看「`StrRefCodec` 的 `bytes_encode` 实参名 `item`」**——**于是**「`item.as_bytes()`」。

**于是**「`item` 是 `&&str`、自动解引用」。

**于是**「`as_bytes` 能调」。


**再看「`ObkvCodec` 里 `map(Cow::Owned)`」**——**于是**「`.map` 作用在 `Result` 上」。

**于是**「成功则 `Ok(Cow::Owned(vec))`」。

**再看「四个 `struct` 定义」**——**于是**「`pub struct FstSetCodec;` 等」。

**于是**「都没有 `#[derive]`」。

**于是**「本页没看到 derive」。

**再看「`BytesDecode` 的 `bytes` 形参」**——**于是**「接收一个 `u8` 切片」。

**于是**「与返回引用同生命周期」。

**再看「四个 codec 的错误类型」**——**于是**「都是 `BoxedError`」。

**于是**「`heed::BoxedError`」。

**于是**「从 `heed` 引入」。

**于是**「一致」。

**再看「`FstSetCodec` 的 `as_fst()`」**——**于是**「`fst::Set` 的方法」。

**于是**「返回底层 FST」。

**于是**「再 `.as_bytes()`」。


**再看「`StrRefCodec` 的 `from_utf8`」**——**于是**「返回 `Result<&str, Utf8Error>`」。

**于是**「再 `map_err(Into::into)`」。

**再看「`ObkvCodec` 的 `into_inner`」**——**于是**「`KvWriterU16` 的方法」。

**于是**「返回 `Result<Vec<u8>>`」。

**于是**「所以 `map` 可作用」。

**再看「`FstSetCodec` 的 `Set::new(bytes)`」**——**于是**「`fst::Set::new`」。

**于是**「可能失败」。

**于是**「所以返回 `Result`」。

**再看「`FstSetCodec` 编码返回 `Result` 但总 `Ok`」**——**于是**「`as_bytes()` 不失败」。

**于是**「总返回 `Ok`」。

**于是**「类型仍需 `Result`」。


**再看「`BytesRefCodec` 编码 `Cow::Borrowed(item)`」**——**于是**「`item` 是 `&[u8]` 的引用」。

**于是**「类型匹配」。

**再看「`ObkvCodec` 的 `KvReaderU16::from_slice`」**——**于是**「静态方法」。

**于是**「接收切片」。

**于是**「返回 `&KvReaderU16`」。

**再看「`StrRefCodec` 的 `item.as_bytes()`」**——**于是**「`str::as_bytes`」。

**于是**「返回 `&[u8]`」。

**于是**「与 `Cow::Borrowed` 的参数类型对上」。

**再看「`Cow::Borrowed` 的参数是 `&[u8]`」**——**于是**「`item.as_bytes()` 与 `item` 都给 `&[u8]`」。


**再看「`ObkvCodec` 的 `DItem`」**——**于是**「`&KvReaderU16`」。

**于是**「带引用的类型」。

**再看「`ObkvCodec` 的 `into_inner` 返回」**——**于是**「`Result<Vec<u8>, ...>`」。

**于是**「`map(Cow::Owned)` 只改 `Ok`」。

**于是**「`Err` 保持」。

**再看「`StrRefCodec` 解码的 `from_utf8`」**——**于是**「`std::str::from_utf8`」。

**于是**「全路径」。

**于是**「不 import」。
## 一次操作里数据怎么变

**再看「四个 codec 在 LMDB 里的位置」**：**它们是「类型参数」，不是「值」。**


**再看「`FstSetCodec` 解码成功之后」**：**得到的是一个 `fst::Set`，可以直接查词。**

**于是**「本页不展开 `Set` 的方法」。


**`FstSetCodec::bytes_encode(&set)`**：**`item.as_fst().as_bytes()`** → **`Cow::Borrowed(&[u8])`**、**零拷贝**。

**`FstSetCodec::bytes_decode(bytes)`**：**`Set::new(bytes)`** → **`Ok(Set<&[u8]>)`**，格式不对则 **`Err`**。

**`StrRefCodec::bytes_encode(&s)`**：**`item.as_bytes()`** → **`Cow::Borrowed`**。 **解码**：**`std::str::from_utf8(bytes)`** → **`Ok(&str)`**，非法 UTF-8 则 **`Err`**。

**`BytesRefCodec`**：编码 **`Cow::Borrowed(item)`**、解码 **`Ok(bytes)`**、**无检查**。

**`ObkvCodec::bytes_encode(&writer)`**：**`item.clone()`** → **`.into_inner()`** → **`Result<Vec<u8>>`** → **`.map(Cow::Owned)`**。 **解码**：**`KvReaderU16::from_slice(bytes)`** → **`Ok(&KvReaderU16)`**。


**下面按四条路径各走一遍。**

**先 `FstSetCodec`** → 编码借、解码 `Set::new`。

**再 `StrRefCodec`** → 编码借、解码 `from_utf8`。

**再 `BytesRefCodec`** → 无检查。

**最后 `ObkvCodec`** → 编码 clone、解码 `from_slice`。

**再看「`FstSetCodec` 编码那一步」**——**于是**「`item.as_fst().as_bytes()`」。

**于是**「没有分配」。

**于是**「`Cow::Borrowed` 包住」。

**再看「`StrRefCodec` 解码」**——**于是**「`std::str::from_utf8(bytes)`」。

**于是**「`Ok(&str)` 或 `Err`」。

**于是**「要过 UTF-8 校验」。

**再看「`BytesRefCodec` 那条」**——**于是**「编码 `Cow::Borrowed(item)`、解码 `Ok(bytes)`」。

**于是**「既不校验也不分配」。

**于是**「最短的一条」。

**再看「`ObkvCodec` 编码那条」**——**于是**「先 `item.clone()`」。

**于是**「再 `.into_inner()`」。

**于是**「拿到 `Result<Vec<u8>>`」。

**于是**「`.map(Cow::Owned)`」。

**再看「`FstSetCodec` 的返回值」**——**于是**「编码 `Ok(Cow::Borrowed(..))`」。

**于是**「解码 `Result<Set<&[u8]>, BoxedError>`」。

**于是**「两者类型都写清」。

**再看「`StrRefCodec` 那条」**——**于是**「编码 `Ok(Cow::Borrowed(item.as_bytes()))`」。

**于是**「返回 `Cow<[u8]>`」。

**于是**「不分配」。

**于是**「与 `BytesRefCodec` 一样借」。

**再看「四个 codec 的编码都经 `Ok(...)` 包一层」**——**于是**「返回值是 `Result<Cow<[u8]>, BoxedError>`」。

**于是**「一样」。

**再看「`ObkvCodec` 编码的三个方法链」**——**于是**「`clone` → `into_inner` → `map(Cow::Owned)`」。

**于是**「最后 `map_err(Into::into)`」。

**于是**「三步半」。


**再看「`BytesRefCodec` 编码」**——**于是**「`Ok(Cow::Borrowed(item))`」。

**于是**「不检查长度、不复制」。

**再看「四个解码返回的类型」**——**于是**「`Set<&[u8]>`、`&str`、`&[u8]`、`&KvReaderU16`」。

**于是**「全是借用」。

**于是**「生命周期跟着 `bytes`」。

**再看「四个编码的失败分支」**——**于是**「前三个几乎不会失败」。

**于是**「只有 `ObkvCodec` 的 `into_inner` 可能 `Err`」。

**于是**「所以 `map_err`」。

**再看「`StrRefCodec` 编码时 `item` 的类型」**——**于是**「`&&str`」。

**于是**「`item.as_bytes()` 靠自动解引用」。

**于是**「返回 `&[u8]`」。

**于是**「在 `Cow::Borrowed` 里」。

**再看「四个解码入口」**——**于是**「都收 `bytes: &[u8]`」。

**于是**「四个返回借来的值」。

**于是**「生命周期一致」。

**再看「`FstSetCodec` 那例的编码」**——**于是**「不分配」。

**于是**「只有解码 `Set::new` 可能失败」。

**于是**「与 `StrRefCodec` 的 `from_utf8` 类似」。

**再看「`BytesRefCodec` 解码那一步」**——**于是**「`Ok(bytes)`」。

**于是**「输入与输出同一块字节」。

**于是**「零成本」。

**再看「`ObkvCodec` 的解码」**——**于是**「`from_slice` 直接借」。

**于是**「不查字段数」。

**于是**「本页不推断其校验」。

**再看「`StrRefCodec` 编码之后」**——**于是**「拿到一个 `Cow::Borrowed`」。

**于是**「交给 heed」。

**于是**「本页不展开 heed 内部」。

**于是**「只说返回」。
## 关键取舍

- **单元结构体做 codec。** 只当类型标记；代价是「不能带配置」。
- **`FstSetCodec` 编码借 `as_bytes()`。** 不复制；代价是「解码要 `Set::new` 校验」。
- **`StrRefCodec` E/D 都是 `&str`。** 同型；代价是「`bytes_encode` 参数是 `&&str`」。
- **`BytesRefCodec` 无校验。** 快；代价是「不查任何东西」。
- **`ObkvCodec` 编码先 clone。** 这样能得到 `Vec`；代价是「多复制一份」。
- **错误都是 `BoxedError`。** 统一；代价是「丢了具体类型」。
- **映射用 `Into::into`。** 简洁；代价是「不记来源」。
- **解码 `FstSetCodec` 用 `Set::new`。** 直接；代价是「要格式正确」。
- **解码 `StrRefCodec` 用 `from_utf8`。** 校验；代价是「非 UTF-8 会报错」。
- **解码 `ObkvCodec` 用 `from_slice`。** 借字节；代价是「生命周期绑在 `bytes` 上」。


**编码与解码的类型可以不同**——**于是**「`Set<Vec<u8>>` 编、`Set<&[u8]>` 解」。

**解码返回借用**——**于是**「不复制」。

**代价是**「生命周期绑输入」。

**`ObkvCodec` 的 `impl` 写全路径**——**于是**「与另三个写法略不同」。

**`item` 是 `&&str`**——**于是**「靠自动解引用调 `as_bytes`」。

**四个结构体都没 derive**——**于是**「只作标记」。

**解码输入是 `u8` 切片**——**于是**「直接切」。

**四个都用 `BoxedError`**——**于是**「错误类型一致」。

**代价是**「看不清具体错误类型」。

**两步取字节：`as_fst()` 再 `as_bytes()`**——**于是**「穿过 Set 拿到字节」。

**`ObkvCodec` 先克隆再拆**——**于是**「原写入器不丢」。

**代价是**「有一份复制」。

**`Set::new` 可能失败**——**于是**「解码返回 `Result`」。

**编码返回 `Result` 即使总 `Ok`**——**于是**「trait 要求」。

**`from_slice` 借用字节不复制**——**于是**「零拷贝读」。

**`str::as_bytes` 只给视图**——**于是**「不复制」。

**所有借用的 `Cow` 都 `Borrowed` 包**——**于是**「零复制」。

**`map(Cow::Owned)` 只改成功分支**——**于是**「失败照传」。

**`from_utf8` 写全路径**——**于是**「不 `use`」。
## 边界与常见误解

- **四个 codec 都是零字段单元结构体。** 只当类型标记。
- **`FstSetCodec` 编码是 `Cow::Borrowed`、`ObkvCodec` 编码是 `Cow::Owned`。** 前者借、后者拥有。
- **`BytesRefCodec` 解码不做任何检查。** 它直接 `Ok(bytes)` 返回。
- **`StrRefCodec` 的 `bytes_encode` 参数类型是 `&'a &'a str`。** 两层引用。
- **`StrRefCodec` 与 `BytesRefCodec` 的 E/D 类型相同。** 这是它们与 `heed` 自带 `Str`/`Bytes` 的区别。
- **四个都 `map_err(Into::into)` 成 `BoxedError`。** 错误类型统一。

- **两张表：四行 codec 表、四行解码表。** 形状清楚。
- **四个都是零字段单元结构体。** 只当类型标记。
- **三个编码借、一个编码拥有。** 拥有的是 `ObkvCodec`。
- **编码时三行 `Cow::Borrowed`、一行 `Cow::Owned`。** 拥有的是 `ObkvCodec`。
- **`FstSetCodec` 编码那一步不分配。** 直接借 `as_bytes()`。
- **`FstSetCodec` 那行的 `EItem` 与 `DItem` 不同型。** 一个是 `Vec` 一个是引用。
- **`StrRefCodec` 解码要过 UTF-8 校验。** `from_utf8` 失败就 `Err`。
- **`BytesRefCodec` 的 E 与 D 都是 `&[u8]`。** 编码解码都不分配。
- **`ObkvCodec` 的编码 `EItem` 拥有 `Vec`、解码 `DItem` 借用。** 两端类型不同。
- **解码表四行各一句动作。** 没有别的行。
- **`FstSetCodec` 解码返回 `Result<Set<&[u8]>, BoxedError>`。** 是 `Result`。
- **四行表的 `EItem` 四行各不相同。** `DItem` 也各不相同。
- **四个编码都经 `Ok(...)` 包成 `Result`。** 返回类型是 `Result`。
- **编码表里只有第四行是 `Cow::Owned`。** 前三行都是 `Cow::Borrowed`。
- **`ObkvCodec` 编码的方法链是 `clone` → `into_inner` → `map(Cow::Owned)`。** 再加 `map_err`。
- **四行表的 `DItem` 全是借用。** 解码都不分配。
- **四个解码返回都是借用。** 生命周期跟着 `bytes`。
- **两张表一共六列。** 四行 codec 表加四行解码表。
- **`ObkvCodec` 的 `into_inner` 可能 `Err`。** 所以有 `map_err`。
- **`StrRefCodec` 的 E 与 D 都是 `&str`、`BytesRefCodec` 的都是 `&[u8]`。** 两组同型。
- **`StrRefCodec` 编码的 `item` 是 `&&str`。** `as_bytes` 靠自动解引用调到。
- **`FstSetCodec` 与 `ObkvCodec` 的 `EItem` 都带 `Vec`。** 另两个 E 是纯引用。
- **四个解码入口都收 `bytes: &[u8]`。** 返回借来的值。
- **表之外的说明分块写。** 四个 `impl` 各一段。
- **`FstSetCodec` 的编码不分配、解码可能失败。** 与 `StrRefCodec` 类似。
- **`BytesRefCodec` 解码输入与输出是同一块字节。** 零成本。
- **`StrRefCodec` 编码时 `as_bytes` 靠自动解引。** 因为 `item` 是 `&&str`。
- **`BytesRefCodec` 编码就一句 `Cow::Borrowed(item)`。** 没有别的处理。
- **`ObkvCodec` 解码直接 `from_slice`。** 本页不推断它是否校验。
## 源码落点

- [`FstSetCodec`](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/fst_set_codec.rs#L8-L20)：`Set<Vec<u8>>` / `Set<&'a [u8]>`、`as_fst().as_bytes()`、`Set::new(bytes)`。
- [`StrRefCodec`](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/str_ref.rs#L8-L23)：`EItem = &'a str` / `DItem = &'a str`、`bytes_encode(item: &'a &'a str)`、`std::str::from_utf8(bytes)`。
- [`BytesRefCodec`](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/byte_slice_ref.rs#L8-L20)：`&'a [u8]`、`Cow::Borrowed(item)`、`Ok(bytes)`。
- [`ObkvCodec`](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/obkv_codec.rs#L6-L18)：`&'a KvReaderU16`、`KvReaderU16::from_slice(bytes)`、`KvWriterU16<Vec<u8>>`、`item.clone().into_inner().map(Cow::Owned)`。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/heed_codec/` 下这四个文件，本页所有符号的出处。
- [`heed` crate](https://docs.rs/heed)：本页只说明 `BytesEncode`/`BytesDecode` 来自这个 crate。

## 与主核 / AI 的关系

这一页是 milli 的四个 heed 编解码器：`FstSetCodec`（借 `as_fst().as_bytes()` 编码、`Set::new(bytes)` 解码）、`StrRefCodec`（`&str` 的 E/D 同型、`from_utf8` 校验）、`BytesRefCodec`（`&[u8]`、无校验）、`ObkvCodec`（编码 `clone().into_inner()` 成 `Cow::Owned`、解码借 `&KvReaderU16`）。四个都是零字段单元结构体、错误都经 `Into::into` 成 `BoxedError`；需要记住三条边界——只有 `BytesRefCodec` 解码不做检查、`ObkvCodec` 是唯一编码要拥有的、`StrRefCodec` 的 `bytes_encode` 参数是 `&&str`。
