FROM python:3.10-slim

WORKDIR /app

# Системные зависимости для OpenCV и PaddleOCR
RUN apt-get update && apt-get install -y \
    libgl1 libglib2.0-0 libsm6 libxext6 libxrender1 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Устанавливаем Python-зависимости
COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копируем код приложения
COPY app/ ./app/

# Создаём рабочие директории (включая data/ для базы)
RUN mkdir -p /app/uploads /app/results /app/app/temp /app/data /root/.paddlex

# Переменные окружения
ENV OMP_NUM_THREADS=8 \
    MKL_NUM_THREADS=8 \
    PADDLE_USE_GPU=0 \
    PADDLE_ENABLE_MKLDNN=1 \
    FLASK_ENV=production \
    PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True

# Открываем порт для Flask
EXPOSE 5000

# Запускаем веб-сервер как модуль
CMD ["python", "-u", "-m", "app.server"]