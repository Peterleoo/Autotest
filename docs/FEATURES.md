# Autotest 功能清单

> 按当前代码（2026-11-28，分支 `peterleo`）核对整理。README 偏宣传口径，本文以代码实际行为为准；与 README 不一致处见文末「现状与差异」。

## 一句话定位

本机运行的移动端 AI 测试工作台：用自然语言描述测试目标，AI 在 USB 连接的 Android 真机上规划并执行，产出测试报告；跑通的流程可固化为不依赖大模型的 Python 回归脚本。

## 1. 测试会话（核心流程）

| 功能 | 说明 | 主要代码 |
|---|---|---|
| 自然语言建任务 | 输入目标 → AI 规划步骤 → 用户审批（可补充澄清）→ 真机执行 | `core/task_conversation.py`、`core/task_planning.py` |
| 多轮对话 | 同一会话内追加指令、纠偏、补充目标；支持指代消解与工作记忆 | `core/task_conversation.py`、`core/memory_manager.py` |
| 执行控制 | 暂停 / 继续 / 停止；输入"停止""取消"等词会被识别为控制指令 | `web/routers/sessions.py` |
| 人机协同（HITL） | 遇到短信验证码、需人工判断的决策时挂起，等用户在卡片中填写或选择 | `core/skills/sms_code_skill.py`、`web/static/js/decision-modal.js` |
| 验收与返工 | 对结果"验收"或"返工"重跑 | `/api/sessions/{id}/accept`、`/rework` |
| 上下文压缩 | 查看 Token 压力，长会话可手动压缩 | `/compact`、`/token_pressure`、`core/token_usage.py` |
| 会话管理 | 列表、重命名、删除、查看原始日志；历史持久化到 `data/sessions/` | `core/task_timeline.py` |
| 时间线契约 | 前端只渲染白名单内的 Block 类型（思考、步骤、总结、故障诊断等），未知类型安全降级 | `core/timeline_manager.py` |

## 2. AI 执行引擎

| 功能 | 说明 | 主要代码 |
|---|---|---|
| 测试智能体主循环 | 感知屏幕 → 大模型决策 → 执行动作 → 循环，直到完成或受阻 | `ai_engine/test_agent.py` |
| 分层感知 | 优先用 UI 控件树文本决策；控件稀疏时补本地 OCR；仍不够才截图走视觉模型 | `ai_engine/screen_parser.py`、`core/vision_ocr.py` |
| 感知缓存 | 减少重复截屏和 uiautomator dump | `core/frame_cache.py` |
| 原子动作 | 点击、滑动、输入、按键、断言 | `ai_engine/action_executor.py` |
| 中文输入 | 借助 Appium Settings 的 UnicodeIME 在真机输入中文 | `ai_engine/chinese_input.py` |
| 表单与凭证注入 | 遇到登录页时自动填入为该应用配置的测试账号，并在计划中插入"自愈"步骤 | `ai_engine/form_filler.py`、`core/credential_manager.py` |
| 独立核验门禁 | 由独立的核验器判定"是否真的完成"，拒绝未进入目标页就宣称通过；核心断言被跳过时判为 BLOCKED | `ai_engine/verifier.py` |
| 技能插件 | 权限弹窗处理、滑块验证码、短信验证码 | `core/skills/` |
| 应用经验库 | 按应用记录踩坑经验，下次执行时注入提示 | `core/app_lessons_manager.py` |

## 3. 真机与设备

| 功能 | 说明 | 主要代码 |
|---|---|---|
| 设备发现 | 列出 Android 真机（品牌、型号、ROM、系统版本、输入通道健康度） | `web/routers/devices.py` |
| 原生 ADB 驱动 | 直接通过 adb 操作真机 | `core/native_adb_driver.py` |
| adb 路径解析 | `ADB_PATH` → PATH → SDK 常见路径，全项目统一 | `core/app_manager.py: resolve_adb` |
| 前置检查 | 未连真机或设备离线时拒绝建任务；待测包安装失败即阻断 | `/api/system/preflight` |
| 实时投屏与远程操作 | 网页查看真机画面，可点击、滑动、发按键 | `core/screen_stream_hub.py`、`/api/device/*` |
| scrcpy 硬件推流 | 可选；用 H.264 推流代替反复截屏，降低真机耗电，未就绪时自动回退截屏 | `core/scrcpy_stream.py`、`tools/fetch_scrcpy_server.py` |
| 执行看门狗 | 监测设备掉线与卡死并尝试自愈 | `core/device_watchdog.py` |
| 设备故障知识库 | 按机型匹配已知问题（如小米需开"USB 调试（安全设置）"）；未知问题交大模型分析后追加入库 | `core/device_knowledge_manager.py`、`data/device_knowledge.json` |
| 设备上下文检查 | 读取前台应用、已装应用、应用名 | `core/device_context_inspector.py` |

## 4. 待测应用管理

| 功能 | 说明 | 主要代码 |
|---|---|---|
| 安装包管理 | 扫描 `apps/` 下的 APK、上传、删除、安装到真机、检查是否已安装 | `web/routers/apps.py`、`core/app_manager.py` |
| 二维码 / 蒲公英下载 | 从分发链接下载安装包 | `/api/download_qr`、`tools/pgyer_helper.py` |
| 测试凭证 | 为每个应用保存测试账号密码，供登录注入使用 | `/api/apps/credentials` |
| 推荐用例 | 按所选应用生成推荐用例卡片，支持"换一批" | 前端 `app.js` |

## 5. 需求驱动的用例套件

