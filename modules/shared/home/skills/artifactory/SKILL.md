---
name: artifactory
description: "Publish an HTML file to the private artifactory on mediabox and get a URL the user can open in any browser on the tailnet. Use when the user should see an HTML page, report, chart or mockup you made and a link is handier than a local file: 'publish this', 'give me a link', 'put it on artifactory', or when working on a machine without a browser. Not for public sharing: only devices on the user's tailnet can open the link."
compatibility: Any agent with curl on the tailnet, including sandboxed opencode.
metadata:
  version: 1.0.0
---

# Skill: artifactory

```sh
curl -sS --fail-with-body -H 'Content-Type: text/html' --data-binary @page.html http://mediabox.tail328048.ts.net:8090/
```

It prints the page's URL. Give the user that URL.

- One self-contained HTML file, 10 MB at most: inline the CSS, JS and images (`data:` URLs).
- The page runs sandboxed: scripts and popups work; don't rely on forms, cookies,
  localStorage, downloads or `alert()`.
- A page can't be changed, listed or deleted. Publish again for a new version (new URL), and
  never publish secrets.
