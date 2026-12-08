"""Local HTTP JSON API and static frontend server for ProbePilot standalone desktop app."""

from __future__ import annotations

import json
import mimetypes
import threading
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from probepilot import __version__
from probepilot.agent.copilot import ask_hardware_copilot, generate_ai_enhanced_plan
from probepilot.agent.diagnoser import diagnose_hardware_issue
from probepilot.agent.keystore import get_public_llm_status, resolve_vendor_credentials, save_vendor_config
from probepilot.agent.providers import LlmProviderClient, list_supported_vendors
from probepilot.bom.substitute import find_hard_constraint_substitutes, verify_board_design_and_bom
from probepilot.eda.client import EasyEdaCliClient, detect_lceda_cli
from probepilot.eda.models import BoardIR
from probepilot.eda.parser import build_board_ir_from_live_dump, parse_eprj3
from probepilot.hil.evaluator import evaluate_dmm_reading, evaluate_scope_metrics
from probepilot.hil.models import DmmReading
from probepilot.hil.replay import list_replay_fixtures, load_replay_fixture
from probepilot.hil.scpi_scope import capture_tektronix_metrics, list_scpi_scopes
from probepilot.hil.ut61eplus import Ut61ePlusDevice, find_ut61e_hid_paths
from probepilot.mcu.controller import control_mcu_led, scan_mcu_interfaces
from probepilot.planner.testplan import DebugTestPlan, generate_debug_plan


