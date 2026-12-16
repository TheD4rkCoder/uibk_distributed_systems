# CLARIFICATION: this file was written with an LLM (Claude)
"""Timeline of the db fault experiments: one row per scenario, each submit as a tick (grey = acknowledged,
red = failed), fault injected at the dashed line. Needs matplotlib.
  python experiments/plot_failover.py experiments/results out.png kill_standby kill_primary ...
"""
import csv
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

src, out, names = sys.argv[1], sys.argv[2], sys.argv[3:]
AT = 15  # fault time used by db_faults.sh
labels = {"kill_primary_default": "kill primary\n(default timeouts)", "kill_primary": "kill primary",
          "kill_standby": "kill standby", "partition_primary": "partition primary", "pause_primary": "pause primary (30 s)",
          "aws_kill_scheduler": "AWS: kill scheduler", "aws_kill_node": "AWS: kill scheduler VM\n(scheduler + db primary)"}

fig, ax = plt.subplots(figsize=(6, 0.45 * len(names) + 0.7))
for row, name in enumerate(reversed(names)):
    rows = list(csv.DictReader(open(os.path.join(src, name + ".csv"))))
    ok = [float(r["t"]) - AT for r in rows if r["ok"] == "True"]
    bad = [float(r["t"]) - AT for r in rows if r["ok"] != "True"]
    ax.scatter(ok, [row] * len(ok), marker="|", s=60, color="#b0b7bf", linewidths=0.8)
    ax.scatter(bad, [row] * len(bad), marker="|", s=60, color="#c0504d", linewidths=0.8)
    if bad:  # outage = failed submits / submit rate (a short blip later on is counted, not the gap up to it)
        rate = len(rows) / (float(rows[-1]["t"]) - float(rows[0]["t"]))
        ax.text(max(bad) + 0.8, row, f"{len(bad) / rate:.0f} s", va="center", fontsize=7, color="#c0504d")
ax.axvline(0, color="black", linestyle="--", linewidth=0.8)
ax.set_yticks(range(len(names)), [labels.get(n, n) for n in reversed(names)], fontsize=8)
ax.set_xlabel("time since fault [s]   (grey: submit acknowledged, red: submit failed)", fontsize=8)
ax.tick_params(axis="x", labelsize=8)
ax.set_ylim(-0.6, len(names) - 0.4)
ax.spines[["top", "right"]].set_visible(False)
fig.tight_layout()
fig.savefig(out, dpi=200)
