"use strict"
/**
 * tools/json-format/browser.js —— JSON 格式化工具浏览器层
 * 渲染模板见 tools/_shared/browser-template.js；输入为单文本框。
 */

const createCore = require("./core.js").create
const template = require("../_shared/browser-template.js")

const mount = template.createMount(createCore, {
  label: "JSON 格式化",
  placeholder: "输入待格式化的 JSON…",
  readArgs: function (ctx) { return [ctx.primary] }
})

module.exports = { mount: mount }
