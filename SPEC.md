# 老塔普查 · 流式结构观测处理规格（solo-ai-infra-020）

本文件是交付实现的**权威语义说明**。代码位于 `laota_survey/`，可执行核验见
`scripts/run_checks.sh`，实测结果见 `reports/REPORT.md` 与 `reports/acceptance.json`。

## 1. 背景与问题约束

测绘队仪器按层连续发送多座塔的结构观测 JSON；不同塔复用相同层名（`一层`…）与
相同窗框编号（`W001`…）。换班恢复时可能只补传“上一层末尾 + 新层开头”的重叠
片段。历史实现用数组下标/会话内序号复用身份，重开后曾把构件贴到另一座塔的同名
层。本实现以**稳定复合身份 + 严格嵌套栈 + 全局字节边界**解决该问题。

硬性验收口径：

- 本机处理 JSON，字节采用 **UTF-8**；
- 试样含 **10 座塔 / 160 个塔层 / 20,000 条构件**，备注可到 **10240 B** 仍合法；
- 分别按 **1 B/块** 与**随机长度块**两种读法执行，每轮 **≤ 28 s**；
- 读法进程运行期峰值常驻集 **≤ 109,051,904 B（104 MiB）**；
- 记录并报告：**第一条构件可见耗时**、**从层中断后恢复实读的字节数**。

## 2. 字节与编码约定

1. 输入是 UTF-8 字节流；JSON 结构字符均为 ASCII（`{ } [ ] : , " \` 与空白
   `0x20/0x09/0x0A/0x0D`）。
2. 字符串内的原始多字节序列（如中文 3 字节、emoji 4 字节）按字节原样累积，
   在字符串闭合时整体 UTF-8 解码；因此切点落在多字节序列中间不会破坏解析。
3. JSON 转义（`\" \\ \/ \b \f \n \r \t` 与 `\uXXXX`，含代理对）由词法状态机
   增量处理；切点落在转义序列或 `\u` 四位十六进制中间时状态跨块保持。
4. 所有偏移都是相对**完整逻辑文件**的全局字节偏移，0 起。分块方式与恢复时的
   `offset_base` 只改变喂入方式，不改变事件给出的边界数值。

## 3. 文档嵌套关系（严格路径）

```
root object
└── "towers" : array<Tower>
      Tower = {
        "towerId": string(必填, 根内全局唯一),
        "name"?: string,            # 塔名仅展示，不是身份
        "revision"?: int,
        "floors": array<Floor>
      }
      Floor = {
        "floorId": string(必填, 塔内唯一；允许跨塔重复),
        "name": string,             # 层名，允许跨塔重复；不是身份
        "revision": int(必填),      # 层修订号，回执/工单版本
        "date"?: string,
        "components": array<Component>
      }
      Component = {
        "componentId": string(必填, 层内唯一；允许跨塔层重复),
        "frame"?: string, "kind"?: string, "status"?: string,
        "note"?: string,            # 可含任意普通句子，包括形似括号/嵌套名的文本
        ...任意 JSON 标量字段...
      }
```

规则：

- 领域角色只由**嵌套路径**推断：根对象的 `towers` 数组元素是塔；塔的 `floors`
  数组元素是层；层的 `components` 数组元素是构件。解析器维护显式容器栈
  （`laota_survey/parser.py::_Frame`），字符串内部的 `{ } [ ]` 一律不进栈。
- 构件字段值为 JSON 标量；若出现嵌套对象/数组（如 `tags`、`flags`），解析器
  同样正确构建其值，但领域身份不依赖它们。
- 身份字段兼容少量别名（`tower_id/塔编号`、`floorId/层编号`、`componentId/窗框编号`
  等，见 `model.py` 的 `*_KEYS`）；规范试样使用 camelCase。
- 空集合合法：`"towers": []`、`"floors": []`、`"components": []`、空字符串备注
  都能正常解析；空层仍在正常关闭后产生计数为 0 的回执。

## 4. 合法身份定义

| 对象 | 合法身份（复合键） | 复用情况 |
|---|---|---|
| 塔 Tower | `towerId`（全局唯一稳定编号） | 塔名 `name` 可能相似/重复，不作身份 |
| 层 Floor | `(towerId, floorId)` | `floorId` 与层名 `name` 在不同塔间重复（本试样每塔都有 `F01/一层`…`F16/十六层`） |
| 构件 Component | `(towerId, floorId, componentId)` | `componentId`（窗框编号 `W001`…`W125`）在全部 160 个塔层复用 |
| 层回执/版本 | `(towerId, floorId, revision)` | 同一塔层每次正常关闭带修订号；回执幂等 |
| 工单版本 | `(towerId, floorId, floorRevision)`，另记 `attribution_version` | 更正归属只推进归属版本，不改历史回执的层修订号 |

