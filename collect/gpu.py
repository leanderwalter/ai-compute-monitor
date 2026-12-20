"""Daily GPU rental price collector -> data/gpu_prices.csv

$/GPU-hour for H100, H200, B200, B300, GB200, GB300 across hyperscalers,
neoclouds, marketplaces and price indices. Stdlib only.
Each source is its own function; a failing source is logged to stderr and skipped.

Run: cd ~/code/ai-tracking && python3 -m collect.gpu
"""
import html
import json
import re
import statistics
import sys
import urllib.parse

from .common import TODAY, fetch, fetch_json, save_raw, upsert_csv

FIELDS = ["date", "provider", "tier", "gpu", "variant", "pricing",
          "usd_per_gpu_hr", "stat", "source_url"]
KEY = ["date", "provider", "gpu", "variant", "pricing", "stat"]
GPUS = ("H100", "H200", "B200", "B300", "GB200", "GB300")

# Plausibility band per GPU ($/GPU-h). Values outside are dropped and logged as ABSURD.
BOUNDS = {"H100": (1.0, 25), "H200": (1.2, 30), "B200": (2.0, 45),
          "B300": (2.5, 50), "GB200": (3.0, 50), "GB300": (3.0, 60)}


def log(msg):
    print(f"[gpu] {msg}", file=sys.stderr)


# ---------------------------------------------------------------- helpers
def norm_gpu(name, default_variant=""):
    """Map a vendor GPU name to (gpu, variant) or None if not tracked.
    Variant (SXM/PCIe/NVL) is only kept for H100/H200."""
    s = name.lower().replace("-", " ").replace("_", " ")
    if "gh200" in s:
        return None
    m = re.search(r"(?<![a-z0-9])(gb300|gb200|b300|b200|h200|h100)(?![0-9])", s)
    if not m:
        return None
    gpu = m.group(1).upper()
    variant = ""
    if gpu in ("H100", "H200"):
        if "nvl" in s:
            variant = "NVL"
        elif "pcie" in s:
            variant = "PCIe"
        elif "sxm" in s or "hgx" in s:
            variant = "SXM"
        else:
            variant = default_variant
    return gpu, variant


def row(provider, tier, gpu, variant, pricing, usd, stat, url, date=None):
    return {"date": date or TODAY, "provider": provider, "tier": tier, "gpu": gpu,
            "variant": variant, "pricing": pricing, "usd_per_gpu_hr": round(float(usd), 4),
            "stat": stat, "source_url": url}


def flat_text(page):
    """HTML -> ' | '-separated cell text (scripts/styles removed)."""
    s = re.sub(r"<script.*?</script>|<style.*?</style>|<svg.*?</svg>", "", page, flags=re.S)
    s = re.sub(r"<[^>]+>", " | ", s)
    s = html.unescape(s)
    return re.sub(r"(\s*\|\s*)+", " | ", s)


def money(s):
    m = re.search(r"\$\s?([\d,]+(?:\.\d+)?)", s or "")
    return float(m.group(1).replace(",", "")) if m else None


# ---------------------------------------------------------------- hyperscalers
AWS_URL = ("https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ec2/USD/current/"
           "ec2-ondemand-without-sec-sel/US%20East%20(N.%20Virginia)/Linux/index.json")
# instance type -> (gpu, variant, gpu count)
AWS_TYPES = {
    "p5.4xlarge": ("H100", "SXM", 1),
    "p5.48xlarge": ("H100", "SXM", 8),
    "p5e.48xlarge": ("H200", "SXM", 8),
    "p5en.48xlarge": ("H200", "SXM", 8),
    "p6-b200.48xlarge": ("B200", "", 8),
    "p6-b300.48xlarge": ("B300", "", 8),
    "p6e-gb200.36xlarge": ("GB200", "", 4),
    "p6e-gb300.36xlarge": ("GB300", "", 4),
}


