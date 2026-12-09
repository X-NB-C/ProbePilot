"""Official EasyEDA Pro CLI (`lceda-pro` / `easyeda-pro`) bridge for ProbePilot."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class CliDetection:
    executable: str | None
    edition: str | None
    found: bool


@dataclass(slots=True)
class CliResult:
    ok: bool
    value: Any = None
    error: dict[str, Any] | None = None
    logs: list[Any] | None = None
    duration_ms: int | None = None
    raw_stdout: str = ""
    raw_stderr: str = ""
    returncode: int = 0


def detect_lceda_cli(explicit_path: str | None = None) -> CliDetection:
    """Locate `lceda-pro` (mainland) or `easyeda-pro` (international) without launching the editor."""
    if explicit_path:
        p = Path(explicit_path)
        if p.exists():
            edition = "mainland" if "lceda" in p.name.lower() else "international"
            return CliDetection(executable=str(p), edition=edition, found=True)

    for candidate, edition in (("lceda-pro", "mainland"), ("easyeda-pro", "international")):
        resolved = shutil.which(candidate)
        if resolved:
            return CliDetection(executable=resolved, edition=edition, found=True)

    env_path = os.environ.get("LCEDA_PRO_CLI") or os.environ.get("EASYEDA_PRO_CLI")
    if env_path and Path(env_path).exists():
        p = Path(env_path)
        edition = "mainland" if "lceda" in p.name.lower() else "international"
        return CliDetection(executable=str(p), edition=edition, found=True)

    common_paths = [
        Path("C:/Program Files/LCEDA-Pro/lceda-pro.exe"),
        Path("C:/Program Files/EasyEDA-Pro/easyeda-pro.exe"),
        Path("D:/LCEDA/lceda-pro/lceda-pro.exe"),
        Path("D:/LCEDA-Pro/lceda-pro.exe"),
    ]
    for p in common_paths:
        if p.exists():
            edition = "mainland" if "lceda" in p.name.lower() else "international"
            return CliDetection(executable=str(p), edition=edition, found=True)

    return CliDetection(executable=None, edition=None, found=False)


class EasyEdaCliClient:
    """Safe subprocess wrapper around the official EasyEDA Pro CLI (`--ext-uuid eda`)."""

    def __init__(self, executable: str | None = None) -> None:
        detection = detect_lceda_cli(executable)
        if not detection.found or not detection.executable:
            raise FileNotFoundError(
                "未检测到嘉立创EDA专业版 CLI（lceda-pro / easyeda-pro）。"
                "请安装 V4.1.70+ 客户端或通过环境变量 LCEDA_PRO_CLI 指定路径。"
            )
        self.executable = detection.executable
        self.edition = detection.edition

    def run(self, args: list[str], timeout_sec: float = 60.0) -> CliResult:
        """Execute a CLI subcommand and parse the uniform JSON response envelope."""
        proc = subprocess.run(
            [self.executable, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            env=os.environ.copy(),
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()

        parsed = _extract_json_envelope(stdout)
        if parsed is not None:
            return CliResult(
                ok=bool(parsed.get("ok", False)),
                value=parsed.get("value"),
                error=parsed.get("error"),
                logs=parsed.get("logs"),
                duration_ms=parsed.get("durationMs"),
                raw_stdout=stdout,
                raw_stderr=stderr,
                returncode=proc.returncode,
            )

        return CliResult(
            ok=proc.returncode == 0 and bool(stdout),
            value=stdout or None,
            error={"code": "NON_JSON_OUTPUT", "message": stderr or stdout} if proc.returncode != 0 else None,
            raw_stdout=stdout,
            raw_stderr=stderr,
            returncode=proc.returncode,
        )

    def doctor(self) -> CliResult:
        return self.run(["doctor"], timeout_sec=15.0)

    def mode_query(self) -> CliResult:
        return self.run(["mode", "query"], timeout_sec=15.0)

    def session_list(self) -> CliResult:
        return self.run(["session", "list"], timeout_sec=15.0)

    def format_validate(
        self,
        file_path: str | Path,
        lenient: bool = False,
        max_problems: int = 50,
    ) -> CliResult:
        norm_path = str(Path(file_path).resolve()).replace("\\", "/")
        cmd = ["format", "validate", "--file", norm_path, "--max-problems", str(max_problems)]
        if lenient:
            cmd.extend(["--lenient", "true"])
        return self.run(cmd, timeout_sec=30.0)

    def open_project(self, project_path: str | Path, headless: bool = False) -> CliResult:
        norm_path = str(Path(project_path).resolve()).replace("\\", "/")
        cmd = ["open", "--path", norm_path]
        if headless:
            cmd.extend(["--headless", "true"])
        return self.run(cmd, timeout_sec=60.0)

    def close_session(self, session_id: str, destroy: bool = True) -> CliResult:
        cmd = ["session", "close", "--session", session_id]
        if destroy:
            cmd.append("--destroy")
        return self.run(cmd, timeout_sec=30.0)

    def invoke(
        self,
        session_id: str,
        code: str,
        args: dict[str, Any] | None = None,
        timeout_ms: int = 60000,
    ) -> CliResult:
        cmd = [
            "invoke",
            "--session",
            session_id,
            "--ext-uuid",
            "eda",
            "--timeout",
            str(timeout_ms),
            "--code",
            code,
        ]
        if args is not None:
            cmd.extend(["--args", json.dumps(args, ensure_ascii=False)])
        return self.run(cmd, timeout_sec=max(timeout_ms / 1000.0 + 10.0, 30.0))

    def list_alive_sessions(self) -> list[dict[str, Any]]:
        """Return currently alive EasyEDA Pro sessions (both user-opened and CLI-opened)."""
        res = self.session_list()
        if not res.ok or not isinstance(res.value, list):
            return []
        return [s for s in res.value if isinstance(s, dict) and s.get("status") == "alive"]

    def _find_matching_session(self, project_path: str | Path) -> tuple[str | None, bool]:
        """Return `(session_id, is_existing_session)` matching `project_path` if already open."""
        target = Path(project_path).resolve()
        target_str = str(target).replace("\\", "/").lower()
        target_dir = str(target.parent if target.is_file() else target).replace("\\", "/").lower()

        for s in self.list_alive_sessions():
            sp = str(s.get("path") or "").replace("\\", "/").lower()
            if not sp:
                continue
            sp_dir = sp.rsplit("/", 1)[0] if sp.endswith(".eprj3") else sp.rstrip("/")
            if sp == target_str or sp_dir == target_dir:
                sid = str(s.get("sessionId") or "")
                if sid:
                    return sid, True
        return None, False

    @staticmethod
    def _js_resolve_board_snippet(target_pcb_uuid: str | None = None, target_board_name: str | None = None) -> str:
        """Build JS helper that resolves the exact target board in multi-board EasyEDA Pro projects."""
        u_json = json.dumps(str(target_pcb_uuid or ""), ensure_ascii=False)
        n_json = json.dumps(str(target_board_name or ""), ensure_ascii=False)
        return f"""
