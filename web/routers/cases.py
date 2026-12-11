# -*- coding: utf-8 -*-
"""固化用例、交付物回放、测试套件与回归接口"""
from fastapi import APIRouter
import os
import re
import sys
import time
import json
import asyncio
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
from fastapi import Request, Form, Body
from fastapi.responses import JSONResponse
from web.path_safety import safe_path
from core.task_common import SESSIONS_STORE_DIR
from config.settings import settings
from ai_engine.solidifier import Solidifier
from core.local_replay_runner import local_replay_runner, parse_steps_from_py, steps_to_action_history
from core.report_generator import REPORTS_DIR
from core.document_extractor import DocumentExtractor
from core.test_spec_synthesizer import TestSpecSynthesizer

from web.shared import (
    BASE_DIR,
    KNOWN_APP_META,
    UPLOADS_DIR,
    app_mgr,
    logger,
    resolve_target_device_id,
    task_mgr,
)

router = APIRouter()


@router.get("/api/deliverables")
async def get_deliverables_list():
    """获取 .pm/deliverables.json 注册的所有交付物列表"""
    from core.deliverables_manager import deliverables_mgr
    return JSONResponse({"deliverables": deliverables_mgr.list_deliverables()})


@router.post("/api/deliverables/replay")
def replay_deliverable(payload: Dict[str, Any] = Body(...)):
    """⚡ 0 Token 毫秒级原生用例回放：统一复用 _execute_pytest_script 并自动绑定在线真机与目标包名"""
    safe_ref = payload.get("safeRef") or payload.get("script_path") or payload.get("filename") or ""
    app_id = _norm_opt_str(payload.get("app_id"))
    if not safe_ref:
        return JSONResponse({"success": False, "passed": False, "duration": 0, "error": "缺少测试脚本路径 (safeRef 为空)"})

    file_path: Optional[Path] = None
    ref_name = Path(safe_ref).name
    cand_script, _ = _resolve_solidified_script(safe_ref, app_id)
    if cand_script.exists() and cand_script.is_file():
        file_path = cand_script
    else:
        try:
            base_cand = safe_path(BASE_DIR, safe_ref)
            if base_cand.exists() and base_cand.is_file():
                file_path = base_cand
        except Exception:
            logger.debug("根目录寻址跳过 @ replay_deliverable", exc_info=True)
        if not file_path and settings.SOLIDIFIED_DIR.exists():
            matched = list(settings.SOLIDIFIED_DIR.rglob(ref_name))
            if matched and matched[0].is_file():
                file_path = matched[0]

    if not file_path or not file_path.exists():
        return JSONResponse({
            "success": False,
            "passed": False,
            "duration": 0,
            "error": f"测试脚本未找到: 在用例库中未检索到【{ref_name}】"
        })

    case_dir = file_path.parent
    device_id = resolve_target_device_id(payload.get("device_id"))
    if not device_id:
        online_devs = _list_online_android_devices()
        device_id = online_devs[0] if online_devs else None
    if not device_id:
        return JSONResponse({
            "success": False,
            "passed": False,
            "duration": 0,
            "error": "未检测到在线 Android 真机，请连接 USB 真机并开启 USB 调试后重试",
            "summary": "未检测到在线真机",
        })

    resolved_pkg = _norm_opt_str(payload.get("app_package")) or _resolve_app_package_for_dir(
        app_id or case_dir.name,
        case_dir=case_dir,
        filename=file_path.name,
    )
    run_res = _execute_pytest_script(
        script_path=file_path,
        case_dir=case_dir,
        device_id=device_id,
        app_package=resolved_pkg,
    )

    dur_raw = str(run_res.get("duration") or "0").rstrip("s")
    try:
        dur_sec = float(dur_raw)
    except ValueError:
        dur_sec = 0.0

    passed = (run_res.get("status") == "PASS")
    err_summary = run_res.get("error_summary") or ""
    raw_output = run_res.get("stdout") or ""
    if run_res.get("stderr"):
        raw_output = f"{raw_output}\n{run_res['stderr']}".strip()

    return JSONResponse({
        "success": True,
        "passed": passed,
        "duration": dur_sec,
        "error": err_summary if not passed else "",
        "summary": err_summary or run_res.get("message") or "",
        "output": raw_output[:3000],
        "returncode": 0 if passed else 1,
        "report_url": run_res.get("report_url") or "",
        "app_id": run_res.get("app_id") or case_dir.name,
        "device_id": device_id,
        "app_package": resolved_pkg,
    })


# ================= 需求文档驱动用例智能生成与自由编排套件 (Suite Builder) API =================

