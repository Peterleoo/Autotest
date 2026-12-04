// ================= 本地回归工作台 V2：三栏联动 + 实时步骤引擎 + 嵌入式真机视口 =================

let allSolidifiedCases = [];
let allLocalCaseModules = [];
let currentLocalFilterCategory = "ALL";
let currentLocalSearchKeyword = "";
let selectedLocalCaseFiles = new Set();
let isLocalRegressionRunning = false;
let localCaseRunStates = {};

let selectedLocalFilename = null;
let activeCaseDetail = null;
let localStageTab = "steps"; // 'steps' | 'code'
let localLaunchMode = localStorage.getItem("autotest_local_launch_mode") || "restart";
let activeLocalRunId = null;
let activeLocalRunState = null;
let localRunPollTimer = null;
let editingStepIdx = null;
let localCaseStepsDirty = false;
let localCodeDirty = false;
let localEmbeddedTimer = null;
let localScreenCollapsed = false;
let lastPlayedTouchSeq = 0;

const STEP_TYPE_LABELS = {
    launch: "启动",
    pytest: "脚本",
    tap: "点击",
    type: "输入",
    swipe: "滑动",
    wait: "等待",
    back: "返回",
    fast_forward_guide: "引导",
    assert_text: "断言",
};

function _escapeAttr(str) {
    return escapeHtml(str == null ? "" : String(str)).replace(/'/g, "\\'");
}

function _isRunActiveState(run) {
    return !!(run && (run.status === "RUNNING" || run.status === "STOPPING"));
}

function getFilteredLocalCases() {
    return allSolidifiedCases.filter(c => {
        if (currentLocalFilterCategory !== "ALL" && c.module !== currentLocalFilterCategory) {
            return false;
        }
        if (currentLocalSearchKeyword) {
            const hay = `${c.title || ""} ${c.filename || ""} ${c.desc || ""} ${c.module || ""}`.toLowerCase();
            if (!hay.includes(currentLocalSearchKeyword)) return false;
        }
        return true;
    });
}

function renderLocalModuleSelect() {
    const sel = document.getElementById("localModuleSelect");
    if (!sel) return;
    const counts = {};
    allSolidifiedCases.forEach(c => {
        const mod = c.module || "业务通用";
        counts[mod] = (counts[mod] || 0) + 1;
    });
    const mods = Array.from(new Set([...(allLocalCaseModules || []), ...Object.keys(counts)]));
    if (currentLocalFilterCategory !== "ALL" && !mods.includes(currentLocalFilterCategory)) {
        currentLocalFilterCategory = "ALL";
    }
    let html = `<option value="ALL">全部 (${allSolidifiedCases.length})</option>`;
    mods.forEach(m => {
        html += `<option value="${escapeHtml(m)}">${escapeHtml(m)} (${counts[m] || 0})</option>`;
    });
    sel.innerHTML = html;
    sel.value = currentLocalFilterCategory;
}

function onFilterLocalModuleChange(mod) {
    currentLocalFilterCategory = mod || "ALL";
    renderLocalCaseList();
}

function onSearchLocalCases(keyword) {
    currentLocalSearchKeyword = (keyword || "").trim().toLowerCase();
    renderLocalCaseList();
}

function toggleSelectLocalCase(filename, checked) {
    if (checked) selectedLocalCaseFiles.add(filename);
    else selectedLocalCaseFiles.delete(filename);
    syncLocalPrimaryControls();
}

function toggleSelectAllLocalCases(checked) {
    getFilteredLocalCases().forEach(c => {
        if (checked) selectedLocalCaseFiles.add(c.filename);
        else selectedLocalCaseFiles.delete(c.filename);
    });
    renderLocalCaseList();
}

function setLocalLaunchMode(mode) {
    localLaunchMode = (mode === "current") ? "current" : "restart";
    localStorage.setItem("autotest_local_launch_mode", localLaunchMode);
    document.querySelectorAll("#localLaunchModeSwitch .local-seg-btn").forEach(btn => {
        btn.classList.toggle("active", btn.getAttribute("data-mode") === localLaunchMode);
    });
    if (!_isRunActiveState(activeLocalRunState)) {
        renderLocalStage();
    }
}

function switchLocalStageTab(tab) {
    localStageTab = (tab === "code") ? "code" : "steps";
    document.querySelectorAll("#localStageTabSwitch .local-seg-btn").forEach(btn => {
        btn.classList.toggle("active", btn.getAttribute("data-tab") === localStageTab);
    });
    syncStageToolbarState();
    renderLocalStage();
}

function syncStageToolbarState() {
    const addBtn = document.getElementById("btnLocalAddStep");
    const saveBtn = document.getElementById("btnLocalSaveCase");
    const repairBtn = document.getElementById("btnLocalAiRepair");
    const hasCase = !!activeCaseDetail;
    const isDirty = localStageTab === "steps" ? localCaseStepsDirty : localCodeDirty;
    if (addBtn) addBtn.classList.toggle("d-none", !hasCase || localStageTab !== "steps");
    if (saveBtn) saveBtn.classList.toggle("d-none", !hasCase || !isDirty);
    if (repairBtn) repairBtn.classList.toggle("d-none", !hasCase);
}

function syncLocalPrimaryControls() {
    const filtered = getFilteredLocalCases();
    const selAllCb = document.getElementById("localSelectAllCheckbox");
    if (selAllCb) {
        selAllCb.checked = filtered.length > 0 && filtered.every(c => selectedLocalCaseFiles.has(c.filename));
        selAllCb.indeterminate = !selAllCb.checked && filtered.some(c => selectedLocalCaseFiles.has(c.filename));
    }

    const btn = document.getElementById("btnLocalRunPrimary");
    const progEl = document.getElementById("localRunProgressText");
    const running = _isRunActiveState(activeLocalRunState);
    isLocalRegressionRunning = running;

    if (btn) {
        if (running) {
            const isStopping = activeLocalRunState.status === "STOPPING";
            btn.className = "btn btn-sm btn-danger local-v2-run-btn";
            btn.disabled = isStopping;
            btn.innerHTML = isStopping
                ? `<span class="spinner-border spinner-border-sm" style="width:10px;height:10px;"></span><span>停止中</span>`
                : `<i class="bi bi-stop-fill"></i><span>停止</span>`;
        } else {
            btn.className = "btn btn-sm btn-primary local-v2-run-btn";
            btn.disabled = false;
            const n = selectedLocalCaseFiles.size;
            if (n > 0) {
                btn.innerHTML = `<i class="bi bi-play-fill"></i><span>批量运行 (${n})</span>`;
            } else {
                btn.innerHTML = `<i class="bi bi-play-fill"></i><span>运行此用例</span>`;
            }
        }
    }

    if (progEl) {
        if (!activeLocalRunState) {
            progEl.className = "local-run-progress-text";
            progEl.innerText = "就绪";
        } else if (activeLocalRunState.status === "RUNNING") {
            const curCase = (activeLocalRunState.cases || [])[activeLocalRunState.current_case_index || 0];
            const totalSteps = curCase ? (curCase.steps || []).length : 0;
            const curStep = Math.min((activeLocalRunState.current_step_index || 0) + 1, Math.max(1, totalSteps));
            progEl.className = "local-run-progress-text is-running";
            progEl.innerText = `执行中 · 第 ${curStep}/${totalSteps} 步`;
        } else if (activeLocalRunState.status === "STOPPING") {
            progEl.className = "local-run-progress-text is-running";
            progEl.innerText = "正在停止...";
        } else if (activeLocalRunState.status === "PASS") {
            progEl.className = "local-run-progress-text is-pass";
            progEl.innerText = `PASS · ${activeLocalRunState.passed}/${activeLocalRunState.total} (${activeLocalRunState.duration || "-"})`;
        } else if (activeLocalRunState.status === "STOPPED") {
            progEl.className = "local-run-progress-text";
            progEl.innerText = `已停止 (${activeLocalRunState.duration || "-"})`;
        } else {
            progEl.className = "local-run-progress-text is-fail";
            progEl.innerText = `FAIL · ${activeLocalRunState.passed}/${activeLocalRunState.total} (${activeLocalRunState.duration || "-"})`;
        }
    }
}

function renderLocalBatchQueue() {
    const bar = document.getElementById("localBatchQueueBar");
    if (!bar) return;
    const cases = (activeLocalRunState && activeLocalRunState.cases) ? activeLocalRunState.cases : [];
    if (cases.length <= 1) {
        bar.classList.add("d-none");
        bar.innerHTML = "";
        return;
    }
    bar.classList.remove("d-none");
    bar.innerHTML = cases.map((c, idx) => {
        const isCurrent = (c.filename === selectedLocalFilename);
        const stCls = (c.status || "PENDING").toLowerCase();
        return `
            <button type="button" class="local-queue-chip is-${stCls} ${isCurrent ? "is-active" : ""}"
                    onclick="selectLocalCase('${_escapeAttr(c.filename)}')" title="${escapeHtml(c.title || c.filename)}">
                <span class="local-queue-dot"></span>
                <span class="text-truncate" style="max-width: 140px;">${idx + 1}. ${escapeHtml(c.title || c.filename)}</span>
                ${c.duration ? `<span class="opacity-75 font-monospace">${escapeHtml(c.duration)}</span>` : ""}
            </button>
        `;
    }).join("");
}

function renderLocalCaseList() {
    const box = document.getElementById("localCasesWorkspaceList");
    if (!box) return;
    const filtered = getFilteredLocalCases();

    if (filtered.length === 0) {
        box.innerHTML = `
            <div class="local-v2-empty" style="padding: 48px 16px;">
                <i class="bi bi-inbox" style="font-size: 24px; opacity: 0.45;"></i>
                <div style="margin-top: 8px;">当前工程暂无匹配用例</div>
            </div>
        `;
        syncLocalPrimaryControls();
        return;
    }

    let html = "";
    filtered.forEach(c => {
        const safeFn = _escapeAttr(c.filename);
        const safeApp = _escapeAttr(c.app_id || activeAppProjectId);
        const isSel = (c.filename === selectedLocalFilename);
        const checkedAttr = selectedLocalCaseFiles.has(c.filename) ? "checked" : "";

        const runMatch = (activeLocalRunState && activeLocalRunState.cases)
            ? activeLocalRunState.cases.find(x => x.filename === c.filename)
            : null;
        const runState = runMatch || localCaseRunStates[c.filename] || c.last_run || null;
        const statusVal = runState ? (runState.status || "IDLE") : "IDLE";

        let dotClass = "is-idle";
        let metric = "未运行";
        if (statusVal === "RUNNING") {
            dotClass = "is-running";
            metric = "执行中";
        } else if (statusVal === "PASS") {
            dotClass = "is-pass";
            metric = runState.duration || c.avg_duration || "PASS";
        } else if (statusVal === "FAIL") {
            dotClass = "is-fail";
            metric = runState.duration || "FAIL";
        } else if (statusVal === "STOPPED" || statusVal === "SKIPPED") {
            dotClass = "is-idle";
            metric = statusVal === "STOPPED" ? "已停" : "跳过";
        }

        const stepNum = typeof c.step_count === "number" && c.step_count > 0 ? `${c.step_count} 步` : "脚本";
        const warnTag = c.missing_assertion ? `<span class="local-v2-warn">缺断言</span>` : "";

        html += `
            <div class="local-case-item ${isSel ? "is-selected" : ""}" onclick="selectLocalCase('${safeFn}')">
                <div class="local-case-item-top">
                    <input type="checkbox" class="form-check-input m-0 flex-shrink-0" ${checkedAttr}
                           onclick="event.stopPropagation()" onchange="toggleSelectLocalCase('${safeFn}', this.checked)">
                    <span class="case-status-indicator ${dotClass}"></span>
                    <span class="local-case-item-title">${escapeHtml(c.title || c.filename)}</span>
                    ${warnTag}
                </div>
                <div class="local-case-item-sub">
                    <span>${escapeHtml(c.module || "通用")} · ${escapeHtml(stepNum)} · ${escapeHtml(metric)}</span>
                    <div class="local-case-item-actions" onclick="event.stopPropagation()">
                        <button type="button" class="local-v2-micro-btn" onclick="replayLocalCaseDirect('${safeFn}')" title="立即运行此用例"><i class="bi bi-play-fill"></i></button>
                        <button type="button" class="local-v2-micro-btn is-danger" onclick="deleteLocalCaseDirect('${safeFn}', '${safeApp}')" title="删除脚本"><i class="bi bi-trash3"></i></button>
                    </div>
                </div>
            </div>
        `;
    });

    box.innerHTML = html;
    syncLocalPrimaryControls();
}

async function loadSolidifiedCasesWorkspace(appId) {
    const targetApp = appId || activeAppProjectId || "demo_app";
    try {
        const res = await fetch(`/api/solidified_cases?app_id=${encodeURIComponent(targetApp)}`);
        const data = await res.json();
        allSolidifiedCases = data.cases || [];
        allLocalCaseModules = data.modules || [];

        const badge = document.getElementById("localCaseTotalCountBadge");
        if (badge) badge.innerText = `${allSolidifiedCases.length}`;
        const wsBadge = document.getElementById("workspaceLocalCasesCount");
        if (wsBadge) wsBadge.innerText = `${allSolidifiedCases.length} 个已固化脚本`;
        const topBadge = document.getElementById("topLocalCaseCountBadge");
        if (topBadge) topBadge.innerText = allSolidifiedCases.length;

        const validNames = new Set(allSolidifiedCases.map(c => c.filename));
        Array.from(selectedLocalCaseFiles).forEach(fn => {
            if (!validNames.has(fn)) selectedLocalCaseFiles.delete(fn);
        });

        renderLocalModuleSelect();
        if (!selectedLocalFilename || !validNames.has(selectedLocalFilename)) {
            selectedLocalFilename = allSolidifiedCases.length > 0 ? allSolidifiedCases[0].filename : null;
        }
        renderLocalCaseList();
        if (selectedLocalFilename) {
            await fetchLocalCaseDetail(selectedLocalFilename, targetApp);
        } else {
            activeCaseDetail = null;
            renderLocalStage();
        }
    } catch (e) {
        const box = document.getElementById("localCasesWorkspaceList");
        if (box) box.innerHTML = `<div class="small text-muted p-3 text-center">加载用例异常: ${escapeHtml(e.message || e)}</div>`;
    }
}

async function selectLocalCase(filename) {
    if (!filename) return;
    selectedLocalFilename = filename;
    editingStepIdx = null;
    localCaseStepsDirty = false;
    localCodeDirty = false;
    renderLocalCaseList();
    renderLocalBatchQueue();
    await fetchLocalCaseDetail(filename, activeAppProjectId);
}

async function fetchLocalCaseDetail(filename, appId) {
    try {
        const qApp = appId ? `&app_id=${encodeURIComponent(appId)}` : "";
        const res = await fetch(`/api/local_replay/case_detail?filename=${encodeURIComponent(filename)}${qApp}`);
        const data = await res.json();
        if (res.ok && data.success) {
            activeCaseDetail = data;
            localCaseStepsDirty = false;
            localCodeDirty = false;
        } else {
            activeCaseDetail = null;
        }
    } catch (e) {
        activeCaseDetail = null;
    }
    const titleEl = document.getElementById("localStageCaseTitle");
    if (titleEl) {
        titleEl.innerText = activeCaseDetail ? (activeCaseDetail.title || activeCaseDetail.filename) : "未选择用例";
    }
    syncStageToolbarState();
    renderLocalStage();
}

function _buildStepInlineEditor(step, idx) {
    const t = step.type || "tap";
    let fieldsHtml = "";
    if (t === "tap" || t === "type") {
        fieldsHtml += `
            <div class="local-step-edit-grid">
                <label>控件文字<input type="text" class="form-control form-control-sm" value="${escapeHtml(step.text || "")}" oninput="updateLocalStepField(${idx}, 'text', this.value)"></label>
                <label>资源 ID<input type="text" class="form-control form-control-sm" value="${escapeHtml(step.res_id || "")}" oninput="updateLocalStepField(${idx}, 'res_id', this.value)"></label>
                <label>X 比例 (0~1)<input type="number" step="0.01" min="0" max="1" class="form-control form-control-sm" value="${step.rel_x ?? ""}" oninput="updateLocalStepField(${idx}, 'rel_x', this.value)"></label>
                <label>Y 比例 (0~1)<input type="number" step="0.01" min="0" max="1" class="form-control form-control-sm" value="${step.rel_y ?? ""}" oninput="updateLocalStepField(${idx}, 'rel_y', this.value)"></label>
            </div>
        `;
        if (t === "type") {
            fieldsHtml += `
                <label class="mt-2 d-block local-step-field">输入文本
                    <input type="text" class="form-control form-control-sm" value="${escapeHtml(step.input_text || "")}" oninput="updateLocalStepField(${idx}, 'input_text', this.value)">
                </label>
            `;
        }
    } else if (t === "swipe") {
        const dir = step.direction || "up";
        fieldsHtml += `
            <div class="local-step-edit-grid">
                <label>方向
                    <select class="form-select form-select-sm" onchange="updateLocalStepField(${idx}, 'direction', this.value)">
                        <option value="up" ${dir === "up" ? "selected" : ""}>上滑 (up)</option>
                        <option value="down" ${dir === "down" ? "selected" : ""}>下滑 (down)</option>
                        <option value="left" ${dir === "left" ? "selected" : ""}>左滑 (left)</option>
                        <option value="right" ${dir === "right" ? "selected" : ""}>右滑 (right)</option>
                    </select>
                </label>
                <label>次数<input type="number" min="1" max="10" class="form-control form-control-sm" value="${step.repeat || 1}" oninput="updateLocalStepField(${idx}, 'repeat', this.value)"></label>
            </div>
        `;
    } else if (t === "wait") {
        fieldsHtml += `
            <label class="local-step-field">等待秒数
                <input type="number" step="0.5" min="0.5" max="30" class="form-control form-control-sm" value="${step.seconds || 1}" oninput="updateLocalStepField(${idx}, 'seconds', this.value)">
            </label>
        `;
    } else if (t === "assert_text") {
        fieldsHtml += `
            <label class="local-step-field">预期界面包含文字（UI 树 + 本地 OCR 双模验证）
                <input type="text" class="form-control form-control-sm" value="${escapeHtml(step.expected || "")}" oninput="updateLocalStepField(${idx}, 'expected', this.value)">
            </label>
        `;
    }

    return `
        <div class="local-step-editor" onclick="event.stopPropagation()">
            <div class="local-step-edit-grid mb-2">
                <label>步骤类型
                    <select class="form-select form-select-sm" onchange="changeLocalStepType(${idx}, this.value)">
                        <option value="tap" ${t === "tap" ? "selected" : ""}>点击控件/坐标</option>
                        <option value="type" ${t === "type" ? "selected" : ""}>输入文本</option>
                        <option value="swipe" ${t === "swipe" ? "selected" : ""}>滑动屏幕</option>
                        <option value="wait" ${t === "wait" ? "selected" : ""}>等待稳定</option>
                        <option value="back" ${t === "back" ? "selected" : ""}>系统返回键</option>
                        <option value="assert_text" ${t === "assert_text" ? "selected" : ""}>屏幕文字断言</option>
                    </select>
                </label>
                <label>步骤说明
                    <input type="text" class="form-control form-control-sm" value="${escapeHtml(step.label || "")}" oninput="updateLocalStepField(${idx}, 'label', this.value)">
                </label>
            </div>
            ${fieldsHtml}
        </div>
    `;
}

function renderLocalStage() {
    const body = document.getElementById("localStageBody");
    if (!body) return;
    if (!activeCaseDetail) {
        body.innerHTML = `<div class="local-v2-empty">选择左侧用例即可查看步骤、编辑断言或实时回放</div>`;
        syncStageToolbarState();
        return;
    }

    if (localStageTab === "code") {
        const cmdPath = `tests/solidified/${activeCaseDetail.app_id}/${activeCaseDetail.filename}`;
        body.innerHTML = `
            <div class="local-code-wrap">
                <div class="local-code-meta">
                    <span class="font-monospace text-truncate">${escapeHtml(cmdPath)}</span>
                    <button type="button" class="local-v2-ghost-btn" onclick="copyLocalPytestCommand('${_escapeAttr(cmdPath)}')">
                        <i class="bi bi-clipboard"></i><span>复制 pytest 命令</span>
                    </button>
                </div>
                <textarea id="localCodeEditorTextarea" class="local-code-editor" spellcheck="false"
                          oninput="onLocalCodeEditorInput(this.value)">${escapeHtml(activeCaseDetail.code || "")}</textarea>
            </div>
        `;
        syncStageToolbarState();
        return;
    }

    const activeCaseRun = (activeLocalRunState && activeLocalRunState.cases)
        ? activeLocalRunState.cases.find(x => x.filename === activeCaseDetail.filename)
        : null;
    const savedLastRun = (!localCaseStepsDirty && activeCaseDetail.last_run && Array.isArray(activeCaseDetail.last_run.steps) && activeCaseDetail.last_run.steps.length > 0)
        ? activeCaseDetail.last_run
        : null;

    const editableSteps = activeCaseDetail.steps || [];
    if (editableSteps.length === 0 && !activeCaseRun) {
        body.innerHTML = `
            <div class="local-v2-empty">
                <div>当前脚本为自定义 Pytest 用例，暂未提取到可视化步骤</div>
                <button type="button" class="local-v2-ghost-btn mt-2" onclick="switchLocalStageTab('code')">查看 / 编辑 Python 源码</button>
            </div>
        `;
        syncStageToolbarState();
        return;
    }

    // 运行态或最近运行且未处于本地编辑态时，合并展示步骤执行状态与引导步
    const runtimeSteps = (!localCaseStepsDirty && activeCaseRun && activeCaseRun.steps)
        ? activeCaseRun.steps
        : (savedLastRun ? savedLastRun.steps : null);

    let html = `<div class="local-timeline">`;
    if (runtimeSteps) {
        const launchStep = runtimeSteps.find(s => s.id === "step_0" || s.type === "launch" || s.type === "pytest");
        if (launchStep) {
            const stCls = (launchStep.status || "PENDING").toLowerCase();
            html += `
                <div class="local-step-card is-boot is-${stCls}">
                    <div class="local-step-main">
                        <span class="local-step-dot"></span>
                        <span class="local-step-kind">${escapeHtml(STEP_TYPE_LABELS[launchStep.type] || "引导")}</span>
                        <span class="local-step-label">${escapeHtml(launchStep.label || "")}</span>
                        <span class="local-step-meta">${escapeHtml(launchStep.detail || "")} ${launchStep.duration ? `· ${escapeHtml(launchStep.duration)}` : ""}</span>
                    </div>
                </div>
            `;
        }
    }

    editableSteps.forEach((step, idx) => {
        const rt = runtimeSteps
            ? (runtimeSteps.find(r => r.id && r.id === step.id) || runtimeSteps[idx + 1] || null)
            : null;
        const st = rt ? (rt.status || "PENDING") : "IDLE";
        const stCls = st.toLowerCase();
        const isEditing = (editingStepIdx === idx);
        const typeLabel = STEP_TYPE_LABELS[step.type] || step.type || "动作";
        const isAssert = step.type === "assert_text";

        let statusBadge = "";
        if (st === "RUNNING") statusBadge = `<span class="local-step-state is-running">执行中...</span>`;
        else if (st === "PASS") statusBadge = `<span class="local-step-state is-pass">${escapeHtml(rt.duration || "通过")}</span>`;
        else if (st === "FAIL") statusBadge = `<span class="local-step-state is-fail">失败</span>`;
        else if (st === "STOPPED") statusBadge = `<span class="local-step-state">已停</span>`;
        else if (st === "SKIPPED") statusBadge = `<span class="local-step-state opacity-50">跳过</span>`;

        const failDiagHtml = (st === "FAIL" && rt) ? `
            <div class="local-step-fail-box" onclick="event.stopPropagation()">
                <div class="local-step-fail-msg">${escapeHtml(rt.detail || "步骤执行失败")}</div>
                ${rt.screenshot ? `
                    <div class="local-step-fail-media">
                        <img src="${escapeHtml(rt.screenshot)}" alt="失败截图" onclick="openLocalShotLightbox('${_escapeAttr(rt.screenshot)}')" title="点击放大查看失败瞬间画面">
                    </div>
                ` : ""}
                <div class="mt-2">
                    <button type="button" class="local-v2-ghost-btn is-accent" onclick="repairCurrentCaseWithAi()">
                        <i class="bi bi-stars"></i><span>AI 修复此用例</span>
                    </button>
                </div>
            </div>
        ` : "";

        html += `
            <div class="local-step-card is-${stCls} ${isAssert ? "is-assert" : ""} ${isEditing ? "is-editing" : ""}" onclick="toggleEditLocalStep(${idx})">
                <div class="local-step-main">
                    <span class="local-step-num">${idx + 1}</span>
                    <span class="local-step-dot"></span>
                    <span class="local-step-kind ${isAssert ? "is-assert" : ""}">${escapeHtml(typeLabel)}</span>
                    <span class="local-step-label" title="${escapeHtml(step.label || "")}">${escapeHtml(step.label || _fallbackStepLabel(step))}</span>
                    <div class="local-step-right" onclick="event.stopPropagation()">
                        ${(rt && rt.detail && st === "PASS") ? `<span class="local-step-detail">${escapeHtml(rt.detail)}</span>` : ""}
                        ${statusBadge}
                        <div class="local-step-ops">
                            <button type="button" class="local-v2-micro-btn" onclick="moveLocalStep(${idx}, -1)" title="上移"><i class="bi bi-arrow-up"></i></button>
                            <button type="button" class="local-v2-micro-btn" onclick="moveLocalStep(${idx}, 1)" title="下移"><i class="bi bi-arrow-down"></i></button>
                            <button type="button" class="local-v2-micro-btn is-danger" onclick="removeLocalStep(${idx})" title="删除"><i class="bi bi-x"></i></button>
                        </div>
                    </div>
                </div>
                ${isEditing ? _buildStepInlineEditor(step, idx) : ""}
                ${failDiagHtml}
            </div>
        `;
    });

    html += `</div>`;
    body.innerHTML = html;
    syncStageToolbarState();
}

function _fallbackStepLabel(step) {
    if (step.type === "tap") return step.text ? `点击【${step.text}】` : "点击目标";
    if (step.type === "type") return `输入 ${step.input_text || ""}`;
    if (step.type === "swipe") return `向 ${step.direction || "up"} 滑动`;
    if (step.type === "wait") return `等待 ${step.seconds || 1} 秒`;
    if (step.type === "back") return "按返回键";
    if (step.type === "assert_text") return `断言包含「${step.expected || ""}」`;
    return "步骤";
}

function toggleEditLocalStep(idx) {
    editingStepIdx = (editingStepIdx === idx) ? null : idx;
    renderLocalStage();
}

function updateLocalStepField(idx, field, val) {
    if (!activeCaseDetail || !activeCaseDetail.steps[idx]) return;
    const step = activeCaseDetail.steps[idx];
    if (field === "rel_x" || field === "rel_y" || field === "seconds") {
        step[field] = val === "" ? null : Number(val);
    } else if (field === "repeat") {
        step[field] = Math.max(1, parseInt(val || "1", 10) || 1);
    } else {
        step[field] = val;
    }
    localCaseStepsDirty = true;
    syncStageToolbarState();
}

function changeLocalStepType(idx, newType) {
    if (!activeCaseDetail || !activeCaseDetail.steps[idx]) return;
    const step = activeCaseDetail.steps[idx];
    step.type = newType;
    if (newType === "swipe") {
        step.direction = step.direction || "up";
        step.repeat = step.repeat || 1;
    } else if (newType === "wait") {
        step.seconds = step.seconds || 2;
    }
    step.label = _fallbackStepLabel(step);
    localCaseStepsDirty = true;
    renderLocalStage();
}

function addLocalStepInline() {
    if (!activeCaseDetail) return;
    if (!Array.isArray(activeCaseDetail.steps)) activeCaseDetail.steps = [];
    activeCaseDetail.steps.push({
        id: `step_${activeCaseDetail.steps.length + 1}`,
        type: "assert_text",
        label: "新增屏幕文字断言",
        expected: "",
    });
    editingStepIdx = activeCaseDetail.steps.length - 1;
    localCaseStepsDirty = true;
    renderLocalStage();
}

function moveLocalStep(idx, delta) {
    if (!activeCaseDetail || !Array.isArray(activeCaseDetail.steps)) return;
    const target = idx + delta;
    if (target < 0 || target >= activeCaseDetail.steps.length) return;
    const arr = activeCaseDetail.steps;
    [arr[idx], arr[target]] = [arr[target], arr[idx]];
    if (editingStepIdx === idx) editingStepIdx = target;
    localCaseStepsDirty = true;
    renderLocalStage();
}

function removeLocalStep(idx) {
    if (!activeCaseDetail || !Array.isArray(activeCaseDetail.steps)) return;
    activeCaseDetail.steps.splice(idx, 1);
    editingStepIdx = null;
    localCaseStepsDirty = true;
    renderLocalStage();
}

function onLocalCodeEditorInput(val) {
    if (!activeCaseDetail) return;
    activeCaseDetail.code = val;
    localCodeDirty = true;
    syncStageToolbarState();
}

async function saveLocalStageChanges() {
    if (!activeCaseDetail) return;
    if (localStageTab === "code") {
        const form = new FormData();
        form.append("filename", activeCaseDetail.filename);
        form.append("content", activeCaseDetail.code || "");
        if (activeCaseDetail.app_id) form.append("app_id", activeCaseDetail.app_id);
        const res = await fetch("/api/solidified_cases/save", { method: "POST", body: form });
        const data = await res.json();
        if (data.success) {
            localCodeDirty = false;
            await loadSolidifiedCasesWorkspace(activeAppProjectId);
        }
        return;
    }

    const res = await fetch("/api/local_replay/case_steps", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            filename: activeCaseDetail.filename,
            app_id: activeCaseDetail.app_id || activeAppProjectId,
            steps: activeCaseDetail.steps || [],
        }),
    });
    const data = await res.json();
    if (res.ok && data.success) {
        activeCaseDetail.steps = data.steps;
        activeCaseDetail.code = data.code;
        activeCaseDetail.missing_assertion = data.missing_assertion;
        localCaseStepsDirty = false;
        editingStepIdx = null;
        await loadSolidifiedCasesWorkspace(activeAppProjectId);
    }
}

