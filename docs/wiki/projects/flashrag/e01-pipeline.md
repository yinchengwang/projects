---
project: flashrag
feature: pipeline
page_type: feature
schema_version: 1
title: 流水线家族
refs:
  - path: ./flashrag/pipeline/pipeline.py
    symbols: [BasicPipeline, SequentialPipeline, ConditionalPipeline, AdaptivePipeline]
---
## 一句话职责

`pipeline.py`（203 行）定义四条 RAG 流水线：`BasicPipeline` 是基类，`SequentialPipeline` 是"检索→精炼→生成"的顺序主线，`ConditionalPipeline` 用裁判把问题分成"要检索/不要检索"两路，`AdaptivePipeline` 用裁判把问题分成 no-rag / 单跳 / 多跳三路。它的职责是**把组件串成一次完整流程**，不负责单组件实现（retriever/refiner/generator 各自独立）、不负责评测指标（交给 `Evaluator`）。`BasicPipeline.__init__` 里只有五件事：保存 `config` 与 `device`、`self.retriever = None`（占位）、`self.evaluator = Evaluator(config)`、`self.save_retrieval_cache = config["save_retrieval_cache"]`、默认 `prompt_template = PromptTemplate(config)`。注意 **`Evaluator` 在基类构造时就创建好了**，所以每条流水线都自动带评估能力，而 `evaluate()` 方法统一封装了"可选的预测后处理 → 评测 → 保存检索缓存"三件事。

从职责边界看，流水线层不实现任何组件算法，也不定义任何指标；它只做三件事：**装配**（构造或接收 retriever / generator / refiner / judger）、**编排**（决定谁先谁后、数据怎么分流合流）、**收尾**（评测、缓存落盘、资源释放）。这一定位让 `pipeline.py` 只有 203 行，却覆盖了论文里最常复现的四种 RAG 变体。四条流水线的共同底座是 `BasicPipeline`：它持有 `evaluator` 与 `prompt_template`，并把 `evaluate()` 作为唯一收尾入口，因此任何子类只要把数据写进 `Dataset.output` 就算完成任务。换句话说，`Dataset` 是流水线与各组件之间真正的"总线"——组件不直接互相调用，而是通过 `update_output()` 把结果写在同一个对象上，下一步再从同名属性读走。这种"以数据为中介"的编排方式让任何一步都可以被替换或跳过（例如把 refiner 设为 `None`），也让调试变得直观：把 `intermediate_data.json` 打开就能看到每一步写进了什么。代价是步骤之间的依赖是隐式的——代码里没有声明"refine_result 必须先于 prompt"，只靠 `run()` 里的语句顺序保证，重排步骤时容易出错。

四条流水线对外暴露的接口高度一致：都提供 `run(dataset, do_eval=True, pred_process_fun=None)`，都返回同一个 `Dataset` 对象，都把 `judge_result` / `retrieval_result` / `pred` 等字段写在 `output` 里。这种一致性让上层实验脚本可以用同一套循环跑不同变体：构造一条流水线对象、读数据集、跑 `run`、写结果。代价是四条流水线的构造签名不同（`AdaptivePipeline` 要三个模板、`ConditionalPipeline` 不要模板），调用方必须知道具体类型才能正确初始化；工厂里没有 `get_pipeline()` 这一环，选择哪条流水线完全由实验脚本自己决定。这也符合 FlashRAG 的定位：它不替研究者决定实验设计，只把实验设计所需的零件准备好。

## 机制是什么

流水线家族的机制是**"基类统一收尾 + 子类分派流程"**。

`BasicPipeline.run(dataset)` 是 `pass`，docstring 是「The overall inference process of a RAG framework.」；`evaluate(dataset, do_eval=True, pred_process_fun=None)` 才是共享的收尾逻辑：`if pred_process_fun is not None: dataset = pred_process_fun(dataset)`；`if do_eval: eval_result = self.evaluator.evaluate(dataset); print(eval_result)`；`if self.save_retrieval_cache: self.retriever._save_cache()`；最后 `return dataset`。**`pred_process_fun` 是一个钩子**，让调用方在评测前做自定义后处理（例如从生成文本里抽答案）；`save_retrieval_cache` 则把缓存落盘与评测放在一起，保证"评测完就存缓存"。

