import { registerHooks } from 'node:module'
import { existsSync } from 'node:fs'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { dirname, resolve as pathResolve } from 'node:path'

registerHooks({
  resolve(specifier, context, nextResolve) {
    if ((specifier.startsWith('./') || specifier.startsWith('../')) && context.parentURL?.startsWith('file:')) {
      const parentDir = dirname(fileURLToPath(context.parentURL))
      const candidate = pathResolve(parentDir, specifier)
      if (!existsSync(candidate)) {
        if (existsSync(`${candidate}.ts`)) {
          return nextResolve(pathToFileURL(`${candidate}.ts`).href, context)
        }
        if (existsSync(`${candidate}.tsx`)) {
          return nextResolve(pathToFileURL(`${candidate}.tsx`).href, context)
        }
      }
    }
    return nextResolve(specifier, context)
  },
})
