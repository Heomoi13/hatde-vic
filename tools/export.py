#!/usr/bin/env python3
"""Build data.json for the public site from raw artifact-db dumps.

Usage: python3 tools/export.py RAW_DIR OUT_JSON
RAW_DIR holds news.txt, feed.txt, promises.txt, bills.txt, parties.txt, meta.txt, qa.txt
(one JSON object per line, as written by db_list with as_file=true; a line may
start with a notice before the JSON object).

If RAW_DIR also holds secret.txt (doc id "key" with field "password"), a second
file data_pr.json is written next to OUT_JSON: the private view (The Age / Herald
Sun feed, pr_only news, *_pr overrides, their Q&A), encrypted with AES-256-GCM
using a key from PBKDF2-SHA256(password). Only the owner can open it on the site.

Public rules:
- feed: keep only src "abc" (The Age / Herald Sun come via library access)
- drop docs with pr_only (stories that came only from PressReader / library access)
- drop private fields: body_pr, why_pr, extra_sources_pr
- strip "PressReader" names from extra_sources
- meta: drop pressreader_status
- qa: grouped by key "<view>:<id>", only for items that are public
"""
import base64, json, os, sys

PRIVATE = {"body_pr", "why_pr", "extra_sources_pr", "pr_only"}


def load(raw, name):
    p = os.path.join(raw, name + ".txt")
    out = []
    if not os.path.exists(p):
        return out
    for line in open(p, encoding="utf-8"):
        i = line.find('{"')
        # the line may start with {"notice":...,"data":...}; parse from first brace
        i = line.find("{")
        if i < 0:
            continue
        try:
            d = json.loads(line[i:])
        except json.JSONDecodeError:
            continue
        if "id" not in d:
            continue
        out.append(d)
    return out


def clean(doc):
    data = dict(doc.get("data") or {})
    if data.get("pr_only"):
        return None
    for k in PRIVATE:
        data.pop(k, None)
    xs = data.get("extra_sources")
    if isinstance(xs, str):
        parts = [s.strip() for s in xs.split(",") if s.strip() and "pressreader" not in s.lower()]
        if parts:
            data["extra_sources"] = ", ".join(parts)
        else:
            data.pop("extra_sources", None)
    if "pressreader.com" in str(data.get("url", "")):
        return None
    data["id"] = doc["id"]
    return data


def main(raw, out):
    res = {}
    for c in ["news", "promises", "bills", "parties", "feed"]:
        res[c] = [x for x in (clean(d) for d in load(raw, c)) if x]
    # The Age / Herald Sun items are read through library access (PressReader): never public
    res["feed"] = [x for x in res["feed"] if x.get("src") == "abc"]
    meta = {d["id"]: dict(d.get("data") or {}) for d in load(raw, "meta")}
    info = meta.get("info", {})
    info.pop("pressreader_status", None)
    res["meta"] = info
    res["parliament"] = meta.get("parliament", {})
    public_ids = {
        "bai": {x["id"] for x in res["news"]},
        "hua": {x["id"] for x in res["promises"]},
        "luat": {x["id"] for x in res["bills"]},
        "dang": {x["id"] for x in res["parties"]},
        "tb": {x["id"] for x in res["feed"]},
    }
    qa = {}
    for d in sorted(load(raw, "qa"), key=lambda d: str((d.get("data") or {}).get("at", ""))):
        x = d.get("data") or {}
        key = str(x.get("key", ""))
        kind, _, item = key.partition(":")
        if item not in public_ids.get(kind, set()):
            continue
        if not x.get("q") or not x.get("a"):
            continue
        src = [s for s in (x.get("sources") or []) if isinstance(s, dict) and str(s.get("url", "")).startswith("https://")]
        qa.setdefault(key, []).append({"q": x["q"], "a": x["a"], "sources": src[:6], "at": x.get("at", "")})
    res["qa"] = qa
    write_private(raw, out, public_ids)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, separators=(",", ":"))
    print(f"news={len(res['news'])} promises={len(res['promises'])} bills={len(res['bills'])} parties={len(res['parties'])} feed={len(res['feed'])} qa_keys={len(qa)} -> {out}")


ITER = 150000


def write_private(raw, out, public_ids):
    sec = {d["id"]: d.get("data") or {} for d in load(raw, "secret")}
    pw = str(sec.get("key", {}).get("password", ""))
    if not pw:
        print("no secret -> data_pr.json not written")
        return
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
    P = {"news": [], "feed": [], "over": {}, "qa": {}}
    for c in ["news", "promises", "bills", "feed"]:
        for d in load(raw, c):
            x = dict(d.get("data") or {})
            x["id"] = d["id"]
            if (c == "feed" and x.get("src") in ("age", "hs")) or (c == "news" and x.get("pr_only")):
                for k, v in (("body_pr", "body"), ("why_pr", "why"), ("extra_sources_pr", "extra_sources")):
                    if x.get(k):
                        x[v] = x[k]
                for k in PRIVATE:
                    x.pop(k, None)
                P[c].append(x)
                continue
            o = {}
            for k, v in (("body_pr", "body"), ("why_pr", "why"), ("extra_sources_pr", "extra_sources")):
                if x.get(k):
                    o[v] = x[k]
            if o:
                P["over"].setdefault(c, {})[d["id"]] = o
    for d in sorted(load(raw, "qa"), key=lambda d: str((d.get("data") or {}).get("at", ""))):
        x = d.get("data") or {}
        key = str(x.get("key", ""))
        kind, _, item = key.partition(":")
        if item in public_ids.get(kind, set()) or not x.get("q") or not x.get("a"):
            continue
        src = [s for s in (x.get("sources") or []) if isinstance(s, dict) and str(s.get("url", "")).startswith("https://")]
        P["qa"].setdefault(key, []).append({"q": x["q"], "a": x["a"], "sources": src[:6], "at": x.get("at", "")})
    salt, iv = os.urandom(16), os.urandom(12)
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITER)
    ct = AESGCM(kdf.derive(pw.encode())).encrypt(iv, json.dumps(P, ensure_ascii=False, separators=(",", ":")).encode(), None)
    b = lambda v: base64.b64encode(v).decode()
    pout = os.path.join(os.path.dirname(os.path.abspath(out)), "data_pr.json")
    with open(pout, "w") as f:
        json.dump({"v": 1, "iter": ITER, "salt": b(salt), "iv": b(iv), "ct": b(ct)}, f)
    print(f"private: feed={len(P['feed'])} news={len(P['news'])} over={sum(len(v) for v in P['over'].values())} qa_keys={len(P['qa'])} -> {pout}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
