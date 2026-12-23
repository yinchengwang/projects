---
project: vald
feature: faiss-save-persist
title: Faiss 的 SaveIndex：索引、KVS 双文件与 metadata 并发写出后再切目录
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/faiss/service/faiss.go
    symbols: [faiss, SaveIndex, saveIndex, saveKVS, moveAndSwitchSavedData, CreateAndSaveIndex, mktmp, kvsFileName, kvsTimestampFileName, faissIndexFileName]
  - path: pkg/agent/core/faiss/service/faiss_test.go
    symbols: [Test_faiss_saveIndex_rollbackOnError, Test_faiss_saveIndex_cancelledCtxFullSnapshot, Test_faiss_saveIndex_indexFile, pathRecordingCore, saveOKCore]
  - path: pkg/agent/internal/metadata/metadata.go
    symbols: [Store, Load, Metadata, Faiss, AgentMetadataFileName]
  - path: pkg/agent/core/faiss/handler/grpc/index.go
    symbols: [SaveIndex]
  - path: internal/core/algorithm/faiss/faiss.go
    symbols: [SaveIndexWithPath, SaveIndex]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [SaveIndex, saveIndex]
---
# Faiss 的 SaveIndex：索引、KVS 双文件与 metadata 并发写出后再切目录

## 先讲个场景

重启一个向量检索节点，内存里的东西全部消失。节点能从磁盘恢复的，不只是近似索引本身：Faiss 里的内部标签只是一个个整数，查询返回的近邻要换回业务侧的 UUID，得靠存放 UUID 与标签对应关系的那两份映射文件；时间戳同样要落盘，重启后新旧版本谁胜出才有依据。如果保存时只写了索引而没写映射，或者五份文件里少了一份、混入了上一代的文件，加载方就会得到互相矛盾的目录。这一页讲的是 `SaveIndex` 在这一层怎么把一次建索引的成果变成一个可以放心加载的目录：哪些文件由并发协程写，哪份元数据写在最后，为什么它必须等前面全部成功，以及“切换目录”在 Copy-on-Write 模式下才是真正的提交点。重点不在已经讲过的切换细节，而在这套落盘路径覆盖了哪些文件、各自怎样写出、失败时留下了什么。

## 一句话职责

`SaveIndex` 是把内存中的已训练 Faiss 索引与 KVS 快照一起持久化到磁盘的入口：非内存模式下调用 `saveIndex`，后者按代次去重、等待正在进行的建索引与保存结束、加锁后并发执行索引写入与三路可选的文件写出，全部成功才经 `metadata.Store` 写元数据，再由 `moveAndSwitchSavedData` 完成目录切换。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-faiss-save-timeline" data-kind="timeline-gantt" data-title="一次保存里的几路写入：全部成功后才写 metadata.json 并切换目录"></figure>

一次成功保存的时间轴可以概括为“准备、并发写、汇合、收尾”。准备阶段判断这一代是否已经保存、有没有训练完成，然后等 `IsIndexing()` 与 `IsSaving()` 都变为假，把 `saving` 置真，取得 `smu`，并保证目标目录存在。并发写阶段有三路可能同时跑：`saveKVS` 写 UUID 到内部编号的映射与时间戳两份文件，`core.SaveIndexWithPath` 把 Faiss 索引写到 `faiss.index`，以及一个仅在 `fmap` 非空时才真正写到磁盘的 invalid 映射协程。它们运行在同一 `errgroup` 下，由 `eg.Wait()` 聚合结果。全部无错后，`metadata.Store` 把 `IndexCount` 写进 `metadata.json`，最后在 Copy-on-Write 模式下交换目录。

这里的“提交”有两层要看清楚。第一层是 `eg.Wait()` 之后的元数据写入：它只在所有数据文件都成功之后才执行，因此一份带正确索引计数的元数据本身就说明数据文件齐了。第二层是目录切换：当 COW 关闭时，文件直接写在 `f.path` 下，元数据写完即已生效；当 COW 打开时，文件写进临时目录，经 `moveAndSwitchSavedData` 把旧的认定目录挪成 `backup`、把临时目录挪成认定目录，才算对外可见。只有两者合在一起，才能说一次保存已经“提交”。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-faiss-save-layout" data-kind="struct-layout" data-title="path 目录里的文件：Faiss 的单文件索引与 NGT 的目录索引共用同一套 sidecar"></figure>

