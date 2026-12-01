---
project: private-gpt
feature: llm-registry
title: LLM 别名注册表
page_type: feature
schema_version: 1
refs:
  - path: private_gpt/components/llm/registry.py
    symbols: [LLMRegistry, LLMInstance, register, get_aliases, unregister, filter]
  - path: private_gpt/components/llm/llm_component.py
    symbols: [LLMComponent, _initialize_models, LLMFactoryRegistry]
---
## 一句话职责

把多个 LLM 实例注册到统一的名字/别名空间，让下游通过稳定别名（如 `default`）取用，而不用关心真实模型 ID。

## 机制是什么

**private-gpt 支持同时配置多个 LLM，注册表是「逻辑名 → 物理实例」的唯一映射层。** `LLMRegistry` 是 `@singleton`，内部只有一个 `self._registry: dict[str, LLMInstance]`；`LLMInstance` 是一个 pydantic `BaseModel`，含 `llm: LLM` 与可选的 `tokenizer: TokenizerBase | None`，`Config.arbitrary_types_allowed = True`——**把「模型 + 分词器」打包成一个注册单元**。

**`register(name, component, aliases=None)` 是全有或全无的。** 它先把 aliases 里的空白项 strip 并过滤，构造 `all_names = [name, *aliases]`，然后 `existing_names = [n for n in all_names if n in self._registry]`，**任一名字已注册就抛 `ValueError(f"Names already registered: {existing_names}")` 且不写入任何名字**；只有全部空闲才逐个 `self._registry[alias] = component`。**这是「注册原子性」——避免别名写成功但主名失败导致半状态**。

**别名在 `LLMComponent._initialize_models` 里被赋予语义。** 每个模型注册时取 `alias = instance.alias`（工厂创建的实例自带），若 `alias` 非空且不等于 model_id 就加入 `aliases`；**若 `model_id == self._default_model_id`，还会追加 `LLMRegistry.default()`（返回字符串 `"default"`）**。于是下游永远可以用 `"default"` 拿到用户配置的主模型，而不必知道它是哪个具体 ID。

**`LLMComponent` 的初始化有健壮的失败隔离。** 对每个配置模型用 `factory_registry.get_factory(model_config.mode)` 拿工厂、`factory.create_llm(model_config)` 建实例；失败时 `self.llm_models.pop(model_id, None)`，若失败的是默认模型则抛 `ValueError(f"Default LLM model '{model_id}' could not be initialized: {e}")`，否则只打 warning「Skipping unavailable LLM model」并继续。**「非默认模型坏了一个不影响系统启动」**。

## 怎么实现的

**`LLMRegistry` 的查询接口有一处值得注意的实现细节。** `get(name)` 先做 `direct = self._registry.get(name)`，若不为 None 直接返回；然后又遍历 `for alias, component in self._registry.items(): if alias == name: return component`——**第二次遍历在 `direct` 已命中时其实多余**（因为 dict key 就是 alias），但语义上无害。`get_all()` 返回 `list(self._registry.values())`，**同一实例因多个别名会出现多次**。

**`get_aliases(name)` 用对象身份去重**：`component = self._registry.get(name)`，然后 `{alias for alias, comp in self._registry.items() if comp is component}`——**用 `is` 比较而不是相等比较**，能正确区分「两个内容相同但不同的 LLMInstance」。

**`filter(predicate)` 用 `id(component) not in seen` 去重**：`seen = set()`，遍历注册表值，对未见过且满足 predicate 的实例 yield。这解决了「一个实例有多个别名 → get_all 重复」的问题，**让枚举按实例而非按名字**。

**`unregister(name)` 只删一个名字**：若 name 不在注册表抛 `KeyError(f"LLM component '{name}' is not registered.")`，否则 `del self._registry[name]`。**注意它不检查其他别名是否还指向同一实例**——删除主名后别名仍在，注册表可能出现「只剩别名、没有主名」的状态。

**`LLMComponent._discover_models` 支持自动发现**：若 `settings.llm.auto_discover_models` 为真，调用 `get_models(api_base, api_key, force_model_kind=are_distinct_api_bases(embedding_api_key, embedding_api_base))`，把发现的模型并入 `self.llm_models`。**「发现结果只是候选，注册失败仍可跳过」**。

## 关键取舍

**源码事实：** `private_gpt/components/llm/registry.py`（116 行）的 `register` 先算 `existing_names = [n for n in all_names if n in self._registry]`，命中即抛 `ValueError(f"Names already registered: {existing_names}")`；`get_aliases` 用 `{alias for alias, comp in self._registry.items() if comp is component}`；`filter` 用 `id(component) not in seen` 去重。`LLMRegistry.default()` 返回 `"default"`。`private_gpt/components/llm/llm_component.py`（247 行）在 `_initialize_models` 里「if model_id == self._default_model_id: aliases.append(LLMRegistry.default())」，非默认模型初始化失败只 warning 并 `self.llm_models.pop(model_id, None)`。

