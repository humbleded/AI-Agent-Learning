<script setup lang="ts">
defineProps<{ detail: string }>()
</script>

<template>
  <div class="panel readonly-notice">
    <div>
      <strong>公开只读模式</strong>
      <p>{{ detail }}</p>
    </div>
    <RouterLink class="account-link" to="/login">登录账号</RouterLink>
  </div>
</template>
