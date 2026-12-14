---
project: manticoresearch
feature: uuid-docid-primary-key
title: 文档 ID 与 UUID 主键的解析：整数 DocID 与 UUID 字符串写入前统一成内部键
page_type: feature
schema_version: 2
refs:
  - path: src/uuid_docid.h
    symbols: [UuidDocidKey_t, UuidDocidKeyHash_fn, sphGetUuidDocidKey, UuidDocidRegistry_i, UuidDocidLease_c, CreateUuidDocidRegistry]
  - path: src/uuid_docid.cpp
    symbols: [sphGetUuidDocidKey, UuidDocidRegistry_c, UuidDocidLease_c, GetUuidHexDigit, UuidEntry_t]
  - path: src/sphinxrt.cpp
    symbols: [ResolveUuidDocidForAdd, ResolvePrimaryIdForAdd, LookupRamUuidDocid, LookupCommittedUuidDocid, GenerateAutoDocid, AddUuidDocid]
  - path: src/sphinxrt.cpp
    symbols: [sphGenerateUuidDocid, InsertDocData_c]
  - path: src/indexsettings.cpp
    symbols: [sphPrepareUuidDocid, IsUuidDocid, sphIsNormalizedUuidDocid]
  - path: src/docidlookup.cpp
    symbols: [WriteDocidLookup, UuidLookupReader_c, LessUuidKey, SameUuidKey]
  - path: src/docidlookup.h
    symbols: [UuidDocidLookupPair_t]
---

# 文档 ID 与 UUID 主键的解析：整数 DocID 与 UUID 字符串写入前统一成内部键

## 先讲个场景

你有一个文档表，业务侧的主键是外部系统生成的 UUID 字符串，例如 `6ba7b810-9dad-11d1-80b4-00c04fd430c8`——36 个字符、带连字符、长度远超 64 位整数。你希望用这个字符串做 `id`，让 `REPLACE` 按它去重、让查询能按它定位，而索引内部那些跑了几十年、只认 64 位 `DocID_t` 的数据结构（docid lookup、kill-list 位图、段内 `m_tDocIDtoRowID` 哈希表）不要重写。另一张表则是最朴素的整数主键：客户端给一个 `bigint`，直接当 `DocID_t` 用。

Manticore 的解法不是「把 UUID 塞进整数」，而是**双轨主键、统一内键**：建表时同时声明一个隐藏的 `SPH_ATTR_STRING` 属性 `sphGetUuidDocidName()` 存原始 UUID 字符串，一个带 `ATTR_UUID_LINK` 标志的 `sphGetDocidName()` 列承接映射出的 64 位 DocID；写入前 `ResolvePrimaryIdForAdd` 按 `InsertDocidMode_e` 分流——整数模式直接取 `GetID()`，UUID 模式进 `ResolveUuidDocidForAdd`，把字符串正规化后经 `sphGetUuidDocidKey` 压成两个 64 位字组成的 `UuidDocidKey_t`，再经 `UuidDocidRegistry_i`/`UuidDocidLease_c` 分配或复用一个稳定 DocID。对外看起来是两套主键，对内一切都是 `DocID_t` 加一张 UUID→DocID 的映射表。这一页就是把这条「字符串主键 → 定长内部键 → 稳定 DocID」的链路逐段拆开。

## 一句话职责

`ResolvePrimaryIdForAdd` 按 `InsertDocidMode_e` 分流：整数模式沿用 `GetID()`，UUID 模式由 `ResolveUuidDocidForAdd` 把正规化字符串经 `sphGetUuidDocidKey` 压成定长 `UuidDocidKey_t`，用 `UuidDocidRegistry_i` 租约分配或复用稳定 `DocID_t`，并把 UUID→DocID 映射写入段内 `m_tUuidDocID` 与磁盘 `.spt` 的 `UuidDocidLookupPair_t` 数组，使查询与 REPLACE 都能用同一个内部键定位文档。

## 机制是什么

### 它解决什么

