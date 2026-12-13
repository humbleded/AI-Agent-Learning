<script setup lang="ts">
import {nextTick,onMounted,onBeforeUnmount,ref,watch} from 'vue'
import {useRoute} from 'vue-router'
import {getJson} from '../lib/api'
import {apiFetch, isGuest} from '../lib/auth'
import {importStatusLabel,useTextImport} from '../lib/documentImport'
import type {KnowledgeStatus} from '../lib/knowledgeSession'
import ReadOnlyNotice from '../components/ReadOnlyNotice.vue'
import LibraryMediaCard, {type LibraryMedia} from '../components/LibraryMediaCard.vue'
interface Memory {id:string; kind:string; content:string; source:string; expires_at?:number|string|null}
const kinds: Record<string,string>={preference:'偏好',semantic:'知识',episodic:'经历',procedural:'操作步骤'}
const notes=ref<Memory[]>([]), assets=ref<LibraryMedia[]>([])
const route=useRoute()
const missingMemory=ref(false)
const kind=ref('preference'), content=ref(''), source=ref(''), ttl=ref<number|null>(null), editing=ref('')
const title=ref(''), body=ref(''), selected=ref<File>()
const {job,jobStatus,active,pollError,refreshJob,enqueue,retryJob,dispose,
  history,historyError,loading,page,hasMore,retention,loadHistory}=useTextImport()
