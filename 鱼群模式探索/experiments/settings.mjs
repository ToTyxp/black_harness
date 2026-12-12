// Mutable experiment decisions live here, independent of all runtime modules.
export const settings = Object.freeze({
  models: {
    agy:{model:'gemini-4-hydrogen-low',effort:'low',fast:false},
    codex:{model:'gpt-6-sol',effort:'low',fast:true}
  },
  curator: 'agy',
  schools: ['agy','codex','agy','codex'],
  direct: 1,
  rhythm: {sampleRate:44100, bpm:96, maxBeats:64},
  maxInput: 8000,
  sessionIdleMs: 60 * 60 * 1000,
  receiptPollMs: 150,
  eventWaitMs: 20_000,
  controlMs: 30_000,
  maxCommandBytes: 64 * 1024,
  chrome: 'chrome',
  viewport: {width:1280,height:800},
  probeMs: 6000,
  settleMs: 200,
  maxHtmlBytes: 192 * 1024,
  closeGraceMs: 2200,
  bootMs: 45000,
  turnMs: 70000,
});
