---
project: litefs
feature: topic02
title: 根节点虚拟文件路由
page_type: feature
schema_version: 2
refs:
  - path: fuse/root_node.go
    symbols: [RootNode, Lookup, lookupDBNode, Create, ReadDirAll, ForgetNode]
  - path: fuse/fuse.go
    symbols: [ParseFilename, FileTypeFilename]
  - path: fuse/pos_node.go
    symbols: [PosNode, PosFileSize]
  - path: fuse/lag_node.go
    symbols: [LagNode, LagFilename]
  - path: fuse/primary_node.go
    symbols: [PrimaryNode, PrimaryFilename]
  - path: store.go
    symbols: [DB, DBs, CreateDB, PrimaryInfo]
---

# 根节点虚拟文件路由

## 先讲个场景

你在运维一台 LiteFS 节点，习惯性地 `ls -l /litefs`，看到的不是“一堆数据库”，而是一排名字：`.lag`、`.primary`、`app.db`、`app.db-pos`、`app.db-wal`、`app.db-shm`。第二台机器上同样的命令，`.primary` 却消失了。再换一台刚上线、还没追平的副本，`.primary` 又回来了，而 `app.db-wal` 不见了。

同一时刻，应用侧的 SQLite 正按自己的命名规则拼路径：它要写 `app.db-journal` 就直接 `open("/litefs/app.db-journal", O_CREAT)`，要写 WAL 就自己拼 `app.db-wal`，它根本不知道 LiteFS 的存在，更不会先来问一句“这个后缀你们支持吗”。**这些名字一个都不是 LiteFS 主动创建的，全是被 SQLite 按硬编码规则拼出来、再由 LiteFS 在同一个目录里接住的**。

第一次读这段代码的人几乎都会踩三个坑。第一，以为每个库在挂载点下有自己的一层目录，于是去找 `/litefs/app.db/database`——不存在，挂载点是**平铺**的，真实的分层布局在数据目录里，应用看不见。第二，以为 `.primary` 是“当前主节点的标记文件”，应该有就一定有，于是写了个健康检查 `test -f /litefs/.primary`，结果在主节点上永远失败。第三，以为文件名只是名字，于是把库起名叫 `report-pos`，然后永远打不开，因为 `-pos` 是后缀，这个名字被路由成了一个位置文件。

真相是：**挂载点的整个命名空间只有一条规则，就是 `ParseFilename` 的五个后缀加一个兜底**，而 `.primary`、`.lag` 这两个点开头的名字在拆名**之前**就被单独拦掉了。`Lookup`、`Create`、`Remove`、`ReadDirAll` 四个入口全都复用这套规则，所以“目录里列出什么”和“这个名字能打开成什么”永远是同一条规则的两个投影——但两个投影之间有一个真实的时间差，这也是后面会摊开的坑之一。

## 一句话职责

`fuse.RootNode` 是挂载根目录的唯一入口：`Lookup` 先查 `nodes` 缓存表，再用点前缀把 `.primary` / `.lag` 两个保留名拦下，其余名字交给 `lookupDBNode` 用 `ParseFilename` 拆成「库名 + `litefs.FileType`」，由此造出数据库、回滚日志、WAL、SHM、位置、锁六类节点之一并写进缓存；`Create` 按同一套拆名结果分派到四条创建分支，`Remove` 分派到四条删除分支，`ReadDirAll` 则用 `os.Stat` 逐个确认派生文件是否真的在磁盘上。**名字是唯一的路由输入，节点本身不持有任何状态**——真正的文件描述符在句柄里，真正的事务状态在 `litefs.DB` 里。

## 机制是什么

### 它解决什么

三个问题，每一个都由“上层不许改”这条硬约束逼出来：

1. **派生文件名由 SQLite 单方面决定，LiteFS 只能事后反推**。SQLite 的 unix VFS 在需要回滚日志时拼 `<db>-journal`，在 WAL 模式拼 `<db>-wal` 与 `<db>-shm`，这些后缀写在 SQLite 源码里，不受任何配置影响。LiteFS 无法要求 SQLite“先注册一个句柄”，它只能在目录层把 `app.db-wal` 这个名字重新解释成“`app.db` 这个库的 WAL 文件”。**路由不是设计出来的抽象，是被 SQLite 的命名规则反向约束出来的**。
2. **一个库在磁盘上是目录，在挂载点上是平铺**。真实布局是 `<data>/dbs/app.db/{database,journal,wal,shm,ltx/...}`，每个库一个目录、每类文件一个固定名字（`db.DatabasePath()`、`db.JournalPath()`、`db.WALPath()`、`db.SHMPath()` 分别返回 `database`/`journal`/`wal`/`shm`）。但对应用必须呈现成“一个平铺目录里的普通文件”，否则 SQLite 会以为自己在操作目录，而它的 VFS 里根本没有“目录里的目录”这套语义。**挂载点这一层把目录结构压平，代价是类型信息必须塞回文件名里**——也就是后缀。
3. **有些信息根本没有磁盘位置，必须凭空造一个文件**。副本需要知道自己连的是谁（`.primary`）、落后主节点多少毫秒（`.lag`）、当前事务位置到哪了（`<库名>-pos`）。这三样都不是磁盘上的文件，磁盘上存的是 `primaryInfo` 结构体、`primaryTimestamp` 原子量、`db.pos` 原子量。造虚拟文件是让这些信息**用 POSIX 接口就能读**的最小代价方案：`cat` 能看、脚本能读、不用为它单开一个 HTTP 端点。

### 它不解决什么

四条边界，四条都是读代码时最容易越界的地方：

- **不做库名校验与转义**。`ParseFilename` 只是 `strings.TrimSuffix`，库名原样交给 `store.DB(dbName)` 查表。名字里带什么字符、是否指向别处，这一层不管。
- **不提供子目录**。`RootNode` 没有实现 `fs.NodeMkdirer`，挂载点下 `mkdir` 直接不被支持。所有库都必须挤在根层，`:memory:` 之外没有“分库分表目录”这种形态。
- **不保证 `ReadDirAll` 与 `Lookup` 说同一句话**。列目录靠 `os.Stat` 判派生文件在不在，`Lookup` 靠 `store.DB` 加缓存表判，两条路径的输入不同（前者看磁盘，后者看内存 + 磁盘）。副本上“列出来了但打不开”和“没列出来但打得开”都可能发生。
- **不管 SQLite 的那些冷门临时文件**。`ParseFilename` 的兜底分支把任何不带这五个后缀的名字当数据库名，于是 `app.db-mj 12345678`（多库事务的 master journal）会被解释成“一个叫 `app.db-mj 12345678` 的新库”，`Lookup` 只会回 `ENOENT`。**兜底成 database 是有意的，但它也意味着“不认识的名字”永远不会得到 `ENOSYS`**，排查时看到 `ENOENT` 不代表文件真的没被创建过。

### 上下游是谁

- **上游**是 bazil 的 `fs.Serve`：它把内核发来的 `LOOKUP`、`CREATE`、`UNLINK`、`READDIR` 翻译成 `fs.NodeStringLookuper`、`fs.NodeCreater`、`fs.NodeRemover`、`fs.HandleReadDirAller` 的调用。`RootNode` 的接口断言列表就是它的能力清单：`Node`、`NodeStringLookuper`、`NodeOpener`、`NodeCreater`、`NodeRemover`、`NodeFsyncer`、四个 xattr、`NodePoller`。
- **下游**是 `litefs.Store` 与 `litefs.DB`：`store.DB(name)` / `store.DBs()` / `store.CreateDB(name)` / `store.PrimaryInfo()` 提供全部“这个库在不在、有哪些库、谁是主节点”，`db.*Path()` / `db.PageN()` / `db.Pos()` / `db.Timestamp()` 提供磁盘位置与状态。
- **邻居**是 `FileSystem` 的六个失效方法：`InvalidateDB`、`InvalidateDBRange`、`InvalidateSHM`、`InvalidatePos`、`InvalidateEntry`、`InvalidateLag`。它们全都靠 `RootNode.Node(name)` 按名字反查缓存节点——**路由表在这里第二次被用到，这次是从名字找节点去失效内核页缓存**。`ForgetNode` / `ForgetNodeByName` 是这张表的唯一出口，由各节点的 `Forget()` 回调驱动。

<figure class="wiki-viz" data-viz="litefs-root-lookup-graph" data-kind="graph-relate" data-title="RootNode.Lookup 的名字分流：两个保留名先拦，其余交给 ParseFilename 拆成六类节点"></figure>

## 数据结构长什么样

### RootNode 与它的缓存表

`RootNode` 只有三个字段，但每一个都承担一件事：

| 字段 | 类型 | 作用 |
|---|---|---|
| `mu` | `sync.Mutex` | 保护 `nodes`，且**在整个解析期间持有**，不只是读写表时 |
| `fsys` | `*FileSystem` | 拿 `store`、`Uid`/`Gid`、`server`（失效与通知都从这里出） |
| `nodes` | `map[string]fs.Node` | 缓存表，键是**挂载点上的完整文件名**（含后缀） |

外加一个包级常量 `RootInode = 1`。这张表有四个必须记住的性质：

1. **键是原始名字，不是拆过的**。`app.db-wal` 整个字符串是键，所以 `app.db`、`app.db-wal`、`app.db-pos` 在表里是三个互不相干的条目，各自指向自己的节点对象。
2. **没有 TTL，没有容量上限**。条目只在 `ForgetNode` / `ForgetNodeByName` 里被删除，而这两个函数只可能被节点的 `Forget()` 调用——也就是只可能被内核的 `FORGET` 驱动。
3. **写入口有两个，语义不同**：`Lookup` 只在**成功**时写（失败不缓存，下次还会重试）；`Create` 是**无条件覆盖**（`n.nodes[req.Name] = node`，不管原来有没有）。这不是笔误——创建成功必然意味着“这个名字现在指向一个新对象”，旧条目本来就该被顶掉。
4. **读入口有两个**：`Lookup` 自己查表，`Node(name)` 供失效路径反查。`Node` 返回 `nil` 表示“内核里大概没缓存过这个名字”，六个 `Invalidate*` 方法全都把 `nil` 当正常情况直接返回。

### 六类节点与两个保留名

一览表，这是整页的骨架：

| 挂载点上的名字 | `ParseFilename` 结果 | 节点类型 | 底层磁盘文件 | 句柄 |
|---|---|---|---|---|
| `app.db` | `(app.db, FileTypeDatabase)` | `DatabaseNode` | `dbs/app.db/database` | `DatabaseHandle` |
| `app.db-journal` | `(app.db, FileTypeJournal)` | `JournalNode` | `dbs/app.db/journal` | `JournalHandle` |
| `app.db-wal` | `(app.db, FileTypeWAL)` | `WALNode` | `dbs/app.db/wal` | `WALHandle` |
| `app.db-shm` | `(app.db, FileTypeSHM)` | `SHMNode` | `dbs/app.db/shm` | `SHMHandle` |
| `app.db-pos` | `(app.db, FileTypePos)` | `PosNode` | 无（读时现算） | 节点自己 |
| `app.db-lock` | `(app.db, FileTypeLock)` | `LockNode` | 无（只承载锁字节） | `LockHandle` |
| `.primary` | 不经过 `ParseFilename` | `PrimaryNode` | 无（读 `primaryInfo`） | 节点自己（`ReadAll`） |
| `.lag` | 不经过 `ParseFilename` | `LagNode` | 无（读 `primaryTimestamp`） | 节点自己（`ReadAll`） |

注意 `.primary` 与 `.lag` 那一行的“不经过 `ParseFilename`”：名字里没有那五个后缀，若真的走拆名，它们会各自变成一个**叫 `.primary` / `.lag` 的数据库**。源码在 `Lookup` 里用 `switch name` 把这两个名字提前摘出来，正是为了避免这件事。

### 节点里存什么，句柄里存什么

六类节点里，`DatabaseNode`、`JournalNode`、`WALNode`、`SHMNode`、`LockNode`、`PosNode` 的字段全是 `fsys *FileSystem` + `db *litefs.DB` 这两个指针（`PosNode` 的声明顺序是 `fsys` 在前、`db` 在后，与另外五个一样，只是构造时写的字面量顺序不同）。**节点里没有一个字节的事务状态**：库的页数、位置、校验和都在 `litefs.DB` 里，文件的读写位置和描述符在句柄里。

句柄分三种形态，这是“虚拟文件”和“真实文件”的分界线：

- **带 `*os.File` 的四个**：`DatabaseHandle`、`JournalHandle`、`WALHandle`、`SHMHandle`。它们的 `Open` 都会先 `resp.Flags |= fuse.OpenKeepCache`，再调 `db.OpenDatabase` / `OpenJournal` / `OpenWAL` / `OpenSHM` 拿一个真实的文件描述符。`Release` 时关掉。
- **节点自己当句柄的两个**：`PrimaryNode` 与 `LagNode` 连 `fs.NodeOpener` 都没实现，bazil 在“节点不支持 Open”时会退化成把节点本身当句柄，再按 `fs.HandleReadAller` 分派到 `ReadAll`。它们的“读”是一次性返回整个内容，没有偏移量概念。
- **`PosNode` 是第三种**：它实现了 `Open`，但 `return n, nil`——返回自己，同时自己实现 `fs.HandleReader` 的 `Read`。所以它支持按偏移读，却不需要任何句柄状态，每次 `Read` 都现场 `db.Pos()` 再格式化。
- **`LockHandle` 是唯一带自己状态的句柄**：`haltLockID`（构造时 `rand.Int63()` 生成的一次性 ID）、`haltLock`、`haltLockMu`、`haltLockCancel` 四个字段全在句柄上。这是唯一必须放在句柄而不是 `DB` 上的状态，因为一个进程可以同时持有多个 `-lock` 句柄，每个句柄各自等一把远程 HALT 锁。

### Inode、时间戳与 Valid：谁填、谁不填

这一节的三个字段，读代码时最容易“想当然”，实际三处都不统一：

- **`Inode` 只有根节点填**。`RootNode.Attr` 写 `attr.Inode = RootInode`，其余七个节点一个都不填，留给 bazil 分配。所以 `RootInode = 1` 不是“根 inode 的约定值”这么简单，它是**全文件系统里唯一被显式写死的 inode**。
- **`Mtime` 只有两个节点填**：`PosNode` 用 `db.Timestamp()`（最近一次应用 LTX 的时间），`LagNode` 按三态填（主节点用 `time.Now()`、未完成初次复制用 `time.UnixMilli(0)`、其余用主节点时间戳）。`DatabaseNode`、`JournalNode`、`WALNode`、`SHMNode`、`LockNode`、`PrimaryNode` **都不填**——它们明明 `os.Stat` 到了真实文件，却只取 `fi.Size()` 就丢掉其余字段。所以这些文件在 `ls -l` 上的时间**不是底层文件的 `mtime`**，判断“这个库最近被写过没有”要看 `-pos` 的第一段 TXID，不能看时间列。
- **`Valid = 0` 除根节点外每个节点都写**。`RootNode.Attr` 不写这个字段，于是它保留 bazil 的预设值（一分钟），也就是说**目录项属性被内核缓存，文件属性不缓存**。这个差别是有道理的：目录内容会随库的增删变化，但变化频率远低于文件大小；而文件大小必须每次重取，否则副本上的读会被陈旧长度截断。

<figure class="wiki-viz" data-viz="litefs-node-cache-layout" data-kind="struct-layout" data-title="RootNode 的字段与 nodes 缓存表：键是完整文件名，值是无状态节点，句柄另存"></figure>

## 怎么实现的

### 第一步：Lookup 的三段结构

`Lookup` 从头到尾只做三件事，顺序不能换：

```go
n.mu.Lock()
defer n.mu.Unlock()

if node = n.nodes[name]; node != nil {
    return node, nil
}

switch name {
case PrimaryFilename:
    node, err = n.lookupPrimaryNode(ctx)
case LagFilename:
    node = newLagNode(n.fsys)
default:
    node, err = n.lookupDBNode(ctx, name)
}

n.nodes[name] = node
return node, nil
```

**第一段是缓存命中**，它必须在最前面，因为这是每个 `stat`、每次 `open` 都要过的热路径。**第二段是保留名**，`switch` 只认两个常量：`PrimaryFilename` 是 `".primary"`，`LagFilename` 是 `".lag"`，精确相等匹配，不做前缀也不做后缀。**第三段才是数据库路由**，也就是绝大多数名字走的路。

这里有一个很容易读漏的细节：`switch` 的 `default` 分支没有对 `err` 做任何判断就继续往下走，而往下紧接着就是 `n.nodes[name] = node`。**失败路径靠的是提前 `return nil, err`**（`lookupPrimaryNode` 里 `return nil, syscall.ENOENT`，`lookupDBNode` 里各分支同理），所以走到赋值那一行时 `node` 一定非空。如果哪天有人往 `switch` 里加了个“设置 err 但不 return”的分支，这张表就会存进一个 `nil` 值，`Lookup` 之后每次命中都会返回 `nil, nil`——bazil 会把它当成“文件存在但没有节点”。这是这段代码最脆弱的一处写法。

`n.mu` 的持有范围也值得单说：整个解析期间都持着，包括 `store.DB()`（它自己要拿 `Store.mu`）和 `os.Stat` 的系统调用。也就是说**同一个挂载点上的目录解析是完全串行的**，两个不同的库名也不能并行 `Lookup`。锁序是 `RootNode.mu → Store.mu`，没有反向路径，所以不会死锁；但代价是目录操作成了单点。这也解释了另一处设计：`RootNode.Remove` 里对派生文件的 `NotifyDelete` 必须放进 goroutine，源码注释写的是“否则它会锁住整个系统”——`NotifyDelete` 要等内核回包，而回包路径上可能正在等 `RootNode.mu`。

### 第二步：ParseFilename 的五个后缀与一个兜底

拆名函数一共六行判断，全部是 `strings.HasSuffix` + `strings.TrimSuffix`，判断顺序是 journal、wal、shm、pos、lock：

```go
if strings.HasSuffix(name, "-journal") {
    return strings.TrimSuffix(name, "-journal"), litefs.FileTypeJournal
} else if strings.HasSuffix(name, "-wal") {
    ...
}
return name, litefs.FileTypeDatabase
```

顺序在这里**不产生歧义**，因为五个后缀互不为后缀（`-journal` 不以 `-wal` 结尾，反之亦然）。真正的语义在兜底那一行：**任何不带这五个后缀的名字都是一个数据库**。这条兜底是整个命名空间的地基，它带来三个直接后果：

- `Lookup("app.db")` 打不开时得到的是 `ENOENT`（查库失败），不是“未知类型”。
- `Lookup("app.db-mj 12345678")` 会先被当成库名 `app.db-mj 12345678` 去查表，查不到就 `ENOENT`。SQLite 的多库事务临时文件因此在 LiteFS 上不可用，而报错形态是“文件不存在”，非常容易被误读成“创建失败了”。
- 库名里如果**本来就含**这五个后缀之一，它会被截掉。一个叫 `report-wal` 的库，`Lookup("report-wal")` 拆出来是 `("report", FileTypeWAL)`——查的是 `report` 这个库的 WAL 文件。所以库名叫什么，取决于它**结尾**是什么，跟开头无关。

反过来，`FileTypeFilename` 是这条映射的逆函数，但它**只覆盖前四种**（`database`/`journal`/`wal`/`shm`），传 `FileTypePos` 或 `FileTypeLock` 进去会 `panic`。这两个类型没有“底层文件基名”，因为它们在磁盘上根本不存在对应文件。全仓搜一遍会发现 `FileTypeFilename` 在生产代码里**一次都没被调用**，只有测试在用——它是给“以后可能要按类型拼磁盘路径”留的位置，当前所有路径都由 `db.*Path()` 直接给出。

### 第三步：查库，以及 ENOENT 的两个来源

`lookupDBNode` 的第二件事是 `store.DB(dbName)`。这个调用拿的是 `Store.mu`，在 `s.dbs` 这张 `map[string]*DB` 里查。**查不到就是 `fuse.ToErrno(syscall.ENOENT)`**，一个带 errno 的 FUSE 错误。

注意这里和后面几处用的**不是同一个 errno 载体**：这一处是 `fuse.ToErrno(...)` 的返回值（bazil 的 `fuse.Errno`），而 `.primary` 缺失、journal/wal/shm 文件缺失那几处直接 `return syscall.ENOENT`。两种都能被 bazil 翻成同一个错误码，但它们是不同的类型，写测试时 `errors.Is(err, syscall.ENOENT)` 的行为不完全一样。**这是同一个语义在源码里有三种写法的一处实例**，不影响运行，影响的是断言。

