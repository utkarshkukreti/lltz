import assert from 'node:assert'
import fs from 'node:fs'
import test from 'node:test'

import * as Lltz from '../src/index.ts'
import * as _ from './_.ts'

const variants = ['all', '1970', 'now'] as const

const data = fs.readFileSync('data/timezones.lltz')

for (const variant of variants) {
  const get = Lltz.make(data, variant)

  const GeoTz =
    variant === 'all'
      ? await import('geo-tz/all')
      : variant === '1970'
        ? await import('geo-tz')
        : variant === 'now'
          ? await import('geo-tz/now')
          : null

  assert(GeoTz !== null)

  test(`geo-tz: ${variant} (0.125° grid)`, () => {
    const expectedMismatches = { all: 209, '1970': 208, now: 207 }[variant]
    let mismatches = 0
    for (let latitude = -90; latitude <= 90; latitude += 1 / 8) {
      for (let longitude = -180; longitude <= 180; longitude += 1 / 8) {
        const our = get(latitude, longitude).sort()
        const their = GeoTz.find(latitude, longitude).sort()
        if (
          our.length !== their.length ||
          our.some((timezone, index) => timezone !== their[index])
        ) {
          mismatches++
          // console.log(JSON.stringify({ variant, mismatches, latitude, longitude, our, their }))
        }
      }
    }
    assert.equal(mismatches, expectedMismatches)
  })

  test(`geo-tz: ${variant} (random)`, () => {
    const expectedMismatches = { all: 1, '1970': 1, now: 1 }[variant]
    const random = _.splitmix32(0)
    let mismatches = 0
    for (let i = 0; i < (180 * 8 + 1) * (360 * 8 + 1); i++) {
      const latitude = random() * 180 - 90
      const longitude = random() * 360 - 180
      const our = get(latitude, longitude).sort()
      const their = GeoTz.find(latitude, longitude).sort()
      if (our.length !== their.length || our.some((timezone, index) => timezone !== their[index])) {
        mismatches++
        // console.log(JSON.stringify({ variant, mismatches, latitude, longitude, our, their }))
      }
    }
    assert.equal(mismatches, expectedMismatches)
  })
}

test('invalid latitude or longitude', () => {
  const get = Lltz.make(data)
  for (const [latitude, longitude] of [
    [NaN, 0],
    [0, NaN],
    [-90.5, 0],
    [90.5, 0],
    [0, -180.5],
    [0, 180.5],
  ] as const) {
    assert.throws(() => get(latitude, longitude), /invalid latitude or longitude/)
  }
})
