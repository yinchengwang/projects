---
project: boltdb
feature: topic01
title: 四页初始化与文件布局
page_type: feature
schema_version: 2
refs:
  - path: db.go
    symbols: [Open, init, mmapSize, meta, write, sum64]
  - path: page.go
    symbols: [page, pageHeaderSize, metaPageFlag, freelistPageFlag, leafPageFlag, branchPageFlag]
  - path: freelist.go
    symbols: [newFreelist, read, size]
  - path: bolt_unix.go
    symbols: [mmap]
  - path: tx.go
    symbols: [init, writeMeta]
---

# 四页初始化与文件布局

## 先讲个场景

你在写一个单机服务，决定用一个嵌入式库把状态落到磁盘。第一次跑，代码是这样的：

```go
db, err := bolt.Open("data.db", 0600, nil)
if err != nil { return err }
defer db.Close()

err = db.Update(func(tx *bolt.Tx) error {
    b, err := tx.CreateBucketIfNotExists([]byte("cfg"))
    if err != nil { return err }
    return b.Put([]byte("mode"), []byte("fast"))
})
```

分两次 `ls -l` 更有意思。`Open` 返回之后就停在这里、连 `Update` 都还没跑，文件已经是 **16384 字节**了；跑完第一次 `Update`，它跳到 **32768**，此后再怎么增删记录都停在这个值上，直到映射窗口用满才再跳一次。你可能会问几个很自然的问题：一个「空的」数据库为什么不是 0 字节？16384 这个数是怎么算出来的，为什么不是 4096 或者 8192？为什么第二次跳要跳到 32768，而不是刚好够用的 28672？`data.db` 的偏移 0 到 7 全是零（页头里 `id` 的 8 个字节），偏移 8 才出现第一个非零值 `04`（`flags` 的低字节），再往后挪到偏移 16 才看见魔数 `ed da 0c ed`——为什么页头在最前、`id` 全是零、魔数又藏在页头后面？还有最容易让人卡住的那个：`Open` 明明什么都没写，它凭什么能在返回之前就确定「这个文件的页大小是多少」——页大小是读文件的前提，而读文件又需要先知道页大小，这是一个鸡生蛋。

答案全在 `DB.init` 这四十来行里。它做的事非常朴素：**在一个全零的缓冲里摆好四个页，然后一次 `writeAt` 全部写出去，再 `fdatasync`**。但摆的位置是被后面所有代码依赖的死约定：

- 页 0 和页 1 是 **meta**，两份互为备份，靠 `txid` 的奇偶决定下一次写哪一份；
- 页 2 是 **freelist**，此刻是空的（`count = 0`），但它的页号被写进了 meta；
- 页 3 是**根 bucket 的根叶页**，同样 `count = 0`；
- `meta.pgid = 4`，这是**高水位**——不是"已用页数"，而是"下一个从没被用过的页号"。

于是"空数据库"有了一个精确定义：**一个长度恰好是四页、两个 meta 都通过校验、freelist 表里一条记录都没有、根叶页上一个元素都没有的文件**。这个定义不是靠约定俗成维持的，是被 `meta.validate` 和 `freelist.read` 这两个函数硬编码出来的。

这一页要讲的就是这四页的来历和布局：为什么偏偏是四页而不是三页或五页，为什么四个页要写在同一个缓冲里一次落盘，`mmap` 为什么要求至少两页却映射 32KB，以及那个最反直觉的细节——**页面内容的绝大部分是零**，所以"初始化只写了一半就崩"和"初始化完整写完"在数据上几乎是同一个状态。看懂之后你会明白两件事：为什么 boltdb 没有预写日志也能扛住提交途中的崩溃，以及为什么删掉 `data.db` 之后 `Open` 是"创建"而不是"报错"。

## 一句话职责

`DB.init` 在文件长度为 0 时被 `Open` 调用：它按 `os.Getpagesize()` 定下页大小，在一个 `pageSize * 4` 的全零缓冲里摆出两个 meta 页（页 0、页 1，`txid` 分别 0 与 1，`freelist = 2`、`root.root = 3`、`pgid = 4`）、一个空 freelist 页（页 2，`flags = 0x10`、`count = 0`）和一个空叶页（页 3，`flags = 0x02`、`count = 0`），**一次 `writeAt(buf, 0)` 加一次 `fdatasync`** 把 4 页写成文件，此后 `Open` 才有可能 `mmap` 并把 freelist 读进内存。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应 `Open` 里的一段代码：

1. **让"页大小"这件事有唯一权威**。`mmap` 之后所有页访问都是 `db.page(id)`，而它是 `&db.data[id * pageSize]`——先用页大小算地址，才能读到页内容。可是页大小本身存在 meta 页里，meta 页又要靠页大小定位。这个循环只能靠一个外部权威打破：**建库时由操作系统定，建库之后由 meta 里记下的值定**。`init` 写的正是这个值（`m.pageSize = uint32(db.pageSize)`），从此它跟着文件走，换机器、换操作系统都不再变。
2. **给"空"一个可校验的形态**。如果空库就是 0 字节文件，那么 `Open` 之后每条读路径都要处理"可能什么都没有"的分支，`mmap` 也无从下手（它连一页都映射不出来）。摆好四个页之后，"空"变成了一个正常数据库的特例：freelist 是空表、根叶页是空页，所有读代码走的是同一条路径，只是恰好读到零条记录。
3. **把页号语义钉死在常量上，而不是靠扫描发现**。"哪个页是 freelist"这个问题如果每次打开都要扫一遍文件才答得出来，那么每次 `Open` 的代价就与库大小成正比。boltdb 的选择是：把这三个坐标（`freelist`、`root.root`、`pgid`）写进 meta，读一个库只需要读页 0 和页 1 这 128 字节，剩下全是 O(1) 的地址计算。

### 它不解决什么

四条边界，都是读代码时最容易高估它的地方：

