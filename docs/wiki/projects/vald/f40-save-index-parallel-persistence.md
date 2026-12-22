---
project: vald
feature: save-index-parallel-persistence
title: saveIndex 多路并发落盘：三路数据写完再提交元数据，按代次去重并在失败时回滚记录
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [kvsFileName, kvsTimestampFileName, ngt, SaveIndex, saveIndex, CreateAndSaveIndex, moveAndSwitchSavedData, mktmp]
  - path: pkg/agent/internal/metadata/metadata.go
    symbols: [AgentMetadataFileName, Store, Load]
  - path: pkg/agent/core/ngt/service/ngt_test.go
    symbols: [Test_ngt_saveIndex_cancelledCtxFullSnapshot]
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [SaveIndexWithPath]
  - path: internal/file/file.go
    symbols: [MoveDir]
---

# saveIndex 多路并发落盘：三路数据写完再提交元数据，按代次去重并在失败时回滚记录

## 先讲个场景

`CreateIndex` 把新向量并入图并增加代次，但重启后还要重新读到它。`SaveIndex` 要把核心索引、从 uuid 到 oid 的正表、对应时间戳以及失败映射放到磁盘。大对象索引、映射与失败账本的总量不同；纯粹一个接一个串行写，磁盘等待会累加，完全随意地写又可能让读到的元数据指向没生成的索引。

NGT agent 的服务层给这些落盘工作拆出三路，用 `errgroup` 等齐报告，再调用 `metadata.Store`。在 Copy-on-Write 配置下，它写临时目录，之后再移动活动目录。成功提交还牵涉代次去重、已经取消的上下文仍然要求的完整快照，以及失败时对保存代次的记录回滚。这里区分可验证的源码边界：已经发出并发写入并不等于数据库式原子提交；元数据的 rename 与切换成功也不等于核心里每一个额外文件都有同一种耐久保证。

## 一句话职责

`saveIndex` 以 `nocie` 当前的建索引代次作去重键，在非只读、非内存模式的服务上，等构建和保存结束时并行持久化 kvs、失败的图操作映射和图内核；全部返回成功后通过同目录临时文件加 rename 发布元数据，并按是否启用 CoW 切换目录。成功后扣减已处理队项计数，失败时尝试回滚占用代次。

## 机制是什么

### 先取得落盘资格，再并发写

`SaveIndex` 在 `inMem` 时什么也不做；持久化路径的私有 `saveIndex` 仍拒绝只读副本。它先检查 `lastNocie` 是否已经等于当前 `nocie`，跳过相同代次；不相等就先 `Swap` 成当前代次。这样后来者即使到达同一轮，也早到地看到已有人处理，而不是等整个落盘结束才检查。失败后需要把记录退回去，否则代次一直显得已保存，重启便读不到已建出的图。

### “同时”的粒度由嵌套任务决定

外层 `errgroup` 有三路：kvs 分支、fmap 分支和核心索引分支。kvs 分支内先做 `Range` 汇总，再启动自己的子 goroutine 写正表和时间戳，正表与时间戳彼此可以重叠，却不必和外层其他路同时到达。元数据只在外层 `eg.Wait` 之后写，且这一次写集中到一个 JSON 的原子替换。数据源仍是三个不同的快照与保护域，不会因并发而成为一个跨类事务。

<figure class="wiki-viz" data-viz="vald-saveindex-parallel-timeline" data-kind="timeline-gantt" data-title="saveIndex 的三路并发写入及最后元数据发布"></figure>

### 元数据不是完整的清单

`metadata.Metadata` 同包也描述 Faiss，但这里是 NGT 路径，写入的是 `IsInvalid:false` 与 `NGT.IndexCount=kvsLen`，不会填入源的代次。读取验证 metadata 与 kvs 表存在，再并行加载核心与映射；metadata 能让两位读者看到提交前这轮文件的边界，却不能单独证明追加文件都一致。

## 数据结构长什么样

### saveIndex 在对象里读写什么

`ngt` 的 `nocie` 为增加过的索引代次，`lastNocie` 为登记到保存的近似代次，名字中的 `last` 并不意味着这些字节全都已经落盘。`nopvq` 记录成功索引后累计的处理数量；保存开始时取 `beforeNopvq`，只有落盘与切换都成功才通过 `n.nopvq.Add(-beforeNopvq)` 扣掉。这些值之间有明确的执行顺序，可用来决定是否跳过及如何事后记账，而不是同一锁内的计数器。`nocie` 可被新的构建推进，保存函数开头的局部 `nocie` 不会自动随之更新。

