import acUi from '/ac-ui/ac-ui.js';

const $ = id => document.getElementById(id);
// The one way the page reports a result: a tap closes it, an error closes by itself after 10 s (a long message later) unless hovered or focused,
// the same message again is counted instead of stacked, and at most two show at once.
const TOAST_MS = {danger: 10000, warn: 8000, ok: 5000};
const READ_MS = 70;  // for each character: a longer message stays until it can be read
const MAX_TOASTS = 2;
function notify(message, tone = 'ok'){
  const text = String(message);
  const same = [...document.querySelectorAll('.ac-toasts > .alert')].find(node => node.dataset.text === text);
  same?.remove();
  const count = same ? +same.dataset.count + 1 : 1;
  const node = acUi.toast(count > 1 ? `${text} (×${count})` : text, {tone, timeout: 0});
  Object.assign(node.dataset, {text, count});
  let timer;
  const start = () => { clearTimeout(timer); timer = setTimeout(() => node.remove(), Math.max(TOAST_MS[tone] ?? 6000, text.length * READ_MS)) };
  const stop = () => clearTimeout(timer);
  node.addEventListener('click', event => { if(!event.target.closest('[data-ui-undo]')) node.remove() });
  for(const [event, fn] of [['mouseenter', stop], ['focusin', stop], ['mouseleave', start], ['focusout', start]]) node.addEventListener(event, fn);
  start();
  const shown = [...node.parentElement.children];
  shown.slice(0, -MAX_TOASTS).forEach(old => old.remove());
  return node;
}
const fail = e => notify(e.message, 'danger');
// A refusal of what the athlete typed shows under that field instead of as a toast.
async function refusedUnder(form, field, fn){
  acUi.clearErrors(form);
  try{ await fn() }catch(e){
    if(e.status !== 400 && e.status !== 422) throw e;
    acUi.showErrors(form, {[field]: [e.message]});
  }
}
document.querySelectorAll('main form').forEach(form => form.addEventListener('submit', event => event.preventDefault()));
const TEMPLATES = '/ac-ui/ac-ui-templates.html';
const templatesLoaded = fetch(TEMPLATES)
  .then(r => r.ok ? r.text() : Promise.reject(new Error(`${r.status} ${r.statusText}`)))
  .then(html => { document.body.append(...new DOMParser().parseFromString(html, 'text/html').querySelectorAll('template')); return true })
  .catch(e => { fail(new Error(`The page could not load its layouts (${TEMPLATES}: ${e.message}). Reload the page to try again.`)); return false });
const load = render => templatesLoaded.then(loaded => loaded && render()).catch(fail);

// A read without an answer is given up, so that nothing waits for it for good; the server itself gives intervals.icu 30 seconds.
const READ_LIMIT = 45000;
async function request(path, opts={}){
  const read = !opts.method;
  if(read) opts = {...opts, signal: AbortSignal.timeout(READ_LIMIT)};
  if(opts.body && !(opts.body instanceof FormData)){opts.headers={'Content-Type':'application/json'};opts.body=JSON.stringify(opts.body)}
  const noAnswer = e => { throw e.name === 'TimeoutError' ? new Error('No answer from the server. Try again in a moment.') : e };
  const r = await fetch('/api'+path, opts).catch(noAnswer);
  const data = await r.json().catch(e => read && r.ok ? noAnswer(e) : {});
  if(!r.ok) throw Object.assign(new Error(typeof data.detail === 'string' ? data.detail : data.detail?.[0]?.msg || r.statusText), {status: r.status});
  return data;
}
// What the page shows comes from these reads: `seen` keeps the last answer to each as text, `ahead` an answer that is already here.
const seen = {}, ahead = {};
async function api(path, opts={}){
  if(opts.method) return request(path, opts);
  delete seen[path];  // a read that fails leaves nothing to compare with
  const data = ahead[path] || await request(path, opts);
  delete ahead[path];
  seen[path] = JSON.stringify(data);
  return data;
}
// A button whose idle words change while it works (Check again) keeps them in data-idle.
async function busy(btn, fn, label = 'Working…'){
  const old=btn.textContent; btn.disabled=true; btn.setAttribute('aria-busy','true'); btn.textContent=label;
  try{ await fn() }catch(e){ fail(e) } finally{ btn.disabled=false; btn.removeAttribute('aria-busy'); btn.textContent=btn.dataset.idle || old; refreshEnabled() }
}
function idleLabel(btn, label){
  btn.dataset.idle = label;
  if(!btn.hasAttribute('aria-busy')) btn.textContent = label;
}
const bind = (btn, fn) => btn.addEventListener('click', () => busy(btn, fn));
const on = (id, fn) => bind($(id), fn);
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const first = fragment => fragment.firstElementChild;
function empty(title, text = '', action = null){
  const state = acUi.fill('ac_empty_state', {title, text, action_label: action?.label, action_href: action && hashOf(action.tab, action.section)});
  if(!action) state.querySelector('[data-ui-href="action_href"]').remove();
  else if(action.step) stepLink(state.querySelector('[data-ui-href="action_href"]'), action.step);
  if(!text) state.querySelector('[data-ui-field="text"]').remove();
  return state;
}
function notice(text){
  const box = acUi.fill('ac_notice');
  box.querySelector('[data-ui-slot="content"]').replaceChildren(text);
  return box;
}
const TONE = {approved: 'ok', pending: 'warn', rejected: 'danger', error: 'danger', go: 'ok', soften: 'warn', swap: 'warn', rest: 'info'};
const VERDICT = {go: 'As planned', soften: 'Easier today', swap: 'Different workout', rest: 'Rest day'};
const badge = (word, label = VERDICT[word] ?? word) => acUi.fill(Object.hasOwn(TONE, word) ? `badge_${TONE[word]}` : 'ac_badge', {word: label});
function objectCard({title, subtitle, badges = [], content = []}){
  const card = first(acUi.fill('ac_object_card', {title, subtitle}));
  if(badges.length){
    const box = document.createElement('div');
    box.className = 'ac-badges';
    box.append(...badges);
    card.querySelector('.ac-card-head').append(box);
  }
  card.querySelector('.ac-next').replaceWith(...content);
  return card;
}
function mutedText(value){
  const text = first(acUi.fill('ac_text', {value}));
  text.classList.add('ac-muted');
  return text;
}
function lines(items){
  const list = first(acUi.fill('lines'));
  list.append(...items.map(text => acUi.fill('line', {text})));
  return list;
}

// ---------- words, dates and times: one home for how the app says them ----------
const SPORT = {WeightTraining: 'Strength', Workout: 'Cross-training', TrailRun: 'Trail run', VirtualRun: 'Treadmill run'};
const sport = name => SPORT[name] || name;
// The zone words and the athlete's own bpm for them come from the server (coach.ZONE_WORDS, coach.zone_ranges).
const zoneWord = step => zoneWords[step.zone]?.word || `zone ${step.zone}`;
const effort = step => zoneWords[step.zone]?.bpm ? `${zoneWord(step)} (${zoneWords[step.zone].bpm})` : zoneWord(step);
const NO_EFFORT = new Set(['WeightTraining', 'Yoga']);  // a heart-rate zone says nothing about a strength or yoga session
const stepText = (step, sportName) => [step.label && step.label.toLowerCase() !== zoneWord(step) ? step.label : '',
  step.minutes ? `${step.minutes} min` : `${step.km} km`, NO_EFFORT.has(sportName) ? '' : effort(step)].filter(Boolean).join(' ');
