import { chromium } from 'playwright-core';
import { createHash } from 'node:crypto';

export const artifactHeaders = {
  'content-type':'text/html; charset=utf-8',
  'cache-control':'no-store',
  'referrer-policy':'no-referrer',
  'x-content-type-options':'nosniff',
  'content-security-policy':"sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; media-src data: blob:; font-src data:; base-uri 'none'; form-action 'none'; frame-src 'none'; connect-src 'none'; worker-src 'none'"
};
export const digest = bytes => createHash('sha256').update(bytes).digest('hex');

export function checkDocument(html, policy) {
  if (typeof html !== 'string' || !html.trim()) throw new Error('原型为空');
  if (Buffer.byteLength(html) > policy.maxHtmlBytes) throw new Error('原型超过体积限制');
  if (/<(?:iframe|frame|object|embed|base)\b|<meta[^>]*http-equiv\s*=\s*["']?refresh\b/i.test(html))
    throw new Error('原型含嵌套页面或跳转');
}

export async function openProbe(policy) {
  const browser = await chromium.launch({channel:policy.chrome, headless:true, chromiumSandbox:true});
  async function inspect(html, {signal, beforePath, afterPath}={}) {
    checkDocument(html,policy);
    signal?.throwIfAborted();
    const started = performance.now();
    const context = await browser.newContext({viewport:policy.viewport, serviceWorkers:'block', reducedMotion:'reduce'});
    const close = () => { void context.close().catch(()=>{}); };
    const deadline = setTimeout(close,policy.probeMs);
    signal?.addEventListener('abort',close,{once:true});
    const origin = 'http://swarm.invalid/artifact';
    try {
      signal?.throwIfAborted();
      const page = await context.newPage();
      const errors=[];
      page.on('pageerror',err=>errors.push(err.name));
      page.on('dialog',d=>{ errors.push('dialog'); void d.dismiss().catch(()=>{}); });
      page.setDefaultTimeout(policy.probeMs);
      let served=false;
      await context.route('**/*',route=>{
        if (route.request().url()===origin && !served) {
          served=true;
          return route.fulfill({status:200,headers:artifactHeaders,body:html});
        }
        errors.push('外部资源或页面跳转');
        return route.abort();
      });
      await page.goto(origin,{waitUntil:'load'});
      if (errors.length) throw new Error(errors[0]);
      const button=page.locator('[data-try]').first();
      if (!await button.isVisible()) throw new Error('缺少可见的 data-try 操作');
      await button.scrollIntoViewIfNeeded();
      const action = (await button.innerText()).trim();
      const snapshot=async path=>({
        text: (await page.locator('body').innerText()).trim(),
        screen:digest(await page.screenshot({path,animations:'disabled',caret:'hide'}))
      });
      const before = await snapshot(beforePath);
      await button.click();
      await page.waitForTimeout(policy.settleMs);
      if (errors.length) throw new Error(errors[0]);
      const after = await snapshot(afterPath);
      if (page.url()!==origin || !before.text || !after.text) throw new Error('页面跳转或内容为空');
      if (before.text===after.text || before.screen===after.screen)
        throw new Error('点击没有可观测的文字与画面变化');
      return {elapsedMs:Math.round(performance.now()-started),action,before,after};
    } catch (err) {
      signal?.throwIfAborted();
      if (performance.now()-started>=policy.probeMs) throw new Error('浏览器操作超时');
      throw err;
    } finally {
      clearTimeout(deadline);
      signal?.removeEventListener('abort',close);
      await context.close();
    }
  }
  return {inspect,close:()=>browser.close()};
}
