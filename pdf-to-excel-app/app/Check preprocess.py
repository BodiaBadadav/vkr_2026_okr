import os
import fitz
import cv2
import numpy as np
import tempfile

os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
from paddleocr import TableRecognitionPipelineV2


def _deskew(gray):
    inv = cv2.bitwise_not(gray)
    thr = cv2.threshold(inv, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
    coords = np.column_stack(np.where(thr > 0))
    if len(coords) < 100:
        return 0.0
    angle = cv2.minAreaRect(coords)[-1]
    if angle < -45:
        angle = 90 + angle
    elif angle > 45:
        angle = angle - 90
    if abs(angle) > 15:
        return 0.0
    return angle


def preprocess_scan(img):
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    angle = _deskew(gray)
    if abs(angle) > 0.1:
        h, w = gray.shape
        M = cv2.getRotationMatrix2D((w // 2, h // 2), angle, 1.0)
        gray = cv2.warpAffine(gray, M, (w, h),
                              flags=cv2.INTER_CUBIC,
                              borderMode=cv2.BORDER_REPLICATE)
        print(f"  deskew: {angle:.2f} град")
    gray = cv2.fastNlMeansDenoising(gray, None, h=10,
                                    templateWindowSize=7, searchWindowSize=21)
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    gray = clahe.apply(gray)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


def count_columns(html):
    """Считает сколько ячеек в каждой строке — мера 'ровности' таблицы."""
    import re
    rows = re.findall(r"<tr>(.*?)</tr>", html, re.DOTALL)
    counts = []
    for row in rows:
        cells = len(re.findall(r"<td", row))
        if cells > 0:
            counts.append(cells)
    return counts


# УКАЖИ ПУТЬ
pdf_path = r'C:\Users\user\Desktop\универ\диплом мага\практическая часть\код_практика_в11 деплой 2\ЗН 1.pdf'

p = TableRecognitionPipelineV2(
    device="cpu", cpu_threads=4,
    text_recognition_model_name="eslav_PP-OCRv5_mobile_rec",
    use_doc_orientation_classify=False,
    use_doc_unwarping=False,
    use_layout_detection=True,
    text_det_limit_side_len=20,
    text_det_limit_type="min",
)

doc = fitz.open(pdf_path)
page = doc[0]
pix = page.get_pixmap(matrix=fitz.Matrix(4.0, 4.0), alpha=False)
img = cv2.cvtColor(
    np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3),
    cv2.COLOR_RGB2BGR)
print(f"Размер: {img.shape[1]}x{img.shape[0]}px")

tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
tmp.close()

# --- БЕЗ предобработки ---
print("\n=== БЕЗ предобработки ===")
cv2.imwrite(tmp.name, img)
result = p.predict(tmp.name)
for r in result:
    for t in r["table_res_list"]:
        html = t.get("pred_html", "")
        cols = count_columns(html)
        if cols:
            from collections import Counter
            print(f"  Строк: {len(cols)}, столбцов по строкам: {Counter(cols).most_common()}")

# --- С предобработкой ---
print("\n=== С предобработкой ===")
img2 = preprocess_scan(img)
cv2.imwrite(tmp.name, img2)
result = p.predict(tmp.name)
for r in result:
    for t in r["table_res_list"]:
        html = t.get("pred_html", "")
        cols = count_columns(html)
        if cols:
            from collections import Counter
            print(f"  Строк: {len(cols)}, столбцов по строкам: {Counter(cols).most_common()}")

doc.close()
print("\nГотово. Сравни 'столбцов по строкам' — чем однороднее, тем лучше структура.")