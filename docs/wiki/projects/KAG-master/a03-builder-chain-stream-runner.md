---
project: kag_master
feature: builder-chain-stream-runner
title: BuilderChainStreamRunner 的进程池与跨进程重建链
page_type: feature
schema_version: 2
refs:
  - path: kag/builder/runner.py
    symbols: [BuilderChainStreamRunner, _init_worker, process, invoke, generate_hash_id_and_abstract]
  - path: kag/builder/main_builder.py
    symbols: [BuilderMain, get_runner]
  - path: kag/builder/default_chain.py
    symbols: [DefaultUnstructuredBuilderChain, DefaultStructuredBuilderChain, DomainKnowledgeInjectChain, invoke]
  - path: kag/common/checkpointer/bin_checkpointer.py
    symbols: [DiskCacheCheckPointer, write_to_ckpt, keys]
  - path: kag/common/registry/utils.py
    symbols: [import_modules_from_path]
---

# BuilderChainStreamRunner 的进程池与跨进程重建链

## 先讲个场景

你在服务器上用流式扫描器持续灌入文档：一个目录监听或一张分区表每隔几分钟来一批新文件，你希望构图程序别等这一批全攒齐再启动，而是来一条处理一条，处理不动了就把未完成的留在队列里。这时你会走到 `BuilderMain`，配置里挑一条非结构化链，然后跑起来。跑起来的不是上一页那个 `BuilderChainRunner`，而是它的子类 `BuilderChainStreamRunner`，注册名叫 `stream`。

表面上它和父类只差一个词：父类用 `ThreadPoolExecutor`，子类用 `ProcessPoolExecutor`。可你一旦真去用，会接连撞上四件说不通的事：

- 你把配置里的 `num_chains` 拉大，CPU 占用确实上去了，但你打开任何一个 worker 进程的栈，看到的链对象都不是你主进程里那个——它是在子进程里从配置重新拼出来的。父进程那条链从头到尾没有被调用过，只被用来生成一份配置字典。
- 你在链里注册了一个自定义组件，在主进程里调试好好的，到了子进程就报找不到类型。子进程根本不认得你主进程里临时注册过的东西，除非你额外告诉它去哪个目录把自定义模块再导入一遍。
- 你想靠 `processed_chunks` 检查点实现"已处理的 chunk 不重抽"，重跑之后却发现每个 chunk 还是被重新读了一遍、重新切了一遍，只有后面几段被跳过。跳过发生的位置比你想的晚得多。
- 批量跑完之后你找 `graph_stat` 统计，找不到。这一页的 runner 根本没有 item 级检查点，它的检查点只记 chunk 键，而且记的方式和你在上一页看到的 `dict` 分支对不上——对默认三条链来说，那个分支实际上不会被走到。

这四件事背后是同一个物理事实：**跨进程边界之后，对象不存在了，只剩下能被序列化成字节的东西存在**。链要过这条边界，只能先变成配置（`to_config`），再在对岸用 `from_config` 原样重建；自定义类型要过这条边界，只能先在对岸把模块重新导入注册一遍；已处理集合要过这条边界，只能在提交任务的那一刻把整个键集合打包成参数发过去。这一页就沿着这条边界走一遍：配置怎么过、模块怎么过、键集合怎么过、结果怎么回来，以及哪一处过的时候丢了东西。

## 一句话职责

`BuilderChainStreamRunner` 是 `BuilderChainRunner` 的进程池子类：它在主进程里只保留 scanner 与一份 `chain.to_config()` 出来的配置字典，用 `ProcessPoolExecutor(max_workers=num_chains, initializer=_init_worker)` 开进程池，每个 worker 在 `_init_worker` 里先 `import_modules_from_path(register_path)` 把自定义模块注册进来、再 `KAGBuilderChain.from_config(chain_config)` 把链重建成本进程的全局变量 `process_chain`，随后主进程的生成线程一边从 `scanner.generate` 拉记录、一边把 `processed_chunks.keys()` 的快照作为参数提交给 `BuilderChainStreamRunner.process`，主线程轮询 `futures_map` 收已完成的 future，对结果逐项计数并把命中的 chunk 键回写进 `diskcache` 检查点 `processed_chunks`，由此实现"边到边处理、已抽 chunk 不重抽"的流式构图；它不写父类的 item 级 `graph_stat` 检查点，也不提供可用的异步入口。

## 机制是什么

### 它解决什么

**第一，把一条记录的处理从线程搬到进程，绕开 GIL。** 父类 `BuilderChainRunner.invoke` 用的是 `ThreadPoolExecutor(num_chains)`，链内每个节点再各自开一个线程池，全部线程共享同一个解释器，CPU 密集段（解析、切分、图合并、序列化）互相排队。子类把外层换成 `ProcessPoolExecutor`，一条记录进一个 worker 进程，链内那层线程池还留在 worker 进程内部——于是外层的并行是真并行，内层的并行仍是重叠等待。这正对应上一页取舍三里留的后手：以网络等待为主的抽取在进程里不亏，以 CPU 为主的切分和解析在进程里直接受益。

**第二，把"持续到达"表达成一个生成线程，而不是先攒齐再跑。** 父类同步路径的形态是"先把 scanner 的全部记录提交完，再统一收集"，它的前提是输入有限且能一次性枚举完。流式场景的前提恰恰相反：输入可能永远不结束，`scanner.generate` 是一个阻塞式生成器。子类用一个守护线程 `gen_thread` 专门跑生成循环，主线程只负责轮询完成态——生成和处理在两个线程里并行推进，生成慢的时候进程池不空转，处理慢的时候生成线程会把任务继续塞进进程池的内部队列（这一处后面会讲它的代价）。

**第三，把子进程里的链与主进程里的链彻底解耦。** 子进程看不到主进程的内存，链对象没法被顺手共享。子类的做法是只传配置：主进程 `self.chain.to_config()` 得出一棵配置树，池初始化时把它作为 `initargs` 发给每个 worker，worker 用 `from_config` 按类型标注递归装配出自己的链。主进程那条链从此只干一件事——当配置的出处。这一解耦的副作用是，凡是没能写进配置的东西（运行时临时挂的属性、闭包捕获的服务句柄、调试时打的断点）在子进程里全部丢失，子进程里能用的只有配置树里写得出来的东西。

### 它不解决什么

**它不保证已处理 chunk 一定被跳过。** 这是本页最重要的一条边界。过滤逻辑写在 `DefaultUnstructuredBuilderChain.invoke` 里，而且写在 reader 与 splitter 都跑完之后：先把整份文档读成 chunk、切分，再逐个比对 `chunk.hash_key` 是否在 `processed_chunk_keys` 里。结构化链与领域注入链走的是基类 `KAGBuilderChain.invoke`，那条路径根本不读 `processed_chunk_keys` 这个参数，它被当作普通 `**kwargs` 透传给了 `build()` 然后被忽略。也就是说，只有非结构化链享受 chunk 级过滤，另两条链在流式 runner 下和在普通 runner 下没有任何区别。

