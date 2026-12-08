import { describe, it, expect, vi, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";

const { api } = vi.hoisted(() => ({
  api: {
    getPersons: vi.fn(),
    getPersonLocations: vi.fn(),
    getEnrolledPersons: vi.fn(),
    getPersonLocation: vi.fn(),
    getPersonHistory: vi.fn(),
  },
}));

vi.mock("@/services/api.js", () => ({ api }));
vi.mock("@/composables/useNotify.js", () => ({ useNotify: () => ({ notify: vi.fn() }) }));
vi.mock("@/components/admin/persons/RosterHealthBanner.vue", () => ({
  default: { name: "RosterHealthBanner", template: "<div />" },
}));

import PersonsView from "@/views/admin/PersonsView.vue";

const MEMBER = { id: "vasanthi-amma", name: "vasanthi" };

function segment(id, room, entered, exited) {
  return {
    id,
    person_id: MEMBER.id,
    room_id: 1,
    room_name: room,
    entered_at: entered,
    exited_at: exited,
    entry_source: "observation",
    last_observed_at: exited,
  };
}

function mountView() {
  return mount(PersonsView, {
    global: {
      stubs: { "v-navigation-drawer": { template: "<div class='drawer'><slot /></div>" } },
    },
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  api.getPersons.mockResolvedValue([MEMBER]);
  api.getPersonLocations.mockResolvedValue([]);
  api.getEnrolledPersons.mockResolvedValue([]);
});

describe("PersonsView detail drawer", () => {
  it("shows the newest history segment as last seen when not currently located", async () => {
    api.getPersonLocation.mockResolvedValue(null);
    api.getPersonHistory.mockResolvedValue({
      person_id: MEMBER.id,
      segments: [
        segment("a", "Bedroom", "2026-12-08T00:00:00Z", "2026-12-08T00:30:00Z"),
        segment("b", "Kitchen", "2026-12-08T01:00:00Z", "2026-12-08T01:09:00Z"),
      ],
    });
    const wrapper = mountView();
    await flushPromises();

    await wrapper.vm.openDetail(MEMBER);
    await flushPromises();

    const since = api.getPersonHistory.mock.calls[0][1];
    expect(Date.now() - Date.parse(since)).toBeGreaterThan(23 * 3600 * 1000);
    const text = wrapper.find(".drawer").text();
    expect(text).toContain("Not currently located");
    expect(text).toContain("Last seen in Kitchen");
    expect(text.indexOf("Kitchen")).toBeLessThan(text.indexOf("Bedroom"));
  });

  it("shows the current room from the location envelope", async () => {
    api.getPersonLocation.mockResolvedValue({
      person_id: MEMBER.id,
      room_id: 1,
      room_name: "Living Room",
      since: "2026-12-08T09:00:00Z",
      source: "observation",
      quality: 0.8,
      confidence: 0.9,
    });
    api.getPersonHistory.mockResolvedValue({ person_id: MEMBER.id, segments: [] });
    const wrapper = mountView();
    await flushPromises();

    await wrapper.vm.openDetail(MEMBER);
    await flushPromises();

    const text = wrapper.find(".drawer").text();
    expect(text).toContain("Living Room");
    expect(text).not.toContain("Not currently located");
  });
});
