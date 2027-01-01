---
project: postgres
feature: event-triggers
page_type: feature
schema_version: 2
refs:
  - path: src/backend/commands/event_trigger.c
    symbols: [CreateEventTrigger, EventTriggerDDLCommandStart, EventTriggerInvoke, filter_event_trigger]
---

# 事件触发器

<figure class="wiki-viz" data-viz="postgres-k11-event-triggers" data-kind="flow-chart" data-title="事件触发器"></figure>

## 一句话职责


事件触发器在 DDL 语句前后按事件名与命令标签筛选已注册的触发函数，并在独立内存上下文中依次调用它们。

讲事件触发器：五个事件与捕获点、pg_event_trigger 的字段、CreateEventTrigger 的校验（超级用户、事件、tag、函数返回类型）、两道总开关、filter_event_trigger 的过滤、EventTriggerInvoke 的调用与命令计数器、runlist 与事件缓存失效的考量。

## 先讲个场景

DML 触发器（`BEFORE INSERT ON t FOR EACH ROW`）挂在**某张表**上，在行被插入/更新/删除时触发。事件触发器（event trigger）不一样：它注册在**数据库**级别，按「DDL 事件」触发 —— `CREATE EVENT TRIGGER audit_ddl ON ddl_command_end WHEN tag IN ('CREATE TABLE', 'ALTER TABLE') EXECUTE FUNCTION audit_fn()`。它能在 DDL 执行之前（`ddl_command_start`）或之后（`ddl_command_end`）调用一个函数，还能在删除对象时（`sql_drop`）、重写表时（`table_rewrite`）、以及用户登录时（`login`）触发。

典型用途是审计（记录谁在什么时候执行了什么 DDL）、拒绝某些 DDL（在 `ddl_command_start` 里抛错就能阻止命令）、对象删除后的清理、统计表的改写、登录审计。注册信息存在 `pg_event_trigger`：名字、事件、所有者、函数 OID、启用状态（`evtenabled`：origin/disabled/always/replica）与可选的标签数组。

实现上，`ProcessUtility`（DDL 分派层，见 j03）在调用真正的 DDL 命令前后会调 `EventTriggerDDLCommandStart`/`EventTriggerDDLCommandEnd`；删除路径调 `EventTriggerSQLDrop`；重写路径调 `EventTriggerTableRewrite`；登录时调 `EventTriggerOnLogin`。每个入口都是「查事件缓存 → 按复制角色与标签过滤 → 得到函数 OID 列表 → 依次调用」。只有**超级用户**能创建事件触发器（源码注释解释了原因：开放给库所有者会带来明显的提权风险）。

## 数据结构长什么样


### `pg_event_trigger` 与 `EventTriggerData`

系统目录 `pg_event_trigger` 的一行是一个事件触发器：`evtname`（名字）、`evtevent`（事件名：`ddl_command_start`、`ddl_command_end`、`sql_drop`、`table_rewrite`、`login` 之一）、`evtowner`（所有者 OID）、`evtfoid`（要调用的函数 OID）、`evtenabled`（启用状态：`'O'` = origin、`'D'` = disabled、`'A'` = always、`'R'` = replica）、`evttags`（`text[]`，标签集合；NULL 表示不过滤）。在内存里 `EventTriggerData`（传给触发函数的上下文，`trigdata`）有：`type`（`T_EventTriggerData`）、`event`（事件名）、`tag`（命令标签）、`fnoid`（函数 OID）、`result` 等字段。触发函数签名固定为 `event_trigger` 返回类型（`EVENT_TRIGGEROID`），不接收参数、不接收行 —— 它通过 `EventTriggerData` 这个上下文指针知道「是哪个事件、哪个命令标签」。

### 事件缓存：`EventCacheLookup`

