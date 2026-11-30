"""
Backtest su dati M1 MT5 (prezzi BID + colonna SPREAD in punti):
entrata direzionale su Volume Profile orario -> congelamento con copertura -> incasso swap.

Esecuzione
- Decisione alla chiusura di ogni ora: VP delle ultime `lookback` ore costruito dalle barre M1
  (tick volume sul prezzo tipico, bin 1 pip): POC / VAH / VAL (70%).
- Entrata all'open M1 successivo: LONG su A all'ask (bid+spread), SHORT su B al bid.
- Uscita monitorata minuto per minuto: long valutato al bid, short all'ask.
  Se TP e SL cadono nello stesso minuto: prima lo SL (prudente).
- TP raggiunto -> si apre la gamba opposta: P&L congelato. A fine detenzione si paga uno spread in chiusura.
- SL: 'cut' chiude | 'freeze' congela la perdita.
- Swap: solo sulla gamba SHORT di B, per giorno di calendario (A swap-free). Conteggiato solo fino alla fine dei dati.
"""
import argparse, math
import numpy as np
import pandas as pd

PIP = 1e-4; PT = 1e-5


def load(path):
    df = pd.read_csv(path, sep="\t")
    df.columns = [c.strip().strip("<>").lower() for c in df.columns]
    ts = pd.to_datetime(df["date"] + " " + df["time"], format="%Y.%m.%d %H:%M:%S")
    out = pd.DataFrame({k: df[k].astype(float) for k in ("open", "high", "low", "close", "tickvol", "spread")})
    out.index = ts
    return out




