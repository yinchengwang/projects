# -*- coding: utf-8 -*-
"""litefs 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / hnswlib_features.py 同构，条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。litefs 不是 KV 存储引擎、不是向量
索引、也不是数据库内核，而是给 SQLite 套的一层 FUSE 文件系统：应用完全不
改 SQL，SQLite 照常发 open/read/write/lock/fsync，litefs 在文件系统调用里
把事务「转发」成 LTX 文件，再用 HTTP 流复制到其他节点；谁是唯一写者由
Consul 会话租约决定。卡点集中在 FUSE 节点路由、SQLite 锁字节映射、HALT
远程事务、WAL/回滚日志到 LTX 的转换、滚动校验和、租约续期与交接、流帧协议、
以及脑裂时的位置/校验和裁决上。

源码锚点（实测自 D:\\opensource-repos\\embedded\\litefs）：
  db.go                      3,828 行 —— DB 结构、读写文件、CommitWAL/CommitJournal、LTX 应用、校验和
  store.go                   1,981 行 —— Store、租约监控、主备切换、副本流处理、备份流、HWM、事件
  litefs.go                    710 行 —— 常量、WALReader、锁类型、GuardSet、集群 ID、SQLite 头解析
  client.go                    304 行 —— Client 接口与 7 种 StreamFrame
  rwmutex.go                   275 行 —— RWMutex / RWMutexGuard 的升级降级
  lease.go                     178 行 —— Leaser / Lease / PrimaryInfo / StaticLeaser
  backup_client.go             262 行 —— BackupClient 与文件后端
  internal/chunk/chunk.go      123 行 —— 分块读写与 EOF 结束块
  http/server.go               821 行 —— /info /halt /tx /stream /events 端点与快照流
  http/client.go               475 行 —— HTTP 客户端、RemoteTx 提交
  http/proxy_server.go         427 行 —— 读写代理、TXID cookie、fly-replay
  fuse/file_system.go          217 行 —— 挂载、Invalidator 六个失效入口
  fuse/root_node.go            428 行 —— 根节点路由、建库建 journal/WAL/shm
  fuse/database_node.go        222 行 —— 数据库文件句柄、页对齐写与 POSIX 锁
  fuse/wal_node.go             138 行 —— WAL 节点与帧写入
  fuse/shm_node.go             170 行 —— SHM 节点与锁
  fuse/lock_node.go            242 行 —— HALT 锁的 LockWait/Unlock 桥接
  fuse/journal_node.go         142 行 —— 回滚日志节点
  fuse/pos_node.go              95 行 —— .pos 虚拟文件
  fuse/primary_node.go          62 行 —— .primary 虚拟文件
  fuse/lag_node.go             101 行 —— .lag 虚拟文件
  consul/consul.go             344 行 —— Consul session/KV 租约与交接
  fly/environment.go           155 行 —— 主机环境主备状态上报
  cmd/litefs/mount_linux.go    671 行 —— 启动装配、HTTP 前置、代理与 exec
  cmd/litefs/config.go         333 行 —— YAML 配置与环境变量展开
  以上为核心文件。repo_scale.py 登记全仓 14,625 行 / 40 文件（T0-微档，
  目标 20–30 页）；本机 clone 实测 57 个 .go 文件 / 20,867 行（含 _test.go
  与 testdata 之外的测试），本清单 28 条，落在 brief 给的 20–32 区间。

**与同域前序项目的对照**：
  - leveldb 的 LSM / SSTable / compaction / MANIFEST / VersionEdit / bloom
    全是单机存储引擎词，litefs 一个都不实现：它不改 SQLite 页格式，只把
    已经写好的页打成 LTX 文件（MinTXID/MaxTXID + 逐页 checksum）再复制。
  - lmdb 的 COW / mdb_page / freelist / mmap 零拷贝也不是这里的模型：litefs
    的「版本」是 TXID + 全库滚动校验和，页面原地写由 SQLite 自己完成。
  - sqlite-vec 的 vec0 / IVF / rescore 等扩展词与这里无关：litefs 不碰 SQL
    解析与虚拟表，只在文件系统层拦截文件操作。
  - 可复用的只有图的形状：leveldb 的写缓冲 ≈ 这里的 WAL 帧缓冲；lmdb 的
    页布局 ≈ 这里的 walIndexHdr 48 字节 + walCkptInfo 40 字节；aerospike
    的复制时序 ≈ 这里的主备 LTX 流时序。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "WAL 帧写入与页数据拦截",
    "HALT 锁与副本远程写事务",
    "CommitWAL：把 WAL 事务封成 LTX",
    "CommitJournal：回滚日志模式下的事务封装",
    "ApplyLTXNoLock：应用事务并推进数据库状态",
    "Leaser/Lease 接口与 Consul 会话抢占",
    "租约续期、降级与故障切换",
    "主备角色切换与 Recover",
    "租约交接 Handoff 与主备换位",
    "副本位置定位与快照回退",
    "副本 LTX 流处理与脑裂防护",
    "HTTP 代理的读一致性与写重定向",
    "长期备份流与 LTX 保留策略",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A FUSE 文件系统与节点路由", [
        ("FUSE 挂载与只读保护",
         "应用把 litefs 挂载目录当普通 SQLite 数据目录用；副本节点上的数据库文件即使被强改也写不进去",
         [("arch-layers", "应用、SQLite、FUSE 与底层文件的依赖分层",
           "让读者看到 SQLite 只认文件路径、FUSE 节点才把调用转到 Store，从而理解为什么应用不需要改一行代码"),
          ("flow-chart", "写请求在 primary 与 replica 上的两条出口",
           "让读者看到 Writeable() 先判主备再落到底层文件，从而理解副本只读不是靠文件权限而是靠拦截写路径"),
          ("matrix-grid", "主备角色 × 读写文件类型的允许矩阵",
           "让读者看到副本只允许读 database/wal/shm、primary 才允许写，从而理解 HALT 锁为何只在副本侧出现")]),

        ("根节点虚拟文件路由",
         "SQLite 打开 db 文件时顺带创建的 journal/wal/shm 都能被识别；应用还能读 .primary 和 .lag 判断当前角色",
         [("graph-relate", "RootNode 到各数据库节点的查找关系",
           "让读者看到 Lookup 用 ParseFilename 解出库名与文件类型后再分流到 DatabaseNode/WALNode/SHMNode，从而理解新增节点为什么不需要改调用方"),
          ("struct-layout", "根节点虚拟文件名与 inode 约定",
           "让读者看到 RootInode 固定为 1、.primary/.lag 挂在根层，从而理解为什么这些文件不占数据库目录"),
          ("trace-path", "一次 create 调用到节点缓存的路径",
           "让读者看到 Create 按 fileType 直接建对应文件再缓存到 nodes 表，从而理解 SQLite 打开每个文件时各自走一条创建分支")]),

        ("数据库文件节点与页对齐写",
         "SQLite 按页写数据库文件时，litefs 只接受整页且页对齐的写，并在写后更新内存校验和",
         [("layer-graph", "数据库文件在 FUSE 层与本地磁盘层的两份视图",
           "让读者看到 DatabaseHandle 持有本地文件、写路径转给 DB.WriteDatabaseAt，从而理解复制状态挂在 DB 而不是句柄上"),
          ("struct-layout", "页号、偏移与页大小的换算字段",
           "让读者看到 pgno 由 offset/pageSize 加一得出、写偏移反算回 (pgno-1)*pageSize，从而理解非整页写为什么必须拒绝"),
          ("flow-chart", "WriteDatabaseAt 的首页、对齐与模式分叉",
           "让读者看到 pageSize 未知时只允许 offset=0 的首页写，从而理解新建库必须先写 SQLite 头"),
          ("state-diff", "一页写入前后 dirtyPageSet 与逐页 checksum 的变化",
           "让读者看到回滚模式记录脏页、WAL 模式不记录，从而理解两种提交路径如何各自确定页集合")]),

        ("WAL 帧写入与页数据拦截",
         "WAL 模式下 SQLite 追加 32 字节头和 24 字节帧头，litefs 一边透传一边记住 salt、校验和与页偏移",
         [("arch-layers", "WALHandle 到 WriteWALAt 再到三类写入的调用分层",
           "让读者看到偏移决定进 header/frame-header/frame-data 三条分支，从而理解为什么同一个 Write 要拆三种处理"),
          ("array-segments", "WAL 头、帧头与页数据的连续字节布局",
           "让读者看到 WALReader 按 32 字节头加 24 字节帧头逐帧解析，从而理解 frameOffset 为什么能直接定位页数据"),
          ("struct-layout", "SHM 头部 walIndexHdr 的 48 字节字段排布",
           "让读者看到 db.go 用 unsafe.Pointer 把共享内存头映射成 walIndexHdr 并按 native endianness 读写，从而理解副本重写 SHM 时为什么必须保住 version/change/isInit 等字段"),
          ("step-machine", "首帧写头时对 byteOrder/salt/chksum/offset 的初始化",
           "让读者看到写头会重置 frameOffsets 与 chksums 两张表，从而理解 WAL 重启后旧帧为什么不会混入新事务"),
          ("flow-chart", "写 WAL 时的独占锁与偏移越界检查",
           "让读者看到 writeLock 非 exclusive 直接拒绝、offset 早于 wal.offset 也拒绝，从而理解 SQLite 的锁协议如何被复刻")]),

        ("内核页缓存失效",
         "副本应用 LTX 或收到新位置后，FUSE 主动清掉内核缓存，应用下一次读才能看到新内容",
         [("graph-relate", "Invalidator 六个入口与 FUSE 实现的对应",
           "让读者看到 Store 只持有接口、真正失效由 FileSystem 实现，从而理解核心包为何不依赖 FUSE"),
          ("collection-state", "一次 LTX 应用触发的失效请求集合",
           "让读者看到 DB/DBRange/SHM/Pos/Entry/Lag 各有独立入口，从而理解整库快照只需全量失效而增量只失效页范围"),
          ("cache-hierarchy", "从应用到内核页缓存再到本地文件的读路径",
           "让读者看到缓存命中时根本不进 FUSE，从而理解不失效缓存会让副本一直读到旧页")]),
    ]),

    ("B SQLite 锁语义与 HALT", [
        ("SQLite 锁字节映射",
         "SQLite 对 database 与 shm 文件加的字节锁被 litefs 认得出来，锁范围解析不会把 LiteFS 专用 HALT 字节算进去",
         [("space-scale", "数据库文件与 SHM 文件的锁字节区间",
           "让读者看到 PENDING 在 0x40000000、WAL 锁在 120–127、HALT 在 72，从而理解两类文件为什么用不同偏移段"),
          ("struct-layout", "LockType 枚举与 RWMutex 守卫的映射",
           "让读者看到每个 LockType 都对应 GuardSet 里的一个守卫字段，从而理解 POSIX 字节锁如何落到内存状态"),
          ("array-segments", "ParseSHMLockRange 一次范围请求命中的锁列表",
           "让读者看到 WRITE/CKPT/RECOVER 与 READ0–READ4 按区间被挑出，从而理解批量加锁不是逐字节试探"),
          ("matrix-grid", "database 锁与 SHM 锁的兼容关系格",
           "让读者看到 HALT 只出现在 database 侧且被排除在整文件解锁之外，从而理解全量解锁不会误放远程事务")]),

        ("RWMutex 与 GuardSet 升级降级",
         "同一连接可以从共享锁升级到独占锁再降回共享锁，状态变化还能通知观察方",
         [("state-diff", "共享、独占与未锁三态之间的迁移",
           "让读者看到 Guard 自己记录 state 而 mutex 记录 sharedN/excl，从而理解升级失败不会悄悄改变底层计数"),
          ("step-machine", "TryLock 从 shared 到 exclusive 的推进",
           "让读者看到只有 sharedN 等于 1 才允许升级，从而理解并发读者会让写者拿不到锁"),
          ("struct-layout", "RWMutex、Guard 与 OnLockStateChange 的字段排布",
           "让读者看到回调挂在 mutex 上、守卫只持引用，从而理解状态通知不需要每个守卫各自注册"),
          ("collection-state", "一组 GuardSet 此刻的占用分布",
           "让读者看到 guardSets 按 owner 编号建表，从而理解同一 SQLite 连接重复加锁会复用同一组守卫")]),

        ("写锁获取与阻塞诊断",
         "后台线程拿不到写锁时会指数退避重试，并记录阻塞在哪个锁上",
         [("flow-chart", "AcquireWriteLock 的重试与回调分叉",
           "让读者看到每次循环先执行 fn 再尝试 TryAcquireWriteLock，从而理解 HALT 锁能靠回调识别重复请求"),
          ("collection-state", "blockedBy 字符串对应的等待锁集合",
           "让读者看到每个失败分支都写明 rlock 或 lock 的具体名字，从而理解日志能直接定位阻塞点"),
          ("timeline-gantt", "退避间隔从 1ms 增长到 500ms 的时间线",
           "让读者看到间隔有上限且受 ctx 取消约束，从而理解长期争用不会无限拉长重试间隔")]),

        ("CKPT 与隐式锁冲突防护",
         "被动 checkpoint 不能在有 WAL 写入进行时拷走页面，系统用一条隐式规则挡住这个竞态",
         [("sequence-diagram", "checkpoint 请求与 WAL 写入者的锁时序",
           "让读者看到 CKPT 请求会先看 WRITE 状态再决定是否拒绝，从而理解页面不会被拷到一半就切走"),
          ("matrix-grid", "WRITE 持有者 × CKPT 请求者的四种判定格",
           "让读者看到只有请求者自己持 WRITE 才放行 CKPT，从而理解隐式规则不会误伤正常写入"),
          ("flow-chart", "TryLocks 对 CKPT 的特殊检查分支",
           "让读者看到检查发生在 guard.TryLock 之前，从而理解失败时不会留下半加锁状态")]),

        ("HALT 锁与副本远程写事务",
         "副本可以先向主节点申请 HALT 锁、追平位置、在本地写事务，再把 LTX 回送主节点提交",
         [("sequence-diagram", "副本申请 HALT、追位置、写事务、回送提交的往返",
           "让读者看到锁 ID 由调用方生成并随 Commit 回传，从而理解重试不会造成两份事务"),
          ("step-machine", "AcquireHaltLock 从拿写锁到 CompareAndSwap 的推进",
           "让读者看到同 ID 重入返回已有锁、CAS 失败直接报冲突，从而理解 FUSE 调用被中断重试时的幂等性"),
          ("state-diff", "本地 haltLockAndGuard 与 remoteHaltLock 的归属变化",
           "让读者看到两个原子值分持本地与远端锁，从而理解主备切换后旧锁为何能被识别为过期"),
          ("timeline-gantt", "HALT 锁 TTL、监控间隔与远程提交的时间重叠",
           "让读者看到超过 TTL 会被后台监控强制解锁，从而理解副本崩溃不会永久挡住主节点写入")]),
    ]),

    ("C 事务转发与 LTX 生成", [
        ("CommitWAL：把 WAL 事务封成 LTX",
         "SQLite 释放 WAL 写锁的瞬间，litefs 把该事务涉及的页封成一个 LTX 文件并推进 TXID",
         [("trace-path", "从 WAL 帧偏移到 LTX 页块的拷贝路径",
           "让读者看到按 pgno 排序后逐页从 WAL 帧读出，从而理解 LTX 页顺序稳定、便于以后合并"),
          ("step-machine", "buildTxFrameOffsets 逐帧校验 salt 与 checksum 的推进",
           "让读者看到 salt 不符或校验失败返回 errNoTransaction，从而理解半截 WAL 不会被当成完整事务"),
          ("array-segments", "LTX 头、页块与尾部校验和的分段",
           "让读者看到头里同时写 PreApplyChecksum 与 WALOffset/WALSize，从而理解副本如何按位置续接"),
          ("state-diff", "提交前后 wal.offset、frameOffsets 与 Pos 的变化",
           "让读者看到最后才推进 wal.offset 与 setPos，从而理解中途失败会让 SQLite 与 litefs 失步并触发退出")]),

        ("CommitJournal：回滚日志模式下的事务封装",
         "非 WAL 模式下，SQLite 删 journal 的动作被拦截，脏页从数据库文件读回并打成 LTX",
         [("flow-chart", "journal 头有效性与 pageSize 的分叉",
           "让读者看到头无效走 invalidateJournal 回滚，从而理解坏 journal 不会被误当成提交"),
          ("step-machine", "从读数据库大小到写 LTX 尾部的推进",
           "让读者看到先读偏移 28 的 commit 再筛 dirtyPageSet，从而理解被截断的页不会进入事务"),
          ("state-diff", "提交前后 dirtyPageSet、逐页 checksum 与 DBMode 的变化",
           "让读者看到 invalidateJournal 最后清空脏页集合，从而理解同一连接下一事务不会带上旧页"),
          ("trace-path", "脏页从数据库文件到 LTX 编码器的轨迹",
           "让读者看到每页先比对内存 checksum 再编码，从而理解磁盘页被意外改动时能立刻发现")]),

        ("LTX 文件原子落盘",
         "LTX 先写临时文件、fsync、校验，再原子改名，副本收到半截文件不会被应用",
         [("step-machine", "临时文件、fsync、Verify、rename 的推进",
           "让读者看到 decoder.Verify 在 rename 之前执行，从而理解坏文件永远不会进入 LTX 目录"),
          ("struct-layout", "LTX 文件名中 MinTXID 与 MaxTXID 的编码",
           "让读者看到路径由 FormatFilename 生成，从而理解副本能仅凭文件名判断该向谁续接"),
          ("flow-chart", "snapshot 快照文件先清目录再改名的分支",
           "让读者看到 snapshot 恢复时会移除其余 LTX 文件，从而理解旧事务链不会和新快照混用")]),

        ("ApplyLTXNoLock：应用事务并推进数据库状态",
         "副本收到 LTX 后把页写回本地数据库、推进位置、重写 SHM，并通知监听者",
         [("sequence-diagram", "接收 LTX 到通知事件订阅者的完整时序",
           "让读者看到 setPos 之后才 MarkDirty 与 NotifyEvent，从而理解观察方读到的位置一定是已提交的"),
          ("state-diff", "应用前后 pageN、mode、pos 与 SHM 头的变化",
           "让读者看到 commit 为 0 时删除本地文件并回退到回滚模式、并全量失效页缓存，从而理解删除库无需额外协议"),
          ("step-machine", "逐页写入、校验、截断、重写 SHM 的推进",
           "让读者看到全库 checksum 不匹配时直接报错，从而理解脑裂后的错误数据不会被接受"),
          ("graph-relate", "DB、Store、Invalidator 与事件订阅者的引用",
           "让读者看到 DB 通过 store 反向通知，从而理解 FUSE 层不必轮询也能发现新事务")]),

        ("滚动校验和",
         "每个事务维护全库校验和，页更新时把旧值异或掉、新值异或进，脑裂时靠它发现分叉",
         [("space-scale", "逐页 checksum 与 256 页分块 checksum 的层级",
           "让读者看到 blocks 缓存按 ChecksumBlockSize 聚合，从而理解大库校验不必每次扫全部分页"),
          ("graph-relate", "ChecksumPage、pageChecksum 与 onDiskChecksum 的调用关系",
           "让读者看到 checksum 按 256 页分块、命中缓存块就异或块校验和、否则逐页算，从而理解重建校验和能与提交时算出的值对齐"),
          ("state-diff", "一页改写前后 rolling checksum 的差异",
           "让读者看到先异或旧页再异或新页，从而理解同 TXID 不同内容也能被区分"),
          ("flow-chart", "StrictVerify 开启时的逐库复核分支",
           "让读者看到测试模式下会读盘重算全库，从而理解生产默认关闭不是因为不需要一致性")]),
    ]),

    ("D 租约、选主与交接", [
        ("Leaser/Lease 接口与 Consul 会话抢占",
         "运维只需配置一个 Consul 地址，节点靠会话抢占同一把 KV 锁来选主，从而选出唯一主节点",
         [("arch-layers", "Store、Leaser、Lease 与 Consul 客户端的分层",
           "让读者看到 Store 只依赖接口、Consul 实现藏在子包，从而理解换成静态租约不需要动复制代码"),
          ("sequence-diagram", "创建 session、抢占 KV、写入 PrimaryInfo 的往返",
           "让读者看到 Acquire 失败返回 ErrPrimaryExists，从而理解两个节点同时启动也只会有一个主"),
          ("struct-layout", "KV 值里 Hostname 与 AdvertiseURL 的字段",
           "让读者看到副本拿 advertise-url 直接连主节点，从而理解内外网地址分离不需要额外发现服务"),
          ("state-diff", "抢占前后 KV 值与本地 isPrimary 的差异",
           "让读者看到只有抢到锁才写 KV 值，从而理解读不到值时副本会一直重试而不是自封为主")]),

        ("租约续期、降级与故障切换",
         "主节点按 TTL 一半续租；续不上会在 TTL 耗尽前退出；手动降级后延时再参选",
         [("timeline-gantt", "TTL、续期间隔与超时退出的时间关系",
           "让读者看到 waitDur 在成功后续回 TTL/2、失败时缩到 1 秒，从而理解抖动不会直接导致脑裂"),
          ("step-machine", "Renew 成功、ErrLeaseExpired 与 Demote 的分支推进",
           "让读者看到续期耗尽前主动退出，从而理解两个主不会同时持有同一把锁"),
          ("curve-plot", "TTL 长短与故障发现时延、误切概率的取舍",
           "让读者看到 TTL 越短发现越快但抖动越容易误切，从而理解默认值是折中"),
          ("flow-chart", "无主且候选/非候选节点的不同出口",
           "让读者看到非候选节点停在等待而不尝试抢占，从而理解只读副本不会意外变成写者")]),

        ("主备角色切换与 Recover",
         "角色变化前后强制回滚 journal 或 checkpoint WAL，并通知主机环境更新主备标记",
         [("state-diff", "切主前后 lease、primaryCh 与 primaryInfo 的变化",
           "让读者看到 setLease 会新建或关闭 primaryCh，从而理解在途请求能感知主备失效"),
          ("sequence-diagram", "租约失效到 Recover 再到通知环境的时序",
           "让读者看到 Recover 在所有 DB 上逐个执行，从而理解切换完成前不会出现旧 WAL 残留"),
          ("flow-chart", "journal 存在与 WAL 存在时的两条恢复路径",
           "让读者看到先回滚再 checkpoint，从而理解顺序颠倒会让校验和建立在不一致页上"),
          ("timeline-gantt", "副本流失主到重新连上新主的时间重叠",
           "让读者看到 Recover 在新循环开始前完成，从而理解旧主不会用旧校验和去接新流")]),

        ("集群 ID 门禁",
         "每个集群有 LFSC 前缀的固定 ID，误配两个集群的节点不会互相连上",
         [("struct-layout", "20 字节集群 ID 的前缀与随机段",
           "让读者看到 GenerateClusterID 只随机后半段、校验同时查长度和前缀，从而理解误填字符串会被启动拒绝"),
          ("flow-chart", "本地 ID 与租约 ID 的三种比对分支",
           "让读者看到两边都为空才生成、非空就必须相等，从而理解旧集群不会被新节点污染"),
          ("matrix-grid", "本地有/无 ID × 租约有/无 ID 的准入格",
           "让读者看到只有匹配或都可初始化两格能继续，从而理解跨集群误连不会静默发生")]),

        ("租约交接 Handoff 与主备换位",
         "运维发一次 promote，当前主节点把租约 ID 沿复制流交给候选节点，自己退出主态",
         [("sequence-diagram", "promote 请求、租约 Reload、HandoffStreamFrame 的往返",
           "让读者看到交接走已有复制连接而非新通道，从而理解候选节点必须先是订阅者"),
          ("step-machine", "processHandoff 最后一次续租再投递 nodeID 的推进",
           "让读者看到 5 秒超时保护 HandoffCh 投递且失败时原主继续当主，从而理解交接失败不会留下无主窗口"),
          ("graph-relate", "Store、Subscriber、Lease 与流的指向",
           "让读者看到 handoffCh 挂在订阅者上并且 processHandoff 先查订阅者还在线，从而理解只有已连接节点才能接收租约"),
          ("timeline-gantt", "旧主退出与新主 AcquireExisting 的时间重叠",
           "让读者看到新主复用同一 lease ID，从而理解交接不经过 TTL 过期等待")]),
    ]),

    ("E HTTP 复制协议", [
        ("HTTP 服务端点路由",
         "运维可以用 /info 看角色、用 /events 订阅事件；副本用 /tx 和 /stream 完成复制",
         [("flow-chart", "serveHTTP 的路径与方法分派",
           "让读者看到每个路径只允许固定方法，从而理解误用 GET 触发写不会被悄悄接受"),
          ("matrix-grid", "端点 × 读写权限的对照格",
           "让读者看到 /halt、/tx、/stream 只接受 POST，从而理解运维接口与复制接口不会互相串"),
          ("arch-layers", "Server、Store 与 DB 的依赖层次",
           "让读者看到处理器只调 Store 与 DB 的公开方法，从而理解协议改动不碰文件实现")]),

        ("流帧协议与读取",
         "主副本之间用 7 种帧传 LTX、就绪、心跳、交接与水位，帧头是统一的大端类型码；"
         "各类 StreamFrame、PosMismatchError 与 ProxyServer 配合完成复制",
         [("struct-layout", "帧类型码与各帧负载字段的排布",
           "让读者看到 LTX 帧带 Size 与 Name、心跳帧只带时间戳，从而理解读端能按类型直接分派"),
          ("collection-state", "一次连接上依次出现的帧类型序列",
           "让读者看到 ready 之后才进入常规 LTX/心跳循环，从而理解初始复制集合何时算完成"),
          ("flow-chart", "ReadStreamFrame 遇到未知类型码的出口",
           "让读者看到未知类型直接报错而非跳过，从而理解版本不兼容会显式暴露")]),

        ("副本位置定位与快照回退",
         "副本上报每个库的 TXID 与校验和；主节点缺这段历史就回退到全量快照",
         [("trace-path", "从 posMap 到逐库 LTX 列表的轨迹",
           "让读者看到按 TXID 从 remote+1 收集文件，从而理解为什么中间缺一个文件就必须回退"),
          ("flow-chart", "位置相等、超前、落后三种分支",
           "让读者看到 remotePos.TXID 超前或同 TXID 校验和不同都返回 PosMismatchError，从而理解脑裂不会靠 TXID 蒙混过关"),
          ("graph-relate", "streamDB、streamLTX 与 streamLTXSnapshot 的调用",
           "让读者看到快照与增量共用同一帧写出入口，从而理解副本侧无需区分两种来源，快照会让接收端清掉旧 LTX 文件"),
          ("state-diff", "快照回退前后副本 pos 与文件集合的变化",
           "让读者看到快照会清掉旧 LTX 文件，从而理解回退后不会重放已被覆盖的历史")]),

        ("分块传输与 LZ4 压缩",
         "大小未知的快照流被切成带长度的块，chunk.Reader 按块解码，压缩开关通过 LTX 头标志位传给对端",
         [("array-segments", "块长度字段与负载字节的分段",
           "让读者看到 0 被保留为结束块、长度用大端 uint16，从而理解读取端能明确知道何时结束"),
          ("step-machine", "Writer 写入、Close 补结束块的推进",
           "让读者看到重复 Close 是空操作，从而理解延迟清理不会写出第二个结束标记"),
          ("curve-plot", "压缩开关与带宽、CPU 占用的取舍",
           "让读者看到压缩降低传输量但增加编码开销，从而理解默认关闭适合低延迟内网")]),
    ]),

    ("F 副本、代理与可观测", [
        ("副本 LTX 流处理与脑裂防护",
         "副本按位置逐帧应用 LTX；发现本地节点号、校验和或位置不符时分别跳过或拒绝",
         [("sequence-diagram", "收到 LTX 帧到写盘、改名、应用的往返",
           "让读者看到临时文件 fsync 后才改名，从而理解掉电不会留下半份事务"),
          ("flow-chart", "自产事务、位置不符、快照三种分叉",
           "让读者看到 NodeID 等于自己时校验后丢弃，从而理解副本自己写回的事务不会形成环"),
          ("state-diff", "收到新 LTX 前后 remoteHaltLock 与 primaryTimestamp 的变化",
           "让读者看到持有远端锁时收到 LTX 会先清锁，从而理解过期锁不会挡住后续复制"),
          ("matrix-grid", "位置匹配 × 校验和匹配的四种裁决格",
           "让读者看到只有两者都一致才应用，从而理解分叉数据库不会被悄悄合并")]),

        ("HTTP 代理的读一致性与写重定向",
         "代理用 TXID cookie 让读请求等到副本追平，写请求则重定向到当前主节点",
         [("flow-chart", "直通、只读等待与写重定向的分派",
           "让读者看到 passthrough 正则优先级最高，从而理解健康检查不会被一致性等待卡住"),
          ("sequence-diagram", "带 cookie 的读请求等待追平再转发的时序",
           "让读者看到轮询用 PollTXIDInterval 与超时双约束，从而理解落后副本不会无限挂住请求"),
          ("timeline-gantt", "写到达副本、fly-replay 到主节点的时间线",
           "让读者看到副本只回一个 fly-replay 重定向头，从而理解写入始终只有主节点执行"),
          ("curve-plot", "最大允许延迟与读可用性、陈旧度的取舍",
           "让读者看到阈值调低拒绝率上升但数据更新，从而理解 MaxLag 是业务侧决策")]),

        ("延迟监控与可观测",
         "应用读 .lag 就知道副本落后多少毫秒；/events 与 /debug/vars 给出角色与锁状态",
         [("graph-relate", "primaryTimestamp、Lag 与 .lag 文件的链路",
           "让读者看到只有 ready 后才记录时间戳，从而理解初始复制期间不会报出假延迟"),
          ("struct-layout", "事件类型与附加数据的字段布局",
           "让读者看到 init/tx/primaryChange 三类各有数据结构，从而理解订阅者能按类型解码"),
          ("state-diff", "主备角色切换前后 Environment 标记的变化",
           "让读者看到 SetPrimaryStatus 用 unix socket 写 fly 机器 metadata 且失败只重试五次，从而理解主备展示是信息性的而非正确性的前提"),
          ("collection-state", "一次 expvar 输出里的锁状态快照",
           "让读者看到每个 DB 列出 PENDING/SHARED/WRITE 等状态，从而理解排障不需要进进程")]),

        ("长期备份流与 LTX 保留策略",
         "主节点把 LTX 增量推到备份服务；本地文件按保留期回收，远端已持久化才允许删除",
         [("arch-layers", "Store、BackupClient 与文件/lfsc 两种后端",
           "让读者看到备份实现藏在接口后，从而理解本地目录与远端服务可互换"),
          ("timeline-gantt", "变更发生、批量延迟与备份推送的时间重叠",
           "让读者看到 BackupDelay 把连续变更合并，从而理解高频写不会打出海量小请求"),
          ("flow-chart", "位置不匹配、远端超前与校验和不同的恢复分支",
           "让读者看到任一分支都回到备份快照重建，从而理解备份服务是数据权威"),
          ("space-scale", "保留期、HWM 与可删除 LTX 文件的区间",
           "让读者看到只有早于保留期且 TXID 小于 HWM 才删，从而理解保留策略不会丢掉未备份数据")]),
    ]),
]


def totals():
    """按页型逐节累加字数：标准页 4,500 字，深页 6,800 字。"""
    pages = sum(len(items) for _, items in GROUPS)
    deep = len(DEEP)
    std = pages - deep
    figs = sum(len(figs) for _, items in GROUPS for _, _, figs in items)
    return {
        "pages": pages,
        "deep": deep,
        "std": std,
        "figs": figs,
        "words": deep * 6800 + std * 4500,
    }
