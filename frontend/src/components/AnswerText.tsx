import { DownloadOutlined } from "@ant-design/icons";
import { Button, Pagination, Typography } from "antd";
import { useMemo, useState, type ReactNode } from "react";

type Block =
  | { kind: "paragraph"; text: string }
  | { kind: "list"; items: string[] }
  | { kind: "table"; header: string[]; rows: string[][] };

export function AnswerText({ text }: { text: string }) {
  const blocks = blocksFrom(text);
  return (
    <div className="answer-text" style={{ lineHeight: 1.65 }}>
      {blocks.map((block, index) =>
        block.kind === "table" ? (
          <AnswerTable key={index} header={block.header} rows={block.rows} />
        ) : block.kind === "list" ? (
          <ul key={index} style={{ margin: "4px 0 12px", paddingInlineStart: 22 }}>
            {block.items.map((item, itemIndex) => (
              <li key={itemIndex} style={{ marginBottom: 6 }}>
                {inline(item)}
              </li>
            ))}
          </ul>
        ) : (
          <p key={index} style={{ margin: "0 0 10px" }}>
            {inline(block.text)}
          </p>
        ),
      )}
    </div>
  );
}

const PAGE_ROWS = 25;
const NUMBER = /^-?\d[\d,]*(\.\d+)?%?$/;

function cellStyle(header: boolean, numeric: boolean, shaded: boolean): React.CSSProperties {
  return {
    border: "1px solid #e1e4ea",
    padding: "4px 10px",
    textAlign: numeric ? "right" : "left",
    whiteSpace: "nowrap",
    background: header ? "#eef1f6" : shaded ? "#fafbfd" : "#fff",
    fontWeight: header ? 600 : undefined,
    fontVariantNumeric: numeric ? "tabular-nums" : undefined,
    position: header ? "sticky" : undefined,
    top: header ? 0 : undefined,
  };
}

function csvOf(header: string[], rows: string[][]): string {
  const quote = (cell: string) => (/[",\n]/.test(cell) ? `"${cell.replace(/"/g, '""')}"` : cell);
  return [header, ...rows.map((row) => header.map((_, index) => row[index] ?? ""))]
    .map((line) => line.map(quote).join(","))
    .join("\n");
}

function AnswerTable({ header, rows }: { header: string[]; rows: string[][] }) {
  const [page, setPage] = useState(1);
  const numeric = useMemo(
    () =>
      header.map((_, column) => {
        const values = rows.map((row) => row[column] ?? "").filter((value) => value !== "");
        return values.length > 0 && values.every((value) => NUMBER.test(value));
      }),
    [header, rows],
  );
  const paged = rows.length > PAGE_ROWS;
  const shown = paged ? rows.slice((page - 1) * PAGE_ROWS, page * PAGE_ROWS) : rows;

  function download() {
    const url = URL.createObjectURL(new Blob([csvOf(header, rows)], { type: "text/csv;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "result.csv";
    link.click();
    URL.revokeObjectURL(url);
  }

  return (
    <div style={{ margin: "4px 0 12px" }}>
      <div style={{ alignItems: "center", display: "flex", gap: 8, justifyContent: "space-between", marginBottom: 4 }}>
        <Typography.Text type="secondary">
          {rows.length.toLocaleString()} row{rows.length === 1 ? "" : "s"} · {header.length} column
          {header.length === 1 ? "" : "s"}
        </Typography.Text>
        <Button size="small" icon={<DownloadOutlined />} onClick={download}>
          Download CSV
        </Button>
      </div>
      <div style={{ maxHeight: 420, overflow: "auto", border: "1px solid #e1e4ea", borderRadius: 6 }}>
        <table style={{ borderCollapse: "separate", borderSpacing: 0, fontSize: 13, minWidth: "100%" }}>
          <thead>
            <tr>
              {header.map((cell, cellIndex) => (
                <th key={cellIndex} style={cellStyle(true, numeric[cellIndex], false)}>
                  {inline(cell)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {shown.map((row, rowIndex) => (
              <tr key={rowIndex}>
                {header.map((_, cellIndex) => (
                  <td key={cellIndex} style={cellStyle(false, numeric[cellIndex], rowIndex % 2 === 1)}>
                    {inline(row[cellIndex] ?? "")}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {paged ? (
        <Pagination
          size="small"
          current={page}
          pageSize={PAGE_ROWS}
          total={rows.length}
          showSizeChanger={false}
          onChange={setPage}
          style={{ marginTop: 6 }}
        />
      ) : null}
    </div>
  );
}

const TABLE_LINE = /^\s*\|.*\|\s*$/;
const TABLE_SEPARATOR = /^\s*\|(?:\s*:?-{3,}:?\s*\|)+\s*$/;

function cellsOf(line: string): string[] {
  return line
    .trim()
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split(/(?<!\\)\|/)
    .map((cell) => cell.trim().replace(/\\\|/g, "|"));
}

function blocksFrom(text: string): Block[] {
  const blocks: Block[] = [];
  let paragraph: string[] = [];
  let items: string[] = [];

  const flushParagraph = () => {
    const joined = paragraph.join(" ").trim();
    paragraph = [];
    if (joined) {
      blocks.push({ kind: "paragraph", text: joined });
    }
  };
  const flushList = () => {
    if (items.length > 0) {
      blocks.push({ kind: "list", items });
      items = [];
    }
  };

  const lines = text.replace(/\r\n/g, "\n").split("\n");
  for (let position = 0; position < lines.length; position += 1) {
    const line = lines[position];
    if (TABLE_LINE.test(line) && TABLE_SEPARATOR.test(lines[position + 1] ?? "")) {
      flushParagraph();
      flushList();
      const rows: string[][] = [];
      let next = position + 2;
      while (next < lines.length && TABLE_LINE.test(lines[next])) {
        rows.push(cellsOf(lines[next]));
        next += 1;
      }
      blocks.push({ kind: "table", header: cellsOf(line), rows });
      position = next - 1;
      continue;
    }
    const bullet = /^\s*(?:[-*]|\d+[.)])\s+(.*)$/.exec(line);
    if (bullet) {
      flushParagraph();
      items.push(bullet[1]);
      continue;
    }
    if (!line.trim()) {
      flushParagraph();
      flushList();
      continue;
    }
    flushList();
    paragraph.push(line.trim());
  }
  flushParagraph();
  flushList();
  return blocks;
}

function inline(text: string): ReactNode[] {
  return text.split(/(\*\*[^*]+?\*\*)/g).map((part, index) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      return <strong key={index}>{part.slice(2, -2)}</strong>;
    }
    return part;
  });
}
