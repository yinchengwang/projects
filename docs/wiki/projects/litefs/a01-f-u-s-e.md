---
project: litefs
feature: f-u-s-e
title: FUSE 挂载与只读保护
page_type: feature
schema_version: 2
refs:
  - path: fuse/file_system.go
    symbols: [NewFileSystem, Mount, InvalidateDB, InvalidateDBRange]
  - path: fuse/root_node.go
    symbols: [RootNode, lookupDBNode, Create, Remove, ReadDirAll]
  - path: fuse/database_node.go
    symbols: [DatabaseNode, DatabaseHandle, Setattr]
  - path: fuse/fuse.go
    symbols: [ParseFilename, ToError, FileTypeFilename]
  - path: db.go
    symbols: [Writeable, WriteDatabaseAt, WriteWALAt, CreateJournal, HasRemoteHaltLock]
  - path: litefs.go
    symbols: [ErrReadOnlyReplica, LockTypeHalt, Invalidator]
---

# FUSE 挂载与只读保护

## 先讲个场景

你把一个已经写好的服务搬上 LiteFS：进程启动参数里没有任何改动，只是把数据库路径从 `/data/app.db` 换成 `/litefs/app.db`。主节点上一切正常，读写都通；同一份代码部署到第二台机器上，服务启动成功、`SELECT` 也全都正常返回，但只要有一条 `INSERT` 进来，应用就收到一个“数据库只读”的错误。

这时候最自然的排查方向有三个，而且三个都错。第一，看 `ls -l /litefs`：`app.db` 的权限位是 `-r--r--r--`，于是判断“是文件权限问题”，`chmod 666 app.db` 之后重试——还是同样的错误，因为那个权限位根本不是拦截点。第二，怀疑是 LiteFS 把整个挂载点挂成了只读，于是去查挂载选项——挂载选项里并没有 `ro`。第三，用 root 绕开权限直接 `dd` 写库文件——拿到的是 `EIO`（输入/输出错误），既不是 `EPERM` 也不是 `EACCES`，说明拒绝发生在文件系统实现里，而且**不同的写路径给出的错误码还不一样**：`dd` 撞的是数据库页写那条不包装错误的分支，而 `sqlite3` 执行 `INSERT` 撞的是创建回滚日志那条包装过的分支，后者才会变成 `SQLITE_READONLY`。

真相是：**只读保护既不是文件权限，也不是只读挂载，而是每一个写回调入口处的一行 `if !db.Writeable()`**。`Writeable()` 的定义只有两个条件——自己持有租约（`store.IsPrimary()`）或者从主节点拿到了远程 HALT 锁。副本两者都没有，于是写数据库页、写 WAL、写回滚日志、创建回滚日志、删除数据库这几类动作全都在 FUSE 回调里被拒；而读路径一个检查都没有：副本必须能读，否则它连自己的定位文件都读不出来。

这一页讲的就是这层“虚拟数据目录”的构造：`/litefs` 上的一个文件名怎么被拆成“库名 + 文件类型”，怎么路由到六类节点，六类节点怎么各自把调用转给 `litefs.DB`，以及只读这条线为什么必须画在写回调里而不是画在权限位上。看懂之后你会明白三件事：为什么应用一行代码都不用改，为什么副本上有些文件即使 `chmod 777` 也写不进去，以及为什么 WAL、SHM 的权限位在主备两侧是同一个值。

## 一句话职责

`fuse.FileSystem` 把挂载点变成一个**虚拟的 SQLite 数据目录**：`RootNode.Lookup` 用 `ParseFilename` 把文件名拆成库名与 `litefs.FileType`，据此造出数据库、回滚日志、WAL、SHM、定位、锁六类节点之一并缓存；每个节点的 `Open`/`Read`/`Write`/`Fsync`/`Setattr` 都转发到 `litefs.DB` 的同名方法，而**只读保护的唯一判据是 `DB.Writeable()`（持有租约或持有远程 HALT 锁）在写方法入口处的那次检查**：失败时返回 `ErrReadOnlyReplica`，其中 WAL、回滚日志与删库三条路径经 `ToError` 映射成 `EACCES`，数据库页那条路径不映射、由 bazil 兜底成 `EIO`。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应一类真实事故：

1. **应用必须零改动**。SQLite 只认文件路径，它的 VFS 层不会为“我要被复制”留任何钩子；改应用意味着改 DSN、改驱动、改连接池，而且每个语言生态各改一遍。FUSE 把拦截点放在 VFS 之下、真实文件之上：SQLite 依然以为自己打开了一个普通文件，`pwrite` 依然是一次系统调用，它完全不知道这中间隔着一个会做事务级快照的用户态文件系统。**“不改一行代码”不是宣传语，它是把拦截点选在 VFS 之下的直接结果**——任何需要应用配合的方案，都等于把这件事重新做一遍。
2. **副本的误写必须立刻失败，而且要失败成 SQLite 认识的样子**。副本被误部署、运维手工改库、连接串指错机器，这三类事故的共同点是“写已经发生了”。如果只在事后靠校验和发现不一致，用户看到的是数据莫名回退；如果在写回调里拒绝，用户看到的是一条明确的 `SQLITE_READONLY`。所以错误不仅要产生，还要**穿过 FUSE 层被翻译成 SQLite 能识别的 errno**：`ToError` 把 `ErrReadOnlyReplica` 转成 `EACCES`，SQLite 的 unix VFS 把 `EACCES` 归成 `SQLITE_READONLY`。**注意这条翻译不是全局生效的**——`WriteDatabaseAt` 那条路径没走 `ToError`，所以同一个 `ErrReadOnlyReplica` 在应用侧会变成 `EIO`；错误码取决于你撞的是哪一道闸门。
3. **一个数据库是一组文件，名字必须能同时定位两者**。SQLite 的事务语义摊在四个文件上：`database`、`-journal`（回滚日志模式）、`-wal` 与 `-shm`（WAL 模式）。LiteFS 要为每个库维护 TXID、校验和、LTX 目录，所以它不能只认“一个路径”，必须能从 `app.db-wal` 这个名字同时拿到“库叫 app.db”和“这是 WAL 文件”。`ParseFilename` 就是这条路由规则的唯一实现，六个文件类型共用一套后缀约定。

### 它不解决什么

四条边界，四条都是新手最容易误判的地方：

- **不是网络文件系统**。挂载点只在本机，`/litefs` 不跨机器可见；跨机复制走 HTTP 客户端与 `LTX` 文件流，跟 FUSE 没有关系。所以“在 A 机器上写、在 B 机器上 `ls /litefs` 立刻看到”这件事不成立，B 上的副本要通过复制把事务应用进来。
- **不做权限系统**。`FileSystem` 只填 `Uid`/`Gid` 两个字段，没有 ACL、没有能力位；`AllowOther` 只是往挂载选项里加一个 `fuse.AllowOther()`，而它还需要 `/etc/fuse.conf` 里的 `user_allow_other` 配合，源码注释里写明了这一点。所以“让另一个用户访问挂载点”是两处配置同时生效的结果，不是 LiteFS 能单方面决定的事。
- **不负责让副本数据变新**。副本上的 `database` 文件由后台事务持续改写，`Attr` 每次 `stat` 一次底层文件取 `size` 正是为了跟上它；但“什么时候变新”由租约与复制链路决定，不是 FUSE 层的事。
- **不是“整个挂载点只读”**。这是最需要纠正的一条：只读是**逐路径判定**的。副本上 SHM 的写入完全不拦（`WriteSHMAt` 里没有任何 `Writeable()` 检查），新建数据库、新建 WAL、新建 SHM 也不拦；被拦的只有数据库页写、回滚日志的创建/写/提交、WAL 写、以及数据库文件的删除。后面「边界与常见误解」会把这张表逐格摊开。

### 上下游是谁

- **上游**是 `cmd/litefs` 的挂载命令：`Run` 先 `initStore` 建 `Store`、再 `initHTTPServer`、再按配置造 `Leaser`、然后 `openStore` 打开数据目录，最后 `initFileSystem` 里 `fuse.NewFileSystem` 加 `Mount`，并把 `Store.Invalidator` 指到这个 `FileSystem` 上——**挂载与失效回调是同一次接线**，少了后半句，写进内核页缓存的数据就永远不失效。
- **下游**是 `litefs.DB` 的三十来个方法：`OpenDatabase`、`ReadDatabaseAt`、`WriteDatabaseAt`、`OpenWAL`、`WriteWALAt`、`CommitJournal`、`ApplyLTXNoLock` 等等。FUSE 层自己**不碰任何磁盘布局**，它只做名字解析、模式位、句柄生命周期与错误翻译。
- **邻居**是 `litefs.Invalidator` 接口的另外五个方法（`InvalidateSHM`、`InvalidatePos`、`InvalidateEntry`、`InvalidateLag`），它们被 `DB` 与 `Store` 在状态推进时反向调用——FUSE 既是下游也是回调方，这个双向关系是理解整个包的关键。

<figure class="wiki-viz" data-viz="litefs-fuse-layers" data-kind="arch-layers" data-title="应用、SQLite、内核 FUSE 与 litefs 回调的分层：哪一层能看到真实文件，哪一层只看到名字"></figure>

## 数据结构长什么样

### FileSystem 与 RootNode

`FileSystem` 是挂载点的持有者，字段不多但每个都有分工：

| 字段 | 类型 | 作用 |
|---|---|---|
| `path` | `string` | 挂载点路径，`Path()` 返回它，`Mount` 时 `MkdirAll` 建出来 |
| `store` | `*litefs.Store` | 数据目录的所有者，所有节点都从这里拿 `DB` |
| `conn` | `*fuse.Conn` | bazil 的挂载连接，`Unmount` 时置空 |
| `server` | `*fs.Server` | 请求分发器，也是 `InvalidateNodeData` 的发起者 |
| `root` | `*RootNode` | 根节点，`Root()` 返回它，缓存表挂在它身上 |
| `AllowOther` | `bool` | 是否加 `fuse.AllowOther()` 选项 |
| `Uid` / `Gid` | `int` | 所有节点 `Attr` 里回填的属主，默认取进程自己的 |
| `Debug` | `bool` | 为真时把 `debugFn` 挂到 `fs.Config` 上当调试日志 |

`RootNode` 只有一个真实状态：`nodes map[string]fs.Node`，外加一把 `sync.Mutex`。这张表就是“文件名 → 节点对象”的缓存，`Node(name)` 供失效路径反查，`ForgetNode`/`ForgetNodeByName` 供 `Forget` 回调清表。`RootInode = 1` 是写死的常量，因为 FUSE 的根 inode 必须是 1。

**这张缓存表有一个必须记住的后果**：同一个文件名在进程生命周期内只会有一个节点对象。节点本身无状态（状态在句柄里），所以复用是安全的；但**文件名背后的 `*litefs.DB` 可能被换掉**——库被 drop 再重建时，`RootNode.nodes` 里那条旧节点指向的是已经作废的 `DB`。所以删除路径上要主动 `NotifyDelete` 并把派生文件一起通知内核，不能指望缓存自己过期。

### 六种文件类型与它们的后缀

`litefs.FileType` 有六个有效值（外加 `FileTypeNone`），`fuse.FileTypeFilename` 与 `fuse.ParseFilename` 是这对映射的正反两个方向：

| 类型 | 挂载点上的名字 | 节点 | 底层文件 |
|---|---|---|---|
| `FileTypeDatabase` | `<库名>`（无后缀） | `DatabaseNode` | `<data>/<库名>/database` |
| `FileTypeJournal` | `<库名>-journal` | `JournalNode` | `<data>/<库名>/journal` |
| `FileTypeWAL` | `<库名>-wal` | `WALNode` | `<data>/<库名>/wal` |
| `FileTypeSHM` | `<库名>-shm` | `SHMNode` | `<data>/<库名>/shm` |
| `FileTypePos` | `<库名>-pos` | `PosNode` | 无（虚拟文件，读时现算） |
| `FileTypeLock` | `<库名>-lock` | `LockNode` | 无（只承载 POSIX 锁） |

`ParseFilename` 的判断顺序是 journal、wal、shm、pos、lock，最后才回落成 database。顺序本身不产生歧义（每个分支都是精确后缀匹配），但**兜底必须是 database**：任何不以这五个后缀结尾的名字都被当成一个数据库文件，于是 `Lookup("app.db")` 打不开时会得到 `ENOENT`，而不会得到“未知类型”。

