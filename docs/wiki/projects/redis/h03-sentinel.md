---
project: redis
feature: sentinel
page_type: feature
schema_version: 2
refs:
  - path: src/sentinel.c
    symbols: [sentinelHandleDictOfRedisInstances, sentinelSendPeriodicCommands, sentinelCheckSubjectivelyDown]
---

# 哨兵监控与故障转移

<figure class="wiki-viz" data-viz="redis-h03-sentinel" data-kind="flow-chart" data-title="# 哨兵监控与故障转移"></figure>

## 一句话职责

Sentinel 靠周期性的 INFO / PING / PUBLISH 探测把每个被监控实例的「活着没有」变成一个本地的主观判断（SDOWN），再用其他哨兵的报告把它升级成带多数票的客观判断（ODOWN），达到法定人数后走选举与状态机把某个副本提升为主、并让其余副本改挂新主。

## 先讲个场景

假设有一主两从，外加三个哨兵 S1、S2、S3，`quorum 2`、`down-after-milliseconds 30000`。主节点突然断电，TCP 连接没有立刻断开，但所有回包都停了。每个哨兵每秒发一次 PING；`ri->link->act_ping_time` 记着「最早那个还没收到回应的 PING 的时刻」，超过 30 秒后 `sentinelCheckSubjectivelyDown` 的 `elapsed > ri->down_after_period` 成立，于是置 `SRI_S_DOWN`、记 `+sdown` 事件和 `s_down_since_time`。接着 `sentinelCheckObjectivelyDown` 只在「主已经 SDOWN」时才继续数票：本哨兵算 1 票，再数 `master->sentinels` 里带 `SRI_MASTER_DOWN` 标记的哨兵，达到 `quorum` 就置 `SRI_O_DOWN`。票来自 `sentinelAskMasterStateToOtherSentinels` 发的 `SENTINEL IS-MASTER-DOWN-BY-ADDR <addr> <port> <epoch> <leader>`，对方回一个数组，首项为 1 表示它也觉得主挂了；若回复里带的 leader 不是 `*`，说明它已经投票。

三个哨兵都 O_DOWN 之后，各自都可能调 `sentinelStartFailoverIfNeeded`：条件是 O_DOWN、没有进行中的故障转移、且上一次尝试距今超过 `failover_timeout*2`。`sentinelStartFailover` 把状态置 `WAIT_START`、`flags |= SRI_FAILOVER_IN_PROGRESS`、`failover_epoch = ++sentinel.current_epoch`，并把 `failover_start_time` 设成 `mstime() + rand()%SENTINEL_MAX_DESYNC`——**随机延迟**让三个哨兵错开起跑。接下来 `sentinelFailoverWaitStart` 反复问 `sentinelGetLeader(ri, failover_epoch)`「这一轮的 leader 是不是我」：候选要拿到**绝对多数**（`voters/2+1`）且不少于 `quorum` 的票。赢得选举的那个哨兵进入 `SELECT_SLAVE`，用 `sentinelSelectSlave` 选一个副本，`SLAVEOF NO ONE` 把它提升为主，再把其余副本 `SLAVEOF <新主>` 重配，最后 `UPDATE_CONFIG` 把哨兵表里的主换成新主，并广播 `+switch-master`。

## 数据结构长什么样

### 被监控实例：`sentinelRedisInstance`

哨兵对每个「它知道的东西」都有一个 `sentinelRedisInstance`：主节点、副本、其它哨兵三种角色用 `flags` 里的 `SRI_MASTER`/`SRI_SLAVE`/`SRI_SENTINEL` 区分。每个实例有一个 `instanceLink`，里面是两条异步连接——`cc`（命令连接，发 INFO、PING）与 `pc`（Pub/Sub 连接，订阅 hello 频道）——以及 `pending_commands`（挂在链路上的命令数，发 INFO/PING 前查上限）、`act_ping_time`（最早那个没被回复的 PING 的时刻，判定 SDOWN 的计时基准）、`last_ping_time`、`last_pong_time`、`last_avail_time`、`cc_conn_time`/`pc_conn_time`、`disconnected`。实例对象里还有主从关系带来的两个字典：`slaves` 与 `sentinels`（主节点对象才有），以及 `master` 指回主；故障转移期间用到的字段有 `quorum`、`down_after_period`、`failover_timeout`、`parallel_syncs`、`failover_state`、`failover_epoch`、`failover_start_time`、`promoted_slave`、`role_reported`、`s_down_since_time`、`info_refresh`、`slave_priority`、`slave_repl_offset`、`master_link_down_time`、`last_master_down_reply_time`、`leader`/`leader_epoch`。

### 标志位与全局状态

`SRI_*` 位掩码里，除了三种角色，还有 `SRI_S_DOWN`（主观下线）、`SRI_O_DOWN`（客观下线）、`SRI_MASTER_DOWN`（某个哨兵认为主挂了）、`SRI_FAILOVER_IN_PROGRESS`、`SRI_PROMOTED`（被选中提升的副本）、`SRI_RECONF_SENT`/`SRI_RECONF_INPROG`/`SRI_RECONF_DONE`（重配三阶段）、`SRI_MASTER_REBOOT`。全局的 `sentinel` 结构装着 `current_epoch`、`myid`、`masters` 字典、`tilt`/`tilt_start_time` 与各周期参数（`info_period`、`publish_period`、`down_after_period`、`failover_timeout`、`ask_period` 等）。`quorum` 属于每个主节点，而不是全局。

### 探测报文

