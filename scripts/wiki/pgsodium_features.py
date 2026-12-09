# -*- coding: utf-8 -*-
"""pgsodium 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / pg-cron 等同域文件同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。pgsodium 不是数据库内核，也不是
分布式 KV 或向量索引，而是一个把 libsodium 密码学原语包装成 SQL 函数的
PostgreSQL 扩展。卡点集中在四件事上：(1) 预加载时靠外部 getkey 脚本取根密钥，
(2) 服务器托管密钥表 + UUID/key_id/context 三套寻址方式，(3) 每个 API 的
bytea 长度校验与零化分配，(4) 透明列加密靠安全标签 + 事件触发器 + 动态
视图/触发器链实现，SQL 侧看不到明文落库。

源码锚点（实测自 D:\\opensource-repos\\extension\\pgsodium；repo_scale.py 记
5,032 行 / 26 个源码文件 / T0-微）：
  src/pgsodium.c                   206 行 —— _PG_init、标签提供者、getkey 取钥
  src/pgsodium.h                   299 行 —— 全部 C 函数声明、零化回调与 ERRORIF
  src/helpers.c                     83 行 —— cmp、base64 编解码与字节缓冲
  src/secretbox.c                  183 行 —— secretbox 加解密与 by_id 变体
  src/aead.c                       498 行 —— IETF AEAD 与确定性 det AEAD 双族
  src/crypto_aead_det_xchacha20.c  185 行 —— S2V 派生 IV 的确定性构造
  src/stream.c / secretstream.c    227 / 13 行 —— xchacha20 流与仅 keygen 的流封装
  src/box.c                        316 行 —— 公密钥对、box 与匿名 seal
  src/sign.c                       286 行 —— 附加/分离/多部分签名状态机
  src/kx.c / signcrypt.c           201 / 265 行 —— 会话密钥交换与签密
  src/signcrypt_tbsbr.c            267 行 —— 签密的底层状态机
  src/hash.c / hmac.c              194 / 293 行 —— 泛型哈希、短哈希与两种 HMAC
  src/auth.c / sha.c               134 / 40 行 —— 认证码与 SHA2
  src/pwhash.c / kdf.c             140 / 119 行 —— 口令哈希与密钥派生
  src/derive.c / random.c           42 / 103 行 —— 服务器派生与随机数族
  src/ipcrypt.c                    651 行 —— ipcrypt det/pfx/nd/ndx 全族
  extension/pgsodium--2.0.2--3.0.0.sql  559 行 —— 三角色、key 表、valid_key、TCE 全链
  extension/pgsodium--3.0.4--3.0.5.sql  约 885 行 —— raw_key/parent_key 与 key_type 扩充
  extension/pgsodium--3.0.7--3.1.0.sql  424 行 —— crypto_sign_update_agg 两个聚合
  extension/pgsodium--3.1.10--3.1.11.sql 381 行 —— ipcrypt 的 SQL 绑定与 inet 重载
  test/pgsodium_schema.sql        5,310 行 —— pgTAP 对象与权限契约

**与同域前序项目的对照**：
  - pg-cron 同为 PostgreSQL 扩展，但卡点在 bgworker 调度与 crontab 解析；
    pgsodium 的 C 入口全是 bytea→bytea 变换，没有定时与重试。
  - pgvector 同为 PG 扩展，但暴露的是 vector 类型与三种索引；pgsodium 不建
    索引、不算距离，只有密钥寻址与认证标签。
  - 内核专属的 pd_lower / HeapTuple / VACUUM / MVCC 属于页布局与可见性，
    本扩展只借用 seclabel、event trigger、role 三个钩子，不碰存储页。
  - leveldb 的 LSM/SSTable/WriteBatch、lmdb 的 COW/mmap、memcached 的 slab/LRU、
    向量项目的 HNSW/IVF 都是别的模型，这里一个都不实现。
  - README 宣称透明列加密，源码对应 extension/2.0.2--3.0.0.sql 238–559 行的
    masking_rule → create_mask_view → 事件触发器链，确实有实现；而
    secretstream 在 C/SQL 两层都只有 keygen，README 的流加密叙述超出实际暴露面，
    清单按源码落一条「API 边界」页，不按 README 扩成完整流 API。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
本清单的深页都是跨两三个文件、有多次状态跃迁或多种失败模式的机制链。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "getkey 脚本加载服务器根密钥",
    "pgsodium.key 表的字段与约束",
    "valid_key 视图的过期判定与解密视图",
    "create_key 的派生键与外部键双路径",
    "pgsodium_derive 与 8 字节 context",
    "det_xchacha20 确定性 AEAD 的 S2V 派生",
    "多部分签名 init/update/final 状态机",
    "masking_rule 安全标签解析",
    "decrypted_columns 与 encrypted_columns 表达式生成",
    "create_mask_view 的视图与触发器重建",
    "mask_role、update_masks 与事件触发器",
    "ipcrypt det/pfx 格式保留加密",
    "signcrypt 签密状态链",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 扩展加载与根密钥", [
        ("_PG_init 与 libsodium 初始化",
         "DBA 把扩展放进 shared_preload_libraries 后，后端启动时自动完成 sodium_init 并挂上安全标签提供者；初始化失败直接拒绝启动，不带着未初始化的库继续跑",
         [("step-machine", "从 _PG_init 到注册标签提供者的启动推进",
           "让读者看到 sodium_init 返回 -1 就 elog(ERROR) 并返回、register_label_provider 紧随其后，从而理解为什么普通会话只拿得到标签校验而拿不到根密钥"),
          ("arch-layers", "SQL 函数、C 扩展与 libsodium 的三层依赖",
           "让读者看到 C 层只按 PG_FUNCTION_INFO_V1 暴露 bytea 入口、不自己实现算法，从而理解换 libsodium 版本不需要改 SQL 签名"),
          ("flow-chart", "预加载与非预加载两条初始化出口",
           "让读者看到 process_shared_preload_libraries_in_progress 为假时直接 return，从而理解 CREATE EXTENSION 本身不会触发取钥流程")]),

        ("getkey 脚本加载服务器根密钥",
         "运维把 64 字符十六进制根密钥放在外部脚本里，postmaster 启动时通过管道读回；脚本缺失、不可执行或长度不对都会让启动失败，而不是退化成弱密钥",
         [("sequence-diagram", "_PG_init 到 getkey 脚本的 popen 往返",
           "让读者看到路径由 pgsodium.getkey_script 指定、标准输出经 getline 读回，从而理解根密钥为什么不在扩展配置文件里落盘"),
          ("struct-layout", "secret_buf 到 pgsodium_secret_key 的 64 字符解码布局",
           "让读者看到 64 字符十六进制串经 hex_decode 写进 sodium_malloc 分配的 bytea，从而理解长度不等于 64 就 proc_exit 的原因"),
          ("state-diff", "读取前后 secret_buf 与密钥缓冲的归属变化",
           "让读者看到临时串被 sodium_memzero 零化后 free、密钥留在 sodium_malloc 分配里，从而理解临时缓冲不是密钥的长期存放点"),
          ("flow-chart", "ENOENT、EACCES 与长度不符三条失败出口",
           "让读者看到 access 检查与 secret_len 检查分别给出 errdetail/errhint，从而理解配置错误能按提示定位而不是笼统启动失败")]),

        ("安全标签提供者与标签语法校验",
         "DBA 可以对表、列和角色贴 pgsodium 标签；C 层按对象类别只接受固定前缀，贴错对象在 DDL 当场被拒，不会留下半合法规则",
         [("flow-chart", "按 classId 分派表、列与角色的标签校验分支",
           "让读者看到 RelationRelationId 用 objectSubId 区分表与列、AuthIdRelationId 只收 ACCESS，从而理解同一段标签语法在不同对象上含义不同"),
          ("array-segments", "ENCRYPT WITH 与 DECRYPT WITH VIEW 的字段切分",
           "让读者看到 pg_strncasecmp 只比固定前缀 12/17 字节、余下文本交给 SQL 正则，从而理解 C 层校验与 SQL 层解析的分工点"),
          ("matrix-grid", "对象类型 × 合法标签的四格准入表",
           "让读者看到表只接受 DECRYPT WITH VIEW、列只接受 ENCRYPT WITH，从而理解贴错对象为何在 SECURITY LABEL 语句执行时就失败")]),

        ("enable_event_trigger 与 getkey_script 两个 GUC",
         "运维可以会话级关掉自动掩码重建，也可以部署时指定取钥脚本的绝对路径；两者生效时机不同，改错地方不会被静默接受",
         [("struct-layout", "两个 GUC 的 context 与默认值字段",
           "让读者看到 enable_event_trigger 是 PGC_USERSET 而 getkey_script 是 PGC_POSTMASTER，从而理解改脚本路径必须重启、开关重建可以会话级切换"),
          ("state-diff", "切换 enable_event_trigger 前后掩码重建行为差异",
           "让读者看到变量只拦截重建流程、已贴标签与已建视图不变，从而理解临时关掉自动重建不会丢现有掩码"),
          ("graph-relate", "GUC、取钥路径与掩码重建的依赖关系",
           "让读者看到两个变量分别挂在启动期与 DDL 期、互不引用，从而理解它们不是同一类配置")]),
    ]),

    ("B 托管密钥与派生", [
        ("pgsodium.key 表的字段与约束",
         "开发者拿一个 UUID 就能调用加密函数；应用看不到原始密钥，因为 key 表只存派生参数或经父键加密后的外部密钥，并给默认键加了唯一约束",
         [("struct-layout", "key 表从 id 到 associated_data 的列顺序",
           "让读者看到 uuid 主键、bigserial key_id、8 字节 key_context 与 timestamptz 过期字段排在同一行，从而理解一行元数据同时服务 UUID 查找与派生查找"),
          ("state-diff", "3.0.0 与 3.0.5 两版 key 表字段的变化",
           "让读者看到新增 raw_key/raw_key_nonce/parent_key 且 comment/user_data 改名，从而理解派生 key 管理被外部密钥能力扩展而不是替换"),
          ("matrix-grid", "派生键与外部键的字段取值对照",
           "让读者看到 raw_key 非空时 key_id/key_context 必须为空且 parent_key 非空，从而理解 CHECK 约束锁死两条互斥路径"),
          ("collection-state", "key_status 枚举的四种状态与默认键索引",
           "让读者看到 valid/default/expired/invalid 是枚举且 default 有唯一索引，从而理解系统里最多只有一个默认键")]),

        ("valid_key 视图的过期判定与解密视图",
         "应用只查 valid_key 拿可用 UUID，密钥管理员查解密视图看外部密钥明文；两个视图对同一行给出不同可见性，且过期条件在 3.0.7 被修正",
         [("state-diff", "3.0.5 与 3.0.7 两版 valid_key 过期条件的反转",
           "让读者看到 expires < now() 被改成 expires > now()，从而理解早期版本把过期键当有效键的缺陷在哪里"),
          ("array-segments", "解密视图相对 key 表新增的 decrypted_raw_key 计算列",
           "让读者看到视图多出解密后的原始密钥列、raw_key 仍是密文存储，从而理解读取边界与明文存储是两回事"),
          ("graph-relate", "key 表、valid_key 与解密视图的读取关系",
           "让读者看到两个视图都从同一张 key 表投影、授权对象不同，从而理解应用按最小权限选视图"),
          ("flow-chart", "按 key_uuid 查找时的 STRICT 与 key_type 过滤",
           "让读者看到 SELECT INTO STRICT 找不到或多于一行都报错、key_type 必须匹配，从而理解误用 UUID 不会静默拿错算法的密钥")]),

        ("create_key 的派生键与外部键双路径",
         "密钥管理员调用 create_key() 就能生成内部派生键，也可以传入外部原始密钥让系统用父键加密保存；调用方始终只拿到 UUID",
         [("step-machine", "create_key 按 raw_key 是否为空选择插入字段",
           "让读者看到 raw_key 为空才 nextval 生成 key_id、非空则生成 nonce 并建 aead-det 父键，从而理解两类键不是同一条插入语句"),
          ("sequence-diagram", "外部密钥加密入库再解密返回的往返",
           "让读者看到 raw_key 用父键经 crypto_aead_det_encrypt 入库、视图里 decrypted_raw_key 现算，从而理解调用方拿 UUID 时不需要碰明文存储"),
          ("flow-chart", "status/key_type/expires 三类可选参数的默认分支",
           "让读者看到 key_type 默认 aead-det、expires 可为 NULL、associated_data 默认 associated，从而理解最小调用只需 create_key()"),
          ("state-diff", "插入前后 key 表与 valid_key 的可见行差异",
           "让读者看到新行先落进 key 表再投影到 valid_key，从而理解 SECURITY DEFINER 的视图读取为什么要放在同一函数里")]),

        ("keyiduser / keyholder / keymaker 三级角色",
         "运维把应用账号放进 keyiduser 就只能按 UUID 用密钥，密钥管理员用 keymaker 建改删键；默认 PUBLIC 没有任何对象权限",
         [("matrix-grid", "三角色 × 表/函数/schema 的权限格",
           "让读者看到 keyiduser 只 SELECT valid_key、keymaker 能改 key 表，从而理解应用账号不该拿到 keymaker"),
          ("graph-relate", "角色之间的 GRANT 继承链",
           "让读者看到 keymaker 继承 keyholder、keyholder 继承 keyiduser，从而理解收权要从顶层角色入手"),
          ("flow-chart", "REVOKE PUBLIC 后再逐个 GRANT 的授权顺序",
           "让读者看到 3.0.0 先 REVOKE ALL ON SCHEMA FROM PUBLIC、随后按函数逐个 GRANT，从而理解默认拒绝不是靠漏配实现的")]),

        ("pgsodium_derive 与 8 字节 context",
         "开发者可以调用 derive_key(id, len, context) 从一个根密钥得到任意子密钥；同一 id 与 context 永远得到同一结果，不同 context 之间互不可推",
         [("struct-layout", "subkey_id/subkey_size/context 的取值约束",
           "让读者看到 ERRORIF 同时检查子密钥长度在 crypto_kdf_BYTES_MIN/MAX 之间与 context 恰好 8 字节，从而理解 context 不是任意字符串"),
          ("trace-path", "从 UUID 到 key_id+context 再到子密钥的查找轨迹",
           "让读者看到 by_id 系列先查 valid_key 再调 pgsodium_derive_helper，从而理解应用从不接触根密钥本身"),
          ("space-scale", "单一根密钥可派生的 2^64 个子密钥空间",
           "让读者看到 subkey_id 是无符号 64 位、子密钥长度 16–64 字节，从而理解轮换可以按 id 编号推进"),
          ("flow-chart", "根密钥为空与长度越界两条失败路径",
           "让读者看到 pgsodium_derive_helper 先 ERRORIF 空根密钥再验长度，从而理解未预加载的会话无法派生子密钥")]),
    ]),

    ("C 对称加密与 AEAD", [
        ("secretbox 加解密与 by_id 变体",
         "开发者用 keygen/noncegen 拿密钥和一次性 nonce，调用 secretbox 加密；也可以改用 by_id 版本让系统按 UUID 自动派生密钥",
         [("struct-layout", "密文 = MAC + 明文的 bytea 布局",
           "让读者看到 result_size 是 crypto_secretbox_MACBYTES 加消息长度，从而理解解密前为什么要先扣掉 MAC 长度"),
          ("flow-chart", "nonce/key 长度与密文过短的分叉",
           "让读者看到 open 路径先检查消息长于 MACBYTES，从而理解截断密文在调用底层函数前就被拒绝"),
          ("graph-relate", "keygen、noncegen、加密、解密与 by_id 的函数族关系",
           "让读者看到 by_id 版本只把显式 key 换成 derive_helper 结果，从而理解两套 API 产出同样的密文格式")]),

        ("IETF AEAD 的 associated data",
         "应用可以把不加密但必须认证的表头、行号作为附加数据传入，密文被改动或附加数据不匹配都会解密失败",
         [("array-segments", "message / additional / nonce / key 四参数的分段角色",
           "让读者看到 associated 可为 NULL 并以长度 0 传入，从而理解附加数据不进密文却参与认证"),
          ("state-diff", "加密前后 bytea 长度与认证标签的变化",
           "让读者看到输出多出 IETF_ABYTES、解密按同样字节扣减，从而理解密文长度是可预测的而不是随机的"),
          ("flow-chart", "associated 为 NULL 与非 NULL 的加密分支",
           "让读者看到指针与长度成对传空值或实参，从而理解可选参数在 C 层是显式空值而不是省略")]),

        ("det_xchacha20 确定性 AEAD 的 S2V 派生",
         "同样明文与密钥总得到同样密文，适合对加密列做等值匹配；nonce 可以省略且仍安全，因为 IV 由字符串到向量的方式确定性派生",
         [("step-machine", "S2V 依次吸收 AD、nonce 与明文的推进",
           "让读者看到 s2v_dbl256 与 s2v_xor 交替更新 d，从而理解同一明文加密钥为何得到同一初始化向量"),
          ("struct-layout", "subkeys 64 字节切成 ka 与 ke 两段",
           "让读者看到 ka 取前 32 字节、ke 取后 32 字节，从而理解派生密钥与加密密钥互不复用"),
          ("matrix-grid", "nonce 为空与非空、AD 为空与非空的四种路径",
           "让读者看到四种组合都进入同一个 s2v 函数，从而理解默认 nonce 为空仍得到确定性结果"),
          ("curve-plot", "省略随机 nonce 与可重复密文的权衡",
           "让读者看到 det 变体放弃随机性换取可检索的重复密文，从而理解它适合等值查询而不是高熵场景")]),

        ("stream xchacha20 与 xor_ic 计数器",
         "开发者可以生成任意长度的密钥流，也可以对大消息分块加解密并从指定块号续接，不必一次把整条消息装进内存",
         [("step-machine", "xor_ic 按初始计数器生成密钥流的推进",
           "让读者看到 ic 作为独立 bigint 参数传给 crypto_stream_xchacha20_xor_ic，从而理解分块流可以从任意块续接"),
          ("struct-layout", "key/nonce/ic 三类输入的尺寸约束",
           "让读者看到 nonce 必须等于 crypto_stream_xchacha20_NONCEBYTES、key 等于 KEYBYTES，从而理解错位参数在 C 层就被拦下"),
          ("graph-relate", "stream、xor、xor_ic 与 by_id 四个入口的复用关系",
           "让读者看到 by_id 只多一步 derive_helper，从而理解流式 API 与托管密钥是正交的两层")]),

        ("secretstream keygen 与 API 边界",
         "密钥管理员可以生成 secretstream 密钥，但当前版本没有把初始化、推送和拉取暴露成 SQL 函数，规划按源码边界说明",
         [("arch-layers", "secretstream 在 C 层与 SQL 层的暴露范围",
           "让读者看到 C 文件只实现 keygen 一个函数、SQL 层也只绑定 keygen，从而理解文档里的流封装不在这里完整实现"),
          ("space-scale", "KEYBYTES 与缓冲区分配的关系",
           "让读者看到零化分配按 KEYBYTES 加变长头计算，从而理解缓冲区不是按消息长度规划"),
          ("state-diff", "仅 keygen 与完整流封装的能力差异",
           "让读者看到缺少 init 等状态推进入口，从而理解该 API 目前无法在 SQL 里完成一条消息流")]),
    ]),

    ("D 哈希、认证与随机数", [
        ("randombytes 随机数族",
         "应用可以取 32 位随机数、按上界取均匀随机数、取任意长度随机字节，或用固定种子复现测试向量",
         [("flow-chart", "random/uniform/buf/buf_deterministic 四条出口",
           "让读者看到 uniform 先校验上界非空、buf 按 size 分配，从而理解不同返回类型共享同一层 ERRORIF 检查"),
          ("struct-layout", "种子与确定性输出的长度关系",
           "让读者看到 seed 固定 randombytes_SEEDBYTES、输出按参数 size，从而理解同种子同输出可复现"),
          ("matrix-grid", "随机与确定性四种调用的输入对照",
           "让读者看到只有 buf_deterministic 需要种子，从而理解它用于测试而不是密钥生成")]),

        ("generichash 与 shorthash",
         "开发者可用 BLAKE2b 做带可选密钥的通用哈希，也可用短哈希给哈希表或概率结构生成不可预测的短键",
         [("struct-layout", "generichash 可选密钥与 shorthash 必需密钥的差异",
           "让读者看到 generichash 的密钥可为 NULL、shorthash 必须 KEYBYTES，从而理解前者通用哈希后者带密钥短哈希"),
          ("flow-chart", "可选密钥长度的 MIN/MAX 校验分叉",
           "让读者看到长度落在区间外才 ERRORIF，从而理解自定义密钥长度不是任意的"),
          ("space-scale", "泛型哈希输出与短哈希 64 位的体积对比",
           "让读者看到短哈希只有 64 位不具备抗碰撞性，从而理解它只适合哈希表索引")]),

        ("auth / hmacsha512 / hmacsha256 认证族",
         "应用可以给消息算认证码并在线验证，也可以让系统按托管密钥 UUID 取密钥，撤销密钥后旧认证码自然失效",
         [("matrix-grid", "普通认证与两种 HMAC 的密钥/输出长度格",
           "让读者看到 hmacsha512 与 hmacsha256 各有独立 KEYBYTES 和 BYTES，从而理解三族不能互换密钥"),
          ("graph-relate", "MAC 生成、验证与 by_id 变体的配对关系",
           "让读者看到每个生成函数都有对应 verify，从而理解验签不靠字符串直接比较"),
          ("sequence-diagram", "by_id 版本查 valid_key 再算 MAC 的往返",
           "让读者看到 key_id 与 key_context 先换出真实密钥，从而理解撤销键会让旧认证码验证失败")]),

        ("pwhash 口令哈希与验证",
         "应用可以生成盐、从口令派生定长密钥，或用自描述字符串保存口令校验值；验证被故意做成高成本以抵抗暴力破解",
         [("step-machine", "saltgen、pwhash、pwhash_str、verify 的推进",
           "让读者看到 pwhash 用 OPSLIMIT_MODERATE 与 MEMLIMIT_MODERATE 固定成本，从而理解口令验证被故意做成 CPU 和内存密集"),
          ("struct-layout", "pwhash 输出与 pwhash_str 封装的字节布局",
           "让读者看到前者输出 crypto_box_SEEDBYTES、后者 STRBYTES 且自带参数，从而理解字符串版本可以自描述验证"),
          ("flow-chart", "口令长度越界与盐长度不符的失败分支",
           "让读者看到 PASSWD_MIN/MAX 与 SALTBYTES 两道检查，从而理解弱口令在 C 层就被拒")]),

        ("helpers：常量时间比较与 base64",
         "开发者可以用常量时间比较避免时序泄漏，也可以用 URL 安全无填充的 base64 在数据库与客户端之间搬运二进制值",
         [("step-machine", "cmp 逐字节异或累积 m 的比较推进",
           "让读者看到循环不提前 return 而是 m 持续或上异或值，从而理解比较时间不泄露前缀匹配长度"),
          ("array-segments", "bytea 到 URLSAFE_NO_PADDING base64 的分段编码",
           "让读者看到 ENCODED_LEN 先算长度再写进零化文本缓冲，从而理解输出缓冲不会溢出"),
          ("state-diff", "编码失败前后二进制与 base64 的长度关系",
           "让读者看到解码先按上界估算再 SET_VARSIZE 收缩，从而理解解码缓冲按最坏情况分配")]),
    ]),

    ("E 公钥、签名与密钥交换", [
        ("box 密钥对与匿名封箱",
         "双方只需交换公钥就能加密通信；匿名封箱只用接收方公钥，接收方能验证完整性但无法证明发送者身份",
         [("graph-relate", "keypair、seed_keypair、box、open、seal 的密钥流向",
           "让读者看到 seal 只需接收方公钥、seal_open 需公私钥对，从而理解匿名发送无法反证发送者"),
          ("struct-layout", "keypair 复合返回类型的 public/secret 两列",
           "让读者看到两个 bytea 经 tuple 打包成 record，从而理解 SQL 侧用两列展开的用法"),
          ("flow-chart", "nonce/公钥/密钥长度校验的失败出口",
           "让读者看到每类输入各有独立长度断言，从而理解错误密钥不会进入底层加密函数")]),

        ("sign 附加签名与分离签名",
         "开发者可以把签名直接附在消息后，也可以只产生一个独立签名供外部系统保存；验证返回布尔值而不是抛异常",
         [("state-diff", "附加签名与分离签名的字节布局差异",
           "让读者看到前者在消息后接 crypto_sign_BYTES、后者只返回签名，从而理解两种模式适合不同存储形态"),
          ("flow-chart", "keypair、sign、open、detached、verify 的入口分派",
           "让读者看到分离签名单独产出、验证返回布尔，从而理解验签失败不是一个可捕获的 SQL 错误"),
          ("struct-layout", "签名、消息与公钥三参数的尺寸约束",
           "让读者看到分离验证只校验公钥长度、签名由底层处理，从而理解不同 API 的校验粒度并不一致")]),

        ("多部分签名 init/update/final 状态机",
         "大消息不必一次装进内存：先 init 得到状态 bytea，多次 update 累积消息，最后 final_create 出签名或 final_verify 验签",
         [("step-machine", "init 到多次 update 再到 final_create 的状态推进",
           "让读者看到每次 update 用 PG_GETARG_BYTEA_P_COPY 拷贝状态，从而理解状态跨 SQL 调用传递靠值而不是会话变量"),
          ("struct-layout", "crypto_sign_state 被塞进 bytea 的布局",
           "让读者看到按 VARHDRSZ 加状态结构大小分配，从而理解状态体积由底层库决定而非消息长度"),
          ("state-diff", "final_create 前后 state 与签名的归属",
           "让读者看到 final_create 释放状态副本后只返回签名，从而理解状态是一次性消费的"),
          ("flow-chart", "final_verify 与 final_create 共享状态的分叉",
           "让读者看到两条路径都以拷贝态进入底层函数，从而理解验签不会破坏传入的状态 bytea")]),

        ("crypto_sign_update_agg 聚合签名",
         "应用可以用 SQL 聚合把多条消息片段汇成一个签名状态，也可以把一个已有状态作为聚合初值续接",
         [("graph-relate", "agg1/agg2 与两个聚合重载的指向",
           "让读者看到 agg2 额外接收初始状态，从而理解带初值的聚合能续接之前的签名流"),
          ("step-machine", "COALESCE(state, init()) 的首次推进",
           "让读者看到 agg1 用 COALESCE 填初始态，从而理解 NULL 状态不需要用户手工初始化"),
          ("flow-chart", "PARALLEL unsafe 与顺序敏感的取舍",
           "让读者看到聚合声明 PARALLEL unsafe 且注释强调顺序不变，从而理解并行执行会破坏签名顺序")]),

        ("kx 会话密钥交换",
         "客户端与服务端各自用对方公钥和己方私钥算出一对收发密钥，不需要事先共享秘密就能建立对称会话",
         [("sequence-diagram", "客户端与服务端各自计算 rx/tx 的往返",
           "让读者看到两端函数参数顺序互为镜像，从而理解两端得到成对但方向相反的密钥"),
          ("struct-layout", "密钥对与会话密钥复合类型的两列布局",
           "让读者看到收发两把密钥经 tuple 打包，从而理解 SQL 侧列序是 rx 在前、tx 在后"),
          ("matrix-grid", "client/server × 公钥/私钥的输入组合格",
           "让读者看到客户端用自己私钥加对方公钥、服务端反之，从而理解交换不需要预共享秘密")]),
    ]),

    ("F 透明列加密与权限", [
        ("masking_rule 安全标签解析",
         "DBA 给列贴一条 ENCRYPT WITH 标签，系统用正则抽出密钥 UUID、 associated 列、nonce 列和解密视图名，形成一条机器可读规则",
         [("array-segments", "安全标签正则的五个捕获组分段",
           "让读者看到密钥 UUID、密钥列、关联列、nonce 列与视图名各自捕获，从而理解一条标签同时驱动加密与授权"),
          ("graph-relate", "安全标签、列属性与 masking_rule 的关联",
           "让读者看到标签的对象号连到表、子对象号连到列序号，从而理解列级标签为什么能定位到具体字段"),
          ("flow-chart", "3.0.0 与 3.0.7 两版正则的变化分叉",
           "让读者看到关联列从单列变成括号包裹多列、视图名来自 DECRYPT WITH VIEW，从而理解规则语法是向后扩展的"),
          ("collection-state", "DISTINCT ON 去重后的规则集合",
           "让读者看到同一列的多条标签按优先级只留一条，从而理解冲突标签有确定胜者")]),

        ("decrypted_columns 与 encrypted_columns 表达式生成",
         "掩码视图把密文列解密成明文投影给授权角色，写入触发器把明文列重新加密后落到基表；两边都按同一套规则拼 SQL",
         [("array-segments", "SELECT 投影中明文列与解密列的分段",
           "让读者看到无标签列原样输出、有标签列追加解密函数调用，从而理解掩码视图对应用表现为列变多"),
          ("state-diff", "写入触发器里 new 列被密文替换的前后对比",
           "让读者看到生成表达式把 new 列改成编码后的密文，从而理解明文不落在基表"),
          ("flow-chart", "找不到密钥规则时跳过加密的分支",
           "让读者看到列没有匹配规则就跳过，从而理解未贴标签的列保持明文"),
          ("trace-path", "关联列与 nonce 列到函数实参的轨迹",
           "让读者看到缺失列被替换成空串字面量或 NULL，从而理解可选标签字段也有确定取值")]),

        ("create_mask_view 的视图与触发器重建",
         "一次 DDL 事件后系统按规则里的 DECRYPT WITH VIEW 名字建出解密视图，并在源表上挂好写入加密触发器；调试开关只打印不改写",
         [("step-machine", "建视图、建加密函数、挂 BEFORE INSERT 触发器的推进",
           "让读者看到两段动态 SQL 依次执行后再 mask_role 授权、视图名取自 masking_rule.view_name，从而理解一次重建同时产出读视图、写触发器与角色授权"),
          ("arch-layers", "源表、掩码视图与加密触发器的分层",
           "让读者看到视图位置由规则指定、触发器挂在源表，从而理解 3.0.7 起视图不再固定在 pgsodium_masks schema"),
          ("sequence-diagram", "INSERT 到源表触发加密函数的往返",
           "让读者看到行级触发器在写入前改写新记录，从而理解密文是在落库前生成的"),
          ("state-diff", "调试开关前后的输出行为差异",
           "让读者看到开启后只是 NOTICE 出语句、执行路径不变，从而理解调试模式不会生成半成品视图")]),

        ("mask_role、update_masks 与事件触发器",
         "新贴安全标签后事件触发器自动重建掩码视图并给被屏蔽角色授权；运维也能手工重建，不必重启数据库",
         [("sequence-diagram", "SECURITY LABEL DDL 触发事件触发器重建视图的往返",
           "让读者看到触发器在 ddl_command_end 上调用更新函数，从而理解新贴标签后无需手工重建"),
          ("graph-relate", "角色授权与视图权限的关系",
           "让读者看到被屏蔽角色先获得 keyiduser 身份再拿到掩码视图权限，从而理解角色同时需要密钥权限和视图权限"),
          ("flow-chart", "update_masks 扫描安全标签的定位分支",
           "让读者看到只挑普通表、分区表和外部表，从而理解其他对象不会触发视图重建"),
          ("struct-layout", "事件触发器 WHEN TAG 的 DDL 标签列表",
           "让读者看到列表包含 ALTER TABLE、SECURITY LABEL 与 SELECT INTO，从而理解哪些 DDL 会触发重建")]),
    ]),

    ("G ipcrypt 与签密", [
        ("ip2bin/bin2ip 与 inet 重载",
         "应用可以把文本或 inet 类型的 IP 地址转成 16 字节二进制再加密，结果仍是一个 IPv4 映射的 IPv6 地址",
         [("struct-layout", "IPv4 映射 IPv6 的 16 字节二进制表示",
           "让读者看到转换函数固定分配 16 字节、反向转换强制输入 16 字节，从而理解 IPv4 也按 16 字节处理"),
          ("flow-chart", "inet 重载先取主机地址再转换再加密的分支",
           "让读者看到 SQL 包装先取文本形式再转二进制，从而理解 inet 重载只是包装而不是新算法"),
          ("graph-relate", "文本、二进制与 inet 三种入参的重载关系",
           "让读者看到同一函数名按参数类型分派，从而理解调用方不必手工转换格式")]),

        ("ipcrypt det/pfx 格式保留加密",
         "日志脱敏时可以把 IP 地址换成另一个合法 IP：确定性版本便于关联分析，保留前缀版本让同网段仍落在同网段",
         [("matrix-grid", "det 与 pfx 的密钥长度和保持性质对照",
           "让读者看到 det 用 16 字节置换、pfx 用 32 字节双置换，从而理解前缀保持要付出更长密钥"),
          ("step-machine", "pfx 两次置换异或的前缀保持推进",
           "让读者看到保留前缀变体本质是两段置换结果相异或，从而理解同网段加密后仍在同一网段"),
          ("space-scale", "16 字节输入输出与地址空间的关系",
           "让读者看到输入输出固定 16 字节，从而理解格式保留不扩大密文体积"),
          ("flow-chart", "按 UUID 取外部密钥或派生键的分支",
           "让读者看到解密后的原始密钥非空时直接用它、否则用 key_id 与 context，从而理解两种托管键走同一入口")]),

        ("ipcrypt nd/ndx 非确定性加密与 tweak",
         "不想让同一 IP 每次都得到同样密文时，可以用带 tweak 的非确定性变体；tweak 可以随机生成也可以由托管密钥派生",
         [("step-machine", "tweakgen 生成 8/16 字节 tweak 再参与加密",
           "让读者看到 nd 用 8 字节、ndx 用 16 字节 tweak 且可按 id 派生，从而理解同一地址多次加密得到不同密文"),
          ("struct-layout", "四种 ipcrypt 变体在 key_type 枚举中的扩展",
           "让读者看到 3.1.11 一次加入四个变体值、3.0.5 加入 secretstream，从而理解托管密钥表用枚举区分算法"),
          ("matrix-grid", "四种变体的确定性与 tweak 长度格",
           "让读者看到只有 det/pfx 是确定性、nd/ndx 带 tweak，从而理解按业务是否需要关联分析来选变体")]),

        ("signcrypt 签密状态链",
         "发送方先做一次协商得到状态和共享密钥，再对密文签名；接收方按相反顺序验证，整套流程在 SQL 层用多个函数串接",
         [("sequence-diagram", "keypair、sign_before、sign_after、verify 的往返",
           "让读者看到协商阶段一次产出状态与共享密钥，从而理解签密的准备阶段与签名阶段分离"),
          ("struct-layout", "状态与签名 bytea 的尺寸约束",
           "让读者看到状态按状态结构大小分配、签名按签名长度分配，从而理解状态体积与消息长度无关"),
          ("step-machine", "sign_before 到 sign_after 的状态推进",
           "让读者看到后一步消费状态与发送方私钥产出签名，从而理解状态是跨调用的一次性凭据"),
          ("graph-relate", "底层签密实现与 SQL 函数族的对应关系",
           "让读者看到 C 层只暴露少数入口、其余由 SQL 串接，从而理解完整验证链不是一个函数")]),
    ]),
]


def totals():
    pages = figs = deep = 0
    for _, items in GROUPS:
        for feat, cap, figlist in items:
            pages += 1
            figs += len(figlist)
            if feat in DEEP:
                deep += 1
    words_lo = deep * 6800 + (pages - deep) * 4500
    return dict(pages=pages, figs=figs, deep=deep, std=pages - deep, words=words_lo)


if __name__ == "__main__":
    t = totals()
    print(f"特性 {t['pages']} 条 → 页 {t['pages']}")
    print(f"图 {t['figs']} 张，平均 {t['figs']/t['pages']:.1f}")
    print(f"深页 {t['deep']} / 标准 {t['std']}")
    print(f"正文约 {t['words']:,} 字")
    print()
    for name, items in GROUPS:
        n = sum(len(f) for _, _, f in items)
        print(f"  {name:<24}{len(items):>3} 页 {n:>3} 图  {n/len(items):.1f} 图/页")
