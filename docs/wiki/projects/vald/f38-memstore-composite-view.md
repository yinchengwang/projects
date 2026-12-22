---
project: vald
feature: memstore-composite-view
title: memstore 组合视图：把 kvs、插入队列与删除队列读成一份可见性判断
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/internal/memstore/data_manager.go
    symbols: [objectIDNotFoundError, Exists, GetObject, ListObjectFunc, UUIDs, UpdateTimestamp, dropStaleQueued]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [Exists, GetObject, GetTimestamp, UUIDs, readyForUpdate, UpdateTimestamp]
  - path: pkg/agent/internal/vqueue/queue.go
    symbols: [Queue, PushInsert, PopInsert, PopDelete, getVector, GetVectorWithTimestamp, DVExists, Range]
  - path: pkg/agent/internal/memstore/data_manager_test.go
    symbols: [TestExistsGetObject_doNotWriteKVS, TestUpdateTimestamp_indexedNewerThanQueued, TestUUIDs_capacityHint, TestGetObject_Vectorless_And_NotFound]
---

# memstore 组合视图：把 kvs、插入队列与删除队列读成一份可见性判断

## 先讲个场景

一个向量刚被写入 agent，已经进入内存插入队列，却还没等到下一轮 `CreateIndex` 建进图；另一个向量已经在图里，但最近被删除，墓碑还在删除队列。调用者只问一句：这个 uuid 现在是什么对象，向量和时间戳是什么？如果只查 kvs，它会漏掉尚未索引的新值，也可能把等待删除的旧值当真。若把所有写入同步成一次全局提交，又失去先收请求、后批量建图的吞吐。

memstore 把这三处状态按调用时的可见性规则拼接起来。它是一个包级函数集合，不是独立存储引擎：接收同一个 kvs 与 vqueue，依据插入优先、删除盖过旧插入、否则回落图内向量组织结果。本文跟踪一次读、一次存在检查，以及为什么更新已索引对象时要清掉不再会有作用的旧队项。并发读取没有全局事务快照；这些是逐次读取的判定规则，不是三者同时冻结的绝对一致。

## 一句话职责

memstore 向 NGT 服务提供跨 kvs、插入队列与删除队列的对象视图：`GetObject` 先从队列取可见向量，否则用 kvs 的 oid 读图向量；`Exists` 复用前半段判定但不取图向量。更新路径按当前状态维护时间戳，`dropStaleQueued` 清理被更新后已过时、本来会被建图跳过的队项。

## 机制是什么

### 三份记录不是三份副本

插入队列存尚在等待的向量与接受时间戳；kvs 存 uuid 对应的 oid 和已索引对象时间戳；删除队列只有删除时间戳。对象可以同时在这些记录中出现，不能按并集计数。`GetVectorWithTimestamp` 的 `exists` 是向量的可用性，而非 uuid 是否至少出现于一个队列。即使保留了非零的 `its`，没有可用向量时也会返回 `exists=false`，并把 `dts` 交给调用方继续判定。

### 读路径为什么不一律先找图

队列向量无需按 oid 回图读取，并且能读到尚未建图的版本。因此队列找到可见向量时直接返还。反方向，kvs 中的映射不代表索引一定提供服务：删除队列中 `dts > its` 时，`GetObject` 和 `Exists` 都当作找不到。比较不是简单的 `dts > kts`。测试明确固定了 `kts=1`、同时间戳插入/删除的 `its=2` 时，已索引对象仍可见，而且读取不得更新 kvs 时间戳。

### 更新不是只改一个时间戳

`UpdateTimestamp` 先读全部候选，再按不同状态选择把新值推进插入队列、只改 kvs、清旧队项或拒绝。常被忽略的规则是：索引对象比队列版本新时，不能把被压住的旧插入重新以新时间戳塞回去，否则下一轮它会覆盖真正更新的索引对象。源码分别处理「队项不新于索引」与「索引更新于待删队项」两种路径，后者也调用 `dropStaleQueued`。

<figure class="wiki-viz" data-viz="vald-memstore-read-branches" data-kind="flow-chart" data-title="memstore 读路径：插入队列、kvs 与删除时间戳的三条分叉"></figure>

