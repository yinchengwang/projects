---
project: marqo
feature: add-documents-mp
title: add_documents_mp 多进程写入与设备分片
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/parallel.py
    symbols: [add_documents_mp, get_processes, get_gpu_count, get_device_ids, IndexChunk, _run_chunker]
  - path: src/marqo/neural_search/configs.py
    symbols: [get_max_processes, get_threads_per_process, get_default_neural_index_settings]
  - path: src/marqo/index.py
    symbols: [Index, add_documents]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [add_documents, create_vector_index]
  - path: src/marqo/neural_search/backend.py
    symbols: [get_index_info]
  - path: src/marqo/errors.py
    symbols: [MarqoApiError]
---

# add_documents_mp 多进程写入与设备分片

## 先讲个场景

你按官方示例打开并行开关，两万条文档被切成若干份，扔进一个进程池。你以为「并行」指的是 batch 之间并发——于是把 `batch_size` 从 50 调到 5，期待批次数变多、速度更快。结果几乎没变，日志里却冒出一堆 `process=0/1/2/3` 前缀。三个疑问随之而来：进程数到底怎么算出来的？为什么每个进程都要重新导入一遍模型、而不是共享父进程已经加载好的那份？为什么 51 条文档配 `batch_size=50` 还是一次写进去，没有拆成 50+1？

更让人困惑的是返回值的形状。串行版 `add_documents` 返回一个字典，并行版却返回列表的列表，调用方得自己按进程展开——这个差异源码里没有任何文档说明，只有读过 `parallel.py` 才知道。如果这几个问题不弄清楚，你很容易把并行开关用反：要么以为调 batch_size 能加速（不能），要么以为返回字典能直接读字段（会拿到一个列表）。

这一页把 `add_documents_mp` 这个并行包装层逐段拆开：进程数由谁决定、设备号怎么循环分配、Config 为什么必须深拷贝、加速到底来自进程还是 batch、以及失败时已经写进去的分片会怎样。

## 一句话职责

`add_documents_mp` 用 `torch.multiprocessing` 的进程池把大批文档按进程数切成分片，每片一个 `IndexChunk` 携带自己的 Config 副本、设备号和 batch 大小，子进程复用同一个 `neural_search.add_documents` 写入流程，主进程 `pool.map` 汇总每片的返回列表。加速来自进程并行（绕开 GIL），不是 batch 切分——batch 大小在这个函数里只决定每个进程内部再切几批，不改变进程数与总并发度。

## 机制是什么

### 一个开关把写入切到并行路径

入口在 `Index.add_documents`：方法签名里有 `batch_size: int = None` 和 `use_parallel: bool = False`。三条分支按优先级排：`batch_size is None` 时直接走单次的 `neural_search.add_documents`；`batch_size` 有值且 `use_parallel=True` 时走 `parallel.add_documents_mp`；否则 `batch_size <= 0` 抛 `MarqoError("Batch size can't be less than 1!")`，正常值走 `self._batch_request`。这个顺序意味着 `use_parallel=True` 但 `batch_size=None` 不会并行——`batch_size` 是进入并行路径的硬前提，因为 `IndexChunk.n_chunks` 要靠它算。

### 并行层不重写写入逻辑

`add_documents_mp` 自己不碰文档切块、向量化或 bulk 请求。它做的只有四件事：算进程数、建索引兜底、切分片并包装成 `IndexChunk`、用 `mp.Pool.map` 调度。真正的写入在 `IndexChunk.process` 里调用 `neural_search.add_documents(config=self.config, index_name=..., docs=_doc, auto_refresh=...)`。换句话说，这是"同一套写入流程跑多遍"的并行，不是另写一套并行算法。这也解释了为什么并行结果需要合并：每个子进程返回的是一份 `translate_add_doc_response` 的结果字典，`add_documents_mp` 把各进程的列表收进 `results`。

### spawn 启动方式与进程数常量

