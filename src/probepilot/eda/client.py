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

    def highlight_designators_in_eda(
        self,
        project_path: str | Path,
        designators: list[str],
        keep_open: bool = False,
    ) -> dict[str, Any]:
        """Safely open a CLI-owned EDA session, locate and select target designators, and report result."""
        norm_path = Path(project_path).resolve()
        if not str(norm_path).isascii() or " " in str(norm_path):
            return {
                "ok": False,
                "reason": "路径含中文或空格，CLI 交互要求纯英文无空格路径；请使用桌面内嵌高精度 PCB 坐标视图引导。",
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

        js_code = r"""
        async ({ designators }) => {
          await eda.dmt_Project.waitForReady?.();
          const boards = (await eda.dmt_Board.getAllBoardsInfo?.()) || [];
          let matchedIds = [];
          if (boards.length > 0 && boards[0]?.pcb?.uuid) {
            await eda.dmt_EditorControl.openDocument(boards[0].pcb.uuid);
            const comps = (await eda.pcb_PrimitiveComponent.getAll?.()) || [];
            for (const c of comps) {
              const des = c.getState_Designator ? c.getState_Designator() : (c.designator || '');
              if (designators.includes(String(des))) {
                const pid = c.getState_PrimitiveId ? c.getState_PrimitiveId() : c.primitiveId;
                if (pid) matchedIds.push(pid);
              }
            }
            if (matchedIds.length > 0 && eda.pcb_SelectControl?.doSelectPrimitives) {
              await eda.pcb_SelectControl.doSelectPrimitives(matchedIds);
              if (eda.dmt_EditorControl?.zoomToSelectedPrimitives) {
                await eda.dmt_EditorControl.zoomToSelectedPrimitives();
              }
            }
          }
          return { matchedCount: matchedIds.length, matchedIds };
        }
        """
        try:
            res = self.invoke(session_id, js_code, args={"designators": designators}, timeout_ms=30000)
            return {
                "ok": res.ok,
                "session_id": session_id,
                "designators": designators,
                "value": res.value,
                "error": res.error,
            }
        finally:
            if not keep_open:
                try:
                    self.close_session(session_id, destroy=True)
                except Exception:
                    pass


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
