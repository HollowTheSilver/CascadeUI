# How Discord Interactions Work

Every click, pick, modal submit, and slash command reaches your bot as an interaction. Discord sets the rules for
answering one, and CascadeUI follows them for you. This page explains those rules, so you know what the library
does on your behalf and what changes when you call discord.py yourself.

## Kinds of Interaction { #discord-interactions }

<a id="interaction-types"></a>

| Interaction | Comes from | Where your code sees it |
|---|---|---|
| Application command | A slash command or a context menu | Your command, which builds the view and calls [`send()`](../../api/views.md#send) |
| Component | A click on a button, or a pick in a select | The component's callback |
| Modal submit | A submitted modal | The modal's callback |
| Autocomplete | Someone typing in a command option | Your command's autocomplete handler, without the library |

## One Answer Within 3 Seconds { #the-response-slot }

Discord waits 3 seconds for the bot to answer an interaction. Without an answer, a click shows
"*your bot* didn't respond in time" under the message. An interaction takes exactly one answer:

| Answer | What the person sees |
|---|---|
| `interaction.response.defer()` | Nothing on a click or a submit, and "Bot is thinking..." on a slash command |
| `interaction.response.edit_message()` | The message the clicked component is on changes |
| `interaction.response.send_message()` | A reply |
| `interaction.response.send_modal()` | A modal, also as the answer to a modal's submission |

Once one is sent, `interaction.response.is_done()` returns `True`, and a second answer raises
`discord.InteractionResponded`.

In a view's callbacks, CascadeUI answers for you, and [`respond()`](../../api/views.md#respond), [`open_modal()`](../../api/views.md#open_modal), and [`safe_defer()`](../../api/views.md#safe_defer) answer the
way the moment allows. See [Responding to Clicks](responding.md).

A `defer(thinking=True)` on a click shows a new "thinking" message, which the next followup replaces. To show that
a button is working on the panel itself, wrap it with
[`with_loading_state()`](../components/extras.md#showing-that-it-is-working):
the button shows a loading label, disabled, while its callback runs, and goes back after.

## After the Answer { #after-the-response }

An interaction can still send messages for 15 minutes after it arrived. `interaction.followup.send()` posts more
replies, and `interaction.edit_original_response()` edits the answer. A followup is public unless you pass
`ephemeral=True`, except the first one after a slash command's defer: it takes the place of the "thinking" message
and keeps the defer's visibility, whatever it asks.

A slow [`send()`](../../api/views.md#send) meets that rule on its own: when the view's
[`on_load()`](building.md#loading-data) is still running at 2.5 seconds, the library defers the command, and the
panel goes out as that first followup.

![Kael runs /profile, whose on_load() takes 3 seconds. At 2.5 seconds it is still loading, so the library defers the command, and Discord shows CascadeUI is thinking... When the load returns at 3 seconds, the panel goes out as the first followup and takes that message's place](../../assets/guide/views/interactions/thinking.svg)

CascadeUI works with that rule in two places:

- **After a defer of its own.** When a slow public send was deferred and the library then replies privately (an instance
  limit, a full panel, a private panel the command sends instead), it deletes its own "thinking" message first, so the
  reply stays private.
- **After a defer of yours.** The panel takes your defer's visibility. The view treats it as what Discord posted, and
  logs a warning naming the defer.

[`respond()`](../../api/views.md#respondinteraction-contentnone-ephemeralfalse-kwargs) sends the answer when
the interaction has none yet, and a followup when it does.

## Two Ways to Edit a Message { #two-ways-to-edit-a-message }

| Through | Works for | Used for |
|---|---|---|
| The interaction: `edit_message()`, `edit_original_response()` | 15 minutes from that interaction | A click's redraws of its own panel |
| The channel: `message.edit()` | As long as the message exists | Every other edit of a public panel |

CascadeUI uses both:

- A [`refresh()`](../../api/views.md#refresh) that answers a click edits the message as the answer, one request for both.
- A later redraw of that panel, such as a slow callback's or the second of two, edits through the same click. Discord holds each edit of an old message back for about six seconds once a few have
  gone through the channel, and does not count these. After a reply, the click can no longer edit the panel, so the
  redraw goes through the channel.
- Both are for a click on one of the library's components, such as a `StatefulButton` or `StatefulSelect`. A redraw from
  a plain `discord.ui.Button` goes through the channel.
- Any other redraw of a public panel goes through the channel once the view has read its message back, so it works
  however long ago the panel was sent.
- If Discord is slow to accept the one-request edit, the library stops waiting before the 3 seconds run out,
  acknowledges the click, and sends the edit again. See
  [A Click Updates Late](../known-limitations.md#fast-path-stall-under-discord-edit-latency).

![Kael clicks +1, and the edit to Count 1 is the click's answer, sent in one request through the click's interaction, which works for 15 minutes. A timer then adds 1 with no click behind it, and the edit to Count 2 goes through the channel, which works as long as the message exists](../../assets/guide/views/interactions/two-routes.svg)

<a id="exception-callbacks-that-genuinely-take-more-than-two-seconds"></a>A callback whose work takes more than a
second or so can acknowledge the click at once with [`safe_defer()`](responding.md#slow-work-safe_defer). Its
`refresh()` then edits the message in a request of its own.

## Ephemeral Messages { #ephemeral-message-constraints }

| Rule | What it means |
|---|---|
| Not readable through the channel | `channel.fetch_message()` cannot find one, so the view keeps the message `send()` returned |
| Edited and deleted only through an interaction | The command's, for 15 minutes, or a click's |
| No reactions | Discord refuses a reaction on one |
| A followup is public unless told otherwise | Pass `ephemeral=True` on each one |

What the library does when the 15 minutes run out is on [Ephemeral Views](ephemeral.md).

## Embeds or Components { #v1-vs-v2-editing }

A [`StatefulView`](../../api/views.md#statefulview) sends an embed with buttons under it. A [`StatefulLayoutView`](../../api/views.md#statefullayoutview)'s components are the whole message.
That changes what an edit can do:

- A `StatefulView`'s edit carries its embed: `redraw()` sends the dict its `build_ui()` returns, as
  `refresh(embed=...)` would. A `StatefulLayoutView` sends its components alone, since they are its content.
- Closing a `StatefulView` can remove its buttons and keep the embed. A `StatefulLayoutView` cannot remove its
  components, which would leave a message with nothing in it, so its close disables them instead. See
  [Closing a View](lifecycle.md#closing-a-view).
- Moving between the two needs a new message: see
  [Between the Two Kinds of View](navigation.md#v1-and-v2-views-cannot-pushpop-between-each-other).

## Related

- [Responding to Clicks](responding.md): how the library answers each click.
- [Ephemeral Views](ephemeral.md): the 15-minute limit on ephemeral panels.
- [Lifecycle and Closing](lifecycle.md): what a closed panel shows.
- [Discord Limits](../../api/discord-limits.md): every number Discord sets.
