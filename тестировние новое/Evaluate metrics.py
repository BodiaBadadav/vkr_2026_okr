#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Оценщик: сравнивает HTML-предсказания каждой системы с эталонным HTML и считает метрики.

Что считает на каждую таблицу:
  * TEDS           — структура + содержимое (дерево правок), главная метрика;
  * TEDS-Struct    — только структура (текст игнорируется);
  * CER / WER      — ошибка по символам / словам (содержимое), формат чисел и омоглифы
                     не штрафуются (нормализация как у эталона);
  * точность по числовым ячейкам — доля числовых ячеек эталона, где значение совпало
                     (главная метрика для денежных данных);
  * размеры сетки  — строки/столбцы эталона и предсказания.

Что выдаёт:
  * metrics_per_table.csv — одна строка на (таблица × система): сырые данные для графиков;
  * metrics_summary.csv   — по каждой системе: среднее ± 95% бутстрэп-ДИ, в т.ч. в разрезе
                            по quality и complex_merges, доля «нет вывода», медиана/p95 времени;
  * в консоли — сводный рейтинг и попарное сравнение твоей системы с остальными (Wilcoxon).

Отсутствие файла-предсказания для размеченной таблицы = система не выдала результат:
TEDS=0, CER=1.0, числовые ячейки не зачтены, и это учитывается в «доле без вывода».
Лишние файлы <table_id>__t2.html в сравнении не участвуют (они для ручной проверки).

