import argparse
import asyncio
import hashlib
import json
import os
import random
import time
from datetime import datetime, timezone
from pathlib import Path

from api import KabosuApiClient, KabosuApiError
from panel import run_panel_bot
from strategy import run_account_strategy
from tg_client import create_client, get_webapp_init_data, join_telegram_url


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(path, config):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def resolve_accounts(config, single_session=None):
    tg_cfg = config.get("telegram") or {}
    runner = config.get("runner") or {}
    default_api_id = tg_cfg.get("api_id")
    default_api_hash = tg_cfg.get("api_hash")

    items = []
    if single_session:
        p = Path(single_session)
        items.append({
            "name": p.stem,
            "session": str(p),
            "api_id": default_api_id,
            "api_hash": default_api_hash,
            "proxy": None,
        })
        return items

    for acc in runner.get("accounts") or []:
        if isinstance(acc, str):
            p = Path(acc)
            items.append({
                "name": p.stem,
                "session": str(p),
                "api_id": default_api_id,
                "api_hash": default_api_hash,
                "proxy": None,
            })
        elif isinstance(acc, dict) and acc.get("session"):
            p = Path(acc["session"])
            items.append({
                "name": acc.get("name") or p.stem,
                "session": str(p),
                "api_id": acc.get("api_id") or default_api_id,
                "api_hash": acc.get("api_hash") or default_api_hash,
                "proxy": acc.get("proxy"),
            })

    sdir = runner.get("sessions_dir")
    if sdir and os.path.isdir(sdir):
        seen = {os.path.abspath(x["session"]) for x in items}
        for fn in sorted(os.listdir(sdir)):
            if fn.endswith(".session"):
                fp = os.path.abspath(os.path.join(sdir, fn))
                if fp not in seen:
                    items.append({
                        "name": Path(fp).stem,
                        "session": fp,
                        "api_id": default_api_id,
                        "api_hash": default_api_hash,
                        "proxy": None,
                    })
    return items


async def process_account(acc, config, sem):
    async with sem:
        tg_cfg = config.get("telegram") or {}
        game_cfg = config.get("game") or {}
        runner_cfg = config.get("runner") or {}
        name = acc.get("name") or acc.get("session")
        client = None
        try:
            client = await create_client(
                acc["session"],
                acc["api_id"],
                acc["api_hash"],
                acc.get("proxy"),
            )
            me = await client.get_me()
            auth_raw = await get_webapp_init_data(
                client,
                tg_cfg.get("bot_username", "KabosuChartBot"),
                tg_cfg.get("start_param", ""),
                tg_cfg.get("platform", "android"),
            )
            dev_id = hashlib.md5(f"kb_{me.id}".encode("utf-8")).hexdigest()
            api = KabosuApiClient(
                game_cfg.get("base_url", "https://testgame.arvisping.xyz"),
                auth_raw,
                device_id=dev_id,
                timeout=game_cfg.get("timeout_sec", 20),
            )
            await api.entry()

            try:
                res = await run_account_strategy(client, api, config)
            except KabosuApiError as exc:
                if exc.status in (401, 403, 503) and game_cfg.get("auto_join_locks", True):
                    channels = (exc.payload or {}).get("channels") if isinstance(exc.payload, dict) else None
                    if not channels:
                        channels = (await api.get_locks()).get("channels") or []
                    mute = bool(game_cfg.get("mute_joined_channels", True))
                    for ch in channels:
                        if ch.get("joined") is True:
                            continue
                        u = ch.get("url")
                        if u:
                            await join_telegram_url(client, u, mute=mute)
                            await asyncio.sleep(0.7)
                    res = await run_account_strategy(client, api, config)
                else:
                    raise

            res["account"] = name
            res["tg_user_id"] = me.id
            lo, hi = (runner_cfg.get("account_delay_sec") or [1.0, 2.5])[:2]
            await asyncio.sleep(random.uniform(float(lo), float(hi)))
            return res
        except Exception as exc:
            return {
                "account": name,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass


async def run_once(config, single_session=None, return_summary=False):
    accounts = resolve_accounts(config, single_session=single_session)
    if not accounts:
        summary = {"total": 0, "succeeded": 0, "failed": 0, "duration_sec": 0, "results": [], "error": "no accounts configured"}
        print(json.dumps(summary, ensure_ascii=False))
        return summary if return_summary else []

    runner = config.get("runner") or {}
    conc = max(1, int(runner.get("concurrency", 3)))
    sem = asyncio.Semaphore(conc)
    t0 = time.monotonic()
    results = await asyncio.gather(*(process_account(a, config, sem) for a in accounts))
    ok_cnt = sum(1 for r in results if r.get("ok"))
    summary = {
        "total": len(results),
        "succeeded": ok_cnt,
        "failed": len(results) - ok_cnt,
        "duration_sec": round(time.monotonic() - t0, 2),
        "results": results,
    }
    if runner.get("save_report", True):
        rdir = runner.get("reports_dir", "./reports")
        os.makedirs(rdir, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        rpath = os.path.join(rdir, f"kabosu-{stamp}.json")
        with open(rpath, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary if return_summary else results


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--session", default=None)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--panel", action="store_true")
    args = parser.parse_args()

    config = load_config(args.config)
    panel_cfg = config.get("panel") or {}
    use_panel = args.panel or (bool(panel_cfg.get("enabled")) and not args.once and not args.session)

    if use_panel:
        await run_panel_bot(args.config, config, save_config, resolve_accounts, run_once)
        return

    runner = config.get("runner") or {}
    loop_enabled = bool(runner.get("loop_enabled", False)) and not args.once
    interval = max(30, int(runner.get("loop_interval_sec", 1800)))

    while True:
        await run_once(config, single_session=args.session)
        if not loop_enabled:
            break
        await asyncio.sleep(interval)


if __name__ == "__main__":
    asyncio.run(main())
