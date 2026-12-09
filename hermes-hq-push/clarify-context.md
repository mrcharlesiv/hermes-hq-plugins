# Clarify context

`clarify(questions=[...], context="...")` carries its explanation through the
ordinary assistant transcript before its question card. Context supports the
same Markdown, `MEDIA:` attachments, remote images and files as any assistant
reply. Whitespace-only or omitted context retains the existing behavior.

The operator must enable `plugins.entries.hermes-hq-push.allow_tool_override`
using Hermes's supported config interface. Without consent the plugin logs once
and retains the original clarify schema and guard behavior. No core source files
or app source files need changing.

## Why not post_message?

Verified against Hermes Agent `7c3dac90ba6c48696de0a508ea75f8e1ef3798e4`:

- `PluginContext.register_tool(..., override=True)` is the supported,
  profile-scoped, lifecycle-owned schema override. The plugin preserves
  `self_checked_args={"questions"}` because that option is not exposed by the
  context registrar.
- `clarify` dispatches through `agent.inline_tool_executors`, bypassing an
  override handler in normal model turns. Merely wrapping its registry handler
  cannot implement context delivery or recover its callback.
- `PluginContext.post_message` publishes local `notification.show` sticky
  notices, not assistant transcript rows, and does not provide normal attachment
  delivery. It is not suitable for this feature.

The plugin therefore installs one narrow compatibility adapter around
`agent.turn_tool_round.stage_tool_call_message`, gated by the *current profile's*
active clarify registration. It adds explicit context only to the new,
unpersisted assistant response; core owns persistence, interim delivery, media
handling, tool callbacks and input-prompt pushes. Old history, prompt caches and
role alternation are untouched. Unloading the schema override disables the
adapter's effect. This staging adapter is a private core seam, not a public
posting API; check it when updating Hermes. No on-disk core patch is installed.

Codex commentary also receives the context as a normal commentary item, with
canonical content kept consistent for replay/hydration. Existing native items
remain intact.

For gateway-produced Bot Chat turns, `gateway_logins` forwards explicit context
separately from the question. The producer's normal assistant row is already
persisted. The app-serving copy emits its ordinary `message.interim` event
synchronously before sending the card, closing the history-poll/card race.
A failed message emission does not send a bare card. No special app renderer or
context field on the card is required.

Core inline clarify and its original callback remain unchanged. A direct
registry/execute_code invocation carrying context is refused rather than
claiming to have displayed it without an assistant response to stage; issue the
clarify call directly in the model's turn instead.

## Guard

Non-empty explicit context supplies visible context even after a context-only
second-miss block. It does **not** override a person's Skip / Explain First or
an explanation-only turn. With no context, Rocky's second-miss behavior is
unchanged. Existing unseen-image checks still require a MEDIA/preview line.

## Tests

`test_clarify_context.py` uses real core normalized responses, staging and inline
clarify dispatch with synthetic persistence and UI sinks. Set
`HERMES_AGENT_SOURCE` to the verified core checkout when it is not installed at
`~/.hermes/hermes-agent`. Tests cover exact media-bearing text, ordering,
whitespace, disabled profiles, operator denial, registration/unload, original
callback/validation, Codex hydration consistency and the gateway bridge.

These are local fixture tests and source review, not a live gateway/device
acceptance or deployment.