- **不提供"四页原子落盘"的保证**。一次 `writeAt` 写 16384 字节，中途断电完全可能只落了前两页。`init` 对此没有任何补救措施——它只是把缓冲交给内核，再 `fdatasync` 一次。真正兜底的是**双 meta 的 `validate` 回退**：如果页 1 没写全，它的 `magic` 对不上，`db.meta()` 会退回页 0。这也意味着 `init` 的安全性依赖"两个 meta 的 txid 不同"这个设计，而不是依赖写入的原子性。
- **不保证初始化之后的文件长度就等于映射长度**。`init` 写完是 `pageSize * 4`（常见页大小下 16384 字节），`mmap` 却按 32KB 起步映射。这中间 16KB 的差值在文件上并不存在，要等第一次提交时 `grow` 去 `Truncate` 补上。`init` 不管这件事。
- **不建任何 bucket 结构**。页 3 是一个 `count = 0` 的叶页，它就是根 bucket 的根节点。根 bucket 没有名字、没有 key，"它是什么"这件事只记录在 `meta.root` 那 16 个字节里（`bucket{root: 3, sequence: 0}`）。用户在 `Update` 里 `CreateBucket` 出来的东西，全部挂在这个匿名根下面。
- **不处理"非空但不是 boltdb"的文件**。`init` 只在 `Size() == 0` 时被调用。一个 1 字节的文件、一个被别的程序写过的文件，都不进 `init`，它们走的是 `else` 分支：读首块、`validate`、失败就按操作系统页大小猜，然后在 `mmap` 里两个 meta 都校验失败时才返回 `ErrInvalid`。

### 上下游是谁

- **上游**：`Open` 先 `os.OpenFile` 拿到句柄，再 `flock` 拿独占锁（读模式拿共享锁），然后 `db.ops.writeAt = db.file.WriteAt` 装好写入口，才 `Stat` 判断长度。**顺序不能换**：`init` 必须在锁之后，否则两个进程会同时往同一个空文件里写两份不同的页 0。
- **下游**：`mmap` 依赖"文件至少两页"这个前提（少于两页直接报 `file size too small`），`db.meta()` 依赖页 0 与页 1 各有一个可解析的 meta，`freelist.read` 依赖 `meta.freelist` 指向一个 `count` 合法的页。
- **邻居**：`tx.writeMeta` 是这套布局的**第二个写者**。`init` 只在建库时写一次 meta；此后每次提交都由 `tx.writeMeta` 按 `txid % 2` 选页写。两者共用 `meta.write` 和 `meta.sum64`，所以初始化写出来的字节与正常提交写出来的字节在格式上完全一致。

<figure class="wiki-viz" data-viz="boltdb-init-pages" data-kind="space-scale" data-title="init 写出的四页在文件里的固定位置：页 0/1 是 meta、页 2 是 freelist、页 3 是根叶页，pgid 从 4 起"></figure>

## 数据结构长什么样

### page 头的 16 字节

四个页共用同一个页头，所以"页 0 是 meta"和"页 3 是叶页"在字节层面只差 `flags` 一个字段：

| 字段 | 类型 | 偏移 | init 之后页 0 | init 之后页 2 |
|---|---|---|---|---|
| `id` | `pgid`（`uint64`） | 0 | 0 | 2 |
| `flags` | `uint16` | 8 | `0x04` | `0x10` |
| `count` | `uint16` | 10 | 0（无意义） | 0 |
| `overflow` | `uint32` | 12 | 0 | 0 |
| `ptr` | `uintptr` | 16 | — | — |

`pageHeaderSize` 不是手写的 16，而是 `int(unsafe.Offsetof(((*page)(nil)).ptr))`。这个写法有一个直接好处：只要在 `ptr` 前面加字段，页头大小自动跟着变，所有"元素从 `ptr` 开始排"的代码不用改一行。它在 64 位下算出 16（8 + 2 + 2 + 4 正好无填充），在 32 位下也是 16（`ptr` 变 4 字节，但起点仍是偏移 16）。

`ptr` 这个字段的用法值得单独说：它不是一个真的指针，而是一个**锚点**。所有元素访问都写成 `(*[0x7FFFFFF]leafPageElement)(unsafe.Pointer(&p.ptr))`，意思是"把 `ptr` 字段的地址当成一个无限长数组的起点"。所以 `ptr` 自己的值从来没被读过，它存在的意义是提供一个"页头之后第一个字节"的地址。这也解释了为什么 `pageHeaderSize` 必须用 `Offsetof`：它算的是"元素区起点"，不是"结构体大小"。

`flags` 是**位标志**而不是枚举：`branchPageFlag = 0x01`、`leafPageFlag = 0x02`、`metaPageFlag = 0x04`、`freelistPageFlag = 0x10`。`0x08` 空着没被占用。`typ()` 的判定顺序是 branch → leaf → meta → freelist，最后兜底返回 `unknown<%02x>`。顺序有意义：位标志可以同时置多位，`init` 写 meta 时用的是 `p.flags = metaPageFlag`（赋值），而 `meta.write` 用的是 `p.flags |= metaPageFlag`（或等）——后者在页已经被写过的情况下不会清掉别的位。

### meta 的 64 字节

meta 是这四个页里唯一有"内容"的一个，它的布局被 `sum64` 的截断位置反向定义：

| 字段 | 类型 | 偏移 | init 写入的值 |
|---|---|---|---|
| `magic` | `uint32` | 0 | `0xED0CDAED` |
| `version` | `uint32` | 4 | 2 |
| `pageSize` | `uint32` | 8 | `os.Getpagesize()` |
| `flags` | `uint32` | 12 | 0（保留未用） |
| `root` | `bucket`（16 字节） | 16 | `{root: 3, sequence: 0}` |
| `freelist` | `pgid` | 32 | 2 |
| `pgid` | `pgid` | 40 | 4 |
| `txid` | `txid`（`uint64`） | 48 | 页 0 是 0，页 1 是 1 |
| `checksum` | `uint64` | 56 | 前 56 字节的 FNV-1a 64 位哈希 |

