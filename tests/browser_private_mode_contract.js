"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "..");
const appPath = path.join(root, "web", "app.js");
const indexPath = path.join(root, "web", "index.html");

function loadApp(search, onPagehide, onPageshow, origin="http://127.0.0.1:8000"){
  delete require.cache[require.resolve(appPath)];
  delete global.document;
  global.window = {
    // Browsers expose a canonical WHATWG serialization through location.origin.
    location:{search, origin:new URL(origin).origin},
    addEventListener:(name, callback)=>{
      if(name === "pagehide" && onPagehide) onPagehide(callback);
      if(name === "pageshow" && onPageshow) onPageshow(callback);
    },
  };
  return require(appPath);
}

function requestPath(url){
  return new URL(url).pathname;
}

function mockElement(initialClasses=[]){
  const classes = new Set(initialClasses);
  const listeners = {};
  return {
    value:"", innerHTML:"", textContent:"", className:"",
    disabled:false, checked:false,
    classList:{
      add:(name)=>classes.add(name),
      remove:(name)=>classes.delete(name),
      contains:(name)=>classes.has(name),
      toggle:(name, force)=>force ? classes.add(name) : classes.delete(name),
    },
    addEventListener:(name, callback)=>{ listeners[name] = callback; },
    querySelectorAll:()=>[],
    focus:()=>{},
    _listeners:listeners,
  };
}

function privateFailureDocument(){
  const ids = [
    "answerBody", "sources", "routing", "confBadge", "answerTitle",
    "answerCard", "versionBlock", "risksBlock", "clarifyBlock",
    "qaBlock", "warnBlock", "casesGrid", "casesCount", "modal", "kbmeta",
    "privateGate", "privateTokenInput", "privateAccessForm", "privateAccessSubmit", "privateAccessStatus",
    "versionList", "risksList", "clarifyList", "qaList", "warnList",
    "question", "casesSearch", "mId", "mBadge", "mTitle", "mTags", "mOrigin", "mBody",
    "typeFilters", "confFilters", "topicFilters", "casesEmpty", "llmStatus", "loading",
    "runtimeSubtitle", "datasetLegend", "casesTitle", "runtimeBoundaryFooter",
  ];
  const elements = Object.fromEntries(ids.map((id)=>[id, mockElement()]));
  elements.privateGate.classList.add("hidden");
  elements.modal.classList.add("hidden");
  const body = mockElement();
  global.document = {getElementById:(id)=>elements[id], body};
  return {elements, body};
}

function metadataPayload(){
  return {
    public_kb:{
      records_count:1, cases_count:1, recipes_count:0,
      confidence:{confirmed:1, likely:0, unverified:0},
    },
    project_guidance:{records_count:0},
    skills:{skills_count:0},
    synthetic_demo:false,
    llm:{reachable:true, model_available:true, model:"private-model"},
  };
}

function casesPayload(title="private case", topic="private topic", sourceType="community_case"){
  return {
    total:1,
    topics:[topic],
    cases:[{
      id:"PRIVATE-001", title, topic, confidence:"confirmed",
      source_type:sourceType, origin:"private origin",
    }],
  };
}

function deferred(){
  let resolve;
  const promise = new Promise((done)=>{ resolve = done; });
  return {promise, resolve};
}

async function testPrivateHeaderContract(){
  let pagehide;
  const api = loadApp("?private=1", (callback)=>{ pagehide = callback; });
  const secret = "test-" + "x".repeat(32);
  const calls = [];
  global.fetch = async (url, options)=>{
    calls.push({url, options});
    return {ok:true, status:200};
  };

  assert.equal(api.rememberPrivateAccessToken(secret), true);
  const controller = new AbortController();
  const endpoints = [
    ["/api/ask", {method:"POST", headers:{"Content-Type":"application/json"}, body:"{}", signal:controller.signal}],
    ["/api/kb/meta", {}],
    ["/api/kb/cases", {}],
    ["/api/kb/case/DEMO-CASE-005", {signal:controller.signal}],
    ["/api/ask_llm_stream", {method:"POST", headers:{"Content-Type":"application/json"}, body:"{}"}],
  ];
  for(const [url, options] of endpoints) await api.apiFetch(url, options);

  assert.equal(calls.length, endpoints.length);
  for(const call of calls){
    assert.equal(new Headers(call.options.headers).get("X-KB-Private-Token"), secret);
    assert.equal(call.options.cache, "no-store");
    assert.equal(call.options.redirect, "error");
    assert.equal(call.url.includes(secret), false);
  }
  assert.equal(new Headers(calls[0].options.headers).get("Content-Type"), "application/json");
  assert.equal(calls[0].options.signal, controller.signal);
  assert.equal(calls[0].options.body, "{}");

  await api.apiFetch("/api/health", {headers:{"X-KB-Private-Token":"caller-" + "value"}});
  assert.equal(new Headers(calls.at(-1).options.headers).has("X-KB-Private-Token"), false);
  await assert.rejects(()=>api.apiFetch("https://example.test/api/kb/meta"), /same-origin/);
  await assert.rejects(()=>api.apiFetch("//example.test/api/kb/meta"), /same-origin/);

  pagehide();
  await api.apiFetch("/api/kb/meta");
  assert.equal(new Headers(calls.at(-1).options.headers).has("X-KB-Private-Token"), false);
}

