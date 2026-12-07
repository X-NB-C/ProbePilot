"""Same-version, same-suite multi-vendor LLM benchmark runner for competition evidence."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from probepilot import __version__
from probepilot.agent.diagnoser import diagnose_hardware_issue
from probepilot.agent.providers import VENDOR_PRESETS
from probepilot.eda.parser import parse_eprj3
from probepilot.hil.evaluator import evaluate_dmm_reading, evaluate_scope_metrics
from probepilot.hil.replay import load_replay_fixture
from probepilot.planner.testplan import generate_debug_plan


def _current_git_sha(repo_root: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or "uncommitted"
    except Exception:
        return "unknown"


def run_vendor_benchmark(
    cases_dir: str | Path,
    vendors: list[str],
    out_dir: str | Path,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run identical 3-board Replay suite across specified LLM vendors and archive auditable logs."""
    cases_root = Path(cases_dir).resolve()
    out_root = Path(out_dir).resolve()
    logs_dir = out_root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    git_sha = _current_git_sha(Path(repo_root).resolve() if repo_root else cases_root.parent)

    suite = [
        ("case01_stm32_blink", "replay_led_fault.json", "led_always_off", "led_wiring_or_solder"),
        ("case02_esp32_blink", "replay_normal.json", "led_always_off", "led_wiring_or_solder"),
        ("case03_ldo_power", "replay_reverse_polarity.json", "reverse_polarity", "reverse_polarity"),
    ]

    vendor_results: list[dict[str, Any]] = []
    for vid in vendors:
        spec = VENDOR_PRESETS.get(vid)
        display = spec.display_name if spec else vid
        model_name = spec.default_model if spec else "deterministic"
        case_records: list[dict[str, Any]] = []
        passed_all = True
        t0 = time.perf_counter()

        for case_name, fixture_name, symptom, expected_class in suite:
            case_path = cases_root / case_name
            fixture_path = case_path / fixture_name
            if not case_path.exists() or not fixture_path.exists():
                passed_all = False
                case_records.append({"case": case_name, "passed": False, "error": "case or fixture missing"})
                continue

            ir = parse_eprj3(case_path)
            plan = generate_debug_plan(ir)
            fx = load_replay_fixture(fixture_path)

            hil_check = None
            if fx["dmm_readings"]:
                step = next((s for s in plan.steps if s.phase == "power_check"), plan.steps[0])
                hil_check = evaluate_dmm_reading(fx["dmm_readings"][0], step.expected, step.step_id).to_dict()
            elif fx["scope_metrics"]:
                step = next((s for s in plan.steps if s.phase == "ripple_check"), plan.steps[0])
                hil_check = evaluate_scope_metrics(fx["scope_metrics"][0], step.expected, step.step_id).to_dict()

            diag = diagnose_hardware_issue(
                ir,
                symptom=symptom,
                target_net=plan.steps[0].net_name if plan.steps else None,
                measured=hil_check.get("measured") if hil_check else None,
                vendor_id=vid,
            )
            ok_engine = (vid == "offline") or diag.engine == f"llm:{vid}"
            ok_schema = bool(diag.title and diag.root_cause_candidates and diag.probe_checklist)
            case_ok = ok_engine and ok_schema
            if not case_ok:
                passed_all = False

            case_records.append(
                {
                    "case": case_name,
                    "fixture": fixture_name,
                    "expected_fault_class": expected_class,
                    "actual_fault_class": diag.fault_class,
                    "engine": diag.engine,
                    "model": diag.model_used or model_name,
                    "passed": case_ok,
                    "diagnosis": diag.to_dict(),
                    "hil_check": hil_check,
                }
            )

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        entry = {
            "vendor_id": vid,
            "display_name": display,
            "model": model_name,
            "version": __version__,
            "git_sha": git_sha,
            "passed": passed_all,
            "passed_cases": sum(1 for c in case_records if c.get("passed")),
            "total_cases": len(case_records),
            "elapsed_ms": elapsed_ms,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "command": f"probepilot bench --vendors {vid} --cases cases --out benchmarks",
            "cases": case_records,
        }
        (logs_dir / f"{vid}.json").write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
        vendor_results.append(entry)

    # Render SUMMARY.md
    lines = [
        f"# ProbePilot 多模型兼容性横向实测报告（v{__version__} / commit `{git_sha}`）",
        "",
        "| 厂商 | 模型名称 | 通过样例 | 耗时 (ms) | 结论 | 原始日志 |",
        "| :--- | :--- | :---: | :---: | :---: | :--- |",
    ]
    for r in vendor_results:
        status = "✅ PASS" if r["passed"] else "❌ FAIL / 未配置Key"
        lines.append(
            f"| {r['display_name']} | `{r['model']}` | {r['passed_cases']}/{r['total_cases']} | "
            f"{r['elapsed_ms']} | {status} | `logs/{r['vendor_id']}.json` |"
        )
    (out_root / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "version": __version__,
        "git_sha": git_sha,
        "summary_file": str(out_root / "SUMMARY.md"),
        "vendors": vendor_results,
    }
