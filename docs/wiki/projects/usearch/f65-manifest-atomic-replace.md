---
project: usearch
feature: manifest-atomic-replace
title: 清单的原子替换：写满一份新文件，再用一次改名换名
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/blocking_files.hpp
    symbols: [replace_file_durably_, replace_file_durably, rename_file, sync_directory]
  - path: include/usearch/utilities/safegraphs_format.hpp
    symbols: [safegraphs_write_manifest, safegraphs_manifest_lock_t, safegraphs_manifest_document_, safegraphs_read_manifest, safegraphs_names_open_file_, safegraphs_lock_manifest_]
  - path: include/usearch/dense/nvme_indexes.hpp
    symbols: [replace_parts, writer_t, load_]
---

# 清单的原子替换：写满一份新文件，再用一次改名换名

## 先讲个场景

分布式保存分几路写完几个部件文件后，最后要做一件小事：在清单里登记这些文件各有多少字节、多少节点、叫什么名字。这件事没法把旧清单就地打开、改几个字节再写回去。假设写到一半机器断电，或者半途读了这份清单，结果可能是 JSON 截成半截，也可能新部件在清单里露了头而旧部件已经被删掉，恢复时两个版本都打不开。清单本身极小，却是决定“哪几个文件组成一份完整检查点”的唯一入口，丢半份就等于丢全部。

这套文件系统接口给出的办法很朴素，也很可靠：不改旧文件，在同一个目录里写一份完整的临时文件，确保它已落盘，最后一次改名覆盖正式名字，再让目录也落盘。也正因为这份纪律，读写清单的各条路径需要各自分清楚的保证也不同：崩溃一致性由改名顺序给出，多个写者之间由一把随文件行走的顾问锁隔开，读者侧只拿到一个完整的旧文件或一个完整的新文件。这一页对着 `safegraphs_format.hpp` 和 `blocking_files.hpp` 的源码，把这三种保证分别落到具体函数上。

## 一句话职责

`replace_file_durably` 把任意字节视图安全地替换到目标路径：同目录写 `.tmp`、写满、刷新、关闭，改名覆盖，再同步父目录；`safegraphs_write_manifest` 把由 `safegraphs_manifest_document_` 生成的清单 JSON 交给这条路径；`safegraphs_manifest_lock_t` 给加载器增加一个写者互斥的清单锁，并在替换时把锁从旧文件带到新的 `.tmp` 文件上。读者侧 `safegraphs_read_manifest` 与 `mapped_file_t::read` 不取锁，只依赖改名替换的原子性。

## 机制是什么

### 为什么不能原地写

原地改清单意味着一个系统调用序列里分多次更新同一个文件；崩溃可能落在任何一次之间，文件便只包含新条目的前半段。偏移写的 `write_native_file` 能报告短写和磁盘满，但报告之前写到页缓存的部分已经取代了旧内容。清单要抵抗的是“进程突然不在了”，所以它必须避免让合法路径上出现写到一半的正式名字。

### 替身与改名

`replace_file_durably` 在目标路径后接 `.tmp`，在父目录里建一个同名的暂存文件，写完整 JSON，刷新这个文件的内容与元数据，把它关闭，再用改名把暂存名换到正式名，最后刷新目录让这条名字变更也能在崩溃后存活。改名要么还叫旧名字，要么已经指向完整的新文件，没有第三种。目录刷新就是持久化的最后一步；没有它，文件已经改名但崩溃后目录项可能回到旧状态。

### 三种保证各管一段

容易混在一起的是三件事：第一，崩溃原子性只管“名字指向的字节完整”，由上面那套暂存加改名提供。第二，多写者互斥由 `safegraphs_manifest_lock_t` 提供，只有打开为可写的加载索引会取这个锁；它不阻止读者，只让第二个写者拿不到。第三，读者拿到某个文件句柄后，句柄所指向的旧文件内容不会随改名变化。要分清哪条来自哪里。

## 数据结构长什么样

清单是一份 JSON 文档。`safegraphs_manifest_document_` 生成一个对象，根下一个 `files` 数组，每个元素有三个数字字段 `path`、`bytes`、`nodes`，分别是部件文件名、字节数和节点数；若调用者传了自定义字段，根下还多一个 `__metadata__` 对象。读侧 `safegraphs_read_manifest` 打开映射，用 `yyjson` 解析根对象，取 `files` 数组，读第一个部件的相对路径找到其头文件，再用头部推出度量方式、值类型、连通度等元数据。清单本身不放索引几何信息：每个部件自己的头已经说全了。

