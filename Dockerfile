FROM node:22-alpine@sha256:4e5e4d771c83a7427bf92fa7706b43a3bb0e0374ff2583319a4af2e46e05e694 AS web-builder
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HOME=/opt/finlytics/huggingface \
    TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=1
WORKDIR /opt/finlytics

COPY requirements.txt .
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu 'torch>=2.4,<3' \
    && pip install --no-cache-dir -r requirements.txt
COPY finlytics/evidence/embeddings.py finlytics/evidence/embeddings.py
RUN python -c "from huggingface_hub import snapshot_download; from finlytics.evidence.embeddings import MODEL_NAME, MODEL_REVISION; snapshot_download(MODEL_NAME, revision=MODEL_REVISION, ignore_patterns=['*.onnx', '*.h5', '*.ot', '*.msgpack', '*.bin', 'onnx/*', 'openvino/*'])" \
    && mkdir /realm \
    && chown -R 1000:1000 /realm /opt/finlytics/huggingface \
    && chmod -R u+rwX /opt/finlytics/huggingface

COPY finlytics/ finlytics/
COPY --from=web-builder /web/dist/ frontend/dist/
COPY reporting/ reporting/
COPY migrations/ migrations/
COPY alembic.ini .
COPY scripts/generate_data.py scripts/
COPY deployment/ deployment/
COPY evaluation/retrieval.py evaluation/retrieval_cases.json evaluation/

ENV HF_HUB_OFFLINE=1
USER 1000:1000
CMD ["uvicorn", "finlytics.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
