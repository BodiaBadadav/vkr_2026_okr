#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Кандидат Surya 2 (Datalab) — end-to-end VLM (категория B, как PaddleOCR-VL).

Аналог других предикторов: прогоняет все PDF из INPUT_DIR и сохраняет результат
в OUTPUT_DIR тем же каноническим HTML, что эталон и остальные системы.

Как работает Surya 2:
  * единый VLM (~650M) распознаёт макет/текст/таблицы; на CPU обслуживается через
    llama.cpp (бинарь llama-server), на GPU — через vllm;
  * TableRecPredictor.predict_full([image]) отдаёт HTML таблицы (с объединениями);
  * SuryaInferenceManager на первом запуске сам поднимает сервер и качает веса.

Конвейер здесь: PyMuPDF рендерит страницу -> PIL Image -> Surya -> HTML -> канон.
Постобработка eslav сюда НЕ переносится (см. предикторы Docling/eslav) — честность
сравнения обеспечивает одинаковая нормализация на этапе метрик.

ВАЖНО для главы 2:
  * это самая «тяжёлая» по установке система: помимо `pip install surya-ocr` на CPU
    нужен бинарь llama-server (llama.cpp). Пройдёт ли она твой фильтр (CPU, <=10 ГБ,
    <=60 с/таблицу) — результат, который надо ИЗМЕРИТЬ. Запускай на том же стенде.
  * первый PDF включает подъём сервера и загрузку весов — исключай его из тайминга.

Имена файлов — как у эталона: <table_id>.html, лишние таблицы -> <table_id>__t2.html.

Запуск из VS Code: задай папки ниже, нажми Run.
Установка — см. сообщение рядом с кодом.
"""

import os
import re
import sys
import csv
import glob
import html
import time
import logging
from io import BytesIO
from pathlib import Path

import fitz  # PyMuPDF
from PIL import Image
from bs4 import BeautifulSoup

# ==================== НАСТРОЙКИ (поменяй пути под себя) ====================
INPUT_DIR = r"pred_pdf-start"               # папка с PDF (имя файла = table_id)
OUTPUT_DIR = r"gt_html_surya"       # куда класть HTML-предсказания
SUMMARY_CSV = r"pred_summary_surya.csv"
SAVE_XLSX = False

ZOOM = 4.0                # масштаб рендера страницы (как у eslav)
USE_PREDICT_FULL = True   # True = predict_full (полный HTML с объединениями)
# =====================================================================

# Surya 2 на CPU: torch-модели (детекция текста и т.п.) на CPU, VLM — через llama.cpp
os.environ.setdefault("TORCH_DEVICE", "cpu")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
    force=True,
)
log = logging.getLogger("predict-surya")


def normalize_text(s) -> str:
    """Обрезка краёв + схлопывание пробелов в один. ИДЕНТИЧНО эталону."""
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).strip())


def table_html_to_canonical(table_html: str):
    """HTML таблицы от Surya -> канонический HTML (как у эталона). Без постобработки."""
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
#  ПОСТРОЕНИЕ ПРЕДИКТОРА SURYA
# ================================================================
def build_predictor():
    from surya.table_rec import TableRecPredictor
    # Surya 2 (актуальная): предиктор через менеджер инференса
    try:
        from surya.inference import SuryaInferenceManager
        log.info("Surya 2: поднимаю SuryaInferenceManager (на CPU это llama.cpp/llama-server)…")
        return TableRecPredictor(SuryaInferenceManager())
    except Exception as e:
        # запасной путь для старого API v1
        log.warning(f"Не удалось создать менеджер v2 ({e}); пробую старый API TableRecPredictor()")
        return TableRecPredictor()


_diag_done = False


def extract_table_htmls(pred) -> list:
    """Достаёт список HTML-таблиц из одного предсказания Surya.
    Защитно: точная схема вывода может отличаться по версии — на первом предсказании
    выводим диагностику, чтобы при необходимости поправить имена полей."""
    global _diag_done
    htmls = []

    def _get(obj, key):
        if isinstance(obj, dict):
            return obj.get(key)
        return getattr(obj, key, None)

    if isinstance(pred, str):
        htmls = [pred]
    else:
        h = _get(pred, "html")
        if isinstance(h, str) and "<" in h:
            htmls.append(h)
        if not htmls:
            for attr in ("blocks", "tables", "cells", "rows"):
                items = _get(pred, attr)
                if items:
                    for it in items:
                        ih = _get(it, "html")
                        if isinstance(ih, str) and "<" in ih:
                            htmls.append(ih)
                    if htmls:
                        break

    if not _diag_done:
        _diag_done = True
        if htmls:
            log.info("Surya: HTML из предсказания извлекается успешно.")
        else:
            attrs = [a for a in dir(pred) if not a.startswith("_")][:25] if not isinstance(pred, dict) else "n/a"
            keys = list(pred.keys()) if isinstance(pred, dict) else "n/a"
            log.warning(
                f"Surya: не нашёл HTML в предсказании. type={type(pred)}; атрибуты={attrs}; "
                f"ключи={keys}. Пришли это сообщение — поправлю извлечение HTML за минуту."
            )
    return htmls


def render_pages(pdf_path: str):
    data = Path(pdf_path).read_bytes()  # из байтов — устойчиво к кириллице в пути
    doc = fitz.open(stream=data, filetype="pdf")
    n_pages = len(doc)
    images = []
    for p_idx in range(n_pages):
        pix = doc[p_idx].get_pixmap(matrix=fitz.Matrix(ZOOM, ZOOM), alpha=False)
        images.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
    doc.close()
    return images, n_pages


def process_pdf(predictor, pdf_path: str):
    images, n_pages = render_pages(pdf_path)
    tables = []
    for img in images:
        if USE_PREDICT_FULL and hasattr(predictor, "predict_full"):
            preds = predictor.predict_full([img])
        else:
            preds = predictor([img])
        for pred in (preds or []):
            for h in extract_table_htmls(pred):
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

    log.info(f"PDF к обработке: {len(pdfs)}")
    try:
        predictor = build_predictor()  # один раз; подъём сервера/загрузка весов вне тайминга
    except Exception as e:
        log.error(f"Не удалось создать предиктор Surya: {e}")
        log.error("Установлен ли пакет (pip install surya-ocr) и доступен ли llama-server для CPU?")
        return

    summary, total_tables, zero_pdfs = [], 0, []
    for i, pdf in enumerate(pdfs, 1):
        stem = os.path.splitext(os.path.basename(pdf))[0]
        log.info(f"[{i}/{len(pdfs)}] {stem}")
        t0 = time.perf_counter()
        try:
            tables, n_pages = process_pdf(predictor, pdf)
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
        "ВАЖНО: первый PDF включает подъём сервера и загрузку весов — исключи его из статистики."
    )


if __name__ == "__main__":
    main()