"""
Web dashboard for the bot (Discord login). It runs inside the bot's own process,
so every change is applied to the bot instantly.

Needs these environment variables (otherwise the dashboard stays off):
    DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET, DASHBOARD_URL
"""

import os
import re
import secrets
import time
from urllib.parse import urlencode

import discord
from aiohttp import web

CLIENT_ID = os.getenv("DISCORD_CLIENT_ID")
CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET")
BASE_URL = (os.getenv("DASHBOARD_URL") or "").rstrip("/")
ENABLED = bool(CLIENT_ID and CLIENT_SECRET and BASE_URL)
SECURE = BASE_URL.startswith("https")
API = "https://discord.com/api/v10"
SESSION_TTL = 6 * 3600
AUDIT = {"config": "changed a setting", "apps": "edited applications", "tickets": "edited tickets",
         "texts": "edited a message", "send": "sent an announcement", "warnings": "cleared warnings",
         "mod": "used the moderation panel", "welcome": "edited welcome settings",
         "automod": "edited AutoMod", "responses": "edited auto replies", "leveling": "edited leveling",
         "starboard": "edited the starboard", "stickies": "edited sticky messages", "schedules": "edited scheduled posts"}
SESSIONS = {}  # session id -> {"id", "name", "exp"}

HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'unsafe-inline'; "
                                "style-src 'unsafe-inline' https://fonts.googleapis.com; "
                                "font-src https://fonts.gstatic.com; "
                                "img-src https://cdn.discordapp.com data:; connect-src 'self'; "
                                "frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


DIV = "▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬"
# Every message whose text can be changed from the dashboard. title=None means "no title field".
TEXTS = {
    "ticket_menu": {"group": "Tickets", "label": "Ticket menu", "help": "The embed above the ticket dropdown.",
                    "vars": "", "title": "🎫 Support Tickets",
                    "description": "Need help? Pick a ticket type from the menu below to open a private ticket."},
    "ticket_welcome": {"group": "Tickets", "label": "Ticket welcome message", "title": None,
                       "help": "First message inside every new ticket.", "vars": "{user} {type} {number} {server}",
                       "description": "Welcome {user}, thanks for reaching out!\nA member of staff will be with you as soon as possible.\n\n**While you wait:**\n• Explain your issue in as much detail as you can\n• Add screenshots or proof if you have any"},
    "app_menu": {"group": "Applications", "label": "Application menu intro", "vars": "", "title": "📋 Applications",
                 "help": "The text above the list of applications.",
                 "description": "### Interested in joining?\nPick an application from the menu below and I'll send you the questions in your **DMs**."},
    "app_rules": {"group": "Applications", "label": "Application rules notice", "vars": "", "title": "⚠️ READ BEFORE APPLYING",
                  "help": "The warning box on the application menu.",
                  "description": "**You must use proper SPaG** (Spelling, Punctuation and Grammar) in every answer.\n**The use of AI is strictly forbidden.** This includes ChatGPT, Claude, Gemini, or any other AI tool.\n\n🚫 If your application has poor SPaG **or** was written with AI, it will be **automatically denied**."},
    "app_accept": {"group": "Applications", "label": "Accepted message", "title": None, "vars": "{application} {server}",
                   "help": "Top of the DM sent when an application is accepted.",
                   "description": "### Congratulations!\nYour **{application}** application in **{server}** has been **accepted**."},
    "app_accept_next": {"group": "Applications", "label": "Accepted: what's next", "title": None, "vars": "{application} {server}",
                        "help": "The 'What's next?' line in the accepted DM.",
                        "description": "A staff member will contact you soon with the next steps. Keep your DMs open."},
    "app_deny": {"group": "Applications", "label": "Denied message", "title": None, "vars": "{application} {server}",
                 "help": "Top of the DM sent when an application is denied.",
                 "description": "### Thanks for applying\nUnfortunately your **{application}** application in **{server}** has been **denied**."},
    "app_deny_next": {"group": "Applications", "label": "Denied: what's next", "title": None, "vars": "{application} {server}",
                      "help": "The 'What's next?' line in the denied DM.",
                      "description": "Don't be discouraged! You're welcome to improve and apply again in the future."},
    "server_online": {"group": "Server", "label": "Server online", "title": None, "vars": "",
        "help": "Status post text.", "description": "### The server is up!\nJump in and play."},
    "server_sleeping": {"group": "Server", "label": "Server sleeping", "title": None, "vars": "",
        "help": "Status post text.", "description": "### The server is asleep.\nJoin once to wake it up."},
    "server_offline": {"group": "Server", "label": "Server offline", "title": None, "vars": "",
        "help": "Status post text.", "description": "### The server is offline.\nCheck back soon."},
}


def page(text, status=200):
    return web.Response(text=text, status=status, content_type="text/html", headers=HEADERS)


