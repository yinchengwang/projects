---
project: mem0
feature: v3-batch-pipeline
title: V3 分阶段批量写入流水线
page_type: feature
schema_version: 2
refs:
  - path: mem0/memory/main.py
    symbols: [_add_to_vector_store, uuid_mapping, persisted_records, _build_session_scope, _create_memory]
  - path: mem0/memory/storage.py
    symbols: [SQLiteManager, batch_add_history, save_messages, get_last_messages]
  - path: mem0/configs/prompts.py
    symbols: [ADDITIVE_EXTRACTION_PROMPT, AGENT_CONTEXT_SUFFIX, generate_additive_extraction_prompt]
  - path: mem0/memory/utils.py
    symbols: [parse_messages, remove_code_blocks, extract_json]
  - path: mem0/embeddings/base.py
    symbols: [EmbeddingBase, embed_batch]
  - path: mem0/exceptions.py
    symbols: [LLMError, VectorStoreError]
---

# V3 分阶段批量写入流水线

## 先讲个场景

你在做一个客服 agent，每轮对话结束都调一次 `add`。一段八条消息的对话里，人眼能挑出六七条值得记的事：用户换了住处、养了只猫、对花生过敏、下周三要去医院、助理推荐了某款空气净化器、双方约好下周再聊一次。你现在要把它们"记下来"，最直接的写法是循环：解析出一条、嵌一次向量、插一次库、写一行历史。

这么写会立刻撞上三堵墙。

第一堵是**往返次数**。七条事实就是七次嵌入调用、七次向量库写入、七次 SQLite 事务。嵌入是网络请求，向量库写入也是网络请求，单条往返哪怕只有 80 毫秒，七条就是半秒多，而这段时间里调用方什么都做不了。批量接口的存在就是为了把七次压成一两次，但"批"不是免费的：你得先攒够一个批次，再一次性发出去，中间不能写一半。

第二堵是**重复**。用户上一轮已经说过"我养了只猫叫小白"，这一轮又说了一遍。如果两次都老老实实插入，你的库里就有两条一模一样的记忆，检索时它们会占掉两个名额，`get_all` 翻页也会看到重复项。文本级重复可以靠哈希挡掉，但哈希得跟"已经存在的东西"比——你得先知道已经存在什么。

第三堵最麻烦，是**返回值该说什么**。七条里第三条嵌入失败、第四条写入成功、第七条被后端拒绝。这个 `add` 到底算成功还是失败？返回全部成功，就是撒谎，调用方会以为七条都在；返回失败，可库里确实躺着四条，调用方重试一遍又会造出四条重复。

mem0 的 V3 管线就是对这三堵墙的一次正面回答：**先把能算的算完，再把能批的批起来，最后用一个显式的"已确认落库"列表决定说什么**。整条路径在 `_add_to_vector_store` 里被切成了九个用注释编号的阶段，从 Phase 0 到 Phase 8，每个阶段只干一类事，阶段之间的中间产物都有名字。这一页把这条流水线从头到尾走一遍，包括它在哪几个位置其实是会让步的。

## 一句话职责

`_add_to_vector_store` 把一次 `add` 拆成 Phase 0 到 Phase 8 九个显式编号的阶段：先按身份收集会话窗口与旧记忆，再单次调用 LLM 抽事实，然后批量嵌入、按 md5 双重去重、批量写入向量库，最后只把 `persisted_records` 里的记录写进历史、做实体链接并作为返回值返回——**没被向量库确认的提取结果，不会出现在历史里，也不会出现在返回值里**。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应一类真实的调用现场：

1. **把 N 次往返压成常数次**。嵌入用 `embed_batch` 一次算完一批事实；向量库用一次 `insert` 写一批记录；历史用 `batch_add_history` 一次 `executemany`；实体链接把整批实体去重后一次嵌入、一次 `search_batch`、一次 `insert`。四个批量点对应四类下游，管线中段的 CPU 处理和去重是一条纯内存的循环，不产生任何 I/O。

2. **把重复挡在写入之前**。去重键是 `hashlib.md5(text.encode()).hexdigest()`，比两处：`existing_hashes`（Phase 1 检索回来的旧记忆 payload 里的 `hash`）与 `seen_hashes`（本批次内已经收下的）。同一句话无论来自本批的另一条提取结果，还是来自库里已有的记忆，都会在 `records` 成型之前被丢掉。

3. **让返回值成为可信事实**。`records` 只是候选，`persisted_records` 才是事实。批量 `insert` 抛异常就降级成逐条 `insert`，逐条也失败的那条不进 `persisted_records`；历史、实体链接、最终返回的 `results` 全部只从 `persisted_records` 派生。源码在 Phase 6 上方用一段注释把这条不变量写死了：一条被存储层拒绝的记录，绝不能作为成功的 ADD 被报回去。

### 它不解决什么

四条明确的边界：

- **不提供跨存储原子性**。向量库、SQLite 的 `history` 表、`entity_store` 是三个独立的存储（`entity_store` 甚至是第二个向量库集合），中间没有事务、没有两阶段提交、没有补偿日志。Phase 6 成功而历史写失败，库里就有记忆而没有审计行；Phase 6 成功而进程在 history 之前被杀，结果一样。
- **不做语义去重**。md5 只认字节级相同，改写一个标点、换一个语序就是两条记忆。语义层面的"这条和旧的重复"完全交给提示词里那段 Existing Memories 的说明，由模型自己判断要不要跳过——这是**模型做的决策**，不是代码做的。
- **不校验 LLM 输出的正确性**。抽取出来的 text 是否忠于原话、`attributed_to` 是否标错、`linked_memory_ids` 是否指向真实存在的记忆，管线一律不查。它只查结构（能不能 `json.loads`、有没有 `memory` 键、每条有没有非空 `text`）。
- **不保证并发安全**。同一身份上两个 `add` 并发跑，各自的 Phase 1 都可能读不到对方还没写的记录，于是两边都不去重，最后写出两条相同的记忆。管线内部没有任何按身份加锁的动作。

### 上下游是谁

