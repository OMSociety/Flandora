import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const changelog = fileURLToPath(new URL('../../CHANGELOG.md', import.meta.url))
const versionSource = fileURLToPath(new URL('../../flandora/__init__.py', import.meta.url))
const moduleId = 'virtual:release-notes'
const resolvedId = `\0${moduleId}`

function parseRelease(block) {
  const [header, ...groups] = block.trim().split(/^### /m)
  const match = header.trim().match(/^\[(\d+\.\d+\.\d+)\] - (未发布|\d{4}-\d{2}-\d{2})$/)
  if (!match) throw new Error(`CHANGELOG.md 版本标题格式错误：${header.trim()}`)
  const [, version, date] = match
  const sections = []
  for (const group of groups) {
    const [title, ...lines] = group.trim().split('\n')
    // 每个版本先列中文分类，再列对应的英文译文。
    if (/^(Added|Changed|Deprecated|Removed|Fixed|Security)$/.test(title)) break
    if (!/^(新增|变更|废弃|移除|修复|安全)$/.test(title)) {
      throw new Error(`CHANGELOG.md ${version} 分类无效：${title}`)
    }
    const items = lines.map(line => line.trim()).filter(Boolean)
    if (!items.length || items.some(line => !line.startsWith('- '))) {
      throw new Error(`CHANGELOG.md ${version}「${title}」需要以「- 」开头的单行条目`)
    }
    sections.push({ title, items: items.map(line => line.slice(2)) })
  }
  if (!sections.length) throw new Error(`CHANGELOG.md ${version} 缺少中文条目`)
  return { version, date, sections }
}

function readReleaseNotes() {
  const source = readFileSync(versionSource, 'utf8')
  const current = source.match(/^__version__\s*=\s*"([^"]+)"/m)?.[1]
  if (!current) throw new Error('flandora/__init__.py 缺少 __version__')
  const blocks = readFileSync(changelog, 'utf8').replaceAll('\r\n', '\n').split(/^## /m).slice(1)
  const releases = blocks.filter(block => !block.startsWith('[Unreleased]\n')).map(parseRelease)
  if (releases[0]?.version !== current) {
    throw new Error(`CHANGELOG.md 首个版本必须与 flandora/__init__.py 一致：${current}`)
  }
  for (let i = 1; i < releases.length; i++) {
    const { version } = releases[i]
    if (version.localeCompare(releases[i - 1].version, 'en', { numeric: true }) >= 0) {
      throw new Error(`CHANGELOG.md 版本必须严格倒序排列：${version}`)
    }
  }
  return releases
}

export function releaseNotesPlugin() {
  return {
    name: 'flandora-release-notes',
    resolveId(id) {
      if (id === moduleId) return resolvedId
    },
    load(id) {
      if (id !== resolvedId) return
      this.addWatchFile(changelog)
      this.addWatchFile(versionSource)
      return `export default ${JSON.stringify(readReleaseNotes())}`
    },
  }
}