- **INFO**：只发给非哨兵（主与副本），周期 `info_period`（默认 10 秒；当副本的主处于 O_DOWN / 故障转移中、或副本自报与主断开时降到 1 秒）。回包解析在 `sentinelInfoReplyCallback` → `sentinelRefreshInstanceInfo`：更新 `role_reported`、`slave_repl_offset`、`slave_priority`、`master_link_down_time`、`info_refresh`，并处理 `+slave`/`+promoted-slave`/`+slave-reconf-sent` 等事件推进。
- **PING**：发给三类实例，周期 `ping_period = min(ri->down_after_period, sentinel_ping_period)`，并要求距上次 ping 也超过 `ping_period/2` 才发（避免堆积）。`sentinelSendPing` 只在 `act_ping_time == 0` 时把它置为当前时间；回包 `PONG`/`LOADING`/`MASTERDOWN` 也算「可用」，会清 `act_ping_time`。
- **PUBLISH hello**：周期 `sentinel_publish_period`（默认 2 秒），发到 `__sentinel__:hello`，负载 `ip,port,runid,current_epoch,master_name,master_ip,master_port,master_config_epoch`。
### 三个字典与递归遍历

主节点对象里挂着 `slaves`（副本）、`sentinels`（知道的其他哨兵）两个字典；`sentinelHandleDictOfRedisInstances` 对每个主先调 `sentinelHandleRedisInstance(ri)`，然后**递归地**对 `ri->slaves` 与 `ri->sentinels` 各调一次自己。递归的层次是两层：主 → 它的副本与哨兵，而副本与哨兵对象没有下一层。递归期间如果某个主的 `failover_state == SENTINEL_FAILOVER_STATE_UPDATE_CONFIG`，函数把它记进局部变量 `switch_to_promoted`，等**本轮遍历全部结束**后才调 `sentinelFailoverSwitchToPromotedSlave`——原因是切换主表会改 `sentinel.masters` 的字典内容，在 `dictInitIterator` 的迭代中改字典是未定义行为。哨兵对象自己还有 `master` 指针指回所属主节点，用于 `sentinelInstanceMapCommand`（发命令前把实例替换成它的主以套用重命名表，比如发 INFO 给哨兵时变成 `SENTINEL INFO`）。

### 列表里的字段如何被填

`info_refresh` 由 `sentinelRefreshInstanceInfo` 在解析 INFO 时置为当前 `mstime()`；`role_reported` 同样在那里按返回的 `role:` 行设置（`SRI_MASTER` 或 `SRI_SLAVE`）；`slave_repl_offset`、`slave_priority`、`master_link_down_time` 也是从 INFO 里取的值；`last_avail_time` 在 PING 回包被判定为可用（`PONG`、`LOADING`、`MASTERDOWN`）时更新；`last_master_down_reply_time` 在收到 `IS-MASTER-DOWN` 回复时更新；`leader` 与 `leader_epoch` 由 `sentinelVoteLeader` 写入。另一个方向：`sentinelSelectSlave` 会读 `info_refresh`、`master_link_down_time`、`slave_priority`、`slave_repl_offset`，所以「这些字段是否新鲜」直接决定一个副本能不能被提拔。

## 机制是什么

Sentinel 不是一个独立程序，而是 Redis 自身跑在 `server.sentinel_mode` 下的一个模式：它复用同一套事件循环、命令表与异步连接库，但角色完全不同——它连接的是别人，自己不存数据。

三个符号各占一段职责：

- `sentinelHandleDictOfRedisInstances` 是**驱动骨架**：遍历全部被监控实例，主实例还要递归带上它的副本与它所知的其他哨兵。
- `sentinelSendPeriodicCommands` 是**探测侧**：按自适应周期给每个实例发 INFO、PING，并向 hello 通道 PUBLISH 自己的存在。
- `sentinelCheckSubjectivelyDown` 是**判定侧**：既负责在链路活跃度过低时主动断开重连，也负责置位与清除 SDOWN 标记。

故障转移本体（选举、选副本、状态机）不由这三个函数直接实现，而是由 `sentinelHandleRedisInstance` 在「只有主节点」分支里依次驱动 `sentinelCheckObjectivelyDown`、`sentinelStartFailoverIfNeeded`、`sentinelFailoverStateMachine` 完成。本页讲清这条链路上的判定与推进，但数据面的复制传播不在范围内。
### 七、几条值得单独说的细节

- **`sentinelSendPing` 的计时语义**：只有 `act_ping_time == 0`（即上一个 PING 已经收到回应）时才把它置为当前时间；注释说，否则「我们等的其实一直是最早那个没被回复的 PING」，所以 SDOWN 计时从最早未回的 PING 算起，而不是最新一条。
- **`sentinelRefreshInstanceInfo` 对角色变化的反应**：主节点 INFO 里 runid 变了会记 `+reboot`，若配置了 `master-reboot-down-after-period` 就置 `SRI_MASTER_REBOOT`；副本 INFO 里若 `role` 变成 master 且它正是 `SRI_PROMOTED`，故障转移的 `WAIT_PROMOTION` 就被推进到 `RECONF_SLAVES`（靠回调推进，而不是状态机自己轮询）。
- **`sentinelVoteLeader` 的「已投票不反悔」**：同一 epoch 投过一次就不再改；收到更高 epoch 的请求会把 `sentinel.current_epoch` 抬高并刷配置、记 `+new-epoch`。别人投给我而我没投给任何人时，`failover_start_time` 会被重置成 `mstime() + rand()%SENTINEL_MAX_DESYNC`，强制留一段延迟再发起自己的故障转移。
- **`sentinelAskMasterStateToOtherSentinels` 的两个标志**：`SENTINEL_ASK_FORCED`（刚启动故障转移时强制立刻问一遍）与 `SENTINEL_NO_FLAGS`（平时按 `sentinel_ask_period` 节流）。
- **`sentinelTimer` 里与脚本有关的三步**：`sentinelRunPendingScripts`、`sentinelCollectTerminatedScripts`、`sentinelKillTimedoutScripts` 处理 `sentinel notification-script` 与 `client-reconfig-script` 一类外部脚本的调度与超时。它们不在本页链路里，但注意故障转移的每一步都会通过 `sentinelEvent` 触发它们。
- **`server.hz` 的随机化**：`sentinelTimer` 末尾 `server.hz = CONFIG_DEFAULT_HZ + rand() % CONFIG_DEFAULT_HZ` 让定时器频率在 10–20 Hz 之间抖动，避免所有哨兵持续同步地互相问「选我当 leader 吗」。

## 怎么实现的

### 一、驱动骨架与调度节奏

真实 caller 是 `src/server.c` 的 `serverCron`：它在哨兵模式下调 `sentinelTimer()`。`sentinelTimer` 做四件事：

1. `sentinelCheckTiltCondition()` —— TILT 模式检测。源码注释写明：两次定时器中断之间若出现**负的时间差**或**过大的时间差**就进入 TILT，列出的两种成因是「哨兵进程因各种原因被阻塞（负载过大、机器在 I/O 里冻结、进程被信号停止）」与「系统时钟被大幅改动」。注释同时说明：这两种情况下所有实例都会莫名其妙地显示超时和失败，于是宁可进入 TILT 等 `sentinel_tilt_period`（源码里初值为 `SENTINEL_PING_PERIOD * 30`，即 30000 毫秒）过去再行动——**TILT 期间仍然收集信息，只是不行动**。
2. `sentinelHandleDictOfRedisInstances(sentinel.masters)` —— 主体。
3. `sentinelRunPendingScripts()` / `sentinelCollectTerminatedScripts()` / `sentinelKillTimedoutScripts()` —— 脚本调度。
4. **随机化 tick 频率**：`server.hz = CONFIG_DEFAULT_HZ + rand() % CONFIG_DEFAULT_HZ`。源码注释解释：持续改变「定时器中断」的频率，让各哨兵互相失步；否则同一时刻启动的哨兵会一直同步地问「选我当 leader 吗」，结果谁也赢不了选举。

`sentinelHandleDictOfRedisInstances` 的函数体很短：遍历实例字典，对每个实例调 `sentinelHandleRedisInstance(ri)`；若该实例是主（`SRI_MASTER`），再**递归**调自己处理 `ri->slaves` 与 `ri->sentinels` 两个字典。它同时记一个 `switch_to_promoted`：当某个主的 `failover_state == SENTINEL_FAILOVER_STATE_UPDATE_CONFIG` 时把它记下；**整棵树遍历结束后**才调 `sentinelFailoverSwitchToPromotedSlave(switch_to_promoted)`。这个顺序很关键——切换主节点表会在遍历中途改数据结构，因此必须延后到遍历之外。

`sentinelHandleRedisInstance` 把工作明确分成两半：

- **MONITORING HALF**（对所有类型的实例）：`sentinelReconnectInstance(ri)` 与 `sentinelSendPeriodicCommands(ri)`。
- **ACTING HALF**：先判 TILT——若处于 TILT 且 `mstime()-sentinel.tilt_start_time < sentinel_tilt_period` 就直接返回；否则清 TILT 标记并记 `-tilt mode exited`。然后 `sentinelCheckSubjectivelyDown(ri)`。只有主节点才继续往下：`sentinelCheckObjectivelyDown(ri)` → `sentinelStartFailoverIfNeeded(ri)`（返回真则额外调 `sentinelAskMasterStateToOtherSentinels(ri, SENTINEL_ASK_FORCED)`）→ `sentinelFailoverStateMachine(ri)` → `sentinelAskMasterStateToOtherSentinels(ri, SENTINEL_NO_FLAGS)`。

### 二、探测侧：`sentinelSendPeriodicCommands`

函数体按顺序做这些事：

1. **链路不可用直接返回**：`ri->link->disconnected` 为真时立刻返回。
2. **挂起命令数上限**：`ri->link->pending_commands >= SENTINEL_MAX_PENDING_COMMANDS * ri->link->refcount` 时返回。`SENTINEL_MAX_PENDING_COMMANDS` 在 `src/sentinel.c` 里定义为 100。源码注释解释：不想因为某条链路工作不正常而吃掉大量内存；括号里还补了一句「反正这里有冗余保护——长时间的超时条件会导致链路被断开重连」。
3. **INFO 周期自适应**：默认 `info_period = sentinel_info_period`（源码静态初值 10000 毫秒，可由 `SENTINEL CONFIG SET` 改）。但如果本实例是**副本**，且它的主处于 O_DOWN 或故障转移进行中，或者它报告自己与主的链路已经断了（`ri->master_link_down_time != 0`），就把 `info_period` 降到 1000 毫秒。源码注释说明理由：这种状态下要密切监视副本，因为它们可能被别的哨兵或管理员提升为主；同时副本报告与主断开时也要更频繁地取 INFO，好拿到新鲜的断开时长。
4. **PING 周期**：`ping_period = ri->down_after_period`，若它大于 `sentinel_ping_period`（源码里 `SENTINEL_PING_PERIOD` 定义为 1000）就取后者。源码注释：每次「上次收到的 pong 比配置的下线时间还老」时 ping 一次，但 `down-after-milliseconds` 大于 1 秒时无论如何每秒 ping 一次。
5. **发 INFO**：只发给非哨兵实例（主与副本），条件是 `ri->info_refresh == 0`（从没取过）或距上次刷新超过 `info_period`。用 `redisAsyncCommand` 异步发，回调是 `sentinelInfoReplyCallback`；命令名经 `sentinelInstanceMapCommand(ri, "INFO")` 映射。
6. **发 PING**：条件是「距上次 pong 超过 `ping_period`」**且**「距上次 ping 超过 `ping_period/2`」——双重条件保证不会堆积 PING。`sentinelSendPing` 内部只在 `ri->link->act_ping_time == 0` 时把它置为本次 ping 时间，源码注释解释：只有收到上次 ping 的 pong 才更新活跃 ping 时间，否则技术上我们一直等待的是**最早那个没被回复的 ping**。这个字段正是下一步判定 SDOWN 的计时基准。
7. **发 hello**：距上次发布超过 `sentinel_publish_period`（源码初值 2000 毫秒）时调 `sentinelSendHello(ri)`。

