---
project: flashrag
feature: evaluator
page_type: feature
schema_version: 1
title: 评测指标与执行器
refs:
  - path: ./flashrag/evaluator/metrics.py
    symbols: [BaseMetric, F1_Score, Recall_Score, Precision_Score, ExactMatch]
  - path: ./flashrag/evaluator/evaluator.py
    symbols: [Evaluator]
---
## 一句话职责

`metrics.py`（834 行）与 `evaluator.py`（61 行）构成评测层：前者定义一组可继承的指标类，每个类有类属性 `metric_name` 与 `calculate_metric(data)`；后者负责"发现所有指标类 → 按配置实例化 → 逐条计算 → 汇总落盘"。它**不负责数据集装载、不负责流水线**——流水线只在末尾调 `self.evaluator.evaluate(dataset)`。这一层有三个设计支点：`BaseMetric` 用 `__subclasses__()` 递归发现所有指标（无需显式注册表）；指标计算一律返回 `(总体分数 dict, 每条样本分数 list)` 二元组；评测结果既汇总进 `metric_score.txt`，也通过 `item.update_evaluation_score()` 回填进每条样本的 `output["metric_score"]`。`Evaluator` 的 docstring 是「Evaluator is used to summarize the results of all metrics.」，一句话概括了它的定位——它**不实现任何指标**，只是调度与聚合。

从职责边界看，这层不装载数据、不运行流水线，也不决定哪些指标"应该"被算——它只执行配置里列出的指标名，并把结果按统一格式返回与落盘。`Evaluator` 本身只有 61 行，是一个极薄的调度器；真正的逻辑在 `metrics.py` 的 834 行里，而且每个指标类都自己决定"从 dataset 的哪个字段取数据"：文本指标读 `data.pred` 与 `data.golden_answers`，检索指标读 `data.retrieval_result`，`CountToken` 读 `data.prompt`，`GAOKAOMM_Accuracy` 还要读 `item.subject` 与 `item.question_type`。这意味着"新增一个指标"除了继承 `BaseMetric`、写 `metric_name` 与 `calculate_metric`，还隐含要求"数据集已经准备好了对应字段"。框架对此没有声明式依赖检查，只有运行期的 `try/except`——字段缺失时指标被跳过并打印错误。因此"配置里写了 6 个指标、结果文件里只有 5 行"是完全可能的，调用方必须自己比对 `result_dict` 的键与 `config["metrics"]`。这一层的另一个边界是：它不做跨样本的统一归一化（除了 `normalize_answer` 这类文本清洗），也不做置信区间或显著性检验——它是论文实验的"打分器"，不是统计分析工具。

还有一个容易被忽略的细节：`Evaluator` 里的 `self.metrics` 是小写化后的列表，但 `evaluate()` 把每个分数回填到样本时用的是这个小写名作键 （`item.update_evaluation_score(metric, metric_score)`），而各指标 `calculate_metric` 返回的字典键却未必同名——例如 `Retrieve_Recall` 返回的是 `retrieval_recall_top5` 而不是 `retrieval_recall`，`CountToken` 返回 `avg_input_tokens` 而不是 `input_tokens`。因此 `metric_score.txt` 里的键与 `output["metric_score"]` 里的键并不总是一一对应，后者是"按配置名索引"、前者是"按指标自己命名的结果键索引"。这种命名错位对只看汇总文件的用户没有影响，但对想从 `intermediate_data.json` 里按同一个名字取数并交叉验证的脚本来说是个陷阱。最后，`save_data()` 直接调 `dataset.save()`，因此落盘路径会经过 `Item.to_dict()` 的图片清理与 numpy 转换——这是评测层与数据集层之间唯一的隐式耦合。

## 机制是什么

评测机制可以拆成"发现—实例化—计算—落盘"四步。

**发现**：`Evaluator._collect_metrics()` 内嵌一个 `find_descendants(base_class, subclasses=None)`，用 `base_class.__subclasses__()` 取直接子类，对每个新子类递归调用自己，最后返回 `subclasses` 集合。然后 `for cls in find_descendants(BaseMetric): avaliable_metrics[cls.metric_name] = cls`。**注意变量拼写 `avaliable`（少了一个 `l`）是源码原样**，docstring 是「Collect all classes based on ```BaseMetric```.」——用了三个反引号。这个机制意味着只要 import 了定义新指标类的模块，它就会自动进入可用清单；但反过来，**如果模块没被 import，类就不会出现在 `__subclasses__()` 里**。文件顶部 `from flashrag.evaluator.metrics import BaseMetric` 导入了整个 metrics 模块，所以该文件里的所有指标类（含文件末尾的 `GAOKAOMM_Accuracy`）都已被注册。

