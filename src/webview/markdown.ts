/**
 * 轻量 Markdown 渲染器（无第三方依赖，打包进 webview.js）。
 *
 * 只覆盖聊天回复里真正会用到的语法：标题、段落、换行、列表、引用、表格、
 * 分割线、围栏代码块（带复制按钮）、行内代码 / 粗体 / 斜体 / 删除线 / 链接。
 * 所有文本先转义再拼标签，链接只允许 http(s) / mailto / 页内锚点。
 */

const ESCAPES: Record<string, string> = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

export function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (ch) => ESCAPES[ch] ?? ch);
}

const SAFE_LINK = /^(?:https?:|mailto:|#)/i;

function renderInline(source: string): string {
  const codes: string[] = [];
  let out = source.replace(/`([^`\n]+)`/g, (_match, code: string) => {
    codes.push(code);
    return `\u0000C${codes.length - 1}\u0000`;
  });

  out = escapeHtml(out);
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (match, label: string, url: string) => {
    if (!SAFE_LINK.test(url)) return match;
    return `<a href="${url}" rel="noopener noreferrer">${label}</a>`;
  });
  out = out.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/__([^_\n]+)__/g, "<strong>$1</strong>");
  out = out.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
  out = out.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
  out = out.replace(/(^|[^_])_([^_\n]+)_(?!_)/g, "$1<em>$2</em>");

  return out.replace(/\u0000C(\d+)\u0000/g, (_match, index: string) => {
    const code = codes[Number(index)] ?? "";
    return `<code>${escapeHtml(code)}</code>`;
  });
}

const FENCE = /^\s*(`{3,}|~{3,})\s*([^\s`]*)/;
const BLOCK_START = [
  /^\s*(`{3,}|~{3,})/,
  /^#{1,6}\s+/,
  /^\s*>\s?/,
  /^\s*(?:[-*+]|\d+[.)])\s+/,
  /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/,
];

function isBlockStart(line: string): boolean {
  return BLOCK_START.some((pattern) => pattern.test(line));
}

function splitRow(line: string): string[] {
  let text = line.trim();
  if (text.startsWith("|")) text = text.slice(1);
  if (text.endsWith("|")) text = text.slice(0, -1);
  return text.split("|").map((cell) => cell.trim());
}

function isTableSeparator(line: string): boolean {
  if (!line.includes("|")) return false;
  const cells = splitRow(line);
  return cells.length > 0 && cells.every((cell) => /^:?-{3,}:?$/.test(cell));
}

function renderTable(headerLine: string, rows: string[][]): string {
  const header = splitRow(headerLine);
  const head = header.map((cell) => `<th>${renderInline(cell)}</th>`).join("");
  const body = rows
    .map(
      (row) =>
        `<tr>${header
          .map((_cell, index) => `<td>${renderInline(row[index] ?? "")}</td>`)
          .join("")}</tr>`,
    )
    .join("");
  return `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}

export function renderMarkdown(source: string): string {
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  const html: string[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i] ?? "";

    // 围栏代码块（未闭合时把剩余内容都当代码，适配流式输出）
    const fence = FENCE.exec(line);
    if (fence) {
      const marker = (fence[1] ?? "```").slice(0, 1);
      const length = (fence[1] ?? "```").length;
      const lang = fence[2] ?? "";
      const close = new RegExp(`^\\s*${marker}{${length},}\\s*$`);
      i += 1;
      const code: string[] = [];
      while (i < lines.length) {
        const current = lines[i] ?? "";
        if (close.test(current)) {
          i += 1;
          break;
        }
        code.push(current);
        i += 1;
      }
      const label = lang ? escapeHtml(lang) : "text";
      html.push(
        `<div class="code-block"><div class="code-head"><span class="code-lang">${label}</span>` +
          `<button class="copy-btn" type="button" data-copy>复制</button></div>` +
          `<pre><code>${escapeHtml(code.join("\n"))}</code></pre></div>`,
      );
      continue;
    }

    if (!line.trim()) {
      i += 1;
      continue;
    }

    if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      html.push("<hr />");
      i += 1;
      continue;
    }

    const heading = /^(#{1,6})\s+(.*)$/.exec(line);
    if (heading) {
      const level = (heading[1] ?? "#").length;
      html.push(`<h${level}>${renderInline(heading[2] ?? "")}</h${level}>`);
      i += 1;
      continue;
    }

    if (/^\s*>\s?/.test(line)) {
      const quoted: string[] = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i] ?? "")) {
        quoted.push((lines[i] ?? "").replace(/^\s*>\s?/, ""));
        i += 1;
      }
      html.push(`<blockquote>${renderMarkdown(quoted.join("\n"))}</blockquote>`);
      continue;
    }

    if (line.includes("|") && isTableSeparator(lines[i + 1] ?? "")) {
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length) {
        const current = lines[i] ?? "";
        if (!current.trim() || !current.includes("|")) break;
        rows.push(splitRow(current));
        i += 1;
      }
      html.push(renderTable(line, rows));
      continue;
    }

    if (/^\s*(?:[-*+]|\d+[.)])\s+/.test(line)) {
      const ordered = /^\s*\d+[.)]\s+/.test(line);
      const items: string[] = [];
      while (i < lines.length) {
        const current = lines[i] ?? "";
        const match = ordered
          ? /^\s*\d+[.)]\s+(.*)$/.exec(current)
          : /^\s*[-*+]\s+(.*)$/.exec(current);
        if (match) {
          items.push(match[1] ?? "");
          i += 1;
          continue;
        }
        if (/^\s+/.test(current) && current.trim() && items.length > 0) {
          items[items.length - 1] = `${items[items.length - 1]} ${current.trim()}`;
          i += 1;
          continue;
        }
        break;
      }
      const tag = ordered ? "ol" : "ul";
      html.push(
        `<${tag}>${items.map((item) => `<li>${renderInline(item)}</li>`).join("")}</${tag}>`,
      );
      continue;
    }

    const paragraph: string[] = [];
    while (i < lines.length) {
      const current = lines[i] ?? "";
      if (!current.trim() || isBlockStart(current)) break;
      if (current.includes("|") && isTableSeparator(lines[i + 1] ?? "")) break;
      paragraph.push(current.trim());
      i += 1;
    }
    if (paragraph.length > 0) {
      html.push(`<p>${paragraph.map((text) => renderInline(text)).join("<br />")}</p>`);
    } else {
      // 兜底：避免任何意外分支导致死循环
      i += 1;
    }
  }

  return html.join("\n");
}
