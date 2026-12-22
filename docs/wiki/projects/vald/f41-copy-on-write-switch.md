---
project: vald
feature: copy-on-write-switch
title: Copy-on-Write 切换与目录交换：新索引写进临时目录后再改名，失败靠旧目录回滚
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [ngt, newNGT, prepareFolders, migrate, copyNGT, saveIndex, moveAndSwitchSavedData, mktmp, initNGT, load]
  - path: internal/file/file.go
    symbols: [MoveDir, doMoveDir, MkdirTemp, DeleteDir]
  - path: internal/config/ngt.go
    symbols: [NGT]
  - path: pkg/agent/core/ngt/usecase/agentd.go
    symbols: [New]
---
# Copy-on-Write 切换与目录交换：新索引写进临时目录后再改名，失败靠旧目录回滚

## 先讲个场景

一个可写 NGT agent 正在为十多万条向量保存索引。磁盘上有上一次保存好的活动目录，内存里还挂着 `n.core` 与 `n.kvs`；如果这次保存直接覆盖活动目录里的 kvs、时间戳与核心文件，写到一半遇到磁盘满或者进程退出，下次启动读到的目录就可能一半是新、一半是旧。于是运维打开 `enable_copy_on_write`，希望在保存过程中，读侧一直看到一个完整可用的目录。

源码给出的做法是：`prepareFolders` 在用户配置的路径下统一布置三个名字——`origin` 放活动索引，`backup` 放上一份，`broken` 收留启动失败的残骸；另外每次保存先往 `os.TempDir()/vald` 下的临时目录写完，再通过 `moveAndSwitchSavedData` 把旧活动目录改名成 `backup`、把临时目录改名成 `origin`。这套机制保护的是“索引目录整体切换”，而不是数据库式的日志重放，也不是给每一次写请求提供快照——读请求实际用的是内存里的核心索引与映射。

## 一句话职责

开启 CoW 时，`saveIndex` 把三路数据与 `metadata.json` 写入 `tmpPath`，全部成功后在 `smu` 窗口内调用 `moveAndSwitchSavedData`：持 `cowmu` 先把 `n.path`（`origin`）改名为 `n.oldPath`（`backup`），再把临时目录改名为 `n.path`，最后 `mktmp` 准备下一轮的空临时目录；第二步失败时把 `backup` 改回 `origin`。

## 机制是什么

### 三个目录名与一个临时路径

`prepareFolders` 先把配置路径去重分隔符并转成绝对路径，记作 `basePath`；随后令 `oldPath = basePath/backup`、`path = basePath/origin`、`brokenPath = basePath/broken`。不论 CoW 是否开启，`origin` 与 `broken` 都会创建；`broken` 下现有文件数写入 `nobic`。只有开启了 CoW，它才顺手建 `backup` 并通过 `mktmp` 在系统临时目录的 `vald` 子目录下建一个以纳秒时间命名的临时目录，存进原子值 `tmpPath`。旧布局的迁移只在关闭 CoW 时由 `migrate` 处理：路径里没有 `origin` 时，先把原目录整个搬到临时位置，再重建 `origin` 并把它放进去，因为目录不能直接移进自己的子目录。

### 读哪份目录，取决于谁是活动名字

启动时 `initNGT` 先 `load(ctx, n.path)`；失败时并不马上清空，而是记录日志、在需要时把可疑目录经 `backupBroken` 移入 `broken`，再尝试 `load(ctx, n.oldPath)`。如果活动目录能被解析但 `kvs` 条目比元数据里要求的少（`ErrIndicesAreTooFewComparedToMetadata`），代码还会比较两个目录的 `kvs` 数量决定用哪一份；都不行，最后才回退到兼容的 `basePath` 或从头 `rebuild` 一个空索引。所以 `backup` 不只是一个手工备份，它是启动恢复的正式备选。

### 这个机制不保证什么