| 功能 | 说明 | 主要代码 |
|---|---|---|
| 文档上传与提取 | 支持 docx、PDF、Markdown、txt | `core/document_extractor.py` |
| 用例提炼 | 从需求文档生成带模块、优先级（P0–P2）、断言的用例套件 | `core/test_spec_synthesizer.py` |
| 用户旅程合成 | 生成端到端旅程用例 | `core/journey_synthesizer.py` |
| 套件编排 | 时间线内编辑标题和目标、勾选、调序、增删 | 前端 suite_builder 卡片 |
| 串联执行 | 按顺序连续执行，用例间保留应用状态（不杀进程、保留登录态） | `core/task_suite.py` |
| 文档相关性校验 | 文档与待测应用不相关时先拦截，用户可修改或强制执行 | `doc_mismatch_guard`、`/force_run_doc_suite` |
| 套件存储 | 保存到 `data/test_suites/`，可再次运行 | `/api/test_suite/*` |

## 6. 脚本固化与回归

| 功能 | 说明 | 主要代码 |
|---|---|---|
| 一键固化 | 把通过的执行轨迹编译成纯 Python 脚本，存到 `tests/solidified/` | `ai_engine/solidifier.py` |
| 本地用例看板 | 已固化脚本的分类、查看、编辑、删除 | `/api/solidified_cases/*` |
| 回放 | 单个或批量运行固化脚本（pytest），不调用大模型 | `/api/solidified_cases/batch_run`、`/api/run_pytest` |
| 交付物 | 会话产出的脚本登记与重放 | `core/deliverables_manager.py` |
| Webhook 触发回归 | 供 CI 调用触发回归 | `/api/webhook/regression` |

## 7. 报告

| 功能 | 说明 | 主要代码 |
|---|---|---|
| Markdown 测试报告 | 每次执行生成报告，可在线查看和删除 | `core/report_generator.py`、`/api/reports/*` |
| 兼容性矩阵 | 按会话汇总设备兼容性结果 | `/compatibility_matrix`、`web/static/js/compat-matrix.js` |
| 视觉证据 | 关键步骤截图留证 | `core/visual_evidence.py` |
| 数据保留 | 按修改时间清理过期报告和会话 | `core/retention.py` |

## 8. 大模型通道

在设置页切换，默认 `hermes`；配置由 `config/ai_config.py` 读取 `.env`。

| 通道 | 说明 |
|---|---|
| Hermes | 默认通道 |
| Antigravity（Google） | 网页内 OAuth 登录、切换模型；另有可选的本机 OpenAI 协议桥接 `tools/antigravity_bridge.py` |
| 本机 Codex | 复用本机 ChatGPT 登录（`codex app-server`），设置页有"Codex 官方授权"入口；默认关闭 |
| DeepSeek / Claude / Gemini / OpenAI 兼容 | 通过 API Key 接入 |

其他：模型列表拉取、连接测试、真实 Token 用量统计（`core/token_usage.py`）。

## 9. 工作台界面

- 三栏布局：左侧会话列表；中间对话时间线（可折叠的思考过程、步骤进度、结论）；右侧日志与投屏面板。
- 两种模式："AI 测试"和"本地用例看板"。
- 新手 4 步引导（确认真机 → 选应用 → 选模型 → 输入目标）。
- 结论首次生成时以打字机效果输出，刷新或查看历史时直接显示全文。

## 10. 安全与访问控制

| 功能 | 说明 | 主要代码 |
|---|---|---|
| 仅本机访问 | 非回环地址的 HTTP / WebSocket 请求一律 403，防止局域网借用本机模型账号；`AUTOTEST_ALLOW_REMOTE=1` 可放开 | `web/loopback_guard.py` |
| CSRF 防护 | 校验写请求的 Origin / Referer | `web/csrf.py` |
| 凭据不入库 | OAuth 客户端凭据、令牌、`.env` 均被 git 忽略 | `core/antigravity_credentials.py` |
| 邀请码 | 授权状态与邀请码校验 | `core/auth_manager.py` |

## 现状与差异（需要知道的）

1. **iOS 执行是演示流程**：`core/task_device_pipeline.py` 的 `_run_ios_pipeline` 只按步骤输出写死的日志并直接判定通过，没有真正连接 Appium/WDA。设备列表中的 iOS 节点也是按配置生成的固定条目（`web/routers/devices.py: _build_ios_node`）。`core/driver_factory.py` 有 iOS Appium 驱动的创建代码，但这条流水线没有用到它。
2. **存在 mock 流水线**：`test_mode == "local"` 或设备 ID 含 `mock` / `simulator` 时走 `_run_mock_pipeline`（`core/task_runtime.py`）。README 中"坚决剔除任何隐式 Mock 降级"的说法与此不符。
3. **邀请码是本地规则**：未配置 `PM_HARNESS_AUTH_URL` 时，以 `PM-`、`AUTOTEST-`、`VIP-`、`XH-` 开头且不少于 8 位的码，或含 `VIP` 的码，都判为有效，不构成真正的授权控制。
4. **README 未覆盖的近期功能**：本机 Codex 通道、仅本机访问、CSRF 防护、`ADB_PATH`、scrcpy 推流、看门狗、应用经验库。
5. **README 中的绝对化表述**（如"100% 确定性""彻底免疫"）没有对应的测试或度量支撑，宜按实际改写。

## 规模参考

- 后端接口 72 个（`web/routers/` 下 6 个路由模块）。
- `tests/` 下 62 个测试相关文件；`tests/solidified/` 下有若干应用的固化脚本。
