<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useHrznState } from '../composables/useHrznState'
import type { StateSnapshot, SystemUpdateStatus, UpdateLogEntry } from '../types/hrzn'

const {
  config,
  device,
  saving,
  hasUnsavedConfig,
  previewDataUrl,
  rendererMode,
  displayBlanked,
  flapTransitioning,
  mqttStatus,
  combinedLogs,
  saveHardwareConfig,
  sendFlapMove,
  sendBrightness,
  setAutoOffWhenFlapClosed,
  saveMqttConfig,
  testMqttConnection,
  clearClientLogs,
  flashStatus,
} = useHrznState()

const showMirroredThumb = ref(false)
const pauseLogs = ref(false)

const updateStatus = ref<SystemUpdateStatus | null>(null)
const checkingUpdates = ref(false)
const startingUpdate = ref(false)
const confirmingUpdate = ref(false)
const waitingForRestart = ref(false)
const preUpdateBootId = ref<string | null>(null)
const clientUpdateLogs = ref<UpdateLogEntry[]>([])
const updateLogContainer = ref<HTMLElement | null>(null)
const backupFileInput = ref<HTMLInputElement | null>(null)
const importingBackup = ref(false)
const exportingBackup = ref(false)
const backupStatusMsg = ref<{ text: string; isError: boolean } | null>(null)
const showMqttPassword = ref(false)
const testingMqtt = ref(false)
const mqttFeedback = ref<{ text: string; isError: boolean } | null>(null)

let updatePollTimer: number | null = null
let restartPollTimer: number | null = null
let reloadTimer: number | null = null
let updatePollInFlight = false
let restartPollInFlight = false
let sawHealthDisconnect = false

const isUpdateBusy = computed(
  () => Boolean(updateStatus.value?.updating) || startingUpdate.value || waitingForRestart.value,
)

const canPullAndRestart = computed(
  () =>
    Boolean(updateStatus.value?.git_available) &&
    Boolean(updateStatus.value?.update_available) &&
    !isUpdateBusy.value &&
    !checkingUpdates.value,
)

const combinedUpdateLogs = computed<UpdateLogEntry[]>(() => [
  ...(updateStatus.value?.logs ?? []),
  ...clientUpdateLogs.value,
])

const hasPipChanges = computed(() =>
  (updateStatus.value?.changed_files ?? []).some(
    (f) => f === 'server/requirements.txt' || f === 'requirements.txt',
  ),
)

const hasWebChanges = computed(() =>
  (updateStatus.value?.changed_files ?? []).some(
    (f) =>
      f.startsWith('web/') ||
      (f.startsWith('plugins/') && /\.(vue|ts|js|jsx|tsx|css)$/.test(f)),
  ),
)

const updateBadge = computed(() => {
  const status = updateStatus.value
  if (waitingForRestart.value || status?.phase === 'restarting') {
    return {
      label: 'RESTARTING',
      cls: 'border-amber-400/50 bg-amber-500/20 text-amber-200 animate-pulse',
    }
  }
  if (status?.updating || startingUpdate.value) {
    return {
      label: 'UPDATING',
      cls: 'border-cyan-400/50 bg-cyan-500/20 text-cyan-200 animate-pulse',
    }
  }
  if (!status) {
    return {
      label: 'LOADING',
      cls: 'border-slate-700 bg-slate-800 text-slate-300',
    }
  }
  if (status.phase === 'error' || status.error) {
    return {
      label: 'ERROR',
      cls: 'border-rose-500/50 bg-rose-500/20 text-rose-200',
    }
  }
  if (!status.git_available) {
    return {
      label: 'NO GIT',
      cls: 'border-amber-500/40 bg-amber-500/15 text-amber-300',
    }
  }
  if (status.update_available) {
    const count = status.behind_count
    return {
      label: `${count} UPDATE${count === 1 ? '' : 'S'} AVAILABLE`,
      cls: 'border-emerald-400/60 bg-emerald-500/20 text-emerald-200',
    }
  }
  if (status.checked_at) {
    return {
      label: 'UP TO DATE',
      cls: 'border-emerald-500/35 bg-emerald-500/10 text-emerald-300',
    }
  }
  return {
    label: 'LOCAL',
    cls: 'border-slate-700 bg-slate-800 text-slate-300',
  }
})

function appendClientUpdateLog(step: string, message: string, level = 'info') {
  clientUpdateLogs.value = [
    ...clientUpdateLogs.value,
    {
      ts: new Date().toISOString(),
      step,
      message,
      level,
    },
  ]
}

function stopUpdateTimers() {
  if (updatePollTimer !== null) {
    window.clearInterval(updatePollTimer)
    updatePollTimer = null
  }
  if (restartPollTimer !== null) {
    window.clearInterval(restartPollTimer)
    restartPollTimer = null
  }
  if (reloadTimer !== null) {
    window.clearTimeout(reloadTimer)
    reloadTimer = null
  }
}

function enterRestartWait(oldBootId: string | null) {
  if (waitingForRestart.value) return
  waitingForRestart.value = true
  confirmingUpdate.value = false
  sawHealthDisconnect = false
  if (updatePollTimer !== null) {
    window.clearInterval(updatePollTimer)
    updatePollTimer = null
  }
  appendClientUpdateLog('restarting', 'Waiting for server container to restart...')

  restartPollTimer = window.setInterval(async () => {
    if (restartPollInFlight) return
    restartPollInFlight = true
    try {
      const res = await fetch('/api/health', { cache: 'no-store' })
      if (!res.ok) {
        sawHealthDisconnect = true
        return
      }
      const data = (await res.json()) as { boot_id?: string }
      const newBootId = data.boot_id
      const restarted =
        (Boolean(oldBootId) && Boolean(newBootId) && newBootId !== oldBootId) ||
        (!oldBootId && sawHealthDisconnect)
      if (restarted) {
        if (restartPollTimer !== null) {
          window.clearInterval(restartPollTimer)
          restartPollTimer = null
        }
        appendClientUpdateLog('restarting', 'Server back online! Reloading...')
        flashStatus('Server restarted into new version')
        reloadTimer = window.setTimeout(() => {
          window.location.reload()
        }, 600)
      }
    } catch {
      sawHealthDisconnect = true
    } finally {
      restartPollInFlight = false
    }
  }, 1000)
}

function startUpdatePolling() {
  if (updatePollTimer !== null) return
  updatePollTimer = window.setInterval(async () => {
    if (updatePollInFlight) return
    updatePollInFlight = true
    try {
      const res = await fetch('/api/system/update/status?fetch=false', { cache: 'no-store' })
      if (!res.ok) {
        return
      }
      const data = (await res.json()) as SystemUpdateStatus
      updateStatus.value = data
      if (data.phase === 'restarting') {
        enterRestartWait(preUpdateBootId.value ?? data.boot_id)
      } else if (!data.updating) {
        if (updatePollTimer !== null) {
          window.clearInterval(updatePollTimer)
          updatePollTimer = null
        }
        if (data.phase === 'up_to_date') {
          flashStatus('Already up to date')
        } else if (data.phase === 'error') {
          flashStatus(data.error ?? 'System update failed')
        }
      }
    } catch {
      enterRestartWait(preUpdateBootId.value)
    } finally {
      updatePollInFlight = false
    }
  }, 600)
}