**实例化**：构造时 `self.metrics = [metric.lower() for metric in self.config["metrics"]]`（配置里的名字统一转小写），然后对每个名字：`if metric in self.avaliable_metrics: self.metric_class[metric] = self.avaliable_metrics[metric](self.config)`，否则 `print(f"{metric} has not been implemented!")` 后 `raise NotImplementedError`。**注意默认配置 `metrics: ["em", "f1", "acc", "precision", "recall", "input_tokens"]` 全部是小写**，与 `metric_name` 严格对应；若用户写 `"EM"` 会被 `.lower()` 救回来。

**计算**：`evaluate(data)` 遍历 `self.metrics`，`try: metric_result, metric_scores = self.metric_class[metric].calculate_metric(data); result_dict.update(metric_result); for metric_score, item in zip(metric_scores, data): item.update_evaluation_score(metric, metric_score)`，`except Exception as e: print(f"Error in {metric}: {e}"); continue`。**这里有一个重要的健壮性取舍：单个指标抛异常不会中断整体评测**，只是打印错误并跳过——这对"一个指标的数据集字段没准备好"的场景很实用，但也意味着评测结果可能悄悄少了几列。之后按 `save_metric_flag` / `save_data_flag` 决定是否落盘。

**落盘**：`save_metric_score(result_dict, file_name="metric_score.txt")` 把每个 `{k: v}` 写成 `f"{k}: {v}\n"`；`save_data(data, file_name="intermediate_data.json")` 调 `data.save(save_path)`，把带 `output["metric_score"]` 的全量样本写成 JSON 数组。

指标侧，`BaseMetric` 的 docstring 用 `r"""` 写了完整契约：「`BaseMetric` serves as the base object of all metrics. Implemented metric should inherit this class.」，`metric_name = "base"`；`calculate_metric` 的 docstring 写「Returns: (metric_score: dict, metric_score_list: list) metric_score: such as ``{'em': 0.53}``. metric_score_list: score for each sample.」。`get_dataset_answer(data)` 是另一个共享工具：遍历 `zip(data.choices, data.golden_answers)`，**若 `choices` 非空就把 `golden_answers` 里的下标映射成选项文本**——这处理了选择题数据集的"答案是选项编号"的情况。

`F1_Score`（docstring「Token-level F1 score」，`metric_name = "f1"`）把核心打分放在 `token_level_scores(prediction, ground_truths)`：先 `normalize_answer()` 归一化，然后有一段重要的"yes/no/noanswer"守卫——若 prediction 属于 `["yes","no","noanswer"]` 且与 ground truth 不同就 `continue`；ground truth 属于这三个且与 prediction 不同也 `continue`。接着按空格切 token，用 `Counter(prediction_tokens) & Counter(ground_truth_tokens)` 求交集，`num_same = sum(common.values())`；`num_same == 0` 时 `continue`，否则算 `precision = num_same / len(prediction_tokens)`、`recall = num_same / len(ground_truth_tokens)`、`f1 = 2pr/(p+r)`，并对三个键取当前最大值（`final_metric[k] = max(eval(k), final_metric[k])`）。`calculate_metric` 只取 `["f1"]`，对全部样本求均值。`Recall_Score` 与 `Precision_Score` 继承 `F1_Score`，只覆盖 `calculate_metric` 取 `["recall"]` / `["precision"]`——**这是继承复用的典型例子，三种指标共一套 token 对齐逻辑**。

`ExactMatch`（docstring 跨三行说明「Exact match measure whether the predicted answer is completely consistent with the standard answer.」，`metric_name = "em"`）有数据集特判：`self.is_regex = self.dataset_name == "curatedtrec"`——**只有 curatedtrec 数据集把标准答案当正则**。非正则时 `normalize_answer(golden_answer) == normalized_prediction` 就得 1 分；正则时 `re.compile(golden_answer, re.IGNORECASE)` 后 `re.fullmatch`。`calculate_metric` 对 `em_score_list` 求均值。

## 怎么实现的

