#!/usr/bin/env python
"""One live brief through the running API, run ON the server (dev only).

Reads the server's own settings (the first key in API_KEYS and
CASE_JWT_SECRET from the app's .env), so no key or token is typed, pasted or
printed. With CASE_AUTH_MODE=node there is no key to mint with: export a real
access token from the test app as CASE_TEST_ACCESS_TOKEN first (--token-env).

Creates a case for a test user, uploads the given files through the real
presign -> PUT -> complete path (the private case bucket), waits for the
worker to extract them, requests a brief, waits for it, and prints ids,
statuses, counts, timings and cost only: never a filename, a document's text
or the brief's text. The case is left in place so the brief can be read in
the API; pass --delete to soft-delete it at the end (purged after 7 days).

    cd /root/v2_multi_agent
    venv/bin/python scripts/case_live_brief.py --stage notice_sent /tmp/case_test/*.pdf

Never run this against production.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def http(method: str, url: str, headers: dict | None = None, body: bytes | None = None, timeout: float = 60):
    req = urllib.request.Request(url, method=method, data=body, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", help="files to upload (PDF, DOCX, images ...)")
    ap.add_argument("--base", default="http://127.0.0.1:5001/pyapi", help="API root on this box")
    ap.add_argument("--user-id", default="case-live-test",
                    help="userId claim of the test owner (CASE_AUTH_MODE=jwt only)")
    ap.add_argument("--token-env", default="CASE_TEST_ACCESS_TOKEN",
                    help="CASE_AUTH_MODE=node: environment variable holding a real access token")
    ap.add_argument("--matter-type", default="cheque_dishonour_ni138")
    ap.add_argument("--stage", default="")
    ap.add_argument("--our-side", default="complainant")
    ap.add_argument("--wait", type=int, default=1200, help="seconds to wait for extraction plus the brief")
    ap.add_argument("--delete", action="store_true", help="soft-delete the case at the end")
    a = ap.parse_args()

    from core import settings as S
    from core.jwt_auth import mint_hs256
    if not S.CASE_WORKSPACE_ENABLED:
        print("CASE_WORKSPACE_ENABLED is off in this .env: nothing to test")
        return 2
    api_key = next((k.strip() for k in (S.API_KEYS or "").split(",") if k.strip()), "")
    if (getattr(S, "CASE_AUTH_MODE", "jwt") or "jwt").strip().lower() == "node":
        # Node checks every token and this server holds no signing key, so the
        # test needs a real access token from the test app (they last 15 min).
        token = os.environ.get(a.token_env, "").strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token:
            print(f"CASE_AUTH_MODE=node: sign in on the test app, put that access token in the "
                  f"{a.token_env} environment variable, and run again within its 15 minutes")
            return 2
    else:
        secret = str(S.CASE_JWT_SECRET or "")
        if not secret:
            print("CASE_JWT_SECRET (or USER_MEMORY_JWT_SECRET) is not set in this .env")
            return 2
        now = int(time.time())
        token = mint_hs256({"userId": a.user_id, "iat": now, "exp": now + a.wait + 600}, secret)
    H = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if api_key:
        H["X-API-Key"] = api_key

    def call(method, path, payload=None):
        st, body = http(method, a.base + path, H, json.dumps(payload).encode() if payload is not None else None)
        try:
            return st, json.loads(body or b"null")
        except ValueError:
            return st, {"raw": body[:120].decode("utf-8", "replace")}

    def code(body):
        d = body.get("detail") if isinstance(body, dict) else None
        return (d or {}).get("code") if isinstance(d, dict) else (body.get("error") if isinstance(body, dict) else None)

    st, body = http("GET", a.base + "/health")
    try:
        cw = json.loads(body)["checks"].get("case_workspace", {})
    except Exception:
        cw = {}
    print(f"health: case_workspace={cw.get('status')} workers_live={(cw.get('queue') or {}).get('workers_live')}")

    st, case = call("POST", "/cases", {"title": "Live brief test", "matter_type": a.matter_type,
                                       "stage": a.stage, "our_side": a.our_side})
    if st != 201:
        print(f"create case: HTTP {st} code={code(case)}")
        return 1
    cid = case["case_id"]
    print(f"case {cid}")

    t0 = time.time()
    for i, path in enumerate(a.files, 1):
        data = open(path, "rb").read()
        st, p = call("POST", f"/cases/{cid}/documents/presign",
                     {"filename": os.path.basename(path), "size_bytes": len(data)})
        if st != 201:
            print(f"  file {i}: presign HTTP {st} code={code(p)}")
            return 1
        up = p["upload"]
        pst, _ = http(up.get("method", "PUT"), up["url"], up["headers"], data, timeout=300)
        cst, c = call("POST", f"/cases/{cid}/documents/{p['doc_id']}/complete")
        print(f"  file {i}: doc {p['doc_id']} ext={p['ext']} bytes={len(data)} put={pst} complete={cst} "
              f"status={c.get('status') if isinstance(c, dict) else None} code={code(c) if cst >= 400 else ''}")

    deadline = time.time() + a.wait
    while time.time() < deadline:
        st, docs = call("GET", f"/cases/{cid}/documents")
        counts = docs.get("counts", {}) if isinstance(docs, dict) else {}
        if counts and not any(k in counts for k in ("uploading", "queued", "processing")):
            break
        time.sleep(5)
    print(f"extraction: {round(time.time() - t0, 1)} s counts={counts}")
    for d in (docs.get("items") or []):
        print(f"  doc {d['doc_id'][:8]} {d['status']} pages={d.get('page_count')} ocr_pages={d.get('ocr_pages')} "
              f"extractor={d.get('extractor')} error={d.get('error_code')}")

    st, b = call("POST", f"/cases/{cid}/brief")
    if st != 202:
        print(f"brief request: HTTP {st} code={code(b)}")
        return 1
    t1 = time.time()
    while time.time() < deadline:
        st, b = call("GET", f"/cases/{cid}/brief")
        if st == 200 and b.get("status") in ("ready", "failed"):
            break
        time.sleep(5)
    print(f"brief: {b.get('status')} in {round(time.time() - t1, 1)} s model={b.get('model_version')} "
          f"error={b.get('error_code')}")
    if b.get("status") == "ready":
        meta = b.get("meta") or {}
        print(f"  usd={meta.get('usd')} usage={meta.get('usage')} unread_pages={meta.get('unread_pages_total')}")
        for s in (b.get("brief") or {}).get("sections", []):
            content = s.get("content")
            print(f"  section {s.get('id')}: {len(json.dumps(content, ensure_ascii=False)) if content else 0} chars")
        for r in ((b.get("brief") or {}).get("deadlines") or []):
            print(f"  deadline {r.get('deadline_id')}: {r.get('status')} overrun={r.get('overrun')}")
        checks = b.get("checks") or []
        print(f"  checks={len(checks)} rules={sorted({c.get('rule') for c in checks})}")
        st, sg = call("GET", f"/cases/{cid}/suggestions")
        print(f"  suggestions: HTTP {st} total={sg.get('total') if isinstance(sg, dict) else None}")
    if a.delete:
        st, _ = call("DELETE", f"/cases/{cid}")
        print(f"soft delete: HTTP {st}")
    return 0 if b.get("status") == "ready" else 1


if __name__ == "__main__":
    sys.exit(main())
