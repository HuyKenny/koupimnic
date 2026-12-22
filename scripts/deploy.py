#!/usr/bin/env python3
"""Deploy dist/ as Workers static assets — no Worker script anywhere, so no request is ever billed.

    python3 scripts/deploy.py staging       # one Worker "koupimnic-staging" on workers.dev (noindex build, must fit one Worker)
    python3 scripts/deploy.py production    # main Worker on koupimnic.cz/* (+ www) and, if needed, shard Workers

    python3 scripts/deploy.py production --plan   # only print the split and check the limits (no upload, dist/ untouched)

Workers FREE plan (since 22. 12. 2026): a Worker version holds at most 20 000 files (KNC_WORKER_FILES, default 18 500
with headroom) and the account has no room for new Workers. When dist/ is bigger, ALL product pages /produkt/<x>… move
into the existing shard Workers koupimnic-s00..s03 by the first character of the slug; each shard gets the routes
koupimnic.cz/produkt/<x>* (more specific routes win over koupimnic.cz/*). Every shard is assets-only too. The split is
checked before anything is uploaded: a Worker over the limit, or a need for more shards than exist, stops the deploy
(build with fewer products: KNC_MAX_PRODUCTS). This script never creates a Worker.
Needs CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID in the environment (GitHub secrets). Prints no secrets.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from collections import Counter, defaultdict
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
DIST = APP / "dist"
LIMIT = int(os.environ.get("KNC_WORKER_FILES", "18500"))   # Workers Free: 20 000 files per version
SHARDS = [f"koupimnic-s{i:02d}" for i in range(int(os.environ.get("KNC_SHARDS", "4")))]   # existing Workers only
SHARD_EXTRA = ("404.html", "_headers", "_redirects")          # copied into every shard
WRANGLER = "wrangler@4.151.3"
ZONE = "koupimnic.cz"


def count(d):
    return sum(1 for p in d.rglob("*") if p.is_file())


FORBIDDEN = ("main", "d1_databases", "kv_namespaces", "r2_buckets", "durable_objects", "queues", "services", "ai", "browser",
             "vectorize", "hyperdrive", "analytics_engine_datasets", "triggers", "cron", "workflows")


def wrangler(cfg, name, cmd=("deploy",), capture=False):
    """Cost guard: this site must stay assets-only (no Worker script, no D1/KV/R2/AI binding, no cron) — static asset
    requests are free, anything with code or storage is billed on the shared Cloudflare account."""
    bad = [k for k in FORBIDDEN if k in cfg]
    if bad:
        sys.exit(f"refusing to deploy {name}: billed features in config: {bad}")
    if set(cfg.get("assets", {})) - {"directory", "html_handling", "not_found_handling"}:
        sys.exit(f"refusing to deploy {name}: unexpected assets options")
    path = APP / f".wrangler-{name}.json"
    path.write_text(json.dumps(cfg, indent=1))
    r = subprocess.run(["npx", "--yes", WRANGLER, *cmd, "--config", str(path)], cwd=APP, capture_output=capture, text=capture)
    path.unlink(missing_ok=True)
    if capture:
        print(r.stdout[-3000:], r.stderr[-2000:], sep="\n")
    return r


def upload(cfg, name):
    """Upload a new version WITHOUT serving it (the slow part: tens of thousands of files). Returns its version id, or
    None when the Worker does not exist yet (first deploy of a new shard)."""
    r = wrangler(cfg, name, ("versions", "upload", "--message", "koupimnic build"), capture=True)
    m = re.search(r"Worker Version ID:\s*([0-9a-f-]{36})", (r.stdout or "") + (r.stderr or ""))
    if r.returncode or not m:
        if re.search(r"does not (yet )?exist", (r.stderr or "") + (r.stdout or "")) or "10007" in (r.stderr or ""):
            return None
        sys.exit(f"version upload of {name} failed")
    return m.group(1)


def activate(cfg, name, version):
    """Serve the uploaded version (about a second). Returns an error text or None (runs in threads: no sys.exit here)."""
    if wrangler(cfg, name, ("versions", "deploy", f"{version}@100%", "--yes", "--message", "koupimnic build")).returncode:
        return f"activating {name} failed"
    return None


def cf_api(path, token, method="GET"):
    req = urllib.request.Request(f"https://api.cloudflare.com/client/v4{path}",
                                  headers={"Authorization": f"Bearer {token}"}, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def release_stale_produkt_routes(token):
    """Delete every koupimnic.cz/produkt/<char>* route via the API before (re)assigning the new shard plan.

    `wrangler triggers deploy` only ADDS/updates the routes it's given — it never releases a route a Worker
    held before but dropped from its new list. When the shard plan shifts (a letter moves to a different
    shard), the old owner keeps the route forever and the new owner's deploy fails with "Can't deploy routes
    that are assigned to another worker" (20. 12. 2026: s00-s03 all shifted by one range, deploy stuck for
    3 days). Routes are reassigned ~1 s later in phase 2, so the gap is too short to matter.
    """
    zone = cf_api(f"/zones?name={ZONE}", token)["result"][0]["id"]
    routes = cf_api(f"/zones/{zone}/workers/routes", token)["result"]
    stale = [r for r in routes if "/produkt/" in r["pattern"]]
    for r in stale:
        cf_api(f"/zones/{zone}/workers/routes/{r['id']}", token, method="DELETE")
    if stale:
        print(f"released {len(stale)} stale produkt/* routes before reassigning")


def routes(cfg, name):
    """Apply the Worker's routes (koupimnic.cz/produkt/<char>*); unchanged routes are a no-op."""
    if wrangler(cfg, name, ("triggers", "deploy")).returncode:
        return f"routes of {name} failed"
    return None


