#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Пакетная генерация предсказаний кандидатом Docling (IBM) — для сравнения с твоей
системой. Аналог predict_pdf_to_html.py: прогоняет все PDF из INPUT_DIR и сохраняет
результат в OUTPUT_DIR тем же каноническим HTML, что эталон и другие предикторы,
чтобы один и тот же оценщик мог сравнить все системы.

Конфигурация Docling (под наш случай — сканы с кириллицей, CPU):
  * детектор макета RT-DETR + распознавание структуры TableFormer (режим ACCURATE);
  * do_ocr=True, force_full_page_ocr=True — обязательно для чистых сканов;
  * OCR-бэкенд EasyOCR, языки ["ru","en"]; устройство CPU, потоки = NUM_THREADS;
  * таблицы берутся через table.export_to_html() и приводятся к каноническому виду.

ВАЖНО про честность сравнения:
  * постобработка fix_ocr_text здесь НЕ применяется — она настроена под ошибки
    конкретной модели eslav, и переносить её на Docling было бы некорректно.
    Различия формата чисел и омоглифы латиница/кириллица всё равно снимаются
    на этапе метрик (нормализация одинакова для всех систем).
  * пройдёт ли Docling твой фильтр (CPU, <=10 ГБ ОЗУ, <=60 с/таблицу) — это
    результат, который надо ИЗМЕРИТЬ, а не предполагать. Запускай под тем же
    стендом с лимитом памяти, что и остальных. Если ACCURATE слишком медленный —
    переключи TABLE_ACCURATE=False (режим FAST).

Имена файлов — как у эталона: один PDF (имя = table_id) -> <table_id>.html;
лишние таблицы со страницы -> <table_id>__t2.html, __t3.html (с предупреждением в лог).

