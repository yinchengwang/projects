---
project: kag_master
feature: builder-chain-runner
title: BuilderChainRunner 的并行推进与检查点
page_type: feature
schema_version: 2
refs:
  - path: kag/builder/runner.py
    symbols: [BuilderChainRunner, invoke, ainvoke, generate_hash_id_and_abstract]
  - path: kag/common/checkpointer/base.py
    symbols: [CheckPointer, CheckpointerManager, get_checkpointer, write_to_ckpt]
  - path: kag/common/checkpointer/txt_checkpointer.py
    symbols: [TxtCheckPointer, open, exists, keys]
  - path: kag/interface/builder/scanner_abc.py
    symbols: [ScannerABC, generate, size]
  - path: kag/interface/builder/builder_chain_abc.py
    symbols: [KAGBuilderChain, invoke, execute_node]
  - path: kag/interface/builder/base.py
    symbols: [BuilderComponentData, BuilderComponent, checkpointer, ckpt_subdir]
---

# BuilderChainRunner 的并行推进与检查点

## 先讲个场景

你用非结构化链跑一批 PDF。目录里三百个文件，一条链每秒处理不到两个，你数了数进度条，觉得至少要跑三分钟。于是你把配置里的 `num_chains` 从 2 改成 8，重跑，进度条确实快了——但快得不成比例，而且中途出现了一堆 `KAG Extraction From Chunk` 的嵌套进度条，把终端刷得看不清。

跑到一半你按了 Ctrl-C。重跑，你期待"已经处理过的跳过"，结果三百个文件全部又跑了一遍。你不死心，去翻检查点目录，发现 `.ckpt` 里明明有记录，每条都带着 `abstract` 和 `graph_stat`。记录在，为什么没被用上？

再往下挖，你会撞上一组更难解释的现象：

- `invoke()` 里那段 `if self.checkpointer.exists(item_id): continue` 是**被注释掉的**，而同一个文件里的 `ainvoke()` 里对应的判断是活的。同一个类，两条路径，一套有跳过、一套没有。
- 检查点文件不是一份。`.ckpt` 一份，`ckpt_dir` 下面还有以组件类名命名的目录，每个目录里是一份 `diskcache`。你改了 `num_chains`，`.ckpt` 里的记录数是"链跑完的条数"，而组件目录里的条目数是"chunk 跑完的条数"，两个数字对不上，而且本来就不该对上。
- 你以为 `max_concurrency` 是并发上限，把它从 100 调到 4，同步路径一点没变慢。
- 你把 `num_chains` 和 `num_threads_per_chain` 都拉大，机器的线程数上去了，CPU 占用却卡在百分之百出头——因为这两层都是线程池，而 Python 的 GIL 从来没打算让它们变成真并行。

这些现象都在 `kag/builder/runner.py` 的父类 `BuilderChainRunner` 里，一共两百来行。它做三件事：从 scanner 拉记录、把记录丢进一个线程池、在**链整体返回之后**写一条 item 级检查点。三件事之间夹着两层并发、三个检查点层级、和两套不完全一致的恢复语义。这一页就讲这三件事是怎么缝起来的，以及哪一处缝得不严。

## 一句话职责

`BuilderChainRunner` 用一个 `ThreadPoolExecutor(num_chains)` 把 scanner 吐出的每条记录并发交给 `chain.invoke(...)`（链内部再由 `max_workers=num_threads_per_chain` 开第二层线程池），在 `as_completed` 里把每条成功记录的子图节点数、边数、子图数统计成 `graph_stat`，连同 `abstract` 一起以 `item_id`（`generate_hash_id_and_abstract` 算出的 sha256）为键写进 `ckpt_dir` 下的 `txt` 检查点；失败的记录因为 `process` 返回 `None` 而**不写**检查点，从而在下一轮里重新被处理。

## 机制是什么

### 它解决什么

**第一，把"记录级并发"和"链内并发"分成两层，让两件事各自可调。** scanner 吐出来的是记录（一份文档、一行 CSV、一条 dict），一条记录内部还要再切 chunk 才能抽。这两个粒度天然不同：记录级并发受 IO 与下游服务 QPS 限制，链内并发受单条记录的质量限制（一份长文档切成八十个 chunk，全丢进去只会把下游打爆）。`num_chains` 与 `num_threads_per_chain` 这两个数就是给这两层各留一个旋钮，而 runner 不需要知道链内部到底在干什么——它只把 `num_threads_per_chain` 作为 `max_workers` 参数透传下去。

**第二，把"这条记录做完了没有"这件事变成一个可以离线查看的文件。** 一条记录跑完，`.ckpt` 里多一行 JSON：`{"id": <sha256>, "value": {"abstract": ..., "graph_stat": {"num_nodes": ..., "num_edges": ..., "num_subgraphs": ...}}}`。这一行不是给程序读的（同步路径根本不读它），是给人的：跑完之后你想知道"这三百个文件里哪几个产出的图是空的"，`num_nodes` 为 0 的那些一眼就能挑出来。

**第三，把"失败"表达成"没有记录"，而不是"记录里写 failed"。** `process` 里 `except Exception` 之后 `traceback.print_exc()` 再 `return None`；主循环看到 `result is None` 就跳过写检查点。于是检查点文件的语义极其干净：**在文件里 = 成功过一次**，不在文件里 = 还没成功过。代价是你看不出"失败了三次"和"从来没跑过"的区别，这两件事在文件里长得一样。

### 它不解决什么

**它不做链内部的并行调度。** runner 只调一次 `chain.invoke(data, max_workers=...)`，链内部是"节点之间串行、节点内部并行"，那是 `KAGBuilderChain.invoke` 与各链 `build()` 的职责。runner 甚至不知道这条链有几个节点。

