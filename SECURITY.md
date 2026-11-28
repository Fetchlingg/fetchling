# Security policy

## Report a problem privately

Do not open a public issue for a security problem.

Use GitHub's private reporting: go to the **Security** tab of this repository, then click
**Report a vulnerability** to share the details privately with the maintainers.

Please include:

- what the problem is and why it matters
- the steps to reproduce it
- the Fetchling commit or release, if known, and the yt-dlp version from `/admin` or the startup log
- your OS and install method (Windows or Linux)
- any log lines from `/logs`, with tokens, cookies and personal links removed

Please give maintainers time to investigate before sharing the report publicly.

## What counts as a security problem

- **Access control**: someone without `/grant` can use the bot, read another person's history or
  files, or reach owner commands.
- **Leaks**: tokens, cookies, session files, personal links or download history end up somewhere
  they should not be (logs, error messages, backups, other users' chats).
- **SSRF**: a link or a redirect makes the bot connect to private, loopback or link-local addresses,
  or to the machine it runs on.
- **File handling**: a crafted upload or archive escapes its folder, overwrites files, or runs code
  (path traversal, zip slip, unsafe extraction, command injection).
- **Dependency problems** that affect Fetchling in a way an attacker can use.

Not security problems: a site blocking downloads, a broken extractor, missing features, or the
normal behaviour described in the README (for example that people you `/grant` download with your
cookies).

## No bug bounty

This is a small open-source project. There is no bug bounty and no payment for reports. We will
credit you in the advisory if you want.
