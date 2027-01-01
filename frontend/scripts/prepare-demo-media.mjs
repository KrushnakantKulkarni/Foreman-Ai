import { readFileSync, mkdirSync, copyFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { resolve } from 'node:path'

// Explicit local staging only: approved recordings stay outside Git.
const root = resolve(import.meta.dirname, '..')
const source = resolve(process.argv[2] || 'E:/Ai_Stuff/Foreman-AI-Media', 'Videos')
const entries = JSON.parse(readFileSync(resolve(root, 'src/components/landing/demo-media.json'), 'utf8'))
const verified = entries.map(entry => {
  const path = resolve(source, entry.filename)
  const bytes = readFileSync(path)
  if (bytes.length !== entry.bytes || createHash('sha256').update(bytes).digest('hex') !== entry.sha256) {
    throw new Error(`Approved recording changed: ${entry.filename}. Inspect and approve its new metadata before staging.`)
  }
  return { path, entry }
})
const destination = resolve(root, 'public/assets/demos')
mkdirSync(destination, { recursive: true })
for (const { path, entry } of verified) {
  copyFileSync(path, resolve(destination, entry.filename))
  console.log(`${entry.filename}: ${entry.bytes} bytes verified and staged`)
}