function copyLocalPytestCommand(relPath) {
    const cmd = `pytest "${relPath}" -v -s`;
    if (navigator.clipboard) navigator.clipboard.writeText(cmd).catch(() => {});
    const prog = document.getElementById("localRunProgressText");
    if (prog) prog.innerText = "已复制 pytest 命令";
}

function onClickLocalPrimaryRun() {
    if (_isRunActiveState(activeLocalRunState)) {
        stopLocalReplay();
        return;
    }
    const sel = Array.from(selectedLocalCaseFiles);
    if (sel.length > 0) {
        startLocalReplay(sel);
    } else if (selectedLocalFilename) {
        startLocalReplay([selectedLocalFilename]);
    } else {
        const allNames = getFilteredLocalCases().map(c => c.filename);
        if (allNames.length > 0) startLocalReplay(allNames);
    }
}

async function startLocalReplay(filenames) {
    if (_isRunActiveState(activeLocalRunState)) return;
    if (!filenames || filenames.length === 0) return;

    if (localCaseStepsDirty || localCodeDirty) {
        await saveLocalStageChanges();
    }

    const { deviceId, appPackage } = getLocalTargetContext();
    try {
        const res = await fetch("/api/local_replay/start", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                app_id: activeAppProjectId,
                filenames: filenames,
                device_id: deviceId || undefined,
                app_package: appPackage || undefined,
                launch_mode: localLaunchMode,
            }),
        });
        const data = await res.json();
        if (!data.success) {
            const prog = document.getElementById("localRunProgressText");
            if (prog) {
                prog.className = "local-run-progress-text is-fail";
                prog.innerText = data.message || "无法启动回放";
            }
            return;
        }

        activeLocalRunId = data.run_id;
        activeLocalRunState = data.state;
        lastPlayedTouchSeq = 0;

        if (activeLocalRunState.cases && activeLocalRunState.cases.length > 0) {
            const firstFn = activeLocalRunState.cases[0].filename;
            if (selectedLocalFilename !== firstFn) {
                await selectLocalCase(firstFn);
            }
        }
        renderLocalBatchQueue();
        renderLocalCaseList();
        renderLocalStage();
        startLocalRunPolling();
        scheduleNextLocalEmbeddedFrame(120);
    } catch (e) {
        const prog = document.getElementById("localRunProgressText");
        if (prog) {
            prog.className = "local-run-progress-text is-fail";
            prog.innerText = `启动异常: ${e.message || e}`;
        }
    }
}