`Store.DB` 有一个容易被忽略的性质：它返回的是**指向 `Store.dbs` 里那个对象的指针**，不是副本。所以节点里的 `db` 字段是长期有效的引用——但也有一个前提：这个 `*DB` 不会被换掉。库被 `Drop` 再 `Create` 时，`Store.CreateDB` 里有一句 `if db = s.dbs[name]; db != nil { if db.PageN() > 0 { return ErrDatabaseExists } }`，也就是说零页（已删）的旧 `*DB` **会被复用**，而不是新建一个。这恰好让缓存里的旧节点继续指向正确的对象。

### 第四步：派生文件的存在性双检

六类节点里，`journal`、`wal`、`shm` 三类的造节点之前多一步 `os.Stat`：

```go
case litefs.FileTypeJournal:
    if _, err := os.Stat(db.JournalPath()); os.IsNotExist(err) {
        return nil, syscall.ENOENT
    } else if err != nil {
        return nil, err
    }
    return newJournalNode(n.fsys, db), nil
```

三段式顺序不能换：先判 `os.IsNotExist` 给 `ENOENT`，再判“其它错误”原样返回，最后才造节点。**这一步是副本上“看不到 `-wal`”的实现方式**：副本刚完成一次快照复制、主节点已经把 WAL checkpoint 掉了，此时 `db` 在内存里有、`wal` 文件在磁盘上没有，`Lookup` 就必须回 `ENOENT`，否则 SQLite 会打开一个空 WAL 然后自己算错帧数。

`database`、`pos`、`lock` 三类**不检查**，理由各不相同：

- `database` 不检查是因为它可以不存在——`DatabaseNode.Attr` 里才 `os.Stat(n.db.DatabasePath())`，不存在时返回 `ENOENT`。多一层检查只是把同一个判断挪个地方，还会让“库已注册但文件被外部删掉”这个中间态在 `Lookup` 阶段就被拒绝，而 `Store.CreateDB` 恰恰会先建文件再注册。
- `pos` 与 `lock` 没有磁盘文件可查。`pos` 的内容来自 `db.Pos()`，`lock` 连数据都没有（`Read` 返回零字节，`Write` 返回 `EIO`）。

这也解释了 `ReadDirAll` 为什么必须自己再 `os.Stat` 一遍：它要在**列表**里如实反映这三类派生文件的存在与否，而这个信息只有磁盘知道。

### 第五步：`.primary` 查状态，`.lag` 不查

两个保留名的处理方式完全不同，这个不对称是理解它们的钥匙：

```go
func (n *RootNode) lookupPrimaryNode(ctx context.Context) (fs.Node, error) {
    _, info := n.fsys.store.PrimaryInfo()
    if info == nil {
        return nil, syscall.ENOENT
    }
    return newPrimaryNode(n.fsys), nil
}
```

`.primary` **必须先确认 `PrimaryInfo()` 返回的 `info` 非空**才造节点。`PrimaryInfo()` 在 `Store.mu` 下返回 `s.primaryInfo.Clone()`，而 `Clone()` 对 `nil` 接收者返回 `nil`。于是语义变成：**只有“已经连上主节点的副本”才有 `.primary`**。主节点自己的 `primaryInfo` 是什么？`setPrimaryInfo` 的两处调用点分别在 `monitorLeaseAsReplica` 里 `s.setPrimaryInfo(&info)`（连上主节点）和退出时 `s.setPrimaryInfo(nil)`；主节点路径走的是 `setLease`，从不写 `primaryInfo`。所以主节点上 `primaryInfo` 恒为 `nil`，`.primary` 恒不存在——**这不是 bug，是“主节点不需要问自己是谁”**。

`.lag` 相反，`node = newLagNode(n.fsys)` 一行搞定，**不查任何 store 状态**。原因是它的三种取值全都由 `PrimaryTimestamp()` 一个原子量决定，而这个原子量永远有值（初始 `-1`，成为主节点时置 `0`，收到主节点时间戳时置那个值）。所以 `.lag` 在**任何角色、任何时刻**都存在，永远能 `Lookup` 到。

一处必须点明的后果：`.primary` 的节点一旦被缓存，**角色变化不会把它从表里摘掉**。副本升主之后，`n.nodes[".primary"]` 里那个 `PrimaryNode` 还在，后续 `Lookup` 直接命中缓存返回它，但它的 `Attr` 与 `ReadAll` 会重新问一次 `PrimaryInfo()` 并返回 `ENOENT`。也就是说“文件消失了”是靠**节点每次访问自查状态**实现的，而不是靠缓存失效。`Store.notifyPrimaryChange` 也没有调用任何 `Invalidate*` 方法——`.primary` 是全仓唯一一个**没有失效回调的虚拟文件**。

### 第六步：缓存写入的两个时机

`Lookup` 写缓存只有一处，在 `switch` 之后、`return` 之前，成功才写。`Create` 写缓存也只有一处，但语义不同：

```go
// Cache node on creation.
n.nodes[req.Name] = node
```

它用 `req.Name`（原始请求名）做键，和 `Lookup` 用 `name` 是同一个字符串空间，所以**创建之后紧接着的 `Lookup` 一定命中缓存**，不会再去 `store.DB` 查一遍。这解释了为什么 `Create` 之后再 `stat` 同一个名字能立刻看到正确的大小：节点已经在了，`Attr` 直接问 `db`。

覆盖语义有一个真实后果：如果这个名字之前 `Lookup` 过（缓存里已有旧节点），`Create` 会把旧节点**顶掉**，但**不会通知内核旧节点已失效**。正常情况下不会有这种事——SQLite 只在文件不存在时 `O_CREAT`，而文件不存在说明之前 `Lookup` 拿的是 `ENOENT`（没缓存）。但“库被删了但缓存还在”这个中间态是存在的：`Remove` 不直接清表，它靠 `NotifyDelete` 让内核回 `Forget` 间接清。如果在这个窗口里重新 `Create` 同一个名字，就会顶掉旧节点，而旧节点的 `Forget()` 之后还会再跑一次 `ForgetNode`——`ForgetNode` 是按**值**遍历表找相等节点删除的，此时表里已经是新节点，旧节点的 `Forget` 什么也删不掉，新节点安全。**这个巧合是安全的，但它依赖 `ForgetNode` 的实现细节，不是靠设计保证的**。

### 第七步：Create 的五条分支

`Create` 一进来就 `n.mu.Lock()`，然后 `resp.Flags |= fuse.OpenKeepCache`（注意这句在 `switch` **之前**，所以连最终返回 `ENOSYS` 的失败路径也带着这个 flag，只是没有句柄返回，flag 不会起作用），再按 `fileType` 分派：

| `fileType` | 分支 | 关键动作 | 失败映射 |
|---|---|---|---|
| `Database` | `createDatabase` | `store.CreateDB(dbName)` 建目录 + 建空 `database` 文件 | 重名 → `EEXIST`；其它 → `ToError(err)` |
| `Journal` | `createJournal` | 先 `store.DB(dbName)` 取库，再 `db.CreateJournal()` | 无库 → `ENOENT`；写不进去 → `ToError(ErrReadOnlyReplica)` |
| `WAL` | `createWAL` | 同上报取库，再 `db.CreateWAL()` | 无库 → `ENOENT`；其它 → `ToError(err)` |
| `SHM` | `createSHM` | 同上报取库，再 `db.CreateSHM()` | 无库 → `ENOENT`；其它 → `ToError(err)` |
| `Pos` / `Lock` / 未知 | 无分支，走 `default` | 直接 `return nil, nil, fuse.ToErrno(syscall.ENOSYS)` | `ENOSYS` |

