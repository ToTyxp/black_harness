/**
 * Codex-Blackbox side pane entry point.
 *
 * Uses Antigravity's built-in sidecar_sdk (no npm dependencies).
 * All /api endpoints use POST so SidecarApp enforces automatic token verification.
 */
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Response, SidecarApp } from 'sidecar_sdk';
import {
  handleAutopilot, handleNetSpeed, handlePrefs, handleScan, handleSpeedLive, handleStatus, handleToggle,
} from './core.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const app = new SidecarApp();

app.page('/', () => readFileSync(join(__dirname, 'index.html'), 'utf-8'));

app.api(
  '/styles.css',
  () => new Response(readFileSync(join(__dirname, 'styles.css'), 'utf-8'), { contentType: 'text/css; charset=utf-8' }),
  'GET',
);

app.api(
  '/app.js',
  () => new Response(readFileSync(join(__dirname, 'app.js'), 'utf-8'), { contentType: 'application/javascript; charset=utf-8' }),
  'GET',
);

app.api(
  '/atlas_view.js',
  () => new Response(readFileSync(join(__dirname, 'atlas_view.js'), 'utf-8'), { contentType: 'application/javascript; charset=utf-8' }),
  'GET',
);

app.api('/api/status', (data) => handleStatus(data, app.config?.conversationId || ''));
app.api('/api/toggle', (data) => handleToggle(data, app.config?.conversationId || ''));
app.api('/api/autopilot', (data) => handleAutopilot(data, app.config?.conversationId || ''), 'POST');
app.api('/api/scan', (data) => handleScan(data, app.config?.conversationId || ''));
app.api('/api/speed-live', () => handleSpeedLive());
app.api('/api/net-speed', () => handleNetSpeed());
app.api('/api/prefs', (data) => handlePrefs(data));

app.run();
