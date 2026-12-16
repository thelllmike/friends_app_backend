# Friends — how it works

Diagrams of each part of Friends. GitHub draws them as pictures; edit the text to change them.

- [1. The whole system](#1-the-whole-system)
- [2. Signing in](#2-signing-in)
- [3. Finding someone (matchmaking)](#3-finding-someone-matchmaking)
- [4. The video call](#4-the-video-call)
- [5. Reports, nudity check and bans](#5-reports-nudity-check-and-bans)
- [6. Admin panel and Cloudflare login](#6-admin-panel-and-cloudflare-login)
- [7. Premium payments](#7-premium-payments)
- [8. Deploying (git push → live)](#8-deploying-git-push--live)
- [9. The app's code](#9-the-apps-code)

## 1. The whole system

```mermaid
flowchart LR
  subgraph Users
    A["📱 iPhone / Android app"]
    W["💻 Website friendstv.tech/app"]
  end
  subgraph VPS["VPS (Docker Compose)"]
    C["Caddy<br/>HTTPS, web app files"]
    API["FastAPI<br/>REST + WebSocket"]
    PG[("PostgreSQL<br/>users, calls, reports,<br/>bans, payments")]
    R[("Redis<br/>queue, rooms, online,<br/>settings cache")]
    T["coturn<br/>TURN relay"]
    N["NudeNet model<br/>(inside the API)"]
  end
  CF["Cloudflare<br/>DNS + admin login"]
  ADM["🛡️ Admins"]

  A & W -- "HTTPS / WSS" --> C --> API
  API --> PG
  API --> R
  API --> N
  A <-.->|"video + audio peer-to-peer (WebRTC)"| W
  A & W <-.->|"relay when a direct link fails"| T
  ADM -- "admin.friendstv.tech" --> CF --> C
```

Video never goes through the server unless a direct connection is impossible; then coturn relays it
(still encrypted end to end). The server only introduces people and passes the call setup messages.

## 2. Signing in

```mermaid
sequenceDiagram
  participant U as App / website
  participant G as Google or Apple
  participant S as Friends server
  participant DB as PostgreSQL
  U->>G: Sign in with Google / Apple
  G-->>U: ID token
  U->>S: POST /auth/google (or /auth/apple) + token, 18+ and terms accepted
  S->>G: check the token's signature and audience
  S->>DB: find or create the user, refuse banned identities
  S-->>U: access token (short) + refresh token (long)
  Note over U,S: The app sends the access token on every request and on the WebSocket.<br/>When it expires, the refresh token gets a new one.
```

## 3. Finding someone (matchmaking)

```mermaid
sequenceDiagram
  participant A as You
  participant S as Server (WebSocket)
  participant R as Redis queue
  participant B as Someone online
  A->>S: join_queue {country, gender, keywords}
  S->>R: atomic search (Lua script)
  alt someone fits
    R-->>S: match (people sharing a keyword first)
    S-->>A: matched (partner, room, shared keywords)
    S-->>B: matched
  else nobody yet
    S-->>A: searching (+ online count)
    Note over S: Country filter: after 8 s (setting) search everyone
    S->>R: search again without the country
    Note over A: Nobody at all: the app keeps waiting<br/>and connects as soon as someone joins
  end
```

Rules applied in the search: blocked pairs never match, the same pair isn't rematched for 10 minutes,
banned users can't join, and the gender filter is Premium (free while "all features free" is on).

## 4. The video call

```mermaid
sequenceDiagram
  participant A as You
  participant S as Server (relay only)
  participant B as Partner
  participant T as TURN (coturn)
  A->>S: offer (what my video/audio can do)
  S->>B: offer
  B->>S: answer
  S->>A: answer  (the call timer starts)
  A-->>B: network candidates via the server
  A->>B: video + audio, peer-to-peer and encrypted
  B->>A: video + audio
  Note over A,T: If the networks block a direct link, both sides use TURN instead
  A->>S: next / leave / report
  S->>B: partner_left (B searches again automatically)
```

## 5. Reports, nudity check and bans

```mermaid
flowchart TD
  P["User presses Report"] --> F["App takes ONE still of the partner's video<br/>(website: canvas; phone: native frame grab)"]
  F --> Q{"Reason = nudity?"}
  Q -- no --> REP["Report saved (no picture)"]
  Q -- yes --> UP["Report + picture sent to the server"]
  UP --> V{"Call really connected and<br/>reported within 10 min?"}
  V -- no --> REP
  V -- yes --> NN["NudeNet checks the picture on our server<br/>(nothing sent to other companies)"]
  NN --> S{"Confidence"}
  S -- "≥ 60%" --> TR{"Reporter trustworthy?<br/>(< 3 clean pictures this week)"}
  TR -- yes --> BAN["Automatic ban<br/>3 days → 9 days → 30 days"]
  TR -- no --> ADM
  S -- "35–60%" --> ADM["Admin reviews it in the Reports queue<br/>(picture blurred until shown)"]
  S -- "< 35%" --> CLEAN["Marked clean"]
  REP --> CNT{"3 different people reported<br/>them within 24 h?"}
  CNT -- yes --> BAN2["Automatic ban (24 h)"]
  CNT -- no --> ADM
  BAN & BAN2 --> KICK["User is disconnected and sees the ban screen"]
  DEL["Pictures deleted after 30 days"]
```

The picture is stored in PostgreSQL (`report_evidence`), never in the public `media` folder, and only
admins with the reports permission can open it. All thresholds are in admin **Settings**.

## 6. Admin panel and Cloudflare login

```mermaid
sequenceDiagram
  participant M as Admin's browser
  participant CF as Cloudflare Access
  participant C as Caddy (admin host)
  participant S as FastAPI
  M->>CF: admin.friendstv.tech
  CF->>M: login page: one-time code by email (allowed emails only)
  M->>CF: code
  CF->>C: request + signed Cloudflare token
  C->>S: /dashboard, /admin/*
  S->>S: verify the Cloudflare token (keys, audience, issuer)
  S-->>M: dashboard → admin email + password → role (super admin, admin, moderator, analyst)
  Note over S: /dashboard on friendstv.tech redirects here.<br/>admin URLs without a valid Cloudflare token get 403
```

## 7. Premium payments

```mermaid
flowchart LR
  subgraph Buy
    WEB["Website"] -- PayPal --> PP["PayPal order captured"]
    AND["Android app"] -- Google Play Billing --> GP["Purchase token"]
    IOS["iPhone app"] -- App Store --> AS["Transaction"]
  end
  PP & GP & AS --> S["Server verifies with PayPal / Google / Apple"]
  S --> SUB[("subscriptions table")]
  SUB --> PREM["is_premium on the account"]
  JOB["Background jobs: expiry and renewal checks"] --> SUB
  FREE["Setting: all_features_free"] -. "while on, everyone is Premium" .-> PREM
```

## 8. Deploying (git push → live)

```mermaid
flowchart LR
  DEV["Developer"] -- "pull request into main" --> PR["GitHub checks<br/>backend: all tests on a fresh database<br/>app: typecheck + lint"]
  PR -- "merge (or push to main)" --> MAIN["main"]
  MAIN --> BT["Backend: tests again"] -- pass --> BD["SSH to the VPS: git pull main,<br/>docker compose build + up<br/>(migrations run on start,<br/>Caddy restarted if its config changed)"]
  MAIN --> MT["App: typecheck + lint"] -- pass --> MW["Build the website (Expo export)<br/>rsync to /opt/friends/webapp<br/>= friendstv.tech/app"]
  BT -- fail --> STOP["Nothing deploys:<br/>the live site keeps the last good version"]
  EAS["EAS build"] --> STORES["App Store / Google Play<br/>(phone apps are released separately)"]
```

The dashboard (admin panel) is a submodule of the backend: it goes live with the backend deploy, at the
dashboard commit the backend points to.

## 9. The app's code

```mermaid
flowchart TD
  subgraph Screens["src/app (Expo Router screens)"]
    LOGIN["login"] --> HOME["(tabs)/home<br/>filters, keywords, Start"]
    HOME --> CALL["call<br/>video tiles, chat, swipe to skip,<br/>report, old-TV screen (web)"]
    HOME --> PROFILE["(tabs)/profile, premium, chats"]
  end
  CALL --> USECALL["call/useCall.ts<br/>WebSocket + WebRTC state machine"]
  USECALL --> RTC["call/rtc (.tsx native / .web.tsx)<br/>camera, peer connection, video view"]
  CALL --> SNAP["call/snapshot (.ts native / .web.ts)<br/>still for nudity reports"]
  SNAP --> PATCH["patches/react-native-webrtc<br/>native frame grab (iOS + Android)"]
  CALL --> GUARD["call/nudity.web.ts<br/>optional blur in the browser"]
  USECALL & HOME & PROFILE --> APILIB["lib/api.ts, lib/auth.tsx<br/>tokens, REST calls"]
  APILIB --> SERVER["Friends server"]
  USECALL --> SERVER
```
