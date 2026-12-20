export interface ExportPageSlice {
  start: number
  end: number
}

export function computeExportContentHeight(
  canvasHeight: number,
  measuredContentBottoms: readonly number[],
): number {
  const height = Math.floor(canvasHeight)
  if (!Number.isFinite(height) || height < 1) {
    throw new RangeError('Canvas height must be a positive finite pixel value')
  }

  const contentBottoms = measuredContentBottoms
    .filter(Number.isFinite)
    .map(Math.ceil)
    .filter(bottom => bottom > 0)
    .map(bottom => Math.min(bottom, height))
  return contentBottoms.length ? Math.max(...contentBottoms) : height
}

export function computeExportPageSlices(
  canvasHeight: number,
  maxPageHeight: number,
  safeBreakpoints: readonly number[],
): ExportPageSlice[] {
  const height = Math.floor(canvasHeight)
  const capacity = Math.floor(maxPageHeight)
  if (!Number.isFinite(height) || !Number.isFinite(capacity) || height < 1 || capacity < 1) {
    throw new RangeError('Canvas and page heights must be positive finite pixel values')
  }

  const breakpoints = [...new Set(safeBreakpoints
    .filter(Number.isFinite)
    .map(Math.round)
    .filter(point => point > 0 && point < height))]
    .sort((left, right) => left - right)
  const slices: ExportPageSlice[] = []
  let start = 0
  let breakpointIndex = 0

  while (start < height) {
    const limit = Math.min(start + capacity, height)
    let end = limit
    if (limit < height) {
      while (breakpointIndex < breakpoints.length && breakpoints[breakpointIndex]! <= start) breakpointIndex += 1
      let safeEnd = start
      while (breakpointIndex < breakpoints.length && breakpoints[breakpointIndex]! <= limit) {
        safeEnd = breakpoints[breakpointIndex]!
        breakpointIndex += 1
      }
      if (safeEnd > start) end = safeEnd
    }
    slices.push({ start, end })
    start = end
  }

  return slices
}
