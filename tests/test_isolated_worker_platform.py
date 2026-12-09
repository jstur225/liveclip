"""The isolated worker must not enter Python's optional Windows WMI probe."""
import sys
from types import ModuleType, SimpleNamespace

import pytest

from pipeline import isolated_worker as worker


def fake_platform(**attributes):
    # Preserve these exact functions: the fix must leave stdlib OS detection
    # responsible for its real result instead of substituting return values.
    return SimpleNamespace(system=lambda: "stdlib-system-result",
                           uname=lambda: ("stdlib-uname-result",), **attributes)


def test_windows_disables_optional_wmi_without_replacing_os_detection(monkeypatch):
    provider = object()
    platform = fake_platform(_wmi=provider)
    system, uname = platform.system, platform.uname
    monkeypatch.setattr(worker, "platform", platform)
    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform="win32"))

    worker._disable_windows_wmi_probe()

    assert platform._wmi is None
    assert platform.system is system and platform.uname is uname
    assert platform.system() == "stdlib-system-result"
    assert platform.uname() == ("stdlib-uname-result",)


@pytest.mark.parametrize("os_name", ["linux", "darwin"])
def test_non_windows_keeps_existing_wmi_provider(monkeypatch, os_name):
    provider = object()
    platform = fake_platform(_wmi=provider)
    monkeypatch.setattr(worker, "platform", platform)
    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform=os_name))

    worker._disable_windows_wmi_probe()

    assert platform._wmi is provider


def test_old_windows_python_does_not_acquire_private_wmi_attribute(monkeypatch):
    platform = fake_platform()
    monkeypatch.setattr(worker, "platform", platform)
    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform="win32"))

    worker._disable_windows_wmi_probe()

    assert not hasattr(platform, "_wmi")


def test_existing_disabled_wmi_is_safe_to_prepare_again(monkeypatch):
    platform = fake_platform(_wmi=None)
    monkeypatch.setattr(worker, "platform", platform)
    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform="win32"))

    worker._disable_windows_wmi_probe()
    worker._disable_windows_wmi_probe()

    assert platform._wmi is None


def test_wmi_is_disabled_before_hermes_environment_loading(monkeypatch):
    class EnvironmentLoaderReached(Exception):
        pass

    platform = fake_platform(_wmi=object())
    monkeypatch.setattr(worker, "platform", platform)
    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform="win32", path=[]))
    package = ModuleType("hermes_cli")
    package.__path__ = []
    loader = ModuleType("hermes_cli.env_loader")

    def load_environment():
        assert platform._wmi is None, "Hermes imports would still enter WMI"
        raise EnvironmentLoaderReached

    loader.load_hermes_dotenv = load_environment
    monkeypatch.setitem(sys.modules, "hermes_cli", package)
    monkeypatch.setitem(sys.modules, "hermes_cli.env_loader", loader)

    # Stop at the first Hermes boundary: no real Hermes import, configuration,
    # provider resolution, model construction or network request can occur.
    with pytest.raises(EnvironmentLoaderReached):
        worker.execute({"hermesRepo": "unused-test-repo"})
