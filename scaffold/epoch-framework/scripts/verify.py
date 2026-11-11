#!/usr/bin/env python3
"""Baseline integration harness for the epoch-framework scaffold."""
import subprocess
import sys


def check_docker_compose_config() -> bool:
    result = subprocess.run(
        ["docker", "compose", "config", "--quiet"],
        capture_output=True,
        timeout=10,
    )
    return result.returncode == 0


def check_python_version() -> bool:
    result = subprocess.run(
        ["python3", "--version"],
        capture_output=True,
        timeout=5,
    )
    return result.returncode == 0


def main() -> int:
    ok = True

    print("Checking docker compose config...", flush=True)
    if check_docker_compose_config():
        print("  PASS: docker compose config --quiet")
    else:
        print("  FAIL: docker compose config --quiet")
        ok = False

    print("Checking python3 version...", flush=True)
    if check_python_version():
        print("  PASS: python3 --version")
    else:
        print("  FAIL: python3 --version")
        ok = False

    if ok:
        print("All checks passed.")
        return 0
    else:
        print("Some checks failed.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
