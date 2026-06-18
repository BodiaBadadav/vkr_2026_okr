#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Пакетная генерация предсказаний для оценки качества.

Прогоняет ТВОЮ систему (OpenCV-локализация таблиц  +  PaddleOCR-VL-1.5) по всем PDF
в папке INPUT_DIR и сохраняет результат в OUTPUT_DIR в том же каноническом HTML,
что выдаёт эталонный конвертер Xlsx_to_html.py. Затем оценщик сравнит пары
"эталон.html  <->  предсказание.html" и посчитает TEDS / CER / точность по числам.

Как называются файлы:
  * один PDF = одна таблица, имя PDF = table_id из манифеста (например G01_p1_t1.pdf);
  * на выходе  ->  OUTPUT_DIR/<table_id>.html;
  * если на странице система найдёт БОЛЬШЕ одной таблицы — первая идёт под именем
    <table_id>.html, остальные как <table_id>__t2.html, __t3.html … (сверху вниз),
    и об этом пишется предупреждение в лог (проверишь вручную).

Дополнительно пишется pred_summary.csv: число найденных таблиц и время на каждый PDF
(данные для эксплуатационной метрики и для счётной оценки детекции).

Запуск из VS Code: задай две папки в блоке НАСТРОЙКИ ниже и нажми Run.
PaddleOCR-VL и модель должны быть установлены локально (как в приложении).

Зависимости (всё уже есть в requirements.txt проекта):
  paddleocr (PaddleOCRVL), PyMuPDF (fitz), opencv-python, numpy, beautifulsoup4, openpyxl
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

import cv2
import numpy as np
import fitz  # PyMuPDF
from bs4 import BeautifulSoup
from paddleocr import PaddleOCRVL

# ==================== НАСТРОЙКИ (поменяй пути под себя) ====================
# На Windows удобно ставить букву r перед строкой: r"C:\work\pred_pdf".

INPUT_DIR = r"pred_pdf-start"        # папка с PDF (имя файла = table_id, по одной таблице на файл)
OUTPUT_DIR = r"gt_html_PaddleOCR-vl"      # папка, КУДА класть HTML-предсказания (создастся сама)
SUMMARY_CSV = r"pred_summary_PaddleOCR-vl.csv"   # сводка: число таблиц и время на каждый PDF
SAVE_XLSX = False              # True — дополнительно класть рядом <table_id>.xlsx, как в приложении

# --- параметры пайплайна: ДОЛЖНЫ совпадать с main.py приложения ---
ZOOM = 2.5
MIN_TABLE_AREA_PCT = 0.01
MIN_CELL_DIM = 50
Y_SORT_TOLERANCE = 40.0
PADDING = 5

OCR_DEVICE = "cpu"
OCR_CPU_THREADS = 8
OCR_ENABLE_MKLDNN = True
# ==========================================================================


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
    force=True,
)
log = logging.getLogger("predict")


# ==================== НОРМАЛИЗАЦИЯ ТЕКСТА ====================
def normalize_text(s) -> str:
    """Обрезка краёв + схлопывание любых пробелов (вкл. переносы) в один.
    ИДЕНТИЧНО normalize_text из Xlsx_to_html.py / Table_metrics_normalize.py —
    чтобы эталон и предсказание готовились одинаково."""
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).strip())


def postprocess(text: str) -> str:
    """Хук под твою постобработку распознанного текста (коррекция/нормализация).
    Сейчас НИЧЕГО не меняет — это точное поведение текущего main.py.
    Если в твоём пайплайне есть исправление текста, впиши его здесь, и оно
    автоматически попадёт в предсказания (твой NLP-вклад)."""
    return text


