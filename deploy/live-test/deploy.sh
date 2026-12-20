#!/bin/bash
# Build, package and deploy the live-test stack. Usage: AWS_PROFILE=sandbox deploy.sh <artifact-bucket>
set -euo pipefail
cd "$(dirname "$0")/../.."
bucket=$1 stack=agentcore-openfga-live
deploy/live-test/build.sh
aws cloudformation package --template-file build/deploy/live-test/template.yaml \
  --s3-bucket "$bucket" --output-template-file build/packaged.yaml >/dev/null
rules=$(python3 -c 'import json; print(json.dumps(json.load(open("examples/rules.json")), separators=(",", ":")))')
aws cloudformation deploy --stack-name "$stack" --template-file build/packaged.yaml --s3-bucket "$bucket" \
  --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND --no-fail-on-empty-changeset \
  --tags project="$stack" --parameter-overrides "FgaRules=$rules"
