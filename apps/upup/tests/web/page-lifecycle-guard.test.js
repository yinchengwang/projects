"use strict"
/**
 * page-lifecycle-guard.test.js —— 每页恰好一份生命周期定义的结构性护栏
 *
 * 为什么需要：功能类化时出现过「对象字面量里写了两份 onMount / onUnmount，
 * 后定义的旧版静默覆盖新版」的缺陷（knowledge 有 4 个页面踩过）——
 * 表现是 canvas 不再重绘、定时器不再清理，但页面照样渲染、测试照样绿，
 * 因为 JavaScript 的对象字面量对重复键不报错，只留最后一份。
 *
 * 这里用正则做静态扫描：统计每个页面文件里 onMount / onUnmount / onLoad / onShow
 * 的**定义次数**，同一个方法在一个文件里最多出现 1 次。
 * 只数定义（`onMount: function`、`onMount (`、`onMount:`），不数调用
 * （`this.onMount(`、`page.onMount`）。
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const path = require("node:path")

/** 需要扫描的顶层模块（全部 6 个前端模块） */
const MODULES = ["workbench", "knowledge", "trip", "games", "aitimer", "study"]

/** 受保护的生命周期方法 */
const LIFECYCLES = ["onMount", "onUnmount", "onLoad", "onShow"]

const CLIENT_DIR = path.join(__dirname, "..", "..", "client")

/**
 * 把注释抹成空格，保留换行与字符位置。
 *
 * 不抹注释的话，一段被注释掉的旧实现（`/* onMount: function () {} *\/`）
 * 会被当成真定义 —— 护栏就会对「已经删掉但注释还留着」的代码误报。
 * 保留换行是为了让报出来的行号仍是真实行号。
 *
 * @param {string} src 源码
 * @returns {string} 等长、等行数的源码（注释位为空格）
 */
function maskComments (src) {
  let out = src.replace(/\/\*[\s\S]*?\*\//g, function (block) {
    return block.replace(/[^\n]/g, " ")
  })
  // 行注释：只在「不是 http:// 这类协议前缀」时截断
  out = out.split("\n").map(function (line) {
    const idx = line.indexOf("//")
    if (idx < 0) return line
    if (idx > 0 && line.charAt(idx - 1) === ":") return line
    return line.slice(0, idx) + " ".repeat(line.length - idx)
  }).join("\n")
  return out
}

/**
 * 找出源码里所有生命周期**定义**的行号。
 *
 * 判据：行首（允许缩进）就是方法名，紧跟 `:` 或 `(`。
 * 这样 `this.onMount(` 与 `page.onUnmount()` 这类调用天然不匹配。
 *
 * @param {string} src 源码（未抹注释）
 * @returns {Object<string, number[]>} 方法名 → 行号数组（1 起）
 */
function findDefinitions (src) {
  const masked = maskComments(src)
  const lines = masked.split(/\r?\n/)
  const found = {}
  LIFECYCLES.forEach(function (name) { found[name] = [] })
  const re = new RegExp("^\\s*(" + LIFECYCLES.join("|") + ")\\s*[:(]")
  lines.forEach(function (line, i) {
    const m = re.exec(line)
    if (m) found[m[1]].push(i + 1)
  })
  return found
}

/**
 * 递归收集一个目录下所有 .js 文件。
 * @param {string} dir
 * @param {string[]} out
 * @returns {string[]}
 */
function walkJs (dir, out) {
  if (!fs.existsSync(dir)) return out
  fs.readdirSync(dir, { withFileTypes: true }).forEach(function (entry) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) walkJs(full, out)
    else if (/\.js$/.test(entry.name)) out.push(full)
  })
  return out
}

/**
 * 收集全部页面文件：client/<模块>/pages 下的所有 .js（含嵌套的 index.js / detail.js）。
 * @returns {string[]}
 */
function collectPageFiles () {
  const files = []
  MODULES.forEach(function (mod) {
    walkJs(path.join(CLIENT_DIR, mod, "pages"), files)
  })
  return files.sort()
}

/**
 * 把扫描结果转成「重复定义」的说明文案。
 * @param {string} file 相对仓库根的路径
 * @param {string} name 方法名
 * @param {number[]} lines 行号（>= 2 个）
 * @returns {string}
 */
function describeDuplicate (file, name, lines) {
  return file + " 里 " + name + " 定义了 " + lines.length + " 次（第 " +
    lines.join(" 行、第 ") + " 行）—— 对象字面量后定义的会静默覆盖先定义的，请删掉旧的那份"
}

// ==================== 扫描器自检 ====================
//
// 护栏本身必须可被证伪：正则写错（比如要求行首无缩进）时，
// 下面这条用例会立刻失败，而不是「永远绿、什么也没守住」。

test("扫描器能识别对象字面量里的重复定义，且不把调用当定义", function () {
  const src = [
    "const PAGE = {",                       // 1
    "  data: {},",                          // 2
    "  onMount: function (el) {",            // 3  ← 定义 1
    "    this.onMount(el)",                  // 4  ← 调用，不该数
    "    page.onUnmount()",                  // 5  ← 调用，不该数
    "  },",                                 // 6
    "  onUnmount: function () {},",          // 7  ← 定义 1
    "  onLoad () {",                         // 8  ← 方法简写定义
    "  },",                                 // 9
    "  /**",                                // 10
    "   * onShow: function () {}  注释掉的旧版不该数", // 11
    "   */",                                // 12
    "  onMount: function (el) {",            // 13 ← 定义 2（覆盖上面那份）
    "  }",                                  // 14
    "}"                                     // 15
  ].join("\n")
  const found = findDefinitions(src)
  assert.deepStrictEqual(found.onMount, [3, 13], "应只认出两处 onMount 定义：" + JSON.stringify(found.onMount))
  assert.deepStrictEqual(found.onUnmount, [7], "调用不该被算成定义：" + JSON.stringify(found.onUnmount))
  assert.deepStrictEqual(found.onLoad, [8], "方法简写 onLoad () 应被认出")
  assert.deepStrictEqual(found.onShow, [], "注释里的定义不该被认出")
  assert.strictEqual(
    describeDuplicate("a/b.js", "onMount", [3, 13]),
    "a/b.js 里 onMount 定义了 2 次（第 3 行、第 13 行）—— 对象字面量后定义的会静默覆盖先定义的，请删掉旧的那份"
  )
})

// ==================== 真实页面扫描 ====================

test("扫描覆盖 6 个模块的全部页面文件", function () {
  const files = collectPageFiles()
  assert.ok(files.length >= 50, "页面文件数偏少（" + files.length + "），扫描路径可能写错了")
  MODULES.forEach(function (mod) {
    const prefix = path.join(CLIENT_DIR, mod, "pages")
    const n = files.filter(function (f) { return f.indexOf(prefix) === 0 }).length
    assert.ok(n > 0, "模块 " + mod + " 一个页面都没扫到，路径不对")
  })
})

test("每个页面文件里，onMount / onUnmount / onLoad / onShow 最多各定义 1 次", function () {
  const files = collectPageFiles()
  const problems = []
  files.forEach(function (file) {
    const src = fs.readFileSync(file, "utf8")
    const found = findDefinitions(src)
    const rel = path.relative(path.join(__dirname, "..", "..", "..", ".."), file).replace(/\\/g, "/")
    LIFECYCLES.forEach(function (name) {
      const lines = found[name]
      if (lines.length > 1) problems.push(describeDuplicate(rel, name, lines))
    })
  })
  assert.deepStrictEqual(problems, [],
    "发现重复的生命周期定义：\n" + problems.join("\n"))
})