`sentinelSendHello` 向 `__sentinel__:hello` 通道（`SENTINEL_HELLO_CHANNEL`）PUBLISH 一个逗号分隔的负载，格式由源码注释给出：`sentinel_ip,sentinel_port,sentinel_runid,current_epoch,master_name,master_ip,master_port,master_config_epoch`。这个 hello 一举两得：既让其他哨兵发现本哨兵，也让它们知道本哨兵当前认为的主是谁。

`sentinelInstanceMapCommand` 是命令名重映射：若实例有 `ri->master`（副本与哨兵都有）就先把实例替换成它的主，再从 `ri->renamed_commands` 字典查该命令的重命名版本，查不到则返回原名。效果是——发给哨兵对端的 `INFO` 会被改写成 `SENTINEL INFO`，`SENTINEL IS-MASTER-DOWN-BY-ADDR` 同理。哨兵间协议与普通实例协议因此共用同一条连接与同一个回调框架。

### 三、判定侧：`sentinelCheckSubjectivelyDown`

函数体三段：

**第一段：算 elapsed。** `ri->link->act_ping_time` 非零时 `elapsed = mstime() - ri->link->act_ping_time`（在等 pong 的时长）；否则若链路已断开，`elapsed = mstime() - ri->link->last_avail_time`（上次链路可用到现在）；两者都没有则 `elapsed` 保持 0。

**第二段：低活性链路主动重连。**

- **命令链路**：链路存在、连接时长已超过 `sentinel_min_link_reconnect_period`（源码初值 15000 毫秒）、有挂起的 ping、并且「挂起 ping 的等待时间超过 `down_after_period/2`」**且**「距上次 pong 也超过 `down_after_period/2`」——满足就 `instanceLinkCloseConnection` 关掉命令链路。源码注释称之为「检测到链路活跃度低，需要重连」。
- **Pub/Sub 链路**：链路存在、连接时长超过 `sentinel_min_link_reconnect_period`、且 Pub/Sub 通道上超过 `sentinel_publish_period*3` 没有活动——同样主动关闭。

这一段的意义是：**不等到判定下线**就主动断链，让重连逻辑立刻开始工作。代价是可能反复重建连接，但 `sentinelReconnectInstance` 里有 `if (now - ri->link->last_reconn_time < sentinel_ping_period) return;` 兜底，重连至少间隔一个 ping 周期。

**第三段：更新 SDOWN 标记。** 三个条件任一成立即认为主观下线：

- `elapsed > ri->down_after_period`（不回话超过下线时间；源码里 `sentinel_default_down_after` 初值为 30000 毫秒）。
- 本实例被认为是主，但它报告自己是**副本**，且这种报告持续的时间超过 `down_after_period + sentinel_info_period*2`。源码注释说明：需要「足够长到满足 down_after_period，再加上拿到两次 INFO 报告的时间」。
- 本实例带 `SRI_MASTER_REBOOT` 标记（主重启），且从 `master_reboot_since_time` 起超过 `ri->master_reboot_down_after_period`。这个标记来自 INFO 解析：主节点的 runid 变了（触发 `+reboot` 事件）且配置了 `master-reboot-down-after-period` 时置位。

刚变成 SDOWN 时记 `+sdown` 事件并记 `s_down_since_time`；不再是 SDOWN 时记 `-sdown`，并同时清掉 `SRI_SCRIPT_KILL_SENT` 标记。

### 四、客观下线与故障转移

**ODOWN 是弱 quorum。** `sentinelCheckObjectivelyDown` 只在本哨兵认为主已 SDOWN 时才开始数票：本哨兵自己算 1 票，再遍历 `master->sentinels` 数带 `SRI_MASTER_DOWN` 标记的哨兵；票数达到 `master->quorum` 就置 `SRI_O_DOWN`。源码注释明确写道：ODOWN 是弱 quorum，只意味着「在某个时间范围内有足够多的哨兵报告它不可达」；由于消息可能延迟，**对 N 个实例同时就下线状态达成一致并没有强保证**。

**票从哪来。** `sentinelAskMasterStateToOtherSentinels` 向其他哨兵发 `SENTINEL IS-MASTER-DOWN-BY-ADDR <addr> <port> <epoch> <leader>`，回复由 `sentinelReceiveIsMasterDownReply` 处理：回复数组首项为 1 就置 `SRI_MASTER_DOWN`，为 0 就清掉；回复里带具体 runid（不是 `*`）说明对方投了票，把 `leader` 与 `leader_epoch` 记下来。另一个哨兵的状态超过 `sentinel_ask_period*5`（源码初值 1000 毫秒，即 5 秒）没更新，就清掉它的 `SRI_MASTER_DOWN` 标记。

**启动条件。** `sentinelStartFailoverIfNeeded` 的三个前置条件由源码注释逐条列出：主必须处于 O_DOWN；没有故障转移正在进行；上一次尝试距今不足 `failover_timeout*2`（源码里 `sentinel_default_failover_timeout` 初值为 `60*3*1000`，即 3 分钟）。注释补充：我们还不知道能不能赢得选举，所以可能启动了故障转移却最终无法行动。

`sentinelStartFailover` 做四件事：状态置 `SENTINEL_FAILOVER_STATE_WAIT_START`、置 `SRI_FAILOVER_IN_PROGRESS` 标记、`failover_epoch = ++sentinel.current_epoch`、记 `+new-epoch` 与 `+try-failover` 事件；并把 `failover_start_time` 设为 `mstime()+rand()%SENTINEL_MAX_DESYNC`（源码里 `SENTINEL_MAX_DESYNC` 定义为 1000）——**随机延迟**是避免多个哨兵同时发起故障转移的经典手法。

**六个状态的故障转移状态机**（`sentinelFailoverStateMachine`）：