Запуск из VS Code: задай папки ниже и нажми Run.
Установка:  pip install docling   (Python 3.10+; на первом запуске EasyOCR скачает
модели — для этого нужен интернет, у тебя открытый контур на время тестов).
"""

import os
import re
import sys
import csv
import glob
import html
import time
import logging
from pathlib import Path

from bs4 import BeautifulSoup

# ==================== НАСТРОЙКИ (поменяй пути под себя) ====================
INPUT_DIR = r"pred_pdf-start"                  # папка с PDF (имя файла = table_id)
OUTPUT_DIR = r"gt_html_docling"        # куда класть HTML-предсказания Docling
SUMMARY_CSV = r"pred_summary_docling.csv"
SAVE_XLSX = False

OCR_LANGS = ["ru", "en"]   # языки EasyOCR (кириллица + латиница для абревиатур)
NUM_THREADS = 8            # потоки CPU (как у eslav)
IMAGE_SCALE = 2.0          # масштаб рендера страницы под OCR (выше = крупнее текст, медленнее)
TABLE_ACCURATE = True      # True = TableFormer ACCURATE (точнее), False = FAST (быстрее)

# PDF-бэкенд. True = PyPdfium (обход бага docling_parse с отсутствующими ресурсами-глифами,
# ошибка "filename does not exists: ...glyphs/standard/additional.dat"). pypdfium2 уже стоит.
# Поставь False, только если починишь docling_parse (pip install --force-reinstall docling-parse).
USE_PYPDFIUM_BACKEND = True
# ==========================================================================

os.environ.setdefault("OMP_NUM_THREADS", str(NUM_THREADS))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
    force=True,
)
log = logging.getLogger("predict-docling")


def normalize_text(s) -> str:
    """Обрезка краёв + схлопывание любых пробелов в один.
    ИДЕНТИЧНО normalize_text эталона и других предикторов."""
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).strip())


def table_html_to_canonical(table_html: str):
    """HTML таблицы от Docling -> канонический HTML (как у эталона).
    Сохраняет colspan/rowspan, нормализует пробелы. Без постобработки (см. шапку)."""
    soup = BeautifulSoup(table_html, "html.parser")
    table = soup.find("table")
    if table is None:
        return None

    out = ["<html><body><table>"]
    for tr in table.find_all("tr"):
        out.append("<tr>")
        for cell in tr.find_all(["td", "th"]):
            text = normalize_text(cell.get_text(separator=" "))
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


# ================================================================
#  ПОСТРОЕНИЕ КОНВЕРТЕРА DOCLING
# ================================================================
def build_converter():
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode

    # OCR-опции и акселератор в разных версиях лежат в разных модулях — импортируем мягко
    try:
        from docling.datamodel.pipeline_options import EasyOcrOptions
    except Exception:
        EasyOcrOptions = None
    try:
        from docling.datamodel.accelerator_options import AcceleratorOptions, AcceleratorDevice
    except Exception:
        from docling.datamodel.pipeline_options import AcceleratorOptions, AcceleratorDevice

    po = PdfPipelineOptions()
    po.do_ocr = True
    po.do_table_structure = True
    po.table_structure_options.do_cell_matching = True
    po.table_structure_options.mode = (
        TableFormerMode.ACCURATE if TABLE_ACCURATE else TableFormerMode.FAST
    )
    try:
        po.images_scale = IMAGE_SCALE
    except Exception:
        pass

    # OCR-бэкенд: EasyOCR, русский + английский, полностраничный OCR (важно для сканов).
    # Альтернативы (если EasyOCR на кириллице слабит): RapidOcrOptions() или TesseractOcrOptions().
    if EasyOcrOptions is not None:
        po.ocr_options = EasyOcrOptions()
    po.ocr_options.lang = OCR_LANGS
    try:
        po.ocr_options.force_full_page_ocr = True
    except Exception:
        pass
    try:
        po.ocr_options.use_gpu = False
    except Exception:
        pass

    po.accelerator_options = AcceleratorOptions(num_threads=NUM_THREADS, device=AcceleratorDevice.CPU)

    # Бэкенд чтения PDF: PyPdfium вместо штатного docling_parse (см. USE_PYPDFIUM_BACKEND).
    pdf_format_kwargs = {"pipeline_options": po}
    backend_name = "docling_parse"
    if USE_PYPDFIUM_BACKEND:
        try:
            from docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend
            pdf_format_kwargs["backend"] = PyPdfiumDocumentBackend
            backend_name = "pypdfium2"
        except Exception as e:
            log.warning(f"Не удалось подключить PyPdfium-бэкенд ({e}), остаётся стандартный docling_parse")

    log.info(
        f"Docling: бэкенд={backend_name}, TableFormer={'ACCURATE' if TABLE_ACCURATE else 'FAST'}, "
        f"OCR=EasyOCR{OCR_LANGS}, CPU/{NUM_THREADS} потоков, scale={IMAGE_SCALE}"
    )
    return DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(**pdf_format_kwargs)})


def export_table_html(table, doc) -> str:
    """table.export_to_html() — в новых версиях требует doc=, в старых нет."""
    try:
        return table.export_to_html(doc=doc)
    except TypeError:
        return table.export_to_html()
    except Exception:
        return ""


def process_pdf(converter, pdf_path: str):
    """Возвращает (список канонических HTML-таблиц, число страниц)."""
    # Примечание: если папка pred_pdf лежит по пути с кириллицей и Docling выдаёт
    # ошибку — перенеси её в латинский путь (например C:\pred_pdf).
    result = converter.convert(pdf_path)
    doc = result.document

    n_pages = 0
    try:
        n_pages = doc.num_pages()
    except Exception:
        try:
            n_pages = len(result.pages)
        except Exception:
            n_pages = 0

    tables = []
    for table in (getattr(doc, "tables", None) or []):
        h = export_table_html(table, doc)
        if not h:
            continue
        canon = table_html_to_canonical(h)
        if canon:
            tables.append(canon)
    return tables, n_pages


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

    log.info(f"PDF к обработке: {len(pdfs)}")
    try:
        converter = build_converter()  # один раз; загрузка моделей сюда не входит в тайминг
    except Exception as e:
        log.error(f"Не удалось создать конвертер Docling: {e}")
        log.error("Установлен ли пакет?  pip install docling")
        return

    summary, total_tables, zero_pdfs = [], 0, []
    for i, pdf in enumerate(pdfs, 1):
        stem = os.path.splitext(os.path.basename(pdf))[0]
        log.info(f"[{i}/{len(pdfs)}] {stem}")
        t0 = time.perf_counter()
        try:
            tables, n_pages = process_pdf(converter, pdf)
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
            "промахи детекции, зафиксируй для главы 2."
        )
    log.info(
        f"Сводка времени/числа таблиц: {SUMMARY_CSV}. "
        "ВАЖНО: первый PDF включает прогрев модели — исключи его из статистики времени."
    )


if __name__ == "__main__":
    main()