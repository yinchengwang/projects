"use strict"
/**
 * tools/timestamp/browser.js —— 时间戳工具浏览器层
 * 渲染模板见 tools/_shared/browser-template.js；「当前时间」对应源页面 onUseNow。
 */

const createCore = require("./core.js").create
const template = require("../_shared/browser-template.js")
const codetools = require("../../../workbench/codetools.js")

const mount = template.createMount(createCore, {
  label: "时间戳",
  placeholder: "输入时间戳或 2026-10-22 09:00:00…",
  extraActions: [{
    action: "now",
    label: "当前时间",
    onClick: function (ctx) { if (ctx.primary) ctx.primary.value = String(codetools.tsNow("ms")) }
  }],
  readArgs: function (ctx) { return [ctx.primary] }
})

module.exports = { mount: mount }
