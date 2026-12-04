---
project: manticoresearch
feature: index-file-family
title: 索引文件族与格式版本契约
page_type: feature
schema_version: 1
refs:
  - path: src/indexfiles.h
    symbols: [IndexFileExt_t, ESphExt, IndexFiles_c, HasAllFiles, TryRename]
  - path: src/indexfiles.cpp
    symbols: [g_dIndexFilesExts, sphGetExts, HasAllFiles, UnlinkExisted, RemoveOutdatedFiles]
  - path: src/indexformat.h
    symbols: [BuildHeader_t, DictHeader_t, WriteHeader_t, CWordlist, CSphWordlistCheckpoint]
  - path: src/indexformat.cpp
    symbols: [IndexWriteHeader, CheckpointReader_c]
  - path: src/sphinxint.h
    symbols: [INDEX_FORMAT_VERSION]
---
## 一句话职责

一张表在磁盘上不是一个文件，而是十九个同前缀文件的协作体；本页讲这族扩展名各自的职责、最低版本门槛，以及整族文件如何原子地改名、回滚与清理。

## 机制是什么

**Manticore 的存储单元是「文件族」而不是「文件」。** 一个表名 `t` 落盘为 `t.sph`、`t.spa`、`t.spd` 一直到 `t.spknn` 这一批同前缀文件，任何一个单独拿走都不构成可用的表。这套契约被表驱动地写在 `src/indexfiles.cpp` 的 `g_dIndexFilesExts` 数组里，每项是一个 `IndexFileExt_t`：`m_eExt`（`ESphExt` 枚举）、`m_szExt`（字面扩展名）、`m_uMinVer`（最低格式版本）、`m_bOptional`（缺了不算坏）、`m_bCopy`（改名搬迁时是否需要跟着搬）、`m_szDesc`（一句人话描述）。

**十九项扩展名各自的分工**（读表得来，不是推测）：

- `.sph` 头部，`m_uMinVer=1`，必选 —— 从 v.72 起它是 **JSON**，不再是不透明的二进制块；
- `.spa` 定长属性值、`.spb` 变长属性（字符串 / JSON / MVA，最低 50）、`.spc` 列式存储（最低 61）；
- `.spi` 词典（wordlist）、`.spd` 文档列表（doclist）、`.spp` 关键字位置表（hitlist，最低 3）；
- `.spk` 删除列表（最低 10）、`.spe` 文档列表过滤用的跳表（最低 31）、`.spm` 死行位图（最低 4）；
- `.spt` docid 查找表（最低 53）、`.sphi` 二级索引的直方图（最低 53）、`.spds` 文档存储（最低 57）；
- `.spidx` 二级索引（最低 62）、`.spjidx` JSON 属性的二级索引（最低 66）、`.spknn` 向量索引（最低 65）；
- `.spl` 表锁、`.settings` 运行期设置 —— 这两项 `m_bCopy=false`，**改名时故意不搬**，因为锁文件跟着路径走、settings 是运行期状态不属于数据世代。

**版本门槛不是一个单调的全局开关，而是逐文件的下限。** `INDEX_FORMAT_VERSION` 常量在 `src/sphinxint.h` 取 74，注释写明是「v.72（float_vector_array）加上同步写出的 docid 查找」。但一个 v.60 的老表完全合法：`HasAllFiles` 对每个扩展名先比 `m_uMinVer`，版本不够就跳过检查，因此老表缺 `.spknn`、`.spjidx` 都算正常。**「能不能读」由格式版本决定，「该不该有」由最低版本决定**——两条判据分开，是同族多文件方案能兼容十年历史的原因。

**头部从二进制结构体换成 JSON，是一次可读性上的取舍。** `src/indexformat.h` 里 `BuildHeader_t` 继承 `CSphSourceStats` 与 `DictHeader_t`，把「统计量」「词典检查点」「docinfo 偏移」三类信息拼在一起；`WriteHeader_t` 则是「往头里写什么」的参数包：settings、schema、tokenizer、dict、field filter、字段平均长度、二级索引容器。真正落盘的函数是 `src/indexformat.cpp` 的 `IndexWriteHeader`，它在 `JsonEscapedBuilder::ObjectW()` 作用域里逐项写 `index_format_version`、`schema`、`index_settings`、`tokenizer_settings`、`dictionary_settings`、`dict_checkpoints_offset`、`docinfo`、`index_fields_lens` 等键。**关键细节是 `NamedValNonDefault`：默认值不落盘。** 这样头既能随版本加字段而不撑大文件，也避免了「老 reader 看到一个新增的默认值字段」这类兼容性噪声。

