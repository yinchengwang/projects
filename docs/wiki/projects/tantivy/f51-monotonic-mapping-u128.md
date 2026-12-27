---
project: tantivy
feature: monotonic-mapping-u128
title: "Tantivy 的 columnar/src/column_values/monotonic_mapping_u128.rs（37 行）：pub trait MonotonicallyMappableToU128: 'static + PartialOrd + Copy + Debug + Send + Sync，const IS_IDENTITY: bool = false，fn to_u128(self) -> u128 与 fn from_u128(val: u128) -> Self；doc 说单调映射让 u128 空间能做 PartialOrd 而无需转回原空间；u128 实现 IS_IDENTITY = true 并原样返回；Ipv6Addr 实现用 u128::from_be_bytes(ip_addr.octets()) 与 Ipv6Addr::from(val.to_be_bytes())；ip_to_u128 私有函数包住 from_be_bytes"
page_type: feature
schema_version: 2
refs:
  - path: columnar/src/column_values/monotonic_mapping_u128.rs
    symbols: [std, fmt, Debug, net, Ipv6Addr, MonotonicallyMappableToU128, static, PartialOrd, Copy, Send, Sync, IS_IDENTITY, bool, false, fn, to_u128, self, u128, from_u128, val, Self, Internally, fast, field, values, encoded, u64, Note, converting, encoded, Term, Posting, values, impl, IS_IDENTITY, true, ip_to_u128, Ipv6Addr, from_be_bytes, octets, to_be_bytes]
---

# Tantivy 的 columnar/src/column_values/monotonic_mapping_u128.rs（37 行）：pub trait MonotonicallyMappableToU128: 'static + PartialOrd + Copy + Debug + Send + Sync，const IS_IDENTITY: bool = false，fn to_u128(self) -> u128 与 fn from_u128(val: u128) -> Self；doc 说单调映射让 u128 空间能做 PartialOrd 而无需转回原空间；u128 实现 IS_IDENTITY = true 并原样返回；Ipv6Addr 实现用 u128::from_be_bytes(ip_addr.octets()) 与 Ipv6Addr::from(val.to_be_bytes())；ip_to_u128 私有函数包住 from_be_bytes

## 先讲个场景

Tantivy 的 columnar 有 128 位的值域（比如 IPv6 地址）。 **要在 `u128` 空间里直接比较这些值、又不想每次都转回原类型**——**于是**有 `MonotonicallyMappableToU128` trait。 **它定义「单调映射到 `u128`」：能转过去（`to_u128`）、能转回来（`from_u128`），并带一个 `IS_IDENTITY` 常量**。 **本页读 `columnar/src/column_values/monotonic_mapping_u128.rs`（37 行）**。


Tantivy 的 columnar 有 128 位的值域（比如 IPv6 地址）。

**要在 `u128` 空间里直接比较这些值、又不想每次都转回原类型**——**于是**「有 `MonotonicallyMappableToU128` trait」。

**它定义「单调映射到 `u128`」：能转过去（`to_u128`）、能转回来（`from_u128`），并带一个 `IS_IDENTITY` 常量**。

**本页读 `columnar/src/column_values/monotonic_mapping_u128.rs`（37 行）**。

**下面先说表。**

**它在 `columnar/src/column_values/` 下**——**于是**「与列值相关模块同目录」。

**下面进入正文。**

**再看「本文件没有 `mod tests`」**——**于是**「没有内联的测试模块，也没有 `#[test]`」。

**再看「`columnar` 是一个 workspace 成员」**——**于是**「本页只看该 crate 源码」。

**再看「`Debug` 约束的用途」**——**于是**「便于日志」——**本页只照约束说**。

**再看「这是 Tantivy 的 columnar crate」**——**于是**「不在根 crate 的 `src/`」。

**再看「`columnar` 里列值相关模块的命名」**——**于是**「`column_values`」。

**再看「`u128` 在 Rust 里是基本整型」**——**于是**「标准库自带」。

**再看「`IPV6` 与 `u128` 都是 16 字节」**——**于是**「映射不丢信息」。

**再看「两实现只写在同一个文件」**——**于是**「trait 与实现同文件」。

**再看「这个文件的行数」**——**于是**「37 行」。

**再看「`u128` 有 `PartialOrd`」**——**于是**「整型天然可比较」。

**再看「`Ipv6Addr` 有 `octets` 与 `segments`」**——**于是**「本文件用 `octets`」。

