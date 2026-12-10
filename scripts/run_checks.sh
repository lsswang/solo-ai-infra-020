#!/usr/bin/env bash
# 老塔普查（solo-ai-infra-020）一键核验：单元/切点/恢复/操作台/规模门槛 + 端到端验收报告。
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-python3}"
mkdir -p work reports

echo "============================================================"
echo " [1/2] pytest：切点枚举 / 截断 / 恢复 / 操作台 / 规模门槛"
echo "============================================================"
"$PYTHON" -m pytest tests/ -q 2>&1 | tee reports/pytest.log

echo "============================================================"
echo " [2/2] acceptance：160 塔层 / 2 万构件，1B 与随机两种读法"
echo "============================================================"
"$PYTHON" -m laota_survey.acceptance

echo "全部检查完成。报告：reports/REPORT.md / reports/acceptance.json"
