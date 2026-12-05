// What the Spam tab does with the reply for an uploaded file
// (POST /api/spam/upload, one entry of its "files" list).

import { formatLabel } from './fileFormat.js'

/** The reply itself when it is a spam verdict; otherwise an Error fit to show. */
export function spamFileResult(reply, fileName) {
  if (reply.error) throw new Error(reply.error)
  if (reply.kind !== 'spam') {
    // /api/spam/upload names a PE or APK `file_type`; /api/scan/upload names it `format`.
    const label = formatLabel(reply.format ?? reply.file_type)
    const article = /^[AEIOU]/.test(label) ? 'an' : 'a'
    throw new Error(`${fileName} is ${article} ${label} file; check it in the Malware tab.`)
  }
  return reply
}