要理解保存，先看一个已提交的索引目录里有哪些文件、由谁写出。下表列出 Faiss 的全部文件，并给出 NGT 同位置的文件名以便对照。

| 文件（Faiss） | 内容 | 写入方 | 出现条件 |
| --- | --- | --- | --- |
| `faiss.index` | 训练后的 Faiss 索引本体 | `core.SaveIndexWithPath` → `faiss_write_index` | 每次保存 |
| `faiss-meta.kvsdb` | gob 编码的 `map[string]uint32`：UUID 到内部标签 | `saveKVS` 前台 | `f.kvs.Len()>0` 且 `path` 非空 |
| `faiss-timestamp.kvsdb` | gob 编码的 `map[string]int64`：UUID 到时间戳 | 同一 `saveKVS`，紧接上一份之后 | 同上 |
| `metadata.json` | `Metadata{Faiss: &Faiss{IndexCount: kvsLen}, IsInvalid: false}` | `metadata.Store` | 每次保存且前面成功 |
| `invalid-faiss-meta.kvsdb` | gob 编码的 `fmap`：UUID 到 `int64` 标签 | `saveIndex` 中一个独立协程 | `len(fmap)>0` 且 `path` 非空 |

这几个常量定义在 `faiss.go` 顶部：`kvsFileName` 为 `faiss-meta.kvsdb`，`kvsTimestampFileName` 为 `faiss-timestamp.kvsdb`，`faissIndexFileName` 为 `faiss.index`；元数据文件名 `AgentMetadataFileName` 为 `metadata.json`。NGT 的对应常量是 `ngt-meta.kvsdb`、`ngt-timestamp.kvsdb`，索引本体是一整个目录而非单文件，保存时把 `path` 直接交给核心。两族除了这两个名字和索引形态外，目录里其余部分同名同格式：一样的 `metadata.json`、一样的 invalid 文件名规则。

`kvsLen` 是元数据里的 `IndexCount`，它不是从结构体上随便读来的长度，而是 `saveKVS` 里 `kvs.Range` 每访问一个键就 `atomic.AddUint64(&kvsLen, 1)` 累加出的实际快照条数。这个计数与两份 KVS 文件同源，所以即使 `f.kvs.Len()` 之后因并发写入而变化，元数据记录的是写进文件的那一刻。当 `f.kvs.Len()>0` 不成立时 `saveKVS` 根本不启动，`kvsLen` 保持零值，元数据里的 `IndexCount` 就是 0。

把内存里的记录摊开来看，这三个数据结构分别承载不同的关系。`kvs` 是双向映射：一侧按键找 UUID 对应的内部编号与时间戳，另一侧按内部编号找回 UUID；保存时只沿第一条方向用 `Range` 遍历，写出 UUID 到 oid 与 UUID 到时间戳两张表。`kvsLen` 与 `f.kvs.Len()` 不同，前者是这一轮真正被遍历并写出的条数，后者是启动保存那一刻映射报告的当前长度，并发插入可能让它偏大或偏小。`f.fmap` 是第三种数据，键是 UUID，值是 `int64` 类型的编号，它不是普通映射的副本，而是删除失败、等待重试的对象清单；它的条数决定 invalid 文件会不会写出。结构体内还有几个把这一轮保存串起来的字段：`nocie` 是已成功完成的建索引次数，`lastNocie` 是最后一次成功保存覆盖到的代次，二者不相等才说明有未落盘的新一代；`saving` 与 `indexing` 是原子标志，等待循环靠它们判断是否可以动手；`smu`、`fmu`、`cowmu` 分别保护落盘、无效映射与目录切换的不同阶段；`tmpPath` 在 COW 模式下指出当前要写的临时目录，`basePath`、`oldPath` 则记着根目录与旧目录的位置。把这些字段放在一张图中看，就能理解后续每个步骤在保护或改变哪一部分状态。

