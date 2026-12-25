/**
 * TabbedPage — URL-driven section navigation with preserved deep links.
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';

export default {
  props: {
    tabs: { type: Array, required: true },
    defaultTab: { type: String, default: '' },
    groupLabel: { type: String, default: '' },
  },
  setup(props) {
    const route = useRoute();
    const router = useRouter();
    const activeTab = computed({
      get() {
        const q = route.query.tab;
        if (q && props.tabs.some(t => t.id === q)) return q;
        return props.defaultTab || props.tabs[0]?.id || '';
      },
      set(val) { router.replace({ query: { ...route.query, tab: val } }); },
    });
    const activeComponent = computed(() => props.tabs.find(t => t.id === activeTab.value)?.component || null);
    const activeLabel = computed(() => props.tabs.find(t => t.id === activeTab.value)?.label || '');
    watch(activeLabel, label => {
      if (props.groupLabel && label) document.title = `Odin — ${props.groupLabel} › ${label}`;
    }, { immediate: true });
    const strip = ref(null);
    const hiddenLeft = ref(false);
    const hiddenRight = ref(false);
    function updateEdges() {
      const el = strip.value;
      hiddenLeft.value = el.scrollLeft > 1;
      hiddenRight.value = el.scrollWidth - el.clientWidth - el.scrollLeft > 1;
    }
    function revealTab() {
      const el = strip.value;
      const selected = el?.querySelector('[aria-selected="true"]');
      if (!selected || !el.clientWidth) return;
      // Scroll only this strip, never the page or the focused control.
      const tab = selected.getBoundingClientRect();
      const bounds = el.getBoundingClientRect();
      const edge = 16;
      if (tab.left < bounds.left + edge) el.scrollLeft += tab.left - bounds.left - edge;
      else if (tab.right > bounds.right - edge) el.scrollLeft += tab.right - bounds.right + edge;
      updateEdges();
    }
    let observer;
    onMounted(() => {
      observer = new ResizeObserver(revealTab);
      observer.observe(strip.value);
      for (const tab of strip.value.children) observer.observe(tab);
    });
    onUnmounted(() => observer.disconnect());
    watch(activeTab, revealTab, { flush: 'post' });
    function onTabKeydown(event, index) {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      let next = index;
      if (event.key === 'ArrowRight') next = (index + 1) % props.tabs.length;
      if (event.key === 'ArrowLeft') next = (index - 1 + props.tabs.length) % props.tabs.length;
      if (event.key === 'Home') next = 0;
      if (event.key === 'End') next = props.tabs.length - 1;
      activeTab.value = props.tabs[next].id;
      requestAnimationFrame(() => document.getElementById('tab-' + props.tabs[next].id)?.focus());
    }
    return { activeTab, activeComponent, activeLabel, onTabKeydown, strip, hiddenLeft, hiddenRight, updateEdges };
  },
  template: `
    <section class="section-shell" :aria-label="groupLabel">
      <div class="section-tabs-wrap">
        <div ref="strip" class="section-tabs" role="tablist" :aria-label="groupLabel + ' navigation'"
             :class="{ 'fade-left': hiddenLeft, 'fade-right': hiddenRight }" @scroll="updateEdges">
          <button v-for="(tab, index) in tabs" :key="tab.id" @click="activeTab = tab.id"
            @keydown="onTabKeydown($event, index)" role="tab" :id="'tab-' + tab.id"
            :aria-selected="activeTab === tab.id" :aria-controls="'panel-' + tab.id"
            :tabindex="activeTab === tab.id ? 0 : -1" class="section-tab"
            :class="{ active: activeTab === tab.id }">{{ tab.label }}</button>
        </div>
      </div>
      <div class="section-panel" role="tabpanel" :id="'panel-' + activeTab" :aria-labelledby="'tab-' + activeTab">
        <keep-alive><component :is="activeComponent" :key="activeTab" /></keep-alive>
      </div>
    </section>
  `,
};
