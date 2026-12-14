<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from "vue";
import { apiFetch, isGuest } from '../lib/auth';
import ReadOnlyNotice from '../components/ReadOnlyNotice.vue';
import MarkdownText from "../components/MarkdownText.vue";

type Kind = "choice" | "short" | "scenario";
type Mode = "auto" | Kind;
interface Question {
  topic: string;
  question_token: string;
  kind: Kind;
  prompt: string;
  options: string[];
  source_title: string;
}
interface Grade {
  verdict: "correct" | "partial" | "incorrect" | "continue";
  feedback: string;
  option_explanations: string[];
  correct_index: number | null;
  next_prompt: string | null;
  question_token?: string | null;
  source_quote?: string | null;
}
interface Turn {
  prompt: string;
  token: string;
  answer: string;
  retryAnswer?: string;
  failure?: string;
  invalidated?: boolean;
  grade?: Grade;
}
interface Exercise {
  topic: string;
  mode: Mode;
  random: boolean;
  question: Question;
  turns: Turn[];
}

const kinds: Record<Mode, string> = {
  auto: "按主题自动选", choice: "点选题", short: "简答题", scenario: "场景题",
};
const verdicts: Record<Grade["verdict"], string> = {
  correct: "答对了", partial: "部分答对", incorrect: "需要订正", continue: "继续推演",
};
const topic = ref("");
const mode = ref<Mode>("auto");
const exercises = ref<Exercise[]>([]);
const position = ref(0);
const current = computed(() => exercises.value[position.value]);
const finalGrade = computed(() => {
  const grade = current.value?.turns.at(-1)?.grade;
  return grade?.verdict === "continue" ? undefined : grade;
});
const pending = ref<"question" | "answer" | null>(null);
const error = ref("");
const scores = computed(() => {
  const tally = { completed: 0, correct: 0, partial: 0, incorrect: 0 };
  for (const exercise of exercises.value) {
    const verdict = exercise.turns.at(-1)?.grade?.verdict;
    if (verdict && verdict !== "continue") {
      tally.completed++;
      tally[verdict]++;
    }
  }
  return tally;
});
let controller: AbortController | undefined;
onBeforeUnmount(() => controller?.abort());

class PracticeRequestError extends Error {
  constructor(message: string, readonly code?: string) { super(message); }
}
async function post<T>(path: string, body: object): Promise<T> {
  controller = new AbortController();
  const response = await apiFetch("/api/practice/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body), signal: controller.signal,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const detail = data?.error ?? data?.detail?.error;
    const message = [detail?.message || "请求未完成，请检查后端连接后重试。", detail?.next_step].filter(Boolean).join(" ");
    throw new PracticeRequestError(message, detail?.code);
  }
  return data as T;
}
function errorMessage(cause: unknown): string {
  return cause instanceof TypeError ? "连接中断，请检查网络后重试。" :
    cause instanceof Error ? cause.message : "请求未完成，请重试。";
}
function showQuestion(index: number) {
  position.value = index;
  error.value = "";
}
async function generate(input = topic.value, selectedMode = mode.value, random = false) {
  const subject = input.trim();
  if (isGuest.value || pending.value || (!random && !subject)) return;
  pending.value = "question";
  error.value = "";
  try {
    const valid = exercises.value.filter(e => !e.turns.some(turn => turn.invalidated));
    const history = random ? valid : valid.filter(e => e.topic === subject);
    const previous_prompts = history.slice(-3).map(e => e.question.prompt);
    const recentTitles = new Set(valid.map(e => e.question.source_title).reverse());
    const input = random ? { random: true, previous_sources: [...recentTitles].slice(0, 8) } : { topic: subject.slice(0, 160) };
    const q = await post<Question>("questions", { ...input, mode: selectedMode, previous_prompts });
    exercises.value.push({ topic: q.topic, mode: selectedMode, random, question: q, turns: [{ prompt: q.prompt, token: q.question_token, answer: "" }] });
    showQuestion(exercises.value.length - 1);
  } catch (cause) {
    error.value = errorMessage(cause);
  } finally {
    pending.value = null;
  }
}
async function submit(turn: Turn, answer: string) {
  const exercise = current.value;
  if (!exercise || pending.value || turn.grade || turn.invalidated || !answer.trim() || (turn.retryAnswer !== undefined && turn.retryAnswer !== answer)) return;
  pending.value = "answer";
  error.value = "";
  turn.failure = undefined;
  turn.answer = answer;
  try {
    const grade = await post<Grade>("answers", { question_token: turn.token, answer: answer.trim() });
    if (grade.verdict === "continue") {
      if (!grade.next_prompt || !grade.question_token) throw new Error("下一轮题目未返回，请重试。");
      exercise.turns.push({ prompt: grade.next_prompt, token: grade.question_token, answer: "" });
    }
    turn.grade = grade;
    turn.retryAnswer = undefined;
  } catch (cause) {
    // A lost response can arrive after the server has already accepted the first answer.
    turn.retryAnswer = answer;
    turn.failure = errorMessage(cause);
    turn.invalidated = cause instanceof PracticeRequestError &&
      (cause.code === "PRACTICE_EXPIRED" || cause.code === "PRACTICE_NOT_FOUND");
  } finally {
    pending.value = null;
  }
}
function letter(index: number) { return String.fromCharCode(65 + index); }
function optionStatus(turn: Turn, index: number) {
  if (!turn.grade) return "";
  if (turn.grade.correct_index === index) return turn.answer === String(index) ? "你选对了" : "正确答案";
  return turn.answer === String(index) ? "你的选择" : "";
}
</script>