const __targetPcbUuid = {u_json};
const __targetBoardName = {n_json};
const __normName = (s) => String(s || '')
  .replace(/^ProDoc_/i, '')
  .replace(/_\\d{{4}}-\\d{{2}}-\\d{{2}}$/, '')
  .replace(/[（）()\\s_\\-]+/g, '')
  .toLowerCase();
const boards = (await eda.dmt_Board.getAllBoardsInfo()) || [];
const curBoard = (await eda.dmt_Board?.getCurrentBoardInfo?.()) || null;
let targetBoard = null;
if (__targetPcbUuid) {{
  targetBoard = boards.find(b => b?.pcb?.uuid === __targetPcbUuid) || null;
}}
if (!targetBoard && __targetBoardName) {{
  const want = __normName(__targetBoardName);
  if (want) {{
    targetBoard =
      boards.find(b => __normName(b?.name) === want || __normName(b?.pcb?.name) === want) ||
      boards.find(b => __normName(b?.name).includes(want) || want.includes(__normName(b?.name))) ||
      null;
  }}
}}
if (!targetBoard && curBoard?.pcb?.uuid) {{
  targetBoard = boards.find(b => b?.pcb?.uuid === curBoard.pcb.uuid) || curBoard;
}}
if (!targetBoard) {{
  targetBoard = boards[0] || null;
}}
"""

    def dump_live_session_board(self, session_id: str) -> dict[str, Any]:
        """Extract all PCB components, attributes, and exact pad coordinates/nets from the currently active board in EasyEDA Pro."""
        js_code = (
            "const proj = (await eda.dmt_Project.getCurrentProjectInfo?.()) || {};\n"
            + self._js_resolve_board_snippet(None, None)
            + """
if (!targetBoard || !targetBoard?.pcb?.uuid) {
  return { ok: false, reason: '当前打开的工程中未找到 PCB 文档' };
}
await eda.dmt_EditorControl.openDocument(targetBoard.pcb.uuid);
const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
const out = [];
for (const c of comps) {
  const pid = c.getState_PrimitiveId?.() || '';
  const des = String(c.getState_Designator?.() || '').trim();
  if (!des) continue;
  let pins = [];
  try {
    const rawPins = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
    pins = rawPins.map(p => ({
      padId: p.getState_PrimitiveId?.() || '',
      padNumber: String(p.getState_PadNumber?.() || ''),
      net: String(p.getState_Net?.() || ''),
      x: p.getState_X?.(),
      y: p.getState_Y?.(),
    }));
  } catch (e) {}
  out.push({
    pid,
    designator: des,
    uniqueId: c.getState_UniqueId?.() || '',
    x: c.getState_X?.(),
    y: c.getState_Y?.(),
    angle: c.getState_Rotation?.() || 0,
    layer: c.getState_Layer?.() || 1,
    manufacturer: c.getState_Manufacturer?.() || '',
    mpn: c.getState_ManufacturerId?.() || '',
    lcsc: c.getState_SupplierId?.() || '',
    addIntoBom: c.getState_AddIntoBom ? Boolean(c.getState_AddIntoBom()) : true,
    other: c.getState_OtherProperty?.() || {},
    pins,
  });
}
return {
  ok: true,
  project_name: targetBoard?.name || proj.friendlyName || proj.name || 'EasyEDA Live Board',
  pcb_uuid: targetBoard?.pcb?.uuid || '',
  components: out,
};
"""
        )
        res = self.invoke(session_id, js_code, timeout_ms=30000)
        if not res.ok or not isinstance(res.value, dict) or not res.value.get("ok"):
            return {"ok": False, "reason": str(res.error or (res.value if isinstance(res.value, dict) else "读取实时工程失败"))}
        return res.value

    def highlight_designators_in_eda(
        self,
        project_path: str | Path,
        designators: list[str],
        red_probe: dict[str, Any] | None = None,
        black_probe: dict[str, Any] | None = None,
        keep_open: bool = True,
        session_id: str | None = None,
        auto_open: bool = False,
        view_mode: str = "2d",
        layer_id: int = 1,
        target_pcb_uuid: str | None = None,
        target_board_name: str | None = None,
    ) -> dict[str, Any]:
        """Select, zoom, and highlight on 2D PCB (red/cyan pad rings) OR fly WebGPU 3D camera straight onto the target pad."""
        reused = bool(session_id)
        if not session_id:
            norm_path = Path(project_path).resolve()
            session_id, reused = self._find_matching_session(norm_path)
            if not session_id:
                if not auto_open:
                    return {
                        "ok": False,
                        "reason": "当前工程尚未在嘉立创EDA中打开（已仅在软件内高亮，不会擅自弹出陌生工程窗口）。",
                        "designators": designators,
                    }
                if norm_path.suffix.lower() in (".epro", ".epro2"):
                    return {
                        "ok": False,
                        "reason": "`.epro`/`.epro2` 离线包不支持 CLI 直接弹窗打开。请先在嘉立创EDA专业版中打开此工程，再点击顶部「⚡ 同步当前EDA工程」即可全功能联动高亮！",
                        "designators": designators,
                    }
                if not str(norm_path).isascii() or " " in str(norm_path):
                    return {
                        "ok": False,
                        "reason": "该工程尚未在嘉立创EDA中打开且路径含中文/空格。请先在嘉立创EDA专业版中打开此工程，再点击联动高亮即可实时定位！",
                        "designators": designators,
                    }
                opened = self.open_project(norm_path, headless=False)
                if not opened.ok or not isinstance(opened.value, dict):
                    return {
                        "ok": False,
                        "reason": f"无法通过 CLI 打开工程: {opened.error}",
                        "designators": designators,
                    }
                session_id = str(opened.value.get("sessionId") or opened.value.get("id") or "")
                if not session_id:
                    return {"ok": False, "reason": "未获取到有效 CLI sessionId", "designators": designators}

        # Zero-flicker 3D WebGPU camera fly-to mode (v4.1.118+ pcb_3DPreview.setCamera)
        if str(view_mode).lower() == "3d":
            des_json = json.dumps([str(d) for d in designators if d], ensure_ascii=False)
            red_json = json.dumps(red_probe, ensure_ascii=False)
            js_3d = f"""