CoW 保护的是磁盘上目录名的内容完整，不是写时复制语义下真正的页级快照；它也不阻止保存过程中 `SIGKILL` 留下的临时目录。`MoveDir` 在 `rename` 失败时会改用同目录 `tmp-*` 名字先把目标挪开，再回退为复制；这些是为了尽量让搬移成功而设的补救，`moveAndSwitchSavedData` 里也只有第二次改名失败时才有回滚尝试。

<figure class="wiki-viz" data-viz="vald-cow-switch-machine" data-kind="step-machine" data-title="开启 CoW 后一次保存：写临时目录、替换活动目录、重建下一轮临时目录"></figure>

## 数据结构长什么样

### ngt 里与目录有关的字段

`ngt` 结构体中，`basePath` 是规范化的根路径；`path` 是活动目录，即 `base/origin`；`oldPath` 是上一代目录 `base/backup`；`brokenPath` 是 `base/broken`；`tmpPath` 是一个 `atomic.Value`，存放本轮写入目标的绝对路径字符串，凡是开启 CoW 的路径都通过 `n.tmpPath.Load().(string)` 取它。另有一个记在 `nobic` 的坏索引计数、锁 `cowmu` 与 `smu`，以及表示是否启用 CoW 的 `enableCopyOnWrite`。需要特别区分：`path` 这个局部变量在保存时被赋值为“写到哪”，可能是 `tmpPath` 也可能是 `n.path`，它不会因为目录交换而被改写成新的字符串，只是那个字符串所指向目录的内容换了。

```text
basePath/                 （配置路径规范化后的值）
  origin/                 n.path     活动目录：读与写最终看这里
  backup/                 n.oldPath  上一代目录：启动失败时兜底
  broken/<纳秒>/          n.brokenPath 启动失败时搬走的残骸
os.TempDir()/vald/<纳秒>/ n.tmpPath   CoW 时本轮写入目标，切换后被改名成 path

目录交换成功之后：
  origin   ← 改名自 tmpPath（本轮新写出的索引）
  backup   ← 改名自原 origin（上一轮活动索引）
  tmpPath  ← mktmp 新建的空目录，等待下一轮
```

### prepareFolders 做了什么

1. 关闭 CoW 时先跑 `migrate`：没有 `origin` 子目录且根目录非空，就把内容搬去临时目录再回填到 `origin`。
2. `path` 去重复分隔符、转绝对路径；`oldPath`、`path`、`brokenPath` 三个字段由 `basePath` 拼出。
3. 确保 `origin` 与 `broken` 存在；数一遍 `broken` 里的条目更新 `nobic`。
4. 仅当 CoW 打开时确保 `backup` 存在，并 `mktmp` 生成一个临时目录。

### metadata 与文件

写到目录里的是 `kvsFileName`（`ngt-meta.kvsdb`）、`kvsTimestampFileName`（`ngt-timestamp.kvsdb`）、可选的 `invalid-ngt-meta.kvsdb`、核心索引文件以及最后原子替换的 `metadata.json`。`metadata.Store` 用同目录下的临时文件写、`Sync`、关闭后 `rename` 到 `metadata.json`。`saveIndex` 先把 `kvs` 的整个映射拷成一份快照，`kvsLen` 取的是这份快照的长度，之后才并行写正表与时间戳；`fmap` 非空且 `path` 非空时才写无效表；核心通过 `core.SaveIndexWithPath(path)` 写入同一目录。

### 临时目录、备份目录与启动恢复各拿什么用