对 `pg_event_trigger` 的查询做了一份按事件索引的缓存（`event_triggers` 的 `EvtCache` 哈希/列表）：`EventTriggerCacheInit` 在需要时从 `pg_event_trigger` 读取所有启用的条目，按 `evtevent` 分组；`EventCacheLookup(event)` 返回该事件的候选列表。缓存随 `pg_event_trigger` 的变化（`CacheRegisterRelcacheCallback` 或 `CacheRegisterSyscacheCallback` 之类）而重建。源码有一个细节：缓存构建会 **排序**（`qsort`）候选条目，以便对 `CREATE EVENT TRIGGER` 的标签校验与运行时的标签校验「两个控制点一致」（断言里会校验）。另外 `currentEventTriggerState` 是每个事务的状态：记录「本次 DDL 是否建立了事件触发器状态」（哪些事件在本次命令中需要触发）—— 若一开始没有相关的事件触发器，就不会建立这个状态，于是中途新建的触发器在本次命令里也不会被调用。

### `runlist` 与 `cachelist` 的区别

`EventTriggerCommonSetup` 从 `EventCacheLookup` 拿到的 `cachelist` 是一个「指向缓存里的条目」的列表；它**不直接持有这些指针去调用函数**，而是先过滤出 `fnoid` 并复制成 `runlist`（`List` of `Oid`）。原因是：一旦开始调用触发器函数，函数内部可能执行 DDL，导致事件缓存失效（旧条目被释放），此时如果还在遍历 `cachelist` 的指针就会指向垃圾。所以「形成 `runlist`」被刻意放在「接触任何 catalog 之前」。`runlist` 为空时就不再构造 `EventTriggerData`、也不调用任何函数。

### `currentEventTriggerState`：一次命令内的事件状态

`currentEventTriggerState` 是一个事务级的全局指针（`EventTriggerState *`），在一条 DDL 命令开始时由 `EventTriggerDDLCommandStart` 建立（前提是 `ddl_command_start` 有匹配的触发器），并在该命令的 `ddl_command_end` 结束时清理。它里面记着：`ddl_command_start`/`ddl_command_end`/`sql_drop`/`table_rewrite` 这几个事件在本次命令里是否「值得触发」（`events` 位掩码 + `event_trigger_enabled` 等）；`ddl_command_end` 与 `sql_drop` 检查它是否存在，不存在则不执行 —— 因为若一开始就没有相关触发器，中途新建的触发器也就不该执行，且 `pg_event_trigger_ddl_commands` 需要状态才能工作。这个状态有 `in_use` 与 `in_temp_list` 之类标记，`EventTriggerSQLDropAddObject` 会往它里面的 `SQLDropObject` 链表加被删对象（`pg_event_trigger_dropped_objects` 读它）。

### `TableRewriteState`：表重写事件的数据

`table_rewrite` 事件的参数由 `TableRewriteState` 保存：当前正在重写的表 OID、原因（`TableRewriteReason`：`REWRITE_ALTER_COLUMN_TYPE`、`REWRITE_ADD_COLUMN_DEFAULT`、`REWRITE_ALTER_COLUMN_STORAGE`、`REWRITE_ALTER_COLUMN_COMPRESSION` 等）、旧的列数（`TableRewriteState.old_natts`）与「是否还有更多重写」（`more_rw`，一个表可能因多个子命令被多次重写）。触发函数用 `pg_event_trigger_table_rewrite_oid()`、`pg_event_trigger_table_rewrite_reason()` 读这些。`ALTER TABLE` 的重写可能由 `ATRewriteTable` 之类的路径发起（见 j04 的 ALTER 流程），在重写表数据前调用 `EventTriggerTableRewrite`。

### `SQLDropObject`：一次删除中的每个对象

`SQLDropObject` 是一个链表节点：`classid`（对象目录的 OID）、`objid`、`objsubid`、`object_type`（如 `table`、`index`、`view`、`function`）、`schema_name`、`object_name`、`object_identity`（带引号的完全限定名）、`address_names`/`address_args`（对象身份的「地址」表示，用于 `pg_event_trigger_dropped_objects()` 的 `address_names` 数组列）、`original`（是否原始目标，而非级联删除的间接对象）、`normal`（是否正常删除，而非 `DROP ... IF EXISTS` 跳过之类）、`is_temporary`（是否临时表）。`EventTriggerSQLDropAddObject` 在删除路径里为每个被删对象追加；`EventTriggerSQLDrop` 把 `currentEventTriggerState->SQLDropList` 挂给 `pg_event_trigger_dropped_objects` 的函数读取。

