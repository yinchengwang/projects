# upup 应用

upup 是仓库内**唯一**的本机 Web 应用入口（Node 服务，默认 5173）：一个入口串起全部模块。

原先分散的 `apps/study-hub`（学习中枢）与 `apps/wiki-rag`（Wiki 检索）已并入 upup，
分别挂到 `/study/` 与 `/wiki/` 子路径；study 是同进程路由，wiki 是内部 Python 子进程 + 反代。

```
apps/
└── upup/                  合并应用（Node 服务，5173）
    ├── server/            组合根：路由、静态托管、健康检查、study 路由、wiki 子进程/反代
    ├── shared/            共用层：core / ui / charts / platform / photos + 各模块数据层
    ├── client/            全部前端：workbench / knowledge / aitimer / trip / games / study / wiki
    ├── wiki/              wiki 子服务（Python FastAPI，内部子进程，默认 18000）
    ├── tests/             web / study / server 全部测试
    ├── preview/           页面预览工具
    └── installer/         Windows 安装包（NSIS）
```

> 历史说明：原先的 4 个微信小程序（workbench / knowledge-hub / trip-log / games）
> 已于 2026-11-26 整体移植为原生 Web 页面。更早前它们从 `engine/apps/web/`（Taro 工程）
> 原生化重写而来。

---

## 启动

```bash
node apps/upup/server/main.js
# 打开 http://127.0.0.1:5173
```

需要 Node ≥ 24。零 npm 依赖、零构建（原生 ES2020 + DOM + Canvas）。

Wiki 子服务需要 Python 依赖（FastAPI / lancedb 等）。本机解释器是 `py -3.12`，
由环境变量 `UPUP_WIKI_PYTHON` 指定；不设时用 `python`。wiki 数据落在 `apps/upup/data/wiki/`
（可用 `UPUP_DATA_DIR` 覆盖）。

## 模块

| 模块 | 路径 | 页面数 | 说明 |
|---|---|---|---|
| 程序员工作台 | `/workbench/` | 18 | 待办、技术笔记、代码片段、面试题库、资源、读书、健身、心情、日程、项目集、闪念 + 10 个离线工具 |
| 知识中心 | `/knowledge/` | 17 | SM-2 间隔复习、题库与错题本、面试追踪、知识图谱（Canvas）、技术雷达（Canvas）、五年计划 |
| AI 简报 | `/aitimer/` | 3 | 浏览 AI 定时任务产物：每日简报、代码仓巡检、每日一特性深度系列 |
| 足迹 | `/trip/` | 3 | 记录走过的地方与照片（照片存 IndexedDB） |
| 游戏 | `/games/` | 5 | 贪吃蛇、2048、数独、消消乐 |
| 学习中枢 | `/study/` | — | 算法 / 数据库 / AI 三轨，判题与间隔复习（Node 同进程） |
| Wiki 检索 | `/wiki/` | — | 本地 wiki 语料的混合检索与抽取式问答（Python 子进程 + 反代） |

## 前端结构：功能类

页面的功能逻辑不写在页面里，而是抽成**功能类**，两层一目录：

```
shared/features/<功能>/
├── core.js      零 DOM 逻辑核：create(opts) -> {view, ...动作}，每个动作返回新 vm
└── browser.js   浏览器渲染层：mount(container, opts) -> {refresh, unmount, core}
```

- `core.js` 的数据来源全靠注入（`store` / `api` / `engine` / `ui`），源码里不出现 DOM，
  因此**可被小程序复用** —— 小程序侧 `setData(core.view())` 即可。
- `browser.js` 只 require `shared/`，绝不 require `client/`；class 名逐字沿用原页面，
  所以旧断言不改也能过。**渲染层不可跨端复用**：小程序侧要自己的 wxml，功能类只复用逻辑。

页面接入只有两句：`render()` 输出一个容器节点，`onMount` 里 `xxx.mount(容器)`，`onUnmount`
里 `unmount()`。**换到别的界面只需改调用**（换个容器、换份 store），功能类本身一行不改。

现有 **52 个**功能目录：

| 域 | 数量 | 功能 |
|---|---|---|
| workbench | 13 | 待办、心情、闪念、笔记、片段、面试、资源、读书、健身、日程、项目、设置、快速捕获 |
| 工具（workbench/tools） | 10 | JSON 格式化 / 压缩、Base64、URL 编解码、时间戳、UUID、哈希、颜色、正则测试、文本 diff |
| knowledge | 10 | 摘录、五年计划、图谱、题库、模拟面试、面试追踪、测验、雷达、复习、路线图 |
| trip | 3 | 列表、新建、详情 |
| games | 5 | 2048、贪吃蛇、数独、消消乐、排行榜 |
| aitimer | 2 | 每日简报、深度系列 |
| study | 9 | session / unit / library / settings / supply / today / answer / review / rounds |

接入页面共 **40 页**：workbench **16** 页（18 页里 `tech/`、`life/` 两个聚合入口未接；其中
`tech/notes/detail`、`tech/snippets/detail`、`tech/interview/detail` 三个详情页只 require
`core.js` 取数据，不挂 `browser.js`）+ knowledge **10** 页 + trip/games/aitimer **9** 页
（trip 3 + games 4 + aitimer 2）+ study **5** 页（在册页；today/answer/review/rounds 四页已退役，
功能类保留但不接页面）。

### 测试：三层 + 护栏

`tests/features/` 共 **108 个套件**，每功能两个（core 无 DOM / browser 有 DOM），另加 4 个专项：

| 层 | 文件 | 断言什么 |
|---|---|---|
| L1a 逻辑核 | `tests/features/*-core.test.js` | 纯 vm 与动作，不涉 DOM |
| L1b 渲染层 | `tests/features/*-browser.test.js` | dom-stub 里挂载、点击、`unmount` 清理 |
| L2 搬家 | `tests/features/todo-move.test.js`、`mood-move.test.js` | 同一 store 挂两个容器互相同步、卸载互不干扰 |
| L3 护栏 | `tests/features/architecture-guard.test.js` | 4 条：browser 不 require `client/`、core 源码无 DOM 字样、删 DOM 全局后 core 仍能 require 并导出 `create`、core/browser 成对存在 |
| L3 加载顺序 | `tests/features/study-loading-order.test.js` | 按 `client/study/index.html` 真实 `<script>` 顺序加载，证明页面能拿到功能类 |

52 功能 × 2 + 搬家 2 + 护栏 1 + 加载顺序 1 = **108**。一键跑：
`cd apps/upup && node tests/features/run-all.js`。

### 加载通道（两个，别混）

- workbench / knowledge / trip / games / aitimer：走 `client/cjs-loader.js` 的 CommonJS 通道。
  页面 `require` 的功能类必须先在模块 `browser.js` 的 `PRELOAD` 列表里按 **core → browser**
  顺序预载，否则 cjs-loader 同步 require 会崩。
- **study 是例外**：功能类写成 UMD，浏览器里由 `client/study/index.html` 的 `<script>` 直挂
  `window.StudyHubFeatures.<功能>.{Core,Browser}`，不经 cjs-loader。且这些 `<script>` 排在
  页面脚本**之后**，所以页面里必须**在渲染时求值** `currentFeature()` —— 在 IIFE 顶部缓存成
  常量会永远拿到 `null`（这个坑真实发生过，见 `study-loading-order.test.js`）。

## 数据存哪

| 数据 | 存储 | 说明 |
|---|---|---|
| workbench / knowledge / trip 的业务数据 | `localStorage`，`db:` 前缀 | 按数据域分键 |
| games 的存档 | `localStorage`，`games_` 前缀 | 与上面不冲突 |
| trip 的照片 | **IndexedDB** | 单条记录最多 9 张 × 5MB |
| study 的业务数据 | `apps/upup/data/study/app.db` | SQLite，可用 `UPUP_DATA_DIR` 覆盖 |
| wiki 的索引 | `apps/upup/data/wiki/` | chunks / vectors / lancedb |

全部数据只在本机，不上传任何服务器。

### AI 简报模块（`/aitimer/`）

**唯一一个「数据在磁盘上、不在浏览器里」的模块。** 它读取仓库根的 `ai-timer/` 目录 ——
那是 3 个 AI 定时任务的产物目录（详见 [`../ai-timer/README.md`](../ai-timer/README.md)）。

`ai-timer/` 被 `.gitignore` 忽略，所以**新克隆的仓可能没有这个目录**。
模块对此做了兜底：目录不存在时接口返回 200 + `exists: false`，前端显示空态而不是报错。

可用 `AI_TIMER_ROOT` 环境变量覆盖 `ai-timer` 根目录（测试用）。

## 测试

```bash
cd apps/upup && node tests/features/run-all.js      # 功能类 108 套件
cd apps/upup && node tests/web/run-all.js
cd apps/upup && node tests/study/run-all.js
cd apps/upup && node --test tests/server/*.test.js
cd apps/upup && py -3.12 -m pytest wiki/tests -q
cd apps/upup && node tests/e2e-upup.js              # 端到端 5 入口
```

功能类的结构、分层与已知缺陷史见
[`../docs/superpowers/notes/2026-12-03-feature-modules-summary.md`](../docs/superpowers/notes/2026-12-03-feature-modules-summary.md)。

## 页面预览

```bash
node apps/upup/preview/open.js
# 打开 http://127.0.0.1:5173/preview.html
```

不是截图 —— 数据真、交互真、Canvas 真在画。零 npm 依赖。
详见 [`upup/preview/README.md`](upup/preview/README.md)。

## Windows 安装包

```bash
node apps/upup/installer/build.js
# 产物：build/upup/
```

自带 Node 运行时、开始菜单与桌面入口，逐用户安装不需要管理员权限。
wiki 的 Python 依赖不打入安装包。
详见 [`upup/installer/README.md`](upup/installer/README.md)。

## 远程部署

部署模板在 [`upup/deploy/`](upup/deploy/README.md)（systemd unit、Nginx 示例、setup.sh）。

> ⚠️ **安全警告**：当前 P2 版本**没有任何鉴权**。只允许在本地、内网或 VPN 里运行。
> `HOST=0.0.0.0` 仅用于受控网络验证；**公网开放必须等 P3 鉴权完成且 HTTPS 配置就绪**，
> 否则任何能访问端口的人都能读写全部模块数据。