三条容易被忽略的细节：

1. **只有 `Database` 分支会 `store.CreateDB`，其余三个分支必须库已存在**。副本上想凭空建一个 `foo-wal` 是建不出来的——`store.DB("foo")` 返回 `nil`，直接 `ENOENT`。这与“副本能建库”（`CreateDB` 里没有任何角色检查）形成对比：**建库可以，建派生文件必须先有库**。
2. **重名给的是 `EEXIST`，而且没走 `ToError`**。`createDatabase` 里 `err == litefs.ErrDatabaseExists` 时直接 `fuse.Errno(syscall.EEXIST)`；这条路径不是“文件已存在”那么简单——`store.CreateDB` 里对已存在且 `PageN() > 0` 的库返回 `ErrDatabaseExists`，对零页的旧库则复用对象继续（见第三步）。
3. **`default` 分支用 `ENOSYS`，而不是 `EINVAL` 或 `EACCES`**。`ENOSYS` 在 FUSE 里是“这个操作我根本不支持”的约定值，与“操作支持但你没权限”是两件事。**但要注意别过度解读它**：源码里引用 libfuse 注释的那句“会被记住、后续同类请求不再下发”，上下文是 **xattr 请求**，`lock_node.go` 与 `root_node.go` 的 xattr 方法都用它；`Create` 的 `default` 只是沿用同一个 errno 约定，源码没有为 create 承诺“问一次就不再问”。排查时应当把它读成“这一类名字不支持创建”，而不是“内核不会再试了”。

`Create` 成功之后**不检查 `req.Flags`**——不管应用传的是 `O_RDONLY` 还是 `O_RDWR`，创建出来的句柄都是可读写的。这在 FUSE 语义下是合理的（`CREATE` 本身就意味着写），但它意味着“创建时声明的打开模式”在这一层被丢掉了。

### 第八步：Remove 的四种分派与不清的缓存

`Remove` 先 `ParseFilename(req.Name)`，然后分两条大路：

**第一条是删库**，要求 `store.IsPrimary()`：

```go
if fileType == litefs.FileTypeDatabase {
    if !n.fsys.store.IsPrimary() {
        return ToError(litefs.ErrReadOnlyReplica)
    }
    db := n.fsys.store.DB(dbName)
    if db == nil {
        return syscall.ENOENT
    }
    if err := db.Drop(ctx); err != nil {
        return err
    }
    go func() {
        _ = n.fsys.server.NotifyDelete(n, nil, dbName+"-journal")
        _ = n.fsys.server.NotifyDelete(n, nil, dbName+"-wal")
        _ = n.fsys.server.NotifyDelete(n, nil, dbName+"-shm")
    }()
    return nil
}
```

判的是 `IsPrimary()` 而不是 `db.Writeable()`——**比写路径更严**，持有远程 HALT 锁的副本可以写事务，但不能删库。`db.Drop` 不是删文件，它写一条 `Commit = 0` 的 LTX，让“删除”成为一次可复制的事务；真正的 `database` 文件要等这条 LTX 被应用时才被 `os.Remove` 掉。

三个派生文件的 `NotifyDelete` 放进 goroutine，而且**没有 `-pos`**。后者是有意的：`-pos` 是虚拟文件，没有磁盘实体，库都没了内核自然不会再来问；而 `-journal`/`-wal`/`-shm` 可能已经被内核缓存过目录项，必须显式通知。

**第二条路是删派生文件**：先 `store.DB(dbName)`，`nil` 就 `fuse.ToErrno(syscall.ENOENT)`，然后 `journal` → `db.RemoveJournal`（内部是 `CommitJournal(JournalModeDelete)`，**删日志等于提交事务**）、`wal` → `db.RemoveWAL`、`shm` → `db.RemoveSHM`，其余（`pos`/`lock`/未知）→ `fuse.ToErrno(syscall.ENOSYS)`。

**两条路都不动 `n.nodes` 表**。缓存条目靠 `NotifyDelete` 让内核发 `FORGET`、再由节点的 `Forget()` 调 `ForgetNode` 清。所以删库之后**立刻**再 `Lookup` 同一个名字，可能拿到旧节点（内核还没回 `FORGET`），而旧节点的 `Attr` 会 `os.Stat` 失败返回 `ENOENT`——看上去“文件删了但 `open` 报 ENOENT 之后又报 EEXIST”，是这条异步链路的正常表现。

### 第九步：ReadDirAll 的顺序与零页跳过

`ReadDirAll` 的产出顺序是**写死的三段**：

1. 先 `ent = {Name: LagFilename, Type: fuse.DT_File}`，无条件。
2. 再看 `PrimaryInfo()` 的 `info` 是否非空，非空才追加 `.primary`。
3. 最后 `store.DBs()` 拿全部库，**按 `db.Name()` 字典序排序**（`sort.Slice`），逐个展开。

每个库展开时先查一句 `if db.PageN() == 0 { continue }`，注释写的是“零长度数据库在 FUSE 层面视为已删除”。这条判断把 `Drop` 与“文件还在但内容空了”的中间态收敛掉了——`Drop` 之后库对象还在 `Store.dbs` 里（位置和页数都归零），如果不跳过，`ls` 会列出一个已经删掉的库。

通过零页判断之后，每个库按固定顺序追加五个候选名字：先 `db.Name()`，再 `db.Name() + "-pos"`（无条件），然后 `-journal`、`-shm`、`-wal` 各判一次 `os.Stat`（注意源码里的书写顺序是 journal、shm、wal，不是 wal、shm）。测试里期望的 `ls` 输出是 `db0 db0-pos db0-shm db0-wal`，那是 `ls` 自己排序的结果，不是 `ReadDirAll` 的返回顺序。

### 第十步：失效回调怎么按名字找节点

六个 `Invalidate*` 方法做的是同一件事的六种键拼法：`InvalidateDB` 用 `db.Name()`，`InvalidateDBRange` 用 `db.Name()` 加范围，`InvalidateSHM` 用 `db.Name() + "-shm"`，`InvalidatePos` 用 `db.Name() + "-pos"`，`InvalidateLag` 用常量 `LagFilename`，`InvalidateEntry` 则接受任意名字直接交给 `server.InvalidateEntry`。它们全都先 `root.Node(name)`，返回 `nil` 就直接 `return nil`——**“内核里没缓存过这个名字”是正常情况**，不是错误。

这条链路把“路由表”的用途扩展了一倍：`Lookup` 用它从名字找节点，失效用它从名字找节点。两边共用同一个键空间，所以**任何节点只要没经过 `Lookup`（或 `Create`）进表，就永远收不到失效通知**。`.primary` 正好是这个情况（它没有失效调用点），`.lag` 则被 `setPrimaryTimestamp` 显式失效。

### 第十一步：Create 与 Lookup 的规则复用与差异