## 机制是什么


与挂在单张表上的 DML 触发器不同，事件触发器注册在数据库级，按“事件”（`ddl_command_start`、`ddl_command_end`、`sql_drop`、`table_rewrite`、`login`）以及可选的命令标签集合来匹配。注册信息存在 `pg_event_trigger`：名字、事件、所有者、函数 OID、启用状态与标签数组。执行前由事件缓存给出该事件的候选条目，再按会话复制角色与标签集过滤，最后形成待调用函数 OID 列表。

本机制负责注册校验、事件捕获点的套接字式派发、按标签与复制角色过滤、函数调用以及事件之间的命令计数器推进。它不负责 DDL 语句本身的解析与执行、不负责对象删除列表的收集（那在依赖与删除路径中完成，本机制只消费结果）、也不负责触发函数内部的语言级语义。事件触发器也明确不支持针对事件触发器自身以及若干全局对象类型，避免自我递归与跨库生效问题。

事件触发器是「数据库级的 DDL 钩子」：`pg_event_trigger` 里每个条目把一个**事件**（`ddl_command_start`、`ddl_command_end`、`sql_drop`、`table_rewrite`、`login`）与一个**函数**关联，可选地加一个 **tag 集合**（`WHEN tag IN (...)`）过滤，并有一个启用状态（`evtenabled`）。执行时：入口函数（`EventTriggerDDLCommandStart` 等）先过两道总开关（单用户模式、`event_triggers` GUC）；然后 `EventTriggerCommonSetup` 从事件缓存取候选、得到命令标签、按 `SessionReplicationRole` 与标签集过滤成 `runlist`（纯函数 OID 列表）；最后 `EventTriggerInvoke` 在独立的「event trigger context」内存上下文里逐个 `fmgr_info` + `FunctionCallInvoke`，以 `EventTriggerData` 为上下文。只有超级用户能创建事件触发器。事件触发器不支持针对事件触发器自身的 DDL 与若干全局对象，避免递归与跨库问题。

## 怎么实现的


