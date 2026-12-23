"""Separate, opt-in LAN listener. Never routes requests to the admin handler."""

import hmac
import ipaddress
import json
import secrets
import threading
from urllib.parse import unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = r"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ReceiverHub · 局域网设备看板</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f1f5f8;color:#142f43;font:15px/1.6 "Microsoft YaHei",sans-serif}
header{background:#112e40;color:white}nav,main{margin:auto;max-width:1360px;padding:18px 4%}
nav,.row,.actions{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
nav strong{font-size:19px}nav span{color:#a3e1d5;font-size:14px}
h1,h2,p{margin:0}h1{font-size:25px}h2{font-size:18px;overflow-wrap:anywhere}
input,textarea,button{font:inherit;color:inherit;background:white;border:1px solid #c9d7df;border-radius:8px;padding:8px 12px;max-width:100%}
input:not([type=checkbox]),textarea{width:100%}input:focus,textarea:focus{outline:2px solid #00866f}
textarea{resize:vertical;min-height:78px}
button{cursor:pointer;white-space:nowrap;font-weight:600}button:hover{border-color:#007463}
button:disabled{cursor:default;opacity:.55}.primary{color:white;background:#007765;border-color:#007765}
#login,article,dialog{border:1px solid #d7e3e9;background:white;border-radius:14px;box-shadow:0 3px 12px #16314906;padding:22px;overflow-wrap:anywhere}
#login{max-width:420px;margin:10vh auto 20px;padding:30px}
#login input,#login button{width:100%;margin-top:14px}
p,small{font-size:14px;color:#577083}#login p{margin-top:8px}
#msg{text-align:center;margin:12px auto}.error,#problem{color:#a83a26}
#grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,330px),1fr));gap:16px;margin-top:12px}
article{display:flex;flex-direction:column;gap:10px}article .row{flex-wrap:nowrap;align-items:flex-start}
.state{white-space:nowrap;border-radius:20px;padding:3px 10px;background:#eef2f5;color:#5e7384;font-size:13px}
.free{color:#006451;background:#dcf6ef}.busy{color:#2055ab;background:#e6efff}
.lines{white-space:pre-line;background:#f3f7f9;border-radius:8px;padding:10px 12px;font-size:14px}
.actions{margin-top:auto;justify-content:flex-end;padding-top:6px}
#tools{display:flex;gap:8px;align-items:center}#search{width:230px;max-width:60vw}
dialog{width:min(740px,94vw);max-height:90vh;color:inherit}dialog::backdrop{background:#0c203875}
label{display:block;font-size:14px;font-weight:600;margin:8px 0}
label input,label textarea{display:block;margin-top:5px;font-weight:400}input[type=checkbox]{display:inline;width:auto}
#fields{display:grid;grid-template-columns:1fr 1fr;gap:0 16px}.wide{grid-column:1/-1}
#info{margin:10px 0;background:#edf6f4;padding:12px;border-radius:8px;color:#155d52}
#problem{padding:6px 0}#exit{font-size:13px;padding:4px 12px}#top{margin:10px 0 14px}
[hidden]{display:none!important}@media(max-width:560px){#fields{grid-template-columns:1fr}#login{margin-top:6vh}article,dialog{padding:16px}}
</style>
<header><nav><strong>ReceiverHub　<span>局域网设备看板</span></strong><div class="row"><span id="role"></span><button id="exit" hidden>退出</button></div></nav></header>
<main>
<form id="login"><h1>查看设备</h1><p>使用查看码或管理码进入，管理操作需填写姓名。</p>
<input type="password" autocomplete="off" id="key" required aria-label="访问码" placeholder="输入访问码"><button class="primary">进入看板</button></form>
<p id="msg" role="status"></p>
<div id="top" hidden><!--DASHBOARD--></div></main>
<dialog id="modal"><form id="operation"><h2 id="title"></h2><p id="info"></p>
<label>操作人姓名<input id="operator" required maxlength="40" autocomplete="off" placeholder="请填写真实姓名"></label>
<div id="fields"></div><label id="confirmBox" hidden><input type="checkbox" id="confirmed"> 已确认固件对应的客户及项目</label>
<p id="problem" role="alert"></p><div class="actions"><button type="button" id="cancel">取消</button><button id="submit" class="primary">确认</button></div></form></dialog>
<script>
const $=id=>document.getElementById(id)
const el=(tag,content,cls='')=>{const e=document.createElement(tag);e.textContent=content;e.className=cls;return e}
const spec={name:['设备名称',40],position:['机架 / 位置',40],model:['型号',100],sn:['登记 SN',48],customer:['当前客户',100],project:['测试项目',160],version:['当前固件版本',100],target_version:['目标固件版本',100],contact:['设备负责人',100],purpose:['详细用途',4000],wiring:['接线和信号源',1500],limits:['使用限制',1500],note:['看板备注',120]}
let key='',who='',busy=false,latest=null,edit=null,writing=false,generation=0
function message(value,error=false){$('msg').textContent=value;$('msg').className=error?'error':''}
function logout(){
 generation++;key='';who='';latest=null;edit=null;board.clear()
 $('operator').value='';$('key').value='';$('role').textContent=''
 $('fields').replaceChildren();$('title').textContent=$('info').textContent=$('problem').textContent='';$('modal').close()
 $('login').hidden=false;$('top').hidden=$('exit').hidden=true
 message('')
}
async function api(path,body){
 const request={headers:{Authorization:'Bearer '+key},signal:AbortSignal.timeout(6000)}
 if(body){request.method='POST';request.headers['Content-Type']='application/json';request.body=JSON.stringify(body)}
 const r=await fetch(path,request)
 if(r.status===403)throw Error('访问码无效或没有操作权限')
 const result=await r.json()
 if(!r.ok)throw Error(result.error||'暂时无法操作，请刷新后重试')
 return result
}
function button(label,action,main=false){
 const b=el('button',label,main?'primary':'');b.onclick=action;return b
}
const board=dashboard({
 open(d,container){
  const a=el('article','')
  a.append(el('h2',d.name),el('p',d.position+' · '+d.use),el('div',d.lines.join('\n'),'lines'))
  if(latest.manage){
   a.append(el('p',[d.asset_id,d.sn,d.model,d.customer,d.project,d.version,d.target_version&&'目标 '+d.target_version,d.firmware].filter(Boolean).join(' · ')))
   a.append(el('small',[(d.owner?'登记人 · '+d.owner:'未登记'),d.connected?'有 TCP 客户端连接':''].filter(Boolean).join('　')))
   const bar=el('div','','actions')
   bar.append(button('编辑档案',()=>openAction(d,'profile')))
   if(d.waitlist.length){
    a.append(el('p','预约顺序 · '+d.waitlist.join(' → ')+(d.offer_until?'，请 '+d.waitlist[0]+' 在 '+new Date(d.offer_until*1000).toLocaleTimeString()+' 前领取':'')))
    bar.append(button('取消预约',()=>openAction(d,'cancel')))
   }
   if(!d.available)bar.append(button('加入预约',()=>openAction(d,'join')))
   if(d.owner)bar.append(button('释放设备',()=>openAction(d,'release'),true))
   else if(d.available||d.offer_until)bar.append(button('登记占用',()=>openAction(d,'claim'),true))
   a.append(bar)
  }
  container.replaceChildren(a)
 }
})
function render(){
 $('role').textContent=latest.manage?'管理模式':'只读模式'
 board.update(latest)
}
async function refresh(){
 if(!key||busy||document.hidden||writing||$('modal').open)return
 const g=generation
 busy=true
 try{
  const data=await api('/overview')
  if(g!==generation)return
  latest=data;$('login').hidden=true;$('key').value='';$('top').hidden=$('exit').hidden=false
  if($('msg').className==='error')message('')
  render()
 }catch(e){
  if(g!==generation)return
  if(!$('login').hidden||e.message.includes('访问码')){logout();message(e.message,true)}
  else {latest=null;board.clear();message('连接中断，正在重试',true)}
 }finally{busy=false}
}
async function openAction(d,kind){
 const g=generation
 edit={kind,id:d.id,revision:d.revision}
 $('operator').value=who;$('problem').textContent='';$('fields').replaceChildren()
 $('confirmed').checked=false;$('confirmBox').hidden=kind!=='profile'
 $('submit').disabled=kind==='profile'
 const verb={join:'加入预约',cancel:'取消预约',claim:'登记占用',release:'释放设备',profile:'保存档案'}[kind]
 $('title').textContent=(kind==='profile'?'编辑档案':verb)+' · '+d.name
 $('submit').textContent=verb
 $('info').textContent=kind==='join'?'按姓名排队，设备可用时队首有 15 分钟登记。':kind==='cancel'?'请填写预约时使用的姓名。':kind==='release'?'请填写原登记人姓名。释放登记不会断开正在使用的 TCP 连接。':kind==='claim'?'登记用于协调使用，其他人仍可通过网桥连接。':'正在读取最新档案…'
 $('modal').showModal();$('operator').focus()
 if(kind!=='profile')return
 const target=edit
 try{
  const data=await api('/profile?id='+encodeURIComponent(d.id))
  if(g!==generation||target!==edit||!$('modal').open)return
  edit.revision=data.revision
  $('info').textContent=data.review?'固件已变更，请确认对应客户和项目。':'修改会同步到管理电脑并记入履历。换机、改绑和下架请在本机操作。'
  for(const [k,[label,max]] of Object.entries(spec)){
   const wrap=el('label',label,max>1000||k==='note'?'wide':'')
   const field=document.createElement(max>1000?'textarea':'input')
   field.name=k;field.maxLength=max;field.value=data.fields[k]||''
   field.required=['name','position'].includes(k);field.readOnly=k==='sn'&&!!field.value
   wrap.append(field);$('fields').append(wrap)
  }
  $('submit').disabled=false
 }catch(e){$('problem').textContent=e.message}
}
$('operation').onsubmit=async e=>{
 e.preventDefault()
 if(writing||!edit)return
 const operator=$('operator').value.trim()
 if(!operator){$('problem').textContent='请填写姓名';return}
 const body={id:edit.id,revision:edit.revision,operator}
 const profile=edit.kind==='profile'
 if(profile)body.fields={...Object.fromEntries(new FormData(e.target)),confirmed_project:$('confirmed').checked}
 else body.action=edit.kind
 $('submit').disabled=$('cancel').disabled=writing=true
 try{
  await api(profile?'/profile':'/usage',body)
  who=operator;generation++;$('modal').close();message($('submit').textContent+'成功 · '+who)
 }catch(err){$('problem').textContent=err.message}
 finally{writing=false;$('submit').disabled=$('cancel').disabled=false;refresh()}
}
$('login').onsubmit=e=>{e.preventDefault();key=$('key').value.trim();refresh()}

$('exit').onclick=logout
$('cancel').onclick=()=>$('modal').close()
$('modal').oncancel=e=>{if(writing)e.preventDefault()}
$('modal').onclose=()=>{edit=null;refresh()}
document.addEventListener('visibilitychange',refresh)
setInterval(refresh,3000)
</script></html>"""


def filtered(data, manage=False, board=False, local=False):
    items = []
    channels = {c["id"]: c for c in data["channels"]}
    for d in data["devices"]:
        if d["lifecycle"] != "在架":
            continue
        ids = [f"{d['host']}:{p['port']}" for p in d["channels"]]
        rows = [channels.get(key, dict(id=key, state="待核对映射", clients=None)) for key in ids]
        clients = [ip for c in rows for ip in (c.get("clients") or [])]
        use = "使用中" if d["owner"] or clients else "空闲" if d["available"] else "不可分配"
        item = dict(
            name=d["name"],
            position=d["position"],
            use=use,
            lines=[f"{c['id']}　{c['state']}" for c in rows],
        )
        if manage:
            item.update(
                id=d["id"],
                revision=d["revision"],
                owner=d["owner"],
                available=d["available"],
                connected=bool(clients),
                waitlist=d.get("waitlist", []),
                offer_until=d.get("offer_until", 0),
            )
        if board:
            issue = d.get("issue", "")
            if not rows:
                issue = issue or "待核对映射"
            if not manage and issue == "SN 待核对":
                issue = "设备待核对"
            unknown = issue in ("采集机失联", "采样延迟", "占用未知", "检查中")
            state = (
                "lost"
                if unknown
                else "bad"
                if issue
                else "busy"
                if use == "使用中"
                else ("free" if d["available"] else "bad")
            )
            if not issue and d.get("waitlist"):
                state = "busy"
            item.update(issue=issue, state=state, host=d["host"])
            if manage:
                item.update(
                    {
                        k: d.get(k, "")
                        for k in (
                            "asset_id",
                            "sn",
                            "model",
                            "board",
                            "customer",
                            "project",
                            "version",
                            "review",
                            "target_version",
                            "firmware",
                        )
                    }
                )
                item.update(
                    connection_count=len(clients),
                    unknown_clients=any(c["clients"] is None for c in rows),
                )
            if local:
                item.update(
                    sources=[c.get("source", "") for c in rows],
                    clients=list(dict.fromkeys(clients)),
                    speed=sum(c.get("speed", 0) for c in rows),
                )
        items.append(item)
    return dict(time=data["time"], items=items, manage=manage)


def networks(host, subnets):
    if not subnets:
        return [ipaddress.IPv4Network(host + "/24", strict=False)]
    if not isinstance(subnets, list) or not all(isinstance(s, str) for s in subnets):
        raise ValueError("lan_subnets 应填写网段列表")
    nets = [ipaddress.IPv4Network(s) for s in subnets]
    if any(n.prefixlen == 0 or n.is_multicast for n in nets):
        raise ValueError("请指定具体的局域网网段")
    return nets


def allowed(host, nets):
    return any(ipaddress.IPv4Address(host) in n for n in nets)


def load_key(path):
    if not path.exists():
        with path.open("x", encoding="ascii") as f:
            f.write(secrets.token_urlsafe(24))
    key = path.read_text("ascii").strip()
    if len(key) < 16 or not key.isprintable():
        raise ValueError("访问码至少需要 16 位")
    return ("Bearer " + key).encode()


def make_server(
    host, port, folder, snapshot, *, management=False, subnets=None, profile=None, usage=None
):
    nets = networks(host, subnets)
    read_key = load_key(folder / "lan-access.key")
    write_key = load_key(folder / "lan-manage.key") if management else None
    if management and (write_key == read_key or not profile or not usage):
        raise ValueError("管理码和查看码必须不同，且需提供管理接口")

    class View(BaseHTTPRequestHandler):
        timeout = 6

        def log_message(self, *_):
            pass

        def permitted(self):
            return self.headers.get("Host") == f"{host}:{self.server.server_port}" and allowed(
                self.client_address[0], nets
            )

        def role(self):
            value = self.headers.get("Authorization", "").encode()
            if write_key and hmac.compare_digest(value, write_key):
                return "manage"
            if hmac.compare_digest(value, read_key):
                return "access"
            return None

        def reply(self, data, status=200, html=False):
            from deployment import dashboard_page

            body = (
                dashboard_page(PAGE).encode()
                if html
                else json.dumps(data, ensure_ascii=False).encode()
            )
            self.send_response(status)
            self.send_header(
                "Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8"
            )
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.permitted():
                return self.send_error(403)
            if self.path == "/":
                return self.reply(None, html=True)
            role = self.role()
            if self.path in ("/view", "/overview") and role:
                return self.reply(filtered(snapshot(), role == "manage", self.path == "/overview"))
            if role == "manage" and self.path.startswith("/profile?id="):
                result = profile(unquote(self.path.split("=", 1)[1]))
                if result is None:
                    return self.reply({"error": "设备状态已变化，请刷新。"}, 409)
                return self.reply(result)
            return self.send_error(403)

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                return self.send_error(400)
            if not 0 < length <= 65536:
                return self.send_error(400)
            raw = self.rfile.read(length)
            if (
                not self.permitted()
                or self.role() != "manage"
                or self.path not in ("/usage", "/profile")
                or self.headers.get("Origin") != f"http://{host}:{self.server.server_port}"
            ):
                return self.send_error(403)
            try:
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("请求格式错误")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("请求格式错误")
                operator = data["operator"]
                if (
                    not isinstance(operator, str)
                    or not 1 <= len(operator.strip()) <= 40
                    or not operator.isprintable()
                ):
                    raise ValueError("请填写操作人姓名，最多 40 字")
                operator = operator.strip()
                device_id = data["id"]
                rev = data["revision"]
                if not isinstance(device_id, str) or type(rev) is not int:
                    raise ValueError("请重新打开设备")
                if self.path == "/usage":
                    if data["action"] not in ("claim", "release", "join", "cancel"):
                        raise ValueError("无效操作")
                    ok = usage(device_id, data["action"], operator, rev)
                    conflict = "无法登记或释放，请核对设备状态及登记姓名。"
                else:
                    fields = data["fields"]
                    if not isinstance(fields, dict) or not fields:
                        raise ValueError("请填写设备档案")
                    ok = profile(device_id, fields, rev, operator)
                    conflict = "档案已更新。请保留你的修改，重新打开档案后再保存。"
                if not ok:
                    return self.reply({"error": conflict}, 409)
                return self.reply({"ok": True})
            except (json.JSONDecodeError, KeyError, TypeError, StopIteration, RecursionError):
                return self.reply({"error": "请求或设备无效"}, 400)
            except ValueError as exc:
                return self.reply({"error": str(exc) or "输入无效"}, 400)
            except OSError:
                return self.reply({"error": "暂时无法保存，请检查管理电脑。"}, 503)

    return ThreadingHTTPServer((host, port), View)


def start_view(host, port, folder, snapshot, **kwargs):
    server = make_server(host, port, folder, snapshot, **kwargs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://{host}:{port}/"
