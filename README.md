# agenda-api — google calendar events for the dashboard

dec 13, 2026 (oz): calendar is canonical for events. `GET /agenda/events.json` (bearer) serves all events incl. recurring instances + location, 21-day window, fields {date,time,endTime,title,location,kind,recurring} only. extras.json remains as back-compat subset. dashboard renders today/upcoming + bus plan from events; hand-maintained standing schedule is stale fallback only.

live: `https://api.casuconsulto.click/agenda` — ec2 box, stdlib
python, systemd `agenda.service`, caddy `handle /agenda*`, backend
127.0.0.1:8012. same host pattern as cads (:8006), tasks (:8005).
built dec 12, 2026.

## why

the dashboard agenda's standing schedule (IOP/counselor/alumni/
Bouldin/CAD prompt) is computed at request time, but calendar extras
— birthdays, one-off meetings — only came from the morning snapshot:
vercel serverless has no google credential, and the muse google
calendar connector's token store is muse-managed (not extractable).
this service is the server-side home for a **dedicated** google oauth
client + refresh token (calendar.readonly only), stored mode 600 on
the box, never in git or chat. the dashboard fetches extras
server-side with a bearer token; browsers never see either token.

scope discipline: title + date/time only leave this service. no
locations, descriptions, attendees, event ids — the same fields the
snapshot already showed on the public /view, nothing wider.
recurring timed events are excluded (standing schedule is computed
dashboard-side); all-day + non-recurring timed events are extras.

## endpoints

- `GET /agenda/health` — liveness + provisioning state, no data
- `GET /agenda/extras.json` — bearer `AGENDA_READ_TOKEN`. next 8 days
  (today + 7, america/chicago) as `{live, stale, fetchedAt,
  windowDays, extras:[{date,time,title,detail,kind}]}`. until google
  oauth is provisioned it returns honest `{live:false, stale:true,
  reason:"google oauth not provisioned", extras:[]}` — never
  fake-live empty. google failure serves last-good marked stale.
- `GET /agenda/oauth/callback` — one-shot consent landing; inert
  (410) except during a provision.py window with no token stored.

## provisioning google oauth (oz's one step, then tacitus runs the rest)

1. google cloud console → the project → enable **Google Calendar
   API** → credentials → create **OAuth client ID, type "Web
   application"** → authorized redirect URI exactly
   `https://api.casuconsulto.click/agenda/oauth/callback`.
   (web type, not desktop: desktop clients only allow loopback
   redirects. consent screen can stay in testing with oz as test
   user — note testing-mode refresh tokens expire after 7 days;
   publishing the consent screen, even unverified for a sensitive
   scope used only by oz, avoids that. calendar.readonly is a
   sensitive scope; unverified-app warning on consent is expected.)
2. client id + secret go to tacitus via a secure channel (never
   chat/git): they land in `~/.config/agenda/google-client-id` +
   `google-client-secret` (mode 600) on the vm, and the driver
   assembles them into the box `.env` on deploy.
3. tacitus deploys, runs `provision.py` on the box, sends oz the
   consent url; oz taps it, picks the kybalious account, approves.
   callback stores the refresh token mode 600 on the box. done —
   extras go live, dashboard snapshot fallback retires itself.

shortcut considered and not taken without oz's say-so: the
youtube-upload oauth client already on the vm could mint a calendar
refresh token with one consent tap and no console work, but it
conflates two services in one client/project. dedicated is clean.

## deploy

through the deployment driver (manifest in deploy-budget
registry.json, service channel):

```
~/workspace/deploy-budget/driver/deploy.py agenda --channel service \
  --what ... --why-prod ... --verified ...
```

`.env` is assembled by the driver from `~/.config/agenda/read-token`
(required, generated if absent) + optional google client files.
`data/google-refresh-token` is box state, never in a sync set, so
redeploys cannot wipe it. deploy is verified only when the driver
token is observed live at
`https://api.casuconsulto.click/agenda/.deploy-token` (app.py serves
the driver-written token file there, public by design).

## tests

`python3 -m unittest discover -s tests` — shaping (birthday/oneoff/
recurring/cancelled/dedupe, field allowlist), honest-empty payload,
stale-on-error, oauth callback guards, bearer auth over real http.
