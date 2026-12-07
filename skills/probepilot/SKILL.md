---
name: probepilot
description: ProbePilot（智测领航）— 面向嘉立创EDA 的 AI 硬件调试、仪表联调、MCU 点灯排障与硬约束 BOM 平替技能。
---

# ProbePilot Agent Skill

当用户需要调试嘉立创EDA `.eprj3` 工程、规划上电测试点、读取万用表/示波器数据进行防接反与异常排查、通过烧录口控制 STM32/ESP32 点灯、或查询 BOM 缺货硬约束平替时，按以下工作流调用 `probepilot`：

1. **环境检查**：运行 `python -m probepilot doctor` 检查 `lceda-pro` CLI、UT61E+ 万用表、SCPI 示波器及串口/SWD 状态。
2. **解析工程与生成测试计划**：运行 `python -m probepilot plan <project.eprj3>`，输出先断电冷测、再上电测压、再测纹波与控灯的分步计划及红/黑表笔坐标。
3. **仪表实测或 Replay 核对**：运行 `python -m probepilot hil <project.eprj3> --mode live|replay [--fixture <file>] --step <STEP_ID>`，自动判定通过、表笔防接反、对地短路或纹波超标。
4. **MCU 点灯与异常排障**：运行 `python -m probepilot mcu --family stm32|esp32 --pin <PIN> --mode blink`，若实物不一致则调用 `python -m probepilot diagnose <project.eprj3> --symptom <led_always_off|reverse_polarity|short_circuit|ripple_excessive>` 生成逐点万用表排查流。
5. **方案验证与缺货平替**：运行 `python -m probepilot bom --project <project.eprj3> --substitute <MPN>` 校验设计余量并输出严格满足 Pin-to-Pin/耐压/电流/现货约束的替代料号。