总共 64 字节。`sum64` 只算 `unsafe.Offsetof(meta{}.checksum)` 之前的部分，也就是**恰好 56 字节**——校验和不能覆盖自己，这是所有自校验结构的第一条纪律。`root` 之所以是 16 字节而不是 8，因为它是 `bucket` 而不是 `pgid`：`bucket` 里除了 `root pgid` 还有一个 `sequence uint64`，那个字段是 `NextSequence()` 用的自增计数器，通过 `CreateBucket` 之后就永久存在，所以要跟着 meta 一起存。

`validate` 只有三条，但它们决定了崩溃恢复的全部语义：

```go
if m.magic != magic { return ErrInvalid }
else if m.version != version { return ErrVersionMismatch }
else if m.checksum != 0 && m.checksum != m.sum64() { return ErrChecksum }
```

第二条把"版本不兼容"与"文件坏了"分开报。第三条有一个容易看漏的豁免：**`checksum == 0` 时完全不校验**。这不是漏洞而是兼容性——老版本文件或全零页在 `sum64` 计算上可能对不上，但只要 `magic` 与 `version` 对，就放行。代价是一个被清零了 `checksum` 字段的 meta 页能混过校验。

### 四个页的头字段对照

| 页号 | `flags` | `count` | 页头之后有什么 | 谁在 init 里写它 |
|---|---|---|---|---|
| 0 | `0x04` | 0（无意义） | 一个 64 字节 meta，`txid = 0` | 循环第一轮 |
| 1 | `0x04` | 0（无意义） | 一个 64 字节 meta，`txid = 1` | 循环第二轮 |
| 2 | `0x10` | 0 | 什么都没有（空 freelist 表） | 单独一段 |
| 3 | `0x02` | 0 | 什么都没有（空叶页） | 单独一段 |

两个 meta 页之间**只差 `txid` 一个字段**（以及随之重算的 `checksum`）。这个"只差一个字段"是整套双页机制的支点：既然两份内容除了版本号完全一样，那么"哪份更新"这个问题就退化成一个整数比较，不需要任何时间戳、不需要任何序号表。

`pgid = 4` 这个值同样重要。它是**高水位**，语义是"下一个从未被分配过的页号"。`init` 之后页 0 到页 3 都被占了，所以第一次写事务要新页时，`db.allocate` 拿到的第一个页号就是 4。注意 `pgid` 不是"页数"：`init` 结束时页数是 4、`pgid` 也是 4，只是巧合；等第一次提交把 freelist 页也换掉之后，两者就分道扬镳了。

<figure class="wiki-viz" data-viz="boltdb-meta-layout" data-kind="struct-layout" data-title="meta 的 64 字节字段与偏移：sum64 为什么恰好截在 56，checksum 为什么不覆盖自己"></figure>

### 三条尺寸线

文件布局里同时存在三个"大小"，它们的变化时机完全不同，混起来就会读错代码：

| 名字 | 谁的字段 | init 之后的值 | 什么时候变 |
|---|---|---|---|
| `filesz` | `DB.filesz` | **0**（`Open` 里从没设过） | 只有 `grow` 会写它 |
| `datasz` | `DB.datasz` | 32768（`mmapSize` 的起步档） | 每次重新 `mmap` |
| `meta.pgid` | 高水位，单位是页 | 4 | 每次 `allocate` 走高水位分支 |

最容易踩的是第一行：`Open` 里**没有任何一行给 `db.filesz` 赋值**，它保持 Go 的零值 0。于是第一次提交时 `grow(sz)` 里的 `if sz <= db.filesz` 一定不成立，`Truncate` 与 `Sync` 一定会执行一次——哪怕文件其实已经够大。这不是 bug，而是一个"第一次一定补齐"的保守实现，代价是每次进程启动后的首次提交多一次 `truncate` 加一次 `fsync`。

`datasz` 与 `filesz` 的关系是"映射长度不小于文件长度"。`init` 之后文件 16384 字节、映射 32768 字节，`mmap` 本身不会报错（映射超过文件尾是合法的），但**访问超出文件末尾的页会收到 `SIGBUS`**。所以第一次提交必须先 `grow` 把文件真的扩到 32768，再去写页 4 和页 5。这条因果链是 `init` 那 16KB 差值存在的全部理由。

## 怎么实现的

### 第一步：Open 先用文件长度做一次二选一

`Open` 拿到锁之后第一件事是 `Stat`，然后只有两个分支：

```go
if info.Size() == 0 {
    if err := db.init(); err != nil { return nil, err }
} else {
    var buf [0x1000]byte
    if _, err := db.file.ReadAt(buf[:], 0); err == nil {
        m := db.pageInBuffer(buf[:], 0).meta()
        if err := m.validate(); err != nil {
            db.pageSize = os.Getpagesize()
        } else {
            db.pageSize = int(m.pageSize)
        }
    }
}
```

判据只有长度，没有魔数探测。这意味着"删掉文件再 `Open`"和"打开一个新建的空文件"走的是完全同一条路——`O_CREATE` 已经建出来了，长度是 0，于是 `init` 被调用。"文件存在但不是 boltdb"这件事不在这个分支里处理，它会在后面的 `mmap` 里以 `ErrInvalid` 的形式暴露。

`else` 分支里那个探测缓冲是 `[0x1000]byte`，也就是 4096 字节。它够用的原因很实在：它只用来读**页 0 的页头加 meta**，而 meta 只有 64 字节，`pageInBuffer(buf, 0)` 的偏移算出来是 0，跟页大小无关。所以哪怕库是用 16KB 页建的，这一次探测也只读文件开头 4KB，照样能把 `pageSize` 读出来。

这里还有一个**没有 else 的分支**：如果 `ReadAt` 返回错误，`db.pageSize` 保持零值，代码不报错也不兜底，后面 `pagePool` 会按 0 字节造缓冲、`mmap` 的尺寸检查会算出 `0 * 2`。这是一条真实的空档，只是实践中要求"文件能 `Stat` 到非零长度却读不出前 4KB"才会命中。

