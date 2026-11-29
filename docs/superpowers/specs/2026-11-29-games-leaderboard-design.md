# 游戏中心扩容与排行榜系统 —— 设计文档

**日期：** 2026-11-29
**状态：** 已确认（brainstorming 四段设计均获用户确认）
**关联模块：** `apps/web/web/games/`、`apps/web/shared/games/`、`apps/web/server/`

---

## 1. 背景与目标

游戏中心现有 4 个游戏（贪吃蛇、2048、数独、消消乐），各存一个 `bestScore`，
存在 localStorage 的 `games_` 前缀下。没有历史成绩，没有排行榜。

用户诉求三条：

1. 补充经典游戏 —— 最终定 **13 个新增**（现有 4 个之外），共 17 个
2. 所有游戏要有**得分机制**
3. 要**记录历史得分**、要有**排行榜** —— 「我会一直玩」

用户明确选择：

| 项 | 选择 |
|---|---|
| 范围 | 13 个全做 |
| 吃豆人 / 太空侵略者 | 照原样做完整版 |
| 数据存放 | **全部进数据库**，彻底不靠 localStorage |
| 排行榜形态 | 每游戏一张榜，存每局成绩 |
| 玩家 | 就用户一个人 |
| 逻辑类计分 | 基础分 − 用时与提示扣分 |

---

## 2. 技术选型

### 2.1 为什么是 SQLite

三个候选：

| 方案 | 结论 |
|---|---|
| **`node:sqlite` + 服务端接口** | ✅ 选定 |
| 纯 localStorage + 导出 JSON | 换浏览器就没了，不满足「存数据库」 |
| SQLite + localStorage 同步层 | 两边会不一致，排行榜排序得等服务端响应，复杂度不值 |

`node:sqlite` 是 **Node 24 内置模块**（已验证：Node v24.17.0 上可直接
`require("node:sqlite")`，`DatabaseSync` 可用），**零 npm 依赖**，
与本仓「零第三方依赖」的规矩一致。

### 2.2 数据库文件位置

靠环境变量 `GAMES_DB_PATH` 切换：

| 数据文件 | 位置 |
|---|---|
| 开发（默认） | `apps/web/data/games.db` |
| 安装后 | `%LOCALAPPDATA%\WorkbenchApp\games.db` |

安装包不带开发期的脏数据。

**`.gitignore` 说明**：根 `.gitignore` 已有 `data/` 一行（第 58 行），
`apps/web/data/` 已被覆盖，**不需要再加规则**。但要注意这条规则也会
ignore 其它同名目录 —— 已核对仓库现状，`apps/web/` 下当前没有 `data/` 目录，
不存在误伤。

**目录需要运行时创建**（`games-db.js` 首次启动时 `mkdirSync`），
因为 `apps/web/data/` 不会入库。

---

## 3. 数据模型

### 3.1 表结构

```sql
-- 每局成绩：排行榜的唯一真相
CREATE TABLE scores (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  game        TEXT    NOT NULL,   -- 'tetris' | 'sokoban' | 'minesweeper' | ...
  score       INTEGER NOT NULL,   -- 本局得分（已过统一计分函数）
  level       INTEGER,            -- 关卡/难度/波次，可空
  duration_ms INTEGER NOT NULL,   -- 用时
  steps       INTEGER,            -- 步数，可空
  hints       INTEGER,            -- 提示/重试次数，可空
  detail      TEXT,               -- JSON，存各游戏特有信息
  played_at   INTEGER NOT NULL    -- 时间戳（毫秒）
);

-- 关卡进度：数独解锁章节、消消乐星级等
CREATE TABLE progress (
  game       TEXT NOT NULL,
  key        TEXT NOT NULL,       -- 'chapter:3' / 'level:12'
  value      TEXT NOT NULL,       -- JSON
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (game, key)
);

-- 成就
CREATE TABLE achievements (
  id          TEXT PRIMARY KEY,
  unlocked_at INTEGER NOT NULL
);

-- 元信息：版本号、迁移标记
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
```

索引：

```sql
CREATE INDEX idx_scores_game_score ON scores(game, score DESC);
CREATE INDEX idx_scores_played_at ON scores(played_at DESC);
```

### 3.2 读写位置

