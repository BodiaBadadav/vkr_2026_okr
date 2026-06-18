#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Базлайн: Tesseract 5 + OpenCV — классический подход для сравнения с нейросетевыми.

Аналог других предикторов: прогоняет все PDF из INPUT_DIR и сохраняет результат
в OUTPUT_DIR тем же каноническим HTML, что эталон и остальные системы.

Идея (Tesseract сам структуру таблиц НЕ распознаёт, только текст):
  1. PyMuPDF рендерит страницу в изображение (ZOOM);
  2. OpenCV-морфология находит области таблиц (по сетке линий);
  3. внутри каждой таблицы по горизонтальным/вертикальным линиям строится сетка
     строк и столбцов;
  4. каждая элементарная ячейка вырезается и распознаётся Tesseract (rus+eng);
  5. собирается канонический HTML.

ВАЖНО (и это сознательное ограничение базлайна, его надо отметить в главе 2):
  * объединённые ячейки НЕ восстанавливаются — строится плоская сетка строк×столбцов.
    Там, где в эталоне colspan/rowspan, базлайн обычно ошибётся, и метрика это честно
    покажет. Именно так и иллюстрируется, зачем нужен специализированный пайплайн.
  * качество целиком зависит от того, насколько чётко прорисована сетка на скане.

Имена файлов — как у эталона: один PDF (имя = table_id) -> <table_id>.html;
лишние таблицы со страницы -> <table_id>__t2.html, __t3.html.

