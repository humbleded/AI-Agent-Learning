<script setup lang="ts">
import {ref} from 'vue'
import {login} from '../lib/auth'
const name=ref(''), password=ref(''), error=ref(''), busy=ref(false)
async function enter() {
  busy.value=true
  error.value=''
  try {
    await login({ username:name.value, password:password.value })
    location.replace('/')
  } catch(e) {
    error.value=e instanceof TypeError ? '无法连接工作台，请稍后重试。' : (e as Error).message
  } finally {password.value=''; busy.value=false}
}
</script>
<template>
  <main class="login-page"><section class="panel control-panel">
    <h1>登录工作台</h1>
    <form class="control-form" @submit.prevent="enter()">
      <label>用户名<input v-model="name" required autocomplete="username"></label>
      <label>密码<input v-model="password" required type="password" autocomplete="current-password"></label>
      <button class="action" :disabled="busy">登录</button>
    </form>
    <p v-if="error" role="alert">{{error}}</p>
    <p><RouterLink to="/">返回工作台</RouterLink></p>
  </section></main>
</template>
