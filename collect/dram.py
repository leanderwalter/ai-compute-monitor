"""Daily DRAM/NAND price + memory-maker revenue collector (stdlib only).

Sources (all free, no key, no login):
  - TrendForce/DRAMeXchange price pages (DRAM spot/contract, module, GDDR, NAND spot/contract, wafer ...)
    Only the currently published values are free -> we build our own history by running daily.
  - TWSE / TPEx OpenAPI monthly revenues (latest month) + MOPS static pages (backfill ~24 months).
  - SEC XBRL companyconcept API for Micron quarterly revenue and gross margin.
HBM: no free machine-readable HBM price series exists (contracts are annual, TrendForce HBM numbers are
press-release text / paid reports), so nothing is collected for HBM on purpose.
"""
import csv, datetime, html, json, os, re, sys, time, urllib.request

from .common import DATA, TODAY, fetch, fetch_json, save_raw, upsert_csv

FIELDS = ["date", "period", "category", "item", "metric", "value", "unit", "source", "source_url"]
KEY = ["date", "category", "item", "metric"]
CSV_NAME = "dram.csv"


def log(msg):
    print(f"[dram] {msg}", file=sys.stderr)


def num(s):
    s = (s or "").replace(",", "").replace("%", "").strip()
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def fmt(v, nd=4):
    if v is None:
        return ""
    v = round(float(v), nd)
    return str(int(v)) if v == int(v) else str(v)


def row(**kw):
    return {k: kw.get(k, "") for k in FIELDS}


# ---------------------------------------------------------------- TrendForce price pages
TF_PAGES = {
    "dram": "https://www.trendforce.com/price/dram/dram_spot",   # holds all DRAM sections
    "flash": "https://www.trendforce.com/price/flash/flash_spot",  # holds all NAND sections
}
# section id -> (category, item prefix); sections not listed (lpddr/emmc/mobile, ssd street) are
# empty/teaser for non-members or retail SSDs and are skipped.
TF_SECTIONS = {
    "dram_spot": ("spot", ""),
    "dram_contract": ("contract", ""),
    "module_spot": ("spot", "Module: "),
    "gddr_spot": ("spot", "GDDR: "),
    "flash_spot": ("spot", "NAND: "),
    "flash_contract": ("contract", "NAND card/UFD: "),
    "wafer_spot": ("spot", "NAND wafer: "),
    "memCard_spot": ("spot", "Memory card: "),
    "pcc_oem_ssd_contract": ("contract", "PC OEM SSD: "),
}
TF_METRICS = {
    "daily high": "day_high", "daily low": "day_low",
    "weekly high": "week_high", "weekly low": "week_low",
    "session high": "high", "high": "high",
    "session low": "low", "low": "low",
    "session average": "avg", "average": "avg",
    "session change": "change_pct", "average change": "change_pct", "change": "change_pct",
    "low change": "low_change_pct",
}


def _cell(x):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", x))).strip()


def parse_trendforce(page, url):
    rows = []
    parts = re.split(r'<div id="(\w+)" class="price-content"', page)
    for i in range(1, len(parts), 2):
        sid, body = parts[i], parts[i + 1]
        if sid not in TF_SECTIONS:
            continue
        category, prefix = TF_SECTIONS[sid]
        m = re.search(r"Last Update\s*(\d{4}-\d{2}-\d{2})", body)
        if not m:
            log(f"trendforce {sid}: no last-update date, skipped")
            continue
        date = m.group(1)
        t = re.search(r'<div class="price-title">(.*?)</div>', body, re.S)
        title = _cell(t.group(1)) if t else ""
        p = re.search(r"\(([^)]+)\)", title)
        if p:  # e.g. "2H Oct" -> "2H Oct 2026"; "4Q'26" stays
            period = p.group(1) if re.search(r"\d{2}$", p.group(1)) else f"{p.group(1)} {date[:4]}"
        else:
            period = "daily" if "Daily High" in body else "weekly" if "Weekly High" in body else ""
        heads = [_cell(h).lower() for h in re.findall(r"<th[^>]*>(.*?)</th>", body, re.S)]
        if not heads or heads[0] != "item":
            continue
        for tr in re.findall(r"<tr>(.*?)</tr>", body, re.S):
            tds = [_cell(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(tds) < 3 or not tds[0]:
                continue
            item = prefix + tds[0]
            for h, v in zip(heads[1:], tds[1:]):
                metric = TF_METRICS.get(h)
                val = num(v)
                if not metric or val is None:
                    continue
                rows.append(row(date=date, period=period, category=category, item=item, metric=metric,
                                value=fmt(val), unit="pct" if metric.endswith("pct") else "USD",
                                source=f"TrendForce/DRAMeXchange {sid}", source_url=url))
    return rows


def collect_trendforce():
    rows = []
    for name, url in TF_PAGES.items():
        try:
            page = fetch(url)
            save_raw(f"dram_trendforce_{name}.html", page)
            r = parse_trendforce(page, url)
            if not r:
                raise ValueError("no rows parsed (layout changed?)")
            rows += r
        except Exception as e:
            log(f"trendforce {name} failed: {e!r}")
    return rows


# ---------------------------------------------------------------- Taiwan monthly revenues
TW_COMPANIES = {  # code -> (name, market)
    "2408": ("Nanya", "sii"), "2344": ("Winbond", "sii"), "2337": ("Macronix", "sii"),
    "2451": ("Transcend", "sii"), "3260": ("ADATA", "otc"),
}
TWSE_API = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
TPEX_API = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"
MOPS = "https://mopsov.twse.com.tw/nas/t21/{mkt}/t21sc03_{roc}_{m}_0.html"
BACKFILL_MONTHS = 24


def month_end(y, m):
    nxt = datetime.date(y + (m == 12), m % 12 + 1, 1)
    return (nxt - datetime.timedelta(days=1)).isoformat()


def rev_rows(code, y, m, rev, mom, yoy, url, source):
    name = TW_COMPANIES[code][0]
    base = dict(date=month_end(y, m), period=f"{y}-{m:02d}", category="company_revenue",
                item=f"{name} {code}", source=source, source_url=url)
    out = [row(metric="revenue", value=fmt(rev), unit="TWD_k", **base)]
    if mom is not None:
        out.append(row(metric="mom_pct", value=fmt(mom, 2), unit="pct", **base))
    if yoy is not None:
        out.append(row(metric="yoy_pct", value=fmt(yoy, 2), unit="pct", **base))
    return out


def collect_tw_api():
    rows, latest = [], None
    for url, src in ((TWSE_API, "TWSE OpenAPI t187ap05_L"), (TPEX_API, "TPEx OpenAPI t187ap05_O")):
        try:
            data = fetch_json(url)
            mine = [r for r in data if r.get("公司代號") in TW_COMPANIES]
            save_raw(f"dram_{src.split()[0].lower()}_revenue.json", mine)
            for r in mine:
                ym = r["資料年月"]  # ROC year + month, e.g. 11511
                y, m = int(ym[:-2]) + 1911, int(ym[-2:])
                latest = max(latest or (y, m), (y, m))
                rows += rev_rows(r["公司代號"], y, m, num(r["營業收入-當月營收"]),
                                 num(r["營業收入-上月比較增減(%)"]), num(r["營業收入-去年同月增減(%)"]), url, src)
        except Exception as e:
            log(f"{src} failed: {e!r}")
    return rows, latest


def existing_periods():
    """(item, period) pairs already stored for monthly revenue -> backfill only what is missing."""
    path = os.path.join(DATA, CSV_NAME)
    have = set()
    if os.path.exists(path):
        with open(path) as f:
            for r in csv.DictReader(f):
                if r["category"] == "company_revenue" and r["metric"] == "revenue":
                    have.add((r["item"], r["period"]))
    return have


def collect_mops_backfill(latest):
    """Fill up to BACKFILL_MONTHS months before `latest` from MOPS static HTML (cp950)."""
    rows = []
    if not latest:
        today = datetime.date.fromisoformat(TODAY)
        latest = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    have = existing_periods()
    y, m = latest
    months = []
    for _ in range(BACKFILL_MONTHS):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        months.append((y, m))
    fails = 0
    for y, m in months:
        for mkt in ("sii", "otc"):
            codes = [c for c, (n, mk) in TW_COMPANIES.items() if mk == mkt
                     and (f"{n} {c}", f"{y}-{m:02d}") not in have]
            if not codes:
                continue
            url = MOPS.format(mkt=mkt, roc=y - 1911, m=m)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=40) as r:
                    page = r.read().decode("cp950", "replace")
                found = {}
                for code in codes:
                    mm = re.search(r"<td[^>]*>%s</td>(.*?)</tr>" % code, page, re.S)
                    if not mm:
                        continue
                                        tds = [_cell(c) for c in re.findall(r"<t[dD][^>]*>(.*?)</t[dD]>", mm.group(1), re.S)]
                    found[code] = tds
                    # cells: name, this month, last month, same month last year, MoM %, YTD, YTD last year, YTD YoY %
                    cur, ly = num(tds[1]), num(tds[3])
                    yoy = (cur / ly - 1) * 100 if cur and ly else None
                    rows += rev_rows(code, y, m, cur, num(tds[4]), yoy, url, "MOPS t21sc03")
                save_raw(f"dram_mops_{mkt}_{y}_{m:02d}.json", found)
                time.sleep(0.5)
            except Exception as e:
                fails += 1
                log(f"MOPS {mkt} {y}-{m:02d} failed: {e!r}")
                if fails >= 4:
                    log("MOPS backfill aborted after 4 failures")
                    return rows
    return rows


# ---------------------------------------------------------------- Micron via SEC XBRL
SEC = "https://data.sec.gov/api/xbrl/companyconcept/CIK0000723125/us-gaap/{}.json"
SEC_UA = {"User-Agent": "ai-tracking research contact@example.com"}


def quarters(facts):
    """{end: value} for single fiscal quarters; Q4 = FY minus 9-month YTD with the same start."""
    by = {}
    for f in facts:
        by[(f["start"], f["end"])] = f["val"]
    d = lambda s: datetime.date.fromisoformat(s)
    q = {}
    for (s, e), v in by.items():
        days = (d(e) - d(s)).days
        if 80 <= days <= 100:
            q[e] = v
    for (s, e), v in by.items():
        if 350 <= (d(e) - d(s)).days <= 380 and e not in q:
            ytd = [(e2, v2) for (s2, e2), v2 in by.items() if s2 == s and 260 <= (d(e2) - d(s2)).days <= 290]
            if ytd:
                q[e] = v - ytd[0][1]
    return q


def micron_label(end):
    e = datetime.date.fromisoformat(end)
    fy = e.year + 1 if e.month >= 10 else e.year
    qn = {11: 1, 12: 1, 1: 1, 2: 2, 3: 2, 4: 2, 5: 3, 6: 3, 7: 3, 8: 4, 9: 4, 10: 4}[e.month]
    return f"FY{fy}Q{qn}"


def collect_micron():
    rows = []
    try:
        url_r = SEC.format("RevenueFromContractWithCustomerExcludingAssessedTax")
        url_g = SEC.format("GrossProfit")
        rev_j = fetch_json(url_r, headers=SEC_UA)
        gp_j = fetch_json(url_g, headers=SEC_UA)
        keep = lambda j: [f for f in j["units"]["USD"] if f["end"] >= "2021-01-01"]
        save_raw("dram_sec_micron_revenue.json", keep(rev_j))
        save_raw("dram_sec_micron_grossprofit.json", keep(gp_j))
        rev, gp = quarters(keep(rev_j)), quarters(keep(gp_j))
        ends = sorted(rev)
        for e in ends:
            if e < "2021-11-01":  # from FY2022Q1
                continue
            base = dict(date=e, period=micron_label(e), category="company_financials", item="Micron MU",
                        source="SEC XBRL companyconcept", source_url=url_r)
            rows.append(row(metric="revenue", value=fmt(rev[e] / 1e6, 1), unit="USD_m", **base))
            prev = [p for p in ends if 350 <= (datetime.date.fromisoformat(e) - datetime.date.fromisoformat(p)).days <= 380]
            if prev and rev[prev[0]]:
                rows.append(row(metric="yoy_pct", value=fmt((rev[e] / rev[prev[0]] - 1) * 100, 2), unit="pct", **base))
            if e in gp and rev[e]:
                rows.append(row(metric="gross_margin_pct", value=fmt(gp[e] / rev[e] * 100, 2), unit="pct",
                                **dict(base, source_url=url_g)))
    except Exception as e:
        log(f"Micron SEC failed: {e!r}")
    return rows


# ---------------------------------------------------------------- main
def collect() -> int:
    rows = []
    rows += collect_trendforce()
    tw, latest = collect_tw_api()
    rows += tw
    try:
        rows += collect_mops_backfill(latest)
    except Exception as e:
        log(f"MOPS backfill failed: {e!r}")
    rows += collect_micron()
    return upsert_csv(CSV_NAME, FIELDS, rows, KEY)


if __name__ == "__main__":
    print(collect())
