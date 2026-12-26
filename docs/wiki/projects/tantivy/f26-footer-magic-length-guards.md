---
project: tantivy
feature: footer-magic-length-guards
title: "每个文件末尾的四字节魔数与两个长度字段：追加页脚时先计数再写，提取时先量够长再解析"
page_type: feature
schema_version: 2
refs:
  - path: src/directory/footer.rs
    symbols: [FOOTER_MAX_LEN, FOOTER_MAGIC_NUMBER, Footer, version, crc, new, append_footer, extract_footer, CrcHashU32]
  - path: src/directory/directory_lock.rs
    symbols: [Lock, filepath, is_blocking, INDEX_WRITER_LOCK, META_LOCK]

---

# 每个文件末尾的四字节魔数与两个长度字段：追加页脚时先计数再写，提取时先量够长再解析

## 先讲个场景

索引文件系统要能回答一个问题：**这个文件是不是我写的、有没有被截断或改坏。** 做法是每个文件末尾追加一段页脚，里面记版本号与正文的校验和；再在页脚之后写一个「页脚有多长」的整数和一个魔数。

读取时从文件末尾反向切：先读最后 8 字节得到长度与魔数，再用长度切出中间的页脚区段，反序列化出 `Footer`。

这件事的难点不在格式，而在**顺序**：任何一个步骤如果在「确认长度合理」之前就去分配或切片，一个伪造的长度就能让程序按几十 GB 去申请内存，或者切出越界区段。于是这段代码把四个检查排成一个从便宜到昂贵的阶梯。


这段格式的另一个约束是**它必须能被反向推导**：读取的一方拿到整个文件时，先知道的是「文件有多大」，而不是「正文有多大」，所以分界信息只能从末尾往前读。这决定了元数据必须放在最末、且长度字段必须在魔数之前。
## 一句话职责

`Footer` 记两件事：索引格式版本与正文的 CRC32。`append_footer` 把它序列化进文件末尾，并在其后追加「页脚长度」与「魔数」两个 4 字节整数。`extract_footer` 从文件反切出这两项、逐项校验，最后才反序列化页脚本身，并把「页脚之前的部分」作为 `FileSlice` 一并返回。

## 机制是什么

### 追加：先计数，再写长度

`append_footer` 的做法是：

```
let mut counting_write = CountingWriter::wrap(&mut write);
counting_write.write_all(serde_json::to_string(&self)?.as_ref())?;
let footer_payload_len = counting_write.written_bytes();
BinarySerializable::serialize(&(footer_payload_len as u32), write)?;
BinarySerializable::serialize(&FOOTER_MAGIC_NUMBER, write)?;
```

**页脚内容是 JSON 文本序列化后再写的**——不是二进制格式。这条选择让页脚可读、可用任意工具查看，代价是体积比二进制大。而 `CountingWriter` 的存在，是为了**在写完内容之后才知道它有多长**：页脚长度依赖内容，内容又必须先写出去，于是只能用一个统计写入器包一层。

写完内容后写长度、再写魔数——于是文件末端的那 8 字节固定是 `[长度 u32][魔数 u32]`。**长度在前、魔数在后**，这条顺序在提取时必须严格对应。

`FOOTER_MAGIC_NUMBER = 1337` 是一个刻意选的「不值钱」的数字：它只需要能区分「这是页脚」与「这是别的东西」，不需要抗碰撞。

<figure class="wiki-viz" data-viz="tantivy-f26-footer-four-guards" data-kind="flow-chart" data-title="提取页脚的四个检查，从便宜到昂贵"></figure>

### 提取：四个检查的阶梯

`extract_footer` 按以下顺序判断，每一步只在前一步通过后才有意义：

1. `file.len() < 4` → `UnexpectedEof`（连元数据都放不下）；
2. 从末尾切 8 字节、反序列化成 `(u32, u32)`，魔数不等于 1337 → `InvalidData`，**消息里点名了「旧版本」**并建议用新版本重建；
3. `footer_len > FOOTER_MAX_LEN` → `InvalidData`，`FOOTER_MAX_LEN = 50_000`；
4. `file.len() < footer_len + 8` → `UnexpectedEof`。

**这四步的价值在于它们的顺序。** 第 3 步先做，是因为第 4 步要用 `footer_len` 参与运算——若不先限制上限，一个 `footer_len = u32::MAX` 的伪造值会让第 4 步的加法与后面的切片都基于一个荒谬的数。先限制再使用，是处理不可信长度字段的标准顺序。

四步之后才 `serde_json::from_slice(...)` 解析页脚——**反序列化是整个流程里最贵的一步，放在最后**。

