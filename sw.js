// Solo recibe avisos; no guarda páginas ni datos.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('push', e => {
  let d = {};
  try{ d = e.data.json(); }catch(x){ /* aviso sin texto */ }
  e.waitUntil(self.registration.showNotification(d.title || 'Mac Monitor', {body: d.body || '', icon: '/apple-touch-icon.png'}));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  e.waitUntil(self.clients.matchAll({type: 'window'}).then(w => w.length ? w[0].focus() : self.clients.openWindow('/')));
});