def run(df, a, verbose=True):
    O, H, L, C = (df[k].values for k in ("open", "high", "low", "close"))
    V = df["tickvol"].values; S = df["spread"].values * PT
    T = df.index
    typ = (H + L + C) / 3
    pip_usd = 10 / a.usdchf * a.lots
    comm_leg = a.comm * a.lots
    med_spread_usd = np.median(S) / PIP * pip_usd
    tp_pips, sl_pips = a.tp / pip_usd, a.sl / pip_usd
    # chiusure orarie: ultima barra M1 di ogni ora
    hour = T.floor("h")
    is_last = np.r_[hour[1:] != hour[:-1], True]
    ends = np.nonzero(is_last)[0]
    lb = a.lookback * 60
    cycles = []
    nxt = 0
    for e in ends:
        if e < lb or e < nxt or e + 1 >= len(df):
            continue
        w0 = e - lb + 1
        p, v = typ[w0:e + 1], V[w0:e + 1]
        lo = p.min(); nb = int((p.max() - lo) / PIP) + 1
        bins = np.bincount(((p - lo) / PIP).astype(int), weights=v, minlength=nb)
        poc = int(bins.argmax()); tot = bins.sum(); acc = bins[poc]; i0 = i1 = poc
        while acc < 0.7 * tot and (i0 > 0 or i1 < nb - 1):
            up = bins[i1 + 1] if i1 < nb - 1 else -1; dn = bins[i0 - 1] if i0 > 0 else -1
            if up >= dn: i1 += 1; acc += up
            else: i0 -= 1; acc += dn
        vah, val = lo + (i1 + 1) * PIP, lo + i0 * PIP
        side = 0
        if C[e] < val: side = 1 if a.mode == "reversion" else -1
        elif C[e] > vah: side = -1 if a.mode == "reversion" else 1
        if side == 0: continue
        k = e + 1
        entry = O[k] + (S[k] if side > 0 else 0.0)
        tp_px = entry + side * tp_pips * PIP; sl_px = entry - side * sl_pips * PIP
        # serie valutate: long -> bid ; short -> ask
        j = k; res = None
        limit = min(len(df), k + a.max_hours * 60) if a.max_hours else len(df)
        while j < limit:
            if side > 0:
                hit_sl = L[j] <= sl_px; hit_tp = H[j] >= tp_px
            else:
                hit_sl = H[j] + S[j] >= sl_px; hit_tp = L[j] + S[j] <= tp_px
            if hit_sl: res = "SL"; break
            if hit_tp: res = "TP"; break
            j += 1
        if res is None:
            if j >= len(df): break
            res = "TIME"; j = limit - 1
            px = C[j] if side > 0 else C[j] + S[j]
            pnl = side * (px - entry) / PIP * pip_usd
        else:
            pnl = a.tp if res == "TP" else -a.sl
        hours = (T[j] - T[k]).total_seconds() / 3600
        froze = res in ("TP", "TIME") or a.on_loss == "freeze"
        end_hold = min(T[j] + pd.Timedelta(days=a.hold_days), T[-1]) if froze else T[j]
        days_short = 0.0
        if side < 0: days_short += hours / 24                     # fase direzionale short su B
        if froze: days_short += (end_hold - T[j]).total_seconds() / 86400
        swap = days_short * a.swap * a.lots
        cost = comm_leg * (2 if froze else 1) + (med_spread_usd if froze else 0.0)
        cycles.append(dict(t0=T[k], t_freeze=T[j], t_end=end_hold, side=side, res=res, pnl=pnl,
                           hours=hours, froze=froze, swap=swap, cost=cost))
        nxt = j + 1 + a.cooldown * 60
    cy = pd.DataFrame(cycles)
    if cy.empty:
        return None
    # coppie aperte simultaneamente
    fr = cy[cy.froze]
    ev = sorted([(t, 1) for t in fr.t_freeze] + [(t, -1) for t in fr.t_end])
    cur = mx = 0
    for _, d in ev: cur += d; mx = max(mx, cur)
    trade = cy.pnl.sum() - cy.cost.sum()
    eq = (cy.pnl - cy.cost).cumsum()
    out = dict(n=len(cy), tp=(cy.res == "TP").mean(), sl=(cy.res == "SL").mean(), time=(cy.res == "TIME").mean(),
               hours=cy.hours.median(), dir=cy.pnl.sum(), cost=cy.cost.sum(), trade=trade, swap=cy.swap.sum(),
               total=trade + cy.swap.sum(), maxpairs=mx, dd=(eq.cummax() - eq).max(),
               weeks=(df.index[-1] - df.index[0]).days / 7, cy=cy)
    if verbose:
        print(f"Dati {df.index[0]:%Y-%m-%d} -> {df.index[-1]:%Y-%m-%d} ({out['weeks']:.1f} sett.), spread mediano {np.median(S)/PIP:.2f} pip")
        print(f"Regole: {a.mode} lookback {a.lookback}h, {a.lots} lotti, TP ${a.tp} ({tp_pips:.1f} pip), SL ${a.sl} ({sl_pips:.1f} pip), perdita={a.on_loss}, hold {a.hold_days} g")
        print(f"Cicli {out['n']} | TP {out['tp']:.1%} SL {out['sl']:.1%} TIME {out['time']:.1%} | durata mediana {out['hours']:.1f} h")
        print(f"Trading: P&L ${out['dir']:,.2f} - costi ${out['cost']:,.2f} = ${trade:,.2f} | drawdown max ${out['dd']:,.2f}")
        print(f"Swap ${out['swap']:,.2f} | TOTALE ${out['total']:,.2f} = ${out['total']/out['weeks']:,.2f}/sett. | coppie aperte max {mx} ({mx*a.lots:.2f} lotti per lato)")
    return out


def args(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("csv")
    p.add_argument("--mode", default="reversion", choices=["reversion", "breakout"])
    p.add_argument("--lookback", type=int, default=24)
    p.add_argument("--lots", type=float, default=0.10)
    p.add_argument("--tp", type=float, default=15.0)
    p.add_argument("--sl", type=float, default=15.0)
    p.add_argument("--on_loss", default="cut", choices=["cut", "freeze"])
    p.add_argument("--max_hours", type=int, default=48)
    p.add_argument("--hold_days", type=float, default=7)
    p.add_argument("--swap", type=float, default=12.12)
    p.add_argument("--comm", type=float, default=7.0)
    p.add_argument("--usdchf", type=float, default=0.80)
    p.add_argument("--cooldown", type=int, default=0, help="ore di pausa dopo ogni ciclo")
    return p.parse_args(argv)


if __name__ == "__main__":
    a = args()
    run(load(a.csv), a)