- 数据库封装：`apps/web/server/games-db.js`
- 服务端路由挂载：`apps/web/server/app.js`
- 客户端调用：`apps/web/shared/games/api.js`（薄封装，页面只认它）

---

## 4. 计分模型

### 4.1 统一公式

所有游戏过同一个口径，排行榜才有可比性：

```
最终分 = 基础分 × 难度系数
       − 用时惩罚
       − 提示惩罚
       （最低 0 分）
```

- **用时惩罚**：用时超出该局 `timeCap` 的部分，每秒扣 1 分
- **提示惩罚**：提示/重试次数 × `penaltyPerHint`

```js
/**
 * 算最终得分。
 * @param {object} o
 *   o.base            基础分（各游戏自己定）
 *   o.level           关卡/难度系数（1 = 标准）
 *   o.durationMs      实际用时
 *   o.timeCap         用时封顶（毫秒）；超过部分每秒扣 1 分
 *   o.hints           提示/重试次数
 *   o.penaltyPerHint  每提示扣多少分
 * @returns {number}
 */
function computeScore (o) { ... }
```

放在 `apps/web/shared/games/scoring.js` —— 纯函数，服务端与浏览器都能用。

### 4.2 各游戏的 base 与 level

| 游戏 | base | level | timeCap | penaltyPerHint |
|---|---|---|---|---|
| 俄罗斯方块 | 消行分累加 | 1 + 等级/10 | 无 | 0 |
| 推箱子 | 1000 | 关卡难度 | 关卡基准时间 | 0 |
| 扫雷 | 难度基数（100/300/800）+ 剩余秒数×5 | 1 | 难度基准时间 | 0 |
| 连连看 | 消除数×10×连击 + 剩余时间×20 | 关卡 | 无 | 0 |
| 数字华容道 | 1000 | 尺寸系数 | 无 | 0 |
| 记忆翻牌 | 配对数×50×连对 + 剩余牌×10 | 1 | 无 | 0 |
| 打砖块 | 碎砖×10×关卡 + 剩余砖×30 + 命×100 | 关卡 | 无 | 0 |
| 太空侵略者 | 击落分累加 + 波次×50 | 波次 | 无 | 0 |
| 吃豆人 | 豆/鬼/水果分累加 + 命×500 | 关卡 | 无 | 0 |
| 黑白棋 | 赢 1000 / 负 200 | AI 难度 | 无 | 0 |
| 五子棋 | 赢 1000 / 负 200 | AI 难度 | 无 | 0 |
| 迷宫寻宝 | 关卡步数上限×10 | 关卡 | 关卡基准时间 | 0 |
| 打地鼠 | 击中×10×连击×难度 + 波次奖赏 | 难度 | 无 | 0 |
| 数独（改造） | 1000 + 星数×100 | 章节难度 | 章节基准时间 | 提示 50 |
| 消消乐（改造） | 1000 + 星数×100 | 关卡 | 关卡基准时间 | 提示 50 |
| 贪吃蛇（改造） | 现有吃食积分 | 1 | 无 | 0 |
| 2048（改造） | 现有合并积分 | 1 | 无 | 0 |

---

## 5. 架构：三层

```
web/games/pages/<game>.js       页面层：渲染、输入
shared/games/engine/<game>.js   引擎层：纯逻辑，无 DOM
shared/games/scoring.js         计分层：统一算分
```

**引擎层是纯逻辑**，可在 Node 里直接 require 跑单测 —— 与现有
`shared/games/snake.js` 的写法一致。

引擎统一形状：

```js
module.exports = {
  key: 'tetris',
  init(opts)        → { state }            开一局
  move(state, dir)  → { state, events }     移动/操作
  tick(state, dt)   → { state, events }     时间推进（重力等）
  score(state)      → number               当前局分数
  isOver(state)     → boolean
  isWin(state)      → boolean
}
```

`events` 是事件数组（`{type:'merge', value:2048}`），用于触发成就与提示。

### 5.0.1 现有 4 个引擎不套用这个形状

已核对代码 —— 现有引擎各有各的导出，**没有统一契约**：

