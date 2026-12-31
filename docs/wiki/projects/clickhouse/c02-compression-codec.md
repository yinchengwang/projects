---
project: clickhouse
feature: compression-codec
title: 压缩块格式与可组合编解码
page_type: feature
schema_version: 2
refs:
  - path: src/Compression/ICompressionCodec.h
    symbols: [ICompressionCodec, getMethodByte, getCompressedReserveSize, readCompressedBlockSize]
  - path: src/Compression/CompressionCodecLZ4.cpp
    symbols: [CompressionCodecLZ4, CompressionCodecLZ4HC, doCompressData, doDecompressData, registerCodecLZ4]
  - path: src/Compression/CompressedReadBufferBase.cpp
    symbols: [validateChecksum, CHECKSUM_DOESNT_MATCH]
---

<figure class="wiki-viz" data-viz="clickhouse-c02-compression-codec" data-kind="flow-chart" data-title="ClickHouse 压缩块格式与可组合编解码：16 字节校验、9 字节头与 codec 链"></figure>

## 先讲个场景

### 场景一：块序列而不是整文件压缩

每次可独立解码 —— 一性质。

### 场景二：固定头 9 字节

method + 压缩长 + 原始长 —— 三段。

### 场景三：两个上限

512 MiB 与 256 MiB —— 安全边界。

### 场景四：codec 链

LZ4,LZ4HC(5) 是链不是二选一。

### 场景五：块级是最小正确粒度

在可跳读与压缩效率之间 —— 一块级。

### 场景六：状态属于流不属于 codec

createCompressionState —— 一隔离。

### 场景七：外部与本地错误分开

CANNOT_DECOMPRESS 与 CORRUPTED_DATA —— 两码。

### 场景八：读路径校验早于分配

防恶意头 —— 一顺序。

### 场景九：单 bit 错误可诊断

翻转检测 —— 一分支。

### 场景十：格式级错误码

不是黑盒 —— 一要求。

### 场景十一：codec 链可叠

通用压缩加列变换 —— 一链。

### 场景十二：压缩与否是存储格式一部分

错误码 —— 一语义。

### 场景十三：块级校验比整文件校验实用

哪块坏 —— 一好处。

### 场景十四：格式版本字节

升级不丢 —— 一做法。

### 场景十五：一个 codec 对象多流共享

状态隔离 —— 一设计。

### 场景十六：错误码决定策略

重试或隔离 —— 一区分。

## 一句话职责

把列文件切成有界压缩块，按 codec 链逐块编码/解码，并在读路径用 CityHash128 校验「磁盘上的字节就是写进去的字节」。

## 机制是什么

在 ClickHouse 里，压缩不是「把一个文件 gzip 一下」这么简单。**每一列的文件是一个压缩块序列**，每个块可以独立解码、独立校验、独立跳过。这样读取 `SELECT avg(price)` 时，`name` 列完全不需要被解压；读取 `price` 时，执行器也可以从任意一个 mark 对应的块开始，而不必从文件头解压。

块格式由 `CompressionInfo.h` 的注释定义得非常精确：

- **前 16 字节**：对块其余字节算出的 CityHash128；
- **第 17 字节**：压缩方法（`0x82` 是 LZ4/LZ4HC）；
- **接下来 4 字节**：压缩数据大小（**包含 9 字节块头**）；
- **再 4 字节**：解压后大小；
- **随后**：codec 的压缩载荷。

也就是说一个块的**固定头是 9 字节**（method byte + compressed size + uncompressed size），完整块是 `16 + 9 + payload`。头文件把这个数字写成 `constexpr uint8_t COMPRESSED_BLOCK_HEADER_SIZE = 9;`，读取器用它在分配内存前检查大小。

**为什么要有两个上限。** `DBMS_MAX_COMPRESSED_SIZE = 512 MiB` 与 `DBMS_MAX_DECOMPRESSED_SIZE = 256 MiB` 不是性能参数，而是**损坏输入的内存安全边界**。注释解释：解压大小来自块头，读取器会在解压前按这个数字分配；如果攻击者写一个「解压后 2TB」的头，哪怕载荷只有 1KB，也会让进程先尝试分配 2TB。因此块头声明值必须被上限拦截。

