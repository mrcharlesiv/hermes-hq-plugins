# GBrain for Hermes HQ (Beta)

Open **More → GBrain** under Apps & Extensions on iPhone. On Mac, choose **GBrain** in the sidebar. On Windows, open **Apps & Extensions → GBrain** in the sidebar. Select the bot that should use this brain. Older HQ versions list installed pages under **Plugin Pages**. You can also open GBrain in the Hermes dashboard.

## Connect a brain

Install **GBrain** for that bot in HQ, or run this on the computer hosting Hermes.

```sh
hermes plugins install mrcharlesiv/hermes-hq-plugins/hermes-hq-gbrain
```

The plugin uses the [GBrain CLI](https://github.com/garrytan/gbrain#self-hosted) on the **bot’s host**. If you already use GBrain, run `gbrain stats --json` as the account that runs Hermes to check the connection. For a new local brain with Bun installed, use the following commands.

```sh
bun install -g github:garrytan/gbrain#stable
gbrain init --pglite --no-embedding
```

Read the setup summary for GBrain’s own maintenance and conversation archive settings. In HQ, select **Check Again**. If the plugin is missing, check that it’s enabled on the selected bot and refresh the plugin list. Older Hermes versions may need a gateway restart.

## Use GBrain

- **Search** uses keywords by default. Hybrid search can also use embeddings if configured.
- **Pages** lets you find a page by name or type, then follow backlinks, connected pages and timeline entries.
- **Facts** lets you recall saved information and add a fact. A fact you save in HQ defaults to private. Choose to share it if connected agents should be able to recall it.
- **Setup** checks the connection, runs a health check and controls bot permissions. Sync is for Git-backed sources. A local brain without a Git repository needs no sync.

## Bot access

Bot permissions are per Hermes profile. Profiles that point to the same GBrain installation share its data. Only enable the plugin on a trusted gateway.

- Bot reads start on. The bot can use `gbrain_query`, `gbrain_get_page` and `gbrain_recall`. Bot results go to its model. GBrain can also contact providers you configured for embeddings, search and sync.
- Bot writes start off. Turning them on allows `gbrain_remember` and `gbrain_put_page` to save facts and create or replace pages. Bot saves use GBrain’s visibility defaults. Your own Remember action is separate.
- Auto-recall starts off. When enabled, it adds matching shared facts to private one-to-one turns. It skips group chats, scheduled tasks and helper sessions.
- **Settings → Proactivity → What It May Read → GBrain Knowledge Base** is a separate, optional read-only source for check-ins. It uses the GBrain CLI on the bot’s host.

In a private chat, try `/gbrain status`, `/gbrain query <topic>` or `/gbrain doctor`. The `/gbrain sync` command requires bot writes.

For a nonstandard installation, configure `gbrain_bin` (absolute path to the executable named `gbrain`) and `brain_dir` (parent of `.gbrain`) in the host’s plugin settings. Set the host’s PATH and GBRAIN_HOME instead if you also use Proactivity so both plugins find the same brain.
