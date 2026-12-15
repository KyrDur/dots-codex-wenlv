// Node.js 22+, @oai/artifact-tool and jszip from the spreadsheet runtime.
// Copy this file beside that runtime's node_modules in a private scratch folder.
// node workbook.mjs archive.json report.xlsx  (one complete snapshot per run)
import fs from "node:fs/promises";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { SpreadsheetFile, Workbook } from "@oai/artifact-tool";
import JSZip from "jszip";

const mainColumns = [
  ["title", "作品", 21], ["contest", "赛事", 31], ["status", "当前状态", 15],
  ["next_step", "下一步", 33], ["reference", "投稿编号", 15],
  ["submitted_at", "投稿时间", 20], ["award", "获奖结果", 15],
  ["deadline", "截止时间", 20], ["track", "赛道", 26],
  ["amount", "奖金", 14], ["currency", "币种", 10],
  ["url", "作品网址", 35], ["source", "核验依据", 26],
];
const logColumns = [
  ["at", "时间", 21], ["title", "作品", 21], ["contest", "赛事", 31],
  ["stage", "进展", 18], ["detail", "详情", 48], ["source", "核验依据", 26],
];
const dateTime = 'yyyy-mm-dd hh:mm"   "';
const font = { name: "Helvetica Neue", size: 10, color: "#22344B" };

function requireValue(condition, reason) {
  if (!condition) throw new Error(reason);
}

function literal(value) {
  if (value == null || value === "") return null;
  requireValue(typeof value === "string" && value.length <= 32767 &&
    !/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/u.test(value), "档案文本无效");
  // The values setter interprets an initial equals sign as a formula.
  return value.startsWith("=") ? "'" + value : value;
}

function serial(value) {
  const match = typeof value === "string" &&
    /^(\d{4}-\d\d-\d\d)(?:[T ](?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d))?$/.exec(value);
  requireValue(match && Number.isFinite(Date.parse(value)) &&
    new Date(match[1]).toISOString().slice(0, 10) === match[1], "日期无效或时间缺少时区");
  // Excel stores wall time without a zone. Retain the supplied day for date-only fields.
  const offset = value.length === 10 ? 0 : 8 * 3600000;
  return 25569 + (Date.parse(value) + offset) / 86400000;
}

function moneyFormat(currency, amount) {
  const digits = /^[A-Z]{3}$/i.test(currency)
    ? new Intl.NumberFormat("en", { style: "currency", currency }).resolvedOptions().maximumFractionDigits
    : 2;
  const places = Math.max(digits, String(amount).split(".")[1]?.length ?? 0);
  return places ? "#,##0." + "0".repeat(places) : "#,##0";
}

function cell(row, key) {
  const v = row[key];
  if (v == null || v === "") return null;
  if (key === "amount") {
    requireValue(Number.isFinite(v) && typeof row.currency === "string" &&
      row.currency.trim(), "奖金须为数值且注明币种");
    return v;
  }
  if (key === "at" || key === "submitted_at" || key === "awarded_at") return serial(v);
  if (key === "deadline" && /^\d{4}-\d\d-\d\d(?:[T ]\d|$)/.test(v)) return serial(v);
  return literal(v);
}

function records(data) {
  requireValue(Array.isArray(data?.works) && Array.isArray(data.history), "缺少作品或进展列表");
  const byKey = new Map();
  for (const w of data.works) {
    requireValue(typeof w.key === "string" && w.key.trim() && !byKey.has(w.key),
      "作品标识缺失或重复");
    byKey.set(w.key, w);
  }
  const log = data.history.map(e => {
    const w = byKey.get(e.key);
    requireValue(w, "进展记录未关联到作品");
    return { ...e, title: w.title, contest: w.contest, order: serial(e.at) };
  }).sort((a, b) => a.order - b.order);
  const fields = data.works.some(w => w.awarded_at)
    ? [...mainColumns, ["awarded_at", "获奖通知时间", 21]] : mainColumns;
  return [
    ["参赛总表", "文旅参赛作品", "WorksTable", fields, data.works],
    ["进展记录", "文旅参赛进展", "HistoryTable", logColumns, log],
  ];
}

// Estimate wrapped lines in Excel character-width units. CJK glyphs occupy two units.
function lines(value, width) {
  if (typeof value !== "string") return 1;
  return value.split("\n").reduce((n, part) => {
    let size = 0;
    for (const ch of part) size += ch.codePointAt(0) > 255 ? 2 : 1;
    return n + Math.max(1, Math.ceil(size / (width - 2)));
  }, 0);
}

