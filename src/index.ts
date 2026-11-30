/**
 * The expected header for the LLTZ binary file format.
 */
const HEADER = 'LLTZ3\0\0\0'

/**
 * The data variants, in the order their timezone mappings are stored in the binary format.
 */
const VARIANTS = ['all', '1970', 'now'] as const

export type Variant = (typeof VARIANTS)[number]

/**
 * The scale factor used to convert floating-point coordinates to integers in the binary format.
 * 1 degree = 1,000,000 units.
 */
const SCALE = 1_000_000

/**
 * 'Etc/GMT' timezone IDs for UTC offsets -12 to +12, indexed by offset + 12.
 */
const ETC_GMT = Array.from({ length: 25 }, (_, index) =>
  index === 12 ? 'Etc/GMT' : index > 12 ? `Etc/GMT-${index - 12}` : `Etc/GMT+${12 - index}`,
)

/**
 * Default timezones returned when querying latitude 90 (North Pole).
 * Since lines of longitude converge at the poles, all GMT offsets are technically valid.
 */
const DEFAULT_LATITUDE_90 = [ETC_GMT[12]!, ...ETC_GMT.slice(0, 12).reverse(), ...ETC_GMT.slice(13)]

/**
 * Default timezones returned when querying longitude -180 or 180 (International Date Line).
 * Can be either GMT+12 or GMT-12.
 */
const DEFAULT_LONGITUDE_ABS_180 = [ETC_GMT[0]!, ETC_GMT[24]!]

const getWord = (dataView: DataView, bitOffset: number) =>
  dataView.getUint32(bitOffset >>> 3, false) << (bitOffset & 7)

const getWindow = (dataView: DataView, bitOffset: number, lastBitOffset: number) =>
  getWord(dataView, bitOffset) | (getWord(dataView, Math.min(bitOffset + 25, lastBitOffset)) >>> 25)

/**
 * Finds the timezones of the point (x, y) in a quadtree leaf by decoding its chains of
 * subexponential-coded coordinate deltas and casting a ray from the point in the +x direction.
 * @param dataView - The DataView of the binary data.
 * @param timezones - The timezone IDs, indexed by the timezone indexes stored in the leaf.
 * @param timezoneBits - The number of bits in each timezone index.
 * @param offset - The offset to the leaf.
 * @param x - The integer-scaled x coordinate of the point relative to the cell's base x.
 * @param y - The integer-scaled y coordinate of the point relative to the cell's base y.
 * @param width - The integer-scaled width of the cell.
 * @returns The timezone IDs of the zones the point is in or on, or null if there are none.
 */
