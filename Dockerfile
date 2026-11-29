FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/bilet

COPY requirements.txt ./
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt \
    && useradd --system --no-create-home bilet \
    && install -d -m 0700 -o bilet -g bilet /srv/bilet/uploads

COPY requirements-web.txt ./
RUN pip install --no-cache-dir -r requirements-web.txt \
    && install -d -m 0700 -o bilet -g bilet /srv/bilet/privacy

COPY settings.toml ./
COPY app ./app
USER bilet

EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
