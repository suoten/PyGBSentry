import pytest

from app.api.v1.endpoints.sip_trace_ws import _tenant_scoped_recent_traces


def test_recent_sip_traces_only_include_explicit_matching_tenant():
    traces = [
        {"call_id": "tenant-a-1", "tenant_id": "tenant-a"},
        {"call_id": "tenant-b-1", "tenant_id": "tenant-b"},
        {"call_id": "legacy-unscoped"},
        {"call_id": "empty-tenant", "tenant_id": ""},
        "malformed",
    ]

    assert _tenant_scoped_recent_traces(traces, "tenant-a") == [
        {"call_id": "tenant-a-1", "tenant_id": "tenant-a"}
    ]
    assert _tenant_scoped_recent_traces(traces, "tenant-b") == [
        {"call_id": "tenant-b-1", "tenant_id": "tenant-b"}
    ]


@pytest.mark.parametrize("tenant_id", ["", None, "default"])
def test_recent_sip_traces_fail_closed_for_missing_tenant_metadata(tenant_id):
    traces = [{"call_id": "legacy-unscoped"}, {"call_id": "tenant-a", "tenant_id": "tenant-a"}]

    assert _tenant_scoped_recent_traces(traces, tenant_id) == []


def test_recent_sip_traces_reject_non_collection_input():
    assert _tenant_scoped_recent_traces(None, "tenant-a") == []
    assert _tenant_scoped_recent_traces({"tenant_id": "tenant-a"}, "tenant-a") == []
