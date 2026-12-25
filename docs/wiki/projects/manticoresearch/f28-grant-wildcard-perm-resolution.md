---
project: manticoresearch
feature: grant-wildcard-perm-resolution
title: "授权检查的三层：按动作与目标匹配规则、无目标动作的「deny 只在无 allow 时生效」、以及备份权限的通用放行"
page_type: feature
schema_version: 2
refs:
  - path: src/auth/auth_perms.h
    symbols: [AuthAction_e, UserPerm_t, SetTarget, CheckPerms, CheckPermsOrBackup, CheckUnrestrictedPerms, ReadAction, GetActionName]
  - path: src/auth/auth_perms.cpp
    symbols: [ProcessPerms, HasPerms, CheckPerms, CheckPermsOrBackup, CheckUnrestrictedPerms, UserPerm_t]
---

# 授权检查的三层：按动作与目标匹配规则、无目标动作的「deny 只在无 allow 时生效」、以及备份权限的通用放行

## 先讲个场景

一个用户的操作要过授权。规则不是「一张白名单逐个 match」，而是**一组带动作、带目标、带通配符的条目**，而判定结果既取决于这个集合里有什么，也取决于「这次操作有没有目标」。

最难的两种情形是：动作不需要目标时（比如列出一批表），目标为空该怎么判；以及用户拿的是 `BACKUP` 权限但请求的是别的动作，备份权限能不能替他放行。

授权还决定审计：被拒绝的请求会写下「谁、什么动作、什么目标」，而放行的请求不写。因此审计里只出现拒绝记录——把「没有记录」当成「没有人尝试」会误判。

第三个难处来自三条入口并存：查具体请求、查带备份兜底的请求、查「能不能不受限」。三者对同一份规则集会得出不同结论，因为它们问的根本不是同一个问题。

## 一句话职责

`UserPerm_t` 是一条规则：动作、是否允许、目标字符串、是否含通配符、是否就是 `*`。`ProcessPerms` 在规则集合上做判定，`HasPerms` 取出该用户的规则集再调用它，`CheckPerms` 在拒绝时写错误并记一条审计，`CheckPermsOrBackup` 在直接拒绝时用 `BACKUP` 权限兜底，`CheckUnrestrictedPerms` 则要求「既没有该动作的 deny 规则、又能对 `*` 拿到 allow」。

## 机制是什么

### 逐条匹配有两条命中路径

`ProcessPerms` 遍历规则集：先跳过动作不符的条目；然后两条「立即返回」的判断——

其一，**非通配符且目标完全相等**：`!tPerm.m_bTargetWildcard && tPerm.m_sTarget==sTarget`，返回该条目的 `m_bAllow`。

其二，**通配符且目标非空**：`tPerm.m_bTargetWildcard && !bGotEmptyTarget && (tPerm.m_bTargetWildcardAll || sphWildcardMatch(...))`，同样返回 `m_bAllow`。

这两条一旦命中就**立刻返回，不再看后面的条目**。因此规则集的顺序有意义：先匹配到的条目决定结果，后面的 allow/deny 都无法翻盘。源码没有任何「优先级排序」或「按特异性筛选」的步骤——顺序就是优先级。

注意第二条里的 `!bGotEmptyTarget` 守卫：目标为空时通配符不参与匹配。这避免了 `*` 把「没有目标」这件事吞掉，把空目标的情形交给下面的第三条路径处理。

### 空目标时的「deny 只在无 allow 时生效」

第三段是这段代码里最需要解释的一句注释：「actions without target deny only in case no allow rules found，the resolution goes at the next consequent statements」。

实现是：若 `bAllowEmpty && bGotEmptyTarget` 为真，则看该条目——`m_bTargetWildcardAll` 为真时**立即**返回 `m_bAllow`；否则把 `bHasAllow |= tPerm.m_bAllow` 累起来，继续遍历。

循环结束后返回 `bAllowEmpty && bHasAllow`。于是空目标下的判定是：**只要集合里存在任意一条 allow，就放行；只有一条 allow 都没有时，deny 才生效**。这与「逐条命中即返回」完全不同——空目标路径是「汇总后判定」。

`bAllowEmpty` 是调用方传进来的开关：它为假时，空目标一律走不到这一段，最终返回 `false`。

<figure class="wiki-viz" data-viz="manticore-f28-perms-match-order" data-kind="flow-chart" data-title="逐条匹配的三条路径：精确命中即返回、通配命中即返回、空目标走汇总"></figure>

### 备份权限是一条独立的兜底通道