- **上游**：`Memory.add` 负责参数校验与归一（`str`/`dict`/`list` 统一成消息列表、`expiration_date` 归一成 `YYYY-MM-DD`、身份三元组经 `_build_filters_and_metadata` 剥掉元数据里的伪造身份键），然后调 `_add_to_vector_store`；`AsyncMemory.add` 是同一套逻辑的镜像实现，每个阻塞调用外面包一层 `asyncio.to_thread`。
- **下游**：`self.embedding_model`（`EmbeddingBase` 子类，`embed` 单条、`embed_batch` 批量）、`self.vector_store`（`VectorStoreBase` 子类）、`self.db`（`SQLiteManager`，两张表 `history` 与 `messages`）、`self.llm`（一次 `generate_response`）、`self.entity_store`（懒加载的第二个向量库集合）。
- **邻居**：`mem0.configs.prompts` 提供 `ADDITIVE_EXTRACTION_PROMPT` 和 `generate_additive_extraction_prompt`，决定 Phase 2 往模型嘴里塞什么；`mem0.utils.entity_extraction` 提供 spaCy 批抽取；`mem0.utils.lemmatization` 提供写入期的词形归一。

<figure class="wiki-viz" data-viz="f01-roundtrip" data-kind="sequence-diagram" data-title="一次 add 的九次跨组件往返：哪一次是网络、哪一次是本地 SQLite、哪几次可以批量"></figure>

## 数据结构长什么样

### `records` 是一个四元组列表

管线中段唯一的核心结构是 `records`，每一项是 `(memory_id, text, embedding, payload)` 四个位置：

```python
records.append((memory_id, text, embed_map[text], mem_metadata))
```

四个位置的来源各不相同，这是它值得单独记一笔的原因。`memory_id` 是本地生成的 `str(uuid.uuid4())`——**id 由客户端定，不由向量库定**，所以同一条记录在写入之前就已经知道自己叫什么，后面的历史行、实体链接、返回值可以全部围绕这个 id 组织。`text` 是模型给的事实文本。`embedding` 是从 `embed_map` 里按文本取的向量。`payload` 是一份 `deepcopy(metadata)` 再加字段。

`sorted`/索引式的四元组而不是 dict，代价是可读性：`r[2]` 是向量、`r[3]` 是 payload，读代码时得数位置。换来的是 Phase 6 里三行列表推导就能拆出三个平行数组：

```python
all_vectors = [r[2] for r in records]
all_ids = [r[0] for r in records]
all_payloads = [r[3] for r in records]
```

### payload 里有七个固定字段

`mem_metadata` 的构造顺序在源码里是固定的，字段语义也跟着顺序走：

| 字段 | 来源 | 用途 |
|---|---|---|
| 身份键 | `metadata` 的 deepcopy | `user_id` / `agent_id` / `run_id` / `actor_id` / `expiration_date`，作为后端过滤条件 |
| `data` | 模型给的 `text` | 事实正文，`search` 与 `get` 都从这里取 |
| `text_lemmatized` | `lemmatize_for_bm25(text)` | 写入期就算好词形，搜索时只归一化查询 |
| `hash` | `md5(text)` | 下一轮 `add` 的 `existing_hashes` 就靠它 |
| `created_at` | 若 `metadata` 没有才填 `datetime.now(timezone.utc).isoformat()` | 历史行与返回结果的排序依据 |
| `updated_at` | 等于 `created_at` | ADD 事件下两者恒等 |
| `attributed_to` | 模型给的字段，有才写 | 标 `user` 还是 `assistant` |

`created_at` 那一行有个 `if "created_at" not in mem_metadata` 的判断，意思是调用方可以在 `metadata` 里自带时间戳把服务端时间覆盖掉；而 `updated_at` 无条件等于 `created_at`，所以**没有任何办法让一条新记录的两个时间不同**。

### `session_scope` 是一个排序过的查询串

Phase 0 要读写会话窗口，窗口的分区键不是结构体，是一个字符串：

```python
for key in sorted(["user_id", "agent_id", "run_id"]):
    val = filters.get(key)
    if val:
        parts.append(f"{key}={_escape_scope_value(val)}")
return "&".join(parts)
```

`sorted` 让键的顺序恒为 `agent_id`、`run_id`、`user_id`，所以 `{"user_id": "u1"}` 与 `{"agent_id": "a1", "user_id": "u1"}` 不会撞成同一个串，而同一组身份换了传入顺序仍然是同一个串——这正是分区键要的性质。`_escape_scope_value` 依次把 `%`、`&`、`=` 换成 `%25`、`%26`、`%3D`，防的是值里自带分隔符把串切错位。三个键之间的 `&` 与 `=` 是转义之后唯一的保留字符，所以**这个串可以被无歧义地反解**。

### `existing_memories` 与 `uuid_mapping`

Phase 1 拿到 `existing_results` 之后，代码同时造了两个结构：

```python
uuid_mapping[str(idx)] = mem.id
existing_memories.append({"id": str(idx), "text": mem.payload.get("data", "")})
```

意图写得很清楚：喂给模型的是 `"0"`、`"1"` 这样的短 id（注释还标了 anti-hallucination），真 UUID 存在 `uuid_mapping` 里等着反查。但**当前代码里 `uuid_mapping` 从头到尾只被赋值、没有被读过一次**，模型返回的 `linked_memory_ids` 也没有任何一行代码去消费。所以实际上"短 id 防幻觉"落在了一半：模型确实不用编 UUID 了，可它给出的链接关系也被丢掉了。这一点放到误解一节细说。

### 两张 SQLite 表

`SQLiteManager` 在 `__init__` 里做三件事：迁移旧 `history` 表、建 `history`、建 `messages`。两表都靠 `threading.Lock` 串行化，`sqlite3.connect` 带 `check_same_thread=False`。

`history` 有 10 列：`id`（主键，`uuid4`）、`memory_id`、`old_memory`、`new_memory`、`event`、`created_at`、`updated_at`、`is_deleted`、`actor_id`、`role`。ADD 事件填 `old_memory = None`、`is_deleted = 0`。

`messages` 有 6 列：`id`、`session_scope`、`role`、`content`、`name`、`created_at`。`save_messages` 在同一个事务里先逐条 `INSERT`，再执行一条删超额的语句：按 `session_scope` 分组、按 `created_at DESC` 取前十、把不在其中的全删掉。注释解释了为什么要套一层派生表——为了让 SQLite 先把 `ORDER BY` 物化出来再算外层的 `NOT IN`。**所以 `messages` 表是一个容量恒为 10 的滚动窗口，不是一个日志**。

