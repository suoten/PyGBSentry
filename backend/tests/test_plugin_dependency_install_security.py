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
