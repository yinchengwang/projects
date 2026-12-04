---
project: sonic
feature: channel-transport-modes
title: TCP 通道的分帧、模式握手与鉴权
page_type: feature
schema_version: 1
refs:
  - path: server/src/channel/handle.rs
    symbols: [ChannelHandle, client, ensure_start, configure_stream, handle_stream, ChannelHandleError, MAX_LINE_SIZE, BUFFER_SIZE, CONNECTED_BANNER, PROTOCOL_REVISION, LINE_END_GAP, TCP_TIMEOUT_NON_ESTABLISHED, BUFFER_LINE_SEPARATOR]
  - path: server/src/channel/mode.rs
    symbols: [ChannelMode, from_str, to_str]
  - path: server/src/channel/listen.rs
    symbols: [ChannelListen, run, teardown, CHANNEL_AVAILABLE]
  - path: server/src/main.rs
    symbols: [LINE_FEED, THREAD_NAME_CHANNEL_CLIENT, THREAD_NAME_TASKER, spawn_channel]
---
## 一句话职责

`ChannelHandle` 把一条裸 TCP 连接变成一条「按行分帧、先握手定模式、再同步处理命令」的 Sonic 通道，并在进程要退出时统一拒收新命令。

## 机制是什么

Sonic 故意不提供 HTTP 接口，只在 `channel.inet` 上开一个 TCP 监听，客户端用纯文本行说话。一条连接的生命周期被切成三段固定状态：

1. **连接态**：accept 后立刻写一行 `CONNECTED <包名 v版本号>`（`CONNECTED_BANNER` 由 `env!` 在编译期拼好），此时超时被压到 `TCP_TIMEOUT_NON_ESTABLISHED = 10` 秒——握手不许拖。
2. **握手态**：客户端必须先发 `START <mode> [<password>]`。`ensure_start` 只读一次、只按空白切分，取出模式串交给 `ChannelMode::from_str` 判定，只认 `search` / `ingest` / `control` 三个字面量；`mode.to_str` 是反向的映射。模式不在服务端是每命令参数，而是**连接级绑定**：一条连接只做一件事。
3. **会话态**：服务端回 `STARTED <mode> protocol(<PROTOCOL_REVISION>) buffer(<BUFFER_SIZE>)`，把超时换回配置的 `channel.tcp_timeout`，随后进入 `handle_stream` 的行循环，直到客户端关闭、超时、或协议要求 `ENDED`。

三个模式的能力边界写在命令表里而不是传输层：search 侧只挂 `QUERY` / `SUGGEST` / `LIST`，ingest 侧只挂 `PUSH` / `POP` / `COUNT*` / `FLUSH*`，control 侧只挂 `TRIGGER` / `INFO`（`CONFIG` 在 `experimental-api` feature 下才存在），三侧都共用 `PING` / `HELP` / `QUIT`。传输层对模式完全无感——`on_message` 只是按 `ChannelMode` 分发到对应的 `ChannelMessageMode*` 结构。

这个三段式设计的直接后果是**连接数即并发度**。`INNER_WORKINGS.md` 明确写了「Sonic 的多数通道命令是同步的，一条连接上必须等上一条返回；要并行就开多条连接」。服务端不为连接做任何池化，也不限制单 IP 的连接数——唯一的资源边界是线程数与文件描述符。传输层因此完全不需要实现请求队列、背压或优先级，所有调度问题都被推到客户端。

错误在这条通道上有三个互不重叠的出口，各自对应一个生命周期阶段：

- **握手失败的出口是 `ENDED <reason>`**：`ensure_start` 返回 `Err` 时，`client` 只写一行 `ENDED closed` / `ENDED invalid_mode` / `ENDED authentication_failed` 之类就返回，连 `STARTED` 都不会出现。对 `BrokenPipe` 单独放过（`Err(err) if err.kind() == ErrorKind::BrokenPipe => {}`），因为客户端已经走了就没必要再记错。
- **会话期单条命令的失败出口是 `ERR <reason>`**：由 `ChannelMessageMode::on` 把 `Err(ChannelCommandError)` 折成 `vec![ChannelCommandResponse::Err(reason).to_args()]`，连接继续可用。
- **协议要求的关闭出口也是 `ENDED`**：`QUIT` 返回 `ChannelCommandResponse::Ended("quit")`，`on` 见到 `Ended` 就把 `ChannelMessageResult` 置为 `Close`，写完这行后 `handle_stream` 立刻跳出循环。

