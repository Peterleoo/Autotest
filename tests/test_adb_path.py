# -*- coding: utf-8 -*-
"""ADB_PATH 显式指定 adb：本机 SDK 损坏时可指向其他可用的 adb，全项目统一使用同一个"""
from core import app_manager
from core.app_manager import AppManager, resolve_adb
from core.device_watchdog import DeviceWatchdog


def test_adb_path_env_takes_priority(tmp_path, monkeypatch):
    fake = tmp_path / "adb.exe"
    fake.write_bytes(b"")
    monkeypatch.setenv("ADB_PATH", str(fake))
    assert resolve_adb() == str(fake)
    assert AppManager().adb_bin == str(fake)


def test_missing_adb_path_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("ADB_PATH", str(tmp_path / "missing" / "adb.exe"))
    monkeypatch.setattr(app_manager.shutil, "which", lambda name: "C:/sdk/adb.exe" if name == "adb" else None)
    assert resolve_adb() == "C:/sdk/adb.exe"


def test_watchdog_uses_same_resolver(tmp_path, monkeypatch):
    fake = tmp_path / "adb.exe"
    fake.write_bytes(b"")
    monkeypatch.setenv("ADB_PATH", str(fake))
    wd = DeviceWatchdog.__new__(DeviceWatchdog)
    assert wd._resolve_adb() == str(fake)
