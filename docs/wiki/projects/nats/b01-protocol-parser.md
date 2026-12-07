---
project: nats
feature: protocol-parser
title: 文本协议解析状态机
page_type: feature
schema_version: 1
refs:
  - path: server/parser.go
    symbols: [parseState, OP_START, OP_PLUS, MSG_PAYLOAD]
  - path: server/client.go
    symbols: [readLoop, processConnect]
---
## 一句话职责

解析器把客户端发来的字节流变成一条条命令（`CONNECT` / `PUB` / `SUB` / `UNSUB` / `PING` / `PONG` / `MSG` 等），并把 payload 与命令头分开。它只做「字节 → 命令」的翻译，不执行命令语义、不校验权限。

## 机制是什么

**这是一个 76 个状态的字符级状态机。** 从 `OP_START` 开始，剩余 75 个状态覆盖全部命令的逐字符识别：`CONNECT` 要经过 `OP_C` → `OP_CO` → `OP_CON` → `OP_CONN` → `OP_CONNE` → `OP_CONNEC` → `OP_CONNECT` → `CONNECT_ARG` 八步。**逐字符而非「先切行再解析」，是为了避免「先找换行」的额外扫描**。

**状态名的前缀本身就是分类。** `OP_` 开头是「识别命令名」，`*_ARG` 结尾是「解析参数」，`MSG_` 开头是「处理消息体」。**76 个状态里有大量同名前缀的递进状态，这种「手写展开」看起来笨重，但换来的是「零分配、零分支表查找」**。

**协议是纯文本 + 单行命令。** `CONNECT {"verbose":false}`、`PUB subj 5\r\nhello`、`SUB subj sid`。**payload 与命令的分界是「命令头后的 CRLF」** —— 解析器读到 `MSG_PAYLOAD` 状态时，已经知道了 payload 长度，于是直接按字节数取，不再扫描内容。**这是二进制安全的**：payload 里可以有任何字节（含 CRLF），不会误判。

**三条上限保护服务端。** `MAX_CONTROL_LINE_SIZE = 4096`（命令头最大长度）、`MAX_PAYLOAD_SIZE = 1024 * 1024`（单条消息最大 1MB）、`MAX_PENDING_SIZE = 64 * 1024 * 1024`（单客户端待发缓冲 64MB）。**前两个防「畸形输入打爆内存」，第三个防「慢消费者吃光内存」**。

**`scratch [MAX_CONTROL_LINE_SIZE]byte` 是命令头的固定缓冲。** 解析器把命令头逐字节写进这个栈上/结构内的数组，满了就报错。**固定缓冲避免了「逐条命令一次分配」**，代价是「命令头不能超过 4KB」—— 这是个合理上限（`CONNECT` 的 JSON 可能有长凭证，4KB 够用）。

**`INFO` / `+OK` / `-ERR` 是服务端发给客户端的，解析器同样要认。** 状态机里有 `OP_I` / `OP_IN` / `OP_INF` / `OP_INFO` / `INFO_ARG` 与 `OP_PLUS` / `OP_PLUS_O` / `OP_PLUS_OK`、`OP_MINUS` 系列。**同一个解析器双向使用**，客户端也用同一份代码解析服务端响应。

**`HPUB` / `HMSG` 是带 header 的版本。** 普通 `PUB` 只有 topic + payload，`HPUB` 多一段 header（用于 JetStream 的元数据）。**状态机里有 `OP_H` → `OP_HP` → `OP_HPU` → `OP_HPUB` → `OP_HPUB_SPC` → `HPUB_ARG` 与对应的 `HMSG` 链**。

**`A+` / `A-` / `AUSUB` 是权限相关的扩展命令。** `OP_A` → `OP_ASUB` / `OP_AUSUB` 支持「带权限的订阅」。**这说明协议本身是可扩展的，新增命令只需加状态链**。

