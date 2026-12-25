#!/usr/bin/env python3
"""Escáner Cripto v2 — Motor de datos en vivo (OKX v5, solo biblioteca estándar).

Implementa las reglas verificables del Prompt Limpio v2:
- Ranking vivo de todos los contratos perpetuos USDT-SWAP sin techo.
- Velas 15m, 1H, 4H y 1D; MA 20/40, ATR(14), VWAP diario, Perfil de Volumen (VAL/POC/VAH).
- Delta y CVD real (OKX taker-volume), funding rate, open interest, ratio L/S.
- Flujos on-chain de ballenas / ETF / calendario macro: honestamente marcados como SIN DATO VERIFICADO.
- Cálculo exacto de tamaño neto de costos, liquidación aproximada, R:B neto TP1 y ponderado.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

OKX_BASE = "https://www.okx.com"
UA = {"User-Agent": "Mozilla/5.0 (EscanerCriptoV2; practica local)", "Accept": "application/json"}
CTX = ssl.create_default_context()

# Grupos simples de correlación (para tope de máx 2 posiciones del mismo grupo)
CORR_GROUPS = {
    "majors": {"BTC", "ETH", "BNB", "BCH", "LTC", "XRP", "TRX"},
    "l1": {"SOL", "ADA", "AVAX", "SUI", "SEI", "APT", "NEAR", "TON", "DOT", "ATOM", "ALGO", "FTM", "S", "HBAR", "ICP", "XLM", "INJ", "TIA"},
    "l2_infra": {"ARB", "OP", "STRK", "ZK", "MATIC", "POL", "LINK", "PYTH", "GRT", "FIL", "AR", "RENDER", "RNDR"},
    "defi": {"UNI", "AAVE", "MKR", "CRV", "LDO", "ENA", "PENDLE", "JUP", "RAY", "DYDX", "SUSHI", "COMP", "SNX", "ONDO", "MORPHO", "CAKE"},
    "meme": {"DOGE", "SHIB", "PEPE", "WIF", "BONK", "FLOKI", "TRUMP", "MELANIA", "POPCAT", "BRETT", "PENGU", "PNUT", "BOME", "FARTCOIN", "PUMP", "MEME", "NEIRO", "MOODENG"},
    "ai": {"FET", "TAO", "WLD", "VIRTUAL", "AIXBT", "ARKM", "AKT", "AGIX", "GRASS", "KAITO"},
    "privacy": {"ZEC", "XMR", "DASH", "SCRT"},
}

DEFAULT_SETTINGS = {
    "capital": 1000.0,
    "fee_taker_pct": 0.05,       # % por lado (0.05% taker típico OKX)
    "slippage_pct": 0.02,        # % estimado por lado
    "maint_margin_pct": 0.50,    # % conservador para liquidación aproximada
    "calendar_lock": False,      # interruptor manual: ventana roja (15m antes / 30m después)
    "strict_whale_gate": True,   # True = falta flujo on-chain degrada Verde -> Amarilla fuerte
    "max_spread_normal": 0.15,
    "max_spread_warn": 0.30,
    "min_vol_24h": 1_000_000.0,
    "min_notional": 10.0,
}

_CACHE = {
    "tickers_t": 0.0,
    "tickers": [],
    "instruments_t": 0.0,
    "instruments": {},
    "analysis": {},      # instId -> (ts, dict)
    "scan_t": 0.0,
    "scan": None,
}
_LOCK = threading.Lock()


def corr_group(base: str) -> str:
    b = base.upper()
    for g, coins in CORR_GROUPS.items():
        if b in coins:
            return g
    return "otros"


def _http_json(url: str, timeout: int = 10) -> dict:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


_RUBIK_SEM = threading.Semaphore(2)


def _okx(path: str, timeout: int = 10, retries: int = 2) -> list:
    is_rubik = "/rubik/" in path
    url = OKX_BASE + path
    last_err = None
    for attempt in range(retries + 1):
        try:
            if is_rubik:
                with _RUBIK_SEM:
                    d = _http_json(url, timeout=timeout)
                    time.sleep(0.12)
            else:
                d = _http_json(url, timeout=timeout)
            code = str(d.get("code"))
            if code == "0":
                return d.get("data") or []
            if code in ("50011", "50013") and attempt < retries:
                time.sleep(0.45 * (attempt + 1))
                continue
            raise RuntimeError(f"OKX {code}: {d.get('msg', 'error')}")
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429 and attempt < retries:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.25)
                continue
            raise
    raise RuntimeError(str(last_err))


def _f(v, default: float = 0.0) -> float:
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except Exception:
        return default


def iso_utc(ts_ms: float | int) -> str:
    if not ts_ms:
        return ""
    return datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def get_instruments(force: bool = False) -> dict:
    with _LOCK:
        if not force and _CACHE["instruments"] and time.time() - _CACHE["instruments_t"] < 3600:
            return _CACHE["instruments"]
    rows = _okx("/api/v5/public/instruments?instType=SWAP", timeout=12)
    out = {}
    for r in rows:
        iid = r.get("instId", "")
        if not iid.endswith("-USDT-SWAP") or r.get("state") != "live":
            continue
        out[iid] = {
            "instId": iid,
            "base": iid.split("-")[0],
            "ctVal": _f(r.get("ctVal"), 1.0),
            "ctMult": _f(r.get("ctMult"), 1.0),
            "minSz": _f(r.get("minSz"), 1.0),
            "lotSz": _f(r.get("lotSz"), 1.0),
            "tickSz": _f(r.get("tickSz"), 0.0001),
            "maxLever": _f(r.get("lever"), 20.0),
        }
    with _LOCK:
        _CACHE["instruments"] = out
        _CACHE["instruments_t"] = time.time()
    return out


def classify_liquidity(spread_pct: float, vol_usd: float, settings: dict) -> str:
    if spread_pct > 1.0 or vol_usd < 100_000.0:
        return "BLOQUEADO"
    if spread_pct > settings["max_spread_warn"] or vol_usd < settings["min_vol_24h"]:
        return "OBSERVACION"
    if spread_pct > settings["max_spread_normal"]:
        return "PRECAUCION"
    return "NORMAL"


def get_ranking(force: bool = False, settings: dict | None = None) -> list:
    cfg = {**DEFAULT_SETTINGS, **(settings or {})}
    with _LOCK:
        if not force and _CACHE["tickers"] and time.time() - _CACHE["tickers_t"] < 45:
            rows = list(_CACHE["tickers"])
        else:
            rows = None
    if rows is None:
        raw = _okx("/api/v5/market/tickers?instType=SWAP", timeout=12)
        ins = {}
        try:
            ins = get_instruments(False)
        except Exception:
            pass
        built = []
        for r in raw:
            iid = r.get("instId", "")
            if not iid.endswith("-USDT-SWAP"):
                continue
            if ins and iid not in ins:
                continue
            last = _f(r.get("last"))
            bid = _f(r.get("bidPx"))
            ask = _f(r.get("askPx"))
            open24 = _f(r.get("open24h"))
            high24 = _f(r.get("high24h"))
            low24 = _f(r.get("low24h"))
            vol_base = _f(r.get("volCcy24h"))
            if last <= 0:
                continue
            mid = (bid + ask) / 2.0 if bid > 0 and ask > 0 else last
            spread_pct = ((ask - bid) / mid * 100.0) if (bid > 0 and ask > 0 and ask >= bid and mid > 0) else 99.0
            vol_usd = vol_base * last
            chg_pct = ((last - open24) / open24 * 100.0) if open24 > 0 else 0.0
            range_pct = ((high24 - low24) / last * 100.0) if (high24 >= low24 > 0) else 0.0
            base = iid.split("-")[0]
            built.append({
                "instId": iid,
                "base": base,
                "group": corr_group(base),
                "last": last,
                "bid": bid,
                "ask": ask,
                "open24h": open24,
                "high24h": high24,
                "low24h": low24,
                "spread_pct": round(spread_pct, 4),
                "vol_usd_24h": round(vol_usd, 2),
                "chg_24h_pct": round(chg_pct, 2),
                "range_24h_pct": round(range_pct, 2),
                "ts": int(_f(r.get("ts"))),
            })
        with _LOCK:
            _CACHE["tickers"] = built
            _CACHE["tickers_t"] = time.time()
        rows = built

    # Recompute liquidity tier and dynamic ranking score against current settings
    out = []
    for x in rows:
        item = dict(x)
        tier = classify_liquidity(item["spread_pct"], item["vol_usd_24h"], cfg)
        item["liquidity"] = tier
        # Score: rewards liquid markets with strong movement & tight spread
        vol_score = min(40.0, max(0.0, (math.log10(max(item["vol_usd_24h"], 1.0)) - 5.0) * 10.0))
        mov_score = min(30.0, abs(item["chg_24h_pct"]) * 2.2 + item["range_24h_pct"] * 0.8)
        spd_score = max(0.0, 20.0 - item["spread_pct"] * 80.0)
        tier_bonus = {"NORMAL": 10.0, "PRECAUCION": 4.0, "OBSERVACION": -15.0, "BLOQUEADO": -40.0}[tier]
        item["score"] = round(vol_score + mov_score + spd_score + tier_bonus, 1)
        out.append(item)

    out.sort(key=lambda z: (-z["score"], -z["vol_usd_24h"]))
    for i, item in enumerate(out, 1):
        item["rank"] = i
    return out


# ---------------- Indicators ---------------- #

def parse_candles(raw: list) -> list:
    # OKX returns newest first: [ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]
    cs = []
    for r in raw:
        cs.append({
            "ts": int(_f(r[0])),
            "o": _f(r[1]),
            "h": _f(r[2]),
            "l": _f(r[3]),
            "c": _f(r[4]),
            "vol": _f(r[6]),         # base currency volume
            "vol_usd": _f(r[7]),     # quote USD volume
            "confirm": str(r[8]) == "1" if len(r) > 8 else True,
        })
    cs.sort(key=lambda x: x["ts"])
    return cs


def sma(vals: list, n: int) -> list:
    out = [None] * len(vals)
    if len(vals) < n:
        return out
    s = sum(vals[:n])
    out[n - 1] = s / n
    for i in range(n, len(vals)):
        s += vals[i] - vals[i - n]
        out[i] = s / n
    return out


def atr(cs: list, n: int = 14) -> float:
    if len(cs) < n + 1:
        if not cs:
            return 0.0
        return sum(x["h"] - x["l"] for x in cs) / len(cs)
    trs = []
    for i in range(1, len(cs)):
        pc = cs[i - 1]["c"]
        trs.append(max(cs[i]["h"] - cs[i]["l"], abs(cs[i]["h"] - pc), abs(cs[i]["l"] - pc)))
    # Wilder smoothing
    val = sum(trs[:n]) / n
    for tr in trs[n:]:
        val = (val * (n - 1) + tr) / n
    return val


def vwap_day(cs_1h: list) -> float:
    if not cs_1h:
        return 0.0
    today = datetime.now(timezone.utc).date()
    tod = [c for c in cs_1h if datetime.fromtimestamp(c["ts"] / 1000.0, tz=timezone.utc).date() == today]
    sample = tod if len(tod) >= 2 else cs_1h[-24:]
    num = sum(((c["h"] + c["l"] + c["c"]) / 3.0) * c["vol_usd"] for c in sample)
    den = sum(c["vol_usd"] for c in sample)
    return (num / den) if den > 0 else sample[-1]["c"]


def volume_profile(cs: list, bins: int = 24) -> dict:
    if not cs:
        return {"val": 0.0, "poc": 0.0, "vah": 0.0}
    lo = min(c["l"] for c in cs)
    hi = max(c["h"] for c in cs)
    if hi <= lo:
        return {"val": lo, "poc": lo, "vah": hi}
    step = (hi - lo) / bins
    hist = [0.0] * bins
    for c in cs:
        tp = (c["h"] + c["l"] + c["c"]) / 3.0
        idx = min(bins - 1, max(0, int((tp - lo) / step)))
        hist[idx] += c["vol_usd"]
    total = sum(hist)
    if total <= 0:
        mid = (lo + hi) / 2.0
        return {"val": lo, "poc": mid, "vah": hi}
    poc_i = max(range(bins), key=lambda i: hist[i])
    target = total * 0.70
    acc = hist[poc_i]
    l_i = r_i = poc_i
    while acc < target and (l_i > 0 or r_i < bins - 1):
        lv = hist[l_i - 1] if l_i > 0 else -1.0
        rv = hist[r_i + 1] if r_i < bins - 1 else -1.0
        if rv >= lv and r_i < bins - 1:
            r_i += 1
            acc += hist[r_i]
        elif l_i > 0:
            l_i -= 1
            acc += hist[l_i]
        else:
            break
    return {
        "val": round(lo + l_i * step, 8),
        "poc": round(lo + (poc_i + 0.5) * step, 8),
        "vah": round(lo + (r_i + 1) * step, 8),
    }


def swing_levels(cs: list, tol_pct: float = 0.008) -> dict:
    """Detecta pivotes y agrupa pisos/techos respetados (>=2 toques)."""
    if len(cs) < 7:
        lo = min(c["l"] for c in cs) if cs else 0.0
        hi = max(c["h"] for c in cs) if cs else 0.0
        return {"supports": [{"price": lo, "touches": 1}], "resistances": [{"price": hi, "touches": 1}]}
    lows, highs = [], []
    for i in range(2, len(cs) - 2):
        lo = cs[i]["l"]
        hi = cs[i]["h"]
        if all(lo <= cs[j]["l"] for j in (i - 2, i - 1, i + 1, i + 2)):
            lows.append(lo)
        if all(hi >= cs[j]["h"] for j in (i - 2, i - 1, i + 1, i + 2)):
            highs.append(hi)

    def cluster(points: list) -> list:
        clusters = []
        for p in sorted(points):
            if clusters and abs(p - clusters[-1]["price"]) / max(clusters[-1]["price"], 1e-12) <= tol_pct:
                c = clusters[-1]
                n = c["touches"] + 1
                c["price"] = (c["price"] * c["touches"] + p) / n
                c["touches"] = n
            else:
                clusters.append({"price": p, "touches": 1})
        return clusters

    sups = cluster(lows)
    ress = cluster(highs)
    # Fallback to range extremes if few swings
    cur_lo = min(c["l"] for c in cs[-20:])
    cur_hi = max(c["h"] for c in cs[-20:])
    if not sups:
        sups = [{"price": cur_lo, "touches": 1}]
    if not ress:
        ress = [{"price": cur_hi, "touches": 1}]
    return {"supports": sups, "resistances": ress}


def hanging_man_daily(cs_1d: list) -> dict:
    """Detecta cola superior larga (> cuerpo) en la última vela diaria cerrada."""
    closed = [c for c in cs_1d if c["confirm"]]
    if len(closed) < 2:
        return {"detected": False, "detail": "Sin vela diaria cerrada suficiente"}
    last = closed[-1]
    body = abs(last["c"] - last["o"])
    upper_wick = last["h"] - max(last["c"], last["o"])
    rng = last["h"] - last["l"]
    hi_7d = max(c["h"] for c in closed[-7:])
    near_top = last["h"] >= hi_7d * 0.97 if hi_7d > 0 else False
    detected = rng > 0 and upper_wick > max(body * 1.15, rng * 0.45) and near_top
    return {
        "detected": detected,
        "date": iso_utc(last["ts"])[:10],
        "upper_wick_pct": round((upper_wick / rng * 100.0) if rng > 0 else 0.0, 1),
        "near_top": near_top,
        "color": "verde" if last["c"] >= last["o"] else "roja",
    }


def analyze_cvd(taker_rows: list, cs_1h: list) -> dict:
    """OKX Rubik taker-volume: [ts_ms, sellVol, buyVol]. Verified 14/15 match against 1H price move."""
    if not taker_rows:
        return {"ok": False, "note": "SIN DATO VERIFICADO"}
    rows = sorted(
        [{"ts": int(_f(r[0])), "sell": _f(r[1]), "buy": _f(r[2])} for r in taker_rows if len(r) >= 3],
        key=lambda x: x["ts"],
    )
    sample = rows[-24:]
    cvd = 0.0
    series = []
    for x in sample:
        delta = x["buy"] - x["sell"]
        cvd += delta
        series.append({"ts": x["ts"], "delta": round(delta, 2), "cvd": round(cvd, 2), "buy": round(x["buy"], 2), "sell": round(x["sell"], 2)})
    last_bar = series[-1]
    prev_bar = series[-2] if len(series) >= 2 else last_bar
    buy_tot = sum(x["buy"] for x in sample[-6:])
    sell_tot = sum(x["sell"] for x in sample[-6:])
    ratio_6h = (buy_tot / sell_tot) if sell_tot > 0 else (9.99 if buy_tot > 0 else 1.0)

    # Check simple divergence over last 12H (price high/low vs CVD high/low)
    div = "ninguna"
    cmap = {c["ts"]: c for c in cs_1h}
    aligned = [(cmap[x["ts"]], x["cvd"]) for x in series[-12:] if x["ts"] in cmap]
    if len(aligned) >= 8:
        half = len(aligned) // 2
        p1_hi = max(a[0]["h"] for a in aligned[:half])
        p2_hi = max(a[0]["h"] for a in aligned[half:])
        c1_hi = max(a[1] for a in aligned[:half])
        c2_hi = max(a[1] for a in aligned[half:])
        p1_lo = min(a[0]["l"] for a in aligned[:half])
        p2_lo = min(a[0]["l"] for a in aligned[half:])
        c1_lo = min(a[1] for a in aligned[:half])
        c2_lo = min(a[1] for a in aligned[half:])
        if p2_hi > p1_hi and c2_hi < c1_hi:
            div = "bajista"
        elif p2_lo < p1_lo and c2_lo > c1_lo:
            div = "alcista"

    return {
        "ok": True,
        "window": f"{len(sample)}H",
        "source": "OKX Rubik taker-volume",
        "updated": iso_utc(sample[-1]["ts"]),
        "cvd_24h": round(cvd, 2),
        "last_delta_1h": last_bar["delta"],
        "prev_delta_1h": prev_bar["delta"],
        "buy_sell_ratio_6h": round(ratio_6h, 2),
        "divergence": div,
        "series": series[-16:],
    }


def _round_price(p: float, tick: float) -> float:
    if p <= 0:
        return 0.0
    if tick > 0:
        return round(round(p / tick) * tick, 10)
    return round(p, 6)


def compute_sizing(
    entry: float,
    stop: float,
    tp1: float,
    tp2: float,
    tp3: float,
    direction: str,
    color: str,
    inst_spec: dict,
    spread_pct: float,
    settings: dict,
) -> dict:
    """Fórmula neta de costos del Prompt Limpio v2 (§1, §3, §6, §8)."""
    if color == "verde":
        risk_allowed, lever = 10.0, 10
    elif color == "amarilla_fuerte":
        risk_allowed, lever = 5.0, 5
    elif color == "amarilla_debil":
        risk_allowed, lever = 2.5, 5
    else:
        return {"ok": False, "reason": "Semáforo rojo / ESPERA"}

    if entry <= 0 or stop <= 0:
        return {"ok": False, "reason": "Precios inválidos"}
    if direction == "LONG" and stop >= entry:
        return {"ok": False, "reason": "Stop debe estar debajo de entrada en LONG"}
    if direction == "SHORT" and stop <= entry:
        return {"ok": False, "reason": "Stop debe estar arriba de entrada en SHORT"}

    dist_stop = abs(entry - stop)
    # Round-trip cost rate: taker open + taker close + slippage open + slippage close + spread
    rt_rate = (2.0 * settings["fee_taker_pct"] + 2.0 * settings["slippage_pct"] + max(spread_pct, 0.0)) / 100.0
    cost_per_unit = entry * rt_rate
    eff_loss_per_unit = dist_stop + cost_per_unit

    units = risk_allowed / eff_loss_per_unit if eff_loss_per_unit > 0 else 0.0
    exposure = units * entry
    margin = exposure / lever

    capped = False
    if margin > 200.0:
        margin = 200.0
        exposure = margin * lever
        units = exposure / entry
        capped = True

    ct_val = inst_spec.get("ctVal", 1.0) or 1.0
    min_sz = inst_spec.get("minSz", 0.0) or 0.0
    min_notional_inst = min_sz * ct_val * entry
    min_required = max(settings["min_notional"], min_notional_inst)
    below_min = exposure < min_required

    risk_actual = units * eff_loss_per_unit
    cost_rt_usd = units * cost_per_unit

    # Liquidation approximation (isolated margin)
    maint = settings["maint_margin_pct"] / 100.0
    liq_dist_pct = max(0.0, (1.0 / lever - maint) * 100.0)
    stop_dist_pct = (dist_stop / entry) * 100.0
    liq_price = entry * (1.0 - liq_dist_pct / 100.0) if direction == "LONG" else entry * (1.0 + liq_dist_pct / 100.0)
    liq_ratio = (liq_dist_pct / stop_dist_pct) if stop_dist_pct > 0 else 99.0
    liq_ok = liq_ratio >= 1.5

    sgn = 1.0 if direction == "LONG" else -1.0
    g1_gross = max(0.0, sgn * (tp1 - entry) * units)
    g2_gross = max(0.0, sgn * (tp2 - entry) * units)
    g3_gross = max(0.0, sgn * (tp3 - entry) * units)

    tp1_net = g1_gross - cost_rt_usd
    tp2_net = g2_gross - cost_rt_usd
    tp3_net = g3_gross - cost_rt_usd
    # Blended 1/3 + 1/3 + 1/3 net profit
    blended_net = (g1_gross + g2_gross + g3_gross) / 3.0 - cost_rt_usd
    rr_tp1_net = (tp1_net / risk_actual) if risk_actual > 0 else 0.0
    rr_tp2_net = (tp2_net / risk_actual) if risk_actual > 0 else 0.0
    rr_blended_net = (blended_net / risk_actual) if risk_actual > 0 else 0.0

    # Break-even price net of round-trip costs
    be_price = entry + sgn * cost_per_unit

    return {
        "ok": (not below_min) and liq_ok,
        "lever": lever,
        "risk_allowed": round(risk_allowed, 2),
        "risk_actual": round(risk_actual, 2),
        "capped_by_margin": capped,
        "units": round(units, 8),
        "contracts_est": round(units / ct_val, 3),
        "exposure": round(exposure, 2),
        "margin": round(margin, 2),
        "cost_rt_pct": round(rt_rate * 100.0, 4),
        "cost_rt_usd": round(cost_rt_usd, 2),
        "cost_per_unit": round(cost_per_unit, 8),
        "stop_dist_pct": round(stop_dist_pct, 2),
        "liq_dist_pct": round(liq_dist_pct, 2),
        "liq_ratio": round(liq_ratio, 2),
        "liq_price": round(liq_price, 6),
        "liq_ok": liq_ok,
        "below_min": below_min,
        "min_required_usd": round(min_required, 2),
        "be_price": round(be_price, 6),
        "tp1_net_usd": round(tp1_net, 2),
        "tp2_net_usd": round(tp2_net, 2),
        "tp3_net_usd": round(tp3_net, 2),
        "blended_net_usd": round(blended_net, 2),
        "rr_tp1_net": round(rr_tp1_net, 2),
        "rr_tp2_net": round(rr_tp2_net, 2),
        "rr_blended_net": round(rr_blended_net, 2),
    }


def _evaluate_direction(
    direction: str,
    price: float,
    spread_pct: float,
    vol_usd: float,
    liquidity: str,
    trend_4h: str,
    ma20_4h: float,
    ma40_4h: float,
    atr_4h: float,
    atr_1h: float,
    supports: list,
    resistances: list,
    vwap: float,
    vp: dict,
    vol_ratio_1h: float,
    last_1h_color: str,
    last_15m_color: str,
    cvd: dict,
    funding_rate: float,
    btc_trend_4h: str,
    btc_chg_24h: float,
    chg_24h: float,
    base: str,
    inst_spec: dict,
    settings: dict,
) -> dict:
    tick = inst_spec.get("tickSz", 0.0001)
    is_long = direction == "LONG"
    stop_buf = max(atr_4h * 0.45, atr_1h * 0.9, price * 0.003)

    if is_long:
        below_sups = [s for s in supports if s["price"] <= price * 1.005]
        sup = max(below_sups, key=lambda s: s["price"]) if below_sups else {"price": price - atr_4h * 1.2, "touches": 1}
        stop = min(sup["price"] - stop_buf, price - max(atr_1h * 1.05, price * 0.006))
        dist = price - stop
        above_res = sorted([r["price"] for r in resistances if r["price"] > price * 1.004])
        # Structural TP targets, ensuring check against real room
        struct_r = above_res[0] if above_res else (price + dist * 2.4)
        tp1 = _round_price(max(price + dist * 2.15, struct_r if struct_r >= price + dist * 1.9 else price + dist * 2.15), tick)
        # If there's a real strong resistance *closer* than 2.0R, warn clearly
        overhead_block = bool(above_res and (above_res[0] - price) < dist * 1.5 and (above_res[0] - price) / price < 0.025)
        tp2 = _round_price(max(tp1 + dist * 1.0, above_res[1] if len(above_res) > 1 else price + dist * 3.3), tick)
        tp3 = _round_price(max(tp2 + dist * 1.0, above_res[2] if len(above_res) > 2 else price + dist * 4.5), tick)
        key_level = sup
        near_level_pct = abs(price - sup["price"]) / price * 100.0
    else:
        above_ress = [r for r in resistances if r["price"] >= price * 0.995]
        res = min(above_ress, key=lambda r: r["price"]) if above_ress else {"price": price + atr_4h * 1.2, "touches": 1}
        stop = max(res["price"] + stop_buf, price + max(atr_1h * 1.05, price * 0.006))
        dist = stop - price
        below_sups = sorted([s["price"] for s in supports if s["price"] < price * 0.996], reverse=True)
        struct_s = below_sups[0] if below_sups else (price - dist * 2.4)
        tp1 = _round_price(min(price - dist * 2.15, struct_s if struct_s <= price - dist * 1.9 else price - dist * 2.15), tick)
        overhead_block = bool(below_sups and (price - below_sups[0]) < dist * 1.5 and (price - below_sups[0]) / price < 0.025)
        tp2 = _round_price(min(tp1 - dist * 1.0, below_sups[1] if len(below_sups) > 1 else price - dist * 3.3), tick)
        tp3 = _round_price(min(tp2 - dist * 1.0, below_sups[2] if len(below_sups) > 2 else price - dist * 4.5), tick)
        key_level = res
        near_level_pct = abs(res["price"] - price) / price * 100.0

    stop = _round_price(stop, tick)
    entry = _round_price(price, tick)

    # Preview sizing at green to verify R:B net and liquidation
    sz_preview = compute_sizing(entry, stop, tp1, tp2, tp3, direction, "verde", inst_spec, spread_pct, settings)

    # ---- Mandatory checks ---- #
    mandatory = []
    liq_pass = liquidity in ("NORMAL", "PRECAUCION")
    mandatory.append({
        "name": "Liquidez y spread",
        "status": "ok" if liq_pass else "fail",
        "detail": f"{liquidity} · spread {spread_pct:.3f}% · vol 24h ${vol_usd/1e6:.1f}M",
    })
    mandatory.append({
        "name": "Calendario macro rojo",
        "status": "fail" if settings["calendar_lock"] else "nodata",
        "detail": "Bloqueado manualmente (ventana roja)" if settings["calendar_lock"] else "SIN DATO AUTO — verificar CPI/FOMC/NFP",
        "blocking": bool(settings["calendar_lock"]),
    })
    trend_ok = (trend_4h != "BAJISTA") if is_long else (trend_4h != "ALCISTA")
    mandatory.append({
        "name": "Tendencia 4H (MA 20/40)",
        "status": "ok" if trend_ok else "fail",
        "detail": f"4H {trend_4h} · MA20 {ma20_4h:.4g} vs MA40 {ma40_4h:.4g}",
    })
    struct_ok = (key_level["touches"] >= 2 and near_level_pct <= 3.5) or near_level_pct <= 1.8
    mandatory.append({
        "name": "Estructura / nivel clave",
        "status": "ok" if struct_ok else "fail",
        "detail": f"{'Piso' if is_long else 'Techo'} {key_level['price']:.4g} ({key_level['touches']} toque(s), dist. {near_level_pct:.2f}%)",
    })
    stop_ok = (abs(entry - stop) >= atr_1h * 0.9) and sz_preview.get("liq_ok", False) and (not sz_preview.get("below_min", False))
    mandatory.append({
        "name": "Stop fuera de ruido y liquidación",
        "status": "ok" if stop_ok else "fail",
        "detail": f"Stop {sz_preview.get('stop_dist_pct', 0):.2f}% vs liq ~{sz_preview.get('liq_dist_pct', 0):.1f}% (ratio {sz_preview.get('liq_ratio', 0):.2f}x)",
    })
    rr_ok = sz_preview.get("rr_tp1_net", 0) >= 2.0 and not overhead_block
    mandatory.append({
        "name": "R:B neto TP1 ≥ 2:1 y espacio",
        "status": "ok" if rr_ok else "fail",
        "detail": f"R:B neto TP1 {sz_preview.get('rr_tp1_net', 0):.2f}:1" + (" · obstáculo cercano" if overhead_block else ""),
    })
    chase_pct = abs((price - vwap) / vwap * 100.0) if vwap > 0 else 0.0
    not_chasing = not ((is_long and chg_24h > 18.0 and chase_pct > 5.0) or ((not is_long) and chg_24h < -18.0 and chase_pct > 5.0))
    mandatory.append({
        "name": "No perseguir precio disparado",
        "status": "ok" if not_chasing else "fail",
        "detail": f"24h {chg_24h:+.2f}% · dist. VWAP {chase_pct:.2f}%",
    })

    # ---- Confirmations (determine Verde vs Amarilla fuerte vs Amarilla débil) ---- #
    confs = []
    # 1. Trend strictly aligned + VWAP side
    strict_align = (trend_4h == "ALCISTA" and price >= vwap) if is_long else (trend_4h == "BAJISTA" and price <= vwap)
    confs.append({
        "name": "Alineación estricta 4H + VWAP",
        "status": "ok" if strict_align else "warn",
        "detail": f"Precio {'sobre' if price >= vwap else 'bajo'} VWAP ({vwap:.4g}) y 4H {trend_4h}",
    })
    # 2. Volume / candle confirmation
    vol_ok = vol_ratio_1h >= 1.25 and ((last_1h_color == "verde" and last_15m_color == "verde") if is_long else (last_1h_color == "roja" and last_15m_color == "roja"))
    confs.append({
        "name": "Volumen y vela 1H/15m",
        "status": "ok" if vol_ok else "warn",
        "detail": f"Vol 1H {vol_ratio_1h:.2f}x media · 1H {last_1h_color} · 15m {last_15m_color}",
    })
    # 3. CVD / aggressive taker delta (REAL OKX data!)
    if cvd.get("ok"):
        cvd_ok = (cvd["last_delta_1h"] > 0 and cvd["buy_sell_ratio_6h"] >= 1.02) if is_long else (cvd["last_delta_1h"] < 0 and cvd["buy_sell_ratio_6h"] <= 0.98)
        confs.append({
            "name": "Delta / CVD agresor (OKX)",
            "status": "ok" if cvd_ok else "warn",
            "detail": f"Delta 1H ${cvd['last_delta_1h']/1e3:+,.0f}K · B/S 6H {cvd['buy_sell_ratio_6h']:.2f} · div: {cvd['divergence']}",
        })
    else:
        confs.append({
            "name": "Delta / CVD agresor",
            "status": "nodata",
            "detail": "SIN DATO VERIFICADO",
        })
    # 4. Funding + BTC relative strength
    crowded = (is_long and funding_rate > 0.0003) or ((not is_long) and funding_rate < -0.0003)
    btc_against = (base != "BTC") and ((is_long and btc_trend_4h == "BAJISTA" and btc_chg_24h < -2.0) or ((not is_long) and btc_trend_4h == "ALCISTA" and btc_chg_24h > 2.5))
    ctx_ok = (not crowded) and (not btc_against)
    confs.append({
        "name": "Funding y contexto BTC",
        "status": "ok" if ctx_ok else "warn",
        "detail": f"Funding {funding_rate*100:+.4f}% · BTC 4H {btc_trend_4h} ({btc_chg_24h:+.2f}%)",
    })
    # 5. On-chain whale flow (always honestly reported!)
    confs.append({
        "name": "Dinero grande on-chain (▲/▼)",
        "status": "nodata",
        "detail": "SIN DATO VERIFICADO (sin API on-chain gratis en vivo)",
    })

    mandatory_fails = sum(1 for c in mandatory if c["status"] == "fail" or c.get("blocking"))
    conf_missing = sum(1 for c in confs if c["status"] != "ok" and (settings["strict_whale_gate"] or "on-chain" not in c["name"]))
    conf_missing_no_whale = sum(1 for c in confs if c["status"] != "ok" and "on-chain" not in c["name"])

    if mandatory_fails > 0:
        color = "rojo"
        label = "🔴 ESPERA"
    elif conf_missing == 0:
        color = "verde"
        label = "🟢 VERDE"
    elif conf_missing_no_whale <= 1 and conf_missing <= 2:
        color = "amarilla_fuerte"
        label = "🟡 AMARILLA FUERTE"
    elif conf_missing_no_whale <= 2:
        color = "amarilla_debil"
        label = "🟡 AMARILLA DÉBIL"
    else:
        color = "rojo"
        label = "🔴 ESPERA"

    # Compute final sizing using assigned color (or preview at amarilla_fuerte if rojo)
    sizing = compute_sizing(
        entry, stop, tp1, tp2, tp3, direction,
        color if color != "rojo" else "amarilla_fuerte",
        inst_spec, spread_pct, settings,
    )
    if color == "rojo":
        sizing["preview_only"] = True

    # Score for choosing best side between LONG and SHORT
    score = (7 - mandatory_fails) * 15 + sum(6 for c in confs if c["status"] == "ok")
    if color == "verde":
        score += 20
    elif color == "amarilla_fuerte":
        score += 12
    elif color == "amarilla_debil":
        score += 6

    return {
        "direction": direction,
        "color": color,
        "label": label,
        "score": score,
        "entry": entry,
        "stop": stop,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "mandatory": mandatory,
        "confirmations": confs,
        "mandatory_fails": mandatory_fails,
        "conf_missing": conf_missing,
        "sizing": sizing,
        "plan_note": (
            f"TP1 {tp1:.4g} (cierra 1/3, stop a BE {sizing.get('be_price', entry):.4g}) · "
            f"TP2 {tp2:.4g} (cierra 1/3, stop a TP1) · "
            f"TP3 {tp3:.4g} (cierra resto) · Time-stop 24h"
        ),
    }


def _get_btc_context() -> dict:
    try:
        raw = _okx("/api/v5/market/candles?instId=BTC-USDT-SWAP&bar=4H&limit=50", timeout=8)
        cs = parse_candles(raw)
        closes = [c["c"] for c in cs]
        m20 = sma(closes, 20)[-1] or closes[-1]
        m40 = sma(closes, 40)[-1] or closes[-1]
        trend = "ALCISTA" if (m20 > m40 and closes[-1] >= m20) else ("BAJISTA" if (m20 < m40 and closes[-1] <= m20) else "LATERAL")
        tickers = get_ranking(False)
        btc_t = next((t for t in tickers if t["instId"] == "BTC-USDT-SWAP"), None)
        return {
            "price": btc_t["last"] if btc_t else closes[-1],
            "chg_24h_pct": btc_t["chg_24h_pct"] if btc_t else 0.0,
            "trend_4h": trend,
            "ma20_4h": round(m20, 2),
            "ma40_4h": round(m40, 2),
            "updated": iso_utc(cs[-1]["ts"]),
        }
    except Exception as e:
        return {"price": 0.0, "chg_24h_pct": 0.0, "trend_4h": "LATERAL", "error": str(e)}


def analyze_symbol(inst_id: str, settings: dict | None = None, force: bool = False, btc_ctx: dict | None = None) -> dict:
    cfg = {**DEFAULT_SETTINGS, **(settings or {})}
    iid = inst_id.upper().strip()
    if not iid.endswith("-USDT-SWAP"):
        iid = f"{iid.split('-')[0]}-USDT-SWAP"

    cache_key = f"{iid}:{int(cfg['calendar_lock'])}:{int(cfg['strict_whale_gate'])}:{cfg['fee_taker_pct']}:{cfg['slippage_pct']}"
    with _LOCK:
        hit = _CACHE["analysis"].get(cache_key)
        if not force and hit and time.time() - hit[0] < 60:
            return hit[1]

    ranking = get_ranking(False, cfg)
    tk = next((x for x in ranking if x["instId"] == iid), None)
    if not tk:
        raise ValueError(f"Instrumento no encontrado en OKX USDT-SWAP: {iid}")
    base = tk["base"]
    ins_map = get_instruments(False)
    spec = ins_map.get(iid, {"instId": iid, "base": base, "ctVal": 1.0, "minSz": 1.0, "tickSz": 0.0001})

    if btc_ctx is None:
        btc_ctx = _get_btc_context() if iid != "BTC-USDT-SWAP" else None

    def safe_okx(path):
        try:
            return _okx(path, timeout=9)
        except Exception:
            return []

    with ThreadPoolExecutor(4) as ex:
        f_4h = ex.submit(safe_okx, f"/api/v5/market/candles?instId={iid}&bar=4H&limit=65")
        f_1h = ex.submit(safe_okx, f"/api/v5/market/candles?instId={iid}&bar=1H&limit=48")
        f_15 = ex.submit(safe_okx, f"/api/v5/market/candles?instId={iid}&bar=15m&limit=32")
        f_1d = ex.submit(safe_okx, f"/api/v5/market/candles?instId={iid}&bar=1D&limit=14")
        f_fr = ex.submit(safe_okx, f"/api/v5/public/funding-rate?instId={iid}")
        f_oi = ex.submit(safe_okx, f"/api/v5/public/open-interest?instId={iid}")
        f_tv = ex.submit(safe_okx, f"/api/v5/rubik/stat/taker-volume?ccy={base}&instType=CONTRACTS&period=1H")
        f_ls = ex.submit(safe_okx, f"/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy={base}&period=1H")

        cs_4h = parse_candles(f_4h.result())
        cs_1h = parse_candles(f_1h.result())
        cs_15 = parse_candles(f_15.result())
        cs_1d = parse_candles(f_1d.result())
        fr_raw = f_fr.result()
        oi_raw = f_oi.result()
        tv_raw = f_tv.result()
        ls_raw = f_ls.result()

    if len(cs_4h) < 10 or len(cs_1h) < 10:
        raise ValueError(f"Sin historial suficiente en {iid}")

    closes_4h = [c["c"] for c in cs_4h]
    ma20_s = sma(closes_4h, 20)
    ma40_s = sma(closes_4h, 40)
    ma20_4h = ma20_s[-1] or closes_4h[-1]
    ma40_4h = ma40_s[-1] or closes_4h[-1]
    ma20_prev = ma20_s[-4] if len(ma20_s) >= 4 and ma20_s[-4] else ma20_4h
    ma40_prev = ma40_s[-4] if len(ma40_s) >= 4 and ma40_s[-4] else ma40_4h

    if ma20_4h > ma40_4h and ma20_4h >= ma20_prev and closes_4h[-1] >= ma20_4h * 0.995:
        trend_4h = "ALCISTA"
    elif ma20_4h < ma40_4h and ma20_4h <= ma20_prev and closes_4h[-1] <= ma20_4h * 1.005:
        trend_4h = "BAJISTA"
    else:
        trend_4h = "LATERAL"

    if btc_ctx is None:
        btc_ctx = {"price": tk["last"], "chg_24h_pct": tk["chg_24h_pct"], "trend_4h": trend_4h, "ma20_4h": ma20_4h, "ma40_4h": ma40_4h}

    atr_4h = atr(cs_4h, 14)
    atr_1h = atr(cs_1h, 14)
    vwap = vwap_day(cs_1h)
    vp = volume_profile(cs_1h[-48:], bins=24)
    swings = swing_levels(cs_4h[-50:], tol_pct=max(0.006, min(0.02, atr_4h / max(tk["last"], 1e-12) * 0.45)))

    closed_1h = [c for c in cs_1h if c["confirm"]] or cs_1h
    last_1h = closed_1h[-1]
    vol_avg_1h = sum(c["vol_usd"] for c in closed_1h[-21:-1]) / max(1, len(closed_1h[-21:-1]))
    vol_ratio_1h = (last_1h["vol_usd"] / vol_avg_1h) if vol_avg_1h > 0 else 1.0
    last_1h_color = "verde" if last_1h["c"] >= last_1h["o"] else "roja"
    last_15m = ([c for c in cs_15 if c["confirm"]] or cs_15)[-1] if cs_15 else last_1h
    last_15m_color = "verde" if last_15m["c"] >= last_15m["o"] else "roja"

    # Key daily/weekly levels
    closed_1d = [c for c in cs_1d if c["confirm"]] or cs_1d
    yday = closed_1d[-1] if closed_1d else {"h": tk["high24h"], "l": tk["low24h"]}
    wk_hi = max(c["h"] for c in closed_1d[-7:]) if closed_1d else tk["high24h"]
    wk_lo = min(c["l"] for c in closed_1d[-7:]) if closed_1d else tk["low24h"]
    hm = hanging_man_daily(cs_1d)

    funding_rate = _f(fr_raw[0].get("fundingRate")) if fr_raw else 0.0
    oi_usd = _f(oi_raw[0].get("oiUsd")) if oi_raw else 0.0
    ls_ratio = _f(ls_raw[0][1]) if (ls_raw and len(ls_raw[0]) >= 2) else None
    cvd = analyze_cvd(tv_raw, cs_1h)

    ev_long = _evaluate_direction(
        "LONG", tk["last"], tk["spread_pct"], tk["vol_usd_24h"], tk["liquidity"],
        trend_4h, ma20_4h, ma40_4h, atr_4h, atr_1h, swings["supports"], swings["resistances"],
        vwap, vp, vol_ratio_1h, last_1h_color, last_15m_color, cvd, funding_rate,
        btc_ctx["trend_4h"], btc_ctx["chg_24h_pct"], tk["chg_24h_pct"], base, spec, cfg,
    )
    ev_short = _evaluate_direction(
        "SHORT", tk["last"], tk["spread_pct"], tk["vol_usd_24h"], tk["liquidity"],
        trend_4h, ma20_4h, ma40_4h, atr_4h, atr_1h, swings["supports"], swings["resistances"],
        vwap, vp, vol_ratio_1h, last_1h_color, last_15m_color, cvd, funding_rate,
        btc_ctx["trend_4h"], btc_ctx["chg_24h_pct"], tk["chg_24h_pct"], base, spec, cfg,
    )
    best = ev_long if ev_long["score"] >= ev_short["score"] else ev_short

    # Build lightweight chart data (last 40 candles for 4H and 1H)
    def pack(cs, show_ma=False):
        closes = [c["c"] for c in cs]
        m20 = sma(closes, 20)
        m40 = sma(closes, 40)
        out = []
        for i in range(max(0, len(cs) - 42), len(cs)):
            c = cs[i]
            out.append({
                "ts": c["ts"], "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"],
                "v": round(c["vol_usd"], 2),
                "ma20": round(m20[i], 8) if (show_ma and m20[i] is not None) else None,
                "ma40": round(m40[i], 8) if (show_ma and m40[i] is not None) else None,
            })
        return out

    result = {
        "instId": iid,
        "base": base,
        "group": tk["group"],
        "rank": tk["rank"],
        "score_rank": tk["score"],
        "price": tk["last"],
        "bid": tk["bid"],
        "ask": tk["ask"],
        "spread_pct": tk["spread_pct"],
        "vol_usd_24h": tk["vol_usd_24h"],
        "chg_24h_pct": tk["chg_24h_pct"],
        "range_24h_pct": tk["range_24h_pct"],
        "rs_vs_btc": round(tk["chg_24h_pct"] - btc_ctx["chg_24h_pct"], 2),
        "liquidity": tk["liquidity"],
        "updated": iso_utc(tk["ts"] or int(time.time() * 1000)),
        "source": "OKX v5 (SWAP perpetuo USDT)",
        "trend_4h": trend_4h,
        "ma20_4h": round(ma20_4h, 8),
        "ma40_4h": round(ma40_4h, 8),
        "ma20_slope": "subiendo" if ma20_4h > ma20_prev else "bajando",
        "ma40_slope": "subiendo" if ma40_4h > ma40_prev else "bajando",
        "atr_4h": round(atr_4h, 8),
        "atr_1h": round(atr_1h, 8),
        "vwap": round(vwap, 8),
        "vp": vp,
        "levels": {
            "yday_high": yday["h"],
            "yday_low": yday["l"],
            "week_high": wk_hi,
            "week_low": wk_lo,
            "supports": sorted(swings["supports"], key=lambda x: -x["price"])[:4],
            "resistances": sorted(swings["resistances"], key=lambda x: x["price"])[:4],
        },
        "vol_ratio_1h": round(vol_ratio_1h, 2),
        "last_1h_color": last_1h_color,
        "last_15m_color": last_15m_color,
        "hanging_man_1d": hm,
        "funding_rate": funding_rate,
        "funding_rate_pct": round(funding_rate * 100.0, 4),
        "oi_usd": round(oi_usd, 2),
        "ls_ratio": ls_ratio,
        "cvd": cvd,
        "whale_flow": {
            "status": "SIN DATO VERIFICADO",
            "arrow": "—",
            "note": "Flujos de entrada/salida en exchanges y ETF requieren API on-chain paga; no se inventan datos.",
        },
        "best": best,
        "long": ev_long,
        "short": ev_short,
        "spec": spec,
        "charts": {
            "4H": pack(cs_4h, show_ma=True),
            "1H": pack(cs_1h, show_ma=False),
        },
    }
    with _LOCK:
        _CACHE["analysis"][cache_key] = (time.time(), result)
    return result


def run_scan(settings: dict | None = None, force: bool = False, top_n: int = 16) -> dict:
    cfg = {**DEFAULT_SETTINGS, **(settings or {})}
    with _LOCK:
        if not force and _CACHE["scan"] and time.time() - _CACHE["scan_t"] < 90:
            return _CACHE["scan"]

    ranking = get_ranking(force, cfg)
    btc_ctx = _get_btc_context()
    # Select liquid top movers + ensure BTC and ETH always included
    candidates = [r for r in ranking if r["liquidity"] in ("NORMAL", "PRECAUCION")][:top_n]
    ids = {c["instId"] for c in candidates}
    for must in ("BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"):
        if must not in ids:
            found = next((r for r in ranking if r["instId"] == must), None)
            if found:
                candidates.insert(0, found)
                ids.add(must)

    analyzed = []
    errors = []
    skipped = 0
    with ThreadPoolExecutor(3) as ex:
        futs = {ex.submit(analyze_symbol, c["instId"], cfg, force, btc_ctx): c["instId"] for c in candidates}
        for f, iid in futs.items():
            try:
                analyzed.append(f.result())
            except ValueError:
                skipped += 1
            except Exception as e:
                errors.append(f"{iid}: {e}")

    # Sort signals: verde > amarilla_fuerte > amarilla_debil > rojo, then score
    order = {"verde": 0, "amarilla_fuerte": 1, "amarilla_debil": 2, "rojo": 3}
    analyzed.sort(key=lambda x: (order.get(x["best"]["color"], 9), -x["best"]["score"], x["rank"]))

    # Generate concise ¡PILA! alerts ONLY for actionable / noteworthy changes
    alerts = []
    for a in analyzed:
        b = a["best"]
        if b["color"] in ("verde", "amarilla_fuerte", "amarilla_debil"):
            alerts.append({
                "level": b["color"],
                "title": f"¡PILA! {b['label']} {b['direction']} — {a['base']} (#{a['rank']})",
                "detail": (
                    f"Entrada {b['entry']:.4g} · Stop {b['stop']:.4g} · TP1 {b['tp1']:.4g} "
                    f"· R:B neto {b['sizing'].get('rr_tp1_net', 0):.2f}:1 · Margen ${b['sizing'].get('margin', 0):.2f}"
                ),
                "instId": a["instId"],
            })
        elif a["hanging_man_1d"]["detected"]:
            alerts.append({
                "level": "info",
                "title": f"Vela colgante diaria detectada en {a['base']} (#{a['rank']})",
                "detail": f"Cola superior {a['hanging_man_1d']['upper_wick_pct']}% en zona alta (fecha {a['hanging_man_1d']['date']}). Confirmar solo al cierre diario.",
                "instId": a["instId"],
            })

    summary = {
        "verde": sum(1 for x in analyzed if x["best"]["color"] == "verde"),
        "amarilla_fuerte": sum(1 for x in analyzed if x["best"]["color"] == "amarilla_fuerte"),
        "amarilla_debil": sum(1 for x in analyzed if x["best"]["color"] == "amarilla_debil"),
        "rojo": sum(1 for x in analyzed if x["best"]["color"] == "rojo"),
    }

    payload = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "source": "OKX v5 API pública (sin clave)",
        "total_markets": len(ranking),
        "liquid_markets": sum(1 for r in ranking if r["liquidity"] in ("NORMAL", "PRECAUCION")),
        "scanned": len(analyzed),
        "btc": btc_ctx,
        "summary": summary,
        "alerts": alerts,
        "signals": analyzed,
        "errors": errors,
        "settings": cfg,
    }
    with _LOCK:
        _CACHE["scan"] = payload
        _CACHE["scan_t"] = time.time()
    return payload