def base_cfg(name, directory):
    return {"name": name, "compatibility_date": "2026-10-01", "preview_urls": False, "observability": {"enabled": False},
            "assets": {"directory": str(directory), "html_handling": "auto-trailing-slash", "not_found_handling": "404-page"}}


def plan_shards(by_prefix, cap, n_shards):
    """Greedy over the sorted slug prefixes: consecutive first characters into shards of <= cap files each; a character
    that does not fit the current shard is split into its 2-character prefixes (routes /produkt/sa*, /produkt/sb*...),
    so a shard is filled almost to the cap. Returns ([(prefixes, files)] for the shards, [prefixes left over])."""
    shards, cur, n, rest = [], [], 0, []
    def close():
        nonlocal cur, n
        if cur:
            shards.append((cur, n))
        cur, n = [], 0
    for ch in sorted(by_prefix):
        parts = [(ch, sum(by_prefix[ch].values()))]
        if n + parts[0][1] > cap:
            parts = sorted(by_prefix[ch].items())
        for pre, c in parts:
            if len(shards) == n_shards:
                rest.append((pre, c))
                continue
            if c > cap:
                sys.exit(f"/produkt/{pre}* alone has {c} files > {cap}: build with fewer products (KNC_MAX_PRODUCTS)")
            if n + c > cap:
                close()
                if len(shards) == n_shards:
                    rest.append((pre, c))
                    continue
            cur.append(pre)
            n += c
    close()
    return shards, rest


def plan(total):
    """-> (main files, [(prefixes, files)]) or exit when the site does not fit the existing Workers. Prefixes that do not
    fit the shards stay in the main Worker (served by koupimnic.cz/*; their old shard routes are released first)."""
    prod = DIST / "produkt"
    if total <= LIMIT or not prod.is_dir():
        if total > LIMIT:
            sys.exit(f"dist has {total} files > {LIMIT} and no /produkt/ to shard")
        return total, []
    by_prefix = defaultdict(Counter)
    for p in prod.iterdir():
        by_prefix[p.name[0]][p.name[:2]] += sum(1 for f in p.rglob("*") if f.is_file()) if p.is_dir() else 1
    product_files = sum(sum(c.values()) for c in by_prefix.values())
    extra = sum(1 for f in SHARD_EXTRA if (DIST / f).exists())
    shards, rest = plan_shards(by_prefix, LIMIT - extra, len(SHARDS))
    main_files = total - product_files + sum(c for _, c in rest)
    print(f"plan: {product_files} product files -> {len(shards)} of {len(SHARDS)} shard Workers: "
          + ", ".join(f"{SHARDS[i]} {n + extra} files ({len(cs)} routes, {cs[0]}..{cs[-1]})" for i, (cs, n) in enumerate(shards))
          + f"; main koupimnic {main_files} files ({len(rest)} product prefixes stay there); limit {LIMIT} per Worker")
    if main_files > LIMIT:
        sys.exit(f"main Worker would hold {main_files} files > {LIMIT} (Workers Free, only {len(SHARDS)} shard Workers exist): "
                 f"build with fewer products (KNC_MAX_PRODUCTS) or listing pages (KNC_MAX_PAGES) - nothing uploaded")
    return main_files, shards


def main():
    env = sys.argv[1] if len(sys.argv) > 1 else "staging"
    total = count(DIST)
    print(f"dist: {total} files")
    if env == "staging":
        if total > LIMIT:
            sys.exit(f"staging must fit one Worker ({total} > {LIMIT}); build with KNC_MAX_PRODUCTS")
        cfg = base_cfg("koupimnic-staging", DIST)
        cfg["workers_dev"] = True
        wrangler(cfg, "koupimnic-staging")
        return
    _, shards = plan(total)
    if "--plan" in sys.argv:
        return
    shard_dirs = []
    prod = DIST / "produkt"
    for i, (chars, _n) in enumerate(shards):
        d = APP / f"dist-s{i:02d}"
        shutil.rmtree(d, ignore_errors=True)
        (d / "produkt").mkdir(parents=True)
        for ch in chars:
            for p in list(prod.glob(f"{ch}*")):
                shutil.move(str(p), d / "produkt" / p.name)
        for f in SHARD_EXTRA:      # _redirects: 301s of dead product URLs are answered by the shard that owns the route
            if (DIST / f).exists():
                shutil.copy(DIST / f, d / f)
        shard_dirs.append((SHARDS[i], d, chars))
    if shard_dirs:
        print(f"sharded: {len(shard_dirs)} shard Workers, main keeps {count(DIST)} files")
    for name, d in [("koupimnic", DIST)] + [(n, d) for n, d, _ in shard_dirs]:
        if count(d) > LIMIT:
            sys.exit(f"{name} would hold {count(d)} files > {LIMIT} (Workers Free) - nothing uploaded")
    # Two phases, so visitors never see a half-deployed site (13. 11. 2026: a deploy of 20+ minutes showed new listings
    # linking to product pages the shards did not have yet, and the other order showed pages without their new CSS):
    #   1. upload every Worker's new version without serving it (the slow part),
    #   2. switch them all within seconds - main first, because it alone serves /assets/ and an /assets/ 404 is cached
    #      for a year; it also still carries the previous CSS/JS (build state), so old pages keep their styles.
    main_cfg = base_cfg("koupimnic", DIST)
    main_cfg["workers_dev"] = False
    main_cfg["routes"] = [{"pattern": f"{ZONE}/*", "zone_name": ZONE}, {"pattern": f"www.{ZONE}/*", "zone_name": ZONE}]
    workers = [("koupimnic", main_cfg)]
    for name, d, chars in shard_dirs:
        cfg = base_cfg(name, d)
        cfg["workers_dev"] = False
        cfg["routes"] = [{"pattern": f"{ZONE}/produkt/{c}*", "zone_name": ZONE} for c in chars]
        workers.append((name, cfg))
    t0 = time.time()
    versions = [(name, cfg, upload(cfg, name)) for name, cfg in workers]
    missing = [name for name, _, v in versions if not v]
    if missing:
        sys.exit(f"Workers {missing} do not exist - this deploy never creates Workers (account at 100/100); nothing switched")
    print(f"phase 1: {len(versions)} versions uploaded in {time.time() - t0:.0f}s, nothing served yet")
    # phase 2: main alone first (~1 s; it serves /assets/), then every shard at the same moment, then the routes.
    # Sequential switching took 28 s on 13. 11.; this way new listings and new product pages go live ~2 s apart.
    t1 = time.time()
    (mname, mcfg, mver), shards = versions[0], versions[1:]
    err = activate(mcfg, mname, mver) if mver else (None if not wrangler(mcfg, mname).returncode else "first deploy of koupimnic failed")
    if err:
        sys.exit(err)
    with ThreadPoolExecutor(max_workers=max(1, len(shards))) as pool:
        errs = list(pool.map(lambda w: activate(w[1], w[0], w[2]) if w[2] else
                             (None if not wrangler(w[1], w[0]).returncode else f"first deploy of {w[0]} failed"), shards))
        print(f"phase 2: all Workers serve the new build {time.time() - t1:.1f}s after the first switch")
        if shard_dirs:
            release_stale_produkt_routes(os.environ["CLOUDFLARE_API_TOKEN"])
        # Routes in passes: when the shard plan shifts (a first character moves to another shard), a shard cannot claim
        # the route until its old owner released it; in one parallel pass that raced and failed (23. 11. 2026: /produkt/f*,
        # n*, u*, v* ended routed to Workers without those pages -> 404). Retry the failed ones after the others applied.
        pending, last = list(versions), []
        for _ in range(len(versions) + 1):
            res = list(pool.map(lambda w: routes(w[1], w[0]), pending))
            failed = [w for w, e in zip(pending, res) if e]
            last = [e for e in res if e]
            if not failed or len(failed) == len(pending) and _ > 0:
                break      # all applied, or no progress in this pass
            pending = failed
        errs += last
    errs = [e for e in errs if e]
    if errs:
        sys.exit("; ".join(errs))
    print(f"phase 2 done in {time.time() - t1:.1f}s (routes included)")


if __name__ == "__main__":
    main()