## 数据结构长什么样

### 组合入口只有两个协作对象

`Exists(kv kvs.BidiMap, vq vqueue.Queue, uuid string) (oid uint32, ok bool)` 和 `GetObject(kv kvs.BidiMap, vq vqueue.Queue, uuid string, getVectorFn func(oid uint32) ([]float32, error)) (vec []float32, timestamp int64, err error)` 都不持有副本或独立锁。kvs 是双向映射，能从 uuid 查 oid 和时间戳；队列提供按 uuid 查插入向量、插入时间戳与删除时间戳的一种复合查询。`getVectorFn` 在调用时由 NGT 闭包绑定到 `n.core.GetVector(uint(oid))`。查询只需看见 uuid，图内对象用 oid 寻址。

### 四个输出各来自哪里

- `its` 是插入队项时间戳，`dts` 是删除时间戳，`kts` 是 kvs 中已索引对象时间戳。没有对应项时局部变量仍可以为零；判断「没有删除」既看返回值，也看 `dts == 0`。
- `GetVectorWithTimestamp` 返回 `(vec, its, dts, exists)`；`Get` 返回 `(oid, timestamp, ok)`。读取队列 miss 的两种原因不同：根本没有插入，或者插入被删除盖住；返回值会保留可用于下一步比较的 `its` 与 `dts`。
- `Exists` 命中队列时直接返回队列结果里的 oid；若回落 kvs，返回映射 oid 与 kvs 判断 `dts > its`，不是另算一个索引版本。
- `ListObjectFunc` 的得分不是物理存储计数，而是合并可见视图。回调参数 `(uuid, oid, ts)` 中，尚未索引的队项 oid 为 0；若队列与 kvs 同名且队列胜出，会传已索引的 oid 并登记 dup，避免 kvs 那个旧版本再重复输出。kvs 的遍历只看删除队列有没有非零墓碑，不比较 `dts` 和 `kts`，因此它不是胜负裁决器。

### 一条测试设定便于判读整份记录

固定一个测试例子：kvs 中 `u1↔oid7,kts=200`，`il` 中 `u1` 保存向量 `[1,2]`、`its=100`，`dl` 中 `u1` 只有 `dts=150`。此时调用方只看 kvs 会见到旧对象，只看队列却不知道这个队列向量已经被索引对象超过。组合读的 `vqok` 可以同时为真，`kvok` 也为真，真正的可见向量仍由两处的票选决定；更新路径的条件再纳入新的 `ts`。这也是为什么需要在下一次建图之前先清理过期队项，而不是把三个结构各自处理完就算一致。

### 为什么清理要保存旧值

`dropStaleQueued(vq vqueue.Queue, uuid string, its, dts int64) error` 是包内函数，输入不是新对象，而是旧插入与旧删除的时间戳。它对插入调用 `PopInsert`，取回队项自己的 `pvec` 和 `pits`；两者不等就 `PushInsert(uuid,pvec,pits)`。确保插入这一关通过且 `dts != 0`，再取 `PopDelete`；`pdts` 不等于旧 `dts` 就 `PushDelete(uuid,pdts)`。注意这里的取走来源是 `LoadAndDelete` 风格的公开接口，冲突恢复靠时间戳比较和重入队列，不是包装层提供的 compare-and-swap。

### 对象身份和错误不是同一种信息

`objectIDNotFoundError` 是字符串类型，实现 `Error()`，生成与 `ErrObjectIDNotFound(uuid)` 相同形态的 `"uuid … 's object id not found"` 文本，注释强调减少 `fmt.Errorf` 分配。图内向量读取失败则用 `errors.ErrObjectNotFound(err,uuid)` 包装，保留底层原因；**对象标识已不再存在**与**图向量读取失败**在调用者看到的结果上不同。`GetObject` 第二个返回值在读取失败时是 0，不是反馈成功取到的 kts。

<figure class="wiki-viz" data-viz="vald-memstore-stale-diff" data-kind="state-diff" data-title="更新已索引对象：先提 kvs 时间戳，再摘除陈旧的插入与删除"></figure>

## 怎么实现的