**第一，让超长业务主键与 64 位内部 DocID 共存。** UUID 字符串本身进不了 `DocID_t`，但两个 64 位字的 `UuidDocidKey_t`（`m_uHi` + `m_uLo`）能唯一表示 32 位十六进制数字。`sphGetUuidDocidKey` 跳过连字符、每两个字符拼一个字节、前 16 个十六进制位填 `m_uHi`、后 16 个填 `m_uLo`；`UuidDocidKeyHash_fn` 用 FNV64 哈希这个 16 字节结构，能直接塞进 `OpenHashTable_T`。**UUID 被压成一个可哈希的定长键，进哈希表与 B+ 树式有序数组都不再特殊。**

**第二，给「同一个 UUID 反复写入」一个稳定的 DocID。** `UuidDocidRegistry_c` 维护 UUID 键到 `{DocID_t, 引用计数}` 的映射，`UuidDocidLease_c` 在写入期间持有租约、析构时释放。显式 UUID 写入时，先查已提交数据，再查注册表；已存在就复用原来的 DocID，不存在就 `GenerateAutoDocid` 生成一个、用 `SetDocidIfEmpty` 占住。REPLACE 语义因此只依赖 UUID 字符串，不依赖客户端传整数 DocID。

<figure class="wiki-viz" data-viz="manticoresearch-uuid-docid-resolve-flow" data-kind="flow-chart" data-title="ResolveUuidDocidForAdd 与整数主键的解析分支" data-steps="5"></figure>

**第三，让查询侧也按同一个键查。** RAM 段里 `RtSegment_t::m_tUuidDocID` 是 `OpenHashTable_T<UuidDocidKey_t, DocID_t, UuidDocidKeyHash_fn>`，`LookupRamUuidDocid` 逐段 `Find(tKey)` 并检查 `IsAlive`；磁盘 chunk 的 `FindAliveUuidDocid` 走 `UuidLookupReader_c::Find` 在有序的 `UuidDocidLookupPair_t` 数组上二分。写入侧 `AddUuidDocid` 把同一把键加进段内哈希表，刷盘侧 `WriteDocidLookup` 把键写进 `.spt` 尾部——**一处写入、两处可查，靠的是「同一个 `UuidDocidKey_t` 表示」贯穿 RAM 与磁盘。**

### 它不解决什么

- **不为普通整数表引入任何 UUID 开销。** `sphHasUuidDocid(tSchema)` 为假时，UUID 分支的断言与容器都不参与；`ResolvePrimaryIdForAdd` 直接走 `NUMERIC` 路径。UUID 是「可选模式」不是「所有表都付的税」。
- **不把 UUID 字符串当作 DocID 本身。** 内部仍用 `DocID_t`，UUID 只是映射到它的键；kill-list、行映射、位图都不需要处理变长字符串。
- **不在写入期做分布式唯一性协调。** 租约与注册表是本进程内的结构；跨节点的主键一致性靠上层复制把写入串行化，本页只到单进程写入路径为止。
- **不生成标准 v4 UUID。** `sphGenerateUuidDocid(tDocID)` 是从整数 DocID 反推出的一个合法 UUID 字符串（用于 UUID_AUTO 模式），只要求格式长度为 36、版本位与变体位合法，保证能过 `sphIsNormalizedUuidDocid`。
- **不把 UUID 映射写进 binlog 的独立记录。** 映射随段字节与 `.spt` 落盘，恢复时由段重建；`UuidDocidLease_c` 是写入期的临时租约，重启后不保留。

### 上下游是谁

- **上游**：DDL 建表时 `searchdddl.cpp` 同时添加 `ATTR_UUID_LINK` 的 docid 列与隐藏的字符串列；`sphPrepareUuidDocid` 在 SQL/HTTP 入口把用户字符串正规化；`searchd.cpp` 的 `PrepareUuidDocidValue` 把值塞进 `InsertDocData_c`。
- **下游**：`ResolvePrimaryIdForAdd` 的结果通过 `tDoc.SetID()` 与 `SetUuidDocidString()` 进入累加器与段；`AddUuidDocid` 填段内 `m_tUuidDocID`；刷盘时 `WriteDocidLookup` 写 `.spt` 尾部；查询时 `LookupCommittedUuidDocid` 与 `UuidLookupReader_c::Find` 反向定位。
- **协作方**：`UuidDocidRegistry_i` / `UuidDocidLease_c` 管理租约生命周期；`RtAccum_t::AdoptUuidLease` 在提交成功后把租约所有权转给累加器；percolate 与复制路径也有各自的 UUID 映射消费点。

