/* ProbePilot Bridge Extension for EasyEDA Pro (JLCEDA Pro)
 * Bundled in official EasyEDA Pro IIFE globalName format: edaEsbuildExportName
 */
var edaEsbuildExportName = (() => {
  const BRIDGE_BASE = 'http://127.0.0.1:8765';
  const TIMER_ID = 'probepilot_bridge_sync_timer';
  const PANEL_ID = 'probepilot_live_panel';

  let syncActive = false;
  let lastCmdSeq = 0;
  let pollBusy = false;
  let lastPushedDes = '';
  let permWarned = false;

  function toast(msg, type = 'info', seconds = 3) {
    try {
      if (typeof eda !== 'undefined' && eda.sys_Message && eda.sys_Message.showToastMessage) {
        eda.sys_Message.showToastMessage(msg, type, seconds);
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
      if (!permWarned && (msg.includes('权限') || msg.includes('permission') || msg.includes('External'))) {
        permWarned = true;
        toast('请在「高级 → 扩展管理器」中为 ProbePilot 开启【外部交互权限】后再重试！', 'warn', 6);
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

  async function resolvePinOnBoard(probeSpec, fallbackDes) {
    const des = (probeSpec && probeSpec.designator) || fallbackDes || '';
    if (!des || !eda.pcb_PrimitiveComponent || !eda.pcb_PrimitiveComponent.getAll) return null;
    const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
    const comp = comps.find((c) => String(c.designator || '').toUpperCase() === String(des).toUpperCase());
    if (!comp) return null;

    const pid = comp.primitiveId;
    const layer = Number(comp.layer || 1);
    const pins = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
    const wantPad = probeSpec && probeSpec.pad ? String(probeSpec.pad) : '';
    const wantNet = probeSpec && probeSpec.net ? String(probeSpec.net) : '';

    let pin = null;
    if (wantPad) pin = pins.find((p) => String(p.padNumber) === wantPad);
    if (!pin && wantNet) pin = pins.find((p) => String(p.net || '') === wantNet);
    if (!pin && pins.length) pin = pins[0];

    return {
      compId: pid,
      designator: comp.designator,
      layer,
      pin: pin
        ? {
            primitiveId: pin.primitiveId || pin.padId || pid,
            padNumber: String(pin.padNumber || wantPad || '1'),
            net: String(pin.net || wantNet || ''),
            x: Number(pin.x),
            y: Number(pin.y),
          }
        : {
            primitiveId: pid,
            padNumber: wantPad || '1',
            net: wantNet || '',
            x: Number(comp.x || 0),
            y: Number(comp.y || 0),
          },
    };
  }

  async function executeHighlightCommand(cmd) {
    if (!cmd) return;
    const viewMode = String(cmd.view_mode || '2d').toLowerCase();
    const desList = Array.isArray(cmd.designators) ? cmd.designators : [];
    const fallbackDes = desList.length ? desList[0] : '';

    const redInfo = await resolvePinOnBoard(cmd.red_probe, fallbackDes);
    const blkInfo = cmd.black_probe ? await resolvePinOnBoard(cmd.black_probe, '') : null;

    if (viewMode === '3d') {
      // Switch / open 3D preview tab and fly camera right above target pad!
      let tabs = [];
      try {
        tabs = (await eda.dmt_SelectControl.getAllTabs()) || [];
      } catch (_) {}
      let tab3d = tabs.find((t) => Number(t.documentType) === 15);
      if (!tab3d && eda.dmt_EditorControl && eda.dmt_EditorControl.openPcb3DPreview) {
        try {
          await eda.dmt_EditorControl.openPcb3DPreview();
          await new Promise((r) => setTimeout(r, 700));
          tabs = (await eda.dmt_SelectControl.getAllTabs()) || [];
          tab3d = tabs.find((t) => Number(t.documentType) === 15);
        } catch (_) {}
      }
      if (tab3d && eda.dmt_SelectControl && eda.dmt_SelectControl.activateTab) {
        try {
          await eda.dmt_SelectControl.activateTab(tab3d.tabId);
        } catch (_) {}
      }

      const tx = redInfo ? redInfo.pin.x : Number((cmd.red_probe && cmd.red_probe.x) || 0);
      const ty = redInfo ? redInfo.pin.y : Number((cmd.red_probe && cmd.red_probe.y) || 0);
      const layer = redInfo ? redInfo.layer : Number(cmd.layer_id || 1);
      const zSign = layer === 2 ? -1 : 1;

      if (eda.pcb_3DPreview && eda.pcb_3DPreview.setCamera) {
        await withTimeout(
          eda.pcb_3DPreview.setCamera({
            position: { x: tx, y: ty - 280, z: zSign * 420 },
            target: { x: tx, y: ty, z: zSign * 31 },
            up: { x: 0, y: 1, z: 0 },
            scale: 0.85,
          }),
          3500,
          false
        );
      }
      if (redInfo) {
        toast(`🧊 3D 视角已飞抵 ${redInfo.designator}.${redInfo.pin.padNumber} (${redInfo.pin.net || '测点'})`, 'success', 2);
      }
      return;
    }

    // 2D PCB mode: zoom component + select exact red pad + draw red & cyan double indicator rings!
    try {
      if (eda.dmt_EditorControl && eda.dmt_EditorControl.removeIndicatorMarkers) {
        await eda.dmt_EditorControl.removeIndicatorMarkers();
      }
    } catch (_) {}

    if (redInfo) {
      try {
        await eda.pcb_SelectControl.clearSelected();
        await eda.pcb_SelectControl.doSelectPrimitives([redInfo.compId]);
        if (eda.dmt_EditorControl && eda.dmt_EditorControl.zoomToSelectedPrimitives) {
          await eda.dmt_EditorControl.zoomToSelectedPrimitives();
        }
        await eda.pcb_SelectControl.clearSelected();
        await eda.pcb_SelectControl.doSelectPrimitives([redInfo.pin.primitiveId]);
      } catch (_) {}

      try {
        if (eda.dmt_EditorControl && eda.dmt_EditorControl.generateIndicatorMarkers) {
          const rx = redInfo.pin.x;
          const ry = redInfo.pin.y;
          await eda.dmt_EditorControl.generateIndicatorMarkers(
            [
              { type: 'circle', x: rx, y: ry, radius: 18 },
              { type: 'circle', x: rx, y: ry, radius: 32 },
            ],
            { r: 239, g: 68, b: 68, a: 1.0 },
            4,
            false
          );
          if (blkInfo) {
            const bx = blkInfo.pin.x;
            const by = blkInfo.pin.y;
            await eda.dmt_EditorControl.generateIndicatorMarkers(
              [{ type: 'circle', x: bx, y: by, radius: 22 }],
              { r: 56, g: 189, b: 248, a: 0.95 },
              4,
              false
            );
          }
        }
      } catch (_) {}
      toast(`🔴 红笔 ${redInfo.designator}.${redInfo.pin.padNumber} · ⚫ 黑笔 ${blkInfo ? blkInfo.designator + '.' + blkInfo.pin.padNumber : 'GND'}`, 'info', 2);
    }
  }

  async function detectAndPushSelection() {
    try {
      if (!eda.pcb_SelectControl || !eda.pcb_SelectControl.getAllSelectedPrimitives) return;
      const selected = (await eda.pcb_SelectControl.getAllSelectedPrimitives()) || [];
      if (!selected.length) return;
      const item = selected[0];
      const des = item.designator || item.componentDesignator || '';
      if (!des || des === lastPushedDes) return;
      lastPushedDes = des;
      await bridgeFetch('/api/bridge/eda_selection', 'POST', {
        designator: String(des),
        pad: item.padNumber ? String(item.padNumber) : '',
        net: item.net ? String(item.net) : '',
      });
    } catch (_) {}
  }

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
      }
      await detectAndPushSelection();
    } catch (_) {
      // Desktop server may be starting/restarting; stay silent during background ticks
    } finally {
      pollBusy = false;
    }
  }

  function startBridgeSync(silent = false) {
    if (syncActive) return;
    syncActive = true;
    if (eda.sys_Timer && eda.sys_Timer.setIntervalTimer) {
      eda.sys_Timer.setIntervalTimer(TIMER_ID, 450, () => {
        syncTick();
      });
    }
    syncTick();
    if (!silent) toast('⚡ ProbePilot 双向极速联动已开启（<30ms 响应）', 'success', 3);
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

  // --- Exported Menu Handlers (registered in extension.json) ---
  function activate() {
    // Ready on demand; user clicks menu to open panel or start sync
  }

  function deactivate() {
    stopBridgeSync(true);
  }

  async function openProbePanel() {
    startBridgeSync(true);
    try {
      if (eda.sys_IFrame && eda.sys_IFrame.openIFrame) {
        await eda.sys_IFrame.openIFrame('/iframe/panel.html', 430, 620, PANEL_ID, {
          title: 'ProbePilot 智测领航 · 实时红黑表笔与万用表联调',
          minimizeButton: true,
          maximizeButton: true,
          grayscaleMask: false,
        });
      } else {
        toast('当前客户端版本不支持内联浮窗，但后台双向联动已启动！', 'warn', 4);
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
      const des = item.designator || item.componentDesignator || '';
      if (!des) {
        toast('当前选中对象无位号（请点击元器件本体或焊盘）', 'warn', 3);
        return;
      }
      lastPushedDes = String(des);
      const res = await bridgeFetch('/api/bridge/eda_selection', 'POST', {
        designator: String(des),
        pad: item.padNumber ? String(item.padNumber) : '',
        net: item.net ? String(item.net) : '',
      });
      if (res && res.ok) {
        toast(`📌 已将 ${des} 同步到 ProbePilot，表笔已自动落位！`, 'success', 2);
      }
    } catch (err) {
      toast('同步失败，请确认 ProbePilot 已启动且已开启【外部交互权限】：' + String(err), 'error', 5);
    }
  }

  async function checkConnection() {
    try {
      const h = await bridgeFetch('/api/bridge/health', 'GET');
      if (h && h.ok) {
        const dmm = h.latest_dmm ? ` | UT61E+: ${h.latest_dmm.display_raw} ${h.latest_dmm.unit}` : '';
        toast(`✅ ProbePilot v${h.version} 已连通！当前板卡：${h.project_name || '待加载'}${dmm}`, 'success', 4);
      } else {
        toast('⚠️ ProbePilot 返回异常', 'warn', 3);
      }
    } catch (err) {
      toast('❌ 未连上 ProbePilot（请先运行 start_probepilot.bat，并在扩展管理器开启本插件【外部交互权限】）', 'error', 6);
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