async function stopLocalReplay() {
    if (!activeLocalRunId) return;
    try {
        const res = await fetch(`/api/local_replay/runs/${encodeURIComponent(activeLocalRunId)}/stop`, { method: "POST" });
        const data = await res.json();
        if (data.success && activeLocalRunState) {
            activeLocalRunState.status = data.status || "STOPPING";
            syncLocalPrimaryControls();
        }
    } catch (e) {
        console.warn("停止回放异常:", e);
    }
}

function startLocalRunPolling() {
    if (localRunPollTimer) clearTimeout(localRunPollTimer);
    const tick = async () => {
        if (!activeLocalRunId) return;
        try {
            const res = await fetch(`/api/local_replay/runs/${encodeURIComponent(activeLocalRunId)}`);
            if (!res.ok) return;
            const data = await res.json();
            if (!data.success || !data.state) return;

            activeLocalRunState = data.state;
            if (activeLocalRunState.last_touch && activeLocalRunState.last_touch.seq > lastPlayedTouchSeq) {
                lastPlayedTouchSeq = activeLocalRunState.last_touch.seq;
                playLocalEmbeddedTouch(activeLocalRunState.last_touch.x, activeLocalRunState.last_touch.y, activeLocalRunState.last_touch.label);
            }

            (activeLocalRunState.cases || []).forEach(c => {
                localCaseRunStates[c.filename] = c;
            });

            renderLocalBatchQueue();
            renderLocalCaseList();
            renderLocalStage();

            if (_isRunActiveState(activeLocalRunState)) {
                localRunPollTimer = setTimeout(tick, 450);
            } else {
                localRunPollTimer = null;
                await loadSolidifiedCasesWorkspace(activeAppProjectId);
            }
        } catch (e) {
            localRunPollTimer = setTimeout(tick, 1000);
        }
    };
    localRunPollTimer = setTimeout(tick, 300);
}

