# ProbePilot（智测领航）

> **面向嘉立创EDA 的独立桌面 AI 硬件调试与实物联调副驾**  
> 打通 **「`.eprj3` 工程解析 — 测试点高亮引导 — 万用表/示波器与 MCU 烧录口实时联动 — 预期动画比对排障 — 硬约束 BOM 缺货平替」** 的端到端调试闭环。
>
> `#嘉立创EDA AI生态热身赛` `#嘉立创EDA CLI API AI硬件开发工具生态热身赛`

---

## 1. 项目定位与解决痛点

电子爱好者与硬件工程师拿到立创开源工程或新打样回来的 PCB 后，最容易卡在**“上电调试无从下手”**阶段：
* 不知道先测哪几个测试点、预期电压/纹波是多少；
* 实测电压反了、偏低或对地短路时，不知如何顺着网表排查根因；
* 单片机点灯等基础联调反复折腾引脚定义，实物不亮时难判断是焊反、虚焊还是固件问题；
* BOM 器件缺货或遇到扩展库换料费时，难找满足 **Pin-to-Pin 封装、耐压、电流、现货** 硬约束的安全平替。

**ProbePilot（智测领航）** 以**独立可运行桌面软件 + CLI/Agent Skill**双形态交付，真实解析 `.eprj3` 工程并桥接官方 `lceda-pro` CLI API，配合真机万用表/示波器、MCU 烧录口与多模型 AI 大脑，把“纸面原理图”直接连到“实验台表笔”。

---

## 2. 四大核心功能

1. **AI 工程解析与高精度测试点高亮引导**：
   * 零依赖真实解析 `.eprj3` / `.esch2` / `.epcb2` 工程，自动提取电源树、LDO/Buck 稳压器、STM32/ESP32 MCU 调试引脚及 LED 驱动链（含限流电阻与有效电平极性）。
   * 自动生成**先断电冷测防短路 → 再上电测电压 → 示波器查纹波 → 烧录口控灯**的安全调试计划。
   * 采用**独立桌面软件内高精度 SVG PCB 坐标引导视图（防画布缩放漂移）+ 官方 `lceda-pro` CLI 原生选中定位联动**，免装插件即可清晰指示红/黑表笔落点。
2. **仪器与板卡实时联动（真机 + 离线 Replay 双模式）**：
   * **万用表真机直连**：纯 Python Windows USB-HID 驱动适配优利德 **UT61E+**（零三方 C 库依赖），实时解码 DCV/OHM/CONT 读数并自动触发**防接反告警、对地短路拦截、过压/欠压判定**。
   * **示波器 SCPI 适配**：支持 **Tektronix** 等标准 SCPI 示波器读取纹波 `Vpp` 与均值。
   * **MCU 烧录口控灯**：自动按 `.eprj3` 网表识别 STM32 (`PC13` 等 via SWD) / ESP32 (`GPIO2` 等 via UART/USB-JTAG) 对应 LED 引脚并下发 1Hz 闪烁指令。
   * **无硬件 100% 复现**：内置完整 Replay 真实采集数据包，评委与普通用户无需任何外设即可一键复现全部正常与异常闭环。
3. **预期动画与实物表现比对排障**：
   * 软件渲染与下发指令严格同频的虚拟 LED 动画；当实物表现不一致（常灭/常亮/频率异常）时，点击反馈即触发 AI 顺着真实网表生成逐点万用表排查清单，并在 PCB 视图标红闪烁可疑器件。
4. **方案验证与硬约束 BOM 缺货平替**：
   * 自动校验电容耐压降额（≥1.5x）、LED 限流电阻估算电流、LDO 压差裕量及立创基础库/扩展库提示；
   * 基于硬约束（封装 Pin-to-Pin、输出电压、耐压与电流裕量、现货库存）输出可落地的平替料号对比表。

---

## 3. 快速上手（双击即用 / 命令行复现）

### 方式 A：直接双击启动独立桌面软件（Windows 推荐）
```bat
start_probepilot.bat
```
或运行：
```bash
set PYTHONPATH=src
python -m probepilot app --port 8765
```
启动后会自动弹出独立桌面工作台窗口，内置 **STM32 点灯板 / ESP32 点灯板 / LDO 电源板** 三个完整 `.eprj3` 工程，点击顶部按钮即可体验全流程，也可点击「📁 打开本地 `.eprj3`」加载你自己的嘉立创 EDA 工程。

