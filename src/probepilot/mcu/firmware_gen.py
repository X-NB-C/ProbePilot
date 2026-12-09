"""Pure-Python bare-metal ARM Cortex-M Thumb-1 firmware compiler & Intel HEX emitter.

Allows ProbePilot's AI Hardware Agent to synthesize, compile, and flash REAL standalone
STM32 multi-pin LED sequence firmware (running lights, SOS Morse, binary counters, custom
timings) directly into internal Flash via SWD — with ZERO external Keil/GCC toolchain required!

Uses standard ARMv6-M/ARMv7-M 16-bit Thumb instructions + Cortex-M SysTick (0xE000E010)
so timing is exact (1.000 ms ticks using post-reset HSI) across STM32H7, STM32F4, and STM32F1.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

from probepilot.mcu.controller import _parse_stm32_pin, _stm32_gpio_regs, _stm32_series


_FLASH_BASE = 0x08000000


def _series_defaults(series: str) -> tuple[int, int]:
    """Return (initial_sp, post_reset_hsi_hz) for STM32 family."""
    if series == "h7":
        return 0x24010000, 64_000_000  # AXI SRAM + 64 MHz HSI
    if series == "f4":
        return 0x20010000, 16_000_000  # SRAM1 + 16 MHz HSI
    return 0x20004000, 8_000_000       # STM32F1 SRAM + 8 MHz HSI


def _thumb_b_cond(cond: int, pc_addr: int, target_addr: int) -> int:
    """Encode 16-bit Thumb conditional branch B<cond> (offset = target - (pc + 4))."""
    off = target_addr - (pc_addr + 4)
    if off % 2 != 0 or not (-256 <= off <= 254):
        raise ValueError(f"Conditional branch out of range: {off}")
    imm8 = (off >> 1) & 0xFF
    return 0xD000 | ((cond & 0xF) << 8) | imm8


def _thumb_b_uncond(pc_addr: int, target_addr: int) -> int:
    """Encode 16-bit Thumb unconditional branch B (offset = target - (pc + 4))."""
    off = target_addr - (pc_addr + 4)
    if off % 2 != 0 or not (-2048 <= off <= 2046):
        raise ValueError(f"Unconditional branch out of range: {off}")
    imm11 = (off >> 1) & 0x7FF
    return 0xE000 | imm11


def _thumb_ldr_pc(rd: int, pc_addr: int, pool_addr: int) -> int:
    """Encode 16-bit Thumb PC-relative LDR Rd, [PC, #imm8*4]."""
    aligned_pc = (pc_addr + 4) & ~0x3
    delta = pool_addr - aligned_pc
    if delta < 0 or delta % 4 != 0 or delta > 1020:
        raise ValueError(f"Literal pool out of range: pc=0x{pc_addr:X} pool=0x{pool_addr:X} delta={delta}")
    return 0x4800 | ((rd & 0x7) << 8) | ((delta >> 2) & 0xFF)


def _encode_intel_hex(base_addr: int, data: bytes) -> str:
    """Encode raw binary bytes starting at `base_addr` into standard Intel HEX (I32HEX)."""
    lines: list[str] = []
    cur_upper = -1

    def _rec(reclen: int, addr16: int, rectype: int, payload: bytes) -> str:
        header = bytes([reclen, (addr16 >> 8) & 0xFF, addr16 & 0xFF, rectype]) + payload
        csum = (-sum(header)) & 0xFF
        return ":" + header.hex().upper() + f"{csum:02X}"

    for offset in range(0, len(data), 16):
        abs_addr = base_addr + offset
        upper = (abs_addr >> 16) & 0xFFFF
        if upper != cur_upper:
            cur_upper = upper
            lines.append(_rec(2, 0, 4, struct.pack(">H", upper)))
        chunk = data[offset : offset + 16]
        lines.append(_rec(len(chunk), abs_addr & 0xFFFF, 0, chunk))

    lines.append(":00000001FF")
    return "\n".join(lines) + "\n"


def compile_stm32_sequence_firmware(
    mcu_part: str,
    pins: list[dict[str, Any]],
    frames: list[dict[str, Any]],
    output_hex_path: str | Path | None = None,
) -> dict[str, Any]:
    """Compile a multi-pin LED sequence into a real bare-metal Cortex-M Intel `.hex` image.

    Each pin dict: `{"name": "PE9", "active_level": "low"}`
    Each frame dict: `{"states": {"PE9": True, "PE10": False}, "duration_ms": 500}`
    """
    if not pins or not frames:
        raise ValueError("pins 与 frames 均不能为空")

    series = _stm32_series(mcu_part)
    init_sp, hsi_hz = _series_defaults(series)
    syst_reload = (hsi_hz // 1000) - 1  # Exact 1.000 ms SysTick period

    # Resolve all pins & group per-port registers
    pin_meta: dict[str, dict[str, Any]] = {}
    ports_used: dict[str, dict[str, Any]] = {}
    for p in pins:
        pname = str(p.get("name") or "").strip().upper()
        parsed = _parse_stm32_pin(pname)
        if not parsed:
            raise ValueError(f"无法识别 STM32 引脚名: {pname}")
        port_letter, bit = parsed
        active_level = str(p.get("active_level") or "low").strip().lower()
        regs = _stm32_gpio_regs(mcu_part, port_letter)
        pin_meta[pname] = {
            "port": port_letter,
            "bit": bit,
            "active_level": active_level,
            "regs": regs,
        }
        ports_used.setdefault(port_letter, {"regs": regs, "bits": []})["bits"].append(bit)

    # 1. Build INIT_TABLE: list of (addr, clear_mask, set_mask)
    init_entries: list[tuple[int, int, int]] = []

    # Configure SysTick for exact 1ms ticks: disable -> reload -> clear -> enable (CPU clk)
    init_entries.append((0xE000E010, 0xFFFFFFFF, 0x00000000))          # SYST_CSR = 0
    init_entries.append((0xE000E014, 0xFFFFFFFF, syst_reload))         # SYST_RVR = cpu_hz/1000 - 1
    init_entries.append((0xE000E018, 0xFFFFFFFF, 0x00000000))          # SYST_CVR = 0
    init_entries.append((0xE000E010, 0xFFFFFFFF, 0x00000005))          # SYST_CSR = ENABLE | CLKSOURCE

    # Enable RCC GPIO clocks & configure output push-pull for all used ports
    for port_letter, pinfo in sorted(ports_used.items()):
        regs = pinfo["regs"]
        bits = sorted(set(pinfo["bits"]))
        rcc_enr = int(regs["rcc_enr"])
        rcc_bit = int(regs["rcc_bit"])
        init_entries.append((rcc_enr, 0, 1 << rcc_bit))

        if regs["series"] in ("h7", "f4"):
            moder_clr = 0
            moder_set = 0
            otyper_clr = 0
            for b in bits:
                moder_clr |= 0b11 << (b * 2)
                moder_set |= 0b01 << (b * 2)  # General purpose output
                otyper_clr |= 1 << b          # Push-pull
            init_entries.append((int(regs["moder"]), moder_clr, moder_set))
            init_entries.append((int(regs["otyper"]), otyper_clr, 0))
        else:
            # STM32F1 CRL (bits 0..7) / CRH (bits 8..15): 0b0010 = Output 2MHz push-pull
            crl_clr = crl_set = crh_clr = crh_set = 0
            for b in bits:
                shift = (b % 8) * 4
                if b < 8:
                    crl_clr |= 0xF << shift
                    crl_set |= 0x2 << shift
                else:
                    crh_clr |= 0xF << shift
                    crh_set |= 0x2 << shift
            if crl_clr:
                init_entries.append((int(regs["crl"]), crl_clr, crl_set))
            if crh_clr:
                init_entries.append((int(regs["crh"]), crh_clr, crh_set))

    # Terminator for INIT_TABLE
    init_entries.append((0, 0, 0))

    # 2. Build FRAME_TABLE: list of (bsrr_addr, bsrr_val, delay_ms)
    # Multi-port frames emit 0ms writes for earlier ports and `duration_ms` on the last port!
    frame_entries: list[tuple[int, int, int]] = []
    for fr in frames[:64]:
        states = fr.get("states") or {}
        dur_ms = max(10, min(int(fr.get("duration_ms", 500)), 60_000))
        per_port_bsrr: dict[int, int] = {}
        for pname, pm in pin_meta.items():
            bsrr_addr = int(pm["regs"]["bsrr"])
            is_on = bool(states.get(pname, False))
            bit = pm["bit"]
            if pm["active_level"] == "low":
                mask = (1 << (bit + 16)) if is_on else (1 << bit)
            else:
                mask = (1 << bit) if is_on else (1 << (bit + 16))
            per_port_bsrr[bsrr_addr] = per_port_bsrr.get(bsrr_addr, 0) | mask

        items = list(per_port_bsrr.items())
        for idx, (bsrr_addr, bsrr_val) in enumerate(items):
            d = dur_ms if idx == len(items) - 1 else 0
            frame_entries.append((bsrr_addr, bsrr_val, d))

    # Terminator for FRAME_TABLE -> loops back to start!
    frame_entries.append((0, 0, 0))

    # 3. Assemble fixed-layout 16-bit Thumb code starting at 0x08000010
    # Vector table occupies 0x08000000 .. 0x0800000F (16 bytes)
    code_base = _FLASH_BASE + 0x10

    # Placeholder array of 16-bit halfwords with symbolic label offsets
    # Exact instruction sequence (32 halfwords = 64 bytes -> ends at 0x08000050, 4-byte aligned!):
    #   0: LDR r4, [pc, #pool_init]      ; r4 = INIT_TABLE_ADDR
    #   1: LDR r0, [r4, #0]              ; init_loop: addr
    #   2: CMP r0, #0
    #   3: BEQ main_start                ; -> idx 12
    #   4: LDR r1, [r4, #4]              ; clear_mask
    #   5: LDR r2, [r4, #8]              ; set_mask
    #   6: LDR r3, [r0, #0]              ; val = *addr
    #   7: BICS r3, r1                   ; val &= ~clear_mask
    #   8: ORRS r3, r2                   ; val |= set_mask
    #   9: STR r3, [r0, #0]              ; *addr = val
    #  10: LDR r3, [r0, #0]              ; read-back barrier
    #  11: ADDS r4, #12
    #  12: B init_loop                   ; -> idx 1
    #  13: LDR r6, [pc, #pool_syst]      ; main_start: r6 = 0xE000E010 (SYST_CSR)
    #  14: LDR r7, [pc, #pool_flag]      ; r7 = 0x00010000 (COUNTFLAG)
    #  15: LDR r5, [pc, #pool_frames]    ; frame_restart: r5 = FRAME_TABLE_ADDR
    #  16: LDR r0, [r5, #0]              ; frame_loop: bsrr_addr
    #  17: CMP r0, #0
    #  18: BEQ frame_restart             ; -> idx 15
    #  19: LDR r1, [r5, #4]              ; bsrr_val
    #  20: LDR r2, [r5, #8]              ; delay_ms
    #  21: STR r1, [r0, #0]              ; *bsrr_addr = bsrr_val
    #  22: ADDS r5, #12                  ; advance to next frame entry
    #  23: CMP r2, #0                    ; delay_ms == 0?
    #  24: BEQ frame_loop                ; -> idx 16
    #  25: MOVS r3, #0
    #  26: STR r3, [r6, #8]              ; SYST_CVR = 0 (reset counter & COUNTFLAG)
    #  27: LDR r3, [r6, #0]              ; ms_wait: read SYST_CSR
    #  28: TST r3, r7                    ; COUNTFLAG set?
    #  29: BEQ ms_wait                   ; -> idx 27
    #  30: SUBS r2, #1                   ; delay_ms--
    #  31: BNE ms_wait                   ; -> idx 27
    #  32: B frame_loop                  ; -> idx 16
    #  33: NOP                           ; pad to 4-byte boundary (34 halfwords = 68 bytes -> 0x08000054)

    pool_base = code_base + 34 * 2            # 0x08000054 (4-byte aligned!)
    pool_init = pool_base + 0                 # 0x08000054
    pool_syst = pool_base + 4                 # 0x08000058
    pool_flag = pool_base + 8                 # 0x0800005C
    pool_frames = pool_base + 12              # 0x08000060
    init_table_addr = pool_base + 16          # 0x08000064
    frame_table_addr = init_table_addr + len(init_entries) * 12

    def addr_of(idx: int) -> int:
        return code_base + idx * 2

    hw = [
        _thumb_ldr_pc(4, addr_of(0), pool_init),           # 0: LDR r4, =INIT_TABLE
        0x6820,                                            # 1: LDR r0, [r4, #0]
        0x2800,                                            # 2: CMP r0, #0
        _thumb_b_cond(0x0, addr_of(3), addr_of(13)),       # 3: BEQ main_start
        0x6861,                                            # 4: LDR r1, [r4, #4]
        0x68A2,                                            # 5: LDR r2, [r4, #8]
        0x6803,                                            # 6: LDR r3, [r0, #0]
        0x438B,                                            # 7: BICS r3, r1
        0x4313,                                            # 8: ORRS r3, r2
        0x6003,                                            # 9: STR r3, [r0, #0]
        0x6803,                                            # 10: LDR r3, [r0, #0] (barrier)
        0x340C,                                            # 11: ADDS r4, #12
        _thumb_b_uncond(addr_of(12), addr_of(1)),          # 12: B init_loop
        _thumb_ldr_pc(6, addr_of(13), pool_syst),          # 13: LDR r6, =0xE000E010
        _thumb_ldr_pc(7, addr_of(14), pool_flag),          # 14: LDR r7, =0x00010000
        _thumb_ldr_pc(5, addr_of(15), pool_frames),        # 15: LDR r5, =FRAME_TABLE
        0x6828,                                            # 16: LDR r0, [r5, #0]
        0x2800,                                            # 17: CMP r0, #0
        _thumb_b_cond(0x0, addr_of(18), addr_of(15)),      # 18: BEQ frame_restart
        0x6869,                                            # 19: LDR r1, [r5, #4]
        0x68AA,                                            # 20: LDR r2, [r5, #8]
        0x6001,                                            # 21: STR r1, [r0, #0]
        0x350C,                                            # 22: ADDS r5, #12
        0x2A00,                                            # 23: CMP r2, #0
        _thumb_b_cond(0x0, addr_of(24), addr_of(16)),      # 24: BEQ frame_loop
        0x2300,                                            # 25: MOVS r3, #0
        0x60B3,                                            # 26: STR r3, [r6, #8] (SYST_CVR = 0)
        0x6833,                                            # 27: LDR r3, [r6, #0] (SYST_CSR)
        0x423B,                                            # 28: TST r3, r7       (COUNTFLAG)
        _thumb_b_cond(0x0, addr_of(29), addr_of(27)),      # 29: BEQ ms_wait
        0x3A01,                                            # 30: SUBS r2, #1
        _thumb_b_cond(0x1, addr_of(31), addr_of(27)),      # 31: BNE ms_wait
        _thumb_b_uncond(addr_of(32), addr_of(16)),         # 32: B frame_loop
        0xBF00,                                            # 33: NOP (alignment)
    ]

    reset_vec = code_base | 1
    binary = bytearray()
    # Vector table
    binary += struct.pack("<IIII", init_sp, reset_vec, reset_vec, reset_vec)
    # Thumb code
    for insn in hw:
        binary += struct.pack("<H", insn)
    # Literal pool
    binary += struct.pack("<IIII", init_table_addr, 0xE000E010, 0x00010000, frame_table_addr)
    # INIT_TABLE
    for a, c_mask, s_mask in init_entries:
        binary += struct.pack("<III", a & 0xFFFFFFFF, c_mask & 0xFFFFFFFF, s_mask & 0xFFFFFFFF)
    # FRAME_TABLE
    for a, val, d_ms in frame_entries:
        binary += struct.pack("<III", a & 0xFFFFFFFF, val & 0xFFFFFFFF, d_ms & 0xFFFFFFFF)

    hex_text = _encode_intel_hex(_FLASH_BASE, bytes(binary))
    out_path_str = None
    if output_hex_path is not None:
        p = Path(output_hex_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(hex_text, encoding="ascii")
        out_path_str = str(p.resolve())

    return {
        "ok": True,
        "series": series,
        "flash_base": f"0x{_FLASH_BASE:08X}",
        "initial_sp": f"0x{init_sp:08X}",
        "reset_vector": f"0x{reset_vec:08X}",
        "hsi_hz": hsi_hz,
        "binary_bytes": len(binary),
        "frame_count": len(frames),
        "pins": sorted(pin_meta.keys()),
        "hex_path": out_path_str,
        "hex_text": hex_text,
    }
