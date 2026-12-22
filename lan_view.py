"""Separate, opt-in LAN listener. Never routes requests to the admin handler."""

import hmac
import ipaddress
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = r"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ReceiverHub · 局域网看板</title>
<style>body{margin:0;background:#f2f6f8;color:#153449;font:15px/1.65 "Microsoft YaHei",sans-serif}header{padding:18px 5%;background:#102e42;color:white;font-size:18px}main{margin:32px 5%}input,button{font:inherit;border:1px solid #ccdae3;padding:10px;border-radius:8px}button{background:#007665;color:white;cursor:pointer}section{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,305px),1fr));gap:16px}article{padding:20px;background:white;border:1px solid #d9e7ec;border-radius:13px;white-space:pre-line;overflow-wrap:anywhere}b{display:block;font-size:18px;margin-bottom:10px;color:#007360}p{color:#516a7e}</style>
<header>ReceiverHub　设备使用看板 · 只读</header>
<main><form><input type="password" placeholder="请输入看板访问码" required autocomplete="off"> <button>查看设备</button></form><p></p><section></section></main>
<script>
const form=document.querySelector('form'),msg=document.querySelector('p'),grid=document.querySelector('section')
let key='',busy=false
form.onsubmit=e=>{e.preventDefault();key=form.elements[0].value;refresh()}
async function refresh(){
 if(!key||busy||document.hidden)return
 busy=true
 try {
 const r=await fetch('/view',{headers:{Authorization:'Bearer '+key}})
 if(!r.ok){key='';form.hidden=false;grid.replaceChildren();msg.textContent='访问码无效，请联系平台管理员。';return}
 const data=await r.json()
 form.hidden=true;msg.textContent='已更新 '+data.time+'　·　在架 '+data.items.length+' 台　·　每 3 秒刷新'
 grid.replaceChildren(...data.items.map(d=>{const a=document.createElement('article'),head=document.createElement('b');head.textContent=d.name+'　'+d.use;a.append(head,document.createTextNode([d.position,...d.lines].join('\n')));return a}))
 }catch{msg.textContent='连接中断，正在重试';grid.replaceChildren()}finally{busy=false}
}
setInterval(refresh,3000)
</script></html>"""


def filtered(data):
    items = []
    channels = {c["id"]: c for c in data["channels"]}
    for d in data["devices"]:
        if d["lifecycle"] != "在架":
            continue
        rows = [channels[f"{d['host']}:{p['port']}"] for p in d["channels"]]
        use = (
            "使用中"
            if d["owner"] or any(c.get("clients") for c in rows)
            else "空闲"
            if d["available"]
            else "不可分配"
        )
        items.append(
            dict(
                name=d["name"],
                position=d["position"],
                use=use,
                lines=[f"{c['id']}　{c['state']}" for c in rows],
            )
        )
    return dict(time=data["time"], items=items)


def start_view(host, port, folder, snapshot):
    subnet = ipaddress.IPv4Network(host + "/24", strict=False)
    path = folder / "lan-access.key"
    if not path.exists():
        with path.open("x", encoding="ascii") as f:
            f.write(secrets.token_urlsafe(18))
    key = path.read_text("ascii").strip()
    if len(key) < 16:
        raise OSError("访问码至少需要 16 位")

    class View(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if (
                self.headers.get("Host") != f"{host}:{port}"
                or ipaddress.IPv4Address(self.client_address[0]) not in subnet
            ):
                return self.send_error(403)
            if self.path == "/":
                body = PAGE.encode()
                mime = "text/html"
            elif self.path == "/view" and hmac.compare_digest(
                self.headers.get("Authorization", "").encode(), ("Bearer " + key).encode()
            ):
                body = json.dumps(filtered(snapshot())).encode()
                mime = "application/json"
            else:
                return self.send_error(403)
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer((host, port), View)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://{host}:{port}/"
