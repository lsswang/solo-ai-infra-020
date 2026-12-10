# 老塔普查 · 流式 JSON 结构观测与检修操作台（solo-ai-infra-020）

字节级增量 JSON 解析 + 稳定复合身份 + 边界恢复 + 层回执 + 检修工单操作台的
完整 Python 实现与可复现验收。纯标准库（Python 3.11），测试用 pytest。

**设计要点**：不同塔复用相同层名与窗框编号，因此身份不是数组下标，而是
`(towerId)` → `(towerId, floorId)` → `(towerId, floorId, componentId)`
三级复合键；解析器用显式嵌套栈按 JSON 路径推断塔/层/构件角色，并记录每个值的
UTF-8 字节边界 `[start, end)`。任意字节切点（含多字节字符、`\uXXXX` 转义、
容器内部）下的 1 B / 随机分块结果，都与独立递归下降参照（并与 `json.loads`
交叉校验）逐字段、逐边界一致。

## 一键核验

```bash
bash scripts/run_checks.sh
```

该脚本依次运行：

1. `python3 -m pytest tests/ -q` —— 27 个用例：全切点枚举、多字节/转义敏感
   切点、截断报错、空数据、预览时机、层/塔边界恢复去重、同名层防串塔、操作台
   归属更正剧情、160 塔层/2 万构件规模下的 28 s 与 104 MiB 门槛；日志写入
   `reports/pytest.log`。
2. `python3 -m laota_survey.acceptance` —— 重新生成试样并以子进程跑 1 B 与
   随机两种读法、独立参照比对、层中断恢复、操作台剧情，产出：
   - `reports/acceptance.json`（全部指标与 17 项检查）
   - `reports/REPORT.md`（人类可读报告）
   - `reports/console_demo.json`（操作台剧情 transcript）
   - `work/`（试样、参照、各轮 JSONL 事件与指标）

## 最近一次实测（本容器，1 CPU 配额 / Python 3.11.2）

| 轮次 | 耗时 | 首构件可见 | 峰值常驻集 | 比对 |
|---|---:|---:|---:|---|
| 1 B/块（3,959,871 次喂入） | ~0.71 s（门槛 28 s） | ~0.009 s | ~18.6 MiB（门槛 104 MiB） | 20000 构件 / 160 回执 / 10 塔，0 差异 |
| 随机长度块（1,925 块，种子固定） | ~0.65 s | ~0.004 s | ~18.6 MiB | 同上，0 差异 |

层中断恢复（T05/F09，切点在 W051 内）：按层边界 `[1786841, 1821885)` 恢复，
**实读 35,044 B**（整文件 3,959,871 B 的 0.88%），抑制 50 份已预览重复、
补 75 件，恢复后 125 件且唯一回执 `T05/F09/r1`。

> RSS 以 worker 自身 `/proc/self/status` VmHWM + 2 ms VmRSS 采样为准；
> `getrusage.ru_maxrss` 在重父进程 fork 派生场景会继承父进程高水位（假高值），
> 代码中仅作诊断。

## 模块入口

```bash
python3 -m laota_survey.cli generate                 # 生成 work/sample.json
python3 -m laota_survey.cli reference                # 独立参照 work/reference.json
python3 -m laota_survey.bench_worker --mode 1b ...   # 1 B 读法轮次
python3 -m laota_survey.bench_worker --mode random ..# 随机长读法轮次
python3 -m laota_survey.cli recovery                 # 层中断/塔边界恢复演练
python3 -m laota_survey.cli console-demo             # 操作台更正/档期/工单剧情
python3 -m laota_survey.cli verify-rounds ...        # 单轮产物比对
```

## 文档

- [`SPEC.md`](SPEC.md) —— 合法身份、嵌套关系、开始/结束字节定义、分块/截断/
  切点协议、恢复协议、操作台语义、性能内存口径与**需求→测试映射表**。
- [`reports/REPORT.md`](reports/REPORT.md) —— 最近一次端到端验收报告（运行后生成）。

## 目录

```
laota_survey/   实现（model/parser/reference/fixtures/ingest/recovery/console/
                compare/bench_worker/acceptance/cli）
tests/          pytest 套件（27 用例）
scripts/        run_checks.sh
reports/        验收报告与控制台演示输出
work/           生成的试样、参照、事件 JSONL、指标（可随时重新生成）
```
