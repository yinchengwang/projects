---
project: neo4j
feature: bolt-packstream-framing
title: Bolt PackStream 编码与分块帧
page_type: feature
schema_version: 1
refs:
  - path: community/bolt/src/main/java/org/neo4j/packstream/io/TypeMarker.java
    symbols: [TypeMarker, TINY_STRING, INT16, STRING8]
  - path: community/bolt/src/main/java/org/neo4j/packstream/io/PackstreamBuf.java
    symbols: [PackstreamBuf, writeInt, readInt, TypeMarker]
  - path: community/bolt/src/main/java/org/neo4j/packstream/codec/transport/ChunkFrameEncoder.java
    symbols: [ChunkFrameEncoder, MAX_CHUNK_LENGTH, encode, writeShort]
  - path: community/bolt/src/main/java/org/neo4j/packstream/signal/FrameSignal.java
    symbols: [FrameSignal, MESSAGE_END]
---
## 一句话职责

把类型化的 Bolt 消息值编码成紧凑的 PackStream 字节，再按不超过 64KB 的 chunk 切帧交给 Netty 写出，并用显式信号标记消息边界。

## 机制是什么

PackStream 是 Bolt 协议使用的二进制序列化格式。`TypeMarker` 是一个枚举，每个成员携带三个属性：marker 字节值、基础 `Type`、长度前缀策略。源码中的枚举定义很有规律：`TINY_STRING(0x80, Type.STRING, NIBBLE)`、`INT16(0xC9, Type.INT, NONE)`、`STRING8(0xD0, Type.STRING, UINT8)`、`STRING16(0xD1, Type.STRING, UINT16)`、`STRING32(0xD2, Type.STRING, UINT32)`。**同一类型按值大小选择不同 marker，小值用 nibble 塞进 marker 本身，大值用 8/16/32 位长度前缀**。

nibble 编码的技巧写在静态块里：`if (marker.isNibbleMarker()) { for (var i = 1; i < 16; ++i) lookupTable[(marker.value ^ i) - MARKER_MIN] = marker; }`。也就是 0x80..0x8F 这 16 个 marker 都映射到 `TINY_STRING`，长度由低 4 位决定。`decodeLengthNibble(marker)` 直接 `return marker & 0x0F`，`encodeLengthNibble(marker, length)` 是 `marker.value ^ (length & 0xFF)`。**「marker 高位编码类型、低位编码长度」让短字符串只占一个字节的开销**。

`byEncoded(short marker)` 的查找有个特殊分支：`if (marker < MARKER_MIN || marker > MARKER_MAX) return TINY_INT`。注释解释 `TINY_INT uses the value range between 0xF0 and 0x80 (signed) to represents its values thus requiring a shortcut here`——小整数直接占用了 marker 的值域，不在查找表里。**类型系统与值表示在这个边界上重叠，是有意的紧凑设计**。

`PackstreamBuf` 是读写的门面，实现 `ReferenceCounted`，内部持有 Netty 的 `ByteBuf`。它的 import 列表几乎把 `TypeMarker` 的每个枚举都静态导入了，还有 `requireEncodableLength` 与 `encodeLengthNibble`——说明写入路径会在编码前校验长度并实现 nibble 技巧。`writeInt` / `readInt` 等方法按值范围自动选择 `TINY_INT`、`INT8`、`INT16`、`INT32`、`INT64` 中最短的表示。

`ChunkFrameEncoder` 是 Netty 的 `MessageToByteEncoder<ByteBuf>`，类注释明确：`Encodes messages of arbitrary length into chunks`。常量 `MAX_CHUNK_LENGTH = (1 << 16) - 1`（65535），因为帧头用 `writeShort` 写 2 字节长度。`encode` 方法 `while (msg.isReadable())` 循环，每次取 `chunkLength = min(limit, readableBytes())`，`out.writeShort(chunkLength)` 再 `out.writeBytes(msg, chunkLength)`。**空消息被显式跳过**——注释说 keep-alive 通过另一个编码器发出，避免空帧被误认为消息结束。

`FrameSignal` 枚举提供 `MESSAGE_END`。`BoltStructEncoder`（前面见过）在输出一个 `ResponseMessage` 后再 `out.add(FrameSignal.MESSAGE_END)`——因为 Record 消息会绕过部分 pipeline 以流式发送，所以需要一个显式信号告诉下游「这条消息真的结束了」。**消息边界不是靠帧长度推断，而是靠信号标记**。

## 怎么实现的

一条 Bolt 消息的编码过程分三层。第一层是值编码：`PackstreamBuf` 把 Java 值（long、double、String、Map、List、struct）按 `TypeMarker` 的规则写成字节。小整数走 `TINY_INT`，小字符串走 `TINY_STRING`，超出 nibble 范围的长度前缀用 `requireEncodableLength` 校验后选择 `STRING8/16/32`。`writeInt` 等方法内部按 `Type.INT8_MIN`、`INT16_MAX` 等常量判断该用哪种宽度。

