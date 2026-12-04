# -*- coding: utf-8 -*-
"""本地回归 V2 引擎：AST 双向步骤解析 + 异步可中断真机步骤重放器"""
import ast
import copy
import json
import logging
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.report_generator import REPORTS_DIR

logger = logging.getLogger("LocalReplayRunner")

BASE_WIDTH = 1080
BASE_HEIGHT = 2160


def _ast_literal(node: Optional[ast.AST], default: Any = None) -> Any:
    """安全提取 AST 常量值"""
    if node is None:
        return default
    try:
        return ast.literal_eval(node)
    except Exception:
        return default


def _call_kwargs(call: ast.Call, positional_names: List[str]) -> Dict[str, Any]:
    """同时支持位置参数与关键字参数提取函数调用实参"""
    result: Dict[str, Any] = {}
    for idx, arg in enumerate(call.args):
        if idx < len(positional_names):
            result[positional_names[idx]] = _ast_literal(arg)
    for kw in call.keywords:
        if kw.arg:
            result[kw.arg] = _ast_literal(kw.value)
    return result


def _extract_step_comment(lines: List[str], lineno: int) -> Tuple[bool, str]:
    """检查目标行上方紧邻注释，返回 (是否显式步骤注释, 清洗后的注释文本)"""
    idx = lineno - 2
    if 0 <= idx < len(lines):
        raw = lines[idx].strip()
        if raw.startswith("#"):
            clean = raw.lstrip("#").strip()
            m = re.match(r"^步骤\s*\d+\s*[:：]\s*(.+)$", clean)
            if m:
                return True, m.group(1).strip()
            return False, clean
    return False, ""


def _func_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        owner = _func_name(node.value)
        return f"{owner}.{node.attr}" if owner else node.attr
    return ""


def _step_label_fallback(step: Dict[str, Any]) -> str:
    stype = step.get("type")
    if stype == "tap":
        target = step.get("text") or step.get("res_id") or step.get("desc")
        if target:
            return f"点击【{target}】"
        if step.get("rel_x") is not None and step.get("rel_y") is not None:
            return f"点击坐标 ({step['rel_x']}, {step['rel_y']})"
        return "点击目标元素"
    if stype == "type":
        return f"输入内容: {step.get('input_text', '')}"
    if stype == "swipe":
        return f"向 {step.get('direction', 'up')} 滑动 ({step.get('repeat', 1)} 次)"
    if stype == "back":
        return "按返回键"
    if stype == "wait":
        return f"等待 {step.get('seconds', 1)} 秒"
    if stype == "assert_text":
        return f"断言画面包含「{step.get('expected', '')}」"
    if stype == "fast_forward_guide":
        return "跳过引导页"
    return "执行步骤"


