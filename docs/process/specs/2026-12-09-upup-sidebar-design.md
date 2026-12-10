# upup 侧边栏交互设计

> **日期**：2026-12-09
> **范围**：`apps/upup/client` 全站左侧导航（首页 + workbench / knowledge / aitimer / trip / games 五个模块外壳）
> **状态**：设计定稿，代码已按本文实现

## 1. 问题

现有侧栏是 `style.css` 里的一段静态样式：`.nav-item.active` 直接换背景色，没有折叠、没有二级、没有宽度调整。具体痛点：

| 现象 | 根因 |
| --- | --- |
| 切页时高亮"闪一下" | 新旧项各自切换 `background`，中间没有过渡载体 |
| 窄屏以外没有收起态 | `--side-w` 是常量，没有可变入口 |
| 首页 7 个模块平铺，模块内页面无处安放 | 导航只有一层，`.nav-group` 只是个标题 |
| 侧栏宽度固定 216px，长模块名被截 | 没有可拖拽的宽度控制 |

目标是在**不引入框架、不改路由、不动服务端**的前提下，把侧栏做成一块可折叠、可排序、可调宽、带二级结构的导航，并让六个交互的手感统一。

## 2. 设计原则

1. **渐进增强，不是替换。** 页面里的 `<a class="nav-item">` 是唯一的真相来源。没有 JS 时它就是一条可用的静态导航；JS 只负责重排与加壳。JS 挂掉不能导致"没有导航"。
2. **一个变量驱动一次布局变化。** 折叠、拖宽、复位都只改 `.app-shell` 上的 `--side-w`，侧栏与主内容区共享同一条 grid 轨道，天然同帧联动，不存在两套宽度对不齐。
3. **动效只解释状态变化。** 不做装饰性动画。每一次位移都对应一个可指认的因果：高亮跟着选中项走、子项跟着展开走、让位跟着指针走。
4. **可达性不降级。** 键盘能完成全部六个操作；`aria-expanded` / `aria-current` / `role="separator"` 齐全；`prefers-reduced-motion` 由 `style.css` 的全局规则统一接管。

## 3. 信息架构

一级 = 模块，二级 = 模块内的页面。首页承载完整的两层结构：

```
程序员工作台   /workbench/
  今日         /workbench/pages/dashboard/index
  技术         /workbench/pages/tech/index
  生活  · 工具 · 我的
知识中心       /knowledge/            （首页/学习/面试/知识/计划/我的）
AI 简报        /aitimer/              （产物概览）
足迹           /trip/                 （全部记录/新增）
游戏           /games/                （全部游戏/排行榜/历史）
学习中枢       /study/                （无二级：自带内部导航）
Wiki 检索      /wiki/                 （无二级）
```

**为什么手风琴只放在首页**：首页若把 7 个模块的 30 个页面平铺，侧栏要滚两屏；模块内页只有 2–6 项，平铺一眼看完，套一层折叠反而多一次点击。所以模块外壳保持单层（`nav-group` + 若干 `nav-item`），首页用 `nav-sec` 承载两层。

## 4. 六个交互

### 4.1 滑动指示器

**做法**：整个 `.nav-tree` 里只存在一个 `.nav-ind`（绝对定位的圆角块），选中项不再自己带背景。切换时用 `getBoundingClientRect()` 差值算出目标行的 `x/y/width/height`，写进 `transform` 与宽高，靠 CSS transition 平移过去。

- `.app-side--enh .nav-item.active { background: transparent }` —— 这是不闪的关键。若保留自身背景，新项会先亮、指示器后到，中间出现两块高亮。
- 指示器 `z-index: 0`，行 `z-index: 1` 且默认透明，因此 hover 底色与指示器互不遮挡。
- 折叠、展开手风琴、拖宽都会改变行的位置，统一走 `follow(ms)`：在 `ms` 毫秒内用 `requestAnimationFrame` 连续调 `syncIndicator()`。等 `transitionend` 再归位会明显慢半拍。
- 选中项被折叠进二级菜单时，改由它的一级父项代为高亮（`.is-descendant`），而不是让指示器消失。
- 参数：`340ms cubic-bezier(.4, 0, .2, 1)`。