<figure class="wiki-viz" data-viz="f01-phase-step" data-kind="step-machine" data-title="Phase 0 到 Phase 8 的九步：每一步只动一类字段，哪一步之前 records 还是内存对象"></figure>

## 怎么实现的

### 第一步：Phase 0 先取窗口再解析消息

Phase 0 只有三行，但顺序有意义：

```python
session_scope = _build_session_scope(filters)
last_messages = self.db.get_last_messages(session_scope, limit=10)
parsed_messages = parse_messages(messages)
```

先算分区键、再取窗口、最后拼新消息。取窗口用的是 `get_last_messages`，SQL 是「先按 `created_at DESC` 取 N 条，再在外层按 `created_at ASC` 排回来」——这样返回给调用方的是**按时间正序的最近十条**，而不是倒序。拼消息用的是 `parse_messages`，它把每条消息拼成 `role: content` 一行，遇到 `content` 为 `None` 就 `continue`（工具调用型 assistant 消息会带 `tool_calls` 却没有 `content`），`system` 角色照样拼进去。

这里有一个容易看漏的事实：`last_messages` 里**不包含本轮消息**。本轮的 `save_messages` 在 Phase 8 才执行，Phase 0 读到的窗口是"上一轮为止"的十条。所以提示词里 `## Last k Messages` 与 `## New Messages` 两段永远不重叠，前者是前文、后者是当前。这是有意设计的边界，但也意味着**如果这次 `add` 在 Phase 8 之前失败，本轮消息就永远不会进入窗口**——下一轮 `add` 看到的前文里没有它。

### 第二步：Phase 1 把消息全文当查询向量

Phase 1 干两件事：把 `filters` 裁成三个身份键，然后用整段对话文本去检索旧记忆。

```python
search_filters = {k: v for k, v in filters.items() if k in ("user_id", "agent_id", "run_id") and v}
query_embedding = self.embedding_model.embed(parsed_messages, "search")
existing_results = self.vector_store.search(
    query=parsed_messages, vectors=query_embedding, top_k=10, filters=search_filters
)
```

三点值得逐一记下。**第一，`top_k` 硬编码为 10**，没有配置项，和 `get_last_messages` 的 10 是两个独立的 10，别当成同一个常量。**第二，查询文本是整段对话的拼接串**，不是某一条消息——八条消息拼成的几百字一起去嵌，向量落在"整段对话的主题"上，而不是某一个具体事实。这对"找相关旧记忆"够用，但对"找精确重复"不够精确，所以真正的重复拦截还得靠后面的 md5。**第三，这里重新裁了一次 `filters`**。上游 `_build_filters_and_metadata` 返回的 `effective_filters` 可能含 `actor_id`（当调用方显式给了 `actor_id`），而这里只留三个身份键，`actor_id` 被丢掉；这个 `search_filters` 变量一直活到 Phase 7，实体链接的 `search_batch` 与 `_existing_entities_by_text` 用的都是它，中间没有再裁一次。

`embed` 的第二个参数是 `"search"`，而 Phase 3 传的是 `"add"`。`EmbeddingBase.embed` 的签名里这个参数叫 `memory_action`，取值只能是 `add`、`search`、`update`。多数后端忽略它，但有些后端会据此选不同的向量空间——**写路径和读路径用不同动作标记，是"文档与查询可以不对称嵌入"这类模型的必要约定**。

### 第三步：Phase 2 只调一次 LLM

整个 `add` 里 LLM 只被调用一次，位置就在 Phase 2，而且只做一件事：抽事实。

```python
is_agent_scoped = bool(filters.get("agent_id")) and not filters.get("user_id")
system_prompt = ADDITIVE_EXTRACTION_PROMPT
if is_agent_scoped:
    system_prompt += AGENT_CONTEXT_SUFFIX
custom_instr = prompt or self.custom_instructions
user_prompt = generate_additive_extraction_prompt(
    existing_memories=existing_memories,
    new_messages=parsed_messages,
    last_k_messages=last_messages,
    custom_instructions=custom_instr,
)
```

`is_agent_scoped` 的判据是"有 `agent_id` 且没有 `user_id`"，两者都真才追加 `AGENT_CONTEXT_SUFFIX`。这个后缀要求模型把记忆改成"Agent 被告知……""Agent 推荐了……"的口径，原因是当只有 agent 身份时，第一人称就是 agent 自己。**注意判据是身份而不是消息角色**：即使消息里全是 user 发言，只要有 `agent_id` 没 `user_id` 也会加后缀。

提示词构造只传了四个参数，`summary`、`recently_extracted_memories`、`current_date`、`timestamp` 全部走默认值。这带来两个可直接观察的后果：生成出来的 `## Summary` 段是空的（`_format_summary(None)` 返回空串），`## Recently Extracted Memories` 段是字面量 `[]`（`_serialize_memories(None)` 返回 `"[]"`）。模型被要求"不要重复 Recently Extracted Memories 里的内容"，可那一段永远是空的——**这道防线在当前 OSS 调用下形同虚设**。

时间参数更微妙。`_resolve_dates(current_date=None, observation_date=None)` 会把两者都填成今天，而 `add` 又明确拒绝调用方传 `timestamp`（传了直接抛 `ValueError`，提示这是平台侧参数）。于是 `## Observation Date` 与 `## Current Date` 两段永远相等，都是今天。提示词里那段"相对时间必须锚定到 Observation Date"的严格要求，在 OSS 路径下退化成了"全部锚定到今天"。

调用本身带 `response_format={"type": "json_object"}`，失败时**重新抛出**而不是吞掉：

```python
except Exception as e:
    logger.error(f"LLM extraction failed: {e}")
    raise LLMError(f"LLM extraction failed: {e}") from e
```

源码注释说明了为什么改掉早期的静默 `return []`：调用方没法区分"LLM 不可用（429、5xx、超时）"和"LLM 成功但没抽到事实"，两者都表现为空列表，重试策略无从下手。**代价是此刻异常向上冒泡，Phase 8 不会执行，本轮消息不会写进 `messages` 窗口**。

### 第四步：解析响应有三层兜底

模型返回的是字符串，得先变成结构。代码依次试三件事：

```python
response = remove_code_blocks(response)
if not response or not response.strip():
    extracted_memories = []
else:
    try:
        extracted_memories = json.loads(response, strict=False).get("memory", [])
    except json.JSONDecodeError:
        extracted_json = extract_json(response)
        extracted_memories = json.loads(extracted_json, strict=False).get("memory", [])
```