两个入口都调 `ParseFilename`，但用法并不对称：

| 维度 | `Lookup` | `Create` |
|---|---|---|
| 保留名 | `.primary` / `.lag` 走专用分支 | 不拦；两个名字都不带后缀，于是回落成 `database` 走 `createDatabase` |
| 库不存在 | `ENOENT` | `Database` 分支会建；其余分支 `ENOENT` |
| 派生文件不存在 | `journal`/`wal`/`shm` 给 `ENOENT` | `journal`/`wal`/`shm` 会被创建 |
| `pos` / `lock` | 造节点（不检查磁盘） | `ENOSYS` |
| 缓存 | 成功才写 | 无条件覆盖 |

最后一列的差异是必须记住的：**“能 `Lookup` 到的”不等于“能 `Create` 出来的”，反过来也不成立**。`-pos` 与 `-lock` 在 `Lookup` 里是一等公民，在 `Create` 里是 `ENOSYS`；而 `.lag` 与 `.primary` 在 `Lookup` 里被特殊对待，在 `Create` 里却**因为不带后缀而回落成普通数据库**——`store.CreateDB(".lag")` 会真的建出一个叫 `.lag` 的库。任何“先 `touch` 一下再读”的脚本在前两类名字上会拿到 `ENOSYS`，在后两类名字上会拿到一个永远打不开的库。

### 第十二步：保留名与后缀的冲突面

把规则摊开之后，冲突面就清楚了。三处必须知道：

- **`-pos` / `-lock` 是保留后缀**。库名叫 `report-pos`，则 `report-pos` 这个文件永远被解释成 `report` 库的位置文件；如果 `report` 库不存在，得到 `ENOENT`；存在的话，你 `cat report-pos` 读到的是 `TXID/PostApplyChecksum`，而不是那个库。**这个库里存不进任何数据，因为这个库根本打不开**。
- **`.primary` / `.lag` 是保留全名**。库名恰好叫 `.lag` 时，`Lookup(".lag")` 命中的是保留名的 `switch` 分支，永远拿不到那个库；但 `store.CreateDB(".lag")` 是能成功的，于是磁盘上真有一个叫 `.lag` 的库，索引里也有，就是打不开。**这是一个只在“库名等于保留名”时才出现的悬挂状态，源码里没有任何防护**。
- **后缀截断是单向的**。`app.db-journal-wal` 拆成 `("app.db-journal", WAL)`——先匹配 `-wal`，剩下的 `app.db-journal` 原样当库名。所以“名字里有后缀”不可怕，“名字以保留后缀**结尾**”才可怕。

### 第十三步：一个源码里的接口断言痕迹

`lag_node.go` 的接口断言块里，五行都写成了 `(*PosNode)(nil)`：

```go
var _ fs.Node = (*LagNode)(nil)
var _ fs.HandleReadAller = (*LagNode)(nil)
var _ fs.NodeListxattrer = (*PosNode)(nil)
```

这是从 `pos_node.go` 复制过去的痕迹。**它不影响行为**——`LagNode` 自己确实定义了 `Listxattr`、`Getxattr`、`Setxattr`、`Removexattr`、`Poll` 五个方法，bazil 只看方法集不看断言。但它让这五行断言失去了作用：如果哪天有人误删了 `LagNode.Listxattr`，断言不会报错，只会在运行期退化到“不支持该 xattr”。**接口断言的唯一价值就是编译期报错，写错接收者等于把保险拆了**。读代码时看到某个节点的断言行写的是另一个类型名，要顺手确认一下方法到底在谁身上。

## 一次操作里数据怎么变

拿一次具体的 `stat("/litefs/app.db-wal")` 走完（假设主节点上 `app.db` 存在、WAL 模式刚写过一帧）。全程只有 `RootNode.mu` 与 `Store.mu` 两把锁，没有任何字节被写：

| 步 | 谁在动 | 动作 | 结果 |
|---|---|---|---|
| 0 | 内核 | `LOOKUP` 下发到挂载点 | bazil 调 `RootNode.Lookup(ctx, "app.db-wal")` |
| 1 | `RootNode` | `n.mu.Lock()` + 查 `nodes["app.db-wal"]` | 首次访问，未命中 |
| 2 | `RootNode` | `switch name` 对比 `".primary"` / `".lag"` | 都不等，走 `default` |
| 3 | `ParseFilename` | 匹配 `-wal` 后缀 | `("app.db", FileTypeWAL)` |
| 4 | `Store` | `DB("app.db")` 拿 `Store.mu` 查 `s.dbs` | 命中，拿到 `*DB` |
| 5 | `RootNode` | `os.Stat(db.WALPath())` | 文件在，`err == nil` |
| 6 | `RootNode` | `newWALNode(fsys, db)` 造节点 | 只有两个指针，无状态 |
| 7 | `RootNode` | `nodes["app.db-wal"] = node` | 缓存写入，解锁返回 |
| 8 | 内核 | 收到节点，发 `GETATTR` | `WALNode.Attr` 再 `os.Stat` 取 `Size`，填 `0666`、`Uid`/`Gid`、`Valid = 0`，**不填 `Inode`/`Mtime`** |

第 5 步和第 8 步是**两次不同的 `os.Stat`**：一次用来判断“这个派生文件现在能不能存在”，一次用来回答“它多大”。两者之间文件可能被改，所以看到的大小与刚才判断时的不一定一致——这个不一致是允许的，因为下一次 `stat` 会再问一次（`Valid = 0`）。

再看一次 `create("/litefs/app.db")`（库里什么都没有，应用第一次打开）：

| 步 | 谁在动 | 动作 | 结果 |
|---|---|---|---|
| 0 | 内核 | `CREATE` 下发 | bazil 调 `RootNode.Create` |
| 1 | `RootNode` | `n.mu.Lock()`，`resp.Flags |= OpenKeepCache` | 允许内核缓存数据页 |
| 2 | `ParseFilename` | 无后缀 | `("app.db", FileTypeDatabase)` |
| 3 | `Store` | `CreateDB("app.db")` | `MkdirAll(dbs/app.db)` + 建空 `database` 文件 + `NewDB` + 注册进 `s.dbs` |
| 4 | `RootNode` | `newDatabaseNode` + `newDatabaseHandle(node, file)` | 句柄持有刚才建的文件描述符 |
| 5 | `RootNode` | `nodes["app.db"] = node`，返回 node + handle | 缓存写入 |
| 6 | 内核 | 拿到句柄，后续 `WRITE` 直接进 `WriteDatabaseAt` | 不再经过 `RootNode` |

第 3 步里 `Store.CreateDB` 会 `markDirty(name)`，这是复制链路的起点。整个创建过程**没有一次 `Writeable()` 检查**——`CreateDB` 里确实没有。也就是说这一步在副本上也会成功，这与 `createJournal` 分支形成对照（后者在 `db.CreateJournal` 第一行就判 `Writeable`）。**同一个 `Create` 回调，五条分支里只有一条会碰角色判定**。

