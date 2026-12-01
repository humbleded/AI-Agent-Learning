"""Four-service canary check. Use only on a disposable stack with a dedicated account."""
import argparse
import json
import os
import re
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener


def check(base, username, password):
    if urlsplit(base).hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("use a loopback canary or SSH forward")
    opener = build_opener(ProxyHandler({}))

    def fetch(path, body=None, token=None, expected=200, multipart=None):
        headers = {}
        payload = None
        if body is not None:
            headers["Content-Type"]="application/json"
            payload=json.dumps(body).encode()
        if multipart:
            headers["Content-Type"]="multipart/form-data; boundary=workbench-verification"
            payload=multipart
        if token:
            headers["Authorization"]="Bearer "+token
        try:
            res=opener.open(Request(base+path,data=payload,headers=headers),timeout=55)
        except HTTPError as exc:
            res=exc
        with res:
            assert res.status == expected, (path,res.status,expected)
            raw=res.read()
            if res.headers.get_content_type()=="application/json":
                return json.loads(raw)
            return raw

    page=fetch("/login").decode()
    script=re.search(r'src="(/assets/[^"]+\.js)"',page).group(1)
    assert len(fetch(script))>1000
    guest=fetch("/api/auth/guest",{})["access_token"]
    assert fetch("/api/knowledge/status",token=guest)["stored_document_count"] >= 1
    def question(query,token):
        raw=fetch("/api/knowledge/stream",{"question":query},token).decode()
        frame=next(frame for frame in raw.split("\n\n") if frame.startswith("event: final\n"))
        return json.loads(frame.splitlines()[1][6:])
    quoted=question("TICKET_PORT",guest)
    assert not quoted["refused"] and "[K1]" in quoted["answer"]
    source=quoted["sources"][0]["source_id"]
    assert "8000" in fetch("/api/knowledge/source/"+source,token=guest)["content"]
    fetch("/api/imports",{"title":"test","content":"unused"},guest,403)
    token=fetch("/api/auth/login",{"username":username,"password":password})["access_token"]
    platform=fetch("/api/admin/platform",token=token)
    imported=fetch("/api/imports",{"title":"Canary runbook","content":"RUNTIMECHECK42 confirms a stored canary record."},token,202)
    deadline=monotonic()+22
    while monotonic()<deadline:
        job=fetch("/api/imports/"+imported["id"],token=token)
        if job["status"] in {"succeeded","failed"}:
            break
        sleep(.25)
    assert job["status"]=="succeeded" and job["progress"]==100
    assert any(s["source_id"]==job["source_id"] for s in question("RUNTIMECHECK42",token)["sources"])
    fetch("/api/knowledge/source/"+job["source_id"],token=guest,expected=404)
    note=fetch("/api/memory",{"kind":"semantic","content":"RUNTIMECHECK42","source":"canary","ttl_seconds":120},token,201)
    assert any(n["id"]==note["id"] for n in fetch("/api/memory",token=token)["items"])
    import struct, zlib
    def chunk(kind,b):
        return struct.pack(">I",len(b))+kind+b+struct.pack(">I",zlib.crc32(kind+b))
    png=b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">2I5B",1,1,8,2,0,0,0))+chunk(b"IDAT",zlib.compress(bytes(4)))+chunk(b"IEND",b"")
    multipart=b'--workbench-verification\r\nContent-Disposition: form-data; name="file"; filename="canary.png"\r\nContent-Type: image/png\r\n\r\n'+png+b'\r\n--workbench-verification--\r\n'
    media=fetch("/api/media",token=token,expected=201,multipart=multipart)
    assert fetch(media["url"],token=token)==png
    run=fetch("/api/incidents/runs",{"preset_id":"normal","mode":"multi","provider":"local"},token,201)
    assert run["status"]=="pending" and run["metrics"]["tool_calls"]==3,(run["status"],run.get("stop_reason"))
    path="/api/incidents/runs/"+run["thread_id"]
    decision={"decision":"approve","idempotency_key":"canary-approve"}
    assert fetch(path+"/resume",decision,token)["status"]=="completed"
    history=fetch(path+"/history",token=token)["snapshots"]
    assert fetch(path+"/resume",decision,token)["status"]=="completed"
    assert len(fetch(path+"/history",token=token)["snapshots"])==len(history)
    traces=fetch("/api/observability/traces",token=token)["items"]
    report=fetch("/api/observability/evaluation",token=token)
    assert report["available"]
    assert any(s["kind"]=="tool" for t in traces for s in t["spans"])
    assert any(s.get("source_ids") for t in traces for s in t["spans"])
    return {"frontend_js_bytes":len(fetch(script)),"cache":platform["cache"],
            "guest_source_status":200,"guest_write_status":403,"guest_private_source_status":404,
            "import_progress":job["progress"],"media":media["provider"],"diagnosis":run["metrics"],
            "history":[item["status"] for item in history],"trace_count":len(traces)}


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("username")
    args=parser.parse_args()
    print(json.dumps(check(args.base.rstrip("/"),args.username,os.environ["WORKBENCH_VERIFY_PASSWORD"]),indent=2))
