"""Figures from summary.json (no model calls).

    uv run --with matplotlib python eval/budget_faults/plot.py eval/budget_faults/results

matplotlib is used only here and is not added to the project dependencies.
Palette: the validated reference categorical slots 1-5 (light). Four slots are below 3:1
contrast, so every bar carries a visible value label and results.md has the tables.
"""

import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

STRATEGIES = [("none", "No recovery"), ("restart", "Full restart (oracle)"),
              ("selective", "PR15 selective (oracle)"), ("wrstart", "Worker restart"),
              ("wrckpt", "Checkpoint resume")]
COLORS = dict(zip([s for s, _ in STRATEGIES],
                  ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac"]))
FAULTS = [("tool1", "Tool-call budget"), ("gen128", "Generation budget"),
          ("turn1", "Turn budget"), ("tool1all", "Tool budget, all batch 1"),
          ("tight-tool1", "Tool budget, 1-batch Lead")]
TEXT, MUTED, GRID = "#191919", "#666666", "#e6e6e6"


def panel(ax, summary, fault, title, metric, fmt):
    rows = range(len(STRATEGIES))
    for i, (key, _) in enumerate(STRATEGIES):
        s = summary.get(f"{fault}-{key}")
        if s is None or s.get(metric) is None:
            ax.text(0, i, "  not run", va="center", ha="left", color=MUTED, fontsize=7)
            continue
        v = s[metric]
        ax.barh(i, v, height=0.6, color=COLORS[key], edgecolor="white", linewidth=2)
        ax.text(v, i, f" {fmt(v)} " if v >= 0 else f" {fmt(v)} ", va="center",
                ha="left" if v >= 0 else "right", color=TEXT, fontsize=8)
    ax.set_yticks(list(rows), [label for _, label in STRATEGIES], fontsize=8, color=TEXT)
    ax.set_ylim(len(STRATEGIES) - 0.5, -0.5)
    ax.set_title(title, fontsize=9, color=TEXT, loc="left")
    ax.axvline(0, color=MUTED, linewidth=0.8)
    ax.grid(axis="x", color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.tick_params(axis="x", colors=MUTED, labelsize=7)


def figure(summary, metric, fmt, xlabel, path, xlim=None, kilo=False):
    fig, axes = plt.subplots(1, len(FAULTS), figsize=(3.2 * len(FAULTS), 2.8), sharex=True)
    values = [s[metric] for s in summary.values() if s.get(metric) is not None]
    lo, hi = min(0, min(values)), max(0, max(values))
    pad = 0.35 * (hi - lo)
    for ax, (fault, title) in zip(axes, FAULTS):
        panel(ax, summary, fault, title, metric, fmt)
        ax.set_xlim(*(xlim or (lo - (pad if lo < 0 else 0), hi + pad)))
        if kilo:
            ax.xaxis.set_major_formatter(lambda x, _: f"{x / 1000:.0f}k")
        ax.set_xlabel(xlabel, fontsize=7, color=MUTED)
    for ax in axes[1:]:
        ax.tick_params(axis="y", labelleft=False, left=False)
    fig.tight_layout()
    fig.savefig(path, dpi=200)
    plt.close(fig)


def main():
    out = Path(sys.argv[1])
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    figs = out / "figures"
    figs.mkdir(exist_ok=True)
    figure(summary, "success", lambda v: f"{v * 10:.0f}/10", "graded correct",
           figs / "success.png", xlim=(0, 1.35))
    figure(summary, "mean_delta_tokens_vs_clean", lambda v: f"{v / 1000:+.1f}k",
           "mean Δ solve tokens vs clean", figs / "delta_tokens.png", kilo=True)
    figure(summary, "mean_recovery_tokens", lambda v: f"{v / 1000:.1f}k",
           "mean recovery tokens", figs / "recovery_tokens.png", kilo=True)
    figure(summary, "mean_delta_seconds_vs_clean", lambda v: f"{v:+.1f}s",
           "mean Δ solve seconds vs clean", figs / "delta_seconds.png")
    print(f"Wrote figures to {figs}")


if __name__ == "__main__":
    main()