**词典检查点是这套文件族里唯一被「跨文件引用」的结构。** `CWordlist` 同时继承 `ISphWordlist`、`DictHeader_t` 和 `ISphWordlistSuggest`，持有 `m_dCheckpoints` 与整块映射的 `m_tBuf`；每个检查点是一个 `CSphWordlistCheckpoint`：一个联合体（要么是 `SphWordID_t`，要么是词字符串指针）加一个 `SphOffset_t` 的 wordlist 偏移。`src/indexformat.cpp` 的 `CheckpointReader_c` 就按 `2*sizeof(SphOffset_t)` 的固定 stride 直接从映射内存里读条目，**不做反序列化、不拷贝**——所以检查点数量再大，打开索引的成本也只跟映射大小有关。

## 怎么实现的

**第一步，扩展名表是「能力声明」而非「实现」。** `src/indexfiles.cpp` 的 `g_dIndexFilesExts` 只有数据、没有逻辑；`sphGetExts()` 把它逐项复制成 `CSphVector<IndexFileExt_t>` 交出去，`sphGetExt( ESphExt )` 则做边界检查后返回字面扩展名。**所有需要「知道有哪些文件」的代码都从这两处取，不允许自己拼 `".spd"`。**

**第二步，`IndexFiles_c` 把整族操作收成一个门面。** 构造函数接受 base 路径、表名与格式版本（默认 `INDEX_FORMAT_VERSION`），`FullPath` 负责拼 `base + suffix + ext`，`MakePath` 只拼后缀。改名体系有三层粒度：`TryRename( sFrom, sTo )` 是跨 base 的整族搬迁，`TryRenameSuffix` 是在同一 base 上换后缀（例如 `.new` → 空），`TryRenameBase` 是换 base 但保持后缀。三者共用同一个「记录成功项 → 失败则逆序补偿」骨架，差异只在拼路径的方式。

**第三步，`HasAllFiles` 与 `Unlink` 共用同一份过滤条件。** 两者都遍历 `g_dIndexFilesExts`，都先跳 `m_uVersion<dExt.m_uMinVer` 与 `dExt.m_bOptional`；差别是 `HasAllFiles` 用 `sphIsReadable` 探测，`Unlink` 直接 `::unlink` 且只在**必选文件删失败**时告警。**「可选」在这里是一个真实的语义：缺了不报错、删不掉也不报错。**

**第四步，`TryRename` 的补偿逻辑值得单看。** 第一轮循环对每个 `m_bCopy=true` 且版本够的扩展名做 `sph::rename`；任一**非可选**文件失败就 `break` 并置 `bAllOk=false`。补偿阶段再遍历一次同样条件，但对已成功项反向 `sph::rename( to, from )`；如果连反向改名都失败，说明目录已经被写坏，此时把 `m_bFatal=true`——`FatalMsg` 会把它渲染成一句可读的致命错误，由上层决定是否终止进程。**注意 Windows 分支会先 `::unlink` 目标文件**，因为 Win32 的 rename 不覆盖已存在文件。

**第五步，产物清理走集合差。** `RemoveOutdatedFiles` 先用 `Uniq()` 去掉重复旧名，再把新文件集合塞进 `sph::StringSet`，逐项判断「旧名不在新集合里」才删。**这个方向很重要**：它是「以新集合为准淘汰旧文件」，而不是「按时间戳猜哪些过期」，因此不会因为时钟漂移误删刚生成的文件。

**第六步，头部写出是一个纯粹的 JSON 组装过程。** `IndexWriteHeader` 的结构很直白：`auto _ = sJson.ObjectW();` 开对象，随后按固定顺序写 `meta_created_time_utc`、`index_format_version`、`total_documents`、`total_bytes`、`schema`、`index_settings`、`tokenizer_settings`、`dictionary_settings`、五个词典/infix 偏移、三个 docinfo 偏移，再按需写 `field_filter_settings` 与 `index_fields_lens`。`index_fields_lens` 只在 `m_pSettings->m_bIndexFieldLens` 为真时出现，写的是 `m_pFieldLens[i]` 逐字段平均长度——**这是 BM25 之类打分需要的统计量，属于「可选但一旦有就永久保留」的一类键。**

**第七步，词典侧把检查点当只读映射。** `CWordlist::Preread` 把词典文件整块映射进 `m_tBuf`，`m_dCheckpoints` 是一份 `CSphFixedVector<CSphWordlistCheckpoint>`。`CheckpointReader_c::ReadEntry` 用 `sphUnalignedRead` 从字节流读两个 `SphOffset_t`，`MappedCheckpoint_fn` 则把「下标 × stride + 基址」变成指针访问。**这里没有任何内存分配**，所以 `FindCheckpointCrc` / `FindCheckpointWrd` 可以在查询热路径上被反复调用而不产生抖动。

