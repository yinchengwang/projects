"use strict"
/**
 * tools/hash/browser.js —— 哈希工具浏览器层
 * 渲染模板见 tools/_shared/browser-template.js；算法选项与源页面一致：djb2 / crc32。
 */

const createCore = require("./core.js").create
const template = require("../_shared/browser-template.js")

const mount = template.createMount(createCore, {
  label: "Hash",
  placeholder: "输入待计算哈希的文本…",
  modes: [{ key: "djb2", label: "djb2" }, { key: "crc32", label: "crc32" }],
  readArgs: function (ctx) { return [ctx.primary, ctx.mode] }
})

module.exports = { mount: mount }