async function testPagehideClearsPrivateSnapshotAndRestoresLockedGate(){
  let pagehide;
  const api = loadApp("?private=1", (callback)=>{ pagehide = callback; });
  const {elements, body} = privateFailureDocument();
  api.applyDataBoundaryLabels();
  const secret = "private-" + "s".repeat(32);
  let casesRequests = 0;
  global.fetch = async (url)=>{
    if(requestPath(url) === "/api/kb/meta"){
      return {ok:true, status:200, json:async()=>metadataPayload()};
    }
    if(requestPath(url) === "/api/kb/cases"){
      casesRequests += 1;
      return {ok:true, status:200, json:async()=>casesPayload()};
    }
    throw new Error("unexpected URL: "+url);
  };

  assert.equal(api.rememberPrivateAccessToken(secret), true);
  await api.loadMeta();
  await api.loadCases();
  assert.match(elements.casesGrid.innerHTML, /private case/);
  assert.match(elements.topicFilters.innerHTML, /private topic/);
  assert.equal(elements.llmStatus.textContent, "✓ private-model");
  assert.match(elements.kbmeta.innerHTML, /Private local inspection/);
  assert.doesNotMatch(elements.kbmeta.innerHTML, /Safe public demo/);
  assert.match(elements.casesCount.innerHTML, /private\/local-only dataset/);
  assert.doesNotMatch(elements.casesCount.innerHTML, /synthetic demo dataset/);
  assert.equal(elements.datasetLegend.textContent, "Private/local record");
  assert.equal(elements.casesTitle.textContent, "Приватные локальные записи");
  assert.match(elements.runtimeBoundaryFooter.innerHTML, /may contain private project context/);
  assert.doesNotMatch(elements.runtimeBoundaryFooter.innerHTML, /contains no private project context/);

  elements.privateTokenInput.value = secret;
  elements.question.value = "private question";
  elements.answerBody.innerHTML = "private answer";
  elements.sources.innerHTML = "private source";
  elements.routing.innerHTML = "private route";
  elements.versionList.innerHTML = "private version";
  elements.risksList.innerHTML = "private risk";
  elements.clarifyList.innerHTML = "private clarification";
  elements.qaList.innerHTML = "private checklist";
  elements.warnList.innerHTML = "private warning";
  elements.modal.classList.remove("hidden");
  elements.mId.textContent = "PRIVATE-001";
  elements.mBadge.textContent = "confirmed";
  elements.mTitle.textContent = "private title";
  elements.mTags.innerHTML = "private tags";
  elements.mOrigin.textContent = "private origin";
  elements.mBody.innerHTML = "private body";

  pagehide();

  assert.equal(elements.privateGate.classList.contains("hidden"), false);
  assert.equal(body.classList.contains("private-locked"), true);
  assert.equal(elements.privateTokenInput.value, "");
  assert.equal(elements.privateAccessSubmit.disabled, false);
  assert.match(elements.privateAccessStatus.textContent, /очищена/);
  for(const id of [
    "answerBody", "sources", "routing", "versionList", "risksList",
    "clarifyList", "qaList", "warnList", "casesGrid", "typeFilters",
    "confFilters", "topicFilters", "mTags", "mBody",
  ]) assert.equal(elements[id].innerHTML, "", `${id} retained private HTML`);
  for(const id of ["question", "casesSearch"]){
    assert.equal(elements[id].value, "", `${id} retained private input`);
  }
  for(const id of ["mId", "mBadge", "mTitle", "mOrigin"]){
    assert.equal(elements[id].textContent, "", `${id} retained private text`);
  }
  assert.equal(elements.modal.classList.contains("hidden"), true);
  assert.equal(elements.answerCard.classList.contains("hidden"), true);
  assert.equal(elements.loading.classList.contains("hidden"), true);
  assert.equal(elements.kbmeta.textContent, "Private KB заблокирована");
  assert.equal(elements.llmStatus.textContent.includes("private-model"), false);

  assert.equal(api.rememberPrivateAccessToken("again-" + "a".repeat(32)), true);
  await api.loadCases();
  assert.equal(casesRequests, 2, "pagehide must discard the in-memory case cache");
  pagehide();
}

