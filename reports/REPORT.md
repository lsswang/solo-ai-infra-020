# 老塔普查（solo-ai-infra-020）验收报告

- 开始：2026-12-10T10:14:52+08:00　结束：2026-12-10T10:14:56+08:00
- 环境：Python 3.11.2，Linux-6.8.0-100-generic-aarch64-with-glibc2.36，CPU 8
- 总体结论：**PASS ✅**

## 1. 试样规模

- 文件：`work/sample.json`，3,959,871 字节（UTF-8）
- 塔 10 座，塔层 160 个，构件 20,000 条
- 恰好 10240 B 的备注 4 条（分布在不同塔层），含 3/4 字节多字节字符、JSON 转义与形似花括号/嵌套名称的普通句子

## 2. 两种读法轮次（与独立完整文件参照逐字段、逐边界一致）

| 读法 | 分块数 | 总耗时(s) | 28s 门槛 | 首构件可见(s) | RSS 峰值(MiB) | 104MiB 门槛 | 构件/回执/塔 | 比对 |
|---|---:|---:|:---:|---:|---:|:---:|---|:---:|
| 1b | 3,959,871 | 0.733 | ✅ | 0.0028 | 18.6 | ✅ | 20000/160/10 | ✅ 0 差异 |
| random | 1,925 | 0.655 | ✅ | 0.0030 | 18.6 | ✅ | 20000/160/10 | ✅ 0 差异 |

> RSS 口径为 worker 进程 `/proc/self/status` VmHWM 与运行期 2 ms 采样 VmRSS 的最大值；`getrusage.ru_maxrss` 在 fork 派生场景会继承父进程高水位，仅作诊断（见 acceptance.json `rusageMaxrssBytes`）。

## 3. 断层恢复与身份防串塔

- 层中断切点：字节 1796478，位于 `T05/F09`（修订 1），层边界 `[1786841, 1821885)`
- 恢复按该层边界重读，**实读 35,044 字节**（整文件 3,959,871 字节的 0.88%）
- pass1 已预览该层 50 件；恢复重读闭合 125 件，复合键去重抑制重复 50，新增 75；恢复后该层 125 件，回执 `T05/F09/r1` 计数 125，检查 全部通过 ✅
- 塔边界恢复：重读 `T02` 塔单元 391,201 B、2000 构件，归属与参照一致=True，跨塔泄漏=False
- 全切点枚举（0..len 的两块切分、多字节/转义敏感切点、1 B 与多种随机分块）由 `pytest tests/` 覆盖，见 `reports/pytest.log`。

## 4. 检修操作台同一请求办理

- 请求 `REQ-20261210-001` 内登记回执：TA/F1/r1, TA/F2/r1, TB/F1/r1（完整保留）
- 更正 `TA/F1/W09 → TB/F1/W09` 后：TA/F1 当日档期 = **withdrawn**，新发单被拒：TA/F1 2026-12-10 不可发单：当日档期已撤（构件 W09 真实归属更正至 TB/F1，当日记录待复核）
- 同日 `TB/F1` 档期开放=True，`TA/F2` 档期开放=True，均成功发单：WO-0003, WO-0004
- 当前可办理记录：TA/F1 = ['W01', 'W02', 'W03', 'W04', 'W05', 'W06', 'W07', 'W08']；TB/F1 = ['W01', 'W02', 'W03', 'W04', 'W05', 'W06', 'W07', 'W08', 'W09']
- 更正前签出的 `WO-0001`（TA/F1 修订 1）仍可按塔层+版本查到，快照 9 件且仍含 TA 归属 W09=True

## 5. 检查清单

| 检查 | 结果 | 细节 |
|---|:---:|---|
| sample_scale | ✅ | `{"bytes": 3959871, "towerCount": 10, "towerFloorCount": 160, "componentCount": 20000, "seed": 20261210, "longNoteLocations": [[0, 0, 0], [2, 7, 60], [4, 8, 50], [9, 15, 124]], "des` |
| reference_scale | ✅ | `{"towers": 10, "floors": 160, "components": 20000}` |
| 1b_matches_reference | ✅ | `{"eventCount": 20000, "errorCount": 0, "errors": []}` |
| 1b_counts | ✅ | `{"components": 20000, "receipts": 160, "towers": 10}` |
| 1b_time_under_28s | ✅ | `{"elapsedSeconds": 0.733325, "limitSeconds": 28.0}` |
| 1b_rss_under_104MiB | ✅ | `{"rssPeakBytes": 19456000, "rssPeakMiB": 18.55, "limitBytes": 109051904, "observedRssPeakBytes": 19456000, "vmHwmBytes": 19005440}` |
| 1b_first_component_metric | ✅ | `{"firstComponentVisibleSeconds": 0.00281}` |
| random_matches_reference | ✅ | `{"eventCount": 20000, "errorCount": 0, "errors": []}` |
| random_counts | ✅ | `{"components": 20000, "receipts": 160, "towers": 10}` |
| random_time_under_28s | ✅ | `{"elapsedSeconds": 0.654637, "limitSeconds": 28.0}` |
| random_rss_under_104MiB | ✅ | `{"rssPeakBytes": 19509248, "rssPeakMiB": 18.61, "limitBytes": 109051904, "observedRssPeakBytes": 19509248, "vmHwmBytes": 19005440}` |
| random_first_component_metric | ✅ | `{"firstComponentVisibleSeconds": 0.002979}` |
| floor_recovery_ok | ✅ | `[]` |
| floor_recovery_dedup | ✅ | `{"duplicates": 50, "new": 75, "final": 125}` |
| floor_recovery_bytes_boundary_local | ✅ | `{"recoveryBytesRead": 35044, "floorSpan": [1786841, 1821885], "wholeFileBytes": 3959871}` |
| tower_boundary_recovery_no_misconnect | ✅ | `{"towerId": "T02", "bytesRead": 391201, "componentCount": 2000, "errors": []}` |
| console_narrative | ✅ | `{"requestId": "REQ-20261210-001", "receiptsRetained": ["TA/F1/r1", "TA/F2/r1", "TB/F1/r1"], "initialOrders": ["WO-0001", "WO-0002"], "correction": {"seq": 1, "request_id": "REQ-202` |

## 6. 复现命令

```bash
python3 -m pytest tests/ -q          # 切点枚举/截断/恢复/操作台/规模门槛
python3 -m laota_survey.acceptance   # 端到端两轮性能、内存与报告
bash scripts/run_checks.sh            # 以上两者并保存 reports/pytest.log
```