第一层剥代码块：`remove_code_blocks` 用 `^```[a-zA-Z0-9]*\n([\s\S]*?)\n```$` 匹配**整段都被包住**的代码块，命中就只留内部；它还会顺手 `re.sub` 掉 `<think>...</think>` 推理段（对带思维链的模型，这段不删就会污染后面的 `json.loads`）。同一个函数兼做类型兜底：入参是列表时把每个元素拼起来（元素是 dict 就取 `text` 键），是 `None` 或其它非字符串时直接返回空串——所以 `response` 为 `None` 不会在这里抛 `TypeError`，而是变成空串往下走。第二层 `json.loads`，`strict=False` 放宽了对控制字符的检查。第三层在 `JSONDecodeError` 时调 `extract_json`：先找代码块，找不到就取第一个 `{` 到最后一个 `}` 之间的子串，这是"模型在 JSON 前后多说了两句话"的兜底。三层之外的异常（比如 `extract_json` 抠出来的子串仍然不是合法 JSON）被最外层的 `except Exception` 兜住，`extracted_memories` 置为空列表，只记一条 error 日志。

解析成功但结果为空时，代码走的是**正常返回**而不是异常：

```python
if not extracted_memories:
    self.db.save_messages(messages, session_scope)
    return []
```

注意它先保存消息再返回。所以"这轮对话没有值得记的事"是一个成功事件：消息进窗口，返回值是空列表，调用方看到的是一个正常的、无新增的 ADD。

### 第五步：Phase 3 批量嵌入与单条降级

Phase 3 把提取结果里的文本收集起来，一次批量嵌入：

```python
mem_texts = [m.get("text", "") for m in extracted_memories if m.get("text")]
try:
    mem_embeddings_list = self.embedding_model.embed_batch(mem_texts, "add")
    embed_map = dict(zip(mem_texts, mem_embeddings_list))
except Exception:
    embed_map = {}
    for text in mem_texts:
        try:
            embed_map[text] = self.embedding_model.embed(text, "add")
        except Exception as e:
            logger.warning(f"Failed to embed memory text: {e}")
```

`embed_map` 以**文本本身**为键，不是索引。这个选择有两个后果：同批次里两条完全相同的文本会在 map 里塌成一条（后面还有 md5 兜着，不致命）；某条嵌入失败的文本根本不在 map 里，Phase 4 用 `text not in embed_map` 一句就把它过滤掉了。所以**嵌入失败的记录是静默消失的**，日志级别是 `warning`，返回值里不会有它，也不会有任何"这条被跳过"的信息。

`embed_batch` 是 `EmbeddingBase` 的**非抽象**方法，默认实现就是循环调 `embed`：

```python
return [self.embed(text, memory_action) for text in texts]
```

也就是说批量能力是子类自愿覆盖的。没覆盖的后端在这一步并没有省下往返，只是把循环从调用方搬进了基类。真正的批量收益取决于具体 provider 是否重写了 `embed_batch`——**这解释了为什么同一个 `add` 在不同向量后端上的耗时差异可以很大**。

### 第六步：Phase 4 逐条 CPU 处理

Phase 3 之后是纯内存循环，每个提取结果做五件事：

```python
text_lemmatized = lemmatize_for_bm25(text)
memory_id = str(uuid.uuid4())
mem_metadata = deepcopy(metadata)
mem_metadata["data"] = text
mem_metadata["text_lemmatized"] = text_lemmatized
mem_metadata["hash"] = mem_hash
if "created_at" not in mem_metadata:
    mem_metadata["created_at"] = datetime.now(timezone.utc).isoformat()
mem_metadata["updated_at"] = mem_metadata["created_at"]
if mem.get("attributed_to"):
    mem_metadata["attributed_to"] = mem["attributed_to"]
```

`lemmatize_for_bm25` 走 spaCy 的词形还原，把 `attending`、`attends`、`attended` 都归到 `attend`，同时故意保留原始 `-ing` 形式（注释解释了原因：spaCy 的上下文相关还原会把名词和动词的 `meeting` 还原成不同词元，保留原形能兜住这类不一致）。spaCy 不可用时它原样返回文本，**不报错**，只是 BM25 的召回会退化。

`deepcopy(metadata)` 是每条一次。这一步不便宜，但它是必要的：`metadata` 里可能带 `user_id`、`agent_id`、`run_id`、`actor_id`、`expiration_date` 等服务端要写进每条 payload 的身份字段，浅拷贝会让所有记录共享同一个 dict，后面加 `data`、`hash` 时会互相覆盖。

`hash` 在第六步就已经算好并写进 payload 了，虽然它在第七步才被用来判重。这个提前量有实际意义：**写进 payload 的 `hash` 是下一轮 `add` 的 `existing_hashes` 的唯一来源**，本轮不写，下一轮就没法比。

### 第七步：Phase 5 双重哈希去重

判重逻辑很短，但两处比较的语义完全不同：

```python
existing_hashes = set()
for mem in existing_results:
    h = mem.payload.get("hash") if hasattr(mem, "payload") and mem.payload else None
    if h:
        existing_hashes.add(h)

seen_hashes = set()
for mem in extracted_memories:
    text = mem.get("text")
    if not text or text not in embed_map:
        continue
    mem_hash = hashlib.md5(text.encode()).hexdigest()
    if mem_hash in existing_hashes or mem_hash in seen_hashes:
        continue
    seen_hashes.add(mem_hash)
```

`existing_hashes` 是**横向**的：跟库里已有的比，范围严格等于 Phase 1 检索回来的那十条。`seen_hashes` 是**纵向**的：跟本批已经收下的比，范围是本批次内。两者加起来挡住的是"同一句话在一轮内重复"和"同一句话在两轮间重复（且上一轮那条还在 top 10 里）"。

**这套去重有三个明确的漏口**，都不是 bug 而是设计取舍的直接后果。其一，库里重复的那条如果没被 Phase 1 检索进 top 10，`existing_hashes` 里就没有它的 hash，重复照写。其二，旧记录的 payload 里如果没有 `hash` 字段（比如早期版本写入的、或者用 `infer=False` 之外的路径手写进去的），这一条根本进不了 `existing_hashes`。其三，`existing_hashes` 只从 payload 读，**不做任何后端层面的 `get_all` 扫描**，所以它的覆盖面是"这次检索的十条"，不是"整个集合"。