**它不保证重跑一定跳过。** 同步路径的跳过判断被注释掉了（这是本页的重点之一），所以 item 级的"跳过"在同步路径上**根本不存在**。真正让重跑变快的是组件级的 `diskcache`：`BuilderComponent.invoke` 在 `write_ckpt` 为真且 `self.checkpointer` 存在时，先用 `input_key` 查一次缓存，命中就 `read_from_ckpt` 直接返回上次的输出。所以"断点续跑"的实际粒度是 **chunk**，不是记录。

**它不做背压。** 同步路径把 scanner 的全部记录一次性 `submit` 进线程池的内部队列，`futures` 列表全量驻留内存。三千条记录就是三千个 `Future` 加三千份 `item` 引用。异步路径 `ainvoke` 才有背压（`asyncio.Queue(maxsize=max_concurrency * 10)`）。

**它不管检查点对象的生命周期边界。** `invoke` 与 `ainvoke` 在返回前都调了一次 `CheckpointerManager.close()`，它关掉的是 `CheckpointerManager._CKPT_OBJS` 里的**全部**实例——包括组件通过 `BuilderComponent.checkpointer` 拿到的那一批。这个方法不知道谁还在用。

### 上下游是谁

- **上游**：`BuilderChainStreamRunner.from_config(...)`（`BuilderMain.get_runner` 的唯一出口）构造出 runner；构造参数 `scanner: ScannerABC` 由注册中心按类型标注 `ScannerABC.from_config` 装配，`chain: KAGBuilderChain` 同理。**因此 runner 的两个协作者都是"配置树里长出来的对象"**，不是被外部注入的服务。
- **上游的另一个入口**：`runner.invoke(input)` 的 `input` 会原样喂给 `scanner.generate(input)`；但链的第一个节点收到的不是这个 `input`，而是 `scanner.generate` 吐出的 **item**。中间这一跳由 `KAGBuilderChain.invoke` 完成——它把 item 塞进 `node_input = [file_path]` 这个形参名与内容不符的列表里。
- **下游**：`CheckpointerManager.get_checkpointer` 返回 `TxtCheckPointer`，`write_to_ckpt` 追加一行 JSON 并 `flush`；`keys()` 与 `exists()` 读的是 `open()` 时一次性载入内存的字典，所以**同进程内新写的键立即可见，别的进程后写的键看不见**。
- **邻居**：`BuilderChainStreamRunner`（子类，注册名 `stream`）重写了 `invoke`，用进程池替掉线程池、并另建一份 `diskcache` 叫 `processed_chunks`。那一页专门讲，这里只在与恢复语义对照时提一句。

## 数据结构长什么样

### 四个数与两个对象

`__init__` 收四个东西（后三个都有默认值），再加一个 `**kwargs`：

| 名字 | 类型标注 | 默认 | 真实用途 |
|---|---|---|---|
| `scanner` | `ScannerABC` | 必填 | 只用到 `generate(input)` 与 `sharding_info` |
| `chain` | `KAGBuilderChain` | 必填 | 只用到 `invoke(data, max_workers=...)` |
| `num_chains` | `int` | 2 | 外层 `ThreadPoolExecutor` 的大小 |
| `num_threads_per_chain` | `int` | 8 | 透传给 `chain.invoke` 的 `max_workers` |
| `max_concurrency` | `int` | 100 | **只被 `ainvoke` 使用**：队列容量系数与消费者个数 |

构造期还派生出两个对象：`self.ckpt_dir`（从 `KAGConfigAccessor.get_config(task_id).global_config.ckpt_dir` 取，`task_id` 从 `**kwargs` 里按 `KAGConstants.KAG_QA_TASK_CONFIG_KEY` 摸出来）与 `self.checkpointer`（一个 `txt` 后端，带 rank/world_size）。

注意 `scanner.sharding_info` 在构造期就被读了两次：`get_rank()` 与 `get_world_size()`。这两个数被写进检查点配置，于是**每个分片写自己的文件**，文件名是 `kag_checkpoint_{rank}_{world_size}.ckpt`。这不是为了并发安全——`TxtCheckPointer` 的写句柄是 `open(..., "a")` 加每行 `flush`，多进程追加同一文件也不会撕裂——而是为了让每个分片的"已完成集合"互不干扰。`ScannerABC._generate` 用 `sharding_info.get_sharding_range(len(data))` 把自己那一刀切出来，worker `rank/world_size` 只看到自己那份。

### 检查点对象的形状

`CheckPointer` 是抽象基类，`__init__` 里干三件事：建目录、算 `_ckpt_file_path`、`self._ckpt = self.open()`。`TxtCheckPointer.open()` 把整个文件读成一个字典（`ckpt[data["id"]] = data["value"]`），然后**另外**持有一个追加写句柄 `self._writer`。

于是这个对象有两份状态：内存里的 `_ckpt` 字典（读取走它），和文件里的追加行（写入走它）。`exists(key)` 是 `key in self._ckpt`，所以：

- 同进程写完立刻能查到（`write_to_ckpt` 先 `self._ckpt[key] = value` 再写文件）；
- 另一个进程写的行，本进程的 `_ckpt` 里没有，`exists` 返回 `False`；
- `size()` 等于 `len(self._ckpt)`，也就是"打开这个文件时已有的行数 + 本进程新写的行数"。

`write_to_ckpt` 每写一行都 `json.dumps(..., ensure_ascii=False)` 加 `flush()`，不 fsync。所以进程被 kill 时丢的是"最后一次 flush 之后"的数据，而不是整个文件。

### 一次 submit 牵扯到哪些引用

`process` 是闭包，捕获 `self`；`executor.submit(process, item, item_id, item_abstract)` 把三个值做成任务参数。`futures` 列表持有 `Future`，`Future` 持有结果或异常。结果是一个四元组 `(data, data_id, data_abstract, result)`——注意它把 `data` 也带回来了，虽然主循环只用后三个。

这三样东西的生命周期不一样，值得分开记：

