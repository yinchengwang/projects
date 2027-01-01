---
project: postgres
feature: temporary-buffiles
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/file/buffile.c
    symbols: [BufFileCreateTemp, BufFileCreateFileSet, BufFileOpenFileSet]
---

# 临时 BufFile

<figure class="wiki-viz" data-viz="postgres-a17-temporary-buffiles" data-kind="flow-chart" data-title="临时 BufFile：多段临时文件的缓冲逻辑文件"></figure>

## 一句话职责


BufFile 为后端提供带缓冲、可跨多个物理临时文件扩展的逻辑文件接口。

BufFile 为后端提供带缓冲、可跨多个物理临时文件扩展的逻辑文件接口。它对外像 stdio，对内把「一个位置」翻译成「第几段 + 段内偏移」，并维护一整页大小的读写缓冲。

## 先讲个场景


排序一个放不进内存的大表，溢出来那部分只能先写到磁盘。可一次排序的中间数据可能有几百 GB —— 远超操作系统上单个文件的大小上限，也远远超过一个临时文件该有多大。而且 PostgreSQL 还希望这些临时文件能按表空间摊开，不至于把某一个盘写满。
`BufFile` 就是解决这件事的那层：它把一个「逻辑文件」实现成**多个物理临时文件的顺序拼接**。对上层代码（比如外部排序）来说，它只看到一个可以 `read`、`write`、`seek` 的流；它读到的第 12345 个字节到底落在第几段的第几个偏移，由 `BufFile` 内部换算。
它还有两个变种：属于 `FileSet` 的成员文件（名称由调用方指定，可以被重新打开、删除、截断，也是并行查询里各 worker 共享临时文件的载体），以及 `interXact` 的临时文件（跨事务保留）。这页讲这三类共用的结构与一个缓冲区怎么在「逻辑位置」和「物理位置」之间来回换算。

## 数据结构长什么样


### `struct BufFile` 的字段

- `int numFiles` 与 `File *files`：物理文件数组（`palloc` 出来的，每次加一个就 `repalloc`）。注释说「除了最后一个，每个文件长度恰好是 `MAX_PHYSICAL_FILESIZE`」。
- `bool isInterXact`、`bool dirty`（缓冲里是否有未写数据）、`bool readOnly`。
- `FileSet *fileset` 与 `const char *name`：属于文件集时的身份；匿名临时文件这两个为空。
- `ResourceOwner resowner`：底层临时文件注册到哪个资源所有者（`extendBufFile` 里要临时切换 `CurrentResourceOwner` 再建新文件）。
- `int curFile`（索引，0 到 `numFiles-1`）、`pgoff_t curOffset`（该文件内偏移）、`int64 pos`（缓冲内下一个读写位置）、`int64 nbytes`（缓冲内有效字节数）。
- `PGAlignedBlock buffer`：整整一个 `BLCKSZ` 的缓冲。

注释把两个坐标系写得很清楚：`curOffset` 是「缓冲起点在逻辑文件里的位置」，用户眼里的当前位置是 `(curFile, curOffset + pos)`。`nbytes` 是缓冲里有效字节数 —— 读的时候是读进来多少，写的时候是写到了哪。

### 两个常量

`MAX_PHYSICAL_FILESIZE = 0x40000000`（1GB）与 `BUFFILE_SEG_SIZE = MAX_PHYSICAL_FILESIZE / BLCKSZ`。源码特别说明：分段大小与关系文件的 `RELSEG_SIZE` **无关**，因为希望大的 BufFile 能被分散到多个表空间。所以同一个项目里有两套段大小，不要混。

### 三种创建入口

`BufFileCreateTemp(interXact)` 走 `OpenTemporaryFile`；`makeBufFileCommon` 分配并初始化公共字段；`makeBufFile` 设 `files[0]` 并清 `readOnly` / `fileset` / `name`。`BufFileCreateFileSet` / `BufFileOpenFileSet` 走文件集那条路（段文件名由 `FileSetSegmentName` 按 `name` 与序号生成）。`BufFileTruncateFileSet` 是文件集专属的截断：从后往前删段、截断目标段，再按新位置调整缓冲区的 `pos` / `nbytes`。### 两个坐标为什么不能只留一个

