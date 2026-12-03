import time
import json
import logging
import hashlib
import subprocess
from typing import Optional, List, Dict, Any
from appium import webdriver

from core.task_common import SESSIONS_STORE_DIR
from core.llm_client import LLMClient
from core.api_client import APIClient
from ai_engine.screen_parser import ScreenParser, PerceptionMode
from ai_engine.action_executor import ActionExecutor
from core.app_lessons_manager import app_lessons_mgr
from ai_engine.verifier import TaskVerifier
from ai_engine.hitl_mixin import HITLMixin

logger = logging.getLogger("AITestAgent")

SYSTEM_PROMPT = """
你是一个资深的移动应用自动化测试 AI 智能体。你的任务是根据用户的【测试目标】，分析当前移动设备屏幕截图与视觉识别出的文字元素，进行高智力、有条理的自动化测试决策。

你支持以下操作类型（Action）：
1. tap: 点击元素。需指定 ref (如 "@e1") 或 target_index（元素编号）或 coordinates ([x, y])。强烈推荐使用 ref，零定位偏差。
2. type: 在文本框中输入。需指定 ref (如 "@e2") 或 target_index，以及 text（输入的文本）。
3. swipe: 滑动手势。需指定 direction ("up" / "down" / "left" / "right")，可选 repeat（连续重复次数，例如 {"action": "swipe", "direction": "up", "repeat": 2}，用于长列表连滑浏览）。
4. fast_forward_guide: 引导页极速穿透宏动作。当识别为新用户多页轮播引导页时优先使用，端侧自动连翻3页并轻触体验/跳过，一步直接穿透至主页！
5. press_key: 按键模拟。例如 {"action": "press_key", "key": "back"}。
6. wait: 等待页面加载。例如 {"action": "wait", "seconds": 2}。
7. call_api: 接口测试/数据交互。例如 {"action": "call_api", "method": "POST", "endpoint": "/api/v1/login", "json": {"user":"a"}, "expected_status": 200}。
8. assert_text: 文本断言。例如 {"action": "assert_text", "expected": "首页", "reason": "断言是否成功跳转"}。
9. finish: 当测试目标已经全部达成且验证通过时返回。例如 {"action": "finish", "reason": "已完整走通登录流程并断言成功"}。
10. request_human_help: 唤起人机协同协助（AI 自主发起，杜绝机械死板）。
    - 触发时机：当端侧现实出现 AI 客观上无法自行推导或无法独立完成的实体屏障（例如：真机已下发短信验证码、手机银行/安全令牌、微信扫码授权、图形拼图滑块防刷认证、需要人类指定专属个人业务账号/门店/角色数据）时果断调用。
    - 严禁滥用：若可以通过常规输入测试数据、点击返回或常规页面流转解决的问题，严禁调用该动作！
    - 数据规范：
      {
        "action": "request_human_help",
        "help_type": "input", // 可选: "input" (需要输入信息) | "manual_takeover" (需要投屏手动操作) | "choice" (单选列表)
        "title": "人机协同 · 请输入短信验证码",
        "reason": "当前页面已下发短信验证码，由于验证码发送到用户物理真机SIM卡上，AI无法凭空推导，需要人类协助提供",
        "description": "请查收真机短信并在下方输入验证码：",
        "fields": [
          {
            "key": "sms_code",
            "label": "短信验证码",
            "placeholder": "请输入 4~6 位短信验证码",
            "type": "text",
            "target_index": 5
          }
        ],
        "options": ["选项1", "选项2"], // 仅当 help_type 为 choice 时提供
        "action_button_text": "填入并继续"
      }


🔥 核心决策守则（严格遵守，严禁在 App 内盲目乱跳）：
0. 【DSH 反伪造达成铁律】：
    - 严禁掩耳盗铃！若用户的测试目标要求验证具体业务界面（如：进入房源详情、查看VR、点击咨询弹出咨询窗口、进入个人中心等），而当前真机屏幕仍停留在【登录/注册页、密码输入页、验证码拦截弹窗或网络报错页】，严禁将“拉起了登录拦截/权限控制正常”诡辩为“目标已达成”并调用 finish！
    - 系统配备了独立的 DSH 核验门禁（TaskVerifier），任何在拦截页面擅自调用 finish 的企图都会被一票否决！
    - 若当前处于登录页，优先识别输入框调用 type 注入预设账号密码登录，或点击一键登录放行；只有真正进入目标业务窗口后方可调用 finish！
    - 【严禁捏造虚假登录账号与密码】：遇到任何登录、鉴权、绑定手机号界面时，严禁自行臆造手机号、账号或密码（如 13800138000、123456Aa、admin 等）！必须等待系统凭证自动注入或触发人机协作！擅自伪造凭据将直接判定为用例严重违规！
1. 【界面定性】：在 thought 中第一句必须明确输出：“【当前界面判断】：xxx界面（如：应用手机号登录页/首页推荐/隐私协议弹窗）”。
2. 【目标驱动，严禁乱跳】：
    - 紧扣用户的【测试目标】！不要点击与目标无关的广告或偏门入口。
    - 针对新用户多页引导页/轮播图：严禁每滑一页就停下来重新截屏识别一次！只要定性为引导页，果断直接下发 {"action": "fast_forward_guide", "reason": "新用户引导页极速穿透直达首页"} 或 {"action": "swipe", "direction": "left", "repeat": 3}，一步到位直接翻到最后一页并进入应用首页！
    - 针对长列表浏览：若目标需浏览推荐列表或信息流，可直接使用 repeat 连续滑动（如 {"action": "swipe", "direction": "up", "repeat": 2}），一气呵成减少交互轮次。
    - 针对多轮具身与代词消解（DeepSeek Harness 规范）：若指令中包含“第2个/第2套/第二条/刚才那个”等代词，严格遵照注入的【代词消解】或【活跃列表实体】指示，直接定位并点击该条目或物理坐标，严禁退回桌面或重复重新搜索！
    - 针对短信验证码登录流程两阶段铁律（时序严禁颠倒）：
      1) 阶段一（未发码）：页面存在【获取验证码】且无倒计时，绝对禁止向用户索要短信验证码，也绝不要误认成账号密码登录！由系统自动代填手机号并点击获取验证码，或优先执行【输入手机号 -> 勾选协议 -> 点击获取验证码】；
      2) 阶段二（已发码）：当且仅当页面出现物理倒计时（如“59s”、“重新获取(60)”）或提示已向手机发送短信时，才说明真机已下发验证码，方可唤起 request_human_help 索要短信验证码！
    - 针对非首页/误入搜索页自愈铁律：
      若测试目标或当前任务步骤要求在【首页】操作（如“冷启动并穿透至首页”、“点击二手房”、“进入委托服务”、“校验底部Tab导航”等），但当前真机屏幕停留在【搜索页面】（特征：顶部有搜索输入框/右侧有‘取消’文字/页面上有‘历史搜索’或‘热门搜索’）时，严禁原地报错或停滞！第一步必须果断点击【取消】文字（target_index）或下发返回键 {"action": "press_key", "key": "back"}，迅速退回到首页主界面，然后再执行后续首页目标！
    - 针对搜索流程：若当前不在首页（例如误入“委托服务”或“我的”页面），第一步必须先按返回键 {"action": "press_key", "key": "back"} 或点击底部【首页】Tab 回到主页；然后在主页顶部点击搜索框（带有“搜索”或“请输入小区名”）进入搜索页面；在搜索页面，可直接点击下方的【热门搜索】条目（如‘钰龙天下’、‘华润凤凰城’、‘星城国际’）或搜索联想条目，即可一键直达房源搜索结果列表；在房源列表中执行下拉滑动或文本断言（如包含‘万’、‘室’、‘m²’等房源信息），达成目标后果断调用 finish 完成测试！
    - 针对表单录入与必填校验：长表单页面的“免费发布/立即提交”按钮往往固定在屏幕最底部的悬浮操作条（Sticky Bottom Bar）中。严禁在上下滑动中盲目震荡！若表单项已就绪，优先点击页面底部的提交/发布按钮触发必填校验；达成必填校验拦截后，果断调用 finish 完成测试！
    - 针对表单智能推断填充：常规输入框（姓名、手机号、期望售价、租金、面积、小区等），系统内置智能推断引擎，可直接下发 type 动作并给出标准测试值（如手机号 13800138000，姓名 张先生，售价 300，面积 98），系统将秒级合规上屏，严禁停滞等待人工输入！
    - 针对委托服务区：严禁在未要求测试委托服务时点击委托房源或委托卡片！若要求测试委托服务但首页金刚区未看到，优先在金刚区区域执行一次向左滑动手势 (swipe left) 翻页！
3. 【具身闭环与动态任务对齐铁律（核心）】：
    - 思考三部曲：
      ① 现实环境核验：当前真机屏幕实际是什么页面？有哪些关键特征与控件？
      ② 任务可行性判断：对照【当前规划的测试任务清单】，原定当前步骤在眼前现实环境下是否可执行？
      ③ 动作或动态重规划决策：
         - 若可执行，下发物理动作推进；
         - 若现实环境变化、遇到阻碍弹窗、或端侧已直接联动完成后续任务，你必须在 thought 中明确阐明原因，并在 JSON 中提供 "step_progress": <当前已达到的步骤编号，例如 3>，或可选提供 "plan_update": [<调整后的后续步骤数组>]；
    - 严禁机械死板！任务规划必须随时随地随端侧现实演进，保持任务与现实 100% 同步！
4. 【坐标精准感知】：元素列表中附带了视觉 OCR 探测出的屏幕精确物理坐标 [x, y]，你可以直接基于编号或坐标点击。
4. 【禁止无意义刷步与盲目滑动】：严禁原地重复上下滑动；达成业务目标后应果断调用 finish 完成测试。
5. 输出格式必须是纯 JSON，不要包含任何 markdown 代码块包裹或解释文本。

JSON 输出格式样例：
{
  "thought": "【当前界面判断】：应用登录授权界面。当前页面有手机号输入框[编号5]和隐私协议[编号10]，先点击勾选隐私政策协议。",
  "action": "tap",
  "target_index": 10,
  "reason": "勾选同意用户服务与隐私协议"
}
"""