| 对象 | 谁持有 | 何时释放 |
|---|---|---|
| `futures` 列表 | `invoke` 的局部变量 | 函数返回时；在此之前全量驻留 |
| 每个 `Future` 的参数元组 | 线程池内部的工作项 | 任务开始执行时交出，但 `futures` 里那一份引用还在 |
| 每个 `Future` 的结果四元组 | `Future` 自身 | `write_to_ckpt` 之后仍留在 `Future` 上，直到 `futures` 被回收 |

第三行是最容易忽略的一处内存驻留。`future.result()` 不会清空 `Future`，结果会一直挂在对象上；而 `futures` 列表要到 `invoke` 返回才消失。所以三百条记录跑完之后、`with` 块退出之前，这三百份 `chain_output`（每个可能是一批 `SubGraph`，含节点与边的完整属性）全部同时在内存里。这是"提交与收集两段式"的隐性代价，与前面说的"提交阶段攒 `Future`"是两笔不同的内存。

### 检查点文件的物理形态

`TxtCheckPointer` 落盘的每一行长这样（字段名是 `id` 与 `value`，不是键与值直接平铺）：

```json
{"id": "9f2c...e41", "value": {"abstract": "report.pdf", "graph_stat": {"num_nodes": 37, "num_edges": 52, "num_subgraphs": 4}}}
```

三个特征决定了它怎么被读。**第一，追加写**：`open(self._ckpt_file_path, "a")`，没有重写路径，所以同一个文件反复跑只会越来越长，同一条记录成功两次就有两行。**第二，后写覆盖前读**：`open()` 里 `ckpt[data["id"]] = data["value"]`，后出现的行覆盖先出现的，所以内存字典的大小才是"去重后的记录数"，而文件行数可能是它的几倍。**第三，`ensure_ascii=False`**：中文 abstract 直接以 UTF-8 落地，`grep` 一个中文文件名是可行的。

### 异步路径的状态集合

`ainvoke` 没有 `futures` 列表，它有三个计数器 `total` / `checkpointed` / `success` 和两个协作对象：

| 名字 | 类型 | 作用 |
|---|---|---|
| `queue` | `asyncio.Queue(maxsize=max_concurrency * 10)` | 生产者与消费者之间的唯一通道，容量即背压上限 |
| `producer_task` | `asyncio.Task` | 跑 scanner 的 `for` 循环，末尾补 `max_concurrency` 个 `None` |
| `consumer_tasks` | `list[asyncio.Task]` | 每个消费者自己维护三个计数器的一份 |
| `pbar` | `tqdm` | `total` 取 `scanner.size(input)`，与实际到达数可能不同 |

每个消费者返回 `(total, checkpointed, success)` 三元组，主协程用三次 `sum` 把它们按位置合并。这三个计数器是**每消费者各一份**的，不是共享变量——因为单个事件循环里没有真并行，消费者之间只在 `await` 处切换，所以合并时不会丢更新。这个正确性依赖于"所有消费者跑在同一个事件循环里"这个前提；换成多线程各自 `run_until_complete` 就会出问题。

<figure class="wiki-viz" data-viz="kag-runner-ckpt-layers" data-kind="arch-layers" data-title="三层检查点：runner 的 item 级 txt、组件级的 diskcache、流式版的 processed_chunks，各自写在自己的目录与键空间里"></figure>

## 怎么实现的

### 第一步：构造期把配置变成一条检查点路径

`__init__` 的前三行只是赋值。真正有逻辑的是第四段：

```python
task_id = kwargs.get(KAGConstants.KAG_QA_TASK_CONFIG_KEY, None)
kag_config = KAGConfigAccessor.get_config(task_id)
kag_project_config = kag_config.global_config
self.ckpt_dir = kag_project_config.ckpt_dir
```

这里没有任何检查。`task_id` 缺省时 `get_config(None)` 返回什么、`global_config` 有没有 `ckpt_dir`，全靠配置文件兜底。`ckpt_dir` 一旦为空或指向一个不可写的位置，错误会推迟到 `CheckPointer.__init__` 里的 `os.makedirs` 才爆。

接着是检查点构造：

```python
self.checkpointer = CheckpointerManager.get_checkpointer(
    {
        "type": "txt",
        "ckpt_dir": self.ckpt_dir,
        "rank": self.scanner.sharding_info.get_rank(),
        "world_size": self.scanner.sharding_info.get_world_size(),
    }
)
```

`get_checkpointer` 用 `generate_hash_id(config)` 当缓存键，所以**两份完全相同的检查点配置只会造一个对象**。这一点在 runner 与组件之间产生了耦合：组件用的 `diskcache` 配置里 `ckpt_dir` 是 `os.path.join(ckpt_dir, ckpt_subdir)`，与 runner 的 `ckpt_dir` 不同，因此缓存键不同、对象不同——暂时不冲突。但如果哪天有人把组件的 `ckpt_subdir` 改成空字符串，两边就会撞到同一个键上，共享同一个对象，而它们期望的后端类型并不一样。

### 第二步：同步 invoke 的骨架

`invoke` 的第一段是一个闭包：

```python
def process(data, data_id, data_abstract):
    try:
        result = self.chain.invoke(
            data,
            max_workers=self.num_threads_per_chain,
        )
        return data, data_id, data_abstract, result
    except Exception:
        traceback.print_exc()
        return None
```

这里有两处值得停一下。**其一，`max_workers` 是位置之外的关键字**，而 `KAGBuilderChain.invoke` 的签名是 `invoke(self, file_path, max_workers=10, **kwargs)`，`data` 被按位置绑到 `file_path` 上——形参名是历史遗留，实际装的是 scanner 给出的 item。**其二，`except Exception` 把链里的任何异常都吞成 `None`**，连 `TypeError`、`AttributeError` 这种"配置写错了"的错也走这条路。结果是：配置错误不会让进程失败，只会往 `sys.stderr` 打一条 traceback（`traceback.print_exc()` 默认写 stderr，不是 stdout），然后被计成"这条记录失败了"。跑完你还是看到 `Done process 300 records, with 0 successfully processed`，得自己往上翻终端输出才知道根因。

第二段是提交循环：