**`MSG_PAYLOAD` 状态用「剩余字节数」驱动而非「扫描分隔符」。** 进入该状态时 payload 长度已知，因此状态机只做「扣减计数」，扣到 0 就转 `MSG_END_R` 等 CRLF。**这让 payload 传输是 O(n) 单遍且无内容检查**，是 NATS 高吞吐的基础。

## 怎么实现的

**解析路径**：`readLoop` 从连接读到字节 → 追加到 `client` 的解析缓冲 → 循环调 `parse` 直到缓冲耗尽或需要更多数据 → 每完成一条命令回调对应处理函数（`processConnect` / `processPub` / `processSub` / `processPing` 等）。

**「缓冲区有剩余未完成命令」是常态。** TCP 是字节流，一次 `read` 可能只读到半条命令。**解析器必须能「记住当前状态 + 已消费位置」并在下次继续** —— 这就是 `parseState` 与缓冲偏移量共同构成的「可恢复解析上下文」。

**`OP_START` 是唯一入口状态，也是每条命令结束后的回归点。** 它在 `\r\n` 后回到自身，准备识别下一条命令。**这个「单一入口」让状态机的循环结构极简** —— 大 `switch` 的每个 case 要么继续当前命令、要么回到 `OP_START`。

**状态迁移是「逐字符 + 期望匹配」。** 以 `OP_P` 为例：若下一字符是 `U` 则去 `OP_PU`，否则报错（因为 `P` 开头只有 `PING` / `PONG` / `PUB`，而 `OP_PI` / `OP_PO` / `OP_PU` 三条路径）。**错误处理是「立即进入 `-ERR` 响应并关闭连接」**，不做错误恢复 —— 协议错误意味着客户端实现有问题。

**参数解析进入 `*_ARG` 状态后按空白切分。** 以 `PUB_ARG` 为例：`<subject> [reply] <size>`，按空格切出三段（或两段），最后一段是数字需要校验。**数字校验失败会报错**，这是防「`PUB subj abc`」这类畸形输入。

**payload 读取完成后立即回调，不等整批命令解析完。** 这意味着「收到一条完整消息就投递一条」，延迟最低。**代价是不能批量处理**，但 NATS 的定位是低延迟而非高吞吐批处理。

**`processConnect` 处理客户端的握手 JSON。** 它解析 `CONNECT {...}` 里的 `verbose`、`pedantic`、`protocol`、`headers`、`auth_token` 等字段，设置该连接的协议版本与能力标志。**`headers` 字段决定这个连接能不能用 `HPUB` / `HMSG`** —— 老客户端不支持 header，服务端不能给它发带 header 的消息。

## 关键取舍

**源码事实：** `parseState` 有 76 个状态（`OP_START` 加 75 个），`CONNECT` 要经过 8 步逐字符识别；`MAX_CONTROL_LINE_SIZE = 4096`、`MAX_PAYLOAD_SIZE = 1024 * 1024`、`MAX_PENDING_SIZE = 64 * 1024 * 1024`；`scratch [MAX_CONTROL_LINE_SIZE]byte` 是命令头的固定缓冲；`MSG_PAYLOAD` 状态按剩余字节数扣减而非扫描分隔符（二进制安全）；同一个解析器双向用于客户端与服务端；`HPUB` / `HMSG` 是带 header 的扩展；`A+` / `A-` / `AUSUB` 是权限扩展。

**架构推论：**

