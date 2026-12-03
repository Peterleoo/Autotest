# -*- coding: utf-8 -*-
import asyncio
import json

from fastapi.responses import JSONResponse

from web.routers import apps as apps_router
from web.routers import cases as cases_router
from web.routers import devices as devices_router
from web.routers import system as system_router


def _unwrap_response(res):
    if isinstance(res, JSONResponse):
        return json.loads(res.body.decode("utf-8"))
    return res


def test_system_preflight_contract():
    """验证前置全景巡检接口契约规范"""
    data = _unwrap_response(asyncio.run(system_router.system_preflight()))
    assert data["success"] is True
    assert "ready" in data
    assert "missing" in data
    assert "checks" in data

    checks = data["checks"]
    assert "ai" in checks
    assert "app" in checks
    assert "device" in checks

    # 验证三大节点结构
    assert "ready" in checks["ai"]
    assert "provider" in checks["ai"]
    assert "ready" in checks["app"]
    assert "ready" in checks["device"]


def test_apps_endpoint():
    """验证待测应用列表接口"""
    data = _unwrap_response(asyncio.run(apps_router.get_apps()))
    assert "apps" in data
    assert isinstance(data["apps"], list)


def test_devices_endpoint(monkeypatch):
    """验证设备感知接口与默认隐藏演示 iOS 节点契约"""
    monkeypatch.delenv("AUTOTEST_ENABLE_IOS_DEMO", raising=False)
    data = _unwrap_response(asyncio.run(devices_router.get_devices(force=True)))
    assert "android_devices" in data
    assert isinstance(data["android_devices"], list)
    assert "ios_node" in data
    assert data["ios_node"] is None


def test_solidified_cases_endpoint():
    """验证固化测试资产看板列表接口"""
    data = _unwrap_response(asyncio.run(cases_router.get_solidified_cases()))
    assert "cases" in data
    assert isinstance(data["cases"], list)
    assert len(data["cases"]) > 0