三个出口在客户端侧必须用不同状态机处理，而服务端只靠「写一行然后是否继续」区分——没有连接号、没有重试建议、没有 retry-after。这也是为什么 `ChannelHandleError` 与 `ChannelCommandError` 是两个独立枚举：它们的生命周期阶段不同，永远不可能出现在同一行里。

## 怎么实现的

分帧是一个手写的字节循环，常量决定一切：`BUFFER_SIZE = 20000` 是协议对外声明的单行上限，`LINE_END_GAP = 1` 给换行符留位，`MAX_LINE_SIZE = BUFFER_SIZE + LINE_END_GAP + 1` 是实际读缓冲大小，`BUFFER_LINE_SEPARATOR = b'\n'` 是唯一分隔符（注意线上写出的行尾是 `LINE_FEED`，即 `\r\n`，读侧只认 `\n`，`\r` 由上层 `unescape` 丢弃）。

`handle_stream` 用一个 `VecDeque<u8>` 当滑动窗口：每次 `stream.read` 拿到的字节先 `split_at(n.min(MAX_LINE_SIZE - buffer.len()))` 截到剩余容量，再逐字节 `pop_front`；遇到分隔符就把攒好的行交给 `on_message`，清空行缓冲，并把剩余 chunk 续进 buffer；循环结束若还有残行就塞回 buffer 等下一轮。溢出判定用的是 `buffer.len() + read.len() >= MAX_LINE_SIZE - separator_len`，一旦成立直接以 `InvalidData` 结束连接，注释写明理由是「客户端没做背压管理」。

握手与鉴权都在 `ensure_start` 一个函数里：配置了 `channel.auth_password` 就必须给口令，缺口令回 `authentication_required`，给错回 `authentication_failed`；模式非法回 `invalid_mode`，首词不是 `START` 回 `not_recognized`，读完 0 字节回 `closed`。这些错误一律落成 `ChannelHandleError::to_str` 的蛇形串，通过 `ENDED <reason>` 写给客户端再关闭。

连接计数用 `CLIENTS_CONNECTED` 配一个 `AutoDecrement` 的 `Drop` 实现，注释直说「只要 `panic = "unwind"`，即使代码崩了也能减回去」。`ChannelListen::run` 每来一条连接就 `thread::Builder::new().name(THREAD_NAME_CHANNEL_CLIENT)` 起一个线程，线程名常量集中在 `main.rs`；监听绑定失败则 `process::exit(1)`。`teardown` 只做一件事：把 `CHANNEL_AVAILABLE` 置 false，此后 `on_message` 一律先回 `ERR shutting_down`——关停不靠杀线程，靠一个全局闸门。

## 关键取舍

**源码事实：** 分帧上限是编译期常量而非配置——`BUFFER_SIZE = 20000`、`MAX_LINE_SIZE = BUFFER_SIZE + LINE_END_GAP + 1`、`TCP_TIMEOUT_NON_ESTABLISHED = 10`、`PROTOCOL_REVISION = 1` 全部写死在 `handle.rs` 顶部，且 `STARTED` 行把 `protocol(1) buffer(20000)` 明确告知客户端，让上限成为协议的一部分而不是隐藏实现。模式是连接级状态（`ChannelMode` 三值），不是每条命令的参数。关停是 `CHANNEL_AVAILABLE` 这个 `RwLock<bool>` 全局闸门，不是线程中断。

**架构推论：** 「一行一命令 + 同步处理 + 连接绑模式」把并发模型简化到极致：不需要请求多路复用、不需要跨命令事务、不需要在一条连接上做背压，客户端要并行就多开连接（`INNER_WORKINGS.md` 明确写了「唯一的上扩方式就是开多条并行通道」）。代价是并行度被连接数锁死，且单条连接上的慢命令会阻塞后续命令。

**架构推论：** 把 `buffer(20000)` 写进握手应答，是「让限制可被客户端发现」的低成本做法；相比隐式截断，客户端能提前切分大文档（`PUSH` 一条文档超过一行就必须拆给多个 IID，仓库 issue #405 的 `NEW` 就是为此补的）。

**架构推论：** 关停用「置标志 + 每条命令先查」而不是「关 listener + 断连接」，换来的是**在途命令仍被明确拒绝**（回 `shutting_down`）而非静默断开，可观测性更好；代价是闸门必须每个命令检查一次，且它不阻止已在执行的命令跑完。