# ==================== ЭТАП 1: ЛОКАЛИЗАЦИЯ (как в main.py) ====================
def find_table_regions(img: np.ndarray, min_area_pct: float, min_dim: int) -> list:
    """Находит таблицы по сетке линий (морфология OpenCV)."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    _, binary = cv2.threshold(gray, 200, 255, cv2.THRESH_BINARY_INV)

    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (40, 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, 40))

    h_lines = cv2.morphologyEx(binary, cv2.MORPH_OPEN, h_kernel, iterations=2)
    v_lines = cv2.morphologyEx(binary, cv2.MORPH_OPEN, v_kernel, iterations=2)

    combined = cv2.bitwise_or(h_lines, v_lines)
    dilated = cv2.dilate(combined, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)), iterations=2)

    contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    regions = []
    min_area_px = img.shape[0] * img.shape[1] * min_area_pct
    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w * h > min_area_px and w > min_dim and h > min_dim:
            regions.append((x, y, w, h))
    return regions


def sort_regions(regions: list, y_tol: float) -> list:
    """Сортировка: сверху вниз, при равной высоте слева направо."""
    if not regions:
        return []
    regions.sort(key=lambda k: k[1])
    sorted_regions, current_row = [], [regions[0]]
    for region in regions[1:]:
        if abs(region[1] - current_row[0][1]) <= y_tol:
            current_row.append(region)
        else:
            current_row.sort(key=lambda k: k[0])
            sorted_regions.extend(current_row)
            current_row = [region]
    current_row.sort(key=lambda k: k[0])
    sorted_regions.extend(current_row)
    return sorted_regions


# ==================== ЭТАП 2: РАСПОЗНАВАНИЕ (PaddleOCR-VL) ====================
_pipeline = None


def get_pipeline():
    """Ленивая инициализация PaddleOCR-VL с теми же параметрами, что в main.py."""
    global _pipeline
    if _pipeline is None:
        log.info("Инициализация PaddleOCR-VL ...")
        try:
            import paddle
            paddle.disable_static()
        except Exception:
            pass
        _pipeline = PaddleOCRVL(
            pipeline_version="v1.5",
            device=OCR_DEVICE,
            cpu_threads=OCR_CPU_THREADS,
            enable_mkldnn=OCR_ENABLE_MKLDNN,
            use_layout_detection=True,
            use_queues=True,
        )
        log.info("PaddleOCR-VL готов")
    return _pipeline


def table_html_to_canonical(table_html: str):
    """HTML таблицы от PaddleOCR-VL  ->  канонический HTML (как у эталона).
    Сохраняет структуру (colspan/rowspan), нормализует текст, прогоняет постобработку.
    Возвращает строку или None, если таблицы в разметке нет."""
    soup = BeautifulSoup(table_html, "html.parser")
    table = soup.find("table")
    if table is None:
        return None

    out = ["<html><body><table>"]
    for tr in table.find_all("tr"):
        out.append("<tr>")
        for cell in tr.find_all(["td", "th"]):
            text = postprocess(normalize_text(cell.get_text(separator=" ")))
            attrs = ""
            rs, cs = cell.get("rowspan"), cell.get("colspan")
            try:
                if rs and int(rs) > 1:
                    attrs += f' rowspan="{int(rs)}"'
            except (TypeError, ValueError):
                pass
            try:
                if cs and int(cs) > 1:
                    attrs += f' colspan="{int(cs)}"'
            except (TypeError, ValueError):
                pass
            out.append(f"<td{attrs}>{html.escape(text)}</td>")
        out.append("</tr>")
    out.append("</table></body></html>")
    return "\n".join(out)


def recognize_crop(pipeline, crop_bgr) -> list:
    """Прогоняет один вырезанный регион через PaddleOCR-VL.
    Возвращает список канонических HTML-таблиц, найденных в этом регионе."""
    tables = []
    # PaddleOCR не любит кириллицу/пробелы в путях — пишем во временный файл с латинским именем
    fd, tmp_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        cv2.imwrite(tmp_path, crop_bgr)
        results = pipeline.predict(tmp_path)
        for res in results:
            parsing = res.json.get("res", {}).get("parsing_res_list", [])
            for item in parsing:
                if item.get("block_label") == "table":
                    content = item.get("block_content", "") or ""
                    if "<table" in content.lower():
                        canon = table_html_to_canonical(content)
                        if canon:
                            tables.append(canon)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    return tables


# ==================== ОБРАБОТКА ОДНОГО PDF ====================
def process_pdf(pipeline, pdf_path: str):
    """Возвращает (список канонических HTML-таблиц, число страниц).
    Порядок таблиц: по страницам, внутри страницы — сверху вниз."""
    # Открываем из байтов — устойчиво к кириллице в пути к файлу
    data = Path(pdf_path).read_bytes()
    doc = fitz.open(stream=data, filetype="pdf")
    n_pages = len(doc)
    all_tables = []

    for p_idx in range(n_pages):
        page = doc[p_idx]
        pix = page.get_pixmap(matrix=fitz.Matrix(ZOOM, ZOOM), alpha=False)
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        img = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)

        regions = sort_regions(find_table_regions(img, MIN_TABLE_AREA_PCT, MIN_CELL_DIM), Y_SORT_TOLERANCE)
        for (x, y, w, h) in regions:
            x1, y1 = max(0, x - PADDING), max(0, y - PADDING)
            x2, y2 = min(img.shape[1], x + w + PADDING), min(img.shape[0], y + h + PADDING)
            crop = img[y1:y2, x1:x2]
            all_tables.extend(recognize_crop(pipeline, crop))

    doc.close()
    return all_tables, n_pages


# ==================== ДОПОЛНИТЕЛЬНО: СОХРАНЕНИЕ В XLSX ====================
def save_xlsx(canonical_html: str, out_path: str):
    """Канонический HTML -> .xlsx (по желанию). С учётом объединённых ячеек."""
    from openpyxl import Workbook

    soup = BeautifulSoup(canonical_html, "html.parser")
    table = soup.find("table")
    if table is None:
        return
    grid, merges, occupied = {}, [], set()
    r = 0
    for tr in table.find_all("tr"):
        c = 0
        for cell in tr.find_all(["td", "th"]):
            while (r, c) in occupied:
                c += 1
            try:
                rs = int(cell.get("rowspan", 1) or 1)
                cs = int(cell.get("colspan", 1) or 1)
            except (TypeError, ValueError):
                rs, cs = 1, 1
            grid[(r, c)] = cell.get_text()
            for dr in range(rs):
                for dc in range(cs):
                    occupied.add((r + dr, c + dc))
            if rs > 1 or cs > 1:
                merges.append((r, c, r + rs - 1, c + cs - 1))
            c += cs
        r += 1
    wb = Workbook()
    ws = wb.active
    for (rr, cc), text in grid.items():
        ws.cell(row=rr + 1, column=cc + 1, value=text)
    for (r0, c0, r1, c1) in merges:
        ws.merge_cells(start_row=r0 + 1, start_column=c0 + 1, end_row=r1 + 1, end_column=c1 + 1)
    wb.save(out_path)


# ==================== ОСНОВНОЙ ЦИКЛ ====================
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

    log.info(f"PDF к обработке: {len(pdfs)}")
    pipeline = get_pipeline()  # прогрев заранее, чтобы загрузка модели не попала в тайминг

    summary, total_tables, zero_pdfs = [], 0, []
    for i, pdf in enumerate(pdfs, 1):
        stem = os.path.splitext(os.path.basename(pdf))[0]
        log.info(f"[{i}/{len(pdfs)}] {stem}")
        t0 = time.perf_counter()
        try:
            tables, n_pages = process_pdf(pipeline, pdf)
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

    with open(SUMMARY_CSV, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["table_id", "pdf", "n_pages", "n_tables_found", "time_sec", "status"])
        w.writerows(summary)

    log.info("=" * 60)
    log.info(f"Готово. PDF: {len(pdfs)} | таблиц сохранено: {total_tables} | HTML -> {OUTPUT_DIR}")
    if zero_pdfs:
        log.warning(
            f"Без таблиц ({len(zero_pdfs)}): {', '.join(zero_pdfs)} — "
            "это промахи локализации (этап детекции), зафиксируй для главы 2."
        )
    log.info(
        f"Сводка времени/числа таблиц: {SUMMARY_CSV}. "
        "ВАЖНО: первый PDF включает прогрев модели — исключи его из статистики времени."
    )


if __name__ == "__main__":
    main()