`replace_file_durably_` 的操作数只有三个路径和一段字节：正式名 `target`、暂存名 `staged`、父目录 `directory`。它们由外层 `replace_file_durably` 从调用者传入的一次性偏移量上切出三个 C 字符串，中间不涉及任何额外对象，都是分配器给的一块缓冲区。`rename_file` 是唯一把字节从暂存名转到正式名的地方；之前之后的所有写入都不碰正式名。

锁对象 `safegraphs_manifest_lock_t` 只持有一样东西：一个 `seekable_file_t file`。它不是进程级互斥量，而是对一个具体文件的顾问锁。Windows 上用 `LockFileEx` 对一个远超过任何清单长度的字节偏移加建独占不阻塞的锁，这样锁的位置永远不在清单要读的范围内；Unix 上用 `flock(LOCK_EX | LOCK_NB)`。`safegraphs_names_open_file_` 是锁对象配套的判定函数：Windows 比较卷序列号与文件索引，Unix 比较设备号和 inode。它们都只回答一个问题：“我现在持有的这个文件，是不是仍然是你给的这个路径当前指向的那一个”。

## 怎么实现的

### 写入之前：挑一个不会遮挡目标的草稿名

`replace_file_durably_` 一开始调用 `names_regular_file_or_nothing_` 检查目标：如果路径指向目录、设备或任何不是普通文件且不是“不存在”的东西，立刻返回 `invalid_argument_k`。这一步也间接检查了目标路径背后不是块设备，因为设备节点不会当普通文件处理。为什么不允许目标是设备：原子的改名是基于文件系统对目录项的替换，裸块设备没有目录项可换，更没有同目录临时文件这一说。这条限制同样出现在 `safegraphs_write_manifest` 里，它两次检查路径地址：清单不能是设备或设备上的一个区间，`parse_file_address` 解析出的基址或上界必须为零。

暂存名固定为“目标路径加后缀”，父目录为空路径时取 `.`，分隔符在 Windows 上同时认正斜杠与反斜杠。源码用的是“同级兄弟文件”，不是系统临时目录：改名只在同一个文件系统里是原子操作，跨卷改名会退化成复制，而复制会打破整个前提。目标路径本身可能很长，它们都在一次按目录多分出来的分配里拼好，然后交给真正的写入函数。

### 写满、刷新、关闭：三层错误都要报

打开 `.tmp` 用 `truncate_read_write_k`，即以“存在则清空、不存在则创建”的方式打开，缓冲写。这样即便上次残留了同名暂存文件也不会被当成有效内容。写入用 `write_native_file` 从偏移零发整段 JSON，实际写入量不等于字节数就视为 `io_k`。只有写满才继续刷新；刷新用 `flush_native_file`，它在 Windows 上是 `FlushFileBuffers`，Linux 上是 `fdatasync`，在 Apple 上是先把 `F_FULLFSYNC` 交给驱动缓存屏障、不支持再退回 `fsync`。最后一律关闭文件句柄，关闭本身也可能报告错误，三条中任一条失败都直接走到清理分支。这样“返回成功”必须意味着写入、刷新、关闭全部成功。

### 改名：两种平台的替换语义不同

Windows 上改名是 `MoveFileExA` 加上 `MOVEFILE_REPLACE_EXISTING` 和 `MOVEFILE_WRITE_THROUGH`；这两个标志一起让它成为替换操作并让系统尽量写通。Unix 上是 `std::rename`，同一个文件系统内的改名由文件系统自身保证要么旧名保持、要么新名可见。调用 `rename_file` 之前已经关闭暂存文件、刷新了内容，因此改名成功后即便立即断电，磁盘上至少有一个完整的名字和它对应的完整内容。这里没有交换两个已有文件的接口用在目标替换上；旧名字下面原来的文件在改名时从目录项上消失，只是仍然保持打开它的读者手里的那句柄还能读到旧内容。

### 清理分支与同步父目录

如果写入、刷新、关闭或改名任一步失败，外层会尝试 `std::remove(staged)`，再返回第一个失败状态。处于失败状态时，清理是否成功不影响返回值。若改名之后失败，也就是只有 `sync_directory` 会走到这一步，那么暂存文件已经变成正式文件；此时不能删除它，因为目标路径指向的是完整的新清单。目录同步在 Windows 上需要用 `FILE_FLAG_BACKUP_SEMANTICS` 打开父目录并刷句柄，在 Unix 上打开带 `O_DIRECTORY` 的目录并用完整 `fsync`（Mac 上用刷缓存屏障的 `flush_native_file`），然后关闭目录。改名成功、目录刷失败，函数返回错误，但新清单已经就位；这是源码注释里明确记录的。

### 清单写入入口的前置检查