如果只记一个「用户在文件里的绝对位置」，那么每次读写都要把它除以段大小才知道自己落在哪一段、段内偏移是多少；更麻烦的是，缓冲的「起点」与「当前位置」往往是两个不同的位置，缓冲区里既有已经读过的部分（往回 seek 时还在），也有还没写的部分。于是代码里才有了两层：一层是缓冲的起点（文件号加段内偏移），一层是缓冲内位置（pos 与有效长度）。把两者记下来，一次读写只要在缓冲里移动一个整数。

读的位置与写的位置可以不同，这一点注释特别强调：缓冲区可能是「读进来一部分、然后又在缓冲里往后写」的混合状态，所以判断「当前缓冲是不是脏」是每次写之前都要看的事。如果不是脏，说明之前在读、现在要写 —— 那就要把「还没读的那一截」跳过，而不是把它当成待写的数据。

### 为什么缓冲要按页对齐

缓冲用的是按页对齐的块，不是普通的字节数组（源码里注释也提到了这一点，只是出于省内存的考虑暂未换成专用类型）。按页对齐的好处是底层 `File` 的读写在页边界上是整块的，模糊了「小读写」与「大读写」的区别。对 fd.c 的虚拟文件来说这一点还有另一层意义：每碰一次 `File` 都可能涉及描述符的取得、归还与打开，越少越好。

### 一个缓冲区装不下的写

缓冲只有一页大小，一次 `BufFileWrite` 却可能要求写很多。代码里的做法是先在缓冲里凑满一页，再调一次「把这页倒出去」，直到调用方给的所有字节都进过缓冲。所以所谓「缓冲」不是「截断数据」的地方，而是「把若干小写合并成一次整页写」的地方。

## 机制是什么


BufFile 是建立在 PostgreSQL 虚拟文件层之上的临时文件抽象，主要供需要大量中间数据的算法使用。它把一个逻辑字节流映射到一个或多个物理段文件，提供缓冲读写、定位和 FileSet 命名等能力。普通临时 BufFile 由当前后端及 ResourceOwner 管理；FileSet/SharedFileSet 变体只有在参与者附接同一共享文件集并遵守导出/重开协议时，才能发现并读取共享段。两类用途共享分段 I/O 实现，但生命周期和访问主体不同。

它不是通用持久化文件系统，也不提供事务提交意义上的耐久性。普通临时文件由临时文件生命周期和资源所有者管理；FileSet/SharedFileSet 只解决受控场景中的共享与重开，不代表任意后端都能访问。调用方仍负责数据格式、并发协议和何时关闭/删除。底层文件描述符缓存与操作系统 I/O 位于 BufFile 之下。

BufFile 是在 fd.c 的虚拟 File 之上做的一层**不完全 stdio 模拟**：只实现带缓冲的读写与定位，不实现格式化输入输出。缓冲区满或空时才去碰底层的 `File` —— 对虚拟文件来说这一点尤其重要，因为少碰一次 `File` 就少一次描述符开关与回收的抖动。

它管的是「逻辑文件」：多个物理文件按顺序拼起来，任何位置都能换算成 `(curFile, curOffset)`。它不管这些物理文件从哪来 —— 可能是匿名临时文件（`OpenTemporaryFile`）、可能是文件集的成员、也可能是别的后端建好的段。它也不负责清理：结构随 palloc 上下文消失，物理文件归创建时的 `ResourceOwner` 或文件集管。

## 怎么实现的


`BufFile` 保存分段文件句柄数组、当前段号和偏移、用户缓冲区位置、有效字节数、dirty/readOnly 状态以及 FileSet 名称等。普通 `BufFileCreateTemp` 通过 `OpenTemporaryFile` 建立首段，并记住创建时的 `ResourceOwner`；结构体由当前内存上下文分配，底层临时文件由资源所有者回收，错误退出时也能清理资源。

每个物理段上限为 1 GiB（与关系段大小概念不同）。写入缓冲区满或显式刷新时，`BufFileDumpBuffer` 将数据分段写出；跨段时通过 `extendBufFile` 创建下一文件，并将连续逻辑位置映射到新段。读取路径由 `BufFileLoadBuffer` 装入缓冲区，`BufFileReadCommon` 支持普通短读及要求精确字节数的变体。逻辑位置通过段号、段内偏移和缓冲区位置组合表达，缓冲区内回退定位也需在刷出时恢复正确位置。

