"use strict"
/**
 * tools/url-codec/browser.js —— URL 编解码工具浏览器层
 * 渲染模板见 tools/_shared/browser-template.js；模式与源页面一致：编码 / 解码。
 */

const createCore = require("./core.js").create
const template = require("../_shared/browser-template.js")

const mount = template.createMount(createCore, {
  label: "URL 编解码",
  placeholder: "输入待编码或解码的文本…",
  modes: [{ key: "encode", label: "编码" }, { key: "decode", label: "解码" }],
  readArgs: function (ctx) { return [ctx.primary, ctx.mode] }
})

module.exports = { mount: mount }