async function fetchUpdateStatus(fetchRemote = true) {
  if (fetchRemote) {
    checkingUpdates.value = true
    confirmingUpdate.value = false
  }
  try {
    const res = await fetch(
      `/api/system/update/status?fetch=${fetchRemote ? 'true' : 'false'}`,
      { cache: 'no-store' },
    )
    if (!res.ok) {
      if (fetchRemote) {
        flashStatus('Failed to check for updates')
      }
      return
    }
    const data = (await res.json()) as SystemUpdateStatus
    updateStatus.value = data
    if (!preUpdateBootId.value && data.boot_id) {
      preUpdateBootId.value = data.boot_id
    }
    if (data.phase === 'restarting') {
      enterRestartWait(preUpdateBootId.value ?? data.boot_id)
    } else if (data.updating) {
      startUpdatePolling()
    } else if (fetchRemote) {
      if (data.error) {
        flashStatus(`Update check failed: ${data.error}`)
      } else if (data.update_available) {
        flashStatus(`${data.behind_count} incoming commit(s) found on origin/${data.branch}`)
      } else {
        flashStatus('System is up to date')
      }
    }
  } catch {
    if (fetchRemote) {
      flashStatus('Network error checking for updates')
    }
  } finally {
    if (fetchRemote) {
      checkingUpdates.value = false
    }
  }
}

async function confirmAndApplyUpdate() {
  confirmingUpdate.value = false
  startingUpdate.value = true
  waitingForRestart.value = false
  clientUpdateLogs.value = []
  preUpdateBootId.value = updateStatus.value?.boot_id ?? preUpdateBootId.value

  try {
    const res = await fetch('/api/system/update/apply', {
      method: 'POST',
      cache: 'no-store',
    })
    if (!res.ok) {
      let detail = `Failed to start update (HTTP ${res.status})`
      try {
        const errBody = (await res.json()) as { detail?: string }
        if (errBody.detail) detail = errBody.detail
      } catch {
        // Ignore JSON parse failure
      }
      appendClientUpdateLog('error', detail, 'error')
      flashStatus(detail)
      return
    }
    const data = (await res.json()) as SystemUpdateStatus
    updateStatus.value = data
    if (data.boot_id) {
      preUpdateBootId.value = data.boot_id
    }
    flashStatus('Update started...')
    if (data.phase === 'restarting') {
      enterRestartWait(preUpdateBootId.value)
    } else {
      startUpdatePolling()
    }
  } catch {
    appendClientUpdateLog('error', 'Network error starting update', 'error')
    flashStatus('Network error starting update')
  } finally {
    startingUpdate.value = false
  }
}

async function exportSystemBackup() {
  exportingBackup.value = true
  backupStatusMsg.value = null
  try {
    const res = await fetch('/api/system/backup/export', { cache: 'no-store' })
    if (!res.ok) {
      throw new Error(`Export failed (HTTP ${res.status})`)
    }
    const blob = await res.blob()
    const disposition = res.headers.get('content-disposition') ?? ''
    const match = /filename="?([^";\n]+)"?/i.exec(disposition)
    const filename = match?.[1]?.trim() || 'stance-hrzn-backup.json'
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(url)
    backupStatusMsg.value = { text: `Downloaded ${filename}`, isError: false }
    flashStatus('Backup downloaded')
  } catch (err) {
    const msg = err instanceof Error ? err.message : 'Failed to export backup'
    backupStatusMsg.value = { text: msg, isError: true }
    flashStatus(msg)
  } finally {
    exportingBackup.value = false
  }
}

function triggerBackupFileSelect() {
  backupFileInput.value?.click()
}

async function handleBackupFileSelect(event: Event) {
  const input = event.target as HTMLInputElement | null
  const files = input?.files
  if (!files || files.length === 0) return

  importingBackup.value = true
  backupStatusMsg.value = null

  try {
    let bundleConfig: Record<string, unknown> | null = null
    const extraFiles: Record<string, unknown> = {}

    for (const file of Array.from(files)) {
      const text = await file.text()
      const parsed = JSON.parse(text) as unknown
      if (typeof parsed === 'object' && parsed !== null && !Array.isArray(parsed)) {
        const obj = parsed as Record<string, unknown>
        if (
          obj.schema === 'stance-hrzn-backup-v1' ||
          (('config' in obj || 'extra_data_files' in obj) && !('servo_closed_us' in obj))
        ) {
          if (obj.config && typeof obj.config === 'object' && !Array.isArray(obj.config)) {
            bundleConfig = obj.config as Record<string, unknown>
          }
          if (
            obj.extra_data_files &&
            typeof obj.extra_data_files === 'object' &&
            !Array.isArray(obj.extra_data_files)
          ) {
            Object.assign(extraFiles, obj.extra_data_files as Record<string, unknown>)
          }
        } else if (
          file.name.toLowerCase() === 'config.json' ||
          'servo_closed_us' in obj ||
          'plugin_configs' in obj ||
          'grid_slots' in obj
        ) {
          bundleConfig = obj
        } else {
          extraFiles[file.name] = obj
        }
      } else if (Array.isArray(parsed)) {
        extraFiles[file.name] = parsed
      } else {
        throw new Error(`Unsupported JSON format in ${file.name}`)
      }
    }

    const res = await fetch('/api/system/backup/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      cache: 'no-store',
      body: JSON.stringify({
        schema: 'stance-hrzn-backup-v1',
        config: bundleConfig,
        extra_data_files: extraFiles,
      }),
    })

    if (!res.ok) {
      let detail = `Import failed (HTTP ${res.status})`
      try {
        const errBody = (await res.json()) as { detail?: string }
        if (errBody.detail) detail = errBody.detail
      } catch {
        // Ignore JSON parse failure
      }
      throw new Error(detail)
    }

    const data = (await res.json()) as {
      ok: boolean
      config_restored: boolean
      restored_files: string[]
      state?: StateSnapshot
    }
    if (data.state && window.__HRZN_APPLY_STATE__) {
      await window.__HRZN_APPLY_STATE__(data.state)
    }

    const restoredItems: string[] = []
    if (data.config_restored) restoredItems.push('config.json')
    if (Array.isArray(data.restored_files)) {
      restoredItems.push(...data.restored_files)
    }
    const summary = restoredItems.length > 0 ? restoredItems.join(' + ') : 'backup'
    backupStatusMsg.value = { text: `Restored ${summary}`, isError: false }
    flashStatus(`Imported ${summary}`)
  } catch (err) {
    const msg = err instanceof Error ? err.message : 'Failed to import backup'
    backupStatusMsg.value = { text: msg, isError: true }
    flashStatus(msg)
  } finally {
    importingBackup.value = false
    if (input) input.value = ''
  }
}

