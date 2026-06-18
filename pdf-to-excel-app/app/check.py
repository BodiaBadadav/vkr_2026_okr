import os, re, json
from pathlib import Path

# Смотрим конфиги paddlex — там прописаны все зарегистрированные модели
import paddlex
px_dir = Path(paddlex.__file__).parent
print('Папка paddlex:', px_dir)

# Ищем все упоминания eslav в исходниках и конфигах
found = set()
for f in px_dir.rglob('*.py'):
    try:
        txt = f.read_text(encoding='utf-8', errors='ignore')
        matches = re.findall(r'eslav[\w_\-]+', txt)
        found.update(matches)
    except Exception:
        pass

for f in px_dir.rglob('*.yaml'):
    try:
        txt = f.read_text(encoding='utf-8', errors='ignore')
        matches = re.findall(r'eslav[\w_\-]+', txt)
        found.update(matches)
    except Exception:
        pass

for f in px_dir.rglob('*.json'):
    try:
        txt = f.read_text(encoding='utf-8', errors='ignore')
        matches = re.findall(r'eslav[\w_\-]+', txt)
        found.update(matches)
    except Exception:
        pass

print(f'Найдено eslav-моделей: {len(found)}')
for m in sorted(found):
    print(f'  {m}')