@router.post("/api/test_suite/synthesize")
async def synthesize_test_suite(request: Request):
    """
    根据上传的需求文档提取文本并智能生成系统级测试用例套件 (Suite Builder)
    支持 json payload 或 form 提交:
    - filename: 已上传在 data/uploads/ 下的文件名
    - doc_path: 服务器文件绝对路径或相对路径
    - doc_text: 纯文本需求
    - provider / model: 可选模型覆盖
    """
    try:
        data = {}
        if isinstance(request, dict):
            data = request
        else:
            content_type = request.headers.get("content-type", "")
            if "application/json" in content_type:
                data = await request.json()
            else:
                form = await request.form()
                data = dict(form)

        filename = data.get("filename", "")
        doc_path = data.get("doc_path", "")
        doc_text = data.get("doc_text", "")
        provider = data.get("provider")
        model = data.get("model")

        # 1. 尝试从 filename 或 doc_path 提取文本
        orig_filename = data.get("doc_filename") or data.get("original_filename")
        resolved_filename = orig_filename or filename or (Path(doc_path).name if doc_path else "需求文档")
        if not doc_text:
            target_p = None
            if filename:
                target_p = UPLOADS_DIR / filename
                if not target_p.exists():
                    target_p = BASE_DIR / "data" / "uploads" / filename
            elif doc_path:
                target_p = Path(doc_path)

            if target_p and target_p.exists():
                doc_text = DocumentExtractor.extract_text(str(target_p))
                if not orig_filename:
                    resolved_filename = target_p.name

        suite = TestSpecSynthesizer.synthesize_from_doc(
            doc_text=doc_text,
            filename=resolved_filename,
            provider=provider,
            model=model
        )
        return {"success": True, "suite": suite}
    except Exception as e:
        logger.error(f"智能提炼测试套件失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "message": f"提炼测试套件失败: {str(e)}"})


@router.post("/api/test_suite/run")
async def run_systemic_test_suite(payload: Dict[str, Any] = Body(...)):
    """
    接收编排后的用例列表与配置，创建/接续系统级测试任务
    """
    try:
        session_id = payload.get("session_id")
        suite_data = payload.get("suite_data")
        if not suite_data and "cases" in payload:
            suite_data = payload

        keep_state = payload.get("keep_state", True)
        res = task_mgr.run_systemic_suite(
            session_id=session_id,
            suite_data=suite_data,
            keep_state=keep_state
        )
        return res
    except ValueError as e:
        return JSONResponse(status_code=400, content={"success": False, "message": str(e)})
    except Exception as e:
        logger.error(f"启动系统级用例套件失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "message": f"启动套件失败: {str(e)}"})


@router.post("/api/test_suite/save")
async def save_test_suite_endpoint(payload: Dict[str, Any] = Body(...)):
    """
    保存用例套件至持久化目录 (data/test_suites/)
    """
    try:
        suite_data = payload.get("suite_data") if "suite_data" in payload else payload
        res = task_mgr.save_test_suite(suite_data)
        return {"success": True, "suite_id": res.get("suite_id"), "suite": res, "message": "套件已成功保存至项目用例库！"}
    except Exception as e:
        logger.error(f"保存测试套件失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "message": f"保存套件失败: {str(e)}"})


@router.get("/api/test_suites")
async def list_test_suites_endpoint():
    """
    获取所有已保存的系统测试套件列表
    """
    try:
        suites = task_mgr.list_test_suites()
        return {"success": True, "suites": suites, "total": len(suites)}
    except Exception as e:
        logger.error(f"获取测试套件列表失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "message": f"获取套件列表失败: {str(e)}"})


@router.get("/api/ai/suggest_cases", operation_id="suggest_cases_get")
@router.post("/api/ai/suggest_cases", operation_id="suggest_cases_post")
async def suggest_cases(request: Request, app_name: Optional[str] = None, package_name: Optional[str] = None):
    """AI 测试用例助手：针对当前应用生成端到端业务旅程套件与单点精选用例 (Journey Synthesizer)"""
    if not app_name:
        app_name = request.query_params.get("app_name") or "待测应用"
    if not package_name:
        package_name = request.query_params.get("package_name") or ""

    from core.journey_synthesizer import JourneySynthesizer
    domain = JourneySynthesizer.infer_app_domain(f"{app_name} {package_name}")
    suites = JourneySynthesizer.generate_journey_suites(app_name, package_name)
    cases = JourneySynthesizer.generate_single_cases(app_name, package_name)

    return {
        "app_name": app_name,
        "package_name": package_name,
        "domain": domain,
        "journey_suites": suites,
        "cases": cases
    }


DEFAULT_PRESET_METADATA = {
    "test_beike_search_p0.py": {
        "id": "CASE-01",
        "title": "二手房区域商圈级联筛选断言",
        "module": "房源搜索",
        "level": "P0",
        "desc": "定位首页二手房频道，级联选择朝阳-望京商圈，断言返回房源列表首项卡片包含望京商圈标签并记录响应耗时。",
        "precondition": "待测 App 已安装启动，无需登录态。",
        "pass_rate": "100%",
        "avg_duration": "2.4s"
    },
    "test_publish_validate_p0.py": {
        "id": "CASE-02",
        "title": "发布房源字段必填校验与异常拦截",
        "module": "业务表单",
        "level": "P0",
        "desc": "进入房源发布流程，在售价、户型及联系方式字段输入非法及空值参数，断言前端表单校验浮窗拦截与提交阻断。",
        "precondition": "需要具备发布权限的基础访客或经纪人态。",
        "pass_rate": "100%",
        "avg_duration": "3.1s"
    },
    "test_nav_tabs_p1.py": {
        "id": "CASE-03",
        "title": "首页金刚区与底栏核心模块遍历巡检",
        "module": "核心导航",
        "level": "P1",
        "desc": "依次点击首页主要金刚区业务入口，并切换底部导航栏各一级 Tab，断言各级页面视图渲染完整无白屏死锁。",
        "precondition": "应用冷启动完成并跳过引导广告。",
        "pass_rate": "100%",
        "avg_duration": "4.2s"
    },
    "test_detail_gallery_p1.py": {
        "id": "CASE-04",
        "title": "房源详情画廊大图滑动与IM咨询唤起",
        "module": "房源搜索",
        "level": "P1",
        "desc": "进入精选房源详情，软手势轮播画廊多图，点击在线微聊咨询，断言即时聊天浮窗正常呼出并渲染输入框。",
        "precondition": "首页有展示推荐房源卡片。",
        "pass_rate": "98%",
        "avg_duration": "2.8s"
    },
    "test_user_profile_p2.py": {
        "id": "CASE-05",
        "title": "个人中心偏好设置与缓存清理验证",
        "module": "系统设置",
        "level": "P2",
        "desc": "切换至'我的'个人中心，进入通用设置页执行缓存清理，并切换深色模式开关，断言界面即时响应生效。",
        "precondition": "已进入'我的'个人中心页面。",
        "pass_rate": "100%",
        "avg_duration": "1.9s"
    }
}


def load_cases_metadata(target_dir: Optional[Path] = None) -> Dict[str, Any]:
    base_dir = target_dir or settings.SOLIDIFIED_DIR
    base_dir.mkdir(parents=True, exist_ok=True)
    meta_file = base_dir / "cases_metadata.json"
    if meta_file.exists():
        try:
            with open(meta_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.warning(f"读取用例元数据失败 ({meta_file}): {e}")
    if target_dir and (settings.SOLIDIFIED_DIR / "cases_metadata.json").exists():
        try:
            with open(settings.SOLIDIFIED_DIR / "cases_metadata.json", "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            logger.debug("忽略异常 @ load_cases_metadata", exc_info=True)
    return dict(DEFAULT_PRESET_METADATA)


def save_cases_metadata(data: Dict[str, Any], target_dir: Optional[Path] = None):
    base_dir = target_dir or settings.SOLIDIFIED_DIR
    base_dir.mkdir(parents=True, exist_ok=True)
    meta_file = base_dir / "cases_metadata.json"
    try:
        with open(meta_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"保存用例元数据失败 ({meta_file}): {e}")


def auto_categorize_case(goal: str, title: str = "", steps: list = None) -> tuple:
    """根据用例目标及执行步骤，智能识别业务模块、用例层级与中文标题"""
    g_lower = f"{goal} {title}".lower()

    # 优先基于用户的核心测试目标进行定性
    if any(k in g_lower for k in ["登录", "注册", "手机号", "验证码", "密码", "协议", "授权", "退出登录"]):
        module = "用户鉴权"
        level = "P0"
    elif any(k in g_lower for k in ["搜索", "筛选", "商圈", "找房", "二手房", "整租", "合租", "租房", "买房", "租金", "户型"]):
        module = "房源搜索"
        level = "P0" if any(k in g_lower for k in ["搜索", "商圈", "筛选", "租金"]) else "P1"
    elif any(k in g_lower for k in ["发布", "委托", "售房", "出租", "表单", "录入", "必填"]):
        module = "业务表单"
        level = "P0" if any(k in g_lower for k in ["必填", "拦截", "提交"]) else "P1"
    elif any(k in g_lower for k in ["导航", "tab", "底栏", "金刚区", "巡检", "遍历", "流转"]):
        module = "核心导航"
        level = "P1"
    elif any(k in g_lower for k in ["个人中心", "我的", "设置", "缓存", "主题", "深色模式", "偏好", "清理"]):
        module = "系统设置"
        level = "P2"
    else:
        # 次级基于步骤文本综合匹配
        steps_text = " ".join([f"{s.get('title','')} {s.get('desc','')}" for s in (steps or []) if isinstance(s, dict)]).lower()
        if any(k in steps_text for k in ["登录", "验证码"]):
            module = "用户鉴权"
            level = "P0"
        elif any(k in steps_text for k in ["搜索", "筛选", "商圈", "找房"]):
            module = "房源搜索"
            level = "P0"
        elif any(k in steps_text for k in ["表单", "发布", "委托", "必填"]):
            module = "业务表单"
            level = "P0"
        elif any(k in steps_text for k in ["导航", "tab", "金刚区"]):
            module = "核心导航"
            level = "P1"
        elif any(k in steps_text for k in ["设置", "缓存", "主题"]):
            module = "系统设置"
            level = "P2"
        else:
            module = "业务通用"
            level = "P1"

    clean_title = title or goal[:24]
    if len(clean_title) > 28:
        clean_title = clean_title[:28] + "..."
    return module, level, clean_title


def resolve_session_app_id(session: dict) -> str:
    """提取会话确切归属的 App 工程标识 (app_id)"""
    aid = session.get("app_id")
    if aid and aid != "demo_app":
        return aid
    fn = session.get("app_filename")
    if fn:
        from pathlib import Path
        return Path(fn).stem
    pkg = str(session.get("app_package") or "")
    lbl = str(session.get("app_label") or "")
    if "apicloud.A6995433058179" in pkg or "象盒找房" in lbl:
        return "xianghe_zhaofang"
    if "xhj.workbench" in pkg or "象盒工作台" in lbl:
        return "xianghe_workbench"
    if pkg:
        return re.sub(r"[^\w]+", "_", pkg).strip("_").lower()
    if lbl:
        return re.sub(r"[^\w]+", "_", lbl).strip("_").lower()
    return "demo_app"


def parse_case_timestamp(file_path: Path, meta: dict) -> tuple:
    """提取用例的高精度时间戳与可读时间字符串，确保绝对时间倒序"""
    created_at_str = meta.get("created_at")
    if created_at_str:
        try:
            dt = datetime.strptime(created_at_str, "%Y-%m-%d %H:%M:%S")
            return dt.timestamp(), dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            logger.debug("忽略异常 @ parse_case_timestamp", exc_info=True)

    m = re.search(r"(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", file_path.name)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                          int(m.group(4)), int(m.group(5)), int(m.group(6)))
            return dt.timestamp(), dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            logger.debug("忽略异常 @ parse_case_timestamp", exc_info=True)

    mtime = file_path.stat().st_mtime
    dt = datetime.fromtimestamp(mtime)
    return mtime, dt.strftime("%Y-%m-%d %H:%M")


def _resolve_solidified_script(filename: str, app_id: Optional[str] = None) -> Tuple[Path, Path]:
    """安全解析固化脚本绝对路径及所属工程目录（兼容根目录与各 app_id 子目录）"""
    # 先对 filename 做防穿越校验
    root_candidate = safe_path(settings.SOLIDIFIED_DIR, filename)

    if app_id:
        app_dir = safe_path(settings.SOLIDIFIED_DIR, app_id)
        if not ("/" in filename or "\\" in filename):
            sub_candidate = safe_path(app_dir, Path(filename).name)
        else:
            sub_candidate = root_candidate
        if sub_candidate.exists() and sub_candidate.is_file():
            return sub_candidate, sub_candidate.parent
        # 若显式指定 app_id 但只存在根目录兼容路径
        if root_candidate.exists() and root_candidate.is_file():
            return root_candidate, root_candidate.parent
        return sub_candidate, app_dir

    if root_candidate.exists() and root_candidate.is_file():
        return root_candidate, root_candidate.parent

    # 未指定 app_id 时，按纯文件名在各子目录下检索
    if not ("/" in filename or "\\" in filename) and settings.SOLIDIFIED_DIR.exists():
        for sub in sorted(settings.SOLIDIFIED_DIR.iterdir()):
            if sub.is_dir() and not sub.name.startswith((".", "_")) and sub.name != "__pycache__":
                cand = sub / root_candidate.name
                if cand.exists() and cand.is_file():
                    return cand, sub

    return root_candidate, root_candidate.parent


def _resolve_app_package_for_dir(
    app_id: Optional[str],
    case_dir: Optional[Path] = None,
    filename: Optional[str] = None,
) -> str:
    """提取 app_id/用例对应的 Android 包名，用于 pytest 子进程驱动精确拉起待测应用"""
    meta_entry: Dict[str, Any] = {}
    if case_dir and filename:
        try:
            meta_entry = load_cases_metadata(case_dir).get(filename, {}) or {}
            pkg_in_meta = str(meta_entry.get("app_package") or "").strip()
            if pkg_in_meta:
                return pkg_in_meta
        except Exception:
            logger.debug("读取用例元数据 app_package 跳过 @ _resolve_app_package_for_dir", exc_info=True)

    if app_id:
        if app_id in KNOWN_APP_META:
            pkg = str(KNOWN_APP_META[app_id].get("package") or "")
            if pkg:
                return pkg
        apk_candidate = settings.APPS_DIR / f"{app_id}.apk"
        if apk_candidate.exists():
            try:
                info = app_mgr.get_apk_info(apk_candidate)
                pkg = str(info.get("package") or "")
                if pkg:
                    return pkg
            except Exception:
                logger.debug("解析 APK 信息跳过 @ _resolve_app_package_for_dir", exc_info=True)

    sess_id = str(meta_entry.get("session_id") or "").strip()
    if sess_id:
        sess_file = SESSIONS_STORE_DIR / f"{sess_id}.json"
        if sess_file.exists():
            try:
                with open(sess_file, "r", encoding="utf-8") as f:
                    sess_data = json.load(f)
                pkg = str(sess_data.get("app_package") or "").strip()
                if pkg:
                    return pkg
            except Exception:
                logger.debug("读取会话 app_package 跳过 @ _resolve_app_package_for_dir", exc_info=True)

    return str(getattr(settings, "ANDROID_APP_PACKAGE", "") or "")


def _list_online_android_devices() -> List[str]:
    """查询当前通过 ADB 在线的 Android 真机序列号列表"""
    try:
        res = subprocess.run([app_mgr.adb_bin, "devices"], capture_output=True, text=True, timeout=5)
        if res.returncode != 0:
            return []
        devs = []
        for line in (res.stdout or "").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                devs.append(parts[0])
        return devs
    except Exception as e:
        logger.warning(f"探测在线真机失败: {e}")
        return []


def _extract_pytest_error_summary(stdout: str, stderr: str) -> str:
    combined = "\n".join([stdout or "", stderr or ""])
    for line in reversed(combined.splitlines()):
        stripped = line.strip()
        if any(k in stripped for k in ("AssertionError:", "RuntimeError:", "FAILED ", "ERROR:", "Exception:")):
            return stripped[:180]
    for line in reversed(combined.splitlines()):
        stripped = line.strip()
        if stripped and not stripped.startswith("="):
            return stripped[:180]
    return ""


def _execute_pytest_script(
    script_path: Path,
    case_dir: Path,
    device_id: Optional[str] = None,
    app_package: Optional[str] = None,
) -> Dict[str, Any]:
    """真实执行单个已固化 pytest 脚本、生成报告并回写 last_run 元数据"""
    start_t = time.time()
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:18]
    report_html_name = f"pytest_report_{timestamp_str}.html"
    report_file = REPORTS_DIR / report_html_name

    env = os.environ.copy()
    if device_id:
        env["ANDROID_DEVICE_ID"] = device_id
    if app_package:
        env["ANDROID_APP_PACKAGE"] = app_package

    cmd = [
        sys.executable, "-m", "pytest",
        str(script_path), "-v", "-s",
        f"--html={report_file}", "--self-contained-html",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(BASE_DIR), env=env, timeout=120)
        returncode = proc.returncode
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
    except subprocess.TimeoutExpired as e:
        returncode = 1
        stdout = e.stdout.decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        stderr = f"回放执行超时 (>120s): {e}"

    duration = round(time.time() - start_t, 2)
    status = "PASS" if returncode == 0 else "FAIL"
    err_summary = "" if status == "PASS" else _extract_pytest_error_summary(stdout, stderr)
    ran_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report_url = f"/reports/{report_html_name}"

    meta_data = {
        "title": f"【原生回归】{script_path.name}",
        "goal": f"原生独立重放: {script_path.name} (0 Token 极速回归)",
        "mode": "本地原生回归",
        "status": status,
        "pass_rate": "100%" if status == "PASS" else "0%",
        "duration": f"{duration:.2f}s",
        "created_at": ran_at,
    }
    (REPORTS_DIR / f"pytest_report_{timestamp_str}.json").write_text(
        json.dumps(meta_data, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    try:
        cases_meta = load_cases_metadata(case_dir)
        entry = cases_meta.get(script_path.name, {})
        entry["avg_duration"] = f"{duration:.2f}s"
        entry["pass_rate"] = "100%" if status == "PASS" else "0%"
        entry["last_run"] = {
            "status": status,
            "duration": f"{duration:.2f}s",
            "report_url": report_url,
            "ran_at": ran_at,
            "error_summary": err_summary,
        }
        cases_meta[script_path.name] = entry
        save_cases_metadata(cases_meta, case_dir)
    except Exception as e:
        logger.warning(f"回写用例运行元数据失败: {e}")

    return {
        "success": status == "PASS",
        "status": status,
        "filename": script_path.name,
        "app_id": case_dir.name,
        "duration": f"{duration:.2f}s",
        "stdout": stdout,
        "stderr": stderr,
        "error_summary": err_summary,
        "report_url": report_url,
        "ran_at": ran_at,
        "message": f"固化脚本 [{script_path.name}] 执行{'通过' if status == 'PASS' else '失败'} ({duration:.2f}s)",
    }


@router.get("/api/solidified_cases")
async def get_solidified_cases(app_id: Optional[str] = None):
    """获取指定 App 项目文件夹下的测试用例资产（严格按 app_id 隔离，不混入根目录脚本）"""
    cases = []
    explicit_app = bool(app_id and app_id.strip())
    if explicit_app:
        target_dir = safe_path(settings.SOLIDIFIED_DIR, app_id.strip())
        target_dir.mkdir(parents=True, exist_ok=True)
        py_files = list(target_dir.glob("*.py"))
    else:
        target_dir = settings.SOLIDIFIED_DIR / "demo_app"
        if not target_dir.exists() or not list(target_dir.glob("*.py")):
            target_dir = settings.SOLIDIFIED_DIR
        py_files = list(target_dir.glob("*.py"))
        if not py_files and target_dir != settings.SOLIDIFIED_DIR:
            py_files = list(settings.SOLIDIFIED_DIR.glob("*.py"))

    metadata = load_cases_metadata(target_dir)
    modules_seen = []

    for f in py_files:
        if f.name in metadata:
            meta = dict(metadata[f.name])
        else:
            mod, lvl, tit = auto_categorize_case(f.stem, f.stem)
            meta = {
                "id": f"CASE-{len(cases)+1:02d}",
                "title": tit.replace("test_", "").replace("_", " "),
                "module": mod,
                "level": lvl,
                "desc": f"针对 {f.stem} 的自动化标准回归测试脚本。",
                "precondition": "待测 App 启动就绪。",
                "pass_rate": "未运行",
                "avg_duration": "-",
            }

        mod_name = meta.get("module") or "业务通用"
        if mod_name not in modules_seen:
            modules_seen.append(mod_name)

        missing_assertion = meta.get("missing_assertion")
        if missing_assertion is None:
            try:
                missing_assertion = "assert " not in f.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                missing_assertion = False

        sort_ts, time_display = parse_case_timestamp(f, meta)
        meta_steps = meta.get("steps")
        if isinstance(meta_steps, list) and meta_steps:
            step_count = len(meta_steps)
        else:
            try:
                step_count = len(parse_steps_from_py(f))
            except Exception:
                logger.debug(f"计算用例步骤数跳过 ({f.name})", exc_info=True)
                step_count = 0

        cases.append({
            "filename": f.name,
            "path": str(f),
            "app_id": target_dir.name,
            "size": f"{f.stat().st_size} 字节",
            "modified": f.stat().st_mtime,
            "sort_timestamp": sort_ts,
            "time_display": time_display,
            "created_at": meta.get("created_at") or time_display,
            "missing_assertion": bool(missing_assertion),
            "step_count": step_count,
            "last_run": meta.get("last_run"),
            **meta
        })

    # 🌟 严格按真实生成时间从新到旧倒序排列
    cases.sort(key=lambda c: c.get("sort_timestamp", 0), reverse=True)
    return {"cases": cases, "app_id": target_dir.name, "modules": modules_seen}


@router.post("/api/sessions/{session_id}/save_to_local_case")
async def save_session_to_local_case(
    session_id: str,
    custom_title: Optional[str] = Form(None),
    custom_module: Optional[str] = Form(None)
):
    """
    用户主动将满意测试会话固化保存为本地用例，并基于业务意图自动识别归类
    """
    session = task_mgr.sessions.get(session_id)
    if not session:
        sess_file = SESSIONS_STORE_DIR / f"{session_id}.json"
        if sess_file.exists():
            try:
                with open(sess_file, "r", encoding="utf-8") as f:
                    session = json.load(f)
                    task_mgr.sessions[session_id] = session
            except Exception:
                logger.debug("忽略异常 @ save_session_to_local_case", exc_info=True)
    if not session:
        return {"success": False, "message": f"未找到对应测试会话: {session_id}"}

    # 若已固化，直接返回既有信息
    if session.get("is_solidified") and session.get("solidified_filename"):
        fn = session["solidified_filename"]
        aid = session.get("solidified_app_id") or resolve_session_app_id(session)
        target = settings.SOLIDIFIED_DIR / aid / fn
        if not target.exists():
            target = settings.SOLIDIFIED_DIR / fn
        if target.exists() or session.get("is_solidified"):
            return {
                "success": True,
                "already_saved": True,
                "filename": fn,
                "title": session.get("title") or session.get("goal") or "自动化回归测试用例",
                "module": session.get("solidified_module", "业务通用"),
                "message": f"该用例已存在于本地用例库【{session.get('solidified_module', '业务通用')}】中"
            }

    goal = session.get("goal", "")
    title = session.get("title", "")
    plan_steps = session.get("plan_steps", [])

    # 1. 自动智能识别分类与层级
    auto_module, auto_level, clean_title = auto_categorize_case(goal, title, plan_steps)
    req_module = custom_module.strip() if isinstance(custom_module, str) and custom_module.strip() else None
    req_title = custom_title.strip() if isinstance(custom_title, str) and custom_title.strip() else None
    module = req_module or auto_module
    final_title = req_title or clean_title

    # 2. 规范化文件名与前缀
    prefix_map = {
        "房源搜索": "search",
        "业务表单": "form",
        "核心导航": "nav",
        "用户鉴权": "auth",
        "系统设置": "settings",
        "业务通用": "general"
    }
    prefix = prefix_map.get(module, "case")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    case_name = f"{prefix}_{ts}"

    # 3. 构造 Pytest 动作轨迹代码并固化落盘 (优先萃取真机真实执行的动作轨迹)
    action_trace = []
    blocks = session.get("timeline_blocks", [])
    step_blocks = [b for b in blocks if b.get("type") == "step_execution"]

    for sb in step_blocks:
        for act in sb.get("actions", []):
            atype = act.get("type", "")
            if atype == "ocr":
                continue
            elif atype == "tap":
                param = act.get("param", "")
                target_name = act.get("target") or "目标元素"
                m = re.search(r"\((\d+),\s*(\d+)\)", param)
                # 仅当 target 来自真实控件标签（而非 AI 动作描述）时才作为语义定位文字
                el_text = act.get("element_text")
                if el_text is None and act.get("target") != act.get("desc") and target_name not in ("目标位置", "坐标", "目标元素"):
                    el_text = target_name
                locator = {"by": "coordinates", "value": f"{m.group(1)},{m.group(2)}"} if m else {}
                if el_text:
                    locator["text"] = el_text
                if act.get("element_id"):
                    locator["res_id"] = act["element_id"]
                if locator:
                    action_trace.append({
                        "action": "tap",
                        "reason": f"点击【{target_name}】",
                        "locator": locator
                    })
            elif atype in ["fast_forward_guide", "skip_guide"]:
                action_trace.append({
                    "action": "fast_forward_guide",
                    "reason": "新用户引导页穿透"
                })
            elif atype == "swipe":
                action_trace.append({
                    "action": "swipe",
                    "reason": act.get("desc") or "滑动浏览列表",
                    "direction": "up"
                })
            elif atype == "type":
                action_trace.append({
                    "action": "type",
                    "reason": f"输入内容: {act.get('text', '')}",
                    "text": act.get("text", "")
                })

    # 未提取到任何真机动作：拒绝固化，避免生成只有等待与假断言的空壳脚本
    if not action_trace:
        return {"success": False, "message": "该会话未记录到可回放的真机动作，无法固化为用例"}

    # 终态校验：仅使用 Verifier 批准时真机界面上实际观察到的稳定文字
    anchors = [a for a in session.get("final_anchor_texts") or [] if isinstance(a, str) and a]
    for anchor in anchors:
        action_trace.append({
            "action": "assert_text",
            "reason": "终态界面锚点断言",
            "expected": anchor
        })
    missing_assertion = not anchors

    # 🌟 确定保存的目标 App 项目文件夹 (精准对齐待测 App，彻底杜绝全部堆入 demo_app)
    app_id = resolve_session_app_id(session)
    target_app_dir = settings.SOLIDIFIED_DIR / app_id
    target_app_dir.mkdir(parents=True, exist_ok=True)

    solid_file = Solidifier.solidify_test_case(
        case_name=case_name,
        goal=goal,
        action_history=action_trace,
        output_dir=target_app_dir
    )

    # 4. 更新持久化用例元数据至该 App 项目目录
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    metadata = load_cases_metadata(target_app_dir)
    case_id = f"CASE-{len(metadata)+1:02d}"
    meta_entry = {
        "id": case_id,
        "title": final_title,
        "module": module,
        "level": auto_level,
        "desc": f"针对【{goal[:45]}】的自动化回归测试用例，包含 {len(plan_steps)} 个校验步骤。",
        "precondition": "待测 App 启动就绪。",
        "pass_rate": "100%",
        "avg_duration": session.get("duration", "2.8s"),
        "session_id": session_id,
        "app_id": app_id,
        "app_package": session.get("app_package") or "",
        "steps": parse_steps_from_py(solid_file),
        "created_at": now_str,
        "timestamp": now_dt.timestamp(),
        "missing_assertion": missing_assertion
    }
    metadata[solid_file.name] = meta_entry
    save_cases_metadata(metadata, target_app_dir)

    # 同时根目录同步一份兼容
    try:
        root_meta = load_cases_metadata(settings.SOLIDIFIED_DIR)
        root_meta[solid_file.name] = meta_entry
        save_cases_metadata(root_meta, settings.SOLIDIFIED_DIR)
    except Exception:
        logger.debug("忽略异常 @ save_session_to_local_case", exc_info=True)

    # 5. 更新会话状态并持久化
    session["is_solidified"] = True
    session["solidified_filename"] = solid_file.name
    session["solidified_module"] = module
    session["solidified_case_id"] = case_id
    session["solidified_app_id"] = app_id
    task_mgr._save_session(session_id)

    app_display_name = KNOWN_APP_META.get(app_id, {}).get("name") or session.get("app_label") or app_id
    logger.info(f"💾 用户主动将测试会话 [{session_id}] 固化保存为本地用例: {solid_file.name} (项目目录: {app_id}, 归类: {module})")
    return {
        "success": True,
        "filename": solid_file.name,
        "app_id": app_id,
        "app_name": app_display_name,
        "module": module,
        "title": final_title,
        "level": auto_level,
        "case_id": case_id,
        "created_at": now_str,
        "missing_assertion": missing_assertion,
        "message": f"用例已成功保存至【{app_display_name}】专属用例工程库，自动归类至【{module}】"
    }


@router.post("/api/solidified_cases/batch_run")
async def batch_run_solidified_cases(payload: Dict[str, Any] = Body(default={})):
    """
    真实执行本地已固化测试用例（支持 app_id / 模块分类 / filenames 勾选子集）
    强制前置核验在线真机，逐条运行 pytest 并记录真实通过率与 HTML 报告
    """
    category = payload.get("category", "ALL")
    app_id = payload.get("app_id")
    selected_filenames = payload.get("filenames")
    device_id = payload.get("device_id")
    app_package = payload.get("app_package") or _resolve_app_package_for_dir(app_id)

    if app_id and str(app_id).strip():
        target_dir = safe_path(settings.SOLIDIFIED_DIR, str(app_id).strip())
        if not target_dir.exists():
            return {
                "success": False,
                "completed": False,
                "message": f"未找到工程 [{app_id}] 下的回归用例目录",
                "total": 0, "passed": 0, "failed": 0, "results": [],
            }
    else:
        target_dir = settings.SOLIDIFIED_DIR / "demo_app"
        if not target_dir.exists() or not list(target_dir.glob("*.py")):
            target_dir = settings.SOLIDIFIED_DIR

    metadata = load_cases_metadata(target_dir)
    cases = []
    selected_set = set(selected_filenames) if isinstance(selected_filenames, list) and selected_filenames else None

    for f in sorted(target_dir.glob("*.py")):
        if selected_set is not None and f.name not in selected_set:
            continue
        meta = metadata.get(f.name, {})
        mod = meta.get("module", "业务通用")
        if selected_set is None and category != "ALL" and category != mod:
            continue
        cases.append({
            "filename": f.name,
            "path": f,
            "title": meta.get("title", f.stem),
            "module": mod,
        })

    if not cases:
        return {
            "success": False,
            "completed": False,
            "message": f"未找到{'所选' if selected_set else f'分类【{category}】下'}的可用回归用例",
            "total": 0, "passed": 0, "failed": 0, "results": [],
        }

    # 真机在线硬核验：禁止无真机时返回虚假 PASS
    if not device_id:
        online_devs = await asyncio.to_thread(_list_online_android_devices)
        if not online_devs:
            return {
                "success": False,
                "completed": False,
                "message": "未检测到在线 Android 真机，请连接 USB 真机并开启 USB 调试后再执行批量回归",
                "total": len(cases), "passed": 0, "failed": 0, "results": [],
            }
        device_id = online_devs[0]

    start_time = time.time()
    results = []
    passed_count = 0
    failed_count = 0

    for c in cases:
        case_pkg = app_package or _resolve_app_package_for_dir(
            app_id or target_dir.name,
            case_dir=target_dir,
            filename=c["filename"],
        )
        run_res = await asyncio.to_thread(
            _execute_pytest_script,
            c["path"],
            target_dir,
            device_id=device_id,
            app_package=case_pkg,
        )
        if run_res["status"] == "PASS":
            passed_count += 1
        else:
            failed_count += 1
        results.append({
            "filename": c["filename"],
            "title": c["title"],
            "module": c["module"],
            "status": run_res["status"],
            "duration": run_res["duration"],
            "report_url": run_res["report_url"],
            "error_summary": run_res["error_summary"],
        })

    total_dur = round(time.time() - start_time, 2)
    return {
        "success": failed_count == 0,
        "completed": True,
        "app_id": target_dir.name,
        "device_id": device_id,
        "category": category,
        "total": len(cases),
        "passed": passed_count,
        "failed": failed_count,
        "duration": f"{total_dur}s",
        "pass_rate": f"{(passed_count / len(cases)) * 100:.1f}%",
        "results": results,
        "message": f"回归完成：{passed_count}/{len(cases)} 通过" if failed_count == 0 else f"回归完成：{passed_count} 通过，{failed_count} 失败",
    }


@router.post("/api/webhook/regression")
async def webhook_trigger_regression(payload: Dict[str, Any] = Body(default={})):
    """
    对外提供标准 CI/CD Webhook 触发端点
    支持 Jenkins / GitLab CI / GitHub Actions 等自动化持续集成流水线调用
    """
    category = payload.get("module") or payload.get("category") or "ALL"
    trigger_by = payload.get("trigger_by", "CI/CD Pipeline")
    logger.info(f"🚀 [CI/CD Webhook] 收到外部回归触发请求: 模块={category}, 来源={trigger_by}")
    
    res = await batch_run_solidified_cases({"category": category, "app_id": payload.get("app_id")})
    res["trigger_by"] = trigger_by
    res["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return res


@router.get("/api/solidified_cases/content")
@router.get("/api/solidified_cases/{filename}/content")
async def get_solidified_case_content(filename: str, app_id: Optional[str] = None):
    """读取指定自动化测试脚本的源码内容（兼容根目录与 app_id 子目录），供右侧工作台内嵌阅览"""
    target, _ = _resolve_solidified_script(filename, app_id)
    if target.exists() and target.is_file():
        return {"success": True, "filename": target.name, "app_id": target.parent.name, "content": target.read_text(encoding="utf-8")}
    return JSONResponse(status_code=404, content={"success": False, "message": "脚本不存在"})


def _norm_opt_str(val: Any) -> Optional[str]:
    """兼容 FastAPI Form(None) 与直接 Python 函数调用的可选字符串清洗"""
    return val.strip() if isinstance(val, str) and val.strip() else None


@router.post("/api/solidified_cases/delete")
async def delete_solidified_case(filename: str = Form(...), app_id: Optional[str] = Form(None)):
    """删除指定的本地固化测试脚本并同步清理 cases_metadata.json"""
    clean_app_id = _norm_opt_str(app_id)
    target, case_dir = _resolve_solidified_script(filename, clean_app_id)
    safe_name = target.name
    if target.exists() and target.is_file() and target.suffix == ".py":
        try:
            target.unlink()
            try:
                meta = load_cases_metadata(case_dir)
                if safe_name in meta:
                    meta.pop(safe_name, None)
                    save_cases_metadata(meta, case_dir)
            except Exception:
                logger.debug("清理删除用例元数据失败", exc_info=True)
            return {"success": True, "message": f"本地测试脚本 [{safe_name}] 已成功删除"}
        except Exception as e:
            return {"success": False, "message": f"删除失败: {e}"}
    return JSONResponse(status_code=404, content={"success": False, "message": "脚本不存在或无权删除"})


@router.post("/api/solidified_cases/save")
async def save_solidified_case(filename: str = Form(...), content: str = Form(...), app_id: Optional[str] = Form(None)):
    """保存或导入本地测试脚本"""
    safe_name = Path(filename).name
    if not safe_name.endswith(".py"):
        safe_name += ".py"
    clean_app_id = _norm_opt_str(app_id)
    base_dir = safe_path(settings.SOLIDIFIED_DIR, clean_app_id) if clean_app_id else settings.SOLIDIFIED_DIR
    base_dir.mkdir(parents=True, exist_ok=True)
    target = safe_path(base_dir, safe_name)
    try:
        target.write_text(content, encoding="utf-8")
        try:
            meta = load_cases_metadata(base_dir)
            if safe_name in meta and isinstance(meta[safe_name], dict):
                meta[safe_name]["steps"] = parse_steps_from_py(target)
                meta[safe_name]["missing_assertion"] = (
                    "assert " not in content and "robust_assert_text" not in content
                )
                save_cases_metadata(meta, base_dir)
        except Exception:
            logger.debug("同步源码解析步骤跳过 @ save_solidified_case", exc_info=True)
        return {"success": True, "filename": safe_name, "app_id": base_dir.name, "message": f"脚本 [{safe_name}] 已成功保存到本地脚本库"}
    except Exception as e:
        return {"success": False, "message": f"保存脚本失败: {e}"}


@router.post("/api/run_pytest")
def run_pytest(
    filename: str = Form(...),
    app_id: Optional[str] = Form(None),
    device_id: Optional[str] = Form(None),
    app_package: Optional[str] = Form(None),
):
    """以原生 Pytest 模式独立执行已固化的本地测试脚本（兼容子目录并自动绑定设备与包名）"""
    clean_app_id = _norm_opt_str(app_id)
    clean_dev_id = _norm_opt_str(device_id)
    clean_pkg = _norm_opt_str(app_package)

    script_path, case_dir = _resolve_solidified_script(filename, clean_app_id)
    if script_path.suffix != ".py" or not script_path.is_file():
        return {"success": False, "status": "FAIL", "message": "脚本不存在"}

    if not clean_dev_id:
        online_devs = _list_online_android_devices()
        if not online_devs:
            return {
                "success": False,
                "status": "FAIL",
                "message": "未检测到在线 Android 真机，请连接 USB 真机并开启 USB 调试后重试",
            }
        clean_dev_id = online_devs[0]

    resolved_pkg = clean_pkg or _resolve_app_package_for_dir(
        clean_app_id or case_dir.name,
        case_dir=script_path.parent,
        filename=script_path.name,
    )
    return _execute_pytest_script(
        script_path=script_path,
        case_dir=case_dir,
        device_id=clean_dev_id,
        app_package=resolved_pkg,
    )


def _record_local_run_result(case_item: Dict[str, Any], case_snapshot: Dict[str, Any]):
    """将 V2 实时回放引擎单条用例结果持久化至 cases_metadata.json 与报告索引"""
    case_dir = Path(case_item["case_dir"])
    filename = case_item["filename"]
    status = case_snapshot.get("status") or "FAIL"
    duration = case_snapshot.get("duration") or "0.00s"
    ran_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    err_summary = case_snapshot.get("error_summary") or ""
    shot_url = case_snapshot.get("failure_screenshot") or ""

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    ts_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:18]
    meta_data = {
        "title": f"【本地回归】{filename}",
        "goal": case_item.get("title") or filename,
        "mode": "本地回归 V2",
        "status": status,
        "pass_rate": "100%" if status == "PASS" else "0%",
        "duration": duration,
        "created_at": ran_at,
    }
    try:
        (REPORTS_DIR / f"pytest_report_{ts_str}.json").write_text(
            json.dumps(meta_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        logger.debug("写入本地回归报告索引跳过 @ _record_local_run_result", exc_info=True)

    try:
        cases_meta = load_cases_metadata(case_dir)
        entry = cases_meta.get(filename, {})
        entry["avg_duration"] = duration
        if status in ("PASS", "FAIL"):
            entry["pass_rate"] = "100%" if status == "PASS" else "0%"
        entry["last_run"] = {
            "status": status,
            "duration": duration,
            "report_url": case_snapshot.get("report_url") or "",
            "ran_at": ran_at,
            "error_summary": err_summary,
            "failure_screenshot": shot_url,
            "steps": case_snapshot.get("steps") or [],
        }
        cases_meta[filename] = entry
        save_cases_metadata(cases_meta, case_dir)
    except Exception:
        logger.debug("回写 V2 用例运行元数据跳过 @ _record_local_run_result", exc_info=True)


@router.get("/api/local_replay/case_detail")
async def get_local_replay_case_detail(filename: str, app_id: Optional[str] = None):
    """获取单条本地用例的结构化步骤、源码与最近运行结果"""
    clean_app_id = _norm_opt_str(app_id)
    script_path, case_dir = _resolve_solidified_script(filename, clean_app_id)
    if not script_path.exists() or not script_path.is_file():
        return JSONResponse(status_code=404, content={"success": False, "message": "脚本不存在"})

    metadata = load_cases_metadata(case_dir)
    meta = dict(metadata.get(script_path.name) or {})
    code = script_path.read_text(encoding="utf-8")

    # 始终以脚本 AST 解析为准保持源码与步骤一致；仅当 AST 不可解析时兜底读 metadata["steps"]
    ast_steps = parse_steps_from_py(script_path)
    steps = ast_steps if ast_steps else (meta.get("steps") if isinstance(meta.get("steps"), list) else [])

    resolved_pkg = _resolve_app_package_for_dir(
        clean_app_id or case_dir.name,
        case_dir=case_dir,
        filename=script_path.name,
    )
    missing_assert = not any(s.get("type") == "assert_text" for s in steps) and (
        "assert " not in code and "robust_assert_text" not in code
    )

    return {
        "success": True,
        "filename": script_path.name,
        "app_id": case_dir.name,
        "app_package": resolved_pkg,
        "title": meta.get("title") or script_path.stem,
        "module": meta.get("module") or "业务通用",
        "level": meta.get("level") or "P1",
        "desc": meta.get("desc") or f"针对 {script_path.stem} 的本地回归测试用例",
        "precondition": meta.get("precondition") or "待测 App 启动就绪。",
        "steps": steps,
        "code": code,
        "last_run": meta.get("last_run"),
        "missing_assertion": missing_assert,
    }


@router.post("/api/local_replay/case_steps")
async def save_local_replay_case_steps(payload: Dict[str, Any] = Body(...)):
    """保存可视化步骤清单并同步重写对应的固化 .py 脚本（保持原文件名不变）"""
    filename = str(payload.get("filename") or "").strip()
    clean_app_id = _norm_opt_str(payload.get("app_id"))
    steps = payload.get("steps")
    if not filename:
        return JSONResponse(status_code=400, content={"success": False, "message": "缺少 filename"})
    if not isinstance(steps, list):
        return JSONResponse(status_code=400, content={"success": False, "message": "steps 必须为数组"})

    script_path, case_dir = _resolve_solidified_script(filename, clean_app_id)
    if not script_path.exists() or not script_path.is_file():
        return JSONResponse(status_code=404, content={"success": False, "message": f"脚本不存在: {filename}"})

    metadata = load_cases_metadata(case_dir)
    entry = dict(metadata.get(script_path.name) or {})
    if payload.get("title") is not None:
        entry["title"] = str(payload["title"]).strip() or script_path.stem
    if payload.get("module") is not None:
        entry["module"] = str(payload["module"]).strip() or "业务通用"
    if payload.get("desc") is not None:
        entry["desc"] = str(payload["desc"]).strip()
    if payload.get("precondition") is not None:
        entry["precondition"] = str(payload["precondition"]).strip()

    action_history = steps_to_action_history(steps)
    goal_text = entry.get("desc") or entry.get("title") or script_path.stem
    gen_file = Solidifier.solidify_test_case(
        case_name=script_path.stem,
        goal=goal_text,
        action_history=action_history,
        output_dir=case_dir,
    )
    new_code = gen_file.read_text(encoding="utf-8")
    if gen_file.resolve() != script_path.resolve():
        script_path.write_text(new_code, encoding="utf-8")
        try:
            gen_file.unlink()
        except Exception:
            logger.debug("清理临时生成文件跳过 @ save_local_replay_case_steps", exc_info=True)

    synced_steps = parse_steps_from_py(script_path)
    missing_assert = not any(s.get("type") == "assert_text" for s in synced_steps)
    entry["steps"] = synced_steps
    entry["missing_assertion"] = missing_assert
    metadata[script_path.name] = entry
    save_cases_metadata(metadata, case_dir)

    return {
        "success": True,
        "filename": script_path.name,
        "app_id": case_dir.name,
        "steps": synced_steps,
        "code": script_path.read_text(encoding="utf-8"),
        "missing_assertion": missing_assert,
        "message": "步骤与自动化脚本已同步保存",
    }


@router.post("/api/local_replay/start")
async def start_local_replay_run(payload: Dict[str, Any] = Body(default={})):
    """异步启动本地回归 V2 任务，立即返回 run_id 供前端轮询实时进度"""
    clean_app_id = _norm_opt_str(payload.get("app_id"))
    launch_mode = "current" if str(payload.get("launch_mode") or "restart").lower() == "current" else "restart"
    req_filenames = payload.get("filenames")

    if clean_app_id:
        target_dir = safe_path(settings.SOLIDIFIED_DIR, clean_app_id)
        if not target_dir.exists():
            return {"success": False, "message": f"未找到工程 [{clean_app_id}] 的本地用例目录"}
    else:
        target_dir = settings.SOLIDIFIED_DIR / "demo_app"
        if not target_dir.exists() or not list(target_dir.glob("*.py")):
            target_dir = settings.SOLIDIFIED_DIR

    metadata = load_cases_metadata(target_dir)
    case_items: List[Dict[str, Any]] = []

    if isinstance(req_filenames, list) and req_filenames:
        for fn in req_filenames:
            script_path, case_dir = _resolve_solidified_script(str(fn), clean_app_id)
            if script_path.exists() and script_path.is_file() and script_path.suffix == ".py":
                c_meta = load_cases_metadata(case_dir).get(script_path.name, {})
                c_pkg = _norm_opt_str(payload.get("app_package")) or _resolve_app_package_for_dir(
                    clean_app_id or case_dir.name,
                    case_dir=case_dir,
                    filename=script_path.name,
                )
                case_items.append({
                    "filename": script_path.name,
                    "path": script_path,
                    "case_dir": case_dir,
                    "title": c_meta.get("title") or script_path.stem,
                    "app_package": c_pkg,
                    "steps": parse_steps_from_py(script_path),
                })
    else:
        for f in sorted(target_dir.glob("*.py")):
            c_meta = metadata.get(f.name, {})
            c_pkg = _norm_opt_str(payload.get("app_package")) or _resolve_app_package_for_dir(
                clean_app_id or target_dir.name,
                case_dir=target_dir,
                filename=f.name,
            )
            case_items.append({
                "filename": f.name,
                "path": f,
                "case_dir": target_dir,
                "title": c_meta.get("title") or f.stem,
                "app_package": c_pkg,
                "steps": parse_steps_from_py(f),
            })

    if not case_items:
        return {"success": False, "message": "未找到可执行的目标脚本"}

    device_id = _norm_opt_str(payload.get("device_id"))
    if device_id in ("auto", "default", "mock-device", "local-simulator"):
        device_id = None
    if not device_id:
        online_devs = await asyncio.to_thread(_list_online_android_devices)
        if not online_devs:
            return {
                "success": False,
                "message": "未检测到在线 Android 真机，请连接 USB 真机并开启 USB 调试后重试",
            }
        device_id = online_devs[0]

    top_pkg = _norm_opt_str(payload.get("app_package")) or case_items[0].get("app_package") or ""
    return local_replay_runner.start_run(
        app_id=target_dir.name,
        case_items=case_items,
        device_id=device_id,
        app_package=top_pkg,
        launch_mode=launch_mode,
        on_case_finished=_record_local_run_result,
        pytest_fallback_executor=lambda p, d, dev, pkg: _execute_pytest_script(
            p, d, device_id=dev, app_package=pkg
        ),
    )


@router.get("/api/local_replay/runs/{run_id}")
async def get_local_replay_run_status(run_id: str):
    """查询指定本地回归任务的实时执行进度"""
    state = local_replay_runner.get_run(run_id)
    if not state:
        return JSONResponse(status_code=404, content={"success": False, "message": f"未找到回归任务: {run_id}"})
    return {"success": True, "state": state}


@router.post("/api/local_replay/runs/{run_id}/stop")
async def stop_local_replay_run(run_id: str):
    """中止正在运行中的本地回归任务"""
    res = local_replay_runner.stop_run(run_id)
    if not res.get("success"):
        return JSONResponse(status_code=404, content=res)
    return res
