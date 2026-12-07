// Needed for installing. Nothing is cached: mail and Odoo data always come live from the hub.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', () => {});