LOGIN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Bot Dashboard</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:wght@600;700&family=DM+Sans:wght@400;500;700&display=swap">
<script>try{document.documentElement.dataset.theme=localStorage.getItem('theme')||(matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light')}catch(e){}</script>
<style>:root{--paper:#eef1f6;--txt:#1b2438;--surf:#fff;--line:#dde2ec;--top:#14213d;--mut:#667089;color-scheme:light}
:root[data-theme=dark]{--paper:#0f1424;--txt:#e6eaf6;--surf:#171d31;--line:#2a3350;--top:#5b82ff;--mut:#9aa6c4;color-scheme:dark}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--paper);color:var(--txt);font:16px/1.5 'DM Sans',system-ui,sans-serif}
.box{background:var(--surf);border:1px solid var(--line);border-top:5px solid var(--top);border-radius:14px;padding:34px 36px;max-width:380px;margin:20px}
h1{font:700 28px 'Bricolage Grotesque',system-ui,sans-serif;letter-spacing:-.02em;margin:0 0 8px}p{color:var(--mut);margin:0 0 22px}
a{display:inline-block;background:#2f5bea;color:#fff;text-decoration:none;padding:11px 20px;border-radius:9px;font-weight:700}
a:hover{background:#2447c4}a:focus-visible{outline:2px solid #2f5bea;outline-offset:3px}</style>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Pixelify+Sans:wght@500;700&family=Rubik:wght@400;500;700&display=swap">
<style>
/* block theme */
:root,:root[data-theme=light]{--ink:#3b2a1e;--paper:#a9d3f5;--surf:#d4d4d4;--line:#9a9a9a;--txt:#1d1d1d;--mut:#444;--blue:#38761f;--blued:#2b5c17;--red:#951818;--grn:#2c7420;--inbg:#f3f3f3;--inbd:#555;--redbg:#c4c4c4;--hi:#fff;--lo:#4a4a4a;--top:#5d9c3c}
:root[data-theme=dark]{--ink:#241a12;--paper:#141519;--surf:#2f3033;--line:#4c4d50;--txt:#f1f1f1;--mut:#c0c0c0;--blue:#3c8527;--blued:#479a30;--red:#ff9090;--grn:#7bda5f;--inbg:#101012;--inbd:#85868a;--redbg:#47484b;--hi:#707175;--lo:#0b0b0b}
body{font-family:'Rubik',system-ui,sans-serif}
h1,h3,.ph,.apphead b,.top b,.srv b{font-family:'Pixelify Sans',monospace!important;letter-spacing:0!important}
*{border-radius:0!important}
.panel,.box,#toast,#theme{border:4px solid;border-color:var(--hi) var(--lo) var(--lo) var(--hi)}
.box{border-top:16px solid var(--top)}
select,input,textarea{border:3px solid;border-color:var(--lo) var(--hi) var(--hi) var(--lo)}
button,.box a{border:3px solid;border-color:#fff6 #0008 #0008 #fff6;background:var(--blue);color:#fff}
button:active{border-color:#0008 #fff6 #fff6 #0008}
button.red{background:var(--redbg);color:var(--red)}
button.ghost{background:none;border-color:transparent;color:var(--mut)}
#theme{background:var(--surf);color:var(--txt)}
aside,.top{background:var(--ink);color:#f4eadf}
.nav{border:3px solid;border-color:#fff3 #0008 #0008 #fff3;background:#6b6b6b;color:#fff}
.nav:hover{background:#7d7d7d}.nav.on{background:var(--blue);border-color:#fff #fff #fff #fff}
.grp,.foot,.srv small,.foot a{color:#e3d2c1}
@media(min-width:821px){
.app{flex-direction:column}
aside{position:static;width:auto;height:auto;flex-direction:row;flex-wrap:wrap;align-items:center;gap:6px;padding:16px 150px 16px 24px;border-bottom:14px solid var(--top)}
.srv{width:auto;margin:0 14px 0 0}
.nav{width:auto;padding:7px 12px}
.grp{display:none}
.foot{margin:0 0 0 auto;gap:14px;padding:0}
main{width:100%;margin:0 auto;padding:32px 24px 70px}
}
</style></head>
<body><div class="box"><h1>Bot Dashboard</h1><p>Log in with Discord to manage the bot. Server admins only.</p>
<a href="/login">Login with Discord</a></div></body></html>"""

DENIED_HTML = LOGIN_HTML.replace("Log in with Discord to manage the bot. Server admins only.",
                                 "You need the Administrator permission in a server the bot is in.").replace(
    'href="/login">Login with Discord', 'href="/logout">Log out')

PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Bot Dashboard</title>
<script>try{document.documentElement.dataset.theme=localStorage.getItem('theme')||(matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light')}catch(e){}</script>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:wght@600;700&family=DM+Sans:wght@400;500;700&display=swap">
<style>
:root{--ink:#14213d;--paper:#eef1f6;--surf:#fff;--line:#dde2ec;--txt:#1b2438;--mut:#667089;--blue:#2f5bea;--blued:#2447c4;--amber:#f5a524;--red:#d93a3a;--grn:#1f9d6b;
--inbg:#fff;--inbd:#c9d0de;--redbd:#efc2c2;--redbg:#fff;--ph:#8f98ad;--pillbg:#fdf0d5;--pillfg:#8a5a00;--pillonbg:#d9f3e8;--pillonfg:#14724d;color-scheme:light}
:root[data-theme=dark]{--ink:#0b1020;--paper:#0f1424;--surf:#171d31;--line:#2a3350;--txt:#e6eaf6;--mut:#9aa6c4;--blue:#5b82ff;--blued:#4a6fe8;--amber:#f5a524;--red:#ff6b6b;--grn:#3ccf91;
--inbg:#0f1424;--inbd:#36416a;--redbd:#5a2a35;--redbg:transparent;--ph:#6f7a99;--pillbg:#3a2f12;--pillfg:#f5c76b;--pillonbg:#12382b;--pillonfg:#6fe0b0;color-scheme:dark}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--txt);font:15px/1.55 'DM Sans',system-ui,sans-serif}
h1,h3,.ph{font-family:'Bricolage Grotesque','DM Sans',system-ui,sans-serif}
:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
.app{display:flex;min-height:100vh}
aside{width:272px;flex:none;background:var(--ink);color:#c9d1e6;padding:18px 14px;display:flex;flex-direction:column;position:sticky;top:0;height:100vh;overflow:auto}
.srv{display:flex;gap:11px;align-items:center;width:100%;padding:10px;margin-bottom:16px;border-radius:12px;background:rgba(255,255,255,.07);color:#fff;text-align:left}
.srv:hover{background:rgba(255,255,255,.13)}.srv b{display:block;font-weight:600}.srv small{color:#9aa6c4}
.srv img,.ph{width:40px;height:40px;border-radius:12px;flex:none}
.ph{background:var(--blue);color:#fff;display:grid;place-items:center;font-weight:700;font-size:18px}
.grp{margin:16px 10px 4px;font-size:13px;color:#7f8bab}
.nav{display:block;width:100%;background:none;border-left:3px solid transparent;border-radius:0 9px 9px 0;color:inherit;text-align:left;padding:9px 12px;font-weight:400}
.nav:hover{background:rgba(255,255,255,.07);color:#fff}.nav.on{background:rgba(255,255,255,.12);color:#fff;border-left-color:var(--amber);font-weight:700}
.foot{margin-top:auto;padding:16px 10px 0;display:flex;justify-content:space-between;font-size:13px;color:#9aa6c4}.foot a{color:#c9d1e6}
main{flex:1;min-width:0;max-width:980px;padding:36px 44px 70px}
.ph2 h1,.hero h1{font-size:31px;line-height:1.15;letter-spacing:-.02em;margin:0 0 6px}.ph2 p,.hero p{margin:0 0 26px;color:var(--mut);max-width:64ch}
.hero{display:flex;gap:20px;align-items:center;margin-bottom:6px}.hero img,.hero .ph{width:80px;height:80px;border-radius:22px;font-size:34px}.hero p{margin:0}
.panel{background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:4px 22px;margin-bottom:20px}
.panel>h3{margin:18px 0 2px;font-size:18px;letter-spacing:-.01em}
.set{display:flex;gap:16px;align-items:center;justify-content:space-between;padding:15px 0;border-top:1px solid var(--line);flex-wrap:wrap}
.set:first-child,h3+.set{border-top:0}.set b{display:block;font-weight:700}.set small{display:block;color:var(--mut);font-size:13px}
.chk{display:flex;gap:13px;align-items:center}.dot{width:13px;height:13px;border-radius:50%;border:2px solid var(--amber);flex:none}.dot.ok{background:var(--grn);border-color:var(--grn)}
.done{color:var(--grn);font-weight:700}.who{display:flex;gap:14px;align-items:center}.who img,.who .ph{width:48px;height:48px;border-radius:14px}
select,input{background:var(--inbg);color:var(--txt);border:1px solid var(--inbd);border-radius:9px;padding:9px 11px;font:inherit;min-width:0;max-width:100%}
select{min-width:230px}input::placeholder,textarea::placeholder{color:var(--ph)}
button{background:var(--blue);color:#fff;border:0;border-radius:9px;padding:9px 16px;font:inherit;font-weight:700;cursor:pointer}button:hover{background:var(--blued)}
button.red{background:var(--redbg);color:var(--red);border:1px solid var(--redbd)}button.red:hover{background:var(--red);color:#fff}
button.ghost.red{border:0}
button.ghost{background:none;color:var(--mut);padding:4px 9px;font-weight:400}button.ghost:hover{background:var(--paper);color:var(--txt)}
.apphead{display:flex;gap:14px;align-items:center;padding:16px 0 12px;flex-wrap:wrap}.apphead .em{font-size:30px}.apphead>div{flex:1;min-width:180px}
.apphead b{font:700 18px 'Bricolage Grotesque',system-ui,sans-serif}.apphead small{display:block;color:var(--mut)}
.pill{font-size:13px;padding:3px 11px;border-radius:99px;background:var(--pillbg);color:var(--pillfg);font-weight:700}.pill.on{background:var(--pillonbg);color:var(--pillonfg)}
.q{display:flex;align-items:center;gap:6px;padding:9px 0;border-top:1px solid var(--line)}.q i{font-style:normal;width:26px;height:26px;border-radius:8px;background:var(--paper);display:grid;place-items:center;font-size:13px;color:var(--mut);flex:none}
.q span{flex:1;margin-left:4px}.empty{color:var(--mut);padding:14px 0}
.add{display:flex;gap:8px;padding:14px 0 16px;flex-wrap:wrap;border-top:1px solid var(--line)}.add input{flex:1;min-width:150px}
.pick{max-width:660px;margin:0 auto;padding:64px 22px}.pick h1{font-size:34px;letter-spacing:-.02em;margin:0 0 6px}.pick>p{color:var(--mut);margin:0 0 24px}.pick a{color:var(--mut)}
.msg{padding:14px 0;border-top:1px solid var(--line);display:flex;flex-direction:column;gap:8px}h3+.msg{border-top:0}.msg small{color:var(--mut)}.msg input{width:100%}
.msg .add{border:0;padding:0}textarea{width:100%;background:var(--inbg);color:var(--txt);border:1px solid var(--inbd);border-radius:9px;padding:10px 12px;font:inherit;resize:vertical;min-height:44px}
.add textarea{flex:1;min-width:150px}
#toast{position:fixed;right:22px;bottom:22px;z-index:60;background:var(--ink);border:1px solid var(--line);color:#fff;padding:11px 16px;border-radius:10px;border-left:4px solid var(--grn);opacity:0;transform:translateY(6px);transition:.18s;pointer-events:none}
#toast.on{opacity:1;transform:none}#toast.bad{border-left-color:var(--red)}
.q span{white-space:pre-wrap;overflow-wrap:anywhere}.q{align-items:flex-start}.q i{margin-top:2px}
.set small,.msg small{overflow-wrap:anywhere;white-space:pre-wrap}
#theme{position:fixed;top:12px;right:14px;z-index:40;background:var(--surf);color:var(--txt);border:1px solid var(--line);border-radius:99px;padding:6px 13px;font-weight:500;font-size:14px}
#theme:hover{background:var(--paper)}
.top,.veil{display:none}
@media(prefers-reduced-motion:reduce){*{transition:none!important}}
@media(max-width:820px){
.app{flex-direction:column}
.top{display:flex;align-items:center;gap:10px;position:sticky;top:0;z-index:30;background:var(--ink);color:#fff;padding:10px 14px;padding-right:110px}
.top button{background:rgba(255,255,255,.14);color:#fff;padding:8px 13px}.top button:hover{background:rgba(255,255,255,.24)}
.top b{font:700 17px 'Bricolage Grotesque',system-ui,sans-serif;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
aside{position:fixed;left:0;top:0;bottom:0;z-index:50;width:min(300px,84vw);height:100%;transform:translateX(-102%);visibility:hidden;
transition:transform .22s ease,visibility 0s linear .22s;box-shadow:none}
.app.open aside{transform:none;visibility:visible;transition:transform .22s ease,visibility 0s;box-shadow:6px 0 28px rgba(0,0,0,.35)}
.veil{position:fixed;inset:0;z-index:45;background:rgba(5,8,18,.55);opacity:0;pointer-events:none;transition:opacity .2s}
.veil{display:block}.app.open .veil{opacity:1;pointer-events:auto}
main{padding:22px 16px 60px}
.q{flex-wrap:wrap}.q span{flex:1 1 calc(100% - 40px)}.q button{margin-left:30px}.q button+button{margin-left:0}
#theme{top:9px;right:12px}
}
</style>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Pixelify+Sans:wght@500;700&family=Rubik:wght@400;500;700&display=swap">
<style>
/* block theme */
:root,:root[data-theme=light]{--ink:#3b2a1e;--paper:#a9d3f5;--surf:#d4d4d4;--line:#9a9a9a;--txt:#1d1d1d;--mut:#444;--blue:#38761f;--blued:#2b5c17;--red:#951818;--grn:#2c7420;--inbg:#f3f3f3;--inbd:#555;--redbg:#c4c4c4;--hi:#fff;--lo:#4a4a4a;--top:#5d9c3c}
:root[data-theme=dark]{--ink:#241a12;--paper:#141519;--surf:#2f3033;--line:#4c4d50;--txt:#f1f1f1;--mut:#c0c0c0;--blue:#3c8527;--blued:#479a30;--red:#ff9090;--grn:#7bda5f;--inbg:#101012;--inbd:#85868a;--redbg:#47484b;--hi:#707175;--lo:#0b0b0b}
body{font-family:'Rubik',system-ui,sans-serif}
h1,h3,.ph,.apphead b,.top b,.srv b{font-family:'Pixelify Sans',monospace!important;letter-spacing:0!important}
*{border-radius:0!important}
.panel,.box,#toast,#theme{border:4px solid;border-color:var(--hi) var(--lo) var(--lo) var(--hi)}
.box{border-top:16px solid var(--top)}
select,input,textarea{border:3px solid;border-color:var(--lo) var(--hi) var(--hi) var(--lo)}
button,.box a{border:3px solid;border-color:#fff6 #0008 #0008 #fff6;background:var(--blue);color:#fff}
button:active{border-color:#0008 #fff6 #fff6 #0008}
button.red{background:var(--redbg);color:var(--red)}
button.ghost{background:none;border-color:transparent;color:var(--mut)}
#theme{background:var(--surf);color:var(--txt)}
aside,.top{background:var(--ink);color:#f4eadf}
.nav{border:3px solid;border-color:#fff3 #0008 #0008 #fff3;background:#6b6b6b;color:#fff}
.nav:hover{background:#7d7d7d}.nav.on{background:var(--blue);border-color:#fff #fff #fff #fff}
.grp,.foot,.srv small,.foot a{color:#e3d2c1}
@media(min-width:821px){
.app{flex-direction:column}
aside{position:static;width:auto;height:auto;flex-direction:row;flex-wrap:wrap;align-items:center;gap:6px;padding:16px 150px 16px 24px;border-bottom:14px solid var(--top)}
.srv{width:auto;margin:0 14px 0 0}
.nav{width:auto;padding:7px 12px}
.grp{display:none}
.foot{margin:0 0 0 auto;gap:14px;padding:0}
main{width:100%;margin:0 auto;padding:32px 24px 70px}
}
</style></head><body><button id="theme" type="button"></button><div id="root"></div><div id="toast" role="status"></div>
<script>
const $=s=>document.querySelector(s);let S=null,L=null,G=sessionStorage.getItem('g')||'',P=location.hash.slice(1)||'overview',tt;
const themeBtn=$('#theme');
function setTheme(t,save){document.documentElement.dataset.theme=t;themeBtn.textContent=t==='dark'?'☀️ Light':'🌙 Dark';themeBtn.setAttribute('aria-label',t==='dark'?'Switch to light mode':'Switch to dark mode');
if(save)try{localStorage.setItem('theme',t)}catch(e){}}
themeBtn.onclick=()=>setTheme(document.documentElement.dataset.theme==='dark'?'light':'dark',1);setTheme(document.documentElement.dataset.theme||'light');
function el(t,p={},...k){const e=document.createElement(t);for(const[a,v]of Object.entries(p)){
if(a.startsWith('on'))e.addEventListener(a.slice(2),v);else if(a==='class')e.className=v;else e[a]=v}
for(const c of k.flat())e.append(c);return e}
function toast(m,bad){const t=$('#toast');t.textContent=m;t.className='on'+(bad?' bad':'');clearTimeout(tt);tt=setTimeout(()=>t.className='',2600)}
async function api(path,body){const u=path+(path.includes('?')?'&':'?')+'g='+encodeURIComponent(G);
const r=await fetch(u,{method:body?'POST':'GET',headers:{'Content-Type':'application/json','X-Requested-With':'dash'},body:body?JSON.stringify(body):undefined});
if(r.status===401){location.href='/';return}
const j=await r.json().catch(()=>({error:'Bad response'}));if(!r.ok)throw new Error(j.error||'Error');return j}
async function act(path,body){try{await api(path,body);toast('Saved');await load()}catch(e){toast(e.message,true)}}
const panel=(t,...k)=>el('section',{class:'panel'},t?el('h3',{textContent:t}):'',...k),
head=(t,s)=>el('header',{class:'ph2'},el('h1',{textContent:t}),el('p',{textContent:s})),
icon=(u,n)=>u?el('img',{src:u,alt:''}):el('div',{class:'ph',textContent:n[0]}),
plural=(n,w)=>n+' '+w+(n===1?'':'s'),
go=id=>{P=id;location.hash=id;render();scrollTo(0,0)};
const DESC={mod_logs:'Warns, kicks, bans and timeouts',member_logs:'Joins, leaves, role and nickname changes',message_logs:'Edited and deleted messages',
server_logs:'Channel, role and voice changes',status:'Online, sleeping and offline posts',
ticket_category:'The category where new tickets are created',ticket_logs:'Ticket opened and closed logs with transcripts',
applications:'Where finished applications go for staff to review'};
function pick(label,key,list,cur,role,hint){
const s=el('select',{ariaLabel:label,onchange:()=>act('/api/config',{key,value:s.value})},el('option',{value:'',textContent:'Not set'}));
for(const c of list)s.append(el('option',{value:c.id,textContent:role?'@'+c.name:(c.kind==='category'?'Category: ':'#')+c.name,selected:c.id===cur}));
return el('div',{class:'set'},el('div',{},el('b',{textContent:label}),hint?el('small',{textContent:hint}):''),s)}
function chans(keys){return S.kinds.filter(k=>keys.includes(k.key)).map(k=>pick(k.label,k.key,
S.channels.filter(c=>c.kind===(k.key==='ticket_category'?'category':'text')),S.config.channels[k.key]||'',0,DESC[k.key]))}
function addForm(fields,btn,fn){const ins=fields.map(f=>f.startsWith('Question')||f.startsWith('Description')?el('textarea',{placeholder:f,ariaLabel:f,rows:2}):el('input',{placeholder:f,ariaLabel:f}));
return el('div',{class:'add'},...ins,el('button',{textContent:btn,onclick:()=>fn(ins.map(i=>i.value))}))}
const hint=h=>h?el('small',{textContent:h}):'',
line=(label,val,h)=>{const i=el('input',{value:val||'',ariaLabel:label});return [el('div',{class:'msg'},el('b',{textContent:label}),hint(h),i),i]},
tog=(label,h,val)=>{const c=el('input',{type:'checkbox',checked:!!val,ariaLabel:label,style:'width:20px;height:20px'});return [el('div',{class:'set'},el('div',{},el('b',{textContent:label}),hint(h)),c),c]},
num=(label,h,val,min,max)=>{const i=el('input',{type:'number',value:val,min,max,ariaLabel:label,style:'width:100px'});return [el('div',{class:'set'},el('div',{},el('b',{textContent:label}),hint(h)),i),i]},
area=(label,val,rows,h)=>{const t=el('textarea',{value:val||'',rows,ariaLabel:label});return [el('div',{class:'msg'},el('b',{textContent:label}),hint(h),t),t]},
sel=(label,h,list,cur,role,multi)=>{const s=el('select',multi?{ariaLabel:label,multiple:true,size:6}:{ariaLabel:label});
if(!multi)s.append(el('option',{value:'',textContent:'Not set'}));
for(const c of list)s.append(el('option',{value:c.id,textContent:(role?'@':'#')+c.name,selected:multi?cur.includes(c.id):c.id===cur}));
return [el('div',{class:'set'},el('div',{},el('b',{textContent:label}),hint(h)),s),s]};
const NAV=[[0,[['overview','Overview']]],['Channels',[['logs','Logs'],['sessions','Server status']]],
['Community',[['roles','Roles'],['tickets','Tickets'],['apps','Applications']]],['Content',[['messages','Messages'],['announce','Announcements'],['welcome','Welcome'],['responses','Auto replies']]],
['Engagement',[['leveling','Leveling'],['starboard','Starboard'],['stickies','Sticky messages'],['schedules','Scheduled posts']]],
['Moderation',[['members','Members'],['automod','AutoMod'],['warns','Warnings']]]];
const PAGES={
overview(){const st=S.stats,n=ks=>ks.filter(k=>S.config.channels[k]).length;
const chk=(label,done,total,page)=>el('div',{class:'set'},el('div',{class:'chk'},el('i',{class:'dot'+(done===total?' ok':'')}),
el('div',{},el('b',{textContent:label}),el('small',{textContent:done+' of '+total+' set'}))),
done===total?el('span',{class:'done',textContent:'Done'}):el('button',{textContent:'Set up',onclick:()=>go(page)}));
return [el('div',{class:'hero'},icon(S.guild.icon,S.guild.name),el('div',{},el('h1',{textContent:S.guild.name}),
el('p',{textContent:plural(st.members,'member')+', '+plural(st.apps,'application')+' ('+st.open+' open), '+plural(st.tickets,'ticket category').replace('categorys','categories')+', '+
plural(st.warnings,'warning')+'.'}))),
panel('Setup checklist',chk('Staff and session roles',(S.config.staff_role?1:0)+(S.config.session_role?1:0),2,'roles'),
chk('Log channels',n(['mod_logs','member_logs','message_logs','server_logs']),4,'logs'),
chk('Server status',n(['status']),1,'sessions'),
chk('Tickets',n(['ticket_category','ticket_logs']),2,'tickets'),chk('Application submissions',n(['applications']),1,'apps')),
panel('Recent dashboard activity',...(S.audit.length?S.audit.map(x=>el('div',{class:'set'},el('b',{textContent:x.who+' '+x.what}),
el('small',{textContent:new Date(x.t*1000).toLocaleString()}))):[el('p',{class:'empty',textContent:'Nothing yet. Changes made here show up in this list.'})]))]},
logs(){return [head('Logs','Pick where each kind of log is posted. Leave one on Not set to turn it off.'),panel('',...chans(['mod_logs','member_logs','message_logs','server_logs']))]},
sessions(){return [head('Server status','A live status message and online, sleeping or offline alerts.'),panel('',...chans(['status']))]},
roles(){return [head('Roles','Staff can use staff commands and review applications. The ping role is pinged when the server comes online.'),
panel('',pick('Staff role','staff_role',S.roles,S.config.staff_role||'',1,'Can use staff commands'),
pick('Server ping role','session_role',S.roles,S.config.session_role||'',1,'Pinged when the server comes online'))]},
tickets(){const l=panel('Ticket categories');
for(const t of S.tickets)l.append(el('div',{class:'set'},el('div',{},el('b',{textContent:(t.emoji||'🎫')+' '+t.name}),t.description?el('small',{textContent:t.description}):''),
el('button',{class:'red',textContent:'Remove',onclick:()=>{if(confirm('Remove '+t.name+'?'))act('/api/tickets',{action:'remove',name:t.name})}})));
l.append(addForm(['Name','Emoji (optional)','Description (optional)'],'Add category',v=>act('/api/tickets',{action:'add',name:v[0],emoji:v[1],description:v[2]})));
return [head('Tickets','The ticket dropdown in Discord updates as soon as you change categories.'),panel('Channels',...chans(['ticket_category','ticket_logs'])),l]},
apps(){const out=[head('Applications','Members pick an application from the menu in Discord and answer in their DMs. The posted menu updates when you change anything here.'),
panel('Submissions',...chans(['applications']))];
for(const a of S.applications){const n=a.questions.length,qa=(i,x)=>act('/api/apps',Object.assign({name:a.name,index:i},x));
const box=panel('',el('div',{class:'apphead'},el('span',{class:'em',textContent:a.emoji||'📋'}),
el('div',{},el('b',{textContent:a.name}),el('small',{textContent:(a.description||'No description')+'. '+plural(n,'question')})),
el('span',{class:'pill'+(n?' on':''),textContent:n?'Open':'Needs questions'}),
el('button',{class:'ghost',textContent:'Edit details',onclick:()=>{const d=prompt('Description',a.description||'');if(d===null)return;
const e=prompt('Emoji',a.emoji||'📋');if(e===null)return;act('/api/apps',{action:'edit',name:a.name,description:d,emoji:e})}})));
if(!n)box.append(el('p',{class:'empty',textContent:'Add the first question below to open this application.'}));
a.questions.forEach((q,i)=>box.append(el('div',{class:'q'},el('i',{textContent:i+1}),el('span',{textContent:q}),
el('button',{class:'ghost',textContent:'Up',title:'Move up',onclick:()=>qa(i,{action:'moveq',dir:-1})}),
el('button',{class:'ghost',textContent:'Down',title:'Move down',onclick:()=>qa(i,{action:'moveq',dir:1})}),
el('button',{class:'ghost',textContent:'Edit',onclick:()=>{const t=prompt('Edit question',q);if(t!==null)qa(i,{action:'editq',question:t})}}),
el('button',{class:'ghost',textContent:'Remove',onclick:()=>qa(i,{action:'removeq'})}))));
box.append(addForm(['Question'],'Add question',v=>act('/api/apps',{action:'addq',name:a.name,question:v[0]})));
box.append(el('div',{class:'add'},el('button',{class:'red',textContent:'Delete this application',onclick:()=>{if(confirm('Delete '+a.name+'?'))act('/api/apps',{action:'remove',name:a.name})}})));
out.push(box)}
out.push(panel('New application',addForm(['Name','Emoji (optional)','Description (optional)'],'Create application',v=>act('/api/apps',{action:'add',name:v[0],emoji:v[1],description:v[2]}))));
return out},
leveling(){const l=S.leveling,tx=S.channels.filter(c=>c.kind==='text');
const[a1,on]=tog('Leveling','Members earn XP by chatting',l.enabled),[a2,ch]=sel('Level-up channel','Not set means the channel where they chatted',tx,l.channel||''),
[a3,ms]=area('Level-up message',l.message,2,'Placeholders: {user} {name} {level}'),[a4,mi]=num('Least XP per message','',l.xp_min,1,100),[a5,ma]=num('Most XP per message','',l.xp_max,1,100),
[a6,cd]=num('Seconds between XP gains','Chatting faster than this earns nothing extra',l.cooldown,10,600);
const rw=panel('Level rewards'),lv=el('input',{type:'number',min:1,max:200,placeholder:'Level',ariaLabel:'Level',style:'width:100px'}),
rs=el('select',{ariaLabel:'Role'},...S.roles.map(r=>el('option',{value:r.id,textContent:'@'+r.name})));
for(const r of l.rewards)rw.append(el('div',{class:'set'},el('b',{textContent:'Level '+r.level+' gives @'+(S.roles.find(x=>x.id===r.role)||{name:'(deleted role)'}).name}),
el('button',{class:'red',textContent:'Remove',onclick:()=>act('/api/leveling',{action:'reward_remove',level:r.level})})));
rw.append(el('div',{class:'add'},lv,rs,el('button',{textContent:'Add reward',onclick:()=>act('/api/leveling',{action:'reward_add',level:lv.value,role:rs.value})})));
const lb=panel('Top 10');if(!S.leaderboard.length)lb.append(el('p',{class:'empty',textContent:'Nobody has earned XP yet.'}));
S.leaderboard.forEach((u,i)=>lb.append(el('div',{class:'set'},el('div',{},el('b',{textContent:(i+1)+'. '+u.name}),hint('Level '+u.level+', '+u.xp+' XP')),
el('button',{class:'red',textContent:'Reset',onclick:()=>{if(confirm('Reset '+u.name+'?'))act('/api/leveling',{action:'reset',id:u.id})}}))));
return [head('Leveling','Members earn XP by chatting. In Discord they can use /rank and /leaderboard.'),panel('Settings',a1,a2,a3,a4,a5,a6),
el('div',{style:'margin-bottom:20px'},el('button',{textContent:'Save settings',onclick:()=>act('/api/leveling',{action:'save',enabled:on.checked,channel:ch.value,message:ms.value,
xp_min:mi.value,xp_max:ma.value,cooldown:cd.value})})),rw,lb]},
starboard(){const s=S.starboard;const[a1,on]=tog('Starboard','Popular messages are copied to the starboard channel',s.enabled),
[a2,ch]=sel('Starboard channel','',S.channels.filter(c=>c.kind==='text'),s.channel||''),[a3,th]=num('Reactions needed','Not counting the author',s.threshold,1,20),
[a4,em]=line('Emoji',s.emoji,'Members react with this emoji');
return [head('Starboard','Highlight the best messages. When enough members react with the emoji, the message is posted in the starboard channel.'),panel('',a1,a2,a3,a4),
el('button',{textContent:'Save settings',onclick:()=>act('/api/starboard',{enabled:on.checked,channel:ch.value,threshold:th.value,emoji:em.value})})]},
stickies(){const box=panel('Sticky messages');if(!S.stickies.length)box.append(el('p',{class:'empty',textContent:'No sticky messages yet.'}));
for(const s of S.stickies)box.append(el('div',{class:'set'},el('div',{},el('b',{textContent:'#'+s.name}),hint(s.text)),
el('button',{class:'red',textContent:'Remove',onclick:()=>act('/api/stickies',{action:'remove',channel:s.channel})})));
const[c1,ch]=sel('Channel','',S.channels.filter(c=>c.kind==='text'),''),[c2,tx]=area('Message','',4,'Reposted at the bottom of the channel after every new message.');
return [head('Sticky messages','A message that stays at the bottom of a channel.'),box,panel('Add a sticky message',c1,c2,
el('div',{class:'add',style:'border:0'},el('button',{textContent:'Add sticky message',onclick:()=>act('/api/stickies',{action:'add',channel:ch.value,text:tx.value})})))]},
schedules(){const box=panel('Scheduled posts');if(!S.schedules.length)box.append(el('p',{class:'empty',textContent:'No scheduled posts yet.'}));
S.schedules.forEach((x,i)=>box.append(el('div',{class:'set'},el('div',{},el('b',{textContent:(x.title||'Announcement')+', every '+x.every+' minutes'}),
hint('#'+((S.channels.find(c=>c.id===x.channel)||{}).name||'deleted')+': '+x.text)),el('button',{class:'red',textContent:'Remove',onclick:()=>act('/api/schedules',{action:'remove',index:i})}))));
const[c1,ch]=sel('Channel','',S.channels.filter(c=>c.kind==='text'),''),[c2,ti]=line('Title (optional)',''),[c3,tx]=area('Message','',4,''),[c4,ev]=num('Repeat every (minutes)','Between 5 and 10080. The first post goes out after one interval.',60,5,10080);
return [head('Scheduled posts','Announcements the bot posts again and again, like reminders or server tips.'),box,panel('New scheduled post',c1,c2,c3,c4,
el('div',{class:'add',style:'border:0'},el('button',{textContent:'Add scheduled post',onclick:()=>act('/api/schedules',{action:'add',channel:ch.value,title:ti.value,text:tx.value,every:ev.value})})))]},
welcome(){const w=S.welcome,tx=S.channels.filter(c=>c.kind==='text');
const[a1,on]=tog('Welcome messages','Post a message when someone joins',w.enabled),[a2,wc]=sel('Welcome channel','',tx,w.channel||''),[a3,ti]=line('Title',w.title),
[a4,te]=area('Message',w.text,4,'Placeholders: {user} {name} {server} {count}'),[a5,dm]=area('Private message (DM)',w.dm,3,'Sent to the new member. Leave empty to send none. Same placeholders.'),
[b1,gon]=tog('Goodbye messages','Post a message when someone leaves',w.goodbye_enabled),[b2,gc]=sel('Goodbye channel','',tx,w.goodbye_channel||''),
[b3,gt]=area('Goodbye message',w.goodbye_text,3,'Placeholders: {name} {server} {count}'),[c1,ar]=sel('Roles for new members','Given to everyone who joins. Hold Ctrl to pick several.',S.roles,w.autoroles,1,1);
return [head('Welcome and autoroles','Greet new members, say goodbye, and give roles automatically.'),panel('Welcome',a1,a2,a3,a4,a5),panel('Goodbye',b1,b2,b3),panel('Autoroles',c1),
el('button',{textContent:'Save changes',onclick:()=>act('/api/welcome',{enabled:on.checked,channel:wc.value,title:ti.value,text:te.value,dm:dm.value,goodbye_enabled:gon.checked,
goodbye_channel:gc.value,goodbye_text:gt.value,autoroles:[...ar.selectedOptions].map(o=>o.value)})})]},
automod(){const a=S.automod;
const[r1,on]=tog('Turn on AutoMod','Checks every message in the server',a.enabled),[r2,inv]=tog('Block Discord invites','Deletes messages with server invite links',a.invites),
[r3,lk]=tog('Block links','Deletes messages with any link except allowed domains',a.links),[r4,dom]=area('Allowed domains',a.allowed_domains.join('\n'),3,'One per line, like youtube.com. Used when links are blocked.'),
[r5,wd]=area('Banned words',a.words.join('\n'),4,'One per line. Matches inside messages.'),[r6,sp]=tog('Anti-spam','Too many messages in a short time',a.spam),
[r7,sm]=num('Messages allowed','',a.spam_msgs,2,20),[r8,ss]=num('Within this many seconds','',a.spam_secs,2,60),
[r9,mn]=num('Mass mention limit','Mentions in one message that count as spam. 0 turns it off',a.mentions,0,20),
[r10,tm]=num('Timeout minutes','Used by the time out action',a.timeout_min,1,1440),[r11,ig]=tog('Ignore staff','Staff are never checked',a.ignore_staff);
const ac=el('select',{ariaLabel:'Action'},...[['delete','Delete the message'],['warn','Delete and warn'],['timeout','Delete, warn and time out']].map(([v,t])=>el('option',{value:v,textContent:t,selected:v===a.action})));
return [head('AutoMod','Catches invites, links, banned words, spam and mass mentions. Every catch is logged in your mod logs.'),panel('Rules',r1,r2,r3,r4,r5,r6,r7,r8,r9),
panel('When a rule is broken',el('div',{class:'set'},el('div',{},el('b',{textContent:'Action'}),hint('Warnings from AutoMod show in the Warnings page.')),ac),r10,r11),
el('button',{textContent:'Save changes',onclick:()=>act('/api/automod',{enabled:on.checked,invites:inv.checked,links:lk.checked,allowed_domains:dom.value,words:wd.value,
spam:sp.checked,spam_msgs:sm.value,spam_secs:ss.value,mentions:mn.value,action:ac.value,timeout_min:tm.value,ignore_staff:ig.checked})})]},
responses(){const box=panel('Your auto replies');if(!S.responses.length)box.append(el('p',{class:'empty',textContent:'No auto replies yet. Add one below, for example the trigger "ip" with the server code as the reply.'}));
S.responses.forEach((r,i)=>box.append(el('div',{class:'set'},el('div',{},el('b',{textContent:'"'+r.trigger+'"'+(r.exact?' (whole message)':' (anywhere in a message)')}),hint(r.reply)),
el('button',{class:'red',textContent:'Remove',onclick:()=>act('/api/responses',{action:'remove',index:i})}))));
const t=el('input',{placeholder:'Trigger, like !rules',ariaLabel:'Trigger'}),rp=el('textarea',{placeholder:'Reply. Placeholders: {user} {name} {server}',ariaLabel:'Reply',rows:2}),
ex=el('input',{type:'checkbox',ariaLabel:'Whole message only'});
box.append(el('div',{class:'add'},t,rp,el('label',{},ex,' Whole message only'),el('button',{textContent:'Add auto reply',onclick:()=>act('/api/responses',{action:'add',trigger:t.value,reply:rp.value,exact:ex.checked})})));
return [head('Auto replies','The bot answers automatically when a message contains a trigger word.'),box]},
members(){const out=el('div'),q=el('input',{placeholder:'Search by name or ID',ariaLabel:'Search members',style:'flex:1;min-width:200px'});
const ask=(m,action)=>{const reason=prompt(action+' '+m.name+'. Reason?','');if(reason===null)return;let minutes=0;
if(action==='timeout'){minutes=prompt('How many minutes?','10');if(minutes===null)return}act('/api/mod',{action,id:m.id,reason,minutes})};
const find=async()=>{try{const r=await api('/api/members?q='+encodeURIComponent(q.value));
out.replaceChildren(...(r.members.length?r.members.map(m=>el('div',{class:'set'},el('div',{},el('b',{textContent:m.name}),hint(m.tag+', '+m.id)),
el('div',{class:'add',style:'border:0;padding:0'},...['warn','timeout','kick','ban'].map(a=>el('button',{class:a==='warn'||a==='timeout'?'':'red',
textContent:a[0].toUpperCase()+a.slice(1),onclick:()=>ask(m,a)}))))):[el('p',{class:'empty',textContent:'No members found. Type at least 2 letters.'})]))}catch(e){toast(e.message,true)}};
q.addEventListener('keydown',e=>{if(e.key==='Enter')find()});
return [head('Members','Search for a member, then warn, time out, kick or ban them. Every action is logged with a case number.'),
panel('',el('div',{class:'add',style:'border:0'},q,el('button',{textContent:'Search',onclick:find})),out)]},
messages(){const out=[head('Messages','Change the text the bot posts. Use the placeholders shown under each message. Reset puts the original text back.')];
for(const g of ['Tickets','Applications','Server']){const box=panel(g);
for(const[k,v]of Object.entries(S.catalog).filter(([k,v])=>v.group===g)){const cur=S.texts[k]||{},txt=cur.description||v.description;
const ti=v.title!==null?el('input',{value:cur.title||v.title,ariaLabel:v.label+' title'}):'';
const ta=el('textarea',{value:txt,rows:Math.min(10,txt.split('\n').length+1),ariaLabel:v.label});
box.append(el('div',{class:'msg'},el('b',{textContent:v.label}),el('small',{textContent:v.help+(v.vars?' Placeholders: '+v.vars:'')}),ti,ta,
el('div',{class:'add'},el('button',{textContent:'Save',onclick:()=>act('/api/texts',{key:k,title:ti?ti.value:'',description:ta.value})}),
el('button',{class:'ghost',textContent:'Reset to default',onclick:()=>act('/api/texts',{key:k,reset:1})}))))}
out.push(box)}
const w=panel('Welcome message per ticket category');
w.append(el('p',{class:'sub',textContent:'Give one category its own welcome text. Leave it empty to use the default. Placeholders: {user} {type} {number} {server}'}));
for(const t of S.tickets){const ta=el('textarea',{value:t.welcome||'',rows:4,placeholder:'Uses the default welcome message',ariaLabel:t.name+' welcome'});
w.append(el('div',{class:'msg'},el('b',{textContent:(t.emoji||'🎫')+' '+t.name}),ta,
el('div',{class:'add'},el('button',{textContent:'Save',onclick:()=>act('/api/tickets',{action:'welcome',name:t.name,welcome:ta.value})}))))}
out.push(w);return out},
announce(){const ch=el('select',{ariaLabel:'Channel'},...S.channels.filter(c=>c.kind==='text').map(c=>el('option',{value:c.id,textContent:'#'+c.name})));
const rl=el('select',{ariaLabel:'Ping role'},el('option',{value:'',textContent:'No ping'}),...S.roles.map(r=>el('option',{value:r.id,textContent:'@'+r.name})));
const ti=el('input',{placeholder:'Title',ariaLabel:'Title'}),co=el('input',{value:'#5865F2',ariaLabel:'Color hex code',maxLength:7,style:'max-width:120px'}),
ta=el('textarea',{rows:8,placeholder:'Message. You can use **bold**, *italic* and > quotes.',ariaLabel:'Message'});
return [head('Announcements','Send an embed to any channel, with an optional role ping.'),panel('',el('div',{class:'msg'},el('div',{class:'add'},ch,rl,co),ti,ta,
el('div',{class:'add'},el('button',{textContent:'Send embed',onclick:async()=>{try{await api('/api/send',{channel:ch.value,role:rl.value,title:ti.value,
description:ta.value,color:co.value});toast('Sent');ti.value='';ta.value=''}catch(e){toast(e.message,true)}}}))))]},
warns(){const c=panel('');if(!S.warnings.length)c.append(el('p',{class:'empty',textContent:'No warnings in this server. Members show up here after staff use /warn.'}));
for(const w of S.warnings)c.append(el('div',{class:'set'},el('div',{},el('b',{textContent:w.name+', '+plural(w.count,'warning')}),el('small',{textContent:'Latest: '+w.last})),
el('button',{class:'red',textContent:'Clear warnings',onclick:()=>{if(confirm('Clear warnings for '+w.name+'?'))act('/api/warnings',{action:'clear',id:w.id})}})));
return [head('Warnings','Members with warnings in this server.'),c]}};
function picker(){const c=panel('');
for(const s of L.guilds)c.append(el('div',{class:'set'},el('div',{class:'who'},icon(s.icon,s.name),el('div',{},el('b',{textContent:s.name}),el('small',{textContent:plural(s.members,'member')}))),
el('button',{textContent:'Manage',onclick:()=>{G=s.id;sessionStorage.setItem('g',G);load()}})));
if(!L.guilds.length)c.append(el('p',{class:'empty',textContent:'No servers found. You need the Administrator permission in a server the bot is in.'}));
$('#root').replaceChildren(el('div',{class:'pick'},el('h1',{textContent:'Which server?'}),
el('p',{textContent:'Logged in as '+L.user+'. Every server has its own separate settings.'}),c,el('a',{href:'/logout',textContent:'Log out'})))}
function render(){if(!G||!S)return picker();if(!PAGES[P])P='overview';
const nav=[];for(const[g,items]of NAV){if(g)nav.push(el('div',{class:'grp',textContent:g}));
for(const[id,lb]of items)nav.push(el('button',{class:'nav'+(id===P?' on':''),textContent:lb,onclick:()=>go(id)}))}
const side=el('aside',{},el('button',{class:'srv',title:'Switch server',onclick:()=>{G='';S=null;sessionStorage.removeItem('g');render()}},
icon(S.guild.icon,S.guild.name),el('span',{},el('b',{textContent:S.guild.name}),el('small',{textContent:'Switch server'}))),...nav,
el('div',{class:'foot'},el('span',{textContent:L.user}),el('a',{href:'/logout',textContent:'Log out'})));
const app=el('div',{class:'app'}),setOpen=o=>{app.classList.toggle('open',o);menu.setAttribute('aria-expanded',o)},
menu=el('button',{type:'button',textContent:'☰ Menu',ariaLabel:'Open menu',ariaExpanded:'false',onclick:()=>setOpen(!app.classList.contains('open'))});
const label=(NAV.flatMap(([,i])=>i).find(([id])=>id===P)||[0,'Dashboard'])[1];
app.append(el('div',{class:'top'},menu,el('b',{textContent:label})),el('div',{class:'veil',onclick:()=>setOpen(false)}),side,el('main',{},...PAGES[P]()));
$('#root').replaceChildren(app)}
addEventListener('keydown',e=>{if(e.key==='Escape'){const a=$('.app.open');if(a){a.classList.remove('open');const m=a.querySelector('.top button');if(m){m.setAttribute('aria-expanded','false');m.focus()}}}});
async function load(){try{L=await api('/api/guilds');if(G&&!L.guilds.some(s=>s.id===G)){G='';sessionStorage.removeItem('g')}
S=G?await api('/api/state'):null;render()}catch(e){toast(e.message,true)}}
load();
</script></body></html>"""


def register(app, bot, data, save_data, kinds, refresh_apps, refresh_tickets, set_guild, dash_mod, level_of):
    """Add the dashboard pages and API to the bot's web server."""

    def current_user(request):
        s = SESSIONS.get(request.cookies.get("sid", ""))
        return s if s and s["exp"] > time.time() else None

    def guilds_for(user_id):
        return [g for g in bot.guilds
                if (m := g.get_member(user_id)) and m.guild_permissions.administrator]

    def cookie(resp, name, value, age):
        resp.set_cookie(name, value, max_age=age, httponly=True, secure=SECURE, samesite="Lax")

    def guarded(handler):
        async def wrapper(request):
            user = current_user(request)
            if not user:
                return web.json_response({"error": "Please log in again."}, status=401)
            guild = next((g for g in guilds_for(user["id"]) if str(g.id) == request.query.get("g")), None)
            if not guild:
                return web.json_response({"error": "Pick a server first."}, status=403)
            set_guild(guild.id)  # everything below reads/writes THIS server's settings
            if request.method == "POST" and request.headers.get("X-Requested-With") != "dash":
                return web.json_response({"error": "Bad request."}, status=403)
            try:
                resp = await handler(request, user, guild)
                if request.method == "POST" and handler.__name__ in AUDIT:
                    data["audit"].append({"who": user["name"], "what": AUDIT[handler.__name__], "t": int(time.time())})
                    del data["audit"][:-40]
                    save_data()
                return resp
            except (ValueError, TypeError, KeyError) as ex:
                return web.json_response({"error": str(ex) or "Invalid input."}, status=400)
            except discord.HTTPException as ex:
                return web.json_response({"error": f"Discord error: {ex}"}, status=400)
        return wrapper

    def to_id(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            raise ValueError("Invalid selection.")

    # ----- login / logout -----
    async def index(request):
        user = current_user(request)
        if not user:
            return page(LOGIN_HTML)
        return page(PAGE if guilds_for(user["id"]) else DENIED_HTML)

    async def login(request):
        state = secrets.token_urlsafe(16)
        url = "https://discord.com/oauth2/authorize?" + urlencode({
            "client_id": CLIENT_ID, "redirect_uri": BASE_URL + "/callback",
            "response_type": "code", "scope": "identify", "state": state})
        resp = web.HTTPFound(url)
        cookie(resp, "oauth_state", state, 600)
        raise resp

    async def callback(request):
        code = request.query.get("code")
        if not code or request.query.get("state") != request.cookies.get("oauth_state"):
            return web.Response(text="Login failed. Go back and try again.", status=400)
        async with bot.http_session.post(API + "/oauth2/token", data={
                "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "authorization_code",
                "code": code, "redirect_uri": BASE_URL + "/callback"}) as r:
            if r.status != 200:
                return web.Response(text="Discord rejected the login. Check the redirect URL in the developer portal.",
                                    status=400)
            token = (await r.json())["access_token"]
        async with bot.http_session.get(API + "/users/@me", headers={"Authorization": f"Bearer {token}"}) as r:
            me = await r.json()
        for sid in [k for k, v in SESSIONS.items() if v["exp"] < time.time()]:
            SESSIONS.pop(sid, None)
        sid = secrets.token_urlsafe(32)
        SESSIONS[sid] = {"id": int(me["id"]), "name": me.get("global_name") or me["username"],
                         "exp": time.time() + SESSION_TTL}
        resp = web.HTTPFound("/")
        cookie(resp, "sid", sid, SESSION_TTL)
        resp.del_cookie("oauth_state")
        raise resp

    async def logout(request):
        SESSIONS.pop(request.cookies.get("sid", ""), None)
        resp = web.HTTPFound("/")
        resp.del_cookie("sid")
        raise resp

    # ----- API -----
    def warning_list(guild):
        out = []
        for key, items in data["warnings"].items():
            gid, _, uid = key.partition(":")
            if gid == str(guild.id) and items:
                m = guild.get_member(int(uid))
                out.append({"id": uid, "name": m.display_name if m else uid, "count": len(items),
                            "last": str(items[-1].get("reason", ""))[:80]})
        return sorted(out, key=lambda w: -w["count"])

    @guarded
    async def state(request, user, guild):
        chans = sorted(
            ({"id": str(c.id), "name": c.name,
              "kind": "category" if isinstance(c, discord.CategoryChannel) else "text"}
             for c in guild.channels if isinstance(c, (discord.TextChannel, discord.CategoryChannel))),
            key=lambda c: c["name"].lower())
        roles = [{"id": str(r.id), "name": r.name} for r in reversed(guild.roles)
                 if not r.is_default() and not r.managed]
        return web.json_response({
            "user": user["name"],
            "guild": {"name": guild.name, "icon": guild.icon.url if guild.icon else None},
            "channels": chans, "roles": roles,
            "kinds": [{"label": n.split(" (")[0], "key": v} for n, v in kinds],
            "config": {"channels": {k: str(v) for k, v in data["channels"].items()},
                       "staff_role": str(data["staff_role"]) if data["staff_role"] else None,
                       "session_role": str(data["session_role"]) if data["session_role"] else None},
            "applications": data["applications"], "tickets": data["ticket_types"],
            "stats": {"members": guild.member_count, "apps": len(data["applications"]),
                      "open": sum(1 for a in data["applications"] if a["questions"]),
                      "tickets": len(data["ticket_types"]),
                      "warnings": sum(len(v) for k, v in data["warnings"].items() if k.startswith(f"{guild.id}:"))},
            "warnings": warning_list(guild), "texts": dict(data["texts"]), "catalog": TEXTS,
            "welcome": {**data["welcome"], "channel": str(data["welcome"]["channel"] or "") or None,
                        "goodbye_channel": str(data["welcome"]["goodbye_channel"] or "") or None,
                        "autoroles": [str(i) for i in data["welcome"]["autoroles"]]},
            "automod": data["automod"], "responses": data["responses"], "audit": data["audit"][-12:][::-1],
            "leveling": {**data["leveling"], "channel": str(data["leveling"]["channel"] or "") or None,
                         "rewards": [{"level": int(k), "role": str(v)} for k, v in
                                     sorted(data["leveling"]["rewards"].items(), key=lambda kv: int(kv[0]))]},
            "leaderboard": [{"id": uid, "xp": xp, "level": level_of(xp)[0],
                             "name": (guild.get_member(int(uid)).display_name if guild.get_member(int(uid)) else uid)}
                            for uid, xp in sorted(data["xp"].items(), key=lambda kv: -kv[1])[:10]],
            "starboard": {**data["starboard"], "channel": str(data["starboard"]["channel"] or "") or None, "posted": {}},
            "stickies": [{"channel": k, "text": v["text"], "name": getattr(guild.get_channel(int(k)), "name", k)}
                         for k, v in data["stickies"].items()],
            "schedules": [{**x, "channel": str(x["channel"])} for x in data["schedules"]]})

    @guarded
    async def config(request, user, guild):
        body = await request.json()
        key, value = body.get("key"), body.get("value")
        if key in ("staff_role", "session_role"):
            if value:
                role = guild.get_role(to_id(value))
                if role is None:
                    raise ValueError("That role doesn't exist.")
                data[key] = role.id
            else:
                data[key] = None
        elif key in {v for _, v in kinds}:
            if value:
                ch = guild.get_channel(to_id(value))
                if ch is None:
                    raise ValueError("That channel doesn't exist.")
                if key == "ticket_category" and not isinstance(ch, discord.CategoryChannel):
                    raise ValueError("Pick a category for tickets.")
                data["channels"][key] = ch.id
            else:
                data["channels"].pop(key, None)
        else:
            raise ValueError("Unknown setting.")
        save_data()
        return web.json_response({"ok": True})

    def clean_emoji(text, default):
        emoji = str(text or "").strip()[:8]
        if emoji and any(c.isascii() and c.isalnum() for c in emoji):
            raise ValueError("Use a normal emoji like 👮 (not text).")
        return emoji or default

    @guarded
    async def apps(request, user, guild):
        b = await request.json()
        act, name = b.get("action"), str(b.get("name") or "").strip()[:100]
        found = next((a for a in data["applications"] if a["name"] == name), None)
        if act == "add":
            if not name:
                raise ValueError("Give the application a name.")
            if found or any(a["name"].lower() == name.lower() for a in data["applications"]):
                raise ValueError("An application with that name already exists.")
            if len(data["applications"]) >= 25:
                raise ValueError("Maximum of 25 applications.")
            data["applications"].append({"name": name, "emoji": clean_emoji(b.get("emoji"), "📋"),
                                         "description": str(b.get("description") or "").strip(),
                                         "questions": []})
        elif found is None:
            raise ValueError("That application doesn't exist.")
        elif act == "remove":
            data["applications"].remove(found)
        elif act == "addq":
            q = str(b.get("question") or "").strip()
            if not q:
                raise ValueError("Type a question first.")
            found["questions"].append(q)
        elif act == "edit":
            found["emoji"] = clean_emoji(b.get("emoji"), "📋")
            found["description"] = str(b.get("description") or "").strip()
        elif act == "editq":
            idx, q = to_id(b.get("index")), str(b.get("question") or "").strip()
            if not 0 <= idx < len(found["questions"]) or not q:
                raise ValueError("Type the new question.")
            found["questions"][idx] = q
        elif act == "moveq":
            idx, to = to_id(b.get("index")), to_id(b.get("index")) + to_id(b.get("dir"))
            if not (0 <= idx < len(found["questions"]) and 0 <= to < len(found["questions"])):
                raise ValueError("Can't move it further.")
            qs = found["questions"]
            qs[idx], qs[to] = qs[to], qs[idx]
        elif act == "removeq":
            idx = to_id(b.get("index"))
            if not 0 <= idx < len(found["questions"]):
                raise ValueError("That question doesn't exist.")
            found["questions"].pop(idx)
        else:
            raise ValueError("Unknown action.")
        save_data()
        await refresh_apps()
        return web.json_response({"ok": True})

    @guarded
    async def tickets(request, user, guild):
        b = await request.json()
        act, name = b.get("action"), str(b.get("name") or "").strip()[:100]
        if act == "add":
            if not name:
                raise ValueError("Give the category a name.")
            if any(t["name"].lower() == name.lower() for t in data["ticket_types"]):
                raise ValueError("A category with that name already exists.")
            if len(data["ticket_types"]) >= 25:
                raise ValueError("Maximum of 25 categories.")
            data["ticket_types"].append({"name": name, "emoji": clean_emoji(b.get("emoji"), "🎫"),
                                         "description": str(b.get("description") or "").strip(),
                                         "category_id": None})
        elif act == "remove":
            data["ticket_types"] = [t for t in data["ticket_types"] if t["name"] != name]
        elif act == "welcome":
            t = next((t for t in data["ticket_types"] if t["name"] == name), None)
            if t is None:
                raise ValueError("That category doesn't exist.")
            t["welcome"] = str(b.get("welcome") or "").strip()
        else:
            raise ValueError("Unknown action.")
        save_data()
        await refresh_tickets()
        return web.json_response({"ok": True})

    @guarded
    async def warnings(request, user, guild):
        b = await request.json()
        if b.get("action") != "clear":
            raise ValueError("Unknown action.")
        data["warnings"].pop(f"{guild.id}:{to_id(b.get('id'))}", None)
        save_data()
        return web.json_response({"ok": True})

    async def guild_list(request):
        user = current_user(request)
        if not user:
            return web.json_response({"error": "Please log in again."}, status=401)
        return web.json_response({"user": user["name"], "guilds": [
            {"id": str(g.id), "name": g.name, "icon": g.icon.url if g.icon else None,
             "members": g.member_count} for g in guilds_for(user["id"])]})

    @guarded
    async def texts(request, user, guild):
        b = await request.json()
        key = b.get("key")
        if key not in TEXTS:
            raise ValueError("Unknown message.")
        if b.get("reset"):
            data["texts"].pop(key, None)
        else:
            entry = {"description": str(b.get("description") or "").strip()}
            if TEXTS[key]["title"] is not None:
                entry["title"] = str(b.get("title") or "").strip()
            data["texts"][key] = {k: v for k, v in entry.items() if v}
        save_data()
        if key == "ticket_menu":
            await refresh_tickets()
        elif key.startswith("app_"):
            await refresh_apps()
        return web.json_response({"ok": True})

    @guarded
    async def send(request, user, guild):
        b = await request.json()
        ch = guild.get_channel(to_id(b.get("channel")))
        if not isinstance(ch, discord.TextChannel):
            raise ValueError("Pick a text channel.")
        title, desc = str(b.get("title") or "").strip(), str(b.get("description") or "").strip()
        if not (title or desc):
            raise ValueError("Write a title or a message first.")
        try:
            color = int(str(b.get("color") or "5865f2").lstrip("#"), 16)
            if not 0 <= color <= 0xFFFFFF:
                raise ValueError
        except ValueError:
            raise ValueError("Color must be a hex code like #5865F2.")
        role = guild.get_role(to_id(b["role"])) if b.get("role") else None
        allowed = discord.AllowedMentions(roles=[role] if role else False, users=False, everyone=False)
        parts = split_text(desc, 4000) or [None]  # long announcements are split over several embeds
        for n, part in enumerate(parts):
            await ch.send(content=role.mention if role and n == 0 else None,
                          embed=discord.Embed(title=(title or None) if n == 0 else None, description=part, color=color),
                          allowed_mentions=allowed)
        return web.json_response({"ok": True})

    def split_text(text, size):
        """Cut text into pieces of at most `size` characters, preferably at line breaks."""
        out = []
        while len(text) > size:
            cut = text.rfind("\n", 0, size)
            cut = cut if cut > size // 2 else size
            out.append(text[:cut].rstrip())
            text = text[cut:].lstrip("\n")
        if text.strip():
            out.append(text)
        return out

    def chan_id(guild, value):
        if not value:
            return None
        ch = guild.get_channel(to_id(value))
        if not isinstance(ch, discord.TextChannel):
            raise ValueError("Pick a text channel.")
        return ch.id

    @guarded
    async def welcome(request, user, guild):
        b, w = await request.json(), data["welcome"]
        for k in ("enabled", "goodbye_enabled"):
            if k in b:
                w[k] = bool(b[k])
        for k in ("title", "text", "dm", "goodbye_text"):
            if k in b:
                w[k] = str(b[k]).strip()
        for k in ("channel", "goodbye_channel"):
            if k in b:
                w[k] = chan_id(guild, b[k])
        if "autoroles" in b:
            ids = [to_id(x) for x in b["autoroles"]][:10]
            if any(guild.get_role(i) is None for i in ids):
                raise ValueError("One of those roles doesn't exist.")
            w["autoroles"] = ids
        save_data()
        return web.json_response({"ok": True})

    def word_list(text):
        return list(dict.fromkeys(w.strip().lower() for w in re.split(r"[,\n]", str(text)) if w.strip()))

    @guarded
    async def automod(request, user, guild):
        b, a = await request.json(), data["automod"]
        for k in ("enabled", "invites", "links", "spam", "ignore_staff"):
            if k in b:
                a[k] = bool(b[k])
        for k, lo, hi in (("spam_msgs", 2, 20), ("spam_secs", 2, 60), ("mentions", 0, 20), ("timeout_min", 1, 1440)):
            if k in b:
                a[k] = max(lo, min(hi, to_id(b[k])))
        if b.get("action") in ("delete", "warn", "timeout"):
            a["action"] = b["action"]
        for k in ("words", "allowed_domains"):
            if k in b:
                a[k] = word_list(b[k])
        save_data()
        return web.json_response({"ok": True})

    @guarded
    async def responses(request, user, guild):
        b, r = await request.json(), data["responses"]
        if b.get("action") == "add":
            t, reply = str(b.get("trigger") or "").strip(), str(b.get("reply") or "").strip()
            if not t or not reply:
                raise ValueError("Fill in both the trigger and the reply.")
            if len(r) >= 50:
                raise ValueError("Maximum of 50 auto replies.")
            r.append({"trigger": t, "reply": reply, "exact": bool(b.get("exact"))})
        elif b.get("action") == "remove":
            i = to_id(b.get("index"))
            if not 0 <= i < len(r):
                raise ValueError("That auto reply doesn't exist.")
            r.pop(i)
        else:
            raise ValueError("Unknown action.")
        save_data()
        return web.json_response({"ok": True})

    @guarded
    async def members(request, user, guild):
        q = request.query.get("q", "").strip().lower()
        found = [m for m in guild.members if q and len(q) >= 2 and
                 (q in m.name.lower() or q in m.display_name.lower() or q == str(m.id))][:20]
        return web.json_response({"members": [{"id": str(m.id), "name": m.display_name, "tag": m.name} for m in found]})

    @guarded
    async def mod(request, user, guild):
        b = await request.json()
        if b.get("action") not in ("warn", "timeout", "kick", "ban"):
            raise ValueError("Unknown action.")
        await dash_mod(guild, user["id"], b["action"], to_id(b.get("id")),
                       str(b.get("reason") or "").strip()[:300], to_id(b.get("minutes") or 0))
        return web.json_response({"ok": True})

    @guarded
    async def leveling(request, user, guild):
        b, l = await request.json(), data["leveling"]
        act = b.get("action")
        if act == "save":
            l["enabled"], l["channel"] = bool(b.get("enabled")), chan_id(guild, b.get("channel"))
            l["message"] = str(b.get("message") or "").strip() or l["message"]
            lo, hi = (max(1, min(100, to_id(b.get(k)))) for k in ("xp_min", "xp_max"))
            l["xp_min"], l["xp_max"] = min(lo, hi), max(lo, hi)
            l["cooldown"] = max(10, min(600, to_id(b.get("cooldown"))))
        elif act == "reward_add":
            lvl, role = to_id(b.get("level")), guild.get_role(to_id(b.get("role")))
            if not 1 <= lvl <= 200 or role is None:
                raise ValueError("Pick a level from 1 to 200 and a role.")
            l["rewards"][str(lvl)] = role.id
        elif act == "reward_remove":
            l["rewards"].pop(str(to_id(b.get("level"))), None)
        elif act == "reset":
            data["xp"].pop(str(to_id(b.get("id"))), None)
        else:
            raise ValueError("Unknown action.")
        save_data()
        return web.json_response({"ok": True})

    @guarded
    async def starboard(request, user, guild):
        b, s = await request.json(), data["starboard"]
        emoji = str(b.get("emoji") or "⭐").strip()[:8]
        if any(c.isascii() and c.isalnum() for c in emoji):
            raise ValueError("Use a normal emoji like ⭐.")
        s["enabled"], s["channel"], s["emoji"] = bool(b.get("enabled")), chan_id(guild, b.get("channel")), emoji
        s["threshold"] = max(1, min(20, to_id(b.get("threshold"))))
        save_data()
        return web.json_response({"ok": True})

    @guarded
    async def stickies(request, user, guild):
        b, st = await request.json(), data["stickies"]
        if b.get("action") == "add":
            ch, text = chan_id(guild, b.get("channel")), str(b.get("text") or "").strip()
            if not ch or not text:
                raise ValueError("Pick a channel and write a message.")
            if len(st) >= 25:
                raise ValueError("Maximum of 25 sticky messages.")
            st[str(ch)] = {"text": text, "last": None}
        elif b.get("action") == "remove":
            st.pop(str(to_id(b.get("channel"))), None)
        else:
            raise ValueError("Unknown action.")
        save_data()
        return web.json_response({"ok": True})

    @guarded
    async def schedules(request, user, guild):
        b, sc = await request.json(), data["schedules"]
        if b.get("action") == "add":
            ch, text, every = chan_id(guild, b.get("channel")), str(b.get("text") or "").strip(), to_id(b.get("every"))
            if not ch or not text or not 5 <= every <= 10080:
                raise ValueError("Pick a channel, write a message and use 5 to 10080 minutes.")
            if len(sc) >= 20:
                raise ValueError("Maximum of 20 scheduled posts.")
            sc.append({"channel": ch, "title": str(b.get("title") or "").strip(), "text": text,
                       "every": every, "next": time.time() + every * 60})
        elif b.get("action") == "remove":
            i = to_id(b.get("index"))
            if not 0 <= i < len(sc):
                raise ValueError("That scheduled post doesn't exist.")
            sc.pop(i)
        else:
            raise ValueError("Unknown action.")
        save_data()
        return web.json_response({"ok": True})

    app.router.add_get("/", index)
    app.router.add_post("/api/leveling", leveling)
    app.router.add_post("/api/starboard", starboard)
    app.router.add_post("/api/stickies", stickies)
    app.router.add_post("/api/schedules", schedules)
    app.router.add_get("/api/members", members)
    app.router.add_post("/api/welcome", welcome)
    app.router.add_post("/api/automod", automod)
    app.router.add_post("/api/responses", responses)
    app.router.add_post("/api/mod", mod)
    app.router.add_get("/api/guilds", guild_list)
    app.router.add_get("/login", login)
    app.router.add_get("/callback", callback)
    app.router.add_get("/logout", logout)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/config", config)
    app.router.add_post("/api/apps", apps)
    app.router.add_post("/api/tickets", tickets)
    app.router.add_post("/api/texts", texts)
    app.router.add_post("/api/send", send)
    app.router.add_post("/api/warnings", warnings)