**它不记录 item 级统计。** 父类构造的 `txt` 检查点配置在子类 `__init__` 里被整段注释掉了，取而代之的是一个 `diskcache` 后端的 `processed_chunks`。结果回收处写 item 级 `graph_stat` 的那几行同样被注释掉了。于是流式路径没有任何地方回答"哪条记录产出了几个节点"。想对账只能去数 `processed_chunks` 里的键，或者去图库里反查。

**它没有背压。** 生成线程把 scanner 吐出的每条记录无条件 `submit` 进进程池，进程池内部队列无界，`futures_map` 也在主进程里随在途任务线性增长。输入来得比处理快时，内存里积压的是全部未完成任务的 `Future`、参数元组（内含整条 item 与一份键集合快照）和结果缓冲，生成线程不会被"慢一点"这件事挡住——它只管往池子里塞。父类的异步路径好歹有 `asyncio.Queue(maxsize=max_concurrency * 10)`，这一页一条现成的背压都没有。

**它不提供异步用法。** 类里只重写了同步 `invoke`，没有重写 `ainvoke`。而父类 `ainvoke` 会引用 `self.checkpointer`，这个属性在子类构造里根本没被赋值（`txt` 检查点那段是注释掉的），所以对流式 runner 调用 `ainvoke` 会在第一处检查点访问时抛 `AttributeError`。流式只能走同步 `invoke` 这一条路，异步与流式在这一版代码里互斥。

### 上下游是谁

- **上游**：`BuilderMain.get_runner` 是唯一写死的入口——它硬编码构造 `BuilderChainStreamRunner.from_config(self.config["kag_builder_pipeline"])`。这意味着经 `BuilderMain` 跑构图永远走流式进程池，上一页的线程池 runner 在这条主路径上根本不会被用到。`get_runner` 只读配置里 `kag_builder_pipeline` 这一个键，键缺失时直接 `KeyError`。
- **上游的协作者**：构造参数里 `scanner` 与 `chain` 都按类型标注由注册装配递归展开。`chain` 展开出的对象在主进程里不会被执行（子类从不调用 `self.chain.invoke`，只调用它的 `to_config()`），它存在的意义是保存一份可供子进程重建的配置。
- **下游**：`ProcessPoolExecutor` 的 worker 进程、每个 worker 内部的 `process_chain` 全局变量、以及主进程持有的 `processed_chunks`（注册名为 `diskcache` 的 `DiskCacheCheckPointer`，落点 `{ckpt_dir}/chain/`）。链的最终出口仍然是 writer 组件写进图库，这一页不碰那一层。
- **与 worker 的接口**：`_init_worker(chain_config, num_threads, register_path)` 是池初始化器，`process(data, data_id, data_abstract, processed_chunk_keys)` 是被提交的静态函数。这两个函数都不能捕获主进程的任何对象——它们只能用参数和全局变量说话。`process_chain` 与 `process_num_threads` 就是这么两个全局变量，声明在模块作用域，用 `global` 语句赋给它们。

<figure class="wiki-viz" data-viz="kag-stream-worker-boundary" data-kind="arch-layers" data-title="主进程生成器、进程池与子进程全局链的边界：配置与键集合过边界，对象本身不过边界"></figure>

## 数据结构长什么样

### 构造参数与父类的差异

子类 `__init__` 的签名是 `(scanner, chain, num_chains=2, num_threads_per_chain=8, register_path=None, **kwargs)`。对照父类，两个差异决定了它的行为边界：

| 参数 | 父类 `BuilderChainRunner` | 子类 `BuilderChainStreamRunner` | 影响 |
|---|---|---|---|
| `max_concurrency` | 有，默认 100，被 `ainvoke` 用 | 没有这个形参 | 配置里写了它会被 `**kwargs` 静默吞掉 |
| `register_path` | 没有 | 有，默认 `None` | 子进程导入自定义模块的目录；缺省时初始化器会抛错 |

父类的 `max_concurrency` 在子类这里被 `**kwargs` 吃掉而无任何报错，这是配置层的一个陷阱：你以为调小异步并发能让流式跑得稳一点，实际上这个旋钮在流式路径上不存在。子类没有调用 `super().__init__`，而是把父类的构造逻辑复制了一遍、删掉 `max_concurrency` 赋值、把 `txt` 检查点段整段注释掉、换成 `diskcache` 检查点，最后多建了一个 `threading.local()` 对象 `self._local`——这个对象在整个类里只出现过这一次赋值，再没被读过，是复制粘贴留下的死代码。

### 两个全局变量的形状

进程池的 worker 是独立进程，函数与闭包在那边不存在，能用的只有进程内的全局状态。子类用两个模块级全局变量承载重建结果：

| 全局变量 | 类型 | 在哪儿赋值 | 在哪儿读取 |
|---|---|---|---|
| `process_chain` | `KAGBuilderChain` | `_init_worker` 里 `from_config` 重建 | 静态函数 `process` 里 |
| `process_num_threads` | `int` | `_init_worker` 的第三个参数 `num_threads` | `process` 里作为 `max_workers` |

这两个变量没有任何类型标注、没有初始化默认值。模块被导入时它们并不存在，只有 `_init_worker` 跑过之后才被写进全局命名空间。`process` 开头先 `global process_chain, process_num_threads` 声明再直接用——如果池的初始化失败在重建链之前（比如 `register_path` 为 `None` 时 `import_modules_from_path` 抛错），进程池会报初始化器异常，`process` 根本没有机会运行；但反过来说，一旦初始化器在别的进程里被以别的方式触发而跳过了赋值，`process` 里的第一次读取就会是 `NameError`。这套"约定全局变量"写法没有防御，正确性完全押在"初始化器一定先于任务运行"这个池契约上。

### futures_map 的形状

主进程收结果靠的是一张普通字典 `futures_map`，键是 `Future` 对象，值是一个三元组：

| 位置 | 内容 | 生成时机 |
|---|---|---|
| `[0]` | `submitted` 提交序号（从 0 开始的计数器先用后增） | 提交时读当前计数器 |
| `[1]` | `item_id` | `generate_hash_id_and_abstract(item)` 算出 |
| `[2]` | `item_abstract` | 同上 |