def src_aws():
    d = fetch_json(AWS_URL, timeout=60)
    items = d["regions"]["US East (N. Virginia)"]
    hits = {k: v for k, v in items.items() if v.get("Instance Type", "").startswith(("p5", "p6"))}
    save_raw("gpu_aws.json", {"manifest": d.get("manifest"), "items": hits})  # GPU subset only
    best = {}
    for v in hits.values():
        t = v["Instance Type"]
        if t not in AWS_TYPES:
            log(f"aws: unknown GPU instance {t} (add to AWS_TYPES)")
            continue
        gpu, var, n = AWS_TYPES[t]
        p = float(v["price"]) / n
        # p5.4xlarge (1 GPU) and p5.48xlarge (8 GPU): keep the full 8-GPU node as list price
        k = (gpu, var)
        if k not in best or n > best[k][1] or (n == best[k][1] and p < best[k][0]):
            best[k] = (p, n)
    return [row("AWS", "hyperscaler", g, var, "on-demand", p, "list",
                "https://aws.amazon.com/ec2/pricing/on-demand/ (us-east-1)")
            for (g, var), (p, n) in best.items()]


AZ_API = "https://prices.azure.com/api/retail/prices"


def azure_sku(sku):
    """armSkuName -> (gpu, variant, gpu count) or None."""
    s = sku.lower()
    if "gb200" in s or "gb300" in s:
        return ("GB300" if "gb300" in s else "GB200"), "", 4
    m = re.search(r"_(h100|h200|b200|b300)_", s)
    if not m:
        return None
    gpu = m.group(1).upper()
    if s.startswith("standard_nc"):  # NC H100 v5 = H100 NVL, 1 or 2 GPUs
        n = int(re.search(r"ncc?(\d+)", s).group(1)) // 40
        return gpu, "NVL", n
    if s.startswith("standard_nd"):
        return gpu, ("SXM" if gpu in ("H100", "H200") else ""), 8
    return None


# canonical SKU per gpu/variant (the IB-connected training VM); others are variants of it
AZ_PREFER = ("isr_", "ads_")


def src_azure():
    q = ("serviceName eq 'Virtual Machines' and (armRegionName eq 'eastus' or armRegionName eq 'eastus2') and "
         "(contains(armSkuName,'H100') or contains(armSkuName,'H200') or contains(armSkuName,'B200') "
         "or contains(armSkuName,'B300') or contains(armSkuName,'GB300'))")
    url = f"{AZ_API}?api-version=2023-01-01-preview&$filter=" + urllib.parse.quote(q)
    items = []
    while url and len(items) < 2000:
        d = fetch_json(url)
        items += d.get("Items", [])
        url = d.get("NextPageLink")
    save_raw("gpu_azure.json", items)
    cand = {}  # (gpu,var,pricing) -> list of (region_rank, prefer_rank, price, sku, region)
    for it in items:
        if "windows" in it.get("productName", "").lower():
            continue
        info = azure_sku(it["armSkuName"])
        if not info:
            continue
        gpu, var, n = info
        sku_name = it.get("skuName", "")
        if it.get("type") == "Reservation":
            if it.get("reservationTerm") != "1 Year":
                continue
            pricing, per_h = "reserved-1y", it["retailPrice"] / 8760.0
        elif it.get("type") == "Consumption":
            if "Low Priority" in sku_name:
                continue
            pricing = "spot" if "Spot" in sku_name else "on-demand"
            per_h = it["retailPrice"]
        else:
            continue
        rr = 0 if it["armRegionName"] == "eastus" else 1
        pr = 0 if any(p in it["armSkuName"].lower() for p in AZ_PREFER) else 1
        cand.setdefault((gpu, var, pricing), []).append(
            (rr, pr, per_h / n, it["armSkuName"], it["armRegionName"]))
    rows = []
    for (gpu, var, pricing), lst in cand.items():
        rr, pr, p, sku, reg = min(lst)
        od = cand.get((gpu, var, "on-demand"))
        if pricing == "spot" and od and p >= 0.95 * min(od)[2]:
            log(f"azure: {sku} spot == on-demand (placeholder, no real spot) -> skipped")
            continue
        rows.append(row("Azure", "hyperscaler", gpu, var, pricing, p, "list",
                        f"{AZ_API}?armRegionName={reg}&armSkuName={sku}"))
    return rows


