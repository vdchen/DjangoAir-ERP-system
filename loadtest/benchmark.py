#!/usr/bin/env python3
"""Zero-dependency concurrent HTTP benchmark measuring RPS and p50/p95/p99 latencies (reads + writes)."""
import argparse
import concurrent.futures
import json
import math
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone


def percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, math.ceil(len(sorted_vals) * pct / 100.0) - 1))
    return sorted_vals[idx]


def _json_request(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict | None = None,
) -> tuple[int, dict | list | str]:
    req_headers = dict(headers or {})
    data = None
    if body is not None:
        req_headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", errors="replace")


def run_benchmark(
    base_url: str,
    path: str,
    total_requests: int,
    concurrency: int,
    *,
    method: str = "GET",
    body_factory=None,
    headers_factory=None,
    expected_statuses: tuple[int, ...] = (200, 201),
) -> dict:
    url = f"{base_url.rstrip('/')}{path}"
    latencies_ms: list[float] = []
    errors = 0

    def _hit(idx: int) -> tuple[bool, float]:
        t0 = time.perf_counter()
        try:
            body = body_factory(idx) if body_factory else None
            headers = headers_factory(idx) if headers_factory else None
            code, _ = _json_request(url, method=method, body=body, headers=headers)
            ok = code in expected_statuses
        except Exception:
            ok = False
        return ok, (time.perf_counter() - t0) * 1000.0

    started = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        for ok, ms in pool.map(_hit, range(total_requests)):
            if ok:
                latencies_ms.append(ms)
            else:
                errors += 1
    elapsed = max(time.perf_counter() - started, 0.001)
    latencies_ms.sort()

    return {
        "label": f"{method} {path}",
        "requests": total_requests,
        "concurrency": concurrency,
        "errors": errors,
        "rps": round(total_requests / elapsed, 1),
        "p50_ms": round(percentile(latencies_ms, 50), 1),
        "p95_ms": round(percentile(latencies_ms, 95), 1),
        "p99_ms": round(percentile(latencies_ms, 99), 1),
    }


def main():
    parser = argparse.ArgumentParser(description="DjangoAir HTTP Latency & RPS Benchmark (Read + Write)")
    parser.add_argument("--base-url", default="http://localhost:8080")
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--include-writes", action="store_true", help="Also benchmark seat-hold & booking writes")
    parser.add_argument("--email", default="alice@example.com")
    parser.add_argument("--password", default="Customer123!")
    args = parser.parse_args()

    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    read_targets = [
        "/api/v1/health/live/",
        "/api/v1/health/ready/",
        "/api/v1/fleet/airports/",
        f"/api/v1/flights/search/?destination=LHR&date={tomorrow}&passengers=1",
    ]
    print(f"Benchmarking {args.base_url} ({args.requests} reqs @ concurrency={args.concurrency})\n")
    print(f"{'Endpoint':<64} {'RPS':>8} {'p50(ms)':>9} {'p95(ms)':>9} {'p99(ms)':>9} {'Err':>5}")
    print("-" * 110)
    for path in read_targets:
        res = run_benchmark(args.base_url, path, args.requests, args.concurrency)
        print(
            f"{res['label']:<64} {res['rps']:>8.1f} {res['p50_ms']:>9.1f} "
            f"{res['p95_ms']:>9.1f} {res['p99_ms']:>9.1f} {res['errors']:>5d}"
        )

    if args.include_writes:
        code, login = _json_request(
            f"{args.base_url.rstrip('/')}/api/v1/auth/login/",
            method="POST",
            body={"email": args.email, "password": args.password},
        )
        token = login.get("access") if code == 200 and isinstance(login, dict) else None
        s_code, flights = _json_request(
            f"{args.base_url.rstrip('/')}/api/v1/flights/search/?destination=LHR&date={tomorrow}&passengers=1"
        )
        if token and s_code == 200 and isinstance(flights, list) and flights:
            flight = flights[0]
            seat_type_id = flight["seat_availability"][0]["seat_type_id"]
            write_reqs = min(args.requests, 40)
            res_write = run_benchmark(
                args.base_url,
                "/api/v1/bookings/",
                write_reqs,
                min(args.concurrency, 8),
                method="POST",
                headers_factory=lambda idx: {
                    "Authorization": f"Bearer {token}",
                    "Idempotency-Key": f"bench-{uuid.uuid4().hex}-{idx}",
                },
                body_factory=lambda idx: {
                    "flight_id": flight["id"],
                    "seat_type_id": seat_type_id,
                    "contact_email": args.email,
                    "passengers": [
                        {
                            "first_name": f"Load{idx}",
                            "last_name": "Bench",
                            "document_number": f"LD{idx:05d}",
                        }
                    ],
                },
                expected_statuses=(201, 400, 429),
            )
            print(
                f"{res_write['label']:<64} {res_write['rps']:>8.1f} {res_write['p50_ms']:>9.1f} "
                f"{res_write['p95_ms']:>9.1f} {res_write['p99_ms']:>9.1f} {res_write['errors']:>5d}"
            )


if __name__ == "__main__":
    main()