`normalize_answer()` 在 `flashrag/evaluator/utils.py`（13 行）里，是所有文本指标的共享前置：四个内层函数 `remove_articles`（`re.sub(r"\b(a|an|the)\b", " ", text)`）、`white_space_fix`（`" ".join(text.split())`）、`remove_punc`（遍历 `string.punctuation` 过滤）、`lower`，最后 `return white_space_fix(remove_articles(remove_punc(lower(s))))`。**注意执行顺序是 lower → 去标点 → 去冠词 → 修空白**，冠词被替换成空格后才做空白规整，这是正确的顺序。

指标文件后半段（174–834 行）展示了这个框架如何容纳完全不同的评测范式。

**子串与准确率族**：`Sub_ExactMatch`（`metric_name = "acc"`，docstring「Sub-Exact match measure whether the predicted answer contains the standard answer.」）用 `calculate_sub_em`，正则模式用 `re.search` 而不是 `fullmatch`；它还处理空答案：`if not golden_answer: if not normalized_prediction: score = 1.0`。`GAOKAOMM_Accuracy`（`metric_name = 'gaokao_acc'`）读 `item.subject` 与 `item.question_type`，单选题 `pred == golden_answer` 才满分；多选题若 `pred` 是正确答案的**子集**且非空给 0.5 分，源码注释写得非常清楚：「Partial credit is for a correct subset of the answer, whose letters need not be adjacent in the answer. An empty prediction (nothing could be parsed) is a subset of every answer, but it must score 0.」——最后按 `subject` 分组求均值并附 `avg_score`。

**检索指标族**：`Retrieval_Recall` / `Retrieval_Precision`（docstring 都说「we measure if any of the passage contain the answer string」）取 `data.retrieval_result` 的前 `topk` 篇，把答案字符串归一化后在文档文本里做子串匹配。源码注释「An empty reference is a substring of every document, so it only matches an empty document (as in Sub_ExactMatch).」对应 `if not normalized_golden_answer: if not normalized_doc: hit_list.append(True)` 的守卫——**空答案不能无条件命中所有文档**。Recall 是"任一篇命中则为 1"，Precision 是"命中篇数 / topk"。更严格的是 `_DocumentLevelRetrievalMetric`（docstring「Shared document-ID based retrieval metric behavior.」）这一套：它要求 `metric_setting["golden_document_id_field"]`（默认 `"golden_doc_ids"`）和 `document_id_field`（默认先找 `doc_id`、再找 `id`），`topk <= 0` 直接 `raise ValueError("retrieval_recall_topk must be greater than 0")`；`_normalize_document_id` 对空 id 抛 `ValueError(f"`{field_name}` contains an empty document ID")`；`_get_retrieved_document_ids` 按 id 去重（`seen_document_ids`）并在达到 `topk` 时 `break`；`calculate_metric` 对空 dataset 抛 `ValueError("Document-level retrieval metrics require at least one sample")`，并把每样本异常包装成 `raise type(exc)(f"Sample {index}: {exc}") from exc`，带上样本下标。其上四个子类各实现 `_calculate_sample_score`：`DocumentRetrievalRecall` 用命中数 / golden 数，`DocumentRetrievalPrecision` 用命中数 / topk，`DocumentRetrievalF1` 用调和平均（分母为 0 则 0），`DocumentRetrievalMAP` 按 rank 累加 `hit_count / rank` 再除以 `min(len(golden), topk)`。**这套类用严格校验换掉了"字符串子串"的粗糙**，是文件里最工程化的一段。

**生成质量族**：`Rouge_Score`（`metric_name = "rouge_score"`，类属性 `cached_scores = {}`）用 `from rouge import Rouge`，`calculate_rouge` 用 `(pred, tuple(golden_answers))` 做缓存键，注释「The rouge package raises on empty text, so score an empty prediction or answer as 0.」对应空文本分支返回全 0 字典，最后对 rouge-1/2/l 各取 max。`ZH_Rouge_Score` 是中文版：`from rouge_chinese import Rouge`，`import jieba`，先 `pred = ' '.join(jieba.cut(pred))` 与 `answer = ' '.join(jieba.cut(answer))` 再喂给 scorer——**中文必须分词才能用 rouge**，这是与英文版的唯一实质差别。`BLEU` 用自带的 `Tokenizer13a` 与 `compute_bleu`，读 `bleu_max_order`（默认 4）与 `bleu_smooth`（默认 False），先算语料级 `total_bleu`，再逐样本算 `score_list`。`LLMJudge` 是最"重"的指标：`JUDGE_PROMPT` 要求模型给 0–10 的 `Total rating`，`extract_judge_score(answer, split_str="Total rating:")` 用 `re.findall(r"\d+(?:\.\d+)?", rating)` 抓第一个数字，`except` 时打印异常并返回 0；生成用 `transformers.pipeline("text2text-generation", model=model_path, device=0)`，`max_new_tokens=100, batch_size=8`，最后 `metric_score_list = [score / 10 for score in ...]` 归一化到 0–1。