`FileTypeFilename` 是反方向，只覆盖前四种：`pos` 与 `lock` 没有对外的底层文件名，传进去会 `panic`，`fuse_test` 里专门有一条用例断言这个 panic 的文本。

### 三个虚拟文件

不是所有名字都对应磁盘文件，有三类内容是**读时生成**的：

- `.primary`（`PrimaryFilename`）：内容是当前主节点的 hostname 加一个换行，模式 `0444`，大小由 hostname 长度算出来。它**只在“已经连上主节点的副本”上存在**——`lookupPrimaryNode` 里 `store.PrimaryInfo()` 返回的 `info` 为 `nil` 就 `ENOENT`，而主节点自己的 `primaryInfo` 就是 `nil`。
- `.lag`（`LagFilename`）：内容是复制延迟的毫秒数，格式串 `%+010d\n`，常量 `lagSize = 11`。带符号位、前导补零的目的正是“值一直在变也不影响 `Attr` 报出来的 `size`”——否则 `stat` 报的长度会随延迟位数抖动。主节点上是 `+000000000`，还没完成初次复制的副本上是 `2147483647`（`math.MaxInt32`），其余情况是“现在减主节点时间戳”。**这里有一个源码里的小裂缝**：`%+010d` 对 `MaxInt32` 实际输出 12 个字节（`+` 加十位数字加换行），比 `lagSize` 多一个。它不影响当前实现，因为 `.lag` 是走 `HandleReadAller` 整块读的，不按 `Attr` 的 size 分片；但如果哪天有人按 size 做预分配，就会差一个字节。
- `<库名>-pos`：内容是 `TXID/PostApplyChecksum` 加换行，`PosFileSize = 34` 就是这么算出来的定长。

顺带一个容易看漏的点：`FileTypeFilename` 与 `-pos` 的关系是**单向**的——`ReadDirAll` 会给每个库无条件列一个 `-pos`，但 `-journal`/`-wal`/`-shm` 只有 `os.Stat` 得到才列。所以“目录里有没有这个文件”和“这个文件存不存在”在副本上可能不同步，客户端要靠 `Lookup` 才知道真相。

### 模式位：只有两项随主备变化

每个节点的 `Attr` 都自己填 `Mode`，而填法并不统一，这张表是理解“只读保护不靠权限”的关键：

| 节点 | primary 上的模式 | replica 上的模式 |
|---|---|---|
| `RootNode` | `ModeDir \| 0777` | `ModeDir \| 0555` |
| `DatabaseNode` | `0666` | `0444` |
| `JournalNode` | `0666` | `0666` |
| `WALNode` | `0666` | `0666` |
| `SHMNode` | `0666` | `0666` |
| `PosNode` | `0666` | `0666` |
| `LockNode` | `0444` | `0444` |
| `.primary` / `.lag` | `0444` | `0444` |

只有根目录与数据库文件两项随角色变。**如果只读真的靠模式位实现，WAL 和 SHM 在副本上必须也是 `0444`**——它们是 SQLite 写事务的第一落点。它们没有变，说明模式位只是“让 `ls -l` 与 POSIX 语义自洽”的展示层，真正的拒绝发生在回调里。

<figure class="wiki-viz" data-viz="litefs-mode-matrix" data-kind="matrix-grid" data-title="主备角色 × 文件类型的允许矩阵：哪一格读过 Writeable()，哪一格根本不检查"></figure>

## 怎么实现的

### 第一步：挂载点的建立顺序

`Mount(skipUnmount)` 的动作顺序不能换：先按 `skipUnmount` 决定要不要 `fuse.Unmount` 清掉上一次残留（进程被 `kill -9` 之后内核里会留着失效挂载），再 `os.MkdirAll(path, 0777)` 保证挂载点存在，然后拼三个挂载选项调 `fuse.Mount`，最后 `fs.New(conn, &config)` 起服务器并在 goroutine 里 `Serve`。

三个选项各有理由：

- `fuse.FSName("litefs")`：`mount` 输出与 `df` 里看到的名字，纯标识。
- `fuse.LockingPOSIX()`：**把 POSIX 锁交给文件系统自己处理，而不是让内核在本地了事**。LiteFS 的锁不是“两个 fd 抢一个字节”这么简单：它要把锁翻译成 `litefs.LockType` 再走 `DB.TryLocks`/`CanLock`，因为锁状态同时参与事务语义与复制判定，还必须在主备之间保持一致。锁留在内核里，这些判断就永远拿不到。`-lock` 文件上那个字节 72 的 HALT 锁更是完全自定义的语义，内核根本无从理解。
- `fuse.ExplicitInvalidateData()`：与每个 `Open` 里塞的 `fuse.OpenKeepCache` 配对——允许内核缓存数据页（这是性能的前提），同时声明“失效由我自己显式发起”。没有它，`InvalidateNodeData`/`InvalidateNodeDataRange` 就没有意义，而副本被后台事务改写之后内核会一直返回旧页。

`Mount` 里**没有**做的事同样值得注意：它不设 `Store.Invalidator`。那一步在 `cmd/litefs` 的 `initFileSystem` 里，紧跟 `Mount` 之后。把它放在调用方而不是 `Mount` 内部，是为了让测试可以先挂载再决定是否接失效回调（`file_system_test` 的 `newFileSystem` 就是挂载前先接上的）。

### 第二步：名字怎么变成一个节点

`RootNode.Lookup` 是唯一的入口，五步：

1. 先查 `nodes` 缓存，命中直接返回——这是每个 FUSE 调用都会走的快路径。
2. `name == PrimaryFilename` 走 `lookupPrimaryNode`，`name == LagFilename` 直接造 `LagNode`（无状态，不必查 `store`）。
3. 其余全部走 `lookupDBNode`：`ParseFilename` 拆出库名与类型，`store.DB(dbName)` 拿不到就 `ENOENT`。
4. 按类型造节点；`journal`/`wal`/`shm` 三种还要 `os.Stat` 底层文件，不存在就 `ENOENT`——**这是“副本上还没复制到 WAL 时看不到 `-wal`”的实现方式**。`database`/`pos`/`lock` 不检查，因为它们要么必然存在，要么是纯虚拟的。
5. 成功之后写进缓存表，失败不缓存（下次还会重试）。

