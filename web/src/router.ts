import { createRouter, createWebHistory } from 'vue-router'
import DashboardView from './views/DashboardView.vue'
import ArtistsView from './views/ArtistsView.vue'
import ArtistDetailView from './views/ArtistDetailView.vue'
import CandidatesView from './views/CandidatesView.vue'
import GalleryView from './views/GalleryView.vue'
import AccountsView from './views/AccountsView.vue'
import RunsView from './views/RunsView.vue'
import SettingsView from './views/SettingsView.vue'

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/dashboard' },
    { path: '/dashboard', component: DashboardView },
    { path: '/artists', component: ArtistsView },
    { path: '/artists/:username', component: ArtistDetailView },
    { path: '/candidates', component: CandidatesView },
    { path: '/gallery', component: GalleryView },
    { path: '/accounts', component: AccountsView },
    { path: '/runs', component: RunsView },
    { path: '/settings', component: SettingsView },
  ],
})