async function deleteLocalCaseDirect(filename, appId) {
    if (!confirm(`确定删除本地回归脚本「${filename}」吗？此操作不可撤销。`)) return;
    try {
        const form = new FormData();
        form.append("filename", filename);
        if (appId || activeAppProjectId) form.append("app_id", appId || activeAppProjectId);
        const res = await fetch("/api/solidified_cases/delete", { method: "POST", body: form });
        const data = await res.json();
        const progEl = document.getElementById("localRunProgressText");
        if (data.success) {
            selectedLocalCaseFiles.delete(filename);
            delete localCaseRunStates[filename];
            if (selectedLocalFilename === filename) {
                selectedLocalFilename = null;
                activeCaseDetail = null;
            }
            if (progEl) progEl.innerText = "已删除脚本";
            if (typeof loadAppProjects === "function") await loadAppProjects();
            await loadSolidifiedCasesWorkspace(activeAppProjectId);
        } else if (progEl) {
            progEl.className = "local-run-progress-text is-fail";
            progEl.innerText = data.message || "删除失败";
        }
    } catch (e) {
        const progEl = document.getElementById("localRunProgressText");
        if (progEl) {
            progEl.className = "local-run-progress-text is-fail";
            progEl.innerText = `删除异常: ${e.message || e}`;
        }
    }
}

