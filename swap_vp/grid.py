import sys, itertools
import pandas as pd
from backtest_m1 import load, run, args
df = load(sys.argv[1])
cut = df.index[0] + (df.index[-1] - df.index[0]) * 0.65
rows = []
for mode, lb, (tp, sl), ol in itertools.product(["reversion", "breakout"], [12, 24, 48],
        [(10, 10), (15, 15), (20, 20), (10, 20), (20, 10), (15, 30), (30, 15)], ["cut", "freeze"]):
    a = args([sys.argv[1], "--mode", mode, "--lookback", str(lb), "--tp", str(tp), "--sl", str(sl), "--on_loss", ol])
    r = run(df, a, verbose=False); ri = run(df[:cut], a, verbose=False); ro = run(df[cut:], a, verbose=False)
    rows.append(dict(mode=mode, lb=lb, tp=tp, sl=sl, loss=ol, n=r["n"], win=r["tp"], trade=r["trade"],
                     swap=r["swap"], total=r["total"], wk=r["total"] / r["weeks"], maxlots=r["maxpairs"] * 0.1, dd=r["dd"],
                     trade_IS=ri["trade"], trade_OOS=ro["trade"]))
t = pd.DataFrame(rows).sort_values("trade", ascending=False)
pd.set_option("display.width", 250); pd.set_option("display.max_rows", 200)
print(t.round(2).to_string(index=False))
print("\nconfig con trading > 0:", (t.trade > 0).sum(), "su", len(t), "| IS>0 e OOS>0:", ((t.trade_IS > 0) & (t.trade_OOS > 0)).sum())
print("periodo IS fino a", cut)
t.to_csv("results_grid.csv", index=False)
