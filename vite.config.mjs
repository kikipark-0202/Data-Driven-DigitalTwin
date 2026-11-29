import { readFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { defineConfig, normalizePath } from 'vite'
import { parse } from 'yaml'

const prefixes = {
  colors: 'color',
  typography: 'type',
  rounded: 'radius',
  spacing: 'space',
  components: 'component',
}

function cssName(path) {
  const [section, ...parts] = path.split('.')
  const name = parts.join('-').replace(/[A-Z]/g, (letter) => `-${letter.toLowerCase()}`)
  return `--${prefixes[section]}-${name}`
}

function compileDesign(source) {
  const frontMatter = /^---\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)/.exec(source)
  if (!frontMatter) throw new Error('DESIGN.md must start with a YAML token block')
  const design = parse(frontMatter[1])
  const values = new Map()

  function collect(path, value) {
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      for (const [key, child] of Object.entries(value)) collect(`${path}.${key}`, child)
    } else if (typeof value === 'string' || typeof value === 'number') {
      values.set(path, String(value))
    } else {
      throw new Error(`DESIGN.md has an invalid value at ${path}`)
    }
  }

  for (const section of Object.keys(prefixes)) {
    const group = design?.[section]
    if (!group || typeof group !== 'object' || Array.isArray(group)) {
      throw new Error(`DESIGN.md is missing the ${section} token group`)
    }
    for (const [key, value] of Object.entries(group)) collect(`${section}.${key}`, value)
  }

  const fontParts = ['fontWeight', 'fontSize', 'lineHeight', 'fontFamily']
  for (const [role, typography] of Object.entries(design.typography)) {
    const path = `typography.${role}`
    if (fontParts.some((key) => typography[key] == null)) {
      throw new Error(`DESIGN.md is missing a font property at ${path}`)
    }
    const [weight, size, leading, family] = fontParts.map((key) => `{${path}.${key}}`)
    values.set(path, `${weight} ${size}/${leading} ${family}`)
  }

  const declarations = Array.from(values, ([path, value]) => {
    if (path.endsWith('.fontFamily')) value = value.replace("'CursorGothic'", "'CursorGothic', 'Inter Variable'")
    const cssValue = value.replace(/\{([\w.-]+)\}/g, (_, target) => {
      if (!values.has(target)) throw new Error(`DESIGN.md token ${path} refers to missing token ${target}`)
      return `var(${cssName(target)})`
    })
    return `  ${cssName(path)}: ${cssValue};`
  })

  return { css: `:root {\n${declarations.join('\n')}\n}\n`, themeColor: design.colors.canvas }
}

let root

export default defineConfig({
  plugins: [{
    name: 'design-tokens',
    enforce: 'pre',
    configResolved(config) {
      root = config.root
    },
    async transform(css, id) {
      if (id.replace(/\?direct$/, '') !== normalizePath(resolve(root, 'src/styles.css'))) return
      const designFile = resolve(root, 'DESIGN.md')
      this.addWatchFile(designFile)
      const design = compileDesign(await readFile(designFile, 'utf8'))
      return `${design.css}\n${css}`
    },
    async transformIndexHtml() {
      const design = compileDesign(await readFile(resolve(root, 'DESIGN.md'), 'utf8'))
      return [{ tag: 'meta', attrs: { name: 'theme-color', content: design.themeColor }, injectTo: 'head' }]
    },
    handleHotUpdate({ file, server }) {
      if (file !== normalizePath(resolve(root, 'DESIGN.md'))) return
      const stylesheet = normalizePath(resolve(root, 'src/styles.css'))
      for (const module of server.moduleGraph.getModulesByFile(stylesheet) ?? []) {
        server.moduleGraph.invalidateModule(module)
      }
      server.ws.send({ type: 'full-reload' })
      return []
    },
  }],
})
