FROM node:22-alpine AS web-builder
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HOME=/opt/finlytics/huggingface \
    TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=1
WORKDIR /opt/finlytics

COPY requirements.txt .
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu 'torch>=2.4,<3' \
    && pip install --no-cache-dir -r requirements.txt
COPY finlytics/evidence/embeddings.py finlytics/evidence/embeddings.py
RUN python -c "from huggingface_hub import snapshot_download; from finlytics.evidence.embeddings import MODEL_NAME, MODEL_REVISION; snapshot_download(MODEL_NAME, revision=MODEL_REVISION, ignore_patterns=['*.onnx', '*.h5', '*.ot', '*.msgpack', '*.bin', 'onnx/*', 'openvino/*'])" \
    && mkdir /realm \
    && chown 1000:1000 /realm

COPY finlytics/ finlytics/
COPY --from=web-builder /web/dist/ frontend/dist/
COPY reporting/ reporting/
COPY migrations/ migrations/
COPY alembic.ini .
COPY scripts/generate_data.py scripts/
COPY deployment/ deployment/

ENV HF_HUB_OFFLINE=1
USER 1000:1000
CMD ["uvicorn", "finlytics.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