`parallel.py` 模块加载时做两件事：`mp.set_start_method('spawn', force=True)` 用 try/except 包住（重复设置会抛错，直接吞掉），以及从 `configs.py` 读出三个模块级常量——`max_processes_cpu = get_max_processes()['max_processes_cpu']`、`max_processes_gpu = get_max_processes()['max_processes_gpu']`、`max_threads_per_process = get_threads_per_process()`。`get_max_processes` 写死返回 `{'max_processes_cpu': 6, 'max_processes_gpu': 4}`。这些常量在 import 时就固定了，运行时改配置不会重算。

### 进程数：一个取小值，一个取固定值

`get_processes(device)` 分两路。`device == 'cpu'` 返回 `max(1, min(mp.cpu_count(), max_processes_cpu))`，也就是 CPU 核数与上限 6 取较小值、下限 1；`device.startswith('cuda')` 则先 `assert torch.cuda.device_count() > 0`，再直接返回 `max_processes_gpu`（4）。其他字符串一律抛 `ValueError`。这就是选题里说的"换设备并行度会变"：一台 32 核机器 CPU 写入只会开 6 个进程，切到 CUDA 变成固定 4 个——CPU 上限比 GPU 上限还高，是这套配置的真实取值。

### 设备列表：循环重复再截断

`get_device_ids(n_processes, device)` 对 CPU 返回 `['cpu'] * n_processes`；对 CUDA 先拿 `n_gpus = get_gpu_count('cuda')`（内部就是 `torch.cuda.device_count()`），再 `gpu_ids = list(range(n_gpus)) * n_processes`，拼成 `cuda:<id>` 字符串后截到 `n_processes` 项。这段代码有个反直觉的结果：进程数 4、GPU 数 2 时，`list(range(2)) * 4` 得到 `[0,1,0,1,0,1,0,1]`，截前四项是 `cuda:0, cuda:1, cuda:0, cuda:1`——两两复用同一块卡。GPU 数 1 时则四个进程全落在 `cuda:0`。

### 文档少于进程数就降进程

`add_documents_mp` 先算 `n_documents = len(docs)` 和 `n_processes = get_processes(config.indexing_device)`，然后 `if n_documents < n_processes: n_processes = max(1, n_documents)`。也就是说文档只有 2 条时不会开 6 个空进程。`np.array_split(docs, n_processes)` 把文档尽量均匀切开——与 `array_split` 的语义一致，前几片可能比后几片多一项，但不会出现空片。每个进程分到的是 `np.ndarray` 形态的文档子数组，`IndexChunk.docs` 直接存它。

### 建索引兜底只在主进程做一次

在造 chunk 之前，主进程先 `backend.get_index_info(config=config, index_name=index_name)`：拿到就继续；抛 `MarqoApiError` 且 `status_code == 404` 并且消息含 `index_not_found_exception` 时，调 `neural_search.create_vector_index` 建索引再取一次 info；其他错误直接 `raise s`。子进程里 `neural_search.add_documents` 也有同样的兜底逻辑，但既然主进程已经建好，子进程那条分支通常走不到。这层设计避免了 N 个子进程同时抢着建同一个索引。

### IndexChunk 是跨进程投递的载体

`IndexChunk.__init__` 把传入的 Config 做 `copy.deepcopy(config)`，然后存索引名、docs、`auto_refresh`、`batch_size`（存成 `n_batch`）、`process_id`，并把 `self.config.indexing_device = device` 改成这个进程分到的设备。注意深拷贝发生在改设备之前——如果不拷贝，每个 chunk 改的都是同一个 Config 对象，最后所有进程都会用最后一次写入的设备。`_run_chunker(chunker)` 只有一行 `return chunker.process()`，它是 `pool.map` 的 target：函数必须是模块级可 pickle 的，不能用 lambda 或嵌套函数。

### 每进程内部仍按 batch 串行