const targetDes = {des_json};
const redProbe = {red_json};
let tx = redProbe && typeof redProbe.x === 'number' ? redProbe.x : null;
let ty = redProbe && typeof redProbe.y === 'number' ? redProbe.y : null;
let layer = {int(layer_id or 1)};
let label = redProbe && redProbe.designator ? (redProbe.designator + '.' + (redProbe.pad || '1')) : (targetDes[0] || '');

function find3dTab(node) {{
  if (!node) return null;
  if (Array.isArray(node.tabs)) {{
    const hit = node.tabs.find(t => t.documentType === 15 || (t.icon?.iconClassName || '').includes('3d'));
    if (hit) return hit;
  }}
  if (Array.isArray(node.children)) {{
    for (const ch of node.children) {{
      const hit = find3dTab(ch);
      if (hit) return hit;
    }}
  }}
  return null;
}}

const tree = await eda.dmt_EditorControl.getSplitScreenTree?.();
let tab3d = find3dTab(tree);
let tab3dId = tab3d ? tab3d.tabId : null;

if (tx === null || ty === null || !tab3dId) {{
  {self._js_resolve_board_snippet(target_pcb_uuid, target_board_name)}
  if (!targetBoard || !targetBoard?.pcb?.uuid) return {{ ok: false, reason: '未找到 PCB 文档' }};
  const pcbTabId = await eda.dmt_EditorControl.openDocument(targetBoard.pcb.uuid);
  if (tx === null || ty === null) {{
    const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
    const c = comps.find(x => targetDes.includes(String(x.getState_Designator?.() || '')));
    if (c) {{
      tx = c.getState_X?.();
      ty = c.getState_Y?.();
      layer = c.getState_Layer?.() || 1;
      label = c.getState_Designator?.() || label;
    }}
  }}
  if (!tab3dId) {{
    tab3dId = await eda.dmt_EditorControl.openPcb3DPreview(pcbTabId);
    if (tab3dId && eda.dmt_EditorControl.waitForDocumentReady) {{
      await Promise.race([
        eda.dmt_EditorControl.waitForDocumentReady(tab3dId),
        new Promise(r => setTimeout(r, 4000))
      ]);
    }} else {{
      await new Promise(r => setTimeout(r, 1000));
    }}
  }}
}}

if (!tab3dId) return {{ ok: false, reason: '无法打开 3D 预览标签页' }};
await eda.dmt_EditorControl.activateDocument(tab3dId);
if (typeof tx !== 'number' || typeof ty !== 'number') {{
  return {{ ok: false, reason: '缺少目标器件坐标，无法定位 3D 相机' }};
}}

const zSign = layer === 2 ? -1 : 1;
const camRes = await Promise.race([
  eda.pcb_3DPreview.setCamera({{
    target: {{ x: tx, y: ty, z: 31 * zSign }},
    position: {{ x: tx, y: ty - 320 * zSign, z: 900 * zSign }},
    up: {{ x: 0, y: 1, z: 0 }},
    scale: 0.85,
    isOrth: false
  }}).then(() => 'OK'),
  new Promise(r => setTimeout(() => r('TIMEOUT'), 4000))
]);
if (camRes !== 'OK') {{
  return {{ ok: false, reason: '3D 预览引擎仍在初始化，请等待 2 秒后再点一次' }};
}}

return {{
  ok: true,
  mode: '3d',
  tab3dId,
  layer,
  x: tx,
  y: ty,
  redPin: redProbe ? {{ designator: redProbe.designator, padNumber: redProbe.pad || '1', net: redProbe.net || '', x: tx, y: ty }} : null,
  matchedCount: 1,
  matchedDesignators: targetDes,
  markerOk: true
}};
"""
            res3d = self.invoke(session_id, js_3d, timeout_ms=25000)
            return {
                "ok": res3d.ok and isinstance(res3d.value, dict) and bool(res3d.value.get("ok", True)),
                "reused_live_session": reused,
                "session_id": session_id,
                "designators": designators,
                "mode": "3d",
                "value": res3d.value,
                "error": res3d.error,
            }

        # Embed arguments directly into top-level async script body (verified on EasyEDA Pro V4.1.126)
        des_json = json.dumps([str(d) for d in designators if d], ensure_ascii=False)
        red_json = json.dumps(red_probe, ensure_ascii=False)
        blk_json = json.dumps(black_probe, ensure_ascii=False)
        js_code = f"""
const targetDes = {des_json};
const redProbe = {red_json};
const blackProbe = {blk_json};
{self._js_resolve_board_snippet(target_pcb_uuid, target_board_name)}
if (!targetBoard || !targetBoard?.pcb?.uuid) {{
  return {{ matchedCount: 0, reason: '工程中未找到 PCB 文档' }};
}}
const tabId = await eda.dmt_EditorControl.openDocument(targetBoard.pcb.uuid);
await eda.dmt_EditorControl.removeIndicatorMarkers(tabId);
if (eda.pcb_Net?.unhighlightAllNets) {{
  try {{ await eda.pcb_Net.unhighlightAllNets(); }} catch (_) {{}}
}}
await eda.pcb_SelectControl.clearSelected();

const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
const compMap = new Map();
for (const c of comps) {{
  const d = String(c.getState_Designator ? c.getState_Designator() : '');
  if (d) compMap.set(d, c);
}}

async function resolvePin(probe) {{
  if (!probe || !probe.designator) return null;
  const c = compMap.get(String(probe.designator));
  if (!c) return null;
  const cPid = c.getState_PrimitiveId ? c.getState_PrimitiveId() : null;
  if (!cPid) return null;
  const pins = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(cPid)) || [];
  let chosen = null;
  if (probe.pad != null && String(probe.pad) !== '') {{
    chosen = pins.find(p => String(p.getState_PadNumber?.() || '') === String(probe.pad));
  }}
  if (!chosen && probe.net) {{
    chosen = pins.find(p => String(p.getState_Net?.() || '') === String(probe.net));
  }}
  if (!chosen && pins.length > 0) chosen = pins[0];
  if (!chosen) return null;
  return {{
    designator: String(probe.designator),
    padNumber: String(chosen.getState_PadNumber?.() || probe.pad || ''),
    net: String(chosen.getState_Net?.() || probe.net || ''),
    padId: chosen.getState_PrimitiveId?.() || null,
    compId: cPid,
    x: chosen.getState_X?.(),
    y: chosen.getState_Y?.(),
  }};
}}

const redPin = await resolvePin(redProbe);
const blackPin = await resolvePin(blackProbe);

// Stage 1: Whole-board overview (1.4s pulsing beacon) -> Silky 16-frame Google-Earth fly-in zoom -> High-contrast pad lock!
let bounds = null;
let zoomIds = [];
if (redPin && redPin.compId) zoomIds.push(redPin.compId);
if (blackPin && blackPin.compId && !zoomIds.includes(blackPin.compId)) zoomIds.push(blackPin.compId);
if (zoomIds.length === 0) {{
  for (const d of targetDes) {{
    const c = compMap.get(d);
    const pid = c?.getState_PrimitiveId?.();
    if (pid) zoomIds.push(pid);
  }}
}}

const hasRed = Boolean(redPin && typeof redPin.x === 'number' && typeof redPin.y === 'number');
const hasBlk = Boolean(blackPin && typeof blackPin.x === 'number' && typeof blackPin.y === 'number');

if (hasRed && eda.dmt_EditorControl.zoomToAllPrimitives && eda.dmt_EditorControl.zoomTo) {{
  const rx = redPin.x, ry = redPin.y;
  const bx = hasBlk ? blackPin.x : rx;
  const by = hasBlk ? blackPin.y : ry;
  const midX = hasBlk ? (rx + bx) / 2 : rx;
  const midY = hasBlk ? (ry + by) / 2 : ry;
  const pairDist = hasBlk ? Math.hypot(rx - bx, ry - by) : 120;

  // Measure full board & calibrate exact scale constant at full-board scale (~2.5, zero visual flash!)
  const bFull = await eda.dmt_EditorControl.zoomToAllPrimitives(tabId);
  const fullCx = (bFull.left + bFull.right) / 2;
  const fullCy = (bFull.bottom + bFull.top) / 2;
  const fullW = Math.max(bFull.right - bFull.left, 200);
  const zRef = await eda.dmt_EditorControl.zoomTo(fullCx, fullCy, 2.5, tabId);
  const wAtRefMil = zRef && typeof zRef.right === 'number' ? Math.max((zRef.right - zRef.left) * 10, 50) : fullW;
  const scaleConst = wAtRefMil * 2.5;
  const fullScale = Math.max(0.4, scaleConst / fullW);
  const targetWidthMil = Math.max(pairDist * 3.4, 420);
  const targetScale = Math.max(fullScale * 2.0, Math.min(scaleConst / targetWidthMil, 55));

  // Hold whole-board overview for ~1.3s with 2 crisp pulsing beacons so engineer clearly sees global location!
  await eda.dmt_EditorControl.zoomTo(fullCx, fullCy, fullScale, tabId);
  for (let p = 0; p < 2; p++) {{
    await eda.dmt_EditorControl.removeIndicatorMarkers(tabId);
    const rPulse = 175 + p * 85;
    await eda.dmt_EditorControl.generateIndicatorMarkers(
      [
        {{ type: 'circle', x: midX, y: midY, r: rPulse }},
        {{ type: 'circle', x: midX, y: midY, r: rPulse * 0.55 }},
        {{ type: 'circle', x: midX, y: midY, r: 44 }},
      ],
      {{ r: 255, g: 36, b: 36, alpha: 1 }},
      8,
      false,
      tabId
    );
    await new Promise(r => setTimeout(r, 650));
  }}

  // Stage 2: Smooth 5-frame exponential fly-in zoom (natural glide from full board into both target pads!)
  await eda.dmt_EditorControl.removeIndicatorMarkers(tabId);
  const frames = 5;
  for (let i = 1; i <= frames; i++) {{
    const t = i / frames;
    const ease = t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
    const s = fullScale * Math.pow(targetScale / fullScale, ease);
    const panEase = 1 - Math.pow(1 - t, 3);
    const cx = fullCx + (midX - fullCx) * panEase;
    const cy = fullCy + (midY - fullCy) * panEase;
    bounds = await eda.dmt_EditorControl.zoomTo(cx, cy, s, tabId);
  }}
}} else if (zoomIds.length > 0) {{
  await eda.pcb_SelectControl.clearSelected();
  await eda.pcb_SelectControl.doSelectPrimitives(zoomIds);
  bounds = await eda.dmt_EditorControl.zoomToSelectedPrimitives(tabId);
}}

// Stage 3: High-contrast pad differentiation!
// - RED probe pad: bold double-circle + '+' symbol + 2x bright-white pad blink & locked solid highlight!
// - BLACK GND pad: bold square frame + '-' symbol (unselected dark copper -> instant visual contrast vs bright RED pad!)
let redMarkerOk = false;
let blackMarkerOk = false;
const pairDist2 = (hasRed && hasBlk) ? Math.hypot(redPin.x - blackPin.x, redPin.y - blackPin.y) : 140;
const rOuter = Math.max(26, Math.min(pairDist2 * 0.22, 54));
const rInner = Math.max(12, rOuter * 0.45);
const sym = Math.max(16, rOuter * 0.5);

if (hasRed) {{
  const rx = redPin.x, ry = redPin.y;
  const plusX = rx + rOuter + sym * 1.15;
  const plusY = ry + rOuter * 0.65;
  redMarkerOk = await eda.dmt_EditorControl.generateIndicatorMarkers(
    [
      {{ type: 'circle', x: rx, y: ry, r: rOuter }},
      {{ type: 'circle', x: rx, y: ry, r: rOuter + 6 }},
      {{ type: 'circle', x: rx, y: ry, r: rInner }},
      {{ type: 'line', startX: plusX - sym, startY: plusY, endX: plusX + sym, endY: plusY }},
      {{ type: 'line', startX: plusX, startY: plusY - sym, endX: plusX, endY: plusY + sym }},
    ],
    {{ r: 255, g: 36, b: 36, alpha: 1 }},
    8,
    false,
    tabId
  );
}}
if (hasBlk) {{
  const bx = blackPin.x, by = blackPin.y;
  const minusX = bx + rOuter + sym * 1.15;
  const minusY = by - rOuter * 0.65;
  blackMarkerOk = await eda.dmt_EditorControl.generateIndicatorMarkers(
    [
      {{ type: 'rectangle', left: bx - rOuter, right: bx + rOuter, top: by + rOuter, bottom: by - rOuter }},
      {{ type: 'rectangle', left: bx - rOuter - 5, right: bx + rOuter + 5, top: by + rOuter + 5, bottom: by - rOuter - 5 }},
      {{ type: 'line', startX: minusX - sym, startY: minusY, endX: minusX + sym, endY: minusY }},
    ],
    {{ r: 0, g: 220, b: 255, alpha: 1 }},
    8,
    false,
    tabId
  );
}}

