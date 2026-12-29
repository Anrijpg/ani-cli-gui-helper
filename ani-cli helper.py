#!/usr/bin/env python3
"""anigui: a desktop front-end for ani-cli (written against 5.2.4).

Search and stream links come from the functions inside your installed ani-cli,
so `ani-cli -U` updates the GUI's sources too. mpv is launched directly so the
GUI can remember where you stopped.
"""
import base64, json, os, queue, re, shutil, subprocess, sys, tempfile, threading, time
import urllib.request
import tkinter as tk
from pathlib import Path
from tkinter import ttk, messagebox

HOME = Path.home()
STATE = Path(os.getenv("XDG_DATA_HOME", HOME / ".local/share")) / "anigui/state.json"
HIST = Path(os.getenv("ANI_CLI_HIST_DIR") or
            Path(os.getenv("XDG_STATE_HOME", HOME / ".local/state")) / "ani-cli") / "ani-hsts"

THUMBS = Path(os.getenv("XDG_CACHE_HOME") or HOME / ".cache") / "anigui/thumbs"
THUMB_W, THUMB_H = 80, 45
BRANCH_GAP = 4  # break in the connector line between one branch and the next

LUA = r'''
local out = mp.get_opt("anigui-progress")
local pos, dur, reason = 0, 0, "playing"
-- ani-skip: jump over each opening/ending once, so you can still seek back to it
local skips = {}
for _, kind in ipairs({"op", "ed"}) do
  local a = tonumber(mp.get_opt("anigui-" .. kind .. "_start"))
  local b = tonumber(mp.get_opt("anigui-" .. kind .. "_end"))
  if a and b and b > a then skips[#skips + 1] = {a, b} end
end
mp.observe_property("time-pos", "number", function(_, v)
  if not v then return end
  pos = v
  for _, s in ipairs(skips) do
    if not s.done and v >= s[1] and v < s[2] - 1 then
      s.done = true
      mp.set_property_number("time-pos", s[2])
      mp.osd_message("Skipped")
    end
  end
end)
mp.observe_property("duration", "number", function(_, v) if v then dur = v end end)
local function save()
  if not out or dur <= 0 then return end
  local f = io.open(out, "w")
  if f then f:write(pos, " ", dur, " ", reason) f:close() end
end
mp.add_periodic_timer(3, save)
-- raise the window once the video loads, then restore the user's on-top setting
local raised = false
mp.register_event("file-loaded", function()
  if raised then return end
  raised = true
  local before = mp.get_property_native("ontop")
  mp.set_property_native("ontop", true)
  mp.add_timeout(1, function() mp.set_property_native("ontop", before) end)
end)
mp.register_event("end-file", function(e) reason = e.reason save() end)
'''


def ani(call, *args):
    """Run one of ani-cli's own shell functions and return its output lines."""
    path = os.getenv("ANI_CLI_PATH") or shutil.which("ani-cli")
    sh = shutil.which("sh")
    if not path or not sh:
        raise RuntimeError("Couldn't find ani-cli and sh. Install them or set ANI_CLI_PATH.")
    src = Path(path).read_text(encoding="utf-8")
    setup = re.findall(r"^(?:miruro_base|agent|curl_exe)=.*$", src, re.M)
    if "\n# MAIN\n" not in src or "miruro_media()" not in src:
        raise RuntimeError("This ani-cli version isn't compatible. anigui expects 5.2.x.")
    script = "\n".join([src.split("\n# MAIN\n")[0], *setup, call])
    r = subprocess.run([sh, "-s", "--", *args], input=script.encode(),
                       capture_output=True, timeout=180)
    out = r.stdout.decode(errors="replace")
    if r.returncode or not out.strip():
        err = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]|\r", "", r.stderr.decode(errors="replace"))
        raise RuntimeError((err.strip().splitlines() or ["Nothing found."])[-1])
    return out.splitlines()


def search(query):
    rows = [l.split("\t", 1) for l in ani('miruro_search "$1"', query) if "\t" in l]
    return [{"addr": a, "title": t} for a, t in rows]


def episodes(addr):
    return [l for l in ani('miruro_episodes "$1"', addr) if l]


def links(addr, ep, mode, quality):
    out = ani('anime_id=$1\nmiruro_media "$2" "$3" || die "No sources found for $3"\n'
              'select_quality "$4"\nprintf "@@%s\\n" "$video_link" "$refr" "$origin" '
              '"$hls" "$audio_link" "$sub_link"', addr, ep, mode, quality)
    vals = [l[2:] for l in out if l.startswith("@@")]
    return dict(zip(("video", "refr", "origin", "hls", "audio", "sub"), vals))


def install_launcher():
    """Add anigui, with its icon, to the desktop's application menu."""
    data = Path(os.getenv("XDG_DATA_HOME") or HOME / ".local/share")
    icon, entry = data / "anigui/icon.png", data / "applications/anigui.desktop"
    for path in (icon, entry):
        path.parent.mkdir(parents=True, exist_ok=True)
    icon.write_bytes(base64.b64decode(ICON))
    script = Path(__file__).resolve()
    entry.write_text("[Desktop Entry]\nType=Application\nName=ani-cli helper\n"
                     f'Exec="{sys.executable}" "{script}"\nIcon={icon}\n'
                     "Terminal=false\nCategories=AudioVideo;\nStartupWMClass=Anigui\n",
                     encoding="utf-8")
    print(f"Added {entry}")


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "anigui"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return response.read()


def thumb_urls(key):
    """Episode number -> still image URL, looked up on ani.zip by AniList id."""
    data = json.loads(fetch(f"https://api.ani.zip/mappings?anilist_id={key}"))
    return {n: e["image"] for n, e in (data.get("episodes") or {}).items() if e.get("image")}


def make_thumb(url, path):
    """Download an image and save it as a small PNG, which Tk can display."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw, tmp = path.with_suffix(".src"), path.with_suffix(".part.png")
    raw.write_bytes(fetch(url))
    try:
        try:
            from PIL import Image, ImageOps
            with Image.open(raw) as image:
                ImageOps.fit(image.convert("RGB"), (THUMB_W, THUMB_H)).save(tmp)
        except ImportError:
            size = f"{THUMB_W}:{THUMB_H}"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-vf",
                            f"scale={size}:force_original_aspect_ratio=increase,crop={size}",
                            "-frames:v", "1", str(tmp)], check=True, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tmp.replace(path)
    finally:
        raw.unlink()


def skip_times(key, ep):
    """Opening/ending times from the ani-skip tool, as {"op_start": "90.5", ...}."""
    tool = shutil.which("ani-skip")
    if not tool or not ep.isdigit():
        return {}
    info = json.loads(fetch(f"https://api.ani.zip/mappings?anilist_id={key}"))
    mal = (info.get("mappings") or {}).get("mal_id")  # exact id, no title guessing
    if not mal:
        return {}
    r = subprocess.run([tool, "-q", str(mal), "-e", ep], capture_output=True, timeout=30)
    return dict(re.findall(r"((?:op|ed)_(?:start|end))=([\d.]+)",
                           r.stdout.decode(errors="replace")))


def anilist(gql, variables):
    request = urllib.request.Request(
        "https://graphql.anilist.co",
        data=json.dumps({"query": gql, "variables": variables}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "anigui"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.load(response)["data"]["Page"]["media"]


# ---- spelling correction, against a cached list of well-known titles
TITLES = THUMBS.parent / "titles.json"
TITLE_PAGES = 30  # 50 shows a page, most popular first


def load_titles():
    try:
        return json.loads(TITLES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def download_titles(update):
    """Refresh the title list monthly, slowly enough to respect AniList's rate limit."""
    if TITLES.exists() and time.time() - TITLES.stat().st_mtime < 30 * 86400:
        return
    gql = ("query($p:Int){Page(page:$p,perPage:50){media(type:ANIME,isAdult:false,"
           "sort:POPULARITY_DESC){title{romaji english}}}}")
    old, new = load_titles(), []
    for page in range(1, TITLE_PAGES + 1):
        try:
            media = anilist(gql, {"p": page})
        except Exception:
            return  # try again next launch; what was saved is still used
        new += [t for m in media for t in (m["title"].get("english"), m["title"].get("romaji")) if t]
        merged = list(dict.fromkeys(new + old))
        update(merged)
        if page == TITLE_PAGES:
            TITLES.parent.mkdir(parents=True, exist_ok=True)
            TITLES.write_text(json.dumps(new), encoding="utf-8")
        elif not old:  # first run: keep partial progress, marked as out of date
            TITLES.parent.mkdir(parents=True, exist_ok=True)
            TITLES.write_text(json.dumps(merged), encoding="utf-8")
            os.utime(TITLES, (0, 0))
        time.sleep(2.5)


def words(text):
    return re.findall(r"[^\W_]+", text.casefold())


def edits(a, b):
    """Typos between two words: a missed, extra, wrong or swapped letter counts as one."""
    before, last = [], list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        row = [i]
        for j, y in enumerate(b, 1):
            cost = min(last[j] + 1, row[j - 1] + 1, last[j - 1] + (x != y))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                cost = min(cost, before[j - 2] + 1)
            row.append(cost)
        before, last = last, row
    return last[-1]


def closeness(typed, word):
    """0 to 1. A word that is still being typed is compared with the start of the word."""
    if word.startswith(typed):
        return 1.0
    if len(typed) < 3:
        return 0.0
    ends = {len(word), len(typed), len(typed) + 1}
    ends = [n for n in ends if abs(n - len(typed)) <= 2]
    return max((1 - edits(typed, word[:n]) / max(len(typed), n) for n in ends), default=0.0)


def fuzzy(query, titles, enough=0.7):
    """Return (titles that nearly match, best first; the query with its spelling fixed)."""
    typed, seen, found, best = words(query), {}, [], None
    if not typed:
        return [], query
    for order, title in enumerate(titles):
        own = words(title)
        picks = []
        for t in typed:
            for w in own:
                if (t, w) not in seen:
                    seen[t, w] = closeness(t, w)
            picks.append(max(((seen[t, w], w) for w in own), key=lambda x: x[0], default=(0, t)))
        if all(score >= enough for score, _ in picks):
            total = sum(score for score, _ in picks) / len(picks)
            found.append((-total, order, title))
            if best is None or total > best[0]:
                # keep what was typed where it is already the start of the right word
                best = (total, " ".join(t if w.startswith(t) else w
                                        for t, (_, w) in zip(typed, picks)))
    return [title for _, _, title in sorted(found)], best[1] if best else query


def smart_search(query, titles):
    """Search as typed; if that misses, try the corrected spelling."""
    fixed = fuzzy(query, titles)[1]
    error = None
    try:
        results = search(query)
    except RuntimeError as e:
        results, error = [], e
    wanted = words(query)
    hit = any(all(w in r["title"].casefold() for w in wanted) for r in results)
    if not hit and fixed != " ".join(wanted):
        try:
            better = search(fixed)
        except RuntimeError:
            better = []
        if better:
            return better, fixed
    if error:
        raise error
    return results, None


def suggestions(text):
    """Titles from AniList that match what has been typed so far."""
    gql = ("query($q:String){Page(perPage:8){media(search:$q,type:ANIME,isAdult:false,"
           "sort:SEARCH_MATCH){title{romaji english}}}}")
    media = anilist(gql, {"q": text})
    titles = []
    for m in media:
        english, romaji = m["title"].get("english"), m["title"].get("romaji")
        match = english and text.casefold() in english.casefold()
        titles.append(english if match else romaji or english)
    return [t for t in titles if t]


def clock(s):
    m, s = divmod(int(s), 60)
    return f"{m}:{s:02d}"


def hist_key(line):
    """The show id in an ani-cli history line, or None if it isn't an entry."""
    p = line.split("\t")
    if len(p) < 3:
        return None
    return (p[1][3:] if p[1].startswith("al:") else p[1]).split(":")[0]


SEASON = re.compile(r"\b(?:(?:the )?final season|season *(\d+)|(\d+)(?:st|nd|rd|th) season|"
                    r"part *\d+|cour *\d+)\b.*$", re.I)
SEQUEL = re.compile(r"(?<!No\.) +(II|III|IV|V|VI|VII|VIII|[2-9])$")
ROMAN = {"II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8}


def split_title(title):
    """Guess (show name, season number) from a search result's title."""
    name = re.sub(r"(?: *\((?:\d{4}|TV|\d+ *(?:episodes?|eps?))\))+ *$", "", title, flags=re.I)
    number, m = 1, SEASON.search(name)
    if m:
        number = int(m.group(1) or m.group(2) or (99 if "final" in m.group().lower() else 1))
        name = name[:m.start()]
    name = name.rstrip(" :-–,(")
    m = SEQUEL.search(name)
    if m:
        number = ROMAN.get(m.group(1)) or int(m.group(1))
        name = name[:m.start()]
    return name.rstrip(" :-–,") or title, number


def group_seasons(results):
    """Return [(show name, [results in season order])], keeping search order for shows."""
    def key(name):
        return re.sub(r"[\W_]+", "", name.casefold()) or name

    def prefix(name):  # "Show: Some Arc" -> "Show"
        return re.split(r": | [-–] ", name)[0]

    parts = [split_title(r["title"]) for r in results]
    names = [key(n) for n, _ in parts]
    prefixes = [key(prefix(n)) for n, _ in parts]
    groups = {}
    for r, (name, number), own, pre in zip(results, parts, names, prefixes):
        if own != pre and (pre in names or prefixes.count(pre) > 1):
            name, own, number = prefix(name), pre, 100  # arcs and spin-offs go last
        groups.setdefault(own, (name, []))[1].append((number, r))
    return [(name, [r for _, r in sorted(items, key=lambda x: x[0])])
            for name, items in groups.values()]


# the window and launcher icon, a 96x96 PNG
ICON = """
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
rkJggg==
"""


# imprinted mark for the bottom right corner
MARK = """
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
"""


class SmoothScroll:
    """Scroll a Treeview by pixels. Tk only moves it a whole row at a time, so the
    tree is a little taller than the frame clipping it and is nudged up by the rest."""
    STEP = 60  # pixels per notch of the mouse wheel

    def __init__(self, tree, clip, bar=None):
        self.tree, self.clip, self.bar = tree, clip, bar
        self.pos = self.target = 0.0
        self.count, self.row, self.height, self.timer = 0, 30, 0, None
        for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            tree.bind(event, self.wheel)
        for event in ("<<TreeviewOpen>>", "<<TreeviewClose>>"):
            tree.bind(event, lambda e: tree.after_idle(self.refresh), add="+")
        for event in ("<Up>", "<Down>", "<Left>", "<Right>"):
            tree.bind(event, lambda e: tree.after_idle(self.follow), add="+")
        tree.bind("<Prior>", lambda e: self.scroll(-clip.winfo_height()))
        tree.bind("<Next>", lambda e: self.scroll(clip.winfo_height()))
        clip.bind("<Configure>", lambda e: self.draw())

    def rows(self, parent=""):
        """Every row currently on show, top to bottom."""
        for item in self.tree.get_children(parent):
            yield item
            if self.tree.getboolean(self.tree.item(item, "open")):
                yield from self.rows(item)

    def refresh(self):
        """Call after rows are added, removed, opened or closed."""
        style = str(self.tree.cget("style")) or "Treeview"
        self.row = int(str(ttk.Style(self.tree).lookup(style, "rowheight") or 30))
        self.count = sum(1 for _ in self.rows())
        self.tree.update_idletasks()
        self.draw()

    def draw(self):
        view = self.clip.winfo_height()
        limit = max(0, self.count * self.row - view)
        self.pos = min(max(self.pos, 0), limit)
        self.target = min(max(self.target, 0), limit)
        height = view + 2 * self.row
        if height != self.height:
            self.height = height
            self.tree.place(x=0, y=0, relwidth=1, height=height)
            self.tree.update_idletasks()
        pos = round(self.pos)
        first = min(pos // self.row, max(0, self.count - height // self.row))
        self.tree.yview(first)
        self.tree.place_configure(y=first * self.row - pos)
        if self.bar:
            total = max(self.count * self.row, view, 1)
            self.bar.set(pos / total, (pos + view) / total)

    def scroll(self, pixels):
        self.target += pixels
        if self.timer is None:
            self.glide()
        return "break"

    def glide(self):
        self.draw()  # also keeps the target within range
        gap = self.target - self.pos
        if abs(gap) < 1:
            self.pos, self.timer = self.target, None
        else:
            self.pos += gap * 0.3
            self.timer = self.tree.after(12, self.glide)
        self.draw()

    def wheel(self, event):
        up = event.num == 4 or event.delta > 0
        return self.scroll(-self.STEP if up else self.STEP)

    def scrollbar(self, action, value, unit=""):
        view = self.clip.winfo_height()
        if action == "moveto":
            self.pos = self.target = float(value) * self.count * self.row
            self.draw()
        else:
            self.scroll(int(value) * (view if unit.startswith("page") else self.row))

    def top(self):
        self.pos = self.target = 0

    def see(self, item):
        parent = self.tree.parent(item)
        while parent:
            self.tree.item(parent, open=True)
            parent = self.tree.parent(parent)
        self.refresh()
        top = list(self.rows()).index(item) * self.row
        view = self.clip.winfo_height()
        self.pos = self.target = max(min(self.pos, top), top + self.row - view)
        self.draw()

    def follow(self):
        """Keep the keyboard's row on screen."""
        item = self.tree.focus()
        if item and self.tree.exists(item):
            self.see(item)


class Store:
    def __init__(self):
        self.data = {"settings": {}, "shows": {}}
        if STATE.exists():
            try:
                self.data = json.loads(STATE.read_text(encoding="utf-8"))
            except ValueError:
                STATE.replace(STATE.with_suffix(".bad"))  # keep it, start fresh
        self.import_history()

    def import_history(self):
        """Pick up anything watched from the terminal."""
        if not HIST.exists():
            return
        for line in HIST.read_text(encoding="utf-8", errors="replace").splitlines():
            p = line.split("\t")
            if len(p) < 3:
                continue
            ep, key, title = p[0], hist_key(line), p[2]
            old = self.data["shows"].get(key)
            try:
                newer = not old or float(ep) > float(old["ep"])
            except ValueError:
                newer = False
            if newer:
                self.data["shows"][key] = {**(old or {"watched": [], "updated": 0}),
                    "title": title, "ep": ep, "pos": 0, "dur": 0, "done": True}

    def save(self):
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
        tmp.replace(STATE)

    def sync_history(self, key, ep=None, title=""):
        """Keep `ani-cli -c` in step. With no ep, remove the show."""
        old = []
        if HIST.exists():
            old = HIST.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
        keep = [l for l in old if hist_key(l) != key]
        if ep:
            keep.append(f"{ep}\tal:{key}\t{title}")
        HIST.parent.mkdir(parents=True, exist_ok=True)
        # open() rather than write_text(): write_text has no newline= before Python 3.10
        with open(HIST, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as f:
            f.write("".join(l + "\n" for l in keep))


class App(tk.Tk):
    BG, PANEL, RAISED, HOVER = "#131318", "#0e0e12", "#202028", "#2c2c37"
    LINE, TEXT, MUTED = "#32323e", "#e4e4ea", "#9a9aa8"
    ACCENT, ACCENT2 = "#352c6e", "#8578cf"  # navy-purple and its lighter partner

    def __init__(self):
        super().__init__(className="anigui")  # lets the launcher match this window
        self.title("ani-cli helper")
        self.icon = tk.PhotoImage(data="".join(ICON.split()))
        self.iconphoto(True, self.icon)
        self.geometry("1180x640")
        self.configure(bg=self.BG)
        self.store, self.jobs = Store(), queue.Queue()
        self.results, self.show, self.eps, self.busy = [], None, [], False
        self.request, self.seasons, self.playing = 0, {}, None
        self.results, self.opened, self.view = [], set(), "results"
        self.loading, self.thumbs, self.skip_release = None, {}, False
        cfg = self.store.data["settings"]
        self.mode = tk.StringVar(value=cfg.get("mode", "sub"))
        self.quality = tk.StringVar(value=cfg.get("quality", "best"))
        self.autonext = tk.BooleanVar(value=cfg.get("autonext", True))
        self.fullscreen = tk.BooleanVar(value=cfg.get("fullscreen", False))
        self.window = tk.StringVar(value=cfg.get("window", "40%"))
        self.skip = tk.BooleanVar(value=cfg.get("skip", False))
        self.suggest_token, self.suggest_timer = 0, None
        self.titles = load_titles()
        threading.Thread(target=download_titles, daemon=True, args=(
            lambda t: self.jobs.put(lambda: setattr(self, "titles", t)),)).start()
        self.build()
        self.refresh()
        self.after(100, self.pump)

    def style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        # flat, square widgets: clam's bevels take the same colour as the border
        s.configure(".", background=self.BG, foreground=self.TEXT, fieldbackground=self.PANEL,
                    bordercolor=self.LINE, lightcolor=self.PANEL, darkcolor=self.PANEL,
                    troughcolor=self.BG, focuscolor=self.ACCENT2, insertcolor=self.ACCENT2,
                    selectbackground=self.ACCENT, selectforeground=self.TEXT)
        s.configure("TButton", background=self.RAISED, lightcolor=self.RAISED,
                    darkcolor=self.RAISED, padding=(14, 7), relief="flat")
        s.map("TButton", background=[("active", self.HOVER)],
              lightcolor=[("active", self.HOVER)], darkcolor=[("active", self.HOVER)])
        s.configure("Accent.TButton", background=self.ACCENT, lightcolor=self.ACCENT,
                    darkcolor=self.ACCENT, bordercolor=self.ACCENT2)
        s.map("Accent.TButton", background=[("active", self.ACCENT2)],
              lightcolor=[("active", self.ACCENT2)], darkcolor=[("active", self.ACCENT2)],
              foreground=[("active", self.PANEL)])
        s.configure("TEntry", padding=(8, 5))
        s.map("TEntry", bordercolor=[("focus", self.ACCENT2)])
        s.configure("TCombobox", padding=5, background=self.RAISED, arrowcolor=self.TEXT)
        s.map("TCombobox", fieldbackground=[("readonly", self.PANEL)],
              foreground=[("readonly", self.TEXT)])
        s.configure("TCheckbutton", indicatorbackground=self.PANEL,
                    indicatorforeground=self.ACCENT2)
        s.map("TCheckbutton", background=[("active", self.BG)])
        s.configure("Treeview", background=self.PANEL, fieldbackground=self.PANEL,
                    rowheight=30, borderwidth=0, indent=18)
        # leave out the border and focus ring that light up when a list is clicked
        s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        s.layout("Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
            ("Treeitem.indicator", {"side": "left", "sticky": ""}),
            ("Treeitem.image", {"side": "left", "sticky": ""}),
            ("Treeitem.text", {"side": "left", "sticky": ""})]})])
        s.configure("Results.Treeview", rowheight=30)
        s.configure("Eps.Treeview", rowheight=THUMB_H + 9)
        s.map("Treeview", background=[("selected", self.ACCENT)],
              foreground=[("selected", self.TEXT)])
        s.configure("Treeview.Heading", background=self.RAISED, foreground=self.ACCENT2,
                    lightcolor=self.RAISED, darkcolor=self.RAISED, relief="flat", padding=5)
        s.map("Treeview.Heading", background=[("active", self.HOVER)])
        s.configure("Vertical.TScrollbar", background=self.RAISED, lightcolor=self.RAISED,
                    darkcolor=self.RAISED, arrowcolor=self.MUTED)
        s.map("Vertical.TScrollbar", background=[("active", self.HOVER)])
        for option, value in (("background", self.PANEL), ("foreground", self.TEXT),
                              ("selectBackground", self.ACCENT), ("selectForeground", self.TEXT)):
            self.option_add(f"*TCombobox*Listbox.{option}", value)

    def build(self):
        self.style()

        bar = ttk.Frame(self, padding=10)
        bar.pack(fill="x")
        # entry and button share a frame and both fill it, so their heights always match
        searchbox = ttk.Frame(bar)
        searchbox.pack(side="left")
        self.query = ttk.Entry(searchbox, width=30, font="TkDefaultFont")
        self.query.pack(side="left", fill="y")
        self.query.bind("<Return>", self.submit)
        self.query.bind("<KeyRelease>", self.typed)
        self.query.bind("<Down>", lambda e: self.move_suggestion(1))
        self.query.bind("<Up>", lambda e: self.move_suggestion(-1))
        self.query.bind("<Escape>", lambda e: self.hide_suggestions())
        self.query.bind("<FocusOut>", lambda e: self.hide_suggestions())
        self.suggest = tk.Listbox(self, bg=self.RAISED, fg=self.TEXT, relief="flat",
                                  selectbackground=self.ACCENT, selectforeground=self.TEXT,
                                  highlightthickness=1, highlightbackground=self.ACCENT2,
                                  activestyle="none", exportselection=False)
        self.suggest.bind("<Button-1>", self.pick_suggestion)
        self.bind_all("<Button-1>", self.click_away, add="+")
        ttk.Button(searchbox, text="Search", command=self.do_search, style="Accent.TButton").pack(
            side="left", fill="y", padx=(6, 0))
        ttk.Checkbutton(bar, text="Autoplay next", variable=self.autonext).pack(side="right")
        ttk.Checkbutton(bar, text="Fullscreen", variable=self.fullscreen).pack(
            side="right", padx=(0, 10))
        ttk.Combobox(bar, textvariable=self.window, values=["30%", "40%", "50%", "60%", "75%"],
                     width=5, state="readonly").pack(side="right", padx=(4, 10))
        ttk.Label(bar, text="Window").pack(side="right")
        ttk.Checkbutton(bar, text="Skip intros", variable=self.skip).pack(
            side="right", padx=(0, 10))
        for var, values in ((self.quality, ["best", "1080", "720", "480", "360", "worst"]),
                            (self.mode, ["sub", "dub"])):
            ttk.Combobox(bar, textvariable=var, values=values, width=6,
                         state="readonly").pack(side="right", padx=6)

        self.status = tk.StringVar(value="Search for a show, or double-click one to continue.")
        ttk.Label(self, textvariable=self.status, padding=8).pack(side="bottom", fill="x")
        body = ttk.Frame(self, padding=(10, 0))
        body.pack(fill="both", expand=True)

        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, minsize=440)
        body.rowconfigure(1, weight=1)
        ttk.Label(body, text="Continue watching", font=("", 13, "bold")).grid(
            row=0, column=0, sticky="w")
        left = ttk.Frame(body)
        left.grid(row=1, column=0, sticky="nsew")
        header = ttk.Treeview(left, columns=("ep", "where"), height=0, selectmode="none",
                              takefocus=False)
        header.pack(fill="x")
        clip = ttk.Frame(left, height=1)
        clip.pack(fill="both", expand=True)
        self.cont = ttk.Treeview(clip, columns=("ep", "where"), show="tree",
                                 selectmode="browse", height=1)
        for col, name, width in (("#0", "Show", 220), ("ep", "Episode", 65), ("where", "Progress", 120)):
            header.heading(col, text=name)
            for tree in (header, self.cont):
                tree.column(col, width=width, stretch=col == "#0")

        def match_columns(event):  # follow a column being dragged wider
            for col in ("#0", "ep", "where"):
                self.cont.column(col, width=header.column(col, "width"))
        header.bind("<B1-Motion>", match_columns, add="+")
        header.bind("<ButtonRelease-1>", match_columns, add="+")
        self.cont_scroll = SmoothScroll(self.cont, clip)
        self.cont.bind("<ButtonRelease-1>", self.open_show)
        self.cont.bind("<Double-1>", lambda e: self.resume())
        row = ttk.Frame(body)
        row.grid(row=2, column=0, sticky="w", pady=6)
        ttk.Button(row, text="Resume", command=self.resume, style="Accent.TButton").pack(side="left")
        ttk.Button(row, text="Remove", command=self.remove).pack(side="left", padx=6)

        head = ttk.Frame(body)
        head.grid(row=0, column=1, sticky="ew", padx=(10, 0), pady=(0, 4))
        self.back = ttk.Button(head, text="Back", command=self.show_results)
        self.heading = ttk.Label(head, text="Results", font=("", 13, "bold"), width=1)
        self.heading.pack(side="left", fill="x", expand=True)
        # reserve the Back button's height so the lists don't move when it appears
        self.update_idletasks()
        body.rowconfigure(0, minsize=self.back.winfo_reqheight() + 4)
        self.branch, self.branch_end = self.branch_image(False), self.branch_image(True)
        self.blank = tk.PhotoImage(width=THUMB_W, height=THUMB_H)
        self.blank.put(self.RAISED, to=(0, 0, THUMB_W, THUMB_H))
        frame = ttk.Frame(body)
        frame.grid(row=1, column=1, sticky="nsew", padx=(10, 0))
        scroll = ttk.Scrollbar(frame, orient="vertical")
        scroll.pack(side="right", fill="y")
        clip = ttk.Frame(frame, height=1)
        clip.pack(side="left", fill="both", expand=True)
        self.menu = ttk.Treeview(clip, show="tree", selectmode="browse", height=1)
        self.menu_scroll = SmoothScroll(self.menu, clip, scroll)
        scroll.config(command=self.menu_scroll.scrollbar)
        self.hint = tk.Label(clip, text="search an anime", bg=self.PANEL, fg="#5c5c6a",
                             font=("", 11))
        self.hint.place(relx=0.5, rely=0.5, anchor="center")
        self.menu.tag_configure("folder", foreground=self.ACCENT2, font=("", 10, "bold"))
        self.menu.tag_configure("note", foreground=self.MUTED)
        self.menu.bind("<ButtonRelease-1>", self.click)
        self.menu.bind("<Double-Button-1>", self.double_click)
        self.menu.bind("<Return>", self.enter)
        self.menu.bind("<BackSpace>", lambda e: self.show_results())
        self.menu.configure(style="Results.Treeview")

        self.mark = tk.PhotoImage(data="".join(MARK.split()))
        tk.Label(self, image=self.mark, bg=self.BG, borderwidth=0).place(
            relx=1, rely=1, x=-12, y=-6, anchor="se")

    def branch_image(self, last):
        """A tree connector as tall as a row, with a short break above it."""
        image = tk.PhotoImage(width=30, height=30)
        # the unpainted pixels at the top separate this branch from the one above
        image.put(self.ACCENT2, to=(7, BRANCH_GAP, 9, 16 if last else 30))
        image.put(self.ACCENT2, to=(7, 14, 18, 16))
        return image

    # ---- background work: threads post callbacks to the UI thread
    def run(self, message, work, done, failed=None):
        self.status.set(message)

        def job():
            try:
                value = work()
                self.jobs.put(lambda: done(value))
            except Exception as e:
                if failed:
                    self.jobs.put(failed)
                self.jobs.put(lambda msg=str(e): self.fail(msg))
        threading.Thread(target=job, daemon=True).start()

    def pump(self):
        while not self.jobs.empty():
            self.jobs.get()()
        self.after(100, self.pump)

    def fail(self, msg):
        self.status.set(msg)
        messagebox.showerror("ani-cli helper", msg)

    # ---- browsing
    def refresh(self):
        selected = self.cont.selection()
        self.cont.delete(*self.cont.get_children())
        shows = sorted(self.store.data["shows"].items(), key=lambda kv: -kv[1]["updated"])
        for key, v in shows:
            where = "watched" if v["done"] else f"{clock(v['pos'])} / {clock(v['dur'])}"
            self.cont.insert("", "end", iid=key, text=v["title"], values=(v["ep"], where))
        self.cont.selection_set([k for k in selected if self.cont.exists(k)])
        self.cont_scroll.refresh()

    def typed(self, event):
        if event.keysym in ("Return", "Escape", "Up", "Down", "Tab"):
            return
        text = self.query.get().strip()
        if self.suggest_timer:
            self.after_cancel(self.suggest_timer)
            self.suggest_timer = None
        self.suggest_token += 1
        if len(text) < 2:
            self.suggest.place_forget()
            return
        token = self.suggest_token
        history = [split_title(v["title"])[0] for v in self.store.data["shows"].values()]
        titles = list(dict.fromkeys(history + self.titles))

        def show(found):
            if token == self.suggest_token:
                self.show_suggestions(found)

        def work():  # off the UI thread, so typing never stutters
            near, fixed = fuzzy(text, titles)
            mine = near[:5]
            self.jobs.put(lambda: show(mine))  # local matches first
            try:
                found = suggestions(text) or suggestions(fixed)
            except Exception:
                return  # offline or rate limited: the local matches still work
            self.jobs.put(lambda: show(mine + found))

        self.suggest_timer = self.after(  # wait for a pause in typing
            250, lambda: threading.Thread(target=work, daemon=True).start())

    def show_suggestions(self, titles):
        unique = list(dict.fromkeys(titles))[:8]
        if not unique or self.focus_get() != self.query:
            self.suggest.place_forget()
            return
        self.suggest.delete(0, "end")
        self.suggest.insert("end", *unique)
        self.suggest.config(height=len(unique))
        self.suggest.place(in_=self.query, x=0, rely=1.0, y=3, relwidth=1.3,
                           bordermode="outside")
        self.suggest.lift()

    def hide_suggestions(self):
        if self.suggest_timer:
            self.after_cancel(self.suggest_timer)
            self.suggest_timer = None
        self.suggest_token += 1
        self.suggest.place_forget()

    def click_away(self, event):
        if event.widget not in (self.query, self.suggest):
            self.hide_suggestions()

    def move_suggestion(self, step):
        size = self.suggest.size()
        if self.suggest.winfo_ismapped() and size:
            current = self.suggest.curselection()
            i = (current[0] + step) % size if current else (0 if step > 0 else size - 1)
            self.suggest.selection_clear(0, "end")
            self.suggest.selection_set(i)
        return "break"

    def use_suggestion(self, i):
        self.query.delete(0, "end")
        self.query.insert(0, self.suggest.get(i))
        self.do_search()

    def pick_suggestion(self, event):
        self.use_suggestion(self.suggest.nearest(event.y))
        return "break"

    def submit(self, event):
        if self.suggest.winfo_ismapped() and self.suggest.curselection():
            self.use_suggestion(self.suggest.curselection()[0])
        else:
            self.do_search()

    def do_search(self):
        self.hide_suggestions()
        q = self.query.get().strip()
        if not q:
            return
        self.request += 1  # anything still loading is now out of date
        token, self.loading = self.request, None

        def done(found):
            if token != self.request:
                return
            res, fixed = found
            self.results, self.opened = res, set()
            self.show_results()
            note = f"Showing results for “{fixed}”. " if fixed else ""
            self.status.set(f"{note}{len(res)} results. Select a season to see its episodes.")
        titles = self.titles
        self.run("Searching…", lambda: smart_search(q, titles), done)

    def show_results(self):
        self.request += 1
        self.view, self.loading, self.thumbs = "results", None, {}
        self.back.pack_forget()
        self.heading.config(text="Results")
        self.menu.delete(*self.menu.get_children())
        self.menu.configure(style="Results.Treeview")
        self.seasons = {}
        count = 0
        for g, (name, shows) in enumerate(group_seasons(self.results)):
            parent = ""
            if len(shows) > 1:
                parent = self.menu.insert("", "end", iid=f"g{g}", text=name, tags=("folder",),
                                          open=f"g{g}" in self.opened)
            for n, show in enumerate(shows):
                iid = f"s{count}"
                count += 1
                self.seasons[iid] = show
                image = ""
                if parent:
                    image = self.branch_end if n == len(shows) - 1 else self.branch
                self.menu.insert(parent, "end", iid=iid, text=show["title"], image=image)
        self.menu_scroll.top()
        self.menu_scroll.refresh()
        if self.results:
            self.hint.place_forget()
        else:
            self.hint.place(relx=0.5, rely=0.5, anchor="center")

    def show_episodes(self, show, eps):
        if self.view == "results":
            self.opened = {i for i in self.menu.get_children()
                           if self.getboolean(self.menu.item(i, "open"))}
        self.request += 1
        self.view, self.loading, self.thumbs = "episodes", None, {}
        self.show, self.eps = show, eps
        self.back.pack(side="left", padx=(0, 8), before=self.heading)
        self.heading.config(text=show["title"])
        self.hint.place_forget()
        self.menu.delete(*self.menu.get_children())
        self.menu.configure(style="Eps.Treeview")
        for i in range(len(eps)):
            self.menu.insert("", "end", iid=str(i), image=self.blank)
        self.fill_episodes()
        self.menu_scroll.top()
        self.menu_scroll.refresh()
        self.load_thumbs(show["addr"].split(":")[0], list(eps), self.request)

    def load_thumbs(self, key, eps, token):
        """Fill in episode pictures in the background; stops if the view changes."""
        if not key.isdigit():
            return
        todo = queue.Queue()

        def note(text):
            self.jobs.put(lambda: self.status.set(text) if token == self.request else None)

        def worker(urls):
            while token == self.request:
                try:
                    i, ep = todo.get_nowait()
                except queue.Empty:
                    return
                path = THUMBS / key / f"{ep}.png"
                try:
                    if not path.exists():
                        if ep not in urls:
                            continue
                        make_thumb(urls[ep], path)
                    self.jobs.put(lambda i=i, p=path: self.set_thumb(token, i, p))
                except FileNotFoundError:
                    note("Thumbnails need ffmpeg or Pillow installed.")
                    return
                except Exception:
                    pass  # a missing picture keeps its grey placeholder

        def start():
            urls = {}
            if not all((THUMBS / key / f"{ep}.png").exists() for ep in eps):
                try:
                    urls = thumb_urls(key)
                except Exception:
                    note("Couldn't load thumbnails. Episodes still play.")
            for item in enumerate(eps):
                todo.put(item)
            for _ in range(4):
                threading.Thread(target=worker, args=(urls,), daemon=True).start()

        threading.Thread(target=start, daemon=True).start()

    def set_thumb(self, token, i, path):
        if token != self.request:
            return
        try:
            self.thumbs[i] = tk.PhotoImage(file=str(path))  # keep a reference or Tk drops it
        except tk.TclError:
            return
        self.menu.item(str(i), image=self.thumbs[i])

    def click(self, event):
        if self.skip_release:
            self.skip_release = False
            return
        iid = self.menu.identify_row(event.y)
        # episodes wait for a double-click; a folder's arrow already toggles by itself
        if (self.view != "results" or not iid
                or "indicator" in self.menu.identify_element(event.x, event.y)):
            return
        self.choose(iid)

    def double_click(self, event):
        self.skip_release = True
        iid = self.menu.identify_row(event.y)
        if self.view == "episodes" and iid:
            self.play_row(iid)
        return "break"

    def enter(self, event):
        iid = self.menu.focus()
        if iid and self.menu.exists(iid):
            self.play_row(iid) if self.view == "episodes" else self.choose(iid)
        return "break"

    def choose(self, iid):
        """Open or close a show's folder, or switch the menu to a season's episodes."""
        if iid not in self.seasons:
            self.menu.item(iid, open=not self.getboolean(self.menu.item(iid, "open")))
            self.menu_scroll.refresh()
            return
        show = self.seasons[iid]
        if self.loading == show["addr"]:
            return
        self.request += 1
        token, self.loading = self.request, show["addr"]

        def done(eps):
            if token != self.request:
                return
            self.show_episodes(show, eps)
            self.status.set(f"{show['title']}: double-click an episode to play.")

        def failed():
            if token == self.request:
                self.loading = None
        self.run("Loading episodes…", lambda: episodes(show["addr"]), done, failed)

    def fill_episodes(self):
        """Label the episode rows, ticking the watched ones."""
        if self.view != "episodes":
            return
        key = self.show["addr"].split(":")[0]
        seen = self.store.data["shows"].get(key, {}).get("watched", [])
        for i, ep in enumerate(self.eps):
            tick = "  ✓" if ep in seen else ""
            self.menu.item(str(i), text=f"   Episode {ep}{tick}")

    def play_row(self, iid):
        if self.busy:
            self.status.set("Close the player before starting another episode.")
            return
        self.play(self.eps[int(iid)])

    def remove(self):
        for key in self.cont.selection():
            if self.busy and key == self.playing:
                self.status.set("Close the player before removing the show you're watching.")
                continue
            try:
                self.store.sync_history(key)
            except OSError as e:
                self.fail(f"Couldn't update ani-cli's history: {e}")
                return
            del self.store.data["shows"][key]
            self.store.save()
        self.refresh()
        self.fill_episodes()

    # ---- playback
    def locate(self, key, v):
        """Find a show from the history again and fetch its episodes."""
        res = search(v["title"])
        for r in res:
            if r["addr"].split(":")[0] == key:
                return res, r, episodes(r["addr"])
        raise RuntimeError(f"Couldn't find “{v['title']}” again. Search for it by name.")

    def reveal(self, v, found):
        self.results, show, eps = found
        self.opened = set()
        self.show_results()
        self.show_episodes(show, eps)
        if v["ep"] in eps:
            row = str(eps.index(v["ep"]))
            self.menu.selection_set(row)
            self.menu_scroll.see(row)

    def open_show(self, event):
        key = self.cont.identify_row(event.y)
        if not key or self.cont.identify_region(event.x, event.y) not in ("tree", "cell"):
            return
        if self.loading == "history:" + key:
            return
        v = dict(self.store.data["shows"][key])
        self.mode.set(v.get("mode", self.mode.get()))
        self.request += 1
        token, self.loading = self.request, "history:" + key

        def done(found):
            if token != self.request:
                return
            self.reveal(v, found)
            self.status.set(f"{v['title']}: double-click an episode, or press Resume.")

        def failed():
            if token == self.request:
                self.loading = None
        self.run("Loading episodes…", lambda: self.locate(key, v), done, failed)

    def resume(self):
        if self.busy or not self.cont.selection():
            return
        key = self.cont.selection()[0]
        v = dict(self.store.data["shows"][key])
        self.mode.set(v.get("mode", self.mode.get()))

        def done(found):
            self.reveal(v, found)
            ep = v["ep"]
            if v["done"]:
                later = [e for e in self.eps if float(e) > float(ep)]
                if not later:
                    self.status.set("You're caught up. No newer episode yet.")
                    return
                ep = later[0]
            self.play(ep)
        self.run("Finding your place…", lambda: self.locate(key, v), done)

    def play(self, ep, show=None, eps=None):
        if self.busy:
            self.status.set("Close the player before starting another episode.")
            return
        player = os.getenv("ANI_CLI_PLAYER") or shutil.which("mpv") or shutil.which("mpv.exe")
        if not player:
            self.fail("mpv wasn't found. Install it, or set ANI_CLI_PLAYER to its path.")
            return
        self.busy = True
        show, eps = show or self.show, list(eps or self.eps)
        key = show["addr"].split(":")[0]
        self.playing = key
        mode, quality = self.mode.get(), self.quality.get()
        self.store.data["settings"] = {"mode": mode, "quality": quality,
                                       "autonext": self.autonext.get(),
                                       "fullscreen": self.fullscreen.get(),
                                       "window": self.window.get(), "skip": self.skip.get()}
        screen = "yes" if self.fullscreen.get() else "no"
        size, skipping = self.window.get(), self.skip.get()
        old = self.store.data["shows"].get(key, {})
        start = old.get("pos", 0) if old.get("ep") == ep and not old.get("done") else 0

        def record(pos, dur):
            entry = self.store.data["shows"].setdefault(key, {"watched": []})
            done = pos / dur >= 0.9
            entry.update(title=show["title"], ep=ep, pos=pos, dur=dur, done=done,
                         mode=mode, updated=time.time())
            if done and ep not in entry["watched"]:
                entry["watched"].append(ep)
                self.store.sync_history(key, ep, show["title"])
            self.store.save()
            self.refresh()

        def work():
            x = links(show["addr"], ep, mode, quality)
            with tempfile.TemporaryDirectory() as tmp:
                lua, out = Path(tmp, "progress.lua"), Path(tmp, "progress.txt")
                lua.write_text(LUA)
                cmd = [player, "--no-resume-playback", "--force-window=immediate",
                       f"--fs={screen}", "--window-maximized=no", f"--script={lua}",
                       f"--script-opts=anigui-progress={out}",
                       f"--referrer={x['refr']}",
                       f"--force-media-title={show['title']} Episode {ep}"]
                if x["origin"]:
                    cmd.append(f"--http-header-fields=Origin: {x['origin']}")
                if x["hls"] == "1" and not x["sub"]:
                    cmd.append("--demuxer-lavf-format=hls")
                if x["audio"]:
                    cmd.append(f"--audio-file={x['audio']}")
                if x["sub"]:
                    cmd.append(f"--sub-file={x['sub']}")
                if screen == "no":
                    # centred, at the chosen share of the screen, never larger than it
                    cmd += [f"--autofit={size}x{size}", "--autofit-larger=90%x90%",
                            "--geometry=50%:50%"]
                note = ""
                if skipping:
                    try:
                        times = skip_times(key, ep)
                    except Exception:
                        times = {}
                    cmd += [f"--script-opts-append=anigui-{k}={v}" for k, v in times.items()]
                    if not shutil.which("ani-skip"):
                        note = " Install ani-skip to skip intros."
                    elif not times:
                        note = " No skip times for this episode."
                if start > 5:
                    cmd.append(f"--start={int(start) - 3}")
                proc = subprocess.Popen(cmd + [x["video"]], stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
                focus = None
                if shutil.which("xdotool") and os.getenv("DISPLAY"):
                    # waits for mpv's window to appear, then gives it focus (X11)
                    focus = subprocess.Popen(
                        ["xdotool", "search", "--sync", "--onlyvisible", "--pid",
                         str(proc.pid), "windowactivate"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.jobs.put(lambda: self.status.set(f"Playing {show['title']}, episode {ep}.{note}"))
                last, reason = None, ""
                while True:
                    ended = proc.poll() is not None
                    parts = out.read_text().split() if out.exists() else []
                    if len(parts) == 3 and parts != last:
                        last, reason = parts, parts[2]
                        self.jobs.put(lambda p=parts: record(float(p[0]), float(p[1])))
                    if ended:
                        break
                    time.sleep(2)
                if focus and focus.poll() is None:
                    focus.kill()
            if last is None:
                raise RuntimeError("mpv closed before playback began. Try another quality.")
            return reason

        def done(reason):
            self.busy = False
            self.fill_episodes()
            after = eps[eps.index(ep) + 1:]
            if reason == "eof" and self.autonext.get() and after:
                self.play(after[0], show, eps)
            else:
                self.status.set(f"Stopped at episode {ep}. Your place is saved.")
        def failed():
            self.busy = False
        self.run("Getting the stream…", work, done, failed)


if __name__ == "__main__":
    if "--install" in sys.argv:
        install_launcher()
    else:
        App().mainloop()
