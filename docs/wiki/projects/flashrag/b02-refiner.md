---
project: flashrag
feature: refiner
page_type: feature
schema_version: 1
title: 精炼器家族
refs:
  - path: ./flashrag/refiner/refiner.py
    symbols: [BaseRefiner, LLMLinguaRefiner, SelectiveContextRefiner, ExtractiveRefiner, AbstractiveRecompRefiner]
---
## 一句话职责

`refiner.py`（213 行）负责把检索回来的原始文档"压缩"成更小、更相关的上下文，再交给生成器；它不负责首轮检索、不负责生成调用，只做"中间那一刀"。文件里四个实现代表四条研究路线：LLMLingua / SelectiveContext 用**小模型做 token 级剪枝**，ExtractiveRefiner 用**向量相似度做句子级选择**，AbstractiveRecompRefiner 用**seq2seq 模型做摘要式重写**。基类 `BaseRefiner` 极薄：构造时保存 `config`、`name = config["refiner_name"]`、`model_path = config["refiner_model_path"]`、`device = config["device"]`，以及 `input_prompt_flag = config["refiner_input_prompt_flag"] if ... else False`；`run(item)` 是 `pass`，`batch_run(dataset, batch_size=None)` 默认写成列表推导 `[self.run(item) for item in dataset]`。四个子类全部覆盖 `batch_run` 而不覆盖 `run`——说明这一层的真实接口是"对整个数据集批量处理"，因为压缩模型必须成批跑才有效。这个边界很重要：流水线里 `SequentialPipeline.run()` 会先 `retriever.batch_search()`，再 `refiner.batch_run(dataset)`，把结果写进 `dataset.update_output("refine_result", ...)`，最后才拼提示。精炼器是"检索结果与提示模板之间的可插拔变换器"。

从职责边界看，精炼器不碰索引、不碰生成器，也不决定"要不要检索"——它只在检索结果已经拿到、提示尚未拼好这个窗口里工作。四个实现的返回契约是"一段可直接塞进 `{reference}` 占位符的文本"，至于这段文本是 token 剪枝后的完整提示、小模型压缩文本、按原文顺序排列的句子集合，还是 seq2seq 生成的摘要，流水线一概不关心。`SequentialPipeline.run()` 只做两件事：把结果写进 `dataset.output["refine_result"]`，然后用 `formatted_reference=r` 调用提示模板。这种"最弱契约"带来极大的实现自由度，也带来一个隐性风险：LLMLingua 在 `input_prompt_flag` 为真时返回的是**整段压缩后的提示**（含指令与问题），而 Extractive / Abstractive 返回的是**纯参考文本**，两者语义完全不同，却被流水线用同一个字段承载。调用方必须知道 `"llmlingua" in refiner.name` 这个特判分支的存在，否则会把"已经包含问题的提示"再次塞进模板的问题占位符。这也是为什么 `SequentialPipeline` 里专门写了 if "llmlingua" in self.refiner.name and input_prompt_flag 这一条件——它是四类精炼器之间语义差异的唯一调节处，理解它就理解了"为什么有些精炼器走 prompt 分支、有些走 retrieval 分支"。

## 机制是什么

精炼器家族的机制可以概括为**"四种压缩粒度，一个批量接口"**。

`LLMLinguaRefiner` 的 docstring 是「Implementation for (Long)LLMLingua.」。它内置一个 `default_config`：`use_llmlingua2=False`、`rate=0.55`、`condition_in_question="after_condition"`、`reorder_context="sort"`、`dynamic_context_compression_ratio=0.3`、`condition_compare=True`、`context_budget="+100"`、`rank_method="longllmlingua"`。如果用户配置里有 `llmlingua_config` 且非 `None` 就整份替换默认，否则用默认。构造时先 `from flashrag.refiner.llmlingua_compressor import PromptCompressor`（延迟导入，因为该文件有 2177 行且依赖重），然后 `self.compress_config.pop('use_llmlingua2')` 取出开关（注意是 pop，会修改配置字典），传给 `PromptCompressor(model_name=self.model_path, use_llmlingua2=use_llmlingua2)`。`batch_run(dataset)` 用 `tqdm(dataset, desc="Refining process: ")` 逐条处理：`input_prompt_flag` 为真时取 `item.prompt`，按 `"\n\n"` 切成三段——注释写明「need fixed format prompt: instr + demon(retrieval results) + question」，`instruction, question = prompt_split[0], prompt_split[-1]`，中间 `"\n".join(prompt_split[1:-1])` 当 demonstration，然后调 `compress_prompt([i for i in demonstration.split("\n") if i != ""], instruction=..., question=..., **self.compress_config)`；否则走 `item.retrieval_result`，用 `format_reference()` 拼成 `Doc {idx+1}(Title: {title}) {text}` 再按行拆成 docs。两种路径都取返回字典的 `["compressed_prompt"]`。