**再看「`Instant` 之类没有实现」**——**于是**「本文件只两个实现」。
## 一句话职责

- **trait**：`pub trait MonotonicallyMappableToU128: 'static + PartialOrd + Copy + Debug + Send + Sync`
- **常量**：`const IS_IDENTITY: bool = false;`（doc：`Whether conversion to and from u128 leaves values unchanged.`）
- **两个方法**：`fn to_u128(self) -> u128;` 与 `fn from_u128(val: u128) -> Self;`
- **`u128` 的实现**：`IS_IDENTITY = true`、两个方法都原样返回
- **`Ipv6Addr` 的实现**：`to_u128` 调 `ip_to_u128(self)`、`from_u128` 调 `Ipv6Addr::from(val.to_be_bytes())`
- **私有函数**：`fn ip_to_u128(ip_addr: Ipv6Addr) -> u128 { u128::from_be_bytes(ip_addr.octets()) }`

## 机制是什么

### trait 与它的约束

```
pub trait MonotonicallyMappableToU128: 'static + PartialOrd + Copy + Debug + Send + Sync {
    const IS_IDENTITY: bool = false;
    fn to_u128(self) -> u128;
    fn from_u128(val: u128) -> Self;
}
```

**super-trait 约束六个**：`'static`、`PartialOrd`、`Copy`、`Debug`、`Send`、`Sync`。 **于是**「值要能比较、能复制、能调试、能跨线程」。 **`IS_IDENTITY` 有默认值 `false`**——**于是**「实现可覆盖」。 **两个方法一个 `self` 一个 `val`**——**于是**「`to` 取所有权、`from` 给值」。

### doc 里的两处「Internally all fast field values are encoded as u64」

**`to_u128` 与 `from_u128` 的 doc 都写了**：`Internally all fast field values are encoded as u64.`。 **`from_u128` 还多一句 Note**：`To be used for converting encoded Term, Posting values.`——**于是**「它也用于编码后的 Term 与 Posting 值」。

### trait 级 doc

`Monotonic maps a value to u128 value space`、`Monotonic mapping enables PartialOrd on u128 space without conversion to original space.`——**于是**「单调映射让 `u128` 空间能做 `PartialOrd`」。 **于是**「不必转回原空间就能比较」。

### 两个实现

```
impl MonotonicallyMappableToU128 for u128 {
    const IS_IDENTITY: bool = true;
    fn to_u128(self) -> u128 { self }
    fn from_u128(val: u128) -> Self { val }
}

impl MonotonicallyMappableToU128 for Ipv6Addr {
    fn to_u128(self) -> u128 { ip_to_u128(self) }
    fn from_u128(val: u128) -> Self { Ipv6Addr::from(val.to_be_bytes()) }
}

fn ip_to_u128(ip_addr: Ipv6Addr) -> u128 { u128::from_be_bytes(ip_addr.octets()) }
```

**`u128` 的 `IS_IDENTITY = true`**——**于是**「映射是恒等」。 **`Ipv6Addr` 不覆盖 `IS_IDENTITY`**——**于是**「用默认 `false`」。 **两侧都用大端**：`from_be_bytes(octets())` 与 `to_be_bytes()`。

<figure class="wiki-viz" data-viz="tantivy-f51-monotonic-mapping-u128" data-kind="flow-chart" data-title="Tantivy 的 MonotonicallyMappableToU128：单调映射到 u128 空间再比较"></figure>

## 数据结构长什么样

**再看「`Ipv6Addr` 实现里 `to_u128` 调 `ip_to_u128(self)` 的结果」**：**就是 `u128`。**


**再看「`trait` 约束的书写顺序」**：**先是 static 生命周期约束，然后是 `PartialOrd`、`Copy`、`Debug`、`Send`、`Sync` 这五个。**


**再看「导入表里 `Debug` 是 trait、`Ipv6Addr` 是结构体」**：**一行各一个。**


**再看「`Ipv6Addr` 的 `from_u128` 用的是 `Ipv6Addr::from` 关联函数」**：**不是 `Ipv6Addr::new` 那种八段参数构造。**


**再看「`trait` 是 `pub` 的、两个实现也是在同一个文件里」**：**所以本文件对外暴露的是 trait。**


**再看「两张对照表里 `u128` 那一列的 `to_u128` 与 `from_u128`」**：**两者都写 `self` 或 `val`。**


