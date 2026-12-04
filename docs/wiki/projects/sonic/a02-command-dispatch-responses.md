---
project: sonic
feature: command-dispatch-responses
title: 命令路由、元参数与响应头拼装
page_type: feature
schema_version: 1
refs:
  - path: server/src/channel/message.rs
    symbols: [ChannelMessage, ChannelMessageMode, gen_channel_message_mode_handle, ChannelMessageResult, extract, COMMAND_ELAPSED_MILLIS_SLOW_WARN]
  - path: server/src/channel/command.rs
    symbols: [ChannelCommandBase, parse_text_parts, parse_next_meta_parts, commit_pending_operation, generate_event_id, EVENT_ID_SIZE, COMMANDS_MODE_SEARCH, COMMANDS_MODE_INGEST, COMMANDS_MODE_CONTROL, CONTROL_TRIGGER_ACTIONS, ChannelCommandError, ChannelCommandResponse, TEXT_PART_BOUNDARY, TEXT_PART_ESCAPE]
  - path: server/src/channel/format.rs
    symbols: [unescape]
  - path: server/src/channel/statistics.rs
    symbols: [ChannelStatistics, gather, CLIENTS_CONNECTED, COMMANDS_TOTAL, COMMAND_LATENCY_BEST, COMMAND_LATENCY_WORST]
---
## 一句话职责

`ChannelMessage` 把一行文本切成命令名与参数、解析出引号包裹的正文与 `KEY(VALUE)` 形式的元参数，再按当前模式路由到 `dispatch_*`，最后把内部响应枚举还原成 `EVENT` / `RESULT` / `ERR` 这类线上字符串。

## 机制是什么

协议只有两种语法成分，剩下的全是约定：

- **正文**：用 `TEXT_PART_BOUNDARY = '"'` 包裹，内部可用 `TEXT_PART_ESCAPE = '\\'` 转义。`parse_text_parts` 不是简单找闭合引号，而是**数转义符个数**：从末字节往前回退，数连续的反斜杠，只有 `count_escapes == 0 || count_escapes % 2 == 0` 才算真边界，于是 `\\"` 不会提前收尾。解析出的内层文本再交给 `unescape` 处理转义。
- **元参数**：`KEY(VALUE)` 形式，`META_PART_GROUP_OPEN` / `META_PART_GROUP_CLOSE` 是括号。`parse_next_meta_parts` 返回 `Result<(&str, &str), (&str, &str)>`，键值里再出现括号就判非法。不同命令接受不同的元参数集合：`QUERY` 认 `LIMIT` / `OFFSET` / `LANG`，`SUGGEST` 只认 `LIMIT`，`PUSH` 认 `LANG` 与 `NEW`，非法键回 `invalid_meta_key(键[值])`，非法值回 `invalid_meta_value(键[值])`。

模式路由是一个宏而不是三份重复代码：`gen_channel_message_mode_handle!` 展开成「先 `ChannelMessage::extract` 取大写命令名，再看命令是否在当前模式的静态表里，命中就把 `parts` 交给对应 `dispatch_*`」，未命中回 `UnknownCommand`。空行回 `Void`（不写任何东西），`PING` / `QUIT` 由 `ChannelCommandBase` 统一处理，`HELP` 每个模式各自带一份手册。

响应面是 `ChannelCommandResponse` 八值枚举到 `(&'static str, Option<Vec<String>>)` 的纯函数 `to_args`：`Ok`→`OK`、`Pong`→`PONG`、`Pending(id)`→`PENDING <id>`、`Result(v)`→`RESULT <v>`、`Event(q, id, payload)`→`EVENT <q> <id> <payload>`、`Err(reason)`→`ERR <reason:Display>`。`ChannelCommandError` 的 `Display` 把所有错误压成 `query_error` / `policy_reject(LIMIT out of minimum/maximum bounds)` 这种可直接被客户端 switch 的形态。

## 怎么实现的

`extract` 只做两件事：`split_whitespace().next()` 取首词并 `to_uppercase()`，其余交给同一个迭代器。大小写归一在这一步完成，所以 `query` 与 `QUERY` 等价。

同步/异步的区分体现在 `ChannelCommandBase` 的三个 `commit_*` 包装上：

