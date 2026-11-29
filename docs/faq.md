# FAQ

[← Docs](README.md)

<details>
<summary><b>Does it cost anything?</b></summary>
<br>

Fetchling is free and open source (MIT), with no paid tier and no ads. You only pay for where it
runs: your own PC costs nothing extra, a server costs whatever your host charges. The optional cloud
speech-to-text and translation providers may charge for use; the budgets in `.env` keep that
predictable, and offline Whisper needs no key at all.
</details>

<details>
<summary><b>Do I need a server?</b></summary>
<br>

No. On a Windows PC it runs while the PC is on and the `run.bat` window is open. If you want it
available 24/7, use a small Linux server (Ubuntu or Debian). See the [install guide](install.md).
</details>

<details>
<summary><b>Why does it need <code>API_ID</code> and <code>API_HASH</code>?</b></summary>
<br>

Normal bots use Telegram's Bot API, which limits uploads to 50 MB. Fetchling talks to Telegram
directly (MTProto), so it can send files up to 2 GB. That needs an app id and hash from
[my.telegram.org](https://my.telegram.org). Keep them secret.
</details>

<details>
<summary><b>Which sites work?</b></summary>
<br>

Everything [yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md) (1000+
sites) for video and audio, plus [gallery-dl](https://github.com/mikf/gallery-dl) for photo posts and
albums. Spotify, Apple Music, Deezer and Tidal song links are matched to the same song on YouTube.
</details>

<details>
<summary><b>YouTube or Instagram says "sign in" or "not a bot". What now?</b></summary>
<br>

That's common on servers in data centers. Add your own cookies from a spare account: see
[Cookies](cookies.md). Then send `/update` to get the newest downloaders.
</details>

<details>
<summary><b>Can my friends use it?</b></summary>
<br>

Yes. When they message the bot, it replies with their user id. Send `/grant <their id>` (add a
number of days for temporary access). Keep in mind that they download with your cookies.
</details>

<details>
<summary><b>Can I use it in a group?</b></summary>
<br>

Yes. Add the bot to the group and put the group's id in `ALLOWED_GROUPS`. It only answers links from
you and people you granted. Everyone in the group can see the links and files.
</details>

<details>
<summary><b>Does it work in my language?</b></summary>
<br>

The bot speaks English and Dutch. It follows each person's Telegram app language, or they can pick
one in `/settings`.
</details>

<details>
<summary><b>Is there a Docker image?</b></summary>
<br>

Not yet. Docker support is planned once Fetchling has been stable for a while. For now, use the
Windows or Linux setup scripts.
</details>

<details>
<summary><b>Is this legal?</b></summary>
<br>

Fetchling is a tool, like yt-dlp itself. Only download content you have the right to download, and
respect each site's terms and copyright law. You run the bot yourself, so you're responsible for how
it's used.
</details>
