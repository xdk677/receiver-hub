"""Offline XLSX export for the Windows manager, independent of Office installations."""

from datetime import date, datetime
import heapq
import unicodedata

COLUMNS = [
    ("name", "设备名称", 24),
    ("asset_id", "资产编号", 22),
    ("sn", "登记 SN", 26),
    ("lifecycle", "资产状态", 16),
    ("position", "机架位置", 20),
    ("customer", "当前客户", 22),
    ("project", "测试项目", 28),
    ("version", "固件版本", 24),
    ("contact", "设备负责人", 18),
    ("owner", "登记使用人", 18),
    ("model", "型号", 22),
    ("board", "板卡", 16),
    ("host", "转发电脑 IP", 20),
    ("channels", "通道来源 / TCP 端口 / 波特率", 44),
    ("purpose", "详细用途", 52),
    ("wiring", "接线和信号源", 40),
    ("limits", "使用限制", 36),
    ("note", "看板备注", 34),
    ("active", "启用监测", 16),
    ("mapping_issue", "映射异常", 21),
    ("detected_sn", "待核对 SN", 25),
    ("review", "项目待确认", 18),
    ("since", "状态生效时间", 24),
    ("reason", "状态说明", 30),
    ("last_change", "最近变更时间", 24),
    ("count", "累计履历数", 17),
]
LABELS = {k: title for k, title, _ in COLUMNS}
HISTORY = [
    ("变更时间", 24),
    ("设备名称", 23),
    ("资产编号", 22),
    ("当时 SN", 24),
    ("操作人", 18),
    ("操作类型", 26),
    ("变更字段", 23),
    ("变更前", 45),
    ("变更后", 45),
    ("变更后客户", 22),
    ("变更后项目", 26),
    ("变更后固件", 26),
    ("变更后状态", 19),
    ("变更后使用人", 19),
]


def select_records(devices, query):
    if (
        not isinstance(query, dict)
        or set(query) - {"id", "from", "to"}
        or not all(isinstance(v, str) for v in query.values())
    ):
        raise ValueError("导出选项无效")
    start, end = query.get("from", ""), query.get("to", "")
    for bound in (start, end):
        if bound:
            try:
                if date.fromisoformat(bound).isoformat() != bound:
                    raise ValueError
            except ValueError:
                raise ValueError("请填写有效日期") from None
    if start and end and start > end:
        raise ValueError("开始日期不能晚于结束日期")
    key = query.get("id")
    selected = [d for d in devices if "id" not in query or d["id"] == key]
    if not selected:
        raise ValueError("未找到设备，请刷新后重试")
    return selected, start, end


def text_value(value):
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return " → ".join(value)
    if isinstance(value, list):
        return "\n".join(f"{c['source']} / {c['port']} / {c.get('baud') or '网口'}" for c in value)
    return "" if value is None else str(value)


def timestamp(value):
    if not value:
        return ""
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return text_value(value)


def ledger(devices):
    for d in devices:
        logs = d["history"]
        values = dict(
            d,
            count=len(logs),
            last_change=timestamp(logs[-1]["time"] if logs else None),
            since=timestamp(d["since"]),
        )
        yield [
            values[k] if k in {"since", "last_change", "count"} else text_value(values.get(k))
            for k, _, _ in COLUMNS
        ]


def history(devices, start, end):
    # Each asset appends events chronologically. Merge reverse iterators, not copies of all rows.
    def stream(d):
        for e in reversed(d["history"]):
            when = e["time"]
            if start <= when[:10] and (not end or when[:10] <= end):
                yield when, d["asset_id"], e

    for when, asset, e in heapq.merge(
        *(stream(d) for d in devices), key=lambda item: item[0], reverse=True
    ):
        old, new = e["before"], e["after"]
        changed = [k for k in LABELS if old.get(k) != new.get(k)]

        def details(snapshot):
            return "\n".join(
                f"{LABELS[k]} · {text_value(snapshot.get(k)) or '（空）'}" for k in changed
            )

        yield [
            timestamp(when),
            new.get("name") or old.get("name"),
            asset,
            new.get("sn") or old.get("sn"),
            e["operator"],
            e["action"],
            "\n".join(LABELS[k] for k in changed) or "无字段变化",
            details(old),
            details(new),
            *(new.get(k, "") for k in ("customer", "project", "version", "lifecycle", "owner")),
        ]