const steps = w => w.blocks.map(b => { const each = b.steps.map(step => stepText(step, w.sport)).join(', '); return b.repeat > 1 ? `${b.repeat} × (${each})` : each }).join(' → ');
const distance = w => w.est_km ? `~${w.est_km} km` : '';
let zone, today, runSports = [], zoneWords = {};  // the athlete's time zone, today's date there, the sports that count as running and the zone words, as the server says
const plusDays = (iso, n) => { const d = new Date(`${iso}T12:00:00Z`); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10) };
// The one place dates are written out. A calendar date is read at noon UTC so no time zone moves it to another day;
// a moment (a stored timestamp) is shown in the athlete's time zone.
const DAY = {weekday: 'short', day: 'numeric', month: 'short'};
const inZone = (moment, opts, timeZone = zone) => new Date(moment).toLocaleString('en-GB', {timeZone, ...opts});
const day = (iso, opts = DAY) => isNaN(new Date(`${iso}T12:00:00Z`)) ? iso : inZone(`${iso}T12:00:00Z`, opts, 'UTC');
const weekday = iso => day(iso, {weekday: 'short'});
function when(iso){
  const date = moment => inZone(moment, {year: 'numeric', month: '2-digit', day: '2-digit'});
  const time = inZone(iso, {hour: '2-digit', minute: '2-digit'});
  const on = date(iso);
  return on === date(Date.now()) ? `today ${time}` : on === date(Date.now() - 864e5) ? `yesterday ${time}`
    : `${inZone(iso, DAY)} ${time}`;
}

// ---------- what is set up: the server's setup_status decides which actions can run ----------
let setup = {}, nextStep = null, optionalSteps = [];
function refreshEnabled(){
  document.querySelectorAll('button[data-needs]').forEach(btn => {
    if(!btn.hasAttribute('aria-busy')) btn.disabled = !setup[btn.dataset.needs] || (btn.id === 'btn-ask' && !$('f-question').value.trim());
  });
  document.querySelectorAll('p[data-needs]').forEach(hint => { hint.hidden = !!setup[hint.dataset.needs] });
}
function knowSetup(d){
  showing ??= d.mark;
  basics = JSON.stringify([d.setup, d.optional_steps, d.next_step, d.timezone, d.date, d.run_sports, d.zones]);
  setup = d.setup; optionalSteps = d.optional_steps; nextStep = d.next_step; zone = d.timezone; today = d.date; runSports = d.run_sports; zoneWords = d.zones;
  refreshEnabled();
  return load(connectionHelp);
}
const refreshSetup = () => api('/setup').then(knowSetup);

// The coach takes minutes, longer than a connection stays open: a run starts as a job. The page looks after it when the live
// stream says that something changed, and every few seconds in case there is no stream.
const LEAVE = 'This takes 1–3 minutes. You can leave this page';
const WAIT = {
  weekly: `Your coach is writing the plan. ${LEAVE}; it will be on Plan when you come back.`,
  daily: `Your coach is checking today. ${LEAVE}; the answer will be on Today when you come back.`,
  ask: `Your coach is writing an answer. ${LEAVE}; it will be under Ask the coach when you come back.`,
  library: 'Your coach is reading what you added. This can take a minute or two. Stay on this page until the facts are kept.',
};
const JOB_BUTTON = {weekly: 'btn-weekly', daily: 'btn-daily', ask: 'btn-ask'};
const JOB_AREA = {weekly: 'proposals-out'};
const PLAN_READY = 'The new plan is ready.';
const JOB_DONE = {
  weekly: () => { notify(PLAN_READY); return Promise.all([load(renderPlan), refreshSetup()]) },
  daily: () => load(renderToday),
  // The box may hold the next question by now.
  ask: job => { if(`ask:${$('f-question').value.trim()}` === job.key) $('f-question').value = ''; refreshEnabled(); return renderAsked() },
};
// A dropped connection (phone asleep, proxy hiccup) is retried; only a lost job (404) or a failed run ends the wait.
async function poll(job){
  while(job.status === 'running'){
    await Promise.race([sleep(2500), nextNews]);
    try{ job = await api(`/jobs/${job.id}`) }catch(e){ if(e.status && e.status < 500) throw e }
  }
  if(job.status === 'error') throw new Error(job.error);
  return job.result;
}
// A run started here shows its result at once. One from another device or the schedule shows its result like every other
// change (refresh), so that nothing typed here is lost.
const following = {}, startedHere = {};
function follow(job, here = true){
  const area = JOB_AREA[job.kind] && $(JOB_AREA[job.kind]), wait = $(`wait-${job.kind}`);
  if(here){ startedHere[job.kind] = job; if(area) area.inert = true }
  return following[job.kind] ??= busy($(JOB_BUTTON[job.kind]), async () => {
    Object.assign(wait, {textContent: WAIT[job.kind], hidden: false});
    try{
      await poll(job);
      if(startedHere[job.kind]) await JOB_DONE[job.kind](startedHere[job.kind]);
      else{ if(job.kind === 'weekly') notify(PLAN_READY); refresh() }
    }catch(e){ if(!startedHere[job.kind]) refresh(); else if(shown === 'today') load(renderToday); throw e }  // the failure notice the run left
    finally{ if(area) area.inert = false; wait.hidden = true; delete following[job.kind]; delete startedHere[job.kind] }
  });
}
const coachRun = (path, body) => async () => follow(await api(path, {method: 'POST', ...(body && {body: body()})}));

// The open tab lives in the address (#plan), so a reload, Back and a link can reach it.
const RENDER = {today: renderToday, plan: renderPlan, watch: renderWatch, library: renderLibrary, settings: renderSettings};
// The page places itself on every tab change; the browser's own restore on Back would move a tab the athlete chose to stay on.
history.scrollRestoration = 'manual';
const addressParts = () => location.hash.slice(1).split('/');
const tabInAddress = () => Object.hasOwn(RENDER, addressParts()[0]) ? addressParts()[0] : 'today';
// "#settings/s-connections" opens Settings at that section, just under the header.
const sectionInAddress = () => addressParts()[1];
const placeOnPage = section => section && $(section) ? $(section).scrollIntoView() : scrollTo(0, 0);
let shown;
async function show(tab){
  const section = sectionInAddress();
  if(tab === shown){
    if(section) placeOnPage(section);
    return;
  }
  const leaving = shown, place = scrollY;
  shown = tab;
  $(tab).previousElementSibling.checked = true;
  if(leaving === 'settings' && unsaved && !await leaveSettings()){
    shown = 'settings';
    $('settings').previousElementSibling.checked = true;
    history.pushState(null, '', '#settings');
    scrollTo(0, place);  // the athlete stays, where they were
    return;
  }
  scrollTo(0, 0);
  await Promise.all([draw(tab), tab === 'today' || refreshSetup().catch(fail)]);
  refreshIfBehind();
  if(shown === tab && section) placeOnPage(section);  // not after the athlete moved on during a slow load
}
// pushState, not location.hash: setting the hash would jump to the panel with that id.
document.querySelectorAll('input[name="tab"]').forEach(radio => radio.addEventListener('change', () => {
  history.pushState(null, '', `#${radio.nextElementSibling.id}`);
  show(radio.nextElementSibling.id);
}));
for(const event of ['hashchange', 'popstate']) addEventListener(event, () => show(tabInAddress()));

// ---------- live: an open page shows what changed elsewhere, without a reload ----------
// The server only says that something changed (app/live.py). The open tab then reads again what it shows, and is drawn again
// only when an answer is different, and never over something the athlete is doing.
const READS = {
  today: ['/dashboard', '/coach/ask'],
  plan: ['/proposals?kind=weekly'],
  watch: ['/watch'],
  library: ['/docs'],
  settings: ['/settings', '/timezones'],
};
let told, showing;  // the server's mark after the last change, and the mark of what the page shows
let basics, drawnFrom;  // what every tab also draws from (/setup), as text: now, and when the open tab was drawn; empty when drawing failed
let drawing, drawings = 0;
function draw(tab){
  const nth = ++drawings;
  drawnFrom = undefined;
  return drawing = templatesLoaded.then(loaded => loaded && RENDER[tab]()).then(() => { if(nth === drawings) drawnFrom = basics }).catch(fail);
}
let nextNews, tellNews;
const awaitNews = () => { nextNews = new Promise(resolve => { tellNews = resolve }) };
awaitNews();

