# ProbePilot（智测领航）系统架构设计

```mermaid
flowchart LR
    EPRJ[".eprj3 工程文件"] --> PARSER["eda.parser (BoardIR + 调试拓扑)"]
    CLI["lceda-pro CLI (--ext-uuid eda)"] <--> EDACLIENT["eda.client (检测 / 原生选中定位)"]
    PARSER --> PLANNER["planner.testplan (安全上电与测点计划)"]
    PARSER --> BOM["bom.substitute (方案体检 + 硬约束平替)"]

    PLANNER --> UI["独立桌面软件 (高精度 PCB 坐标引导 + 虚拟 LED 动画)"]
    UT61E["UT61E+ USB-HID / Tektronix SCPI / Replay"] --> EVAL["hil.evaluator (防接反 / 短路 / 纹波判定)"]
    MCU["STM32 SWD / ESP32 UART / Replay"] --> UI
    EVAL --> UI
    UI --> DIAG["agent.diagnoser (确定性故障树 + 10+ 大模型厂商)"]
    DIAG --> UI
    DIAG --> EDACLIENT
```

## 关键架构原则

1. **防缩放漂移的轻量界面引导**：弃用易受画布缩放影响的屏幕像素透明贴层，改为「独立软件内高精度 PCB 坐标高亮视图 + 官方 `lceda-pro` CLI 原生选中定位」。
2. **硬件在环双后端保障可复现**：所有仪表与烧录口模块均提供 `live`（真机）与 `replay`（真实录制包离线回放）双模式，确保零外设环境也能 100% 跑通验证。
3. **统一紧凑 JSON 多模型协议**：`agent/providers.py` 零外部 SDK 依赖，统一封装 OpenAI 兼容、Gemini、Anthropic 与本地 Ollama 协议，并内置 1-shot JSON 自修复机制。
