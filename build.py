"""Build the self-contained dashboard (site/index.html) from data/*.csv.

Usage: python3 build.py [--out PATH]
All numbers are computed here; the page only draws them.
"""
import csv, collections, datetime, json, os, re, statistics, sys

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")


def rd(name):
    p = os.path.join(DATA, name)
    return list(csv.DictReader(open(p))) if os.path.exists(p) else []


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- OpenRouter
def openrouter():
    summ = rd("or_summary.csv")
    snaps = sorted({r["snapshot"] for r in summ})
    last = snaps[-1] if snaps else None
    ref_day = datetime.date.fromisoformat(last) if last else datetime.date.today()
    complete_week = lambda w: datetime.date.fromisoformat(w) + datetime.timedelta(days=7) <= ref_day
    wk = collections.defaultdict(dict)
    for r in rd("or_weekly.csv"):
        if complete_week(r["week"]):
            wk[r["week"]][r["model"]] = f(r["tokens"])
    weeks = sorted(wk)
    total = [[w, sum(v for k, v in wk[w].items() if not k.startswith("__"))] for w in weeks]
    open_share = [[w, wk[w]["__open"] / (wk[w]["__open"] + wk[w]["__closed"])]
                  for w in weeks if "__open" in wk[w] and "__closed" in wk[w]]
    S = {r["window"]: r for r in summ if r["snapshot"] == last}
    spend_hist = [[r["snapshot"], f(r["annualized_list"]), f(r["annualized_cache50"])]
                  for r in sorted(summ, key=lambda r: r["snapshot"]) if r["window"] == "week"]
    # model table, last weekly snapshot, merged over variants
    agg = collections.OrderedDict()
    for r in rd("or_models.csv"):
        if r["snapshot"] != last or r["window"] != "week":
            continue
        clean = re.sub(r" \((batch|TEE|tee|free)\)$", "", r["name"]).split("/")[-1]
        a = agg.setdefault(r["model"], {"name": clean, "prompt": 0, "completion": 0, "spend": 0, "spend_c50": 0,
                                         "variants": set(), "free": 0})
        a["prompt"] += f(r["prompt_tokens"]); a["completion"] += f(r["completion_tokens"])
        a["spend"] += f(r["spend_list"]); a["spend_c50"] += f(r["spend_cache50"])
        a["variants"].add(r["variant"])
        if r["variant"] == "free":
            a["free"] += f(r["prompt_tokens"]) + f(r["completion_tokens"])
    rows = []
    T = sum(a["prompt"] + a["completion"] for a in agg.values()) or 1
    SP = sum(a["spend"] for a in agg.values()) or 1
    for slug, a in agg.items():
        t = a["prompt"] + a["completion"]
        rows.append({"model": a["name"].split(": ", 1)[-1], "author": slug.split("/")[0], "tokens": t,
                     "tok_share": t / T, "in_share": a["prompt"] / t if t else 0,
                     "usd_per_m": a["spend"] / t * 1e6 if t else 0, "spend_wk": a["spend"],
                     "annual": a["spend"] * 365 / 7, "spend_share": a["spend"] / SP,
                     "free_share": a["free"] / t if t else 0})
    by_spend = sorted(rows, key=lambda r: -r["spend_wk"])[:15]
    by_tok = sorted(rows, key=lambda r: -r["tokens"])[:15]
    # top authors by spend
    au = collections.Counter()
    for r in rows:
        au[r["author"]] += r["spend_wk"]
    authors = [[k, v / SP] for k, v in au.most_common(8)]
    ws = [[r["week"], f(r["spend_est"]), f(r["usd_per_m"]), f(r["others_share"])]
          for r in sorted(rd("or_weekly_spend.csv"), key=lambda r: r["week"]) if complete_week(r["week"])]
    meas = [[r["snapshot"], f(r["spend_list"]), f(r["spend_list"]) / f(r["tokens"]) * 1e6]
            for r in sorted(summ, key=lambda r: r["snapshot"]) if r["window"] == "week" and f(r["tokens"])]
    return {"weekly_spend": ws, "spend_measured": meas, "weekly_tokens": total, "open_share": open_share, "summary": S, "snapshot": last,
            "spend_hist": spend_hist, "by_spend": by_spend, "by_tokens": by_tok, "authors": authors,
            "models_count": len(rows)}


