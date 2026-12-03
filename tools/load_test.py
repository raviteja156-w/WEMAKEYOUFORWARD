"""Load test: N virtual users browsing JOBFLEX at the same time.

    python tools/load_test.py --base http://127.0.0.1:8000 --users 500 --seconds 60
    python tools/load_test.py --base http://127.0.0.1:8001,http://127.0.0.1:8002 ...   (users split across servers)

Each virtual user loops over a realistic visitor journey (home -> Find Jobs -> a job -> companies -> a company
-> sign-in page -> CSS/JS) with a short think time, so `--users 500` means 500 people on the site at once.
Prints throughput, latency percentiles per page and every non-2xx/3xx status. Only point it at a server you own
(local or staging) - never at production without warning your host.
"""
import argparse
import asyncio
import random
import statistics
import time
from collections import Counter, defaultdict

import httpx

JOURNEY = ["/", "/jobs", "/jobs/{job}", "/companies", "/companies/northlane-digital", "/seeker/login",
           "/static/css/custom.css", "/static/js/app.js", "/jobs/{job}", "/employer/login"]


def pct(values, p):
    if not values:
        return 0.0
    values = sorted(values)
    k = max(0, min(len(values) - 1, int(round(p / 100 * (len(values) - 1)))))
    return values[k] * 1000


async def user(clients, stop_at, stats, think, job_ids, uid):
    client = clients[uid % len(clients)]
    rnd = random.Random(uid)
    await asyncio.sleep(rnd.random() * 2)                # ramp up over ~2 s
    while time.monotonic() < stop_at:
        for step in JOURNEY:
            if time.monotonic() >= stop_at:
                return
            path = step.format(job=rnd.choice(job_ids))
            label = step
            t0 = time.monotonic()
            try:
                r = await client.get(path)
                stats["lat"][label].append(time.monotonic() - t0)
                stats["status"][r.status_code] += 1
            except Exception as exc:
                stats["status"][type(exc).__name__] += 1
            await asyncio.sleep(rnd.uniform(think / 2, think * 1.5))


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--users", type=int, default=500)
    ap.add_argument("--seconds", type=int, default=60)
    ap.add_argument("--think", type=float, default=1.0, help="average pause between a user's clicks (s)")
    args = ap.parse_args()

    bases = [b.strip() for b in args.base.split(",") if b.strip()]
    per = max(1, args.users // len(bases) + 1)
    limits = httpx.Limits(max_connections=per, max_keepalive_connections=per)
    clients = [httpx.AsyncClient(base_url=b, limits=limits, timeout=30, follow_redirects=False) for b in bases]
    try:
        (await clients[0].get("/")).raise_for_status()
        # Only live (approved) jobs: a draft/pending job correctly answers 404.
        job_ids = [i for i in range(1000, 1060) if (await clients[0].get(f"/jobs/{i}")).status_code == 200][:20]
        if not job_ids:
            raise SystemExit("No live jobs found at /jobs/1000-1059; pass ids by editing JOURNEY.")
        stats = {"lat": defaultdict(list), "status": Counter()}
        start = time.monotonic()
        stop_at = start + args.seconds
        await asyncio.gather(*(user(clients, stop_at, stats, args.think, job_ids, i) for i in range(args.users)))
        elapsed = time.monotonic() - start
    finally:
        for c in clients:
            await c.aclose()

    all_lat = [x for v in stats["lat"].values() for x in v]
    total = sum(stats["status"].values())
    ok = sum(n for s, n in stats["status"].items() if isinstance(s, int) and s < 400)
    print(f"\nUsers: {args.users}  Duration: {elapsed:.0f}s  Requests: {total}  Throughput: {total / elapsed:.0f} req/s")
    print(f"Success (2xx/3xx): {ok}/{total} = {100 * ok / max(total, 1):.2f}%")
    print(f"Latency all pages: p50 {pct(all_lat, 50):.0f} ms | p95 {pct(all_lat, 95):.0f} ms | "
          f"p99 {pct(all_lat, 99):.0f} ms | max {max(all_lat or [0]) * 1000:.0f} ms | "
          f"mean {statistics.mean(all_lat or [0]) * 1000:.0f} ms")
    print(f"{'page':32} {'n':>6} {'p50':>7} {'p95':>7} {'p99':>7}")
    for label, lat in sorted(stats["lat"].items()):
        print(f"{label:32} {len(lat):6} {pct(lat, 50):6.0f}ms {pct(lat, 95):6.0f}ms {pct(lat, 99):6.0f}ms")
    print("Status codes:", dict(stats["status"]))


if __name__ == "__main__":
    asyncio.run(main())