`Create` 走的是另一条路：它不看 `Lookup`，直接按类型分派到 `createDatabase`/`createJournal`/`createWAL`/`createSHM`，成功后同样写缓存。注意 `Create` 里对未知类型（`-pos`、`-lock` 以及任何后缀不匹配的名字）统一返回 `ENOSYS`，而不是 `EACCES`——**这两个文件类型是不可创建的**，`ENOSYS` 是 FUSE 里表达“这个操作我根本不支持”的约定值。

### 第三步：读路径为什么一处检查都没有

六个句柄的 `Read` 全部是转发加一句 `io.EOF` 吞掉：

```go
n, err := h.node.db.ReadDatabaseAt(ctx, h.file, resp.Data[:req.Size], req.Offset, uint64(req.LockOwner))
if err == io.EOF {
    err = nil
}
resp.Data = resp.Data[:n]
```

`io.EOF` 必须吞掉，因为 FUSE 协议里“读到文件末尾”不是错误，而是“返回的字节数小于请求数”。把 `io.EOF` 原样返回会让内核把一次正常的短读当成 I/O 失败。

`ReadDatabaseAt`/`ReadWALAt`/`ReadSHMAt`/`ReadJournalAt` 四个方法体内**都没有 `Writeable()` 检查**，只有一次 `f.ReadAt` 加一行 `TraceLog`（`ReadDatabaseAt` 额外在页对齐时算一次页校验和，纯粹为了日志可读）。副本能读，主节点也能读，两边同一条路径。

### 第四步：写路径的四道闸门

写回调分成四条，闸门位置不一样，这是这一页最需要逐字核对的地方：

- **数据库页写**：`DatabaseHandle.Write` → `DB.WriteDatabaseAt`。第一行就是 `if !db.Writeable() { return ErrReadOnlyReplica }`，之后才校验 `len(data) != pageSize`、`offset % pageSize != 0`。返回值**没有再经 `ToError` 包装**，直接把 `litefs` 的原始 error 交出去。
- **WAL 写**：`WALHandle.Write` → `DB.WriteWALAt`，同样是 `Writeable()` 先判，但返回值**经 `ToError(err)`** 包装，`ErrReadOnlyReplica` 因此变成 `EACCES`。
- **回滚日志写**：`JournalHandle.Write` → `DB.WriteJournalAt`，`Writeable()` 先判，同样 `ToError` 包装。而**创建**日志文件的 `RootNode.Create` → `DB.CreateJournal` 也自带一次 `Writeable()` 检查，所以副本上第一笔回滚日志事务在“建日志”这一步就被拒了。
- **SHM 写**：`SHMHandle.Write` → `DB.WriteSHMAt`，**没有 `Writeable()` 检查**，只判 `db.updatingSHM`（为真时直接返回成功、不落盘，因为那是 SQLite 用 `mmap` 重新访问触发的写回，拦住它会破坏 SQLite 自己的状态机）。

于是“副本只读”在实现上是**五处分散的闸门**，而不是一个统一的开关：`WriteDatabaseAt`、`WriteWALAt`、`WriteJournalAt`、`CreateJournal`、`CommitJournal` 各判一次，另外 `Drop` 在提交 LTX 之前还有一次“掉权回滚”检查，`Import` 则直接用更严的 `IsPrimary()`。为什么故意不统一：SHM 是本地缓存，副本也必须能建、能写它才能读 WAL 模式下的库；数据库页与 WAL 才是事务数据，必须拦。**“四处”或“一处”的说法都是错的，正确做法是拿 `Writeable()` 这个符号在 `db.go` 里数一遍调用点。**

<figure class="wiki-viz" data-viz="litefs-fuse-write-exit" data-kind="flow-chart" data-title="一次写请求的两条出口：Writeable() 为真时落到真实文件，为假时经 ToError 变成 EACCES"></figure>

### 第五步：Writeable 到底判什么

`DB.Writeable()` 只有一行：

```go
func (db *DB) Writeable() bool {
    return db.HasRemoteHaltLock() || db.store.IsPrimary()
}
```

两个条件都不是“配置”，是**运行期状态**：

- `store.IsPrimary()` 的实现是 `s.lease != nil`，即“当前持有租约”。租约由 `Leaser` 维护，consul 模式下是一次会话抢占，static 模式下是一个写死的布尔量。所以“是不是主节点”这件事**每一笔写都会重新问一次**，而不是启动时定好一个标志位。
- `HasRemoteHaltLock()` 检查 `remoteHaltLock` 这个 `atomic.Value` 里有没有锁。副本执行写事务前要先向主节点申请 HALT 锁，拿到锁之后 `Writeable()` 才为真——**这是“副本也能写”的唯一合法通道**，具体流程在 HALT 那一页。

`Writeable()` 用的是 `||` 而不是 `&&`，顺序也有意义：先看本地锁（原子读，最快），再问 `store.IsPrimary()`（要拿 `Store` 的互斥锁）。热路径上省一次加锁。

### 第六步：ErrReadOnlyReplica 怎么变成 EACCES

`ToError` 只认两种错误：

```go
if os.IsNotExist(err) {
    return &Error{err: err, errno: fuse.ToErrno(syscall.ENOENT)}
} else if err == litefs.ErrReadOnlyReplica {
    return &Error{err: err, errno: fuse.ToErrno(syscall.EACCES)}
}
return err
```

`fuse.Error` 实现了一个 `Errno() fuse.Errno` 方法，bazil 在回包时就是靠这个接口取 errno 的。**没有实现这个接口的错误一律被兜底成 `EIO`**——这就解释了为什么 `DatabaseHandle.Write` 不包装是“能跑但语义更糊”：SQLite 拿到的是 `EIO`（磁盘 I/O error），而不是 `EACCES`（只读）。回滚日志模式下应用最终看到 `SQLITE_READONLY`，是因为事务的第一笔写是创建 journal，而那条路径包装了。

`fuse_test` 里 `TestToErrno` 三条子用例正好覆盖三种情况：`os.ErrNotExist` → `ENOENT`、`ErrReadOnlyReplica` → `EACCES`、其它错误原样返回（断言它不再是 `*fuse.Error`）。

### 第七步：目录列举与删除

