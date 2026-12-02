<script setup lang="ts">
import { onMounted, onUnmounted } from 'vue'
import { RefreshCcw } from 'lucide-vue-next'
import TaskProgressPanel from '../components/TaskProgressPanel.vue'
import { useRunsStore } from '../stores/runs'
import { useProgressStore } from '../stores/progress'
import { duration, formatDate } from '../lib/format'

const store = useRunsStore()
const progress = useProgressStore()
let refreshTimer: number | undefined

onMounted(() => {
  void Promise.all([store.load(), progress.load()])
  refreshTimer = window.setInterval(() => {
    if (progress.activeCount) void store.load()
  }, 3000)
})

onUnmounted(() => {
  if (refreshTimer) window.clearInterval(refreshTimer)
})
</script>

<template>
  <section class="page">
    <header class="page-header">
      <div>
        <h1>任务历史</h1>
        <p>查看增量抓取、初始化和重试任务的运行结果。</p>
      </div>
      <button class="icon-button" title="刷新" @click="store.load"><RefreshCcw :size="18" /></button>
    </header>
    <p v-if="store.error" class="notice error">{{ store.error }}</p>
    <TaskProgressPanel mode="active" title="进行中任务" :always-show="true" />
    <TaskProgressPanel mode="completed" title="已完成任务" :always-show="true" />
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>run_id</th>
            <th>mode</th>
            <th>status</th>
            <th>started</th>
            <th>finished</th>
            <th>duration</th>
            <th>artists</th>
            <th>done</th>
            <th>failed</th>
            <th>error</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="run in store.items" :key="run.run_id">
            <td>{{ run.run_id.slice(0, 8) }}</td>
            <td>{{ run.mode }}</td>
            <td><span :class="['badge', run.status]">{{ run.status }}</span></td>
            <td>{{ formatDate(run.started_at) }}</td>
            <td>{{ formatDate(run.finished_at) }}</td>
            <td>{{ duration(run.started_at, run.finished_at) }}</td>
            <td>{{ run.artists_processed }}</td>
            <td>{{ run.media_done }}</td>
            <td>{{ run.media_failed }}</td>
            <td>{{ run.error || '-' }}</td>
          </tr>
        </tbody>
      </table>
      <p v-if="!store.items.length && !store.loading" class="empty">还没有任务记录。</p>
    </div>
  </section>
</template>
