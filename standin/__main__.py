"""Command line entry point.

    python -m standin scout -c config.yaml [--json]   connect, scout, evaluate logic, print, exit
    python -m standin watch -c config.yaml            stay connected, log events
    python -m standin serve -c config.yaml            run the service with its web UI
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections import Counter

from .client import StandinClient
from .config import Config, ConfigError, load_config
from .tracker import LogicTracker


def _print_table(client: StandinClient, tracker: LogicTracker | None) -> None:
    st = client.state
    rows = tracker.rows() if tracker else st.describe_missing()
    print(f"Slot {client.config.slot} ({st.game}), seed {st.seed_name}, server {client.address}")
    print(f"{len(st.missing)} missing, {len(st.checked)} checked, {len(st.received)} items received")
    counts = Counter(r["classification"] for r in rows)
    print("missing by classification: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    if tracker is not None:
        if tracker.status == "ready" and tracker.world is not None:
            rep = tracker.world.report
            print(f"logic: {rep.mode} mode, {'exact' if rep.exact else 'APPROXIMATE'}; "
                  + ", ".join(f"{k}={v}" for k, v in sorted(Counter(r["logic"] for r in rows).items())))
            for w in rep.warnings:
                print(f"  warning: {w}")
            for n in rep.notes:
                print(f"  note: {n}")
        else:
            print(f"logic unavailable: {tracker.error}")
            for k, v in tracker.error_details.items():
                if k != "report":
                    print(f"  {k}: {v}")
        rows.sort(key=lambda r: (r["sphere"] is None, r["sphere"] if r["sphere"] is not None else 0,
                                 r["location"]))
    print()
    width = max((len(r["location"]) for r in rows), default=8)
    for r in rows:
        sphere = "" if tracker is None else {"unknown": "?", "blocked": "blocked"}.get(
            r["logic"], f"sphere {r['sphere']}")
        print(f"{sphere:<9}{r['location']:<{width}}  {r['classification'] or '?':<11}  {r['item']}  ->  "
              f"{r['receiver']}")


async def _scout(args: argparse.Namespace) -> int:
    cfg = _connect_config(args.config)
    client = StandinClient(cfg, stop_on_refusal=True)
    task = asyncio.create_task(client.run())
    try:
        done, _ = await asyncio.wait({task, asyncio.create_task(client.synced.wait())},
                                     timeout=args.timeout, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            task.result()  # re-raise refusal
        if not client.synced.is_set():
            print(f"timed out; last error: {client.last_error}", file=sys.stderr)
            return 2
        tracker = None
        if not args.no_logic:
            tracker = LogicTracker(client)
            tracker.start()
            await tracker.refresh()
        if args.json:
            rows = tracker.rows() if tracker else client.state.describe_missing()
            logic = None
            if tracker is not None:
                rep = tracker.world.report if tracker.world else None
                logic = {"status": tracker.status, "error": tracker.error,
                         "mode": rep.mode if rep else None, "exact": rep.exact if rep else None,
                         "warnings": rep.warnings if rep else []}
            json.dump({"slot": cfg.slot, "game": client.state.game, "logic": logic, "missing": rows},
                      sys.stdout, indent=2)
            print()
        else:
            _print_table(client, tracker)
        if tracker is not None:
            await tracker.stop()
        return 0
    finally:
        await client.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _watch(args: argparse.Namespace) -> int:
    cfg = _connect_config(args.config)
    client = StandinClient(cfg)

    def listener(event: str, data: dict) -> None:
        logging.getLogger("standin.watch").info("%s %s", event, data)

    client.add_listener(listener)
    await client.run()
    return 0


async def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .service import Service
    from .web import create_app

    cfg = load_config(args.config)  # the slot setup itself may be empty: it is done in the web UI
    service = Service(cfg)
    await service.start()
    server = uvicorn.Server(uvicorn.Config(create_app(service), host=cfg.web_host, port=cfg.web_port,
                                           log_level="warning", access_log=False,
                                           timeout_graceful_shutdown=3))
    logging.getLogger("standin").info("web UI on http://%s:%d", cfg.web_host, cfg.web_port)

    async def restart_on_request() -> None:
        await service.restart_requested.wait()
        await asyncio.sleep(0.5)  # let the response that asked for it go out
        server.should_exit = True

    watcher = asyncio.create_task(restart_on_request())
    try:
        await server.serve()
    finally:
        watcher.cancel()
        await service.stop()
    return RESTART if service.restart_requested.is_set() else 0


RESTART = 75


def _connect_config(path: str | None) -> Config:
    cfg = load_config(path)
    problems = cfg.connection_problems()
    if problems:
        raise ConfigError("; ".join(problems))
    return cfg


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="standin")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("scout", help="connect, scout all missing locations, print them, exit")
    p.add_argument("-c", "--config")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-logic", action="store_true", help="skip rebuilding the world / spheres")
    p.add_argument("--timeout", type=float, default=60.0)
    p = sub.add_parser("watch", help="stay connected and log events (reconnects automatically)")
    p.add_argument("-c", "--config")
    p = sub.add_parser("serve", help="run the service with its web UI (keeps running headless)")
    p.add_argument("-c", "--config")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        runner = {"scout": _scout, "watch": _watch, "serve": _serve}[args.command]
        code = asyncio.run(runner(args))
        if code == RESTART:
            # Restart in place (same PID, so it works the same in and out of a container).
            logging.getLogger("standin").info("restarting")
            logging.shutdown()
            os.execv(sys.executable, [sys.executable, "-m", "standin", *(argv if argv is not None else sys.argv[1:])])
        return code
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