### 4.2 折叠侧边栏

**做法**：`.is-collapsed` 把 `--side-w` 从 216 收到 64。

- `@property --side-w { syntax: "<length>"; inherits: true }` —— 注册成 `<length>` 之后自定义属性才能被插值；不注册时 `grid-template-columns` 的过渡在部分浏览器上直接跳变。
- `.app-shell--sb { transition: grid-template-columns 280ms }`：侧栏变窄的同时主内容区变宽，是同一条轨道的两个端点。
- 文字退场：标题用 `max-width: 200px → 0` + 透明度，先压窄再淡出；行内文字用 `opacity` + `translateX(-8px)`，溢出部分由 `.app-side { overflow-x: hidden }` 裁掉。
- 图标对齐：行内 `padding-left` 从 12px 变 15px。这个数字不是随手写的 —— 收起后侧栏 64px、内边距 8px、行宽 48px，`(48 - 18) / 2 = 15`，正好让 18px 的图标落在中线。因为只差 3px，视觉上图标是"原地不动、文字退场"，而不是"图标跳过去"。
- 状态落 `localStorage`，跨页面保持。

### 4.3 手风琴

**做法**：`grid-template-rows: 0fr → 1fr`，不写 `max-height` 魔数。

```css
/* 收起 / 展开 / 裁剪只在增强态生效；无 JS 时 .nav-sec-inner 只做竖排，二级全展开 */
.app-side--enh .nav-sec-body { display: grid; grid-template-rows: 0fr; transition: grid-template-rows 300ms }
.app-side--enh .nav-sec.is-open > .nav-sec-body { grid-template-rows: 1fr }
.app-side--enh .nav-sec-body > .nav-sec-inner { min-height: 0; overflow: hidden }
.nav-sec-inner { display: flex; flex-direction: column; gap: 2px }
```

> 渐进增强护栏：裸选择器（无 `.app-side--enh`）不得写 `grid-template-rows: 0fr` / `overflow: hidden` / `min-height: 0`，否则无 JS 时二级菜单被压成 0 高度。

- 子项依次入场：每行写 `--i`，`transition-delay: calc(var(--i) * 26ms + 40ms)`；收起时延迟归零，整组一起收。
- 单开（手风琴语义）：展开一个自动关掉兄弟，避免首页 7 个组同时撑开。
- 箭头 `rotate(90deg)`，与展开同步。
- 初始状态：自动展开当前页所在的那一组；没有选中项时展开上次手动打开的那一组。

### 4.4 浮出菜单（收起态二级）

**做法**：收起状态下，一级图标不再是"跳转链接"，而是二级菜单的触发器。

- 点击一级图标 → 弹出 `.sb-flyout`；鼠标悬停 90ms 也弹（离开 150ms 收回，留出移入浮层的时间）。
- 浮层是 `position: fixed` 并挂在 `<body>` 上：侧栏有 `overflow: hidden`（为了裁文字），浮层放在里面会被裁掉。
- 边缘处理：右侧放不下就翻到图标左侧；底部超出视口就上移；顶部不越过 8px。
- 浮层首行是模块名，可点击回到模块根 —— 收起态仍然保留了"进入模块"的能力。
- 叶子项（无二级）用 `.sb-tip` 轻提示，不弹整块浮层。

### 4.5 拖拽调整宽度

**做法**：侧栏右缘一条 7px 的 `.sb-resizer`，`pointerdown` + `setPointerCapture` 接管。

- 拖动期间给 `.app-shell` 加 `.is-resizing` 关掉过渡 —— 拖宽必须 1:1 跟手，不能有 280ms 的追尾。
- 范围 184–380px：184 是"长模块名 + 图标 + 折叠按钮"仍能放下的下限，380 是再宽就失去"侧栏"语义的上限。
- 双击复位到 216px；键盘 `←/→` 每次 8px，`Shift` 24px，`Home/End` 到两端。
- `role="separator"` + `aria-orientation` + `aria-valuenow/min/max`，读屏能报出当前宽度。

### 4.6 拖拽排序

**做法**：整行可拖，5px 阈值触发，触摸不接管（触摸优先保证滚动）。

- 让位用 Web Animations 做 FLIP：先记录各行的 `top`，`insertBefore` 之后算位移差，`animate([{translateY(dy)}, {translateY(0)}])`。**不写 inline transform** —— 行上已经有手风琴入场的 `transform` 过渡，两套内联样式会互相覆盖。
- 松手写回 `localStorage`（按 section 存 href 数组），刷新后顺序保留；新增项自动追加到末尾。
- 拖完抑制一次 `click`（capture 阶段拦截），否则松手会误触导航。
- 拖拽把手 `.nav-grip` 只在 hover / focus-within 时出现：不占常态视觉，但提供"这行可以拖"的暗示。
- 键盘等价操作：`Alt + ↑/↓` 上移/下移一格，焦点跟随。

## 5. 视觉规范

| 项 | 值 |
| --- | --- |
| 侧栏宽度 | 收起 64 / 默认 216 / 最小 184 / 最大 380 |
| 行高 | 36px（`padding 9px` + 18px 图标） |
| 图标 | 一级 18px，二级 16px，线性 1.7px 描边 |
| 圆角 | 行与指示器 `--r-md`（10px），按钮 `--r-sm`（6px） |
| 二级缩进 | `padding-left: 26px`（图标列对齐一级） |
| 颜色 | 全部取 `style.css` 令牌，不新增色值 |

动效时长：

| 交互 | 时长 |
| --- | --- |
| 指示器滑动 | 340ms |
| 折叠 / 展开 | 280ms |
| 手风琴 | 300ms（子项 200–240ms + 逐项 26ms 延迟） |
| 浮层 / 提示 | 150–190ms |
| 拖拽让位 | 200ms |

## 6. 状态模型

`localStorage["upup.sidebar.v1"]`：

```json
{
  "collapsed": false,
  "width": 216,
  "open": { "workbench": true },
  "order": { "workbench": ["/workbench/pages/tech/index", "/workbench/pages/life/index"] }
}
```

写入点只有三处：折叠切换、拖宽结束、手风琴开合与排序落定。读取失败（隐私模式、脏数据）一律回落默认值，不抛错。`open` / `order` 的外层键统一取 `data-sec` 值（如 `"workbench"`），不是 href；而 `order` 数组里的元素是**行内链接的 href**（`row.dataset.key` 取自 `.nav-item` 的 `href` 属性），因为 `data-sec` 只在分组层存在，行一级没有稳定的天然标识。

## 7. DOM 契约

**输入**（静态 HTML，无 JS 也可用）：

```html
<aside class="app-side">
  <div class="app-brand"><h1 class="app-title">upup</h1></div>
  <nav class="app-nav">
    <div class="nav-sec" data-sec="workbench">          <!-- 有二级 -->
      <a class="nav-item" href="/workbench/">程序员工作台</a>
      <div class="nav-sec-body"><div class="nav-sec-inner">
        <a class="nav-item" href="/workbench/pages/tech/index">技术</a>
      </div></div>
    </div>
    <p class="nav-group">工作台页面</p>                  <!-- 纯分组标题 -->
    <a class="nav-item" href="...">今日</a>              <!-- 单层 -->
  </nav>
</aside>
```

**输出**（增强后）：`.nav-tree` > `.nav-ind` + `.nav-sec` > `.nav-row`（内含 `.nav-item`、`.nav-chev`、`.nav-grip`）+ `.nav-sec-body` > `.nav-sec-inner`。

上面是 `nav-sec`（有二级）的形态；`flat` / `label` 分组没有 `.nav-sec-body` 包裹，形态为 `.nav-tree > .nav-sec > (.nav-group?) + .nav-sec-inner > .nav-row...`。

三条约束：

