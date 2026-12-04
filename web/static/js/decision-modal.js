// 🌟 PM-product 风格安全决策门弹窗调度
function showPmDecisionModal(title, desc, context) {
    if (title) document.getElementById('pmDecisionTitle').innerText = title;
    if (desc) document.getElementById('pmDecisionDesc').innerText = desc;
    if (context) document.getElementById('pmDecisionContext').innerText = context;
    const modalEl = document.getElementById('pmDecisionModal');
    if (modalEl) {
        const modal = new bootstrap.Modal(modalEl);
        modal.show();
    }
}

function resolvePmDecision(decisionType) {
    const modalEl = document.getElementById('pmDecisionModal');
    if (modalEl) {
        const modal = bootstrap.Modal.getInstance(modalEl);
        if (modal) modal.hide();
    }
    console.log('✔ 已执行安全决策决断:', decisionType);
    if (typeof showToast === 'function') {
        showToast('已下达安全决断: ' + decisionType, 'success');
    }
}

// 🌟 0 Token 毫秒级原生用例回放 (优先切换本地回归工作台 V2 实时可视化回放)
async function replaySolidifiedCase(safeRef, btnEl, opts = {}) {
    if (!safeRef) {
        if (typeof showToast === 'function') showToast('缺少测试脚本路径', 'warning');
        return;
    }
    if (typeof window.openLocalCaseAndRun === 'function') {
        await window.openLocalCaseAndRun(safeRef, opts.appId);
        return;
    }
    if (typeof ensurePipScreenOpen === 'function') ensurePipScreenOpen();

    const localCtx = (typeof getLocalTargetContext === 'function') ? getLocalTargetContext() : {};
    const pipDevId = (typeof getPipTargetDeviceId === 'function') ? getPipTargetDeviceId() : null;
    const deviceId = opts.deviceId || localCtx.deviceId || pipDevId || 'auto';
    const appId = opts.appId || (typeof activeAppProjectId !== 'undefined' ? activeAppProjectId : '') || undefined;
    const appPackage = opts.appPackage || localCtx.appPackage || undefined;

    const origHtml = btnEl ? btnEl.innerHTML : '';
    if (btnEl) {
        btnEl.disabled = true;
        btnEl.innerHTML = '<span class="spinner-border spinner-border-sm me-1" style="width:11px;height:11px;"></span> 0-Token 回放中...';
    }

    try {
        const res = await fetch('/api/deliverables/replay', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                safeRef: safeRef,
                app_id: appId,
                app_package: appPackage,
                device_id: deviceId
            })
        });
        const data = await res.json();
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.innerHTML = origHtml;
        }

        const durText = (data.duration !== undefined && data.duration !== null) ? `${data.duration}s` : '0s';
        const isPass = !!(data.success && data.passed);
        if (isPass) {
            if (typeof showToast === 'function') {
                showToast(`回放通过 (${durText}) · ${safeRef}`, 'success');
            }
            if (typeof openViewerTab === 'function' && data.output) {
                openViewerTab({
                    id: `pytest_log_${safeRef.replace(/[^a-zA-Z0-9_]/g, '_')}`,
                    title: `回放日志 · ${safeRef}`,
                    type: 'log',
                    content: data.output,
                    filename: `${safeRef}.log`
                });
            }
        } else {
            const failReason = data.error || data.summary || '用例执行受阻或断言未达成';
            if (typeof showToast === 'function') {
                showToast(`回放失败 (${durText}): ${failReason}`, 'danger');
            }
            if (typeof openViewerTab === 'function') {
                openViewerTab({
                    id: `pytest_log_${safeRef.replace(/[^a-zA-Z0-9_]/g, '_')}`,
                    title: `回放日志 · ${safeRef}`,
                    type: 'log',
                    content: data.output || failReason,
                    filename: `${safeRef}.log`
                });
            }
        }

        if (typeof currentWorkspaceMode !== 'undefined' && currentWorkspaceMode === 'local'
            && typeof loadSolidifiedCasesWorkspace === 'function') {
            await loadSolidifiedCasesWorkspace(typeof activeAppProjectId !== 'undefined' ? activeAppProjectId : undefined);
        }
    } catch (e) {
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.innerHTML = origHtml;
        }
        if (typeof showToast === 'function') {
            showToast('回放触发异常: ' + (e.message || e), 'danger');
        }
    }
}