function replayLocalCaseDirect(filename) {
    if (!filename) return;
    selectedLocalFilename = filename;
    startLocalReplay([filename]);
}

function runBatchLocalRegression() {
    const sel = Array.from(selectedLocalCaseFiles);
    const targets = sel.length > 0 ? sel : getFilteredLocalCases().map(c => c.filename);
    startLocalReplay(targets);
}

window.openLocalCaseAndRun = async function (filename, appId) {
    if (appId && appId !== activeAppProjectId && typeof selectAppProject === "function") {
        activeAppProjectId = appId;
    }
    if (typeof currentWorkspaceMode !== "undefined" && currentWorkspaceMode !== "local" && typeof switchMainWorkspaceMode === "function") {
        await switchMainWorkspaceMode("local");
    } else {
        await loadSolidifiedCasesWorkspace(activeAppProjectId);
    }
    if (filename) {
        await selectLocalCase(filename);
        await startLocalReplay([filename]);
    }
};

function repairCurrentCaseWithAi() {
    if (!activeCaseDetail) return;
    const rt = (activeLocalRunState && activeLocalRunState.cases)
        ? activeLocalRunState.cases.find(c => c.filename === activeCaseDetail.filename)
        : (activeCaseDetail.last_run || null);
    const failStep = (rt && Array.isArray(rt.steps)) ? rt.steps.find(s => s.status === "FAIL") : null;
    const failHint = failStep
        ? `最近运行在「${failStep.label}」失败（原因：${failStep.detail || rt.error_summary || "界面变化"}）。`
        : "";
    const prompt = `请帮我重新执行并修复本地回归脚本 ${activeCaseDetail.filename}（${activeCaseDetail.title || ""}）。${failHint}完成后固化更新该用例步骤与断言。`;
    if (typeof switchMainWorkspaceMode === "function") {
        switchMainWorkspaceMode("ai");
    }
    if (typeof fillPrompt === "function") {
        fillPrompt(prompt);
    }
}

