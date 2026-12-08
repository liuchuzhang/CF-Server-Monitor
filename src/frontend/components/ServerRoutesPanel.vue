<template>
  <section class="chart-card full-width" :aria-label="trans.routeTitle">
    <div class="chart-card-header">
      <h2 class="chart-title"><span class="chart-title-icon" aria-hidden="true">▸</span> {{ trans.routeTitle }}</h2>
      <time v-if="snapshot" :datetime="new Date(snapshot.measuredAt).toISOString()">
        {{ formatDateTime(snapshot.measuredAt) }}
      </time>
    </div>
    <p v-if="loading" class="routes-message" role="status">{{ trans.routeLoading }}</p>
    <p v-else-if="failed" class="routes-message" role="status">{{ trans.routeLoadError }}</p>
    <p v-else-if="!snapshot" class="routes-message">{{ trans.routeNoData }}</p>
    <div v-else class="routes-grid">
      <div v-for="direction in directions" :key="direction.key" class="route-direction">
        <h3>{{ trans[direction.label] }} <span>{{ direction.provider }}</span></h3>
        <p v-if="direction.key === 'forward' && snapshot.target" class="route-target">{{ snapshot.target }}</p>
        <details v-for="carrier in carriers" :key="carrier.key" class="route-trace">
          <summary>
            <span class="route-carrier">{{ trans[carrier.label] }}</span>
            <span class="route-status" :class="{ reached: snapshot.routes[direction.key][carrier.key].status === 'reached' }">
              {{ trans[statusLabels[snapshot.routes[direction.key][carrier.key].status]] }}
            </span>
          </summary>
          <div class="route-content">
            <p v-if="snapshot.routes[direction.key][carrier.key].endpoint" class="route-target">
              {{ snapshot.routes[direction.key][carrier.key].endpoint }}
            </p>
            <table v-if="snapshot.routes[direction.key][carrier.key].hops.length">
              <thead>
                <tr><th scope="col">TTL</th><th scope="col">IP / ASN</th><th scope="col">RTT</th></tr>
              </thead>
              <tbody>
                <tr v-for="hop in snapshot.routes[direction.key][carrier.key].hops" :key="hop.ttl">
                  <td>{{ hop.ttl }}</td>
                  <td>
                    <code>{{ hop.ip || '—' }}</code><span v-if="hop.asn"> · AS{{ hop.asn }}</span>
                    <small v-if="hop.location">{{ hop.location }}</small>
                  </td>
                  <td>{{ hop.rtt == null ? '—' : `${hop.rtt} ms` }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </details>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref, watch } from 'vue'
import { fetchServerRoutes } from '../utils/api.js'
import { useTranslation } from '../utils/i18n.js'
import { formatDateTime } from '../utils/time.js'

const props = defineProps({
  serverId: { type: String, required: true },
  apiIndex: { type: Number, required: true }
})
const trans = useTranslation()
const snapshot = ref(null)
const failed = ref(false)
const loading = ref(true)
const directions = [
  { key: 'forward', label: 'routeForward', provider: 'Globalping' },
  { key: 'reverse', label: 'routeReverse', provider: 'NextTrace' }
]
const carriers = [
  { key: 'ct', label: 'routeTelecom' },
  { key: 'cu', label: 'routeUnicom' },
  { key: 'cm', label: 'routeMobile' }
]
const statusLabels = {
  reached: 'routeReached', partial: 'routePartial', timeout: 'routeTimeout',
  unavailable: 'routeNoProbe', rateLimited: 'routeRateLimited', error: 'routeFailed'
}

watch(() => [props.serverId, props.apiIndex], async ([serverId, apiIndex], _, onCleanup) => {
  let current = true
  onCleanup(() => { current = false })
  snapshot.value = null
  failed.value = false
  loading.value = true
  try {
    const data = await fetchServerRoutes(serverId, apiIndex)
    if (current) snapshot.value = data
  } catch {
    if (current) failed.value = true
  } finally {
    if (current) loading.value = false
  }
}, { immediate: true })
</script>

<style scoped>
.chart-title, .route-direction h3 { margin: 0; }
.chart-card-header time, .route-direction h3 span, .route-target, .route-content small {
  color: var(--text-muted);
  font-size: 0.78rem;
}
.routes-message, .routes-grid { padding: 1rem; margin: 0; }
.routes-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 1rem;
}
.route-direction { min-width: 0; }
.route-direction h3 { margin-bottom: 0.6rem; font-size: 0.9rem; }
.route-direction h3 span { margin-inline-start: 0.35rem; font-weight: normal; }
.route-target { margin: 0 0 0.5rem; overflow-wrap: anywhere; }
.route-trace { border-top: 1px solid var(--border-color); }
.route-trace summary { padding: 0.65rem 0; cursor: pointer; }
.route-carrier { margin-inline-start: 0.25rem; }
.route-status { float: inline-end; color: var(--text-muted); font-size: 0.78rem; }
.route-status.reached { color: var(--accent-green); }
.route-content { padding-bottom: 0.6rem; }
.route-content table { width: 100%; border-collapse: collapse; font-size: 0.8rem; }
.route-content th, .route-content td { text-align: start; padding: 0.25rem 0.4rem; border-top: 1px solid var(--border-color); }
.route-content td:last-child { white-space: nowrap; }
.route-content small { display: block; }
@media (max-width: 680px) {
  .routes-grid { grid-template-columns: minmax(0, 1fr); }
}
</style>
