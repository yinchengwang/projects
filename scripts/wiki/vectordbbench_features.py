# -*- coding: utf-8 -*-
"""vectordbbench 的特性清单与图规划（wiki v2，阶段 A）。

**这份文件不是任何一个向量库实现的清单**：vectordbbench 是「评测者」，被测的
faiss / hnswlib / milvus / pgvector 只是通过 IndexType / MetricType 传进来的黑盒，
框架自身实现的是「case → 数据集 → 执行器 → 指标 → 结果 JSON」这条流水线。
卡点集中在：TaskConfig 的交叉校验、DatasetManager 的按需文件解析与真值宽度校验、
VectorDB 抽象与线程安全复制、三类 runner 的进程/线程分工、recall/ndcg 的集合语义、
以及结果 JSON 的脱敏与按 run_id 汇总。

源码锚点（实测自 D:\\opensource-repos\\benchmark\\vectordbbench，251 文件 / 52,189 行）：
  vectordb_bench/interface.py                     271 行 —— BenchMarkRunner、SIGNAL 管道、run_id
  vectordb_bench/models.py                        734 行 —— CaseConfig/TaskConfig/TestResult 校验与落盘
  vectordb_bench/backend/assembler.py             113 行 —— Assembler 分组与 FilterNotSupportedError
  vectordb_bench/backend/task_runner.py           860 行 —— CaseRunner 状态机与 run 分派
  vectordb_bench/backend/cases.py                1137 行 —— CaseType/CaseLabel 与 30+ case 类
  vectordb_bench/backend/dataset.py              2108 行 —— DatasetManager/Parquet/FTS 数据集与真值校验
  vectordb_bench/backend/data_source.py           310 行 —— 四种 DatasetSource reader
  vectordb_bench/backend/filter.py                144 行 —— FilterOp 与真值文件命名
  vectordb_bench/backend/payload.py                27 行 —— PayloadProfile 字节估算
  vectordb_bench/metric.py                       233 行 —— recall/ndcg/mrr 与 conc 列表
  vectordb_bench/backend/clients/api.py          411 行 —— VectorDB/DBCaseConfig/IndexType/MetricType
  vectordb_bench/backend/clients/__init__.py     889 行 —— DB 枚举与 init_cls/config_cls 延迟导入
  vectordb_bench/backend/runner/serial_runner.py 371 行 —— 串行插入与逐查询打分
  vectordb_bench/backend/runner/concurrent_runner.py 331 行 —— 并发插入与重试
  vectordb_bench/backend/runner/executor.py      170 行 —— Thread/Async 两种 executor
  vectordb_bench/backend/runner/mp_runner.py     493 行 —— 并发扫描与 HDR 直方图
  vectordb_bench/backend/runner/rate_runner.py   152 行 —— 按固定速率提交插入
  vectordb_bench/backend/runner/read_write_runner.py 325 行 —— 流式读写阶段推进
  vectordb_bench/backend/runner/cold_warm_runner.py 120 行 —— 冷/温两遍延迟
  vectordb_bench/backend/result_collector.py     128 行 —— 结果按 run_id/db 汇总
  vectordb_bench/backend/filtered_dataset/generator.py 299 行 —— 过滤夹具生成
  vectordb_bench/backend/filtered_dataset/groundtruth.py 79 行 —— 暴力 exact_topk
  vectordb_bench/backend/filtered_dataset/spec.py 117 行 —— 夹具规格与上限
  vectordb_bench/cli/cli.py                     1213 行 —— TypedDict 驱动的 click 参数与 run
  vectordb_bench/frontend/config/dbCaseConfigs.py 4318 行 —— UI case 组装与 150+ 参数项

**与 faiss / hnswlib / pgvector 的对照**：那三个项目自己实现索引与距离；这里一行索引
算法都不实现——`IndexType.HNSW` / `IVF_RABITQ` / `DISKANN` 只是选被测后端的字符串，
`MetricType.L2/COSINE/IP` 只是告诉后端用哪个距离。因此本清单不写 `IndexHNSW`、
`SpaceInterface`、`MinimaxHeap` 这类被测库内部符号；它们只在作为被测对象时以
`IndexType` 枚举值的形式出现，不是本框架的实现机制。通用向量术语（HNSW、IVF、
DiskANN、RaBitQ、vchordrq）在门禁里一律不禁用，避免误伤。

**图规划复核**：本任务没有预置的 vectordbbench 图规划卡；先按源码锚点自拟图，
再逐张回到同一份源码核对字段/函数/步骤是否真实存在。共复核 123 张图，改动 2 处：
(1) `load_reuse_key` 实为 11 个分量（含 range 过滤字段），初稿误写 10；
(2) `CaseLabel` 实为 6 个成员（含 FullTextSearchPerformance），初稿误写 5 类。
另确认三条易错点属实：HNSW/IVF 只是 `IndexType` 字符串不是本框架算法；
`load_duration` 是 insert + optimize 两段之和；`recall_at` 受 RECALL_CUTOFFS
与 short groundtruth 的 `scored_k` 双重裁剪。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "ParquetDatasetManager.prepare 的文件解析",
    "过滤条件到 groundtruth 文件名的映射",
    "calc_recall 与 calc_vector_metrics 的集合语义",
    "DB 枚举与 init_cls 延迟导入",
    "VectorDB 抽象契约：insert/search/optimize",
    "Cloud Insert 的就绪轮询",
    "FTS BM25 case 与过滤器限制",
    "ConcurrentInsertRunner 的线程池与锁",
    "部分提交与不可重试错误",
    "RatedMultiThreadingInsertRunner 的按速率提交",
    "MultiProcessingSearchRunner 的并发扫描",
    "结果 JSON 与敏感字段脱敏",
    "加载复用键 load_reuse_key",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 任务装配与阶段", [
        ("BenchMarkRunner 的基准生命周期",
         "用户提交一批 TaskConfig 后拿到 run_id，前端轮询就知道后台跑到第几条；这是整个基准的门面机制",
         [("arch-layers", "界面、CLI、REST 到 BenchMarkRunner 的三条入口",
           "让读者看到三个入口都汇到同一个 benchmark_runner 单例，从而理解进度与停止语义只有一份实现"),
          ("sequence-diagram", "run_id 生成到 mp.Pipe 回报的往返",
           "让读者看到 run 先建 pipe 再由子进程逐条 send WIP，从而理解刷新进度不需要轮询子进程状态"),
          ("collection-state", "running_task、global_result_future 与 SIGNAL 的当前值",
           "让读者看到 has_running 靠读 pipe 而不是查线程，从而理解重复提交会在入口就被拒绝")]),

        ("TaskConfig 与 CaseConfig 的交叉校验",
         "用户可以只给 case_id 让配置自动推导，也能显式指定 k 与 nq；非法组合在开跑前就被 pydantic 拦下",
         [("struct-layout", "TaskConfig 四个字段与 CaseConfig 六个字段的分界",
           "让读者看到 db/db_config/db_case_config/case_config 各管一层，从而理解连接信息与索引参数为什么要拆开"),
          ("flow-chart", "validate_k、validate_case_k 与 validate_streaming_insert_rate 的三条出口",
           "让读者看到 max_search_k 由数据集真值宽度反推，从而理解 k 过大不是后端报错而是配置期拒绝"),
          ("state-diff", "校验前后 custom_case 与 payload_profile 的差异",
           "让读者看到顶层 payload_profile 会写进 custom_case 且冲突直接报错，从而理解两种传参不能各说各话")]),

        ("CaseType 到 Case 类的分派",
         "用户选一个 CaseType 枚举就能拿到对应的 case 实例，容量、性能、流式、云上用例走同一张分派表",
         [("graph-relate", "CaseType、type2case 与 Case 子类的拥有关系",
           "让读者看到每个枚举值通过 type2case 映射到唯一子类，从而理解新增 case 只需补表不改运行器"),
          ("matrix-grid", "CaseType 编号与 CaseLabel 六类的对照格",
           "让读者看到 1/2 是容量、3–17 是性能、200 起是流式、600/700 是云上，从而理解编号段本身就是语义分组"),
          ("trace-path", "case_cls() 带上 custom_configs 构造实例的轨迹",
           "让读者看到 custom_configs 非空时走关键字构造而非无参构造，从而理解自定义 case 为什么能覆盖默认数据集")]),

        ("Assembler 的分组与过滤器准入检查",
         "提交一批任务后系统按用例类型分组排序，把后端不支持的过滤条件提前剔除而不是跑到一半失败",
         [("flow-chart", "assemble_all 按 label 分桶与逐 db 检查的分支",
           "让读者看到只有 perf 与 cloud-cold 进 filter 检查，从而理解容量用例不需要过滤器能力声明"),
          ("graph-relate", "db2runner 字典、CaseRunner 与 CaseLabel 的指向",
           "让读者看到每个 db 持有一组 runner 再按数据集大小排序，从而理解复用相同 collection 的用例会连续执行"),
          ("collection-state", "skipped 列表与 all_runners 的当前内容",
           "让读者看到被跳过的用例集中记录而不是静默丢弃，从而理解全量跳过时为什么还要抛异常")]),

        ("TaskStage 四阶段与 parse_task_stages",
         "用户可以只跑搜索阶段复用已有数据，也可以一次跑完删旧数据、装载、串行与并发搜索",
         [("step-machine", "DROP_OLD → LOAD → SEARCH_SERIAL → SEARCH_CONCURRENT 的推进",
           "让读者看到 stages 是一张有序列表而不是三个布尔开关，从而理解阶段顺序被固定成四步"),
          ("state-diff", "跳过 load 与完整四阶段的任务状态差异",
           "让读者看到只搜索时 stages 少两项且 drop_old 被强制为 false，从而理解复用数据不会误删 collection"),
          ("flow-chart", "parse_task_stages 对 load 与 drop_old 矛盾的拒绝分支",
           "让读者看到 load 为真而 drop_old 为假时直接抛错，从而理解装新数据必须先清旧数据")]),

        ("SIGNAL 管道与前端进度回报",
         "网页端能显示「当前第几条」和错误信息，靠的是子进程沿管道送出的 WIP/ERROR/SUCCESS 三种信号",
         [("sequence-diagram", "子进程 runner 到主进程 _try_get_signal 的信号往返",
           "让读者看到每条用例结束都 send WIP 并携带下标，从而理解进度计数不需要额外数据库"),
          ("state-diff", "收到 ERROR 与收到 SUCCESS 后 running_task 的差异",
           "让读者看到两条路径都清空任务但只有一条保留 latest_error，从而理解失败原因能留在页面上"),
          ("collection-state", "receive_conn 从建立到关闭的句柄状态",
           "让读者看到成功路径显式 send_conn.close，从而理解管道不会在长任务里泄漏")]),
    ]),

    ("B 数据集、来源与真值", [
        ("BaseDataset 的 size_label 与文件命名",
         "用户指定数据集和规模后，系统能算出本地目录名、列车文件清单和展示用的标签",
         [("struct-layout", "BaseDataset 中 name/size/dim/metric_type 与 _size_label 的字段排布",
           "让读者看到 size 用 SizeLabel 三元组表达规模、标签与文件数，从而理解规模不是自由整数而是白名单"),
          ("space-scale", "SIFT/Cohere/LAION 各规模档的文件份数",
           "让读者看到 Cohere 10M 与 LAION 100M 切成多份 train 文件，从而理解大语料为什么要分片流式读"),
          ("trace-path", "size 到 dir_name 再到 train_files 的路径",
           "让读者看到 numerize 把 500000 压成 500k 再拼小写名字，从而理解本地目录为什么可预测")]),

        ("DatasetSource 四种 reader 的选择",
         "用户可以走 S3、阿里云 OSS、ir_datasets 或 HuggingFace 拉数据，切换来源不改用例代码",
         [("graph-relate", "DatasetSource 枚举到四类 reader 的分派关系",
           "让读者看到 reader() 按枚举返回不同实例，从而理解新增来源只要补一个分支"),
          ("matrix-grid", "四种来源与 validate_file 语义的对照格",
           "让读者看到 S3/OSS 比文件大小、HF 只查存在性、IR 用本地缓存，从而理解校验强度按来源而变"),
          ("sequence-diagram", "prepare 调用 reader.read 到本地目录的往返",
           "让读者看到 reader 返回文件名到路径的映射，从而理解后续解析不依赖远程 URL 拼装")]),

        ("ParquetDatasetManager.prepare 的文件解析",
         "用户跑一次用例，系统按过滤条件解析出列车、查询与真值文件，并把查询向量与真值读进内存",
         [("step-machine", "resolve_search_files → 下载 → _resolve_selectors → 读真值的推进",
           "让读者看到 prepare 先解析文件名再下载、最后才读帧，从而理解网络失败不会留下半装载状态"),
          ("flow-chart", "with_train_files 与 needs_scalar_labels 的两处分叉",
           "让读者看到只搜索时不下载 train 文件但带标签过滤时仍读 scalar_labels，从而理解装载范围随阶段变化"),
          ("array-segments", "download_files 列表里 train/test/gt/scalar 四段的拼接",
           "让读者看到列表用 dict.fromkeys 去重后再下载，从而理解同名文件不会被拉两遍")]),

        ("ParquetGroundTruth 的宽度与 query id 校验",
         "用户拿到一份真值文件，系统在用它打分前先核对查询 id 顺序与每行邻居宽度，防止对错文件",
         [("struct-layout", "ParquetGroundTruth 的 path/neighbors_field/row_count/width 四字段",
           "让读者看到宽度是从每行实际列表长度取最小值，从而理解真值不是靠文件名猜宽度"),
          ("flow-chart", "缺字段、id 不符、宽度不足三条拒绝路径",
           "让读者看到 query id 逐行比对必须严格相等，从而理解查询顺序错位会直接失败而不是算出错召回"),
          ("state-diff", "校验前后 gt_data 从文件路径变成内存对象的差异",
           "让读者看到只有全部校验通过才构造 ParquetGroundTruth，从而理解坏真值不会流进打分器")]),

        ("LAION 大 TopK 的分档真值文件",
         "用户把 k 调到 100 万时，系统自动选对应的大真值文件；小 k 走另一份小文件，避免无谓下载",
         [("space-scale", "LAION 的 1k/100k/1m 三档查询与真值宽度",
           "让读者看到每档文件带 query_count 字段，从而理解大 k 的查询数被压缩到 200"),
          ("matrix-grid", "过滤率 × k 区间选中的真值文件格",
           "让读者看到 0.999 只发布 100k 宽而 0.5 发布到 1m，从而理解过滤越狠可用宽度越窄"),
          ("curve-plot", "k 增大与可下载真值文件体积的取舍",
           "让读者看到宽度上扬时文件更大、查询数更少，从而理解大 TopK 是带宽与精度的交换")]),

        ("过滤条件到 groundtruth 文件名的映射",
         "用户给一个 IntFilter 或 LabelFilter，系统能算出该读哪份按过滤后的真值，不必手工指定文件名",
         [("trace-path", "filter_rate 到 groundtruth_file 属性的命名轨迹",
           "让读者看到 NewIntFilter 把 0.01 变成 int_1p 再拼 neighbors_，从而理解文件名由过滤率决定"),
          ("struct-layout", "Filter 基类的 type/filter_rate 与 allows_short_groundtruth 位",
           "让读者看到 allows_short_groundtruth 是类级常量而非实例字段，从而理解夹具用例能放宽宽度校验"),
          ("graph-relate", "Filter 子类、Case.filters 与 GT 文件的引用",
           "让读者看到每个 case 用 filters 属性现算过滤对象，从而理解同一数据集能服务多种过滤条件")]),
    ]),

    ("C 指标计算与结果", [
        ("Metric 数据类：一组字段装三类用例",
         "用户从 Metric 一个对象里同时读到装载耗时、召回、QPS 和流式序列，不用为不同用例换结构",
         [("struct-layout", "Metric 中 load 段、perf 段、streaming 段的字段分区",
           "让读者看到 insert/optimize/load_duration 三段相邻，从而理解 load_duration 是两段之和"),
          ("space-scale", "Metric 中标量、列表与 additional_parameters 的占比",
           "让读者看到 conc_* 是六个平行列表、st_* 是嵌套列表，从而理解结果体积随并发档数增长"),
          ("layer-graph", "CaseRunner.run 返回 Metric 再挂进 CaseResult 的层次",
           "让读者看到指标与任务配置分字段存放，从而理解写 JSON 时能各自序列化")]),

        ("calc_recall 与 calc_vector_metrics 的集合语义",
         "用户拿到召回数字，能确认它是「命中集合占比」而不是「顺序加权分」，重复 id 不会虚高",
         [("step-machine", "ground truth 建集合、结果切片、交集计数的四步",
           "让读者看到 got 先 islice 到 count 再进集合，从而理解多余结果不会抬高分母"),
          ("state-diff", "有重复 id 与无重复 id 两次计算的差异",
           "让读者看到 unique_results 先去重才求交，从而理解重复返回不会让召回超过 1"),
          ("matrix-grid", "count、ground_truth 与 got 三种长度的对照格",
           "让读者看到 count<=0 直接返回 0，从而理解空真值不会被当成满分")]),

        ("recall_at 与多档截断",
         "用户除了总体召回，还能看到 @100/@1000 等分档召回，知道前几名的质量而不是只看全量",
         [("array-segments", "RECALL_CUTOFFS 五档与 recall_at 字典的对应",
           "让读者看到 cutoff 超过 count 就跳过，从而理解小 k 查询只产出部分档位"),
          ("curve-plot", "cutoff 增大时 recall_at 与命中数的变化",
           "让读者看到曲线随截断放宽而上升，从而理解 recall_at 不是总体召回的替代品"),
          ("collection-state", "一次打分里 recall_at_samples 的累积状态",
           "让读者看到每个 cutoff 按查询追加样本再取均值，从而理解分档召回是逐查询平均")]),

        ("NDCG / MRR 与 FTS 指标分叉",
         "用户跑全文检索用例时拿到 recall/ndcg/mrr 三件套，跑向量用例时只拿 recall/ndcg",
         [("flow-chart", "SerialSearchRunner 向量与 FTS 两条打分出口",
           "让读者看到 _use_fts_metrics 决定返回六元组还是七元组，从而理解两种工作负载不能共用返回值"),
          ("graph-relate", "calc_ndcg、calc_mrr_fts 与 qrels 的引用",
           "让读者看到 FTS 的 relevance 来自 qrels 字典而非邻居顺序，从而理解 BM25 的相关度分级"),
          ("state-diff", "同一批结果在向量与 FTS 口径下的分数差异",
           "让读者看到 FTS 按 log2(rank+1) 加权，从而理解顺序在全文检索里比向量召回更重要")]),

        ("conc_qps_list 与最大 QPS",
         "用户看到一条 QPS 随并发数变化的曲线，并取其中最大值作为该系统的吞吐结论",
         [("curve-plot", "并发数上升时 qps 与 p99 的双曲线",
           "让读者看到 qps 先升后平而 p99 持续上扬，从而理解最大 QPS 不代表可用延迟"),
          ("timeline-gantt", "各并发档各自 30 秒窗口的时间摆放",
           "让读者看到每个 conc 串行占用一个窗口，从而理解总测试时长是并发档数乘单档时长"),
          ("collection-state", "conc_num_list 与 conc_qps_list 的同步累积",
           "让读者看到两个列表按下标一一对应，从而理解绘图时不需要额外查表")]),
    ]),

    ("D 索引适配与被测后端", [
        ("DB 枚举与 init_cls 延迟导入",
         "用户写 DB.Milvus 或 DB.PgVector 就能拿到对应客户端类和配置类，没装依赖的后端不会拖垮启动",
         [("graph-relate", "DB 枚举、init_cls、config_cls 与 case_config_cls 的三条分支",
           "让读者看到三个属性都在用到时才 import，从而理解未安装的可选依赖不影响导入主模块"),
          ("trace-path", "从 DB 枚举值到具体客户端类文件的路径",
           "让读者看到每个分支直接返回实现类的类型，从而理解框架不需要注册表或反射"),
          ("arch-layers", "clients 目录、api 抽象与各后端适配的分层",
           "让读者看到适配层只依赖 api 抽象、不依赖彼此，从而理解新增后端不碰其他后端")]),

        ("IndexType / MetricType 的被测对象清单",
         "用户从一张枚举表里选出要测的索引类型与距离类型，索引适配层把它们当字符串参数透传给后端",
         [("matrix-grid", "MetricType 七种值与 IndexType 三十余种值的两维清单",
           "让读者看到 HNSW/IVF/DISKANN 只是被测后端的选项，从而理解框架本身不实现索引算法"),
          ("collection-state", "IndexType 中 HNSW 族、IVF 族与 FTS 的分组",
           "让读者看到同名索引的不同量化变体并列，从而理解参数与算法要分开配置"),
          ("struct-layout", "IndexType 成员名与字符串值的映射片段",
           "让读者看到枚举值即传给后端的字符串，从而理解 UI 配置能原样落到索引参数")]),

        ("VectorDB 抽象契约：insert/search/optimize",
         "用户写一个新后端只要实现三个方法，框架就会自动给它计时并套上同一套用例",
         [("arch-layers", "VectorDB 抽象、DB 适配与 runner 的依赖方向",
           "让读者看到 runner 只认 api.VectorDB 接口，从而理解换后端不重写执行器"),
          ("sequence-diagram", "insert_embeddings → search_embedding → optimize 的调用顺序",
           "让读者看到三处调用各自被 time_it 包住，从而理解 insert_duration 与 optimize_duration 分开记"),
          ("flow-chart", "抽象方法与 NotImplementedError 的兜底出口",
           "让读者看到未实现的方法直接抛错，从而理解不支持的后端不会被误当成通过")]),

        ("DBCaseConfig.index_param 与 search_param",
         "用户给一个后端配 HNSW 的 M 和 efSearch，框架把它们拆成建索引参数与查询参数两组字典",
         [("layer-graph", "DBConfig、DBCaseConfig 与 CaseConfig 的三层职责",
           "让读者看到连接信息、索引参数、用例参数分属三层，从而理解同一后端能跑多组索引配置"),
          ("state-diff", "index_param 与 search_param 两份字典的内容差异",
           "让读者看到构建期参数不出现在查询字典里，从而理解调 efSearch 不需要重建索引"),
          ("struct-layout", "EmptyDBCaseConfig 的空实现与默认返回",
           "让读者看到两个方法都返回空字典，从而理解无索引参数的后端不必实现这两方法")]),

        ("thread_safe 与 copy_for_thread",
         "用户跑并发插入时，线程安全后端共享一个连接，非线程安全后端每线程自己建连接",
         [("flow-chart", "thread_safe 真假两条连接策略的分支",
           "让读者看到非线程安全时 max_workers 被钳到 1，从而理解不会误用共享连接"),
          ("sequence-diagram", "copy_for_thread 后在新线程里 init 的往返",
           "让读者看到副本在自己的线程里重建连接，从而理解父进程的连接句柄不会串"),
          ("matrix-grid", "线程安全、批量搜索与 nq>1 的能力对照格",
           "让读者看到 nq>1 还要求 supports_batch_search，从而理解并发与批量是两种独立能力")]),

        ("payload_profile 与 estimated_bytes_per_query",
         "用户选 ids_only 或 vector 等返回体，框架按 k 与维度估出每次查询的字节数进成本榜",
         [("array-segments", "四种 PayloadProfile 对应的字节段拼接",
           "让读者看到 vector 档按 k 乘维度乘每维字节累加，从而理解返回向量的成本随维度线性涨"),
          ("curve-plot", "维度增大时 ids_only 与 vector 两档字节数的分化",
           "让读者看到 ids_only 是平线而 vector 上扬，从而理解返回体选择是成本开关"),
          ("graph-relate", "Case、CaseRunner 与 Metric 三处 payload_profile 的传递",
           "让读者看到 profile 从用例传到指标再写进结果，从而理解成本估算能复盘")]),
    ]),

    ("E 用例族与云上专项", [
        ("CaseLabel 六类与 run 分派",
          "用户提交不同 label 的用例，CaseRunner 自动选容量、性能、流式、全文、云插入或云冷延迟路径",
         [("flow-chart", "CaseRunner.run 按 label 的六路分派",
           "让读者看到未知 label 落到 ValueError 而不是静默返回空指标，从而理解新增 label 必须补分支"),
          ("graph-relate", "CaseLabel、Case 子类与 runner 方法的对应",
           "让读者看到每个 label 对应一个 _run_* 方法，从而理解分派表与方法名一一映射"),
          ("matrix-grid", "六类 label 与是否计召回、是否装载的对照格",
           "让读者看到容量用例只报 max_load_count，从而理解不同目的不共用指标口径")]),

        ("CapacityCase 的无限插入",
         "用户想知道库最多装多少条，系统反复灌同一批向量直到抛错或超时，回报已插入条数",
         [("step-machine", "取一批、改 metadata 起点、循环灌入的推进",
           "让读者看到 left_id 每轮累加 max_load_count，从而理解 id 不会重复导致提前冲突"),
          ("timeline-gantt", "超时窗口内多轮整批插入的时间重叠",
           "让读者看到每轮都整批重灌，从而理解容量测的是持续写入极限而非一次性吞吐"),
          ("curve-plot", "累计插入条数随时间逼近上限的曲线",
           "让读者看到曲线在后端报错处截断，从而理解最大容量来自失败点而不是配置值")]),

        ("多租户 case 与 tenant_for_id",
         "用户给一个 tenant_count，系统按 row_id 取模生成确定性租户标签并随插入传给后端",
         [("trace-path", "row_id 到 tenant_for_id 再到 tenant_labels_data 的路径",
           "让读者看到取模加前缀补零生成固定宽度标签，从而理解同一 id 总落同一租户"),
          ("array-segments", "tenant_labels() 生成的标签数组排布",
           "让读者看到标签按 id 顺序铺满 tenant_count 个，从而理解后端能预建分区键"),
          ("graph-relate", "CloudMultiTenantSearchCase、VectorDB 与 partition key 的引用",
           "让读者看到未开 use_partition_key 会被 pre_run 拒绝，从而理解多租户约束在跑前检查")]),

        ("Cloud Insert 的就绪轮询",
         "用户只测插入速度时，系统在写完后轮询后端直到 fully_searchable 和 fully_indexed 都成立",
         [("sequence-diagram", "poll_insert_readiness 两次等待的往返",
           "让读者看到先等可搜再等已建索引，从而理解两个就绪信号对应不同阶段"),
          ("state-diff", "插入完成、可搜、已索引三个时刻的指标差异",
           "让读者看到三段耗时分别落进不同字段，从而理解「写完」不等于「可查」"),
          ("timeline-gantt", "轮询间隔与 readiness_timeout 的时间轴",
           "让读者看到超时后抛错而不是无限等，从而理解云端索引慢不会挂死任务")]),

        ("Cloud Cold Latency 的冷/温两遍",
         "用户想测首次查询惩罚，系统在同一连接里先跑一遍冷查询再跑一遍温查询并算比值",
         [("state-diff", "cold_stats 与 warm_stats 的首查和 p99 差异",
           "让读者看到首查延迟被单列出来，从而理解冷启动成本不会被均值稀释"),
          ("curve-plot", "查询序号与延迟的冷热衰减曲线",
           "让读者看到首条远高于后续平台，从而理解缓存预热是延迟的主要来源"),
          ("collection-state", "cold_warm_ratio 四个比值的集合状态",
           "让读者看到首查/p99/p95/均值各算一个比值，从而理解不同分位对冷启动的敏感度不同")]),

        ("FTS BM25 case 与过滤器限制",
         "用户跑全文检索基准时只能用 MS MARCO Large 或 HotpotQA Large 的指定过滤率，其他组合被拒绝",
         [("flow-chart", "FTS_FILTER_RATES 白名单与 advanced 数据集的校验分支",
           "让读者看到不支持的过滤率在构造期报错，从而理解不会跑出不公平的 FTS 对比"),
          ("matrix-grid", "数据集规模 × 是否允许过滤的对照格",
           "让读者看到只有 Large 档带 filter_id，从而理解小语料不适合做过滤评测"),
          ("graph-relate", "FtsPerformanceCase、FtsDatasetManager 与 qrels 的指向",
           "让读者看到 recall 查询经过 qrel 过滤而非重新算，从而理解语义相关度不会被丢弃")]),
    ]),

    ("F 执行器与并发装载", [
        ("ConcurrentInsertRunner 的线程池与锁",
         "用户设置 load_concurrency 后，多个线程从一个 loader（数据集迭代器）取批并并发写入后端",
         [("arch-layers", "runner、executor、dataset iterator 与 db 的四层依赖",
           "让读者看到 executor 只负责提交任务、不认识数据集，从而理解换执行后端不改装载逻辑"),
          ("collection-state", "_iter_lock、_dataset_iter 与 _stop_event 的当前占用",
           "让读者看到只有一个线程持锁取下一批，从而理解共享迭代器不会被并发 next 撕坏"),
          ("timeline-gantt", "多个 worker 取批与写入的时间重叠",
           "让读者看到取批串行而写入并行，从而理解瓶颈在后端而不是迭代器")]),

        ("ThreadExecutor 与 AsyncExecutor",
         "用户可以在线程模式和异步模式间切换，前者用线程池后者用信号量控制并发",
         [("matrix-grid", "两种 executor 与同步/协程函数的适配格",
           "让读者看到 Async 对同步函数走 run_in_executor，从而理解两种后端接受同一提交接口"),
          ("layer-graph", "TaskExecutor 抽象到两种实现的分层",
           "让读者看到 with 语句统一 start/shutdown，从而理解生命周期不散落在调用点"),
          ("flow-chart", "wait_all 收集结果与首个异常的出口",
           "让读者看到错误被收进 TaskResult 而非立即抛，从而理解所有批都要记账后再决定")]),

        ("部分提交与不可重试错误",
         "用户遇到写入一半失败时，系统保留已提交条数并对 non_retryable 错误停止重试",
         [("state-diff", "可重试与不可重试两条路径的 inserted_count 归属",
           "让读者看到不可重试时已插入数被带进异常，从而理解重试不会重复写前缀"),
          ("flow-chart", "_insert_batch_with_retry 的重试与放弃分支",
           "让读者看到 MAX_INSERT_RETRY 后才抛 RuntimeError，从而理解瞬时错误不会立刻失败"),
          ("sequence-diagram", "worker 抛错到 stop_event 置位的回报",
           "让读者看到异常会通知其他 worker 停下，从而理解一批发错不会让全批继续空转")]),

        ("RatedMultiThreadingInsertRunner 的按速率提交",
         "用户设置 streaming insert_rate，系统每秒按固定批数提交写入并用队列信号通知搜索侧",
         [("timeline-gantt", "每轮 1 秒提交窗口与信号检查的时间摆放",
           "让读者看到 dur 不足 1 秒就补齐 sleep，从而理解提交速率不会因客户端快而漂移"),
          ("collection-state", "executing_futures 与 sig_idx 的当前计数",
           "让读者看到每完成 batch_rate 个就发一次信号，从而理解搜索阶段按插入进度推进"),
          ("curve-plot", "提交速率与未完成任务队列深度的关系",
           "让读者看到后端变慢时队列堆积，从而理解 200 任务上限是保护客户端的闸门")]),

        ("超时与 kill_proc_tree",
         "用户给装载或优化设超时，系统先发 SIGTERM 再对顽固子进程发 SIGKILL",
         [("flow-chart", "timeout 装饰器在 SIGALRM 下的抛错路径",
           "让读者看到非主线程直接 yield 不设闹钟，从而理解子进程里不误装信号处理器"),
          ("timeline-gantt", "SIGTERM 到 grace 再到 SIGKILL 的时间线",
           "让读者看到 grace 后再强杀，从而理解正常退出有机会清理而非立刻被杀"),
          ("graph-relate", "kill_proc_tree、ProcessPoolExecutor 与子进程树的指向",
           "让读者看到超时时按 executor 的 pid 列表清理，从而理解不会误杀无关进程")]),

        ("加载复用键 load_reuse_key",
         "用户连跑多个性能用例，系统用一把复合键判断哪些用例能复用已装数据，省掉重复装载",
         [("struct-layout", "load_reuse_key 十一个分量的字段排布",
           "让读者看到 db、配置哈希、collection、数据集与租户路由各占一位，从而理解复用条件是可枚举的"),
          ("matrix-grid", "同数据集不同过滤条件能否复用的对照格",
           "让读者看到 range 过滤多一个 int_field，从而理解两种过滤不共用同一个 collection"),
          ("state-diff", "复用命中前后 drop_old 与 load_duration 的差异",
           "让读者看到命中时沿用上次装载耗时，从而理解报告里的 load_duration 是真实的而非重复计时")]),
    ]),

    ("G 延迟、吞吐与结果产物", [
        ("SerialSearchRunner 的逐查询打分",
         "用户拿到串行延迟与召回，框架把每条查询单独计时再逐条与真值比对，最后取分位数",
         [("step-machine", "取真值行、计时查询、算指标、追加样本的推进",
           "让读者看到每条查询只推进一个 gt 迭代，从而理解查询与真值必须严格等长"),
          ("trace-path", "一条查询从 _search_embedding 到 calc_vector_metrics 的轨迹",
           "让读者看到打分在子进程里完成，从而理解主进程不会被大语料计算阻塞"),
          ("collection-state", "latencies、recalls、ndcgs 三个列表的累积",
           "让读者看到分位数由完整列表算，从而理解 p99 不是在线近似")]),

        ("ground truth 宽度校验与 short groundtruth",
         "用户给过滤用例配窄真值时系统按匹配行数计分，不会把只有 5 条真值的 k=100 判成满分以下",
         [("flow-chart", "_validate_ground_truth 的三种放行出口",
           "让读者看到 allows_short_groundtruth 时跳过宽度检查，从而理解夹具用例的合法窄真值"),
          ("state-diff", "scored_k 修正前后打分分母的差异",
           "让读者看到分母变成 min(k, len(gt))，从而理解过滤用例的满分仍是 1"),
          ("struct-layout", "ParquetGroundTruth.width 与请求 k 的字段对照",
           "让读者看到 width 字段参与校验，从而理解不用逐行展开就能拒绝窄文件")]),

        ("MultiProcessingSearchRunner 的并发扫描",
         "用户从并发 1 扫到 80，系统用 spawn 进程池逐档跑满 30 秒并取最大 QPS",
         [("sequence-diagram", "主进程 notify_all 到各 worker 起跑的往返",
           "让读者看到所有 worker 先 q.put 再等条件变量，从而理解计时窗口不会错开"),
          ("timeline-gantt", "多档并发在各自窗口内的时间重叠",
           "让读者看到每档各自计时并取最晚完成时刻，从而理解 QPS 分母是真实墙钟"),
          ("collection-state", "q、cond 与 future_iter 的集合状态",
           "让读者看到队列填满才放行，从而理解慢 worker 会被超时闸门挡下")]),

        ("HDR Histogram 的延迟聚合",
         "用户在高并发下拿 p99 而不爆内存，worker 内用直方图预聚合再回传小字典",
         [("space-scale", "1 微秒到 60 秒的量程与三位有效数字的桶宽",
           "让读者看到量程和精度常量写死，从而理解跨进程汇总不需要原始样本"),
          ("curve-plot", "桶宽精度与内存占用的取舍",
           "让读者看到有效数字调高桶更细但更占内存，从而理解默认值是折中"),
          ("state-diff", "原始延迟列表与聚合字典的差异",
           "让读者看到 worker 只回四个统计值，从而理解大并发不会把队列撑爆")]),

        ("结果 JSON 与敏感字段脱敏",
         "用户把结果交付给排行榜，系统在写文件前把 api_key、password、token 一律替换成星号",
         [("struct-layout", "TestResult 中 run_id/results/timestamp 的字段排布",
           "让读者看到 file_fmt 用日期加标签加 db 拼名，从而理解结果文件可预测"),
          ("flow-chart", "model_dump_for_output 到 _redact_sensitive_fields 的分支",
           "让读者看到递归遍历字典和列表才替换，从而理解嵌套配置里的密钥也不会漏"),
          ("array-segments", "结果 JSON 中 metrics/task_config/case_config 三段的切分",
           "让读者看到不同 case 改写三段内容，从而理解云上用例的指标字段并不统一")]),

        ("ResultCollector 按 run_id/db 汇总",
         "用户从一堆 result_*.json 里按运行或按后端做结果汇总，FTS 发布产物还能合并成每个后端一份",
         [("graph-relate", "collect、_group_key 与 merge_by_db 的调用关系",
           "让读者看到默认按 run_id 分、发布时按 db 分，从而理解两种视角共用一份读取逻辑"),
          ("state-diff", "合并前后 result 文件集合的差异",
           "让读者看到 replace 会删掉不在输出集合里的源文件，从而理解它只用于发布目录"),
          ("collection-state", "results_d 字典按 key 聚合的状态",
           "让读者看到同 key 的 results 被 extend 而不是覆盖，从而理解多文件属于同一次运行")]),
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
