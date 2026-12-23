import asyncio
import random
from api import KabosuApiError
from tg_client import join_telegram_url


async def _pause(delay_range):
    lo, hi = (delay_range or [0.3, 0.7])[:2]
    await asyncio.sleep(random.uniform(float(lo), float(hi)))


async def _safe_act(api, action, payload, log, delay_range):
    try:
        res = await api.act(action, payload)
        log["actions"].append({"action": action, "payload": payload or {}, "ok": True})
        await _pause(delay_range)
        return res
    except KabosuApiError as exc:
        log["errors"].append({"action": action, "payload": payload or {}, "error": str(exc)})
        return None


def _can_afford(state, gold_cost, wood_cost, reserve_g=0, reserve_w=0):
    return (
        float(state.get("gold") or 0) >= float(gold_cost) + float(reserve_g)
        and float(state.get("wood") or 0) >= float(wood_cost) + float(reserve_w)
    )


def _diver_hourly(state):
    diving = state.get("diving") or {}
    daily = float(diving.get("rate") or 0) / 100.0
    return daily / 24.0


def _best_target_job(worker, state, cfg_workers):
    mining = state.get("mining") or {}
    unlocked_island = bool(mining.get("unlocked"))
    mines = mining.get("mines") or {}
    diver_hr = _diver_hourly(state)

    if cfg_workers.get("prefer_mines_over_dive", True) and unlocked_island and worker.get("active"):
        for mk in cfg_workers.get("mine_priority", ["diamond", "crystal", "ruby"]):
            m = mines.get(mk) or {}
            lvl = int(m.get("level") or 0)
            cap = int(m.get("capacity") or 0)
            cur = int(m.get("workers") or 0)
            if lvl > 0 and cur < cap:
                if mk == "diamond":
                    eff = float(m.get("hourly") or 0) / max(1, cur) if cur > 0 else float(m.get("daily") or 0) / 24.0
                    if cur == 0 or eff >= diver_hr or cfg_workers.get("assign_diamond_even_if_lower", True):
                        return mk
                else:
                    return mk

    return cfg_workers.get("default_job", "dive")


async def _handle_workers(api, state, cfg_workers, log, delay_range):
    if not cfg_workers.get("enabled", True):
        return state
    friends = state.get("friends") or []
    if not friends:
        return state

    trip_crew = set((state.get("trip") or {}).get("crew") or [])
    busy_workers = {
        j.get("worker")
        for j in (state.get("construction") or {}).values()
        if isinstance(j, dict) and j.get("worker")
    } | trip_crew

    quotas = {
        "farm": int(cfg_workers.get("keep_farmers", 0)),
        "wood": int(cfg_workers.get("keep_woodcutters", 0)),
        "build": int(cfg_workers.get("keep_builders", 0)),
        "sail": int(cfg_workers.get("keep_sailors", 0)),
    }

    counts = {k: sum(1 for f in friends if f.get("job") == k) for k in quotas}
    mining = state.get("mining") or {}
    mines = mining.get("mines") or {}

    for f in friends:
        code = f.get("code")
        cur_job = f.get("job")
        if not code or code in busy_workers:
            continue

        if cur_job in quotas and counts[cur_job] <= quotas[cur_job]:
            continue

        desired = None
        for qjob, qneed in quotas.items():
            if counts[qjob] < qneed:
                desired = qjob
                break

        if desired is None:
            if cur_job in ("ruby", "crystal", "diamond"):
                continue
            desired = _best_target_job(f, state, cfg_workers)

        if desired != cur_job:
            if desired in ("ruby", "crystal", "diamond"):
                m = mines.get(desired) or {}
                if int(m.get("level") or 0) <= 0 or int(m.get("workers") or 0) >= int(m.get("capacity") or 0):
                    desired = cfg_workers.get("default_job", "dive")
            if desired != cur_job:
                if cur_job in counts:
                    counts[cur_job] = max(0, counts[cur_job] - 1)
                if desired in counts:
                    counts[desired] += 1
                res = await _safe_act(api, "job", {"friend": code, "job": desired}, log, delay_range)
                if res:
                    state = res
                    mining = state.get("mining") or {}
                    mines = mining.get("mines") or {}
    return state


