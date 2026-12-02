"use strict"
/**
 * tools/uuid/browser.js —— UUID 工具浏览器层
 * 无输入框；「生成」按钮对应源页面 generateUuid()（单次生成一个）。
 */

const createCore = require("./core.js").create
const template = require("../_shared/browser-template.js")

const mount = template.createMount(createCore, {
  label: "UUID",
  noInput: true,
  runAction: "generate",
  runLabel: "生成",
  readArgs: function () { return [] }
})

module.exports = { mount: mount }