1. `CreateEventTrigger` 先做权限与命名校验：仅超级用户可创建（源码注释说明放开给库所有者会带来明显的提权风险）；`eventname` 必须是五个已知事件之一；`whenclause` 只接受 `tag` 一个过滤变量且不得重复。
2. 标签校验按事件分流：`ddl_command_start`/`ddl_command_end`/`sql_drop` 走 `validate_ddl_tags`，逐个标签用 `GetCommandTagEnum` 解析并要求 `command_tag_event_trigger_ok`；`table_rewrite` 走 `validate_table_rewrite_tags`；`login` 事件则直接报“不支持标签过滤”。
3. 名字重复与函数契约随后校验：`SearchSysCache1(EVENTTRIGGERNAME, ...)` 命中即报对象已存在；`LookupFuncName` 找到函数后必须确认返回类型是 `EVENT_TRIGGEROID`。通过后由 `insert_event_trigger_tuple` 写入 `pg_event_trigger`，默认启用状态为 `TRIGGER_FIRES_ON_ORIGIN`，无标签时把 `evttags` 置 NULL。
4. 执行期先经过两道总开关：`EventTriggerDDLCommandStart` 在 `!IsUnderPostmaster` 或 `event_triggers` GUC 关闭时直接返回。源码注释给出两个理由：足够糟糕的事件触发器可能让数据库不可用并且无法自行关闭，此时单用户模式是逃生口；事件缓存构建依赖有序的系统表扫描，索引损坏时需要一种“事件触发器不参与”的模式来恢复。
5. `EventTriggerCommonSetup` 从 `EventCacheLookup(event)` 取候选列表，为空立即返回；再用 `EventTriggerGetTag` 得出命令标签（`login` 事件固定为 `CMDTAG_LOGIN`，其余由 `CreateCommandTag` 从语法树推断）。在断言构建里还会校验“这里见到的标签必须恰好是 `CREATE EVENT TRIGGER` 接受的那批”，注释说明这是为了防止两个控制点漂移。
6. 过滤通过 `filter_event_trigger` 完成：先按 `SessionReplicationRole` 判断，复制角色为 replica 时丢弃 `TRIGGER_FIRES_ON_ORIGIN` 的条目，否则丢弃 `TRIGGER_FIRES_ON_REPLICA` 的条目（源码注明到达这里时已不会看到 disabled 条目）；再按标签集判断，`tagset` 非空且不含当前标签即丢弃。通过者把 `fnoid` 追加进 `runlist`。
7. 形成 `runlist` 的过程被刻意放在“接触任何 catalog 之前”：源码注释说明一旦开始运行触发器或做任何触碰 catalog 的操作，缓存失效可能让 `cachelist` 指向垃圾，所以必须先复制出 OID 列表。`runlist` 为空则不再构造 `EventTriggerData`。
8. `EventTriggerInvoke` 建立名为 `event trigger context` 的独立内存上下文，逐个 `fmgr_info` 并 `FunctionCallInvoke`，把 `trigdata` 作为上下文指针传入且不传参数。第一个之后的每次调用前先 `CommandCounterIncrement`，使后一个触发器能看到前一个的效果；每次调用后 `MemoryContextReset`，最后切换回原上下文并删除临时上下文。入口处 `check_stack_depth` 防止递归事件触发器打爆栈。
9. 各事件在调用前后安排命令计数器：`ddl_command_start` 在调用后 `CommandCounterIncrement` 让触发器所做的改动对主命令可见；`ddl_command_end` 则在调用前先推进，让主命令的改动对触发器可见。`ddl_command_end` 与 `sql_drop` 还额外检查 `currentEventTriggerState`：若本次 DDL 开始时没有任何相关事件触发器，状态就不会建立，此时即便中途新建了触发器也不执行，否则触发器函数调用 `pg_event_trigger_ddl_commands` 会失败。

细节：**过滤的两个维度**。`filter_event_trigger` 先按 `SessionReplicationRole` 与 `evtenabled`（replica 角色时丢弃 `TRIGGER_FIRES_ON_ORIGIN`，否则丢弃 `TRIGGER_FIRES_ON_REPLICA`；disabled 条目根本不会进入缓存）；再按 `tagset`（`evttags`）判断当前标签是否在其中（为空表示不过滤）。**`runlist` 复制**：`EventTriggerCommonSetup` 从 `EventCacheLookup` 得到缓存的 `cachelist` 后，立刻遍历它把通过过滤的 `fnoid` 追加进一个新建的 `List`（`runlist`），之后不再触碰 `cachelist` 的指针 —— 因为调用触发器函数可能做 DDL 从而让事件缓存失效。**`EventTriggerInvoke` 的内存管理**：先 `MemoryContextSwitchTo` 到一个新建的、名字为 `event trigger context` 的上下文；对每个 OID `fmgr_info` 并在 `runlist` 的两个触发器之间 `CommandCounterIncrement()`；每次调用后 `MemoryContextReset` 复用这个上下文；结束时切回原上下文并 `MemoryContextDelete`。**命令计数器**：`EventTriggerDDLCommandStart` 在 `EventTriggerInvoke` 之后调 `CommandCounterIncrement()`（让触发器做的改动对主命令可见）；`EventTriggerDDLCommandEnd` 在调用之前调一次（让主命令的改动对触发器可见）；`EventTriggerSQLDrop` 与 `EventTriggerTableRewrite` 各自在合适的时点推进。**`currentEventTriggerState`**：一个事务级状态，在 DDL 开始时根据「是否有该事件的触发器」决定是否建立；若没有建立，之后中途新建的触发器不会在这次命令中被调用（为了 `pg_event_trigger_ddl_commands` 等函数的正确性）。**`EventTriggerOnLogin`**：在 `InitPostgres` 之后调用，事件为 `EVT_Login`，标签固定 `CMDTAG_LOGIN`，不支持 `WHEN`。**不支持的对象**：全局对象（如数据库、表空间、角色等）的类型不允许事件触发器，事件触发器本身也不允许 —— 通过 `command_tag_event_trigger_ok`/`EventTriggerSupportsObjectType` 等检查。

