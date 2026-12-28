import assert from "node:assert/strict";
import { test } from "node:test";

import { createOutputDecoder } from "./outputEncoding";

test("createOutputDecoder: UTF-8 多字节字符被 chunk 边界劈开也拼得回", () => {
  const text = "hello 👋 世界";
  const bytes = Buffer.from(text, "utf8");
  const decoder = createOutputDecoder("utf-8");
  let out = "";
  for (let i = 0; i < bytes.length; i += 2) out += decoder.write(bytes.subarray(i, i + 2));
  out += decoder.end();
  assert.equal(out, text);
});

test("createOutputDecoder: Windows 936 的 GBK 字节能解成中文（不会变乱码）", () => {
  // 「目录」的 GBK 字节：中文 Windows 上 cmd.exe 的输出就是这个编码。
  const gbk = Buffer.from([0xc4, 0xbf, 0xc2, 0xbc]);
  const decoder = createOutputDecoder("gbk");
  assert.equal(decoder.write(gbk) + decoder.end(), "目录");
});

test("createOutputDecoder: 未知编码名退回 UTF-8 而不是抛异常", () => {
  assert.equal(createOutputDecoder("no-such-encoding").write(Buffer.from("ok")), "ok");
});