### trait 成员

| 名字 | 形态 |
|---|---|
| `MonotonicallyMappableToU128` | `pub trait` |
| 六个约束 | `'static + PartialOrd + Copy + Debug + Send + Sync` |
| `IS_IDENTITY` | `const bool`，默认 `false` |
| `to_u128` | `fn(self) -> u128` |
| `from_u128` | `fn(val: u128) -> Self` |

**于是**「一个常量与两个方法」。 **于是**「约束六项」。

### 两个实现对照

| 项 | `impl for u128` | `impl for Ipv6Addr` |
|---|---|---|
| `IS_IDENTITY` | `true` | 不覆盖（默认 `false`） |
| `to_u128` | `self` | `ip_to_u128(self)` |
| `from_u128` | `val` | `Ipv6Addr::from(val.to_be_bytes())` |

**于是**「一个恒等、一个走字节转换」。 **于是**「`Ipv6Addr` 的 `to` 经私有函数」。

### 导入

| 来源 | 名字 |
|---|---|
| `std::fmt` | `Debug` |
| `std::net` | `Ipv6Addr` |

**于是**「只导两样」。 **于是**「`PartialOrd`、`Copy`、`Send`、`Sync` 是 prelude 的」。


**读完这一节**：**一张 trait 成员表、一张两实现对照表、一张导入表**——**于是**形状清楚。

**「一个常量、两个方法」**——**于是**「成员就这些」。

**「六个约束」**——**于是**「static 加五个」。

**再看「trait 成员表里 `IS_IDENTITY` 那行」**——**于是**「`const bool`、默认 `false`」。

**于是**「可被覆盖」。

**再看「`to_u128` 那行」**——**于是**「`fn(self) -> u128`」。

**于是**「取所有权」。

**再看「两实现对照表里 `from_u128` 那行」**——**于是**「`u128` 一侧写 `val`、`Ipv6Addr` 一侧写 `Ipv6Addr::from(val.to_be_bytes())`」。

**于是**「一边原样直通、一边做转换」。

**再看「`IS_IDENTITY` 那行」**——**于是**「`true` 与『默认 `false`』」。

**再看「导入表两行」**——**于是**「`std::fmt::Debug` 与 `std::net::Ipv6Addr`」。

**于是**「各一行」。

**再看「trait 成员表三行」**——**于是**「常量、`to_u128`、`from_u128`」。

**再看「两实现对照表第一列「项」」**——**于是**「三行：`IS_IDENTITY`、`to_u128`、`from_u128`」。

**于是**「两列实现对照」。

**于是**「一张表看完」。

**再看「trait 成员表里『六个约束』那一行」**——**于是**「static 生命周期约束加 `PartialOrd`、`Copy`、`Debug`、`Send`、`Sync`」。

**于是**「一行列出」。

**再看「导入表里没有 `PartialOrd`」**——**于是**「它是 Rust 预导入的」。

**于是**「`Copy`、`Send`、`Sync` 同理」。

**再看「三张表以外本节的正文」**——**于是**「只有『一个常量、两个方法』与『约束六项』这两句」。

**于是**「没有多余的表」。

**再看「两实现对照表里 `Ipv6Addr` 的 `IS_IDENTITY` 一栏」**——**于是**「写『不覆盖（默认 `false`）』」。

**于是**「明确区分『没写』与『写了 `false`』」。

**再看「trait 成员表里『名字』列与『形态』列」**——**于是**「`MonotonicallyMappableToU128` 是 `pub trait`」。

**于是**「其余成员也有各自形态」。

**再看「导入表里两行各带来源与名字两列」**——**于是**「`std::fmt` → `Debug`」。

**于是**「`std::net` 这一行的名字是 `Ipv6Addr`」。

**于是**「一行一行对」。

**再看「trait 成员表的『名字』列」**——**于是**「`to_u128` 与 `from_u128`」。

**于是**「两行方法」。

**再看「`Ipv6Addr` 实现里 `to_u128` 没有 `IS_IDENTITY`」**——**于是**「只覆盖了两个方法」。

**于是**「对照表里写默认值」。

**再看「`u128` 实现里三个成员都写了」**——**于是**「常量与两方法」。
## 怎么实现的

### 为什么有 `IS_IDENTITY`