**成本族**：`CountToken`（`metric_name = "input_tokens"`）按 `metric_setting["tokenizer_name"]` 选 tokenizer：名字在 `OPENAI_MODEL_DICT` 里或为 `None` 时用 `tiktoken.encoding_for_model`（默认 `"gpt-4"`），否则 `AutoTokenizer.from_pretrained`；`calculate_metric` 读 `data.prompt`，HF 用 `tokenizer.tokenize`、OpenAI 用 `tokenizer.encode`，返回 `{"avg_input_tokens": avg_tokens}` 与每条的 token 数列表。**这是唯一一个"指标越高不代表越好"的度量**，它衡量的是成本而非质量。

## 关键取舍

**源码事实：** `flashrag/evaluator/metrics.py`（834 行）`BaseMetric` docstring「`BaseMetric` serves as the base object of all metrics. Implemented metric should inherit this class.」，`metric_name = "base"`，`calculate_metric` docstring 约定返回 `(metric_score: dict, metric_score_list: list)`，`get_dataset_answer` 在 `choices` 非空时把下标映射为选项文本；`F1_Score` docstring「Token-level F1 score」，`token_level_scores` 里 yes/no/noanswer 守卫、`Counter & Counter`、`num_same == 0` 跳过、`final_metric[k] = max(eval(k), final_metric[k])`；`Recall_Score` / `Precision_Score` 继承 `F1_Score` 只覆盖 `calculate_metric`；`ExactMatch` 的 `self.is_regex = self.dataset_name == "curatedtrec"`；`_DocumentLevelRetrievalMetric` 的 `topk <= 0` 抛错、`Sample {index}: {exc}` 包装、按 id 去重；`ZH_Rouge_Score` 用 `jieba.cut` 后再 rouge；`LLMJudge.JUDGE_PROMPT` 要求 0–10 rating、`extract_judge_score` 失败返回 0；`CountToken` 返回 `avg_input_tokens`。`flashrag/evaluator/evaluator.py`（61 行）`Evaluator` docstring「Evaluator is used to summarize the results of all metrics.」，`find_descendants` 用 `__subclasses__()` 递归，变量名拼作 `avaliable_metrics`，`self.metrics = [metric.lower() for metric in config["metrics"]]`，`evaluate` 中单指标异常 `print(f"Error in {metric}: {e}"); continue`，`save_metric_score` 写 `metric_score.txt`，`save_data` 调 `data.save()`。

**架构推论：** "用 `__subclasses__()` 自动发现指标"省去了注册表维护，但依赖 import 副作用——若某个指标模块没被 import，它就静默缺席。

**架构推论：** "单指标异常只打印并继续"让评测在字段缺失时仍能跑完，但结果是"部分指标缺失的 dict"，调用方若不比对 `config["metrics"]` 与结果键就会误判为完整评测。

**架构推论：** "字符串子串检索指标 vs 文档 ID 检索指标"是两套成熟度差异明显的体系：前者粗糙（答案出现在任意文档里就算命中），后者有字段校验、去重、topk 边界与样本级错误定位。

**架构推论：** "中文 rouge 要 jieba 分词"说明指标的正确性依赖语言管线；`CountToken` 里 OpenAI/HF tokenizer 的二选一也是同类隐含依赖。

**而有一处主核明显更强：**「观测值的来源、时机与口径要可追溯」。 PostgreSQL 的 `pg_stat_statements` 记录每条 SQL 的调用次数、总耗时、共享缓冲区命中，`pg_stat_user_tables` 记录 `seq_scan`/`idx_scan`/`n_tup_ins`，且统计有明确的重置点（`pg_stat_reset`）；FlashRAG 的评测只产出一个 `metric_score.txt` 的最终数字，没有"这条 f1 是哪条预测、哪个答案归一化后算出来的"的中间记录（虽然 `intermediate_data.json` 存了每样本分数，但没有计算步骤与归一化前后文本）。主核在统计口径与可追溯性上明显更强。