const publicSamples=ref<string[]>([])
watch(() => [job.value?.id,job.value?.status], () => loadHistory(0))
const error=ref(''), busy=ref(false)
const json=(method:string, data:unknown)=>({method,headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})
async function run(action:()=>Promise<void>) {
  busy.value=true; error.value=''
  try {await action()} catch(e){error.value=(e as Error).message} finally{busy.value=false}
}
async function load() {
  const [a,b]=await Promise.all([getJson<{items:Memory[]}>('/api/memory'),getJson<{items:LibraryMedia[]}>('/api/media')])
  notes.value=a.items; assets.value=b.items
}
function reset(){editing.value='';content.value='';source.value='';ttl.value=null}
function edit(item:Memory){editing.value=item.id;kind.value=item.kind;content.value=item.content;source.value=item.source;ttl.value=item.expires_at ? Math.max(1,Math.ceil(Number(item.expires_at)-Date.now()/1000)) : null}
async function save(){
  await getJson('/api/memory'+(editing.value?'/'+editing.value:''), json(editing.value?'PUT':'POST',
    {kind:kind.value,content:content.value,source:source.value,ttl_seconds:ttl.value||null}))
  reset(); await load()
}
async function erase(id:string){
  if (!window.confirm('删除这条长期记忆？')) return
  const response=await apiFetch('/api/memory/'+id,{method:'DELETE'})
  if(!response.ok) throw new Error('删除失败')
  if(editing.value===id) reset()
  await load()
}
async function upload() {
  if(!selected.value) return
  const data=new FormData();data.append('file',selected.value)
  await getJson('/api/media',{method:'POST',body:data})
  selected.value=undefined;await load()
}
onMounted(()=>{
  run(async ()=>{
    await load()
    if(isGuest.value || !/^#memory-[a-f0-9]{32}$/.test(route.hash)) return
    missingMemory.value=!notes.value.some(item=>'#memory-'+item.id===route.hash)
    await nextTick()
    document.getElementById(missingMemory.value?'memory-unavailable':route.hash.slice(1))?.focus()
  })
  if(!isGuest.value) loadHistory()
  else getJson<KnowledgeStatus>('/api/knowledge/status')
    .then(status=>{publicSamples.value=status.public_samples ?? []})
    .catch(()=>{publicSamples.value=[]})
})
onBeforeUnmount(dispose)
</script>
<template>
<div class="page-intro"><div><h1>资料与记忆</h1><p v-if="!isGuest">管理个人长期记忆，向当前租户的知识库导入资料。</p></div></div>
<p v-if="error" role="alert" class="operation-error">{{error}}</p>
<ReadOnlyNotice v-if="isGuest" detail="可免费查看图片、播放音频，核对 AI 解析结果，再去知识库提问验证。上传资料、新增、编辑或删除记忆需登录账号。" />
<section class="panel control-panel"><h2>图片与音频</h2>
  <p class="field-help">当前支持 PNG、JPEG、WebP 图片与 WAV、MP3、M4A 音频（暂未接入视频）。</p>
  <form v-if="!isGuest" class="control-form" @submit.prevent="run(upload)">
    <label>选择文件<input type="file" required accept=".png,.jpg,.jpeg,.webp,.wav,.mp3,.m4a" @change="selected=($event.target as HTMLInputElement).files?.[0]"></label>
    <button class="action" :disabled="busy || !selected">上传并解析</button>
  </form>
  <div class="control-grid">
    <LibraryMediaCard v-for="item in assets" :key="item.id" :item="item"
      :can-ask="!isGuest || publicSamples.includes(item.name)" />
  </div>
</section>
<div class="control-grid">
<section class="panel control-panel">
  <h2>长期记忆</h2>
  <p class="field-help">长期记忆按账号隔离。登录后，在「知识库问答」或「三模式工作室」勾选“使用我的长期记忆”，相关记忆只在本地为已命中的资料加权。记忆正文不会发送给模型。</p>
  <p v-if="missingMemory" id="memory-unavailable" role="status" tabindex="-1">这条记忆已过期、已删除或当前账号不可见。</p>
  <form v-if="!isGuest" class="control-form" @submit.prevent="run(save)">
    <label>分类<select v-model="kind"><option v-for="(label,key) in kinds" :key="key" :value="key">{{label}}</option></select></label>
    <label>内容<textarea v-model.trim="content" required rows="3"/></label>
    <label>来源<input v-model.trim="source" required></label>
    <label>保存时长（秒，留空长期保存）<input type="number" min="1" v-model.number="ttl"></label>
    <div><button class="action" :disabled="busy">{{editing?'保存修改':'添加记忆'}}</button>
      <button v-if="editing" type="button" @click="reset">取消</button></div>
  </form>
  <article v-for="item in notes" :key="item.id" :id="'memory-'+item.id" tabindex="-1"
    :class="{'memory-target':route.hash==='#memory-'+item.id}">
    <strong>{{kinds[item.kind]}}</strong> <small v-if="!isGuest">· {{item.id.slice(0,8)}}</small>
    <p>{{item.content}}</p><small>来源 · {{item.source}} · {{item.expires_at ? '到期 '+new Date(Number(item.expires_at)*1000).toLocaleString() : '长期保存'}}</small>
    <div v-if="!isGuest"><button @click="edit(item)">编辑</button><button :disabled="busy" @click="run(()=>erase(item.id))">删除</button></div></article>
</section>
<section v-if="!isGuest" class="panel control-panel"><h2>导入文本</h2>
  <p class="field-help">正文进入当前租户的检索索引。上传 MD、TXT 或 PDF，请前往 <RouterLink class="account-link" to="/documents">文档管理中心</RouterLink>。</p>
  <form class="control-form" @submit.prevent="run(() => enqueue(title, body))">
    <label>标题<input v-model.trim="title" maxlength="120" required></label>
    <label>文档正文<textarea v-model.trim="body" maxlength="100000" required rows="6"/></label>
    <button class="action" :disabled="busy || active">加入导入队列</button>
  </form>
  <div v-if="job" role="status">
    <p><strong>{{ jobStatus }}</strong> · {{ job.progress }}% · 已尝试 {{ job.attempts }} / {{ job.max_attempts }} 次</p>
    <progress max="100" :value="job.progress" aria-label="文本导入进度" />
    <p v-if="job.error">{{ job.error }}</p>
    <p v-if="job.status === 'queued' && job.next_retry_at">
      预计 {{ new Date(job.next_retry_at * 1000).toLocaleTimeString() }} 自动重试，无需重复提交。
    </p>
    <template v-if="pollError">
      <p>状态更新失败，当前显示上次结果。{{ pollError }}</p>
      <button :disabled="busy" @click="run(refreshJob)">刷新任务状态</button>
    </template>
    <button v-else-if="job.status === 'failed' && job.retryable" :disabled="busy" @click="run(retryJob)">用原文重试失败任务</button>
  </div>
</section></div>
<section v-if="!isGuest" class="panel control-panel history" aria-labelledby="import-history">
  <div class="panel-heading">
    <h2 id="import-history">导入任务历史</h2>
    <button :disabled="loading" @click="loadHistory()">刷新列表</button>
  </div>
  <p class="field-help">仅显示当前账号的文本导入。排队和运行中的任务自动更新。<template v-if="retention">已结束任务保留 {{retention}} 天。</template></p>
  <p v-if="historyError" role="alert" class="operation-error">未能刷新历史。{{historyError}}</p>
  <p v-else-if="!history.length" role="status">{{loading?'正在读取任务…':'暂无导入任务。'}}</p>
  <article v-for="item in history" :key="item.id">
    <div>
      <strong>{{item.title}}</strong>
      <p>{{importStatusLabel(item)}} · {{item.progress}}% · 已尝试 {{item.attempts}} / {{item.max_attempts}} 次</p>
      <small>{{new Date(item.updated_at*1000).toLocaleString()}} 更新 · {{item.id.slice(0,8)}}</small>
      <p v-if="item.error" class="operation-error">{{item.error}}</p>
      <p v-if="item.status==='queued' && item.next_retry_at">预计 {{new Date(item.next_retry_at*1000).toLocaleTimeString()}} 自动重试。</p>
    </div>
    <button v-if="item.status==='failed' && item.retryable" :disabled="busy || active"
      @click="run(()=>retryJob(item))">用原文重试</button>
    <small v-else-if="item.status==='failed'">请修改正文后重新提交。</small>
  </article>
  <div v-if="page || hasMore" class="pagination">
    <button :disabled="loading || !page" @click="loadHistory(page-1)">上一页</button>
    第 {{page+1}} 页
    <button :disabled="loading || !hasMore" @click="loadHistory(page+1)">下一页</button>
  </div>
</section>
</template>
<style>
.control-panel article[id^=memory-] { scroll-margin-top: 7rem; }
.control-panel .memory-target { outline: 2px solid var(--el-color-primary); outline-offset: 4px; }
.control-panel.history article { display: flex; align-items: center; justify-content: space-between; gap: .75rem; flex-wrap: wrap; }
.control-panel.history article p { margin: .4rem 0; font-size: .9rem; }
.control-panel.history small { opacity: .8; }
.control-panel.history .pagination { display: flex; gap: .5rem; align-items: center; justify-content: flex-end; }
</style>