`SequentialPipeline` 的构造 docstring 用三行缩进写清了主线：「inference stage: query -> pre-retrieval -> retriever -> post-retrieval -> generator」。构造时若 `generator is None` 就 `get_generator(config)`、若 `retriever is None` 就 `get_retriever(config)`——**支持外部注入实例**，这是 `ConditionalPipeline` / `AdaptivePipeline` 复用同一 retriever/generator 的关键。`use_fid = config["use_fid"]`；`if config["refiner_name"] is not None: self.refiner = get_refiner(config, self.retriever, self.generator) else: self.refiner = None`。注意 `# TODO: add rewriter module` 还留在构造里，说明 pre-retrieval 重写尚未实现。

`naive_run(dataset, do_eval=True, pred_process_fun=None)` 是零样本基线：直接 `input_prompts = [self.prompt_template.get_string(question=q) for q in dataset.question]`，**只给 question、不给检索结果**，然后 `generator.generate(input_prompts)`，写进 `dataset.output["pred"]`，最后调 `evaluate()`。它的注释是「# direct generation without RAG」。

`run(dataset, do_eval=True, pred_process_fun=None)` 是顺序主线，可以拆成六步：
1. `input_query = dataset.question`；`retrieval_results, doc_scores = self.retriever.batch_search(input_query, return_score=True)`；写进 `dataset.update_output("retrieval_result", ...)` 与 `("doc_scores", ...)`。
2. 若有 refiner：先看 `input_prompt_flag = self.refiner.input_prompt_flag`，若 `"llmlingua" in self.refiner.name and input_prompt_flag`，先把问题+检索结果拼成 prompt、写进 dataset，再让 refiner 直接压缩这段 prompt（返回的就是最终提示）；否则让 refiner 处理检索结果，写进 `refine_result`，再用 `formatted_reference=r` 拼提示。
3. 若无 refiner 且不用 FiD：`get_string(question=q, retrieval_result=r)` 逐条拼。
4. 若 `use_fid`：`print("Use FiD generation")`，对每条样本 `q + " " + doc['contents']` 拼成列表——**每个文档单独一段**，交给 FiD 模型。
5. `dataset.update_output("prompt", input_prompts)`；然后 `if self.refiner: del self.refiner`——注释写明「# delete used refiner to release memory」，因为压缩模型很占显存，用完立刻释放。
6. `pred_answer_list = self.generator.generate(input_prompts)`；写进 `pred`；`self.evaluate(...)`。

`ConditionalPipeline` 的 docstring 是「inference stage: query -> judger -> sequential pipeline or naive generate」。构造里 `self.judger = get_judger(config)`，然后**先创建 retriever/generator 实例，再把它们注入一个共享的 `SequentialPipeline`**：`self.sequential_pipeline = SequentialPipeline(config, prompt_template, retriever=self.retriever, generator=self.generator)`。此外还造了一个 `self.zero_shot_templete`（拼写是 `templete`，源码原样），system prompt 是「Answer the question based on your own knowledge. Only give me the answer and do not output any other words.」。`run` 时：`judge_result = self.judger.judge(dataset)` → 写进 `judge_result` → `dataset_split = split_dataset(dataset, judge_result)` → `pos_dataset = dataset_split[True]`、`neg_dataset = dataset_split[False]` → 正样本走 `sequential_pipeline.run(pos_dataset, do_eval=False)` → **把 `sequential_pipeline.prompt_template` 换成 `zero_shot_templete`** → 负样本走 `naive_run(neg_dataset, do_eval=False)` → `merge_dataset(dataset_split, judge_result)` → 最后由外层 `self.evaluate(...)` 统一评测。**注意 `do_eval=False` 的使用**：子流水线不评测，避免在子集上算一遍指标、且 `Evaluator` 会面对长度不匹配的数据集。