const TEXT_FIELD = 'textarea, select, input:not([type="radio"], [type="checkbox"], [type="button"])';
const typingIn = id => $(id).contains(document.activeElement) && document.activeElement.matches(TEXT_FIELD);
const EDITED = {
  plan: () => [...$('proposals-out').querySelectorAll('textarea, [type="text"]')].some(field => field.value && !field.closest('[hidden]'))
    || !!$('proposals-out').querySelector('.day-row [type="checkbox"]:not(:checked)'),
  settings: () => unsaved,
};
const edited = () => !!EDITED[shown]?.();
// A coach run takes minutes and changes nothing on the page until it ends, so its button does not hold the page back.
const working = () => !!document.querySelector('dialog[open]') || $('proposals-out').inert && shown === 'plan'
  || !!$(shown).querySelector('[aria-busy="true"]:not(#btn-weekly, #btn-daily, #btn-ask)');
const occupied = () => edited() || working() || typingIn('proposals-out') || typingIn('settings-fields');

// Draws the open tab again and leaves the athlete where they were: the place on the page, the button in focus, open groups.
async function drawAgain(){
  const panel = $(shown), groups = [...panel.querySelectorAll('details[id]')].map(group => [group.id, group.open]);
  const field = panel.contains(document.activeElement) ? document.activeElement : null, top = field?.getBoundingClientRect().top, place = scrollY;
  const alike = () => [...panel.querySelectorAll(field.tagName)].filter(other => other.textContent === field.textContent);
  const nth = field && alike().indexOf(field);
  await draw(shown);
  for(const [id, open] of groups) if($(id)) $(id).open = open;
  if(field && !field.isConnected) alike()[nth]?.focus({preventScroll: true});
  scrollTo(0, field?.isConnected ? scrollY + field.getBoundingClientRect().top - top : place);
}
// 'done', or 'news' and 'later' when something has to wait: news of this tab itself, or only of what it also draws from.
async function catchUp(){
  await drawing;
  const tab = shown, answers = await Promise.all(READS[tab].map(async path => [path, await request(path)]));
  await refreshSetup();
  if(tab !== shown) return catchUp();
  const news = answers.some(([path, data]) => JSON.stringify(data) !== seen[path]);
  if(!news && drawnFrom === basics) return 'done';
  if(occupied()) return news ? 'news' : 'later';
  Object.assign(ahead, Object.fromEntries(answers));
  await drawAgain();
  return 'done';
}
const RETRY_FIRST = 2000, RETRY_LAST = 60000;
let refreshing = false, again, againIn = RETRY_FIRST;
async function refresh(){
  clearTimeout(again);
  if(refreshing || !shown) return;
  refreshing = true;
  try{
    for(let mark = told, said = false, state; (state = await catchUp()) !== 'done' || mark !== told; mark = told){
      if(state === 'done') continue;
      do{
        if(state === 'news' && !said && edited() && !working()){
          said = true;
          notify("There is something new here. It shows once you've sent or undone your changes.", 'warn');
        }
        await sleep(1000);
      }while(occupied() && !(state === 'later' && mark !== told));  // the next change may be news
    }
    showing = told;
    againIn = RETRY_FIRST;
  }catch{  // no answer just now
    if(!document.hidden) again = setTimeout(refresh, againIn);
    againIn = Math.min(againIn * 2, RETRY_LAST);
  }finally{ refreshing = false }
}
const refreshIfBehind = async () => { await drawing; if(told && told !== showing || drawnFrom !== basics || !basics) return refresh() };

// The server gives a sign of life every 15 seconds; without one the connection is dead, whatever the browser thinks.
const QUIET = 40000, REFUSED_FIRST = 5000, REFUSED_LAST = 300000;
let live, quiet, reconnect, refusedFor = REFUSED_FIRST, awaySince = 0;
function disconnect(){
  live?.close();
  live = null;
  clearTimeout(quiet);
  clearTimeout(reconnect);
}
function connect(){
  disconnect();
  const alive = () => { clearTimeout(quiet); quiet = setTimeout(connect, QUIET) };
  live = new EventSource('/api/events');
  live.addEventListener('beat', alive);
  live.onmessage = ({data}) => {
    const {mark, jobs} = JSON.parse(data), wasAway = awaySince && Date.now() - awaySince > 60000;
    alive();
    refusedFor = REFUSED_FIRST;
    awaySince = 0;
    told = mark;
    jobs.forEach(job => follow(job, false));
    tellNews(); awaitNews();
    // After a while away the tab reads again in any case: the watch calendar also changes outside this app.
    if(wasAway) refresh(); else refreshIfBehind();
  };
  // A dropped connection comes back by itself; after a refusal the browser gives up, so it is asked again, ever less often.
  live.onerror = () => {
    if(live?.readyState !== EventSource.CLOSED) return;
    disconnect();
    reconnect = setTimeout(connect, refusedFor);
    refusedFor = Math.min(refusedFor * 3, REFUSED_LAST);
  };
  alive();
}
// No open connection for a page nobody sees; coming back connects again.
document.addEventListener('visibilitychange', () => {
  if(!document.hidden) return connect();
  disconnect();
  clearTimeout(again);
  awaySince ||= Date.now();
});
addEventListener('online', () => { if(!document.hidden) connect() });

// ---------- Today ----------
// The words for each get-started step; which steps exist, their order and the next one come from the server.
// [text, button, tab, the section of that tab to open]
const SETUP = {
  watch: ['Connect your watch (intervals.icu)', 'Open Settings', 'settings', 's-connections'],
  ai: ["Connect the coach's AI", 'Open Settings', 'settings', 's-connections'],
  runs: ['Fetch your recent runs', 'Fetch now', 'today'],
  plan: ["Get your first week's plan", 'Open Plan', 'plan'],
  races: ['Add your races', 'Open Settings', 'settings', 's-goals'],
  library: ['Add your training plan or lab test', 'Open Library', 'library'],
};
// The address of a tab, or of one section of it ("#settings/s-connections").
const hashOf = (tab, section) => `#${tab}${section ? '/' + section : ''}`;
const requiredLeft = () => Object.keys(SETUP).some(key => !optionalSteps.includes(key) && !setup[key]);
const span = covers => covers ? `${day(covers[0])} – ${day(covers[1])}` : 'the next 7 days';
// The action the next step leads to, for every button that would otherwise point somewhere fixed.
function nextAction(fallback){
  if(nextStep?.step === 'review') return {label: 'Review the plan', tab: 'plan'};
  if(nextStep) return {label: SETUP[nextStep.step][0], tab: SETUP[nextStep.step][2], section: SETUP[nextStep.step][3], step: nextStep.step};
  return fallback;
}
// Sections with nothing to show before the first runs or plan; races and the library are optional, so they do not count.
const nothingYet = () => !setup.runs && !setup.plan;
// A step whose action is on the open tab presses that button instead of linking to the tab it is already on.
const STEP_BUTTON = {runs: 'btn-sync', plan: 'btn-weekly'};
function stepLink(link, key){
  link.addEventListener('click', event => {
    if(!STEP_BUTTON[key] || SETUP[key][2] !== shown) return;
    event.preventDefault();
    $(STEP_BUTTON[key]).click();
  });
  return link;
}
function setupStep(key){
  const [name, action, tab, section] = SETUP[key], done = setup[key];
  const text = optionalSteps.includes(key) ? `${name} (optional)` : name;
  const step = first(acUi.fill('setup_step', {glyph: done ? '✓' : '○', text, action, href: hashOf(tab, section)}));
  const link = step.querySelector('a');
  if(done) link.remove();
  else if(key === 'runs' && !setup.watch) link.replaceWith(mutedText('Connect your watch first.'));
  else if(key === 'plan' && !setup.ai) link.replaceWith(mutedText("Connect the coach's AI first."));
  else stepLink(link, key).classList.toggle('btn-primary', nextStep?.step === key);
  return step;
}
function nextStepNotice(){
  if(nextStep?.step !== 'review') return [];
  return [first(acUi.fill('next_step', {text: `Your plan for ${span(nextStep.covers)} is waiting for your OK.`, action: 'Review the plan', href: '#plan'}))];
}
const workoutLine = w => [sport(w.sport), w.start, distance(w)].filter(Boolean).join(' · ');
const workoutText = w => mutedText([steps(w), w.notes].filter(Boolean).join('\n'));
const workoutCard = w => objectCard({title: w.name, subtitle: workoutLine(w), content: [workoutText(w)]});
// The coach's check of today, with its replacement and the two choices when it suggests a change or rest.
function checkPart(p, planned){
  const part = [first(acUi.fill('ac_text', {value: `Coach (${when(p.created)}): ${p.message}`})), ...(p.rationale ? [mutedText(p.rationale)] : [])];
  if(p.status === 'pending' && (p.payload.workouts.length || p.payload.verdict === 'rest')){
    const actions = first(acUi.fill('day_actions', {keep: planned.length ? 'Keep my planned workout' : 'No thanks'}));
    bind(actions.querySelector('[data-action="use"]'), () => approve(p, []));
    bind(actions.querySelector('[data-action="keep"]'), async()=>{ await api(`/proposals/${p.id}/reject`, {method: 'POST'}); await load(renderToday) });
    part.push(...p.payload.workouts.map(workoutCard), actions);
  }
  return part;
}
function todayCard(d){
  const check = d.latest_daily, planned = d.today, rest = d.week.find(x => x.date === d.date)?.covered;
  if(!check && !planned.length) return rest ? empty('Rest day', 'Your plan has no workout today.')
    : empty('No plan for today yet', '', nextAction({label: "Get this week's plan", tab: 'plan'}));
  return objectCard({title: planned.map(w => w.name).join(' + ') || (rest ? 'Rest day' : 'Nothing planned today'),
    subtitle: planned.map(workoutLine).join('; '), badges: check?.verdict ? [badge(check.verdict)] : [],
    content: [...planned.map(workoutText), ...(check ? checkPart(check, planned) : [])]});
}
const tenths = km => Math.round(km * 10) / 10;
const plannedRunKm = workouts => tenths(workouts.filter(w => runSports.includes(w.sport)).reduce((total, w) => total + (w.est_km || 0), 0));
// "Rest" only where an approved plan covers the day; elsewhere there is simply no plan yet.
function weekBlock(week){
  const planned = plannedRunKm(week.flatMap(x => x.workouts));
  const done = tenths(week.reduce((total, x) => total + x.km, 0));
  $('week-total').textContent = planned ? `${done} of ${planned} km of running done this week` : `${done} km run this week`;
  const plan = x => x.workouts.map(w => w.name).join(', ') || (x.covered ? 'Rest' : x.done.length ? 'nothing planned' : 'No plan yet');
  const did = x => x.done.length ? ` · done: ${x.done.join(', ')} ✓` : '';
  return lines(week.map(x => `${day(x.date)} · ${plan(x)}${did(x)}`));
}
const toGo = days => days < 0 ? 'done' : days === 0 ? 'today' : days > 21 ? `${Math.round(days / 7)} weeks to go` : `${days} day${days === 1 ? '' : 's'} to go`;
const later = days => days === 0 ? 'same day' : days % 7 === 0 ? `${days / 7} week${days === 7 ? '' : 's'} later` : `${days} days later`;
function racesBlock(races){
  if(!races.length) return empty('No race dates yet', '', requiredLeft() ? null : {label: 'Add your race dates', tab: 'settings', section: 's-goals'});
  return lines(races.map((r, n) => [r.name, day(r.date), n ? later(r.days - races[0].days) : toGo(r.days), r.goal && `goal ${r.goal}`].filter(Boolean).join(' · ')));
}
const missing = () => setup.watch ? 'no data yet' : 'connect your watch';
const bodyStat = b => first(acUi.fill('body_stat', {label: b.label, value: b.value ?? '–', note: b.value == null ? missing() : b.note}));
const activityLine = a => [day(a.date), a.name || sport(a.kind), a.km, a.time, a.hr && `HR ${a.hr}`].filter(Boolean).join(' · ');
let allActivities = false;
function activityList(acts){
  const list = lines(acts.map(activityLine)), hidden = allActivities ? [] : [...list.children].slice(5);
  if(!hidden.length) return list;
  hidden.forEach(item => { item.hidden = true });
  const more = first(acUi.fill('ac_button', {label: `Show ${hidden.length} more`}));
  more.classList.add('mt-2');
  more.addEventListener('click', () => { allActivities = true; hidden.forEach(item => { item.hidden = false }); more.remove() });
  const box = document.createElement('div');
  box.append(list, more);
  return box;
}
function aboutOptions(acts){
  return acts.length ? acts.map(a => new Option(`${day(a.date)} · ${a.name || sport(a.kind)}${a.km ? ' ' + a.km : ''}`, a.date)) : [new Option('Today', '')];
}
async function renderAsked(){
  const asked = await api('/coach/ask');
  $('asked-out').replaceChildren(...asked.map(a => objectCard({title: a.question, subtitle: when(a.created), content: [first(acUi.fill('ac_text', {value: a.answer}))]})));
}
async function renderToday(){
  const d = await api('/dashboard');
  knowSetup(d);
  $('errors-out').replaceChildren(...(d.error ? [errorNotice(d.error)] : []));
  $('next-step-out').replaceChildren(...nextStepNotice());
  $('get-started').hidden = !requiredLeft();
  $('setup-out').replaceChildren(...Object.keys(d.setup).filter(key => Object.hasOwn(SETUP, key)).map(setupStep));
  document.querySelectorAll('[data-after-setup]').forEach(section => { section.hidden = nothingYet() });
  $('today-out').replaceChildren(todayCard(d));
  idleLabel($('btn-daily'), d.latest_daily ? 'Check again' : 'Ask the coach to check today');
  $('week-out').replaceChildren(weekBlock(d.week));
  $('races-out').replaceChildren(racesBlock(d.races));
  $('body-out').replaceChildren(...d.body.map(bodyStat),
    bodyStat({label: 'Running per week (last 4 weeks)', value: d.avg_weekly_km === null ? null : `${d.avg_weekly_km} km`, note: ''}));
  const about = $('f-about'), chosen = (about.selectedIndex > 0 || $('f-note').value || $('f-rpe').querySelector('input:checked')) && about.value;
  about.replaceChildren(...aboutOptions(d.activities));
  if(chosen && [...about.options].some(option => option.value === chosen)) about.value = chosen;
  $('feedback-out').replaceChildren(...(d.feedback.length ? [lines(d.feedback.map(f => [day(f.date), f.rpe && `effort ${f.rpe}/10`, f.note].filter(Boolean).join(' · ')))] : []));
  $('calendar').hidden = !setup.calendar;
  $('calendar-out').replaceChildren(d.calendar.length ? lines(d.calendar) : empty('Nothing in the next days.'));
  $('activities-out').replaceChildren(d.activities.length ? activityList(d.activities)
    : empty('No runs fetched yet'));
  $('last-sync').textContent = `${d.last_sync ? `Last fetched ${when(d.last_sync)}` : 'Not fetched yet'} · fetched automatically every morning at ${d.daily_time}`;
  await renderAsked();
}
on('btn-sync', async()=>{
  const r = await api('/sync', {method: 'POST'});
  notify(r.activities === undefined ? 'Fetched.' : `Fetched ${count(r.activities, 'activity', 'activities')}.`);
  await load(renderToday);
});
on('btn-daily', coachRun('/coach/daily'));
on('btn-feedback', () => refusedUnder($('feedback-form'), 'note', async()=>{
  const chosen = $('f-rpe').querySelector('input:checked');
  await api('/feedback', {method: 'POST', body: {date: $('f-about').value || null, rpe: chosen ? +chosen.value : null, note: $('f-note').value}});
  notify('Saved');
  if(chosen) chosen.checked = false;
  $('f-note').value = '';
  $('f-about').selectedIndex = 0;
  await load(renderToday);
}));
on('btn-ask', coachRun('/coach/ask', () => ({question: $('f-question').value})));
$('f-question').addEventListener('input', refreshEnabled);
// What a failure notice offers to do again: press the button that runs it, or open the tab that has that button.
// When that button needs a connection that is missing, the notice offers Settings instead of a button that cannot run.
const RETRY = {fetch: ['Fetch now', 'btn-sync'], daily: ['Check again', 'btn-daily'], weekly: ['Open Plan', 'btn-weekly', 'plan']};
function errorNotice(e){
  const box = first(acUi.fill('error_notice', {text: `${when(e.created)}: ${e.summary}`}));
  if(RETRY[e.retry]){
    const [label, button, tab] = RETRY[e.retry], retry = box.querySelector('[data-action="retry"]');
    const ready = !!setup[$(button).dataset.needs];
    retry.textContent = ready ? label : 'Open Settings';
    retry.hidden = false;
    retry.addEventListener('click', () => !ready ? (location.hash = hashOf('settings', 's-connections'))
      : tab ? (location.hash = `#${tab}`) : $(button).click());
  }
  bind(box.querySelector('[data-action="dismiss"]'), async()=>{ await api(`/proposals/${e.id}/dismiss`, {method: 'POST'}); box.remove() });
  return box;
}