理解这份布局时，可以把目录名字分成四类，各自有独立职责。第一类是活动目录 `origin`，进程启动时优先加载它，保存成功后它也承载最新一份写出结果。第二类是备份目录 `backup`，保存成功一次后里面是上一份活动目录；如果下一次保存的第二次改名失败，这里的内容会被搬回活动目录，程序重启时主目录读不出来也会来这里尝试。第三类是同根下的 `broken`，只有启动阶段发现现有目录已损坏、准备腾出位置重建时，`backupBroken` 才会把损坏的整份目录以纳秒时间命名搬进来；达到历史上限最早的一份会被删除。第四类是 `tmpPath` 指向的临时目录，它位于系统临时目录而不是数据根目录下，开启写时复制时本轮保存的所有新文件都先写在这里，交换成功后它会被改名为 `origin`，同时另一份新的空目录取代它在 `tmpPath` 中的位置。下面这张层级图把内存里的索引、这四类磁盘路径和启动加载顺序放在一起，可以对照着看哪些对象随目录交换移动、哪些对象仍只在进程内存中。

数据根目录下的文件也不是一份随手可拼的平面表：`ngt-meta.kvsdb` 保存从 uuid 到对象编号的正向映射，`ngt-timestamp.kvsdb` 保存时间戳，`invalid-ngt-meta.kvsdb` 只在失败映射非空时由失败映射编码写出，核心索引文件由 NGT 自己写出，最后才提交一份只包含计数与有效性标记的 `metadata.json`。这些文件必须待在同一个目录名字下整体切换；若把它们拆开分别改名，就可能出现正表已经是新的而核心文件仍是旧的情况，写临时目录再交换的动机正在这里。

<figure class="wiki-viz" data-viz="vald-cow-pointer-diff" data-kind="state-diff" data-title="目录交换前后：path、oldPath 与 tmpPath 指向什么"></figure>

## 怎么实现的

### newNGT 决定模式与目录准备好了没有

`newNGT` 首先根据 `cfg` 初始化 `ngt`。若 `n.path` 为空则进入内存模式 `n.inMem = true`，不调用 `prepareFolders`，CoW 开关此时没有磁盘目录可布。否则 `prepareFolders(context.TODO())` 在构造阶段建好 `origin`、`broken`，CoW 打开时还建 `backup` 与一个 `tmpPath`。随后 `initNGT` 从磁盘加载或重建核心与映射，并把 `indexing`、`saving` 两个原子标志显式置为 false。`enableCopyOnWrite` 来自 `cfg.EnableCopyOnWrite`，`WithCopyOnWrite` 选项也能改它；`usecase/agentd.go` 的 `New` 把配置值同时传给 `service` 的选项。

### initNGT 的加载顺序与 backup 的正式地位

`initNGT` 先 `load(ctx, n.path, opts...)`。若成功返回，直接启动；若得到 `ErrIndexLoadTimeout` 则不再尝试，因为超时留下的 goroutine 还在写 `n.core`。其它错误分两种：关闭 CoW 时直接 `rebuild(ctx, n.path, opts...)`；打开 CoW 时，如果错误是 `ErrIndicesAreTooFewComparedToMetadata` 且 `kvs` 非空，记下 `current` 供后面比较，否则在需要备份时调用 `backupBroken`，然后 try `load(ctx, n.oldPath, opts...)`。若 `backup` 加载成功且 `current` 非零却小于 `backup` 的条目数，则回到 `origin` 再试一次；若与原错误相同但核心已建好也算成功。两步都不行，就试 `load(ctx, n.basePath, opts...)` 走旧布局兼容；成功即把 `basePath` `CopyDir` 到 `n.path`；若 `current` 非零仍可接受偏少的主目录；最终都走不通时才关闭已有 `core`，在 `tmpPath` 下 `rebuild`，并重置 `kvs`。`backupBroken` 只在 `historyLimit > 0` 时工作，超限就按名字排序删掉 `broken` 里最旧的一份，然后把 `origin` 整个 `MoveDir` 进去，用 `MkdirAll` 重建 `origin`，更新 `nobic`。

### saveIndex 的三路写都指向 path 局部变量