### 第二步：init 用一个四页缓冲，而不是四次写

```go
db.pageSize = os.Getpagesize()
buf := make([]byte, db.pageSize*4)
for i := 0; i < 2; i++ {
    p := db.pageInBuffer(buf[:], pgid(i))
    ...
}
```

`make([]byte, n)` 保证**全零**，这一点被后面大量依赖：空 freelist 页就是"页头之后全是零"，空叶页就是"页头之后全是零"，meta 页里没被赋值的 `flags` 也是零。所以 `init` 真正需要写的非零字节只有：页 0 与页 1 各 64 字节 meta、以及页 2 与页 3 的 `id` 与 `flags`。**16384 字节里非零的不到一百个**——页头里 `id = 0` 的那 8 个字节、meta 里 `sequence = 0` 与页 0 的 `txid = 0`，全都是零。

`pageInBuffer(b, id)` 返回 `(*page)(unsafe.Pointer(&b[id*pgid(db.pageSize)]))`，注意它**读的是 `db.pageSize`**，而 `db.pageSize` 就在上一行刚被设成 `os.Getpagesize()`。所以 `init` 必须在第一行设页大小，后面三处 `pageInBuffer` 才落在正确的偏移上。这也是为什么 `Open` 在 `init` 之后不需要再设一次 `pageSize`：`init` 已经设好了。

### 第三步：两个 meta 页只有 txid 不同

```go
for i := 0; i < 2; i++ {
    p := db.pageInBuffer(buf[:], pgid(i))
    p.id = pgid(i)
    p.flags = metaPageFlag
    m := p.meta()
    m.magic = magic
    m.version = version
    m.pageSize = uint32(db.pageSize)
    m.freelist = 2
    m.root = bucket{root: 3}
    m.pgid = 4
    m.txid = txid(i)
    m.checksum = m.sum64()
}
```

`m.txid = txid(i)` 就是 `0` 和 `1`。为什么不是 `1` 和 `2`？因为 `meta.write` 用 `p.id = pgid(m.txid % 2)` 选页——txid 的奇偶**必须**与页号一致，否则写回时会把自己写到另一个槽里，两份 meta 交替前进的节奏就乱了。init 让 txid 直接等于页号，是最省事的对齐方式：页 0 的 txid 是偶数 0、页 1 的 txid 是奇数 1，此后每加一就换一次槽。

`m.checksum = m.sum64()` 写在最后一行，因为它要覆盖前面所有字段。`sum64` 用 `fnv.New64a` 对前 56 字节做一次哈希，所以字段的赋值顺序也重要：凡是 `sum64` 覆盖到的字段，都必须在它之前赋值。顺序一旦反过来（先算 checksum 再改 `pgid`），写出来的页 `validate` 必然失败——这是一个很难靠读代码发现、但一跑就炸的错误。

`p.id = pgid(i)` 与 `p.flags = metaPageFlag` 是**赋值**而不是或等，因为缓冲是全新的零，没有旧位需要保留。到了 `meta.write` 里就变成 `p.flags |= metaPageFlag`，因为那时页可能已经被用过、`flags` 里可能已经有别的位。同一个字段两处写法不同，原因不是风格，是"这个缓冲是不是干净的"。

### 第四步：页 2 与页 3 是"内容全零"的页，只改头

```go
p := db.pageInBuffer(buf[:], pgid(2))
p.id = pgid(2)
p.flags = freelistPageFlag
p.count = 0

p = db.pageInBuffer(buf[:], pgid(3))
p.id = pgid(3)
p.flags = leafPageFlag
p.count = 0
```

四行里有两行是"写了个零"（`p.count = 0`），看似多余，其实是文档：它明说这个页的元素数是 0，而不是"忘了填"。真正有信息量的只有 `id` 与 `flags`。

这里有一个源码注释与代码的编号差：注释写的是 "Write an empty freelist at page 3" 与 "Write an empty leaf page at page 4"，而代码用的是 `pgid(2)` 与 `pgid(3)`。页号从 0 起算，所以 `pgid` 才是权威，注释里那套"第 3 页/第 4 页"的说法是自然语言计数，别当偏移用。

### 第五步：一次 writeAt 加一次 fdatasync

```go
if _, err := db.ops.writeAt(buf, 0); err != nil { return err }
if err := fdatasync(db); err != nil { return err }
```

`db.ops.writeAt` 是 `Open` 里装好的 `db.file.WriteAt` 的拷贝。把它做成字段（而不是直接调 `db.file.WriteAt`）的唯一目的是**测试钩子**：测试可以在不碰真实文件的情况下注入一个"写到一半返回错误"的 `writeAt`，验证 `init` 的错误路径。

写一次 16384 字节比写四次 4096 字节更好的理由是**顺序**：四次独立写之间可能被别的进程插进来（虽然有文件锁，但锁只保护 boltdb 自己），而一次写至少保证了内核看到的是一次连续追加。更实际的理由是 `fdatasync` 一次就够——省掉的不是写入本身的代价，而是三次 `fsync` 的往返。

`fdatasync` 而不是 `fsync`：前者只保证文件数据落盘，不保证元数据（比如 mtime）；boltdb 全程只需要"字节到了盘上"这一个保证，所以用更便宜的 `fdatasync`。这个选择在 `tx.write` 与 `tx.writeMeta` 里被原样复用。

### 第六步：mmap 要求至少两页，映射长度却按 32KB 起步

`init` 返回之后 `Open` 继续往下：造 `pagePool`、调 `db.mmap(options.InitialMmapSize)`。`mmap` 里第一个检查是

```go
if int(info.Size()) < db.pageSize*2 { return fmt.Errorf("file size too small") }
```

