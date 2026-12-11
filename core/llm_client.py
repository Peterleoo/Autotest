import json
import logging
import base64
from typing import Dict, Any, List, Optional
from config.ai_config import ai_config
from core.token_usage import TokenUsage, format_usage_line
from core.antigravity_credentials import AntigravityDisabled
from core.openai_urls import openai_base_url

logger = logging.getLogger("LLMClient")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

class LLMClient:
    """
    统一多模型客户端：支持 Antigravity / DeepSeek / Claude / OpenAI 等
    """
    _vision_unsupported_models: set = set()
    _responses_only_endpoints: set = set()

    @staticmethod
    def _is_image_unsupported_error(err: Exception) -> bool:
        msg = str(err).lower()
        return (
            "does not support image" in msg
            or "image input" in msg
            or "vision is not supported" in msg
            or ("image_url" in msg and "not support" in msg)
            or ("multimodal" in msg and "not support" in msg)
        )

    def __init__(self, provider: Optional[str] = None, model: Optional[str] = None):
        self.last_usage: TokenUsage = TokenUsage()
        self.provider = (provider or ai_config.PROVIDER).lower()
        self.override_model = model
        self.model_name = model or "default"
        self.init_error = None
        self._init_client()

    def _init_client(self):
        logger.info(f"正在初始化 AI 模型驱动: {self.provider} (指定模型: {self.override_model})")
        if self.provider == "hermes":
            try:
                from anthropic import Anthropic
                self.client = Anthropic(
                    api_key=ai_config.HERMES_API_KEY,
                    base_url=ai_config.HERMES_BASE_URL
                )
                self.model_name = self.override_model or ai_config.HERMES_MODEL
                logger.info(f"Hermes 网关初始化成功: {self.model_name} @ {ai_config.HERMES_BASE_URL}")
            except Exception as e:
                logger.error(f"初始化 Hermes 客户端失败: {e}")
                self.client = None
                self.init_error = str(e)
                self.model_name = self.override_model or getattr(ai_config, "DEEPSEEK_MODEL", "deepseek-chat")

        elif self.provider == "claude" or self.provider == "anthropic":
            try:
                from anthropic import Anthropic
                self.client = Anthropic(
                    api_key=ai_config.ANTHROPIC_API_KEY,
                    base_url=ai_config.ANTHROPIC_BASE_URL
                )
                self.model_name = self.override_model or ai_config.ANTHROPIC_MODEL
            except Exception as e:
                logger.error(f"初始化 Claude 客户端失败: {e}")
                self.client = None
                self.init_error = str(e)
                self.model_name = self.override_model or getattr(ai_config, "DEEPSEEK_MODEL", "deepseek-chat")

        elif self.provider == "deepseek":
            try:
                from openai import OpenAI
                self.client = OpenAI(
                    api_key=ai_config.DEEPSEEK_API_KEY,
                    base_url=ai_config.DEEPSEEK_BASE_URL,
                    timeout=ai_config.TIMEOUT
                )
                self.model_name = self.override_model or ai_config.DEEPSEEK_MODEL
            except Exception as e:
                logger.error(f"初始化 DeepSeek 客户端失败: {e}")
                self.client = None
                self.init_error = str(e)
                self.model_name = self.override_model or getattr(ai_config, "DEEPSEEK_MODEL", "deepseek-chat")

        elif self.provider == "antigravity" or self.provider == "gemini":
            try:
                # 兼容 Gemini/Antigravity OpenAI 协议中转或原生 SDK
                from openai import OpenAI
                self.client = OpenAI(
                    api_key=ai_config.ANTIGRAVITY_API_KEY,
                    base_url=ai_config.ANTIGRAVITY_BASE_URL,
                    timeout=ai_config.TIMEOUT,
                    max_retries=1
                )
                self.model_name = self.override_model or ai_config.ANTIGRAVITY_MODEL
            except Exception as e:
                logger.error(f"初始化 Antigravity 客户端失败: {e}")
                self.client = None
                self.init_error = str(e)
                self.model_name = self.override_model or getattr(ai_config, "DEEPSEEK_MODEL", "deepseek-chat")

        elif self.provider == "codex":
            # 共用本机 codex login 的 ChatGPT 登录；子进程在首次调用时才启动
            from core import codex_app_server
            self.client = codex_app_server.get_server()
            self.model_name = self.override_model or ai_config.CODEX_MODEL

        else: # 默认 fallback 为 openai 兼容协议
            try:
                from openai import OpenAI
                self._openai_base_url = openai_base_url(ai_config.OPENAI_BASE_URL)
                self.client = OpenAI(
                    api_key=ai_config.OPENAI_API_KEY,
                    base_url=self._openai_base_url,
                    timeout=ai_config.TIMEOUT,
                    max_retries=1,
                    default_headers={"User-Agent": "codex_cli_rs", "originator": "codex_cli_rs"},
                )
                self.model_name = self.override_model or ai_config.OPENAI_MODEL
            except Exception as e:
                logger.error(f"初始化 OpenAI 客户端失败: {e}")
                self.client = None
                self.init_error = str(e)
                self.model_name = self.override_model or getattr(ai_config, "DEEPSEEK_MODEL", "deepseek-chat")

        self.last_fallback_info: Optional[Dict[str, Any]] = None

    @staticmethod
    def _is_local_endpoint_online(base_url: str, timeout: float = 0.5) -> bool:
        """极速探测本地中转网关端口是否在线（避免 OpenAI SDK 默认多轮重试耗费 10 秒）"""
        import socket
        from urllib.parse import urlparse
        try:
            parsed = urlparse(base_url)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if host in ["127.0.0.1", "localhost", "0.0.0.0"]:
                with socket.create_connection((host, port), timeout=timeout):
                    return True
            return True
        except Exception:
            return False

    def chat_decision(self, system_prompt: str, user_prompt: str, image_base64: Optional[str] = None, memory_context: Optional[str] = None) -> Dict[str, Any]:
        """
        向大模型发送意图并获得 JSON 格式的测试动作决策
        """
        if not self.client:
            raise RuntimeError(f"模型客户端 [{self.provider}] 未就绪，请检查 API Key 与 Base URL 配置。")

        # 🚀 自动装配连续会话记忆与端侧事实上下文 (Conversation Memory Injection)
        if memory_context and memory_context.strip():
            user_prompt = f"{memory_context.strip()}\n\n{user_prompt}"

        from core.memory_manager import MemoryManager
        est_tokens = MemoryManager.estimate_tokens(system_prompt + "\n" + user_prompt)
        self.last_estimated_tokens = est_tokens

        # 若是 Google Antigravity 官方授权，直接使用 AntigravityDirectClient 原生直连端点！
        if self.provider in ["antigravity", "gemini"]:
            try:
                from core.antigravity_direct import AntigravityDirectClient
                direct_client = AntigravityDirectClient(model_name=self.model_name)
                res = direct_client.generate_content(system_prompt, user_prompt, image_base64)
                logger.info(f"✨ Google Antigravity [{self.model_name}] 原生官方授权调用成功！")
                self._report_usage(direct_client.last_usage)
                return res
            except Exception as e:
                if isinstance(e, AntigravityDisabled):
                    logger.info("Google 反代（Antigravity）账号已停用，本次改用 Hermes 企业网关")
                else:
                    logger.warning(
                        f"Google Antigravity 官方直连异常 ({e})，"
                        f"自动平滑降级至 Hermes 企业网关保底保障测试..."
                    )
                try:
                    fallback_client = LLMClient(provider="hermes")
                    res = fallback_client.chat_decision(system_prompt, user_prompt, image_base64)
                    self.last_fallback_info = {
                        "fallback": True,
                        "original_provider": self.provider,
                        "fallback_provider": "hermes",
                        "model": fallback_client.model_name,
                        "reason": f"Google 官方授权端点异常: {e}"
                    }
                    if isinstance(res, dict):
                        res["_fallback_info"] = self.last_fallback_info
                    return res
                except Exception as fb_err:
                    raise RuntimeError(f"Google 授权端点异常 ({e}) 且备用网关异常 ({fb_err})")

        # 0. 本机 Codex app-server 分支
        if self.provider == "codex":
            try:
                raw_text = self.client.decide(
                    system_prompt, user_prompt, image_base64,
                    model=self.model_name, effort=ai_config.CODEX_EFFORT, timeout=ai_config.TIMEOUT,
                )
                codex_usage = getattr(self.client, "last_usage", None)
                if codex_usage is not None and not getattr(codex_usage, "is_empty", True):
                    self._report_usage(codex_usage)
                else:
                    comp_tokens = MemoryManager.estimate_tokens(raw_text or "")
                    self._report_usage(TokenUsage(
                        prompt_tokens=est_tokens,
                        completion_tokens=comp_tokens,
                        total_tokens=est_tokens + comp_tokens,
                        model=self.model_name or "codex",
                    ))
            except Exception as e:
                logger.warning(f"本机 Codex 调用异常 ({e})，自动降级至 Hermes 企业网关...")
                try:
                    fallback_client = LLMClient(provider="hermes")
                    res = fallback_client.chat_decision(system_prompt, user_prompt, image_base64)
                except Exception as fb_err:
                    raise RuntimeError(f"本机 Codex 异常 ({e}) 且备用网关异常 ({fb_err})")
                self.last_fallback_info = {
                    "fallback": True,
                    "original_provider": self.provider,
                    "fallback_provider": "hermes",
                    "model": fallback_client.model_name,
                    "reason": f"本机 Codex 异常: {e}"
                }
                if isinstance(res, dict):
                    res["_fallback_info"] = self.last_fallback_info
                return res

        # 1. Claude / Hermes (Anthropic 格式) 调用分支
        elif self.provider in ["hermes", "claude", "anthropic"]:
            if image_base64 and self.model_name in self._vision_unsupported_models:
                logger.info(f"模型 [{self.model_name}] 已标记不支持视觉输入，自动以纯文本(UI树+OCR)模式调用")
                image_base64 = None

            def _build_anthropic_kwargs(use_image: bool) -> Dict[str, Any]:
                c = []
                if use_image and image_base64:
                    c.append({
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": image_base64
                        }
                    })
                c.append({"type": "text", "text": user_prompt})
                return {
                    "model": self.model_name,
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": c}],
                    "max_tokens": 2048
                }

            try:
                response = self.client.messages.create(**_build_anthropic_kwargs(bool(image_base64)))
            except Exception as e:
                if image_base64 and self._is_image_unsupported_error(e):
                    self._vision_unsupported_models.add(self.model_name)
                    logger.warning(f"模型 [{self.model_name}] 不支持图像输入，自动降级为纯文本(UI树+OCR)重试...")
                    response = self.client.messages.create(**_build_anthropic_kwargs(False))
                else:
                    logger.error(f"调用模型失败: {e}")
                    raise e
            self._report_usage(TokenUsage.from_anthropic(getattr(response, "usage", None), self.model_name))

            # 遍历 content 取出 text（过滤 thinking block）
            raw_text = ""
            for block in response.content:
                if getattr(block, "type", "") == "text":
                    raw_text += getattr(block, "text", "")
                elif isinstance(block, dict) and block.get("type") == "text":
                    raw_text += block.get("text", "")

            if not raw_text and response.content:
                raw_text = str(response.content[-1])

        # 2. OpenAI / DeepSeek / Antigravity 兼容协议分支
        else:
            if image_base64 and self.model_name in self._vision_unsupported_models:
                logger.info(f"模型 [{self.model_name}] 已标记不支持视觉输入，自动以纯文本(UI树+OCR)模式调用")
                image_base64 = None

            def _build_openai_messages(use_image: bool) -> List[Dict[str, Any]]:
                msgs = [{"role": "system", "content": system_prompt}]
                u_content = []
                if use_image and image_base64:
                    u_content.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{image_base64}"}
                    })
                u_content.append({"type": "text", "text": user_prompt})
                msgs.append({"role": "user", "content": u_content})
                return msgs

            def _call_responses(use_image: bool) -> str:
                content = [{"type": "input_text", "text": user_prompt}]
                if use_image and image_base64:
                    content.insert(0, {"type": "input_image", "image_url": f"data:image/png;base64,{image_base64}"})
                req_kwargs: Dict[str, Any] = {
                    "model": self.model_name,
                    "instructions": system_prompt,
                    "input": [{"role": "user", "content": content}],
                    "stream": True,
                }
                effort = ai_config.OPENAI_REASONING_EFFORT
                if effort in ("low", "medium", "high"):
                    req_kwargs["reasoning"] = {"effort": effort}
                stream = self.client.responses.create(**req_kwargs)
                parts = []
                completed = False
                try:
                    for event in stream:
                        kind = getattr(event, "type", "")
                        if kind == "response.output_text.delta":
                            parts.append(getattr(event, "delta", ""))
                        elif kind == "response.completed":
                            completed = True
                            result = event.response
                            self._report_usage(TokenUsage.from_responses(getattr(result, "usage", None), self.model_name))
                            if not parts:
                                parts.append(getattr(result, "output_text", "") or "")
                        elif kind in ("response.failed", "response.incomplete", "error"):
                            raise RuntimeError(f"Responses 流式请求失败: {event}")
                finally:
                    close = getattr(stream, "close", None)
                    if close:
                        close()
                if not completed:
                    raise RuntimeError("Responses 流在完成前中断")
                return "".join(parts)

            def _call_openai(use_image: bool) -> str:
                protocol = ai_config.OPENAI_API_PROTOCOL if self.provider == "openai" else "auto"
                if protocol not in ("auto", "chat", "responses"):
                    raise ValueError(f"不支持的 OPENAI_API_PROTOCOL: {protocol}")
                endpoint_key = (
                    openai_base_url(getattr(self, "_openai_base_url", "") or ai_config.OPENAI_BASE_URL),
                    self.model_name,
                )
                if protocol == "responses" or (
                    self.provider == "openai"
                    and protocol == "auto"
                    and endpoint_key in self._responses_only_endpoints
                ):
                    return _call_responses(use_image)
                try:
                    response = self.client.chat.completions.create(
                        model=self.model_name,
                        messages=_build_openai_messages(use_image),
                        temperature=ai_config.TEMPERATURE,
                        response_format={"type": "json_object"} if "deepseek" not in self.model_name else None,
                    )
                except Exception as err:
                    if (self.provider == "openai" and protocol == "auto"
                            and getattr(err, "status_code", None) == 400
                            and "chat_completions_disabled" in str(err).lower()):
                        self._responses_only_endpoints.add(endpoint_key)
                        logger.info("服务端禁用 Chat Completions，已记住并切换到 Responses 流式接口")
                        return _call_responses(use_image)
                    raise
                self._report_usage(TokenUsage.from_openai(getattr(response, "usage", None), self.model_name))
                return response.choices[0].message.content

            try:
                raw_text = _call_openai(bool(image_base64))
            except Exception as e:
                if image_base64 and self._is_image_unsupported_error(e):
                    self._vision_unsupported_models.add(self.model_name)
                    logger.warning(f"模型 [{self.model_name}] 不支持图像输入，自动降级为纯文本(UI树+OCR)重试...")
                    try:
                        raw_text = _call_openai(False)
                    except Exception as retry_err:
                        raise RuntimeError(f"调用模型 [{self.provider}] 纯文本降级重试异常: {retry_err}")
                else:
                    logger.warning(f"调用 [{self.provider}] 异常: {e}，自动尝试 fallback 到 Hermes 企业网关...")
                    if self.provider != "hermes":
                        try:
                            fallback_client = LLMClient(provider="hermes")
                            res = fallback_client.chat_decision(system_prompt, user_prompt, image_base64)
                            self.last_fallback_info = {
                                "fallback": True,
                                "original_provider": self.provider,
                                "fallback_provider": "hermes",
                                "model": fallback_client.model_name,
                                "reason": str(e)
                            }
                            if isinstance(res, dict):
                                res["_fallback_info"] = self.last_fallback_info
                            return res
                        except Exception:
                            logger.debug("忽略异常 @ chat_decision", exc_info=True)
                    raise RuntimeError(f"调用模型 [{self.provider}] 异常: {e}")

        parsed_json = self._parse_json_response(raw_text)
        if self.last_fallback_info and isinstance(parsed_json, dict):
            parsed_json["_fallback_info"] = self.last_fallback_info
        return parsed_json

    def _report_usage(self, usage: TokenUsage) -> None:
        """记录本次调用的真实用量，并输出 [TOKEN_USAGE] 行供父进程累加到会话"""
        self.last_usage = usage
        if not usage.is_empty:
            logger.info(format_usage_line(usage))

    def _parse_json_response(self, text: str) -> Dict[str, Any]:
        text = text.strip()
        # 清理 markdown codeblock
        if text.startswith("```json"):
            text = text[7:]
        elif text.startswith("```"):
            text = text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()

        try:
            return json.loads(text)
        except Exception as e:
            logger.warning(f"直接解析 JSON 失败: {e}，尝试提取子串...")
            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end != -1 and end > start:
                try:
                    return json.loads(text[start:end+1])
                except Exception:
                    logger.debug("忽略异常 @ _parse_json_response", exc_info=True)
            return {"status": "ok", "action": "step_inferred", "raw_content": text[:300]}
