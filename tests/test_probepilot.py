"""Comprehensive unit and integration tests for ProbePilot."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from probepilot.agent.copilot import ask_hardware_copilot, extract_locate_targets
from probepilot.agent.diagnoser import diagnose_hardware_issue
from probepilot.agent.keystore import get_public_llm_status, mask_key, save_vendor_config
from probepilot.agent.providers import list_supported_vendors
from probepilot.bom.substitute import find_hard_constraint_substitutes, verify_board_design_and_bom
from probepilot.desktop.server import create_server
from probepilot.eda.parser import _extract_voltage, build_board_ir_from_live_dump, parse_eprj3, parse_epro
from probepilot.hil.evaluator import evaluate_dmm_reading, evaluate_scope_metrics
from probepilot.hil.models import DmmReading
from probepilot.hil.replay import load_replay_fixture
from probepilot.hil.ut61eplus import decode_ut61e_packet
from probepilot.mcu.controller import control_mcu_led
from probepilot.planner.testplan import generate_debug_plan

REPO_ROOT = Path(__file__).resolve().parent.parent
CASES_DIR = REPO_ROOT / "cases"


class TestProbePilotCore(unittest.TestCase):
    def test_case01_stm32_parse_and_plan(self) -> None:
        ir = parse_eprj3(CASES_DIR / "case01_stm32_blink")
        self.assertIsNotNone(ir.topology)
        assert ir.topology is not None
        self.assertEqual(ir.topology.board_type, "stm32_board")
        self.assertEqual(len(ir.topology.mcus), 1)
        self.assertEqual(ir.topology.mcus[0].family, "stm32")
        self.assertEqual(len(ir.topology.leds), 1)
        self.assertEqual(ir.topology.leds[0].control_type, "mcu_gpio")
        self.assertEqual(ir.topology.leds[0].mcu_pin_name, "PC13")
        self.assertEqual(ir.topology.leds[0].active_level, "low")

        plan = generate_debug_plan(ir)
        phases = [s.phase for s in plan.steps]
        self.assertIn("cold_check", phases)
        self.assertIn("power_check", phases)
        self.assertIn("ripple_check", phases)
        self.assertIn("mcu_control", phases)

    def test_case02_esp32_parse_and_bom_substitute(self) -> None:
        ir = parse_eprj3(CASES_DIR / "case02_esp32_blink")
        assert ir.topology is not None
        self.assertEqual(ir.topology.board_type, "esp32_board")
        self.assertEqual(ir.topology.leds[0].mcu_pin_name, "GPIO2")
        self.assertEqual(ir.topology.leds[0].active_level, "high")

        bv = verify_board_design_and_bom(ir)
        self.assertGreaterEqual(bv["summary"]["total_checks"], 2)

        sub = find_hard_constraint_substitutes("ME6211C33M5G-N", require_pin_compatible=True)
        self.assertTrue(sub["reference_found"])
        mpns = [c["mpn"] for c in sub["candidates"]]
        self.assertIn("RT9013-33GB", mpns)
        self.assertIn("AP2112K-3.3TRG1", mpns)
        # SOT-223 AMS1117 must be rejected by Pin-to-Pin hard constraint
        self.assertNotIn("AMS1117-3.3", mpns)

    def test_case03_ldo_anti_reverse_and_ripple_replay(self) -> None:
        ir = parse_eprj3(CASES_DIR / "case03_ldo_power")
        assert ir.topology is not None
        self.assertEqual(ir.topology.board_type, "ldo_power_board")
        plan = generate_debug_plan(ir)
        step_3v3 = next(s for s in plan.steps if s.phase == "power_check" and s.net_name == "3V3")
        step_rip = next(s for s in plan.steps if s.phase == "ripple_check")

        # Normal pass
        fx_ok = load_replay_fixture(CASES_DIR / "case03_ldo_power" / "replay_normal.json")
        chk_ok = evaluate_dmm_reading(fx_ok["dmm_readings"][0], step_3v3.expected, step_3v3.step_id)
        self.assertTrue(chk_ok.passed)
        self.assertEqual(chk_ok.verdict, "pass")

        # Anti-reverse polarity critical block
        fx_rev = load_replay_fixture(CASES_DIR / "case03_ldo_power" / "replay_reverse_polarity.json")
        chk_rev = evaluate_dmm_reading(fx_rev["dmm_readings"][0], step_3v3.expected, step_3v3.step_id)
        self.assertFalse(chk_rev.passed)
        self.assertEqual(chk_rev.verdict, "reverse_polarity")
        self.assertEqual(chk_rev.severity, "critical")

        # High ripple detection
        fx_rip = load_replay_fixture(CASES_DIR / "case03_ldo_power" / "replay_high_ripple.json")
        chk_rip = evaluate_scope_metrics(fx_rip["scope_metrics"][0], step_rip.expected, step_rip.step_id)
        self.assertFalse(chk_rip.passed)
        self.assertEqual(chk_rip.verdict, "ripple_excessive")

    def test_short_circuit_and_ut61e_packet_decode(self) -> None:
        # Synthetic valid UT61E+ DCV packet: AB CD 10 02 30 " 3.305 "
        raw = bytes([0x00, 0x13, 0xAB, 0xCD, 0x10, 0x02, 0x30]) + b" 3.305 " + bytes(51)
        reading = decode_ut61e_packet(raw)
        self.assertIsNotNone(reading)
        assert reading is not None
        self.assertEqual(reading.mode, "DCV")
        self.assertAlmostEqual(reading.value or 0.0, 3.305, places=3)

        short_r = DmmReading("UNI-T UT61E+", "OHM", 1.2, "Ω", "1.2", source="replay")
        chk = evaluate_dmm_reading(short_r, {"metric": "resistance_ohm", "min": 20.0, "unit": "Ω"}, "STEP_01")
        self.assertFalse(chk.passed)
        self.assertEqual(chk.verdict, "short_circuit")

        # Power-prefixed rail extraction (VIN15V, VCC3V3, NEG12V) & no blind pass on unknown nominal
        self.assertEqual(_extract_voltage("VIN15V"), 15.0)
        self.assertEqual(_extract_voltage("VCC3V3"), 3.3)
        self.assertEqual(_extract_voltage("VDD1V8"), 1.8)
        self.assertEqual(_extract_voltage("-6V"), -6.0)
        self.assertEqual(_extract_voltage("NEG12V"), -12.0)

        neg_r = DmmReading("UNI-T UT61E+", "DCV", -4.997, "V", "-4.997", source="live")
        chk_rev15 = evaluate_dmm_reading(neg_r, {"metric": "dc_voltage_v", "nominal": 15.0, "min": 14.1, "max": 15.9, "unit": "V"}, "STEP_08")
        self.assertFalse(chk_rev15.passed)
        self.assertEqual(chk_rev15.verdict, "reverse_polarity")

        chk_unknown = evaluate_dmm_reading(neg_r, {"metric": "dc_voltage_v", "unit": "V"}, "STEP_UNK")
        self.assertFalse(chk_unknown.passed)
        self.assertEqual(chk_unknown.verdict, "warning")

    def test_mcu_control_and_visual_mismatch_diagnosis(self) -> None:
        from probepilot.mcu.controller import stop_live_swd_blink

        r1 = control_mcu_led("stm32", "PC13", mode="blink", freq_hz=1.0, active_level="low")
        stop_live_swd_blink()
        self.assertTrue(r1.ok)
        self.assertTrue(
            any(addr in r1.wire_command for addr in ("0x40011010", "0x40020818", "0x58020818")),
            f"Unexpected STM32 GPIOC BSRR address in: {r1.wire_command}",
        )

        r2 = control_mcu_led("esp32", "GPIO2", mode="blink", freq_hz=1.0, active_level="high")
        self.assertTrue(r2.ok)
        self.assertIn("PP:LED:GPIO2:BLINK", r2.wire_command)

        ir = parse_eprj3(CASES_DIR / "case01_stm32_blink")
        diag = diagnose_hardware_issue(ir, symptom="led_always_off", target_designator="LED1")
        self.assertEqual(diag.fault_class, "led_wiring_or_solder")
        self.assertIn("LED1", diag.highlight_designators)
        self.assertIn("R1", diag.highlight_designators)
        self.assertGreaterEqual(len(diag.probe_checklist), 3)

    def test_multi_vendor_presets_cover_10_plus_vendors(self) -> None:
        vendors = list_supported_vendors()
        self.assertGreaterEqual(len(vendors), 10)
        ids = {v["vendor_id"] for v in vendors}
        for required in ("deepseek", "qwen", "glm", "kimi", "doubao", "minimax", "hunyuan", "gemini", "claude", "openai"):
            self.assertIn(required, ids)

    def test_keystore_masking_and_copilot_pin_extraction(self) -> None:
        self.assertEqual(mask_key("sk-1234567890abcdef"), "sk-1****cdef")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st = save_vendor_config(
                vendor_id="deepseek",
                api_key="sk-testsecret998877",
                model="deepseek-reasoner",
                set_active=True,
                workspace_root=root,
            )
            self.assertEqual(st["active_vendor"], "deepseek")
            ds = next(v for v in st["vendors"] if v["vendor_id"] == "deepseek")
            self.assertTrue(ds["configured"])
            self.assertEqual(ds["model"], "deepseek-reasoner")
            self.assertIn("****", ds["api_key_masked"])
            self.assertNotIn("testsecret", ds["api_key_masked"])

            st2 = get_public_llm_status(root)
            self.assertEqual(st2["active_model"], "deepseek-reasoner")

        ir = parse_eprj3(CASES_DIR / "case01_stm32_blink")
        targets = extract_locate_targets("建议先用红表笔测 U1.2 (+3.3V)，再测 LED1 第1脚 和 R1。", ir)
        labels = [t["designator"] for t in targets]
        self.assertIn("U1", labels)
        self.assertIn("LED1", labels)
        self.assertIn("R1", labels)
        u1_t = next(t for t in targets if t["designator"] == "U1")
        self.assertEqual(u1_t["pad"], "2")

        offline_resp = ask_hardware_copilot(ir, "这块板子怎么调试？", vendor_id="offline")
        self.assertTrue(offline_resp["ok"])
        self.assertEqual(offline_resp["engine"], "offline_local")

    def test_epro_zip_and_live_dump_parsers(self) -> None:
        # 1. Synthetic .epro ZIP archive round-trip
        with tempfile.TemporaryDirectory() as td:
            epro = Path(td) / "mini_ldo.epro"
            with zipfile.ZipFile(epro, "w") as zf:
                zf.writestr("project.json", json.dumps({"pcbs": {"p1": "Mini LDO .epro"}}))
                zf.writestr(
                    "FOOTPRINT/fp1.efoo",
                    '["PAD","p1",0,"",1,"1",-20,0,0,null,["RECT",30,30,0]]\n'
                    '["PAD","p2",0,"",1,"2",20,0,0,null,["RECT",30,30,0]]\n',
                )
                zf.writestr(
                    "PCB/p1.epcb",
                    '["COMPONENT","c1",0,1,100,200,0,{"Unique ID":"u1"}]\n'
                    '["ATTR","a1",0,"c1",3,100,200,"Designator","C1"]\n'
                    '["ATTR","a2",0,"c1",3,100,200,"Footprint","fp1"]\n'
                    '["PAD_NET","c1","1","GND","p1"]\n'
                    '["PAD_NET","c1","2","3V3","p2"]\n',
                )
            ir = parse_epro(epro)
            self.assertEqual(ir.project_name, "Mini LDO .epro")
            self.assertIn("C1", ir.components)
            self.assertEqual(ir.components["C1"].pcb.pad_coords["2"], (120.0, 200.0))

        # 2. Live EasyEDA Pro memory dump builder
        dump = {
            "project_name": "Cloud Online STM32",
            "components": [
                {
                    "pid": "e1",
                    "designator": "C1",
                    "x": 500,
                    "y": 300,
                    "pins": [
                        {"padNumber": "1", "net": "GND", "x": 480, "y": 300},
                        {"padNumber": "2", "net": "3V3", "x": 520, "y": 300},
                    ],
                }
            ],
        }
        live_ir = build_board_ir_from_live_dump(dump, session_id="sess_test")
        self.assertEqual(live_ir.live_session_id, "sess_test")
        self.assertEqual(live_ir.components["C1"].pcb.pad_coords["2"], (520.0, 300.0))

        # 3. Verify EasyEDA Pro V4 `.epro2` (ZIP containing `project2.json` + `*.epru` `header||body|` stream)
        with tempfile.TemporaryDirectory() as td:
            epro2_path = Path(td) / "demo_v4_board.epro2"
            epru_lines = [
                '{"type":"DOCHEAD","ticket":1}||{"docType":"DEVICE","uuid":"dev_cap1"}|',
                '{"type":"META","ticket":2,"id":"META"}||{"title":"CL21A106K","attributes":{"Manufacturer Part":"CL21A106K","Supplier Part":"C15850","Supplier Footprint":"0805","Value":"10uF","Voltage Rating":"25V"}}|',
                '{"type":"DOCHEAD","ticket":3}||{"docType":"FOOTPRINT","uuid":"fp_0805"}|',
                '{"type":"PAD","ticket":4,"id":"e1"}||{"num":"1","centerX":-40,"centerY":0,"defaultPad":{"width":35,"height":45}}|',
                '{"type":"PAD","ticket":5,"id":"e2"}||{"num":"2","centerX":40,"centerY":0,"defaultPad":{"width":35,"height":45}}|',
                '{"type":"DOCHEAD","ticket":6}||{"docType":"PCB","uuid":"pcb_v4"}|',
                '{"type":"COMPONENT","ticket":7,"id":"cmp1"}||{"layerId":1,"x":500,"y":300,"angle":90,"attrs":{"Unique ID":"gge1"}}|',
                '{"type":"ATTR","ticket":8,"id":"a1"}||{"parentId":"cmp1","key":"Designator","value":"C1"}|',
                '{"type":"ATTR","ticket":9,"id":"a2"}||{"parentId":"cmp1","key":"Device","value":"dev_cap1"}|',
                '{"type":"ATTR","ticket":10,"id":"a3"}||{"parentId":"cmp1","key":"Footprint","value":"fp_0805"}|',
                '{"type":"PAD_NET","ticket":11,"id":"[\\"PAD_NET\\",\\"cmp1\\",\\"1\\",\\"e1\\"]"}||{"padNet":"+15V"}|',
                '{"type":"PAD_NET","ticket":12,"id":"[\\"PAD_NET\\",\\"cmp1\\",\\"2\\",\\"e2\\"]"}||{"padNet":"GND"}|',
                '{"type":"LINE","ticket":13,"id":"l1"}||{"layerId":1,"startX":500,"startY":260,"endX":600,"endY":260,"width":10}|',
                '{"type":"POLY","ticket":14,"id":"p1"}||{"layerId":11,"path":[0,0,"L",1000,0,"L",1000,800,"L",0,800]}|',
            ]
            with zipfile.ZipFile(epro2_path, "w") as zf:
                zf.writestr("project2.json", json.dumps({"title": "DemoV4Power", "editorVersion": "4.1.126"}))
                zf.writestr("DemoV4Power.epru", "\n".join(epru_lines))

            ir_v4 = parse_eprj3(epro2_path)
            self.assertEqual(ir_v4.project_name, "DemoV4Power")
            self.assertIn("C1", ir_v4.components)
            self.assertEqual(ir_v4.components["C1"].lcsc_part, "C15850")
            self.assertEqual(ir_v4.components["C1"].value, "10uF")
            self.assertEqual(ir_v4.components["C1"].pcb.pad_nets["1"], "+15V")
            self.assertEqual(ir_v4.components["C1"].pcb.pad_coords["2"], (500.0, 340.0))
            self.assertEqual(len(ir_v4.pcb_geometry.get("tracks", [])), 1)
            self.assertEqual(len(ir_v4.pcb_geometry.get("outlines", [])), 1)

        # 4. Part-number-agnostic structural topology MCU detection (no prefix table needed!)
        from probepilot.eda.models import BoardIR, ComponentIR, PcbPlacementIR
        from probepilot.eda.parser import _detect_power_rails, _extract_debug_topology

        topo_ir = BoardIR(project_name="ExoticMcuDemo", project_root=".", eprj3_file="demo")
        topo_ir.components["Y1"] = ComponentIR(
            designator="Y1",
            value="25MHz",
            pcb=PcbPlacementIR(pcb_file="p", pcb_id="y1", x=10, y=10, angle=0.0, layer_id=1, pad_nets={"1": "XTAL_IN", "2": "XTAL_OUT"}),
        )
        topo_ir.components["U99"] = ComponentIR(
            designator="U99",
            manufacturer_part="MY_EXOTIC_CHIP_999",
            pcb=PcbPlacementIR(
                pcb_file="p",
                pcb_id="u99",
                x=50,
                y=50,
                angle=0.0,
                layer_id=1,
                pad_nets={
                    "1": "VCC_3V3",
                    "2": "GND",
                    "3": "XTAL_IN",
                    "4": "XTAL_OUT",
                    "5": "SWDIO",
                    "6": "SWCLK",
                    "7": "TXD0",
                    "8": "LED1",
                },
            ),
        )
        topo_ir.nets = {
            "VCC_3V3": ["U99.1"],
            "GND": ["U99.2"],
            "XTAL_IN": ["Y1.1", "U99.3"],
            "XTAL_OUT": ["Y1.2", "U99.4"],
            "SWDIO": ["U99.5"],
            "SWCLK": ["U99.6"],
            "TXD0": ["U99.7"],
            "LED1": ["U99.8"],
        }
        topo_ir.power_rails = _detect_power_rails(topo_ir.nets)
        topo = _extract_debug_topology(topo_ir)
        self.assertEqual(len(topo.mcus), 1)
        self.assertEqual(topo.mcus[0].designator, "U99")
        self.assertEqual(topo.mcus[0].interface, "swd")
        # Also verify off-board / connector-routed LED1 drive net on U99 is auto-detected!
        self.assertTrue(any(l.led_designator == "LED1" and l.control_type == "mcu_gpio" and l.mcu_designator == "U99" for l in topo.leds))

    def test_desktop_http_api_roundtrip(self) -> None:
        srv = create_server(host="127.0.0.1", port=0, workspace_root=REPO_ROOT)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f"http://127.0.0.1:{port}/api/status", timeout=8) as resp:
                status = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(status["ok"])
            self.assertEqual(len(status["builtin_cases"]), 3)

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/project/load",
                data=json.dumps({"path": str(CASES_DIR / "case01_stm32_blink")}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=8) as resp:
                loaded = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(loaded["ok"])
            self.assertEqual(loaded["summary"]["board_type"], "stm32_board")

            # Loading MCU-less LDO board must reject /api/mcu/control with NO_MCU_DETECTED (HTTP 400)
            req_ldo = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/project/load",
                data=json.dumps({"path": str(CASES_DIR / "case03_ldo_power")}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req_ldo, timeout=8) as resp:
                self.assertEqual(json.loads(resp.read().decode("utf-8"))["summary"]["board_type"], "ldo_power_board")

            req_mcu = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/mcu/control",
                data=json.dumps({"family": "stm32", "pin_name": "PC13", "mode": "blink"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(req_mcu, timeout=8)
            self.assertEqual(ctx.exception.code, 400)
            err_body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertEqual(err_body.get("code"), "NO_MCU_DETECTED")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_eext_bridge_api_cors_and_package(self) -> None:
        import zipfile

        # 1. Verify packaged EasyEDA Pro .eext archive
        eext = REPO_ROOT / "extension" / "dist" / "probepilot-bridge.eext"
        self.assertTrue(eext.is_file(), "probepilot-bridge.eext should be built")
        with zipfile.ZipFile(eext) as zf:
            names = set(zf.namelist())
            self.assertTrue({"extension.json", "dist/index.js", "iframe/panel.html", "images/logo.png"}.issubset(names))
            manifest = json.loads(zf.read("extension.json").decode("utf-8"))
            self.assertEqual(len(manifest["uuid"]), 32)
            self.assertIn("edaEsbuildExportName", zf.read("dist/index.js").decode("utf-8"))

        # 2. Verify bidirectional bridge HTTP endpoints + CORS headers
        srv = create_server(host="127.0.0.1", port=0, workspace_root=REPO_ROOT)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            # Load a board first
            req_load = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/project/load",
                data=json.dumps({"path": str(CASES_DIR / "case03_ldo_power")}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req_load, timeout=8) as resp:
                self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

            # Extension health check marks bridge connected
            with opener.open(f"http://127.0.0.1:{port}/api/bridge/health", timeout=8) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(health["ok"])
            self.assertTrue(health["board_loaded"])

            # Highlight takes fast extension bridge path (<5ms, zero CLI spawn)
            req_hl = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/eda/highlight",
                data=json.dumps(
                    {
                        "designators": ["C2"],
                        "red_probe": {"designator": "C2", "pad": "1", "net": "3V3", "x": 100, "y": 100},
                        "view_mode": "3d",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req_hl, timeout=8) as resp:
                hl = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(hl["ok"])
            self.assertEqual(hl["result"]["via"], "eext_bridge")

            # Extension polls and receives the queued command
            with opener.open(f"http://127.0.0.1:{port}/api/bridge/poll?since=0", timeout=8) as resp:
                polled = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(polled["has_command"])
            self.assertEqual(polled["command"]["view_mode"], "3d")

            # Reverse direction: EDA clicks a component -> ProbePilot receives UI event
            req_sel = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/bridge/eda_selection",
                data=json.dumps({"designator": "C2"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req_sel, timeout=8) as resp:
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

            with opener.open(f"http://127.0.0.1:{port}/api/bridge/ui_events?since=0", timeout=8) as resp:
                ev = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(ev["has_event"])
            self.assertEqual(ev["event"]["designator"], "C2")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_universal_pdf_schematic_parser(self) -> None:
        try:
            import fitz  # type: ignore
        except ImportError:
            self.skipTest("PyMuPDF (fitz) not installed")

        with tempfile.TemporaryDirectory() as td:
            board_dir = Path(td) / "STM32H743_DevBoard"
            board_dir.mkdir()
            pdf_path = board_dir / "SCH_STM32H743_Demo.pdf"
            doc = fitz.open()
            p1 = doc.new_page(width=842, height=595)
            p1.insert_text((80, 100), "U1 STM32H743VIT6 PA13_TMS PA14_TCK NRST")
            p1.insert_text((420, 140), "U25 AMS1117-3.3 +5V VCC GND")
            p1.insert_text((200, 260), "VCAP_1 C16 2.2uF GND")
            p1.insert_text((520, 320), "PE9_LED1 LED1 R10 VCC")
            p1.insert_text((520, 380), "LED3 R5 VCC GND")
            p2 = doc.new_page(width=842, height=595)
            p2.insert_text((100, 120), "U2 LAN8720AI RJ45 U5 TJA1042T U10 MAX13487EESA U24 AT24C02")
            doc.save(str(pdf_path))
            doc.close()

            ir = parse_eprj3(board_dir)
            self.assertEqual(ir.pcb_geometry.get("source_kind"), "pdf_schematic")
            self.assertEqual(len(ir.pcb_geometry.get("pdf_pages", [])), 2)
            self.assertEqual(ir.topology.board_type, "stm32_board")
            self.assertTrue(any(m.part == "STM32H743VIT6" for m in ir.topology.mcus))
            self.assertTrue(any(r.designator == "U25" and r.expected_vout == 3.3 for r in ir.topology.regulators))
            self.assertTrue(any(l.led_designator == "LED1" and l.mcu_pin_name == "PE9" for l in ir.topology.leds))
            self.assertGreaterEqual(len(ir.pcb_geometry.get("pdf_modules", [])), 4)
            self.assertIn("U25", ir.pcb_geometry.get("pdf_highlights", {}))

            plan = generate_debug_plan(ir)
            self.assertTrue(any(s.phase == "mcu_control" and s.mcu_action.get("pin_name") == "PE9" for s in plan.steps))

    def test_ai_hardware_agent_tool_calling_and_offline_dispatch(self) -> None:
        from probepilot.agent.copilot import _extract_tool_calls, _strip_tool_calls, ask_hardware_copilot
        from probepilot.agent.hardware_tools import HardwareToolContext, execute_hardware_tool
        from probepilot.mcu.controller import stop_live_swd_blink

        calls = _extract_tool_calls(
            '正在查硬件\n<tool_call>{"name": "probe_swd_chip", "arguments": {}}</tool_call>\n'
            '<tool_call>{"name": "control_led", "arguments": {"target": "LED1", "mode": "blink", "freq_hz": 2}}</tool_call>'
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "probe_swd_chip")
        self.assertEqual(calls[1][1]["freq_hz"], 2)
        self.assertEqual(_strip_tool_calls('好<tool_call>{"name":"x"}</tool_call>'), "好")

        ir = parse_eprj3(CASES_DIR / "case01_stm32_blink")
        # Offline tool execution: locate_component + read_multimeter (mocked)
        ctx = HardwareToolContext(
            ir=ir,
            poll_dmm_fn=lambda: {"connected": True, "reading": {"mode": "DCV", "display_raw": "3.302", "unit": "V"}},
        )
        r_dmm = execute_hardware_tool("read_multimeter", {}, ctx)
        self.assertTrue(r_dmm["ok"])
        self.assertIn("3.302", r_dmm["summary"])

        r_loc = execute_hardware_tool("locate_component", {"designator": "LED1", "pad": "1"}, ctx)
        self.assertTrue(r_loc["ok"])
        self.assertEqual(r_loc["ui_sync"]["action"], "locate")

        # Offline natural-language intent dispatch via ask_hardware_copilot
        res = ask_hardware_copilot(ir=ir, question="帮我读一下万用表电压", vendor_id="offline", tool_ctx=ctx)
        self.assertTrue(res["ok"])
        self.assertEqual(res["engine"], "offline_agent")
        self.assertTrue(any(t["name"] == "read_multimeter" for t in res["tool_calls"]))

        # Static prefix KV-cache invariance across changing active_step / live DMM readings
        from probepilot.agent.copilot import _ToolTagStreamFilter, _build_cache_friendly_messages
        from probepilot.agent.providers import _normalize_usage

        m1, _ = _build_cache_friendly_messages(
            ir, "Q1", [], {"step_id": "STEP_01", "title": "A"}, {"mode": "DCV", "display_raw": "3.30", "unit": "V"}
        )
        m2, _ = _build_cache_friendly_messages(
            ir, "Q2", [{"role": "user", "content": "Q1"}], {"step_id": "STEP_05", "title": "B"}, {"mode": "DCV", "display_raw": "5.01", "unit": "V"}
        )
        self.assertEqual(m1[0]["content"], m2[0]["content"])
        self.assertEqual(m1[1]["content"], m2[1]["content"])

        # Stream tag filter must hide `<tool_call>...</tool_call>` AND DeepSeek native DSML blocks
        flt = _ToolTagStreamFilter()
        vis = flt.feed("先查芯片<tool_") + flt.feed('call>{"name":"probe_swd_chip"}</tool_') + flt.feed("call>完成") + flt.flush()
        self.assertEqual(vis, "先查芯片完成")

        dsml_sample = (
            '加速中\n< | | DSML | | calls>\n'
            '< | | DSML | | invoke name="run_gpio_sequence">\n'
            '< | | DSML | | parameter name="arguments" string="false">{"preset": "running_light", "step_ms": 80}</ | | DSML | | parameter>\n'
            '</ | | DSML | | invoke>\n'
            '</ | | DSML | | calls>\n好了'
        )
        dsml_calls = _extract_tool_calls(dsml_sample)
        self.assertEqual(len(dsml_calls), 1)
        self.assertEqual(dsml_calls[0][0], "run_gpio_sequence")
        self.assertEqual(dsml_calls[0][1]["step_ms"], 80)
        flt2 = _ToolTagStreamFilter()
        vis2 = "".join(flt2.feed(dsml_sample[i : i + 7]) for i in range(0, len(dsml_sample), 7)) + flt2.flush()
        self.assertEqual(vis2.strip(), "加速中\n\n好了")

        norm = _normalize_usage({"prompt_tokens": 2000, "completion_tokens": 100, "prompt_cache_hit_tokens": 1800})
        self.assertEqual(norm["cache_hit_tokens"], 1800)
        self.assertEqual(norm["cache_miss_tokens"], 200)

        # Bare-metal pure-Python ARM Thumb-1 SysTick firmware compiler (zero Keil/GCC required!)
        from probepilot.mcu.firmware_gen import compile_stm32_sequence_firmware

        fw = compile_stm32_sequence_firmware(
            mcu_part="STM32H743VIT6",
            pins=[{"name": "PE9", "active_level": "low"}, {"name": "PE10", "active_level": "low"}],
            frames=[
                {"states": {"PE9": True, "PE10": False}, "duration_ms": 350},
                {"states": {"PE9": False, "PE10": True}, "duration_ms": 350},
            ],
        )
        self.assertTrue(fw["ok"])
        self.assertEqual(fw["series"], "h7")
        self.assertEqual(fw["flash_base"], "0x08000000")
        self.assertEqual(fw["reset_vector"], "0x08000011")
        self.assertIn(":020000040800F2", fw["hex_text"])
        self.assertIn(":00000001FF", fw["hex_text"])
        stop_live_swd_blink()


if __name__ == "__main__":
    unittest.main()