```python
with ThreadPoolExecutor(self.num_chains) as executor:
    for item in self.scanner.generate(input):
        item_id, item_abstract = generate_hash_id_and_abstract(item)
        fut = executor.submit(process, item, item_id, item_abstract)
        futures.append(fut)
```

`for item in self.scanner.generate(input)` 是**惰性**的：scanner 一边 `load_data` 一边 `yield`，所以提交与扫描是交错的。但 `ThreadPoolExecutor` 内部的待办队列没有上限，`submit` 不会因为池子满了而阻塞——它只是把任务塞进队列就返回。真正限制"同时跑几个"的只有那 `num_chains` 个工作线程；其余任务在队列里等着。于是**提交速度取决于 scanner，执行速度取决于链**，两者之间的差值全部变成内存里的 `Future`。

两个游标变量在这里被赋值了两次：`success = 0` 在 `try` 之前一次、在提交循环之后又一次；`futures = []` 在 `try` 之前定义。第二次赋值出现在"提交循环已经跑完、`as_completed` 还没开始"的位置，所以它在默认路径上没有副作用，但它说明这段代码是改出来的而不是写出来的。

### 第三步：item_id 与 abstract 的生成规则

`generate_hash_id_and_abstract` 只有三行，但它是整个检查点体系的键工厂：

```python
def generate_hash_id_and_abstract(value):
    hash_id = generate_hash_id(value)
    if isinstance(value, dict):
        abstract = dict_abstract(value)
    else:
        abstract = str_abstract(value)
    return hash_id, abstract
```

`generate_hash_id` 的规则是：dict 走 `str(sorted(value.items()))`，其它走 `str(value)`，然后 `sha256` 取十六进制。**排序这一步很关键**——同一个 dict，键的插入顺序不同会被算成同一个 id，于是"这条 CSV 行改了个字段顺序"不会导致重跑时算出一条新记录。反过来，只要任何一个 value 变了（比如一个浮点数从 `1.0` 变成 `1`），`str()` 就变，id 就变，检查点里那条旧记录就永远命中不了。这是这套方案最脆的地方：**id 是内容哈希，不是业务主键**。

`str_abstract` 的规则是：如果这个字符串本身是一个存在的文件路径，取 `basename`；否则取前十个字符。`dict_abstract` 对 dict 的每个 value 先 `str()` 再套 `str_abstract`。所以一份文档的 abstract 是文件名（如 `report.pdf`），一行 CSV 的 abstract 是 `{"id": "1234567890", "text": "KAG 是一个 ..."}` 这种每字段截十字符的字典。写进检查点之后，`json.dumps` 会把它落成可读文本——这就是"人工可检查"的全部实现。

有一个副作用值得记：`str_abstract` 里的 `os.path.exists(value)` 会在**主线程**上对每条记录做一次文件系统探测。对目录 scanner 的路径记录，这是个 `stat` 系统调用；三千条记录就是三千次 `stat`，且全部串行发生在提交线程上。

### 第四步：as_completed 里做统计与写检查点

```python
for future in tqdm(as_completed(futures), total=len(futures), desc="Progress", position=0):
    result = future.result()
    if result is not None:
        item, item_id, item_abstract, chain_output = result
        num_nodes, num_edges, num_subgraphs = 0, 0, 0
        for item in chain_output:
            if isinstance(item, BuilderComponentData):
                item = item.data
            if isinstance(item, SubGraph):
                num_nodes += len(item.nodes)
                num_edges += len(item.edges)
                num_subgraphs += 1
        info = {"num_nodes": num_nodes, "num_edges": num_edges, "num_subgraphs": num_subgraphs}
        self.checkpointer.write_to_ckpt(item_id, {"abstract": item_abstract, "graph_stat": info})
        success += 1
```

三层结构要看清楚。**外层**是"每完成一个 future 就立刻处理"，没有 `wait` 全量、也没有按提交顺序等——所以检查点里的行序是**完成序**，不是提交序。这对读文件的人无所谓（id 是键），但如果你拿 `.ckpt` 的行号去对原始文件的顺序，会对不上。

**中层**是 `for item in chain_output`：这里把外层的 `item` 变量重新绑定了。`item_id`、`item_abstract` 已经在上一行解包出来，所以后续 `write_to_ckpt(item_id, ...)` 不受影响——但这是一个纯粹的坏味道：同一个函数里 `item` 先后指"一条原始记录"和"链输出的一个元素"，读代码时必须时刻记住它现在是哪一个。

**内层**是两个判断。`isinstance(item, BuilderComponentData)` 说明链的返回值可能是被包装过的（组件统一用 `BuilderComponentData` 包输出），要先脱壳；`isinstance(item, SubGraph)` 说明**只有 `SubGraph` 才被计数**。于是这里有一个必然的盲区：一条链如果最后一个节点返回的不是 `SubGraph`（比如只返 `Chunk`，或者返回一个 `dict`），那么 `graph_stat` 三个数全是 0，而这条记录仍然算 `success`、仍然写进检查点。**`graph_stat` 为 0 不等于抽取失败**，它可能只是"这条链的出口没吐图"。

### 第五步：失败不写检查点，但它也没被标记

`process` 返回 `None` 时，`if result is not None` 不成立，整段跳过。于是：

- 检查点里没有这条 id；
- `success` 不增加；
- 但 `futures` 里这个 future 已经消费掉了。

最后那句汇总用的是 `len(futures) - success`：

```python
f"Done process {len(futures)} records, with {success} successfully processed and {len(futures)-success} failures encountered."
```

这个减法把三件事混成了一个数：`process` 抛异常的、`chain.invoke` 返回 `None` 的、以及**根本没提交成功的**（如果 scanner 中途抛异常，`futures` 就只有提交到一半的长度，而 `success` 还是 0）。消息因此会写成"0 成功、N 失败"，即使实际上前面已经成功了一批——因为 `success` 的累加与 `as_completed` 的循环在同一个 `try` 里，scanner 一抛异常就整段跳过了。

