# -*- coding: utf-8 -*-
"""sonic 的特性清单与图规划。

源码锚点（实测自 D:\\opensource-repos\\search\\sonic）：
  core/src/lexer/token.rs          1,275 行 —— 预处理/词法：Unicode 归一化、语言检测、停用词、词元 hash
  core/src/store/kv/mod.rs           768 行 —— RocksDB KV：五类键、IID 分配、批量写入、桶擦除
  core/src/store/fst/mod.rs          401 行 —— FST：前缀/错字查询、pending push/pop、词表建议
  core/src/store/fst/pool.rs         685 行 —— FST 池：按 bucket 打开、janitor、consolidate
  core/src/store/kv/pool.rs          507 行 —— KV 池：按 collection 打开、flush、compact、erase
  core/src/executor/search.rs        513 行 —— 查询编排：精确/前缀/错字/IDF/BM25/打分/分页
  core/src/executor/push.rs           94 行 —— 入库：OID↔IID、term↔IID 双向写入
  core/src/executor/pop.rs           142 行 —— 删除：按 IID 的 term 集合做差集回收
  core/src/config.rs                 326 行 —— 配置：normalization/tokenization/search/store 四组
  server/src/channel/command.rs    1,295 行 —— Sonic Channel：search/ingest/control 三类命令
  server/src/channel/handle.rs       287 行 —— TCP 连接、模式协商、消息分发
  client/src/channel.rs              478 行 —— 客户端连接、命令分块、多路复用
  INNER_WORKINGS.md                  117 行 —— 官方设计说明（KV 键格式/FST 不可变/tasker/查询旅程）
  SCALE.yml 登记：40,456 行 / 151 文件 / T1-小 / 目标 30–45 页

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字
（跨多文件、多次状态跃迁、失败模式多的机制链），**不看挂了几张图**。
"""

