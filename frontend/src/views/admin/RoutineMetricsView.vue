<template>
  <div>
    <div class="d-flex align-center flex-wrap ga-3 mb-6">
      <v-btn
        variant="text"
        prepend-icon="mdi-arrow-left"
        size="small"
        :to="{ name: 'admin-routine-builder', params: { id } }"
      >
        Routine
      </v-btn>
      <v-divider vertical class="mx-1" />
      <div>
        <h2 class="text-h4 font-weight-bold tracking-tight">
          {{ state.routine?.name ?? "Routine Metrics" }}
        </h2>
        <div class="text-body-2 text-medium-emphasis mt-1">
          Completion, stalls, escalations, and time-of-day patterns.
        </div>
      </div>
      <v-spacer />
      <v-btn
        icon="mdi-refresh"
        variant="text"
        :loading="state.loading"
        @click="actions.fetchDashboard(id)"
      />
    </div>

    <v-alert v-if="state.error" type="error" density="compact" class="mb-4">
      {{ state.error }}
    </v-alert>

    <div v-if="state.loading" class="d-flex justify-center pa-8">
      <v-progress-circular indeterminate color="primary" />
    </div>

    <template v-else-if="state.dashboard">
      <v-row class="mb-4">
        <v-col cols="12" sm="6" lg="4">
          <CcMetricTile label="Autonomous completion" :value="completionRate" status="ok" />
        </v-col>
        <v-col cols="12" sm="6" lg="2">
          <CcMetricTile label="Assisted completions" :value="assistedCompletions" status="info" />
        </v-col>
        <v-col cols="12" sm="6" lg="2">
          <CcMetricTile label="Avg duration" :value="averageDuration" status="info" />
        </v-col>
        <v-col cols="12" sm="6" lg="2">
          <CcMetricTile label="Abandonment" :value="abandonmentRate" status="warning" />
        </v-col>
        <v-col cols="12" sm="6" lg="2">
          <CcMetricTile label="Escalations" :value="state.dashboard.escalation_breakdown.total" />
        </v-col>
      </v-row>

      <v-row class="mb-4">
        <v-col cols="12" sm="6" lg="3">
          <CcMetricTile label="Watch runs" :value="watchRuns" status="info" />
        </v-col>
        <v-col cols="12" sm="6" lg="3">
          <CcMetricTile label="Watch auto-advances" :value="watchAutoAdvances" status="ok" />
        </v-col>
        <v-col cols="12" sm="6" lg="3">
          <CcMetricTile label="Watch agreement" :value="watchAgreement" status="info" />
        </v-col>
        <v-col cols="12" sm="6" lg="3">
          <CcMetricTile label="Total VLM cost" :value="totalVlmCost" status="warning" />
        </v-col>
      </v-row>

      <v-row>
        <v-col cols="12" lg="6">
          <CcSectionCard title="Attempts by step">
            <div class="chart-box">
              <CcBarChart :categories="attemptCategories" :series="attemptSeries" unit="retries" />
            </div>
          </CcSectionCard>
        </v-col>
        <v-col cols="12" lg="6">
          <CcSectionCard title="Time of day">
            <div class="chart-box">
              <CcBarChart :categories="hourCategories" :series="hourSeries" unit="sessions" />
            </div>
          </CcSectionCard>
        </v-col>
        <v-col cols="12" lg="6">
          <CcSectionCard title="Escalation reasons">
            <div class="chart-box">
              <CcBarChart
                :categories="escalationCategories"
                :series="escalationSeries"
                unit="events"
              />
            </div>
          </CcSectionCard>
        </v-col>
        <v-col v-if="hasVisionData" cols="12" lg="6">
          <CcSectionCard title="Vision agreement">
            <div class="chart-box chart-box--gauge">
              <CcGaugeChart :value="visionAgreementPct" label="Agreement" unit="%" />
            </div>
          </CcSectionCard>
        </v-col>
        <v-col cols="12" lg="6">
          <CcSectionCard title="Gate compute cost">
            <v-table class="bg-transparent" density="comfortable">
              <thead>
                <tr>
                  <th class="text-left font-weight-bold text-medium-emphasis">Profile</th>
                  <th class="text-right font-weight-bold text-medium-emphasis">Model Calls</th>
                  <th class="text-right font-weight-bold text-medium-emphasis">Frames</th>
                  <th class="text-right font-weight-bold text-medium-emphasis">Latency</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td class="text-left">Confirm</td>
                  <td class="text-right">
                    {{ state.dashboard?.gate_cost_summary?.confirm_cost?.model_calls ?? 0 }}
                  </td>
                  <td class="text-right">
                    {{ state.dashboard?.gate_cost_summary?.confirm_cost?.frames ?? 0 }}
                  </td>
                  <td class="text-right">
                    {{
                      formatLatency(state.dashboard?.gate_cost_summary?.confirm_cost?.latency_ms)
                    }}
                  </td>
                </tr>
                <tr>
                  <td class="text-left">Watch</td>
                  <td class="text-right">
                    {{ state.dashboard?.gate_cost_summary?.watch_cost?.model_calls ?? 0 }}
                  </td>
                  <td class="text-right">
                    {{ state.dashboard?.gate_cost_summary?.watch_cost?.frames ?? 0 }}
                  </td>
                  <td class="text-right">
                    {{ formatLatency(state.dashboard?.gate_cost_summary?.watch_cost?.latency_ms) }}
                  </td>
                </tr>
                <tr class="font-weight-bold">
                  <td class="text-left">Total</td>
                  <td class="text-right">
                    {{ state.dashboard?.gate_cost_summary?.total_cost?.model_calls ?? 0 }}
                  </td>
                  <td class="text-right">
                    {{ state.dashboard?.gate_cost_summary?.total_cost?.frames ?? 0 }}
                  </td>
                  <td class="text-right">
                    {{ formatLatency(state.dashboard?.gate_cost_summary?.total_cost?.latency_ms) }}
                  </td>
                </tr>
              </tbody>
            </v-table>
          </CcSectionCard>
        </v-col>
      </v-row>
    </template>
  </div>