const lookupLeaf = (
  dataView: DataView,
  timezones: string[],
  timezoneBits: number,
  offset: number,
  x: number,
  y: number,
  width: number,
): string[] | null => {
  let bitOffset = offset << 3
  let word = getWord(dataView, bitOffset)
  const count = (word >>> 29) + 1
  let inside = (word << 3) >>> (32 - count)
  const multi = (word << (3 + count)) >>> 31
  const chainsCount = multi ? (word << (4 + count)) >>> 24 : 1
  const timezoneBitOffset = bitOffset + 4 + count + (multi ? 8 : 0)
  bitOffset = timezoneBitOffset + count * timezoneBits
  const coordinateBits = 32 - Math.clz32(width)
  const rightX = width - x
  const lastBitOffset = (dataView.byteLength - 4) << 3
  let on = 0
  for (let chain = 0; chain < chainsCount; chain++) {
    word = getWord(dataView, bitOffset)
    const sameMask = word >>> 31
    const insideMask = sameMask && count === 1 ? 1 : (word << 1) >>> (32 - count)
    const onMask = sameMask ? insideMask : (word << (1 + count)) >>> (32 - count)
    bitOffset += 1 + (sameMask ? (count > 1 ? count : 0) : count << 1)
    word = getWord(dataView, bitOffset)
    const order = word >>> 28
    const orderPlus1 = order + 1
    const shortShift = 31 - order
    const isLong = (word << 4) >>> 31
    const segmentsCount = ((word << 5) >>> (isLong ? 20 : 27)) + 1
    bitOffset += isLong ? 17 : 10
    word = getWord(dataView, bitOffset)
    const onEdge = word >>> 31
    const edge = (word << 1) >>> 30
    const coordinate = (word << (onEdge ? 3 : 1)) >>> (32 - coordinateBits)
    bitOffset += (onEdge ? 3 : 1) + coordinateBits
    let xPrevious = (onEdge && edge < 2 ? edge * width : coordinate) - x
    let yPrevious = (edge < 2 ? coordinate : (edge - 2) * width) - y
    if (!onEdge) {
      yPrevious = (getWord(dataView, bitOffset) >>> (32 - coordinateBits)) - y
      bitOffset += coordinateBits
    }
    let dx = 0
    let dy = 0
    let odd = xPrevious === rightX && yPrevious > -y && yPrevious <= 0
    let isOn = false
    let window = getWindow(dataView, bitOffset, lastBitOffset)
    for (let i = 0; i < segmentsCount; i++) {
      for (let axis = 0; axis < 2; axis++) {
        const next = getWord(dataView, Math.min(bitOffset + 32, lastBitOffset))
        const quotient = Math.clz32(~window)
        const isLarge = window >>> 31
        const totalBits = orderPlus1 - isLarge + (quotient << 1)
        const payload = (window << quotient) | ((next >>> 1) >>> (31 - quotient))
        const encoded = (payload | (window & 0x80000000)) >>> (shortShift - quotient + isLarge)
        bitOffset += totalBits
        window =
          totalBits <= 25
            ? (window << totalBits) | (next >>> (32 - totalBits))
            : getWindow(dataView, bitOffset, lastBitOffset)
        if (axis === 0) dx += (encoded >>> 1) ^ -(encoded & 1)
        else dy += (encoded >>> 1) ^ -(encoded & 1)
      }
      const xCurrent = xPrevious + dx
      const yCurrent = yPrevious + dy
      if (yPrevious < 0 ? yCurrent >= 0 : yPrevious > 0 ? yCurrent <= 0 : true) {
        if (xPrevious > 0 && xCurrent > 0) {
          if (yCurrent > 0 !== yPrevious > 0) odd = !odd
        } else if (xPrevious >= 0 || xCurrent >= 0) {
          const crossProduct = dy * xPrevious - dx * yPrevious
          if (crossProduct === 0) isOn = true
          else if (yCurrent > 0 !== yPrevious > 0 && dy > 0 === crossProduct > 0) odd = !odd
        }
      }
      xPrevious = xCurrent
      yPrevious = yCurrent
    }
    if (xPrevious === rightX && yPrevious > -y && yPrevious <= 0) odd = !odd
    if (isOn) on |= onMask
    else if (odd) inside ^= insideMask
  }
  const active = inside | on
  if (active === 0) return null
  if ((active & (active - 1)) === 0) {
    const indexBitOffset = timezoneBitOffset + (31 - Math.clz32(active)) * timezoneBits
    return [timezones[getWord(dataView, indexBitOffset) >>> (32 - timezoneBits)]!]
  }
  const output: string[] = []
  for (let i = 0; i < count; i++) {
    if ((active >> i) & 1) {
      const indexBitOffset = timezoneBitOffset + i * timezoneBits
      const timezone = timezones[getWord(dataView, indexBitOffset) >>> (32 - timezoneBits)]!
      if (!output.includes(timezone)) output.push(timezone)
    }
  }
  return output
}

export type Lookup =
  /**
   * Returns an array of timezone IDs for the given latitude and longitude.
   * @param latitude - The latitude of the point in degrees (-90 to 90).
   * @param longitude - The longitude of the point in degrees (-180 to 180).
   * @throws An error if the latitude or longitude is out of range.
   * @returns An array of timezone IDs. For points in unmapped areas (e.g., oceans), returns
   * 'Etc/GMT'-based timezones.
   */
  (latitude: number, longitude: number) => string[]

/**
 * Creates a timezone lookup function from the provided binary data.
 *
 * @param arrayBufferOrUint8Array - The binary data containing the timezone database (LLTZ format).
 * @param variant - The data variant to use: 'all' (default), '1970' or 'now'.
 * @returns {Lookup} A timezone lookup function.
 * @throws An error if the binary data or the variant is invalid.
 */
