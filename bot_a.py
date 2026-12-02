"""Robot « Kira 2 » (cassure 4h style Turtle) pour un compte DÉMO OANDA.

Lancé toutes les heures par GitHub Actions. À chaque passage :
  - il télécharge les bougies 4h (prix moyens, alignées sur 17 h New York) des 5 marchés ;
  - il place / remplace les ordres stop d'entrée au plus haut des 40 bougies (si clôture > EMA 200
    et ATR(20) >= 0,8 x ATR(100)) ;
  - il réduit la taille d'une entrée si la marge disponible ne suffit pas (comme le backtest) ;
  - il remonte les stops de ses trades (plus bas 30 bougies, break-even à +1 R, ajout à +0,5 ATR) ;
  - il applique le maximum de 3 marchés en position.
Toute la logique est dans strategy_a.py ; ce fichier ne fait que parler à OANDA.

Sécurité : l'adresse du serveur DÉMO d'OANDA est écrite en dur. Une clé de vrai compte ne
fonctionne pas sur ce serveur : le robot ne peut donc pas toucher à de l'argent réel.
"""
import json
import math
import os
import sys
import pandas as pd
import time
import urllib.parse
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

import strategy_a as S

PRACTICE_URL = "https://api-fxpractice.oanda.com"      # DÉMO uniquement — ne pas modifier
INSTRUMENTS = {"SPX500_USD": "SPX", "NAS100_USD": "NAS", "XAU_USD": "Or", "XAG_USD": "Argent",
               "JP225_USD": "Nikkei"}
TAG = "strat-a-bot"
STATE_FILE = os.environ.get("STATE_FILE", "state_a.json")
RISK_PCT = float(os.environ.get("RISK_PCT", "2.13"))              # % risqué par trade (avant le facteur volatilité)
RISK_PCT_ABOVE = float(os.environ.get("RISK_PCT_ABOVE", "1.44"))   # % risqué une fois le seuil atteint
RISK_THRESHOLD = float(os.environ.get("RISK_THRESHOLD", "100000"))
MAX_DRAWDOWN_PCT = float(os.environ.get("MAX_DRAWDOWN_PCT", "50"))  # arrêt de sécurité (plus de nouvelles entrées)
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")


def ts(s):
    return datetime.fromisoformat(s[:19]).replace(tzinfo=timezone.utc)


def iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%S.000000000Z")


# ---------------------------------------------------------------------------- OANDA
class Oanda:
    def __init__(self, token, account, base=PRACTICE_URL, session=None):
        self.base, self.account = base, account
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                               "Accept-Datetime-Format": "RFC3339"})

    def _req(self, method, path, body=None, **params):
        # lectures (GET) : jusqu'à 4 essais si le serveur OANDA est en panne passagère (5xx) ou ne répond pas.
        # Les ordres (POST/PUT) ne sont jamais renvoyés, pour ne pas risquer un ordre en double.
        tries = 4 if method == "GET" else 1
        for k in range(tries):
            try:
                r = self.s.request(method, self.base + path, params=params or None,
                                   data=json.dumps(body) if body is not None else None, timeout=30)
            except requests.RequestException as e:
                if k + 1 < tries:
                    time.sleep(5 * (k + 1)); continue
                raise RuntimeError(f"{method} {path} -> pas de réponse ({type(e).__name__})")
            if (r.status_code >= 500 or r.status_code == 401) and k + 1 < tries:   # 401 passagers vus chez OANDA démo
                time.sleep(5 * (k + 1)); continue
            break
        if r.status_code >= 400:
            txt = r.text.strip()
            msg = "erreur du serveur OANDA" if txt.startswith("<") else txt[:300]   # pas de page HTML dans la notification
            raise RuntimeError(f"{method} {path} -> {r.status_code} {msg}")
        return r.json()

    def acc(self, p):
        return f"/v3/accounts/{self.account}{p}"

    def summary(self):
        return self._req("GET", self.acc("/summary"))["account"]

    def instruments(self, names):
        js = self._req("GET", self.acc("/instruments"), instruments=",".join(names))
        return {i["name"]: {"prec": int(i["displayPrecision"]), "uprec": int(i["tradeUnitsPrecision"]),
                            "min": float(i["minimumTradeSize"]), "max": float(i.get("maximumOrderUnits", "1e12")),
                            "mrate": float(i.get("marginRate", "0"))}
                for i in js["instruments"]}

    def candles(self, inst, count=5000):
        js = self._req("GET", f"/v3/instruments/{inst}/candles", granularity="H4", price="M", count=count,
                       alignmentTimezone="America/New_York", dailyAlignment=17)
        out = [(ts(c["time"]), float(c["mid"]["o"]), float(c["mid"]["h"]), float(c["mid"]["l"]), float(c["mid"]["c"]))
               for c in js["candles"] if c.get("complete")]
        return out

    def pricing(self, names):
        js = self._req("GET", self.acc("/pricing"), instruments=",".join(names), includeHomeConversions="true")
        loss = {hc["currency"]: float(hc["accountLoss"]) for hc in js.get("homeConversions", [])}
        out = {}
        for p in js.get("prices", []):
            if p.get("tradeable", True) and p.get("asks"):
                q = p["instrument"].split("_")[1]
                out[p["instrument"]] = (float(p["asks"][0]["price"]), loss.get(q, 0.0))
        return out

    def open_trades(self):
        out = []
        for t in self._req("GET", self.acc("/openTrades")).get("trades", []):
            ce = t.get("clientExtensions") or {}
            if ce.get("tag") != TAG:
                continue
            sl = (t.get("stopLossOrder") or {}).get("price")
            out.append({"id": t["id"], "inst": t["instrument"], "units": float(t["currentUnits"]), "price": float(t["price"]),
                        "sl": float(sl) if sl else None, "time": ts(t["openTime"]), "comment": ce.get("comment", "")})
        return out

    def pending(self):
        out = []
        for o in self._req("GET", self.acc("/pendingOrders")).get("orders", []):
            ce = o.get("clientExtensions") or {}
            if ce.get("tag") == TAG and o.get("type") in ("STOP", "MARKET_IF_TOUCHED", "LIMIT"):
                out.append({"id": o["id"], "inst": o["instrument"], "price": float(o["price"]), "comment": ce.get("comment", "")})
        return out

    def trade(self, tid):
        return self._req("GET", self.acc(f"/trades/{tid}"))["trade"]

    def entry(self, inst, units, price, sl_dist, gtd, comment, market, prec, uprec):
        ext = {"tag": TAG, "comment": comment[:120]}
        o = {"instrument": inst, "units": f"{units:.{uprec}f}", "positionFill": "DEFAULT",
             "stopLossOnFill": {"distance": f"{sl_dist:.{prec}f}", "timeInForce": "GTC"},
             "clientExtensions": ext, "tradeClientExtensions": ext}
        if market:
            o.update({"type": "MARKET", "timeInForce": "FOK"})
        else:
            o.update({"type": "STOP", "price": f"{price:.{prec}f}", "triggerCondition": "DEFAULT"})
            o.update({"timeInForce": "GTD", "gtdTime": iso(gtd)} if gtd else {"timeInForce": "GTC"})
        js = self._req("POST", self.acc("/orders"), {"order": o})
        for k in ("orderCancelTransaction", "orderRejectTransaction"):
            if k in js:
                raise RuntimeError(f"ordre refusé: {js[k].get('reason') or js[k].get('rejectReason')}")
        return js

    def set_sl(self, tid, price, prec):
        return self._req("PUT", self.acc(f"/trades/{tid}/orders"), {"stopLoss": {"price": f"{price:.{prec}f}", "timeInForce": "GTC"}})

    def cancel(self, oid):
        return self._req("PUT", self.acc(f"/orders/{oid}/cancel"))

    def close(self, tid):
        return self._req("PUT", self.acc(f"/trades/{tid}/close"))