**只要求两页**，不是四页。原因很直接：这个检查的唯一目的是"能不能读到两个 meta"，两页是最低要求。一个只有两页的文件在 `mmap` 里能过，但它接下来的 `db.meta()` 会读页 1 的 meta，而页 1 之后没有 freelist 页——所以它会在 `freelist.read` 那一步读到垃圾。这个宽松的检查是有意的：它把"文件结构不完整"的判断留给 `validate`，而不是在尺寸这一层做半套校验。

接着是尺寸计算：

```go
size, err = db.mmapSize(size)
// mmapSize 里：for i := uint(15); i <= 30; i++ { if size <= 1<<i { return 1 << i, nil } }
```

`1 << 15` 就是 32768。所以**最小的映射长度是 32KB**，而 `init` 写出来的文件是 16384 字节（页大小 4096 时）。这个差值不是浪费，而是一个预留：`InitialMmapSize` 为 0 时，任何小于 32KB 的库都拿到 32KB 的映射窗口，前几次写不用重新 `mmap`。超过 1GB 之后改成按 1GB 步进，并且要按页大小对齐。

映射成功后 `mmap` 做三件事：`db.meta0 = db.page(0).meta()`、`db.meta1 = db.page(1).meta()`、分别 `validate`。**只有两个都失败才返回错误**，因为任何一个有效就足以恢复——这正是"双 meta 互为备份"落实到代码的那一行。

<figure class="wiki-viz" data-viz="boltdb-init-steps" data-kind="step-machine" data-title="Open 判空、init 写四页、mmap、读 freelist 的推进：哪一步在锁内、哪一步已经有 mmap"></figure>

### 第七步：db.meta() 选高 txid，validate 失败才回退

`mmap` 只把两个 meta 指针存下来，真正"用哪一份"由 `db.meta()` 每次现算：

```go
metaA, metaB := db.meta0, db.meta1
if db.meta1.txid > db.meta0.txid { metaA, metaB = db.meta1, db.meta0 }
if err := metaA.validate(); err == nil { return metaA }
else if err := metaB.validate(); err == nil { return metaB }
panic("bolt.DB.meta(): invalid meta pages")
```

三步：先比 txid 选"更新的"，再校验，失败退到另一份，都失败就 `panic`。**顺序不能换**——如果先校验低 txid 的那份，那么一次"高 txid 页写坏了、低 txid 页完好"的崩溃就会让库退回上一个一致点（这是对的）；但如果反过来先看低 txid，正常运行时也会拿到旧快照，整个库就永远停在建库那一刻。

`panic` 那一行不是防御性编程的客气话：`mmap` 已经保证过"至少一份有效"，走到 `panic` 说明内存里的 meta 被改坏了（比如别的代码直接写了 `db.data`），这是程序 bug 而不是数据问题。

`init` 之后 `meta1.txid = 1 > meta0.txid = 0`，所以**第一次 `db.meta()` 返回的是页 1**。这个细节会让"空库的当前 meta 是页 0 还是页 1"这个问题有一个反直觉的答案：是页 1。

### 第八步：freelist.read 是最后一步，不是第一步

```go
db.freelist = newFreelist()
db.freelist.read(db.page(db.meta().freelist))
```

这两行在 `mmap` 之后。顺序是硬的：`db.meta()` 要读页 0/1，页 0/1 要 `mmap`；`freelist.read` 要读 `meta.freelist` 指向的页，那个页号只能从 meta 里来。所以 `Open` 的完整顺序是 **判长度 → init（可选）→ 定页大小 → 造页池 → mmap → 读 meta → 读 freelist**，每一步都依赖前一步的产物。

`freelist.read` 里对空表的处理很干脆：

```go
if count == 0 { f.ids = nil } else { ... }
```

`count = 0` 直接让 `ids` 变成 nil，然后 `reindex()` 把 `cache` 也清空。于是"空库"在内存在表示成一个 `ids` 为 nil、`pending` 为空 map、`cache` 为空的 freelist。第一次写事务要分配页时，`freelist.allocate` 一进去就 `if len(f.ids) == 0 { return 0 }`，返回 0 表示"没有可复用的"，上层于是走高水位。

### 第九步：读已有库时 pageSize 从 meta 来，不从 OS 来

同一个 `db.pageSize`，在两个分支里有两种来源：

- **新建库**：`init` 里 `db.pageSize = os.Getpagesize()`，写进 meta；
- **已有库**：`else` 分支里 `db.pageSize = int(m.pageSize)`，从 meta 读。

第二条是"页大小一旦建库就冻结"的实现。这有一个实际后果：在一个页大小 4096 的机器上建的库，拿到页大小 16384 的机器上打开，仍然按 4096 解释——因为 `init` 早就把这个数写死了。这也是为什么 `Open` 在 `init` 之后**不需要再调 `mmapSize` 之外的任何尺寸逻辑**：`pageSize` 已经是唯一权威，`page(id)`、`pageInBuffer`、`pagePool` 全部围着它转。

反过来，如果 `validate` 失败（比如页 0 写坏了），代码退回 `os.Getpagesize()` 猜一个。注释写得很坦白："如果第一页无效，而本机的页大小又恰好与建库时不同，那我们就没有办法访问这个库了。"这是它能做的最好猜测，也是这个设计承认的边界。

<figure class="wiki-viz" data-viz="boltdb-init-diff" data-kind="state-diff" data-title="0 字节文件与 init 之后的四页：非零字节不到一百个，其余全是零"></figure>

## 一次操作里数据怎么变

拿一个完整的冷启动走完：目录里没有 `data.db`，页大小 4096。执行一次 `Open`，然后 `Update` 里 `Put` 一条记录。

