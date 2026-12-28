"""Build the local index from the public BBBike Moscow PBF. Build-only dependencies."""
from collections import defaultdict
import gzip
import hashlib
import json
from pathlib import Path
import sys

import osmium
from shapely.geometry import Point, Polygon, shape
from shapely.strtree import STRtree

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from pickup_districts import address_key

pbf = Path(sys.argv[1])
boundary_file = ROOT / "static/district-boundaries.json"
boundary_data = boundary_file.read_bytes()
boundaries = json.loads(boundary_data)["districts"]
names = list(boundaries)
polygons = [shape(boundaries[name]).buffer(0) for name in names]
index = STRtree(polygons)
addresses = defaultdict(set)


class AddressHandler(osmium.SimpleHandler):
    @staticmethod
    def key(tags):
        street, house = tags.get("addr:street"), tags.get("addr:housenumber")
        return address_key(f"{street}, {house}") if street and house else None

    @staticmethod
    def add(key, point):
        matches = index.query(point, predicate="within")
        # Reject address points near the simplified boundary (at least 85 m).
        district = None
        if len(matches) == 1 and polygons[matches[0]].boundary.distance(point) > 0.0014:
            district = names[matches[0]]
        addresses[key].add(district)

    def node(self, node):
        if (key := self.key(node.tags)) and node.location.valid():
            self.add(key, Point(node.location.lon, node.location.lat))

    def way(self, way):
        if not (key := self.key(way.tags)):
            return
        if not way.is_closed() or len(way.nodes) < 4 or not all(n.location.valid() for n in way.nodes):
            addresses[key].add(None)
            return
        building = Polygon([(n.location.lon, n.location.lat) for n in way.nodes]).buffer(0)
        if building.is_empty:
            addresses[key].add(None)
            return
        self.add(key, building.representative_point())

    def relation(self, relation):
        if key := self.key(relation.tags):
            addresses[key].add(None)


AddressHandler().apply_file(str(pbf), locations=True, idx="flex_mem")
resolved = {key: next(iter(values)) for key, values in addresses.items()
            if len(values) == 1 and None not in values}
ambiguous = sorted(key for key, values in addresses.items() if len(values - {None}) > 1
                   or (None in values and len(values) > 1))
with pbf.open("rb") as raw:
    digest = hashlib.file_digest(raw, "sha256").hexdigest()
output = {
    "source": "https://download.bbbike.org/osm/bbbike/Moscow/Moscow.osm.pbf",
    "source_sha256": digest,
    "boundaries_sha256": hashlib.sha256(boundary_data).hexdigest(),
    "license": "ODbL-1.0",
    "attribution": "© OpenStreetMap contributors, extract by BBBike",
    "addresses": resolved,
    "ambiguous": ambiguous,
}
encoded = json.dumps(output, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
target = ROOT / "resources/pickup/moscow_pickup_index.json.gz"
target.write_bytes(gzip.compress(encoded, compresslevel=9, mtime=0))
print(f"{len(resolved)} addresses, {len(set(resolved.values()))} districts, "
      f"{len(ambiguous)} ambiguous, {target.stat().st_size} bytes")
print("Vernadskogo 6:", resolved.get("вернадского проспект,6"))
