"""Сваля отворените данни на КАИС за гр. Банско и прави site/data.geojson."""
import csv, hashlib, io, json, re, sys, time, urllib.parse, urllib.request, zipfile, datetime as dt
from pathlib import Path
import shapefile
from pyproj import CRS, Transformer

FOLDER = "област Благоевград/община Банско/гр. Банско (02676)"
BASE = "https://kais.cadastre.bg/bg/OpenData/Download?path="
FILES = {"parcels": "поземлени имоти.zip", "owners": "собственост ПИ.zip"}
ID = re.compile(r"^02676\.\d+\.\d+$")
ORG = re.compile(r"\b(ОБЩИНА|ДЪРЖАВА|МИНИСТЕРСТВО|АГЕНЦИЯ|ООД|ЕООД|АД|ЕАД|СДРУЖЕНИЕ|ФОНДАЦИЯ|КООПЕРАЦИЯ|ЧИТАЛИЩЕ)\b", re.I)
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

def table(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    if member(z, ".dbf"):
        r = shapefile.Reader(dbf=io.BytesIO(z.read(member(z, ".dbf"))), encoding=encoding(z))
        return [rec.as_dict() for rec in r.records()]
    name = member(z, ".csv") or member(z, ".txt")
    if not name:
        print("НЕПОЗНАТ ФОРМАТ. Файлове в архива:")
        for i in z.infolist():
            print(" ", i.filename, i.file_size, "байта, начало:", z.read(i)[:16])
        return []
    raw = z.read(name)
    try: text = raw.decode("utf-8-sig")
    except UnicodeDecodeError: text = raw.decode("cp1251")
    return list(csv.DictReader(io.StringIO(text), dialect=csv.Sniffer().sniff(text[:4000], ";,\t")))

def id_column(rows):
    for k in rows[0]:
        if any(ID.match(str(row[k]).strip()) for row in rows[:200]):
            return k
    sys.exit(f"Няма колона с идентификатор. Колони: {list(rows[0])}")

def build(parcels, owners):
    z = zipfile.ZipFile(io.BytesIO(parcels))
    part = lambda e: io.BytesIO(z.read(member(z, e)))
    r = shapefile.Reader(shp=part(".shp"), shx=part(".shx"), dbf=part(".dbf"), encoding=encoding(z))
    prj = member(z, ".prj")
    crs = CRS.from_wkt(z.read(prj).decode()) if prj else CRS.from_epsg(7801)
    tr = Transformer.from_crs(crs, 4326, always_xy=True)

    orgs = {}
    rows = table(owners)
    if rows:
        print("Колони за собственост:", list(rows[0]))
        key = id_column(rows)
    for row in rows:
        for v in row.values():
            v = str(v).strip()
            # само институции и дружества; физически лица и ЕТ не се публикуват
            if ORG.search(v) and not re.match(r"ЕТ\b", v, re.I):
                orgs.setdefault(str(row[key]).strip(), set()).add(v)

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
        if ident in orgs: props["_org"] = sorted(orgs[ident])
        features.append({"type": "Feature", "properties": props,
                         "geometry": {"type": g["type"], "coordinates": walk(g["coordinates"])}})
    return {"type": "FeatureCollection", "date": dt.date.today().isoformat(), "features": features}

if __name__ == "__main__":
    RAW.mkdir(exist_ok=True); OUT.mkdir(exist_ok=True)
    data = {}
    for k, name in FILES.items():
        data[k] = download(name); time.sleep(5)
    digest = hashlib.sha256(data["parcels"] + data["owners"]).hexdigest()
    mark = RAW / "last.sha256"
    if mark.exists() and mark.read_text() == digest and (OUT / "data.geojson").exists():
        print("Няма промяна."); sys.exit()
    result = build(data["parcels"], data["owners"])
    (OUT / "data.geojson").write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    mark.write_text(digest)
    print("Обновено:", len(result["features"]), "имота")
