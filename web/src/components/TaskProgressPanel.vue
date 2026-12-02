<script setup lang="ts">
import { computed } from 'vue'
import { ListChecks } from 'lucide-vue-next'
import type { ProgressSnapshot } from '../api/client'
import { useProgressStore } from '../stores/progress'

const props = withDefaults(
  defineProps<{
    mode?: 'active' | 'completed' | 'all'
    title?: string
    alwaysShow?: boolean
  }>(),
  {
    mode: 'active',
    title: '',
    alwaysShow: false,
  },
)

const progress = useProgressStore()

const visibleTasks = computed(() => {
  if (props.mode === 'active') return progress.tasks.filter((task) => task.active)
  if (props.mode === 'completed') return progress.tasks.filter((task) => !task.active && Boolean(task.message))
  return progress.tasks.filter((task) => task.active || task.message)
})

const titleText = computed(() => {
  if (props.title) return props.title
  if (props.mode === 'completed') return '已完成任务'
  if (props.mode === 'all') return '任务进度'
  return '当前任务进度'
})

const runningCount = computed(() => visibleTasks.value.filter((task) => task.active).length)

function percent(task: ProgressSnapshot): number {
  if (task.total <= 0) return 0
  return Math.min(100, Math.round((task.completed / task.total) * 100))
}
</script>

<template>
  <section v-if="visibleTasks.length || props.alwaysShow" class="panel progress-panel">
    <div class="panel-title">
      <ListChecks :size="18" />
      <h2>{{ titleText }}</h2>
      <span v-if="props.mode !== 'completed'" class="badge running">运行中 {{ runningCount }}</span>
      <span v-else class="badge muted">已完成 {{ visibleTasks.length }}</span>
    </div>
    <p v-if="!visibleTasks.length" class="empty compact">暂无任务</p>
    <article v-for="task in visibleTasks" :key="task.task_id || `${task.operation}-${task.started_at}`" class="task-progress-card">
      <div class="run-summary">
        <strong>{{ task.label || '暂无任务' }}</strong>
        <span :class="['badge', task.active ? 'running' : task.phase || 'muted']">
          {{ task.active ? (task.phase === 'queued' ? '排队中' : '运行中') : task.phase || '空闲' }}
        </span>
        <span>{{ task.message || '-' }}</span>
        <span>{{ task.completed }}/{{ task.total }}</span>
        <span>成功 {{ task.done }}</span>
        <span>跳过 {{ task.skipped }}</span>
        <span>失败 {{ task.failed }}</span>
      </div>
      <p v-if="task.error" class="notice error compact">{{ task.error }}</p>
      <div class="progress-track large" :aria-label="`task progress ${percent(task)}%`">
        <div class="progress-fill" :style="{ width: `${percent(task)}%` }"></div>
      </div>
      <div v-if="task.current" class="current-download">
        当前项：
        <a :href="task.current.tweet_url" target="_blank" rel="noreferrer">
          @{{ task.current.username }} / {{ task.current.tweet_id }} #{{ task.current.media_index }}
        </a>
      </div>
      <div v-if="task.queue.length" class="download-queue">
        <div v-for="item in task.queue.slice(0, 12)" :key="`${task.task_id}-${item.tweet_id}-${item.media_index}`" class="queue-item">
          <span :class="['badge', item.status || 'muted']">{{ item.status || 'queued' }}</span>
          <a :href="item.tweet_url" target="_blank" rel="noreferrer">
            @{{ item.username }} {{ item.tweet_id }} #{{ item.media_index }}
          </a>
        </div>
      </div>
    </article>
  </section>
</template>
