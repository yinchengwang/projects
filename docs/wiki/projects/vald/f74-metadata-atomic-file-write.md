---
project: vald
feature: metadata-atomic-file-write
title: "metadata 文件原子写：同目录临时文件写入与 Sync，改名后目录 Sync 失败仅警告"
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/internal/metadata/metadata.go
    symbols: [AgentMetadataFileName, Metadata, NGT, Faiss, Load, Store, tmpFileSuffix, syncDir]
  - path: pkg/agent/internal/metadata/metadata_test.go
    symbols: [TestLoad_nilDecode, TestStore_atomic]
  - path: internal/file/file.go
    symbols: [Open, ExistsWithDetail]
  - path: internal/encoding/json/json.go
    symbols: [Encode, Decode]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [needsBackup, saveIndex]
---

# metadata 文件原子写

## 先讲个场景

agent 保存索引时，除了写图与 KVS，还会写一份 `metadata.json`。这份文件不是索引的全部字节，也不是备份清单。它记录某代索引的计数、`is_invalid` 标志，以及 NGT 与 Faiss 的两个带类型的字段。写入过程进行到一半时若进程退出，下次加载不能把不完整的元数据当有效版本；而同一个进程还可能有下文读取这份文件、备份它或者更新它。

因此 `Store` 把新内容放在同目录的临时文件里，先刷数据、关闭，再改用正式名字。这样原文件不被直接截断，新内容提交给读路径时通常也已全部写完。理解步骤后还需看到例外：最终提交后还有一次目录同步，但它的错误只记警告；若在读取刚提交的文件时目录项没有持久下来，需要依赖文件系统如何保证，不能只看此函数返回了 nil。加载端也不会凭空信任文件：空、坏内容、不合结构的 JSON 会让调用者进入不同的恢复逻辑。

## 一句话职责

`metadata.Store(path, meta)` 通过同目录的临时文件序列化、同步、关闭并改名替换目标；`Load(path)` 检查文件大小、解码并排除 nil 语义。写入返回成功描述这条提交链的结果，目录同步和调用方的恢复仍须分边界理解。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f74-commit-machine" data-kind="step-machine" data-title="metadata 的提交顺序：旧正式文件、独立临时文件、Sync/Close/改名与末尾目录同步"></figure>

`Store` 的目标临时名由 `path + tmpFileSuffix` 得到，源码常量是 `.tmp`。创建时用 `O_WRONLY|O_CREATE|O_TRUNC`，意味着若同目录此前留有一个同名临时文件，本次会在临时文件上截断它，不是直接修改正式的 `metadata.json`。随后 `json.Encode(f, &meta)`。注意此处传给编码器的是指向元数据指针的地址，解码后的语义仍是保存的元数据结构，并不因此生成另一种公开结构。

返回错误时并不统一化成一种异常。打开临时文件失败时还没有可清理的新句柄；Encode 或 Sync 失败时函数通过延迟动作关闭本次仍持有的文件，然后尝试 `os.Remove(tmp)`，删除失败且不是 `fs.ErrNotExist` 就并入返回。调用 `f.Close()` 后，`f` 置为 nil，避免延迟块重复关闭。因此成功时清理段不删正式路径，临时名则经改名成为目标项；失败时尝试倒回的是临时内容，不通过写回旧 JSON 修复目标文件。

## 数据结构长什么样

`Metadata` 只有三个 JSON 字段：`ngt` 对应 `*NGT`，含 `index_count`；`faiss` 对应 `*Faiss`，也含 `index_count`；`is_invalid` 对应 `IsInvalid bool`。NGT 与 Faiss 的字段类型都是 `uint64`。两个指针可出现、也可缺省，有 `omitempty` 时结构发布可能省略空指针；加载后，一个能正常解析的 JSON 对象仍可能让某些字段为 nil 或 false，调用方不能只看解析成功就宣布索引有效。`AgentMetadataFileName` 是 `metadata.json`，备份和加载调用者据此定位；本页的 `Store` 与 `Load` 接受传入路径，不是自己再拼固定目录。