第 2 步与第 1 步都用 `UnexpectedEof` 与 `InvalidData` 两个标准错误种类：前者是「文件不够长」，后者是「内容不合规」。**错误种类本身就是给调用方的第一层分类**，不必解析消息文本。

<figure class="wiki-viz" data-viz="tantivy-f26-footer-slice-math" data-kind="state-diff" data-title="三段区间的切片算法"></figure>


三个机制串起来是「写时补长度、读时先验后取」。中间那个 `CountingWriter` 是为了让长度这个字段能晚于内容产生，而四步校验是为了让「长度」这个字段在被信任之前先被约束。**两边都在处理同一个不对称：长度依赖内容，但内容又必须在长度之前落盘。**
## 数据结构长什么样

### `Footer` 只有两个字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `version` | `Version` | 索引格式版本 |
| `crc` | `CrcHashU32`（即 `u32`） | 正文的 CRC32 |

派生的是 `Debug, Clone, PartialEq, Serialize, Deserialize`。**`PartialEq` 让两份页脚可以按值相等比较**——测试里用它验证往返。`new(crc)` 在构造时把 `version` 填成当前编译出来的版本，于是**版本号不是参数而是常量**：调用方无法写出一个「别的版本」的页脚。

`crc()` 是一个只读访问器，返回 `u32`——校验和是 `Copy` 类型，直接返回值而不是引用。

### 常量有三个

`FOOTER_MAX_LEN = 50_000`（页脚上限）、`FOOTER_MAGIC_NUMBER = 1337`（魔数）、`CrcHashU32 = u32`（类型别名，让「这是校验和」在签名里可读）。

`CrcHashU32` 这层别名在类型系统里不产生任何约束（它与 `u32` 完全等价），但它让 `crc: CrcHashU32` 比 `crc: u32` 多一句解释。**这是「用别名承载语义」的轻量做法**，代价是没有真正的类型安全。

<figure class="wiki-viz" data-viz="tantivy-f26-footer-two-locks" data-kind="matrix-grid" data-title="同目录的两把锁：一把非阻塞、一把阻塞"></figure>

### 同目录的锁：两个不同的等待策略

`directory_lock.rs` 里的 `Lock` 只有两个字段：`filepath` 与 `is_blocking`。模块定义了两把锁，**它们的 `is_blocking` 不同**：

- `INDEX_WRITER_LOCK`：`.tantivy-writer.lock`，`is_blocking: false`——拿不到立刻返回错误；
- `META_LOCK`：`.tantivy-meta.lock`，`is_blocking: true`——等到可用为止。

注释解释了为什么写者锁用非阻塞：「只应有一个进程能写索引；拿不到锁通常意味着 API 误用（建了多个写者实例），或是崩溃后残留了锁文件」。**对一个「本该永不冲突」的锁，等待是没有意义的**——冲突即错误。

而元锁用阻塞并且注释说明了理由：它保护的是「段文件被 `reload()` 打开期间不被 GC」，注释还提到「理想情况下希望用读写锁语义，但这在 Windows 上难以做到」。**「退而求其次」这件事被写在了注释里**，而不是隐藏。

注释还说明：若进程被杀而锁文件残留，「手工删除是安全的」——两处都写了这句，因为它是一个真实运维场景。


### 为什么版本号不是参数

`Footer::new(crc)` 只接受一个参数，版本取自 `crate::VERSION`。**这条设计让「写出一个与当前代码不匹配的版本号」成为不可能**——构造页脚的地方拿不到版本参数的入口。

读取侧则相反：`extract_footer` 把反序列化出的 `version` 原样交回，由调用方与 `INDEX_FORMAT_OLDEST_SUPPORTED_VERSION`、`INDEX_FORMAT_VERSION` 比对。**写入时封闭、读取时开放**，是版本字段的常规形态：写方只可能写自己的版本，读方要能接受多种版本。

字段名 `crc` 与访问器 `crc()` 同名——**Rust 允许字段与方法同名**，调用时靠有没有括号区分。这条便利让「读一个字段」不需要另起名字（比如 `get_crc`），代价是阅读时要看清那一行是字段访问还是方法调用。
## 怎么实现的

### 区间的两端都用「从末尾减」

提取时切页脚内容用的表达式是：

```
file.len() - total_footer_size .. file.len() - footer_metadata_len
```

起点是 `len - (footer_len + 8)`、终点是 `len - 8`——**两端都从文件长度反向减**，这样不需要知道正文有多长。`total_footer_size` 是 `footer_len as usize + footer_metadata_len`，其中 `footer_metadata_len` 来自 `<(u32, u32)>::SIZE_IN_BYTES`。

用 `SIZE_IN_BYTES` 而不是硬编码 8，是因为它可以从类型推导出来——**改元数据形状（比如加一个字段）时这个常数自动跟着变**。这是「用类型表达式代替字面量」的好处。