文件编码也需要说明。两份 KVS 文件与 invalid 文件都用 gob 序列化一个 Go 映射，写入前先 `gob.Register` 对应类型；映射的表头与内容由标准库决定，本页不承诺其字节布局或跨语言可读性。`metadata.json` 是 JSON，服务层只填 `Faiss` 子结构与固定为假的 `IsInvalid`；加载时由 `agentMetadata.Faiss.IndexCount` 给出这一代应有的条数，供一致性比对使用。需要注意，`kvsLen` 的类型是 `uint64`，两个快照映射的键分别是 `string` 而值分别是 `uint32` 与 `int64`；它们与 `metadata.Faiss.IndexCount` 的 `uint64` 在类型上对齐，因此元数据里的数字就是快照条数本身，无需另行换算。

## 怎么实现的

### 入口：两重门与代次去重

公开的 `SaveIndex` 先开一个名为 `vald/agent-faiss/service/Faiss.SaveIndex` 的 span；如果 `f.inMem` 为真则直接返回 nil，因为内存模式没有磁盘可写。进入 `saveIndex` 后先读当前代次 `nocie := f.nocie.Load()`，若 `f.lastNocie.Load() == nocie` 或 `!f.isTrained.Load()` 就直接返回 nil。这避免了同一代索引被重复写出，也避免在第一次训练完成以前把半成品当作有效索引保存。

<figure class="wiki-viz" data-viz="vald-faiss-save-flow" data-kind="flow-chart" data-title="KVS 为空与不为空：KVS 协程缺席，索引与元数据照写"></figure>

### 抢占与回滚：lastNocie 的 Swap 和 CompareAndSwap

通过入口判断后，`prev := f.lastNocie.Swap(nocie)` 把“这一代已保存”的标记提前打上，函数声明为命名返回值，并在 defer 中于 `err != nil` 时 `CompareAndSwap(nocie, prev)` 把它改回旧值。提前标记是为了让并发的 `SaveIndex` 调用在这轮写完前就能看到同一代已被认领；失败时回滚则是为了让下一次保存还能重试。`Test_faiss_saveIndex_rollbackOnError` 把 `indexing` 设为真并用已取消的上下文调用两次 `saveIndex`，每次都应得到 `context.Canceled`，且 `lastNocie` 回到零——如果没有回滚，失败一次后这一代就会永远被当成已保存而跳过。

### 等待与加锁：先等空闲，再置 saving

接下来是一个循环：只要 `f.IsIndexing() || f.IsSaving()` 为真就 `runtime.Gosched()` 让出时间片，并每秒通过一个 ticker 的 `select` 观察上下文取消，取消则返回 `ctx.Err()`。等两个状态都空闲后才把 `f.saving` 置真。此时 `defer f.gc()` 与 `defer f.saving.Store(false)` 已经挂好，保证无论后面如何返回，标志都会被恢复。

### 取锁与建目录：saving 与 smu 是两把不同的锁

等待循环通过后，`saveIndex` 在写任何文件前先 `f.smu.Lock()` 并 defer 解锁。KVS 的写入方把目录当作副作用创建，而索引写入方不会创建目录，因此这里先对目标 `path` 执行 `file.MkdirAll`。之前的等待是靠原子标志与毫秒级的轮询，锁则是让两个同时进入保存、但代次不同的调用在文件写入阶段真正互斥。源码中已经有了 `defer f.saving.Store(false)` 与 `defer f.gc()`，再加上 `defer f.smu.Unlock()`，三者的执行顺序与栈式 defer 一致。

### 决定写到哪儿：tmpPath 或 path

