"""Figures for the Bloomcall report, generated from results/. uv run --no-project --with matplotlib python -I paper/figures.py"""
import json
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager

ROOT = Path(__file__).resolve().parent.parent
R = ROOT / "results"
OUT = ROOT / "paper" / "figures"
for f in ("/System/Library/Fonts/Helvetica.ttc",):
    try:
        font_manager.fontManager.addfont(f)
    except Exception:
        pass
DB, CL, INK, MUTE, GRID = "#2F6EBA", "#D9622B", "#2B2B2B", "#6B6B6B", "#E6E6E6"
plt.rcParams.update({"font.family": "Helvetica", "font.size": 8, "axes.titlesize": 8.5, "axes.titleweight": "bold",
                     "axes.edgecolor": "#888888", "axes.labelcolor": INK, "xtick.color": "#555555", "ytick.color": "#555555",
                     "axes.spines.top": False, "axes.spines.right": False, "axes.linewidth": 0.7,
                     "xtick.major.width": 0.6, "ytick.major.width": 0.6, "pdf.fonttype": 42,
                     "savefig.bbox": "tight", "savefig.pad_inches": 0.03})

e4 = {json.loads(l)["id"]: json.loads(l) for l in (R / "experiment-4/batch-48.jsonl").read_text().splitlines() if l.strip()}
runs = {}
for l in (R / "experiment-5/claude-main.jsonl").read_text().splitlines():
    r = json.loads(l); runs[r["task_id"]] = r
for l in (R / "experiment-5/claude-pilot.jsonl").read_text().splitlines():
    r = json.loads(l)
    if r["task_id"] in ("glean-23dd3d7377ce", "cowrie-c27336e47011"):
        runs[r["task_id"]] = r

fig, (ax, bx) = plt.subplots(1, 2, figsize=(7.0, 2.35), gridspec_kw={"wspace": 0.32})

# (a) paired cost per task
ids = sorted(runs, key=lambda i: e4[i]["darkbloom_microusd"])
d = [e4[i]["darkbloom_microusd"] / 1e4 for i in ids]
c = [runs[i]["claude_microusd"] / 1e4 for i in ids]
x = list(range(1, len(ids) + 1))
ax.set_yscale("log")
for v in (0.1, 1, 10, 100):
    ax.axhline(v, color=GRID, lw=0.6, zorder=0)
ax.vlines(x, d, c, color="#CFCFCF", lw=1.1, zorder=1)
ax.scatter(x, c, s=16, color=CL, zorder=3, edgecolor="white", linewidth=0.4)
ax.scatter(x, d, s=16, color=DB, zorder=3, edgecolor="white", linewidth=0.4)
ax.set_ylim(0.06, 120)
ax.set_yticks([0.1, 1, 10, 100]); ax.set_yticklabels(["0.1\u00a2", "1\u00a2", "10\u00a2", "$1"])
ax.set_xticks([]); ax.set_xlim(0, len(ids) + 1)
ax.set_xlabel("22 tasks, ordered by Darkbloom's cost")
ax.text(1.0, 32, "Claude Opus 5.5 alone", color=CL, fontsize=7.5, fontweight="bold")
ax.text(9.5, 0.085, "Darkbloom (qwen4-35b-a3b)", color=DB, fontsize=7.5, fontweight="bold")
ax.set_title("(a)  Claude alone cost more on all 22 tasks", loc="left")
ax.text(len(ids) + 0.6, 0.6, "median gap\n35\u00d7", color=MUTE, fontsize=7, ha="right", va="center")

# (b) break-even
c_mean = 18.37
d_mean = sum(r["darkbloom_microusd"] for r in e4.values()) / 1e4 / len(e4)
ps = [i / 200 for i in range(201)]
casc = [d_mean + (1 - p) * c_mean for p in ps]
be = d_mean / c_mean
for v in (5, 10, 15, 20):
    bx.axhline(v, color=GRID, lw=0.6, zorder=0)
bx.fill_between([p * 100 for p in ps], casc, c_mean, where=[p >= be for p in ps], color=DB, alpha=0.10, lw=0, zorder=1)
bx.plot([0, 100], [c_mean, c_mean], color=CL, lw=1.6, zorder=2)
bx.plot([p * 100 for p in ps], casc, color=DB, lw=1.6, zorder=2)
pm = 40 / 48
cm = d_mean + (1 - pm) * c_mean
bx.scatter([be * 100], [c_mean], s=18, color=INK, zorder=4)
bx.annotate("break-even: 1 task in 8", (be * 100, c_mean), xytext=(be * 100 + 4, c_mean + 3.6), fontsize=7, color=INK,
            arrowprops=dict(arrowstyle="-", color=INK, lw=0.6))
bx.scatter([pm * 100, pm * 100], [c_mean, cm], s=18, color=[CL, DB], zorder=4, edgecolor="white", linewidth=0.4)
bx.annotate("", xy=(pm * 100, cm + 0.5), xytext=(pm * 100, c_mean - 0.5),
            arrowprops=dict(arrowstyle="<->", color=INK, lw=0.8))
bx.text(pm * 100 - 2.5, 15.2, "measured: 83% solved,\n13.1\u00a2 saved a task", fontsize=7, ha="right", va="center", color=INK)
bx.text(40, c_mean + 1.0, "Claude alone", color=CL, fontsize=7.5, fontweight="bold")
bx.text(40, 9.6, "Darkbloom first", color=DB, fontsize=7.5, fontweight="bold", rotation=-24, ha="center", va="center", rotation_mode="anchor")
bx.set_xlim(0, 100); bx.set_ylim(0, 25)
bx.set_xticks([0, 25, 50, 75, 100]); bx.set_xticklabels(["0%", "25%", "50%", "75%", "100%"])
bx.set_yticks([0, 5, 10, 15, 20]); bx.set_yticklabels(["0\u00a2", "5\u00a2", "10\u00a2", "15\u00a2", "20\u00a2"])
bx.set_xlabel("share of tasks Darkbloom solves")
bx.set_ylabel("cost per task")
bx.set_title("(b)  Starting on Darkbloom pays above 12%", loc="left")
ax.set_ylabel("cost per task")
fig.savefig(OUT / "results.pdf")
print("break-even %.3f d_mean %.3f cascade@83.3%% %.2f gap %.2f" % (be, d_mean, cm, c_mean - cm))
