"""Drive the KhetSaathi web app on camera for the demo video.

    uv run --with playwright python demo/record.py <scene> [--base-url URL] [--pace 1.0] [--booking KS-id ...]

See demo/README.md for the scenes, prerequisites and the recording order.
"""
import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import lookup  # noqa: E402

from playwright.sync_api import TimeoutError as PWTimeout  # noqa: E402
from playwright.sync_api import expect, sync_playwright  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ASSETS = Path(__file__).parent / "assets"
PASSWORD = os.environ.get("DEMO_PASSWORD", "demo1234")

CURSOR_JS = """
(() => {
  if (window.__demoCursor) return; window.__demoCursor = true;
  const add = () => {
    const css = document.createElement('style');
    css.textContent = `#__dot{position:fixed;z-index:2147483647;width:22px;height:22px;margin:-11px 0 0 -11px;border-radius:50%;
     background:rgba(232,52,52,.85);border:2px solid #fff;box-shadow:0 0 6px rgba(0,0,0,.5);pointer-events:none;left:-50px;top:-50px}
     .__ripple{position:fixed;z-index:2147483646;width:14px;height:14px;margin:-7px 0 0 -7px;border-radius:50%;
     border:3px solid rgba(232,52,52,.9);pointer-events:none;animation:__rip .6s ease-out forwards}
     @keyframes __rip{to{transform:scale(5);opacity:0}}`;
    document.head.appendChild(css);
    const dot = document.createElement('div'); dot.id = '__dot'; document.documentElement.appendChild(dot);
    const move = e => { dot.style.left = e.clientX + 'px'; dot.style.top = e.clientY + 'px'; };
    document.addEventListener('mousemove', move, true);
    document.addEventListener('mousedown', e => {
      const r = document.createElement('div'); r.className = '__ripple';
      r.style.left = e.clientX + 'px'; r.style.top = e.clientY + 'px'; document.documentElement.appendChild(r);
      setTimeout(() => r.remove(), 700);
    }, true);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', add); else add();
})();
"""


class Fail(Exception):
    pass


class Demo:
    """Pacing, cursor and human-ish interaction helpers around one Playwright page."""

    def __init__(self, page, ctx, base, pace):
        self.page, self.ctx, self.base, self.pace = page, ctx, base.rstrip("/"), pace

    def pause(self, seconds=1.0):
        time.sleep(seconds * self.pace)

    hold = pause

    def url(self, path):
        return path if path.startswith("http") else self.base + path

    def goto(self, path):
        self.page.goto(self.url(path), wait_until="load")
        self.pause(0.6)

    def show(self, locator, block="center"):
        locator.first.evaluate("(e, b) => e.scrollIntoView({behavior: 'smooth', block: b})", block)
        self.pause(0.9)

    def scroll_to(self, target, hold=1.2, block="center"):
        loc = self.page.locator(target) if isinstance(target, str) else target
        loc.first.wait_for(state="attached", timeout=15000)
        self.show(loc, block)
        self.pause(hold)

    def scroll_by(self, pixels, steps=6, each=0.25):
        for _ in range(steps):
            self.page.mouse.wheel(0, pixels / steps)
            self.pause(each)

    def move_to(self, locator, steps=22):
        box = locator.first.bounding_box()
        if not box:
            return
        self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + min(box["height"] / 2, 24), steps=steps)
        self.pause(0.25)

    def click(self, locator, scroll=True):
        locator.first.wait_for(state="visible", timeout=15000)
        if scroll:
            self.show(locator)
        self.move_to(locator)
        self.page.mouse.down()
        self.pause(0.08)
        self.page.mouse.up()
        self.pause(0.5)

    def type(self, locator, text, delay=70):
        self.click(locator)
        self.page.keyboard.press("Control+a")
        self.page.keyboard.press("Backspace")
        self.page.keyboard.type(text, delay=delay * self.pace)
        self.pause(0.4)

    def select(self, locator, label=None, value=None):
        locator.first.wait_for(state="visible", timeout=15000)
        self.show(locator)
        self.move_to(locator)
        if value is not None:
            locator.first.select_option(value=value)
        else:
            locator.first.select_option(label=label)
        self.pause(0.8)

    def set_datetime(self, locator, value):
        """Typed fill: fires the change event, so the machine and operator lists reload."""
        self.click(locator)
        locator.first.fill(value)
        locator.first.dispatch_event("change")
        self.pause(0.8)

    def set_stale(self, locator, value):
        """Set a field without firing change, as if the form had been opened before the slot was known."""
        self.show(locator)
        self.move_to(locator)
        locator.first.evaluate("(e, v) => { e.value = v; }", value)
        self.pause(0.8)

    def wait_idle(self, timeout=10000):
        try:
            self.page.wait_for_load_state("networkidle", timeout=timeout)
        except PWTimeout:
            pass


def ks_id(value):
    m = re.search(r"(\d+)\s*$", str(value))
    if not m:
        raise Fail(f"Cannot read a booking id from {value!r}")
    return int(m.group(1))


def add_minutes(day, hhmm, minutes):
    t = datetime.strptime(f"{day} {hhmm}", "%Y-%m-%d %H:%M") + timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M")


class Data:
    """DEMO bookings from the seed (notes with a DEMO line). Never guesses."""

    def __init__(self, overrides):
        self.found = lookup.find()
        self.overrides = overrides
        if not self.found["count"] and not overrides:
            sys.exit("No bookings with a DEMO line in their notes were found. Run `manage.py seed_season` first "
                     "(or pass --booking KS-<id>). Not guessing.")

    def row(self, kind, index=0):
        rows = self.found["kinds"].get(kind) or []
        if self.overrides:
            wanted = self.overrides[min(index, len(self.overrides) - 1)]
            for r in rows:
                if r["id"] == wanted:
                    return r
            sys.exit(f"--booking KS-{wanted} is not a DEMO '{kind}' booking; the scene needs its machine/operator details.")
        if not rows:
            sys.exit(f"No DEMO booking of kind '{kind}' found (see demo/lookup.py). Pass --booking KS-<id> to choose one.")
        return rows[index]

    def busy(self, kind):
        row = self.found["busy"].get(kind)
        if not row:
            sys.exit(f"No busy DEMO job found for the '{kind}' scenario. Run demo/lookup.py to see what the seed made.")
        return row


