FROM python:3.12-slim
# poppler-utils + tesseract (Dutch) are only used for OCR of PDFs without a text layer
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr tesseract-ocr-nld \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py .
ENV PYTHONUNBUFFERED=1
VOLUME /data
CMD ["python", "app.py"]