`saveIndex` 依次判断只读副本、比较 `lastNocie` 与 `nocie`、等待 `indexing/saving/flushing` 清空，然后置 `saving=true`，清理失效索引，建立 `errgroup`。`path` 的取值是：`enableCopyOnWrite` 为真时从 `n.tmpPath.Load().(string)` 取，否则用 `n.path`。之后拿 `smu` 锁住全段。kvs 路打开时先 `Range(context.WithoutCancel(ectx))` 填两张 map，然后在同一个外层 goroutine 写时间戳、另起一个子 goroutine 写正表，各自 `gob.NewEncoder` 加 `f.Sync()`；fmap 路在 `fmu` 保护下编码；第三路 `core.SaveIndexWithPath(path)`。外层 `eg.Wait` 通过后 `metadata.Store(file.Join(path, metadata.AgentMetadataFileName), ...)` 写 `IsInvalid=false`、`IndexCount=kvsLen`，接着调用 `moveAndSwitchSavedData(ctx)`，成功才执行 `n.nopvq.Add(-beforeNopvq)`。

### moveAndSwitchSavedData 的两步改名与回滚

函数首先判断 `enableCopyOnWrite`，关闭则直接返回 nil。然后取得 `cowmu`，defer 解锁。第一步 `file.MoveDir(ctx, n.path, n.oldPath)`：若失败只 `log.Warnf`，`err` 随后被第二步赋值覆盖，也就是说第一步失败不会使函数返回错误。第二步 `path := n.tmpPath.Load().(string)` 后 `file.MoveDir(ctx, path, n.path)`；如果它失败，函数尝试 `return file.MoveDir(ctx, n.oldPath, n.path)` 把备份位里的旧目录搬回活动位置，并直接返回该次尝试的错误。若第二步成功，defer 里只记一条 warn 日志，然后返回 `n.mktmp()` 的结果：新目录的绝对路径被 `Store` 进 `tmpPath`。需要注意，第二次改名成功后旧的临时路径已经不存在；下一次保存使用新 `tmpPath` 的空目录，不会保留已提交的数据。

### MoveDir 在同文件系统上是一次改名

`MoveDir` 先确认源路径存在且是目录，然后调用包内 `rename`。如果目标已是非空目录，普通改名会失败：代码会把现有目标挪到同目录 `tmp-<纳秒>`（若已存在再追加计数），再重试 `rename(src, dst)`；若仍失败，则用 `CopyDir` 把源内容复制到这个临时位置，移除原目标后再改名过去。如果目标缺失或这是第二次尝试，它改走“同级 `tmp-copy-<base(dst)>`”暂存：先清理该暂存名、建目录、`CopyDir`，再把这个同级目录改名为目标，最后 `os.RemoveAll(src)`。所有回退错误都会组合返回；当回滚本身失败时保留临时路径而不删它，以防丢失旧副本。

### mktmp 用纳秒名为每轮分配写入目标

`mktmp` 同样先看 CoW 开关，关闭即返回 nil。目录名由 `file.MkdirTemp(file.Join(os.TempDir(), "vald"))` 产生，内部用 `strconv.FormatInt(time.Now().UnixNano())` 在基目录下拼出子目录并 `MkdirAll`。生成的路径写入原子值 `n.tmpPath.Store(path)`。如果 `MoveDir` 成功，则旧临时路径已改名为 `origin`；`mktmp` 在这里创建的空目录就是下一轮的新 `tmpPath`。如果临时目录与 `basePath` 不在同一文件系统，第二步改名会触发前面所述的同级复制路径，自然比直接 rename 昂贵，这是部署时配置临时目录位置要考虑的。

### copyNGT 与 regenerate 时目录如何保留

`RegenerateIndexes`（Flush）会经 `newNGT(n.cfg, n.opts...)` 生成新实例 `nn`，接着 `n.copyNGT(nn)` 把 `core`、`kvs`、`fmap`、`vq`、`path`、`tmpPath`、`oldPath`、`basePath`、`brokenPath` 与 `nobic` 拷到新实例上，再 `old.Close()`。因此一次 Flush 之后路径命名与 `tmpPath` 的指向保持不变；不过它在清目录时已经删掉 `origin`（以及 CoW 时的 `backup`），随后 `newNGT` 里的 `prepareFolders` 会重建 `origin`、`backup` 并 `mktmp` 新的临时目录，使三者重新可用。