### 读入口：先问队列，直取即可

`GetObject` 先收发同一个 `vq.GetVectorWithTimestamp(uuid)`。它得到 `vec, its, dts, exists`；`exists` 为真直接 `return vec, its, nil`。新插入仍在内存里，不用先等后台建图。它也没有在队列合成向量之后再查 kvs 的时间戳；这种可见性相信队列自己的 `getVector`。`getVector` 会比较同 uuid 的插入与删除，同时间戳插入不赢。

### 读入口：无可用队列向量，才查映射并比较

`exists` 为假，`kv.Get(uuid)` 不命中便返回 `(0,false)` 或 ID 找不到错误。命中后若 `dts > its`，亦认为找不到；插入被盖住时，Existence 和读对象同时以其结果为准。仅当队列没有、kvs 有，并且墓碑不更新于插入的可见时间戳，才继续。因为 kvs 是后备支路，不是查询结果的第二份修订。源测试 `TestExistsGetObject_doNotWriteKVS` 用等值 `its=dts=2`，配 kts=1 和图里 oid=7，验证两读都返回有效结果、并且既不改动正表也不改逆表。

### 读入口：getVectorFn 决定是取向量还是只读元数据

`GetObject` 的回调为 nil 时返回 `(nil,kts,nil)`，这里的空向量并不表示 kvs 不存在。`GetTimestamp` 就传 nil，只取时间戳；`readyForUpdate` 传读取核心向量的回调比较新旧内容。若回调错误，返回 `errors.ErrObjectNotFound(err,uuid)`，不会退回某个缓存向量；若是成功，`kts` 是返回的时间戳。`n.Exists`、`n.GetObject`、`n.GetTimestamp`、`n.UUIDs` 还会在入口检查 `IsFlushing()`，所以先看的是 agent 层是否正在刷新，后才进入内存视图。

### vqueue 这一层已经把状态收拢

`GetVectorWithTimestamp` 是 memstore 使用的入口，但准备插入、删除与列表调用方仍分别接触队列。`vq.Range` 在 `il` 上逐项遍历，并且只有 `newer(idx.timestamp,dts)` 或没有删除时，才把插入交给回调。这一层与 `getVector` 的插入严格大于删除一致；`ListObjectFunc` 的 `DVExists` 则用来避免对已经有待删队的 kvs 项多回调一次。队列方法基于各自的映射查询，不要因为三个对象同时传进一个函数便认为它拿到了三者共有的锁。

### getVector：队列可见性和显式删除时间戳

`vq.getVector(uuid,enableDeleteTimestamp)` 先读插入队列。若没有可用向量且调用者没有要求保留删除戳，返回缺失。若要求保留，则查删除队列：没有删除就返回缺失，有就给 `dts` 但仍 `exists=false`。若有可用插入，再读删除队列：没有删除就可见；有删除就返回 `vec,its,dts,newer(its,dts)`，因此 `its<=dts` 都不可见。`DVExists` 按这套规则只把插入不赢且删除戳非零的状态报成有待办删除，`ListObjectFunc` 利用它判断遍历 kvs 时是否还要处理该 uuid。

### 列表合并：队列先遍历，重复项靠 dup 消除

`ListObjectFunc` 在 `vq.Range` 里先拿到队列插入。kvs 无此项就回调 oid 0；有此项时仅当 `ts > kts` 才登记进 `dup` 并回调队列版本，否则留给后面 kvs 的 `Range`。kvs 遍历编码的是另一种过滤条件：若该 uuid 是 dup 就跳过，否则调用 `DVExists`，有待删队项也跳过，剩下才回调。这里 `Range` 枚举的是插入队项的基本接口，不是判定某个版本可见的 `GetVectorWithTimestamp`。文档注释强调不预分配整份向量数组，而是逐项回调。`UUIDs` 组合这个函数，用 `ListObjectFunc` 收集；容量预估值按 `kv.Len()+IVQLen()-DVQLen()`，若 DVQ 更大直接置零，Source 注释说明 `kv.Len()` 会短暂落后于待删除。

### 先校验请求，再读三种状态

