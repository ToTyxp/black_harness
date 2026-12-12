// Mutable experiment decisions live here, independent of all runtime modules.
export const settings = Object.freeze({
  models: {
    agy:{model:'gemini-4-hydrogen-low',effort:'low',fast:false},
    codex:{model:'gpt-6-sol',effort:'low',fast:true}
  },
  guide: 'agy',
  schools: ['agy','codex','agy','codex'],
  direct: 1,
  examples: [
    '十几条鱼都在想办法，怎么让我尽快试出我想要的那个？',
    '我想做一个帮我读论文的东西',
    '我想知道自己到底哪里没学懂'
  ],
  maxCommandBytes: 64 * 1024,
  maxInput: 8000,
  chrome: 'chrome',
  viewport: {width:1280,height:800},
  probeMs: 6000,
  settleMs: 200,
  maxHtmlBytes: 192 * 1024,
  closeGraceMs: 2200,
  bootMs: 45000,
  turnMs: 70000,
});