async function testPagehideInvalidatesDelayedPrivateLoadersAndAuthorization(){
  let pagehide;
  const api = loadApp("?private=1", (callback)=>{ pagehide = callback; });
  const {elements, body} = privateFailureDocument();
  api.setupPrivateAccessGate();

  const metaBody = deferred();
  const casesBody = deferred();
  const requestSignals = [];
  global.fetch = async (url, options)=>{
    requestSignals.push(options.signal);
    if(requestPath(url) === "/api/kb/meta"){
      return {ok:true, status:200, json:()=>metaBody.promise};
    }
    if(requestPath(url) === "/api/kb/cases"){
      return {ok:true, status:200, json:()=>casesBody.promise};
    }
    throw new Error("unexpected URL: "+url);
  };

  const secret = "delayed-" + "d".repeat(32);
  elements.privateTokenInput.value = secret;
  const submitPromise = elements.privateAccessForm._listeners.submit({preventDefault:()=>{}});
  const casesPromise = api.loadCases();
  pagehide();
  metaBody.resolve(metadataPayload());
  casesBody.resolve(casesPayload("late private case", "late private topic"));
  await Promise.all([submitPromise, casesPromise]);

  assert.equal(requestSignals.length, 2);
  assert.equal(requestSignals.every((signal)=>signal.aborted), true);
  assert.equal(elements.privateGate.classList.contains("hidden"), false);
  assert.equal(body.classList.contains("private-locked"), true);
  assert.equal(elements.privateAccessSubmit.disabled, false);
  assert.equal(elements.privateTokenInput.value, "");
  assert.equal(elements.kbmeta.textContent, "Private KB заблокирована");
  assert.equal(elements.casesGrid.innerHTML, "");
  assert.equal(elements.topicFilters.innerHTML, "");
  assert.equal(elements.llmStatus.textContent.includes("private-model"), false);

  let lastOptions;
  global.fetch = async (_url, options)=>{ lastOptions = options; return {ok:true}; };
  await api.apiFetch("/api/kb/meta");
  assert.equal(new Headers(lastOptions.headers).has("X-KB-Private-Token"), false);
}

async function testPersistedPageshowAloneClearsPrivateSnapshotAndCache(){
  let pagehide;
  let pageshow;
  const api = loadApp(
    "?private=1",
    (callback)=>{ pagehide = callback; },
    (callback)=>{ pageshow = callback; },
  );
  const {elements, body} = privateFailureDocument();
  const secret = "pageshow-" + "p".repeat(32);
  let casesRequests = 0;
  let lastOptions;
  global.fetch = async (url, options)=>{
    lastOptions = options;
    if(requestPath(url) === "/api/kb/meta"){
      return {ok:true, status:200, json:async()=>metadataPayload()};
    }
    if(requestPath(url) === "/api/kb/cases"){
      casesRequests += 1;
      return {ok:true, status:200, json:async()=>casesPayload()};
    }
    throw new Error("unexpected URL: "+url);
  };

  assert.equal(typeof pagehide, "function");
  assert.equal(typeof pageshow, "function");
  assert.equal(api.rememberPrivateAccessToken(secret), true);
  await api.loadMeta();
  await api.loadCases();
  elements.privateTokenInput.value = secret;
  elements.question.value = "pageshow private question";
  elements.answerBody.innerHTML = "pageshow private answer";
  elements.sources.innerHTML = "pageshow private source";
  elements.mBody.innerHTML = "pageshow private modal";
  elements.modal.classList.remove("hidden");

  pageshow({persisted:false});
  await api.apiFetch("/api/kb/meta");
  assert.equal(new Headers(lastOptions.headers).get("X-KB-Private-Token"), secret);
  assert.match(elements.casesGrid.innerHTML, /private case/);

  pageshow({persisted:true});

  assert.equal(elements.privateGate.classList.contains("hidden"), false);
  assert.equal(body.classList.contains("private-locked"), true);
  assert.equal(elements.privateAccessSubmit.disabled, false);
  assert.equal(elements.privateTokenInput.value, "");
  assert.equal(elements.question.value, "");
  assert.equal(elements.answerBody.innerHTML, "");
  assert.equal(elements.sources.innerHTML, "");
  assert.equal(elements.casesGrid.innerHTML, "");
  assert.equal(elements.topicFilters.innerHTML, "");
  assert.equal(elements.mBody.innerHTML, "");
  assert.equal(elements.modal.classList.contains("hidden"), true);
  assert.equal(elements.kbmeta.textContent, "Private KB заблокирована");
  assert.equal(elements.llmStatus.textContent.includes("private-model"), false);

  await api.apiFetch("/api/kb/meta");
  assert.equal(new Headers(lastOptions.headers).has("X-KB-Private-Token"), false);
  assert.equal(api.rememberPrivateAccessToken("again-" + "b".repeat(32)), true);
  await api.loadCases();
  assert.equal(casesRequests, 2, "persisted pageshow must discard the case cache");
}

