"""Rebuild hot2000_stations.json and cwec2020_stations.json in this folder.

hot2000_stations: the 403 HOT2000 weather stations (NRCan HOT2000 Climate Map, one station per climate zone).
cwec2020_stations: CWEC2020 EPW locations with coordinates (climate.onebuilding.org station KML).
Run: python app/converter/data/build_weather_index.py
"""
import json
import re
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent
H2K_MAP = ("https://maps-cartes.services.geo.ca/server_serveur/rest/services/NRCan/"
           "Carte_climatique_HOT2000_Climate_Map_EN/MapServer/0/query?where=1%3D1&outFields=*&outSR=4326&f=json")
CWEC_KML = "https://climate.onebuilding.org/sources/Region4_Canada_CWEC_EPW_Processing_locations.kml"
CWEC_BASE = "https://climate.onebuilding.org/WMO_Region_4_North_and_Central_America/CAN_Canada"
UA = {"User-Agent": "osm-agent/0.1"}


def get(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
        return r.read()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    feats = json.loads(get(H2K_MAP))["features"]
    h2k = [{"name": f["attributes"]["Name"], "prov": f["attributes"]["Prov"],
            "lat": round(f["geometry"]["y"], 4), "lon": round(f["geometry"]["x"], 4),
            "hdd": f["attributes"]["HDD_Below_18C"], "heat_db": f["attributes"]["DHDBT"],
            "cool_db": f["attributes"]["DCDBT"], "cool_wb": f["attributes"]["DCWBT"]} for f in feats]
    (OUT / "hot2000_stations.json").write_text(json.dumps(sorted(h2k, key=lambda s: (s["prov"], s["name"])), indent=0))
    kml = get(CWEC_KML).decode("utf-8", "ignore")
    cwec = {}
    for pm in re.findall(r"<Placemark>(.*?)</Placemark>", kml, re.S):
        url = re.search(r"URL (https://\S+?/CAN_Canada/([A-Z]{2}_[A-Za-z_]+)/(CAN_[^/<\s]+_CWEC2020\.zip))", pm)
        xy = re.search(r"<coordinates>\s*([-\d.]+),([-\d.]+)", pm)
        hdd = re.search(r"HDD18 <b>(\d+)", pm)
        if url and xy:
            cwec[url.group(3)] = {"zip": url.group(3), "folder": url.group(2), "lat": round(float(xy.group(2)), 4),
                                  "lon": round(float(xy.group(1)), 4), "hdd": int(hdd.group(1)) if hdd else None}
    # keep only files that are actually published in the province folders
    listed = set()
    for folder in {c["folder"] for c in cwec.values()}:
        html = get(f"{CWEC_BASE}/{folder}/").decode("utf-8", "ignore")
        listed |= set(re.findall(r'href="([^"/]+_CWEC2020\.zip)"', html))
    cwec = {k: v for k, v in cwec.items() if k in listed}
    (OUT / "cwec2020_stations.json").write_text(json.dumps(sorted(cwec.values(), key=lambda s: s["zip"]), indent=0))
    print(len(h2k), "HOT2000 stations,", len(cwec), "CWEC2020 stations")


if __name__ == "__main__":
    main()