## 一次操作里数据怎么变


看一次 `sql_drop` 的流程（与 DDL start/end 不同，它发生在删除对象时）。

`DROP TABLE t` 的执行路径（`PerformDeletion` → `deleteObjectsInList` 等）先收集要删除的对象（这属于依赖/删除机制，不属本页），然后调用 `EventTriggerSQLDrop`（若 `currentEventTriggerState` 建立）。`EventTriggerCommonSetup` 用事件 `EVT_SQL_DROP` 取候选；命令标签是 `DROP TABLE`（由 `CreateCommandTag` 从语法树得到）；过滤后得到 `runlist`。它接着把「被删除对象的列表」挂到全局（`SQLDropObject` 链表、`EventTriggerQueryable` 状态等），构造 `EventTriggerData`（`event = "sql_drop"`、`tag = "DROP TABLE"`），调 `EventTriggerInvoke`。

触发函数里调用 `pg_event_trigger_dropped_objects()` 时，它读 `SQLDropObject` 链表，逐行返回每个被删对象（`classid`、`objid`、`objsubid`、`original`、`normal`、`is_temporary`、`object_type`、`schema_name`、`object_name`、`object_identity`、`address_names`、`address_args`）。若 `t` 有索引、还有依赖对象（如视图引用它），这些也在链表里 —— 都来自删除路径的收集。函数结束后 `EventTriggerInvoke` 重置临时内存上下文（清理 `EventTriggerData` 与相关对象）。若 `DROP` 的表达式里有 `CASCADE` 删除的间接对象，它们在列表里以 `original = false` 标记。

对 `table_rewrite`：`ALTER TABLE ... ALTER COLUMN ... TYPE` 需要重写表数据时，在重写开始前调 `EventTriggerTableRewrite`，把「要重写的表的 OID、原因（`TableRewriteReason`：改类型、加列默认值、改存储等）、旧的列数、是否有更多」等信息放进 `TableRewriteState`；触发函数用 `pg_event_trigger_table_rewrite_oid()`、`pg_event_trigger_table_rewrite_reason()` 查看。对 `login`：`EventTriggerOnLogin` 在会话建立（`InitPostgres` 之后）时调用，`login` 事件不支持 `WHEN tag`；触发函数可通过 `EventTriggerData` 知道是登录事件。

### 一次 `login` 事件

`login` 事件在会话建立（`InitPostgres` 完成、用户身份确定之后）时由 `EventTriggerOnLogin` 触发。`EventTriggerCommonSetup` 用 `EVT_Login` 取候选、命令标签为 `CMDTAG_LOGIN`，过滤（`login` 不支持 `WHEN tag`，所以所有候选都匹配）后得到 `runlist`。`EventTriggerInvoke` 调用每个触发函数，`EventTriggerData.event = "login"`。触发函数可以记录「谁在什么时候从哪个地址登录了」；若它 `RAISE EXCEPTION`，则登录失败（这是一个可用于「登录白名单」的机制）。因为 login 事件发生在 `InitPostgres` 之后、`PostgresMain` 会话循环之前，触发函数里可以访问目录（如查 `pg_roles`）但仍处于启动阶段。

### 一次 `table_rewrite` 事件

`ALTER TABLE t ALTER COLUMN a TYPE bigint`：`ATController`（见 j04）在 `ATRewriteTables` 阶段准备重写 `t`。它调用 `EventTriggerTableRewrite(t 的 OID, 重写原因 REWRITE_ALTER_COLUMN_TYPE, 旧的列数)`。`EventTriggerTableRewrite` 检查总开关与 `currentEventTriggerState`（若 DDL 开始时没有 table_rewrite 触发器，状态未建立则直接返回），设置 `TableRewriteState` 的字段，取候选并过滤，调用 `runlist` 里的函数。触发函数通常会在重写之前对表做某种处理（比如提前备份数据）；它不能直接阻止重写 —— `table_rewrite` 事件并不提供「取消」语义（除了抛错会让整个 `ALTER TABLE` 失败并中止事务）。调用完成后，`ATRewriteTable` 继续做表的重写（`table_rewrite` 的 `EventTriggerTableRewrite` 调用在真正的重写循环之前）。