def export(target, devices, query):
    # Import on demand so ordinary monitoring doesn't load the XLSX engine.
    import xlsxwriter

    records, start, end = select_records(devices, query)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    period = f"{start or '最早记录'} 至 {end or '最新记录'}" if start or end else "全部日期"
    with xlsxwriter.Workbook(
        target, {"constant_memory": True, "strings_to_formulas": False, "strings_to_urls": False}
    ) as book:

        def style(**extra):
            return book.add_format(
                dict(
                    font_name="Microsoft YaHei",
                    font_size=10,
                    font_color="#153449",
                    valign="vcenter",
                    **extra,
                )
            )

        title = book.add_format(
            dict(
                font_name="Microsoft YaHei",
                font_size=15,
                bold=True,
                font_color="white",
                bg_color="#153449",
                valign="vcenter",
                indent=1,
            )
        )
        sub = style(bg_color="#E1F2EF", indent=1)
        header = book.add_format(
            dict(
                font_name="Microsoft YaHei",
                font_size=10,
                bold=True,
                font_color="white",
                bg_color="#077566",
                valign="vcenter",
                indent=1,
            )
        )
        formats = [
            (
                style(bg_color=color, text_wrap=True),
                style(bg_color=color, num_format="yyyy-mm-dd hh:mm:ss"),
                style(bg_color=color, num_format="0"),
            )
            for color in ("#FFFFFF", "#EFF5F8")
        ]

        def sheet(name, columns, rows, description, accent):
            ws = book.add_worksheet(name)
            ws.hide_gridlines(2)
            ws.set_tab_color(accent)
            ws.freeze_panes(3, 2)
            ws.set_row(0, 32)
            ws.set_row(1, 24)
            ws.set_row(2, 26)
            ws.merge_range(0, 0, 0, 4, "ReceiverHub    /    " + name, title)
            ws.merge_range(1, 0, 1, 6, description, sub)
            for j, (label, width) in enumerate(columns):
                ws.set_column(j, j, width)
                ws.write_string(2, j, label, header)
            last = 2
            for i, values in enumerate(rows, 3):
                if i >= 1048576:
                    raise ValueError("超过 Excel 单表行数上限，请缩小日期范围或按设备导出")
                last = i
                fmt, dt, num = formats[i % 2]
                lines = 1
                for j, value in enumerate(values):
                    if isinstance(value, datetime):
                        ws.write_datetime(i, j, value, dt)
                    elif isinstance(value, int):
                        ws.write_number(i, j, value, num)
                    elif value is None or value == "":
                        ws.write_blank(i, j, None, fmt)
                    else:
                        value = str(value)
                        if ws.write_string(i, j, value, fmt) != 0:
                            raise ValueError("字段过长，请检查设备档案")
                        width = columns[j][1] - 2
                        if len(value) * 2 > width or "\n" in value:

                            def chars(s):
                                return sum(
                                    2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s
                                )

                            lines = max(
                                lines,
                                sum(
                                    max(1, (chars(s) + width - 1) // width)
                                    for s in value.split("\n")
                                ),
                            )
                ws.set_row(i, min(405, lines * 17 + 9))
            ws.autofilter(2, 0, max(last, 3), len(columns) - 1)

        sheet(
            "设备台账",
            [(label, width) for _, label, width in COLUMNS],
            ledger(records),
            f"导出时间  {now}     ·     {len(records)} 台     ·     每台设备一行，状态和累计履历数截至导出时",
            "#077566",
        )
        sheet(
            "变更履历",
            HISTORY,
            history(records, start, end),
            f"履历范围  {period}     ·     按管理电脑本地时间倒序排列     ·     每次操作一行",
            "#2B649B",
        )
    (("target_version", "目标固件", 24),)
    (("waitlist", "预约顺序", 28),)