`safegraphs_write_manifest` 是清单对外的写入入口，它先把 JSON 交给一个回调；回调里解析传入的路径地址，若路径为空、指向设备或解析出的位置、基址、上界任一项不为零，返回 `invalid_argument_k`，不产生任何改名。通过后调用 `replace_file_durably`。这一步几乎不会在普通路径上触发，但它确保原子替换只用于有父目录、有兄弟文件的普通路径，不能被误用于“设备上某个偏移的清单”。另一个重载 `safegraphs_write_manifest(bytes_span_t buffer, ...)` 是往内存缓冲区写内嵌清单，与这里的文件替换不相干：内嵌清单只复制 JSON、后面补零、不经过改名。

### 带锁替换：锁从旧文件带到新文件

`safegraphs_manifest_lock_t::replace` 的实现与无锁替换并行存在，细节有两层。打开锁的 `open` 先按只读打开路径对应的文件，再尝试加锁；若加锁失败则返回 `contended_k`，因为这是不等待的锁。加锁之后要检查“刚锁住的文件仍然是路径当前所指的文件”，若在这两步之间路径已被别的写者换了替身，就换一个循环重来。Unlock 不是显式调用，而是这个文件对象析构时句柄关闭，锁随打开文件结束。

带锁替换先把 `.tmp` 文件单独创建出来，在写入之前就对它加锁，然后写入 JSON、刷新、改名；改名成功后旧文件与新的暂存文件对象互换，旧文件在作用域结束时关闭并释放其锁，锁此时已经骑在新文件上。这样任意时刻路径所指的清单都有一把锁持在某个写者手里，后来者用 `open` 会读到 `contended_k`。如果别的进程恰好锁住了同一个 `.tmp`，替换在写内容之前返回 `contended_k`，并没有挪动正式文件。

### 已加载索引怎样把锁的生命周期管起来

`nvme_indexes` 的 `load_` 先取锁再建视图。`writer_t` 保存清单路径、锁、每个已写入部件条目、被替换下来待释放的旧部件以及两个状态字：一个奇偶翻转的 `epoch`，一个表示细化或重分片正在持有的 `rewriting`。`replace_parts` 和 `replace_part` 的步骤相同：验证部件头与已有索引几何一致、准备所有可能失败的分配、调用 `writer.lock.replace`，之后才开始改内存里的部件表，并打开 `epoch` 的奇数窗口，让与替换重叠的读者重新读一次。锁被外部抢掉而返回 `contended_k` 时，他们把这个锁对象清空，从此不再参与替换。对读者而言这层协调不是靠给清单加锁实现的，而是靠加载索引自己检查 epoch 的奇偶性。

### 读侧做了什么、没做什么

`safegraphs_read_manifest` 与 `safegraphs_catalog` 不接触 `safegraphs_manifest_lock_t`。它们用 `mapped_file_t::read` 打开清单映射，整段解析 `files`，关闭映射并释放句柄。这个对象的生命周期只覆盖解析函数本身，因此在实际实现里它们拿到的是一份完整的映射文件；映射创建后，底层的文件对象已经由映射拥有，即便名字被替换，映射内容仍是旧文件的内容。这比“读者共享同一句柄”更强：读与改名只按时间先后起作用，不会看到半份 JSON。代价是映射本身不跨多次目录切换保留版本，每次调用读的是当时路径指向的那一版。

## 一次操作里数据怎么变

准备阶段，目标路径指向一份旧的完整清单，同目录里没有目标对应的 `.tmp`。先建 `.tmp` 并写入新 JSON，此刻目录里有旧清单与临时文件两套内容并存，但正式名字仍然只指向旧的那份。接着刷新并关闭 `.tmp`，临时文件的字节已经落盘，旧清单仍然完整可用，任何读正式名字的调用看到的还是旧版本。最后一步是改名：在这一瞬间，正式名字改指新文件，旧的目录项消失；随后同步父目录。成功后目录里只剩一份正式清单和它对应的字节。读方在这之前读到的句柄所指向的旧文件即使已经没有名字，只要打开它的句柄、映射还在，也依然能读到旧的完整内容；新打开的读方则读到完整的新清单。

如果中途失败，失败点决定了留下什么。写入、刷新、关闭或改名本身失败，则删除暂存文件，目录回到只有旧清单的状态，函数返回失败，调用者不能用任何东西换掉原来那份。改名成功但父目录同步失败，则新清单已经在正式名字上，旧的彻底离开目录，函数仍返回失败；此时调用者知道“不确定目录项是否已经持久”，而不应假定可以回滚到旧文件。带锁路径还要叠加一层：在替换过程中锁先随旧文件存在，改名的瞬间在名字上仍能看见一把锁，之后旧文件关闭，锁从新文件上继续生效；若此前已有另一个写者持有清单锁，这次替换根本不会走到写入阶段。

