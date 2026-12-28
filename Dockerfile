FROM python:3.11-slim

WORKDIR /app

# Установка Tesseract и языковых моделей
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-rus \
    tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

# Установка Python-зависимостей
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копирование проекта
COPY . .
RUN python -c 'from pickup_districts import address_index_count; assert address_index_count() > 0' \
    && test -s static/district-boundaries.json

# Запуск MOVENTA
CMD ["python", "bot.py"]