`UpdateTimestamp` 拒绝空 uuid；`force=false` 且 `ts<=0` 拒绝零及负时间戳。读取 `vq.GetVectorWithTimestamp` 和 `kv.Get` 之后，若两边都无项拒绝；非强制模式，`ts<=kts || ts<=its` 就报 `ErrNewerTimestampObjectAlreadyExists`。这里检查的是已索引时间戳与显式 `its`，没有加单独检查 `dts`。后面每条分支还需比较删除时间戳与当前新旧，所以这个入口检查不能替代分支条件。

### 更新仍在队列里的值

当仅队列有项、没有 kvs，且有非零 `dts<ts`，正常模式还要求 `its<ts`，先 `PushInsert(uuid,vec,ts)` 更新队列时间，再 `PopDelete` 收回已被盖过的删除。若取回的 `pdts` 与最初观察的 `dts` 不同，就 `PushDelete(uuid,pdts)` 放回这个新观察值，返回 nil 以结束清理。这条返回值是 `return vq.PushDelete(uuid,pdts)`，与清除成功返回 nil 同样表现为调用结束；注释明确写了 time difference / changed by another thread。它不是失败交易的完整回滚，插入已先更新。

### 更新同时落在已索引项和队项时，为什么不动 kvs 时间戳

有 kvs、有可用队列项，且 `vqok && kvok && its<=kts` 时，在正常模式 `kts<ts` 下只需更新已索引对象。`!kv.SetTimestamp(uuid,oid,ts)` 表示映射在读写间变化：函数递归重新读取，避免把已移除的 oid 写成新的映射。成功则清掉两侧已过时的队项。关键条件不用 `its<ts`，所以连时间戳等于 `kts` 的旧插入也纳入：新 ts 只提升 kvs，偶尔再排一次相同底部版本会反过来压过新索引。

另一支 `vqok && kvok && dts<ts`，正常模式要求 `kts<ts` 和 `its<ts`，把即将取代 kvs 对象的新队列版本入队。源码刻意保留旧的 kvs 时间戳：若把 kvs 提到 ts，删除反可能被 CreateIndex 跳过。删除队列有旧项则留着它，`dts==0` 则补一个值为 `ts-1` 的删除队项；补的删除戳是“低于新版本”的排序信息，不代表真的有一个用户删除请求。

### 更新只有 kvs 时，要与删除相配合

没有可用插入、`its==0`、kvs 有值而正常模式 `kts<ts`：改 `kv.SetTimestamp`；失败仍重新决策。若同时观察到 `dts!=0` 且它低于新 ts，删除已被新版本盖过，`PopDelete` 取走后比较 `pdts` 与旧 `dts`，不一致就把取出的新删除重新推入队列。原代码只把删除放回，不重放 kvs 的原时间戳，不要把它读成跨两结构的原子事务。没有删除则更新 kvs 即完成。

### 有隐藏插入时，不能只按队列空检查

存在带非零 `its` 的队项却拿不到可用向量，而 kvs 也有值、`kts<=dts` 时，需要分支判断。若 `dts>its`，新删除已压过隐藏的插入，对象等待删除，函数直接返回 `ErrObjectNotFound`，连 force 也不能把它“救活”为已提交对象。若 `kts<=dts` 且 `dts<ts`，正常模式还要求 `kts<ts`、`its<ts`，则旧删除会先发生、后续插入成为对象，因此用保存的向量 `PushInsert(uuid,vec,ts)` 再排入新版本，不改 kvs 戳。若 `kts>dts` 且满足新版本条件，则已索引对象仍是最新一代，更新它的时间戳再清掉旧队项。注意第一个子分支过滤了 `dts>its`，因此这里能走到重排时，删除已经不新于插入；即使是 force 也不能绕过这两层的顺序。

### 清理与重入的严格顺序

`dropStaleQueued` 先摘旧插入，仅当取出的向量非 nil 且取出的 `pits!=its` 时才立刻放回并退出；若所有列出守卫通过，再处理原本明确记下非零 `dts` 的删除。插入这一关没通过，后续删除根本不执行。函数返回后不会重查有没有新插入，也没有在调用处循环重排。源码注释用“changed by another thread”解释放回，但实现用 `pits!=its` 判断，两个排队版本即便时间戳碰巧相等也不能仅据此被辨认；同时间戳替换是不是可能取决于其他写入逻辑。`PushInsert` 还带有与删除队列投票的比较，故一定放回也不等于无条件恢复旧可见性。

