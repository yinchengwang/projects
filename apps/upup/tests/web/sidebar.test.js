"use strict"
/**
 * sidebar.test.js —— 侧栏增强层的静态契约护栏
 *
 * 侧栏是浏览器脚本，Node 里没有真实 DOM，所以这里不模拟六个交互的动画，
 * 只钉住那些「一旦写错就静默失效」的硬契约：
 *   资源引入、状态键、宽度常量、指示器不闪、手风琴写法、aria 属性、降级路径。
 * 动画手感靠人工验收清单，结构正确性靠这里 —— 两者不能互相替代。
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const path = require("node:path")

const WEB = path.resolve(__dirname, "..", "..", "client")
const read = function (rel) { return fs.readFileSync(path.join(WEB, rel), "utf8") }

const HTMLS = [
  "index.html",
  "workbench/shell.html",
  "knowledge/shell.html",
  "aitimer/shell.html",
  "trip/shell.html",
  "games/shell.html"
]

/** 去掉注释，避免文档示例被当成真规则 */
function stripComments (s) { return s.replace(/\/\*[\s\S]*?\*\//g, "") }

const js = stripComments(read("sidebar.js"))
const css = stripComments(read("sidebar.css"))

/* ---------------------------------------------------------- 资源与骨架 */

test("六个页面都引入 sidebar.css 与 sidebar.js", function () {
  HTMLS.forEach(function (f) {
    const html = read(f)
    assert.ok(html.indexOf('/sidebar.css') >= 0, f + " 缺 sidebar.css")
    assert.ok(html.indexOf('/sidebar.js') >= 0, f + " 缺 sidebar.js")
  })
})

test("首页有两层导航：nav-sec[data-sec] 与 nav-sec-body 都在", function () {
  const html = read("index.html")
  assert.ok(/class="nav-sec" data-sec="workbench"/.test(html), "首页缺 workbench 二级组")
  assert.ok(html.indexOf('class="nav-sec-body"') >= 0, "首页缺 nav-sec-body")
})

test("页面保留 .app-nav / .nav-item 类名，附着的底部导航也算", function () {
  HTMLS.forEach(function (f) {
    assert.ok(/class="app-nav"/.test(read(f)), f + " 缺 .app-nav")
  })
})

/* ------------------------------------------------------------ 状态模型 */

test("状态键与四个宽度常量与设计文档一致", function () {
  assert.ok(js.indexOf('"upup.sidebar.v1"') >= 0, "状态键不对")
  ;[[/W_MIN\s*=\s*184/, "W_MIN"], [/W_MAX\s*=\s*380/, "W_MAX"],
    [/W_DEFAULT\s*=\s*216/, "W_DEFAULT"], [/RAIL\s*=\s*64/, "RAIL"],
    [/"\(max-width:\s*860px\)"/, "860px 阈值"]].forEach(function (pair) {
    assert.ok(pair[0].test(js), pair[1] + " 缺失或数值不对")
  })
})

test("localStorage 读写都有 try/catch 降级", function () {
  assert.ok(/getItem\(KEY\)[\s\S]{0,120}catch\s*\(/.test(js), "读状态没有降级")
  assert.ok(/setItem\(KEY[\s\S]{0,120}catch\s*\(/.test(js), "写状态没有降级")
})

/* -------------------------------------------------------- 六个交互契约 */

test("折叠：--side-w 注册成 <length> 且过渡挂在 grid 轨道上", function () {
  assert.ok(/@property\s+--side-w\s*\{[^}]*syntax:\s*"<length>"/.test(css),
    "--side-w 没注册成 <length>，grid 过渡会跳变")
  assert.ok(/\.app-shell--sb\s*\{[^}]*grid-template-columns\s+280ms/.test(css),
    "主内容区没有同步过渡")
  assert.ok(/\.app-shell--sb\.is-resizing\s*\{\s*transition:\s*none/.test(css),
    "拖宽期间没关过渡，会追尾")
})

test("指示器：单一 .nav-ind 且 .active 自身不带背景（不闪的关键）", function () {
  assert.ok(/\.nav-ind\s*\{/.test(css), "缺 .nav-ind 样式")
  assert.ok(/z-index:\s*0/.test(css), "指示器 z-index 不对")
  assert.ok(/\.app-side--enh\s+\.nav-item\.active\s*\{\s*background:\s*transparent/.test(css),
    "选中项仍自带背景，切换会出现两块高亮")
  assert.ok(/getBoundingClientRect\(\)/.test(js), "指示器没用 rect 算位置")
})

test("手风琴：grid-template-rows 0fr → 1fr，不用 max-height 魔数", function () {
  // 只匹配裸选择器：增强态的 .app-side--enh .nav-sec-body 允许 0fr（JS 运行时才生效）
  assert.ok(/\.app-side--enh\s+\.nav-sec-body\s*\{[^}]*grid-template-rows:\s*0fr/.test(css),
    "增强态收起不是 0fr")
  assert.ok(/\.app-side--enh\s+\.nav-sec\.is-open\s*>\s*\.nav-sec-body\s*\{[^}]*grid-template-rows:\s*1fr/.test(css),
    "展开不是 1fr")
  assert.ok(!/max-height/.test(css), "出现了 max-height 魔数")
})

test("无 JS 降级：裸 .nav-sec-body 规则不含 grid-template-rows: 0fr", function () {
  // 去掉注释后逐段扫描：只要选择器里没有 .app-side--enh，就不允许出现收起/裁剪/入场规则
  var blocks = css.match(/[^{}]+\{[^{}]*\}/g) || []
  var bare = blocks.filter(function (block) {
    var selector = block.slice(0, block.indexOf("{"))
    return !/app-side--enh/.test(selector) && /(^|[\s>,])\.nav-sec-body/.test(selector)
  })
  // 裸 .nav-sec-body 规则要么不存在，要么不得压成 0fr / 裁剪内容
  assert.ok(bare.every(function (block) {
    return !/grid-template-rows:\s*0fr|overflow:\s*hidden|min-height:\s*0/.test(block)
  }), "裸 .nav-sec-body 规则会压成 0fr / 裁剪内容，无 JS 时二级菜单不可见")
  assert.ok(/\.app-side--enh\s+\.nav-sec-body\s*\{[^}]*grid-template-rows:\s*0fr/.test(css),
    "0fr 收起规则没挂在 .app-side--enh 下")
  assert.ok(/\.app-side--enh\s+\.nav-sec-body\s*>\s*\.nav-sec-inner\s*\{[^}]*min-height:\s*0[^}]*overflow:\s*hidden/.test(css),
    "裁剪规则未移到增强态")
  // 增强态之外的 .nav-sec-inner 只做竖排，不能带裁剪
  var inner = blocks.filter(function (block) {
    var selector = block.slice(0, block.indexOf("{"))
    return !/app-side--enh/.test(selector) && /(^|[\s>,])\.nav-sec-inner/.test(selector)
  })
  assert.ok(inner.length > 0 && inner.every(function (block) {
    return /flex-direction:\s*column/.test(block) &&
      !/grid-template-rows:\s*0fr|overflow:\s*hidden|min-height:\s*0/.test(block)
  }), "裸 .nav-sec-inner 应只做竖排，不裁剪")
})

test("无 JS 降级：裸 .nav-row / .nav-chev 不带只在增强态出现的隐藏样式", function () {
  // 口径一致性护栏：无 JS 时 .nav-row / .nav-chev 本来就不存在（由增强脚本生成），
  // 这里钉住的是「入场与箭头隐藏只挂在 .app-side--enh 下」这条口径，
  // 防止有人把 opacity: 0 / translateY 写进裸选择器，将来手写这两类节点时被静默藏掉。
  // 只看每条选择器的"主语"（最后一个组合子后面那段），避免误伤 .nav-row .nav-grip 这类后代规则。
  var blocks = css.match(/[^{}]+\{[^{}]*\}/g) || []
  var hidden = /opacity:\s*0(?![.\d])|transform:\s*translateY/
  var subject = function (selector) {
    var last = selector.split(",").pop()
    return last.trim().split(/[\s>+~]+/).pop()
  }
  var bare = blocks.filter(function (block) {
    var selector = block.slice(0, block.indexOf("{"))
    if (/app-side--enh/.test(selector)) return false
    return /^\.nav-row([.:[#]|$)|^\.nav-chev([.:[#]|$)/.test(subject(selector))
  })
  assert.ok(bare.every(function (block) { return !hidden.test(block) }),
    "裸 .nav-row / .nav-chev 规则带了 opacity: 0 / translateY，无 JS 时会误伤")
})

test("手风琴箭头有 aria-expanded 与 aria-controls，且目标节点有 id", function () {
  assert.ok(/btn\.setAttribute\("aria-expanded"/.test(js), "箭头缺 aria-expanded")
  assert.ok(/aria-controls/.test(js), "箭头缺 aria-controls")
  assert.ok(/wrap\.id\s*=/.test(js), ".nav-sec-body 没生成 id，aria-controls 悬空")
})

test("叶子模块按普通行处理：无二级组不打 nav-row--parent、不拦点击", function () {
  // 只有带 .nav-sec-body 的分组才是「父项」；学习中枢 / Wiki 检索这类叶子模块
  // 一旦被当成父项，收起态点击会被 preventDefault 拦掉，而 showFlyout 无二级又直接返回 —— 完全无响应
  assert.ok(/if\s*\(body\)\s*\{\s*row\.classList\.add\("nav-row--parent"\)/.test(js),
    "nav-row--parent 没和 body 判断绑定，叶子模块会被误标为父项")
  assert.ok(/else\s+bindLeafRow\(row\)/.test(js), "叶子行没有单独绑定")
  var leaf = (js.match(/function bindLeafRow[\s\S]*?\n  \}/) || [""])[0]
  assert.ok(leaf && !/preventDefault/.test(leaf), "bindLeafRow 拦了点击，叶子模块将无法跳转")
  assert.ok(leaf && /showTip\(row\)/.test(leaf), "bindLeafRow 收起态不出轻提示")
})

test("指示器：子行是否有效目标看所属分组 is-open，不靠行高判断", function () {
  // 收起是 grid-template-rows: 0fr 压外层，子行自身高度仍是 38px，纯高度判断恒为真
  var body = (js.match(/function syncIndicator[\s\S]*?\n  \}/) || [""])[0]
  assert.ok(body && /is-open/.test(body), "syncIndicator 没按分组展开状态判断")
  assert.ok(body && /firstDirect\(owner,\s*"nav-row"\)/.test(body), "没退回到分组父行")
})

test("浮层挂 body 且带边缘翻转", function () {
  assert.ok(/document\.body\.appendChild\(flyout\)/.test(js), "浮层没挂 body，会被 overflow 裁掉")
  assert.ok(/left\s*\+\s*fw\s*>\s*window\.innerWidth/.test(js), "缺右侧边缘翻转")
  assert.ok(/top\s*\+\s*fh\s*>\s*window\.innerHeight/.test(js), "缺底部边缘翻转")
})

test("拖宽走 Pointer Events 且用 setPointerCapture", function () {
  assert.ok(/rz\.addEventListener\("pointerdown"/.test(js), "缺拖宽 pointerdown")
  assert.ok(/setPointerCapture\(e\.pointerId\)/.test(js), "没用 setPointerCapture")
})

test("排序触摸不接管（Task 8）", function () {
  assert.ok(/function onRowDown[\s\S]{0,300}e\.pointerType\s*===\s*"touch"/.test(js),
    "Task 8 排序未在 onRowDown 中让位给触摸滚动")
})

test("排序用 Web Animations，不写 inline transform", function () {
  assert.ok(/\.animate\(\s*\[/.test(js), "让位没用 Web Animations")
  // 只约束排序行的让位动画：指示器 .nav-ind 按设计要求写 ind.style.transform 定位，不在此列
  var bodies = [
    (js.match(/function onRowMove[\s\S]*?\n  \}/) || [""])[0],
    (js.match(/function onRowKeydown[\s\S]*?\n  \}/) || [""])[0]
  ]
  assert.ok(bodies.every(function (b) { return b && !/style\.transform\s*=/.test(b) }),
    "排序行写了 inline transform，会覆盖手风琴入场")
})

test("窄屏降级：boot 检测 860px、有 teardown、还原 DOM", function () {
  assert.ok(/matchMedia\(MOBILE\)/.test(js), "boot 没检测窄屏")
  assert.ok(/if\s*\(mq\s*&&\s*mq\.matches\)\s*return/.test(js), "窄屏判断没复用已拿到的 mq")
  assert.ok(/function teardown\s*\(/.test(js), "缺 teardown")
  assert.ok(/side\.innerHTML\s*=\s*originalHTML/.test(js), "teardown 没还原原始 DOM")
  assert.ok(/prefers-reduced-motion/.test(read("style.css")), "全局动效降级规则缺失")
})

test("study / wiki 自带侧栏，脚本直接跳过", function () {
  assert.ok(/if\s*\(!side\.querySelector\("\.app-nav"\)\)\s*return/.test(js),
    "没检测 .app-nav，会污染 study / wiki")
})

test("home.js 改登录文案时先找 .nav-label", function () {
  const home = read("home.js")
  assert.ok(/querySelector\("\.nav-label"\)/.test(home), "会冲掉 sidebar 注入的图标")
})
