"""Export stored records selected by Super Admin, never browser totals."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


def resolved(row):
    res = row.get("resolution") or {}
    label = {"cancelled": "Cancelled", "delivered": "Delivered without code"}.get(res.get("outcome"), "")
    return [label, res.get("reason", ""), res.get("evidence", "")]


def workbook(rows):
    wb = Workbook()
    wb.remove(wb.active)
    common = ["Vessel", "IMO", "Call", "Port", "Agency"]

    def append(sheet, values):
        sheet.append(values)
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"

    def page(name, labels):
        sheet = wb.create_sheet(name)
        append(sheet, common + labels)
        sheet.freeze_panes = "F2"
        for cell in sheet[1]:
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = PatternFill("solid", fgColor="104268")
        return sheet

    summary = page("Vessels", ["Orders", "Crew", "Items", "Delivered", "Awaiting delivery",
                                "Paid", "Unpaid", "USD", "INR equivalent", "Cancelled"])
    detail = page("Orders", ["Order", "Crew", "Time UTC", "Paid", "Delivered", "Currency", "Total",
                              "INR per USD", "Request", "Requirements", "Instructions",
                              "Resolved by Super Admin", "Reason", "Evidence"])
    lines = page("Items", ["Order", "Crew", "SKU", "Item", "Pack or variant", "Quantity",
                           "Currency", "Unit price", "Total"])
    procurement = page("Procurement", ["SKU", "Item", "Pack or variant", "Quantity", "Orders"])
    groups = defaultdict(list)
    for row in rows:
        groups[row["voyage"]["call"]].append(row)
    for group in groups.values():
        call = group[0]["voyage"]
        prefix = [call.get(k) for k in ("vessel", "imo", "call", "port", "agency")]
        counts = defaultdict(int)
        sources = defaultdict(list)
        usd = inr = Decimal(0)
        for row in group:
            usd += Decimal(str(row["total"]))
            inr += (Decimal(str(row["total"])) * row["exchangeRate"]).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
            append(detail, prefix + [row["id"], row["customer"], row["createdAt"], row["paid"],
                                     row["delivered"], row["currency"], row["total"], row["exchangeRate"],
                                     row.get("requestId"), row.get("requirements"), row.get("instructions"),
                                     *resolved(row)])
            for item in row["items"]:
                key = (item.get("sku") or row.get("requestId"), item["name"], item.get("pack"))
                counts[key] += item["qty"]
                sources[key].append(row["id"])
                append(lines, prefix + [row["id"], row["customer"], *key, item["qty"], row["currency"],
                                        item.get("unitPrice", item["price"] / item["qty"]), item["price"]])
        delivered = sum(r["delivered"] for r in group)
        cancelled = sum((r.get("resolution") or {}).get("outcome") == "cancelled" for r in group)
        paid = sum(r["paid"] for r in group)
        # Totals still include cancelled orders: the stored amounts are kept, never refunded here.
        append(summary, prefix + [len(group), len({r["customerId"] for r in group}), sum(counts.values()),
                                  delivered, len(group)-delivered-cancelled, paid, len(group)-paid, usd, inr,
                                  cancelled])
        for key, count in counts.items():
            append(procurement, prefix + [*key, count, ", ".join(sources[key])])
    for sheet in wb:
        sheet.auto_filter.ref = sheet.dimensions
        for i, column in enumerate(sheet.columns, 1):
            sheet.column_dimensions[get_column_letter(i)].width = min(48, max(13, max(
                len(str(c.value or "")) for c in column) + 3))
    stream = BytesIO()
    wb.save(stream)
    return stream.getvalue()