FileSet 变体通过 `BufFileCreateFileSet` 以调用方命名创建首段；`BufFileOpenFileSet` 按递增段号探测现存文件，恢复逻辑文件的段集合。创建者必须先关闭或 `BufFileExportFileSet`，后者刷新缓存并令句柄只读，之后参与者再以只读方式打开。删除可逐段进行，通常由 FileSet 清理兜底。普通临时文件与文件集文件虽共用缓冲与分段机制，生命周期管理并不相同。

读写通过 `FileRead` / `FileWrite` 落到虚拟文件层，并记录临时块读写统计和可选 I/O 时延。关闭会刷新待写缓冲、关闭底层句柄并释放 BufFile 自身数组和结构；上层还需遵守对应文件集的所有权与共享约定。

内部把位置拆成两级：`curOffset` 说缓冲起点在哪，`pos` 说当前读写位置在缓冲里的哪一格。读在缓冲空时调 `BufFileLoadBuffer`（一次读一整页），写在缓冲满时调 `BufFileDumpBuffer`（一次写完整个缓冲，可能跨段）。两个函数各自负责「必要时换到下一段」：读只在下一段已经存在时换，写会调 `extendBufFile` 新增段。

`extendBufFile` 会临时把 `CurrentResourceOwner` 换成 `file->resowner` 再创建新文件，确保新段注册到创建这个 BufFile 的那个资源所有者名下；然后 `repalloc_array` 扩 `files[]`。文件集成员走 `MakeNewFileSetSegment`，按 `name` 与段号生成文件名。

位置换算都在 `BufFileSeek`：三种 whence 先折算成 `(newFile, newFileOffset)`，负偏移借前一段的 1GB 补，然后先看是不是落在当前缓冲里（能就地改 `pos` 就不 flush），否则先 flush、再把坐标折到合法范围、清空缓冲。块级定位 `BufFileSeekBlock` 就是由块号除以 `BUFFILE_SEG_SIZE` 得 fileno、取余乘 `BLCKSZ` 得段内偏移。

额外的操作：`BufFileSize` 用末段大小加上前面满段的总和；`BufFileAppend` 把两个 BufFile 的段列表直接拼起来（要求两边资源所有者相同、源只读且已冲刷），返回追加起点对应的块号 —— 它并不搬数据，只是改指针数组。`BufFileTruncateFileSet` 从后往前删段并截断目标段。

## 一次操作里数据怎么变


### 读一页

`BufFileReadCommon` 先 `BufFileFlush(file)`（写后读的情况把脏数据冲出去）。然后循环：`pos >= nbytes` 时把 `curOffset += pos`、清空缓冲，调 `BufFileLoadBuffer`。后者若 `curOffset >= MAX_PHYSICAL_FILESIZE` 且还有下一个文件，就 `curFile++; curOffset = 0`（**读的时候不会扩展文件**）。然后 `FileRead(thisfile, buffer.data, sizeof(buffer.data), curOffset, WAIT_EVENT_BUFFILE_READ)` 把整页读进缓冲（`nbytes = rc`）。接着从缓冲 `memcpy` 出调用方要的字节数，`pos += nthistime`。全部读完还不够且 `exact` 就报错。

### 写一页

`BufFileWrite` 的循环以 `pos >= BLCKSZ` 为界：缓冲满了且 `dirty` 就 `BufFileDumpBuffer`；不脏就说明刚从读切到写（`curOffset += pos; pos = 0; nbytes = 0`）。然后按 `nthistime = min(BLCKSZ - pos, size)` 拷进缓冲、`dirty = true`、`pos += nthistime`、`nbytes = max(nbytes, pos)`。

`BufFileDumpBuffer` 是一个 `while (wpos < nbytes)` 循环：`curOffset >= MAX_PHYSICAL_FILESIZE` 时要 `extendBufFile` 直到 `numFiles` 够（写会新增文件），然后 `curFile++; curOffset = 0`。每次写 `bytestowrite = min(nbytes - wpos, MAX_PHYSICAL_FILESIZE - curOffset)`。写完一块后 `curOffset` 已经被推到缓冲末尾了，而用户的位置可能更小（脏缓冲里往回 seek 过），所以最后 `curOffset -= (nbytes - pos)`；若成了负数并跨了段，就 `curFile--`、`curOffset += MAX_PHYSICAL_FILESIZE`。

