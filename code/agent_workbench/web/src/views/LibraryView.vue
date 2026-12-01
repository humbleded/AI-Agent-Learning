<script setup lang="ts">
import {onMounted,onBeforeUnmount,ref} from 'vue'
import {getJson} from '../lib/api'
import {apiFetch, isGuest} from '../lib/auth'
import ReadOnlyNotice from '../components/ReadOnlyNotice.vue'
interface Memory {id:string; kind:string; content:string; source:string; expires_at?:number|string|null}
interface Media {id:string; name:string; mime:string; kind:string; provider:string; description:string; url:string}
interface Job {id:string; status:string; progress:number; error?:string}
const kinds: Record<string,string>={preference:'偏好',semantic:'知识',episodic:'经历',procedural:'操作步骤'}
const notes=ref<Memory[]>([]), assets=ref<Media[]>([]), previews=ref<Record<string,string>>({})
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
  const [a,b]=await Promise.all([getJson<{items:Memory[]}>('/api/memory'),getJson<{items:Media[]}>('/api/media')])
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
async function preview(item:Media) {
  const response=await apiFetch(item.url)
  if(!response.ok) throw new Error('无法预览这个文件')
  const blob=await response.blob()
  if(!disposed) previews.value[item.id]=URL.createObjectURL(blob)
}
onMounted(()=>{if (!isGuest.value) run(load)})
onBeforeUnmount(()=>{disposed=true;clearTimeout(timer);Object.values(previews.value).forEach(url=>URL.revokeObjectURL(url))})
</script>
<template>
<div class="page-intro"><div><h1>资料与记忆</h1><p>管理个人长期记忆，向当前租户的知识库导入资料。</p></div></div>
<p v-if="error" role="alert" class="operation-error">{{error}}</p>
<ReadOnlyNotice v-if="isGuest" detail="登录账号后可管理个人长期记忆、导入文本，以及上传和预览图片与音频。" />
<div v-else class="control-grid">
<section class="panel control-panel">
  <h2>长期记忆</h2>
  <form class="control-form" @submit.prevent="run(save)">
    <label>分类<select v-model="kind"><option v-for="(label,key) in kinds" :key="key" :value="key">{{label}}</option></select></label>
    <label>内容<textarea v-model.trim="content" required rows="3"/></label>
    <label>来源<input v-model.trim="source" required></label>
    <label>保存时长（秒，留空长期保存）<input type="number" min="1" v-model.number="ttl"></label>
    <div><button class="action" :disabled="busy">{{editing?'保存修改':'添加记忆'}}</button>
      <button v-if="editing" type="button" @click="reset">取消</button></div>
  </form>
  <article v-for="item in notes" :key="item.id"><strong>{{kinds[item.kind]}}</strong>
    <p>{{item.content}}</p><small>来源 · {{item.source}} · {{item.expires_at ? '到期 '+new Date(Number(item.expires_at)*1000).toLocaleString() : '长期保存'}}</small>
    <div><button @click="edit(item)">编辑</button><button :disabled="busy" @click="run(()=>erase(item.id))">删除</button></div></article>
</section>
<section class="panel control-panel"><h2>导入文本</h2>
  <form class="control-form" @submit.prevent="run(enqueue)">
    <label>标题<input v-model.trim="title" required></label>
    <label>文档正文<textarea v-model.trim="body" required rows="6"/></label>
    <button class="action" :disabled="busy || (!!job && ['queued','running','processing'].includes(job.status))">加入导入队列</button>
  </form>
  <div v-if="job" role="status"><strong>{{job.status}}</strong> {{job.progress}}%
    <progress max="100" :value="job.progress"/><p>{{job.error}}</p></div>
</section>
<section class="panel control-panel"><h2>图片与音频</h2>
  <form class="control-form" @submit.prevent="run(upload)">
    <label>选择文件<input type="file" required accept=".png,.jpg,.jpeg,.webp,.wav,.mp3,.m4a" @change="selected=($event.target as HTMLInputElement).files?.[0]"></label>
    <button class="action" :disabled="busy || !selected">上传并解析</button>
  </form>
  <article v-for="item in assets" :key="item.id"><strong>{{item.name}}</strong>
    <p>{{item.description}}</p><small>{{item.mime}} · {{item.provider}}</small>
    <div v-if="previews[item.id]"><img v-if="item.mime.startsWith('image/')" :src="previews[item.id]" :alt="item.name">
      <audio v-else controls :src="previews[item.id]"/></div>
    <button v-else :disabled="busy" @click="run(()=>preview(item))">预览</button>
  </article>
</section></div>
</template>
