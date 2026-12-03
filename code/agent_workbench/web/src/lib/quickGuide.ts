import { inject, provide, ref, type InjectionKey, type Ref } from "vue";

type QuickGuide = {
  isOpen: Ref<boolean>;
  openGuide: () => void;
  closeGuide: () => void;
};

const guideKey: InjectionKey<QuickGuide> = Symbol("quickGuide");

export function useQuickGuide(): QuickGuide {
  const existing = inject(guideKey, null);
  if (existing) return existing;

  const isOpen = ref(false);
  const guide = {
    isOpen,
    openGuide() { isOpen.value = true; },
    closeGuide() { isOpen.value = false; },
  };
  provide(guideKey, guide);
  return guide;
}
