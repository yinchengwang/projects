---
project: pyserini
feature: evaluation
page_type: feature
schema_version: 1
title: TREC 与 MS MARCO 评测
refs:
  - path: pyserini/eval/trec_eval.py
    symbols: [trec_eval, get_qrels_file, judged_result, cmd_prefix]
  - path: pyserini/eval/msmarco_passage_eval_raw.py
    symbols: [compute_metrics, MRR, quality_checks_qids, MaxMRRRank]
---
## 一句话职责

评测层把检索器输出的 run 交给外部 `trec_eval` 二进制或 MS MARCO 官方 MRR@10 脚本，再把结果解析成 Python 数值——评测逻辑与检索逻辑完全隔离。

## 机制是什么

**`trec_eval.py` 是一个「进程包装器 + 指标补丁」。** `pyserini/eval/trec_eval.py` 顶部有一段长注释解释加载顺序：JVM 默认带 `--add-modules=jdk.incubator.vector` 会告警，这里先手动 `jnius_config.add_classpath(jar_path)` 再 `import jnius`，**故意不加载 vector 模块**。`cmd_prefix = ['java', '-cp', jar_path, 'trec_eval']`，最后用 `subprocess.Popen(cmd, stdout=PIPE, stderr=PIPE, shell=platform.system()=='Windows')` 起独立 Java 进程——注释解释为什么不用 Java 的 trec_eval main 类：它显式 `System.exit`，Python 来不及清理临时文件。

**它比原版 trec_eval 多两个能力**：其一，`-remove-unjudged` 参数在 Python 里 `args.pop()` 后，用 `pd.merge(run[[0,2]], qrels[[0,2]], on=[0,2])` 只保留已判定的 (qid, docid) 对；其二，`-m judged.k1,k2` 是伪指标——源码注释写出公式 `judged@k = (# of top-k pairs that appear in qrels) / (total # of pairs in those top-k slices)`，用 `run.groupby(0).head(cutoff)` 取 top-k 再 merge 计数，结果以字符串 `f'{metric_name:22}\tall\t{judged:.4f}'` 拼进输出。

**MS MARCO 走另一条路。** `pyserini/eval/msmarco_passage_eval_raw.py` 是微软官方脚本的原始拷贝（Creation Date 06/12/2018），`MaxMRRRank = 10`，`load_reference_from_stream()` 用 `re.split(r'[\t\s]', l.strip())` 读 qrel，`load_candidate_from_stream()` 把每个 qid 的候选初始化成 `[0] * 1000` 再按 rank 填位。`compute_metrics()` 只算一个指标：`for i in range(0, MaxMRRRank)` 找第一个命中 relevant pid 就 `MRR += 1/(i+1)` 并 break，最后 `MRR = MRR / len(qids_to_relevant_passageids)`，返回 `{'MRR @10': MRR, 'QueriesRanked': ...}`。

## 怎么实现的

`trec_eval(args, query_id=None, return_per_query_results=False)` 的调用形态是 `['-c', '-m', 'ndcg_cut.10', qrels, run]`——最后两个参数位置固定：`args[-2]` 是 qrels、`args[-1]` 是 run。若 qrels 文件不存在，`args[-2] = get_qrels_file(args[-2])` 从远端元数据下载缓存。若 run 文件首行不含 `'Q0'`（说明是 MS MARCO 格式），则 `pd.read_csv` 读三列后填 `score = 1/rank`、`name = 'TEMPRUN'`，写到 `NamedTemporaryFile(delete=False)` 再替换 args[-1]。**格式探测靠首行文本，而非扩展名**。

结果解析有个已知缺陷，源码注释写得很直白："The above logic is janky... If multiple metrics are requested, they override each other and only the value for the last metric gets returned."——因为 `lines[line.split('\t')[1]] = float(line.split('\t')[2])` 用 metric 名做 key，多个指标互相覆盖；末尾有 `TODO: FIXME`。`return_per_query_results=True` 要求 args 里有 `-q`，否则 `assert` 失败；返回时 `lines["all"]` 或 `lines[query_id]`。

