"use strict"
/**
 * tools/json-minify/core.js —— JSON 压缩工具逻辑核（零 DOM）
 *
 * 复用 shared/workbench/codetools.js 的 jsonTransform(input, "minify")，
 * 这里只包一层「输入 → {ok,output,error}」；非法 JSON 由 codetools 抛出时转成 error。
 */

const codetools = require("../../../workbench/codetools.js")

/**
 * @returns {{run: Function}}
 */
function create () {
  /**
   * @param {string} input 原始文本
   * @returns {{ok: boolean, output: string, error: string}}
   */
  function run (input) {
    try {
      const text = String(input === undefined || input === null ? "" : input)
      if (!text.trim()) return { ok: false, output: "", error: "输入为空" }
      const out = codetools.jsonTransform(text, "minify")
      return { ok: true, output: String(out), error: "" }
    } catch (e) {
      return { ok: false, output: "", error: "JSON 压缩失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }
