# Image of the water-level agent service (api.py) for Cloud Run.
# Build context is agent/ (gcloud run deploy --source agent).
# No keys here: Cloud Run passes them as secrets when the container starts.
FROM python:3.12-slim

RUN useradd --create-home --uid 10001 app
WORKDIR /app

# Libraries: the exact versions from constraints.txt. pytest is not needed here.
COPY requirements.txt constraints.txt ./
RUN sed '/^pytest/d' requirements.txt > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt -c constraints.txt \
    && rm /tmp/requirements.txt

# Embedding model (~450 MB): downloaded now, so a cold start does not fetch it.
# As user "app", because it is stored in that user's ~/.cache/fastembed.
COPY config.py knowledge.py ./
USER app
RUN python -c "import knowledge; knowledge._embed(['warm up'], 'query')" \
    && rm -rf /home/app/.cache/huggingface

# From here on: never download from Hugging Face.
ENV HF_HUB_OFFLINE=1 PYTHONUNBUFFERED=1

# Code is owned by root, so the service (user "app") cannot change it.
COPY api.py run.py agent.py backend.py config.py guards.py knowledge.py \
     mcp_client.py water_mcp.py tracing.py ./
COPY knowledge_base ./knowledge_base
COPY static ./static

# api.py listens on PORT (Cloud Run sets it, default 8080).
CMD ["python", "api.py"]
