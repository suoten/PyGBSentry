#!/usr/bin/env python3
"""Smoke test script for PyGBSentry.

Verifies that key API endpoints respond correctly after server startup.
Designed to be run against a live server instance (local, Docker, or CI).

Usage:
    python scripts/smoke_test.py [--host localhost] [--port 8000] [--timeout 10]

Exit codes:
    0 — All smoke tests passed
    1 — One or more smoke tests failed
    2 — Could not connect to server
"""
import argparse
import sys
import time
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError


# Endpoints to test: (method, path, expected_status, description)
SMOKE_ENDPOINTS = [
    ("GET", "/api/v1/health/", 200, "Health check root"),
    ("GET", "/api/v1/health/liveness", 200, "Liveness probe"),
    ("GET", "/api/v1/health/readiness", 200, "Readiness probe"),
    ("GET", "/api/v1/ops/db-check", 200, "Database connectivity check"),
    ("GET", "/api/v1/health/overview", 200, "Health overview (may require auth)"),
    ("GET", "/api/v1/metrics/devices-overview", 200, "Device metrics overview"),
    ("GET", "/api/v1/network/summary", 200, "Network summary"),
    ("GET", "/docs", 200, "OpenAPI docs (if enabled)"),
]


def wait_for_server(base_url: str, timeout: int) -> bool:
    """Wait for the server to become reachable within a monotonic deadline."""
    deadline = time.monotonic() + max(0, timeout)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False

        try:
            # Liveness must remain independent from optional dependencies such as ZLMediaKit.
            # Never let one stalled probe outlive the remaining startup budget.
            req = Request(f"{base_url}/api/v1/health/liveness", method="GET")
            with urlopen(req, timeout=min(3.0, remaining)) as resp:
                if resp.status == 200:
                    return True
        except (URLError, ConnectionError, OSError):
            pass

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(1.0, remaining))


def test_endpoint(base_url: str, method: str, path: str, expected_status: int, description: str, request_timeout: int) -> bool:
    """Test a single endpoint and return True if it passes."""
    url = f"{base_url}{path}"
    started = time.monotonic()
    print(f"  [RUN ] {method} {path} ({description})", flush=True)
    try:
        req = Request(url, method=method)
        with urlopen(req, timeout=request_timeout) as resp:
            status = resp.status
            if status == expected_status:
                print(f"  [PASS] {method} {path} → {status} ({description}, {time.monotonic() - started:.2f}s)", flush=True)
                return True
            # Health/readiness probes may correctly report degraded (503) in CI
            # when the optional embedded media server is intentionally disabled.
            if status == 503 and path in ("/api/v1/health/", "/api/v1/health/readiness"):
                print(f"  [PASS] {method} {path} → 503 ({description}, service reachable but degraded, {time.monotonic() - started:.2f}s)", flush=True)
                return True
            # Accept 401/403 as "endpoint exists but requires auth"
            if status in (401, 403) and expected_status == 200:
                print(f"  [PASS] {method} {path} → {status} ({description}, auth required, {time.monotonic() - started:.2f}s)", flush=True)
                return True
            print(f"  [FAIL] {method} {path} → {status}, expected {expected_status} ({description}, {time.monotonic() - started:.2f}s)", flush=True)
            return False
    except HTTPError as e:
        if e.code == 503 and path in ("/api/v1/health/", "/api/v1/health/readiness"):
            print(f"  [PASS] {method} {path} → 503 ({description}, service reachable but degraded, {time.monotonic() - started:.2f}s)", flush=True)
            return True
        if e.code in (401, 403) and expected_status == 200:
            print(f"  [PASS] {method} {path} → {e.code} ({description}, auth required, {time.monotonic() - started:.2f}s)", flush=True)
            return True
        if e.code == expected_status:
            print(f"  [PASS] {method} {path} → {e.code} ({description}, {time.monotonic() - started:.2f}s)", flush=True)
            return True
        print(f"  [FAIL] {method} {path} → {e.code}, expected {expected_status} ({description}, {time.monotonic() - started:.2f}s)", flush=True)
        return False
    except URLError as e:
        print(f"  [FAIL] {method} {path} → Connection error: {e} ({description}, {time.monotonic() - started:.2f}s)", flush=True)
        return False
    except Exception as e:
        print(f"  [FAIL] {method} {path} → Unexpected error: {e} ({description}, {time.monotonic() - started:.2f}s)", flush=True)
        return False


def main():
    parser = argparse.ArgumentParser(description="PyGBSentry Smoke Test")
    parser.add_argument("--host", default="localhost", help="Server host (default: localhost)")
    parser.add_argument("--port", type=int, default=8000, help="Server port (default: 8000)")
    parser.add_argument("--timeout", type=int, default=30, help="Max wait time for server (default: 30s)")
    parser.add_argument("--request-timeout", type=int, default=10, help="Timeout for each endpoint request (default: 10s)")
    parser.add_argument("--base-url", default=None, help="Full base URL (overrides host/port)")
    args = parser.parse_args()

    base_url = args.base_url or f"http://{args.host}:{args.port}"

    print("PyGBSentry Smoke Test")
    print(f"Target: {base_url}")
    print(f"Startup timeout: {args.timeout}s")
    print(f"Per-request timeout: {args.request_timeout}s")
    print()

    # Wait for server to be ready
    print("Waiting for server to become reachable...")
    if not wait_for_server(base_url, args.timeout):
        print(f"[FAIL] Server at {base_url} did not become reachable within {args.timeout}s")
        sys.exit(2)

    print("Server is reachable. Running smoke tests...")
    print()

    passed = 0
    failed = 0
    for method, path, expected, desc in SMOKE_ENDPOINTS:
        if test_endpoint(base_url, method, path, expected, desc, args.request_timeout):
            passed += 1
        else:
            failed += 1

    print()
    print(f"Results: {passed} passed, {failed} failed, {passed + failed} total")

    if failed > 0:
        print(f"[FAIL] {failed} smoke test(s) failed")
        sys.exit(1)
    else:
        print("[PASS] All smoke tests passed")
        sys.exit(0)


if __name__ == "__main__":
    main()
