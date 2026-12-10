#!/usr/bin/env python3
"""Delete leaked ephemeral JetStream consumers.

Workers open KV consumers per task step and never delete them; after a few
hundred tasks the stream carries hundreds of orphans and every
CONSUMER.CREATE takes seconds, which shows up as readloop stalls and client
timeouts. Only ephemeral consumers (no durable_name) older than --min-age with
nothing pending are removed.

    scripts/prune-js-consumers.py            # dry run
    scripts/prune-js-consumers.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time

import nats


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--min-age", type=int, default=300, help="seconds")
    ap.add_argument("--stream", default=None)
    args = ap.parse_args()

    url = os.environ.get("NATS_URL", "nats://127.0.0.1:4222")
    seed = os.environ.get("NATS_NKEYS_SEED")
    if not seed:
        print("NATS_NKEYS_SEED is required", file=sys.stderr)
        return 3

    nc = await nats.connect(url, nkeys_seed=seed, connect_timeout=20, max_reconnect_attempts=2)
    js = nc.jetstream()
    now = time.time()
    total = deleted = 0
    try:
        listed = [args.stream] if args.stream else [s.config.name for s in await js.streams_info()]
        streams = [s for s in listed if s]
        for stream in streams:
            try:
                infos = await js.consumers_info(stream)
            except Exception as exc:  # noqa: BLE001
                print(f"{stream}: cannot list consumers ({exc})")
                continue
            for info in infos:
                total += 1
                cfg = info.config
                if cfg.durable_name:
                    continue
                age = now - info.created.timestamp()
                if age < args.min_age:
                    continue
                if info.num_pending or info.num_ack_pending:
                    continue
                if args.apply:
                    try:
                        await js.delete_consumer(stream, info.name)
                        deleted += 1
                    except Exception as exc:  # noqa: BLE001
                        print(f"{stream}/{info.name}: delete failed ({exc})")
                else:
                    deleted += 1
            print(f"{stream}: {len(infos)} consumers")
        print(f"{'deleted' if args.apply else 'would delete'} {deleted} of {total} consumers")
    finally:
        await nc.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