Запуск из VS Code: задай пути/системы ниже и нажми Run.
Зависимости: только то, что уже стоит (openpyxl, beautifulsoup4, scipy опционально).
"""

import os
import csv
import math
import random
import logging
from pathlib import Path

from bs4 import BeautifulSoup
from openpyxl import load_workbook

# нормализация — единый источник истины; если файла рядом нет, используется встроенная копия
try:
    from Table_metrics_normalize import normalize_text, canonicalize_cell, numeric_value
    _NORM_SRC = "Table_metrics_normalize.py"
except Exception:
    _NORM_SRC = "встроенная копия"
    import re
    from decimal import Decimal, InvalidOperation

    _HOMOGLYPHS = {
        "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O",
        "Р": "P", "С": "C", "Т": "T", "У": "Y", "Х": "X", "І": "I", "Ј": "J", "Ѕ": "S",
        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x",
        "і": "i", "ј": "j", "ѕ": "s",
    }
    _HOMO_TABLE = {ord(k): v for k, v in _HOMOGLYPHS.items()}
    _NUM_RE = re.compile(r"[+-]?\d[\d \u00a0.,]*\d|[+-]?\d")

    def normalize_text(s):
        if s is None:
            return ""
        return re.sub(r"\s+", " ", str(s).strip())

    def _parse_number(tok):
        t = tok.strip().replace("\u00a0", " ").replace(" ", "")
        if "," in t and "." in t:
            if t.rfind(",") > t.rfind("."):
                t = t.replace(".", "").replace(",", ".")
            else:
                t = t.replace(",", "")
        else:
            t = t.replace(",", ".")
        if not re.fullmatch(r"[+-]?\d+(\.\d+)?", t):
            return None
        try:
            return Decimal(t)
        except InvalidOperation:
            return None

    def _canon_number_str(d):
        d = d.normalize()
        return "0" if d == 0 else format(d, "f")

    def _canon_numbers(s):
        return _NUM_RE.sub(lambda m: (_canon_number_str(_parse_number(m.group(0)))
                                      if _parse_number(m.group(0)) is not None else m.group(0)), s)

    def canonicalize_cell(s):
        return _canon_numbers(normalize_text(s).translate(_HOMO_TABLE))

    def numeric_value(s):
        t = normalize_text(s)
        if t == "":
            return None
        d = _parse_number(t)
        return _canon_number_str(d) if d is not None else None

# ==================== НАСТРОЙКИ (поменяй под себя) ====================
# Корневая папка, где лежат все папки и файлы ниже. Укажи путь к директории
# с результатами тестирования — тогда остальные пути можно писать просто именами.
# Если оставить "", все пути берутся как есть (относительно места запуска или полные).
BASE_DIR = r""   # например: r"C:\Users\user\Desktop\универ\диплом мага\практическая часть\тестирование новое"

# Манифест с разметкой (нужен для страт quality/complex_merges) и папка с эталонами.
MANIFEST_PATH = r"манифест_кр_с_эталоном.xlsx"
GT_HTML_DIR   = r"gt_html-эталон"

# Системы: имя в отчёте -> {папка с предсказаниями, файл с таймингами}.
# Папка и тайминги для каждой системы заданы рядом, в одном месте.
# Несуществующие папки оценщик пропускает (можно запускать с неполным набором).
# Тайминги необязательны: если файла нет — столбцы времени останутся пустыми.
SYSTEMS = {
    "PaddleOCR-eslav-stok": {"pred_dir": r"gt_html_PaddleOCR-eslav-stok", "summary": r"pred_summary-PaddleOCR-eslav-stok.csv"},
    "PaddleOCR-eslav": {"pred_dir": r"gt_html_PaddleOCR-eslav", "summary": r"pred_summary-PaddleOCR-eslav.csv"},
    "PaddleOCR-vl":    {"pred_dir": r"gt_html_PaddleOCR-vl",     "summary": r"pred_summary_PaddleOCR-vl.csv"},
    "docling":         {"pred_dir": r"gt_html_docling",          "summary": r"pred_summary_docling.csv"},
    "tesseract":       {"pred_dir": r"gt_html_tesseract",        "summary": r"pred_summary_tesseract.csv"},
    "surya":           {"pred_dir": r"gt_html_surya",            "summary": r"pred_summary_surya.csv"},
    # Эксперимент "до/после постобработки": если прогонишь eslav без fix_ocr_text в
    # отдельную папку, добавь её сюда отдельной строкой, например:
    # "PaddleOCR-eslav-raw": {"pred_dir": r"gt_html_PaddleOCR-eslav-raw", "summary": r""},
}
PRIMARY_SYSTEM = "PaddleOCR-eslav"   # с кем сравнивать остальные попарно

STRATA_COLS = ["quality", "complex_merges"]   # столбцы манифеста для разрезов
PERTABLE_CSV = r"metrics_per_table.csv"       # куда писать подробности (создастся в BASE_DIR)
SUMMARY_CSV  = r"metrics_summary.csv"          # куда писать сводку
BOOTSTRAP_N  = 2000
RANDOM_SEED  = 42
# =====================================================================


def _resolve(path: str) -> str:
    """Путь относительно BASE_DIR (если он задан и путь не абсолютный)."""
    if not path:
        return path
    if BASE_DIR and not os.path.isabs(path):
        return os.path.join(BASE_DIR, path)
    return path

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(message)s",
                    datefmt="%H:%M:%S", force=True)
log = logging.getLogger("eval")


# ================================================================
#  РАССТОЯНИЕ ЛЕВЕНШТЕЙНА (для строк и для списков токенов)
# ================================================================
def levenshtein(a, b) -> int:
    if list(a) == list(b):
        return 0
    if len(a) == 0:
        return len(b)
    if len(b) == 0:
        return len(a)
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i]
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (0 if ai == b[j - 1] else 1)))
        prev = cur
    return prev[-1]


def _norm_lev(a: str, b: str) -> float:
    if not a and not b:
        return 0.0
    return levenshtein(a, b) / max(len(a), len(b))


# ================================================================
#  ДЕРЕВО ТАБЛИЦЫ И TEDS (проверено на эталонных случаях)
# ================================================================
class _Node:
    __slots__ = ("tag", "colspan", "rowspan", "text", "children")

    def __init__(self, tag, colspan=1, rowspan=1, text=""):
        self.tag = tag
        self.colspan = colspan
        self.rowspan = rowspan
        self.text = text
        self.children = []


def _cell_spans(cell):
    try:
        cs = int(cell.get("colspan", 1) or 1)
    except (TypeError, ValueError):
        cs = 1
    try:
        rs = int(cell.get("rowspan", 1) or 1)
    except (TypeError, ValueError):
        rs = 1
    return cs, rs


def build_tree(html: str):
    soup = BeautifulSoup(html or "", "html.parser")
    table = soup.find("table")
    if table is None:
        return None
    root = _Node("table")
    for tr in table.find_all("tr"):
        trn = _Node("tr")
        for cell in tr.find_all(["td", "th"]):
            cs, rs = _cell_spans(cell)
            trn.children.append(_Node("td", cs, rs, normalize_text(cell.get_text(separator=" "))))
        root.children.append(trn)
    return root


def _postorder(root):
    nodes, lld = [None], [0]  # 1-based индексация

    def rec(n):
        my_l = None
        for i, c in enumerate(n.children):
            ci = rec(c)
            if i == 0:
                my_l = lld[ci]
        nodes.append(n)
        idx = len(nodes) - 1
        lld.append(my_l if n.children else idx)
        return idx

    rec(root)
    return nodes, lld


def _keyroots(lld):
    seen, kr = set(), []
    for i in range(len(lld) - 1, 0, -1):
        if lld[i] not in seen:
            seen.add(lld[i])
            kr.append(i)
    return sorted(kr)


def _rename_cost(a, b, struct_only):
    if a.tag != b.tag:
        return 1.0
    if a.tag in ("table", "tr"):
        return 0.0
    if a.colspan != b.colspan or a.rowspan != b.rowspan:  # td
        return 1.0
    if struct_only:
        return 0.0
    return _norm_lev(a.text, b.text)


def _tree_edit_distance(rootA, rootB, struct_only=False):
    A, lA = _postorder(rootA)
    B, lB = _postorder(rootB)
    nA, nB = len(A) - 1, len(B) - 1
    TD = [[0.0] * (nB + 1) for _ in range(nA + 1)]
    fd = [[0.0] * (nB + 1) for _ in range(nA + 1)]
    for i in _keyroots(lA):
        for j in _keyroots(lB):
            li, lj = lA[i], lB[j]
            fd[li - 1][lj - 1] = 0.0
            for di in range(li, i + 1):
                fd[di][lj - 1] = fd[di - 1][lj - 1] + 1
            for dj in range(lj, j + 1):
                fd[li - 1][dj] = fd[li - 1][dj - 1] + 1
            for di in range(li, i + 1):
                for dj in range(lj, j + 1):
                    if lA[di] == li and lB[dj] == lj:
                        c = _rename_cost(A[di], B[dj], struct_only)
                        fd[di][dj] = min(fd[di - 1][dj] + 1, fd[di][dj - 1] + 1, fd[di - 1][dj - 1] + c)
                        TD[di][dj] = fd[di][dj]
                    else:
                        fd[di][dj] = min(fd[di - 1][dj] + 1, fd[di][dj - 1] + 1,
                                         fd[lA[di] - 1][lB[dj] - 1] + TD[di][dj])
    return TD[nA][nB], nA, nB


def teds(gt_tree, pred_tree, struct_only=False) -> float:
    if gt_tree is None or pred_tree is None:
        return 0.0
    d, nA, nB = _tree_edit_distance(gt_tree, pred_tree, struct_only)
    denom = max(nA, nB)
    return 1.0 - d / denom if denom > 0 else 1.0


# ================================================================
#  СЕТКА И СОДЕРЖИМОЕ
# ================================================================
def cells_with_pos(html: str):
    """Список (row, col, text) по верхне-левым позициям ячеек (с учётом объединений)."""
    soup = BeautifulSoup(html or "", "html.parser")
    table = soup.find("table")
    if table is None:
        return []
    occupied, out = set(), []
    for r, tr in enumerate(table.find_all("tr")):
        c = 0
        for cell in tr.find_all(["td", "th"]):
            while (r, c) in occupied:
                c += 1
            cs, rs = _cell_spans(cell)
            out.append((r, c, normalize_text(cell.get_text(separator=" "))))
            for dr in range(rs):
                for dc in range(cs):
                    occupied.add((r + dr, c + dc))
            c += cs
    return out


def dense_grid(html: str):
    """Плотная сетка строк×столбцов (объединённые ячейки растиражированы). Возвращает (grid, nrows, ncols)."""
    soup = BeautifulSoup(html or "", "html.parser")
    table = soup.find("table")
    if table is None:
        return [], 0, 0
    occupied, filled, ncols = set(), {}, 0
    for r, tr in enumerate(table.find_all("tr")):
        c = 0
        for cell in tr.find_all(["td", "th"]):
            while (r, c) in occupied:
                c += 1
            cs, rs = _cell_spans(cell)
            txt = normalize_text(cell.get_text(separator=" "))
            for dr in range(rs):
                for dc in range(cs):
                    filled[(r + dr, c + dc)] = txt
                    occupied.add((r + dr, c + dc))
            c += cs
        ncols = max(ncols, c)
    nrows = (max((rr for rr, _ in filled), default=-1) + 1)
    grid = [["" for _ in range(ncols)] for _ in range(nrows)]
    for (rr, cc), t in filled.items():
        if rr < nrows and cc < ncols:
            grid[rr][cc] = t
    return grid, nrows, ncols


def compute_metrics(gt_html: str, pred_html: str) -> dict:
    gt_tree, pred_tree = build_tree(gt_html), build_tree(pred_html)
    has_output = 1 if (pred_tree is not None and pred_html.strip()) else 0

    m = {
        "teds":        teds(gt_tree, pred_tree, struct_only=False),
        "teds_struct": teds(gt_tree, pred_tree, struct_only=True),
        "has_output":  has_output,
    }

    # CER / WER по содержимому (формат чисел и омоглифы не штрафуются)
    gt_cells = [canonicalize_cell(t) for (_, _, t) in cells_with_pos(gt_html)]
    pred_cells = [canonicalize_cell(t) for (_, _, t) in cells_with_pos(pred_html)]
    gt_chars = "\t".join(gt_cells)
    pred_chars = "\t".join(pred_cells)
    m["cer"] = levenshtein(gt_chars, pred_chars) / max(1, len(gt_chars))
    gt_tokens = " ".join(gt_cells).split()
    pred_tokens = " ".join(pred_cells).split()
    m["wer"] = levenshtein(gt_tokens, pred_tokens) / max(1, len(gt_tokens))

    # Точность по числовым ячейкам (эталон считается один раз, предсказание — по позиции)
    pred_grid, _, _ = dense_grid(pred_html)
    n_total = n_correct = 0
    for (r, c, txt) in cells_with_pos(gt_html):
        gv = numeric_value(txt)
        if gv is None:
            continue
        n_total += 1
        pv = None
        if r < len(pred_grid) and c < len(pred_grid[r]):
            pv = numeric_value(pred_grid[r][c])
        if pv is not None and pv == gv:
            n_correct += 1
    m["num_total"] = n_total
    m["num_correct"] = n_correct

    _, gr, gc = dense_grid(gt_html)
    _, pr, pc = dense_grid(pred_html)
    m["gt_rows"], m["gt_cols"], m["pred_rows"], m["pred_cols"] = gr, gc, pr, pc
    return m


# ================================================================
#  СТАТИСТИКА
# ================================================================
def mean(xs):
    return sum(xs) / len(xs) if xs else float("nan")


def bootstrap_ci(values, n=BOOTSTRAP_N, seed=RANDOM_SEED):
    if not values:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    k = len(values)
    means = sorted(sum(values[rng.randrange(k)] for _ in range(k)) / k for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n)]


def percentile(xs, q):
    if not xs:
        return float("nan")
    s = sorted(xs)
    idx = min(len(s) - 1, int(q * (len(s) - 1) + 0.5))
    return s[idx]


# ================================================================
#  ЗАГРУЗКА ДАННЫХ
# ================================================================
def read_manifest():
    """Возвращает dict: table_id -> {страты}. Берём строки, у которых есть эталонный HTML."""
    wb = load_workbook(_resolve(MANIFEST_PATH), data_only=True)
    ws = wb.active
    header = [c.value for c in ws[1]]
    idx = {name: i for i, name in enumerate(header) if name is not None}
    if "table_id" not in idx:
        raise RuntimeError("В манифесте нет столбца table_id")
    info = {}
    for row in ws.iter_rows(min_row=2, values_only=True):
        tid = row[idx["table_id"]]
        if tid is None or str(tid).strip() == "":
            continue
        tid = str(tid).strip()
        strata = {}
        for col in STRATA_COLS:
            v = row[idx[col]] if col in idx and idx[col] < len(row) else None
            strata[col] = str(v).strip() if v not in (None, "") else "n/a"
        info[tid] = strata
    return info


def read_timings(path):
    times = {}
    if not path or not os.path.isfile(path):
        return times
    with open(path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                times[row["table_id"]] = float(row["time_sec"])
            except (KeyError, ValueError, TypeError):
                pass
    return times


def load_html(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


# ================================================================
#  ОСНОВНОЙ ПРОГОН
# ================================================================
def main():
    log.info(f"Нормализация: {_NORM_SRC}")
    manifest_path = _resolve(MANIFEST_PATH)
    gt_dir = _resolve(GT_HTML_DIR)
    if not os.path.isfile(manifest_path):
        log.error(f"Манифест не найден: {manifest_path}")
        return
    if not os.path.isdir(gt_dir):
        log.error(f"Папка эталонов не найдена: {gt_dir}")
        return

    manifest = read_manifest()
    # размеченные таблицы = те, для которых реально есть эталонный HTML на диске
    table_ids = [tid for tid in manifest if os.path.isfile(os.path.join(gt_dir, tid + ".html"))]
    table_ids.sort()
    if not table_ids:
        log.error("Не найдено ни одного эталонного <table_id>.html в GT_HTML_DIR.")
        return
    log.info(f"Размеченных таблиц: {len(table_ids)}")

    systems = {}
    for name, cfg in SYSTEMS.items():
        pred_dir = _resolve(cfg.get("pred_dir", ""))
        if pred_dir and os.path.isdir(pred_dir):
            systems[name] = pred_dir
        else:
            log.warning(f"Папка системы '{name}' не найдена ({pred_dir}) — пропускаю.")
    if not systems:
        log.error("Не найдено ни одной папки с предсказаниями.")
        return
    log.info(f"Системы к оценке: {', '.join(systems)}")

    timings = {name: read_timings(_resolve(SYSTEMS[name].get("summary", ""))) for name in systems}

    # ---- расчёт по каждой таблице × системе ----
    gt_cache = {tid: load_html(os.path.join(gt_dir, tid + ".html")) for tid in table_ids}
    per_table_rows = []
    # данные для агрегации: results[name][tid] = метрики
    results = {name: {} for name in systems}

    for name, folder in systems.items():
        for tid in table_ids:
            pred_path = os.path.join(folder, tid + ".html")
            pred_html = load_html(pred_path) if os.path.isfile(pred_path) else ""
            m = compute_metrics(gt_cache[tid], pred_html)
            m["time_sec"] = timings[name].get(tid, "")
            results[name][tid] = m
            row = {"table_id": tid, "system": name}
            row.update({c: manifest[tid][c] for c in STRATA_COLS})
            row.update({k: m[k] for k in ("has_output", "teds", "teds_struct", "cer", "wer",
                                          "num_total", "num_correct", "gt_rows", "gt_cols",
                                          "pred_rows", "pred_cols", "time_sec")})
            per_table_rows.append(row)
        log.info(f"  {name}: посчитано {len(table_ids)} таблиц")

    # ---- запись per-table ----
    pt_fields = ["table_id", "system"] + STRATA_COLS + ["has_output", "teds", "teds_struct",
                 "cer", "wer", "num_total", "num_correct", "gt_rows", "gt_cols",
                 "pred_rows", "pred_cols", "time_sec"]
    with open(_resolve(PERTABLE_CSV), "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=pt_fields)
        w.writeheader()
        for row in per_table_rows:
            w.writerow({k: (round(row[k], 4) if isinstance(row[k], float) else row[k]) for k in pt_fields})

    # ---- агрегация (overall + по стратам) ----
    def aggregate(name, tids):
        ms = [results[name][t] for t in tids]
        teds_v = [x["teds"] for x in ms]
        tedss_v = [x["teds_struct"] for x in ms]
        cer_v = [x["cer"] for x in ms]
        num_tot = sum(x["num_total"] for x in ms)
        num_cor = sum(x["num_correct"] for x in ms)
        no_out = sum(1 for x in ms if not x["has_output"])
        times = [x["time_sec"] for x in ms if isinstance(x["time_sec"], (int, float))]
        tl, th = bootstrap_ci(teds_v)
        sl, sh = bootstrap_ci(tedss_v)
        cl, ch = bootstrap_ci(cer_v)
        return {
            "n": len(tids),
            "teds_mean": mean(teds_v), "teds_lo": tl, "teds_hi": th,
            "tedss_mean": mean(tedss_v), "tedss_lo": sl, "tedss_hi": sh,
            "cer_mean": mean(cer_v), "cer_lo": cl, "cer_hi": ch,
            "wer_mean": mean([x["wer"] for x in ms]),
            "num_acc": (num_cor / num_tot) if num_tot else float("nan"),
            "no_output_rate": no_out / len(tids) if tids else float("nan"),
            "time_median": percentile(times, 0.5) if times else "",
            "time_p95": percentile(times, 0.95) if times else "",
        }

    summary_rows = []
    for name in systems:
        summary_rows.append({"system": name, "stratum_col": "overall", "stratum_value": "all",
                             **aggregate(name, table_ids)})
        for col in STRATA_COLS:
            vals = sorted({manifest[t][col] for t in table_ids})
            for v in vals:
                tids = [t for t in table_ids if manifest[t][col] == v]
                if tids:
                    summary_rows.append({"system": name, "stratum_col": col, "stratum_value": v,
                                         **aggregate(name, tids)})

    sm_fields = ["system", "stratum_col", "stratum_value", "n",
                 "teds_mean", "teds_lo", "teds_hi", "tedss_mean", "tedss_lo", "tedss_hi",
                 "cer_mean", "cer_lo", "cer_hi", "wer_mean", "num_acc", "no_output_rate",
                 "time_median", "time_p95"]
    with open(_resolve(SUMMARY_CSV), "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=sm_fields)
        w.writeheader()
        for row in summary_rows:
            w.writerow({k: (round(row[k], 4) if isinstance(row[k], float) else row.get(k, "")) for k in sm_fields})

    # ---- консоль: общий рейтинг ----
    log.info("=" * 72)
    log.info("ИТОГ (overall), отсортировано по TEDS:")
    log.info(f"{'система':14} {'TEDS':>7} {'95% ДИ':>15} {'TEDS-S':>7} {'CER':>6} "
             f"{'числа':>6} {'нет вых.':>8} {'медиана,с':>9}")
    overall = [r for r in summary_rows if r["stratum_col"] == "overall"]
    for r in sorted(overall, key=lambda x: x["teds_mean"], reverse=True):
        tmed = f"{r['time_median']:.1f}" if isinstance(r["time_median"], (int, float)) else "—"
        log.info(f"{r['system']:14} {r['teds_mean']:7.3f} "
                 f"[{r['teds_lo']:.3f};{r['teds_hi']:.3f}] {r['tedss_mean']:7.3f} "
                 f"{r['cer_mean']:6.3f} {r['num_acc']:6.3f} {r['no_output_rate']:8.2f} {tmed:>9}")

    # ---- попарное сравнение с твоей системой (Wilcoxon на TEDS) ----
    if PRIMARY_SYSTEM in systems:
        try:
            from scipy.stats import wilcoxon
            have_scipy = True
        except Exception:
            have_scipy = False
        log.info("-" * 72)
        log.info(f"Попарно с '{PRIMARY_SYSTEM}' (TEDS по таблицам):")
        base = [results[PRIMARY_SYSTEM][t]["teds"] for t in table_ids]
        for name in systems:
            if name == PRIMARY_SYSTEM:
                continue
            other = [results[name][t]["teds"] for t in table_ids]
            diff = mean(base) - mean(other)
            pstr = ""
            if have_scipy and any(b != o for b, o in zip(base, other)):
                try:
                    pstr = f", p={wilcoxon(base, other).pvalue:.4g}"
                except Exception:
                    pstr = ""
            log.info(f"  {PRIMARY_SYSTEM} − {name}: ΔTEDS = {diff:+.3f}{pstr}")

    log.info("=" * 72)
    log.info(f"Готово. Подробно: {_resolve(PERTABLE_CSV)} | сводка: {_resolve(SUMMARY_CSV)}")


if __name__ == "__main__":
    main()