## 一次操作里数据怎么变

先看写入阶段：假设活动目录 `origin` 里有上一轮保存的 `A`，`tmpPath` 指向的空目录准备写 `B`。`saveIndex` 里写数据的 `path` 始终是 `tmpPath`，所以三路写和 `metadata.Store` 都在临时目录进行；`origin` 里的 `A` 在此期间没被修改。`MoveDir(ctx, n.path, n.oldPath)` 若 `backup` 非空，会把 `backup` 先挪到同级 `tmp-*` 名，再把 `origin` 改名成 `backup` 再删掉那个 `tmp-*`；`origin` 这个名字此刻空出来。第二步 `MoveDir(ctx, path, n.path)` 把临时目录改名成 `origin`；`path` 这个名字不再存在。成功之后 `mktmp` 建出新空目录并存进 `tmpPath`。紧接着 `saveIndex` 扣减 `nopvq`；若开启了 `enableExportIndexInfo`，再导出指标。

再看失败分支。第二次改名失败时，此时 `backup` 里是旧 `A`，临时目录 `B` 还在临时路径上。函数返回 `MoveDir(ctx, n.oldPath, n.path)`：若该次搬移成功，活动目录 `origin` 又变成 `A`，`backup` 这个名字被腾出来。但 `n.tmpPath` 仍是那个临时目录 `B` 的名字，而 `B` 没被改名，所以下一轮保存会继续在这个目录里覆盖写 `B`，而不是新开目录——除非 `mktmp` 也被调用。若第一步改名失败，代码只记日志并继续第二次改名，没有回滚，目录布局可能变为新 `origin` 而 `backup` 保持原样。第三步 `mktmp` 失败则报错返回，但此时 `origin` 已经是新一轮内容。

从内存的角度对照看，这次操作期间 Go 堆里的核心索引和图并没有随着磁盘目录一起复制：并发请求仍读写内存中的 `n.core`、`n.kvs` 与待处理的插入、删除队列。磁盘上的写只是把某个时刻已经建好的索引与映射快照发布到目录中。如果下一次启动，程序先按活动目录加载元数据、正向映射、时间戳以及核心索引；活动目录缺失或解析失败，才转向备份目录；若两份目录的条目数都少于预期，则还会比较主备映射的条目多少来取舍。正因每个磁盘文件都用同一轮临时目录装齐后才整体亮相，重启时选中的才是完整的一代目录。失败回滚同样是目录层面的事：把旧的一代目录改回活动名字，内存中的索引与映射并不因此回退，这也是它能做到切换代价很小、却不能冒充存储引擎事务日志的原因。

<figure class="wiki-viz" data-viz="vald-cow-data-layers" data-kind="cache-hierarchy" data-title="内存索引、临时目录、活动目录与备份各自的角色"></figure>

## 关键取舍

- **同文件系统内 rename 快、跨文件系统会退化为复制**：临时目录默认在 `os.TempDir()/vald`，与数据目录未必同一挂载点。跨文件系统时 `doMoveDir` 只能把临时目录复制到目标同级的 `tmp-copy-*` 再改名，失去了“改目录项瞬间完成”的收益。
- **失败后最多保住上一代**：`backup` 只有一份，第二次保存成功后，再下一次保存会把上一份备份移走并删掉。因此保留了“上一个活动目录”，不是多版本历史；多份故障历史只有启动失败时的 `broken` 能按 `historyLimit` 保留。
- **代码里 `first MoveDir` 的错误不被返回**：这降低了第一步失败时的纠错能力；只能从日志里看到警告。回滚只在第二步失败时触发，这是源码结构决定的边界。
- **只保护目录整体，不保护并发读写**：`saveIndex` 的写入受 `smu`，切换受 `cowmu`，读请求走 `Search` 等路径时看的是内存 `core` 与 `kvs`，不等待磁盘交换。所谓“读侧看不到写了一半的索引”仅指按目录读盘的人；且目录改名本身不连读线程一起被封住。

