---
project: deepspeed
feature: autotuning
title: 自动调优
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/autotuning/autotuner.py
    symbols: [Autotuner, run_tuning_micro_batch_sizes, run_ds_config, write_optimal_config, run_after_tuning]
  - path: deepspeed/autotuning/config.py
    symbols: [DeepSpeedAutotuningConfig, get_model_info_config]
---
## 一句话职责

替用户找出「在这台机器上跑这个模型，最快的配置是什么」——用模型信息、系统信息与实测吞吐来搜。

## 机制是什么

**这是本组最贴近「自动化工程」的一个机制**——**它解决的问题是「调参本身很耗时」**。

**要调的参数有几十个**：**ZeRO 阶段、micro-batch 大小、offload 开关、bucket 大小、梯度累积步数……**。**手动调参要跑几十次实验，每次几小时**。

**DeepSpeed 的自动调优流程**：

1. **获取模型信息**（**参数量、层数、是否 MoE、激活值大小**）；
2. **获取系统信息**（**GPU 型号与显存、CPU 内存、节点数**）；
3. **算出理论可行域**（**「最大 micro-batch 是多少」**）；
4. **跑若干候选配置，实测吞吐**；
5. **选吞吐最高的那个**；
6. **写出最优配置**。

**第二个要点是「用二分查找找 OOM 边界」**——**这是本组最精巧的一个技巧**。

**为什么用二分？** **因为「micro-batch 越大越快，但超过某个点就 OOM」**。**如果线性地从小到大试，**要试很多次；**二分查找只需 log₂(N) 次**。

**第三个要点是「先算理论上限，再在可行域内搜」**——**不要一开始就试明显会 OOM 的配置**。

## 怎么实现的

**`Autotuner` 的 docstring 把整个机制讲清楚了**：

```python
class Autotuner:
    """The DeepSpeed Autotuner automatically discovers the optimal DeepSpeed configuration
    that delivers good training speed. The Autotuner uses model information, system information,
    and heuristics to efficiently tune system knobs that affect compute and memory efficiencies,
    such as ZeRO optimization stages, micro-batch sizes, and many other ZeRO optimization
    configurations. It not only reduces the time and resources user spend on tuning, but also can
    discover configurations better than hand-tuned methods.
    Autotuning with DeepSpeed requires no code change from DeepSpeed users. Please refer to the
    README for usage details.
    """
```

**「用模型信息、系统信息与启发式来高效调参」**——**三个信息来源**。

**「也能发现比手工调优更好的配置」**——**这说明自动调优的价值不只是省时间**。

**「不需要改任何代码」**——**与模块注入一样，**零侵入**。

**构造函数的初始化流程很清晰**：

```python
self.user_config = self._get_user_config(args.user_args)
assert self.user_config is not None, "DeepSpeed configuration is not provided"

self.autotuning_config = DeepSpeedAutotuningConfig(self.user_config)
if self.user_config[AUTOTUNING]:
    if AUTOTUNING_EXPS_DIR in self.user_config[AUTOTUNING].keys():
        del self.user_config[AUTOTUNING][AUTOTUNING_EXPS_DIR]
    if AUTOTUNING_RESULTS_DIR in self.user_config[AUTOTUNING].keys():
        del self.user_config[AUTOTUNING][AUTOTUNING_RESULTS_DIR]
```

**「先把用户配置里的『实验目录』『结果目录』删掉」**——**因为这些是调优过程自己用的，不该传给真正的训练**。**「调优的配置与训练的配置不是同一份」**。

**「`assert tabulate is not None, "Missing required package 'tabulate', please install with 'pip install deepspeed[autotuning]'."`」**——**缺失可选依赖时给出明确的安装命令**（**与 Triton 的「错误消息给出可操作补救」是同一纪律**）。

**「`if self.autotuning_config.overwrite and os.path.exists(self.exps_dir): shutil.rmtree(...)`」**——**「overwrite 开关 + 删旧目录」**。

**关键注释揭示了核心算法**：