## 数据结构长什么样

### UuidDocidKey_t：两个 64 位字

`UuidDocidKey_t` 只有 `uint64_t m_uHi = 0` 与 `uint64_t m_uLo = 0` 两个字段，加一个默认构造与一个 `explicit UuidDocidKey_t(int)`（供容器「按 int 构造空键」的约定用）。32 位十六进制数字去掉 4 个连字符后正好 32 位，前 16 位进 `m_uHi`、后 16 位进 `m_uLo`。`UuidDocidKeyHash_fn::GetHash` 对整结构 `sphFNV64`，`Equal` 比较两个字段全等。**定长、可平凡复制、可哈希**——这三点让它能直接进 `OpenHashTable_T` 与排序数组。

<figure class="wiki-viz" data-viz="manticoresearch-uuid-docid-key-struct" data-kind="struct-layout" data-title="UuidDocidKey_t 的紧凑键布局与 UuidDocidLookupPair_t" data-steps="4"></figure>

### UuidDocidLookupPair_t：磁盘上的定长映射项

`UuidDocidLookupPair_t` 是 `{ UuidDocidKey_t m_tKey; DocID_t m_tDocID; }`，`.spt` 文件尾部按 `m_uHi`、`m_uLo`、`m_tDocID` 三个 `PutOffset` 顺序写出，每项 24 字节（三个 64 位字）。写入前用 `LessUuidKey` 断言严格递增：`a.m_uHi < b.m_uHi` 或 hi 相等时 `a.m_uLo < b.m_uLo`；`SameUuidKey` 判断两键全等。读侧 `UuidLookupReader_c::Get` 用 `sphUnalignedRead` 逐字段读回，`Find` 在这片数组上二分。**有序数组而非哈希表，是磁盘侧的选择**：二分查找 O(log n)、项定长、写入时一次性排序即可。

### UuidDocidRegistry_i 与 UuidEntry_t

`UuidDocidRegistry_i` 是引用计数接口：`Acquire` / `TryAcquire` 占键、`GetDocid` / `SetDocidIfEmpty` 读写映射、`ReleaseKey` 释放、`AllocatedBytes` 报内存。`UuidDocidRegistry_c` 内部用 `m_hUuidDocids` 哈希表存 `UuidEntry_t { DocID_t m_tDocID; uint32_t m_uRefs; }`。`UuidDocidLease_c` 持 `{m_pRegistry, m_tKey, m_bOwned}` 三字段，构造期空的，`Acquire` / `TryAcquire` 占键，`Adopt` 把所有权交给累加器并把 `m_bOwned` 置 false，`Reset` 在析构时 `ReleaseKey`。**引用计数把「写入进行中」和「已经提交」两个生命周期分开**：提交成功前崩溃，租约随进程消失，注册表也不会留下孤儿键。

### 隐藏属性与 ATTR_UUID_LINK 标志

DDL 层 `AddCreateTableUuidId` 添加两个属性：一个是 `sphGetDocidName()` 的 `SPH_ATTR_BIGINT` 列，带 `CSphColumnInfo::ATTR_UUID_LINK` 标志；另一个是隐藏的 `sphGetUuidDocidName()` 的 `SPH_ATTR_STRING` 列，标记为 indexed。`sphHasUuidDocid(tSchema)` 检查 schema 里是否存在这个隐藏字符串属性，`sphGetUuidDocidName()` 返回固定名字；`ATTR_UUID_LINK` 告诉执行层「id 列是 UUID 模式的映射输出」。**这两列是「对外 UUID、对内整数」的桥**：用户写字符串到隐藏列，执行层读出它解析成 DocID 写进 link 列。

