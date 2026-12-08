<template>
  <v-tooltip
    v-model="shown"
    :open-on-hover="false"
    :open-on-focus="false"
    :open-on-click="false"
    location="bottom start"
    max-width="420"
  >
    <template #activator="{ props: activator }">
      <div
        v-bind="activator"
        class="cc-hold-hint"
        @pointerdown="onPointerDown"
        @pointerup="onPointerEnd"
        @pointercancel="onPointerEnd"
        @pointerenter="onPointerEnter"
        @pointerleave="onPointerLeave"
        @focusin="onFocusIn"
        @focusout="hide"
        @contextmenu.prevent
      >
        <slot />
        <span class="d-sr-only">{{ text }}</span>
      </div>
    </template>
    {{ text }}
  </v-tooltip>
</template>

<script setup>
/**
 * Wraps content with a reason shown on a long press (touch), on hover (mouse), or on keyboard
 * focus, with no visible cue. A hint only explains: anything a caregiver needs to act safely,
 * and every retention or privacy statement, stays on screen. Screen readers read the text in
 * place. Vuetify's own triggers stay off because a tap also fires focus and hover, which would
 * show the hint on every tap.
 */
import { onBeforeUnmount, ref } from "vue";

defineProps({
  text: { type: String, required: true },
});

const HOLD_MS = 500;
const LINGER_MS = 2500;

const shown = ref(false);
let timer;

function clear() {
  clearTimeout(timer);
  timer = undefined;
}

function show() {
  clear();
  shown.value = true;
}

function hide() {
  clear();
  shown.value = false;
}

function onPointerDown(event) {
  if (event.pointerType !== "touch") return;
  clear();
  timer = setTimeout(() => {
    shown.value = true;
    timer = undefined;
  }, HOLD_MS);
}

/** A short tap never shows the hint; after a hold it lingers long enough to read. */
function onPointerEnd(event) {
  if (event.pointerType !== "touch") return;
  clear();
  if (shown.value) timer = setTimeout(hide, LINGER_MS);
}

function onPointerEnter(event) {
  if (event.pointerType === "mouse") show();
}

function onPointerLeave(event) {
  if (event.pointerType === "mouse") hide();
}

function onFocusIn(event) {
  if (event.target.matches(":focus-visible")) show();
}

onBeforeUnmount(clear);
</script>

<style scoped>
/* The hint points at the content, not across the row; a hold is the hint's, not a text callout. */
.cc-hold-hint {
  width: fit-content;
  -webkit-touch-callout: none;
  user-select: none;
}
</style>
