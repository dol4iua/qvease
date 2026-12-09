FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data

WORKDIR /app

COPY requirements.txt requirements-docker.txt ./
RUN pip install -r requirements-docker.txt

COPY . .

# Сервер працює не від root. Тека logs/ потрібна для журналу помилок, staticfiles/ — для WhiteNoise
RUN useradd --system --create-home --uid 1000 kvizi \
    && mkdir -p /data/media /app/logs /app/staticfiles \
    && chown -R kvizi:kvizi /data /app/logs /app/staticfiles \
    && chmod +x docker/entrypoint.sh
USER kvizi

EXPOSE 3000
ENTRYPOINT ["docker/entrypoint.sh"]
# Один процес: відкриті кімнати живуть у його памʼяті
CMD ["python", "manage.py", "serve", "--port", "3000"]