def login(page, base, username):
    page.goto(base + "/login/", wait_until="domcontentloaded")
    page.fill("input[name=username]", username)
    page.fill("input[name=password]", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_load_state("load")
    if "/login/" in page.url:
        raise Fail(f"Login as {username} failed (check DEMO_PASSWORD).")


def start_page(args, role, mobile=False, start=None, geolocation=None, anonymous=False):
    """Return (playwright, browser, context, Demo). Logs in first; the first filmed page is `start`."""
    pw = sync_playwright().start()
    launch = {"headless": args.headless}
    if not args.headless:
        launch["args"] = ["--window-position=0,0"] + ([] if mobile else ["--window-size=1920,1080"])
    browser = pw.chromium.launch(**launch)
    opts = {}
    if mobile:
        opts.update(pw.devices["Pixel 7"])
    elif args.headless:
        opts["viewport"] = {"width": 1920, "height": 1080}
    else:
        opts["no_viewport"] = True
    opts.update({"locale": "en-IN", "timezone_id": "Asia/Kolkata"})
    if geolocation:
        opts["geolocation"] = geolocation
        opts["permissions"] = ["geolocation"]
    ctx = browser.new_context(**opts)
    ctx.add_init_script(CURSOR_JS)
    ctx.set_default_timeout(20000)
    page = ctx.new_page()
    demo = Demo(page, ctx, args.base_url, args.pace)
    if not anonymous:
        login(page, demo.base, role)
    if start:
        page.goto(demo.url(start), wait_until="load")
    if not args.headless and not args.no_prompt:
        input(f"Ready ({role}). Start OBS, then press Enter to begin... ")
    return pw, browser, ctx, demo


class scene_session:
    """Context manager so browsers are always closed."""

    def __init__(self, *a, **k):
        self.a, self.k = a, k

    def __enter__(self):
        self.pw, self.browser, self.ctx, self.d = start_page(*self.a, **self.k)
        return self.ctx, self.d

    def __exit__(self, *exc):
        self.browser.close()
        self.pw.stop()


# ---------------------------------------------------------------------------------------------- simple scenes

def scene_attention(args, data):
    with scene_session(args, "office", start="/") as (ctx, d):
        d.hold(1.5)
        d.scroll_to("#attention-title", 1.5, block="start")
        items = d.page.locator("section[aria-labelledby=attention-title] li, section[aria-labelledby=attention-title] tr")
        if items.count() == 0:
            raise Fail("Needs attention is empty.")
        for i in range(min(items.count(), 8)):
            d.scroll_to(items.nth(i), 1.4)
        d.scroll_to("#machines-title", 1.6)


def scene_business(args, data):
    with scene_session(args, "owner", start="/business/?period=today") as (ctx, d):
        d.hold(1.8)
        for label in ("This week", "This season", "Today"):
            link = d.page.locator("a").filter(has_text=re.compile(rf"^\s*{label}\s*$")).first
            if link.count() == 0:
                link = d.page.locator("a").filter(has_text=re.compile(r"^\s*Season\s*$")).first
            d.click(link)
            d.page.wait_for_load_state("load")
            d.hold(1.4)
        for tab in ("Machines", "Dues", "Operator pay", "Loans"):
            d.click(d.page.locator("nav.tabs a").filter(has_text=re.compile(tab)).first)
            d.page.wait_for_load_state("load")
            d.hold(1.2)
            d.scroll_by(500, 5)
            d.hold(1.4)
            d.page.evaluate("window.scrollTo({top: 0, behavior: 'smooth'})")
            d.pause(0.9)


def scene_queue(args, data):
    with scene_session(args, None, mobile=True, start="/queue/", anonymous=True) as (ctx, d):
        d.hold(1.8)
        d.scroll_by(900, 9, 0.3)
        d.hold(1.2)
        d.scroll_to(d.page.locator(".leaflet-container").first, 2.0)
        d.scroll_by(-500, 5, 0.3)
        d.hold(1.2)


def scene_waiting_rain(args, data):
    with scene_session(args, "office", start="/bookings/") as (ctx, d):
        d.hold(1.5)
        box = d.page.get_by_label("Waiting for rain")
        d.click(box)
        d.wait_idle()
        if not box.is_checked():
            box.check()
        d.wait_idle()
        d.pause(1.0)
        d.scroll_to("#results", 2.0, block="start")
        d.scroll_by(600, 6, 0.3)
        d.hold(1.4)


# ---------------------------------------------------------------------------------------------- refusals

def assign_form(d):
    p = d.page
    return {"start": p.locator("#id_start"), "end": p.locator("#id_end"), "machine": p.locator("#id_machine"),
            "operator": p.locator("#id_operator"), "travel": p.locator("#id_travel_minutes")}


def option_with(select, text):
    for option in select.locator("option").all():
        label = option.inner_text()
        if label.startswith(text):
            return label
    return None


def first_option(select, avoid=()):
    labels = [o.inner_text() for o in select.locator("option").all() if o.get_attribute("value")]
    return next(label for label in labels if not any(label.startswith(a) for a in avoid))


def submit_assign(d):
    d.click(d.page.get_by_role("button", name="Save assignment"))
    d.page.wait_for_load_state("load")
    d.pause(0.8)


def hold_on_error(d, seconds=3.0):
    err = d.page.locator(".form-errors").first
    err.wait_for(state="visible", timeout=10000)
    d.scroll_to(err, seconds)
    return err.inner_text().replace("\n", " | ")


def open_assign(d, booking_id):
    d.goto(f"/bookings/{booking_id}/")
    d.hold(1.2)
    d.scroll_to("#assign-h", 0.8, block="start")
    return assign_form(d)


def scene_refusals(args, data):
    day = data.found["tomorrow"]
    double, busy_double = data.row("double", 0), data.busy("double")
    operator_b, busy_op = data.row("operator", 0), data.busy("operator")
    travel = data.row("travel", 0)
    ids = args.booking_ids
    busy_names = (busy_double["assignment"]["operator"], busy_op["assignment"]["operator"])
    with scene_session(args, "office", start="/bookings/") as (ctx, d):
        # 1. busy machine. First the honest UI: once the slot is typed, the busy machine drops out of the list.
        machine = busy_double["assignment"]["machine"]
        bid = ids[0] if ids else double["id"]
        f = open_assign(d, bid)
        d.set_datetime(f["start"], f"{day}T10:00")
        d.wait_idle(); d.pause(1.0)
        listed = option_with(f["machine"], machine)
        d.scroll_to(f["machine"], 1.8)
        print(f"[refusals] with the slot typed, {machine} is {'still listed' if listed else 'missing from the machine list'}")
        # Then the server-side check, via a form opened before the slot was known (stale list), slot set last.
        f = open_assign(d, bid)
        d.select(f["machine"], label=option_with(f["machine"], machine))
        d.select(f["operator"], label=first_option(f["operator"], avoid=busy_names))
        d.set_stale(f["start"], f"{day}T10:00")
        submit_assign(d)
        print("[refusals] machine:", hold_on_error(d))

        # 2. busy operator
        oid = ids[1] if len(ids) > 1 else operator_b["id"]
        f = open_assign(d, oid)
        d.select(f["machine"], label=option_with(f["machine"], operator_b["spare_machine"]))
        d.select(f["operator"], label=option_with(f["operator"], busy_op["assignment"]["operator"]))
        d.set_stale(f["start"], f"{day}T10:00")
        submit_assign(d)
        print("[refusals] operator:", hold_on_error(d))

        # 3. travel: 13:00 refused, then 13:00 + travel accepted
        tid = ids[2] if len(ids) > 2 else travel["id"]
        minutes = travel.get("travel_minutes", 30)
        f = open_assign(d, tid)
        d.select(f["machine"], label=option_with(f["machine"], busy_double["assignment"]["machine"]))
        d.select(f["operator"], label=first_option(f["operator"], avoid=busy_names))
        d.set_stale(f["start"], f"{day}T13:00")
        submit_assign(d)
        print("[refusals] travel:", hold_on_error(d))
        d.scroll_to("#assign-h", 0.5, block="start")
        f = assign_form(d)
        d.set_stale(f["start"], add_minutes(day, "13:00", minutes))
        if not f["machine"].input_value():  # the refused form comes back without its selections
            d.select(f["machine"], label=option_with(f["machine"], busy_double["assignment"]["machine"]))
        if not f["operator"].input_value():
            d.select(f["operator"], label=first_option(f["operator"], avoid=busy_names))
        d.set_stale(f["end"], "")
        d.type(f["travel"], str(minutes))
        print("[refusals] retry form:", f["start"].input_value(), f["end"].input_value(), f["travel"].input_value(), f["machine"].input_value())
        submit_assign(d)
        if d.page.locator(".form-errors").count():
            raise Fail("travel-adjusted slot was refused: " + d.page.locator(".form-errors").inner_text().replace("\n", " | "))
        d.page.locator("#plan-h").wait_for(state="visible", timeout=10000)
        d.scroll_to("#plan-h", 2.4)
        print(f"[refusals] travel accepted at 13:00+{minutes} min")


def scene_assign_live(args, data):
    if not args.booking_ids:
        sys.exit("assign-live needs --booking KS-<id> (an open booking to assign).")
    op = data.found["operator"]
    if not op:
        sys.exit("No operator is linked to the 'operator' login.")
    with scene_session(args, "office", start=f"/bookings/{args.booking_ids[0]}/") as (ctx, d):
        d.hold(1.4)
        d.scroll_to("#assign-h", 1.0, block="start")
        d.click(d.page.get_by_role("link", name="Suggest best slot"))
        d.page.wait_for_load_state("load")
        d.pause(1.2)
        d.scroll_to("#assign-h", 1.6, block="start")
        f = assign_form(d)
        label = option_with(f["operator"], op["name"])
        if label is None:
            raise Fail(f"{op['name']} is not free at the suggested slot; pick another booking.")
        d.select(f["operator"], label=label)
        d.hold(1.0)
        submit_assign(d)
        d.page.locator("#plan-h").wait_for(state="visible", timeout=10000)
        d.scroll_to("#plan-h", 2.4)


# ---------------------------------------------------------------------------------------------- operator portal

def job_card(d, farmer):
    return d.page.locator("article.op-job", has_text=farmer).first


def sheet_closed(d, timeout=15000):
    d.page.wait_for_function("() => !document.querySelector('#op-sheet[open]')", timeout=timeout)


def geo(row):
    return {"latitude": row["lat"] or 22.7, "longitude": row["lng"] or 75.8, "accuracy": 10}


def scene_operator_start(args, data):
    row = data.row("portal")
    with scene_session(args, "operator", mobile=True, start="/operator/", geolocation=geo(row)) as (ctx, d):
        d.page.locator("article.op-job").first.wait_for(timeout=15000)
        d.hold(1.6)
        card = job_card(d, row["farmer"])
        d.scroll_to(card, 1.4)
        d.click(card.get_by_role("button", name=re.compile("Start", re.I)))
        d.page.locator("#op-sheet[open]").wait_for(timeout=8000)
        d.hold(0.8)
        photo = d.page.locator("#op-sheet input[name=photo]")
        d.move_to(photo)
        photo.set_input_files(str(ASSETS / "meter-start.jpg"))
        d.pause(1.0)
        try:  # wait for the OCR attempt to finish
            d.page.wait_for_function("() => { const t = document.querySelector('#ocr').textContent; return t && !/…|busy|reading\\.\\.\\./i.test(t); }", timeout=20000)
        except PWTimeout:
            pass
        d.hold(1.4)
        reading = d.page.locator("#op-sheet input[name=reading]")
        if reading.input_value().strip() != "1234.5":
            d.type(reading, "1234.5")  # OCR unavailable or misread: type what the meter photo shows
        d.hold(1.2)
        d.click(d.page.locator("#op-sheet button[type=submit]"))
        sheet_closed(d)
        d.pause(1.0)
        d.scroll_to(job_card(d, row["farmer"]), 2.4)


def field_walk(lat, lng, acres=1.5, step=8.0):
    """Points around a square of `acres`, one every `step` metres, as (lat, lng)."""
    side = math.sqrt(acres * 4046.8564224)
    dlat = lambda m: m / 111320.0
    dlng = lambda m: m / (111320.0 * math.cos(math.radians(lat)))
    corners = [(0, 0), (side, 0), (side, side), (0, side), (0, 0)]
    pts = []
    for (x1, y1), (x2, y2) in zip(corners, corners[1:]):
        n = max(1, round(math.hypot(x2 - x1, y2 - y1) / step))
        for i in range(n):
            pts.append((lat + dlat(y1 + (y2 - y1) * i / n), lng + dlng(x1 + (x2 - x1) * i / n)))
    return pts


def complete_job_sheet(d, ctx, row, end_reading, walk, offline):
    lat, lng = geo(row)["latitude"], geo(row)["longitude"]
    card = job_card(d, row["farmer"])
    d.scroll_to(card, 1.2)
    d.click(card.get_by_role("button", name=re.compile("Complete", re.I)))
    d.page.locator("#op-sheet[open]").wait_for(timeout=8000)
    d.hold(0.8)
    if offline:
        ctx.set_offline(True)
        d.pause(0.8)
    end_photo = d.page.locator("#op-sheet input[name=end_photo]")
    d.move_to(end_photo)
    end_photo.set_input_files(str(ASSETS / "meter-end.jpg"))
    d.pause(2.0 if not offline else 1.0)
    end = d.page.locator("#op-sheet input[name=end_reading]")
    if end.input_value().strip() != end_reading:
        d.type(end, end_reading)
    field_photo = d.page.locator("#op-sheet input[name=field_photo]")
    d.move_to(field_photo)
    field_photo.set_input_files(str(ASSETS / "field.jpg"))
    d.pause(1.0)
    if walk:
        d.click(d.page.locator("#op-sheet [data-walk=toggle]"))
        d.click(d.page.locator("#op-sheet [data-walk=run]"))
        points = field_walk(lat, lng)
        print(f"[complete] walking {len(points)} GPS points around ~1.5 acres")
        for la, lo in points:
            ctx.set_geolocation({"latitude": la, "longitude": lo, "accuracy": 8})
            d.pause(0.32)
        d.hold(1.0)
        d.click(d.page.locator("#op-sheet [data-walk=run]"))  # Stop fills the acres box
        d.hold(1.4)
        print("[complete] acres box:", d.page.locator("#op-sheet input[name=acres]").input_value())
    acres = d.page.locator("#op-sheet input[name=acres]")
    if not acres.input_value().strip():
        d.type(acres, "1.5")
    d.scroll_to(acres, 1.4)
    d.click(d.page.locator("#op-sheet button[type=submit]"))


def scene_operator_complete(args, data):
    row = data.row("signature")
    with scene_session(args, "operator", mobile=True, start="/operator/", geolocation=geo(row)) as (ctx, d):
        d.page.locator("article.op-job").first.wait_for(timeout=15000)
        d.hold(1.4)
        complete_job_sheet(d, ctx, row, "1213.5", walk=True, offline=True)
        d.hold(1.4)
        later = d.page.locator("#op-sheet button[data-close]")  # farmer screen: "later", left for the signature scene
        if later.count():
            d.click(later.first)
        d.pause(1.0)
        d.scroll_to(d.page.locator(".op-pending").first, 2.2)
        d.scroll_to("#op-banner", 1.6, block="start")
        ctx.set_offline(False)
        d.page.evaluate("window.dispatchEvent(new Event('online'))")
        d.pause(1.0)
        try:
            d.page.wait_for_function("() => !document.querySelector('.op-pending')", timeout=25000)
        except PWTimeout:
            d.click(d.page.locator("#op-sync"))
            d.page.wait_for_function("() => !document.querySelector('.op-pending')", timeout=30000)
        d.scroll_to(job_card(d, row["farmer"]), 2.6)


def draw_signature(d, canvas):
    box = canvas.bounding_box()
    x0, y0, w, h = box["x"], box["y"], box["width"], box["height"]
    d.page.mouse.move(x0 + w * 0.12, y0 + h * 0.65, steps=15)
    d.page.mouse.down()
    for i in range(61):
        t = i / 60
        d.page.mouse.move(x0 + w * (0.12 + 0.76 * t), y0 + h * (0.55 + 0.22 * math.sin(t * 9 * math.pi) * (1 - 0.5 * t) - 0.10 * t), steps=2)
        d.pause(0.02)
    d.page.mouse.move(x0 + w * 0.2, y0 + h * 0.85, steps=8)
    d.page.mouse.move(x0 + w * 0.85, y0 + h * 0.82, steps=14)
    d.page.mouse.up()
    d.pause(0.8)


def scene_signature(args, data):
    row = data.row("signature")
    with scene_session(args, "operator", mobile=True, start="/operator/", geolocation=geo(row)) as (ctx, d):
        d.page.locator("article.op-job").first.wait_for(timeout=15000)
        d.hold(1.2)
        card = job_card(d, row["farmer"])
        if card.get_by_role("button", name=re.compile("Complete", re.I)).count():
            complete_job_sheet(d, ctx, row, "1213.5", walk=False, offline=False)
            d.pause(1.5)
        else:
            d.click(d.page.get_by_role("tab", name=re.compile("Completed", re.I)))
            d.pause(1.0)
            d.click(job_card(d, row["farmer"]).get_by_role("button", name=re.compile("farmer|confirm|sign", re.I)))
        d.page.locator("#op-sheet [data-decide=yes]").wait_for(timeout=10000)
        d.hold(2.0)
        d.click(d.page.locator("#op-sheet [data-decide=yes]"))
        canvas = d.page.locator("#op-sheet canvas.op-sign")
        canvas.wait_for()
        d.hold(0.8)
        draw_signature(d, canvas)
        d.hold(1.2)
        d.click(d.page.locator("#op-sheet [data-sign=submit]"))
        sheet_closed(d)
        d.pause(1.5)
        d.click(d.page.get_by_role("tab", name=re.compile("Completed", re.I)))
        d.pause(1.0)
        d.scroll_to(job_card(d, row["farmer"]), 2.6)


def scene_breakdown(args, data):
    row = data.row("breakdown")
    machine, machine_id = row["assignment"]["machine"], row["assignment"]["machine_id"]
    with scene_session(args, "operator", mobile=True, start="/operator/") as (ctx, d):
        d.page.locator("article.op-job, .op-empty").first.wait_for(timeout=15000)
        d.hold(1.4)
        d.click(d.page.locator("#op-breakdown"))
        d.page.locator("#op-sheet[open]").wait_for()
        d.hold(0.8)
        sel = d.page.locator("#op-sheet select[name=machine_id]")
        label = next((o.inner_text() for o in sel.locator("option").all() if o.inner_text().strip() == machine), None)
        if not label:
            raise Fail(f"{machine} is not in the operator portal's machine list.")
        d.select(sel, label=label)
        d.type(d.page.locator("#op-sheet textarea[name=description]"), "Hydraulic pipe burst, engine overheating", delay=55)
        d.hold(1.0)
        d.click(d.page.locator("#op-sheet button[type=submit]"))
        sheet_closed(d)
        d.hold(2.0)
    with scene_session(args, "office", start=f"/machines/{machine_id}/") as (ctx, d):
        d.hold(1.6)
        d.scroll_to("#breakdowns", 1.6)
        d.page.evaluate("window.scrollTo({top: 0, behavior: 'smooth'})"); d.pause(0.8)
        d.click(d.page.get_by_role("link", name=re.compile("Re-plan affected bookings")))
        d.page.wait_for_load_state("load")
        d.hold(2.4)
        boxes = d.page.locator("input[name=apply]")
        for i in range(boxes.count()):
            if not boxes.nth(i).is_checked():
                d.click(boxes.nth(i))
        d.scroll_to(boxes.first, 1.6)
        d.click(d.page.get_by_role("button", name="Confirm re-plan"))
        d.page.wait_for_load_state("load")
        d.hold(2.6)


# ---------------------------------------------------------------------------------------------- remaining scenes (unverified unless README says so)

def scene_missed_call(args, data):
    proc = subprocess.run([sys.executable, "manage.py", "simulate_missed_call", args.phone], cwd=ROOT, capture_output=True, text=True)
    print(proc.stdout.strip() or proc.stderr.strip())
    if proc.returncode:
        raise Fail("simulate_missed_call failed")
    with scene_session(args, "office", start="/") as (ctx, d):
        d.hold(1.2)
        d.scroll_to("#missed-title", 1.6, block="start")
        section = d.page.locator("section[aria-labelledby=missed-title]")
        row = section.locator("li, tr").filter(has_text=re.sub(r"^\+?91", "", args.phone)).first
        d.click((row if row.count() else section).get_by_role("link", name="Start booking").first)
        d.page.wait_for_load_state("load")
        d.hold(1.2)
        if "/farmers/" in d.page.url:
            d.type(d.page.locator("#id_name"), "Ramesh Patidar")
            village = d.page.locator("#id_village")
            d.select(village, label=village.locator("option").nth(1).inner_text())
            d.click(d.page.get_by_role("button", name=re.compile("Save", re.I)).first)
            d.page.wait_for_load_state("load")
            d.hold(1.2)
        if "/bookings/new" in d.page.url:
            mt = d.page.locator("#id_machine_type")
            if not mt.input_value():
                d.select(mt, label=mt.locator("option").nth(1).inner_text())
            area = d.page.locator("#id_area_value")
            if not area.input_value():
                d.type(area, "4")
            d.hold(1.0)
            d.click(d.page.get_by_role("button", name=re.compile("Save", re.I)).first)
            d.page.wait_for_load_state("load")
        d.hold(2.0)
        d.goto("/")
        d.scroll_to("#missed-title", 2.0, block="start")


def scene_rain(args, data):
    rows = data.found["kinds"].get("rain") or []
    village = rows[0]["village"] if rows else args.village
    with scene_session(args, "office", start="/bookings/rain/") as (ctx, d):
        d.hold(1.6)
        d.click(d.page.get_by_role("button", name="Record rainfall"))
        dlg = d.page.locator("#rain-dialog")
        d.hold(0.8)
        vil = dlg.locator("#id_village")
        label = next((o.inner_text() for o in vil.locator("option").all() if o.inner_text().startswith(village)), None)
        if not label:
            raise Fail(f"Village {village} not in the rainfall form.")
        d.select(vil, label=label)
        d.type(dlg.locator("#id_mm"), str(args.mm))
        d.hold(1.0)
        d.click(dlg.get_by_role("button", name="Save reading"))
        d.page.wait_for_load_state("load")
        d.hold(2.0)
        d.goto("/bookings/")
        d.hold(1.4)
        d.goto("/queue/")
        d.scroll_to(d.page.locator(".leaflet-container").first, 2.4)


def scene_group(args, data):
    g = data.found.get("group")
    if not g:
        sys.exit("No DEMO booking group found.")
    with scene_session(args, "office", start="/bookings/groups/") as (ctx, d):
        d.hold(1.4)
        d.click(d.page.get_by_role("link", name=re.compile(re.escape(g["name"]))).first)
        d.page.wait_for_load_state("load")
        d.hold(1.8)
        d.scroll_by(600, 6, 0.3)
        d.scroll_to("#assign-all", 1.0, block="start")
        form = d.page.locator("#assign-all form")
        for sel in form.locator("select").all():
            options = [o for o in sel.locator("option").all() if o.get_attribute("value")]
            if not options:
                raise Fail("No option in the assign-all form.")
            d.select(sel, value=options[0].get_attribute("value"))
        d.hold(1.0)
        d.click(d.page.get_by_role("button", name="Assign all open bookings"))
        d.page.wait_for_load_state("load")
        d.hold(2.4)


def scene_tools(args, data):
    with scene_session(args, "office", start="/tools/") as (ctx, d):
        d.hold(1.6)
        row = d.page.locator("tr").filter(has_text=re.compile(args.tool, re.I)).filter(has_text="overdue").first
        d.scroll_to(row, 1.4)
        d.click(row.get_by_role("link", name="Return"))
        d.page.wait_for_load_state("load")
        d.hold(1.4)
        d.type(d.page.locator("#id_condition_in"), "Spray tank cracked, nozzle missing")
        d.type(d.page.locator("#id_damage_deduction"), "250")
        d.wait_idle(); d.pause(1.0)
        d.scroll_to("#return-preview", 3.0)
        d.click(d.page.get_by_role("button", name="Record return"))
        d.page.wait_for_load_state("load")
        d.hold(2.4)


def scene_owner_actions(args, data):
    with scene_session(args, "owner", start="/money/") as (ctx, d):
        d.hold(1.4)
        d.click(d.page.locator("tr", has_text=re.compile("overdue", re.I)).first.locator("a").first)
        d.page.wait_for_load_state("load")
        d.hold(1.4)
        d.click(d.page.get_by_role("button", name="Record payment"))
        dlg = d.page.locator("#payment-dialog")
        d.hold(0.8)
        d.type(dlg.locator("#id_amount"), "1000")
        d.select(dlg.locator("#id_method"), label="UPI")
        d.type(dlg.locator("#id_reference"), "UPI-DEMO-4821")
        d.click(dlg.get_by_role("button", name="Save payment"))
        d.page.wait_for_load_state("load")
        d.hold(2.4)
        d.goto("/money/")
        d.click(d.page.get_by_role("button", name=re.compile("Send due reminders now")))
        d.page.wait_for_load_state("load")
        d.hold(2.4)
        d.goto("/business/?period=season&tab=loans")
        d.scroll_to("h2:has-text('Subsidy claims')", 1.4, block="start")
        forms = d.page.locator("form[action*='claims']")
        if forms.count() == 0:
            raise Fail("No subsidy claim can be advanced.")
        d.click(forms.first.locator("button"))
        d.page.wait_for_load_state("load")
        d.hold(2.4)
        d.goto("/business/?period=season")
        with d.page.expect_download() as dl:
            d.click(d.page.get_by_role("link", name="Export CSV"))
        print("[owner-actions] downloaded", dl.value.suggested_filename)
        d.hold(2.0)


NEEDS_DATA = {"refusals", "assign-live", "operator-start", "operator-complete", "signature", "rain", "group", "breakdown"}

SCENES = {
    "attention": scene_attention, "business": scene_business, "queue": scene_queue, "waiting-rain": scene_waiting_rain,
    "refusals": scene_refusals, "assign-live": scene_assign_live, "operator-start": scene_operator_start,
    "operator-complete": scene_operator_complete, "signature": scene_signature, "missed-call": scene_missed_call,
    "rain": scene_rain, "group": scene_group, "tools": scene_tools, "breakdown": scene_breakdown,
    "owner-actions": scene_owner_actions,
}


def operator_info():
    code = ("import json;from core.models import Operator;o=Operator.objects.filter(user__username='operator').first();"
            "print('JSON:'+json.dumps(o and {'name':o.name,'id':o.pk}))")
    proc = subprocess.run([sys.executable, "manage.py", "shell", "-c", code], cwd=ROOT, capture_output=True, text=True)
    for line in proc.stdout.splitlines():
        if line.startswith("JSON:"):
            return json.loads(line[5:])
    return None


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("scene", choices=sorted(SCENES))
    p.add_argument("--base-url", default="http://127.0.0.1:8000")
    p.add_argument("--pace", type=float, default=1.0, help="multiplier for every pause (2 = twice as slow)")
    p.add_argument("--booking", nargs="*", default=[], metavar="KS-ID", help="override the DEMO bookings, in scene order")
    p.add_argument("--headless", action="store_true", help="for testing: no window")
    p.add_argument("--no-prompt", action="store_true", help="do not wait for Enter before the filmed part")
    p.add_argument("--phone", default="+919000000002", help="missed-call: the number that rings")
    p.add_argument("--mm", default="40", help="rain: mm to record")
    p.add_argument("--village", default="Barotha")
    p.add_argument("--tool", default="sprayer", help="tools: the overdue tool to return as damaged")
    args = p.parse_args()
    args.booking_ids = [ks_id(b) for b in args.booking]
    data = None
    if args.scene in NEEDS_DATA:
        data = Data(args.booking_ids)
        data.found["operator"] = operator_info()
    try:
        SCENES[args.scene](args, data)
    except Fail as e:
        sys.exit(f"[{args.scene}] FAILED: {e}")
    print(f"[{args.scene}] done")


if __name__ == "__main__":
    main()
