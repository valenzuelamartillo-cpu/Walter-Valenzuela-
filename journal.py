#!/usr/bin/env python3
"""Bitácora de práctica y cortacircuitos — Prompt Limpio v2 (§1, §3, §6, §8).

Persiste posiciones abiertas, historial cerrado y configuración en `practica.json`.
"""
from datetime import datetime, timezone
import json
import os
import threading
import time

import scanner

DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "practica.json")
_LOCK = threading.Lock()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _day_key(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts else _now_utc()
    return dt.strftime("%Y-%m-%d")


def _week_key(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts else _now_utc()
    iso = dt.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _default_state() -> dict:
    return {
        "initial_balance": 1000.0,
        "balance": 1000.0,
        "settings": dict(scanner.DEFAULT_SETTINGS),
        "open": [],
        "closed": [],
        "events": [],
    }


def _load() -> dict:
    if not os.path.exists(DATA_FILE):
        return _default_state()
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            st = json.load(f)
        base = _default_state()
        base.update(st)
        base["settings"] = {**scanner.DEFAULT_SETTINGS, **(st.get("settings") or {})}
        return base
    except Exception:
        return _default_state()


def _save(st: dict) -> None:
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_FILE)


def _effective_open_risk(pos: dict) -> float:
    """Si el stop ya está en break-even o ganancia, el riesgo nuevo es $0."""
    sgn = 1.0 if pos["direction"] == "LONG" else -1.0
    if sgn * (pos["stop"] - pos["entry"]) >= 0:
        return 0.0
    rem = pos["remaining_units"]
    dist = abs(pos["entry"] - pos["stop"])
    cost_u = pos["cost_per_unit"]
    return max(0.0, rem * (dist + cost_u))


def _period_pnl(closed: list, day_only: bool) -> float:
    key = _day_key() if day_only else _week_key()
    tot = 0.0
    for c in closed:
        ck = _day_key(c["closed_ts"]) if day_only else _week_key(c["closed_ts"])
        if ck == key:
            tot += float(c.get("net_pnl", 0.0))
    return round(tot, 2)


def _compute_stats(rows: list) -> dict:
    n = len(rows)
    if n == 0:
        return {
            "count": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
            "avg_win_r": 0.0, "avg_loss_r": 0.0, "expectancy_r": 0.0,
            "total_r": 0.0, "total_pnl": 0.0, "review_alert": False,
        }
    wins = [r for r in rows if r["net_pnl"] > 0]
    losses = [r for r in rows if r["net_pnl"] <= 0]
    wr = len(wins) / n
    avg_wr = sum(r["r_multiple"] for r in wins) / len(wins) if wins else 0.0
    avg_lr = abs(sum(r["r_multiple"] for r in losses) / len(losses)) if losses else 0.0
    exp_r = (wr * avg_wr) - ((1.0 - wr) * avg_lr)
    return {
        "count": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(wr * 100.0, 1),
        "avg_win_r": round(avg_wr, 2),
        "avg_loss_r": round(avg_lr, 2),
        "expectancy_r": round(exp_r, 3),
        "total_r": round(sum(r["r_multiple"] for r in rows), 2),
        "total_pnl": round(sum(r["net_pnl"] for r in rows), 2),
        "review_alert": n >= 20 and exp_r <= 0.0,
    }


def _check_limits(st: dict, inst_id: str, group: str, color: str, new_risk: float) -> tuple[bool, str]:
    cfg = st["settings"]
    if cfg.get("calendar_lock"):
        return False, "Ventana roja de calendario activa (§4)"
    daily_pnl = _period_pnl(st["closed"], day_only=True)
    weekly_pnl = _period_pnl(st["closed"], day_only=False)
    daily_loss = max(0.0, -daily_pnl)
    weekly_loss = max(0.0, -weekly_pnl)
    if daily_loss >= 20.0:
        return False, f"Cortacircuitos diario alcanzado (pérdida hoy ${daily_loss:.2f} ≥ $20)"
    if weekly_loss >= 50.0:
        return False, f"Cortacircuitos semanal alcanzado (pérdida semana ${weekly_loss:.2f} ≥ $50)"

    opens = st["open"]
    if len(opens) >= 5:
        return False, "Máximo 5 posiciones abiertas simultáneas"
    if any(p["instId"] == inst_id for p in opens):
        return False, f"Ya tienes una posición abierta en {inst_id}"
    same_group = sum(1 for p in opens if p.get("group") == group)
    if same_group >= 2:
        return False, f"Tope de correlación alcanzado en grupo '{group}' (máx 2)"

    af = sum(1 for p in opens if p["color"] == "amarilla_fuerte")
    ad = sum(1 for p in opens if p["color"] == "amarilla_debil")
    if color == "amarilla_fuerte" and af >= 2:
        return False, "Máximo 2 amarillas fuertes abiertas"
    if color == "amarilla_debil" and ad >= 2:
        return False, "Máximo 2 amarillas débiles abiertas"
    if color in ("amarilla_fuerte", "amarilla_debil") and (af + ad) >= 3:
        return False, "Máximo 3 amarillas en total (fuertes + débiles)"

    open_risk = sum(_effective_open_risk(p) for p in opens)
    if open_risk + daily_loss + new_risk > 20.0 + 0.05:
        avail = max(0.0, 20.0 - open_risk - daily_loss)
        return False, (
            f"Riesgo diario combinado superaría $20 (pérdida hoy ${daily_loss:.2f} + "
            f"riesgo abierto ${open_risk:.2f} + nueva ${new_risk:.2f}; disponible ${avail:.2f})"
        )
    return True, "OK"


def get_settings() -> dict:
    with _LOCK:
        return dict(_load()["settings"])


def update_settings(patch: dict) -> dict:
    allowed = {"calendar_lock", "strict_whale_gate", "fee_taker_pct", "slippage_pct", "max_spread_normal", "max_spread_warn"}
    with _LOCK:
        st = _load()
        for k, v in patch.items():
            if k not in allowed:
                continue
            if k in ("calendar_lock", "strict_whale_gate"):
                st["settings"][k] = bool(v)
            else:
                fv = float(v)
                if fv < 0:
                    raise ValueError(f"Valor inválido para {k}")
                st["settings"][k] = min(fv, 2.0)
        _save(st)
        return dict(st["settings"])


def get_portfolio(include_live: bool = True) -> dict:
    with _LOCK:
        st = _load()
    price_map = {}
    if include_live and st["open"]:
        try:
            for t in scanner.get_ranking(False, st["settings"]):
                price_map[t["instId"]] = t["last"]
        except Exception:
            pass

    now = time.time()
    open_view = []
    open_risk_eff = 0.0
    unrealized_total = 0.0
    for p in st["open"]:
        cur = price_map.get(p["instId"], p["entry"])
        sgn = 1.0 if p["direction"] == "LONG" else -1.0
        rem = p["remaining_units"]
        gross_u = sgn * (cur - p["entry"]) * rem
        # Subtract remaining estimated closing cost (entry cost already prorated)
        net_u = gross_u - (p["cost_per_unit"] * rem)
        eff_r = _effective_open_risk(p)
        open_risk_eff += eff_r
        unrealized_total += net_u
        age_h = (now - p["opened_ts"]) / 3600.0
        hit_hint = ""
        if sgn * (cur - p["stop"]) <= 0:
            hit_hint = "STOP"
        elif not p["tp1_hit"] and sgn * (cur - p["tp1"]) >= 0:
            hit_hint = "TP1"
        elif p["tp1_hit"] and not p["tp2_hit"] and sgn * (cur - p["tp2"]) >= 0:
            hit_hint = "TP2"
        elif p["tp2_hit"] and sgn * (cur - p["tp3"]) >= 0:
            hit_hint = "TP3"
        elif age_h >= 24.0 and not p["tp1_hit"]:
            hit_hint = "24H"
        open_view.append({
            **p,
            "current_price": cur,
            "unrealized_net": round(net_u, 2),
            "effective_risk": round(eff_r, 2),
            "age_hours": round(age_h, 1),
            "hit_hint": hit_hint,
        })

    daily_pnl = _period_pnl(st["closed"], day_only=True)
    weekly_pnl = _period_pnl(st["closed"], day_only=False)
    daily_loss = max(0.0, -daily_pnl)
    weekly_loss = max(0.0, -weekly_pnl)
    af = sum(1 for p in st["open"] if p["color"] == "amarilla_fuerte")
    ad = sum(1 for p in st["open"] if p["color"] == "amarilla_debil")

    closed = sorted(st["closed"], key=lambda x: -x["closed_ts"])
    return {
        "initial_balance": st["initial_balance"],
        "balance": round(st["balance"], 2),
        "equity_est": round(st["balance"] + unrealized_total, 2),
        "unrealized_net": round(unrealized_total, 2),
        "open_count": len(st["open"]),
        "amarillas_fuerte": af,
        "amarillas_debil": ad,
        "amarillas_total": af + ad,
        "open_risk_effective": round(open_risk_eff, 2),
        "daily_pnl": daily_pnl,
        "weekly_pnl": weekly_pnl,
        "daily_avail_risk": round(max(0.0, 20.0 - daily_loss - open_risk_eff), 2),
        "circuit_daily_tripped": daily_loss >= 20.0,
        "circuit_weekly_tripped": weekly_loss >= 50.0,
        "open": open_view,
        "closed": closed,
        "stats": {
            "total": _compute_stats(closed),
            "verde": _compute_stats([c for c in closed if c["color"] == "verde"]),
            "amarilla_fuerte": _compute_stats([c for c in closed if c["color"] == "amarilla_fuerte"]),
            "amarilla_debil": _compute_stats([c for c in closed if c["color"] == "amarilla_debil"]),
        },
        "settings": st["settings"],
        "events": st.get("events", [])[:30],
    }


def open_trade(inst_id: str, direction: str, note: str = "") -> dict:
    with _LOCK:
        st = _load()
        cfg = st["settings"]

    analysis = scanner.analyze_symbol(inst_id, cfg, force=False)
    ev = analysis["long"] if direction.upper() == "LONG" else analysis["short"]
    color = ev["color"]
    if color == "rojo":
        raise ValueError("La señal está en 🔴 ESPERA (no cumple puertas obligatorias). No se permite abrir.")

    sz = ev["sizing"]
    if not sz.get("ok"):
        raise ValueError(f"Tamaño inválido: {sz.get('reason', 'debajo del mínimo o liquidación cercana')}")

    with _LOCK:
        st = _load()
        ok, msg = _check_limits(st, analysis["instId"], analysis["group"], color, sz["risk_actual"])
        if not ok:
            raise ValueError(msg)

        now = time.time()
        pos = {
            "id": str(int(now * 1000)),
            "instId": analysis["instId"],
            "base": analysis["base"],
            "group": analysis["group"],
            "rank": analysis["rank"],
            "direction": ev["direction"],
            "color": color,
            "lever": sz["lever"],
            "entry": ev["entry"],
            "stop": ev["stop"],
            "initial_stop": ev["stop"],
            "tp1": ev["tp1"],
            "tp2": ev["tp2"],
            "tp3": ev["tp3"],
            "be_price": sz["be_price"],
            "units": sz["units"],
            "remaining_units": sz["units"],
            "exposure": sz["exposure"],
            "margin": sz["margin"],
            "risk_initial": sz["risk_actual"],
            "cost_per_unit": sz["cost_per_unit"],
            "cost_rt_usd": sz["cost_rt_usd"],
            "rr_tp1_net": sz["rr_tp1_net"],
            "rr_blended_net": sz["rr_blended_net"],
            "realized_net": 0.0,
            "tp1_hit": False,
            "tp2_hit": False,
            "opened_ts": now,
            "opened_str": scanner.iso_utc(now * 1000),
            "whale_status": analysis["whale_flow"]["status"],
            "cvd_snapshot": analysis["cvd"].get("last_delta_1h") if analysis["cvd"].get("ok") else None,
            "vol_ratio_1h": analysis["vol_ratio_1h"],
            "note": (note or "").strip()[:300],
        }
        st["open"].insert(0, pos)
        st["events"].insert(0, f"[{pos['opened_str']}] ¡PILA! ABIERTA {pos['direction']} {pos['base']} ({color}, {pos['lever']}X, riesgo ${pos['risk_initial']:.2f})")
        st["events"] = st["events"][:50]
        _save(st)
    return get_portfolio(True)


def _finalize_close(st: dict, pos: dict, exit_price: float, reason: str, now: float) -> None:
    sgn = 1.0 if pos["direction"] == "LONG" else -1.0
    rem = pos["remaining_units"]
    if rem > 0:
        leg_net = sgn * (exit_price - pos["entry"]) * rem - (pos["cost_per_unit"] * rem)
        pos["realized_net"] += leg_net
        st["balance"] = round(st["balance"] + leg_net, 4)
        pos["remaining_units"] = 0.0

    risk_init = max(0.01, float(pos["risk_initial"]))
    net_pnl = round(pos["realized_net"], 2)
    r_mult = round(net_pnl / risk_init, 3)

    closed = {
        "id": pos["id"],
        "instId": pos["instId"],
        "base": pos["base"],
        "group": pos["group"],
        "direction": pos["direction"],
        "color": pos["color"],
        "lever": pos["lever"],
        "entry": pos["entry"],
        "exit_price": round(exit_price, 6),
        "initial_stop": pos["initial_stop"],
        "risk_initial": pos["risk_initial"],
        "margin": pos["margin"],
        "exposure": pos["exposure"],
        "cost_rt_usd": pos["cost_rt_usd"],
        "net_pnl": net_pnl,
        "r_multiple": r_mult,
        "reason": reason,
        "tp1_hit": pos["tp1_hit"],
        "tp2_hit": pos["tp2_hit"],
        "opened_str": pos["opened_str"],
        "closed_ts": now,
        "closed_str": scanner.iso_utc(now * 1000),
        "whale_status": pos.get("whale_status", "SIN DATO VERIFICADO"),
        "note": pos.get("note", ""),
    }
    st["closed"].insert(0, closed)
    st["open"] = [x for x in st["open"] if x["id"] != pos["id"]]
    st["events"].insert(0, f"[{closed['closed_str']}] CERRADA {pos['direction']} {pos['base']} ({reason}) · Net ${net_pnl:+.2f} ({r_mult:+.2f}R)")
    st["events"] = st["events"][:50]


def trade_action(trade_id: str, action: str, custom_price: float | None = None) -> dict:
    act = action.lower().strip()
    now = time.time()
    with _LOCK:
        st = _load()
        pos = next((x for x in st["open"] if x["id"] == trade_id), None)
        if not pos:
            raise ValueError("Posición abierta no encontrada")

    # Fetch live price if needed
    live_px = custom_price
    if live_px is None and act in ("close", "close24h"):
        try:
            t = next((x for x in scanner.get_ranking(False, st["settings"]) if x["instId"] == pos["instId"]), None)
            live_px = t["last"] if t else pos["entry"]
        except Exception:
            live_px = pos["entry"]

    with _LOCK:
        st = _load()
        pos = next((x for x in st["open"] if x["id"] == trade_id), None)
        if not pos:
            raise ValueError("Posición abierta no encontrada")
        sgn = 1.0 if pos["direction"] == "LONG" else -1.0

        if act == "tp1":
            if pos["tp1_hit"]:
                raise ValueError("TP1 ya fue cobrado")
            leg_u = min(pos["remaining_units"], pos["units"] / 3.0)
            leg_net = sgn * (pos["tp1"] - pos["entry"]) * leg_u - (pos["cost_per_unit"] * leg_u)
            pos["realized_net"] += leg_net
            st["balance"] = round(st["balance"] + leg_net, 4)
            pos["remaining_units"] = max(0.0, pos["remaining_units"] - leg_u)
            pos["stop"] = pos["be_price"]
            pos["tp1_hit"] = True
            st["events"].insert(0, f"[{scanner.iso_utc(now*1000)}] TP1 {pos['base']} (+${leg_net:+.2f}) · stop movido a BE {pos['be_price']:.4g}")
        elif act == "tp2":
            if not pos["tp1_hit"]:
                raise ValueError("Primero cobra TP1 antes de TP2")
            if pos["tp2_hit"]:
                raise ValueError("TP2 ya fue cobrado")
            leg_u = min(pos["remaining_units"], pos["units"] / 3.0)
            leg_net = sgn * (pos["tp2"] - pos["entry"]) * leg_u - (pos["cost_per_unit"] * leg_u)
            pos["realized_net"] += leg_net
            st["balance"] = round(st["balance"] + leg_net, 4)
            pos["remaining_units"] = max(0.0, pos["remaining_units"] - leg_u)
            pos["stop"] = pos["tp1"]
            pos["tp2_hit"] = True
            st["events"].insert(0, f"[{scanner.iso_utc(now*1000)}] TP2 {pos['base']} (+${leg_net:+.2f}) · stop movido a TP1 {pos['tp1']:.4g}")
        elif act == "tp3":
            _finalize_close(st, pos, pos["tp3"], "TP3", now)
        elif act == "stop":
            _finalize_close(st, pos, pos["stop"], "STOP / BE", now)
        elif act == "close24h":
            _finalize_close(st, pos, float(live_px or pos["entry"]), "TIME-STOP 24H", now)
        elif act == "close":
            _finalize_close(st, pos, float(live_px or pos["entry"]), "CIERRE MANUAL", now)
        else:
            raise ValueError(f"Acción inválida: {act}")
        _save(st)
    return get_portfolio(True)


def reset_portfolio() -> dict:
    with _LOCK:
        st = _load()
        fresh = _default_state()
        fresh["settings"] = st["settings"]
        fresh["events"].append(f"[{scanner.iso_utc(time.time()*1000)}] Cuenta de práctica reiniciada a $1,000.00")
        _save(fresh)
    return get_portfolio(True)