## 关键取舍

**源码事实：** `src/indexfiles.cpp` 的 `g_dIndexFilesExts` 是 `SPH_EXT_TOTAL` 个 `IndexFileExt_t` 的静态数组，19 项都写了显式的最低版本号：`.spb` 50、`.spc` 61、`.spk` 10、`.spe` 31、`.spm` 4、`.spt` 53、`.sphi` 53、`.spds` 57、`.spidx` 62、`.spjidx` 66、`.spknn` 65；`.spl` 与 `.settings` 的 `m_bCopy` 是 `false`。`HasAllFiles` 的循环体第一句就是 `if ( m_uVersion<dExt.m_uMinVer || dExt.m_bOptional ) continue;`。`TryRename` 用一个 `bool bRenamed[SPH_EXT_TOTAL]` 记录每一步成功，全部改完后若有失败，就倒着用 `sph::rename` 把已改的搬回去，搬不回来才把 `m_bFatal` 置真。`RemoveOutdatedFiles` 先 `dOldFiles.Uniq()`，再构造 `sph::StringSet hNewFiles ( dNewFiles )`，只对不在新集合里的旧文件调 `::unlink`。`src/indexformat.cpp` 的 `IndexWriteHeader` 通篇使用 `NamedValNonDefault`，`index_format_version` 用的是三元表达式 `tBuildHeader.m_uFormatVersion ? ... : INDEX_FORMAT_VERSION`。`src/sphinxint.h` 里 `INDEX_FORMAT_VERSION = 74`。

**架构推论：** 「逐文件最低版本」让格式演进可以**按文件独立**发生：新增 `.spknn` 不影响任何老表的可读性，删掉 `.spb` 也不必全网统一版本。代价是**「一个表是否完整」这件事没有单点答案**，必须拿版本号去套表，任何绕过 `HasAllFiles` 的自造检查都会漏判。

**架构推论：** 「改名失败要能回滚」说明作者把这族文件当成一个**伪原子单元**——文件系统没法一次原子改十九个名字，就用「记录 + 逆序补偿」在应用层模拟。这比加一个清单文件更省 I/O，但也意味着**进程在改名中途崩掉会留下半新半旧的状态**，只能靠启动时的 `.new` / `.old` 后缀探测来修。

**架构推论：** 「默认值不落盘」让 JSON 头天然抗漂移：加字段不会让老 binlog/老表变胖，也不会让 hash 类校验把「缺省」误判成「不同」。代价是**读端必须与写端共享同一套默认值**，一旦某天改了默认值，老文件会被按新默认解释。

**架构推论：** 检查点直接从 mmap 读而不反序列化，是把「打开成本」压到接近零的关键；但它要求检查点条目**定长且字节序固定**，因此这个结构再也改不动了——只能靠 `m_uMinVer` 拦住更老的版本。