**doc**：`Whether conversion to and from u128 leaves values unchanged.`——**于是**「表达『`to` 后再 `from` 是否恒等』」。 **默认 `false`**——**于是**「多数类型要真实转换」。 **`u128` 覆盖成 `true`**——**于是**「它自己就是目标域」。 **本页不推断`IS_IDENTITY` 在别处如何被分支使用**。

### 为什么 `Ipv6Addr::to_u128` 要经 `ip_to_u128`

**`ip_to_u128` 是自由函数**——**于是**「`u128::from_be_bytes(ip_addr.octets())`」。 **`octets()` 给 16 字节**——**于是**「`from_be_bytes` 吃 `[u8; 16]`」。 **于是**「转换的时候始终按大端来搬运字节」。 **于是**「`from_u128` 反过来用 `to_be_bytes()`」。

### 为什么 `from_u128` 的 Note 提 Term 与 Posting

**doc 原文**：`Note: To be used for converting encoded Term, Posting values.`——**于是**「这些编码后的值也能经它转回」。 **本页不展开 Term 与 Posting 的内部编码**。

### 为什么两处 doc 都提 fast field 是 u64

**原文重复**：`Internally all fast field values are encoded as u64.`——**于是**「内部存储用 u64」。 **于是**「本 trait 是 u128 空间的映射」。 **于是**「两者是不同层」。 **本页不解释为什么 doc 在 trait 上说 u64**。

### 为什么约束里有 `Copy`

**`to_u128(self)` 取 `self`**——**于是**「值需要可复制、以便别处还用」。 **于是**「`Copy` 在约束里」。 **于是**「`PartialOrd` 也是——要做单调比较」。

### 本页不展开的

**谁实现这个 trait 的其它类型（若有）**、**`IS_IDENTITY` 的使用位置**、**`fast field` 怎么用 u128**、**`Ipv6Addr` 的排序语义**——**本页没读**。


**再看「文件开头两行 `use`」**——**于是**「`std::fmt::Debug` 与 `std::net::Ipv6Addr`」。

**于是**「没有别的导入」。

**再看「`ip_to_u128` 的签名」**——**于是**「收 `ip_addr: Ipv6Addr`、返回 `u128`」。

**于是**「私有、不带 `pub`」。

**再看「`from_u128(val)` 在 `u128` 里怎么写的」**——**于是**「体只有 `val`」。

**于是**「返回类型是 `Self` 即 `u128`」。

**再看「`Ipv6Addr` 的 `to_u128` 里 `self` 传给了 `ip_to_u128`」**——**于是**「按值传、不是引用」。

**于是**「`Ipv6Addr` 是 `Copy`」。

**再看「`IS_IDENTITY` 的文档注释」**——**于是**「`Whether conversion to and from u128 leaves values unchanged.`」。

**于是**「说明恒等性」。

**再看「`to_u128` 的 doc」**——**于是**「只有 Converts a value to u128. 一句，然后那句 u64 提醒」。

**于是**「没有更多」。

**再看「`Ipv6Addr::from_u128` 里 `val.to_be_bytes()` 的返回类型」**——**于是**「`[u8; 16]`」。

**于是**「`Ipv6Addr::from` 能吃它」。

**再看「`u128` 的两个方法为什么不写 `val`/`self` 以外的词」**——**于是**「体就是表达式」。

**于是**「最简写法」。

**再看「`Ipv6Addr` 实现的 `from_u128` 里的 `val`」**——**于是**「`val` 是 `u128` 形参」。

**于是**「`to_be_bytes()` 是它的方法」。

**再看「`as u128` 转换没有出现」**——**于是**「`u128` 与 `Ipv6Addr` 都不是那种整型直转」。

**于是**「都走方法」。

**再看「文件里没有 `unsafe`」**——**于是**「全是安全 Rust」。

**于是**「没有手工内存操作」。

**再看「`fn from_u128(val: u128) -> Self` 里的 `val` 名」**——**于是**「不是 `self`」。

**于是**「它是关联函数、不是方法」。

**再看「`ip_to_u128` 的可见性」**——**于是**「没有 `pub` 修饰」。

**于是**「只在模块内可见」。
## 一次操作里数据怎么变

**再看「`Ipv6Addr` 的 `to_u128` 与 `from_u128` 都是在 `impl` 块里」**：**各一个 `fn`。**

**于是**「两个方法、两块实现」。


**再看「`Ipv6Addr` 的 `to_u128` 与 `from_u128` 的逆性」**：**按 `ip_to_u128` 与 `to_be_bytes` 的写法互为逆映射。**

