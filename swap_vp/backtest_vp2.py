"""
Strategia utente: Volume Profile ORARIO con trend dalle ultime due value area.

Per ogni ora chiusa (dati M1, tick volume, bin 0,1 pip, value area 70%): VAH, POC, VAL, open, close.
Trend (ore h-1 e h-2, consecutive):
  strict: LONG se VAL1 > VAH2 (value area staccate e crescenti); SHORT se VAH1 < VAL2; altrimenti flat.
  loose : LONG se VAH1>VAH2, POC1>POC2, VAL1>VAL2; SHORT se tutti minori; altrimenti flat.
Ordini limite per l'ora h (validi `valid` ore):
  LONG, ora h-1 aperta e chiusa dentro la VA  -> buy  a POC1 (near) | VAL1 (deep), stop VAL2
  LONG, ora h-1 chiusa sopra la VAH           -> buy  a VAH1 (near) | POC1 (deep), stop VAL1
  SHORT, dentro                               -> sell a POC1 (near) | VAH1 (deep), stop VAH2
  SHORT, chiusa sotto la VAL                  -> sell a VAL1 (near) | POC1 (deep), stop VAH1
Uscita: TP in $ (congelamento) oppure multiplo R della distanza di stop; SL -> chiude o congela;
dopo `max_hours` congela a mercato. Una sola posizione direzionale alla volta.
Esecuzione su M1 con prezzi BID + spread reale: buy riempito quando ask <= limite, valutato al bid;
sell riempito quando bid >= limite, valutato all'ask. Stop e TP nello stesso minuto -> prima lo stop.
Costi: commissione per gamba, uno spread in chiusura della coppia congelata. Swap sullo short di B.
"""
import argparse, itertools, sys
import numpy as np
import pandas as pd

PIP, PT = 1e-4, 1e-5


def load(path):
    df = pd.read_csv(path, sep="\t")
    df.columns = [c.strip().strip("<>").lower() for c in df.columns]
    ts = pd.to_datetime(df["date"] + " " + df["time"], format="%Y.%m.%d %H:%M:%S")
    out = pd.DataFrame({k: df[k].astype(float) for k in ("open", "high", "low", "close", "tickvol", "spread")})
    out.index = ts
    return out


def hourly_profiles(df, min_bars=30):
    H, L, C, V = (df[k].values for k in ("high", "low", "close", "tickvol"))
    O = df["open"].values
    typ = (H + L + C) / 3
    hr = df.index.floor("h")
    starts = np.r_[0, np.nonzero(hr[1:] != hr[:-1])[0] + 1]
    ends = np.r_[starts[1:], len(df)]
    rows = []
    for s, e in zip(starts, ends):
        if e - s < min_bars: continue
        p, v = typ[s:e], V[s:e]
        lo = p.min(); idx = np.round((p - lo) / PT).astype(int)
        bins = np.bincount(idx, weights=v)
        poc = int(bins.argmax()); tot = bins.sum(); acc = bins[poc]; a = b = poc; nb = len(bins)
        while acc < 0.7 * tot and (a > 0 or b < nb - 1):
            up = bins[b + 1] if b < nb - 1 else -1; dn = bins[a - 1] if a > 0 else -1
            if up >= dn: b += 1; acc += up
            else: a -= 1; acc += dn
        rows.append(dict(t=hr[s], s=s, e=e, vah=lo + b * PT, poc=lo + poc * PT, val=lo + a * PT,
                         o=O[s], c=C[e - 1]))
    return pd.DataFrame(rows)


