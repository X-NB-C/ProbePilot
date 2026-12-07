"""Unified CLI entrypoint for ProbePilot (`probepilot`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from probepilot import __version__
from probepilot.agent.diagnoser import diagnose_hardware_issue
from probepilot.agent.providers import list_supported_vendors
from probepilot.benchmark.runner import run_vendor_benchmark
from probepilot.bom.substitute import find_hard_constraint_substitutes, verify_board_design_and_bom
from probepilot.desktop.launcher import launch_desktop_app
from probepilot.eda.client import EasyEdaCliClient, detect_lceda_cli
from probepilot.eda.parser import parse_eprj3
from probepilot.hil.evaluator import evaluate_dmm_reading, evaluate_scope_metrics
from probepilot.hil.replay import load_replay_fixture
from probepilot.hil.scpi_scope import list_scpi_scopes
from probepilot.hil.ut61eplus import Ut61ePlusDevice, find_ut61e_hid_paths
from probepilot.mcu.controller import control_mcu_led, scan_mcu_interfaces
from probepilot.planner.testplan import generate_debug_plan


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="probepilot",
        description="ProbePilot（智测领航）— 面向嘉立创EDA 的独立桌面 AI 硬件调试与实物联调副驾",
    )
    p.add_argument("--version", action="version", version=f"probepilot {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    # 1. doctor
    sub.add_parser("doctor", help="检查嘉立创EDA CLI、UT61E+ 万用表、SCPI 示波器、SWD/串口及多模型环境")

    # 2. inspect & plan
    p_plan = sub.add_parser("plan", help="解析 `.eprj3` 工程并生成分步安全调试与测试点坐标计划")
    p_plan.add_argument("project", help="`.eprj3` 文件或工程目录路径")

    # 3. hil
    p_hil = sub.add_parser("hil", help="读取 UT61E+ 万用表或加载 Replay 数据包并与工程测试计划比对")
    p_hil.add_argument("project", help="`.eprj3` 工程路径")
    p_hil.add_argument("--mode", choices=["live", "replay"], default="replay")
    p_hil.add_argument("--fixture", help="Replay JSON 数据包路径")
    p_hil.add_argument("--step", default="STEP_02", help="目标步骤编号（默认 STEP_02）")

    # 4. mcu
    p_mcu = sub.add_parser("mcu", help="通过烧录口/串口控制 STM32/ESP32 点灯（无设备自动降级同频演示）")
    p_mcu.add_argument("--family", choices=["stm32", "esp32", "ch32"], required=True)
    p_mcu.add_argument("--pin", required=True, help="例如 PC13 / GPIO2")
    p_mcu.add_argument("--mode", choices=["blink", "on", "off"], default="blink")
    p_mcu.add_argument("--hz", type=float, default=1.0)
    p_mcu.add_argument("--active", choices=["high", "low"], default="low")
    p_mcu.add_argument("--port", default=None, help="ESP32 串口号，例如 COM3")

    # 5. bom
    p_bom = sub.add_parser("bom", help="方案余量验证或硬约束缺货平替搜索")
    p_bom.add_argument("--project", help="待体检 `.eprj3` 工程路径")
    p_bom.add_argument("--substitute", help="缺货料号或型号（例如 ME6211C33M5G-N / AMS1117-3.3 / STM32F103C8T6）")
    p_bom.add_argument("--package", default=None)

    # 6. diagnose
    p_diag = sub.add_parser("diagnose", help="预期与实物比对异常 AI 逐点排障")
    p_diag.add_argument("project", help="`.eprj3` 工程路径")
    p_diag.add_argument("--symptom", required=True, help="例如 led_always_off / reverse_polarity / short_circuit / ripple_excessive")
    p_diag.add_argument("--vendor", default="offline", help="模型厂商 ID（默认 offline 离线确定性故障树）")

    # 7. bench
    p_bench = sub.add_parser("bench", help="同一版本多模型厂商横向兼容评测")
    p_bench.add_argument("--cases", default="cases")
    p_bench.add_argument("--vendors", default="offline", help="逗号分隔厂商列表，例如 deepseek,qwen,glm,gemini")
    p_bench.add_argument("--out", default="benchmarks")

    # 8. app
    p_app = sub.add_parser("app", help="启动 ProbePilot 独立桌面软件")
    p_app.add_argument("--host", default="127.0.0.1")
    p_app.add_argument("--port", type=int, default=8765)
    p_app.add_argument("--server-only", action="store_true", help="仅启动后端服务不自动弹窗")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "doctor":
        cli_det = detect_lceda_cli()
        eda_info: dict[str, Any] = {"found": cli_det.found, "executable": cli_det.executable, "connected": False}
        if cli_det.found:
            try:
                r = EasyEdaCliClient(cli_det.executable).doctor()
                eda_info["connected"] = bool(r.ok and isinstance(r.value, dict) and r.value.get("connected"))
                eda_info["detail"] = r.value
            except Exception as exc:
                eda_info["error"] = str(exc)
        _print_json(
            {
                "version": __version__,
                "eda": eda_info,
                "ut61e_hid_detected": len(find_ut61e_hid_paths()) > 0,
                "scpi_scopes": list_scpi_scopes(),
                "mcu_interfaces": scan_mcu_interfaces(),
                "llm_vendors": list_supported_vendors(),
            }
        )
        return 0

    if args.cmd == "plan":
        ir = parse_eprj3(args.project)
        plan = generate_debug_plan(ir)
        _print_json({"summary": ir.to_summary(), "plan": plan.to_dict()})
        return 0

    if args.cmd == "hil":
        ir = parse_eprj3(args.project)
        plan = generate_debug_plan(ir)
        step = next((s for s in plan.steps if s.step_id == args.step), plan.steps[0])
        if args.mode == "replay":
            if not args.fixture:
                raise SystemExit("Replay 模式必须提供 --fixture 路径")
            fx = load_replay_fixture(args.fixture)
            if fx["dmm_readings"]:
                chk = evaluate_dmm_reading(fx["dmm_readings"][0], step.expected, step.step_id)
            else:
                chk = evaluate_scope_metrics(fx["scope_metrics"][0], step.expected, step.step_id)
            _print_json({"step": step.to_dict(), "check": chk.to_dict()})
            return 0 if chk.passed else 2

        dev = Ut61ePlusDevice()
        try:
            reading = dev.poll_once(timeout_sec=2.5)
            if reading is None:
                _print_json({"ok": False, "error": "未检测到 UT61E+ 读数"})
                return 1
            chk = evaluate_dmm_reading(reading, step.expected, step.step_id)
            _print_json({"step": step.to_dict(), "check": chk.to_dict()})
            return 0 if chk.passed else 2
        finally:
            dev.close()

    if args.cmd == "mcu":
        res = control_mcu_led(
            family=args.family,
            pin_name=args.pin,
            mode=args.mode,
            freq_hz=args.hz,
            active_level=args.active,
            port=args.port,
        )
        _print_json(res.to_dict())
        return 0 if res.ok else 1

    if args.cmd == "bom":
        out: dict[str, Any] = {}
        if args.project:
            out["design_verify"] = verify_board_design_and_bom(parse_eprj3(args.project))
        if args.substitute:
            out["substitutes"] = find_hard_constraint_substitutes(args.substitute, required_package=args.package)
        _print_json(out)
        return 0

    if args.cmd == "diagnose":
        ir = parse_eprj3(args.project)
        diag = diagnose_hardware_issue(ir, symptom=args.symptom, vendor_id=args.vendor)
        _print_json(diag.to_dict())
        return 0

    if args.cmd == "bench":
        vendors = [v.strip() for v in args.vendors.split(",") if v.strip()]
        report = run_vendor_benchmark(args.cases, vendors, args.out)
        _print_json(report)
        return 0

    if args.cmd == "app":
        launch_desktop_app(host=args.host, port=args.port, workspace_root=Path.cwd(), headless_server=args.server_only)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
