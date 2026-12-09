"""Local HTTP JSON API and static frontend server for ProbePilot standalone desktop app."""

from __future__ import annotations

import json
import mimetypes
import os
import socket
import threading
import time
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _ProbePilotHTTPServer(ThreadingHTTPServer):
    """Prevent Windows SO_REUSEADDR duplicate-bind port shadowing."""

    allow_reuse_address = os.name != "nt"
    daemon_threads = True
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from probepilot import __version__
from probepilot.agent.copilot import ask_hardware_copilot, generate_ai_enhanced_plan, stream_hardware_copilot
from probepilot.agent.diagnoser import diagnose_hardware_issue
from probepilot.agent.hardware_tools import HardwareToolContext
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
from probepilot.mcu.controller import (
    control_mcu_led,
    flash_firmware_via_swd,
    get_live_swd_state,
    monitor_live_gpio_pin,
    probe_swd_target,
    scan_mcu_interfaces,
    wait_live_swd_event,
)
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
        # EasyEDA Pro .eext bidirectional bridge state
        self.bridge_cmd_seq: int = 0
        self.bridge_last_cmd: dict[str, Any] | None = None
        self.bridge_ui_seq: int = 0
        self.bridge_last_ui_event: dict[str, Any] | None = None
        self.bridge_last_seen: float = 0.0
        self.selected_step_index: int = 0
        self.active_highlight: dict[str, Any] | None = None

    def bridge_connected(self) -> bool:
        return (time.time() - self.bridge_last_seen) < 5.0

    def queue_bridge_command(self, cmd: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.bridge_cmd_seq += 1
            rec = {"seq": self.bridge_cmd_seq, "ts": time.time(), **cmd}
            self.bridge_last_cmd = rec
            self.active_highlight = rec
            return rec

    def queue_ui_event(self, ev: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.bridge_ui_seq += 1
            rec = {"seq": self.bridge_ui_seq, "ts": time.time(), **ev}
            self.bridge_last_ui_event = rec
            return rec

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
                has_sch_pdf = False
                if not has_eprj3:
                    for pdf_cand in item.glob("*.pdf"):
                        low_p = pdf_cand.name.lower()
                        if any(k in low_p for k in ("sch", "schematic", "原理图", "电路图")):
                            has_sch_pdf = True
                            break
                entries.append(
                    {
                        "name": item.name,
                        "path": str(item),
                        "kind": "eprj3_dir" if has_eprj3 else ("devboard_dir" if has_sch_pdf else "dir"),
                        "has_eprj3": has_eprj3 or has_sch_pdf,
                    }
                )
            elif item.suffix.lower() in (".eprj3", ".epro", ".epro2", ".epru"):
                entries.append(
                    {
                        "name": item.name,
                        "path": str(item),
                        "kind": "eprj3_file",
                        "has_eprj3": True,
                    }
                )
            elif item.suffix.lower() == ".pdf":
                entries.append(
                    {
                        "name": item.name,
                        "path": str(item),
                        "kind": "pdf_file",
                        "has_eprj3": any(k in item.name.lower() for k in ("sch", "schematic", "原理图", "电路图")),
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

        def _add_cors_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(HTTPStatus.NO_CONTENT)
            self._add_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._add_cors_headers()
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

            if path == "/api/mcu/state":
                self._send_json({"ok": True, "state": get_live_swd_state()})
                return

            if path == "/api/mcu/stream":
                try:
                    self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except Exception:
                    pass
                self.close_connection = True
                self.send_response(200)
                self._add_cors_headers()
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                seq = -1
                try:
                    # Push immediate initial snapshot
                    seq, snap = wait_live_swd_event(-1, timeout=0.01)
                    self.wfile.write(f"data: {json.dumps(snap, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while True:
                        new_seq, snap = wait_live_swd_event(seq, timeout=1.5)
                        if new_seq != seq:
                            seq = new_seq
                            self.wfile.write(f"data: {json.dumps(snap, ensure_ascii=False)}\n\n".encode("utf-8"))
                        else:
                            self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        if not snap.get("running") and seq > 0 and snap.get("toggle_count", 0) == 0:
                            # Stay open briefly in case user clicks blink right away
                            continue
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                return

            if path == "/api/bridge/health":
                state.bridge_last_seen = time.time()
                with state.lock:
                    ir = state.active_ir
                    plan = state.active_plan
                self._send_json(
                    {
                        "ok": True,
                        "service": "ProbePilot",
                        "version": __version__,
                        "board_loaded": ir is not None,
                        "project_name": ir.project_name if ir else None,
                        "step_count": len(plan.steps) if plan else 0,
                        "bridge_connected": True,
                        "latest_dmm": state.latest_dmm_reading,
                    }
                )
                return

            if path == "/api/bridge/state":
                state.bridge_last_seen = time.time()
                with state.lock:
                    ir = state.active_ir
                    plan = state.active_plan
                    sel_idx = state.selected_step_index
                    hl = state.active_highlight
                self._send_json(
                    {
                        "ok": True,
                        "version": __version__,
                        "project_name": ir.project_name if ir else None,
                        "board_type": ir.board_type if ir else None,
                        "component_count": len(ir.components) if ir else 0,
                        "selected_step_index": sel_idx,
                        "steps": plan.to_dict()["steps"] if plan else [],
                        "latest_dmm": state.latest_dmm_reading,
                        "active_highlight": hl,
                    }
                )
                return

            if path == "/api/bridge/poll":
                state.bridge_last_seen = time.time()
                qs = parse_qs(parsed.query)
                since = int((qs.get("since") or ["0"])[0] or "0")
                with state.lock:
                    cmd = state.bridge_last_cmd
                    seq = state.bridge_cmd_seq
                has_new = bool(cmd and seq > since)
                self._send_json(
                    {
                        "ok": True,
                        "seq": seq,
                        "has_command": has_new,
                        "command": cmd if has_new else None,
                        "latest_dmm": state.latest_dmm_reading,
                    }
                )
                return

            if path == "/api/bridge/ui_events":
                qs = parse_qs(parsed.query)
                since = int((qs.get("since") or ["0"])[0] or "0")
                with state.lock:
                    ev = state.bridge_last_ui_event
                    seq = state.bridge_ui_seq
                has_new = bool(ev and seq > since)
                self._send_json(
                    {
                        "ok": True,
                        "bridge_connected": state.bridge_connected(),
                        "seq": seq,
                        "has_event": has_new,
                        "event": ev if has_new else None,
                    }
                )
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

                if path == "/api/bridge/eda_selection":
                    state.bridge_last_seen = time.time()
                    designator = str(body.get("designator") or "").strip()
                    pad_num = str(body.get("pad") or "").strip()
                    net_name = str(body.get("net") or "").strip()
                    if not designator:
                        self._send_json({"ok": False, "error": "缺少位号 designator"}, status=400)
                        return
                    with state.lock:
                        ir = state.active_ir
                    red_probe = None
                    black_probe = None
                    if ir is not None and designator in ir.components:
                        comp = ir.components[designator]
                        # Resolve exact pad coordinate + nearest GND pad
                        chosen_pad = pad_num
                        if not chosen_pad and comp.pcb and comp.pcb.pad_nets:
                            # Prefer non-GND pad for red probe
                            for p, n in comp.pcb.pad_nets.items():
                                if not any(g in n.upper() for g in ("GND", "VSS", "PGND")):
                                    chosen_pad, net_name = p, net_name or n
                                    break
                            if not chosen_pad:
                                chosen_pad = next(iter(comp.pcb.pad_nets.keys()))
                                net_name = net_name or comp.pcb.pad_nets[chosen_pad]
                        rx = comp.pcb.x if comp.pcb else 0.0
                        ry = comp.pcb.y if comp.pcb else 0.0
                        if comp.pcb and chosen_pad and chosen_pad in comp.pcb.pad_coords:
                            rx, ry = comp.pcb.pad_coords[chosen_pad]
                        red_probe = {
                            "designator": designator,
                            "pad": chosen_pad or "1",
                            "net": net_name or (comp.pcb.pad_nets.get(chosen_pad, "") if comp.pcb else ""),
                            "x": rx,
                            "y": ry,
                        }
                        # Find nearest GND pad on same component or board
                        best_dist = 1e18
                        for c2 in ir.components.values():
                            if not c2.pcb:
                                continue
                            for p2, n2 in c2.pcb.pad_nets.items():
                                if any(g in n2.upper() for g in ("GND", "VSS", "PGND")):
                                    gx, gy = c2.pcb.pad_coords.get(p2, (c2.pcb.x, c2.pcb.y))
                                    d2 = (gx - rx) ** 2 + (gy - ry) ** 2
                                    if c2.designator == designator:
                                        d2 *= 0.01
                                    if d2 < best_dist:
                                        best_dist = d2
                                        black_probe = {
                                            "designator": c2.designator,
                                            "pad": p2,
                                            "net": n2,
                                            "x": gx,
                                            "y": gy,
                                        }
                    ev = state.queue_ui_event(
                        {
                            "type": "eda_selection",
                            "designator": designator,
                            "pad": red_probe["pad"] if red_probe else (pad_num or "1"),
                            "net": red_probe["net"] if red_probe else net_name,
                            "red_probe": red_probe,
                            "black_probe": black_probe,
                        }
                    )
                    self._send_json({"ok": True, "event": ev})
                    return

                if path == "/api/bridge/select_step":
                    state.bridge_last_seen = time.time()
                    idx = int(body.get("step_index", 0))
                    view_mode = str(body.get("view_mode") or "2d").lower()
                    with state.lock:
                        state.selected_step_index = idx
                        plan = state.active_plan
                    step_dict = None
                    if plan and 0 <= idx < len(plan.steps):
                        step_dict = plan.steps[idx].to_dict()
                        state.queue_bridge_command(
                            {
                                "action": "highlight",
                                "designators": step_dict.get("target_designators") or [],
                                "red_probe": step_dict.get("red_probe"),
                                "black_probe": step_dict.get("black_probe"),
                                "view_mode": view_mode,
                            }
                        )
                    ev = state.queue_ui_event({"type": "select_step", "step_index": idx, "view_mode": view_mode})
                    self._send_json({"ok": True, "event": ev, "step": step_dict})
                    return

                if path == "/api/eda/highlight":
                    with state.lock:
                        ir = state.active_ir
                    designators = list(body.get("designators") or [])
                    red_probe = body.get("red_probe")
                    black_probe = body.get("black_probe")
                    view_mode = str(body.get("view_mode") or "2d").lower()
                    if body.get("step_index") is not None:
                        state.selected_step_index = int(body["step_index"])
                    layer_id = int(body.get("layer_id") or 1)
                    if ir is not None and red_probe and red_probe.get("designator") in ir.components:
                        c = ir.components[red_probe["designator"]]
                        if c.pcb is not None:
                            layer_id = c.pcb.layer_id

                    # Always enqueue for instant (<30ms) execution by the EasyEDA Pro .eext bridge extension!
                    state.queue_bridge_command(
                        {
                            "action": "highlight",
                            "designators": designators,
                            "red_probe": red_probe,
                            "black_probe": black_probe,
                            "view_mode": view_mode,
                            "layer_id": layer_id,
                        }
                    )
                    if state.bridge_connected() and not body.get("force_cli"):
                        self._send_json(
                            {
                                "ok": True,
                                "result": {
                                    "ok": True,
                                    "via": "eext_bridge",
                                    "value": {
                                        "layer": layer_id,
                                        "redPin": {
                                            "designator": (red_probe or {}).get("designator") or (designators[0] if designators else ""),
                                            "padNumber": str((red_probe or {}).get("pad") or "1"),
                                        },
                                    },
                                },
                            }
                        )
                        return

                    try:
                        client = EasyEdaCliClient()
                        sid = ir.live_session_id if ir is not None else None
                        proj_file = ir.eprj3_file if ir is not None else ""
                        if not sid:
                            alive = client.list_alive_sessions()
                            if alive:
                                want = (ir.project_name if ir else "").lower().replace("prodoc_", "")
                                matched = next(
                                    (
                                        s
                                        for s in alive
                                        if want and (want[:12] in str(s.get("title") or "").lower() or str(s.get("title") or "").lower()[:12] in want)
                                    ),
                                    alive[0],
                                )
                                sid = str(matched.get("sessionId") or "")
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
                            target_pcb_uuid=(ir.pcb_geometry.get("pcb_uuid") if ir and ir.pcb_geometry else None),
                            target_board_name=(ir.project_name if ir else None),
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
                        if not sid:
                            alive = client.list_alive_sessions()
                            if alive:
                                want = (ir.project_name if ir else "").lower().replace("prodoc_", "")
                                matched = next(
                                    (
                                        s
                                        for s in alive
                                        if want and (want[:12] in str(s.get("title") or "").lower() or str(s.get("title") or "").lower()[:12] in want)
                                    ),
                                    alive[0],
                                )
                                sid = str(matched.get("sessionId") or "")
                        if not sid and not proj_file:
                            self._send_json({"ok": False, "error": "请先加载或同步一个工程"}, status=400)
                            return
                        cap = client.capture_pcb_canvas_image(
                            proj_file,
                            session_id=sid,
                            target_pcb_uuid=(ir.pcb_geometry.get("pcb_uuid") if ir and ir.pcb_geometry else None),
                            target_board_name=(ir.project_name if ir else None),
                        )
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

                if path == "/api/mcu/probe":
                    with state.lock:
                        ir = state.active_ir
                    mcu_part = str(body.get("mcu_part") or "")
                    if not mcu_part and ir and ir.topology and ir.topology.mcus:
                        mcu_part = ir.topology.mcus[0].part
                    res = probe_swd_target(mcu_part=mcu_part)
                    self._send_json(res, status=200 if res.get("ok") else 400)
                    return

                if path == "/api/mcu/monitor":
                    with state.lock:
                        ir = state.active_ir
                    mcu_part = str(body.get("mcu_part") or "")
                    if not mcu_part and ir and ir.topology and ir.topology.mcus:
                        mcu_part = ir.topology.mcus[0].part
                    res = monitor_live_gpio_pin(
                        mcu_part=mcu_part,
                        pin_name=str(body.get("pin_name") or "PE9"),
                        active_level=str(body.get("active_level") or "low"),
                        duration_sec=float(body.get("duration_sec") or 2.4),
                    )
                    self._send_json(res, status=200 if res.get("ok") else 400)
                    return

                if path == "/api/mcu/flash":
                    with state.lock:
                        ir = state.active_ir
                    mcu_part = str(body.get("mcu_part") or "")
                    if not mcu_part and ir and ir.topology and ir.topology.mcus:
                        mcu_part = ir.topology.mcus[0].part
                    fw_path = str(body.get("path") or body.get("archive") or "").strip()
                    member = body.get("member") or None
                    if not fw_path:
                        self._send_json({"ok": False, "error": "请选择要烧录的 .hex / .bin 固件文件"}, status=400)
                        return
                    res = flash_firmware_via_swd(
                        firmware_path=fw_path,
                        archive_member=member,
                        mcu_part=mcu_part,
                        swd_freq_hz=int(body.get("swd_freq_hz") or 100_000),
                    )
                    self._send_json(res, status=200 if res.get("ok") else 400)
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
                    mcu_part = str(body.get("mcu_part") or "")
                    if not mcu_part and ir is not None and ir.topology is not None and ir.topology.mcus:
                        mcu_part = ir.topology.mcus[0].part
                    res = control_mcu_led(
                        family=str(body.get("family") or "stm32"),
                        pin_name=str(body.get("pin_name") or "PC13"),
                        mode=str(body.get("mode") or "blink"),
                        freq_hz=float(body.get("freq_hz") or 1.0),
                        active_level=str(body.get("active_level") or "low"),
                        port=body.get("port") or None,
                        led_color=str(body.get("led_color") or "green"),
                        mcu_part=mcu_part,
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

                if path in ("/api/ai/chat", "/api/ai/chat/stream"):
                    with state.lock:
                        ir = state.active_ir
                    if ir is None:
                        self._send_json({"ok": False, "error": "请先加载或同步一块电路板工程，AI 才能结合真实网表作答。"}, status=400)
                        return
                    question = str(body.get("question") or "").strip()
                    if not question:
                        self._send_json({"ok": False, "error": "请输入问题内容"}, status=400)
                        return
                    def _ai_highlight_eda(des: str, pad: str | None) -> dict[str, Any]:
                        if ir.pcb_geometry.get("source_kind") == "pdf_schematic":
                            return {"ok": True, "mode": "pdf_schematic", "designator": des, "pad": pad}
                        cli_det = detect_lceda_cli()
                        if not cli_det.found:
                            return {"ok": False, "reason": "未检测到嘉立创EDA专业版"}
                        client = EasyEdaCliClient(cli_det.executable)
                        red_p = {"designator": des, "pad": pad or "1"}
                        r = client.highlight_probe_targets([des], red_probe=red_p, black_probe=None, view_mode="2d")
                        return {"ok": r.ok, "value": r.value, "error": r.error}

                    tool_ctx = HardwareToolContext(
                        ir=ir,
                        poll_dmm_fn=state.poll_ut61e,
                        highlight_eda_fn=_ai_highlight_eda,
                        serial_port=str(body.get("serial_port") or "") or None,
                    )

                    if path == "/api/ai/chat/stream":
                        try:
                            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        except Exception:
                            pass
                        self.close_connection = True
                        self.send_response(200)
                        self._add_cors_headers()
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Cache-Control", "no-cache, no-store")
                        self.send_header("Connection", "close")
                        self.send_header("X-Accel-Buffering", "no")
                        self.end_headers()
                        cancel_evt = threading.Event()
                        try:
                            for ev in stream_hardware_copilot(
                                ir=ir,
                                question=question,
                                history=list(body.get("history") or []),
                                active_step=body.get("active_step") or None,
                                latest_dmm=state.latest_dmm_reading,
                                vendor_id=body.get("vendor_id") or None,
                                workspace_root=root,
                                tool_ctx=tool_ctx,
                                cancel_event=cancel_evt,
                            ):
                                line = f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8")
                                self.wfile.write(line)
                                self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                            cancel_evt.set()
                        except Exception as exc:
                            try:
                                err_ev = {"type": "error", "error": str(exc)}
                                self.wfile.write(f"data: {json.dumps(err_ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                                self.wfile.flush()
                            except OSError:
                                pass
                        return

                    res = ask_hardware_copilot(
                        ir=ir,
                        question=question,
                        history=list(body.get("history") or []),
                        active_step=body.get("active_step") or None,
                        latest_dmm=state.latest_dmm_reading,
                        vendor_id=body.get("vendor_id") or None,
                        workspace_root=root,
                        tool_ctx=tool_ctx,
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

    return _ProbePilotHTTPServer((host, port), Handler)
