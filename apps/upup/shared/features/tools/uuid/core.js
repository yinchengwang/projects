"use strict"
/**
 * tools/uuid/core.js —— UUID 生成工具逻辑核（零 DOM）
 * 复用 codetools.js 的 uuid()（RFC4122 v4），无输入。
 */

const codetools = require("../../../workbench/codetools.js")

/**
 * @returns {{run: Function}}
 */
function create () {
  /** @returns {{ok: boolean, output: string, error: string}} */
  function run () {
    try {
      return { ok: true, output: codetools.uuid(), error: "" }
    } catch (e) {
      return { ok: false, output: "", error: "UUID 生成失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }
