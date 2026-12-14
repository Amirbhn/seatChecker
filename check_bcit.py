#!/usr/bin/env python3
"""Watches the BCIT Electrical Apprentice (Harmonized) page for Level 3 openings.

Sends a push notification through ntfy.sh when:
  * a Level 3 intake shows seats available (anything other than FULL), or
  * a brand-new Level 3 intake is added to the schedule (even if it is FULL), or
  * the page can't be read/parsed several times in a row (so you know it broke).

Environment variables:
  NTFY_TOPIC     your private ntfy topic name (required to actually send)
  WATCH_LEVEL    level to watch, default "3"
  BCIT_HTML_FILE read HTML from a local file instead of the web (for testing)
  DRY_RUN        "1" = print notifications instead of sending, don't write state
"""
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser

URL = "https://www.bcit.ca/apprenticeship/students/training/electrical-apprentice-harmonized/"
LEVEL = os.environ.get("WATCH_LEVEL", "3")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
DRY = os.environ.get("DRY_RUN") == "1"
FAIL_ALERT_AFTER = 3  # consecutive failed checks before a "watcher is broken" alert


class PageParser(HTMLParser):
    """Collects headings and table rows in document order."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []  # ("h", text) or ("row", [cell, ...])
        self._htag = None
        self._hbuf = []
        self._row = None
        self._cell = None

    @staticmethod
    def _clean(parts):
        return re.sub(r"\s+", " ", "".join(parts)).strip()

    def handle_starttag(self, tag, attrs):
        if tag in ("h1", "h2", "h3", "h4"):
            self._htag, self._hbuf = tag, []
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br":
            if self._cell is not None:
                self._cell.append(" ")
            if self._htag:
                self._hbuf.append(" ")

    def handle_endtag(self, tag):
        if tag == self._htag:
            self.items.append(("h", self._clean(self._hbuf)))
            self._htag = None
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(self._clean(self._cell))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if any(self._row):
                self.items.append(("row", self._row))
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        if self._htag:
            self._hbuf.append(data)


def fetch_html():
    path = os.environ.get("BCIT_HTML_FILE")
    if path:
        with open(path, encoding="utf-8") as f:
            return f.read()
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                URL,
                headers={"User-Agent": "Mozilla/5.0 (personal BCIT seat watcher)"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"could not fetch page: {last_err}")


def parse_level(html, level):
    """Return {intake_id: {...}} for the requested level."""
    p = PageParser()
    p.feed(html)
    head_re = re.compile(rf"^Level\s*0?{re.escape(level)}\b", re.I)
    any_level_re = re.compile(r"^Level\s*0?\d", re.I)

    in_section = False
    found_heading = False
    intakes = {}
    for kind, val in p.items:
        if kind == "h":
            if head_re.match(val):
                in_section, found_heading = True, True
            elif in_section:
                break  # next heading ends the section
            continue
        if not in_section or not val:
            continue
        m = re.match(r"^(\d{2}-\d{4})\s*(.*)$", val[0])
        if not m:
            continue  # header row
        cells = val + [""] * 6
        intakes[m.group(1)] = {
            "status": m.group(2).strip() or "UNKNOWN",
            "dates": cells[1],
            "location": cells[2],
            "times": cells[3],
            "note": cells[5],
        }
    if not found_heading:
        raise RuntimeError(f"could not find a 'Level {level}' heading on the page")
    if not intakes:
        raise RuntimeError(f"found 'Level {level}' heading but no intake rows")
    return intakes


def is_available(status):
    return not re.search(r"\bfull\b|closed|cancel|wait", status, re.I)


def describe(iid, d):
    extra = f" ({d['note']})" if d["note"] else ""
    return f"{iid}: {d['status']}\n{d['dates']}\n{d['location']}, {d['times']}{extra}"


def notify(title, message, priority="default", tags=""):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    print(f"[notify:{priority}] {title}\n{message}\n")
    if DRY or not topic:
        if not topic and not DRY:
            print("NTFY_TOPIC not set - notification not sent", file=sys.stderr)
        return
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=message.encode("utf-8"),
        headers={
            "Title": title,
            "Priority": priority,
            "Tags": tags,
            "Click": URL,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    if DRY:
        return
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


def main():
    state = load_state()
    now = datetime.now(timezone.utc)
    state["last_checked"] = now.strftime("%Y-%m-%d")  # daily commit keeps the repo "active"

    try:
        intakes = parse_level(fetch_html(), LEVEL)
    except Exception as e:  # noqa: BLE001
        state["failures"] = state.get("failures", 0) + 1
        print(f"check failed ({state['failures']} in a row): {e}", file=sys.stderr)
        if state["failures"] == FAIL_ALERT_AFTER:
            notify(
                "BCIT watcher problem",
                f"The Level {LEVEL} check has failed {FAIL_ALERT_AFTER} times in a row: {e}\n"
                "The page layout may have changed. Check it by hand.",
                priority="high",
                tags="warning",
            )
        save_state(state)
        return 0

    state["failures"] = 0
    previous = state.get("intakes", {})
    first_run = not state.get("initialized")

    alerts = []
    new_full = []
    for iid, d in intakes.items():
        old = previous.get(iid)
        if is_available(d["status"]) and (not old or old["status"] != d["status"]):
            alerts.append(describe(iid, d))
        elif not old and not first_run:
            new_full.append(describe(iid, d))

    if alerts:
        notify(
            f"BCIT Level {LEVEL} seat open!",
            "\n\n".join(alerts[:5]) + "\n\nTap to open the BCIT page.",
            priority="urgent",
            tags="rotating_light,electric_plug",
        )
    if new_full:
        notify(
            f"New BCIT Level {LEVEL} intake added",
            "\n\n".join(new_full[:5]) + "\n\nStill FULL, but new dates are posted.",
            priority="high",
            tags="calendar",
        )
    if first_run:
        open_n = sum(is_available(d["status"]) for d in intakes.values())
        notify(
            "BCIT watcher is running",
            f"Tracking {len(intakes)} Level {LEVEL} intakes; {open_n} currently open.\n"
            "You'll get an alert when a seat opens or a new intake is posted.",
            priority="low",
            tags="white_check_mark",
        )

    state["intakes"] = intakes
    state["initialized"] = True
    save_state(state)
    print(f"OK: {len(intakes)} Level {LEVEL} intakes, {sum(is_available(d['status']) for d in intakes.values())} open")
    return 0


if __name__ == "__main__":
    sys.exit(main())
