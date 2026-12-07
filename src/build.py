import collections
import concurrent.futures
import itertools
import json
import struct
from pathlib import Path

import shapely
import tqdm
import typer

SCALE = 1_000_000

type Node = int | bytes | list[Node]


def bits(value: int, width: int) -> str:
    return f"{value:0{width}b}"


def pack(fields: list[str]) -> bytes:
    joined = "".join(fields)
    return int(joined + "0" * (-len(joined) % 8), 2).to_bytes(-(-len(joined) // 8))


def subexponential(value: int, order: int) -> str:
    if value < 1 << order:
        return bits(value, order + 1)
    return "1" * (value.bit_length() - order) + "0" + f"{value:b}"[1:]


def to_rings(geometry: shapely.geometry.base.BaseGeometry) -> list[list[tuple[int, int]]]:
    if hasattr(geometry, "geoms"):
        return [ring for part in geometry.geoms for ring in to_rings(part)]
    if isinstance(geometry, shapely.geometry.Polygon):
        return [to_rings(ring)[0][:-1] for ring in [geometry.exterior, *geometry.interiors]]
    return [[(round(x), round(y)) for x, y in geometry.coords]]


def process_longitude(
    longitude: int,
    geometries: list[shapely.geometry.base.BaseGeometry],
    indexes: list[int],
    quadtree_max_depth: int,
    timezone_bits: int,
) -> list[Node]:
    shapely.prepare(geometries)
    str_tree = shapely.STRtree(geometries)

    def make_leaf(
        clipped: list[tuple[int, shapely.geometry.base.BaseGeometry]],
        x_min: int,
        y_min: int,
        width: int,
    ) -> bytes | None:
        assert len(clipped) <= 8
        rings = [
            (zone, [(x - x_min, y - y_min) for x, y in ring])
            for zone, (_, geometry) in enumerate(clipped)
            for ring in to_rings(geometry)
        ]
        masks = collections.defaultdict(lambda: (0, 0))
        for zone, ring in rings:
            for a, b in zip(ring[-1:] + ring[:-1], ring):
                inside_mask, on_mask = masks[min(a, b), max(a, b)]
                masks[min(a, b), max(a, b)] = (inside_mask ^ 1 << zone, on_mask | 1 << zone)
        right_bottom_mask = 0
        for (a, b), (inside_mask, _) in masks.items():
            if a[0] == b[0] == width and min(a[1], b[1]) == 0 and max(a[1], b[1]) > 0:
                right_bottom_mask ^= inside_mask
        chains = []
        for _, ring in rings:
            start = len(chains)
            for a, b in zip(ring[-1:] + ring[:-1], ring):
                mask = masks.pop((min(a, b), max(a, b)), None)
                if mask is None:
                    continue
                inside_mask, on_mask = mask
                is_box_edge = a != b and (a[0] == b[0] in (0, width) or a[1] == b[1] in (0, width))
                if is_box_edge and inside_mask == on_mask:
                    continue
                mask = (0, on_mask) if (is_box_edge or a == b) else (inside_mask, on_mask)
                if len(chains) > start and chains[-1][0] == mask and chains[-1][1][-1] == a:
                    chains[-1][1].append(b)
                else:
                    chains.append((mask, [a, b]))
            if (
                len(chains) - start > 1
                and chains[-1][0] == chains[start][0]
                and chains[-1][1][-1] == chains[start][1][0]
            ):
                mask, points = chains.pop()
                chains[start] = (mask, points + chains[start][1][1:])
        if len(chains) >= 256 or any(len(points) > 4096 for _, points in chains):
            return None
        count = len(clipped)
        coordinate_bits = width.bit_length()
        fields = [bits(count - 1, 3), bits(right_bottom_mask, count)]
        fields.append("0" if len(chains) == 1 else "1" + bits(len(chains), 8))
        fields += [bits(indexes[index], timezone_bits) for index, _ in clipped]
        for (inside_mask, on_mask), points in chains:
            deltas = [(0, 0)] + [
                (x1 - x0, y1 - y0) for (x0, y0), (x1, y1) in itertools.pairwise(points)
            ]
            encoded = [
                (residual << 1) ^ (residual >> 31)
                for (dx0, dy0), (dx1, dy1) in itertools.pairwise(deltas)
                for residual in (dx1 - dx0, dy1 - dy0)
            ]
            counts = collections.Counter(map(int.bit_length, encoded)).items()
            order = min(
                range(16),
                key=lambda order: sum(
                    count * (1 + order if length <= order else 2 * length - order)
                    for length, count in counts
                ),
            )
            if inside_mask != on_mask:
                fields.append("0" + bits(inside_mask, count) + bits(on_mask, count))
            else:
                fields.append("1" + (bits(on_mask, count) if count > 1 else ""))
            is_long = len(points) > 33
            fields += [
                bits(order, 4),
                bits(is_long, 1),
                bits(len(points) - 2, 12 if is_long else 5),
            ]
            x_start, y_start = points[0]
            if x_start in (0, width):
                fields.append("10" + bits(x_start == width, 1) + bits(y_start, coordinate_bits))
            elif y_start in (0, width):
                fields.append("11" + bits(y_start == width, 1) + bits(x_start, coordinate_bits))
            else:
                fields.append("0" + bits(x_start, coordinate_bits) + bits(y_start, coordinate_bits))
            fields += [subexponential(value, order) for value in encoded]
        return pack(fields)

    def encode(
        x_min: int,
        y_min: int,
        width: int,
        depth: int,
        candidates: list[tuple[int, shapely.geometry.base.BaseGeometry]] | None = None,
    ) -> tuple[Node, int, float]:
        box = shapely.box(x_min, y_min, x_min + width, y_min + width)
        matches = (
            [
                (index, geometries[index])
                for index in sorted(map(int, str_tree.query(box, predicate="intersects")))
            ]
            if candidates is None
            else [(index, geometry) for index, geometry in candidates if geometry.intersects(box)]
        )
        if not matches:
            return 0 << 30, 0, 0.0
        elif len(matches) == 1 and matches[0][1].contains(box):
            return (1 << 30) | indexes[matches[0][0]], 0, 0.0
        clipped = [(index, geometry.intersection(box)) for index, geometry in matches]
        area = 0.25**depth
        if depth >= quadtree_max_depth:
            leaf = make_leaf(clipped, x_min, y_min, width)
            assert leaf is not None
            return leaf, len(leaf), area * len(leaf)
        half = width // 2
        children = [
            encode(x_min + dx, y_min + dy, half, depth + 1, clipped)
            for dy in (0, half)
            for dx in (0, half)
        ]
        nodes, sizes, costs = zip(*children)
        header_bits = sum(
            timezone_bits if isinstance(node, int) else 24 for node in nodes if node != 0
        )
        header_bytes = 1 + (header_bits + 7) // 8
        split_bytes = header_bytes + sum(sizes)
        split_cost = area * header_bytes + sum(costs)
        max_leaf_bytes = (split_bytes + 12 * split_cost) / (1 + 12 * area)
        if len(clipped) <= 8 and sum(sizes) - max_leaf_bytes <= 128:
            leaf = make_leaf(clipped, x_min, y_min, width)
            if leaf is not None and split_bytes - len(leaf) >= 12 * (area * len(leaf) - split_cost):
                return leaf, len(leaf), area * len(leaf)
        return list(nodes), split_bytes, split_cost

    return [encode(longitude * SCALE, latitude * SCALE, SCALE, 0)[0] for latitude in range(180)]


def map_timezones(
    timezones: list[str],
    geometries: list[shapely.geometry.base.BaseGeometry],
    geojson_path: Path,
) -> list[int]:
    features = json.loads(geojson_path.read_text())["features"]
    variant_geometries = [shapely.geometry.shape(feature["geometry"]) for feature in features]
    variant_areas = shapely.area(variant_geometries)
    variant_tree = shapely.STRtree(variant_geometries)
    variant_indexes = {
        feature["properties"]["tzid"]: index for index, feature in enumerate(features)
    }
    exact = {
        index: variant_index
        for index, (timezone, geometry) in enumerate(zip(timezones, geometries))
        if (variant_index := variant_indexes.get(timezone)) is not None
        and shapely.equals_exact(geometry, variant_geometries[variant_index], 0)
    }
    pending = [index for index in range(len(geometries)) if index not in exact]
    covered: dict[int, list[int]] = collections.defaultdict(list)
    if pending:
        for query_index, match_index in zip(
            *variant_tree.query(
                [geometries[index] for index in pending], predicate="covered_by"
            ).tolist()
        ):
            covered[pending[query_index]].append(match_index)
    mapping = []
    bar = tqdm.tqdm(list(enumerate(geometries)), desc=geojson_path.name, leave=False, smoothing=0)
    for index, geometry in bar:
        if index in exact:
            best_index = exact[index]
        elif candidates := covered[index]:
            best_index = min(candidates, key=variant_areas.__getitem__)
        else:
            geometry_area = geometry.area
            best_iou, best_index = max(
                (
                    (area := geometry.intersection(variant_geometries[candidate]).area)
                    / (geometry_area + variant_areas[candidate] - area),
                    candidate,
                )
                for candidate in map(int, variant_tree.query(geometry, predicate="intersects"))
            )
            assert best_iou > 0
        mapping.append(timezones.index(features[best_index]["properties"]["tzid"]))
    tqdm.tqdm.write(str(bar))
    return mapping


def main(lltz_path: Path, geojson_directory_path: Path, *, quadtree_max_depth: int = 4):
    geojson_paths = [
        geojson_directory_path / f"{name}.geojson"
        for name in ("timezones", "timezones-1970", "timezones-now")
    ]
    features = sorted(
        json.loads(geojson_paths[0].read_text())["features"],
        key=lambda feature: feature["properties"]["tzid"],
    )
    timezones = [feature["properties"]["tzid"] for feature in features]
    timezone_bits = max(1, (len(timezones) - 1).bit_length())
    geometries = [shapely.geometry.shape(feature["geometry"]) for feature in features]
    nodes = bytearray()
    nodes_offsets: dict[bytes, int] = {}

    def store(buffer: bytes) -> int:
        if buffer not in nodes_offsets:
            assert len(nodes) < 1 << 24
            nodes_offsets[buffer] = len(nodes)
            nodes.extend(buffer)
        return nodes_offsets[buffer]

    def resolve(node: Node) -> int:
        match node:
            case bytes():
                return (2 << 30) | store(node)
            case list():
                children = [resolve(child) for child in node]
                fields = [bits(child >> 30, 2) for child in reversed(children)]
                fields += [
                    bits(child & ((1 << 30) - 1), timezone_bits if child >> 30 == 1 else 24)
                    for child in children
                    if child >> 30 != 0
                ]
                return (3 << 30) | store(pack(fields))
            case _:
                return node

    with concurrent.futures.ProcessPoolExecutor() as process_executor:
        mapping_futures = [
            process_executor.submit(map_timezones, timezones, geometries, path)
            for path in geojson_paths[1:]
        ]
        geometries = list(
            shapely.transform(geometries, lambda points: points * SCALE + [180 * SCALE, 90 * SCALE])
        )
        str_tree = shapely.STRtree(geometries)
        cells = []
        for longitude in range(360):
            box = shapely.box(
                longitude * SCALE - 1, 0 * SCALE - 1, (longitude + 1) * SCALE + 1, 180 * SCALE + 1
            )
            indexes = sorted(map(int, str_tree.query(box, predicate="intersects")))
            cells.append(
                process_executor.submit(
                    process_longitude,
                    longitude,
                    [geometries[index].intersection(box) for index in indexes],
                    indexes,
                    quadtree_max_depth,
                    timezone_bits,
                )
            )
        bar = tqdm.tqdm(cells, desc=geojson_paths[0].name, leave=False, smoothing=0)
        cells = [[resolve(node) for node in cell.result()] for cell in bar]
        tqdm.tqdm.write(str(bar))
        mappings = [list(range(len(timezones))), *(future.result() for future in mapping_futures)]
    timezones_bytes = "\0".join(timezones).encode()
    header = b"LLTZ3\0\0\0" + struct.pack("<H", len(timezones_bytes)) + timezones_bytes
    mappings_bytes = b"".join(struct.pack(f"<{len(mapping)}H", *mapping) for mapping in mappings)
    offsets_bytes = b"".join(struct.pack(f"<{len(row)}I", *row) for row in zip(*cells))
    lltz_path.parent.mkdir(parents=True, exist_ok=True)
    lltz_path.write_bytes(header + mappings_bytes + offsets_bytes + nodes + bytes(4))


if __name__ == "__main__":
    typer.run(main)