把这四种结构按生命周期排一遍会更清楚。写入期最短命的是 `UuidDocidLease_c`，它只在一次 `ResolveUuidDocidForAdd` 到提交之间活着；提交成功后把键的所有权交给 `RtAccum_t::m_dUuidLeases`，随事务进入复制 writeset。段构建期 `RtSegment_t::m_tUuidDocID` 接住这把键，`AddUuidDocid` 把它和 DocID 配对写进段内哈希表，段一旦发布就只读。刷盘期 `WriteDocidLookup` 把同样两字键加一个 DocID 写成 `.spt` 尾部的定长项，磁盘 chunk 从此也能按 UUID 反查。查询期 RAM 走哈希、磁盘走二分，两条路都先得到 DocID 再回到公共路径。四种结构横跨「租约—累加器—段—磁盘」，**却始终只搬同一把 16 字节的 `UuidDocidKey_t`，没有任何一层需要重新解析原始字符串**。字段宽度也因此高度一致：`m_uHi` / `m_uLo` 两个 64 位字既是哈希表的键，也是磁盘项的头两个 offset，还是复制 writeset 里 `AddUuidDocidKey` 的载荷。

## 怎么实现的

### 第一步：入口正规化 sphPrepareUuidDocid

用户给的字符串先过 `sphPrepareUuidDocid`：空串报「uuid id must be a non-empty string」；`IsUuidDocid` 校验长度必须等于 `UUID_DOCID_LENGTH`（36）、按 `UUID_DOCID_GROUP_LENGTHS` 逐段检查十六进制字符与连字符位置、并检查版本位与变体位（`IsUuidVersion` / `IsUuidVariant` 只接受 8/9/a/b 开头的变体）。通过后 `ToLower()` 转小写并 `Swap` 进输出参数。**这一步把「用户可能写大写、可能写错分组」的问题挡在主路径之外**，后续所有函数只需处理已正规化的 UUID。

### 第二步：ResolvePrimaryIdForAdd 分流

`ResolvePrimaryIdForAdd` 先看 `tDoc.m_eDocidMode`：`UUID_AUTO` 或 `UUID_EXPLICIT` 就转 `ResolveUuidDocidForAdd`；否则断言为 `NUMERIC`，取 `DocID_t tDocID = tDoc.GetID()`。若 `tDocID` 非零且 `bReplace` 为真，直接返回 true——整数 REPLACE 按原 DocID 覆盖；若 `tDocID` 为零，则走 `GenerateAutoDocid` 之类路径分配。**分流点只认 `InsertDocidMode_e`，不解析字符串内容**：模式是上游在 SQL/HTTP 层根据 schema 与是否提供 id 就已经定好的。

### 第三步：UUID 显式模式的解析

`ResolveUuidDocidForAdd` 开头一堆断言确认模式是 UUID、`sphHasUuidDocid(m_tSchema)`、`m_pUuidRegistry` 非空、租约为空。若 `tDoc.m_iUuidString < 0` 报「missing uuid id value」。显式模式取 `tDoc.GetUuidDocidString()`，`sphGetUuidDocidKey(FromSz(szUuid))` 压成键，`tUuidLease.Acquire(pUuidRegistry, tKey)` 占键；然后 `LookupCommittedUuidDocid(tKey)` 找已提交数据。**这一步把「字符串」彻底变成「定长键 + 租约」，后面不再碰原始字符串。**

### 第四步：已存在 UUID 时复用 DocID

若 `tCommittedDocID` 非零：非 REPLACE 模式下查注册表 `GetDocid(tKey)`——若映射到的 DocID 与已提交的不同，报「duplicate uuid id」；否则报「duplicate id」。REPLACE 模式下用 `SetDocidIfEmpty(tKey, tCommittedDocID)` 把注册表映射固定到已提交的 DocID，`tDoc.SetID(tEffectiveDocID)`。**「UUID 重复」分两种文案：与注册表冲突叫 duplicate uuid id，纯重复叫 duplicate id**——这给运维提供了区分「同一 UUID 映射到不同 DocID」与「同一 UUID 已存在」的线索。

### 第五步：新 UUID 时分配 DocID

若没有已提交的 DocID：查 `GetDocid(tKey)`；若映射为空，`GenerateAutoDocid(RtGuard())` 循环 `UidShort()` 直到不在 RAM 段 alive，再用 `SetDocidIfEmpty(tKey, tCandidateDocID)` 占住；最后 `tDoc.SetID(tMappedDocID)`。**`GenerateAutoDocid` 只查 RAM 段的 alive 状态，不查磁盘**——UUID 表用 128 位键空间，自动生成的 DocID 与磁盘上的冲突概率可忽略；注册表再兜一层「同一 UUID 只映射一次」，所以这里不需要 O(全磁盘) 的查重。

### 第六步：UUID_AUTO 模式的循环重试

`UUID_AUTO` 模式下不读用户字符串，而是 `for (;;)` 循环：`GenerateAutoDocid` 生成候选，`sphGenerateUuidDocid(tDocID)` 反推一个合法 UUID 字符串，`sphGetUuidDocidKey` 压键，`UuidDocidLease_c tCandidateLease.TryAcquire` 尝试占键；若占不到（键已在用）就 `continue`；若 `LookupRamUuidDocid` 查到已存在也 `continue`；若 `SetDocidIfEmpty` 返回的不是候选 DocID 也 `continue`。全过则 `tDoc.SetID`、`SetUuidDocidString`、`tUuidLease = std::move(tCandidateLease)` 返回 true。**三重检查分别挡住「同键并发」「段内已存在」「注册表已占用」**，把自动主键的分配做成无锁重试循环。

### 第七步：段内哈希表的写入 AddUuidDocid

`AddUuidDocid(tSegment, pUuid, iUuidLen, tDocID)` 调 `tSegment.m_tUuidDocID.Add(sphGetUuidDocidKey({pUuid, iUuidLen}), tDocID)`，用 `[[maybe_unused]] bool bAdded` 接返回值——重复添加不算错误，因为同一文档可能在合并时被再次收集。`RtSegment_t` 声明 `OpenHashTable_T<UuidDocidKey_t, DocID_t, UuidDocidKeyHash_fn> m_tUuidDocID {0}` 并注释「speeds up UUID public-id lookups」。段内哈希表是查询侧的第一站：`LookupRamUuidDocid` 按段顺序 `Find`，命中后检查 `IsAlive`，跳过死行。**写入时 add、查询时 find，键的形态完全一致。**

### 第八步：查询侧的 RAM 与磁盘两段查找

`LookupCommittedUuidDocid(tKey)` 先 `LookupRamUuidDocid(tGuard, tKey)`；命中或没有磁盘 chunk 就返回。否则遍历 `tGuard.m_dDiskChunks`，调 `pChunk->Cidx().FindAliveUuidDocid(tKey)`；磁盘索引的实现 `CSphIndex_VLN::FindAliveUuidDocid` 最终落到 `UuidLookupReader_c::Find`：在有序数组上二分，`LessUuidKey` 决定左右收缩，落到边界后用 `SameUuidKey` 确认，不匹配返回 0。**RAM 用哈希、磁盘用二分，两种数据结构对同一个 `UuidDocidKey_t` 给出同一个 DocID**——这是「主键模式切换成本」在查询侧的最低要求。

### 第九步：刷盘时 .spt 尾部的 UUID 区

`WriteDocidLookup(sFilename, dLookup, dUuidLookup, sError)` 先用 `DocidLookupWriter_c` 写数值 docid 区（`Start`、`AddPair`、`FinalizeNumeric`），再记下当前位置 `tEntriesOffset`，调 `SetUuidLookupOffset` 告诉 reader 映射区起点。然后逐条 `PutOffset(m_tKey.m_uHi)`、`PutOffset(m_tKey.m_uLo)`、`PutOffset(m_tDocID)`，并用 `assert(LessUuidKey(prev, cur))` 保证有序。读侧 `UuidLookupReader_c::SetData(pData, tEntriesOffset, nDocs)` 定位到尾部，`Get(uEntry)` 用 `ReadUint64` + `sphUnalignedRead` 解出三项。**数值区与 UUID 区共用一个 `.spt` 文件、靠一个偏移切换**——普通表只读前半段，UUID 表两段都读。

### 第十步：租约的所有权转移

`UuidDocidLease_c::Adopt(tAccum)` 在提交成功后调 `tAccum.AdoptUuidLease(m_pRegistry, m_tKey)`，把注册表引用与键交给 `RtAccum_t::m_dUuidLeases`，自己 `m_bOwned = false`。`RtAccum_t::ForEachUuidDocid` 遍历这些租约，供复制路径把 UUID 键打进 writeset（`searchdreplication.cpp` 的 `AddUuidDocidKey`）。未提交前租约还在本地，析构 `Reset` 会 `ReleaseKey`；提交成功后所有权转给累加器，随段一起进入提交生命周期。**租约是把「主键分配」与「事务提交」绑在一起的那根线**：提交失败就回滚键占用，提交成功就把键带进复制与持久化。

### 第十一步：UUID_AUTO 的反推字符串长什么样

`sphGenerateUuidDocid` 只有十来行，却把「整数 → UUID 字符串」的边界写死了：`uDocID >> 32` 填前 8 个十六进制位（格式 `%08x`），`(uDocID >> 16) & 0xffff` 填第二个 4 位组，`0x8000 | ((uDocID >> 4) & 0x0fff)` 填第三个 4 位组——最高 4 位强制是 `8`，既满足版本位要求又留出 12 位来自 DocID；`0x8000 | (uDocID & 0x000f)` 填第四个 4 位组，最高位 `8` 满足变体位要求；最后一段固定 `000000000000`。拼出来形如 `xxxxxxxx-xxxx-8xxx-8xxx-000000000000`。这段格式恰好过 `IsUuidVersion` / `IsUuidVariant` 的校验，所以自动生成的 UUID 能被 `sphPrepareUuidDocid` 再次接受。**「用整数反推合法 UUID」是 UUID_AUTO 模式的关键技巧**：不必真生成随机数，只要保证在 128 位键空间里不撞、且格式合法即可；同一个 DocID 永远反推出同一个字符串，重启后仍能自洽。

## 一次操作里数据怎么变

以一次显式 UUID `REPLACE` 为例，字符串是 `6ba7b810-9dad-11d1-80b4-00c04fd430c8`：

1. **入口**：SQL/HTTP 层识别这是 UUID 表且 id 是字符串，`InsertDocidMode_e = UUID_EXPLICIT`；`sphPrepareUuidDocid` 校验 36 字符、分组与版本/变体位，转小写后写进 `InsertDocData_c` 的隐藏字符串列，`SetUuidDocidString` 断言已正规化。
2. **分流**：`ResolvePrimaryIdForAdd` 看到 UUID 模式，转 `ResolveUuidDocidForAdd`；`sphGetUuidDocidKey` 跳连字符，`6ba7b8109dad11d1` 填入 `m_uHi`，`80b400c04fd430c8` 填入 `m_uLo`，得到 16 字节定长键。
3. **占键**：`UuidDocidLease_c::Acquire` 在 `UuidDocidRegistry_c` 里 `Acquire(tKey)`，`UuidEntry_t.m_uRefs` 加一；租约本地持有 `{pRegistry, tKey, m_bOwned=true}`。
4. **查已提交**：`LookupCommittedUuidDocid` 先查 RAM 各段 `m_tUuidDocID.Find(tKey)`，未命中再查磁盘 chunk 的 `UuidLookupReader_c::Find` 二分。若这个 UUID 之前写过，得到旧 DocID，比如 42。
5. **复用或分配**：REPLACE 模式下 `SetDocidIfEmpty(tKey, 42)`，`tDoc.SetID(42)`；若没有旧 DocID，则 `GenerateAutoDocid` 生成一个（比如 43）并占住映射。
6. **入段**：提交时 `AddUuidDocid` 把键与 DocID 加进新段的 `m_tUuidDocID`；`AdoptUuidLease` 把租约交给累加器，随复制 writeset 一起带走。
7. **刷盘**：`WriteDocidLookup` 先写数值 docid 区，再在 `.spt` 尾部按 `(m_uHi, m_uLo, 42)` 写 UUID 映射项，`LessUuidKey` 保证全局有序。
8. **查询回来**：客户端用同一字符串查，`FindAliveUuidDocid` 在 RAM 哈希表或磁盘二分数组里用同一把键找到 DocID 42，再按普通 DocID 路径走行映射与 doclist——UUID 只在入口与主键映射层出现，查询内部完全不知道主键模式。

贯穿这八步的不变量只有一条：**同一个 UUID 字符串，在任何时刻都压成同一把 `UuidDocidKey_t`，映射到同一个 DocID 42。** 模式切换（整数主键改 UUID 主键）的成本就落在「多一张映射表、多一段解析路径」上，而不是把整个索引的 DocID 体系重写。

<figure class="wiki-viz" data-viz="manticoresearch-uuid-docid-state-diff" data-kind="state-diff" data-title="同一文档用整数 ID 与 UUID 写入的存储差异" data-steps="4"></figure>

把整数主键与 UUID 主键写同一篇文档的存储形态并排列出来，差异只出现在三处：隐藏字符串列是否存在、是否有 `m_tUuidDocID` 映射、`.spt` 尾部是否多出 UUID 区。行映射 `m_tDocIDtoRowID`、doclist、命中位置、死行位图完全一样——**这就是「主键模式切换成本」的可见边界**：加的是解析与映射，不是重写整条索引链。再补一层细节：整数模式下 `tDocID` 由客户端给，UUID 模式下它由 `GenerateAutoDocid` 或注册表分配，但一旦落到 `tDoc.SetID()`，后续 `RtAccum_t::AddDocument` 与段构建完全不区分来源；只有复制阶段 `ForEachUuidDocid` 会把 UUID 租约另取出来打进 writeset，因为别的节点需要同样的键去复用 DocID，而不是自己再分配一个。

## 关键取舍

**隐藏字符串列 + link 整数列 vs 让 DocID 直接是 UUID。** 前者让所有下游结构继续用 64 位 DocID，代价是多一列与一层解析；后者要重写 kill-list、位图与行映射，代价不可接受。Manticore 选前者，把复杂度封在写入入口。

**RAM 哈希表 + 磁盘有序数组 vs 全用一种结构。** RAM 段写入频繁，`OpenHashTable_T` 的 O(1) 增删合适；磁盘 chunk 一旦落盘不再改，`UuidDocidLookupPair_t` 有序数组二分省空间、能 mmap。同一个键类型跨两种结构复用，是这里的核心复用点。

**引用计数租约 vs 直接写入注册表。** 租约让「主键分配」成为事务的一部分：提交失败自动 `ReleaseKey`，提交成功 `Adopt` 转移所有权。代价是 `UuidDocidLease_c` 不可拷贝、只能移动，调用方要小心生命周期；换来的是崩溃后不留孤儿映射。

**严格校验 UUID 格式 vs 宽松接受任意字符串。** `sphPrepareUuidDocid` 坚持 36 字符、合法分组、版本位与变体位，不满足就拒绝。这让压缩成 16 字节后绝无歧义，代价是业务若想用任意长字符串做主键必须自己改造成合法 UUID（例如通过 hash 填充）。

## 边界与常见误解

