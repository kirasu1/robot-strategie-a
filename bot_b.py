"""
Robot B : deux stratégies qui tournent à côté de Kira (bot_a.py), sur le MÊME compte DÉMO OANDA.

  1) Intraday Nasdaq (NAS100_USD, bougies 5 min), version optimisée :
       achat  si la bougie ferme entre 9h40 et 15h00 (heure de New York/Montréal) ET
              prix > moyenne 50 qui monte, cassure du plus haut des 8 bougies d'avant,
              ratio d'efficacité (10 bougies) > 0,4, prix au-dessus de la bande de bruit (14 jours)
       vente  : tout l'inverse
       stop   : 2 x taille moyenne des 14 dernières bougies, pas de stop suiveur, tout fermé à 15h55
       max 2 trades par jour, un seul à la fois
       risque : RISK_INTRA_PCT x (taille moyenne 1000 bougies / taille moyenne 14 bougies, max 3)
  2) Forex à heure fixe :
       yen_buy    achat  USD/JPY 9h30 -> 9h55 Tokyo   (jours 5,10,15,20,25,30 ou vendredi d'avant)
       yen_short  vente  USD/JPY 9h55 -> 10h30 Tokyo  (mêmes jours)
       euro_short vente  EUR/USD 9h00 -> 13h00 Londres (tous les jours de semaine)
       interrupteur : un trade est coupé si ses 140 (500) derniers résultats "sur papier" sont négatifs
       (historique dans fx_state.json, mis à jour par le robot)

Lancé par cron-job.org -> GitHub Actions (.github/workflows/bot_b.yml).
Ne touche jamais aux trades de Kira (étiquette différente).
"""
import os, sys, json, math, time
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo
import requests
import numpy as np
import pandas as pd

API = "https://api-fxpractice.oanda.com"          # DÉMO SEULEMENT, ne pas changer


def env(*names):
    for n in names:
        v = os.environ.get(n, "").strip()
        if v:
            return v
    return ""


TOKEN = env("OANDA_TOKEN", "OANDA_API_KEY", "OANDA_KEY", "OANDA_API_TOKEN", "OANDA_ACCESS_TOKEN")
ACCOUNT = env("OANDA_ACCOUNT_ID", "OANDA_ACCOUNT", "OANDA_ACCOUNT_NUMBER", "ACCOUNT_ID")
NTFY = env("NTFY_TOPIC", "NTFY", "NTFY_URL", "NTFY_CHANNEL")
RISK_INTRA = float(env("RISK_INTRA_PCT") or "3.7")   # % risqué par trade intraday (avant le facteur volatilité)
FX_MULT = float(env("FX_MULT") or "1.54")              # multiplie les tailles d'origine du forex (17,17x / 7,19x / 6,47x le capital)
DRY = env("DRY_RUN") == "1"

NY, LON, TKY, UTC = ZoneInfo("America/New_York"), ZoneInfo("Europe/London"), ZoneInfo("Asia/Tokyo"), timezone.utc
TAG_I, TAG_F, TAG_KIRA = "intra-bot", "fx-bot", "strat-a-bot"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fx_state.json")

# ---- intraday
I_INSTR, I_K, I_BRK, I_EMA, I_ER_N, I_ER = "NAS100_USD", 2.0, 8, 50, 10, 0.4
I_ATR, I_ATRL, I_LOOK, I_MAXDAY = 14, 1000, 14, 2
I_SPIKE = 1.0        # pas d'entrée si le prix a déjà bougé de plus de 1 % dans le sens du trade en 20 minutes
I_FIRST, I_LAST, I_EXIT = 9 * 60 + 40, 15 * 60, 15 * 60 + 55          # minutes, heure de New York
COST_I = 0.00012
# ---- forex : nom, instrument, sens, ville, entrée, sortie, taille (x capital quand FX_MULT=1), stop, jours de paie seulement, N
FX = [("yen_buy", "USD_JPY", +1, TKY, (9, 30), (9, 55), 17.17, 0.005, True, 140),
      ("yen_short", "USD_JPY", -1, TKY, (9, 55), (10, 30), 7.19, 0.005, True, 140),
      ("euro_short", "EUR_USD", -1, LON, (9, 0), (13, 0), 6.47, 0.01, False, 500)]
PIP = {"USD_JPY": 0.01, "EUR_USD": 0.0001}
SETTLE = (5, 10, 15, 20, 25, 30)

S = requests.Session()
S.headers.update({"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})


def log(msg):
    print(f"[{datetime.now(UTC):%H:%M:%S}] {msg}", flush=True)


def notify(msg):
    log(msg)
    if NTFY:
        url = NTFY if NTFY.startswith("http") else f"https://ntfy.sh/{NTFY}"
        try:
            requests.post(url, data=("Robot B: " + msg).encode(), timeout=10)
        except Exception:
            pass


def get(path, params=None):
    last = None
    for i in range(4):
        try:
            r = S.get(API + path, params=params, timeout=20)
            if r.status_code in (401, 429) or r.status_code >= 500:
                last = f"{r.status_code} {r.text[:200]}"
                time.sleep(3 * (i + 1))
                continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            last = str(e)
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"GET {path} a échoué : {last}")


def send(method, path, body=None):
    if DRY:
        log(f"[TEST, rien envoyé] {method} {path} {json.dumps(body) if body else ''}")
        return {}
    r = S.request(method, API + path, json=body, timeout=20)
    if r.status_code >= 300:
        raise RuntimeError(f"{method} {path} : {r.status_code} {r.text[:300]}")
    return r.json()


def ts(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def candles(instr, count=None, frm=None, to=None):
    p = {"granularity": "M5", "price": "M"}
    if count: p["count"] = count
    if frm: p["from"] = iso(frm)
    if to: p["to"] = iso(to)
    js = get(f"/v3/instruments/{instr}/candles", p)
    return [(ts(c["time"]), float(c["mid"]["o"]), float(c["mid"]["h"]), float(c["mid"]["l"]), float(c["mid"]["c"]))
            for c in js.get("candles", []) if c.get("complete")]


# ------------------------------------------------------------------ compte
class Acct:
    def __init__(self):
        a = get(f"/v3/accounts/{ACCOUNT}")["account"]
        self.nav = float(a["NAV"]); self.margin_free = float(a["marginAvailable"]); self.cur = a["currency"]
        self.hedging = bool(a.get("hedgingEnabled", False))
        ins = get(f"/v3/accounts/{ACCOUNT}/instruments", {"instruments": "NAS100_USD,USD_JPY,EUR_USD"})["instruments"]
        self.ins = {x["name"]: x for x in ins}
        want = ["NAS100_USD", "USD_JPY", "EUR_USD"] + ([] if self.cur == "USD" else [f"USD_{self.cur}"])
        pr = get(f"/v3/accounts/{ACCOUNT}/pricing", {"instruments": ",".join(want)})["prices"]
        self.px = {p["instrument"]: ((float(p["bids"][0]["price"]) + float(p["asks"][0]["price"])) / 2, p.get("tradeable", True)) for p in pr}
        self.usd_home = 1.0 if self.cur == "USD" else self.px[f"USD_{self.cur}"][0]

    def units(self, instr, raw, base_home):
        """arrondit à la précision permise et limite selon la marge disponible (90 %)."""
        i = self.ins[instr]; prec = int(i.get("tradeUnitsPrecision", 0)); mr = float(i["marginRate"])
        cap = 0.9 * self.margin_free / (base_home * mr) if base_home > 0 else 0
        u = min(abs(raw), cap)
        u = math.floor(u * 10 ** prec) / 10 ** prec
        return u if u >= float(i.get("minimumTradeSize", 1)) else 0.0

    def fmt(self, instr, x):
        return f"{x:.{int(self.ins[instr]['displayPrecision'])}f}"


def bot_trades(instr=None, state="ALL"):
    p = {"state": state, "count": 100}
    if instr: p["instrument"] = instr
    return get(f"/v3/accounts/{ACCOUNT}/trades", p).get("trades", [])


def tag_of(t):
    return (t.get("clientExtensions") or {}).get("tag", "")


def close_trade(t, why):
    send("PUT", f"/v3/accounts/{ACCOUNT}/trades/{t['id']}/close", {"units": "ALL"})
    notify(f"fermé {t['instrument']} ({(t.get('clientExtensions') or {}).get('comment', '')}) : {why}")


def market(acct, instr, units, stop_price=None, stop_dist=None, tag="", comment=""):
    o = {"type": "MARKET", "instrument": instr, "units": str(units), "timeInForce": "FOK", "positionFill": "DEFAULT",
         "tradeClientExtensions": {"tag": tag, "comment": comment}}
    if stop_price is not None: o["stopLossOnFill"] = {"price": acct.fmt(instr, stop_price), "timeInForce": "GTC"}
    if stop_dist is not None: o["stopLossOnFill"] = {"distance": acct.fmt(instr, stop_dist), "timeInForce": "GTC"}
    js = send("POST", f"/v3/accounts/{ACCOUNT}/orders", {"order": o})
    if js and "orderFillTransaction" not in js:
        raise RuntimeError(f"ordre non exécuté : {json.dumps(js)[:300]}")
    return js


# ------------------------------------------------------------------ intraday Nasdaq
def nas_signals(df):
    """df : colonnes t (UTC), o, h, l, c (bougies 5 min complètes, ordre chronologique).
    Retourne df avec et, m (minute de fermeture, heure NY), day, atr, atrL, sig (+1/-1/0)."""
    df = df.drop_duplicates("t").sort_values("t").reset_index(drop=True)
    et = df.t.dt.tz_convert(NY)
    df["et"] = et; df["day"] = et.dt.date; mo = et.dt.hour * 60 + et.dt.minute; df["m"] = mo + 5
    rng = df.h - df.l
    df["atr"] = rng.rolling(I_ATR).mean(); df["atrL"] = rng.rolling(I_ATRL, min_periods=300).mean()
    df["er"] = (df.c - df.c.shift(I_ER_N)).abs() / df.c.diff().abs().rolling(I_ER_N).sum()
    df["ema"] = df.c.ewm(span=I_EMA, adjust=False).mean()
    df["hh"] = df.h.rolling(I_BRK).max().shift(1); df["ll"] = df.l.rolling(I_BRK).min().shift(1)
    df["mv20"] = (df.c - df.o.shift(3)) / df.o.shift(3) * 100          # % de mouvement sur les 20 dernières minutes (4 bougies)
    rth = (mo >= 570) & (mo < 960)
    opn = df[rth & (mo == 570)].groupby("day").o.first()
    pcl = df[rth & (mo == 955)].groupby("day").c.last()
    r = df[rth & df.day.isin(opn.index)].copy()
    r["op"] = r.day.map(opn); r["mv"] = (r.c / r.op - 1).abs()
    piv = r.pivot_table(index="day", columns="m", values="mv")
    sig = piv.rolling(I_LOOK, min_periods=10).mean().shift(1).stack().rename("sg")
    r = r.join(sig, on=["day", "m"])
    r["pc"] = r.day.map(pcl.reindex(opn.index).shift(1))
    ub = np.maximum(r.op, r.pc) * (1 + r.sg); lb = np.minimum(r.op, r.pc) * (1 - r.sg)
    win = (r.m >= I_FIRST) & (r.m <= I_LAST)
    lg = win & (r.c > r.ema) & (r.ema > df.ema.shift(1).loc[r.index]) & (r.c > r.hh) & (r.er > I_ER) & (r.c > ub)
    sh = win & (r.c < r.ema) & (r.ema < df.ema.shift(1).loc[r.index]) & (r.c < r.ll) & (r.er > I_ER) & (r.c < lb)
    df["sig"] = 0
    df.loc[r.index[lg.fillna(False).values], "sig"] = 1
    df.loc[r.index[sh.fillna(False).values], "sig"] = -1
    return df


def intraday(now):
    et = now.astimezone(NY); mnow = et.hour * 60 + et.minute
    if et.weekday() > 4 or mnow < I_FIRST or mnow > I_EXIT + 30:
        return
    mine = [t for t in bot_trades(I_INSTR) if tag_of(t) == TAG_I]
    opened = [t for t in mine if t["state"] == "OPEN"]
    if mnow >= I_EXIT:
        for t in opened: close_trade(t, "fin de journée 15h55")
        return
    if opened:
        log("intraday : un trade est déjà ouvert"); return
    today = [t for t in mine if ts(t["openTime"]).astimezone(NY).date() == et.date()]
    if len(today) >= I_MAXDAY:
        log("intraday : déjà 2 trades aujourd'hui"); return
    after = max([ts(t.get("closeTime") or t["openTime"]) for t in today], default=None)
    a = candles(I_INSTR, count=5000, to=now)
    b = candles(I_INSTR, count=2500, to=a[0][0]) if a else []
    df = nas_signals(pd.DataFrame(b + a, columns=["t", "o", "h", "l", "c"]))
    last = df.iloc[-1]
    if (now - (last.t + timedelta(minutes=5))) > timedelta(minutes=11):
        log("intraday : données en retard, rien à faire"); return
    cand = df.iloc[-2:]
    cand = cand[(cand.sig != 0) & (cand.day == et.date())]
    if after is not None:
        cand = cand[cand.t + timedelta(minutes=5) > after]
    if cand.empty:
        log(f"intraday : pas de signal (bougie {last.et:%H:%M})"); return
    k = cand.iloc[-1]; sd = int(k.sig)
    if sd * float(k.mv20) > I_SPIKE:
        log(f"intraday : signal ignoré, le prix a déjà bougé de {abs(k.mv20):.2f} % en 20 min (limite {I_SPIKE} %)"); return
    acct = Acct()
    if not acct.px[I_INSTR][1]:
        log("intraday : marché fermé"); return
    if not acct.hedging and sd < 0:
        # compte sans positions opposées : une vente pourrait fermer un trade de Kira,
        # et un ordre d'achat de Kira qui se déclenche fermerait la vente. On ne vend pas si Kira est sur le Nasdaq.
        kira_open = [t for t in bot_trades(I_INSTR, "OPEN") if tag_of(t) == TAG_KIRA]
        kira_wait = [x for x in get(f"/v3/accounts/{ACCOUNT}/pendingOrders").get("orders", [])
                     if x.get("instrument") == I_INSTR and (x.get("clientExtensions") or {}).get("tag") == TAG_KIRA]
        if kira_open or kira_wait:
            notify("intraday : vente ignorée, Kira a un trade ou un ordre sur le Nasdaq et ce compte n'accepte pas les positions opposées")
            return
    rp = I_K * float(k.atr)
    w = min(float(k.atrL) / float(k.atr), 3.0)
    risk_home = acct.nav * RISK_INTRA / 100 * w
    px = acct.px[I_INSTR][0]
    u = acct.units(I_INSTR, risk_home / (rp * acct.usd_home), px * acct.usd_home)
    if u <= 0:
        notify("intraday : taille trop petite ou pas assez de marge"); return
    market(acct, I_INSTR, u if sd > 0 else -u, stop_dist=rp, tag=TAG_I, comment="intraday")
    notify(f"intraday : {'ACHAT' if sd > 0 else 'VENTE'} Nasdaq {u} unités, stop à {rp:.1f} points (signal {k.et:%H:%M})")


# ------------------------------------------------------------------ forex à heure fixe
def settlement(d):
    if d.day in SETTLE: return True
    return d.weekday() == 4 and ((d + timedelta(days=1)).day in SETTLE or (d + timedelta(days=2)).day in SETTLE)


def eligible(cfg, d):
    return d.weekday() < 5 and (not cfg[8] or settlement(d))


def at(d, hm, tz):
    return datetime(d.year, d.month, d.day, hm[0], hm[1], tzinfo=tz).astimezone(UTC)


def ready(bars, t_entry):
    """les 12 bougies de l'heure avant l'entrée sont toutes là."""
    want = [t_entry - timedelta(minutes=5 * k) for k in range(12, 0, -1)]
    got = [b[0] for b in bars if b[0] < t_entry][-12:]
    return got == want


def paper(cfg, d):
    """résultat 'sur papier' d'un jour passé, en points de base (None = pas un signal)."""
    name, instr, side, tz, en, ex = cfg[:6]
    te, tx = at(d, en, tz), at(d, ex, tz)
    bars = candles(instr, frm=te - timedelta(minutes=65), to=tx + timedelta(minutes=30))
    if not ready(bars, te): return None
    e = [b for b in bars if b[0] == te]
    x = [b for b in bars if b[0] >= tx]
    if not e or not x: return None
    eo, xo = e[0][1], x[0][1]
    return side * 1e4 * math.log(xo / eo) - PIP[instr] / eo * 1e4


def update_paper(state, cfg, upto):
    name = cfg[0]; st = state.setdefault(name, {"last_day": None, "paper_bp": []})
    d = date.fromisoformat(st["last_day"]) + timedelta(days=1) if st["last_day"] else upto - timedelta(days=5)
    while d < upto:
        if eligible(cfg, d):
            v = paper(cfg, d)
            if v is not None:
                st["paper_bp"].append(round(v, 3))
        st["last_day"] = d.isoformat(); d += timedelta(days=1)
    st["paper_bp"] = st["paper_bp"][-500:]


def fx_open(cfg, d, te, state):
    name, instr, side, tz, en, ex, size, stop_pct, st_only, N = cfg
    if any((t.get("clientExtensions") or {}).get("comment") == name and ts(t["openTime"]) >= te - timedelta(minutes=10)
           for t in bot_trades(instr) if tag_of(t) == TAG_F):
        log(f"{name} : déjà pris aujourd'hui"); return
    update_paper(state, cfg, d)
    res = state[name]["paper_bp"]
    if len(res) >= N and not sum(res[-N:]) > 0:
        log(f"{name} : coupé par l'interrupteur (somme des {N} derniers = {sum(res[-N:]):.1f} pb)"); return
    bars = []
    for _ in range(6):
        bars = candles(instr, count=20, to=te + timedelta(seconds=1))
        if bars and bars[-1][0] == te - timedelta(minutes=5): break
        time.sleep(4)
    if not ready(bars, te):
        log(f"{name} : une bougie manque dans l'heure d'avant, pas de trade"); return
    lastc = bars[-1][4]
    acct = Acct()
    if not acct.px[instr][1]:
        log(f"{name} : marché fermé"); return
    notional_home = acct.nav * size * FX_MULT
    base_home = acct.usd_home if instr == "USD_JPY" else acct.px["EUR_USD"][0] * acct.usd_home
    u = acct.units(instr, notional_home / base_home, base_home)
    if u <= 0:
        notify(f"{name} : taille trop petite ou pas assez de marge"); return
    stop = lastc * (1 - stop_pct) if side > 0 else lastc * (1 + stop_pct)
    market(acct, instr, int(u) if side > 0 else -int(u), stop_price=stop, tag=TAG_F, comment=name)
    notify(f"{name} : {'ACHAT' if side > 0 else 'VENTE'} {instr} {int(u)} unités, stop {acct.fmt(instr, stop)}")


def fx_close(cfg, why="heure de sortie"):
    for t in bot_trades(cfg[1], "OPEN"):
        if tag_of(t) == TAG_F and (t.get("clientExtensions") or {}).get("comment") == cfg[0]:
            close_trade(t, why)


def close_overdue(now):
    """filet de sécurité : ferme ce qui aurait dû être fermé."""
    for t in bot_trades(state="OPEN"):
        tg = tag_of(t); op = ts(t["openTime"])
        if tg == TAG_F:
            cfg = next((c for c in FX if c[0] == (t.get("clientExtensions") or {}).get("comment")), None)
            if cfg:
                dur = (cfg[5][0] * 60 + cfg[5][1]) - (cfg[4][0] * 60 + cfg[4][1])
                if now > op + timedelta(minutes=dur + 3): close_trade(t, "sortie en retard")
        elif tg == TAG_I:
            e = now.astimezone(NY)
            if op.astimezone(NY).date() < e.date() or e.hour * 60 + e.minute >= I_EXIT:
                close_trade(t, "sortie en retard (15h55)")


def fx_events(now):
    ev = []
    for cfg in FX:
        loc = now.astimezone(cfg[3]).date()
        for dd in (-1, 0, 1):
            d = loc + timedelta(days=dd)
            if not eligible(cfg, d): continue
            ev.append((at(d, cfg[5], cfg[3]), 0, "close", cfg, d))
            ev.append((at(d, cfg[4], cfg[3]), 1, "open", cfg, d))
    return sorted((e for e in ev if now - timedelta(minutes=4) <= e[0] <= now + timedelta(minutes=7)), key=lambda e: (e[0], e[1]))


# ------------------------------------------------------------------ main
def main():
    if not TOKEN or not ACCOUNT:
        print("Secrets OANDA introuvables : copie les lignes 'secrets.' de bot_a.yml dans bot_b.yml"); sys.exit(1)
    state = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    now = datetime.now(UTC)
    log(f"robot B : intraday {RISK_INTRA} %, forex x{FX_MULT}{' (TEST)' if DRY else ''}")
    try:
        hedg = bool(get(f"/v3/accounts/{ACCOUNT}/summary")["account"].get("hedgingEnabled", False))
        log(f"Positions opposées permises sur ce compte : {'OUI' if hedg else 'NON'}")
    except Exception as e:
        notify(f"impossible de lire le compte OANDA : {e}"); sys.exit(1)
    try:
        close_overdue(now)
    except Exception as e:
        notify(f"erreur filet de sécurité : {e}")
    for t_ev, _, kind, cfg, d in fx_events(now):
        wait = (t_ev - datetime.now(UTC)).total_seconds()
        if wait > 0:
            log(f"attente {wait:.0f} s pour {cfg[0]} ({kind})"); time.sleep(wait + 3)
        try:
            if kind == "close": fx_close(cfg)
            elif datetime.now(UTC) - t_ev < timedelta(minutes=4): fx_open(cfg, d, t_ev, state)
            else: log(f"{cfg[0]} : trop en retard pour entrer")
        except Exception as e:
            notify(f"{cfg[0]} erreur : {e}")
    json.dump(state, open(STATE_FILE, "w"))
    try:
        intraday(datetime.now(UTC))
    except Exception as e:
        notify(f"intraday erreur : {e}")


if __name__ == "__main__":
    main()
