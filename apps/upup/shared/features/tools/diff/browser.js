"use strict"
/**
 * tools/diff/browser.js —— 文本对比工具浏览器层
 * 双输入（原文 / 新文），对应源页面 run_diff 的 a / b 两侧。
 */

const createCore = require("./core.js").create
const template = require("../_shared/browser-template.js")

const mount = template.createMount(createCore, {
  label: "文本 Diff",
  placeholder: "输入原文…",
  secondaryPlaceholder: "输入新文…",
  readArgs: function (ctx) { return [ctx.primary, ctx.secondary] }
})

module.exports = { mount: mount }