export const make = (
  arrayBufferOrUint8Array: ArrayBuffer | Uint8Array,
  variant: Variant = 'all',
): Lookup => {
  const bytes = ArrayBuffer.isView(arrayBufferOrUint8Array)
    ? arrayBufferOrUint8Array
    : new Uint8Array(arrayBufferOrUint8Array)
  const dataView = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
  const decoder = new TextDecoder()
  if (decoder.decode(bytes.subarray(0, HEADER.length)) !== HEADER)
    throw new Error(`invalid file format: missing header ${JSON.stringify(HEADER)}`)
  const timezonesLength = dataView.getUint16(HEADER.length, true)
  const namesOffset = HEADER.length + 2
  const names = decoder
    .decode(bytes.subarray(namesOffset, namesOffset + timezonesLength))
    .split('\0')
  const mappingsOffset = namesOffset + timezonesLength
  const variantIndex = VARIANTS.indexOf(variant)
  if (variantIndex === -1)
    throw new Error(
      `invalid variant: ${typeof variant === 'string' ? JSON.stringify(variant) : typeof variant}`,
    )
  const mappingOffset = mappingsOffset + variantIndex * names.length * 2
  const timezones = names.map(
    (_, index) => names[dataView.getUint16(mappingOffset + index * 2, true)]!,
  )
  const offsetsOffset = mappingsOffset + VARIANTS.length * names.length * 2
  const baseOffset = offsetsOffset + 180 * 360 * 4
  const timezoneBits = Math.max(1, 32 - Math.clz32(names.length - 1))
  // Bit offsets of child references in a node, indexed by (tags << 2) | quadtreeIndex.
  const childBitOffsets = new Uint16Array(1024)
  for (let index = 1; index < 1024; index++) {
    const previousTag = (index >>> ((index & 3) << 1)) & 3
    if ((index & 3) !== 0)
      childBitOffsets[index] =
        childBitOffsets[index - 1]! +
        (previousTag === 0 ? 0 : previousTag === 1 ? timezoneBits : 24)
  }
  const zones = [...timezones, ...ETC_GMT]
  const lookupSlow = (latitude: number, longitude: number, value: number): string[] => {
    let tag = value >>> 30
    if (tag !== 0) {
      const latitudeIndex = Math.min((latitude + 90) | 0, 179)
      const longitudeIndex = Math.min((longitude + 180) | 0, 359)
      const latitudeInteger = ((latitude + 90) * SCALE + 0.5) | 0
      const longitudeInteger = ((longitude + 180) * SCALE + 0.5) | 0
      let xMin = longitudeIndex * SCALE
      let yMin = latitudeIndex * SCALE
      let size = SCALE
      const latitudeOverflows = latitudeInteger >= yMin + SCALE && latitudeIndex < 179
      const longitudeOverflows = longitudeInteger >= xMin + SCALE && longitudeIndex < 359
      if (latitudeOverflows || longitudeOverflows)
        return lookup(
          latitudeOverflows ? latitudeInteger / SCALE - 90 : latitude,
          longitudeOverflows ? longitudeInteger / SCALE - 180 : longitude,
        )
      let nodeOffset = baseOffset + (value & ((1 << 30) - 1))
      while (tag === 3) {
        const half = size >> 1
        const top = (yMin + half - latitudeInteger - 1) >>> 31
        const right = (xMin + half - longitudeInteger - 1) >>> 31
        const quadtreeIndex = (top << 1) | right
        const tags = bytes[nodeOffset]!
        tag = (tags >>> (quadtreeIndex << 1)) & 3
        if (tag !== 0) {
          const bitOffset = ((nodeOffset + 1) << 3) + childBitOffsets[(tags << 2) | quadtreeIndex]!
          const word = getWord(dataView, bitOffset)
          if (tag === 1) return [timezones[word >>> (32 - timezoneBits)]!]
          nodeOffset = baseOffset + (word >>> 8)
        }
        yMin += half & -top
        xMin += half & -right
        size = half
      }
      if (tag === 2) {
        const result = lookupLeaf(
          dataView,
          timezones,
          timezoneBits,
          nodeOffset,
          longitudeInteger - xMin,
          latitudeInteger - yMin,
          size,
        )
        if (result !== null) return result
      }
    }
    if (latitude === 90) return DEFAULT_LATITUDE_90.slice()
    if (longitude === -180 || longitude === 180) return DEFAULT_LONGITUDE_ABS_180.slice()
    const min = Math.ceil(longitude / 15 - 0.5)
    const max = Math.floor(longitude / 15 + 0.5)
    return min === max ? [ETC_GMT[min + 12]!] : ETC_GMT.slice(min + 12, max + 13)
  }
  const lookup = (latitude: number, longitude: number): string[] => {
    if (!(latitude >= -90 && latitude <= 90 && longitude >= -180 && longitude <= 180))
      throw new Error(`invalid latitude or longitude: ${latitude}, ${longitude}`)
    const cellIndex =
      Math.min((latitude + 90) | 0, 179) * 360 + Math.min((longitude + 180) | 0, 359)
    const value = dataView.getUint32(offsetsOffset + cellIndex * 4, true)
    const tag = value >>> 30
    if (tag > 1) return lookupSlow(latitude, longitude, value)
    const band = Math.floor(longitude / 15 + 0.5)
    const isEdge = latitude === 90 || Math.abs(longitude) === 180
    if ((isEdge || Math.ceil(longitude / 15 - 0.5) !== band) && tag === 0)
      return lookupSlow(latitude, longitude, value)
    return [zones[(value & ((1 << 30) - 1) & -tag) | ((names.length + 12 + band) & (tag - 1))]!]
  }
  return lookup
}