async function testPersistedPageshowInvalidatesDelayedPrivateAuthorization(){
  let pageshow;
  const api = loadApp(
    "?private=1",
    undefined,
    (callback)=>{ pageshow = callback; },
  );
  const {elements, body} = privateFailureDocument();
  api.setupPrivateAccessGate();

  const metaBody = deferred();
  const casesBody = deferred();
  const requestSignals = [];
  global.fetch = async (url, options)=>{
    requestSignals.push(options.signal);
    if(requestPath(url) === "/api/kb/meta"){
      return {ok:true, status:200, json:()=>metaBody.promise};
    }
    if(requestPath(url) === "/api/kb/cases"){
      return {ok:true, status:200, json:()=>casesBody.promise};
    }
    throw new Error("unexpected URL: "+url);
  };

  elements.privateTokenInput.value = "delayed-pageshow-" + "r".repeat(32);
  const submitPromise = elements.privateAccessForm._listeners.submit({preventDefault:()=>{}});
  const casesPromise = api.loadCases();
  pageshow({persisted:true});
  metaBody.resolve(metadataPayload());
  casesBody.resolve(casesPayload("late pageshow case", "late pageshow topic"));
  await Promise.all([submitPromise, casesPromise]);

  assert.equal(requestSignals.length, 2);
  assert.equal(requestSignals.every((signal)=>signal.aborted), true);
  assert.equal(elements.privateGate.classList.contains("hidden"), false);
  assert.equal(body.classList.contains("private-locked"), true);
  assert.equal(elements.privateAccessSubmit.disabled, false);
  assert.equal(elements.privateTokenInput.value, "");
  assert.equal(elements.kbmeta.textContent, "Private KB заблокирована");
  assert.equal(elements.casesGrid.innerHTML, "");
  assert.equal(elements.topicFilters.innerHTML, "");
  assert.equal(elements.llmStatus.textContent.includes("private-model"), false);

  let lastOptions;
  global.fetch = async (_url, options)=>{ lastOptions = options; return {ok:true}; };
  await api.apiFetch("/api/kb/meta");
  assert.equal(new Headers(lastOptions.headers).has("X-KB-Private-Token"), false);
}

async function testDefaultModeCannotAttachCapability(){
  const api = loadApp("?private=0");
  const calls = [];
  global.fetch = async (url, options)=>{
    calls.push({url, options});
    return {ok:true, status:200};
  };
  assert.equal(api.rememberPrivateAccessToken("test-" + "y".repeat(32)), false);
  await api.apiFetch("/api/kb/meta", {headers:{"X-KB-Private-Token":"caller-" + "value"}});
  assert.equal(new Headers(calls[0].options.headers).has("X-KB-Private-Token"), false);
  assert.equal(global.window.location.search, "?private=0");
}

