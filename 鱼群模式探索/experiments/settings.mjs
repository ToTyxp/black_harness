// Mutable experiment decisions live here, independent of all runtime modules.
export const settings = Object.freeze({
  chrome: 'chrome',
  viewport: {width:1280,height:800},
  probeMs: 6000,
  settleMs: 200,
  maxHtmlBytes: 192 * 1024,
  closeGraceMs: 2200,
  bootMs: 45000,
  turnMs: 70000,
});