1. **保留 `.app-nav` 与 `.nav-item` 类名。** `nav.js` 的"最长前缀匹配"逻辑因此完全不用改，只是多了一次调用入口 `window.UpupNav.highlight()`。
2. **文本包进 `.nav-label`。** 淡出、省略号、收起都要一个盒子。`home.js` 改登录文案时必须改 `.nav-label` 而不是 `textContent`，否则会把图标一起冲掉。
3. **`data-sec` 是排序与开合状态的键。** 手写 HTML 时给它一个稳定值，比从标题文字生成更可靠。

## 8. 可达性

- 折叠按钮：`aria-expanded` 跟随状态，`aria-label` 在"收起/展开侧边栏"之间切换。
- 当前页：`.active` + `aria-current="page"`。
- 手风琴箭头：`aria-expanded` + `aria-controls` 指向 `nav-sec-body`。
- 收起态用键盘 Tab 到一级项会自动弹浮层，`Esc` 关闭。
- 宽度手柄：`role="separator"`，可 Tab 聚焦，方向键调宽。
- 排序：`Alt + ↑/↓` 提供不依赖指针的等价路径。
- 焦点环沿用全局 `:focus-visible`，不另画。

## 9. 边界与降级

| 情况 | 行为 |
| --- | --- |
| 视口 ≤ 860px | 完全不接管，`teardown()` 还原原始 DOM，侧栏回到既有的顶部横条 |
| JS 未加载 | 静态导航可用，二级菜单全部展开可见 |
| `localStorage` 不可用 | 静默降级，状态只在当前页有效 |
| `study` / `wiki` | 它们有自己的 `.app-side` 结构，脚本检测不到 `.app-nav` 直接跳过 |
| `prefers-reduced-motion` | 全局规则把过渡压到 0.001ms，不另写分支 |
| 触摸设备 | 排序不接管，避免和纵向滚动抢手势 |

## 10. 文件变更

| 文件 | 变更 |
| --- | --- |
| `client/sidebar.css` | 新增，交互层样式，选择器全部挂在 `.app-side--enh` 下（当前重做版 606 行，原稿 613 行） |
| `client/sidebar.js` | 新增，增强脚本（当前重做版 946 行，原稿 877 行，零依赖） |
| `client/nav.js` | 暴露 `window.UpupNav`，`highlight()` 支持传根节点并写 `aria-current` |
| `client/home.js` | 登录文案改写 `.nav-label`，避免破坏图标结构 |
| `client/index.html` | 侧栏改为两层结构；修复 6 处中文乱码 |
| `client/{workbench,aitimer,games}/shell.html` | 引入 sidebar 资源；修复中文乱码 |
| `client/{trip,knowledge}/shell.html` | 引入 sidebar 资源 |

**顺带修复**：`index.html`、`workbench/shell.html`、`aitimer/shell.html`、`games/shell.html` 四个文件里存在历史遗留的编码损坏（个别汉字被替换成 `?`，同时打断了 `</a>` 等标签），本次重写时一并修正，全站 `client/` 下的 HTML/JS/CSS 现已统一为 UTF-8。

## 11. 验收清单

- [x] 切换菜单，高亮块平移过去，中途不出现两块高亮
- [x] 收起侧栏，文字先退场、图标停在视觉中线，主内容区同步变宽
- [x] 展开二级菜单，箭头旋转、子项依次入场，下方选项顺滑让位
- [x] 收起状态下点一级图标直接弹二级，不用先展开侧栏
- [x] 拖动右缘，侧栏与内容区实时联动；双击复位；键盘可调
- [x] 拖动列表项，其他项让位，松手后顺序保留
- [x] ≤860px 与无 JS 两种降级路径表现正常
- [x] `node tests/web/run-all.js` 全绿

**验证依据**：`node tests/web/sidebar.test.js` 20 条契约护栏全绿（含无 JS 降级护栏）；`node tests/web/run-all.js` 全绿（2026-12-10 实测，exit code 0）。动画手感由浏览器人工验收，自动化只守结构契约。