注意这里的解包顺序有个细节：字典里存的是 `(submitted, item_id, item_abstract)`，回收时解包成 `(submitted_id, item_id, item_abstract)`，然后 `fut.result()` 返回的四元组 `(data, data_id, data_abstract, result)` 又把后三个量覆盖了一遍（`item, item_id, item_abstract, chain_output = result`）。也就是说字典里存的 `item_id` 与 `item_abstract` 在正常路径上根本没被用到——它们被结果里的同名值覆盖了。字典里真正不可替代的只有第一个元素提交序号，而这个序号在回收代码里被解包出来之后也没有任何用途（没有按序号排序、没有按序号写日志）。`futures_map` 存在的唯一不可替代的价值是：它把 `Future` 对象和"暂时还没回收"这个状态绑定在一起，让主线程的轮询循环知道还有哪些任务在途。

### processed_chunks 检查点的形状

`processed_chunks` 是一个 `diskcache` 后端的检查点，构造配置是 `{"type": "diskcache", "ckpt_dir": os.path.join(self.ckpt_dir, "chain"), "rank": ..., "world_size": ...}`。它层层落到 `DiskCacheCheckPointer`：`open()` 返回一个 `diskcache.Cache`（目录即 `ckpt_dir`，`shards=8`），`write_to_ckpt(key, value)` 就是 `Cache.set(key, value, retry=True)`，`keys()` 返回 `list(self._ckpt.iterkeys())`——注意它返回的是一个 `list`，不是集合；`exists` 是 `key in self._ckpt`；`size` 是 `len`。写入约定是 `write_to_ckpt(k, k)`：键与值都是 chunk 的 `hash_key` 本身，值没有任何信息，它只是一个"这个键出现过"的占位。

这个形状决定了两个成本。**第一，`keys()` 是全量扫描。** 每次提交任务时，生成线程都调用一次 `self.processed_chunks.keys()`，把全部已处理键枚举成一个列表再打包成任务参数发给 worker。处理过的 chunk 越多，每次提交的枚举成本越大，总成本是提交次数乘以键集合大小，也就是近似二次增长。**第二，键集合随任务参数在进程间传输。** 每份任务参数里都带着一份提交时刻的键集合快照，进程池用 pickle 把它序列化过去，键越多单份任务越大。快照的设计保证了某个任务看到的是"提交那一刻已经落盘的集合"，但也意味着同一时刻在途的两个任务互相看不到对方刚写回的键——它们可能对同一个新 chunk 各自处理一遍。

<figure class="wiki-viz" data-viz="kag-stream-futures-map" data-kind="collection-state" data-title="futures_map 中在途任务的集合：键是 Future，值是三元组，生成线程写、主线程轮询回收"></figure>

### 四步推进涉及的状态集合

整个 `invoke` 的生命周期里有四个集合在此消彼长，理清它们才能读懂回收逻辑：

1. **进程池内部队列**：`submit` 进去的任务排队等 worker 认领。生成线程只管往里塞，不管队列长度。
2. **`futures_map`**：主进程视角的"已提交未回收"集合。生成线程往里加，主线程轮询回收时往里删。
3. **`processed_chunks` 磁盘集合**：落盘的已处理 chunk 键。只在主线程回收结果时增加，worker 进程不写它（worker 进程里根本没有这个对象的句柄，它写的是各组件自己的检查点）。
4. **图库**：链真正的产出地。writer 组件在 worker 进程里把子图写进去，主进程对这一步无感知。

这四个集合的更新者各不相同：队列由进程池管理，`futures_map` 由两个线程交替写（靠 GIL 保证不撕裂），`processed_chunks` 只由主线程串行写（所以不需要锁），图库由 worker 进程写。唯一跨集合的搬运是回收结果时那一步：结果从进程池回来 → 计数 → 把 dict 键搬进 `processed_chunks`。

## 怎么实现的

### 第一步：构造期只建 diskcache 检查点，不建 txt 检查点

子类 `__init__` 前半段与父类逐行同构：存 `scanner` 与 `chain`、把 `num_chains` 与 `num_threads_per_chain` 存成实例属性、从 `**kwargs` 里取任务标识 `task_id`、用 `KAGConfigAccessor.get_config(task_id)` 取全局配置、把 `ckpt_dir` 存下来。分叉点在检查点构造这一段。父类在这里建 `txt` 后端的 `self.checkpointer`，子类把这整段原样注释掉（注释里还保留着构造参数的原形），另起一个 `diskcache` 后端的 `self.processed_chunks`，目录拼成 `os.path.join(self.ckpt_dir, "chain")`，仍然带 `rank/world_size` 分片参数。

这一注释一替换有三个直接后果，后面几步都会反复碰到它们。其一，子类实例没有 `checkpointer` 属性，任何走父类逻辑的代码（比如继承来的 `ainvoke`）第一次碰检查点就抛 `AttributeError`。其二，没有 item 级的完成日志，流式路径产出的任何记录都不留统计痕迹。其三，`processed_chunks` 的目录叫 `chain`，与组件级检查点的子目录（默认取组件类名）同级——目录树上它看起来就像"链这个组件"的检查点，其实它记的是 chunk 键集合，两回事。

`self._local = threading.local()` 在构造末尾被创建，之后整个文件再没有任何地方读它。它是父类构造被复制过来时顺手带上的残留，不参与任何逻辑。

### 第二步：BuilderMain 硬编码走流式入口

主路径的构造不在 runner 里，而在 `BuilderMain.get_runner`：

```python
def get_runner(self):
    return BuilderChainStreamRunner.from_config(self.config["kag_builder_pipeline"])
```

两行代码包含三个硬编码。其一，类写死：永远是流式版，配置里没有"选 runner 类型"的余地，想走父类线程池版只能绕开 `BuilderMain` 自己构造。其二，配置键写死：只读 `kag_builder_pipeline` 这一个顶层键，缺失即 `KeyError`，错误信息只会告诉你这个键不存在，不会提示你配置树长什么样。其三，构造方式写死：走 `from_config` 全量展开，意味着 `scanner` 与 `chain` 的嵌套配置在这一刻被递归装配成活对象，任何一层类型写错都在构造期爆炸，而不是拖到 worker 里。

`BuilderMain.invoke(file_path="placeholder")` 的默认实参是占位字符串 `"placeholder"`，实际调用时传的 `input` 会原样喂给流式 `invoke` 再传给 `scanner.generate`。如果传的是分区字符串（示例里是 `dt=20250225` 这种日期分区键），scanner 自己负责把这个键翻译成查询条件，runner 不关心。

### 第三步：invoke 开头取 chain_config，这一步决定子进程能重建什么

流式 `invoke` 的第一段不是开池，而是把链变成配置：

```python
chain_config = self.chain.to_config()
```

`to_config` 按注册展开的记录把构造参数写回配置树：它从实例上保存的 `__register_type__` 取类型字符串，从构造时记录的参数里逐个取回（跳过 `NonParams` 名单里的项）。这句话有三个必须满足的前提，任何一个不满足，失败都会推迟到子进程里爆发：

- **链必须由 `from_config` 构造出来。** `to_config` 的注释自己就写明了这一点：不是经 `from_config` 实例化的对象，参数写回会不正确。也就是说，手工 `DefaultUnstructuredBuilderChain(reader=..., ...)` 拼出的链喂给流式 runner，子进程重建时参数可能缺失或错位。`BuilderMain` 的路径天然满足这个前提，因为它就是走 `from_config` 的。
- **链的类型必须已注册。** 配置里写的是类型字符串，子进程 `from_config` 按字符串查注册表。类型没注册（比如自定义链类没被导入过）时，子进程在查表那一步就抛键错误，主进程只能从 `fut.result()` 或池的初始化异常里看到 traceback。
- **构造参数必须可序列化成配置树。** 参数里若混着已打开的连接、回调闭包这类活对象，它们写不进配置树，`to_config` 要么丢弃要么产出一个子进程无法还原的值。

这一步还有一个位置上的要点：`to_config()` 在 `try` 块之外执行（`try` 从进程池那一行才开始），所以配置生成失败时异常直接穿透 `invoke`，不会被后面的汇总消息兜住。而真正危险的是它成功但不完整——那种失败要等到子进程重建时才现形，离根因隔了两层进程。

### 第四步：ProcessPoolExecutor + initializer 的开池形态

```python
with ProcessPoolExecutor(
    max_workers=self.num_chains,
    initializer=self._init_worker,
    initargs=(chain_config, self.num_threads_per_chain, self.register_path),
) as executor:
```

三个参数各管一件事。`max_workers` 取 `num_chains`——注意这个名字在父类里是线程池大小，在子类里沿用了同一个名字但含义换成了进程数，配置文件的同一个键在两条路径上控制的是完全不同的资源（线程便宜、进程贵），用同一份配置在两个 runner 之间切换时，`num_chains=8` 的成本不是一个量级。`initializer` 是 `_init_worker` 静态方法，`initargs` 三元组 `(chain_config, num_threads, register_path)` 在每个 worker 进程启动时被调用一次。

进程池的契约是：初始化器在每个 worker 上跑一次，抛异常就让那个 worker 变成故障状态，后续提交的任务要么报错要么被池标记为损坏。初始化器失败不在这段 `with` 的 `try` 里被特殊处理，它表现为池不可用——调用方能看到的只是 `executor.submit` 之后某个 future 的异常，或者池在等任务完成时挂住。排障时要意识到：初始化器是每个进程各跑一份，同一个配置错误会在每个 worker 里各炸一次，只是主进程先看到第一个。

### 第五步：_init_worker 的两步——先注册模块，再重建链

```python
@staticmethod
def _init_worker(chain_config, num_threads, register_path):
    global process_chain, process_num_threads
    logger.info(f"jincheng__register_path: {register_path}")
    import_modules_from_path(register_path)
    process_chain = KAGBuilderChain.from_config(chain_config)
    process_num_threads = num_threads
```

顺序不能反。`import_modules_from_path(register_path)` 这个函数的契约是：把 `register_path` 指向的目录当成一个顶层包，追加到 `sys.path`，`importlib.import_module` 导入包本身，再用 `pkgutil.walk_packages` 递归导入全部子模块，导入的副作用就是模块里所有 `@register` 装饰器执行、类登记进注册表。自定义组件类只有在这一遍导入在子进程里执行过之后，注册表里才有它的名字，`from_config` 的查表才可能命中。

这一步的细节有两个坑。**其一，`register_path` 默认是 `None`，而 `import_modules_from_path` 一进来就做 `os.path.abspath(os.path.normpath(path))`，对 `None` 直接抛 `TypeError`**（`normpath` 需要字符串路径）。也就是说，`register_path` 不给一个真实目录路径时，这个 runner 连初始化都过不去——它不是"没有自定义模块就不导入"，而是"必须给路径"。给单文件模块路径也会错位：该函数按包目录处理路径，给一个 `.py` 文件路径时包名会取成文件名，`import_module` 多半找不到这个包。这意味着自定义组件的交付形态被定死了：必须是目录下的包，模块文件放进包里，`register_path` 指向包的父目录或包目录本身（函数内部按最后一个路径分隔符拆模块路径与包名，自己拼出正确位置）。

**其二，日志那一行写的是 `jincheng__register_path: ...`。** 这是残留在生产代码里的调试行（`jincheng` 疑似开发者标识），每启动一个 worker 就打一行。它不影响功能，但它会在每个 worker 启动时往日志中心写一条无上下文的记录，排障时别被它误导——它只打印路径值，不打印成功与否。

两步之后，`process_chain` 与 `process_num_threads` 成为该 worker 进程的全局状态。它们在进程生命周期内只被初始化器写一次，被该进程后续每个任务读。进程池回收 worker 时（任务数达上限触发进程轮换的配置下）新进程会重新跑初始化器，重新导入模块、重新重建链——重建的开销包括连各个组件的外部服务（图库客户端、模型配置校验等），这笔开销在进程轮换时全额重付。

<figure class="wiki-viz" data-viz="kag-stream-init-steps" data-kind="step-machine" data-title="register_path→from_config→invoke 的推进：先导入注册、再按配置重建链、最后任务才在 worker 里跑"></figure>

### 第六步：生成线程 submit 时带上 processed_chunks.keys() 快照

池开好之后，`invoke` 在池内部定义了一个生成函数并把它丢进守护线程：

```python
def generate_items():
    for item in self.scanner.generate(input):
        try:
            item_id, item_abstract = generate_hash_id_and_abstract(item)
            fut = executor.submit(
                BuilderChainStreamRunner.process,
                item, item_id, item_abstract,
                self.processed_chunks.keys(),
            )
            nonlocal submitted
            futures_map[fut] = (submitted, item_id, item_abstract)
            submitted += 1
        except Exception:
            traceback.print_exc()
            continue
```

四个参数各走一条过界通道：`item` 是这一条原始记录（路径字符串或 dict），`item_id` 与 `item_abstract` 是提前算好的键与摘要，`processed_chunk_keys` 是此刻 `keys()` 的全量列表。

逐词看这段有三处值得停一下。

**其一，`self.processed_chunks.keys()` 在生成线程里被调用。** 它读的是磁盘上 `diskcache` 的键全集（实现是 `list(self._ckpt.iterkeys())`，一次遍历全部键）。生成线程与回写检查点的主线程并发：主线程刚 `write_to_ckpt` 完的一批键，可能被这一份快照恰好包含，也可能因为时序差一拍而不包含——快照语义是"提交时刻的近似视图"，不是精确视图。两个几乎同时提交的任务可能拿到几乎相同的键集合快照，结果是对同一个新 chunk 各自跑一遍抽取，图库侧靠 writer 的检查点与 upsert 幂等兜底，不会写出两份矛盾数据，但计算被重复了。