`AdaptivePipeline` 的构造 docstring 是「Load three pipeline for three types of query: naive/single-hop/multi-hop」。它加载三条流水线：`norag_pipeline`（`SequentialPipeline` 配零样本模板）、`single_hop_pipeline`（`SequentialPipeline` 配调用方给的 `single_hop_prompt_template`）、`multi_hop_pipeline`（`from flashrag.pipeline import IRCOTPipeline`，`max_iter=5`）。`run` 时 `judge_result = self.judger.judge(dataset)` 返回 `A`/`B`/`C` 三类，`for symbol, symbol_dataset in dataset_split.items():` 分别 `naive_run` / `run` / `IRCOTPipeline.run`，其他符号 `assert False, "Unknown symbol!"`，最后同样 `merge_dataset` + 统一 `evaluate`。

源码里有一个真实的 bug 痕迹：`if norag_template is None: norag_templete = PromptTemplate(...)`——赋值目标是 **`norag_templete`**（少一个 `l`），但下面用的是 `prompt_template=norag_templete`，恰好同名所以能跑；而参数名 `norag_template` 从未被真正使用。这是"拼写错误自洽"的典型案例。

## 怎么实现的

四条流水线合起来展示了"论文里的 RAG 变体如何落到工程代码"。有几个细节值得单独拿出来讲。

第一是**依赖注入的一致性**。`SequentialPipeline.__init__(config, prompt_template=None, retriever=None, generator=None)` 同时接受可选组件；`ConditionalPipeline` 与 `AdaptivePipeline` 都先 `if retriever is None: retriever = get_retriever(config)` 再把它传给子流水线。这样三条流水线共享同一个检索器实例——**缓存字典也在内存里共享**，避免重复加载 faiss 索引与语料。`MultiRetrieverRouter` 的 `load_all_retriever()` 还有 `all_corpus_dict` 做语料复用，两层复用叠在一起，是内存控制的关键。

第二是**`do_eval=False` 的层级纪律**。子流水线在 `run(..., do_eval=False)` 下不会调 `Evaluator`，只有最外层 `ConditionalPipeline.run` / `AdaptivePipeline.run` 在合并数据集后调一次 `self.evaluate(dataset, do_eval=do_eval, ...)`。这保证指标是在"完整数据集 + 统一后处理"上算的。如果子流水线也评测，不仅浪费时间，还会因为子集字段不齐而拿不到正确指标。

第三是**模板切换的副作用**。`ConditionalPipeline` 在 `pos_dataset = self.sequential_pipeline.run(...)` 之后直接改 `self.sequential_pipeline.prompt_template = self.zero_shot_templete`，再跑负样本。这个做法很省事，但意味着同一条流水线对象在两次调用之间处于不同状态——**若外部并发调用或在别处复用该对象，就会拿到错误的模板**。源码没有加锁也没有恢复原模板，这是可重入性上的真实代价。

第四是**裁判的两套语义**。`SKRJudger` 返回布尔列表，用 KNN 近邻投票：`training_data_delta = training_pos_num - training_neg_num`，`topk_delta = ir_better_num - ir_worse_num`，然后按 `training_data_delta < 0` 分两支，与 `int(training_data_delta * topk / training_data_num)` 比较来决定 `judgement`。`AdaptiveJudger` 返回 `A`/`B`/`C`，用 `AutoModelForSeq2SeqLM.generate(... output_scores=True)` 取第一步分数，对 token `"A"`/`"B"`/`"C"` 做 softmax，再 `np.argmax(probs, 0)` 映射成标签。`ConditionalPipeline` 用 `dataset_split[True]`/`[False]`，`AdaptivePipeline` 用 `"A"`/`"B"`/`"C"`——**两个裁判的输出契约不同，但流水线通过 `split_dataset` 把符号当作字典键统一处理**，这是 `dataset/utils.py` 里 `set(split_symbol)` 泛化的价值。

第五是**FiD 路径的数据形态切换**。`SequentialPipeline.run` 里 `use_fid` 为真时，`input_prompts` 从 `List[str]` 变成 `List[List[str]]`（每条样本是 `q + " " + doc['contents']` 的列表）。`PromptTemplate` 在这个分支完全不参与，`EncoderDecoderGenerator.generate` 则通过 `encode_passages()` 把三维张量喂给 `FiDT5`。**这是整条流水线里唯一一处提示格式与模型输入形态同时改变的路径**，也是 `use_fid` 只允许 encoder-decoder 模型的原因（工厂里 `get_generator` 对 t5/bart 选 EncoderDecoder，而 `EncoderDecoderGenerator` 里 FiD 只支持 T5：`assert False, "FiD only support T5"` for BART）。