**第二个核心是 codec 链。** `ICompressionCodec` 的描述示例直接写了 `ZSTD(2)` 与 `LZ4,LZ4HC(5)`——后者不是「二选一」，而是**先 LZ4，再 LZ4HC(5)** 的链。链的好处是可以把「通用压缩」和「列变换」叠起来（例如 `DoubleDelta, ZSTD`），每个 codec 只负责自己的字节变换。

**第三个核心是「codec 对象可以有状态，但状态属于流」。** `CompressionState` 的注释说「One codec object serves any number of streams at once, each with its own state」，`createCompressionState()` 返回「Fresh state for one stream」。这让同一个 `ICompressionCodec` 实例可以被多个列流共享，而每个流自己的预测器（LZ4 的性能统计、Gorilla 的前值）互不串线。

**第四个核心是「压缩也要可验证」。** 读路径先 `readChecksum()` 取 16 字节，再 `validateChecksum()` 计算 CityHash128；如果不等，抛 `CHECKSUM_DOESNT_MATCH` 并给出「最可能是硬件故障」的诊断。**压缩不是黑盒优化，它是存储格式的一部分，因此必须有格式级错误码。**

## 怎么实现的

**`ICompressionCodec` 是一组「块级」的纯虚钩子，不是文件级接口。**

```cpp
class ICompressionCodec : private boost::noncopyable
{
public:
    virtual uint8_t getMethodByte() const = 0;
    virtual ASTPtr getCodecDescription() const = 0;
    virtual UInt32 compress(const char * source, UInt32 source_size, char * dest, CompressionState * state);
    UInt32 decompress(const char * source, UInt32 source_size, char * dest) const;
    virtual CompressionStatePtr createCompressionState() const { return nullptr; }
};
```

几个细节值得注意：

- `getMethodByte()` 是**写进文件头的稳定标识**，不是 C++ 类型名。换一个类名不能改变旧文件的读法；
- `compress()` 是 virtual，允许 codec 自己维护 state；`decompress()` 非 virtual，因为公共层要统一读头、校验大小、分配输出；
- `tryGetCompressedSize()` 返回 `std::optional<UInt32>`——有些 codec 能 O(1) 算出大小，有些不能，调用方不必为「不能预知」再写一个接口；
- `getCompressedReserveSize()` 默认是 `header + maxCompressedDataSize`，而 `getAdditionalSizeAtTheEndOfBuffer()` 处理 LZ4 这类「缓冲区尾部需要额外字节」的 codec。

**LZ4 实现把「快」与「压得小」分成两个类。** `CompressionCodecLZ4` 的 `getDescription()` 返回「Extremely fast; good compression; balanced speed and efficiency.」，`doCompressData` 直接调 `LZ4_compress_default(source, dest, source_size, LZ4_COMPRESSBOUND(source_size))`；`CompressionCodecLZ4HC : public CompressionCodecLZ4` 则额外持有 `const int level`，`doCompressData` 调 `LZ4_compress_HC(..., level)`。

**解压是同一个格式。** LZ4 与 LZ4HC 写出的块格式相同，因此 `CompressionCodecLZ4HC` 只覆盖压缩、不覆盖解压——继承 LZ4 的 `doDecompressData` 即可。这是「兼容格式 → 复用解压」的一个小但重要的取舍：**读性能相同，写时才选择质量等级。**

**工厂注册把 method byte 与描述绑定。** `registerCodecLZ4(CompressionCodecFactory & factory)` 与 `registerCodecLZ4HC(...)` 在文件尾部，前者绑定 `CompressionMethodByte::LZ4`，后者绑定高压缩等级的 AST 描述。这样 `CODEC(LZ4HC(5))` 解析出的 AST 最终能找到正确的 C++ 对象。

**读取器先校验再解压。**

```cpp
void CompressedReadBufferBase::validateChecksum(
    const char * data, size_t size,
    const Checksum expected_checksum, bool external_data)
{
    auto calculated_checksum = CityHash_v1_0_2::CityHash128(data, size);
    if (expected_checksum == calculated_checksum)
        return;
    ...
    message << "Checksum doesn't match: corrupted data.";
}
```

`data` 是「从 method byte 开始到块尾」的全部字节，不包括前 16 字节 checksum；这保证 checksum 不会因自身参与计算而循环依赖。代码还有一个很实用的诊断分支：**如果把某一 bit 翻转后 hash 对上，说明是单 bit 内存错误**，会增加 `CompressedReadBufferChecksumDoesntMatchSingleBitMismatch` 事件；否则把原因归为网络/磁盘/内存硬件故障并给出建议。