| 步 | 动作 | 文件长度 | 页 0 / 页 1 的 txid | `meta.pgid` | freelist 页 |
|---|---|---|---|---|---|
| 0 | 起点：文件不存在 | — | — | — | — |
| 1 | `os.OpenFile(O_CREATE)` | 0 | — | — | — |
| 2 | `flock` 拿独占锁 | 0 | — | — | — |
| 3 | `Stat().Size() == 0` → `db.init()` | 0 | — | — | — |
| 4 | `db.pageSize = 4096`，`make([]byte, 16384)` | 0 | — | — | — |
| 5 | 写页 0：`flags=0x04`、`magic`、`freelist=2`、`root=3`、`pgid=4`、`txid=0` | 0 | 0 / — | 4（缓冲里） | — |
| 6 | 写页 1：同上，`txid=1` | 0 | 0 / 1 | 4 | — |
| 7 | 写页 2：`flags=0x10`、`count=0`；写页 3：`flags=0x02`、`count=0` | 0 | 0 / 1 | 4 | 页 2 |
| 8 | `writeAt(buf, 0)` + `fdatasync` | **16384** | 0 / 1 | 4 | 页 2 |
| 9 | `mmap(0)` → `mmapSize(16384)` = 32768 | 16384 | 0 / 1 | 4 | 页 2 |
| 10 | `db.meta()` 选高 txid → 页 1 | 16384 | 0 / 1 | 4 | 页 2 |
| 11 | `freelist.read(页 2)`：`count=0` → `ids=nil` | 16384 | 0 / 1 | 4 | 页 2 |
| 12 | `Begin(true)`：`tx.init` 拷 meta，`txid = 1+1 = 2` | 16384 | 0 / 1 | 4 | 页 2 |
| 13 | `Put`：根叶页 3 物化成 node，inode 插进内存，页上不动 | 16384 | 0 / 1 | 4 | 页 2 |
| 14 | `spill`：`free(2, 页 3)` 进 pending；`allocate(1)` 问 freelist 要 → 空 → 拿高水位页 4 | 16384 | 0 / 1 | 5 | 页 2 |
| 15 | 提交 freelist：`free(2, 页 2)` 进 pending；`allocate(1)` → 空 → 拿页 5；`meta.freelist = 5` | 16384 | 0 / 1 | 6 | 页 5（内存里） |
| 16 | `grow(7 * 4096)`：`filesz` 是 0 → `datasz(32768) < AllocSize` → `sz = 32768` → `Truncate` + `Sync` | **32768** | 0 / 1 | 6 | 页 5 |
| 17 | `write`：按页号排序写页 4、页 5，然后 `fdatasync` | 32768 | 0 / 1 | 6 | 页 5 |
| 18 | `writeMeta`：`txid=2` → `2 % 2 = 0` → 写页 0，然后 `fdatasync` | 32768 | **2** / 1 | 6 | 页 5 |

四点值得留意。

**第一，第 8 步之前文件长度是 0，但页数据已经全部在内存缓冲里。** 这里不存在"写了三个页、第四个没写"的中间态——因为内存里本来就是四页齐的，`writeAt` 只是把一整块交出去。所谓"半写"只可能发生在内核往盘上落的那一段。

**第二，第 9 步的映射长度是 32768，而文件只有 16384。** 这个差值让页 4 和页 5 在地址空间里已经有位置，但**文件上还没有**。第 16 步的 `Truncate` 就是把文件补到映射长度——所以顺序必须是"先 `grow` 再 `write`"，反过来会在写入文件末尾之外的偏移时得到一段空洞（读回来是零）。

**第三，第 18 步写的是页 0，不是页 1。** 第一次提交的 `txid` 是 2，偶数，所以覆盖页 0——也就是覆盖了 `init` 写的那份 txid=0 的 meta。页 1 保持 txid=1 不动，成为"上一个一致点"。这正是双 meta 交替的节奏：每次提交覆盖的是**更旧**的那一份，任何时刻都至少有一份是完好的。

**第四，页 2 和页 3 在第 14、15 步被释放，但它们的字节一个都没被清掉。** 它们先进 `pending[2]`，要等到没有更老的读事务引用它们时才由 `release` 搬进 `ids`。在这个窗口里，页 1 那份 txid=1 的 meta 仍然指向 `freelist=2`、`root=3`——也就是说**崩溃之后退回低 txid 的 meta，读到的旧页内容依然完整**。旧页"还在盘上"这件事不是巧合，是 `pending` 延迟回收机制的直接目的。

### 为什么必须四页，而不是"边写边长"

三页不够：需要两个 meta（一个坏了要有备份）、一个 freelist（没有它第一次提交就无处记录释放的页）、一个根叶页（根 bucket 得有个落脚点，否则 `meta.root.root` 指向哪）。加起来就是 4。

五页也没意义：第 5 个页放什么都需要一个"谁的页号是什么"的约定，而这个约定只能写在 meta 里。既然 meta 已经能表达 `root` 与 `freelist` 两个坐标，那么"多留一个备用页"只是浪费，不会带来任何容错——容错靠的是双 meta，不是多页。

反过来说，"边写边长"（第一次写才分配页 0）为什么不行：`Open` 之后、任何写之前，读者就要能 `Get`。如果库是空的但 meta 不在，那么每次读都要先判断"这库初始化过没有"，而这个判断在 mmap 上无法做——你没法对 `db.data[0]` 说"这里可能什么都没有"。

### 为什么初始化要一次写完四页，而不是按需写

如果分四次写，那么每次写完都可能崩，中间态就有四种：只有页 0、有页 0/1、有页 0/1/2、四页齐。前三种里，`meta.freelist = 2` 和 `meta.root.root = 3` 都指向不存在的页——虽然 `mmap` 之后读它们会读到零（映射区在文件尾之后是零页，但访问会段错误，这是另一个问题），但语义上已经错了。

一次写完 + 一次 `fdatasync` 把中间态压缩成"要么这块全在，要么这块可能部分在"。剩下那点不确定性由双 meta 兜住。**这是"用一个更粗的粒度换取更少的中间态"的典型手法**：四页一起写不保证原子，但它把可能的中间态从三种压到一种。

## 关键取舍

### 取舍一：空库也占四页，而不是零字节

