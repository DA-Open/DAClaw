#!/bin/bash
# OfficeQA Pro -- smoke or full run with any OpenAI-compatible model.
#
#   bash environments/benchmarks/officeqa/run_eval.sh download --subset pro
#   bash environments/benchmarks/officeqa/run_eval.sh run --name smoke --model <model> --base-url <url> --limit 3
#   bash environments/benchmarks/officeqa/run_eval.sh summary --name smoke
#
# Model endpoint and key:
#   --model <name> --base-url <url>            (override default.yaml)
#   --api-key-env <ENV_NAME>                   (default OPENAI_API_KEY; read from env or ~/.daclaw/.env)
#
# Use --subset full for OfficeQA Full (246 questions). For Pro V2, download
# with --subset pro_v2 and point --questions-file / --corpus-dir at the files.

set -euo pipefail

cd "$(dirname "$0")/../../.."

export PYTHONUNBUFFERED=1
if [ -x "$PWD/venv/bin/python" ]; then
  PYTHON="$PWD/venv/bin/python"
else
  PYTHON="python3"
fi

exec "$PYTHON" -m environments.benchmarks.officeqa.bench "$@"