`read_bytes_slice` 与 `slice_from_end` 都是 `FileSlice` 上的方法：前者返回一个有界区段，后者从末尾切。**两个方法都不会真的把字节读进内存**，它们只做区间运算——真正的读取发生在 `read_bytes()` 与反序列化时。

<figure class="wiki-viz" data-viz="tantivy-f26-footer-counting-write" data-kind="layer-graph" data-title="CountingWriter 的两层包装与最终写出的三段"></figure>

### 字段范数序列化器：一个更小的「按字段切段」例子

同仓 `src/fieldnorm/serializer.rs` 提供了同一个思路的更小版本：`FieldNormsSerializer` 持有唯一的 `composite_write: CompositeWrite`，`serialize_field(field, data)` 先 `self.composite_write.for_field(field)` 拿到该字段的写入位置，再 `write_all(data)`；`close` 只是转发。

**「按字段分段的复合文件」在这里被压缩成三行**——因为分段的逻辑全在 `CompositeWrite` 里，序列化器只负责「把这一段的字节写进去」。`from_write` 的注释写着「just making room for the pointer to header」，说明头部指针的空间是在包装时预留下来的。

这条对照说明：`footer.rs` 处理的是「单文件末尾一段」，`fieldnorm/serializer.rs` 处理的是「单文件内多个字段段」——**同一套「先预留、再填、最后补指针」的形状，只是粒度不同**。


`extract_footer` 的最后一步读切片后立刻 `serde_json::from_slice`——**解析错误通过 `?` 直接转成 `io::Error`**（`serde_json::Error` 实现了到 `io::Error` 的转换）。于是这条函数对外只暴露一种错误类型，调用方不必区分「文件系统错」与「格式错」。
## 一次操作里数据怎么变

设正文写了 1000 字节、CRC 算出某值。`Footer::new(crc)` 把当前版本与这个 CRC 装进结构。

`append_footer(&mut file)`：`CountingWriter` 包住文件；`serde_json::to_string(&footer)` 得到比如 60 字节的 JSON 文本并写入；`written_bytes()` 返回 60；写入 `60u32` 与 `1337u32`。**最终文件末尾 8 字节是 `[60][1337]`**。

`extract_footer(file)`：`file.len()` 是 1068，不小于 4，通过检查一。`slice_from_end(8)` 拿到最后 8 字节并反序列化成 `(60, 1337)`——魔数匹配，通过检查二。`60 <= 50000`，通过检查三。`total_footer_size = 68`，`1068 >= 68`，通过检查四。

然后切 `1068 - 68 .. 1068 - 8` 即 `1000..1060`——**正好是那 60 字节 JSON**。反序列化得到 `Footer`，与写入的那份相等（靠 `PartialEq` 可断言）。返回的 `FileSlice` 是 `0..1000`，即正文。

再看三个失败路径。文件只有 3 字节：检查一即返回 `UnexpectedEof`。文件 1068 字节但魔数是 `1338`：检查二返回 `InvalidData`，消息指向旧版本。文件 1068 字节、长度字段是 `u32::MAX`：检查三先一步拦下（`> 50000`），**根本没有进入第 4 步的加法**——这正是顺序的意义。

最后看一个边界：`footer_len = 0`。三次检查全过（`0 <= 50000`、`1068 >= 8`），切出 `1060..1060` 的空区段，`serde_json::from_slice` 对空字节数组会失败——**空页脚在反序列化阶段被拒**，不是在前面的长度检查。这说明前四步只保证「切片安全」，不保证「内容合法」。


第六个场景是「正文为空」：文件只有页脚本身。假设 JSON 是 60 字节，文件总长 68。检查一的 `68 < 4` 为假、检查二魔数匹配、检查三 `60 <= 50000`、检查四 `68 >= 68` 通过。切 `0..60` 得到 JSON，返回的 `FileSlice` 是 `0..0`——**空的正文区段，但仍是合法返回值**。

第七个场景是正文被截断：原文件 1068 字节，被截成 1000 字节。检查一过、检查二读末尾 8 字节（此时读到的是正文尾巴）——反序列化出的「长度」大概率不是 60、魔数大概是别的值，于是检查二就把它拦下。**若恰好撞上有效的魔数与合理长度，则由检查四兜底**。两道独立的检查都在同一个「文件被截断」这一现实上工作。

第八个场景是版本不匹配：页脚里的 `version` 是旧版本、其余全部合法。四步检查全过、反序列化成功，`Footer` 被返回——**版本兼容性不是这个函数判断的**。它只把版本交出去，由调用方对照支持范围决定接受还是拒绝。
## 关键取舍

