#!/usr/bin/env python3
"""Test every link in data/servers.csv and data/services.csv, count map layers, rebuild README.md.

  python check.py                  test everything and set today's date
  python check.py --only bmkg      test only rows whose name or link contains "bmkg"
  python check.py --status-only    test the links, keep the old layer counts
  python check.py --readme         rebuild README.md from the CSV, no testing

Read-only. Needs Python 3.8+ and nothing else. Nothing runs by itself: start it by hand.
"""
import argparse, csv, datetime, json, re, socket, ssl, time
import urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA, HISTORY, README = HERE / "data/servers.csv", HERE / "data/history.csv", HERE / "README.md"
SERVICES, THEMES = HERE / "data/services.csv", HERE / "data/themes.csv"
FIELDS = ["category", "agency", "service", "url", "topics", "status", "reason", "arcgis_version", "folders",
          "locked_folders", "map_layers", "map_services", "image_services", "tile_services",
          "uncounted_services", "last_tested", "rule", "note"]
COUNTS = FIELDS[7:15]
HIST = ["date", "service", "url", "status", "reason", "map_layers", "map_services", "image_services", "tile_services"]
LAYERED = {"MapServer", "FeatureServer", "SceneServer"}
# System folders, and folders whose name says they are not meant for the public.
SKIP = re.compile(r"^(utilities|system)$|internal|terbatas|tertutup|pentest|proof", re.I)
LOCKED = {401, 403, 498, 499}


class Problem(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code, self.text = code, text


def fetch(url, parse, tries=3, timeout=40):
    """Return parse(body), or raise Problem. Many map servers put errors inside an HTTP 200."""
    last = Problem(0, "No answer")
    for n in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "gis-server-list/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return parse(r.read())
        except urllib.error.HTTPError as e:
            last = Problem(e.code, f"Error {e.code}")
        except urllib.error.URLError as e:
            if isinstance(e.reason, socket.gaierror):
                raise Problem(-1, "Domain not found")
            if isinstance(e.reason, ssl.SSLError):
                raise Problem(-2, "Certificate problem, so it may not open in every app")
            last = Problem(0, "No answer")
        except Problem as p:
            last = p
        except OSError:
            last = Problem(0, "No answer")
        if last.code in LOCKED or last.code in (400, 404):
            break
        time.sleep(1 + n)
    raise last


def read_json(body):
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        raise Problem(400, "Answers, but not with a service list")
    if isinstance(data, dict) and data.get("error"):
        code = int(data["error"].get("code") or 500)
        raise Problem(code, f"Error {code}")
    return data


def get_json(url):
    return fetch(url + "?f=json", read_json)


def read_layers(body):
    """Count the layers in a WMS, WMTS or WCS capabilities file. Headings above other layers do not count."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise Problem(400, "Answers, but not with a layer list")
    local = lambda e: e.tag.rsplit("}", 1)[-1] if isinstance(e.tag, str) else ""
    if "apabilities" not in local(root):
        raise Problem(500, "Answers with an error message")
    kids = lambda e: {local(c) for c in e}
    if local(root).startswith(("WMS", "WMT_MS")):
        return sum(local(e) == "Layer" and "Name" in kids(e) and "Layer" not in kids(e) for e in root.iter())
    return sum(local(e) in ("Layer", "CoverageSummary", "CoverageOfferingBrief") for e in root.iter())


def read_sample(body):
    """A sample map, tile or record. Fails if the answer is empty or an error message."""
    start = body[:3000].lstrip().lower()
    if not body or start.startswith(b"<") and (b"exception" in start or b"<html" in start):
        raise Problem(500, "Answers with an error message" if body else "Answers with an empty file")
    if start.startswith(b"{"):
        read_json(body)
    return body


def service_list(root_url):
    """The server's own list of public services (its sitemap), read with a single request."""
    text = fetch(root_url + "/?f=sitemap", lambda body: body.decode("utf-8", "replace"))
    return set(re.findall(r"/rest/services/([^<\s]+?Server)\b", text))


def count(root_url, root):
    """Open every public folder and service. A service published as both a map and a
    feature service is the same data, so its layers are counted once."""
    quote = lambda name: "/".join(urllib.parse.quote(p) for p in name.split("/"))
    services, locked = list(root.get("services") or []), 0
    folders = root.get("folders") or []
    with ThreadPoolExecutor(3) as pool:
        def folder(name):
            try:
                return get_json(f"{root_url}/{quote(name)}").get("services") or []
            except Problem as p:
                return p.code
        for found in pool.map(folder, [f for f in folders if not SKIP.search(f)]):
            if isinstance(found, list):
                services += found
            elif found in LOCKED:
                locked += 1
            else:
                print(f"  warning: one folder failed (error {found}), its layers are missing: {root_url}", flush=True)

        unique = sorted({(s["name"], s["type"]) for s in services})
        def layers(item):
            name, kind = item
            if kind not in LAYERED:
                return None
            try:
                found = get_json(f"{root_url}/{quote(name)}/{kind}").get("layers") or []
            except Problem:
                return None
            return sum(1 for x in found if not x.get("subLayerIds") and x.get("type") != "Group Layer")
        best = {}
        for (name, kind), n in zip(unique, pool.map(layers, unique)):
            if kind in LAYERED:
                old = best.get(name)
                best[name] = n if old is None else old if n is None else max(old, n)
    kinds = [k for _, k in unique]
    return {"folders": len(folders), "locked_folders": locked,
            "map_layers": sum(n or 0 for n in best.values()), "map_services": len(best),
            "image_services": kinds.count("ImageServer"), "tile_services": kinds.count("VectorTileServer"),
            "uncounted_services": sum(n is None for n in best.values())}


def test(row, today, status_only):
    if row["rule"] == "do not open":
        return row
    row["last_tested"] = today
    try:
        if row["service"] != "REST":
            layers = fetch(row["url"], read_layers)
            row.update(status="Working", reason="", map_layers=layers)
            return row
        root = get_json(row["url"])
        if row["rule"] == "status only":
            names = service_list(row["url"])
            row.update(map_services=len(names) or "")
            if not names:
                root = {"currentVersion": root.get("currentVersion", "")}
        row["arcgis_version"] = root.get("currentVersion", "")
        if root.get("services") or root.get("folders"):
            row["status"], row["reason"] = "Working", ""
            if row["rule"] != "status only" and not status_only:
                row.update(count(row["url"], root))
        else:
            row["status"], row["reason"] = "Limited", "Server is up, but its public list is empty"
    except Problem as p:
        row["status"] = "Limited" if p.code in LOCKED or p.code == -2 else "Not working"
        row["reason"] = "Access blocked" if p.code in LOCKED else p.text
    finally:
        if row["status"] != "Working":
            row.update({k: "" for k in COUNTS if k != "arcgis_version"})
        print(f'{row["status"]:12} {row["map_layers"] or "-":>6}  {row["agency"]} {row["service"]}', flush=True)
    return row


def test_list(rows, today):
    """Rows with the rule "list": look them up in the server's own list instead of opening each one."""
    for root in sorted({r["url"].split("/rest/services/")[0] + "/rest/services" for r in rows}):
        mine = [r for r in rows if r["url"].startswith(root + "/")]
        try:
            names, problem = service_list(root), ""
        except Problem as p:
            names, problem = set(), p.text
        for r in mine:
            found = r["url"][len(root) + 1:] in names
            r.update(last_tested=today, status="Listed" if found else "Not working",
                     reason="" if found else problem or "No longer in the server's own list")
        print(f"Listed {sum(r['status'] == 'Listed' for r in mine)} of {len(mine)}  {root}", flush=True)


def test_service(row, today):
    """Open the sample map, tile or record count of one themed service."""
    row["last_tested"] = today
    try:
        fetch(row["test_url"], read_sample)
        row["status"], row["reason"] = "Working", ""
    except Problem as p:
        row["status"] = "Limited" if p.code in LOCKED or p.code == -2 else "Not working"
        row["reason"] = "Access blocked" if p.code in LOCKED else p.text
    print(f'{row["status"]:12} {"":>6}  {row["source"]}: {row["layer"]} {row["service"]}', flush=True)


# ---------------------------------------------------------------- README

ICON = {"Working": "✅ Working", "Listed": "☑️ Listed", "Limited": "⚠️ Limited", "Not working": "❌ Not working"}
KINDS = ["REST", "WMS", "WMTS", "WCS", "Tiles"]
num = lambda v: f"{int(v):,}" if str(v).strip() else "–"
cell = lambda s: str(s).replace("|", "\\|")
plural = lambda n, word: f"{int(n):,} {word}{'' if int(n) == 1 else 's'}"
small = lambda s: f"<br><sub>{s}</sub>" if s else ""
total = lambda rows, k: sum(int(r[k] or 0) for r in rows)


def nice(date, month="%B"):
    d = datetime.date.fromisoformat(date)
    return f"{d.day} {d.strftime(month)} {d.year}"


def status(r):
    """Status with the test date under it."""
    return ICON[r["status"]] + small(nice(r["last_tested"], "%b").replace(" ", "&nbsp;"))


def services(r):
    """For example: 639 map, 112 image and 1 tile services."""
    kinds = [("map_services", "map"), ("image_services", "image"), ("tile_services", "tile")]
    found = [(int(r[k]), name) for k, name in kinds if int(r[k] or 0)]
    if not found:
        return ""
    parts = [f"{n:,} {name}" for n, name in found]
    return " and ".join(filter(None, [", ".join(parts[:-1]), parts[-1]])) + (" service" if sum(n for n, _ in found) == 1 else " services")


def note(r):
    bits = [r["reason"], services(r), r["note"]]
    if r["uncounted_services"] not in ("", "0", 0):
        n = int(r["uncounted_services"])
        bits.append(f"{plural(n, 'service')} locked or failing, so {'their' if n > 1 else 'its'} layers are not counted")
    if r["rule"] == "status only" and r["status"] == "Working":
        bits.append("Layers not counted: the site asks automated tools not to crawl it, so only its own service list was read")
    return ". ".join(b.rstrip(".") for b in bits if b)


def table(head, align, rows):
    return "\n".join(["| " + " | ".join(head) + " |", "| " + " | ".join(align) + " |"] +
                     ["| " + " | ".join(cell(c) for c in r) + " |" for r in rows]) + "\n"


def dropdown(title, body, is_open=False):
    return f"<details{' open' if is_open else ''}>\n<summary>{title}</summary>\n\n{body}\n</details>\n"


# How to add a link in a GIS program: one dropdown each, shown under "What the status means".
HOW_TO = [("ArcGIS Pro", """- **REST, one layer or service**: **Map** tab > **Add Data** > **Data From Path**. Paste the link and click **Add**.
- **REST, whole server**: **Insert** tab > **Connections** > **Server** > **New ArcGIS Server**. Use the main link without `/rest/services`, for example `https://gis.bnpb.go.id/server`. Leave the user name and password empty.
- **WMS, WMTS or WCS**: **Insert** tab > **Connections** > **Server** > **New WMS Server**, **New WMTS Server** or **New WCS Server**. Paste the link and click **OK**.
- **Tiles**: **Map** tab > **Add Data** > **Data From Path**. Paste the link with `{z}`, `{x}` and `{y}` in it.
- **Vector tiles** (`VectorTileServer`): same as Tiles, but delete everything after `VectorTileServer`.

Server connections are saved in the **Catalog** pane under **Servers**. Open one, right-click a layer, then click **Add To Current Map**.
"""), ("ArcMap", """1. Open the **Catalog** window and expand **GIS Servers**.
2. Double-click the type you need:
   - **REST**: **Add ArcGIS Server** > **Use GIS services** > **Next**. Use the main link without `/rest/services`, for example `https://gis.bnpb.go.id/server`. Leave the user name and password empty, then click **Finish**.
   - **WMS, WMTS or WCS**: **Add WMS Server**, **Add WMTS Server** or **Add WCS Server**. Paste the link and click **OK**.
3. Open the new connection and drag the service to the map.

Tiles links do not work in ArcMap. Use the REST, WMS or WMTS link of the same data if there is one. Esri retired ArcMap on 1 March 2026, so ArcGIS Pro or QGIS is the safer choice.
"""), ("QGIS", """In the **Browser** panel, right-click the type you need, click the new connection option, give it a name, paste the link and click **OK**. Then open the connection and double-click a layer.

- **REST**: **ArcGIS REST Servers** > **New Connection**. If the link ends with a number, such as `/MapServer/0`, delete `/0` first, then pick the layer from the list. The main link ending in `/rest/services` also works and shows the whole server.
- **WMS or WMTS**: **WMS/WMTS** > **New Connection**.
- **WCS**: **WCS** > **New Connection**.
- **Tiles**: **XYZ Tiles** > **New Connection**. Double-click the connection itself to add it.
- **Vector tiles** (`VectorTileServer`): **Vector Tiles** > **New ArcGIS Vector Tile Service Connection**. Delete everything after `VectorTileServer`. For other `.pbf` links, use **New Generic Connection** with the full link.

A REST layer can appear twice: once as a picture and once as vector data. Choose the vector one if you need the attributes.
""")]


def server_tables(rows):
    """One category: the working servers, then a dropdown with the rest."""
    # A WMS, WMTS or WCS link is shown without its long query, but still opens the full layer list.
    short = lambda u: re.split(r"[?&]service=", u)[0]
    server = lambda r: f"**{r['agency']}**" + small(f"<{r['url']}>" if short(r["url"]) == r["url"] else f"[{short(r['url'])}]({r['url']})")
    order = lambda r: (r["agency"].casefold(), KINDS.index(r["service"]), r["url"])
    ok = sorted((r for r in rows if r["status"] == "Working"), key=order)
    rest = sorted((r for r in rows if r["status"] != "Working"), key=order)
    out = [table(["Server", "Service", "Status", "Map layers", "What it has"], [":--", ":--", ":--", "--:", ":--"],
                 [[server(r), r["service"], status(r), num(r["map_layers"]), r["topics"] + small(note(r))] for r in ok])] if ok else []
    if rest:
        out.append(dropdown(f"Limited or not working ({len(rest)})", table(
            ["Server", "Service", "Status", "Reason"], [":--"] * 4,
            [[server(r), r["service"], status(r), note(r)] for r in rest])))
    return "\n".join(out)


def theme_body(rows, info):
    """One theme: the main source first if it has one, then the rest, then the tile links as a list."""
    def name(r):
        ids = {"WMS": "Layer", "WMTS": "Layer", "WCS": "Coverage"}.get(r["service"])
        bits = [f"{ids}: `{r['layer_id']}`" if ids else "Picture only" if r["gives"] == "Picture" else "", r["note"]]
        return r["layer"] + small(". ".join(b.rstrip(".") for b in bits if b))
    def mark(r):
        return ICON[r["status"]] + small(f"[{'open' if r['status'] == 'Listed' else 'test'}]({r['test_url']})" + (f", {r['reason']}" if r["reason"] else ""))
    def block(part):
        return table(["Layer", "Service", "Source", "Status"], [":--"] * 4,
                     [[name(r), f"[{r['service']}]({r['url']})", r["source"], mark(r)] for r in part])
    rows = sorted(rows, key=lambda r: (r["layer"].casefold(), r["source"], KINDS.index(r["service"])))
    main, tiles = [r for r in rows if r["service"] != "Tiles"], [r for r in rows if r["service"] == "Tiles"]
    out = [info["note"] + "\n"] if info.get("note") else []
    first = [r for r in main if info.get("main_source") and r["source"].startswith(info["main_source"])]
    if first:
        out += [f"**{info['main_source']}** ({len(first)})\n", block(first)]
        main = [r for r in main if r not in first]
        out += [f"**Other sources** ({len(main)})\n"] if main else []
    if main:
        out.append(block(main))
    if tiles:
        out.append("**Tiles** (paste as an XYZ layer)\n\n" + "\n".join(
            f"- {ICON[r['status']].split()[0]} {r['layer']}, {r['source']}, {r['gives'][0].lower() + r['gives'][1:]} "
            f"([test]({r['test_url']}))<br>`{r['url']}`" + small(". ".join(b for b in (r["reason"], r["note"]) if b)) for r in tiles) + "\n")
    return "\n".join(out)


def readme(rows, themed):
    # National government comes first, the other categories follow from A to Z.
    cats = sorted({r["category"] for r in rows}, key=lambda c: (c != "National government", c))
    themes = sorted({r["theme"] for r in themed})
    info = {r["theme"]: r for r in load(THEMES)}
    dates = sorted({r["last_tested"] for r in rows + themed if r["last_tested"]})
    tested = f"**Last tested: {nice(dates[-1])}**" + (f" (some rows are older, back to {nice(dates[0])})" if len(dates) > 1 else "")
    n = lambda rs, s: sum(r["status"] == s for r in rs)
    link = lambda t: f"[{t}](#{re.sub(r'[^a-z0-9 -]', '', t.lower()).replace(' ', '-')})"
    by = lambda c, k: [r for r in rows if r["category"] == c and r["service"] == k]
    split = [[link(c), k] + [n(by(c, k), s) for s in ("Working", "Limited", "Not working")]
             + [f'{total(by(c, k), "map_layers"):,}'] for c in cats for k in KINDS if by(c, k)]
    grid = [[t] + [sum(r["theme"] == t and r["service"] == k for r in themed) or "" for k in KINDS]
            + [sum(r["theme"] == t for r in themed)] for t in themes]
    listed = f", and {n(themed, 'Listed')} more are listed by their own server" if n(themed, "Listed") else ""
    out = [f"""# Indonesia GIS servers

Public map servers and services for Indonesia: ArcGIS REST, WMS, WMTS, WCS and tiles. Each link shows if it works and when it was tested.

- [Services by theme](#services-by-theme): {len(themed)} ready-to-use layers in {len(themes)} themes. {n(themed, 'Working')} work{listed}.
- [Main servers](#main-servers): {len(rows)} main links such as `.../rest/services`, by category, with the number of map layers. {n(rows, 'Working')} work.

**What the status means**

- ✅ **Working**: the link opens and gives public data.
- ☑️ **Listed**: the server's own list shows this service on the test date, but it was not opened one by one.
- ⚠️ **Limited**: the server is up, but its list is empty, blocked, or opens only from some networks.
- ❌ **Not working**: the domain is not found, the server gives no answer, or it returns an error.

**How to add a link to your GIS program**

Copy the link in the Service column (not the small `test` link), then open your program below. If a WMS or WCS link does not connect, delete the text after `?`, but keep the `map=` part if there is one.
""", *[dropdown(f"<b>{name}</b>", steps) for name, steps in HOW_TO], "## Services by theme\n", table(["Theme"] + KINDS + ["Total"], [":--"] + ["--:"] * 6,
            grid + [["**Total**"] + [f"**{sum(r['service'] == k for r in themed)}**" for k in KINDS] + [f"**{len(themed)}**"]]),
            "Open a theme below. The name in the Service column is the link: click to open it, or right-click to copy it.\n",
            "The themes list national and global sources only. For one province, city or regency, use its own server under [Main servers](#main-servers).\n"]
    for t in themes:
        mine = [r for r in themed if r["theme"] == t]
        out.append(dropdown(f"<b>{t}</b> ({len(mine)})", theme_body(mine, info.get(t, {}))))
    out += ["## Main servers\n",
            table(["Category", "Service", "✅ Working", "⚠️ Limited", "❌ Not working", "Map layers"], [":--", ":--", "--:", "--:", "--:", "--:"], split),
            "To get WMS from an ArcGIS server, open one of its map services, change `/rest/services/` to `/services/`, and add "
            "`/WMSServer?service=WMS&request=GetCapabilities`. It works only if the agency turned WMS on for that service.\n"]
    for c in cats:
        out += [f"### {c}\n", server_tables([r for r in rows if r["category"] == c])]
    out += ["## About this list\n", tested + "\n", "Links are tested by hand from time to time, not automatically, so a link can change between tests.\n", dropdown("<b>How the numbers are counted</b>", """- **Map layers** are the layers inside map, feature and scene services, or the layers in a WMS, WMTS or WCS list. Features (points, lines, polygons) are not counted.
- **Map services** here means map, feature and scene services together.
- If one service is published as both a map and a feature service, it is counted once.
- Group headings are not counted, only the layers inside them.
- Image and tile services have no layer list, so they add nothing to the map layers. That is why the DEMNAS server shows so few.
- Locked folders, system folders, and folders marked internal or restricted are not opened.
- The theme lists are a selection, not every layer on every server.
- The ESDM geoportal asks automated tools not to crawl it, so its services come from the list that each server publishes itself.
"""), dropdown("<b>Test again</b>", """Run this on a computer in Indonesia, because some servers block or drop foreign connections:

```
python check.py
```

It tests every link, counts the layers, sets the new date, and rebuilds this page. It needs Python 3.8 or newer and no extra packages. A full run takes a while, because some servers are slow. Use `python check.py --only bmkg` for one server.

- [`data/servers.csv`](data/servers.csv): the main servers. Add or edit servers here.
- [`data/services.csv`](data/services.csv): the services by theme, with full links and test links.
- [`data/themes.csv`](data/themes.csv): the main source and note of a theme.
- [`data/history.csv`](data/history.csv): the result of every past test of the main servers.
"""), dropdown("<b>Before you use the data</b>", """This is an unofficial list. A link that opens is not a licence to reuse the data, so check the terms of each agency first. Please do not send heavy traffic to these servers.

Know a new link, or found a dead one? Open an issue.
"""), dropdown("<b>Credits</b>", """Many links started from these two lists:

- [Daftar Simpul Jaringan](https://github.com/ppids-ugm/simpul-jaringan-indonesia/blob/master/daftar-simpul-jaringan.md) by PPIDS UGM
- [Kumpulan Link GIS Server ArcGIS REST](https://www.indonesia-geospasial.com/2020/06/kumpulan-link-gis-server-arcgis-rest.html) by Indonesia Geospasial
""")]
    README.write_text("\n".join(out), encoding="utf-8")


def load(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def save(path, rows, fields):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fields, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def add_history(rows):
    """One line per server and date. Testing twice on one day replaces that day's line."""
    old = load(HISTORY) if HISTORY.exists() else []
    new = [{**{k: r[k] for k in HIST if k != "date"}, "date": r["last_tested"]} for r in rows if r["last_tested"]]
    keys = {(r["date"], r["url"]) for r in new}
    save(HISTORY, [r for r in old if (r["date"], r["url"]) not in keys] + new, HIST)


def main():
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--only", default="")
    a.add_argument("--status-only", action="store_true")
    a.add_argument("--readme", action="store_true")
    a = a.parse_args()
    rows, themed = load(DATA), load(SERVICES)
    if not a.readme:
        key, today = a.only.lower(), datetime.date.today().isoformat()
        todo = [r for r in rows if key in (r["agency"] + r["url"]).lower()]
        todo2 = [r for r in themed if key in (r["source"] + r["layer"] + r["url"]).lower()]
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda r: test(r, today, a.status_only), todo))
            list(pool.map(lambda r: test_service(r, today), [r for r in todo2 if r["rule"] != "list"]))
        test_list([r for r in todo2 if r["rule"] == "list"], today)
        if len(todo) + len(todo2) > 5 and not any(r["status"] == "Working" for r in todo + todo2):
            raise SystemExit("No server answered. Check your internet connection. Nothing was saved.")
        save(DATA, rows, FIELDS)
        save(SERVICES, themed, list(themed[0]))
        add_history(todo)
    readme(rows, themed)
    print(f"README.md rebuilt: {len(rows)} servers, {len(themed)} services")


if __name__ == "__main__":
    main()
