"""Kira 2 — cassure 4h style Turtle, achats seulement (logique pure, sans réseau).

Règles (identiques au backtest) :
  - filtres : la dernière bougie 4h fermée clôture au-dessus de l'EMA 200, et ATR(20) >= 0,8 x ATR(100)
    (pas de cassure quand le marché est anormalement calme) ;
  - entrée : ordre stop au plus haut des 40 dernières bougies 4h fermées ;
  - stop initial : 1,5 x ATR(20) sous l'entrée ;
  - ajout : une 2e position de même taille à +0,5 ATR, puis stop des deux à 1,5 ATR sous ce 2e prix ;
  - break-even : stop au prix d'entrée dès que le prix a avancé de 1 R ;
  - sortie : stop remonté au plus bas des 30 dernières bougies (jamais redescendu) ;
  - taille : risque = R% x (ATR100 / ATR20)^1,5 du capital ;
  - maximum 3 marchés en position en même temps : une cassure qui arrive quand 3 marchés sont déjà
    en position est ignorée, et ce marché attend que ce trade « fantôme » se termine (comme le backtest).
"""
from bisect import bisect_right
from datetime import timedelta

import numpy as np
import pandas as pd

N, M, K, EMA_LEN, UNITS, ADD_STEP, BE_R, VOL_EXP, W_MAX, MAX_OPEN = 40, 30, 1.5, 200, 2, 0.5, 1.0, 1.5, 3.0, 3
EXPAND = 0.8                     # ATR(20) / ATR(100) minimum pour accepter une cassure
BAR = timedelta(hours=4)
EPS = 1e-12


def prep(T, O, H, L, C):
    """Indicateurs, calculés exactement comme dans le backtest."""
    O, H, L, C = (np.asarray(x, dtype=float) for x in (O, H, L, C))
    prevC = np.concatenate([[C[0]], C[:-1]])
    tr = np.maximum(H - L, np.maximum(np.abs(H - prevC), np.abs(L - prevC)))
    return {"T": list(T), "O": O, "H": H, "L": L, "C": C,
            "A": pd.Series(tr).ewm(alpha=1 / 20, adjust=False).mean().values,
            "A100": pd.Series(tr).ewm(alpha=1 / 100, adjust=False).mean().values,
            "E": pd.Series(C).ewm(span=EMA_LEN, adjust=False).mean().values}


def kind(comment):
    return (comment or "")[:2]


def meta(comment):
    out = {}
    for part in (comment or "").split("|")[1:]:
        k, _, v = part.partition("=")
        try:
            out[k] = float(v)
        except ValueError:
            pass
    return out


def lo(b, j):
    return float(b["L"][max(0, j - M + 1):j + 1].min())


def entry_index(b, n, t):
    """Indice de la bougie 4h qui contient l'heure t ; n si c'est la bougie en cours (pas encore fermée)."""
    idx = bisect_right(b["T"], t, 0, n) - 1
    if idx == n - 1 and t >= b["T"][n - 1] + BAR:
        return n
    return max(idx, 0)


def update_virtual(v, b, j):
    """Fait avancer d'une bougie fermée (j) un trade ignoré à cause du maximum de 3 positions."""
    O, H, L = b["O"][j], b["H"][j], b["L"][j]
    if v.get("t0") is None and v.get("after") is not None and j > 0 and b["T"][j - 1] == v["after"]:
        v["t0"] = b["T"][j]
    if v.get("t0") == b["T"][j]:                    # bougie d'entrée
        if L <= v["stop"]:
            return None
        v["stop"] = max(v["stop"], lo(b, j))
        return v
    if O <= v["stop"] or L <= v["stop"]:
        return None
    while v["u"] < UNITS and H >= v["last"] + ADD_STEP * v["atr"]:
        px = max(v["last"] + ADD_STEP * v["atr"], O)
        v["u"] += 1; v["last"] = px; v["stop"] = max(v["stop"], px - K * v["atr"])
    v["hh"] = max(v["hh"], H)
    new = max(v["stop"], lo(b, j))
    if v["hh"] >= v["e0"] + BE_R * v["dist"]:
        new = max(new, v["e0"])
    v["stop"] = new
    return v


def step(bars, trades, orders, asks, nav, risk_pct, st, halted=False, max_open=MAX_OPEN):
    """Un passage du robot (toutes les heures).

    bars   {marché: prep(...)} (bougies 4h fermées seulement)
    trades [{id, inst, units, price, sl, time, comment}]   (trades du robot ouverts chez le courtier)
    orders [{id, inst, price, comment}]                       (ordres en attente du robot)
    asks   {marché: (prix demandé, valeur en $ du compte d'une unité de devise de cotation)}
    st     état persistant {marché: {...}} (modifié sur place)
    Retourne (actions, messages). Actions :
      ("cancel", order_id) | ("set_sl", trade_id, prix) | ("close", trade_id, raison) |
      ("entry", marché, "A1"/"A2", unités, niveau, distance_stop, expiration ou None, commentaire, au_marché)
    """
    acts, msgs = [], []
    real = {a: [t for t in trades if t["inst"] == a] for a in bars}
    ords = {a: [o for o in orders if o["inst"] == a] for a in bars}
    cands = []
    for a, b in bars.items():
        n = b.get("n", len(b["T"]))
        if n < max(N, M, 120) + 2:
            msgs.append(f"{a}: pas assez de bougies ({n})")
            continue
        Tl = b["T"][n - 1]
        S = st.setdefault(a, {"tl": None, "ent": "none", "virt": None})
        new_bar = S["tl"] != Tl
        if new_bar:
            k0 = n - 1 if S["tl"] is None else bisect_right(b["T"], S["tl"], 0, n)
            for j in range(max(k0, N + 1), n):
                status = S["ent"] if j == k0 else "none"
                v = S["virt"]
                if v is not None:
                    v = update_virtual(v, b, j)
                elif (status == "blocked" and not real[a] and b["C"][j - 1] > b["E"][j - 1]
                      and b["A"][j - 1] >= EXPAND * b["A100"][j - 1]
                      and b["H"][j] > b["H"][j - N:j].max()):
                    lvl = float(b["H"][j - N:j].max()); e0 = max(lvl, float(b["O"][j])); atr = float(b["A"][j - 1])
                    v = {"t0": b["T"][j], "e0": e0, "dist": K * atr, "atr": atr, "stop": e0 - K * atr,
                         "hh": float(b["H"][j]), "u": 1, "last": e0}
                    v = update_virtual(v, b, j)
                    msgs.append(f"{a}: cassure ignorée (déjà {max_open} positions), le marché attend la fin de ce trade")
                S["virt"] = v
            S["tl"] = Tl; S["ent"] = "none"
        tr = real[a]
        a1o = [o for o in ords[a] if kind(o["comment"]) == "A1"]
        a2o = [o for o in ords[a] if kind(o["comment"]) == "A2"]
        if tr:                                                       # ---- position ouverte
            S["ent"] = "inpos"
            acts += [("cancel", o["id"]) for o in a1o]
            t1s = sorted((t for t in tr if kind(t["comment"]) == "A1"), key=lambda t: t["time"])
            t2s = [t for t in tr if kind(t["comment"]) == "A2"]
            if not t1s:
                acts += [("close", t["id"], "ajout sans position de départ") for t in tr]
                acts += [("cancel", o["id"]) for o in a2o]
                continue
            t1 = t1s[0]; m = meta(t1["comment"]); e0 = t1["price"]
            d, at = m.get("d", 0.0), m.get("a", 0.0)
            idx = entry_index(b, n, t1["time"])
            sls = [t["sl"] for t in tr if t["sl"] is not None]
            new = max(sls) if sls else e0 - d
            if idx <= n - 1:
                new = max(new, lo(b, n - 1))
                if idx < n - 1 and b["H"][idx:n].max() >= e0 + BE_R * d:
                    new = max(new, e0)
            for t2 in t2s:
                new = max(new, t2["price"] - K * at)
            for t in tr:
                if t["sl"] is None or new > t["sl"] + EPS:
                    acts.append(("set_sl", t["id"], new))
            if len(t1s) + len(t2s) < UNITS and idx <= n - 1 and not a2o and not halted and at > 0:
                lvl = e0 + ADD_STEP * at
                acts.append(("entry", a, "A2", abs(t1["units"]), lvl, K * at, None,
                             f"A2|d={d:.10g}|a={at:.10g}", asks[a][0] >= lvl))
            continue
        acts += [("cancel", o["id"]) for o in a2o]                   # ---- pas de position
        if S["virt"] is not None or halted:
            acts += [("cancel", o["id"]) for o in a1o]
            continue
        trend = b["C"][n - 1] > b["E"][n - 1] and b["A"][n - 1] >= EXPAND * b["A100"][n - 1]
        lvl = float(b["H"][n - N:n].max()); atr = float(b["A"][n - 1])
        if new_bar:
            acts += [("cancel", o["id"]) for o in a1o]
            if trend:
                cands.append((a, lvl, atr, float(b["A100"][n - 1]), True, Tl))
        else:
            if S["ent"] == "placed" and not a1o:
                S["ent"] = "done"                   # ordre exécuté (puis stoppé) ou expiré : pas de 2e entrée sur cette bougie
            elif S["ent"] == "placed":
                cands.append((a, lvl, atr, float(b["A100"][n - 1]), None, Tl))      # ordre déjà en place
            elif S["ent"] == "blocked" and trend and asks[a][0] < lvl:
                cands.append((a, lvl, atr, float(b["A100"][n - 1]), False, Tl))

    open_now = sorted({t["inst"] for t in trades if kind(t["comment"]) == "A1"})   # tous les marchés, même fermés
    slots = max_open - len(open_now)
    for a, lvl, atr, a100, fresh, Tl in cands:
        S = st[a]
        if slots <= 0:
            if fresh is None:
                acts += [("cancel", o["id"]) for o in ords[a] if kind(o["comment"]) == "A1"]
            S["ent"] = "blocked"
            continue
        if fresh is None:
            continue
        ask, loss = asks[a]
        if not fresh and ask >= lvl:
            continue
        w = min(W_MAX, (a100 / atr) ** VOL_EXP) if atr > 0 else 0.0
        dist = K * atr
        units = nav * risk_pct / 100.0 * w / (dist * loss) if dist > 0 and loss > 0 else 0.0
        acts.append(("entry", a, "A1", units, lvl, dist, Tl + timedelta(days=4),
                     f"A1|d={dist:.10g}|a={atr:.10g}", fresh and ask >= lvl))
        S["ent"] = "placed"

    if len(open_now) > max_open:                                   # trop d'entrées entre deux passages
        first = {a: min(t["time"] for t in trades if t["inst"] == a) for a in open_now}
        order = {a: i for i, a in enumerate(bars)}
        extra = [a for a in sorted(open_now, key=lambda a: (first[a], order.get(a, 99)))[max_open:] if a in bars]
        for a in extra:
            t1 = min(real[a], key=lambda t: t["time"]); m = meta(t1["comment"])
            acts += [("close", t["id"], f"plus de {max_open} positions") for t in real[a]]
            st[a]["virt"] = {"t0": None, "after": bars[a]["T"][bars[a].get("n", len(bars[a]["T"])) - 1], "e0": t1["price"], "dist": m.get("d", 0.0),
                             "atr": m.get("a", 0.0), "stop": t1["price"] - m.get("d", 0.0), "hh": t1["price"],
                             "u": 1, "last": t1["price"]}
    return acts, msgs