<figure class="wiki-viz" data-viz="litefs-create-trace" data-kind="trace-path" data-title="一次 create 到节点缓存的轨迹：ParseFilename 分派、四条创建分支、无条件覆盖缓存表"></figure>

### 为什么路由必须在根节点做，不能下推到各个库

三个位置看起来都比“根节点”更自然，但都不成立：

- **让每个库自己是一个目录**：应用看到的是 `/litefs/app.db/database` 这种路径，而 SQLite 只会拼 `/litefs/app.db`。文件名由应用给出，路径层级由 SQLite 硬编码，中间没有地方能插入一层。
- **在 `Store` 里做路由**：`Store` 是核心包，它不知道 FUSE 的存在（`litefs.Invalidator` 接口就是为了不让核心包依赖 FUSE 而存在的）。把 `".primary"` 这种挂载点专用的名字放进 `Store`，等于把 FUSE 的命名约定泄漏进核心包。
- **每个库注册一个 FUSE 子挂载**：一个库一次 `mount`，内核的挂载数量、`/etc/fstab` 形态、进程启动顺序全都要改，而且 SQLite 的派生文件仍然要在同一个目录里，子挂载解决不了“一个目录六个名字”的问题。

只有在根节点用一张表把名字映射到节点，才能做到“平铺可见、分层存储、派生文件自动接住”。

## 关键取舍

### 取舍一：名字即类型，不维护 sidecar 清单

`ParseFilename` 是纯字符串函数，六行判断，零状态。代价是**类型信息完全由用户可控的名字决定**，于是保留后缀变成不可用库名（`report-pos` 打不开），保留全名变成悬挂库（`.lag` 建得出、打不开），而源码里没有任何校验或转义。

换成“维护一张名字 → 类型的 sidecar 表”会怎样：库名可以随便起，冲突由表解决；但 SQLite 的派生文件名是**它在需要时才拼出来的**，LiteFS 在 `open` 到达之前根本不知道会有 `app.db-wal` 这个东西，所以这张表只能靠“第一次见到就登记”，而第一次见到的信息就只有名字本身。**用“名字里塞类型”换掉“不可能实现的预先登记”**，代价是保留名这条硬边界。

### 取舍二：缓存永不主动过期

`nodes` 表没有 TTL、没有容量上限，条目只由 `Forget` 驱动删除。代价是**删库之后表里会短暂留着旧节点**，而“文件已删除”这个事实要靠节点每次访问时自查（`Attr` 里 `os.Stat` 失败返回 `ENOENT`）。

换成“`Remove` 里同步 `ForgetNodeByName`”会怎样：表立刻干净，但内核那边还缓存着 inode 与页数据，它之后仍可能用旧节点发请求；节点对象无状态所以不会错，但“表里有”和“内核有”会变成两个不同步的事实。**用“延迟清理 + 每次自查”换掉“两张表各说各话”**，代价是要接受删库后的短暂窗口。

### 取舍三：`ReadDirAll` 用 `os.Stat` 而不是查内存状态

列目录时对 `journal`/`shm`/`wal` 各做一次 `os.Stat`。代价是**列一个几百库的目录要几百次系统调用**，而且与 `Lookup` 的判据（`store.DB` + 缓存）不完全一致。

换成“只列内存里知道的”会怎样：`DB` 结构里有 `mode`（rollback / wal），理论上能推断出“WAL 模式应该有 `-wal`”，但那只是“应该有”，不是“现在有”——WAL 文件在 checkpoint 之后会被删，而库仍然处于 WAL 模式。列一个不存在的文件比多一次 `stat` 更糟：应用会去 `open` 它然后失败。**用“每次列目录都问磁盘”换掉“列出一堆幽灵文件”**。

### 取舍四：`Create` 无条件覆盖缓存

`n.nodes[req.Name] = node` 不判重。代价是理论上存在“顶掉旧节点、旧节点的 `Forget` 之后删不掉任何东西”的窗口（见第六步），当前之所以安全，是因为 `ForgetNode` 按值遍历。

换成“先判重、已存在就复用”会怎样：`Create` 的语义是“建一个新的”，复用旧节点意味着返回一个指向旧 `*DB` 的节点，而 `store.CreateDB` 可能刚刚把库对象换掉了（零页复用那条路径）。**用“可能顶掉旧条目”换掉“返回一个指向旧对象的节点”**，前者最多多一次 `Forget`，后者会让 `Attr` 报错大小。

## 边界与常见误解

**误解一：以为 `-pos` 和 `-lock` 也能被创建。** `Create` 的 `switch` 只分了 `Database`/`Journal`/`WAL`/`SHM` 四支，`-pos`、`-lock` 与任何未知后缀全落进 `default`，返回 `fuse.ToErrno(syscall.ENOSYS)`。`Lookup` 却对这两类名字造得出节点——所以“能打开但不能创建”，`touch app.db-pos` 永远失败。

**误解二：以为 `.primary` 是常驻文件，主节点上也该有。** 它只在 `PrimaryInfo()` 返回非空 `info` 时存在，而主节点的 `primaryInfo` 恒为 `nil`（只有 `monitorLeaseAsReplica` 会写它），所以主节点上 `.primary` 恒为 `ENOENT`。用 `test -f /litefs/.primary` 当健康检查，会在主节点上永远失败。

**误解三：以为角色变化会把 `.primary` 节点从缓存里摘掉。** 不会。副本升主之后，`nodes[".primary"]` 里的 `PrimaryNode` 还在，后续 `Lookup` 直接命中它，但它的 `Attr` 与 `ReadAll` 会重新问 `PrimaryInfo()` 并返回 `ENOENT`。**文件“消失”是靠节点自查状态，不是靠缓存失效**；`Store.notifyPrimaryChange` 也没有调用任何 `Invalidate*`。

**误解四：以为 `ls` 列出来的就一定能打开。** `ReadDirAll` 对派生文件的判据是 `os.Stat`，`Lookup` 的判据是 `store.DB` 加缓存表，两者输入不同。副本上“列出来了但 `open` 报 `ENOENT`”（列目录之后文件被 checkpoint 删掉）与“没列出来但打得开”（缓存里已有节点，`ReadDirAll` 时文件恰好不在）都可能发生。

**误解五：以为库名可以随便起。** 以 `-pos`、`-lock`、`-journal`、`-wal`、`-shm` 结尾的名字会被截成“库名 + 派生类型”，那个库永远打不开；叫 `.primary` 或 `.lag` 的库能被 `CreateDB` 建成、进得了 `Store.dbs`，但 `Lookup` 永远走保留名分支，也是打不开。**保留名没有任何防护**。

**误解六：以为文件时间戳来自底层文件。** `DatabaseNode`、`JournalNode`、`WALNode`、`SHMNode`、`LockNode`、`PrimaryNode` 的 `Attr` 里都没有 `Mtime`，虽然它们大多 `os.Stat` 过真实文件，却只取 `fi.Size()`。所以这些文件的时间不是底层 `mtime`；只有 `-pos`（`db.Timestamp()`）与 `.lag`（三态）有真实时间。判断“这个库最近被写过没有”要读 `-pos` 的第一段 TXID，不要看 `ls -l` 的时间列。

