// Names for what the file scanner reports (POST /api/scan/upload). The reply's
// `format` is one of: pe, elf, macho, apk, ipa, pdf, ooxml, ole, script,
// archive, unknown.

const FORMAT_LABELS = {
  pe: 'Windows PE',
  apk: 'Android APK',
  pdf: 'PDF',
  elf: 'Linux ELF',
  macho: 'macOS Mach-O',
  ipa: 'iOS IPA',
  ooxml: 'Office document',
  ole: 'Office document (OLE)',
  script: 'Script',
  archive: 'Archive',
}

const PLATFORM_LABELS = {
  pe: 'Windows',
  apk: 'Android',
  pdf: 'PDF',
  elf: 'Linux',
  macho: 'macOS',
  ipa: 'iOS',
  ooxml: 'Office',
  ole: 'Office',
  script: 'Script',
  archive: 'Archive',
}

/** The file format in words, e.g. 'pe' -> 'Windows PE'. */
export function formatLabel(format) {
  if (!format || format === 'unknown') return 'Unknown file type'
  return FORMAT_LABELS[format] ?? String(format).toUpperCase()
}

/** The platform to record in History for a scanned file. */
export function platformLabel(format) {
  if (!format || format === 'unknown') return 'Unknown'
  return PLATFORM_LABELS[format] ?? String(format).toUpperCase()
}

/** A probability as a percentage; the scanner sends null when it could not score. */
export function percentLabel(probability) {
  if (probability === null || probability === undefined) return 'n/a'
  return `${(probability * 100).toFixed(1)}%`
}
