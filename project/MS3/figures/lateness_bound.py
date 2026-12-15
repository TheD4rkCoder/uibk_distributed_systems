# CLARIFICATION: written with an LLM (Claude). Worst-case extra wait of a due run, from the default config.
import sys
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

POLL_S, LONG_POLL_S, CLAIM_TIMEOUT_S = 0.5, 20, 30
cases = [
    ("1 scheduler (MS2)", POLL_S, "#9aa5b1"),
    ("N schedulers, fill ready list\nwithout demand (step 1)", CLAIM_TIMEOUT_S, "#c0504d"),
    ("N schedulers, fill only for\nwaiting workers (MS3)", POLL_S, "#4f81bd"),
]
fig, ax = plt.subplots(figsize=(5.2, 1.9))
y = range(len(cases))[::-1]
ax.barh(list(y), [c[1] for c in cases], color=[c[2] for c in cases], height=0.55)
for yi, c in zip(y, cases):
    ax.text(c[1] + 0.4, yi, f"{c[1]:g} s" + ("+" if c[1] == CLAIM_TIMEOUT_S else ""), va="center", fontsize=8)
ax.set_yticks(list(y), [c[0] for c in cases], fontsize=8)
ax.set_xlabel("worst-case wait of a due run while a worker is idle [s]", fontsize=8)
ax.tick_params(axis="x", labelsize=8)
ax.set_xlim(0, 35)
ax.spines[["top", "right"]].set_visible(False)
fig.tight_layout()
fig.savefig(sys.argv[1], dpi=200)