- **逐字符状态机比「先切行再解析」快，因为它单遍扫描。** 先切行的做法要扫两遍（找换行 + 解析内容），且要为每行分配缓冲。**代价是代码量大**（76 个 state），但这是「性能关键路径 tolerate 冗长」的典型。
- **payload 按长度读而非扫描，是二进制安全与性能的双重收益。** 若扫描分隔符，payload 里出现 CRLF 就会被误判（除非做转义，那更慢）。**按长度读是「协议设计时就为性能考虑」的体现**。
- **固定缓冲 `scratch` 避免了逐命令分配，但要求「命令头不超 4KB」。** 这是「把上限写死在协议里」的选择。**代价是 `CONNECT` 的 JSON 若超 4KB（比如携带长 JWT）会被拒绝**。
- **同一个解析器双向使用，省了代码但增加了状态。** 服务端要认客户端命令，客户端要认服务端响应（`INFO` / `+OK` / `-ERR` / `MSG`）。**76 个状态里有相当一部分只服务其中一个方向**。
- **协议错误立即断开，不做恢复。** 这假设「客户端实现是正确的」。**对「不可靠客户端」的场景（如嵌入式设备），这个策略可能导致频繁重连**，但 NATS 的定位是「服务端不迁就客户端 bug」。
- **`MAX_PENDING_SIZE = 64MB` 的慢消费者策略是「断开」。** 这是「不阻塞全局」的必然选择，代价是「慢消费者丢消息」。**用户可用 pending limits 调整**，但根本矛盾（内存有限 vs 消费者慢）无法消除。
- **`headers` 能力标志让协议可以无版本号演进。** 老客户端 `CONNECT` 时不带 `headers:true`，服务端就不给它发带 header 的消息。**这是「能力协商」而非「版本号协商」，更灵活**（不需要维护版本矩阵）。

**而有一处主核明显更强：** 主核 `engine/db/` 的协议层（若存在）通常是**二进制 + 定长头部 + 长度前缀**：读固定长度头拿到消息体长度，再读消息体。NATS 的文本协议要逐字符识别命令名（`CONNECT` 八个状态），且命令头有 4KB 上限。**同一个「读一条消息」的操作，主核是「读长度 + 读体」两步，NATS 是「状态机逐字符推进」最多 4096 次循环。** 主核的二进制协议更适合「高频小消息」，NATS 的文本协议更适合「人类可读 + 易调试」（用 telnet 就能测试）。**这是「机器效率」与「人工可调试」的交换** —— NATS 选后者是因为它面向「大量语言客户端」，文本协议让各语言实现解析器都容易。

## 源码落点

- `server/parser.go` —— 解析器全部实现。`parseState`（76 个状态枚举）、`OP_START`（入口状态）、`OP_PLUS`（`+OK` 响应链起点）、`MSG_PAYLOAD`（payload 读取态）、`parse`（主循环）、`scratch`（命令头固定缓冲）。
- `server/client.go` —— 调用方。`readLoop`（读字节并驱动解析）、`processConnect`（握手 JSON 处理）、以及各 `process*` 命令处理器。
- `server/const.go` —— 常量。`MAX_CONTROL_LINE_SIZE = 4096`、`MAX_PAYLOAD_SIZE = 1024 * 1024`、`MAX_PENDING_SIZE = 64 * 1024 * 1024`。

## 参考

- [NATS 官方文档](https://docs.nats.io/)
- [NATS 客户端协议](https://docs.nats.io/reference/reference-protocols/nats-protocol)
- [NATS Server GitHub 仓库](https://github.com/nats-io/nats-server)
- [NATS 协议实现细节](https://docs.nats.io/reference/reference-protocols/nats-protocol)

## 与主核 / AI 的关系

主核 `engine/db/` 与 NATS 解析器代表两种「协议」设计。对照两者，给 agent 四条工程启示：

1. **先问「协议是文本还是二进制」。** 文本易调试（telnet 可测）但解析慢、有长度上限；二进制高效但难手工构造。**NATS 选文本是因为它有大量语言客户端，降低实现门槛比榨性能重要**。
2. **逐字符状态机是「单遍扫描」的代价换性能。** 76 个状态看着笨重，但省了一次「找换行」的扫描与每行分配。**主核若解析任何文本格式（SQL、JSON），同样应评估「两遍 vs 一遍」**。
3. **payload 按长度读是二进制安全的前提。** 若扫描分隔符，必须处理转义或限制内容。**主核的 `COPY` 协议、大对象传输同样应「先读长度」**。
4. **能力协商优于版本号协商。** `headers:true` 这种「我支持什么」的声明，比「我是 v2 客户端」更灵活，不需要维护版本兼容矩阵。**主核的客户端握手若要做功能扩展，应优先用能力标志**。