`ReadDirAll` 的产出顺序是固定的：先 `.lag`，再 `.primary`（仅当 `PrimaryInfo` 非空），然后按库名排序遍历 `store.DBs()`。每个库展开时有个细节——`db.PageN() == 0` 的库被跳过，注释写的是“零长度数据库在 FUSE 层面视为已删除”。这条判断把 `Drop` 与“文件还在但内容空了”的中间态收敛掉了。

删除分两类。`fileType == FileTypeDatabase` 时先判 `IsPrimary()`，副本上直接 `ToError(ErrReadOnlyReplica)`，主节点才 `db.Drop(ctx)`；成功之后把 `-journal`/`-wal`/`-shm` 三个派生名字的 `NotifyDelete` **放进一个 goroutine**——源码注释解释了原因：同步调用会锁住整个系统（`NotifyDelete` 要等内核回包，而回包路径上可能又在等 `RootNode.mu`）。其余类型走 `db.RemoveJournal`/`RemoveWAL`/`RemoveSHM`，未知类型 `ENOSYS`。

### 第八步：句柄、锁与 HALT 文件

带底层文件的四个句柄（database/journal/wal/shm）在 `Open` 里做同一件事：`resp.Flags |= fuse.OpenKeepCache`，然后打开底层文件。三个虚拟节点（`PosNode`、`PrimaryNode`、`LagNode`）没有独立句柄：`PosNode.Open` 直接 `return n, nil`，另外两个连 `Open` 都不实现，bazil 在“节点没实现 `NodeOpener`”时会把节点本身当句柄用，再按 `HandleReadAller` 或 `HandleReader` 分派。**这就是虚拟文件不需要句柄字段的原因**——它们的状态全在 `litefs.DB` 或 `Store` 里，节点只是一个转发点。

`Release` 关文件，`Flush` 释放在该 owner 名下的锁。数据库与 SHM 两个句柄还实现了 `fs.HandlePOSIXLocker`，把 `Lock`/`Unlock`/`QueryLock` 翻译成 `litefs.LockType` 列表再交给 `DB.TryLocks`/`TryRLocks`/`CanLock`：拿不到就 `EAGAIN`，因为 SQLite 期待的是“稍后重试”而不是“永久失败”。

`-lock` 文件是这套设计里最特殊的一个。它不承载数据（`Read` 返回零字节、`Write` 返回 `EIO`），只承载一个字节的锁：`litefs.LockTypeHalt = 72`，也就是 ASCII 的 `H`。`lock_node.go` 的注释说明了为什么要独立一个文件——**SQLite 不用 OFD 锁，关闭任何一个句柄都会释放该进程在该文件上的全部锁**，如果把 HALT 锁挂在数据库文件上，SQLite 关一次句柄就会把远程锁误释放。`LockWait` 只接受 `LockTypeHalt` 这一个字节，`F_WRLCK` 时调 `AcquireRemoteHaltLock`，超时 `EAGAIN`、被取消 `EINTR`；`Unlock` 与 `Flush` 都会走 `unlockHalt`。

### 第九步：属性为什么不缓存

每个节点的 `Attr` 都写 `attr.Valid = 0`。这个字段的含义是“这份属性可以缓存多久”。bazil 的 `nodeAttr` 在调用你的 `Attr` 之前会先把它预设成 1 分钟（`attrValidTime`），所以节点里那句 `Valid = 0` 是一次**显式覆盖**，不是默认值：内核此后每次 `getattr`/`stat` 都要重新问文件系统。代价是每次 `stat` 多一次系统调用，换来的是**副本上的 `size` 永远是最新的**：后台事务每应用一个 LTX 就会改库文件大小，而 bazil 的文档写得很明确——**超出 `Attr` 报出的长度之外的读请求根本不会下发**（`OpenDirectIO` 模式除外）。对着一个陈旧的小 size，内核会把读截短，SQLite 拿到不足一页的数据，随后的解释就是错的。

`Attr` 里的 `Size` 也不是从缓存拿的：`DatabaseNode.Attr` 先 `os.Stat(n.db.DatabasePath())` 再回填，`ENOENT` 时返回 `syscall.ENOENT`。

### 第十步：Setattr 只认一个字段

四个可写节点都实现了 `Setattr`，而且都只处理 `req.Valid.Size()`：

- `DatabaseNode`：`db.TruncateDatabase(ctx, size)`。它要求 `size` 页对齐、且页数必须等于数据库头里写的页数，两者对不上就报错——**截断不能凭空改大小，只能确认头里已经声明的大小**。
- `WALNode`：`db.TruncateWAL`，只允许截到 0（源码里 `size != 0` 直接报错），因为 WAL 的重置语义就是清空。
- `SHMNode`：`db.TruncateSHM`，透传给底层 `Truncate`。
- `JournalNode`：只允许 `size == 0`，非零返回 `EINVAL`，然后走 `db.TruncateJournal`——而它内部其实是 `CommitJournal(ctx, JournalModeTruncate)`，**截断日志等于提交事务**。

最后这条是整个包最反直觉的一处：`ftruncate(journal, 0)` 在 SQLite 的语义里是“提交”，所以 `Setattr` 在这里不是改元数据，是驱动一次事务落地并生成 LTX。

### 第十一步：页缓存失效的闭环

`FileSystem` 实现了 `litefs.Invalidator` 六个方法，每个方法都做同一件事：按名字从 `RootNode` 拿到节点，调 `server.InvalidateNodeData` 或 `InvalidateNodeDataRange`，并且**只吞 `fuse.ErrNotCached`**——那个错误的意思是“内核里本来就没缓存，不用失效”，属于正常情况；其它错误往上抛。

触发点分散在 `DB` 与 `Store` 里：`setPos` 之后失效 `-pos`；回滚日志重放与 WAL checkpoint 写库页时按 `[offset, offset+len)` 失效一段；应用 snapshot 之后失效整个库；重建 SHM 之后失效 `-shm`；回滚之后失效 `-journal` 这个目录项；主节点时间戳变化之后失效 `.lag`。