`except:` 在这里是**裸 except**（不带异常类型），它把 `KeyboardInterrupt` 也一并吞掉。你按 Ctrl-C，看到 traceback 被打印出来，然后进程继续往下走，`with` 块退出时 `shutdown(wait=True)` 会等你已经提交的任务跑完——所以"按了 Ctrl-C 却还在跑"是设计行为，不是卡死。

### 第六步：异步 ainvoke 才是真正会跳过的那条路

`ainvoke` 是完全独立的另一段实现。它把 scanner 变成生产者、把 `max_concurrency` 个消费者挂在 `asyncio.Queue(maxsize=max_concurrency * 10)` 上：

```python
async def producer(queue):
    for item in self.scanner.generate(input):
        await queue.put(item)
    for _ in range(self.max_concurrency):
        await queue.put(None)

async def consumer(queue, pbar):
    while True:
        item = await queue.get()
        if item is None:
            queue.task_done()
            break
        total += 1
        item_id, item_abstract = generate_hash_id_and_abstract(item)
        if not self.checkpointer.exists(item_id):
            flag = await process(item, item_id, item_abstract)
            success += flag
        else:
            checkpointed += 1
        pbar.update(1)
        queue.task_done()
```

这里 `exists` 是活的。它带来的语义与同步路径**正好相反**：同步路径"每条都跑一遍，跑完记一笔"，异步路径"先查再决定跑不跑"。

两个细节决定了这段代码的正确性边界。**其一，背压是真的**：`queue.put` 在队列满（1000 个元素）时会挂起生产者，所以内存里最多一千条待处理记录，而不是三千个 `Future`。**其二，哨兵数量与消费者数量相等**：生产者放 `max_concurrency` 个 `None`，消费者也开 `max_concurrency` 个，每个消费者最多取一个 `None` 就 `break`——恰好够用。这个"恰好"没有余量：如果哪天有人把消费者数量改成 `max_concurrency + 1`，会有一个消费者永远等在 `queue.get()` 上，`queue.join()` 之后 `asyncio.gather` 永远不返回。

`process` 里写检查点走的是 `asyncio.to_thread`：

```python
await asyncio.to_thread(
    lambda: self.checkpointer.write_to_ckpt(
        data_id, {"abstract": data_abstract, "graph_stat": info}
    )
)
```

这一步是必要的：`TxtCheckPointer.write_to_ckpt` 里是同步文件 IO 加 `flush`，直接在事件循环里写会阻塞所有消费者。但 `to_thread` 只是把阻塞搬走，**没有加锁**——`_ckpt` 字典与 `_writer` 句柄会被多个线程同时访问。`write_to_ckpt` 的两步（字典赋值、写行）之间没有原子性保证，理论上两个线程同时写会交错。实践上 GIL 让单个 `write` 调用不至于撕裂，但"字典里有、文件里还没有"这个窗口是存在且不可控的。

`pbar = tqdm(total=self.scanner.size(input))` 又踩了另一处：`size()` 会调 `load_data(input)` 并把结果长度缓存进 `self._data_size`，而 `generate()` 里**又调了一次** `load_data`。所以对目录 scanner 而言，目录至少被遍历两遍——`size` 那份结果用完就扔。

### 第七步：两层线程池的嵌套与真实峰值

把两层放在一起看，同步路径的线程拓扑是：

1. 外层 `ThreadPoolExecutor(num_chains)`：同时最多 `num_chains` 个 `process` 在跑，每个跑一条记录。
2. 每个 `process` 调 `chain.invoke(data, max_workers=num_threads_per_chain)`。
3. `KAGBuilderChain.invoke` 对**每个节点**新建一个 `ThreadPoolExecutor(max_workers)`，把该节点的全部输入并发喂进去，然后 `shutdown` 等它跑完，再进下一个节点。
4. 非结构化链更进一步：它重写的 `invoke` 里，对过滤后的 chunk 列表再开一个 `ThreadPoolExecutor(max_workers)`。

所以在任一时刻，活着的线程上限约为 `num_chains × num_threads_per_chain`（第三步的池子是逐节点新建又销毁的，不叠加；第四步与第三步不同时存在）。默认值 2 × 8 = 16 个线程。

这个结构有两个必然后果。**第一，吞吐的天花板在"慢节点"上**：节点之间串行，一个 `extractor` 慢，后面的 `vectorizer` 只能等它把这一批全部跑完。外层并发只是让"多条记录的同一个慢节点"叠在一起，不能让"一条记录的不同节点"重叠。**第二，GIL 决定了这两层都是"重叠等待"而不是"重叠计算"**：抽取的绝大部分时间在等 LLM 的 HTTP 响应，那段时间 GIL 是释放的，所以线程池确实有效；但 `isinstance`、`json.dumps`、图合并这些 CPU 段一多，线程就开始互相排队。

<figure class="wiki-viz" data-viz="kag-runner-dual-pool" data-kind="timeline-gantt" data-title="两层并发的真实重叠：外层 num_chains 条记录同时在跑，每条记录内部按节点串行、节点内按输入并行"></figure>

### 第八步：close 的全局副作用

`invoke` 与 `ainvoke` 在打印汇总消息之前都调了一次 `CheckpointerManager.close()`。它做的事是：遍历 `_CKPT_OBJS`，逐个 `close()`，然后 `clear()`。

`close()` 被设计成幂等（`CheckPointer.close` 里有个 `_closed` 标志），所以重复调不会报错。问题不在重复，而在**范围**：它关的是这个进程里所有被 `get_checkpointer` 造出来的检查点，包括组件持有的那批。组件那边 `BuilderComponent.checkpointer` 是个带懒初始化的 property，靠 `self._checkpointer_initialized` 这个布尔量判断要不要建。`close()` 清掉的是 `CheckpointerManager` 的缓存，**不会**把组件上的这个布尔量改回 `False`。于是同一个进程里第二次调 `runner.invoke`：