**于是**「能来回转换、不丢信息」。


**再看「最终比较那步」**：**两个值都映射成 `u128` 后，用 `PartialOrd` 直接比较两边的大小。**

**于是**「不必回到原空间」。

**于是**「这也正是 trait 级 doc 里的说法」。


**再看「`u128` 的 `to_u128` 与 `from_u128` 两步连起来」**：**先 `to` 再 `from` 可以拿回原值。**

**于是**「与 `IS_IDENTITY = true` 一致」。



**再看「`Ipv6Addr::from(val.to_be_bytes())` 那步」**：**先从 `u128` 的 `val` 取 16 字节，再构造 IPv6 地址。**

**于是**「与 `to_u128` 互为逆」。


**再看「`Ipv6Addr` 值 `ip` 的 `to_u128` 经 `ip_to_u128`」**：**传进去的是 `self`，即按值传入。**

**于是**「函数体只有一行 `u128::from_be_bytes(...)`」。


**`u128` 值 `v`**：调 `v.to_u128()` → `self` → 仍是 `v`。

**`u128` 值 `v`**：调 `u128::from_u128(v)` → `val` → 仍是 `v`。

**`Ipv6Addr` 值 `ip`**：调 `ip.to_u128()` → `ip_to_u128(ip)` → `u128::from_be_bytes(ip.octets())` → 一个 `u128`。

**`u128` 值 `n`**：调 `Ipv6Addr::from_u128(n)` → `Ipv6Addr::from(n.to_be_bytes())` → 一个 `Ipv6Addr`。

**比较**：两个同类型的值各 `to_u128` 后，直接在 `u128` 上 `PartialOrd`。

**常量**：`<u128 as MonotonicallyMappableToU128>::IS_IDENTITY` 是 `true`；`<Ipv6Addr as …>::IS_IDENTITY` 是默认 `false`。


**下面按六步各走一遍。**

**`u128` 的 `to_u128`** → `self`。

**`u128` 的 `from_u128`** → `val`。

**`Ipv6Addr` 的 `to_u128`** → `ip_to_u128` → `from_be_bytes(octets())`。

**`Ipv6Addr` 的 `from_u128`** → `Ipv6Addr::from(to_be_bytes())`。

**比较** → 在 `u128` 上 `PartialOrd`。

**常量** → `u128` 那个 `IS_IDENTITY` 是 `true`。

**再看「`u128` 的 `to_u128` 那步」**——**于是**「直接返回 `self`」。

**于是**「不做任何转换」。

**于是**「恒等」。

**再看「`Ipv6Addr` 的 `to_u128` 那步」**——**于是**「`ip_to_u128(self)`」。

**于是**「进 `u128::from_be_bytes(ip_addr.octets())`」。

**于是**「得到 128 位整数」。

**再看「`Ipv6Addr` 的 `from_u128` 那步」**——**于是**「`val.to_be_bytes()` 得 16 字节」。

**于是**「`Ipv6Addr::from` 收这 16 字节」。

**于是**「得到一个 IPv6 地址」。

**再看「比较那步」**——**于是**「两个 `Ipv6Addr` 各 `to_u128` 后比大小」。

**于是**「不用再转回 `Ipv6Addr`」。

**于是**「这就是 trait 级的 doc 说的『without conversion to original space』」。

**再看「常量那步」**——**于是**「`IS_IDENTITY` 在 `u128` 实现里为 `true`」。

**于是**「在 `Ipv6Addr` 实现里没覆盖、为默认 `false`」。

**于是**「两者语义不同」。

**再看「`u128` 的 `from_u128` 那步」**——**于是**「`fn from_u128(val: u128) -> Self { val }`」。

**于是**「`val` 原样返回、没有任何转换」。

**于是**「没有转换逻辑」。

**再看「`Ipv6Addr` 的 `to_u128` 内两步的衔接」**——**于是**「`ip.octets()` 得 16 字节」。

**于是**「`u128::from_be_bytes` 转整数」。

**于是**「从 IPv6 到 u128」。

**再看「`u128` 的 `to_u128` 那步的 `self`」**——**于是**「`self` 就是被转换的值」。

**于是**「返回值与它相同」。

**再看「`Ipv6Addr` 的 `from_u128` 那步」**——**于是**「`Ipv6Addr::from` 是标准库的关联函数」。

