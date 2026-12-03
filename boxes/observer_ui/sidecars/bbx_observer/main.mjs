import { readFileSync } from 'node:fs';
import { Response, SidecarApp } from 'sidecar_sdk';
import { handleAtlasHtml, handlePoolLive, handleStatus } from './core.mjs';

const app = new SidecarApp();
const asset = (name) => readFileSync(new URL(name, import.meta.url), 'utf8');

app.page('/', () => asset('index.html'));
app.api('/styles.css', () => new Response(asset('styles.css'), {
  contentType: 'text/css; charset=utf-8',
}), 'GET');
app.api('/app.js', () => new Response(asset('app.js'), {
  contentType: 'application/javascript; charset=utf-8',
}), 'GET');

// The SDK authenticates POST requests with the sidecar token.
app.api('/api/status', handleStatus, 'POST');
app.api('/api/pool-live', handlePoolLive, 'POST');
app.api('/api/atlas-html', handleAtlasHtml, 'POST');

app.run();