async function testPrivateCapabilityRequiresLiteralLoopbackOrigin(){
  const secret = "origin-" + "l".repeat(32);
  for(const origin of [
    "http://127.0.0.1:8000",
    "https://localhost:8443",
    "http://[::1]:8000",
    // WHATWG URL parsing canonicalizes these numeric IPv4 spellings before
    // browsers expose location.origin; the effective hostname is 127.0.0.1.
    "http://127.1:8000",
    "http://2130706433:8000",
  ]){
    const api = loadApp("?private=1", undefined, undefined, origin);
    let lastUrl;
    let lastOptions;
    global.fetch = async (url, options)=>{
      lastUrl = url;
      lastOptions = options;
      return {ok:true};
    };
    assert.equal(api.privateModeOriginIsLiteralLoopback(), true, origin);
    assert.equal(api.rememberPrivateAccessToken(secret), true, origin);
    await api.apiFetch("/api/kb/meta");
    const canonicalOrigin = new URL(origin).origin;
    assert.equal(global.window.location.origin, canonicalOrigin, origin);
    assert.equal(lastUrl, new URL("/api/kb/meta", canonicalOrigin).href, origin);
    assert.equal(new Headers(lastOptions.headers).get("X-KB-Private-Token"), secret, origin);
  }

  for(const origin of [
    "https://attacker.example",
    "http://127.0.0.1.attacker.example",
  ]){
    const api = loadApp("?private=1", undefined, undefined, origin);
    const {elements, body} = privateFailureDocument();
    let calls = 0;
    let lastOptions;
    global.fetch = async (_url, options)=>{
      calls += 1;
      lastOptions = options;
      return {ok:true, options};
    };
    assert.equal(api.privateModeOriginIsLiteralLoopback(), false, origin);
    assert.equal(api.rememberPrivateAccessToken(secret), false, origin);
    assert.equal(api.setupPrivateAccessGate(), true, origin);
    assert.equal(elements.privateAccessSubmit.disabled, true, origin);
    assert.equal(elements.privateTokenInput.disabled, true, origin);
    assert.equal(body.classList.contains("private-locked"), true, origin);
    assert.match(elements.privateAccessStatus.textContent, /literal loopback/, origin);
    try{ await api.apiFetch("/api/kb/meta"); }
    catch(error){ assert.match(String(error), /same-origin/, origin); }
    assert.ok(calls === 0 || calls === 1, origin);
    if(lastOptions){
      assert.equal(
        new Headers(lastOptions.headers).has("X-KB-Private-Token"),
        false,
        origin,
      );
    }
  }
}

async function testPrivateAuthorityIsRecheckedImmediatelyBeforeFetch(){
  const api = loadApp("?private=1");
  const secret = "recheck-" + "t".repeat(32);
  let calls = 0;
  global.fetch = async ()=>{ calls += 1; return {ok:true}; };
  assert.equal(api.rememberPrivateAccessToken(secret), true);
  const options = {};
  Object.defineProperty(options, "method", {
    enumerable:true,
    get:()=>{
      // This remains loopback, but it is not the canonical origin validated
      // for the request target and capability above.
      global.window.location.origin = new URL("http://localhost:8000").origin;
      return "GET";
    },
  });
  await assert.rejects(
    ()=>api.apiFetch("/api/kb/meta", options),
    /literal loopback/,
  );
  assert.equal(calls, 0);
}

async function testPrivateTypeFilterEscapesStoredSourceType(){
  const api = loadApp("?private=1");
  const {elements} = privateFailureDocument();
  const secret = "filter-" + "x".repeat(32);
  const hostileType = '\"><img src=x onerror="globalThis.compromised=true">';
  globalThis.compromised = false;
  global.fetch = async (url)=>{
    if(requestPath(url) === "/api/kb/cases"){
      return {ok:true, status:200, json:async()=>casesPayload("private", "topic", hostileType)};
    }
    throw new Error("unexpected URL: "+url);
  };
  assert.equal(api.rememberPrivateAccessToken(secret), true);
  await api.loadCases();
  assert.doesNotMatch(elements.typeFilters.innerHTML, /<img/i);
  assert.match(elements.typeFilters.innerHTML, /&lt;img/);
  assert.equal(globalThis.compromised, false);
  delete globalThis.compromised;
}