- runner 自己那行 `self.checkpointer` 指向的对象已经关了，但它是构造期拿的引用，不会重建；
- 组件第二次走到 `self.checkpointer` 时，`_checkpointer_initialized` 还是 `True`，直接返回那个**已经关闭**的对象。

这就是"一个进程只跑一次构建"这个隐含假设的由来。它没有被写在任何注释里，但两个方法里那句无条件的 `close()` 就是它的声明。

### 第九步：两条路径各自的停止条件

同步路径的终止是隐式的：`as_completed(futures)` 遍历完即结束，`with` 块退出时 `shutdown(wait=True)` 兜住所有任务。整段包在一个裸 `except:` 里，所以只要 `as_completed` 之前没有异常，收尾那条汇总消息一定会打印。

异步路径的终止是三段串联的，顺序不能换：

```python
producer_task = asyncio.create_task(producer(queue))
consumer_tasks = [asyncio.create_task(consumer(queue, pbar)) for _ in range(self.max_concurrency)]
await producer_task
await queue.join()
results = await asyncio.gather(*consumer_tasks)
```

先等生产者放完所有 item 与哨兵，再等队列清空，最后等消费者收尾。`queue.join()` 之所以必要，是因为 `producer_task` 完成只代表"东西都塞进去了"，不代表"都被处理了"；它等的是未完成任务计数归零，而计数由每次 `queue.task_done()` 递减——包括哨兵那一支。三个 await 一个都不能省：少第一个，消费者可能在生产者还在放数据时就因为哨兵不足而提前退出；少第二个，`gather` 会在队列还有积压时就去收消费者。

这里有个不对称：`producer` 里的 `for item in self.scanner.generate(input)` 一旦抛异常，`producer_task` 会带着异常结束，`await producer_task` 立刻把这个异常抛给主协程，而后面的 `queue.join()` 与 `gather` 都不会执行，消费者任务被留在悬挂状态。整个 `ainvoke` 没有 try/finally，所以这条路径上不会打印汇总消息，也不会有任何清理。

<figure class="wiki-viz" data-viz="kag-runner-ckpt-steps" data-kind="step-machine" data-title="一条记录从 scanner 到检查点的推进：item_id 生成、提交、链内执行、统计、写盘，失败分支停在不写盘这一步"></figure>

## 一次操作里数据怎么变

拿"目录 scanner 加一条非结构化链"走一遍：目录里三个 md 文件，`num_chains=2`，`num_threads_per_chain=8`。

| 步 | 动作 | 手上是什么 | 关键结果 |
|---|---|---|---|
| 1 | `BuilderChainRunner.from_config` | 配置子树 | 装配 `scanner`、`chain`，`ckpt_dir` 从全局配置取 |
| 2 | `__init__` 读 `scanner.sharding_info` | rank 0 / world_size 1 | 检查点文件名 `kag_checkpoint_0_1.ckpt` |
| 3 | `CheckpointerManager.get_checkpointer` | 配置 dict | 按配置哈希命中缓存，建 `TxtCheckPointer` |
| 4 | `TxtCheckPointer.open` | 空文件 | `_ckpt = {}`，另开一个追加句柄 |
| 5 | `scanner.generate(input)` 第一次 `next` | `load_data` 返回列表 | 按分片范围切出三条，只 yield 属于本 rank 的 |
| 6 | `generate_hash_id_and_abstract(item)` | 一个路径字符串 | `item_id` 是 sha256，`abstract` 是 `basename` |
| 7 | `executor.submit` | 一个 `Future` | 三条全部 submit，队列里三个任务、两个工作线程 |
| 8 | 某条 `process` 开始 | `chain.invoke(data, max_workers=8)` | 进链，链内再开一个 8 线程池跑 chunk |
| 9 | 链整体返回 | `List[BuilderComponentData]` | 每个元素包着一个 `SubGraph` |
| 10 | `as_completed` 取到第一个完成 | 四元组 | 解包 `item_id`、`item_abstract`、`chain_output` |
| 11 | 脱壳加计数 | `num_nodes`/`num_edges`/`num_subgraphs` | 只数 `SubGraph`，其余类型不进统计 |
| 12 | `write_to_ckpt` | `{"abstract": ..., "graph_stat": ...}` | 内存字典加一项，文件追加一行并 flush |
| 13 | 第二条也成功 | 同上 | 检查点两行 |
| 14 | 第三条链内抛异常 | `traceback` 打到 stderr | `process` 返回 `None`，**不写检查点** |
| 15 | 循环结束 | `futures` 三条、`success` 两条 | 打印 `3 records, 2 success, 1 failures` |
| 16 | `CheckpointerManager.close()` | 全局缓存 | 关掉 runner 与所有组件的检查点，缓存清空 |

三点值得留意。

**第一，第 6 步的 `item_id` 在提交前就算好了，但写检查点在链跑完之后。** 中间这段时间里，这条记录在磁盘上"不存在"。如果进程在这里被 kill，即使链内的组件级缓存已经写了一部分 chunk，item 级检查点也不会有这条记录。这就是为什么"重跑会重做一遍 item、但每个 chunk 能命中缓存"是这套设计的正常形态，而不是 bug。

**第二，第 12 步的写入发生在主线程。** `as_completed` 的循环在主线程里跑，`write_to_ckpt` 也在主线程里跑，所以 item 级检查点的写入天然是串行的——这也是它不需要锁的原因。异步路径把这一步丢进 `to_thread`，就同时丢掉了这个"天然串行"。

**第三，第 16 步之后这个 runner 对象就不可再用了。** 不是因为它自己关了，而是因为它协作的那些组件也一起被关了。要在同一个进程里跑第二次构建，正确做法是重建一个 runner（新建的链、新建的组件、新的检查点对象），而不是复用。

## 关键取舍

### 取舍一：一次性全量 submit，而不是带背压的流式提交

