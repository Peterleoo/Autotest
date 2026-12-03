# -*- coding: utf-8 -*-
"""本地回归（Local Regression）全链路单元测试：子目录寻址、空目录隔离、真实 pytest 批量执行与防假通过"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from config.settings import settings
from core.driver_factory import DriverFactory
from web.routers import apps as apps_router
from web.routers import cases as cases_router


@pytest.fixture
def solid_workspace(tmp_path, monkeypatch):
    solid_dir = tmp_path / "solidified"
    apps_dir = tmp_path / "apps"
    reports_dir = tmp_path / "reports"
    solid_dir.mkdir()
    apps_dir.mkdir()
    reports_dir.mkdir()

    # 根目录放置一条全局脚本，验证显式 app_id 时绝不串台
    (solid_dir / "test_root_only.py").write_text("assert True\n", encoding="utf-8")

    # 创建非空子工程 app_a 与空子工程 empty_app
    app_a = solid_dir / "app_a"
    app_a.mkdir()
    (app_a / "test_login_ok.py").write_text("def test_a():\n    assert 1 == 1\n", encoding="utf-8")
    (app_a / "test_no_assert.py").write_text("def test_b():\n    x = 1 + 1\n", encoding="utf-8")
    cases_router.save_cases_metadata(
        {
            "test_login_ok.py": {"id": "C1", "title": "登录成功校验", "module": "用户鉴权", "level": "P0"},
            "test_no_assert.py": {"id": "C2", "title": "搜索动作", "module": "房源搜索", "level": "P1"},
        },
        app_a,
    )

    empty_app = solid_dir / "empty_app"
    empty_app.mkdir()

    monkeypatch.setattr(settings, "SOLIDIFIED_DIR", solid_dir)
    monkeypatch.setattr(settings, "APPS_DIR", apps_dir)
    monkeypatch.setattr(cases_router, "REPORTS_DIR", reports_dir)
    return solid_dir


def test_resolve_subdirectory_content_and_delete(solid_workspace):
    # 按 app_id 与无 app_id 均能准确解析子目录脚本
    res = asyncio.run(cases_router.get_solidified_case_content("test_login_ok.py", app_id="app_a"))
    assert res["success"] is True
    assert "assert 1 == 1" in res["content"]

    res_auto = asyncio.run(cases_router.get_solidified_case_content("test_login_ok.py"))
    assert res_auto["success"] is True and res_auto["app_id"] == "app_a"

    # 删除子目录脚本同时清理 cases_metadata.json
    del_res = asyncio.run(cases_router.delete_solidified_case("test_no_assert.py", app_id="app_a"))
    assert del_res["success"] is True
    assert not (solid_workspace / "app_a" / "test_no_assert.py").exists()
    meta_after = cases_router.load_cases_metadata(solid_workspace / "app_a")
    assert "test_no_assert.py" not in meta_after

    # 路径穿越必须抛 400
    with pytest.raises(HTTPException) as exc:
        cases_router._resolve_solidified_script("../secret.py", app_id="app_a")
    assert exc.value.status_code == 400


def test_get_solidified_cases_isolates_empty_app_and_reports_modules(solid_workspace):
    # 空工程不能串台根目录 test_root_only.py
    empty_res = asyncio.run(cases_router.get_solidified_cases(app_id="empty_app"))
    assert empty_res["cases"] == []
    assert empty_res["modules"] == []

    app_a_res = asyncio.run(cases_router.get_solidified_cases(app_id="app_a"))
    assert len(app_a_res["cases"]) == 2
    assert set(app_a_res["modules"]) == {"用户鉴权", "房源搜索"}
    by_name = {c["filename"]: c for c in app_a_res["cases"]}
    assert by_name["test_login_ok.py"]["missing_assertion"] is False
    assert by_name["test_no_assert.py"]["missing_assertion"] is True


def test_batch_run_blocks_when_no_device_and_runs_real_pytest(solid_workspace, monkeypatch):
    # 1. 无在线真机时坚决不返回虚假 PASS
    monkeypatch.setattr(cases_router, "_list_online_android_devices", lambda: [])
    blocked = asyncio.run(cases_router.batch_run_solidified_cases({"app_id": "app_a"}))
    assert blocked["success"] is False
    assert blocked["completed"] is False
    assert "真机" in blocked["message"]

    # 2. 有真机时真实执行勾选子集，透传设备与包名，并写回 last_run 元数据
    monkeypatch.setattr(cases_router, "_list_online_android_devices", lambda: ["dev_usb_01"])
    captured_cmds = []

    def fake_run(cmd, capture_output=True, text=True, cwd=None, env=None, timeout=120):
        captured_cmds.append((cmd, env))
        if "test_no_assert.py" in cmd[3]:
            return SimpleNamespace(returncode=1, stdout="FAILED test_b\nAssertionError: 缺断言", stderr="")
        return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

    monkeypatch.setattr(cases_router.subprocess, "run", fake_run)
    res = asyncio.run(
        cases_router.batch_run_solidified_cases(
            {
                "app_id": "app_a",
                "filenames": ["test_login_ok.py", "test_no_assert.py"],
                "app_package": "com.example.test",
            }
        )
    )
    assert res["completed"] is True
    assert res["success"] is False
    assert res["total"] == 2 and res["passed"] == 1 and res["failed"] == 1
    assert len(captured_cmds) == 2
    assert captured_cmds[0][1]["ANDROID_DEVICE_ID"] == "dev_usb_01"
    assert captured_cmds[0][1]["ANDROID_APP_PACKAGE"] == "com.example.test"

    meta_after = json.loads((solid_workspace / "app_a" / "cases_metadata.json").read_text(encoding="utf-8"))
    assert meta_after["test_login_ok.py"]["last_run"]["status"] == "PASS"
    assert meta_after["test_no_assert.py"]["last_run"]["status"] == "FAIL"


def test_run_pytest_single_subdirectory_script(solid_workspace, monkeypatch):
    monkeypatch.setattr(cases_router, "_list_online_android_devices", lambda: ["dev_single_99"])
    captured = {}

    def fake_run(cmd, capture_output=True, text=True, cwd=None, env=None, timeout=120):
        captured["cmd"] = cmd
        captured["env"] = env
        return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

    monkeypatch.setattr(cases_router.subprocess, "run", fake_run)
    res = cases_router.run_pytest(filename="test_login_ok.py", app_id="app_a")
    assert res["success"] is True
    assert res["status"] == "PASS"
    assert "app_a" in captured["cmd"][3]
    assert captured["env"]["ANDROID_DEVICE_ID"] == "dev_single_99"


def test_driver_factory_reads_device_and_package_from_env(monkeypatch):
    monkeypatch.setenv("ANDROID_DEVICE_ID", "env_dev_77")
    monkeypatch.setenv("ANDROID_APP_PACKAGE", "com.env.pkg")

    created = {}

    class FakeADB:
        def __init__(self, device_id=None):
            created["device_id"] = device_id
            self.device_id = device_id

        def launch_app(self, pkg, act=None):
            created["pkg"] = pkg

    import core.native_adb_driver as nad
    monkeypatch.setattr(nad, "NativeADBDriver", FakeADB)
    drv = DriverFactory.create_driver(platform="android")
    assert drv.device_id == "env_dev_77"
    assert created == {"device_id": "env_dev_77", "pkg": "com.env.pkg"}


def test_app_projects_distinguishes_duplicate_names_and_sorts(solid_workspace, monkeypatch):
    monkeypatch.setattr(apps_router, "KNOWN_APP_META", {
        "empty_app": {"name": "象盒找房", "package": "com.xh", "version": "真机已安装"},
        "app_a": {"name": "象盒找房", "package": "com.xh", "version": "4.9.13"},
    })
    res = asyncio.run(apps_router.get_app_projects())
    projs = res["projects"]
    # 有用例的 app_a 排在 0 例的 empty_app 前面，且均带版本区分后缀
    assert projs[0]["id"] == "app_a"
    assert "4.9.13" in projs[0]["display_label"]
    assert projs[1]["display_label"] != projs[0]["display_label"]


def test_native_adb_driver_explicit_device_id_still_wakes_device(monkeypatch):
    import core.native_adb_driver as nad
    from core import device_knowledge_manager as dkm_mod

    monkeypatch.setattr(
        nad.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="List of devices attached\nexplicit_dev_01\tdevice\n", stderr=""),
    )
    called = {"probe": None, "awake": False}
    monkeypatch.setattr(dkm_mod.device_knowledge_mgr, "probe_input_permission", lambda dev: (called.update({"probe": dev}) or True, None))
    monkeypatch.setattr(nad.NativeADBDriver, "ensure_device_awake", lambda self: called.__setitem__("awake", True))

    drv = nad.NativeADBDriver(device_id="explicit_dev_01")
    assert drv.device_id == "explicit_dev_01"
    assert called["probe"] == "explicit_dev_01"
    assert called["awake"] is True


def test_resolve_app_package_from_metadata_and_session(solid_workspace, tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    monkeypatch.setattr(cases_router, "SESSIONS_STORE_DIR", sessions_dir)

    case_dir = solid_workspace / "custom_proj"
    case_dir.mkdir()
    (case_dir / "test_by_meta.py").write_text("assert True\n", encoding="utf-8")
    (case_dir / "test_by_sess.py").write_text("assert True\n", encoding="utf-8")
    (sessions_dir / "sess_demo_1.json").write_text(
        json.dumps({"app_package": "com.from.session"}, ensure_ascii=False),
        encoding="utf-8",
    )
    cases_router.save_cases_metadata(
        {
            "test_by_meta.py": {"app_package": "com.from.meta"},
            "test_by_sess.py": {"session_id": "sess_demo_1"},
        },
        case_dir,
    )

    assert cases_router._resolve_app_package_for_dir("custom_proj", case_dir=case_dir, filename="test_by_meta.py") == "com.from.meta"
    assert cases_router._resolve_app_package_for_dir("custom_proj", case_dir=case_dir, filename="test_by_sess.py") == "com.from.session"


def test_replay_deliverable_reuses_execute_pytest_and_returns_compat_fields(solid_workspace, tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    monkeypatch.setattr(cases_router, "SESSIONS_STORE_DIR", sessions_dir)
    monkeypatch.setattr(cases_router, "resolve_target_device_id", lambda preferred=None: "dev_replay_01")

    app_sub = solid_workspace / "replay_app"
    app_sub.mkdir()
    (app_sub / "test_replay_target.py").write_text("def test_r():\n    assert True\n", encoding="utf-8")
    cases_router.save_cases_metadata(
        {"test_replay_target.py": {"app_package": "com.replay.target"}},
        app_sub,
    )

    captured = {}

    def fake_run(cmd, capture_output=True, text=True, cwd=None, env=None, timeout=120):
        captured["cmd"] = cmd
        captured["env"] = env
        return SimpleNamespace(returncode=0, stdout="1 passed in 0.50s", stderr="")

    monkeypatch.setattr(cases_router.subprocess, "run", fake_run)
    resp = cases_router.replay_deliverable({"safeRef": "test_replay_target.py", "device_id": "auto"})
    body = json.loads(resp.body.decode("utf-8"))

    assert body["success"] is True
    assert body["passed"] is True
    assert body["returncode"] == 0
    assert body["device_id"] == "dev_replay_01"
    assert body["app_package"] == "com.replay.target"
    assert body["app_id"] == "replay_app"
    assert body["report_url"].startswith("/reports/pytest_report_")
    assert captured["env"]["ANDROID_DEVICE_ID"] == "dev_replay_01"
    assert captured["env"]["ANDROID_APP_PACKAGE"] == "com.replay.target"


def test_save_session_to_local_case_persists_app_package(solid_workspace, tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    monkeypatch.setattr(cases_router, "SESSIONS_STORE_DIR", sessions_dir)

    sess_id = "sess_persist_pkg"
    session_obj = {
        "session_id": sess_id,
        "app_id": "xianghe_app_pkg",
        "app_package": "com.apicloud.persist",
        "app_label": "象盒找房",
        "goal": "首页搜索房源详情",
        "title": "搜索详情",
        "plan_steps": [{"title": "搜索", "desc": "输入关键词"}],
        "timeline_blocks": [
            {
                "type": "step_execution",
                "actions": [{"type": "tap", "target": "搜索", "param": "tap(100, 200)"}],
            }
        ],
        "final_anchor_texts": ["总价"],
    }
    monkeypatch.setattr(cases_router.task_mgr, "sessions", {sess_id: session_obj})
    monkeypatch.setattr(cases_router.task_mgr, "_save_session", lambda sid: None)

    res = asyncio.run(cases_router.save_session_to_local_case(sess_id))
    assert res["success"] is True
    fn = res["filename"]
    meta = cases_router.load_cases_metadata(solid_workspace / "xianghe_app_pkg")
    assert meta[fn]["app_package"] == "com.apicloud.persist"
    assert meta[fn]["app_id"] == "xianghe_app_pkg"
