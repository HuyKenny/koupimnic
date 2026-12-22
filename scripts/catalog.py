"""Offers -> products for koupimnic.cz, and the state that keeps them stable between runs.

1. Every offer gets a category (taxonomy.classify) or is dropped (accessories, kids, not our range, under the price floor).
2. Size variants of one model in one shop (same itemGroupId, or the same title at a marketplace) become ONE product with a
   list of sizes; the same item in several shops is joined by EAN.
3. select() keeps at most taxonomy.CAP[cat] products per category and KNC_MAX_PRODUCTS overall (Workers Free since
   22. 12. 2026: ~68 000), Google-impression URLs first, then dream brands and good photos, round-robin over shops so
   one big shop cannot fill a category; the global budget is shared out over the categories proportionally.
Slugs, content hashes and a snapshot of products that went away live in data/state/state.json.gz (CI: encrypted release asset).
"""
import gzip
import json
import math
import os
import re
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import taxonomy as X

APP = Path(__file__).resolve().parent.parent
RAW = APP / "data/raw"
WEEKLY = APP / "data/weekly"   # offers frozen by the last weekly (full) run: the product range changes only then
STATE = APP / "data/state"
TODAY = date.today()
DAY = TODAY.toordinal()
GONE_DAYS = 30            # a product that went away keeps a "vyprodáno" page this long, then a redirect stub
REDIRECT_DAYS = 365       # ... then its URL is an instant redirect to its category this long (Kenny 22. 12. 2026), then 404
REDIRECT_CAP = int(os.environ.get("KNC_REDIRECT_CAP", "20000"))   # moved slugs remembered in the state (not files: see build.DEAD_FILES)
# Workers Free (22. 12. 2026): 20 000 files per Worker version, 5 Workers (koupimnic + s00..s03) -> ~73 000 product pages
# at most. Kenny: "klidně sniž počet produktů a kategorie, abychom fungovali free". 0 / unset = this default.
MAX_PRODUCTS = int(os.environ.get("KNC_MAX_PRODUCTS") or 0) or 68000
MIN_PER_CAT = 40          # every category keeps at least this many (or all it has) when the global budget is shared out
PRIORITY = APP / "data/priority-slugs.txt"   # product URLs with Google impressions / 404 hits: always kept while they exist
STATS = {}


def norm_ean(e):
    d = re.sub(r"\D", "", str(e or ""))
    if len(d) in (8, 12, 13, 14) and set(d) != {"0"}:
        d = d.lstrip("0").zfill(13) if len(d) > 8 else d
        return d if len(d) <= 13 else ""
    return ""


def https(u):
    return "https://" + u[7:] if (u or "").startswith("http://") else (u or "")


def new_shops():
    if not WEEKLY.exists():
        return []
    return sorted(p.name.split(".")[0] for p in RAW.glob("*.jsonl.gz") if not (WEEKLY / p.name).exists())


def full_mode():
    """Full run = the range comes from the fresh feeds. Otherwise the range is the weekly snapshot and today's feeds only
    refresh price and link (pages do not appear and vanish every night)."""
    return os.environ.get("KNC_FULL") == "1" or not WEEKLY.exists() or bool(new_shops())


def todays_prices(path):
    over = {}
    if path.exists():
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                if float(r.get("p") or 0) > 0 and r.get("go"):
                    over[r["id"]] = (r["p"], r.get("was"), r["go"], r.get("url"))
    return over


def read_shop(s, full):
    p = (RAW if full else WEEKLY) / f"{s['id']}.jsonl.gz"
    if not p.exists():
        return
    over = {} if full else todays_prices(RAW / f"{s['id']}.jsonl.gz")
    with gzip.open(p, "rt", encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            if over:
                o = over.get(r["id"])
                if not o:
                    continue                      # sold out today: gone from the range until it is back
                r["p"], r["was"], r["go"] = o[0], o[1], o[2]
                r["url"] = o[3] or r.get("url")
            yield r


def load_offers(shops):
    out, dropped, per_cat = [], Counter(), Counter()
    full = full_mode()
    for s in shops:
        n0 = len(out)
        for r in read_shop(s, full):
            cat, sub = X.classify_any(r, s)
            if not cat:
                dropped[s["id"] + ":range"] += 1
                continue
            price = float(r.get("p") or 0)
            if price <= 0 or not r.get("go") or not r.get("img"):
                dropped[s["id"] + ":incomplete"] += 1
                continue
            if price < X.PRICE_FLOOR.get(cat, 0):
                dropped[s["id"] + ":cheap"] += 1
                continue
            desc = X.clean(re.sub(r"<[^>]+>", " ", r.get("d") or ""))
            desc = re.sub(r"(?<=[a-zá-ž0-9)][.:!?])(?=[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ])", " ", desc)     # "vzhled.Výhody:Prémiový" -> spaces
            out.append({
                "shop": s["id"], "oid": str(r["id"]), "g": str(r.get("g") or ""), "title": X.clean(r["t"]), "desc": desc[:1200],
                "brand": X.brand_of(r) or s.get("brand", ""), "ean": norm_ean(r.get("ean")), "img": https(r.get("img")),
                "imgs": [https(u) for u in r.get("imgs") or [] if u][:4], "price": round(price), "was": round(float(r.get("was") or 0)),
                "url": r.get("url") or "", "go": r["go"], "cat": cat, "size": X.clean_size(r.get("size") or ""), "col": X.clean(r.get("col") or "")[:30],
                "market": bool(s.get("marketplace")), "sub": sub,
            })
            per_cat[cat] += 1
        STATS.setdefault("offers_per_shop", {})[s["id"]] = len(out) - n0
    STATS["offers_per_cat"] = dict(per_cat.most_common())
    return out, dropped


class DSU:
    def __init__(self):
        self.p = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


RX_SIZE_TAIL = re.compile(r"[\s,/-]+(vel(ikost|\.)?\s*)?(XXXS|XXS|XS|S|M|L|XL|XXL|XXXL|[2-5]XL|\d{2}(\.5|,5)?|\d{2}/\d{2}|W\d{2}\s*L\d{2})$", re.I)


def model_title(t):
    """Title without a trailing size ("… tričko, XL") so sizes of one model share a name."""
    prev = None
    while prev != t:
        prev, t = t, RX_SIZE_TAIL.sub("", t).strip(" ,-/")
    return t


def cluster(offers, shop_rank):
    dsu = DSU()
    first = {}
    for i, o in enumerate(offers):
        dsu.find(i)
        keys = []
        if o["g"]:
            keys.append(f"g:{o['shop']}:{o['g']}")                                  # one model, many sizes
        elif o["market"]:
            keys.append(f"t:{o['shop']}:{X.fold(model_title(o['title']))}")         # marketplace: same title = same thing
        if o["ean"]:
            keys.append("e:" + o["ean"])                                             # the same item in another shop
        for k in keys:
            if k in first:
                dsu.union(first[k], i)
            else:
                first[k] = i
    groups = defaultdict(list)
    for i, o in enumerate(offers):
        groups[dsu.find(i)].append(o)

    products = []
    for allo in groups.values():
        cats = Counter(o["cat"] for o in allo)
        subs = Counter(o["sub"] for o in allo if o.get("sub"))
        best = {}
        for o in sorted(allo, key=lambda o: o["price"]):
            best.setdefault(o["shop"], o)
        offs = sorted(best.values(), key=lambda o: (o["price"], shop_rank.get(o["shop"], 99)))
        rep = sorted(allo, key=lambda o: (shop_rank.get(o["shop"], 99), -len(o["desc"]), o["price"]))[0]
        eans = sorted({o["ean"] for o in allo if o["ean"]})
        g0 = next((o for o in allo if o["g"]), None)
        pid = f"g:{g0['shop']}:{g0['g']}" if g0 else ("e:" + eans[0] if eans else f"o:{rep['shop']}:{rep['oid']}")
        sizes = sorted({o["size"] for o in allo if o["size"]}, key=X.size_key)
        img = next((o["img"] for o in sorted(allo, key=lambda o: o["price"]) if o["img"]), "")
        imgs = []
        for o in allo:
            for u in [o["img"]] + o["imgs"]:
                if u and u != img and u not in imgs:
                    imgs.append(u)
        brands = Counter(o["brand"] for o in allo if o["brand"])
        products.append({
            "id": pid, "name": X.nice_name(model_title(rep["title"])), "brand": brands.most_common(1)[0][0] if brands else "",
            "cat": cats.most_common(1)[0][0], "desc": max((o["desc"] for o in allo), key=len), "img": img, "imgs": imgs[:6],
            "offers": [{"shop": o["shop"], "price": o["price"], "was": o["was"], "go": o["go"], "url": o["url"]} for o in offs],
            "price": offs[0]["price"], "was": offs[0]["was"], "sizes": sizes[:30], "color": rep["col"], "ean": eans[0] if eans else "",
            "sub": subs.most_common(1)[0][0] if subs else "",
        })
    return products


def discount(p):
    return round(100 * (p["was"] - p["price"]) / p["was"]) if p.get("was") and p["was"] > p["price"] else 0


DEPT_BONUS = {"elektronika": 25, "damska-moda": 15, "panska-moda": 15, "boty": 18, "doplnky": 12, "krasa": 10, "domov": 10, "hracky": 10,
              "sport": 8, "drogerie": 4, "zvirata": 0, "knihy": -5}    # Kenny: iPhones, MacBooks, computers, clothes and shoes first


def quality(p):
    """What makes a product worth its place: sold in several shops, a dream brand, a real photo and description, a real
    discount, and a bit of price (a 30 000 Kč MacBook is more of a dopamine hit than a 300 Kč T-shirt)."""
    return (100 * (len(p["offers"]) - 1) + (40 if X.top_brand(p["brand"]) else 0) + (10 if p["brand"] else 0) + (5 if p["imgs"] else 0)
            + (8 if discount(p) >= 15 else 0) + (5 if len(p["desc"]) >= 120 else 0) + min(15, 3 * math.log10(max(p["price"], 10)))
            + DEPT_BONUS.get(X.CATS[p["cat"]][1], 0))


def priority_slugs():
    if not PRIORITY.exists():
        return []
    return [l.strip() for l in PRIORITY.read_text().splitlines() if l.strip() and not l.startswith("#")]


def select(products, state=None):
    """Per-category caps, de-duplication, then the global budget (Workers Free file limit) shared out over the categories.
    Deterministic (ties by id): the same feeds give the same pages every night.
    Order inside a category: products with Google impressions (data/priority-slugs.txt), then several shops, then the rest
    round-robin over shops by quality. Near-identical variants (same category + same name) keep only the best one."""
    slug_of = (state or {}).get("slugs", {})
    prio = {s: i for i, s in enumerate(priority_slugs())}
    is_prio = lambda p: slug_of.get(p["id"]) in prio
    by_cat = defaultdict(list)
    for p in products:
        by_cat[p["cat"]].append(p)
    picked_by_cat, capped, dups = {}, {}, 0
    for k, ps in by_cat.items():
        cap = X.CAP.get(k, 3000)
        ps.sort(key=lambda p: (-quality(p), p["id"]))
        seen, uniq = set(), []
        for p in ps:
            n = X.fold(p["name"])
            if n in seen and not is_prio(p):
                dups += 1
                continue
            seen.add(n)
            uniq.append(p)
        ps = uniq
        top = [p for p in ps if is_prio(p)]
        multi = [p for p in ps if len(p["offers"]) > 1 and not is_prio(p)]
        queues = defaultdict(list)
        for p in ps:
            if len(p["offers"]) == 1 and not is_prio(p):
                queues[p["offers"][0]["shop"]].append(p)
        order = sorted(queues, key=lambda sid: (-quality(queues[sid][0]), sid))
        picked = top + multi[:max(0, cap - len(top))]
        while len(picked) < cap and any(queues.values()):
            for sid in order:
                if queues[sid] and len(picked) < cap:
                    picked.append(queues[sid].pop(0))
        picked_by_cat[k] = picked
        if len(ps) > len(picked):
            capped[k] = len(ps) - len(picked)
    total = sum(len(v) for v in picked_by_cat.values())
    keep = []
    if total > MAX_PRODUCTS:
        # share the budget proportionally (with a floor), scale until it fits; priority products are never cut
        lo, hi = 0.0, 1.0
        for _ in range(40):
            f = (lo + hi) / 2
            n = sum(max(min(len(v), MIN_PER_CAT), int(len(v) * f), sum(1 for p in v if is_prio(p))) for v in picked_by_cat.values())
            lo, hi = (f, hi) if n <= MAX_PRODUCTS else (lo, f)
        for k, v in picked_by_cat.items():
            q = max(min(len(v), MIN_PER_CAT), int(len(v) * lo), sum(1 for p in v if is_prio(p)))
            keep += v[:q]
            if len(v) > q:
                capped[k] = capped.get(k, 0) + len(v) - q
        capped["_total"] = total - len(keep)
    else:
        for v in picked_by_cat.values():
            keep += v
    STATS["capped"] = capped
    STATS["dups"] = dups
    STATS["priority_kept"] = sum(1 for p in keep if is_prio(p))
    return keep


# ---------------------------------------------------------------- slugs, gone products, state

def product_slug(p):
    s = X.slugify(p["name"])
    b = X.slugify(p["brand"])
    if b and not s.startswith(b) and b not in s:
        s = b + "-" + s
    return s[:80].rsplit("-", 1)[0] if len(s) > 80 else s


def assign_slugs(products, state):
    slugs = state.setdefault("slugs", {})
    used = set(slugs.values())
    new = 0
    for p in products:
        if p["id"] in slugs:
            continue
        base = product_slug(p) or "produkt"
        s, i = base, 2
        while s in used:
            s, i = f"{base}-{i}", i + 1
        slugs[p["id"]] = s
        used.add(s)
        new += 1
    for p in products:
        p["slug"] = slugs[p["id"]]
    return new


def gone_products(products, state, alive=None):
    """A product that went away keeps a "vyprodáno" page for GONE_DAYS (links and search engines keep working). After that
    its URL becomes a redirect stub to the category for REDIRECT_DAYS: state["moved"] = {slug: [category, first stub day]},
    at most REDIRECT_CAP (oldest drop first). A released slug that a new product takes is a live page again (no stub).
    alive = ids of every product in the feeds, built or not: a product left out only by the file budget (select) is not
    "gone" (it may come back with its slug), its old URL simply falls to the 404 page, which sends visitors to its category."""
    gone = state.setdefault("gone", {})
    moved = state.setdefault("moved", {})
    live = {p["id"] for p in products}
    alive = live | set(alive or ())
    for pid, snap in state.get("snap", {}).items():
        if pid not in alive and pid not in gone:
            gone[pid] = dict(snap, day=DAY)
    for pid in list(gone):
        if pid in alive:
            gone.pop(pid)
        elif gone[pid]["day"] < DAY - GONE_DAYS:
            g = gone.pop(pid)
            moved[g["slug"]] = [g["cat"], DAY]
    live_slugs = {p["slug"] for p in products}
    for s in [s for s, (_, d) in moved.items() if s in live_slugs or d < DAY - REDIRECT_DAYS]:
        moved.pop(s)
    if len(moved) > REDIRECT_CAP:
        for s in sorted(moved, key=lambda s: moved[s][1])[:len(moved) - REDIRECT_CAP]:
            moved.pop(s)
    state["snap"] = {p["id"]: {"slug": p["slug"], "name": p["name"], "cat": p["cat"], "img": p["img"], "price": p["price"]} for p in products}
    slugs = state.get("slugs", {})
    keep = alive | set(gone)
    for pid in [k for k in slugs if k not in keep]:       # slugs of products long gone are released
        slugs.pop(pid)
    return gone


def load_state():
    p = STATE / "state.json.gz"
    if p.exists():
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state):
    STATE.mkdir(parents=True, exist_ok=True)
    with gzip.open(STATE / "state.json.gz", "wt", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))