1. `WAIT_START` → `sentinelFailoverWaitStart`：用 `sentinelGetLeader(ri, ri->failover_epoch)` 判断自己是不是本轮 leader。不是 leader 且不是强制故障转移时，最多等到 `min(sentinel_election_timeout, failover_timeout)`（源码里 `sentinel_election_timeout` 初值 10000 毫秒）就记 `-failover-abort-not-elected` 并 `sentinelAbortFailover`。
2. `SELECT_SLAVE` → `sentinelFailoverSelectSlave`：用 `sentinelSelectSlave` 选候选。选不到就记 `-failover-abort-no-good-slave` 并中止；选到就打 `SRI_PROMOTED` 标记、记 `+selected-slave`，进入下一状态。`sentinelSelectSlave` 的筛选条件由源码注释逐条列出：不能是 S_DOWN / O_DOWN / 断连；上次回 pong 距今不超过 `sentinel_ping_period*5`；`info_refresh` 距今不超过有效期（主在 SDOWN 时用 `sentinel_ping_period*5`，否则用 `sentinel_info_period*3`）；`master_link_down_time` 不超过 `(now - master->s_down_since_time) + down_after_period*10`——源码注释自嘲这「基本算是黑魔法」，但给出的思路是：主从我们看已经不可用，副本可能落后，但不该落后太久；最后 `slave_priority` 不能为 0，否则直接淘汰。候选之间的排序键在 `compareSlavesForPromotion` 里：先 `slave_priority` 小的，再 `slave_repl_offset` 大的，最后 runid 字典序小的；runid 为 NULL 视为最大（源码注释说这是为兼容不报 runid 的老版本）。
3. `SEND_SLAVEOF_NOONE` → `sentinelFailoverSendSlaveOfNoOne`：给提升目标发 `SLAVEOF NO ONE`。源码注释解释：回复不检查，改为**间接观察**——下一次 INFO 里的 role 变成 master 就算成功。目标此时断连就原地重试，直到超过 `failover_timeout` 才记 `-failover-abort-slave-timeout`。
4. `WAIT_PROMOTION` → `sentinelFailoverWaitPromotion`：同样只处理超时；推进到下一状态靠 INFO 回调里发现 role 变化。
5. `RECONF_SLAVES` → `sentinelFailoverReconfNextSlave`：给尚未重配的副本发 `SLAVEOF <新主>`，并发数受 `master->parallel_syncs` 限制（源码里 `SENTINEL_DEFAULT_PARALLEL_SYNCS` 初值为 1）。已发出但超过 `sentinel_slave_reconf_timeout`（源码初值 10000 毫秒）仍无进展的副本会被直接标记为 `SRI_RECONF_DONE`——源码注释解释：Sentinel 之后会把这个副本识别为配置错误并再修一次。
6. `UPDATE_CONFIG` → `sentinelFailoverSwitchToPromotedSlave`：记 `+switch-master` 事件，然后 `sentinelResetMasterAndChangeAddress` 把主表里的条目换成被提升的副本。

**改配置靠一个事务。** `sentinelSendSlaveOf` 发的是 MULTI 事务，源码注释列出事务里做的四件事：按指定 host/port 重配实例、`CONFIG REWRITE` 把新配置写到磁盘、断开所有其他客户端（但不发这条命令的连接除外）以触发客户端重连时的「问主」协议。注释还说明：**不检查这些命令的回复**，改为在下一次 INFO 输出里观察效果。

### 五、退化与中止路径

- **TILT 模式**：跳过整个 ACTING HALF（不判下线、不做故障转移），但 MONITORING HALF 照常运行——数据照收，动作不做。
- **主动断链**：`sentinelCheckSubjectivelyDown` 里的 `instanceLinkCloseConnection` 关掉连接后，由 `sentinelReconnectInstance` 在后续轮次重建，重建节奏受 `sentinel_ping_period` 约束。
- **故障转移中止**共有四条真实路径：不是 leader（`-failover-abort-not-elected`）、选不到合格副本（`-failover-abort-no-good-slave`）、提升目标断连或等待提升超时（`-failover-abort-slave-timeout`）、以及副本重配超时后的强制收尾（`+failover-end-for-timeout`）。`sentinelAbortFailover` 有前置断言：**只能在「被提升的副本确认切换之前」中止**（`failover_state <= SENTINEL_FAILOVER_STATE_WAIT_PROMOTION`），之后只能让它跑完或超时。
- **选副本失败时没有第二候选重试**：源码里 `sentinelFailoverSelectSlave` 在 `slave == NULL` 时直接中止整个故障转移，并不回到选举重来。

## 一次操作里数据怎么变

### 从 SDOWN 到 +switch-master：两个副本的场景

主节点 M、副本 R1（priority 100，偏移 1000）、R2（priority 100，偏移 900）与三个哨兵。某个哨兵轮到 T 时刻：