function makeSheet(book, asOf, name, title, tableName, columns, rows) {
  const sheet = book.worksheets.add(name);
  const end = String.fromCharCode(65 + columns.length);
  const last = 5 + Math.max(1, rows.length);
  const range = address => sheet.getRange(address);
  sheet.showGridLines = false;
  sheet.freezePanes.freezeRows(5);
  sheet.freezePanes.freezeColumns(name === "参赛总表" ? 2 : 3);
  range("A1").format.columnWidth = 2.83203125;
  range(`B2:${end}${last}`).format = { font, verticalAlignment: "center" };
  range("B2").values = [[title]];
  range("B2").format.font = { ...font, size: 14, bold: true, color: "#114C54" };
  range("B2").format.rowHeight = 24;
  range(`B2:${end}2`).format.borders = { bottom: { style: "thin", color: "#9BBEC3" } };
  const stamp = name === "参赛总表" ? "C3" : "D3";
  range("B3").values = [[name]];
  range(stamp).values = [[asOf]];
  range("B3:D3").format.font = { ...font, color: "#486577" };
  range("B3:D3").format.horizontalAlignment = "left";
  range(stamp).setNumberFormat('"北京时间 "yyyy-mm-dd hh:mm');
  range("B4").format.rowHeight = 6;

  const headers = range(`B5:${end}5`);
  headers.values = [columns.map(c => c[1])];
  const table = sheet.tables.add(`B5:${end}${last}`, true, tableName);
  table.style = "TableStyleLight1";
  table.showFilterButton = true;
  headers.format = { font: { ...font, bold: true }, fill: "#F2F2F2",
    horizontalAlignment: "center", verticalAlignment: "center" };
  range(`B5:${end}${last}`).format.rowHeight = 14;
  const body = range(`B6:${end}${last}`);
  const matrix = rows.map(row => columns.map(([key]) => cell(row, key)));
  if (rows.length) body.values = matrix;
  body.format.wrapText = true;
  columns.forEach(([key, , width], i) => {
    const col = body.getColumn(i);
    col.format.columnWidth = width;
    if (["submitted_at", "at", "deadline", "awarded_at"].includes(key)) {
      col.setNumberFormat(dateTime);
      col.format.horizontalAlignment = "right";
      rows.forEach((row, r) => {
        if (row[key]?.length === 10 && typeof matrix[r][i] === "number")
          col.getCell(r, 0).setNumberFormat('yyyy-mm-dd"   "');
      });
    } else if (key === "amount") {
      col.setNumberFormat("#,##0.00");
      col.format.horizontalAlignment = "right";
      rows.forEach(({ amount, currency }, r) => {
        if (typeof amount === "number")
          col.getCell(r, 0).setNumberFormat(moneyFormat(currency, amount));
      });
    } else {
      col.setNumberFormat("@");
      col.format.horizontalAlignment = ["stage", "status", "currency", "reference", "award"].includes(key)
        ? "center" : "left";
    }
    if (["stage", "status"].includes(key)) {
      col.format.font = { ...font, bold: true };
      // Only mark the status cell. A pending record must remain distinct from a receipt.
      const ref = String.fromCharCode(66 + i) + "6";
      col.conditionalFormats.addCustom(`=OR(${ref}="待核实",${ref}="历史待核",${ref}="登录待核")`,
        { fill: "#FFF2D7", font: { color: "#874D08", bold: true } });
      col.conditionalFormats.addCustom(`=OR(${ref}="已公开参赛",${ref}="已核实公开参赛",${ref}="正式投稿")`,
        { fill: "#DEF2EB", font: { color: "#0A6053", bold: true } });
    }
    if (key === "title") col.format.font = { ...font, bold: true };
  });
  matrix.forEach((values, i) => {
    const row = body.getRow(i);
    row.format.fill = i % 2 ? "#F2F7F8" : "#FFFFFF";
    const height = Math.max(...values.map((v, j) => lines(v, columns[j][2]))) * 14;
    row.format.rowHeight = Math.min(409, height);
  });
  return { name, end, last, heading: columns[0][1] };
}

async function save(book, dest) {
  const file = await SpreadsheetFile.exportXlsx(book);
  const zip = await JSZip.loadAsync(file.data);
  // URLs are plain text. No formulas, external relationships or remotely loaded content.
  for (const entry of Object.values(zip.files)) {
    if (/\.rels$/.test(entry.name)) {
      requireValue(!/TargetMode=["']External["']/i.test(await entry.async("string")), "发现外部关系");
    } else if (/^xl\/worksheets\/sheet\d+\.xml$/.test(entry.name)) {
      const xml = await entry.async("string");
      requireValue(!/<(?:\w+:)?(?:f|hyperlink)\b/.test(xml), "发现公式或外链");
      requireValue(/<(?:\w+:)?pane\b[^>]+state="frozen"/.test(xml), "表头冻结失败");
    } else if (/^xl\/tables\/table\d+\.xml$/.test(entry.name)) {
      requireValue(/<(?:\w+:)?autoFilter\b/.test(await entry.async("string")), "表格缺少筛选");
    }
  }
  await fs.mkdir(path.dirname(dest), { recursive: true, mode: 0o700 });
  const temp = path.join(path.dirname(dest), "." + randomUUID() + ".xlsx");
  try {
    await fs.writeFile(temp, file.data, { flag: "wx", mode: 0o600 });
    await fs.rename(temp, dest);
  } finally {
    await fs.rm(temp, { force: true });
  }
}

async function main() {
  const [input, dest] = process.argv.slice(2);
  requireValue(process.argv.length === 4 && /\.xlsx$/i.test(dest) &&
    path.resolve(input) !== path.resolve(dest), "用法：node workbook.mjs 档案.json 总表.xlsx");
  const data = JSON.parse(await fs.readFile(input, "utf8"));
  const book = Workbook.create();
  const sheets = records(data).map(args => makeSheet(book, serial(data.as_of), ...args));
  book.recalculate();
  for (const { name, end, last, heading } of sheets) {
    const check = await book.inspect({ kind: "table", sheetId: name, range: `B5:${end}${Math.min(last, 10)}`,
      include: "values,formulas", tableMaxRows: 6, tableMaxCols: 14 });
    requireValue(check.ndjson.includes(heading), "工作表缺少标题");
  }
  await save(book, dest);
}

main().catch(e => {
  console.error(e instanceof SyntaxError ? "档案 JSON 无效" : e.message);
  process.exitCode = 1;
});
