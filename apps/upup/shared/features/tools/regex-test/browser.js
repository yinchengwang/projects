"use strict"
/**
 * tools/regex-test/browser.js —— 正则测试工具浏览器层
 * 双输入（正则 / 文本）+ 修饰符（g/i/m/s，默认 g），对应源页面 run_regex。
 * core.run 的参数顺序是 (pattern, flags, text)。
 */

const createCore = require("./core.js").create
const template = require("../_shared/browser-template.js")

const mount = template.createMount(createCore, {
  label: "正则测试",
  placeholder: "输入正则表达式，如 \\d+…",
  secondaryPlaceholder: "输入待匹配的文本…",
  flags: ["g", "i", "m", "s"],
  defaultFlags: ["g"],
  readArgs: function (ctx) { return [ctx.primary, ctx.flags.join(""), ctx.secondary] }
})

module.exports = { mount: mount }