1. `sentinelCheckSubjectivelyDown`：`act_ping_time` 距现在已 31 秒 > `down_after_period`（30 秒），置 `SRI_S_DOWN`，记 `+sdown`，`s_down_since_time = T`。
2. `sentinelCheckObjectivelyDown`：本哨兵 1 票，加上收到过它 `IS-MASTER-DOWN` 回复为 1 的另一个哨兵，共 2 票 ≥ `quorum 2`，置 `SRI_O_DOWN`，记 `+odown`。
3. `sentinelStartFailoverIfNeeded`：三个条件都满足，调 `sentinelStartFailover`——`failover_state = WAIT_START`、`flags |= SRI_FAILOVER_IN_PROGRESS`、`failover_epoch = ++current_epoch`、`failover_start_time = mstime() + rand()%1000`，并记 `+new-epoch`、`+try-failover`。
4. `sentinelFailoverWaitStart`：调 `sentinelGetLeader(ri, failover_epoch)` 统计其它哨兵上报的 leader（只算 `leader_epoch == 当前 epoch` 的），得出获胜者并看是不是自己。不是自己且没到 `min(election_timeout 10s, failover_timeout)` 就等；超时记 `-failover-abort-not-elected` 并 `sentinelAbortFailover`（断言：只能在 `WAIT_PROMOTION` 及之前中止）。
5. 赢了：进入 `SELECT_SLAVE`，`sentinelSelectSlave` 过滤出「不 SDOWN/ODOWN、link 未断、最近 `sentinel_ping_period*5` 内回过 pong、INFO 新鲜、`master_link_down_time` 不超过 `(now - s_down_since_time) + down_after_period*10`、`slave_priority != 0`」的副本，用 `compareSlavesForPromotion` 排序（priority 小的先；相同比复制偏移，大的先；再比 runid）。这里 R1 优先级相同、偏移更大，胜出。
6. `SEND_SLAVEOF_NOONE`：`sentinelSendSlaveOf(R1, NULL)` 发一个 MULTI 事务——`SLAVEOF NO ONE`、`CONFIG REWRITE`、`CLIENT KILL TYPE normal` 与 `CLIENT KILL TYPE pubsub`、`EXEC`；**不检查回复**，只在下一次 INFO 里看 role 是否变成 master。进入 `WAIT_PROMOTION`，超时 `failover_timeout` 记 `-failover-abort-slave-timeout`。
7. `RECONF_SLAVES`：给 R2 发 `SLAVEOF <R1 host> <R1 port>`（并发受 `parallel_syncs` 限制，默认 1 个），打 `SRI_RECONF_SENT`；等 INFO 里它变成「R1 的副本」再打 `SRI_RECONF_DONE`；超过 `sentinel_slave_reconf_timeout` 没进展就强行当已完成（注释：之后哨兵会把它识别为配置错误再修）。全部重配完或超时（`+failover-end-for-timeout`）后状态进 `UPDATE_CONFIG`。
8. 整棵树遍历结束后 `sentinelFailoverSwitchToPromotedSlave(master)`：记 `+switch-master` 事件，`sentinelResetMasterAndChangeAddress(master, R1.hostname, R1.port)` 把主表里的地址换成被提升者，并按新的拓扑重建 `slaves`/`sentinels`。
### 一次选举：三个哨兵各自怎么数票

假设三个哨兵 M、S1、S2 都知道彼此。S1 发起 `sentinelStartFailover` 后进入 `WAIT_START`，每轮 `sentinelTimer` 的 `sentinelFailoverWaitStart` 调 `sentinelGetLeader(ri, failover_epoch)`：先建一个「候选人 runid → 票数」的字典，遍历 `master->sentinels`，只统计 `ri->leader != NULL && ri->leader_epoch == sentinel.current_epoch` 的那些哨兵上报的 leader；然后找出票数最多者。S1 自己还没投过票：有别人领先就投领先者，没人领先就投自己（`sentinelVoteLeader` 只在「本 epoch 还没投过且 epoch 不小于记录」时写票，并把 `leader`/`leader_epoch` 记下来）。最后检查两条：`max_votes >= voters/2+1`（voters 是「已知哨兵数 + 自己」）且 `max_votes >= master->quorum`；任一不满足就返回 NULL，本轮继续等，直到超过 `min(election_timeout, failover_timeout)` 才放弃。同一时刻，别的哨兵收到的 `IS-MASTER-DOWN-BY-ADDR` 请求里 leader 参数的取值由 `master->failover_state` 决定：只有正在故障转移的哨兵才把 `sentinel.myid` 填进去（等于向对方索票），否则填 `*`（只问下线状态不投票）。这样「谁在发起」就随请求传播出去，其他哨兵按同样的规则把自己的一票投给它。

## 边界与常见误解

1. **「Sentinel 挂了整个 Redis 就挂了」——不是。** 哨兵只是监控与故障转移的决策者；它的故障只影响检测能力，不影响数据面。反过来，哨兵们之间没有共识协议，网络分区时可能各自选出不同的主。
2. **「SDOWN 就是主挂了」——不是。** `SRI_S_DOWN` 是单个哨兵的本地判断（`elapsed > down_after_period` 等三条件之一）。真正触发故障转移的是 `SRI_O_DOWN`：主自己已 SDOWN，且（本哨兵 + 标记 `SRI_MASTER_DOWN` 的其他哨兵）达到 `quorum`。源码注释说 ODOWN 是**弱 quorum**：消息延迟下不保证所有哨兵同一时刻一致。
3. **「quorum 也是选举的票数」——不是。** 客观下线的票数看 `master->quorum`；选出 leader 要**绝对多数** `voters/2+1`（voters = 已知哨兵数 + 1）且不少于 `master->quorum`（`sentinelGetLeader` 里两条判断）。`quorum` 设置的是判定下线所需票数，不是写仲裁的硬门槛。
4. **「多个哨兵会同时发起故障转移」——不会完全同时。** `sentinelStartFailover` 把 `failover_start_time` 设为 `mstime() + rand()%SENTINEL_MAX_DESYNC`（1000 毫秒内的随机），`sentinelTimer` 还随机化 `server.hz` 让各哨兵失步；即使同时开始，也只有拿到多数票的那个能走出 `WAIT_START`。
5. **「哨兵会检查 SLAVEOF 的回复」——不检查。** `sentinelSendSlaveOf` 发的 MULTI 事务的回复都走 `sentinelDiscardReplyCallback` 被丢弃；只是观察下一次 INFO 里的 `role`（`role_reported`）变化来推断成功。
6. **「SDOWN 判定只看 PING」——不完全是。** `elapsed` 在 `act_ping_time` 为 0（没挂起 ping）且链路断开时用 `last_avail_time`；还有两个附加条件：看起来是主但报告自己是副本持续超过 `down_after_period + info_period*2`，以及主重启标记（`SRI_MASTER_REBOOT`）持续超过 `master-reboot-down-after-period`。
7. **「INFO 每 10 秒一条」——常态如此，但会自适应降到 1 秒**：当该实例是副本、其主处于 O_DOWN 或故障转移中、或副本自报 `master_link_down_time != 0` 时。
8. **「选副本失败会换一个候选重试」——不会。** `sentinelFailoverSelectSlave` 拿到 NULL 直接记 `-failover-abort-no-good-slave` 并中止本轮故障转移；没有第二轮。
9. **「PING 周期就是 down-after-milliseconds」——被钳到 1 秒。** `ping_period = min(ri->down_after_period, sentinel_ping_period)`，并且还要 `now - last_pong_time > ping_period` 且 `now - last_ping_time > ping_period/2` 才发。
10. **「TILT 时什么都停」——不是全停。** TILT 期间只跳过 ACTING HALF（不判下线、不故障转移），MONITORING HALF 照常运行——数据照收，动作不做。触发条件是两次 `sentinelTimer` 的间隔为负或超过 `sentinel_tilt_trigger`（源码注释里点名两种原因：进程被阻塞/系统时钟被大幅改动）。
11. **「故障转移可以随时中止」——不行。** `sentinelAbortFailover` 有断言 `failover_state <= SENTINEL_FAILOVER_STATE_WAIT_PROMOTION`：被提升的副本确认切换之后，只能让它跑完或超时收尾。

## 关键取舍

**源码事实：** 探测分 INFO / PING / PUBLISH 三种，各有独立周期与独立回调；INFO 只发给主与副本，不发给哨兵对端；PING 三类都发。**源码事实：** SDOWN 是纯本地的单个哨兵判断，ODOWN 是基于「其他哨兵报告过它不可达」的弱 quorum，源码注释明说不保证多个哨兵在同一时刻达成一致。**源码事实：** 候选副本筛选包含 `slave_priority`（为 0 即淘汰）、复制偏移与 `master_link_down_time` 上限，注释对这个上限自嘲是「黑魔法」。**源码事实：** 故障转移开始时间带随机抖动（`rand()%SENTINEL_MAX_DESYNC`），`sentinelTimer` 还随机化 `server.hz` 让哨兵互相失步。**源码事实：** `sentinelSendSlaveOf` 不检查命令回复，只观察 INFO 里的 role 变化。**源码事实：** 故障转移的中止只允许发生在提升确认之前。**源码事实：** TILT 模式用于应对时钟跳变与进程长时间阻塞，期间只收集信息不行动。**源码事实：** INFO 周期会自适应降到 1000 毫秒——当副本的主正处于 O_DOWN / 故障转移中，或副本报告自己与主断开时。

**架构推论：** 用「弱 quorum + 随机延迟 + 投票」代替共识协议，是把**可用性放在一致性前面**：多数派哨兵同意即可行动，不必等全体。代价是网络分区时可能出现两个独立的故障转移、各自提升不同的副本，Redis 并不提供自动消解这种双主的机制，只能靠 `SENTINEL RESET` 或人工介入。**架构推论：** 「不看命令回复、只看 INFO 里的状态变化」是一种**最终状态驱动**的控制方式：被控端不需要理解哨兵协议（`SLAVEOF` 是普通 Redis 命令），代价是每一次状态推进都要等一个 INFO 周期，故障转移的耗时下限由此决定。**架构推论：** TILT 模式是防御性设计：宁可暂时什么都不做，也不要在时钟跳变时做出错误的故障转移决定——这是把「误判下线导致双主」的代价看得比「晚几十秒恢复」更高。**架构推论：** 用「命令链路 + Pub/Sub 链路」两条连接分别承载控制流与 hello 广播，使得 hello 的丢包不会阻塞 INFO/PING 的探测，代价是每个被监控实例要维护两条连接、连接数翻倍。**架构推论：** 把主从角色的切换做成普通 Redis 命令（SLAVEOF / CONFIG REWRITE / CLIENT KILL）而非私有协议，让哨兵可以监控任何兼容的 Redis 实例；代价是无法要求被控端做「原子切换」，只能分步下发再靠 INFO 观测收敛。

**源码事实：** 探测分 INFO / PING / PUBLISH 三种，各有独立周期与独立回调；INFO 只发给主与副本，不发给哨兵对端；PING 三类都发。**源码事实：** SDOWN 是纯本地的单个哨兵判断，ODOWN 是基于「其他哨兵报告过它不可达」的弱 quorum，源码注释明说不保证多个哨兵在同一时刻达成一致。**源码事实：** 选主用**绝对多数**且不少于 `quorum`（`sentinelGetLeader` 两个条件都查）。**源码事实：** 候选副本筛选包含 `slave_priority`（为 0 即淘汰）、复制偏移与 `master_link_down_time` 上限，比较函数 `compareSlavesForPromotion` 先 priority 再偏移再 runid。**源码事实：** 故障转移开始时间带随机抖动（`rand()%SENTINEL_MAX_DESYNC`），`sentinelTimer` 还随机化 `server.hz` 让哨兵互相失步。**源码事实：** `sentinelSendSlaveOf` 不检查命令回复，只观察 INFO 里的 role 变化。**源码事实：** 故障转移的中止只允许发生在提升确认之前。**源码事实：** TILT 模式用于应对时钟跳变与进程长时间阻塞，期间只收集信息不行动。**源码事实：** INFO 周期会自适应降到 1000 毫秒——当副本的主正处于 O_DOWN / 故障转移中，或副本报告自己与主断开时。

