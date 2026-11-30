import assert from 'node:assert'
import fs from 'node:fs'

import { Bench } from 'tinybench'

import * as _ from '../tests/_.ts'

const libraries = ['noop', 'lltz', 'geo-tz'] as const

const variants = ['all', '1970', 'now'] as const

const bench = new Bench()

const only = process.argv.slice(2)

let seed = 0

for (const library of libraries) {
  for (const variant of variants) {
    if (library === 'noop' && variant !== 'all') continue
    if (only.length > 0 && !only.includes(`${library}:${variant}`)) continue

    const get =
      library === 'noop'
        ? (_latitude: number, _longitude: number) => {}
        : library === 'lltz'
          ? (await import('../dist/index.js')).make(fs.readFileSync('data/timezones.lltz'), variant)
          : variant === 'all'
            ? (await import('geo-tz/all')).find
            : variant === '1970'
              ? (await import('geo-tz')).find
              : variant === 'now'
                ? (await import('geo-tz/now')).find
                : null

    assert(get !== null)

    bench.add(`${library}: ${variant}: 1000x <random>`, () => {
      const random = _.splitmix32(seed++)
      for (let i = 0; i < 1000; i++) {
        const latitude = random() * 180 - 90
        const longitude = random() * 360 - 180
        get(latitude, longitude)
      }
    })

    // Latitude: 35 to 45, Longitude -85 to -115.
    bench.add(`${library}: ${variant}: 1000x <random> in central US`, () => {
      const random = _.splitmix32(seed++)
      for (let i = 0; i < 1000; i++) {
        const latitude = random() * 10 + 35
        const longitude = random() * 30 - 115
        get(latitude, longitude)
      }
    })
  }
}

await bench.run()

console.table(bench.table())
