FROM python:3.12-slim
# poppler-utils + tesseract (Dutch) are only used for OCR of PDFs without a text layer
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr tesseract-ocr-nld \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py .
# runs as an unprivileged user (99:100 = nobody:users on Unraid; override with --user / compose "user:");
# the only writable places are /data (state.db) and /tmp
RUN useradd --uid 99 --gid 100 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin agent
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
USER 99:100
VOLUME /data
CMD ["python", "app.py"]