对 agent 工程最直接的五条启示。其一，**指标要有统一返回契约**（总体 dict + 每样本 list），便于回填与汇总。其二，**自动发现要配合显式清单校验**，别让漏 import 变成静默缺席。其三，**单指标失败要留痕**，不能只是 print 后跳过。其四，**检索评测优先用文档 ID 而非字符串子串**，并做严格字段校验。其五，**成本也是一类指标**，agent 要同时看质量与 token 开销。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `./flashrag/evaluator/metrics.py` | `BaseMetric` | 指标基类（metric_name + 返回二元组契约） |
| `./flashrag/evaluator/metrics.py` | `F1_Score` | token 级 P/R/F1，继承出 Recall/Precision |
| `./flashrag/evaluator/metrics.py` | `Recall_Score` / `Precision_Score` | 复用 F1 打分，只取对应字段 |
| `./flashrag/evaluator/metrics.py` | `ExactMatch` | 精确匹配，curatedtrec 用正则 |
| `./flashrag/evaluator/metrics.py` | `_DocumentLevelRetrievalMetric` | 文档 ID 级严格校验与去重 |
| `./flashrag/evaluator/evaluator.py` | `Evaluator` | 子类递归发现 + 逐指标计算 + 落盘 |

## 参考

- [FlashRAG 源码仓库](https://github.com/RUC-NLPIR/FlashRAG)
- [FlashRAG 评测源码](https://github.com/RUC-NLPIR/FlashRAG/blob/main/flashrag/evaluator/metrics.py)
- [RAG 评测综述（arXiv:2307.03109）](https://arxiv.org/abs/2307.03109)
- [PostgreSQL 统计视图文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

评测层的本质问题是"如何把一个复杂系统的输出压缩成可信的数字"。主核（`engine/db/`）的统计视图与 `EXPLAIN ANALYZE` 面对的同样是"如何从运行时收集可信观测量"的问题，而且它把口径、时机与来源都纳入了体系。

**其一，`__subclasses__()` 发现对应 PG 的扩展注册。** 指标类通过继承自动进入可用清单，与 PG 扩展通过 `CREATE EXTENSION` 注册进 `pg_extension` 同构；但 PG 的扩展有版本、模式与依赖记录（`pg_depend`），FlashRAG 的类发现只有 `metric_name` 一个字符串。

**其二，单指标异常 continue 对应 PG 的统计采样容错。** PG 的统计收集器在某个后端崩溃时不会污染其他会话的统计；FlashRAG 的 `try/except` 同样隔离单指标失败——但 PG 会记日志，FlashRAG 只 `print`。

**其三，每样本分数回填对应 PG 的逐元组统计。** `item.update_evaluation_score(metric, metric_score)` 把分数挂到 `output["metric_score"]`，与 PG 在 `pg_stat_all_tables` 中按表累积统计同构；PG 有明确的统计重置点，FlashRAG 的回填会随 `Dataset.save()` 永久落盘。

**其四，字符串子串 vs 文档 ID 指标对应 PG 的模糊匹配 vs 精确键。** 粗糙的 `normalized_golden_answer in normalized_doc` 相当于 `LIKE '%x%'`，而 `_DocumentLevelRetrievalMetric` 的 id 集合交并相当于主键集合运算——**PG 在这两者之间提供了 `tsvector` 全文检索作为中间层**，FlashRAG 没有等价物。

**其五，`CountToken` 对应 PG 的 `EXPLAIN (ANALYZE, BUFFERS)`。** 两者都把"成本"作为一等观测量：一个统计 token 数，一个统计缓冲区命中与耗时。PG 的成本估算有明确单位（cost units），FlashRAG 的 token 数依赖具体 tokenizer，跨模型不可直接比较。

对 agent 工程最直接的价值有五条。其一，**指标要有统一契约与自动发现**，但配合显式清单校验。其二，**失败指标要留痕**，不能静默跳过。其三，**质量与成本分开度量**，agent 优化时两者都要看。其四，**检索评测用 ID 级严格口径**，别满足于"答案字符串出现在文本里"。其五，**统计要有口径说明**，跨 tokenizer / 跨数据集的数字不可直接比较。
