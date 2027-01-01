import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import ts from 'typescript'
import { PROJECT_DEMOS } from '../src/components/landing/demos.ts'
import { BUILDER_PROFILE, confirmedProfileLinks } from '../src/components/landing/builderProfile.ts'

const jsx = {
  jsx: (type, props) => ({ type, props: props ?? {} }),
  jsxs: (type, props) => ({ type, props: props ?? {} }),
  Fragment: Symbol('Fragment'),
}

const iconStub = new Proxy({}, { get: (_target, prop) => (props) => ({ type: `icon:${String(prop)}`, props: props ?? {} }) })

function loadComponent(relPath, extraImports = {}) {
  const source = readFileSync(new URL(relPath, import.meta.url), 'utf8')
  const code = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText
  const imports = {
    'react/jsx-runtime': jsx,
    'lucide-react': iconStub,
    './IndustrialLanding.css': {},
    '../../assets/profile/krushnakant-kulkarni.webp': { __esModule: true, default: '/assets/krushnakant-kulkarni.webp' },
    './demos': { PROJECT_DEMOS },
    './builderProfile': { BUILDER_PROFILE, confirmedProfileLinks },
    './DemoRequestForm': { __esModule: true, default: () => jsx.jsx('form', { 'aria-label': 'Request a demo', children: 'Request Demo' }) },
    'react-router-dom': { Link: ({ to, children, ...rest }) => ({ type: 'router-link', props: { to, children, ...rest } }) },
    ...extraImports,
  }
  const exports = {}
  vm.runInNewContext(code, {
    exports,
    require: (name) => {
      if (!(name in imports)) throw new Error(`Unexpected import: ${name}`)
      return imports[name]
    },
  })
  return exports.default
}

function collectNodes(node, out = []) {
  if (node == null || typeof node === 'boolean') return out
  if (Array.isArray(node)) {
    for (const child of node) collectNodes(child, out)
    return out
  }
  if (typeof node === 'object' && 'type' in node) {
    out.push(node)
    if (typeof node.type === 'function') {
      collectNodes(node.type(node.props ?? {}), out)
    } else {
      collectNodes(node.props?.children, out)
    }
  }
  return out
}

function collectText(node) {
  if (node == null || typeof node === 'boolean') return ''
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (Array.isArray(node)) return node.map(collectText).join(' ')
  if (typeof node === 'object' && 'type' in node) {
    if (typeof node.type === 'function') return collectText(node.type(node.props ?? {}))
    return collectText(node.props?.children)
  }
  return ''
}

test('project demos preserve order with approved recordings, posters and accessible playback', () => {
  assert.deepEqual(PROJECT_DEMOS.map(d => [d.title, d.duration]), [
    ['Project overview', '7:30'], ['Governed execution', '4:46'], ['Knowledge base & RAG', '4:45'],
  ])
  const tree = loadComponent('../src/components/landing/DemosSection.tsx')()
  const nodes = collectNodes(tree)
  assert.equal(nodes.filter(n => n.type === 'article').length, 3)
  assert.doesNotMatch(collectText(tree), /Upcoming/)
  assert.match(collectText(tree), /verified backend execution/)
  const players = nodes.filter(n => n.type === 'video')
  assert.equal(players.length, 3)
  players.forEach((player, i) => {
    const demo = PROJECT_DEMOS[i]
    assert.equal(player.props.src, demo.videoUrl)
    assert.equal(player.props.poster, demo.thumbnailUrl)
    assert.equal(player.props.controls, true)
    assert.equal(player.props.playsInline, true)
    assert.equal(player.props.preload, 'none')
    assert.ok(!player.props.autoPlay)
    assert.ok(!player.props.muted)
    assert.equal(player.props['aria-labelledby'], `demo-${demo.id}-title`)
    const track = collectNodes(player).find(n => n.type === 'track')
    assert.equal(track.props.src, demo.transcriptUrl)
    assert.equal(track.props.kind, 'captions')
    assert.equal(track.props.srcLang, 'en')
    assert.equal(track.props.default, true)
    for (const url of [demo.thumbnailUrl, demo.transcriptUrl]) {
      const asset = readFileSync(new URL('../public' + url, import.meta.url))
      assert.ok(asset.length > 0)
      if (url.endsWith('.vtt')) assert.match(asset.toString('utf8'), /^WEBVTT\n/)
    }
    const links = nodes.filter(n => n.type === 'a')
    assert.ok(links.some(n => n.props.href === demo.videoUrl))
    assert.ok(links.some(n => n.props.href === demo.transcriptUrl))
  })
})