**禁止**用数组下标、循环序号或“本次会话第几个”作为任何层级的身份。解析器给每个
容器一个栈帧与字节跨度，事件闭合时沿栈解析上级稳定编号；恢复重读边界单元时通过
`offset_base` + `unit` + `inherited` 恢复正确的上级身份上下文。

## 5. 开始与结束字节定义（半开区间 `[start, end)`）

对任意 JSON 值：

- `start`：该值**第一个有效词法字节**的全局偏移（跳过前导空白）。
- `end`：该值**最后一个有效词法字节之后**的第一个全局偏移（不含尾部空白）。

具体到领域边界（实现与独立参照 `reference.py` 的递归下降扫描采用同一定义，
并逐点比对）：

- 构件 `ComponentEvent.start/end`：构件对象开括号 `{` 的偏移 → 匹配闭括号 `}`
  之后的偏移；即 `data[start] == 0x7B`、`data[end-1] == 0x7D`。
- 层 `FloorClosed.start/end`：层对象 `{...}` 跨度；
  `components_array_start/end`：其 `components` 数组 `[...]` 跨度
  （`data[*_start] == 0x5B`、`data[*_end-1] == 0x5D`）。
- 塔 `TowerClosed.start/end`：塔对象跨度；`floors_array_start/end`：`floors`
  数组跨度。
- 字符串值边界为开引号到闭引号之后；数字/字面量为首个字符到末字符之后。

## 6. 流式可见性与回执时机

- **构件闭合即可预览**：解析器在构件对象的匹配 `}` 被完整消费的那个字节调用
  `on_component`，事件携带完整字段与 `[start,end)`。测试
  `test_preview_visible_exactly_at_component_close` 逐字节喂入并断言首次预览的
  喂入位置恰等于参照 `end`。
- **层正常关闭才产生回执**：层对象 `}` 闭合（其 `components` 数组已闭合、身份与
  `revision` 齐备）时 `on_floor`；`SurveyIngest.on_floor` 按
  `(towerId, floorId, revision)` 幂等生成 `Receipt`，含构件数、有序构件键清单与
  全部边界。层在中途截断时不产生回执，`finish()` 抛 `TruncatedJSONError`。
- 非法 JSON（不匹配括号、坏转义、坏数字等）抛 `JSONSyntaxError`，带全局字节偏移；
  缺身份/缺修订号抛 `SchemaError`。

## 7. 分块、切点枚举、空数据与截断

- `StreamingJSONParser.feed(bytes)` 接受任意块；`feed_byte(int)` 是 1 B 热路径。
  所有词法/容器状态跨块持久，任意切点等价于一次性解析。
- 验收测试：
  - `test_every_two_block_cut_on_compact_fixture`：对含全部陷阱构造的紧凑试样
    **枚举 0..len 的每一个两块切点**，全新解析器喂 `data[:k]+data[k:]`，构件/
    回执/塔与参照零差异；
  - `test_every_cut_inside_multibyte_and_escape_regions`：对 11 KB 对抗试样中
    每个多字节序列内部字节位置与每个转义/`\u` 内部位置做两块切分比对；
  - `test_chunk_modes_match_reference`：`full/1b/two/random(多种子)` 四种读法；
  - `test_zero_length_feeds_and_empty_data_are_noop`：空块（`b''`/`bytearray()`/
    `memoryview(b'')`）与空集合/空备注；
  - `test_truncated_prefixes_raise_truncated`：截断在多字节、转义、容器内部时
    明确报不完整，绝不产出错误构件。
- 大规模两轮（1 B 与固定种子随机长度，块 1..4096）在 `tests/test_scale_gates.py`
  与 `acceptance.py` 中以**子进程**执行，并与 `build_reference`（递归下降扫描 +
  `json.loads` 整树交叉校验）的产物逐字段、逐边界比对，要求 20000/160/10 全一致。

## 8. 断层恢复协议

### 8.1 断在层内部（主协议）

`recovery.recover_floor_interruption(data, ref, cut)`：

1. pass 1 以分块方式喂 `data[:cut]` 后**不 finish**，模拟中断；切点严格位于某层
   跨度 `[F.start, F.end)` 内；该层切点前闭合的构件已进入预览台账。
2. 用独立边界表定位层边界，锚定 `[F.start, F.end)`；启动带
   `offset_base=F.start`、`unit="floor"`、`inherited={tower_id,tower_name}` 的
   边界单元解析器，**只重读该层完整跨度** `data[F.start:F.end]`。
3. 两个 pass 共享同一个 `SurveyIngest`：构件以三级复合键去重，重读出的已预览
   构件计入 `duplicate_count` 但不产生第二份预览；切点之后的构件作为新件按
   文档顺序补入。
4. 层正常关闭后生成唯一回执（同键同修订幂等），回执计数/键序/边界与参照一致。
5. **恢复实读字节数** `recovery_bytes_read = F.end - F.start`（恢复 pass 实际
   从源读取的边界单元字节数）；报告同时给出 `whole_file_bytes` 作对照。

本仓库试样的指定演练（T05/F09，切点在第 51 件 W051 对象开头，该件带 10240 B
备注）实测：切点 1,796,478；层跨度 `[1,786,841, 1,821,885)`；**恢复实读
35,044 B（整文件 3,959,871 B 的 0.88%）**；pass1 已预览该层 50 件，恢复抑制
重复 50、新增 75，恢复后 125 件、回执 `T05/F09/r1` 计数 125。

### 8.2 断在塔边界 / 跨同名层

`recovery.recover_tower_boundary(...)` 对下一塔完整单元做 `unit="tower"`、带
`offset_base` 的边界恢复：塔自身的 `towerId` 由其成员解析，层与构件沿栈继承，
因此 T02（或对抗试样中的 TB）的“一层/F1/W01”不会被接到上一塔 TA 的同名层。
测试断言恢复集合与参照完全相等、`cross_tower_leak=False`，并直接比对两条
`(TA,F1,W01)` 与 `(TB,F1,W01)` 的备注内容和各自字节边界。

> 说明：连续流式解析本身不重置栈，任何边界处的任意分块都由第 7 节的切点枚举与
> 两轮大规模比对覆盖；边界单元恢复用于“重开/补传”场景，二者共用同一词法内核与
> 同一套复合身份。

## 9. 检修操作台语义（`console.py`）

一个 `MaintenanceRequest`（同一检修请求）串联以下办理，所有动作盖同一
`request_id` 并留痕：

1. **按层回执办理**：`register_receipt(Receipt)` 只追加；同 `(塔,层)` 同修订
   幂等，冲突修订报错。回执历史 `receipt_history` 永不被归属更正改写或删除。
2. **现场检修档期**：`ScheduleSlot` 键为 `(towerId, floorId, date)`，状态
   `open/withdrawn`。
3. **可办理判定与发单**：`issue_work_order` 要求该塔层有回执且当日档期 open；
   否则抛 `NotProcessable`。工单保存 `wo_id`、请求号、`(塔,层)`、
   `floor_revision`（签出时回执修订=版本）、`attribution_version`、签出时刻构件
   快照与时间。
4. **只改一条构件真实归属** `correct_attribution(old_key, new_tower, new_floor,
   reason, withdraw_date)`：
   - 当前权威视图把该构件快照从旧复合键迁移到新复合键；新旧塔层
     `attribution_version` 各 +1；
   - 受影响塔层的 `processable_components` 立即变化（旧层少一件、新层多一件）；
   - **只撤去原归属塔层在指定当日的档期**（剧情日期 `2026-12-10`），旧层当日
     新发单被拒；
   - 同日更正目标塔层与另一塔层（如 `TB/F1`、`TA/F2`）档期保持 open，仍可发单；
   - 目标塔层若已存在同复合键构件则拒绝迁移（不得合并两条观察）。
5. **历史工单可查**：`query_orders(tower_id, floor_id, version=...,
   attribution_version=...)` 按所属塔层与版本检索；更正前签出的工单快照保持
   更正前内容（仍含原归属 W09），可永久复查。

剧情夹具 `build_console_fixture` 与 `reports/console_demo.json` 完整演示
`TA/F1/W09 → TB/F1/W09`，断言见 `tests/test_console.py`。

## 10. 性能与内存测量口径

- 每轮耗时在 worker 子进程内用 `time.perf_counter` 测量（读文件 + 喂入解析 +
  落盘关闭），阈值 28 s；本环境实测两轮均约 **0.65–0.75 s**。
- 第一条构件可见耗时：写出器在收到首个 `ComponentEvent` 时相对喂入起点计时
  （首个构件恰为带 10240 B 备注的 T01/F01/W001，已包含长字符串解析）。
- 常驻集：worker 以守护线程每 2 ms 采样 `/proc/self/status` 的 `VmRSS`，并在
  结束时读取 `VmHWM`；门槛取二者最大值与 `109,051,904` 比较，实测约
  **18.6 MiB**。
  - 注意：`resource.getrusage(RUSAGE_SELF).ru_maxrss` 在“重父进程 fork 派生
    worker”时会继承父进程高水位（本环境复现到 210–252 MiB 的假值，而子进程
    `/proc` VmHWM 仅 ~19 MiB），故仅作诊断字段 `rusageMaxrssBytes`，不作门槛。