同步路径没有队列容量上限，三千条记录会在提交阶段就全部变成 `Future`，每个 `Future` 持有它的参数元组（含 `item` 本身）。对目录 scanner 来说 `item` 只是一个路径字符串，代价很小；但对 ODPS 或 JSON scanner 来说 `item` 是一整条记录（可能是一行几 KB 的 dict），三千条就是几 MB 到几十 MB 的常驻内存。

换成有背压的写法（比如维护一个"在途数"信号量，超过 `num_chains * 4` 就等）会怎样：内存可控，但提交逻辑要引入阻塞，`for item in generate()` 与 `as_completed` 就不能再用"先全提交、再全收集"这个两段式结构，而要改成一次 `wait(..., return_when=FIRST_COMPLETED)` 的循环。**用"内存随记录数线性增长"换掉"提交与收集两段式"的简单结构**——对一个默认要处理几千条记录的批处理工具来说，这笔账只在记录很大时才不划算，而记录很大时人们本来就会去用异步版。

### 取舍二：item 级用 txt 日志，而不是复用组件级缓存

runner 明明已经有一个 `diskcache` 后端可用（组件那边就在用），却给 item 级检查点单独选了 `txt`。代价是两份检查点语义不同、位置不同、键完全不相干：一个记"哪条记录跑完了"，一个记"哪个 chunk 抽过了"。你想回答"这份文档处理到哪一步了"，得把两边对起来看。

换成复用 `diskcache` 会怎样：省掉一个后端，`exists` 变快（不用把整个文件读进内存），但失去的是**可读性**。`.ckpt` 是纯文本，一行一个 JSON，`grep` 一下就能找到某个文件名出现在哪、`num_nodes` 是多少；换成 `diskcache` 就只能写脚本读。**用"两套语义"换"人能直接看"**——这个选择说明 item 级检查点的首要消费者是人，不是程序（同步路径根本不读它，正好印证）。

### 取舍三：两层线程池，而不是一层进程池

runner 明明有 `num_chains` 这个看起来像"并行度"的参数，却把它给了线程而不是进程，于是两层并发共享一个 GIL。代价是 CPU 密集段（图合并、正则、JSON 序列化）完全不能并行。

换成进程池会怎样：得把 `chain` 与 `scanner` 都序列化过去（`to_config()` 再 `from_config`），每个 worker 重新付一遍构造开销（连 schema 服务、加载配置），而且组件的 `checkpointer` 在每个进程里各有一份 `diskcache` 句柄。**用"CPU 不并行"换掉"跨进程重建整条链"**——对以网络等待为主的抽取流程，这个交换是划算的；对真的 CPU 密集的组件，`MPBuilderComponentWrapper` 才是那个后手（它把单个组件的 `_invoke` 包进进程池）。进程池版本的 runner 也确实存在，就是 `BuilderChainStreamRunner`，它把代价完整地付了一遍。

## 边界与常见误解

**误解一：以为同步 `invoke` 会跳过已处理的记录。** 实际那段判断是注释掉的（`# if self.checkpointer.exists(item_id): continue`），整个同步路径**只写不读**检查点。你重跑三百个文件全都重跑，是这条注释的直接后果。真正让重跑变快的是组件级 `diskcache` 在 chunk 粒度上的命中，与 item 级检查点无关。

**误解二：以为 `.ckpt` 就是"断点续跑"的断点。** 它的字段只有 `abstract` 与 `graph_stat`，没有进度、没有游标、没有"处理到第几个 chunk"。它是一个**完成日志**：在文件里代表成功过一次，`num_nodes` 是那次成功的产出量。想从它恢复"文件读到一半"的状态是不可能的。

**误解三：以为 `max_concurrency` 管着同步路径的并发。** 它只在 `ainvoke` 里被读：决定队列容量（`max_concurrency * 10`）与消费者个数。同步路径只认 `num_chains` 与 `num_threads_per_chain`，把 `max_concurrency` 从 100 调到 1，同步跑一遍的耗时一模一样。

**误解四：以为 `num_chains` 是线程总数上限。** 它是外层池的大小。每个 `process` 内部还会 `chain.invoke(..., max_workers=num_threads_per_chain)`，而链的每个节点又会新建一个同样大小的池子。真实峰值约 `num_chains × num_threads_per_chain`，默认 16。

**误解五：以为链失败会在检查点里留下失败标记。** 实际不会：`process` 返回 `None`，主循环直接跳过写盘。消息里的 `len(futures) - success` 是"未成功数"，它把"链抛异常""链返回 None""scanner 中途抛异常导致还没提交的"混在一起，无法区分。

**误解六：以为 `graph_stat` 反映抽取质量。** 只有 `SubGraph` 实例被计数。一条出口不返回 `SubGraph` 的链，`num_nodes`/`num_edges`/`num_subgraphs` 恒为 0，但记录照样算 `success`、照样写检查点。看到 0 先确认这条链的终点是什么类型，再怀疑抽取。

**误解七：以为 `process` 里的 `except Exception` 只兜住"运行时"的错。** 它兜住一切 `Exception` 子类，包括配置拼错导致的 `TypeError`、认证失败导致的 `HTTPError`。这些错本该让进程尽快死掉，现在被降级成"这条记录失败"，你得翻终端的 stderr 才能发现是全局性问题而不是个别记录问题。而且 `traceback.print_exc()` 写的是 stderr，不是 `logging`，所以只配了日志文件的话一条也捞不到。

**误解八：以为 `CheckpointerManager.close()` 只是"收尾"。** 它关掉进程内**全部**检查点实例并清空缓存，而组件上的 `_checkpointer_initialized` 标志不会跟着复位。同一个进程里第二次用同一批组件，拿到的是已关闭的句柄。