// ---------- Plan ----------
const STATUS = {pending: 'Waiting for your OK', approved: 'Approved', rejected: 'Declined', superseded: 'Replaced'};
const SENT = '✓ Sent to intervals.icu, which passes it on to Garmin Connect. Sync your watch there. If a workout is missing on the watch, open Training & Planning → Workouts in the Garmin Connect app, choose it and tap Send to Device (it may be just a symbol).';
const recent = iso => Date.now() - Date.parse(iso) < 864e5;
// The days the server says the plan covers (the ones approving replaces), plus any workout outside them.
function planDays(p){
  const days = [];
  for(let d = p.covers?.[0]; p.covers && d <= p.covers[1]; d = plusDays(d, 1)) days.push(d);
  return [...new Set([...days, ...(p.payload.workouts || []).map(w => w.date)])].sort();
}
const together = text => text.replaceAll(' ', '\u00a0');  // a date is not split across lines
const planTitle = p => { const days = planDays(p); return days.length ? `Week of ${together(day(days[0]))} – ${together(day(days[days.length - 1]))}` : 'Weekly plan' };
const isHard = w => w.blocks.some(b => b.steps.some(step => step.zone >= 4));
function weekSummary(workouts, days){
  const km = Math.round(plannedRunKm(workouts));
  const rest = days.filter(d => !workouts.some(w => w.date === d)).map(weekday);
  const hard = workouts.filter(isHard).length;
  return [`${workouts.length} session${workouts.length === 1 ? '' : 's'}`, km && `${km} km running`, hard && `${hard} hard`, rest.length && `rest ${rest.join(', ')}`].filter(Boolean).join(' · ');
}
const workoutTitle = w => [day(w.date), w.start, w.name, distance(w)].filter(Boolean).join(' · ');
// One compact row per day, rest days included; a Keep toggle remembers the workout's position in the plan, which approving refers to.
function dayRows(p, pickable){
  const workouts = (p.payload.workouts || []).map((w, index) => ({...w, index}));
  const list = first(acUi.fill('day_rows'));
  list.append(...planDays(p).flatMap(d => {
    const on = workouts.filter(w => w.date === d);
    if(!on.length){
      const row = first(acUi.fill('day_row', {title: `${day(d)} · Rest`}));
      row.classList.add('is-rest');
      return [row];
    }
    return on.map(w => {
      const row = first(acUi.fill('day_row', {title: workoutTitle(w), steps: steps(w), notes: w.notes || ''}));
      if(pickable) keepToggle(row, w);
      return row;
    });
  }));
  return list;
}
function keepToggle(row, w){
  const toggle = first(acUi.fill('keep_toggle')), reason = first(acUi.fill('decline_reason')), box = toggle.querySelector('input');
  box.setAttribute('aria-label', `Keep ${w.name} on ${day(w.date)}`);
  Object.assign(row.dataset, {index: w.index, date: w.date});
  box.addEventListener('change', () => { reason.hidden = box.checked });
  row.querySelector('[data-slot="end"]').append(toggle);
  row.append(reason);
}
const declines = card => [...card.querySelectorAll('.day-row[data-index]')].filter(row => !row.querySelector('[type="checkbox"]').checked)
  .map(row => ({index: +row.dataset.index, reason: row.querySelector('[type="text"]').value}));
function textField(id, label){
  const field = first(acUi.fill('text_field', {label}));
  field.querySelector('label').htmlFor = field.querySelector('textarea').id = id;
  return field;
}
const typed = field => field.querySelector('textarea').value;
function reviseForm(p, questions){
  const answers = questions.map((question, n) => textField(`answer-${p.id}-${n}`, question));
  const change = textField(`change-${p.id}`, "Ask for a change (e.g. 'no long run tomorrow, move it to Sunday')");
  const actions = first(acUi.fill('ac_card_actions'));
  const label = questions.length ? 'Send my answers to the coach' : 'Ask for this change';
  const send = first(acUi.fill('ac_button', {label}));
  send.dataset.needs = 'ai';
  actions.append(send, first(acUi.fill('ai_hint')));
  bind(send, coachRun(`/proposals/${p.id}/revise`, () => ({answers: answers.map(typed), change: typed(change)})));
  return {parts: [...(questions.length ? [acUi.fill('asks_heading')] : []), ...answers, change, actions], answers, change, send, label};
}
function changesNotice(changes){
  const box = acUi.fill('ac_notice', {title: 'What changed:'});
  box.querySelector('[data-ui-slot="content"]').append(lines(changes));
  return box;
}
// Typed answers are kept when the plan is approved; a change request is only sent by asking for it, so Approve says so and asks.
function guardApprove(form, approveBtn){
  const note = mutedText('');
  note.hidden = true;
  approveBtn.closest('.card-actions').before(note);
  const update = () => {
    const changing = !!typed(form.change).trim(), answering = form.answers.some(field => typed(field).trim());
    form.send.classList.toggle('btn-primary', changing);
    approveBtn.classList.toggle('btn-primary', !changing);
    note.textContent = changing ? 'Your change request is not sent when you approve. Send it first, or clear it.'
      : answering ? "Your answers are kept for the coach's next plan when you approve." : '';
    note.hidden = !note.textContent;
  };
  for(const field of [...form.answers, form.change]) field.addEventListener('input', update);
}
async function approveWithAnswers(p, card, form){
  if(form && typed(form.change).trim() && !await acUi.confirmDialog({title: 'Approve without your change request?', confirm: 'Approve anyway',
    body: `Your change request is not sent when you approve. To send it, press “${form.label}” instead.`})) return;
  const answers = form?.answers.map(typed) ?? [];
  await approve(p, declines(card), answers.some(a => a.trim()) ? answers : []);
}
function proposalCard(p){
  const workouts = p.payload.workouts || [], questions = Array.isArray(p.payload.questions) ? p.payload.questions : [];
  const pending = p.status === 'pending', revisable = p.revisable;
  const card = first(acUi.fill('proposal', {title: planTitle(p), created: when(p.created), summary: p.summary, rationale: p.rationale,
    approve: workouts.length ? 'Approve & send to watch' : 'Approve'}));
  const slot = name => card.querySelector(`[data-slot="${name}"]`);
  slot('badges').append(badge(p.status, p.sent_to_watch ? 'Sent to watch' : STATUS[p.status] || p.status));
  slot('notes').append(...(workouts.length ? [mutedText(weekSummary(workouts, planDays(p)))] : []),
    ...(pending && p.payload.changes?.length ? [changesNotice(p.payload.changes)] : []),
    ...(pending ? (p.warnings||[]).map(text => acUi.fill('warning', {text})) : []), ...(pending && !revisable ? questions.map(notice) : []),
    ...(p.sent_to_watch && recent(p.payload.approved || p.created) ? [first(acUi.fill('ac_text', {value: SENT}))] : []));
  if(workouts.length) slot('workouts').append(...(pending ? [dayRows(p, true), mutedText('Untick a workout to leave it out. The coach sees it, and that day is still cleared on your watch.')]
    : [lines(workouts.map(workoutTitle))]));
  const form = revisable ? reviseForm(p, questions) : null;
  if(form) slot('revise').append(...form.parts);
  if(pending){
    const approveBtn = card.querySelector('[data-action="approve"]');
    if(form) guardApprove(form, approveBtn);
    bind(approveBtn, () => approveWithAnswers(p, card, form));
    bind(card.querySelector('[data-action="reject"]'), async()=>{
      if(!await acUi.confirmDialog({title: "Decline this week's plan?", confirm: 'Decline',
        body: `To change only part of it, untick workouts or ask for a change instead.${questions.length ? " Answers you typed are kept for the coach's next plan." : ''}`})) return;
      await api(`/proposals/${p.id}/reject`, {method: 'POST', body: {answers: form?.answers.map(typed) ?? []}});
      await load(renderPlan);
    });
  } else slot('actions').remove();
  card.querySelectorAll('[data-slot]').forEach(s => s.childElementCount || s.remove());
  return card;
}
async function renderPlan(){
  const ps = await api('/proposals?kind=weekly');
  const waiting = ps.filter(p => p.status === 'pending');
  // The newest approved plan that still has a day to come: one approved on the planning day starts tomorrow.
  const thisWeek = ps.find(p => p.status === 'approved' && planDays(p).some(d => d >= today));
  const earlier = ps.filter(p => p !== thisWeek && p.status !== 'pending');
  $('weekly-replaces').hidden = !thisWeek;
  const older = first(acUi.fill('plan_list'));
  older.append(...earlier.map(proposalCard));
  $('proposals-out').replaceChildren(...waiting.map(proposalCard),
    ...(thisWeek ? [group('this-week-plan', 'This week', proposalCard(thisWeek), true)] : []),
    ...(earlier.length ? [group('earlier-plans', `Earlier (${earlier.length})`, older, false)] : []),
    ...(ps.length ? [] : [empty('No plan yet', 'Your coach plans the next 7 days from your runs, your races and your library.',
      nextAction(null))]));
  refreshEnabled();
}
// Asked from the server at the click, so a plan that started waiting after the page was drawn is not replaced unasked.
on('btn-weekly', async()=>{
  const waiting = (await api('/setup')).next_step?.step === 'review';
  if(waiting && !await acUi.confirmDialog({title: 'Replace the plan waiting for your OK?', confirm: 'Get a new plan',
    body: 'The new plan takes its place. Answers you typed into the waiting plan are not kept.'})) return;
  await coachRun('/coach/weekly')();
});
const SENDS = 'This sends the workouts to intervals.icu, which passes them on to Garmin Connect for your watch, and to Google Calendar if it is connected.';
const ANSWERS_KEPT = "Your answers are kept for the coach's next plan.";
const count = (n, noun, many = `${noun}s`) => `${n} ${n === 1 ? noun : many}`;
const plural = n => count(n, 'workout');
// `remove` holds workouts of the athlete's own that they chose to take off a day the plan also writes to.
async function approve(p, declined, answers = []){
  const remove = new Set();
  const query = () => new URLSearchParams([...declined.map(d => ['skip', d.index]), ...[...remove].map(id => ['remove', id])]).toString();
  const ask = () => api(`/proposals/${p.id}/preview?${query()}`);
  const send = hash => api(`/proposals/${p.id}/approve`, {method: 'POST', body: {hash: hash || null, declined, remove: [...remove], answers}});
  const preview = await ask();
  const r = preview.connected && (preview.actions.length || preview.summary.skipped_past)
    ? await review({title: p.kind === 'daily' ? "Send today's change to watch" : 'Send plan to watch', confirm: 'Send to watch', preview, ask, apply: send,
        extra: previewed => [...approveDeletes(declined.length)(previewed), ...(answers.length ? [ANSWERS_KEPT] : []), SENDS], removeOwn: id => { remove.add(id); return ask() }})
    : await send(preview.connected && preview.hash);
  if(!r) return;
  notify([r.watch && r.watch_written && `Sent ${plural(r.watch_written)} to intervals.icu for Garmin Connect. Not on the watch after a sync? Send from the Garmin Connect app.`,
    r.calendar && r.pushed && `Sent ${plural(r.pushed)} to Google Calendar.`,
    r.retired && `Removed ${r.retired} replaced workout${r.retired > 1 ? 's' : ''}.`,
    r.removed_own.length && `Removed ${r.removed_own.map(name => `${name} (yours)`).join(', ')} from the watch.`,
    answers.length && ANSWERS_KEPT, ...deleteProblems(r)].filter(Boolean).join(' ') || 'Done',
    r.not_removed.length || r.unchecked ? 'warn' : 'ok');
  await Promise.all([load(renderPlan), load(renderWatch), load(renderToday)]);
}

// ---------- Watch ----------
const sourceBadge = source => source === 'coach' ? acUi.fill('badge_info', {word: 'From your coach'}) : acUi.fill('ac_badge', {word: 'Added elsewhere'});
const GROUPS = [['create', '+', 'New on your watch'], ['replace', '~', 'Changed on your watch'], ['delete', '−', 'Removed from your watch'],
  ['stays', '', 'Already on your watch, kept']];