`lastNocie` 路径并不阻止 `CreateIndex` 入队，建图入口也要等 `saving` 结束。因此去重符号负责的是持久化候选，而非“当前对象以后永不改变”。

`enableCopyOnWrite` 决定写入路径。未启用时选 `n.path`；启用后选 `tmpPath` 存的目录字符串。`prepareFolders` 把基础目录规范化后记为 `basePath`，活动目录是 `base/origin`，旧目录是 `base/backup`，另设 `broken`；CoW 模式通过 `mktmp` 先创建一个 `os.TempDir()/vald` 下的临时目录。`smu` 保护服务层保存窗口，`fmu` 保护 fmap，核心另有自身、内部锁，同步方向与范围各自独立。提供路径写出的 `path` 是准备的 CoW 临时路径或原有的活动路径，目录切换并没有修改该局部路径，`load` 则根据活动路径与备份回退读取，二者不能用同一个空判断。

### 空路径、空快照与未启用写入

```text
if n.kvs.Len() > 0 && path != ""  → 开 kvs 外层路：读取两个 map、写表与时间戳
fmap 非空且 path != ""            → 开可选的 invalid 表写入
无论是否空 snapshot               → 外层仍调用 core.SaveIndexWithPath(path)
```

kvs 两条写入由同一外层 goroutine 的异常收集控制。fmap 三层条件只在捕获长度之后决定是否 open。核心内部可能对空路径返回 nil；服务层直接依赖空目录时是否写 metadata、是否切换，还要看 metadata.Store(NULL_CONCAT)。不可把它读成“空图仅 make 一份空快照”；两种路径还要结合 n.path 是否可写、是否空，以及 core 与 metadata 的实际返回或错误来判定。值为零的 map 长度不等于缺少合法的文件写入条件。

### 四类主文件与一个选择性文件

```text
path/
  ngt-meta.kvsdb               uuid → oid，gob map[string]uint32，kvsLen 的来源
  ngt-timestamp.kvsdb          uuid → 时间戳，gob map[string]int64
  invalid-ngt-meta.kvsdb       fmap 非空时的 gob 编码，uuid → int64旧oid
  <core 另写入的索引文件>      通过 SaveIndexWithPath 或原生 SaveIndex 写到同一路径
  metadata.json.tmp            提交短暂使用的 JSON 写入名
  metadata.json                IsInvalid=false，NGT.IndexCount
```

`metadata.AgentMetadataFileName` 的值由 metadata 包定义，不是服务层自行命名；`kvsFileName` 和 `kvsTimestampFileName` 是 NGT 服务包里的常量。核心的文件名/目录细节由其实现持有，服务层通过 `core.SaveIndexWithPath(path)` 委托，不在同一份语句中列出所有字节。

持久目录里的布局不是可以直接拼到一张 JSON 的扁平字段。正表和时间戳的获得者来自同一个 map 快照，失败表是单独当前的映射，索引本体由核心写入自己的文件；最后的 metadata 只有计数与是否无效。正表没有映射到图对象的话，时间戳仍在但加载语义不能忽略核心。时间戳缺失时加载代码只警告而不立即失败，但数据时间戳可能丢失；它不能从一个不存在的时间戳文件还原出原值。

<figure class="wiki-viz" data-viz="vald-saveindex-directory-layout" data-kind="struct-layout" data-title="单次保存：目录、正表、时间戳、索引、元数据与临时文件"></figure>

## 怎么实现的

### SaveIndex 的边界：内存模式短路，私有函数也验只读

`SaveIndex(ctx)` 创建的是调用链中的导出入口。如果 `n.inMem` 为真，直接返回 nil，不会进入私有 `saveIndex`。若非 inMem，则调用 `n.saveIndex(ctx)`；该私有函数另检查 `isReadReplica`，是只读就以 `ErrWriteOperationToReadReplica` 拒绝保存。这个检查在代次去重前，因此不能把只读副本的保存当成“当前代次早已保存，所以成功”。其他导出到 K8s 的统计动作不改变这两个持久化入口条件。

