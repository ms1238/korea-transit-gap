"""Download the sources of the transit-gap dashboard into raw/.

- admin_dong:   행정동 boundaries (vuski/admdongkor, from 통계청 boundaries; follows 2026 reorganizations)
- dong_pop:     주민등록 인구 per 행정동 (행정안전부, latest published month)
- stops_molit:  국토교통부 전국 버스정류장 위치정보 (yearly file; only 지자체 whose BIS is linked to TAGO)
- stops_osm:    bus stops from OpenStreetMap (fills 시군구 missing from the 국토부 file)
- stations_osm: railway stations and halts from OpenStreetMap (도시철도, 광역·일반철도, KTX)
- routes:       국토교통부 정류장별 정차 노선수 (교통카드 data), one 시군구 per file under raw/routes/
- age_dong:     행정안전부 행정동 기준 성·연령별 주민등록 인구 (20–39 and 70+ per 행정동)
- age:          행정안전부 법정동 기준 성·연령별 주민등록 인구, summed per 시군구
- lh:           한국토지주택공사 전국 LH아파트 단지정보 (odcloud)
- stores:       소상공인시장진흥공단 상가(상권)정보 points per 시군구 under raw/stores/
- trips:        국토교통부 교통수단별 이용량 and 환승 이용량 (교통카드 data, monthly), summed per 시군구 under raw/trips/
                These APIs are slow, so each run fetches what fits in API_BUDGET_MIN and later runs continue.
- pm_accidents: 한국도로교통공단 개인형이동장치(PM) 교통사고 합성데이터 (odcloud 15150556, the latest table): synthetic
                records with the statistical make-up of PM accidents, not real accident records
- pm_fleet:     shared PM devices per 시군 from the provinces' and 구's odcloud tables (강원, 전북, 경북, 충남, 전남, 부산
                해운대·부산진·사하·사상) and 세종 from the TAGO 공유 퍼스널모빌리티 API (live); one record per 지역 × 운영사
- pm_parking:   PM 주차구역 points (경기도 openapi, needs GYEONGGI; 천안, 김해, 부산 해운대·부산진 odcloud tables)
- terrain:      elevation (Mapzen Terrain Tiles on AWS Open Data, terrarium PNG, zoom TERRAIN_Z ≈ 60 m; mostly SRTM in
                Korea, a surface model that includes buildings), one Web Mercator mosaic in terrain.npz
- seoul_blockers: OpenStreetMap places in 서울 where a PM cannot be parked, for the 주차구역 후보: the carriageways of
                large roads (motorway … secondary, not in tunnels), surface railways and military / airfield areas
- landcover:    ESA WorldCover 2021 v200 (10 m land cover, CC BY 4.0, AWS Open Data), read from its overviews at
                1/LANDCOVER_PER_DEG degree (≈ 70 m) into landcover.npz

`--only-missing` fetches only sources that have no file in raw/ yet (code pushes reuse the cached data);
routes, stores and trips always continue within their budget.

Keys come from the environment (GitHub Actions secrets) and must never be written into the repository:
DATA_GO_KR_KEY (공공데이터포털).
"""
import csv
import io
import json
import math
import os
import re
import sys
import time
from datetime import date, timedelta

import numpy as np
import requests

RAW = os.path.join(os.path.dirname(__file__), "..", "raw")
UA = {"User-Agent": "korea-transit-gap (github.com/ms1238/korea-transit-gap)"}
ADMDONG_REPO = "https://api.github.com/repos/vuski/admdongkor/contents"
POPULATION = "https://apis.data.go.kr/1741000/admmPpltnHhStus/selectAdmmPpltnHhStus"
STOPS_PAGE = "https://www.data.go.kr/data/15067528/fileData.do"
ROUTES = "https://apis.data.go.kr/1613000/NumberofRoutesServingEachStop/getNumberofRoutesServingEachStop"
API_BUDGET_MIN = 55  # 정차 노선수 and trip volumes together, per run; the job limit is 90 minutes
DEADLINE = [0.0]
STORES_MAX_DAYS = 90  # 상가 data is quarterly
TRIPS = {  # kind -> (monthly operation, mode field or None)
    "modes": ("https://apis.data.go.kr/1613000/TransportationModeTripVolume/getMonthlyTransportationModeTripVolume", "trfc_mns_nm"),
    "transfer": ("https://apis.data.go.kr/1613000/TransferTripVolume/getMonthlyTransferTripVolume", None),
}
ROUTES_PROBE = ("47", "47170")  # 경북 안동시: a 시군구 whose code did not change in the 2026 reorganizations
STCIS_AREAS = "https://stcis.go.kr/openapi/areacode.json"
STCIS_SIDO = ["11", "12", "26", "27", "28", "29", "30", "31", "36", "41", "43", "44", "46", "47", "48", "50", "51", "52"]
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter",
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
OVERPASS_BUDGET_MIN = 20
_overpass_start = []
BUS_STOPS_QUERY = """[out:json][timeout:240];
area["ISO3166-1"="KR"][admin_level=2]->.k;
node["highway"="bus_stop"](area.k);
out body;"""
STATIONS_QUERY = """[out:json][timeout:240];
area["ISO3166-1"="KR"][admin_level=2]->.k;
nwr["railway"~"^(station|halt)$"](area.k);
out center tags;"""
STORES = "https://apis.data.go.kr/B553077/api/open/sdsc2/storeListInDong"  # 소상공인시장진흥공단 상가(상권)정보
AGE = "https://apis.data.go.kr/1741000/stdgSexdAgePpltn/selectStdgSexdAgePpltn"  # 법정동 기준 성·연령별 주민등록 인구
AGE_DONG = "https://apis.data.go.kr/1741000/admmSexdAgePpltn/selectAdmmSexdAgePpltn"  # 행정동 기준 성·연령별 주민등록 인구
LH_SPEC = "https://infuser.odcloud.kr/oas/docs?namespace=15080989/v1"  # 한국토지주택공사 전국 LH아파트 단지정보
PM_ACCIDENTS = "15150556"  # 한국도로교통공단_개인형이동장치PM 교통사고 합성데이터 (odcloud namespace)
SOURCES = ["admin_dong", "dong_pop", "age", "age_dong", "stops_molit", "stops_osm", "stations_osm", "lh", "pm_accidents", "pm_fleet", "pm_parking", "bike_road", "terrain", "landcover",
           "routes", "stores", "trips", "seoul_blockers"]
