#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Пакетная генерация предсказаний для оценки качества.

Прогоняет ТВОЮ систему по всем PDF в папке INPUT_DIR и сохраняет результат
в OUTPUT_DIR в том же каноническом HTML, что выдаёт эталонный конвертер
Xlsx_to_html.py. Затем оценщик сравнит пары "эталон.html <-> предсказание.html"
и посчитает TEDS / CER / точность по числам.

Конфигурация = твой main.py:
  * PyMuPDF рендерит страницу целиком (ZOOM=4.0);
  * TableRecognitionPipelineV2 с моделью eslav_PP-OCRv5_mobile_rec
    (use_layout_detection=True сама находит таблицы — OpenCV-локализация НЕ нужна);
  * структура берётся из pred_html, парсится тем же TableHTMLParser;
  * постобработка fix_ocr_text (шт / Б/Н, цифры в числовых столбцах) — твой NLP-вклад.

Имена файлов:
  * один PDF = одна таблица, имя PDF = table_id из манифеста (например G01_p1_t1.pdf);
  * на выходе  ->  OUTPUT_DIR/<table_id>.html;
  * если на странице система найдёт БОЛЬШЕ одной таблицы — первая идёт под именем
    <table_id>.html, остальные как <table_id>__t2.html, __t3.html …, об этом
    пишется предупреждение в лог.

Дополнительно пишется pred_summary.csv: число таблиц и время на каждый PDF
(данные для эксплуатационной метрики и для счётной оценки детекции).

Запуск из VS Code: задай папки в блоке НАСТРОЙКИ ниже и нажми Run.
PaddleOCR и модель eslav_PP-OCRv5_mobile_rec должны быть установлены локально.

Зависимости (всё уже есть в requirements.txt проекта):
  paddleocr (TableRecognitionPipelineV2), PyMuPDF (fitz), opencv-python, numpy, openpyxl