跳过时日志是 `debug` 级，且只在 `logger.debug` 里打印文本前 50 个字符。默认日志级别下这条信息不出现，所以线上不会知道"这次 `add` 有两条被去重吃掉了"。

### 第八步：Phase 6 批量写与逐条降级

记录成型之后，Phase 6 把它们拆成三个平行数组，一次写下去：

```python
persisted_records = []
try:
    self.vector_store.insert(vectors=all_vectors, ids=all_ids, payloads=all_payloads)
    persisted_records = records
except Exception:
    for rec in records:
        try:
            self.vector_store.insert(vectors=[rec[2]], ids=[rec[0]], payloads=[rec[3]])
            persisted_records.append(rec)
        except Exception as e:
            logger.error(f"Failed to insert memory {rec[0]}: {e}")
```

批量成功时 `persisted_records = records`，是一个整体赋值。批量失败时降级成逐条，每成功一条 `append` 一条。这个结构把"部分成功"表达得很清楚：`persisted_records` 的长度可以介于 0 和 `len(records)` 之间。

但这里有一个必须说清的语义细节：**批量 `insert` 成功的判据只是"没有抛异常"**。向量库适配器如果内部吞掉了部分失败、或者返回了一个表示部分写入的结果对象，管线看不到——它只看异常。所以 `persisted_records = records` 严格说是"后端没有报错的那些记录"，不是"后端确认写入的那些记录"。

全败时先存消息再抛错：

```python
if not persisted_records:
    self.db.save_messages(messages, session_scope)
    raise VectorStoreError(f"Failed to insert any of the {len(records)} extracted memories into the vector store")
```

**先存消息再抛异常这个顺序值得单独记住**：它意味着"向量库全挂"这件事不会让本轮对话从窗口里消失。下一轮 `add` 仍然能看到这轮说了什么，虽然上一轮一条事实都没记住。反过来，Phase 2 的 `LLMError` 抛在 `save_messages` 之前，那一次是消息也不存。两个失败出口对 `messages` 表的影响是相反的。

### 第九步：历史批量写与降级

历史记录的构造是纯映射，只从 `persisted_records` 来：

```python
history_records = [
    {
        "memory_id": r[0], "old_memory": None, "new_memory": r[1],
        "event": "ADD", "created_at": r[3].get("created_at"), "is_deleted": 0,
    }
    for r in persisted_records
]
```

`batch_add_history` 在一个事务里 `executemany`，异常则 `ROLLBACK` 并重新抛出；调用处的 `except` 接住之后降级成逐条 `add_history`，每条也是独立事务。**历史失败的后果只是日志**：`logger.error` 记一条，管线继续走到 Phase 7。这就是"记忆存在但没有审计行"这个不一致窗口的成因。

`actor_id` 与 `role` 这两个字段在批量路径上**没有被填**。`add_history` 的签名支持它们，`_create_memory`（`infer=False` 路径）也确实传了，但 Phase 6 的批量构造只填六个键，`actor_id`/`role` 留 NULL。所以同一份 `history` 表里，走批量管线的行和走单条路径的行在列填充上是不同的——按 `actor_id` 过滤历史时，批量写入的行会被漏掉。

### 第十步：Phase 7 实体链接的五个子步

Phase 7 整段被一个大 `try/except` 包着，任何异常只记 `warning`，不影响前面已经落库的记忆。内部再分五步，编号 7a 到 7e：

- **7a 全局去重**：`extract_entities_batch(all_texts)` 一次性给所有记忆抽实体（spaCy 的 `nlp.pipe`，`batch_size=32`；模型不可用时返回等长的空列表）。结果按 `_normalize_entity_text`（去首尾空白、转小写、压缩连续空格）聚合进 `global_entities`，值是 `[entity_type, entity_text, {memory_id, ...}]` 三元组。同一个实体被多条记忆提到时，那个 set 会累加——**这就是"多对多链接"的落点**。
- **7b 单次批量嵌入**：只对去重后的唯一实体文本调一次 `embed_batch`。失败则逐条 `embed`，失败的填 `None`。随后有一段长度校验：返回数量与输入数量不等时打 `warning` 并按短的截断、按长的补 `None`，注释写的是"padding/truncating to avoid dropping entity links"——宁可丢几个实体，不丢整批链接。
- **7c 批量查已有实体**：先 `_existing_entities_by_text(search_filters)` 拿一张"归一化文本到行"的精确匹配表（内部 `entity_store.list(top_k=10000)`，失败返回空表），再 `entity_store.search_batch(top_k=1)` 拿每个实体的最近邻。
- **7d 分离插入与更新**：`exact_match or semantic_match`，其中语义匹配要求 `score >= 0.95`。命中就 `update`，把 `linked_memory_ids` 取并集后 `sorted` 写回；没命中就攒进三个待插入数组，payload 是 `{data, entity_type, linked_memory_ids, **search_filters}`。
- **7e 单次批量插入**：三个数组一次性 `insert`，失败只记 `warning`。

这五步的形状和前六个阶段是同一个套路：**先聚合、再批量、失败降级、最外层不阻断**。`entity_store` 是懒加载的第二个向量库集合，集合名由 `_entity_collection_name` 拼出来：provider 是 `s3_vectors` 时用连字符，其余用下划线，形如 `<collection>_entities`。

### 第十一步：Phase 8 保存消息与返回

最后一步只有三件事：

```python
self.db.save_messages(messages, session_scope)
returned_memories = [{"id": r[0], "memory": r[1], "event": "ADD"} for r in persisted_records]
keys, encoded_ids = process_telemetry_filters(filters)
capture_event("mem0.add", self, {"version": self.api_version, "keys": keys, "encoded_ids": encoded_ids, "sync_type": "sync"})
return returned_memories
```

返回项只有三个键：`id`、`memory`、`event`，且 `event` 恒为 `"ADD"`。没有 `created_at`，没有 `hash`，没有 `attributed_to`——**调用方拿到的结果比库里存的少**，要拿全字段得再调一次 `get`。`infer=False` 那条路径的返回项反而更全（多了 `actor_id` 和 `role`），两条路径的返回结构并不一致。

