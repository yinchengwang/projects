"use strict"
/**
 * tools/base64/core.js —— Base64 编解码工具逻辑核（零 DOM）
 * 复用 codetools.js 的 base64Encode / base64Decode（纯 JS、UTF-8 安全）。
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
        return { ok: true, output: codetools.base64Encode(text), error: "" }
      }
      if (mode === "decode") {
        return { ok: true, output: codetools.base64Decode(text), error: "" }
      }
      return { ok: false, output: "", error: "未知模式：" + mode }
    } catch (e) {
      return { ok: false, output: "", error: "Base64 处理失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }
