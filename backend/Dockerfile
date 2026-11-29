# PathCite API for Railway (or any container host). Build from the REPO ROOT so the model weights are in the context:
#   docker build -f backend/Dockerfile .
# Config comes from environment variables (DATABASE_URL, OPEN_AI_KEY, OPEN_AI_VECTOR_KEY, JEV_KEY, CORS_ORIGINS);
# there is no .env in the image. Research use only, not a medical device.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# CPU-only torch first (no CUDA: ~1 GB image instead of several), then the rest.
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --index-url https://download.pytorch.org/whl/cpu torch torchvision \
 && pip install -r backend/requirements.txt

COPY model/resnet18_finetuned_v2.pt model/resnet18_finetuned_v2.pt
COPY backend/app backend/app
COPY backend/scripts backend/scripts

WORKDIR /app/backend

# The BM25 keyword index isn't in git: build it from the database at start (~10 s; skipped when current). If that
# fails, /check still works through the match_chunks fallback.
CMD ["sh", "-c", "python scripts/build_bm25_index.py --if-stale || echo 'BM25 index build failed: /check falls back to match_chunks'; exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