`path` 由一行 `if f.enableCopyOnWrite` 决定：开启时取 `f.tmpPath.Load().(string)`，关闭时取 `f.path`。在 COW 模式下，构造函数里 `f.path` 已被改成 `basePath/origin`，`f.oldPath` 指向 `basePath/backup`，`tmpPath` 是初始化时 `mktmp` 在系统临时目录下建出的另一个目录。于是“当前认定的数据”在 `origin`，“上一代”在 `backup`，本次要写的数据在临时目录；三者不在同一处，切换时才有东西可换。

### KVS 非空才启动 saveKVS 协程

`if f.kvs.Len() > 0 && path != ""` 为真时，才向 `eg` 添加一路 `f.saveKVS(ectx, path, &kvsLen)`，并用 `safety.RecoverFunc` 包住，防止 panic 逃逸出协程。`saveKVS` 先用 `make(map[string]uint32, f.Len())` 与 `make(map[string]int64, f.Len())` 分配两个快照，再以 `context.WithoutCancel(ctx)` 填充 `f.kvs.Range`：每一次回调都在 `mu` 下同时写入 `m[key]=id` 与 `mt[key]=ts`，并对 `kvsLen` 做一次原子加一。随后先写映射文件、再写时间戳文件，每份都是 `file.Open(..., O_WRONLY|O_CREATE|O_TRUNC, fs.ModePerm)` 创建并以 `gob.Register` 注册类型后 `gob.NewEncoder(fi).Encode(&m)`，紧接着 `fi.Sync()`。关闭时如果出错会把错误并入返回的 `err`。两个映射在函数末尾置空以尽早释放引用。

### invalid 映射协程：只有 fmap 非空才写

另一路协程先取 `fmu` 读 `len(f.fmap)`。大于零且 `path` 非空时打开 `invalid-faiss-meta.kvsdb`，把 `fmap` 以 `map[string]int64` 经 gob 编码后在 `fmu` 下编码，再调用 `Sync`。在 `fmap` 空时这一路立刻返回 nil，不产生文件。`fmap` 存的是删除失败、尚未在底层删除的编号，把它落到 invalid 文件是为了加载时能接续处理，所以命名用 `invalid-` 前缀。NGT 的同一路在 NGT 的 `saveIndex` 中几乎逐行对应。

### 并发写索引：SaveIndexWithPath 与目录的前提

索引写入这一路调用 `f.core.SaveIndexWithPath(file.Join(path, faissIndexFileName))`，在核心 `SaveIndexWithPath` 里把路径转成 C 字符串、加读锁、调用 `C.faiss_write_index`，返回 `ErrorCode` 时给出 `failed to faiss_write_index`。C 层 `faiss_write_index` 按 `methodType` 分派到 IVFPQ 或二进制 IVF 的写函数，调用 `faiss::write_index`，捕获异常返回失败。因为原生写函数需要一个文件路径、无法写目录，服务层才必须传 `join(path, "faiss.index")` 而不是 `path`；`Test_faiss_saveIndex_indexFile` 用 `pathRecordingCore` 替身验证了传入的正是这个文件路径，同时验证目录即便原本不存在也会被预先创建。`saveKVS` 与 invalid 两路在各自文件上 `Open`、`Encode`、`Sync`；索引这一路在服务层没有额外的 sync 调用，是否调用 `fsync` 要看原生 `write_index` 的实现与平台。

### 汇合点：eg.Wait 是第一个硬关卡

三路协程挂到同一 `errgroup` 后，`err = eg.Wait()` 阻塞到它们都返回；只要错误非 nil，函数立刻返回。因为返回值是命名变量 `err`，这条提前返回会触发占位时挂上的 defer：`lastNocie` 回滚，随后 `saving` 置假，`smu` 解锁。此时可能有协程已经写完自己的文件，也可能有的文件只写了一半，但整轮已被视为未提交，元数据不会写。

### 元数据：Store 的原子替换与目录同步