| 引擎 | 导出 |
|---|---|
| `snake.js` | `SNAKE_CONFIG, Direction, createInitialState, generateFood, setDirection, tick, getGrid` |
| `game2048.js` | `CONFIG, createInitialState, move, canMove, keepGoing, getTileColor, getTextColor` |
| `sudoku.js` | `SUDOKU_CONFIG, createInitialState, placeNumber, eraseCell, updateConflicts, checkWin, moveCursor, setCursor, selectNumber, hint` |
| `match3.js` | `BOARD_SIZE, GEM_COLORS, SpecialType, ..., CHAPTERS, getChapterByLevel, ...`（30+ 个导出） |

**决定：新写的 13 个引擎按统一契约写；现有 4 个不强改。**

理由：强改要重写 4 个引擎 + 4 个页面的调用点，而它们的玩法本身没问题，
收益只有「新旧一致」这一点，不值。代价可控 —— 页面层本来就薄，
「这局多少分、是不是结束」这两个信息，各引擎都能提供，只是取法不同：

| 引擎 | 取分数 | 取结束状态 |
|---|---|---|
| `snake` | `state.score` | `state.gameOver` |
| `game2048` | `state.score` | `!keepGoing(state)` |
| `sudoku` | 由 `scoring.computeScore` 算 | `checkWin(state)` |
| `match3` | 由 `scoring.computeScore` 算 | `state.levelComplete` |

**做法**：新增一个薄适配层 `apps/web/shared/games/engine-adapter.js`，
把 4 个旧引擎包成新契约的样子：

```js
const ADAPTERS = {
  snake:     { init: ..., move: ..., score: s => s.score, isOver: s => s.gameOver },
  game2048:  { init: ..., move: ..., score: s => s.score, isOver: s => !keepGoing(s) },
  // ...
}
```

这样 13 个新引擎 + 4 个旧引擎对外**是同一套接口**，
页面层与计分层不用关心新旧。新引擎直接写契约，旧引擎走适配器。

### 5.1 统一输入层

`apps/web/shared/games/input.js`：

- 键盘：方向键 / WASD 移动，空格确认，`R` 重开，`Esc` 退出
- 触摸：滑动识别四方向，点击
- 手柄：不支持

### 5.2 统一页面外壳

所有游戏页共用一个壳：顶部标题 + 最高分/本局分，主体是 Canvas 或 DOM 网格，
底部固定条（得分、等级、用时、重开、退出、排行榜入口）。

---

## 6. 13 个新游戏的机制

### 第 1 批

| 游戏 | 引擎要点 | 得分 |
|---|---|---|
| 俄罗斯方块 | 10×20，7-bag 随机（不作弊）、软降/硬降、墙踢、锁定延迟、SRS 旋转 | 消行 单1/双2/三4/四8 ×(1+连击×0.5)，等级每 10 行 +1 |
| 推箱子 | 30 关关卡数据、推/拉区分、undo、胜利判定 | base 1000×关卡难度 − 超时扣 − 超步数扣 |
| 扫雷 | 难度×尺寸、首点不炸、旗标、连锁展开、计时 | 难度基数(100/300/800)+剩余秒数×5 − 超时扣 |

### 第 2 批

| 游戏 | 引擎要点 | 得分 |
|---|---|---|
| 连连看 | 棋盘配对、可连路径判定（≤2 折）、消除、补充下落、限时 | 消除 10×连击 + 剩余时间×20 |
| 数字华容道 | 3×3/4×4 滑块、打乱保证可解、逆时针公式步数 | base 1000×尺寸系数 − 超最优步数×20 |
| 记忆翻牌 | 牌对成图案、翻开计时、连对奖励 | 配对 50×连对 + 剩余牌×10 |
| 打砖块 | 挡板角度控制、砖块耐久、多关布局、球速渐增、丢球扣命 | 碎砖 10×关卡 + 剩余砖×30 + 命×100 |

### 第 3 批

| 游戏 | 引擎要点 | 得分 |
|---|---|---|
| 太空侵略者 | 敌阵 5×11 分层、4 种外星人不同分值、4 碉堡可破坏、UFO、逐波加速 | 小兵 10/20/30/50，UFO 100，波次×50 |
| 吃豆人 | 4×4 迷宫、吃豆/能量豆、4 个鬼（BFS + 随机/追踪/贪心三种性格）、水果道具、命数 | 豆 10，鬼 200，水果 100~500，命×500 |
| 黑白棋 | 8×8 合法落子（四个方向翻子）、AI（极大极小 + 位置/角落权重）、可悔棋 | 赢 1000×难度 + 净胜子×10 |

### 第 4 批

| 游戏 | 引擎要点 | 得分 |
|---|---|---|
| 五子棋 | 15×15、AI（行/列/斜连子数 + 活三冲四评估，深度 2~4 分难度）、可选禁手 | 赢 1000×难度 − 对手手数×2，负 200 |
| 迷宫寻宝 | 递归回溯生成迷宫、随机出口、计时、视野迷雾、收集道具 | base = 关卡步数上限×10 − 实际步数×5 − 超时扣 |
| 打地鼠 | 9 宫格、地鼠出现/隐藏时机、连击、难度提速 | 击中 10×连击×难度 + 波次奖赏 |

---

## 7. 排行榜与历史界面

### 7.1 游戏中心首页（改造）

每行显示：emoji、名称、最高分、局数、平均分。底部三个入口：
排行榜 / 历史记录 / 成就墙。

### 7.2 排行榜页

- 顶部下拉切游戏
- 只显示前 20 名
- 底部固定一行个人统计：最高分、名次、总局数、平均分
- 每行显示：名次、得分、时间、关卡/等级

因为只有用户一个人，榜上全是自己的历史成绩 —— 这是「一直玩」的载体。

### 7.3 历史记录页

与排行榜分开：排行榜按分数排看最高，历史按时间排看过程。

- 按时间倒序，一局一行
- 筛选：游戏 / 日期范围
- 每行可展开详情（步数、提示数、关卡、具体参数）
- 底部「清空某游戏的历史」按钮（二次确认）
- **不支持删单条**（已确认）

### 7.4 成就墙

现有 8 条保留，13 个新游戏各加 2~3 条，共约 30 条。成就也进数据库。

### 7.5 每局结算

游戏结束弹结算面板：本局得分、是否破纪录（「新纪录！1560」）、
[查看排行榜] [再玩一局]。**破纪录要有明确反馈** —— 玩久了最爽的一刻。

写库异步，不阻塞继续玩；写失败只提示一句。

---

## 8. 服务端接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/games/scores?game=&limit=20` | 排行榜 |
| GET | `/api/games/scores/stats?game=` | 个人统计（最高/局数/平均/名次） |
| GET | `/api/games/history?game=&from=&to=&limit=` | 历史记录 |
| POST | `/api/games/scores` | 写入一局，返回 `{id, rank, isBest}` |
| GET | `/api/games/progress?game=` | 读关卡进度 |
| POST | `/api/games/progress` | 写关卡进度 |
| GET | `/api/games/achievements` | 读已解锁成就 |
| POST | `/api/games/achievements` | 解锁成就 |
| GET | `/api/games/overview` | 游戏中心首页汇总 |

`POST /api/games/scores` 返回 `isBest` 与 `rank`，前端据此显示「新纪录」
并直接算出名次，不用再查一次。

### 8.1 服务端要补的基建（已核对代码）

`server/app.js` 的路由分发**已经支持任意方法**：

```js
const found = router.find(req.method, rawPath)
if (found && found.route) {
  return found.route.handler(req, res, found.params, query)
}
```

`router.add(method, pattern, handler)` 也不限 GET —— `server/router.js:55`
就是个通用方法表。**所以 POST 路由本身不用改框架。**

但**没有请求体解析器**：现有服务端全是只读 GET，`req` 的 body 从没被读过。
所以要新增一个小工具（放 `server/games-db.js` 或单独 `server/body.js`）：

```js
/**
 * 读 JSON 请求体。
 * @param {object} req
 * @param {number} [limitBytes] 上限，默认 64KB
 * @returns {Promise<object>}
 */
function readJsonBody (req, limitBytes) { ... }
```

**要点**：

- 有大小上限（防撑爆内存）—— 成绩记录本来就很小，64KB 绰绰有余
- 非法 JSON 抛 `HttpError(400)`
- 空 body 返回 `{}`，不算错

`HttpError` 已在 `server/app.js` 里存在，直接复用（`err.status` 会被
错误处理中间层识别成对应状态码）。

