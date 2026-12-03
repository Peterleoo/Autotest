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
