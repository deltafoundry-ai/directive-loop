# {{PROJECT_NAME}}

Generated from the Epoch Framework blueprint.

## Quick Start
```bash
docker compose up -d --build
docker compose exec delta bash
pytest
```

## Overview

This project is a CLI-driven Python framework built on the Epoch Framework. It provides a modular architecture with separate core and orchestrator modules for intelligent agent operations and workflow management.

## Project Structure

- `modules/core/` - Core framework functionality (state management, persistence, LLM clients)
- `modules/orchestrator/` - Workflow orchestration and high-level management
- `blueprints/` - Project templates and personas for code generation
- `.ai/` - AI-specific artifacts, milestones, and documentation

## Getting Started

1. Set up environment variables in `.env` (copy from `.env.example`)
2. Build and start the Docker container: `docker compose up -d --build`
3. Run tests: `docker compose exec delta pytest`

## Development

The project uses Poetry for dependency management and is designed to run inside a Docker container. Changes to Python code require a container restart, while changes to `pyproject.toml` or `poetry.lock` require a rebuild.

See `CLAUDE.md` for detailed agent persona specifications and development protocols.