`CheckPermsOrBackup` 的顺序是：先 `HasPerms(..., eAction, ...)`，通过就返回真；否则检查该用户是否持有 `BACKUP` 对 `*` 的权限——`HasPerms(sUser, AuthAction_e::BACKUP, "*", false)`；若连这条也没有，退回 `CheckPerms` 走正常拒绝路径（写错误、记审计）。

若 `BACKUP` 通过，再分两支：`eBackupAlsoRequires == AuthAction_e::UNKNOWN` 时**直接返回真**；否则**再查一次** `eBackupAlsoRequires` 这个动作，用 `CheckPerms`（会写错误并记审计）。

也就是说，备份权限放行时可能还要求第二个动作。这个第三参数是默认值 `UNKNOWN` 的可选参数，因此「只要备份权限」与「备份权限 + 另一动作」两种语义由同一个函数承担。

<figure class="wiki-viz" data-viz="manticore-f28-perms-backup-fallback" data-kind="state-diff" data-title="四种输入下的判定：直接通过、无备份权限、备份放行、备份 + 第二动作"></figure>

## 数据结构长什么样

### 一条规则两个通配标记

| 字段 | 含义 | 何时置位 |
|---|---|---|
| `m_eAction` | 该规则覆盖的动作 | 规则创建时指定 |
| `m_bAllow` | 允许还是拒绝 | 规则创建时指定 |
| `m_sTarget` | 目标字符串 | `SetTarget` 写入并 `Trim()` |
| `m_bTargetWildcard` | 目标里是否含通配符 | `SetTarget` 里 `HasWildcard(m_sTarget.cstr())` |
| `m_bTargetWildcardAll` | 目标是否恰好是 `*` | `SetTarget` 里 `m_sTarget=="*"` |

`SetTarget` 是唯一的写入口：先赋值、再 `Trim()`、再算两个标记。**顺序重要**——去掉首尾空白之后才判断通配符，因此 `" * "` 会被 Trim 成 `"*"` 而命中 `m_bTargetWildcardAll`；若先判后 Trim，这条规则就只会被当成「含通配符但不是全通配」，走 `sphWildcardMatch` 而不是全匹配分支。

两个标记的组合决定走哪条路径：都假走精确相等，`m_bTargetWildcard` 真走 `sphWildcardMatch`（或 `m_bTargetWildcardAll` 直接命中）。

`m_bTargetWildcardAll` 与 `m_bTargetWildcard` 不是互斥的两种取值，而是「通配」这一类的细分：`*` 必然含通配符，因此全通配规则的两个标记同时为真；而 `idx_*` 只有 `m_bTargetWildcard` 为真。代码里两处判断也印证这一点——`m_bTargetWildcardAll` 总是与 `m_bTargetWildcard` 一起出现在条件里，前者是后者的加强版。

这套分层让「全通配」能跳过字符串通配匹配而直接命中，省掉一次逐字符扫描；对空目标路径更是关键：只有全通配条目能在汇总段里提前返回，其余条目只能累加。

### 规则集是按用户索引的集合

`HasPerms` 从 `GetAuth()` 拿到用户表，用 `m_hUserPerms(sUser)` 取该用户的规则集指针，再做两道检查：指针非空、`GetLength()` 非零。任一不满足直接返回 `false`——**没有规则的用户一律无权**，这与「默认允许」相反。

`CheckPerms` 与 `CheckUnrestrictedPerms` 开头都有 `assert(IsAuthEnabled())`：这两个入口假定授权功能已开启。若不开启而调用它们，在 debug 构建下会断言失败；`CheckPermsOrBackup` 没有这条断言，因为它可能在生产路径上被调用。

### 三个入口三种问法

| 入口 | 问的是什么 | 拒绝时是否写错误与审计 |
|---|---|---|
| `CheckPerms` | 这个用户对这个动作/目标有没有权 | 是 |
| `CheckPermsOrBackup` | 同上，但可以拿备份权限兜底，可能还要第二动作 | 交给内部 `CheckPerms` |
| `CheckUnrestrictedPerms` | 这个用户能不能无限制地执行该动作 | 是（目标记为 `*`） |

三者的差别不在返回值类型（都是 `bool`），而在「问法」：前两个问具体请求，第三个问「有没有限制」。这也是为什么第三个要多扫一遍 deny 规则——它问的是「不受限」，一条 deny 就足以否定这个说法。

## 怎么实现的

### 拒绝路径统一写错误并记审计

`CheckPerms` 在 `HasPerms` 返回假时做两件事：`sError.SetSprintf("Permission denied for user '%s'", ...)`，然后 `AuthLog().AuthDenied(sUser, session::szClientName(), eAction, sTarget)`。

