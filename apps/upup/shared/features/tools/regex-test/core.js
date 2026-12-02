"use strict"
/**
 * tools/regex-test/core.js —— 正则测试工具逻辑核（零 DOM）
 *
 * 真实签名与简报表不同：codetools.testRegex(pattern, input, flags)，
 * 参数顺序是「模式 → 文本 → flags」，返回对象：
 *   {matched, matchCount, groups, groupsArr, highlighted, error?}
 * 这里按 run(pattern, flags, text) 的对外口径适配，并转成结果文本。
 */

const codetools = require("../../../workbench/codetools.js")

/**
 * @returns {{run: Function}}
 */
function create () {
  /**
   * @param {string} pattern 正则表达式文本
   * @param {string} flags 修饰符（如 "g"、"gi"）
   * @param {string} text 待匹配文本
   * @returns {{ok: boolean, output: string, error: string}}
   */
  function run (pattern, flags, text) {
    const p = String(pattern === undefined || pattern === null ? "" : pattern)
    const f = String(flags === undefined || flags === null ? "" : flags)
    const t = String(text === undefined || text === null ? "" : text)
    try {
      const r = codetools.testRegex(p, t, f)
      if (r.error) return { ok: false, output: "", error: "正则表达式错误：" + r.error }
      const output = r.matched
        ? "命中 " + r.matchCount + " 处\n高亮：" + r.highlighted.map(function (seg) {
            return (seg.hit ? "[" : "") + seg.value + (seg.hit ? "]" : "")
          }).join("")
        : "无命中"
      return { ok: true, output: output, error: "" }
    } catch (e) {
      return { ok: false, output: "", error: "正则测试失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }
