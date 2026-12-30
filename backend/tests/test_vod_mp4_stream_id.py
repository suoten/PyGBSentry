from types import SimpleNamespace

from app.api.v1.endpoints.vod import _vod_mp4_node_connection, _vod_mp4_stream_id


def test_mp4_stream_ids_use_the_complete_channel_id():
    # UUIDv7 IDs created close together can share their timestamp prefix.
    first_id = "019b7a2c123400001111111111111111"
    second_id = "019b7a2c123400002222222222222222"

    assert first_id[:8] == second_id[:8]
    assert _vod_mp4_stream_id(first_id) == f"mp4_{first_id}"
    assert _vod_mp4_stream_id(second_id) == f"mp4_{second_id}"
    assert _vod_mp4_stream_id(first_id) != _vod_mp4_stream_id(second_id)


def test_mp4_stream_id_is_consistent_for_lifecycle_operations():
    channel_id = "019b7a2c123400001111111111111111"

    assert _vod_mp4_stream_id(channel_id) == _vod_mp4_stream_id(channel_id)


def test_mp4_node_connection_uses_model_ip_and_decrypted_secret(monkeypatch):
    from app.api.v1.endpoints import vod

    monkeypatch.setattr(vod.settings, "STREAM_PUBLIC_HOST", "")
    monkeypatch.setattr(vod.settings, "STREAM_PUBLIC_HTTP_PORT", 0)
    node = SimpleNamespace(
        ip="10.0.0.12",
        http_port=8080,
        secret="encrypted-database-value",
        decrypted_secret="plain-zlm-secret",
        stream_ip="203.0.113.12",
        public_ip="203.0.113.13",
    )

    assert _vod_mp4_node_connection(node) == (
        "10.0.0.12",
        8080,
        "plain-zlm-secret",
        "203.0.113.12",
        8080,
    )


def test_mp4_node_connection_uses_global_settings_without_database_node(monkeypatch):
    from app.api.v1.endpoints import vod

    monkeypatch.setattr(vod.settings, "MEDIA_SERVER_HOST", "127.0.0.9")
    monkeypatch.setattr(vod.settings, "MEDIA_SERVER_HTTP_PORT", 8899)
    monkeypatch.setattr(vod.settings, "MEDIA_SERVER_SECRET", "global-secret")
    monkeypatch.setattr(vod.settings, "STREAM_PUBLIC_HOST", "media.example.test")
    monkeypatch.setattr(vod.settings, "STREAM_PUBLIC_HTTP_PORT", 9443)

    assert _vod_mp4_node_connection(None) == (
        "127.0.0.9",
        8899,
        "global-secret",
        "media.example.test",
        9443,
    )