`save_messages` 会连"裁剪到最近十条"一起做，所以 Phase 8 结束时窗口严格是十行以内。`capture_event` 前先过 `process_telemetry_filters` 把身份值编码，这是遥测脱敏的落点。

### 第十二步：三条失败出口

把整条管线里的异常处理归纳一下，一共三条出口，语义各不相同：

| 出口 | 触发点 | `messages` 表 | 向量库 | 返回值 |
|---|---|---|---|---|
| 静默返回空 | 抽取结果为空、解析后为空、records 为空 | 保存 | 未写 | `[]` |
| 抛 `LLMError` | Phase 2 的 `generate_response` 抛异常 | **不保存** | 未写 | 异常 |
| 抛 `VectorStoreError` | Phase 6 批量与逐条全败 | 保存 | 未写 | 异常 |

三条出口里只有第一条是"正常完成"。第二条最容易被忽略：它不是"降级成空结果"，而是把整次 `add` 判为失败，且**连消息都不落库**。

### 第十三步：`infer=False` 的短路

`infer=False` 时整条管线被绕过，走一段十几行的循环：逐条校验消息结构（非 dict、缺 `role`、缺 `content` 都 `warning` 跳过）、跳过 `system` 角色、`deepcopy` 出单条元数据并补 `role`/`actor_id`、单条 `embed`、调 `_create_memory`。

`_create_memory` 是"单条 ADD"的完整实现：算 `hash`、填 `data`/`text_lemmatized`/`created_at`/`updated_at`、`insert` 单条、`add_history` 单条（这里填了 `actor_id` 和 `role`）。它没有任何批量、任何去重、任何实体链接，也**不调用 `save_messages`**——所以 `infer=False` 的写入不进会话窗口。两条路径共用同一个 `vector_store` 和同一张 `history` 表，但产品语义完全不同：一条是"抽取后写入"，一条是"原样写入"。

<figure class="wiki-viz" data-viz="f01-records-flow" data-kind="flow-chart" data-title="抽取为空、批量全败、部分成功三条出口：哪些记录能进 persisted_records"></figure>

## 一次操作里数据怎么变

拿一次具体的 `add` 走完。前提：`user_id = "u_42"`，本轮消息两条（一条用户、一条助手），库里已有 10 条该用户的记忆（其中一条的 payload `hash` 是 `9f2c...`），`messages` 表该 scope 下已有 4 行，`history` 表已有 31 行。模型抽出 4 条事实，其中 1 条与那条 `9f2c...` 文本完全相同，1 条嵌入失败。

| 步 | 阶段 | `vector_store` | `entity_store` | `history` | `messages` | 返回值 |
|---|---|---|---|---|---|---|
| 0 | 起点 | 10 条记录 | 6 个实体 | 31 行 | 4 行 | — |
| 1 | Phase 0 | 未动 | 未动 | 未动 | 读 4 行（限制 10） | — |
| 2 | Phase 1 | 读 top 10 | 未动 | 未动 | 未动 | — |
| 3 | Phase 2 | 未动 | 未动 | 未动 | 未动 | — |
| 4 | Phase 3 | 未动 | 未动 | 未动 | 未动 | — |
| 5 | Phase 4/5 | 未动；`records` 得 2 条（1 条 md5 命中、1 条嵌入失败各被丢） | 未动 | 未动 | 未动 | — |
| 6 | Phase 6 | 12 条记录；`persisted_records` 2 条 | 未动 | 未动 | 未动 | — |
| 7 | 批量历史 | 12 条 | 未动 | 33 行 | 未动 | — |
| 8 | Phase 7 | 12 条 | 8 个实体（2 个新增、或若干更新） | 33 行 | 未动 | — |
| 9 | Phase 8 | 12 条 | 8 个实体 | 33 行 | 6 行 → 裁到最近 10 行内 | 2 条 |

三段时间窗值得逐个看。

**第 5 步到第 6 步之间，`records` 已经在内存里完整成型，但库里什么也没有。** 这两步之间没有任何 I/O，所以窗口极短；但它存在意味着如果进程恰好在这里被杀，抓到的是一个"什么都没发生"的状态——不丢数据，也不留垃圾。

**第 6 步之后到第 7 步之前，向量库里有、`history` 里没有。** 这是整条管线最危险的一段：两条记忆已经可被 `search` 检索到，但审计表里查不到它们。如果进程在这里挂掉，重启后你会看到两条"无主"记忆——它们没有对应的 ADD 事件行，`get_history` 返回空列表。**mem0 没有任何机制事后补这一行**，因为没有事务、没有补偿队列、没有"未审计记录"的标记。

**第 7 步之后到第 8 步之前，记忆与历史都有、实体链接还没有。** 这一段相对安全，因为实体链接本身就是可失败的：下一轮 `add` 里若有同样的实体，Phase 7 会把它补进已有的 `linked_memory_ids`。换句话说，**实体链接是这条管线里唯一有自愈能力的部分**，因为它按 id 累加而不是按事件重放。

<figure class="wiki-viz" data-viz="f01-batch-gantt" data-kind="timeline-gantt" data-title="批量嵌入、逐条处理与三次写入在时间轴上的重叠：哪几段是网络等，哪几段是纯 CPU"></figure>

### 为什么"先算完再写"能省时间

因为嵌入和写入是两段完全不同的等待。Phase 3 的 `embed_batch` 是一次网络往返，等的是 provider；Phase 4/5 的循环是纯 CPU，等的是本地时钟；Phase 6 的 `insert` 又是一次网络往返，等的是向量库。把同类等待聚在一起，等于把"七次小往返"换成"一次大往返"。

代价是**批次越大，失败代价越大**。这也是为什么每个批量点都配了一条逐条降级：批量失败不等于全败，降级之后还能捞回一部分。

### 为什么返回值只取 `persisted_records`

因为返回值是调用方唯一的真相来源。如果返回 `records`，那么一条被后端拒绝的记录也会出现在 `results` 里，调用方会认为它记住了，后续检索却查不到——这种"承诺了但没做到"的状态比直接报错难查得多。源码注释把这条写成了明确的约束，它也是整条管线里最该被记住的一条设计规则。

### 为什么消息保存要放在最后