def run(df, prof, a, verbose=False):
    O, H, L, C = (df[k].values for k in ("open", "high", "low", "close"))
    S = df["spread"].values * PT; T = df.index
    pip_usd = 10 / a.usdchf * a.lots
    comm_leg = a.comm * a.lots
    close_spread_usd = np.median(S) / PIP * pip_usd
    cycles = []; busy_until = -1
    stats = dict(signals=0, orders=0)
    for h in range(2, len(prof)):
        p1, p2, cur = prof.iloc[h - 1], prof.iloc[h - 2], prof.iloc[h]
        if (cur.t - p1.t) != pd.Timedelta(hours=1) or (p1.t - p2.t) != pd.Timedelta(hours=1): continue
        if cur.s <= busy_until: continue
        if a.trend == "strict":
            up, dn = p1.val > p2.vah, p1.vah < p2.val
        else:
            up = p1.vah > p2.vah and p1.poc > p2.poc and p1.val > p2.val
            dn = p1.vah < p2.vah and p1.poc < p2.poc and p1.val < p2.val
        if not (up or dn): continue
        stats["signals"] += 1
        inside = p1.val <= p1.o <= p1.vah and p1.val <= p1.c <= p1.vah
        if up:
            if inside: lim, stop = (p1.poc if a.entry == "near" else p1.val), p2.val
            elif p1.c > p1.vah: lim, stop = (p1.vah if a.entry == "near" else p1.poc), p1.val
            else: continue
            side = 1
        else:
            if inside: lim, stop = (p1.poc if a.entry == "near" else p1.vah), p2.vah
            elif p1.c < p1.val: lim, stop = (p1.val if a.entry == "near" else p1.poc), p1.vah
            else: continue
            side = -1
        if side * (lim - stop) < 1 * PIP: continue          # stop dal lato sbagliato o < 1 pip
        stats["orders"] += 1
        # ricerca del riempimento entro `valid` ore
        k_end = min(len(df), cur.s + a.valid * 60)
        k = cur.s; fill = None
        while k < k_end:
            ask_lo, bid_hi = L[k] + S[k], H[k]
            if side > 0 and ask_lo <= lim: fill = min(lim, O[k] + S[k]); break
            if side < 0 and bid_hi >= lim: fill = max(lim, O[k]); break
            k += 1
        if fill is None: continue
        risk_pips = side * (fill - stop) / PIP
        if a.tp_mode == "usd": tp_pips = a.tp / pip_usd
        else: tp_pips = risk_pips * a.tp
        tp_px = fill + side * tp_pips * PIP
        j = k; res = None; lim_j = min(len(df), k + a.max_hours * 60)
        while j < lim_j:
            if side > 0: hs, ht = L[j] <= stop, H[j] >= tp_px
            else: hs, ht = H[j] + S[j] >= stop, L[j] + S[j] <= tp_px
            if hs: res = "SL"; break
            if ht and j > k or (ht and j == k and not hs): res = "TP"; break
            j += 1
        if res is None:
            if j >= len(df): break
            j = lim_j - 1; res = "TIME"
            px = C[j] if side > 0 else C[j] + S[j]
            pnl_pips = side * (px - fill) / PIP
        elif res == "TP": pnl_pips = tp_pips
        else: pnl_pips = -risk_pips
        pnl = pnl_pips * pip_usd
        hours = (T[j] - T[k]).total_seconds() / 3600
        froze = res in ("TP", "TIME") or a.on_loss == "freeze"
        end_hold = min(T[j] + pd.Timedelta(days=a.hold_days), T[-1]) if froze else T[j]
        days_short = (hours / 24 if side < 0 else 0) + ((end_hold - T[j]).total_seconds() / 86400 if froze else 0)
        cycles.append(dict(t=T[k], side=side, res=res, pnl=pnl, risk_usd=risk_pips * pip_usd, hours=hours,
                           froze=froze, t_freeze=T[j], t_end=end_hold, swap=days_short * a.swap * a.lots,
                           cost=comm_leg * (2 if froze else 1) + (close_spread_usd if froze else 0)))
        busy_until = j
    cy = pd.DataFrame(cycles)
    if cy.empty: return None
    fr = cy[cy.froze]
    ev = sorted([(t, 1) for t in fr.t_freeze] + [(t, -1) for t in fr.t_end]); cur_n = mx = 0
    for _, d in ev: cur_n += d; mx = max(mx, cur_n)
    eq = (cy.pnl - cy.cost).cumsum()
    weeks = (df.index[-1] - df.index[0]).days / 7
    out = dict(signals=stats["signals"], orders=stats["orders"], fills=len(cy), win=(cy.res == "TP").mean(),
               sl=(cy.res == "SL").mean(), avg_risk=cy.risk_usd.mean(), avg_win=cy.pnl[cy.pnl > 0].mean(),
               avg_loss=cy.pnl[cy.pnl < 0].mean(), trade=cy.pnl.sum() - cy.cost.sum(), swap=cy.swap.sum(),
               dd=(eq.cummax() - eq).max(), maxlots=mx * a.lots, weeks=weeks, hours=cy.hours.median(), cy=cy)
    out["total"] = out["trade"] + out["swap"]
    if verbose:
        print(f"Segnali di trend {out['signals']}, ordini {out['orders']}, eseguiti {out['fills']} | "
              f"TP {out['win']:.1%} SL {out['sl']:.1%} | rischio medio ${out['avg_risk']:.2f}")
        print(f"Trading ${out['trade']:,.2f} (vincita media ${out['avg_win']:.2f}, perdita media ${out['avg_loss']:.2f}) | "
              f"swap ${out['swap']:,.2f} | totale ${out['total']:,.2f} | dd ${out['dd']:,.2f} | lotti max {out['maxlots']:.2f}")
    return out


