# -*- coding: utf-8 -*-
"""hnswlib 的特性清单与图规划（独立于 faiss HNSW 的一份）。

**这份文件与 faiss_hnsw_features.py 同构但条目零复用**：可复用的只有 17 类骨架
与三条颗粒度判据。faiss 那边的量化/分区/粗量化器变体 hnswlib 全都没有；
hnswlib 的 SpaceInterface 抽象、头文件即库、可持久化、Python/pickle 绑定
也不是 faiss 索引体系里的同一件事。

源码锚点（全部实测自 D:\\opensource-repos\\extension\\hnswlib）：
  hnswlib/hnswalg.h             1,616 行（非空行 1,351）—— 核心算法：建图、搜索、更新、序列化
  python_bindings/bindings.cpp  1,038 行（非空行   862）—— pybind11 绑定 / ParallelFor / pickle
  hnswlib/hnswlib.h               459 行（非空行   375）—— SpaceInterface / Status / 编译期宏
  hnswlib/space_ip.h              399 行（非空行   312）—— 内积与 cosine 的 SIMD 分派
  hnswlib/space_l2.h              324 行（非空行   266）—— L2 与 uint8 L2 的 SIMD 分派
  hnswlib/stop_condition.h        276 行（非空行   233）—— epsilon / 多向量停止条件
  hnswlib/bruteforce.h            193 行（非空行   157）—— 暴力索引，用于召回对照
  hnswlib/visited_list_pool.h      78 行（非空行    67）—— 版本号复用 + 池化
  python_bindings/LazyIndex.py     44 行 —— Python 层惰性初始化包装
  SCALE.yml 登记：4,574 行 / 11 文件 / T0-微 / 目标 20–30 页

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字（跨多文件、
多次状态跃迁的机制链），**不看挂了几张图**。图多不等于实现复杂。
"""