**注意这里有一个极易读漏的分叉**：`writeDatabasePage` 的第四个参数 `invalidate`，SQLite 自己的页写传的是 `false`，而 checkpoint、回滚重放、LTX 应用这三条内部路径传的是 `true`。理由不是优化，是分工——SQLite 写的那一页，内核页缓存刚刚才由它自己写进去，内容本来就是新的，再发一次失效既多余又可能把正在进行的 mmap 读打断；而内部路径绕过了 FUSE 直达底层文件，内核完全不知道那一页变了，**必须显式失效**。所以“谁写的”决定“谁负责失效”，这句话比“写完就失效”准确得多。

这条闭环解释了 `ExplicitInvalidateData` 的必要性：**“允许缓存 + 显式失效”是一对**，只要有一半缺失，另一半就是错的。允许缓存但不失效 → 副本读到旧页；不允许缓存但发失效 → 每次 `InvalidateNodeData` 都返回 `ErrNotCached`，白白多一次往返。

### 第十二步：这个包只跑在 Linux 上

`cmd/litefs` 有两个同名的 `MountCommand` 实现，靠 build tag 分开：`mount_linux.go` 是全部真实逻辑，`mount_darwin.go` 里 `ParseFlags`、`Validate`、`Run` 三个方法都直接 `return fmt.Errorf("litefs-mount is not available on macOS")`。

这不是“还没适配”，而是设计选择：整层代码依赖 `syscall` 里的 `Statfs_t`、`Flock_t`、`ENOSYS`、`EACCES` 常量与 Linux 的 FUSE 行为，移到别的平台要么整层重写，要么引入一层抽象把所有常量搬一遍。**用“不支持”换掉“半支持”**，代价是开发机不能直接跑集成测试，需要容器里挂 `/dev/fuse` 并给 `SYS_ADMIN`（README 的 TCL 测试套件跑法就是这么写的）。

## 一次操作里数据怎么变

拿一次具体的 `INSERT` 走完，先看副本。集群里主节点是 `primary-1`，本机是副本，`/litefs` 已挂载，`app.db` 已经复制过来，`app.db-wal` 与 `app.db-shm` 都还不存在（副本刚完成一次快照复制，WAL 已被主节点 checkpoint 掉）。应用执行 `INSERT INTO t VALUES (1)`，日志模式是默认的 DELETE。

| 步 | 谁在动 | 动作 | 结果 |
|---|---|---|---|
| 0 | 起点 | 应用 `open("/litefs/app.db", O_RDWR)` | `Lookup` 命中缓存或新建 `DatabaseNode`，`Attr` 报 `0444` |
| 1 | SQLite | 读第 1 页拿页大小与页数 | `Read` → `ReadDatabaseAt`，读通（读不检查角色） |
| 2 | SQLite | 事务开始，`open("/litefs/app.db-journal", O_CREAT)` | `Create` → `createJournal` → `DB.CreateJournal` |
| 3 | `DB` | `Writeable()`：`HasRemoteHaltLock()` 假、`IsPrimary()` 假 | 返回 `ErrReadOnlyReplica` |
| 4 | FUSE | `createJournal` 用 `ToError(err)` 包装 | `*fuse.Error{errno: EACCES}` |
| 5 | 内核 | 把 `EACCES` 交回 `open(2)` | 系统调用失败 |
| 6 | SQLite | unix VFS 把 `EACCES` 归成 `SQLITE_READONLY` | 应用收到 `attempt to write a readonly database` |

六步里没有任何一个字节被写到磁盘上。注意第 1 步：读是通的，如果应用执行的是 `SELECT`，它会正常返回——**副本“看起来能用”正是因为它能读**，这也解释了为什么“服务起来了、只是写不了”是副本的典型症状。

再看主节点上同一条 `INSERT`：

| 步 | 谁在动 | 动作 | 结果 |
|---|---|---|---|
| 0 | 起点 | 主节点持有租约，`IsPrimary()` 为真 | `Writeable()` 为真 |
| 1 | `Create` | `createJournal` → `DB.CreateJournal` | 建出 `journal`，返回句柄 |
| 2 | SQLite | 把原页写进 journal 并 `fsync` | `WriteJournalAt` 透传，`SyncJournal` fsync |
| 3 | SQLite | 改数据库页并写回 | `WriteDatabaseAt`：页对齐 + 单页校验 → `writeDatabasePage`（`invalidate=false`，不在这里发失效） |
| 4 | SQLite | 提交：删除 journal | `RootNode.Remove` → `db.RemoveJournal` → `CommitJournal(JournalModeDelete)` |
| 5 | `DB` | 汇总脏页生成 LTX，推进 TXID | `setPos` → `InvalidatePos`，事件流广播新事务 |
| 6 | `Store` | `MarkDirty`，复制链路把 LTX 发给订阅者 | 副本侧开始应用 |

两边的差异只在第 3 步那一个布尔量。**同一份 `INSERT`、同一条 SQLite 代码路径、同一个 FUSE 回调，唯一的分叉是 `Writeable()`**。

### 为什么闸门必须在写回调里，不能在别处

三个位置看起来都比“写回调”更自然，但都不成立：

- **放在挂载选项里（`ro`）**：整个挂载点只读，SQLite 连打开库都会失败（`O_RDWR` 被拒），副本连读都做不到。而副本的主要工作恰恰是读。
- **放在模式位里（`0444`）**：模式位只在挂载带 `default_permissions` 时才有内核强制，而 `Mount` 没加这个选项；即使加了，`0444` 管的是“谁能打开”，管不了“打开之后能不能写”。SQLite 会一次性 `O_RDWR` 打开库并长期持有句柄，权限检查在 `open` 那一刻就过去了。
- **放在 `DB` 的更高层（比如 store 的复制入口）**：那时数据已经落在本地文件上，事务边界已经被破坏，回滚只能靠校验和事后发现。

只有在写回调里判，才能做到“读完全自由、写在第一跳被拒、错误码能被 SQLite 正确归类”。

### 为什么副本上的 WAL 与 SHM 不设只读

因为 SQLite 在 WAL 模式下**即使只读也会写 SHM**：它要把 WAL 索引（`wal-index` 头、帧索引、读标记）映射进 SHM 并更新读标记，否则连一致性读都做不了。如果 `-shm` 在副本上被拒写，副本打开一个 WAL 模式的库就会直接失败。

所以 SHM 的写被有意放行，真正保护数据的是 `WriteWALAt`：帧数据进不了 WAL，`wal-index` 里记什么都不会改变数据库内容。**“能被写”和“能生效”在这里被拆成两层**，这是这套设计里最容易被误读的一处，也是下一节第一条误解的来源。

