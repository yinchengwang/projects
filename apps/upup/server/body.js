"use strict"
/**
 * body.js —— 请求体读取
 *
 * 现有服务端全是只读 GET，没有读请求体的能力。
 * 写接口要用 JSON 请求体，所以补这一个工具。
 */

const { HttpError } = require("./router.js")

/** 默认上限 64KB —— 成绩记录很小，够用 */
const DEFAULT_LIMIT = 64 * 1024

/**
 * 读 JSON 请求体。
 *
 * 空 body 返回 {}（不算错）。
 * 非法 JSON 或超上限抛 HttpError(400)。
 *
 * @param {object} req Node 的 IncomingMessage
 * @param {number} [limitBytes] 上限，默认 64KB
 * @returns {Promise<object>}
 */
function readJsonBody (req, limitBytes) {
  const limit = Number(limitBytes) || DEFAULT_LIMIT
  return new Promise(function (resolve, reject) {
    const chunks = []
    let size = 0
    let settled = false

    const fail = function (msg) {
      if (settled) return
      settled = true
      reject(new HttpError(400, msg))
    }

    req.on("data", function (chunk) {
      // 超限后不再累积数据，也不 destroy 连接 ——
      // destroy 会把 socket 拆掉，400 响应就送不到客户端（客户端只看到 fetch failed）。
      // 让请求流自然结束，响应才能正常写完。
      if (settled) return
      size += chunk.length
      if (size > limit) {
        fail("请求体过大（上限 " + limit + " 字节）")
        return
      }
      chunks.push(chunk)
    })
    req.on("error", function () { fail("请求体读取失败") })
    req.on("end", function () {
      if (settled) return
      const text = Buffer.concat(chunks).toString("utf8").trim()
      if (text === "") { settled = true; resolve({}); return }
      try {
        const parsed = JSON.parse(text)
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          fail("请求体必须是 JSON 对象")
          return
        }
        settled = true
        resolve(parsed)
      } catch (e) {
        fail("请求体不是合法 JSON")
      }
    })
  })
}

module.exports = { readJsonBody: readJsonBody, DEFAULT_LIMIT: DEFAULT_LIMIT }
