#!/usr/bin/env python3
"""GE scanner: ranks Old School RuneScape Grand Exchange flip candidates.

Pulls the OSRS Wiki real-time price API, applies the trading model's filters
(2% tax, mobile-mode thresholds, liquidity and sanity checks) and writes:
  data/candidates.md   - human-readable ranked table (view on phone)
  data/candidates.json - same data, machine-readable
  data/history.csv     - top clean candidates per scan (capped)
Data only: this never interacts with the game.
"""
import csv
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
API = "https://prices.runescape.wiki/api/v1/osrs"
TAX_EXEMPT = {13190}  # Old school bond
TAX_CAP = 5_000_000
UK = ZoneInfo("Europe/London")


def load_config():
    with open(os.path.join(ROOT, "config.json")) as f:
        return json.load(f)


def fetch(path, ua, tries=3):
    """GET with retries and backoff (2s, 4s) for transient errors."""
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(API + path, headers={"User-Agent": ua})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception as e:  # network error, HTTP 5xx/429, bad JSON
            last = e
            if attempt < tries - 1:
                time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"{path} failed after {tries} tries: {last}")


def last_hour(ua):
    """Build a fresh 1-hour window from the twelve newest 5-minute buckets.

    The /1h endpoint can lag by hours; /5m buckets are close to real time.
    Returns (per-item averages, window_end_ts, source). Falls back to /1h.
    """
    try:
        newest = fetch("/5m", ua)
        t0 = newest["timestamp"]
        buckets = [newest["data"]]
        for k in range(1, 12):
            time.sleep(0.3)  # stay polite to the Wiki API
            buckets.append(fetch(f"/5m?timestamp={t0 - 300 * k}", ua)["data"])
        agg = {}
        for b in buckets:
            for id_str, v in b.items():
                a = agg.setdefault(id_str, [0, 0, 0, 0])  # hi_sum, hi_vol, lo_sum, lo_vol
                hv, lv = v.get("highPriceVolume") or 0, v.get("lowPriceVolume") or 0
                if v.get("avgHighPrice") and hv:
                    a[0] += v["avgHighPrice"] * hv
                    a[1] += hv
                if v.get("avgLowPrice") and lv:
                    a[2] += v["avgLowPrice"] * lv
                    a[3] += lv
        hour = {
            k: {"avgHighPrice": a[0] / a[1] if a[1] else None, "highPriceVolume": a[1],
                "avgLowPrice": a[2] / a[3] if a[3] else None, "lowPriceVolume": a[3]}
            for k, a in agg.items()
        }
        return hour, t0 + 300, "5m×12"
    except Exception as e:
        print(f"5m window failed, falling back to /1h: {e}", file=sys.stderr)
        h = fetch("/1h", ua)
        return h["data"], h["timestamp"] + 3600, "1h (fallback)"