**其二，`submit` 失败被吞掉继续。** 生成函数把整段包在 `try/except Exception` 里，算 id 抛错、提交进池抛错（比如池已关闭）、存字典抛错，全部只打 traceback 然后 `continue`。这一条记录从此消失：没有 `futures_map` 条目、没有 `submitted` 计数（计数在存字典之后才加，抛错在它之前发生时计数也不增）。汇总消息里的 `submitted` 因此是"成功提交数"，不是"scanner 产出数"，两者对不上时没有任何对账手段。

**其三，`item` 的跨进程序列化成本是隐性的。** `item` 若是 dict（比如一行 CSV 记录的完整字段），它会被 pickle 进任务队列发往 worker；若是路径字符串，则只有字符串过去，worker 进程再用该路径去读文件。前者要求 item 可 pickle（自定义类实例若不可 pickle 会在提交时抛 `PicklingError`，被上面的 `except` 吞掉，表现为"这批记录莫名其妙全丢了"）。

### 第七步：process 静态函数在 worker 里跑链，把结果原样带回

```python
@staticmethod
def process(data, data_id, data_abstract, processed_chunk_keys):
    try:
        global process_chain, process_num_threads
        result = process_chain.invoke(
            data,
            max_workers=process_num_threads,
            processed_chunk_keys=processed_chunk_keys,
        )
        return data, data_id, data_abstract, result
    except Exception:
        traceback.print_exc()
        return None
```

这是任务的真正执行体。它不读任何主进程状态——`self` 不存在，方法没有实例。`process_chain` 来自初始化器写入的全局变量，`process_num_threads` 同理。`invoke` 的形参列表里 `processed_chunk_keys` 作为关键字参数传进链，链的 `invoke` 签名是 `(file_path, max_workers=10, **kwargs)` 形态：`data` 按位置绑到 `file_path` 上（形参名与内容不符，实际装的是 scanner 给出的 item），`processed_chunk_keys` 落进 `**kwargs`，再在 `build(file_path=..., **kwargs)` 时被透传（第八步详述）。

异常处理与父类如出一辙：`except Exception` 打印 traceback 后 `return None`。这个 `None` 本身不携带任何信息——是哪个组件抛的、抛了什么类型，主进程只看到一段打到子进程 stderr 的 traceback 然后未来拿到 `None`。配置错误（比如子进程里某个组件构造缺参）走这条路的后果是该任务静默失败、主线程不计数、读者只能从子进程日志里考古。

返回的四元组 `(data, data_id, data_abstract, result)` 与父类完全同构：前三个是入参的回显，第四个是链的最终输出列表。`result` 里每个元素是什么类型，取决于链的最后一个节点返回什么——内置三条链的 writer 出口统一是被 `BuilderComponentData` 包装过的子图列表（第九步会讲主进程对这个包装的实际处理，结论是它不适应本类的回收逻辑）。

这个静态函数还有一个签名上的硬约束：`ProcessPoolExecutor` 对任务函数的要求是可 pickle 的模块级函数，带 `self` 的绑定方法或闭包在 spawn 语义下传不过去，`fork` 语义下侥幸能传但语义不稳定。作者把 `process` 写成 `@staticmethod` 正是为了过这道序列化关——这是它不用 `self` 的全部原因，也是为什么 `processed_chunk_keys` 必须以参数形式传入而不是从实例上读。

### 第八步：processed_chunk_keys 只被非结构化链消费，且在 reader/splitter 之后才过滤

任务在 worker 里调用 `process_chain.invoke(data, max_workers=..., processed_chunk_keys=...)`。这一步对三条内置链分叉成两个世界：

- **非结构化链**（`DefaultUnstructuredBuilderChain`）有自己重写的 `invoke`。它先完整跑 reader（按文件格式解析成 chunk 列表），再跑 splitter（切分），然后才从 `kwargs` 里把 `processed_chunk_keys` 取出来（取不到时默认空集合），逐个比对 `chunk.hash_key`，不在集合里的进 `filtered_chunks`，在的计数后丢弃。同一位置还打一条调试日志汇总这次的总数、已查点数、待处理数。
- **结构化链与注入链**走基类 `KAGBuilderChain.invoke`。基类的 `invoke` 把 `**kwargs` 原样传给 `self.build(file_path=..., **kwargs)`，而两条链的 `build(self, **kwargs)` 只用 `self.mapping`/`self.external_graph` 与 `self.writer` 这些构造期存下的组件拼链，`**kwargs` 里的 `processed_chunk_keys` 无人读取，直接被丢弃。同样没有过滤的还有任何走基类 `invoke` 的自定义链。

这引出本页最核心的一条事实断言：**"已处理 chunk 不重复抽取"这个承诺只对非结构化链生效，而且它的生效位置在 reader 与 splitter 之后**。被过滤掉一个 chunk 之前，这个 chunk 已经被完整读取与切分了——重复的是解析与切分这两段（对大 PDF 是真金白银的 CPU），被省掉的只有 extractor 一直往后的段。重跑一批文档的实际成本因此是"重读重切但不重抽"，不是"近乎免费"。过滤日志里那句 `Total chunks / Checkpointed / Pending` 是唯一能告诉你这次到底跳过了多少的线索，而且它在 `logger.debug` 级别，默认日志配置下看不见。

还有一个位置细节：`filtered_chunks` 进的是 worker 内部的一个线程池，`run_extract` 对每个 chunk 依次跑 extractor、vectorizer、post_processor、writer 四段（每段不存在就跳过）。每段的 `execute_node` 都按 `node.invoke(item, key=input_key)` 调用，其中 `input_key` 是 chunk 的 `hash_key`——这个键沿链继承到 writer，writer 靠它写自己的组件级检查点（命中就返回空列表跳过写图）。这条组件级检查点链与 `processed_chunks` 是两套独立机制：前者在 worker 进程内按 chunk 挡 writer 的重复写，后者在主进程外按 chunk 挡整链的重抽。两套机制键相同、位置不同、挡的阶段不同，重跑时实际是两道关叠在一起挡。

### 第九步：回收循环轮询 futures_map，计数分支对包装类型不敏感

主线程的回收是一段忙等轮询：

```python
while gen_thread.is_alive() or futures_map:
    done_futures = [fut for fut in list(futures_map.keys()) if fut.done()]
    for fut in done_futures:
        submitted_id, item_id, item_abstract = futures_map.pop(fut)
        result = fut.result()  # 失败时 traceback 后 continue
        if result is not None:
            item, item_id, item_abstract, chain_output = result
            ... 计数与回写 ...
    if not done_futures:
        time.sleep(0.1)
```

