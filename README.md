# BoardLint RulePilot

#嘉立创EDA AI生态热身赛

PCB规则检查离线引擎：三层配置、批量修复计划、快照副本验证回滚。原生EDA DRC未接通，propose-only。

## 运行
python3 -m pytest tests/ -q
预期131 passed。

## 案例
tests/test_rulepilot.py, tests/test_realboard.py, examples/

## 限制
无真实EDA闭环，不宣称打板。
