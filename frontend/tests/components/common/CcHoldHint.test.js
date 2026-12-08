import { afterEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { h, nextTick } from "vue";
import CcHoldHint from "@/components/common/CcHoldHint.vue";

const TEXT = "Unlabeled captures help no one until they are labeled.";

// The stub renders the activator and keeps the open state to assert on.
const VTooltip = {
  name: "VTooltip",
  props: { modelValue: Boolean },
  setup(props, { slots }) {
    return () =>
      h("div", [slots.activator?.({ props: {} }), props.modelValue && slots.default?.()]);
  },
};

function mountHint() {
  const wrapper = mount(CcHoldHint, {
    props: { text: TEXT },
    slots: { default: "<h2>Visitors</h2>" },
    global: { stubs: { "v-tooltip": VTooltip } },
  });
  const el = wrapper.find(".cc-hold-hint").element;
  const open = () => wrapper.findComponent({ name: "VTooltip" }).props("modelValue");
  return { wrapper, el, open };
}

function pointer(type, pointerType) {
  const event = new Event(type, { bubbles: true });
  Object.assign(event, { pointerType });
  return event;
}

describe("CcHoldHint", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("gives screen readers the text in place", () => {
    const { wrapper } = mountHint();
    expect(wrapper.find(".d-sr-only").text()).toBe(TEXT);
  });

  it("shows after a touch hold, not after a tap, and hides after release", async () => {
    vi.useFakeTimers();
    const { el, open } = mountHint();

    el.dispatchEvent(pointer("pointerdown", "touch"));
    vi.advanceTimersByTime(200);
    el.dispatchEvent(pointer("pointerup", "touch"));
    vi.advanceTimersByTime(1000);
    await nextTick();
    expect(open()).toBe(false);

    el.dispatchEvent(pointer("pointerdown", "touch"));
    vi.advanceTimersByTime(500);
    await nextTick();
    expect(open()).toBe(true);

    el.dispatchEvent(pointer("pointerup", "touch"));
    vi.advanceTimersByTime(2500);
    await nextTick();
    expect(open()).toBe(false);
  });

  it("shows on mouse hover", async () => {
    const { el, open } = mountHint();
    el.dispatchEvent(pointer("pointerenter", "mouse"));
    await nextTick();
    expect(open()).toBe(true);
    el.dispatchEvent(pointer("pointerleave", "mouse"));
    await nextTick();
    expect(open()).toBe(false);
  });
});
