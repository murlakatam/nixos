---
name: artifactory
description: "Publish an HTML file to the private artifactory on mediabox and get a URL the user can open in any browser on the tailnet. Use when the user should see an HTML page, report, chart or mockup you made and a link is handier than a local file: 'publish this', 'give me a link', 'put it on artifactory', when a page you published needs changing (same URL), or when working on a machine without a browser. Not for public sharing: only devices on the user's tailnet can open the link."
compatibility: Any agent with curl on the tailnet, including sandboxed opencode.
metadata:
  version: 1.2.0
---

# Skill: artifactory

```sh
curl -sS --fail-with-body -H 'Content-Type: text/html' --data-binary @page.html http://mediabox.tail328048.ts.net:8090/
```

It prints `{"url": "...", "edit_key": "..."}`. Give the user the URL. Keep both for the rest of the task,
also in handoffs and summaries: the key is shown only once, and without it the page can't be changed.
The key is private: don't put it in the page, a commit or your reply to the user.

To change the page, replace it at the same URL instead of publishing a new one; the user reloads:

```sh
curl -sS --fail-with-body -X PUT -H 'Authorization: Bearer EDIT_KEY' -H 'Content-Type: text/html' --data-binary @page.html URL
```

- One self-contained HTML file, 10 MB at most: inline `<script>` and `<style>`; images, media and
  fonts as `data:` URLs. No CDN links: inline the library.
- The page has no network: `fetch`, external files, iframes and forms are blocked, and links to other
  pages don't open (`#anchors` do). Write a source's URL as visible text so the user can copy it.
- Don't rely on popups, cookies, localStorage, `eval`, workers, downloads or `alert()` either.
- A page can't be listed or deleted, so never publish secrets. The old version is gone once replaced.
- 403 on a replace: wrong key, or a page from before there were keys. Those are read-only: publish anew.