### 一次 `BufFileSeek`

先把 `whence` 换成 `(newFile, newOffset)`；`SEEK_CUR` 用 `curOffset + pos` 加成；`SEEK_END` 用 `FileSize(files[numFiles-1])`。然后处理负偏移（借前一段的 1GB 补）。若目标落在当前缓冲内：只改 `file->pos` 并返回，**不 flush**。否则先 `BufFileFlush`，再把 `newFile` 与 `newOffset` 规整到合法范围（恰好落在段尾就归到上一段；超过一段就往后折），最后设 `curFile` / `curOffset`，清空 `pos` / `nbytes`。### 一次跨段写的数据流

假设当前位置在某个 1GB 段的最后几百字节，要写的内容大于这个段剩下的空间。`BufFileWrite` 先把数据填进缓冲直到满，然后进入「倒缓冲」流程。倒的时候先看当前段的剩余空间够不够：不够就先把这一小截写完，剩下的一段段接着来 —— 每写满一个段，就把位置推进到下一个段，必要时新建一个段文件。直到这一整页缓冲写完，只要中间有一次「没什么可写」的返回到头，循环就结束了。

这里有个容易忽略的细节：倒完缓冲后，逻辑位置并不一定就是缓冲末尾。如果调用方在这之前往回 seek 过、并且没有让缓冲变脏，那么 `pos` 会比有效长度小。此时要把文件位置往回挪：挪完若跨过了段边界，还要把文件号退一格、偏移补上一个段的大小。代码里这段修正正是为此存在的。

### 一次 `BufFileAppend` 的效果

追加并不搬数据。它把源文件的物理文件数组接到目标数组后面，然后返回一个起始块号：从这一刻起，源文件里的数据在目标里从那个块号开始。由于目标原来末尾的段可能不太满，对不齐的地方会留出一段「空洞」，这段区域不会出现在源的内容里，但会被 `BufFileSize` 算进去 —— 所以追加完的大小，可能比两个原大小之和大一点。

## 边界与常见误解


- 以为 BufFile 的一段等于关系文件的 `RELSEG_SIZE`：不是。它按 1GB 固定切段，源码注释说明了这是为了能跨表空间分散。
- 以为 BufFile 能跨事务自动活着：默认不能；只有 `isInterXact` 为真（由 `BufFileCreateTemp(true)` 设）才会保留到事务结束后。
- 以为 `BufFileRead` 一定读满：它是最「松」的那个，允许短读；要读满请用 `BufFileReadExact`，它读不够就 `ereport(ERROR)`。
- 以为每次 `BufFileWrite` 都落盘：写到 `BLCKSZ` 才可能落地；想立刻落盘用 `BufFileFlush`。
- 以为 `seek` 后缓冲一定要丢掉：落在缓冲内的 seek 只改 `pos`，脏缓冲仍保持脏。
- 以为 `BufFileSize` 永远等于写进去的字节数：`BufFileAppend` 把源文件接在段对齐的边界上，中间可能留下空洞，`BufFileSize` 会把空洞算进去（注释也这么写了）。
- 以为 `BufFile` 的结构要自己释放：它是 `palloc` 的，事务/查询结束随内存上下文释放；底层文件由 `ResourceOwner` 收。
- 以为 BufFile 线程安全：它完全不是并发结构。并行查询里每个 worker 各持自己的 BufFile 句柄（打开的是同一个文件集成员）。
- 以为 `BufFileTruncateFileSet` 会重新加载缓冲：它只在三种情况下调整当前缓冲：截断点落在缓冲内、落在当前文件但更前、落在更早的文件；否则什么都不做。

## 关键取舍


BufFile 以单个逻辑流和固定大小缓冲减少虚拟文件层调用，同时将大文件拆段以绕过单文件大小限制并支持临时表空间分布。若直接使用单个普通文件，接口更简单但会受文件大小限制，且虚拟文件频繁打开关闭的成本更高；若改用关系存储，虽可获得数据库页与 WAL 管理，却会把可丢弃的中间结果引入不必要的事务存储路径。BufFile 牺牲通用随机访问和持久性，换取轻量临时 I/O。