`IndexChunk.process` 先设 `os.environ['TOKENIZERS_PARALLELISM'] = 'false'` 关掉分词器自己的并行（避免与多进程冲突）；CPU 进程再 `torch.set_num_threads(max_threads_per_process)` 限制线程数，防止 6 个进程各自开满线程把机器打爆。然后 `np.array_split(self.docs, self.n_chunks)` 把本进程的文档再切成批次，`for` 循环逐批调 `neural_search.add_documents`。这里没有第二层并行——进程内部是严格串行的 batch 循环，只是每批打一次日志、估一次剩余时间。

## 数据结构长什么样

### 三层切分：文档 → 进程分片 → batch

第一层在 `add_documents_mp`：`np.array_split(docs, n_processes)` 把总文档切成进程数份。第二层在 `IndexChunk.__init__`：`self.n_chunks = max(1, self.n_docs // self.n_batch)`，用文档数整除 batch 大小得到批次数，下限 1。第三层在 `IndexChunk.process`：`np.array_split(self.docs, self.n_chunks)` 把进程分片再切成批次。两层 `array_split` 的语义一致——都不产生空片，前几片略大。要注意 `n_chunks = n_docs // n_batch` 是向下取整：50 条文档、batch=50 时只有 1 批；51 条时是 1 批（51÷50=1），也就是这一进程会把 51 条一次写进去，而不是拆成 50+1——`batch_size` 在这里是"估算批次数"的除数，不是硬上限。

### IndexChunk 的字段清单

一个 `IndexChunk` 实例持有：`config`（深拷贝后的 Config，已改好 `indexing_device`）、`index_name`、`docs`（文档子数组）、`auto_refresh`、`n_batch`、`n_docs`、`n_chunks`、`device`、`process_id`。`process_id` 只用于日志——进度百分比和预估剩余时间都带 `process=<id>` 前缀，让人能在交错的日志里分清是哪个进程。`_calculate_percent_done(current_step, total_steps, rounding=0)` 是静态方法，按 `current/max(1e-9, total)*100` 四舍五入。

### Config 副本与设备字段

`Config` 对象来自 `src/marqo/config.py`，携带集群 URL、集群类型判断和设备默认值。`IndexChunk` 深拷贝后覆写 `self.config.indexing_device = device`。子进程里 `neural_search.add_documents` 用 `config.indexing_device` 决定向量化在哪个设备跑（比如 `image_processor.chunk_image` 的 `device` 参数），所以这个字段必须与本进程分到的设备一致。深拷贝 + 覆写的组合让每个进程拿到"自己的"配置，互不干扰。

### 进程数怎么算：设备决定上限

`add_documents_mp` 不按 CPU 核数无脑开进程，而是看 `indexing_device`：CPU 上取 `min(cpu_count, 6)`，CUDA 上直接用固定上限 4。这个上限是为了避免进程过多压垮显存或把 CPU 切碎——它意味着同一台机器上的并行度是固定的，调 `batch_size` 不会改变进程数，也就不会提高并发上限。文档数再少也只是把进程数压到文档数下限，不会反向增加。

### 设备号怎么分：循环复用

`get_device_ids` 按进程序号对设备列表取模，进程 0/2 拿第一张卡、进程 1/3 拿第二张卡，循环往复。这不是排队——两张卡可以同时被两个进程写。好处是设备少也能开多进程，代价是同一张卡上的显存争用无人协调（没有锁或队列）。理解这一点才能明白为什么 4 进程 2 卡的配置在某些模型上会因显存不足而崩——并发度由进程数决定，但显存是每张卡独立的一份。

### 返回结果的形态

`neural_search.add_documents` 返回的是翻译过的响应字典：`took` 被改成 `processingTimeMs`，`items` 里每项删掉 `_index`、`_primary_term`、`_seq_no`、`_shards`、`_version`，加上 `index_name`。`IndexChunk.process` 把所有批次的响应收进 `results` 列表返回，`pool.map(_run_chunker, chunkers)` 再把各进程的 `results` 收成"列表的列表"。`add_documents_mp` 原样返回这个嵌套列表——它不做扁平化，调用方需要自己按进程展开。