def parse_steps_from_py(script_path: Path) -> List[Dict[str, Any]]:
    """使用 AST 安全解析固化脚本为结构化可视化步骤清单（不执行任何代码）"""
    if not script_path.exists() or not script_path.is_file():
        return []
    try:
        src = script_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(script_path))
    except Exception:
        logger.debug(f"AST 解析脚本跳过 ({script_path})", exc_info=True)
        return []

    lines = src.splitlines()
    body_nodes: List[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            body_nodes.extend(node.body)
    if not body_nodes:
        return []

    steps: List[Dict[str, Any]] = []
    for stmt in body_nodes:
        step: Optional[Dict[str, Any]] = None
        is_step_comment, comment_text = _extract_step_comment(lines, getattr(stmt, "lineno", 0))

        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            fname = _func_name(call.func)
            if fname == "robust_click":
                kw = _call_kwargs(call, ["driver", "text", "res_id", "desc", "rel_x", "rel_y"])
                step = {
                    "type": "tap",
                    "text": kw.get("text") or "",
                    "res_id": kw.get("res_id") or "",
                    "desc": kw.get("desc") or "",
                    "rel_x": kw.get("rel_x"),
                    "rel_y": kw.get("rel_y"),
                }
            elif fname == "robust_type":
                kw = _call_kwargs(call, ["driver", "text", "res_id", "desc", "rel_x", "rel_y", "input_text"])
                step = {
                    "type": "type",
                    "text": kw.get("text") or "",
                    "res_id": kw.get("res_id") or "",
                    "desc": kw.get("desc") or "",
                    "rel_x": kw.get("rel_x"),
                    "rel_y": kw.get("rel_y"),
                    "input_text": kw.get("input_text") or "",
                }
            elif fname == "robust_swipe":
                kw = _call_kwargs(call, ["driver", "direction", "repeat"])
                step = {
                    "type": "swipe",
                    "direction": str(kw.get("direction") or "up").lower(),
                    "repeat": int(kw.get("repeat") or 1),
                }
            elif fname == "driver.back":
                step = {"type": "back"}
            elif fname == "robust_assert_text":
                kw = _call_kwargs(call, ["driver", "expected"])
                step = {"type": "assert_text", "expected": str(kw.get("expected") or "")}
            elif fname == "time.sleep":
                if not is_step_comment:
                    continue
                kw = _call_kwargs(call, ["seconds"])
                secs = kw.get("seconds")
                if secs is not None:
                    step = {"type": "wait", "seconds": float(secs)}

        elif isinstance(stmt, ast.Assert):
            test_node = stmt.test
            if (
                isinstance(test_node, ast.Compare)
                and len(test_node.ops) == 1
                and isinstance(test_node.ops[0], ast.In)
                and len(test_node.comparators) == 1
                and _func_name(test_node.comparators[0]) == "driver.page_source"
            ):
                expected = _ast_literal(test_node.left, "")
                step = {"type": "assert_text", "expected": str(expected or "")}

        if step is not None:
            step["id"] = f"step_{len(steps) + 1}"
            step["label"] = comment_text or _step_label_fallback(step)
            steps.append(step)

    return steps


def steps_to_action_history(steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """将可视化编辑后的步骤列表转换为 Solidifier 可固化的 action_history"""
    history: List[Dict[str, Any]] = []
    for raw in steps or []:
        if not isinstance(raw, dict):
            continue
        stype = str(raw.get("type") or "").strip().lower()
        label = str(raw.get("label") or _step_label_fallback(raw)).strip()
        rel_x = raw.get("rel_x")
        rel_y = raw.get("rel_y")
        center = None
        if rel_x is not None and rel_y is not None and str(rel_x) != "" and str(rel_y) != "":
            try:
                center = [int(float(rel_x) * BASE_WIDTH), int(float(rel_y) * BASE_HEIGHT)]
            except (TypeError, ValueError):
                center = None

        if stype == "tap":
            loc: Dict[str, Any] = {}
            if raw.get("text"):
                loc["text"] = str(raw["text"])
            if raw.get("res_id"):
                loc["res_id"] = str(raw["res_id"])
            if raw.get("desc"):
                loc["desc"] = str(raw["desc"])
            history.append({
                "action": "tap",
                "reason": label,
                "locator": loc,
                "center": center,
                "screen_size": {"width": BASE_WIDTH, "height": BASE_HEIGHT},
            })
        elif stype == "type":
            loc = {}
            if raw.get("text"):
                loc["text"] = str(raw["text"])
            if raw.get("res_id"):
                loc["res_id"] = str(raw["res_id"])
            if raw.get("desc"):
                loc["desc"] = str(raw["desc"])
            history.append({
                "action": "type",
                "reason": label,
                "text": str(raw.get("input_text") or ""),
                "locator": loc,
                "center": center,
                "screen_size": {"width": BASE_WIDTH, "height": BASE_HEIGHT},
            })
        elif stype == "swipe":
            history.append({
                "action": "swipe",
                "reason": label,
                "direction": str(raw.get("direction") or "up").lower(),
                "repeat": max(1, int(raw.get("repeat") or 1)),
            })
        elif stype == "back":
            history.append({"action": "press_key", "key": "back", "reason": label})
        elif stype == "wait":
            try:
                secs = max(0.2, float(raw.get("seconds") or 1.0))
            except (TypeError, ValueError):
                secs = 1.0
            history.append({"action": "wait", "seconds": secs, "reason": label})
        elif stype == "fast_forward_guide":
            history.append({"action": "fast_forward_guide", "reason": label})
        elif stype == "assert_text":
            history.append({
                "action": "assert_text",
                "reason": label,
                "expected": str(raw.get("expected") or ""),
            })
    return history


def _find_bounds_in_xml(
    xml_text: str,
    text: str = "",
    res_id: str = "",
    desc: str = "",
) -> Optional[Tuple[int, int]]:
    """从 UI 树 XML 中查找匹配元素中心点"""
    if not xml_text or "<hierarchy" not in xml_text:
        return None
    try:
        root = ET.fromstring(xml_text.encode("utf-8"))
        for node in root.iter():
            attrib = node.attrib
            t = attrib.get("text", "")
            r = attrib.get("resource-id", "")
            d = attrib.get("content-desc", "")
            matched = (
                (text and (t == text or text in t))
                or (res_id and (r == res_id or res_id in r))
                or (desc and (d == desc or desc in d))
            )
            if not matched:
                continue
            bounds = attrib.get("bounds", "")
            pts = re.findall(r"\[(\d+),(\d+)\]", bounds)
            if len(pts) == 2:
                x1, y1 = map(int, pts[0])
                x2, y2 = map(int, pts[1])
                return (x1 + x2) // 2, (y1 + y2) // 2
    except Exception:
        logger.debug("解析 UI 树节点坐标异常", exc_info=True)
    return None


class LocalReplayRunner:
    """异步可中断本地回归执行引擎：逐步反馈进度、失败现场截屏、双模定位与断言"""

    def __init__(self):
        self._lock = threading.Lock()
        self._runs: Dict[str, Dict[str, Any]] = {}
        self._stop_events: Dict[str, threading.Event] = {}
        self._latest_run_id: Optional[str] = None

    def _active_run_id_unlocked(self) -> Optional[str]:
        for rid, run in self._runs.items():
            if run.get("status") in ("RUNNING", "STOPPING"):
                return rid
        return None

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            run = self._runs.get(run_id)
            return copy.deepcopy(run) if run else None

    def get_latest_run(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self._latest_run_id or self._latest_run_id not in self._runs:
                return None
            return copy.deepcopy(self._runs[self._latest_run_id])

    def stop_run(self, run_id: str) -> Dict[str, Any]:
        with self._lock:
            run = self._runs.get(run_id)
            ev = self._stop_events.get(run_id)
            if not run:
                return {"success": False, "message": f"未找到回放任务: {run_id}"}
            if ev:
                ev.set()
            if run["status"] == "RUNNING":
                run["status"] = "STOPPING"
            return {"success": True, "run_id": run_id, "status": run["status"], "message": "已下发停止指令，正在中止回放..."}

    def start_run(
        self,
        app_id: str,
        case_items: List[Dict[str, Any]],
        device_id: str,
        app_package: str = "",
        launch_mode: str = "restart",
        on_case_finished: Optional[Callable[[Dict[str, Any], Dict[str, Any]], None]] = None,
        pytest_fallback_executor: Optional[Callable[[Path, Path, str, str], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if not case_items:
            return {"success": False, "message": "没有可执行的本地回归用例"}

        with self._lock:
            active_id = self._active_run_id_unlocked()
            if active_id:
                return {
                    "success": False,
                    "message": "已有回放任务正在执行，请先停止或等待当前任务结束",
                    "active_run_id": active_id,
                }

            run_id = f"run_{datetime.now().strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}"
            norm_mode = "current" if str(launch_mode).lower() == "current" else "restart"
            launch_label = "接管当前页面" if norm_mode == "current" else "重启应用至首页"

            cases_state: List[Dict[str, Any]] = []
            for idx, item in enumerate(case_items):
                parsed = list(item.get("steps") or [])
                if not parsed and item.get("path"):
                    parsed = parse_steps_from_py(Path(item["path"]))

                fallback_pytest = (len(parsed) == 0)
                exec_steps: List[Dict[str, Any]] = []
                if fallback_pytest:
                    exec_steps.append({
                        "id": "step_0",
                        "type": "pytest",
                        "label": "执行自定义 Pytest 脚本",
                        "status": "PENDING",
                        "duration": "",
                        "detail": "",
                        "screenshot": "",
                    })
                else:
                    exec_steps.append({
                        "id": "step_0",
                        "type": "launch",
                        "label": launch_label,
                        "status": "PENDING",
                        "duration": "",
                        "detail": "",
                        "screenshot": "",
                    })
                    for s in parsed:
                        s_copy = dict(s)
                        s_copy.update({"status": "PENDING", "duration": "", "detail": "", "screenshot": ""})
                        exec_steps.append(s_copy)

                cases_state.append({
                    "index": idx,
                    "filename": item["filename"],
                    "title": item.get("title") or item["filename"],
                    "app_package": item.get("app_package") or app_package or "",
                    "fallback_pytest": fallback_pytest,
                    "status": "PENDING",
                    "duration": "",
                    "error_summary": "",
                    "failure_screenshot": "",
                    "report_url": "",
                    "steps": exec_steps,
                })

            run_state: Dict[str, Any] = {
                "run_id": run_id,
                "app_id": app_id,
                "device_id": device_id,
                "app_package": app_package,
                "launch_mode": norm_mode,
                "status": "RUNNING",
                "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "finished_at": "",
                "duration": "",
                "total": len(cases_state),
                "completed": 0,
                "passed": 0,
                "failed": 0,
                "current_case_index": 0,
                "current_step_index": 0,
                "last_touch": None,
                "error_summary": "",
                "cases": cases_state,
            }
            stop_ev = threading.Event()
            self._runs[run_id] = run_state
            self._stop_events[run_id] = stop_ev
            self._latest_run_id = run_id
            snapshot = copy.deepcopy(run_state)

        th = threading.Thread(
            target=self._worker,
            args=(run_id, case_items, device_id, norm_mode, stop_ev, on_case_finished, pytest_fallback_executor),
            daemon=True,
        )
        th.start()
        return {"success": True, "run_id": run_id, "state": snapshot}

    def _update_step(self, run_id: str, c_idx: int, s_idx: int, **fields: Any):
        with self._lock:
            run = self._runs.get(run_id)
            if not run:
                return
            run["current_case_index"] = c_idx
            run["current_step_index"] = s_idx
            run["cases"][c_idx]["steps"][s_idx].update(fields)

    def _emit_touch(self, run_id: str, rx: float, ry: float, label: str):
        with self._lock:
            run = self._runs.get(run_id)
            if not run:
                return
            prev_seq = (run.get("last_touch") or {}).get("seq", 0)
            run["last_touch"] = {
                "x": round(max(0.02, min(0.98, float(rx))), 4),
                "y": round(max(0.02, min(0.98, float(ry))), 4),
                "label": label,
                "seq": prev_seq + 1,
            }

    def _sleep_interruptible(self, stop_ev: threading.Event, seconds: float) -> bool:
        """可即时中断的等待，被停止返回 True"""
        deadline = time.time() + max(0.0, float(seconds))
        while time.time() < deadline:
            if stop_ev.is_set():
                return True
            time.sleep(min(0.2, max(0.01, deadline - time.time())))
        return stop_ev.is_set()

    def _save_fail_screenshot(self, driver: Any, run_id: str, c_idx: int, s_idx: int) -> str:
        if driver is None:
            return ""
        try:
            png = driver.get_screenshot_as_png()
            if not png:
                return ""
            shots_dir = REPORTS_DIR / "replay_shots"
            shots_dir.mkdir(parents=True, exist_ok=True)
            fname = f"fail_{run_id}_{c_idx}_{s_idx}.png"
            (shots_dir / fname).write_bytes(png)
            return f"/reports/replay_shots/{fname}"
        except Exception:
            logger.debug("保存回放失败截图跳过 @ _save_fail_screenshot", exc_info=True)
            return ""

    def _locate_and_tap(self, driver: Any, step: Dict[str, Any], win_w: int, win_h: int) -> Tuple[float, float, str]:
        text = str(step.get("text") or "").strip()
        res_id = str(step.get("res_id") or "").strip()
        desc = str(step.get("desc") or "").strip()
        rel_x = step.get("rel_x")
        rel_y = step.get("rel_y")

        # 1. 优先 3s 快速 UI 树定位
        if text or res_id or desc:
            xml_text = driver.get_page_source(timeout=3)
            coords = _find_bounds_in_xml(xml_text, text=text, res_id=res_id, desc=desc)
            if coords:
                cx, cy = coords
                driver.tap([(cx, cy)])
                return cx / max(1, win_w), cy / max(1, win_h), "UI树语义命中"

        # 2. 0 Token OCR 视觉找字兜底
        if text and hasattr(driver, "find_text_by_ocr"):
            ocr_pos = driver.find_text_by_ocr(text)
            if ocr_pos:
                cx, cy = ocr_pos
                driver.tap([(cx, cy)])
                return cx / max(1, win_w), cy / max(1, win_h), "OCR 视觉定位"

        # 3. 相对百分比坐标兜底
        if rel_x is not None and rel_y is not None:
            rx, ry = float(rel_x), float(rel_y)
            tx, ty = int(win_w * rx), int(win_h * ry)
            driver.tap([(tx, ty)])
            return rx, ry, "相对比例坐标点击"

        raise RuntimeError(f"无法定位目标控件 (text={text or '-'}, id={res_id or '-'})")

    def _run_structured_step(
        self,
        run_id: str,
        driver: Any,
        step: Dict[str, Any],
        case_pkg: str,
        launch_mode: str,
        stop_ev: threading.Event,
        win_w: int,
        win_h: int,
    ) -> str:
        stype = step.get("type")
        if stype == "launch":
            if not case_pkg:
                return "未绑定包名，保留当前屏幕继续"
            force = (launch_mode == "restart")
            driver.launch_app(case_pkg, force_restart=force)
            return f"已{'冷重启拉起' if force else '就地接管'} {case_pkg}"

        if stype == "tap":
            rx, ry, way = self._locate_and_tap(driver, step, win_w, win_h)
            self._emit_touch(run_id, rx, ry, step.get("label") or "点击")
            self._sleep_interruptible(stop_ev, 0.7)
            return way

        if stype == "type":
            rx, ry, way = self._locate_and_tap(driver, step, win_w, win_h)
            self._emit_touch(run_id, rx, ry, step.get("label") or "聚焦输入")
            if self._sleep_interruptible(stop_ev, 0.3):
                return "已中止"
            inp = str(step.get("input_text") or "")
            if inp:
                driver.execute_adb(["shell", "input", "text", inp])
            self._sleep_interruptible(stop_ev, 0.5)
            return f"{way}并输入"

        if stype == "swipe":
            direction = str(step.get("direction") or "up").lower()
            repeat = max(1, int(step.get("repeat") or 1))
            for _ in range(repeat):
                if stop_ev.is_set():
                    break
                if direction == "up":
                    driver.swipe(win_w // 2, int(win_h * 0.75), win_w // 2, int(win_h * 0.25), 450)
                    self._emit_touch(run_id, 0.5, 0.45, "向上滑动")
                elif direction == "down":
                    driver.swipe(win_w // 2, int(win_h * 0.25), win_w // 2, int(win_h * 0.75), 450)
                    self._emit_touch(run_id, 0.5, 0.55, "向下滑动")
                elif direction == "left":
                    driver.swipe(int(win_w * 0.88), win_h // 2, int(win_w * 0.12), win_h // 2, 350)
                    self._emit_touch(run_id, 0.35, 0.5, "向左滑动")
                elif direction == "right":
                    driver.swipe(int(win_w * 0.12), win_h // 2, int(win_w * 0.88), win_h // 2, 350)
                    self._emit_touch(run_id, 0.65, 0.5, "向右滑动")
            self._sleep_interruptible(stop_ev, 0.6)
            return f"滑动 {direction} x{repeat}"

        if stype == "fast_forward_guide":
            for _ in range(3):
                if stop_ev.is_set():
                    return "已中止"
                driver.swipe(int(win_w * 0.88), win_h // 2, int(win_w * 0.12), win_h // 2, 350)
            self._locate_and_tap(driver, {"text": "立即体验", "rel_x": 0.5, "rel_y": 0.75}, win_w, win_h)
            self._emit_touch(run_id, 0.5, 0.75, "立即体验")
            self._sleep_interruptible(stop_ev, 0.8)
            return "引导页穿透"

        if stype == "back":
            driver.back()
            self._sleep_interruptible(stop_ev, 0.6)
            return "返回上一页"

        if stype == "wait":
            secs = float(step.get("seconds") or 1.0)
            self._sleep_interruptible(stop_ev, secs)
            return f"等待 {secs:.1f}s"

        if stype == "assert_text":
            expected = str(step.get("expected") or "")
            ok, source, msg = driver.assert_text_visible(expected, ui_timeout=3)
            if not ok:
                raise AssertionError(msg)
            return f"命中「{expected}」({source})"

        raise RuntimeError(f"不支持的步骤类型: {stype}")

    def _worker(
        self,
        run_id: str,
        case_items: List[Dict[str, Any]],
        device_id: str,
        launch_mode: str,
        stop_ev: threading.Event,
        on_case_finished: Optional[Callable[[Dict[str, Any], Dict[str, Any]], None]],
        pytest_fallback_executor: Optional[Callable[[Path, Path, str, str], Dict[str, Any]]],
    ):
        run_start = time.time()
        driver = None
        win_w, win_h = BASE_WIDTH, BASE_HEIGHT
        needs_native_driver = any(
            not (self.get_run(run_id) or {}).get("cases", [])[i].get("fallback_pytest")
            for i in range(len(case_items))
        )
        driver_init_err = ""
        if needs_native_driver:
            try:
                from core.native_adb_driver import NativeADBDriver
                driver = NativeADBDriver(device_id=device_id)
                size = driver.get_window_size()
                win_w = int(size.get("width") or BASE_WIDTH)
                win_h = int(size.get("height") or BASE_HEIGHT)
            except Exception as exc:
                driver_init_err = f"真机连接异常: {exc}"
                logger.error(f"初始化回放真机驱动失败: {exc}", exc_info=True)

        try:
            for c_idx, item in enumerate(case_items):
                if stop_ev.is_set():
                    with self._lock:
                        run = self._runs[run_id]
                        for rem in range(c_idx, len(case_items)):
                            run["cases"][rem]["status"] = "SKIPPED"
                            for st in run["cases"][rem]["steps"]:
                                if st["status"] == "PENDING":
                                    st["status"] = "SKIPPED"
                    break

                case_start = time.time()
                with self._lock:
                    c_state = self._runs[run_id]["cases"][c_idx]
                    c_state["status"] = "RUNNING"
                    self._runs[run_id]["current_case_index"] = c_idx
                    is_fallback = c_state["fallback_pytest"]
                    steps_snapshot = copy.deepcopy(c_state["steps"])
                    case_pkg = c_state["app_package"]

                if is_fallback:
                    self._update_step(run_id, c_idx, 0, status="RUNNING")
                    if pytest_fallback_executor and item.get("path"):
                        res = pytest_fallback_executor(
                            Path(item["path"]),
                            Path(item.get("case_dir") or Path(item["path"]).parent),
                            device_id,
                            case_pkg,
                        )
                        c_status = "STOPPED" if stop_ev.is_set() else ("PASS" if res.get("status") == "PASS" else "FAIL")
                        self._update_step(
                            run_id, c_idx, 0,
                            status=c_status,
                            duration=res.get("duration") or "",
                            detail=res.get("error_summary") or res.get("message") or "",
                        )
                        c_err = res.get("error_summary") or ""
                        c_rep = res.get("report_url") or ""
                    else:
                        c_status = "FAIL"
                        c_err = "缺少自定义脚本执行器"
                        c_rep = ""
                        self._update_step(run_id, c_idx, 0, status="FAIL", detail=c_err)
                    c_shot = ""
                elif driver_init_err or driver is None:
                    c_status = "FAIL"
                    c_err = driver_init_err or "真机驱动未就绪"
                    c_shot = ""
                    c_rep = ""
                    self._update_step(run_id, c_idx, 0, status="FAIL", detail=c_err)
                    with self._lock:
                        for st in self._runs[run_id]["cases"][c_idx]["steps"][1:]:
                            st["status"] = "SKIPPED"
                else:
                    c_status = "PASS"
                    c_err = ""
                    c_shot = ""
                    c_rep = ""
                    for s_idx, step in enumerate(steps_snapshot):
                        if stop_ev.is_set():
                            c_status = "STOPPED"
                            with self._lock:
                                for rem_st in self._runs[run_id]["cases"][c_idx]["steps"][s_idx:]:
                                    rem_st["status"] = "SKIPPED"
                            break

                        st_start = time.time()
                        self._update_step(run_id, c_idx, s_idx, status="RUNNING")
                        try:
                            detail = self._run_structured_step(
                                run_id, driver, step, case_pkg, launch_mode, stop_ev, win_w, win_h
                            )
                            st_dur = f"{time.time() - st_start:.2f}s"
                            if stop_ev.is_set():
                                self._update_step(run_id, c_idx, s_idx, status="STOPPED", duration=st_dur, detail="已中止")
                                c_status = "STOPPED"
                                with self._lock:
                                    for rem_st in self._runs[run_id]["cases"][c_idx]["steps"][s_idx + 1:]:
                                        rem_st["status"] = "SKIPPED"
                                break
                            self._update_step(run_id, c_idx, s_idx, status="PASS", duration=st_dur, detail=detail)
                        except Exception as exc:
                            st_dur = f"{time.time() - st_start:.2f}s"
                            c_status = "FAIL"
                            c_err = str(exc) or exc.__class__.__name__
                            c_shot = self._save_fail_screenshot(driver, run_id, c_idx, s_idx)
                            self._update_step(
                                run_id, c_idx, s_idx,
                                status="FAIL",
                                duration=st_dur,
                                detail=c_err,
                                screenshot=c_shot,
                            )
                            with self._lock:
                                for rem_st in self._runs[run_id]["cases"][c_idx]["steps"][s_idx + 1:]:
                                    rem_st["status"] = "SKIPPED"
                            break

                c_dur = f"{time.time() - case_start:.2f}s"
                with self._lock:
                    run = self._runs[run_id]
                    c_state = run["cases"][c_idx]
                    c_state["status"] = c_status
                    c_state["duration"] = c_dur
                    c_state["error_summary"] = c_err
                    c_state["failure_screenshot"] = c_shot
                    if c_rep:
                        c_state["report_url"] = c_rep
                    run["completed"] += 1
                    if c_status == "PASS":
                        run["passed"] += 1
                    elif c_status == "FAIL":
                        run["failed"] += 1
                    case_snapshot = copy.deepcopy(c_state)

                if on_case_finished and not is_fallback:
                    try:
                        on_case_finished(item, case_snapshot)
                    except Exception:
                        logger.debug("回调更新用例运行元数据跳过 @ _worker", exc_info=True)
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    logger.debug("关闭真机驱动跳过 @ _worker", exc_info=True)

            total_dur = f"{time.time() - run_start:.2f}s"
            with self._lock:
                run = self._runs.get(run_id)
                if run:
                    if stop_ev.is_set():
                        run["status"] = "STOPPED"
                    elif run["failed"] > 0:
                        run["status"] = "FAIL"
                    else:
                        run["status"] = "PASS"
                    run["duration"] = total_dur
                    run["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    first_fail = next((c for c in run["cases"] if c.get("status") == "FAIL"), None)
                    if first_fail and first_fail.get("error_summary"):
                        run["error_summary"] = first_fail["error_summary"]


local_replay_runner = LocalReplayRunner()
