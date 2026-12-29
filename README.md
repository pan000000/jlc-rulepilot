# BoardLint RulePilot — PCB 投板前规则检查（离线引擎）

#嘉立创EDA AI生态热身赛

解决的问题：投板前原理图与 PCB 不一致（位号重复、封装不一致、器件缺失、
悬空网络、缺立创编号等）靠人工逐项核对容易漏。本项目对工程快照 JSON
做离线规则检查，输出健康分与逐项修复建议；RulePilot 层提供三层配置、
批量修复计划与快照副本验证/回滚，修复只作用于快照副本、propose-only，
不写回真实工程。

真实状态（不夸大）：原生嘉立创 EDA DRC 尚未接通，报告中的 DRC 项来自
快照内字段；尚无真实工程闭环与演示视频，详见 [目标验收表](docs/目标验收表.md)。

## 安装

无需第三方依赖，Python 3.10+ 标准库即可。

## 运行测试（131 个，预期 OK，2 skipped）

```bash
PYTHONPATH=src:. python3 -m unittest discover -s tests
```

## 三个可运行案例

```bash
PYTHONPATH=src:. python3 -m boardlint.cli examples/case1-clean-stm32.json
# 预期：健康分 100/100，无错误
PYTHONPATH=src:. python3 -m boardlint.cli examples/case2-seeded-faults.json
# 预期：健康分 35/100，错误 5 · 警告 5（位号重复、封装不一致等）
PYTHONPATH=src:. python3 -m boardlint.cli examples/case3-power-and-drc.json
# 预期：报告电源与快照 DRC 相关问题（非原生 EDA DRC）
```

另有 `examples/case4-interface-and-dfm.json` 与 `board/` 下两个演示快照。

## 结构

- `src/boardlint/` — 规则引擎与 CLI（rules/report/cli/diff/mcp）
- `rulepilot.py` / `realboard.py` — 配置合并、修复计划、真实板静态检查
- `tests/` — 131 个单元测试（含反例回归）
- `examples/` — 4 个合成案例（合成数据，不代表真实检出率）
- [目标验收表](docs/目标验收表.md) — 对照赛事交付要求的目标验收表

## 限制

- 原生 EDA DRC 未接通，不宣称打板/制造验证；
- 修复为快照副本内 propose-only，不写回工程；
- 演示视频待真实 EDA 闭环后录制。