## 边界与常见误解

- **误解：事件触发器像 DML 触发器那样可以改 `NEW`/`OLD`。** 不。它没有行；调用时只传 `EventTriggerData`（事件、标签、函数 OID）作为上下文。
- **误解：事件触发器能用于任意 DDL。** 受 `command_tag_event_trigger_ok` 与 `validate_ddl_tags` 限制，只有允许的命令标签；`login` 事件不支持标签过滤。
- **误解：任何有权限的人都能 `CREATE EVENT TRIGGER`。** 只有超级用户。
- **误解：单用户模式下事件触发器也会触发。** 不会（`!IsUnderPostmaster` 时直接返回）；`event_triggers = off` 时同样不派发。
- **误解：事件触发器能看到它所在那条 DDL 的结果。** `ddl_command_start` 时看不到（在之前）；`ddl_command_end` 时能看到（靠命令计数器推进保证）。
- **误解：中途新建的事件触发器会在本次 DDL 的 `ddl_command_end` 里执行。** 若 DDL 开始时没有任何相关触发器，`currentEventTriggerState` 不会建立，此时即便中途新建也不执行（否则触发器函数调用 `pg_event_trigger_ddl_commands` 会失败）。
- **误解：事件触发器对所有数据库生效。** 不。它注册在数据库级（`pg_event_trigger`），只对当前数据库生效，且不支持若干全局对象类型。
- **边界**：本页讲注册校验、事件派发、按标签/复制角色过滤、函数调用与命令计数器安排。DDL 本身的解析与执行、对象删除列表的收集、触发函数内部的语言级语义都在别的页面。

## 关键取舍

