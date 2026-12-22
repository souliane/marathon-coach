// App-shell cache only. API calls always go to the network so data is never stale.
const C='coach-shell-v24', SHELL=['/','/app.js','/brand.css','/app.css','/ac-ui/ac-ui.css','/ac-ui/ac-ui.js','/ac-ui/ac-ui-templates.html','/manifest.json','/icon.svg','/icon-192.png','/icon-512.png','/icon-maskable-512.png','/apple-touch-icon.png'];
self.addEventListener('install',e=>e.waitUntil(caches.open(C).then(c=>c.addAll(SHELL))));
self.addEventListener('activate',e=>e.waitUntil(caches.keys().then(ks=>Promise.all(ks.filter(k=>k!==C).map(k=>caches.delete(k))))));
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(u.pathname.startsWith('/api/')||e.request.method!=='GET') return;
  e.respondWith(fetch(e.request).catch(()=>caches.match(e.request)));
});