### 启动方法的进程隔离

`mp.set_start_method('spawn', force=True)` 意味着子进程不继承父进程内存，而是重新启动 Python 解释器、pickle 传入 `IndexChunk`。这就是为什么 chunker 必须是模块级类、`_run_chunker` 必须是模块级函数：spawn 模式下它们要能被导入和序列化。`TOKENIZERS_PARALLELISM` 在子进程里设置，父进程的设置不会带过去——每个 `IndexChunk.process` 都自己设一遍。

<figure class="wiki-viz" data-viz="marqo-mp-timeline" data-kind="timeline-gantt" data-title="多个进程在时间轴上重叠，单进程内部 batch 仍串行"></figure>

## 怎么实现的

### 从 Index.add_documents 到 parallel.add_documents_mp

`Index.add_documents` 的三分支在源码里是 if/elif/else 顺序：`batch_size is None` 优先，`elif use_parallel` 次之，`else` 兜底。调用 `parallel.add_documents_mp` 时用 `from marqo import parallel` 做局部导入——这样不并行的用户不会承担 import torch.multiprocessing 的启动开销。传入参数包括 `config=self.config`、`index_name=self.index_name`、`docs=documents`、`auto_refresh=auto_refresh`、`batch_size=batch_size`。

### 进程数的两条公式

`get_processes('cpu')` 的公式 `max(1, min(mp.cpu_count(), max_processes_cpu))`：32 核机器算出 6，2 核机器算出 2，1 核机器算出 1。`get_processes('cuda')` 直接返回 `max_processes_gpu=4`，并且先 `assert torch.cuda.device_count() > 0`——没有 GPU 却传 cuda 会在 assert 处挂掉，而不是静默降级到 CPU。`get_gpu_count('cpu')` 返回 0，`get_gpu_count('cuda…')` 返回 `torch.cuda.device_count()`，其他值抛 `ValueError`。这两个函数把"设备字符串 → 进程数 → 设备列表"的链路完全放在 `parallel.py` 里。

### 设备号矩阵的生成

`get_device_ids` 的 CUDA 分支用 `list(range(n_gpus)) * n_processes` 生成重复序列再截断。这不是轮询取模，而是先铺满 n_processes 份再截——结果一样是循环复用，但写法上会在内存里生成 `n_gpus * n_processes` 个整数。对 4 进程、2 卡得到 `[0,1,0,1]`；对 4 进程、3 卡得到 `[0,1,2,0]`。CPU 分支无此问题：全部是字符串 `cpu`。

### 主进程建索引，子进程写文档

`add_documents_mp` 里 `backend.get_index_info` 的 try/except 只认一种可恢复错误：`status_code == 404` 且字符串里含 `index_not_found_exception`。命中就 `neural_search.create_vector_index`，再取一次 info；否则 `raise s` 把错误往上抛。之后才构造 chunkers。这个顺序保证子进程启动时索引已存在——虽然 `neural_search.add_documents` 里有同样的兜底，但多进程下并发建索引会出问题，所以主进程先做掉。

### chunkers 列表与 Pool.map

chunkers 是一份列表推导式：`[IndexChunk(config=config, index_name=index_name, docs=_docs, auto_refresh=auto_refresh, batch_size=batch_size, process_id=p_id, device=device_ids[p_id]) for p_id, _docs in enumerate(np.array_split(docs, n_processes))]`。`enumerate` 同时给出进程号与文档分片，设备从 `device_ids[p_id]` 取。然后 `with mp.Pool(n_processes) as pool: results = pool.map(_run_chunker, chunkers)`——`map` 阻塞直到所有 chunk 处理完，按输入顺序返回结果。`with` 语句在退出时关闭并 join 进程池。

### 子进程里的 batch 循环