class DesktopState:
    """Thread-safe runtime state holding active loaded board, test plan, and live DMM handle."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root
        self.cases_dir = workspace_root / "cases"
        self.lock = threading.Lock()
        self.active_ir: BoardIR | None = None
        self.active_plan: DebugTestPlan | None = None
        self.latest_dmm_reading: dict[str, Any] | None = None
        self._dmm: Ut61ePlusDevice | None = None
        self.dmm_lock = threading.Lock()

    def load_project(self, path: str | Path) -> dict[str, Any]:
        ir = parse_eprj3(path)
        plan = generate_debug_plan(ir)
        bom = verify_board_design_and_bom(ir)
        with self.lock:
            self.active_ir = ir
            self.active_plan = plan
        return self._serialize_loaded(ir, plan, bom)

    def load_live_eda_session(self, session_id: str, project_path: str = "") -> dict[str, Any]:
        client = EasyEdaCliClient()
        dump = client.dump_live_session_board(session_id)
        if not dump.get("ok"):
            raise RuntimeError(str(dump.get("reason") or "从嘉立创EDA实时读取工程失败"))
        ir = build_board_ir_from_live_dump(dump, session_id=session_id, project_path=project_path)
        plan = generate_debug_plan(ir)
        bom = verify_board_design_and_bom(ir)
        with self.lock:
            self.active_ir = ir
            self.active_plan = plan
        return self._serialize_loaded(ir, plan, bom)

    def _serialize_loaded(self, ir: BoardIR, plan: DebugTestPlan, bom: dict[str, Any]) -> dict[str, Any]:
        comps = []
        for c in sorted(ir.components.values(), key=lambda x: x.designator):
            comps.append(
                {
                    "designator": c.designator,
                    "value": c.value,
                    "mpn": c.manufacturer_part,
                    "lcsc": c.lcsc_part,
                    "footprint": c.footprint,
                    "jlcpcb_class": c.jlcpcb_part_class,
                    "x": c.pcb.x if c.pcb else (c.sch_x or 0.0),
                    "y": c.pcb.y if c.pcb else (c.sch_y or 0.0),
                    "layer": c.pcb.layer_id if c.pcb else 1,
                    "pad_nets": c.pcb.pad_nets if c.pcb else {},
                }
            )
        return {
            "summary": ir.to_summary(),
            "components": comps,
            "pcb_geometry": ir.pcb_geometry,
            "plan": plan.to_dict(),
            "bom_verify": bom,
            "replay_fixtures": list_replay_fixtures(self.cases_dir),
        }

    def poll_ut61e(self) -> dict[str, Any]:
        with self.dmm_lock:
            paths = find_ut61e_hid_paths()
            if not paths:
                if self._dmm is not None:
                    self._dmm.close()
                    self._dmm = None
                return {"connected": False, "reading": None, "message": "未检测到 UT61E+（请确认 USB 已插好且长按蓝牙/USB键开启传输）。"}
            if self._dmm is None:
                self._dmm = Ut61ePlusDevice(paths[0])
            reading = self._dmm.poll_once(timeout_sec=2.0)
            if reading is None:
                return {"connected": True, "reading": None, "message": "已识别 UT61E+ 设备，等待数据帧（请长按表身 USB/蓝牙 键 2 秒）。"}
            r_dict = reading.to_dict()
            self.latest_dmm_reading = r_dict
            return {"connected": True, "reading": r_dict, "message": "实时采数成功"}


def _list_directory(dir_path: str | None = None) -> dict[str, Any]:
    """List Windows/OS drives, subdirectories, and `.eprj3` files for the built-in file explorer modal."""
    import os
    import string

    if not dir_path:
        # Return drive roots + helpful shortcuts on Windows, or / on POSIX
        drives: list[dict[str, Any]] = []
        if os.name == "nt":
            for letter in string.ascii_uppercase:
                root = Path(f"{letter}:/")
                if root.exists():
                    drives.append({"name": f"{letter}:\\", "path": str(root), "kind": "drive", "has_eprj3": False})
        else:
            drives.append({"name": "/", "path": "/", "kind": "drive", "has_eprj3": False})

        shortcuts: list[dict[str, Any]] = []
        for label, cand in [
            ("当前工作目录", Path.cwd()),
            ("D:\\LCEDA-Pro", Path("D:/LCEDA-Pro")),
            ("桌面 (Desktop)", Path.home() / "Desktop"),
            ("文档 (Documents)", Path.home() / "Documents"),
        ]:
            if cand.exists() and cand.is_dir():
                shortcuts.append({"name": label, "path": str(cand.resolve()), "kind": "shortcut"})

        return {"current_dir": "", "parent_dir": None, "shortcuts": shortcuts, "entries": drives}

    p = Path(dir_path).expanduser().resolve()
    if not p.exists() or not p.is_dir():
        raise FileNotFoundError(f"目录不存在: {dir_path}")

    parent = str(p.parent) if p.parent != p else ""
    entries: list[dict[str, Any]] = []
    try:
        items = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    except PermissionError as exc:
        raise PermissionError(f"无权限访问目录: {p}") from exc

    for item in items:
        try:
            if item.is_dir():
                if item.name.startswith(".") or item.name in ("$RECYCLE.BIN", "System Volume Information"):
                    continue
                has_eprj3 = any(item.glob("*.eprj3"))
                entries.append(
                    {
                        "name": item.name,
                        "path": str(item),
                        "kind": "eprj3_dir" if has_eprj3 else "dir",
                        "has_eprj3": has_eprj3,
                    }
                )
            elif item.suffix.lower() in (".eprj3", ".epro", ".epro2"):
                entries.append(
                    {
                        "name": item.name,
                        "path": str(item),
                        "kind": "eprj3_file",
                        "has_eprj3": True,
                    }
                )
        except OSError:
            continue

    # Float `.eprj3` files & folders containing `.eprj3` to the top
    entries.sort(key=lambda e: (0 if e["kind"] == "eprj3_file" else (1 if e["kind"] == "eprj3_dir" else 2), e["name"].lower()))
    return {"current_dir": str(p), "parent_dir": parent, "shortcuts": [], "entries": entries}


def create_server(host: str = "127.0.0.1", port: int = 8765, workspace_root: Path | None = None) -> ThreadingHTTPServer:
    root = (workspace_root or Path.cwd()).resolve()
    static_dir = Path(__file__).resolve().parent / "static"
    state = DesktopState(root)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            body = self.rfile.read(length).decode("utf-8", errors="replace")
            return json.loads(body) if body.strip() else {}

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/status":
                from concurrent.futures import ThreadPoolExecutor

                def _probe_eda() -> dict[str, Any]:
                    cli_det = detect_lceda_cli()
                    eda_connected = False
                    eda_version = None
                    alive_sessions: list[dict[str, Any]] = []
                    if cli_det.found:
                        try:
                            client = EasyEdaCliClient(cli_det.executable)
                            doc = client.run(["doctor"], timeout_sec=3.0)
                            if doc.ok and isinstance(doc.value, dict):
                                eda_connected = bool(doc.value.get("connected"))
                                eda_version = doc.value.get("bridgeVersion") or doc.value.get("clientVersion") or doc.value.get("version")
                            if eda_connected:
                                alive_sessions = [
                                    {
                                        "sessionId": s.get("sessionId"),
                                        "path": s.get("path") or "",
                                        "title": s.get("title") or "嘉立创EDA工程",
                                    }
                                    for s in client.list_alive_sessions()
                                    if s.get("sessionId")
                                ]
                        except Exception:
                            pass
                    return {
                        "found": cli_det.found,
                        "connected": eda_connected,
                        "version": eda_version,
                        "alive_sessions": alive_sessions,
                    }

                with ThreadPoolExecutor(max_workers=4) as pool:
                    f_eda = pool.submit(_probe_eda)
                    f_ut = pool.submit(find_ut61e_hid_paths)
                    f_scope = pool.submit(list_scpi_scopes)
                    f_mcu = pool.submit(scan_mcu_interfaces)

                    try:
                        eda_res = f_eda.result(timeout=3.5)
                    except Exception:
                        eda_res = {"found": detect_lceda_cli().found, "connected": False, "version": None}
                    try:
                        ut_paths = f_ut.result(timeout=2.0)
                    except Exception:
                        ut_paths = []
                    try:
                        scopes = f_scope.result(timeout=2.5)
                    except Exception:
                        scopes = {"detected": False, "pyvisa_installed": False, "instruments": []}
                    try:
                        mcu_if = f_mcu.result(timeout=2.0)
                    except Exception:
                        mcu_if = {"swd_ready": False, "esp32_serial_ready": False, "serial_ports": []}

                cases = []
                if state.cases_dir.exists():
                    for d in sorted(state.cases_dir.iterdir()):
                        if d.is_dir() and list(d.glob("*.eprj3")):
                            cases.append({"id": d.name, "path": str(d)})
                llm_status = get_public_llm_status(root)
                self._send_json(
                    {
                        "ok": True,
                        "version": __version__,
                        "eda": eda_res,
                        "ut61e": {"detected": len(ut_paths) > 0, "device_count": len(ut_paths)},
                        "scope": scopes,
                        "mcu": mcu_if,
                        "llm": llm_status,
                        "vendors": llm_status["vendors"],
                        "builtin_cases": cases,
                        "replay_fixtures": list_replay_fixtures(state.cases_dir),
                    }
                )
                return

            if path == "/api/llm/config":
                self._send_json({"ok": True, **get_public_llm_status(root)})
                return

            if path == "/api/fs/list":
                qs = parse_qs(parsed.query)
                dir_arg = (qs.get("dir") or [""])[0].strip() or None
                try:
                    listing = _list_directory(dir_arg)
                    self._send_json({"ok": True, **listing})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                return

            if path == "/api/hil/ut61e/poll":
                res = state.poll_ut61e()
                self._send_json({"ok": True, **res})
                return

            if path == "/api/bom/substitute":
                qs = parse_qs(parsed.query)
                query = (qs.get("query") or [""])[0]
                pkg = (qs.get("package") or [None])[0] or None
                pin_compat = (qs.get("pin_compatible") or ["true"])[0].lower() != "false"
                vout_raw = (qs.get("vout") or [None])[0]
                vout = float(vout_raw) if vout_raw else None
                res = find_hard_constraint_substitutes(
                    part_query=query,
                    required_package=pkg,
                    target_vout_v=vout,
                    require_pin_compatible=pin_compat,
                )
                self._send_json({"ok": True, **res})
                return

            # Static files
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            target = (static_dir / rel).resolve()
            if not str(target).startswith(str(static_dir.resolve())) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            ctype, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()
                if path == "/api/project/load":
                    proj_path = str(body.get("path") or "").strip()
                    if not proj_path:
                        self._send_json({"ok": False, "error": "请输入或选择 `.eprj3` / `.epro` / `.epro2` 工程路径"}, status=400)
                        return
                    data = state.load_project(proj_path)
                    self._send_json({"ok": True, **data})
                    return

                if path == "/api/project/load_live_eda":
                    sid = str(body.get("session_id") or "").strip()
                    ppath = str(body.get("path") or "").strip()
                    if not sid:
                        client = EasyEdaCliClient()
                        alive = client.list_alive_sessions()
                        if not alive:
                            self._send_json({"ok": False, "error": "未检测到嘉立创EDA当前打开的工程窗口"}, status=400)
                            return
                        sid = str(alive[0].get("sessionId") or "")
                        ppath = str(alive[0].get("path") or "")
                    data = state.load_live_eda_session(sid, ppath)
                    self._send_json({"ok": True, **data})
                    return

                if path == "/api/eda/highlight":
                    with state.lock:
                        ir = state.active_ir
                    designators = list(body.get("designators") or [])
                    red_probe = body.get("red_probe")
                    black_probe = body.get("black_probe")
                    view_mode = str(body.get("view_mode") or "2d").lower()
                    layer_id = int(body.get("layer_id") or 1)
                    if ir is not None and red_probe and red_probe.get("designator") in ir.components:
                        c = ir.components[red_probe["designator"]]
                        if c.pcb is not None:
                            layer_id = c.pcb.layer_id
                    try:
                        client = EasyEdaCliClient()
                        sid = ir.live_session_id if ir is not None else None
                        proj_file = ir.eprj3_file if ir is not None else ""
                        if not sid and not proj_file:
                            alive = client.list_alive_sessions()
                            if alive:
                                sid = str(alive[0].get("sessionId") or "")
                        if not sid and not proj_file:
                            self._send_json({"ok": False, "error": "请先加载或同步一个工程"}, status=400)
                            return
                        res = client.highlight_designators_in_eda(
                            proj_file,
                            designators,
                            red_probe=red_probe,
                            black_probe=black_probe,
                            keep_open=True,
                            session_id=sid,
                            view_mode=view_mode,
                            layer_id=layer_id,
                        )
                        self._send_json({"ok": True, "result": res})
                    except Exception as exc:
                        self._send_json({"ok": False, "error": str(exc)})
                    return

                if path == "/api/eda/capture_pcb":
                    with state.lock:
                        ir = state.active_ir
                    try:
                        client = EasyEdaCliClient()
                        sid = ir.live_session_id if ir is not None else None
                        proj_file = ir.eprj3_file if ir is not None else ""
                        if not sid and not proj_file:
                            alive = client.list_alive_sessions()
                            if alive:
                                sid = str(alive[0].get("sessionId") or "")
                        if not sid and not proj_file:
                            self._send_json({"ok": False, "error": "请先加载或同步一个工程"}, status=400)
                            return
                        cap = client.capture_pcb_canvas_image(proj_file, session_id=sid)
                        self._send_json({"ok": bool(cap.get("ok")), **cap})
                    except Exception as exc:
                        self._send_json({"ok": False, "reason": str(exc)})
                    return

                if path == "/api/hil/evaluate":
                    step_id = str(body.get("step_id") or "STEP_01")
                    expected = dict(body.get("expected") or {})
                    mode = str(body.get("mode") or "live")  # "live" | "replay" | "manual"

                    if mode == "replay":
                        fx_path = str(body.get("fixture_path") or "")
                        fx = load_replay_fixture(fx_path)
                        if fx["dmm_readings"]:
                            check = evaluate_dmm_reading(fx["dmm_readings"][0], expected, step_id)
                            self._send_json({"ok": True, "fixture": fx["title"], "check": check.to_dict()})
                            return
                        if fx["scope_metrics"]:
                            check = evaluate_scope_metrics(fx["scope_metrics"][0], expected, step_id)
                            self._send_json({"ok": True, "fixture": fx["title"], "check": check.to_dict()})
                            return
                        self._send_json({"ok": False, "error": "该 Replay 数据包不包含仪表读数"}, status=400)
                        return

                    if mode == "scope_live":
                        res_name = str(body.get("resource") or "")
                        ch = str(body.get("channel") or "CH1")
                        metrics = capture_tektronix_metrics(res_name, ch)
                        check = evaluate_scope_metrics(metrics, expected, step_id)
                        self._send_json({"ok": True, "check": check.to_dict()})
                        return

                    if mode == "manual":
                        val = float(body.get("value", 0.0))
                        reading = DmmReading(
                            instrument="Manual/Simulated DMM",
                            mode=str(body.get("dmm_mode") or "DCV"),
                            value=val,
                            unit=str(body.get("unit") or "V"),
                            display_raw=f"{val:.3f}",
                            source="replay",
                        )
                        check = evaluate_dmm_reading(reading, expected, step_id)
                        self._send_json({"ok": True, "check": check.to_dict()})
                        return

                    # Live UT61E+
                    poll = state.poll_ut61e()
                    if not poll["connected"] or not poll["reading"]:
                        self._send_json({"ok": False, "error": poll["message"]})
                        return
                    r_dict = poll["reading"]
                    reading = DmmReading(
                        instrument=r_dict["instrument"],
                        mode=r_dict["mode"],
                        value=r_dict["value"],
                        unit=r_dict["unit"],
                        display_raw=r_dict["display_raw"],
                        range_label=r_dict["range_label"],
                        overload=r_dict["overload"],
                        source="live",
                    )
                    check = evaluate_dmm_reading(reading, expected, step_id)
                    self._send_json({"ok": True, "check": check.to_dict()})
                    return

                if path == "/api/mcu/control":
                    with state.lock:
                        ir = state.active_ir
                    if ir is not None and ir.topology is not None and len(ir.topology.mcus) == 0:
                        pwr_leds = [l.led_designator for l in ir.topology.leds]
                        extra = (
                            f"（检测到非受控电源指示灯 {', '.join(pwr_leds)}，请直接上电目视核对或用万用表测量）"
                            if pwr_leds
                            else "（本板为纯电源/模拟硬件板，请使用万用表/示波器与 AI 副驾调试）"
                        )
                        self._send_json(
                            {
                                "ok": False,
                                "code": "NO_MCU_DETECTED",
                                "error": f"当前工程「{ir.project_name}」中未检测到任何 MCU / 单片机控制芯片，已拦截无效的烧录口控灯操作{extra}。",
                            },
                            status=400,
                        )
                        return
                    if ir is not None and ir.topology is not None:
                        mcu_leds = [l for l in ir.topology.leds if l.control_type == "mcu_gpio"]
                        if not mcu_leds and not body.get("force_pin"):
                            mcu_names = ", ".join(f"{m.designator}({m.part})" for m in ir.topology.mcus)
                            self._send_json(
                                {
                                    "ok": False,
                                    "code": "NO_MCU_LED_FOUND",
                                    "error": f"已识别主控 {mcu_names}，但在网表中未发现由其 GPIO 驱动的 LED 指示灯，已阻止盲目翻转引脚。",
                                },
                                status=400,
                            )
                            return
                    res = control_mcu_led(
                        family=str(body.get("family") or "stm32"),
                        pin_name=str(body.get("pin_name") or "PC13"),
                        mode=str(body.get("mode") or "blink"),
                        freq_hz=float(body.get("freq_hz") or 1.0),
                        active_level=str(body.get("active_level") or "low"),
                        port=body.get("port") or None,
                        led_color=str(body.get("led_color") or "green"),
                    )
                    self._send_json({"ok": res.ok, "result": res.to_dict()})
                    return

                if path == "/api/llm/config":
                    status = save_vendor_config(
                        vendor_id=body.get("vendor_id") or None,
                        api_key=body.get("api_key"),
                        model=body.get("model"),
                        base_url=body.get("base_url"),
                        set_active=bool(body.get("set_active", False)),
                        active_vendor=body.get("active_vendor"),
                        workspace_root=root,
                    )
                    self._send_json({"ok": True, **status})
                    return

                if path == "/api/llm/test":
                    vid = str(body.get("vendor_id") or "").strip()
                    raw_key = str(body.get("api_key") or "").strip()
                    model = str(body.get("model") or "").strip() or None
                    base_url = str(body.get("base_url") or "").strip() or None
                    _, saved_key, saved_model, saved_url = resolve_vendor_credentials(vid, root)
                    eff_key = raw_key if (raw_key and "****" not in raw_key) else saved_key
                    client = LlmProviderClient(
                        vendor_id=vid,
                        api_key=eff_key,
                        model=model or saved_model,
                        base_url=base_url or saved_url,
                        timeout_sec=20.0,
                    )
                    ping_res = client.ping()
                    self._send_json(ping_res)
                    return

                if path == "/api/ai/chat":
                    with state.lock:
                        ir = state.active_ir
                    if ir is None:
                        self._send_json({"ok": False, "error": "请先加载或同步一块电路板工程，AI 才能结合真实网表作答。"}, status=400)
                        return
                    question = str(body.get("question") or "").strip()
                    if not question:
                        self._send_json({"ok": False, "error": "请输入问题内容"}, status=400)
                        return
                    res = ask_hardware_copilot(
                        ir=ir,
                        question=question,
                        history=list(body.get("history") or []),
                        active_step=body.get("active_step") or None,
                        latest_dmm=state.latest_dmm_reading,
                        vendor_id=body.get("vendor_id") or None,
                        workspace_root=root,
                    )
                    self._send_json(res)
                    return

                if path == "/api/ai/plan":
                    with state.lock:
                        ir = state.active_ir
                    if ir is None:
                        self._send_json({"ok": False, "error": "请先加载或同步一块电路板工程"}, status=400)
                        return
                    res = generate_ai_enhanced_plan(
                        ir=ir,
                        vendor_id=body.get("vendor_id") or None,
                        workspace_root=root,
                    )
                    self._send_json(res)
                    return

                if path == "/api/diagnose":
                    with state.lock:
                        ir = state.active_ir
                    if ir is None:
                        self._send_json({"ok": False, "error": "请先加载一个 `.eprj3` 工程"}, status=400)
                        return
                    eff_vid, eff_key, eff_model, eff_url = resolve_vendor_credentials(body.get("vendor_id") or None, root)
                    diag = diagnose_hardware_issue(
                        ir=ir,
                        symptom=str(body.get("symptom") or "led_always_off"),
                        target_net=body.get("target_net") or None,
                        target_designator=body.get("target_designator") or None,
                        measured=body.get("measured") or None,
                        vendor_id=eff_vid,
                        api_key=body.get("api_key") or eff_key,
                        model=body.get("model") or eff_model,
                        base_url=eff_url,
                    )
                    self._send_json({"ok": True, "diagnosis": diag.to_dict()})
                    return

                if path == "/api/bom/substitute":
                    res = find_hard_constraint_substitutes(
                        part_query=str(body.get("query") or ""),
                        required_package=body.get("package") or None,
                        min_vin_v=float(body["min_vin_v"]) if body.get("min_vin_v") not in (None, "") else None,
                        min_iout_a=float(body["min_iout_a"]) if body.get("min_iout_a") not in (None, "") else None,
                        target_vout_v=float(body["target_vout_v"]) if body.get("target_vout_v") not in (None, "") else None,
                        require_pin_compatible=bool(body.get("pin_compatible", True)),
                    )
                    self._send_json({"ok": True, **res})
                    return

                self._send_json({"ok": False, "error": f"未知接口: {path}"}, status=404)
            except Exception as exc:
                self._send_json(
                    {"ok": False, "error": str(exc), "trace": traceback.format_exc(limit=3)},
                    status=500,
                )

    return ThreadingHTTPServer((host, port), Handler)