"""

import os
import re
import sys
import csv
import glob
import html
import time
import logging
import tempfile
from pathlib import Path
from html.parser import HTMLParser

import cv2
import numpy as np
import fitz  # PyMuPDF

# как в main.py — отключаем сетевую проверку источника модели (важно для оффлайна)
os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"

# ==================== НАСТРОЙКИ (поменяй пути под себя) ====================
# На Windows удобно ставить букву r перед строкой: r"C:\work\pred_pdf".

INPUT_DIR = r"pred_pdf-start"        # папка с PDF (имя файла = table_id, по одной таблице на файл)
OUTPUT_DIR = r"gt_html_PaddleOCR-eslav"      # папка, КУДА класть HTML-предсказания (создастся сама)
SUMMARY_CSV = r"pred_summary-PaddleOCR-eslav.csv"   # сводка: число таблиц и время на каждый PDF
SAVE_XLSX = False              # True — дополнительно класть рядом <table_id>.xlsx, как в приложении

# --- ключевые переключатели эксперимента ---
APPLY_POSTPROCESS = True   # True = с твоей постобработкой (как в приложении);
                           # False = сырое распознавание. Прогон в двух режимах в разные
                           # папки даёт эксперимент "CER до/после постобработки" (твой NLP-вклад).

RECREATE_PER_PDF = False   # False = пайплайн создаётся один раз и переиспользуется (быстро).
                           # Если поймаешь "RuntimeError: std::exception" (та проблема Static
                           # Graph из твоего main.py) — поставь True: пайплайн будет
                           # пересоздаваться под каждый PDF (медленнее, но изолированно).

# --- параметры пайплайна: ДОЛЖНЫ совпадать с main.py приложения ---
ZOOM = 4.0
OCR_CPU_THREADS = 8
OCR_MODEL = "eslav_PP-OCRv5_mobile_rec"
# ==========================================================================


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
    force=True,
)
log = logging.getLogger("predict")


def normalize_text(s) -> str:
    """Обрезка краёв + схлопывание любых пробелов в один.
    ИДЕНТИЧНО normalize_text из Xlsx_to_html.py — эталон и предсказание готовятся одинаково."""
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).strip())


# ================================================================
#  ПОСТОБРАБОТКА — копия из main.py (твой NLP-вклад, без изменений)
# ================================================================
_OCR_GLOBAL_FIXES = {
    "WT": "шт",
    "wT": "шт",
    "шТ": "шт",
    "ШТ": "шт",
    "5/H": "Б/Н",
    "5/h": "Б/Н",
    "б/H": "Б/Н",
}

_DIGIT_CHAR_FIXES = str.maketrans({
    "т": "1", "г": "1", "ч": "1", "л": "1",
    "i": "1", "I": "1", "l": "1",
    "о": "0", "О": "0", "o": "0",
    "з": "3", "З": "3",
})

_NUMERIC_KEYWORDS = [
    "кол", "н/ч", "цена", "сумма", "стоимость",
    "скидка", "цен", " к ", "количество", "итог", "руб", "rub",
]


def _is_numeric_column(header_text: str) -> bool:
    h = header_text.lower()
    return any(kw in h for kw in _NUMERIC_KEYWORDS)


def fix_ocr_text(text: str, col_idx: int, header_row: list) -> str:
    if not text or not text.strip():
        return text
    for wrong, right in _OCR_GLOBAL_FIXES.items():
        text = text.replace(wrong, right)
    is_numeric = False
    if header_row and col_idx < len(header_row):
        is_numeric = _is_numeric_column(str(header_row[col_idx]))
    if is_numeric:
        stripped = text.strip()
        if len(stripped) == 1 and stripped in "тгчлiIlоОoзЗ":
            text = stripped.translate(_DIGIT_CHAR_FIXES)
        elif re.match(r"^[\d\s.,тгчоОзЗ]+$", stripped):
            text = stripped.translate(_DIGIT_CHAR_FIXES)
    return text


# ================================================================
#  ПАРСЕР HTML ТАБЛИЦЫ — копия из main.py
# ================================================================
class TableHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self._cur_row = None
        self._cur_cell = None
        self._in_cell = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self._cur_row = []
        elif tag in ("td", "th") and self._cur_row is not None:
            self._cur_cell = {
                "text": "",
                "colspan": int(attrs.get("colspan", 1)),
                "rowspan": int(attrs.get("rowspan", 1)),
            }
            self._in_cell = True

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cur_cell is not None:
            self._cur_cell["text"] = " ".join(self._cur_cell["text"].split())
            self._cur_row.append(self._cur_cell)
            self._cur_cell = None
            self._in_cell = False
        elif tag == "tr" and self._cur_row is not None:
            if self._cur_row:
                self.rows.append(self._cur_row)
            self._cur_row = None

    def handle_data(self, data):
        if self._in_cell and self._cur_cell is not None:
            self._cur_cell["text"] += data


def html_to_rows(html_str: str) -> list:
    parser = TableHTMLParser()
    parser.feed(html_str)
    return parser.rows


# ================================================================
#  rows -> канонический HTML (повторяет раскладку _rows_to_sheet)
# ================================================================
def rows_to_canonical(rows: list):
    """Строки таблицы -> канонический HTML (как у эталона).
    Сохраняет colspan/rowspan, применяет fix_ocr_text ровно так же, как _rows_to_sheet:
    "шапка" берётся из rows[1], постобработка — для строк с индексом >= 2."""
    if not rows:
        return None

    if len(rows) > 1:
        header_row = [c["text"] for c in rows[1]]
    else:
        header_row = [c["text"] for c in rows[0]]

    occupied = {}
    out = ["<html><body><table>"]
    excel_row = 1

    for row_idx, row_cells in enumerate(rows):
        out.append("<tr>")
        excel_col = 1
        for cell in row_cells:
            while (excel_row, excel_col) in occupied:
                excel_col += 1

            text = cell["text"]
            colspan = cell["colspan"]
            rowspan = cell["rowspan"]

            if APPLY_POSTPROCESS and row_idx >= 2:
                text = fix_ocr_text(text, excel_col - 1, header_row)
            text = normalize_text(text)

            attrs = ""
            if rowspan > 1:
                attrs += f' rowspan="{rowspan}"'
            if colspan > 1:
                attrs += f' colspan="{colspan}"'
            out.append(f"<td{attrs}>{html.escape(text)}</td>")

            for dr in range(rowspan):
                for dc in range(colspan):
                    if dr > 0 or dc > 0:
                        occupied[(excel_row + dr, excel_col + dc)] = True

            excel_col += colspan
        out.append("</tr>")
        excel_row += 1

    out.append("</table></body></html>")
    return "\n".join(out)


# ================================================================
#  СОЗДАНИЕ ПАЙПЛАЙНА — параметры из main.py
# ================================================================
def create_pipeline():
    log.info(f"Создание TableRecognitionPipelineV2 [{OCR_MODEL}] ...")
    try:
        from paddleocr import TableRecognitionPipelineV2
    except ImportError as e:
        raise RuntimeError(f"Не удалось импортировать TableRecognitionPipelineV2: {e}")
    pipeline = TableRecognitionPipelineV2(
        device="cpu",
        cpu_threads=OCR_CPU_THREADS,
        text_recognition_model_name=OCR_MODEL,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_layout_detection=True,
        text_det_limit_side_len=20,
        text_det_limit_type="min",
    )
    log.info("Пайплайн создан")
    return pipeline


# ================================================================
#  РАСПОЗНАВАНИЕ ОДНОЙ СТРАНИЦЫ
# ================================================================
def recognize_page(pipeline, page_bgr) -> list:
    """Прогоняет ЦЕЛУЮ страницу через пайплайн (как в main.py).
    Возвращает список канонических HTML-таблиц, найденных на странице."""
    tables = []
    fd, tmp_path = tempfile.mkstemp(suffix=".png", dir=tempfile.gettempdir())
    os.close(fd)
    try:
        cv2.imwrite(tmp_path, page_bgr)
        result = pipeline.predict(tmp_path)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    if not result:
        return tables

    r = result[0]
    table_list = (r["table_res_list"] if isinstance(r, dict)
                  else getattr(r, "table_res_list", []))
    for table in table_list:
        pred_html = (table.get("pred_html", "") if isinstance(table, dict)
                     else getattr(table, "pred_html", ""))
        if not pred_html:
            continue
        canon = rows_to_canonical(html_to_rows(pred_html))
        if canon:
            tables.append(canon)
    return tables


# ================================================================
#  ОБРАБОТКА ОДНОГО PDF
# ================================================================
def process_pdf(pipeline, pdf_path: str):
    """Возвращает (список канонических HTML-таблиц, число страниц).
    Порядок: по страницам, внутри страницы — как вернул пайплайн."""
    data = Path(pdf_path).read_bytes()  # из байтов — устойчиво к кириллице в пути
    doc = fitz.open(stream=data, filetype="pdf")
    n_pages = len(doc)
    all_tables = []

    for p_idx in range(n_pages):
        pix = doc[p_idx].get_pixmap(matrix=fitz.Matrix(ZOOM, ZOOM), alpha=False)
        img = cv2.cvtColor(
            np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3),
            cv2.COLOR_RGB2BGR,
        )
        all_tables.extend(recognize_page(pipeline, img))

    doc.close()
    return all_tables, n_pages


# ================================================================
#  ДОПОЛНИТЕЛЬНО: СОХРАНЕНИЕ В XLSX
# ================================================================
def save_xlsx(canonical_html: str, out_path: str):
    """Канонический HTML -> .xlsx (по желанию). С учётом объединённых ячеек."""
    from openpyxl import Workbook

    rows_grid, merges, occupied = {}, [], set()
    r = 0
    for tr in re.findall(r"<tr>(.*?)</tr>", canonical_html, flags=re.S):
        c = 0
        for m in re.finditer(r"<td([^>]*)>(.*?)</td>", tr, flags=re.S):
            attr, raw = m.group(1), m.group(2)
            while (r, c) in occupied:
                c += 1
            rs = int((re.search(r'rowspan="(\d+)"', attr) or [0, 1])[1]) if "rowspan" in attr else 1
            cs = int((re.search(r'colspan="(\d+)"', attr) or [0, 1])[1]) if "colspan" in attr else 1
            rows_grid[(r, c)] = html.unescape(raw)
            for dr in range(rs):
                for dc in range(cs):
                    occupied.add((r + dr, c + dc))
            if rs > 1 or cs > 1:
                merges.append((r, c, r + rs - 1, c + cs - 1))
            c += cs
        r += 1

    wb = Workbook()
    ws = wb.active
    for (rr, cc), text in rows_grid.items():
        ws.cell(row=rr + 1, column=cc + 1, value=text)
    for (r0, c0, r1, c1) in merges:
        ws.merge_cells(start_row=r0 + 1, start_column=c0 + 1, end_row=r1 + 1, end_column=c1 + 1)
    wb.save(out_path)


# ================================================================
#  ОСНОВНОЙ ЦИКЛ
# ================================================================
def main():
    if not os.path.isdir(INPUT_DIR):
        log.error(f"Папка с PDF не найдена: {INPUT_DIR}")
        log.error("Поправь путь INPUT_DIR вверху файла.")
        return
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    pdfs = sorted(
        p for p in glob.glob(os.path.join(INPUT_DIR, "*.pdf"))
        if not os.path.basename(p).startswith("~$")
    )
    if not pdfs:
        log.error(f"В папке {INPUT_DIR} нет файлов .pdf")
        return

    log.info(f"PDF к обработке: {len(pdfs)} | постобработка: {'ВКЛ' if APPLY_POSTPROCESS else 'ВЫКЛ'}")

    pipeline = None
    if not RECREATE_PER_PDF:
        pipeline = create_pipeline()  # один раз, прогрев до тайминга

    summary, total_tables, zero_pdfs = [], 0, []
    try:
        for i, pdf in enumerate(pdfs, 1):
            stem = os.path.splitext(os.path.basename(pdf))[0]
            log.info(f"[{i}/{len(pdfs)}] {stem}")
            t0 = time.perf_counter()
            try:
                if RECREATE_PER_PDF:
                    pipeline = create_pipeline()
                tables, n_pages = process_pdf(pipeline, pdf)
                status = "ok"
            except Exception as e:
                tables, n_pages, status = [], 0, f"error: {e}"
                log.error(f"   Ошибка обработки: {e}")
            finally:
                if RECREATE_PER_PDF and pipeline is not None:
                    del pipeline
                    pipeline = None
            dt = time.perf_counter() - t0

            for j, canon in enumerate(tables):
                name = f"{stem}.html" if j == 0 else f"{stem}__t{j + 1}.html"
                with open(os.path.join(OUTPUT_DIR, name), "w", encoding="utf-8") as f:
                    f.write(canon)
                if SAVE_XLSX:
                    try:
                        save_xlsx(canon, os.path.join(OUTPUT_DIR, name[:-5] + ".xlsx"))
                    except Exception as e:
                        log.warning(f"   xlsx не сохранён ({name}): {e}")

            if len(tables) == 0:
                zero_pdfs.append(stem)
                log.warning(f"   таблиц не найдено ({dt:.1f} с)")
            elif len(tables) == 1:
                log.info(f"   таблиц: 1 -> {stem}.html ({dt:.1f} с)")
            else:
                log.warning(
                    f"   найдено {len(tables)} таблиц: первая -> {stem}.html, "
                    f"остальные -> {stem}__t2.html … — проверь вручную ({dt:.1f} с)"
                )

            total_tables += len(tables)
            summary.append((stem, os.path.basename(pdf), n_pages, len(tables), round(dt, 2), status))
    finally:
        if not RECREATE_PER_PDF and pipeline is not None:
            del pipeline

    with open(SUMMARY_CSV, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["table_id", "pdf", "n_pages", "n_tables_found", "time_sec", "status"])
        w.writerows(summary)

    log.info("=" * 60)
    log.info(f"Готово. PDF: {len(pdfs)} | таблиц сохранено: {total_tables} | HTML -> {OUTPUT_DIR}")
    if zero_pdfs:
        log.warning(
            f"Без таблиц ({len(zero_pdfs)}): {', '.join(zero_pdfs)} — "
            "это промахи детекции, зафиксируй для главы 2."
        )
    log.info(
        f"Сводка времени/числа таблиц: {SUMMARY_CSV}. "
        "ВАЖНО: первый PDF включает прогрев модели — исключи его из статистики времени."
    )


if __name__ == "__main__":
    main()