# 深页白名单：机制链长、失败模式多、必须跨多文件才能讲清。
DEEP = {
    "FST 不可变图与 pending 增量",
    "lookup_typos_ 的编辑距离自动机",
    "九字节 KV 键的五类路由",
    "OID 到 IID 的 32 位压缩映射",
    "push 的双向倒排写入",
    "pop 的 term 差集回收",
    "search 的四段召回链",
    "BM25-lite 与最小 IDF 过滤",
    "语言检测的快慢双路径",
    "Sonic Channel 的模式协商与命令分发",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [
    ("A 数据与存储抽象", [
        ("collection/bucket/object 的两层命名空间",
         "调用方可以把不同租户的数据放进不同 bucket，同一 bucket 里按 object ID 存结果",
         [("layer-graph", "collection、bucket、object 三级 namespaces 的嵌套形状",
           "让读者看到 FST 按 collection+bucket 打开、KV 按 collection 打开，从而理解为什么 bucket 是第二层而不是扁平键"),
          ("struct-layout", "StoreItemPart 借用的字符串切片与哈希",
           "让读者看到 collection 和 bucket 都只是 &str 包装，从而理解调用方为什么不需要分配对象"),
          ("graph-relate", "一个 bucket 同时关联 KV store 与 FST store",
           "让读者看到同一个 collection+bucket 指向两份存储，从而理解搜索为什么要同时查两处"),
          ("state-diff", "同一个 OID 放进不同 bucket 的隔离效果",
           "让读者看到同名 OID 在不同 bucket 各自映射，从而理解租户隔离在哪里生效")]),

        ("store 的打开、复用与共享锁",
         "多个并发查询可以共享同一份 store，而清空操作会拿写锁把读者挡在外面",
         [("graph-relate", "KvStorePool 与 FstStorePool 的 acquire 路径",
           "让读者看到池按 id 缓存已打开的 store，从而理解重复查询为什么不用每次重新打开文件"),
          ("matrix-grid", "读锁与写锁在多个并发操作间的互斥关系矩阵",
           "让读者看到 erase 拿写锁时 acquire 被阻塞，从而理解清空为什么不会和查询交错"),
          ("state-diff", "首次 acquire 与命中缓存时的文件句柄状态",
           "让读者看到只有第一次真正打开文件，从而理解冷启动与热查询的成本差异")]),

        ("KV/FST 的备份与恢复",
         "运维可以把一个桶的 KV 与 FST 数据导出成备份文件，故障时按路径恢复",
         [("flow-chart", "backup 与 restore 的分派路径",
           "让读者看到两个 store 各自实现同一组备份接口，从而理解恢复为什么要分别处理 KV 与 FST"),
          ("step-machine", "backup_item 逐个词条写入备份文件",
           "让读者看到每条记录被顺序序列化，从而理解大词表备份为什么是流式而不是一次性加载"),
          ("state-diff", "restore 前后 KV 键与 FST 图的对照",
           "让读者看到两份存储一起回到备份时点，从而理解只恢复一边会造成索引不一致")]),

        ("词表遍历与计数 LIST/COUNT",
         "调用方可以列出桶里的全部词元或统计对象数，用来调试索引和做数据核对",
         [("flow-chart", "dispatch_list 与 dispatch_count 的分流",
           "让读者看到两个只读命令走不同 executor，从而理解为什么 COUNT 不碰 FST"),
          ("step-machine", "list_words 按 limit/offset 遍历 FST stream",
           "让读者看到游标按字典序推进，从而理解大词表为什么能分页吐出"),
          ("struct-layout", "get_object_count 从 META_TO_VALUE 读计数",
           "让读者看到对象数存在元数据键里，从而理解 COUNT 为什么是常数时间")]),

        ("RocksDB 打开参数与只读模式",
         "运维可以为不同负载选择是否开启压缩、WAL 和只读模式，让冷数据查询更省资源",
         [("struct-layout", "KvStoreDatabaseConfig 到 rocksdb::Options 的转换",
           "让读者看到配置项被翻译成底层 Options，从而理解改参数为什么要重启才生效"),
          ("flow-chart", "write_ahead_log 开与关的写入路径",
           "让读者看到关闭 WAL 时写批次直接落 memtable，从而理解掉电后未刷盘数据会丢"),
          ("matrix-grid", "只读模式与写操作之间的冲突矩阵",
           "让读者看到只读打开时 PUSH 被拒、QUERY 仍可用，从而理解离线查询怎么部署")]),

        ("配置分组与运行时参数",
         "运维可以按 normalization/tokenization/search/store 四组参数调节引擎行为",
         [("struct-layout", "Config 结构体的四个配置分组",
           "让读者看到每组参数各自成结构，从而理解启动时为什么能分段校验"),
          ("flow-chart", "命令行与配置文件到 Config 的覆盖顺序",
           "让读者看到命令行值最后生效，从而理解容器部署为什么能覆盖默认配置"),
          ("state-diff", "query_alternates_try 调整前后的召回量",
           "让读者看到同一个错字查询返回不同数量候选，从而理解后备尝试的作用")]),

        ("九字节 KV 键的五类路由",
         "开发者可以用一个固定宽度的二进制键表达元数据、倒排、正排和反向映射五种关系",
         [("struct-layout", "KvStoreKey 的 1 字节 idx 加 4 字节 bucket 加 4 字节 route",
           "让读者看到 9 字节被切三段且都用小端序，从而理解为什么键长度固定能省掉变长解析"),
          ("array-segments", "META_TO_VALUE 到 IID_TO_TERMS 五个索引值",
           "让读者看到 keys.rs 只用 0 到 4 五个索引值区分键类型，从而理解 META_TO_VALUE、TERM_TO_IIDS、OID_TO_IID、IID_TO_OID、IID_TO_TERMS 为什么不能 renumber"),
          ("state-diff", "写入前后同一个 9 字节键的三种状态",
            "让读者看到同一段前缀配上不同 route 就是不同键，从而理解固定长度为什么不会让五类键互相覆盖")]),

        ("OID 到 IID 的 32 位压缩映射",
         "用户可以传入任意长的主键，引擎内部只存 32 位整数，长文本索引不会把磁盘撑大",
         [("state-diff", "长 OID 字符串与紧凑 IID 的字节对照",
           "让读者看到用户可见 ID 与内部 ID 分开存，从而理解磁盘占用为什么与 OID 长度无关"),
          ("struct-layout", "StoreObjectIid/StoreObjectOid/StoreTermHash 三个透明包装类型",
           "让读者看到三者都是 repr(transparent) 的新类型，从而理解为什么它们既有类型安全又无额外内存"),
          ("flow-chart", "StoreTermHash::from 的 xxhash32 计算",
           "让读者看到词被固定哈希成 u32，从而理解重复词为什么能直接当 route 用"),
          ("matrix-grid", "NoopU32HasherBuilder 跳过二次哈希的前提",
           "让读者看到哈希值已均匀分布，从而理解 HashMap 为什么能省掉一次 hash 调用")]),
    ]),

    ("B 词法与归一化", [
        ("预处理流水线的六步变换",
         "调用方丢进一段原文，引擎按配置依次做归一化、去停用词和词干化，再吐出可索引的词元",
         [("step-machine", "Preprocessor::preprocess 从原文到 Token 序列的六步",
           "让读者看到 fold、lowercase、stopword、stemming 依次作用，从而理解关掉任一步会改变召回"),
          ("struct-layout", "PreprocessorOutput 同时持有原文与归一化文本",
           "让读者看到两份文本与位置区间并存，从而理解高亮和短语位置为什么还能对上原文"),
          ("state-diff", "同一句话开启/关闭 diacritics folding 的词元",
           "让读者看到带重音字符被折叠到 ASCII，从而理解法文/西班牙文查询为什么能跨口音命中"),
          ("flow-chart", "TokenKind::special 与普通词的分支",
           "让读者看到特殊模式命中走另一条词法路径，从而理解邮箱/URL 为什么不被拆散")]),

        ("词元去重与惰性迭代",
         "引擎把同一段文本里重复的词合并成一份，并让调用方按需取词而不是一次全展开",
         [("flow-chart", "UniqueBy::new_with_hasher 的去重判定",
           "让读者看到已见集合用 NoopU32HasherBuilder 加速，从而理解重复词为什么只索引一次"),
          ("step-machine", "TokensIter::next 逐个吐出词元",
           "让读者看到每次迭代只产出一个 token，从而理解搜索未凑够时为什么能提前停"),
          ("state-diff", "去重前后一段重复文本的 token 序列",
           "让读者看到同词位置被折叠，从而理解倒排列表为什么不会重复挂同一 IID")]),

        ("语言检测的快慢双路径",
         "引擎能先猜文本语言再按语言选停用词表，短句用 n-gram、长句用停用词计数",
         [("flow-chart", "detect_lang_slow 与 detect_lang_fast 的选择分支",
           "让读者看到文本长度阈值决定先走哪条路，从而理解短句为什么慢一个数量级"),
          ("step-machine", "n-gram 路径的候选语言打分过程",
           "让读者看到每个语言的 n-gram 表被逐一比对，从而理解短文本识别为什么昂贵"),
          ("collection-state", "停用词计数路径里各语言命中数的累加",
           "让读者看到各语言停用词命中数累积，从而理解长文本为什么可以只数停用词"),
          ("state-diff", "detector.is_reliable 为 false 时的回退",
           "让读者看到快路径不可靠就改走慢路径，从而理解识别置信度怎么影响准确性")]),

        ("多语言停用词表与词干化",
         "用户可以索引中文、日文、俄文等多语言文本，引擎按 ISO 639-3 语言码挑对应停用词",
         [("arch-layers", "stopwords/<lang>.rs 与 stemming feature 的加载分层",
           "让读者看到停用词表是编译期静态表、词干化是可选 feature，从而理解二进制体积为什么可调"),
          ("graph-relate", "cmn/eng/jpn 三份停用词表的规模差异",
           "让读者看到中文表远大于日文表，从而理解语言特性如何体现在源码体积上"),
          ("flow-chart", "QueryGenericLang 到 TokenLexerMode 的映射",
           "让读者看到语言码决定切词方式，从而理解中文为什么按字节范围而不是空格切"),
          ("state-diff", "同一中文句子在 cmn 与无语言模式下的切词",
           "让读者看到有无语言码产出不同词元，从而理解查询时也要传 lang 的原因")]),

        ("Unicode 归一化与字节偏移",
         "搜索带重音或全角字符的文本时，引擎能在归一化后仍把词元映射回原文位置",
         [("struct-layout", "UnicodeNormalization 枚举的 none/nfc/nfd 三种模式",
           "让读者看到三种模式对应不同预处理，从而理解关掉归一化后为什么搜索要补做 NFC/NFD"),
          ("trace-path", "一个中文词元从字节偏移到 Token 位置的轨迹",
           "让读者看到 tokenize 返回的是字节下标而非字符下标，从而理解切片为什么不会越界"),
          ("state-diff", "原文与 NFC 归一化文本的字节长度差异",
           "让读者看到归一化后长度变化但区间仍指向原文，从而理解双文本设计"),
          ("matrix-grid", "is_special 与 unicode_normalization 的交叉矩阵",
           "让读者看到特殊词元不参与 NFC 补齐，从而理解邮箱为什么不会被重音规则改写")]),
    ]),

    ("C 倒排与 FST", [
        ("FST 不可变图与 pending 增量",
         "用户不断 push 新词时，引擎先把变更攒在内存，定期一次性重建整张 FST 图",
         [("struct-layout", "FstStore 的 graph、pending、last_consolidated 字段",
           "让读者看到磁盘图与内存 pending 分开存，从而理解读路径为什么要合并两份结果"),
          ("state-diff", "consolidate 前后 .fst 与 .fst.tmp 文件",
           "让读者看到新图先写临时文件再替换，从而理解重建中途崩溃不会留下半张图"),
          ("step-machine", "push_word 把词放进 pending.push 集合",
           "让读者看到新词先进 HashSet 去重，从而理解同一词重复 push 为什么只重建一次"),
          ("timeline-gantt", "多个 bucket 的 consolidate 在 tasker tick 上的交错",
           "让读者看到 consolidation 周期批量处理，从而理解写放大为什么被压到固定频率")]),

        ("lookup_begins_ 的受限正则前缀查询",
         "搜索者只输前几个字母时，引擎用按字符类收窄的正则在 FST 上扫出所有后缀",
         [("flow-chart", "regex_escape 加 LexerRegexRange 的拼装",
           "让读者看到正则不是 .* 而是受限 unicode 范围，从而理解注释里说的性能翻倍从哪来"),
          ("struct-layout", "LexerRegexRange 按首字符生成的字符类",
           "让读者看到范围按语种收窄，从而理解同一个前缀在中文与拉丁文下为什么走不同正则"),
          ("trace-path", "从 FST 根节点沿正则自动机走到命中的叶子",
           "让读者看到 stream 只访问匹配分支，从而理解前缀查询为什么不是全表扫描"),
          ("state-diff", "prefix_matching_enabled 开关前后的候选词集合",
           "让读者看到关掉前缀就只剩精确命中，从而理解配置项作用在哪一层")]),

        ("lookup_typos_ 的编辑距离自动机",
         "用户输入错字时，引擎在 FST 图上做带编辑距离的遍历，把相似度高的词作为候选",
         [("matrix-grid", "查询字符 × 图边的编辑距离状态格",
           "让读者看到插入/删除/替换三种动作在同一格推进，从而理解错字为什么能在图上被容忍"),
          ("tree-ops", "从根开始沿着最大距离剪枝的遍历",
           "让读者看到超过 max distance 的分支不再展开，从而理解错字搜索为什么可控"),
          ("collection-state", "自动机产出的候选词 stream",
           "让读者看到候选按 FST 字典序流出，从而理解后续为什么还要重新打分"),
          ("curve-plot", "允许编辑距离与候选数量、查询耗时",
           "让读者看到距离每加一候选阶跃上涨，从而理解默认为何限制为小数值")]),

        ("suggest_words 与词表建议",
         "搜索框可以拿用户输的一半词，从 FST 里取出最相近的完整词做自动补全",
         [("sequence-diagram", "suggest_words 到 lookup_begins/typos 的调度链",
           "让读者看到建议优先走前缀、不够再走错字，从而理解召回顺序如何安排"),
          ("step-machine", "limit 与 offset 对建议流的截断",
           "让读者看到流被跳过前面几条再取 limit，从而理解分页为什么不会重复词"),
          ("state-diff", "前缀建议与错字建议的返回列表",
           "让读者看到两条路径结果可能重叠，从而理解调用方为什么要去重"),
          ("graph-relate", "FST store 与 KV store 在建议阶段的配合",
           "让读者看到建议只出词、不出文档 ID，从而理解为什么还要再查一次 KV")]),

        ("KV 的 term↔IID 双向索引",
         "引擎为每个词维护到文档的倒排，同时为每个文档维护它含哪些词，用于更新和删除",
         [("graph-relate", "term_to_iids 与 iid_to_terms 的双向边",
           "让读者看到两条索引指向同一组关系，从而理解为什么删除必须同时清两边"),
          ("array-segments", "add_term_to_iids 追加一个 IID 时的桶内布局",
           "让读者看到值是可变长 u32 数组，从而理解批量 push 为什么能合并写入"),
          ("step-machine", "get_new_iid 从 IIDIncr 元数据自增",
           "让读者看到计数器缓存与数据库读取配合，从而理解大 memtable 下写入为什么更快")]),
    ]),

    ("D 写入、删除与生命周期", [
        ("push 的双向倒排写入",
         "应用调用 PUSH 把一段文本关联到对象 ID，引擎一次性把词、IID 和双向映射写进 KV 与 FST",
         [("sequence-diagram", "dispatch_push 到 Executor::push 的完整调用链",
           "让读者看到命令层到执行器再到存储的层次，从而理解每层各改了什么状态"),
          ("step-machine", "assume_new 与 last_assumed_new_oid 的复用分支",
           "让读者看到同一 OID 的连续 PUSH 复用 IID，从而理解大文本跨 chunk 为什么不会占多个 ID"),
          ("collection-state", "WriteBatch 里累积的五类键写入",
           "让读者看到 oid_to_iid、iid_to_oid、term_to_iids 等一起进批，从而理解提交为什么是原子的"),
          ("flow-chart", "kv_pool/fst_pool 读写锁的获取顺序",
           "让读者看到先拿读锁再 acquire store，从而理解 erase 为什么不会在写入中途清空库")]),

        ("pop 的 term 差集回收",
         "应用调用 POP 移除文本的一部分，引擎只删那些不再被该对象包含的词映射",
         [("collection-state", "iid_terms_hashes 与输入 token 的 LinkedHashSet",
           "让读者看到两组集合做差集，从而理解为什么只删真正消失的词"),
          ("step-machine", "pop 逐步从 term_to_iids 与 iid_to_terms 删条目",
           "让读者看到每个待删词都写进同一个批次，从而理解部分删除不会留下半条记录"),
          ("flow-chart", "count_popped 为 0 时的短路",
           "让读者看到没有词被删就不写盘，从而理解重复 POP 为什么便宜"),
          ("state-diff", "POP 前后某 IID 的词集合与倒排列表",
           "让读者看到保留词仍在倒排里，从而理解部分更新不等于整篇重建")]),

        ("flush 与 erase 的桶级维护",
         "运维可以强制刷盘或清空一个桶，引擎按桶前缀批量处理而不是逐键操作",
         [("array-segments", "into_prefix 形成的 5 字节桶前缀扫范围",
           "让读者看到 RocksDB iterator 沿前缀扫描，从而理解桶级操作为什么是顺序 I/O"),
          ("step-machine", "batch_flush_bucket 的写入与计数重置",
           "让读者看到 flush 后元数据计数也重置，从而理解统计为什么不会重复累计"),
          ("flow-chart", "flush/compact/erase 三种维护动作的分叉",
           "让读者看到三者分别对应刷盘、压缩和清空，从而理解运维命令映射"),
          ("state-diff", "erase 前后同一 prefix 下的键数量",
           "让读者看到整桶键被删除，从而理解多租户数据清理的成本")]),

        ("tasker 的 janitor 与 consolidate",
         "后台任务定期关掉闲置 store、合并 FST 增量，让长跑进程不会无限占用内存",
         [("timeline-gantt", "janitor tick 与 consolidate tick 在时间轴上的间隔",
           "让读者看到两类任务按各自周期触发，从而理解为什么瞬时延迟会周期性升高"),
          ("flow-chart", "Tasker::tick 的两个动作分派",
           "让读者看到先 janitor 再 consolidate，从而理解顺序对锁竞争的影响"),
          ("state-diff", "consolidate 前后 pending 集合与磁盘图",
           "让读者看到内存集合清空、磁盘图更新，从而理解重建完成才释放 pending"),
          ("curve-plot", "consolidate 间隔与写放大、查询新鲜度",
           "让读者看到间隔越长写放大越小但新词可见越慢，从而理解配置权衡")]),
    ]),

    ("E 查询与排序", [
        ("search 的四段召回链",
         "搜索者发一个查询，引擎依次尝试精确词、前缀、错字与后备候选，直到凑够结果",
         [("flow-chart", "exact → prefix → typo → alternates 的阶段门控",
           "让读者看到每段只在结果不足时启动，从而理解查询耗时为什么随召回难度增长"),
          ("sequence-diagram", "ChannelCommandSearch::dispatch_query 到 Executor::search",
           "让读者看到命令参数被转成 limit/offset 与预处理输出，从而理解边界在哪一层"),
          ("trace-path", "一个错字查询在四段的真实轨迹",
           "让读者看到前两段无命中、第三段补回候选，从而理解错字容错何时生效"),
          ("state-diff", "alternates_try 为 0 与大于 0 时的结果数",
           "让读者看到关掉后备候选后可能空结果，从而理解该配置项的意义")]),

        ("BM25-lite 与最小 IDF 过滤",
         "搜索引擎把常见词降权、稀有词提权，还能直接在查询阶段丢掉过于常见的词",
         [("struct-layout", "document_frequency 与 document_count 的来源",
           "让读者看到两者都从 KV 元数据读，从而理解 IDF 计算为什么不需要额外索引"),
          ("step-machine", "bm25_lite_idf 的对数计算",
           "让读者看到文档数除以词频再取 ln，从而理解稀有词为什么分高"),
          ("flow-chart", "minimum_idf 与 idf_min_doc_count 的两道门槛",
           "让读者看到文档数太少时直接关闭 IDF，从而理解小集合为什么不能套用大集合阈值")]),

        ("打分、合并与最终分页",
         "引擎把每个词的命中分数合成文档总分，按 insertion 顺序稳定排序后返回指定页",
         [("struct-layout", "QueryMatchScore 与 QueryResultScore 的字段",
           "让读者看到每词一个 Option 分数、总分单独算，scoring_matrix 用 IndexMap 保序，从而理解缺词文档如何被处理且顺序稳定"),
          ("step-machine", "overall_score 聚合每词分数并归一化",
           "让读者看到每步只改总分一个字段，从而理解短词与长词如何可比"),
          ("flow-chart", "prefix_score 与 typo_score 的不同衰减",
           "让读者看到两类近似命中的分数不同，从而理解精确命中为什么排前"),
          ("state-diff", "limit/offset 切片前后的 OID 列表",
           "让读者看到只在最终阶段分页，从而理解分页不会漏掉高分词")]),

        ("suggest 与 list 的只读查询",
         "调用方可以只要词建议或词表，不触发完整文档搜索",
         [("sequence-diagram", "dispatch_suggest 到 fst_action.suggest_words",
           "让读者看到建议路径不碰 KV 倒排，从而理解它为什么更轻"),
          ("flow-chart", "dispatch_list 的 limit/offset 分支",
           "让读者看到词表查询只走 FST stream，从而理解大词表为什么可分页"),
          ("struct-layout", "ListMetaData 携带的计数与游标",
           "让读者看到元数据与词条一起返回，从而理解客户端为什么能算出总页"),
          ("state-diff", "QUERY 与 SUGGEST 对同一前缀的返回",
           "让读者看到前者给 OID、后者给词，从而理解两条通道语义不同")]),
    ]),

    ("F 协议与客户端", [
        ("Sonic Channel 的模式协商与命令分发",
         "客户端在一条 TCP 连接上先声明 search/ingest/control 模式，再发该模式支持的命令",
         [("sequence-diagram", "ChannelHandle::client 从连接到模式协商",
           "让读者看到 START 消息决定后续命令集，从而理解模式不匹配为什么被拒"),
          ("struct-layout", "ChannelMode 的三种取值与命令表",
           "让读者看到模式与命令族绑定，从而理解协议为什么能扩展而不破坏旧客户端"),
          ("flow-chart", "ChannelMessage::on 按模式分派",
           "让读者看到 dispatch 前先检查模式，从而理解越权命令在哪一步被拦"),
          ("graph-relate", "ChannelCommandBase/Search/Ingest/Control 的继承关系",
           "让读者看到公共 ping/quit 与模式专属命令分层，从而理解代码组织")]),

        ("异步事件与 event_id",
         "高并发查询可以批量提交，服务端用 EVENT QUERY <id> 回传结果，客户端按 id 认领",
         [("sequence-diagram", "commit_pending_operation 到 EVENT 回传",
           "让读者看到命令被挂起、结果异步写回，从而理解单连接为什么能流水线"),
          ("struct-layout", "generate_event_id 的随机标识格式",
           "让读者看到事件 ID 与命令绑定，从而理解并发回包不会串"),
          ("collection-state", "待处理操作队列的挂起状态实况",
           "让读者看到队列积累后才批量执行，从而理解 burst 场景的吞吐优势"),
          ("state-diff", "同步与异步 QUERY 的响应时序",
           "让读者看到同步等结果、异步先回执，从而理解延迟与吞吐的取舍")]),

        ("客户端连接、分块与多路复用",
         "应用可以用 Rust 客户端发超长文本，SDK 自动按 buffer 大小切开再重传",
         [("step-machine", "Command::split 按 buffer_size 切片",
           "让读者看到长命令被切成多块并保留头尾，从而理解服务端为什么能拼回原文本"),
          ("struct-layout", "Command 的 prefix_len/suffix_len 字段",
           "让读者看到切片携带原始边界信息，从而理解重组为什么不会重复命令名"),
          ("timeline-gantt", "多个请求在 multiplexer 上的交错",
           "让读者看到请求号与响应号配对，从而理解并发请求为什么不会串包"),
          ("flow-chart", "Transport trait 的 blocking/async 两套实现",
           "让读者看到同一命令 API 跨传输层，从而理解同步与异步客户端为什么共用代码")]),

        ("控制命令与动态配置",
         "运维可以在不停机的情况下查询服务器信息、触发 consolidation、改运行时配置",
         [("struct-layout", "DynamicConfigStore 按 collection 哈希存配置",
           "让读者看到配置按桶粒度覆盖，从而理解不同集合为什么能不同设置"),
          ("flow-chart", "config_set 与 config_reset 的分支",
           "让读者看到 set 写内存、reset 回默认，从而理解重启后配置为何丢失"),
          ("sequence-diagram", "dispatch_trigger 到 tasker 的链路",
           "让读者看到控制命令直接触发后台任务，从而理解手工压缩怎么发生"),
          ("state-diff", "改配置前后同一查询的 prefix_matching 行为",
           "让读者看到开关即时生效，从而理解动态配置的作用范围")]),

        ("控制命令的错误响应与恢复",
         "客户端发错命令或参数时，服务端返回结构化错误而不是断开连接",
         [("struct-layout", "ChannelCommandError 的几种取值",
           "让读者看到错误被编码成响应字符串，从而理解客户端为什么能分类处理"),
          ("flow-chart", "make_error_invalid_meta_key/value 的分支",
           "让读者看到 key 与 value 非法走不同错误，从而理解调试信息从哪来"),
          ("sequence-diagram", "错误响应写回 TCP 流的路径",
           "让读者看到错误与普通响应走同一通道，从而理解连接为什么能继续复用")]),
    ]),
]


def totals():
    pages = figs = deep = 0
    for _g, items in GROUPS:
        for feat, _cap, figlist in items:
            pages += 1
            figs += len(figlist)
            if feat in DEEP:
                deep += 1
    std = pages - deep
    return dict(pages=pages, figs=figs, deep=deep, std=std,
                words=deep * 6800 + std * 4500)


if __name__ == "__main__":
    t = totals()
    print(f"特性 {t['pages']} 条 → 页 {t['pages']}")
    print(f"图 {t['figs']} 张，平均 {t['figs']/t['pages']:.1f}")
    print(f"深页 {t['deep']} / 标准 {t['std']}")
    print(f"正文约 {t['words']:,} 字")
