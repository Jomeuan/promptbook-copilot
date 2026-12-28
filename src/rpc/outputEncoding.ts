/**
 * Windows 子进程输出的解码。
 *
 * Windows 的 cmd.exe 内建命令、控制台程序写出来的不是 UTF-8，而是系统 OEM 代码页
 * （中文 Windows 是 936 = GBK）。Node 的 `Buffer.toString()` 默认按 UTF-8 解码，
 * 在中文 Windows 上 `dir` / `ipconfig` 这类输出就会变成「涓枃」式乱码。
 *
 * 这里按系统 OEM 代码页解码：非 Windows 一律 UTF-8；Windows 上 `chcp` 探测一次
 * （结果缓存）再映射到 TextDecoder 认的编码标签，探测不到就退回 UTF-8。
 */
import { execFileSync } from "node:child_process";

/** 常见 Windows 代码页 → WHATWG Encoding 标签（TextDecoder 认的名字）。 */
const CODE_PAGE_LABELS: Record<number, string> = {
  65001: "utf-8",
  936: "gbk",
  950: "big5",
  932: "shift_jis",
  949: "euc-kr",
  866: "ibm866",
  874: "windows-874",
  1250: "windows-1250",
  1251: "windows-1251",
  1252: "windows-1252",
  1253: "windows-1253",
  1254: "windows-1254",
  1255: "windows-1255",
  1256: "windows-1256",
  1257: "windows-1257",
  1258: "windows-1258",
};

let cachedCodePage: number | null | undefined;

/** 当前控制台的 OEM 代码页（如 936）；非 Windows 或探测失败返回 undefined。 */
export function windowsOemCodePage(): number | undefined {
  if (process.platform !== "win32") return undefined;
  if (cachedCodePage !== undefined) return cachedCodePage ?? undefined;
  cachedCodePage = null;
  try {
    // chcp 的输出是本地化的（「活动代码页: 936」/「Active code page: 936」），只取末尾数字。
    const out = execFileSync("cmd.exe", ["/d", "/c", "chcp"], {
      encoding: "latin1",
      windowsHide: true,
      timeout: 3000,
    });
    const match = /(\d+)\D*$/.exec(out.trim());
    if (match) cachedCodePage = Number(match[1]);
  } catch {
    cachedCodePage = null;
  }
  return cachedCodePage ?? undefined;
}

function labelForCodePage(codePage: number): string | undefined {
  const known = CODE_PAGE_LABELS[codePage];
  if (known) return known;
  // 1250–1258 是 Windows ANSI 代码页，命名规则一致。
  if (codePage >= 1250 && codePage <= 1258) return `windows-${codePage}`;
  return undefined;
}

/** 子进程输出该用的编码标签：Windows 用 OEM 代码页，其余 UTF-8。 */
export function subprocessOutputEncoding(): string {
  const codePage = windowsOemCodePage();
  if (codePage === undefined) return "utf-8";
  return labelForCodePage(codePage) ?? "utf-8";
}

export interface OutputDecoder {
  /** 喂一块 Buffer，返回已解出的文本（跨 chunk 的半截多字节字符会留到下一块拼）。 */
  write(chunk: Buffer): string;
  /** 收尾：把还压在解码器里的残字节吐出来。 */
  end(): string;
}

/**
 * 流式解码器。
 *
 * 不能直接 `chunk.toString()`：除了代码页不对，UTF-8 多字节字符被 chunk 边界劈开时
 * 还会变成 U+FFFD。TextDecoder 的 `stream: true` 会自己在块间攒状态。
 */
export function createOutputDecoder(encoding = subprocessOutputEncoding()): OutputDecoder {
  let decoder: TextDecoder;
  try {
    decoder = new TextDecoder(encoding);
  } catch {
    decoder = new TextDecoder("utf-8");
  }
  return {
    write: (chunk) => decoder.decode(chunk, { stream: true }),
    end: () => decoder.decode(),
  };
}