def src_gcp():
    url = "https://cloud.google.com/compute/vm-instance-pricing"
    page = fetch(url)
    t = flat_text(page)
    rows = []
    for mt, gpu, n in (("a3-highgpu-8g", "H100", 8), ("a3-ultragpu-8g", "H200", 8),
                       ("a4-highgpu-8g", "B200", 8), ("a4x-highgpu-4g", "GB200", 4)):
        m = re.search(re.escape(mt) + r"(?: \|[^$|]*){0,6} \| \$([\d,.]+)", t)
        if m:
            rows.append(row("Google Cloud", "hyperscaler", gpu, "SXM" if gpu.startswith("H") else "",
                            "on-demand", float(m.group(1).replace(",", "")) / n, "list", url))
    if not rows:
        raise RuntimeError("skipped: GCP price tables are JS-rendered; Billing Catalog API needs a key")
    save_raw("gpu_gcp.html", page)
    return rows


# ---------------------------------------------------------------- neoclouds
def src_coreweave():
    url = "https://www.coreweave.com/pricing"
    page = fetch(url)
    save_raw("gpu_coreweave.html", page)
    t = flat_text(page)
    rows, seen = [], set()
    pat = (r"NVIDIA ((?:HGX )?(?:GB|H|B)\d00(?: NVL72)?) \| On-Demand Price: \| ([^|]+) \| / Hour \| "
           r"Spot Price: \| ([^|]+) \| / Hour(.{0,400}?)\| GPU Count")
    for m in re.finditer(pat, t):
        name, od, spot, tail = m.groups()
        cnt = re.findall(r"\| (\d+)(?:\^\d)? ", tail + " ")
        if not cnt:
            continue
        n = int(cnt[-1])
        g = norm_gpu(name)
        if not g or name in seen:
            continue
        seen.add(name)
        for pricing, val in (("on-demand", od), ("spot", spot)):
            p = money(val)
            if p:
                rows.append(row("CoreWeave", "neocloud", g[0], g[1], pricing, p / n, "list", url))
    return rows


def src_lambda():
    url = "https://lambda.ai/pricing"
    page = fetch(url)  # redirects to lambda.com/pricing
    save_raw("gpu_lambda.html", page)
    t = flat_text(page)
    best = {}
    # on-demand instance tables: "NVIDIA <gpu> | VRAM | vCPU | RAM | storage | $x.xx" (price is per GPU-h)
    for m in re.finditer(r"NVIDIA ([^|]{2,40}) \|((?: [^|$]{1,30} \|){0,6}) \$(\d+\.\d\d)", t):
        name, mid, price = m.groups()
        if re.search(r"week|year|month", mid, re.I):  # 1-Click cluster reservations
            continue
        g = norm_gpu(name, "SXM")
        if not g:
            continue
        p = float(price)
        if g not in best or p < best[g]:
            best[g] = p
    return [row("Lambda", "neocloud", g, v, "on-demand", p, "list", url) for (g, v), p in best.items()]


def src_nebius():
    url = "https://nebius.com/prices"
    page = fetch(url)
    save_raw("gpu_nebius.html", page)
    t = flat_text(page)
    rows, seen = [], set()
    # columns: Item | vCPUs | RAM | Preemptible GPU-h ("from $x", dynamic floor -> not recorded) | On-demand GPU-h
    for m in re.finditer(r"NVIDIA ((?:HGX )?(?:GB|H|B)\d00(?: NVL72)?) \| [\d-]+ \| [\d-]+ \| ([^|]+) \| ([^|]+) \|", t):
        name, _pre, od = m.groups()
        g = norm_gpu(name, "SXM")
        p = money(od)
        if g and p and g not in seen:
            seen.add(g)
            rows.append(row("Nebius", "neocloud", g[0], g[1], "on-demand", p, "list", url))
    return rows


