# Session-cookie restart experiment

Run from the repository root:

```sh
uv run --no-project --with websockets --with psutil python tests/hermes-hq-browser/cookie_experiment.py
uv run --no-project --with websockets --with psutil python tests/hermes-hq-browser/cookie_experiment.py --mock-keychain
```

Measured on macOS, Google Chrome **159.0.8154.59**, full Chrome with `--headless=new`.
The script discovers Chrome through `fleet.chrome_binary()`, uses `fleet.seed()` and `fleet.launch_arguments()`,
and closes it with `fleet.end_politely()` (`Browser.close`, then the plugin's bounded shutdown wait).
Each case gets an isolated profile beneath `/private/tmp/q-cookie-test` and a free CDP port. A local
`python -m http.server` serves a generic page. CDP `Network.setCookie` sets a cookie without an expiry and a
persistent control cookie; `Network.getAllCookies` checks both before closing and after relaunching.
The server is stopped and all throwaway profiles are deleted afterwards. No real browser profile is used.

## Results

| Startup mode | Session cookie after restart, unmodified OS encryption | Session cookie after restart, test mock Keychain | Persistent control, test mock Keychain | Native local tabs after restart |
| --- | --- | --- | --- | --- |
| Off: preference 5, no restore switch, `about:blank` | absent | absent | present | 0 |
| Preference 1 only, no URL or restore switch | absent | absent | present | 0 |
| On: preference 1 + `--restore-last-session`, no URL | absent | **present** | present | **1** |

**Environment limitation:** the unmodified runs logged macOS Keychain error `-25308`
(`errSecInteractionNotAllowed`); even the persistent control cookie was lost. Thus these runs do not establish
working cookie encryption in the SSH deployment context. The separate `--mock-keychain` runs isolate Chrome's
session-restore behavior and passed the control. This switch is exclusively for disposable test profiles;
production launch flags do **not** disable or replace Keychain encryption. The deployment needs Chrome's normal
OS encryption key to be available.

## Launch findings and fallback

- On this headless Chrome, preference 1 **alone is insufficient**: both tabs and session cookies required
  `--restore-last-session`. The implementation supplies the switch when cookie keeping is enabled.
- An explicit `about:blank` alongside that switch opened an extra blank tab in exploratory runs. The enabled
  launch therefore has **no URL argument**. It does not use `--incognito` or `--no-startup-window`.
- The headless flag itself can stay: with the explicit switch, a native tab and the session cookie restored.
- The tracker waits up to five seconds for native non-blank targets, then checks again over CDP immediately before
  the tracked-URL fallback. Already-restored tabs and histories with no pages cause no fallback or delay.
  This is a bounded grace period, not a guarantee against arbitrarily delayed native restore.
- Select `type == "page"` for page-level CDP calls: `/json/list` can begin with an extension background page.

## Unit suite

The existing test-file instructions use unittest via uv. From `tests/hermes-hq-browser`:

```sh
uv run --no-project --with fastapi --with httpx --with websockets --with uvicorn --with psutil --with pyyaml python -m unittest discover -q
```

Feature suite: **16 passed**. Full suite: **125 run, 123 passed, 2 failed**. The unchanged parent `a30edf2`
was checked in an isolated worktree with the identical full-suite command: **109 run, 107 passed, the same 2 failed**:

- `test_browser` Watch Browser `test_watch_take_tap_type_and_give_back`: screencast reported 800×457 instead of
  1280×720 on this Chrome/Mac environment.
- `test_fleet.OnDemandRealChromeTests.test_a_real_chrome_keeps_a_cookie_after_sleep_and_wake`: existing persistent
  cookie test lost its cookie (consistent with the independently observed unavailable Keychain).

Neither baseline failure is counted as a passing test or silently skipped.
