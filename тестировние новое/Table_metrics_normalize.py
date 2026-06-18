#!/usr/bin/env python3
"""
Нормализация текста ячеек для честного сравнения эталона и предсказания.

Реализует два правила:
  1. ЧИСЛА сравниваются по ЗНАЧЕНИЮ, формат игнорируется. Не штрафуются:
       - десятичный разделитель ',' или '.'   (862,50  == 862.50)
       - разделитель разрядов пробелом или без (1 000 000 == 1000000)
       - хвостовые нули                         (0,00 == 0 ; 862,50 == 862,5)
     Реальная ошибка в цифрах засчитывается (100 != 700).
  2. ПОХОЖИЕ латиница/кириллица (омоглифы) не штрафуются:
       EP6 (лат.) == ЕР6 (кир.), т.к. Е→E, Р→P и т.п.
     Непохожие буквы по-прежнему различаются (ь != ъ, я != r).

Тот же модуль используется и конвертером (normalize_text), и харнессом метрик.
Все функции применяются ОДИНАКОВО к эталону и к выходу системы.
"""

import re
from decimal import Decimal, InvalidOperation

# --- омоглифы кириллица -> латиница (латиница уже считается канонической) ---
_HOMOGLYPHS = {
    # верхний регистр
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O",
    "Р": "P", "С": "C", "Т": "T", "У": "Y", "Х": "X", "І": "I", "Ј": "J", "Ѕ": "S",
    # нижний регистр
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x",
    "і": "i", "ј": "j", "ѕ": "s",
}
_HOMO_TABLE = {ord(k): v for k, v in _HOMOGLYPHS.items()}

# числовой фрагмент: начинается и кончается цифрой, внутри цифры/пробелы/.,
_NUM_RE = re.compile(r"[+-]?\d[\d \u00a0.,]*\d|[+-]?\d")


def normalize_text(s) -> str:
    """Обрезка краёв + схлопывание любых пробелов (вкл. переносы) в один."""
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).strip())


def fold_confusables(s: str) -> str:
    """Сворачивает кириллические омоглифы к латинице."""
    return s.translate(_HOMO_TABLE)


def _parse_number(tok: str):
    """Пытается разобрать токен как число (пробел = разряды, ',' или '.' = дробь).
    Возвращает Decimal или None."""
    t = tok.strip().replace("\u00a0", " ").replace(" ", "")
    if "," in t and "." in t:
        # оба разделителя -> последний считается десятичным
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


def _canon_number_str(d: Decimal) -> str:
    """Каноническая строка числа: без хвостовых нулей, без экспоненты."""
    d = d.normalize()
    if d == 0:
        return "0"
    return format(d, "f")


def canonicalize_numbers(s: str) -> str:
    """Заменяет каждый числовой фрагмент на каноническую форму значения."""
    def repl(m):
        d = _parse_number(m.group(0))
        return _canon_number_str(d) if d is not None else m.group(0)
    return _NUM_RE.sub(repl, s)


def canonicalize_cell(s) -> str:
    """Полная канонизация ячейки для сравнения: пробелы -> омоглифы -> числа."""
    return canonicalize_numbers(fold_confusables(normalize_text(s)))


def numeric_value(s):
    """Если ВСЯ ячейка — число, возвращает каноническую строку значения, иначе None.
    Используется для метрики точности по числовым ячейкам."""
    t = normalize_text(s)
    if t == "":
        return None
    d = _parse_number(t)
    return _canon_number_str(d) if d is not None else None


def cells_equal(gt, pred) -> bool:
    """Равны ли ячейки после полной канонизации."""
    return canonicalize_cell(gt) == canonicalize_cell(pred)


if __name__ == "__main__":
    # самопроверка на заявленных случаях
    cases = [
        ("1 000 000,00", "1000000.00", True,  "пробел-разряды + точка/запятая"),
        ("0,00",          "0",          True,  "хвостовые нули"),
        ("862,50",        "862,5",      True,  "хвостовой ноль"),
        ("1.000,00",      "1 000,00",   True,  "европейский формат vs пробел"),
        ("100",           "700",        False, "реальная ошибка цифры"),
        ("20,00",         "20",         True,  "запятая-нули vs целое"),
        ("EP6",           "ЕР6",        True,  "латиница vs кириллица (омоглифы)"),
        ("ШТ",            "ШT",         True,  "Т кир. vs T лат."),
        ("Кольцо",        "Колъцо",     False, "ь vs ъ — не омоглифы"),
        ("1.2x1.5x2.0",   "1,2x1,5x2,0", True, "числа внутри текста"),
        ("0209EW",        "0209ЕW",     True,  "смесь в артикуле"),
    ]
    ok = 0
    for gt, pred, exp, note in cases:
        got = cells_equal(gt, pred)
        mark = "OK " if got == exp else "FAIL"
        if got == exp:
            ok += 1
        print(f"[{mark}] {gt!r:18} ~ {pred!r:14} -> equal={got!s:5} (ожидалось {exp!s:5}) | {note}")
    print(f"\n{ok}/{len(cases)} пройдено")
    print("\nПримеры канонизации ячейки:")
    for x in ["1 850,00", "0,00", "EP6 D77+0,50mm", "Поршень EP6", "шт"]:
        print(f"  {x!r:18} -> {canonicalize_cell(x)!r}")