文件句柄 `f *os.File`、临时路径 `tmp` 与目标 `path` 在写的过程中各有角色。临时路径就是正式路径追加后缀，本函数未另建临时目录。因此所有临时与目标操作在同一父目录中可被当作名字替换；这跟索引整体采用另一个世代目录再切换目录不同。`syncDir(filepath.Dir(path))` 要单独打开父目录：先 `os.Open(dir)`，之后在 defer 中关闭，返回 `d.Sync()`；打开与关闭错误都通过该 helper 的返回值交给 `Store`，但 `Store` 对这个结果的处理仅是 Warn，不给调用方错误。

加载使用的 `ExistsWithDetail` 报告存在、文件信息与错误。`Load` 的 switch 先看 `!exists`，返回 `ErrMetadataFileNotFound`；存在而读取状态报错则返回原错误；若信息为空或文件大小零，则 `ErrMetadataFileEmpty`。前述分支的顺序使消失文件与其它读取错误必须分开理解。之后才以只读打开文件、调用 JSON Decoder。读取依赖文件当时呈现的内容，不通过日志名或修改时间猜字段。

### 检查项与恢复者保留的差别

一个值得记录的数据结构细节是 `IsInvalid` 不带 `omitempty` 标签。序列化时可以显式看见假或真，不能只因缺了这个键就把省略值理解成特定错误。两个后端的 IndexCount 是独立字段，NGT 与 Faiss 指针可分别存在；这不表示存储策略由一个程序统一设置它们。NGT 保存逻辑除了 `kvsLen`，还写入 `NGT: &NGT{IndexCount: kvsLen}` 且 `IsInvalid: false`，读取方由此判定是否应当备份。把此字段当作对所有图结构的通用校验器，会高估它的作用。

文件路径到索引计数属于两次不同读取。`Load` 每次调用都会读取当时呈现的内容；可用 `ExistsWithDetail` 先得到该路径的文件信息和存在性，再由打开的实际对象解码。调用者若还依赖文件身份和修改时间，需要留意另一次 stat 与本次读取之间可能发生重命名。测试 `TestStore_atomic` 的硬链接实验就是直观例子：路径虽已指向新内容，旧引用仍保留旧数据。目录的元数据与文件内容分别构成观察面，而本包只负责约一百五十行代码中的应用层读写约定。

## 怎么实现的

### 先确认数据完整、文件句柄已关闭

<figure class="wiki-viz" data-viz="vald-f74-encode-sequence" data-kind="sequence-diagram" data-title="正常写入的真实调用顺序：编码、Sync、Close、Rename，接着是 syncDir"></figure>

成功路径上，`json.Encode(f, &meta)` 先把本条值写到临时文件；故障时它可能已留下部分文本，但尚未执行后面的正式名字替换。接下来 `f.Sync()` 是显式调用，令文件数据刷新请求先返回；若不成功就进入失败处理。然后单独执行 `f.Close()`，不再依赖只放在最终 defer 的关闭，因为必须确认关闭已有结果，再去请求改名。

源码还有一个可辨别的顺序：关闭返回错误时 `f` 已被置 nil，但错误仍使函数在 defer 中执行；延迟关闭块此时不重复调 `Close`。错误清理用 `errors.Join` 保存主错误与辅助错误，并继续尝试删除临时项。若调用者拿到 err，需要把它看成一个可能是多原因组合的值；不能仅以最后记录的 Removal 错误替代原始 Encode、Sync 或 Rename 错误。若文件在读取过程中失败，返回路径也不是把所有情况都当成损坏，透明地区分底层错误与解码失败。这是函数两端的对应，而不是它们相互安排重试。

### 改名决定名字的切换，之后才同步目录

`os.Rename(tmp, path)` 成功后，目标路径的名称已绑定到这份新文件；`Store` 进入目录同步段。`syncDir` 的打开、同步与关闭之间也有资源操作，**它的失败不撤销已经完成的改名**。日志警告之后，Store 仍走到 `return nil`。因此这里不能写成“任何路径都要求 Sync、Close、Rename、SyncDir 全部成功才返回成功”，也不能把刚拿到的 nil 写成断电后目录变更一定持久。若调用方要判断目录同步失败，需要查看日志；本函数没有把该警告换成可返回错误。