```
# get resource requirement for each autotuning experiment
# each zero stage uses a different template configuration file
# fill the template with the expr config
# if the config does not use offloading, remove the offloading section
# model info profile run with DEFAULT_MIN_MEM_CONFIG
# calculate max micro batch size using gpu memory, model instantiation memory and activa...
# calculated_max_micro_batch_size = (memory_per_gpu - instantiation_memory) // activatio...
```

**「每个 ZeRO 阶段用不同的模板配置文件」**——**「配置模板 + 参数填充」的组合方式**。

**「如果配置不用 offload，就移除 offloading 段」**——**「生成的配置要自洽」**。

**「用 `DEFAULT_MIN_MEM_CONFIG` 跑模型信息 profile」**——**「先用最小的内存配置跑一次，测出模型实例化占多少显存」**。

**「`calculated_max_micro_batch_size = (memory_per_gpu - instantiation_memory) // activation...`」**——**理论上限的公式**：

**最大 micro-batch = (每卡显存 - 模型常驻显存) / 每样本激活值显存**。

**「二分查找」的注释更精彩**：

```
# search for the min micro batch size
# search for the max micro batch size
# binary search until low is the smallest micro batch size that OOMs.
# if gas is the same as min_gas, do not add mbs to the tuning list
```

**「二分直到 `low` 是那个会 OOM 的最小 micro-batch」**——**注意它找的是「会 OOM 的那个」**，**然后在此之下选。

**「如果 gas 与 min_gas 相同，就不把 mbs 加进待调列表」**——**「梯度累积步数没得选时，就别把它当候选」**。**「候选列表要根据可行性剪枝」**。

**主要方法**：

- **`run_tuning_micro_batch_sizes`**：**对每个候选的 micro-batch 大小跑一次实验**；
- **`run_ds_config`**：**跑一个具体配置并测吞吐**；
- **`write_optimal_config`**：**把最优配置写出来**；
- **`run_after_tuning`**：**调优结束后用最优配置正式训练**；
- **`_get_user_config`**：**解析用户的命令行参数**；
- **`num_tuning_micro_batch_sizes`**：**要试多少个 micro-batch**；
- **`get_gas_from_user_config`**：**从用户配置推梯度累积步数**；
- **`model_info_profile_run`**：**跑一次模型信息 profile**；
- **`print_tuning_results`**：**打印调优结果**。

**`DeepSpeedAutotuningConfig`（在 `autotuning/config.py`）是「调优自身的配置」**——**它与训练配置是分开的**。

**`get_model_info_config` / `get_default_model_info_config`**：**模型信息 profile 的配置**。

## 关键取舍

**源码事实：** `deepspeed/autotuning/autotuner.py`（1117 行）定义 `class Autotuner`，docstring 写「automatically discovers the optimal DeepSpeed configuration that delivers good training speed…uses model information, system information, and heuristics to efficiently tune system knobs that affect compute and memory efficiencies, such as ZeRO optimization stages, micro-batch sizes…can discover configurations better than hand-tuned methods…requires no code change from DeepSpeed users」；构造时 `assert tabulate is not None, "Missing required package 'tabulate', please install with 'pip install deepspeed[autotuning]'."`、`self.user_config = self._get_user_config(args.user_args)`、`self.autotuning_config = DeepSpeedAutotuningConfig(self.user_config)` 并删除 `AUTOTUNING_EXPS_DIR` / `AUTOTUNING_RESULTS_DIR`；注释含「each zero stage uses a different template configuration file」「fill the template with the expr config」「if the config does not use offloading, remove the offloading section」「model info profile run with DEFAULT_MIN_MEM_CONFIG」「calculate max micro batch size using gpu memory, model instantiation memory and activation」「calculated_max_micro_batch_size = (memory_per_gpu - instantiation_memory) // activatio…」「search for the min micro batch size」「binary search until low is the smallest micro batch size that OOMs.」「if gas is the same as min_gas, do not add mbs to the tuning list」；方法含 `run_tuning_micro_batch_sizes` / `run_ds_config` / `write_optimal_config` / `run_after_tuning` / `model_info_profile_run` / `num_tuning_micro_batch_sizes` / `get_gas_from_user_config` / `print_tuning_results`。