**校验与外部数据错误码分开。** `ICompressionCodec::setExternalDataFlag()` 把解压错误码从 `CORRUPTED_DATA` 改成 `CANNOT_DECOMPRESS`，因为外部（网络）数据损坏与本地磁盘损坏的处置不同：前者可以重试/换副本，后者应报警并隔离磁盘。

## 关键取舍

**源码事实：** `src/Compression/CompressionInfo.h`（约 80 行）第 19 行 `DBMS_MAX_COMPRESSED_SIZE = 0x20000000ULL`（512 MiB）、第 29 行 `COMPRESSED_BLOCK_HEADER_SIZE = 9`，第 36 行注释「The first 16 bytes are the checksum from all other bytes of the block. Now only CityHash128 is used.」，第 41 行 `0x82 - LZ4 or LZ4HC`。`src/Compression/ICompressionCodec.h`（166 行）第 36 行 `class ICompressionCodec`，第 42 行 `getMethodByte`，第 56 行带 `CompressionState * state` 的 `compress`，第 65 行 `createCompressionState`，第 72 行 `tryGetCompressedSize`，第 84 行 `getAdditionalSizeAtTheEndOfBuffer`。`src/Compression/CompressionCodecLZ4.cpp`（281 行）第 74 行 `class CompressionCodecLZ4HC`，第 123 行 `LZ4_compress_default`，第 233 行 `LZ4_compress_HC`，第 223 行 `registerCodecLZ4`。`src/Compression/CompressedReadBufferBase.cpp`（378 行）第 69 行 `validateChecksum`、第 71 行 `CityHash_v1_0_2::CityHash128`、第 81 行「Checksum doesn't match: corrupted data.」。

**架构推论：** **「块级」是列式读取的最小正确粒度。** 文件级压缩会让 `mark` 失效（想读第 100 个 granule 必须解压前 99 个）；行级压缩又会把压缩比和 SIMD 吞吐打碎。块级正好在「可跳读」与「压缩效率」之间。

**架构推论：** **method byte 是格式契约，不是实现细节。** 只要旧文件里写了 `0x82`，未来可以换 C++ 类名、换工厂内部结构，但不能换字节含义。codec 注册表因此是存储格式的一部分。

**架构推论：** **状态属于流，不属于 codec。** `CompressionState` 的设计允许 codec 对象共享而流状态隔离；这与 agent 的「模型对象共享、会话上下文独立」是同构的。

**架构推论：** **读路径的校验必须早于分配。** 两个大小上限与 checksum 校验的顺序，都是为了避免「先按恶意头分配，再发现数据坏了」。

**架构推论：** **外部错误与本地错误要分层。** `CANNOT_DECOMPRESS` 与 `CORRUPTED_DATA` 的区分，让重试策略能依赖错误码，而不是解析错误字符串。

