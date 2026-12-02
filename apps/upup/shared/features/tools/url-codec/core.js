"use strict"
/**
 * tools/url-codec/core.js —— URL 编解码工具逻辑核（零 DOM）
 * 复用 codetools.js 的 urlEncode / urlDecode。
 */

const codetools = require("../../../workbench/codetools.js")

/**
 * @returns {{run: Function}}
 */
function create () {
  /**
   * @param {string} input 原始文本
   * @param {string} mode "encode" | "decode"
   * @returns {{ok: boolean, output: string, error: string}}
   */
  function run (input, mode) {
    try {
      const text = String(input === undefined || input === null ? "" : input)
      if (mode === "encode") {
        return { ok: true, output: codetools.urlEncode(text), error: "" }
      }
      if (mode === "decode") {
        return { ok: true, output: codetools.urlDecode(text), error: "" }
      }
      return { ok: false, output: "", error: "未知模式：" + mode }
    } catch (e) {
      return { ok: false, output: "", error: "URL 处理失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }
