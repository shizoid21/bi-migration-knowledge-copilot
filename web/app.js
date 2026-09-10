const PAGE_PARAMS = typeof window !== "undefined"
  ? new URLSearchParams(window.location.search)
  : new URLSearchParams();
const PRIVATE_MODE = PAGE_PARAMS.get("private") === "1";
const PRIVATE_TOKEN_HEADER = "X-KB-Private-Token";
const MIN_PRIVATE_TOKEN_LENGTH = 32;
const PRIVATE_LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1"]);
// A documentation-only English view for the fixed synthetic JOIN walkthrough.
// It does not imply that the full Russian knowledge corpus is translated.
const ENGLISH_WALKTHROUGH = PAGE_PARAMS.get("lang") === "en" && PAGE_PARAMS.get("demo") === "join";
const README_WALKTHROUGH = PAGE_PARAMS.get("demo") === "join" &&
  (ENGLISH_WALKTHROUGH || PAGE_PARAMS.get("view") === "readme");
const ENGLISH_JOIN_QUESTION = "How do I validate JOIN fan-out and mart grain?";

const DEMO_QUESTIONS = [
  "Как переносить семантику QlikView Set Analysis?",
  "Когда условную агрегацию лучше вынести в витрину?",
  "Как отсортировать месяцы на графике PIX BI?",
  "Как проверить JOIN fan-out и grain витрины?",
  "Как сделать инкрементальную загрузку с checkpoint?",
  "Как подготовить модель данных без циклических связей?",
  "Как безопасно выпустить изменение BI-метрики?",
  "Какие слои есть в локальной KB?",
];
const UI_TEXT = ENGLISH_WALKTHROUGH ? {
  answer:"Answer", error:"Error", route:"Retrieval route",
  searching:"Searching the local knowledge base…",
} : {
  answer:"Ответ", error:"Ошибка", route:"Маршрут поиска",
  searching:"Ищу в локальной базе знаний…",
};

const SRC_LABEL = {
  community_recipe: ["Recipe", "recipe"],
  community_case: ["Case", "case"],
  pixbi_documentation: ["PIX BI Docs", "docs"],
  synthetic_recipe: ["Synthetic recipe", "recipe"],
  synthetic_case: ["Synthetic case", "case"],
  project_guidance: ["Project guide", "docs"],
};
const REL_LABEL = {
  primary: "primary evidence",
  supporting: "supporting evidence",
  lineage: "derived from",
  related: "related record",
  inventory: "available layer",
};

const $ = (id) => document.getElementById(id);
let activeAskController = null;
let activeAskSequence = 0;
let privateAccessToken = "";
let privateInitialDemoStarted = false;
let privateSessionSequence = 0;
let activeMetaController = null;
let activeCasesController = null;

class PrivateAuthError extends Error {
  constructor(){
    super("Private access denied");
    this.name = "PrivateAuthError";
  }
}

function pageOrigin(){
  if(typeof window !== "undefined" && window.location && window.location.origin){
    return window.location.origin;
  }
  return "http://localhost";
}

function canonicalPrivateModeOrigin(){
  const origin = pageOrigin();
  let parsed;
  try{ parsed = new URL(origin); }
  catch(_error){ return ""; }
  // location.origin is a canonical WHATWG serialization in browsers. Require
  // that representation here too, including in non-browser contract tests.
  if(parsed.origin !== origin) return "";
  const hostname = parsed.hostname.toLowerCase();
  const loopbackHostname = hostname === "[::1]" ? "::1" : hostname;
  if(
    (parsed.protocol !== "http:" && parsed.protocol !== "https:") ||
    parsed.username ||
    parsed.password ||
    !PRIVATE_LOOPBACK_HOSTS.has(loopbackHostname)
  ) return "";
  return parsed.origin;
}

function privateModeOriginIsLiteralLoopback(){
  return Boolean(canonicalPrivateModeOrigin());
}

function normalizeApiTarget(input){
  if(typeof input !== "string") throw new TypeError("API path must be a string");
  const origin = pageOrigin();
  let parsedOrigin;
  try{ parsedOrigin = new URL(origin); }
  catch(_error){ throw new TypeError("Only same-origin API requests are allowed"); }
  if(parsedOrigin.origin !== origin){
    throw new TypeError("Only same-origin API requests are allowed");
  }
  const target = new URL(input, parsedOrigin.origin);
  if(
    target.origin !== parsedOrigin.origin ||
    !target.pathname.startsWith("/api/") ||
    target.username ||
    target.password
  ){
    throw new TypeError("Only same-origin API requests are allowed");
  }
  return target;
}

function isProtectedApiTarget(target){
  return target.pathname.startsWith("/api/") && target.pathname !== "/api/health";
}

async function apiFetch(input, options={}){
  const target = normalizeApiTarget(input);
  const headers = new Headers(options.headers || undefined);
  // Call sites cannot smuggle this capability into the default public UI.
  headers.delete(PRIVATE_TOKEN_HEADER);
  const privateCapabilityRequested = (
    PRIVATE_MODE && privateAccessToken && isProtectedApiTarget(target)
  );
  const validatedPrivateOrigin = privateCapabilityRequested
    ? canonicalPrivateModeOrigin()
    : "";
  if(
    privateCapabilityRequested &&
    (!validatedPrivateOrigin || target.origin !== validatedPrivateOrigin)
  ){
    privateAccessToken = "";
    throw new TypeError("Private access requires a literal loopback page origin");
  }
  if(privateCapabilityRequested){
    headers.set(PRIVATE_TOKEN_HEADER, privateAccessToken);
  }
  const absoluteTarget = target.href;
  const fetchOptions = {
    ...options,
    headers,
    cache:"no-store",
    redirect:"error",
  };
  // Re-evaluate after caller-controlled option getters have run, then use the
  // exact absolute URL whose canonical origin was validated above.
  if(headers.has(PRIVATE_TOKEN_HEADER)){
    const currentPrivateOrigin = canonicalPrivateModeOrigin();
    if(
      !currentPrivateOrigin ||
      currentPrivateOrigin !== validatedPrivateOrigin ||
      target.origin !== currentPrivateOrigin
    ){
      headers.delete(PRIVATE_TOKEN_HEADER);
      privateAccessToken = "";
      throw new TypeError("Private access requires a literal loopback page origin");
    }
  }
  return fetch(absoluteTarget, fetchOptions);
}

function rememberPrivateAccessToken(candidate){
  if(
    !PRIVATE_MODE ||
    !privateModeOriginIsLiteralLoopback() ||
    typeof candidate !== "string" ||
    candidate.length < MIN_PRIVATE_TOKEN_LENGTH ||
    !/^[\x00-\x7f]+$/.test(candidate)
  ){
    return false;
  }
  privateAccessToken = candidate;
  return true;
}

function clearPrivateDataView(){
  if(typeof document === "undefined") return;
  privateAccessToken = "";
  privateInitialDemoStarted = false;
  privateSessionSequence += 1;
  if(activeAskController) activeAskController.abort();
  activeAskController = null;
  activeAskSequence += 1;
  if(activeModalController) activeModalController.abort();
  activeModalController = null;
  activeModalSequence += 1;
  if(activeMetaController) activeMetaController.abort();
  activeMetaController = null;
  if(activeCasesController) activeCasesController.abort();
  activeCasesController = null;
  CASES = []; CASES_TOTAL = 0; CASES_TOPICS = [];
  cfilter.q = ""; cfilter.type = "all"; cfilter.conf = "all"; cfilter.topic = "all";
  clearAnswerState();
  ["versionList","risksList","clarifyList","qaList","warnList"].forEach((id)=>{
    const node = $(id); if(node) node.innerHTML = "";
  });
  const question = $("question");
  if(question) question.value = "";
  const search = $("casesSearch");
  if(search) search.value = "";
  const grid = $("casesGrid");
  if(grid) grid.innerHTML = "";
  ["typeFilters","confFilters","topicFilters"].forEach((id)=>{
    const node = $(id); if(node) node.innerHTML = "";
  });
  const empty = $("casesEmpty");
  if(empty) empty.classList.add("hidden");
  const count = $("casesCount");
  if(count) count.textContent = "Доступ к базе не подтверждён";
  const modal = $("modal");
  if(modal) modal.classList.add("hidden");
  ["mId","mBadge","mTitle","mTags","mOrigin","mBody"].forEach((id)=>{
    const node = $(id);
    if(node){ node.textContent = ""; node.innerHTML = ""; }
  });
  const meta = $("kbmeta");
  if(meta) meta.textContent = "Private KB заблокирована";
  const llmStatus = $("llmStatus");
  if(llmStatus){ llmStatus.textContent = "off — требуется доступ"; llmStatus.className = "llm-status off"; }
  const loading = $("loading");
  if(loading) loading.classList.add("hidden");
  const password = $("privateTokenInput");
  if(password) password.value = "";
}

function showPrivateAccessGate(message="Введите токен, настроенный для локального private-mode.", focusInput=true){
  privateAccessToken = "";
  if(!PRIVATE_MODE || typeof document === "undefined") return;
  clearPrivateDataView();
  const gate = $("privateGate");
  const input = $("privateTokenInput");
  const submit = $("privateAccessSubmit");
  const status = $("privateAccessStatus");
  if(input) input.value = "";
  if(submit) submit.disabled = false;
  if(status) status.textContent = message;
  if(gate) gate.classList.remove("hidden");
  if(document.body) document.body.classList.add("private-locked");
  if(focusInput && input && typeof input.focus === "function") setTimeout(()=>input.focus(), 0);
}

function hidePrivateAccessGate(){
  if(typeof document === "undefined") return;
  const gate = $("privateGate");
  if(gate) gate.classList.add("hidden");
  if(document.body) document.body.classList.remove("private-locked");
}

function clearAnswerState(){
  $("answerBody").innerHTML = "";
  $("sources").innerHTML = "";
  $("routing").innerHTML = "";
  $("routing").classList.add("hidden");
  $("confBadge").className = "badge hidden";
  $("confBadge").textContent = "";
  $("answerTitle").textContent = UI_TEXT.answer;
  $("answerCard").classList.add("hidden");
  ["versionBlock","risksBlock","clarifyBlock","qaBlock","warnBlock"].forEach(
    id => $(id).classList.add("hidden")
  );
}

function beginAsk(){
  if(activeAskController) activeAskController.abort();
  activeAskController = new AbortController();
  activeAskSequence += 1;
  clearAnswerState();
  return { controller: activeAskController, sequence: activeAskSequence };
}

function isActiveAsk(request){
  return request.sequence === activeAskSequence &&
    request.controller === activeAskController &&
    !request.controller.signal.aborted;
}

function showAskError(message){
  clearAnswerState();
  $("loading").classList.add("hidden");
  $("answerTitle").textContent = UI_TEXT.error;
  $("answerBody").innerHTML = esc(message);
  $("answerCard").classList.remove("hidden");
}

async function requireOk(response){
  if(response.ok) return response;
  let detail = `HTTP ${response.status}`;
  let payload = null;
  try{
    payload = await response.json();
    detail = payload.detail || payload.error || detail;
  }catch(_error){ /* keep the status-only message */ }
  if(
    PRIVATE_MODE &&
    (response.status === 401 || response.status === 403 ||
      (payload && payload.error === "non_synthetic_database"))
  ){
    showPrivateAccessGate("Доступ не подтверждён. Проверьте токен и повторите попытку.");
    throw new PrivateAuthError();
  }
  throw new Error(detail);
}

function esc(s){
  return String(s ?? "")
    .replace(/&/g,"&amp;")
    .replace(/</g,"&lt;")
    .replace(/>/g,"&gt;")
    .replace(/"/g,"&quot;")
    .replace(/'/g,"&#39;");
}

// рендер текста с ```-блоками кода + лёгкий markdown (**bold**, `code`)
function inlineMd(s){
  return esc(s)
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\n/g, "<br>");
}
function renderAnswer(text){
  const parts = (text||"").split("```");
  let html = "";
  parts.forEach((p,i)=>{
    if(i%2===1){
      html += "<pre><code>"+esc(p.replace(/^\n/,""))+"</code></pre>";
    } else {
      // ## Заголовки — блочные <h3>, не обрамляются <br>; перенос только между текстовыми строками
      const pieces = p.split("\n").map(line =>
        line.startsWith("## ")
          ? { h: true, html: "<h3>"+esc(line.slice(3))+"</h3>" }
          : { h: false, html: inlineMd(line) }
      );
      let lined = "";
      pieces.forEach((piece, idx) => {
        if(idx > 0 && !piece.h && !pieces[idx-1].h) lined += "<br>";
        lined += piece.html;
      });
      html += lined;
    }
  });
  return html;
}

function fillList(blockId, listId, arr){
  const block = $(blockId), list = $(listId);
  if(arr && arr.length){
    list.innerHTML = arr.map(x=>"<li>"+esc(x)+"</li>").join("");
    block.classList.remove("hidden");
  } else { block.classList.add("hidden"); }
}

function renderSources(sources){
  const box = $("sources");
  if(!sources || !sources.length){ box.innerHTML = '<p class="muted">Источников нет.</p>'; return; }
  box.innerHTML = sources.map(s=>{
    const [label,cls] = SRC_LABEL[s.source_type] || ["Source","skill"];
    return `<div class="src">
      <p class="src-title">${esc(s.title)}</p>
      <div class="src-meta">
        <span class="tag ${cls}">${label}</span>
        <span>id: ${esc(s.id)}</span>
        <span>confidence: ${esc(s.confidence)}</span>
        <span>role: ${esc(REL_LABEL[s.relation]||s.relation||"supporting evidence")}</span>
        ${s.synthetic?'<span>synthetic demo</span>':''}
      </div>
      <div class="src-ref">${esc(s.ref)}</div>
    </div>`;
  }).join("");
}

function renderAnswerMeta(a){
  const badge = $("confBadge");
  badge.className = "badge " + (a.confidence||"likely");
  badge.textContent = (a.confidence_marker||"") + " " + (a.confidence||"");
  const routing = $("routing");
  const modeTag = a.mode==="llm"
    ? '<span class="mode-llm">🧠 LLM ('+esc(a.llm_model||"")+')</span> · '
    : (a.mode==="deterministic_fallback"
      ? '<span class="mode-llm">⚠ LLM off → детерминированный ответ</span> · '
      : '');
  if(modeTag || a.retrieval_rationale){
    routing.innerHTML = modeTag + "🔎 <b>"+UI_TEXT.route+"</b>" +
      (a.retrieval_rationale ? ': <span class="rationale">'+esc(a.retrieval_rationale)+'</span>' : "");
    routing.classList.remove("hidden");
  } else { routing.classList.add("hidden"); }
  fillList("versionBlock","versionList", a.version_notes);
  fillList("risksBlock","risksList", a.risks);
  fillList("clarifyBlock","clarifyList", a.clarify);
  fillList("qaBlock","qaList", a.qa_checklist);
  fillList("warnBlock","warnList", a.warnings);
  renderSources(a.sources);
}

function localizeWalkthroughPayload(payload){
  const sources = payload && payload.sources || [];
  if(!ENGLISH_WALKTHROUGH || !sources.some(source=>source.id==="DEMO-CASE-005")) return payload;
  return {
    ...payload,
    answer:
      "Validate dimension-key uniqueness, multiplicity for every fact_row_id, " +
      "unmatched keys, and business metrics at the same cutoff.\n\n" +
      "Example:\n```\nno fact_row_id may acquire unexpected multiplicity\n```",
    retrieval_rationale:
      "Intent: how-to; entity: JOIN / grain. Sources are ranked by routed lexical " +
      "relevance (BM25; RRF when embeddings are available).",
    version_notes:["Version-independent BI/data-model validation."],
    risks:[
      "Total row count or fanout_ratio can stay at 1 when a JOIN drops some rows " +
      "while duplicating others."
    ],
    clarify:[
      "Provide field names, platform versions, and the relevant QlikView/SQL fragment.",
      "Share the measure or visualization configuration to validate the migration."
    ],
    qa_checklist:[
      "Check duplicate dimension keys.",
      "Assert expected match multiplicity for every fact row.",
      "Reconcile unmatched left/right keys.",
      "Compare metrics with a direct query to the source of truth.",
      "Re-test on the installed target BI version."
    ],
    sources:sources.map(source=>source.id==="DEMO-CASE-005"
      ? {...source, title:"JOIN fan-out: validate grain before joining"}
      : source),
  };
}

function renderFullAnswer(a){
  a = localizeWalkthroughPayload(a);
  renderAnswerMeta(a);
  $("answerBody").innerHTML = renderAnswer(a.answer);
  $("answerCard").classList.remove("hidden");
}

async function ask(q){
  $("question").value = q;
  const request = beginAsk();
  const useLlm = $("llmToggle") && $("llmToggle").checked;
  if(useLlm){ return askStream(q, request); }

  $("answerCard").classList.add("hidden");
  $("loading").textContent = UI_TEXT.searching;
  $("loading").classList.remove("hidden");
  try{
    const r = await requireOk(await apiFetch("/api/ask", {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body: JSON.stringify({question:q}),
      signal: request.controller.signal
    }));
    const a = await r.json();
    if(!isActiveAsk(request)) return;
    $("loading").classList.add("hidden");
    renderFullAnswer(a);
  }catch(e){
    if((e && (e.name === "AbortError" || e.name === "PrivateAuthError")) || !isActiveAsk(request)) return;
    showAskError("Ошибка запроса: "+String(e));
  }
}

async function loadMeta(){
  if(activeMetaController) activeMetaController.abort();
  activeMetaController = new AbortController();
  const request = {
    controller: activeMetaController,
    session: privateSessionSequence,
  };
  const isCurrent = ()=>request.controller === activeMetaController &&
    !request.controller.signal.aborted && request.session === privateSessionSequence;
  try{
    const r = await requireOk(await apiFetch("/api/kb/meta", {
      signal: request.controller.signal,
    }));
    const m = await r.json();
    if(!isCurrent()) return false;
    const p = m.public_kb||{}, c = p.confidence||{};
    const llm = m.llm||{};
    $("kbmeta").innerHTML = PRIVATE_MODE
      ? `<b>Private local inspection</b> · ${p.records_count??p.total_cases??"?"} records<br>`+
        `Telegram runtime: <b>off</b> · synthetic assurance: <b>no</b> · LLM: <b>${llm.reachable?esc(llm.model||"on")+" ✓":"off"}</b>`
      : README_WALKTHROUGH
      ? (ENGLISH_WALKTHROUGH
        ? `<b>Safe public demo</b> · ${p.records_count??p.total_cases??"?"} synthetic records<br>Deterministic mode · no private data`
        : `<b>Безопасное публичное демо</b> · ${p.records_count??p.total_cases??"?"} синтетических записей<br>Детерминированный режим · без приватных данных`)
      : `KB: <b>${p.records_count??p.total_cases??"?"}</b> записей · кейсов <b>${p.cases_count??"?"}</b> · рецептов <b>${p.recipes_count??"?"}</b> · `+
        `✅${c.confirmed??"?"} 🔶${c.likely??"?"} ❌${c.unverified??"?"}<br>`+
        `project guides: <b>${(m.project_guidance||{}).records_count??"?"}</b> · skills: <b>${(m.skills||{}).skills_count??"?"}</b> · `+
        `Telegram runtime: <b>off</b> · synthetic: <b>${m.synthetic_demo?"yes":"no"}</b> · LLM: <b>${llm.reachable?esc(llm.model||"on")+" ✓":"off"}</b>`;
    const st = $("llmStatus");
    if(st){
      if(llm.reachable && llm.model_available){ st.textContent="✓ "+(llm.model||""); st.className="llm-status on"; }
      else if(llm.reachable){ st.textContent="⚠ нет модели "+(llm.model||""); st.className="llm-status off"; }
      else { st.textContent="off — запусти ollama serve"; st.className="llm-status off"; }
    }
    return true;
  }catch(e){
    if((e && e.name === "AbortError") || !isCurrent()) return false;
    if(!(e instanceof PrivateAuthError)) $("kbmeta").textContent = "KB meta недоступна";
    return false;
  }finally{
    if(activeMetaController === request.controller) activeMetaController = null;
  }
}

function applyEnglishWalkthrough(){
  if(!ENGLISH_WALKTHROUGH) return;
  document.documentElement.lang = "en";
  document.querySelector(".sub").textContent = "Synthetic local demo for QlikView → PIX BI migration";
  document.querySelector('[data-tab="chat"]').textContent = "💬 Answer";
  document.querySelector('[data-tab="cases"]').textContent = "📚 Knowledge base";
  $("question").placeholder = "Ask about the fixed synthetic JOIN/grain example…";
  $("askBtn").textContent = "Ask";
  document.querySelector(".demos-title").textContent = "Walkthrough question:";
  document.querySelector("#versionBlock h3").textContent = "🕘 Version notes";
  document.querySelector("#risksBlock h3").textContent = "⚠️ Risks / limitations";
  document.querySelector("#clarifyBlock h3").textContent = "❓ Context to provide";
  document.querySelector("#qaBlock h3").textContent = "✓ QA checklist";
  document.querySelector("#warnBlock h3").textContent = "Warnings";
  document.querySelector(".right h2").textContent = "Evidence sources";
  $("sources").innerHTML = '<p class="muted">Answer evidence appears here.</p>';
  document.querySelector(".foot").innerHTML =
    "This public walkthrough uses synthetic knowledge records only. " +
    "<b>It never reads Telegram at runtime and contains no private project context.</b>";
}

function applyReadmeWalkthroughLayout(){
  if(!README_WALKTHROUGH) return;
  $("llmToggleRow").classList.add("hidden");
  $("deepToggleRow").classList.add("hidden");
  if(!ENGLISH_WALKTHROUGH){
    document.querySelector(".demos-title").textContent = "Demo-вопрос:";
  }
}

function applyDataBoundaryLabels(){
  if(!PRIVATE_MODE || typeof document === "undefined") return;
  document.title = "BI Migration Knowledge Copilot — Private Local Inspection";
  $("runtimeSubtitle").textContent = "Private local-only inspection for a reviewed knowledge database";
  $("datasetLegend").textContent = "Private/local record";
  $("casesTitle").textContent = "Приватные локальные записи";
  $("casesCount").textContent = "загрузка private/local-only dataset…";
  $("runtimeBoundaryFooter").innerHTML =
    "Private local inspection mode. " +
    "<b>Records may contain private project context: keep this page and database local. " +
    "Telegram remains off at query time.</b>";
}

// ===== Вкладка «База знаний» =====
let CASES = [], CASES_TOTAL = 0, CASES_TOPICS = [];
const cfilter = { q:"", type:"all", conf:"all", topic:"all" };
const CM = {confirmed:"✅", likely:"🔶", unverified:"❌"};
let activeModalController = null;
let activeModalSequence = 0;

async function loadCases(){
  if(CASES.length) return;                 // грузим один раз
  if(activeCasesController) activeCasesController.abort();
  activeCasesController = new AbortController();
  const request = {
    controller: activeCasesController,
    session: privateSessionSequence,
  };
  const isCurrent = ()=>request.controller === activeCasesController &&
    !request.controller.signal.aborted && request.session === privateSessionSequence;
  try{
    const r = await requireOk(await apiFetch("/api/kb/cases", {
      signal: request.controller.signal,
    }));
    const d = await r.json();
    if(!isCurrent()) return;
    CASES = d.cases || []; CASES_TOTAL = d.total || CASES.length; CASES_TOPICS = d.topics || [];
    buildTypeFilters(); buildConfFilters(); buildTopicFilters(); renderCases();
  }catch(e){
    if((e && e.name === "AbortError") || !isCurrent()) return;
    if(!(e instanceof PrivateAuthError)){
      $("casesGrid").innerHTML = '<p class="muted">Не удалось загрузить кейсы: '+esc(String(e))+'</p>';
    }
  }finally{
    if(activeCasesController === request.controller) activeCasesController = null;
  }
}
function confCount(conf){ return conf==="all" ? CASES.length : CASES.filter(c=>c.confidence===conf).length; }
function typeCount(type){ return type==="all" ? CASES.length : CASES.filter(c=>c.source_type===type).length; }
function buildTypeFilters(){
  const box = $("typeFilters");
  const presentTypes = [...new Set(CASES.map(c=>c.source_type).filter(Boolean))].sort();
  const defs = [["all","Все типы"]].concat(
    presentTypes.map(type=>[type, (SRC_LABEL[type]||[type])[0]])
  );
  box.innerHTML = defs.map(([v,l])=>`<span class="fchip ${cfilter.type===v?'active':''}" data-type="${esc(v)}">${esc(l)}<span class="cnt">${typeCount(v)}</span></span>`).join("");
  box.querySelectorAll(".fchip").forEach(ch=>ch.onclick=()=>{ cfilter.type=ch.dataset.type; buildTypeFilters(); renderCases(); });
}
function buildConfFilters(){
  const box = $("confFilters");
  const defs = [["all","Все"],["confirmed","✅ confirmed"],["likely","🔶 likely"],["unverified","❌ unverified"]];
  box.innerHTML = defs.map(([v,l])=>`<span class="fchip ${cfilter.conf===v?'active':''}" data-conf="${v}">${l}<span class="cnt">${confCount(v)}</span></span>`).join("");
  box.querySelectorAll(".fchip").forEach(ch=>ch.onclick=()=>{ cfilter.conf=ch.dataset.conf; buildConfFilters(); renderCases(); });
}
function topicTokens(c){ return (c.topic||"").replace(/\//g,",").split(",").map(s=>s.trim()).filter(Boolean); }
function buildTopicFilters(){
  const cnt = {};
  CASES.forEach(c=>topicTokens(c).forEach(t=>{ cnt[t]=(cnt[t]||0)+1; }));
  const top = Object.entries(cnt).sort((a,b)=>b[1]-a[1]).slice(0,14).map(x=>x[0]);
  const box = $("topicFilters");
  box.innerHTML = [`<span class="fchip ${cfilter.topic==='all'?'active':''}" data-topic="all">Все темы</span>`]
    .concat(top.map(t=>`<span class="fchip ${cfilter.topic===t?'active':''}" data-topic="${esc(t)}">${esc(t)}<span class="cnt">${cnt[t]}</span></span>`)).join("");
  box.querySelectorAll(".fchip").forEach(ch=>ch.onclick=()=>{ cfilter.topic=ch.dataset.topic; buildTopicFilters(); renderCases(); });
}
function renderCases(){
  const q = cfilter.q.toLowerCase();
  const list = CASES.filter(c=>{
    if(cfilter.type!=="all" && c.source_type!==cfilter.type) return false;
    if(cfilter.conf!=="all" && c.confidence!==cfilter.conf) return false;
    if(cfilter.topic!=="all" && !((c.topic||"").toLowerCase().includes(cfilter.topic.toLowerCase()))) return false;
    if(q && !((c.id+" "+c.title+" "+c.topic+" "+(c.origin||"")).toLowerCase().includes(q))) return false;
    return true;
  });
  const datasetLabel = PRIVATE_MODE ? "private/local-only dataset" : "synthetic demo dataset";
  $("casesCount").innerHTML = `Показано <b>${list.length}</b> из ${CASES_TOTAL} записей · ${datasetLabel} · Telegram runtime off`;
  $("casesEmpty").classList.toggle("hidden", list.length>0);
  $("casesGrid").innerHTML = list.map(c=>{
    const topics = topicTokens(c).map(t=>`<span class="case-topic">${esc(t)}</span>`).join("");
    const [typeLabel,typeClass] = SRC_LABEL[c.source_type] || ["Record","skill"];
    return `<div class="case-card c-${esc(c.confidence)}" data-id="${esc(c.id)}">
      <div class="case-top">
        <span class="case-id">${esc(c.id)}</span>
        <span class="cbadge ${esc(c.confidence)}">${CM[c.confidence]||""} ${esc(c.confidence)}</span>
      </div>
      <p class="case-title">${esc(c.title)}</p>
      <div class="case-tags"><span class="tag ${typeClass}">${esc(typeLabel)}</span>${topics}${c.has_code?'<span class="case-code">‹/› код</span>':''}${c.legal_review?'<span class="case-legal">⚖ legal</span>':''}</div>
      ${c.origin?`<div class="case-origin">origin: ${esc(c.origin)}</div>`:''}
    </div>`;
  }).join("");
}
const CASE_FIELDS = [
  ["problem","Задача / проблема",""],
  ["solution","Целевой подход",""],
  ["example","Пример","code"],
  ["qv_analog","Аналог в QlikView","qv"],
  ["version_notes","Версии","ver"],
  ["applicability","Где применимо",""],
  ["evidence","Источник / evidence","evid"],
  ["keywords","Ключевые слова",""],
];
async function openCase(id){
  if(activeModalController) activeModalController.abort();
  activeModalController = new AbortController();
  activeModalSequence += 1;
  const request = {controller:activeModalController, sequence:activeModalSequence};
  const m=$("modal");
  $("mId").textContent=String(id||"");
  const pendingBadge=$("mBadge"); pendingBadge.className="cbadge"; pendingBadge.textContent="";
  $("mTitle").textContent="Загрузка записи…";
  $("mTags").innerHTML="";
  $("mOrigin").textContent="";
  $("mBody").innerHTML='<p class="muted">Загрузка…</p>';
  m.classList.remove("hidden");
  try{
    const r=await requireOk(await apiFetch("/api/kb/case/"+encodeURIComponent(id), {
      signal: request.controller.signal
    }));
    const c=await r.json();
    if(request.sequence!==activeModalSequence || request.controller!==activeModalController || request.controller.signal.aborted) return;
    $("mId").textContent=c.id||id;
    const conf=c.confidence||"likely";
    const b=$("mBadge"); b.className="cbadge "+conf; b.textContent=(CM[conf]||"")+" "+conf;
    $("mTitle").textContent=c.title||"";
    $("mTags").innerHTML=topicTokens(c).map(t=>`<span class="case-topic">${esc(t)}</span>`).join("")+(c.has_code?'<span class="case-code">‹/› код</span>':'')+(c.legal_review?'<span class="case-legal">⚖ legal</span>':'');
    let html="";
    CASE_FIELDS.forEach(([k,label,cls])=>{
      let v=c[k]; if(!v) return; v=String(v).trim(); if(!v) return;
      if(k==="example"){
        const code=v.replace(/`/g,"").trim();
        if(!code || code.startsWith("—")) return;
        html+=`<div class="mfield"><h4>${label}</h4><pre>${esc(code)}</pre></div>`;
      } else {
        if(v==="—" || /^—(\s|\()/.test(v)) return;
        html+=`<div class="mfield ${cls}"><h4>${label}</h4><div class="mtext">${inlineMd(v)}</div></div>`;
      }
    });
    if(!html){
      html='<div class="mfield"><div class="mtext muted">Краткий кейс-факт — суть отражена в заголовке выше; детали могут зависеть от версии PIX BI.</div></div>';
    }
    $("mBody").innerHTML=html;
    const [typeLabel] = SRC_LABEL[c.source_type] || ["Knowledge record"];
    const footer = typeLabel + (c.source_category ? " · "+c.source_category : "");
    $("mOrigin").textContent = footer;
  }catch(e){
    if((e && (e.name === "AbortError" || e.name === "PrivateAuthError")) || request.sequence!==activeModalSequence) return;
    $("mTitle").textContent="Запись недоступна";
    $("mBody").innerHTML="Ошибка загрузки записи: "+esc(String(e));
  }
}
function closeModal(){
  if(activeModalController) activeModalController.abort();
  activeModalSequence += 1;
  $("modal").classList.add("hidden");
}

function switchTab(name){
  document.querySelectorAll(".tab").forEach(t=>t.classList.toggle("active", t.dataset.tab===name));
  $("view-chat").classList.toggle("hidden", name!=="chat");
  $("view-cases").classList.toggle("hidden", name!=="cases");
  if(name==="cases") loadCases();
}

function createStreamState(){
  return {meta:null, answer:"", fallback:null, done:false};
}

function recordStreamEvent(state, eventName, data){
  if(state.done && eventName!=="message") throw new Error("stream continued after done event");
  if(eventName === "meta"){
    if(state.meta) throw new Error("duplicate stream metadata");
    state.meta = data;
  } else if(eventName === "token"){
    state.answer += String((data && data.text)||"");
  } else if(eventName === "fallback"){
    state.fallback = data;
    state.answer = String((data && data.answer)||"");
  } else if(eventName === "done"){
    state.done = true;
  } else if(eventName === "error"){
    throw new Error((data && data.error)||"stream error");
  }
}

function completedStreamPayload(state){
  if(!state.done) throw new Error("stream ended before done event");
  if(state.fallback){
    if(!state.answer.trim()) throw new Error("fallback stream contained no answer");
    return {kind:"fallback", payload:state.fallback};
  }
  if(!state.meta) throw new Error("stream contained no metadata");
  if(!state.answer.trim()) throw new Error("stream contained no answer");
  return {kind:"answer", meta:state.meta, answer:state.answer};
}

async function askStream(q, request){
  $("answerCard").classList.add("hidden");
  clearAnswerState();
  const deep = $("deepToggle") && $("deepToggle").checked;
  $("loading").textContent = deep
    ? "🐢 Ищу источники; модель работает в расширенном режиме…"
    : "🧠 Ищу источники; модель формулирует ответ…";
  $("loading").classList.remove("hidden");

  let response;
  try{
    response = await requireOk(await apiFetch("/api/ask_llm_stream", {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body: JSON.stringify({question:q, deep:deep}),
      signal: request.controller.signal
    }));
  }catch(e){
    if((e && (e.name === "AbortError" || e.name === "PrivateAuthError")) || !isActiveAsk(request)) return;
    showAskError("Ошибка соединения: "+String(e));
    return;
  }

  if(!isActiveAsk(request)) return;

  try{
    // Ollama недоступна → fallback JSON (не SSE)
    const ct = response.headers.get("content-type")||"";
    if(!ct.includes("text/event-stream")){
      const a = await response.json();
      if(!isActiveAsk(request)) return;
      $("loading").classList.add("hidden");
      renderFullAnswer(a);
      return;
    }

    // SSE streaming
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    let currentEvent = "message";
    const streamState = createStreamState();

    while(true){
      const {done, value} = await reader.read();
      if(!isActiveAsk(request)){
        await reader.cancel();
        return;
      }
      if(done) break;
      buf += decoder.decode(value, {stream:true});
      const lines = buf.split("\n");
      buf = lines.pop(); // незавершённая строка остаётся в буфере

      for(const line of lines){
        if(line.startsWith("event: ")){
          currentEvent = line.slice(7).trim();
        } else if(line.startsWith("data: ")){
          let data;
          try{ data = JSON.parse(line.slice(6)); }
          catch(_error){ throw new Error("invalid SSE data"); }
          recordStreamEvent(streamState, currentEvent, data);
        } else if(line === ""){
          currentEvent = "message";
        }
      }
    }

    const completed = completedStreamPayload(streamState);
    if(!isActiveAsk(request)) return;
    $("loading").classList.add("hidden");
    if(completed.kind === "fallback"){
      renderFullAnswer(completed.payload);
    } else {
      renderAnswerMeta(completed.meta);
      $("answerBody").innerHTML = renderAnswer(completed.answer);
      $("answerCard").classList.remove("hidden");
    }
  }catch(e){
    if((e && (e.name === "AbortError" || e.name === "PrivateAuthError")) || !isActiveAsk(request)) return;
    showAskError("Ошибка потока: "+String(e));
  }
}

function setupPrivateAccessGate(){
  if(!PRIVATE_MODE) return false;
  const form = $("privateAccessForm");
  const input = $("privateTokenInput");
  const submit = $("privateAccessSubmit");
  const status = $("privateAccessStatus");
  if(!privateModeOriginIsLiteralLoopback()){
    showPrivateAccessGate(
      "Private-mode доступен только с literal loopback URL (localhost, 127.0.0.1 или ::1).",
      false,
    );
    input.disabled = true;
    submit.disabled = true;
    return true;
  }
  form.addEventListener("submit", async (event)=>{
    event.preventDefault();
    let candidate = input.value;
    input.value = "";
    const tokenAccepted = rememberPrivateAccessToken(candidate);
    // Do not retain a second capability reference in this async closure while
    // metadata is loading or the page is eligible for BFCache.
    candidate = "";
    if(!tokenAccepted){
      showPrivateAccessGate("Введите локальный ASCII-токен длиной не менее 32 символов.");
      return;
    }
    const accessSession = privateSessionSequence;
    submit.disabled = true;
    status.textContent = "Проверяю локальный доступ…";
    const authorized = await loadMeta();
    if(accessSession !== privateSessionSequence) return;
    if(!authorized){
      showPrivateAccessGate("Не удалось подтвердить доступ. Введите токен заново.");
      return;
    }
    status.textContent = "";
    submit.disabled = false;
    hidePrivateAccessGate();
    if(PAGE_PARAMS.get("demo") === "join" && !privateInitialDemoStarted){
      privateInitialDemoStarted = true;
      ask(ENGLISH_WALKTHROUGH ? ENGLISH_JOIN_QUESTION : DEMO_QUESTIONS[3]);
    } else if(!$("view-cases").classList.contains("hidden")){
      loadCases();
    }
  });
  showPrivateAccessGate();
  return true;
}

function init(){
  applyEnglishWalkthrough();
  applyReadmeWalkthroughLayout();
  applyDataBoundaryLabels();
  const box = $("demoBtns");
  const questions = README_WALKTHROUGH
    ? [ENGLISH_WALKTHROUGH ? ENGLISH_JOIN_QUESTION : DEMO_QUESTIONS[3]]
    : DEMO_QUESTIONS;
  questions.forEach(q=>{
    const b = document.createElement("button");
    b.className = "chip"; b.textContent = q;
    b.onclick = ()=>ask(q);
    box.appendChild(b);
  });
  $("askBtn").onclick = ()=>{ const q=$("question").value.trim(); if(q) ask(q); };
  $("question").addEventListener("keydown",(e)=>{ if(e.key==="Enter"&&(e.ctrlKey||e.metaKey)){ const q=$("question").value.trim(); if(q) ask(q);} });
  document.querySelectorAll(".tab").forEach(t=>t.onclick=()=>switchTab(t.dataset.tab));
  $("casesSearch").addEventListener("input",(e)=>{ cfilter.q=e.target.value; renderCases(); });
  $("casesGrid").addEventListener("click",(e)=>{ const card=e.target.closest(".case-card"); if(card&&card.dataset.id) openCase(card.dataset.id); });
  $("modalClose").onclick=closeModal;
  $("modal").addEventListener("click",(e)=>{ if(e.target.id==="modal") closeModal(); });
  document.addEventListener("keydown",(e)=>{ if(e.key==="Escape") closeModal(); });
  if(setupPrivateAccessGate()) return;
  loadMeta();
  // A fixed, synthetic-only deep link is useful for portfolio screenshots and
  // reviewer walkthroughs without accepting arbitrary query text from the URL.
  if(PAGE_PARAMS.get("demo") === "join"){
    ask(ENGLISH_WALKTHROUGH ? ENGLISH_JOIN_QUESTION : DEMO_QUESTIONS[3]);
  }
}
if(typeof document !== "undefined") init();

function handlePageHide(){
  privateAccessToken = "";
  if(!PRIVATE_MODE || typeof document === "undefined") return;
  showPrivateAccessGate(
    "Private-сессия очищена. Введите токен заново для продолжения.",
    false,
  );
}

if(typeof window !== "undefined" && typeof window.addEventListener === "function"){
  window.addEventListener("pagehide", handlePageHide);
  window.addEventListener("pageshow", (event)=>{
    if(PRIVATE_MODE && event && event.persisted) handlePageHide();
  });
}

if(typeof module !== "undefined" && module.exports){
  module.exports = {
    apiFetch,
    privateModeOriginIsLiteralLoopback,
    requireOk,
    rememberPrivateAccessToken,
    showPrivateAccessGate,
    clearPrivateDataView,
    handlePageHide,
    loadMeta,
    loadCases,
    setupPrivateAccessGate,
    clearAnswerState,
    showAskError,
    openCase,
    localizeWalkthroughPayload,
    createStreamState,
    recordStreamEvent,
    completedStreamPayload,
    applyDataBoundaryLabels,
  };
}
