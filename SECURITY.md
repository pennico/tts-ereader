# Security policy

## Supported versions

Only the latest `main` branch receives fixes. The v1 web app
(`backend/`, `frontend/`) is archived; reports about it are still welcome,
but fixes there are best effort.

## Reporting a vulnerability

Please report security problems **privately** through GitHub's private
vulnerability reporting:

- open the repository's **Security** tab and click **Report a
  vulnerability**, or go directly to
  <https://github.com/pennico/tts-ereader/security/advisories/new>.

Only the maintainer sees the report. Do not open a public issue, pull
request or discussion for a security problem. Include a description,
reproduction steps, and the impact if you can. You will get an
acknowledgement, and fixes are released as soon as practical.

## Scope notes

- The CLI tools run locally and only call the TTS/LLM APIs you configure.
  API keys live only in a local `.env` file that is gitignored. Never paste
  API keys into issues or code.
- The archived web app has no authentication and must not be exposed to the
  internet without a reverse proxy that adds it.
- No automation acts on issues or pull requests: the self-hosted agent
  scheduler that used to (`dispatcher/`) was retired on 2026-11-22.

## Accepted advisories

The dependency audit (`.github/workflows/audit.yml`) fails on any known
advisory in a locked version, except the ids listed in its `ACCEPTED`.

- **CVE-2026-137940** (GHSA-rr9w-vmjp-9cg9), pillow 13.0.0 in
  `tools/prosody/requirements-server.lock`: integer division or modulo of
  INT32_MIN by -1 in `PIL.ImageMath` can raise a hardware exception. No
  fixed pillow release exists yet. Pillow is only there because matplotlib
  needs it; nothing in this repository imports PIL or uses ImageMath, and
  the prosody check only draws its own plots. Remove the id from `ACCEPTED`
  and refresh the lock once a fixed pillow is released.