第六是**内存释放时机**。`del self.refiner` 发生在 `generator.generate()` **之前**：压缩模型用完立刻删，给生成模型腾显存。这是一个很实际的研究工程技巧——多个大模型串在一条流水线里，不能同时驻留。`ConditionalPipeline` 与 `AdaptivePipeline` 复用同一个 retriever/generator，但 refiner 是各自 `SequentialPipeline` 内部构造的，会被释放掉。

第七是**流水线之外的兄弟文件**。`flashrag/pipeline/` 下还有 `active_pipeline.py`（1102 行）、`reasoning_pipeline.py`（766 行）、`branching_pipeline.py`（218 行）、`mm_pipeline.py`（77 行）、`replug_utils.py`（212 行）、`ReaRAG_utils.py`（128 行）——它们扩展到主动检索、推理时检索、分支检索与多模态场景。本文聚焦的 `pipeline.py` 是这棵家族树的根。

## 关键取舍

**源码事实：** `flashrag/pipeline/pipeline.py`（203 行）`BasicPipeline` docstring「Base object of all pipelines. A pipeline includes the overall process of RAG. If you want to implement a pipeline, you should inherit this class.」，`__init__` 里 `self.evaluator = Evaluator(config)`，`evaluate` 里 `pred_process_fun` 钩子 + `do_eval` + `if self.save_retrieval_cache: self.retriever._save_cache()`；`SequentialPipeline` 构造 docstring「inference stage: query -> pre-retrieval -> retriever -> post-retrieval -> generator」，注释 `# TODO: add rewriter module`；`naive_run` 注释「# direct generation without RAG」；`run` 里 llmlingua 分支判 `"llmlingua" in self.refiner.name and input_prompt_flag`，FiD 分支 `print("Use FiD generation")` 并 `q + " " + doc['contents']`，注释「# delete used refiner to release memory」；`ConditionalPipeline` 用 `dataset_split[True]`/`[False]`，`self.sequential_pipeline.prompt_template = self.zero_shot_templete`；`AdaptivePipeline` 的 `# Load three pipeline for three types of query: naive/single-hop/multi-hop`，三条分支 A/B/C，`IRCOTPipeline(..., max_iter=5)`，`assert False, "Unknown symbol!"`；`if norag_template is None: norag_templete = PromptTemplate(...)` 拼写为 `templete` 且参数 `norag_template` 从未真正使用。`flashrag/judger/judger.py` 里 `SKRJudger` 返回布尔、`AdaptiveJudger` 返回 A/B/C。

**架构推论：** "基类统一评测收尾 + 子类做 `do_eval=False`"是清晰的层级纪律，保证指标口径一致；但 `pred_process_fun` 只在最外层生效，子流水线里的中间产物不做后处理。

**架构推论：** "依赖注入共享组件"既省内存又共享缓存，但相同对象跨多次调用会保留状态（模板被改、缓存被写），可重入性依赖调用方小心。

**架构推论：** "裁判输出契约不统一"靠 `split_dataset` 的字典键泛化兜住，这是很聪明的解耦；代价是流水线必须知道每个裁判返回什么符号（True/False vs A/B/C）。

**架构推论：** "`del refiner` 在 generate 之前"是有价值的显存管理，但它让流水线对象在 `run` 之后**不可重复使用**（第二次 run 时 `self.refiner` 已删），这是一个隐性生命周期。

**架构推论：** "`norag_templete` 拼写自洽"说明参数名与局部变量名不一致时代码仍能跑，但外部传入的 `norag_template` 会被无声忽略——这类 bug 靠门禁与类型检查都发现不了。

**而有一处主核明显更强：**「执行路径与状态可查询」。 PostgreSQL 的 `EXPLAIN ANALYZE` 能把"为什么走这条分支、每一步花了多久、扫描了多少行"完整打印出来，`pg_stat_activity` 能看到当前会话正在执行什么；FlashRAG 的流水线只有零星的 `print`（「Use FiD generation」）和进度条，`judge_result` 虽然写进了 dataset，但没有"为什么这个样本被判成 C"的解释，也没有各阶段耗时。主核在可观测执行上明显更强。