// ================= 嵌入式真机实时画面引擎 =================

function syncLocalDevicePaneInfo() {
    const { deviceId } = getLocalTargetContext();
    const titleEl = document.getElementById("localDevicePaneTitle");
    const dotEl = document.getElementById("localLiveDot");
    const devObj = (availableDevices || []).find(d => d.id === deviceId);
    if (titleEl) {
        titleEl.innerText = deviceId ? (devObj ? `${devObj.model}` : deviceId) : "未连接真机";
    }
    if (dotEl) {
        dotEl.classList.toggle("is-online", !!deviceId);
    }
}

function scheduleNextLocalEmbeddedFrame(delayMs) {
    if (localEmbeddedTimer) {
        clearTimeout(localEmbeddedTimer);
        localEmbeddedTimer = null;
    }
    if (typeof currentWorkspaceMode !== "undefined" && currentWorkspaceMode !== "local") return;
    if (localScreenCollapsed || document.hidden) return;
    const interval = delayMs ?? (_isRunActiveState(activeLocalRunState) ? 500 : 1500);
    localEmbeddedTimer = setTimeout(() => refreshLocalEmbeddedFrame(false), interval);
}

function refreshLocalEmbeddedFrame(manual) {
    if (typeof currentWorkspaceMode !== "undefined" && currentWorkspaceMode !== "local") return;
    if (localScreenCollapsed) return;
    syncLocalDevicePaneInfo();

    const { deviceId } = getLocalTargetContext();
    const img = document.getElementById("localEmbeddedScreenImg");
    const ph = document.getElementById("localEmbeddedScreenPlaceholder");
    if (!deviceId || !img) {
        if (img) img.classList.add("d-none");
        if (ph) ph.classList.remove("d-none");
        scheduleNextLocalEmbeddedFrame(2500);
        return;
    }

    const url = `/api/devices/${encodeURIComponent(deviceId)}/screenshot?t=${Date.now()}&format=jpeg`;
    const loader = new Image();
    loader.onload = () => {
        if (typeof currentWorkspaceMode !== "undefined" && currentWorkspaceMode !== "local") return;
        img.src = url;
        img.classList.remove("d-none");
        if (ph) ph.classList.add("d-none");
        if (!manual) scheduleNextLocalEmbeddedFrame();
    };
    loader.onerror = () => {
        if (!manual) scheduleNextLocalEmbeddedFrame(2500);
    };
    loader.src = url;
}

