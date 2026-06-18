#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Пайплайн извлечения таблиц из PDF:
  Этап 1 — PyMuPDF: рендер каждой страницы в изображение
  Этап 2 — TableRecognitionPipelineV2: распознавание таблиц на странице
  Этап 3 — html.parser + openpyxl: сборка Excel с merge_cells
  Этап 4 — постобработка: исправление типичных ошибок OCR
"""

import os
import re
import sys
import cv2
import logging
import signal
import tempfile
import numpy as np
import fitz
from pathlib import Path
from html.parser import HTMLParser

os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"

# ======================== НАСТРОЙКИ ========================
PDF_FILE         = os.getenv("INPUT_PDF",         "uploads/input.pdf")
EXCEL_OUTPUT_DIR = os.getenv("EXCEL_OUTPUT_DIR",  "excel_results")

ZOOM            = float(os.getenv("ZOOM",           "4.0"))
OCR_CPU_THREADS = int(os.getenv("OCR_CPU_THREADS",  "8"))
OCR_MODEL       = os.getenv("OCR_MODEL", "eslav_PP-OCRv5_mobile_rec")

# ======================== ЛОГИРОВАНИЕ ========================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
    force=True
)
logger = logging.getLogger(__name__)


def signal_handler(sig, frame):
    logger.info("🛑 Завершение по сигналу.")
    sys.exit(0)


# ================================================================
#  ПОСТОБРАБОТКА — ИСПРАВЛЕНИЕ ОШИБОК OCR
# ================================================================
_OCR_GLOBAL_FIXES = {
    "WT":  "шт",
    "wT":  "шт",
    "шТ":  "шт",
    "ШТ":  "шт",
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
#  ПАРСЕР HTML ТАБЛИЦЫ
# ================================================================
class TableHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows      = []
        self._cur_row  = None
        self._cur_cell = None
        self._in_cell  = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self._cur_row = []
        elif tag in ("td", "th") and self._cur_row is not None:
            self._cur_cell = {
                "text":    "",
                "colspan": int(attrs.get("colspan", 1)),
                "rowspan": int(attrs.get("rowspan", 1)),
            }
            self._in_cell = True

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cur_cell is not None:
            self._cur_cell["text"] = " ".join(self._cur_cell["text"].split())
            self._cur_row.append(self._cur_cell)
            self._cur_cell = None
            self._in_cell  = False
        elif tag == "tr" and self._cur_row is not None:
            if self._cur_row:
                self.rows.append(self._cur_row)
            self._cur_row = None

    def handle_data(self, data):
        if self._in_cell and self._cur_cell is not None:
            self._cur_cell["text"] += data


def html_to_rows(html: str) -> list:
    parser = TableHTMLParser()
    parser.feed(html)
    return parser.rows


# ================================================================
#  СОЗДАНИЕ ПАЙПЛАЙНА OCR
#  ВАЖНО: не кэшируем глобально — пересоздаём для каждого задания.
#  Это решает RuntimeError: std::exception в Docker/Static Graph.
# ================================================================
def _create_pipeline():
    """Создаёт новый экземпляр TableRecognitionPipelineV2."""
    logger.info(f"🔄 Создание TableRecognitionPipelineV2 [{OCR_MODEL}]...")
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
    logger.info("✅ Пайплайн создан")
    return pipeline


# ================================================================
#  ЗАПИСЬ В EXCEL
# ================================================================
def _rows_to_sheet(rows: list, wb, sheet_name: str) -> int:
    """Записывает строки таблицы в новый лист workbook."""
    import openpyxl
    from openpyxl.styles import Alignment

    if not rows:
        return 0

    ws = wb.create_sheet(title=sheet_name)

    header_row = []
    if len(rows) > 1:
        header_row = [c["text"] for c in rows[1]]
    elif rows:
        header_row = [c["text"] for c in rows[0]]

    occupied  = {}
    excel_row = 1

    for row_idx, row_cells in enumerate(rows):
        excel_col = 1
        for cell in row_cells:
            while (excel_row, excel_col) in occupied:
                excel_col += 1

            text    = cell["text"]
            colspan = cell["colspan"]
            rowspan = cell["rowspan"]

            if row_idx >= 2:
                text = fix_ocr_text(text, excel_col - 1, header_row)

            ws.cell(row=excel_row, column=excel_col, value=text)

            if colspan > 1 or rowspan > 1:
                ws.merge_cells(
                    start_row=excel_row,    start_column=excel_col,
                    end_row=excel_row+rowspan-1, end_column=excel_col+colspan-1,
                )

            ws.cell(row=excel_row, column=excel_col).alignment = Alignment(
                wrap_text=True, vertical="center")

            for dr in range(rowspan):
                for dc in range(colspan):
                    if dr > 0 or dc > 0:
                        occupied[(excel_row+dr, excel_col+dc)] = True

            excel_col += colspan
        excel_row += 1

    logger.info(f"      📑 Лист '{sheet_name}': {excel_row-1} строк")
    return excel_row - 1


# ================================================================
#  ОБРАБОТКА ОДНОЙ СТРАНИЦЫ
# ================================================================
def process_page(page_img: np.ndarray, page_idx: int,
                 workbook, source_stem: str,
                 pipeline) -> int:
    """
    Распознаёт таблицы на одной странице.
    pipeline передаётся снаружи — создаётся один раз на задание.
    """
    tmp = tempfile.NamedTemporaryFile(
        suffix=".png", delete=False, dir=tempfile.gettempdir())
    tmp.close()
    try:
        cv2.imwrite(tmp.name, page_img)
        result = pipeline.predict(tmp.name)
    finally:
        try:
            Path(tmp.name).unlink()
        except Exception:
            pass

    if not result:
        logger.info(f"   ⚠️ Стр.{page_idx+1}: пустой результат")
        return 0

    r          = result[0]
    table_list = (r["table_res_list"]
                  if isinstance(r, dict)
                  else getattr(r, "table_res_list", []))

    if not table_list:
        logger.info(f"   ℹ️ Стр.{page_idx+1}: таблиц не найдено")
        return 0

    logger.info(f"   📊 Стр.{page_idx+1}: найдено {len(table_list)} таблиц")
    saved = 0

    for t_idx, table in enumerate(table_list):
        html = (table.get("pred_html", "")
                if isinstance(table, dict)
                else getattr(table, "pred_html", ""))

        if not html:
            logger.warning(f"      ⚠️ Таблица {t_idx+1}: pred_html пуст")
            continue

        rows = html_to_rows(html)
        if not rows:
            continue

        sheet_name = f"page_{page_idx+1:02d}_table_{t_idx+1:02d}"
        written    = _rows_to_sheet(rows, workbook, sheet_name)
        if written > 0:
            saved += 1

    return saved


# ================================================================
#  ГЛАВНЫЙ ПАЙПЛАЙН
# ================================================================
def extract_tables_from_pdf(pdf_path: str, output_dir: str,
                             source_stem: str = "") -> list:
    """Рендерит страницы PDF в PNG, возвращает список путей."""
    if not Path(pdf_path).exists():
        logger.error(f"❌ PDF не найден: {pdf_path}")
        return []

    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    for old in out_path.glob("*.png"):
        old.unlink(missing_ok=True)

    doc = fitz.open(pdf_path)
    logger.info(f"📄 Открыт PDF: {len(doc)} стр.  [{source_stem}]")

    page_files = []
    for p_idx in range(len(doc)):
        pix = doc[p_idx].get_pixmap(
            matrix=fitz.Matrix(ZOOM, ZOOM), alpha=False)
        img = cv2.cvtColor(
            np.frombuffer(pix.samples, np.uint8).reshape(
                pix.height, pix.width, 3),
            cv2.COLOR_RGB2BGR)

        logger.info(f"  📄 Стр.{p_idx+1}: {img.shape[1]}×{img.shape[0]}px")

        prefix = f"{source_stem}_" if source_stem else ""
        fname  = f"{prefix}page_{p_idx+1:02d}.png"
        fpath  = out_path / fname
        cv2.imencode(".png", img)[1].tofile(str(fpath))
        page_files.append(str(fpath))

    doc.close()
    logger.info(f"✅ Этап 1: отрендерено {len(page_files)} страниц")
    return page_files


def process_all_tables(page_files: list, excel_output_dir: str,
                       source_stem: str = "") -> None:
    """
    Обрабатывает все страницы, сохраняет все таблицы в один Excel.
    Пайплайн создаётся один раз на весь вызов и уничтожается после.
    """
    import openpyxl

    if not page_files:
        logger.warning("⚠️ Нет страниц для обработки")
        return

    out = Path(excel_output_dir)
    out.mkdir(parents=True, exist_ok=True)

    for old in out.glob("*.xlsx"):
        old.unlink(missing_ok=True)

    logger.info("=" * 50)
    logger.info(f"🚀 ЭТАП 2-4: {len(page_files)} страниц")
    logger.info("=" * 50)

    # Создаём пайплайн один раз на всё задание
    pipeline = _create_pipeline()

    wb    = openpyxl.Workbook()
    wb.remove(wb.active)
    total = 0

    try:
        for idx, page_file in enumerate(page_files):
            logger.info(f"[{idx+1}/{len(page_files)}] {Path(page_file).name}")

            img = cv2.imdecode(
                np.fromfile(page_file, dtype=np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                logger.warning(f"   ⚠️ Не удалось прочитать: {page_file}")
                continue

            found = process_page(img, idx, wb, source_stem, pipeline)
            total += found

    finally:
        # Явно удаляем пайплайн после задания — освобождаем память
        # и сбрасываем состояние Paddle Static Graph
        del pipeline
        logger.info("🗑️  Пайплайн освобождён")

    if total == 0:
        logger.warning("⚠️ Ни одной таблицы не найдено")
        return

    prefix     = f"{source_stem}_" if source_stem else ""
    excel_name = f"{prefix}таблицы.xlsx"
    excel_path = out / excel_name
    wb.save(str(excel_path))

    logger.info("=" * 50)
    logger.info(f"✅ Готово: {total} таблиц на {len(wb.sheetnames)} листах")
    logger.info(f"📁 {excel_path}")
    logger.info("=" * 50)


# ================================================================
#  ТОЧКА ВХОДА
# ================================================================
def main():
    signal.signal(signal.SIGINT,  signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    logger.info("=" * 50)
    logger.info("🔧 PDF → Excel  (TableRecognitionPipelineV2)")
    logger.info("=" * 50)
    if not Path(PDF_FILE).exists():
        logger.error(f"❌ Файл не найден: {PDF_FILE}")
        sys.exit(1)
    source_stem = Path(PDF_FILE).stem
    pages = extract_tables_from_pdf(PDF_FILE, "extracted_pages", source_stem)
    if not pages:
        logger.error("❌ Страницы не отрендерены")
        sys.exit(1)
    process_all_tables(pages, EXCEL_OUTPUT_DIR, source_stem)


if __name__ == "__main__":
    main()