async def _handle_buildings(api, state, cfg_bld, log, delay_range):
    if not cfg_bld.get("enabled", True):
        return state

    max_levels = cfg_bld.get("max_levels") or {}
    res_g = cfg_bld.get("min_gold_reserve", 0)
    res_w = cfg_bld.get("min_wood_reserve", 0)

    while True:
        tw = state.get("teamwork") or {}
        slots = min(int(tw.get("slots") or 1), int(tw.get("builders") or 1))
        busy = len(state.get("construction") or {})
        if busy >= slots:
            break

        progressed = False
        construction = state.get("construction") or {}
        house_lvl = int(state.get("level") or 1)
        buildings = state.get("buildings") or {}

        if cfg_bld.get("build_mines", True):
            mining = state.get("mining") or {}
            mines = mining.get("mines") or {}
            if mining.get("unlocked"):
                for mk in cfg_bld.get("mine_priority", ["diamond", "crystal", "ruby"]):
                    m = mines.get(mk) or {}
                    lvl = int(m.get("level") or 0)
                    cap_lvl = int(max_levels.get(mk, 5))
                    cost = m.get("cost") or [0, 0]
                    if (
                        mk not in construction
                        and m.get("can_unlock")
                        and lvl < cap_lvl
                        and _can_afford(state, cost[0], cost[1], res_g, res_w)
                    ):
                        res = await _safe_act(api, "build_mine", {"mine": mk}, log, delay_range)
                        if res:
                            state = res
                            progressed = True
                            break
                if progressed:
                    continue

        for bid in cfg_bld.get("priority", ["house", "farm", "shop", "sea"]):
            if bid in construction:
                continue
            lvl = house_lvl if bid == "house" else int(buildings.get(bid) or 1)
            cap_lvl = int(max_levels.get(bid, 50 if bid == "house" else 5))
            if lvl >= cap_lvl:
                continue
            if bid != "house" and lvl >= house_lvl:
                continue
            cost = state.get("cost") if bid == "house" else (state.get("prices") or {}).get(bid)
            if not cost or len(cost) < 2:
                continue
            if _can_afford(state, cost[0], cost[1], res_g, res_w):
                res = await _safe_act(api, "upgrade", {"building": bid}, log, delay_range)
                if res:
                    state = res
                    progressed = True
                    break

        if not progressed:
            break

    return state


async def _handle_voyages(api, state, cfg_voy, log, delay_range):
    trip = state.get("trip")
    now_ts = int(state.get("now") or 0)
    if trip:
        if cfg_voy.get("auto_return_finished", True) and int(trip.get("end") or 0) <= now_ts:
            res = await _safe_act(api, "return", {}, log, delay_range)
            if res:
                state = res
        return state

    if not cfg_voy.get("enabled", False):
        return state

    fleet = state.get("fleet") or []
    sailors = int((state.get("active") or {}).get("sail") or 0)
    sea_lvl = int((state.get("buildings") or {}).get("sea") or 1)
    earned = float(state.get("earned") or 0)
    cap = float(cfg_voy.get("daily_diamond_cap", 16))
    diver_hr = _diver_hourly(state)

    for idx in cfg_voy.get("preferred_ships", [0]):
        if idx < 0 or idx >= len(fleet):
            continue
        _, req_crew, base_sec, max_prize = fleet[idx]
        if sailors < int(req_crew):
            continue
        if cfg_voy.get("respect_daily_cap", True) and earned + float(max_prize) > cap:
            continue
        dur_hours = (float(base_sec) * max(1, 11 - sea_lvl) / 10.0) / 3600.0
        if cfg_voy.get("only_if_better_than_dive", True) and req_crew > 0:
            if float(max_prize) <= float(req_crew) * diver_hr * dur_hours:
                continue
        res = await _safe_act(api, "sail", {"ship": int(idx)}, log, delay_range)
        if res:
            state = res
        break
    return state