# ---------------------------------------------------------------------------- état (dates gardées en texte)
def _enc(x):
    if isinstance(x, datetime):
        return {"$dt": iso(x)}
    if isinstance(x, dict):
        return {k: _enc(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_enc(v) for v in x]
    return x


def _dec(x):
    if isinstance(x, dict):
        if set(x) == {"$dt"}:
            return ts(x["$dt"])
        return {k: _dec(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_dec(v) for v in x]
    return x


def load_state():
    try:
        with open(STATE_FILE) as f:
            return _dec(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(_enc(state), f, indent=2, sort_keys=True)


def notify(msg):
    print(msg, flush=True)
    if NTFY_TOPIC:
        try:
            requests.post("https://ntfy.sh/" + urllib.parse.quote(NTFY_TOPIC), data=msg.encode("utf-8"), timeout=10)
        except Exception as e:                                       # noqa: BLE001
            print(f"(notification non envoyée: {e})")


def round_units(u, info):
    f = 10 ** info["uprec"]
    u = math.floor(u * f) / f
    return min(u, info["max"])


# ---------------------------------------------------------------------------- principal
def run(api, state, now=None):
    errors = []
    summ = api.summary()
    nav = float(summ["NAV"]); cur = summ.get("currency", "")
    margin_left = [float(summ.get("marginAvailable", nav))]
    state.setdefault("start_nav", nav)
    halted = nav < state["start_nav"] * (1 - MAX_DRAWDOWN_PCT / 100.0)
    if halted and not state.get("halt_notified"):
        notify(f"Kira 2 — ARRÊT DE SÉCURITÉ : capital {nav:.2f} {cur} < {100 - MAX_DRAWDOWN_PCT:.0f}% du départ. "
               "Plus aucune nouvelle entrée (les trades ouverts gardent leurs stops).")
        state["halt_notified"] = True
    names = list(INSTRUMENTS)
    info = api.instruments(names)
    missing = [n for n in names if n not in info]
    if missing and not state.get("missing_notified"):
        notify("Kira 2 — marchés non disponibles sur ce compte : " + ", ".join(missing))
        state["missing_notified"] = True
    names = [n for n in names if n in info]
    bars = {}
    for n in names:
        try:
            c = api.candles(n)
            bars[n] = S.prep([x[0] for x in c], [x[1] for x in c], [x[2] for x in c], [x[3] for x in c], [x[4] for x in c])
        except Exception as e:                                       # noqa: BLE001
            errors.append(f"{n} bougies: {e}")
    prices = api.pricing(list(bars))
    bars = {n: b for n, b in bars.items() if n in prices}            # marché fermé : on le saute ce passage-ci
    trades = [t for t in api.open_trades() if t["inst"] in INSTRUMENTS]
    orders = [o for o in api.pending() if o["inst"] in INSTRUMENTS]
    # trades fermés depuis le dernier passage (stop touché)
    known = state.get("known_trades", {})
    open_ids = {t["id"] for t in trades}
    for tid, inst in list(known.items()):
        if tid not in open_ids:
            try:
                tr = api.trade(tid)
                notify(f"{INSTRUMENTS.get(inst, inst)} : trade fermé, résultat {float(tr.get('realizedPL', 0)):+.2f} {cur}")
            except Exception:                                        # noqa: BLE001
                notify(f"{INSTRUMENTS.get(inst, inst)} : trade {tid} fermé")
            known.pop(tid)
    risk = RISK_PCT if nav < RISK_THRESHOLD else RISK_PCT_ABOVE
    st = state.setdefault("markets", {})
    rows, hes = S.last_trades(bars, INSTRUMENTS)
    tot = sum(r for *_, r in rows)
    print(f"Hésitation : {'OUI (il faut EMA 50 > EMA 200)' if hes else 'non'} — {len(rows)} derniers trades de Kira : {tot:+.2f} R")
    ny = lambda x: (x.tz_convert("America/New_York") if getattr(x, "tzinfo", None) else x)
    for name, te, tx, r in rows:
        print(f"   {name:7s} entrée {ny(pd.Timestamp(te)):%Y-%m-%d %H:%M}  sortie {ny(pd.Timestamp(tx)):%Y-%m-%d %H:%M}  {r:+.2f} R  (heure de New York)")
    acts, msgs = S.step(bars, trades, orders, prices, nav, risk, st, halted=halted)
    for m in msgs:
        notify(m)
    for ac in acts:
        try:
            if ac[0] == "cancel":
                if DRY_RUN:
                    print(f"[TEST] annulerait l'ordre {ac[1]}")
                else:
                    api.cancel(ac[1])
            elif ac[0] == "set_sl":
                inst = next(t["inst"] for t in trades if t["id"] == ac[1])
                if DRY_RUN:
                    print(f"[TEST] stop du trade {ac[1]} -> {ac[2]:.{info[inst]['prec']}f}")
                else:
                    api.set_sl(ac[1], ac[2], info[inst]["prec"])
            elif ac[0] == "close":
                inst = next(t["inst"] for t in trades if t["id"] == ac[1])
                if DRY_RUN:
                    print(f"[TEST] fermerait le trade {ac[1]} ({ac[2]})")
                else:
                    api.close(ac[1])
                    notify(f"{INSTRUMENTS[inst]} : trade fermé ({ac[2]})")
            elif ac[0] == "entry":
                _, inst, kd, units, lvl, dist, gtd, com, mkt = ac
                ii = info[inst]
                ask, loss = prices[inst]
                per_unit = ask * ii["mrate"] * loss                  # marge exigée par unité, en devise du compte
                if per_unit > 0:
                    cap = 0.95 * margin_left[0] / per_unit
                    if units > cap:
                        notify(f"{INSTRUMENTS[inst]} : marge insuffisante, taille réduite de {units:.4g} à {cap:.4g} unités")
                        units = cap
                units = round_units(units, ii)
                if units < ii["min"] or units <= 0:
                    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    if state.setdefault("small_notified", {}).get(inst) != day:
                        notify(f"{INSTRUMENTS[inst]} : position trop petite pour le compte ({units} < minimum {ii['min']}), "
                               "entrée ignorée (message envoyé une fois par jour)")
                        state["small_notified"][inst] = day
                    continue
                what = ("ajout" if kd == "A2" else "achat") + (" au marché" if mkt else f" si le prix dépasse {lvl:.{ii['prec']}f}")
                if DRY_RUN:
                    print(f"[TEST] {INSTRUMENTS[inst]} : {what}, {units} unités, stop {dist:.{ii['prec']}f} sous l'entrée")
                else:
                    api.entry(inst, units, lvl, dist, gtd, com, mkt, ii["prec"], ii["uprec"])
                    if mkt:
                        margin_left[0] -= units * per_unit
                    if mkt or kd == "A2":
                        notify(f"{INSTRUMENTS[inst]} : {what}, {units} unités, stop à {dist:.{ii['prec']}f} sous l'entrée")
        except Exception as e:                                       # noqa: BLE001
            errors.append(f"{ac[0]} {ac[1]}: {e}")
    for t in (api.open_trades() if not DRY_RUN else trades):
        if t["id"] not in known:
            notify(f"{INSTRUMENTS.get(t['inst'], t['inst'])} : nouveau trade {t['comment'][:2]} à {t['price']}, "
                   f"{abs(t['units'])} unités")
            known[t["id"]] = t["inst"]
    state["known_trades"] = known
    return errors


def market_closed(now=None):
    """Marchés OANDA fermés : du vendredi 17 h au dimanche 18 h (New York), et la pause quotidienne de 17 h à 18 h."""
    t = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    wd, h = t.weekday(), t.hour                       # lundi = 0 … dimanche = 6
    if wd == 5 or (wd == 4 and h >= 17) or (wd == 6 and h < 18):
        return True
    return h == 17


def main():
    if market_closed():
        print("Marchés fermés (fin de semaine ou pause de 17 h) : rien à faire.")
        return
    token, account = os.environ.get("OANDA_TOKEN"), os.environ.get("OANDA_ACCOUNT")
    if not token or not account:
        sys.exit("OANDA_TOKEN et OANDA_ACCOUNT doivent être définis (secrets GitHub).")
    api = Oanda(token, account)
    state = load_state()
    try:
        errors = run(api, state)
    except RuntimeError as e:
        # OANDA ne répond pas correctement (panne, maintenance du week-end ou de 17 h).
        # Rien n'a été modifié ; les ordres et stops déjà placés restent actifs chez OANDA.
        save_state(state)
        fails = state.get("api_fail", 0) + 1; state["api_fail"] = fails; save_state(state)
        print("OANDA indisponible :", e)
        if fails == 3:                                  # une seule alerte après 3 échecs de suite
            notify(f"Kira 2 — OANDA refuse ou ne répond pas depuis 3 passages : {e}")
        return
    if state.pop("api_fail", 0) >= 3:
        notify("Kira 2 — connexion à OANDA rétablie.")
    save_state(state)
    if errors:
        notify("Kira 2 — erreurs : " + " | ".join(errors))
        sys.exit(1)


if __name__ == "__main__":
    main()