watch(
  () => combinedUpdateLogs.value.length,
  async () => {
    await nextTick()
    if (updateLogContainer.value) {
      updateLogContainer.value.scrollTop = updateLogContainer.value.scrollHeight
    }
  },
)

onMounted(() => {
  void fetchUpdateStatus(false)
})

onBeforeUnmount(() => {
  stopUpdateTimers()
})

const estimatedPulseUs = computed(() => {
  const span = config.servo_open_us - config.servo_closed_us
  return Math.round(config.servo_closed_us + (span * config.target_angle_pct) / 100)
})

const brightnessPct = computed(() => Math.round((config.brightness / 255) * 100))

const formattedUptime = computed(() => {
  const s = device.uptime_s
  const hrs = Math.floor(s / 3600)
  const mins = Math.floor((s % 3600) / 60)
  const secs = s % 60
  return `${String(hrs).padStart(2, '0')}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`
})

const visibleLogs = computed(() => [...combinedLogs.value].reverse())

const mqttBadge = computed(() => {
  if (mqttStatus.connected) {
    return {
      label: 'Connected',
      dot: 'bg-emerald-400',
      cls: 'border-emerald-400/50 bg-emerald-500/15 text-emerald-200',
    }
  }
  if (mqttStatus.enabled && mqttStatus.connection_state === 'connecting') {
    return {
      label: 'Connecting...',
      dot: 'bg-cyan-400 animate-pulse',
      cls: 'border-cyan-400/50 bg-cyan-500/15 text-cyan-200',
    }
  }
  if (mqttStatus.last_error && mqttStatus.enabled) {
    return {
      label: 'Disconnected',
      dot: 'bg-rose-400',
      cls: 'border-rose-500/40 bg-rose-500/15 text-rose-200',
    }
  }
  return {
    label: 'Disconnected',
    dot: 'bg-slate-500',
    cls: 'border-slate-700 bg-slate-800/80 text-slate-300',
  }
})

async function toggleHaMqtt(enabled: boolean) {
  mqttFeedback.value = null
  config.ha_mqtt.enabled = enabled
  const ok = await saveMqttConfig(
    { enabled },
    enabled ? 'Home Assistant MQTT enabled' : 'Home Assistant MQTT disabled',
  )
  if (ok && enabled && !config.ha_mqtt.broker_host.trim()) {
    mqttFeedback.value = {
      text: 'MQTT enabled — enter Broker Host and click Save or Test Connection.',
      isError: false,
    }
  }
}

async function handleSaveMqtt() {
  mqttFeedback.value = null
  const ok = await saveMqttConfig(undefined, 'Home Assistant MQTT settings saved')
  if (ok) {
    mqttFeedback.value = {
      text: config.ha_mqtt.enabled
        ? 'MQTT settings saved and worker notified.'
        : 'MQTT settings saved.',
      isError: false,
    }
  } else {
    mqttFeedback.value = { text: 'Failed to save MQTT settings', isError: true }
  }
}

async function handleTestMqtt() {
  testingMqtt.value = true
  mqttFeedback.value = null
  try {
    const res = await testMqttConnection()
    if (res.ok) {
      mqttFeedback.value = {
        text: res.message || 'Connected and Home Assistant discovery payloads published.',
        isError: false,
      }
    } else {
      mqttFeedback.value = {
        text: res.error || 'Failed to connect to MQTT broker.',
        isError: true,
      }
    }
  } finally {
    testingMqtt.value = false
  }
}

function applyResolution(w: number, h: number) {
  config.display_width = w
  config.display_height = h
  hasUnsavedConfig.value = true
}

function formatLogTime(iso: string): string {
  const idx = iso.indexOf('T')
  if (idx === -1) return iso
  return iso.slice(idx + 1, idx + 9)
}
</script>