全部数据文件成功后，才调用 `metadata.Store(file.Join(path, metadata.AgentMetadataFileName), &metadata.Metadata{IsInvalid: false, Faiss: &metadata.Faiss{IndexCount: kvsLen}})`。`Store` 写的是 `metadata.json.tmp`：打开、`json.Encode`、`f.Sync`、`f.Close`，再用 `os.Rename` 原子替换到 `metadata.json`，失败路径会 `os.Remove` 临时文件；成功之后再 `syncDir` 同步目录项，这一步失败只告警。于是任何时刻看到的 `metadata.json` 要么是旧内容要么是完整的新内容，不会出现空文件或半截 JSON。值得注意，`Store` 用的是 `Faiss` 字段，`NGT` 字段为 nil；`metadata.Load` 时 Faiss 服务只认 `agentMetadata.Faiss`，`omitempty` 也保证序列化文件里不会夹带另一个族的字段。

### 目录切换：moveAndSwitchSavedData 才是提交点

`metadata.Store` 成功后调用 `moveAndSwitchSavedData(ctx)`。关闭 COW 时它立刻返回 nil：数据本来就写在 `f.path`，到这里已经完成。开启 COW 时它在 `cowmu` 下依次 `file.MoveDir(f.path, f.oldPath)`、`file.MoveDir(path, f.path)`，第二步失败则尝试 `file.MoveDir(f.oldPath, f.path)` 回滚并返回；成功后 defer 的日志报错之外，最后调用 `f.mktmp()` 在系统临时目录新建一个空的临时目录，并把 `tmpPath` 指向它，供下一次保存使用。`MoveDir` 优先用 `rename`，失败时可能走复制加重命名的兜底路径并清理中间临时名；这一步的具体语义在 Copy-on-Write 专页展开。就本页而言，关键是它在 `metadata.Store` 之后，并且只有 COW 开启时存在。

### 测得的边界：取消的上下文与全量快照

`Test_faiss_saveIndex_cancelledCtxFullSnapshot` 构造一百条 KVS 记录后传入一个已取消的上下文，断言 `saveIndex` 返回 nil，再从磁盘读回两份 gob 文件各有一百条，并断言 `metadata.Faiss.IndexCount == 100`。之所以要这样测，是因为 `kvs.Range` 遇到取消会静默提前停止，若快照用原上下文取，写下的会是一个被截短的映射；而文件写入本身并不观察上下文，结果就是一份“看起来成功”的残缺文件。现在快照以 `context.WithoutCancel` 取全量，文件写入仍然不理会取消信号：一旦进入写入阶段，取消不会让这一轮中途停下。上下文只在前面的等待循环里起作用。

### 另有一个方法名相同但语义不同的 SaveIndex

`internal/core/algorithm/faiss` 的 `faiss.SaveIndex()` 是核心层的接口方法，它把索引写到构造时给的 `idxPath`，而服务层的 `SaveIndexWithPath` 才会写调用者指定的路径。服务层 `CreateAndSaveIndex` 的流程是先 `f.CreateIndex(ctx)`，对未提交索引错误、取消与超时放行，然后调用 `f.SaveIndex(ctx)`。`CreateIndex` 成功时会 `f.nocie.Add(1)`，所以紧接着的保存会看到新代次。

## 一次操作里数据怎么变

假设 `enableCopyOnWrite` 为真，某轮 `CreateIndex` 成功后 `nocie` 从 7 变成 8，内存里有三条 KVS 记录与一个待处理的 invalid 编号。调用 `SaveIndex(ctx)`：`inMem` 为假进入 `saveIndex`，`lastNocie` 还是 7，不等于 8，且 `isTrained` 为真，于是 `Swap` 把 `lastNocie` 变成 8 并记下 `prev=7`。等待循环在确认没有并行建索引或保存后退出，`saving` 置真，`smu` 加锁，`path` 取 `tmpPath` 指向的临时目录，`MkdirAll` 确保它存在。此时 `kvs.Len()` 为 3，于是启动三路协程：`saveKVS` 在快照里累加 `kvsLen` 得到 3，写出 `faiss-meta.kvsdb` 并 `Sync`，再写出 `faiss-timestamp.kvsdb` 并 `Sync`；`invalid` 协程因为 `fmap` 非空写出 invalid 文件并 `Sync`；索引协程把 `faiss.index` 写到同一临时目录。三路都返回 nil，`eg.Wait()` 得到 nil。

