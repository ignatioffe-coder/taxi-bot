"""Build the offline pilot from a public OSM map XML extract. Requires Shapely."""
import hashlib
import json
from collections import defaultdict
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

from shapely.geometry import Point, Polygon, shape

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from pickup_districts import address_key

source = Path(sys.argv[1]).read_bytes()
bounds_file = (ROOT / "static/district-boundaries.json").read_bytes()
districts = {name: shape(geometry).buffer(0)
             for name, geometry in json.loads(bounds_file)["districts"].items()}
root = ET.fromstring(source)
nodes = {item.attrib["id"]: (float(item.attrib["lon"]), float(item.attrib["lat"])) for item in root.findall("node")}
addresses = defaultdict(set)
for item in root:
    tags = {tag.attrib["k"]: tag.attrib["v"] for tag in item.findall("tag")}
    if not tags.get("addr:street") or not tags.get("addr:housenumber"):
        continue
    key = address_key(f"{tags['addr:street']}, {tags['addr:housenumber']}")
    if not key:
        continue
    if item.tag == "node":
        point = Point(nodes[item.attrib["id"]])
    elif item.tag == "way":
        refs = [nd.attrib["ref"] for nd in item.findall("nd")]
        if len(refs) < 4 or refs[0] != refs[-1] or any(ref not in nodes for ref in refs):
            addresses[key].add(None)
            continue
        point = Polygon([nodes[ref] for ref in refs]).representative_point()
    else:
        addresses[key].add(None)
        continue
    containing = [name for name, geometry in districts.items() if geometry.contains(point)]
    # Conservative margin of at least 85 m in this part of Moscow.
    if len(containing) == 1 and districts[containing[0]].boundary.distance(point) > 0.0014:
        addresses[key].add(containing[0])
    else:
        addresses[key].add(None)
output = {key: next(iter(values)) for key, values in addresses.items() if len(values) == 1 and None not in values}
metadata = {
    "source": "https://api.openstreetmap.org/api/0.6/map?bbox=37.515,55.680,37.540,55.701",
    "license": "ODbL-1.0", "attribution": "© OpenStreetMap contributors",
    "osm_sha256": hashlib.sha256(source).hexdigest(),
    "boundaries_sha256": hashlib.sha256(bounds_file).hexdigest(),
    "bounds": root.find("bounds").attrib,
    "addresses": output,
}
(ROOT / "data/moscow_pickup_pilot.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(len(output), sorted(set(output.values())))
