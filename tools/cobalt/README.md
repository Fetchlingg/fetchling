# Optional cobalt service

Fetchling can ask a self-hosted [cobalt](https://github.com/imputnet/cobalt) instance
(AGPL-3.0, a separate program) as a **last resort** for TikTok, Instagram and X posts
that yt-dlp and the public embed mirrors can't read. The bot only talks to it over
HTTP; no cobalt code is included here.

It is **off by default** and nothing starts it automatically. In small tests it
rescued some TikTok videos and Instagram carousels; it is not a guaranteed fix.
Your own cookies (see `cookies/README.txt`) are usually the better first step.

## Turn it on

Needs Docker. From this folder:

```sh
docker compose config     # check the file
docker compose up -d
```

Then add to the bot's `.env` and restart the bot:

```dotenv
COBALT_API_URL=http://127.0.0.1:19004
COBALT_API_KEY=
```

- If you change the port, change it in all three places: the published port,
  the container's `API_URL`, and the bot's `COBALT_API_URL`.
- Use the literal `127.0.0.1`, not a Docker container name or private IP. The
  systemd unit blocks private network ranges and only allows localhost.
- Never publish the port on `0.0.0.0`.
- The compose file pins a tested image digest (11.7.1). Update it on purpose.
- The bot's Docker setup can't reach cobalt this way (the bot only trusts the
  literal `127.0.0.1`). Use the normal Linux install if you want cobalt.

For a remote instance you control, HTTPS plus `COBALT_API_KEY` is supported
(sent as `Authorization: Api-Key <key>`, only to the API itself). Do not use the
public cobalt.tools API as an anonymous bot backend.

## How the bot uses it

- Order: yt-dlp, then public embed mirrors, then cobalt.
- Requests ask for at most 1080p, proxy tunnels, no server-side processing.
- Albums and slideshows keep their order and fail as a whole if one item breaks.
- Limits: API answers 1 MB / 20 s; media 90 s per item and 500 MB per job (also
  capped by the bot's own size limits). Files come either through your own cobalt
  instance (a "tunnel") or from known platform CDNs over HTTPS. API redirects are never followed.
- `/health` shows how often cobalt was asked and how often it worked.

## Turn it off

Clear `COBALT_API_URL` and restart the bot. To remove the service: `docker compose down`
in this folder, then remove the image if nothing else uses it.

References: [API](https://github.com/imputnet/cobalt/blob/main/docs/api.md),
[instance variables](https://github.com/imputnet/cobalt/blob/main/docs/api-env-variables.md),
[running an instance](https://github.com/imputnet/cobalt/blob/main/docs/run-an-instance.md).