test('builder profile exposes only confirmed links with safe external attributes', () => {
  assert.equal(BUILDER_PROFILE.initials, 'KK')
  assert.equal(BUILDER_PROFILE.name, 'Krushnakant Kulkarni')
  assert.equal(BUILDER_PROFILE.title, 'Backend & GenAI Developer')
  assert.match(BUILDER_PROFILE.description, /Creator of Foreman AI\./)

  const links = confirmedProfileLinks()
  assert.deepEqual(
    links.map((l) => l.key),
    ['github', 'repository', 'contact'],
  )
  for (const key of ['portfolio', 'linkedin', 'resume']) {
    assert.equal(BUILDER_PROFILE.destinations[key], null)
    assert.equal(links.some((l) => l.key === key), false)
  }

  const BuilderSection = loadComponent('../src/components/landing/BuilderSection.tsx')
  const tree = BuilderSection()
  const portraits = collectNodes(tree).filter((n) => n.type === 'img')
  assert.equal(portraits.length, 1)
  assert.equal(portraits[0].props.src, '/assets/krushnakant-kulkarni.webp')
  assert.equal(portraits[0].props.alt, 'Krushnakant Kulkarni')
  assert.notEqual(portraits[0].props['aria-hidden'], true)
  assert.equal(portraits[0].props.width, portraits[0].props.height)
  assert.doesNotMatch(collectText(tree), /\bKK\b/)
  const anchors = collectNodes(tree).filter((n) => n.type === 'a')
  assert.equal(anchors.length, 3)
  for (const anchor of anchors) {
    if (anchor.props.href.startsWith('https://')) {
      assert.equal(anchor.props.target, '_blank')
      assert.equal(anchor.props.rel, 'noopener noreferrer')
    } else {
      assert.match(anchor.props.href, /^mailto:/)
    }
  }
})

test('portfolio navbar adds Demos and Builder without exposing private routes', () => {
  const IndustrialNavbar = loadComponent('../src/components/landing/IndustrialNavbar.tsx')
  const portfolioNodes = collectNodes(IndustrialNavbar({ portfolioMode: true }))
  const hrefs = portfolioNodes.filter((n) => n.type === 'a').map((n) => n.props.href)
  const routerLinks = portfolioNodes.filter((n) => n.type === 'router-link').map((n) => n.props.to)
  assert.equal(routerLinks.length, 0)
  for (const expected of ['#playground', '#context', '#architecture', '#demos', '#builder', '#request-demo']) {
    assert.equal(hrefs.includes(expected), true, `Expected ${expected} in portfolio navbar`)
  }
  for (const forbidden of ['/login', '/register', '/account', '/workspace']) {
    assert.equal(hrefs.includes(forbidden), false, `Did not expect ${forbidden} in portfolio navbar`)
  }

  const appNodes = collectNodes(IndustrialNavbar({ portfolioMode: false }))
  const appRoutes = appNodes.filter((n) => n.type === 'router-link').map((n) => n.props.to)
  assert.equal(appRoutes.includes('/login'), true)
  assert.equal(appRoutes.includes('/register'), true)
  assert.equal(appRoutes.includes('/request-demo'), true)
  assert.equal(appRoutes.includes('/account'), true)
})

test('portfolio closing CTA and footer preserve isolated public behavior and default app CTA', () => {
  const ClosingCTA = loadComponent('../src/components/landing/ClosingCTA.tsx')
  const portfolioCta = ClosingCTA({ portfolioMode: true })
  const portfolioText = collectText(portfolioCta)
  assert.match(portfolioText, /Experience Foreman AI\./)
  assert.match(portfolioText, /Request access to the interactive platform\./)
  assert.match(portfolioText, /Request Demo/)
  assert.match(portfolioText, /Browser simulations on this page are illustrative/)
  assert.match(portfolioText, /Real governed execution runs only on the private platform/)
  assert.match(portfolioText, /approved testers should use the private application link/i)
  const ctaLink = collectNodes(portfolioCta).find((n) => n.type === 'a')
  assert.equal(collectNodes(portfolioCta).filter(n => n.type === 'form').length, 1)
  assert.equal(ctaLink?.props.href, BUILDER_PROFILE.requestDemoHref)

  const defaultCta = ClosingCTA({ portfolioMode: false })
  assert.match(collectText(defaultCta), /Give your agents a foreman\./)

  const IndustrialFooter = loadComponent('../src/components/landing/IndustrialFooter.tsx')
  const footerTree = IndustrialFooter({ portfolioMode: true })
  const footerNodes = collectNodes(footerTree)
  assert.match(collectText(footerTree), /Browser simulations only; no live backend actions\./)
  assert.equal(footerNodes.filter((n) => n.type === 'router-link').length, 0)
  const footerHrefs = footerNodes.filter((n) => n.type === 'a').map((n) => n.props.href)
  assert.equal(footerHrefs.includes('#demos'), true)
  assert.equal(footerHrefs.includes('#builder'), true)
  assert.equal(footerHrefs.includes('https://github.com/KrushnakantKulkarni'), true)
  assert.equal(footerHrefs.includes('https://github.com/KrushnakantKulkarni/Foreman-Ai'), true)
})