循环条件需要两个都假才退出：生成线程死了（scanner 耗尽或抛错退出）且在途字典清空。`fut.done()` 逐个探活、收集本轮已完成的、批量处理。没有完成时 `time.sleep(0.1)` 让出这一拍，避免忙等把一个核跑满。注意 `time` 是在函数内 `import time` 的——模块顶部没有这行导入，循环体内每次走这条分支都做一次局部导入查找，实际被 `sys.modules` 缓存住不产生文件 IO，但它是个应当在顶部写明而写在了循环里的坏味道。

回收到手的结果处理是这一页最需要逐字读的一段：

```python
num_nodes, num_edges, num_subgraphs = 0, 0, 0
for item in chain_output:
    if isinstance(item, SubGraph):
        num_nodes += len(item.nodes)
        num_edges += len(item.edges)
        num_subgraphs += 1
    elif isinstance(item, dict):
        for k, v in item.items():
            self.processed_chunks.write_to_ckpt(k, k)
            if isinstance(v, SubGraph):
                num_nodes += len(v.nodes)
                num_edges += len(v.edges)
                num_subgraphs += 1
success += 1
pbar.update(1)
pbar.set_description(f"Processed: {success}/{submitted}")
```

先说规划与源码对不上的地方，这是本页自审抓到、必须纠正的一处：流程规划说"结果里每个键写进 `processed_chunks`"，源码的事实是，回写只发生在 `isinstance(item, dict)` 这一支里，每个 `dict` 的每个键值对都执行 `write_to_ckpt(k, k)`（值与键相同，不看值类型），然后才判断值是不是 `SubGraph` 来计数。

再说这段逻辑对默认运行形态的实际后果。内置链的 writer 出口返回的是 `BuilderComponentData` 包装的子图列表（组件的 `invoke` 统一包装，writer 自身也显式做这个包装），而这一段回收代码**没有像父类那样先脱壳**（父类有 `if isinstance(item, BuilderComponentData): item = item.data`，子类这一段没有）。于是对默认链条的正常产出来讲，`item` 既不是 `SubGraph` 直接实例、也不是 `dict`，两个分支都不命中：三个计数永远是零，`processed_chunks` 永远不被这个循环写入。一个例外细节：若链的最后一个节点恰好是 writer 的检查点命中路径，它返回的是空列表 `[]`，循环同样零命中。再有一种情形是链的输出里混入了自定义组件返回的裸 `dict`（比如某个 post_processor 的透传），那一条能命中 dict 支并写键；但它写的键是那个 dict 的任意键，未必是 chunk 的 `hash_key`。换言之，**`processed_chunks` 的回写在这条默认路径上近乎死代码**——它记的键集合不会增长（除非链恰好吐 dict），它在概念上承诺的"子进程据此跳过已抽 chunk"，在默认配置下没有任何数据源在喂它。第八步那套过滤逻辑因此在重跑时看到的几乎总是空集合（除非上一轮有别的东西写过这个检查点，比如人工写入或另一条走 dict 出口的链）。这一点与流程图规划里"stream 路径把 keys() 传给子进程从而避免重复抽取"的表述不一致，规划描述的是意图而非代码行为，以源码为准。

还有一个计数口径问题：`success += 1` 与 `pbar.update(1)` 在 `result is not None` 分支内无条件执行，哪怕 `chain_output` 是空列表（所有 chunk 被过滤掉时非结构化链返回空列表）也算成功。这是对的语义——"这条记录的活干完了，结论是无需再干"——但它意味着进度条的 `success/submitted` 分子计入了纯过滤命中、零产出的记录，看进度条估算产出会高估。

### 第十步：退出条件、汇总与关池顺序

循环退出后，`with ProcessPoolExecutor(...) as executor` 块退出，进程池的 `__exit__` 等所有 worker 收尾（`shutdown(wait=True)` 语义），这一步会等还在跑的任务自然完成——只不过它们的完成结果再也没人回收了（回收循环已经退出）。主线程随后走汇总段：

```python
CheckpointerManager.close()
msg = f"Done processing stream. {success} successfully processed out of {submitted} submitted tasks. ..."
print(msg)
```

`CheckpointerManager.close()` 关掉进程内全部检查点实例并清空缓存，`processed_chunks` 是其中之一——它持有的 `diskcache.Cache` 句柄在此关闭，磁盘上的数据因为 `write_to_ckpt` 是即时 `set` 而不依赖这次关闭，所以关闭只是释放句柄不是落盘动作。进程内第二次调用这个 runner 的 `invoke` 时，`self.processed_chunks` 仍指向那个已关闭的对象（对象的引用没有被重新查询），写检查点会落到已关句柄上——与父类"一个进程只跑一次构建"那个隐含假设完全同源，子类没有把它修复，只是换了个检查点名字。

吞异常的形态也值得看：整个池块包在一个 `try` 里，只单独抓两个分支——`KeyboardInterrupt` 时打一句"Interrupted by user. Saving progress..."，其他异常打 traceback。Ctrl-C 时的实际时序是：轮询循环收到中断 → 异常穿透 `with` 退出（池等待窗口内在途任务跑完后丢弃结果）→ 下面 `except KeyboardInterrupt` 只做打印 → 继续走关检查点与汇总。也就是说被中断时" Saving progress..." 这句话的"保存进度"指的其实只是让在途任务在 worker 里跑完（图可能已经写了、chunk 键可能没回写），不是把进度可靠地记下来——这跟它的字面承诺有差距，按下 Ctrl-C 之后重跑的跳过效果取决于 worker 里组件级检查点与图库的幂等性，不取决于这一页的检查点。

生成线程是 `daemon=True`，主线程退出时它被直接终止。这一页没有给生成线程与主线程之间的取消握手留任何通道：想停流只能靠 Ctrl-C 触发主循环的中断，生成线程还在往池里塞的任务同样只会被池的关闭流程一并等掉或丢弃。

<figure class="wiki-viz" data-viz="kag-stream-chunk-filter" data-kind="state-diff" data-title="processed_chunks 键传入前后的 chunk 过滤差异：非结构化链在 reader/splitter 之后过滤，另两条链不读这个参数"></figure>

## 一次操作里数据怎么变

走一个具体例子：目录 scanner 持续供两份文档 `a.pdf`、`b.pdf`，链是默认非结构化链（reader→splitter→extractor→vectorizer→writer），`num_chains=2`，`num_threads_per_chain=4`，`register_path` 指向放自定义包的目录，`ckpt_dir` 下 `chain` 子目录里 `processed_chunks` 已有前一日留下的 `chunkK1` 一个键。