### 代次登记比保存开始得更早

`nocie := n.nocie.Load()` 之后，若 `n.lastNocie.Load()==nocie`，马上返回当前命名返回值的 `err`，通常为 nil。尚未成功保存的同一代不需要重跑整个持久化。否则 `prev := n.lastNocie.Swap(nocie)` 占用这一代。`defer` 检测最终 `err!=nil` 时 `n.lastNocie.CompareAndSwap(nocie,prev)`。对一个刚登记同代的操作，CAS 能退给后来的重试；若期间新建索引把 `nocie` 往前推进，或另一个保存调整过记录，CAS 不保证替那个不同代进行回退。这不是一把覆盖保存与重建的完整互斥锁。

### 等待状态清空，刷新优先拒绝

执行权得到后，保存要等 `indexing`、`saving`、`flushing` 都不在忙。代码用一个每秒定时检查与 `runtime.Gosched()` 轮守，`IsFlushing()` 为真立即返回 `ErrFlushingIsInProgress`，不等到整个刷新结束；另一个分支处理等待中被取消的 ctx。到目前为止，上述等待还没让 `saving` 为真，实际保存就绪后才 `n.saving.Store(true)`，并由 defer 在返回时清掉。成功或早退的错误路径都执行清理，之内的 fmap 或文件写入另以自己的错误传播。

### 窗口里的第一件事：尽量清理失效索引

`beforeNopvq := n.nopvq.Load()` 在开始保存时记下，之后 `removeInvalidIndex(ctx)` 会遍历 kvs。没有快路径时用 `GetVectorInto` 从核心验证对象；有快路径时用 `HasVector`，无效即删 kvs 映射，尝试 `core.Remove`，记录 fmap，再调用核心 `CreateIndex`。这是保存前的图维护，可能改变代次 `nocie`；实际新建图代次成功后只加计数，没有在第一轮的 `nocie` 局部变量中重新取一次。它返回之后，才准备这次要写的三路快照。

### CoW 路径与互斥保护

`enableCopyOnWrite` 打开时，`path` 取 `tmpPath.Load().(string)`；否则用 `n.path`。随后拿到 `smu.Lock` 并 defer 解锁，在该锁的范围内写入数据、等齐、更新 metadata。CoW 的 `moveAndSwitchSavedData` 自己还有 `cowmu`，它是另一次加锁，不是把此前受保护范围全部换名。锁也仅约束理解过这些锁的并发路径；该函数不把挂在这个路径上的所有外部分子目录访问变成与落盘的原子操作。

### kvs 路：先完好取快照，再交给子 goroutine 写两个文件

仅当 `n.kvs.Len()>0 && path!=""` 才启动这路外层写入。函数先 `make` 两份 map，容量用 `n.Len()` 作估计；然后 `n.kvs.Range` 遍历把 `key`、`id`、`ts` 分别填进 `m` 和 `mt`。遍历的上下文是 `context.WithoutCancel(ectx)`。此处取消信号被剥离：每次遍历若提前停就可能把不完整 UUID 集当成快照，而后续正表/时间戳会被重写截断，`kvsLen` 也据此写入元数据。`kvsLen = uint64(len(m))` 是该快照的实际条目数，不是把可能变化的 live `n.kvs.Len()` 直接当值。遍历后开一个本地 `wg`；有子 goroutine 后 defer `wg.Wait`，保证快照读写已经工作、函数退出前不因外层获得结果而先清引用。

### kvs 路：两个文件并行 gen 写、同步、关闭

内层再 `eg.Go`：打开 `ngt-meta.kvsdb`，以 `O_WRONLY|O_CREATE|O_TRUNC` 和 `fs.ModePerm` 建或截断文件，注册 `gob` 对 `map[string]uint32` 的类型，`gob.NewEncoder(f).Encode(&m)` 后 `f.Sync()`；defer 关闭，保存关闭错误。完成后通知本地 waitgroup。没有把截断前的内容保留成额外的回滚文件。

