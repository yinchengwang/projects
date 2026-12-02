"use strict"
/**
 * tools/json-minify/browser.js —— JSON 压缩工具浏览器层
 * 渲染模板见 tools/_shared/browser-template.js；输入为单文本框。
 */

const createCore = require("./core.js").create
const template = require("../_shared/browser-template.js")

const mount = template.createMount(createCore, {
  label: "JSON 压缩",
  placeholder: "输入待压缩的 JSON…",
  readArgs: function (ctx) { return [ctx.primary] }
})

module.exports = { mount: mount }