def args(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("csv")
    p.add_argument("--trend", default="strict", choices=["strict", "loose"])
    p.add_argument("--entry", default="near", choices=["near", "deep"])
    p.add_argument("--tp_mode", default="usd", choices=["usd", "r"])
    p.add_argument("--tp", type=float, default=15.0)
    p.add_argument("--on_loss", default="cut", choices=["cut", "freeze"])
    p.add_argument("--valid", type=int, default=1, help="ore di validità dell'ordine limite")
    p.add_argument("--max_hours", type=int, default=48)
    p.add_argument("--hold_days", type=float, default=7)
    p.add_argument("--lots", type=float, default=0.10)
    p.add_argument("--swap", type=float, default=12.12)
    p.add_argument("--comm", type=float, default=7.0)
    p.add_argument("--usdchf", type=float, default=0.80)
    p.add_argument("--grid", action="store_true")
    return p.parse_args(argv)


if __name__ == "__main__":
    a = args()
    df = load(a.csv); prof = hourly_profiles(df)
    if not a.grid:
        run(df, prof, a, verbose=True); sys.exit()
    cut = df.index[0] + (df.index[-1] - df.index[0]) * 0.65
    dfi, dfo = df[:cut], df[cut:]
    pi, po = hourly_profiles(dfi), hourly_profiles(dfo)
    rows = []
    for tr, en, (tm, tp), ol, va in itertools.product(["strict", "loose"], ["near", "deep"],
            [("usd", 10), ("usd", 15), ("usd", 20), ("r", 1), ("r", 2)], ["cut", "freeze"], [1, 2]):
        b = args([a.csv, "--trend", tr, "--entry", en, "--tp_mode", tm, "--tp", str(tp), "--on_loss", ol, "--valid", str(va)])
        r = run(df, prof, b); ri = run(dfi, pi, b); ro = run(dfo, po, b)
        if r is None: continue
        rows.append(dict(trend=tr, entry=en, tp=f"{tp}{'$' if tm == 'usd' else 'R'}", loss=ol, valid=va,
                         fills=r["fills"], win=r["win"], risk=r["avg_risk"], trade=r["trade"], swap=r["swap"],
                         total=r["total"], dd=r["dd"], maxlots=r["maxlots"],
                         IS=ri["trade"] if ri else np.nan, OOS=ro["trade"] if ro else np.nan))
    t = pd.DataFrame(rows).sort_values("trade", ascending=False)
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 200)
    print(t.round(2).to_string(index=False))
    print(f"\nTrading > 0: {(t.trade > 0).sum()} su {len(t)} | IS>0 e OOS>0: {((t.IS > 0) & (t.OOS > 0)).sum()} | IS fino a {cut:%Y-%m-%d}")
    t.to_csv("results_vp2.csv", index=False)