同一分支主 goroutine 继续写 `ngt-timestamp.kvsdb`：注册 `map[string]int64`，编码 `&mt`，`f.Sync()`，defer 关闭。它在外层 goroutine 内顺序执行，正表写入负责的子 goroutine 已经启动，所以两文件的写入可并行，而两个 `Range` 汇总要到这一步前已经做完。任一打开、编码、Sync 或关闭返回错误，由 `RecoverFunc` 返回给外层 group；不能因为另一个 goroutine 很忙就删掉这个已返还的错误。

### 失败映射与索引本体：同层再分两路

第二条外层 goroutine 在 `fmu` 下读取 `len(n.fmap)`，释放锁后再决定是否写 `invalid-ngt-meta.kvsdb`。当 `fl>0 && path!=""` 才打开并 `gob.Register(map[string]int64{})`；编码前再次 `fmu.Lock()`，在锁内 `gob.NewEncoder(f).Encode(&n.fmap)`，随后解锁；再 `f.Sync()` 与关闭处理。空映射直接返回 nil，不创建/截断一个空的无效表。源码中解码器在读取错误时抬起 Count。其范围与 kvs 快照不同，从当前 fmap 出发，并没有要求与两张正表捕捉同一瞬间。

第三条外层 goroutine 调用 `n.core.SaveIndexWithPath(path)`，错误由 group 收集。NGT 核心版本在路径为空时返回 nil，非空则初始化 C 字符串，经自身 `smu`、读锁与 `c.ngt_save_index` 写入；内部内存索引不做落盘。服务层自己仍保留空路径分支判断，但直接看核心函数的空路径处理时，同样不能误以为有文件写出。内核锁和服务层的 `smu` 甚至可能同名，作用对象仍是不同层级。

### 屏障：所有路都报功才宣布数据齐备

`err = eg.Wait()`；非 nil 就 return。这是服务层元数据发布的硬前置：正表、时间戳、失败表和核心三路都不能有未返回的失败。成功只是说它们各自的调用无错，不提供一次并发接续已发生；例如某路尚在自身 I/O 或出错的清理时段。先前已经写到 tmp 某几个文件的字节不会因这次等待失败自动清理。控制层也没有把所有文件先写 `.tmp` 再一发重命名；`O_TRUNC` 路径直接写目标名。

### metadata.Store：原子的是这个文件，重置的是该次名字

`metadata.Store(file.Join(path,metadata.AgentMetadataFileName), &metadata.Metadata{IsInvalid:false,NGT:&metadata.NGT{IndexCount:kvsLen}})`。`Store` 在目标旁拼 `.tmp` 后缀，不是 `.json` 文件名，避免误当成最终标记；用 `O_WRONLY|O_CREATE|O_TRUNC` 打开、JSON 编码、`f.Sync()`、`Close`，最后 `os.Rename(tmp,path)`。编码、Sync、关闭、rename 任何步骤失败时，defer 关闭并尝试删除临时文件，返回错误；目标位置不是被原地写一半的 JSON，而是原来文件仍保留或最终文件名换了指向。成功 rename 后再 `syncDir(filepath.Dir(path))`；这一步失败只告警，不再返回错误。核心的解释是 rename 已经让数据齐备，耐久元数据还需要目录项持久化；此处可见 window 的边界。

### metadata 返回成功后，还需视角看目录切换

`moveAndSwitchSavedData(ctx)` 在非 CoW 时只返回 nil：此时文件就在原活动路径，写它们已经更改了原位文件，metadata 发布是当前路径上的最后字节写入。CoW 模式拿到 `cowmu` 后，先将 `n.path` 移到 `n.oldPath`；如果这一步错误会记告警，不立即回退执行，接着又把 tmp 的目录移动到 `n.path`。这个第二步失败才返回 `file.MoveDir(ctx,n.oldPath,n.path)`，试图把备份移回来。两步若成功，最后 `n.mktmp()` 给下一轮找新的临时目录；创建失败时返回错误，函数可能已经交换完成。

`internal/file` 的 `MoveDir` 优先同父路径 rename；失败时也包含将目标临时移开、复制/stage/删源与恢复分支，所以不能声称是只做的原子 rename。服务层也没有一个覆盖 metadata、两个目录 MoveDir 和备份删除的跨文件事务；存在阶段失败和需要恢复的情况。实际目录交换完成再回到 `saveIndex` 减 `nopvq`。

### 成功记账与失败残留：后退入口各管一个变量

