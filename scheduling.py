"""Local scheduling tool for trusted AI/CLI clients. No external model or data upload."""

import re


def recommend(items, request):
    count = request.get("count", 1)
    ports = request.get("ports", 1)
    if (
        type(count) is not int
        or not 1 <= count <= 20
        or type(ports) is not int
        or not 1 <= ports <= 100
    ):
        raise ValueError("请核对数量及通道数")
    filters = {}
    for key in ("model", "version", "search"):
        value = request.get(key, "")
        if not isinstance(value, str) or len(value) > 256:
            raise ValueError("筛选条件无效")
        filters[key] = value.strip().casefold()

    def version(value):
        return value.strip().casefold().removeprefix("v")

    result = []
    for d in items:
        if (
            not d["available"]
            or d.get("review")
            or d.get("firmware") in ("固件不符", "通道版本冲突", "身份待核对")
        ):
            continue
        if len(d["lines"]) < ports or d.get("waitlist"):
            continue
        if filters["model"] and filters["model"] not in [
            str(d.get(k) or "").strip().casefold() for k in ("model", "board")
        ]:
            continue
        fw = version(str(d.get("version") or ""))
        wanted = version(filters["version"])
        if wanted and not re.fullmatch(re.escape(wanted) + r"(?:[_-].*)?", fw):
            continue
        hay = " ".join(
            str(d.get(k) or "")
            for k in (
                "name",
                "customer",
                "project",
                "position",
                "purpose",
                "model",
                "board",
                "sn",
                "version",
                "asset_id",
            )
        ).casefold()
        if not all(word in hay for word in filters["search"].split()):
            continue
        result.append(
            {
                k: d.get(k)
                for k in (
                    "id",
                    "asset_id",
                    "revision",
                    "name",
                    "position",
                    "sn",
                    "version",
                    "firmware",
                    "model",
                    "board",
                    "lines",
                )
            }
        )
    result.sort(
        key=lambda d: (
            d["firmware"] != "一致",
            len(d["lines"]) - ports,
            d["position"],
            d["asset_id"],
        )
    )
    return dict(requested=count, matched=len(result), candidates=result[:count])