// A workout that stays on a day the change also writes to: that day ends up with two. When the dialog can take one of the
// athlete's own off (approving a plan), each gets a Remove button; Keep both just closes the question.
function doubleBooked(actions, removable){
  const written = actions.filter(a => a.op === 'create' || a.op === 'replace');
  const kept = actions.filter(a => a.op === 'stays');
  return [...new Set(kept.map(a => a.date))].flatMap(date => {
    const same = written.filter(a => a.date === date).map(a => a.name);
    if(!same.length) return [];
    const staying = kept.filter(a => a.date === date), own = staying.filter(a => a.before.source !== 'coach');
    const text = `${day(date)} will have ${staying.length + same.length} workouts: ${staying.map(yours).join(', ')} and ${same.join(', ')}.`;
    if(!removable || !own.length) return [first(acUi.fill('warning', {text}))];
    const box = first(acUi.fill('double_booked', {text, remove: `Remove ${own[0].name}`}));
    const choice = box.querySelector('[data-slot="choice"]'), button = choice.querySelector('button');
    button.value = `remove:${own[0].id}`;
    button.after(...own.slice(1).map(a => Object.assign(button.cloneNode(), {value: `remove:${a.id}`, textContent: `Remove ${a.name}`})));
    choice.querySelector('[data-action="keep-both"]').addEventListener('click', () => choice.remove());
    return [box];
  });
}
function changeDetail(a){
  return a.changed.map(field => field === 'description' ? field
    : `${field} ${field === 'date' ? day(a.before.date) : a.before[field]} → ${field === 'date' ? day(a.after.date) : a.after[field]}`).join(', ');
}
function group(id, title, items, open){
  const box = first(acUi.fill('ac_group', {title, id}));
  box.open = open;
  box.querySelector('[data-ui-slot="content"]').append(items);
  return box;
}
const KEPT_FIELDS = 'Restored workouts keep date, time, sport, name and description.';
const ownMark = a => a.before && a.before.source !== 'coach' ? ' (yours)' : '';
const yours = a => a.name + ownMark(a);
// The name with its sport, "Brunch (Run)"; just the name when it already says the sport as a word ("Strength", "Easy run", "Yoga class").
const saysWord = (text, word) => new RegExp(`(^|[^\\p{L}])${word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}($|[^\\p{L}])`, 'iu').test(text);
const named = (name, kind) => { const word = sport(kind); return word && !saysWord(name, word) ? `${name} (${word})` : name };
// What approving removes, worded from the preview's own delete actions.
const approveDeletes = unticked => preview => {
  const deletes = preview.actions.filter(a => a.op === 'delete'), own = deletes.filter(a => a.before.source !== 'coach');
  return [deletes.length > own.length && `Removed from your watch: the coach's earlier workouts on this plan's days${unticked ? ', unticked days included' : ''}.`,
    own.length && `Removed because you chose to: ${own.map(yours).join(', ')}.`];
};
// intervals.icu does not say which events a delete removed, so the server reads the calendar back and names what is still there.
const deleteProblems = r => [r.not_removed?.length && `intervals.icu did not remove ${r.not_removed.join(', ')}. Remove ${r.not_removed.length > 1 ? 'them' : 'it'} on intervals.icu or in Garmin Connect.`,
  r.unchecked && 'The watch calendar could not be read back, so check on the Watch tab that the removed workouts are gone.'];
const actionLine = a => `${day(a.date)} · ${named(a.name, a.sport)}${ownMark(a)}`;
function changeList(preview, extra, removable){
  const of = op => preview.actions.filter(a => a.op === op);
  const groups = doubleBooked(preview.actions, removable);
  groups.push(...GROUPS.filter(([op]) => of(op).length).map(([op, glyph, word]) => {
    const list = first(acUi.fill('lines'));
    list.append(...of(op).map(a => acUi.fill('change', {glyph, text: actionLine(a), detail: op === 'replace' ? changeDetail(a) : ''})));
    return group(`changes-${op}`, `${word} (${of(op).length})`, list, true);
  }));
  const same = of('same');
  if(same.length) groups.push(group('changes-same', `${same.length} unchanged`, lines(same.map(actionLine)), false));
  const writes = preview.summary.create + preview.summary.replace + preview.summary.delete;
  const skipped = preview.summary.skipped_past || 0, moved = preview.summary.moved_ids_dropped || 0;
  const notes = [writes ? 'A backup of the current watch calendar is taken first.' : 'Nothing on the watch changes.',
    skipped && `${skipped} past workout${skipped > 1 ? 's' : ''} not sent to the watch.`,
    moved && `${moved} moved workout${moved > 1 ? 's are' : ' is'} imported as your own.`,
    ...[].concat(typeof extra === 'function' ? extra(preview) : extra)].filter(Boolean).map(mutedText);
  notes[0].classList.add('mt-4');
  return [...groups, ...notes];
}
// Resolves with the value of the button that closed the dialog: '' for ×, Escape or a click outside.
function openDialog(id, title, content){
  return new Promise(resolve => {
    const dlg = first(acUi.fill('ac_dialog', {title}));
    dlg.id = id;
    dlg.querySelector('h2').id = `${id}-title`;
    dlg.setAttribute('aria-labelledby', `${id}-title`);
    dlg.querySelector('.modal-box').append(...content);
    dlg.addEventListener('close', () => { dlg.remove(); resolve(dlg.returnValue) }, {once: true});
    document.body.append(dlg);
    dlg.showModal();
  });
}
// Each confirm sends the hash of the preview it showed; a 409 means the watch changed since, so show the fresh preview.
// A Remove choice (only offered when removeOwn is given) shows the preview again with that workout removed.
async function review({title, confirm, preview, ask, apply, extra, removeOwn}){
  for(;;){
    const choice = await openDialog('watch-preview', title, [...changeList(preview, extra, !!removeOwn), acUi.fill('preview_actions', {confirm})]);
    if(choice.startsWith('remove:')){ preview = await removeOwn(+choice.slice('remove:'.length)); continue }
    if(choice !== 'ok') return null;
    try{ return await apply(preview.hash) }catch(e){
      if(e.status !== 409) throw e;
      preview = await ask();
      notify('The watch changed. Review again.', 'warn');
    }
  }
}
function applied(r){
  const counts = [r.created && `${r.created} created`, r.replaced && `${r.replaced} replaced`, r.deleted && `${r.deleted} deleted`].filter(Boolean);
  const problems = deleteProblems({not_removed: (r.not_removed || []).map(a => a.name), unchecked: r.unchecked}).filter(Boolean);
  notify([counts.length ? `Watch calendar updated: ${counts.join(', ')}.` : 'Nothing changed on the watch.', ...problems].join(' '), problems.length ? 'warn' : 'ok');
  return Promise.all([load(renderWatch), load(renderPlan)]);
}
function backupCard(b){
  const actions = first(acUi.fill('ac_card_actions'));
  actions.classList.add('items-center');
  const restore = first(acUi.fill('ac_button', {label: 'Restore'}));
  actions.append(first(acUi.fill('ac_link', {text: 'Download', href: `/api/watch/backups/${b.id}/export`})), restore);
  const ask = () => api(`/watch/backups/${b.id}/restore`, {method: 'POST', body: {apply: false}});
  bind(restore, async()=>{
    const r = await review({title: `Restore backup of ${when(b.created)}`, confirm: 'Restore', preview: await ask(), ask, extra: KEPT_FIELDS,
      apply: hash => api(`/watch/backups/${b.id}/restore`, {method: 'POST', body: {apply: true, hash}})});
    if(r) await applied(r);
  });
  return objectCard({title: when(b.created), subtitle: b.reason, badges: [acUi.fill('ac_badge', {word: b.summary})],
    content: [...(b.lines.length ? [lines(b.lines)] : []), actions]});
}
async function watchState(){
  try{ return await api('/watch') }catch(e){
    if(e.status !== 502) throw e;
    return {error: e.message};
  }
}
function watchError(text){
  const box = first(acUi.fill('watch_error', {text: `${text} Nothing on your watch was changed.`}));
  bind(box.querySelector('[data-action="retry"]'), renderWatch);
  return box;
}
function watchRow(e){
  const row = first(acUi.fill('day_row', {title: `${day(e.date)} · ${named(e.name, e.sport)}`}));
  row.querySelector('[data-slot="end"]').append(sourceBadge(e.source));
  return row;
}
async function renderWatch(){
  const w = await watchState();
  for(const id of ['watch-sync-note', 'watch-tools']) $(id).hidden = !w.connected;
  if(w.error){
    $('watch-out').replaceChildren(watchError(w.error));
    return;
  }
  if(!w.connected){
    $('watch-out').replaceChildren(empty("Connect your watch to see what's on it.",
      'The coach sends workouts through intervals.icu, a free service linked to Garmin Connect.', {label: 'Go to Settings', tab: 'settings', section: 's-connections'}));
    return;
  }
  const rows = first(acUi.fill('day_rows'));
  rows.append(...w.events.map(watchRow));
  $('watch-out').replaceChildren(w.events.length ? rows : empty('Nothing planned on the watch.'));
  $('backups-out').replaceChildren(...(w.backups.length ? w.backups.map(backupCard) : [empty('No backups yet.')]));
}
on('btn-import', () => refusedUnder($('import-form'), 'file', async()=>{
  const file = $('f-import').files[0];
  if(!file) throw Object.assign(new Error('Choose an export file first.'), {status: 422});
  const send = (apply, hash = '') => {
    const f = new FormData(); f.append('file', file); f.append('apply', String(apply)); f.append('hash', hash);
    return api('/watch/import', {method: 'POST', body: f});
  };
  const r = await review({title: 'Import to watch', confirm: 'Import', preview: await send(false), ask: () => send(false), apply: hash => send(true, hash),
    extra: KEPT_FIELDS});
  if(r){ $('f-import').value = ''; await applied(r) }
}));