`CheckUnrestrictedPerms` 的拒绝路径相同，但记的 `sTarget` 是字面量 `"*"`——因为它查的就是全通配权限，拒绝时记的目标自然也是 `*`。这两处是唯一产生审计记录的地方；`CheckPermsOrBackup` 自己不记，它把记录留给内部的 `CheckPerms`。

于是「用户被拒绝」这件事在审计里总能追溯到一次具体的动作与目标，而「备份兜底放行」不留记录——因为那是放行，不是拒绝。

### 无限制权限要求「没有 deny」

`CheckUnrestrictedPerms` 的逻辑比名字复杂：先扫一遍规则集，只要存在「本动作 + `m_bAllow` 为假」的条目就把 `bHasDeny` 置真；然后要求 `!bHasDeny && HasPerms(sUser, eAction, "*", false)` 同时成立才通过。

也就是说，光有全通配的 allow 不够——哪怕同时存在一条针对本动作的 deny，整体就判为拒绝。这条设计把「deny 优先」写在无限制权限这一档上，而普通 `CheckPerms` 的精确/通配路径是「先命中先生效」。两种语义并存，方向相反。

<figure class="wiki-viz" data-viz="manticore-f28-perms-unrestricted" data-kind="matrix-grid" data-title="无限制权限的四种组合：有 deny、无 allow、两者兼备、只有 allow"></figure>

## 一次操作里数据怎么变

设用户的规则集是两条：`SEARCH` 对 `idx_a` 允许、`SEARCH` 对 `idx_*` 允许。

请求 `SEARCH` 于 `idx_a`：`ProcessPerms` 逐条走，第一条精确相等、直接返回 `true`。第二条根本没被读到——顺序决定了这里「更具体的规则先生效」。

把第一条改成 `SEARCH` 对 `idx_a` **拒绝**而第二条仍是 `idx_*` 允许：请求 `idx_a` 时第一条精确命中返回 `false`，**第二条通配允许不会翻盘**。这就是「先匹配到的条目决定结果」的实际后果：在同一动作上，`idx_a` 的 deny 比 `idx_*` 的 allow 更早生效。

再看空目标：请求 `SEARCH` 且目标为空、`bAllowEmpty = true`。两条规则都跳过前两条路径（精确相等对空串不成立、通配被 `!bGotEmptyTarget` 挡住），进入汇总段；两条都是 allow，`bHasAllow` 为真，循环结束返回 `true`。若把两条都改成 deny，`bHasAllow` 保持假，返回 `false`——**此时 deny 才生效**。

若把其中一条换成 `*` 全通配的 allow：汇总段里 `m_bTargetWildcardAll` 命中，**立即返回真**，不再等循环结束。这说明在空目标路径上，全通配条目又会回到「命中即返回」的语义。

最后看备份：请求 `SEARCH` 于 `idx_b` 被拒，但用户持有 `BACKUP` 对 `*`。`CheckPermsOrBackup` 调 `HasPerms(..., BACKUP, "*", false)`——精确相等不成立（目标 `*` 与非通配标记不符）但 `m_bTargetWildcardAll` 分支命中，返回真；若 `eBackupAlsoRequires` 是 `UNKNOWN` 就直接放行，否则再查那个动作。

再补一个「被拒两次」的顺序：设用户既没有 `SEARCH` 对 `idx_b` 的权限、也没有 `BACKUP`。`CheckPermsOrBackup` 先查主动作失败，再查备份失败，于是退回 `CheckPerms(sUser, SEARCH, idx_b, ...)`——那里才写错误并记一条审计。整个过程只留一条拒绝记录，且记录的是主动作。若用户有备份权限但第二动作也失败，则错误与审计来自第二动作那一次 `CheckPerms`，记录的 `eAction` 是 `eBackupAlsoRequires` 而不是主请求动作。

第三个场景是无限制权限的组合：设规则集里有 `SEARCH` 对 `idx_a` 的 deny、以及 `SEARCH` 对 `*` 的 allow。`CheckUnrestrictedPerms` 先扫出 `bHasDeny = true`（因为存在同动作的 deny），于是 `!bHasDeny && ...` 整体为假，直接拒绝——**尽管对 `*` 的 allow 确实存在**。若把那一条 deny 删掉，同样这份 allow 就会通过。这说明「无限制」这一档的判据不只看「有没有 allow」，还看「有没有任何一条反向证据」。

## 关键取舍