`save_messages` 放在 Phase 8 而不是 Phase 0，是为了让窗口只反映"成功处理过"的对话。如果 Phase 0 就先写窗口、后面失败了，下一轮 `add` 会看到一段"系统以为处理过、实际没提取出任何事实"的前文，模型可能因此判断"这些事已经记过了"而跳过抽取。**窗口的语义是"已经过抽取的对话"，不是"用户说过的话"**，这两个语义差得很远。

## 关键取舍

### 取舍一：分阶段而不是一个事务

代价是跨阶段的中间状态全部暴露。Phase 6 写完向量库、Phase 7 写历史之前崩溃，就留下"有记忆没审计"的不一致；没有任何机制能检测或修复它。

换成把四次写入包进一个事务会怎样：向量库、SQLite、`entity_store` 是三种异构存储，绝大多数向量后端不提供跨集合事务，SQLite 的事务也管不到向量库。想真做原子性，只能引入两阶段提交或补偿日志——那会把一个 SDK 的写路径变成一个小型分布式事务引擎。**mem0 选的是"分阶段 + 显式中间产物"，代价是把一致性责任转移给了调用方**，而调用方通常不知道这回事。

### 取舍二：批量 + 逐条降级，而不是全有或全无

代价是"部分成功"变成一个必须被理解的正常状态。`persisted_records` 的长度可以任意，返回值里的条数可能少于模型抽出的事实数，而且**少掉的那些没有任何显式提示**（嵌入失败是 `warning`、去重跳过是 `debug`）。

换成"任一条失败就整体回滚"会怎样：一次 provider 抖动就能让整个 `add` 失败，而用户那轮对话里另外六条完全正常的事实也一起丢了。**用"部分成功"换"不因一条坏记录丢整批"，代价是返回值不再能表达"我漏了什么"**。

### 取舍三：md5 哈希去重，而不是语义去重

代价是召回不了改写。用户把"我对花生过敏"说成"花生会让我过敏"，md5 完全不同，两条都进库。语义去重只能靠提示词里的 Existing Memories 段，而模型是否遵守是不确定的。

换成在写入前跑一次向量相似度判重会怎样：每条候选都得多一次 `search`，候选有七条就是七次往返，正好抵消掉 Phase 1 省下的批量收益；而且阈值怎么定都是主观的——0.92 会误杀"同一主题的不同事实"，0.98 又基本只挡得住近似逐字重复。**用字节级精确换零额外往返和零误杀，代价是把语义去重推给了模型**。

### 取舍四：LLM 失败直接抛，而不是降级为空

代价是 `add` 的可用性直接绑在 LLM 上。provider 429 一次，这次 `add` 就失败，而且**本轮消息也不会进窗口**，下一轮 `add` 看不到它。

换成失败时返回空列表会怎样：从调用方视角，"模型没抽到事实"和"模型根本没跑"长得完全一样，重试逻辑无从下手；更要紧的是这轮消息会被当成"已处理"写进窗口，下一轮模型看到前文里有它，可能判断"这些已经记过了"而跳过抽取——**一次失败的静默，会污染后面所有轮次的判断**。用一次明确的异常换掉这个污染，是这条取舍的全部理由。

### 取舍五：`uuid_mapping` 建了却不用

代价是它成了一处纯死代码，还占着"防幻觉"这个名义。当前实现里模型拿到的 `existing_memories` 是短 id，返回的 `linked_memory_ids` 却没有任何一行代码去消费，所以**旧记忆与新记忆之间的链接关系在这一版里根本没有落到存储上**。

换成把 `uuid_mapping` 用起来会怎样：需要在 Phase 4 里读 `mem.get("linked_memory_ids")`，逐个反查成真 UUID，再决定是写进新记录的 payload 还是直接更新旧记录的链接。这条链路是完整的、成本也很低，但它没写。**用一个未完成的机制换"模型至少不用编 UUID"，代价是读者会误以为链接已经生效**——这一页把它标出来，是因为它正好示范了"注释里的意图"和"代码里的行为"可以差多远。

## 边界与常见误解

**误解一：以为 `uuid_mapping` 会把模型返回的短 id 反查成真 UUID。** 实际是它只被赋值、从未被读取，全仓搜索这个变量只有四处命中，全是构造。模型返回的 `linked_memory_ids` 在 Phase 4/5 的循环里也没有任何一行代码去取。所以短 id 唯一的实际作用，是让模型的输出里不出现 UUID 字段——**防的是幻觉出的 UUID 长什么样，不是幻觉造成的错误链接**。

**误解二：以为 md5 去重是全库去重。** 实际 `existing_hashes` 只来自 Phase 1 检索回来的那十条记录的 payload。一条重复记忆如果排在第十一名，它就不在比较范围里，重复照写。要让去重真正覆盖全库，得在 Phase 5 之前做一次 `list` 或 `get_all` 扫全量——那是 O(全库) 的代价，管线没做。

**误解三：以为 Phase 0 读到的 `last_messages` 包含本轮消息。** 实际本轮的 `save_messages` 在 Phase 8，Phase 0 读的是"上一轮为止"的窗口。而且这个窗口容量恒为 10（`save_messages` 每次都裁到最近十条），所以提示词里写的"up to 20"从来填不满。

**误解四：以为 `## Observation Date` 是对话发生的时间。** 实际 `add` 明确拒绝 `timestamp` 参数（传了抛 `ValueError`，提示这是平台侧能力），而 `generate_additive_extraction_prompt` 在没收到时间时把 `current_date` 与 `observation_date` 都填成今天。于是这两段永远相等，提示词里"相对时间必须锚定 Observation Date"的严格要求在 OSS 路径下退化成"锚定到今天"。

**误解五：以为 LLM 调用失败会降级成空结果。** 实际抛 `LLMError` 向上冒泡，而且因为抛出点在 `save_messages` 之前，**本轮消息不会写进 `messages` 表**。这和"抽取结果为空"那条路径正相反：后者会保存消息、返回空列表、算成功。

**误解六：以为批量 `insert` 成功等价于每条都进了库。** 实际判据只是"没有抛异常"。适配器如果在内部吞掉部分失败、或者返回一个表示部分写入的结果对象，管线看不到；`persisted_records = records` 是整体赋值，不做逐条确认。

**误解七：以为 Phase 7 失败会让整个 `add` 失败。** 实际整段被 `try/except` 包着，任何异常只记 `warning`（外层）或 `debug`（单个实体的更新失败），管线和返回值都不受影响。实体链接是这条管线里唯一的"尽力而为"阶段。

