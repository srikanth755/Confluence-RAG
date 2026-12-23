FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install dependencies first so this layer is cached until requirements change.
COPY requirements.txt .
# CPU-only torch first (much smaller than the default CUDA build). Remove this line on GPU hosts.
RUN pip install torch --index-url https://download.pytorch.org/whl/cpu \
    && pip install -r requirements.txt

# Bake the BGE models into the image so containers don't re-download ~4.5 GB on every start.
# Build with --build-arg PRELOAD_MODELS=false to skip and mount a volume at /models instead.
ARG PRELOAD_MODELS=true
ENV MODEL_CACHE_DIR=/models
# Create the non-root user and own the (empty) dirs BEFORE downloading, so no later
# `chown -R` has to rewrite the multi-GB model files into a duplicate layer.
RUN useradd --create-home appuser && mkdir -p /models /app && chown appuser /models /app
USER appuser
RUN if [ "$PRELOAD_MODELS" = "true" ]; then python -c "from huggingface_hub import snapshot_download as d; \
d('BAAI/bge-m3', cache_dir='/models', allow_patterns=['*.json','*.txt','*.model','pytorch_model.bin','sentencepiece*','tokenizer*']); \
d('BAAI/bge-reranker-v2-m3', cache_dir='/models', allow_patterns=['*.json','*.txt','*.model','model.safetensors','sentencepiece*','tokenizer*'])"; fi

COPY --chown=appuser app ./app
COPY --chown=appuser worker ./worker
COPY --chown=appuser scripts ./scripts
COPY --chown=appuser infra ./infra

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health/live', timeout=3)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