**源码事实：** `deepspeed/autotuning/config.py`（98 行）定义 `class DeepSpeedAutotuningConfig` 与函数 `get_model_info_config` / `get_default_model_info_config`。

**架构推论：** 「先算理论上限，再二分找 OOM 边界」是**「用模型算出的可行域指导搜索」**。**这比「盲目网格搜索」高效一个量级**。**这与主核的「优化器先用统计信息估成本，再决定访问路径」是同一思想**——**「先估算，再精确」**。

**架构推论：** 「二分查找 OOM 边界」是**「在单调条件下用对数复杂度找阈值」**的典范。**显存对 micro-batch 是单调的**（**越大越占**），**所以可以二分**。**这个思想在 agent 里也适用**——**「上下文长度能开多大」也是单调的，可以二分**。

**架构推论：** 「每个 ZeRO 阶段一个模板 + 参数填充」是**「配置组合的生成方式」**。**模板保证「生成的配置一定自洽」，填充保证「覆盖搜索空间」**。**这与主核的「`ALTER TABLE` 的模板化」是同一思路**。

**架构推论：** 「候选列表要按可行性剪枝」是**「搜索空间要先剪枝再搜」**。**把「没得选的参数」从候选里去掉，**搜索维度就少了一个**。

**架构推论：** 「缺失可选依赖要给出安装命令」是**「错误消息给出可操作补救」**的又一次体现。**这与 Triton 的共享内存错误消息是同一水平**。

**而有一处主核明显更强：「搜索结果要能解释为什么选它」。** **DeepSpeed 的 `print_tuning_results` 给出各候选的吞吐，**但没有「为什么这个组合更优」的分析**；**PG 的 `EXPLAIN` 能给出「为什么这个计划更便宜」的逐项代价**。