对比直接原地改写：若在写一部分旧文件时崩溃，文件可能是被截空的，或长了半段新字节。这里旧内容不再作为目标临时写区，新的完整内容在换名前有单独名字。不过，提交前既存元数据文件与临时文件的操作仍需调用方不要自造同名竞争者。同一个临时名若被别的非本函数过程占用，也可能被当前打开方式改变；这些函数没有全局锁或每次唯一随机名。函数名称给出的是特定路径切换策略，并不将它扩大为多个 agent 共同写一个文件的协调协议。

### 同目录的目录树与多引用关系

<figure class="wiki-viz" data-viz="vald-f74-swap-tree" data-kind="tree-ops" data-title="目录中的名字替换：旧版本与新 inode，临时名怎样退出，打开者未必看到新内容"></figure>

用一个已有版本解释更容易：目录中原有 `metadata.json`，临时名另指新建文件。`O_TRUNC` 只开临时项，不会改旧正式项。新文件编码与刷写完成后，同目录 rename 使正式名从此指向新对象。若旧文件还有其他硬链接或已有打开的句柄，旧引用不会因为名字换成新对象就在原地获得新 JSON；这正是源码测试利用硬链接验证的现象。`TestStore_atomic` 在改名前保留了旧链接，写入后用 `Load` 分别读正式文件与链接，期望前者看到新 IndexCount、后者仍见之前的值。测试也比较了失败情况下不留下临时后缀的文件。

目录自己的元数据也需要效区别。名字与目录项的变动和文件内容向磁盘的写入并非同一上层步骤。`syncDir` 尝试为父目录发起同步，当前 Store 不以其失败阻断成功路径。文件系统、存储设备与系统缓存可能改变实际安全可见范围，本页描述请求序列而非为所有硬件保证断电后的状态。加载时遇到原目录内仅有临时文件而没有正式文件名，存在性检查面对的仍是它查询的路径，不会替调用者自动把 `.tmp` 当正式记录去解析。

### Load 的接受与拒绝

`Load` 不通过判断内容长度是否恰好是某个预计格式来决定；它先查存在和零大小。只有通过访问检查才只读打开并解码。如果 `json.Decode` 返回错误且不是 `io.EOF`，直接返回错误；若解码是 whitespace-only 或 `null` 后出现 EOF，或者返回的 `meta` 是 nil，它返回 `ErrMetadataFileEmpty`。这条 nil 守卫也有实际测试：`TestLoad_nilDecode` 使用内容 `null` 和仅空白的文件，要求得到空文件错误及 nil 指针。文件不存在、读访问失败、大小为零、解码得到 null 都不会返回可使用的元数据，但仍保留不同的错误结果；`ErrMetadataFileNotFound` 与 `ErrMetadataFileEmpty` 不能互相替换。调用方要按发生位置决定如何处理，不应只看最后没有得到对象便把全部故障当作同一种缺失。

存在文件非零不保证其有效：IS JSON 语法错误、类型不匹配、截断内容都可能带来解码错误。`Load` 在 close 失败时把错误加到命名返回 error 中，但若解码成功并且 close 也出错，延迟块会 join，随后到函数尾部 `return meta, nil` 会不会覆盖命名结果？应有现状而非凭一般规则断言：该函数使用命名 `err` 与显式 `return meta, nil`；显式 nil 写入返回值后，延迟修改可能不再改变最终 error。这是值得注意的源码语境，本页不对这种较少见的 Close 错误承诺已透传。解码失败的提前返回分支中命名 err 与附加 close 错误更可能一并保留。正文区分主要加载条件和关闭错误边界，不把它们统称所有 I/O 小错已可靠返回。

### 恢复调用者如何用它