- 源码事实：`CreateEventTrigger` 硬性要求超级用户，并在注释中写明“放开给库所有者或普通用户会带来必须先堵住的提权风险”。放弃更细粒度的创建权限换取不引入新的提权面；代价是运维必须用高权限账号管理事件触发器。
- 源码事实：`filter_event_trigger` 先按 `SessionReplicationRole` 与启用状态过滤，再按标签集过滤，且注释说明 disabled 条目根本不会进入到这一层。放弃在缓存层就完成全部过滤使缓存条目保持中立、可被不同会话状态复用；代价是每次事件派发都要重复一遍角色判断。
- 源码事实：`EventTriggerCommonSetup` 在扫描缓存后立刻把命中的 `fnoid` 复制成 OID 列表，注释明确理由是“缓存失效可能让 cachelist 指向垃圾”。放弃直接持有缓存条目指针边遍历边调用换取不发生悬空引用；代价是多一次 OID 列表分配与释放。
- 源码事实：`EventTriggerDDLCommandStart` 在单用户模式或 GUC 关闭时完全不派发。放弃“任何模式下都保持一致行为”换取一个能从坏触发器里脱身的恢复通道；代价是同类 DDL 在单用户模式下不会触发事件，排障时容易被误判为触发器失效。
- 源码事实：`ddl_command_end`/`sql_drop` 依赖 `currentEventTriggerState` 是否存在来决定是否执行，注释给出的理由是防止“命令中途新建的触发器”被调用后访问不到 `pg_event_trigger_ddl_commands` 所需状态。放弃“按最新注册集合执行”换取触发器函数所依赖的查询接口始终有数据可读；代价是同一语句内新建的事件触发器不会在本语句生效。
- 源码事实：`EventTriggerInvoke` 为每次调用重置独立上下文并在触发器之间推进命令计数器。放弃“所有触发器共享一个上下文且不推进计数”换来内存不随触发器数量累积、且后序触发器可见前序效果；代价是每次调用后丢失前一触发器留在上下文中的中间状态，触发器不能依赖跨调用共享的临时对象。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/commands/event_trigger.c` | `CreateEventTrigger` | 校验权限、事件名、过滤变量与函数返回类型并写入 `pg_event_trigger` |
| `src/backend/commands/event_trigger.c` | `EventTriggerDDLCommandStart` | DDL 命令开始时的总开关判断、候选构造、调用与命令计数器推进 |
| `src/backend/commands/event_trigger.c` | `EventTriggerInvoke` | 在独立上下文中逐个调用触发函数，调用间推进命令计数器并重置内存 |
| `src/backend/commands/event_trigger.c` | `filter_event_trigger` | 按会话复制角色与启用状态、再按标签集决定某条目是否参触发 |

- `src/backend/commands/event_trigger.c`：`CreateEventTrigger`、`AlterEventTrigger`、`DropEventTrigger`、`EventTriggerDDLCommandStart`、`EventTriggerDDLCommandEnd`、`EventTriggerSQLDrop`、`EventTriggerTableRewrite`、`EventTriggerOnLogin`、`EventTriggerCommonSetup`、`filter_event_trigger`、`EventTriggerInvoke`、`EventTriggerCacheInit`、`EventCacheLookup`、`pg_event_trigger_ddl_commands`、`pg_event_trigger_dropped_objects`、`pg_event_trigger_table_rewrite_oid`。
- `src/backend/tcop/utility.c`：`ProcessUtilitySlow`/`standard_ProcessUtility` 中对 `EventTriggerDDLCommandStart`/`End` 的调用。
- `src/backend/catalog/dependency.c` / `dependency.c`：删除路径中调用 `EventTriggerSQLDrop`、收集 `SQLDropObject`；表重写路径（`tablecmds.c`）调用 `EventTriggerTableRewrite`。
- `src/include/commands/event_trigger.h`：`EventTriggerData`、`EventTriggerState`、事件名常量；`src/backend/utils/cache/evtcache.c`：事件缓存。

## 参考

- [PostgreSQL 文档：事件触发器](https://www.postgresql.org/docs/current/event-triggers.html) —— 支撑事件名、标签过滤与触发函数接口的整体说明。
- [PostgreSQL 文档：CREATE EVENT TRIGGER](https://www.postgresql.org/docs/current/sql-createeventtrigger.html) —— 支撑 `WHEN TAG` 过滤语法与创建时的校验要求。
- [PostgreSQL 文档：事件触发器函数](https://www.postgresql.org/docs/current/functions-event-triggers.html) —— 支撑 `pg_event_trigger_ddl_commands` 等函数对查询期状态的依赖。
- [PostgreSQL 官方源码：事件触发器实现](https://github.com/postgres/postgres/blob/master/src/backend/commands/event_trigger.c) —— 支撑注册校验、缓存过滤与调用循环细节。

## 与主核 / AI 的关系


暂无直接对应。主核若要引入 DDL 钩子，可借鉴“注册时严校验、派发前先复制待调用列表、单用户模式保留逃生开关、触发器之间推进可见性”四点；但事件语义、标签枚举与函数返回类型契约需按主核自身的扩展模型定义。

事件触发器是「把 DDL 当作可以挂钩的事件流」的一种实现：在命令开始前/结束后的固定点派发，按事件名与命令标签过滤，调用用户函数。它的几个设计值得借鉴：其一，**只允许超级用户创建**（DDL 钩子权力极大，若开放给普通用户会构成提权面）；其二，**留一个逃生口**（单用户模式与 GUC 可以完全关闭，防止坏触发器把数据库锁死）；其三，**先复制出 OID 列表再调用**（避免调用过程中缓存失效造成悬空指针）；其四，**用命令计数器控制可见性方向**（start 后推进让触发器改动对主命令可见，end 前推进让主命令对触发器可见）。这些细节对「在数据库内核里实现用户可编程的钩子」很有参考价值：要同时考虑安全、可恢复性、缓存一致性与可见性。

