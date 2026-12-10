const PROBE_OUT = HASH
const branchArtifacts = (v) => {
  if (v === null || typeof v !== 'object') return []
  const out = []
  if (typeof v.file === 'string' && v.file.trim()) out.push(v.file.split('|', 1)[0].trim())
  for (const f of Array.isArray(v.files) ? v.files : []) {
    if (typeof f === 'string' && f.trim()) out.push(f.split('|', 1)[0].trim())
  }
  return out.filter(Boolean)
}
const probeBranchFiles = async (paths, phaseName = '取证') => {
  const entries = paths.map((p) => (Array.isArray(p) ? p : [p, 1]))
  const r = await agent(
    `只读核验以下支线产物文件是否存在、非空白且达到字节数下限（仅执行读取命令，保持文件不变）。逐个执行 bash：f='<路径>'；n=<字节数下限>；test -e "$f" && [ "$(wc -c < "$f")" -ge "$n" ] && [ -n "$(tr -d '[:space:]' < "$f")" ] && echo "$f|ok" || echo "$f|missing"。返回 files 字符串数组，每项为上述命令的原样输出（<路径>|ok 或 <路径>|missing）：\n${entries.map(([p, min]) => `- ${p}（至少 ${min} 字节）`).join('\n')}`,
    { agentType: 'dalton-evidence', label: '支线核验', phase: phaseName, schema: PROBE_OUT, checkFiles: false }
  )
  if (r === null || typeof r !== 'object' || !Array.isArray(r.files)) return null
  const answered = new Set()
  for (const e of r.files) {
    if (typeof e !== 'string') return null
    const i = e.lastIndexOf('|')
    const p = i > 0 ? e.slice(0, i) : ''
    const v = i > 0 ? e.slice(i + 1) : ''
    if (!p || (v !== 'ok' && v !== 'missing')) return null
    answered.add(p)
  }
  return entries.some(([p]) => !answered.has(p)) ? null : r.files
}