接着 `metadata.Store` 在临时目录里生成 `metadata.json.tmp`，编码 `{"faiss":{"index_count":3},"is_invalid":false}`，`Sync` 后改名成 `metadata.json` 并同步目录。然后 `moveAndSwitchSavedData` 在 `cowmu` 下把原来的 `origin` 挪到 `backup`、把临时目录挪到 `origin`，再 `mktmp` 建一个新的空临时目录。函数返回 nil，各 defer 依次把 `saving` 置假（并按配置可能调用 `gc`）并解锁 `smu`。此刻磁盘上被认定的是 `basePath/origin`，里面是这一轮的一整套文件；`basePath/backup` 是上一代。

若同一轮里 `kvs.Len()` 恰好是 0：`saveKVS` 协程不启动，`kvsLen` 保持 0，索引协程照样写出 `faiss.index`，`eg.Wait()` 只等两路（或一路），元数据里 `index_count` 为 0，目录照常切换。不会因为“没有数据”而跳过整个保存，也不会留下没有元数据的索引文件。

若索引协程在这一轮失败：`eg.Wait()` 返回错误，函数走命名返回的 defer，`lastNocie` 用 `CompareAndSwap(8, 7)` 恢复成 7，`saving` 置假，`smu` 解锁，**不**调用 `metadata.Store`，**不**切换目录。临时目录里可能已经有一份完整的 `faiss.index` 与两份 KVS 文件，但没有元数据；被认定的 `origin` 仍是上一代。下一次 `SaveIndex` 因 `lastNocie(7)` 不等于当前 `nocie(8)` 会再次尝试。若失败发生在 `metadata.Store` 或目录切换，占位回滚同样适用；此时需注意 `moveAndSwitchSavedData` 内部对第一步 `MoveDir` 失败只告警，后续行为以该函数返回值为准。

最后看同一代再次调用 `SaveIndex`：`nocie` 仍是 8，`lastNocie` 已是 8，第一道判断 `lastNocie == nocie` 成立，直接返回 nil，没有任何锁、目录或文件动作。直到下一次 `CreateIndex` 把 `nocie` 加为 9，保存才会真正写出新文件。

## 关键取舍

- **元数据后写，换一个清晰的提交边界。** `eg.Wait()` 之后再 `metadata.Store`，使一份完整的元数据隐含“数据文件都已写成功”。代价是如果写入中途崩溃，目录里可能有一组没有元数据的新数据文件；对 `origin`/`backup` 的切换放在最后，让这组没有元数据的文件留在不被认定的位置。
- **KVS 两份文件放在同一协程里串行写。** 映射与时间戳来自同一份快照，串行写出顺序可预期，且只有一份错误返回值；代价是 KVS 写入不能像索引与 invalid 那样互相并行。存在空 `kvs` 时省掉这条路径的 IO。
- **快照用 `WithoutCancel` 取全量。** 取消会使 `Range` 静默提前停止，而写文件并不观察取消；与其让元数据计数与截短的文件“一致”，不如保证快照完整、取消只在前面的等待循环生效。
- **代次标记先占后核。** 先 `Swap` 再去等锁写盘，让并发保存互不重复；失败再 `CompareAndSwap` 回滚，守住“失败不吞掉以后重试”的底线。
- **不清理无效文件。** 注释写着 `no cleanup invalid index`：保存不会先删掉上一次遗留的 `invalid-*.kvsdb`，只有在 `fmap` 非空时才覆盖写出；文件的存在与否不能单独作为本轮是否产生 invalid 项的判断。

## 边界与常见误解