## 关键取舍

### 取舍一：逐路径判角色，而不是整挂载点只读

代价是**同一个语义散在多处**（`WriteDatabaseAt`、`WriteWALAt`、`WriteJournalAt`、`CreateJournal`、`CommitJournal` 各一次，`RootNode.Remove` 与 `DB.Import` 又是另外两道），每加一条新的写路径就要记得再写一次判断。漏一处就是一个静默的洞：`WriteSHMAt` 就是有意漏的，`Store.CreateDB` 则连判断都没有——副本上能凭空建出一个主节点不存在的库。

换成整体只读挂载会怎样：语义只有一处，永远不会漏；但副本连 SHM 都建不了，WAL 模式直接不可用，而且读也会被 `O_RDWR` 挡在门外。**用“多处重复的判断”换掉“副本不可用”，这笔交易的前提是每一处都能被测试覆盖**——`TestFileSystem_ReadOnly` 就是这条前提的兑现方式。

### 取舍二：模式位只报不改

代价是 `ls -l` 会骗人：副本上 `0444` 的库文件照样能被 `dd` 打开，`0666` 的 WAL 照样写不进去。任何按 `ls -l` 推断行为的自动化脚本都会得出错误结论。

换成“模式位与真实权限严格一致”会怎样：副本上的 WAL/SHM 必须报 `0444`，但内核并不按它拦写（没开 `default_permissions`），于是模式位变成一句既不生效也不准确的谎言；开了 `default_permissions` 又会让 SHM 写被内核挡掉，副本反而不能用。**报一个“看起来对”的值、把真正的判定留在回调里**，是这套结构下唯一自洽的选择。

### 取舍三：节点缓存永不主动过期

代价是 `RootNode.nodes` 里的节点会一直指向创建时的那个 `*litefs.DB`。库被 drop 再重建之后，缓存里的旧节点指向作废的 `DB`，只能靠删除路径上的 `NotifyDelete` 加 `ForgetNodeByName` 兜住。

换成每次 `Lookup` 都新建节点会怎样：节点对象无状态，看起来也没问题；但 FUSE 的 `Forget` 语义是“这个 inode 不再被引用”，每次新建会让 `ForgetNode` 变成空操作，长期运行时节点表的增长速度取决于内核的缓存策略而不是应用的文件数，反而更难控。**用“删除时必须手动清缓存”换掉“缓存规模不可预测”**。

### 取舍四：属性不缓存，`Valid = 0`

代价是每次 `stat` 都多一次系统调用与一次底层 `os.Stat`，`ls -l` 一个几百个库的目录会明显变慢。

换成缓存一秒会怎样：副本上库文件的 `size` 在后台事务应用后最多陈旧一秒，一秒内的读会按旧长度解释数据——SQLite 的页大小与页数是从事务里读的，长度对不上就是 `SQLITE_CORRUPT`。**在“文件系统元数据”这一层，正确性没有折扣空间**，所以这个字段只能是 0。

## 边界与常见误解

**误解一：以为副本上的 `0444` 就是只读保护本身。** 实际拦截点是写回调里的 `DB.Writeable()`。反证很直接：`WALNode`、`SHMNode`、`JournalNode`、`PosNode` 的 `Attr` 在主备两侧都填 `0666`，一个字节都没变，而它们在副本上照样写不进去（WAL 与 journal）或照样能写（SHM）。**模式位在这套设计里是展示层**。

**误解二：以为副本上什么都不能写。** 逐格看真实代码：数据库页写被拦、WAL 写被拦、journal 创建/写/提交被拦、database 文件删除被拦；而 **SHM 写不拦**（`WriteSHMAt` 无检查）、**新建 database 不拦**（`Store.CreateDB` 无检查）、**新建 WAL/SHM 不拦**（`CreateWAL`/`CreateSHM` 无检查）、`TruncateDatabase`/`TruncateWAL`/`TruncateSHM` 也不拦。副本能建出一个空库，但写不进任何一页——这是“能建不能写”，不是“完全只读”。

**误解三：以为数据库写和 journal 写返回同一个 errno。** `JournalHandle.Write` 与 `WALHandle.Write` 都调了 `ToError`，`ErrReadOnlyReplica` 变 `EACCES`；而 `DatabaseHandle.Write` 直接把原始 error 交出去，bazil 兜底成 `EIO`。所以回滚日志模式下应用看到的是 `SQLITE_READONLY`（卡在创建 journal），而“更底层的那一步”其实是 `EIO`。做故障注入测试时如果只断言 errno，很容易把两条路径当成一条。

**误解四：以为 `.primary` 是常驻文件。** 它只在 `PrimaryInfo()` 返回非空的 `info` 时才 `Lookup` 得到，而主节点自己的 `primaryInfo` 就是 `nil`——**主节点上根本没有 `.primary`**。副本必须已经连上主节点才有。同理，`ReadDirAll` 也是按这个条件决定列不列它。

**误解五：以为 `-pos` 能写，因为它报 `0666`。** `PosNode` 只实现了 `fs.HandleReader`（`Read` 方法），没有任何 `Write`。`0666` 只是 `Attr` 填的数，句柄接口里根本没有写入口——FUSE 会直接回一个“不支持该操作”，不会走到任何权限判断。

**误解六：以为 `-journal` 打不开就是库坏了。** 两种失败要分开：底层文件不存在时 `Open` 返回 `ENOENT`（`os.IsNotExist` 分支），副本上试图创建时返回 `EACCES`。`errno` 不同，含义完全不同——前者是“这个事务还没开始”，后者是“你不该写”。

**误解七：以为 LiteFS 会把副本上的普通写转发给主节点。** 不会。转发要先显式拿 HALT 锁（走 `-lock` 文件的字节 72），拿到之后 `Writeable()` 才为真。没拿锁的普通写在 WAL 模式下就停在 `WriteWALAt` 的 `Writeable()` 上，跟日志模式下的行为一致。

**误解八：以为 `Debug` 日志里的 `r` / `p` 是启动时定的。** `debugFn` 每打一行都调一次 `store.IsPrimary()`，所以同一进程的日志会在主备切换前后从 `r` 变成 `p`——这恰好是观察租约切换最方便的现场。

