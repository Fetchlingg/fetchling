COOKIES - HOW TO ADD THEM
=========================

Why: many sites block or limit downloads from servers in data centers unless the
request comes from a logged-in browser session. Cookies from a browser session
fix most of these cases.

Which sites usually need cookies on a data-center IP
----------------------------------------------------
  - YouTube      (often)
  - Instagram    (almost always)
  - TikTok       (sometimes)
  - X / Twitter  (for NSFW or protected accounts)
  - Facebook

Use a THROWAWAY account, not your main one
------------------------------------------
Accounts that are used by bots can get banned or locked. Create a new account
for this purpose (for YouTube, a new throwaway Google account). Do not use your
main Google, Instagram, or other account.

Step by step
------------
1. Install the "Cookie-Editor" extension in your browser (Chrome, Edge, Firefox).

2. Open a PRIVATE / INCOGNITO window.
   (Ctrl+Shift+N in Chrome and Edge, Ctrl+Shift+P in Firefox.)

3. In that private window, log in to the site with the throwaway account.

4. In the same private window, open the site's main page (for example
   youtube.com or instagram.com) so the session is active.

5. Click the Cookie-Editor icon in the toolbar, then click "Export".
   Choose "Netscape" (recommended) or "JSON". Both formats work.
   The export is copied to your clipboard.

6. Create a new text file in THIS folder (the cookies folder). The name can be
   anything, for example:
       youtube.txt
       instagram.json
   Paste the clipboard contents into the file and save it.
   Use .txt for the Netscape format and .json for the JSON format.

7. CLOSE the private window WITHOUT logging out.
   Logging out, or closing the normal browser, can rotate the session and make
   the exported cookies stop working. Closing the private window is enough.

What happens next
-----------------
- The bot picks up new and changed files in this folder automatically.
  No restart needed.
- You can also send the file to the bot in Telegram as the admin: attach the
  .txt or .json file and use the caption /cookies . The bot saves it here.
- Send /cookies (without a file) to the bot to see which sites have cookies
  and when they expire.

Refreshing cookies
------------------
Cookies expire. When downloads from a site start failing with "login required",
"sign in" or similar errors, repeat steps 2 to 7 to make a new export and
replace the old file (same file name, so the old one is overwritten).

Notes
-----
- Files in this folder contain login sessions. Do not share them and do not
  commit them anywhere.
- Any number of files is fine. The bot merges them all.
- Keep the private window closed when you are not exporting.