**不需要改的东西**：`server/static.js`（静态资源）、`server/router.js`
（方法表本来就是通用的）、现有任何 GET 接口。

---

## 9. 迁移

现有 localStorage `games_` 前缀下的数据一次性导入数据库。

**流程**：

1. 查 `meta` 表有没有 `migrated_from_localstorage`
2. 没有 → 扫 localStorage 所有 `games_` 开头的键
3. 解析成 scores / progress / achievements 三类
4. 写库，打标记
5. 删掉这些 localStorage 键

**映射**（已核对 `shared/games/storage.js` 的真实结构）：

| 老键 | 老结构 | 新位置 |
|---|---|---|
| `games_snake` | `{bestScore: 320}` | 一条 `scores`（game='snake'，score=320，`detail.migrated=true`） |
| `games_game2048` | `{bestScore: ...}` | 同上，game='game2048' |
| `games_sudoku` | `{bestScore, chapters:[{id,unlocked,stars}]}` | `scores` 一条 + `progress` 每章一行 |
| `games_match3` | `{chapters:{...}}` | `progress` 每关一行 |
| `games_achievements` | `{unlocked:[{id,unlockedAt}], progress:{}}` | `achievements` 每条一行（`unlockedAt` 沿用原值） |

**已知限制**：老的只存了最高分、没有完整历史，所以迁过去是**一条**记录而非
完整历史。数据本身的限制，无法还原（已获用户确认）。

### 9.1 现有 4 个游戏怎么切到数据库

已核对代码：`snake.js`、`game2048.js`、`sudoku.js`、`match3.js` 这 4 个引擎
**直接调用 `storage.js`**（共 22 处调用点），不是页面层统一收口。

所以不能只是加一层新 API —— 得改这 4 个引擎的存档读写点。策略：

| 做法 | 说明 |
|---|---|
| **第 0 批做「双写过渡」** | 引擎写库的同时仍写 localStorage（`storage.js` 保留），保证任何时候回滚都不丢数据 |
| **切到纯库** | 第 0 批验收通过后，把 `storage.js` 降级为「只读老数据 + 迁移用」，新逻辑一律走 `api.js` |

具体改动点（4 个引擎 + 页面）：

| 文件 | 改什么 |
|---|---|
| `shared/games/snake.js` | `updateSnakeBestScore` → 改调 `api.saveScore()` |
| `shared/games/game2048.js` | 同上（`createInitialState(bestScore)` 的入参改成从 API 取） |
| `shared/games/sudoku.js` | 章节/星数读写 → `api.saveProgress()` / `api.loadProgress()` |
| `shared/games/match3.js` | 同上 |
| `shared/games/achievements.js` | 解锁写入 → `api.saveAchievement()` |
| `shared/games/storage.js` | 降级为迁移期只读 + 迁移函数 |
| `web/games/pages/index.js` | 汇总数据从 `storage.getOverview()` 改成 `api.getOverview()` |

**迁移必须幂等**：靠 `meta` 表标记，重复启动不会重复导入；导入成功后删掉
对应的 localStorage 键，避免两边不一致。

**幂等**：靠 `meta` 标记，重复启动不会重复导入。

---

## 10. 测试策略

| 层 | 怎么测 |
|---|---|
| 引擎层 | 纯逻辑，Node 里直接 require。13 个引擎各一组：初始状态、合法/非法移动、得分、胜负判定 |
| 计分层 | `computeScore` 边界：负数夹 0、超时扣分、提示扣分、难度系数 |
| 数据库层 | `node:sqlite` 同步 API，直接测：建表、写入、排行榜排序、统计聚合、迁移幂等 |
| 接口层 | 起真服务，HTTP 打一遍：写 → 读榜 → 读统计 → 读历史 |
| 页面层 | 现有 35 组测试保持绿；新页面照现有写法补 |

**引擎层是重点** —— 13 个游戏的逻辑都在这。

---

## 11. 交付批次

