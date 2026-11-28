---
project: tgi
feature: cache
title: KV 缓存
page_type: feature
schema_version: 1
refs:
  - path: server/text_generation_server/cache.py
    symbols: [Cache]
---
## 一句话职责

两块内容：一是按 batch id 存取「正在生成的批次」的容器，二是注意力所用的分页 KV 缓存本身。

## 机制是什么

**TGI 的「缓存」其实是两个完全不同的东西，名字容易让人混淆。**

**第一个是 `Cache`（`server/text_generation_server/cache.py`，只有 34 行）**——**它是一个「正在运行的批次的登记表」**：

```python
class Cache:
    def __init__(self):
        self.cache: Dict[int, B] = {}
```

**「`Dict[int, B]` 按 batch id 索引」**——**每个正在生成的请求对应一个 batch 对象**。

**这个 `Cache` 解决的其实是一个「会话状态问题」**：**HTTP/GRPC 的流式请求会断开重连**（**客户端超时、网络抖动**），**但生成不能停**。**TGI 的做法是：请求断开时批次继续跑，结果存在 `Cache` 里；客户端重连时带着 batch id 来取**。

**这实际上是「服务端侧的会话状态」**——**与数据库的「会话状态存在服务端的会话上下文里」完全同构**。

**第二个是分页 KV 缓存**（`layers/attention/kv_cache.py`，325 行）——**这是注意力真正用的那块显存**。

**分页 KV 的核心思想来自 vLLM 论文**：**把 KV cache 切成固定大小的块，序列按块取用**。

**「为什么要分页」？** **因为变长序列会让连续分配浪费显存**：

- **如果每个序列独占一段连续显存**，**两个长度分别是 100 和 101 的序列会占 200 个槽位，实际只用了 201**——**这不算太糟**；
- **但如果每个序列按最大长度预留**，**长度 100 的序列要占 1000 个槽位**——**浪费 90%**；
- **更糟的是「先来先占」会导致碎片**——**新请求找不到足够大的连续区域就失败**。

**分页的解法是「按块分配 + 块表映射」**：**每个块固定大小（比如 16 个 token），序列需要几个块就分配几个块，物理位置可以任意**。

**这与操作系统的虚拟内存页、PostgreSQL 的表空间段是同一思想**。

## 怎么实现的

**`Cache` 的五个方法都很短，但每个都对应一个真实需求**：

```python
def pop(self, batch_id: int) -> Optional[B]:
    return self.cache.pop(batch_id, None)

def set(self, entry: B):
    if entry is not None:
        self.cache[entry.batch_id] = entry

def delete(self, batch_id: int):
    batch = self.pop(batch_id)
    if batch is not None:
        del batch
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
```

**三个细节**：

1. **`pop` 返回 `Optional[B]`**——**「可能没有」要显式表达**，**而不是抛异常**（**重连时拿不到是正常情况**）；
2. **`set` 里有 `if entry is not None` 检查**——**调用方可能传 None**，**这里挡一下**；
3. **`delete` 之后调 `torch.cuda.empty_cache()`**——**把 CUDA 缓存归还给驱动**。

**第 3 点值得展开**。**PyTorch 的 CUDA 缓存分配器会「记住」已释放的显存块，以便下次分配更快**——**但这意味着「显存看起来没释放」**。**`empty_cache()` 强制归还**。

**代价是「下次分配要重新向驱动申请，更慢」**。**所以 `empty_cache()` 只在「真的要腾显存给别的模型」时调用，而不是每次删除都调**。

**这与主核的「页从 buffer pool 归还 vs 归还给操作系统」是同一类权衡**。

**`clear()` 的写法值得注意**：

```python
def clear(self):
    keys = list(self.cache.keys())
    for k in keys:
        self.delete(k)
```

**「先 `list(self.cache.keys())` 再遍历」**——**因为 `delete` 会修改字典**，**直接遍历 `self.cache.keys()` 会在迭代中改字典而抛 RuntimeError**。

**这是一个真实存在的坑**，**而且是最容易被忽略的那种**。

**`__len__` 返回 `len(self.cache.keys())`**——**直接用 `len(self.cache)` 更简洁**，**但两者等价**。

**`KVCache`（在 `layers/attention/kv_cache.py`）是分页 KV 的实现**，**它有 `KVScales` 伴随**（**FP8 KV cache 的缩放因子**），**以及两个函数**：

- **`paged_reshape_and_cache`**：**把新的 key/value 写入分页缓存**——**这是核心的写路径**；
- **`get_kv_scales`**：**取缩放因子**。

**`KVCache.can_scale(kv_scales)` 就是 [c01](c01-attention.md) 里用到的方法**——**「这个缓存支不支持缩放」**。