**而有一处主核明显更强：** 主核 `engine/db/` 的接入层把连接生命周期建在显式的会话上下文上（每个入口成对 `latch_lock()` / `latch_unlock()`，xid 显式传参），关停与在途事务由事务状态机裁定；Sonic 的模式只存在于一条连接的局部变量里，`CHANNEL_AVAILABLE` 是个全局布尔，没有任何「这条连接属于哪个会话、当前在做什么事务」的记录，于是关停只能保证「新命令被拒」，无法回答「某个写入是否已提交」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/channel/handle.rs` | `ChannelHandle` / `client` | 单连接主流程：banner → 握手 → 行循环 |
| `server/src/channel/handle.rs` | `ensure_start` | `START <mode> [<password>]` 解析、模式判定与口令校验 |
| `server/src/channel/handle.rs` | `configure_stream` | 建链前后两档超时切换，并置 `set_nodelay(true)` |
| `server/src/channel/handle.rs` | `handle_stream` | `VecDeque` 滑动窗口分帧与溢出即断连 |
| `server/src/channel/handle.rs` | `MAX_LINE_SIZE` / `BUFFER_SIZE` / `LINE_END_GAP` | 行上限的编译期三元常量 |
| `server/src/channel/handle.rs` | `ChannelHandleError` | 十种握手/读错误到蛇形串的映射 |
| `server/src/channel/mode.rs` | `ChannelMode` / `from_str` / `to_str` | search / ingest / control 三值模式 |
| `server/src/channel/listen.rs` | `ChannelListen` / `run` | 监听循环与每连接一线程 |
| `server/src/channel/listen.rs` | `CHANNEL_AVAILABLE` / `teardown` | 进程级关停闸门 |
| `server/src/main.rs` | `LINE_FEED` | 线上行尾统一为 `\r\n` |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)
- [Sonic 协议规范 PROTOCOL.md](https://github.com/valeriansaliou/sonic/blob/master/PROTOCOL.md)
- [Sonic 内部实现说明 INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)
- [whatlang：Rust 语种与文字系统探测库](https://github.com/greyblake/whatlang-rs)

## 与主核 / AI 的关系

主核（`engine/db/`）与 Sonic 在「接入层要不要有自己的状态机」上给了相反答案。

**「模式绑连接」对应主核的「入口绑上下文」。** 主核每个公开入口是从 `latch_lock()` 到 `latch_unlock()` 的成对区段，xid 显式传参、错误码 `E_*` 显式映射到 `DB_E_*`；Sonic 把 search / ingest / control 三态塞进一条连接的局部变量，命令处理函数靠 `&ChannelMessageModeSearch` 这类上下文结构体拿到执行器与配置。前者可审计，后者够快。

**「行上限是协议常量」对应主核的分页与段大小常量。** 主核把页大小、段大小、`FT_MAX_TOKEN_LEN` 全部钉成编译期常量并写清理由；Sonic 把 `BUFFER_SIZE = 20000` 写进 `STARTED` 应答，让限制成为对外契约。两者都是「先钉死上限，再让上层适配」。

**「关停用全局布尔」对应主核的事务状态机。** 主核关停要让事务走到明确终态、WAL 刷干净、页池回收；Sonic 只是把 `CHANNEL_AVAILABLE` 置 false，在途命令的回执无法追溯到具体写入。差距不在实现量，在于**是否有可查询的状态**。

**「一条连接一个线程」对应主核的 latch 而非线程池。** Sonic 的并发度等于连接数，没有 worker pool——`commit_pending_operation` 的注释专门解释了「未来想做成异步派发到 worker 池，但现在是每条连接一个 CPU」。主核用 latch 保护共享结构，同一存储实例可以承载多路入口。

对 agent 工程最直接的五条启示：其一，**把协议上限写进握手应答**，让客户端能发现而非猜测限制；其二，**状态绑定在最窄的作用域**（连接/请求），不要提升成全局变量，否则关停与审计都会失明；其三，**溢出要比截断更响**——Sonic 选择断连而不是静默丢行，这类「宁可断开也不含糊」的默认值值得照抄；其四，**每连接一线程是可接受的简化，但必须在上限处留注释**说明为什么不上线程池、以及上扩路径是什么；其五，**关停闸门要能让在途请求拿到明确错误**，运维接手时「静默关闭」是最难排查的故障形态。