**误解七：以为 `lookupDBNode` 的 `default` 分支会被走到。** `ParseFilename` 只会返回 `Database`/`Journal`/`WAL`/`SHM`/`Pos`/`Lock` 六个值，而 `switch` 为这六个各写了一支，`default` 的 `ENOSYS` 因此不可达。它是防御性代码，不是真实分支——**别在排查 `ENOSYS` 时把它当线索**，真实的 `ENOSYS` 来自 `Create` 与 `Remove` 的 `default`。

**误解八：以为 `FileTypeFilename` 被用来拼磁盘路径。** 生产代码里一次都没调用它，只有测试在用；`DatabasePath`/`JournalPath`/`WALPath`/`SHMPath` 全是 `filepath.Join(db.path, "...")` 直接写死基名。`FileTypeFilename` 传 `FileTypePos` 或 `FileTypeLock` 进去会 `panic`，正是因为它从来没被真正用于“把类型映射成文件名”。

**误解九：以为接口断言块能把所有错误都挡在编译期。** `lag_node.go` 里五行 xattr 与 `Poll` 的断言写的是 `(*PosNode)(nil)`，而 `LagNode` 自己确实实现了这些方法，所以能编译、能运行。但这五行断言等于失效：删掉 `LagNode.Listxattr` 不会编译报错，只会在运行期退化成“不支持该 xattr”。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `fuse/root_node.go` | `RootNode` | 三个字段：`mu`、`fsys`、`nodes` 缓存表 |
| `fuse/root_node.go` | `Lookup` | 缓存 → 保留名 `switch` → `lookupDBNode`，成功才写缓存 |
| `fuse/root_node.go` | `lookupDBNode` | `ParseFilename` 拆名 + `store.DB` 查库 + 六类型分流 |
| `fuse/root_node.go` | `Create` | 四条创建分支，`pos`/`lock`/未知 → `ENOSYS`，成功后覆盖缓存 |
| `fuse/root_node.go` | `ReadDirAll` | `.lag` → `.primary` → 按名排序的库，零页跳过，派生文件看 `os.Stat` |
| `fuse/root_node.go` | `ForgetNode` | 按值遍历 `nodes` 删条目，缓存表的唯一出口 |
| `fuse/fuse.go` | `ParseFilename` | 五个后缀 + 兜底成 database，路由的唯一实现 |
| `fuse/fuse.go` | `FileTypeFilename` | 反向映射只覆盖四类，`pos`/`lock` 传入即 panic |
| `fuse/pos_node.go` | `PosNode` | `Open` 返回自己，`Read` 现算 `TXID/PostApplyChecksum` |
| `fuse/pos_node.go` | `PosFileSize` | 常量 34，定长保证 `stat` 的 size 不抖动 |
| `fuse/lag_node.go` | `LagNode` | 三态 `ReadAll`，`Attr` 的 `Mtime` 也按三态填 |
| `fuse/lag_node.go` | `LagFilename` | 常量 `.lag`，在 `Lookup` 里被提前拦下 |
| `fuse/primary_node.go` | `PrimaryNode` | `ReadAll` 返回 hostname 加换行，`Attr` 先查 `PrimaryInfo` |
| `fuse/primary_node.go` | `PrimaryFilename` | 常量 `.primary`，主节点上恒 `ENOENT` |
| `store.go` | `DB` | 按库名查 `s.dbs`，返回 `*DB` 而非副本 |
| `store.go` | `DBs` | 返回全部库，`ReadDirAll` 自行按名排序 |
| `store.go` | `CreateDB` | 建目录 + 空 `database` 文件 + 注册；零页旧库复用对象 |
| `store.go` | `PrimaryInfo` | 返回 `primaryInfo.Clone()`，`nil` 决定 `.primary` 是否存在 |

## 参考

- [litefs 源码仓库](https://github.com/superfly/litefs)：本文所有符号的出处，`fuse/` 目录下的 `root_node.go`、`fuse.go` 与四个虚拟文件节点覆盖整条路由链。
- [litefs ARCHITECTURE.md](https://github.com/superfly/litefs/blob/main/docs/ARCHITECTURE.md)：上游对“挂载点呈现平铺目录、`.primary` 提供主节点信息、`-pos` 提供事务位置”的正式说明。
- [bazil.org/fuse 文档](https://pkg.go.dev/bazil.org/fuse)：`fs.NodeStringLookuper`、`fs.NodeCreater`、`fs.HandleReadAller` 三类能力接口的约定，以及“节点不实现 `NodeOpener` 时把节点当句柄”的退化规则。
- [SQLite 文档：Temporary Files Used By SQLite](https://www.sqlite.org/tempfiles.html)：`-journal`、`-wal`、`-shm` 与 master journal 的命名规则，解释了 `ParseFilename` 为什么必须认这五个后缀、以及多库事务临时文件为什么在 LiteFS 上不可用。
- [LiteFS 官方文档](https://fly.io/docs/litefs/)：`/litefs` 挂载点与 `/var/lib/litefs` 数据目录的分工，以及 `.primary`、`.lag` 在运维脚本里的用法。

## 与主核 / AI 的关系

主核的文件访问是**直接路径 + 静态命名**：给定一个表名就拼一个路径，没有任何“从名字反推类型”的中间层。对照这一页，五条工程启示：

1. **把类型编码进名字，等于把命名空间的一部分永久抵押出去。** 五个后缀与两个保留名是不可用库名的边界，而源码里没有任何校验——这个洞是靠“没人这么起名”来堵的。给 agent 设计接口时，凡是“用名字承载语义”的方案，都必须同时产出那张保留名清单，否则冲突会以“某个名字莫名打不开”的形式出现。
2. **缓存表的写入语义要区分“成功才写”与“无条件覆盖”。** `Lookup` 与 `Create` 都写同一张表，语义却相反。这是对的，但两种语义必须写在同一处注释里，否则下一个改代码的人会给 `Create` 加上“已存在则跳过”，然后返回一个指向旧对象的节点。
3. **虚拟文件的价值在于“用系统调用就能读”。** 三个虚拟文件（`.primary`、`.lag`、`-pos`）没有磁盘实体，却让 `cat`、`test -f`、脚本轮询全都能用。给内部状态开一个只读文件视图，比要求调用方接一个专用 API 便宜得多——代价是它必须自己负责“状态变了内容跟着变”，而 `.primary` 恰好缺了失效钩子。
4. **同一个语义有多种 errno 载体时，测试会先坏掉。** 同样是“不存在”，源码里出现了 `fuse.ToErrno(syscall.ENOENT)` 与 `syscall.ENOENT` 两种写法，运行期等价、断言时不等价。让 agent 生成这类分支时，必须要求它统一错误构造方式，否则第一版测试就会在 `errors.Is` 上翻车。
5. **列目录的判据与打开的判据可以不同，但必须知道差在哪。** `ReadDirAll` 问磁盘、`Lookup` 问内存加磁盘，这个不对称在副本上是可观测的。把“两个视图可能不同步”写进文档，比试图用一把锁把它们绑成一致更实际——后者会把列目录变成一次全局停顿。