**于是**「不是 `Ipv6Addr::new`」。

**再看「`ip_to_u128` 那步的 `ip_addr.octets()`」**——**于是**「`octets()` 返回 16 字节数组」。

**于是**「正好是 IPv6 的地址长度」。

**于是**「`from_be_bytes` 对 16 字节可行」。

**再看「`u128` 的 `from_u128` 那步`Self` 是什么」**——**于是**「`impl MonotonicallyMappableToU128 for u128` 里 `Self` 就是 `u128`」。

**于是**「`Ipv6Addr` 实现里 `Self` 是 `Ipv6Addr`」。

**再看「`u128` 的 `from_u128` 那步」**——**于是**「输入一个 `u128`、输出同值」。

**于是**「调用方拿到的还是它」。
## 关键取舍

- **用 trait 抽象「可单调映射到 u128」。** 别处可泛型；代价是「约束六个」。
- **`IS_IDENTITY` 默认 `false`。** 显式标出恒等；代价是「多一个常量」。
- **`to_u128(self)` 取所有权。** 配合 `Copy`；代价是「必须 `Copy`」。
- **`Ipv6Addr` 用大端。** `from_be_bytes` / `to_be_bytes`；代价是「字节序固定」。
- **抽出 `ip_to_u128` 私有函数。** `to_u128` 一行；代价是「多一个函数」。
- **`from_u128` 也用于 Term/Posting 值。** 覆盖更广；代价是「doc 里的 Note」。
- **doc 重复说 fast field 编码为 u64。** 提醒内部存储；代价是「读者要分清两层」。
- **只导 `Debug` 与 `Ipv6Addr`。** 依赖少；代价是「无」。


**给标准库 `Ipv6Addr` 实现 trait**——**于是**「不用自定义类型」。

**私有函数 `ip_to_u128`**——**于是**「只在模块内用」。

**`from_u128` 的返回类型用 `Self`**——**于是**「两边签名一致」。

**`ip_to_u128` 按值收 `Ipv6Addr`**——**于是**「`Copy` 类型、无副作用」。

**把 `IS_IDENTITY` 写成带默认值的关联常量**——**于是**「实现按需覆盖」。

**doc 简短**——**于是**「只给必要信息」。

**两个方向都显式写大端**——**于是**「不依赖平台自身的字节序」。

**方法体只写返回值、不加分号外语句**——**于是**「最短」。

**`Ipv6Addr` 不显式写 `IS_IDENTITY`**——**于是**「靠 trait 默认值」。

**没有 `as` 强转**——**于是**「`Ipv6Addr` 只能用字节转换」。

**不用 `unsafe`**——**于是**「字节转换靠标准库」。

**`from_u128` 用关联函数而不是 `Default` 之类**——**于是**「签名明确」。

**`ip_to_u128` 不导出**——**于是**「外部只能用 trait 方法」。
## 边界与常见误解
- **`Ipv6Addr` 这一侧的 `from_u128` 用 `to_be_bytes()`。** 与另一侧的 `from_be_bytes` 对称。
- **两个实现都放在同一个源文件里。** 没有把它们拆到别处。
- **只有 `u128` 与 `Ipv6Addr` 这两个实现。** 本文件里没有见到第三个。
- **`doc` 里说 `fast field` 内部编码是 `u64`。** 那属于另一层的说明。
- **`from_u128` 的 `Note` 说它也用于编码后的 `Term`、`Posting` 值。** 不只是用于 `fast field`。
- **`IS_IDENTITY` 默认 `false`，只有 `u128` 的实现覆盖成了 `true`。** 别以为所有实现都恒等。
- **`Ipv6Addr` 的转换是大端的。** `from_be_bytes` 与 `to_be_bytes` 两个方法成对出现。
- **`u128` 的两个方法都原样返回。** `to_u128(self) = self`、`from_u128(val) = val`。
- **`u128` 的两个方法原样返回。** `to_u128(self) = self`、`from_u128(val) = val`。
- **doc 说 fast field 内部编码是 u64。** 那是另一层的说明。
- **`from_u128` 的 Note 说它也用于编码后的 Term、Posting 值。** 不只是 fast field。