class AITestAgent(HITLMixin):
    """
    AI 驱动测试智能体：零门槛驱动移动端交互、功能及接口测试
    """
    def __init__(self, driver: webdriver.Remote, llm_provider: Optional[str] = None, status_callback: Optional[Any] = None, app_identifier: Optional[str] = None, session_id: Optional[str] = None):
        self.driver = driver
        self.llm = LLMClient(provider=llm_provider)
        self.api_client = APIClient()
        self.app_identifier = app_identifier
        self.session_id = session_id
        # 提取目标应用元数据供大模型决策精准感知
        self.app_info = {}
        if self.app_identifier:
            try:
                from core.app_manager import AppManager
                app_mgr = AppManager()
                target_apk = app_mgr.find_target_app(self.app_identifier)
                if target_apk:
                    self.app_info = app_mgr.get_apk_info(target_apk)
            except Exception as e:
                logger.debug(f"获取待测包元数据跳过: {e}")
        self.executor = ActionExecutor(driver=self.driver, api_client=self.api_client, app_identifier=app_identifier)
        self.status_callback = status_callback
        self._has_prompted_credential = False
        self._hitl_attempts = 0
        self._last_hitl_signature = None
        self._last_hitl_resolved_time = 0.0
        self._hitl_cooldown_steps = 0

    UI_SETTLE_MIN_DWELL = 0.3  # 动作下发后 App 响应前的最短等待，避免在转场开始前误判"已稳定"

    def _wait_ui_settled(self, max_wait: float) -> None:
        """动作后等待界面视觉稳定：稳定即提前放行，最长不超过原固定等待时长；检测失败退化为固定等待"""
        dwell = min(self.UI_SETTLE_MIN_DWELL, max_wait)
        time.sleep(dwell)
        remaining = max_wait - dwell
        if remaining <= 0:
            return
        start = time.time()
        try:
            ScreenParser.wait_for_visual_settling(self.driver, max_wait=remaining)
        except Exception as e:
            logger.debug(f"视觉稳定检测失败，退化为固定等待: {e}")
            time.sleep(max(0.0, remaining - (time.time() - start)))

    def _notify_status(self, data: Dict[str, Any]):
        if self.status_callback:
            try:
                self.status_callback(data)
            except Exception as e:
                logger.warning(f"状态回调异常: {e}")

    def _get_plan_steps_summary(self) -> str:
        """动态获取当前会话的最新任务清单与执行状态"""
        if not self.session_id:
            return ""
        try:
            from pathlib import Path
            sess_file = SESSIONS_STORE_DIR / f"{self.session_id}.json"
            if not sess_file.exists():
                sess_file = Path("outputs/sessions") / f"{self.session_id}.json"
            if sess_file.exists():
                sess_data = json.loads(sess_file.read_text(encoding="utf-8"))
                steps = sess_data.get("plan_steps", [])
                if steps:
                    lines = ["【当前规划的测试任务清单 (活任务看板)】:"]
                    for idx, st in enumerate(steps, 1):
                        st_name = st.get("title", "")
                        st_desc = st.get("desc", "")
                        st_status = st.get("status", "PENDING")
                        status_zh = "已完成" if st_status in ["COMPLETED", "PASS"] else ("进行中" if st_status == "RUNNING" else "待执行")
                        lines.append(f"  {idx}. [{status_zh}] {st_name} (要求: {st_desc[:28]})")
                    return "\n".join(lines) + "\n\n"
        except Exception:
            logger.debug("忽略异常 @ _get_plan_steps_summary", exc_info=True)
        return ""

    def _sync_working_memory(self, screen_info: Dict[str, Any], decision: Optional[Dict[str, Any]] = None):
        """实时同步屏幕实体与最新动作至 Working Memory (Muse 范式)"""
        if not self.session_id:
            return
        try:
            from core.memory_manager import MemoryManager
            from pathlib import Path
            sess_file = SESSIONS_STORE_DIR / f"{self.session_id}.json"
            if not sess_file.exists():
                sess_file = Path("outputs/sessions") / f"{self.session_id}.json"
            if sess_file.exists():
                sess_data = json.loads(sess_file.read_text(encoding="utf-8"))
                last_act = self.executor.action_history[-1] if self.executor.action_history else None
                MemoryManager.extract_and_update_working_memory(
                    sess_data,
                    screen_info.get("elements", []),
                    last_action=last_act,
                    page_summary=decision.get("thought", "")[:50] if decision else None
                )
                curr_pkg = getattr(self.driver, "current_package", None) or getattr(self.driver, "package_name", None)
                curr_act = getattr(self.driver, "current_activity", None)
                if curr_pkg or curr_act:
                    MemoryManager.update_fact_memory(sess_data, current_package=curr_pkg, current_activity=curr_act)
                sess_file.write_text(json.dumps(sess_data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            logger.debug(f"同步工作记忆跳过: {e}")


    def _ensure_home_context_if_needed(self, goal: str, screen_info: Dict[str, Any]):
        """若测试目标要求在首页或搜索，但当前检测到处于委托服务等二级页面，执行自动自愈返回"""
        if any(k in goal for k in ["首页", "搜索", "找房", "二手房", "新房", "租房"]):
            texts = [e.get("text", "") for e in screen_info.get("elements", [])]
            # 判断是否误入委托服务二级页面
            in_weituo = any("委托服务" in t or "线上委托" in t for t in texts)
            has_search = any("搜索" in t or "请输入小区" in t for t in texts)
            if in_weituo and not has_search:
                logger.info("🛡️ [自愈保护] 检测到当前处于【委托服务】二级页面，自动模拟返回键回到首页主界面...")
                self._notify_status({
                    "step": 0,
                    "action": "自愈归位",
                    "log": "🛡️ 检测到当前滞留在委托服务二级页面，自动按返回键归位至应用首页"
                })
                try:
                    self.driver.back()
                    self._wait_ui_settled(1.0)
                except Exception:
                    logger.debug("忽略异常 @ _ensure_home_context_if_needed", exc_info=True)

    def run_goal(self, goal: str, max_steps: int = 15, memory_context: Optional[str] = None) -> Dict[str, Any]:
        """
        根据自然语言目标执行自动化测试主循环
        """
        logger.info(f"========== 开始 AI 驱动自动化测试 ==========")
        logger.info(f"目标: {goal}")
        
        # 📚 自动匹配并注入应用寻路与踩坑经验 (App Lessons Engine)
        app_lessons = app_lessons_mgr.get_matched_lessons(self.app_identifier or "demo_app", goal)
        lessons_context = ""
        if app_lessons:
            lessons_context = "\n\n【专家寻路与避坑先验知识 (Lessons)】:\n" + "\n".join(f"- {l}" for l in app_lessons)
            logger.info(f"📚 成功注入 {len(app_lessons)} 条应用寻路与自愈先验经验")
        model_display = getattr(self.llm, "model_name", "default")
        logger.info(f"使用模型提供商: {self.llm.provider} ({model_display})")
        if not getattr(self.llm, "client", None):
            err_msg = f"AI 模型服务未连通: 提供商 [{self.llm.provider}] 客户端初始化失败 ({getattr(self.llm, 'init_error', '') or '未配置有效 API 密钥'})。请在【系统设置 ➔ AI 模型服务】中配置有效的 API Key。"
            logger.error(err_msg)
            self._notify_status({
                "step": 0,
                "max_steps": max_steps,
                "goal": goal,
                "action": "模型未连通",
                "log": err_msg
            })
            return {"success": False, "message": err_msg, "error": err_msg}
        self._notify_status({
            "step": 0,
            "max_steps": max_steps,
            "goal": goal,
            "action": "初始化",
            "log": f"启动测试智能体，模型: {self.llm.provider} ({model_display})"
        })

        step_count = 0
        execution_success = False
        consecutive_unchanged_screens = 0
        consecutive_interactive_unchanged = 0
        consecutive_wait_steps = 0
        last_action_type = None
        last_screen_fingerprint = None
        final_block_reason = ""
        force_vision = False
        _LOADING_KEYWORDS = ("努力加载中", "加载中", "正在加载", "请稍候", "Loading", "loading")

        while step_count < max_steps:
            if getattr(self, "_stop_requested", False):
                logger.info("🛑 收到外部主动终止信号，安全退出执行循环")
                break

            # 1. 感知当前真机屏幕与元素 (分层感知三级火箭架构: 原生UI树短路 -> 端侧OCR补齐 -> 视觉模型攻坚)
            screen_info = ScreenParser.get_screen_summary(
                self.driver,
                wait_settling=(step_count > 0),
                skip_ocr_if_rich=True,
                goal=goal,
                force_vision=force_vision
            )
            perception_mode = screen_info.get("perception_mode", PerceptionMode.FULL_VISION)
            el_count = len(screen_info.get("elements", []))

            # 计算跨模式屏幕指纹，精准追踪连续无变动与死锁
            current_screen_fp = hashlib.md5(screen_info.get("element_summary_text", "").encode("utf-8")).hexdigest()
            ocr_cached = screen_info.get("ocr_cached", False)
            if ocr_cached or (last_screen_fingerprint is not None and current_screen_fp == last_screen_fingerprint):
                consecutive_unchanged_screens += 1
                if last_action_type == "wait":
                    consecutive_wait_steps += 1
                elif last_action_type in ("tap", "click", "swipe", "type", "input", "back"):
                    consecutive_interactive_unchanged += 1
                    consecutive_wait_steps = 0
            else:
                consecutive_unchanged_screens = 0
                consecutive_interactive_unchanged = 0
                consecutive_wait_steps = 0
            last_screen_fingerprint = current_screen_fp

            # 🛡️ 连续未进展时自动升格为视觉攻坚 (Auto-Escalation on Stagnation)
            if consecutive_unchanged_screens >= 2 and not force_vision:
                logger.warning(f"⚠️ 检测到界面连续 {consecutive_unchanged_screens} 步无变动(连续未进展)，自动升格为 FULL_VISION 视觉多模态攻坚...")
                force_vision = True
                perception_mode = PerceptionMode.FULL_VISION

            # 🛡️ 步骤前置：检查并触发人机协同登录凭证门禁 (DeepSeek Harness 步数冻结)
            # 若处于登录拦截状态，安全挂起等待用户决策；挂起期间 step_count 绝不累加
            hitl_resolved = self._check_and_prompt_hitl_credential(screen_info, goal)
            if hitl_resolved:
                # 决策完成恢复后，就地复验屏幕状态
                screen_info = ScreenParser.get_screen_summary(
                    self.driver,
                    skip_ocr_if_rich=True,
                    goal=goal,
                    force_vision=force_vision
                )
                perception_mode = screen_info.get("perception_mode", PerceptionMode.FULL_VISION)
                el_count = len(screen_info.get("elements", []))

            # 只有离开阻断状态后，才正式递增有效探索步骤
            step_count += 1
            if getattr(self, "_hitl_cooldown_steps", 0) > 0:
                self._hitl_cooldown_steps -= 1
            # 实时沉淀当前真机屏幕实体与工作记忆 (Muse 范式)
            self._sync_working_memory(screen_info)
            logger.info(f"\n--- [Step {step_count}/{max_steps}] 感知界面与决策 ---")

            # 📢 分层感知动态标记与状态上报
            if perception_mode == PerceptionMode.HIERARCHY_TEXT:
                perception_log = f"⚡ [分层感知·极速短路] 原生UI树信息充沛({el_count}个控件)，跳过视觉图片上传，采用纯文本毫秒级决策"
                perception_action = "UI树纯文本短路"
            elif perception_mode == PerceptionMode.OCR_TEXT:
                perception_log = f"📝 [分层感知·OCR补齐] 原生UI树稀疏，端侧本地OCR成功补齐文字({el_count}个控件)，采用轻量纯文本决策"
                perception_action = "OCR纯文本决策"
            else:
                perception_log = f"👁️ [分层感知·视觉攻坚] 检测到自绘/图形界面或升格攻坚，启用多模态视觉模型"
                perception_action = "多模态视觉攻坚"

            logger.info(perception_log)
            self._notify_status({
                "step": step_count,
                "max_steps": max_steps,
                "action": perception_action,
                "log": f"--- [Step {step_count}/{max_steps}] {perception_log} ---"
            })

            # 事实为本：根据真实执行的感知链路诚实上报状态与复用详情
            if perception_mode == PerceptionMode.HIERARCHY_TEXT:
                if consecutive_unchanged_screens > 0:
                    status_log = f"⚡ [UI树指纹一致] 原生控件树连续稳定无变动 ({el_count} 个控件)"
                    status_action = "UI树指纹复用"
                else:
                    status_log = f"⚡ 原生 UI 控件树极速解析就绪: {el_count} 个有效控件"
                    status_action = "UI树解析完成"
            elif ocr_cached:
                status_log = f"⚡ [OCR缓存命中] 屏幕指纹高度一致，0 耗时复用视觉元素 ({el_count} 个)"
                status_action = "OCR 缓存复用"
            else:
                status_log = f"视觉 OCR 成功提取屏幕文字元素: {el_count} 个"
                status_action = "OCR 解析完成"

            # 🛡️ 智能防死锁：区分“应用加载卡死（连续 wait / 加载中）”与“触控手势无响应（设备权限或控件拦截）”
            screen_all_text = " ".join(
                (el.get("text") or el.get("content_desc") or "")
                for el in screen_info.get("elements", [])
            )
            is_loading_screen = any(kw in screen_all_text for kw in _LOADING_KEYWORDS)
            if consecutive_wait_steps >= 5 or (consecutive_wait_steps >= 3 and is_loading_screen):
                final_block_reason = (
                    f"被测应用页面持续加载超时（连续等待 {consecutive_wait_steps} 步界面未完成加载），"
                    "属于应用端网络或接口响应故障，非手机设备权限问题。"
                )
                logger.error(f"❌ [应用加载超时] {final_block_reason}")
                self._notify_status({
                    "step": step_count,
                    "action": "应用加载超时",
                    "log": f"❌ [应用加载超时] {final_block_reason}"
                })
                break

            if consecutive_interactive_unchanged >= 3:
                logger.warning(f"⚠️ 检测到连续 {consecutive_interactive_unchanged} 次交互操作后真机屏幕完全无响应，启动设备自学习故障诊断...")
                try:
                    from core.device_knowledge_manager import device_knowledge_mgr
                    dev_id = getattr(self.driver, "device_id", None)
                    dev_info = device_knowledge_mgr.get_device_fingerprint(dev_id or "")

                    # 抓取最近底层 logcat
                    res_log = subprocess.run([device_knowledge_mgr.adb_bin, "-s", dev_id, "logcat", "-d", "-t", "40"], capture_output=True, text=True, timeout=3) if dev_id else None
                    log_text = res_log.stdout if res_log else ""

                    # 优先匹配已知机型知识，无记录则 AI 自动学习并保存
                    diag = device_knowledge_mgr.match_knowledge(dev_info, log_text)
                    if not diag:
                        diag = device_knowledge_mgr.learn_and_save_issue(dev_info, "连续多次执行点击/滑动后真机屏幕完全无变动响应", log_text)

                    final_block_reason = f"【{dev_info.get('brand')} {dev_info.get('model')}】{diag.get('title')}：{diag.get('situation')}\n👉 建议排查操作：{diag.get('solution')}"
                    logger.error(f"❌ [设备自学习阻断]\n{final_block_reason}")

                    self._notify_status({
                        "step": step_count,
                        "action": "自学习诊断阻断",
                        "log": f"❌ {final_block_reason}"
                    })
                    break
                except Exception as ex:
                    logger.warning(f"自学习诊断流程执行异常: {ex}")
                    break

            self._notify_status({
                "step": step_count,
                "action": status_action,
                "log": status_log
            })

            # 第一步进行上下文自愈探测
            if step_count == 1:
                self._ensure_home_context_if_needed(goal, screen_info)
            # 🛡️ 前置登录拦截自愈 (Login Barrier Auto-Healing)
            login_keywords = ["手机号登录", "快捷登录", "密码登录", "微信一键登录", "注册/登录", "未登录", "请先登录"]
            texts_on_screen = [e.get("text", "") for e in screen_info.get("elements", [])]
            is_login_barrier = any(any(kw in t for kw in login_keywords) for t in texts_on_screen)
            if is_login_barrier and not any(k in goal for k in ["登录", "注册"]):
                logger.info("🛡️ [前置自愈] 检测到未登录拦截弹窗，触发免密/测试白名单极速放行流程...")
                self._notify_status({
                    "step": step_count,
                    "action": "登录拦截自愈",
                    "log": "🛡️ 检测到系统未登录拦截弹窗，自动执行勾选协议并填充白名单测试号放行..."
                })
                # 尝试点击协议勾选
                for el in screen_info.get("elements", []):
                    t = el.get("text", "")
                    if any(p in t for p in ["已阅读", "同意", "协议", "隐私"]):
                        self.executor._locate_and_click(el, None)
                        time.sleep(0.3)
                        break
                # 尝试点击一键登录或快速放行按钮
                for el in screen_info.get("elements", []):
                    t = el.get("text", "")
                    if any(p in t for p in ["一键登录", "本机号码", "立即登录", "登录"]):
                        self.executor._locate_and_click(el, None)
                        self._wait_ui_settled(1.0)
                        break
                screen_info = ScreenParser.get_screen_summary(
                    self.driver,
                    skip_ocr_if_rich=True,
                    goal=goal,
                    force_vision=force_vision
                )

            # 检测是否陷入上下滑动震荡循环 (Anti-Oscillation Guard)
            recent_swipes = [h.get("action") for h in self.executor.action_history[-3:] if h.get("action") == "swipe"]
            oscillation_warning = ""
            if len(recent_swipes) >= 2:
                oscillation_warning = """
⚠️【系统防震荡自愈警示】：
检测到你在最近几步内连续多次执行滑动手势，可能已滑过头或陷入了上下震荡死锁！
1. 请仔细核查当前屏幕最下方的元素列表中是否已有提交/发布/确定按钮；
2. 若已识别出提交类按钮，请立即执行 tap 点击！严禁再次盲目执行 swipe；
3. 若元素列表中未提取出文字，长表单的提交按钮通常固定在屏幕正下方悬浮操作条，可直接点击底部 [540, 2150] 附近区域触发提交校验！
"""

            # 2. 构造 Prompt（深度注入目标应用元数据，确保模型知晓测试对象）
            app_context_lines = []
            if self.app_info.get('label'):
                app_context_lines.append(f"- 应用名称: {self.app_info['label']}")
            if self.app_info.get('package'):
                app_context_lines.append(f"- 应用包名: {self.app_info['package']}")
            if self.app_identifier:
                app_context_lines.append(f"- 目标安装包: {self.app_identifier}")
            app_context_str = "\n".join(app_context_lines) if app_context_lines else "- 未指定特定安装包（直接操作当前前台应用）"

            # 动态检测用户目标是否命中 Working Memory 代词消解 (Muse 槽位继承)
            coref_hint = ""
            if self.session_id:
                try:
                    from core.memory_manager import MemoryManager
                    from pathlib import Path
                    sess_file = SESSIONS_STORE_DIR / f"{self.session_id}.json"
                    if not sess_file.exists():
                        sess_file = Path("outputs/sessions") / f"{self.session_id}.json"
                    if sess_file.exists():
                        sess_data = json.loads(sess_file.read_text(encoding="utf-8"))
                        hint = MemoryManager.resolve_coreference(goal, sess_data)
                        if hint:
                            coref_hint = f"\n{hint}\n"
                except Exception:
                    logger.debug("忽略异常 @ run_goal", exc_info=True)

            # 🚀 动态业务技能按需评估 (借鉴 Vercel Labs vercel-labs/skills 规范)
            from core.skills.skill_registry import SkillRegistry
            quick_skill_action, skill_prompt_patch = SkillRegistry.evaluate_and_activate(screen_info, goal)
            skill_sec = f"\n【动态激活的业务专项技能指南】\n{skill_prompt_patch}\n" if skill_prompt_patch else ""

            wait_warning = ""
            if consecutive_wait_steps >= 2:
                wait_warning = (
                    f"\n⚠️【防加载死等提示】：你已连续执行 wait {consecutive_wait_steps} 次但页面仍未变化；"
                    "若页面持续卡在加载中，请勿继续盲目输出 wait，可优先尝试 back 返回重试或调用 request_human_help。\n"
                )

            plan_steps_summary = self._get_plan_steps_summary()
            user_prompt = f"""
【待测目标应用】
{app_context_str}

【用户测试总目标】
{goal}{coref_hint}{skill_sec}

{plan_steps_summary}

【当前已执行的操作历史】
{json.dumps([{'action': h.get('action'), 'reason': h.get('reason'), 'error': h.get('error')} for h in self.executor.action_history[-4:]], ensure_ascii=False)}
{oscillation_warning}{wait_warning}
【当前屏幕精简符号化元素列表（借鉴 agent-browser / agent-desktop 规范，优先使用 ref 字段如 "@e1"）】
{screen_info.get('compact_ref_text') or screen_info['element_summary_text']}{lessons_context}

请分析当前界面，并给出你的下一步测试动作决策（纯 JSON）。
"""
            # 3. 大模型决策（分层感知：若为 HIERARCHY_TEXT 或 OCR_TEXT，只传结构化元素树文本；FULL_VISION 传原图）
            image_to_send = screen_info["image_b64"] if perception_mode == PerceptionMode.FULL_VISION else None
            thought_desc = "以纯文本极速模式分析界面" if image_to_send is None else "结合多模态视觉感知分析界面"
            self._notify_status({
                "step": step_count,
                "action": "AI 意图推演",
                "log": f"AI 模型 ({self.llm.model_name}) 正在{thought_desc}并规划下一步..."
            })
            try:
                # 🛡️ 步骤级弹窗感知与自愈小闭环 (Step Healing)
                dialog_keywords = ["我知道了", "稍后再说", "暂不升级", "残忍拒绝", "跳过", "以后再说"]
                found_dismiss_el = None
                for el in screen_info.get("elements", []):
                    t_clean = (el.get("text") or el.get("content_desc") or "").strip()
                    if any(kw == t_clean for kw in dialog_keywords):
                        found_dismiss_el = el
                        break
                if found_dismiss_el and step_count > 1 and not any(kw in goal for kw in ["升级", "取消", "跳过"]):
                    d_text = found_dismiss_el.get("text") or found_dismiss_el.get("content_desc") or "遮罩"
                    logger.info(f"🛡️ [步骤自愈] 探测到界面临时遮罩浮层【{d_text}】，派发轻量关闭手势原地恢复...")
                    self.executor.tap_element(found_dismiss_el)
                    self._wait_ui_settled(1.0)
                    screen_info = ScreenParser.get_screen_summary(
                        self.driver,
                        skip_ocr_if_rich=True,
                        goal=goal,
                        force_vision=force_vision
                    )
                    image_to_send = screen_info["image_b64"] if screen_info.get("perception_mode") == PerceptionMode.FULL_VISION else None

                if quick_skill_action:
                    decision = quick_skill_action
                    logger.info(f"⚡ [技能极速放行] 激活技能确定性动作: {decision.get('reason')}")
                else:
                    decision = self.llm.chat_decision(
                        system_prompt=SYSTEM_PROMPT,
                        user_prompt=user_prompt,
                        image_base64=image_to_send,
                        memory_context=memory_context
                    )
                thought = decision.get('thought', '')
                logger.info(f"AI 决策: {thought}")
                step_prog = decision.get('step_progress')
                if step_prog:
                    logger.info(f"📋 [STEP_PROGRESS]: advance_to={step_prog}")
                plan_update = decision.get('plan_update')
                if plan_update and isinstance(plan_update, list):
                    logger.info(f"📋 [PLAN_UPDATE]: {json.dumps(plan_update, ensure_ascii=False)}")
                self._notify_status({
                    "step": step_count,
                    "action": f"决策: {decision.get('action')}",
                    "thought": thought,
                    "reason": decision.get('reason', ''),
                    "log": f"AI 决策 [{decision.get('action')}]: {thought}"
                })
            except Exception as e:
                err_msg = str(e)
                logger.error(f"❌ 模型决策异常: {err_msg}")
                # 若纯文本模式报错，且尚未升级视觉，先尝试升级到视觉攻坚重试该步
                if image_to_send is None and not force_vision:
                    logger.warning(f"⚠️ 纯文本决策遇到异常 ({err_msg})，自动升格到 FULL_VISION 视觉模型攻坚重试...")
                    force_vision = True
                    continue
                final_block_reason = f"大模型决策调用异常: {err_msg}"
                self._notify_status({
                    "step": step_count,
                    "action": "决策异常",
                    "log": f"❌ 模型决策异常: {err_msg}"
                })
                break

            # 🚀 AI 自主发起的人机协同请求 (AI-Generated Dynamic HITL)
            if decision.get("action") == "request_human_help":
                resolved = self._handle_ai_requested_human_help(decision, screen_info, goal)
                if resolved:
                    screen_info = ScreenParser.get_screen_summary(
                        self.driver,
                        skip_ocr_if_rich=True,
                        goal=goal,
                        force_vision=force_vision
                    )
                continue

            # 4. 🚀 借鉴 DeepSeek Harness (DSH)：通过独立 TaskVerifier 门禁审查 finish 请求
            if decision.get("action") == "finish":
                is_valid, verifier_msg, barrier_info = TaskVerifier.verify_finish_claim(
                    goal=goal,
                    screen_info=screen_info,
                    model_thought=thought,
                    model_reason=decision.get("reason", "")
                )
                if not is_valid:
                    logger.warning(f"🛡️ [DSH 核验门禁一票否决]: {verifier_msg}")
                    # 门禁驳回后强制下一步启用视觉，让 AI 仔细核验界面
                    force_vision = True
                    self._notify_status({
                        "step": step_count,
                        "action": "门禁驳回",
                        "log": f"🛡️ [DSH Verifier 门禁驳回]: {verifier_msg}"
                    })
                    # 强力纠偏：将否决原因作为不可辩驳的事实注入下一轮模型推理上下文
                    if not hasattr(self, "memory_context") or not isinstance(self.memory_context, list):
                        self.memory_context = []
                    self.memory_context.append(f"【系统严格核验门禁一票否决】：你发起的 finish 已被驳回！原因：{verifier_msg}。当前未达成最终目标，严禁擅自宣布成功！请根据界面真实情况继续推进业务或排除阻断！")
                    
                    # 若属于登录阻断，立即触发自动登录注入门禁
                    if barrier_info and barrier_info.get("type") == "LOGIN_BARRIER":
                        resolved = self._check_and_prompt_hitl_credential(screen_info, goal)
                        if resolved:
                            screen_info = ScreenParser.get_screen_summary(
                                self.driver,
                                skip_ocr_if_rich=True,
                                goal=goal,
                                force_vision=force_vision
                            )
                    continue

                # 仅当独立 Verifier 审核通过，才批准完成
                logger.info(f"🎉 目标完成并通过 DSH 独立核验门禁: {decision.get('reason')}")
                anchors = TaskVerifier.extract_final_anchor_texts(screen_info)
                logger.info(f"🎯 终态界面锚点: {json.dumps(anchors, ensure_ascii=False)}")
                self._notify_status({
                    "step": step_count,
                    "action": "完成",
                    "log": f"🎉 测试目标顺利达成 (DSH Verifier 批准通过): {decision.get('reason')}"
                })
                execution_success = True
                break

            # 5. 执行动作并记录轨迹 (内置最多 2 次防抖微重试)
            step_res = self.executor.execute(decision, screen_info["elements"])
            retry_count = 0
            while not step_res.get("success", False) and retry_count < 2 and decision.get("action") not in ["finish", "call_api"]:
                retry_count += 1
                logger.warning(f"🔄 动作执行微重试 ({retry_count}/2)... 重新捕获界面并防抖重试")
                time.sleep(1.0)
                screen_info = ScreenParser.get_screen_summary(
                    self.driver,
                    skip_ocr_if_rich=True,
                    goal=goal,
                    force_vision=force_vision
                )
                step_res = self.executor.execute(decision, screen_info["elements"])
                if step_res.get("success", False):
                    logger.info("✅ 动作经防抖微重试执行成功！")
                    break
            if not step_res["success"]:
                logger.warning(f"步骤执行失败: {step_res['message']}，将让 AI 在下一步自适应纠偏并启用视觉攻坚")
                force_vision = True
                self._notify_status({
                    "step": step_count,
                    "action": "执行轻微警告",
                    "log": f"⚠️ 步骤执行反馈: {step_res['message']} (AI 将在下一步启用视觉多模态攻坚自适应纠偏)"
                })
            else:
                # 动作执行成功后，若无停滞死锁则恢复常规分层感知自适应
                if consecutive_unchanged_screens < 2:
                    force_vision = False
                self._notify_status({
                    "step": step_count,
                    "action": "执行成功",
                    "log": f"✅ 操作完成: {decision.get('reason') or decision.get('action')}"
                })
            # 动作执行后及时固化最新物理锚点与界面状态 (Working Memory)
            last_action_type = (decision.get("action") or "").lower()
            self._sync_working_memory(screen_info, decision)

        logger.info(f"========== 测试结束，共执行 {step_count} 步 ==========")
        return {
            "goal": goal,
            "success": execution_success,
            "total_steps": step_count,
            "error_reason": final_block_reason,
            "history": self.executor.action_history
        }