## 关键取舍

| 选择 | 好处 | 代价 |
|---|---|---|
| 写同级 `.tmp` 改名 | 改名只在同一个文件系统内原子 | 暂存文件与目标必须同目录，需要空间放两份；目标必须是普通文件 |
| 改名后再同步目录 | 崩溃后不留半改名的目录项 | 多一次目录打开与同步；再失败也无法退回旧版本 |
| 读者不加锁，靠改名与句柄 | 读者不受写者阻塞 | 读到的是某一版完整清单；跨多份文件的整体切换不在此保证内 |
| 锁只放给写者，并在改名前提前锁暂存 | 覆盖改名前后所有时刻，不阻塞读者 | 进程崩溃后锁随之释放、但临时文件可能留着；锁不跨进程提供公平性 |
| 清单只列文件与统计，字段从部件头读取 | 每份部件自身完整可读，清单短小稳定 | 读清单时要顺带读第一个部件头，才能推出完整元数据 |

这套做法把“内容完整性”和“名字可见性”分成两步：增量字节写入在暂存文件里完成，读者看不到中间状态；正式名字由一次改名翻转，指向的一定是已写完的那一代。它不是两阶段提交，也从不试图让多个文件作为一个整体切换。

## 边界与常见误解

- **原子替换等于整次保存事务。** 不是。它只保证清单这个文件在任一次打开时完整地是旧或新；部件文件是否都已先写好、旧部件是否还留着、换名后调用者的内存状态如何更新，要靠上层安排。
- **返回失败就一定什么都没改。** 若失败发生在父目录同步，新清单已经占据正式名字，函数如实返回错误，但旧文件已经不再被名字指向。这是源码注释明说的情形；调用者需要区分“替换没发生”和“已发生但持久性未确认”。
- **原子替换就是原地覆盖写。** 实现从不往正式文件写入任何字节，开始写的是 `.tmp`。原地覆盖必然有半写窗口，这也是清单不能那样写的原因。
- **读者与写者之间靠共享一把清单锁。** `safegraphs_manifest_lock_t` 只有写者会取，读清单不取锁；并发读者的安全来自每次读都对应一个完整版本，而非等待写者。
- **改名在任意两个路径之间都原子。** 名称的暂存必须与正式文件同目录，靠的是同一文件系统改名原子性。目标是目录、设备或带有基址的地址时直接被拒绝，不会偷偷退化成别的方式。

## 源码落点

| 源码路径 | 符号 | 对应职责 |
|---|---|---|
| `include/usearch/utilities/blocking_files.hpp` | `replace_file_durably_` / `replace_file_durably` | 暂存、写满、刷新、改名、目录同步 |
| `include/usearch/utilities/blocking_files.hpp` | `rename_file` / `sync_directory` | 平台相关的改名与目录持久化 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_write_manifest` / `safegraphs_manifest_document_` | 生成清单 JSON 并通过原子替换落盘 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_manifest_lock_t` / `safegraphs_names_open_file_` | 写者锁、带锁替换与身份校验 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_read_manifest` / `safegraphs_catalog` | 不加锁的读侧：映射解析 |
| `include/usearch/dense/nvme_indexes.hpp` | `load_` / `replace_parts` / `writer_t` | 加载器如何持有锁并用它发布替换 |

## 参考

- [USearch](https://github.com/unum-cloud/usearch)：`utilities/blocking_files.hpp` 的 `replace_file_durably`；`utilities/safegraphs_format.hpp` 的清单与锁；`dense/nvme_indexes.hpp` 的写者状态。
- 关联页：[f64 blocking_files](f64-blocking-files.md) 的阻塞读写原语，[f57 save_commit_point](f57-save-commit-point.md) 讲保存时清单如何成为提交点。
- [flock 手册](https://man7.org/linux/man-pages/man2/flock.2.html)、[MoveFileExA 文档](https://learn.microsoft.com/windows/win32/api/winbase/nf-winbase-movefileexa)：锁与改名的平台语义背景。

## 与主核 / AI 的关系

重建一个向量库往往从读清单开始：它决定了要打开哪几份部件、每份多大。如果清单可能在崩溃时只剩半份，重启后的库要么无法解析、要么在错误的大小上做校验而误判部件损坏。写满再改名的做法让崩溃后只有两份完整状态中的一种，重建程序便能确定该读哪一组部件。清单的替换保护说清单这一份文件，已被替换的旧部件和写入中断留下的 `.tmp` 文件由另外的清理逻辑处理；持久化、可恢复与多写者互斥是三个分别可验证的承诺。