function playLocalEmbeddedTouch(rx, ry, label) {
    const ripple = document.getElementById("localEmbeddedTouchRipple");
    const lblEl = document.getElementById("localEmbeddedTouchLabel");
    const box = document.getElementById("localEmbeddedScreenBox");
    const img = document.getElementById("localEmbeddedScreenImg");
    if (ripple && rx != null && ry != null) {
        if (box && img && !img.classList.contains("d-none")) {
            const br = box.getBoundingClientRect();
            const ir = img.getBoundingClientRect();
            if (ir.width > 10 && ir.height > 10) {
                ripple.style.left = `${Math.round(ir.left - br.left + rx * ir.width)}px`;
                ripple.style.top = `${Math.round(ir.top - br.top + ry * ir.height)}px`;
            } else {
                ripple.style.left = `${Math.round(rx * 100)}%`;
                ripple.style.top = `${Math.round(ry * 100)}%`;
            }
        } else {
            ripple.style.left = `${Math.round(rx * 100)}%`;
            ripple.style.top = `${Math.round(ry * 100)}%`;
        }
        ripple.classList.remove("is-active");
        void ripple.offsetWidth;
        ripple.classList.add("is-active");
    }
    if (lblEl && label) {
        lblEl.innerText = label;
        lblEl.classList.remove("d-none");
        clearTimeout(lblEl._hideTimer);
        lblEl._hideTimer = setTimeout(() => lblEl.classList.add("d-none"), 1600);
    }
}