`IndexChunk.process` 的核心循环：`for n_processed, _doc in enumerate(np.array_split(self.docs, self.n_chunks))`。每轮算 `percent_done = self._calculate_percent_done(n_processed + 1, self.n_chunks)`，按 `progress_display_frequency = max(1, self.n_chunks // 10)` 的间隔打日志；记录 `t_chunk_start` 与 `t_chunk_end`，用剩余批次数乘本批耗时估 `time_left`。真正写入只有一句 `neural_search.add_documents(config=self.config, index_name=self.index_name, docs=_doc, auto_refresh=self.auto_refresh)`。循环外记录 `took {end - start} sec for {n_docs} documents`。

### 线程与分词器的抑制

CPU 进程执行 `torch.set_num_threads(max_threads_per_process)`，值来自 `get_threads_per_process()`：`total_cpu = max(1, mp.cpu_count() - 2)`，再 `max(1, total_cpu // 6)`。32 核机器上每个 CPU 进程最多 5 个线程，6 个进程合计 30 线程。CUDA 进程不设这个限制——GPU 上的线程由 CUDA runtime 管。`TOKENIZERS_PARALLELISM='false'` 则对所有进程生效，避免 HuggingFace 分词器自己再起一层线程。

### 为什么加速来自进程而不是 batch

`batch_size` 决定 `n_chunks`，也就是每进程内部的串行循环次数；进程数决定有几条这样的循环在时间上重叠。一个 6 进程、每进程 10 批的配置，总执行时间约等于"单进程 10 批的时间"，而不是 60 批——前提是 CPU/GPU 资源没被占满。如果只调大 `batch_size` 不开 `use_parallel`，`Index._batch_request` 仍在主进程里串行循环，只是每次 HTTP 请求体更大，不会产生并行。

<figure class="wiki-viz" data-viz="marqo-mp-device-flow" data-kind="flow-chart" data-title="cpu 与 cuda 的进程数分叉：取核数与上限的较小值，或固定上限"></figure>

## 一次操作里数据怎么变

假设一台双卡机器、`config.indexing_device = 'cuda'`、`max_processes_gpu = 4`，用户传 100 条文档、`batch_size = 50`、`use_parallel = True`。`Index.add_documents` 走进 `add_documents_mp`。`get_processes('cuda')` 返回 4；`n_documents=100 >= 4`，进程数保持 4。`get_device_ids(4, 'cuda')` 先 `list(range(2)) * 4 = [0,1,0,1,0,1,0,1]`，截前四项得 `['cuda:0','cuda:1','cuda:0','cuda:1']`。

主进程 `get_index_info` 发现索引在，跳过建索引。`np.array_split(docs, 4)` 把 100 条切成 25/25/25/25 四片。四个 `IndexChunk` 各自深拷贝 Config、把 `indexing_device` 改成对应设备、`n_docs=25`、`n_chunks = 25 // 50 = 0 → max(1,0)=1`，也就是每进程只跑一批。

`pool.map` 把四个 chunk 投给 spawn 出的子进程。每个子进程跑 `_run_chunker → chunker.process`：设环境变量，GPU 进程不设线程数，把 25 条文档合成一批调 `neural_search.add_documents`。向量化设备取各自 Config 的 `indexing_device`——进程 0 和 2 用 `cuda:0`，进程 1 和 3 用 `cuda:1`，两张卡各被两个进程共用。每批完成后返回一个翻译过的响应字典，`results` 最终是 `[[dict0], [dict1], [dict2], [dict3]]` 这样的四元素列表。

### 并行路径与串行路径的分界点

这次执行里最关键的分界是 `Index.add_documents` 的那个判断：只有 `batch_size is not None and use_parallel` 同时成立才走 `add_documents_mp`，否则回落到主进程里的 `Index._batch_request` 串行循环。也就是说并行不是默认行为，是一个显式开关——调用方不传 `use_parallel=True`，哪怕给了 batch_size 也只是把 HTTP 请求体拆大，不会多出一个进程。开关的存在是因为并行有真实代价（spawn 启动、Config 深拷贝、结果不扁平化），不该强加给小批量调用。

