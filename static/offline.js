/* Offline session queue — IndexedDB */
(function(){
var DB='poker_offline',STORE='pending',VER=1,db=null;

function open(cb){
  if(db)return cb(db);
  var r=indexedDB.open(DB,VER);
  r.onupgradeneeded=function(e){e.target.result.createObjectStore(STORE,{keyPath:'id',autoIncrement:true});};
  r.onsuccess=function(e){db=e.target.result;cb(db);};
  r.onerror=function(){};
}

function add(s,cb){open(function(d){var tx=d.transaction(STORE,'readwrite');tx.objectStore(STORE).add(s);tx.oncomplete=function(){badge();if(cb)cb();};});}
function getAll(cb){open(function(d){var tx=d.transaction(STORE,'readonly');var r=tx.objectStore(STORE).getAll();r.onsuccess=function(){cb(r.result);};});}
function del(id,cb){open(function(d){var tx=d.transaction(STORE,'readwrite');tx.objectStore(STORE).delete(id);tx.oncomplete=function(){if(cb)cb();};});}

function badge(){
  getAll(function(items){
    var el=document.getElementById('offlineBadge');
    if(el){el.textContent=items.length;el.style.display=items.length?'inline-block':'none';}
  });
}

function syncAll(){
  getAll(function(items){
    if(!items.length)return;
    var done=0,total=items.length;
    items.forEach(function(s){
      var fd=new FormData();
      fd.append('net_result',s.net_result);fd.append('currency',s.currency);
      fd.append('session_date',s.session_date);fd.append('poker_type',s.poker_type);
      fd.append('location_city',s.location_city||'');fd.append('location_venue',s.location_venue||'');
      fd.append('buy_in',s.buy_in||'');fd.append('comment',s.comment||'');
      fetch('/api/add-session',{method:'POST',body:fd,credentials:'same-origin'})
        .then(function(r){if(r.ok)return del(s.id,function(){done++;if(done>=total){badge();location.reload();}});})
        .catch(function(){});
    });
  });
}

/* Intercept add-session form when offline */
window.initOfflineForm=function(){
  var form=document.getElementById('addSessionForm');
  if(!form)return;
  form.addEventListener('submit',function(e){
    if(navigator.onLine)return;
    e.preventDefault();
    var fd=new FormData(form);
    add({
      net_result:fd.get('net_result'),currency:fd.get('currency'),
      session_date:fd.get('session_date'),poker_type:fd.get('poker_type'),
      location_city:fd.get('location_city')||'',location_venue:fd.get('location_venue')||'',
      buy_in:fd.get('buy_in')||'',comment:fd.get('comment')||'',
      ts:Date.now()
    },function(){
      alert('Session saved offline — will sync when reconnected.');
      window.location.href='/dashboard';
    });
  });
};

/* Render offline rows at top of dashboard table */
window.renderOfflineRows=function(sym){
  var tbody=document.querySelector('.sessions-table tbody');
  if(!tbody)return;
  getAll(function(items){
    items.reverse().forEach(function(s){
      var nr=parseFloat(s.net_result)||0;
      var tr=document.createElement('tr');tr.className='offline-row';
      tr.innerHTML='<td>'+s.session_date+' <span class="offline-dot" title="Offline — not synced">●</span></td>'
        +'<td><span class="badge badge-'+s.poker_type.toLowerCase().replace(/ /g,'-')+'">'+s.poker_type+'</span></td>'
        +'<td class="num-cell text-muted">'+(s.buy_in?sym+parseFloat(s.buy_in).toFixed(2):'—')+'</td>'
        +'<td class="num-cell">'+sym+Math.abs(nr).toFixed(2)+'</td>'
        +'<td class="num-cell '+(nr>=0?'positive':'negative')+'"><strong>'+(nr>=0?'+':'-')+sym+Math.abs(nr).toFixed(2)+'</strong></td>'
        +'<td class="text-muted">'+(s.location_city||'')+(s.location_venue?' · '+s.location_venue:'')+'</td>'
        +'<td class="text-muted">'+(s.comment||'')+'</td><td></td>';
      tbody.insertBefore(tr,tbody.firstChild);
    });
  });
};

window.addEventListener('online',function(){syncAll();});
window.offlineBadge=badge;

if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',badge);
else badge();
})();