**「`BLOCK_SIZE` 从 `models.globals` 导入」**——**块大小是全局配置**，**所有地方共用**。**这与 vllm / sglang 的块大小概念一致**。

## 关键取舍

**源码事实：** `server/text_generation_server/cache.py` 共 34 行；`Cache` 用 `self.cache: Dict[int, B] = {}`（`B = TypeVar("B", bound=Batch)`）；方法 `pop`（返回 `Optional[B]`，`pop(batch_id, None)`）/ `set`（`if entry is not None` 才写入）/ `delete`（pop 后 `torch.cuda.empty_cache()`）/ `clear`（先 `list(self.cache.keys())` 再遍历）/ `__len__`。

**源码事实：** `server/text_generation_server/layers/attention/kv_cache.py` 共 325 行，定义 `KVScales` / `KVCache` 与函数 `paged_reshape_and_cache` / `get_kv_scales`；`KVCache` 有 `can_scale(kv_scales)` 方法；`BLOCK_SIZE` 从 `models.globals` 导入。

**架构推论：** 「按 batch id 存结果以支持断线重连」是**「服务端会话状态」**的具体形态。**这与 PostgreSQL 的「会话状态存 backend 进程里」是同一件事**——**而 PG 有 prepared statement 的持久化、TGI 的这个 `Cache` 则在进程重启后全部丢失**。

**架构推论：** 「先拷贝 key 列表再遍历」是**「修改容器时不要持有它的迭代器」**这条纪律。**这不是风格问题而是正确性问题**——**在 Python 里会抛 RuntimeError，在 C++ 里是未定义行为**。

**架构推论：** 「删除后 `empty_cache()`」揭示了**「显存归还的两级模型」**：**PyTorch 的缓存层与驱动的真实分配**。**这与主核的「buffer pool 内部的页」与「操作系统页」是同一层级结构**——**PG 里一个 page 被从 buffer pool 淘汰时会真正 `madvise`/`munmap` 归还给 OS**。

**架构推论：** 「分页 KV 让物理位置任意」是**「把连续性需求从分配器里拿走」**。**这与 PostgreSQL 的表空间段（segment）、与操作系统的页帧分配是同一思想**——**「逻辑连续、物理离散」**。

**架构推论：** 「块大小是全局配置」是**「一个关键参数要在全局统一，否则块表与分配器会对不上」**。**这与主核的「页大小是编译期常量、不可运行时改」是同一纪律**。

**而有一处 TGI 明显更简单：「没有 prefix 复用」。** **分页 KV 解决了「碎片与浪费」，但没有解决「相同前缀重复计算」**——**两个请求有相同的前 500 token，KV cache 不会共享**。**vllm / sglang 后来补上了 prefix caching / radix tree**。**这正是「分页解决空间、prefix cache 解决重复计算」两条独立的优化线**。

对 agent 工程最直接的价值有五条。其一，**「服务端会话状态支持断线重连」**：agent 的长任务要能在客户端断开后继续。其二，**「修改容器时不要持有迭代器」**：agent 的清理循环要先拷贝 key 列表。其三，**「显存归还是两级模型」**：agent 的资源释放要区分「框架缓存」与「真实分配」。其四，**「逻辑连续、物理离散」**：agent 的分块存储该用间接映射。其五，**「分页与前缀复用是两条独立的优化线」**：agent 要同时做空间与重复计算两方面的优化。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/text_generation_server/cache.py` | `Cache` | 按 batch id 登记在途批次的容器 |
| `server/text_generation_server/cache.py` | `Cache.set` / `pop` | 写入与取出（取不到返回 `None`） |
| `server/text_generation_server/cache.py` | `Cache.delete` | 删除并归还 CUDA 缓存 |
| `server/text_generation_server/cache.py` | `Cache.clear` | 清空（先拷贝 key 列表再遍历） |
| `server/text_generation_server/layers/attention/kv_cache.py` | `KVCache` | 分页 KV 缓存实现 |
| `server/text_generation_server/layers/attention/kv_cache.py` | `KVScales` | KV 的 FP8 缩放因子 |
| `server/text_generation_server/layers/attention/kv_cache.py` | `paged_reshape_and_cache` | 新 token 的 KV 写入分页缓存 |
| `server/text_generation_server/layers/attention/kv_cache.py` | `get_kv_scales` | 取缩放因子 |

## 参考

- [TGI 源码仓库](https://github.com/huggingface/text-generation-inference)
- [TGI 源码：server/text_generation_server/cache.py](https://github.com/huggingface/text-generation-inference/blob/main/server/text_generation_server/cache.py)
- [TGI 源码：server/text_generation_server/layers/attention/kv_cache.py](https://github.com/huggingface/text-generation-inference/blob/main/server/text_generation_server/layers/attention/kv_cache.py)
- [vLLM 论文（arXiv:2309.06180）](https://arxiv.org/abs/2309.06180)

## 与主核 / AI 的关系

TGI 的 KV 缓存与主核（多模态数据库内核）在「**大块内存怎么分、怎么映射、怎么归还**」这个问题上高度同构——**分页 KV 就是虚拟内存页机制在 GPU 显存上的重演**。

**「逻辑连续、物理离散」是主核最核心的存储思想。** **PostgreSQL 的表空间由多个 1GB 的段（segment）组成，每个段由多个 8KB 的页组成**——**「表 → 段 → 页」的两级间接映射**。**TGI 的「序列 → 块 → 槽位」是同一形态**。

**`block_tables` 与 PG 的 `relfilenode` + `blocknumber` 是直接对应。** **PG 的关系（表）由「文件号 + 块号」定位一个页**——**逻辑上连续的页号，物理上散布在不同的段与文件里**。**vLLM 的 `block_tables` 就是「序列 → 块号数组」的映射表**。

**「块大小是全局配置」在主核里有精确对应：PostgreSQL 的 `BLCKSZ`。** **PG 的页大小是编译期常量（默认 8192 字节），**一旦编译就不能改**——**「块大小变了，整个文件格式与索引布局都变」**。**TGI 的 `BLOCK_SIZE` 同理**。

**而这里有一个非常值得注意的技术对应：PG 的页大小对不同工作负载的取舍，与 KV 块大小的取舍完全一致。** **PG 默认 8KB 是因为「顺序 I/O 与空间利用的平衡」**；**vLLM 默认 16 token 是因为「块太小则块表过大、块太大则内部碎片多」**。**「块大小是两级开销的平衡点」在两边是同一条规律**。

**「`Cache` 按 batch id 存结果以支持断线重连」在主核里有精确对应：PostgreSQL 的会话状态与临时表。** **PG 的 `CREATE TEMP TABLE` 存在 backend 的本地临时表里，**客户端断开时 backend 还在跑（直到 idle 超时），**客户端可以用 `pg_reconnect` 恢复**。**TGI 的 `Cache` 是同一形态**——**「服务端为断线的客户端保留状态」**。

**「删除后 `empty_cache()` 归还显存」在主核里有精确对应：buffer pool 的页驱逐。** **PG 的 buffer 淘汰分两级**——**内部用 `clock` 策略在 pool 内换页（页还在进程内存里，只是不在 pool 中）**，**而只有当 pool 整体要缩小时才真正 `madvise(MADV_DONTNEED)` 归还给 OS**。**PyTorch 的 `empty_cache()` 就是后一级**——**「缓存层」与「真实分配」的分层，两边完全一致**。

**「先拷贝 key 列表再遍历」在主核里有精确对应：PG 遍历哈希表时的 `hash_seq_search` 快照语义。** **PG 在扫描哈希表时会先记下当前 bucket 位置，**这样即使扫描过程中有插入删除也能继续**。**TGI 用「拷贝列表」达到同样效果**——**「遍历时可能修改的容器，要么快照，要么先拷贝」**。

**而有一处主核明显更成熟：「缓存项要有确定的生命周期与回收策略」。** **PG 的临时表在会话结束或 idle 超时后被清理**；**TGI 的 `Cache` 只有一个 `clear()` 与 `delete()`**——**清理时机由上层（服务层）驱动**。**主核的 `idle_in_transaction_session_timeout` 与 `temp_buffers` 上限是明确的策略**。

**「没有 prefix 复用」在主核里有非常有意思的反例：PostgreSQL 的索引本身就是前缀复用。** **两个查询 `WHERE id < 100` 与 `WHERE id < 200` 会共享 B-tree 的内部节点与部分叶子页**——**「共享发生在索引结构里，而不是查询之间」**。**这提示了一个不同的解法方向**：**与其在 KV 层面做 prefix cache，不如让「相同前缀的计算」在结构上自然共享**。

对 agent 工程最直接的价值有五条。其一，**「逻辑连续、物理离散」**：agent 的分块存储该用间接映射。其二，**「块大小是两级开销的平衡点」**：agent 选块大小时要算「表开销 vs 内部碎片」。其三，**「服务端为断线的客户端保留状态」**：agent 的长任务要支持重连取回。其四，**「缓存层与真实分配分两级」**：agent 的资源释放要分两级做。其五，**「遍历时可能修改的容器要先拷贝」**：agent 的清理循环要先拷贝 key 列表。