**而有一处主核明显更强：「文件族的一致性由一个权威目录统一裁决」。** 主核 `engine/db/src/catalog/catalog.c` + `catalog_load.c` + `catalog_write.c` 维护一份带 CRC 的 catalog 记录，每个表/索引的文件集合与状态都登记在里面，`catalog_index_corrupt` 这类场景有专门测试；Manticore 的一致性只能从「目录里这一批文件在不在」反推，**没有一处可以查询『这张表当前属于第几代、由哪些文件精确构成』的地方**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/indexfiles.h` | `IndexFileExt_t` | 单个扩展名的元数据（最低版本、可选性、是否随迁） |
| `src/indexfiles.h` | `ESphExt` | 十九种扩展名的枚举，`SPH_EXT_TOTAL` 收尾 |
| `src/indexfiles.h` | `IndexFiles_c` | 整族文件的改名 / 回滚 / 清理门面 |
| `src/indexfiles.cpp` | `g_dIndexFilesExts` | 扩展名表本体，版本门槛的唯一事实源 |
| `src/indexfiles.cpp` | `HasAllFiles` | 按版本筛必选扩展名并逐个探可读性 |
| `src/indexfiles.cpp` | `RemoveOutdatedFiles` | 用新文件集合减去旧集合，删掉过期文件 |
| `src/indexformat.h` | `BuildHeader_t` | 构建期统计与词典检查点偏移的聚合体 |
| `src/indexformat.h` | `DictHeader_t` | 检查点个数 / 偏移 / infix 元信息 |
| `src/indexformat.h` | `WriteHeader_t` | 写头所需的 schema、settings、tokenizer、dict |
| `src/indexformat.h` | `CWordlist` | 词典检查点容器 + 映射缓冲 |
| `src/indexformat.h` | `CSphWordlistCheckpoint` | 一个检查点：词 ID 或词指针 + wordlist 偏移 |
| `src/indexformat.cpp` | `IndexWriteHeader` | 把 JSON 头写出来，默认值省略 |
| `src/indexformat.cpp` | `CheckpointReader_c` | 从映射内存按固定 stride 读检查点 |
| `src/sphinxint.h` | `INDEX_FORMAT_VERSION` | 全局格式版本常量，当前 74 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方文档：索引与存储](https://manual.manticoresearch.com/Creating_a_table/Local_tables/Plain_and_real-time_table_settings)
- [Manticore 官方文档：备份与恢复](https://manual.manticoresearch.com/Backup_and_restore/Backup_and_restore)
- [Sphinx 2.x 索引格式说明](https://www.sphinxsearch.com/docs/current.html)

## 与主核 / AI 的关系

Manticore 的「文件族 + 逐文件版本」与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）的「catalog + 页式存储」是两种不同的**所有权组织方式**。

**其一，元数据归属。** Manticore 把「有哪些文件」编码成一个编译期数组，运行期靠文件名前缀 + 扩展名探测；主核的 `catalog/catalog.c` 与 `catalog_write.c` 把表、索引、列定义写进带 CRC 的 catalog 页，`catalog_load.c` 在启动时整份校验。**前者是「约定即模式」，后者是「模式即数据」**。

**其二，原子性级别。** Manticore 的 `TryRename` 用「正序改 + 逆序回滚」逼近原子改名，真正的原子单位是单个 `rename(2)`；主核的 `wal/wal.c` 与 `wal/wal_hdr.c` 让「一次目录变更」成为一条可重放的 WAL 记录，`wal/recovery.c` 按 LSN 重放。**前者的原子性上限是文件系统，后者的原子性由日志保证**。

**其三，版本演进。** Manticore 给每个扩展名单独标最低版本（4 到 66 不等），老表缺新文件是合法状态；主核的 catalog 有显式版本号并在 `catalog_load.c` 里做不兼容拒绝，**要么整份读得懂，要么明确报错**。Manticore 的做法更宽容，但「半新半旧」的组合面随之变大。

**其四，大对象。** Manticore 把变长属性放在 `.spb`、文档原文放在 `.spds`、向量索引放在 `.spknn`，各自独立文件独立版本；主核的 `storage/pager.c` + `storage/page.c` 用统一页池管所有内容，大字段走 `modalities/blob/blob.c` 的独立分配器。**前者按用途分文件，后者按页统一管理**。

**其五，删除标记。** Manticore 有专门的 `.spk` kill list 与 `.spm` 死行位图，是**独立的删除状态文件**；主核用 `txn/mvcc.c` 的 `xmin/xmax` 在元组头里就地表达删除，再由 `txn/vacuum.c` 回收。**前者把删除外置，后者把删除内联**。

**而有一处主核明显更强：「表的结构、状态与来源可查询」。** 主核能回答「这张表有几个索引、各自是否有效、用了哪个 access method、上次 checkpoint 的 LSN 是多少」，因为 catalog 与 `spi/registry.c` 把这些都登记成一等公民；Manticore 的对应信息散在 `.sph` JSON 头（只描述数据，不描述状态）、`ServedDesc_t`（只描述运行期serve 状态）与日志里，**没有一个把「物理文件集合」和「逻辑表状态」对齐的视图**。

**对 agent 工程的 5 条启示：**

1. **多文件产物要有显式的「族」定义。** agent 一次任务产出的中间文件、结果文件、日志要声明成一组，并用一张表（而不是散落在各处的字符串拼接）描述每个成员的角色与可选性。
2. **原子性要写清上限。** 如果只能在应用层用「正序执行 + 逆序补偿」模拟原子，就必须像 `TryRename` 一样把补偿逻辑写在同一处，并接受「崩在中途要修」这个前提，别假装它原子。
3. **版本判据要拆成两条。** 「读得懂」（格式版本）与「该不该有」（最低版本）分开，老产物才不会因为新字段被判坏。
4. **默认值不落盘是廉价的向前兼容。** 序列化 agent 状态时省略默认值，能显著降低 schema 演进成本——前提是读写两端共享同一套默认值定义。
5. **产物清理要按集合差算。** `RemoveOutdatedFiles` 的「新集合减去旧集合」比「按时间戳猜」可靠得多；agent 的临时目录清理也该走这个形状。
