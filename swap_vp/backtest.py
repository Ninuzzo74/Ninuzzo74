"""
Backtest: entrata direzionale su Volume Profile (H1) + "congelamento" con copertura e incasso swap.

Strategia
---------
1. A ogni chiusura di barra H1 si calcola il Volume Profile delle ultime `lookback` ore
   (volume tick distribuito uniformemente sul range high-low di ogni barra, bin da 1 pip):
   POC, VAH, VAL (value area 70%).
2. Segnale (una sola gamba aperta alla volta):
   - mode 'reversion': close < VAL -> LONG su A (swap-free); close > VAH -> SHORT su B (swap +)
   - mode 'breakout' : il contrario.
   Entrata all'apertura della barra successiva.
3. Uscita della gamba direzionale:
   - +TP $ -> si apre la gamba opposta sull'altro broker: guadagno CONGELATO, poi si incassa swap.
   - -SL $ -> 'cut' chiude in perdita | 'freeze' copre e congela la perdita (recupero via swap).
   Se TP e SL cadono nella stessa barra H1 si assume prima lo SL (ipotesi prudente).
4. Le coppie coperte restano aperte `hold_days` giorni, poi si chiudono.
   Swap incassato solo sulla gamba SHORT di B (A swap-free).

Uso
---
  python3 backtest.py dati.csv            # CSV esportato da MT5 (H1, con <TICKVOL>)
  python3 backtest.py --synthetic         # random walk di prova (NESSUN vantaggio per costruzione)
Parametri: vedi argparse.
"""
import argparse, math, sys
import numpy as np
import pandas as pd


def load_mt5(path):
    df = pd.read_csv(path, sep=None, engine="python")
    df.columns = [c.strip("<>").lower() for c in df.columns]
    if "time" in df.columns and "date" in df.columns:
        ts = pd.to_datetime(df["date"].astype(str) + " " + df["time"].astype(str))
    else:
        ts = pd.to_datetime(df[df.columns[0]])
    vol = df["tickvol"] if "tickvol" in df.columns else df.get("volume", pd.Series(1, index=df.index))
    out = pd.DataFrame({"open": df["open"], "high": df["high"], "low": df["low"], "close": df["close"],
                        "vol": vol.astype(float)})
    out.index = ts
    return out.sort_index()


def synthetic(n=12000, seed=7, p0=1.12, pip_sd_h=10.0):
    rng = np.random.default_rng(seed)
    r = rng.standard_t(4, n) * math.sqrt(0.5) * pip_sd_h * 1e-4
    close = p0 + np.cumsum(r)
    open_ = np.r_[p0, close[:-1]]
    wig = np.abs(rng.normal(0, pip_sd_h * 0.6e-4, (n, 2)))
    high = np.maximum(open_, close) + wig[:, 0]
    low = np.minimum(open_, close) - wig[:, 1]
    vol = rng.gamma(4, 500, n)
    idx = pd.date_range("2024-01-01", periods=n, freq="h")
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "vol": vol}, index=idx)


def profile(h, l, v, pip):
    lo, hi = l.min(), h.max()
    nb = max(1, int(round((hi - lo) / pip)) + 1)
    bins = np.zeros(nb)
    for a, b, w in zip(l, h, v):
        i0, i1 = int((a - lo) / pip), int((b - lo) / pip)
        bins[i0:i1 + 1] += w / (i1 - i0 + 1)
    poc = int(bins.argmax())
    tot, acc, a, b = bins.sum(), bins[poc], poc, poc
    while acc < 0.7 * tot and (a > 0 or b < nb - 1):
        up = bins[b + 1] if b < nb - 1 else -1
        dn = bins[a - 1] if a > 0 else -1
        if up >= dn: b += 1; acc += up
        else: a -= 1; acc += dn
    return lo + poc * pip, lo + b * pip, lo + a * pip   # POC, VAH, VAL


def run(df, a):
    pip = 1e-4
    pip_usd = 10 / a.usdchf * a.lots              # $ per pip della gamba
    comm_leg = a.comm * a.lots                     # $ per gamba (andata+ritorno)
    tp_pips, sl_pips = a.tp / pip_usd, a.sl / pip_usd
    H, L, C, O, Vv = (df[k].values for k in ("high", "low", "close", "open", "vol"))
    t = df.index
    cycles, pairs = [], []      # pairs: (t_hedge, pnl_locked, swap_running_from)
    i = a.lookback
    while i < len(df) - 1:
        poc, vah, val = profile(H[i - a.lookback + 1:i + 1], L[i - a.lookback + 1:i + 1], Vv[i - a.lookback + 1:i + 1], pip)
        side = 0
        if C[i] < val: side = +1 if a.mode == "reversion" else -1
        elif C[i] > vah: side = -1 if a.mode == "reversion" else +1
        if side == 0:
            i += 1; continue
        e = O[i + 1]; t0 = t[i + 1]
        tp_px = e + side * tp_pips * pip; sl_px = e - side * sl_pips * pip
        j, res = i + 1, None
        while j < len(df):
            hit_sl = (L[j] <= sl_px) if side > 0 else (H[j] >= sl_px)
            hit_tp = (H[j] >= tp_px) if side > 0 else (L[j] <= tp_px)
            if hit_sl: res = "SL"; break
            if hit_tp: res = "TP"; break
            if a.max_hours and (j - i) >= a.max_hours: res = "TIME"; break
            j += 1
        if res is None: break
        if res == "TP": pnl = a.tp
        elif res == "SL": pnl = -a.sl
        else: pnl = side * (C[j] - e) / pip * pip_usd
        hours = (t[j] - t0).total_seconds() / 3600
        # swap nella fase direzionale: solo se la prima gamba e' lo short su B
        swap_dir = (hours / 24) * a.swap * a.lots if side < 0 else 0.0
        froze = res == "TP" or (res == "SL" and a.on_loss == "freeze") or res == "TIME"
        cost = comm_leg * (2 if froze else 1)
        cycles.append(dict(t0=t0, side=side, res=res, pnl=pnl, hours=hours, froze=froze,
                           swap_dir=swap_dir, cost=cost))
        if froze:
            pairs.append((t[j], pnl))
        i = j + 1 + a.cooldown
    cy = pd.DataFrame(cycles)
    if cy.empty:
        print("Nessun segnale."); return
    swap_hold = len(pairs) * a.hold_days * a.swap * a.lots
    # coppie aperte contemporaneamente (per il margine)
    if pairs:
        ev = sorted([(p[0], 1) for p in pairs] + [(p[0] + pd.Timedelta(days=a.hold_days), -1) for p in pairs])
        cur = mx = 0
        for _, d in ev: cur += d; mx = max(mx, cur)
    else: mx = 0
    span_w = (df.index[-1] - df.index[0]).days / 7
    dir_pnl = cy.pnl.sum(); costs = cy.cost.sum(); sw = cy.swap_dir.sum() + swap_hold
    print(f"Periodo: {df.index[0]:%Y-%m-%d} -> {df.index[-1]:%Y-%m-%d} ({span_w:.0f} settimane), barre {len(df)}")
    print(f"Regole: mode={a.mode} lookback={a.lookback}h lotti={a.lots} TP=${a.tp} ({tp_pips:.1f} pip) SL=${a.sl} ({sl_pips:.1f} pip) "
          f"su perdita={a.on_loss} hold={a.hold_days}g swap=${a.swap}/lotto/g comm=${a.comm}/lotto/gamba")
    print(f"Cicli: {len(cy)}  TP {(cy.res=='TP').mean():.1%}  SL {(cy.res=='SL').mean():.1%}  TIME {(cy.res=='TIME').mean():.1%}")
    print(f"Durata media fase direzionale: {cy.hours.mean():.1f} h (mediana {cy.hours.median():.1f} h)")
    print(f"P&L direzionale congelato/realizzato: ${dir_pnl:,.2f}  (medio ${cy.pnl.mean():.2f}/ciclo)")
    print(f"Commissioni: -${costs:,.2f}   Swap incassato: +${sw:,.2f}")
    print(f"TOTALE: ${dir_pnl - costs + sw:,.2f}   = ${(dir_pnl - costs + sw)/max(span_w,1e-9):,.2f}/settimana")
    print(f"Solo trading (senza swap): ${dir_pnl - costs:,.2f}   Coppie aperte insieme al massimo: {mx} (= {mx*a.lots:.2f} lotti per lato)")
    worst = cy.pnl.cumsum().sub(cy.cost.cumsum())
    print(f"Drawdown massimo della parte trading: ${(worst.cummax() - worst).max():,.2f}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("csv", nargs="?")
    p.add_argument("--synthetic", action="store_true")
    p.add_argument("--mode", default="reversion", choices=["reversion", "breakout"])
    p.add_argument("--lookback", type=int, default=24)
    p.add_argument("--lots", type=float, default=0.10)
    p.add_argument("--tp", type=float, default=15.0, help="$ di guadagno per congelare")
    p.add_argument("--sl", type=float, default=15.0, help="$ di perdita massima")
    p.add_argument("--on_loss", default="cut", choices=["cut", "freeze"])
    p.add_argument("--max_hours", type=int, default=48)
    p.add_argument("--hold_days", type=float, default=7)
    p.add_argument("--swap", type=float, default=12.12, help="$/lotto/giorno sullo short di B")
    p.add_argument("--comm", type=float, default=7.0, help="$/lotto per gamba, andata+ritorno")
    p.add_argument("--usdchf", type=float, default=0.80)
    p.add_argument("--cooldown", type=int, default=0)
    a = p.parse_args()
    if a.synthetic: df = synthetic()
    elif a.csv: df = load_mt5(a.csv)
    else: sys.exit("Passa un CSV MT5 oppure --synthetic")
    run(df, a)