第二层是结构编码：`PackstreamStructEncoder` 把逻辑消息（如 `SUCCESS`、`RECORD`、`FAILURE`）按 `StructRegistry` 注册的 signature 编码成 struct 标记加字段序列。`BoltStructEncoder` 在消息对象后追加 `FrameSignal.MESSAGE_END`，让下游知道消息已完整。

第三层是分块：`ChunkFrameEncoder.encode` 把任意长度的字节流切成最多 65535 字节的 chunk，每块前写 2 字节长度。全零长度的 chunk 表示消息结束——`ChunkFrameDecoder` 识别到空 chunk 就认为一条消息收完。**chunk 层只管切分，不解释内容**；消息层只管语义，不关心被切成几块。

`ChunkFrameEncoder` 的构造函数重载 `ChunkFrameEncoder(int limit)` 允许注入更小的 `limit`，并校验 `if (limit <= 0) throw new IllegalArgumentException("limit must be positive")`。默认构造用 `MAX_CHUNK_LENGTH`。这个注入点让测试可以用很小的 chunk 验证边界处理。

## 关键取舍

**源码事实：** `TypeMarker` 枚举中 `TINY_STRING(0x80, Type.STRING, NIBBLE)`、`INT16(0xC9, Type.INT, NONE)`、`STRING8(0xD0, Type.STRING, UINT8)`；静态块对 nibble marker 展开 16 个变体；`byEncoded` 对超出 `[MARKER_MIN, MARKER_MAX]` 的值直接返回 `TINY_INT`。`PackstreamBuf implements ReferenceCounted`，静态导入全部 marker。`ChunkFrameEncoder.MAX_CHUNK_LENGTH = (1 << 16) - 1`，`encode` 用 `writeShort(chunkLength)` 写帧头，`FrameSignal.MESSAGE_END` 标记消息结束。

**架构推论：** 「nibble 编码把长度塞进 marker」让短值零额外开销——**格式紧凑度来自类型与长度的分层编码**。

**架构推论：** 「值域重叠的 TINY_INT 快捷路径」说明协议格式可以为常见值牺牲查找表一致性——**优化要落在最热的路径上**。

**架构推论：** 「chunk 层与消息层分离」让流式发送成为可能——**传输分帧与消息边界解耦，Record 才能绕过部分 pipeline**。

**架构推论：** 「显式 MESSAGE_END 信号」比依赖长度推断更健壮——**流式协议需要明确边界标记**。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `wal/wal.c` 用定长记录头 + CRC 校验来保证日志帧的完整性，而 Neo4j 的 chunk 帧只有 2 字节长度、无校验字段，依赖 TCP 的可靠性。**对 agent 工程而言，「消息边界标记 + 显式校验」比「只靠边界标记」更能抵御中间层损坏**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/bolt/.../packstream/io/TypeMarker.java` | `TypeMarker` | 类型 marker 枚举与 nibble 编码 |
| `community/bolt/.../packstream/io/PackstreamBuf.java` | `PackstreamBuf` | PackStream 值读写门面 |
| `community/bolt/.../codec/transport/ChunkFrameEncoder.java` | `ChunkFrameEncoder` | 按 64KB 上限切 chunk 帧 |
| `community/bolt/.../packstream/signal/FrameSignal.java` | `FrameSignal` | `MESSAGE_END` 消息边界信号 |

## 参考

- [PackStream 规范](https://neo4j.com/docs/bolt/current/packstream/)
- [Neo4j 源码：packstream 包](https://github.com/neo4j/neo4j/tree/2026.10/community/bolt/src/main/java/org/neo4j/packstream)
- [Bolt 协议文档：消息与分块](https://neo4j.com/docs/bolt/current/bolt/message/)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `wal/wal.c` 与 `common/buffer.c`，PackStream 编码给 agent 工程五条启示。

**「类型 + 长度分层编码」对应主核的记录头设计。** 主核 `wal_hdr.h` 用类型字段 + 长度字段表达记录；Neo4j 的 `TypeMarker` 把类型放在 marker 高位、长度放低位或后续前缀。**agent 设计消息格式时，应让常见值走最短路径、罕见值走扩展路径。**

**「值域重叠的快捷路径」对应主核的变长整数编码。** 主核对小整数用单字节、大整数用多字节；Neo4j 的 `TINY_INT` 占用 marker 值域换取零开销。**优化要落在最高频的值域上，而不是追求格式绝对规整。**

**「分帧与消息边界解耦」对应主核的 `pager.c` 与 `record.c` 分层。** 主核页管理器只管页读写、记录层解释元组；Neo4j 的 chunk 层只切分、消息层只解释语义。**agent 的流式输出应把「网络分块」与「语义消息」分开处理。**

**「显式边界信号」对应主核的 `latch_lock()` / `latch_unlock()` 成对纪律。** 主核用成对操作明确临界区；Neo4j 用 `MESSAGE_END` 明确消息结束。**流式协议不能靠长度推断边界，必须有明确标记。**

**主核更强的一点：** 主核 WAL 记录带 CRC 校验，能抵御存储介质损坏；Neo4j 的 chunk 帧只有长度、无校验，依赖 TCP 可靠性。**agent 在跨不可信通道传递结构化消息时，应在边界标记之外增加校验字段。**