代价是每个新建的数据库文件固定占 `pageSize * 4`（常见 4096 页大小下就是 16KB），哪怕一条记录都没有。对小配置库、单元测试里的临时库来说，这 16KB 是纯开销。

换成"零字节 + 首次写时惰性初始化"会怎样：`Open` 返回之后到第一次写之前，库处于一个"没有 meta"的状态，所有读路径都要分支处理，`mmap` 也没法做（至少映射一页才能读 meta）。**用 16KB 的固定开销换掉"空库"这个特殊状态，让所有代码只面对一种形态**，这笔交易在嵌入式场景里明显划算——16KB 在今天连一个内存页都不到。

### 取舍二：三个页号写死在 meta 里，而不是"从头部扫描找"

代价是布局被永久冻结：页 2 永远是"建库时那个 freelist 页"、页 3 永远是"建库时那个根叶页"，它们的位置不能变。读者要理解"为什么 freelist 不在文件末尾"这类问题时，得先接受"位置是约定不是推导"。

换成扫描式布局（页头里放类型，从头往后找 meta / freelist / root）会怎样：`Open` 的代价变成 O(文件大小)，一个 10GB 的库打开要先扫 10GB 的页头。而且"扫描"这件事在崩溃恢复里极不可靠——你得先确定哪些页是有效的才能扫。**用一个不可变的位置约定换掉一次全表扫描**，这也是 LMDB 系设计里最一以贯之的一条。

### 取舍三：init 只 fdatasync 一次，不逐页 fsync

代价是"四页里只有一部分落盘"这个状态在物理上可能出现。虽然双 meta 能把它兜回来，但兜回来的是"可用"，不是"完整"——如果崩在页 2/页 3 落盘之前，文件里那两个页的 `id` 与 `flags` 会是零，`Tx.Page` 与 `Check` 会报出 `unknown<00>`。

换成写一页 `fsync` 一次会怎样：四次 `fsync`，在机械盘上是 4 倍延迟，而收益只是把"可能半写"变成"最多少一个页"——而少的那一页照样要靠 meta 的 `validate` 判断。**用一次 `fdatasync` 换掉三次多余的往返，代价是把"完整性"这件事全部押在 validate 上**。

### 取舍四：双 meta 靠 txid 奇偶选页，不靠"写之前先清空另一页"

代价是两份 meta 永远同时存在，各占一页；并且任何"绕过 `meta.write` 直接写 meta"的代码都会破坏这个交替，导致某一份永远不更新。

换成"先清空另一页再写当前页"（像某些日志式设计那样用哨兵标记）会怎样：多一次写、多一次 `fsync`，而且清空的那一瞬间如果崩了，就真的只剩一份 meta——反倒更脆弱。**用"两份都保留、靠整数比较选新的"换掉"清空再写"这套状态机**，是这里最省事也最稳的方案。

## 边界与常见误解

**误解一：以为 `init` 写了四次。** 实际是一次 `writeAt(buf, 0)`，buf 长度是 `pageSize * 4`。四个页是在内存缓冲里拼好的，落盘只有一个动作。这一点直接影响对"崩在初始化中途"的判断：不存在"页 0 写了、页 1 没写"这种由代码逻辑造成的中间态，只可能是内核落盘落了一半。

**误解二：以为 `root = 3` 和 `freelist = 2` 只是示意值。** 它们是硬编码常量，写死在 `init` 里，此后再也不变——`tx.writeMeta` 改的是这两项**指向哪里**，但"建库时它们指向哪"永远是 2 和 3。所以一个从没提交过的库，它的根叶页一定是页 3，freelist 页一定是页 2。这不是优化，是约定。

**误解三：以为源码注释里的 "page 3" 和 "page 4" 就是 pgid 3 和 4。** 注释写的是 "Write an empty freelist at page 3" 与 "Write an empty leaf page at page 4"，代码写的是 `pgid(2)` 与 `pgid(3)`。注释用的是从 1 起算的自然语言页序，代码用的是从 0 起算的 `pgid`。照注释去算偏移会整整错开一页。

**误解四：以为 `mmap` 之后往 `db.data` 写就是写文件。** 不是。Unix 下 `mmap` 用的是 `PROT_READ` 加 `MAP_SHARED`——**只读映射**。所有写都必须经过 `db.ops.writeAt`（也就是 `file.WriteAt`），mmap 只负责读。这也解释了为什么 `tx.pages` 要维护一份"脏页在内存缓冲里"的 map：脏页根本不在映射区，它们是独立分配的缓冲。

**误解五：以为页大小每次 `Open` 都从操作系统取。** 只有两处会调 `os.Getpagesize()`：`init` 里（建库时定死），以及 `else` 分支里 `validate` 失败时的兜底猜测。正常打开一个已有库，页大小来自 `meta.pageSize`，跟本机页大小无关——所以在 16KB 页的机器上建的库，在 4KB 页的机器上照样能读。

**误解六：以为 `checksum` 覆盖整个 meta 页。** 只覆盖前 56 字节（`unsafe.Offsetof(meta{}.checksum)`），而且 `checksum == 0` 时**完全不校验**。所以"校验和能发现所有损坏"这个假设不成立：一个把 `checksum` 字段清零的损坏能通过 `validate`，只有 `magic` 与 `version` 还在就行。

**误解七：以为页 3 里存着"根 bucket 的结构"。** 页 3 只是一个 `count = 0` 的叶页，页头之后全是零。根 bucket 的结构（`root pgid` 加 `sequence`）存在 `meta.root` 那 16 个字节里，不在页里。`tx.init` 里 `*tx.root.bucket = tx.meta.root` 这一行才是根 bucket 的来历。

**误解八：以为 `filesz` 在 `Open` 之后等于文件真实长度。** 它等于 **0**——`Open` 里没有任何一行给它赋值，只有 `grow` 会写。所以进程启动后的第一次提交一定会走一遍 `Truncate` 加 `Sync`，哪怕文件早就够大。判断真实长度要用 `file.Stat()`，不是 `db.filesz`。