OPTIONAL = {"seoul_blockers", "age", "age_dong", "lh", "routes", "stores", "trips", "terrain", "landcover", "pm_accidents", "pm_fleet", "pm_parking", "bike_road"}  # the page is built without them (their figures stay empty)
FRESH_DAYS = {"admin_dong": 7, "dong_pop": 7, "stops_molit": 30, "stops_osm": 7, "stations_osm": 7, "lh": 30, "age": 7, "age_dong": 7,
              "terrain": 365, "landcover": 365, "seoul_blockers": 30, "pm_accidents": 7, "pm_fleet": 7, "pm_parking": 7, "bike_road": 30}  # refetch after this many days
FILES = {"routes": "routes", "trips": "trips", "stores": "stores", "terrain": "terrain.npz", "landcover": "landcover.npz"}  # else <name>.json
BBOX = (124.5, 33.0, 132.0, 38.7)  # lon0, lat0, lon1, lat1, as in build.py
TERRAIN = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
TERRAIN_Z = 11
WORLDCOVER = "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/ESA_WorldCover_10m_2021_v200_{tile}_Map.tif"
LANDCOVER_PER_DEG = 1500  # the files are 12000 px a degree with overviews at 2, 4, 8, …: read the 8× one


def save_json(name, data):
    path = os.path.join(RAW, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(path + ".tmp", path)


def overpass(query):
    """Run an Overpass query on the first mirror that answers; returns the elements."""
    if not _overpass_start:
        _overpass_start.append(time.time())
    deadline = _overpass_start[0] + OVERPASS_BUDGET_MIN * 60
    for url in OVERPASS:
        for attempt in range(2):
            if time.time() > deadline:
                raise RuntimeError(f"Overpass budget ({OVERPASS_BUDGET_MIN} min) spent")
            try:
                r = requests.post(url, data={"data": query}, timeout=(15, 300), headers=UA)
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]!r}")
                return r.json()["elements"]
            except Exception as e:  # noqa: BLE001
                print(f"  overpass {url} try {attempt + 1}: {e}", flush=True)
                time.sleep(10)
    raise RuntimeError("all Overpass mirrors failed")


def save_npz(name, **arrays):
    path = os.path.join(RAW, name)
    with open(path + ".tmp", "wb") as f:
        np.savez_compressed(f, **arrays)
    os.replace(path + ".tmp", path)


def fetch_terrain(_key):
    """Elevation over BBOX as one Web Mercator mosaic of terrarium tiles at TERRAIN_Z, in decimetres (int16; sea floor
    below -3,276 m is clipped). x0 and y0 are the tile numbers of the top-left tile."""
    from concurrent.futures import ThreadPoolExecutor
    from PIL import Image
    n = 2 ** TERRAIN_Z
    tx = lambda lon: int((lon + 180) / 360 * n)
    ty = lambda lat: int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    x0, x1, y0, y1 = tx(BBOX[0]), tx(BBOX[2]), ty(BBOX[3]), ty(BBOX[1])
    dem = np.zeros(((y1 - y0 + 1) * 256, (x1 - x0 + 1) * 256), np.int16)

    def one(xy):
        x, y = xy
        for attempt in range(4):
            try:
                r = requests.get(TERRAIN.format(z=TERRAIN_Z, x=x, y=y), timeout=60, headers=UA)
                r.raise_for_status()
                a = np.asarray(Image.open(io.BytesIO(r.content)).convert("RGB"), np.float64)
                h = a[..., 0] * 256 + a[..., 1] + a[..., 2] / 256 - 32768
                dem[(y - y0) * 256:(y - y0 + 1) * 256, (x - x0) * 256:(x - x0 + 1) * 256] = np.clip(np.round(h * 10), -32767, 32767)
                return
            except Exception as e:  # noqa: BLE001
                if attempt == 3:
                    raise RuntimeError(f"tile {x}/{y}: {e}") from e
                time.sleep(2 ** attempt)

    with ThreadPoolExecutor(16) as ex:
        list(ex.map(one, [(x, y) for y in range(y0, y1 + 1) for x in range(x0, x1 + 1)]))
    save_npz("terrain.npz", dem=dem, z=TERRAIN_Z, x0=x0, y0=y0)
    print(f"terrain: z{TERRAIN_Z}, {(x1 - x0 + 1) * (y1 - y0 + 1)} tiles, {dem.shape[1]} x {dem.shape[0]} px, "
          f"{dem.min() / 10:.0f} to {dem.max() / 10:.0f} m", flush=True)


