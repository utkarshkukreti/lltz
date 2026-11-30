# lltz (Latitude & Longitude → Time Zone)

A high-performance, memory-efficient offline timezone lookup library for TypeScript using a custom binary format and quadtree spatial indexing.

This library uses GeoJSON data from [timezone-boundary-builder](https://github.com/evansiroky/timezone-boundary-builder).

## Features

- **Fast**: Performs **29-38 million lookups per second** (~26-35ns per op) on an Apple M4 Pro CPU.
- **Tiny Memory Footprint**: Operates directly on raw binary data (ArrayBuffer/Uint8Array). Memory usage is limited to the LLTZ binary file size (approximately **12MiB**), with no additional object overhead.
- **Zero Dependencies**: A lightweight, standalone TypeScript library with no external runtime dependencies.
- **Universal**: Runs in both server (Node.js, Bun) and client (browser) environments.
- **High Accuracy**: Validated to match [`geo-tz`](https://www.npmjs.com/package/geo-tz) results in **>99.99%** of cases.

## Performance

The `benches` directory contains performance benchmarks comparing `lltz` with `geo-tz`. These are the performance numbers obtained on Node 24.22.3 on an Apple M4 Pro CPU.

### CPU

```
$ pnpm bench lltz:all geo-tz:all
┌─────────┬─────────────────────────────────────────────┬───────────────────┬────────────────────┬────────────────────────┬────────────────────────┬─────────┐
│ (index) │ Task name                                   │ Latency avg (ns)  │ Latency med (ns)   │ Throughput avg (ops/s) │ Throughput med (ops/s) │ Samples │
├─────────┼─────────────────────────────────────────────┼───────────────────┼────────────────────┼────────────────────────┼────────────────────────┼─────────┤
│ 0       │ 'lltz: all: 1000x <random>'                 │ '34806 ± 0.24%'   │ '34000 ± 1583.0'   │ '29094 ± 0.10%'        │ '29412 ± 1375'         │ 28731   │
│ 1       │ 'lltz: all: 1000x <random> in central US'   │ '26105 ± 0.16%'   │ '25625 ± 1375.0'   │ '38755 ± 0.09%'        │ '39024 ± 2072'         │ 38307   │
│ 2       │ 'geo-tz: all: 1000x <random>'               │ '1484669 ± 5.84%' │ '1077896 ± 391876' │ '953 ± 3.71%'          │ '928 ± 350'            │ 674     │
│ 3       │ 'geo-tz: all: 1000x <random> in central US' │ '311157 ± 0.95%'  │ '302041 ± 13583'   │ '3286 ± 0.34%'         │ '3311 ± 149'           │ 3214    │
└─────────┴─────────────────────────────────────────────┴───────────────────┴────────────────────┴────────────────────────┴────────────────────────┴─────────┘
```

lltz is roughly 31x faster than geo-tz for random lookups in the entire world and 12x faster for random lookups in the central US.

### Memory

```
$ pnpm bench:memory
lltz: all
Δ time: 43.769 ms
Δ rss: 23.531 MiB
Δ heapTotal: 3.500 MiB
Δ heapUsed: 1.012 MiB
Δ external: 9.246 MiB
Δ arrayBuffers: 9.186 MiB
geo-tz: all
Δ time: 1489.973 ms
Δ rss: 1622.641 MiB
Δ heapTotal: 1563.594 MiB
Δ heapUsed: 1480.542 MiB
Δ external: -1.746 MiB
Δ arrayBuffers: -1.806 MiB
```

Loading the data from disk and then querying 1 million random points is 34x faster with lltz than with geo-tz and uses 69x less memory.

## Usage

### Installation

```bash
pnpm add lltz # or npm, yarn, bun
```

### Data

The `timezones.lltz` file included in the NPM package contains all three data variants described in the [timezone-boundary-builder README](https://github.com/evansiroky/timezone-boundary-builder#readme): `all` (`timezones.geojson`, the default, with the most comprehensive coverage), `1970` (`timezones-1970.geojson`) and `now` (`timezones-now.geojson`). Pick one when creating the lookup:

```typescript
Lltz.make('now') // lltz/server
Lltz.make(buffer, 'now') // lltz
```

### Node.js / Bun

#### Simple Usage

```typescript
import * as Lltz from 'lltz/server'

const lookup = Lltz.make() // Automatically loads the built-in timezones.lltz file
// ↳ or Lltz.make('1970')

const timezones = lookup(40.7128, -74.006) // New York
console.log(timezones) // ['America/New_York']
```

#### Manual Data Loading

To load the data yourself, for example from a custom path or a file you built with `make`, use `make` from `lltz` with the file's bytes. `make` from `lltz/server` always loads the built-in file:

```typescript
import fs from 'node:fs'

import * as Lltz from 'lltz'

const buffer = fs.readFileSync(new URL(import.meta.resolve('lltz/data/timezones.lltz')))
// ↳ or fs.readFileSync('node_modules/lltz/data/timezones.lltz')
const lookup = Lltz.make(buffer)

const timezones = lookup(40.7128, -74.006) // New York
console.log(timezones) // ['America/New_York']
```

### Browser

```typescript
import * as Lltz from 'lltz'

const response = await fetch('/path/to/timezones.lltz')
const arrayBuffer = await response.arrayBuffer()
const lookup = Lltz.make(arrayBuffer)

console.log(lookup(40.7128, -74.006)) // ['America/New_York']
```

## Architecture

### Binary Format (.lltz)

The LLTZ binary file format is designed for efficient querying on raw bytes. It consists of the following sections:

- **Header**: The first eight bytes are `LLTZ3\0\0\0`.
- **Timezone Strings**: The byte length as a `u16`, followed by the sorted timezone IDs separated by null bytes.
- **Variant Mappings**: For each variant (`all`, `1970`, `now`), a `u16` per timezone with the index of the timezone ID it maps to in that variant.
- **Grid Index**: A 180x360 grid of `u32` cells, one per 1-degree square, for O(1) access. The top 2 bits mark a cell as empty (ocean), a single timezone, a leaf or a quadtree node, and the low 30 bits hold the timezone index or the offset of the leaf or node.
- **QuadTree Nodes**: One byte of 2-bit tags for the four children, followed by bit-packed references to the non-empty ones: a timezone index for a single-timezone child, or a 24-bit offset for a leaf or node. The builder merges a subtree into one leaf when that is smaller and still cheap to decode. Identical nodes and leaves are stored once.
- **Leaves**: Up to 8 timezones and the boundary chains that cross the cell, all bit-packed. Each chain is a polyline in coordinates relative to the cell's corner, stored once with bitmasks of the timezones it bounds, so an edge between two timezones is not stored twice. Edges along the cell's border are dropped. Points are stored as zigzag-encoded second differences, written as subexponential codes with a per-chain parameter.

### Builder & Runtime

- **Builder (Python)**: Normalizes `timezone-boundary-builder` GeoJSON files to a 1,000,000 scale grid and builds a quadtree up to 4 levels deep (1/16-degree cells) under each grid cell.
- **Runtime (TypeScript)**: Performs an initial O(1) lookup using the grid. For points near boundaries, it walks the quadtree to a leaf and casts a ray against the leaf's chains as it decodes them, with no allocations. Oceans default to `Etc/GMT` offsets based on 15-degree longitude bands.

## Development

### Data Preparation

To download the latest GeoJSON data and convert it into the optimized LLTZ binary format, run:

> Requires [uv](https://docs.astral.sh/uv/) to be installed.

```bash
make -j
```

### Running Tests

Test lookup results against the `geo-tz` package:

```bash
pnpm test
```

### Benchmarks

Benchmark performance against the `geo-tz` package:

```bash
pnpm bench
```

Benchmark memory usage against the `geo-tz` package:

```bash
pnpm bench:memory
```

## License

MIT for the code, [ODbL for the data](https://github.com/evansiroky/timezone-boundary-builder).