`SelectiveContextRefiner` 的 docstring 是「Implementation for Selective Context」。它固定 `SelectiveContext(model_type="gpt2", model_path=self.model_path, lang="en")`——语言写死英文，默认 `{"reduce_ratio": 0.5}`，用户可用 `sc_config` 覆盖。`batch_run` 先把每个 item 的检索结果 `format_reference()` 成字符串，`for text in tqdm(all_inputs, ...)` 调 `compress_text, _ = self.refiner(text, **self.compress_config)`，只取第一个返回值。

`ExtractiveRefiner` 的 docstring 是「Implementation for Extractive compressor. Using retrieval method to select sentences or other granularity data.」。它读 `refiner_topk`、`refiner_pooling_method`、`refiner_encode_max_length`，`mini_batch_size` 默认 256，然后造一个 `Encoder(model_name=self.name, model_path=self.model_path, pooling_method=..., max_length=..., use_fp16=True)`。压缩过程不是模型生成，而是把文档按句子切开、编码、用 question embedding 与 sentence embedding 做内积打分、取 topk 句子。

## 怎么实现的

`ExtractiveRefiner.batch_run()` 的实现把"抽取式压缩"拆成五个可验证的步骤。第一步从 `dataset.retrieval_result` 取文档，对每个 doc 的 `contents` 用 `"\n".join(doc_item["contents"].split("\n")[1:])` 去掉第一行标题行（因为 `format_reference` 约定第一行是 title）。第二步按正则 `r"(?<=[.!?])\s+(?![a-z])"` 切句，过滤 `len(i.strip()) > 5` 的短片段，源码注释是「# split into sentences: [[sent1, sent2,...], [...]]」。第三步按 `batch_size`（默认 16）遍历问题，对每批问题 `question_embs = self.encoder.encode(batch_questions, is_query=True)`，再把该批所有句子 flatten 成 `sum(batch_sents, [])`，按 `mini_batch_size` 分块编码（进度条描述 `'Sentence encoding..,'` 连逗号都保留在原码里），最后 `np.concatenate(sent_embs, axis=0)`。第四步 `scores = question_embs @ sent_embs.T` 得到 [问题数 × 句子数] 的相似度矩阵，再用 `start_idx` 游标把展平后的分数切回每个问题的句子列表，`assert len(sent_scores) == len(sent_list)` 保证对齐。第五步取 topk：若 `len(sent_scores) < self.topk` 就整份保留；否则 `torch.topk(torch.Tensor(sent_scores), min(self.topk, len(sent_scores))).indices.tolist()`，并按原句序 `sorted(topk_idxs)` 输出——**这是关键细节：按分数选出 topk 后，输出按原文顺序还原，而不是按分数排序**，避免打乱证据的叙述顺序。

`AbstractiveRecompRefiner` 的 docstring 引用了论文：「RECOMP: Improving Retrieval-Augmented LMs with Compression and Selective Augmentation.」。构造读 `refiner_max_input_length` / `refiner_max_output_length`，用 `AutoTokenizer.from_pretrained` 与 `AutoModelForSeq2SeqLM.from_pretrained` 加载，然后硬编码 `self.model.cuda()` 与 `self.model.eval()`——它不像其他类那样用 `self.device`，意味着 CPU 环境下会直接失败。`batch_run(dataset, batch_size=2)` 同样先剥掉文档标题行，然后按训练格式拼输入：`"Question: {question}\n Document: {document}\n Summary: "`，其中 `document` 是该问题所有文档正文用 `"\n".join(docs)` 连接。分词器用 `return_tensors="pt", padding=True, truncation=True, max_length=self.max_input_length` 并 `.to(self.device)`，生成时 `max_length=self.max_output_length`，解码用 `skip_special_tokens=True, clean_up_tokenization_spaces=False`。