<template>
  <div class="practice">
    <div class="page-intro">
      <div><h1>知识练习</h1><p>输入想巩固的主题，或从资料中随机出一题。作答后可看解析，离开或刷新后清空练习记录。</p></div>
    </div>
    <ReadOnlyNotice v-if="isGuest" detail="登录账号后可按主题生成点选题、简答题或场景题，并在作答后查看解析。" />
    <form v-else class="setup panel" @submit.prevent="generate()">
      <label for="practice-topic">练什么
        <input id="practice-topic" v-model="topic" maxlength="160" required placeholder="例如：Agent 调用工具失败后该怎样处理" />
      </label>
      <label for="practice-kind">怎么练
        <select id="practice-kind" v-model="mode">
          <option v-for="(name, key) in kinds" :key="key" :value="key">{{ name }}</option>
        </select>
      </label>
      <button class="action" type="submit" :disabled="!!pending || !topic.trim()">{{ pending === 'question' ? '正在出题…' : '出一题' }}</button>
      <button type="button" :disabled="!!pending" @click="generate('', mode, true)">随机出一题</button>
    </form>
    <p v-if="error" class="error-note" role="alert">{{ error }}</p>

    <section v-if="!isGuest && current" class="panel quiz" aria-label="当前练习">
      <div class="session">
        <span>第 {{ position + 1 }} / {{ exercises.length }} 题</span>
        <span>已完成 {{ scores.completed }} 题 · 答对 {{ scores.correct }} 题<span v-if="scores.partial"> · 部分答对 {{ scores.partial }} 题</span><span v-if="scores.incorrect"> · 需订正 {{ scores.incorrect }} 题</span></span>
      </div>
      <div class="topic"><strong>{{ current.question.kind === "scenario" ? "模拟场景题" : kinds[current.question.kind] }}</strong> · {{ current.topic }}</div>
      <article v-for="(turn, index) in current.turns" :key="turn.token" class="turn" :aria-label="'第 ' + (index + 1) + ' 轮'">
        <p v-if="current.question.kind === 'scenario'" class="round">第 {{ index + 1 }} 轮</p>
        <MarkdownText :content="turn.prompt" class="question-text" />
        <p v-if="current.question.kind === 'choice' && !turn.grade && turn.retryAnswer === undefined" class="round">点选一个答案即提交。</p>
        <div v-if="current.question.kind === 'choice'" class="options">
          <button v-for="(option, i) in current.question.options" :key="i" type="button" class="option"
            :class="{ correct: turn.grade?.correct_index === i, chosen: turn.answer === String(i) }"
            :disabled="!!pending || !!turn.grade || turn.retryAnswer !== undefined" @click="submit(turn, String(i))">
            <span class="letter">{{ letter(i) }}.</span><span>{{ option }}</span>
            <small v-if="optionStatus(turn, i)">{{ optionStatus(turn, i) }}</small>
          </button>
        </div>
        <form v-else-if="!turn.grade" class="write-answer" @submit.prevent="submit(turn, turn.answer)">
          <label :for="'answer-' + index">{{ current.question.kind === "scenario" ? "你的判断和理由" : "你的回答" }}</label>
          <textarea :id="'answer-' + index" v-model="turn.answer" rows="4" maxlength="4000" required
            :disabled="!!pending" :readonly="turn.retryAnswer !== undefined" :placeholder="current.question.kind === 'scenario' ? '根据题目给出的线索，说说你会怎么做，以及理由。' : '用自己的话回答，并写下你的依据。'" />
          <button v-if="turn.retryAnswer === undefined" class="action" type="submit" :disabled="!!pending || !turn.answer.trim()">提交回答</button>
        </form>
        <template v-else><h3>你的回答</h3><p class="original">{{ turn.answer }}</p></template>
        <p v-if="turn.failure" class="error-note" role="alert">{{ turn.failure }}</p>
        <button v-if="turn.invalidated" type="button" class="action retry" :disabled="!!pending" @click="generate(current.topic, current.mode, current.random)">重新出题</button>
        <button v-else-if="turn.retryAnswer !== undefined && !turn.grade" type="button" class="action retry" :disabled="!!pending" @click="submit(turn, turn.retryAnswer)">用原答案重新获取反馈</button>
        <div v-if="turn.grade" class="feedback" aria-live="polite">
          <h3>{{ verdicts[turn.grade.verdict] }}</h3>
          <MarkdownText :content="turn.grade.feedback" />
          <template v-if="turn.grade.option_explanations.length">
            <h3>你选的 {{ letter(Number(turn.answer)) }} 为什么{{ turn.grade.correct_index === Number(turn.answer) ? "对" : "错" }}</h3>
            <MarkdownText :content="turn.grade.option_explanations[Number(turn.answer)] ?? ''" />
            <details>
              <summary>查看其他选项的理由</summary>
              <ol type="A">
                <template v-for="(reason, i) in turn.grade.option_explanations" :key="i">
                  <li v-if="i !== Number(turn.answer)" :value="i + 1">
                    <span>{{ current.question.options[i] }}</span><MarkdownText :content="reason" />
                  </li>
                </template>
              </ol>
            </details>
          </template>
        </div>
      </article>
      <p v-if="pending === 'answer'" class="progress-note" role="status">已提交，正在等待反馈…</p>
      <details v-if="current.question.source_title" class="source">
        <summary>查看出题依据</summary>
        <p>{{ current.question.source_title }}</p>
        <blockquote v-if="finalGrade?.source_quote">{{ finalGrade.source_quote }}</blockquote>
      </details>
      <nav class="pager" aria-label="本次练习翻题">
        <button type="button" :disabled="!!pending || position === 0" @click="showQuestion(position - 1)">上一题</button>
        <button v-if="position < exercises.length - 1" type="button" :disabled="!!pending" @click="showQuestion(position + 1)">下一题</button>
        <button v-else type="button" :disabled="!!pending || !current.turns.at(-1)?.grade" @click="generate(current.topic, current.mode)">再出一道同主题题</button>
        <button type="button" :disabled="!!pending" @click="generate('', mode, true)">下一道随机题</button>
      </nav>
    </section>
  </div>
</template>

<style scoped>
.practice { max-width: 880px; margin: 0 auto; color: var(--wb-text); }
.setup { display: flex; align-items: flex-end; gap: 14px; flex-wrap: wrap; }
.setup label, .write-answer { display: grid; gap: 8px; }
.setup label:first-child { flex: 1 1 260px; }
.practice label, .session, .topic, .source, .round, .progress-note { font-size: 14px; }
.practice input, .practice select, .practice textarea, .practice button { font: inherit; }
.practice input, .practice select, .practice textarea {
  width: 100%; min-width: 0; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--wb-border);
  color: var(--wb-text); background: var(--wb-input);
}
.practice textarea { resize: vertical; }
.practice button { border: 1px solid var(--wb-border); border-radius: 8px; padding: 10px 16px; background: var(--wb-surface-soft); color: var(--wb-text); cursor: pointer; }
.practice button:disabled { cursor: default; }
.practice button:focus-visible, .practice input:focus-visible, .practice textarea:focus-visible, .practice select:focus-visible { outline: 2px solid var(--wb-accent); outline-offset: 2px; }
.practice .action { min-height: 42px; background: var(--wb-accent); color: var(--wb-on-accent); border-color: var(--wb-accent); }
.practice .action:disabled, .pager button:disabled { opacity: .55; }
.quiz { margin-top: 20px; overflow-wrap: anywhere; }
.session, .pager { display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.session, .source, .round, .progress-note { color: var(--wb-muted); }
.topic { margin: 18px 0 8px; }
.topic strong { color: var(--wb-accent); }
.turn + .turn { margin-top: 24px; padding-top: 20px; border-top: 1px solid var(--wb-border); }
.turn h3, .round { margin: 14px 0 6px; font-size: 15px; }
.question-text { font-size: 18px; }
.options, .write-answer { display: grid; gap: 8px; margin-top: 16px; }
.practice .option { display: flex; align-items: baseline; text-align: left; gap: 10px; line-height: 1.6; }
.option span:nth-child(2) { flex: 1; }
.option small { font-size: 12px; }
.practice .option.chosen, .practice .option:hover:enabled { border-color: var(--wb-accent); }
.practice .option.correct { background: color-mix(in srgb, var(--wb-accent) 13%, var(--wb-surface)); }
.write-answer button { justify-self: start; }
.retry { margin-top: 10px; }
.feedback { margin-top: 18px; padding: 4px 14px 13px; border-left: 3px solid var(--wb-accent); background: var(--wb-surface-soft); }
.feedback details { margin-top: 12px; }
.feedback summary { cursor: pointer; font-weight: 600; }
.feedback li { margin: 9px 0; }
.original { white-space: pre-wrap; margin: 0; }
.source, .pager, .progress-note { margin: 18px 0 0; }
.source summary { cursor: pointer; }
.source p { margin: 8px 0; }
.source blockquote { margin: 0; padding-left: 13px; border-left: 2px solid var(--wb-border); color: var(--wb-text); white-space: pre-wrap; line-height: 1.7; }
.error-note { color: var(--wb-danger, #a63830); }
@media (max-width: 600px) {
  .setup label:first-child { flex-basis: 100%; }
  .session { align-items: flex-start; }
  .practice .option { padding: 10px; }
}
</style>