### 方式 B：命令行一键复现 3 大工程（无需任何硬件）
```bash
set PYTHONPATH=src

# 0. 检查嘉立创EDA CLI、UT61E+、SCPI、SWD/串口及多模型配置
python -m probepilot doctor

# 1. 工程 1：STM32 点灯与供电调试板（解析网表 -> 生成测试计划 -> LED 焊反常灭排障）
python -m probepilot plan cases/case01_stm32_blink
python -m probepilot mcu --family stm32 --pin PC13 --mode blink --hz 1
python -m probepilot diagnose cases/case01_stm32_blink --symptom led_always_off

# 2. 工程 2：ESP32 点灯与串口联调板（串口控灯 + 方案体检 + 硬约束缺货平替）
python -m probepilot plan cases/case02_esp32_blink
python -m probepilot mcu --family esp32 --pin GPIO2 --mode blink --hz 1
python -m probepilot bom --project cases/case02_esp32_blink --substitute ME6211C33M5G-N

# 3. 工程 3：无 MCU 的 LDO 电源板（Replay 正常 / 表笔防接反告警 / 纹波超标验证）
python -m probepilot plan cases/case03_ldo_power
python -m probepilot hil cases/case03_ldo_power --mode replay --fixture cases/case03_ldo_power/replay_normal.json --step STEP_03
python -m probepilot hil cases/case03_ldo_power --mode replay --fixture cases/case03_ldo_power/replay_reverse_polarity.json --step STEP_03

# 4. 运行完整单元测试
python -m unittest discover -s tests -v
```

---

## 4. 可选安装：嘉立创EDA专业版官方 `.eext` 双向联动插件（强烈推荐）

除了零安装的 `lceda-pro` CLI 联动外，本项目还提供可直接导入嘉立创EDA专业版的轻量扩展包 `extension/dist/probepilot-bridge.eext`，安装后获得：
* **毫秒级 2D/3D 双向联动**：在 ProbePilot 点步骤立即驱动 EDA 2D 焊盘红青双圈高亮或 3D 视角飞抵；在 EDA 画布上点击任意器件，ProbePilot 桌面端的红黑动画表笔同步飞抵该焊盘。
* **EDA 内置实时表笔与万用表浮窗**：无需切出嘉立创EDA，直接在 2D/3D 界面内悬浮查看红黑表笔动画落点与 UT61E+ 实时读数。

**3 步安装方法：**
1. 打开嘉立创EDA专业版 → 顶部菜单 **「高级」→「扩展管理器」** → 点击 **「导入扩展」**，选择本仓库的 `extension/dist/probepilot-bridge.eext`。
2. 在扩展管理器中找到 **「ProbePilot 智测领航」**，勾选开启 **「外部交互权限」**（用于连接本机 `127.0.0.1:8765`）。
3. 顶部菜单栏将出现 **「ProbePilot 智测领航」**，点击 **「🔴 打开实时表笔联调浮窗」** 或 **「⚡ 开启 / 关闭双向实时联动」** 即可体验！

如需自行重新打包 `.eext`：
```bash
python extension/probepilot-bridge/build_eext.py
```

---

## 5. 多模型兼容支持（计划覆盖 10+ 全球厂商）

ProbePilot 内置零外部 SDK 依赖的统一多模型适配层（`src/probepilot/agent/providers.py`），支持同一版本代码在同一 Replay 套件上横向实测以下厂商：
* DeepSeek (`DEEPSEEK_API_KEY`)
* 通义千问 Qwen (`DASHSCOPE_API_KEY`)
* 智谱 GLM (`ZHIPU_API_KEY`)
* 月之暗面 Kimi (`MOONSHOT_API_KEY`)
* 豆包 Doubao (`ARK_API_KEY`)
* MiniMax (`MINIMAX_API_KEY`)
* 腾讯混元 (`HUNYUAN_API_KEY`)
* Google Gemini (`GEMINI_API_KEY`)
* Anthropic Claude (`ANTHROPIC_API_KEY`)
* OpenAI (`OPENAI_API_KEY`)
* 本地 Ollama 开源模型（Meta Llama / Mistral / Microsoft Phi）

运行多模型横评：
```bash
python -m probepilot bench --vendors offline,deepseek,qwen,glm --cases cases --out benchmarks
```

---

## 6. 文档导航

* [量化验收标准与自检表 (docs/ACCEPTANCE.md)](docs/ACCEPTANCE.md)
* [系统架构与数据契约 (docs/ARCHITECTURE.md)](docs/ARCHITECTURE.md)
* [Agent Skill 使用规范 (skills/probepilot/SKILL.md)](skills/probepilot/SKILL.md)

## License

MIT License