四个实现的**返回形态并不统一**：LLMLingua 返回 `compressed_prompt` 字符串（已经是可直接用的提示），SelectiveContext 返回压缩文本，ExtractiveRefiner 返回按空格连接的句子字符串，AbstractiveRecompRefiner 返回模型生成的摘要字符串。流水线通过 `dataset.update_output("refine_result", refine_results)` 把它们一律存进 `refine_result` 字段，再由 `PromptTemplate.get_string(question=q, formatted_reference=r)` 当"已格式化的参考"使用。也就是说，**refiner 的输出契约是"一段可以直接塞进 `{reference}` 占位符的文本"**，至于这段文本是 token 剪枝后的提示、压缩文本、句子集合还是摘要，流水线不关心。

`format_reference()` 在两个类里重复实现（LLMLingua 与 SelectiveContext 各一份，代码逐字相同）：遍历 `retrieval_result`，`content = doc_item["contents"]`，`title = content.split("\n")[0]`，`text = "\n".join(content.split("\n")[1:])`，拼成 `f"Doc {idx+1}(Title: {title}) {text}\n"`。这与 `PromptTemplate.format_reference()` 的默认模板格式一致——**精炼器与提示模板共享同一份"文档序列化约定"**，但各自独立实现，没有抽成公共函数。

## 关键取舍

**源码事实：** `flashrag/refiner/refiner.py`（213 行）定义 `BaseRefiner`（9–31 行，docstring「Base object of Refiner method」，`batch_run` 默认 `[self.run(item) for item in dataset]`）；`LLMLinguaRefiner`（34–97 行，docstring「Implementation for (Long)LLMLingua.」，`default_config` 含 `rate=0.55`、`condition_in_question="after_condition"`、`reorder_context="sort"`、`dynamic_context_compression_ratio=0.3`、`context_budget="+100"`、`rank_method="longllmlingua"`，用 `self.compress_config.pop('use_llmlingua2')`，`input_prompt_flag` 分支注释「need fixed format prompt: instr + demon(retrieval results) + question」）；`SelectiveContextRefiner`（100–136 行，docstring「Implementation for Selective Context」，`SelectiveContext(model_type="gpt2", ..., lang="en")` 写死英文，默认 `reduce_ratio=0.5`）；`ExtractiveRefiner`（139–206 行，docstring「Using retrieval method to select sentences or other granularity data」，正则 `(?<=[.!?])\s+(?![a-z])` 切句并 `len(i.strip()) > 5`，`scores = question_embs @ sent_embs.T`，不足 topk 整份保留，否则 `torch.topk(...).indices.tolist()` 后按 `sorted(topk_idxs)` 还原原文顺序）；`AbstractiveRecompRefiner`（209–257 行，docstring 引 RECOMP 论文，输入模板 `"Question: {question}\n Document: {document}\n Summary: "`，硬编码 `self.model.cuda()`）。两个 `format_reference()` 逐字重复，`Doc {idx+1}(Title: {title}) {text}` 与 `PromptTemplate` 默认格式一致。

**架构推论：** "四种粒度共用一个批量接口"让流水线完全不关心压缩策略，但返回语义其实不同（压缩提示 vs 句子集合 vs 摘要），靠"都是一段字符串"这一最弱契约粘住。

**架构推论：** "按原文顺序还原 topk 句子"是抽取式压缩的关键正确性细节：按分数排序会破坏证据的因果与指代顺序，这个实现选择保留原文顺序，值得肯定。

**架构推论：** "配置字典被 pop 修改"让 `self.compress_config` 与用户传入的 `config["llmlingua_config"]` 是同一个对象，后续改动会互相影响——这是隐性别名问题。

**架构推论：** "文档序列化约定重复实现"说明 refiner 与 prompt 层之间的契约是靠惯例而非代码共享维持的；任一侧改格式都会静默破坏另一侧。

**而有一处主核明显更强：**「压缩/裁剪要有统计与验证」。 PostgreSQL 的 `VACUUM` / `VACUUM FULL` 会重写表页并更新 `pg_stat_all_tables` 的 `n_dead_tup`，`TOAST` 会把大字段压缩或外置并让 planner 知道真实大小；FlashRAG 的 refiner 只返回压缩后文本，没有"压缩率多少、丢了多少 token、哪些句子被删"的统计，也没有"压缩后是否仍包含答案"的校验——主核在存储层做了可观测的压缩管理，这一点明显更强。