- **一整页缓冲、段边界上分段**：把「一次读写」变成「一次整页 File 读写」；代价是单字节读也读整页。
- **固定 1GB 分段、与 RELSEG_SIZE 无关**：让大文件能分散到多个表空间；代价是项目里有两套段大小，读代码时容易混。
- **向 fd.c 借虚拟文件而不是自己开 fd**：描述符预算统一；代价是 fd 回收会带来额外 I/O，正是缓冲要尽量少碰 File 的原因。
- **三种来源共用一套结构**：匿名临时文件、文件集成员、跨事务文件；换来的是实现复用，代价是 `fileset` / `name` / `isInterXact` 这些字段在多数场景下为空，分支要在每处照顾。
- **结构随内存上下文、文件随资源所有者**：两条生命周期分开，任何一方出错都不会让另一边泄漏；代价是知道自己在哪个上下文里创建很重要（interXact 时尤其）。
- **`BufFileAppend` 只挪指针数组**：追加零拷贝，但会留下段对齐的空洞，`BufFileSize` 要把它们算进去。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/file/buffile.c` | `BufFileCreateTemp` | 创建由资源所有者管理的普通临时 BufFile |
| `src/backend/storage/file/buffile.c` | `BufFileCreateFileSet` | 创建可按 FileSet 名称发现的分段文件 |
| `src/backend/storage/file/buffile.c` | `BufFileOpenFileSet` | 探测并打开 FileSet 中既有段 |
| `src/backend/storage/file/buffile.c` | `BufFileDumpBuffer`、`BufFileLoadBuffer` | 在逻辑缓冲与物理段之间搬运数据 |
| `src/backend/storage/file/buffile.c` | `BufFileExportFileSet`、`BufFileClose` | 导出为只读及关闭回收 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/file/buffile.c` | `BufFileCreateTemp` | 创建一个匿名临时文件的 BufFile |
| `src/backend/storage/file/buffile.c` | `BufFileWrite` / `BufFileRead` | 缓冲读写主循环 |
| `src/backend/storage/file/buffile.c` | `BufFileLoadBuffer` | 读满一页缓冲，必要时换段 |
| `src/backend/storage/file/buffile.c` | `BufFileDumpBuffer` | 把整个缓冲写出，可能跨段并新增文件 |
| `src/backend/storage/file/buffile.c` | `BufFileSeek` / `BufFileSeekBlock` | 逻辑位置换算与定位 |
| `src/backend/storage/file/buffile.c` | `BufFileSize` / `BufFileAppend` | 逻辑大小与零拷贝追加 |
| `src/backend/storage/file/buffile.c` | `extendBufFile` | 新增一个物理段文件 |

## 参考


- [PostgreSQL 官方文档：临时文件与排序溢写（work_mem、temp_file_limit）](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-TEMP-FILE-LIMIT)
- [PostgreSQL 官方源码：BufFile 分段与 FileSet 实现](https://github.com/postgres/postgres/blob/master/src/backend/storage/file/buffile.c)

- [PostgreSQL 官方文档：临时文件与资源使用](https://www.postgresql.org/docs/current/runtime-config-resource.html)
- [PostgreSQL 官方文档：数据库物理存储](https://www.postgresql.org/docs/current/storage.html)
- [PostgreSQL 源码：buffile.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/file/buffile.c)
- [PostgreSQL 源码：buffile.h](https://github.com/postgres/postgres/blob/master/src/include/storage/buffile.h)

## 与主核 / AI 的关系


BufFile 是主核临时 I/O 的底层抽象之一；上层排序、哈希或并行执行组件决定数据语义与共享时序。解释文件存在不应推导出事务持久化，或推导出任意 worker 可读写。

BufFile 是「大文件按段拼接」的经典做法：段大小固定、位置是（段号, 段内偏移）的二元组、读写以整页为缓冲。它另一个可迁移的点是两套生命周期分离 —— 描述符随内存上下文回收，外部资源随资源所有者回收，代码里这两者都要盯。

