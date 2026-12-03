# -*- coding: utf-8 -*-
"""登录状态识别、凭证/验证码注入与 AI 动态人机协同 (HITL) Mixin"""
import re
import json
import time
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.task_common import SESSIONS_STORE_DIR
from ai_engine.screen_parser import ScreenParser

logger = logging.getLogger("AITestAgent")


class HITLMixin:
    """封装登录拦截至人机协同挂起与自动恢复能力"""

    @classmethod
    def _detect_login_screen_state(cls, screen_info: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """
        根据端侧事实视觉与控件树，深度识别当前登录界面的真实物理状态机分型：
        - "sms_code": 短信验证码已发送，等待填入短信验证码 (物理倒计时或明确发送提示)
        - "phone_wait_code": 手机号验证码模式，尚未获取验证码 (存在获取验证码按钮且无倒计时)
        - "credential": 传统账号密码登录模式
        - "manual_takeover": 图形滑块拼图/生物识别/复杂人机验证
        """
        elements = screen_info.get("elements", [])
        texts = [e.get("text", "") or e.get("content_desc", "") for e in elements]
        combined = " ".join(texts)

        # 1. 检测图形滑块拼图 / 行为机器人检测
        captcha_keywords = ["按住滑块", "拖动滑块", "拖动下方滑块", "完成拼图", "拖到最右边", "点击倒立文字", "安全验证", "行为验证", "验证码拼图"]
        if any(k in combined for k in captcha_keywords):
            return "manual_takeover", {"reason": "检测到图形滑块拼图或行为验证"}

        # 2. 检测是否存在真实的倒计时（发码成功后的物理标志）
        import re
        has_countdown = bool(
            re.search(r"重新获取\s*\(?\d+", combined) or 
            re.search(r"\b\d{1,3}\s*[sS秒]\b", combined) or 
            re.search(r"\(\s*\d{1,3}\s*[sS秒]?\s*\)", combined) or
            any(k in combined for k in ["后重发", "后重新获取", "重新发送(", "重新发送（"])
        )
        # 检测明确的服务端下发提示（排查“请输入短信验证码”等占位符，仅保留服务端确认文案）
        has_sms_sent_hint = any(k in combined for k in ["验证码已发送", "已发送短信", "短信已发送", "已发送至", "已向手机发送"])

        # 寻找获取验证码按钮
        get_code_btn = None
        for el in elements:
            t = (el.get("text") or el.get("content_desc") or "").strip()
            if any(k in t for k in ["获取验证码", "发送验证码"]):
                get_code_btn = el
                break

        # 寻找验证码输入控件（排除按钮与Tab切换）
        sms_input_el = None
        for el in elements:
            t = (el.get("text") or el.get("content_desc") or "").strip()
            if any(k in t for k in ["验证码", "短信验证码"]) and not any(k in t for k in ["获取验证码", "发送验证码", "重新获取", "用验证码登录", "验证码登录"]):
                sms_input_el = el
                break

        # 检查是否存在明确的密码输入框
        has_pwd_input = any(
            any(k in (el.get("text") or el.get("content_desc") or "") for k in ["请输入密码", "密码"]) and 
            not any(k in (el.get("text") or el.get("content_desc") or "") for k in ["用密码登录", "密码登录", "忘记密码", "切换", "账号密码登录"]) 
            for el in elements
        )

        # 阶段二判断：倒计时或服务端发送成功提示存在 -> 判定为已发码 (sms_code)
        if has_countdown or has_sms_sent_hint:
            return "sms_code", {"sms_input_el": sms_input_el, "has_countdown": has_countdown}

        # 阶段一判断：存在“获取验证码”按钮且无倒计时 -> 明确判定为尚未发码 (phone_wait_code)
        if get_code_btn:
            return "phone_wait_code", {"has_get_code_btn": True}

        # 若界面只有独立的验证码输入框，没有获取验证码按钮且没有密码框 -> 判定为纯验证码核验页
        if sms_input_el and not has_pwd_input:
            return "sms_code", {"sms_input_el": sms_input_el, "has_countdown": False}

        # 账号密码登录
        if has_pwd_input or any(k in combined for k in ["密码登录", "用密码登录", "账号密码登录"]):
            return "credential", {"has_pwd_input": has_pwd_input}

        return "credential", {}

    def _execute_phone_send_sms(self, phone: str, screen_info: Dict[str, Any]) -> bool:
        """
        在手机号验证码登录页面：自动填入手机号 -> 勾选协议 -> 点击获取验证码
        """
        logger.info(f"📱 [手机号验证码流程] 正在自动填入手机号 [{phone}] 并触发获取验证码...")
        self._notify_status({
            "step": getattr(self, "step_count", 0),
            "action": "填手机号并获取验证码",
            "log": f"📱 正在填入测试手机号 [{phone}]，勾选协议并点击【获取验证码】..."
        })
        elements = screen_info.get("elements", [])
        
        # 1. 定位手机号输入框
        phone_el = None
        for el in elements:
            t = (el.get("text") or el.get("content_desc") or "").strip()
            if not any(k in t for k in ["手机号登录", "验证码登录", "密码登录"]):
                if any(k in t for k in ["请输入手机", "手机号", "手机号码", "账号", "登录码"]):
                    phone_el = el
                    break
        if not phone_el:
            edit_texts = [e for e in elements if e.get("is_input") or "EditText" in e.get("class", "")]
            if edit_texts:
                phone_el = edit_texts[0]

        # 2. 定位获取验证码按钮
        get_code_btn = None
        for el in elements:
            t = (el.get("text") or el.get("content_desc") or "").strip()
            if any(k in t for k in ["获取验证码", "发送验证码"]):
                get_code_btn = el
                break

        # 3. 定位协议勾选框
        agree_el = None
        for el in elements:
            t = (el.get("text") or el.get("content_desc") or "").strip()
            if any(k in t for k in ["协议", "同意", "已阅读", "我已阅读"]):
                agree_el = el
                break

        # 执行勾选协议
        if agree_el:
            logger.info("勾选用户与隐私协议")
            try:
                self.executor._locate_and_click(agree_el, None)
                time.sleep(0.3)
            except Exception as e:
                logger.debug(f"勾选协议跳过: {e}")

        # 执行填入手机号
        if phone_el and phone:
            logger.info(f"填入手机号: {phone}")
            self.executor._locate_and_type(phone_el, phone)
            time.sleep(0.4)

        # 点击获取验证码按钮
        if get_code_btn:
            logger.info("点击【获取验证码】按钮")
            self.executor._locate_and_click(get_code_btn, None)
            self._wait_ui_settled(1.2)
            return True
        else:
            logger.warning("未找到明确的【获取验证码】按钮")
            return False

    def _execute_sms_code_injection(self, sms_code: str, screen_info: Dict[str, Any]) -> bool:
        """
        在短信验证码界面：定位验证码输入框 -> 自动填入验证码 -> 点击登录/提交
        """
        logger.info(f"📨 [短信验证码注入] 正在将短信验证码 [{sms_code}] 自动填入真机...")
        self._notify_status({
            "step": getattr(self, "step_count", 0),
            "action": "填入短信验证码",
            "log": f"📨 正在将短信验证码填入真机输入框并提交登录..."
        })
        elements = screen_info.get("elements", [])

        # 定位验证码输入框
        sms_input_el = None
        for el in elements:
            t = (el.get("text") or el.get("content_desc") or "").strip()
            if any(k in t for k in ["请输入验证码", "验证码", "短信验证码"]) and not any(k in t for k in ["获取验证码", "发送验证码", "重新获取"]):
                sms_input_el = el
                break

        if not sms_input_el:
            edit_texts = [e for e in elements if e.get("is_input") or "EditText" in e.get("class", "")]
            if len(edit_texts) >= 2:
                sms_input_el = edit_texts[1]
            elif edit_texts:
                sms_input_el = edit_texts[0]

        if sms_input_el:
            logger.info(f"定位到验证码输入框: {sms_input_el.get('bounds')}")
            self.executor._locate_and_type(sms_input_el, sms_code)
            time.sleep(0.5)
        else:
            logger.warning("未检出独立验证码输入框，尝试使用原生 ADB 直接输入验证码")
            try:
                self.driver.execute_adb(["shell", "input", "text", sms_code])
                time.sleep(0.5)
            except Exception as e:
                logger.error(f"直接输入验证码失败: {e}")

        # 寻找登录/确定按钮
        login_btn = None
        for el in elements:
            t = (el.get("text") or el.get("content_desc") or "").strip()
            if any(k in t for k in ["登录", "进入", "确定", "完成", "下一步"]):
                if not any(k in t for k in ["密码登录", "切换", "验证码登录", "获取验证码"]):
                    login_btn = el
                    break

        if login_btn:
            logger.info("点击登录提交按钮")
            self.executor._locate_and_click(login_btn, None)
            self._wait_ui_settled(1.8)
        else:
            logger.info("未检出登录按钮，发送回车键提交")
            try:
                self.driver.press_keycode(66) # KEYCODE_ENTER
                self._wait_ui_settled(1.5)
            except Exception:
                logger.debug("忽略异常 @ _execute_sms_code_injection", exc_info=True)

        try:
            ScreenParser.wait_for_visual_settling(self.driver, max_wait=2.5)
        except Exception:
            time.sleep(1.5)

        # 复核是否跳出登录页
        after_screen = ScreenParser.get_screen_summary(self.driver)
        after_texts = [e.get("text", "") or e.get("content_desc", "") for e in after_screen.get("elements", [])]
        after_combined = " ".join(after_texts)
        is_still_login = any(kw in after_combined for kw in ["手机号登录", "密码登录", "请输入验证码", "重新获取", "获取验证码"])

        if not is_still_login:
            logger.info("🎉 [短信验证码注入] 验证通过：已成功完成登录放行！")
            self._notify_status({
                "step": getattr(self, "step_count", 0),
                "action": "验证码登录完成",
                "log": "✅ 短信验证码提交成功，真机已成功跨过登录拦截，业务链路恢复流转！"
            })
            self._hitl_attempts = 0
            self._last_hitl_signature = None
            return True
        else:
            logger.warning("⚠️ [短信验证码注入] 提交验证码后真机仍停留在当前页，可能验证码错误或需要滑块二次确认")
            return False

    def _execute_credential_injection(self, acc: str, pwd: str, screen_info: Dict[str, Any], goal: str = "") -> bool:
        """
        确定性端侧凭证自动注入流水线 (DSH Credential Injection Pipeline)
        真实模拟用户物理操作：切换密码登录 -> 自动选组织/公司 -> 勾选协议 -> 填手机号/登录码 -> 填密码 -> 提交登录
        """
        logger.info(f"🔑 [DSH 凭证自动注入] 开始对真机执行账号 [{acc}] 真实登录注入流水线 (goal={goal})...")
        self._notify_status({
            "step": 0,
            "action": "自动登录注入",
            "log": f"🔑 正在自动填入测试凭证 [{acc}] 并执行物理登录..."
        })

        elements = screen_info.get("elements", [])

        # 1. 检查是否在验证码登录模式
        # ⚠️ 严苛保护：若测试目标为验证码/短信登录测试，或未提供有效密码，绝对禁止强行切换到密码登录！
        from ai_engine.verifier import TaskVerifier
        is_verify_intent = TaskVerifier.is_testing_auth_or_captcha(goal) or any(k in goal for k in ["验证码", "短信", "机器人检测", "滑块", "防刷"])
        if pwd and not is_verify_intent:
            for el in elements:
                t = (el.get("text") or el.get("content_desc") or "").strip()
                if any(k in t for k in ["用密码登录", "密码登录", "账号密码登录"]):
                    logger.info(f"点击切换到密码登录模式: {t}")
                    self.executor._locate_and_click(el, None)
                    self._wait_ui_settled(0.6)
                    screen_info = ScreenParser.get_screen_summary(self.driver)
                    elements = screen_info.get("elements", [])
                    break

        # 2. 扫描定位关键组件：手机号/登录码框、密码框、协议框、登录按钮、公司选择框
        phone_el, pwd_el, agree_el, login_btn, company_el = None, None, None, None, None
        edit_texts = []

        for el in elements:
            t = (el.get("text") or el.get("content_desc") or "").strip()
            cls = el.get("class", "")
            is_input = el.get("is_input", False) or "EditText" in cls

            if is_input:
                edit_texts.append(el)

            # 排除页面标题与切换按钮等非输入控件 (例如顶部大标题"手机号登录")
            is_title_or_btn = any(k in t for k in ["手机号登录", "密码登录", "用密码登录", "验证码登录", "立即登录", "快捷登录"])
            if not phone_el and not is_title_or_btn and any(k in t for k in ["请输入手机", "请输入账号", "请输入合伙人", "手机号", "账号", "登录码", "合伙人", "工号"]):
                phone_el = el
            elif not pwd_el and any(k in t for k in ["请输入密码", "密码"]):
                # 排除切换按钮、忘记密码等非输入框文本
                if not any(k in t for k in ["密码登录", "用密码登录", "忘记密码", "切换", "验证码登录"]):
                    pwd_el = el
            elif not agree_el and any(k in t for k in ["协议", "同意", "已阅读", "我已阅读"]):
                agree_el = el
            elif not login_btn and any(k in t for k in ["登录", "进入", "下一步", "同意隐私并下一步"]):
                if not any(k in t for k in ["密码登录", "切换", "验证码登录"]):
                    login_btn = el
            elif not company_el and any(k in t for k in ["请选择您所在的公司", "选择公司", "所属公司"]):
                company_el = el

        # 智能匹配优先：若有明确标记为 is_input 的真实输入框列表
        if edit_texts:
            # 优先在真实输入框中挑选含有手机号/占位符的输入框
            for ed in edit_texts:
                ed_t = (ed.get("text") or ed.get("content_desc") or "").strip()
                if any(k in ed_t for k in ["请输入手机", "手机号", "请输入账号", "账号", "登录码"]):
                    phone_el = ed
                    break
            else:
                if not phone_el:
                    phone_el = edit_texts[0]
                    logger.info(f"使用首个输入框作为账号目标: {phone_el.get('bounds')}")

            if len(edit_texts) >= 2:
                for ed in edit_texts[1:]:
                    ed_t = (ed.get("text") or ed.get("content_desc") or "").strip()
                    if any(k in ed_t for k in ["请输入密码", "密码"]):
                        pwd_el = ed
                        break
                else:
                    if not pwd_el:
                        pwd_el = edit_texts[1]
                        logger.info(f"使用次位输入框作为密码目标: {pwd_el.get('bounds')}")

        # 🛡️ 账号与密码框严格防混淆与互斥校验（杜绝账号与密码被串打入同一个输入框）
        if pwd_el:
            pwd_text = (pwd_el.get("text") or pwd_el.get("content_desc") or "").strip()
            if any(k in pwd_text for k in ["用密码登录", "密码登录", "忘记密码", "切换", "验证码登录"]):
                logger.warning(f"⚠️ 识别到的密码候选元素实为模式切换按钮/链接 [{pwd_text}]，予以剔除")
                pwd_el = None

        if phone_el and pwd_el:
            if phone_el == pwd_el:
                logger.warning("⚠️ 账号与密码候选元素指向同一对象，取消密码输入")
                pwd_el = None
            else:
                p_c = phone_el.get("center")
                w_c = pwd_el.get("center")
                if p_c and w_c:
                    dy = abs(p_c[1] - w_c[1])
                    if dy < 50:
                        logger.warning(f"⚠️ 账号框与密码框垂直间距过小 (dy={dy}px)，判定为同一输入框，禁止填入密码")
                        pwd_el = None

        # 3. 若有公司/组织选择下拉框，尝试轻触展开并选定默认公司
        if company_el:
            logger.info("检测到公司选择下拉框，尝试轻触选定...")
            self.executor._locate_and_click(company_el, None)
            self._wait_ui_settled(0.6)
            post_company_screen = ScreenParser.get_screen_summary(self.driver)
            # 在弹出的选项中点击包含“象盒”或第一项列表
            for cand in post_company_screen.get("elements", []):
                ct = (cand.get("text") or cand.get("content_desc") or "").strip()
                if any(k in ct for k in ["象盒", "总公司", "测试", "默认", "房产"]):
                    self.executor._locate_and_click(cand, None)
                    logger.info(f"已选中公司组织项: {ct}")
                    time.sleep(0.4)
                    break

        # 4. 执行物理点击协议 (优先点击协议文本左侧勾选框，避免点进隐私条款跳转)
        if agree_el:
            logger.info("勾选服务与隐私协议")
            agree_bounds = agree_el.get("bounds", "")
            checkbox_clicked = False
            for el in elements:
                if el.get("clickable") and el != agree_el:
                    b = el.get("bounds", "")
                    if b and agree_bounds:
                        try:
                            import re
                            m_cb = re.findall(r"\[(\d+),(\d+)\]", b)
                            m_ag = re.findall(r"\[(\d+),(\d+)\]", agree_bounds)
                            if m_cb and m_ag:
                                x2_cb = int(m_cb[1][0])
                                x1_ag = int(m_ag[0][0])
                                y1_cb = int(m_cb[0][1])
                                y1_ag = int(m_ag[0][1])
                                if abs(y1_cb - y1_ag) < 60 and abs(x2_cb - x1_ag) < 80:
                                    self.executor._locate_and_click(el, None)
                                    checkbox_clicked = True
                                    logger.info(f"精准命中协议左侧单选框: {b}")
                                    break
                        except Exception:
                            logger.debug("忽略异常 @ _execute_credential_injection", exc_info=True)
            if not checkbox_clicked:
                self.executor._locate_and_click(agree_el, None)
            time.sleep(0.3)

        # 5. 执行填入账号
        if phone_el and acc:
            logger.info(f"填入账号/登录码: {acc}")
            self.executor._locate_and_type(phone_el, acc)
            time.sleep(0.4)

        # 6. 执行填入密码 (仅当页面有密码框且用户提供了密码时)
        if pwd_el and pwd:
            logger.info("填入密码: ******")
            self.executor._locate_and_type(pwd_el, pwd)
            time.sleep(0.4)

        # 7. 点击登录提交按钮
        if login_btn:
            logger.info("点击登录提交按钮")
            self.executor._locate_and_click(login_btn, None)
            self._wait_ui_settled(1.8)
        else:
            logger.info("未明确检出登录按钮，尝试发送回车键提交")
            try:
                self.driver.press_keycode(66) # KEYCODE_ENTER
                self._wait_ui_settled(1.5)
            except Exception:
                logger.debug("忽略异常 @ _execute_credential_injection", exc_info=True)

        # 8. 自适应等待画面转场静止
        try:
            ScreenParser.wait_for_visual_settling(self.driver, max_wait=2.5)
        except Exception:
            time.sleep(1.5)

        # 9. 复核是否已成功跳出登录界面
        after_screen = ScreenParser.get_screen_summary(self.driver)
        after_texts = [e.get("text", "") or e.get("content_desc", "") for e in after_screen.get("elements", [])]
        after_combined = " ".join(after_texts)
        is_still_login = any(kw in after_combined for kw in ["手机号登录", "密码登录", "请输入密码", "请输入您的合伙人登录码", "请选择您所在的公司"])

        if not is_still_login:
            logger.info("🎉 [DSH 凭证自动注入] 验证通过：已成功完成登录并跳出鉴权拦截页！")
            self._notify_status({
                "step": 0,
                "action": "登录完成",
                "log": "✅ 测试凭证自动注入完成，真机已成功跨过登录拦截，业务链路恢复流转！"
            })
            self._hitl_attempts = 0
            self._last_hitl_signature = None
            return True
        else:
            logger.warning("⚠️ [DSH 凭证自动注入] 尝试注入后真机仍停留在登录页，可能存在图形滑块验证码、公司未选定或需要手动确认")
            return False

    def _check_and_prompt_hitl_credential(self, screen_info: Dict[str, Any], goal: str) -> bool:
        """
        人机协同登录决策拦截门禁 (Human-in-the-Loop Credential Gate, 对标 DeepSeek Harness 设计)
        若真机界面进入账号密码/验证码/登录码登录页面：
        1. 优先检索当前 App 是否已在设置中心配置预设真实凭证，若有则自动静默注入，保持 100% 无人值守；
        2. 若未配置凭证，立即挂起任务流，向前端发出协同信号唤出【人机协同决策卡片】，AI 推理与步数时钟完全冻结；
        3. 若检测到同界面多次阻断，智能熔断防死循环，自动升级为【投屏手动接管引导】，支持一键放行！
        """
        # 🛡️ 协同冷却防死循环门禁 (Anti-Loop HITL Guard)
        import time
        if getattr(self, "_hitl_cooldown_steps", 0) > 0 and (time.time() - getattr(self, "_last_hitl_resolved_time", 0) < 30.0):
            logger.info(f"🛡️ [Anti-Loop HITL Guard] 当前处于人机协同冷却期 (cooldown_steps={self._hitl_cooldown_steps})，跳过登录门禁重复挂起，推进测试流")
            return False
        # 🎯 目标豁免检测 (Goal Immunity Guard):
        # 若当前测试目标明确针对“验证码”、“短信”、“机器人检测”、“滑块验证”、“人机验证”、“图形验证”等，
        # 则当前登录或验证码界面是测试目标本身 (Target under Test)，绝非流程阻断门禁，直接放行给 AI 规划器自主测试！
        from ai_engine.verifier import TaskVerifier
        if TaskVerifier.is_testing_auth_or_captcha(goal):
            logger.info(f"🎯 [受测标的放行] 测试目标针对验证码/安全检测业务流程 ({goal})，跳过鉴权阻断人机协同")
            return False

        texts = [e.get("text", "") or e.get("content_desc", "") for e in screen_info.get("elements", [])]
        combined = " ".join(texts)

        # 识别登录页特征 (多维融合：常见登录关键词 + 合伙人/企业工作台登录码 + 鉴权要素)
        login_keywords = [
            "手机号登录", "密码登录", "账号密码登录", "获取验证码", "请输入手机号码", "请输入手机号", 
            "验证码登录", "立即登录", "快捷登录", "登录码", "合伙人登录", "工号登录", "请選擇您所在的公司", 
            "请选择您所在的公司", "请输入您的合伙人登录码", "同意隐私并下一步", "登录遇到问题"
        ]
        is_login_screen = any(kw in combined for kw in login_keywords)

        if not is_login_screen:
            has_credential_input = any(any(k in (el.get("text") or el.get("content_desc") or "") for k in ["登录码", "账号", "手机号", "工号", "密码"]) for el in screen_info.get("elements", []))
            if has_credential_input and ("登录" in combined or "下一步" in combined or "隐私" in combined or "Sign in" in combined or "Log in" in combined):
                is_login_screen = True
            elif any(kw in goal for kw in ["登录", "账号", "密码", "鉴权"]) and ("登录" in combined or "下一步" in combined or "合伙人" in combined):
                is_login_screen = True

        if not is_login_screen:
            return False

        from core.credential_manager import CredentialManager
        app_key = self.app_identifier or getattr(self.driver, "package_name", None) or "demo_app"
        cred = CredentialManager.get_credential(app_key)
        if not cred and "/" in app_key:
            cred = CredentialManager.get_credential(app_key.split("/")[0])
        if not cred and "." in app_key:
            cred = CredentialManager.get_credential(app_key.split(".")[-1])

        # 1. 深度识别真机登录态分型 (SMS验证码待填 / 手机号待获取验证码 / 账号密码 / 滑块接管)
        login_state, state_meta = self._detect_login_screen_state(screen_info)
        logger.info(f"🔍 [真机登录态识别] 当前登录界面分型为: [{login_state}] (meta={state_meta})")

        # 2. 生成当前屏幕文本特征指纹 (防死循环追踪)
        curr_sig = "|".join(sorted(set(t for t in texts if len(t) >= 2))[:8])
        if self._last_hitl_signature == curr_sig:
            self._hitl_attempts += 1
        else:
            self._hitl_attempts = 1
            self._last_hitl_signature = curr_sig

        session_id = self.session_id or "default_session"

        # 3. 动态自适应协同分支流转
        if login_state == "sms_code":
            # 状态 A: 短信验证码已发送，等待填入短信验证码 -> 精准唤起【短信验证码】人机协同卡片
            logger.info("🛡️ [短信验证码协作] 界面正处于验证码等待输入阶段，唤起【短信验证码】人机协同卡片...")
            print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=sms_code&attempt={self._hitl_attempts}\n", flush=True)
            self._notify_status({
                "step": getattr(self, "step_count", 0),
                "action": "等待短信验证码",
                "log": "⏸️ 短信验证码已发送至测试手机，自动化已安全挂起，请在协同卡片输入短信验证码..."
            })
        elif login_state == "phone_wait_code":
            # 状态 B: 手机号验证码模式（尚未获取验证码）
            if self._hitl_attempts == 1 and cred and cred.get("account"):
                logger.info(f"🔑 [预设手机号生效] 检测到验证码登录页，自动代填手机号 [{cred['account']}] 并点击获取验证码...")
                sent = self._execute_phone_send_sms(cred["account"], screen_info)
                if sent:
                    self._wait_ui_settled(1.5)
                    new_screen = ScreenParser.get_screen_summary(self.driver)
                    new_state, _ = self._detect_login_screen_state(new_screen)
                    if new_state == "manual_takeover":
                        print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=manual_takeover&attempt={self._hitl_attempts}\n", flush=True)
                        self._notify_status({
                            "step": getattr(self, "step_count", 0),
                            "action": "等待滑块验证",
                            "log": "⏸️ 触发了图形滑块/机器人检测，请直接在右侧真机投屏滑动完成，完成后点击已完成！"
                        })
                    else:
                        print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=sms_code&attempt={self._hitl_attempts}\n", flush=True)
                        self._notify_status({
                            "step": getattr(self, "step_count", 0),
                            "action": "等待短信验证码",
                            "log": f"⏸️ 已自动为您填入手机号 [{cred['account']}] 并点击获取验证码，请查收短信并在下方填入验证码！"
                        })
            else:
                print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=phone_input&attempt={self._hitl_attempts}\n", flush=True)
                self._notify_status({
                    "step": getattr(self, "step_count", 0),
                    "action": "等待手机号输入",
                    "log": "⏸️ 检测到应用处于短信验证码登录页，请输入测试手机号，系统将自动代填并点击获取验证码..."
                })
        elif login_state == "manual_takeover" or self._hitl_attempts >= 2:
            # 状态 C: 滑块/拼图或死循环熔断升级为投屏接管
            logger.warning(f"🛡️ [人机协同手动接管] 界面需滑块拼图或多次阻断 (attempt={self._hitl_attempts})，升级为【投屏手动接管模式】！")
            print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=manual_takeover&attempt={self._hitl_attempts}\n", flush=True)
            self._notify_status({
                "step": getattr(self, "step_count", 0),
                "action": "等待投屏手动完成",
                "log": "⏸️ 端侧检测到需要进一步操作（如滑块拼图/验证码），请直接在右侧真机投屏轻触完成，完成后点击【我已在投屏中完成】！"
            })
        else:
            # 状态 D: 传统账号密码登录
            if self._hitl_attempts == 1 and cred and cred.get("account"):
                injected = self._execute_credential_injection(cred.get("account", ""), cred.get("password", ""), screen_info, goal=goal)
                if injected:
                    return True
            print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=credential&attempt={self._hitl_attempts}\n", flush=True)
            self._notify_status({
                "step": getattr(self, "step_count", 0),
                "action": "人机协同挂起",
                "log": "⏸️ 检测到目标应用进入账号密码登录页，自动化已安全挂起，等待输入凭证或投屏手动登录..."
            })

        from pathlib import Path
        import json
        decision_file = Path(__file__).resolve().parent.parent / "scratch" / f"decision_{session_id}.json"
        if decision_file.exists():
            try: decision_file.unlink()
            except Exception: logger.debug("忽略异常 @ _check_and_prompt_hitl_credential", exc_info=True)

        # 🚀 对标 DeepSeek Harness: 深度安全挂起（支持长达 1800 秒人工响应，或直到外部终止）
        wait_start = time.time()
        while time.time() - wait_start < max_wait_seconds:
            if getattr(self, "_stop_requested", False):
                logger.info("🛑 挂起期间收到外部终止指令")
                return False

            if decision_file.exists():
                try:
                    data = json.loads(decision_file.read_text(encoding="utf-8"))
                    if data.get("status") in ["CANCELLED", "STOPPED"] or data.get("decision_type") in ["cancel", "stop", "abort"]:
                        logger.info("🛑 [人机协同响应] 收到用户终止指令，立即退出人机协同等待")
                        try: decision_file.unlink()
                        except Exception: logger.debug("忽略异常 @ _check_and_prompt_hitl_credential", exc_info=True)
                        return False
                    if data.get("status") == "RESOLVED":
                        decision_type = data.get("decision_type", "inject")
                        logger.info(f"✅ [人机协同响应] 收到用户人工决策: {decision_type}，开始解除挂起...")
                        
                        sms_val = data.get("sms_code", "").strip()
                        acc_val = data.get("account", "").strip()
                        pwd_val = data.get("password", "").strip()

                        if decision_type == "inject_sms" or (sms_val and not pwd_val):
                            injected = self._execute_sms_code_injection(sms_val, screen_info)
                            if injected:
                                self._hitl_attempts = 0
                                self._last_hitl_signature = None
                            else:
                                self._hitl_attempts = max(self._hitl_attempts, 2)
                        elif decision_type == "inject_phone":
                            if acc_val:
                                self._execute_phone_send_sms(acc_val, screen_info)
                                self._wait_ui_settled(1.5)
                                post_screen = ScreenParser.get_screen_summary(self.driver)
                                post_state, _ = self._detect_login_screen_state(post_screen)
                                if post_state == "manual_takeover":
                                    print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=manual_takeover&attempt=1\n", flush=True)
                                else:
                                    print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=sms_code&attempt=1\n", flush=True)
                        elif decision_type == "inject":
                            if sms_val:
                                self._execute_sms_code_injection(sms_val, screen_info)
                            elif acc_val:
                                injected = self._execute_credential_injection(acc_val, pwd_val, screen_info, goal=goal)
                                if injected:
                                    self._hitl_attempts = 0
                                    self._last_hitl_signature = None
                                else:
                                    self._hitl_attempts = max(self._hitl_attempts, 2)
                        elif decision_type == "manual_done":
                            logger.info("✅ 用户已在投屏手动完成登录，重置人机协同计数器并恢复自动化")
                            self._hitl_attempts = 0
                            self._last_hitl_signature = None
                            self._wait_ui_settled(1.0)
                        elif decision_type == "skip":
                            logger.info("⏩ 用户选择跳过登录，模拟返回键继续")
                            try: self.driver.back()
                            except Exception: logger.debug("忽略异常 @ _check_and_prompt_hitl_credential", exc_info=True)
                            self._wait_ui_settled(1.0)

                        self._last_hitl_resolved_time = time.time()
                        self._hitl_cooldown_steps = 3
                        if not hasattr(self, "memory_context") or not isinstance(self.memory_context, list):
                            self.memory_context = []
                        self.memory_context.append("【人机协同已完成】：用户刚刚已协助提交凭证/短信验证码（或已在投屏手动完成），当前处于提交转场期。请重点观察界面跳转与业务主页，严禁立即重复发起协助请求！")

                        try: decision_file.unlink()
                        except Exception: logger.debug("忽略异常 @ _check_and_prompt_hitl_credential", exc_info=True)
                        return True
                except json.JSONDecodeError as e:
                    logger.warning(f"人机协同决策文件尚未写完整，下一轮重读: {e}")
                except Exception as e:
                    logger.error(f"执行人机协同决策失败，已消费该决策避免重放: {e}", exc_info=True)
                    try: decision_file.unlink()
                    except Exception: logger.debug("忽略异常 @ _check_and_prompt_hitl_credential", exc_info=True)
                    return False
            time.sleep(1.0)

        logger.warning("⚠️ 等待人机协同超时 (1800s)，安全退出挂起")
        return False

    def _handle_ai_requested_human_help(self, decision: Dict[str, Any], screen_info: Dict[str, Any], goal: str, max_wait_seconds: float = 1800.0) -> bool:
        """
        处理由 AI 模型根据真机视觉现场自主动态生成的协同请求 (AI-Generated Dynamic HITL Engine)
        深度融合三级自适应合流流水线：
        1. 冷却防重死循环门禁 (Anti-Loop HITL Guard)
        2. 短信验证码两阶段时序智能流转 (Two-Phase Auth Flow: 手机发码 -> 倒计时等待短信)
        3. 凭据注入与原生控件自愈映射 (Unified Credential & SMS Injection Pipeline)
        """
        # 🛡️ 协同冷却防死循环门禁 (Anti-Loop HITL Guard)
        import time
        if getattr(self, "_hitl_cooldown_steps", 0) > 0 and (time.time() - getattr(self, "_last_hitl_resolved_time", 0) < 30.0):
            logger.info(f"🛡️ [Anti-Loop HITL Guard] 当前处于人机协同冷却期 (cooldown_steps={self._hitl_cooldown_steps})，跳过 AI 重复协同请求，推进测试流")
            if not hasattr(self, "memory_context") or not isinstance(self.memory_context, list):
                self.memory_context = []
            self.memory_context.append("【人机协同冷却拦截】：用户刚刚已协助提交凭证/操作，当前处于系统转场冷却期，严禁重复发起 request_human_help！请根据当前页面真实业务元素继续执行测试操作！")
            return False

        title = decision.get("title") or "人机协同 · 需要人工协助"
        reason = decision.get("reason") or decision.get("thought") or "AI 在当前真机界面遇到现实屏障，需要人类协助"
        desc = decision.get("description") or reason
        help_type = decision.get("help_type") or "input"
        fields = decision.get("fields") or []
        options = decision.get("options") or []
        action_btn_text = decision.get("action_button_text") or "提交并继续"
        
        session_id = self.session_id or "default_session"
        app_key = self.app_identifier or getattr(self.driver, "package_name", None) or "demo_app"

        logger.info(f"🤝 [AI 自主发起协同] 类型: {help_type} | 标题: {title} | 原因: {reason}")
        
        # 组装结构化动态 payload
        hitl_payload = {
            "type": "ai_generated",
            "help_type": help_type,
            "mode": "ai_generated",
            "title": title,
            "desc": desc,
            "reason": reason,
            "fields": fields,
            "options": options,
            "action_button_text": action_btn_text,
            "app_key": app_key,
            "timestamp": time.time()
        }

        # 通过持久化会话同步到前端
        from pathlib import Path
        import json
        sess_file = SESSIONS_STORE_DIR / f"{session_id}.json"
        if not sess_file.exists():
            sess_file = Path("outputs/sessions") / f"{session_id}.json"
        if sess_file.exists():
            try:
                s_data = json.loads(sess_file.read_text(encoding="utf-8"))
                s_data["status"] = "WAITING_USER_INPUT"
                s_data["hitl_decision"] = hitl_payload
                sess_file.write_text(json.dumps(s_data, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as e:
                logger.warning(f"更新会话 HITL 状态异常: {e}")

        # 发出控制台事件供 task_manager 实时捕获
        print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=ai_generated&help_type={help_type}\n", flush=True)
        self._notify_status({
            "step": getattr(self, "step_count", 0),
            "action": f"人机协同 ({help_type})",
            "log": f"⏸️ {title}：{reason}"
        })

        decision_file = Path(__file__).resolve().parent.parent / "scratch" / f"decision_{session_id}.json"
        if decision_file.exists():
            try: decision_file.unlink()
            except Exception: logger.debug("忽略异常 @ _handle_ai_requested_human_help", exc_info=True)

        # 深度安全挂起等待人工决策
        wait_start = time.time()
        while time.time() - wait_start < max_wait_seconds:
            if getattr(self, "_stop_requested", False):
                logger.info("🛑 挂起期间收到外部终止指令")
                return False

            if decision_file.exists():
                try:
                    data = json.loads(decision_file.read_text(encoding="utf-8"))
                    if data.get("status") in ["CANCELLED", "STOPPED"] or data.get("decision_type") in ["cancel", "stop", "abort"]:
                        logger.info("🛑 [AI 协同响应] 收到用户终止指令，立即退出协同等待")
                        try: decision_file.unlink()
                        except Exception: logger.debug("忽略异常 @ _handle_ai_requested_human_help", exc_info=True)
                        return False

                    if data.get("status") == "RESOLVED":
                        logger.info(f"✅ [AI 协同响应] 收到人工提交响应数据: {data}")
                        decision_type = data.get("decision_type", "submit")
                        
                        if decision_type == "manual_done":
                            logger.info("✅ 用户已在投屏手动完成操作，继续自动化")
                            self._wait_ui_settled(1.0)
                        elif decision_type == "skip":
                            logger.info("⏩ 用户选择跳过该步骤")
                            try: self.driver.back()
                            except Exception: logger.debug("忽略异常 @ _handle_ai_requested_human_help", exc_info=True)
                            self._wait_ui_settled(1.0)
                        else:
                            # 提取提交数据的所有输入项
                            inputs = data.get("inputs") or {}
                            for k, v in data.items():
                                if k not in ["status", "decision_type", "remember", "app_key"] and k not in inputs:
                                    inputs[k] = v

                            acc_val = str(inputs.get("account") or inputs.get("username") or inputs.get("phone") or "").strip()
                            pwd_val = str(inputs.get("password") or "").strip()
                            sms_val = str(inputs.get("sms_code") or inputs.get("code") or "").strip()

                            # 判定当前界面的物理状态机
                            login_state, _ = self._detect_login_screen_state(screen_info)
                            logger.info(f"🔍 [AI 协同注入识别] 界面分型: [{login_state}], inputs={list(inputs.keys())}")

                            # 分支 1: 短信验证码注入 (用户提交了 sms_code，或当前处于 sms_code 阶段)
                            if decision_type == "inject_sms" or (sms_val and not pwd_val):
                                logger.info(f"📨 [AI 协同合流] 命中短信验证码注入模式: code={sms_val}")
                                self._execute_sms_code_injection(sms_val, screen_info)

                            # 分支 2: 手机号发码阶段 (当前处于 phone_wait_code 阶段且用户提供了手机号，且无密码)
                            elif decision_type == "inject_phone" or (login_state == "phone_wait_code" and acc_val and not pwd_val):
                                logger.info(f"📱 [AI 协同合流] 命中手机发码阶段，自动填入手机号 [{acc_val}] 并点击获取验证码...")
                                sent = self._execute_phone_send_sms(acc_val, screen_info)
                                if sent:
                                    self._wait_ui_settled(1.5)
                                    post_screen = ScreenParser.get_screen_summary(self.driver)
                                    post_state, _ = self._detect_login_screen_state(post_screen)
                                    screen_info = post_screen
                                    
                                    # 删除当前已解决的决策文件，平滑转入第二阶段
                                    try: decision_file.unlink()
                                    except Exception: logger.debug("忽略异常 @ _handle_ai_requested_human_help", exc_info=True)

                                    if post_state == "manual_takeover":
                                        logger.info("🛡️ 发码后触发图形滑块验证，唤起投屏接管...")
                                        print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=manual_takeover&attempt=1\n", flush=True)
                                        self._notify_status({
                                            "step": getattr(self, "step_count", 0),
                                            "action": "等待滑块验证",
                                            "log": "⏸️ 触发了图形滑块/拼图验证，请直接在右侧真机投屏滑动完成，完成后点击已完成！"
                                        })
                                    else:
                                        logger.info("📨 发码成功，平滑唤起【短信验证码】输入卡片...")
                                        print(f"\n⏸️ [WAIT_HITL_DECISION] session_id={session_id}&app={app_key}&mode=sms_code&attempt=1\n", flush=True)
                                        self._notify_status({
                                            "step": getattr(self, "step_count", 0),
                                            "action": "等待短信验证码",
                                            "log": f"⏸️ 已自动填入手机号 [{acc_val}] 并触发获取验证码，请查收真机短信并在下方填入验证码！"
                                        })
                                    # 继续在主挂起循环中等待第二阶段人工响应
                                    wait_start = time.time()
                                    continue

                            # 分支 3: 账号密码登录注入 (存在密码)
                            elif pwd_val:
                                logger.info(f"🔑 [AI 协同合流] 命中账号密码登录模式: acc={acc_val}")
                                self._execute_credential_injection(acc_val, pwd_val, screen_info, goal=goal)

                            # 分支 4: 结构化 fields 字段按需填入
                            elif fields:
                                for f in fields:
                                    f_key = f.get("key")
                                    val = str(inputs.get(f_key, "")).strip()
                                    if not val and f_key == "sms_code" and sms_val:
                                        val = sms_val
                                    if not val:
                                        continue
                                    
                                    target_el = None
                                    t_idx = f.get("target_index")
                                    if t_idx is not None:
                                        for el in screen_info.get("elements", []):
                                            if el.get("index") == t_idx:
                                                target_el = el
                                                break
                                    if not target_el:
                                        for el in screen_info.get("elements", []):
                                            el_t = (el.get("text") or el.get("content_desc") or "").strip()
                                            if any(k in el_t for k in [f.get("label", ""), f.get("placeholder", ""), "验证码"]):
                                                target_el = el
                                                break

                                    if target_el:
                                        logger.info(f"AI 协同字段 [{f_key}] 自动填入组件: {target_el.get('bounds')}")
                                        self.executor._locate_and_type(target_el, val)
                                        time.sleep(0.4)
                                    else:
                                        logger.info(f"未找到目标组件，使用原生 ADB 直接填入字段 [{f_key}]: {val}")
                                        try:
                                            self.driver.execute_adb(["shell", "input", "text", val])
                                            time.sleep(0.4)
                                        except Exception:
                                            logger.debug("忽略异常 @ _handle_ai_requested_human_help", exc_info=True)

                            # 分支 5: 通用兜底映射（枚举屏幕上所有的输入控件，将已有值逐个填入）
                            else:
                                edit_texts = [e for e in screen_info.get("elements", []) if e.get("is_input") or "EditText" in e.get("class", "")]
                                if edit_texts and acc_val:
                                    logger.info(f"通用兜底：向第 1 个输入框填入账号/手机号: {acc_val}")
                                    self.executor._locate_and_type(edit_texts[0], acc_val)
                                    time.sleep(0.4)
                                    if len(edit_texts) >= 2 and pwd_val:
                                        logger.info(f"通用兜底：向第 2 个输入框填入密码: {pwd_val}")
                                        self.executor._locate_and_type(edit_texts[1], pwd_val)
                                        time.sleep(0.4)

                            # 处理选项选择
                            selected_choice = data.get("choice")
                            if selected_choice:
                                for el in screen_info.get("elements", []):
                                    el_t = (el.get("text") or el.get("content_desc") or "").strip()
                                    if selected_choice in el_t:
                                        logger.info(f"AI 协同点击选择项: {selected_choice}")
                                        self.executor._locate_and_click(el, None)
                                        self._wait_ui_settled(0.6)
                                        break

                            # 自动勾选协议并点击登录/提交按钮
                            time.sleep(0.4)
                            for el in screen_info.get("elements", []):
                                el_t = (el.get("text") or el.get("content_desc") or "").strip()
                                if any(k in el_t for k in ["协议", "同意", "已阅读", "我已阅读"]):
                                    try:
                                        self.executor._locate_and_click(el, None)
                                        time.sleep(0.3)
                                        break
                                    except Exception:
                                        logger.debug("忽略异常 @ _handle_ai_requested_human_help", exc_info=True)

                            for el in screen_info.get("elements", []):
                                el_t = (el.get("text") or el.get("content_desc") or "").strip()
                                if any(k in el_t for k in ["登录", "进入", "确定", "下一步", "完成", "提交"]):
                                    if not any(k in el_t for k in ["手机号登录", "密码登录", "切换", "获取验证码", "验证码登录"]):
                                        logger.info(f"自动点击协同后提交按钮: {el_t}")
                                        self.executor._locate_and_click(el, None)
                                        self._wait_ui_settled(1.5)
                                        break

                        # 🛡️ 协同成功解除：激活冷却与事实记忆注入，彻底杜绝连续弹窗轰炸
                        self._last_hitl_resolved_time = time.time()
                        self._hitl_cooldown_steps = 3
                        if not hasattr(self, "memory_context") or not isinstance(self.memory_context, list):
                            self.memory_context = []
                        self.memory_context.append("【人机协同已完成】：用户刚刚已协助提交凭证/短信验证码（或已在投屏手动完成），当前处于提交转场期。请重点观察界面跳转与业务主页，严禁立即重复发起协助请求！")

                        try: decision_file.unlink()
                        except Exception: logger.debug("忽略异常 @ _handle_ai_requested_human_help", exc_info=True)
                        return True
                except json.JSONDecodeError as e:
                    logger.warning(f"AI 协同决策文件尚未写完整，下一轮重读: {e}")
                except Exception as e:
                    logger.error(f"执行AI 协同决策失败，已消费该决策避免重放: {e}", exc_info=True)
                    try: decision_file.unlink()
                    except Exception: logger.debug("忽略异常 @ _handle_ai_requested_human_help", exc_info=True)
                    return False
            time.sleep(1.0)

        logger.warning(f"⚠️ 等待 AI 人机协同超时 ({max_wait_seconds}s)")
        return False