只有 metadata 与目录切换路径均返回 nil，代码才执行 `n.nopvq.Add(-beforeNopvq)`。`beforeNopvq` 是该轮开始时读的累计值，不是当前队项长度；后面建索引若已增加计数，也按此前值扣，不会全归零。之前的状态清理使 fmap 或队列变量变化，不能靠此单一数字重演。错在 metadata 写入、eg.Wait、ctx 等待或目录切换，底部扣减不执行；因函数返回的 `err` 非 nil，defer 尝试回滚已登记代次，让同代保存可以再入口。启动/等待中出错也可经 defer 退，前提是已经 Swap 记录过。

### 保存后的上报不是下轮写入的元数据

`n.enableExportIndexInfo` 为真则 `exportMetricsOnSaveIndex(ctx)`；它返回错误时整个保存此处返回非 nil。源码在成功落盘和扣减之后做导出，但 `err` 一旦被导出失败赋为非 nil，之前注册的 defer 会执行回滚 lastNocie。结果可能是文件已经持久化、代次记录却回到 prev，下一轮还可能重写已经成功的代次。再出去的 K8s 导出是索引管理协作信息，既不用于控制服务内部并发写入，也不能代替目录里的元数据文件。

<figure class="wiki-viz" data-viz="vald-saveindex-generation-flow" data-kind="flow-chart" data-title="SaveIndex 相同代次跳过，失败时 CAS 回滚最后已保存代次"></figure>

### 保存后的上报与记录回滚

导出错误会让已经完成落盘的操作以非零错误结束，也会经前面的 defer 触发保存代次回滚。核验时可分开观察已写入文件的字节与最后的返回值，不把两者相互替代。

## 一次操作里数据怎么变

取三路都成功的一个简化例子：已有 `nocie=7,lastNocie=6`，`beforeNopvq=4`，kvs 有两条映射并且有效，fmap 有一条失败 oid，CoW 已开启。

1. `lastNocie` 被写成 7，表示 7 代已有保存任务；后来同一代看到相等，直接返回。`saving` 在满足条件和等待后设真，`removeInvalidIndex` 无新删除时这两条 kvs 保持有效，拿 `smu` 后选新 tmp 路径。
2. kvs 路读集合到两张 map，`kvsLen=2`，然后把正表和时间戳文件并行编码与 Sync。另一外层路将 `{u1:旧oid}` 写到 `invalid-ngt-meta.kvsdb`，索引路保存图本体到同一个 tmp 路径。可能有正表已完而图未完，`eg.Wait` 尚未返回。
3. 三路都不报错，`metadata.Store` 写下 `IsInvalid=false,NGT.IndexCount=2`，tmp 文件成为该目录的最终 `metadata.json`；CoW 再把旧目录移到 backup、将新目录换到位并创建下一 tmp。随后 `nopvq` 由四降到零，已登记代次保持 7。
4. 改为写文件时时间戳 Sync 返回 EIO：外层得到错误，不写新的 metadata，也不切换目录，少算 `nopvq`，最后的 defer 尝试把 lastNocie 从 7 回退到 6。可能已更新 tmp 内的正表或索引文件，不能把它们当作已经上线的整套数据。重试路径需要再打开并由各自写逻辑处理文件，旧备份仍可能在。
5. 对失效映射的清理发生在拉开三路写入之前，可能拿不到有效上下文或失败后仍继续到写阶段。它改变 kvs 与 fmap 的输入，不是另一次只读取数据的检查。上下文早已取消也要分开看。`Range` 快照剥除了取消：取两张 map 仍要求完整；文件写和核心保存本身不继续观察取消信号来停止。等待阶段若取消则返回，不走快照。`Range` 快照剥除了取消：取两张 map 仍要求完整；文件写和核心保存本身不继续观察取消信号来停止。等待阶段若取消则返回，不走快照。假设从保存入口开始就已取消，不限动图提交，则更早的等待分支可能就在返回上下文错误，根本不进入快照逻辑；必须区分取消发生在哪个阶段。测试 `Test_ngt_saveIndex_cancelledCtxFullSnapshot` 先取消再调用私有保存，验证表与图元数据仍完整写出。它不意味着所有取消路径都允许或保证完成写盘。

可以把“成功路径”改读为“对某个调用失败”，但只有正确判定哪一个 err，才知道是否扣 `nopvq` 与机制是否回滚。不能从返回错误倒推出旧目录没变，或从元数据可见就推断其它现场都清理完。