**误解九：以为六种文件类型都能被创建。** `Create` 只分派 database/journal/wal/shm 四种，`-pos`、`-lock` 与任何未知后缀统一 `ENOSYS`。这两个类型是虚拟的，创建它们没有意义；返回 `ENOSYS` 而不是 `EINVAL`，是因为 FUSE 会把前者的“不支持”记住，后续同类请求不再下发。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `fuse/file_system.go` | `NewFileSystem` | 构造挂载点：填 `path`/`store`、属主、造根节点 |
| `fuse/file_system.go` | `Mount` | 清残留挂载、`MkdirAll`、三个挂载选项、goroutine 里 `Serve` |
| `fuse/file_system.go` | `InvalidateDB` | 整库失效内核页缓存，应用 snapshot 后调用 |
| `fuse/file_system.go` | `InvalidateDBRange` | 按 `[offset, size)` 失效，单页写回后调用 |
| `fuse/root_node.go` | `RootNode` | 持有 `nodes` 缓存表，`RootInode = 1` |
| `fuse/root_node.go` | `lookupDBNode` | `ParseFilename` 拆名 + `store.DB` 查库 + 按类型造节点 |
| `fuse/root_node.go` | `Create` | 四种可创建类型的分派，其余 `ENOSYS` |
| `fuse/root_node.go` | `Remove` | 删库要求 primary，派生文件异步 `NotifyDelete` |
| `fuse/root_node.go` | `ReadDirAll` | `.lag` / `.primary` / 每库四个名字，零页库被跳过 |
| `fuse/database_node.go` | `DatabaseNode` | 库文件的节点，`Attr` 报 `0444`/`0666` 随角色 |
| `fuse/database_node.go` | `DatabaseHandle` | 读写句柄，`Read` 吞 `io.EOF`，`Write` 直接回原始 error |
| `fuse/database_node.go` | `Setattr` | 只处理 size，转 `TruncateDatabase` |
| `fuse/fuse.go` | `ParseFilename` | 后缀 → `litefs.FileType`，兜底 database |
| `fuse/fuse.go` | `FileTypeFilename` | 反向映射，`pos`/`lock` 传入即 panic |
| `fuse/fuse.go` | `ToError` | `ErrReadOnlyReplica` → `EACCES`，`IsNotExist` → `ENOENT` |
| `db.go` | `Writeable` | 只读保护的唯一判据：远程 HALT 锁或本机租约 |
| `db.go` | `WriteDatabaseAt` | 页对齐与单页校验；写时 `invalidate=false`，缓存失效由内部路径负责 |
| `db.go` | `WriteWALAt` | WAL 头/帧头/帧数据三分支，先判 `Writeable` |
| `db.go` | `CreateJournal` | 副本上建日志文件即被拒，事务第一跳 |
| `db.go` | `HasRemoteHaltLock` | 读 `remoteHaltLock` 原子值，判断是否持有远程锁 |
| `litefs.go` | `ErrReadOnlyReplica` | 只读语义的唯一错误值，被 `ToError` 按值比较 |
| `litefs.go` | `LockTypeHalt` | 值 72（`H`），`-lock` 文件上唯一支持的字节 |
| `litefs.go` | `Invalidator` | 六个失效方法的接口，`FileSystem` 是唯一实现 |

## 参考

- [litefs 源码仓库](https://github.com/superfly/litefs)：本文所有符号的出处，`fuse/` 一整个目录覆盖这条挂载链。
- [litefs ARCHITECTURE.md](https://github.com/superfly/litefs/blob/main/docs/ARCHITECTURE.md)：上游对“FUSE 拦截写事务、副本加保护、`.primary` 提供主节点信息”的正式说明，与本文第二、三节逐条对得上。
- [bazil.org/fuse 文档](https://pkg.go.dev/bazil.org/fuse)：`fs.Node`/`fs.Handle` 各能力接口、`fuse.Error` 的 `Errno()` 约定、`OpenKeepCache` 与 `ExplicitInvalidateData` 的语义都在这里。
- [SQLite 文档：File Locking And Concurrency](https://www.sqlite.org/lockingv3.html)：说明 `PENDING`/`RESERVED`/`SHARED` 锁字节与 WAL 锁布局，解释了 `-lock` 文件为什么必须是独立文件。
- [LiteFS 官方文档](https://fly.io/docs/litefs/)：部署形态、`/litefs` 与 `/var/lib/litefs` 两个目录的分工，以及副本只读在运维层面的表现。

## 与主核 / AI 的关系

主核的文件访问目前是**直接路径 + 静态权限**，没有一层可拦截的虚拟文件系统。对照这一页，五条工程启示：

1. **拦截点选得越低，上层越不用改。** LiteFS 的“应用零改动”不是靠改 SQLite 或改驱动，而是把钩子放在 VFS 之下。给系统加能力时，先问“这件事能不能在调用方不知情的位置做掉”，能的话接口面会小一个数量级；不能，才去要求调用方配合。
2. **同一个语义散在多处时，必须有一张可核对的矩阵。** 只读保护落在四个写方法里，其中一处有意遗漏、两处没有错误包装——这些都是“设计意图与实现不完全一致”的地方。让 agent 生成这类代码，必须同时要求它产出那张“角色 × 路径 × 允许”的表，否则遗漏无法被发现。
3. **错误码是接口的一部分，不是实现细节。** `EACCES` 与 `EIO` 在上游被归类成完全不同的 SQLite 错误，直接影响应用要不要重试。生成代码时只写 `return err` 而不做映射，等于把一个可诊断的失败降级成一个不可诊断的失败。
4. **“不缓存”在元数据层通常是正确答案。** `Valid = 0` 与每次 `stat` 是拿性能换一致性，而这个交易在文件系统语义里几乎没有议价空间。反过来，内核对数据页的缓存是必须开且必须显式失效的——两者方向相反，混起来就会写出“缓存了却没人失效”的经典 bug。
5. **不支持比半支持便宜。** `mount_darwin.go` 三个方法全部返回错误，用一个明确的“不可用”换掉了跨平台抽象层。给 agent 划范围时，明确写清“这个能力在哪些平台不提供”比让它自动降级更可靠，因为降级路径几乎不会被测试覆盖。
