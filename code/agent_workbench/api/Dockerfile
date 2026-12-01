FROM python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
WORKDIR /app/code
COPY agent_workbench/api/requirements*.txt agent_workbench/api/
RUN --mount=type=cache,target=/root/.cache/pip python -m pip install -r agent_workbench/api/requirements-product.txt && python -m pip check
COPY agent_workbench/api/ agent_workbench/api/
COPY agent_workbench/evaluation/ agent_workbench/evaluation/
COPY stage6/engineering_docs_rag/ stage6/engineering_docs_rag/
COPY stage8/incident_change_review_agent/ stage8/incident_change_review_agent/
RUN useradd --create-home --uid 10001 workbench && install -d -o workbench -g workbench /var/lib/workbench
USER workbench
ENV WORKBENCH_STATE_DIR=/var/lib/workbench WORKBENCH_DATA_DIR=/var/lib/workbench
CMD ["python", "-m", "uvicorn", "main:app", "--app-dir", "agent_workbench/api", "--host", "0.0.0.0", "--port", "8765"]