### 每一步只改一处

从状态演进看，这条路径每步只改一个量：进程数由设备算出后不再变；`np.array_split` 只切文档数组、不动进程；`IndexChunk` 深拷贝只改自己的 Config 设备字段；子进程只写自己那片文档对应的索引数据；主进程只做汇总。没有任何一步会改其他进程的分片——这正是无需锁的原因：分片之间不共享可写状态。唯一的共享是集群里的索引本身，四个进程通过 HTTP 并发写同一个索引，靠集群的 bulk 接口保证写入原子性，而不是靠本地锁。

### 失败时的状态

`pool.map` 是阻塞且有序的：任何一个子进程抛异常，主进程会收到异常而不是部分结果，已写入的分片不会回滚——bulk 写入是逐进程独立的，没有跨进程的分布式事务。这意味着并行写入的失败语义比串行更弱：串行版可以在中途停下，并行版可能已经有几个分片写进去了。调用方若需要"全成功或全失败"，得自己在汇总后检查每个响应字典的 `items` 状态。

若换成 CPU 且机器 32 核：`get_processes('cpu')` 算 `min(32, 6)=6`，`get_device_ids(6,'cpu')` 全给 `cpu`；每个进程再 `torch.set_num_threads(max(1, 30 // 6)) = 5`。日志里会出现 `restricting threads to 5 for process=...`，这就是 CPU 并行度与线程限制的联动。

<figure class="wiki-viz" data-viz="marqo-mp-seq" data-kind="sequence-diagram" data-title="主进程切分、Pool.map 投递、子进程深拷贝 Config 并写入的往返"></figure>

## 关键取舍

### 进程并行而非线程并行（换隔离换启动开销）

选 `mp.Pool` 加 spawn，绕开 GIL，代价是每个进程要重新导入模块、pickle 传参、内存不共享。对小批量文档，spawn 的启动开销可能超过并行收益——源码没有"小文档自动串行"的优化，只按文档数把进程数降到文档数下限。这是明确的取舍：用进程隔离换取真正的多核并行，把启动成本留给调用方判断值不值。

### Config 深拷贝换隔离

每进程一份配置，设备字段互不干扰。代价是配置里若有大对象会被复制多份；spawn 模式下拷贝还发生在序列化那一刻。这个取舍是必要的——共享 Config 会让所有进程都拿到最后一个设备号，模型被塞到同一张卡上，反而比串行更慢。

### 设备循环复用而非排队

`get_device_ids` 让多个进程共用同一张卡，不限制单卡并发数。4 进程 2 卡意味着每卡 2 个进程同时写。这提高了利用率，但也可能在同一张卡上造成显存争用——源码没有锁或队列去协调。选择"不排队"是为了不让慢进程拖住快进程，代价是把显存管理交给调用方。

### batch_size 是除法而非上限

`n_chunks = n_docs // n_batch` 让 batch_size 只决定"分几批"，不保证每批不超过它。51 条配 batch=50 会一次写 51 条。理解这一点才能解释为什么并行版的批次数有时比预期少——它不是批大小硬约束，而是分片粒度的提示。

### 建索引在主进程做一次

避免 N 个进程撞建同一索引。代价是 `add_documents_mp` 里有一段与 `neural_search.add_documents` 重复的兜底代码——两处都要维护 404 判断逻辑。把建索引收敛到主进程，牺牲一点代码复用换取"不发生 N 次并发建索引"的确定性。

### 结果不扁平化

`pool.map` 返回列表的列表，`add_documents_mp` 原样交出。调用方要自己决定怎么合并各进程的状态——这给了灵活性，也意味着"一次 add_documents 调用"在并行模式下不再返回单一字典。并行版把聚合责任外推，换取对各进程结果的最大控制权。

## 边界与常见误解

