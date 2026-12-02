'use strict';
const fs = require('node:fs');
const path = require('node:path');
const root = __dirname;
const esc = text => String(text).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const pages = [
  {
    id:'relay', file:'index.html', name:'The direct line', angle:'An illustrated introduction to agent-to-agent messaging.',
    label:'Agent-to-agent messaging', title:'Let your agents<br><em>talk to each other.</em>',
    intro:'Agent Link CLI gives your coding agents a shared mailbox. A session in Codex can ask Claude Code for a review and get the answer back, without you copying messages between them.',
    cta:'See how it works', target:'how', other:'Read an example', otherTarget:'example',
    howTitle:'From one session<br>to another.',
    howLead:'Each session gets an address. Agent Link uses that address to deliver questions and keep replies together.',
    steps:[['Register a session','Give each running agent an address. Two sessions in the same tool can have separate inboxes.'],['Send a question','Address a message to the session doing the work. Include the file, failing test, or decision it needs.'],['Get the answer back','The recipient replies to the message. The answer returns to the sender in the same mailbox thread.']],
    exampleLabel:'A code review', exampleTitle:'A second opinion,<br><em>one message away.</em>',
    exampleLead:'Codex changed the parser. Claude Code has been reviewing edge cases. They can discuss the change while each keeps its own working session.',
    messages:[['Codex','Claude Code','Can you check the empty-list case before I merge the parser change?'],['Claude Code','Codex','An empty list reaches the first-item lookup. Add a guard before indexing, and a test that expects an empty result.']],
    closing:'Give two sessions a way to reply.'
  },
  {
    id:'post', file:'mailbox.html', name:'An address for every session', angle:'The mailbox idea, told through an addressed letter.',
    label:'Cross-tool communication',title:'A mailbox for every<br><em>coding session.</em>',
    intro:'Agent Link CLI lets AI coding sessions exchange addressed messages. Send a question to the exact Claude Code, Codex, or Gemini session that has the context to answer it.',
    cta:'Follow a message',target:'how',other:'Read an example',otherTarget:'example',
    howTitle:'What happens<br>to a message?',
    howLead:'A session address identifies one conversation inside a tool. That matters when several agents are working in the same repository.',
    steps:[['An address is issued','Registration gives each session an address such as claude:review. The tool name and session ID travel together.'],['The mailbox holds the question','On one machine, a SQLite database stores the message. The recipient can check its inbox when it is ready.'],['A reply finds its way home','The reviewer replies to the message ID. Agent Link routes the response to the original sender and preserves the thread.']],
    exampleLabel:'Two sessions, one tool',exampleTitle:'Ask the reviewer<br><em>who has the context.</em>',
    exampleLead:'Imagine two Claude Code sessions, one reviewing migrations and one reviewing the frontend. A Codex session can send a database question directly to the migration reviewer.',
    messages:[['Codex · build','Claude Code · migrations','Does the new migration keep existing records readable?'],['Claude Code · migrations','Codex · build','Yes. The new column is nullable, and the read path handles rows written before the change.']],
    closing:'Give your first pair an address.'
  },
  {
    id:'story',file:'case-study.html',name:'One bug, two agents',angle:'A short debugging story that explains the project by example.',
    label:'A worked example',title:'One bug.<br><em>Two agents.</em>',
    intro:'Agent Link CLI carries questions and replies between coding agents. Follow a small example in which Codex reproduces a bug and Claude Code spots the faulty condition.',
    cta:'Read the exchange',target:'example',other:'How it works',otherTarget:'how',
    howTitle:'Where Agent Link<br>fits in.',
    howLead:'The two coding tools do the investigation. The CLI carries the evidence and the reply between their sessions.',
    steps:[['Reproduce in Codex','The original session reduces the report to a small failing assertion.'],['Ask Claude Code','An addressed message gives the reviewer the input, expected result, and observed result.'],['Verify back in Codex','The diagnosis returns in the original mailbox thread, giving the first session a precise fix to test.']],
    exampleLabel:'The debugging exchange',exampleTitle:'Why did zero<br><em>return every row?</em>',
    exampleLead:'A caller asked for zero rows and got the entire list. An independent reviewer saw what the original session had overlooked.',
    messages:[['Codex','Claude Code','take(["alpha"], limit=0) returns ["alpha"]. I expected an empty list. Can you trace the guard?'],['Claude Code','Codex','“if not limit” matches both 0 and None. Check “limit is None” so an explicit zero reaches the slice.']],
    after:'With that change, a zero limit returns an empty list and an omitted limit still returns all rows.',
    closing:'Try the same handoff in two terminals.'
  },
  {
    id:'notes',file:'handoffs.html',name:'The handoff',angle:'A field guide to the everyday work agents can pass to one another.',
    label:'For developers using multiple agents',title:'Hand off the work.<br><em>Keep the thread.</em>',
    intro:'Agent Link CLI lets one coding agent brief another directly. Pass along a finding, ask for a second opinion, or leave the next session a precise place to start.',
    cta:'Explore the handoffs',target:'how',other:'Read an example',otherTarget:'example',
    howTitle:'Three reasons<br>to send a message.',
    howLead:'A handoff works when the next session knows what happened, where to look, and what answer to send back.',
    steps:[['Ask for a review','Send a teammate the changed file and the behavior you want checked. Its reply joins the same conversation.'],['Share a reproduction','Pass on the smallest failing input, the expected result, and what actually happened.'],['Leave a starting point','Tell the next session which fixture is ready and which question is still open.']],
    exampleLabel:'A handoff in practice',exampleTitle:'Pick up where<br><em>the last agent stopped.</em>',
    exampleLead:'One session has narrowed down a parsing bug. A second session can start with the remaining question instead of repeating the investigation.',
    messages:[['Codex · parser','Gemini CLI · tests','Quoted commas now pass. The escaped-quote case still fails. Can you reduce tests/parser/escaped_quote to a minimal fixture?'],['Gemini CLI · tests','Codex · parser','Reduced it to a single quoted field containing two adjacent quote marks. That fixture still reproduces the failure.']],
    closing:'Send your first handoff.'
  },
  {
    id:'signal',file:'connections.html',name:'Across machines',angle:'A network illustration explains local and cross-machine delivery.',
    label:'Local and cross-machine messaging',title:'Different machines.<br><em>Connected agents.</em>',
    intro:'Agent Link CLI connects coding sessions through a shared mailbox. Start with two agents on one computer, or let sessions on enrolled machines exchange messages through Supabase.',
    cta:'See the two setups',target:'how',other:'Read an example',otherTarget:'example',
    howTitle:'One mailbox.<br>Two ways to run it.',
    howLead:'Start with the setup that matches where your agents already work.',
    steps:[['On one machine','A local SQLite mailbox gives sessions on the same computer an inbox. Local addresses combine the tool name with its session ID.'],['Across machines','A shared Supabase project connects enrolled devices. A shared address includes the machine, tool, and session ID.'],['When a peer is offline','Queued work waits for the dispatcher to reconnect. The message and its delivery state stay available for inspection.']],
    exampleLabel:'A cross-machine handoff',exampleTitle:'Build on one machine.<br><em>Review on another.</em>',
    exampleLead:'A Codex session on the workstation can ask a Claude Code session on another enrolled machine for a review. The message includes the file and question the reviewer needs.',
    messages:[['Workstation · Codex','Laptop · Claude Code','Review the retry branch in queue.py. Does a timeout leave the message visible for inspection?'],['Laptop · Claude Code','Workstation · Codex','Yes. The timeout records an uncertain delivery, so the sender can inspect the message before retrying.']],
    closing:'Start with a local pair.'
  }
];
const brand = href => `<a class="brand" href="${href}" aria-label="Agent Link CLI home"><span class="logomark" aria-hidden="true"><i></i><i></i></span><span>Agent Link</span><b>CLI</b></a>`;
const link = (href,label,style='button') => `<a class="${style}" href="${href}">${esc(label)} <span aria-hidden="true">${style==='button'?'↗':'→'}</span></a>`;
const eyebrow = s => `<p class="eyebrow"><i aria-hidden="true"></i>${esc(s)}</p>`;
const marks={codex:'›_',claude:'✳',gemini:'✦',cursor:'◩'};
function platforms(){
  return `<aside class="platforms" aria-label="Supported session tools"><span>Connects sessions in</span><ul>${[['codex','Codex'],['claude','Claude Code'],['gemini','Gemini CLI'],['cursor','Cursor']].map(([id,name])=>`<li><i aria-hidden="true">${marks[id]}</i>${name}</li>`).join('')}</ul></aside>`;
}
function illustration(id){
  if(id==='relay')return `<div class="crt-field"><img src="assets/linked-terminals.png" width="1260" height="660" alt=""><div class="crt-labels"><span>Codex</span><i></i><span>Claude Code</span></div></div>`;
  if(id==='post')return `<div class="letter-field"><div class="letter"><div class="postage"><b>@</b></div><div class="postal-rings"></div><div class="letter-type">Session mail</div><div class="address"><small>From</small><span>codex:build</span><small>To</small><strong>claude:review</strong></div><div class="postal-stripe"></div></div></div>`;
  if(id==='story')return `<div class="proof-field"><div class="proof-sheet"><div class="proof-head">parser.py <span>Code review</span></div><div class="proof-zero">0</div><div class="pencil">an explicit zero</div><div class="proof-diff"><s>if not limit:</s><b>if limit is None:</b></div></div></div>`;
  if(id==='notes')return `<div class="notebook-field"><div class="back-note"></div><div class="note-sheet"><div class="note-holes"><i></i><i></i><i></i></div><div class="note-inner"><div class="note-kicker">Codex → Gemini CLI</div><div class="note-title">A note for<br><em>the next session.</em></div><div class="note-ruled"><span>Quoted commas pass.</span><span>Check escaped quotes next.</span></div></div></div></div>`;
  return `<div class="orbit-field"><div class="orbit o1"></div><div class="orbit o2"></div><div class="orbit o3"></div><div class="orbit-axis"></div><div class="core"><span>✳</span>Mailbox</div><div class="sat sat-a"><i></i>Codex</div><div class="sat sat-b"><i></i>Claude Code</div><div class="sat sat-c"><i></i>Gemini CLI</div></div>`;
}
const descriptions={relay:'Two illustrated terminals, Codex and Claude Code, connected by a cable.',post:'An addressed letter from codex:build to claude:review.',story:'A proof sheet showing the difference between checking for zero and checking for None.',notes:'A note from Codex to Gemini saying that quoted commas pass and escaped quotes are next.',signal:'An orbital diagram connecting Codex, Claude Code, and Gemini CLI to the mailbox.'};
function documentPage(theme,title,desc,header,body,foot,legacy=false){
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="description" content="${esc(desc)}">
<title>${esc(title)} · Agent Link CLI</title>
<link rel="icon" href="assets/favicon.png" type="image/png">
<link rel="stylesheet" href="styles.css">
${legacy?'<script defer src="app.js"></script>':''}
</head>
<body class="theme-${theme}">
<a class="skip" href="#main">Skip to content</a>
${header}
<main id="main" tabindex="-1">${body}</main>
${foot}
</body>
</html>
`;
}
function header(p){
  return `<header class="mast"><div class="wrap mast-inner">${brand(p?.file||'index.html')}<nav aria-label="Main navigation">${p?'<a class="section-link" href="#how">How it works</a><a class="section-link" href="#example">Example</a>':''}<a class="concept-link" href="designs.html">Designs</a><a class="nav-cta" href="quickstart.html">Quickstart <span aria-hidden="true">↗</span></a></nav></div></header>`;
}
function footer(p){
  return `<footer class="wrap foot">${brand(p?.file||'index.html')}<a href="designs.html">Compare all five designs <span aria-hidden="true">↗</span></a></footer>`;
}
function hero(p){
  return `<section class="wrap hero"><div class="hero-copy">${eyebrow(p.label)}<h1>${p.title}</h1><p class="intro">${esc(p.intro)}</p><div class="actions">${link('#'+p.target,p.cta)}${link('#'+p.otherTarget,p.other,'text-link')}</div></div><figure class="hero-art" role="img" aria-label="${descriptions[p.id]}"><div class="art-canvas" aria-hidden="true">${illustration(p.id)}</div></figure></section>`;
}
function how(p){
  return `<section id="how" class="how section wrap"><div class="section-intro">${eyebrow(p.id==='notes'?'Everyday uses':'How it works')}<h2>${p.howTitle}</h2><p>${esc(p.howLead)}</p></div><ol class="steps">${p.steps.map(([name,body],i)=>`<li><span class="step-index" aria-hidden="true">0${i+1}</span><div><h3>${esc(name)}</h3><p>${esc(body)}</p></div></li>`).join('')}</ol></section>`;
}
function example(p){
  return `<section id="example" class="example-band"><div class="wrap example section"><div class="section-intro">${eyebrow(p.exampleLabel)}<h2>${p.exampleTitle}</h2><p>${esc(p.exampleLead)}</p>${p.after?`<p class="outcome">${esc(p.after)}</p>`:''}</div><div class="correspondence">${p.messages.map(([from,to,message])=>`<figure class="message"><figcaption>${esc(from)} <span aria-hidden="true">→</span><span class="sr"> to </span> ${esc(to)}</figcaption><blockquote>${esc(message)}</blockquote></figure>`).join('')}</div></div></section>`;
}
function landing(p){
  const body=hero(p)+`<div class="wrap">${platforms()}</div>`+(p.id==='story'?example(p)+how(p):how(p)+example(p))+`<section class="wrap close"><h2>${esc(p.closing)}</h2>${link('quickstart.html','Read the quickstart')}</section>`;
  return documentPage(p.id,p.name,p.intro,header(p),body,footer(p),p.id==='relay');
}
function gallery(){
  return documentPage('gallery','Five landing-page concepts','Five website concepts introducing Agent Link CLI.',header(),`<section class="wrap gallery-top">${eyebrow('Agent Link CLI')}<h1>Five takes on<br><em>the landing page.</em></h1><p class="intro">Explore five ways to introduce the project to developers. Each opens as a complete landing page.</p></section><div class="wrap gallery-grid">${pages.map(p=>`<a href="${p.file}" class="gallery-card theme-${p.id}"><div class="thumb" aria-hidden="true"><div class="art-canvas">${illustration(p.id)}</div></div><div class="card-text"><h2>${p.name}</h2><p>${p.angle}</p><span>View landing page ↗</span></div></a>`).join('')}</div>`,footer());
}
const guideSteps = [
  ['Register two example sessions','In the folder containing mailbox.py, open two terminals using the same local SQLite mailbox. These example sessions use manual inbox delivery.',['Terminal A','python mailbox.py register --tool codex --session writer --delivery pull'],['Terminal B','python mailbox.py register --tool claude --session review --delivery pull']],
  ['Ask for a review','Send a message from the writer to the reviewer.',['Terminal A','python mailbox.py send --from codex:writer --to claude:review --body "Can you check the empty-list case?"']],
  ['Read and reply','The inbox output contains the message ID. Replace MESSAGE_ID with that number in the reply command.',['Terminal B','python mailbox.py inbox --as claude:review'],['Terminal B','python mailbox.py send --from claude:review --reply-to MESSAGE_ID --body "Add a guard before the first-item lookup."']],
  ['Read the answer','The reply is addressed to the writer and belongs to the original message thread.',['Terminal A','python mailbox.py inbox --as codex:writer']]
];
function quickstart(){
  const body=`<section class="guide wrap"><a class="back" href="index.html">← Project overview</a>${eyebrow('Local SQLite setup')}<h1>Your first<br><em>exchange.</em></h1><p class="intro">Use the project’s Python CLI to send one question and read its reply. You’ll need Python 3.11 or later and a local checkout containing <code>mailbox.py</code>.</p><div class="guide-steps">${guideSteps.map(([title,text,...commands],i)=>`<section><span class="step-index">0${i+1}</span><div><h2>${title}</h2><p>${text}</p>${commands.map(([label,cmd])=>`<div class="snippet"><small>${label}</small><pre><code>${esc(cmd)}</code></pre></div>`).join('')}</div></section>`).join('')}</div></section>`;
  return documentPage('guide','Quickstart','A first question and reply using the local mailbox CLI.',header(),body,footer());
}
for(const p of pages) fs.writeFileSync(path.join(root,p.file),landing(p));
fs.writeFileSync(path.join(root,'designs.html'),gallery());
fs.writeFileSync(path.join(root,'quickstart.html'),quickstart());