# ---------------------------------------------------------------- Nebius
def nebius():
    rows = rd("nebius_daily.csv")
    days = sorted({r["date"] for r in rows})
    if not days:
        return {}
    byday = collections.defaultdict(list)
    for r in rows:
        byday[r["date"]].append(r)
    last7 = days[-7:]
    m = collections.defaultdict(lambda: {"tokens": 0, "spend": 0, "c50": 0})
    for d in last7:
        for r in byday[d]:
            a = m[r["name"]]
            a["tokens"] += f(r["tokens"]); a["spend"] += f(r["spend_list"]); a["c50"] += f(r["spend_cache50"])
            a.update(p_in=f(r["p_in"]), p_out=f(r["p_out"]), share=f(r["prompt_share"]), src=r["price_source"])
    T = sum(a["tokens"] for a in m.values()) or 1
    SP = sum(a["spend"] for a in m.values()) or 1
    table = sorted(({"model": k.split(": ", 1)[-1], "tok_day": a["tokens"] / 7, "tok_share": a["tokens"] / T,
                     "p_in": a.get("p_in"), "p_out": a.get("p_out"), "in_share": a.get("share"),
                     "usd_per_m": a["spend"] / a["tokens"] * 1e6 if a["tokens"] else 0,
                     "annual": a["spend"] / 7 * 365, "annual_c50": a["c50"] / 7 * 365,
                     "spend_share": a["spend"] / SP, "src": a.get("src", "")} for k, a in m.items()),
                   key=lambda r: -r["annual"])
    # stacked daily tokens & spend for top 5 models by spend (last 7d) + rest
    top = [r["model"] for r in table if r["model"] != "Others"][:5]
    def key(name):
        n = name.split(": ", 1)[-1]
        return n if n in top else "All other"
    stack_tok, stack_sp, runrate = [], [], []
    for d in days:
        t, s = collections.Counter(), collections.Counter()
        for r in byday[d]:
            t[key(r["name"])] += f(r["tokens"]); s[key(r["name"])] += f(r["spend_list"])
        stack_tok.append([d] + [t[k] for k in top + ["All other"]])
        stack_sp.append([d] + [s[k] for k in top + ["All other"]])
    for i, d in enumerate(days):
        win = days[max(0, i - 6): i + 1]
        if len(win) < 7:
            continue
        L = sum(f(r["spend_list"]) for x in win for r in byday[x]) / 7 * 365
        C = sum(f(r["spend_cache50"]) for x in win for r in byday[x]) / 7 * 365
        tk = sum(f(r["tokens"]) for x in win for r in byday[x]) / 7
        runrate.append([d, L, C, tk])
    return {"days": [days[0], days[-1]], "series": top + ["All other"], "stack_tok": stack_tok,
            "stack_spend": stack_sp, "runrate": runrate, "table": table,
            "tok_day": T / 7, "annual": SP / 7 * 365, "annual_c50": sum(a["c50"] for a in m.values()) / 7 * 365}


# ---------------------------------------------------------------- GPU
GPUS = ["H100", "H200", "B200", "B300", "GB200", "GB300"]


def gpu():
    rows = rd("gpu_prices.csv")
    if not rows:
        return {}
    last = max(r["date"] for r in rows if r["tier"] != "index")
    cur = [r for r in rows if r["date"] == last and r["tier"] != "index"]
    # matrix: provider x gpu, on-demand list (or Vast median), cheapest variant
    mat = collections.defaultdict(dict)
    tier = {}
    for r in cur:
        prov = r["provider"]
        if prov.startswith("Shadeform:"):
            continue  # shown separately in the strip; too many small clouds for the matrix
        ok = (r["pricing"] == "on-demand" and r["stat"] in ("list", "median")) or r["pricing"] == "community"
        if not ok:
            continue
        name = prov + (" (median)" if r["stat"] == "median" else "")
        v = f(r["usd_per_gpu_hr"])
        if r["gpu"] not in mat[name] or v < mat[name][r["gpu"]][0]:
            mat[name][r["gpu"]] = (v, r["variant"])
        tier[name] = r["tier"]
    order = {"hyperscaler": 0, "neocloud": 1, "marketplace": 2}
    matrix = [{"provider": p, "tier": tier[p], "prices": {g: mat[p].get(g) for g in GPUS}}
              for p in sorted(mat, key=lambda p: (order.get(tier[p], 9), p))]
    # strip: every on-demand/spot/community point per gpu
    strip = {g: [] for g in GPUS}
    for r in cur:
        if r["gpu"] in strip and r["stat"] in ("list", "min", "median"):
            strip[r["gpu"]].append({"p": r["provider"].replace("Shadeform:", "") + (" (Shadeform)" if r["provider"].startswith("Shadeform:") else ""),
                                    "t": r["tier"], "k": r["pricing"], "v": f(r["usd_per_gpu_hr"]),
                                    "s": r["stat"], "var": r["variant"]})
    med = {}
    for g, pts in strip.items():
        od = [p["v"] for p in pts if p["k"] == "on-demand"]
        if od:
            med[g] = statistics.median(od)
    idx = collections.defaultdict(list)
    for r in rows:
        if r["tier"] == "index":
            idx[r["provider"].replace("Silicon Data ", "") + " " + r["gpu"]].append([r["date"], f(r["usd_per_gpu_hr"])])
    index = {k: sorted(v) for k, v in idx.items()}
    # history of on-demand medians per gpu (grows daily)
    hist = collections.defaultdict(lambda: collections.defaultdict(list))
    for r in rows:
        if r["tier"] != "index" and r["pricing"] == "on-demand" and r["stat"] in ("list", "median"):
            hist[r["gpu"]][r["date"]].append(f(r["usd_per_gpu_hr"]))
    med_hist = {g: [[d, statistics.median(v)] for d, v in sorted(dd.items())] for g, dd in hist.items()}
    return {"date": last, "gpus": GPUS, "matrix": matrix, "strip": strip, "median": med, "index": index,
            "median_hist": med_hist, "providers": len({r["provider"] for r in cur})}


# ---------------------------------------------------------------- Memory
def memory():
    rows = rd("dram.csv")
    if not rows:
        return {}
    latest = {}
    for r in rows:
        if r["category"] in ("spot", "contract"):
            k = (r["category"], r["item"], r["metric"])
            if k not in latest or r["date"] > latest[k]["date"]:
                latest[k] = r
    def items(cat, pred):
        out = []
        for (c, it, me), r in latest.items():
            if c == cat and me == "avg" and pred(it):
                ch = latest.get((c, it, "change_pct"))
                out.append({"item": it, "v": f(r["value"]), "chg": f(ch["value"]) if ch else None,
                            "date": r["date"], "period": r["period"], "unit": r["unit"]})
        return sorted(out, key=lambda x: x["item"])
    dram_spot = items("spot", lambda i: i.startswith("DDR"))
    modules = items("spot", lambda i: i.startswith("Module") or i.startswith("GDDR"))
    contract = items("contract", lambda i: "DDR" in i)
    # spot history (grows daily)
    sh = collections.defaultdict(list)
    for r in rows:
        if r["category"] == "spot" and r["metric"] == "avg" and r["item"].startswith(("DDR5", "DDR4 16Gb (2Gx8) 3200", "Module: DDR5 RDIMM")):
            sh[r["item"]].append([r["date"], f(r["value"])])
    # contract history (monthly)
    ch = collections.defaultdict(list)
    for r in rows:
        if r["category"] == "contract" and r["metric"] == "avg" and r["item"].startswith("DDR"):
            ch[r["item"]].append([r["date"], f(r["value"]), r["period"]])
    mu = collections.defaultdict(list)
    for r in rows:
        if r["item"].startswith("Micron") and r["category"] == "company_financials":
            mu[r["metric"]].append([r["period"], f(r["value"]), r["date"]])
    for k in mu:
        mu[k].sort(key=lambda x: x[2])
    return {"dram_spot": dram_spot, "modules": modules, "contract": contract,
            "spot_hist": {k: sorted(v) for k, v in sh.items()},
            "contract_hist": {k: sorted(v) for k, v in ch.items()},
            "micron": dict(mu)}


def main():
    out = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else os.path.join(ROOT, "docs", "index.html")
    data = {"built": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"), "or": openrouter(), "nebius": nebius(),
            "gpu": gpu(), "mem": memory()}
    tpl = open(os.path.join(ROOT, "template.html")).read()
    html = tpl.replace("/*__DATA__*/null", json.dumps(data, default=list, separators=(",", ":")))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    open(out, "w").write(html)
    print(out, len(html))


if __name__ == "__main__":
    main()
