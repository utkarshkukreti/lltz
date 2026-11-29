import collections
import concurrent.futures
import itertools
import json
import struct
from pathlib import Path

import shapely
import shapely.affinity
import tqdm
import typer

SCALE = 1_000_000

type Node = int | bytes | list[Node]


class BitWriter:
    def __init__(self) -> None:
        self.bits = 0
        self.bit_count = 0

    def write(self, value: int, width: int) -> None:
        self.bits = (self.bits << width) | value
        self.bit_count += width

    def write_subexponential(self, value: int, order: int) -> None:
        if value < (1 << order):
            self.write(value, order + 1)
        else:
            bit_length = value.bit_length() - 1
            quotient = bit_length - order + 1
            self.write(
                (((1 << quotient) - 1) << (bit_length + 1)) | (value ^ (1 << bit_length)),
                quotient + 1 + bit_length,
            )

    def to_bytes(self) -> bytes:
        padding = -self.bit_count & 7
        return (self.bits << padding).to_bytes((self.bit_count + padding) // 8)


def to_polygons(
    geometry: shapely.geometry.base.BaseGeometry,
) -> list[list[list[tuple[int, int]]]]:
    match geometry:
        case (
            shapely.geometry.GeometryCollection()
            | shapely.geometry.MultiLineString()
            | shapely.geometry.MultiPoint()
            | shapely.geometry.MultiPolygon()
        ):
            return [polygon for geometry2 in geometry.geoms for polygon in to_polygons(geometry2)]
        case shapely.geometry.Polygon():
            return [
                [
                    [(round(x), round(y)) for x, y in ring.coords][:-1]
                    for ring in [geometry.exterior, *geometry.interiors]
                ]
            ]
        case shapely.geometry.LineString() | shapely.geometry.Point():
            return [[[(round(x), round(y)) for x, y in geometry.coords]]]
        case _:
            raise TypeError(f"unknown geometry type: {type(geometry)}")


def process_longitude(
    longitude: int,
    geometries: list[shapely.geometry.base.BaseGeometry],
    indexes: list[int],
    quadtree_max_depth: int,
    timezone_bits: int,
) -> list[Node]:
    for geometry in geometries:
        shapely.prepare(geometry)
    str_tree = shapely.STRtree(geometries)

    def make_leaf(
        match_indexes: list[int],
        box: shapely.geometry.Polygon,
        x_min: int,
        y_min: int,
        width: int,
    ) -> bytes | None:
        assert len(match_indexes) <= 8
        rings = [
            (zone, [(x - x_min, y - y_min) for x, y in ring])
            for zone, index in enumerate(match_indexes)
            for polygon in to_polygons(geometries[index].intersection(box))
            for ring in polygon
        ]
        counts = collections.Counter(
            (min(a, b), max(a, b), zone)
            for zone, ring in rings
            for a, b in zip(ring[-1:] + ring[:-1], ring)
        )
        masks = collections.defaultdict(lambda: (0, 0))
        for (a, b, zone), count in counts.items():
            inside_mask, on_mask = masks[a, b]
            masks[a, b] = (inside_mask | (count % 2) << zone, on_mask | 1 << zone)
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
        count = len(match_indexes)
        coordinate_bits = width.bit_length()
        bit_writer = BitWriter()
        bit_writer.write(((count - 1) << count) | right_bottom_mask, 3 + count)
        if len(chains) == 1:
            bit_writer.write(0, 1)
        else:
            assert len(chains) < 256
            bit_writer.write(256 | len(chains), 9)
        for index in match_indexes:
            bit_writer.write(indexes[index], timezone_bits)
        for (inside_mask, on_mask), points in chains:
            assert 1 < len(points) <= 4096
            deltas = [(0, 0)] + [
                (x1 - x0, y1 - y0) for (x0, y0), (x1, y1) in itertools.pairwise(points)
            ]
            encoded = [
                (residual << 1) ^ (residual >> 31)
                for (dx0, dy0), (dx1, dy1) in itertools.pairwise(deltas)
                for residual in (dx1 - dx0, dy1 - dy0)
            ]
            order = min(
                range(16),
                key=lambda order: sum(
                    1 + order if value < (1 << order) else 2 * value.bit_length() - order
                    for value in encoded
                ),
            )
            if inside_mask != on_mask:
                bit_writer.write((inside_mask << count) | on_mask, 1 + count * 2)
            elif count > 1:
                bit_writer.write((1 << count) | on_mask, 1 + count)
            else:
                bit_writer.write(1, 1)
            is_long = len(points) > 33
            length_bits = 12 if is_long else 5
            bit_writer.write(
                (((order << 1) | is_long) << length_bits) | (len(points) - 2), 5 + length_bits
            )
            x_start, y_start = points[0]
            if x_start in (0, width):
                bit_writer.write(
                    ((4 | (x_start == width)) << coordinate_bits) | y_start, 3 + coordinate_bits
                )
            elif y_start in (0, width):
                bit_writer.write(
                    ((6 | (y_start == width)) << coordinate_bits) | x_start, 3 + coordinate_bits
                )
            else:
                bit_writer.write((x_start << coordinate_bits) | y_start, 1 + coordinate_bits * 2)
            for value in encoded:
                bit_writer.write_subexponential(value, order)
        return bit_writer.to_bytes()

    def encode(
        x_min: int,
        x_max: int,
        y_min: int,
        y_max: int,
        depth: int,
    ) -> tuple[Node, int, float]:
        box = shapely.box(x_min, y_min, x_max, y_max)
        match_indexes = sorted(map(int, str_tree.query(box, predicate="intersects")))
        if not match_indexes:
            return 0 << 30, 0, 0.0
        elif len(match_indexes) == 1 and geometries[match_indexes[0]].contains(box):
            return (1 << 30) | indexes[match_indexes[0]], 0, 0.0
        area = 0.25**depth
        if depth >= quadtree_max_depth:
            leaf = make_leaf(match_indexes, box, x_min, y_min, x_max - x_min)
            assert leaf is not None
            return leaf, len(leaf), area * len(leaf)
        x_mid = (x_min + x_max) // 2
        y_mid = (y_min + y_max) // 2
        children = [
            encode(cx_min, cx_max, cy_min, cy_max, depth + 1)
            for cx_min, cx_max, cy_min, cy_max in [
                (x_min, x_mid, y_min, y_mid),
                (x_mid, x_max, y_min, y_mid),
                (x_min, x_mid, y_mid, y_max),
                (x_mid, x_max, y_mid, y_max),
            ]
        ]
        header_bits = 8 + sum(
            0 if node == 0 else timezone_bits if isinstance(node, int) else 24
            for node, _, _ in children
        )
        header_bytes = -(-header_bits // 8)
        split_bytes = header_bytes + sum(child_bytes for _, child_bytes, _ in children)
        split_cost = area * header_bytes + sum(child_cost for _, _, child_cost in children)
        if len(match_indexes) <= 8:
            leaf = make_leaf(match_indexes, box, x_min, y_min, x_max - x_min)
            if leaf is not None:
                leaf_cost = area * len(leaf)
                if split_bytes - len(leaf) >= 12 * (leaf_cost - split_cost):
                    return leaf, len(leaf), leaf_cost
        return [node for node, _, _ in children], split_bytes, split_cost

    return [
        encode(
            longitude * SCALE,
            (longitude + 1) * SCALE,
            latitude * SCALE,
            (latitude + 1) * SCALE,
            0,
        )[0]
        for latitude in range(180)
    ]


def map_timezones(
    timezones: list[str],
    geometries: list[shapely.geometry.base.BaseGeometry],
    geojson_path: Path,
) -> list[int]:
    features = json.loads(geojson_path.read_text())["features"]
    variant_geometries = [shapely.geometry.shape(feature["geometry"]) for feature in features]
    variant_areas = shapely.area(variant_geometries)
    mapping = []
    bar = tqdm.tqdm(geometries, desc=geojson_path.name, leave=False, smoothing=0)
    for geometry in bar:
        geometry_area = geometry.area
        best_iou, best_index = 0.0, 0
        # IoU <= min(area) / max(area), so stop once no remaining variant can beat the best.
        bounds = [min(geometry_area, area) / max(geometry_area, area) for area in variant_areas]
        for bound, index in sorted(zip(bounds, range(len(bounds))), reverse=True):
            if bound <= best_iou:
                break
            if shapely.equals_exact(geometry, variant_geometries[index], 0):
                area = geometry_area
            else:
                area = geometry.intersection(variant_geometries[index]).area
            iou = area / (geometry_area + variant_areas[index] - area)
            if iou > best_iou:
                best_iou, best_index = iou, index
        assert best_iou > 0
        mapping.append(timezones.index(features[best_index]["properties"]["tzid"]))
    tqdm.tqdm.write(str(bar))
    return mapping


def main(lltz_path: Path, geojson_paths: list[Path], *, quadtree_max_depth: int = 4):
    if len(geojson_paths) != 3:
        raise typer.BadParameter("expected 3 geojson files: all, 1970 and now")
    features = sorted(
        json.loads(geojson_paths[0].read_text())["features"],
        key=lambda x: x["properties"]["tzid"],
    )
    timezones = [f["properties"]["tzid"] for f in features]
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
                bit_writer = BitWriter()
                bit_writer.write(
                    sum((child >> 30) << (index * 2) for index, child in enumerate(children)), 8
                )
                for child in children:
                    tag = child >> 30
                    if tag != 0:
                        bit_writer.write(child & ((1 << 30) - 1), timezone_bits if tag == 1 else 24)
                return (3 << 30) | store(bit_writer.to_bytes())
            case _:
                return node

    with (
        concurrent.futures.ThreadPoolExecutor() as thread_executor,
        concurrent.futures.ProcessPoolExecutor() as process_executor,
    ):
        mapping_futures = [
            thread_executor.submit(map_timezones, timezones, geometries, path)
            for path in geojson_paths[1:]
        ]
        geometries = [
            shapely.affinity.affine_transform(
                geometry, [SCALE, 0, 0, SCALE, 180 * SCALE, 90 * SCALE]
            )
            for geometry in geometries
        ]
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
    output = bytearray()
    output.extend(b"LLTZ3\x00\x00\x00")
    timezones_bytes = "\0".join(timezones).encode("utf-8")
    output.extend(struct.pack("<H", len(timezones_bytes)))
    output.extend(timezones_bytes)
    for mapping in mappings:
        output.extend(struct.pack(f"<{len(mapping)}H", *mapping))
    for row in zip(*cells):
        output.extend(struct.pack(f"<{len(row)}I", *row))
    output.extend(nodes)
    output.extend(b"\x00\x00\x00\x00")
    lltz_path.parent.mkdir(parents=True, exist_ok=True)
    lltz_path.write_bytes(output)


if __name__ == "__main__":
    typer.run(main)