| 批次 | 内容 | 验收 |
|---|---|---|
| **第 0 批** | 数据库层 + 计分层 + 接口 + 迁移 + 排行榜/历史 UI（**用现有 4 个游戏先打通全链路**） | 现有游戏能进榜、能看历史 |
| **第 1 批** | 俄罗斯方块、推箱子、扫雷 | 3 个新游戏能玩能进榜 |
| **第 2 批** | 连连看、数字华容道、记忆翻牌、打砖块 | 4 个 |
| **第 3 批** | 太空侵略者、吃豆人、黑白棋 | 3 个（最重的） |
| **第 4 批** | 五子棋（AI）、迷宫寻宝、打地鼠 | 3 个 |

**第 0 批是关键** —— 先用现有游戏把「数据库 → 计分 → 排行榜 → 历史」这条链路
跑通，确认没坑，再往上加游戏。13 个游戏直接铺开的话，出了问题分不清是引擎
的错还是链路的错。

每批独立提交、独立可玩。

---

## 12. 风险与对策

| 风险 | 对策 |
|---|---|
| 13 个游戏工程量大，一次做不完 | 分 5 批；第 0 批先验证链路 |
| 吃豆人 AI 寻路、黑白棋 AI 评估函数易写崩 | 引擎层独立测；AI 是纯函数（局面 → 落子），可单测 |
| 俄罗斯方块旋转/踢墙规则易出 bug | 严格照 SRS 标准实现，用业界标准测试局面对照 |
| 数据库文件损坏 | 启动时 `PRAGMA integrity_check`；坏了则重建并提示数据丢失 |
| 多标签页并发写 | SQLite 开 WAL 模式；写接口用 `INSERT`，不覆盖 |
| 现有测试受影响 | `node tests/run-all.js` 必须一直绿；数据库是新增文件，不改现有 `games_` 读路径 |

---

## 13. 明确不做

- 在线排行榜 / 多人对战（只有用户一个人）
- 手柄支持（键盘 + 触摸够用）
- 游戏音效（需音频资源，且无声环境难验证）
- 不改现有 4 个游戏的玩法 —— 只改计分与存档去向
- 不做移动端 App —— 仍是本机 Web 应用
- 历史记录不支持删单条（只支持清空某游戏全部历史）

---

## 14. 相关文件

```
apps/web/
├── server/
│   ├── games-db.js          新增：SQLite 封装（建表/迁移/查询）
│   └── app.js               修改：挂 9 个游戏接口
├── shared/games/
│   ├── api.js               新增：客户端调用封装
│   ├── scoring.js           新增：统一算分
│   ├── input.js             新增：统一输入层
│   ├── engine/              新增：13 个游戏引擎（纯逻辑）
│   ├── engine-adapter.js    新增：把 4 个旧引擎包成统一契约
│   ├── storage.js           修改：降级为「迁移期只读 + 迁移函数」
│   ├── achievements.js      修改：解锁改走 api.js
│   ├── snake.js             修改：最高分改走 api.js
│   ├── game2048.js          修改：同上
│   ├── sudoku.js            修改：关卡进度改走 api.js
│   └── match3.js            修改：同上
├── web/games/
│   ├── pages/
│   │   ├── index.js         修改：游戏中心首页
│   │   ├── leaderboard.js   新增：排行榜页
│   │   ├── history.js       新增：历史记录页
│   │   ├── tetris.js        新增：俄罗斯方块
│   │   ├── sokoban.js       新增：推箱子
│   │   ├── minesweeper.js   新增：扫雷
│   │   ├── linkgame.js      新增：连连看
│   │   ├── sliding.js       新增：数字华容道
│   │   ├── memory.js        新增：记忆翻牌
│   │   ├── breakout.js      新增：打砖块
│   │   ├── invader.js       新增：太空侵略者
│   │   ├── pacman.js        新增：吃豆人
│   │   ├── reversi.js       新增：黑白棋
│   │   ├── gomoku.js        新增：五子棋
│   │   ├── maze.js          新增：迷宫寻宝
│   │   ├── whack.js         新增：打地鼠
│   │   └── *.js             现有 4 个游戏页面
│   ├── browser.js           修改：登记新页面
│   ├── router.js            修改：新路径
│   └── style.css            修改：新样式
├── tests/
│   ├── games-db.test.js     新增
│   ├── games-scoring.test.js 新增
│   ├── games-engine.test.js 新增
│   └── games-api.test.js    新增
└── data/games.db            运行时生成，不入库
```
