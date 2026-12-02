"use strict"
/**
 * tools/color/browser.js —— 颜色转换工具浏览器层
 * 渲染模板见 tools/_shared/browser-template.js；模式与需求一致：toRgb / toHex。
 */

const createCore = require("./core.js").create
const template = require("../_shared/browser-template.js")

const mount = template.createMount(createCore, {
  label: "颜色转换",
  placeholder: "输入 #0284C7 或 rgb(2, 132, 199)…",
  modes: [{ key: "toRgb", label: "转 RGB" }, { key: "toHex", label: "转 HEX" }],
  readArgs: function (ctx) { return [ctx.primary, ctx.mode] }
})

module.exports = { mount: mount }