Запуск из VS Code: задай пути и путь к tesseract.exe ниже, нажми Run.
"""

import os
import re
import sys
import csv
import glob
import html
import time
import shutil
import logging
from pathlib import Path

import cv2
import numpy as np
import fitz  # PyMuPDF
import pytesseract

# ==================== НАСТРОЙКИ (поменяй под себя) ====================
INPUT_DIR = r"pred_pdf-start"               # папка с PDF (имя файла = table_id)
OUTPUT_DIR = r"gt_html_tesseract"   # куда класть HTML-предсказания
SUMMARY_CSV = r"pred_summary_tesseract.csv"
SAVE_XLSX = False

# Путь к tesseract.exe. Найди его командой `where tesseract` в cmd и впиши сюда.
# Частые места: C:\Program Files\Tesseract-OCR\tesseract.exe
TESSERACT_CMD = r"C:\Users\user\AppData\Local\Programs\Tesseract-OCR\tesseract.exe"

OCR_LANG = "rus+eng"   # нужен файл rus.traineddata в папке tessdata Tesseract
TESS_PSM = 6           # 6 = единый блок текста (подходит для ячейки)

ZOOM = 4.0             # масштаб рендера страницы (как у eslav)

# --- параметры поиска линий/таблиц ---
MIN_TABLE_AREA_PCT = 0.01   # мин. площадь области-таблицы (доля страницы)
MIN_CELL_DIM = 50           # мин. сторона области-таблицы, px
H_KERNEL_DIVISOR = 15       # длина ядра для горизонтальных линий = ширина/делитель
V_KERNEL_DIVISOR = 15       # длина ядра для вертикальных линий = высота/делитель
H_LINE_MIN_FRAC = 0.5       # горизонтальная линия = >= этой доли ширины
V_LINE_MIN_FRAC = 0.3       # вертикальная линия = >= этой доли высоты (столбцы бывают короче)
LINE_MERGE_TOL = 8          # склейка близких линий, px
CELL_PAD = 3                # отступ внутрь ячейки, чтобы не захватывать рамку, px
# =====================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
    force=True,
)
log = logging.getLogger("predict-tesseract")


def normalize_text(s) -> str:
    """Обрезка краёв + схлопывание любых пробелов в один. ИДЕНТИЧНО эталону."""
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).strip())


# ================================================================
#  НАСТРОЙКА TESSERACT
# ================================================================
def setup_tesseract() -> bool:
    cmd = TESSERACT_CMD
    if not os.path.isfile(cmd):
        found = shutil.which("tesseract")
        if found:
            cmd = found
            log.info(f"TESSERACT_CMD не найден, использую найденный в PATH: {cmd}")
        else:
            log.error(f"tesseract.exe не найден по пути {TESSERACT_CMD} и нет в PATH.")
            log.error("Узнай путь командой `where tesseract` в cmd и впиши в TESSERACT_CMD.")
            return False
    pytesseract.pytesseract.tesseract_cmd = cmd
    try:
        langs = pytesseract.get_languages(config="")
        log.info(f"Tesseract: {cmd} | языки: {', '.join(sorted(langs))}")
        if "rus" not in langs:
            log.warning("В Tesseract НЕТ языка 'rus'! Положи rus.traineddata в папку tessdata, "
                        "иначе кириллица распознаётся не будет.")
    except Exception as e:
        log.warning(f"Не удалось получить список языков Tesseract: {e}")
    return True


# ================================================================
#  ПОИСК ОБЛАСТЕЙ ТАБЛИЦ (морфология)
# ================================================================
def find_table_regions(img: np.ndarray) -> list:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    _, binary = cv2.threshold(gray, 200, 255, cv2.THRESH_BINARY_INV)
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (40, 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, 40))
    h_lines = cv2.morphologyEx(binary, cv2.MORPH_OPEN, h_kernel, iterations=2)
    v_lines = cv2.morphologyEx(binary, cv2.MORPH_OPEN, v_kernel, iterations=2)
    combined = cv2.bitwise_or(h_lines, v_lines)
    dilated = cv2.dilate(combined, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)), iterations=2)
    contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    regions, min_area = [], img.shape[0] * img.shape[1] * MIN_TABLE_AREA_PCT
    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w * h > min_area and w > MIN_CELL_DIM and h > MIN_CELL_DIM:
            regions.append((x, y, w, h))
    regions.sort(key=lambda k: (k[1], k[0]))  # сверху вниз, слева направо
    return regions


# ================================================================
#  РАЗБОР СЕТКИ ВНУТРИ ОБЛАСТИ
# ================================================================
def _line_positions(line_img: np.ndarray, axis: int, min_count: int, tol: int) -> list:
    """Возвращает координаты линий. axis=0 -> горизонтальные (по строкам, y),
    axis=1 -> вертикальные (по столбцам, x)."""
    proj = (line_img > 0).sum(axis=1 if axis == 0 else 0)
    on = proj >= min_count
    positions, i, n = [], 0, len(on)
    while i < n:
        if on[i]:
            j = i
            while j < n and on[j]:
                j += 1
            positions.append((i + j - 1) // 2)
            i = j
        else:
            i += 1
    # склейка очень близких линий
    merged = []
    for p in positions:
        if merged and p - merged[-1] <= tol:
            merged[-1] = (merged[-1] + p) // 2
        else:
            merged.append(p)
    return merged


def detect_grid(crop_bgr: np.ndarray):
    """Возвращает (row_bounds, col_bounds) — координаты линий сетки."""
    gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)
    bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
    h, w = bw.shape
    h_len = max(10, w // H_KERNEL_DIVISOR)
    v_len = max(10, h // V_KERNEL_DIVISOR)
    h_lines = cv2.morphologyEx(bw, cv2.MORPH_OPEN,
                               cv2.getStructuringElement(cv2.MORPH_RECT, (h_len, 1)), iterations=1)
    v_lines = cv2.morphologyEx(bw, cv2.MORPH_OPEN,
                               cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_len)), iterations=1)
    row_bounds = _line_positions(h_lines, 0, int(H_LINE_MIN_FRAC * w), LINE_MERGE_TOL)
    col_bounds = _line_positions(v_lines, 1, int(V_LINE_MIN_FRAC * h), LINE_MERGE_TOL)
    return sorted(row_bounds), sorted(col_bounds)


def ocr_cell(cell_bgr: np.ndarray) -> str:
    if cell_bgr.size == 0:
        return ""
    gray = cv2.cvtColor(cell_bgr, cv2.COLOR_BGR2GRAY)
    # лёгкое укрупнение мелких ячеек помогает Tesseract
    hh, ww = gray.shape
    if max(hh, ww) < 40:
        gray = cv2.resize(gray, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
    try:
        return pytesseract.image_to_string(gray, lang=OCR_LANG, config=f"--psm {TESS_PSM}")
    except Exception as e:
        log.warning(f"OCR ячейки не удался: {e}")
        return ""


def region_to_canonical(crop_bgr: np.ndarray):
    """Область таблицы -> канонический HTML (плоская сетка строк×столбцов)."""
    rows_b, cols_b = detect_grid(crop_bgr)
    if len(rows_b) < 2 or len(cols_b) < 2:
        return None  # сетку распознать не удалось — честный промах структуры
    out = ["<html><body><table>"]
    for i in range(len(rows_b) - 1):
        y0, y1 = rows_b[i], rows_b[i + 1]
        out.append("<tr>")
        for j in range(len(cols_b) - 1):
            x0, x1 = cols_b[j], cols_b[j + 1]
            cy0, cy1 = y0 + CELL_PAD, y1 - CELL_PAD
            cx0, cx1 = x0 + CELL_PAD, x1 - CELL_PAD
            if cy1 <= cy0 or cx1 <= cx0:
                text = ""
            else:
                text = ocr_cell(crop_bgr[cy0:cy1, cx0:cx1])
            out.append(f"<td>{html.escape(normalize_text(text))}</td>")
        out.append("</tr>")
    out.append("</table></body></html>")
    return "\n".join(out)


# ================================================================
#  ОБРАБОТКА ОДНОГО PDF
# ================================================================
def process_pdf(pdf_path: str):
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
        for (x, y, w, h) in find_table_regions(img):
            crop = img[y:y + h, x:x + w]
            canon = region_to_canonical(crop)
            if canon:
                all_tables.append(canon)
    doc.close()
    return all_tables, n_pages


def save_xlsx(canonical_html: str, out_path: str):
    """Канонический HTML -> .xlsx (по желанию)."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    r = 0
    for tr in re.findall(r"<tr>(.*?)</tr>", canonical_html, flags=re.S):
        c = 0
        for m in re.finditer(r"<td[^>]*>(.*?)</td>", tr, flags=re.S):
            ws.cell(row=r + 1, column=c + 1, value=html.unescape(m.group(1)))
            c += 1
        r += 1
    wb.save(out_path)