### 如何验证这些不是抽象承诺

`TestUpdateTimestamp_indexedNewerThanQueued` 用 `kts=200`、`ts=300`、`its=100` 以及不同删除戳（同值、100、150、无删除），断言调用后 `vq.GetVectorWithTimestamp` 返回 `vec=nil,its=0,dts=0`，kvs 时间戳为 300。`TestGetObject_Vectorless_And_NotFound` 覆盖缺 uuid 的包装错误和 nil getVectorFn 的命中。`TestUUIDs_capacityHint` 还覆盖待删数量大于容量基底时的下界保护。未实现的测试模板里有注释，不应当作已有路径的证据；本页对 queue 的判断另以队列源码为依据，不把 memstore 的注释解释成队列内部原子事务。

<figure class="wiki-viz" data-viz="vald-memstore-read-sequence" data-kind="sequence-diagram" data-title="GetObject 从队列向量到按 oid 回读图内向量的调用层次"></figure>

## 一次操作里数据怎么变

先设更新前 kvs 是 `u1→oid7`、`kts=200`；插入队列是 `[1,2]@100`，删除队列是 `@150`。调用 `UpdateTimestamp(...,ts=300,force=false)`。读取得到两个候选都在，初检 `300>200` 且 `300>100`。随后条件 `its<=kts` 成立，进入更新已索引对象路径：kvs 变成 `u1→oid7,@300`，映射不变；`PopInsert` 取回向量与 `its=100`，相同不放回；又 `PopDelete` 取回 `150`，相同不放回。清完后此 uuid 三个时间戳只留下索引对象的 300。

改成 `kts=200,its=100,dts=250`，仍用同一路径 `its<=kts` 更新 kvs 为 300 并清理两边旧队项。别把这里和“索引比队列最新版本还新”的要求混为一谈：源码清的是即将被此次更新超过的队项；源码也按 `its` 与观察 `its` 的数值比较，存在等值但对象不同时的限制。对 `its=100,dts=150`，单看删除并没有低到足以判定“删除会被新对象盖过”，但在 `its<=kts` 分支依据 `its` 的过期状态清理，kvs 提升后不会让旧的排队插入抢回索引。

若对象还在 kvs，却只有隐藏 `its=101`、`dts=150`（没有可用插入向量），则 `vqok=false, kvok=true, its!=0, kts<=dts`。如果 `dts>its`，`UpdateTimestamp` 返回 `ErrObjectNotFound`；kvs 与两个队列保持未被这个调用改写。`force=true` 且 `ts=140` 亦不能绕过该待删判定。若 `its=101,dts=150,ts=300`，则先比较 `dts<ts`，`kv.PushInsert` 会拒绝低于 `dts` 的旧插入，更新路径根据该分支尝试用保存向量重新推入 `vec@300`，让后面的 `.PushInsert` 能进入较新的版本；kvs 旧时间戳仍保留给建图相逐项裁决。

再看一条顺序调用：kvs 里 `u1→oid7,kts=50`，队列里 `u1` 仍在列表有 `vec=[1,2],its=101`，删除为 `dts=200`，更新请求 `ts=300`、`force=false`。初检通过后，由于插入时间戳低于 kvs，先更新 kvs 为 300，并摘掉取出的 `its=101`，进入清理还要摘掉 `dts=200`。从此刻起，图上视角的旧插入与删除已经空，执行与建图是否同时已经把某一条取走的顺序由各自并发路径决定，不能再把这个样例解释成 `UpdateTimestamp` 在一次扫描里同时消费了建图。若测试数据改成带隐藏 `its` 且已处在 `kts<=dts、dts>its` 的组合，前置分支直接报 `ErrObjectNotFound`，**不会走到** `its<=kts` 的清理，更不能用 force 改判为已提交。

## 关键取舍

