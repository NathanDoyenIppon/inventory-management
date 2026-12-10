<template>
  <div class="restocking">
    <div class="page-header">
      <h2>{{ t('restocking.title') }}</h2>
      <p>{{ t('restocking.description') }}</p>
    </div>

    <div v-if="loading" class="loading">{{ t('common.loading') }}</div>
    <!-- Initial load failed: no slider yet, so offer a retry -->
    <div v-else-if="error && !initialized" class="error load-error">
      <span>{{ error }}</span>
      <button type="button" class="retry-btn" @click="retryInitialLoad">
        {{ t('restocking.retry') }}
      </button>
    </div>
    <div v-else>
      <!-- A later reload failed (slider move, or after an order): retry with the current budget -->
      <div v-if="error" class="error load-error">
        <span>{{ error }}</span>
        <button
          type="button"
          class="retry-btn"
          :disabled="refreshing || submitting"
          @click="retryReload"
        >
          {{ t('restocking.retry') }}
        </button>
      </div>

      <!-- Confirmation of the last placed order (kept visible after the reload) -->
      <div v-if="confirmation" class="confirmation" role="status">
        <div class="confirmation-title">{{ t('restocking.confirmation.title') }}</div>
        <div class="confirmation-details">
          <span>
            {{ t('restocking.confirmation.orderId') }}:
            <strong>{{ confirmation.id }}</strong>
          </span>
          <span>
            {{ t('restocking.confirmation.total') }}:
            <strong>{{ formatMoney(confirmation.total_cost) }}</strong>
          </span>
          <span>
            {{ t('restocking.confirmation.leadTime') }}:
            <strong>{{ t('restocking.days', { count: confirmation.lead_time_days }) }}</strong>
          </span>
          <span>
            {{ t('restocking.confirmation.expectedDelivery') }}:
            <strong>{{ formatDate(confirmation.expected_delivery) }}</strong>
          </span>
        </div>
        <router-link to="/orders" class="confirmation-link">
          {{ t('restocking.confirmation.viewInOrders') }}
        </router-link>
      </div>

      <!-- Budget slider -->
      <div class="card budget-card">
        <div class="budget-row">
          <label class="budget-label" for="budget-slider">{{ t('restocking.budgetLabel') }}</label>
          <!-- Clamped value, with cents so the maximum matches the "Maximum" label exactly -->
          <div class="budget-value">{{ formatMoney(effectiveBudget) }}</div>
        </div>
        <input
          id="budget-slider"
          class="budget-slider"
          type="range"
          min="0"
          :max="sliderMax"
          :step="sliderStep"
          :value="budget"
          :disabled="nothingToRestock || submitting"
          :aria-label="t('restocking.budgetSliderLabel')"
          @input="onBudgetInput"
        />
        <div class="budget-scale">
          <span>{{ formatMoney(0, 0) }}</span>
          <span>{{ t('restocking.maxBudget', { amount: formatMoney(maxBudget) }) }}</span>
        </div>
      </div>

      <div class="stats-grid">
        <div class="stat-card">
          <div class="stat-label">{{ t('restocking.summary.budget') }}</div>
          <div class="stat-value">{{ formatMoney(recommendation.budget) }}</div>
        </div>
        <div class="stat-card info">
          <div class="stat-label">{{ t('restocking.summary.recommendedSpend') }}</div>
          <div class="stat-value">{{ formatMoney(recommendation.total_cost) }}</div>
        </div>
        <div class="stat-card success">
          <div class="stat-label">{{ t('restocking.summary.remainingBudget') }}</div>
          <div class="stat-value">{{ formatMoney(recommendation.remaining_budget) }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">{{ t('restocking.summary.longestLeadTime') }}</div>
          <div class="stat-value">{{ longestLeadTime === null ? '-' : t('restocking.days', { count: longestLeadTime }) }}</div>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">
            {{ t('restocking.recommendedItems') }} ({{ recommendation.items.length }})
          </h3>
          <button
            type="button"
            class="place-order-btn"
            :disabled="!canPlaceOrder"
            @click="placeOrder"
          >
            {{ submitting ? t('restocking.submitting') : t('restocking.placeOrder') }}
          </button>
        </div>

        <div v-if="orderError" class="error order-error">{{ orderError }}</div>

        <div v-if="nothingToRestock" class="empty-state">
          {{ t('restocking.nothingToRestock') }}
        </div>
        <div v-else-if="recommendation.items.length === 0" class="empty-state">
          {{ t('restocking.emptyBudget') }}
        </div>
        <div v-else class="table-container">
          <table class="restocking-table">
            <thead>
              <tr>
                <th>{{ t('restocking.table.sku') }}</th>
                <th>{{ t('restocking.table.name') }}</th>
                <th>{{ t('restocking.table.trend') }}</th>
                <th>{{ t('restocking.table.supplier') }}</th>
                <th class="num">{{ t('restocking.table.quantity') }}</th>
                <th class="num">{{ t('restocking.table.unitCost') }}</th>
                <th class="num">{{ t('restocking.table.lineTotal') }}</th>
                <th class="num">{{ t('restocking.table.leadTime') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in recommendation.items" :key="item.sku">
                <td><strong>{{ item.sku }}</strong></td>
                <td>{{ translateProductName(item.name) }}</td>
                <td>
                  <span :class="['badge', item.trend]">{{ t(`trends.${item.trend}`) }}</span>
                </td>
                <td>{{ item.supplier }}</td>
                <td class="num">
                  <span>{{ formatNumber(item.quantity) }}</span>
                  <div v-if="item.partial" class="partial-info">
                    <span class="badge warning">{{ t('restocking.partial') }}</span>
                    <span class="partial-hint">
                      {{ t('restocking.partialHint', { shortfall: formatNumber(item.shortfall) }) }}
                    </span>
                  </div>
                </td>
                <td class="num">{{ formatMoney(item.unit_cost) }}</td>
                <td class="num"><strong>{{ formatMoney(item.line_total) }}</strong></td>
                <td class="num">{{ t('restocking.days', { count: item.lead_time_days }) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>
</template>

<script>
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { api } from '../api'
import { useI18n } from '../composables/useI18n'

// Delay between the last slider movement and the API call
const DEBOUNCE_MS = 250

export default {
  name: 'Restocking',
  setup() {
    const { t, currentCurrency, currentLocale, translateProductName } = useI18n()

    // NOTE: the global FilterBar filters (period, location, category, status) do not
    // apply to this view: recommendations come from demand forecasts, not from orders
    // or inventory, so useFilters() is intentionally not used here.

    // Same convention as Orders.vue: only the symbol changes with the locale,
    // amounts stay in the USD values returned by the API (no conversion).
    const currencySymbol = computed(() => {
      return currentCurrency.value === 'JPY' ? '¥' : '$'
    })

    // Explicit locale (like formatDate) so separators follow the app language,
    // not the browser language
    const numberLocale = computed(() => (currentLocale.value === 'ja' ? 'ja-JP' : 'en-US'))

    const formatNumber = (value) => Number(value).toLocaleString(numberLocale.value)

    const formatMoney = (value, fractionDigits = 2) => {
      const amount = Number(value)
      if (!Number.isFinite(amount)) return `${currencySymbol.value}0`
      return currencySymbol.value + amount.toLocaleString(numberLocale.value, {
        minimumFractionDigits: fractionDigits,
        maximumFractionDigits: fractionDigits
      })
    }

    // Same approach as Orders.vue, with an invalid date guard
    const formatDate = (dateString) => {
      const date = new Date(dateString)
      if (isNaN(date.getTime())) return '-'
      const locale = currentLocale.value === 'ja' ? 'ja-JP' : 'en-US'
      return date.toLocaleDateString(locale, {
        year: 'numeric',
        month: 'short',
        day: 'numeric'
      })
    }

    const loading = ref(true)
    const initialized = ref(false)
    const error = ref(null)
    const orderError = ref(null)
    const submitting = ref(false)
    const confirmation = ref(null)

    const budget = ref(0)
    const maxBudget = ref(0)
    const recommendation = ref({
      budget: 0,
      total_cost: 0,
      remaining_budget: 0,
      max_budget: 0,
      items: []
    })

    // True while a debounce timer is running or a request is in flight, so that
    // the order button never acts on a recommendation older than the slider.
    const debouncing = ref(false)
    const refreshing = ref(false)

    const nothingToRestock = computed(() => initialized.value && maxBudget.value <= 0)

    // Finer step when the total is small so the slider stays usable
    const sliderStep = computed(() => (maxBudget.value < 1000 ? 50 : 100))

    // The range input snaps to multiples of the step, so max_budget (e.g. 12345.67)
    // would be unreachable. Round the slider max up to the next step: any budget
    // >= max_budget covers every shortfall, and total_cost never exceeds the budget.
    const sliderMax = computed(() => {
      return Math.ceil(maxBudget.value / sliderStep.value) * sliderStep.value
    })

    // sliderMax is rounded up to the step, so the raw slider value can exceed max_budget
    // (e.g. 12400 for 12345.67). What the user sees and what is sent to the API is
    // clamped: dragging to the end yields exactly max_budget, which covers every shortfall.
    const clampBudget = (value) => Math.min(value, maxBudget.value)
    const effectiveBudget = computed(() => clampBudget(budget.value))

    const longestLeadTime = computed(() => {
      const leadTimes = recommendation.value.items
        .map(item => item.lead_time_days)
        .filter(days => Number.isFinite(days))
      return leadTimes.length > 0 ? Math.max(...leadTimes) : null
    })

    const canPlaceOrder = computed(() => {
      return recommendation.value.items.length > 0 &&
        !submitting.value &&
        !debouncing.value &&
        !refreshing.value
    })

    // Request counter: only the latest request may update the state, so a slow
    // earlier response never overwrites a newer one.
    let requestCounter = 0
    let debounceTimer = null
    // Set in onBeforeUnmount: an order POST can still resolve after the user left the
    // page, and must not update state or start new requests then.
    let unmounted = false

    const loadRecommendations = async (requestedBudget) => {
      if (unmounted) return
      const requestId = ++requestCounter
      refreshing.value = true
      try {
        const data = await api.getRestockingRecommendations(requestedBudget)
        if (unmounted || requestId !== requestCounter) return // stale response, ignore

        maxBudget.value = data.max_budget

        // After an order the maximum shrinks: clamp the slider to the new maximum
        // and fetch again, without displaying the outdated recommendation.
        // The budget sent is clamped to max_budget too, so the response may have been
        // requested with a budget above the new maximum even when the slider position
        // is still in range (slider max is rounded up): refetch if it differs.
        if (budget.value > sliderMax.value) {
          budget.value = sliderMax.value
        }
        const targetBudget = clampBudget(budget.value)
        if (targetBudget !== requestedBudget) {
          return loadRecommendations(targetBudget)
        }

        recommendation.value = data
        error.value = null
        initialized.value = true
        refreshing.value = false
      } catch (err) {
        if (unmounted || requestId !== requestCounter) return
        const detail = err.response?.data?.detail
        error.value = `${t('restocking.errors.load')}: ${typeof detail === 'string' ? detail : err.message}`
        // Drop the lines currently displayed: after an order they are outdated, and
        // keeping them would leave Place Order enabled on a list the server rejects.
        // The summary cards are reset too, so they never show the figures of a previous
        // budget next to the current slider position.
        recommendation.value = {
          ...recommendation.value,
          budget: requestedBudget,
          total_cost: 0,
          remaining_budget: requestedBudget,
          items: []
        }
        refreshing.value = false
      }
    }

    const onBudgetInput = (event) => {
      const value = Number(event.target.value)
      budget.value = Number.isFinite(value) ? value : 0
      debouncing.value = true
      clearTimeout(debounceTimer)
      debounceTimer = setTimeout(() => {
        debouncing.value = false
        loadRecommendations(clampBudget(budget.value))
      }, DEBOUNCE_MS)
    }

    // FastAPI returns detail as a string (400) or a list of validation errors (422)
    const extractErrorDetail = (err) => {
      const detail = err.response?.data?.detail
      if (typeof detail === 'string') return detail
      if (Array.isArray(detail)) return detail.map(d => d.msg).join('; ')
      return err.message
    }

    const placeOrder = async () => {
      if (!canPlaceOrder.value) return
      submitting.value = true
      orderError.value = null
      // A new attempt replaces the previous confirmation so it cannot be mistaken
      // for the result of this one
      confirmation.value = null
      // Order exactly what is displayed (the response the user is looking at)
      const payload = {
        budget: recommendation.value.budget,
        items: recommendation.value.items.map(item => ({
          sku: item.sku,
          quantity: item.quantity
        }))
      }
      try {
        const created = await api.createRestockingOrder(payload)
        if (unmounted) return // user left the page while the POST was pending
        confirmation.value = created
      } catch (err) {
        if (unmounted) return
        orderError.value = `${t('restocking.errors.order')}: ${extractErrorDetail(err)}`
        // The usual cause is stale data (shortfall changed since the list was loaded):
        // refresh the list so the user sees what can actually be ordered.
        try {
          await loadRecommendations(clampBudget(budget.value))
        } finally {
          if (!unmounted) submitting.value = false
        }
        return
      }
      // The order succeeded: ordered units no longer count as a shortfall, so reload
      // (the slider max shrinks). A reload failure is reported by loadRecommendations
      // and must not be shown as an order failure.
      try {
        await loadRecommendations(clampBudget(budget.value))
      } finally {
        if (!unmounted) submitting.value = false
      }
    }

    // Initial load: budget 0 returns no items but tells us max_budget (upper bound of
    // the slider). Shared by onMounted and the Retry button.
    const loadInitial = async () => {
      loading.value = true
      try {
        await loadRecommendations(0)
      } finally {
        if (!unmounted) loading.value = false
      }
    }

    // Only reachable while !initialized (the button is hidden once a load succeeded)
    const retryInitialLoad = () => loadInitial()

    // Retry after a failed reload (page already initialized). Reuses loadRecommendations,
    // so the request counter / unmounted guard apply and `refreshing` is reset in its
    // success and catch paths. A pending slider debounce is cancelled: this request
    // already uses the current slider value, and `debouncing` must not stay true.
    const retryReload = () => {
      clearTimeout(debounceTimer)
      debouncing.value = false
      return loadRecommendations(clampBudget(budget.value))
    }

    onMounted(() => {
      loadInitial()
    })

    onBeforeUnmount(() => {
      unmounted = true
      clearTimeout(debounceTimer)
      // Invalidate any in-flight request so it cannot update an unmounted view
      requestCounter++
    })

    return {
      t,
      translateProductName,
      formatMoney,
      formatNumber,
      formatDate,
      loading,
      initialized,
      error,
      orderError,
      submitting,
      confirmation,
      budget,
      maxBudget,
      sliderMax,
      sliderStep,
      recommendation,
      nothingToRestock,
      longestLeadTime,
      canPlaceOrder,
      effectiveBudget,
      onBudgetInput,
      placeOrder,
      retryInitialLoad,
      retryReload,
      refreshing
    }
  }
}
</script>

<style scoped>
.budget-card {
  padding: 1.5rem;
}

.budget-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  margin-bottom: 0.75rem;
}

.budget-label {
  color: #64748b;
  font-size: 0.875rem;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.5px;
}

.budget-value {
  font-size: 2.25rem;
  font-weight: 700;
  color: #0f172a;
  letter-spacing: -0.025em;
}

.budget-slider {
  width: 100%;
  accent-color: #2563eb;
  cursor: pointer;
}

.budget-slider:disabled {
  cursor: not-allowed;
  opacity: 0.5;
}

.budget-scale {
  display: flex;
  justify-content: space-between;
  margin-top: 0.375rem;
  color: #64748b;
  font-size: 0.813rem;
}

.num {
  text-align: right;
}

/* Short cells must not break (SKU hyphen, CJK badge/header text wraps per character);
   the table container scrolls horizontally on narrow screens instead */
.restocking-table th,
.restocking-table td:first-child,
.restocking-table .badge {
  white-space: nowrap;
}

.partial-info {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 0.5rem;
  margin-top: 0.25rem;
}

.partial-hint {
  color: #64748b;
  font-size: 0.75rem;
}

.empty-state {
  text-align: center;
  padding: 2rem;
  color: #64748b;
  font-size: 0.938rem;
}

/* Local primary button: sober slate/blue, no gradient */
.place-order-btn {
  background: #2563eb;
  color: white;
  border: 1px solid #2563eb;
  border-radius: 6px;
  padding: 0.5rem 1.25rem;
  font-size: 0.875rem;
  font-weight: 600;
  cursor: pointer;
  transition: background-color 0.15s ease;
}

.place-order-btn:hover:not(:disabled) {
  background: #1d4ed8;
  border-color: #1d4ed8;
}

.place-order-btn:focus-visible {
  outline: 2px solid #93c5fd;
  outline-offset: 2px;
}

.place-order-btn:disabled {
  background: #e2e8f0;
  border-color: #e2e8f0;
  color: #94a3b8;
  cursor: not-allowed;
}

.order-error {
  margin-top: 0;
}

.load-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 1rem;
}

.retry-btn {
  background: white;
  color: #0f172a;
  border: 1px solid #e2e8f0;
  border-radius: 6px;
  padding: 0.375rem 1rem;
  font-size: 0.875rem;
  font-weight: 600;
  cursor: pointer;
}

.retry-btn:hover:not(:disabled) {
  background: #f1f5f9;
}

.retry-btn:disabled {
  color: #94a3b8;
  cursor: not-allowed;
}

.retry-btn:focus-visible {
  outline: 2px solid #93c5fd;
  outline-offset: 2px;
}

/* Confirmation banner */
.confirmation {
  background: #ecfdf5;
  border: 1px solid #a7f3d0;
  color: #065f46;
  border-radius: 10px;
  padding: 1rem 1.25rem;
  margin-bottom: 1.25rem;
}

.confirmation-title {
  font-weight: 700;
  margin-bottom: 0.375rem;
}

.confirmation-details {
  display: flex;
  flex-wrap: wrap;
  gap: 0.375rem 1.5rem;
  font-size: 0.875rem;
}

.confirmation-link {
  display: inline-block;
  margin-top: 0.625rem;
  color: #2563eb;
  font-weight: 600;
  font-size: 0.875rem;
  text-decoration: none;
}

.confirmation-link:hover {
  text-decoration: underline;
}
</style>
