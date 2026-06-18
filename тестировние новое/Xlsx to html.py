#!/usr/bin/env python3
"""
Конвертер эталонных таблиц Excel -> канонический HTML (для расчёта TEDS/GriTS/CER).

Запуск из VS Code: задай пути в блоке НАСТРОЙКИ ниже и нажми Run (зелёный треугольник).
Командная строка не нужна.

Что делает:
  * каждый <table_id>.xlsx из папки XLSX_DIR  ->  <table_id>.html в папке HTML_DIR
  * если задан MANIFEST_PATH — заполняет столбцы gt_xlsx и gt_html и сохраняет новый манифест
  * пишет REPORT_PATH со списком числовых ячеек для проверки (см. примечание в конце)

Нужен пакет openpyxl:  pip install openpyxl
"""

import csv
import glob
import html
import math
import os
import re
from openpyxl import load_workbook

# ==================== НАСТРОЙКИ (поменяй пути под себя) ====================
# Можно писать относительные пути ("gt_xlsx") или полные. На Windows удобно
# ставить букву r перед строкой: r"C:\work\gt_xlsx".

XLSX_DIR = r"gt_xlsx"          # папка с эталонными Excel (один файл = одна таблица)
HTML_DIR = r"gt_html"          # папка, КУДА сложить полученные HTML (создастся сама)

MANIFEST_PATH = r"манифест_кр.xlsx"   # путь к манифесту; поставь None, если обновлять не нужно
OUT_MANIFEST_PATH = None              # куда сохранить манифест с путями; None = рядом, с суффиксом
REPORT_PATH = r"report_numeric_cells.csv"
# ==========================================================================


def normalize_text(s) -> str:
    """Обрезка краёв + схлопывание любых пробелов (вкл. переносы) в один."""
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).strip())


def num_to_str(v) -> str:
    """Число -> строка (десятичная запятая), без хвостовых нулей."""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if math.isfinite(v) and float(v).is_integer():
            return str(int(v))
        return ("%g" % v).replace(".", ",")
    return str(v)


def pick_sheet(wb):
    """Активный лист, иначе первый непустой (имя листа не важно)."""
    ws = wb.active
    if any(c.value not in (None, "") for row in ws.iter_rows() for c in row):
        return ws
    for ws in wb.worksheets:
        if any(c.value not in (None, "") for row in ws.iter_rows() for c in row):
            return ws
    return wb.active


def used_bounds(ws):
    """Границы таблицы = непустые ячейки + объединённые диапазоны."""
    min_r = min_c = math.inf
    max_r = max_c = 0
    for row in ws.iter_rows():
        for c in row:
            if c.value is not None and str(c.value).strip() != "":
                min_r, max_r = min(min_r, c.row), max(max_r, c.row)
                min_c, max_c = min(min_c, c.column), max(max_c, c.column)
    for rng in ws.merged_cells.ranges:
        min_r, max_r = min(min_r, rng.min_row), max(max_r, rng.max_row)
        min_c, max_c = min(min_c, rng.min_col), max(max_c, rng.max_col)
    if min_r is math.inf:
        return None
    return int(min_r), int(max_r), int(min_c), int(max_c)


def xlsx_to_html(path):
    """Возвращает (html_str, flagged): flagged — список числовых/датовых ячеек."""
    wb = load_workbook(path, data_only=True)
    ws = pick_sheet(wb)
    bounds = used_bounds(ws)
    if bounds is None:
        return None, []
    min_r, max_r, min_c, max_c = bounds

    covered, span = set(), {}
    for rng in ws.merged_cells.ranges:
        a_r, a_c = rng.min_row, rng.min_col
        span[(a_r, a_c)] = (rng.max_row - rng.min_row + 1, rng.max_col - rng.min_col + 1)
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                if (r, c) != (a_r, a_c):
                    covered.add((r, c))

    flagged, lines = [], ["<html><body><table>"]
    for r in range(min_r, max_r + 1):
        lines.append("<tr>")
        for c in range(min_c, max_c + 1):
            if (r, c) in covered:
                continue
            cell = ws.cell(row=r, column=c)
            v = cell.value
            if v is None or isinstance(v, str):
                text = normalize_text(v)
            else:
                text = normalize_text(num_to_str(v))
                flagged.append((cell.coordinate, repr(v), text))
            rs, cs = span.get((r, c), (1, 1))
            attrs = ""
            if rs > 1:
                attrs += f' rowspan="{rs}"'
            if cs > 1:
                attrs += f' colspan="{cs}"'
            lines.append(f"<td{attrs}>{html.escape(text)}</td>")
        lines.append("</tr>")
    lines.append("</table></body></html>")
    return "\n".join(lines), flagged


