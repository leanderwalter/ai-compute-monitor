"""OpenRouter token volumes and implied spend, overall and for Nebius as a provider.

Sources (all public, no key):
- /api/frontend/v1/public/stats/rankings/model-rankings-chart  weekly tokens, top 10 models + "Others" (52 weeks)
- /api/frontend/v1/public/stats/rankings/open-closed           weekly tokens open vs closed weights
- /api/frontend/v1/public/stats/rankings/models?view=week|month per-model prompt/completion tokens for the window
- /api/v1/models (+ /api/v1/models/{id}/endpoints)             list prices per model and per provider endpoint
- https://openrouter.ai/provider/nebius (RSC payload, "chartData") daily tokens per model on Nebius, last 90 days

The /api/frontend endpoints are what openrouter.ai itself uses; they are not a documented API and may change.
Spend = tokens x list price. OpenRouter does not publish cache hits, so "list" is an upper bound; "cache50"
assumes half of all prompt tokens are cache reads (lower scenario). Both are estimates, not billed revenue.
"""
import json, sys
from .common import fetch, fetch_json, save_raw, upsert_csv, TODAY

BASE = "https://openrouter.ai"
STATS = BASE + "/api/frontend/v1/public/stats/rankings/"
BATCH_FACTOR = 0.5  # assumption: batch variant billed at 50 % of list price
WINDOW_DAYS = {"week": 7, "month": 30}


def log(*a):
    print("[openrouter]", *a, file=sys.stderr)


def load_prices():
    models = fetch_json(BASE + "/api/v1/models")["data"]
    save_raw("or_models.json", models)
    by_slug = {}
    for m in models:
        p = m.get("pricing") or {}
        rec = {
            "id": m["id"],
            "name": m.get("name", m["id"]),
            "open": m.get("is_open_weight"),
            "p_in": float(p.get("prompt") or 0) * 1e6,
            "p_out": float(p.get("completion") or 0) * 1e6,
            "p_cache": float(p.get("input_cache_read") or p.get("prompt") or 0) * 1e6,
        }
        by_slug[m["id"]] = rec
        # canonical (dated) slug -> base model, never a :batch/:tee/:free variant
        if m.get("canonical_slug") and ":" not in m["id"]:
            by_slug[m["canonical_slug"]] = rec
    return by_slug


def variant_price(prices, slug, var):
    """Price for a usage row: the variant's own listing if it exists, else the base model."""
    base = prices.get(slug)
    if not base:
        return None, None
    if var not in ("standard", "", None):
        v = prices.get(base["id"] + ":" + var)
        if v:
            return v, "list:" + var
        if var == "batch":
            return {k: (x * BATCH_FACTOR if k.startswith("p_") else x) for k, x in base.items()}, "list x0.5 batch (assumed)"
    return base, "list"


def nebius_catalog():
    """Nebius Token Factory public catalog: cheapest flavor per model, keyed by lower-case model name."""
    out = {}
    try:
        cat = fetch_json("https://tokenfactory.nebius.com/api/public/models_info")
        save_raw("nebius_models_info.json", cat)
    except Exception as e:
        log("nebius catalog", e)
        return out
    for m in cat:
        for f in m.get("flavors", []):
            key = f["model_id"].split("/")[-1].lower()
            rec = {"p_in": f.get("input_price_per_million_tokens") or 0,
                   "p_out": f.get("output_price_per_million_tokens") or 0,
                   "p_cache": f.get("input_cached_price_per_million_tokens") or f.get("input_price_per_million_tokens") or 0,
                   "tag": "catalog " + f.get("label", "")}
            if key not in out or rec["p_in"] < out[key]["p_in"]:
                out[key] = rec
    return out


def spend(prompt, completion, p_in, p_out, p_cache):
    """Return (list, cache50) spend in USD. Prices are $ per 1M tokens."""
    lst = (prompt * p_in + completion * p_out) / 1e6
    c50 = (prompt * 0.5 * p_in + prompt * 0.5 * p_cache + completion * p_out) / 1e6
    return lst, c50


def weekly_history():
    d = fetch_json(STATS + "model-rankings-chart")["data"]["data"]
    save_raw("or_rankings_chart.json", d)
    rows = []
    for wk in d:
        for model, tok in wk["ys"].items():
            rows.append({"week": wk["x"][:10], "model": model, "tokens": tok})
    oc = fetch_json(STATS + "open-closed")["data"]
    save_raw("or_open_closed.json", oc)
    for wk in oc:
        for k, tok in wk["ys"].items():
            rows.append({"week": wk["x"][:10], "model": "__" + k, "tokens": tok})
    return upsert_csv("or_weekly.csv", ["week", "model", "tokens"], rows, ["week", "model"])


def window_spend(prices):
    rows, summary, splits = [], [], {}
    for view in ("week", "month"):
        data = fetch_json(STATS + "models?view=" + view)["data"]
        save_raw(f"or_models_{view}.json", data)
        recs, unpriced = [], []
        for r in data:
            slug, var = r["model_permaslug"], r.get("variant", "standard")
            pr, co = r["total_prompt_tokens"], r["total_completion_tokens"]
            if pr + co == 0:
                continue
            p, psrc = variant_price(prices, slug, var)
            rec = {"snapshot": TODAY, "window": view, "model": slug, "variant": var,
                   "name": p["name"] if p else slug, "prompt_tokens": pr, "completion_tokens": co,
                   "reasoning_tokens": r.get("total_native_tokens_reasoning", 0),
                   "byok_tokens": r.get("total_byok_prompt_tokens", 0) + r.get("total_byok_completion_tokens", 0),
                   "requests": r.get("count", 0)}
            if var == "free":
                rec.update(p_in=0, p_out=0, p_cache=0, price_source="free")
            elif p:
                rec.update(p_in=p["p_in"], p_out=p["p_out"], p_cache=p["p_cache"], price_source=psrc)
            else:
                unpriced.append(rec)
                continue
            rec["spend_list"], rec["spend_cache50"] = spend(pr, co, rec["p_in"], rec["p_out"], rec["p_cache"])
            recs.append(rec)
            if view == "week" and var != "free":
                s = splits.setdefault(slug, [0, 0])
                s[0] += pr
                s[1] += co
        # unpriced models (delisted/private): value at the average $/token of priced paid models
        paid = [x for x in recs if x["price_source"] != "free"]
        tok = sum(x["prompt_tokens"] + x["completion_tokens"] for x in paid) or 1
        avg_l = sum(x["spend_list"] for x in paid) / tok
        avg_c = sum(x["spend_cache50"] for x in paid) / tok
        for rec in unpriced:
            t = rec["prompt_tokens"] + rec["completion_tokens"]
            rec.update(p_in="", p_out="", p_cache="", price_source="avg (unlisted)",
                       spend_list=t * avg_l, spend_cache50=t * avg_c)
            recs.append(rec)
        rows += recs
        days = WINDOW_DAYS[view]
        T = sum(x["prompt_tokens"] + x["completion_tokens"] for x in recs)
        summary.append({
            "snapshot": TODAY, "window": view, "days": days,
            "tokens": T, "prompt_tokens": sum(x["prompt_tokens"] for x in recs),
            "completion_tokens": sum(x["completion_tokens"] for x in recs),
            "spend_list": round(sum(x["spend_list"] for x in recs), 2),
            "spend_cache50": round(sum(x["spend_cache50"] for x in recs), 2),
            "annualized_list": round(sum(x["spend_list"] for x in recs) * 365 / days, 0),
            "annualized_cache50": round(sum(x["spend_cache50"] for x in recs) * 365 / days, 0),
            "unpriced_token_share": round(sum(x["prompt_tokens"] + x["completion_tokens"] for x in unpriced) / (T or 1), 4),
        })
    f = ["snapshot", "window", "model", "variant", "name", "prompt_tokens", "completion_tokens", "reasoning_tokens",
         "byok_tokens", "requests", "p_in", "p_out", "p_cache", "price_source", "spend_list", "spend_cache50"]
    for r in rows:
        r["spend_list"], r["spend_cache50"] = round(r["spend_list"], 2), round(r["spend_cache50"], 2)
    upsert_csv("or_models.csv", f, rows, ["snapshot", "window", "model", "variant"])
    upsert_csv("or_summary.csv", list(summary[0].keys()), summary, ["snapshot", "window"])
    return splits, summary


def weekly_spend(prices, splits):
    """Estimated spend per week for the 52-week token history (or_weekly.csv).

    The weekly history only names the top 10 models; the rest is one "Others" bucket.
    Top-10 models: tokens x today's list price, input/output split from this week's data
    (market-wide split if the model has no usage this week). Free variants and stealth
    models: $0. Delisted models and "Others": today's average $/token of all models outside
    the current top 10. Re-estimated daily with current prices; an estimate, not billed revenue.
    """
    import csv, collections, os
    from .common import DATA
    wk = collections.defaultdict(dict)
    for r in csv.DictReader(open(os.path.join(DATA, "or_weekly.csv"))):
        if not r["model"].startswith("__"):
            wk[r["week"]][r["model"]] = float(r["tokens"])
    if not wk:
        return 0
    cur = [r for r in csv.DictReader(open(os.path.join(DATA, "or_models.csv")))
           if r["snapshot"] == TODAY and r["window"] == "week"]
    top_now = set(wk[max(wk)]) - {"Others"}
    o_tok = o_sp = all_pr = all_co = 0
    for r in cur:
        t = float(r["prompt_tokens"]) + float(r["completion_tokens"])
        all_pr += float(r["prompt_tokens"]); all_co += float(r["completion_tokens"])
        base = r["model"] + (":free" if r["variant"] == "free" else "")
        if base not in top_now and r["model"] not in top_now:
            o_tok += t; o_sp += float(r["spend_list"])
    others_price = o_sp / o_tok * 1e6 if o_tok else 0  # $ per 1M tokens
    mkt_in = all_pr / (all_pr + all_co) if all_pr + all_co else 0.9
    rows = []
    for w in sorted(wk):
        tok = sp = fb = 0
        for m, t in wk[w].items():
            tok += t
            if m == "Others":
                sp += t * others_price / 1e6
                continue
            if m.endswith(":free") or m.split("/")[0] in ("stealth", "openrouter"):
                continue
            p = prices.get(m)
            if not p:
                sp += t * others_price / 1e6; fb += t
                continue
            s = splits.get(m)
            i = s[0] / (s[0] + s[1]) if s and s[0] + s[1] else mkt_in
            sp += t * (i * p["p_in"] + (1 - i) * p["p_out"]) / 1e6
        rows.append({"week": w, "tokens": tok, "spend_est": round(sp, 0),
                     "usd_per_m": round(sp / tok * 1e6, 4) if tok else "",
                     "others_share": round((wk[w].get("Others", 0) + fb) / tok, 4) if tok else "",
                     "others_price": round(others_price, 4), "estimated_on": TODAY})
    return upsert_csv("or_weekly_spend.csv", list(rows[0].keys()), rows, ["week"])


def nebius_prices(slugs, prices):
    """Nebius' own price per model from the OpenRouter endpoints API (cheapest Nebius endpoint)."""
    out = {}
    for slug in slugs:
        p = prices.get(slug)
        if not p:
            continue
        try:
            eps = fetch_json(f"{BASE}/api/v1/models/{p['id']}/endpoints")["data"]["endpoints"]
        except Exception as e:
            log("endpoints", slug, e)
            continue
        neb = [e for e in eps if e.get("provider_name", "").lower().startswith("nebius")]
        if not neb:
            continue
        def pp(e, k):
            v = e["pricing"].get(k)
            return float(v) * 1e6 if v not in (None, "") else None
        best = min(neb, key=lambda e: pp(e, "prompt") or 0)
        out[slug] = {"p_in": pp(best, "prompt") or 0, "p_out": pp(best, "completion") or 0,
                     "p_cache": pp(best, "input_cache_read") or pp(best, "prompt") or 0,
                     "tag": best.get("tag", "")}
    return out


def nebius(prices, splits):
    raw = fetch(BASE + "/provider/nebius", headers={"RSC": "1"})
    save_raw("or_nebius.rsc", raw)
    i = raw.find('"chartData":')
    if i < 0:
        raise RuntimeError("chartData not found in Nebius provider payload (format changed?)")
    chart, _ = json.JSONDecoder().raw_decode(raw[i + len('"chartData":'):])
    slugs = {m for d in chart for m in d["ys"] if m != "Others"}
    neb = nebius_prices(slugs, prices)
    cat = nebius_catalog()
    import re as _re
    for m in slugs:
        if m not in neb:
            key = _re.sub(r"-20\d{6}$", "", m.split("/")[-1].lower())
            if key in cat:
                neb[m] = cat[key]
    save_raw("or_nebius_prices.json", neb)
    gp = sum(s[0] for s in splits.values()); gc = sum(s[1] for s in splits.values())
    global_share = gp / (gp + gc) if gp + gc else 0.95
    rows = []
    for d in chart:
        day = d["x"][:10]
        if day == TODAY:  # today's bucket is incomplete
            continue
        day_rows = []
        for m, tok in d["ys"].items():
            if m == "Others" or not tok:
                continue
            s = splits.get(m)
            share = s[0] / (s[0] + s[1]) if s and s[0] + s[1] else global_share
            if "embedding" in m:
                share = 1.0
            if m in neb:
                pr, src = neb[m], "nebius endpoint " + neb[m]["tag"]
            elif m in prices:
                pr, src = prices[m], "model list price (no Nebius endpoint listed)"
            else:
                pr, src = None, "unpriced"
            rec = {"date": day, "model": m, "name": prices[m]["name"] if m in prices else m,
                   "tokens": tok, "prompt_share": round(share, 4), "price_source": src}
            if pr:
                rec.update(p_in=pr["p_in"], p_out=pr["p_out"], p_cache=pr["p_cache"])
                l, c = spend(tok * share, tok * (1 - share), pr["p_in"], pr["p_out"], pr["p_cache"])
                rec.update(spend_list=round(l, 2), spend_cache50=round(c, 2))
            day_rows.append(rec)
        priced = [r for r in day_rows if "spend_list" in r]
        ptok = sum(r["tokens"] for r in priced) or 1
        for r in day_rows:
            if "spend_list" not in r:
                r.update(p_in="", p_out="", p_cache="", price_source="avg of priced models",
                         spend_list=round(r["tokens"] * sum(x["spend_list"] for x in priced) / ptok, 2),
                         spend_cache50=round(r["tokens"] * sum(x["spend_cache50"] for x in priced) / ptok, 2))
        oth = d["ys"].get("Others", 0)
        if oth:
            day_rows.append({"date": day, "model": "Others", "name": "Others", "tokens": oth,
                             "prompt_share": "", "p_in": "", "p_out": "", "p_cache": "",
                             "price_source": "avg of priced models",
                             "spend_list": round(oth * sum(x["spend_list"] for x in priced) / ptok, 2),
                             "spend_cache50": round(oth * sum(x["spend_cache50"] for x in priced) / ptok, 2)})
        rows += day_rows
    f = ["date", "model", "name", "tokens", "prompt_share", "p_in", "p_out", "p_cache", "price_source",
         "spend_list", "spend_cache50"]
    return upsert_csv("nebius_daily.csv", f, rows, ["date", "model"])


def collect():
    n = 0
    prices = load_prices()
    try:
        n += weekly_history()
    except Exception as e:
        log("weekly history failed:", e)
    splits = {}
    try:
        splits, summary = window_spend(prices)
        n += len(summary)
    except Exception as e:
        log("window spend failed:", e)
    try:
        n += weekly_spend(prices, splits)
    except Exception as e:
        log("weekly spend failed:", e)
    try:
        n += nebius(prices, splits)
    except Exception as e:
        log("nebius failed:", e)
    return n


if __name__ == "__main__":
    print(collect())
