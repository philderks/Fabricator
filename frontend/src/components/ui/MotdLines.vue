<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import { colorHex, glyphAdvance, shadowHex } from '../../utils/motd'

// MOTD lines from wrapMotd(), drawn as the Minecraft server list does at GUI
// scale 2.
const props = defineProps({
  lines: { type: Array, required: true }
})

const reduceMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches

// §k text re-rolls its characters ten times a second, as it does in-game. The
// timer only runs while there is some, and not for viewers who asked for
// reduced motion.
const tick = ref(0)
let timer = null
const hasObfuscated = computed(() => props.lines.some((line) => line.some((seg) => seg.style.obfuscated)))
watch(hasObfuscated, (on) => {
  clearInterval(timer)
  timer = on && !reduceMotion ? setInterval(() => { tick.value += 1 }, 100) : null
}, { immediate: true })
onUnmounted(() => clearInterval(timer))

// Every glyph sits in a box exactly as wide as the game draws it, so spacing
// and alignment are the client's, not whatever the preview font's own metrics
// would make of them.
const glyphLines = computed(() => props.lines.map((line) => line.map((seg) => ({
  seg,
  glyphs: Array.from(seg.text, (ch) => ({ ch, width: `${glyphAdvance(ch, seg.style.bold) * 2}px` }))
}))))

const GLYPHS = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'
function glyphText(seg, ch) {
  if (!seg.style.obfuscated || ch === ' ') return ch
  void tick.value
  return GLYPHS[Math.floor(Math.random() * GLYPHS.length)]
}

function segmentStyle({ style }) {
  const hex = colorHex(style)
  const decoration = [style.underline && 'underline', style.strikethrough && 'line-through'].filter(Boolean).join(' ')
  return {
    color: hex,
    textShadow: `2px 2px 0 ${shadowHex(hex)}`,
    fontWeight: style.bold ? 700 : 400,
    fontStyle: style.italic ? 'italic' : 'normal',
    textDecorationLine: decoration || 'none'
  }
}
</script>

<template>
  <div class="motd-lines">
    <div v-for="(line, index) in glyphLines" :key="index" class="motd-lines__line">
      <span v-for="(part, partIndex) in line" :key="partIndex" :style="segmentStyle(part.seg)"><span
        v-for="(glyph, glyphIndex) in part.glyphs"
        :key="glyphIndex"
        class="motd-lines__glyph"
        :style="{ width: glyph.width }"
      >{{ glyphText(part.seg, glyph.ch) }}</span></span>
    </div>
  </div>
</template>

<style scoped>
/* "Minecraft" by Jacob Debono (JDGraphics), Public Domain —
   https://www.fontspace.com/minecraft-font-f28180. Each face only downloads
   once something actually uses it. */
@font-face {
  font-family: 'Minecraft';
  src: url('../../assets/fonts/minecraft/Minecraft-Regular.otf') format('opentype');
  font-weight: 400;
  font-style: normal;
  font-display: swap;
}

@font-face {
  font-family: 'Minecraft';
  src: url('../../assets/fonts/minecraft/Minecraft-Bold.otf') format('opentype');
  font-weight: 700;
  font-style: normal;
  font-display: swap;
}

@font-face {
  font-family: 'Minecraft';
  src: url('../../assets/fonts/minecraft/Minecraft-Italic.otf') format('opentype');
  font-weight: 400;
  font-style: italic;
  font-display: swap;
}

@font-face {
  font-family: 'Minecraft';
  src: url('../../assets/fonts/minecraft/Minecraft-BoldItalic.otf') format('opentype');
  font-weight: 700;
  font-style: italic;
  font-display: swap;
}

/* MOTD_WIDTH (267 GUI px) at GUI scale 2. */
.motd-lines {
  width: 534px;
  font-family: 'Minecraft', var(--font-mono);
  /* One font pixel = 2px, the game's pixel at GUI scale 2. */
  font-size: 19.2px;
  line-height: 18px;
  white-space: pre;
  user-select: none;
}

/* Lines arrive already wrapped; clipping only covers the preview font being a
   hair wider than the game's. */
.motd-lines__line {
  height: 18px;
  overflow: hidden;
}

/* Decoration doesn't propagate into inline-blocks, so each glyph takes it. */
.motd-lines__glyph {
  display: inline-block;
  text-decoration-line: inherit;
}
</style>