`pkg/agent/core/ngt/service/ngt.go` 的 `needsBackup` 查看 `metadata.json`。若文件不存在、在已存在目录中发现 `metadata.json` 却无法读取，加载路径下有保护要求备份；源码注释认为损坏或空的元数据不应被后续重建直接删去。可读的元数据显示 `IsInvalid` 为真，或 NGT 非空且 `IndexCount > 0` 时，函数也返回需要备份。`IsInvalid` 是错误的语义标记，不是 `Load` 语法合法性的同义词：一个 JSON 写得合法但明确标为无效的索引，仍可能该走备份。一个 JSON 书写有效但没有索引计数、也未标记 invalid 的记录，不应只凭解析成功就视作可恢复的已保存索引。

保存时才调用 `Store` 的角色同样明确。`ngt.saveIndex` 先并发保存 KVS 与本体，两者都等待成功后，才把该次 `kvsLen` 写入 `is_invalid: false` 的新 metadata，然后才处理目录切换。它不靠 metadata 写入去落盘索引值，也不靠 metadata 成功就表示整个世代目录已经切换。当备份读取元数据并在两次 stat 检查之间发现内容/文件身份发生变化时，打包端会把它视为正被保存的索引并拒绝整份提交，相关防护另见 observer 链路。本页只说明 metadata 这一层的提交，不把同目录备份也画成原子。

## 一次操作里数据怎么变

假设目录中已有旧 metadata，NGT 的记录为计数四，第二次将写入计数五且 `is_invalid` 为 false。调用 Store 之前，内存中的 Metadata 只是一份 Go 指针，旧文件还是四。读路径当前回报的文件信息也还指向那代版本；临时文件不是服务配置或元数据内容，而是这一轮写入的内部中间材料。打开临时文件后，旧正式名仍可供读者读到四；Encode 可能写入五，但这半成品或已编码完的临时名还没有变成正式项。`Sync`、`Close` 之后才进入 `Rename`。若这串准备步骤失败，Store 不把该临时内容作为正式新版本返回，而是尝试清理；若此前读取者曾打开旧文件，它持有的路径解析和文件引用也需分别看，不是一换名便全体状态相同。

Rename 返回 nil 后，正式名字现在读取到五，Store 再去请求同步父目录。这时若目录 Sync 失败，内存中的正式条目已经换了，返回值仍是 nil；该目录同步是否能在日志中看到警告由运行环境决定。下一次 `Load` 读到什么还须看文件系统和后续操作，不能通过 Store 的 flag 或 duration 推算。例如原测试用正常本地文件检查旧硬链接仍为四，新路径为五；这比“写入一个布尔变量”更准确地体现了换名和重新加载。

读一个损坏文件时，大小非零也仍可能解码出错。这时 Load 返回 nil 元数据和错误，不会给调用方一个空的默认 Metadata 让其悄悄覆盖旧数据。全空白或 null 则被统一归成 `ErrMetadataFileEmpty`，普通解码错误按 err 返回。Save 调用者只在它自己的数据与元数据保存后继续切换目录；若该文件的保存失败，上层继续收到错误，而非 Store 在内部自动退回写旧版本。调用方在操作后应根据不同 error 决定恢复哪个对象，而不能只看磁盘上文件还存在。

## 关键取舍

- **有多个文件和同步请求，换取更新时的可读性。** 新内容先在独立临时文件完成，使旧名不因直接截断而在编码中途变空，多个独立读者不必天然看到半记录的更新。成本多一次写入和改名，且调用者应在退出前等待 store 返回。
- **常规持久性路径与目录同步失败的可观测性分开。** 先 Sync 内容，带目录 Sync 的结果只警告，保住了正式数据换名之后的本进程返回，但系统掉电对应的保证没那么强。代码注释与返回值均应照实写，不能因单有 `d.Sync()` 就把它描述成可靠的硬性 barrier。
- **临时文件名可预测、语义窄。** `.tmp` 不带 `.json`，便于不被当成元数据；不施加并发者之间的锁、不创建唯一暂存名。通常由一个负责该目录的写入者使用，需要更复杂竞争时应在外层协调。
- **解析成功不等于索引可恢复。** Load 返回的是内容与格式状态，是否 invalid 或计数满足恢复条件，由对应 agent 服务判断。把校验拆开能让加载端选择备份、跳过或恢复，不必在这个通用读写层硬编码算法。