## 边界与常见误解

1. **“写时复制”不是块级快照**：它是先写临时目录再整体换名字的应用层目录切换。内存里的 `n.core`、`n.kvs` 没有被复制；并发写入继续按插入、删除队列进行。
2. **`backup` 不等于任何时刻都能回滚**：只在 `moveAndSwitchSavedData` 第二次改名失败时才尝试把 `oldPath` 搬回 `path`；此外启动 `initNGT` 会回退读取 `backup`。运行期间没有“回滚到上一版”的 RPC。
3. **`rename` 的原子性有限定**：目标目录已存在时往往不是一次原子替换，`doMoveDir` 会先移走目标。另外 rename 没有保证父目录 `fsync` 后的掉电可见性，代码也没有对目录做 `fsync`。因此本页只主张“目录名字沿完整写出的目录切换”，不主张崩溃一致性证明。
4. **tmpPath 的目录切完就是空**：成功之后 `mktmp` 会换走 `tmpPath`，指向新建空目录；下一轮重新写新目录，所以旧数据不在新临时路径里，理解成“保存后临时目录里保留一份已提交副本”是错的。
5. **关闭 CoW 时 `n.path` 直接就是写入目标**：`path = n.path`，`moveAndSwitchSavedData` 直接返回；`backup`、`tmpPath` 不参与。只有打开 `enable_copy_on_write` 才有交换。
6. **历史目录的兜底要过 `kvs` 条目检查**：`initNGT` 会在主目录 `kvs` 比元数据少时比较 `origin` 与 `backup` 的 `kvs` 数量，不是无脑采用其中任意一个。

## 源码落点

- `pkg/agent/core/ngt/service/ngt.go`：`ngt` 结构里的 `basePath`、`brokenPath`、`oldPath`、`path`、`tmpPath`、`cowmu`、`smu`、`enableCopyOnWrite`；`newNGT` 的模式判断与 `prepareFolders`；`migrate` 的旧目录迁移；`initNGT` 的加载回退顺序；`backupBroken` 与 `needsBackup`、`rebuild`；`saveIndex` 选择 `path` 并落盘；`moveAndSwitchSavedData`、`mktmp`；`copyNGT` 保留路径；`RegenerateIndexes` 清目录后重新准备。
- `internal/file/file.go`：`MoveDir`、`doMoveDir` 的 rename 与复制回退，`MkdirTemp`、`DeleteDir`。
- `internal/config/ngt.go`：`NGT.EnableCopyOnWrite` 配置字段。
- `pkg/agent/core/ngt/usecase/agentd.go`：`New` 把配置中的 CoW 开关传给服务选项。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`pkg/agent/core/ngt/service/ngt.go` 的 `moveAndSwitchSavedData`、`mktmp`、`prepareFolders` 与 `initNGT` 是主要出处。
- [Vald 官方文档](https://vald.vdaas.org/docs/)：配置项与组件角色说明。
- [Go os.Rename 文档](https://pkg.go.dev/os#Rename)：理解改名在同一文件系统内的原子性边界与错误情形。
- 同项目组件页：[saveIndex 多路并发落盘](f40-save-index-parallel-persistence.md)、[Flush 与索引重建](f42-flush-and-regenerate.md)。

## 与主核 / AI 的关系

这是 vald agent 服务层自己的磁盘布局与切换机制，与向量主核的检索算法（NGT graph）无关；主核只通过 `SaveIndexWithPath` 把图与对象写进给定目录。对 AI 应用而言，它保障一次 RAG 向量写入/删除批次完成索引重建并保存后，重启或重新加载该活动目录时不会看到写了一半的目录；但检索请求在进程内直接读内存核心，不经过磁盘目录切换。