**架构推论：** 用「弱 quorum + 随机延迟 + 投票」代替共识协议，是把**可用性放在一致性前面**：多数派哨兵同意即可行动，不必等全体。代价是网络分区时可能出现两个独立的故障转移、各自提升不同的副本，Redis 并不提供自动消解这种双主的机制，只能靠 `SENTINEL RESET` 或人工介入。**架构推论：** 「不看命令回复、只看 INFO 里的状态变化」是一种**最终状态驱动**的控制方式：被控端不需要理解哨兵协议（`SLAVEOF` 是普通 Redis 命令），代价是每一次状态推进都要等一个 INFO 周期，故障转移的耗时下限由此决定。**架构推论：** TILT 模式是防御性设计：宁可暂时什么都不做，也不要在时钟跳变时做出错误的故障转移决定——这是把「误判下线导致双主」的代价看得比「晚几十秒恢复」更高。**架构推论：** 用「命令链路 + Pub/Sub 链路」两条连接分别承载控制流与 hello 广播，使得 hello 的丢包不会阻塞 INFO/PING 的探测，代价是每个被监控实例要维护两条连接、连接数翻倍。**架构推论：** 把主从角色的切换做成普通 Redis 命令（SLAVEOF / CONFIG REWRITE / CLIENT KILL）而非私有协议，让哨兵可以监控任何兼容的 Redis 实例；代价是无法要求被控端做「原子切换」，只能分步下发再靠 INFO 观测收敛。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/sentinel.c` | `sentinelHandleDictOfRedisInstances` | 遍历全部被监控实例（主 → 副本 → 哨兵递归），并在整棵树遍历结束后执行切换到新主 |
| `src/sentinel.c` | `sentinelSendPeriodicCommands` | 探测侧：按自适应周期发 INFO / PING / PUBLISH hello，并限制挂起命令数 |
| `src/sentinel.c` | `sentinelCheckSubjectivelyDown` | 判定侧：低活性链路主动断开重连，以及 SDOWN 标记的置位与清除 |
| `src/sentinel.c` | `sentinelTimer` / `sentinelHandleRedisInstance` / `sentinelCheckTiltCondition` | 定时器入口：TILT 检测、随机化 `server.hz`；单个实例先监控半段（重连 + 周期命令）再行动半段（SDOWN / ODOWN / 状态机） |
| `src/sentinel.c` | `sentinelCheckObjectivelyDown` / `sentinelAskMasterStateToOtherSentinels` / `sentinelReceiveIsMasterDownReply` | 客观下线计票：本哨兵已在 SDOWN 才数票；`SENTINEL IS-MASTER-DOWN-BY-ADDR` 询问其他哨兵并解析其回复 |
| `src/sentinel.c` | `sentinelStartFailoverIfNeeded` / `sentinelStartFailover` / `sentinelFailoverStateMachine` | 启动故障转移的三个前提与随机抖动；六状态状态机的分发 |
| `src/sentinel.c` | `sentinelGetLeader` / `sentinelVoteLeader` / `sentinelSelectSlave` / `compareSlavesForPromotion` | leader 选举（绝对多数且不少于 quorum）与候选副本过滤、排序 |
| `src/sentinel.c` | `sentinelSendSlaveOf` / `sentinelFailoverWaitPromotion` / `sentinelFailoverReconfNextSlave` / `sentinelFailoverDetectEnd` | 用 MULTI 事务下发 `SLAVEOF`/`CONFIG REWRITE`/`CLIENT KILL`；等待提升与重配下发，全部完成或超时后进入 `UPDATE_CONFIG` |
| `src/sentinel.c` | `sentinelSendHello` / `sentinelSendPing` / `sentinelInfoReplyCallback` / `sentinelRefreshInstanceInfo` | hello 负载的 8 个字段与发布周期；PING 的计时与 INFO 回包解析 |

## 参考

- [Redis 源码：sentinel.c](https://github.com/redis/redis/blob/unstable/src/sentinel.c)
- [Redis 文档：Sentinel](https://redis.io/docs/latest/operate/oss_and_stack/management/sentinel/)
- [Redis 文档：Sentinel 作为分布式系统与故障转移](https://redis.io/docs/latest/operate/oss_and_stack/management/sentinel/#sentinel-as-a-distributed-system)
- [Redis 命令：ROLE](https://redis.io/docs/latest/commands/role/)
- [Redis 命令：SENTINEL](https://redis.io/docs/latest/commands/sentinel/)
- [Redis 命令：SENTINEL IS-MASTER-DOWN-BY-ADDR](https://redis.io/docs/latest/commands/sentinel-is-master-down-by-addr/)

## 与主核 / AI 的关系

Sentinel 提供了三样可以借鉴的东西。一是**两级下线判定**：本地主观判断（SDOWN）先行、分布式确认（ODOWN）随后，把「我这边连不上」和「大家都连不上」分开，避免单点网络抖动触发切换；主核若做多副本角色切换，同样需要这层区分。二是**最终状态驱动而非命令回复驱动**：它不检查 `SLAVEOF` 的回复，而是靠下一次 INFO 里 role 的变化来判断成功，这种方式能作用于任何兼容实例；代价是每一步推进都要付一个观测周期，主核若要求更快收敛，就得引入带版本号的显式确认。三是**时钟异常的防御**：TILT 模式说明在依赖超时的控制系统里，**时钟本身是需要被监控的输入**——主核的租约过期、连接超时、复制延迟判定全都建立在时钟上，时钟跳变会直接放大成误判。

AI 侧若用 Redis Sentinel 托管向量缓存的主从，读路径上要注意两件事：一是 Sentinel 只保证**主从角色**的高可用，它切换的是「谁是主」，不会帮你做向量索引的分片；二是故障转移期间副本被提升时使用的是它自己的复制偏移，被提升副本上缺失的那段增量数据需要由新主补齐，若客户端在切换窗口内写入，**这部分数据可能在切换完成前处于不可读状态**。因此向量检索这类强一致读的场景，不应把「连到当前主」当作强一致保证——必须显式处理写后立即读（read-your-writes）与切换窗口内的降级路径。

补充一点对 AI 系统的含义：哨兵切换期间（从判定下线到 `+switch-master` 广播之间），被提升副本上缺失的那段增量数据要由新主补齐，客户端在这个窗口里读到的可能是旧状态。若向量缓存被用于在线检索、并且要求「刚写入的向量马上可查」，切换窗口内必须退化为读主库或重试，而不是假设哨兵一发现就完成了主从切换——这中间的耗时由 `down-after-milliseconds`、选举与多个 INFO 周期共同决定。
