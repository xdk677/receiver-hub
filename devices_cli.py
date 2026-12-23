"""Local AI / CLI interface for ReceiverHub. Python 3.7+, standard library only."""

import argparse
import json
import re
import sys
import urllib.error
import urllib.request

from deployment import SITE

BASE = f"http://127.0.0.1:{SITE['web_port']}"
client = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def list_devices():
    with client.open(BASE + "/status", timeout=5) as response:
        state = json.load(response)
    ports = {ch["id"]: ch for ch in state["channels"]}
    result = []
    for device in state["devices"]:
        ids = [device["host"] + ":" + str(c["port"]) for c in device["channels"]]
        if device["lifecycle"] != "在架":
            ids = []
        channels = [ports[key] for key in ids]

        def identity(field, default):
            return next((ch[field] for ch in channels if ch[field]), default)

        result.append(
            dict(
                id=device["id"],
                asset_id=device["asset_id"],
                customer=device["customer"],
                lifecycle=device["lifecycle"],
                review=device["review"],
                detected_sn=device["detected_sn"],
                mapping_issue=device["mapping_issue"],
                name=device["name"],
                position=device["position"],
                sn=device["sn"] or identity("live_sn", ""),
                version=device["version"]
                if device["detected_sn"]
                else identity("live_version", device["version"]),
                purpose=device["purpose"],
                project=device["project"],
                model=device["model"],
                limits=device["limits"],
                contact=device["contact"],
                wiring=device["wiring"],
                owner=device["owner"],
                waitlist=device.get("waitlist", []),
                offer_until=device.get("offer_until", 0),
                available=device["available"],
                endpoints=ids,
                states=[ch["state"] for ch in channels],
                revision=device["revision"],
            )
        )
    return result


def send(path, body):
    with client.open(BASE + "/", timeout=5) as response:
        token = re.search(rb"'X-Session':'(\w+)'", response.read()).group(1).decode()
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"X-Session": token, "Content-Type": "application/json"},
    )
    with client.open(req, timeout=10) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser(description="ReceiverHub 设备查询、登记与释放")
    parser.add_argument(
        "action",
        choices=[
            "free",
            "list",
            "claim",
            "release",
            "history",
            "join",
            "cancel",
            "plan",
            "allocate",
        ],
        nargs="?",
        default="free",
    )
    parser.add_argument("device", nargs="?", help="设备全名、SN 或设备 ID")
    parser.add_argument("--owner", help="使用人")
    parser.add_argument("--search", help="按用途、型号、项目或设备名称筛选")
    parser.add_argument("--count", type=int, default=1)
    parser.add_argument("--ports", type=int, default=1)
    parser.add_argument("--version", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--confirm", action="store_true", help="授权按本次条件逐台登记")
    args = parser.parse_args()
    if args.action in ("plan", "allocate"):
        if args.device:
            parser.error("请使用 --search 指定条件")
        if args.action == "allocate" and (not args.confirm or not (args.owner or "").strip()):
            parser.error("自动登记需要 --owner 和 --confirm")
        plan = send(
            "/dispatch",
            dict(
                count=args.count,
                ports=args.ports,
                version=args.version,
                model=args.model,
                search=args.search or "",
            ),
        )
        if args.action == "allocate":
            if plan["matched"] < plan["requested"]:
                return dict(plan, ok=False, registered=[], error="可用设备数量不足，未登记")
            registered = []
            failed = []
            for d in plan["candidates"]:
                try:
                    send(
                        "/usage",
                        dict(id=d["id"], action="claim", owner=args.owner, revision=d["revision"]),
                    )
                    registered.append(d["id"])
                except (OSError, ValueError):
                    failed.append(d["id"])
            plan.update(ok=not failed, registered=registered, unconfirmed=failed)
        return plan
    if args.action in ("claim", "release", "join", "cancel") and (
        not args.device or not args.owner
    ):
        parser.error("请指定设备和 --owner 使用人")
    devices = list_devices()
    if args.action == "history":
        with client.open(BASE + "/history", timeout=5) as response:
            history = json.load(response)
        return [
            dict(id=d["id"], asset_id=d["asset_id"], name=d["name"], **e)
            for d in devices
            if not args.device or args.device in (d["id"], d["sn"], d["name"], d["asset_id"])
            for e in history.get(d["id"], [])
            if not args.search
            or args.search.casefold() in json.dumps(e, ensure_ascii=False).casefold()
        ]
    if args.search:
        devices = [
            d
            for d in devices
            if any(
                args.search.casefold() in d[k].casefold()
                for k in (
                    "purpose",
                    "project",
                    "name",
                    "model",
                    "sn",
                    "customer",
                    "version",
                    "lifecycle",
                    "asset_id",
                )
            )
        ]
    if args.action in ("free", "list"):
        return [d for d in devices if args.action == "list" or d["available"]]
    matches = [d for d in devices if args.device in (d["name"], d["id"], d["sn"], d["asset_id"])]
    if len(matches) != 1:
        raise ValueError("未找到唯一设备，请使用 list 返回的设备 ID")
    device = matches[0]
    body = dict(action=args.action, id=device["id"], revision=device["revision"], owner=args.owner)
    send("/usage", body)
    return dict(
        action=args.action,
        id=device["id"],
        owner=args.owner,
        name=device["name"],
        endpoints=device["endpoints"],
        ok=True,
    )


if __name__ == "__main__":
    try:
        # Windows pipes may use a different code page than the receiving AI tool.
        print(json.dumps(main(), ensure_ascii=not sys.stdout.isatty(), indent=2))
    except urllib.error.HTTPError as exc:
        print(
            "登记冲突，请核对设备空闲状态、使用人和最新版本" if exc.code == 409 else str(exc),
            file=sys.stderr,
        )
        sys.exit(1)
    except (OSError, ValueError, KeyError) as exc:
        print("操作未确认，请检查本机 ReceiverHub 并重新查看清单。", str(exc), file=sys.stderr)
        sys.exit(1)
