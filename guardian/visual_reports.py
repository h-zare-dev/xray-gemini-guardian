"""Small, in-memory PNG dashboards. No URLs, credentials or external rendering."""
from __future__ import annotations

from collections import Counter
from io import BytesIO
from math import isfinite
from PIL import Image, ImageDraw, ImageFont

from .quality import delay_grade, jitter_grade, metric_grade
from .reporting import bucket

BG = "#101827"
PANEL = "#1c293c"
TRACK = "#324158"
FG = "#f4f7fc"
MUTED = "#a9b9ce"
GREEN, AMBER, RED, GRAY = "#42d5a1", "#f7c66a", "#ff7885", "#9aa9bb"
COLORS = (GREEN, AMBER, RED)
PAGE_SIZE = 12


def font(size, bold=False):
    for name in (("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"),):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def number(value):
    return value if isinstance(value, (int, float)) and isfinite(value) else None


def clean(value, size=32):
    return " ".join(str(value or "").split())[:size]


def pages(rows):
    # Keep sources separate; every row is rendered exactly once.
    groups = {}
    for row in rows:
        groups.setdefault(row.get("source_key") or "legacy", []).append(row)
    result = []
    for group in groups.values():
        for offset in range(0, len(group), PAGE_SIZE):
            result.append((group[offset:offset+PAGE_SIZE], group))
    return result


def chart(rows, group, rid, mode, settings, page=1, total=1):
    quick = mode == "quick"
    cols = [("median_ms", "HTTPS ms", 245), ("jitter_ms", "Jitter ms", 420)]
    if not quick:
        cols += [("udp_loss_pct", "UDP loss %", 595), ("down_mbps", "Down Mbps", 770),
                 ("up_mbps", "Up Mbps", 945)]
    width = 1140 if not quick else 660
    height = 220 + len(rows)*70
    img = Image.new("RGB", (width,height), BG)
    draw = ImageDraw.Draw(img)
    title, head, normal, small = font(28,True),font(19,True),font(19),font(15)
    draw.text((24,18), f"NETWORK QUALITY  /  #{rid}", font=title, fill=FG)
    draw.text((24,60), clean(group[0].get("source_name"),38)+"  |  "+mode.upper(),font=head,fill=MUTED)
    counts = Counter(r["status"] for r in group if not r.get("reference"))
    draw.text((24,95), f"OK {counts['OK']}  |  PARTIAL {counts['PARTIAL']}  |  Other {sum(counts.values())-counts['OK']-counts['PARTIAL']}  |  Page {page}/{total}",font=small,fill=FG)
    draw.text((24,140),"PORT / EXIT",font=head,fill=MUTED)
    for field,label,x in cols:
        draw.text((x,140),label,font=head,fill=MUTED)
    scales = {field:max([number(r.get(field)) or 0 for r in group]+[1]) for field,_,_ in cols}
    def level(row, field):
        if field == "median_ms": return delay_grade(row,settings)
        if field == "jitter_ms": return jitter_grade(row,settings)
        if field == "udp_loss_pct":
            warn=settings["loss_warn_pct"]
            return metric_grade(row.get(field),warn,warn*.25)
        warn=settings["down_warn_mbps" if field=="down_mbps" else "up_warn_mbps"]
        return metric_grade(row.get(field),warn,warn*(4 if field=="down_mbps" else 5),lower=False)
    for i,row in enumerate(rows):
        y=174+i*70
        draw.rounded_rectangle((14,y,width-14,y+63),radius=10,fill=PANEL)
        country=clean(row.get("country"),3) or "--"
        label=f"{row['port']}  {country}"+(" DIRECT" if row.get("reference") else "")
        draw.text((24,y+6),label,font=head,fill=FG)
        status=row["status"]
        draw.text((24,y+32),clean(status,19),font=small,fill=GREEN if status=="OK" else AMBER if status=="PARTIAL" else GRAY)
        if str(row.get("source_key","")).startswith("s"):
            draw.text((145,y+32),clean(row.get("name"),10),font=small,fill=MUTED)
        for field,_,x in cols:
            value=number(row.get(field))
            grade=level(row,field) if value is not None else None
            color=GRAY if grade is None else COLORS[grade]
            draw.text((x,y+5),"N/A" if value is None else f"{value:.2f}",font=normal,fill=color)
            draw.rounded_rectangle((x,y+34,x+142,y+44),radius=5,fill=TRACK)
            if value is not None and value>0:
                fill=max(2,min(142,round(value/scales[field]*142)))
                draw.rounded_rectangle((x,y+34,x+fill,y+44),radius=5,fill=color)
    footer=height-28
    draw.text((24,footer),"Green: good   Amber: moderate   Red: threshold exceeded   Gray: unknown",font=small,fill=MUTED)
    buffer=BytesIO()
    img.save(buffer,format="PNG",optimize=True)
    return buffer.getvalue()


def quality_images(rows,rid,mode,settings):
    batches=pages(rows)
    for i,(subset,group) in enumerate(batches,1):
        yield chart(subset,group,rid,mode,settings,i,len(batches))


def gemini_images(rows,rid):
    batches=pages(rows)
    for page,(subset,group) in enumerate(batches,1):
        width=850
        height=196+len(subset)*48
        img=Image.new("RGB",(width,height),BG)
        d=ImageDraw.Draw(img)
        title,head,normal,small=font(28,True),font(19,True),font(19),font(15)
        d.text((24,18),f"GEMINI WEB AUDIT  /  #{rid}",font=title,fill=FG)
        d.text((24,58),clean(group[0].get("source_name") or "Legacy",42),font=head,fill=MUTED)
        counts=Counter(bucket(r["status"]) for r in group)
        d.text((24,92),f"WEB OK {counts['ok']}  |  Blocked {counts['blocked']}  |  Review {counts['review']}  |  Pending {counts['pending']}  |  {page}/{len(batches)}",font=small,fill=FG)
        for x,label in ((24,"PORT"),(165,"RESULT"),(690,"ATTEMPTS")):
            d.text((x,130),label,font=head,fill=MUTED)
        for i,row in enumerate(subset):
            y=158+i*48
            d.rounded_rectangle((14,y,width-14,y+43),radius=8,fill=PANEL)
            state=bucket(row["status"])
            color={"ok":GREEN,"blocked":RED,"review":AMBER,"pending":GRAY}[state]
            d.text((24,y+9),str(row["port"]),font=normal,fill=FG)
            d.text((165,y+9),clean(row["status"],35),font=normal,fill=color)
            d.text((690,y+9),str(row.get("attempts",0)),font=normal,fill=FG)
        d.text((24,height-25),"Review is not evidence of permanent IP failure.",font=small,fill=MUTED)
        buffer=BytesIO()
        img.save(buffer,format="PNG",optimize=True)
        yield buffer.getvalue()
