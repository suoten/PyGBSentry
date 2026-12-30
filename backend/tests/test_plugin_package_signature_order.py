from __future__ import annotations

from unittest.mock import Mock

import pytest
from fastapi import HTTPException

import app.api.v1.endpoints.plugins.plugins_common as plugins_common


@pytest.mark.asyncio
async def test_invalid_package_signature_is_rejected_before_zip_extraction(tmp_path, monkeypatch):
    package = tmp_path / "unsigned-or-tampered.zip"
    package.write_bytes(b"not opened because signature validation must fail first")

    monkeypatch.setattr(plugins_common.settings, "APP_ENV", "dev")
    monkeypatch.setattr(plugins_common.settings, "PLUGIN_PACKAGE_SIGNATURE_REQUIRED", True)
    monkeypatch.setattr(plugins_common.settings, "PLUGIN_PACKAGE_INTEGRITY_REQUIRED_IN_PROD", False)
    monkeypatch.setattr(plugins_common.settings, "PLUGIN_PACKAGE_ED25519_PUBLIC_KEY", "test-public-key")
    monkeypatch.setattr(plugins_common.settings, "LICENSE_ED25519_PUBLIC_KEY", None)
    monkeypatch.setattr(plugins_common, "_sha256_hex_of_file", lambda _path: "a" * 64)
    monkeypatch.setattr(plugins_common, "verify_ed25519_signature", lambda *_args: False)
    zip_open = Mock(side_effect=AssertionError("ZIP must not be opened before signature verification"))
    monkeypatch.setattr(plugins_common.zipfile, "ZipFile", zip_open)

    with pytest.raises(HTTPException) as exc:
        await plugins_common._install_plugin_from_zip(
            str(package),
            "default",
            expected_package_sha256="a" * 64,
            expected_package_signature="invalid-signature",
        )

    assert exc.value.status_code == 400
    assert "signature mismatch" in str(exc.value.detail)
    zip_open.assert_not_called()