<figure class="wiki-viz" data-viz="kag-runner-resume-diff" data-kind="state-diff" data-title="两条路径的恢复语义对比：同步路径的 exists 被注释掉，异步路径生效，重跑时已处理集合的差异"></figure>

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `kag/builder/runner.py` | `BuilderChainRunner` | 父类：构造期定检查点、两层并发、item 级写盘 |
| `kag/builder/runner.py` | `invoke` | 同步路径：全量 submit、`as_completed` 统计、失败不写盘 |
| `kag/builder/runner.py` | `ainvoke` | 异步路径：生产者-消费者、`exists` 生效、`to_thread` 写盘 |
| `kag/builder/runner.py` | `generate_hash_id_and_abstract` | `item_id` 与 `abstract` 的生成入口 |
| `kag/common/checkpointer/base.py` | `CheckPointer` | 抽象基类：文件名形态、`_ckpt` 与 `close` 的幂等 |
| `kag/common/checkpointer/base.py` | `CheckpointerManager` | 按配置哈希缓存实例，`close` 关全部并清空 |
| `kag/common/checkpointer/base.py` | `get_checkpointer` | 加锁取或建；脱手后跨 runner 与组件共享 |
| `kag/common/checkpointer/base.py` | `write_to_ckpt` | 抽象写接口，后端各自实现 |
| `kag/common/checkpointer/txt_checkpointer.py` | `TxtCheckPointer` | `txt` 后端：整文件载入字典加追加句柄 |
| `kag/common/checkpointer/txt_checkpointer.py` | `open` | 载入已有行、打开 `append` 句柄 |
| `kag/common/checkpointer/txt_checkpointer.py` | `exists` | 查内存字典，因此看不到别的进程后写的键 |
| `kag/common/checkpointer/txt_checkpointer.py` | `keys` | 返回内存字典的键集合 |
| `kag/interface/builder/scanner_abc.py` | `ScannerABC` | 提供 `generate` 与 `sharding_info` |
| `kag/interface/builder/scanner_abc.py` | `generate` | `load_data` 后按分片范围 yield |
| `kag/interface/builder/scanner_abc.py` | `size` | 缓存 `_data_size`，异步路径用它定进度条总量 |
| `kag/interface/builder/builder_chain_abc.py` | `KAGBuilderChain` | `invoke` 的实参名是 `file_path`，实际收 item |
| `kag/interface/builder/builder_chain_abc.py` | `invoke` | 节点间串行、节点内 `ThreadPoolExecutor(max_workers)` |
| `kag/interface/builder/builder_chain_abc.py` | `execute_node` | 每节点新建池子，逐个 `node.invoke` 收结果 |
| `kag/interface/builder/base.py` | `BuilderComponentData` | 链输出的包装类型，统计前要脱壳 |
| `kag/interface/builder/base.py` | `BuilderComponent` | 提供组件级 `checkpointer` 与 `ckpt_subdir` |
| `kag/interface/builder/base.py` | `checkpointer` | 懒初始化，靠 `_checkpointer_initialized` 判断 |
| `kag/interface/builder/base.py` | `ckpt_subdir` | 默认取类名，决定组件检查点的子目录 |

## 参考

- [KAG 官方仓库](https://github.com/OpenSPG/KAG)：本文所有符号的出处，`kag/builder/runner.py` 与 `kag/common/checkpointer/` 覆盖了整条并行推进与检查点链路。
- [concurrent.futures 文档](https://docs.python.org/3/library/concurrent.futures.html)：`ThreadPoolExecutor` 的待办队列无界、`as_completed` 的完成序语义、`shutdown(wait=True)` 与 `with` 块的关系，是理解"提交与收集两段式"的前提。
- [asyncio 队列文档](https://docs.python.org/3/library/asyncio-queue.html)：`Queue(maxsize)` 的背压行为、`task_done` 与 `join` 的配对要求，是理解 `ainvoke` 停止条件的基础。
- [diskcache 项目文档](https://github.com/grantjenirvin/python-diskcache)：组件级检查点使用的后端，`set`/`get` 的 `retry` 语义决定了多线程写入时的行为。
- [Python 数据模型：hash 与相等性](https://docs.python.org/3/reference/datamodel.html)：`__hash__` 与 `__eq__` 的契约，对应 `Chunk.hash_key` 与 `SubGraph.hash_key` 如何成为检查点的键。

## 与主核 / AI 的关系

主核的批量任务调度同样有"外层并发加内层并发"的结构，但有两点不同：外层用的是进程池而不是线程池，且检查点是"精确游标"而不是"内容哈希"。对照这一页，五条工程启示：

1. **"只写不读的检查点"是一种昂贵的错觉。** 同步路径把每条完成的记录写进 `.ckpt`，却从不读它。这份数据唯一的消费者是人，代价是每条记录一次 `json.dumps` 加一次 `flush`。设计检查点时先问一句"谁会读它"——如果答案只有人，就该把它做成可选的旁路输出，而不是默认必付的开销。
2. **内容哈希当主键，等于把"内容稳定"当成前提。** `generate_hash_id` 对 dict 排序后取 sha256，字段顺序变了不要紧，但任何一个值的字符串形态变了就是一条新记录。上游数据清洗一旦改了浮点格式或空值表示，整套检查点会静默失效（不是报错，是全部重跑）。要么引入业务主键，要么在哈希前做规范化。
3. **"失败即无记录"很干净，但丢掉了重试计数。** 分不清"从没跑过"和"跑了三次都失败"，就没法做"失败超过 N 次就跳过"这类策略。最小值是把失败也写一行、带 `status` 与 `attempts` 字段，让下游能区分。
4. **两层并发参数必须是两个名字。** `num_chains` 与 `num_threads_per_chain` 分开是对的；把其中一个当"总并发"用，就会得到本页误解四那样的错误直觉。给并发参数起名时，名字里应该带层级（外层/内层、记录级/chunk 级），而不是笼统的 `concurrency`。
5. **收尾函数的作用域要显式。** `CheckpointerManager.close()` 无差别关闭全部实例，是一个"进程即作用域"的隐含假设。任何全局缓存加全局关闭的组合，都在赌"调用方只跑一次"。要么让 `close` 接受作用域参数，要么把生命周期交给上下文管理器。