async function handleLocalScreenClick(event) {
    const img = document.getElementById("localEmbeddedScreenImg");
    if (!img || img.classList.contains("d-none")) return;
    const rect = img.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const rx = (event.clientX - rect.left) / rect.width;
    const ry = (event.clientY - rect.top) / rect.height;
    if (rx < 0 || rx > 1 || ry < 0 || ry > 1) return;

    playLocalEmbeddedTouch(rx, ry, "手动点击");
    const { deviceId } = getLocalTargetContext();
    if (!deviceId) return;
    try {
        await fetch("/api/device/tap", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ device_id: deviceId, norm_x: rx, norm_y: ry }),
        });
        setTimeout(() => refreshLocalEmbeddedFrame(true), 450);
    } catch (e) {
        console.warn("真机点击失败:", e);
    }
}

async function sendLocalDeviceKey(key) {
    const { deviceId } = getLocalTargetContext();
    if (!deviceId) return;
    try {
        await fetch("/api/device/key", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ device_id: deviceId, key: key }),
        });
        setTimeout(() => refreshLocalEmbeddedFrame(true), 450);
    } catch (e) {
        console.warn("发送按键失败:", e);
    }
}

function toggleLocalDevicePane() {
    localScreenCollapsed = !localScreenCollapsed;
    const grid = document.getElementById("localWorkbenchGrid");
    const pane = document.getElementById("localDevicePane");
    if (grid) grid.classList.toggle("device-collapsed", localScreenCollapsed);
    if (pane) pane.classList.toggle("is-collapsed", localScreenCollapsed);
    if (localScreenCollapsed) {
        if (localEmbeddedTimer) {
            clearTimeout(localEmbeddedTimer);
            localEmbeddedTimer = null;
        }
    } else {
        refreshLocalEmbeddedFrame(false);
    }
}

function openLocalShotLightbox(url) {
    const box = document.getElementById("localShotLightbox");
    const img = document.getElementById("localShotLightboxImg");
    if (!box || !img || !url) return;
    img.src = url;
    box.classList.remove("d-none");
}

function closeLocalShotLightbox() {
    const box = document.getElementById("localShotLightbox");
    if (box) box.classList.add("d-none");
}

window.onEnterLocalRegressionMode = function () {
    syncLocalDevicePaneInfo();
    setLocalLaunchMode(localLaunchMode);
    refreshLocalEmbeddedFrame(false);
    if (_isRunActiveState(activeLocalRunState) && !localRunPollTimer) {
        startLocalRunPolling();
    }
};

window.onLeaveLocalRegressionMode = function () {
    if (localEmbeddedTimer) {
        clearTimeout(localEmbeddedTimer);
        localEmbeddedTimer = null;
    }
};
