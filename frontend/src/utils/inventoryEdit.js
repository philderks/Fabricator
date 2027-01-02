// Inventory editing for #128: pick a stack, pick a destination, then save one move or swap.
// A cell is { section: 'inventory' | 'hotbar' | 'enderChest', index, item } as rendered by the player data modal.

const SECTIONS = {
  inventory: { container: 'Inventory', first: 9, length: 27 },
  hotbar: { container: 'Inventory', first: 0, length: 9 },
  enderChest: { container: 'EnderItems', first: 0, length: 27 },
}

/** Map a rendered cell to its NBT location: { container, slot } or null when invalid. */
export function slotFor(section, index) {
  const s = Object.hasOwn(SECTIONS, section) ? SECTIONS[section] : null
  if (!s || !Number.isInteger(index) || index < 0 || index >= s.length) return null
  return { container: s.container, slot: s.first + index }
}

const sameCell = (a, b) => a.section === b.section && a.index === b.index

/** Next selection after clicking `cell`: null, { source, target: null } or { source, target }. Never saves. */
export function selectCell(selection, cell) {
  if (selection?.source && !selection.target) {
    // Clicking the picked stack again cancels the pick.
    return sameCell(selection.source, cell) ? null : { source: selection.source, target: cell }
  }
  return cell?.item ? { source: cell, target: null } : null
}

/** PATCH body { revision, container, source, target } for a confirmed selection, or null when not allowed. */
export function confirmMove(selection, revision) {
  if (typeof revision !== 'string' || !selection?.source?.item || !selection.target) return null
  const from = slotFor(selection.source.section, selection.source.index)
  const to = slotFor(selection.target.section, selection.target.index)
  if (!from || !to || from.container !== to.container || from.slot === to.slot) return null
  return { revision, container: from.container, source: from.slot, target: to.slot }
}

/** Highest count a stack may be set to; without an explicit maxStackSize it can only shrink. */
export const quantityMax = (item) => Math.min(99, item.maxStackSize ?? item.count)

/**
 * PATCH body { revision, container, source, count } for a quantity change, or null when not allowed.
 * `value` is the raw input string, so blanks, decimals and exponents are refused rather than coerced.
 */
export function confirmQuantity(selection, revision, value) {
  const item = selection?.source?.item
  if (typeof revision !== 'string' || !item || selection.target || typeof value !== 'string' || !/^\d+$/.test(value)) return null
  const from = slotFor(selection.source.section, selection.source.index)
  const count = Number(value)
  if (!from || count < 1 || count > quantityMax(item) || count === item.count) return null
  return { revision, container: from.container, source: from.slot, count }
}