async function testAuthFailureClearsAndRevealsWithoutEcho(){
  const api = loadApp("?private=1");
  const {elements, body} = privateFailureDocument();
  const secret = "wrong-" + "z".repeat(32);
  elements.privateTokenInput.value = secret;
  elements.question.value = "private question";
  elements.mBody.innerHTML = "private case";
  assert.equal(api.rememberPrivateAccessToken(secret), true);

  let authError;
  try{
    await api.requireOk({
      ok:false,
      status:503,
      json:async()=>({error:"non_synthetic_database", detail:"backend detail"}),
    });
  }catch(error){ authError = error; }
  assert.equal(authError.name, "PrivateAuthError");
  assert.equal(String(authError).includes(secret), false);
  assert.equal(elements.privateGate.classList.contains("hidden"), false);
  assert.equal(body.classList.contains("private-locked"), true);
  assert.equal(elements.privateTokenInput.value, "");
  assert.equal(elements.privateAccessStatus.textContent.includes(secret), false);
  assert.equal(elements.answerBody.innerHTML, "");
  assert.equal(elements.sources.innerHTML, "");
  assert.equal(elements.question.value, "");
  assert.equal(elements.mBody.innerHTML, "");

  let lastOptions;
  global.fetch = async (_url, options)=>{ lastOptions = options; return {ok:true}; };
  await api.apiFetch("/api/kb/meta");
  assert.equal(new Headers(lastOptions.headers).has("X-KB-Private-Token"), false);
}

async function testUnrelated503RemainsOrdinaryError(){
  const api = loadApp("?private=1");
  const {elements} = privateFailureDocument();
  const secret = "test-" + "q".repeat(32);
  assert.equal(api.rememberPrivateAccessToken(secret), true);
  await assert.rejects(
    ()=>api.requireOk({
      ok:false,
      status:503,
      json:async()=>({error:"retrieval_unavailable", detail:"FTS unavailable"}),
    }),
    /FTS unavailable/
  );
  assert.equal(elements.privateGate.classList.contains("hidden"), true);
  let lastOptions;
  global.fetch = async (_url, options)=>{ lastOptions = options; return {ok:true}; };
  await api.apiFetch("/api/kb/meta");
  assert.equal(new Headers(lastOptions.headers).get("X-KB-Private-Token"), secret);
}

function testStaticSecretHandlingContract(){
  const source = fs.readFileSync(appPath, "utf8");
  const html = fs.readFileSync(indexPath, "utf8");
  const submitStart = source.indexOf('form.addEventListener("submit"');
  const localCandidateClear = source.indexOf('candidate = "";', submitStart);
  const metadataAwait = source.indexOf("await loadMeta()", submitStart);
  assert.equal((source.match(/\bfetch\s*\(/g) || []).length, 1);
  assert.equal((source.match(/apiFetch\s*\(\s*["`]\/api\//g) || []).length, 5);
  assert.doesNotMatch(source, /localStorage|sessionStorage|document\.cookie|indexedDB|\bprompt\s*\(/);
  assert.match(source, /if\(setupPrivateAccessGate\(\)\) return;\s*loadMeta\(\)/);
  assert.match(source, /const absoluteTarget = target\.href;/);
  assert.match(source, /fetch\(absoluteTarget, fetchOptions\)/);
  assert.ok(submitStart >= 0 && localCandidateClear > submitStart);
  assert.ok(metadataAwait > localCandidateClear, "token candidate must be cleared before async work");
  assert.match(html, /id="privateGate" class="private-gate hidden"/);
  assert.match(html, /id="privateTokenInput"\s+type="password"/s);
  assert.doesNotMatch(html.match(/<input[\s\S]*?id="privateTokenInput"[\s\S]*?>/)[0], /\sname=/);
  assert.doesNotMatch(html.match(/<form id="privateAccessForm"[\s\S]*?>/)[0], /\saction=/);
}

function testShortTokenIsRejectedBeforeFetch(){
  const api = loadApp("?private=1");
  let calls = 0;
  global.fetch = async ()=>{ calls += 1; return {ok:true}; };
  assert.equal(api.rememberPrivateAccessToken("too-short"), false);
  assert.equal(calls, 0);
}

(async ()=>{
  await testPrivateHeaderContract();
  await testPagehideClearsPrivateSnapshotAndRestoresLockedGate();
  await testPagehideInvalidatesDelayedPrivateLoadersAndAuthorization();
  await testPersistedPageshowAloneClearsPrivateSnapshotAndCache();
  await testPersistedPageshowInvalidatesDelayedPrivateAuthorization();
  await testDefaultModeCannotAttachCapability();
  await testPrivateCapabilityRequiresLiteralLoopbackOrigin();
  await testPrivateAuthorityIsRecheckedImmediatelyBeforeFetch();
  await testPrivateTypeFilterEscapesStoredSourceType();
  await testAuthFailureClearsAndRevealsWithoutEcho();
  await testUnrelated503RemainsOrdinaryError();
  testShortTokenIsRejectedBeforeFetch();
  testStaticSecretHandlingContract();
  console.log("private browser contract passed");
})().catch((error)=>{
  console.error(error);
  process.exitCode = 1;
});
