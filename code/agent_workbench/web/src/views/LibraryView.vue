<script setup lang="ts">
import {onMounted,onBeforeUnmount,ref} from 'vue'
import {getJson} from '../lib/api'
import {apiFetch, isGuest} from '../lib/auth'
import ReadOnlyNotice from '../components/ReadOnlyNotice.vue'
import LibraryMediaCard, {type LibraryMedia} from '../components/LibraryMediaCard.vue'
interface Memory {id:string; kind:string; content:string; source:string; expires_at?:number|string|null}
interface Job {id:string; status:string; progress:number; error?:string}
const kinds: Record<string,string>={preference:'偏好',semantic:'知识',episodic:'经历',procedural:'操作步骤'}
const notes=ref<Memory[]>([]), assets=ref<LibraryMedia[]>([])
const kind=ref('preference'), content=ref(''), source=ref(''), ttl=ref<number|null>(null), editing=ref('')
const title=ref(''), body=ref(''), selected=ref<File>(), job=ref<Job|null>(null)
const error=ref(''), busy=ref(false)
let timer:ReturnType<typeof setTimeout>|undefined, disposed=false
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
async function poll(id:string) {
  try {
    const next=await getJson<Job>('/api/imports/'+id)
    if(disposed) return
    job.value=next
    if(['queued','running','pending','processing'].includes(next.status)) timer=setTimeout(()=>poll(id),800)
  } catch(e){error.value=(e as Error).message}
}
async function enqueue(){
  job.value=await getJson<Job>('/api/imports',json('POST',{title:title.value,content:body.value}))
  await poll(job.value.id)
}
async function upload() {
  if(!selected.value) return
  const data=new FormData();data.append('file',selected.value)
  await getJson('/api/media',{method:'POST',body:data})
  selected.value=undefined;await load()
}
onMounted(()=>run(load))
onBeforeUnmount(()=>{disposed=true;clearTimeout(timer)})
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
    <LibraryMediaCard v-for="item in assets" :key="item.id" :item="item" />
  </div>
</section>
<div class="control-grid">
<section class="panel control-panel">
  <h2>长期记忆</h2>
  <p class="field-help">长期记忆按账号隔离。登录后，在「知识库问答」或「三模式工作室」勾选“使用我的长期记忆”，提问时就会参考你保存的记忆来检索资料。</p>
  <form v-if="!isGuest" class="control-form" @submit.prevent="run(save)">
    <label>分类<select v-model="kind"><option v-for="(label,key) in kinds" :key="key" :value="key">{{label}}</option></select></label>
    <label>内容<textarea v-model.trim="content" required rows="3"/></label>
    <label>来源<input v-model.trim="source" required></label>
    <label>保存时长（秒，留空长期保存）<input type="number" min="1" v-model.number="ttl"></label>
    <div><button class="action" :disabled="busy">{{editing?'保存修改':'添加记忆'}}</button>
      <button v-if="editing" type="button" @click="reset">取消</button></div>
  </form>
  <article v-for="item in notes" :key="item.id"><strong>{{kinds[item.kind]}}</strong>
    <p>{{item.content}}</p><small>来源 · {{item.source}} · {{item.expires_at ? '到期 '+new Date(Number(item.expires_at)*1000).toLocaleString() : '长期保存'}}</small>
    <div v-if="!isGuest"><button @click="edit(item)">编辑</button><button :disabled="busy" @click="run(()=>erase(item.id))">删除</button></div></article>
</section>
<section v-if="!isGuest" class="panel control-panel"><h2>导入文本</h2>
  <form class="control-form" @submit.prevent="run(enqueue)">
    <label>标题<input v-model.trim="title" required></label>
    <label>文档正文<textarea v-model.trim="body" required rows="6"/></label>
    <button class="action" :disabled="busy || (!!job && ['queued','running','processing'].includes(job.status))">加入导入队列</button>
  </form>
  <div v-if="job" role="status"><strong>{{job.status}}</strong> {{job.progress}}%
    <progress max="100" :value="job.progress"/><p>{{job.error}}</p></div>
</section></div>
</template>