async def _handle_withdraw(api, state, cfg_wd, log, delay_range):
    if not cfg_wd.get("enabled", False):
        return state
    target = (cfg_wd.get("target") or "").strip()
    if not target:
        return state

    pearls = int(state.get("pearls") or 0)
    min_d = int(cfg_wd.get("min_diamonds", 500))
    store = state.get("store") or {}
    cfg = store.get("config") or {}
    products = store.get("products") or []

    if pearls >= min_d and cfg.get("shop") == "1":
        prod_id = int(cfg_wd.get("product_id", 2))
        prod = next((p for p in products if int(p.get("id") or 0) == prod_id), None)
        if prod and prod.get("stock", -1) != 0:
            disc = float(prod.get("discount") or 0)
            price = max(1, int(-(-float(prod["price"]) * (100 - disc) // 100)))
            if pearls >= price and int(state.get("level") or 1) >= int(prod.get("level") or 1):
                res = await _safe_act(
                    api,
                    "purchase",
                    {"id": int(prod["id"]), "price": price, "amount": int(prod["amount"])},
                    log,
                    delay_range,
                )
                if res:
                    state = res
                    store = state.get("store") or {}

    avail = float(store.get("available") or 0)
    method = cfg_wd.get("method", "ourbit")
    if avail > 0 and cfg.get("withdrawals") == "1" and not store.get("pending_id"):
        if store.get("method") != method or store.get("target") != target:
            res = await _safe_act(api, "destination", {"method": method, "target": target}, log, delay_range)
            if res:
                state = res
                store = state.get("store") or {}
                cfg = store.get("config") or {}

        min_wd = float(cfg.get("minimum") or 0)
        if avail >= min_wd and store.get("target") == target and not store.get("blocked"):
            def _units(v):
                s = str(v)
                a, b = (s.split(".", 1) + [""])[:2]
                return int(a or 0) * 1_000_000 + int((b + "000000")[:6])

            n_u = _units(avail)
            fee_u = 0
            if method != "ourbit":
                base_fee = _units(cfg.get("fee") or 0)
                pct = int(float(cfg.get("percent") or 0))
                fee_u = base_fee + ((n_u * pct + 9999) // 10000)
            rate = str(cfg.get("gram_rate") or "0")
            rate_u = _units(rate) if rate else 0
            nano = str(((n_u - fee_u) * 1_000_000_000) // rate_u) if (method == "gram" and rate_u > 0) else "0"
            if n_u > fee_u:
                res = await _safe_act(
                    api,
                    "withdraw",
                    {
                        "method": method,
                        "value": str(avail),
                        "fee": fee_u,
                        "rate": rate,
                        "nano": nano,
                        "public_hash": cfg.get("public_hash", ""),
                    },
                    log,
                    delay_range,
                )
                if res:
                    state = res
    return state


async def run_account_strategy(client, api, config):
    feat = config.get("features") or {}
    delay_range = (config.get("runner") or {}).get("action_delay_sec") or [0.35, 0.85]
    mute_joined = bool((config.get("game") or {}).get("mute_joined_channels", True))
    log = {"actions": [], "errors": []}

    await api.act("account")
    state = await api.act("state")

    if feat.get("welcome", True) and not state.get("welcomed"):
        res = await _safe_act(api, "welcome", {"skip": False}, log, delay_range)
        if res:
            state = res

    if feat.get("daily_claim", True) and (state.get("daily") or {}).get("can_claim"):
        res = await _safe_act(api, "daily_claim", {}, log, delay_range)
        if res:
            state = res

    if feat.get("lagoon_claim", True) and state.get("lagoon") and state.get("lagoon_day") != state.get("day"):
        res = await _safe_act(api, "lagoon", {}, log, delay_range)
        if res:
            state = res

    if feat.get("apology_boost", False) and not state.get("apology_boost_1"):
        res = await _safe_act(api, "apology_boost", {}, log, delay_range)
        if res:
            state = res

    if feat.get("explore_chests", True):
        opened = set(state.get("opened") or [])
        unlocked_spots = set(range(5))
        for r in (state.get("regions") or {}).values():
            if r.get("unlocked") and r.get("spot") is not None:
                unlocked_spots.add(int(r["spot"]))
        for spot in sorted(unlocked_spots - opened):
            res = await _safe_act(api, "explore", {"spot": spot}, log, delay_range)
            if res:
                state = res

    if feat.get("collect_encounter", True) and state.get("encounter"):
        ev = state["encounter"]
        now_ts = int(state.get("now") or 0)
        if int(ev.get("expires") or 0) > now_ts:
            can_ev = ev.get("kind") != "trader" or (
                feat.get("encounter_trade_wood", True) and int(state.get("wood") or 0) >= 20
            )
            if can_ev and ev.get("slot") is not None:
                res = await _safe_act(api, "encounter", {"id": int(ev["slot"])}, log, delay_range)
                if res:
                    state = res

    if feat.get("collect_all", True):
        min_amt = float(feat.get("min_collect_amount", 1))
        stock = state.get("stock") or [0, 0, 0]
        mines = (state.get("mining") or {}).get("mines") or {}
        regions = state.get("regions") or {}
        has_ready = (
            any(float(x or 0) >= min_amt for x in stock)
            or any(float((m or {}).get("ready") or 0) >= min_amt for m in mines.values())
            or any(r.get("unlocked") and float(r.get("ready") or 0) >= min_amt for r in regions.values())
        )
        if has_ready:
            res = await _safe_act(api, "collect_all", {}, log, delay_range)
            if res:
                state = res

    if feat.get("collect_regions", True):
        for rid, r in list((state.get("regions") or {}).items()):
            if r.get("unlocked") and float(r.get("ready") or 0) >= 1:
                res = await _safe_act(api, "collect", {"region": rid}, log, delay_range)
                if res:
                    state = res

    if feat.get("collect_diving", True):
        stock = state.get("stock") or [0, 0, 0]
        if len(stock) >= 3 and float(stock[2] or 0) >= 1:
            res = await _safe_act(api, "collect_dive", {}, log, delay_range)
            if res:
                state = res

    if feat.get("exchange_ores", True):
        cfg = state.get("config") or {}
        ores = (state.get("mining") or {}).get("ores") or {}
        if int(ores.get("ruby") or 0) >= int(cfg.get("ruby_to_diamond") or 90):
            res = await _safe_act(api, "exchange", {"ore": "ruby"}, log, delay_range)
            if res:
                state = res
        ores = (state.get("mining") or {}).get("ores") or {}
        if int(ores.get("crystal") or 0) >= int(cfg.get("crystal_to_diamond") or 50):
            res = await _safe_act(api, "exchange", {"ore": "crystal"}, log, delay_range)
            if res:
                state = res

    if feat.get("claim_tasks", True):
        for t in list(state.get("tasks") or []):
            if not t.get("claimed") and float(t.get("progress") or 0) >= float(t.get("target") or 1):
                res = await _safe_act(api, "claim", {"id": int(t["id"])}, log, delay_range)
                if res:
                    state = res

    if feat.get("run_campaigns", True):
        for c in list((state.get("store") or {}).get("campaigns") or []):
            if c.get("status") in ("done", "waiting"):
                continue
            goal = c.get("goal")
            if goal == "manual":
                continue
            if goal == "member" and c.get("url"):
                try:
                    await join_telegram_url(client, c["url"], mute=mute_joined)
                    await asyncio.sleep(0.6)
                except Exception as exc:
                    log["errors"].append({"action": "campaign_join", "url": c.get("url"), "error": str(exc)})
                    continue
            if goal == "member" or float(c.get("progress") or 0) >= float(c.get("target") or 1):
                res = await _safe_act(api, "mission", {"id": int(c["id"])}, log, delay_range)
                if res:
                    state = res

    if feat.get("claim_sponsor_bonus", True):
        store_cfg = (state.get("store") or {}).get("config") or {}
        if float(store_cfg.get("sponsor") or 0) > 0 and not state.get("sponsor_claimed"):
            res = await _safe_act(api, "sponsor", {}, log, delay_range)
            if res:
                state = res

    wheel_cfg = feat.get("wheel") or {}
    wheel = state.get("wheel") or {}
    if wheel_cfg.get("free", True) and wheel.get("free_ready"):
        res = await _safe_act(api, "spin_wheel", {}, log, delay_range)
        if res:
            state = res
    wheel = state.get("wheel") or {}
    if wheel_cfg.get("paid", False) and wheel.get("paid_ready"):
        cost = int(wheel.get("paid_cost") or 1000)
        res_g = int(wheel_cfg.get("min_gold_reserve", 2000))
        if int(state.get("gold") or 0) >= cost + res_g:
            res = await _safe_act(api, "spin_wheel", {"paid": True}, log, delay_range)
            if res:
                state = res

    state = await _handle_voyages(api, state, feat.get("voyages") or {}, log, delay_range)
    state = await _handle_buildings(api, state, feat.get("buildings") or {}, log, delay_range)
    state = await _handle_workers(api, state, feat.get("workers") or {}, log, delay_range)

    boost_cfg = feat.get("boost") or {}
    if boost_cfg.get("enabled", True) and int(state.get("boost_until") or 0) <= int(state.get("now") or 0):
        cfg = state.get("config") or {}
        g_cost = int(cfg.get("boost_gold_cost") or 1200)
        w_cost = int(cfg.get("boost_wood_cost") or 1000)
        res_g = int(boost_cfg.get("min_gold_reserve", 1200))
        res_w = int(boost_cfg.get("min_wood_reserve", 800))
        ember_open = bool(((state.get("regions") or {}).get("ember") or {}).get("unlocked"))
        mine_active = any(
            int((m or {}).get("level") or 0) > 0 and int((m or {}).get("workers") or 0) > 0
            for m in ((state.get("mining") or {}).get("mines") or {}).values()
        )
        ok_cond = (not boost_cfg.get("only_if_volcano_or_mine_active", True)) or ember_open or mine_active
        if ok_cond and _can_afford(state, g_cost, w_cost, res_g, res_w):
            res = await _safe_act(api, "buy_boost", {}, log, delay_range)
            if res:
                state = res

    state = await _handle_withdraw(api, state, feat.get("withdraw") or {}, log, delay_range)

    return {
        "ok": True,
        "code": state.get("code"),
        "level": state.get("level"),
        "gold": state.get("gold"),
        "wood": state.get("wood"),
        "pearls": state.get("pearls"),
        "qualified": state.get("qualified"),
        "refs": state.get("game_refs"),
        "revision": state.get("revision"),
        "actions_count": len(log["actions"]),
        "actions": log["actions"],
        "errors": log["errors"],
    }