**用统一视图换取批量建图的余隙。** 新值可以在队列服务，不必每个写入立刻进图；但每个读入口得能说清三种状态的可见性。返回值不单是对象，便包含了时间戳和失败状态，调用者可以辨别尚未索引、已索引和墓碑。

**队列优先是一次性读取的取舍。** 读先看队列不仅是性能上的快捷，它代表读到已排队的新版本。图里的向量按 oid 取，避免复制所有待入库向量；如果队列里的新值与索引里的值时间戳相同，不能让简单「越大替换」的比较误把这一个版本当另一版本。

**用回读和重排减少窗口，不假称全有或全无。** 写入 `SetTimestamp` 失败就重读、清理时取回不同版本就放回，都是针对源注释指出的并发变化。它们无法使 kv、il、dl 在一次读中冻结，也不能替代应用层对部分提交的错误判定。

## 边界与常见误解

- **memstore 不是只读快照服务。** 它也有 `UpdateTimestamp` 与 `dropStaleQueued`，只有 `Exists` 与 `GetObject` 是纯读；不能把队列清理误解为读取顺带整理。
- **删除戳不是一律压过队列向量。** 插入队列返回可用版本才直接返回；已读出的 `its` 即使被删除盖住，`GetVectorWithTimestamp.exists` 也可能是 false。两个层级别再合拼成一个 `ok`。
- **kvs 里查到不代表可见。** 回落路径仍然要检查 `dts>its`。而队列值和 kvs 值不等于同版时，列表用 dup 避免重复，但不要把列表的 `DVExists` 过滤误当 `Exists` 的全部判定。
- **清理只针对已索引路径及明确的陈旧队项。** 常规的“删掉队项”不是删除对象本身，也不是一个覆盖整张表的 GC；插入换值会结束当前清理，不能承诺没有重新登记过。
- **两结构不是事务，force 不是原子提交。** 删除放回可能已经改动了 kvs，`force` 不改变“新建插入优先于待应用旧删除”的可见性判断。并发的最坏窗口不是一次查询可以证明的线性化保证。
- **图上只是固定样例。** 分叉图覆盖五种读结果；状态差分主要以正常模式 `its≤kts` 为例，再附带对版本冲突的说明；时序图展示的是函数层次和调用先后，不证明物理调用同时发生。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/agent/internal/memstore/data_manager.go` | `Exists`、`GetObject` | 从插入队列回落到 kvs，限制墓碑的影响 |
| `pkg/agent/internal/memstore/data_manager.go` | `UpdateTimestamp` | 校验请求并决策写哪里 |
| `pkg/agent/internal/memstore/data_manager.go` | `dropStaleQueued` | 比较取回版本，清理无用队项 |
| `pkg/agent/internal/memstore/data_manager.go` | `ListObjectFunc`、`UUIDs` | 合并列表并处理 uuid 去重 |
| `pkg/agent/core/ngt/service/ngt.go` | `GetObject`、`GetTimestamp`、`readyForUpdate` | 将读取接到图核心、准备写路径 |
| `pkg/agent/internal/vqueue/queue.go` | `getVector`、`GetVectorWithTimestamp`、`Range` | 计算队列可见性与时间戳 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)。
- [gRPC 状态码参考](https://grpc.io/docs/guides/status-codes/)：理解读取失败与服务调用错误的区别时需要。

## 与主核 / AI 的关系

**借鉴重点是把已索引对象与待处理写入合成可解释的读视图。** 多模态主核的内存结构里若同时有已发布向量、待构建写入与删除墓碑，读取不能从三个容器任挑一个命中，也不能简单计数；至少需要一致的可见性选择。vald 的实现用小函数表达这条规则，索引内核仍可按批次工作，收益是可读的时序语义和真实代码测试。

**对更新和清理要专门设计验证。** 主核在批量执行删除、插入前，还应模拟并发更新把 kvs 时间戳提前，导致较新的删除被跳过的交互。vald 的回归用例给出了具体输入：队列时间戳、墓碑、已索引时间戳与请求时间戳分别列出，再核对内存状态。对有并发缺陷风险的系统，这种版本矩阵比“同步一次全部通过”的端到端断言更能定位究竟丢了哪个决定。