| 步 | 动作 | 手上是什么 | 关键结果 |
|---|---|---|---|
| 1 | `BuilderMain.get_runner` | `kag_builder_pipeline` 配置子树 | `from_config` 展开成流式 runner，递归装配 scanner 与链 |
| 2 | 构造期 | `processed_chunks` 的 `diskcache` 配置 | 建 `DiskCacheCheckPointer`，目录 `{ckpt_dir}/chain/`，已有键 `chunkK1` |
| 3 | `invoke` 入口 | 主进程的链对象 | `chain.to_config()` 得出配置树，链对象从此只当配置出处 |
| 4 | 开池 | `ProcessPoolExecutor(2, initializer=_init_worker)` | 两个 worker 启动，各自跑初始化器 |
| 5 | worker 初始化 | `register_path` 目录与配置树 | 先递归导入自定义包注册类型，再 `from_config` 重建链到全局 `process_chain` |
| 6 | 生成线程第一拍 | `a.pdf` 路径字符串 | 算 `item_id/abstract`，快照当前 `keys()`（含 `chunkK1`），submit 给 worker 1，`futures_map` 记一条（序号 0） |
| 7 | 生成线程第二拍 | `b.pdf` 路径字符串 | 再快照一次 `keys()`（此时结果未回，仍只有 `chunkK1`），submit 给 worker 2，序号 1 |
| 8 | worker 1 执行 | `a.pdf` 的 item 与键集合快照 | reader 解析、splitter 切出三块，其中一块 `hash_key` 等于 `chunkK1` 被过滤，剩下两块进链内线程池抽取写图 |
| 9 | worker 2 执行 | `b.pdf` 的 item 与几乎相同的键快照 | 三块全是新的，全部抽取；若与 `a.pdf` 有重复 chunk，它看不到 worker 1 正在处理的那一块，会重复抽一次 |
| 10 | 主线程轮询回收 | 两个已完成的 future | 逐个 `fut.result()` 拿到四元组，`chain_output` 是 `BuilderComponentData` 包装的子图列表 |
| 11 | 回收计数 | 第 10 步的结果列表 | 每个元素既非裸 `SubGraph` 也非 `dict`，计数分支零命中，三个统计数保持 0，`processed_chunks` 未被写入（见第九步分析） |
| 12 | 成功计数 | `success` 与 `submitted` | 两条记录结果均非 `None`，`success` 加到 2，进度条显示 `Processed: 2/2`，但产出节点数无处可查 |
| 13 | 生成线程收尾 | scanner 耗尽 | 线程结束，`futures_map` 在两条回收后清空，轮询循环退出 |
| 14 | 关池与汇总 | 进程池上下文 | 等 worker 收尾，关全部检查点，打印「2 successfully processed out of 2 submitted」 |

三点值得留意。

**第一，第 8 步过滤的时机在 reader 与 splitter 之后，第 6、7 步的快照却在提交时就发了出去。** 这意味着同一份文档的解析与切分每次重跑都要重做一遍，被跳过的只是抽取段。这个开销结构和上一页组件级检查点"跳过整段 _invoke"的粗粒度不同——这里的粒度更细，但触发得更晚。

**第二，第 11 步的零命中不是这份文档的异常，而是默认链形态的常态。** 读者如果在示例里照着回收代码去数节点，会永远数到零。真正记录了产出的地方在图库和各组件的 `diskcache` 里，不在这一页的检查点里。

**第三，第 12 步的成功计数与产出无关。** 一条记录的 chunk 若全被过滤，`chain_output` 为空列表，仍然计一次成功。这与父类"返回 None 才不算成功"的口径一致：成功指的是链跑完了，不是图写出来了。

## 关键取舍

### 取舍一：只传配置不传对象，换跨进程序列化的确定性

备选做法是把链对象直接 pickle 发给 worker（`ProcessPoolExecutor` 在 fork 语义下甚至能共享内存）。作者没有这么选，而是 `to_config` 再 `from_config`。代价是主进程那条链白构造一遍（装配开销付两次）、运行时临时状态在子进程里全丢、且 `to_config` 对手工构造的链并不保证完整。收益是三条：子进程里链的形态只由配置决定，主进程与子进程装配的隔离性可验证；在 spawn 语义（Windows 默认）下这一路是唯一可行的，因为对象传不过去、配置字典能传过去；自定义类型在子进程里靠同一套注册机制复活，不需要额外的类型搬运协议。用"双次装配的开销与配置完整性的苛刻前提"换掉"跨平台可运行与装配一致性"——对一个要同时跑 Linux 服务器和开发者 Windows 机器的框架，这个交换是成立的。

### 取舍二：每任务带全量键快照，换无状态 worker 的简单性

备选做法是让 worker 自己去读 `processed_chunks`（每个 worker 维护一个缓存按需查），或用共享内存维护一个实时集合。作者选择在每次 `submit` 时把 `keys()` 全量打包进任务参数。代价是提交时全量枚举一次的成本（近似二次增长）、每份任务参数随键数增长、且并发任务之间互相看不到刚写回的键。收益是 worker 完全无状态：任务函数是纯静态函数，参数自包含，不依赖任何跨进程共享状态，进程池的任何调度顺序下结果都可复现（除重复抽取外）。无状态让这一层代码短到可以一眼读完——代价全在规模上付（键多了就慢），不在正确性上付。

### 取舍三：生成线程无界提交，换流式代码的极简循环

备选做法是父类异步路径那种带容量上限的队列：生成线程被在途数挡住。作者没有加任何背压，生成线程无条件 `submit`，回收靠主线程轮询。代价是内存随在途任务数线性增长（每任务一份键快照是放大器）、scanner 远快于抽取时积压无上限。收益是生成与处理彻底解耦，主循环只写了一个 `while` 轮询，生成函数的职责只剩"拉一条、算 id、提交、记字典"。对"数据持续到达但总量有限"的流式场景（监听目录、分区增量）这个交换成立，因为总量有上界；对真正无界的源（消息队列长流），这一页的实现会在积压上先死掉，需要在 scanner 侧或提交侧另加闸门。

## 边界与常见误解

**误解一：以为 `processed_chunks` 会随处理自动变大。** 实际在默认链形态下不会。回写只发生在结果元素为裸 `dict` 的分支，而内置链的出口是 `BuilderComponentData` 包装的子图，既非裸子图也非字典，两个分支都不命中。指望它靠主流程自己长大记满所有 chunk 键，结果是键集合停在初始值，第八步的过滤在重跑时等于没开。

**误解二：以为三条内置链都能享受 chunk 过滤。** 实际只有非结构化链重写的 `invoke` 读 `processed_chunk_keys`。结构化链与注入链走基类 `invoke`，该参数经 `**kwargs` 透传给 `build()` 后被忽略，过滤逻辑一行不执行。给这两条链配流式 runner 得到的是纯进程池加速，没有任何跳过语义。

