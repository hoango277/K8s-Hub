# K8s-Hub backend image (FastAPI + LangGraph). Built by Jenkins with kaniko,
# deployed by Argo CD from the Helm chart in hoango277/K8s-Hub-Gitops.
#
#   docker build -t k8s-hub-backend backend/
#
# Python 3.14 because that is where the test suite runs (dev venv and the CI
# stage); dependencies come from requirements.txt pinned by requirements.lock —
# see the header of that file for why the lock exists.

FROM python:3.14-slim AS deps
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY requirements.txt requirements.lock ./
# A venv so the runtime stage copies one directory, without pip's caches or
# build leftovers. All dependencies ship manylinux wheels: no compiler needed.
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install -r requirements.txt -c requirements.lock

FROM python:3.14-slim
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1
# Fixed numeric uid so the pod's runAsNonRoot check can verify it.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin app
WORKDIR /app
COPY --from=deps /opt/venv /opt/venv
COPY alembic.ini ./
COPY migrations ./migrations
# The built-in skills are read from disk at startup (app/modules/skills/store.py
# looks for <repo>/backend/skills) — without this folder the Skills page is empty.
COPY skills ./skills
COPY app ./app

USER 10001
EXPOSE 8000
# One worker on purpose: RCA runs in-process and the RCA scanner, skill store
# and SSE streams keep state in memory (see charts/k8s-hub/values.yaml in K8s-Hub-Gitops).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