1. **`use_parallel=True` 但 `batch_size=None` 不会并行**。`Index.add_documents` 第一分支先判 `batch_size is None`，直接走串行。必须显式传 `batch_size` 才进并行路径。

2. **CPU 上限是 6，GPU 上限是 4**。`get_max_processes` 写死这两个值。一台 32 核机器 CPU 写入只用 6 进程，切到 CUDA 反而变成 4——"换设备并行度会变"是真实的，且方向可能与直觉相反。

3. **4 进程 2 卡 = 两两复用**。`get_device_ids` 的循环截断会让 `cuda:0` 和 `cuda:1` 各被两个进程使用。这不是轮询调度器，只是字符串列表生成。

4. **CUDA 没卡时 assert 失败**。`get_processes('cuda')` 先断言 `torch.cuda.device_count() > 0`，不会自动退回 CPU。传 `'cuda:0'` 这类带编号的字符串也走同一分支。

5. **batch_size 不保证每批大小**。`n_chunks = n_docs // n_batch` 向下取整；51 条配 50 的 batch 只分 1 批，全部 51 条一起写。下限 1 保证不会零批。

6. **CPU 进程会限制 torch 线程数**。`get_threads_per_process()` 把 `cpu_count()-2` 再除以 6，每个 CPU 进程最多用这个线程数。这是防止 6 进程各自开满线程的资源保护措施，不是并行度本身。

7. **返回是嵌套列表**。`add_documents_mp` 不合并各进程响应，`results` 是"进程列表的列表"。下游若假定 `add_documents` 总返回单字典，在并行模式下会拿到不同形状。

8. **spawn 模式要求可 pickle**。`mp.set_start_method('spawn', force=True)` 让子进程重新导入模块，`IndexChunk` 与 `_run_chunker` 必须是模块级的。放在函数内部的 lambda 或闭包无法投递。

## 源码落点

- `src/marqo/parallel.py`：`add_documents_mp`、`get_processes`、`get_gpu_count`、`get_device_ids`、`IndexChunk`、`_run_chunker`、`max_processes_cpu/gpu`、`max_threads_per_process`。
- `src/marqo/neural_search/configs.py`：`get_max_processes`（CPU 6 / GPU 4）、`get_threads_per_process`。
- `src/marqo/index.py`：`Index.add_documents` 的三分支路由。
- `src/marqo/neural_search/neural_search.py`：`add_documents`（子进程真正执行的写入）、`create_vector_index`（主进程兜底建索引）。
- `src/marqo/neural_search/backend.py`：`get_index_info`（主进程的存在性检查）。
- `src/marqo/errors.py`：`MarqoApiError`（404 索引不存在时的数据携带者）。

## 参考

- [Python multiprocessing.Pool.map 文档](https://docs.python.org/3/library/multiprocessing.html#multiprocessing.pool.Pool.map)
- [PyTorch torch.cuda.device_count 文档](https://pytorch.org/docs/stable/generated/torch.cuda.device_count.html)
- [NumPy numpy.array_split 文档](https://numpy.org/doc/stable/reference/generated/numpy.array_split.html)

## 与主核 / AI 的关系

`add_documents_mp` 完全在客户端进程里跑，它不接触 marqo 服务的内部实现——派生的子进程最终仍然通过 `HttpRequests` 把 bulk 请求发给外部集群。因此这是"客户端并发写入"而非"服务端并行索引"：集群侧收到的是 N 个独立的 bulk 请求，跟串行版逐批发没有本质区别。从 AI 视角看，并行层不改变任何向量化语义——每个进程调用的是同一个 `neural_search.add_documents`，模型、切块、归一化设置都来自各自 Config 副本里的同一份索引设置。它优化的是吞吐，不是算法：把长任务切成几段同时在 CPU/GPU 上跑，让向量化这类计算密集步骤重叠起来。设备分片则把"同一台机器上多卡写同一索引"变成几行字符串拼接的结果——简单，但也意味着没有负载均衡，复用同一张卡的进程要自己抢资源。