## 关键取舍

**并发只分担等待，不把三个写入变成一个事务。** 不同任务的 I/O 与编码可以交叠；单一 goroutine 做元数据的末尾提交，错误由外层屏障收齐。局部截断重写和目录切换没有共用回滚。

**让记录阻止重复负担，别把它当作数据完整性凭证。** 后来的调用因代次相等可跳过，失败则尝试退回。目录里的这个标记、服务内这个值以及各文件自身的返回结果，各自的证据范围不同；它们互不替代。

**先记录保存资格，再让文件追赶。** 后续保存用这个记录去重，不重复写同一代大图。建图入口仍须等 `saving` 结束，不能在 `lastNocie` 改变时打扰正在写目录的工作。

**读路径完整性和写入取消策略相关。** kvs 快照要求完整的旧表，metadata 通过临时文件和 rename 减少看到截断内容的机会；目录切换把旧备份留着，以支持移动失败回退。原子性限于单个文件或目录，不扩大到整个服务。

## 边界与常见误解

- **“三路并发所以三个文件一起生效”错误。** 先后有 `Range` 汇总、子 goroutine 启停、共同的失败屏障，之后单独写 metadata；文件写早已开始，提交标记很晚才发。
- **“都是原子落盘”说过头。** metadata 使用 temp+Sync+rename；kvs 等直接打开实际目标名截断重写；CoW 是目录操作。它们并不共享原语。
- **“只有 metadata 能证明重启动得到全部数据”不准确。** 它是设计中的屏障和计数依据；加载仍并行读图、映射，并检查/处理不完整或超时情形。需要按 `load`、`loadKVS`、metadata 读取分支来理解故障后才能可靠开始。
- **“看见错误就说明什么都没写”不准确。** 有些写到的 tmp 文件和旧目录可以已经变化；错误传播、目录恢复与记账是不同范围。原子的容器是文件或目录，不是整个服务。
- **“保存成功一定不再写同一代”不准确。** 导出之后的错误会触发出错回滚记录，已成功的文件可被再保存一次；待观察的 Key 是返回后再列出的代次，而不是已执行字节。
- **“列表中的 manifest 可以省略 CoW”不足。** 源码有非 CoW 路径，此时直接在活动路径改写；视图里的目录切换及 reset 不适用于关掉 CoW 的部署。fsync 对目录操作的耐久也不能自动扩大为整个文件系统的保证。

## 源码落点

| 文件 | 符号 | 角色 |
|---|---|---|
| `pkg/agent/core/ngt/service/ngt.go` | `saveIndex` | 代次守卫、errgroup、三路写入、metadata、目录切换和回收 |
| `pkg/agent/core/ngt/service/ngt.go` | `kvsFileName`、`kvsTimestampFileName` | 两个表快照文件与时间戳文件名 |
| `pkg/agent/core/ngt/service/ngt.go` | `moveAndSwitchSavedData`、`mktmp` | CoW 目录迁移与下一轮临时目录 |
| `pkg/agent/internal/metadata/metadata.go` | `Store` | 同目录临时文件写完并 rename 替换 metadata |
| `internal/core/algorithm/ngt/ngt.go` | `SaveIndexWithPath` | 核心委托落盘，服务层不自写核心格式 |
| `pkg/agent/core/ngt/service/ngt_test.go` | `Test_ngt_saveIndex_cancelledCtxFullSnapshot` | 已取消 ctx 下的完整快照回归 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Go errgroup 文档](https://pkg.go.dev/golang.org/x/sync/errgroup)：理解群组和等待，不替代文件系统语义。

## 与主核 / AI 的关系

主核若管理向量图与关系映射，可以把独立大对象的并行写入与全局提交点分层：映射与索引体可并行，关联它们的元数据后发，失败时根据备份确定可用副本。不能只凭 fsync 就能宣称跨文件事务，存储布局、加载和恢复还需相互验证。

对 AI 检索索引同样如此：训练或建图代次决定是否值得保存，服务应防范两个后台保存同时重写相同产物。代次记录可以让重复的开销变少，但任何在成功之后追加的作者错误、取消或报告失败，还应知道“已写入≠报告成功”，并决定是否重试。