</template>

<script setup>
import { computed, onMounted } from "vue";
import CcBarChart from "@/components/charts/CcBarChart.vue";
import CcGaugeChart from "@/components/charts/CcGaugeChart.vue";
import CcMetricTile from "@/components/dashboard/CcMetricTile.vue";
import CcSectionCard from "@/components/dashboard/CcSectionCard.vue";
import { useGuidedMetrics } from "@/composables/useGuidedMetrics.js";

const props = defineProps({
  id: { type: String, required: true },
});

const { state, actions } = useGuidedMetrics();

const id = computed(() => props.id);
const completionRate = computed(() =>
  formatPercent(state.dashboard?.completion.completion_rate ?? 0),
);
const assistedCompletions = computed(() =>
  String(state.dashboard?.completion?.assisted_completed ?? 0),
);
const abandonmentRate = computed(() =>
  formatPercent(state.dashboard?.abandonment.abandonment_rate ?? 0),
);
const averageDuration = computed(() => {
  const first = state.dashboard?.time_to_complete.items?.[0];
  if (!first) return "0 min";
  return `${Math.round(first.average_seconds / 60)} min`;
});
const attemptCategories = computed(() =>
  (state.dashboard?.attempts_per_step.items ?? []).map((item) => `Step ${item.step_ord + 1}`),
);
const attemptSeries = computed(() => [
  {
    name: "Average retries",
    values: (state.dashboard?.attempts_per_step.items ?? []).map((item) => item.average_attempts),
  },
]);
const hourCategories = computed(() =>
  (state.dashboard?.time_of_day.buckets ?? []).map((item) => `${item.hour}:00`),
);
const hourSeries = computed(() => [
  {
    name: "Completed",
    values: (state.dashboard?.time_of_day.buckets ?? []).map((item) => item.completed),
  },
  {
    name: "Abandoned",
    values: (state.dashboard?.time_of_day.buckets ?? []).map((item) => item.abandoned),
  },
]);
const escalationCategories = computed(() =>
  (state.dashboard?.escalation_breakdown.items ?? []).map((item) =>
    item.emergency ? `${item.reason} emergency` : item.reason,
  ),
);
const escalationSeries = computed(() => [
  {
    name: "Escalations",
    values: (state.dashboard?.escalation_breakdown.items ?? []).map((item) => item.count),
  },
]);
const hasVisionData = computed(() => (state.dashboard?.vision_agreement.total ?? 0) > 0);
const visionAgreementPct = computed(() =>
  Math.round((state.dashboard?.vision_agreement.agreement_rate ?? 0) * 100),
);

const watchRuns = computed(() => state.dashboard?.watch_summary?.total_runs ?? 0);
const watchAutoAdvances = computed(() => state.dashboard?.watch_summary?.auto_advances ?? 0);
const watchAgreement = computed(() =>
  formatPercent(state.dashboard?.watch_summary?.agreement_rate ?? 0),
);
const totalVlmCost = computed(() => {
  const calls = state.dashboard?.gate_cost_summary?.total_cost?.model_calls ?? 0;
  return `${calls} calls`;
});

function formatLatency(ms) {
  if (ms == null) return "0.00s";
  return `${(ms / 1000).toFixed(2)}s`;
}

function formatPercent(value) {
  return `${Math.round(value * 100)}%`;
}

onMounted(() => {
  actions.fetchDashboard(id.value);
});
</script>

<style scoped>
.chart-box {
  min-height: 280px;
}

.chart-box--gauge {
  min-height: 220px;
}
</style>