def fetch_landcover(_key):
    """ESA WorldCover classes over the 3° tiles that cover BBOX, at 1/LANDCOVER_PER_DEG degree (the files' 8× overview);
    lon0 and lat1 are the west and north edges. A tile that does not exist (open sea) stays 0 (no data)."""
    import rasterio
    lon0, lat0 = math.floor(BBOX[0] / 3) * 3, math.floor(BBOX[1] / 3) * 3
    lon1, lat1 = math.ceil(BBOX[2] / 3) * 3, math.ceil(BBOX[3] / 3) * 3
    k = 3 * LANDCOVER_PER_DEG
    lc = np.zeros(((lat1 - lat0) // 3 * k, (lon1 - lon0) // 3 * k), np.uint8)
    got = []
    for la in range(lat0, lat1, 3):
        for lo in range(lon0, lon1, 3):
            tile = f"N{la:02d}E{lo:03d}"
            try:
                with rasterio.open("/vsicurl/" + WORLDCOVER.format(tile=tile)) as src:
                    a = src.read(1, out_shape=(k, k))
            except rasterio.errors.RasterioIOError as e:
                print(f"  landcover {tile}: not read ({e})", flush=True)
                continue
            r = (lat1 - la - 3) // 3 * k
            c = (lo - lon0) // 3 * k
            lc[r:r + k, c:c + k] = a
            got.append(tile)
    if not got:
        raise RuntimeError("no WorldCover tile read")
    save_npz("landcover.npz", lc=lc, lon0=lon0, lat1=lat1, per_deg=LANDCOVER_PER_DEG)
    cls, cnt = np.unique(lc, return_counts=True)
    print(f"landcover: {', '.join(got)}; classes " + ", ".join(f"{c}:{n / lc.size:.1%}" for c, n in zip(cls, cnt)), flush=True)


def fetch_admin_dong(_key):
    """The latest 행정동 GeoJSON of vuski/admdongkor (one folder per release, verYYYYMMDD), kept as
    [{code, name, sido, sidonm, sgg, sggnm, polys: [[ring, …], …]}] with coordinates rounded to 5 decimals (~1 m)."""
    ver = max(x["name"] for x in requests.get(ADMDONG_REPO, headers=UA, timeout=60).json() if x["type"] == "dir" and x["name"].startswith("ver"))
    files = [x for x in requests.get(f"{ADMDONG_REPO}/{ver}", headers=UA, timeout=60).json() if x["name"].endswith(".geojson")]
    feats = requests.get(files[0]["download_url"], headers=UA, timeout=300).json()["features"]
    out = []
    for f in feats:
        g, p = f["geometry"], f["properties"]
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        out.append({"code": p["adm_cd2"], "name": p["adm_nm"].split()[-1], "sido": p["sido"], "sidonm": p["sidonm"],
                    "sgg": p["sgg"], "sggnm": p["sggnm"],
                    "polys": [[[[round(x, 5), round(y, 5)] for x, y in ring] for ring in poly] for poly in polys]})
    print(f"admin_dong: {ver}, {len(out)} 행정동", flush=True)
    save_json("admin_dong.json", {"ver": ver, "dongs": out})


def fetch_dong_pop(key):
    """주민등록인구 per 행정동 for the latest published month: lv 3 rows of each 시도 (lv 1 gives the 시도 codes)."""
    def call(admm, ym, lv, page=1):
        params = {"serviceKey": key, "admmCd": admm, "srchFrYm": ym, "srchToYm": ym, "lv": lv, "regSeCd": 1,
                  "type": "JSON", "numOfRows": 100, "pageNo": page}
        for attempt in range(4):
            try:
                d = requests.get(POPULATION, params=params, timeout=60).json()["Response"]
                break
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep(5 + attempt * 5)
        else:
            raise RuntimeError(f"{admm} {ym} lv{lv}: {err}")
        if d["head"]["resultCode"] == "3":  # NODATA_ERROR: this code has no rows at this level
            return [], 0
        if d["head"]["resultCode"] != "0":
            raise RuntimeError(f"{admm} {ym} lv{lv}: {d['head']}")
        items = (d.get("items") or {}).get("item") or []
        return ([items] if isinstance(items, dict) else items), int(d["head"]["totalCount"])

    def every(admm, ym, lv):
        rows, page = [], 1
        while True:
            items, total = call(admm, ym, lv, page)
            rows += items
            if len(items) < 100 or page * 100 >= total:
                return rows
            page += 1

    today = date.today()
    for k in range(1, 4):  # published after the month ends
        ym = "%d%02d" % (today.year - (today.month - k <= 0), (today.month - k - 1) % 12 + 1)
        sido, _ = call("1100000000", ym, 1)
        if sido:
            break
    else:
        raise RuntimeError("no month in the last three has data")
    dongs = []
    for s in sido:
        rows = every(s["admmCd"], ym, 3)
        if not rows:  # the 시도 code does not list its 행정동 directly: go through its 시군구
            for g in every(s["admmCd"], ym, 2):
                rows += every(g["admmCd"], ym, 3)
        dongs += rows
    out = {r["admmCd"]: int(r["totNmprCnt"]) for r in dongs if r.get("dongNm")}  # a 시 and its 구 can both list a 행정동
    print(f"dong_pop: {ym}, {len(sido)} 시도, {len(out)} 행정동, population {sum(out.values()):,}", flush=True)
    if len(out) < 3000:
        raise RuntimeError(f"only {len(out)} 행정동")
    save_json("dong_pop.json", {"ym": ym, "pop": out})


def fetch_stops_molit(_key):
    """The latest file of 국토교통부_전국 버스정류장 위치정보 (CSV, EUC-KR): [[id, name, lat, lon, city], …]."""
    page = requests.get(STOPS_PAGE, headers={"User-Agent": "Mozilla/5.0"}, timeout=60).text
    m = re.search(r"atchFileId=(FILE_\d+)&(?:amp;)?fileDetailSn=(\d+)", page)
    if not m:
        raise RuntimeError("no download link on the dataset page")
    f = requests.get("https://www.data.go.kr/cmm/cmm/fileDownload.do", params={"atchFileId": m.group(1), "fileDetailSn": m.group(2)},
                     headers={"User-Agent": "Mozilla/5.0", "Referer": STOPS_PAGE}, timeout=300)
    text = f.content.decode("cp949", "replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    out = []
    for r in rows:
        try:
            lat, lon = float(r["위도"]), float(r["경도"])
        except (TypeError, ValueError):
            continue
        if 33 < lat < 39 and 124 < lon < 132:
            out.append([r["정류장번호"], r["정류장명"], round(lat, 6), round(lon, 6), r["도시명"]])
    day = max((r.get("정보수집일") or "" for r in rows), default="")
    print(f"stops_molit: {m.group(1)}, collected {day}, {len(rows)} rows, {len(out)} with coordinates", flush=True)
    if len(out) < 100000:
        raise RuntimeError(f"only {len(out)} stops")
    save_json("stops_molit.json", {"collected": day, "stops": out})


SEOUL_BLOCKERS_QUERY = """[out:json][timeout:300];
(
  way["highway"~"^(motorway|trunk|primary|secondary|motorway_link|trunk_link|primary_link)$"]["tunnel"!~"^(yes|building_passage)$"]({b});
  way["railway"~"^(rail|subway|light_rail|narrow_gauge)$"]["tunnel"!="yes"]({b});
  way["landuse"="military"]({b}); relation["landuse"="military"]({b});
  way["military"]({b}); relation["military"]({b});
  way["aeroway"="aerodrome"]({b});
);
out geom;"""
SEOUL_BBOX = "37.42,126.76,37.71,127.19"  # s, w, n, e


def fetch_seoul_blockers(_key):
    """raw/seoul_blockers.json = {roads: [[half width m, [[lon, lat], …]], …], rails: [[[lon, lat], …], …], areas: [ring, …]}.
    Half width from the width tag, else lanes × 3.25 m, else by class (a one-way carriageway counts as narrower)."""
    _overpass_start.clear()
    out = {"fetched": date.today().isoformat(), "roads": [], "rails": [], "areas": []}
    rnd = lambda g: [[round(p["lon"], 6), round(p["lat"], 6)] for p in g]
    base = {"motorway": 12, "trunk": 10, "primary": 9, "secondary": 6.5}
    for el in overpass(SEOUL_BLOCKERS_QUERY.format(b=SEOUL_BBOX)):
        t = el.get("tags", {})
        if el["type"] == "way" and "highway" in t and el.get("geometry"):
            hw = None
            try:
                hw = float(re.sub(r"[^0-9.]", "", t.get("width", "")) or 0) / 2 or None
            except ValueError:
                pass
            if hw is None and t.get("lanes", "").isdigit():
                hw = int(t["lanes"]) * 3.25 / 2 + 0.5
            if hw is None:
                cls_ = t["highway"].replace("_link", "")
                hw = 4 if t["highway"].endswith("_link") else base.get(cls_, 6) / (1.6 if t.get("oneway") == "yes" else 1)
            out["roads"].append([round(hw, 1), rnd(el["geometry"])])
        elif el["type"] == "way" and "railway" in t and el.get("geometry"):
            out["rails"].append(rnd(el["geometry"]))
        elif el["type"] == "way" and el.get("geometry"):
            out["areas"].append(rnd(el["geometry"]))
        elif el["type"] == "relation":
            out["areas"] += [rnd(m["geometry"]) for m in el.get("members", []) if m.get("role") == "outer" and m.get("geometry")]
    print(f"seoul_blockers: {len(out['roads'])} road ways, {len(out['rails'])} railway ways, {len(out['areas'])} military/airfield rings", flush=True)
    if len(out["roads"]) < 1000:
        raise RuntimeError(f"only {len(out['roads'])} road ways")
    save_json("seoul_blockers.json", out)


def fetch_stops_osm(_key):
    els = overpass(BUS_STOPS_QUERY)
    out = [[e["id"], e.get("tags", {}).get("name:ko") or e.get("tags", {}).get("name", ""), round(e["lat"], 6), round(e["lon"], 6)]
           for e in els if "lat" in e]
    print(f"stops_osm: {len(out)} bus stops", flush=True)
    if len(out) < 50000:
        raise RuntimeError(f"only {len(out)} stops")
    save_json("stops_osm.json", out)


def fetch_stations_osm(_key):
    out = []
    for e in overpass(STATIONS_QUERY):
        t, c = e.get("tags", {}), e.get("center") or e
        name = t.get("name:ko") or t.get("name") or ""
        if "lat" in c and re.search("[가-힣]", name):
            out.append([name, round(c["lat"], 6), round(c["lon"], 6), t.get("station", ""), t.get("operator", "")])
    print(f"stations_osm: {len(out)} stations", flush=True)
    if len(out) < 500:
        raise RuntimeError(f"only {len(out)} stations")
    save_json("stations_osm.json", out)


def api_call(url, params, what):
    """One page of a 1613000 (교통카드) API; (totalCount, items), totalCount 0 when the API has no data."""
    for attempt in range(3):
        try:
            d = requests.get(url, timeout=(15, 180), params=params).json()
            if "Response" not in d and "Error" not in d:  # e.g. the gateway's SERVICETIMEOUT_ERROR
                raise RuntimeError(str(d)[:200])
            break
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(10)
    else:
        raise RuntimeError(f"{what}: {err}")
    if "Error" in d:
        if d["Error"].get("code") == "50":  # NO_DATA_FOUND
            return 0, []
        raise RuntimeError(f"{what}: {d['Error']}")
    body = d["Response"]["body"]
    items = (body.get("items") or {}).get("item") or []
    return int(body.get("totalCount") or 0), ([items] if isinstance(items, dict) else items)


def routes_call(key, day, ctpv, sgg, page, rows=1000):
    return api_call(ROUTES, {"serviceKey": key, "pageNo": page, "numOfRows": rows, "dataType": "JSON", "opr_ymd": day,
                             "ctpv_cd": ctpv, "sgg_cd": sgg}, f"{day} {sgg} page {page}")


def every_page(call):
    """All rows of a paged call(page) -> (total, items)."""
    total, rows = call(1)
    rows, page = list(rows), 1
    while len(rows) < total:
        page += 1
        got = call(page)[1]
        if not got:
            break
        rows += got
    return rows


def routes_day(key):
    """The second Wednesday of the latest month the API has data for (a regular weekday, away from month-end holidays)."""
    first = date.today().replace(day=1)
    for k in range(1, 13):
        m = (first - timedelta(days=28 * k - 1)).replace(day=1)
        wed = m + timedelta(days=(2 - m.weekday()) % 7 + 7)
        if routes_call(key, wed.strftime("%Y%m%d"), *ROUTES_PROBE, 1, 1)[0]:
            return wed.strftime("%Y%m%d")
    raise RuntimeError("no month in the last year has data")


def routes_areas(key, day):
    """[[ctpv, sgg, name], …] the API has data for on `day`. Candidates come from the STCIS 지역코드 API (key BIGDATA),
    which lists old and new codes alike; the API itself still used the pre-2026 codes in mid-2026 (광주 29, 전남 46,
    인천's old 구), so every candidate is tried and the empty ones dropped."""
    stcis = os.environ.get("BIGDATA")
    if not stcis:
        raise RuntimeError("BIGDATA (STCIS key) is not set")
    cands = []
    for sd in STCIS_SIDO:
        for attempt in range(5):  # STCIS often drops the connection; it answers on a retry
            try:
                d = requests.get(STCIS_AREAS, params={"apikey": stcis, "sdCd": sd}, headers={"User-Agent": "Mozilla/5.0"}, timeout=(15, 120)).json()
                break
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep(10 * (attempt + 1))
        else:
            raise RuntimeError(f"STCIS 지역코드 {sd}: {err}")
        cands += [(sd, r["sggCd"], r["sggNm"]) for r in d.get("result") or [] if r.get("sggCd")]
    def has_data(sd, sgg):
        try:
            return routes_call(key, day, sd, sgg, 1, 1)[0] > 0
        except RuntimeError as e:
            print(f"  routes {sgg}: {e}", flush=True)
            return False
    areas = [[sd, sgg, name] for sd, sgg, name in dict.fromkeys(cands) if has_data(sd, sgg)]
    print(f"routes: {day}, {len(cands)} candidate 시군구 codes, {len(areas)} with data", flush=True)
    if len(areas) < 150:
        raise RuntimeError(f"only {len(areas)} 시군구 with data")
    return areas


def fetch_routes(key):
    """Stops and their route counts per 시군구 for one day: raw/routes/<day>/<ctpv>_<sgg>.json with the unique stops
    [[sttn_id, name, emd_cd, rte_cnt], …] (the API repeats each stop on many rows). The 시군구 list is
    raw/routes/<day>/areas.json (codes as the API has them on that day, which can predate a reorganization)."""
    day = routes_day(key)
    folder = os.path.join(RAW, "routes", day)
    areas_file = os.path.join(folder, "areas.json")
    if not os.path.exists(areas_file):
        save_json(os.path.join("routes", day, "areas.json"), routes_areas(key, day))
    areas = json.load(open(areas_file, encoding="utf-8"))
    todo = [a for a in areas if not os.path.exists(os.path.join(folder, f"{a[0]}_{a[1]}.json"))]
    done = 0
    for ctpv, sgg, name in todo:
        if time.time() > DEADLINE[0]:
            break
        try:
            rows = every_page(lambda page: routes_call(key, day, ctpv, sgg, page))
        except RuntimeError as e:  # a slow 시군구 waits for the next run
            print(f"  routes {sgg}: {e}", flush=True)
            continue
        stops = {}
        for r in rows:
            stops[r["sttn_id"]] = [r["sttn_id"], r["sttn_nm"] or "", r["emd_cd"] or "", max(r["rte_cnt"] or 0, stops.get(r["sttn_id"], [0, 0, 0, 0])[3])]
        save_json(os.path.join("routes", day, f"{ctpv}_{sgg}.json"), {"ctpv_nm": rows[0]["ctpv_nm"] if rows else "",
                                                                      "sgg_nm": rows[0]["sgg_nm"] if rows else name, "stops": list(stops.values())})
        done += 1
    left = len(todo) - done
    print(f"routes: {day}, {len(areas)} 시군구, fetched {done} this run, {left} left", flush=True)


def fetch_age(key):
    """주민등록 인구 by 10-year age band per 시군구 (lv 2 rows of each 시도) for the latest published month:
    {ym, rows: [{code, sido, sgg, tot, ages: {0: n, 10: n, …, 100: n}}]} (male and female summed)."""
    def call(sido, ym):
        p = {"serviceKey": key, "type": "JSON", "numOfRows": 100, "pageNo": 1, "srchFrYm": ym, "srchToYm": ym, "lv": 2, "regSeCd": 1,
             "stdgCd": sido + "00000000"}
        d = requests.get(AGE, params=p, timeout=60).json()["Response"]
        if d["head"]["resultCode"] == "3":
            return []
        if d["head"]["resultCode"] != "0":
            raise RuntimeError(f"{sido} {ym}: {d['head']}")
        items = (d.get("items") or {}).get("item") or []
        return [items] if isinstance(items, dict) else items
    today = date.today()
    for k in range(1, 4):
        ym = "%d%02d" % (today.year - (today.month - k <= 0), (today.month - k - 1) % 12 + 1)
        if call("11", ym):
            break
    else:
        raise RuntimeError("no month in the last three has data")
    rows = []
    for sido in STCIS_SIDO:
        for r in call(sido, ym):
            ages = {a: int(r.get(f"male{a}AgeNmprCnt") or 0) + int(r.get(f"feml{a}AgeNmprCnt") or 0) for a in range(0, 101, 10)}
            rows.append({"code": r["stdgCd"], "sido": r["ctpvNm"], "sgg": r["sggNm"], "tot": int(r["totNmprCnt"]), "ages": ages})
    print(f"age: {ym}, {len(rows)} 시군구 rows, population {sum(r['tot'] for r in rows):,}", flush=True)
    if len(rows) < 200:
        raise RuntimeError(f"only {len(rows)} rows")
    save_json("age.json", {"ym": ym, "rows": rows})


def fetch_age_dong(key):
    """주민등록 인구 by 10-year age band per 행정동 (lv 3; through the 시군구 where a 시도 code lists none) for the latest
    month: {ym, dongs: {admmCd: [total, 20–39, 70+]}}."""
    def call(admm, ym, lv, page=1):
        p = {"serviceKey": key, "type": "JSON", "numOfRows": 100, "pageNo": page, "srchFrYm": ym, "srchToYm": ym, "lv": lv,
             "regSeCd": 1, "admmCd": admm}
        for attempt in range(4):
            try:
                d = requests.get(AGE_DONG, params=p, timeout=60).json()
                if "Response" not in d:  # e.g. an unregistered key: the gateway's own error, not worth retrying
                    raise RuntimeError(f"{admm} {ym} lv{lv}: {str(d)[:200]}")
                d = d["Response"]
                break
            except RuntimeError:
                raise
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep(5 + attempt * 5)
        else:
            raise RuntimeError(f"{admm} {ym} lv{lv}: {err}")
        if d["head"]["resultCode"] == "3":
            return [], 0
        if d["head"]["resultCode"] != "0":
            raise RuntimeError(f"{admm} {ym} lv{lv}: {d['head']}")
        items = (d.get("items") or {}).get("item") or []
        return ([items] if isinstance(items, dict) else items), int(d["head"]["totalCount"])

    def every(admm, ym, lv):
        rows, page = [], 1
        while True:
            items, total = call(admm, ym, lv, page)
            rows += items
            if len(items) < 100 or page * 100 >= total:
                return rows
            page += 1
    today = date.today()
    for k in range(1, 4):
        ym = "%d%02d" % (today.year - (today.month - k <= 0), (today.month - k - 1) % 12 + 1)
        sido, _ = call("1100000000", ym, 1)
        if sido:
            break
    else:
        raise RuntimeError("no month in the last three has data")
    n = lambda r, a: int(r.get(f"male{a}AgeNmprCnt") or 0) + int(r.get(f"feml{a}AgeNmprCnt") or 0)
    out = {}
    for s in sido:
        rows = every(s["admmCd"], ym, 3)
        if not rows:
            for g in every(s["admmCd"], ym, 2):
                rows += every(g["admmCd"], ym, 3)
        for r in rows:
            if r.get("dongNm"):
                out[r["admmCd"]] = [int(r["totNmprCnt"]), n(r, 20) + n(r, 30), sum(n(r, a) for a in (70, 80, 90, 100))]
    print(f"age_dong: {ym}, {len(out)} 행정동", flush=True)
    if len(out) < 3000:
        raise RuntimeError(f"only {len(out)} 행정동")
    save_json("age_dong.json", {"ym": ym, "dongs": out})


def fetch_lh(key):
    """LH 아파트 단지 (the latest odcloud table): [[단지명, 세대수, 임대유형, 주택유형, 주소], …]; 주소 is often empty."""
    spec = requests.get(LH_SPEC, timeout=60).json()
    path = max(spec["paths"], key=lambda q: spec["paths"][q]["get"].get("summary", "")[-8:])
    rows, page = [], 1
    while True:
        d = requests.get("https://api.odcloud.kr/api" + path, params={"serviceKey": key, "page": page, "perPage": 1000, "returnType": "JSON"}, timeout=120).json()
        if "data" not in d:
            raise RuntimeError(str(d)[:200])
        rows += [[r.get("단지명") or "", r.get("세대수") or 0, r.get("임대유형") or "", r.get("주택유형") or "", r.get("주소") or ""] for r in d["data"]]
        if page * 1000 >= d.get("totalCount", 0):
            break
        page += 1
    title = spec["paths"][path]["get"].get("summary", "")
    print(f"lh: {title}: {len(rows)} 단지, {sum(1 for r in rows if r[4])} with an address", flush=True)
    save_json("lh.json", {"table": title, "rows": rows})


def odcloud_latest(key, namespace):
    """Every row of the newest table of an odcloud (공공데이터포털 파일데이터 API) namespace, and its title; the tables'
    titles end in their YYYYMMDD 기준일."""
    spec = requests.get(f"https://infuser.odcloud.kr/oas/docs?namespace={namespace}/v1", timeout=60, headers=UA).json()
    path = max(spec["paths"], key=lambda q: re.findall(r"\d{8}", spec["paths"][q]["get"].get("summary", "")) or [""])
    rows, page = [], 1
    while True:
        d = requests.get("https://api.odcloud.kr/api" + path, params={"serviceKey": key, "page": page, "perPage": 1000, "returnType": "JSON"},
                         timeout=120, headers=UA).json()
        if "data" not in d:
            raise RuntimeError(str(d)[:200])
        rows += d["data"]
        if page * 1000 >= d.get("totalCount", 0) or not d["data"]:
            break
        page += 1
    return rows, spec["paths"][path]["get"].get("summary", "")


BIKE_ROAD = "https://api.data.go.kr/openapi/tn_pubr_public_bike_road_api"  # 전국자전거도로표준데이터 (행정안전부 표준데이터)
BIKE_ROAD_KEEP = ["rteNm", "ctpvNm", "sggNm", "roadStPointRoadNmAddr", "roadEdPointRoadNmAddr", "roadStPointLat", "roadStPointLon",
                  "roadEdPointLat", "roadEdPointLon", "majorStopover", "totalLength", "bikeRoadWidth", "bikeRoadType", "mngInstNm", "crtrYmd"]


def fetch_bike_road(key):
    """자전거도로 구간: 노선명, 시도·시군구, 기점·종점 (주소, 위경도), 주요 경유지, 총길이(km), 너비, 자전거도로 종류
    (자전거전용도로 / 자전거보행자겸용도로 / 자전거전용차로 / 자전거우선도로), 관리기관, 기준일. Only the start and end
    points are given, not the line itself."""
    rows, n, total = [], 1, None
    while total is None or len(rows) < total:
        d = requests.get(BIKE_ROAD, params={"serviceKey": key, "pageNo": n, "numOfRows": 1000, "type": "json"}, timeout=(15, 180)).json()
        d = d.get("response", d)
        if str(d["header"].get("resultCode")) not in ("00", "0"):
            raise RuntimeError(d["header"].get("resultMsg"))
        total = int(d["body"].get("totalCount") or 0)
        it = d["body"].get("items") or []
        it = it.get("item", []) if isinstance(it, dict) else it
        it = [it] if isinstance(it, dict) else it
        if not it:
            break
        rows += it
        n += 1
    print(f"bike_road: {len(rows)} of {total} sections", flush=True)
    save_json("bike_road.json", {"rows": [{k: r.get(k) for k in BIKE_ROAD_KEEP} for r in rows]})


def fetch_pm_accidents(key):
    """PM 교통사고 합성데이터: one synthetic record per row (발생지역 '시도-시군구', 사고유형, 시간대, 가해자 성별·연령대,
    사망·중상·경상·부상신고자수)."""
    rows, title = odcloud_latest(key, PM_ACCIDENTS)
    m = re.search(r"(\d{8})\s*$", title)
    print(f"pm_accidents: {title}: {len(rows)} records", flush=True)
    save_json("pm_accidents.json", {"title": title, "date": m.group(1) if m else None, "rows": rows})


def title_date(title):
    m = re.search(r"(\d{4})(\d{2})(\d{2})\s*$", title or "")
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


def fleet_records(key):
    """Shared PM devices: [{region ('강원 춘천시'), operator, ops_n, kick, bike, total (scooter/bicycle not told apart),
    date, source}] from every table that answers; a table that fails is reported and skipped."""
    out = []

    def rec(region, date, source, operator=None, ops_n=None, kick=None, bike=None, total=None):
        num = lambda v: None if v in (None, "") else int(float(str(v).replace(",", "")))
        out.append({"region": region, "operator": operator, "ops_n": num(ops_n), "kick": num(kick), "bike": num(bike),
                    "total": num(total), "date": date, "source": source})

    def table(ns, fn):
        try:
            rows, title = odcloud_latest(key, ns)
            n0 = len(out)
            fn(rows, title_date(title), title)
            print(f"  pm_fleet {title}: {len(out) - n0} records", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"  pm_fleet {ns}: FAILED {e}", flush=True)

    def gangwon(rows, date, src):  # 시군명, 소계, 업체명(더스윙), 업체명(지쿠), …
        for r in rows:
            for k, v in r.items():
                if k.startswith("업체명(") and v:
                    rec("강원 " + r["시군명"], date, src, operator=k[4:-1], kick=v)

    def jeonbuk(rows, date, src):  # 상호명, 운영대수, 운영지역 ('전북특별자치도 전주시'): 킥보드 및 자전거 등
        for r in rows:
            rec("전북 " + str(r["운영지역"]).split()[-1], date, src, operator=r["상호명"], total=r["운영대수"])

    def gyeongbuk(rows, date, src):  # 상호명, 운영지역, 전동킥보드대수
        for r in rows:
            rec("경북 " + str(r["운영지역"]).strip(), date, src, operator=r["상호명"], kick=r["전동킥보드대수"])

    def chungnam(rows, date, src):  # 시군 ('천안'), 개소(업체수), 전동킥보드·전기자전거 등록대수, 데이터기준일자
        for r in rows:
            rec("충남 " + str(r["시군"]).strip(), r.get("데이터기준일자") or date, src, ops_n=r.get("개소(업체수)"),
                kick=r.get("전동킥보드 등록대수(대)"), bike=r.get("전기자전거 등록대수(대)"))

    def jeonnam(rows, date, src):  # 시군명, 업체명, 운행대수
        for r in rows:
            rec("전남 " + str(r["시군명"]).strip(), date, src, operator=r["업체명"], kick=r["운행대수"])

    def busan_gu(gu):  # 업체수 (해운대: '업체명'), 연도, 운영대수, 데이터기준일: the latest year
        def fn(rows, date, src):
            r = max(rows, key=lambda x: (x.get("연도") or 0, x.get("데이터기준일") or ""))
            rec("부산 " + gu, r.get("데이터기준일") or date, src, ops_n=r.get("업체수", r.get("업체명")), total=r["운영대수"])
        return fn

    for ns, fn in (("15144508", gangwon), ("15144627", jeonbuk), ("15144678", gyeongbuk), ("15144880", chungnam), ("15144495", jeonnam),
                   ("15142726", busan_gu("해운대구")), ("15142692", busan_gu("부산진구")), ("15142695", busan_gu("사하구")),
                   ("15142613", busan_gu("사상구"))):
        table(ns, fn)
    try:  # 세종: the TAGO API lists only 세종's operators, live
        base = "https://apis.data.go.kr/1613000/PersonalMobilityInfo"
        q = {"serviceKey": key, "_type": "json"}
        items = requests.get(f"{base}/GetPMProvider", params={**q, "numOfRows": 100}, timeout=60, headers=UA).json()["response"]["body"]["items"]
        items = (items or {}).get("item") or []
        for it in items if isinstance(items, list) else [items]:
            b = requests.get(f"{base}/GetPMListByProvider", params={**q, "cityCode": it["citycode"], "providerName": it["providername"],
                             "numOfRows": 1}, timeout=60, headers=UA).json()["response"]["body"]
            region = "세종 세종시" if "세종" in it["cityname"] else it["cityname"]
            rec(region, date.today().isoformat(), "국토교통부 (TAGO) 공유 퍼스널모빌리티정보 (실시간)", operator=it["providername"], kick=b["totalCount"])
        print(f"  pm_fleet TAGO: {len(items)} operators", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"  pm_fleet TAGO: FAILED {e}", flush=True)
    return out


def fetch_pm_fleet(key):
    recs = fleet_records(key)
    if not recs:
        raise RuntimeError("no table answered")
    save_json("pm_fleet.json", {"fetched": date.today().isoformat(), "records": recs})
    print(f"pm_fleet: {len(recs)} records", flush=True)


def fetch_pm_parking(key):
    """PM 주차구역: [{region, name, kind, cap, lon, lat, date, source}]; lon and lat are None where a source gives no
    coordinates (a quarter of 경기도's), which still count for their 시군."""
    pts = []

    def table(ns, fn):
        try:
            rows, title = odcloud_latest(key, ns)
            n0 = len(pts)
            for r in rows:
                p = fn(r, title_date(title), title)
                if p:
                    pts.append(p)
            print(f"  pm_parking {title}: {len(pts) - n0} points", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"  pm_parking {ns}: FAILED {e}", flush=True)

    f = lambda v: float(v) if v not in (None, "") else None
    table("15128228", lambda r, d, s: {"region": "충남 천안시", "name": r.get("장 소"), "kind": "", "cap": r.get("주차가능 대수"),
                                      "lon": f(r.get("경도")), "lat": f(r.get("위도")), "date": d, "source": s})
    table("15127679", lambda r, d, s: {"region": "경남 김해시", "name": r.get("명칭"), "kind": r.get("설치형태") or "", "cap": None,
                                      "lon": f(r.get("경도")), "lat": f(r.get("위도")), "date": d, "source": s})
    table("15142727", lambda r, d, s: {"region": "부산 해운대구", "name": r.get("주차구역 위치"), "kind": "", "cap": r.get("주차대수"),
                                      "lon": f(r.get("경도")), "lat": f(r.get("위도")), "date": d, "source": s})
    table("15142694", lambda r, d, s: {"region": "부산 부산진구", "name": r.get("위치"), "kind": "", "cap": r.get("주차대수") or None,
                                      "lon": f(r.get("경도")), "lat": f(r.get("위도")), "date": r.get("데이터기준일자") or d, "source": s})
    gg = os.environ.get("GYEONGGI")
    if gg:
        try:
            page, n0 = 1, len(pts)
            while True:
                d = requests.get("https://openapi.gg.go.kr/TBKICKBOARDPARKPLCSTUSM", params={"KEY": gg, "Type": "json", "pIndex": page, "pSize": 1000},
                                 timeout=120, headers=UA).json()["TBKICKBOARDPARKPLCSTUSM"]
                total = d[0]["head"][0]["list_total_count"]
                for r in d[1]["row"]:
                    s_ = str(r.get("DATA_STD_DE") or "")
                    pts.append({"region": "경기 " + str(r.get("MNGINST_NM") or ""), "name": r.get("PARKPLC_INSTL_PLC"), "kind": "", "cap": None,
                                "lon": f(r.get("REFINE_WGS84_LOGT")), "lat": f(r.get("REFINE_WGS84_LAT")),
                                "date": f"{s_[:4]}-{s_[4:6]}-{s_[6:8]}" if len(s_) == 8 else None, "source": "경기도 개인형이동장치 주차구역 현황"})
                if page * 1000 >= total:
                    break
                page += 1
            print(f"  pm_parking 경기도: {len(pts) - n0} points", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"  pm_parking 경기도: FAILED {e}", flush=True)
    else:
        print("  pm_parking 경기도: GYEONGGI not set", flush=True)
    if not pts:
        raise RuntimeError("no table answered")
    save_json("pm_parking.json", {"fetched": date.today().isoformat(), "points": pts})
    print(f"pm_parking: {len(pts)} points", flush=True)


def fetch_stores(key):
    """상가업소 per current 시군구 (sdsc2 storeListInDong by signguCd): raw/stores/<sgg>.json = {ym, stores: [[lon, lat,
    업종대분류코드], …]}. Continues within the shared budget; a 시군구 older than STORES_MAX_DAYS is fetched again."""
    sggs = sorted({d["sgg"] for d in json.load(open(os.path.join(RAW, "admin_dong.json"), encoding="utf-8"))["dongs"]})
    folder = os.path.join(RAW, "stores")
    os.makedirs(folder, exist_ok=True)
    old = lambda s: not os.path.exists(os.path.join(folder, f"{s}.json")) or time.time() - os.path.getmtime(os.path.join(folder, f"{s}.json")) > STORES_MAX_DAYS * 86400
    todo, done = [s for s in sggs if old(s)], 0
    for sgg in todo:
        if time.time() > DEADLINE[0]:
            break
        out, ym, page = [], "", 1
        try:
            while True:
                for attempt in range(3):
                    try:
                        d = requests.get(STORES, params={"serviceKey": key, "divId": "signguCd", "key": sgg, "numOfRows": 1000, "pageNo": page, "type": "json"},
                                         timeout=(15, 120)).json()
                        break
                    except Exception as e:  # noqa: BLE001
                        err = e
                        time.sleep(10)
                else:
                    raise RuntimeError(f"stores {sgg} page {page}: {err}")
                h = d.get("header", {})
                if h.get("resultCode") == "03":  # NODATA
                    break
                if h.get("resultCode") != "00":
                    raise RuntimeError(f"stores {sgg}: {h}")
                ym = h.get("stdrYm", ym)
                items = (d.get("body") or {}).get("items") or []
                out += [[round(float(i["lon"]), 6), round(float(i["lat"]), 6), i.get("indsLclsCd", "")] for i in items if i.get("lon") and i.get("lat")]
                if len(items) < 1000:
                    break
                page += 1
        except RuntimeError as e:
            print(f"  {e}", flush=True)
            continue
        save_json(os.path.join("stores", f"{sgg}.json"), {"ym": ym, "stores": out})
        done += 1
    print(f"stores: {len(sggs)} 시군구, fetched {done} this run, {len(todo) - done} left", flush=True)


def trips_month(key):
    """The latest month the trip-volume API has data for."""
    first = date.today().replace(day=1)
    for k in range(1, 13):
        ym = (first - timedelta(days=28 * k - 1)).strftime("%Y%m")
        if api_call(TRIPS["modes"][0], {"serviceKey": key, "pageNo": 1, "numOfRows": 1, "dataType": "JSON", "opr_ym": ym,
                                        "ctpv_cd": ROUTES_PROBE[0], "sgg_cd": ROUTES_PROBE[1]}, ym)[0]:
            return ym
    raise RuntimeError("no month in the last year has data")


def fetch_trips(key):
    """Monthly 교통카드 trips per 시군구 (국토교통부 교통수단별 이용량, 환승 이용량), summed over 법정동 and hours:
    raw/trips/<ym>/<kind>_<ctpv>_<sgg>.json = {sgg_nm, ocrn, arvl, by_mode {mode: [ocrn, arvl]}, by_user {type: ocrn}}
    (ocrn = 출발·승차 통행, arvl = 도착 통행). Runs after routes, whose 시군구 list it reuses, within the same budget."""
    days = sorted(d for d in os.listdir(os.path.join(RAW, "routes")) if os.path.exists(os.path.join(RAW, "routes", d, "areas.json")))
    if not days:
        raise RuntimeError("no 시군구 list yet (routes)")
    areas = json.load(open(os.path.join(RAW, "routes", days[-1], "areas.json"), encoding="utf-8"))
    ym = trips_month(key)
    folder = os.path.join(RAW, "trips", ym)
    todo = [(k, a) for k in TRIPS for a in areas if not os.path.exists(os.path.join(folder, f"{k}_{a[0]}_{a[1]}.json"))]
    done = 0
    for kind, (ctpv, sgg, name) in todo:
        if time.time() > DEADLINE[0]:
            break
        url, mode_field = TRIPS[kind]
        try:
            rows = every_page(lambda page: api_call(url, {"serviceKey": key, "pageNo": page, "numOfRows": 1000, "dataType": "JSON",
                                                          "opr_ym": ym, "ctpv_cd": ctpv, "sgg_cd": sgg}, f"{kind} {ym} {sgg} page {page}"))
        except RuntimeError as e:
            print(f"  trips {kind} {sgg}: {e}", flush=True)
            continue
        out = {"sgg_nm": rows[0]["sgg_nm"] if rows else name, "ocrn": 0, "arvl": 0, "by_mode": {}, "by_user": {}}
        for r in rows:
            o, a = r.get("ocrn_pasg_nope") or 0, r.get("arvl_pasg_nope") or 0
            out["ocrn"] += o
            out["arvl"] += a
            if mode_field:
                m = out["by_mode"].setdefault(r.get(mode_field) or "기타", [0, 0])
                m[0] += o
                m[1] += a
            u = r.get("users_type_nm") or "기타"
            out["by_user"][u] = out["by_user"].get(u, 0) + o
        save_json(os.path.join("trips", ym, f"{kind}_{ctpv}_{sgg}.json"), out)
        done += 1
    print(f"trips: {ym}, {len(areas)} 시군구 x {len(TRIPS)}, fetched {done} this run, {len(todo) - done} left", flush=True)


def main():
    """Fetch every source. If one fails and a copy from an earlier run is in raw/ (restored from the Actions cache),
    keep that copy and go on; stop only when a source has never been fetched."""
    key = os.environ.get("DATA_GO_KR_KEY")
    if not key:
        sys.exit("DATA_GO_KR_KEY is not set")
    os.makedirs(RAW, exist_ok=True)
    only_missing = "--only-missing" in sys.argv
    names = [a for a in sys.argv[1:] if not a.startswith("--")] or SOURCES
    failed = []
    for name in names:
        path = os.path.join(RAW, FILES.get(name, name + ".json"))
        have = os.path.exists(path)
        if have and name in FRESH_DAYS and (only_missing or time.time() - os.path.getmtime(path) < FRESH_DAYS[name] * 86400):
            continue
        if name == "routes":  # the slow APIs share one budget, counted from here
            DEADLINE[0] = time.time() + API_BUDGET_MIN * 60
        try:
            globals()[f"fetch_{name}"](key)
        except Exception as e:  # noqa: BLE001
            print(f"{name}: FAILED {e}" + (" (keeping the last copy)" if have else ""), flush=True)
            if not have and name not in OPTIONAL:
                failed.append(name)
    if failed:
        sys.exit(f"never fetched: {', '.join(failed)}")


if __name__ == "__main__":
    main()