def main():
    if not os.path.isdir(XLSX_DIR):
        print(f"Папка с Excel не найдена: {XLSX_DIR}")
        print("Поправь путь XLSX_DIR вверху файла.")
        return
    os.makedirs(HTML_DIR, exist_ok=True)

    xlsx_files = sorted(
        p for p in glob.glob(os.path.join(XLSX_DIR, "*.xlsx"))
        if not os.path.basename(p).startswith("~$")
    )
    if MANIFEST_PATH:
        xlsx_files = [p for p in xlsx_files
                      if os.path.abspath(p) != os.path.abspath(MANIFEST_PATH)]
    if not xlsx_files:
        print(f"В папке {XLSX_DIR} нет файлов .xlsx")
        return

    converted, empty, all_flagged = {}, [], []
    for p in xlsx_files:
        stem = os.path.splitext(os.path.basename(p))[0]
        html_str, flagged = xlsx_to_html(p)
        if html_str is None:
            empty.append(stem)
            continue
        out_html = os.path.join(HTML_DIR, stem + ".html")
        with open(out_html, "w", encoding="utf-8") as f:
            f.write(html_str)
        converted[stem] = out_html
        for coord, raw, emitted in flagged:
            all_flagged.append((stem, coord, raw, emitted))

    if all_flagged:
        with open(REPORT_PATH, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["table_id", "cell", "raw_value", "emitted_text"])
            w.writerows(all_flagged)

    matched = missing_file = 0
    if MANIFEST_PATH:
        wb = load_workbook(MANIFEST_PATH)
        ws = wb.active
        header = [c.value for c in ws[1]]
        idx = {name: i for i, name in enumerate(header)}
        if not all(c in idx for c in ("table_id", "gt_xlsx", "gt_html")):
            print("В манифесте нет нужных столбцов (table_id, gt_xlsx, gt_html).")
            return
        for row in ws.iter_rows(min_row=2):
            tid = row[idx["table_id"]].value
            if tid is None:
                continue
            tid = str(tid).strip()
            if tid in converted:
                row[idx["gt_xlsx"]].value = os.path.join(XLSX_DIR, tid + ".xlsx")
                row[idx["gt_html"]].value = converted[tid]
                matched += 1
            elif any(str(c.value).strip() for c in row if c.value is not None):
                missing_file += 1
        out_manifest = OUT_MANIFEST_PATH or (os.path.splitext(MANIFEST_PATH)[0] + "_с_эталоном.xlsx")
        wb.save(out_manifest)

    print(f"Готово. Сконвертировано таблиц: {len(converted)} -> папка {HTML_DIR}")
    if empty:
        print(f"Пустые файлы (пропущены): {len(empty)} -> {', '.join(empty)}")
    if MANIFEST_PATH:
        print(f"Сопоставлено со строками манифеста: {matched}")
        print(f"Строк без файла .xlsx (ещё не размечены): {missing_file}")
        print(f"Манифест с путями: {out_manifest}")
    if all_flagged:
        print(f"\nВНИМАНИЕ: числовых ячеек для проверки: {len(all_flagged)} (см. {REPORT_PATH}).")
        print("Это НЕ ошибка: при подсчёте метрик формат числа не штрафуется. "
              "Но если хочешь — сверь денежные ячейки с тем, что напечатано.")


if __name__ == "__main__":
    main()