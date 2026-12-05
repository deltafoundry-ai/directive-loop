FROM python:3.13-slim

# System dependencies: git, curl, procps (ps), Docker CLI
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    ca-certificates \
    gnupg \
    procps \
    && curl -fsSL https://download.docker.com/linux/debian/gpg | gpg --dearmor -o /usr/share/keyrings/docker-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/docker-archive-keyring.gpg] https://download.docker.com/linux/debian $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
       > /etc/apt/sources.list.d/docker.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends docker-ce-cli docker-compose-plugin \
    && rm -rf /var/lib/apt/lists/*

# Install Poetry
RUN pip install --no-cache-dir poetry==2.5.1

WORKDIR /app

# Install Python dependencies from core module
COPY modules/core/pyproject.toml modules/core/poetry.lock* ./modules/core/
WORKDIR /app/modules/core
RUN poetry config virtualenvs.create false \
    && poetry install --no-interaction --no-ansi --no-root

WORKDIR /app

# Install Python dependencies from orchestrator module
COPY modules/orchestrator/pyproject.toml modules/orchestrator/poetry.lock* ./modules/orchestrator/
WORKDIR /app/modules/orchestrator
RUN poetry config virtualenvs.create false \
    && poetry install --no-interaction --no-ansi --no-root

WORKDIR /app

# Copy application source
COPY modules/ ./modules/
COPY pytest.ini ./pytest.ini

# Environment
ENV PYTHONPATH=/app/modules/core/src:/app/modules/orchestrator/src:/app/modules/orchestrator
ENV DELTA_BLUEPRINTS_DIR=/app/blueprints
ENV PYTHONUNBUFFERED=1

CMD ["bash"]
