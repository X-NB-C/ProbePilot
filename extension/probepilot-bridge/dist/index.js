/* ProbePilot Bridge Extension v0.3.0 for EasyEDA Pro (JLCEDA Pro)
 * - Draws REAL animated Red & Black multimeter probes DIRECTLY onto EasyEDA Pro's real PCB pads (0.01 mil precision)!
 * - Uses official eda.sys_MessageBus to power a sleek, corner-docked Mini-HUD (zero fake board, zero CORS block)!
 * - Supports 3D WebGPU camera fly-to (v4.1.118+ pcb_3DPreview.setCamera) & bidirectional EDA selection sync!
 */
var edaEsbuildExportName = (() => {
  const BRIDGE_BASE = 'http://127.0.0.1:8765';
  const TIMER_ID = 'probepilot_bridge_sync_timer';
  const PANEL_ID = 'probepilot_mini_hud';
  const TOPIC_STATE = 'probepilot_state';
  const TOPIC_UI_CMD = 'probepilot_ui_cmd';

  let syncActive = false;
  let lastCmdSeq = 0;
  let pollBusy = false;
  let lastPushedDes = '';
  let animVersion = 0;
  let uiSubTask = null;
  let lastStateSnapshot = {
    connected: false,
    error_hint: '正在连接本机 ProbePilot (127.0.0.1:8765)...',
    project_name: null,
    steps: [],
    selected_step_index: 0,
    latest_dmm: null,
  };

  function toast(msg, type = 'info', seconds = 3) {
    try {
      if (typeof eda !== 'undefined' && eda.sys_Message && eda.sys_Message.showToastMessage) {
        eda.sys_Message.showToastMessage(msg, type, seconds);
      }
    } catch (_) {}
  }

  function publishHudState(patch) {
    lastStateSnapshot = Object.assign({}, lastStateSnapshot, patch);
    try {
      if (eda.sys_MessageBus && eda.sys_MessageBus.publish) {
        eda.sys_MessageBus.publish(TOPIC_STATE, lastStateSnapshot);
      }
    } catch (_) {}
  }

  async function bridgeFetch(path, method = 'GET', bodyObj = null) {
    const url = BRIDGE_BASE + path;
    const opts = { headers: { 'Content-Type': 'application/json' } };
    const data = bodyObj ? JSON.stringify(bodyObj) : undefined;
    try {
      if (eda.sys_ClientUrl && eda.sys_ClientUrl.request) {
        const resp = await eda.sys_ClientUrl.request(url, method, data, opts);
        const text = await resp.text();
        return JSON.parse(text);
      }
    } catch (err) {
      const msg = String(err || '');
      if (msg.includes('权限') || msg.includes('permission') || msg.includes('External') || msg.includes('允许')) {
        publishHudState({
          connected: false,
          error_hint: '未开启外部交互权限：请打开「高级 → 扩展管理器」，勾选本插件的【外部交互权限】！',
        });
      } else {
        publishHudState({
          connected: false,
          error_hint: '未连上 ProbePilot（请先运行 start_probepilot.bat 启动本机 8765 服务）',
        });
      }
      throw err;
    }
    throw new Error('当前版本不支持 eda.sys_ClientUrl.request');
  }

  function withTimeout(promise, ms, fallbackVal) {
    return Promise.race([
      promise,
      new Promise((resolve) => setTimeout(() => resolve(fallbackVal), ms)),
    ]);
  }

  function getCompDes(c) {
    return String(c.getState_Designator ? c.getState_Designator() : (c.designator || ''));
  }
  function getCompPid(c) {
    return c.getState_PrimitiveId ? c.getState_PrimitiveId() : c.primitiveId;
  }
  function getCompLayer(c) {
    return Number(c.getState_Layer ? c.getState_Layer() : (c.layer || 1));
  }
  function getPinNum(p) {
    return String(p.getState_PadNumber ? p.getState_PadNumber() : (p.padNumber || ''));
  }
  function getPinNet(p) {
    return String(p.getState_Net ? p.getState_Net() : (p.net || ''));
  }
  function getPinPid(p) {
    return p.getState_PrimitiveId ? p.getState_PrimitiveId() : (p.primitiveId || p.padId || null);
  }
  function getPinX(p) {
    return Number(p.getState_X ? p.getState_X() : p.x);
  }
  function getPinY(p) {
    return Number(p.getState_Y ? p.getState_Y() : p.y);
  }

  function find3dTab(node) {
    if (!node) return null;
    if (Array.isArray(node.tabs)) {
      const hit = node.tabs.find((t) => Number(t.documentType) === 15 || ((t.icon && t.icon.iconClassName) || '').includes('3d'));
      if (hit) return hit;
    }
    if (Array.isArray(node.children)) {
      for (const ch of node.children) {
        const hit = find3dTab(ch);
        if (hit) return hit;
      }
    }
    return null;
  }

  async function resolvePinOnBoard(probeSpec, fallbackDes) {
    const des = (probeSpec && probeSpec.designator) || fallbackDes || '';
    if (!des || !eda.pcb_PrimitiveComponent || !eda.pcb_PrimitiveComponent.getAll) return null;
    const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
    const comp = comps.find((c) => getCompDes(c).toUpperCase() === String(des).toUpperCase());
    if (!comp) return null;

    const pid = getCompPid(comp);
    const layer = getCompLayer(comp);
    const pins = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
    const wantPad = probeSpec && probeSpec.pad != null ? String(probeSpec.pad) : '';
    const wantNet = probeSpec && probeSpec.net ? String(probeSpec.net) : '';

    let pin = null;
    if (wantPad) pin = pins.find((p) => getPinNum(p) === wantPad);
    if (!pin && wantNet) pin = pins.find((p) => getPinNet(p) === wantNet);
    if (!pin && pins.length) pin = pins[0];

    return {
      compId: pid,
      designator: getCompDes(comp),
      layer,
      pin: pin
        ? {
            primitiveId: getPinPid(pin) || pid,
            padNumber: getPinNum(pin) || wantPad || '1',
            net: getPinNet(pin) || wantNet || '',
            x: getPinX(pin),
            y: getPinY(pin),
          }
        : {
            primitiveId: pid,
            padNumber: wantPad || '1',
            net: wantNet || '',
            x: Number(comp.getState_X ? comp.getState_X() : (comp.x || 0)),
            y: Number(comp.getState_Y ? comp.getState_Y() : (comp.y || 0)),
          },
    };
  }

  async function drawNativeProbesFrame(tabId, rx, ry, bx, by, hasBlk, u, liftFrac, ringScale) {
    await eda.dmt_EditorControl.removeIndicatorMarkers(tabId);
    const rDir = !hasBlk || rx >= bx ? 1 : -1;
    const bDir = -rDir;
    const needleLen = u * 0.42;
    const handleLen = u * 0.92;
    const guardW = u * 0.16;
    const lift = liftFrac * u * 0.95;

    const rUx = rDir * 0.46;
    const rUy = 0.888;
    const bUx = bDir * 0.46;
    const bUy = 0.888;
    const rPx = -rUy;
    const rPy = rUx;
    const bPx = -bUy;
    const bPy = bUx;

    const r0x = rx + rUx * lift;
    const r0y = ry + rUy * lift;
    const r1x = r0x + rUx * needleLen;
    const r1y = r0y + rUy * needleLen;
    const r2x = r1x + rUx * handleLen;
    const r2y = r1y + rUy * handleLen;
    const r3x = r2x + rDir * u * 0.42;
    const r3y = r2y + u * 0.25;

    const needles = [{ type: 'line', startX: r0x, startY: r0y, endX: r1x, endY: r1y }];
    const redBody = [
      { type: 'line', startX: r1x, startY: r1y, endX: r2x, endY: r2y },
      { type: 'line', startX: r1x - rPx * guardW, startY: r1y - rPy * guardW, endX: r1x + rPx * guardW, endY: r1y + rPy * guardW },
      { type: 'circle', x: rx, y: ry, r: Math.max(6, u * 0.10) },
      { type: 'circle', x: rx, y: ry, r: Math.max(12, u * 0.23 * ringScale) },
    ];
    const redWire = [{ type: 'line', startX: r2x, startY: r2y, endX: r3x, endY: r3y }];

    const blkBody = [];
    const blkWire = [];
    if (hasBlk) {
      const b0x = bx + bUx * lift;
      const b0y = by + bUy * lift;
      const b1x = b0x + bUx * needleLen;
      const b1y = b0y + bUy * needleLen;
      const b2x = b1x + bUx * handleLen;
      const b2y = b1y + bUy * handleLen;
      const b3x = b2x + bDir * u * 0.42;
      const b3y = b2y + u * 0.25;
      needles.push({ type: 'line', startX: b0x, startY: b0y, endX: b1x, endY: b1y });
      blkBody.push(
        { type: 'line', startX: b1x, startY: b1y, endX: b2x, endY: b2y },
        { type: 'line', startX: b1x - bPx * guardW, startY: b1y - bPy * guardW, endX: b1x + bPx * guardW, endY: b1y + bPy * guardW },
        { type: 'circle', x: bx, y: by, r: Math.max(6, u * 0.10) },
        { type: 'circle', x: bx, y: by, r: Math.max(12, u * 0.22 * ringScale) }
      );
      blkWire.push({ type: 'line', startX: b2x, startY: b2y, endX: b3x, endY: b3y });
    }

    await eda.dmt_EditorControl.generateIndicatorMarkers(needles, { r: 248, g: 250, b: 252, alpha: 1.0 }, 3, false, tabId);
    await eda.dmt_EditorControl.generateIndicatorMarkers(redBody, { r: 239, g: 52, b: 52, alpha: 1.0 }, 9, false, tabId);
    await eda.dmt_EditorControl.generateIndicatorMarkers(redWire, { r: 220, g: 38, b: 38, alpha: 0.78 }, 3, false, tabId);
    if (hasBlk) {
      await eda.dmt_EditorControl.generateIndicatorMarkers(blkBody, { r: 56, g: 189, b: 248, alpha: 1.0 }, 9, false, tabId);
      await eda.dmt_EditorControl.generateIndicatorMarkers(blkWire, { r: 14, g: 165, b: 233, alpha: 0.78 }, 3, false, tabId);
    }
  }

  async function executeHighlightCommand(cmd) {
    if (!cmd) return;
    const viewMode = String(cmd.view_mode || '2d').toLowerCase();
    const desList = Array.isArray(cmd.designators) ? cmd.designators : [];
    const fallbackDes = desList.length ? desList[0] : '';

    const boards = (await eda.dmt_Board.getAllBoardsInfo()) || [];
    const pcbUuid = boards.length && boards[0] && boards[0].pcb ? boards[0].pcb.uuid : null;

    if (viewMode === '3d') {
      let tab3dId = null;
      try {
        const tree = await eda.dmt_EditorControl.getSplitScreenTree();
        const tab3d = find3dTab(tree);
        if (tab3d) tab3dId = tab3d.tabId;
      } catch (_) {}
      if (!tab3dId && pcbUuid && eda.dmt_EditorControl.openPcb3DPreview) {
        const pcbTabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
        tab3dId = await eda.dmt_EditorControl.openPcb3DPreview(pcbTabId);
        await new Promise((r) => setTimeout(r, 900));
      }
      if (tab3dId && eda.dmt_EditorControl.activateDocument) {
        await eda.dmt_EditorControl.activateDocument(tab3dId);
      }
      const tx = Number((cmd.red_probe && cmd.red_probe.x) || 0);
      const ty = Number((cmd.red_probe && cmd.red_probe.y) || 0);
      const layer = Number(cmd.layer_id || 1);
      const zSign = layer === 2 ? -1 : 1;
      if (eda.pcb_3DPreview && eda.pcb_3DPreview.setCamera) {
        await withTimeout(
          eda.pcb_3DPreview.setCamera({
            target: { x: tx, y: ty, z: 31 * zSign },
            position: { x: tx, y: ty - 320 * zSign, z: 900 * zSign },
            up: { x: 0, y: 1, z: 0 },
            scale: 0.85,
            isOrth: false,
          }),
          3500,
          false
        );
      }
      const pinLbl = cmd.red_probe ? `${cmd.red_probe.designator}.${cmd.red_probe.pad || '1'}` : fallbackDes;
      toast(`🧊 3D 视角已飞抵 ${pinLbl}（注：3D预览不支持原生叠加表笔，请同时看左侧 ProbePilot 3D 立体表笔）`, 'success', 3);
      return;
    }

    // 2D PCB canvas: zoom to show both pads + animate REAL Red & Black multimeter probes directly onto the exact pads!
    const tabId = pcbUuid ? await eda.dmt_EditorControl.openDocument(pcbUuid) : undefined;
    const redInfo = await resolvePinOnBoard(cmd.red_probe, fallbackDes);
    const blkInfo = cmd.black_probe ? await resolvePinOnBoard(cmd.black_probe, '') : null;
    if (!redInfo) return;

    const rx = redInfo.pin.x;
    const ry = redInfo.pin.y;
    const hasBlk = Boolean(blkInfo && Number.isFinite(blkInfo.pin.x) && Number.isFinite(blkInfo.pin.y));
    const bx = hasBlk ? blkInfo.pin.x : rx - 90;
    const by = hasBlk ? blkInfo.pin.y : ry;
    const padSpan = hasBlk ? Math.hypot(rx - bx, ry - by) : 100;
    const u = Math.max(60, Math.min(padSpan * 0.9, 190));

    try {
      const cx = hasBlk ? (rx + bx) / 2 : rx;
      const cy = hasBlk ? (ry + by) / 2 : ry;
      const halfX = Math.max(Math.abs(rx - bx) * 0.65 + u * 1.45, 220);
      const halfY = Math.max(Math.abs(ry - by) * 0.65 + u * 1.55, 210);
      if (eda.dmt_EditorControl.zoomToRegion) {
        await eda.dmt_EditorControl.zoomToRegion(cx - halfX, cx + halfX, cy + halfY + u * 0.45, cy - halfY * 0.75, tabId);
      }
      await eda.pcb_SelectControl.clearSelected();
      await eda.pcb_SelectControl.doSelectPrimitives([redInfo.pin.primitiveId]);
    } catch (_) {}

    // Silky 8-frame touchdown animation directly on EasyEDA Pro's real PCB canvas!
    const myAnim = ++animVersion;
    const frames = [
      [1.00, 0.50],
      [0.72, 0.66],
      [0.44, 0.80],
      [0.18, 0.94],
      [0.03, 1.24],
      [0.00, 1.40],
      [0.00, 1.15],
      [0.00, 1.00],
    ];
    for (let i = 0; i < frames.length; i++) {
      if (myAnim !== animVersion) break;
      try {
        await drawNativeProbesFrame(tabId, rx, ry, bx, by, hasBlk, u, frames[i][0], frames[i][1]);
      } catch (_) {
        break;
      }
      if (i < frames.length - 1) await new Promise((r) => setTimeout(r, 48));
    }

    toast(
      `🔴 红笔已扎 ${redInfo.designator}.${redInfo.pin.padNumber} · ⚫ 黑笔 ${hasBlk ? blkInfo.designator + '.' + blkInfo.pin.padNumber : 'GND'}`,
      'info',
      2
    );
  }

  async function detectAndPushSelection() {
    try {
      if (!eda.pcb_SelectControl || !eda.pcb_SelectControl.getAllSelectedPrimitives) return;
      const selected = (await eda.pcb_SelectControl.getAllSelectedPrimitives()) || [];
      if (!selected.length) return;
      const item = selected[0];
      const des = getCompDes(item) || String(item.componentDesignator || '');
      if (!des || des === lastPushedDes) return;
      lastPushedDes = des;
      await bridgeFetch('/api/bridge/eda_selection', 'POST', {
        designator: des,
        pad: getPinNum(item),
        net: getPinNet(item),
      });
    } catch (_) {}
  }

  let stateTickCount = 0;
  async function syncTick() {
    if (pollBusy || !syncActive) return;
    pollBusy = true;
    try {
      const res = await bridgeFetch(`/api/bridge/poll?since=${lastCmdSeq}`, 'GET');
      if (res && res.ok) {
        if (res.has_command && res.command) {
          lastCmdSeq = Number(res.seq || lastCmdSeq);
          await executeHighlightCommand(res.command);
        }
        // Every 2nd tick (~900ms), sync full mini-HUD state via official sys_MessageBus
        stateTickCount += 1;
        if (stateTickCount % 2 === 1) {
          const st = await bridgeFetch('/api/bridge/state', 'GET');
          if (st && st.ok) {
            publishHudState({
              connected: true,
              error_hint: '',
              project_name: st.project_name || 'ProbePilot 已连',
              steps: st.steps || [],
              selected_step_index: typeof st.selected_step_index === 'number' ? st.selected_step_index : 0,
              latest_dmm: st.latest_dmm || null,
            });
          }
        }
      }
      await detectAndPushSelection();
    } catch (_) {
      // Handled inside bridgeFetch
    } finally {
      pollBusy = false;
    }
  }

  function ensureMessageBusListener() {
    if (uiSubTask || !eda.sys_MessageBus || !eda.sys_MessageBus.subscribe) return;
    uiSubTask = eda.sys_MessageBus.subscribe(TOPIC_UI_CMD, async (msg) => {
      if (!msg || !msg.action) return;
      if (msg.action === 'request_state') {
        publishHudState({});
        syncTick();
      } else if (msg.action === 'select_step') {
        try {
          const r = await bridgeFetch('/api/bridge/select_step', 'POST', {
            step_index: Number(msg.step_index || 0),
            view_mode: String(msg.view_mode || '2d'),
          });
          if (r && r.ok && r.step) {
            await executeHighlightCommand({
              designators: r.step.target_designators || [],
              red_probe: r.step.red_probe,
              black_probe: r.step.black_probe,
              view_mode: String(msg.view_mode || '2d'),
            });
          }
        } catch (_) {}
      } else if (msg.action === 'push_selected') {
        await pushSelectedToProbePilot();
      }
    });
  }

  function startBridgeSync(silent = false) {
    ensureMessageBusListener();
    if (syncActive) return;
    syncActive = true;
    if (eda.sys_Timer && eda.sys_Timer.setIntervalTimer) {
      eda.sys_Timer.setIntervalTimer(TIMER_ID, 450, () => {
        syncTick();
      });
    }
    syncTick();
    if (!silent) toast('⚡ ProbePilot 实时表笔双向联动已开启（点击左侧步骤将在真实PCB焊盘落下红黑表笔）', 'success', 3);
  }

  function stopBridgeSync(silent = false) {
    syncActive = false;
    try {
      if (eda.sys_Timer && eda.sys_Timer.clearIntervalTimer) {
        eda.sys_Timer.clearIntervalTimer(TIMER_ID);
      }
    } catch (_) {}
    if (!silent) toast('⏸ ProbePilot 双向联动已暂停', 'info', 2);
  }

  function activate() {
    ensureMessageBusListener();
  }

  function deactivate() {
    stopBridgeSync(true);
    try {
      if (uiSubTask && uiSubTask.cancel) uiSubTask.cancel();
    } catch (_) {}
    uiSubTask = null;
  }

  async function openProbePanel() {
    startBridgeSync(true);
    try {
      if (eda.sys_IFrame && eda.sys_IFrame.openIFrame) {
        // Corner-docked compact Mini-HUD so it NEVER blocks the center PCB canvas!
        await eda.sys_IFrame.openIFrame('/iframe/panel.html', 284, 360, PANEL_ID, {
          title: 'ProbePilot · 实时表笔与UT61E+迷你浮窗',
          minimizeButton: true,
          maximizeButton: false,
          grayscaleMask: false,
          x: 24,
          y: 86,
        });
        setTimeout(() => publishHudState({}), 250);
      }
    } catch (err) {
      toast('打开浮窗失败：' + String(err), 'error', 4);
    }
  }

  function toggleBridgeSync() {
    if (syncActive) stopBridgeSync(false);
    else startBridgeSync(false);
  }

  async function pushSelectedToProbePilot() {
    try {
      let selected = [];
      if (eda.pcb_SelectControl && eda.pcb_SelectControl.getAllSelectedPrimitives) {
        selected = (await eda.pcb_SelectControl.getAllSelectedPrimitives()) || [];
      }
      if (!selected.length && eda.sch_SelectControl && eda.sch_SelectControl.getAllSelectedPrimitives) {
        selected = (await eda.sch_SelectControl.getAllSelectedPrimitives()) || [];
      }
      if (!selected.length) {
        toast('请先在画布上点击选中一个元器件或焊盘！', 'warn', 3);
        return;
      }
      const item = selected[0];
      const des = getCompDes(item) || String(item.componentDesignator || '');
      if (!des) {
        toast('当前选中对象无位号（请点击元器件本体或焊盘）', 'warn', 3);
        return;
      }
      lastPushedDes = des;
      const res = await bridgeFetch('/api/bridge/eda_selection', 'POST', {
        designator: des,
        pad: getPinNum(item),
        net: getPinNet(item),
      });
      if (res && res.ok) {
        toast(`📌 已将 ${des} 同步到 ProbePilot，表笔已自动落位！`, 'success', 2);
      }
    } catch (err) {
      toast('同步失败：请确认 ProbePilot 已启动且已在扩展管理器开启【外部交互权限】', 'error', 5);
    }
  }

  async function checkConnection() {
    try {
      const h = await bridgeFetch('/api/bridge/health', 'GET');
      if (h && h.ok) {
        const dmm = h.latest_dmm ? ` | UT61E+: ${h.latest_dmm.display_raw} ${h.latest_dmm.unit}` : '';
        toast(`✅ ProbePilot v${h.version} 已连通！板卡：${h.project_name || '待加载'}${dmm}`, 'success', 4);
      } else {
        toast('⚠️ ProbePilot 返回异常', 'warn', 3);
      }
    } catch (_) {
      toast('❌ 未连上 ProbePilot：请在扩展管理器勾选本插件【外部交互权限】，并确保 start_probepilot.bat 正在运行', 'error', 6);
    }
  }

  return {
    activate,
    deactivate,
    openProbePanel,
    toggleBridgeSync,
    pushSelectedToProbePilot,
    checkConnection,
  };
})();
