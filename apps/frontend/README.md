# Generative Gateway dashboard

The web dashboard for the gateway: costs, projects, the model list, recent calls and a chat window.
It is a Next.js app and talks to the gateway from the browser.

```bash
npm ci
npm run dev
```

It runs at <http://localhost:4310> and expects the gateway at `http://localhost:8190`.

| Variable | Default | What it does |
|---|---|---|
| `NEXT_PUBLIC_API_BASE_URL` | `http://localhost:8190` | Where the browser reaches the gateway |
| `NEXT_PUBLIC_PROJECT_ID` | `myapp` | The project name the chat window's calls are logged under |

Next.js writes both into the bundle when it builds, so changing one needs a rebuild.