def src_together():
    url = "https://www.together.ai/pricing"
    page = fetch(url)
    save_raw("gpu_together.html", page)
    t = flat_text(page)
    rows = []
    i_ded = t.find("Guaranteed performance (no sharing)")
    i_clu = t.find("All prices are per GPU per hour")
    # GPU Clusters table: Preemptible | On-demand | Reserved... (per GPU-h)
    if i_clu >= 0:
        seg = t[i_clu:i_clu + 6000]
        for m in re.finditer(r"NVIDIA \| ((?:HGX )?(?:GB|H|B)\d00(?: NVL72)?) \| ([^|]+) \| (?:Checking… \| )?([^|]+) \|", seg):
            name, pre, od = m.groups()
            g = norm_gpu(name, "SXM")
            if not g:
                continue
            if money(od):
                rows.append(row("Together", "neocloud", g[0], g[1], "on-demand", money(od), "list", url))
            if money(pre):
                rows.append(row("Together", "neocloud", g[0], g[1], "spot", money(pre), "list", url))
    # Dedicated inference endpoints (per GPU-h, on-demand) – only source with GB300
    if 0 <= i_ded < i_clu:
        seg = t[i_ded:i_clu]
        for m in re.finditer(r"NVIDIA \| ((?:HGX )?(?:GB|H|B)\d00(?: NVL72)?) \| ([^|]+) \|", seg):
            g = norm_gpu(m.group(1), "SXM")
            if g and money(m.group(2)):
                rows.append(row("Together Inference", "neocloud", g[0], g[1], "on-demand",
                                money(m.group(2)), "list", url))
    return rows


def src_runpod():
    url = "https://api.runpod.io/graphql"
    q = {"query": "{ gpuTypes { id displayName memoryInGb securePrice communityPrice "
                  "secureSpotPrice communitySpotPrice } }"}
    d = json.loads(fetch(url, data=q))
    save_raw("gpu_runpod.json", d)
    best = {}
    for gt in d["data"]["gpuTypes"]:
        g = norm_gpu(gt["displayName"] + " " + gt["id"], "SXM")
        if not g:
            continue
        for fld, prov, tier, pricing in (("securePrice", "RunPod", "neocloud", "on-demand"),
                                         ("secureSpotPrice", "RunPod", "neocloud", "spot"),
                                         ("communityPrice", "RunPod Community", "marketplace", "community")):
            p = gt.get(fld)
            if p and p > 0:
                k = (prov, tier, g, pricing)
                best[k] = min(best.get(k, p), p)
    return [row(prov, tier, g, v, pricing, p, "list", "https://www.runpod.io/pricing")
            for (prov, tier, (g, v), pricing), p in best.items()]


def src_shadeform():
    url = "https://api.shadeform.ai/v1/instances/types"
    d = fetch_json(url)
    keep = [i for i in d.get("instance_types", []) if norm_gpu(i.get("gpu_type", ""))]
    save_raw("gpu_shadeform.json", keep)  # tracked GPUs only
    best = {}
    for i in keep:
        if not any(a.get("rental_type") == "on_demand" for a in i.get("availability", [])):
            continue
        gt, ic = i["gpu_type"], (i.get("interconnect") or "").lower()
        hint = "nvl" if "nvl" in gt.lower() else ("sxm" if "sxm" in ic else ("pcie" if "pcie" in ic else ""))
        g = norm_gpu(gt + " " + hint)
        n = i.get("num_gpus") or 0
        if not g or n <= 0 or not i.get("hourly_price"):
            continue
        p = i["hourly_price"] / 100.0 / n  # cents per instance-hour
        k = (i["cloud"], g)
        best[k] = min(best.get(k, p), p)
    return [row(f"Shadeform:{cloud}", "neocloud", g, v, "on-demand", p, "min", url)
            for (cloud, (g, v)), p in best.items()]


# ---------------------------------------------------------------- marketplace
VAST_NAMES = ["H100 SXM", "H100 PCIE", "H100 NVL", "H200", "H200 NVL", "B200", "B300", "GB200", "GB300"]