**而有一处主核明显更强：** ClickHouse 的压缩块格式把**边界、方法、大小、校验**都写进每个块，`CompressedReadBufferBase` 还能检测单 bit 错误；主核 `engine/db/` 的 pager 只把一页当作 `u8 data[PAGE_SIZE]`，页内字段由 `page.c` 解释，**没有页级 checksum，也没有「声明大小上限」**。主核的 WAL 有 CRC32（`wal.h` 注释写「u32 crc32 覆盖 header + payload」），但数据页本身断裂时无法靠 WAL 判断「页内容是否被静默改坏」。若主核要接入压缩列，必须把「压缩块头 + checksum + 上限」作为 pager 之上的独立格式层。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/Compression/CompressionInfo.h` | `COMPRESSED_BLOCK_HEADER_SIZE` | 块固定头长度 9 字节（method + 压缩长 + 原始长） |
| `src/Compression/ICompressionCodec.h` | `ICompressionCodec` | 块级编解码接口（codec 可组合成链） |
| `src/Compression/ICompressionCodec.h` | `getMethodByte` | 写进文件头的稳定方法标识 |
| `src/Compression/ICompressionCodec.h` | `getCompressedReserveSize` | 写前预分配大小的默认算法 |
| `src/Compression/ICompressionCodec.h` | `readCompressedBlockSize` | 从块头读出压缩块长度 |
| `src/Compression/CompressionCodecLZ4.cpp` | `CompressionCodecLZ4` | LZ4 默认等级的编解码实现 |
| `src/Compression/CompressionCodecLZ4.cpp` | `CompressionCodecLZ4HC` | 只覆盖压缩、复用解压的高压缩变体 |
| `src/Compression/CompressionCodecLZ4.cpp` | `doCompressData` / `doDecompressData` | 真正的 LZ4 调用点 |
| `src/Compression/CompressionCodecLZ4.cpp` | `registerCodecLZ4` | 把 method byte 与 AST 描述绑到工厂 |
| `src/Compression/CompressedReadBufferBase.cpp` | `validateChecksum` | 读路径 CityHash128 校验 |
| `src/Compression/CompressedReadBufferBase.cpp` | `CHECKSUM_DOESNT_MATCH` | 校验失败的错误码与硬件故障诊断 |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [列压缩编解码文档（CODEC 语法）](https://clickhouse.com/docs/sql-reference/statements/create/table#column_compression_codec)
- [LZ4 官方实现](https://github.com/lz4/lz4)
- [CityHash 算法](https://github.com/google/cityhash)

## 与主核 / AI 的关系

压缩在主核 `engine/db/` 里目前是**完全不存在的一层**，这正是两套系统最大的形态差异之一。

**其一，块级 vs 页级。** ClickHouse 的压缩粒度是「可变大小的块」，块头自带长度与校验，读取器可以按块独立解码；主核的粒度是**固定 4KB 页**，`storage/pager.h` 的 `PageFrame` 是 `u8 data[PAGE_SIZE]` + `u32 page_id` + `atomic_int pin_count` + `bool dirty` + `u32 rec_lsn`。页就是「物理镜像」，`page.c` 负责解释页内布局。**主核没有「压缩块」这个中间层，因此也没有「按块跳过」的能力。**

**其二，校验和。** ClickHouse 每个压缩块前有 16 字节 CityHash128，`validateChecksum` 还会检测单 bit 错误并把原因归到硬件；主核的 WAL 记录有 CRC32（`wal.h` 的文件头注释列出「u32 crc32 覆盖 header + payload」），但**数据页本身没有 checksum**。主核的页要么被 WAL 重放覆盖（正确），要么被静默损坏（无从发现）。**要接压缩，必须先有块级校验。**

**其三，方法标识 vs 页类型。** ClickHouse 用 `getMethodByte()` 写进文件头，`0x82` 永远是 LZ4；主核用 `PT_FREE` 这类页类型（`pager.h` 注释说 `pager_free` 会「先把页类型改成 `PT_FREE` 再进栈」）。两者都是「用字节标出这个单元是什么」，但前者是**压缩格式**，后者是**生命周期状态**。

**其四，上限。** ClickHouse 的 `DBMS_MAX_COMPRESSED_SIZE` / `DBMS_MAX_DECOMPRESSED_SIZE` 是防损坏输入的内存闸；主核的对应物是 `pager_get` 的「page_id 越界 → `E_NOTFOUND`」与 `WAL_MAX_PAYLOAD = 8192u`。**两者都在用「硬上限 + 早失败」保护内存**，只是对象不同。

**其五，错误分层。** ClickHouse 用 `CANNOT_DECOMPRESS`（外部数据）与 `CORRUPTED_DATA`（本地）区分处置策略；主核用 `E_CORRUPT`（如 WAL 格式不匹配时）与 `E_INVAL`。主核 `wal.h` 里有一段很值得引用的推理：「一份『看起来像 v0』的文件，和一份『被改坏了的 v1』，在字节层面无法区分……⇒ 取『明确报 `E_CORRUPT`』：宁可让用户重建库，不可静默读错。」**这正是 ClickHouse 把 checksum 放在每个块里的同一条理由。**

对 agent 工程有五条直接可用的启示。

**其一，「块级校验」比「整文件校验」更实用。** 整文件 hash 只能回答「坏没坏」，块级 hash 能回答「哪一块坏了，其余还能用」。agent 的产物（检索缓存、向量索引）应当分块校验。

**其二，格式标识要稳定。** `0x82` 不随类名变化；agent 的缓存/记忆条目也应带一个稳定的格式版本字节，否则升级后旧数据只能全丢。

**其三，上限是安全边界，不是性能参数。** 任何「由数据自己声明的长度」都必须被硬上限拦截，然后再分配。

**其四，状态属于流，实现可以共享。** 一个 codec 对象服务多个流、每个流一份 `CompressionState`——这在 agent 里就是「一个模型客户端服务多个会话、每会话独立上下文」。

**其五，错误码要能决定策略。** 「外部数据坏了可以重试」与「本地磁盘坏了要隔离」，必须是两个码。

## 数据结构长什么样

### 压缩块的字节布局

16 字节 CityHash128 + 第 17 字节 method + 4 字节压缩长 + 4 字节原始长 + 载荷。

### 两个大小上限

DBMS_MAX_COMPRESSED_SIZE=512MiB、DBMS_MAX_DECOMPRESSED_SIZE=256MiB。

### ICompressionCodec

getMethodByte、compress、decompress、createCompressionState、tryGetCompressedSize。

### CompressionState

One codec object serves any number of streams, each with its own state。

### 为什么有 COMPRESSED_BLOCK_HEADER_SIZE

9 —— 一常量。

### 为什么有 16 字节校验

CityHash128 —— 一值。

### 为什么有 method byte

格式标识 —— 一值。

### 为什么有 reserve size

预留 —— 一方法。

### 为什么有 additional size

尾部 —— 一方法。

### 为什么有 CompressionState

状态 —— 一对象。

### 为什么有 method

方法 —— 一字节。

### 为什么有 size

大小 —— 一整数。

### 为什么有 source

源 —— 一值。

### 为什么有 dest

目标 —— 一值。

### 为什么有 level

等级 —— 一值。

### 为什么有 flags

标志 —— 一值。

### 为什么有 CityHash

哈希 —— 一值。

### 为什么有 Checksum

校验 —— 一对象。

### 为什么有 Codec

编解码 —— 一对象。

### 为什么有 AST

AST —— 一对象。

### 为什么有 factory

工厂 —— 一对象。

### 为什么有 state

状态 —— 一对象。

### 为什么有 method byte 的取值

0x82 —— 一值。

### 为什么有 compressed size

大小 —— 一值。

### 为什么有 uncompressed size

大小 —— 一值。

### 为什么有 block

块 —— 一对象。

### 为什么有 read buffer

缓冲 —— 一对象。

### 为什么有 validate checksum

校验 —— 一方法。

### 为什么有 method

方法 —— 一值。

### 为什么有 readSize

大小 —— 一值。

### 为什么有 write

写 —— 一动作。

### 为什么有 lz4

LZ4 —— 一对象。

### 为什么有 lz4hc

高压缩 —— 一对象。

### 为什么有 zstd

ZSTD —— 一对象。

### 为什么有 header

头 —— 一对象。

### 为什么有 payload

载荷 —— 一对象。

### 为什么有 length

长度 —— 一值。

### 为什么有 offset

偏移 —— 一值。

### 为什么有 reserve

预留 —— 一值。

### 为什么有 additional

额外 —— 一值。

### 为什么有 getMethodByte

方法 —— 一方法。

### 为什么有 compress

压缩 —— 一方法。

### 为什么有 decompress

解压 —— 一方法。

### 为什么有 getDescription

描述 —— 一方法。

### 为什么有 getCodecDescription

描述 —— 一方法。

### 为什么有 tryGetCompressedSize

尝试 —— 一方法。

### 为什么有 readChecksum

读校验 —— 一方法。

### 为什么有 validateChecksum

校验 —— 一方法。

### 为什么有 calculate

计算 —— 一方法。

### 为什么有 single bit

单 bit —— 一诊断。

### 为什么有 external

外部 —— 一标志。

### 为什么有 data

数据 —— 一值。

### 为什么有 setExternalDataFlag

标志 —— 一方法。

### 为什么有 CORRUPTED_DATA

错误 —— 一码。

### 为什么有 CANNOT_DECOMPRESS

错误 —— 一码。

### 为什么有 CHECKSUM_DOESNT_MATCH

错误 —— 一码。

### 为什么有异常消息

消息 —— 一文本。

### 为什么有事件

事件 —— 一动作。


### 为什么有 block 头 9 字节

头 —— 固定。

### 为什么有 checksum 16 字节

校验 —— 固定。

### 为什么有 method 1 字节

方法 —— 一字节。

### 为什么有 size 4 字节

大小 —— 四字节。

### 为什么有 state 指针

状态 —— 一值。

### 为什么有 positions

位置 —— 一值。

### 为什么有 source size

源 —— 一值。

### 为什么有 dest size

目标 —— 一值。

### 为什么有 compressed bound

界 —— 一值。

### 为什么有 lz4 默认

默认 —— 一值。

### 为什么有 hc 级别

等级 —— 一值。

### 为什么有 zstd 级别

等级 —— 一值。

## 一次操作里数据怎么变

### 一次 一次写块

compress(source, size, dest, state) —— 头部由公共层写。

### 一次 一次读块

readChecksum → validateChecksum → 读头 → 解压。

### 一次 一次校验失败

CHECKSUM_DOESNT_MATCH 并诊断单 bit。

### 一次 一次外部数据

setExternalDataFlag 改 CANNOT_DECOMPRESS。

### 一次 一次读取块

readChecksum —— 一步。

### 一次 一次计算校验

CityHash128 —— 一动作。

### 一次 一次校验通过

继续解压 —— 一步。

### 一次 一次校验失败

报错 —— 一分支。

### 一次 一次读头

读 method 与大小 —— 一步。

### 一次 一次解压

解压 —— 一动作。

### 一次 一次写

写 —— 一动作。

### 一次 一次读

读 —— 一动作。

### 一次 一次压缩

压缩 —— 一动作。

### 一次 一次解压

解压 —— 一动作。

### 一次 一次跳过

跳 —— 一动作。

### 一次 一次校验

校验 —— 一动作。

### 一次 一次读取大小

读头 —— 一动作。

### 一次 一次检查上限

上限 —— 一动作。

### 一次 一次分配

分配 —— 一动作。

### 一次 一次拷贝

拷贝 —— 一动作。

### 一次 一次释放

释放 —— 一动作。

### 一次 一次结束

结束 —— 一动作。

### 一次 一次读头

读 —— 一动作。

### 一次 一次判码

判 —— 一动作。

### 一次 一次解密

解 —— 一动作。

### 一次 一次写头

写 —— 一动作。

### 一次 一次查表

查 —— 一动作。

### 一次 一次跳过

跳 —— 一动作。

### 一次 一次检查头

检头 —— 一动作。

### 一次 一次读载荷

读 —— 一动作。

### 一次 一次解压成功

成功 —— 一状态。

### 一次 一次解压失败

失败 —— 一状态。

### 一次 一次取块

取 —— 一动作。

### 一次 一次放回

放回 —— 一动作。


### 一次 一次拷贝头

拷 —— 一动作。

### 一次 一次算哈希

算 —— 一动作。

### 一次 一次填头

填 —— 一动作。

### 一次 一次压缩数据

压 —— 一动作。

### 一次 一次校验大小

校 —— 一动作。

### 一次 一次返回

返 —— 一动作。

### 一次 一次分配

分 —— 一动作。

### 一次 一次写入

写 —— 一动作。

### 一次 一次读取

读 —— 一动作。

### 一次 一次丢弃

丢 —— 一动作。

### 一次 一次完成

完 —— 一动作。

### 一次 一次关闭

关 —— 一动作。

## 边界与常见误解

- 不是整文件压缩：是块序列，可跳读。
- 不是上限是性能参数：是内存安全边界。
- 不是 method byte 随类名变：格式契约。
- 不是 decompress 是虚的：公共层统一。
- 不是 LZ4HC 覆盖解压：继承 LZ4。
- 不是 checksum 包含自身：从 method byte 起算。

- 不是单级 codec：可链。
- 不是解压不校验：先校验。
- 不是头大小可变：固定 9 字节。
- 不是 method 字节可改：契约。
- 不是只有 LZ4：多种。

- 不是校验只管本地：也管外部。
- 不是只有一种哈希：CityHash128。
- 不是格式可随意变：是契约。
- 不是压缩越强越好：有代价。
- 不是读一定解压：可跳过。

- 不是压缩等级只能一个：LZ4 与 LZ4HC。
- 不是哈希可省：必须保证完整。
- 不是头比 9 字节小：固定。
- 不是解压顺序随意：先校验。
- 不是所有 codec 一样快：差异大。

- 不是校验失败可继续：要停。
- 不是 codec 链无成本：有代价。
- 不是只有 ZSTD：多 codec。
- 不是块大小固定：可变。
- 不是单bit修复：只诊断。

- 不是所有 codec 可链：可组合。
- 不是错误码只有一种：多种。
- 不是校验用 SHA：CityHash128。
- 不是块头含 checksum：不含。
- 不是解压不检查大小：检查。
- 不是压缩块大小固定：可变。
- 不是每条记录都单独压：按块。
- 不是校验可以跳过：必须。