- **清单说的“kvs 快照、训练状态一起写到目录，再切目录”需要拆开理解。** 落到磁盘的 KVS 是两份文件：`faiss-meta.kvsdb` 与 `faiss-timestamp.kvsdb`，不是一份；而“训练状态”没有独立的文件。磁盘上能反映训练是否完成的只有元数据里的 `IndexCount`，服务层是否已训练的内存标志 `isTrained` 不被直接序列化；未训练时 `saveIndex` 在入口就返回，不会写出任何文件。
- **目录切换不是每次都发生。** 只有 `enableCopyOnWrite` 为真，`moveAndSwitchSavedData` 才做重命名；关闭 COW 时保存直接写在 `f.path` 下，没有临时目录与 `origin`/`backup`。另外 `SaveIndex` 在 `f.inMem` 时什么也不做。
- **空 KVS 不等于空保存。** 空 KVS 只跳过 `saveKVS` 这一个协程，`faiss.index` 与 `metadata.json`（`IndexCount` 为 0）仍会写出，COW 下照常切换目录。旧目录里若留有上一次的 `faiss-meta.kvsdb`，本次不会去删它；但认定目录是本次新目录，加载方以元数据的 `index_count` 为准。
- **`metadata.Store` 成功不意味着切换完成。** 当 COW 开启，真正的提交点是 `moveAndSwitchSavedData` 中的第二次 `MoveDir`；函数返回错误时本轮整体失败，代次回滚。关闭 COW 时，元数据写完即生效。
- **索引文件的 `Sync` 归属要分清。** 两份 KVS 文件与 invalid 文件在服务层调用 `Sync`；`faiss.index` 由原生 `faiss::write_index` 写出，服务层不额外同步。断言“所有文件都已 fsync 落盘”超出了本页代码能保证的范围。
- **`fmap` 非空才生成 invalid 文件，不空也不代表没有。** 这只说明本轮内存里的 invalid 映射是在磁盘上写出的，不代表目录中不存在上一轮遗留的 invalid 文件。

## 源码落点

| 路径与符号 | 对应动作 |
| --- | --- |
| `pkg/agent/core/faiss/service/faiss.go`：`SaveIndex`、`saveIndex` | 内存模式短路、代次去重与回滚、等待、锁、并发写出、元数据、切换 |
| `pkg/agent/core/faiss/service/faiss.go`：`saveKVS` | 两份 gob 文件的全量快照、`Sync`、`kvsLen` 计数 |
| `pkg/agent/core/faiss/service/faiss.go`：`moveAndSwitchSavedData`、`mktmp`、`CreateAndSaveIndex` | 目录交换、新临时目录、建后保存的衔接 |
| `pkg/agent/core/faiss/service/faiss_test.go`：`Test_faiss_saveIndex_rollbackOnError`、`Test_faiss_saveIndex_cancelledCtxFullSnapshot`、`Test_faiss_saveIndex_indexFile` | 代次回滚、取消下全量快照、索引文件名与目录创建 |
| `pkg/agent/internal/metadata/metadata.go`：`Store`、`Load`、`AgentMetadataFileName` | 临时文件、`Sync`、`Rename`、目录同步及元数据结构 |
| `internal/core/algorithm/faiss/faiss.go`：`SaveIndexWithPath`、`SaveIndex` | 核心写文件、读锁与错误转换 |
| `pkg/agent/core/ngt/service/ngt.go`：`saveIndex` | NGT 同位的 `ngt-meta.kvsdb`、`ngt-timestamp.kvsdb` 与元数据写出 |

## 参考

- [Faiss 服务的保存实现](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss.go)
- [保存路径的测试](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss_test.go)
- [元数据的原子写入](https://github.com/vdaas/vald/blob/master/pkg/agent/internal/metadata/metadata.go)
- [NGT 服务的 saveIndex](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/service/ngt.go)

## 与主核 / AI 的关系

对 RAG 与其他向量服务来说，节点重启能否快速恢复，取决于索引与“标签到业务 ID”的映射是否作为一个整体持久化。这张页展示了 Faiss 封装怎样做到这一点：元数据只在全部文件写完后生成，目录切换再让整组文件对外可见；配合 `IndexCount` 与两份 KVS 的同一快照，恢复阶段可以核对数据是否齐全。应用层面可以把每一代索引当作不可变快照来规划备份与回滚窗口；至于检索结果本身的质量，仍由模型嵌入、索引参数与数据决定，与落盘格式无关。