**误解九：以为 `pgid = 4` 意味着"用了 4 个页"。** 它的语义是"下一个从未分配过的页号"，也就是高水位。`init` 之后页数是 4、`pgid` 也是 4，纯属巧合；第一次提交把页 4 和页 5 拿走后，`pgid` 变成 6 而"活着的页"仍然只有 4 个（页 0/1 加新的 root 与 freelist）——另外两个进了 pending。**页数、高水位、活页数是三个不同的量**。

**误解十：以为 `Open` 会用 `magic` 判断"这是不是一个 boltdb 文件"。** 它先看文件长度：长度 0 就直接当新库初始化，根本不做魔数探测。所以 `Open` 一个空文件是"创建"，`Open` 一个 1 字节文件才走探测分支。魔数只在 `meta.validate` 里起作用，而那是 `mmap` 之后的事。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `db.go` | `Open` | 判空二选一、装 `writeAt`、造页池、`mmap`、读 freelist |
| `db.go` | `init` | 全页主角：四页缓冲、两个 meta、空 freelist、空叶页、一次落盘 |
| `db.go` | `mmapSize` | 从 32KB 起步按 2 的幂增长，1GB 之后按 1GB 步进 |
| `db.go` | `meta` | 64 字节结构：`magic`、`version`、`pageSize`、`root`、`freelist`、`pgid`、`txid`、`checksum` |
| `db.go` | `write` | 按 `txid % 2` 选页写 meta，写前校验两个坐标不越过高水位 |
| `db.go` | `sum64` | 只哈希 `checksum` 之前的 56 字节，校验和不覆盖自己 |
| `page.go` | `page` | 页头五字段：`id`、`flags`、`count`、`overflow`、`ptr` |
| `page.go` | `pageHeaderSize` | 用 `unsafe.Offsetof(ptr)` 算出 16，元素区起点 |
| `page.go` | `metaPageFlag` | `0x04`，init 给页 0 与页 1 打的标志 |
| `page.go` | `freelistPageFlag` | `0x10`，init 给页 2 打的标志 |
| `page.go` | `leafPageFlag` | `0x02`，init 给页 3 打的标志 |
| `page.go` | `branchPageFlag` | `0x01`，此刻还没有任何页用它 |
| `freelist.go` | `newFreelist` | 造一个 `pending` 与 `cache` 都是空 map 的空表 |
| `freelist.go` | `read` | 从 meta 指向的页装载 id 表，`count == 0` 时把 `ids` 置 nil |
| `freelist.go` | `size` | 序列化后要多少字节，`n >= 0xFFFF` 时额外加一个 pgid 槽 |
| `bolt_unix.go` | `mmap` | `PROT_READ` 加 `MAP_SHARED`，随后 `madvise(MADV_RANDOM)` |
| `tx.go` | `init` | 拷一份 meta 进事务，可写事务把 `txid` 加一 |
| `tx.go` | `writeMeta` | 第一次提交起接管 meta 写盘，写页 0 或页 1 后 `fdatasync` |

## 参考

- [boltdb 官方仓库](https://github.com/boltdb/bolt)：本文所有符号的出处，`db.go` 的 `Open`/`init`/`mmapSize` 与 `page.go` 的页头定义覆盖了整条启动链。
- [boltdb README](https://github.com/boltdb/bolt/blob/master/README.md)：单文件、mmap、COW B+ 树的整体说明，以及"一个文件就是一个数据库"这个设计的动机。
- [Go 标准库 unsafe](https://pkg.go.dev/unsafe)：`Offsetof`、`Sizeof` 与 `unsafe.Pointer` 的语义，解释了 `pageHeaderSize` 与 `bucketHeaderSize` 为什么都用 `Sizeof`/`Offsetof` 算而不是手写常量。
- [Linux man-pages: mmap(2)](https://man7.org/linux/man-pages/man2/mmap.2.html)：映射长度可以超过文件长度，但访问超出文件末尾的页会收到 `SIGBUS`——本文"16384 的文件映射 32768"那一段的依据。

## 与主核 / AI 的关系

主核的存储层是"页 + 目录项"的形态，但初始化路径没有一个"把布局一次性钉死"的函数，页类型靠运行时推断。对照这一页，五条工程启示：

1. **启动路径上的第一个决定，要能被后面的所有代码只读地依赖。** `pageSize` 写进 meta 之后就冻结，`page(id)`、`pageInBuffer`、`pagePool` 全部围着它转。如果一段初始化代码产出的是"后面还要反复协商的参数"，那它就不算初始化，只是第一轮协商。给 agent 定这类流程时，要明确写下"哪个值在什么时刻冻结"。
2. **"空"要有可校验的形态。** 空库不是零字节，而是四页齐、两个 meta 有效、两张表为空。这让读路径不用分支处理"可能什么都没有"。设计任何持久化结构时，先想清楚"空"长什么样，比先想"满"长什么样更重要——因为空态是每次新建都会走的那条路。
3. **中间态的数量比中间态的概率更重要。** 四页一次写不保证原子，但它把"崩在四次写之间"的三种中间态压成了一种。压缩状态数比提高单步可靠性更容易做对，也更容易向后来者解释。
4. **持久化的宽容度要显式写出来。** `checksum == 0` 时跳过校验、`mmap` 只要求两页、`filesz` 初始为 0，这三处"宽松"都是有意的，但代码里只有注释在说。让 agent 生成这类代码时，如果不要求它把这些宽容写成显式条件（而不是顺带的 `if` 短路），后来者很可能会把宽容当成 bug 去"修复"。
5. **两份副本的"哪份新"要退化成一个整数。** 两个 meta 只差 `txid`，于是"选新的"就是一次比较，"退回旧的"就是一次 `validate`。凡是需要"多副本 + 选一个"的设计，都应该追求这种"判据只有一个标量"的形态——否则判断逻辑本身会成为新的故障源。
