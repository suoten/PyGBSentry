from app.api.v1.endpoints.vod import _vod_mp4_stream_id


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