# 深页白名单：机制链长、失败模式多、必须跨 hnswalg.h + 其他文件才能讲清。
DEEP = {
    "searchBaseLayer 的双堆与提前停止",
    "getNeighborsByHeuristic2 的多样性剪枝",
    "双向连边与满槽重剪",
    "updatePoint 的两跳邻居重连",
    "并发插入的锁层次",
    "searchKnn 的两段式搜索",
    "VisitedList 版本号复用",
    "搜索期过滤",
    "停止条件钩子与 epsilon 搜索",
    "删除标记与槽位复用",
    "二进制存盘与失败闭环",
    "pickle 快照与工厂重建",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 头文件库与空间抽象", [
        ("头文件即库：一个 include 拖进整套实现",
         "C++ 项目只要 include hnswlib.h 就能建索引，不需要链接任何 .cpp 或第三方库",
         [("arch-layers", "hnswlib.h 的 include 链把哪几层拖进翻译单元",
           "让读者看到 hnswlib.h 末尾依次 include 五个实现头，从而理解为什么没有 .cpp 也能用、以及改一个宏会波及哪些文件"),
          ("flow-chart", "编译期宏在四个头文件里分叉出哪些实现",
           "让读者看到 HNSWLIB_USE_PREFETCH、NO_MANUAL_VECTORIZATION、异常开关三处 #if 的判定顺序，从而理解同一份源码在不同编译器上行为不同"),
          ("state-diff", "开启与关闭异常时同一个 addPoint 的失败出口",
           "让读者看到 HNSWLIB_THROW_RUNTIME_ERROR 在异常开启时抛、关闭时 abort，从而理解为什么无异常构建必须改用 NoExceptions 系列"),
          ("graph-relate", "空间头、算法头、绑定头之间的依赖方向",
           "让读者看到 space_l2.h 反向 include hnswlib.h 的环形形状，从而理解为什么每个头都要 #pragma once、自定义空间该插在哪一层")]),

        ("SpaceInterface 的三函数契约",
         "开发者可以写一个自己的距离空间塞进 HierarchicalNSW，算法代码一行不改",
         [("struct-layout", "SpaceInterface 的三个纯虚方法与 DISTFUNC 签名",
           "让读者看到 get_data_size、get_dist_func、get_dist_func_param 三者的返回类型，从而理解自定义空间必须交出哪三样东西"),
          ("sequence-diagram", "构造索引时三个方法被一次性抄进算法对象",
           "让读者看到构造函数只取一次函数指针与参数指针，从而理解之后销毁空间对象会不会影响已建好的索引"),
          ("flow-chart", "dist_func_param 指向栈上临时变量时的失败路径",
           "让读者看到参数指针要在索引整个生命周期内存活，从而理解把维度存在局部栈变量里会让搜索读到垃圾"),
          ("arch-layers", "算法层只认函数指针、不认具体空间",
           "让读者看到 HierarchicalNSW 与 L2Space 之间没有类型依赖、只靠函数指针通信，从而理解换距离不需要改图结构代码")]),

        ("L2/IP 空间的按维度 SIMD 分派",
         "开发者能让同一份 L2 距离在 128 维走 AVX512、在 7 维走标量尾部补算",
         [("flow-chart", "L2Space 构造函数按维度与 CPU 能力选函数",
           "让读者看到 dim 对 16 取模、对 4 取模、大于 16 四条分支的先后，从而理解 128 维与 100 维为什么走不同距离函数"),
          ("array-segments", "16 的倍数部分与尾部残差在向量里的切分",
           "让读者看到 L2SqrSIMD16ExtResiduals 把 qty16 与 qty_left 两段拼起来，从而理解尾部维度不是丢弃而是补算"),
          ("cache-hierarchy", "标量、SSE、AVX、AVX512 四条路径的加载宽度",
           "让读者看到每轮循环分别加载 4、8、16 个 float，从而理解高维距离计算为什么是内存带宽而非算力瓶颈"),
          ("state-diff", "同一对向量在标量路径与 SIMD 路径的累加顺序",
           "让读者看到 SIMD 先把多路部分和放进 TmpRes 再横向相加，从而理解浮点求和顺序不同会带来微小差异")]),

        ("cosine 归一化的隐式改写",
         "数据科学家可以选 cosine 空间按夹角检索，不必自己预处理每个向量",
         [("step-machine", "normalize_vector 对入库向量与查询向量的两次作用",
           "让读者看到插入和查询路径各自先除以范数再进图，从而理解 cosine 距离等价于在单位球面上算内积"),
          ("state-diff", "同一向量入库前与 get_items 取回后的字节",
           "让读者看到 cosine 索引取回的是已归一化版本，从而理解为什么它不等于用户原始输入"),
          ("graph-relate", "space_name、normalize 标志与 InnerProductSpace 的绑定",
           "让读者看到 l2、ip、cosine 三个字符串落到两个空间类和一个布尔开关上，从而理解 cosine 为什么没有独立 Space 类"),
          ("curve-plot", "ip 非度量下自距离大于邻距的现象",
           "让读者看到内积距离对自己不一定最小，从而理解为什么 ip 空间不能用自查询召回率做正确性校验")]),
    ]),

    ("B 图的内存布局", [
        ("第 0 层连续块：一个元素一段的字节布局",
         "开发者能把千万点的向量和图边装进一块 malloc 内存，不为每个点创建对象",
         [("struct-layout", "size_data_per_element_ 的三段字段与偏移",
           "让读者看到链表头、链接数组、数据、标签挤在同一段里，从而理解插入只是按下标 memcpy 而不移动其他数据"),
          ("space-scale", "M=16、dim=128 时一段 600 多字节被谁占掉",
           "让读者看到链接区与数据区的实际字节比，从而理解多数场景下是 M 而不是 dim 决定索引内存"),
          ("state-diff", "插入第 i 个点前后 data_level0_memory_ 的字节",
           "让读者看到只有第 i 段被 memset 并填入，从而理解批量插入为什么不需要搬动已有元素"),
          ("flow-chart", "label_offset_ 未对齐时 memcpy 的必经分支",
           "让读者看到 4-mod-8 偏移不能强制转型取标签，从而理解源码注释那条对齐警告到底在防什么")]),

        ("高层 linkLists_ 的二级指针寻址",
         "开发者能让同一个点在第 1 层和第 3 层各有一份独立邻居表",
         [("array-segments", "linkLists_[id] 内按 level-1 切成等长段",
           "让读者看到高层链表块的第 0 段对应 level=1，从而理解寻址公式为什么是 level-1 而不是直接 level"),
          ("graph-relate", "第 0 层内联数组与高层外挂块的指向关系",
           "让读者看到 linkLists_ 只给 level>0 的点挂外块，从而理解单层点的指针为什么是 nullptr"),
          ("struct-layout", "size_links_per_element_ 的计数头与 tableint 槽位",
           "让读者看到 ushort 长度头后紧跟 maxM_ 个四字节 id，从而理解 get_linklist 为什么要先读长度"),
          ("state-diff", "同一插入在 level=0 与 level=2 的写入地址",
           "让读者看到两个 level 落到完全不相邻的两块内存，从而理解单层插入为什么只碰主数组")]),

        ("maxM0_=2M 的槽位预算",
         "调参者把 M 从 16 改到 64 时能提前算出索引内存涨多少",
         [("space-scale", "M=16 时第 0 层 32 槽与高层 16 槽的占比",
           "让读者看到第 0 层每个点都有、高层只有约 1/M 的点有，从而理解内存主要花在第 0 层"),
          ("curve-plot", "M 从 2 到 100 时每点字节与召回的变化",
           "让读者看到内存近似线性上涨而召回先快后慢，从而理解文档给出的 12-48 区间从哪里来"),
          ("struct-layout", "size_links_level0_ 与 size_links_per_element_ 的公式差",
           "让读者看到两者分别用 maxM0_ 和 maxM_ 乘 sizeof(tableint)，从而理解 offsetData_ 为什么依赖前者"),
          ("state-diff", "把 M 从 16 改成 32 后同一个点的槽位数",
           "让读者看到第 0 层从 32 涨到 64、高层从 16 涨到 32，从而理解改 M 必须重建索引")]),

        ("外部标签与内部 id 的映射",
         "开发者可以用任意整数业务 id 插索引、查询时按业务 id 取回结果",
         [("graph-relate", "label_lookup_ 与 data_level0_memory_ 下标的双向映射",
           "让读者看到外部标签经哈希表才落到内部槽位，从而理解标签为什么不能直接当数组下标"),
          ("struct-layout", "标签在元素段尾部的 memcpy 存储",
           "让读者看到 label_offset_ 处存的是 labeltype 原始字节，从而理解 getExternalLabel 为什么要绕过对齐"),
          ("flow-chart", "getInternalIdByLabel 的删除态判定",
           "让读者看到找不到和已删除都返回 kInvalidInternalId，从而理解调用方必须检查这个哨兵值"),
          ("sequence-diagram", "并发 addPoint 时 label_lookup_lock 的保护范围",
           "让读者看到查表与写表被同一把锁包住，从而理解两个线程插同一标签为什么不会写坏哈希表"),
          ("state-diff", "替换删除点时 label_lookup_ 的键值翻转",
           "让读者看到旧标签被 erase、新标签指向同一内部 id，从而理解替换为什么不需要搬数据")]),
    ]),

    ("C 层级与入口", [
        ("getRandomLevel 的指数衰减",
         "调参者可以设置随机种子，让同一批数据的层级分布完全可复现",
         [("curve-plot", "level 与分配概率的指数衰减",
           "让读者看到负对数采样让每升一层概率约除以 M，从而理解第 3 层为什么只剩极少数点"),
          ("step-machine", "一次 getRandomLevel 采样里 r 的计算",
           "让读者看到均匀采样只做一次、缩放后直接取整，从而理解层数不是逐层抛硬币"),
          ("state-diff", "random_seed 从 100 改成 101 后前 10 个点的层号",
           "让读者看到同一个 seed 完全复现、换 seed 全变，从而理解召回对照实验为什么要固定种子"),
          ("flow-chart", "level_generator_ 与 update_probability_generator_ 的双种子",
           "让读者看到第二个生成器用 seed+1 初始化，从而理解更新抽样为什么与建图层数解耦")]),

        ("入口点与最高层的维护",
         "查询总能从全图最高的那个点开始下降，不会从中间层起步",
         [("layer-graph", "entry_point 在最高层的唯一性与逐层副本",
           "让读者看到同一个点在多层各有一份副本而入口只认 maxlevel_ 那层，从而理解入口不能被中层点顶替"),
          ("state-diff", "插入更高层点前后 enterpoint_node_ 的变化",
           "让读者看到 curlevel 超过旧 maxlevel 时两个字段一起换，从而理解它们是一对而不是两个独立变量"),
          ("sequence-diagram", "global 锁包住入口点替换的临界区",
           "让读者看到两个线程同时插入高层点时比较被串行化，从而理解入口点为什么不会回退到较低层"),
          ("flow-chart", "首点插入时 enterpoint_node_=-1 的绕过分支",
           "让读者看到空图没有入口、直接把第一个点设为 0 号和它的层，从而理解搜索前为什么要检查元素数")]),

        ("显式 level 重载与 bool 陷阱",
         "开发者可以 addPoint(data, label, 3) 把点钉在第 3 层做对照实验",
         [("flow-chart", "两个 addPoint 重载的实参绑定优先级",
           "让读者看到 int 实参若没有显式重载就会转成 bool，从而理解那个把层号误当替换开关的坑"),
          ("state-diff", "同一调用在修复前后走的两条分支",
           "让读者看到修复前被当成替换删除点、修复后进 addPointWithLevel，从而理解 using 声明为什么不能省"),
          ("layer-graph", "显式层号与随机层号最终都落到 element_levels_",
           "让读者看到两条路径产出的层号共用同一套连边逻辑，从而理解显式指定不会绕过图构建")]),
    ]),

    ("D 建图与更新", [
        ("插入时的上层贪心下降",
         "开发者插入新点能从最高层一路逼近目标位置，不从随机点开始连边",
         [("layer-graph", "从 maxlevel_ 降到 curlevel 的逐层下降",
           "让读者看到每层只保留一个当前最近点、到第 0 层才换成束搜索，从而理解上层是导航而非候选池"),
          ("tree-ops", "currObj 沿边逐跳移到更近节点的过程",
           "让读者看到每次移动都替换 currObj 并重扫该层边表，从而理解贪心下降为什么停在局部最近点"),
          ("trace-path", "一次插入在三层各走了几步",
           "让读者看到 while(changed) 在每层两步左右就停，从而理解高层下降为什么便宜"),
          ("flow-chart", "epDeleted 时把入口点补回候选的分支",
           "让读者看到入口点被删时人为塞回一个候选，从而理解不补会把新边挂在死点上"),
          ("state-diff", "下降前后 currObj 与 curdist 的取值",
           "让读者看到只有更近才更新当前点，从而理解贪心为什么不会走回头路")]),

        ("searchBaseLayer 的双堆与提前停止",
         "开发者插入时能用 ef_construction 个候选挑出足够好的邻居",
         [("collection-state", "candidateSet 与 top_candidates 两个堆的实况",
           "让读者看到候选堆存负距离做小顶、结果堆存正距离做大顶，从而理解 lowerBound 为什么等于结果堆顶"),
          ("flow-chart", "候选距离大于下界且结果已满时的 break",
           "让读者看到两个条件必须同时成立才停，从而理解只判一个会漏掉更近的候选"),
          ("step-machine", "一个候选从入堆到被淘汰的四步",
           "让读者看到先判 visited、再算距离、再入堆、最后超限 pop，从而理解每一步分别挡住什么错误"),
          ("state-diff", "一次 top_candidates.pop 前后下界的变化",
           "让读者看到踢掉最差候选后下界变小，从而理解停止条件会随之变严"),
          ("curve-plot", "ef_construction 与建图耗时、最终召回",
           "让读者看到 ef 增大先涨召回后饱和，从而理解文档里用 0.9 召回做校验的那条经验线")]),

        ("getNeighborsByHeuristic2 的多样性剪枝",
         "开发者能让每个点的邻居散落在不同方向，而不是全挤在最近的一小片",
         [("graph-relate", "被保留与被丢弃候选的空间分布",
           "让读者看到近但被已有邻居遮挡的候选被丢、远但独立方向的被留，从而理解多样性优先于纯距离"),
          ("flow-chart", "good 标志的双层循环出口",
           "让读者看到只要有一个已保留邻居更近就判为不好，从而理解判定用的是两点间的对称距离"),
          ("step-machine", "queue_closest 逐个弹出并比对 return_list",
           "让读者看到按距离从近到远处理、满 M 即退出，从而理解后处理的远候选不会挤掉先选的近候选"),
          ("state-diff", "剪枝前后 top_candidates 的内容与次序",
           "让读者看到返回的不是最近 M 个且堆序被重写，从而理解调用方拿到的候选已经换过一批")]),

        ("双向连边与满槽重剪",
         "开发者插入 A 到 B 的连接时自动得到 B 到 A，搜索能从 B 退回 A",
         [("graph-relate", "前向边与反向边的成对关系",
           "让读者看到插入先写当前点槽位、再逐个写邻居槽位，从而理解图为什么是对称可达的"),
          ("step-machine", "mutuallyConnectNewElement 的三段写入",
           "让读者看到剪枝、写自己、补邻居三个阶段不可颠倒，从而理解中途失败会留下半张图"),
          ("flow-chart", "邻居槽未满与已满的两条路径",
           "让读者看到未满直接追加、已满则把新旧候选合起来再剪，从而理解满槽不是简单替换最远"),
          ("collection-state", "满槽重剪时 candidates 堆的内容",
           "让读者看到新点和现有 M 个邻居同时进堆，从而理解弱连接被踢走的具体过程"),
          ("state-diff", "一次反向补边前后目标邻居段的字节",
           "让读者看到只改一个 tableint 和计数头，从而理解并发下为什么必须按节点加锁")]),

        ("updatePoint 的两跳邻居重连",
         "开发者可以覆盖同标签的向量，图结构跟着新位置调整而不是留着旧边",
         [("array-segments", "sCand 与 sNeigh 两跳集合的来源",
           "让读者看到一跳邻居和二跳邻居分别进不同集合，从而理解更新范围为什么不止直接邻居"),
          ("flow-chart", "updateNeighborProbability 的抽样分支",
           "让读者看到概率决定哪些一跳邻居参与重连，从而理解 1.0 与低概率的差别"),
          ("step-machine", "逐邻居重算候选并写回链表",
           "让读者看到每个邻居都重跑一次启发式，从而理解更新为什么比插入贵"),
          ("trace-path", "repairConnectionsForUpdate 从旧入口重走的轨迹",
           "让读者看到它先从 maxlevel 下降到数据点所在层，从而理解上层残留边是怎么被修掉的"),
          ("state-diff", "更新前后同一节点邻接表的差异",
           "让读者看到向量改了、邻居也可能换了一批，从而理解图索引里的更新不是原地改值")]),

        ("并发插入的锁层次",
         "开发者可以多线程批量 add_items，结果与单线程一致且不会死锁",
         [("matrix-grid", "五类锁之间的冲突与嵌套矩阵",
           "让读者看到标签锁、链表锁、全局锁、删除集合锁、映射锁各自保护什么、哪些会嵌套，从而理解加锁顺序不能随意换"),
          ("timeline-gantt", "两个线程插入时的锁持有时间轴",
           "让读者看到全局锁只在层号超过当前最高层时长持、否则立刻释放，从而理解并发插入为什么仍能并行"),
          ("sequence-diagram", "线程 A 抢全局锁、线程 B 抢节点锁的交错",
           "让读者看到两类锁的嵌套关系，从而理解它们不会互等成死锁"),
          ("struct-layout", "label_op_locks_ 的桶数与标签哈希",
           "让读者看到锁按 label 与 65535 做按位与分桶，从而理解不同标签为什么会偶发争用同一把锁"),
          ("state-diff", "有锁与无锁时并发插入同一标签的结果",
           "让读者看到无锁会重复占用槽位、有锁走更新路径，从而理解这层锁在防什么")]),
    ]),

    ("E 搜索", [
        ("searchKnn 的两段式搜索",
         "应用可以用一次 knn_query 同时拿到 k 个最近邻和对应距离",
         [("layer-graph", "从最高层贪心下降到第 0 层束搜索",
           "让读者看到上层单候选、底层 ef 候选的切换点，从而理解两层用的是不同算法"),
          ("flow-chart", "bare_bone_search 的双条件判定",
           "让读者看到没有删除且没有过滤才走快路径，从而理解有删除时走快路径会返回已删点"),
          ("collection-state", "结果堆在弹出 k 个之前的槽位",
           "让读者看到 top_candidates 可能多于 k，从而理解为什么要先弹到只剩 k 个"),
          ("trace-path", "一次真实查询访问了哪些点、跳过了哪些",
           "让读者看到访问标记让同一节点只算一次距离，从而理解距离计算次数为什么远小于总点数"),
          ("state-diff", "内部 tableint 结果转成外部 labeltype 的映射",
           "让读者看到输出阶段把内部槽位号换成业务标签，从而理解调用方永远看不到内部 id")]),

        ("VisitedList 版本号复用",
         "多线程查询可以共享一套访问标记而不互相污染，也不为每次查询清零数组",
         [("struct-layout", "vl_type 版本号数组与 curV 字段",
           "让读者看到 mass 是 16 位整数数组而不是 bool 数组，从而理解版本号递增就等于逻辑清空"),
          ("step-machine", "借出、reset、归还三个动作的完整周期",
           "让读者看到借出时 curV 自增、归还时放回 deque，从而理解一次查询不分配新数组"),
          ("flow-chart", "curV 溢出回 0 时的 memset 分支",
           "让读者看到只有绕回才真正清零，从而理解 O(n) 清零平均 65536 次才发生一次"),
          ("timeline-gantt", "两个查询线程各自持有一份 VisitedList",
           "让读者看到两份标记在时间上重叠且互不干扰，从而理解访问 mass 为什么不需要加锁"),
          ("state-diff", "reset 前后 mass 字节与 curV 的对照",
           "让读者看到绝大多数 reset 只改一个 16 位标量，从而理解快路径到底省掉了什么")]),

        ("searchKnnCloserFirst 的顺序反转",
         "开发者可以按最近的先出逐个消费结果，不必自己倒转堆",
         [("collection-state", "默认 priority_queue 的堆顶是最差候选",
           "让读者看到 searchKnn 返回的大顶堆弹出的是远点先出，从而理解默认顺序并不是 Top-1 优先"),
          ("state-diff", "反转前后同一组结果的距离序列",
           "让读者看到序列从远到近变成从近到远，从而理解这一步只换顺序不重算距离"),
          ("step-machine", "从堆尾往前填 final_vector 的循环",
           "让读者看到下标从末尾递减、每次写入前先减一，从而理解为什么不会覆盖还没写的位置"),
          ("graph-relate", "searchKnn、CloserFirst、NoExceptions 三个入口的关系",
           "让读者看到 CloserFirst 的默认实现复用 NoExceptions 版本，从而理解它不是另一套搜索算法")]),

        ("ef 与 k 的边界",
         "调参者可以按目标召回率选 ef，并保证每次查询返回恰好 k 个结果",
         [("curve-plot", "ef 从 k 增到数据集大小时的召回与耗时",
           "让读者看到 ef 过了某个值后曲线变平，从而理解文档为什么把 ef 限制在 k 与数据集之间"),
          ("flow-chart", "max(ef_, k) 与元素不足 k 的判定",
           "让读者看到搜索取两者较大值、但元素不足 k 会报错，从而理解 ef 小于 k 为什么无效"),
          ("state-diff", "save 与 load 前后 ef_ 的取值",
           "让读者看到 ef 不进二进制头、加载后固定为 10，从而理解 load_index 之后必须重新 set_ef"),
          ("sequence-diagram", "Python set_ef 同时写 default_ef 与 appr_alg->ef_",
           "让读者看到两个字段被一起修改，从而理解尚未初始化的索引为什么也能先设 ef")]),

        ("搜索期过滤",
         "数据分析师可以用一个按业务标签判断的函数筛候选，结果仍是 k 个合规点",
         [("flow-chart", "isIdAllowed 在入结果堆之前被调用",
           "让读者看到过滤发生在候选进入 top_candidates 时而不是最后，从而理解先搜后筛为什么会凑不够 k"),
          ("sequence-diagram", "Python 回调穿过 pybind11 到 C++ 虚函数的路径",
           "让读者看到 CustomFilterFunctor 把 std::function 桥到 operator()，从而理解每层回调的开销落在哪"),
          ("timeline-gantt", "GIL 释放期间多线程查询与 Python 回调的交错",
           "让读者看到查询并行但每次过滤回调要重新拿 GIL，从而理解文档为什么说多线程过滤慢"),
          ("state-diff", "同一查询在无过滤与有过滤下的结果集",
           "让读者看到有过滤时距离更远但标签合规的点被选中，从而理解过滤改变了候选准入条件"),
          ("collection-state", "被过滤掉的候选在 candidateSet 中的去向",
           "让读者看到不合规点仍可进候选堆继续导航，从而理解过滤不等于跳过遍历")]),
    ]),

    ("F 高级检索与维护", [
        ("停止条件钩子与 epsilon 搜索",
         "开发者可以实现自定义终止逻辑，例如找够半径内十个点就停",
         [("struct-layout", "BaseSearchStopCondition 的七个虚函数",
           "让读者看到加入、移除、停止、考虑、裁剪、过滤、析构七个钩子，从而理解搜索循环每一步能插手哪里"),
          ("flow-chart", "should_stop_search 的双阈值判定",
           "让读者看到超出 epsilon 与达到最少候选数要同时满足才停，从而理解只判半径为什么在稀疏区秒停"),
          ("state-diff", "普通 ef 搜索与停止条件搜索的计数口径",
           "让读者看到 ef 传 0 时搜索完全由停止条件接管，从而理解两条路径的终止条件不是一套"),
          ("curve-plot", "epsilon 半径与返回数量、距离计算次数",
           "让读者看到半径放大先多返回后饱和，从而理解怎么选半径才不空也不滥"),
          ("collection-state", "filter_results 按 epsilon 裁掉尾部候选",
           "让读者看到最后一步才按半径删结果，从而理解停止判定与结果过滤是两次独立动作")]),

        ("多向量文档搜索",
         "开发者可以把一段文档的多个向量都插进图，查询时按不同文档数取前 N",
         [("struct-layout", "MultiVectorL2Space 在数据尾部附加 doc_id",
           "让读者看到向量区之后跟一个 DOCIDTYPE 字段，从而理解查询向量为什么不需要这个字段"),
          ("collection-state", "doc_counter_ 按文档聚合的计数",
           "让读者看到同一 doc_id 多次出现只算一篇文档，从而理解文档计数与结果条数为什么不等"),
          ("flow-chart", "ef_collection_ 与 num_docs_to_search_ 的两级阈值",
           "让读者看到搜索期用 ef_collection、最终只留目标文档数，从而理解两级缓冲各管什么"),
          ("state-diff", "按向量取前五与按文档取前五的结果",
           "让读者看到前者可能只覆盖一篇文档、后者覆盖五篇，从而理解换个计数维度就换了语义")]),

        ("删除标记与槽位复用",
         "运维可以标记删除并在后续插入时复用那个槽，索引不会无限膨胀",
         [("struct-layout", "DELETE_MARK 借用的那个字节",
           "让读者看到标记位借住在第 0 层链表长度字段后面一字节，从而理解 maxM0_ 为什么要限制在 16 位以内"),
          ("state-diff", "markDelete 前后一个元素段的字节",
           "让读者看到只翻转一个 bit、图和向量都没动，从而理解标记删除为什么是常数时间"),
          ("flow-chart", "replace_deleted 为真时的取空位分支",
           "让读者看到从删除集合取 id 后改标签、清标记、再更新图，从而理解三步缺一不可"),
          ("sequence-diagram", "deleted_elements_lock 与 label_lookup_lock 的先后",
           "让读者看到先取空位再改映射的顺序，从而理解两步之间为什么不会插入重复"),
          ("graph-relate", "已删点仍留在邻接表里的残留边",
           "让读者看到删除不改图、只让搜索跳过它，从而理解查不到它不等于它没被访问过")]),

        ("resizeIndex 扩容",
         "运维可以在不重建索引的前提下把容量从一万提到一百万",
         [("flow-chart", "new_max_elements 与 cur_element_count 的校验",
           "让读者看到新容量小于当前元素数就直接拒绝，从而理解为什么不能靠 resize 变相清理数据"),
          ("state-diff", "扩容前后两块内存的首尾指针",
           "让读者看到两块内存 realloc 到新长度、旧元素内容原样保留，从而理解扩容不重建图"),
          ("step-machine", "重建访问池、层数数组、锁数组、主数组、指针数组五步",
           "让读者看到每一步都依赖新容量，从而理解漏掉任何一步会在下一批插入时越界"),
          ("space-scale", "一万扩到一百万时预留空间的占比",
           "让读者看到大部分新容量是空的，从而理解过度预留为什么浪费内存")]),
    ]),

    ("G 持久化与绑定", [
        ("二进制存盘与失败闭环",
         "应用可以把索引写成 bin 文件，重启后原样读回并继续插入",
         [("struct-layout", "十二个 POD 头字段的写入顺序",
           "让读者看到从 offsetLevel0_ 到 ef_construction_ 一字排开，从而理解少写一个字段后面全部错位"),
          ("array-segments", "主数据块与每点变长链表块的排列",
           "让读者看到先写全部第 0 层数据、再逐点写长度和块，从而理解读回时为什么要先跳一遍校验"),
          ("flow-chart", "load 前的 peek、seekg 与文件大小校验",
           "让读者看到三步校验都在清空现有索引之前，从而理解坏文件为什么不会毁掉活索引"),
          ("state-diff", "流可用与流未打开两条路径的返回状态",
           "让读者看到未打开直接返回错误且不触碰现有索引，从而理解那次失败闭环修复的意义"),
          ("sequence-diagram", "StreamExceptionsOff 包住整个写盘过程",
           "让读者看到临时关掉流异常、失败转成 Status，从而理解无异常构建也能安全做 I/O")]),

        ("Status / StatusOr 无异常 API",
         "嵌入式开发者可以在关闭异常的编译选项下使用 hnswlib 的全部入口",
         [("struct-layout", "Status 的 message_ 与 StatusOr 的内联存储",
           "让读者看到成功值存在对齐的字节数组里、错误路径不构造它，从而理解这套容器为什么不需要堆分配"),
          ("flow-chart", "HNSWLIB_THROW_RUNTIME_ERROR 的两条编译分支",
           "让读者看到异常开启时抛出、关闭时打印并 abort，从而理解为什么必须改用 NoExceptions 系列"),
          ("state-diff", "searchKnn 与 searchKnnNoExceptions 的失败出口",
           "让读者看到前者把 Status 转成异常、后者原样返回，从而理解同一底层实现被包成两套 API"),
          ("graph-relate", "抛异常版本到 NoExceptions 版本的委托方向",
           "让读者看到所有公开方法只做一层转发，从而理解维护时为什么只需改一处实现")]),

        ("Python 批量插入的并发通道",
         "数据科学家可以用 add_items 一次插十万条并按机器核数并行",
         [("sequence-diagram", "addItems 从 numpy 数组到 addPoint 的调用链",
           "让读者看到先串行插第 0 条、再释放 GIL、最后并行分发，从而理解首点为什么被单独拎出来"),
          ("timeline-gantt", "四个 worker 用原子计数器领任务的时间轴",
           "让读者看到取号是原子的、各自执行区间重叠但任务不重叠，从而理解为什么不需要给每行加锁"),
          ("flow-chart", "异常捕获后把计数器拉到终止值的传播",
           "让读者看到某个线程抛异常会让其他线程停下再重新抛出，从而理解不会静默返回半批结果"),
          ("state-diff", "小批量时退化成单线程的条件",
           "让读者看到行数不超过线程数四倍就直接串行，从而理解开十六个线程插十条反而更慢"),
          ("collection-state", "按线程号划分的归一化临时缓冲",
           "让读者看到每个线程只占自己那一格，从而理解 cosine 插入为什么不需要锁住归一化缓冲")]),

        ("pickle 快照与工厂重建",
         "Python 用户可以 pickle 一个 Index，跨进程恢复后继续查询和插入",
         [("arch-layers", "getIndexParams 把 C++ 对象摊成字典的层次",
           "让读者看到标量参数与 numpy 数组分两层拼进字典，从而理解哪些状态必须显式导出"),
          ("struct-layout", "data_level0、link_lists、label_lookup 三个数组",
           "让读者看到它们分别是连续字节、拼接块、键值平行数组，从而理解为什么不必逐点序列化"),
          ("flow-chart", "createFromParams 的版本与初始化状态分支",
           "让读者看到先查序列化版本、再按是否初始化决定建不建算法对象，从而理解空索引快照也能恢复"),
          ("state-diff", "pickle 前后 level_generator_ 的状态",
           "让读者看到随机数生成器没有进快照、只由 seed 重建，从而理解恢复后头几次插入不可复现"),
          ("graph-relate", "py::capsule 与 numpy 数组的生命周期",
           "让读者看到 capsule 持有 malloc 指针负责释放，从而理解 numpy 视图为什么不会悬空"),
          ("sequence-diagram", "__getstate__ 到 __setstate__ 的跨进程往返",
           "让读者看到一边导出字典、一边重新建空间与算法对象，从而理解 pickle 恢复为什么要走两趟构造")]),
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
        print(f"  {name:<14}{len(items):>3} 页 {n:>3} 图  {n/len(items):.1f} 图/页")
