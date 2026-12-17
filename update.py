"""Сваля отворените данни на КАИС за гр. Банско и прави site/data.geojson."""
import csv, hashlib, io, json, re, sys, time, urllib.parse, urllib.request, zipfile, datetime as dt
from pathlib import Path
import shapefile
import xml.etree.ElementTree as ET
from pyproj import CRS, Transformer

FOLDER = "област Благоевград/община Банско/гр. Банско (02676)"
BASE = "https://kais.cadastre.bg/bg/OpenData/Download?path="
FILES = {"parcels": "поземлени имоти.zip", "owners": "собственост ПИ.zip"}
ID = re.compile(r"^02676\.\d+\.\d+$")
RAW, OUT = Path("raw"), Path("site")

def download(name):
    url = BASE + urllib.parse.quote(f"{FOLDER}/{name}")
    req = urllib.request.Request(url, headers={"User-Agent": "bansko-cadastre-map"})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = r.read()
    if data[:2] != b"PK":
        sys.exit(f"КАИС не върна zip за {name}; старата карта остава.")
    return data

def encoding(z):
    cpg = [n for n in z.namelist() if n.lower().endswith(".cpg")]
    return z.read(cpg[0]).decode().strip() if cpg else "cp1251"

def member(z, ext):
    return next((n for n in z.namelist() if n.lower().endswith(ext)), None)

def xlsx_rows(data):
    x = zipfile.ZipFile(io.BytesIO(data))
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    text = lambda el: "".join(t.text or "" for t in el.iter(ns + "t"))
    shared = []
    if "xl/sharedStrings.xml" in x.namelist():
        shared = [text(si) for si in ET.fromstring(x.read("xl/sharedStrings.xml")).iter(ns + "si")]
    sheet = sorted(n for n in x.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    header, rows = None, []
    for row in ET.fromstring(x.read(sheet)).iter(ns + "row"):
        cells, col = {}, -1
        for c in row.findall(ns + "c"):
            letters = re.match(r"[A-Z]*", c.get("r", "")).group()
            if letters:
                col = -1
                for ch in letters: col = (col + 1) * 26 + ord(ch) - 65
            else: col += 1
            v = c.find(ns + "v")
            if c.get("t") == "s": value = shared[int(v.text)]
            elif c.get("t") == "inlineStr": value = text(c)
            else: value = v.text if v is not None else ""
            cells[col] = (value or "").strip()
        if header is None: header = cells
        else: rows.append({name: cells.get(i, "") for i, name in header.items()})
    return rows

def table(data):
    if data[:2] != b"PK":
        sys.exit("Таблицата за собственост не е zip/xlsx.")
    z = zipfile.ZipFile(io.BytesIO(data))
    if "xl/workbook.xml" in z.namelist(): return xlsx_rows(data)
    name = member(z, ".xlsx")
    if name: return xlsx_rows(z.read(name))
    sys.exit(f"Няма xlsx в архива: {z.namelist()}")

def id_column(rows):
    for k in rows[0]:
        if any(ID.match(str(row[k]).strip()) for row in rows[:200]):
            return k
    sys.exit(f"Няма колона с идентификатор. Колони: {list(rows[0])}")

# имена и номера на документи се показват само за тези видове лица
PUBLIC = {"Община", "Държавата", "Юридическо лице", "Чуждестранно юридическо лице"}

def describe(rows):
    owners = {r["вид на лицето"] for r in rows if r["вид на правото"] == "Право на собственост"}
    if not owners or "Няма данни" in owners: kind = "Няма пълни данни"
    elif owners == {"Община"}: kind = "Общинска"
    elif owners == {"Държавата"}: kind = "Държавна"
    elif owners & {"Община", "Държавата"}: kind = "Смесена"
    else: kind = "Частна"

    out = {"Вид собственост": kind}
    rights_out = []
    public_subjects = {}

    for r in rows:
        person_type = r.get("вид на лицето", "")
        is_public = person_type in PUBLIC
        subject_id = (r.get("идентификационен номер на субекта", "") or "").strip()

        # В публичната карта идентификаторите на физически лица не се показват
        # и не се използват за публично групиране на имоти.
        visible_subject_id = subject_id if is_public else ""

        rights_out.append({
            "subject_id": visible_subject_id,
            "person_type": person_type,
            "name": (r.get("име на лицето", "") if is_public else ""),
            "right": r.get("вид на правото", ""),
            "share": r.get("описание на правото", ""),
            "document_type": r.get("вид на документа", "")
        })

        if (is_public and subject_id and
                r.get("вид на правото") == "Право на собственост"):
            public_subjects[subject_id] = r.get("име на лицето", "") or person_type

    out["_rights"] = rights_out
    # Оригиналният идентификатор се запазва за публичните субекти (институции
    # и юридически лица) и служи за групиране. За физически лица не се публикува.
    if public_subjects:
        out["_owners"] = [[sid, name] for sid, name in public_subjects.items()]
    return out

def build(parcels, owners):
    z = zipfile.ZipFile(io.BytesIO(parcels))
    part = lambda e: io.BytesIO(z.read(member(z, e)))
    r = shapefile.Reader(shp=part(".shp"), shx=part(".shx"), dbf=part(".dbf"), encoding=encoding(z))
    prj = member(z, ".prj")
    crs = CRS.from_wkt(z.read(prj).decode()) if prj else CRS.from_epsg(7801)
    tr = Transformer.from_crs(crs, 4326, always_xy=True)

    rights = {}
    for row in table(owners):
        rights.setdefault(row["кадастрален идентификатор"], []).append(row)
    if not rights: sys.exit("Таблицата за собственост е празна.")

    records = [x.as_dict() for x in r.records()]
    pid = id_column(records)
    def ring(points):
        xs, ys = zip(*[p[:2] for p in points])
        return [[round(a, 6), round(b, 6)] for a, b in zip(*tr.transform(xs, ys))]
    def walk(c):
        return ring(c) if isinstance(c[0][0], (int, float)) else [walk(i) for i in c]

    features = []
    for shape, rec in zip(r.iterShapes(), records):
        if not shape.points: continue
        g = shape.__geo_interface__
        ident = str(rec[pid]).strip()
        props = {k: str(v).strip() for k, v in rec.items() if str(v).strip()}
        props["_id"] = ident
        if ident in rights: props.update(describe(rights[ident]))
        features.append({"type": "Feature", "properties": props,
                         "geometry": {"type": g["type"], "coordinates": walk(g["coordinates"])}})
    return {"type": "FeatureCollection", "date": dt.date.today().isoformat(), "features": features}

if __name__ == "__main__":
    RAW.mkdir(exist_ok=True); OUT.mkdir(exist_ok=True)
    data = {}
    for k, name in FILES.items():
        data[k] = download(name); time.sleep(5)
    digest = hashlib.sha256(Path(__file__).read_bytes() + data["parcels"] + data["owners"]).hexdigest()
    mark = RAW / "last.sha256"
    if mark.exists() and mark.read_text() == digest and (OUT / "data.geojson").exists():
        print("Няма промяна."); sys.exit()
    result = build(data["parcels"], data["owners"])
    (OUT / "data.geojson").write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    mark.write_text(digest)
    print("Обновено:", len(result["features"]), "имота")
