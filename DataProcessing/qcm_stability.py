#!/usr/bin/env python3
"""
QCM long-term stability / drift analysis.

For a long deposition at constant conditions it reports, per channel:
  - linear drift of the rate (%/h, with CI that accounts for autocorrelation)
  - first-vs-last window comparison
  - jumps between bins
  - frequency shift and the first-order sensitivity loss from crystal loading
  - Allan deviation of the rate (which noise / drift dominates at which timescale)
and, optionally, the drift of the ratio between two channels.

Usage:
    python qcm_stability.py [qcm_stability.ini]

Requires qcm_analysis.py in the same folder.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt

from qcm_analysis import load_config, load_log, label_segments, parse_int_list

T975 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365,
        8: 2.306, 9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179, 13: 2.160,
        14: 2.145, 15: 2.131, 16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093,
        20: 2.086}


def t_crit(dof):
    dof = max(int(dof), 1)
    return T975.get(dof, 2.0 if dof <= 60 else 1.96)


# ----------------------------------------------------------------- window
def select_window(df, sec, segs):
    mode = sec.get("mode", "all").strip().lower()
    tmin, tmax = df["Time_s"].min(), df["Time_s"].max()
    if mode == "all":
        t0, t1 = tmin, tmax
    elif mode == "interval":
        t0, t1 = sec.getfloat("t_start"), sec.getfloat("t_end")
    elif mode == "label":
        label = sec.get("label", "").strip().lower()
        matches = [s for s in segs if s["label"].lower() == label]
        if not matches:
            sys.exit(f"Label '{sec.get('label')}' not found in log")
        occ = sec.get("occurrence", "longest").strip().lower()
        if occ == "longest":
            s = max(matches, key=lambda s: s["t1"] - s["t0"])
        elif occ == "first":
            s = matches[0]
        elif occ == "last":
            s = matches[-1]
        else:
            k = int(occ)
            if not 1 <= k <= len(matches):
                sys.exit(f"Label has only {len(matches)} occurrence(s)")
            s = matches[k - 1]
        t0, t1 = s["t0"], s["t1"]
    else:
        sys.exit("window mode must be all, label or interval")
    t0 += sec.getfloat("trim_start_s", 0.0)
    t1 -= sec.getfloat("trim_end_s", 0.0)
    if t1 <= t0:
        sys.exit("Window is empty after trimming")
    return t0, t1


# ---------------------------------------------------------------- binning
def bin_channel(d, t0, t1, bin_s, rate_col, sign, min_n, nbins):
    """Per-bin stats of one channel, indexed 0..nbins-1 (NaN where no data)."""
    d = d[(d["Time_s"] >= t0) & (d["Time_s"] <= t1)].dropna(subset=[rate_col]).copy()
    cols = ["n", "rate", "rate_corr", "rate_fit", "std", "freq"]
    if d.empty:
        return pd.DataFrame(np.nan, index=range(nbins), columns=cols), np.nan
    f_ref = d["Frequency_Hz"].iloc[0]
    d["idx"] = ((d["Time_s"] - t0) // bin_s).astype(int)
    d["rate"] = sign * d[rate_col]
    d["rate_corr"] = d["rate"] * (f_ref / d["Frequency_Hz"]) ** 2

    g = d.groupby("idx")
    d["dt"] = d["Time_s"] - g["Time_s"].transform("mean")
    d["df"] = d["Frequency_Hz"] - g["Frequency_Hz"].transform("first")
    d["dtdf"] = d["dt"] * d["df"]
    d["dt2"] = d["dt"] ** 2
    g = d.groupby("idx")

    out = pd.DataFrame({
        "n": g["rate"].size(),
        "rate": g["rate"].mean(),
        "rate_corr": g["rate_corr"].mean(),
        "std": g["rate"].std(),
        "freq": g["Frequency_Hz"].mean(),
    })
    sums = g[["dtdf", "dt2"]].sum()
    out["rate_fit"] = sign * sums["dtdf"] / sums["dt2"].replace(0, np.nan)
    out = out.reindex(range(nbins))
    out.loc[out["n"].fillna(0) < min_n, cols[1:]] = np.nan
    return out[cols], f_ref


# ------------------------------------------------------------- statistics
def linear_trend(t_h, y):
    """OLS of y vs time (h). CI is widened for lag-1 autocorrelation of residuals."""
    m = np.isfinite(t_h) & np.isfinite(y)
    t, v = t_h[m], y[m]
    n = len(v)
    if n < 6:
        return None
    A = np.vstack([t, np.ones(n)]).T
    (slope, icpt), *_ = np.linalg.lstsq(A, v, rcond=None)
    res = v - (slope * t + icpt)
    rho = np.corrcoef(res[:-1], res[1:])[0, 1]
    rho = 0.0 if not np.isfinite(rho) else rho
    n_eff = max(n * (1 - rho) / (1 + rho), 4.0) if rho > 0 else float(n)
    sxx = ((t - t.mean()) ** 2).sum()
    se = np.sqrt((res ** 2).sum() / (n - 2) / sxx) * np.sqrt(n / n_eff)
    ci = t_crit(round(n_eff) - 2) * se
    mean = v.mean()
    return {"n": n, "n_eff": n_eff, "rho": rho, "slope": slope, "ci": ci,
            "mean": mean, "pct_h": slope / abs(mean) * 100,
            "ci_pct_h": ci / abs(mean) * 100,
            "total_pct": slope * (t.max() - t.min()) / abs(mean) * 100,
            "icpt": icpt, "significant": abs(slope) > ci}


def allan(y, tau0):
    """Overlapping Allan deviation of the fractional rate, in %."""
    y = np.asarray(y, float)
    ok = np.isfinite(y)
    if ok.sum() < 30:
        return None
    idx = np.arange(len(y))
    y = np.interp(idx, idx[ok], y[ok])
    y = y / y.mean()
    N = len(y)
    c = np.concatenate([[0.0], np.cumsum(y)])
    ms = np.unique(np.round(np.logspace(0, np.log10(max(N // 3, 2)), 30)).astype(int))
    taus, ad = [], []
    for m in ms:
        if N - 2 * m + 1 < 2:
            break
        avg = (c[m:] - c[:-m]) / m
        d = avg[m:] - avg[:-m]
        taus.append(m * tau0)
        ad.append(np.sqrt(0.5 * np.mean(d ** 2)) * 100)
    return np.array(taus), np.array(ad)


def find_jumps(t_h, y, k):
    d = np.diff(y)
    ok = np.isfinite(d)
    if ok.sum() < 10:
        return []
    med = np.median(d[ok])
    sig = 1.4826 * np.median(np.abs(d[ok] - med))
    if sig == 0:
        return []
    mean = np.nanmean(y)
    out = []
    for i in np.where(ok & (np.abs(d - med) > k * sig))[0]:
        out.append((t_h[i + 1], d[i] / abs(mean) * 100))
    return out


def window_mean(t_h, y, lo, hi):
    m = (t_h >= lo) & (t_h < hi) & np.isfinite(y)
    return (y[m].mean(), y[m].std(ddof=1) if m.sum() > 1 else np.nan, m.sum()) \
        if m.any() else (np.nan, np.nan, 0)


# ------------------------------------------------------------------- plot
def make_plot(chs, t_h, bins, series, trends, ratio, ratio_trend, adev,
              devs, use_corr, ratio_name):
    colors = plt.rcParams["axes.prop_cycle"].by_key()["color"]
    fig, ax = plt.subplots(3, 2, figsize=(13, 10))
    for i, ch in enumerate(chs):
        c = colors[i % len(colors)]
        lab = f"Ch {ch} (dev {devs[ch]})"
        b, y, tr = bins[ch], series[ch], trends[ch]
        ax[0][0].plot(t_h, y, color=c, lw=1, label=lab)
        ax[0][0].fill_between(t_h, y - b["std"], y + b["std"], color=c, alpha=0.15, lw=0)
        mean = np.nanmean(y)
        ax[0][1].plot(t_h, (y / mean - 1) * 100, color=c, lw=1, label=lab)
        if tr:
            ax[0][1].plot(t_h, (tr["slope"] * t_h + tr["icpt"]) / mean * 100 - 100,
                          color=c, ls="--", lw=1.2)
        ax[1][0].plot(t_h, b["freq"] - b["freq"].dropna().iloc[0], color=c, lw=1, label=lab)
        ax[2][1].plot(t_h, b["std"] / np.abs(b["rate"]) * 100, color=c, lw=1, label=lab)
        if adev[ch] is not None:
            ax[2][0].loglog(*adev[ch], "o-", color=c, ms=3, lw=1, label=lab)

    ax[0][0].set_ylabel("rate (Hz/s)" + (", loading-corrected" if use_corr else ""))
    ax[0][0].set_title("Rate (bin mean ± 1 SD)", fontsize=10)
    ax[0][1].set_ylabel("deviation from mean (%)")
    ax[0][1].set_title("Normalised rate with linear trend (dashed)", fontsize=10)
    if ratio is not None:
        ax[1][1].plot(t_h, (ratio / np.nanmean(ratio) - 1) * 100, color="k", lw=1)
        if ratio_trend:
            ax[1][1].plot(t_h, (ratio_trend["slope"] * t_h + ratio_trend["icpt"])
                          / ratio_trend["mean"] * 100 - 100, "r--", lw=1.2)
        ax[1][1].set_title(f"Ratio {ratio_name}, deviation from mean", fontsize=10)
        ax[1][1].set_ylabel("%")
    else:
        ax[1][1].axis("off")
    ax[1][0].set_ylabel("Δf from window start (Hz)")
    ax[1][0].set_title("Frequency shift (crystal loading)", fontsize=10)
    ax[2][0].set_xlabel("averaging time τ (s)")
    ax[2][0].set_ylabel("Allan deviation of rate (%)")
    ax[2][0].set_title("Allan deviation (slope +1 = drift, -0.5 = white noise)", fontsize=10)
    ax[2][1].set_ylabel("within-bin SD / rate (%)")
    ax[2][1].set_title("Short-term noise vs time", fontsize=10)
    for a in (ax[0][0], ax[0][1], ax[1][0], ax[1][1], ax[2][1]):
        a.set_xlabel("time in window (h)")
    for a in ax.ravel():
        if a.has_data():
            a.grid(alpha=0.3, which="both")
    ax[0][0].legend(fontsize=8)
    fig.tight_layout()
    return fig


# ------------------------------------------------------------------- main
def main():
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else "qcm_stability.ini"
    cfg = load_config(cfg_path)
    base = Path(cfg_path).resolve().parent

    def rel(p):
        p = Path(p)
        return p if p.is_absolute() else base / p

    a = cfg["analysis"]
    rate_col = a.get("rate_column", "Rate60pt_Hz_s")
    sign = -1.0 if a.getboolean("invert_rate", False) else 1.0
    bin_s = a.getfloat("bin_s", 120.0)
    min_n = a.getint("min_bin_samples", 20)
    use_corr = a.getboolean("loading_correction", False)
    cmp_min = a.getfloat("compare_window_min", 30.0)
    base_s = a.getfloat("allan_base_s", 10.0)
    jump_k = a.getfloat("jump_threshold", 5.0)
    ratio_ch = parse_int_list(a.get("ratio_channels", ""))
    if ratio_ch and len(ratio_ch) != 2:
        sys.exit("ratio_channels needs exactly two channels, e.g. 1,2")

    df = load_log(rel(cfg["input"]["log_file"]))
    if rate_col not in df.columns:
        sys.exit(f"Column '{rate_col}' not in log")
    segs = label_segments(df)
    t0, t1 = select_window(df, cfg["window"], segs)
    dur_h = (t1 - t0) / 3600
    nbins = int((t1 - t0) // bin_s) + 1
    t_h = (np.arange(nbins) + 0.5) * bin_s / 3600

    all_ch = sorted(int(c) for c in df["Channel"].unique())
    chs = parse_int_list(a.get("channels", "")) or all_ch
    if ratio_ch:
        chs = sorted(set(chs) | set(ratio_ch))

    bins, series, trends, adev, devs, fref = {}, {}, {}, {}, {}, {}
    notes = []
    for ch in chs:
        d = df[df["Channel"] == ch]
        b, f0 = bin_channel(d, t0, t1, bin_s, rate_col, sign, min_n, nbins)
        if b["rate"].notna().sum() < 6:
            notes.append(f"Ch{ch}: too little data in window, skipped")
            continue
        bins[ch], fref[ch] = b, f0
        devs[ch] = int(d["DeviceId"].iloc[0]) if "DeviceId" in d else "?"
        series[ch] = (b["rate_corr"] if use_corr else b["rate"]).to_numpy()
        trends[ch] = linear_trend(t_h, series[ch])
        bb, _ = bin_channel(d, t0, t1, base_s, rate_col, sign, 3,
                            int((t1 - t0) // base_s) + 1)
        adev[ch] = allan((bb["rate_corr"] if use_corr else bb["rate"]).to_numpy(), base_s)
    chs = [c for c in chs if c in bins]
    if not chs:
        sys.exit("No channel has data in the selected window")

    # ----------------------------------------------------------- report
    L = [f"Log: {cfg['input']['log_file']}",
         f"Window: {t0:.0f} .. {t1:.0f} s  ({dur_h:.2f} h), bin = {bin_s:g} s, "
         f"{nbins} bins",
         f"Rate column: {rate_col}, unit Hz/s{' (sign inverted)' if sign < 0 else ''}; "
         f"loading correction in main analysis: {'ON' if use_corr else 'off'}", ""]

    for ch in chs:
        b, y, tr = bins[ch], series[ch], trends[ch]
        L.append(f"=== Ch {ch} (dev {devs[ch]}) ===")
        valid = np.isfinite(y)
        L.append(f"bins used: {valid.sum()}/{nbins}")
        if tr:
            sd = np.nanstd(y, ddof=1)
            L.append(f"mean rate {tr['mean']:.4f} Hz/s | SD of bins {sd:.4f} "
                     f"({sd / abs(tr['mean']) * 100:.2f} %) | "
                     f"min/max bin {np.nanmin(y):.4f} / {np.nanmax(y):.4f}")
            verdict = "SIGNIFICANT" if tr["significant"] else "not significant"
            L.append(f"linear drift: {tr['pct_h']:+.3f} %/h  (95 % CI ±{tr['ci_pct_h']:.3f})  "
                     f"-> {verdict}; over window {tr['total_pct']:+.2f} %")
            L.append(f"   residual lag-1 autocorr {tr['rho']:.2f}, effective n "
                     f"{tr['n_eff']:.0f} of {tr['n']}")
        # raw vs corrected trend
        for name, arr in (("raw rate", b["rate"].to_numpy()),
                          ("loading-corrected", b["rate_corr"].to_numpy())):
            t2 = linear_trend(t_h, arr)
            if t2:
                L.append(f"   trend, {name}: {t2['pct_h']:+.3f} %/h (±{t2['ci_pct_h']:.3f})")
        t3 = linear_trend(t_h, b["rate_fit"].to_numpy())
        if t3:
            L.append(f"   trend, rate from frequency fit per bin: {t3['pct_h']:+.3f} %/h "
                     f"(±{t3['ci_pct_h']:.3f})  [independent of the rate filter]")

        # first vs last
        cw = cmp_min / 60
        m1, s1, n1 = window_mean(t_h, y, 0, cw)
        m2, s2, n2 = window_mean(t_h, y, dur_h - cw, dur_h + 1)
        if n1 and n2:
            L.append(f"first {cmp_min:g} min: {m1:.4f} (SD of bins {s1:.4f}, n={n1}) | "
                     f"last {cmp_min:g} min: {m2:.4f} (SD {s2:.4f}, n={n2}) | "
                     f"change {(m2 / m1 - 1) * 100:+.2f} %")

        # frequency / loading
        fv = b["freq"].dropna()
        shift = fv.iloc[-1] - fv.iloc[0]
        sens = ((fv.iloc[-1] / fv.iloc[0]) ** 2 - 1) * 100
        L.append(f"frequency shift in window: {shift:.0f} Hz "
                 f"({shift / fv.iloc[0] * 100:+.3f} %) -> first-order sensitivity "
                 f"change {sens:+.2f} % (df/dt ~ f^2)")

        # jumps
        jumps = find_jumps(t_h, y, jump_k)
        if jumps:
            L.append(f"jumps (> {jump_k:g} robust sigma between bins): "
                     + ", ".join(f"{t:.2f} h ({p:+.2f} %)" for t, p in jumps[:10])
                     + (" ..." if len(jumps) > 10 else ""))
        else:
            L.append("jumps: none detected")

        noise = np.nanmedian(b["std"] / np.abs(b["rate"])) * 100
        L.append(f"short-term noise (median within-bin SD / rate): {noise:.2f} %")
        if adev[ch] is not None:
            tau, ad = adev[ch]
            i_min = int(np.argmin(ad))
            L.append(f"Allan deviation: {ad[0]:.3f} % at {tau[0]:g} s, minimum "
                     f"{ad[i_min]:.3f} % at {tau[i_min]:g} s, {ad[-1]:.3f} % at {tau[-1]:g} s")
        L.append("")

    # ratio
    ratio, ratio_trend, ratio_name = None, None, ""
    if ratio_ch and all(c in bins for c in ratio_ch):
        ya, yb = series[ratio_ch[0]], series[ratio_ch[1]]
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = ya / yb
        ratio_name = f"Ch{ratio_ch[0]}/Ch{ratio_ch[1]}"
        ratio_trend = linear_trend(t_h, ratio)
        L.append(f"=== Ratio {ratio_name} ===")
        if ratio_trend:
            rt = ratio_trend
            L.append(f"mean {rt['mean']:.4f} | drift {rt['pct_h']:+.3f} %/h "
                     f"(95 % CI ±{rt['ci_pct_h']:.3f}) -> "
                     f"{'SIGNIFICANT' if rt['significant'] else 'not significant'}; "
                     f"over window {rt['total_pct']:+.2f} %")
        L.append("Reading: ratio flat while rates drift -> common cause (source, power, "
                 "pressure). Ratio drifts -> sensor-specific (crystal loading, "
                 "temperature, geometry).")
        L.append("")

    if notes:
        L += ["Notes:"] + [f"  - {n}" for n in notes] + [""]
    L.append("Notes on interpretation: drift CI uses bin means with an autocorrelation "
             "correction; QCM rate drift mixes real source drift, crystal loading "
             "(partly removed by loading_correction, first order only) and temperature "
             "effects (not measured here). Allan deviation: slope about -0.5 = white "
             "noise, ~0 = flicker floor, +1 = linear drift.")
    report = "\n".join(L)
    print(report)

    rf = rel(cfg["output"].get("results_file", "stability.txt"))
    rf.write_text(report + "\n", encoding="utf-8")
    print(f"\nSaved: {rf}")

    # CSV
    rows = pd.DataFrame({"time_h": t_h})
    for ch in chs:
        for col in ("n", "rate", "rate_corr", "rate_fit", "std", "freq"):
            rows[f"ch{ch}_{col}"] = bins[ch][col].to_numpy()
    if ratio is not None:
        rows["ratio"] = ratio
    cf = rel(cfg["output"].get("csv_file", "stability_bins.csv"))
    rows.to_csv(cf, index=False)
    print(f"Saved: {cf}")

    fig = make_plot(chs, t_h, bins, series, trends, ratio, ratio_trend, adev,
                    devs, use_corr, ratio_name)
    if cfg["output"].getboolean("save_plot", True):
        pf = rel(cfg["output"].get("plot_file", "stability.png"))
        fig.savefig(pf, dpi=150)
        print(f"Saved: {pf}")
    if cfg["output"].getboolean("show_plot", True):
        plt.show()


if __name__ == "__main__":
    main()