- **页脚用 JSON 而不是二进制。** 可读、可用任意工具看；代价是体积更大且反序列化更贵。
- **先写内容再写长度，靠统计写入器。** 长度依赖内容，只能事后补；代价是多一层包装。
- **四步校验按「便宜到昂贵」排序，长度上限在总数检查之前。** 防止伪造长度引发大分配；代价是多一次比较。
- **元数据长度用 `<(u32,u32)>::SIZE_IN_BYTES`。** 改元数据形状时常数自动跟随；代价是读代码时要推一下。
- **写者锁非阻塞、元锁阻塞。** 前者冲突即误用，后者值得等；代价是两种行为要调用方自己理解。


五条取舍都在同一条主线上：**让「不可信的数字」在被使用之前先被约束**。JSON 可读但不紧凑、上限先于运算、两端都从末尾减、以及错误种类收敛到 `io::Error`——每一处都在减少「拿到一个荒谬值就直接用它」的路径。
## 边界与常见误解

- **前四步只保证切片安全，不保证内容合法。** 空页脚会通过长度检查，在反序列化阶段才失败。
- **长度上限检查必须在总数检查之前。** 否则伪造的巨大长度会先参与加法与切片运算。
- **魔数只是为了区分，不抗碰撞。** `1337` 是刻意选的「不值钱」的数。
- **页脚是 JSON 文本。** 不是二进制结构，可被任意工具读取。
- **写者锁是非阻塞的。** 拿不到立刻返回错误，而不是等待。
- **`CrcHashU32` 只是别名，不提供类型安全。** 它与 `u32` 完全等价。

- **空正文合法。** 文件可以只有页脚，返回的正文区段长度为零。
- **版本号写入时封闭、读取时开放。** `new` 只写当前版本，读取侧由调用方做兼容性判断。
- **字段与方法可以同名。** `crc` 字段与 `crc()` 方法共存，靠是否带括号区分。
- **截断文件不一定被魔数检查拦下。** 若末尾 8 字节碰巧像合法元数据，由总长检查兜底。
- **版本兼容性不由 `extract_footer` 判断。** 它成功返回旧版本的页脚，接受与否由调用方对照支持范围决定。
- **`PartialEq` 让页脚可按值相等比较。** 测试里用它对往返结果做断言。
## 源码落点

- [页脚结构与两个访问器](/D:/opensource-repos/search/tantivy/src/directory/footer.rs#L15-L40)：`FOOTER_MAX_LEN = 50_000`、`FOOTER_MAGIC_NUMBER = 1337`、`version` 与 `crc` 两字段、`new` 里把版本填成当前版本。
- [追加的三段写入](/D:/opensource-repos/search/tantivy/src/directory/footer.rs#L42-L53)：`CountingWriter::wrap`、JSON 序列化、`written_bytes` 后写长度、最后写魔数。
- [四步校验](/D:/opensource-repos/search/tantivy/src/directory/footer.rs#L56-L97)：`len < 4`、魔数不匹配的「旧版本」消息、上线比较、`total_footer_size` 与文件长度比较。
- [区间两端都从末尾减](/D:/opensource-repos/search/tantivy/src/directory/footer.rs#L98-L104)：`len - total_footer_size .. len - footer_metadata_len` 与 `<(u32, u32)>::SIZE_IN_BYTES`。
- [两把锁的不同等待策略](/D:/opensource-repos/search/tantivy/src/directory/directory_lock.rs#L17-L60)：`Lock` 的两个字段、`INDEX_WRITER_LOCK` 的 `is_blocking: false` 与注释里的「API 误用」、`META_LOCK` 的 `is_blocking: true` 与「Windows 上难以做到读写锁」。
- [按字段切段的更小例子](/D:/opensource-repos/search/tantivy/src/fieldnorm/serializer.rs#L8-L28)：`CompositeWrite` 的 `for_field`、`from_write` 里「为头部指针预留空间」的注释。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/directory/footer.rs`、`src/directory/directory_lock.rs` 与 `src/fieldnorm/serializer.rs`，本页所有符号的出处。
- [Rust 标准库 `io::ErrorKind`](https://doc.rust-lang.org/std/io/enum.ErrorKind.html)：本页只用它确认 `UnexpectedEof` 与 `InvalidData` 两个种类的语义分工。

## 与主核 / AI 的关系

这是「给不受信的长度字段排校验顺序」的一个具体做法：魔数认出是谁、上限挡住荒谬值、总长确认装得下，最后才付出反序列化的代价。需要记住的三条边界是——前四步只管切片安全不管内容合法、上限检查必须早于任何基于该长度的运算、以及魔数不抗碰撞。把顺序搞反会在一个伪造的 4 字节长度上直接分配内存，而这类崩溃通常不留下有用的现场。