let selOk = true;
if (redPin && redPin.padId) {{
  for (let b = 0; b < 2; b++) {{
    await eda.pcb_SelectControl.doSelectPrimitives([redPin.padId]);
    await new Promise(r => setTimeout(r, 170));
    await eda.pcb_SelectControl.clearSelected();
    await new Promise(r => setTimeout(r, 120));
  }}
  selOk = await eda.pcb_SelectControl.doSelectPrimitives([redPin.padId]);
}}

return {{
  tabId,
  matchedCount: zoomIds.length,
  matchedDesignators: targetDes,
  redPin,
  blackPin,
  selOk,
  markerOk: redMarkerOk || blackMarkerOk,
  redMarkerOk,
  blackMarkerOk,
  bounds
}};
"""
        try:
            res = self.invoke(session_id, js_code, timeout_ms=25000)
            return {
                "ok": res.ok,
                "reused_live_session": reused,
                "session_id": session_id,
                "designators": designators,
                "value": res.value,
                "error": res.error,
            }
        finally:
            if not reused and not keep_open:
                try:
                    self.close_session(session_id, destroy=True)
                except Exception:
                    pass

    def capture_pcb_canvas_image(
        self,
        project_path: str | Path,
        session_id: str | None = None,
        target_pcb_uuid: str | None = None,
        target_board_name: str | None = None,
    ) -> dict[str, Any]:
        """Capture the real 2D rendered PCB PNG image and exact mil-coordinate bounds from EasyEDA Pro."""
        if not session_id:
            norm_path = Path(project_path).resolve()
            session_id, _ = self._find_matching_session(norm_path)
        if not session_id:
            return {
                "ok": False,
                "reason": "未在嘉立创EDA客户端中检测到该工程的打开窗口（可先在嘉立创EDA中打开此工程，再点「同步当前EDA工程」）。",
            }

        js_code = (
            self._js_resolve_board_snippet(target_pcb_uuid, target_board_name)
            + """
if (!targetBoard || !targetBoard?.pcb?.uuid) {
  return { ok: false, reason: '工程中未找到 PCB 文档' };
}
const tabId = await eda.dmt_EditorControl.openDocument(targetBoard.pcb.uuid);
await eda.dmt_EditorControl.removeIndicatorMarkers(tabId);
if (eda.pcb_Net?.unhighlightAllNets) {
  try { await eda.pcb_Net.unhighlightAllNets(); } catch (_) {}
}
await eda.pcb_SelectControl.clearSelected();
const bounds = await eda.dmt_EditorControl.zoomToAllPrimitives(tabId);
await new Promise(r => setTimeout(r, 500));
const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId);
if (!blob) return { ok: false, reason: '未能获取画布图像' };
const buf = new Uint8Array(await blob.arrayBuffer());
let binary = '';
const chunk = 0x8000;
for (let i = 0; i < buf.length; i += chunk) {
  binary += String.fromCharCode.apply(null, buf.subarray(i, i + chunk));
}
const b64 = btoa(binary);
return { ok: true, mime: blob.type || 'image/png', size: buf.length, bounds, board_name: targetBoard?.name || '', data_url: 'data:' + (blob.type || 'image/png') + ';base64,' + b64 };
"""
        )
        res = self.invoke(session_id, js_code, timeout_ms=25000)
        if not res.ok or not isinstance(res.value, dict) or not res.value.get("ok"):
            return {"ok": False, "reason": str(res.error or (res.value if isinstance(res.value, dict) else "截图失败"))}
        return res.value


def _extract_json_envelope(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    if isinstance(data, dict):
                        return data
                except json.JSONDecodeError:
                    continue
        return None