`msmarco_passage_eval.py`（薄壳）在调用前若 qrels 不存在也做 `get_qrels_file()` 替换，然后 `subprocess.Popen` 起 `sys.executable script_path`，打印 stdout。`quality_checks_qids()` 用 `Counter` 检出同一 qid 重复 pid 的作弊提交——**评测前先做数据合法性检查**。

## 关键取舍

**源码事实：** `pyserini/eval/trec_eval.py`（213 行）注释 —— "The Java class explicitly calls System.exit, so we wouldn't be able to do cleanup here in Python."；`cmd_prefix = ['java', '-cp', jar_path, 'trec_eval']`；judged@k 注释 —— `judged@k = (# of top-k pairs that appear in qrels) / (total # of pairs in those top-k slices)`；解析处 —— "If multiple metrics are requested, they override each other and only the value for the last metric gets returned... TODO: FIXME"。`pyserini/eval/msmarco_passage_eval_raw.py`（186 行）—— `MaxMRRRank = 10`、`MRR = MRR / len(qids_to_relevant_passageids)`。

**架构推论：** 其一，评测走独立进程避免污染主进程 JVM 状态，也让官方脚本可以原样拷贝——**可复现优于代码整洁**。其二，judged@k 这种官方 trec_eval 没有的指标在 Python 侧补丁实现，扩展成本低但正确性责任落在 Pyserini。其三，多指标覆盖是已知 bug，说明这条路径是「够用就行」的研究工具，生产使用要小心。

**而有一处主核明显更强：** 主核的 `EXPLAIN ANALYZE` 给出结构化、多字段、可机器读的执行统计；`trec_eval()` 返回的是 `float | dict`，多指标时静默丢数据，且注释承认 janky——**观测结果的表达能力差一个数量级**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pyserini/eval/trec_eval.py` | `trec_eval` | 评测主函数（外部 Java 进程） |
| `pyserini/eval/trec_eval.py` | `cmd_prefix` | trec_eval 命令前缀 |
| `pyserini/eval/trec_eval.py` | `judged_result` | judged@k 伪指标结果 |
| `pyserini/eval/msmarco_passage_eval_raw.py` | `compute_metrics` | MS MARCO MRR@10 |
| `pyserini/eval/msmarco_passage_eval_raw.py` | `quality_checks_qids` | 重复 pid 合法性检查 |

## 参考

- [Pyserini 源码：eval/trec_eval.py](https://github.com/castorini/pyserini/blob/main/pyserini/eval/trec_eval.py)
- [trec_eval 工具主页](https://trec.nist.gov/trec_eval/)
- [MS MARCO Passage Ranking 评测脚本](https://github.com/microsoft/MSMARCO-Passage-Ranking)

## 与主核 / AI 的关系

**其一，评测与被测系统隔离。** `subprocess.Popen` 起独立 Java 进程，避免 `System.exit` 杀掉 Python；主核的 `COPY` / `VACUUM FULL` 也是重任务独立路径——**评测器不能与被测者共享状态**。

**其二，结果结构要能扩展。** `trec_eval()` 多指标时互相覆盖，返回单个 float；主核的 `EXPLAIN ANALYZE` 返回结构化行集——**观测数据要用结构承载，别塞进一个标量**。

**其三，数据来源要固定。** qrels 从固定 commit 的 eval 仓下载，对应主核 catalog 里登记的快照——**评测基准必须版本化**。

**其四，合法性检查前置。** `quality_checks_qids()` 用 Counter 查重复 pid，类似主核导入时的约束检查——**脏数据要在计算前挡住**。

**给 agent 的五条启示**：1）**评测器独立进程**——避免评测逻辑污染被测系统；2）**指标结果结构化**——多指标别用一个返回值；3）**基准数据固定版本**——qrels/commit 写死才能复现；4）**提交前做合法性检查**——重复/缺失要早发现；5）**已知缺陷要显式标注**——`TODO: FIXME` 比静默错误好。