// ---------- Library ----------
const kindLabel = kind => [...$('f-kind').options].find(option => option.value === kind)?.text ?? kind;
const factsShown = {};  // the facts that are open now, by document, so that they stay open when the tab is drawn again
function documentCard(d){
  const key = `${d.id} ${d.created}`;  // the number alone is given again after a delete
  const text = mutedText('');
  const view = first(acUi.fill('ac_button', {label: 'Show facts'}));
  const remove = first(acUi.fill('delete'));
  const actions = first(acUi.fill('ac_card_actions'));
  actions.classList.add('items-center');
  const display = () => {
    text.hidden = !(key in factsShown);
    text.textContent = factsShown[key] ?? '';
    view.textContent = text.hidden ? 'Show facts' : 'Hide facts';
  };
  display();
  actions.append(view, remove);
  const card = objectCard({title: d.name, subtitle: `${kindLabel(d.kind)} · added ${inZone(d.created, DAY)}`, content: [text, actions]});
  view.addEventListener('click', async()=>{
    try{ if(text.hidden) factsShown[key] = (await api('/docs/'+d.id)).text; else delete factsShown[key] }catch(e){ fail(e); return }
    display();
  });
  bind(remove, async()=>{
    if(await acUi.confirmDialog({title:'Delete these facts?', body:d.name, confirm:'Delete facts', danger:true})){await api('/docs/'+d.id,{method:'DELETE'});await load(renderLibrary)}});
  return card;
}
async function renderLibrary(){
  const docs = await api('/docs');
  // Once facts are kept, they matter more than the form for adding more.
  if(docs.length) $('add-document').before($('your-documents')); else $('add-document').after($('your-documents'));
  $('documents-out').replaceChildren(...(docs.length ? docs.map(documentCard)
    : [empty('No facts kept yet', 'Add a training plan, a lab test or book notes above. Only the facts read from them are kept.')]));
}
function clearDocumentForm(){
  $('f-kind').value='plan'; $('f-name').value=''; $('f-text').value=''; $('f-files').value='';
  $('f-files').dispatchEvent(new Event('change', {bubbles: true}));
}
on('btn-add-document', () => refusedUnder($('document-form'), 'text', async()=>{
  const f=new FormData(); f.append('kind',$('f-kind').value); f.append('name',$('f-name').value); f.append('text',$('f-text').value);
  for(const x of $('f-files').files) f.append('files',x);
  Object.assign($('wait-library'), {textContent: WAIT.library, hidden: false});
  try{
    const r=await api('/docs',{method:'POST',body:f}); notify('Kept the training facts; the upload itself was not saved. Tap Show facts to check them.'); if(r.warning) notify(r.warning, 'warn');
  }finally{ $('wait-library').hidden = true }
  clearDocumentForm(); await load(renderLibrary)}));

// ---------- Settings ----------
const settingsFields = () => $('settings-fields').querySelectorAll('[name]');
// A stored value its control cannot show (free text in a number field, for example) is shown as text, so saving keeps it.
function showSetting(el, value){
  el.value = value;
  if(el.value === value) return;
  if(el.tagName === 'SELECT') el.append(new Option(value, value)); else el.type = 'text';
  el.value = value;
}
async function renderSettings(){
  const [s, zones] = await Promise.all([api('/settings'), api('/timezones')]);
  $('s-timezones').replaceChildren(...zones.map(zone => new Option(zone)));
  settingsFields().forEach(el => showSetting(el, s[el.name] ?? ''));
  unsaved = false;
}
// Help for each connection, kept here once; the badge comes from the server's setup_status.
const HELP = {
  intervals_api_key: {status: 'watch', link: ['Open intervals.icu', 'https://intervals.icu'],
    text: 'intervals.icu is a free site that sends workouts to Garmin. Connect Garmin there and turn on uploading planned workouts, then copy the key from Settings → Developer → API key.'},
  anthropic_api_key: {status: 'ai', link: ['Open the Claude Console', 'https://platform.claude.com/keys/api-keys'],
    text: "Create a key in the Claude Console under API keys. Leave empty if the server already has its own access to Claude."},
  gcal_calendar_id: {status: 'calendar'},
};
function connectionHelp(){
  for(const [name, help] of Object.entries(HELP)){
    const field = $(`s-${name}`).closest('.ac-field');
    let status = field.querySelector('[data-status]');
    if(!status){
      status = document.createElement('span');
      status.dataset.status = name;
      field.querySelector('label').append(' ', status);
      if(help.text){
        const hint = document.createElement('p'), link = first(acUi.fill('ac_link', {text: help.link[0], href: help.link[1]}));
        Object.assign(link, {target: '_blank', rel: 'noopener'});
        hint.className = 'ac-hint';
        hint.append(`${help.text} `, link);
        field.append(hint);
      }
    }
    status.replaceChildren(setup[help.status] ? acUi.fill('badge_ok', {word: 'Connected'}) : acUi.fill('ac_badge', {word: 'Not connected'}));
  }
}
let unsaved = false;
for(const event of ['input', 'change']) $('settings-fields').addEventListener(event, () => { unsaved = true });
addEventListener('beforeunload', event => { if(unsaved) event.preventDefault() });
async function saveSettings(){
  const unreadable = [...settingsFields()].filter(el => el.validity.badInput);
  if(unreadable.length){
    notify('Not saved: enter a plain number in ' + unreadable.map(el => el.labels[0].textContent.trim()).join(', ') + '.', 'danger');
    unreadable[0].focus();
    return false;
  }
  // Only what was changed here: another device may have changed the rest.
  const values = {}, before = JSON.parse(seen['/settings'] ?? '{}');
  settingsFields().forEach(el => { if(el.value !== before[el.name]) values[el.name] = el.value });
  await api('/settings', {method: 'PUT', body: values});
  seen['/settings'] = JSON.stringify({...before, ...values});
  unsaved = false;
  notify('Saved');
  await refreshSetup();
  return true;
}
// Save or Discard lets you leave; ×, Escape or a failed save keeps you on Settings with your edits.
async function leaveSettings(){
  const choice = await openDialog('unsaved-settings', 'You have unsaved changes', [mutedText('Save them before leaving Settings?'), acUi.fill('leave_actions')]);
  if(choice === 'save'){ try{ return await saveSettings() }catch(e){ fail(e); return false } }
  if(choice === 'discard') unsaved = false;
  return choice === 'discard';
}
on('btn-save-settings', saveSettings);

refreshSetup().catch(fail).finally(() => { show(tabInAddress()); if(!document.hidden) connect() });
api('/jobs').then(running => running.forEach(job => follow(job, false))).catch(fail);
if('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(()=>{});