**架构推论：** 「注册原子性」避免了半状态，但**要求所有名字一次性给出**——动态追加别名必须重新 register 整个实例。

**架构推论：** 「按实例去重枚举」让 `filter` 适合「找出所有支持 tools 的模型」这类查询，而 `get_all` 的重复行为是**接口层面的陷阱**。

**架构推论：** 「unregister 只删一个名字」让注册表可能残留孤儿别名——**缺少引用计数或级联清理**。

**架构推论：** 「默认模型失败即启动失败」是正确的 fail-fast，但**非默认模型静默跳过**意味着调用方要能处理「请求的模型突然不存在」。

**而有一处主核明显更强：「名字解析要有一致的可见性视图」。** private-gpt 的注册表是内存字典，**没有「哪个别名指向哪个实例、何时注册」的查询视图**；PG 的 `pg_class` / `pg_attribute` / `pg_settings.source` 让「名字到对象的映射」可查询可审计。

对 agent 工程最直接的价值有五条。其一，**「别名层要稳定」**：下游用逻辑名而非物理 ID。其二，**「注册要原子」**：避免半状态。其三，**「枚举要按实例去重」**：多别名不重复处理。其四，**「非关键组件失败要隔离」**：一个坏模型不拖垮系统。其五，**「映射关系要可查询」**：名字到实例应有审计视图。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/components/llm/registry.py` | `LLMRegistry` | 名字/别名注册表（@singleton） |
| `private_gpt/components/llm/registry.py` | `LLMInstance` | 模型+分词器注册单元 |
| `private_gpt/components/llm/registry.py` | `register` | 原子注册（重名即拒绝） |
| `private_gpt/components/llm/registry.py` | `get_aliases` | 按实例身份查别名 |
| `private_gpt/components/llm/registry.py` | `filter` | 按实例去重枚举 |
| `private_gpt/components/llm/llm_component.py` | `LLMComponent` | 模型创建与注册编排 |
| `private_gpt/components/llm/llm_component.py` | `_initialize_models` | 失败隔离与默认别名注入 |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [private-gpt LLM 注册表源码](https://github.com/zylon-ai/private-gpt/blob/main/private_gpt/components/llm/registry.py)
- [PostgreSQL 系统目录 pg_class 文档](https://www.postgresql.org/docs/current/catalog-pg-class.html)

## 与主核 / AI 的关系

private-gpt 的 LLM 别名注册表与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**逻辑名到物理对象的映射要稳定且唯一**」这个问题上同构。

**「别名注册表」在主核里有极其精确的对应：PG 的 `pg_class` 与 `pg_namespace`。** `pg_class` 为每个关系分配唯一 OID，`pg_namespace` 提供 schema 隔离，`search_path` 决定名字解析；private-gpt 用 `_registry` 字典把 aliases 映射到同一 `LLMInstance`，`"default"` 是稳定的逻辑别名——**都是「名字层与对象层分离」**。

**「注册原子性」在主核里有对应：DDL 事务。** `CREATE TABLE` 同时写 `pg_class` / `pg_attribute` / `pg_index`，要么全成功要么全回滚；private-gpt 的 `register` 预检查所有名字后一次性写入，是**应用层的同类纪律**。

**「按实例去重枚举」在主核里有对应：OID 唯一性。** PG 用 OID 而非名字标识对象（`pg_class.oid`），别名（`pg_class.relname`）可以有多个视图指向同一对象——**「按身份而非按名字」是共同原则**。

**「删除单别名残留孤儿」在主核里有对应：`DROP ...` 的依赖检查。** PG 用 `pg_depend` 阻止删除仍被引用的对象；private-gpt 的 `unregister` 不做引用计数，**这是差距**。

**而有一处主核明显更强：「名字解析要有一致的可见性视图」。** private-gpt 的注册表是内存字典，**没有「哪个别名何时注册、为何注册」的查询视图**；PG 的 `pg_settings.source` 与 `pg_stat_activity` 让映射与来源可审计。

对 agent 工程最直接的价值有五条。其一，**「别名层要稳定」**：下游用逻辑名。其二，**「注册要原子」**：避免半状态。其三，**「枚举要按实例去重」**：多别名不重复处理。其四，**「非关键组件失败要隔离」**：坏模型不拖垮系统。其五，**「映射关系要可查询」**：名字到实例应有审计视图。**