- 流式写出器 `StreamingRoundWriter` 直接把事件写 JSONL，只保留 160 个塔层计数，
  不在解析器/写出器中留存两万构件；完整参照在独立进程/独立步骤构建。

## 11. 代码布局与验证映射

```
laota_survey/
  model.py          # 身份键、事件/回执数据类、异常、字段别名、字节定义注释
  parser.py         # 字节级增量 JSON 状态机（任意切点、UTF-8/转义、容器栈、领域事件）
  reference.py      # 独立递归下降参照（字节跨度 + 标量解码），与 json.loads 交叉校验
  fixtures.py       # 160 塔层/2 万构件/10240B 备注/对抗文本/操作台剧情生成
  ingest.py         # SurveyIngest 复合键去重 + 幂等回执；StreamingRoundWriter 低内存落盘
  recovery.py       # 层边界恢复、去重、实读字节统计；塔边界恢复
  console.py        # 回执台账、档期簿、工单、归属更正、版本查询、同一请求会话
  compare.py        # 流式产物 vs 参照的字段/边界比对
  bench_worker.py   # 1B/随机轮次子进程入口（耗时、首构件、RSS 采样）
  acceptance.py     # 端到端编排、硬门槛、reports/acceptance.json + REPORT.md
  cli.py            # generate/reference/recovery/console-demo/verify-rounds
tests/              # 27 个 pytest 用例（切点枚举、截断、恢复、操作台、规模门槛）
scripts/run_checks.sh
```

| 任务要求 | 对应验证 |
|---|---|
| 说明合法身份/嵌套/字节定义 | 本文件 §2–§5；`model.py` 模块文档 |
| 插入空数据 | `test_zero_length_feeds_and_empty_data_are_noop`、`test_empty_collections_produce_receipts` |
| 截断多字节或转义 | `test_truncated_prefixes_raise_truncated`、敏感切点枚举 |
| 枚举两块切点 | `test_every_two_block_cut_on_compact_fixture`（全切点）、`test_every_cut_inside_multibyte_and_escape_regions` |
| 1 B 与乱长分块一致 | `test_chunk_modes_match_reference`、`test_scale_gates`、`acceptance` 两轮 0 差异 |
| 构件闭合可预览 / 层关闭出回执并按塔层修订复查 | `test_preview_visible_exactly_at_component_close`、`test_parser_cuts` 全量比对 |
| 层内中断按层边界恢复、不重复 | `test_floor_recovery_*`、`test_big_sample_floor_recovery_metrics_and_no_duplicates` |
| 塔边界不误接同名层 | `test_tower_boundary_recovery_never_misconnects_same_named_floor`、`test_continuous_1b_parse_attributes_same_named_floors_correctly` |
| 附件文字形似括号/嵌套名 | `CUT_DOC`/`TRAP_SENTENCES` 全部比对通过 |
| 操作台同一请求办理 | `tests/test_console.py` 5 个用例 + `reports/console_demo.json` |
| 160 塔层/2 万构件/10240 B | `tests/test_scale_gates.py`、acceptance 检查 |
| 28 s / 104 MiB | `test_round_matches_reference_and_meets_resource_gates`、acceptance 17 项检查 |
| 首构件耗时 / 恢复实读字节 | `reports/acceptance.json`（`rounds.*.firstComponentVisibleSeconds`、`recovery.floorRecovery.recovery_bytes_read`） |

## 12. 运行方式

```bash
cd /workspace
python3 -m pytest tests/ -q          # 27 个用例，约 8 s
python3 -m laota_survey.acceptance    # 重新生成试样并跑全部轮次/恢复/操作台，约 4 s
bash scripts/run_checks.sh           # 两者串联，日志存 reports/pytest.log
```

仅看命令行：

```bash
python3 -m laota_survey.cli generate --out work/sample.json
python3 -m laota_survey.cli reference --input work/sample.json --out work/reference.json
python3 -m laota_survey.bench_worker --input work/sample.json --mode 1b \
  --out-components work/events_1b.jsonl --out-receipts work/receipts_1b.jsonl \
  --out-towers work/towers_1b.jsonl --metrics work/metrics_1b.json
python3 -m laota_survey.bench_worker --input work/sample.json --mode random \
  --out-components work/events_random.jsonl --out-receipts work/receipts_random.jsonl \
  --out-towers work/towers_random.jsonl --metrics work/metrics_random.json
python3 -m laota_survey.cli recovery
python3 -m laota_survey.cli console-demo
```

仅依赖 Python 3.11 标准库（pytest 仅测试需要）。
