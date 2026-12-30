import { renameSync, existsSync, writeFileSync } from 'node:fs'
import { resolve } from 'node:path'
import react from '@vitejs/plugin-react'
import { defineConfig, type Plugin } from 'vite'

const outDir = resolve(__dirname, 'dist-portfolio')

function portfolioOutputPlugin(): Plugin {
  let modules: string[] = []
  return {
    name: 'foreman-portfolio-output',
    generateBundle(_options, bundle) {
      const seen = new Set<string>()
      for (const item of Object.values(bundle)) {
        if (item.type === 'chunk') {
          for (const id of Object.keys(item.modules)) {
            seen.add(id.replace(/\\/g, '/'))
          }
        }
      }
      modules = Array.from(seen).sort()
    },
    closeBundle() {
      const srcHtml = resolve(outDir, 'portfolio.html')
      const destHtml = resolve(outDir, 'index.html')
      if (existsSync(srcHtml)) {
        renameSync(srcHtml, destHtml)
      }
      const graphPath = process.env.MODULE_GRAPH_PATH
      if (graphPath) {
        writeFileSync(graphPath, JSON.stringify({ outDir, moduleCount: modules.length, modules }, null, 2))
      }
    },
    configurePreviewServer(server) {
      server.middlewares.use((req, res, next) => {
        const rawUrl = (req.url ?? '/').split('?')[0]
        if (rawUrl === '/' || rawUrl === '/index.html') {
          return next()
        }
        if (rawUrl.startsWith('/assets/') || rawUrl === '/favicon.svg') {
          return next()
        }
        res.statusCode = 404
        res.setHeader('Content-Type', 'text/plain; charset=utf-8')
        res.end('404 Not Found')
      })
    },
  }
}

export default defineConfig({
  plugins: [react(), portfolioOutputPlugin()],
  appType: 'mpa',
  build: {
    outDir,
    emptyOutDir: true,
    rollupOptions: {
      input: resolve(__dirname, 'portfolio.html'),
    },
  },
  server: {},
  preview: {
    port: 4174,
    strictPort: true,
  },
})