- **三张表：trait 成员、两实现对照、导入。** 形状清楚。
- **成员就一个常量、两个方法。** 约束六项。
- **`IS_IDENTITY` 默认 `false`，只有 `u128` 覆盖为 `true`。** 别以为都恒等。
- **`IS_IDENTITY` 是可被覆盖的常量。** 默认 `false`。
- **`u128` 的 `to_u128` 不做任何转换。** 直接返回 `self`。
- **两个实现：一个原样、一个转换。** `u128` 与 `Ipv6Addr`。
- **`Ipv6Addr` 的 `to_u128` 经 `ip_to_u128` 再进 `from_be_bytes`。** 是 128 位整数。
- **`Ipv6Addr` 的 `from_u128` 收 16 字节、返回 IPv6 地址。** 大端。
- **trait 成员表三行：常量、`to_u128`、`from_u128`。** 没有别的。
- **两实现对照表三行：常量、`to_u128`、`from_u128`。** 两列实现对照。
- **比较在 `u128` 上做。** 不用转回 `Ipv6Addr`。
- **trait 成员表六个约束一行列出。** 包括 `PartialOrd` 等。
- **`IS_IDENTITY` 两种语义：`u128` 为真、`Ipv6Addr` 为默认假。** 别混。
- **`u128` 的 `from_u128` 原样返回 `val`、没有转换逻辑。** 就是恒等。
- **`PartialOrd`、`Copy` 不在导入表里。** 是预导入的。
- **`Ipv6Addr` 到 u128 的转换分两步：取 octets 再 from_be_bytes。** 逆向同理。
- **本节正文只两句总结。** 之后就是三张表。
- **`u128` 的 `to_u128` 返回值和 `self` 相同。** 恒等。
- **`Ipv6Addr` 的 `IS_IDENTITY` 一栏是『不覆盖』。** 不是显式写 `false`。
- **`Ipv6Addr` 的 `from_u128` 用 `Ipv6Addr::from`。** 不是 `Ipv6Addr::new`。
- **trait 名字列写 `pub trait`。** 其余成员也列了形态。
- **`Ipv6Addr::octets()` 返回 16 字节数组。** `from_be_bytes` 吃得下。
- **导入表两行：`std::fmt` → `Debug`、`std::net` → `Ipv6Addr`。** 行行对应。
- **`Self` 在两个实现里分别是 `u128` 与 `Ipv6Addr`。** 由 `impl for` 决定。
- **trait 成员表的两行方法名：`to_u128`、`from_u128`。** 一个转去、一个转回。
- **`Ipv6Addr` 实现只覆盖两个方法、不覆盖 `IS_IDENTITY`。** `u128` 实现三个成员都写了。
- **`u128` 的 `from_u128` 输入输出同值。** 还是那个数。
## 源码落点

- [trait 定义与两个方法](/D:/opensource-repos/search/tantivy/columnar/src/column_values/monotonic_mapping_u128.rs#L4-L20)：`MonotonicallyMappableToU128`、约束六项、`IS_IDENTITY`、`to_u128`、`from_u128` 及 doc 里的 u64 说明。
- [`u128` 的实现](/D:/opensource-repos/search/tantivy/columnar/src/column_values/monotonic_mapping_u128.rs#L22-L30)：`IS_IDENTITY = true`、两个方法原样返回。
- [`Ipv6Addr` 的实现与 `ip_to_u128`](/D:/opensource-repos/search/tantivy/columnar/src/column_values/monotonic_mapping_u128.rs#L32-L41)：`ip_to_u128(self)`、`val.to_be_bytes()`、`u128::from_be_bytes(ip_addr.octets())`。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`columnar/src/column_values/monotonic_mapping_u128.rs`，本页所有符号的出处。
- [Tantivy 官方文档](https://docs.rs/tantivy)：本页只用它说明 Tantivy 这个项目本身。

## 与主核 / AI 的关系

这一页是 Tantivy 的 `MonotonicallyMappableToU128`：`pub trait` 带六个约束与 `IS_IDENTITY` 常量，两个方法 `to_u128` / `from_u128`；`u128` 实现恒等、`Ipv6Addr` 实现走大端字节转换（`ip_to_u128` 包住 `from_be_bytes`）。doc 说它让 `u128` 空间能做 `PartialOrd` 而无需转回原空间，并提醒内部 fast field 值是 u64。需要记住三条边界——**`IS_IDENTITY` 默认 `false`、`u128` 覆盖为 `true`**、**`Ipv6Addr` 转换是大端**、**`from_u128` 也用于编码后的 Term/Posting 值**。
