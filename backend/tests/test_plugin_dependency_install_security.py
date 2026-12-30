import os
import pytest
from fastapi import HTTPException

from app.api.v1.endpoints.plugins import plugins_common
from app.core.config import settings


@pytest.mark.parametrize(
    "requirement",
    [
        "requests==2.32.3",
        "Pillow==10.4.0",
        "my-plugin[extra_one,extra-two]==1.2.3",
    ],
)
def test_plugin_dependency_requires_accept_exact_pins(requirement):
    assert plugins_common._validate_plugin_pip_requirement(requirement) == requirement


@pytest.mark.parametrize(
    "requirement",
    [
        "",
        "requests",
        "requests>=2.0",
        "requests~=2.0",
        "requests @ https://example.invalid/requests.whl",
        "https://example.invalid/requests.whl",
        "--index-url=https://attacker.invalid/simple",
        "requests==2.0; python_version>='3.10'",
        "requests==2.0\\n--extra-index-url=https://attacker.invalid/simple",
    ],
)
def test_plugin_dependency_rejects_unpinned_or_injected_requirements(requirement):
    with pytest.raises(HTTPException) as exc:
        plugins_common._validate_plugin_pip_requirement(requirement)
    assert exc.value.status_code == 400


@pytest.mark.parametrize(
    "index_url",
    [
        "http://pypi.org/simple",
        "file:///tmp/packages",
        "https://user:password@example.com/simple",
        "https://example.com/simple?extra-index-url=https://attacker.invalid",
        "https://example.com/simple#fragment",
        "",
    ],
)
def test_plugin_dependency_index_rejects_untrusted_url_forms(monkeypatch, index_url):
    monkeypatch.setattr(settings, "PLUGIN_PIP_INDEX_URL", index_url)
    with pytest.raises(HTTPException) as exc:
        plugins_common._plugin_pip_index_url()
    assert exc.value.status_code == 500


def test_plugin_dependency_index_accepts_operator_configured_https_url(monkeypatch):
    monkeypatch.setattr(settings, "PLUGIN_PIP_INDEX_URL", "https://packages.example.com/simple/")
    assert plugins_common._plugin_pip_index_url() == "https://packages.example.com/simple"


@pytest.mark.asyncio
async def test_plugin_dependency_install_uses_isolated_wheel_only_pip(monkeypatch, tmp_path):
    captured = {}

    class CompletedProcess:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def fake_create_subprocess_exec(*args, **kwargs):
        captured["args"] = args
        captured["env"] = kwargs["env"]
        return CompletedProcess()

    monkeypatch.setattr(plugins_common.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(settings, "PLUGIN_PIP_INDEX_URL", "https://packages.example.com/simple")
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "https://attacker.invalid/simple")
    monkeypatch.setenv("PIP_INDEX_URL", "https://attacker.invalid/simple")
    monkeypatch.setenv("PYTHONPATH", "/tmp/attacker")

    await plugins_common._pip_install_into_vendor(
        str(tmp_path / "vendor"),
        "requests==2.32.3",
        timeout_seconds=10,
    )

    args = captured["args"]
    assert "--isolated" in args
    assert "--index-url" in args
    assert args[args.index("--index-url") + 1] == "https://packages.example.com/simple"
    assert "--only-binary=:all:" in args
    assert args[-1] == "requests==2.32.3"
    assert captured["env"]["PIP_CONFIG_FILE"] == os.devnull
    assert "PIP_EXTRA_INDEX_URL" not in captured["env"]
    assert "PIP_INDEX_URL" not in captured["env"]
    assert "PYTHONPATH" not in captured["env"]