- `commit_ok_operation`：写操作，成功回 `OK`，失败回 `QueryError`。
- `commit_result_operation`：读单值，成功回 `RESULT <v>`，拿到 `None` 反而算 `InternalError`。
- `commit_pending_operation`：**这一条是协议的关键设计**。它先生成事件号 `generate_event_id()`（`EVENT_ID_SIZE = 8` 位随机字母数字），然后**同时**产生两条响应：`PENDING <id>` 和紧随其后的 `EVENT <type> <id> <payload>`。注释把取舍写得很清楚：真正的异步需要 worker 池，现在是在连接线程里同步跑完再一起写回，之所以还发 `PENDING`，是为了**让客户端不必区分同步与异步两种返回形态**——客户端只要按 `PENDING` 记账、按 `EVENT` 收结果，将来换成真异步时协议不用改。

错误与分页的边界也在这一层：`QUERY` 的 `LIMIT` 超过 `search.query_limit_maximum` 直接回 `policy_reject`，不走执行器；`LIST` 同理。`COUNTC` / `COUNTB` / `COUNTO` 三个命令共用 `dispatch_count` 的可选参数形态（`COUNT <collection> [<bucket> [<object>]?]?`）又在 `command.rs` 里各有独立入口，注释标明 `legacy_countb` 是走 FST 的旧实现、`countb` 走 KV 的 `ObjectCount`。

统计在 `ChannelMessageMode::on` 里收尾：`COMMAND_ELAPSED_MILLIS_SLOW_WARN = 50` 毫秒以上 `warn`，以下 `trace`；然后更新 `COMMAND_LATENCY_WORST`、`COMMAND_LATENCY_BEST`（注释明确「0ms 的命令不计入 best，否则统计会失真」）与 `COMMANDS_TOTAL`。注释还顺手记了一个真实 bug 的绕法：读+写锁会死锁（PR #211），所以统一拿写锁。

## 关键取舍

**源码事实：** 文本边界靠「数反斜杠奇偶」判定而非状态机（`parse_text_parts` 里的 `count_escapes % 2 == 0`）；`unescape` 只认 `\n` / `\"` 并把 `\r` 直接丢掉、未知转义原样保留（测试里专门锁了 `C:\Windows\System32` 这条回归）；`commit_pending_operation` 一次返回两条响应；`EVENT_ID_SIZE = 8` 的随机事件号是唯一的请求标识，全仓没有请求队列。

**架构推论：** 「先 PENDING 再 EVENT、但实际同步执行」是**用协议形状换未来重构空间**：客户端从第一天起就按事件模型写代码，服务端哪天真的上 worker 池，协议与客户端都不用动。代价是每条读命令多写一行、多一次 syscall。

**架构推论：** 把 `LIMIT` 上界、命令白名单、元参数集合都做成静态表（`COMMANDS_MODE_*`、`CONTROL_TRIGGER_ACTIONS`、各 `handle_*_meta` 的 `match`），让「支持什么」是**可 grep 的**而不是散落在逻辑分支里；代价是新增命令要同步改 4 处（`dispatch_*`、静态表、`handle_*_meta`、`HELP` 手册）。

**架构推论：** 错误只有一个 `ERR` 头 + 一个可读串，没有错误码字段。客户端要区分「参数错」与「服务端炸了」只能靠字符串前缀匹配（`policy_reject(`、`invalid_format(`）。这在小协议里够用，但让**错误分类变成字符串解析**。

**架构推论：** 引号正文允许出现在命令的**任意位置**（`QUERY` 在参数最后，`PUSH` 在第四个参数之后），于是解析顺序被写成「先 `parts.next()` 取固定几个词，再交给 `parse_text_parts` 吃掉剩余」，元参数只能排在正文之后。这条语法约束没有正式文法，只体现在每个 `dispatch_*` 的 `match` 元组里——新增命令时若把正文放在中间，就必须自己写一套切分逻辑。

**架构推论：** `ChannelCommandBase` 那四个 `commit_*` 包装把「执行器返回 `Result<_, ()>`」翻译成「协议响应」，等于**把错误语义的最后一公里留在协议层**。好处是执行器完全不关心协议（`core` crate 里没有一处引用 `ChannelCommandError`），坏处是「什么错都变成 `QueryError`」——执行器内部的真实原因只能在 `tracing` 日志里找，客户端看不到。

