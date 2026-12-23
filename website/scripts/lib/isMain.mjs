import { realpathSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

/**
 * True when the module at `metaUrl` (its `import.meta.url`) is the program Node
 * was started with, rather than an import.
 *
 * Both sides are real paths. Node resolves symlinks when it loads the main module
 * but leaves `argv[1]` as typed, so comparing them unresolved makes a script
 * reached through a symlinked directory exit 0 having done nothing.
 */
export function isMain(metaUrl) {
  if (!process.argv[1]) return false
  let entry
  try {
    entry = realpathSync(process.argv[1])
  } catch {
    // `node -e '…' <arg>` puts an argument here, not a program path.
    return false
  }
  return entry === realpathSync(fileURLToPath(metaUrl))
}
