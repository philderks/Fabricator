// Version ordering for the server upgrade panel. Run tests with `npm test`.

// Mirrors the backend's upgrade ordering: a numbered release in either naming
// scheme ('1.21.4' or the year-based '26.3') parses to a major/minor/patch
// triple, so the schemes order against each other for free — every 26.x
// release sorts above every 1.x one. Anything not a bare numeric release
// (snapshots, '-rc' builds) yields null and is never offered as a target.
function parseMinecraftRelease(version) {
  const match = /^(\d+)\.(\d+)(?:\.(\d+))?$/.exec(String(version ?? '').trim())
  if (!match) return null
  return [Number(match[1]), Number(match[2]), Number(match[3] ?? 0)]
}

// Loader builds ('0.16.10', '47.3.0', '21.1.77-beta', '0.27.1-beta.3') order
// by the numbers before any '-'/'+' suffix, so a pre-release is never newer
// than the release with the same numbers.
function parseLoaderBuild(version) {
  return String(version ?? '').split(/[-+]/)[0].match(/\d+/g)?.map(Number) ?? null
}

function isNewerParts(a, b) {
  if (!a || !b) return false
  for (let i = 0; i < Math.max(a.length, b.length); i += 1) {
    if ((a[i] ?? 0) !== (b[i] ?? 0)) return (a[i] ?? 0) > (b[i] ?? 0)
  }
  return false
}

export function isNewerMinecraftRelease(candidate, current) {
  return isNewerParts(parseMinecraftRelease(candidate), parseMinecraftRelease(current))
}

export function isNewerLoaderBuild(candidate, current) {
  // An unrecorded current build can't be compared, so every build is offered.
  return !current || isNewerParts(parseLoaderBuild(candidate), parseLoaderBuild(current))
}