def tax(sell, item_id):
    if item_id in TAX_EXEMPT or sell < 50:
        return 0
    return min(sell * 2 // 100, TAX_CAP)


def load_mapping(ua):
    """Item names and buy limits, cached for 24h to keep requests light."""
    path = os.path.join(DATA, "mapping.json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < 86400:
        with open(path) as f:
            cached = json.load(f)
        if cached and "highalch" in next(iter(cached.values())):
            return {int(k): v for k, v in cached.items()}
    raw = fetch("/mapping", ua)
    mapping = {m["id"]: {"name": m["name"], "limit": m.get("limit") or 0,
                         "highalch": m.get("highalch") or 0, "members": bool(m.get("members"))} for m in raw}
    with open(path, "w") as f:
        json.dump(mapping, f, separators=(",", ":"))
    return mapping


def scan(cfg, mapping, latest, hour, now_s):
    rows = []
    excluded = {int(k) for k in cfg.get("exclude", {})}
    for id_str, L in latest.items():
        item_id = int(id_str)
        if item_id in excluded:
            continue  # items that cannot be flipped (see config 'exclude' for why)
        m, v = mapping.get(item_id), hour.get(id_str)
        if not m or not v:
            continue
        hi, lo, hi_t, lo_t = L.get("high"), L.get("low"), L.get("highTime"), L.get("lowTime")
        if not (hi and lo and hi_t and lo_t):
            continue

        # freshness: both sides traded recently
        age_hi, age_lo = (now_s - hi_t) / 60, (now_s - lo_t) / 60
        if age_hi > cfg["maxAgeMin"] or age_lo > cfg["maxAgeMin"]:
            continue

        # liquidity: both sides active in the last hour
        avg_hi, avg_lo = v.get("avgHighPrice"), v.get("avgLowPrice")
        buys_h, sells_h = v.get("highPriceVolume") or 0, v.get("lowPriceVolume") or 0
        if not (avg_hi and avg_lo):
            continue
        if buys_h < cfg["minVol1h"] or sells_h < cfg["minVol1h"]:
            continue

        # conservative profit estimate: assume we pay the HIGHER of live / 1h-average
        # instasell, and sell at the LOWER of live / 1h-average instabuy
        buy = round(max(lo, avg_lo))
        sell = round(min(hi, avg_hi))
        if not (cfg["minPrice"] <= buy <= cfg["maxPrice"]):
            continue

        t = tax(sell, item_id)
        net = sell - buy - t
        roi = net / buy
        if roi < cfg["minNetRoi"]:
            continue

        flags = []
        spread, avg_spread = hi - lo, avg_hi - avg_lo
        if avg_spread > 0 and spread > cfg["maxSpreadVs1h"] * avg_spread:
            flags.append("WIDE_SPREAD")
        mid, avg_mid = (hi + lo) / 2, (avg_hi + avg_lo) / 2
        if abs(mid - avg_mid) / avg_mid > cfg["maxMoveVs1h"]:
            flags.append("MOVING")
        if hi < lo:
            flags.append("INVERTED")
        if roi > cfg.get("suspectRoi", 0.15):
            flags.append("SUSPECT")  # margins this big are usually thin markets or stale one-off prints

        limit = m["limit"]
        cap_qty = int(cfg["maxCapitalPerItem"] // buy)
        # no published limit: size to ~4h of the thinner side's real volume
        qty = min(limit, cap_qty) if limit else min(cap_qty, max(1, int(min(buys_h, sells_h) * 4)))
        if qty < 1:
            continue

        # expected value: we get ~phi of 4h volume on the thinner side
        fill = min(1.0, min(buys_h, sells_h) * 4 * cfg["phi"] / qty)
        net_cycle = net * qty
        fill_h = round(qty / max(0.05, min(buys_h, sells_h) * cfg.get("fillShare", 0.2)), 1)
        rows.append({
            "expected": round(net_cycle * fill), "name": m["name"], "id": item_id,
            "buy": buy, "sell": sell, "tax": t, "net": net, "roi": roi, "qty": qty,
            "capital": buy * qty, "net_all": net_cycle, "limit": limit or None,
            "sells_h": sells_h, "buys_h": buys_h,
            "age_lo": round(age_lo), "age_hi": round(age_hi),
            "flags": " ".join(flags) or "OK", "fill_h": fill_h,
        })
    rows.sort(key=lambda r: (r["flags"] != "OK", -r["expected"]))
    return rows


def core_scan(cfg, mapping, latest, hour, now):
    """Big single positions: same model, larger size, strict liquidity requirement."""
    c = dict(cfg)
    c["maxPrice"] = cfg.get("coreMaxPrice", 100_000_000)
    c["maxCapitalPerItem"] = cfg.get("coreCapital", 18_000_000)
    rows = scan(c, mapping, latest, hour, now)
    out = []
    for r in rows:
        hourly_value = min(r["sells_h"], r["buys_h"]) * r["buy"]
        if r["flags"] != "OK" or r["capital"] < cfg.get("coreMinCapital", 8_000_000):
            continue
        if hourly_value < cfg.get("coreMinHourlyValue", 7_500_000):
            continue
        r = dict(r, hourly_value=hourly_value,
                 stop=round(r["buy"] * (1 - cfg.get("coreStopPct", 0.04))))
        out.append(r)
    out.sort(key=lambda r: -r["expected"])
    return out[:10]


def quick_scan(cfg, mapping, latest, hour, now):
    """High-volume 'quick flips': cheap, heavily traded items whose margin held every recent hour.

    Uses the stored hourly snapshots (up to quickHours) plus the live hour. Scored by realistic
    GP per 4h buy-limit window: qty = min(limit, quickShare x thinner side per hour x 4).
    """
    import glob
    import gzip
    import statistics as st
    q = cfg.get("quick", {})
    n_hours, min_vol, min_roi = q.get("hours", 8), q.get("minVolH", 500), q.get("minRoi", 0.008)
    min_good, share, min_price = q.get("minGoodShare", 0.85), q.get("share", 0.1), q.get("minPrice", 5)
    excluded = {int(k) for k in cfg.get("exclude", {})}
    files = sorted(glob.glob(os.path.join(DATA, "snapshots", "*", "*.csv.gz")))[-n_hours:]
    hist = {}
    for f in files:
        try:
            with gzip.open(f, "rt") as fh:
                for r in csv.DictReader(fh):
                    try:
                        hist.setdefault(int(r["id"]), []).append(
                            (float(r["avg_hi_1h"]), float(r["avg_lo_1h"]), int(r["buys_1h"]), int(r["sells_1h"])))
                    except (ValueError, TypeError):
                        pass
        except OSError:
            pass
    out = []
    for id_str, v in hour.items():
        item_id = int(id_str)
        m = mapping.get(item_id)
        if not m or item_id in excluded or not m.get("limit"):
            continue
        hi, lo = v.get("avgHighPrice"), v.get("avgLowPrice")
        b, s = v.get("highPriceVolume") or 0, v.get("lowPriceVolume") or 0
        if not hi or not lo or lo < min_price or min(b, s) < min_vol:
            continue
        h = hist.get(item_id, []) + [(hi, lo, b, s)]
        if len(h) < max(4, len(files) // 2):
            continue  # not enough history to call it consistent
        rois = [(x[0] - tax(x[0], item_id) - x[1]) / x[1] for x in h]
        vols = [min(x[2], x[3]) for x in h]
        good = sum(r >= min_roi for r in rois) / len(rois)
        med = st.median(rois)
        if med < min_roi or good < min_good or min(vols) < min_vol * 0.5:
            continue
        # price off LIVE prices so offers sit at the front of the queue and fill fast:
        # buy 1 gp above the latest instasell, sell 1 gp below the latest instabuy
        L = latest.get(id_str, {})
        lhi, llo = L.get("high"), L.get("low")
        if not lhi or not llo:
            continue
        buy, sell = llo + 1, lhi - 1
        net = sell - tax(sell, item_id) - buy
        if net < 1:
            continue  # margin has closed right now, even if it was there this hour
        qty = int(min(m["limit"], share * st.median(vols) * 4))
        if qty < 1:
            continue
        drift = (h[-1][1] - h[0][1]) / h[0][1]
        flags = []
        if net == 1:
            flags.append("ONE_GP")
        if abs(drift) > 0.05:
            flags.append("DRIFT")
        out.append({"id": item_id, "name": m["name"], "buy": buy, "sell": sell, "net": net,
                    "roi": round(net / buy, 4), "med_roi": round(med, 4), "good": round(good, 2),
                    "hours": len(h), "qty": qty, "limit": m["limit"], "capital": qty * buy,
                    "expected": qty * net, "vol_h": int(st.median(vols)), "drift": round(drift, 4),
                    "high": L.get("high"), "low": L.get("low"), "flags": " ".join(flags) or "OK"})
    out.sort(key=lambda r: (r["flags"] == "OK", r["expected"]), reverse=True)
    return out[: q.get("topN", 20)]


HERBS = [  # (name, seed id, grimy herb id, farming level)
    ("Guam", 5291, 199, 9), ("Marrentill", 5292, 201, 14), ("Tarromin", 5293, 203, 19),
    ("Harralander", 5294, 205, 26), ("Ranarr", 5295, 207, 32), ("Toadflax", 5296, 3049, 38),
    ("Irit", 5297, 209, 44), ("Avantoe", 5298, 211, 50), ("Kwuarm", 5299, 213, 56),
    ("Snapdragon", 5300, 3051, 62), ("Huasca", 30088, 30094, 65), ("Cadantine", 5301, 215, 67),
    ("Lantadyme", 5302, 2485, 73), ("Dwarf weed", 5303, 217, 79), ("Torstol", 5304, 219, 85),
]
COMPOSTS = {"ultra": 21483, "super": 6034, "compost": 6032}


def herbs_report(latest, hour, now):
    """Seed vs grimy-herb prices for herb runs. Yield maths is done on the page (settings live there)."""
    def px(i):
        L, h = latest.get(str(i), {}), hour.get(str(i), {})
        return {"high": L.get("high"), "low": L.get("low"),
                "avg_hi": round(h["avgHighPrice"]) if h.get("avgHighPrice") else None,
                "avg_lo": round(h["avgLowPrice"]) if h.get("avgLowPrice") else None,
                "buys_h": h.get("highPriceVolume") or 0, "sells_h": h.get("lowPriceVolume") or 0}
    out = {"updated_utc": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
           "herbs": [{"name": n, "seed_id": s, "herb_id": h, "level": lv, "seed": px(s), "herb": px(h)}
                     for n, s, h, lv in HERBS],
           "compost": {k: px(v) for k, v in COMPOSTS.items()}}
    with open(os.path.join(DATA, "herbs.json"), "w") as f:
        json.dump(out, f, separators=(",", ":"))


CLEAN_HERBS = {  # grimy name suffix -> clean herb name, unf potion name
    "guam": ("Guam leaf", "Guam potion (unf)"), "marrentill": ("Marrentill", "Marrentill potion (unf)"),
    "tarromin": ("Tarromin", "Tarromin potion (unf)"), "harralander": ("Harralander", "Harralander potion (unf)"),
    "ranarr": ("Ranarr weed", "Ranarr potion (unf)"), "toadflax": ("Toadflax", "Toadflax potion (unf)"),
    "irit": ("Irit leaf", "Irit potion (unf)"), "avantoe": ("Avantoe", "Avantoe potion (unf)"),
    "kwuarm": ("Kwuarm", "Kwuarm potion (unf)"), "huasca": ("Huasca", "Huasca potion (unf)"),
    "snapdragon": ("Snapdragon", "Snapdragon potion (unf)"), "cadantine": ("Cadantine", "Cadantine potion (unf)"),
    "lantadyme": ("Lantadyme", "Lantadyme potion (unf)"), "dwarf weed": ("Dwarf weed", "Dwarf weed potion (unf)"),
    "torstol": ("Torstol", "Torstol potion (unf)"),
}
RATES = {"alch": 1200, "clean": 4000, "unf": 2500}  # actions per hour (assumptions, shown on the page)


def makers_report(mapping, latest, hour, now):
    """Side money-makers priced from the same 10-minute data: high alchemy, decanting,
    herb cleaning and unfinished potions. Inputs are priced at the instant-buy price,
    outputs at the instant-sell price after GE tax (conservative)."""
    import re
    by_name = {v["name"]: k for k, v in mapping.items()}

    def px(i):
        L, h = latest.get(str(i), {}), hour.get(str(i), {})
        buy = h.get("avgHighPrice") or L.get("high")    # what you pay to buy now
        sell = h.get("avgLowPrice") or L.get("low")     # what you get selling now
        # instant buys are recorded as "high" trades, instant sells as "low" trades
        return (round(buy) if buy else None), (round(sell) if sell else None), \
            (h.get("highPriceVolume") or 0), (h.get("lowPriceVolume") or 0)

    def net(p, i):
        return p - tax(p, i)

    nat_buy = px(561)[0] or 0
    SHARE = 0.5  # we can take at most ~half of the market's hourly volume
    out = {"updated_utc": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
           "rates": RATES, "nature_rune": nat_buy, "alch": [], "decant": [], "clean": [], "unf": []}

    # High alchemy: buy item, cast (1 nature rune), receive the alch value (no GE tax)
    for i, m in mapping.items():
        ha = m.get("highalch") or 0
        if ha < 1000 or not m.get("limit"):
            continue
        b, _, bv, _ = px(i)
        if not b or bv < 10:
            continue
        each = ha - b - nat_buy
        if each <= 0:
            continue
        vol = bv
        per_h = min(RATES["alch"], m["limit"] / 4, bv * SHARE)
        out["alch"].append({"id": i, "name": m["name"], "buy": b, "alch": ha, "each": each, "limit": m["limit"],
                            "vol_h": vol, "per_h": round(per_h), "gp_h": round(each * per_h)})
    out["alch"].sort(key=lambda r: -r["gp_h"])
    out["alch"] = out["alch"][:40]

    # Decanting (Bob Barter at the GE): buy one dose size, decant, sell another, compared per dose
    fam = {}
    for n, i in by_name.items():
        mm = re.match(r"^(.*)\(([1-4])\)$", n)
        if mm:
            fam.setdefault(mm.group(1), {})[int(mm.group(2))] = i
    for base, doses in fam.items():
        if len(doses) < 2:
            continue
        P = {d: px(i) for d, i in doses.items()}
        best = None
        for db, ib in doses.items():
            bb = P[db][0]
            if not bb or P[db][2] < 10:
                continue
            for ds, isell in doses.items():
                if ds == db:
                    continue
                ss = P[ds][1]
                if not ss or P[ds][3] < 10:
                    continue
                per_dose = net(ss, isell) / ds - bb / db
                if per_dose <= 0 or per_dose > 0.25 * (bb / db):
                    continue  # no margin, or a gap so big it is almost certainly a stale/thin price
                lim = mapping[ib].get("limit") or 0
                sell_vol = P[ds][3]
                buy_n = int(min(lim, P[db][2] * SHARE * 4))          # what we can buy in 4h
                sold = int(min(buy_n * db // ds, sell_vol * SHARE * 4))  # what the market will take
                lim = buy_n
                gp = per_dose * sold * ds
                row = {"name": base.strip(), "buy_dose": db, "buy_id": ib, "buy": bb, "sell_dose": ds, "sell_id": isell,
                       "sell": ss, "per_dose": round(per_dose, 1), "per_buy": round(per_dose * db),
                       "limit": lim, "sells_4h": int(sold), "sell_vol_h": sell_vol, "gp_4h": round(gp),
                       "capital": bb * lim}
                if not best or row["gp_4h"] > best["gp_4h"]:
                    best = row
        if best and best["gp_4h"] >= 5000:
            out["decant"].append(best)
    out["decant"].sort(key=lambda r: -r["gp_4h"])
    out["decant"] = out["decant"][:40]

    # Herb cleaning and unfinished potions
    vial = px(227)[0] or 0
    for key, (clean, unf) in CLEAN_HERBS.items():
        g = by_name.get("Grimy " + key)
        c, u = by_name.get(clean), by_name.get(unf)
        if not (g and c and u):
            continue
        gb, _, gv, _ = px(g)
        cb, cs, cbv, cv = px(c)
        _, us, _, uv = px(u)
        if gb and cs and net(cs, c) - gb > 0:
            each = net(cs, c) - gb
            per_h = min(RATES["clean"], (mapping[g].get("limit") or 0) / 4, gv * SHARE, cv * SHARE)
            out["clean"].append({"name": "Grimy " + key + " → " + clean, "id": g, "out_id": c, "buy": gb, "sell": cs,
                                 "each": each, "limit": mapping[g].get("limit"), "per_h": round(per_h),
                                 "gp_h": round(each * per_h), "in_vol_h": gv, "out_vol_h": cv})
        if cb and us and net(us, u) - cb - vial > 0:
            each = net(us, u) - cb - vial
            per_h = min(RATES["unf"], (mapping[c].get("limit") or 0) / 4, cbv * SHARE, uv * SHARE)
            out["unf"].append({"name": clean + " + vial → " + unf, "id": c, "out_id": u, "buy": cb, "vial": vial,
                               "sell": us, "each": each, "limit": mapping[c].get("limit"), "per_h": round(per_h),
                               "gp_h": round(each * per_h), "in_vol_h": cbv, "out_vol_h": uv})
    out["clean"].sort(key=lambda r: -r["gp_h"])
    out["unf"].sort(key=lambda r: -r["gp_h"])
    try:
        sets_report(mapping, latest, hour, now, out)
    except Exception as e:  # sets must never break the other tabs
        print(f"sets report failed: {e}", file=sys.stderr)
        out["sets"] = []
    with open(os.path.join(DATA, "makers.json"), "w") as f:
        json.dump(out, f, separators=(",", ":"))


# ---- Item sets (GE clerk packs/unpacks for free) ----
def build_sets():
    S = {}
    for metal in ["Bronze", "Iron", "Steel", "Black", "Mithril", "Adamant", "Rune"]:
        for leg, legn in (("lg", "platelegs"), ("sk", "plateskirt")):
            S[f"{metal} armour set ({leg})" if metal == "Rune" else f"{metal} set ({leg})"] = [f"{metal} full helm", f"{metal} platebody", f"{metal} {legn}", f"{metal} kiteshield"]
            S[f"{metal} trimmed set ({leg})"] = [f"{metal} full helm (t)", f"{metal} platebody (t)", f"{metal} {legn} (t)", f"{metal} kiteshield (t)"]
            S[f"{metal} gold-trimmed set ({leg})"] = [f"{metal} full helm (g)", f"{metal} platebody (g)", f"{metal} {legn} (g)", f"{metal} kiteshield (g)"]
    for leg, legn in (("lg", "platelegs"), ("sk", "plateskirt")):
        S[f"Dragon armour set ({leg})"] = ["Dragon full helm", "Dragon platebody", f"Dragon {legn}", "Dragon kiteshield"]
        S[f"Gilded armour set ({leg})"] = ["Gilded full helm", "Gilded platebody", f"Gilded {legn}", "Gilded kiteshield"]
        for g in ["Guthix", "Saradomin", "Zamorak"]:
            S[f"{g} armour set ({leg})"] = [f"{g} full helm", f"{g} platebody", f"{g} {legn}", f"{g} kiteshield"]
        for g in ["Ancient", "Armadyl", "Bandos"]:
            S[f"{g} rune armour set ({leg})"] = [f"{g} full helm", f"{g} platebody", f"{g} {legn}", f"{g} kiteshield"]
    for c in ["Green", "Blue", "Red", "Black"]:
        S[f"{c} dragonhide set"] = [f"{c} d'hide vambraces", f"{c} d'hide chaps", f"{c} d'hide body"]
    S["Gilded dragonhide set"] = ["Gilded d'hide vambraces", "Gilded d'hide chaps", "Gilded d'hide body"]
    for g in ["Guthix", "Saradomin", "Zamorak", "Ancient", "Armadyl", "Bandos"]:
        S[f"{g} dragonhide set"] = [f"{g} coif", f"{g} d'hide body", f"{g} chaps", f"{g} bracers"]
    S["Ahrim's armour set"] = ["Ahrim's hood", "Ahrim's robetop", "Ahrim's robeskirt", "Ahrim's staff"]
    S["Dharok's armour set"] = ["Dharok's helm", "Dharok's platebody", "Dharok's platelegs", "Dharok's greataxe"]
    S["Guthan's armour set"] = ["Guthan's helm", "Guthan's platebody", "Guthan's chainskirt", "Guthan's warspear"]
    S["Karil's armour set"] = ["Karil's coif", "Karil's leathertop", "Karil's leatherskirt", "Karil's crossbow"]
    S["Torag's armour set"] = ["Torag's helm", "Torag's platebody", "Torag's platelegs", "Torag's hammers"]
    S["Verac's armour set"] = ["Verac's helm", "Verac's brassard", "Verac's plateskirt", "Verac's flail"]
    for c, suf in (("blue", ""), ("light", " (light)"), ("dark", " (dark)"), ("dusk", " (dusk)")):
        S[f"Mystic set ({c})"] = [f"Mystic hat{suf}", f"Mystic robe top{suf}", f"Mystic robe bottom{suf}", f"Mystic gloves{suf}", f"Mystic boots{suf}"]
    S["Spined armour set"] = ["Spined helm", "Spined body", "Spined chaps", "Spined gloves", "Spined boots"]
    S["Rock-shell armour set"] = ["Rock-shell helm", "Rock-shell plate", "Rock-shell legs", "Rock-shell gloves", "Rock-shell boots"]
    S["Skeletal armour set"] = ["Skeletal helm", "Skeletal top", "Skeletal bottoms", "Skeletal gloves", "Skeletal boots"]
    for mo in ["Blood", "Blue", "Eclipse"]:
        S[f"{mo} Moon armour set"] = [f"{mo} Moon helm", f"{mo} Moon chestplate", f"{mo} Moon tassets"]
    S["Obsidian armour set"] = ["Obsidian helmet", "Obsidian platebody", "Obsidian platelegs"]
    S["Justiciar armour set"] = ["Justiciar faceguard", "Justiciar chestguard", "Justiciar legguards"]
    S["Torva armour set"] = ["Torva full helm", "Torva platebody", "Torva platelegs"]
    S["Ancestral robes set"] = ["Ancestral hat", "Ancestral robe top", "Ancestral robe bottom"]
    S["Inquisitor's armour set"] = ["Inquisitor's great helm", "Inquisitor's hauberk", "Inquisitor's plateskirt"]
    S["Masori armour set (f)"] = ["Masori mask (f)", "Masori body (f)", "Masori chaps (f)"]
    S["Virtus armour set"] = ["Virtus mask", "Virtus robe top", "Virtus robe bottom"]
    S["Dagon'hai robes set"] = ["Dagon'hai hat", "Dagon'hai robe top", "Dagon'hai robe bottom"]
    S["Sunfire fanatic armour set"] = ["Sunfire fanatic helm", "Sunfire fanatic cuirass", "Sunfire fanatic chausses"]
    S["Oathplate armour set"] = ["Oathplate helm", "Oathplate chest", "Oathplate legs"]
    S["Bloodbark armour set"] = ["Bloodbark helm", "Bloodbark body", "Bloodbark legs", "Bloodbark gauntlets", "Bloodbark boots"]
    S["Swampbark armour set"] = ["Swampbark helm", "Swampbark body", "Swampbark legs", "Swampbark gauntlets", "Swampbark boots"]
    S["Dragonstone armour set"] = ["Dragonstone full helm", "Dragonstone platebody", "Dragonstone platelegs", "Dragonstone gauntlets", "Dragonstone boots"]
    S["Hueycoatl hide armour set"] = ["Hueycoatl hide coif", "Hueycoatl hide body", "Hueycoatl hide chaps", "Hueycoatl hide vambraces"]
    S["Dwarf cannon set"] = ["Cannon base", "Cannon stand", "Cannon barrels", "Cannon furnace"]
    S["Combat potion set"] = ["Attack potion(4)", "Strength potion(4)", "Defence potion(4)"]
    S["Super potion set"] = ["Super attack(4)", "Super strength(4)", "Super defence(4)"]
    return S


def sets_report(mapping, latest, hour, now, out):
    """Pack (buy pieces -> sell set) and unpack (buy set -> sell pieces) margins.
    Buys at the instant-buy price, sells at the instant-sell price after tax.
    Capped by buy limits and half the hourly volume on each side; sets whose
    piece total is far from the set price are skipped as a likely wrong recipe."""
    by_name = {v["name"]: k for k, v in mapping.items()}

    def px(i):
        L, h = latest.get(str(i), {}), hour.get(str(i), {})
        b = h.get("avgHighPrice") or L.get("high")
        s = h.get("avgLowPrice") or L.get("low")
        return (round(b) if b else None), (round(s) if s else None), \
            (h.get("highPriceVolume") or 0), (h.get("lowPriceVolume") or 0)

    rows = []
    for set_name, parts in build_sets().items():
        sid = by_name.get(set_name)
        pids = [by_name.get(p) for p in parts]
        if not sid or not all(pids):
            continue
        sb, ss, sbv, ssv = px(sid)
        P = [px(i) for i in pids]
        if not sb or not ss or not all(x[0] and x[1] for x in P):
            continue
        pieces_buy = sum(x[0] for x in P)
        pieces_sell_net = sum(x[1] - tax(x[1], i) for x, i in zip(P, pids))
        mid_set, mid_pieces = (sb + ss) / 2, sum((x[0] + x[1]) / 2 for x in P)
        if mid_pieces <= 0 or abs(mid_set - mid_pieces) / mid_pieces > 0.35:
            continue  # recipe probably wrong, or prices stale
        lims = [mapping[i].get("limit") or 0 for i in pids]
        slim = mapping[sid].get("limit") or 0
        pieces_buy_pat = sum(x[1] for x in P)                                   # patient: bid at the sellers' level
        pieces_sell_pat = sum(x[0] - tax(x[0], i) for x, i in zip(P, pids))     # patient: ask at the buyers' level
        cap = {"pack": min([slim or 10**9] + lims + [x[2] * 2 for x in P] + [ssv * 2]),
               "unpack": min([slim or 10**9] + [sbv * 2] + [x[3] * 2 for x in P])}
        calc = {"pack": (ss - tax(ss, sid) - pieces_buy, sb - tax(sb, sid) - pieces_buy_pat, pieces_buy, pieces_buy_pat),
                "unpack": (pieces_sell_net - sb, pieces_sell_pat - ss, sb, ss)}
        if sbv + ssv < 2 or any(x[2] + x[3] < 2 for x in P):
            continue  # no recent trades: prices are stale
        for mode, (inst, pat, cost, cost_pat) in calc.items():
            n = int(cap[mode])
            if n < 1:
                continue
            if pat <= 0 or pat / cost_pat < 0.015 or pat / cost_pat > 0.15:
                continue  # need >=1.5% even with patient offers; >15% is likely stale
            rows.append({"name": set_name, "mode": mode, "set_id": sid,
                         "each": round(inst), "each_patient": round(pat), "roi_patient": round(pat / cost_pat, 4),
                         "cost": cost, "cost_patient": cost_pat, "n_4h": n, "gp_4h": round(max(inst, 0) * n),
                         "gp_4h_patient": round(pat * n),
                         "set_buy": sb, "set_sell": ss,
                         "pieces": [{"name": nm, "id": i, "buy": x[0], "sell": x[1],
                                     "vol_h": (x[2] + x[3])} for nm, i, x in zip(parts, pids, P)],
                         "set_vol_h": sbv + ssv})
    rows.sort(key=lambda r: -r["gp_4h_patient"])
    out["sets"] = rows[:40]


def gp(n):
    return f"{n:,}" if isinstance(n, (int, float)) and n else "–"


def position_hint(p, high, low):
    """Plain-English status of one of our offers against the live market."""
    side, price, cost = p.get("side", "HOLD").upper(), p.get("price") or 0, p.get("cost") or 0
    if side == "BUY" and price and low:
        if low <= price:
            return "Filling: sellers at/below your price"
        return f"Waiting: sellers {100 * (low - price) / price:.1f}% above your buy"
    if side == "SELL" and price and high:
        be = round(cost / 0.98) if cost else 0
        note = f" · break-even {be:,}" if be else ""
        if be and price < be:
            note += " · ⚠️ BELOW break-even (deliberate exit?)"
        if high >= price:
            return "Filling: buyers at/above your price" + note
        return f"Above market: buyers {100 * (price - high) / price:.1f}% below your sell" + note
    return "Holding"


def positions_report(cfg, mapping, latest, hour, now):
    """Live status of every item we hold or have an offer on (config 'positions')."""
    out = []
    for p in cfg.get("positions", []):
        item_id = int(p["id"])
        L, v = latest.get(str(item_id), {}), hour.get(str(item_id), {})
        age = lambda t: round((now - t) / 60) if t else None
        high, low = L.get("high") or 0, L.get("low") or 0
        out.append({
            "id": item_id, "name": mapping.get(item_id, {}).get("name", str(item_id)),
            "side": p.get("side", "HOLD").upper(), "price": p.get("price") or 0,
            "qty": p.get("qty") or 0, "cost": p.get("cost") or 0,
            "high": high, "age_hi": age(L.get("highTime")),
            "low": low, "age_lo": age(L.get("lowTime")),
            "avg_hi": round(v.get("avgHighPrice") or 0), "avg_lo": round(v.get("avgLowPrice") or 0),
            "buys_h": v.get("highPriceVolume") or 0, "sells_h": v.get("lowPriceVolume") or 0,
            "hint": position_hint(p, high, low),
        })
    return out


def band_map(hours=6, min_points=6):
    """Steady band: median instasell / instabuy over the last N hours (from spark.json)."""
    path = os.path.join(DATA, "spark.json")
    out = {}
    try:
        with open(path) as f:
            series = json.load(f).get("series", {})
    except Exception:
        return out
    for k, pts in series.items():
        if not pts:
            continue
        cut = pts[-1][0] - hours * 3600
        win = [p for p in pts if p[0] >= cut]
        if len(win) < min_points:
            continue
        lows = sorted(p[1] for p in win)
        highs = sorted(p[2] for p in win)
        out[int(k)] = (lows[len(lows) // 2], highs[len(highs) // 2])
    return out


def trend_map(min_age_h=3):
    """% change of mid price over the stored window (>= min_age_h old), from spark.json."""
    path = os.path.join(DATA, "spark.json")
    out = {}
    try:
        with open(path) as f:
            series = json.load(f).get("series", {})
    except Exception:
        return out
    for k, pts in series.items():
        if len(pts) < 2 or pts[-1][0] - pts[0][0] < min_age_h * 3600:
            continue
        a = (pts[0][1] + pts[0][2]) / 2
        b = (pts[-1][1] + pts[-1][2]) / 2
        if a:
            out[int(k)] = round((b - a) / a, 4)
    return out


def save_sparks(rows, watch, latest, now):
    """Rolling 24h price history (one point per ~30 min) for current picks and positions."""
    path = os.path.join(DATA, "spark.json")
    store = {}
    if os.path.exists(path):
        try:
            with open(path) as f:
                store = json.load(f).get("series", {})
        except Exception:
            store = {}
    ids = {str(r["id"]) for r in rows} | {str(w["id"]) for w in watch}
    t = int(now)
    for i in ids:
        L = latest.get(i) or {}
        if not (L.get("high") and L.get("low")):
            continue
        pts = store.get(i, [])
        if not pts or t - pts[-1][0] >= 25 * 60:
            pts.append([t, L["low"], L["high"]])
        store[i] = [p for p in pts if t - p[0] <= 24 * 3600]
    store = {k: v for k, v in store.items() if v and t - v[-1][0] <= 24 * 3600}
    with open(path, "w") as f:
        json.dump({"updated": t, "series": store}, f, separators=(",", ":"))

def save_positions_history(watch):
    """Append our positions' live prices every run (capped), to see how they moved."""
    if not watch:
        return
    path = os.path.join(DATA, "positions_history.csv")
    fields = ["time_utc", "id", "name", "side", "price", "high", "low", "avg_hi", "avg_lo",
              "buys_h", "sells_h"]
    old = []
    if os.path.exists(path):
        with open(path) as f:
            old = list(csv.DictReader(f))
    t = datetime.now(timezone.utc).isoformat(timespec="seconds")
    new = [{"time_utc": t, **{k: w[k] for k in fields[1:]}} for w in watch]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows((old + new)[-20000:])


def save_hourly_snapshot(cfg, mapping, latest, hour):
    """Once per UTC hour, save every item's prices to data/snapshots/YYYY-MM-DD/HH.csv.gz."""
    import gzip
    import shutil
    now = datetime.now(timezone.utc)
    day_dir = os.path.join(DATA, "snapshots", now.strftime("%Y-%m-%d"))
    path = os.path.join(day_dir, now.strftime("%H") + ".csv.gz")
    if os.path.exists(path):
        return
    os.makedirs(day_dir, exist_ok=True)
    with gzip.open(path, "wt", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "name", "limit", "high", "highTime", "low", "lowTime",
                    "avg_hi_1h", "avg_lo_1h", "buys_1h", "sells_1h"])
        for id_str, L in latest.items():
            m, v = mapping.get(int(id_str), {}), hour.get(id_str, {})
            w.writerow([id_str, m.get("name", ""), m.get("limit", ""),
                        L.get("high"), L.get("highTime"), L.get("low"), L.get("lowTime"),
                        round(v["avgHighPrice"]) if v.get("avgHighPrice") else "",
                        round(v["avgLowPrice"]) if v.get("avgLowPrice") else "",
                        v.get("highPriceVolume", ""), v.get("lowPriceVolume", "")])
    # keep the last N days
    root = os.path.join(DATA, "snapshots")
    days = sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))
    for d in days[: -cfg.get("snapshotDays", 14)]:
        shutil.rmtree(os.path.join(root, d), ignore_errors=True)


def uk(ts):
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(UK).strftime("%H:%M")


def write_outputs(rows, passed, cfg, meta=None, error=None):
    now = datetime.now(timezone.utc)
    stamp_uk = now.astimezone(UK).strftime("%Y-%m-%d %H:%M")
    top = rows[: cfg["topN"]]
    meta = meta or {}
    lines = [
        "# GE Scanner – top candidates",
        "",
        f"**Updated:** {stamp_uk} UK time",
    ]
    if error:
        lines += ["", f"**⚠️ LAST SCAN FAILED:** {error}", ""]
    else:
        lines += [
            f"**Data:** newest trade {uk(meta['latest_ts'])} · volume window ends {uk(meta['window_end'])} "
            f"({meta['window_src']}) · **{passed}** items passed filters",
        ]
        for w in meta.get("warnings", []):
            lines.append(f"\n**⚠️ {w}**")
        if meta.get("watch"):
            lines += [
                "",
                "## Your positions (live)",
                "",
                "| Item | Your offer | Buyers paying (age) | Sellers taking (age) | 1h avg buy / sell | Status |",
                "|---|---|---|---|---|---|",
            ]
            for w in meta["watch"]:
                offer = f"{w['side']} {w['qty']} @ {gp(w['price'])}" if w["price"] else w["side"]
                lines.append(
                    f"| {w['name']} | {offer} | {gp(w['high'])} ({w['age_hi']}m) | {gp(w['low'])} ({w['age_lo']}m) | "
                    f"{gp(w['avg_hi'])} / {gp(w['avg_lo'])} | {w['hint']} |"
                )
            lines += ["", "## New candidates"]
        if meta.get("core"):
            core_lines = [
                "",
                "## Core picks (big positions, up to 18M each)",
                "",
                "| # | Item | Buy @ | Sell @ | Net/unit | ROI | Qty | Capital | Net if all fill | Exp. net/4h | Stop-loss | GP traded/h (thin side) |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|",
            ]
            for i, r in enumerate(meta["core"], 1):
                core_lines.append(
                    f"| {i} | {r['name']} | {gp(r['buy'])} | {gp(r['sell'])} | {gp(r['net'])} | {r['roi']*100:.1f}% | "
                    f"{r['qty']} | {gp(r['capital'])} | {gp(r['net_all'])} | {gp(r['expected'])} | {gp(r['stop'])} | {gp(r['hourly_value'])} |"
                )
            # place core picks before the general candidate list
            idx = lines.index("## New candidates") if "## New candidates" in lines else len(lines)
            lines[idx:idx] = core_lines + [""]
        lines += [
            "",
            "Screening only. Prices must be confirmed live before any offer.",
            "",
            "| # | Item | Buy @ | Sell @ | Net/unit | ROI | Max qty (4h limit) | Capital at max | Net at max | Exp. net/4h | GP traded/h (thin side) | Trades/h buy/sell | Flags |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for i, r in enumerate(top, 1):
            lines.append(
                f"| {i} | {r['name']} | {gp(r['buy'])} | {gp(r['sell'])} | {gp(r['net'])} | "
                f"{r['roi']*100:.1f}% | {r['qty']}{'' if r['limit'] else ' (no limit data)'} | {gp(r['capital'])} | {gp(r['net_all'])} | {gp(r['expected'])} | "
                f"{gp(min(r['sells_h'], r['buys_h']) * r['buy'])} | {r['buys_h']}/{r['sells_h']} | {r['flags']} |"
            )
        lines += [
            "",
            "Max qty = full 4h buy limit (sizing is decided at check-in, not here). Exp. net = net at max × likely fill share (10% of thin-side volume over 4h). "
            "Flags: MOVING = price >8% from the 1h average (dump/spike); "
            "WIDE_SPREAD = spread >3× normal; INVERTED = instabuy below instasell.",
        ]
    with open(os.path.join(DATA, "candidates.md"), "w") as f:
        f.write("\n".join(lines) + "\n")

    with open(os.path.join(DATA, "candidates.json"), "w") as f:
        json.dump({"updated_utc": now.isoformat(timespec="seconds"), "error": error,
                   "passed": passed, "meta": meta, "candidates": top}, f, indent=1)

    if error or meta.get("warnings"):
        return  # don't pollute history with failed or stale scans
    hist = os.path.join(DATA, "history.csv")
    fields = ["time_utc", "id", "name", "buy", "sell", "net", "roi", "qty", "expected",
              "sells_h", "buys_h", "flags"]
    old = []
    if os.path.exists(hist):
        with open(hist) as f:
            old = list(csv.DictReader(f))
    new = [{"time_utc": now.isoformat(timespec="seconds"), **{k: r[k] for k in fields[1:]}}
           for r in top if r["flags"] == "OK"][:15]
    keep = (old + new)[-cfg["historyRowsMax"]:]
    with open(hist, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(keep)


def main():
    cfg = load_config()
    os.makedirs(DATA, exist_ok=True)
    try:
        ua = cfg["userAgent"]
        mapping = load_mapping(ua)
        latest = fetch("/latest", ua)["data"]
        hour, window_end, src = last_hour(ua)
        now = time.time()

        # staleness checks: if the feed itself is behind, say so loudly
        latest_ts = max(max(v.get("highTime") or 0, v.get("lowTime") or 0) for v in latest.values())
        warnings = []
        if now - latest_ts > cfg["staleLatestMin"] * 60:
            warnings.append(f"STALE FEED: newest trade is {round((now - latest_ts) / 60)} min old")
        if now - window_end > cfg["staleWindowMin"] * 60:
            warnings.append(f"STALE VOLUME WINDOW: ends {round((now - window_end) / 60)} min ago")

        rows = scan(cfg, mapping, latest, hour, now)

        watch = positions_report(cfg, mapping, latest, hour, now)
        tr = trend_map()
        bands = band_map()
        for r in rows:
            r["trend"] = tr.get(r["id"])
            b = bands.get(r["id"])
            if b:
                blo, bhi = b
                bnet = bhi - blo - tax(bhi, r["id"])
                r["band_buy"], r["band_sell"], r["band_roi"] = blo, bhi, round(bnet / blo, 4) if blo else None
                # lesson L9: the margin must exist at the levels prices keep returning to, not just this hour
                if blo and bnet / blo < cfg.get("minBandRoi", 0.01) and r["flags"] == "OK":
                    r["flags"] = "NO_STEADY_MARGIN"
                elif blo and bnet / blo < cfg.get("minBandRoi", 0.01):
                    r["flags"] += " NO_STEADY_MARGIN"
        for w in watch:
            w["trend"] = tr.get(w["id"])
            side_vol = w["sells_h"] if w["side"] == "BUY" else w["buys_h"]
            w["fill_h"] = round(w["qty"] / max(0.05, side_vol * cfg.get("fillShare", 0.2)), 1) if w["qty"] else None
        save_positions_history(watch)
        save_hourly_snapshot(cfg, mapping, latest, hour)
        try:
            makers_report(mapping, latest, hour, now)
        except Exception as e:
            print(f"makers report failed: {e}", file=sys.stderr)
        try:
            herbs_report(latest, hour, now)
        except Exception as e:  # never let the herb page break the main scan
            print(f"herbs report failed: {e}", file=sys.stderr)
        save_sparks(rows[: cfg["topN"]], watch, latest, now)
        meta = {"latest_ts": latest_ts, "window_end": window_end, "window_src": src,
                "warnings": warnings, "watch": watch,
                "core": core_scan(cfg, mapping, latest, hour, now) if cfg.get("coreCapital") else [],
                "quick": quick_scan(cfg, mapping, latest, hour, now)}
        write_outputs(rows, len(rows), cfg, meta)
        print(f"OK: {len(rows)} passed; window {src} ends {uk(window_end)}; "
              f"warnings={warnings}; top: {[r['name'] for r in rows[:5]]}")
    except Exception as e:  # record the failure so it is visible in the repo
        write_outputs([], 0, cfg, error=f"{type(e).__name__}: {e}")
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)  # mark the Action run red too (results file is still committed)


if __name__ == "__main__":
    main()