**而有一处主核明显更强：** 主核 `engine/db/` 的错误面是分层显式的——内部 `E_*` 错误码、公开层映射成 `DB_E_*`，边界上既有码又有上下文，调用方可编程判定；Sonic 的 11 个 `ChannelCommandError` 变体只有 1 个 `PolicyReject` 与 1 个 `InvalidFormat` 带静态字符串载荷，且**线上只能看到渲染后的文本**，等于把结构化错误降级成日志。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/channel/message.rs` | `ChannelMessage` / `extract` | 取首词并大写归一，其余作为参数迭代器 |
| `server/src/channel/message.rs` | `gen_channel_message_mode_handle` | 按模式静态表路由到 `dispatch_*` |
| `server/src/channel/message.rs` | `ChannelMessageMode` / `ChannelMessageResult` | 三模式各一份 `handle`，返回继续或关闭 |
| `server/src/channel/message.rs` | `COMMAND_ELAPSED_MILLIS_SLOW_WARN` | 慢命令的 50 毫秒告警阈值 |
| `server/src/channel/command.rs` | `parse_text_parts` | 引号正文解析，按转义符奇偶判真边界 |
| `server/src/channel/command.rs` | `parse_next_meta_parts` | `KEY(VALUE)` 元参数解析 |
| `server/src/channel/command.rs` | `commit_pending_operation` | 一次产出 `PENDING` + `EVENT` 两行 |
| `server/src/channel/command.rs` | `generate_event_id` / `EVENT_ID_SIZE` | 8 位随机事件号 |
| `server/src/channel/command.rs` | `ChannelCommandResponse` / `ChannelCommandError` | 八值响应枚举与错误枚举 |
| `server/src/channel/command.rs` | `COMMANDS_MODE_SEARCH` / `CONTROL_TRIGGER_ACTIONS` | 命令白名单与 TRIGGER 动作表 |
| `server/src/channel/format.rs` | `unescape` | 只认 `\n` / `\"`，丢 `\r`，未知转义原样留 |
| `server/src/channel/statistics.rs` | `ChannelStatistics` / `gather` | uptime、连接数、命令数、延迟极值汇总 |

## 参考

- [Sonic 协议规范 PROTOCOL.md](https://github.com/valeriansaliou/sonic/blob/master/PROTOCOL.md)
- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)
- [Redis 协议 RESP 文档](https://redis.io/docs/latest/develop/reference/protocol-spec/)
- [Rust rand crate：随机标识生成](https://docs.rs/rand/latest/rand/)

## 与主核 / AI 的关系

主核（`engine/db/`）与 Sonic 都同意「协议要窄」，但一个把窄协议做成**结构化错误 + 显式事务**，另一个做成**字符串 + 事件号**。

**「事件号 + PENDING/EVENT」对应主核的 xid。** 主核把 xid 显式传进每个入口，事务的提交/回滚由状态机裁定，因而可回答「这次写入属于哪个事务、是否已落 WAL」；Sonic 的 `EVENT_ID_SIZE = 8` 事件号只用一次、生成后不登记，客户端拿到 `EVENT` 即结束，服务端没有任何映射表。前者的标识是**可追溯的账**，后者的标识是**一次性的投递凭据**。

**「错误降级成字符串」对应主核的 `E_*` → `DB_E_*` 双层错误码。** 主核保证同一错误在不同层有稳定编码，调用方可编程分支；Sonic 的 `policy_reject(...)` 只能靠前缀匹配。差别在**可编程性**：字符串错误让自动化客户端必须解析自然语言。

**「静态命令表」对应主核的模态注册与分层门禁。** 主核用 `check_deps.sh` 强制 L0→L4 的依赖方向，让「谁可以调谁」是机器可验证的；Sonic 的 `COMMANDS_MODE_*` 是人工维护的字符串数组，`HELP` 手册还要再抄一遍，靠测试兜底。

**「先发 PENDING 假装异步」对应主核的同步提交点。** 主核不伪装：一次写入的成败由提交点决定，函数返回即事实；Sonic 用协议形状预留了演化空间，但也意味着**当前阶段的客户端无法从 `PENDING` 判断命令是否真的并发执行**。

对 agent 工程最直接的五条启示：其一，**预留协议形状比预留实现便宜**——先发 `PENDING` 再同步跑，等于把重构成本压到零；其二，**错误必须带可编程的分类字段**，纯文本错误会逼死调用方；其三，**转义解析要用奇偶而不是「找下一个引号」**，否则 `\\"` 这类输入会静默截断；其四，**白名单表要单一来源**，命令名在路由表、元参数表、HELP 手册各写一遍是最常见的漂移点；其五，**生成的标识要么可追溯要么别叫 ID**，一次性凭据叫 token 更诚实。