# ================================================================
#  ОСНОВНОЙ ЦИКЛ
# ================================================================
def main():
    if not setup_tesseract():
        return
    if not os.path.isdir(INPUT_DIR):
        log.error(f"Папка с PDF не найдена: {INPUT_DIR}. Поправь INPUT_DIR вверху файла.")
        return
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    pdfs = sorted(
        p for p in glob.glob(os.path.join(INPUT_DIR, "*.pdf"))
        if not os.path.basename(p).startswith("~$")
    )
    if not pdfs:
        log.error(f"В папке {INPUT_DIR} нет файлов .pdf")
        return

    log.info(f"PDF к обработке: {len(pdfs)} | OCR={OCR_LANG}, ZOOM={ZOOM}")
    summary, total_tables, zero_pdfs = [], 0, []
    for i, pdf in enumerate(pdfs, 1):
        stem = os.path.splitext(os.path.basename(pdf))[0]
        log.info(f"[{i}/{len(pdfs)}] {stem}")
        t0 = time.perf_counter()
        try:
            tables, n_pages = process_pdf(pdf)
            status = "ok"
        except Exception as e:
            tables, n_pages, status = [], 0, f"error: {e}"
            log.error(f"   Ошибка обработки: {e}")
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
            log.warning(f"   таблиц/сетки не найдено ({dt:.1f} с)")
        elif len(tables) == 1:
            log.info(f"   таблиц: 1 -> {stem}.html ({dt:.1f} с)")
        else:
            log.warning(
                f"   найдено {len(tables)} таблиц: первая -> {stem}.html, "
                f"остальные -> {stem}__t2.html … — проверь вручную ({dt:.1f} с)"
            )

        total_tables += len(tables)
        summary.append((stem, os.path.basename(pdf), n_pages, len(tables), round(dt, 2), status))

    with open(SUMMARY_CSV, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["table_id", "pdf", "n_pages", "n_tables_found", "time_sec", "status"])
        w.writerows(summary)

    log.info("=" * 60)
    log.info(f"Готово. PDF: {len(pdfs)} | таблиц сохранено: {total_tables} | HTML -> {OUTPUT_DIR}")
    if zero_pdfs:
        log.warning(
            f"Без таблиц/сетки ({len(zero_pdfs)}): {', '.join(zero_pdfs)} — "
            "промахи детекции/реконструкции сетки, зафиксируй для главы 2."
        )
    log.info(f"Сводка времени/числа таблиц: {SUMMARY_CSV}.")


if __name__ == "__main__":
    main()