**误解八：以为 `search_filters` 里带着 `actor_id`。** 实际 Phase 1 把它裁成 `user_id`/`agent_id`/`run_id` 三个键，`actor_id` 在这一句就被丢掉了，而 Phase 7 复用的正是这同一个 `search_filters` 变量，没有再裁一次。所以整条写路径上，向量库与实体库的过滤条件都只认三个会话分区键；`actor_id` 只活在 `effective_filters` 与 `_build_filters_and_metadata` 里，进了 `_add_to_vector_store` 之后就只剩 `_build_session_scope` 会看它——而它同样只看那三个键。

**误解九：以为 `infer=False` 也走这套管线。** 实际是短路：逐条 `embed`、单条 `insert` 加单条 `add_history`，不去重、不链接实体、**不写 `messages` 窗口**。返回项也比批量路径多 `actor_id` 和 `role` 两个键。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `mem0/memory/main.py` | `_add_to_vector_store` | 整条 V3 管线，Phase 0 到 Phase 8 全在这里 |
| `mem0/memory/main.py` | `_build_session_scope` | 排序并转义的会话分区键 |
| `mem0/memory/main.py` | `uuid_mapping` | 短 id 到真 UUID 的映射表（建而未用） |
| `mem0/memory/main.py` | `persisted_records` | 唯一可信的"已落库"集合 |
| `mem0/memory/main.py` | `_create_memory` | `infer=False` 的单条写入路径 |
| `mem0/memory/storage.py` | `SQLiteManager` | 双表管理，锁与事务边界 |
| `mem0/memory/storage.py` | `batch_add_history` | 一个事务里 `executemany` 写历史 |
| `mem0/memory/storage.py` | `save_messages` | 写窗口并裁到最近十条 |
| `mem0/memory/storage.py` | `get_last_messages` | 内层倒序取 N 条、外层正序返回 |
| `mem0/configs/prompts.py` | `ADDITIVE_EXTRACTION_PROMPT` | 纯 ADD 协议的系统提示词 |
| `mem0/configs/prompts.py` | `generate_additive_extraction_prompt` | 七段式用户提示词装配 |
| `mem0/configs/prompts.py` | `AGENT_CONTEXT_SUFFIX` | 仅 agent 身份时追加的视角后缀 |
| `mem0/memory/utils.py` | `parse_messages` | 消息拼成 `role: content` 串 |
| `mem0/memory/utils.py` | `remove_code_blocks` | 剥外层代码块 |
| `mem0/memory/utils.py` | `extract_json` | 截取首个 `{` 到末个 `}` |
| `mem0/embeddings/base.py` | `EmbeddingBase` | 嵌入适配器基类 |
| `mem0/embeddings/base.py` | `embed_batch` | 默认实现是循环单条，子类可覆盖 |
| `mem0/exceptions.py` | `LLMError` | Phase 2 失败时抛出的类型 |
| `mem0/exceptions.py` | `VectorStoreError` | Phase 6 全败时抛出的类型 |

## 参考

- [Mem0 源码仓库](https://github.com/mem0ai/mem0)：本文所有符号的出处，`mem0/memory/` 与 `mem0/configs/` 两个目录覆盖了整条写路径。
- [Mem0 官方文档](https://docs.mem0.ai/)：`add` 的公开语义、`infer` 参数的用法与记忆类型说明。
- [SQLite 事务文档](https://www.sqlite.org/lang_transaction.html)：`BEGIN` / `COMMIT` / `ROLLBACK` 的确切语义，本文第九步依赖它判断"批量历史失败后能退回逐条"的依据。
- [OpenAI 结构化输出文档](https://platform.openai.com/docs/guides/structured-outputs)：`response_format={"type": "json_object"}` 的约束，解释了为什么提示词里必须出现 "json" 字样。

## 与主核 / AI 的关系

把这条管线放在主核（多模态数据库内核）的写路径旁边，五个对照点：

**其一，批量与事务是两个不同层次的东西。** 主核的 group commit 把多个事务的日志合成一次 fsync，但每个事务仍然原子；mem0 的批量把多条 insert 合成一次调用，却没有跨调用的事务。**用批量省往返容易，用事务保一致难**——这条管线把容易的那半做了，难的那半留给了调用方。

**其二，中间产物要显式命名。** `records` 与 `persisted_records` 两个名字把"候选"和"事实"分开了，这是整页最值得抄的一个习惯。主核里对应的是"脏页"与"已提交页"的区分；任何多步写入的流程都该有这两个名字，而不是一个 `results` 用到底。

**其三，失败要分层。** 嵌入失败丢一条、写入失败降级、历史失败只记日志、实体失败整段吞掉——四层严重度对应四种处置。主核的错误码体系（内部 `E_*` 映射到 `DB_E_*`）是同一件事的更严格版本：**错误必须能被调用方分类，否则重试策略是猜的**。

**其四，可观测性缺口在"被静默跳过"上。** 去重跳过是 `debug`、嵌入失败是 `warning`、实体失败是 `warning`，而返回值只报成功的条数。主核有 `pg_stat_activity`、`EXPLAIN ANALYZE`、`indisvalid` 这类可查状态；mem0 没有等价视图，所以"这次 `add` 为什么少了两条"只能靠翻日志。**给 agent 记忆系统加一个 `add` 的诊断返回字段，成本极低、价值很高。**

**其五，注释里的意图不等于代码的行为。** `uuid_mapping` 与 `linked_memory_ids` 是这一页最刺眼的例子：注释说防幻觉，代码只是建了个表；提示词说"用 UUID 填 linked_memory_ids"，写路径根本没读这个字段。**核对机制时以代码为准、以注释为线索**，这个纪律对读任何 agent 框架都成立。

对 AI 工程的五条启示。其一，**先分阶段、再谈优化**：九个编号阶段比一个巨型函数好排障得多。其二，**把"确认成功"做成一个显式集合**，别让返回值从候选集合派生。其三，**每个批量点都配降级**，批量是吞吐手段不是正确性边界。其四，**失败对状态的影响要一致**：同一个 `add` 的两条失败出口对消息窗口的影响相反，这种不一致会让上层重试逻辑失效。其五，**跨存储写入要么有事务、要么有补偿**，两者都没有时，至少要把不一致窗口写进文档。
