const CACHE='poker-v6';
const SHELL=[
  '/static/style.css',
  '/static/offline.js',
  '/static/icon-192.png',
  'https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js',
  'https://cdn.jsdelivr.net/npm/html2canvas@1.4.1/dist/html2canvas.min.js'
];

self.addEventListener('install', e=>{
  e.waitUntil(caches.open(CACHE).then(c=>c.addAll(SHELL)).then(()=>self.skipWaiting()));
});

self.addEventListener('activate', e=>{
  e.waitUntil(caches.keys().then(ks=>Promise.all(ks.filter(k=>k!==CACHE).map(k=>caches.delete(k)))).then(()=>self.clients.claim()));
});

self.addEventListener('fetch', e=>{
  if(e.request.method!=='GET') return;
  const url=new URL(e.request.url);

  // Static / CDN: cache-first
  if(url.pathname.startsWith('/static/') || url.hostname==='cdn.jsdelivr.net' || url.hostname==='fonts.googleapis.com' || url.hostname==='fonts.gstatic.com'){
    e.respondWith(caches.match(e.request).then(r=>r||fetch(e.request).then(resp=>{
      if(resp.ok){const cl=resp.clone();caches.open(CACHE).then(c=>c.put(e.request,cl));}
      return resp;
    }).catch(()=>caches.match(e.request))));
    return;
  }

  // HTML pages: network-first, cache both exact URL and base URL
  if(e.request.headers.get('accept')?.includes('text/html')){
    e.respondWith(fetch(e.request).then(resp=>{
      const cl=resp.clone();
      caches.open(CACHE).then(c=>{
        c.put(e.request,cl);
        // Also cache the base URL (without query string) for offline filter fallback
        if(url.search){
          const baseUrl=url.origin+url.pathname;
          c.put(new Request(baseUrl),resp.clone());
        }
      });
      return resp;
    }).catch(()=>{
      // Offline: try exact URL first, then base URL without query params
      return caches.match(e.request).then(r=>{
        if(r) return r;
        if(url.search){
          return caches.match(url.origin+url.pathname).then(r2=>r2||caches.match('/'));
        }
        return caches.match('/');
      });
    }));
    return;
  }

  // All other: network-first
  e.respondWith(fetch(e.request).catch(()=>caches.match(e.request)));
});