**误解三：以为 `register_path` 不填就跳过自定义模块导入。** 实际初始化器无条件调用 `import_modules_from_path(register_path)`，而该函数对 `None` 在路径规范化时直接抛 `TypeError`。不配 `register_path` 时 worker 初始化必然失败，表现为池不可用。想用流式 runner 必须给一个真实存在的包目录路径，哪怕包里什么自定义类都没有。

**误解四：以为主进程里的链在跑。** 实际主进程从不调用 `self.chain.invoke`，只调用 `to_config()` 把它变成配置。给链挂任何运行时钩子（比如调试时改实例属性）都不会进子进程。子进程里跑的是按配置重新装配的链，与主进程对象除了形态相同外没有任何状态共享。

**误解五：以为 `num_chains` 在两条 runner 里是同一含义。** 在父类里它是线程池大小，在子类里它是进程数。同一个配置值换 runner，资源成本跳一个量级（线程几十 KB、进程几十 MB 加装配开销）。调参时必须按当前 runner 的含义理解这个数字。

**误解六：以为 Ctrl-C 的「Saving progress...」真的把进度存下来了。** 中断时在途任务的结果无人回收，`processed_chunks` 的回写根本没机会执行；图与组件级检查点最近写到哪一步取决于 worker 跑到哪一步。这一句话只是安抚文案，重跑的实际跳过效果靠的是 writer 的组件级幂等，不是这一页的检查点落盘。

**误解七：以为流式 runner 可用 `ainvoke`。** 子类没有重写 `ainvoke`，而父类的 `ainvoke` 在第一处就访问 `self.checkpointer`——这个属性在子类构造里被注释掉根本没建。调用 `ainvoke` 得到的不是流式加速，而是 `AttributeError`。流式只能用同步 `invoke`。

**误解八：以为回收计数框住了产出量。** 三个计数只数裸 `SubGraph` 元素与字典里的裸子图值，`BuilderComponentData` 包装的子图不脱壳就全漏过。进度条的 `success/submitted` 之外没有任何可靠的产出计数，想知道写了多少只能查图库或对组件检查点。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `kag/builder/runner.py` | `BuilderChainStreamRunner` | 子类本体：进程池、生成线程、轮询回收 |
| `kag/builder/runner.py` | `_init_worker` | worker 初始化：导入自定义模块、按配置重建链到全局变量 |
| `kag/builder/runner.py` | `process` | worker 任务体：以静态函数调全局链，异常吞成 `None` |
| `kag/builder/runner.py` | `invoke` | 流式主循环：开池、生成线程、轮询回收、计数回写 |
| `kag/builder/runner.py` | `generate_hash_id_and_abstract` | 提交前算 item 键与摘要 |
| `kag/builder/main_builder.py` | `BuilderMain` | 硬编码走流式 runner 的装配入口 |
| `kag/builder/main_builder.py` | `get_runner` | 只读 `kag_builder_pipeline` 键构造 runner |
| `kag/builder/default_chain.py` | `DefaultUnstructuredBuilderChain` | 唯一消费 `processed_chunk_keys` 的内置链 |
| `kag/builder/default_chain.py` | `DefaultStructuredBuilderChain` | 走基类 invoke、不读过滤参数的结构化链 |
| `kag/builder/default_chain.py` | `DomainKnowledgeInjectChain` | 走基类 invoke、不读过滤参数的注入链 |
| `kag/builder/default_chain.py` | `invoke` | 基类与非结构化链各自的过滤位置（类级重写分叉点） |
| `kag/common/checkpointer/bin_checkpointer.py` | `DiskCacheCheckPointer` | `processed_chunks` 的后端实现类 |
| `kag/common/checkpointer/bin_checkpointer.py` | `write_to_ckpt` | 键值同存的写入约定（`set(key, value, retry=True)`） |
| `kag/common/checkpointer/bin_checkpointer.py` | `keys` | 全量枚举键（`iterkeys` 转列表）供提交快照 |
| `kag/interface/builder/builder_chain_abc.py` | `KAGBuilderChain` | 子进程重建用的链基类 |
| `kag/common/registry/utils.py` | `import_modules_from_path` | 子进程递归导入包注册自定义类型 |
| `kag/common/checkpointer/base.py` | `CheckpointerManager` | 配置哈希缓存与全局关闭 |
| `kag/interface/builder/base.py` | `BuilderComponentData` | 默认链出口的包装形态，回收脱壳缺位即漏计 |

注：上表中 `KAGBuilderChain` 与 `CheckpointerManager`、`BuilderComponentData` 三条是为定位机制引用的跨页符号；页面 front-matter 的 `refs` 只收本页核心五条文件，逐条核对见同步后的 manifest。

## 参考

- [KAG 官方仓库](https://github.com/OpenSPG/KAG)：本文所有符号的出处，`kag/builder/runner.py` 后半即流式子类全貌。
- [concurrent.futures 文档](https://docs.python.org/3/library/concurrent.futures.html)：`ProcessPoolExecutor` 的 `initializer/initargs` 契约、任务函数可 pickle 的要求、池关闭时等待在途任务的语义。
- [multiprocessing 文档](https://docs.python.org/3/library/multiprocessing.html)：start method 差异（fork 与 spawn）决定对象传递与全局变量的可用形态。
- [diskcache 项目文档](https://github.com/grantjenirvin/python-diskcache)：`Cache` 的分片、键枚举与 `retry` 写入语义，`processed_chunks` 后端即此。

## 与主核 / AI 的关系

流式 runner 的三处设计在任何跨进程批处理里都会重演，对照五条：

1. **跨进程只传可序列化描述（配置/参数），不传活对象。** 对象状态要在对岸成立，必须有一条与活对象等价的描述通道（这里是 `to_config` 与 `from_config`）。设计跨进程接口时先画出这条通道在传什么，传不出去的东西别在对岸假设存在。
2. **初始化器是远程代码的安装点，必须自包含环境重建（导入、注册、装配）。** 主进程能用的东西（已注册类型、全局连接）默认不在在对存在。初始化要幂等、要能对任意新进程从零复现。
3. **快照优于共享，但快照要付全量成本。** 每次提交带一份键集合快照让 worker 无状态，代价是随集合增长的枚举与传输。集合大了就该换按需查或分片，而不是默认无状态一直好用。
4. **无背压的流式只适用于总量有界的流。** 生成与处理解耦很简单，积压风险随之而来。总量无界的源必须在入口加一道闸（队列容量、许可数），否则内存先于吞吐死掉。
5. **外部可见计数必须数脱壳后的真实类型。** 本页回收漏掉包装类型导致计数归零，进度条却正常。结果在跨层传递中被包装是常态，统计代码要对每一种出口形态显式表态，不认识的类型至少记日志。