对 agent 工程最直接的五条启示。其一，**压缩策略要可插拔**，agent 可按预算切换剪枝/抽取/摘要。其二，**抽取后按原文顺序还原**，别打乱证据顺序。其三，**共享的序列化约定要抽成单一函数**，refiner 与 prompt 各写一份是隐患。其四，**压缩率与信息损失要可统计**，agent 才能动态调整预算。其五，**警惕配置对象被 pop 修改**，agent 传入的配置不应被调用方就地改写。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `./flashrag/refiner/refiner.py` | `BaseRefiner` | 精炼器基类（薄配置 + 默认批量接口） |
| `./flashrag/refiner/refiner.py` | `LLMLinguaRefiner` | LLMLingua/LongLLMLingua token 级剪枝 |
| `./flashrag/refiner/refiner.py` | `SelectiveContextRefiner` | Selective Context 小模型压缩（lang 写死 en） |
| `./flashrag/refiner/refiner.py` | `ExtractiveRefiner` | 问句-句子向量内积打分 + topk 抽取 |
| `./flashrag/refiner/refiner.py` | `AbstractiveRecompRefiner` | RECOMP seq2seq 摘要式压缩 |
| `./flashrag/refiner/refiner.py` | `format_reference` | 重复两次的 `Doc {idx+1}(Title: ...) ...` 序列化 |

## 参考

- [FlashRAG 源码仓库](https://github.com/RUC-NLPIR/FlashRAG)
- [FlashRAG 精炼器源码](https://github.com/RUC-NLPIR/FlashRAG/blob/main/flashrag/refiner/refiner.py)
- [LongLLMLingua 论文](https://arxiv.org/abs/2310.05736)
- [RECOMP 论文](https://arxiv.org/abs/2310.08754)

## 与主核 / AI 的关系

精炼器的本质是"在有限预算内保留最有价值的上下文"。主核（`engine/db/`）的 TOAST 压缩、VACUUM 空间回收与 buffer pool 换页面对的是同构的资源约束问题，而且它把每次变换的统计暴露给了运维。

**其一，token 剪枝对应 TOAST 压缩与外置存储。** PostgreSQL 对超长字段先尝试压缩，再外置到 TOAST 表；LLMLingua / SelectiveContext 对超长上下文做 token 级裁剪。PG 有 `pg_column_size`、`pg_relation_size` 让"压缩后多大"可查；FlashRAG 的 refiner 只返回文本，没有 token 数统计。

**其二，句子级抽取对应索引-堆表分离。** `ExtractiveRefiner` 先用向量相似度挑句子（像索引定位），再把句子原文拼回上下文（像回堆表取行）；`PromptTemplate` 的 `Doc {idx+1}` 格式化则像投影出用户可见列。PG 用 `EXPLAIN (ANALYZE, BUFFERS)` 展示回表次数；FlashRAG 没有"哪些文档被抽中、抽中多少句"的统计。

**其三，摘要式重写对应物化视图。** `AbstractiveRecompRefiner` 把多篇文档重写成一段摘要，与 PG 的 `MATERIALIZED VIEW` 把复杂查询结果物化同构。PG 记录 `pg_matviews` 与刷新时间；FlashRAG 的摘要每次都重新生成，既不缓存也不记录。

**其四，按原文顺序还原对应 PG 的 `ORDER BY` 稳定性。** `sorted(topk_idxs)` 保证输出顺序与原文一致，与 PG 在 `ORDER BY` 并列时用额外键保证稳定排序同理——**顺序本身是语义的一部分**。

**其五，序列化约定重复对应 PG 的 catalog 单一定义源。** `format_reference()` 在两处逐字重复且与 `PromptTemplate` 的默认模板耦合，与 PG 中所有格式信息集中在 `pg_attribute` / `pg_type` 形成反差——PG 改一处定义，所有消费者自动同步。

对 agent 工程最直接的价值有五条。其一，**上下文压缩要多种策略可切换**，按预算选剪枝/抽取/摘要。其二，**抽取结果按原文顺序还原**，保持证据连贯。其三，**序列化格式用单一函数生成**，别在各组件里重复。其四，**压缩前后要有 token 数与命中率统计**，让 agent 知道省了多少、丢了什么。其五，**配置字典不要被就地 pop 修改**，传入参数应保持不可变。