<template>
  <div class="grid gap-6 lg:grid-cols-12">
    <!-- Left Column: Telemetry, TFT Preview & Display/Stream Settings -->
    <section class="space-y-6 lg:col-span-5">
      <!-- Device Telemetry & Headless Stream Preview -->
      <div class="rounded-xl border border-slate-800 bg-slate-900/60 p-5 shadow-lg">
        <div class="mb-4 flex items-center justify-between gap-2">
          <div>
            <h2 class="font-mono text-sm font-semibold uppercase tracking-wider text-cyan-300">
              Hardware Telemetry &amp; Stream
            </h2>
            <p class="text-xs text-slate-400">
              Engine:
              <span
                class="font-mono"
                :class="rendererMode === 'playwright' ? 'text-emerald-300' : 'text-amber-300'"
              >
                {{ rendererMode === 'playwright' ? 'Playwright Chromium' : 'Pillow Fallback' }}
              </span>
              <span v-if="displayBlanked" class="ml-1.5 font-mono text-amber-300">
                · Paused (Flap Closed)
              </span>
            </p>
          </div>

          <button
            type="button"
            class="rounded-md border border-slate-700 bg-slate-800 px-2.5 py-1 font-mono text-xs text-slate-300 transition hover:border-cyan-500/50 hover:text-cyan-200"
            @click="showMirroredThumb = !showMirroredThumb"
          >
            {{ showMirroredThumb ? 'Show Upright' : 'Show TFT Mirror' }}
          </button>
        </div>

        <div class="overflow-hidden rounded-lg border border-cyan-500/30 bg-black p-2">
          <img
            :src="previewDataUrl"
            alt="HRZN-01 Stream Preview"
            class="mx-auto max-h-[220px] w-full rounded object-contain transition-transform duration-200"
            :class="showMirroredThumb ? '-scale-y-100' : ''"
          />
        </div>

        <div class="mt-4 grid grid-cols-4 gap-2 text-center font-mono text-xs">
          <div class="rounded-lg border border-slate-800 bg-slate-950/60 p-2">
            <div class="text-[10px] text-slate-500">RSSI</div>
            <div class="text-slate-200">{{ device.rssi_dbm !== null ? `${device.rssi_dbm} dBm` : '--' }}</div>
          </div>
          <div class="rounded-lg border border-slate-800 bg-slate-950/60 p-2">
            <div class="text-[10px] text-slate-500">HEAP</div>
            <div class="text-slate-200">
              {{ device.free_heap !== null ? `${Math.round(device.free_heap / 1024)} KB` : '--' }}
            </div>
          </div>
          <div class="rounded-lg border border-slate-800 bg-slate-950/60 p-2">
            <div class="text-[10px] text-slate-500">DEV FPS</div>
            <div class="text-emerald-300">{{ device.connected ? device.fps.toFixed(1) : '0.0' }}</div>
          </div>
          <div class="rounded-lg border border-slate-800 bg-slate-950/60 p-2">
            <div class="text-[10px] text-slate-500">UPTIME</div>
            <div class="text-slate-200">{{ device.connected ? formattedUptime : '--:--:--' }}</div>
          </div>
        </div>

        <div class="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2 font-mono text-[11px] text-slate-400">
          <span>ID: <span class="text-slate-200">{{ device.device_id ?? 'unpaired' }}</span></span>
          <span>FW: <span class="text-slate-200">{{ device.fw_version ?? '--' }}</span></span>
          <span>HW TFT: <span class="text-slate-200">{{ device.display_width }}×{{ device.display_height }}</span></span>
        </div>
      </div>

      <!-- System & GitHub One-Click Updates -->
      <div class="rounded-xl border border-slate-800 bg-slate-900/60 p-5 shadow-lg">
        <div class="mb-4 flex items-start justify-between gap-2">
          <div>
            <h2 class="font-mono text-sm font-semibold uppercase tracking-wider text-cyan-300">
              System &amp; Updates
            </h2>
            <p class="text-xs text-slate-400">
              GitHub fast-forward updater with automatic dependency &amp; container restart
            </p>
          </div>
          <span
            class="shrink-0 rounded border px-2 py-0.5 font-mono text-[10px] font-semibold uppercase"
            :class="updateBadge.cls"
          >
            {{ updateBadge.label }}
          </span>
        </div>

        <!-- Current Version Info -->
        <div class="rounded-lg border border-slate-800 bg-slate-950/60 p-3 font-mono text-xs">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="rounded border border-cyan-500/30 bg-cyan-500/10 px-2 py-0.5 text-[11px] text-cyan-200">
                {{ updateStatus?.branch ?? '--' }}
              </span>
              <span class="rounded border border-slate-700 bg-slate-900 px-2 py-0.5 text-[11px] text-slate-200">
                {{ updateStatus?.current_commit ?? '-------' }}
              </span>
              <span
                v-if="updateStatus?.dirty"
                class="rounded border border-amber-500/40 bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-300"
                :title="`Modified tracked files: ${updateStatus.dirty_files.join(', ')}`"
              >
                DIRTY ({{ updateStatus.dirty_files.length }})
              </span>
            </div>
            <span v-if="updateStatus?.checked_at" class="text-[10px] text-slate-500">
              Checked {{ formatLogTime(updateStatus.checked_at) }} UTC
            </span>
          </div>
          <p class="mt-2 break-words text-[11px] text-slate-300">
            {{ updateStatus?.current_message ?? 'Reading repository version...' }}
          </p>
        </div>

        <!-- Incoming Update Highlight -->
        <div
          v-if="updateStatus?.update_available"
          class="mt-3 rounded-lg border border-emerald-500/40 bg-emerald-500/10 p-3 font-mono text-xs"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <span class="text-[10px] font-semibold uppercase tracking-wider text-emerald-300">
                Incoming on origin/{{ updateStatus.branch }}
              </span>
              <span class="rounded border border-emerald-400/40 bg-emerald-500/20 px-1.5 py-0.5 text-[11px] text-emerald-200">
                {{ updateStatus.remote_commit ?? '-------' }}
              </span>
            </div>
            <span class="text-[11px] text-emerald-300">
              +{{ updateStatus.behind_count }} commit{{ updateStatus.behind_count === 1 ? '' : 's' }}
            </span>
          </div>

          <p class="mt-1.5 break-words text-[11px] text-emerald-100">
            {{ updateStatus.remote_message }}
          </p>

          <div
            v-if="updateStatus.incoming_commits.length > 1"
            class="mt-2 max-h-24 space-y-1 overflow-y-auto border-t border-emerald-500/20 pt-2 text-[10px] text-emerald-200/80"
          >
            <div
              v-for="commit in updateStatus.incoming_commits"
              :key="commit.hash"
              class="flex items-start gap-2"
            >
              <span class="shrink-0 text-emerald-300">{{ commit.hash }}</span>
              <span class="truncate">{{ commit.message }}</span>
            </div>
          </div>

          <div v-if="hasPipChanges || hasWebChanges" class="mt-2 flex flex-wrap gap-1.5 text-[10px]">
            <span
              v-if="hasPipChanges"
              class="rounded border border-cyan-500/30 bg-cyan-500/15 px-1.5 py-0.5 text-cyan-200"
            >
              pip install
            </span>
            <span
              v-if="hasWebChanges"
              class="rounded border border-cyan-500/30 bg-cyan-500/15 px-1.5 py-0.5 text-cyan-200"
            >
              web/ rebuild
            </span>
          </div>
        </div>

        <!-- Error Banner -->
        <div
          v-if="updateStatus?.error"
          class="mt-3 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 font-mono text-[11px] text-rose-200"
        >
          {{ updateStatus.error }}
        </div>

        <!-- Dirty Working Tree Warning -->
        <div
          v-if="updateStatus?.dirty && updateStatus?.update_available"
          class="mt-3 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 font-mono text-[11px] text-amber-200"
        >
          Local tracked changes detected ({{ updateStatus.dirty_files.join(', ') }}).
          <code class="text-amber-100">git pull --ff-only</code> may abort if files conflict.
        </div>

        <!-- Action Buttons -->
        <div class="mt-4 grid grid-cols-2 gap-3">
          <button
            type="button"
            :disabled="checkingUpdates || isUpdateBusy"
            class="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs font-semibold text-slate-200 transition hover:border-cyan-500/50 hover:text-cyan-200 disabled:opacity-50"
            @click="fetchUpdateStatus(true)"
          >
            {{ checkingUpdates ? 'Checking...' : 'Check for Updates' }}
          </button>

          <button
            type="button"
            :disabled="!canPullAndRestart"
            class="rounded-lg px-3 py-2 font-mono text-xs font-semibold transition disabled:opacity-40"
            :class="
              canPullAndRestart
                ? 'bg-emerald-500 text-slate-950 hover:bg-emerald-400'
                : 'border border-slate-700 bg-slate-950 text-slate-400'
            "
            @click="confirmingUpdate = true"
          >
            {{
              waitingForRestart
                ? 'Restarting...'
                : isUpdateBusy
                  ? 'Updating...'
                  : 'Pull & Restart'
            }}
          </button>
        </div>

        <!-- Inline Confirmation Prompt -->
        <div
          v-if="confirmingUpdate"
          class="mt-3 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs"
        >
          <p class="font-mono text-[11px] text-amber-200">
            Pull {{ updateStatus?.behind_count ?? 1 }} commit(s) from
            <code>origin/{{ updateStatus?.branch }}</code> and restart the STANCE-HRZN-LINK
            container? Active WebSocket connections will briefly reconnect.
          </p>
          <div class="mt-2.5 flex justify-end gap-2 font-mono text-xs">
            <button
              type="button"
              class="rounded-md border border-slate-700 bg-slate-950 px-3 py-1 text-slate-300 hover:border-slate-500"
              @click="confirmingUpdate = false"
            >
              Cancel
            </button>
            <button
              type="button"
              class="rounded-md bg-emerald-500 px-3 py-1 font-semibold text-slate-950 hover:bg-emerald-400"
              @click="confirmAndApplyUpdate"
            >
              Confirm Pull &amp; Restart
            </button>
          </div>
        </div>

        <!-- Live Step Log Output -->
        <div v-if="combinedUpdateLogs.length > 0 || isUpdateBusy" class="mt-4">
          <div class="mb-1.5 flex items-center justify-between font-mono text-[10px] uppercase tracking-wider text-slate-400">
            <span>Update Step Log</span>
            <span class="text-cyan-300">{{ waitingForRestart ? 'reconnecting' : updateStatus?.phase }}</span>
          </div>
          <div
            ref="updateLogContainer"
            class="h-44 overflow-y-auto rounded-lg border border-slate-800 bg-slate-950 p-2.5 font-mono text-[11px]"
          >
            <div
              v-for="(entry, idx) in combinedUpdateLogs"
              :key="`${entry.ts}-${idx}`"
              class="flex items-start gap-2 border-b border-slate-900/80 py-1 last:border-b-0"
            >
              <span class="shrink-0 text-slate-500">{{ formatLogTime(entry.ts) }}</span>
              <span
                class="shrink-0 rounded px-1.5 py-0.2 text-[10px] uppercase"
                :class="
                  entry.level === 'error'
                    ? 'bg-rose-500/20 text-rose-300'
                    : entry.level === 'warn'
                      ? 'bg-amber-500/20 text-amber-300'
                      : 'bg-cyan-500/15 text-cyan-300'
                "
              >
                {{ entry.step }}
              </span>
              <span
                class="break-all"
                :class="entry.level === 'error' ? 'text-rose-200' : 'text-slate-300'"
              >
                {{ entry.message }}
              </span>
            </div>
          </div>
        </div>

        <!-- Configuration & Token Backup -->
        <div class="mt-4 border-t border-slate-800/80 pt-4">
          <div class="mb-2.5 flex items-center justify-between gap-2">
            <div>
              <h3 class="font-mono text-xs font-semibold uppercase tracking-wider text-slate-300">
                Configuration &amp; Token Backup
              </h3>
              <p class="text-[11px] text-slate-400">
                Export a full snapshot or import <code>data/config.json</code> + <code>spotify_tokens.json</code> directly
              </p>
            </div>
          </div>

          <input
            ref="backupFileInput"
            type="file"
            accept=".json,application/json"
            multiple
            class="hidden"
            @change="handleBackupFileSelect"
          />

          <div class="grid grid-cols-2 gap-3">
            <button
              type="button"
              :disabled="exportingBackup || importingBackup || isUpdateBusy"
              class="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs font-semibold text-slate-200 transition hover:border-cyan-500/50 hover:text-cyan-200 disabled:opacity-50"
              @click="exportSystemBackup"
            >
              {{ exportingBackup ? 'Exporting...' : '↓ Export Backup' }}
            </button>

            <button
              type="button"
              :disabled="importingBackup || exportingBackup || isUpdateBusy"
              class="rounded-lg border border-cyan-500/40 bg-cyan-500/10 px-3 py-2 font-mono text-xs font-semibold text-cyan-200 transition hover:bg-cyan-500/20 disabled:opacity-50"
              @click="triggerBackupFileSelect"
            >
              {{ importingBackup ? 'Importing...' : '↑ Import Config / Tokens' }}
            </button>
          </div>

          <div
            v-if="backupStatusMsg"
            class="mt-2.5 rounded-lg border px-3 py-2 font-mono text-[11px]"
            :class="
              backupStatusMsg.isError
                ? 'border-rose-500/40 bg-rose-500/10 text-rose-200'
                : 'border-emerald-500/40 bg-emerald-500/10 text-emerald-200'
            "
          >
            {{ backupStatusMsg.text }}
          </div>
        </div>
      </div>

      <!-- TFT Resolution & Stream Pipeline Settings -->
      <div
        class="rounded-xl border border-slate-800 bg-slate-900/60 p-5 shadow-lg"
        @input="hasUnsavedConfig = true"
        @change="hasUnsavedConfig = true"
      >
        <h2 class="mb-4 font-mono text-sm font-semibold uppercase tracking-wider text-cyan-300">
          TFT Resolution &amp; Stream Pipeline
        </h2>

        <div class="space-y-4 text-sm">
          <div>
            <label class="mb-1.5 block text-xs text-slate-400">Resolution Presets</label>
            <div class="grid grid-cols-3 gap-2 font-mono text-xs">
              <button
                v-for="res in [
                  { label: '480×320', w: 480, h: 320 },
                  { label: '320×240', w: 320, h: 240 },
                  { label: '240×240', w: 240, h: 240 },
                ]"
                :key="res.label"
                type="button"
                class="rounded-md border px-2 py-1.5 transition"
                :class="
                  config.display_width === res.w && config.display_height === res.h
                    ? 'border-cyan-400/60 bg-cyan-500/20 text-cyan-200'
                    : 'border-slate-700 bg-slate-950 text-slate-300 hover:border-cyan-500/40'
                "
                @click="applyResolution(res.w, res.h)"
              >
                {{ res.label }}
              </button>
            </div>
          </div>

          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="mb-1 block text-xs text-slate-400">Canvas Width (px)</label>
              <input
                v-model.number="config.display_width"
                type="number"
                min="120"
                max="800"
                class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 focus:border-cyan-500 focus:outline-none"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs text-slate-400">Canvas Height (px)</label>
              <input
                v-model.number="config.display_height"
                type="number"
                min="120"
                max="800"
                class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 focus:border-cyan-500 focus:outline-none"
              />
            </div>
          </div>

          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="mb-1 block text-xs text-slate-400">Stream Format</label>
              <select
                v-model="config.frame_format"
                class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 focus:border-cyan-500 focus:outline-none"
              >
                <option value="RGB565">RGB565 (Raw)</option>
                <option value="JPEG">JPEG (Compressed)</option>
              </select>
            </div>
            <div>
              <label class="mb-1 flex justify-between text-xs text-slate-400">
                <span>Target FPS</span>
                <span class="font-mono text-cyan-300">{{ config.target_fps.toFixed(1) }}</span>
              </label>
              <input
                v-model.number="config.target_fps"
                type="range"
                min="0.5"
                max="15"
                step="0.5"
                class="mt-2 w-full"
              />
            </div>
          </div>

          <div>
            <label class="mb-1 block text-xs text-slate-400">HUD Title</label>
            <input
              v-model="config.hud_title"
              type="text"
              maxlength="32"
              class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 focus:border-cyan-500 focus:outline-none"
            />
          </div>

          <div>
            <label class="mb-1 block text-xs text-slate-400">HUD Subtitle</label>
            <input
              v-model="config.hud_subtitle"
              type="text"
              maxlength="40"
              class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 focus:border-cyan-500 focus:outline-none"
            />
          </div>

          <label class="flex cursor-pointer items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2.5">
            <span class="text-xs text-slate-300">Vertically Mirror Frames for Combiner Film</span>
            <input
              v-model="config.mirror_vertical"
              type="checkbox"
              class="h-4 w-4 rounded border-slate-600 bg-slate-900 accent-cyan-400"
            />
          </label>

          <button
            type="button"
            :disabled="saving"
            class="w-full rounded-lg bg-cyan-500/20 px-4 py-2 font-mono text-xs font-semibold text-cyan-200 ring-1 ring-cyan-500/40 transition hover:bg-cyan-500/30 disabled:opacity-50"
            @click="saveHardwareConfig"
          >
            {{ saving ? 'Saving...' : 'Apply Display & Stream Settings' }}
          </button>
        </div>
      </div>
    </section>

    <!-- Right Column: Motorized Flap, Servo Endpoints, Backlight & WS Logs -->
    <section class="space-y-6 lg:col-span-7">
      <!-- Motorized Flap Control Card -->
      <div class="rounded-xl border border-slate-800 bg-slate-900/60 p-5 shadow-lg">
        <div class="mb-4 flex items-center justify-between">
          <div>
            <h2 class="font-mono text-sm font-semibold uppercase tracking-wider text-cyan-300">
              Motorized Flap Actuator
            </h2>
            <p class="text-xs text-slate-400">
              Cosine-eased <code class="text-slate-300">writeMicroseconds()</code> sweep with auto-detach
            </p>
          </div>
          <div class="rounded-md border border-slate-800 bg-slate-950 px-3 py-1 font-mono text-xs">
            <span class="text-slate-400">PULSE: </span>
            <span class="text-cyan-300">{{ device.connected ? device.servo_us : estimatedPulseUs }} µs</span>
            <span class="ml-2 text-[10px]" :class="device.servo_attached ? 'text-amber-300' : 'text-slate-500'">
              {{ device.servo_attached ? 'ACTIVE' : 'DETACHED' }}
            </span>
          </div>
        </div>

        <div class="grid grid-cols-3 gap-3">
          <button
            type="button"
            class="rounded-lg border px-4 py-3 font-mono text-sm font-semibold transition"
            :class="
              config.flap_state === 'open'
                ? 'border-emerald-400/60 bg-emerald-500/20 text-emerald-200'
                : 'border-slate-700 bg-slate-950/60 text-slate-300 hover:border-emerald-500/40'
            "
            @click="sendFlapMove('open', 100)"
          >
            OPEN (100%)
          </button>
          <button
            type="button"
            class="rounded-lg border px-4 py-3 font-mono text-sm font-semibold transition"
            :class="
              config.flap_state === 'custom' && config.target_angle_pct === 50
                ? 'border-cyan-400/60 bg-cyan-500/20 text-cyan-200'
                : 'border-slate-700 bg-slate-950/60 text-slate-300 hover:border-cyan-500/40'
            "
            @click="sendFlapMove('custom', 50)"
          >
            HALF (50%)
          </button>
          <button
            type="button"
            class="rounded-lg border px-4 py-3 font-mono text-sm font-semibold transition"
            :class="
              config.flap_state === 'closed'
                ? 'border-amber-400/60 bg-amber-500/20 text-amber-200'
                : 'border-slate-700 bg-slate-950/60 text-slate-300 hover:border-amber-500/40'
            "
            @click="sendFlapMove('closed', 0)"
          >
            CLOSE (0%)
          </button>
        </div>

        <div class="mt-5">
          <div class="mb-1.5 flex items-center justify-between text-xs">
            <span class="text-slate-400">Custom Deployment Angle</span>
            <span class="font-mono text-cyan-300">
              {{ config.target_angle_pct }}% ({{ estimatedPulseUs }} µs)
            </span>
          </div>
          <input
            v-model.number="config.target_angle_pct"
            type="range"
            min="0"
            max="100"
            step="1"
            class="w-full"
            @change="sendFlapMove('custom', config.target_angle_pct)"
          />
        </div>

        <!-- Auto-Off Display When Flap Is Closed Toggle -->
        <div class="mt-5 flex items-center justify-between gap-4 rounded-lg border border-slate-800 bg-slate-950/60 px-3.5 py-3">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <span class="text-xs font-medium text-slate-200">
                Auto-Off Screen When Flap Closed
              </span>
              <span
                v-if="flapTransitioning"
                class="rounded border border-cyan-500/40 bg-cyan-500/15 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-cyan-200"
              >
                CLOSING · BLANKING SOON
              </span>
              <span
                v-else-if="displayBlanked"
                class="rounded border border-amber-500/40 bg-amber-500/15 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-amber-200"
              >
                SCREEN AUTO-BLANKED · STREAM PAUSED
              </span>
            </div>
            <p class="mt-0.5 text-[11px] text-slate-400">
              Blanks TFT backlight (0) &amp; pauses streaming once flap closes; restores target brightness on open
            </p>
          </div>

          <button
            type="button"
            role="switch"
            :aria-checked="config.autoOffWhenFlapClosed"
            :disabled="saving"
            class="relative inline-flex h-6 w-11 shrink-0 cursor-pointer items-center rounded-full border transition-colors focus:outline-none focus:ring-2 focus:ring-cyan-500/50 disabled:cursor-not-allowed disabled:opacity-50"
            :class="
              config.autoOffWhenFlapClosed
                ? 'border-cyan-400/60 bg-cyan-500/30'
                : 'border-slate-700 bg-slate-800'
            "
            @click="setAutoOffWhenFlapClosed(!config.autoOffWhenFlapClosed)"
          >
            <span
              class="inline-block h-4 w-4 transform rounded-full transition-transform"
              :class="
                config.autoOffWhenFlapClosed
                  ? 'translate-x-6 bg-cyan-300'
                  : 'translate-x-1 bg-slate-400'
              "
            />
          </button>
        </div>
      </div>

      <!-- Servo Pulse Endpoint Calibration Card -->
      <div
        class="rounded-xl border border-slate-800 bg-slate-900/60 p-5 shadow-lg"
        @input="hasUnsavedConfig = true"
        @change="hasUnsavedConfig = true"
      >
        <div class="mb-4 flex items-center justify-between">
          <div>
            <h2 class="font-mono text-sm font-semibold uppercase tracking-wider text-cyan-300">
              Servo Endpoint Calibration
            </h2>
            <p class="text-xs text-slate-400">
              Persisted in STANCE-HRZN-LINK and pushed to HRZN-01 via <code class="text-slate-300">config_sync</code>
            </p>
          </div>
        </div>

        <div class="grid gap-5 sm:grid-cols-2">
          <div class="rounded-lg border border-slate-800 bg-slate-950/50 p-4">
            <div class="mb-2 flex items-center justify-between text-xs">
              <span class="text-slate-300">Closed Endpoint (0% · <code>closed_us</code>)</span>
              <span class="font-mono text-cyan-300">{{ config.servo_closed_us }} µs</span>
            </div>
            <input
              v-model.number="config.servo_closed_us"
              type="range"
              min="500"
              max="2500"
              step="10"
              class="w-full"
            />
            <div class="mt-2 flex items-center justify-between text-[11px] font-mono text-slate-500">
              <span>500 µs</span>
              <span>2500 µs</span>
            </div>
          </div>

          <div class="rounded-lg border border-slate-800 bg-slate-950/50 p-4">
            <div class="mb-2 flex items-center justify-between text-xs">
              <span class="text-slate-300">Open Endpoint (100% · <code>open_us</code>)</span>
              <span class="font-mono text-cyan-300">{{ config.servo_open_us }} µs</span>
            </div>
            <input
              v-model.number="config.servo_open_us"
              type="range"
              min="500"
              max="2500"
              step="10"
              class="w-full"
            />
            <div class="mt-2 flex items-center justify-between text-[11px] font-mono text-slate-500">
              <span>500 µs</span>
              <span>2500 µs</span>
            </div>
          </div>

          <div class="rounded-lg border border-slate-800 bg-slate-950/50 p-4">
            <div class="mb-2 flex items-center justify-between text-xs">
              <span class="text-slate-300">Sweep Duration</span>
              <span class="font-mono text-cyan-300">{{ config.sweep_duration_ms }} ms</span>
            </div>
            <input
              v-model.number="config.sweep_duration_ms"
              type="range"
              min="150"
              max="3000"
              step="50"
              class="w-full"
            />
          </div>

          <div class="rounded-lg border border-slate-800 bg-slate-950/50 p-4">
            <div class="mb-2 flex items-center justify-between text-xs">
              <span class="text-slate-300">Settle Detach Delay</span>
              <span class="font-mono text-cyan-300">{{ config.settle_detach_ms }} ms</span>
            </div>
            <input
              v-model.number="config.settle_detach_ms"
              type="range"
              min="50"
              max="1500"
              step="25"
              class="w-full"
            />
          </div>
        </div>

        <div class="mt-4 flex justify-end">
          <button
            type="button"
            :disabled="saving"
            class="rounded-lg bg-cyan-500 px-5 py-2 font-mono text-xs font-semibold text-slate-950 transition hover:bg-cyan-400 disabled:opacity-50"
            @click="saveHardwareConfig"
          >
            {{ saving ? 'Syncing...' : 'Save & Sync Servo Limits' }}
          </button>
        </div>
      </div>

      <!-- Display Backlight Brightness Card -->
      <div class="rounded-xl border border-slate-800 bg-slate-900/60 p-5 shadow-lg">
        <div class="mb-4 flex items-center justify-between">
          <div>
            <h2 class="font-mono text-sm font-semibold uppercase tracking-wider text-cyan-300">
              SPI TFT Backlight PWM
            </h2>
            <p class="text-xs text-slate-400">
              Adjust combiner display luminance for ambient desk lighting
            </p>
          </div>
          <div class="flex flex-wrap items-center justify-end gap-2">
            <span
              v-if="displayBlanked"
              class="rounded border border-amber-500/40 bg-amber-500/15 px-2 py-0.5 font-mono text-[10px] font-semibold uppercase text-amber-200"
            >
              AUTO-BLANKED (0) · TARGET SAVED
            </span>
            <span class="font-mono text-sm font-semibold text-cyan-300">
              {{ config.brightness }} / 255 ({{ brightnessPct }}%)
            </span>
          </div>
        </div>

        <input
          v-model.number="config.brightness"
          type="range"
          min="0"
          max="255"
          step="1"
          class="w-full"
          @change="sendBrightness(config.brightness)"
        />

        <div class="mt-4 flex flex-wrap gap-2">
          <button
            v-for="preset in [
              { label: 'OFF (0)', val: 0 },
              { label: 'NIGHT (64)', val: 64 },
              { label: 'DESK (150)', val: 150 },
              { label: 'DAY (220)', val: 220 },
              { label: 'MAX (255)', val: 255 },
            ]"
            :key="preset.val"
            type="button"
            class="rounded-md border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-xs text-slate-300 transition hover:border-cyan-500/50 hover:text-cyan-200"
            @click="sendBrightness(preset.val)"
          >
            {{ preset.label }}
          </button>
        </div>
      </div>

      <!-- Home Assistant (MQTT) Auto-Discovery Card -->
      <div
        class="rounded-xl border border-slate-800 bg-slate-900/60 p-5 shadow-lg"
        @input="hasUnsavedConfig = true"
        @change="hasUnsavedConfig = true"
      >
        <div class="mb-4 flex items-start justify-between gap-3">
          <div>
            <h2 class="font-mono text-sm font-semibold uppercase tracking-wider text-cyan-300">
              Home Assistant (MQTT)
            </h2>
            <p class="text-xs text-slate-400">
              Retained auto-discovery under <code class="text-slate-300">homeassistant/...</code> (flap, display, layout &amp; RSSI)
            </p>
          </div>
          <span
            class="inline-flex shrink-0 items-center gap-1.5 rounded border px-2.5 py-0.5 font-mono text-[11px] font-semibold"
            :class="mqttBadge.cls"
          >
            <span class="h-1.5 w-1.5 rounded-full" :class="mqttBadge.dot" />
            {{ mqttBadge.label }}
          </span>
        </div>

        <!-- Enable Home Assistant MQTT Toggle -->
        <div class="mb-4 flex items-center justify-between gap-4 rounded-lg border border-slate-800 bg-slate-950/60 px-3.5 py-3">
          <div class="min-w-0">
            <div class="text-xs font-medium text-slate-200">
              Enable Home Assistant MQTT
            </div>
            <p class="mt-0.5 text-[11px] text-slate-400">
              Publishes LWT availability on <code class="text-slate-300">{{ (config.ha_mqtt.topic_prefix || 'stance/hrzn01').replace(/^\/+|\/+$/g, '') || 'stance/hrzn01' }}/availability</code>
            </p>
          </div>

          <button
            type="button"
            role="switch"
            :aria-checked="config.ha_mqtt.enabled"
            :disabled="saving"
            class="relative inline-flex h-6 w-11 shrink-0 cursor-pointer items-center rounded-full border transition-colors focus:outline-none focus:ring-2 focus:ring-cyan-500/50 disabled:cursor-not-allowed disabled:opacity-50"
            :class="
              config.ha_mqtt.enabled
                ? 'border-cyan-400/60 bg-cyan-500/30'
                : 'border-slate-700 bg-slate-800'
            "
            @click="toggleHaMqtt(!config.ha_mqtt.enabled)"
          >
            <span
              class="inline-block h-4 w-4 transform rounded-full transition-transform"
              :class="
                config.ha_mqtt.enabled
                  ? 'translate-x-6 bg-cyan-300'
                  : 'translate-x-1 bg-slate-400'
              "
            />
          </button>
        </div>

        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="mb-1 block text-xs text-slate-400">Broker Host</label>
            <input
              v-model="config.ha_mqtt.broker_host"
              type="text"
              placeholder="192.168.1.10"
              class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 placeholder:text-slate-600 focus:border-cyan-500 focus:outline-none"
            />
          </div>

          <div>
            <label class="mb-1 block text-xs text-slate-400">Broker Port</label>
            <input
              v-model.number="config.ha_mqtt.broker_port"
              type="number"
              min="1"
              max="65535"
              placeholder="1883"
              class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 placeholder:text-slate-600 focus:border-cyan-500 focus:outline-none"
            />
          </div>

          <div>
            <label class="mb-1 block text-xs text-slate-400">Username</label>
            <input
              v-model="config.ha_mqtt.username"
              type="text"
              autocomplete="off"
              placeholder="Optional"
              class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 placeholder:text-slate-600 focus:border-cyan-500 focus:outline-none"
            />
          </div>

          <div>
            <label class="mb-1 block text-xs text-slate-400">Password</label>
            <div class="flex gap-1.5">
              <input
                v-model="config.ha_mqtt.password"
                :type="showMqttPassword ? 'text' : 'password'"
                autocomplete="new-password"
                placeholder="Optional"
                class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 placeholder:text-slate-600 focus:border-cyan-500 focus:outline-none"
              />
              <button
                type="button"
                class="shrink-0 rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-2 font-mono text-[11px] text-slate-300 hover:border-cyan-500/50 hover:text-cyan-200"
                @click="showMqttPassword = !showMqttPassword"
              >
                {{ showMqttPassword ? 'Hide' : 'Show' }}
              </button>
            </div>
          </div>
        </div>

        <div class="mt-3">
          <label class="mb-1 block text-xs text-slate-400">Topic Prefix</label>
          <input
            v-model="config.ha_mqtt.topic_prefix"
            type="text"
            placeholder="stance/hrzn01"
            class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 placeholder:text-slate-600 focus:border-cyan-500 focus:outline-none"
          />
        </div>

        <div
          v-if="mqttFeedback"
          class="mt-3 rounded-lg border px-3 py-2 font-mono text-[11px]"
          :class="
            mqttFeedback.isError
              ? 'border-rose-500/40 bg-rose-500/10 text-rose-200'
              : 'border-emerald-500/40 bg-emerald-500/10 text-emerald-200'
          "
        >
          {{ mqttFeedback.text }}
        </div>

        <div
          v-else-if="mqttStatus.last_error && mqttStatus.enabled && !mqttStatus.connected"
          class="mt-3 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 font-mono text-[11px] text-rose-200"
        >
          {{ mqttStatus.last_error }}
        </div>

        <div
          v-if="mqttStatus.last_discovery_at"
          class="mt-2 font-mono text-[10px] text-slate-500"
        >
          Last discovery publish: {{ formatLogTime(mqttStatus.last_discovery_at) }} UTC
        </div>

        <div class="mt-4 grid gap-3 sm:grid-cols-2">
          <button
            type="button"
            :disabled="saving || testingMqtt"
            class="rounded-lg bg-cyan-500/20 px-4 py-2 font-mono text-xs font-semibold text-cyan-200 ring-1 ring-cyan-500/40 transition hover:bg-cyan-500/30 disabled:opacity-50"
            @click="handleSaveMqtt"
          >
            {{ saving && !testingMqtt ? 'Saving...' : 'Save MQTT Settings' }}
          </button>

          <button
            type="button"
            :disabled="testingMqtt || saving"
            class="rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-4 py-2 font-mono text-xs font-semibold text-emerald-200 transition hover:bg-emerald-500/25 disabled:opacity-50"
            @click="handleTestMqtt"
          >
            {{ testingMqtt ? 'Testing...' : 'Test Connection / Re-Publish Discovery' }}
          </button>
        </div>
      </div>

      <!-- WebSocket Connection & Runtime Logs -->
      <div class="rounded-xl border border-slate-800 bg-slate-900/60 p-5 shadow-lg">
        <div class="mb-3 flex items-center justify-between gap-2">
          <div>
            <h2 class="font-mono text-sm font-semibold uppercase tracking-wider text-cyan-300">
              WebSocket Connection Logs
            </h2>
            <p class="text-xs text-slate-400">
              Live events from <code>/ws/device</code>, <code>/ws/ui</code>, and layout engine
            </p>
          </div>
          <div class="flex items-center gap-2 font-mono text-xs">
            <button
              type="button"
              class="rounded border border-slate-700 bg-slate-950 px-2.5 py-1 text-slate-300 hover:border-cyan-500/50"
              @click="pauseLogs = !pauseLogs"
            >
              {{ pauseLogs ? 'Resume' : 'Pause' }}
            </button>
            <button
              type="button"
              class="rounded border border-slate-700 bg-slate-950 px-2.5 py-1 text-slate-300 hover:border-amber-500/50"
              @click="clearClientLogs"
            >
              Clear Client
            </button>
          </div>
        </div>

        <div class="h-56 overflow-y-auto rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-[11px]">
          <div
            v-if="visibleLogs.length === 0"
            class="py-8 text-center text-slate-600"
          >
            No WebSocket events logged yet.
          </div>
          <div
            v-for="(entry, idx) in pauseLogs ? [] : visibleLogs"
            :key="`${entry.ts}-${idx}`"
            class="flex items-start gap-2 border-b border-slate-900/80 py-1 last:border-b-0"
          >
            <span class="shrink-0 text-slate-500">{{ formatLogTime(entry.ts) }}</span>
            <span
              class="shrink-0 rounded px-1.5 py-0.2 text-[10px] uppercase"
              :class="
                entry.level === 'error'
                  ? 'bg-rose-500/20 text-rose-300'
                  : entry.level === 'warn'
                    ? 'bg-amber-500/20 text-amber-300'
                    : 'bg-cyan-500/15 text-cyan-300'
              "
            >
              {{ entry.source }}
            </span>
            <span class="shrink-0 font-semibold text-slate-200">{{ entry.event }}</span>
            <span class="break-all text-slate-400">{{ entry.detail }}</span>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>
