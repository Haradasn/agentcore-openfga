#!/bin/bash
# Assemble build/ so that ../sam/template.yaml packages with its dependencies (no SAM CLI needed).
set -euo pipefail
cd "$(dirname "$0")/../.."
rm -rf build
mkdir -p build/src build/deploy
cp -R deploy/sam deploy/live-test build/deploy/
cp -R src/agentcore_openfga build/src/
find build -name __pycache__ -type d -prune -exec rm -rf {} +
uv pip install -q --target build/src --python-version 3.12 \
  --python-platform aarch64-manylinux2014 --only-binary :all: -r src/requirements.txt
du -sh build/src