- **逐条命中即返回，顺序即优先级。** 规则集的排列顺序直接决定哪条先生效；代价是同一动作下「更具体的规则排在后面就被忽略」。
- **空目标走汇总而非逐条。** 「deny 只在无 allow 时生效」让空目标默认偏向放行；代价是同一条 deny 在「有目标」与「无目标」两种请求下结论可能相反。
- **无规则即无权。** `GetLength()` 为零时直接拒绝；代价是新建用户必须显式授予至少一条规则才能做事。
- **备份权限是独立兜底。** 它不看动作是否匹配，只看有没有 `BACKUP` 对 `*`；代价是这形成了一条旁路，且可叠加第二动作要求。
- **错误与审计只在两个函数里产生。** `CheckPermsOrBackup` 把记录交给内部的 `CheckPerms`；代价是「备份兜底放行」在审计里不留痕。

## 边界与常见误解

- **同一动作的 deny 与 allow 不是按特异性排序。** 谁在规则集里靠前谁生效；把 `idx_*` 的 allow 写在 `idx_a` 的 deny 之后，`idx_a` 就是被拒。
- **通配符在空目标上不参与匹配。** `!bGotEmptyTarget` 把 `*` 从这条路径排除，空目标交给汇总逻辑。
- **`SetTarget` 先 Trim 后判通配。** 带空白的 `" * "` 会被当成全通配；这一点只能从实现顺序读出。
- **`CheckUnrestrictedPerms` 的方向与 `CheckPerms` 相反。** 前者「一条 deny 就否」，后者「先命中就先定」；两个函数不能互相替代。
- **`CheckPermsOrBackup` 的第二动作只在备份放行时才被检查。** 直接通过主动作时不会去查 `eBackupAlsoRequires`。
- **`bAllowEmpty` 为假时空目标一律拒绝。** 空目标不会落到汇总段，而是直接返回假；想放行「无目标动作」必须显式传真。
- **无限制权限的 deny 扫描不看目标。** `bHasDeny` 只比动作与 `m_bAllow`，因此一条针对任意目标的 deny 都会挡住整档「无限制」判定。
- **拒绝记录只出现在 `CheckPerms` 与 `CheckUnrestrictedPerms` 里。** 备份兜底放行不留记录；而兜底失败时留的是最终那次拒绝的记录，不一定是主请求动作。
- **规则集为空与规则集全为 deny 的结论相同。** 两者都返回拒绝，但前者在 `HasPerms` 里就被 `GetLength()` 挡掉，后者走完 `ProcessPerms` 才返回假；对审计而言两者都会留下一条拒绝记录。

## 源码落点

- [规则结构与入口声明](/D:/opensource-repos/search/manticoresearch/src/auth/auth_perms.h#L15-L47)：`AuthAction_e`、`UserPerm_t` 五个字段、`SetTarget` 与四个检查入口、`ReadAction`/`GetActionName`。
- [逐条匹配与三条路径](/D:/opensource-repos/search/manticoresearch/src/auth/auth_perms.cpp#L17-L51)：`ProcessPerms` 的两条立即返回与空目标汇总段、注释原句。
- [取规则集与拒绝路径](/D:/opensource-repos/search/manticoresearch/src/auth/auth_perms.cpp#L52-L78)：`HasPerms` 的两道非空检查、`CheckPerms` 的错误与审计。
- [备份兜底](/D:/opensource-repos/search/manticoresearch/src/auth/auth_perms.cpp#L80-L94)：`BACKUP` 对 `*` 的查询、`UNKNOWN` 分支与第二动作复查。
- [无限制权限的 deny 扫描](/D:/opensource-repos/search/manticoresearch/src/auth/auth_perms.cpp#L96-L117)：`bHasDeny` 的累加与「两者同时成立」的判据。
- [SetTarget 的写入顺序](/D:/opensource-repos/search/manticoresearch/src/auth/auth_perms.cpp#L119-L125)：赋值、`Trim()`、两个标记的先后。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/auth/auth_perms.h` 与 `src/auth/auth_perms.cpp`，本页所有符号的出处。
- [Manticore 的授权文档](https://manual.manticoresearch.com/Security/Permissions)：本页只用来核对「规则由动作、目标与允许/拒绝三项构成」这一外部约定，不引用其示例结论。

## 与主核 / AI 的关系

授权判定决定了「一次操作能不能被执行」，而这里的规则彼此不是同一种逻辑：有目标时先命中先生效，无目标时 deny 只在没有 allow 时生效，无限制权限则一条 deny 就否。三套语义并存意味着同一个用户在不同请求形状下可能得到相反结论。对依赖权限做安全边界的流程而言，还必须知道规则集的顺序本身就是优先级——调整条目顺序会改变判定，而不是只改变可读性。
