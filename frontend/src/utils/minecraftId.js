/**
 * Split a Minecraft id into a readable name and its namespace.
 * 'minecraft:diamond_sword' → { name: 'Diamond Sword', namespace: '' }
 * 'create:brass_ingot'      → { name: 'Brass Ingot', namespace: 'create' }
 */
export function describeId(id) {
  const [path, namespace = ''] = id.split(':').reverse()
  return {
    name: path
      .split(/[_/]+/)
      .filter(Boolean)
      .map((word) => word[0].toUpperCase() + word.slice(1))
      .join(' '),
    namespace: namespace === 'minecraft' ? '' : namespace
  }
}