- **以为 UUID 会原样存进 DocID，其实它被压成 `UuidDocidKey_t` 两个 64 位字并映射到普通 `DocID_t`**：`m_uHi` / `m_uLo` 只活在主键映射层，kill-list、位图与行映射看到的仍是整数 DocID。
- **以为显式 UUID 重复与 UUID 冲突是同一种错误，其实 `ResolveUuidDocidForAdd` 分两种文案**：注册表映射到不同 DocID 报「duplicate uuid id」，纯重复报「duplicate id」，二者指向不同故障。
- **以为 `UUID_AUTO` 会生成标准 v4 UUID，其实 `sphGenerateUuidDocid` 是从整数 DocID 反推的合法格式串**：只保证过 `sphIsNormalizedUuidDocid` 校验，不保证随机性或 v4 版本语义。
- **以为 `.spt` 只有数值 docid 表，其实尾部有一段 UUID 映射区**：`WriteDocidLookup` 先写数值区再用 `SetUuidLookupOffset` 记录尾部偏移，UUID 表两段都读；普通表只读前半段。
- **以为 `UuidDocidLease_c` 提交后仍持有键，其实 `Adopt` 把 `m_bOwned` 置 false、所有权转给累加器**：未提交前析构 `Reset` 会 `ReleaseKey`，提交成功后租约变空，避免双重释放。
- **以为查询 UUID 与查询整数走完全不同的索引，其实只有主键解析不同**：`FindAliveUuidDocid` 拿到 DocID 后，doclist、行映射、命中位置全部走原来的整数路径。
- **以为 RAM 与磁盘用同一套查找结构，其实 RAM 用哈希表、磁盘用二分有序数组**：两者共用 `UuidDocidKey_t` 与 `LessUuidKey` / `SameUuidKey` 语义，但容器不同。
- **以为建一张 UUID 表只是把 id 列类型换成字符串，其实 DDL 会同时加一个带 `ATTR_UUID_LINK` 的整数列与一个隐藏的字符串列**：少任何一列，`sphHasUuidDocid` 就为假，写入解析不会被触发。
- **以为 `m_tUuidDocID` 只在写入时用，其实删除判定也依赖它**：`LookupRamUuidDocid` 找到 DocID 后还要 `IsAlive`，死行的 UUID 会被跳过，重新写入同一 UUID 才能复活文档。

## 源码落点

键压与租约在 `src/uuid_docid.h` 的 `UuidDocidKey_t` / `UuidDocidKeyHash_fn` / `sphGetUuidDocidKey` / `UuidDocidRegistry_i` / `UuidDocidLease_c` 与 `src/uuid_docid.cpp` 的 `UuidDocidRegistry_c` / `GetUuidHexDigit` / `UuidEntry_t`。写入解析在 `src/sphinxrt.cpp` 的 `ResolvePrimaryIdForAdd` / `ResolveUuidDocidForAdd` / `LookupRamUuidDocid` / `LookupCommittedUuidDocid` / `GenerateAutoDocid` / `AddUuidDocid`。入口校验在 `src/indexsettings.cpp` 的 `sphPrepareUuidDocid` / `IsUuidDocid` / `sphIsNormalizedUuidDocid`。磁盘映射在 `src/docidlookup.cpp` 的 `WriteDocidLookup` / `UuidLookupReader_c` / `LessUuidKey` / `SameUuidKey` 与 `src/docidlookup.h` 的 `UuidDocidLookupPair_t`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册：UUID 主键](https://manual.manticoresearch.com/Creating_a_table/Native/UUID)
- [RFC 4122：UUID URN 命名空间](https://www.rfc-editor.org/rfc/rfc4122)

## 与主核 / AI 的关系

这一页对应「外部标识与内部标识解耦」这一通用模式：对外用业务可读的标识，对内立即压成定长、可哈希、有序的键，让所有下游结构只认一种内部表示。对 agent 系统来说，工具调用 ID、产物 ID 往往是长字符串，而内部索引、去重、引用计数都只认 64 位整数——同样的双轨映射能让外部系统自由命名，内部保持紧凑高效。Manticore 的做法给出三条可借鉴的纪律：**入口一次性正规化并严格校验**（格式问题不往里漏）、**定长键跨 RAM 与磁盘复用同一表示**（一处解析、多处查找）、**用租约把主键分配绑定进事务**（失败自动回滚、成功转移所有权）。