def src_vast():
    # GET with ?q= (POST is rejected with 403); verified, rentable, on-demand offers only
    q = {"verified": {"eq": True}, "rentable": {"eq": True}, "type": "on-demand",
         "gpu_name": {"in": VAST_NAMES}, "limit": 2000}
    url = "https://console.vast.ai/api/v0/bundles/?q=" + urllib.parse.quote(json.dumps(q))
    d = fetch_json(url, timeout=60)
    offers = d.get("offers", [])
    save_raw("gpu_vast.json", [{k: o.get(k) for k in ("id", "machine_id", "gpu_name", "num_gpus", "dph_base",
                                                     "dph_total", "geolocation", "reliability2")}
                               for o in offers])
    by = {}
    for o in offers:
        g = norm_gpu(o.get("gpu_name", ""), "SXM")
        n = o.get("num_gpus") or 0
        if g and n > 0 and o.get("dph_total"):
            by.setdefault(g, []).append(o["dph_total"] / n)  # dph_total incl. default storage
    rows = []
    for (g, v), ps in by.items():
        med = statistics.median(ps)
        ps = [p for p in ps if med / 3 <= p <= med * 3]  # drop outliers vs. raw median
        if not ps:
            continue
        rows.append(row("Vast.ai", "marketplace", g, v, "on-demand", min(ps), "min", "https://vast.ai/pricing"))
        rows.append(row("Vast.ai", "marketplace", g, v, "on-demand", statistics.median(ps), "median",
                        "https://vast.ai/pricing"))
    log(f"vast: {len(offers)} offers")
    return rows


# ---------------------------------------------------------------- index
def src_silicondata():
    url = "https://www.silicondata.com/products/silicon-index?gpu=h100"
    page = fetch(url)
    save_raw("gpu_silicondata.html", page)
    u = page.replace('\\"', '"')
    rows = []
    for m in re.finditer(r'\{"key":"([\w-]+)","group":"(\w+)","name":"([^"]*)","ticker":(null|"[^"]*"),'
                         r'"model":(null|"[^"]*")[^\[]*?"points":\[(.*?)\]', u, re.S):
        key, group, name, ticker, model, pts = m.groups()
        if model == "null" or group not in ("neo", "hs"):
            continue
        g = norm_gpu(model.strip('"'))
        if not g:
            continue
        prov = "Silicon Data " + ("Hyperscaler" if group == "hs" else "Neo-Cloud")
        href = re.search(r'"href":"([^"]+)"', m.group(0))
        src = "https://www.silicondata.com" + href.group(1) if href else url
        for dm in re.finditer(r'"date":"(\d{4}-\d\d-\d\d)","price":([\d.]+)', pts):
            rows.append(row(prov, "index", g[0], "", "index", float(dm.group(2)), "index", src, date=dm.group(1)))
    return rows


SOURCES = [src_aws, src_azure, src_gcp, src_coreweave, src_lambda, src_nebius, src_together,
           src_runpod, src_shadeform, src_vast, src_silicondata]


def sane(r):
    lo, hi = BOUNDS[r["gpu"]]
    ok = lo <= r["usd_per_gpu_hr"] <= hi
    if not ok:
        log(f"ABSURD dropped: {r['provider']} {r['gpu']} {r['variant']} {r['pricing']} "
            f"{r['usd_per_gpu_hr']} $/GPU-h (band {lo}-{hi})")
    return ok


def collect() -> int:
    rows = []
    for fn in SOURCES:
        name = fn.__name__[4:]
        try:
            got = [r for r in fn() if r["gpu"] in GPUS]
            got = [r for r in got if sane(r)]
            log(f"{name}: {len(got)} rows")
            rows += got
        except Exception as e:  # one source must never break the others
            log(f"{name}: FAILED {type(e).__name__}: {e}")
    # dedupe on key (keep the lower price for list/min, last otherwise)
    out = {}
    for r in rows:
        k = tuple(str(r[f]) for f in KEY)
        if k in out and r["stat"] in ("list", "min"):
            r = min(out[k], r, key=lambda x: x["usd_per_gpu_hr"])
        out[k] = r
    return upsert_csv("gpu_prices.csv", FIELDS, list(out.values()), KEY)


if __name__ == "__main__":
    print(collect())