对 agent 工程最直接的五条启示。其一，**编排层统一收尾**（评测、缓存落盘），子流程只做变换。其二，**共享昂贵组件但显式管理状态**，别让模板切换之类的修改跨调用残留。其三，**裁判输出用统一的可泛化符号**，让分发逻辑与判据解耦。其四，**大模型用完立即释放**，编排层要管显存生命周期。其五，**关键分支与耗时要可解释**，agent 的多路编排必须能回答"为什么走这条路"。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `./flashrag/pipeline/pipeline.py` | `BasicPipeline` | 流水线基类（统一评测与缓存收尾） |
| `./flashrag/pipeline/pipeline.py` | `SequentialPipeline` | 检索→精炼→生成主线，含 FiD 与零样本分支 |
| `./flashrag/pipeline/pipeline.py` | `ConditionalPipeline` | 裁判分流 True/False 两路 |
| `./flashrag/pipeline/pipeline.py` | `AdaptivePipeline` | 裁判分流 A/B/C 三路，含 IRCOTPipeline |
| `./flashrag/judger/judger.py` | `SKRJudger` / `AdaptiveJudger` | 布尔判定与 A/B/C 分类裁判 |
| `./flashrag/dataset/utils.py` | `split_dataset` / `merge_dataset` | 按裁判符号保序拆分与合并 |

## 参考

- [FlashRAG 源码仓库](https://github.com/RUC-NLPIR/FlashRAG)
- [FlashRAG 流水线源码](https://github.com/RUC-NLPIR/FlashRAG/blob/main/flashrag/pipeline/pipeline.py)
- [Adaptive-RAG 论文](https://aclanthology.org/2024.naacl-long.389.pdf)
- [PostgreSQL EXPLAIN ANALYZE 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

流水线层要回答"一个复杂请求该走哪条路径"。主核（`engine/db/`）的查询执行器面对的是同构问题：多条候选计划、按代价选择、逐算子执行、最后汇总——并且它把整个过程做成了可查询的数据。

**其一，`ConditionalPipeline` / `AdaptivePipeline` 的分流对应 PG 的 planner 选计划。** `judger.judge(dataset)` 像 planner 的代价比较，`split_dataset` 按符号拆分像把计划树分成多个算子分支，`merge_dataset` 像最终的结果收集节点。PG 用 `EXPLAIN` 展示选中的计划树；FlashRAG 只把 `judge_result` 存进 dataset，不解释"为什么这样判"。

**其二，依赖注入共享 retriever/generator 对应 PG 的 plan 复用与缓存。** 同一实例跨子流水线复用，与 PG 缓存 plan（`plan_cache_mode`）同构；PG 有 `pg_prepared_statements` 可查缓存的 plan，FlashRAG 的共享是隐式的对象引用。

**其三，`do_eval=False` 的层级纪律对应 PG 的 `EXPLAIN ANALYZE` 只在最外层计时。** 子算子不单独汇总统计，最终计划在顶层报告——但 PG 仍能给出每个节点的耗时，FlashRAG 只有最外层的总指标。

**其四，`del refiner` 释放显存对应 PG 的 `work_mem` 与算子 spill。** 用完即释放与 PG 在算子结束后归还内存、超预算时落盘同构；PG 会在 `EXPLAIN (ANALYZE, BUFFERS)` 里标出 `temp read/write`，FlashRAG 没有资源回收的记录。

**其五，裁判 A/B/C 语义对应 PG 的分区剪枝。** `SKRJudger` / `AdaptiveJudger` 把样本分到不同处理路径，与 PG 根据分区键跳过无关分区同构；PG 的 `EXPLAIN` 会显示哪些分区被扫描，FlashRAG 的"剪枝决策"只在 `judge_result` 字段里。

对 agent 工程最直接的价值有五条。其一，**编排层统一收尾**，评测与资源回收放在一处。其二，**分流决策要可解释**，agent 的多路编排要能回答"为什么走这条"。其三，**共享组件要显式管理生命周期**，别让状态跨调用残留。其四，**昂贵模型用完即释放**，编排层必须管显存。其五，**给执行路径加耗时统计**，像 `EXPLAIN ANALYZE` 一样逐段可见。