对 agent 工程最直接的价值有五条。其一，**「先算理论上限，再精确搜索」**：agent 的资源调优要先算账再试。其二，**「单调条件下用二分找阈值」**：agent 的上下文长度上限可以用二分快速确定。其三，**「配置模板 + 参数填充保证自洽」**：agent 的配置生成要走模板。其四，**「搜索空间先剪枝」**：agent 的参数搜索要去掉没得选的项。其五，**「搜索结果要能解释」**：agent 的自动选型要能给出理由。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/autotuning/autotuner.py` | `Autotuner` | 自动调优器（模型信息 + 系统信息 + 启发式） |
| `deepspeed/autotuning/autotuner.py` | `Autotuner._get_user_config` | 解析用户命令行参数 |
| `deepspeed/autotuning/autotuner.py` | `model_info_profile_run` | 用最小内存配置测模型常驻显存 |
| `deepspeed/autotuning/autotuner.py` | `num_tuning_micro_batch_sizes` / `get_gas_from_user_config` | 候选列表与可行性剪枝 |
| `deepspeed/autotuning/autotuner.py` | `run_tuning_micro_batch_sizes` | 逐个候选跑实验 |
| `deepspeed/autotuning/autotuner.py` | `run_ds_config` | 跑一个配置并测吞吐 |
| `deepspeed/autotuning/autotuner.py` | `write_optimal_config` | 写出最优配置 |
| `deepspeed/autotuning/autotuner.py` | `run_after_tuning` | 用最优配置正式训练 |
| `deepspeed/autotuning/autotuner.py` | `print_tuning_results` | 打印调优结果 |
| `deepspeed/autotuning/config.py` | `DeepSpeedAutotuningConfig` / `get_model_info_config` | 调优自身的配置 |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 源码：deepspeed/autotuning/autotuner.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/autotuning/autotuner.py)
- [DeepSpeed 文档：自动调优](https://www.deepspeed.ai/docs/config-json/#autotuning)
- [PostgreSQL `EXPLAIN` 文档](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系

DeepSpeed 的自动调优与主核（多模态数据库内核）在「**参数组合太多，手工试不完**」这个问题上同构——**而 PG 在这个问题上给出了更成熟的答案**。

**「先算理论上限，再二分找 OOM 边界」在主核里有极其精确的对应：PostgreSQL 的 `work_mem` 与排序溢出的代价估算。** **PG 在决定「排序要不要溢写磁盘」时**，**会估算内存能装下多少行**（**基于 `work_mem` 与行宽**），**如果装不下就选溢写**。

**这个对照揭示了一个共同点**：**「先用估算缩小范围，再做精确判断」**。**PG 的 `cost_sort` 是估算，DeepSpeed 的 `calculated_max_micro_batch_size` 也是估算**——**两者都是为了避免「试错」**。

**「二分查找单调阈值」在主核里有精确对应：PostgreSQL 的索引页分裂点与 `fillfactor`。** **B-tree 页在填充率低于 `fillfactor` 时会分裂**——**「填充率 vs 页分裂」是单调的**，**所以「这个页什么时候会分裂」可以用二分定位**。

**更贴近的对照是「PG 的 `VACUUM` 的 `freeze_min_age`」**——**它找的是「多老的事务需要冻结」，**也是一个单调阈值**。

**「候选列表要按可行性剪枝」在主核里有教科书级对应：PostgreSQL 的 `enable_*` GUC 与代价估算。** **PG 的规划器会排除掉「估算代价明显更高」的路径**——**「先把不可能赢的路径剔掉」**。

**「每个 ZeRO 阶段一个模板 + 参数填充」在主核里有非常有意思的对照：PostgreSQL 的 `CREATE TABLE` 的存储参数。** **PG 的 `WITH (fillfactor=90, autovacuum_enabled=false)` 是一组「模板化的存储参数」**——**模板保证参数组合是合法的**。

**而 DeepSpeed 的模板机制更进一步**：**「ZeRO 阶段不同，配置结构本身就不同」**（**Stage 1/2/3 有不同的字段**）——**「用不同的模板而不是同一套字段的空值」**。

**这给 agent 的启示是直接的**：**agent 的配置模板要按「能力组合」区分，而不是用一个大 schema 加一堆可选字段**。

**「缺失可选依赖要给出安装命令」在主核里有精确对应：PostgreSQL 的扩展缺失。** **PG 遇到 `CREATE EXTENSION` 但扩展没装时，**报错信息里包含扩展包的名称**——**用户能立刻知道要装什么**。

**「搜索结果要能解释」这个差距值得说清楚**。**PG 的 `EXPLAIN` 能给出「为什么这个计划更便宜」的逐项代价**（**`rows=1000 width=64 cost=1234.56`**，**再加上 `Buffers: shared hit=12`**，**能看出 I/O 了多少页**）。**DeepSpeed 的 `print_tuning_results` 给出各候选的吞吐数字，**但没有「为什么这个组合更优」的分析**。

**这对 agent 系统的启示非常具体**：**agent 若做自动选型**（**选模型、选并行度、选缓存大小**），**不能只给「我选了这个」，要给出「因为它的吞吐是 X 而其他是 Y，以及瓶颈在 IO 而非算力」**。

**「不只给计划，还要给代价」是主核值得推广到 agent 的能力**。

**而有一处主核明显更强：「自动调优要能增量进行」。** **PG 的 `auto_explain` 与 `pg_stat_statements` 让优化是持续的**——**每次查询都在为下一次优化积累数据**；**DeepSpeed 的自动调优是一次性的**（**跑完写一个配置文件**）。

**这提示了 agent 的一个机会**：**agent 的运行数据（哪个工具慢、哪段上下文最长、哪次调用失败）**如果被持续积累，**就能支撑持续的自动优化**——**而不只是启动时的一次性调参**。

对 agent 工程最直接的价值有五条。其一，**「先算理论上限，再精确搜索」**：agent 的资源调优要先算账再试。其二，**「单调条件下用二分找阈值」**：agent 的上下文长度上限可以用二分快速确定。其三，**「配置模板按能力组合区分」**：agent 的配置模板不要用一个大 schema 加可选字段。其四，**「搜索结果要能解释」**：agent 的自动选型要给出理由与瓶颈判断。其五，**「调优数据要持续积累」**：agent 的运行数据要能支撑持续优化而非一次性调参。
