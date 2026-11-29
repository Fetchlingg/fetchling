# Sites blocking you? Use your own cookies

[← Docs](README.md)

Servers in data centers often see "Sign in to confirm you're not a bot", "login required" or rate
limits, especially on YouTube and Instagram. **The fix is your own cookies.**

1. Log in to the site in a **private/incognito** window with a **throwaway account**.
2. Export the cookies with the [Cookie-Editor](https://cookie-editor.com) extension (Netscape or
   JSON).
3. Send the file to your bot with the caption `/cookies`, or put it in the `cookies/` folder.
4. Close the private window **without logging out**.

The bot picks up new files automatically, tells you when cookies are probably the problem, and warns
you before they expire. Send `/cookies` to see which sites have cookies.

**Step-by-step guide** (which sites need them, refreshing, safety):
[`cookies/README.txt`](../cookies/README.txt).

> [!IMPORTANT]
> People you `/grant` download with **your** cookies. A heavy user can get that account
> rate-limited or banned, so use a spare account, never your main one.