## 边界与常见误解

- **“Store 的 O_TRUNC 会把原 metadata 先清空”不成立。** 清空来自打开 `path + ".tmp"` 的临时文件，旧正式名并未由 Store 打开写入。若此前留有同临时名的文件，它才被截断。
- **“Sync 文件已经证明目录同步成功”不成立。** 文件内容和后来的目录项持久性是分开的代码段。Store 对 `syncDir` 失败只 Warn，仍可返回 nil；这并非返回一个成功但会悄悄回退目录错误的伪保证。
- **“Load 看到非零大小就必然可读成有效索引”不成立。** 非零只是跳过 Empty 大小的检查，解码错误仍返回；解析成结构后也可能有 `IsInvalid` 或 nil 的 NGT/Faiss。空白的文本或 JSON `null` 也归到空错误。
- **“失败的临时文件会一直留着，或者一定能被删除”两种断言都过强。** 出错路径尝试删除并忽略 missing，但删除本身可能失败并被 Join 返回；成功时它经 Rename 成为目标，不留下普通同名的临时残留，调用者仍应检查返回状态。
- **“不存在与损坏走同一条 Load 错误分支”不成立。** 前者是 ErrMetadataFileNotFound，后者可来自检测、打开或 JSON 解码。观察附近恢复代码时，需分别配对：有的地方会据错误选择备份或回退，不是每处一律当成同一拒绝。
- **“同目录改名能保护当前已经打开的旧文件不被变化影响”不成立。** 如果把改名理解成重写所有现有引用，会误读测试。改名只改变目录中对应名字到对象的绑定，其他硬链接与句柄可继续引用旧版本。
- **“只要 Store 成功，索引、KVS 和图中记录已全部作为一个目录事务提交”不成立。** NGT 会在多个数据保存等待后再写 metadata，其后才转目录；本文件的提交不等于这些组件自动构成同一个事务。

## 源码落点

| 路径与符号 | 观察位置 |
| --- | --- |
| `pkg/agent/internal/metadata/metadata.go` 的 `Metadata`、`NGT`、`Faiss` | 元数据字段和各自 IndexCount |
| 同文件 `Store`、`syncDir`、`tmpFileSuffix` | 临时文件提交、错误清理和目录同步 |
| 同文件 `Load`、`AgentMetadataFileName` | 存在性、空值及 JSON 解码 |
| `internal/file/file.go` 的 `Open`、`ExistsWithDetail` | 文件访问与错误来源 |
| `internal/encoding/json/json.go` 的 `Encode`、`Decode` | JSON 流编解码入口 |
| `pkg/agent/core/ngt/service/ngt.go` 的 `needsBackup`、`saveIndex` | 何时备份坏元数据、保存顺序中的落点 |

## 参考

- [metadata 读写实现](https://github.com/vdaas/vald/blob/master/pkg/agent/internal/metadata/metadata.go)
- [metadata 专项测试](https://github.com/vdaas/vald/blob/master/pkg/agent/internal/metadata/metadata_test.go)
- [NGT 索引服务](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/service/ngt.go)
- [文件访问工具](https://github.com/vdaas/vald/blob/master/internal/file/file.go)

## 与主核 / AI 的关系

对任何把标志与计数发布给后续加载者或备份者的系统，元数据写入只保证它自己那个文件不轻易暴露半成品，不等于整个索引检查点、对象存储和数据库事务同时完成。若能把“先构造好内容，再切换可见名字，最后同步目录”的代码顺序列出来，就更容易检查掉电、并发读者、失败清理和观测缺口。训练任务的最后一笔元数据、索引版本号及恢复入口都可能采用这类结构；应用顺序与失败的可见性需要分别验收，不能把返回成功当作所有持久层都已有同等保证。