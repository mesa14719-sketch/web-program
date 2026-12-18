FROM python:3.11-slim

# متغيرات بيئة افتراضية
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

# ثبّت PHP + المكتبات المطلوبة (اختياري — احذفها إذا لم تستخدم PHP)
RUN apt-get update && apt-get install -y --no-install-recommends \
    php-cli \
    php-curl \
    php-json \
    php-mbstring \
    php-xml \
    php-zip \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# ثبّت Python packages أولاً (طبقة cache)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# انسخ باقي الملفات
COPY . .

# أنشئ مجلد البوتات (يستخدمه server.py)
RUN mkdir -p /app/bots

# منفذ Render
EXPOSE 8000

# ✅ استخدم shell form لضمان قراءة $PORT مع fallback
CMD uvicorn server:app --host 0.0.0.0 --port ${PORT:-8000}
